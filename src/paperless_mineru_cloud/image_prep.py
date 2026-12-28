"""Image validation and local normalization to PDF for MinerU Cloud OCR + PDF/A archiving."""

from __future__ import annotations

import io
import logging
from pathlib import Path

from .errors import MineruInvalidDocumentError

logger = logging.getLogger("paperless.parsing.mineru_cloud")

IMAGE_MIME_TYPES: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/tiff": ".tif",
    "image/bmp": ".bmp",
    "image/gif": ".gif",
    "image/heic": ".heic",
}

_HEIF_REGISTERED: bool | None = None
_MIN_DPI = 72
_MAX_DPI = 600
_LARGE_PHOTO_PIXELS = 8_000_000  # >8 MP RGB photos encoded as high-quality JPEG for PDF wrapping


def is_image_mime(mime_type: str) -> bool:
    """Return True if ``mime_type`` is a supported raster image format."""
    return mime_type in IMAGE_MIME_TYPES


def heic_supported() -> bool:
    """Return True when ``pillow_heif`` is importable and register its Pillow opener."""
    global _HEIF_REGISTERED
    if _HEIF_REGISTERED is not None:
        return _HEIF_REGISTERED
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
        _HEIF_REGISTERED = True
    except Exception:
        _HEIF_REGISTERED = False
    return _HEIF_REGISTERED


def _ensure_image_libs(mime_type: str, filename: str) -> None:
    try:
        import PIL.Image  # noqa: F401
    except ImportError as exc:
        raise MineruInvalidDocumentError(
            f"Cannot process image '{filename}': Pillow is not installed.",
            code="IMAGE_DEPENDENCY_MISSING",
            stage="preflight",
            hint="Install Pillow or set PAPERLESS_MINERU_CLOUD_IMAGES_ENABLED=false.",
        ) from exc

    if mime_type == "image/heic" and not heic_supported():
        raise MineruInvalidDocumentError(
            f"Cannot process HEIC image '{filename}': pillow-heif is not installed.",
            code="IMAGE_UNSUPPORTED",
            stage="preflight",
            hint="Install pillow-heif or set PAPERLESS_MINERU_CLOUD_IMAGES_ENABLED=false.",
        )


def inspect_image(image_path: Path, mime_type: str) -> tuple[int, int]:
    """Validate an image file and return ``(file_size_bytes, page_count)``."""
    _ensure_image_libs(mime_type, image_path.name)

    try:
        file_size = image_path.stat().st_size
    except OSError as exc:
        raise MineruInvalidDocumentError(
            f"Cannot read image file '{image_path.name}': {exc}",
            code="FILE_UNREADABLE",
            stage="preflight",
        ) from exc

    if file_size == 0:
        raise MineruInvalidDocumentError(
            f"Image '{image_path.name}' is empty (0 bytes).",
            code="IMAGE_EMPTY",
            stage="preflight",
            hint="Verify the uploaded image file is not truncated or empty.",
        )

    from PIL import Image

    try:
        with Image.open(image_path) as im:
            im.load()
            width, height = im.size
            if width <= 0 or height <= 0:
                raise ValueError("image has zero dimensions")
            page_count = int(getattr(im, "n_frames", 1)) if mime_type == "image/tiff" else 1
    except Exception as exc:
        raise MineruInvalidDocumentError(
            f"Image '{image_path.name}' appears corrupted or unreadable: {exc}",
            code="IMAGE_CORRUPTED",
            stage="preflight",
            hint="Verify the image opens cleanly in an image viewer.",
        ) from exc

    return file_size, max(1, page_count)


def _resolve_dpi(im: object, width: int) -> int:
    info = getattr(im, "info", {}) or {}
    raw_dpi = info.get("dpi")
    if isinstance(raw_dpi, (tuple, list)) and raw_dpi:
        try:
            dpi_val = round(float(raw_dpi[0]))
            if 30 <= dpi_val <= 2400:
                return dpi_val
        except (TypeError, ValueError):
            pass
    # Fallback consistent with Paperless-ngx: estimate DPI against A4 width (210 mm).
    estimated = round(width / (21.0 / 2.54))
    return max(_MIN_DPI, min(_MAX_DPI, estimated))


def _normalize_frame(im: object) -> tuple[object, int]:
    from PIL import Image, ImageOps

    assert isinstance(im, Image.Image)
    frame = ImageOps.exif_transpose(im)
    dpi = _resolve_dpi(im, frame.size[0])

    # Flatten alpha / transparency onto a white background for img2pdf & PDF/A-2b.
    has_alpha = frame.mode in ("RGBA", "LA", "PA") or (
        frame.mode == "P" and "transparency" in frame.info
    )
    if has_alpha:
        rgba = frame.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        return bg, dpi

    if frame.mode not in ("RGB", "L"):
        return frame.convert("RGB"), dpi

    return frame.copy(), dpi


def _frame_to_bytes(frame: object, *, prefer_jpeg: bool = False) -> bytes:
    from PIL import Image

    assert isinstance(frame, Image.Image)
    buf = io.BytesIO()
    if prefer_jpeg and frame.mode == "RGB":
        frame.save(buf, format="JPEG", quality=95, subsampling=0)
    else:
        frame.save(buf, format="PNG")
    return buf.getvalue()


def image_to_pdf(source: Path, target: Path, *, mime_type: str) -> int:
    """Convert a raster image (including multi-page TIFF) into a normalized PDF.

    Applies EXIF orientation, flattens transparency onto white, preserves DPI,
    and writes an upright PDF at ``target`` so cloud bounding boxes align 1:1
    with the PDF base used for invisible text-layer and PDF/A archiving.
    """
    _ensure_image_libs(mime_type, source.name)
    from PIL import Image

    frames: list[Image.Image] = []
    dpis: list[int] = []
    can_passthrough_jpeg = False

    try:
        with Image.open(source) as im:
            page_count = int(getattr(im, "n_frames", 1)) if mime_type == "image/tiff" else 1
            if mime_type == "image/jpeg" and page_count == 1:
                exif = im.getexif()
                # Only passthrough raw JPEG bytes when no EXIF metadata (orientation/GPS/device)
                # is present; otherwise re-encode cleanly without EXIF before cloud upload.
                if not exif and im.mode in ("RGB", "L"):
                    can_passthrough_jpeg = True
                    dpis.append(_resolve_dpi(im, im.size[0]))

            if not can_passthrough_jpeg:
                for idx in range(page_count):
                    if idx > 0:
                        im.seek(idx)
                    norm, dpi = _normalize_frame(im)
                    assert isinstance(norm, Image.Image)
                    frames.append(norm)
                    dpis.append(dpi)
    except MineruInvalidDocumentError:
        raise
    except Exception as exc:
        raise MineruInvalidDocumentError(
            f"Failed to decode image '{source.name}' for PDF conversion: {exc}",
            code="IMAGE_CORRUPTED",
            stage="preflight",
        ) from exc

    dpi_val = dpis[0] if dpis else 150
    try:
        import img2pdf

        layout_fun = img2pdf.get_fixed_dpi_layout_fun((dpi_val, dpi_val))
        if can_passthrough_jpeg:
            pdf_bytes = img2pdf.convert(
                str(source),
                layout_fun=layout_fun,
                rotation=img2pdf.Rotation.ifvalid,
            )
            target.write_bytes(pdf_bytes)
            return 1

        encoded_frames = [
            _frame_to_bytes(
                frame,
                prefer_jpeg=(
                    mime_type in ("image/jpeg", "image/heic", "image/webp")
                    or (frame.size[0] * frame.size[1] > _LARGE_PHOTO_PIXELS)
                ),
            )
            for frame in frames
        ]
        pdf_bytes = img2pdf.convert(
            encoded_frames,
            layout_fun=layout_fun,
            rotation=img2pdf.Rotation.ifvalid,
        )
        target.write_bytes(pdf_bytes)
        return len(frames)
    except Exception as exc:
        logger.debug("img2pdf failed for %s (%s); falling back to Pillow PDF writer.", source, exc)
        if not frames:
            with Image.open(source) as im:
                norm, dpi_val = _normalize_frame(im)
                assert isinstance(norm, Image.Image)
                frames = [norm]
        first, rest = frames[0], frames[1:]
        first.save(
            target,
            format="PDF",
            resolution=float(dpi_val),
            save_all=bool(rest),
            append_images=rest,
        )
        return len(frames)


def make_image_thumbnail_webp(source: Path, target: Path, *, max_side: int = 500) -> Path:
    """Create a WebP thumbnail directly from an image (fallback when no Archive PDF exists)."""
    try:
        from documents.parsers import encode_thumbnail_webp

        encode_thumbnail_webp(source, target)
        if target.is_file():
            return target
    except Exception:
        pass

    from PIL import Image, ImageOps

    heic_supported()
    with Image.open(source) as im:
        frame = ImageOps.exif_transpose(im)
        if frame.mode not in ("RGB", "RGBA"):
            frame = frame.convert("RGB")
        frame.thumbnail((max_side, max_side))
        frame.save(target, format="WEBP", quality=80)
    return target
