"""Unit tests for MineruCloudParser (Paperless-ngx 3.x ParserProtocol)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from paperless_mineru_cloud.client import CloudExtractResult, MineruCloudClient
from paperless_mineru_cloud.config import MineruCloudConfig
from paperless_mineru_cloud.errors import MineruAuthError
from paperless_mineru_cloud.parser import MineruCloudParser
from tests.conftest import make_blank_pdf, make_encrypted_pdf, make_precision_zip


def test_protocol_metadata_and_supported_mime_types() -> None:
    assert MineruCloudParser.name
    assert MineruCloudParser.version
    assert MineruCloudParser.author
    assert MineruCloudParser.url
    assert MineruCloudParser.uses_remote_service is True
    assert MineruCloudParser.supported_mime_types() == {"application/pdf": ".pdf"}


def test_score_routing_and_preflight_limits(
    monkeypatch: pytest.MonkeyPatch,
    make_pdf: Any,
) -> None:
    small_pdf = make_pdf("small.pdf", pages=2)
    large_flash_pdf = make_pdf("large.pdf", pages=25)

    # Non-PDF always declined
    assert MineruCloudParser.score("image/png", "a.png", small_pdf) is None

    # Disabled via env
    monkeypatch.setenv("PAPERLESS_MINERU_CLOUD_ENABLED", "false")
    assert MineruCloudParser.score("application/pdf", "small.pdf", small_pdf) is None
    monkeypatch.setenv("PAPERLESS_MINERU_CLOUD_ENABLED", "true")

    # Flash mode (no token): small PDF accepted, >20 pages yields to Tesseract by default
    monkeypatch.delenv("PAPERLESS_MINERU_CLOUD_TOKEN", raising=False)
    monkeypatch.delenv("MINERU_TOKEN", raising=False)
    monkeypatch.setenv("PAPERLESS_MINERU_CLOUD_MODE", "auto")
    monkeypatch.setenv("PAPERLESS_MINERU_CLOUD_ON_LIMIT", "tesseract")
    assert MineruCloudParser.score("application/pdf", "small.pdf", small_pdf) == 20
    assert MineruCloudParser.score("application/pdf", "large.pdf", large_flash_pdf) is None

    # With ON_LIMIT=fail, score still accepts so parse() raises a visible ParseError
    monkeypatch.setenv("PAPERLESS_MINERU_CLOUD_ON_LIMIT", "fail")
    assert MineruCloudParser.score("application/pdf", "large.pdf", large_flash_pdf) == 20

    # With token configured (Precision mode), 25-page PDF fits 200-page limit
    monkeypatch.setenv("PAPERLESS_MINERU_CLOUD_TOKEN", "tok-123")
    monkeypatch.setenv("PAPERLESS_MINERU_CLOUD_ON_LIMIT", "tesseract")
    assert MineruCloudParser.score("application/pdf", "large.pdf", large_flash_pdf) == 20


def test_parse_precision_produces_text_and_archive_and_cleans_tempdir(
    stub_paperless: dict[str, Any],
    make_pdf: Any,
) -> None:
    pdf_path = make_pdf("scan.pdf", pages=1)
    zip_bytes = make_precision_zip(
        markdown="# Contract\n![](images/x.png)\nSigned 2026-01-10",
        content_list=[
            {"type": "text", "page_idx": 0, "bbox": [100, 100, 800, 160], "text": "Contract"},
        ],
    )

    class _FakeClient:
        def extract(self, *args: Any, **kwargs: Any) -> CloudExtractResult:
            assert kwargs["is_ocr"] is True
            return CloudExtractResult(mode="precision", task_id="t1", zip_bytes=zip_bytes)

    cfg = MineruCloudConfig(token="tok", mode="auto", pdfa=False, text_layer=True)
    with MineruCloudParser(config=cfg, client=_FakeClient()) as parser:  # type: ignore[arg-type]
        temp_dir = parser._tempdir
        assert parser.can_produce_archive is True
        assert parser.requires_pdf_rendition is False
        parser.parse(pdf_path, "application/pdf", produce_archive=True)

        assert parser.get_text() == "# Contract\n\nSigned 2026-01-10"
        assert parser.get_date() is None
        archive = parser.get_archive_path()
        assert archive is not None and archive.is_file()

    # Context exit must clean up temporary working directory
    assert not temp_dir.exists()


def test_parse_flash_skips_archive_and_born_digital_skips_cloud(
    stub_paperless: dict[str, Any],
    make_pdf: Any,
) -> None:
    pdf_path = make_pdf("digital.pdf", pages=1)
    stub_paperless["born_digital"] = True
    stub_paperless["embedded_text"] = "Already embedded digital text " * 5

    called = False

    class _NeverCalledClient:
        def extract(self, *args: Any, **kwargs: Any) -> CloudExtractResult:
            nonlocal called
            called = True
            return CloudExtractResult(mode="flash", task_id="f1", markdown="unused")

    cfg = MineruCloudConfig(token="", mode="auto", skip_born_digital=True)
    with MineruCloudParser(config=cfg, client=_NeverCalledClient()) as parser:  # type: ignore[arg-type]
        assert parser.can_produce_archive is False
        parser.parse(pdf_path, "application/pdf", produce_archive=False)
        assert called is False
        assert "Already embedded digital text" in (parser.get_text() or "")
        assert parser.get_archive_path() is None


def test_parse_encrypted_and_corrupted_pdf_errors(
    stub_paperless: dict[str, Any],
    tmp_path: Path,
) -> None:
    ParseError = stub_paperless["ParseError"]
    enc_pdf = make_encrypted_pdf(tmp_path / "encrypted.pdf")
    bad_pdf = tmp_path / "corrupted.pdf"
    bad_pdf.write_bytes(b"not really a pdf")

    cfg = MineruCloudConfig(token="", mode="flash", on_error="fail")
    with MineruCloudParser(config=cfg) as parser:
        with pytest.raises(ParseError) as exc1:
            parser.parse(enc_pdf, "application/pdf")
        assert "PDF_ENCRYPTED" in str(exc1.value)

        with pytest.raises(ParseError) as exc2:
            parser.parse(bad_pdf, "application/pdf")
        assert "PDF_CORRUPTED" in str(exc2.value)


def test_parse_on_error_fail_vs_tesseract_fallback(
    stub_paperless: dict[str, Any],
    make_pdf: Any,
) -> None:
    ParseError = stub_paperless["ParseError"]
    TesseractParser = stub_paperless["TesseractParser"]
    pdf_path = make_pdf("doc.pdf", pages=1)

    class _FailingClient:
        def extract(self, *args: Any, **kwargs: Any) -> CloudExtractResult:
            raise MineruAuthError("bad token", code="A0211", hint="refresh token")

    # on_error=fail -> raises ParseError
    cfg_fail = MineruCloudConfig(token="bad", mode="precision", on_error="fail")
    with (
        MineruCloudParser(config=cfg_fail, client=_FailingClient()) as parser,  # type: ignore[arg-type]
        pytest.raises(ParseError) as exc_info,
    ):
        parser.parse(pdf_path, "application/pdf")
    assert "A0211" in str(exc_info.value)

    # on_error=tesseract -> delegates cleanly to RasterisedDocumentParser
    TesseractParser.next_text = "local ocr recovered text"
    TesseractParser.next_archive_content = b"%PDF-1.4 archive"
    cfg_fb = MineruCloudConfig(token="bad", mode="precision", on_error="tesseract")
    with MineruCloudParser(config=cfg_fb, client=_FailingClient()) as parser:  # type: ignore[arg-type]
        parser.parse(pdf_path, "application/pdf", produce_archive=True)
        assert parser.get_text() == "local ocr recovered text"
        assert parser.get_archive_path() is not None
        assert parser.get_archive_path().read_bytes() == b"%PDF-1.4 archive"
    assert len(TesseractParser.calls) == 1


def test_parse_limit_exceeded_fail_and_fallback(
    stub_paperless: dict[str, Any],
    tmp_path: Path,
) -> None:
    ParseError = stub_paperless["ParseError"]
    TesseractParser = stub_paperless["TesseractParser"]
    big_pdf = make_blank_pdf(tmp_path / "25pages.pdf", pages=25)

    cfg_fail = MineruCloudConfig(mode="flash", on_limit="fail")
    with (
        MineruCloudParser(config=cfg_fail) as parser,
        pytest.raises(ParseError) as exc_info,
    ):
        parser.parse(big_pdf, "application/pdf")
    assert "-30003" in str(exc_info.value)
    assert "25 pages" in str(exc_info.value)

    cfg_fb = MineruCloudConfig(mode="flash", on_limit="tesseract")
    with MineruCloudParser(config=cfg_fb) as parser:
        parser.parse(big_pdf, "application/pdf")
        assert parser.get_text() == "tesseract fallback text"
    assert len(TesseractParser.calls) == 1


def test_standalone_thumbnail_page_count_and_never_raising_metadata(
    stub_paperless: dict[str, Any],
    make_pdf: Any,
) -> None:
    pdf_path = make_pdf("meta.pdf", pages=3)
    with MineruCloudParser(config=MineruCloudConfig()) as parser:
        # Independent calls without parse()
        thumb = parser.get_thumbnail(pdf_path, "application/pdf")
        assert thumb.is_file()
        assert parser.get_page_count(pdf_path, "application/pdf") == 3
        assert parser.get_page_count(pdf_path, "image/png") is None
        assert len(parser.extract_metadata(pdf_path, "application/pdf")) == 1

        # extract_metadata MUST NEVER raise even when underlying helper errors
        stub_paperless["raise_metadata"] = True
        assert parser.extract_metadata(pdf_path, "application/pdf") == []


@respx.mock
def test_end_to_end_parser_with_respx_flash(
    stub_paperless: dict[str, Any],
    make_pdf: Any,
) -> None:
    pdf_path = make_pdf("e2e.pdf", pages=1)
    respx.post("https://mineru.net/api/v1/agent/parse/file").mock(
        return_value=httpx.Response(
            200,
            json={"code": 0, "data": {"task_id": "t-e2e", "file_url": "https://oss.example.com/u"}},
        ),
    )
    respx.put("https://oss.example.com/u").mock(return_value=httpx.Response(200))
    respx.get("https://mineru.net/api/v1/agent/parse/t-e2e").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"task_id": "t-e2e", "state": "done", "markdown_url": "https://oss.example.com/m"},
            },
        ),
    )
    respx.get("https://oss.example.com/m").mock(
        return_value=httpx.Response(200, text="# Receipt\n![](images/0.png)\nTotal: 42"),
    )

    cfg = MineruCloudConfig(mode="flash", poll_interval=0.2)
    client = MineruCloudClient(cfg, sleep_fn=lambda _: None)
    with MineruCloudParser(config=cfg, client=client) as parser:
        parser.parse(pdf_path, "application/pdf", produce_archive=False)
        assert parser.get_text() == "# Receipt\n\nTotal: 42"
        assert parser.get_archive_path() is None
    client.close()
