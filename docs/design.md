# Architecture & Design

## Scope

- Target host: **Paperless-ngx 3.x** (`paperless_ngx.parsers` entry-point protocol).
- Supported MIME types: `application/pdf` only.
- Upstream service: Official **MinerU Cloud API** (`https://mineru.net`):
  - **Precision mode** (`/api/v4`, Bearer token): up to 200 MB / 200 pages, ZIP output containing Markdown, `content_list.json`, and `layout.json`.
  - **Flash mode** (`/api/v1/agent`, token-free): up to 10 MB / 20 pages, IP rate-limited, Markdown-only output (no bounding boxes).

## Module Responsibilities

| Module | Responsibility |
| --- | --- |
| `config.py` | Parse and validate `PAPERLESS_MINERU_CLOUD_*` environment variables (with `MINERU_TOKEN` fallback). |
| `errors.py` | Typed error hierarchy mapping MinerU API error codes and HTTP status codes to actionable user messages. |
| `client.py` | Pure `httpx` client implementing streaming pre-signed uploads, exponential backoff polling, and 429/transient retries for both Precision and Flash modes. |
| `result_parser.py` | Extract Markdown and normalized layout bounding boxes from Precision ZIPs; clean Markdown for Paperless full-text indexing. |
| `textlayer.py` | Optional invisible text-layer writer (`pikepdf` + OCRmyPDF `Occulta.ttf`) and optional PDF/A packaging (`ocrmypdf` with `ocr_engine="none"`). |
| `parser.py` | `MineruCloudParser` satisfying Paperless-ngx `ParserProtocol` (`uses_remote_service = True`), pre-flight checks, configurable fallback, and Paperless utility reuse. |

## Failure & Fallback Strategy

1. **Pre-flight (`score()`)**: Locally check plugin enablement, PDF size, and page count before remote upload. Controlled by `PAPERLESS_MINERU_CLOUD_ON_LIMIT` (`tesseract` or `fail`).
2. **Runtime (`parse()`)**:
   - Quota exhaustion (`-60018`/`-60019`) in `auto` mode may fall back to Flash when the PDF fits Flash limits and `PAPERLESS_MINERU_CLOUD_QUOTA_FALLBACK_TO_FLASH=true`.
   - Unrecoverable remote failures follow `PAPERLESS_MINERU_CLOUD_ON_ERROR` (`fail` by default, or `tesseract` fallback).
