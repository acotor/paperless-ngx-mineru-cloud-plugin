# paperless-ngx-mineru-cloud-plugin

A [Paperless-ngx](https://github.com/paperless-ngx/paperless-ngx) **3.x** PDF document parser plugin powered by the official **[MinerU](https://mineru.net) Cloud API** (supporting both token-free Flash mode and token-authenticated `/api/v4` Precision mode).

> [!NOTE]
> - Targets **Paperless-ngx 3.0+** via the official `paperless_ngx.parsers` entry point (no core fork required).
> - Calls the **official MinerU cloud service** (`mineru.net`), not a self-hosted MinerU deployment.
> - Handles **PDF documents (`application/pdf`) only** (images and Office files remain handled by Paperless built-in parsers).
> - **Unofficial community project**: Independent open-source plugin, not affiliated with or endorsed by the Paperless-ngx team or OpenDataLab / MinerU. `Paperless-ngx` and `MinerU` are trademarks of their respective owners and are referenced solely for compatibility.

> [!IMPORTANT]
> **Privacy & Cloud Data Transmission**: Enabling this plugin uploads eligible PDF files from your host to the third-party **MinerU Cloud service (`mineru.net`)** and its object storage for extraction. Before processing documents containing personal data (PII), medical/insurance records, or confidential business information, review MinerU's privacy policy and consider setting `PAPERLESS_REMOTE_OCR_MODE=workflow_only` so sensitive documents stay local on Tesseract. Deployers are solely responsible for data-protection compliance (e.g., GDPR, PIPL) and lawful rights to process uploaded documents.

## Features

- **Dual Free Cloud Modes**:
  - **Precision mode (`/api/v4`, free token)**: up to 200 MB / 200 pages per request (up to 600 pages with `precision-bulk` batch chunking), VLM or Pipeline model, formula & table recognition, and optional searchable Archive PDF/A with invisible text layer.
  - **Flash mode (`/api/v1/agent`, token-free)**: up to 10 MB / 20 pages per request (up to 60 pages with `free-max` paced chunking), zero-token Markdown extraction (IP rate-limited; no layout coordinates or archive text layer).
- **Clean GFM Output Without Overreach**:
  - Converts MinerU HTML tables into standard GFM Markdown tables (`| --- |`), strips local image paths (`![](images/...)`) and HTML comments, and preserves GFM math (`$...$`) and escapes intact (or switch `PAPERLESS_MINERU_CLOUD_CONTENT_FORMAT=text` for plain text).
- **Native Paperless-ngx 3.x Integration**:
  - Declares `uses_remote_service = True` so `PAPERLESS_REMOTE_OCR_MODE` (`always` / `workflow_only`) and Remote OCR workflows work out of the box.
  - Reuses Paperless-ngx built-in utilities for thumbnails, page count, XMP metadata, and born-digital PDF detection.
- **Resilience & Zero-Restart Token Rotation**:
  - Zero-restart token updates via `PAPERLESS_MINERU_CLOUD_TOKEN_FILE` plus advance JWT expiry warnings.
  - Pre-flight size/page/encryption checks, CST daily quota circuit breaking, cross-worker concurrency gating, and configurable `tesseract` / `fail` fallback.

## Default Behavior (Out of the Box)

With zero plugin environment variables set (`PAPERLESS_MINERU_CLOUD_MODE=auto`, `PAPERLESS_MINERU_CLOUD_PROFILE=simple`):

1. **Mode selection**: Uses **Precision (`/api/v4`)** when a token is provided, or **token-free Flash (`/api/v1/agent`)** otherwise.
2. **Born-digital PDFs**: When `produce_archive=False` (e.g., Flash mode or Paperless `ARCHIVE_FILE_GENERATION=auto` on an electronic PDF), native text PDFs are extracted locally via Paperless's built-in `pdftotext` without uploading to the cloud. Set `PAPERLESS_MINERU_CLOUD_SKIP_BORN_DIGITAL=false` to force cloud parsing.
3. **Oversized PDFs**: Exceeding active limits yields cleanly to built-in Tesseract (`PAPERLESS_MINERU_CLOUD_ON_LIMIT=tesseract`) with a `WARNING` in container logs (no failure banner in Paperless UI). Set `PAPERLESS_MINERU_CLOUD_ON_LIMIT=fail` to surface a visible `ParseError` task in Paperless **File Tasks** instead.
4. **Runtime errors**: Unrecoverable remote errors raise `ParseError` (`PAPERLESS_MINERU_CLOUD_ON_ERROR=fail`) so failures are visible; set `PAPERLESS_MINERU_CLOUD_ON_ERROR=tesseract` for automatic local fallback.
5. **PDF permission flags**: Owner-password permission flags are **not** stripped by default (`PAPERLESS_MINERU_CLOUD_STRIP_OWNER_PASSWORD=false`). Set it to `true` only if you want unencrypted temporary upload copies generated for permission-restricted PDFs you have lawful rights to process (original files are never modified; user-password encrypted PDFs are never decrypted).
6. **Temporary files**: Cloud ZIPs and Markdown are processed in memory; per-document scratch files live in Paperless `SCRATCH_DIR` and are deleted automatically on context exit. Only a small fixed state file (`mineru_cloud_state.json`, `< 1 KB`) is kept in `DATA_DIR`.

## Installation on Paperless-ngx 3.x Docker

All core runtime dependencies (`httpx`, `pikepdf`, `ocrmypdf`, `pdfminer.six`) ship with official Paperless-ngx 3.x images, so `--no-deps` installation avoids dependency conflicts.

### Option 1: Stock Image + `/custom-cont-init.d/` (Recommended)

Mount [deploy/custom-cont-init.d/99-install-mineru-cloud.sh](deploy/custom-cont-init.d/99-install-mineru-cloud.sh) into `/custom-cont-init.d:ro` (see [deploy/docker/docker-compose.override.yml](deploy/docker/docker-compose.override.yml)):

- **Offline local wheel (fastest restarts)**: Build (`python -m build`) or download the `.whl`, place it in `./plugins/`, and mount `./plugins:/opt/plugins:ro`.
- **Online `PIP_SPEC`**: Skip `./plugins/` and set `PAPERLESS_MINERU_CLOUD_PIP_SPEC="git+https://github.com/acotor/paperless-ngx-mineru-cloud-plugin.git@v0.2.0"` in `.env`.

### Option 2: Custom Docker Image

Build a thin derived image using [deploy/docker/Dockerfile](deploy/docker/Dockerfile) for zero install time on container restarts.

### Option 3: Quick Trial on a Running Container

```bash
docker cp dist/paperless_ngx_mineru_cloud_plugin-0.2.0-py3-none-any.whl <container>:/tmp/
docker exec <container> pip install --no-deps /tmp/paperless_ngx_mineru_cloud_plugin-0.2.0-py3-none-any.whl
docker restart <container>
```

*(Note: reinstall is required if the container is recreated.)*

## Configuration Recipes

Pick one of the 4 common strategies (see [docs/configuration.md](docs/configuration.md) for all tuning knobs):

| Strategy | Best For | Key Environment Variables |
| :--- | :--- | :--- |
| **A. Zero-config Flash** | Occasional scans ≤10 MB / ≤20 pages without an account | *(all defaults)* |
| **B. Token-free Multi-page (`free-max`)** | Scans up to 60 pages without a token | `PAPERLESS_MINERU_CLOUD_PROFILE=free-max` |
| **C. Free Token Standard (Recommended)** | High-accuracy OCR + searchable PDF/A-2b (≤200 MB / ≤200 pages) | `PAPERLESS_MINERU_CLOUD_TOKEN_FILE=/usr/src/paperless/data/mineru_token` + `PAPERLESS_MINERU_CLOUD_LANGUAGE=ch` |
| **D. Large / Mixed Archive (`precision-bulk`)** | 200–600 page manuals, mixed digital+scanned PDFs, quota saving | Strategy C + `PAPERLESS_MINERU_CLOUD_PROFILE=precision-bulk` |

> [!TIP]
> **Zero-restart token rotation**: Write your token without a trailing newline (`printf '%s' 'YOUR_TOKEN' > /path/to/data/mineru_token && chmod 600 /path/to/data/mineru_token`) to avoid Paperless's `[env-init]` trailing-newline warning. Updating this file takes effect on the next parse without restarting the container.
>
> **Privacy routing**: Set `PAPERLESS_REMOTE_OCR_MODE=workflow_only` if you want sensitive documents to stay local on Tesseract and only send workflow-matched documents to MinerU Cloud.

## Re-parsing Existing Documents (In-Place)

Paperless-ngx 3.x natively supports re-running OCR on already-imported PDFs while preserving **all existing metadata** (ID, title, created date, tags, correspondent, document type, storage path, notes, custom fields, and original file):

- **Single document (Web UI)**: Open a document → **Actions → Redo OCR / Reprocess**.
- **Multiple documents (Web UI)**: Select documents in the list → bulk action **Reprocess**.
- **CLI (single or all documents)**:
  ```bash
  # Re-parse a single document by ID
  docker exec <container> document_archiver -f -d <DOC_ID>
  ```
- *Note*: For born-digital PDFs under `PAPERLESS_ARCHIVE_FILE_GENERATION=auto`, set `PAPERLESS_MINERU_CLOUD_SKIP_BORN_DIGITAL=false` if you want cloud re-parsing instead of local text extraction.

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
- [Third-Party Notices](THIRD_PARTY_NOTICES.md)

## Compliance, Terms of Service & Security

- **MinerU Terms of Service**: You are responsible for ensuring your API token and usage comply with MinerU's official Terms of Service (`mineru.net`). Optional chunking (`free-max` / `precision-bulk`), inter-chunk pacing (`PAPERLESS_MINERU_CLOUD_FLASH_CHUNK_DELAY`), concurrency limits (`PAPERLESS_MINERU_CLOUD_MAX_CONCURRENCY`), `HTTP 429` / `Retry-After` backoff, and daily quota circuit breaking exist to handle legitimate personal documents cleanly within per-request size/page constraints and to **prevent API abuse**—never to bypass rate limits.
- **Credential security**: Store API tokens outside version control (ideally in `PAPERLESS_MINERU_CLOUD_TOKEN_FILE` with `chmod 600` permissions). Logs automatically strip signed query parameters from external URLs, and state files store only SHA-256 token fingerprints. To report a security issue, please use GitHub Security Advisories on this repository.
- **No warranty**: This software is provided "AS IS", without warranty of any kind, under the MIT License.

## License

MIT — see [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
