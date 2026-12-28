# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.0] - 2026-12-28

### Added
- **Hybrid cloud model routing** (`PAPERLESS_MINERU_CLOUD_MODEL=hybrid`, new default): routes clean born-digital PDFs/pages sent to Precision through `pipeline` (`is_ocr=False`) for exact native-character fidelity and GFM tables, while routing scanned pages, garbled pages, and raster images through `vlm` (`is_ocr=True`), with page-order interleaving and selective text-layer archiving for mixed PDFs under `PAGE_FILTER=off`.
- **Garbled / pseudo-born-digital PDF detection** (`is_text_garbled()`): automatically detects broken `/ToUnicode` `(cid:xxx)` streams, replacement/PUA/control character corruption, and severe gibberish during both pre-flight/per-page analysis and archive text-layer skipping, routing corrupted pages to OCR/VLM instead of keeping broken text.
- **Common raster image support** (`image_prep.py`, toggleable via `PAPERLESS_MINERU_CLOUD_IMAGES_ENABLED`, default `true`): supports `JPEG`, `PNG`, `WebP`, single/multi-page `TIFF`, `BMP`, `GIF`, and optional `HEIC` (`pillow-heif`), normalizing EXIF orientation and transparency locally into an upright PDF before MinerU `vlm` extraction to produce searchable Archive PDF/A-2b files in Precision mode and clean WebP thumbnails in Flash mode.

## [0.2.0] - 2026-12-28

### Added
- High-level configuration profiles (`PAPERLESS_MINERU_CLOUD_PROFILE`: `simple`, `free-max`, `precision-bulk`).
- Automatic dual-limit (page & byte) greedy PDF chunking with Precision `/file-urls/batch` submission, chunk-to-original page index remapping for complete Archive PDF/A generation, paced Flash chunking, and configurable partial-chunk Tesseract fallback (`PAPERLESS_MINERU_CLOUD_CHUNK_PARTIAL_FALLBACK`).
- Per-page born-digital filtering (`PAPERLESS_MINERU_CLOUD_PAGE_FILTER=auto`, unified 20-char threshold with text-layer skipping) to upload only scanned pages, normalize local whitespace like Paperless core, and interleave local + block-structured cloud text in exact page order.
- Standard GFM Markdown table conversion from MinerU HTML tables (preserving GFM math and escapes in `markdown` mode).
- Zero-restart token rotation via `PAPERLESS_MINERU_CLOUD_TOKEN_FILE`, offline JWT expiry advance warning (`PAPERLESS_MINERU_CLOUD_TOKEN_WARN_DAYS`), `PAPERLESS_MINERU_CLOUD_ON_AUTH_ERROR`, and automatic auth recovery on token fingerprint change.
- Fail-open, `flock`-synchronized CST daily state store (`mineru_cloud_state.json`) for daily Precision quota circuit breaking, estimated page accounting, Flash 429 cooldown sharing, and cross-worker concurrency gating (`PAPERLESS_MINERU_CLOUD_MAX_CONCURRENCY`).
- Pre-upload hardening: ASCII filename normalization, opt-in unencrypted upload copies for owner-password restricted PDFs (`PAPERLESS_MINERU_CLOUD_STRIP_OWNER_PASSWORD`, default `false`), 0-byte/0-page rejection, pre-signed download 403 URL refresh, and `PAPERLESS_MINERU_CLOUD_ON_EMPTY` policy.
- Reuses Paperless-ngx 3.x `pdf_born_digital_text()` directly, adds `THIRD_PARTY_NOTICES.md`, privacy/disclaimer/ToS compliance notices, and expands installation, configuration recipes, and in-place re-parse guides in `README.md` and `docs/configuration.md`.

## [0.1.0] - 2026-12-26

### Added
- Initial repository structure, CI workflow, and packaging metadata for `paperless-ngx-mineru-cloud-plugin`.
- Core plugin modules (`config`, `errors`, `client`, `result_parser`, `textlayer`, `parser`) implementing Paperless-ngx 3.x `ParserProtocol` with MinerU Precision (`/api/v4`) and token-free Flash (`/api/v1/agent`) support.
- Offline unit test suite using `pytest` and `respx`.
