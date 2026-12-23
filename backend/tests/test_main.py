import asyncio
import json
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.config import HOST, MAX_VIDEO_DURATION_SECONDS
from app.downloader import DownloadRefused
from app.jobs import JobStore
from app.main import ALLOWED_ORIGINS, check_environment, check_port_free, create_app
from app.schemas import InfoResponse, QualityOption

BASE = "http://127.0.0.1:8000"
OK = "https://youtu.be/aqz-KE-bpKQ"
CLEAN = "https://www.youtube.com/watch?v=aqz-KE-bpKQ"


class FakeClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_store(tmp_path: Path, clock: FakeClock | None = None) -> JobStore:
    return JobStore(
        downloads_dir=tmp_path,
        max_concurrent=1,
        timeout_seconds=100,
        ttl_seconds=10,
        clock=clock or FakeClock(),
    )


def make_app(store: JobStore, **overrides):
    return create_app(job_store=store, run_checks=False, **overrides)


def make_fake_info():
    info_calls: list[str] = []

    def fake_info(url: str) -> InfoResponse:
        info_calls.append(url)
        if "refuse" in url:
            raise DownloadRefused("Live streams and premieres are not supported.")
        return InfoResponse(
            title="T",
            thumbnail_url=None,
            duration_seconds=60,
            qualities=[
                QualityOption(height=360, label="360p", estimated_size_bytes=1000)
            ],
        )

    return fake_info, info_calls


def make_fake_runner():
    runner_calls: list[tuple[str, str, int, int | None, int | None]] = []

    def fake_runner(
        store: JobStore,
        job_id: str,
        url: str,
        height: int,
        *,
        start_seconds: int | None = None,
        end_seconds: int | None = None,
    ) -> None:
        runner_calls.append((job_id, url, height, start_seconds, end_seconds))

    return fake_runner, runner_calls


def read_sse_lines(client: TestClient, url: str) -> tuple[int, dict[str, str], list[str]]:
    with client.stream("GET", url) as response:
        lines = [line for line in response.iter_lines() if line]
        return response.status_code, dict(response.headers), lines


# Startup and environment


@pytest.mark.parametrize("missing", ["ffmpeg", "ffprobe", "node"])
def test_check_environment(missing: str) -> None:
    check_environment(which=lambda name: f"/bin/{name}")

    with pytest.raises(RuntimeError) as one_missing:
        check_environment(
            which=lambda name: None if name == missing else f"/bin/{name}"
        )
    assert missing in str(one_missing.value)

    with pytest.raises(RuntimeError) as all_missing:
        check_environment(which=lambda name: None)
    assert len(str(all_missing.value).splitlines()) == 3


def test_check_port_free() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]

        with pytest.raises(RuntimeError) as exc_info:
            check_port_free("127.0.0.1", port)
        assert str(port) in str(exc_info.value)
    finally:
        sock.close()

    assert check_port_free("127.0.0.1", port) is None


def test_startup_clears_downloads_except_gitkeep(tmp_path: Path) -> None:
    (tmp_path / ".gitkeep").write_bytes(b"")
    (tmp_path / "junk.txt").write_bytes(b"x")
    (tmp_path / "oldjob").mkdir()

    application = make_app(make_store(tmp_path))
    with TestClient(application, base_url=BASE):
        pass

    assert sorted(p.name for p in tmp_path.iterdir()) == [".gitkeep"]


def test_run_checks_controls_environment_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[bool] = []

    def fake_check() -> None:
        calls.append(True)
        raise RuntimeError("missing")

    monkeypatch.setattr(main_module, "check_environment", fake_check)
    store = make_store(tmp_path)

    checked_app = create_app(job_store=store, run_checks=True)
    with pytest.raises(RuntimeError, match="missing"):
        with TestClient(checked_app, base_url=BASE):
            pass
    assert len(calls) == 1

    calls.clear()
    unchecked_app = make_app(store)
    with TestClient(unchecked_app, base_url=BASE):
        pass
    assert calls == []


def test_cleanup_loop_removes_expired_jobs(tmp_path: Path) -> None:
    clock = FakeClock(0.0)
    store = make_store(tmp_path, clock=clock)
    job_id = store.create_job()
    out_file = store.job_dir(job_id) / "v.mkv"
    out_file.write_bytes(b"hello")
    store.finish(job_id, out_file, "v.mkv")
    clock.now = 11.0

    with pytest.raises(TimeoutError):
        asyncio.run(
            asyncio.wait_for(
                main_module._cleanup_loop(store, interval=0.01),
                timeout=0.3,
            )
        )

    assert store.get_progress(job_id) is None
    assert not (tmp_path / job_id).exists()


def test_cleanup_loop_survives_exception() -> None:
    class FailingStore:
        def __init__(self) -> None:
            self.calls = 0

        def cleanup_expired(self) -> int:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("boom")
            return 0

    fake_store = FailingStore()
    with pytest.raises(TimeoutError):
        asyncio.run(
            asyncio.wait_for(
                main_module._cleanup_loop(fake_store, interval=0.01),
                timeout=0.3,
            )
        )

    assert fake_store.calls >= 2


def test_cli_startup_refuses_cleanly_when_programs_missing() -> None:
    if shutil.which("ffmpeg", path="/usr/bin:/bin") is not None:
        pytest.skip("ffmpeg is available in /usr/bin:/bin")

    backend_dir = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-m", "app.main"],
        cwd=backend_dir,
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1
    assert "Required program 'ffmpeg'" in result.stderr
    assert "Traceback" not in result.stdout
    assert "Traceback" not in result.stderr


def test_host_and_main_security_policy() -> None:
    assert HOST == "127.0.0.1"
    main_source = Path(main_module.__file__).read_text(encoding="utf-8")
    for forbidden in ("CORSMiddleware", "0.0.0.0", "workers", "reload"):
        assert forbidden not in main_source


# Host check and hidden pages


@pytest.mark.parametrize(
    ("base_url", "expected_status"),
    [
        ("http://127.0.0.1:8000", 404),
        ("http://localhost:8000", 404),
        ("http://evil.com", 400),
        ("http://127.0.0.1.evil.com", 400),
        ("http://localhost.evil.com", 400),
    ],
)
def test_trusted_host_and_hidden_docs(
    tmp_path: Path, base_url: str, expected_status: int
) -> None:
    application = make_app(make_store(tmp_path))
    with TestClient(application, base_url=base_url) as c:
        assert c.get("/nope").status_code == expected_status
        for doc_path in ("/docs", "/redoc", "/openapi.json"):
            status = c.get(doc_path).status_code
            assert status == expected_status
            assert status != 200


# POST /api/info


def test_post_info_success_and_allowed_origins(tmp_path: Path) -> None:
    fake_info, info_calls = make_fake_info()
    application = make_app(make_store(tmp_path), info_fetcher=fake_info)

    with TestClient(application, base_url=BASE) as c:
        response = c.post("/api/info", json={"url": OK})
        assert response.status_code == 200
        body = response.json()
        assert body["title"] == "T"
        assert body["duration_seconds"] == 60
        assert [q["label"] for q in body["qualities"]] == ["360p"]
        assert info_calls == [OK]

        for origin in ALLOWED_ORIGINS:
            origin_response = c.post(
                "/api/info", json={"url": OK}, headers={"Origin": origin}
            )
            assert origin_response.status_code == 200


def test_post_info_refusal_returns_400(tmp_path: Path) -> None:
    fake_info, _ = make_fake_info()
    application = make_app(make_store(tmp_path), info_fetcher=fake_info)

    with TestClient(application, base_url=BASE) as c:
        response = c.post("/api/info", json={"url": "https://youtu.be/refuse"})
        assert response.status_code == 400
        assert response.json() == {
            "detail": "Live streams and premieres are not supported."
        }


@pytest.mark.parametrize(
    "request_kwargs",
    [
        {"json": {}},
        {"json": {"url": ""}},
        {"json": {"url": "x", "extra": 1}},
        {"json": {"url": "u" * 2049}},
        {"content": b"not json", "headers": {"content-type": "application/json"}},
    ],
)
def test_post_info_invalid_body_returns_422(
    tmp_path: Path, request_kwargs: dict
) -> None:
    fake_info, info_calls = make_fake_info()
    application = make_app(make_store(tmp_path), info_fetcher=fake_info)

    with TestClient(application, base_url=BASE) as c:
        response = c.post("/api/info", **request_kwargs)
        assert response.status_code == 422
    assert info_calls == []


@pytest.mark.parametrize(
    "bad_origin",
    [
        "https://evil.com",
        "null",
        "http://127.0.0.1:9999",
        "http://127.0.0.1",
        "http://localhost:8000.evil.com",
    ],
)
def test_post_info_bad_origin_returns_403_and_get_returns_405(
    tmp_path: Path, bad_origin: str
) -> None:
    fake_info, info_calls = make_fake_info()
    application = make_app(make_store(tmp_path), info_fetcher=fake_info)

    with TestClient(application, base_url=BASE) as c:
        response = c.post(
            "/api/info", json={"url": OK}, headers={"Origin": bad_origin}
        )
        assert response.status_code == 403
        assert response.json() == {"detail": "Request origin is not allowed."}
        assert c.get("/api/info").status_code == 405
    assert info_calls == []


# POST /api/jobs


def test_post_jobs_success_normalizes_url_and_starts_runner(tmp_path: Path) -> None:
    fake_runner, runner_calls = make_fake_runner()
    application = make_app(make_store(tmp_path), download_runner=fake_runner)

    with TestClient(application, base_url=BASE) as c:
        response = c.post(
            "/api/jobs",
            json={
                "url": "https://m.youtube.com/watch?v=aqz-KE-bpKQ&list=abc&x=1",
                "height": 360,
            },
        )
        assert response.status_code == 202
        job_id = response.json()["job_id"]
        assert len(job_id) == 32
        assert runner_calls == [(job_id, CLEAN, 360, None, None)]
        assert (tmp_path / job_id).is_dir()


@pytest.mark.parametrize("height", [144, 2160])
def test_post_jobs_boundary_heights_accepted(tmp_path: Path, height: int) -> None:
    fake_runner, runner_calls = make_fake_runner()
    application = make_app(make_store(tmp_path), download_runner=fake_runner)

    with TestClient(application, base_url=BASE) as c:
        response = c.post("/api/jobs", json={"url": OK, "height": height})
        assert response.status_code == 202
        job_id = response.json()["job_id"]
        assert runner_calls == [(job_id, CLEAN, height, None, None)]


@pytest.mark.parametrize(
    "bad_height", [0, -1, 143, 2161, 5000, None, "abc", 360.5]
)
def test_post_jobs_invalid_height_returns_422(
    tmp_path: Path, bad_height: object
) -> None:
    fake_runner, runner_calls = make_fake_runner()
    application = make_app(make_store(tmp_path), download_runner=fake_runner)

    with TestClient(application, base_url=BASE) as c:
        response = c.post("/api/jobs", json={"url": OK, "height": bad_height})
        assert response.status_code == 422
    assert list(tmp_path.iterdir()) == []
    assert runner_calls == []


def test_post_jobs_check_order_validates_url_before_concurrency(tmp_path: Path) -> None:
    fake_runner, runner_calls = make_fake_runner()
    application = make_app(make_store(tmp_path), download_runner=fake_runner)

    with TestClient(application, base_url=BASE) as c:
        first = c.post("/api/jobs", json={"url": OK, "height": 360})
        assert first.status_code == 202
        assert len(runner_calls) == 1

        second = c.post("/api/jobs", json={"url": OK, "height": 360})
        assert second.status_code == 409
        assert second.json() == {"detail": "Another download is already running."}
        assert len(runner_calls) == 1

        bad = c.post(
            "/api/jobs",
            json={"url": "https://evil.com/watch?v=aqz-KE-bpKQ", "height": 360},
        )
        assert bad.status_code == 400
        assert bad.json() == {"detail": "URL host is not an allowed YouTube domain."}
        assert len(runner_calls) == 1


def test_post_jobs_succeeds_after_previous_job_fails(tmp_path: Path) -> None:
    fake_runner, runner_calls = make_fake_runner()
    store = make_store(tmp_path)
    application = make_app(store, download_runner=fake_runner)

    with TestClient(application, base_url=BASE) as c:
        first = c.post("/api/jobs", json={"url": OK, "height": 360})
        assert first.status_code == 202
        first_id = first.json()["job_id"]

        store.fail(first_id, "x")

        second = c.post("/api/jobs", json={"url": OK, "height": 360})
        assert second.status_code == 202
        assert len(runner_calls) == 2


@pytest.mark.parametrize("bad_origin", ["https://evil.com", "null"])
def test_post_jobs_bad_origin_returns_403(tmp_path: Path, bad_origin: str) -> None:
    fake_runner, runner_calls = make_fake_runner()
    application = make_app(make_store(tmp_path), download_runner=fake_runner)

    with TestClient(application, base_url=BASE) as c:
        response = c.post(
            "/api/jobs",
            json={"url": OK, "height": 360},
            headers={"Origin": bad_origin},
        )
        assert response.status_code == 403
    assert list(tmp_path.iterdir()) == []
    assert runner_calls == []


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://www.youtube.com/watch?v=aqz-KE-bpKQ",
        "https://youtube.com@evil.com/watch?v=aqz-KE-bpKQ",
        "https://www.youtube.com/playlist?list=PLabcdefghij",
        "javascript:alert(1)",
    ],
)
def test_post_jobs_invalid_url_returns_400(tmp_path: Path, bad_url: str) -> None:
    fake_runner, runner_calls = make_fake_runner()
    application = make_app(make_store(tmp_path), download_runner=fake_runner)

    with TestClient(application, base_url=BASE) as c:
        response = c.post("/api/jobs", json={"url": bad_url, "height": 360})
        assert response.status_code == 400
    assert list(tmp_path.iterdir()) == []
    assert runner_calls == []


# Check that optional start and end times are forwarded to the runner when valid.
@pytest.mark.parametrize(
    ("extra_fields", "expected_start", "expected_end"),
    [
        ({}, None, None),
        ({"start_seconds": 10, "end_seconds": 40}, 10, 40),
        ({"end_seconds": 40}, None, 40),
        ({"start_seconds": 10}, 10, None),
        (
            {"start_seconds": 0, "end_seconds": MAX_VIDEO_DURATION_SECONDS},
            0,
            MAX_VIDEO_DURATION_SECONDS,
        ),
    ],
)
def test_post_jobs_valid_time_ranges(
    tmp_path: Path,
    extra_fields: dict,
    expected_start: int | None,
    expected_end: int | None,
) -> None:
    fake_runner, runner_calls = make_fake_runner()
    application = make_app(make_store(tmp_path), download_runner=fake_runner)

    with TestClient(application, base_url=BASE) as c:
        response = c.post(
            "/api/jobs", json={"url": OK, "height": 360, **extra_fields}
        )
        assert response.status_code == 202
        job_id = response.json()["job_id"]
        assert runner_calls == [(job_id, CLEAN, 360, expected_start, expected_end)]


# Check that invalid time values and out-of-order ranges return 422 without starting a job.
@pytest.mark.parametrize(
    ("extra_fields", "expected_message"),
    [
        ({"start_seconds": -1}, None),
        ({"end_seconds": -1}, None),
        ({"start_seconds": 30, "end_seconds": 30}, "The start time must be before the end time."),
        ({"start_seconds": 0, "end_seconds": 0}, "The start time must be before the end time."),
        ({"start_seconds": 40, "end_seconds": 10}, "The start time must be before the end time."),
        ({"start_seconds": "abc"}, None),
        ({"end_seconds": "abc"}, None),
        ({"start_seconds": MAX_VIDEO_DURATION_SECONDS + 1}, None),
        ({"end_seconds": MAX_VIDEO_DURATION_SECONDS + 1}, None),
    ],
)
def test_post_jobs_invalid_time_ranges_return_422(
    tmp_path: Path, extra_fields: dict, expected_message: str | None
) -> None:
    fake_runner, runner_calls = make_fake_runner()
    application = make_app(make_store(tmp_path), download_runner=fake_runner)

    with TestClient(application, base_url=BASE) as c:
        response = c.post(
            "/api/jobs", json={"url": OK, "height": 360, **extra_fields}
        )
        assert response.status_code == 422
        if expected_message is not None:
            messages = [err["msg"] for err in response.json()["detail"]]
            assert any(expected_message in msg for msg in messages)
    assert list(tmp_path.iterdir()) == []
    assert runner_calls == []


# Progress stream


def test_events_stream_finished_and_failed_jobs(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    application = make_app(store)

    with TestClient(application, base_url=BASE) as c:
        finished_id = store.create_job()
        finished_file = store.job_dir(finished_id) / "v.mkv"
        finished_file.write_bytes(b"hello")
        store.finish(finished_id, finished_file, "v.mkv")

        status, headers, lines = read_sse_lines(c, f"/api/jobs/{finished_id}/events")
        assert status == 200
        assert headers["content-type"].startswith("text/event-stream")
        assert headers["cache-control"] == "no-store"
        data_lines = [line for line in lines if line.startswith("data: ")]
        assert len(data_lines) == 1
        payload = json.loads(data_lines[0][len("data: ") :])
        assert payload["status"] == "finished"
        assert payload["percent"] == 100.0
        assert payload["filename"] == "v.mkv"

        failed_id = store.create_job()
        store.fail(failed_id, "boom")

        _, _, failed_lines = read_sse_lines(c, f"/api/jobs/{failed_id}/events")
        failed_data = [line for line in failed_lines if line.startswith("data: ")]
        assert len(failed_data) == 1
        failed_payload = json.loads(failed_data[0][len("data: ") :])
        assert failed_payload["status"] == "failed"
        assert failed_payload["message"] == "boom"


@pytest.mark.parametrize("bad_id", ["a" * 32, "not-an-id", "A" * 32, "0" * 31])
def test_events_missing_or_invalid_job_returns_404(
    tmp_path: Path, bad_id: str
) -> None:
    application = make_app(make_store(tmp_path))
    with TestClient(application, base_url=BASE) as c:
        assert c.get(f"/api/jobs/{bad_id}/events").status_code == 404


def test_events_times_out_active_job(tmp_path: Path) -> None:
    clock = FakeClock(0.0)
    store = make_store(tmp_path, clock=clock)
    application = make_app(store)

    with TestClient(application, base_url=BASE) as c:
        job_id = store.create_job()
        clock.now = 101.0

        _, _, lines = read_sse_lines(c, f"/api/jobs/{job_id}/events")
        data_lines = [line for line in lines if line.startswith("data: ")]
        assert len(data_lines) == 1
        payload = json.loads(data_lines[0][len("data: ") :])
        assert payload["status"] == "failed"
        assert payload["message"] == "The download took too long and was stopped."
        assert not store.job_dir(job_id).exists()


def test_events_streams_live_updates_and_keepalive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_module, "EVENT_POLL_SECONDS", 0.001)
    monkeypatch.setattr(main_module, "KEEPALIVE_AFTER_TICKS", 2)

    store = make_store(tmp_path)
    application = make_app(store)

    with TestClient(application, base_url=BASE) as c:
        job_id = store.create_job()

        def update_job() -> None:
            time.sleep(0.1)
            store.update_progress(job_id, "downloading", 30.0)
            time.sleep(0.1)
            store.update_progress(job_id, "merging", 99.0, "Merging video and audio...")
            time.sleep(0.1)
            out_file = store.job_dir(job_id) / "v.mkv"
            out_file.write_bytes(b"hello")
            store.finish(job_id, out_file, "v.mkv")

        worker = threading.Thread(target=update_job)
        worker.start()
        try:
            _, _, lines = read_sse_lines(c, f"/api/jobs/{job_id}/events")
        finally:
            worker.join(timeout=5)

    assert any(line.startswith(": keep-alive") for line in lines)
    events = [
        json.loads(line[len("data: ") :])
        for line in lines
        if line.startswith("data: ")
    ]
    assert [e["status"] for e in events] == [
        "queued",
        "downloading",
        "merging",
        "finished",
    ]
    assert events[-1]["percent"] == 100.0


# File download


def test_file_download_returns_bytes_headers_and_allows_cross_origin_get(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    application = make_app(store)

    with TestClient(application, base_url=BASE) as c:
        job_id = store.create_job()
        out_file = store.job_dir(job_id) / "v.mkv"
        out_file.write_bytes(b"hello")
        store.finish(job_id, out_file, "v.mkv")

        response = c.get(f"/api/jobs/{job_id}/file")
        assert response.status_code == 200
        assert response.content == b"hello"
        assert response.headers["content-type"] == "video/x-matroska"
        assert 'attachment; filename="v.mkv"' in response.headers["content-disposition"]
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["cache-control"] == "no-store"

        cross_origin = c.get(
            f"/api/jobs/{job_id}/file", headers={"Origin": "https://evil.com"}
        )
        assert cross_origin.status_code == 200


@pytest.mark.parametrize(
    ("extension", "expected_type"),
    [
        (".mp4", "video/mp4"),
        (".webm", "video/webm"),
        (".bin", "application/octet-stream"),
    ],
)
def test_file_download_media_types(
    tmp_path: Path, extension: str, expected_type: str
) -> None:
    store = make_store(tmp_path)
    application = make_app(store)

    with TestClient(application, base_url=BASE) as c:
        job_id = store.create_job()
        filename = f"{job_id}{extension}"
        out_file = store.job_dir(job_id) / filename
        out_file.write_bytes(b"bytes")
        store.finish(job_id, out_file, filename)

        response = c.get(f"/api/jobs/{job_id}/file")
        assert response.status_code == 200
        assert response.headers["content-type"] == expected_type


def test_file_download_telugu_filename_encoding(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    application = make_app(store)
    telugu_name = "తెలుగు వీడియో.mkv"

    with TestClient(application, base_url=BASE) as c:
        job_id = store.create_job()
        out_file = store.job_dir(job_id) / "v.mkv"
        out_file.write_bytes(b"hello")
        store.finish(job_id, out_file, telugu_name)

        response = c.get(f"/api/jobs/{job_id}/file")
        assert response.status_code == 200
        disposition = response.headers["content-disposition"]
        prefix = "filename*=utf-8''"
        assert prefix in disposition
        encoded = disposition.split(prefix, 1)[1].split(";", 1)[0]
        assert unquote(encoded) == telugu_name


def test_file_download_returns_404_when_unavailable(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    application = make_app(store)

    with TestClient(application, base_url=BASE) as c:
        deleted_id = store.create_job()
        deleted_file = store.job_dir(deleted_id) / "v.mkv"
        deleted_file.write_bytes(b"hello")
        store.finish(deleted_id, deleted_file, "v.mkv")
        deleted_file.unlink()

        failed_id = store.create_job()
        store.fail(failed_id, "boom")

        queued_id = store.create_job()

        for target in (queued_id, failed_id, "a" * 32, "not-an-id", deleted_id):
            assert c.get(f"/api/jobs/{target}/file").status_code == 404


# Web page


def test_web_page_and_static_assets(tmp_path: Path) -> None:
    application = make_app(make_store(tmp_path))
    with TestClient(application, base_url=BASE) as c:
        page = c.get("/")
        assert page.status_code == 200
        assert page.headers["content-type"] == "text/html; charset=utf-8"
        assert page.headers["x-frame-options"] == "DENY"
        assert page.headers["x-content-type-options"] == "nosniff"
        assert page.headers["referrer-policy"] == "no-referrer"
        assert page.headers["cache-control"] == "no-store"

        assert c.get("/static/app.js").status_code == 200
        assert c.get("/static/styles.css").status_code == 200


@pytest.mark.parametrize(
    "path",
    [
        "/static/nope.js",
        "/static/",
        "/static/..%2f..%2fbackend%2fapp%2fconfig.py",
        "/static/%2e%2e/%2e%2e/backend/app/config.py",
        "/index.html",
        "/app/config.py",
    ],
)
def test_web_page_disallowed_paths_and_post_root(
    tmp_path: Path, path: str
) -> None:
    application = make_app(make_store(tmp_path))
    with TestClient(application, base_url=BASE) as c:
        assert c.get(path).status_code == 404
        assert c.post("/").status_code == 405


# Check that GET / returns every required directive in Content-Security-Policy.
def test_web_page_csp_directives(tmp_path: Path) -> None:
    expected_directives = (
        "default-src 'self'",
        "img-src 'self' https://*.ytimg.com",
        "script-src 'self'",
        "style-src 'self'",
        "connect-src 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        "form-action 'self'",
    )
    application = make_app(make_store(tmp_path))
    with TestClient(application, base_url=BASE) as c:
        page = c.get("/")
        assert page.status_code == 200
        csp = page.headers["content-security-policy"]
        directives = [part.strip() for part in csp.split(";")]
        for piece in expected_directives:
            assert piece in csp
            assert piece in directives


# Check that GET / Content-Security-Policy forbids unsafe directives and bare wildcards.
def test_web_page_csp_disallows_unsafe_sources_and_bare_wildcard(
    tmp_path: Path,
) -> None:
    application = make_app(make_store(tmp_path))
    with TestClient(application, base_url=BASE) as c:
        page = c.get("/")
        assert page.status_code == 200
        csp = page.headers["content-security-policy"]
        csp_lower = csp.lower()
        assert "unsafe-inline" not in csp_lower
        assert "unsafe-eval" not in csp_lower
        # Only the https://*.ytimg.com thumbnail host may use a wildcard.
        tokens = [token for part in csp.split(";") for token in part.split()]
        assert "*" not in tokens
        assert "*" not in csp.replace("https://*.ytimg.com", "", 1)
