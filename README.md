# paperless-ngx-mineru-cloud-plugin

A [Paperless-ngx](https://github.com/paperless-ngx/paperless-ngx) **3.x** PDF document parser plugin powered by the official **[MinerU](https://mineru.net) Cloud API** (supporting both token-free Flash mode and token-authenticated `/api/v4` Precision mode).

> [!NOTE]
> - Targets **Paperless-ngx 3.0+** via the official `paperless_ngx.parsers` entry point (no core fork required).
> - Calls the **official MinerU cloud service** (`mineru.net`), not a self-hosted MinerU deployment.
> - Handles **PDF documents (`application/pdf`) only**.

## Features

- **Dual Free Cloud Modes**:
  - **Precision mode (`/api/v4`, free token)**: up to 200 MB / 200 pages, VLM or Pipeline model, formula & table recognition, optional searchable archive PDF with invisible text layer & PDF/A output.
  - **Flash mode (`/api/v1/agent`, token-free)**: up to 10 MB / 20 pages, zero-token quick Markdown extraction (IP rate-limited; no layout coordinates / text-layer archive).
  - **Auto mode**: uses Precision when a token is configured, falls back to Flash when unauthenticated or (optionally) when daily quota is exhausted and the file fits Flash limits.
- **Native Paperless-ngx 3.x Integration**:
  - Declares `uses_remote_service = True` so `PAPERLESS_REMOTE_OCR_MODE` (`always` / `workflow_only`) and Remote OCR workflows work out of the box.
  - Reuses Paperless-ngx built-in utilities for thumbnails, page count, XMP metadata, and born-digital PDF detection.
- **Configurable Fallback & Actionable Errors**:
  - Pre-flight file size, page count, encryption, and integrity checks with configurable `tesseract` fallback or strict `fail`.
  - Structured error classification with actionable hints for expired tokens, daily quota limits, HTTP 429 rate limits, OSS upload errors, and timeouts.

## Installation

### Option 1: Stock Paperless-ngx 3.x Docker Image (Recommended)

Build a wheel (`python -m build`) and mount [deploy/custom-cont-init.d/99-install-mineru-cloud.sh](deploy/custom-cont-init.d/99-install-mineru-cloud.sh) along with the wheel directory into the container (see [deploy/docker/docker-compose.override.yml](deploy/docker/docker-compose.override.yml) and [deploy/docker/.env.example](deploy/docker/.env.example)).

### Option 2: Custom Docker Image

See [deploy/docker/Dockerfile](deploy/docker/Dockerfile). All core runtime dependencies (`httpx`, `pikepdf`, `ocrmypdf`, `pdfminer.six`) already ship with the official Paperless-ngx 3.x image, so `--no-deps` installation avoids dependency conflicts.

## Development

```bash
pip install -e ".[dev]"
ruff check src tests
pytest
python -m build
```

## Documentation

- [Architecture & Design](docs/design.md)
- [Configuration Reference](docs/configuration.md)
- [Changelog](CHANGELOG.md)

## License

MIT — see [LICENSE](LICENSE).
