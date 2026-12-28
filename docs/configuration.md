# Configuration Reference

All settings are configured via environment variables (and optionally a mounted token file for zero-restart token rotation).

## Quick-Start Strategy Presets

| Strategy | Variables | Effective Behavior |
| --- | --- | --- |
| **A. Default (Zero-config Flash)** | *(none)* | Token-free Flash (`≤10 MB / ≤20 pages`), skips born-digital PDFs when no archive is requested, yields oversized PDFs to Tesseract. |
| **B. Token-free Multi-page** | `PAPERLESS_MINERU_CLOUD_PROFILE=free-max` | Enables per-page born-digital filtering (`≥20 chars`) + paced Flash chunking (up to 4 chunks / 60 pages). |
| **C. Precision Standard** | `PAPERLESS_MINERU_CLOUD_TOKEN_FILE=/usr/src/paperless/data/mineru_token` | Precision `/api/v4` (`≤200 MB / ≤200 pages`), searchable PDF/A-2b archive, hot-reloaded token file, Flash fallback if daily quota is exhausted and file fits Flash. |
| **D. Precision Bulk** | Strategy C + `PAPERLESS_MINERU_CLOUD_PROFILE=precision-bulk` | Adds per-page born-digital filtering (`≥20 chars`, keeping clean native pages local while routing scanned/garbled pages to `vlm`), Precision batch chunking (up to 5 chunks / 600 pages) with full archive coordinate remapping, and CST daily quota circuit breaking. |
| **E. Full-Cloud Hybrid** | Strategy D + `PAPERLESS_MINERU_CLOUD_PAGE_FILTER=off` + `PAPERLESS_MINERU_CLOUD_SKIP_BORN_DIGITAL=false` | Sends all pages to Precision cloud using `MODEL=hybrid` (default): clean born-digital pages run on `pipeline` (`is_ocr=False`) for exact character fidelity + clean paragraphs/GFM tables, while scanned/garbled pages and images run on `vlm` (`is_ocr=True`). |

## Authentication, Token Lifecycle & Mode

| Variable | Default | Description |
| --- | --- | --- |
| `PAPERLESS_MINERU_CLOUD_ENABLED` | `true` | Set to `false` to disable the plugin without uninstalling it. |
| `PAPERLESS_MINERU_CLOUD_IMAGES_ENABLED` | `true` | Enable MinerU Cloud OCR + searchable PDF/A archiving for common raster images (`JPEG`, `PNG`, `WebP`, `TIFF`, `BMP`, `GIF`, `HEIC`). Set to `false` to keep images on Paperless built-in Tesseract. |
| `PAPERLESS_MINERU_CLOUD_TOKEN_FILE` | *(unset)* | Path to a mounted file containing the MinerU API token (e.g. `/usr/src/paperless/data/mineru_token`). Hot-reloaded on each parse without restarting Paperless; takes precedence over `PAPERLESS_MINERU_CLOUD_TOKEN` when non-empty. |
| `PAPERLESS_MINERU_CLOUD_TOKEN` | *(unset)* | MinerU Cloud API token (also falls back to `MINERU_TOKEN`). |
| `PAPERLESS_MINERU_CLOUD_TOKEN_WARN_DAYS` | `14` | Days before JWT token expiry to log a daily renewal warning (`0` disables advance warning). |
| `PAPERLESS_MINERU_CLOUD_MODE` | `auto` | `auto`, `precision` (`/api/v4` with token), or `flash` (`/api/v1/agent` token-free). |
| `PAPERLESS_MINERU_CLOUD_PROFILE` | `simple` | High-level preset: `simple` (single-request direct upload), `free-max` (token-free page filtering + Flash chunking up to 60 pages), or `precision-bulk` (page filtering + Precision batch chunking up to 600 pages). |
| `PAPERLESS_MINERU_CLOUD_QUOTA_FALLBACK_TO_FLASH` | `true` | In `auto` mode, fall back to Flash if Precision hits daily quota limits and the PDF fits Flash limits. |

## Parsing, Page Filtering & Chunking

| Variable | Default | Description |
| --- | --- | --- |
| `PAPERLESS_MINERU_CLOUD_MODEL` | `hybrid` | Precision mode model routing: `hybrid` (clean born-digital pages → `pipeline` with `is_ocr=False`, scanned/garbled pages & images → `vlm` with `is_ocr=True`), `vlm`, or `pipeline`. |
| `PAPERLESS_MINERU_CLOUD_OCR` | `auto` | `auto` (enable OCR for scanned PDFs, disable for born-digital), `true`, or `false`. |
| `PAPERLESS_MINERU_CLOUD_LANGUAGE` | *(from `PAPERLESS_OCR_LANGUAGE` or `ch`)* | MinerU document language hint. |
| `PAPERLESS_MINERU_CLOUD_ENABLE_FORMULA` | `true` | Enable formula recognition. |
| `PAPERLESS_MINERU_CLOUD_ENABLE_TABLE` | `true` | Enable table recognition. |
| `PAPERLESS_MINERU_CLOUD_CONTENT_FORMAT` | `markdown` | Output text format stored in Paperless: `markdown` (cleaned) or `text`. |
| `PAPERLESS_MINERU_CLOUD_SKIP_BORN_DIGITAL` | `true` | Skip remote upload when `produce_archive=False` and the PDF already has usable embedded text. |
| `PAPERLESS_MINERU_CLOUD_STRIP_OWNER_PASSWORD` | `false` | Opt-in: when `true`, creates an unencrypted temporary upload copy for owner-password permission-restricted PDFs (those that open without a user password) without modifying the original file. Keep `false` unless you have lawful rights to process restricted PDFs. |
| `PAPERLESS_MINERU_CLOUD_PAGE_FILTER` | `off` *(or `auto` in `free-max` / `precision-bulk`)* | `auto` inspects each page locally, keeps born-digital pages local, and uploads only scanned pages to save cloud quota. |
| `PAPERLESS_MINERU_CLOUD_CHUNK_ENABLED` | `false` *(or `true` in `free-max` / `precision-bulk`)* | Automatically split oversized PDFs into size- and page-bounded chunks and reassemble text and Precision archive coordinates. |
| `PAPERLESS_MINERU_CLOUD_MAX_CHUNKS` | `4` (Flash) / `5` (Precision) | Upper bound on chunks created for a single PDF. |
| `PAPERLESS_MINERU_CLOUD_MAX_TOTAL_PAGES` | `60` (Flash) / `600` (Precision) when chunking | Upper bound on total pages processed via chunking for a single PDF. |
| `PAPERLESS_MINERU_CLOUD_CHUNK_PARTIAL_FALLBACK` | `fail` | When one chunk fails in a multi-chunk PDF: `fail` (abort cleanly) or `tesseract` (fill only the failed chunk locally). |
| `PAPERLESS_MINERU_CLOUD_FLASH_CHUNK_DELAY` | `2` | Seconds to pause between consecutive Flash chunks to avoid IP rate limits. |

## Archive PDF (Precision Mode Only)

| Variable | Default | Description |
| --- | --- | --- |
| `PAPERLESS_MINERU_CLOUD_TEXT_LAYER` | `true` | Embed an invisible searchable text layer when layout coordinates are returned. |
| `PAPERLESS_MINERU_CLOUD_PDFA` | `true` | Convert the text-layered archive PDF to PDF/A according to `PAPERLESS_OCR_OUTPUT_TYPE` (using `ocr_engine="none"`). |

## Reliability, State, Routing & Fallback

| Variable | Default | Description |
| --- | --- | --- |
| `PAPERLESS_MINERU_CLOUD_SCORE` | `20` | Parser priority score (`> 10` overrides built-in Tesseract). |
| `PAPERLESS_MINERU_CLOUD_TIMEOUT` | `600` | Maximum total seconds to wait for remote task completion. |
| `PAPERLESS_MINERU_CLOUD_POLL_INTERVAL` | `2` | Initial polling interval in seconds (backs off exponentially). |
| `PAPERLESS_MINERU_CLOUD_MAX_RETRIES` | `3` | Retry attempts for HTTP 429 and transient network/5xx errors. |
| `PAPERLESS_MINERU_CLOUD_STATE_ENABLED` | `true` | Persist non-sensitive CST daily state (`mineru_cloud_state.json`) for daily quota circuit breaking, token expiry warning deduplication, and cross-worker concurrency gating. |
| `PAPERLESS_MINERU_CLOUD_MAX_CONCURRENCY` | `1` (Flash) / `2` (Precision) | Cross-worker in-flight concurrency limit (`0` disables locking). |
| `PAPERLESS_MINERU_CLOUD_ON_LIMIT` | `tesseract` | Behavior when a PDF exceeds limits: `tesseract` (yield to local parser) or `fail`. |
| `PAPERLESS_MINERU_CLOUD_ON_ERROR` | `fail` | Behavior on unrecoverable runtime remote errors: `fail` (raise `ParseError`) or `tesseract`. |
| `PAPERLESS_MINERU_CLOUD_ON_AUTH_ERROR` | *(inherits `ON_ERROR`)* | Behavior when the API token is expired or rejected: `fail`, `flash` (degrade to Flash if file fits), or `tesseract`. |
| `PAPERLESS_MINERU_CLOUD_ON_EMPTY` | `warn` | Behavior when MinerU completes with empty text: `warn`, `tesseract`, or `fail`. |

> [!NOTE]
> **Terms of Service & Responsible Throttling**: Chunking, concurrency limits (`MAX_CONCURRENCY`), Flash pacing delays (`FLASH_CHUNK_DELAY`), and daily CST quota circuit breaking are designed to keep legitimate personal document processing within official MinerU per-request constraints and avoid abusing upstream quotas. Ensure your token and usage comply with MinerU's official Terms of Service (`mineru.net`).
