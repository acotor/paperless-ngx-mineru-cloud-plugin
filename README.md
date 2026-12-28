# paperless-ngx-mineru-cloud-plugin

A [Paperless-ngx](https://github.com/paperless-ngx/paperless-ngx) **3.x** PDF and image document parser plugin powered by the official **[MinerU](https://mineru.net) Cloud API** (supporting both token-free Flash mode and token-authenticated `/api/v4` Precision mode).

> [!NOTE]
> - Targets **Paperless-ngx 3.0+** via the official `paperless_ngx.parsers` entry point (no core fork required).
> - Calls the **official MinerU cloud service** (`mineru.net`), not a self-hosted MinerU deployment.
> - Handles **PDF (`application/pdf`) and common raster images** (`JPEG`, `PNG`, `WebP`, single/multi-page `TIFF`, `BMP`, `GIF`, and `HEIC` when `pillow-heif` is present; set `PAPERLESS_MINERU_CLOUD_IMAGES_ENABLED=false` to keep images on local Tesseract). Office documents remain handled by Paperless built-in parsers.
> - **Unofficial community project**: Independent open-source plugin, not affiliated with or endorsed by the Paperless-ngx team or OpenDataLab / MinerU. `Paperless-ngx` and `MinerU` are trademarks of their respective owners and are referenced solely for compatibility.

> [!IMPORTANT]
> **Privacy & Cloud Data Transmission**: Enabling this plugin uploads eligible PDF and image files from your host to the third-party **MinerU Cloud service (`mineru.net`)** and its object storage for extraction (for raster images, EXIF metadata such as GPS/camera tags is stripped in the temporary upload PDF while leaving your original image untouched). Before processing documents containing personal data (PII), medical/insurance records, or confidential business information, review MinerU's privacy policy and decide whether to keep sensitive documents local. Deployers are solely responsible for data-protection compliance (e.g., GDPR, PIPL) and lawful rights to process uploaded documents.

## Features

- **Dual Free Cloud Modes**:
  - **Precision mode (`/api/v4`, free token)**: up to 200 MB / 200 pages per request (up to 600 pages with `precision-bulk` batch chunking), **Hybrid** / VLM / Pipeline model routing, formula & table recognition, and searchable Archive PDF/A-2b with invisible text layer for both scanned PDFs and raster images.
  - **Flash mode (`/api/v1/agent`, token-free)**: up to 10 MB / 20 pages per request (up to 60 pages with `free-max` paced chunking), zero-token Markdown extraction (IP rate-limited; no layout coordinates or archive text layer).
- **Smart Hybrid Routing & Garbled-Text Guard (`MODEL=hybrid`, default)**:
  - Automatically routes clean born-digital PDFs/pages uploaded to Precision through `pipeline` (`is_ocr=False`) for exact native-character fidelity + clean paragraphs/GFM tables, while routing scanned pages, raster images, and garbled pseudo-born-digital PDFs (`(cid:xxx)`, broken `/ToUnicode` mappings) through `vlm` (`is_ocr=True`).
- **Searchable PDF/A Archiving for Images**:
  - Locally normalizes uploaded images (EXIF auto-orientation, alpha flattening, multi-page TIFF support) into an upright PDF before cloud VLM extraction so bounding boxes align 1:1 and Paperless receives a searchable PDF/A-2b archive alongside the untouched original image.
- **Clean GFM Output Without Overreach**:
  - Converts MinerU HTML tables into standard GFM Markdown tables (`| --- |`), strips local image paths (`![](images/...)`) and HTML comments, and preserves GFM math (`$...$`) and escapes intact (or switch `PAPERLESS_MINERU_CLOUD_CONTENT_FORMAT=text` for plain text).
- **Native Paperless-ngx 3.x Integration**:
  - Declares `uses_remote_service = True` so `PAPERLESS_REMOTE_OCR_MODE` (`always` / `workflow_only`) and Remote OCR workflows work out of the box.
  - Reuses Paperless-ngx built-in utilities for thumbnails, page count, XMP metadata, and born-digital PDF detection.
- **Resilience & Zero-Restart Token Rotation**:
  - Zero-restart token updates via `PAPERLESS_MINERU_CLOUD_TOKEN_FILE` plus advance JWT expiry warnings.
  - Pre-flight size/page/encryption checks, CST daily quota circuit breaking, cross-worker concurrency gating, and configurable `tesseract` / `fail` fallback.

## Default Behavior (Out of the Box)

With zero plugin environment variables set (`PAPERLESS_MINERU_CLOUD_MODE=auto`, `PAPERLESS_MINERU_CLOUD_PROFILE=simple`, `PAPERLESS_MINERU_CLOUD_MODEL=hybrid`, `PAPERLESS_MINERU_CLOUD_IMAGES_ENABLED=true`):

1. **Mode & model selection**: Uses **Precision (`/api/v4`)** when a token is provided, or **token-free Flash (`/api/v1/agent`)** otherwise. In Precision mode, `hybrid` routes images, scanned pages, and garbled/corrupted text-layer pages to `vlm` (`is_ocr=True`), and clean born-digital pages sent to cloud to `pipeline` (`is_ocr=False`).
2. **Born-digital PDFs & garbled-text detection**: When `produce_archive=False`, clean born-digital PDFs are extracted locally without uploading to the cloud (unless embedded text is detected as garbled/missing `/ToUnicode`, in which case it automatically routes to cloud OCR). Set `PAPERLESS_MINERU_CLOUD_SKIP_BORN_DIGITAL=false` (and `PAPERLESS_MINERU_CLOUD_PAGE_FILTER=off` when using chunking profiles) to send all pages to cloud hybrid parsing.
3. **Oversized PDFs**: Exceeding active limits yields cleanly to built-in Tesseract (`PAPERLESS_MINERU_CLOUD_ON_LIMIT=tesseract`) with a `WARNING` in container logs (no failure banner in Paperless UI). Set `PAPERLESS_MINERU_CLOUD_ON_LIMIT=fail` to surface a visible `ParseError` task in Paperless **File Tasks** instead.
4. **Runtime errors**: Unrecoverable remote errors raise `ParseError` (`PAPERLESS_MINERU_CLOUD_ON_ERROR=fail`) so failures are visible; set `PAPERLESS_MINERU_CLOUD_ON_ERROR=tesseract` for automatic local fallback.
5. **PDF permission flags**: Owner-password permission flags are **not** stripped by default (`PAPERLESS_MINERU_CLOUD_STRIP_OWNER_PASSWORD=false`). Set it to `true` only if you want unencrypted temporary upload copies generated for permission-restricted PDFs you have lawful rights to process (original files are never modified; user-password encrypted PDFs are never decrypted).
6. **Temporary files**: Cloud ZIPs and Markdown are processed in memory; per-document scratch files live in Paperless `SCRATCH_DIR` and are deleted automatically on context exit. Only a small fixed state file (`mineru_cloud_state.json`, `< 1 KB`) is kept in `DATA_DIR`.

## Installation on Paperless-ngx 3.x Docker

All core runtime dependencies (`httpx`, `pikepdf`, `ocrmypdf`, `pdfminer.six`, `pillow`, `img2pdf`, `pillow-heif`) ship with official Paperless-ngx 3.x images, so `--no-deps` installation avoids dependency conflicts.

### Option 1: Stock Image + `/custom-cont-init.d/` (Recommended)

Mount [deploy/custom-cont-init.d/99-install-mineru-cloud.sh](deploy/custom-cont-init.d/99-install-mineru-cloud.sh) into `/custom-cont-init.d:ro` (see [deploy/docker/docker-compose.override.yml](deploy/docker/docker-compose.override.yml)):

- **Offline local wheel (fastest restarts)**: Build (`python -m build`) or download the `.whl`, place it in `./plugins/`, and mount `./plugins:/opt/plugins:ro`.
- **Online `PIP_SPEC`**: Skip `./plugins/` and set `PAPERLESS_MINERU_CLOUD_PIP_SPEC="git+https://github.com/acotor/paperless-ngx-mineru-cloud-plugin.git@v0.3.0"` in `.env`.

### Option 2: Custom Docker Image

Build a thin derived image using [deploy/docker/Dockerfile](deploy/docker/Dockerfile) for zero install time on container restarts.

### Option 3: Quick Trial on a Running Container

```bash
docker cp dist/paperless_ngx_mineru_cloud_plugin-0.3.0-py3-none-any.whl <container>:/tmp/
docker exec <container> pip install --no-deps /tmp/paperless_ngx_mineru_cloud_plugin-0.3.0-py3-none-any.whl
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
| **E. Full-Cloud Hybrid Quality** | Maximum Markdown/GFM table quality even on poorly-formatted born-digital PDFs (native pages → `pipeline`, scans/images → `vlm`) | Strategy D + `PAPERLESS_MINERU_CLOUD_PAGE_FILTER=off` + `PAPERLESS_MINERU_CLOUD_SKIP_BORN_DIGITAL=false` |

> [!TIP]
> **Zero-restart token rotation**: Write your token without a trailing newline (`printf '%s' 'YOUR_TOKEN' > /path/to/data/mineru_token && chmod 600 /path/to/data/mineru_token`) to avoid Paperless's `[env-init]` trailing-newline warning. Updating this file takes effect on the next parse without restarting the container.
>
> **Remote OCR routing**: Use `PAPERLESS_REMOTE_OCR_MODE=always` for full Web UI support on Paperless-ngx 3.6.x (letting this plugin manage local-vs-cloud decisions). `PAPERLESS_REMOTE_OCR_MODE=workflow_only` is supported by the Paperless backend via API/Admin workflows, though Paperless 3.6.x Web UI currently hides Remote OCR checkboxes unless a built-in Azure AI engine is configured.

## Re-parsing Existing Documents (In-Place)

Paperless-ngx 3.x natively supports re-running OCR on already-imported PDFs and images while preserving **all existing metadata** (ID, title, created date, tags, correspondent, document type, storage path, notes, custom fields, and original file):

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
