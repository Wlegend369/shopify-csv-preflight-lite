# shopify-csv-preflight-lite

Zero-dependency MIT preflight validator for Shopify Product CSV and Matrixify exports. Runs 100% locally in your browser (zero file uploads, no signup) or as a single-file Python 3 CLI.

- **Try in browser (zero upload, 1-click 15-SKU dirty sample):** [https://catalogcleanse.com/#preflight](https://catalogcleanse.com/#preflight?utm_source=github&utm_medium=readme&utm_campaign=show_hn) *(static GitHub Pages mirror: [docs/index.html](https://wlegend369.github.io/shopify-csv-preflight-lite/))*
- **One-line local CLI test:**
  ```bash
  git clone https://github.com/Wlegend369/shopify-csv-preflight-lite.git && cd shopify-csv-preflight-lite && python3 -X utf8 -B preflight.py sample_dirty_15sku.csv
  ```

### Two-Layer Catalog Protection

| Layer | Scope & Timing | Tool | What It Catches & Does | Link |
| :--- | :--- | :--- | :--- | :--- |
| **Layer 1 · Pre-import** | Before you upload a CSV (human / staging step) | **This repo (Free MIT · Browser & CLI)** | Flags `$0`/non-numeric prices, inverted `compare_at_price`, empty/duplicate SKUs, split handles, BOM/mojibake, and broken Drive/Dropbox image URLs locally with zero uploads | [Run in browser](https://catalogcleanse.com/#preflight?utm_source=github&utm_medium=readme&utm_campaign=show_hn) |
| **Layer 2 · Post-import (3 AM ERP Sync)** | 24/7 on live store `products/update` webhooks | **CatalogCleanse Auto-Shield (Hosted)** | **3.05s** webhook kill-switch pulls `$0` / sudden price drops to `DRAFT`, clears inverted `compareAtPrice` to `null`, prevents echo ping-pong via a **60s Loop Guard**, uses `read_products`/`write_products` only, and routes via a **dedicated static IPv4 `/32`** for Shopify's 2027-01-01 IP Allowlist cutoff (48h read-only dry-run first) | [Auto-Shield specs](https://catalogcleanse.com/shield?utm_source=github&utm_medium=readme&utm_campaign=auto_shield) |

> **Want the server-side webhook logic in plain Node first?** Read the **49-line zero-dependency reference snippet** in [`examples/webhook-zero-price-guard-snippet.mjs`](examples/webhook-zero-price-guard-snippet.mjs) (raw-body HMAC-SHA256 verification + `price <= 0` / `compare_at_price < price` detection) and the [Shopify Custom App IP Allowlist 2026 / 2027-01-01 Static IPv4 Guide](https://catalogcleanse.com/guides/shopify-custom-app-ip-allowlist-2026-static-ipv4).

---

## Why this exists

Shopify Admin's built-in CSV importer and Matrixify imports fail in frustrating, often silent ways when supplier spreadsheets pass through Excel:

- **Silent image drops:** Google Drive `/file/d/.../view` share pages, Dropbox `?dl=0` pages, relative paths (`/images/mug.jpg`), or URLs containing raw spaces don't always abort the import — Shopify simply skips fetching the image and publishes products with blank galleries.
- **Broken variant grouping:** If someone sorts a sheet in Excel by SKU or Vendor instead of `Handle`, rows for the same product get split across non-contiguous lines. Shopify overwrites earlier variants or throws vague handle collision errors mid-import.
- **Invisible Excel byte traps:** Saving as "CSV UTF-8" in Excel prepends a UTF-8 BOM (`EF BB BF`) that turns `Handle` into `\ufeffHandle` in strict parsers; copying from PDFs or ERPs injects zero-width spaces (`U+200B`) or non-breaking spaces (`U+00A0`) into SKUs, breaking 3PL/WMS matching later; saving as Windows-1252 corrupts accents into mojibake (`CafÃ©`).
- **Pricing mistakes going live:** Currency symbols (`$68.00`), European decimal commas (`29,50`), duplicate SKUs, or inverted `Variant Compare At Price` values (`49.00 < 58.00`) either reject the batch or render broken markdown badges on the storefront.

`shopify-csv-preflight-lite` catches these four failure modes in milliseconds before you touch a live store.

---

## What the 4 gates check

| Gate | Scope | Rules checked |
| :--- | :--- | :--- |
| **Gate 1 · Encoding & Control Chars** | Raw bytes + CSV records | UTF-8 BOM (`EF BB BF`), UTF-16 BOM, invalid UTF-8 / CP1252 lines, double-encoded mojibake (`Ã©`, `â€™`, `Â®`), `U+FFFD` replacement chars, zero-width / C0 control chars, `U+00A0` NBSP in Handle/SKU/Price, blank lines, ragged column counts |
| **Gate 2 · Structure & Handle Blocks** | Headers + row grouping | Missing required columns (`Handle`, `Title`, `Variant SKU`, `Variant Price`), whitespace/casing header mismatches, Matrixify alias detection (`SKU`, `Price`), non-contiguous split `Handle` blocks, missing `Handle`, missing `Title` on first product row, non-slug handles |
| **Gate 3 · SKU & Pricing Integrity** | Variant identity & numbers | Exact duplicate `Variant SKU`, case-insensitive SKU collisions, SKU whitespace, missing price on variant rows (ignoring valid image-only rows), currency/comma/non-numeric prices, negative or zero prices, `Variant Compare At Price` inverted (`< Price`) or equal (`== Price`) |
| **Gate 4 · Media URLs & SEO Limits** | `Image Src` / `Variant Image` / SEO | Relative & local file paths, bad URL schemes/hosts, Google Drive & Dropbox non-direct share links, raw spaces in URLs, Matrixify semicolon-delimited image lists, insecure `http://` warnings, `SEO Title` > 70 chars, `SEO Description` > 160 chars |

---

## Quick start (CLI)

Requires Python 3.8+ (standard library only — no `pip install`, no virtualenv required).

```bash
git clone https://github.com/Wlegend369/shopify-csv-preflight-lite.git
cd shopify-csv-preflight-lite

# Run against the bundled 15-SKU sample catalog
python3 -X utf8 -B preflight.py sample_dirty_15sku.csv

# Machine-readable JSON output for CI pipelines
python3 -X utf8 -B preflight.py products.csv --json > report.json

# Fail on warnings as well as errors (exit code 1)
python3 -X utf8 -B preflight.py products.csv --strict
```

### Exit codes

- `0` — All 4 gates passed (or warnings only, unless `--strict` is set)
- `1` — One or more blocking `ERROR` findings (or `WARN` under `--strict`)
- `2` — File not found or invalid CLI arguments

---

## Real CLI output (`sample_dirty_15sku.csv`)

```text
shopify-csv-preflight-lite v1.0.0
--------------------------------------------------------------------
File     : sample_dirty_15sku.csv (3,647 bytes · UTF-8 with BOM)
Catalog  : 16 rows · 9 handles · 14 unique SKUs
Verdict  : [FAIL]  11 error(s), 6 warning(s)

4-Gate Summary
  [FAIL]  Gate 1 · Encoding & Control Chars       err=3   warn=1
  [FAIL]  Gate 2 · Structure & Handle Blocks      err=2   warn=1
  [FAIL]  Gate 3 · SKU & Pricing Integrity        err=3   warn=1
  [FAIL]  Gate 4 · Media URLs & SEO Limits        err=3   warn=3

Diagnostics (17 of 17 shown)
  ERR  L1    (file)                   UTF8_BOM [EF BB BF]
       UTF-8 BOM (EF BB BF) detected at byte 0; Excel CSV UTF-8 BOM breaks header matching in strict parsers
  ERR  L5    Title                    MOJIBAKE_TEXT [Stovetop Gooseneck Kettle (CafÃ© Edition)]
       Suspected encoding mojibake sequence 'Ã©' (UTF-8 misread as Latin-1/CP1252)
  ERR  L5    Variant Price            NON_NUMERIC_PRICE [$68.00]
       Invalid Variant Price '$68.00' (must be plain dot-decimal without currency symbols or commas)
  ERR  L5    Image Src                IMAGE_URL_NOT_ABSOLUTE [/images/kettle-900.jpg]
       Local or relative path instead of a public HTTPS URL (Shopify silently skips non-public paths)
  WARN L5    SEO Title                SEO_TITLE_TOO_LONG [80 chars (max 70)]
       SEO Title is 80 characters (exceeds Shopify/SERP 70-char threshold)
  WARN L5    SEO Description          SEO_DESC_TOO_LONG [168 chars (max 160)]
       SEO Description is 168 characters (exceeds 160-char SERP threshold)
  ERR  L6    Variant Compare At Price COMPARE_PRICE_INVERTED [compare=49.00 < price=58.00]
       Compare-at-price (49.00) is lower than Variant Price (58.00)
  ERR  L6    Image Src                IMAGE_URL_NON_DIRECT [https://drive.google.com/file/d/1xK9pLmNqR2vW/view?usp=sharing]
       Google Drive preview link (not a direct image file)
  WARN L8    Variant Compare At Price COMPARE_PRICE_EQUAL [compare=24.00 == price=24.00]
       Compare-at-price (24.00) equals Variant Price (24.00)
  WARN L8    Image Src                IMAGE_URL_INSECURE_HTTP [http://cdn.kansogoods.com/server-360.jpg]
       Uses http:// instead of https:// (may fail fetch or trigger mixed-content warnings)
  WARN L9    (row)                    BLANK_ROW
       Blank/whitespace-only row inside CSV
  WARN L10   Handle                   HANDLE_NON_SLUG [Walnut Tamper Base]
       Handle contains uppercase letters, spaces, or non-slug characters
  ERR  L11   Variant SKU              INVISIBLE_CONTROL_CHAR [KG-SCL-BLK​]
       Invisible or control character(s) detected: U+200B ZERO WIDTH SPACE
  ERR  L15   Handle                   SPLIT_HANDLE_BLOCK [ceramic-pour-over-dripper]
       Non-contiguous Handle 'ceramic-pour-over-dripper' reappears after block ended at line 4
  ERR  L15   Variant SKU              DUPLICATE_SKU [KG-DRIP-BLK]
       Duplicate Variant SKU 'KG-DRIP-BLK' (already used on line 2)
  ERR  L15   Image Src                IMAGE_URL_WHITESPACE [https://cdn.kansogoods.com/dripper slate.jpg]
       URL contains unencoded whitespace (Shopify rejects or truncates URLs with raw spaces)
  ERR  L16   Title                    MISSING_TITLE_FIRST_ROW [handle=microfiber-barista-towel]
       First row for Handle 'microfiber-barista-towel' is missing Title
```

---

## Browser tool (zero upload)

Prefer not to touch a terminal, or want to share a quick check with an operations teammate?

Open **[https://catalogcleanse.com/#preflight](https://catalogcleanse.com/#preflight?utm_source=github&utm_medium=readme&utm_campaign=show_hn)** (or the standalone GitHub Pages mirror at [https://wlegend369.github.io/shopify-csv-preflight-lite/](https://wlegend369.github.io/shopify-csv-preflight-lite/)) — click **Load 15-SKU Sample Catalog** to test it in one click, or drop your own Shopify/Matrixify CSV.

- Parses raw file bytes via `FileReader` / `ArrayBuffer` locally in browser memory — no CSV data leaves your machine.
- Standalone mirror (`docs/index.html`) ships as a single static HTML file with zero external scripts, fonts, or analytics.
- Filter diagnostics by gate or severity and export JSON or CSV issue lists.

---

## Running tests

```bash
python3 -X utf8 -B test_preflight.py
```

Covers 15 edge cases including multiline HTML cells, valid image-only rows, UTF-8 BOM, raw CP1252 smart quotes, mojibake, invisible control characters, blank/ragged rows, split handle blocks, duplicate/case-colliding SKUs, inverted compare-at prices, non-direct Drive/Dropbox URLs, SEO thresholds, Matrixify column aliases, UTF-16 input, and CLI exit codes.

---

## 24/7 Server-Side Webhook Guard (Reference Snippet & IP Allowlist)

A pre-import CSV validator cannot stop a scheduled 3 AM ERP sync, Matrixify job, or third-party app from overwriting a live product to `$0.00` or pushing `compareAtPrice = "0.00"` directly through Shopify's Admin API.

- **49-line zero-dependency Node 18+ reference:** [`examples/webhook-zero-price-guard-snippet.mjs`](examples/webhook-zero-price-guard-snippet.mjs) — verifies `X-Shopify-Hmac-Sha256` against the raw request body with `timingSafeEqual`, flags `price <= 0` and `compare_at_price < price`, and notes the production pieces required to avoid webhook ping-pong (60s Loop Guard) and egress IP rejections.
- **2027-01-01 IP Allowlist cutoff guide:** [Shopify Custom App IP Allowlist 2026 & Static IPv4 `/32` Migration](https://catalogcleanse.com/guides/shopify-custom-app-ip-allowlist-2026-static-ipv4) — why serverless dynamic egress IPs start returning `403` once Shopify's 2026-11-20 rule covers existing installs on January 1, 2027.
- **Hosted Layer 2 option:** [CatalogCleanse Auto-Shield](https://catalogcleanse.com/shield?utm_source=github&utm_medium=readme&utm_campaign=auto_shield) — runs the 3.05s auto-draft kill-switch, 60s Loop Guard, least-privilege scopes (`read_products`, `write_products`), and dedicated static IPv4 `/32` with a 48h read-only dry-run before turning on live blocking.

---

## Need automated fixes or large-catalog cleanup?

`shopify-csv-preflight-lite` is intentionally read-only diagnostics under MIT. If you need a printable failure reference, offline auto-repair scripts, or hands-off cleanup for large catalogs:

- **Free Field Guide ($0 PDF):** [https://payhip.com/b/YfuxD](https://payhip.com/b/YfuxD) — 10-page engineering field guide covering 20 silent Shopify & Matrixify CSV failures plus a printable staging checklist.
- **Single-Store Offline CLI ($29 one-time):** [https://payhip.com/b/BSDLq](https://payhip.com/b/BSDLq) — zero-dependency Python 3.9+ 4-gate preflight & cleaner for 1 store (up to 500 SKUs/run) with dirty sample catalogs.
- **Multi-Store Complete Kit ($79 one-time):** [https://payhip.com/b/8REx7](https://payhip.com/b/8REx7) — unlimited SKUs, Excel `.xlsx` merged-cell/2D matrix unpivoting, `--baseline` >30% price-drop guard, and client-ready HTML audit reports.
- **Managed Async Catalog Cleanup:** [https://catalogcleanse.com](https://catalogcleanse.com) — fixed-price asynchronous rescue for messy multi-supplier migrations.

---

## License

MIT — see [LICENSE](LICENSE).
