# Architecture & Design

## Scope

- Target host: **Paperless-ngx 3.x** (`paperless_ngx.parsers` entry-point protocol).
- Supported MIME types: `application/pdf` only.
- Upstream service: Official **MinerU Cloud API** (`https://mineru.net`):
  - **Precision mode** (`/api/v4`, Bearer token): up to 200 MB / 200 pages per file (up to 600 pages with batch chunking), ZIP output containing Markdown, `content_list.json`, and `layout.json`.
  - **Flash mode** (`/api/v1/agent`, token-free): up to 10 MB / 20 pages per file (up to 60 pages with paced chunking), IP rate-limited, Markdown-only output (no bounding boxes).

## Module Responsibilities

| Module | Responsibility |
| --- | --- |
| `config.py` | Parse and validate `PAPERLESS_MINERU_CLOUD_*` settings, high-level `PROFILE` presets, and hot-reloaded `TOKEN_FILE` precedence. |
| `errors.py` | Typed error hierarchy mapping MinerU API error codes and HTTP status codes to actionable user messages and URL sanitization. |
| `state.py` | Fail-open, `flock`-synchronized CST (`Asia/Shanghai`) daily state store for quota circuit breaking, offline JWT expiry inspection, token fingerprint rotation, and cross-worker concurrency slots. |
| `pdf_prep.py` | Pre-upload ASCII filename normalization, opt-in unencrypted upload copy for owner-password restricted PDFs (`STRIP_OWNER_PASSWORD`, default `false`), per-page born-digital vs scanned analysis, and dual-limit greedy PDF chunking. |
| `client.py` | Pure `httpx` client implementing single and Precision batch (`/file-urls/batch`) uploads, streaming pre-signed PUTs, 403 download URL refresh, exponential backoff polling, and 429/transient retries. |
| `result_parser.py` | Extract Markdown and normalized layout bounding boxes from Precision ZIPs, remap chunk-local page indices to original PDF pages, and clean Markdown for Paperless indexing. |
| `textlayer.py` | Optional invisible text-layer writer (`pikepdf` + OCRmyPDF `Occulta.ttf`) and optional PDF/A packaging (`ocrmypdf` with `ocr_engine="none"`). |
| `parser.py` | `MineruCloudParser` satisfying Paperless-ngx `ParserProtocol` (`uses_remote_service = True`), pre-flight checks, page filtering, chunked execution, structured plan logging, and configurable fallback. |

## Failure, Resilience & Fallback Strategy

1. **Pre-flight (`score()` & `parse()`)**:
   - Locally inspect file readability, empty/0-page PDFs, encryption, file size, and page count before any remote call.
   - Offline JWT `exp` inspection warns ahead of expiry (once per CST day) and short-circuits already-expired tokens according to `PAPERLESS_MINERU_CLOUD_ON_AUTH_ERROR`.
   - CST daily state tracks `-60018`/`-60019` quota exhaustion so subsequent documents skip wasted uploads until midnight CST reset.
2. **Page Filtering & Chunking (`free-max` / `precision-bulk` profiles)**:
   - Mixed digital + scanned PDFs keep born-digital pages local and send only scanned pages to MinerU, interleaving results back in exact page order.
   - Oversized PDFs are split greedily within both page and byte limits; Precision submits all chunks in one `/file-urls/batch` call and remaps coordinates back onto the original PDF for a complete searchable Archive PDF/A.
   - Partial chunk failure follows `PAPERLESS_MINERU_CLOUD_CHUNK_PARTIAL_FALLBACK` (`fail` or `tesseract`).
3. **Runtime Fallback**:
   - Unrecoverable remote failures follow `PAPERLESS_MINERU_CLOUD_ON_ERROR` (`fail` or `tesseract`, resolving the local built-in parser dynamically via Paperless's `ParserRegistry` with `allow_remote=False`).
