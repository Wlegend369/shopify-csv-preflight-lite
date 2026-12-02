#!/usr/bin/env python3
"""Unit tests for shopify-csv-preflight-lite (zero external dependencies)."""

import sys

sys.dont_write_bytecode = True

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import preflight


CLEAN_HEADER = (
    "Handle,Title,Body (HTML),Vendor,Option1 Name,Option1 Value,"
    "Variant SKU,Variant Price,Variant Compare At Price,"
    "Image Src,Variant Image,SEO Title,SEO Description"
)


class TestPreflightGates(unittest.TestCase):
    def test_01_clean_catalog_passes_all_gates(self):
        csv_text = "\n".join(
            [
                CLEAN_HEADER,
                (
                    'pour-over-kettle,Gooseneck Kettle,"<p>Precision spout.\nLine 2 in HTML.</p>",'
                    'Kanso,Finish,Matte Black,KN-KET-BLK,68.00,82.00,'
                    'https://cdn.example.com/kettle-blk.jpg,,Gooseneck Kettle | Kanso,'
                    'Balanced 900ml stainless steel gooseneck kettle for pour-over brewing.'
                ),
                (
                    'pour-over-kettle,,,,Finish,Brushed Steel,KN-KET-STL,68.00,,'
                    'https://cdn.example.com/kettle-stl.jpg,https://cdn.example.com/kettle-stl.jpg,,'
                ),
                # Pure extra-image row (valid Shopify format: no SKU/price/options)
                'pour-over-kettle,,,,,,,,,https://cdn.example.com/kettle-detail.jpg,,,',
            ]
        )
        rep = preflight.analyze_bytes(csv_text.encode("utf-8"), "clean.csv")
        self.assertEqual(rep["summary"]["status"], "PASS")
        self.assertEqual(rep["summary"]["errors"], 0)
        self.assertEqual(rep["summary"]["warnings"], 0)
        self.assertEqual(rep["summary"]["data_rows"], 3)
        self.assertEqual(rep["summary"]["unique_handles"], 1)
        self.assertEqual(rep["summary"]["unique_skus"], 2)
        for gate_info in rep["gates"].values():
            self.assertEqual(gate_info["status"], "PASS")

    def test_02_utf8_bom_detected_without_breaking_headers(self):
        csv_bytes = b"\xef\xbb\xbf" + (
            "Handle,Title,Variant SKU,Variant Price\n"
            "oak-tray,Oak Tray,OT-001,24.50\n"
        ).encode("utf-8")
        rep = preflight.analyze_bytes(csv_bytes, "bom.csv")
        rules = [i["rule"] for i in rep["issues"]]
        self.assertIn("UTF8_BOM", rules)
        self.assertEqual(rep["gates"]["encoding"]["status"], "FAIL")
        # Even with BOM, structure/pricing should still parse Handle cleanly
        self.assertEqual(rep["gates"]["structure"]["status"], "PASS")
        self.assertEqual(rep["gates"]["sku_pricing"]["status"], "PASS")

    def test_03_invalid_utf8_cp1252_and_mojibake_and_invisible_chars(self):
        # Line 2 has raw CP1252 smart quote (0x93/0x94) -> invalid UTF-8 bytes
        # Line 3 has double-encoded mojibake ("CafÃ©") and zero-width space U+200B
        # Line 4 has NBSP inside Variant SKU
        raw = (
            b"Handle,Title,Variant SKU,Variant Price\n"
            b"barista-cloth,\x93Barista\x94 Cloth,BC-01,12.00\n"
            + "cafe-mug,CafÃ© Mug\u200b,CM-01,18.00\n".encode("utf-8")
            + "tea-scoop,Tea Scoop,TS\u00a001,9.50\n".encode("utf-8")
        )
        rep = preflight.analyze_bytes(raw, "garbled.csv")
        rules = {i["rule"] for i in rep["issues"]}
        self.assertIn("INVALID_UTF8_BYTES", rules)
        self.assertIn("MOJIBAKE_TEXT", rules)
        self.assertIn("INVISIBLE_CONTROL_CHAR", rules)
        self.assertIn("NBSP_IN_KEY_FIELD", rules)
        # Verify exact physical line tracking for invalid UTF-8
        utf8_issue = next(i for i in rep["issues"] if i["rule"] == "INVALID_UTF8_BYTES")
        self.assertEqual(utf8_issue["line"], 2)

    def test_04_blank_rows_and_ragged_column_count(self):
        csv_text = (
            "Handle,Title,Variant SKU,Variant Price\n"
            "cup-a,Cup A,CA-01,15.00\n"
            "\n"
            "   , , ,\n"
            "cup-b,Cup B,CB-01,16.00,EXTRA_UNQUOTED_COL\n"
        )
        rep = preflight.analyze_bytes(csv_text.encode("utf-8"), "ragged.csv")
        rules = [i["rule"] for i in rep["issues"]]
        self.assertEqual(rules.count("BLANK_ROW"), 2)
        self.assertIn("COLUMN_COUNT_MISMATCH", rules)
        mismatch = next(i for i in rep["issues"] if i["rule"] == "COLUMN_COUNT_MISMATCH")
        self.assertEqual(mismatch["line"], 5)

    def test_05_missing_required_columns_and_header_spacing(self):
        csv_text = (
            "Handle, Title ,Variant SKU\n"
            "item-1,Item One,IT-1\n"
        )
        rep = preflight.analyze_bytes(csv_text.encode("utf-8"), "missing_cols.csv")
        rules = {i["rule"] for i in rep["issues"]}
        self.assertIn("MISSING_REQUIRED_COLUMN", rules)
        self.assertIn("HEADER_CASING_OR_SPACE", rules)
        missing = next(i for i in rep["issues"] if i["rule"] == "MISSING_REQUIRED_COLUMN")
        self.assertEqual(missing["column"], "Variant Price")

    def test_06_non_contiguous_split_handle_blocks(self):
        csv_text = (
            "Handle,Title,Option1 Value,Variant SKU,Variant Price\n"
            "ceramic-dripper,Ceramic Dripper,White,CD-WHT,34.00\n"
            "ceramic-dripper,,Black,CD-BLK,34.00\n"
            "glass-server,Glass Server,500ml,GS-500,28.00\n"
            "ceramic-dripper,,Sand,CD-SND,36.00\n"
        )
        rep = preflight.analyze_bytes(csv_text.encode("utf-8"), "split_handle.csv")
        split_issues = [i for i in rep["issues"] if i["rule"] == "SPLIT_HANDLE_BLOCK"]
        self.assertEqual(len(split_issues), 1)
        self.assertEqual(split_issues[0]["line"], 5)
        self.assertIn("ceramic-dripper", split_issues[0]["message"])

    def test_07_missing_handle_and_missing_first_row_title(self):
        csv_text = (
            "Handle,Title,Variant SKU,Variant Price\n"
            ",Orphan Row,ORP-1,10.00\n"
            "untitled-item,,UNT-1,20.00\n"
            "Bad Handle Name,Good Title,BHN-1,25.00\n"
        )
        rep = preflight.analyze_bytes(csv_text.encode("utf-8"), "structure_defs.csv")
        rules = {i["rule"] for i in rep["issues"]}
        self.assertIn("MISSING_HANDLE", rules)
        self.assertIn("MISSING_TITLE_FIRST_ROW", rules)
        self.assertIn("HANDLE_NON_SLUG", rules)

    def test_08_duplicate_sku_and_case_collision(self):
        csv_text = (
            "Handle,Title,Variant SKU,Variant Price\n"
            "prod-a,Prod A,SKU-100,19.00\n"
            "prod-b,Prod B,SKU-100,21.00\n"
            "prod-c,Prod C,sku-100,22.00\n"
        )
        rep = preflight.analyze_bytes(csv_text.encode("utf-8"), "dup_sku.csv")
        dup = [i for i in rep["issues"] if i["rule"] == "DUPLICATE_SKU"]
        case_warn = [i for i in rep["issues"] if i["rule"] == "SKU_CASE_COLLISION"]
        self.assertEqual(len(dup), 1)
        self.assertEqual(dup[0]["line"], 3)
        self.assertEqual(len(case_warn), 1)
        self.assertEqual(case_warn[0]["line"], 4)

    def test_09_non_numeric_negative_and_inverted_compare_prices(self):
        csv_text = (
            "Handle,Title,Variant SKU,Variant Price,Variant Compare At Price\n"
            "item-currency,Currency Price,IC-1,$49.99,\n"
            "item-comma,Euro Comma,IC-2,\"29,50\",\n"
            "item-neg,Negative Price,IC-3,-5.00,\n"
            "item-inv,Inverted Sale,IC-4,42.00,32.00\n"
            "item-eq,Equal Compare,IC-5,30.00,30.00\n"
            "item-free,Free Sample,IC-6,0.00,\n"
        )
        rep = preflight.analyze_bytes(csv_text.encode("utf-8"), "pricing.csv")
        rules = [i["rule"] for i in rep["issues"]]
        self.assertEqual(rules.count("NON_NUMERIC_PRICE"), 2)
        self.assertIn("NEGATIVE_PRICE", rules)
        self.assertIn("COMPARE_PRICE_INVERTED", rules)
        self.assertIn("COMPARE_PRICE_EQUAL", rules)
        self.assertIn("ZERO_PRICE", rules)
        self.assertEqual(rep["gates"]["sku_pricing"]["status"], "FAIL")

    def test_10_invalid_image_urls_and_drive_dropbox_and_http_warn(self):
        csv_text = (
            "Handle,Title,Variant SKU,Variant Price,Image Src,Variant Image\n"
            "img-1,Drive Image,IM-1,20.00,https://drive.google.com/file/d/1abcXYZ/view?usp=sharing,\n"
            "img-2,Relative Path,IM-2,20.00,/images/mug.jpg,\n"
            "img-3,Spaces URL,IM-3,20.00,https://cdn.example.com/my mug.jpg,\n"
            "img-4,HTTP Warn,IM-4,20.00,http://cdn.example.com/legacy.jpg,\n"
            "img-5,Matrixify Multi,IM-5,20.00,https://cdn.example.com/ok.jpg; https://www.dropbox.com/s/abc123/shot.jpg?dl=0,\n"
            "img-6,Bad Variant Img,IM-6,20.00,https://cdn.example.com/ok2.jpg,C:\\Users\\shop\\pic.png\n"
        )
        rep = preflight.analyze_bytes(csv_text.encode("utf-8"), "images.csv")
        rules = [i["rule"] for i in rep["issues"]]
        self.assertEqual(rules.count("IMAGE_URL_NON_DIRECT"), 2)
        self.assertEqual(rules.count("IMAGE_URL_NOT_ABSOLUTE"), 2)
        self.assertIn("IMAGE_URL_WHITESPACE", rules)
        self.assertIn("IMAGE_URL_INSECURE_HTTP", rules)
        self.assertEqual(rep["gates"]["media_seo"]["status"], "FAIL")

    def test_11_seo_title_and_description_overflow_limits(self):
        long_title = "A" * 71
        exact_title = "B" * 70
        long_desc = "C" * 161
        exact_desc = "D" * 160
        csv_text = (
            "Handle,Title,Variant SKU,Variant Price,SEO Title,SEO Description\n"
            f"seo-ok,SEO OK,SO-1,15.00,{exact_title},{exact_desc}\n"
            f"seo-bad,SEO Bad,SB-1,15.00,{long_title},{long_desc}\n"
        )
        rep = preflight.analyze_bytes(csv_text.encode("utf-8"), "seo.csv")
        self.assertEqual(rep["summary"]["errors"], 0)
        self.assertEqual(rep["summary"]["warnings"], 2)
        self.assertEqual(rep["gates"]["media_seo"]["status"], "WARN")
        rules = {i["rule"] for i in rep["issues"]}
        self.assertEqual(rules, {"SEO_TITLE_TOO_LONG", "SEO_DESC_TOO_LONG"})

    def test_12_matrixify_aliases_and_update_command_allowed(self):
        csv_text = (
            "Handle,Command,Title,SKU,Price,Compare At Price,"
            "Metafield: title_tag [string],Metafield: description_tag [string]\n"
            "existing-item,UPDATE,,EX-01,45.00,55.00,Short SEO Title,Short SEO description.\n"
        )
        rep = preflight.analyze_bytes(csv_text.encode("utf-8"), "matrixify.csv")
        # No errors: UPDATE allows blank Title; Matrixify aliases raise WARN only
        self.assertEqual(rep["summary"]["errors"], 0)
        alias_warns = [i for i in rep["issues"] if i["rule"] == "MATRIXIFY_ALIAS_HEADER"]
        self.assertEqual(len(alias_warns), 2)

    def test_13_empty_file_and_utf16_handled_gracefully(self):
        rep_empty = preflight.analyze_bytes(b"   \n\n", "empty.csv")
        self.assertEqual(rep_empty["summary"]["status"], "FAIL")
        self.assertEqual(rep_empty["issues"][0]["rule"], "EMPTY_FILE")

        utf16_bytes = "Handle,Title,Variant SKU,Variant Price\nh-1,Item,S-1,10.00\n".encode("utf-16")
        rep_u16 = preflight.analyze_bytes(utf16_bytes, "u16.csv")
        self.assertEqual(rep_u16["gates"]["encoding"]["status"], "FAIL")
        self.assertIn("UTF16_ENCODING", [i["rule"] for i in rep_u16["issues"]])

    def test_14_cli_json_stdout_and_exit_codes(self):
        script_path = Path(__file__).resolve().parent / "preflight.py"
        with tempfile.TemporaryDirectory() as td:
            clean_p = Path(td) / "clean.csv"
            clean_p.write_text(
                "Handle,Title,Variant SKU,Variant Price\n"
                "clean-mug,Clean Mug,CM-1,22.00\n",
                encoding="utf-8",
            )
            dirty_p = Path(td) / "dirty.csv"
            dirty_p.write_text(
                "Handle,Title,Variant SKU,Variant Price\n"
                "bad-mug,Bad Mug,BM-1,$22.00\n",
                encoding="utf-8",
            )
            warn_p = Path(td) / "warn.csv"
            warn_p.write_text(
                "Handle,Title,Variant SKU,Variant Price,SEO Title\n"
                f"warn-mug,Warn Mug,WM-1,22.00,{'X' * 75}\n",
                encoding="utf-8",
            )

            r_clean = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(script_path), str(clean_p), "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r_clean.returncode, 0)
            payload = json.loads(r_clean.stdout)
            self.assertEqual(payload["summary"]["status"], "PASS")

            r_dirty = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(script_path), str(dirty_p), "--no-color"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r_dirty.returncode, 1)
            self.assertIn("[FAIL]", r_dirty.stdout)
            self.assertIn("NON_NUMERIC_PRICE", r_dirty.stdout)

            r_warn = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(script_path), str(warn_p), "--strict"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r_warn.returncode, 1)

    def test_15_sample_dirty_15sku_triggers_all_four_gates(self):
        sample_p = Path(__file__).resolve().parent / "sample_dirty_15sku.csv"
        self.assertTrue(sample_p.is_file(), "sample_dirty_15sku.csv must exist")
        rep = preflight.analyze_file(sample_p)
        self.assertEqual(rep["summary"]["status"], "FAIL")
        self.assertEqual(rep["encoding"], "UTF-8 with BOM")
        for gate_name in preflight.GATE_ORDER:
            self.assertEqual(
                rep["gates"][gate_name]["status"],
                "FAIL",
                f"Expected sample CSV to trigger FAIL on gate {gate_name}",
            )
        rules = {i["rule"] for i in rep["issues"]}
        for expected_rule in (
            "UTF8_BOM",
            "MOJIBAKE_TEXT",
            "INVISIBLE_CONTROL_CHAR",
            "BLANK_ROW",
            "SPLIT_HANDLE_BLOCK",
            "MISSING_TITLE_FIRST_ROW",
            "DUPLICATE_SKU",
            "NON_NUMERIC_PRICE",
            "COMPARE_PRICE_INVERTED",
            "IMAGE_URL_NOT_ABSOLUTE",
            "IMAGE_URL_NON_DIRECT",
            "IMAGE_URL_WHITESPACE",
            "SEO_TITLE_TOO_LONG",
            "SEO_DESC_TOO_LONG",
        ):
            self.assertIn(expected_rule, rules)


if __name__ == "__main__":
    unittest.main(verbosity=2)
