"""Parse MinerU Cloud ZIP archives, clean Markdown, and normalize layout bboxes."""

from __future__ import annotations

import io
import json
import re
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Any, Literal

from .errors import MineruExtractFailedError

_LEGACY_TEXT_SPANS = frozenset({"text", "inline_equation", "interline_equation", "code"})
_V1_SKIP_TYPES = frozenset({"image", "image_body", "table_body_image"})
_V1_HTML_TYPES = frozenset({"table", "table_body"})

_IMG_PATTERN = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_HTML_COMMENT_PATTERN = re.compile(r"<!--\s*image\s*-->", re.IGNORECASE)
_HTML_TABLE_PATTERN = re.compile(r"<table\b[^>]*>.*?</table>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_PATTERN = re.compile(r"<[^>]+>")
_LINK_PATTERN = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_HEADING_PATTERN = re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE)
_BLOCKQUOTE_PATTERN = re.compile(r"^\s{0,3}>\s?", re.MULTILINE)
_LIST_MARKER_PATTERN = re.compile(r"^\s{0,3}(?:[-*+]|\d+\.)\s+", re.MULTILINE)
_FENCE_PATTERN = re.compile(r"^\s*```[^\n]*$", re.MULTILINE)
_BOLD_ITALIC_PATTERN = re.compile(r"(\*\*|__)(.*?)\1", re.DOTALL)
_ITALIC_PATTERN = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
_INLINE_CODE_PATTERN = re.compile(r"`([^`\n]+)`")
_DISPLAY_MATH_PATTERN = re.compile(r"\$\$(.*?)\$\$", re.DOTALL)
_INLINE_MATH_PATTERN = re.compile(r"(?<!\$)\$([^$\n]+)\$(?!\$)")
_EMPTY_HEADING_PATTERN = re.compile(r"^\s*#{1,6}\s*$", re.MULTILINE)
_MULTI_BLANK_PATTERN = re.compile(r"\n{3,}")


@dataclass(frozen=True)
class TextItem:
    """Normalized text entry positioned on a PDF page (fractions in [0, 1], top-left origin)."""

    page_idx: int
    bbox: tuple[float, float, float, float]
    text: str
    single_line: bool = False
    block_no: int = 0


@dataclass(frozen=True)
class ParsedArchiveResult:
    """Extracted text, per-page Markdown, and layout items from a MinerU Precision result ZIP."""

    raw_markdown: str
    cleaned_text: str
    text_items: list[TextItem]
    page_texts: dict[int, str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.page_texts is None:
            object.__setattr__(self, "page_texts", {})


class _TableHTMLParser(HTMLParser):
    """Lightweight stdlib HTML-to-text converter preserving table cell structure."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._rows: list[list[str]] = []
        self._current_row: list[str] | None = None
        self._cell_parts: list[str] | None = None
        self._loose_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "tr":
            self._current_row = []
        elif t in ("td", "th"):
            if self._current_row is None:
                self._current_row = []
            self._cell_parts = []
        elif t == "br":
            if self._cell_parts is not None:
                self._cell_parts.append(" ")
            else:
                self._loose_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._cell_parts is not None:
            cell = " ".join("".join(self._cell_parts).split())
            if self._current_row is not None:
                self._current_row.append(cell)
            self._cell_parts = None
        elif t == "tr" and self._current_row is not None:
            if any(self._current_row):
                self._rows.append(self._current_row)
            self._current_row = None

    def handle_data(self, data: str) -> None:
        if self._cell_parts is not None:
            self._cell_parts.append(data)
        else:
            self._loose_parts.append(data)

    def get_text(self, *, as_markdown: bool = False) -> str:
        if self._rows:
            if as_markdown:
                width = max(len(row) for row in self._rows)
                if width > 0:
                    normalized = [
                        [cell.replace("|", r"\|") for cell in row] + [""] * (width - len(row))
                        for row in self._rows
                    ]
                    header = "| " + " | ".join(normalized[0]) + " |"
                    separator = "| " + " | ".join("---" for _ in range(width)) + " |"
                    body = ["| " + " | ".join(row) + " |" for row in normalized[1:]]
                    return "\n".join([header, separator, *body])
            lines = [" | ".join(cell for cell in row if cell) for row in self._rows]
            return "\n".join(line for line in lines if line)
        return " ".join("".join(self._loose_parts).split())


def html_to_text(html: str, *, as_markdown: bool = False) -> str:
    """Convert an HTML fragment (especially MinerU HTML tables) to text or GFM table."""
    if not html:
        return ""
    parser = _TableHTMLParser()
    parser.feed(html)
    parser.close()
    text = parser.get_text(as_markdown=as_markdown)
    if text:
        return text
    return " ".join(_HTML_TAG_PATTERN.sub(" ", html).split())


def _replace_image(match: re.Match[str]) -> str:
    alt = match.group(1).strip()
    target = match.group(2).strip()
    # Keep descriptive alt text if it is not just an image filename.
    if alt and alt != target and not alt.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
        return alt
    return ""


def clean_markdown(
    markdown: str,
    *,
    output_format: Literal["markdown", "text"] = "markdown",
) -> str:
    """Clean MinerU Markdown for Paperless-ngx full-text search, tagging, and date parsing."""
    if not markdown:
        return ""

    text = markdown.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    as_gfm_table = output_format == "markdown"
    # Convert embedded HTML tables to GFM Markdown tables (markdown) or readable rows (text).
    text = _HTML_TABLE_PATTERN.sub(
        lambda m: f"\n{html_to_text(m.group(0), as_markdown=as_gfm_table)}\n",
        text,
    )
    # Remove meaningless local ZIP image references like ![](images/abc.jpg)
    # and Flash API placeholder comments like <!-- image-->.
    text = _IMG_PATTERN.sub(_replace_image, text)
    text = _HTML_COMMENT_PATTERN.sub("", text)
    text = _EMPTY_HEADING_PATTERN.sub("", text)

    if output_format == "text":
        text = _FENCE_PATTERN.sub("", text)
        text = _HEADING_PATTERN.sub("", text)
        text = _BLOCKQUOTE_PATTERN.sub("", text)
        text = _LIST_MARKER_PATTERN.sub("", text)
        text = _LINK_PATTERN.sub(r"\1", text)
        text = _BOLD_ITALIC_PATTERN.sub(r"\2", text)
        text = _ITALIC_PATTERN.sub(r"\1", text)
        text = _INLINE_CODE_PATTERN.sub(r"\1", text)
        text = _DISPLAY_MATH_PATTERN.sub(lambda m: m.group(1).strip(), text)
        text = _INLINE_MATH_PATTERN.sub(r"\1", text)
        text = _HTML_TAG_PATTERN.sub(" ", text)
        text = re.sub(r"\\([*_~%$#])", r"\1", text)

    lines = [line.rstrip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = _MULTI_BLANK_PATTERN.sub("\n\n", text)
    return text.strip()


# ----------------------------------------------------------------------
# Layout & bounding-box extraction (supports legacy, v1, and content_list)
# ----------------------------------------------------------------------


def _valid_bbox(value: Any) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) == 4
        and all(isinstance(v, (int, float)) for v in value)
    )


def _clamp_bbox(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
) -> tuple[float, float, float, float] | None:
    x0, x1 = sorted((max(0.0, min(1.0, x0)), max(0.0, min(1.0, x1))))
    y0, y1 = sorted((max(0.0, min(1.0, y0)), max(0.0, min(1.0, y1))))
    if x1 - x0 <= 0.0 or y1 - y0 <= 0.0:
        return None
    return (x0, y0, x1, y1)


def _make_item(
    page_idx: int,
    bbox: list[float] | tuple[float, ...],
    w: float,
    h: float,
    text: str,
    single_line: bool,
    block_no: int,
) -> TextItem | None:
    cleaned = text.strip()
    if not cleaned or w <= 0 or h <= 0:
        return None
    norm = _clamp_bbox(bbox[0] / w, bbox[1] / h, bbox[2] / w, bbox[3] / h)
    if norm is None:
        return None
    return TextItem(page_idx, norm, cleaned, single_line, block_no)


def _extract_legacy(middle: dict[str, Any]) -> list[TextItem]:
    """Extract from MinerU 2.x/3.x middle/layout JSON (``pdf_info[].para_blocks[]``)."""
    items: list[TextItem] = []
    block_no = 0
    for page in middle.get("pdf_info") or []:
        if not isinstance(page, dict):
            continue
        page_idx = int(page.get("page_idx", 0))
        size = page.get("page_size") or []
        if len(size) != 2 or not size[0] or not size[1]:
            continue
        w, h = float(size[0]), float(size[1])
        blocks = list(page.get("para_blocks") or []) + list(page.get("discarded_blocks") or [])
        for block in blocks:
            if not isinstance(block, dict):
                continue
            block_no += 1
            items.extend(_legacy_block(block, page_idx, w, h, block_no))
    return items


def _legacy_block(
    block: dict[str, Any],
    page_idx: int,
    w: float,
    h: float,
    block_no: int,
) -> list[TextItem]:
    items: list[TextItem] = []
    for child in block.get("blocks") or []:
        if isinstance(child, dict):
            items.extend(_legacy_block(child, page_idx, w, h, block_no))

    for line in block.get("lines") or []:
        if not isinstance(line, dict):
            continue
        texts: list[str] = []
        for span in line.get("spans") or []:
            if not isinstance(span, dict):
                continue
            span_type = span.get("type")
            if span_type in _LEGACY_TEXT_SPANS and isinstance(span.get("content"), str):
                texts.append(span["content"])
            elif span_type == "table" and isinstance(span.get("html"), str):
                bbox = span.get("bbox") if _valid_bbox(span.get("bbox")) else line.get("bbox")
                if _valid_bbox(bbox):
                    item = _make_item(
                        page_idx,
                        bbox,
                        w,
                        h,
                        html_to_text(span["html"]),
                        False,
                        block_no,
                    )
                    if item:
                        items.append(item)

        line_text = " ".join(" ".join(texts).split())
        if line_text and _valid_bbox(line.get("bbox")):
            item = _make_item(page_idx, line["bbox"], w, h, line_text, True, block_no)
            if item:
                items.append(item)
    return items


def _v1_span_text(spans: list[Any]) -> str:
    parts: list[str] = []
    for span in spans:
        if not isinstance(span, dict):
            continue
        content = span.get("content")
        if span.get("type") == "hyperlink" and isinstance(content, list):
            parts.append(_v1_span_text(content))
        elif span.get("type") in ("text", "equation_inline", "code_inline") and isinstance(
            content, str
        ):
            parts.append(content)
    return "".join(parts)


def _is_v1_block_list(content: Any) -> bool:
    return (
        isinstance(content, list)
        and bool(content)
        and all(isinstance(c, dict) for c in content)
        and any(("index" in c or "bbox" in c or "blocks" in c) for c in content)
    )


def _extract_v1(middle: dict[str, Any]) -> list[TextItem]:
    """Extract from MinerU v1 middle/layout JSON (``pages[].blocks[]``, [0, 1] bboxes)."""
    items: list[TextItem] = []
    block_no = 0
    for page in middle.get("pages") or []:
        if not isinstance(page, dict):
            continue
        page_idx = int(page.get("page_idx", 0))
        for block in page.get("blocks") or []:
            if not isinstance(block, dict):
                continue
            block_no += 1
            _v1_block(block, None, page_idx, block_no, items)
    return items


def _v1_block(
    block: dict[str, Any],
    inherited: list[float] | None,
    page_idx: int,
    block_no: int,
    out: list[TextItem],
) -> None:
    btype = block.get("type")
    bbox = block.get("bbox") if _valid_bbox(block.get("bbox")) else inherited
    if btype in _V1_SKIP_TYPES:
        return
    content = block.get("content")
    if _is_v1_block_list(content):
        for child in content:
            _v1_block(child, bbox, page_idx, block_no, out)
        return
    if btype in _V1_HTML_TYPES and isinstance(content, str):
        text = html_to_text(content) if "<" in content else content
    elif isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = _v1_span_text(content)
    else:
        return

    if not text.strip() or bbox is None:
        return
    # Support both [0, 1] normalized bboxes and [0, 1000] coordinates.
    scale = 1000.0 if max(float(v) for v in bbox) > 1.5 else 1.0
    norm = _clamp_bbox(
        float(bbox[0]) / scale,
        float(bbox[1]) / scale,
        float(bbox[2]) / scale,
        float(bbox[3]) / scale,
    )
    if norm is not None:
        out.append(TextItem(page_idx, norm, text.strip(), False, block_no))


def _extract_content_list(entries: list[Any]) -> list[TextItem]:
    """Extract from MinerU ``*_content_list.json`` (0..1000 normalized bboxes)."""
    items: list[TextItem] = []
    block_no = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        bbox = entry.get("bbox")
        if not _valid_bbox(bbox):
            continue
        page_idx = int(entry.get("page_idx", 0))
        block_no += 1

        parts: list[str] = []
        if isinstance(entry.get("text"), str) and entry["text"].strip():
            parts.append(entry["text"].strip())
        if isinstance(entry.get("table_body"), str) and entry["table_body"].strip():
            parts.append(html_to_text(entry["table_body"]))
        if isinstance(entry.get("latex"), str) and entry["latex"].strip():
            parts.append(entry["latex"].strip())
        for list_field in ("table_caption", "table_footnote", "image_caption", "image_footnote"):
            val = entry.get(list_field)
            if isinstance(val, list):
                joined = " ".join(str(x).strip() for x in val if str(x).strip())
                if joined:
                    parts.append(joined)
            elif isinstance(val, str) and val.strip():
                parts.append(val.strip())

        combined = "\n".join(p for p in parts if p).strip()
        if not combined:
            continue

        scale = 1000.0 if max(float(v) for v in bbox) > 1.5 else 1.0
        item = _make_item(page_idx, bbox, scale, scale, combined, False, block_no)
        if item:
            items.append(item)
    return items


def extract_text_items_from_layout(data: Any) -> list[TextItem]:
    """Extract normalized ``TextItem`` entries from any supported MinerU JSON structure."""
    if isinstance(data, dict):
        if "pdf_info" in data:
            return _extract_legacy(data)
        if "pages" in data:
            return _extract_v1(data)
    if isinstance(data, list):
        return _extract_content_list(data)
    return []


def _extract_page_texts_from_content_list(
    entries: list[Any],
    *,
    output_format: Literal["markdown", "text"] = "markdown",
) -> dict[int, str]:
    """Build per-page Markdown/text from MinerU ``*_content_list.json``.

    Preserves joined paragraphs, heading levels, and HTML->GFM tables per page
    while omitting discarded headers/footers.
    """
    by_page: dict[int, list[str]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        etype = str(entry.get("type") or "").lower()
        if etype == "discarded":
            continue
        page_idx = int(entry.get("page_idx", 0))
        parts: list[str] = []

        if isinstance(entry.get("text"), str) and entry["text"].strip():
            txt = entry["text"].strip()
            level = entry.get("text_level")
            if (
                output_format == "markdown"
                and isinstance(level, int)
                and 1 <= level <= 6
                and not txt.startswith("#")
            ):
                txt = f"{'#' * level} {txt}"
            parts.append(txt)

        if isinstance(entry.get("table_caption"), list):
            cap = " ".join(str(x).strip() for x in entry["table_caption"] if str(x).strip())
            if cap:
                parts.append(cap)
        elif isinstance(entry.get("table_caption"), str) and entry["table_caption"].strip():
            parts.append(entry["table_caption"].strip())

        if isinstance(entry.get("table_body"), str) and entry["table_body"].strip():
            parts.append(entry["table_body"].strip())

        if isinstance(entry.get("table_footnote"), list):
            fn = " ".join(str(x).strip() for x in entry["table_footnote"] if str(x).strip())
            if fn:
                parts.append(fn)
        elif isinstance(entry.get("table_footnote"), str) and entry["table_footnote"].strip():
            parts.append(entry["table_footnote"].strip())

        if isinstance(entry.get("latex"), str) and entry["latex"].strip():
            parts.append(entry["latex"].strip())

        for cap_field in ("image_caption", "image_footnote"):
            val = entry.get(cap_field)
            if isinstance(val, list):
                joined = " ".join(str(x).strip() for x in val if str(x).strip())
                if joined:
                    parts.append(joined)
            elif isinstance(val, str) and val.strip():
                parts.append(val.strip())

        block = "\n\n".join(p for p in parts if p).strip()
        if block:
            by_page.setdefault(page_idx, []).append(block)

    result: dict[int, str] = {}
    for page_idx, blocks in by_page.items():
        cleaned = clean_markdown("\n\n".join(blocks), output_format=output_format)
        if cleaned:
            result[page_idx] = cleaned
    return result


def parse_precision_zip(
    zip_bytes: bytes,
    *,
    content_format: Literal["markdown", "text"] = "markdown",
) -> ParsedArchiveResult:
    """Extract Markdown and layout coordinates from a MinerU Precision result ZIP."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise MineruExtractFailedError(
            "MinerU returned a corrupted or invalid result ZIP archive.",
            code="INVALID_ZIP",
            stage="result_parse",
            hint="Retry document consumption; if persistent, check MinerU service status.",
        ) from exc

    full_md: str | None = None
    fallback_md: str | None = None
    layout_json: Any = None
    content_list_json: Any = None

    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = PurePosixPath(info.filename).name
            lower_name = name.lower()
            suffix = PurePosixPath(name).suffix.lower()

            if suffix == ".md":
                decoded = zf.read(info.filename).decode("utf-8", errors="replace")
                if lower_name == "full.md":
                    full_md = decoded
                elif fallback_md is None:
                    fallback_md = decoded
            elif suffix == ".json":
                is_layout = lower_name == "layout.json" or lower_name.endswith(
                    ("_middle.json", "middle.json")
                )
                is_content_list = lower_name == "content_list.json" or lower_name.endswith(
                    "_content_list.json"
                )
                if not (is_layout or is_content_list):
                    continue
                try:
                    parsed = json.loads(zf.read(info.filename).decode("utf-8", errors="replace"))
                except (json.JSONDecodeError, ValueError):
                    continue
                if is_layout and layout_json is None:
                    layout_json = parsed
                elif is_content_list and content_list_json is None:
                    content_list_json = parsed

    text_items: list[TextItem] = []
    if layout_json is not None:
        text_items = extract_text_items_from_layout(layout_json)
    if not text_items and content_list_json is not None:
        text_items = extract_text_items_from_layout(content_list_json)

    raw_markdown = full_md if full_md is not None else (fallback_md or "")
    cleaned_text = clean_markdown(raw_markdown, output_format=content_format)
    if not cleaned_text and text_items:
        cleaned_text = "\n".join(item.text for item in text_items).strip()

    page_texts: dict[int, str] = {}
    if isinstance(content_list_json, list):
        page_texts = _extract_page_texts_from_content_list(
            content_list_json,
            output_format=content_format,
        )

    return ParsedArchiveResult(
        raw_markdown=raw_markdown,
        cleaned_text=cleaned_text,
        text_items=text_items,
        page_texts=page_texts,
    )


def remap_page_texts(
    page_texts: dict[int, str],
    orig_page_indices: list[int],
) -> dict[int, str]:
    """Remap chunk-local 0-based ``page_idx`` keys back to original PDF page indices."""
    return {
        orig_page_indices[idx]: text
        for idx, text in page_texts.items()
        if 0 <= idx < len(orig_page_indices) and text.strip()
    }


def remap_text_items(
    items: list[TextItem],
    orig_page_indices: list[int],
) -> list[TextItem]:
    """Remap chunk-local 0-based ``page_idx`` values back to original PDF page indices."""
    remapped: list[TextItem] = []
    for item in items:
        if 0 <= item.page_idx < len(orig_page_indices):
            remapped.append(
                TextItem(
                    page_idx=orig_page_indices[item.page_idx],
                    bbox=item.bbox,
                    text=item.text,
                    single_line=item.single_line,
                    block_no=item.block_no,
                ),
            )
    return remapped


def extract_page_texts_from_items(
    items: list[TextItem],
    *,
    output_format: Literal["markdown", "text"] = "markdown",
) -> dict[int, str]:
    """Group ``TextItem`` texts by ``page_idx``, separating distinct blocks with blank lines."""
    by_page: dict[int, list[TextItem]] = {}
    for item in items:
        if item.text.strip():
            by_page.setdefault(item.page_idx, []).append(item)

    result: dict[int, str] = {}
    for page_idx, page_items in by_page.items():
        chunks: list[str] = []
        prev_block: int | None = None
        for item in page_items:
            if prev_block is not None:
                chunks.append("\n" if item.block_no == prev_block else "\n\n")
            chunks.append(item.text.strip())
            prev_block = item.block_no
        raw_page = "".join(chunks)
        cleaned = clean_markdown(raw_page, output_format=output_format)
        if cleaned:
            result[page_idx] = cleaned
    return result
