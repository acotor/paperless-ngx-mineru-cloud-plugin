"""Unit tests for ZIP parsing, Markdown cleaning, and layout bbox extraction."""

from __future__ import annotations

import pytest

from paperless_mineru_cloud.errors import MineruExtractFailedError
from paperless_mineru_cloud.result_parser import (
    clean_markdown,
    extract_text_items_from_layout,
    html_to_text,
    parse_precision_zip,
)
from tests.conftest import make_precision_zip


def test_html_to_text_preserves_table_rows() -> None:
    html = (
        "<table><tr><th>Item</th><th>Price</th></tr>"
        "<tr><td>Paper</td><td>$12.00</td></tr></table>"
    )
    assert html_to_text(html) == "Item | Price\nPaper | $12.00"
    assert html_to_text(html, as_markdown=True) == (
        "| Item | Price |\n| --- | --- |\n| Paper | $12.00 |"
    )


def test_clean_markdown_removes_local_images_and_converts_tables() -> None:
    raw = (
        "# Monthly Statement\n\n"
        "##\n\n"
        "<!-- image-->\n\n"
        "![](images/fig1.jpg)\n\n"
        "![Architecture Diagram](images/diag.png)\n\n"
        "<table><tr><td>Date</td><td>2026-03-15</td></tr>"
        "<tr><td>Temp</td><td>$-10^{\\circ}\\mathrm{C}$</td></tr></table>\n\n"
        "Total is **USD 99.50** (\\*tax included).\n"
    )

    cleaned_md = clean_markdown(raw, output_format="markdown")
    assert "images/fig1.jpg" not in cleaned_md
    assert "<!-- image-->" not in cleaned_md
    assert "\n##\n" not in cleaned_md
    assert "Architecture Diagram" in cleaned_md
    expected_table = "| Date | 2026-03-15 |\n| --- | --- |\n| Temp | $-10^{\\circ}\\mathrm{C}$ |"
    assert expected_table in cleaned_md
    assert "# Monthly Statement" in cleaned_md
    assert "**USD 99.50**" in cleaned_md
    # GFM math and escapes preserved in markdown mode
    assert "\\*tax included" in cleaned_md

    cleaned_text = clean_markdown(raw, output_format="text")
    assert "#" not in cleaned_text
    assert "**" not in cleaned_text
    assert "Monthly Statement" in cleaned_text
    assert "USD 99.50" in cleaned_text
    assert "Date | 2026-03-15" in cleaned_text
    assert "*tax included" in cleaned_text


def test_extract_legacy_layout_bboxes() -> None:
    legacy = {
        "pdf_info": [
            {
                "page_idx": 0,
                "page_size": [1000, 2000],
                "para_blocks": [
                    {
                        "lines": [
                            {
                                "bbox": [100, 200, 900, 300],
                                "spans": [
                                    {"type": "text", "content": "Hello"},
                                    {"type": "text", "content": "World"},
                                ],
                            },
                            {
                                "bbox": [100, 400, 900, 800],
                                "spans": [
                                    {
                                        "type": "table",
                                        "bbox": [100, 400, 900, 800],
                                        "html": "<table><tr><td>A</td><td>B</td></tr></table>",
                                    },
                                ],
                            },
                        ],
                    },
                ],
            },
        ],
    }

    items = extract_text_items_from_layout(legacy)
    assert len(items) == 2
    assert items[0].page_idx == 0
    assert items[0].text == "Hello World"
    assert items[0].single_line is True
    assert items[0].bbox == pytest.approx((0.1, 0.1, 0.9, 0.15))

    assert items[1].text == "A | B"
    assert items[1].single_line is False
    assert items[1].bbox == pytest.approx((0.1, 0.2, 0.9, 0.4))


def test_extract_v1_layout_bboxes() -> None:
    v1 = {
        "pages": [
            {
                "page_idx": 1,
                "blocks": [
                    {"type": "image", "bbox": [0.1, 0.1, 0.5, 0.5], "content": "ignored"},
                    {
                        "type": "paragraph",
                        "bbox": [0.1, 0.2, 0.8, 0.3],
                        "content": [{"type": "text", "content": "Paragraph text"}],
                    },
                ],
            },
        ],
    }

    items = extract_text_items_from_layout(v1)
    assert len(items) == 1
    assert items[0].page_idx == 1
    assert items[0].text == "Paragraph text"
    assert items[0].bbox == pytest.approx((0.1, 0.2, 0.8, 0.3))


def test_parse_precision_zip_falls_back_to_content_list() -> None:
    zip_bytes = make_precision_zip(
        markdown="# Title\nBody",
        content_list=[
            {"type": "text", "page_idx": 0, "bbox": [100, 200, 500, 250], "text": "Title"},
            {
                "type": "table",
                "page_idx": 0,
                "bbox": [100, 300, 800, 500],
                "table_body": "<table><tr><td>K</td><td>V</td></tr></table>",
            },
        ],
    )

    parsed = parse_precision_zip(zip_bytes, content_format="markdown")
    assert parsed.cleaned_text == "# Title\nBody"
    assert len(parsed.text_items) == 2
    assert parsed.text_items[0].bbox == pytest.approx((0.1, 0.2, 0.5, 0.25))
    assert parsed.text_items[1].text == "K | V"


def test_parse_precision_zip_rejects_corrupted_archive() -> None:
    with pytest.raises(MineruExtractFailedError) as exc_info:
        parse_precision_zip(b"not-a-zip")
    assert exc_info.value.code == "INVALID_ZIP"


def test_extract_page_texts_from_items_preserves_block_paragraphs() -> None:
    from paperless_mineru_cloud.result_parser import TextItem, extract_page_texts_from_items

    items = [
        TextItem(0, (0.1, 0.1, 0.9, 0.15), "Line 1", single_line=True, block_no=1),
        TextItem(0, (0.1, 0.16, 0.9, 0.2), "Line 2", single_line=True, block_no=1),
        TextItem(0, (0.1, 0.3, 0.9, 0.4), "Block 2", single_line=False, block_no=2),
    ]
    pages = extract_page_texts_from_items(items, output_format="markdown")
    assert pages[0] == "Line 1\nLine 2\n\nBlock 2"


def test_parse_precision_zip_builds_per_page_gfm_from_content_list() -> None:
    content_list = [
        {"type": "discarded", "page_idx": 0, "text": "Repeated Header 1"},
        {"type": "text", "page_idx": 0, "text_level": 1, "text": "Warranty Card"},
        {"type": "text", "page_idx": 0, "text": "Continuous paragraph without line breaks."},
        {
            "type": "table",
            "page_idx": 1,
            "table_body": "<table><tr><td>Model</td><td>T1</td></tr>"
            "<tr><td>Status</td><td>OK</td></tr></table>",
        },
    ]
    z = make_precision_zip(markdown="# Warranty Card", content_list=content_list)
    parsed = parse_precision_zip(z, content_format="markdown")
    assert 0 in parsed.page_texts and 1 in parsed.page_texts
    assert "Repeated Header" not in parsed.page_texts[0]
    assert "# Warranty Card" in parsed.page_texts[0]
    assert "Continuous paragraph without line breaks." in parsed.page_texts[0]
    assert "| Model | T1 |\n| --- | --- |\n| Status | OK |" in parsed.page_texts[1]
