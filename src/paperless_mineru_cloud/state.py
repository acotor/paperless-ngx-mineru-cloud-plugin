"""Local CST daily state store, JWT expiry inspection, and cross-process concurrency gate."""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("paperless.parsing.mineru_cloud")

_CST_FALLBACK = timezone(timedelta(hours=8))


def _cst_tz() -> timezone:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("Asia/Shanghai")  # type: ignore[return-value]
    except Exception:
        return _CST_FALLBACK


def current_cst_date(now: datetime | None = None) -> str:
    """Return current date in Asia/Shanghai (UTC+8) as ``YYYY-MM-DD``."""
    dt = now if now is not None else datetime.now(UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(_cst_tz()).strftime("%Y-%m-%d")


def token_fingerprint(token: str) -> str:
    """Return a non-reversible short SHA-256 fingerprint for a token (never plaintext)."""
    if not token:
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


def decode_jwt_expiry(token: str) -> datetime | None:
    """Decode the ``exp`` claim from a JWT payload without verifying signatures.

    Returns ``None`` safely if the token is not a JWT or has no numeric ``exp``.
    """
    parts = token.strip().split(".")
    if len(parts) != 3:
        return None
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload_b64 + padding)
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    exp = data.get("exp")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool):
        return None
    try:
        return datetime.fromtimestamp(float(exp), tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def read_token_file(path: Path) -> str:
    """Read the first non-empty line from a mounted token file."""
    try:
        if not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("Unable to read MinerU token file %s: %s", path, exc)
        return ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped
    return ""


@dataclass(frozen=True)
class TokenExpiryStatus:
    """Result of offline JWT expiry inspection."""

    has_expiry: bool = False
    is_expired: bool = False
    days_remaining: float | None = None
    expiry_date: str = ""
    should_warn: bool = False


@dataclass
class DailyState:
    """Non-sensitive daily state persisted across Paperless worker invocations."""

    date_cst: str = ""
    precision_quota_exhausted: bool = False
    estimated_pages_used: int = 0
    token_fingerprint: str = ""
    token_auth_failed: bool = False
    last_expiry_warn_date: str = ""
    flash_cooldown_until: float = 0.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any], today: str) -> DailyState:
        saved_date = str(raw.get("date_cst") or "")
        same_day = saved_date == today
        return cls(
            date_cst=today,
            precision_quota_exhausted=bool(raw.get("precision_quota_exhausted"))
            if same_day
            else False,
            estimated_pages_used=int(raw.get("estimated_pages_used") or 0) if same_day else 0,
            token_fingerprint=str(raw.get("token_fingerprint") or ""),
            token_auth_failed=bool(raw.get("token_auth_failed")),
            last_expiry_warn_date=str(raw.get("last_expiry_warn_date") or ""),
            flash_cooldown_until=float(raw.get("flash_cooldown_until") or 0.0),
        )


class StateStore:
    """Fail-open, file-locked JSON state store for CST quota & token lifecycle tracking."""

    def __init__(
        self,
        state_dir: Path,
        *,
        enabled: bool = True,
        now_fn: Callable[[], datetime] | None = None,
        wall_time_fn: Callable[[], float] = time.time,
    ) -> None:
        self._dir = state_dir
        self._enabled = enabled
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._wall_time = wall_time_fn
        self._state_path = state_dir / "mineru_cloud_state.json"
        self._lock_path = state_dir / "mineru_cloud_state.lock"

    @property
    def state_path(self) -> Path:
        return self._state_path

    def _today(self) -> str:
        return current_cst_date(self._now_fn())

    def _read_unlocked(self) -> DailyState:
        today = self._today()
        if not self._state_path.is_file():
            return DailyState(date_cst=today)
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return DailyState.from_dict(raw, today)
        except Exception as exc:
            logger.debug("Ignoring corrupted state file %s: %s", self._state_path, exc)
        return DailyState(date_cst=today)

    def _write_unlocked(self, state: DailyState) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(asdict(state), indent=2, sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".mineru-state-", dir=self._dir)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
            os.replace(tmp_path, self._state_path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def load(self) -> DailyState:
        today = self._today()
        if not self._enabled:
            return DailyState(date_cst=today)
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            with self._lock_path.open("a+") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_SH)
                try:
                    return self._read_unlocked()
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except Exception as exc:
            logger.debug("StateStore.load fail-open: %s", exc)
            return DailyState(date_cst=today)

    def update(self, mutator: Callable[[DailyState], None]) -> DailyState:
        today = self._today()
        if not self._enabled:
            state = DailyState(date_cst=today)
            mutator(state)
            return state
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            with self._lock_path.open("a+") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    state = self._read_unlocked()
                    mutator(state)
                    self._write_unlocked(state)
                    return state
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except Exception as exc:
            logger.debug("StateStore.update fail-open: %s", exc)
            state = DailyState(date_cst=today)
            mutator(state)
            return state

    # ------------------------------------------------------------------
    # High-level helpers
    # ------------------------------------------------------------------

    def check_token_lifecycle(
        self,
        token: str,
        *,
        warn_days: int = 14,
    ) -> TokenExpiryStatus:
        """Inspect token fingerprint changes and offline JWT expiry."""
        if not token:
            return TokenExpiryStatus()

        fp = token_fingerprint(token)
        now = self._now_fn()
        today = current_cst_date(now)
        expiry = decode_jwt_expiry(token)

        should_warn = False
        is_expired = False
        days_remaining: float | None = None
        expiry_date = ""

        if expiry is not None:
            delta_s = (expiry - now).total_seconds()
            days_remaining = delta_s / 86400.0
            expiry_date = expiry.astimezone(_cst_tz()).strftime("%Y-%m-%d")
            is_expired = delta_s <= 0

        def _sync(state: DailyState) -> None:
            nonlocal should_warn
            if state.token_fingerprint != fp:
                # Token was newly configured or rotated -> clear prior auth failure state.
                state.token_fingerprint = fp
                state.token_auth_failed = False
                state.last_expiry_warn_date = ""

            if (
                expiry is not None
                and not is_expired
                and days_remaining is not None
                and days_remaining <= warn_days
                and state.last_expiry_warn_date != today
            ):
                should_warn = True
                state.last_expiry_warn_date = today

        self.update(_sync)
        return TokenExpiryStatus(
            has_expiry=expiry is not None,
            is_expired=is_expired,
            days_remaining=days_remaining,
            expiry_date=expiry_date,
            should_warn=should_warn,
        )

    def is_token_auth_failed(self, token: str) -> bool:
        if not token or not self._enabled:
            return False
        state = self.load()
        return state.token_auth_failed and state.token_fingerprint == token_fingerprint(token)

    def mark_token_auth_failed(self, token: str) -> None:
        if not token:
            return
        fp = token_fingerprint(token)

        def _mark(state: DailyState) -> None:
            state.token_fingerprint = fp
            state.token_auth_failed = True

        self.update(_mark)

    def is_precision_quota_exhausted(self) -> bool:
        if not self._enabled:
            return False
        return self.load().precision_quota_exhausted

    def mark_precision_quota_exhausted(self) -> None:
        def _mark(state: DailyState) -> None:
            state.precision_quota_exhausted = True

        self.update(_mark)

    def add_estimated_pages(self, pages: int) -> None:
        if pages <= 0:
            return

        def _add(state: DailyState) -> None:
            state.estimated_pages_used += pages

        self.update(_add)

    def flash_cooldown_remaining(self) -> float:
        if not self._enabled:
            return 0.0
        until = self.load().flash_cooldown_until
        return max(0.0, until - self._wall_time())

    def set_flash_cooldown(self, seconds: float) -> None:
        if seconds <= 0:
            return
        target = self._wall_time() + seconds

        def _set(state: DailyState) -> None:
            state.flash_cooldown_until = max(state.flash_cooldown_until, target)

        self.update(_set)

    @contextlib.contextmanager
    def concurrency_slot(self, mode: str, max_concurrency: int) -> Iterator[None]:
        """Acquire a cross-process concurrency slot using POSIX ``flock`` (fail-open)."""
        if not self._enabled or max_concurrency <= 0:
            yield
            return

        acquired_fh = None
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            # First try to grab any free slot without blocking.
            for idx in range(max_concurrency):
                slot_path = self._dir / f"mineru_slot_{mode}_{idx}.lock"
                fh = slot_path.open("a+")
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired_fh = fh
                    break
                except BlockingIOError:
                    fh.close()

            # All slots busy -> wait on a deterministic slot based on PID.
            if acquired_fh is None:
                slot_idx = os.getpid() % max_concurrency
                slot_path = self._dir / f"mineru_slot_{mode}_{slot_idx}.lock"
                fh = slot_path.open("a+")
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                acquired_fh = fh
        except Exception as exc:
            logger.debug("Concurrency slot fail-open for %s: %s", mode, exc)
            if acquired_fh is not None:
                with contextlib.suppress(Exception):
                    acquired_fh.close()
                acquired_fh = None

        try:
            yield
        finally:
            if acquired_fh is not None:
                with contextlib.suppress(Exception):
                    fcntl.flock(acquired_fh.fileno(), fcntl.LOCK_UN)
                with contextlib.suppress(Exception):
                    acquired_fh.close()
