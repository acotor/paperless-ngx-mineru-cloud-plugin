"""Environment-driven configuration for paperless-ngx-mineru-cloud-plugin."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .errors import TOKEN_MANAGEMENT_URL, MineruConfigError
from .state import read_token_file

logger = logging.getLogger("paperless.parsing.mineru_cloud")

DEFAULT_PRECISION_BASE_URL = "https://mineru.net/api/v4"
DEFAULT_FLASH_BASE_URL = "https://mineru.net/api/v1/agent"

PRECISION_MAX_BYTES = 200 * 1024 * 1024
PRECISION_MAX_PAGES = 200

FLASH_MAX_BYTES = 10 * 1024 * 1024
FLASH_MAX_PAGES = 20

Mode = Literal["auto", "precision", "flash"]
EffectiveMode = Literal["precision", "flash"]
Profile = Literal["simple", "free-max", "precision-bulk"]
ApiModelVersion = Literal["vlm", "pipeline"]
ModelVersion = Literal["vlm", "pipeline", "hybrid"]
OcrMode = Literal["auto", "true", "false"]
ContentFormat = Literal["markdown", "text"]
FallbackPolicy = Literal["tesseract", "fail"]
AuthErrorPolicy = Literal["fail", "flash", "tesseract"]
EmptyOutputPolicy = Literal["warn", "tesseract", "fail"]
PageFilterMode = Literal["off", "auto"]

_VALID_MODES: set[str] = {"auto", "precision", "flash"}
_VALID_PROFILES: set[str] = {"simple", "free-max", "precision-bulk"}
_VALID_MODELS: set[str] = {"vlm", "pipeline", "hybrid"}
_VALID_OCR_MODES: set[str] = {"auto", "true", "false"}
_VALID_CONTENT_FORMATS: set[str] = {"markdown", "text"}
_VALID_POLICIES: set[str] = {"tesseract", "fail"}
_VALID_AUTH_POLICIES: set[str] = {"fail", "flash", "tesseract"}
_VALID_EMPTY_POLICIES: set[str] = {"warn", "tesseract", "fail"}
_VALID_PAGE_FILTERS: set[str] = {"off", "auto"}

# Maps Paperless/Tesseract OCR language codes to MinerU language hints.
TESSERACT_TO_MINERU_LANG: dict[str, str] = {
    "chi_sim": "ch",
    "chi_tra": "chinese_cht",
    "zho": "ch",
    "zh": "ch",
    "eng": "en",
    "en": "en",
    "jpn": "japan",
    "ja": "japan",
    "kor": "korean",
    "ko": "korean",
    "deu": "german",
    "ger": "german",
    "fra": "french",
    "fre": "french",
    "spa": "spanish",
    "ita": "italian",
    "por": "portuguese",
    "rus": "russian",
    "ara": "arabic",
    "hin": "devanagari",
    "tha": "th",
    "vie": "vi",
}


def map_paperless_language(ocr_language: str | None) -> str:
    """Convert Paperless ``PAPERLESS_OCR_LANGUAGE`` (e.g. ``chi_sim+eng``) to a MinerU code."""
    if not ocr_language:
        return "ch"
    tokens = [part.strip().lower() for part in ocr_language.split("+") if part.strip()]
    if not tokens:
        return "ch"
    # Prefer Chinese when mixed with English since MinerU's "ch" handles bilingual zh+en well.
    for token in tokens:
        if token in ("chi_sim", "zho", "zh"):
            return "ch"
        if token == "chi_tra":
            return "chinese_cht"
    for token in tokens:
        mapped = TESSERACT_TO_MINERU_LANG.get(token)
        if mapped:
            return mapped
    return "ch"


def _parse_bool(raw: str | None, default: bool, name: str) -> bool:
    if raw is None or raw.strip() == "":
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    logger.warning("Invalid boolean for %s=%r; using default %s", name, raw, default)
    return default


def _parse_choice(
    raw: str | None,
    valid: set[str],
    default: str,
    name: str,
) -> str:
    if raw is None or raw.strip() == "":
        return default
    val = raw.strip().lower()
    if val in valid:
        return val
    logger.warning(
        "Invalid value for %s=%r (expected one of %s); using default %r",
        name,
        raw,
        sorted(valid),
        default,
    )
    return default


def _parse_int(
    raw: str | None,
    default: int,
    name: str,
    *,
    minimum: int | None = None,
) -> int:
    if raw is None or raw.strip() == "":
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        logger.warning("Invalid integer for %s=%r; using default %d", name, raw, default)
        return default
    if minimum is not None and val < minimum:
        logger.warning("%s=%d is below minimum %d; clamping to %d", name, val, minimum, minimum)
        return minimum
    return val


def _parse_optional_int(
    raw: str | None,
    name: str,
    *,
    minimum: int | None = None,
) -> int | None:
    if raw is None or raw.strip() == "":
        return None
    try:
        val = int(raw.strip())
    except ValueError:
        logger.warning("Invalid integer for %s=%r; ignoring override", name, raw)
        return None
    if minimum is not None and val < minimum:
        logger.warning("%s=%d is below minimum %d; clamping to %d", name, val, minimum, minimum)
        return minimum
    return val


def _parse_float(
    raw: str | None,
    default: float,
    name: str,
    *,
    minimum: float | None = None,
) -> float:
    if raw is None or raw.strip() == "":
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        logger.warning("Invalid float for %s=%r; using default %s", name, raw, default)
        return default
    if minimum is not None and val < minimum:
        logger.warning("%s=%s is below minimum %s; clamping to %s", name, val, minimum, minimum)
        return minimum
    return val


@dataclass(frozen=True)
class MineruCloudConfig:
    """Resolved runtime configuration for MinerU Cloud PDF parser."""

    enabled: bool = True
    images_enabled: bool = True
    token: str = ""
    token_file: str = ""
    token_warn_days: int = 14
    mode: Mode = "auto"
    profile: Profile = "simple"
    quota_fallback_to_flash: bool = True
    model: ModelVersion = "hybrid"
    ocr: OcrMode = "auto"
    language: str = "ch"
    enable_formula: bool = True
    enable_table: bool = True
    content_format: ContentFormat = "markdown"
    skip_born_digital: bool = True
    strip_owner_password: bool = False
    page_filter: PageFilterMode = "off"
    text_layer: bool = True
    pdfa: bool = True
    chunk_enabled: bool = False
    max_chunks: int | None = None
    max_total_pages: int | None = None
    chunk_partial_fallback: FallbackPolicy = "fail"
    flash_chunk_delay: float = 2.0
    state_enabled: bool = True
    max_concurrency: int | None = None
    score: int = 20
    timeout: float = 600.0
    poll_interval: float = 2.0
    max_poll_interval: float = 15.0
    max_retries: int = 3
    on_limit: FallbackPolicy = "tesseract"
    on_error: FallbackPolicy = "fail"
    on_auth_error: AuthErrorPolicy | None = None
    on_empty: EmptyOutputPolicy = "warn"
    precision_base_url: str = DEFAULT_PRECISION_BASE_URL
    flash_base_url: str = DEFAULT_FLASH_BASE_URL

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> MineruCloudConfig:
        """Load configuration from environment variables (defaults to ``os.environ``)."""
        src = os.environ if env is None else env

        def get(key: str) -> str | None:
            return src.get(key)

        token_file = (get("PAPERLESS_MINERU_CLOUD_TOKEN_FILE") or "").strip()
        env_token = (get("PAPERLESS_MINERU_CLOUD_TOKEN") or get("MINERU_TOKEN") or "").strip()

        profile: Profile = _parse_choice(  # type: ignore[assignment]
            get("PAPERLESS_MINERU_CLOUD_PROFILE"),
            _VALID_PROFILES,
            "simple",
            "PAPERLESS_MINERU_CLOUD_PROFILE",
        )

        # Profile-driven defaults (always overridable by explicit env vars).
        default_chunk_enabled = profile in ("free-max", "precision-bulk")
        default_page_filter: PageFilterMode = (
            "auto" if profile in ("free-max", "precision-bulk") else "off"
        )

        explicit_lang = (get("PAPERLESS_MINERU_CLOUD_LANGUAGE") or "").strip()
        language = explicit_lang or map_paperless_language(get("PAPERLESS_OCR_LANGUAGE"))

        precision_url = (
            get("PAPERLESS_MINERU_CLOUD_API_BASE_URL") or DEFAULT_PRECISION_BASE_URL
        ).strip().rstrip("/")
        flash_url = (
            get("PAPERLESS_MINERU_CLOUD_FLASH_BASE_URL") or DEFAULT_FLASH_BASE_URL
        ).strip().rstrip("/")

        poll_interval = _parse_float(
            get("PAPERLESS_MINERU_CLOUD_POLL_INTERVAL"),
            2.0,
            "PAPERLESS_MINERU_CLOUD_POLL_INTERVAL",
            minimum=0.2,
        )
        max_poll_interval = max(poll_interval, 15.0)

        return cls(
            enabled=_parse_bool(
                get("PAPERLESS_MINERU_CLOUD_ENABLED"),
                True,
                "PAPERLESS_MINERU_CLOUD_ENABLED",
            ),
            images_enabled=_parse_bool(
                get("PAPERLESS_MINERU_CLOUD_IMAGES_ENABLED"),
                True,
                "PAPERLESS_MINERU_CLOUD_IMAGES_ENABLED",
            ),
            token=env_token,
            token_file=token_file,
            token_warn_days=_parse_int(
                get("PAPERLESS_MINERU_CLOUD_TOKEN_WARN_DAYS"),
                14,
                "PAPERLESS_MINERU_CLOUD_TOKEN_WARN_DAYS",
                minimum=0,
            ),
            mode=_parse_choice(  # type: ignore[arg-type]
                get("PAPERLESS_MINERU_CLOUD_MODE"),
                _VALID_MODES,
                "auto",
                "PAPERLESS_MINERU_CLOUD_MODE",
            ),
            profile=profile,
            quota_fallback_to_flash=_parse_bool(
                get("PAPERLESS_MINERU_CLOUD_QUOTA_FALLBACK_TO_FLASH"),
                True,
                "PAPERLESS_MINERU_CLOUD_QUOTA_FALLBACK_TO_FLASH",
            ),
            model=_parse_choice(  # type: ignore[arg-type]
                get("PAPERLESS_MINERU_CLOUD_MODEL"),
                _VALID_MODELS,
                "hybrid",
                "PAPERLESS_MINERU_CLOUD_MODEL",
            ),
            ocr=_parse_choice(  # type: ignore[arg-type]
                get("PAPERLESS_MINERU_CLOUD_OCR"),
                _VALID_OCR_MODES,
                "auto",
                "PAPERLESS_MINERU_CLOUD_OCR",
            ),
            language=language,
            enable_formula=_parse_bool(
                get("PAPERLESS_MINERU_CLOUD_ENABLE_FORMULA"),
                True,
                "PAPERLESS_MINERU_CLOUD_ENABLE_FORMULA",
            ),
            enable_table=_parse_bool(
                get("PAPERLESS_MINERU_CLOUD_ENABLE_TABLE"),
                True,
                "PAPERLESS_MINERU_CLOUD_ENABLE_TABLE",
            ),
            content_format=_parse_choice(  # type: ignore[arg-type]
                get("PAPERLESS_MINERU_CLOUD_CONTENT_FORMAT"),
                _VALID_CONTENT_FORMATS,
                "markdown",
                "PAPERLESS_MINERU_CLOUD_CONTENT_FORMAT",
            ),
            skip_born_digital=_parse_bool(
                get("PAPERLESS_MINERU_CLOUD_SKIP_BORN_DIGITAL"),
                True,
                "PAPERLESS_MINERU_CLOUD_SKIP_BORN_DIGITAL",
            ),
            strip_owner_password=_parse_bool(
                get("PAPERLESS_MINERU_CLOUD_STRIP_OWNER_PASSWORD"),
                False,
                "PAPERLESS_MINERU_CLOUD_STRIP_OWNER_PASSWORD",
            ),
            page_filter=_parse_choice(  # type: ignore[arg-type]
                get("PAPERLESS_MINERU_CLOUD_PAGE_FILTER"),
                _VALID_PAGE_FILTERS,
                default_page_filter,
                "PAPERLESS_MINERU_CLOUD_PAGE_FILTER",
            ),
            text_layer=_parse_bool(
                get("PAPERLESS_MINERU_CLOUD_TEXT_LAYER"),
                True,
                "PAPERLESS_MINERU_CLOUD_TEXT_LAYER",
            ),
            pdfa=_parse_bool(
                get("PAPERLESS_MINERU_CLOUD_PDFA"),
                True,
                "PAPERLESS_MINERU_CLOUD_PDFA",
            ),
            chunk_enabled=_parse_bool(
                get("PAPERLESS_MINERU_CLOUD_CHUNK_ENABLED"),
                default_chunk_enabled,
                "PAPERLESS_MINERU_CLOUD_CHUNK_ENABLED",
            ),
            max_chunks=_parse_optional_int(
                get("PAPERLESS_MINERU_CLOUD_MAX_CHUNKS"),
                "PAPERLESS_MINERU_CLOUD_MAX_CHUNKS",
                minimum=1,
            ),
            max_total_pages=_parse_optional_int(
                get("PAPERLESS_MINERU_CLOUD_MAX_TOTAL_PAGES"),
                "PAPERLESS_MINERU_CLOUD_MAX_TOTAL_PAGES",
                minimum=1,
            ),
            chunk_partial_fallback=_parse_choice(  # type: ignore[arg-type]
                get("PAPERLESS_MINERU_CLOUD_CHUNK_PARTIAL_FALLBACK"),
                _VALID_POLICIES,
                "fail",
                "PAPERLESS_MINERU_CLOUD_CHUNK_PARTIAL_FALLBACK",
            ),
            flash_chunk_delay=_parse_float(
                get("PAPERLESS_MINERU_CLOUD_FLASH_CHUNK_DELAY"),
                2.0,
                "PAPERLESS_MINERU_CLOUD_FLASH_CHUNK_DELAY",
                minimum=0.0,
            ),
            state_enabled=_parse_bool(
                get("PAPERLESS_MINERU_CLOUD_STATE_ENABLED"),
                True,
                "PAPERLESS_MINERU_CLOUD_STATE_ENABLED",
            ),
            max_concurrency=_parse_optional_int(
                get("PAPERLESS_MINERU_CLOUD_MAX_CONCURRENCY"),
                "PAPERLESS_MINERU_CLOUD_MAX_CONCURRENCY",
                minimum=0,
            ),
            score=_parse_int(
                get("PAPERLESS_MINERU_CLOUD_SCORE"),
                20,
                "PAPERLESS_MINERU_CLOUD_SCORE",
                minimum=1,
            ),
            timeout=_parse_float(
                get("PAPERLESS_MINERU_CLOUD_TIMEOUT"),
                600.0,
                "PAPERLESS_MINERU_CLOUD_TIMEOUT",
                minimum=5.0,
            ),
            poll_interval=poll_interval,
            max_poll_interval=max_poll_interval,
            max_retries=_parse_int(
                get("PAPERLESS_MINERU_CLOUD_MAX_RETRIES"),
                3,
                "PAPERLESS_MINERU_CLOUD_MAX_RETRIES",
                minimum=0,
            ),
            on_limit=_parse_choice(  # type: ignore[arg-type]
                get("PAPERLESS_MINERU_CLOUD_ON_LIMIT"),
                _VALID_POLICIES,
                "tesseract",
                "PAPERLESS_MINERU_CLOUD_ON_LIMIT",
            ),
            on_error=_parse_choice(  # type: ignore[arg-type]
                get("PAPERLESS_MINERU_CLOUD_ON_ERROR"),
                _VALID_POLICIES,
                "fail",
                "PAPERLESS_MINERU_CLOUD_ON_ERROR",
            ),
            on_auth_error=(
                _parse_choice(  # type: ignore[arg-type]
                    get("PAPERLESS_MINERU_CLOUD_ON_AUTH_ERROR"),
                    _VALID_AUTH_POLICIES,
                    "fail",
                    "PAPERLESS_MINERU_CLOUD_ON_AUTH_ERROR",
                )
                if (get("PAPERLESS_MINERU_CLOUD_ON_AUTH_ERROR") or "").strip()
                else None
            ),
            on_empty=_parse_choice(  # type: ignore[arg-type]
                get("PAPERLESS_MINERU_CLOUD_ON_EMPTY"),
                _VALID_EMPTY_POLICIES,
                "warn",
                "PAPERLESS_MINERU_CLOUD_ON_EMPTY",
            ),
            precision_base_url=precision_url,
            flash_base_url=flash_url,
        )

    def resolve_token(self) -> str:
        """Resolve the active API token (hot-reloading ``token_file`` when configured)."""
        if self.token_file:
            file_token = read_token_file(Path(self.token_file))
            if file_token:
                return file_token
        return self.token

    def resolve_mode(self) -> EffectiveMode:
        """Resolve configured mode to ``'precision'`` or ``'flash'``."""
        active_token = self.resolve_token()
        if self.mode == "flash":
            return "flash"
        if self.mode == "precision":
            if not active_token:
                raise MineruConfigError(
                    "PAPERLESS_MINERU_CLOUD_MODE is set to 'precision' but no API token is set.",
                    code="MISSING_TOKEN",
                    stage="config",
                    hint=(
                        f"Obtain a free token at {TOKEN_MANAGEMENT_URL} and set "
                        "PAPERLESS_MINERU_CLOUD_TOKEN_FILE / PAPERLESS_MINERU_CLOUD_TOKEN "
                        "(or MINERU_TOKEN), or switch PAPERLESS_MINERU_CLOUD_MODE=auto / flash."
                    ),
                )
            return "precision"
        # auto mode
        return "precision" if active_token else "flash"

    @property
    def supports_archive_text_layer(self) -> bool:
        """Whether the active configuration can produce a text-layered archive PDF."""
        if not self.text_layer:
            return False
        if self.mode == "flash":
            return False
        return bool(self.resolve_token())

    def effective_on_auth_error(self) -> AuthErrorPolicy:
        """Resolve auth error policy (inherits ``on_error`` unless explicitly set)."""
        if self.on_auth_error is not None:
            return self.on_auth_error
        return self.on_error

    def effective_max_chunks(self, effective_mode: EffectiveMode) -> int:
        if self.max_chunks is not None:
            return self.max_chunks
        return 5 if effective_mode == "precision" else 4

    def effective_max_total_pages(self, effective_mode: EffectiveMode) -> int:
        if self.max_total_pages is not None:
            return self.max_total_pages
        if not self.chunk_enabled:
            return PRECISION_MAX_PAGES if effective_mode == "precision" else FLASH_MAX_PAGES
        return 600 if effective_mode == "precision" else 60

    def effective_max_concurrency(self, effective_mode: EffectiveMode) -> int:
        if self.max_concurrency is not None:
            return self.max_concurrency
        return 2 if effective_mode == "precision" else 1

    @staticmethod
    def limits_for_mode(effective_mode: EffectiveMode) -> tuple[int, int]:
        """Return single-request ``(max_bytes, max_pages)`` for the given effective mode."""
        if effective_mode == "precision":
            return PRECISION_MAX_BYTES, PRECISION_MAX_PAGES
        return FLASH_MAX_BYTES, FLASH_MAX_PAGES

    @staticmethod
    def fits_flash_limits(file_size_bytes: int | None, page_count: int | None) -> bool:
        """Return True if known file dimensions fit within Flash single-request limits."""
        if file_size_bytes is not None and file_size_bytes > FLASH_MAX_BYTES:
            return False
        return not (page_count is not None and page_count > FLASH_MAX_PAGES)
