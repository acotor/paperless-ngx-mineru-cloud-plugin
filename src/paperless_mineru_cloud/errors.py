"""Typed error hierarchy and actionable error mapping for MinerU Cloud API."""

from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

TOKEN_MANAGEMENT_URL = "https://mineru.net/apiManage/token"


def sanitize_url(url: str) -> str:
    """Strip query parameters and fragments so pre-signed OSS signatures never leak."""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


class MineruCloudError(Exception):
    """Base exception for all MinerU Cloud plugin errors."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "MINERU_ERROR",
        hint: str = "",
        trace_id: str = "",
        stage: str = "",
        retryable: bool = False,
    ) -> None:
        self.code = str(code)
        self.message = message
        self.hint = hint
        self.trace_id = trace_id
        self.stage = stage
        self.retryable = retryable
        super().__init__(self.format_message())

    def format_message(self) -> str:
        prefix = f"[MinerU {self.code}]"
        if self.stage:
            prefix = f"[MinerU {self.code} @ {self.stage}]"
        parts = [f"{prefix} {self.message}"]
        if self.trace_id:
            parts.append(f"(trace_id: {self.trace_id})")
        if self.hint:
            parts.append(f"Hint: {self.hint}")
        return " ".join(parts)


class MineruConfigError(MineruCloudError):
    """Plugin configuration is invalid or incomplete."""


class MineruAuthError(MineruCloudError):
    """API token is missing, invalid, or expired (A0202, A0211, HTTP 401)."""


class MineruQuotaExceededError(MineruCloudError):
    """Daily free high-priority parsing quota exhausted (-60018, -60019)."""


class MineruRateLimitError(MineruCloudError):
    """HTTP 429 rate limit reached (e.g. Flash IP throttling)."""


class MineruFileLimitError(MineruCloudError):
    """Document exceeds file size or page count limits for the active mode."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "FILE_LIMIT",
        hint: str = "",
        trace_id: str = "",
        stage: str = "preflight",
        mode: str = "",
        file_size_mb: float | None = None,
        page_count: int | None = None,
        limit_mb: int | None = None,
        limit_pages: int | None = None,
    ) -> None:
        self.mode = mode
        self.file_size_mb = file_size_mb
        self.page_count = page_count
        self.limit_mb = limit_mb
        self.limit_pages = limit_pages
        super().__init__(
            message,
            code=code,
            hint=hint,
            trace_id=trace_id,
            stage=stage,
            retryable=False,
        )


class MineruInvalidDocumentError(MineruCloudError):
    """PDF is password-protected, corrupted, or rejected as unsupported."""


class MineruParamError(MineruCloudError):
    """MinerU API rejected request parameters (-500, -10002, -30004)."""


class MineruTaskNotFoundError(MineruCloudError):
    """Remote task or batch ID was not found or expired (-60012)."""


class MineruExtractFailedError(MineruCloudError):
    """Remote MinerU extraction failed (-60010 or task state == 'failed')."""


class MineruTimeoutError(MineruCloudError):
    """Polling exceeded configured timeout before remote task finished."""

    def __init__(
        self,
        *,
        task_id: str,
        timeout: float,
        progress: str = "",
        stage: str = "poll",
    ) -> None:
        self.task_id = task_id
        self.timeout = timeout
        self.progress = progress
        detail = f"MinerU task {task_id} did not finish within {timeout:.0f}s"
        if progress:
            detail = f"{detail} (last progress: {progress})"
        super().__init__(
            detail,
            code="TIMEOUT",
            hint=(
                "Increase PAPERLESS_MINERU_CLOUD_TIMEOUT for large/complex PDFs "
                "or switch PAPERLESS_MINERU_CLOUD_ON_ERROR=tesseract for fallback."
            ),
            stage=stage,
            retryable=False,
        )


class MineruNetworkError(MineruCloudError):
    """HTTP transport error, unexpected 5xx, or OSS upload/download failure."""


def raise_for_api_error(
    code: int | str,
    msg: str,
    *,
    trace_id: str = "",
    mode: str = "",
    stage: str = "api",
) -> None:
    """Map a non-zero MinerU API business code to a typed MineruCloudError."""
    key = str(code)
    message = msg or "Unknown MinerU API error"

    if key in ("A0202", "A0211"):
        raise MineruAuthError(
            f"MinerU API token is invalid or expired ({message}).",
            code=key,
            trace_id=trace_id,
            stage=stage,
            hint=(
                f"Generate or refresh your free token at {TOKEN_MANAGEMENT_URL} "
                "and update PAPERLESS_MINERU_CLOUD_TOKEN (or MINERU_TOKEN)."
            ),
        )

    if key in ("-60018", "-60019"):
        raise MineruQuotaExceededError(
            f"MinerU daily high-priority free quota exceeded ({message}).",
            code=key,
            trace_id=trace_id,
            stage=stage,
            hint=(
                "Wait for the daily quota reset, enable "
                "PAPERLESS_MINERU_CLOUD_QUOTA_FALLBACK_TO_FLASH=true in auto mode "
                "(for PDFs <= 10 MB and <= 20 pages), or set "
                "PAPERLESS_MINERU_CLOUD_ON_ERROR=tesseract."
            ),
        )

    if key == "-60005":
        raise MineruFileLimitError(
            f"PDF exceeds MinerU Precision 200 MB file size limit ({message}).",
            code=key,
            trace_id=trace_id,
            stage=stage,
            mode=mode or "precision",
            limit_mb=200,
            hint=(
                "Split/compress the PDF or set PAPERLESS_MINERU_CLOUD_ON_LIMIT=tesseract "
                "to fall back to local Tesseract."
            ),
        )

    if key == "-60006":
        raise MineruFileLimitError(
            f"PDF exceeds MinerU Precision 200-page limit ({message}).",
            code=key,
            trace_id=trace_id,
            stage=stage,
            mode=mode or "precision",
            limit_pages=200,
            hint=(
                "Split the PDF or set PAPERLESS_MINERU_CLOUD_ON_LIMIT=tesseract "
                "to fall back to local Tesseract."
            ),
        )

    if key == "-30001":
        raise MineruFileLimitError(
            f"PDF exceeds MinerU Flash 10 MB file size limit ({message}).",
            code=key,
            trace_id=trace_id,
            stage=stage,
            mode=mode or "flash",
            limit_mb=10,
            hint=(
                f"Configure a free token from {TOKEN_MANAGEMENT_URL} to unlock "
                "Precision mode (up to 200 MB / 200 pages), or set "
                "PAPERLESS_MINERU_CLOUD_ON_LIMIT=tesseract."
            ),
        )

    if key == "-30003":
        raise MineruFileLimitError(
            f"PDF exceeds MinerU Flash 20-page limit ({message}).",
            code=key,
            trace_id=trace_id,
            stage=stage,
            mode=mode or "flash",
            limit_pages=20,
            hint=(
                f"Configure a free token from {TOKEN_MANAGEMENT_URL} to unlock "
                "Precision mode (up to 200 MB / 200 pages), or set "
                "PAPERLESS_MINERU_CLOUD_ON_LIMIT=tesseract."
            ),
        )

    if key == "-30002":
        raise MineruInvalidDocumentError(
            f"MinerU Flash rejected file type ({message}).",
            code=key,
            trace_id=trace_id,
            stage=stage,
            hint="Ensure the file is a valid, non-corrupted PDF document.",
        )

    if key in ("-500", "-10002", "-30004"):
        raise MineruParamError(
            f"MinerU API rejected request parameters ({message}).",
            code=key,
            trace_id=trace_id,
            stage=stage,
            hint=(
                "Check PAPERLESS_MINERU_CLOUD_MODEL, PAPERLESS_MINERU_CLOUD_LANGUAGE, "
                "and OCR/formula/table settings."
            ),
        )

    if key == "-60012":
        raise MineruTaskNotFoundError(
            f"MinerU task was not found or expired ({message}).",
            code=key,
            trace_id=trace_id,
            stage=stage,
            hint="Retry document consumption; if persistent, check MinerU service status.",
        )

    if key == "-60010":
        raise MineruExtractFailedError(
            f"MinerU cloud extraction failed ({message}).",
            code=key,
            trace_id=trace_id,
            stage=stage,
            hint=(
                "Verify the PDF is not corrupted or encrypted. "
                "Set PAPERLESS_MINERU_CLOUD_ON_ERROR=tesseract if you prefer automatic fallback."
            ),
        )

    raise MineruCloudError(
        message,
        code=key,
        trace_id=trace_id,
        stage=stage,
        hint="Check MinerU service status and consumer logs with the trace_id above.",
    )
