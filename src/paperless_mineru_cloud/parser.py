"""Paperless-ngx 3.x ParserProtocol implementation for MinerU official Cloud API."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import pikepdf

from . import __version__
from .client import MineruCloudClient
from .config import EffectiveMode, MineruCloudConfig
from .errors import (
    TOKEN_MANAGEMENT_URL,
    MineruCloudError,
    MineruConfigError,
    MineruFileLimitError,
    MineruInvalidDocumentError,
)
from .result_parser import clean_markdown, parse_precision_zip
from .textlayer import add_text_layer, convert_to_pdfa, pages_with_text

logger = logging.getLogger("paperless.parsing.mineru_cloud")

_SUPPORTED_MIME_TYPES: dict[str, str] = {"application/pdf": ".pdf"}
_MIN_BORN_DIGITAL_CHARS = 50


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

    return file_size, page_count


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
    """Return a ``MineruFileLimitError`` if file exceeds active mode limits, else ``None``."""
    max_bytes, max_pages = config.limits_for_mode(effective_mode)
    max_mb = max_bytes // (1024 * 1024)
    size_mb = file_size_bytes / (1024 * 1024)

    hint = (
        f"Configure a free token from {TOKEN_MANAGEMENT_URL} to unlock Precision mode "
        "(up to 200 MB / 200 pages), or set PAPERLESS_MINERU_CLOUD_ON_LIMIT=tesseract."
        if effective_mode == "flash"
        else "Split or compress the PDF, or set PAPERLESS_MINERU_CLOUD_ON_LIMIT=tesseract."
    )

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
    name: str = "MinerU Cloud PDF Parser"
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

        try:
            effective_mode = config.resolve_mode()
        except MineruConfigError as exc:
            if config.on_error == "tesseract":
                logger.warning("%s Declining so Paperless can fall back to Tesseract.", exc)
                return None
            # Let parse() raise a visible ParseError so the misconfiguration surfaces in UI.
            return config.score

        if path is not None and path.is_file():
            try:
                file_size, page_count = _inspect_pdf(path)
            except MineruInvalidDocumentError as exc:
                if config.on_error == "tesseract":
                    logger.warning("%s Declining so Paperless can fall back to Tesseract.", exc)
                    return None
                return config.score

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
                        "%s Yielding to local parser (PAPERLESS_MINERU_CLOUD_ON_LIMIT=tesseract).",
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
    ) -> None:
        scratch_dir = _get_scratch_dir()
        self._tempdir = Path(tempfile.mkdtemp(prefix="paperless-mineru-", dir=scratch_dir))
        self._logging_group = logging_group
        self._config = config or MineruCloudConfig.from_env()
        self._injected_client = client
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

        if mime_type != "application/pdf":
            raise parse_error_cls(
                f"MinerU Cloud parser only supports application/pdf (got {mime_type!r}).",
            )

        try:
            self._parse_pdf(doc_path, produce_archive=produce_archive)
        except MineruCloudError as exc:
            if isinstance(exc, MineruFileLimitError) and self._config.on_limit == "tesseract":
                logger.warning("%s Falling back to built-in Tesseract parser.", exc)
                self._fallback_to_tesseract(doc_path, mime_type, produce_archive=produce_archive)
                return

            if not isinstance(exc, MineruFileLimitError) and self._config.on_error == "tesseract":
                logger.warning("%s Falling back to built-in Tesseract parser.", exc)
                self._fallback_to_tesseract(doc_path, mime_type, produce_archive=produce_archive)
                return

            logger.error("%s", exc)
            raise parse_error_cls(str(exc)) from exc

    def _parse_pdf(self, doc_path: Path, *, produce_archive: bool) -> None:
        effective_mode = self._config.resolve_mode()
        file_size, page_count = _inspect_pdf(doc_path)

        limit_error = _check_limits(
            self._config,
            effective_mode,
            filename=doc_path.name,
            file_size_bytes=file_size,
            page_count=page_count,
        )
        if limit_error is not None:
            raise limit_error

        embedded_text = _extract_embedded_text(doc_path)
        born_digital = _is_born_digital(doc_path, embedded_text)

        if not produce_archive and self._config.skip_born_digital and born_digital:
            logger.info(
                "Skipping MinerU Cloud upload for born-digital PDF '%s' (produce_archive=False).",
                doc_path.name,
            )
            self._text = embedded_text.strip()
            return

        if self._config.ocr == "true":
            is_ocr = True
        elif self._config.ocr == "false":
            is_ocr = False
        else:
            is_ocr = not born_digital

        logger.info(
            "Submitting '%s' (%d page(s), %.2f MB) to MinerU Cloud (%s mode, is_ocr=%s)",
            doc_path.name,
            page_count,
            file_size / (1024 * 1024),
            effective_mode,
            is_ocr,
        )

        if self._injected_client is not None:
            result = self._injected_client.extract(
                doc_path,
                is_ocr=is_ocr,
                file_size_bytes=file_size,
                page_count=page_count,
            )
        else:
            with MineruCloudClient(self._config) as client:
                result = client.extract(
                    doc_path,
                    is_ocr=is_ocr,
                    file_size_bytes=file_size,
                    page_count=page_count,
                )

        if result.mode == "precision" and result.zip_bytes is not None:
            parsed = parse_precision_zip(
                result.zip_bytes,
                content_format=self._config.content_format,
            )
            self._text = parsed.cleaned_text
            if produce_archive and self._config.text_layer and parsed.text_items:
                self._build_archive_pdf(doc_path, parsed.text_items)
        else:
            self._text = clean_markdown(
                result.markdown,
                output_format=self._config.content_format,
            )
            if produce_archive:
                logger.info(
                    "MinerU Flash mode does not return layout coordinates; "
                    "skipping archive text layer for '%s'.",
                    doc_path.name,
                )

    def _build_archive_pdf(self, doc_path: Path, text_items: list[Any]) -> None:
        layered_path = self._tempdir / "archive_textlayer.pdf"
        existing_pages = pages_with_text(doc_path)
        touched = add_text_layer(doc_path, text_items, layered_path, skip_pages=existing_pages)
        if touched == 0:
            # All pages already had text or no valid boxes matched; skip redundant archive.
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
        # 1. Prefer Paperless 3.x parser registry with allow_remote=False so we
        #    never break if Paperless reorganizes internal parser modules.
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

        # 2. Paperless-ngx 3.x built-in module path
        try:
            from paperless.parsers.tesseract import RasterisedDocumentParser

            return RasterisedDocumentParser
        except ImportError:
            pass

        # 3. Legacy early-3.x / 2.x module path
        try:
            from paperless_tesseract.parsers import RasterisedDocumentParser

            return RasterisedDocumentParser
        except ImportError as exc:
            raise parse_error_cls(
                "Tesseract fallback requested but no local Paperless Tesseract parser was found.",
            ) from exc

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
