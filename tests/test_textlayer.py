"""Unit tests for invisible PDF text-layer writing and PDF/A helper."""

from __future__ import annotations

from pathlib import Path

import pikepdf
import pytest

from paperless_mineru_cloud.result_parser import TextItem
from paperless_mineru_cloud.textlayer import (
    add_text_layer,
    convert_to_pdfa,
    pages_with_text,
    wrap_block,
)
from tests.conftest import make_blank_pdf


def test_wrap_block_handles_latin_and_unspaced_cjk() -> None:
    latin_lines = wrap_block("alpha beta gamma delta epsilon zeta", width=80.0, height=60.0)
    assert len(latin_lines) >= 2
    assert " ".join(latin_lines) == "alpha beta gamma delta epsilon zeta"

    cjk = "这是一段没有空格的中文段落需要按照文本框宽高比均匀换行以便在页面内正常选中复制"
    cjk_lines = wrap_block(cjk, width=100.0, height=80.0)
    assert len(cjk_lines) >= 2
    assert "".join(cjk_lines) == cjk


@pytest.mark.parametrize("rotate", [0, 90, 180, 270])
def test_add_text_layer_writes_invisible_searchable_text(tmp_path: Path, rotate: int) -> None:
    src = make_blank_pdf(tmp_path / f"rot_{rotate}.pdf", pages=2, rotate=rotate)
    out = tmp_path / f"rot_{rotate}_out.pdf"

    items = [
        TextItem(page_idx=0, bbox=(0.1, 0.1, 0.6, 0.15), text="Invoice 2026-03", single_line=True),
        TextItem(page_idx=1, bbox=(0.1, 0.2, 0.7, 0.3), text="第二页测试文本", single_line=False),
    ]

    touched = add_text_layer(src, items, out, skip_pages={1})
    assert touched == 1
    assert out.is_file()

    with pikepdf.open(out) as pdf:
        assert len(pdf.pages) == 2
        p0_fonts = pdf.pages[0].Resources.get("/Font")
        assert p0_fonts is not None
        assert any(str(k).startswith("/FMinerU") for k in p0_fonts)
        # Page 1 was skipped
        p1_resources = pdf.pages[1].get("/Resources")
        assert p1_resources is None or "/Font" not in p1_resources

    # If pdfminer.six is installed in the test env, verify extracted text round-trips cleanly.
    try:
        from pdfminer.high_level import extract_text
    except ImportError:
        pytest.skip("pdfminer.six not installed")

    extracted = extract_text(str(out))
    assert "Invoice 2026-03" in extracted
    assert "第二页测试文本" not in extracted


def test_pages_with_text_detects_embedded_layer(tmp_path: Path) -> None:
    src = make_blank_pdf(tmp_path / "scan.pdf", pages=1)
    assert pages_with_text(src) == set()

    layered = tmp_path / "layered.pdf"
    long_text = "This page now has enough searchable text to be detected as text-layered."
    add_text_layer(
        src,
        [TextItem(page_idx=0, bbox=(0.1, 0.1, 0.9, 0.2), text=long_text, single_line=True)],
        layered,
    )

    try:
        import pdfminer  # noqa: F401
    except ImportError:
        pytest.skip("pdfminer.six not installed")

    assert pages_with_text(layered, min_chars=20) == {0}

    # Garbled text layer must NOT be treated as usable existing text
    garbled = tmp_path / "garbled.pdf"
    cid_spam = " ".join(f"(cid:{i})" for i in range(1, 25))
    add_text_layer(
        src,
        [TextItem(page_idx=0, bbox=(0.1, 0.1, 0.9, 0.2), text=cid_spam, single_line=True)],
        garbled,
    )
    assert pages_with_text(garbled, min_chars=20) == set()


def test_convert_to_pdfa_skips_when_output_type_is_plain_pdf(tmp_path: Path) -> None:
    src = make_blank_pdf(tmp_path / "in.pdf")
    out = tmp_path / "out.pdf"
    assert convert_to_pdfa(src, out, output_type="pdf") is False
    assert not out.exists()


def test_convert_to_pdfa_calls_ocrmypdf_with_positional_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import sys
    import types

    src = make_blank_pdf(tmp_path / "in.pdf")
    out = tmp_path / "out.pdf"
    captured: dict[str, object] = {}

    def fake_ocr(input_file_or_options: str, output_file: str, **kwargs: object) -> None:
        captured["args"] = (input_file_or_options, output_file)
        captured["kwargs"] = kwargs
        Path(output_file).write_bytes(b"%PDF-1.4 pdfa")

    fake_mod = types.ModuleType("ocrmypdf")
    fake_mod.ocr = fake_ocr  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ocrmypdf", fake_mod)

    assert convert_to_pdfa(src, out, output_type="pdfa") is True
    assert captured["args"] == (str(src), str(out))
    assert captured["kwargs"] == {
        "ocr_engine": "none",
        "skip_text": True,
        "output_type": "pdfa",
        "progress_bar": False,
    }
