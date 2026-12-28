"""Paperless-ngx 3.x ParserProtocol implementation for MinerU official Cloud API."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import pikepdf

from . import __version__
from .client import CloudExtractResult, MineruCloudClient
from .config import ApiModelVersion, EffectiveMode, MineruCloudConfig
from .errors import (
    TOKEN_MANAGEMENT_URL,
    MineruAuthError,
    MineruCloudError,
    MineruConfigError,
    MineruExtractFailedError,
    MineruFileLimitError,
    MineruInvalidDocumentError,
    MineruQuotaExceededError,
    MineruRateLimitError,
)
from .image_prep import (
    IMAGE_MIME_TYPES,
    heic_supported,
    image_to_pdf,
    inspect_image,
    is_image_mime,
    make_image_thumbnail_webp,
)
from .pdf_prep import (
    PageTextInfo,
    PdfChunk,
    analyze_pages,
    build_pdf_chunks,
    chunk_limits_for_mode,
    is_text_garbled,
    prepare_upload_copy,
    safe_upload_filename,
)
from .result_parser import (
    TextItem,
    clean_markdown,
    extract_page_texts_from_items,
    parse_precision_zip,
    remap_page_texts,
    remap_text_items,
)
from .state import StateStore
from .textlayer import add_text_layer, convert_to_pdfa, pages_with_text

logger = logging.getLogger("paperless.parsing.mineru_cloud")

_SUPPORTED_MIME_TYPES: dict[str, str] = {"application/pdf": ".pdf", **IMAGE_MIME_TYPES}
_MIN_BORN_DIGITAL_CHARS = 50
_MIN_PAGE_TEXT_CHARS = 20
_FLASH_COOLDOWN_ON_429_S = 15.0


def _get_parse_error_class() -> type[Exception]:
    """Resolve Paperless-ngx ParseError when running inside Paperless, else fallback."""
    try:
        from documents.parsers import ParseError

        return ParseError
    except ImportError:

        class _StandaloneParseError(Exception):
            pass

        return _StandaloneParseError


def _get_scratch_dir() -> Path:
    """Resolve Paperless settings.SCRATCH_DIR when available, else system temp dir."""
    try:
        from django.conf import settings

        scratch = Path(settings.SCRATCH_DIR)
        scratch.mkdir(parents=True, exist_ok=True)
        return scratch
    except Exception:
        return Path(tempfile.gettempdir())


def _get_state_dir() -> Path:
    """Resolve persistent Paperless DATA_DIR for state file, falling back to SCRATCH_DIR."""
    try:
        from django.conf import settings

        data_dir = getattr(settings, "DATA_DIR", None)
        if data_dir:
            path = Path(data_dir)
            path.mkdir(parents=True, exist_ok=True)
            return path
    except Exception:
        pass
    return _get_scratch_dir()


def _get_ocr_output_type() -> str:
    """Read Paperless PAPERLESS_OCR_OUTPUT_TYPE / settings.OCR_OUTPUT_TYPE."""
    try:
        from django.conf import settings

        val = getattr(settings, "OCR_OUTPUT_TYPE", None)
        if val:
            return str(val)
    except Exception:
        pass
    return os.environ.get("PAPERLESS_OCR_OUTPUT_TYPE", "pdfa")


def _inspect_pdf(document_path: Path) -> tuple[int, int]:
    """Return ``(file_size_bytes, page_count)`` or raise ``MineruInvalidDocumentError``."""
    try:
        file_size = document_path.stat().st_size
    except OSError as exc:
        raise MineruInvalidDocumentError(
            f"Cannot read PDF file {document_path.name}: {exc}",
            code="FILE_UNREADABLE",
            stage="preflight",
        ) from exc

    if file_size == 0:
        raise MineruInvalidDocumentError(
            f"PDF '{document_path.name}' is empty (0 bytes).",
            code="PDF_EMPTY",
            stage="preflight",
            hint="Verify the uploaded PDF is not truncated or empty.",
        )

    try:
        with pikepdf.open(document_path) as pdf:
            page_count = len(pdf.pages)
    except pikepdf.PasswordError as exc:
        raise MineruInvalidDocumentError(
            f"PDF '{document_path.name}' is password-protected and cannot be parsed.",
            code="PDF_ENCRYPTED",
            stage="preflight",
            hint="Decrypt the PDF before consuming it into Paperless-ngx.",
        ) from exc
    except Exception as exc:
        raise MineruInvalidDocumentError(
            f"PDF '{document_path.name}' appears corrupted or invalid: {exc}",
            code="PDF_CORRUPTED",
            stage="preflight",
            hint="Verify the PDF can be opened cleanly in a PDF viewer.",
        ) from exc

    if page_count == 0:
        raise MineruInvalidDocumentError(
            f"PDF '{document_path.name}' has 0 pages.",
            code="PDF_EMPTY",
            stage="preflight",
            hint="Verify the PDF contains at least one valid page.",
        )

    return file_size, page_count


def _extract_born_digital(document_path: Path) -> tuple[str, bool]:
    """Extract embedded text and determine born-digital status via Paperless core helpers."""
    embedded_text = ""
    born_digital = False
    try:
        from paperless.parsers.utils import pdf_born_digital_text  # type: ignore[attr-defined]

        text, flag = pdf_born_digital_text(document_path, log=logger)
        embedded_text = text or ""
        born_digital = bool(flag)
    except Exception:
        embedded_text = _extract_embedded_text(document_path)
        born_digital = _is_born_digital(document_path, embedded_text)

    if born_digital and is_text_garbled(embedded_text):
        logger.info(
            "Embedded text in '%s' appears garbled/corrupted; treating PDF as scanned for OCR.",
            document_path.name,
        )
        return embedded_text, False

    return embedded_text, born_digital


def _extract_embedded_text(document_path: Path) -> str:
    """Extract embedded text from a born-digital PDF using Paperless or pdfminer."""
    try:
        from paperless.parsers.utils import extract_pdf_text  # type: ignore[attr-defined]

        text = extract_pdf_text(document_path)
        if isinstance(text, str):
            return text
    except Exception:
        pass

    try:
        from pdfminer.high_level import extract_text

        return extract_text(str(document_path)) or ""
    except Exception:
        return ""


def _is_born_digital(document_path: Path, embedded_text: str) -> bool:
    """Return True if the PDF already contains usable embedded text."""
    try:
        from paperless.parsers.utils import is_born_digital_text  # type: ignore[attr-defined]

        try:
            return bool(is_born_digital_text(embedded_text, document_path))
        except TypeError:
            return bool(is_born_digital_text(embedded_text))
    except Exception:
        return len("".join(embedded_text.split())) >= _MIN_BORN_DIGITAL_CHARS


def _check_limits(
    config: MineruCloudConfig,
    effective_mode: EffectiveMode,
    *,
    filename: str,
    file_size_bytes: int,
    page_count: int,
) -> MineruFileLimitError | None:
    """Return a ``MineruFileLimitError`` if file exceeds active limits, else ``None``."""
    hint = (
        f"Configure a free token from {TOKEN_MANAGEMENT_URL} to unlock Precision mode "
        "(up to 200 MB / 200 pages), enable PAPERLESS_MINERU_CLOUD_PROFILE=free-max "
        "for automatic chunking, or set PAPERLESS_MINERU_CLOUD_ON_LIMIT=tesseract."
        if effective_mode == "flash"
        else "Enable PAPERLESS_MINERU_CLOUD_PROFILE=precision-bulk for automatic chunking, "
        "split/compress the PDF, or set PAPERLESS_MINERU_CLOUD_ON_LIMIT=tesseract."
    )

    if config.chunk_enabled:
        max_total_pages = config.effective_max_total_pages(effective_mode)
        if page_count > max_total_pages:
            return MineruFileLimitError(
                f"PDF '{filename}' has {page_count} pages, exceeding configured "
                f"MinerU {effective_mode} chunked limit of {max_total_pages} pages.",
                code="-30003" if effective_mode == "flash" else "-60006",
                hint=hint,
                stage="preflight",
                mode=effective_mode,
                file_size_mb=file_size_bytes / (1024 * 1024),
                page_count=page_count,
                limit_pages=max_total_pages,
            )
        return None

    max_bytes, max_pages = config.limits_for_mode(effective_mode)
    max_mb = max_bytes // (1024 * 1024)
    size_mb = file_size_bytes / (1024 * 1024)

    if file_size_bytes > max_bytes:
        return MineruFileLimitError(
            f"PDF '{filename}' is {size_mb:.1f} MB, exceeding MinerU {effective_mode} "
            f"limit of {max_mb} MB.",
            code="-30001" if effective_mode == "flash" else "-60005",
            hint=hint,
            stage="preflight",
            mode=effective_mode,
            file_size_mb=size_mb,
            page_count=page_count,
            limit_mb=max_mb,
            limit_pages=max_pages,
        )

    if page_count > max_pages:
        return MineruFileLimitError(
            f"PDF '{filename}' has {page_count} pages, exceeding MinerU {effective_mode} "
            f"limit of {max_pages} pages.",
            code="-30003" if effective_mode == "flash" else "-60006",
            hint=hint,
            stage="preflight",
            mode=effective_mode,
            file_size_mb=size_mb,
            page_count=page_count,
            limit_mb=max_mb,
            limit_pages=max_pages,
        )

    return None


class MineruCloudParser:
    """Paperless-ngx 3.x PDF document parser powered by MinerU official Cloud API."""

    # Class-level identity required by Paperless-ngx ParserProtocol
    name: str = "MinerU Cloud Document Parser"
    version: str = __version__
    author: str = "paperless-ngx-mineru-cloud-plugin contributors"
    url: str = "https://github.com/acotor/paperless-ngx-mineru-cloud-plugin"
    uses_remote_service: bool = True

    @classmethod
    def supported_mime_types(cls) -> dict[str, str]:
        return dict(_SUPPORTED_MIME_TYPES)

    @classmethod
    def score(
        cls,
        mime_type: str,
        filename: str,
        path: Path | None = None,
    ) -> int | None:
        if mime_type not in _SUPPORTED_MIME_TYPES:
            return None

        config = MineruCloudConfig.from_env()
        if not config.enabled:
            return None

        image_input = is_image_mime(mime_type)
        if image_input:
            if not config.images_enabled:
                return None
            if mime_type == "image/heic" and not heic_supported():
                return None

        try:
            effective_mode = config.resolve_mode()
        except MineruConfigError as exc:
            if config.on_error == "tesseract":
                logger.warning("%s Declining so Paperless can fall back to Tesseract.", exc)
                return None
            return config.score

        if path is not None and path.is_file():
            try:
                if image_input:
                    file_size, page_count = inspect_image(path, mime_type)
                else:
                    file_size, page_count = _inspect_pdf(path)
            except MineruInvalidDocumentError as exc:
                if config.on_error == "tesseract":
                    logger.warning("%s Declining so Paperless can fall back to Tesseract.", exc)
                    return None
                return config.score

            # When page_filter=auto is enabled on a mixed PDF, a large PDF might have very
            # few scanned pages; skip strict pre-score page rejection if chunking is enabled
            # and let parse() perform exact per-page filtering & chunking.
            if image_input or not (config.chunk_enabled and config.page_filter == "auto"):
                limit_error = _check_limits(
                    config,
                    effective_mode,
                    filename=filename or path.name,
                    file_size_bytes=file_size,
                    page_count=page_count,
                )
                if limit_error is not None:
                    if config.on_limit == "tesseract":
                        logger.warning(
                            "%s Yielding to local parser "
                            "(PAPERLESS_MINERU_CLOUD_ON_LIMIT=tesseract).",
                            limit_error,
                        )
                        return None
                    return config.score

        return config.score

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def can_produce_archive(self) -> bool:
        return self._config.supports_archive_text_layer

    @property
    def requires_pdf_rendition(self) -> bool:
        return False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def __init__(
        self,
        logging_group: object = None,
        *,
        config: MineruCloudConfig | None = None,
        client: MineruCloudClient | None = None,
        state_store: StateStore | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        scratch_dir = _get_scratch_dir()
        self._tempdir = Path(tempfile.mkdtemp(prefix="paperless-mineru-", dir=scratch_dir))
        self._logging_group = logging_group
        self._config = config or MineruCloudConfig.from_env()
        self._injected_client = client
        self._state = state_store or StateStore(
            _get_state_dir(),
            enabled=self._config.state_enabled,
        )
        self._sleep = sleep_fn
        self._context: Any = None
        self._text: str | None = None
        self._date: datetime | None = None
        self._archive_path: Path | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        logger.debug("Cleaning up temporary directory %s", self._tempdir)
        shutil.rmtree(self._tempdir, ignore_errors=True)

    # ------------------------------------------------------------------
    # Core parsing interface
    # ------------------------------------------------------------------

    def configure(self, context: Any) -> None:
        self._context = context

    def parse(
        self,
        document_path: Path,
        mime_type: str,
        *,
        produce_archive: bool = True,
    ) -> None:
        doc_path = Path(document_path)
        self._text = None
        self._date = None
        self._archive_path = None

        parse_error_cls = _get_parse_error_class()

        if mime_type not in _SUPPORTED_MIME_TYPES:
            raise parse_error_cls(
                f"MinerU Cloud parser does not support MIME type {mime_type!r}.",
            )

        try:
            if is_image_mime(mime_type):
                self._parse_image(doc_path, mime_type=mime_type, produce_archive=produce_archive)
            else:
                self._parse_pdf(doc_path, produce_archive=produce_archive)
        except MineruCloudError as exc:
            if isinstance(exc, MineruFileLimitError) and self._config.on_limit == "tesseract":
                logger.warning("%s Falling back to built-in Tesseract parser.", exc)
                self._fallback_to_tesseract(doc_path, mime_type, produce_archive=produce_archive)
                return

            if isinstance(exc, MineruAuthError):
                if self._config.effective_on_auth_error() == "tesseract":
                    logger.error("%s Falling back to built-in Tesseract parser.", exc)
                    self._fallback_to_tesseract(
                        doc_path,
                        mime_type,
                        produce_archive=produce_archive,
                    )
                    return
                logger.error("%s", exc)
                raise parse_error_cls(str(exc)) from exc

            if not isinstance(exc, MineruFileLimitError) and self._config.on_error == "tesseract":
                logger.warning("%s Falling back to built-in Tesseract parser.", exc)
                self._fallback_to_tesseract(doc_path, mime_type, produce_archive=produce_archive)
                return

            logger.error("%s", exc)
            raise parse_error_cls(str(exc)) from exc

    # ------------------------------------------------------------------
    # Orchestration: token lifecycle, circuit breakers, page filter, chunks
    # ------------------------------------------------------------------

    def _preflight_token_and_mode(
        self,
        *,
        file_size: int,
        page_count: int,
    ) -> EffectiveMode:
        effective_mode = self._config.resolve_mode()
        if effective_mode != "precision":
            return "flash"

        token = self._config.resolve_token()
        expiry = self._state.check_token_lifecycle(
            token,
            warn_days=self._config.token_warn_days,
        )
        if expiry.should_warn and expiry.days_remaining is not None:
            logger.warning(
                "MinerU API token expires on %s (%.0f day(s) left). "
                "Refresh it at %s (update PAPERLESS_MINERU_CLOUD_TOKEN_FILE for zero-restart "
                "reload).",
                expiry.expiry_date,
                max(0.0, expiry.days_remaining),
                TOKEN_MANAGEMENT_URL,
            )

        if expiry.is_expired or self._state.is_token_auth_failed(token):
            reason = (
                f"MinerU API token expired on {expiry.expiry_date}."
                if expiry.is_expired
                else "MinerU API token previously failed authentication."
            )
            auth_err = MineruAuthError(
                reason,
                code="TOKEN_EXPIRED" if expiry.is_expired else "A0211",
                stage="preflight",
                hint=(
                    f"Generate a new free token at {TOKEN_MANAGEMENT_URL} and update "
                    "PAPERLESS_MINERU_CLOUD_TOKEN_FILE or PAPERLESS_MINERU_CLOUD_TOKEN."
                ),
            )
            if self._config.effective_on_auth_error() == "flash" and self._can_use_flash(
                file_size=file_size,
                page_count=page_count,
            ):
                logger.error("%s Degrading to Flash mode (ON_AUTH_ERROR=flash).", auth_err)
                return "flash"
            raise auth_err

        # CST daily quota circuit breaker
        if self._state.is_precision_quota_exhausted():
            if (
                self._config.mode == "auto"
                and self._config.quota_fallback_to_flash
                and self._can_use_flash(file_size=file_size, page_count=page_count)
            ):
                logger.warning(
                    "MinerU Precision daily quota already exhausted today (CST); "
                    "routing directly to Flash mode.",
                )
                return "flash"
            raise MineruQuotaExceededError(
                "MinerU Precision daily free quota already exhausted today (CST circuit breaker).",
                code="-60018",
                stage="preflight",
                hint=(
                    "Wait for the daily CST midnight reset, enable Flash fallback for small PDFs, "
                    "or set PAPERLESS_MINERU_CLOUD_ON_ERROR=tesseract."
                ),
            )

        return "precision"

    def _can_use_flash(self, *, file_size: int, page_count: int) -> bool:
        if self._config.chunk_enabled:
            return page_count <= self._config.effective_max_total_pages("flash")
        return self._config.fits_flash_limits(file_size, page_count)

    def _resolve_is_ocr(self, default_val: bool) -> bool:
        if self._config.ocr == "true":
            return True
        if self._config.ocr == "false":
            return False
        return default_val

    def _parse_image(
        self,
        doc_path: Path,
        *,
        mime_type: str,
        produce_archive: bool,
    ) -> None:
        orig_size, orig_pages = inspect_image(doc_path, mime_type)
        effective_mode = self._preflight_token_and_mode(
            file_size=orig_size,
            page_count=orig_pages,
        )

        normalized_pdf = self._tempdir / "image_source.pdf"
        image_to_pdf(doc_path, normalized_pdf, mime_type=mime_type)
        pdf_size, page_count = _inspect_pdf(normalized_pdf)
        chosen_model: ApiModelVersion | None = (
            "vlm"
            if effective_mode == "precision" and self._config.model == "hybrid"
            else (self._config.model if effective_mode == "precision" else None)  # type: ignore[assignment]
        )

        self._execute_cloud_plan(
            doc_path=normalized_pdf,
            effective_mode=effective_mode,
            file_size=pdf_size,
            total_pages=page_count,
            cloud_page_indices=list(range(page_count)),
            local_page_texts={},
            is_ocr=self._resolve_is_ocr(True),
            model_version=chosen_model,
            produce_archive=produce_archive,
            skip_pages_override=set(),
            display_name=doc_path.name,
            upload_name_source=Path(f"{doc_path.stem}.pdf"),
        )

    def _parse_pdf(self, doc_path: Path, *, produce_archive: bool) -> None:
        file_size, page_count = _inspect_pdf(doc_path)
        effective_mode = self._preflight_token_and_mode(
            file_size=file_size,
            page_count=page_count,
        )

        # Page-level filtering (when enabled) separates clean born-digital vs scanned/garbled pages.
        page_infos: list[PageTextInfo] | None = None
        cloud_page_indices = list(range(page_count))
        local_page_texts: dict[int, str] = {}

        if self._config.page_filter == "auto":
            page_infos = analyze_pages(doc_path, min_chars=_MIN_PAGE_TEXT_CHARS)
            local_page_texts = {
                info.page_idx: info.text for info in page_infos if info.is_born_digital
            }
            cloud_page_indices = [
                info.page_idx for info in page_infos if not info.is_born_digital
            ]
            if not cloud_page_indices and self._config.skip_born_digital:
                logger.info(
                    "[mineru-cloud] plan: doc=%s mode=local-only total=%dp "
                    "digital_local=%dp to_cloud=0p",
                    doc_path.name,
                    page_count,
                    page_count,
                )
                self._text = "\n\n".join(
                    local_page_texts[i] for i in range(page_count) if local_page_texts.get(i)
                ).strip()
                return
            if not cloud_page_indices:
                # All clean born-digital + skip_born_digital=False -> send to cloud
                cloud_page_indices = list(range(page_count))
                local_page_texts = {}
                all_clean_digital = True
            else:
                all_clean_digital = False

            chosen_model: ApiModelVersion | None = None
            if effective_mode == "precision":
                if self._config.model == "hybrid":
                    chosen_model = "pipeline" if all_clean_digital else "vlm"
                else:
                    chosen_model = self._config.model

            is_ocr = self._resolve_is_ocr(not all_clean_digital)
            skip_override = (
                set(range(page_count)) if all_clean_digital else set(local_page_texts.keys())
            )
            self._execute_cloud_plan(
                doc_path=doc_path,
                effective_mode=effective_mode,
                file_size=file_size,
                total_pages=page_count,
                cloud_page_indices=cloud_page_indices,
                local_page_texts=local_page_texts,
                is_ocr=is_ocr,
                model_version=chosen_model,
                produce_archive=produce_archive,
                skip_pages_override=skip_override,
            )
            return

        # page_filter == "off": full-document path (with optional Precision hybrid split)
        if effective_mode == "precision" and self._config.model == "hybrid":
            if not produce_archive and self._config.skip_born_digital:
                embedded_text, born_digital = _extract_born_digital(doc_path)
                if born_digital:
                    logger.info(
                        "Skipping MinerU Cloud upload for born-digital PDF '%s' "
                        "(produce_archive=False).",
                        doc_path.name,
                    )
                    self._text = embedded_text.strip()
                    return

            page_infos = analyze_pages(doc_path, min_chars=_MIN_PAGE_TEXT_CHARS)
            digital_indices = [info.page_idx for info in page_infos if info.is_born_digital]
            scan_indices = [info.page_idx for info in page_infos if not info.is_born_digital]

            if not scan_indices:
                self._execute_cloud_plan(
                    doc_path=doc_path,
                    effective_mode=effective_mode,
                    file_size=file_size,
                    total_pages=page_count,
                    cloud_page_indices=digital_indices,
                    local_page_texts={},
                    is_ocr=self._resolve_is_ocr(False),
                    model_version="pipeline",
                    produce_archive=produce_archive,
                    skip_pages_override=set(digital_indices),
                )
                return

            if not digital_indices:
                self._execute_cloud_plan(
                    doc_path=doc_path,
                    effective_mode=effective_mode,
                    file_size=file_size,
                    total_pages=page_count,
                    cloud_page_indices=scan_indices,
                    local_page_texts={},
                    is_ocr=self._resolve_is_ocr(True),
                    model_version="vlm",
                    produce_archive=produce_archive,
                    skip_pages_override=set(),
                )
                return

            self._execute_hybrid_split_plan(
                doc_path=doc_path,
                file_size=file_size,
                total_pages=page_count,
                digital_indices=digital_indices,
                scan_indices=scan_indices,
                produce_archive=produce_archive,
            )
            return

        embedded_text, born_digital = _extract_born_digital(doc_path)
        if not produce_archive and self._config.skip_born_digital and born_digital:
            logger.info(
                "Skipping MinerU Cloud upload for born-digital PDF '%s' "
                "(produce_archive=False).",
                doc_path.name,
            )
            self._text = embedded_text.strip()
            return

        explicit_model: ApiModelVersion | None = (
            self._config.model
            if effective_mode == "precision" and self._config.model != "hybrid"
            else None
        )
        self._execute_cloud_plan(
            doc_path=doc_path,
            effective_mode=effective_mode,
            file_size=file_size,
            total_pages=page_count,
            cloud_page_indices=cloud_page_indices,
            local_page_texts={},
            is_ocr=self._resolve_is_ocr(not born_digital),
            model_version=explicit_model,
            produce_archive=produce_archive,
        )

    def _execute_hybrid_split_plan(
        self,
        *,
        doc_path: Path,
        file_size: int,
        total_pages: int,
        digital_indices: list[int],
        scan_indices: list[int],
        produce_archive: bool,
    ) -> None:
        """Route clean born-digital pages to ``pipeline`` and scanned/garbled pages to ``vlm``."""
        limit_error = _check_limits(
            self._config,
            "precision",
            filename=doc_path.name,
            file_size_bytes=0,
            page_count=total_pages,
        )
        if limit_error is not None:
            raise limit_error

        single_max_bytes, single_max_pages = self._config.limits_for_mode("precision")
        c_max_bytes, c_max_pages = chunk_limits_for_mode("precision")
        max_pages = c_max_pages if self._config.chunk_enabled else single_max_pages
        max_bytes = c_max_bytes if self._config.chunk_enabled else single_max_bytes
        total_chunk_budget = (
            self._config.effective_max_chunks("precision") if self._config.chunk_enabled else 2
        )

        digital_chunks = build_pdf_chunks(
            doc_path,
            digital_indices,
            self._tempdir / "chunks_pipeline",
            effective_mode="precision",
            max_pages=max_pages,
            max_bytes=max_bytes,
            max_chunks=max(1, total_chunk_budget - 1),
            strip_owner_password=self._config.strip_owner_password,
        )
        remaining_budget = max(1, total_chunk_budget - len(digital_chunks))
        scan_chunks = build_pdf_chunks(
            doc_path,
            scan_indices,
            self._tempdir / "chunks_vlm",
            effective_mode="precision",
            max_pages=max_pages,
            max_bytes=max_bytes,
            max_chunks=remaining_budget,
            strip_owner_password=self._config.strip_owner_password,
        )

        logger.info(
            "[mineru-cloud] plan: doc=%s mode=precision(hybrid) total=%dp "
            "pipeline=%dp(%d chunks) vlm=%dp(%d chunks)",
            doc_path.name,
            total_pages,
            len(digital_indices),
            len(digital_chunks),
            len(scan_indices),
            len(scan_chunks),
        )

        max_conc = self._config.effective_max_concurrency("precision")
        with self._state.concurrency_slot("precision", max_conc):
            if self._injected_client is not None:
                dig_pages, _ = self._run_hybrid_group(
                    client=self._injected_client,
                    doc_path=doc_path,
                    chunks=digital_chunks,
                    model_version="pipeline",
                    is_ocr=self._resolve_is_ocr(False),
                )
                scan_pages, scan_items = self._run_hybrid_group(
                    client=self._injected_client,
                    doc_path=doc_path,
                    chunks=scan_chunks,
                    model_version="vlm",
                    is_ocr=self._resolve_is_ocr(True),
                )
            else:
                with MineruCloudClient(self._config, sleep_fn=self._sleep) as client:
                    dig_pages, _ = self._run_hybrid_group(
                        client=client,
                        doc_path=doc_path,
                        chunks=digital_chunks,
                        model_version="pipeline",
                        is_ocr=self._resolve_is_ocr(False),
                    )
                    scan_pages, scan_items = self._run_hybrid_group(
                        client=client,
                        doc_path=doc_path,
                        chunks=scan_chunks,
                        model_version="vlm",
                        is_ocr=self._resolve_is_ocr(True),
                    )

        merged_pages: list[str] = []
        for p_idx in range(total_pages):
            part = dig_pages.get(p_idx) or scan_pages.get(p_idx) or ""
            if part.strip():
                merged_pages.append(part.strip())
        combined = "\n\n".join(merged_pages).strip()

        if not combined:
            self._handle_empty_output(doc_path, produce_archive=produce_archive)
            return

        self._text = combined
        if produce_archive and self._config.text_layer and scan_items:
            self._build_archive_pdf(doc_path, scan_items, skip_pages=set(digital_indices))

    def _run_hybrid_group(
        self,
        *,
        client: MineruCloudClient,
        doc_path: Path,
        chunks: list[PdfChunk],
        model_version: ApiModelVersion,
        is_ocr: bool,
    ) -> tuple[dict[int, str], list[TextItem]]:
        upload_names = [
            safe_upload_filename(doc_path, chunk_index=idx) for idx in range(len(chunks))
        ]
        try:
            if len(chunks) == 1 and not hasattr(client, "extract_precision_batch"):
                res_list = [
                    client.extract(
                        chunks[0].chunk_path,
                        is_ocr=is_ocr,
                        file_size_bytes=chunks[0].size_bytes,
                        page_count=len(chunks[0].orig_page_indices),
                        model_version=model_version,
                    ),
                ]
            else:
                res_list = client.extract_precision_batch(
                    [c.chunk_path for c in chunks],
                    is_ocr=is_ocr,
                    upload_names=upload_names,
                    allow_partial_failures=(self._config.chunk_partial_fallback == "tesseract"),
                    model_version=model_version,
                )
        except MineruAuthError:
            self._state.mark_token_auth_failed(self._config.resolve_token())
            raise
        except MineruQuotaExceededError:
            self._state.mark_precision_quota_exhausted()
            raise

        succeeded_pages = sum(
            len(c.orig_page_indices)
            for c, r in zip(chunks, res_list, strict=False)
            if r.error is None
        )
        self._state.add_estimated_pages(succeeded_pages)

        page_texts: dict[int, str] = {}
        all_items: list[TextItem] = []
        for chunk, result in zip(chunks, res_list, strict=False):
            if result.error is not None:
                if self._config.chunk_partial_fallback != "tesseract":
                    raise result.error
                fb = self._run_tesseract_on_chunk(chunk.chunk_path)
                if chunk.orig_page_indices:
                    page_texts[chunk.orig_page_indices[0]] = fb
                continue
            if result.zip_bytes is not None:
                parsed = parse_precision_zip(
                    result.zip_bytes,
                    content_format=self._config.content_format,
                )
                remapped = remap_text_items(parsed.text_items, chunk.orig_page_indices)
                all_items.extend(remapped)
                if parsed.page_texts:
                    page_texts.update(
                        remap_page_texts(parsed.page_texts, chunk.orig_page_indices),
                    )
                elif remapped:
                    page_texts.update(
                        extract_page_texts_from_items(
                            remapped,
                            output_format=self._config.content_format,
                        ),
                    )
                elif chunk.orig_page_indices and parsed.cleaned_text.strip():
                    page_texts[chunk.orig_page_indices[0]] = parsed.cleaned_text.strip()
        return page_texts, all_items

    def _execute_cloud_plan(
        self,
        *,
        doc_path: Path,
        effective_mode: EffectiveMode,
        file_size: int,
        total_pages: int,
        cloud_page_indices: list[int],
        local_page_texts: dict[int, str],
        is_ocr: bool,
        model_version: ApiModelVersion | None = None,
        produce_archive: bool,
        skip_pages_override: set[int] | None = None,
        display_name: str | None = None,
        upload_name_source: Path | None = None,
    ) -> None:
        log_name = display_name or doc_path.name
        name_source = upload_name_source or doc_path
        pages_to_cloud = len(cloud_page_indices)
        is_full_doc = pages_to_cloud == total_pages and not local_page_texts

        # Check overall limits
        limit_error = _check_limits(
            self._config,
            effective_mode,
            filename=log_name,
            file_size_bytes=file_size if is_full_doc else 0,
            page_count=pages_to_cloud,
        )
        if limit_error is not None:
            raise limit_error

        # Prepare upload source(s): single sanitized copy or greedy chunks
        single_max_bytes, single_max_pages = self._config.limits_for_mode(effective_mode)
        needs_subset_or_chunk = (
            not is_full_doc
            or pages_to_cloud > single_max_pages
            or file_size > single_max_bytes
        )

        chunks: list[PdfChunk]
        if needs_subset_or_chunk:
            if not self._config.chunk_enabled and is_full_doc:
                # Re-check exact single-request limits (raises MineruFileLimitError)
                err = _check_limits(
                    self._config,
                    effective_mode,
                    filename=log_name,
                    file_size_bytes=file_size,
                    page_count=pages_to_cloud,
                )
                if err is not None:
                    raise err

            c_max_bytes, c_max_pages = chunk_limits_for_mode(effective_mode)
            max_chunks = (
                self._config.effective_max_chunks(effective_mode)
                if self._config.chunk_enabled
                else 1
            )
            chunks = build_pdf_chunks(
                doc_path,
                cloud_page_indices,
                self._tempdir / "chunks",
                effective_mode=effective_mode,
                max_pages=c_max_pages if self._config.chunk_enabled else single_max_pages,
                max_bytes=c_max_bytes if self._config.chunk_enabled else single_max_bytes,
                max_chunks=max_chunks,
                strip_owner_password=self._config.strip_owner_password,
            )
        else:
            upload_copy = prepare_upload_copy(
                doc_path,
                self._tempdir / "upload_clean.pdf",
                strip_owner_password=self._config.strip_owner_password,
            )
            chunks = [
                PdfChunk(
                    chunk_path=upload_copy,
                    orig_page_indices=cloud_page_indices,
                    size_bytes=upload_copy.stat().st_size,
                ),
            ]

        chunk_desc = ", ".join(
            f"{c.orig_page_indices[0] + 1}-{c.orig_page_indices[-1] + 1}"
            for c in chunks
        )
        mode_desc = f"{effective_mode}({model_version})" if model_version else effective_mode
        logger.info(
            "[mineru-cloud] plan: doc=%s mode=%s total=%dp digital_local=%dp "
            "to_cloud=%dp chunks=%d (%s) is_ocr=%s",
            log_name,
            mode_desc,
            total_pages,
            len(local_page_texts),
            pages_to_cloud,
            len(chunks),
            chunk_desc,
            is_ocr,
        )

        # Execute against MinerU Cloud with concurrency gate + state tracking
        text, text_items = self._run_chunks(
            doc_path=name_source,
            effective_mode=effective_mode,
            chunks=chunks,
            total_pages=total_pages,
            local_page_texts=local_page_texts,
            is_ocr=is_ocr,
            model_version=model_version,
            produce_archive=produce_archive,
        )

        # Handle empty output policy
        if not text.strip():
            self._handle_empty_output(doc_path, produce_archive=produce_archive)
            return

        self._text = text
        if produce_archive and self._config.text_layer and text_items:
            known_skip = (
                skip_pages_override
                if skip_pages_override is not None
                else (set(local_page_texts.keys()) if self._config.page_filter == "auto" else None)
            )
            self._build_archive_pdf(doc_path, text_items, skip_pages=known_skip)

    def _run_chunks(
        self,
        *,
        doc_path: Path,
        effective_mode: EffectiveMode,
        chunks: list[PdfChunk],
        total_pages: int,
        local_page_texts: dict[int, str],
        is_ocr: bool,
        model_version: ApiModelVersion | None = None,
        produce_archive: bool,
    ) -> tuple[str, list[TextItem]]:
        max_conc = self._config.effective_max_concurrency(effective_mode)
        with self._state.concurrency_slot(effective_mode, max_conc):
            if self._injected_client is not None:
                return self._dispatch_chunks(
                    client=self._injected_client,
                    doc_path=doc_path,
                    effective_mode=effective_mode,
                    chunks=chunks,
                    total_pages=total_pages,
                    local_page_texts=local_page_texts,
                    is_ocr=is_ocr,
                    model_version=model_version,
                )
            with MineruCloudClient(self._config, sleep_fn=self._sleep) as client:
                return self._dispatch_chunks(
                    client=client,
                    doc_path=doc_path,
                    effective_mode=effective_mode,
                    chunks=chunks,
                    total_pages=total_pages,
                    local_page_texts=local_page_texts,
                    is_ocr=is_ocr,
                    model_version=model_version,
                )

    def _dispatch_chunks(
        self,
        *,
        client: MineruCloudClient,
        doc_path: Path,
        effective_mode: EffectiveMode,
        chunks: list[PdfChunk],
        total_pages: int,
        local_page_texts: dict[int, str],
        is_ocr: bool,
        model_version: ApiModelVersion | None = None,
    ) -> tuple[str, list[TextItem]]:
        # Single-chunk fast path (preserves full compatibility with client.extract mocks)
        if len(chunks) == 1:
            chunk = chunks[0]
            try:
                if effective_mode == "flash":
                    self._respect_flash_cooldown()
                result = self._call_single_extract(
                    client,
                    chunk=chunk,
                    doc_path=doc_path,
                    effective_mode=effective_mode,
                    is_ocr=is_ocr,
                    model_version=model_version,
                )
            except MineruAuthError:
                self._state.mark_token_auth_failed(self._config.resolve_token())
                if (
                    effective_mode == "precision"
                    and self._config.effective_on_auth_error() == "flash"
                    and self._can_use_flash(
                        file_size=chunk.size_bytes,
                        page_count=len(chunk.orig_page_indices),
                    )
                ):
                    logger.error(
                        "Precision auth failed; degrading to Flash mode (ON_AUTH_ERROR=flash).",
                    )
                    return self._dispatch_chunks(
                        client=client,
                        doc_path=doc_path,
                        effective_mode="flash",
                        chunks=chunks,
                        total_pages=total_pages,
                        local_page_texts=local_page_texts,
                        is_ocr=is_ocr,
                        model_version=None,
                    )
                raise
            except MineruQuotaExceededError:
                self._state.mark_precision_quota_exhausted()
                raise
            except MineruRateLimitError:
                if effective_mode == "flash":
                    self._state.set_flash_cooldown(_FLASH_COOLDOWN_ON_429_S)
                raise

            if result.mode == "precision":
                self._state.add_estimated_pages(len(chunk.orig_page_indices))
            return self._assemble_results(
                doc_path=doc_path,
                chunks=[chunk],
                results=[result],
                total_pages=total_pages,
                local_page_texts=local_page_texts,
            )

        # Multi-chunk execution
        if effective_mode == "precision":
            upload_names = [
                safe_upload_filename(doc_path, chunk_index=idx)
                for idx in range(len(chunks))
            ]
            try:
                batch_kwargs: dict[str, Any] = {
                    "is_ocr": is_ocr,
                    "upload_names": upload_names,
                    "allow_partial_failures": (self._config.chunk_partial_fallback == "tesseract"),
                }
                if model_version is not None:
                    batch_kwargs["model_version"] = model_version
                results = client.extract_precision_batch(
                    [c.chunk_path for c in chunks],
                    **batch_kwargs,
                )
            except MineruAuthError:
                self._state.mark_token_auth_failed(self._config.resolve_token())
                raise
            except MineruQuotaExceededError:
                self._state.mark_precision_quota_exhausted()
                raise

            succeeded_pages = sum(
                len(c.orig_page_indices)
                for c, r in zip(chunks, results, strict=False)
                if r.error is None
            )
            self._state.add_estimated_pages(succeeded_pages)
            return self._assemble_results(
                doc_path=doc_path,
                chunks=chunks,
                results=results,
                total_pages=total_pages,
                local_page_texts=local_page_texts,
            )

        # Multi-chunk Flash: paced serial submission
        results = []
        for idx, chunk in enumerate(chunks):
            if idx > 0 and self._config.flash_chunk_delay > 0:
                self._sleep(self._config.flash_chunk_delay)
            self._respect_flash_cooldown()
            upload_name = safe_upload_filename(doc_path, chunk_index=idx)
            try:
                res = client.extract_flash(
                    chunk.chunk_path,
                    is_ocr=is_ocr,
                    upload_name=upload_name,
                )
            except MineruCloudError as err:
                if isinstance(err, MineruRateLimitError):
                    self._state.set_flash_cooldown(_FLASH_COOLDOWN_ON_429_S)
                if self._config.chunk_partial_fallback == "tesseract" and idx > 0:
                    results.append(CloudExtractResult(mode="flash", task_id="", error=err))
                    continue
                raise
            results.append(res)

        return self._assemble_results(
            doc_path=doc_path,
            chunks=chunks,
            results=results,
            total_pages=total_pages,
            local_page_texts=local_page_texts,
        )

    def _call_single_extract(
        self,
        client: MineruCloudClient,
        *,
        chunk: PdfChunk,
        doc_path: Path,
        effective_mode: EffectiveMode,
        is_ocr: bool,
        model_version: ApiModelVersion | None = None,
    ) -> CloudExtractResult:
        if (
            effective_mode == "flash"
            and self._config.mode != "flash"
            and hasattr(client, "extract_flash")
        ):
            # Quota or auth circuit breaker explicitly selected Flash -> call extract_flash
            return client.extract_flash(
                chunk.chunk_path,
                is_ocr=is_ocr,
                upload_name=safe_upload_filename(doc_path),
            )
        extract_kwargs: dict[str, Any] = {
            "is_ocr": is_ocr,
            "file_size_bytes": chunk.size_bytes,
            "page_count": len(chunk.orig_page_indices),
            "upload_name": safe_upload_filename(doc_path),
        }
        if model_version is not None:
            extract_kwargs["model_version"] = model_version
        return client.extract(
            chunk.chunk_path,
            **extract_kwargs,
        )

    def _respect_flash_cooldown(self) -> None:
        wait_s = self._state.flash_cooldown_remaining()
        if wait_s > 0:
            logger.debug("Waiting %.1fs for shared Flash 429 cooldown.", wait_s)
            self._sleep(wait_s)

    def _assemble_results(
        self,
        *,
        doc_path: Path,
        chunks: list[PdfChunk],
        results: list[CloudExtractResult],
        total_pages: int,
        local_page_texts: dict[int, str],
    ) -> tuple[str, list[TextItem]]:
        all_items: list[TextItem] = []
        chunk_texts: list[str] = []
        cloud_page_texts: dict[int, str] = {}

        for idx, (chunk, result) in enumerate(zip(chunks, results, strict=False)):
            if result.error is not None:
                if self._config.chunk_partial_fallback != "tesseract":
                    raise result.error
                page_range = f"{chunk.orig_page_indices[0] + 1}-{chunk.orig_page_indices[-1] + 1}"
                logger.warning(
                    "MinerU chunk %d/%d (pages %s) failed (%s); filling chunk via local Tesseract.",
                    idx + 1,
                    len(chunks),
                    page_range,
                    result.error.code,
                )
                fallback_text = self._run_tesseract_on_chunk(chunk.chunk_path)
                chunk_texts.append(fallback_text)
                if len(chunk.orig_page_indices) == 1:
                    cloud_page_texts[chunk.orig_page_indices[0]] = fallback_text
                continue

            if result.mode == "precision" and result.zip_bytes is not None:
                parsed = parse_precision_zip(
                    result.zip_bytes,
                    content_format=self._config.content_format,
                )
                remapped = remap_text_items(parsed.text_items, chunk.orig_page_indices)
                all_items.extend(remapped)
                chunk_texts.append(parsed.cleaned_text)
                if local_page_texts and parsed.page_texts:
                    cloud_page_texts.update(
                        remap_page_texts(parsed.page_texts, chunk.orig_page_indices),
                    )
                elif local_page_texts and remapped:
                    cloud_page_texts.update(
                        extract_page_texts_from_items(
                            remapped,
                            output_format=self._config.content_format,
                        ),
                    )
                elif local_page_texts and len(chunk.orig_page_indices) == 1:
                    cloud_page_texts[chunk.orig_page_indices[0]] = parsed.cleaned_text
            else:
                cleaned = clean_markdown(
                    result.markdown,
                    output_format=self._config.content_format,
                )
                chunk_texts.append(cleaned)
                if local_page_texts and len(chunk.orig_page_indices) == 1:
                    cloud_page_texts[chunk.orig_page_indices[0]] = cleaned

        if not local_page_texts:
            combined = "\n\n".join(t for t in chunk_texts if t.strip()).strip()
            return combined, all_items

        # Mixed digital + scanned PDF: interleave in exact original page order if per-page
        # cloud text is available; otherwise append cloud text cleanly after local pages.
        if cloud_page_texts:
            merged_pages: list[str] = []
            for p_idx in range(total_pages):
                part = local_page_texts.get(p_idx) or cloud_page_texts.get(p_idx) or ""
                if part.strip():
                    merged_pages.append(part.strip())
            return "\n\n".join(merged_pages).strip(), all_items

        local_combined = "\n\n".join(
            local_page_texts[p_idx]
            for p_idx in range(total_pages)
            if local_page_texts.get(p_idx)
        )
        cloud_combined = "\n\n".join(t for t in chunk_texts if t.strip())
        combined = "\n\n".join(p for p in (local_combined, cloud_combined) if p.strip()).strip()
        return combined, all_items

    def _handle_empty_output(self, doc_path: Path, *, produce_archive: bool) -> None:
        if self._config.on_empty == "fail":
            raise MineruExtractFailedError(
                f"MinerU returned empty text for '{doc_path.name}'.",
                code="EMPTY_OUTPUT",
                stage="result_parse",
                hint=(
                    "Verify the PDF pages are not blank or switch "
                    "PAPERLESS_MINERU_CLOUD_ON_EMPTY=tesseract / warn."
                ),
            )
        if self._config.on_empty == "tesseract":
            logger.warning(
                "MinerU returned empty text for '%s'; falling back to Tesseract "
                "(PAPERLESS_MINERU_CLOUD_ON_EMPTY=tesseract).",
                doc_path.name,
            )
            self._fallback_to_tesseract(
                doc_path,
                "application/pdf",
                produce_archive=produce_archive,
            )
            return

        logger.warning("MinerU returned empty text for '%s'.", doc_path.name)
        self._text = ""

    def _build_archive_pdf(
        self,
        doc_path: Path,
        text_items: list[TextItem],
        *,
        skip_pages: set[int] | None = None,
    ) -> None:
        layered_path = self._tempdir / "archive_textlayer.pdf"
        existing_pages = (
            skip_pages
            if skip_pages is not None
            else pages_with_text(doc_path, min_chars=_MIN_PAGE_TEXT_CHARS)
        )
        try:
            touched = add_text_layer(doc_path, text_items, layered_path, skip_pages=existing_pages)
        except Exception as exc:
            logger.warning(
                "Text-layer generation failed for '%s' (keeping extracted full text): %s",
                doc_path.name,
                exc,
            )
            return

        if touched == 0:
            logger.debug("No pages required text-layer overlay for '%s'.", doc_path.name)
            return

        if self._config.pdfa:
            pdfa_path = self._tempdir / "archive.pdf"
            output_type = _get_ocr_output_type()
            if convert_to_pdfa(layered_path, pdfa_path, output_type=output_type):
                self._archive_path = pdfa_path
                return

        self._archive_path = layered_path

    def _resolve_tesseract_parser(self, document_path: Path, mime_type: str) -> type[Any]:
        parse_error_cls = _get_parse_error_class()
        try:
            from paperless.parsers.registry import get_parser_registry

            registry = get_parser_registry()
            candidate = registry.get_parser_for_file(
                mime_type,
                document_path.name,
                document_path,
                allow_remote=False,
            )
            if candidate is not None and candidate is not type(self):
                return candidate
        except Exception:
            pass

        try:
            from paperless.parsers.tesseract import RasterisedDocumentParser

            return RasterisedDocumentParser
        except ImportError:
            pass

        try:
            from paperless_tesseract.parsers import RasterisedDocumentParser

            return RasterisedDocumentParser
        except ImportError as exc:
            raise parse_error_cls(
                "Tesseract fallback requested but no local Paperless Tesseract parser was found.",
            ) from exc

    def _run_tesseract_on_chunk(self, chunk_path: Path) -> str:
        fallback_cls = self._resolve_tesseract_parser(chunk_path, "application/pdf")
        with fallback_cls(self._logging_group) as fallback:
            if self._context is not None and hasattr(fallback, "configure"):
                fallback.configure(self._context)
            fallback.parse(chunk_path, "application/pdf", produce_archive=False)
            return (fallback.get_text() or "").strip()

    def _fallback_to_tesseract(
        self,
        document_path: Path,
        mime_type: str,
        *,
        produce_archive: bool,
    ) -> None:
        fallback_cls = self._resolve_tesseract_parser(document_path, mime_type)

        with fallback_cls(self._logging_group) as fallback:
            if self._context is not None and hasattr(fallback, "configure"):
                fallback.configure(self._context)
            fallback.parse(document_path, mime_type, produce_archive=produce_archive)
            self._text = fallback.get_text()
            self._date = fallback.get_date()
            fb_archive = fallback.get_archive_path()
            if fb_archive is not None and Path(fb_archive).is_file():
                copied = self._tempdir / "archive.pdf"
                shutil.copy2(fb_archive, copied)
                self._archive_path = copied

    # ------------------------------------------------------------------
    # Results, thumbnail, page count, metadata
    # ------------------------------------------------------------------

    def get_text(self) -> str | None:
        return self._text

    def get_date(self) -> datetime | None:
        return self._date

    def get_archive_path(self) -> Path | None:
        return self._archive_path

    def get_thumbnail(self, document_path: Path, mime_type: str) -> Path:
        if self._archive_path is None and is_image_mime(mime_type):
            return make_image_thumbnail_webp(
                Path(document_path),
                self._tempdir / "convert.webp",
            )

        from documents.parsers import make_thumbnail_from_pdf

        target = self._archive_path or Path(document_path)
        return Path(make_thumbnail_from_pdf(target, self._tempdir, self._logging_group))

    def get_page_count(self, document_path: Path, mime_type: str) -> int | None:
        if mime_type != "application/pdf":
            return None
        try:
            from paperless.parsers.utils import get_page_count_for_pdf

            return get_page_count_for_pdf(Path(document_path), log=logger)
        except ImportError:
            try:
                with pikepdf.open(document_path) as pdf:
                    return len(pdf.pages)
            except Exception as exc:
                logger.warning("Failed to count pages for %s: %s", document_path, exc)
                return None

    def extract_metadata(self, document_path: Path, mime_type: str) -> list[Any]:
        """Extract XMP metadata from the PDF. Must never raise."""
        if mime_type != "application/pdf":
            return []
        try:
            from paperless.parsers.utils import extract_pdf_metadata

            return list(extract_pdf_metadata(Path(document_path), log=logger))
        except Exception as exc:
            logger.debug("extract_metadata skipped/failed for %s: %s", document_path, exc)
            return []
