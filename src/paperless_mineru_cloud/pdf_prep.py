"""Pre-upload PDF sanitization, per-page text analysis, and greedy PDF chunking."""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import pikepdf

from .config import EffectiveMode
from .errors import TOKEN_MANAGEMENT_URL, MineruFileLimitError, MineruInvalidDocumentError

logger = logging.getLogger("paperless.parsing.mineru_cloud")

# Safe per-chunk targets leaving headroom under official API hard limits.
PRECISION_CHUNK_MAX_PAGES = 180
PRECISION_CHUNK_MAX_BYTES = 180 * 1024 * 1024

FLASH_CHUNK_MAX_PAGES = 18
FLASH_CHUNK_MAX_BYTES = int(8.5 * 1024 * 1024)


@dataclass(frozen=True)
class PageTextInfo:
    """Local embedded-text classification for a single PDF page."""

    page_idx: int
    text: str
    is_born_digital: bool
    is_garbled: bool = False


@dataclass(frozen=True)
class PdfChunk:
    """A temporary PDF chunk mapped back to original 0-based page indices."""

    chunk_path: Path
    orig_page_indices: list[int]
    size_bytes: int


_SAFE_ASCII_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}\.pdf$")
_CID_MARKER = re.compile(r"\(cid:\d+\)")
_COMMON_READABLE_PUNCT = frozenset(
    "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"
    "，。、；：？！“”‘’（）【】《》「」『』〈〉—…·～￥€£§℃℉°±×÷≤≥≠≈•●○◆■□▲△✓✔✕✖"
)


def is_text_garbled(text: str) -> bool:
    """Detect broken-encoding / missing-ToUnicode pseudo-born-digital PDF text.

    Uses conservative, zero-dependency heuristics targeting ``(cid:xxx)`` font
    mapping failures, Unicode replacement/PUA/control characters, and severe
    non-language symbol corruption so garbled pages route to OCR/VLM instead of
    being kept as broken native text.
    """
    if not text:
        return False
    compact = "".join(text.split())
    total = len(compact)
    if total == 0:
        return False

    # 1. Missing ToUnicode CMap -> pdfminer emits "(cid:123)" placeholders
    cid_matches = _CID_MARKER.findall(text)
    if len(cid_matches) >= 3:
        cid_chars = sum(len(m) for m in cid_matches)
        if cid_chars / total >= 0.05:
            return True

    # 2. Replacement char U+FFFD, Private Use Area (PUA), or raw control chars
    bad_chars = 0
    for ch in compact:
        cp = ord(ch)
        if (
            cp == 0xFFFD
            or 0xE000 <= cp <= 0xF8FF
            or 0xF0000 <= cp <= 0xFFFFD
            or 0x100000 <= cp <= 0x10FFFD
            or cp < 0x20
            or 0x7F <= cp <= 0x9F
        ):
            bad_chars += 1
    if bad_chars >= 3 and (bad_chars / total) >= 0.05:
        return True

    # 3. Severe gibberish: very low ratio of readable letters/digits/common punctuation
    if total >= 20:
        valid = sum(1 for ch in compact if ch.isalnum() or ch in _COMMON_READABLE_PUNCT)
        if (valid / total) < 0.45:
            return True

    return False


def safe_upload_filename(source: Path, *, chunk_index: int | None = None) -> str:
    """Return a clean ASCII filename for cloud submission.

    Preserves short, safe ASCII ``.pdf`` names for readability, and normalizes
    filenames with non-ASCII characters, spaces, special symbols, or excessive
    length into ``doc_<hash8>.pdf`` to avoid OSS signature or API param errors.
    """
    if chunk_index is None and _SAFE_ASCII_NAME.match(source.name):
        return source.name
    digest = hashlib.sha256(source.name.encode("utf-8", errors="replace")).hexdigest()[:8]
    if chunk_index is not None:
        return f"doc_{digest}_part{chunk_index + 1:03d}.pdf"
    return f"doc_{digest}.pdf"


def prepare_upload_copy(
    source: Path,
    target: Path,
    *,
    strip_owner_password: bool = False,
) -> Path:
    """Return an upload-safe PDF path without modifying ``source``.

    When ``strip_owner_password`` is enabled and ``source`` is owner-password
    protected (opens with an empty user password but carries PDF encryption or
    permission restriction flags), re-saves an unencrypted temporary copy to
    ``target`` so cloud extraction does not fail with encryption errors.
    """
    if not strip_owner_password:
        return source
    try:
        with pikepdf.open(source) as pdf:
            if not pdf.is_encrypted:
                return source
            logger.info(
                "PDF '%s' carries permission/encryption flags; writing unencrypted upload copy "
                "(PAPERLESS_MINERU_CLOUD_STRIP_OWNER_PASSWORD=true).",
                source.name,
            )
            pdf.save(target, encryption=False)
            return target
    except Exception:
        return source


def normalize_native_text(text: str) -> str:
    """Apply Paperless-ngx core whitespace normalization (collapse tabs/spaces, trim lines)."""
    if not text:
        return ""
    collapsed = re.sub(r"[^\S\r\n]+", " ", text)
    no_leading = re.sub(r"([\n\r]+)[^\S\n\r]+", r"\1", collapsed)
    no_trailing = re.sub(r"[^\S\n\r]+$", "", no_leading, flags=re.MULTILINE)
    return no_trailing.strip()


def analyze_pages(pdf_path: Path, *, min_chars: int = 20) -> list[PageTextInfo]:
    """Inspect embedded text on every page to separate born-digital vs scanned pages."""
    with pikepdf.open(pdf_path) as pdf:
        total_pages = len(pdf.pages)

    if total_pages == 0:
        return []

    try:
        from pdfminer.high_level import extract_pages
        from pdfminer.layout import LTTextContainer
    except ImportError:
        return [
            PageTextInfo(page_idx=i, text="", is_born_digital=False)
            for i in range(total_pages)
        ]

    results: list[PageTextInfo] = []
    try:
        for idx, page_layout in enumerate(extract_pages(str(pdf_path))):
            parts: list[str] = []
            for element in page_layout:
                if isinstance(element, LTTextContainer):
                    parts.append(element.get_text())
            raw_page = "\n".join(p.strip() for p in parts if p.strip())
            page_text = normalize_native_text(raw_page)
            char_count = len("".join(page_text.split()))
            garbled = char_count >= min_chars and is_text_garbled(page_text)
            results.append(
                PageTextInfo(
                    page_idx=idx,
                    text=page_text,
                    is_born_digital=(char_count >= min_chars and not garbled),
                    is_garbled=garbled,
                ),
            )
    except Exception as exc:
        logger.debug("Per-page text analysis failed for %s: %s", pdf_path.name, exc)
        return [
            PageTextInfo(page_idx=i, text="", is_born_digital=False)
            for i in range(total_pages)
        ]

    # Pad if pdfminer stopped early on any trailing blank page
    while len(results) < total_pages:
        results.append(PageTextInfo(page_idx=len(results), text="", is_born_digital=False))

    garbled_count = sum(1 for info in results if info.is_garbled)
    if garbled_count > 0:
        logger.info(
            "Detected %d garbled/pseudo-born-digital page(s) in '%s'; treating as scan for OCR.",
            garbled_count,
            pdf_path.name,
        )
    return results


def chunk_limits_for_mode(effective_mode: EffectiveMode) -> tuple[int, int]:
    """Return safe per-chunk ``(max_bytes, max_pages)`` for the given mode."""
    if effective_mode == "precision":
        return PRECISION_CHUNK_MAX_BYTES, PRECISION_CHUNK_MAX_PAGES
    return FLASH_CHUNK_MAX_BYTES, FLASH_CHUNK_MAX_PAGES


def _save_page_subset(src_pdf: pikepdf.Pdf, page_indices: list[int], dest: Path) -> int:
    sub = pikepdf.new()
    try:
        for idx in page_indices:
            sub.pages.append(src_pdf.pages[idx])
        sub.save(dest, encryption=False)
    finally:
        sub.close()
    return dest.stat().st_size


def build_pdf_chunks(
    source: Path,
    page_indices: list[int],
    out_dir: Path,
    *,
    effective_mode: EffectiveMode,
    max_pages: int,
    max_bytes: int,
    max_chunks: int,
    strip_owner_password: bool = False,
) -> list[PdfChunk]:
    """Split ``page_indices`` of ``source`` into temporary PDF chunks within both limits.

    Uses greedy page packing with actual saved-size verification and binary-search
    shrinking whenever a candidate slice exceeds ``max_bytes``.
    """
    if not page_indices:
        return []

    out_dir.mkdir(parents=True, exist_ok=True)
    chunks: list[PdfChunk] = []
    pos = 0
    total = len(page_indices)
    max_mb = max_bytes / (1024 * 1024)

    hint = (
        f"Configure a free token from {TOKEN_MANAGEMENT_URL} to unlock Precision mode "
        "(up to 200 MB / 200 pages per chunk), or set PAPERLESS_MINERU_CLOUD_ON_LIMIT=tesseract."
        if effective_mode == "flash"
        else "Split/compress the PDF, raise PAPERLESS_MINERU_CLOUD_MAX_CHUNKS, "
        "or set PAPERLESS_MINERU_CLOUD_ON_LIMIT=tesseract."
    )

    with pikepdf.open(source) as src_pdf:
        if src_pdf.is_encrypted and not strip_owner_password:
            raise MineruInvalidDocumentError(
                f"PDF '{source.name}' carries owner-password permission/encryption flags "
                "and cannot be split into chunks while "
                "PAPERLESS_MINERU_CLOUD_STRIP_OWNER_PASSWORD=false.",
                code="PDF_RESTRICTED",
                stage="chunking",
                hint=(
                    "For documents you have lawful rights to process, set "
                    "PAPERLESS_MINERU_CLOUD_STRIP_OWNER_PASSWORD=true to allow "
                    "unencrypted temporary upload copies, or disable chunking/page filtering."
                ),
            )
        while pos < total:
            if len(chunks) >= max_chunks:
                raise MineruFileLimitError(
                    f"PDF '{source.name}' requires more than {max_chunks} chunk(s) "
                    f"for MinerU {effective_mode} mode ({total} page(s) to process).",
                    code="-30003" if effective_mode == "flash" else "-60006",
                    hint=hint,
                    stage="chunking",
                    mode=effective_mode,
                    page_count=total,
                    limit_pages=max_pages * max_chunks,
                )

            chunk_path = out_dir / f"chunk_{len(chunks) + 1:03d}.pdf"
            cand_end = min(pos + max_pages, total)
            subset = page_indices[pos:cand_end]
            size = _save_page_subset(src_pdf, subset, chunk_path)

            if size > max_bytes:
                if len(subset) == 1:
                    chunk_path.unlink(missing_ok=True)
                    raise MineruFileLimitError(
                        f"Page {subset[0] + 1} of '{source.name}' alone is "
                        f"{size / (1024 * 1024):.1f} MB, exceeding MinerU {effective_mode} "
                        f"chunk size limit of {max_mb:.1f} MB.",
                        code="-30001" if effective_mode == "flash" else "-60005",
                        hint=hint,
                        stage="chunking",
                        mode=effective_mode,
                        file_size_mb=size / (1024 * 1024),
                        page_count=1,
                        limit_mb=int(max_mb),
                    )

                # Binary search the largest prefix of subset that fits within max_bytes
                lo, hi = 1, len(subset) - 1
                best_count = 0
                while lo <= hi:
                    mid = (lo + hi) // 2
                    mid_size = _save_page_subset(src_pdf, subset[:mid], chunk_path)
                    if mid_size <= max_bytes:
                        best_count = mid
                        lo = mid + 1
                    else:
                        hi = mid - 1

                if best_count == 0:
                    chunk_path.unlink(missing_ok=True)
                    raise MineruFileLimitError(
                        f"Page {subset[0] + 1} of '{source.name}' alone exceeds "
                        f"MinerU {effective_mode} chunk size limit of {max_mb:.1f} MB.",
                        code="-30001" if effective_mode == "flash" else "-60005",
                        hint=hint,
                        stage="chunking",
                        mode=effective_mode,
                        page_count=1,
                        limit_mb=int(max_mb),
                    )

                subset = subset[:best_count]
                size = _save_page_subset(src_pdf, subset, chunk_path)

            chunks.append(
                PdfChunk(
                    chunk_path=chunk_path,
                    orig_page_indices=list(subset),
                    size_bytes=size,
                ),
            )
            pos += len(subset)

    return chunks
