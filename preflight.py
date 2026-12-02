#!/usr/bin/env python3
"""shopify-csv-preflight-lite: Zero-dependency Shopify & Matrixify CSV preflight checker.

Read-only static analysis covering four common import failure modes:
  Gate 1 (encoding)    : UTF-8 BOM, invalid UTF-8 bytes, mojibake, invisible control chars, blank/ragged rows
  Gate 2 (structure)   : Missing required columns, non-contiguous Handle blocks, missing Handle/Title
  Gate 3 (sku_pricing) : Duplicate SKUs, non-numeric/negative prices, Compare-at-price inversion
  Gate 4 (media_seo)   : Invalid/non-direct image URLs, SEO Title (>70) & SEO Description (>160) overflow

License: MIT
"""

import sys

sys.dont_write_bytecode = True

import argparse
import csv
import io
import json
import os
import re
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

__version__ = "1.0.0"

GATE_ORDER = ("encoding", "structure", "sku_pricing", "media_seo")
GATE_LABELS = {
    "encoding": "Gate 1 · Encoding & Control Chars",
    "structure": "Gate 2 · Structure & Handle Blocks",
    "sku_pricing": "Gate 3 · SKU & Pricing Integrity",
    "media_seo": "Gate 4 · Media URLs & SEO Limits",
}

REQUIRED_COLUMNS = ("Handle", "Title", "Variant SKU", "Variant Price")

# Common Matrixify / Excelify header fallbacks when native Shopify headers are absent
COLUMN_ALIASES = {
    "Handle": ("Handle",),
    "Title": ("Title",),
    "Variant SKU": ("Variant SKU", "SKU"),
    "Variant Price": ("Variant Price", "Price"),
    "Variant Compare At Price": ("Variant Compare At Price", "Compare At Price"),
    "Image Src": ("Image Src", "Image URL"),
    "Variant Image": ("Variant Image",),
    "SEO Title": ("SEO Title", "Metafield: title_tag [string]"),
    "SEO Description": ("SEO Description", "Metafield: description_tag [string]"),
    "Command": ("Command",),
    "Option1 Value": ("Option1 Value",),
    "Option2 Value": ("Option2 Value",),
    "Option3 Value": ("Option3 Value",),
}

# Invisible / zero-width / bidi characters that silently break imports or search
ZERO_WIDTH_CHARS = {
    "\u200b": "U+200B ZERO WIDTH SPACE",
    "\u200c": "U+200C ZERO WIDTH NON-JOINER",
    "\u200d": "U+200D ZERO WIDTH JOINER",
    "\u2060": "U+2060 WORD JOINER",
    "\ufeff": "U+FEFF BOM/ZWNBSP",
    "\u202a": "U+202A LRE",
    "\u202b": "U+202B RLE",
    "\u202c": "U+202C PDF",
    "\u202d": "U+202D LRO",
    "\u202e": "U+202E RLO",
}

# Classic UTF-8-decoded-as-Latin1/CP1252 mojibake sequences
MOJIBAKE_RE = re.compile(
    r"(?:Ã[\x80-\xbf]|â€[™œ\x9d“”–—•…]|Â[®™£¥°±·¼½¾\xa0])"
)

HANDLE_VALID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
PLAIN_NUMBER_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
SEO_TITLE_MAX = 70
SEO_DESC_MAX = 160

# Cloud drive viewer pages that Shopify silently fails to fetch as raw images
NON_DIRECT_IMAGE_HOST_PATTERNS = (
    (re.compile(r"(?:^|\.)drive\.google\.com$", re.I), "/file/d/", "Google Drive preview link (not a direct image file)"),
    (re.compile(r"(?:^|\.)docs\.google\.com$", re.I), "/", "Google Docs URL (not a direct image file)"),
    (re.compile(r"(?:^|\.)dropbox\.com$", re.I), "/s/", "Dropbox share page (use dl.dropboxusercontent.com or raw=1)"),
    (re.compile(r"(?:^|\.)dropbox\.com$", re.I), "/scl/", "Dropbox share page (use raw=1 direct link)"),
)


@dataclass
class Issue:
    gate: str
    severity: str  # "ERROR" | "WARN"
    rule: str
    line: int  # 0 for file-level, 1 for header, >=2 for data lines
    column: str
    value: str
    message: str
    hint: str


def _truncate(val: str, limit: int = 64) -> str:
    cleaned = val.replace("\r", "\\r").replace("\n", "\\n")
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3] + "..."


def _resolve_columns(headers: Sequence[str]) -> Tuple[Dict[str, Optional[int]], Dict[str, str]]:
    """Map canonical Shopify column names to 0-based header indices.

    Returns (index_map, fuzzy_hits) where fuzzy_hits records whitespace/case mismatches.
    """
    exact_map: Dict[str, int] = {}
    norm_map: Dict[str, Tuple[int, str]] = {}
    for idx, raw_h in enumerate(headers):
        if raw_h not in exact_map:
            exact_map[raw_h] = idx
        norm = raw_h.strip().lower()
        if norm and norm not in norm_map:
            norm_map[norm] = (idx, raw_h)

    resolved: Dict[str, Optional[int]] = {}
    fuzzy_hits: Dict[str, str] = {}

    for canonical, aliases in COLUMN_ALIASES.items():
        found_idx: Optional[int] = None
        for alias in aliases:
            if alias in exact_map:
                found_idx = exact_map[alias]
                break
        if found_idx is None:
            for alias in aliases:
                norm_alias = alias.strip().lower()
                if norm_alias in norm_map:
                    found_idx, actual_header = norm_map[norm_alias]
                    fuzzy_hits[canonical] = actual_header
                    break
        resolved[canonical] = found_idx

    return resolved, fuzzy_hits


def _find_control_chars(text: str) -> List[str]:
    found: List[str] = []
    seen = set()
    for ch in text:
        code = ord(ch)
        if ch in ZERO_WIDTH_CHARS:
            label = ZERO_WIDTH_CHARS[ch]
            if label not in seen:
                seen.add(label)
                found.append(label)
        elif (code < 32 and ch not in ("\t", "\r", "\n")) or code == 127:
            label = f"0x{code:02X}"
            if label not in seen:
                seen.add(label)
                found.append(label)
    return found


def _validate_image_url(raw_url: str) -> Optional[Tuple[str, str, str]]:
    """Return (severity, rule, detail) if URL is invalid/risky, else None."""
    url = raw_url.strip()
    if not url:
        return None

    if "\u00a0" in raw_url or any(ch.isspace() for ch in url):
        return (
            "ERROR",
            "IMAGE_URL_WHITESPACE",
            "URL contains unencoded whitespace (Shopify rejects or truncates URLs with raw spaces)",
        )

    lower = url.lower()
    if lower.startswith(("file://", "c:\\", "d:\\", "\\\\", "/", "./", "../")):
        return (
            "ERROR",
            "IMAGE_URL_NOT_ABSOLUTE",
            "Local or relative path instead of a public HTTPS URL (Shopify silently skips non-public paths)",
        )

    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        return (
            "ERROR",
            "IMAGE_URL_BAD_SCHEME",
            f"Unsupported URL scheme '{parsed.scheme or 'missing'}' (must be https://)",
        )

    host = parsed.hostname or ""
    if not host or "." not in host or host.startswith(".") or host.endswith("."):
        return (
            "ERROR",
            "IMAGE_URL_BAD_HOST",
            f"Malformed or non-public hostname '{host or '(empty)'}'",
        )

    for host_re, path_prefix, reason in NON_DIRECT_IMAGE_HOST_PATTERNS:
        if host_re.search(host) and parsed.path.startswith(path_prefix):
            if "dropbox.com" in host.lower() and ("raw=1" in parsed.query or "dl=1" in parsed.query):
                continue
            return ("ERROR", "IMAGE_URL_NON_DIRECT", reason)

    if parsed.scheme.lower() == "http":
        return (
            "WARN",
            "IMAGE_URL_INSECURE_HTTP",
            "Uses http:// instead of https:// (may fail fetch or trigger mixed-content warnings)",
        )

    return None


def analyze_bytes(raw: bytes, filename: str = "<memory>") -> Dict[str, Any]:
    """Run all 4 preflight gates on raw CSV bytes and return structured report dict."""
    issues: List[Issue] = []

    has_bom = raw.startswith(b"\xef\xbb\xbf")
    has_utf16_bom = raw.startswith((b"\xff\xfe", b"\xfe\xff"))

    if has_utf16_bom:
        issues.append(
            Issue(
                gate="encoding",
                severity="ERROR",
                rule="UTF16_ENCODING",
                line=1,
                column="(file)",
                value=raw[:2].hex(),
                message="File appears to be UTF-16 encoded (BOM detected); Shopify expects plain UTF-8",
                hint="Re-export or convert file to UTF-8 without BOM before uploading.",
            )
        )
        # Attempt UTF-16 decode so we can still provide downstream structural feedback
        try:
            text = raw.decode("utf-16")
        except UnicodeDecodeError:
            text = raw.decode("utf-8", errors="replace")
        raw_body = text.encode("utf-8")
        encoding_label = "UTF-16 (unsupported)"
    elif has_bom:
        issues.append(
            Issue(
                gate="encoding",
                severity="ERROR",
                rule="UTF8_BOM",
                line=1,
                column="(file)",
                value="EF BB BF",
                message="UTF-8 BOM (EF BB BF) detected at byte 0; Excel CSV UTF-8 BOM breaks header matching in strict parsers",
                hint="Strip BOM and save as plain UTF-8 (no BOM).",
            )
        )
        raw_body = raw[3:]
        encoding_label = "UTF-8 with BOM"
    else:
        raw_body = raw
        encoding_label = "UTF-8"

    # Gate 1A: Physical line UTF-8 byte validation
    bad_utf8_lines = set()
    if not has_utf16_bom:
        for line_idx, raw_line in enumerate(raw_body.splitlines(), start=1):
            try:
                raw_line.decode("utf-8")
            except UnicodeDecodeError as exc:
                bad_utf8_lines.add(line_idx)
                bad_slice = raw_line[exc.start : exc.end]
                issues.append(
                    Issue(
                        gate="encoding",
                        severity="ERROR",
                        rule="INVALID_UTF8_BYTES",
                        line=line_idx,
                        column="(raw line)",
                        value=f"byte {exc.start}: 0x{bad_slice.hex()}",
                        message=f"Invalid UTF-8 byte sequence at offset {exc.start} (likely Windows-1252 / CP1252 smart quote or symbol)",
                        hint="Convert source file from Windows-1252/ISO-8859-1 to clean UTF-8.",
                    )
                )
        if bad_utf8_lines:
            encoding_label = "Invalid UTF-8 (mixed/CP1252)"
        text = raw_body.decode("utf-8", errors="replace")

    if not text.strip():
        issues.append(
            Issue(
                gate="structure",
                severity="ERROR",
                rule="EMPTY_FILE",
                line=1,
                column="(file)",
                value="",
                message="CSV file is empty or contains only whitespace",
                hint="Export at least a header row and one product row.",
            )
        )
        return _finalize_report(filename, len(raw), encoding_label, 0, 0, 0, issues)

    # Parse CSV preserving exact 1-based physical starting line per logical record
    stream = io.StringIO(text, newline="")
    reader = csv.reader(stream)

    try:
        header_line = reader.line_num + 1
        headers = next(reader)
    except StopIteration:
        headers = []
        header_line = 1
    except csv.Error as exc:
        issues.append(
            Issue(
                gate="encoding",
                severity="ERROR",
                rule="CSV_PARSE_ERROR",
                line=reader.line_num + 1,
                column="(file)",
                value="",
                message=f"CSV header parse error: {exc}",
                hint="Check for unescaped double quotes in the header row.",
            )
        )
        return _finalize_report(filename, len(raw), encoding_label, 0, 0, 0, issues)

    # Check header control characters
    for h_idx, h_val in enumerate(headers):
        ctrl = _find_control_chars(h_val)
        if ctrl:
            issues.append(
                Issue(
                    gate="encoding",
                    severity="ERROR",
                    rule="CONTROL_CHAR_HEADER",
                    line=header_line,
                    column=h_val.strip() or f"col_{h_idx + 1}",
                    value=_truncate(h_val),
                    message=f"Header contains invisible/control character(s): {', '.join(ctrl)}",
                    hint="Clean header names to plain ASCII without zero-width or control characters.",
                )
            )

    col_map, fuzzy_hits = _resolve_columns(headers)
    expected_col_count = len(headers)

    # Gate 2A: Required headers check
    for req in REQUIRED_COLUMNS:
        idx = col_map.get(req)
        if idx is None:
            issues.append(
                Issue(
                    gate="structure",
                    severity="ERROR",
                    rule="MISSING_REQUIRED_COLUMN",
                    line=header_line,
                    column=req,
                    value="",
                    message=f"Missing required Shopify column '{req}'",
                    hint=f"Add exact header '{req}' (case-sensitive in Shopify Admin CSV).",
                )
            )
        elif req in fuzzy_hits:
            actual = fuzzy_hits[req]
            issues.append(
                Issue(
                    gate="structure",
                    severity="ERROR",
                    rule="HEADER_CASING_OR_SPACE",
                    line=header_line,
                    column=req,
                    value=repr(actual),
                    message=f"Header {actual!r} does not exactly match required '{req}' (extra spaces or wrong case)",
                    hint=f"Rename column header cleanly to '{req}'.",
                )
            )
        else:
            actual = headers[idx]
            if actual != req:
                issues.append(
                    Issue(
                        gate="structure",
                        severity="WARN",
                        rule="MATRIXIFY_ALIAS_HEADER",
                        line=header_line,
                        column=req,
                        value=actual,
                        message=f"Using Matrixify alias '{actual}' instead of native Shopify header '{req}'",
                        hint=f"OK for Matrixify; rename to '{req}' if importing via native Shopify Admin.",
                    )
                )

    def _cell(row: List[str], col_name: str) -> str:
        idx = col_map.get(col_name)
        if idx is None or idx >= len(row):
            return ""
        return row[idx]

    # Row-level tracking state
    data_row_count = 0
    unique_handles = set()
    unique_skus = set()
    closed_handles: Dict[str, int] = {}  # handle -> last line of previous block
    current_handle: Optional[str] = None
    current_handle_last_line: int = 0
    seen_handles_first_row: Dict[str, int] = {}
    sku_first_line: Dict[str, int] = {}
    sku_lower_first: Dict[str, Tuple[str, int]] = {}
    handle_format_warned = set()

    while True:
        start_line = reader.line_num + 1
        try:
            row = next(reader)
        except StopIteration:
            break
        except csv.Error as exc:
            issues.append(
                Issue(
                    gate="encoding",
                    severity="ERROR",
                    rule="CSV_PARSE_ERROR",
                    line=start_line,
                    column="(row)",
                    value="",
                    message=f"Malformed CSV record (likely unclosed quote or stray newline): {exc}",
                    hint="Escape internal double quotes as \"\" and ensure multiline HTML cells are wrapped in quotes.",
                )
            )
            break

        # Empty / blank row check
        if not row or all(cell.strip() == "" for cell in row):
            issues.append(
                Issue(
                    gate="encoding",
                    severity="WARN",
                    rule="BLANK_ROW",
                    line=start_line,
                    column="(row)",
                    value="",
                    message="Blank/whitespace-only row inside CSV",
                    hint="Remove empty rows; some importers stop parsing or throw Handle errors on blank lines.",
                )
            )
            continue

        data_row_count += 1

        # Column count mismatch check
        if len(row) != expected_col_count:
            issues.append(
                Issue(
                    gate="encoding",
                    severity="ERROR",
                    rule="COLUMN_COUNT_MISMATCH",
                    line=start_line,
                    column="(row)",
                    value=f"{len(row)} cols (expected {expected_col_count})",
                    message=f"Row has {len(row)} columns, but header has {expected_col_count} (unquoted comma or broken line break)",
                    hint="Inspect this line for unescaped commas or broken quotes in Title / Body (HTML).",
                )
            )

        # Gate 1B: Cell-level control chars, replacement char, mojibake
        for c_idx, cell_val in enumerate(row):
            if not cell_val:
                continue
            col_label = headers[c_idx].strip() if c_idx < len(headers) else f"col_{c_idx + 1}"

            ctrl = _find_control_chars(cell_val)
            if ctrl:
                issues.append(
                    Issue(
                        gate="encoding",
                        severity="ERROR",
                        rule="INVISIBLE_CONTROL_CHAR",
                        line=start_line,
                        column=col_label,
                        value=_truncate(cell_val),
                        message=f"Invisible or control character(s) detected: {', '.join(ctrl)}",
                        hint="Strip zero-width spaces and C0/C1 control characters before import.",
                    )
                )

            if "\ufffd" in cell_val and start_line not in bad_utf8_lines:
                issues.append(
                    Issue(
                        gate="encoding",
                        severity="ERROR",
                        rule="REPLACEMENT_CHAR",
                        line=start_line,
                        column=col_label,
                        value=_truncate(cell_val),
                        message="Contains Unicode replacement character U+FFFD (previously corrupted text)",
                        hint="Restore original characters from source ERP/supplier sheet.",
                    )
                )

            mojibake_hit = MOJIBAKE_RE.search(cell_val)
            if mojibake_hit:
                issues.append(
                    Issue(
                        gate="encoding",
                        severity="ERROR",
                        rule="MOJIBAKE_TEXT",
                        line=start_line,
                        column=col_label,
                        value=_truncate(cell_val),
                        message=f"Suspected encoding mojibake sequence '{mojibake_hit.group(0)}' (UTF-8 misread as Latin-1/CP1252)",
                        hint="Fix double-encoded text (e.g. 'Ã©' -> 'é', 'â€™' -> '’') before publishing live.",
                    )
                )

        # NBSP in critical machine-parsed columns
        for strict_col in ("Handle", "Variant SKU", "Variant Price", "Variant Compare At Price"):
            raw_cell = _cell(row, strict_col)
            if "\u00a0" in raw_cell:
                issues.append(
                    Issue(
                        gate="encoding",
                        severity="ERROR",
                        rule="NBSP_IN_KEY_FIELD",
                        line=start_line,
                        column=strict_col,
                        value=_truncate(raw_cell),
                        message=f"Non-breaking space (U+00A0) inside '{strict_col}' silently breaks SKU matching or numeric parsing",
                        hint="Replace U+00A0 with regular space or strip whitespace.",
                    )
                )

        # Gate 2B: Handle structure & contiguous grouping
        raw_handle = _cell(row, "Handle")
        handle = raw_handle.strip()
        title = _cell(row, "Title").strip()
        command = _cell(row, "Command").strip().upper()

        if not handle:
            issues.append(
                Issue(
                    gate="structure",
                    severity="ERROR",
                    rule="MISSING_HANDLE",
                    line=start_line,
                    column="Handle",
                    value="",
                    message="Row is missing a Handle (Shopify requires Handle on every product/variant/image row)",
                    hint="Populate Handle to attach this row to its parent product.",
                )
            )
        else:
            unique_handles.add(handle)
            if handle != raw_handle:
                issues.append(
                    Issue(
                        gate="structure",
                        severity="WARN",
                        rule="HANDLE_WHITESPACE",
                        line=start_line,
                        column="Handle",
                        value=repr(raw_handle),
                        message="Handle has leading or trailing whitespace",
                        hint="Trim spaces from Handle so variant rows group reliably.",
                    )
                )

            if handle not in handle_format_warned and not HANDLE_VALID_RE.match(handle):
                handle_format_warned.add(handle)
                issues.append(
                    Issue(
                        gate="structure",
                        severity="WARN",
                        rule="HANDLE_NON_SLUG",
                        line=start_line,
                        column="Handle",
                        value=_truncate(handle),
                        message="Handle contains uppercase letters, spaces, or non-slug characters",
                        hint="Use lowercase ASCII letters, digits, and hyphens (Shopify auto-rewrites handles otherwise).",
                    )
                )

            if current_handle is None:
                current_handle = handle
                current_handle_last_line = start_line
            elif handle != current_handle:
                closed_handles[current_handle] = current_handle_last_line
                if handle in closed_handles:
                    prev_end = closed_handles[handle]
                    issues.append(
                        Issue(
                            gate="structure",
                            severity="ERROR",
                            rule="SPLIT_HANDLE_BLOCK",
                            line=start_line,
                            column="Handle",
                            value=_truncate(handle),
                            message=f"Non-contiguous Handle '{handle}' reappears after block ended at line {prev_end}",
                            hint="Sort/group all rows for the same Handle consecutively; scattered rows overwrite or drop variants.",
                        )
                    )
                current_handle = handle
                current_handle_last_line = start_line
            else:
                current_handle_last_line = start_line

            if handle not in seen_handles_first_row:
                seen_handles_first_row[handle] = start_line
                if not title and command not in ("DELETE", "UPDATE"):
                    issues.append(
                        Issue(
                            gate="structure",
                            severity="ERROR",
                            rule="MISSING_TITLE_FIRST_ROW",
                            line=start_line,
                            column="Title",
                            value=f"handle={handle}",
                            message=f"First row for Handle '{handle}' is missing Title",
                            hint="Every new product's first CSV row must include Title.",
                        )
                    )

        # Gate 3: SKU & Pricing Integrity
        raw_sku = _cell(row, "Variant SKU")
        sku = raw_sku.strip()
        raw_price = _cell(row, "Variant Price")
        price_str = raw_price.strip()
        raw_compare = _cell(row, "Variant Compare At Price")
        compare_str = raw_compare.strip()
        img_src = _cell(row, "Image Src").strip()
        opt1 = _cell(row, "Option1 Value").strip()
        opt2 = _cell(row, "Option2 Value").strip()
        opt3 = _cell(row, "Option3 Value").strip()

        is_first_product_row = bool(handle and seen_handles_first_row.get(handle) == start_line)
        is_image_only_row = (
            not is_first_product_row
            and bool(img_src)
            and not sku
            and not price_str
            and not compare_str
            and not opt1
            and not opt2
            and not opt3
            and not title
        )

        if sku:
            unique_skus.add(sku)
            if sku != raw_sku:
                issues.append(
                    Issue(
                        gate="sku_pricing",
                        severity="WARN",
                        rule="SKU_WHITESPACE",
                        line=start_line,
                        column="Variant SKU",
                        value=repr(raw_sku),
                        message=f"SKU {raw_sku!r} has leading or trailing whitespace",
                        hint="Trim SKU whitespace to avoid broken fulfillment/ERP sync.",
                    )
                )

            if sku in sku_first_line:
                issues.append(
                    Issue(
                        gate="sku_pricing",
                        severity="ERROR",
                        rule="DUPLICATE_SKU",
                        line=start_line,
                        column="Variant SKU",
                        value=_truncate(sku),
                        message=f"Duplicate Variant SKU '{sku}' (already used on line {sku_first_line[sku]})",
                        hint="Assign a unique SKU per variant to prevent inventory collisions and 3PL sync errors.",
                    )
                )
            else:
                sku_first_line[sku] = start_line
                sku_low = sku.lower()
                if sku_low in sku_lower_first and sku_lower_first[sku_low][0] != sku:
                    orig_sku, orig_line = sku_lower_first[sku_low]
                    issues.append(
                        Issue(
                            gate="sku_pricing",
                            severity="WARN",
                            rule="SKU_CASE_COLLISION",
                            line=start_line,
                            column="Variant SKU",
                            value=_truncate(sku),
                            message=f"SKU '{sku}' collides case-insensitively with '{orig_sku}' on line {orig_line}",
                            hint="Normalize SKU casing; many ERPs and spreadsheets treat SKUs case-insensitively.",
                        )
                    )
                else:
                    sku_lower_first[sku_low] = (sku, start_line)

        parsed_price: Optional[Decimal] = None
        if not is_image_only_row and command != "DELETE":
            if not price_str:
                if is_first_product_row or sku or opt1 or opt2 or opt3:
                    issues.append(
                        Issue(
                            gate="sku_pricing",
                            severity="ERROR",
                            rule="MISSING_PRICE",
                            line=start_line,
                            column="Variant Price",
                            value=f"sku={sku or '(blank)'}",
                            message="Variant row is missing Variant Price",
                            hint="Provide a plain dot-decimal number (e.g. 29.99) for every variant row.",
                        )
                    )
            else:
                if not PLAIN_NUMBER_RE.match(price_str):
                    issues.append(
                        Issue(
                            gate="sku_pricing",
                            severity="ERROR",
                            rule="NON_NUMERIC_PRICE",
                            line=start_line,
                            column="Variant Price",
                            value=_truncate(price_str),
                            message=f"Invalid Variant Price '{price_str}' (must be plain dot-decimal without currency symbols or commas)",
                            hint="Strip currency symbols/commas (e.g. '$48.00' or '48,00' -> '48.00').",
                        )
                    )
                else:
                    try:
                        parsed_price = Decimal(price_str)
                        if parsed_price < 0:
                            issues.append(
                                Issue(
                                    gate="sku_pricing",
                                    severity="ERROR",
                                    rule="NEGATIVE_PRICE",
                                    line=start_line,
                                    column="Variant Price",
                                    value=price_str,
                                    message=f"Negative Variant Price ({price_str}) is rejected by Shopify",
                                    hint="Set Variant Price to 0.00 or a positive decimal value.",
                                )
                            )
                        elif parsed_price == 0:
                            issues.append(
                                Issue(
                                    gate="sku_pricing",
                                    severity="WARN",
                                    rule="ZERO_PRICE",
                                    line=start_line,
                                    column="Variant Price",
                                    value=price_str,
                                    message="Variant Price is 0 (verify intentional free item/sample)",
                                    hint="Confirm 0.00 pricing is intentional before publishing live.",
                                )
                            )
                    except InvalidOperation:
                        issues.append(
                            Issue(
                                gate="sku_pricing",
                                severity="ERROR",
                                rule="NON_NUMERIC_PRICE",
                                line=start_line,
                                column="Variant Price",
                                value=_truncate(price_str),
                                message=f"Unparseable Variant Price '{price_str}'",
                                hint="Use standard decimal digits only (e.g. 19.95).",
                            )
                        )

        if compare_str:
            if not PLAIN_NUMBER_RE.match(compare_str):
                issues.append(
                    Issue(
                        gate="sku_pricing",
                        severity="ERROR",
                        rule="NON_NUMERIC_COMPARE_PRICE",
                        line=start_line,
                        column="Variant Compare At Price",
                        value=_truncate(compare_str),
                        message=f"Invalid Variant Compare At Price '{compare_str}'",
                        hint="Use a plain dot-decimal number higher than Variant Price, or leave blank.",
                    )
                )
            else:
                try:
                    parsed_compare = Decimal(compare_str)
                    if parsed_compare < 0:
                        issues.append(
                            Issue(
                                gate="sku_pricing",
                                severity="ERROR",
                                rule="NEGATIVE_COMPARE_PRICE",
                                line=start_line,
                                column="Variant Compare At Price",
                                value=compare_str,
                                message=f"Negative Variant Compare At Price ({compare_str})",
                                hint="Leave blank or enter a positive retail/MSRP value.",
                            )
                        )
                    elif parsed_price is not None and parsed_compare < parsed_price:
                        issues.append(
                            Issue(
                                gate="sku_pricing",
                                severity="ERROR",
                                rule="COMPARE_PRICE_INVERTED",
                                line=start_line,
                                column="Variant Compare At Price",
                                value=f"compare={compare_str} < price={price_str}",
                                message=f"Compare-at-price ({compare_str}) is lower than Variant Price ({price_str})",
                                hint="Compare-at-price must exceed Variant Price to display a valid sale markdown, or leave blank.",
                            )
                        )
                    elif parsed_price is not None and parsed_compare == parsed_price:
                        issues.append(
                            Issue(
                                gate="sku_pricing",
                                severity="WARN",
                                rule="COMPARE_PRICE_EQUAL",
                                line=start_line,
                                column="Variant Compare At Price",
                                value=f"compare={compare_str} == price={price_str}",
                                message=f"Compare-at-price ({compare_str}) equals Variant Price ({price_str})",
                                hint="Clear Compare-at-price when item is not on sale.",
                            )
                        )
                except InvalidOperation:
                    issues.append(
                        Issue(
                            gate="sku_pricing",
                            severity="ERROR",
                            rule="NON_NUMERIC_COMPARE_PRICE",
                            line=start_line,
                            column="Variant Compare At Price",
                            value=_truncate(compare_str),
                            message=f"Unparseable Variant Compare At Price '{compare_str}'",
                            hint="Use plain decimal digits or leave blank.",
                        )
                    )

        # Gate 4: Media URLs & SEO limits
        for img_col in ("Image Src", "Variant Image"):
            raw_img_field = _cell(row, img_col)
            if not raw_img_field.strip():
                continue
            # Support Matrixify semicolon-delimited multi-URL cells
            url_parts = raw_img_field.split(";") if ";" in raw_img_field else [raw_img_field]
            for part in url_parts:
                if not part.strip():
                    continue
                res = _validate_image_url(part)
                if res is not None:
                    sev, rule, detail = res
                    issues.append(
                        Issue(
                            gate="media_seo",
                            severity=sev,
                            rule=rule,
                            line=start_line,
                            column=img_col,
                            value=_truncate(part.strip()),
                            message=detail,
                            hint="Host images on a direct public HTTPS CDN URL (avoid Drive/Dropbox share pages and relative paths).",
                        )
                    )

        seo_title = _cell(row, "SEO Title").strip()
        if seo_title and len(seo_title) > SEO_TITLE_MAX:
            issues.append(
                Issue(
                    gate="media_seo",
                    severity="WARN",
                    rule="SEO_TITLE_TOO_LONG",
                    line=start_line,
                    column="SEO Title",
                    value=f"{len(seo_title)} chars (max {SEO_TITLE_MAX})",
                    message=f"SEO Title is {len(seo_title)} characters (exceeds Shopify/SERP {SEO_TITLE_MAX}-char threshold)",
                    hint=f"Trim SEO Title to <= {SEO_TITLE_MAX} characters to avoid search truncation.",
                )
            )

        seo_desc = _cell(row, "SEO Description").strip()
        if seo_desc and len(seo_desc) > SEO_DESC_MAX:
            issues.append(
                Issue(
                    gate="media_seo",
                    severity="WARN",
                    rule="SEO_DESC_TOO_LONG",
                    line=start_line,
                    column="SEO Description",
                    value=f"{len(seo_desc)} chars (max {SEO_DESC_MAX})",
                    message=f"SEO Description is {len(seo_desc)} characters (exceeds {SEO_DESC_MAX}-char SERP threshold)",
                    hint=f"Trim SEO Description to <= {SEO_DESC_MAX} characters.",
                )
            )

    return _finalize_report(
        filename=filename,
        size_bytes=len(raw),
        encoding_label=encoding_label,
        rows=data_row_count,
        handles=len(unique_handles),
        skus=len(unique_skus),
        issues=issues,
    )


def _finalize_report(
    filename: str,
    size_bytes: int,
    encoding_label: str,
    rows: int,
    handles: int,
    skus: int,
    issues: List[Issue],
) -> Dict[str, Any]:
    gates: Dict[str, Dict[str, Any]] = {}
    total_errors = 0
    total_warnings = 0

    for g in GATE_ORDER:
        g_issues = [i for i in issues if i.gate == g]
        g_err = sum(1 for i in g_issues if i.severity == "ERROR")
        g_warn = sum(1 for i in g_issues if i.severity == "WARN")
        total_errors += g_err
        total_warnings += g_warn
        status = "FAIL" if g_err > 0 else ("WARN" if g_warn > 0 else "PASS")
        gates[g] = {
            "label": GATE_LABELS[g],
            "status": status,
            "errors": g_err,
            "warnings": g_warn,
        }

    overall = "FAIL" if total_errors > 0 else ("WARN" if total_warnings > 0 else "PASS")

    return {
        "tool": "shopify-csv-preflight-lite",
        "version": __version__,
        "file": filename,
        "size_bytes": size_bytes,
        "encoding": encoding_label,
        "summary": {
            "status": overall,
            "data_rows": rows,
            "unique_handles": handles,
            "unique_skus": skus,
            "errors": total_errors,
            "warnings": total_warnings,
        },
        "gates": gates,
        "issues": [asdict(i) for i in issues],
    }


def analyze_file(path: Path) -> Dict[str, Any]:
    raw = path.read_bytes()
    return analyze_bytes(raw, filename=str(path))


def format_terminal_report(
    report: Dict[str, Any],
    use_color: bool = True,
    max_issues: int = 50,
) -> str:
    def _c(code: str, txt: str) -> str:
        if not use_color:
            return txt
        return f"\033[{code}m{txt}\033[0m"

    def _badge(status: str) -> str:
        if status == "PASS":
            return _c("32;1", "[PASS]")
        if status == "WARN":
            return _c("33;1", "[WARN]")
        return _c("31;1", "[FAIL]")

    s = report["summary"]
    lines: List[str] = []
    lines.append(_c("1", f"shopify-csv-preflight-lite v{report['version']}"))
    lines.append("-" * 68)
    lines.append(
        f"File     : {report['file']} ({report['size_bytes']:,} bytes · {report['encoding']})"
    )
    lines.append(
        f"Catalog  : {s['data_rows']} rows · {s['unique_handles']} handles · {s['unique_skus']} unique SKUs"
    )
    lines.append(
        f"Verdict  : {_badge(s['status'])}  {s['errors']} error(s), {s['warnings']} warning(s)"
    )
    lines.append("")
    lines.append(_c("1", "4-Gate Summary"))
    for g in GATE_ORDER:
        gd = report["gates"][g]
        lines.append(
            f"  {_badge(gd['status'])}  {gd['label']:<38}  err={gd['errors']:<3} warn={gd['warnings']}"
        )

    issues = report["issues"]
    if issues:
        lines.append("")
        shown = issues if max_issues <= 0 else issues[:max_issues]
        lines.append(_c("1", f"Diagnostics ({len(shown)} of {len(issues)} shown)"))
        for item in shown:
            sev_tag = (
                _c("31;1", "ERR ") if item["severity"] == "ERROR" else _c("33;1", "WARN")
            )
            loc = f"L{item['line']}" if item["line"] > 0 else "FILE"
            val_part = f" [{item['value']}]" if item["value"] else ""
            lines.append(
                f"  {sev_tag} {loc:<5} {item['column']:<24} {item['rule']}{val_part}"
            )
            lines.append(f"       {item['message']}")
        if max_issues > 0 and len(issues) > max_issues:
            lines.append(
                f"  ... {len(issues) - max_issues} more issue(s) omitted (pass --max-issues 0 or --json to view all)."
            )
    else:
        lines.append("")
        lines.append(_c("32", "All 4 preflight gates passed. No blocking defects found."))

    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="preflight.py",
        description="Read-only preflight validator for Shopify Product and Matrixify CSV exports.",
    )
    parser.add_argument("csv_file", help="Path to Shopify / Matrixify CSV file")
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_stdout",
        help="Output machine-readable JSON report to stdout",
    )
    parser.add_argument(
        "--json-out",
        metavar="PATH",
        help="Write JSON summary report to PATH while printing terminal report",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 1 when warnings are present (default: fail on errors only)",
    )
    parser.add_argument(
        "--max-issues",
        type=int,
        default=50,
        help="Max issue rows printed in terminal mode (0 = unlimited, default: 50)",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI color codes in terminal output",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    csv_path = Path(args.csv_file)
    if not csv_path.is_file():
        sys.stderr.write(f"error: file not found: {csv_path}\n")
        return 2

    report = analyze_file(csv_path)

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if args.json_stdout:
        sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    else:
        use_color = (
            not args.no_color
            and os.environ.get("NO_COLOR") is None
            and sys.stdout.isatty()
        )
        sys.stdout.write(
            format_terminal_report(report, use_color=use_color, max_issues=args.max_issues) + "\n"
        )

    errors = report["summary"]["errors"]
    warnings = report["summary"]["warnings"]
    if errors > 0 or (args.strict and warnings > 0):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
