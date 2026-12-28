"""Unit tests for configuration parsing and mode resolution."""

from __future__ import annotations

from pathlib import Path

import pytest

from paperless_mineru_cloud.config import (
    FLASH_MAX_BYTES,
    FLASH_MAX_PAGES,
    PRECISION_MAX_BYTES,
    PRECISION_MAX_PAGES,
    MineruCloudConfig,
    map_paperless_language,
)
from paperless_mineru_cloud.errors import MineruConfigError


def test_defaults_with_empty_env() -> None:
    cfg = MineruCloudConfig.from_env({})
    assert cfg.enabled is True
    assert cfg.images_enabled is True
    assert cfg.token == ""
    assert cfg.mode == "auto"
    assert cfg.resolve_mode() == "flash"
    assert cfg.supports_archive_text_layer is False
    assert cfg.model == "hybrid"
    assert cfg.ocr == "auto"
    assert cfg.language == "ch"
    assert cfg.enable_formula is True
    assert cfg.enable_table is True
    assert cfg.content_format == "markdown"
    assert cfg.skip_born_digital is True
    assert cfg.strip_owner_password is False
    assert cfg.text_layer is True
    assert cfg.pdfa is True
    assert cfg.score == 20
    assert cfg.timeout == 600.0
    assert cfg.poll_interval == 2.0
    assert cfg.max_retries == 3
    assert cfg.on_limit == "tesseract"
    assert cfg.on_error == "fail"


def test_token_precedence_and_auto_precision() -> None:
    cfg_fallback = MineruCloudConfig.from_env({"MINERU_TOKEN": "tok-fallback"})
    assert cfg_fallback.token == "tok-fallback"
    assert cfg_fallback.resolve_mode() == "precision"
    assert cfg_fallback.supports_archive_text_layer is True

    cfg_primary = MineruCloudConfig.from_env(
        {
            "PAPERLESS_MINERU_CLOUD_TOKEN": "tok-primary",
            "MINERU_TOKEN": "tok-fallback",
        },
    )
    assert cfg_primary.token == "tok-primary"


def test_precision_mode_without_token_raises_config_error() -> None:
    cfg = MineruCloudConfig.from_env({"PAPERLESS_MINERU_CLOUD_MODE": "precision"})
    with pytest.raises(MineruConfigError) as exc_info:
        cfg.resolve_mode()
    assert exc_info.value.code == "MISSING_TOKEN"
    assert "mineru.net/apiManage/token" in str(exc_info.value)


def test_flash_mode_disables_archive_text_layer() -> None:
    cfg = MineruCloudConfig.from_env(
        {
            "PAPERLESS_MINERU_CLOUD_MODE": "flash",
            "PAPERLESS_MINERU_CLOUD_TOKEN": "tok-123",
            "PAPERLESS_MINERU_CLOUD_TEXT_LAYER": "true",
        },
    )
    assert cfg.resolve_mode() == "flash"
    assert cfg.supports_archive_text_layer is False


@pytest.mark.parametrize(
    ("paperless_lang", "expected"),
    [
        (None, "ch"),
        ("", "ch"),
        ("eng", "en"),
        ("chi_sim+eng", "ch"),
        ("eng+chi_sim", "ch"),
        ("chi_tra+eng", "chinese_cht"),
        ("deu", "german"),
        ("jpn+eng", "japan"),
        ("fra", "french"),
        ("unknown_lang", "ch"),
    ],
)
def test_language_mapping(paperless_lang: str | None, expected: str) -> None:
    assert map_paperless_language(paperless_lang) == expected


def test_explicit_language_overrides_paperless_language() -> None:
    cfg = MineruCloudConfig.from_env(
        {
            "PAPERLESS_OCR_LANGUAGE": "deu",
            "PAPERLESS_MINERU_CLOUD_LANGUAGE": "en",
        },
    )
    assert cfg.language == "en"


def test_invalid_env_values_fall_back_safely() -> None:
    cfg = MineruCloudConfig.from_env(
        {
            "PAPERLESS_MINERU_CLOUD_ENABLED": "maybe",
            "PAPERLESS_MINERU_CLOUD_MODE": "turbo",
            "PAPERLESS_MINERU_CLOUD_MODEL": "unknown",
            "PAPERLESS_MINERU_CLOUD_SCORE": "not-a-number",
            "PAPERLESS_MINERU_CLOUD_TIMEOUT": "1",
            "PAPERLESS_MINERU_CLOUD_MAX_RETRIES": "-5",
        },
    )
    assert cfg.enabled is True
    assert cfg.mode == "auto"
    assert cfg.model == "hybrid"
    assert cfg.score == 20
    assert cfg.timeout == 5.0
    assert cfg.max_retries == 0


def test_limits_and_flash_fit_check() -> None:
    assert MineruCloudConfig.limits_for_mode("precision") == (
        PRECISION_MAX_BYTES,
        PRECISION_MAX_PAGES,
    )
    assert MineruCloudConfig.limits_for_mode("flash") == (FLASH_MAX_BYTES, FLASH_MAX_PAGES)
    assert MineruCloudConfig.fits_flash_limits(FLASH_MAX_BYTES, FLASH_MAX_PAGES) is True
    assert MineruCloudConfig.fits_flash_limits(FLASH_MAX_BYTES + 1, 1) is False
    assert MineruCloudConfig.fits_flash_limits(1024, FLASH_MAX_PAGES + 1) is False


def test_profiles_and_token_file_hot_reload(tmp_path: Path) -> None:
    tok_file = tmp_path / "token.txt"
    tok_file.write_text("file-token-v1\n", encoding="utf-8")

    cfg = MineruCloudConfig.from_env(
        {
            "PAPERLESS_MINERU_CLOUD_PROFILE": "precision-bulk",
            "PAPERLESS_MINERU_CLOUD_TOKEN_FILE": str(tok_file),
            "PAPERLESS_MINERU_CLOUD_TOKEN": "env-fallback",
        },
    )
    assert cfg.profile == "precision-bulk"
    assert cfg.chunk_enabled is True
    assert cfg.page_filter == "auto"
    assert cfg.resolve_token() == "file-token-v1"
    assert cfg.effective_max_total_pages("precision") == 600

    # Hot-update file without recreating config or restarting container
    tok_file.write_text("file-token-v2\n", encoding="utf-8")
    assert cfg.resolve_token() == "file-token-v2"

    cfg_free = MineruCloudConfig.from_env(
        {
            "PAPERLESS_MINERU_CLOUD_PROFILE": "free-max",
            "PAPERLESS_MINERU_CLOUD_STRIP_OWNER_PASSWORD": "true",
            "PAPERLESS_MINERU_CLOUD_IMAGES_ENABLED": "false",
            "PAPERLESS_MINERU_CLOUD_MODEL": "pipeline",
        },
    )
    assert cfg_free.chunk_enabled is True
    assert cfg_free.page_filter == "auto"
    assert cfg_free.strip_owner_password is True
    assert cfg_free.images_enabled is False
    assert cfg_free.model == "pipeline"
    assert cfg_free.effective_max_total_pages("flash") == 60
    assert cfg_free.effective_max_chunks("flash") == 4
