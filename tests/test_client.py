"""Offline HTTP client tests using respx (no real external requests)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

from paperless_mineru_cloud.client import MineruCloudClient
from paperless_mineru_cloud.config import MineruCloudConfig
from paperless_mineru_cloud.errors import (
    MineruAuthError,
    MineruExtractFailedError,
    MineruNetworkError,
    MineruQuotaExceededError,
    MineruRateLimitError,
    MineruTimeoutError,
)
from tests.conftest import make_precision_zip


@respx.mock
def test_precision_happy_path_strips_auth_on_presigned_upload(tmp_path: Path) -> None:
    pdf_path = tmp_path / "invoice.pdf"
    pdf_bytes = b"%PDF-1.4 fake-pdf-bytes"
    pdf_path.write_bytes(pdf_bytes)

    zip_bytes = make_precision_zip(markdown="# Invoice\nAmount: 100")
    presigned_put = "https://oss.example.com/upload/invoice.pdf?Signature=SECRET123"
    presigned_zip = "https://oss.example.com/result/out.zip?Signature=SECRET456"

    submit_route = respx.post("https://mineru.net/api/v4/file-urls/batch").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"batch_id": "batch-1", "file_urls": [presigned_put]},
            },
        ),
    )

    upload_route = respx.put(presigned_put).mock(return_value=httpx.Response(200))

    poll_route = respx.get("https://mineru.net/api/v4/extract-results/batch/batch-1").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "extract_result": [
                            {
                                "task_id": "task-1",
                                "state": "running",
                                "extract_progress": {"extracted_pages": 1, "total_pages": 2},
                            },
                        ],
                    },
                },
            ),
            httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "extract_result": [
                            {
                                "task_id": "task-1",
                                "state": "done",
                                "full_zip_url": presigned_zip,
                            },
                        ],
                    },
                },
            ),
        ],
    )

    download_route = respx.get(presigned_zip).mock(
        return_value=httpx.Response(200, content=zip_bytes),
    )

    sleeps: list[float] = []
    cfg = MineruCloudConfig(token="my-secret-token", mode="auto", poll_interval=1.0)
    with MineruCloudClient(cfg, sleep_fn=sleeps.append) as client:
        result = client.extract(pdf_path, is_ocr=True, file_size_bytes=len(pdf_bytes), page_count=1)

    assert result.mode == "precision"
    assert result.task_id == "task-1"
    assert result.zip_bytes == zip_bytes
    assert sleeps == [1.0]

    # Submit request carried Bearer token and expected JSON payload
    assert submit_route.called
    submit_req = submit_route.calls.last.request
    assert submit_req.headers["authorization"] == "Bearer my-secret-token"
    sent_payload = json.loads(submit_req.content)
    assert sent_payload["files"] == [{"name": "invoice.pdf", "is_ocr": True}]
    assert sent_payload["model_version"] == "vlm"

    # OSS PUT MUST NOT carry Authorization or Content-Type headers
    assert upload_route.called
    put_req = upload_route.calls.last.request
    assert "authorization" not in put_req.headers
    assert "content-type" not in put_req.headers
    assert put_req.content == pdf_bytes

    assert poll_route.call_count == 2
    assert download_route.called
    assert "authorization" not in download_route.calls.last.request.headers


@respx.mock
def test_flash_happy_path_token_free(tmp_path: Path) -> None:
    pdf_path = tmp_path / "scan.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 scan")

    presigned_put = "https://oss.example.com/flash/scan.pdf?Signature=ABC"
    md_url = "https://oss.example.com/flash/scan.md?Signature=DEF"

    submit_route = respx.post("https://mineru.net/api/v1/agent/parse/file").mock(
        return_value=httpx.Response(
            200,
            json={"code": 0, "data": {"task_id": "flash-9", "file_url": presigned_put}},
        ),
    )
    respx.put(presigned_put).mock(return_value=httpx.Response(200))
    respx.get("https://mineru.net/api/v1/agent/parse/flash-9").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"task_id": "flash-9", "state": "done", "markdown_url": md_url},
            },
        ),
    )
    respx.get(md_url).mock(return_value=httpx.Response(200, text="# Flash Title\nHello"))

    cfg = MineruCloudConfig(token="", mode="auto")
    with MineruCloudClient(cfg, sleep_fn=lambda _: None) as client:
        result = client.extract(pdf_path, is_ocr=True, file_size_bytes=13, page_count=1)

    assert result.mode == "flash"
    assert result.task_id == "flash-9"
    assert result.markdown == "# Flash Title\nHello"
    assert result.zip_bytes is None
    assert "authorization" not in submit_route.calls.last.request.headers


@respx.mock
def test_auto_mode_quota_exceeded_falls_back_to_flash(tmp_path: Path) -> None:
    pdf_path = tmp_path / "small.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 small")

    respx.post("https://mineru.net/api/v4/file-urls/batch").mock(
        return_value=httpx.Response(
            200,
            json={"code": -60018, "msg": "daily quota exceeded", "trace_id": "t-quota"},
        ),
    )
    respx.post("https://mineru.net/api/v1/agent/parse/file").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"task_id": "flash-fb", "file_url": "https://oss.example.com/put"},
            },
        ),
    )
    respx.put("https://oss.example.com/put").mock(return_value=httpx.Response(200))
    respx.get("https://mineru.net/api/v1/agent/parse/flash-fb").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "task_id": "flash-fb",
                    "state": "done",
                    "markdown_url": "https://oss.example.com/out.md",
                },
            },
        ),
    )
    respx.get("https://oss.example.com/out.md").mock(
        return_value=httpx.Response(200, text="Recovered via Flash"),
    )

    cfg = MineruCloudConfig(token="tok", mode="auto", quota_fallback_to_flash=True)
    with MineruCloudClient(cfg, sleep_fn=lambda _: None) as client:
        result = client.extract(pdf_path, is_ocr=False, file_size_bytes=1024, page_count=5)

    assert result.mode == "flash"
    assert result.markdown == "Recovered via Flash"


@respx.mock
def test_auto_mode_quota_exceeded_does_not_fallback_when_over_flash_limits(tmp_path: Path) -> None:
    pdf_path = tmp_path / "large.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 large")

    respx.post("https://mineru.net/api/v4/file-urls/batch").mock(
        return_value=httpx.Response(
            200,
            json={"code": -60018, "msg": "daily quota exceeded", "trace_id": "t-quota"},
        ),
    )

    cfg = MineruCloudConfig(token="tok", mode="auto", quota_fallback_to_flash=True)
    with (
        MineruCloudClient(cfg, sleep_fn=lambda _: None) as client,
        pytest.raises(MineruQuotaExceededError),
    ):
        client.extract(pdf_path, is_ocr=False, file_size_bytes=1024, page_count=50)


@respx.mock
def test_flash_429_retries_then_succeeds(tmp_path: Path) -> None:
    pdf_path = tmp_path / "retry.pdf"
    pdf_path.write_bytes(b"%PDF-1.4")

    submit_route = respx.post("https://mineru.net/api/v1/agent/parse/file").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "3"}),
            httpx.Response(
                200,
                json={"code": 0, "data": {"task_id": "f1", "file_url": "https://oss.example.com/u"}},
            ),
        ],
    )
    respx.put("https://oss.example.com/u").mock(return_value=httpx.Response(200))
    respx.get("https://mineru.net/api/v1/agent/parse/f1").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"task_id": "f1", "state": "done", "markdown_url": "https://oss.example.com/m"},
            },
        ),
    )
    respx.get("https://oss.example.com/m").mock(return_value=httpx.Response(200, text="ok"))

    sleeps: list[float] = []
    cfg = MineruCloudConfig(mode="flash", max_retries=2)
    with MineruCloudClient(cfg, sleep_fn=sleeps.append) as client:
        res = client.extract(pdf_path, is_ocr=False)

    assert res.markdown == "ok"
    assert submit_route.call_count == 2
    assert sleeps == [3.0]


@respx.mock
def test_flash_429_exhausted_raises_rate_limit_error(tmp_path: Path) -> None:
    pdf_path = tmp_path / "limited.pdf"
    pdf_path.write_bytes(b"%PDF-1.4")

    respx.post("https://mineru.net/api/v1/agent/parse/file").mock(return_value=httpx.Response(429))

    sleeps: list[float] = []
    cfg = MineruCloudConfig(mode="flash", max_retries=2)
    with (
        MineruCloudClient(cfg, sleep_fn=sleeps.append) as client,
        pytest.raises(MineruRateLimitError) as exc_info,
    ):
        client.extract(pdf_path, is_ocr=False)

    assert exc_info.value.code == "HTTP_429"
    assert len(sleeps) == 2
    assert "mineru.net/apiManage/token" in str(exc_info.value)


@respx.mock
def test_auth_error_never_retries(tmp_path: Path) -> None:
    pdf_path = tmp_path / "doc.pdf"
    pdf_path.write_bytes(b"%PDF-1.4")

    route = respx.post("https://mineru.net/api/v4/file-urls/batch").mock(
        return_value=httpx.Response(
            200,
            json={"code": "A0211", "msg": "token expired", "trace_id": "t-auth"},
        ),
    )

    cfg = MineruCloudConfig(token="expired", mode="precision", max_retries=3)
    with (
        MineruCloudClient(cfg, sleep_fn=lambda _: None) as client,
        pytest.raises(MineruAuthError) as exc_info,
    ):
        client.extract(pdf_path, is_ocr=False)

    assert route.call_count == 1
    assert exc_info.value.code == "A0211"
    assert "t-auth" in str(exc_info.value)


@respx.mock
def test_presigned_upload_403_sanitizes_signature_from_error(tmp_path: Path) -> None:
    pdf_path = tmp_path / "doc.pdf"
    pdf_path.write_bytes(b"%PDF-1.4")

    signed_url = "https://oss.example.com/bucket/doc.pdf?OSSAccessKeyId=ID&Signature=DO_NOT_LEAK"
    respx.post("https://mineru.net/api/v4/file-urls/batch").mock(
        return_value=httpx.Response(
            200,
            json={"code": 0, "data": {"batch_id": "b1", "file_urls": [signed_url]}},
        ),
    )
    respx.put(signed_url).mock(return_value=httpx.Response(403))

    cfg = MineruCloudConfig(token="tok", mode="precision", max_retries=0)
    with (
        MineruCloudClient(cfg, sleep_fn=lambda _: None) as client,
        pytest.raises(MineruNetworkError) as exc_info,
    ):
        client.extract(pdf_path, is_ocr=False)

    msg = str(exc_info.value)
    assert exc_info.value.code == "UPLOAD_403"
    assert "https://oss.example.com/bucket/doc.pdf" in msg
    assert "DO_NOT_LEAK" not in msg


@respx.mock
def test_polling_timeout_reports_progress(tmp_path: Path) -> None:
    pdf_path = tmp_path / "slow.pdf"
    pdf_path.write_bytes(b"%PDF-1.4")

    respx.post("https://mineru.net/api/v4/file-urls/batch").mock(
        return_value=httpx.Response(
            200,
            json={"code": 0, "data": {"batch_id": "b-slow", "file_urls": ["https://oss.example.com/p"]}},
        ),
    )
    respx.put("https://oss.example.com/p").mock(return_value=httpx.Response(200))
    respx.get("https://mineru.net/api/v4/extract-results/batch/b-slow").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "extract_result": [
                        {
                            "task_id": "t-slow",
                            "state": "running",
                            "extract_progress": {"extracted_pages": 7, "total_pages": 30},
                        },
                    ],
                },
            },
        ),
    )

    clock = {"now": 0.0}

    def fake_monotonic() -> float:
        return clock["now"]

    def fake_sleep(dt: float) -> None:
        clock["now"] += dt

    cfg = MineruCloudConfig(token="tok", mode="precision", timeout=10.0, poll_interval=4.0)
    with (
        MineruCloudClient(cfg, sleep_fn=fake_sleep, monotonic_fn=fake_monotonic) as client,
        pytest.raises(MineruTimeoutError) as exc_info,
    ):
        client.extract(pdf_path, is_ocr=True)

    assert "b-slow" in str(exc_info.value)
    assert "7/30 pages" in str(exc_info.value)


@respx.mock
def test_remote_task_failed_maps_err_code(tmp_path: Path) -> None:
    pdf_path = tmp_path / "bad.pdf"
    pdf_path.write_bytes(b"%PDF-1.4")

    respx.post("https://mineru.net/api/v4/file-urls/batch").mock(
        return_value=httpx.Response(
            200,
            json={"code": 0, "data": {"batch_id": "b-fail", "file_urls": ["https://oss.example.com/p"]}},
        ),
    )
    respx.put("https://oss.example.com/p").mock(return_value=httpx.Response(200))
    respx.get("https://mineru.net/api/v4/extract-results/batch/b-fail").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "extract_result": [
                        {
                            "task_id": "t-fail",
                            "state": "failed",
                            "err_code": "-60010",
                            "err_msg": "corrupted page stream",
                        },
                    ],
                },
            },
        ),
    )

    cfg = MineruCloudConfig(token="tok", mode="precision")
    with (
        MineruCloudClient(cfg, sleep_fn=lambda _: None) as client,
        pytest.raises(MineruExtractFailedError) as exc_info,
    ):
        client.extract(pdf_path, is_ocr=True)

    assert exc_info.value.code == "-60010"
    assert "corrupted page stream" in str(exc_info.value)


@respx.mock
def test_precision_batch_two_chunks_and_403_download_url_refresh(tmp_path: Path) -> None:
    p1 = tmp_path / "part1.pdf"
    p2 = tmp_path / "part2.pdf"
    p1.write_bytes(b"%PDF-1.4 part1")
    p2.write_bytes(b"%PDF-1.4 part2")

    z1 = make_precision_zip(markdown="Chunk 1 text")
    z2 = make_precision_zip(markdown="Chunk 2 text")

    respx.post("https://mineru.net/api/v4/file-urls/batch").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "batch_id": "b-multi",
                    "file_urls": [
                        "https://oss.example.com/u1",
                        "https://oss.example.com/u2",
                    ],
                },
            },
        ),
    )
    respx.put("https://oss.example.com/u1").mock(return_value=httpx.Response(200))
    respx.put("https://oss.example.com/u2").mock(return_value=httpx.Response(200))

    # First poll returns expired URL for part 2; refresh poll returns fresh URL
    respx.get("https://mineru.net/api/v4/extract-results/batch/b-multi").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "extract_result": [
                            {
                                "task_id": "t2",
                                "file_name": "doc_p2.pdf",
                                "state": "done",
                                "full_zip_url": "https://oss.example.com/z2_expired",
                            },
                            {
                                "task_id": "t1",
                                "file_name": "doc_p1.pdf",
                                "state": "done",
                                "full_zip_url": "https://oss.example.com/z1",
                            },
                        ],
                    },
                },
            ),
            httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "extract_result": [
                            {
                                "task_id": "t2",
                                "file_name": "doc_p2.pdf",
                                "state": "done",
                                "full_zip_url": "https://oss.example.com/z2_fresh",
                            },
                            {
                                "task_id": "t1",
                                "file_name": "doc_p1.pdf",
                                "state": "done",
                                "full_zip_url": "https://oss.example.com/z1",
                            },
                        ],
                    },
                },
            ),
        ],
    )
    respx.get("https://oss.example.com/z1").mock(return_value=httpx.Response(200, content=z1))
    respx.get("https://oss.example.com/z2_expired").mock(return_value=httpx.Response(403))
    respx.get("https://oss.example.com/z2_fresh").mock(return_value=httpx.Response(200, content=z2))

    cfg = MineruCloudConfig(token="tok", mode="precision")
    with MineruCloudClient(cfg, sleep_fn=lambda _: None) as client:
        results = client.extract_precision_batch(
            [p1, p2],
            is_ocr=True,
            upload_names=["doc_p1.pdf", "doc_p2.pdf"],
        )

    # Results must be reordered to match input order despite out-of-order API response
    assert len(results) == 2
    assert results[0].task_id == "t1" and results[0].zip_bytes == z1
    assert results[1].task_id == "t2" and results[1].zip_bytes == z2


@respx.mock
def test_precision_model_version_override_maps_hybrid_and_pipeline(
    tmp_path: Path,
) -> None:
    import json

    pdf_path = tmp_path / "native.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n%%EOF\n")
    z = make_precision_zip(markdown="Clean Pipeline Text")

    captured_models: list[str] = []

    def _submit_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_models.append(body["model_version"])
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"batch_id": "b-mod", "file_urls": ["https://oss.example.com/u"]},
            },
        )

    respx.post("https://mineru.net/api/v4/file-urls/batch").mock(side_effect=_submit_handler)
    respx.put("https://oss.example.com/u").mock(return_value=httpx.Response(200))
    respx.get("https://mineru.net/api/v4/extract-results/batch/b-mod").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "extract_result": [
                        {
                            "task_id": "t-m",
                            "file_name": "native.pdf",
                            "state": "done",
                            "full_zip_url": "https://oss.example.com/z",
                        },
                    ],
                },
            },
        ),
    )
    respx.get("https://oss.example.com/z").mock(return_value=httpx.Response(200, content=z))

    cfg = MineruCloudConfig(token="tok", mode="precision", model="hybrid")
    with MineruCloudClient(cfg, sleep_fn=lambda _: None) as client:
        # Default fallback for hybrid when no override given -> "vlm" (never "hybrid")
        client.extract_precision(pdf_path, is_ocr=True)
        # Explicit override -> "pipeline"
        client.extract_precision(pdf_path, is_ocr=False, model_version="pipeline")

    assert captured_models == ["vlm", "pipeline"]
