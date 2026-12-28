"""Optional invisible text-layer writer and PDF/A packager for Archive PDFs.

Writes invisible text in PDF render mode 3 (``3 Tr``) using an Identity-H
glyphless CID font (embedding OCRmyPDF's ``Occulta.ttf`` when available),
aligned to each MinerU bounding box while respecting page ``/CropBox`` and
``/Rotate``. Optionally converts the resulting PDF to PDF/A via OCRmyPDF with
``ocr_engine="none"`` so Tesseract is never invoked.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable
from importlib import resources
from pathlib import Path

import pikepdf

from .pdf_prep import is_text_garbled
from .result_parser import TextItem

logger = logging.getLogger("paperless.parsing.mineru_cloud")

_GLYPH_WIDTH = 0.5  # em, matches /DW 500
_ASCENT = 0.8
_LINE_SPACING = 1.15
_MIN_LINE_HSCALE = 0.5


def _font_program() -> bytes | None:
    """Return OCRmyPDF's glyphless Occulta.ttf font bytes if available."""
    try:
        return resources.files("ocrmypdf.data").joinpath("Occulta.ttf").read_bytes()
    except Exception:
        return None


def _to_unicode_cmap() -> bytes:
    ranges = [
        f"<{hi:02X}00> <{hi:02X}FF> <{hi:02X}00>"
        for hi in range(256)
        if not 0xD8 <= hi <= 0xDF
    ]
    chunks = []
    for i in range(0, len(ranges), 100):
        part = ranges[i : i + 100]
        chunks.append(f"{len(part)} beginbfrange\n" + "\n".join(part) + "\nendbfrange")
    body = "\n".join(chunks)
    return (
        "/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
        "/CMapName /Adobe-Identity-UCS def\n/CMapType 2 def\n"
        "1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
        f"{body}\nendcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
    ).encode("ascii")


def _make_font(pdf: pikepdf.Pdf) -> pikepdf.Object:
    # Glyph ID 4 in Occulta.ttf is a blank glyph with a 500-unit advance.
    gid = 4
    cid_to_gid = pdf.make_stream(gid.to_bytes(2, "big") * 65536)
    descriptor = pikepdf.Dictionary(
        Type=pikepdf.Name.FontDescriptor,
        FontName=pikepdf.Name("/MinerUCloudGlyphLess"),
        Flags=5,
        FontBBox=[0, -200, 500, 800],
        ItalicAngle=0,
        Ascent=800,
        Descent=-200,
        CapHeight=800,
        StemV=80,
    )
    program = _font_program()
    if program:
        descriptor[pikepdf.Name.FontFile2] = pdf.make_stream(program)

    cid_font = pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.CIDFontType2,
        BaseFont=pikepdf.Name("/MinerUCloudGlyphLess"),
        CIDSystemInfo=pikepdf.Dictionary(
            Registry=pikepdf.String("Adobe"),
            Ordering=pikepdf.String("Identity"),
            Supplement=0,
        ),
        FontDescriptor=pdf.make_indirect(descriptor),
        DW=int(_GLYPH_WIDTH * 1000),
        CIDToGIDMap=cid_to_gid,
    )
    font = pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type0,
        BaseFont=pikepdf.Name("/MinerUCloudGlyphLess"),
        Encoding=pikepdf.Name("/Identity-H"),
        DescendantFonts=[pdf.make_indirect(cid_font)],
        ToUnicode=pdf.make_stream(_to_unicode_cmap()),
    )
    return pdf.make_indirect(font)


def _encode_hex(text: str) -> str:
    """Encode BMP characters as Identity-H UTF-16BE hex (non-BMP becomes U+FFFD)."""
    return "".join(
        f"{ord(c) if ord(c) <= 0xFFFF and not 0xD800 <= ord(c) <= 0xDFFF else 0xFFFD:04X}"
        for c in text
    )


def wrap_block(text: str, width: float, height: float) -> list[str]:
    """Split block text into lines filling a ``width`` x ``height`` box.

    Handles both whitespace-delimited Latin text and unspaced CJK paragraphs.
    """
    paragraphs = [" ".join(p.split()) for p in text.splitlines()]
    paragraphs = [p for p in paragraphs if p]
    if not paragraphs:
        return []

    total_chars = sum(len(p) for p in paragraphs)
    k = max(
        len(paragraphs),
        round(math.sqrt(total_chars * _GLYPH_WIDTH * height * _LINE_SPACING / max(width, 1e-6))),
    )
    target = max(1, math.ceil(total_chars / k))

    lines: list[str] = []
    for paragraph in paragraphs:
        current = ""
        for word in paragraph.split(" "):
            if len(word) > target:
                if current:
                    lines.append(current)
                    current = ""
                for idx in range(0, len(word), target):
                    chunk = word[idx : idx + target]
                    if len(chunk) == target:
                        lines.append(chunk)
                    else:
                        current = chunk
                continue
            if current and len(current) + 1 + len(word) > target:
                lines.append(current)
                current = word
            else:
                current = f"{current} {word}" if current else word
        if current:
            lines.append(current)
    return lines


class _PageGeometry:
    """Maps displayed-page fractions (top-left origin) into PDF user space."""

    def __init__(self, page: pikepdf.Page) -> None:
        box = page.obj.get("/CropBox") or page.mediabox
        llx, lly, urx, ury = (float(v) for v in box)
        self.llx, self.lly = min(llx, urx), min(lly, ury)
        self.urx, self.ury = max(llx, urx), max(lly, ury)
        self.rotate = int(page.obj.get("/Rotate", 0)) % 360
        w, h = self.urx - self.llx, self.ury - self.lly
        self.disp_w, self.disp_h = (h, w) if self.rotate in (90, 270) else (w, h)

    def point(self, fx: float, fy: float) -> tuple[float, float]:
        x_disp, y_disp = fx * self.disp_w, fy * self.disp_h
        if self.rotate == 90:
            return self.llx + y_disp, self.lly + x_disp
        if self.rotate == 180:
            return self.urx - x_disp, self.lly + y_disp
        if self.rotate == 270:
            return self.urx - y_disp, self.ury - x_disp
        return self.llx + x_disp, self.ury - y_disp

    def basis(self) -> tuple[int, int, int, int]:
        return {
            0: (1, 0, 0, 1),
            90: (0, 1, -1, 0),
            180: (-1, 0, 0, -1),
            270: (0, -1, 1, 0),
        }.get(self.rotate, (1, 0, 0, 1))


def _line_ops(
    geo: _PageGeometry,
    font_name: str,
    text: str,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
) -> str:
    width = (x1 - x0) * geo.disp_w
    height = (y1 - y0) * geo.disp_h
    if not text or width <= 0 or height <= 0:
        return ""
    size = height
    natural = len(text) * _GLYPH_WIDTH * size
    hscale = 100.0 * width / natural if natural > 0 else 100.0
    bx, by = geo.point(x0, y0 + _ASCENT * (y1 - y0))
    dx, dy, ux, uy = geo.basis()
    return (
        f"BT 3 Tr /{font_name} {size:.2f} Tf {hscale:.2f} Tz "
        f"{dx} {dy} {ux} {uy} {bx:.2f} {by:.2f} Tm <{_encode_hex(text)}> Tj ET\n"
    )


def _fits_one_line(text: str, width: float, height: float) -> bool:
    return width >= _MIN_LINE_HSCALE * len(text) * _GLYPH_WIDTH * height


def _page_ops(geo: _PageGeometry, font_name: str, items: Iterable[TextItem]) -> str:
    ops: list[str] = []
    for item in items:
        x0, y0, x1, y1 = item.bbox
        width = (x1 - x0) * geo.disp_w
        height = (y1 - y0) * geo.disp_h
        if item.single_line:
            text = " ".join(item.text.split())
            if _fits_one_line(text, width, height):
                ops.append(_line_ops(geo, font_name, text, x0, y0, x1, y1))
                continue
        lines = wrap_block(item.text, width, height)
        if not lines:
            continue
        step = (y1 - y0) / len(lines)
        line_h = step / _LINE_SPACING
        for idx, line in enumerate(lines):
            top = y0 + idx * step
            ops.append(_line_ops(geo, font_name, line, x0, top, x1, top + line_h))
    return "".join(ops)


def pages_with_text(pdf_path: Path, *, min_chars: int = 20) -> set[int]:
    """Return 0-based page indices that already contain usable, non-garbled embedded text."""
    try:
        from pdfminer.high_level import extract_pages
        from pdfminer.layout import LTTextContainer
    except ImportError:
        return set()

    existing: set[int] = set()
    try:
        for idx, page_layout in enumerate(extract_pages(str(pdf_path))):
            parts: list[str] = []
            for element in page_layout:
                if isinstance(element, LTTextContainer):
                    parts.append(element.get_text())
            page_text = "\n".join(parts)
            chars = len("".join(page_text.split()))
            if chars >= min_chars and not is_text_garbled(page_text):
                existing.add(idx)
    except Exception as exc:
        logger.debug("Skipping per-page embedded text check for %s: %s", pdf_path.name, exc)
    return existing


def add_text_layer(
    source: Path,
    items: list[TextItem],
    output: Path,
    *,
    skip_pages: set[int] | None = None,
) -> int:
    """Overlay invisible searchable text onto ``source`` and save to ``output``."""
    skip = skip_pages or set()
    by_page: dict[int, list[TextItem]] = {}
    for item in items:
        by_page.setdefault(item.page_idx, []).append(item)

    touched = 0
    with pikepdf.open(source) as pdf:
        font = None
        for page_idx, page in enumerate(pdf.pages):
            page_items = by_page.get(page_idx)
            if not page_items or page_idx in skip:
                continue
            if font is None:
                font = _make_font(pdf)
            resource_name = page.add_resource(font, pikepdf.Name.Font, prefix="FMinerU")
            ops = _page_ops(_PageGeometry(page), str(resource_name).lstrip("/"), page_items)
            if not ops:
                continue
            page.contents_add(pdf.make_stream(b"q\n"), prepend=True)
            page.contents_add(pdf.make_stream(b"\nQ\n" + ops.encode("ascii")))
            touched += 1
        pdf.save(output)

    logger.debug("Wrote invisible text layer to %d page(s) in %s", touched, output)
    return touched


def convert_to_pdfa(
    source: Path,
    output: Path,
    *,
    output_type: str = "pdfa",
) -> bool:
    """Wrap ``source`` as PDF/A using OCRmyPDF with ``ocr_engine='none'``."""
    normalized = (output_type or "").strip().lower()
    if not normalized.startswith("pdfa"):
        return False

    try:
        import ocrmypdf
    except ImportError:
        logger.debug("ocrmypdf not installed; skipping PDF/A conversion.")
        return False

    try:
        # Pass input/output positionally for compatibility with ocrmypdf 16 & 17+
        # (where the first parameter is named ``input_file_or_options``).
        ocrmypdf.ocr(
            str(source),
            str(output),
            ocr_engine="none",
            skip_text=True,
            output_type=normalized,
            progress_bar=False,
        )
        return output.is_file()
    except Exception as exc:
        logger.warning(
            "PDF/A conversion (%s) failed; keeping plain text-layered PDF archive: %s",
            normalized,
            exc,
        )
        return False
