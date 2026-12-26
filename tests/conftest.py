"""Shared pytest fixtures, synthetic PDF builders, and Paperless-ngx test doubles."""

from __future__ import annotations

import io
import json
import sys
import types
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pikepdf
import pytest


def make_blank_pdf(
    path: Path,
    *,
    pages: int = 1,
    width: int = 612,
    height: int = 792,
    rotate: int = 0,
) -> Path:
    """Create a synthetic blank PDF with the requested page count and rotation."""
    pdf = pikepdf.new()
    for _ in range(pages):
        page = pdf.add_blank_page(page_size=(width, height))
        if rotate:
            page.Rotate = rotate
    pdf.save(path)
    pdf.close()
    return path


def make_encrypted_pdf(path: Path, *, password: str = "secret") -> Path:
    """Create a synthetic password-protected PDF."""
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    pdf.save(
        path,
        encryption=pikepdf.Encryption(user=password, owner=password, R=4),
    )
    pdf.close()
    return path


def make_precision_zip(
    *,
    markdown: str | None = "# Invoice\n\nTotal: 120.00\n",
    layout: dict[str, Any] | None = None,
    content_list: list[dict[str, Any]] | None = None,
    md_filename: str = "full.md",
) -> bytes:
    """Build an in-memory MinerU Precision result ZIP archive."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if markdown is not None:
            zf.writestr(md_filename, markdown.encode("utf-8"))
        if layout is not None:
            zf.writestr("layout.json", json.dumps(layout).encode("utf-8"))
        if content_list is not None:
            zf.writestr("doc_content_list.json", json.dumps(content_list).encode("utf-8"))
    return buf.getvalue()


class StubParseError(Exception):
    """Test double for ``documents.parsers.ParseError``."""


class StubTesseractParser:
    """Test double for ``paperless_tesseract.parsers.RasterisedDocumentParser``."""

    calls: list[dict[str, Any]] = []
    next_text: str = "tesseract fallback text"
    next_archive_content: bytes | None = None

    def __init__(self, logging_group: object = None) -> None:
        self._logging_group = logging_group
        self._archive: Path | None = None

    def __enter__(self) -> StubTesseractParser:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def configure(self, context: Any) -> None:
        self._context = context

    def parse(
        self,
        document_path: Path,
        mime_type: str,
        *,
        produce_archive: bool = True,
    ) -> None:
        StubTesseractParser.calls.append(
            {
                "document_path": document_path,
                "mime_type": mime_type,
                "produce_archive": produce_archive,
            },
        )
        if produce_archive and StubTesseractParser.next_archive_content is not None:
            self._archive = document_path.parent / "stub_tesseract_archive.pdf"
            self._archive.write_bytes(StubTesseractParser.next_archive_content)

    def get_text(self) -> str:
        return StubTesseractParser.next_text

    def get_date(self) -> None:
        return None

    def get_archive_path(self) -> Path | None:
        return self._archive


@pytest.fixture(autouse=True)
def _isolate_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure host proxy environment variables never interfere with offline httpx/respx tests."""
    for var in (
        "ALL_PROXY",
        "all_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def stub_paperless(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """Install lightweight Paperless-ngx module doubles in ``sys.modules``."""
    scratch_dir = tmp_path / "scratch"
    scratch_dir.mkdir()

    StubTesseractParser.calls = []
    StubTesseractParser.next_text = "tesseract fallback text"
    StubTesseractParser.next_archive_content = None

    django_mod = types.ModuleType("django")
    django_conf = types.ModuleType("django.conf")
    django_conf.settings = types.SimpleNamespace(  # type: ignore[attr-defined]
        SCRATCH_DIR=scratch_dir,
        OCR_OUTPUT_TYPE="pdfa",
    )

    documents_mod = types.ModuleType("documents")
    documents_parsers = types.ModuleType("documents.parsers")
    documents_parsers.ParseError = StubParseError  # type: ignore[attr-defined]

    def _make_thumbnail(pdf_path: Path, temp_dir: Path, logging_group: object = None) -> Path:
        thumb = Path(temp_dir) / "thumb.webp"
        thumb.write_bytes(b"RIFF....WEBP")
        return thumb

    documents_parsers.make_thumbnail_from_pdf = _make_thumbnail  # type: ignore[attr-defined]

    paperless_mod = types.ModuleType("paperless")
    paperless_parsers = types.ModuleType("paperless.parsers")
    paperless_utils = types.ModuleType("paperless.parsers.utils")

    state: dict[str, Any] = {
        "scratch_dir": scratch_dir,
        "ParseError": StubParseError,
        "TesseractParser": StubTesseractParser,
        "born_digital": False,
        "embedded_text": "",
        "metadata": [{"namespace": "dc", "prefix": "dc", "key": "title", "value": "Sample"}],
        "raise_metadata": False,
    }

    def _get_page_count(path: Path, log: Any = None) -> int:
        with pikepdf.open(path) as pdf:
            return len(pdf.pages)

    def _extract_metadata(path: Path, log: Any = None) -> list[dict[str, str]]:
        if state["raise_metadata"]:
            raise RuntimeError("boom")
        return list(state["metadata"])

    def _extract_pdf_text(path: Path) -> str:
        return str(state["embedded_text"])

    def _is_born_digital(text: str) -> bool:
        return bool(state["born_digital"])

    paperless_utils.get_page_count_for_pdf = _get_page_count  # type: ignore[attr-defined]
    paperless_utils.extract_pdf_metadata = _extract_metadata  # type: ignore[attr-defined]
    paperless_utils.extract_pdf_text = _extract_pdf_text  # type: ignore[attr-defined]
    paperless_utils.is_born_digital_text = _is_born_digital  # type: ignore[attr-defined]

    paperless_tesseract_mod = types.ModuleType("paperless.parsers.tesseract")
    paperless_tesseract_mod.RasterisedDocumentParser = StubTesseractParser  # type: ignore[attr-defined]

    tess_mod = types.ModuleType("paperless_tesseract")
    tess_parsers = types.ModuleType("paperless_tesseract.parsers")
    tess_parsers.RasterisedDocumentParser = StubTesseractParser  # type: ignore[attr-defined]

    modules = {
        "django": django_mod,
        "django.conf": django_conf,
        "documents": documents_mod,
        "documents.parsers": documents_parsers,
        "paperless": paperless_mod,
        "paperless.parsers": paperless_parsers,
        "paperless.parsers.utils": paperless_utils,
        "paperless.parsers.tesseract": paperless_tesseract_mod,
        "paperless_tesseract": tess_mod,
        "paperless_tesseract.parsers": tess_parsers,
    }
    for name, mod in modules.items():
        monkeypatch.setitem(sys.modules, name, mod)

    return state


@pytest.fixture
def make_pdf(tmp_path: Path) -> Callable[..., Path]:
    """Factory fixture for creating synthetic PDFs inside ``tmp_path``."""

    def _factory(name: str = "sample.pdf", **kwargs: Any) -> Path:
        return make_blank_pdf(tmp_path / name, **kwargs)

    return _factory
