"""Pure-httpx client for MinerU official Cloud API (Precision v4 + Flash v1/agent)."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .config import EffectiveMode, MineruCloudConfig
from .errors import (
    TOKEN_MANAGEMENT_URL,
    MineruAuthError,
    MineruExtractFailedError,
    MineruNetworkError,
    MineruQuotaExceededError,
    MineruRateLimitError,
    MineruTimeoutError,
    raise_for_api_error,
    sanitize_url,
)

logger = logging.getLogger("paperless.parsing.mineru_cloud")

_REQUEST_TIMEOUT = httpx.Timeout(30.0, read=120.0)
_TRANSFER_TIMEOUT = httpx.Timeout(30.0, read=300.0, write=300.0)
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_UPLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MiB streaming chunks
_MAX_RETRY_BACKOFF = 30.0


@dataclass(frozen=True)
class TaskProgress:
    """Remote parsing progress reported during polling."""

    extracted_pages: int = 0
    total_pages: int = 0
    start_time: str = ""

    def format_short(self) -> str:
        if self.total_pages > 0:
            return f"{self.extracted_pages}/{self.total_pages} pages"
        return ""


@dataclass(frozen=True)
class CloudExtractResult:
    """Raw artifact returned by MinerU Cloud for a single PDF."""

    mode: EffectiveMode
    task_id: str
    markdown: str = ""
    zip_bytes: bytes | None = None


def _iter_file_chunks(path: Path, chunk_size: int = _UPLOAD_CHUNK_SIZE) -> Iterator[bytes]:
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            yield chunk


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    try:
        seconds = float(header_value.strip())
    except ValueError:
        return None
    if seconds < 0:
        return None
    return min(seconds, _MAX_RETRY_BACKOFF)


def _extract_progress(data: dict[str, Any]) -> TaskProgress | None:
    ep = data.get("extract_progress")
    if not isinstance(ep, dict):
        return None
    return TaskProgress(
        extracted_pages=int(ep.get("extracted_pages") or 0),
        total_pages=int(ep.get("total_pages") or 0),
        start_time=str(ep.get("start_time") or ""),
    )


class MineruCloudClient:
    """Thin, zero-extra-dependency HTTP client for MinerU Cloud API."""

    def __init__(
        self,
        config: MineruCloudConfig,
        *,
        api_client: httpx.Client | None = None,
        transfer_client: httpx.Client | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn

        self._owns_api_client = api_client is None
        self._owns_transfer_client = transfer_client is None

        try:
            self._api_client = api_client or httpx.Client(timeout=_REQUEST_TIMEOUT)
            # Transfer client intentionally carries NO Authorization or default Content-Type
            # headers so OSS pre-signed URL signatures are never invalidated.
            self._transfer_client = transfer_client or httpx.Client(
                timeout=_TRANSFER_TIMEOUT,
                follow_redirects=True,
            )
        except ImportError as exc:
            raise MineruNetworkError(
                f"Failed to initialize HTTP client (check proxy environment variables): {exc}",
                code="PROXY_CONFIG",
                stage="init",
                hint=(
                    "Use an HTTP/HTTPS proxy URL (http://...) or install 'socksio' "
                    "if ALL_PROXY/HTTPS_PROXY is set to a SOCKS proxy."
                ),
            ) from exc

    def __enter__(self) -> MineruCloudClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_api_client:
            self._api_client.close()
        if self._owns_transfer_client:
            self._transfer_client.close()

    # ------------------------------------------------------------------
    # Public orchestration
    # ------------------------------------------------------------------

    def extract(
        self,
        pdf_path: Path,
        *,
        is_ocr: bool,
        file_size_bytes: int | None = None,
        page_count: int | None = None,
    ) -> CloudExtractResult:
        """Extract a PDF using the configured mode and optional quota fallback."""
        effective_mode = self._config.resolve_mode()
        if effective_mode == "flash":
            return self.extract_flash(pdf_path, is_ocr=is_ocr)

        try:
            return self.extract_precision(pdf_path, is_ocr=is_ocr)
        except MineruQuotaExceededError as exc:
            if (
                self._config.mode == "auto"
                and self._config.quota_fallback_to_flash
                and self._config.fits_flash_limits(file_size_bytes, page_count)
            ):
                logger.warning(
                    "MinerU Precision daily quota exceeded (%s); falling back to Flash mode for %s",
                    exc.code,
                    pdf_path.name,
                )
                return self.extract_flash(pdf_path, is_ocr=is_ocr)
            raise

    # ------------------------------------------------------------------
    # Precision mode (/api/v4)
    # ------------------------------------------------------------------

    def extract_precision(
        self,
        pdf_path: Path,
        *,
        is_ocr: bool,
    ) -> CloudExtractResult:
        """Upload, poll, and download the result ZIP via MinerU v4 Precision API."""
        if not self._config.token:
            raise MineruAuthError(
                "Precision mode requires a MinerU API token.",
                code="MISSING_TOKEN",
                stage="precision_submit",
                hint=(
                    f"Obtain a free token at {TOKEN_MANAGEMENT_URL} and set "
                    "PAPERLESS_MINERU_CLOUD_TOKEN (or MINERU_TOKEN)."
                ),
            )

        headers = {
            "Authorization": f"Bearer {self._config.token}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "files": [{"name": pdf_path.name, "is_ocr": is_ocr}],
            "model_version": self._config.model,
            "enable_formula": self._config.enable_formula,
            "enable_table": self._config.enable_table,
            "language": self._config.language,
        }

        submit_url = f"{self._config.precision_base_url}/file-urls/batch"
        body = self._api_request(
            "POST",
            submit_url,
            headers=headers,
            json=payload,
            mode="precision",
            stage="precision_submit",
        )

        data = body.get("data") or {}
        batch_id = str(data.get("batch_id") or "")
        file_urls = data.get("file_urls") or []
        if not batch_id or not file_urls:
            raise MineruNetworkError(
                "MinerU Precision API returned an unexpected batch upload response.",
                code="INVALID_RESPONSE",
                stage="precision_submit",
                hint="Check MinerU API availability and consumer debug logs.",
            )

        upload_url = str(file_urls[0])
        logger.debug(
            "Uploading %s to MinerU Precision pre-signed URL %s (batch_id=%s)",
            pdf_path.name,
            sanitize_url(upload_url),
            batch_id,
        )
        self._upload_presigned(upload_url, pdf_path, stage="precision_upload")

        poll_url = f"{self._config.precision_base_url}/extract-results/batch/{batch_id}"
        item = self._poll_precision(poll_url, batch_id=batch_id, headers=headers)

        zip_url = str(item.get("full_zip_url") or "")
        if not zip_url:
            raise MineruExtractFailedError(
                f"MinerU batch {batch_id} finished without a full_zip_url.",
                code="MISSING_RESULT",
                stage="precision_download",
                hint="Retry the document; if persistent, check MinerU service status.",
            )

        logger.debug(
            "Downloading MinerU Precision result ZIP from %s (batch_id=%s)",
            sanitize_url(zip_url),
            batch_id,
        )
        zip_bytes = self._download_bytes(zip_url, stage="precision_download")
        return CloudExtractResult(
            mode="precision",
            task_id=str(item.get("task_id") or batch_id),
            zip_bytes=zip_bytes,
        )

    def _poll_precision(
        self,
        poll_url: str,
        *,
        batch_id: str,
        headers: dict[str, str],
    ) -> dict[str, Any]:
        deadline = self._monotonic() + self._config.timeout
        interval = self._config.poll_interval
        last_progress = ""

        while True:
            body = self._api_request(
                "GET",
                poll_url,
                headers=headers,
                mode="precision",
                stage="precision_poll",
            )
            extract_results = (body.get("data") or {}).get("extract_result") or []
            if extract_results:
                item = extract_results[0]
                state = str(item.get("state") or "unknown")
                progress = _extract_progress(item)
                if progress and progress.format_short():
                    last_progress = progress.format_short()
                    logger.debug(
                        "MinerU Precision batch %s state=%s (%s)",
                        batch_id,
                        state,
                        last_progress,
                    )

                if state == "done":
                    return item
                if state == "failed":
                    self._raise_task_failed(item, task_id=batch_id, mode="precision")

            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise MineruTimeoutError(
                    task_id=batch_id,
                    timeout=self._config.timeout,
                    progress=last_progress,
                    stage="precision_poll",
                )
            self._sleep(min(interval, remaining))
            interval = min(interval * 2.0, self._config.max_poll_interval)

    # ------------------------------------------------------------------
    # Flash mode (/api/v1/agent, token-free)
    # ------------------------------------------------------------------

    def extract_flash(
        self,
        pdf_path: Path,
        *,
        is_ocr: bool,
    ) -> CloudExtractResult:
        """Upload, poll, and download Markdown via MinerU token-free Flash API."""
        headers = {"Content-Type": "application/json"}
        payload: dict[str, Any] = {
            "file_name": pdf_path.name,
            "language": self._config.language,
            "is_ocr": is_ocr,
            "enable_formula": self._config.enable_formula,
            "enable_table": self._config.enable_table,
        }

        submit_url = f"{self._config.flash_base_url}/parse/file"
        body = self._api_request(
            "POST",
            submit_url,
            headers=headers,
            json=payload,
            mode="flash",
            stage="flash_submit",
        )

        data = body.get("data") or {}
        task_id = str(data.get("task_id") or "")
        file_url = str(data.get("file_url") or "")
        if not task_id or not file_url:
            raise MineruNetworkError(
                "MinerU Flash API returned an unexpected upload response.",
                code="INVALID_RESPONSE",
                stage="flash_submit",
                hint="Check MinerU Flash API availability and consumer debug logs.",
            )

        logger.debug(
            "Uploading %s to MinerU Flash pre-signed URL %s (task_id=%s)",
            pdf_path.name,
            sanitize_url(file_url),
            task_id,
        )
        self._upload_presigned(file_url, pdf_path, stage="flash_upload")

        poll_url = f"{self._config.flash_base_url}/parse/{task_id}"
        item = self._poll_flash(poll_url, task_id=task_id)

        markdown_url = str(item.get("markdown_url") or "")
        if not markdown_url:
            raise MineruExtractFailedError(
                f"MinerU Flash task {task_id} finished without a markdown_url.",
                code="MISSING_RESULT",
                stage="flash_download",
                hint="Retry the document; if persistent, check MinerU service status.",
            )

        logger.debug(
            "Downloading MinerU Flash Markdown from %s (task_id=%s)",
            sanitize_url(markdown_url),
            task_id,
        )
        raw_bytes = self._download_bytes(markdown_url, stage="flash_download")
        return CloudExtractResult(
            mode="flash",
            task_id=task_id,
            markdown=raw_bytes.decode("utf-8", errors="replace"),
        )

    def _poll_flash(self, poll_url: str, *, task_id: str) -> dict[str, Any]:
        deadline = self._monotonic() + self._config.timeout
        interval = self._config.poll_interval
        last_progress = ""

        while True:
            body = self._api_request(
                "GET",
                poll_url,
                headers={},
                mode="flash",
                stage="flash_poll",
            )
            item = body.get("data") or {}
            state = str(item.get("state") or "unknown")
            progress = _extract_progress(item)
            if progress and progress.format_short():
                last_progress = progress.format_short()
                logger.debug(
                    "MinerU Flash task %s state=%s (%s)",
                    task_id,
                    state,
                    last_progress,
                )

            if state == "done":
                return item
            if state == "failed":
                self._raise_task_failed(item, task_id=task_id, mode="flash")

            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise MineruTimeoutError(
                    task_id=task_id,
                    timeout=self._config.timeout,
                    progress=last_progress,
                    stage="flash_poll",
                )
            self._sleep(min(interval, remaining))
            interval = min(interval * 2.0, self._config.max_poll_interval)

    # ------------------------------------------------------------------
    # HTTP helpers with retry, backoff, and safe URL logging
    # ------------------------------------------------------------------

    def _raise_task_failed(
        self,
        item: dict[str, Any],
        *,
        task_id: str,
        mode: EffectiveMode,
    ) -> None:
        err_code = item.get("err_code")
        err_msg = str(item.get("err_msg") or "Remote extraction failed")
        if err_code is not None and str(err_code).strip() not in ("", "0"):
            raise_for_api_error(
                str(err_code),
                err_msg,
                mode=mode,
                stage=f"{mode}_poll",
            )
        raise MineruExtractFailedError(
            f"MinerU {mode} task {task_id} failed: {err_msg}",
            code="-60010",
            stage=f"{mode}_poll",
            hint=(
                "Verify the PDF is not corrupted or encrypted. "
                "Set PAPERLESS_MINERU_CLOUD_ON_ERROR=tesseract if you prefer automatic fallback."
            ),
        )

    def _api_request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        mode: EffectiveMode,
        stage: str,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        safe_url = sanitize_url(url)
        attempts = self._config.max_retries + 1

        for attempt in range(attempts):
            try:
                resp = self._api_client.request(method, url, headers=headers, json=json)
            except httpx.TransportError as exc:
                if attempt < attempts - 1:
                    self._backoff(attempt, stage=stage, reason=type(exc).__name__)
                    continue
                raise MineruNetworkError(
                    f"Network error contacting MinerU API ({safe_url}): {exc}",
                    code="NETWORK_ERROR",
                    stage=stage,
                    retryable=True,
                    hint="Verify outbound HTTPS connectivity to mineru.net and proxy settings.",
                ) from exc

            if resp.status_code == 401:
                raise MineruAuthError(
                    f"HTTP 401 Unauthorized from MinerU API ({safe_url}).",
                    code="HTTP_401",
                    stage=stage,
                    hint=(
                        f"Generate or refresh your free token at {TOKEN_MANAGEMENT_URL} "
                        "and update PAPERLESS_MINERU_CLOUD_TOKEN (or MINERU_TOKEN)."
                    ),
                )

            if resp.status_code in _RETRYABLE_STATUS_CODES:
                if attempt < attempts - 1:
                    retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                    self._backoff(
                        attempt,
                        stage=stage,
                        reason=f"HTTP {resp.status_code}",
                        retry_after=retry_after,
                    )
                    continue
                if resp.status_code == 429:
                    raise MineruRateLimitError(
                        f"MinerU {mode} API rate limit exceeded (HTTP 429) at {safe_url}.",
                        code="HTTP_429",
                        stage=stage,
                        retryable=True,
                        hint=(
                            f"Flash mode is IP rate-limited. Configure a free token from "
                            f"{TOKEN_MANAGEMENT_URL} to use Precision mode, or reduce "
                            "Paperless consumer concurrency."
                        ),
                    )
                raise MineruNetworkError(
                    f"MinerU API returned HTTP {resp.status_code} at {safe_url}.",
                    code=f"HTTP_{resp.status_code}",
                    stage=stage,
                    retryable=True,
                    hint="MinerU cloud service may be temporarily unavailable; retry later.",
                )

            if resp.status_code >= 400:
                self._maybe_raise_json_error(resp, mode=mode, stage=stage)
                raise MineruNetworkError(
                    f"MinerU API returned HTTP {resp.status_code} at {safe_url}.",
                    code=f"HTTP_{resp.status_code}",
                    stage=stage,
                    hint="Check MinerU API parameters and service status.",
                )

            try:
                body = resp.json()
            except ValueError as exc:
                raise MineruNetworkError(
                    f"MinerU API returned non-JSON response from {safe_url}.",
                    code="INVALID_JSON",
                    stage=stage,
                    hint="Check if a proxy or captive portal intercepted requests to mineru.net.",
                ) from exc

            if not isinstance(body, dict):
                raise MineruNetworkError(
                    f"MinerU API returned unexpected JSON payload from {safe_url}.",
                    code="INVALID_JSON",
                    stage=stage,
                )

            code = body.get("code", 0)
            if code not in (0, "0", None):
                raise_for_api_error(
                    code,
                    str(body.get("msg") or "Unknown API error"),
                    trace_id=str(body.get("trace_id") or ""),
                    mode=mode,
                    stage=stage,
                )
            return body

        raise MineruNetworkError(
            f"Exhausted retries contacting MinerU API ({safe_url}).",
            code="RETRY_EXHAUSTED",
            stage=stage,
        )

    def _maybe_raise_json_error(
        self,
        resp: httpx.Response,
        *,
        mode: EffectiveMode,
        stage: str,
    ) -> None:
        try:
            body = resp.json()
        except ValueError:
            return
        if isinstance(body, dict) and body.get("code") not in (0, "0", None):
            raise_for_api_error(
                body["code"],
                str(body.get("msg") or resp.reason_phrase),
                trace_id=str(body.get("trace_id") or ""),
                mode=mode,
                stage=stage,
            )

    def _upload_presigned(self, upload_url: str, pdf_path: Path, *, stage: str) -> None:
        safe_url = sanitize_url(upload_url)
        file_size = pdf_path.stat().st_size
        attempts = self._config.max_retries + 1

        for attempt in range(attempts):
            try:
                resp = self._transfer_client.put(
                    upload_url,
                    content=_iter_file_chunks(pdf_path),
                    headers={"Content-Length": str(file_size)},
                )
            except httpx.TransportError as exc:
                if attempt < attempts - 1:
                    self._backoff(attempt, stage=stage, reason=type(exc).__name__)
                    continue
                raise MineruNetworkError(
                    f"Failed uploading PDF to pre-signed storage ({safe_url}): {exc}",
                    code="UPLOAD_ERROR",
                    stage=stage,
                    retryable=True,
                    hint="Check outbound network stability and proxy upload limits.",
                ) from exc

            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < attempts - 1:
                retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                self._backoff(
                    attempt,
                    stage=stage,
                    reason=f"HTTP {resp.status_code}",
                    retry_after=retry_after,
                )
                continue

            if resp.status_code == 403:
                raise MineruNetworkError(
                    f"Pre-signed upload rejected with HTTP 403 at {safe_url}.",
                    code="UPLOAD_403",
                    stage=stage,
                    hint=(
                        "Ensure no HTTP proxy injects Authorization or extra headers onto "
                        "OSS pre-signed PUT uploads, and verify host system clock accuracy."
                    ),
                )

            if resp.status_code >= 400:
                raise MineruNetworkError(
                    f"Pre-signed upload failed with HTTP {resp.status_code} at {safe_url}.",
                    code=f"UPLOAD_{resp.status_code}",
                    stage=stage,
                    hint="Retry document consumption or check outbound connectivity.",
                )
            return

    def _download_bytes(self, download_url: str, *, stage: str) -> bytes:
        safe_url = sanitize_url(download_url)
        attempts = self._config.max_retries + 1

        for attempt in range(attempts):
            try:
                resp = self._transfer_client.get(download_url)
            except httpx.TransportError as exc:
                if attempt < attempts - 1:
                    self._backoff(attempt, stage=stage, reason=type(exc).__name__)
                    continue
                raise MineruNetworkError(
                    f"Failed downloading result artifact ({safe_url}): {exc}",
                    code="DOWNLOAD_ERROR",
                    stage=stage,
                    retryable=True,
                    hint="Check outbound HTTPS connectivity and retry.",
                ) from exc

            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < attempts - 1:
                retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                self._backoff(
                    attempt,
                    stage=stage,
                    reason=f"HTTP {resp.status_code}",
                    retry_after=retry_after,
                )
                continue

            if resp.status_code >= 400:
                raise MineruNetworkError(
                    f"Result download failed with HTTP {resp.status_code} at {safe_url}.",
                    code=f"DOWNLOAD_{resp.status_code}",
                    stage=stage,
                    hint="Result URL may have expired; retry document consumption.",
                )
            return resp.content

        raise MineruNetworkError(
            f"Exhausted retries downloading result artifact ({safe_url}).",
            code="DOWNLOAD_RETRY_EXHAUSTED",
            stage=stage,
        )

    def _backoff(
        self,
        attempt: int,
        *,
        stage: str,
        reason: str,
        retry_after: float | None = None,
    ) -> None:
        delay = (
            retry_after
            if retry_after is not None
            else min(2.0 ** (attempt + 1), _MAX_RETRY_BACKOFF)
        )
        logger.warning(
            "Transient MinerU failure (%s) during %s; retrying in %.1fs (attempt %d/%d)",
            reason,
            stage,
            delay,
            attempt + 1,
            self._config.max_retries,
        )
        self._sleep(delay)
