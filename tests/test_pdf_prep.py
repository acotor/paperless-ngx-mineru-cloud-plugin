"""Unit tests for pre-upload PDF sanitization, per-page analysis, and greedy chunking."""

from __future__ import annotations

from pathlib import Path

import pikepdf
import pytest

from paperless_mineru_cloud.errors import MineruFileLimitError, MineruInvalidDocumentError
from paperless_mineru_cloud.pdf_prep import (
    analyze_pages,
    build_pdf_chunks,
    is_text_garbled,
    normalize_native_text,
    prepare_upload_copy,
    safe_upload_filename,
)
from paperless_mineru_cloud.result_parser import TextItem
from paperless_mineru_cloud.textlayer import add_text_layer
from tests.conftest import make_blank_pdf


def test_normalize_native_text_collapses_tabs_and_spaces() -> None:
    raw = "  Powered\tby\t\t26   Tera-Operations  \n\tSecond\tline  \n"
    assert normalize_native_text(raw) == "Powered by 26 Tera-Operations\nSecond line"


def test_is_text_garbled_detects_cid_pua_and_gibberish_without_false_positives() -> None:
    # Clean bilingual / technical / RoHS table text -> False
    assert is_text_garbled("") is False
    assert is_text_garbled("Aqara温湿度传感器 T1 是一款基于 Zigbee 3.0 的设备。") is False
    assert is_text_garbled("| 部件 | Pb | Hg |\n| --- | --- | --- |\n| PCB | × | ○ |") is False
    assert is_text_garbled("Defaults to $0 \\mathrm{~Pa}$ and $-10^{\\circ}\\mathrm{C}$.") is False

    # Broken /ToUnicode CMap -> (cid:xxx) placeholders -> True
    cid_text = " ".join(f"(cid:{i})" for i in range(1, 20))
    assert is_text_garbled(cid_text) is True

    # Replacement chars & Private Use Area glyphs -> True
    assert is_text_garbled("Hello " + "\ufffd" * 10 + " world") is True
    assert is_text_garbled("Normal " + "\ue001\ue002\ue003\ue004\ue005" * 3) is True

    # Severe non-language symbol gibberish -> True
    assert is_text_garbled("❏❐❑❒❖❘❙❚❝❞" * 5) is True


def test_analyze_pages_marks_garbled_page_as_not_born_digital(tmp_path: Path) -> None:
    base = make_blank_pdf(tmp_path / "garbled_base.pdf", pages=2)
    doc = tmp_path / "garbled.pdf"
    clean_text = "This page has completely normal readable digital text for testing."
    garbled_text = " ".join(f"(cid:{i})" for i in range(1, 25))
    add_text_layer(
        base,
        [
            TextItem(page_idx=0, bbox=(0.1, 0.1, 0.9, 0.2), text=clean_text, single_line=True),
            TextItem(page_idx=1, bbox=(0.1, 0.1, 0.9, 0.2), text=garbled_text, single_line=True),
        ],
        doc,
    )

    infos = analyze_pages(doc, min_chars=20)
    assert len(infos) == 2
    assert infos[0].is_born_digital is True and infos[0].is_garbled is False
    assert infos[1].is_born_digital is False and infos[1].is_garbled is True


def test_safe_upload_filename_preserves_ascii_and_normalizes_special_names() -> None:
    assert safe_upload_filename(Path("invoice_2026.pdf")) == "invoice_2026.pdf"

    cn_name = safe_upload_filename(Path("格力中央空调说明书 #1 (完整版).pdf"))
    assert cn_name.startswith("doc_") and cn_name.endswith(".pdf")
    assert cn_name.isascii()

    chunk_name = safe_upload_filename(Path("invoice.pdf"), chunk_index=1)
    assert chunk_name.endswith("_part002.pdf")
    assert chunk_name.isascii()


def test_prepare_upload_copy_respects_strip_owner_password_flag(tmp_path: Path) -> None:
    src = tmp_path / "restricted.pdf"
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    # Owner password only (empty user password -> opens without password, but is_encrypted=True)
    pdf.save(
        src,
        encryption=pikepdf.Encryption(
            user="",
            owner="owner-only-secret",
            allow=pikepdf.Permissions(extract=False),
            R=4,
        ),
    )
    pdf.close()

    with pikepdf.open(src) as check_src:
        assert check_src.is_encrypted is True

    # Default (strip_owner_password=False): returns original file untouched
    unchanged = prepare_upload_copy(src, tmp_path / "should_not_exist.pdf")
    assert unchanged == src
    assert not (tmp_path / "should_not_exist.pdf").exists()

    # Opt-in (strip_owner_password=True): writes unencrypted temporary copy without modifying src
    cleaned = prepare_upload_copy(src, tmp_path / "clean.pdf", strip_owner_password=True)
    assert cleaned != src
    with pikepdf.open(cleaned) as check_clean:
        assert check_clean.is_encrypted is False
    with pikepdf.open(src) as check_src_after:
        assert check_src_after.is_encrypted is True


def test_build_pdf_chunks_requires_opt_in_for_restricted_pdf(tmp_path: Path) -> None:
    src = tmp_path / "restricted_multi.pdf"
    pdf = pikepdf.new()
    for _ in range(3):
        pdf.add_blank_page(page_size=(612, 792))
    pdf.save(
        src,
        encryption=pikepdf.Encryption(
            user="",
            owner="owner-only-secret",
            allow=pikepdf.Permissions(extract=False),
            R=4,
        ),
    )
    pdf.close()

    with pytest.raises(MineruInvalidDocumentError) as exc_info:
        build_pdf_chunks(
            src,
            [0, 1, 2],
            tmp_path / "out_blocked",
            effective_mode="flash",
            max_pages=2,
            max_bytes=10 * 1024 * 1024,
            max_chunks=4,
        )
    assert exc_info.value.code == "PDF_RESTRICTED"

    chunks = build_pdf_chunks(
        src,
        [0, 1, 2],
        tmp_path / "out_allowed",
        effective_mode="flash",
        max_pages=2,
        max_bytes=10 * 1024 * 1024,
        max_chunks=4,
        strip_owner_password=True,
    )
    assert len(chunks) == 2
    for chunk in chunks:
        with pikepdf.open(chunk.chunk_path) as check_chunk:
            assert check_chunk.is_encrypted is False


def test_analyze_pages_distinguishes_digital_and_scanned_pages(tmp_path: Path) -> None:
    base = make_blank_pdf(tmp_path / "mixed_base.pdf", pages=3)
    mixed = tmp_path / "mixed.pdf"
    # Give page 0 and page 2 plenty of embedded text; leave page 1 blank (scanned)
    long_text = "This page has plenty of searchable embedded digital text for Paperless."
    add_text_layer(
        base,
        [
            TextItem(page_idx=0, bbox=(0.1, 0.1, 0.9, 0.2), text=long_text, single_line=True),
            TextItem(page_idx=2, bbox=(0.1, 0.1, 0.9, 0.2), text=long_text, single_line=True),
        ],
        mixed,
    )

    infos = analyze_pages(mixed, min_chars=20)
    assert len(infos) == 3
    assert infos[0].is_born_digital is True
    assert infos[1].is_born_digital is False
    assert infos[2].is_born_digital is True


def test_build_pdf_chunks_splits_by_page_count_and_enforces_max_chunks(tmp_path: Path) -> None:
    src = make_blank_pdf(tmp_path / "ten.pdf", pages=10)
    chunks = build_pdf_chunks(
        src,
        list(range(10)),
        tmp_path / "out",
        effective_mode="flash",
        max_pages=4,
        max_bytes=10 * 1024 * 1024,
        max_chunks=4,
    )
    assert len(chunks) == 3
    assert [c.orig_page_indices for c in chunks] == [[0, 1, 2, 3], [4, 5, 6, 7], [8, 9]]
    for c in chunks:
        with pikepdf.open(c.chunk_path) as p:
            assert len(p.pages) == len(c.orig_page_indices)

    with pytest.raises(MineruFileLimitError) as exc_info:
        build_pdf_chunks(
            src,
            list(range(10)),
            tmp_path / "out_fail",
            effective_mode="flash",
            max_pages=4,
            max_bytes=10 * 1024 * 1024,
            max_chunks=2,
        )
    assert exc_info.value.code == "-30003"


def test_build_pdf_chunks_shrinks_by_byte_size_limit(tmp_path: Path) -> None:
    import random

    rng = random.Random(42)
    # Create a 6-page PDF where each page carries ~6 KB of deterministic incompressible bytes
    src = tmp_path / "heavy.pdf"
    pdf = pikepdf.new()
    for _ in range(6):
        page = pdf.add_blank_page(page_size=(612, 792))
        page.obj["/MyBlob"] = pdf.make_stream(rng.randbytes(6000))
    pdf.save(src)
    pdf.close()

    # Cap each chunk at 15 KB so 6 pages (~36 KB) must binary-search shrink into multiple chunks
    chunks = build_pdf_chunks(
        src,
        list(range(6)),
        tmp_path / "out_bytes",
        effective_mode="flash",
        max_pages=6,
        max_bytes=15_000,
        max_chunks=6,
    )
    assert len(chunks) >= 3
    assert sum(len(c.orig_page_indices) for c in chunks) == 6
    assert all(c.size_bytes <= 15_000 for c in chunks)
