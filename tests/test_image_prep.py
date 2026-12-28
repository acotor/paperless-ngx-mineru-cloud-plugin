"""Unit tests for image validation, EXIF/alpha/multi-page TIFF PDF conversion, and thumbnails."""

from __future__ import annotations

from pathlib import Path

import pikepdf
import pytest
from PIL import Image

from paperless_mineru_cloud.errors import MineruInvalidDocumentError
from paperless_mineru_cloud.image_prep import (
    image_to_pdf,
    inspect_image,
    is_image_mime,
    make_image_thumbnail_webp,
)


def test_is_image_mime_recognizes_supported_formats() -> None:
    for mime in (
        "image/jpeg",
        "image/png",
        "image/webp",
        "image/tiff",
        "image/bmp",
        "image/gif",
        "image/heic",
    ):
        assert is_image_mime(mime) is True
    assert is_image_mime("application/pdf") is False
    assert is_image_mime("text/plain") is False


def test_image_to_pdf_handles_exif_rotation_and_alpha_png_and_webp_bmp_gif(tmp_path: Path) -> None:
    # 1. Landscape JPEG (400x200) with EXIF Orientation=6 (90° CW -> upright 200x400 portrait)
    jpg_rot = tmp_path / "rotated.jpg"
    im = Image.new("RGB", (400, 200), color=(240, 240, 240))
    exif = im.getexif()
    exif[274] = 6  # Orientation: Rotate 90 CW
    im.save(jpg_rot, format="JPEG", exif=exif, dpi=(200, 200))

    size, pages = inspect_image(jpg_rot, "image/jpeg")
    assert size > 0 and pages == 1

    pdf_rot = tmp_path / "rotated.pdf"
    assert image_to_pdf(jpg_rot, pdf_rot, mime_type="image/jpeg") == 1
    with pikepdf.open(pdf_rot) as pdf:
        assert len(pdf.pages) == 1
        llx, lly, urx, ury = (float(v) for v in pdf.pages[0].mediabox)
        # Upright portrait: height > width
        assert (ury - lly) > (urx - llx)

    # 2. RGBA PNG with transparency
    png_rgba = tmp_path / "alpha.png"
    Image.new("RGBA", (300, 200), color=(10, 20, 30, 128)).save(png_rgba, format="PNG")
    pdf_png = tmp_path / "alpha.pdf"
    assert image_to_pdf(png_rgba, pdf_png, mime_type="image/png") == 1
    with pikepdf.open(pdf_png) as pdf:
        assert len(pdf.pages) == 1

    # 3. WebP, BMP, GIF
    for ext, fmt, mime in (
        ("webp", "WEBP", "image/webp"),
        ("bmp", "BMP", "image/bmp"),
        ("gif", "GIF", "image/gif"),
    ):
        src = tmp_path / f"sample.{ext}"
        Image.new("RGB", (240, 180), color=(200, 210, 220)).save(src, format=fmt)
        out = tmp_path / f"sample_{ext}.pdf"
        assert image_to_pdf(src, out, mime_type=mime) == 1
        with pikepdf.open(out) as pdf:
            assert len(pdf.pages) == 1


def test_image_to_pdf_handles_multipage_tiff(tmp_path: Path) -> None:
    tiff_path = tmp_path / "multi.tif"
    f1 = Image.new("RGB", (300, 400), color=(255, 255, 255))
    f2 = Image.new("RGB", (300, 400), color=(230, 230, 230))
    f1.save(tiff_path, format="TIFF", save_all=True, append_images=[f2], dpi=(150, 150))

    _, page_count = inspect_image(tiff_path, "image/tiff")
    assert page_count == 2

    out_pdf = tmp_path / "multi.pdf"
    assert image_to_pdf(tiff_path, out_pdf, mime_type="image/tiff") == 2
    with pikepdf.open(out_pdf) as pdf:
        assert len(pdf.pages) == 2


def test_inspect_image_rejects_empty_and_corrupted_files(tmp_path: Path) -> None:
    empty = tmp_path / "empty.jpg"
    empty.write_bytes(b"")
    with pytest.raises(MineruInvalidDocumentError) as exc1:
        inspect_image(empty, "image/jpeg")
    assert exc1.value.code == "IMAGE_EMPTY"

    corrupt = tmp_path / "bad.png"
    corrupt.write_bytes(b"not-a-valid-png")
    with pytest.raises(MineruInvalidDocumentError) as exc2:
        inspect_image(corrupt, "image/png")
    assert exc2.value.code == "IMAGE_CORRUPTED"


def test_make_image_thumbnail_webp_generates_valid_webp(tmp_path: Path) -> None:
    src = tmp_path / "photo.png"
    Image.new("RGBA", (800, 600), color=(50, 100, 150, 200)).save(src, format="PNG")
    thumb = make_image_thumbnail_webp(src, tmp_path / "thumb.webp")
    assert thumb.is_file()
    with Image.open(thumb) as im:
        assert im.format == "WEBP"
        assert max(im.size) <= 500
