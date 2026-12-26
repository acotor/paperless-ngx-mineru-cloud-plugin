# Configuration Reference

All settings are configured via environment variables.

## Authentication & Mode

| Variable | Default | Description |
| --- | --- | --- |
| `PAPERLESS_MINERU_CLOUD_ENABLED` | `true` | Set to `false` to disable the plugin without uninstalling it. |
| `PAPERLESS_MINERU_CLOUD_TOKEN` | *(unset)* | MinerU Cloud API token (also falls back to `MINERU_TOKEN`). |
| `PAPERLESS_MINERU_CLOUD_MODE` | `auto` | `auto`, `precision` (`/api/v4` with token), or `flash` (`/api/v1/agent` token-free). |
| `PAPERLESS_MINERU_CLOUD_QUOTA_FALLBACK_TO_FLASH` | `true` | In `auto` mode, fall back to Flash if Precision hits daily quota limits and the PDF fits Flash limits (≤10 MB, ≤20 pages). |

## Parsing Options

| Variable | Default | Description |
| --- | --- | --- |
| `PAPERLESS_MINERU_CLOUD_MODEL` | `vlm` | Precision mode model version (`vlm` or `pipeline`). |
| `PAPERLESS_MINERU_CLOUD_OCR` | `auto` | `auto` (enable OCR for scanned PDFs, disable for born-digital), `true`, or `false`. |
| `PAPERLESS_MINERU_CLOUD_LANGUAGE` | *(from `PAPERLESS_OCR_LANGUAGE` or `ch`)* | MinerU document language hint. |
| `PAPERLESS_MINERU_CLOUD_ENABLE_FORMULA` | `true` | Enable formula recognition. |
| `PAPERLESS_MINERU_CLOUD_ENABLE_TABLE` | `true` | Enable table recognition. |
| `PAPERLESS_MINERU_CLOUD_CONTENT_FORMAT` | `markdown` | Output text format stored in Paperless: `markdown` (cleaned) or `text`. |
| `PAPERLESS_MINERU_CLOUD_SKIP_BORN_DIGITAL` | `true` | Skip remote upload when `produce_archive=False` and the PDF already has usable embedded text. |

## Archive PDF (Precision Mode Only)

| Variable | Default | Description |
| --- | --- | --- |
| `PAPERLESS_MINERU_CLOUD_TEXT_LAYER` | `true` | Embed an invisible searchable text layer when layout coordinates are returned. |
| `PAPERLESS_MINERU_CLOUD_PDFA` | `true` | Convert the text-layered archive PDF to PDF/A according to `PAPERLESS_OCR_OUTPUT_TYPE` (using `ocr_engine="none"`). |

## Reliability, Routing & Fallback

| Variable | Default | Description |
| --- | --- | --- |
| `PAPERLESS_MINERU_CLOUD_SCORE` | `20` | Parser priority score (`> 10` overrides built-in Tesseract). |
| `PAPERLESS_MINERU_CLOUD_TIMEOUT` | `600` | Maximum total seconds to wait for remote task completion. |
| `PAPERLESS_MINERU_CLOUD_POLL_INTERVAL` | `2` | Initial polling interval in seconds (backs off exponentially). |
| `PAPERLESS_MINERU_CLOUD_MAX_RETRIES` | `3` | Retry attempts for HTTP 429 and transient network/5xx errors. |
| `PAPERLESS_MINERU_CLOUD_ON_LIMIT` | `tesseract` | Behavior when a PDF exceeds API size/page limits: `tesseract` (yield to local parser) or `fail`. |
| `PAPERLESS_MINERU_CLOUD_ON_ERROR` | `fail` | Behavior on unrecoverable runtime remote errors: `fail` (raise `ParseError`) or `tesseract`. |
