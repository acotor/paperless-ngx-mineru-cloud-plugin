"""Unit tests for CST daily state store, JWT expiry inspection, and concurrency slots."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from paperless_mineru_cloud.state import (
    StateStore,
    current_cst_date,
    decode_jwt_expiry,
    read_token_file,
    token_fingerprint,
)


def _make_jwt(exp: int | float | None) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    payload_obj = {"sub": "user"} if exp is None else {"sub": "user", "exp": exp}
    payload = base64.urlsafe_b64encode(json.dumps(payload_obj).encode()).decode().rstrip("=")
    return f"{header}.{payload}.sig"


def test_decode_jwt_expiry_and_non_jwt_safety() -> None:
    target = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    tok = _make_jwt(int(target.timestamp()))
    assert decode_jwt_expiry(tok) == target
    assert decode_jwt_expiry(_make_jwt(None)) is None
    assert decode_jwt_expiry("opaque-non-jwt-token") is None
    assert decode_jwt_expiry("a.!!!notbase64!!!.c") is None


def test_read_token_file_skips_comments_and_blank_lines(tmp_path: Path) -> None:
    tok_file = tmp_path / "mineru_token"
    tok_file.write_text("\n# MinerU token\n  my-hot-token  \nsecond-line\n", encoding="utf-8")
    assert read_token_file(tok_file) == "my-hot-token"
    assert read_token_file(tmp_path / "missing") == ""


def test_cst_date_rollover_resets_daily_quota_and_pages(tmp_path: Path) -> None:
    # 2026-03-10 15:30 UTC == 2026-03-10 23:30 CST (Asia/Shanghai)
    clock = {"now": datetime(2026, 3, 10, 15, 30, tzinfo=UTC)}
    store = StateStore(tmp_path, now_fn=lambda: clock["now"])

    assert current_cst_date(clock["now"]) == "2026-03-10"
    store.mark_precision_quota_exhausted()
    store.add_estimated_pages(120)
    assert store.is_precision_quota_exhausted() is True
    assert store.load().estimated_pages_used == 120

    # Advance 1 hour -> 2026-03-11 00:30 CST -> automatic daily rollover
    clock["now"] = datetime(2026, 3, 10, 16, 30, tzinfo=UTC)
    assert current_cst_date(clock["now"]) == "2026-03-11"
    assert store.is_precision_quota_exhausted() is False
    assert store.load().estimated_pages_used == 0


def test_token_expiry_warning_dedup_and_rotation_clears_auth_failure(tmp_path: Path) -> None:
    now = datetime(2026, 4, 1, 8, 0, tzinfo=UTC)
    store = StateStore(tmp_path, now_fn=lambda: now)

    soon_exp = int((now + timedelta(days=5)).timestamp())
    tok1 = _make_jwt(soon_exp)

    # First check triggers warning once per CST day
    status1 = store.check_token_lifecycle(tok1, warn_days=14)
    assert status1.has_expiry is True
    assert status1.is_expired is False
    assert status1.should_warn is True

    # Second check same day does not spam warning
    status2 = store.check_token_lifecycle(tok1, warn_days=14)
    assert status2.should_warn is False

    # Mark tok1 as auth-failed; never stores plaintext token in state file
    store.mark_token_auth_failed(tok1)
    assert store.is_token_auth_failed(tok1) is True
    raw_state = store.state_path.read_text(encoding="utf-8")
    assert tok1 not in raw_state
    assert token_fingerprint(tok1) in raw_state

    # Rotate to a fresh token -> auth failure automatically cleared!
    fresh_exp = int((now + timedelta(days=80)).timestamp())
    tok2 = _make_jwt(fresh_exp)
    status3 = store.check_token_lifecycle(tok2, warn_days=14)
    assert status3.is_expired is False
    assert status3.should_warn is False
    assert store.is_token_auth_failed(tok2) is False


def test_expired_jwt_detected_offline(tmp_path: Path) -> None:
    now = datetime(2026, 4, 1, 8, 0, tzinfo=UTC)
    store = StateStore(tmp_path, now_fn=lambda: now)
    expired = _make_jwt(int((now - timedelta(hours=2)).timestamp()))
    status = store.check_token_lifecycle(expired)
    assert status.has_expiry is True
    assert status.is_expired is True


def test_flash_cooldown_and_concurrency_slot(tmp_path: Path) -> None:
    wall = {"t": 1000.0}
    store = StateStore(tmp_path, wall_time_fn=lambda: wall["t"])

    assert store.flash_cooldown_remaining() == 0.0
    store.set_flash_cooldown(15.0)
    assert store.flash_cooldown_remaining() == 15.0
    wall["t"] += 20.0
    assert store.flash_cooldown_remaining() == 0.0

    with store.concurrency_slot("flash", 1):
        assert (tmp_path / "mineru_slot_flash_0.lock").exists()
