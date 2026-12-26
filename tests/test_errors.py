"""Unit tests for error mapping and URL sanitization."""

from __future__ import annotations

import pytest

from paperless_mineru_cloud.errors import (
    MineruAuthError,
    MineruCloudError,
    MineruExtractFailedError,
    MineruFileLimitError,
    MineruInvalidDocumentError,
    MineruParamError,
    MineruQuotaExceededError,
    MineruTaskNotFoundError,
    MineruTimeoutError,
    raise_for_api_error,
    sanitize_url,
)


def test_sanitize_url_strips_query_and_fragment() -> None:
    raw = "https://oss.example.com/bucket/doc.pdf?Expires=999&Signature=TOPSECRET#frag"
    assert sanitize_url(raw) == "https://oss.example.com/bucket/doc.pdf"
    assert "TOPSECRET" not in sanitize_url(raw)
    assert sanitize_url("") == ""


@pytest.mark.parametrize(
    ("code", "expected_cls"),
    [
        ("A0202", MineruAuthError),
        ("A0211", MineruAuthError),
        ("-60018", MineruQuotaExceededError),
        ("-60019", MineruQuotaExceededError),
        ("-60005", MineruFileLimitError),
        ("-60006", MineruFileLimitError),
        ("-30001", MineruFileLimitError),
        ("-30003", MineruFileLimitError),
        ("-30002", MineruInvalidDocumentError),
        ("-500", MineruParamError),
        ("-10002", MineruParamError),
        ("-30004", MineruParamError),
        ("-60012", MineruTaskNotFoundError),
        ("-60010", MineruExtractFailedError),
        ("-99999", MineruCloudError),
    ],
)
def test_raise_for_api_error_maps_all_known_codes(
    code: str,
    expected_cls: type[MineruCloudError],
) -> None:
    with pytest.raises(expected_cls) as exc_info:
        raise_for_api_error(code, "server message", trace_id="trace-xyz", stage="submit")
    err = exc_info.value
    assert err.code == code
    assert err.trace_id == "trace-xyz"
    assert "trace-xyz" in str(err)
    assert err.hint != ""


def test_timeout_error_includes_progress_and_task_id() -> None:
    err = MineruTimeoutError(task_id="batch-42", timeout=120.0, progress="12/50 pages")
    msg = str(err)
    assert "batch-42" in msg
    assert "120s" in msg
    assert "12/50 pages" in msg
    assert "PAPERLESS_MINERU_CLOUD_TIMEOUT" in msg
