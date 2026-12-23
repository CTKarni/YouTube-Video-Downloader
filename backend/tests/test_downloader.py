from pathlib import Path

import pytest

import app.downloader as dl
from app.downloader import (
    EXACT_CUTS,
    DownloadRefused,
    _find_output_file,
    build_info_response,
    build_quality_options,
    check_video_info,
    get_video_info,
    make_safe_filename,
    run_download,
)
from app.jobs import JobStore
from app.schemas import InfoResponse, QualityOption

URL = "https://youtu.be/aqz-KE-bpKQ"


class FakeClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def fake_info(url: str) -> InfoResponse:
    return InfoResponse(
        title="Big Buck: Bunny/4K",
        thumbnail_url=None,
        duration_seconds=60,
        qualities=[
            QualityOption(height=360, label="360p", estimated_size_bytes=1000)
        ],
    )


def _default_download_behaviour(ydl: object, urls: list[str]) -> None:
    for hook in ydl.opts["progress_hooks"]:
        hook(
            {
                "status": "downloading",
                "filename": "a.f1",
                "downloaded_bytes": 500,
                "total_bytes": 1000,
            }
        )
    for hook in ydl.opts["postprocessor_hooks"]:
        hook({"status": "started", "postprocessor": "Merger"})
    (Path(ydl.opts["paths"]["home"]) / "aqz-KE-bpKQ.mkv").write_bytes(b"x" * 10)


def make_ydl(behaviour=_default_download_behaviour):
    created: list[dict] = []
    downloaded_urls: list[list[str]] = []

    class FakeYDL:
        def __init__(self, opts: dict) -> None:
            self.opts = opts
            created.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def download(self, urls: list[str]) -> int:
            downloaded_urls.append(list(urls))
            behaviour(self, urls)
            return 0

    FakeYDL.created = created
    FakeYDL.downloaded_urls = downloaded_urls
    return FakeYDL


def make_info_ydl(info: object = None, error: BaseException | None = None):
    created: list[dict] = []
    calls: list[tuple[dict, str, bool]] = []

    class FakeInfoYDL:
        def __init__(self, opts: dict) -> None:
            self.opts = opts
            created.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def extract_info(self, url: str, download: bool = True) -> object:
            calls.append((self.opts, url, download))
            if error is not None:
                raise error
            return info

    FakeInfoYDL.created = created
    FakeInfoYDL.calls = calls
    return FakeInfoYDL


# 1. build_quality_options basic selection and filtering
def test_build_quality_options_basic() -> None:
    formats = [
        {"vcodec": "avc1", "acodec": "none", "height": 1080, "filesize": 1000, "tbr": 2000},
        {"vcodec": "vp9", "acodec": "none", "height": 1080, "filesize": 900, "tbr": 2500},
        {"vcodec": "vp9", "acodec": "none", "height": 2160, "filesize_approx": 5000, "tbr": 9000},
        {"vcodec": "avc1", "acodec": "mp4a", "height": 360, "filesize": 300, "tbr": 500},
        {"vcodec": "none", "acodec": "opus", "abr": 160, "filesize": 100},
        {"vcodec": "none", "acodec": "mp4a", "abr": 128, "filesize": 80},
        {"vcodec": "vp9", "acodec": "none", "height": 100, "filesize": 1},
        {"vcodec": "vp9", "acodec": "none", "height": 4320, "filesize": 1},
        {"vcodec": "vp9", "acodec": "none", "height": 720},
        {"vcodec": None, "acodec": None, "height": 480},
    ]
    result = [
        (q.height, q.label, q.estimated_size_bytes)
        for q in build_quality_options({"formats": formats})
    ]
    assert result == [
        (360, "360p", 300),
        (720, "720p", None),
        (1080, "1080p", 1000),
        (2160, "4K", 5100),
    ]


# 2. build_quality_options prefers formats with sizes over streaming formats without sizes
def test_build_quality_options_prefers_sized_formats() -> None:
    formats = [
        {"vcodec": "avc1", "acodec": "none", "height": 1080, "tbr": 7000, "protocol": "m3u8_native"},
        {"vcodec": "vp9", "acodec": "none", "height": 1080, "tbr": 3000, "filesize": 900},
        {"vcodec": "av01", "acodec": "none", "height": 1080, "tbr": 1700, "filesize": 500},
        {"vcodec": "none", "acodec": "opus", "abr": 300},
        {"vcodec": "none", "acodec": "mp4a", "abr": 128, "filesize": 80},
        {"vcodec": "vp9", "acodec": "none", "height": 720, "tbr": 100},
    ]
    result = [
        (q.height, q.label, q.estimated_size_bytes)
        for q in build_quality_options({"formats": formats})
    ]
    assert result == [(720, "720p", None), (1080, "1080p", 980)]


# 3. build_quality_options handles empty or malformed inputs
@pytest.mark.parametrize("info", [{}, {"formats": None}, {"formats": "x"}, "not a dict"])
def test_build_quality_options_empty_or_invalid(info: object) -> None:
    assert build_quality_options(info) == []  # type: ignore[arg-type]


# 4. build_quality_options ignores bool/float heights and non-number filesizes
def test_build_quality_options_ignores_invalid_numbers() -> None:
    formats = [
        {"vcodec": "avc1", "acodec": "mp4a", "height": True, "filesize": 100},
        {"vcodec": "avc1", "acodec": "mp4a", "height": 360.0, "filesize": 100},
        {"vcodec": "avc1", "acodec": "mp4a", "height": 720, "filesize": True},
        {"vcodec": "avc1", "acodec": "mp4a", "height": 1080, "filesize": float("nan")},
    ]
    result = [
        (q.height, q.label, q.estimated_size_bytes)
        for q in build_quality_options({"formats": formats})
    ]
    assert result == [(720, "720p", None), (1080, "1080p", None)]


# 5. make_safe_filename sanitizes punctuation, path traversal, and whitespace
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Big Buck Bunny: 4K / 60fps?", "Big Buck Bunny 4K 60fps.mkv"),
        ("../../etc/passwd", "etc passwd.mkv"),
        ("", "video.mkv"),
        (None, "video.mkv"),
        ("   ", "video.mkv"),
        ("a<b>c|d*e", "a b c d e.mkv"),
        ("My Video (2024)", "My Video (2024).mkv"),
        ("  ..hidden..  ", "hidden.mkv"),
    ],
)
def test_make_safe_filename_sanitization(title: str | None, expected: str) -> None:
    assert make_safe_filename(title, "mkv") == expected


# 6. make_safe_filename enforces length/byte limits and preserves Unicode scripts
def test_make_safe_filename_length_and_unicode() -> None:
    long_ascii = make_safe_filename("x" * 500, "mkv")
    assert len(long_ascii) == 124

    long_accented = make_safe_filename("é" * 200, "mkv")
    assert long_accented.endswith(".mkv")
    assert len(long_accented.removesuffix(".mkv").encode("utf-8")) <= 120

    telugu = make_safe_filename("తెలుగు వీడియో", "mkv")
    assert telugu.endswith(".mkv")
    assert len(telugu) >= 12


# 7. make_safe_filename rejects invalid extensions
@pytest.mark.parametrize("ext", ["", "MKV", "mk/v", "a", "abcdef", None, 5])
def test_make_safe_filename_invalid_ext(ext: object) -> None:
    with pytest.raises(ValueError):
        make_safe_filename("Title", ext)  # type: ignore[arg-type]


# 8. check_video_info validation rules and messages
def test_check_video_info() -> None:
    good = {
        "_type": "video",
        "title": "T",
        "duration": 600,
        "thumbnail": "https://i.ytimg.com/x.jpg",
        "formats": [{"vcodec": "avc1", "acodec": "mp4a", "height": 360, "filesize": 300}],
    }

    cases = [
        ("not a dict", "Could not read this video."),
        ({**good, "_type": "playlist"}, "This link is not a single video."),
        ({**good, "is_live": True}, "Live streams and premieres are not supported."),
        ({**good, "live_status": "is_live"}, "Live streams and premieres are not supported."),
        ({**good, "live_status": "is_upcoming"}, "Live streams and premieres are not supported."),
        ({**good, "live_status": "post_live"}, "Live streams and premieres are not supported."),
        ({**good, "duration": None}, "Could not find the video length."),
        ({**good, "duration": 0}, "Could not find the video length."),
        ({**good, "duration": -5}, "Could not find the video length."),
        ({**good, "duration": "600"}, "Could not find the video length."),
        ({**good, "duration": True}, "Could not find the video length."),
        (
            {**good, "duration": 7201},
            "This video is longer than 2 hours, which is over the limit.",
        ),
    ]
    for info, expected_msg in cases:
        with pytest.raises(DownloadRefused) as exc_info:
            check_video_info(info)  # type: ignore[arg-type]
        assert str(exc_info.value) == expected_msg

    with pytest.raises(DownloadRefused) as no_q_exc:
        check_video_info({**good, "formats": []})
    assert str(no_q_exc.value).startswith("No downloadable video qualities were found.")

    assert check_video_info({**good, "duration": 7200}) is None


# 9. build_info_response field mapping and normalization
def test_build_info_response() -> None:
    good = {
        "_type": "video",
        "title": "T",
        "duration": 600,
        "thumbnail": "https://i.ytimg.com/x.jpg",
        "formats": [{"vcodec": "avc1", "acodec": "mp4a", "height": 360, "filesize": 300}],
    }
    res = build_info_response(good)
    assert res.title == "T"
    assert res.duration_seconds == 600
    assert res.thumbnail_url == "https://i.ytimg.com/x.jpg"
    assert [q.label for q in res.qualities] == ["360p"]

    assert build_info_response({**good, "thumbnail": "http://i.ytimg.com/x.jpg"}).thumbnail_url is None
    no_thumb = {k: v for k, v in good.items() if k != "thumbnail"}
    assert build_info_response(no_thumb).thumbnail_url is None
    assert build_info_response({**good, "title": None}).title == "Untitled"
    assert len(build_info_response({**good, "title": "x" * 300}).title) == 200


# 10. get_video_info sanitizes URL and sets safe yt-dlp options
def test_get_video_info_passes_clean_url_and_safe_options(monkeypatch: pytest.MonkeyPatch) -> None:
    good = {
        "_type": "video",
        "title": "T",
        "duration": 600,
        "thumbnail": "https://i.ytimg.com/x.jpg",
        "formats": [{"vcodec": "avc1", "acodec": "mp4a", "height": 360, "filesize": 300}],
    }
    fake_cls = make_info_ydl(info=good)
    monkeypatch.setattr(dl.yt_dlp, "YoutubeDL", fake_cls)

    res = get_video_info("  https://m.youtube.com/watch?v=dQw4w9WgXcQ&list=abc&x=1  ")
    assert res.title == "T"
    assert len(fake_cls.calls) == 1

    opts, recorded_url, download_flag = fake_cls.calls[0]
    assert recorded_url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert download_flag is False
    assert opts["skip_download"] is True
    assert opts["noplaylist"] is True
    assert opts["js_runtimes"] == {"node": {}}
    assert "nocheckcertificate" not in opts


# 11. get_video_info rejects invalid URLs before invoking yt-dlp
@pytest.mark.parametrize(
    "bad_url",
    [
        "https://evil.com/watch?v=dQw4w9WgXcQ",
        "http://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtube.com@evil.com/watch?v=dQw4w9WgXcQ",
        "",
        None,
    ],
)
def test_get_video_info_rejects_invalid_urls(
    monkeypatch: pytest.MonkeyPatch, bad_url: object
) -> None:
    fake_cls = make_info_ydl(info={})
    monkeypatch.setattr(dl.yt_dlp, "YoutubeDL", fake_cls)

    with pytest.raises(DownloadRefused):
        get_video_info(bad_url)  # type: ignore[arg-type]

    assert fake_cls.created == []
    assert fake_cls.calls == []


# 12. get_video_info hides internal exception details
def test_get_video_info_hides_internal_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cls = make_info_ydl(error=RuntimeError("secret internal path"))
    monkeypatch.setattr(dl.yt_dlp, "YoutubeDL", fake_cls)

    with pytest.raises(DownloadRefused) as exc_info:
        get_video_info(URL)
    assert "secret" not in str(exc_info.value)


# 13. _find_output_file checks priority order, unrelated files, and rejects symlinks
def test_find_output_file(tmp_path: Path) -> None:
    both_dir = tmp_path / "both"
    both_dir.mkdir()
    (both_dir / "ID.mp4").write_bytes(b"mp4")
    (both_dir / "ID.mkv").write_bytes(b"mkv")
    assert _find_output_file(both_dir, "ID") == both_dir / "ID.mkv"

    webm_dir = tmp_path / "webm"
    webm_dir.mkdir()
    (webm_dir / "ID.webm").write_bytes(b"webm")
    assert _find_output_file(webm_dir, "ID") == webm_dir / "ID.webm"

    other_dir = tmp_path / "other"
    other_dir.mkdir()
    (other_dir / "other.mkv").write_bytes(b"other")
    assert _find_output_file(other_dir, "ID") is None

    outside_file = tmp_path / "outside.mkv"
    outside_file.write_bytes(b"outside")
    sym_dir = tmp_path / "sym"
    sym_dir.mkdir()
    (sym_dir / "ID.mkv").symlink_to(outside_file)
    assert _find_output_file(sym_dir, "ID") is None


# 14. run_download succeeds and configures safe yt-dlp options
def test_run_download_success(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()
    fake_cls = make_ydl()

    run_download(store, job_id, URL, 360, info_fetcher=fake_info, ydl_factory=fake_cls)

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "finished"
    assert progress.percent == 100.0
    assert progress.filename == "Big Buck Bunny 4K.mkv"
    assert store.get_file(job_id) is not None

    assert len(fake_cls.created) == 1
    opts = fake_cls.created[0]
    assert opts["format"] == "bestvideo[height<=360]+bestaudio/best[height<=360]"
    assert opts["merge_output_format"] == "mkv"
    assert opts["paths"] == {"home": str(store.job_dir(job_id))}
    assert opts["outtmpl"] == {"default": "%(id)s.%(ext)s"}
    assert opts["js_runtimes"] == {"node": {}}
    assert opts["noplaylist"] is True
    assert "max_filesize" not in opts
    assert "nocheckcertificate" not in opts
    assert fake_cls.downloaded_urls == [["https://www.youtube.com/watch?v=aqz-KE-bpKQ"]]


# 15. run_download updates progress during downloading and merging hooks
def test_run_download_progress_hooks(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()
    snapshots = []

    def behaviour(ydl: object, urls: list[str]) -> None:
        for hook in ydl.opts["progress_hooks"]:
            hook(
                {
                    "status": "downloading",
                    "filename": "a.f1",
                    "downloaded_bytes": 500,
                    "total_bytes": 1000,
                }
            )
        snapshots.append(store.get_progress(job_id))
        for hook in ydl.opts["postprocessor_hooks"]:
            hook({"status": "started", "postprocessor": "Merger"})
        snapshots.append(store.get_progress(job_id))
        (Path(ydl.opts["paths"]["home"]) / "aqz-KE-bpKQ.mkv").write_bytes(b"x" * 10)

    fake_cls = make_ydl(behaviour)
    run_download(store, job_id, URL, 360, info_fetcher=fake_info, ydl_factory=fake_cls)

    assert len(snapshots) == 2
    assert snapshots[0] is not None
    assert snapshots[0].status == "downloading"
    assert snapshots[0].percent == 50.0
    assert snapshots[1] is not None
    assert snapshots[1].status == "merging"
    assert snapshots[1].percent == 99.0


# 16. run_download rejects unsupported height values before creating yt-dlp
@pytest.mark.parametrize("bad_height", [5000, 100, True, "360", None])
def test_run_download_invalid_height(tmp_path: Path, bad_height: object) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()
    fake_cls = make_ydl()

    run_download(
        store,
        job_id,
        URL,
        bad_height,  # type: ignore[arg-type]
        info_fetcher=fake_info,
        ydl_factory=fake_cls,
    )

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "failed"
    assert progress.message == "Unsupported video quality."
    assert fake_cls.created == []


# 17. run_download fails when requested quality is not available
def test_run_download_unavailable_quality(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()
    fake_cls = make_ydl()

    run_download(store, job_id, URL, 720, info_fetcher=fake_info, ydl_factory=fake_cls)

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "failed"
    assert progress.message == "That quality is not available for this video."


# 18. run_download fails on bad URL and on DownloadRefused from info_fetcher
def test_run_download_bad_url_and_info_refusal(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_bad_url = store.create_job()
    fake_cls = make_ydl()

    run_download(
        store,
        job_bad_url,
        "https://evil.com/x",
        360,
        info_fetcher=fake_info,
        ydl_factory=fake_cls,
    )
    p1 = store.get_progress(job_bad_url)
    assert p1 is not None
    assert p1.status == "failed"
    assert fake_cls.created == []

    def refusing_info(url: str) -> InfoResponse:
        raise DownloadRefused("Live streams and premieres are not supported.")

    job_refused = store.create_job()
    run_download(
        store,
        job_refused,
        URL,
        360,
        info_fetcher=refusing_info,
        ydl_factory=fake_cls,
    )
    p2 = store.get_progress(job_refused)
    assert p2 is not None
    assert p2.status == "failed"
    assert p2.message == "Live streams and premieres are not supported."


# 19. run_download fails when estimated size exceeds max_bytes before creating yt-dlp
def test_run_download_estimate_over_max_bytes(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()
    fake_cls = make_ydl()

    run_download(
        store,
        job_id,
        URL,
        360,
        max_bytes=500,
        info_fetcher=fake_info,
        ydl_factory=fake_cls,
    )

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "failed"
    assert progress.message == "This quality is bigger than the file size limit."
    assert fake_cls.created == []


# 20. run_download fails when free disk space is below min_free_bytes
def test_run_download_insufficient_disk_space(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()
    fake_cls = make_ydl()

    run_download(
        store,
        job_id,
        URL,
        360,
        min_free_bytes=10**18,
        info_fetcher=fake_info,
        ydl_factory=fake_cls,
    )

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "failed"
    assert progress.message == "Not enough free disk space."


# 21. run_download aborts when downloaded bytes exceed max_bytes
def test_run_download_aborts_on_size_growth(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()

    def behaviour(ydl: object, urls: list[str]) -> None:
        ydl.opts["progress_hooks"][0](
            {"status": "downloading", "filename": "a.f1", "downloaded_bytes": 1500}
        )

    fake_cls = make_ydl(behaviour)
    run_download(
        store,
        job_id,
        URL,
        360,
        max_bytes=1000,
        info_fetcher=fake_info,
        ydl_factory=fake_cls,
    )

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "failed"
    assert progress.message == "The download grew past the file size limit and was stopped."
    assert not store.job_dir(job_id).exists()


# 22. run_download preserves abort reason when yt-dlp wraps the hook exception
def test_run_download_aborts_when_hook_error_wrapped(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()

    def behaviour(ydl: object, urls: list[str]) -> None:
        try:
            ydl.opts["progress_hooks"][0](
                {"status": "downloading", "filename": "a.f1", "downloaded_bytes": 1500}
            )
        except Exception as e:
            raise RuntimeError("wrapped") from e

    fake_cls = make_ydl(behaviour)
    run_download(
        store,
        job_id,
        URL,
        360,
        max_bytes=1000,
        info_fetcher=fake_info,
        ydl_factory=fake_cls,
    )

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "failed"
    assert progress.message == "The download grew past the file size limit and was stopped."


# 23. run_download aborts when the job times out
def test_run_download_aborts_on_timeout(tmp_path: Path) -> None:
    clock = FakeClock(0.0)
    store = JobStore(
        downloads_dir=tmp_path,
        max_concurrent=5,
        timeout_seconds=100,
        clock=clock,
    )
    job_id = store.create_job()

    def behaviour(ydl: object, urls: list[str]) -> None:
        clock.now = 101
        ydl.opts["progress_hooks"][0](
            {"status": "downloading", "filename": "a.f1", "downloaded_bytes": 100}
        )

    fake_cls = make_ydl(behaviour)
    run_download(store, job_id, URL, 360, info_fetcher=fake_info, ydl_factory=fake_cls)

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "failed"
    assert progress.message == "The download took too long and was stopped."


# 24. run_download hides internal exception text and deletes the job folder
def test_run_download_hides_unexpected_error(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()

    def behaviour(ydl: object, urls: list[str]) -> None:
        raise RuntimeError("secret internal path")

    fake_cls = make_ydl(behaviour)
    run_download(store, job_id, URL, 360, info_fetcher=fake_info, ydl_factory=fake_cls)

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "failed"
    assert progress.message == "The download failed. Check the server console for details."
    assert "secret" not in progress.message
    assert not store.job_dir(job_id).exists()


# 25. run_download fails when no output video file is written
def test_run_download_missing_output_file(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()

    def behaviour(ydl: object, urls: list[str]) -> None:
        return None

    fake_cls = make_ydl(behaviour)
    run_download(store, job_id, URL, 360, info_fetcher=fake_info, ydl_factory=fake_cls)

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "failed"
    assert progress.message == "The download finished but no video file was found."


# 26. run_download fails when the finished output file exceeds max_bytes
def test_run_download_output_file_exceeds_max_bytes(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()

    def behaviour(ydl: object, urls: list[str]) -> None:
        (Path(ydl.opts["paths"]["home"]) / "aqz-KE-bpKQ.mkv").write_bytes(b"x" * 2000)

    fake_cls = make_ydl(behaviour)
    run_download(
        store,
        job_id,
        URL,
        360,
        max_bytes=1000,
        info_fetcher=fake_info,
        ydl_factory=fake_cls,
    )

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "failed"
    assert progress.message == "The finished file is bigger than the size limit."


# 27. late store.fail after successful run_download preserves finished state and file
def test_run_download_late_fail_does_not_clobber_finished(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()
    fake_cls = make_ydl()

    run_download(store, job_id, URL, 360, info_fetcher=fake_info, ydl_factory=fake_cls)
    store.fail(job_id, "late")

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "finished"
    file_info = store.get_file(job_id)
    assert file_info is not None
    assert file_info[0].is_file()


# 28. run_download never raises for any failure case (cases 16 to 26)
def test_run_download_never_raises_on_failures(tmp_path: Path) -> None:
    clock = FakeClock(0.0)
    store = JobStore(
        downloads_dir=tmp_path,
        max_concurrent=50,
        timeout_seconds=100,
        clock=clock,
    )

    def refusing_info(url: str) -> InfoResponse:
        raise DownloadRefused("Live streams and premieres are not supported.")

    def grow_behaviour(ydl: object, urls: list[str]) -> None:
        ydl.opts["progress_hooks"][0](
            {"status": "downloading", "filename": "a.f1", "downloaded_bytes": 1500}
        )

    def wrapped_grow_behaviour(ydl: object, urls: list[str]) -> None:
        try:
            grow_behaviour(ydl, urls)
        except Exception as e:
            raise RuntimeError("wrapped") from e

    def timeout_behaviour(ydl: object, urls: list[str]) -> None:
        clock.now = 101
        ydl.opts["progress_hooks"][0](
            {"status": "downloading", "filename": "a.f1", "downloaded_bytes": 100}
        )

    def crash_behaviour(ydl: object, urls: list[str]) -> None:
        raise RuntimeError("secret internal path")

    def noop_behaviour(ydl: object, urls: list[str]) -> None:
        return None

    def big_file_behaviour(ydl: object, urls: list[str]) -> None:
        (Path(ydl.opts["paths"]["home"]) / "aqz-KE-bpKQ.mkv").write_bytes(b"x" * 2000)

    # Case 16
    for bad_height in (5000, 100, True, "360", None):
        run_download(
            store,
            store.create_job(),
            URL,
            bad_height,  # type: ignore[arg-type]
            info_fetcher=fake_info,
            ydl_factory=make_ydl(),
        )
    # Case 17
    run_download(store, store.create_job(), URL, 720, info_fetcher=fake_info, ydl_factory=make_ydl())
    # Case 18
    run_download(
        store,
        store.create_job(),
        "https://evil.com/x",
        360,
        info_fetcher=fake_info,
        ydl_factory=make_ydl(),
    )
    run_download(
        store,
        store.create_job(),
        URL,
        360,
        info_fetcher=refusing_info,
        ydl_factory=make_ydl(),
    )
    # Case 19
    run_download(
        store,
        store.create_job(),
        URL,
        360,
        max_bytes=500,
        info_fetcher=fake_info,
        ydl_factory=make_ydl(),
    )
    # Case 20
    run_download(
        store,
        store.create_job(),
        URL,
        360,
        min_free_bytes=10**18,
        info_fetcher=fake_info,
        ydl_factory=make_ydl(),
    )
    # Case 21
    run_download(
        store,
        store.create_job(),
        URL,
        360,
        max_bytes=1000,
        info_fetcher=fake_info,
        ydl_factory=make_ydl(grow_behaviour),
    )
    # Case 22
    run_download(
        store,
        store.create_job(),
        URL,
        360,
        max_bytes=1000,
        info_fetcher=fake_info,
        ydl_factory=make_ydl(wrapped_grow_behaviour),
    )
    # Case 23
    clock.now = 0.0
    run_download(
        store,
        store.create_job(),
        URL,
        360,
        info_fetcher=fake_info,
        ydl_factory=make_ydl(timeout_behaviour),
    )
    clock.now = 0.0
    # Case 24
    run_download(
        store,
        store.create_job(),
        URL,
        360,
        info_fetcher=fake_info,
        ydl_factory=make_ydl(crash_behaviour),
    )
    # Case 25
    run_download(
        store,
        store.create_job(),
        URL,
        360,
        info_fetcher=fake_info,
        ydl_factory=make_ydl(noop_behaviour),
    )
    # Case 26
    run_download(
        store,
        store.create_job(),
        URL,
        360,
        max_bytes=1000,
        info_fetcher=fake_info,
        ydl_factory=make_ydl(big_file_behaviour),
    )


# 29. run_download without a range omits download_ranges and force_keyframes_at_cuts
def test_run_download_no_range_omits_clip_options(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()
    fake_cls = make_ydl()

    run_download(store, job_id, URL, 360, info_fetcher=fake_info, ydl_factory=fake_cls)

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "finished"
    opts = fake_cls.created[0]
    assert "download_ranges" not in opts
    assert "force_keyframes_at_cuts" not in opts


# 30. run_download with start and end sets download_ranges and force_keyframes_at_cuts
def test_run_download_clip_range_options(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()
    fake_cls = make_ydl()

    run_download(
        store,
        job_id,
        URL,
        360,
        info_fetcher=fake_info,
        ydl_factory=fake_cls,
        start_seconds=10,
        end_seconds=40,
    )

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "finished"
    opts = fake_cls.created[0]
    assert callable(opts["download_ranges"])
    assert opts["download_ranges"]({}, None) == [{"start_time": 10, "end_time": 40}]
    assert opts["force_keyframes_at_cuts"] is EXACT_CUTS


# 31. run_download clamps an end time beyond the video duration
def test_run_download_clamps_end_to_duration(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()
    fake_cls = make_ydl()

    run_download(
        store,
        job_id,
        URL,
        360,
        info_fetcher=fake_info,
        ydl_factory=fake_cls,
        start_seconds=10,
        end_seconds=120,
    )

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "finished"
    opts = fake_cls.created[0]
    assert opts["download_ranges"]({}, None) == [{"start_time": 10, "end_time": 60}]


# 32. run_download fails when start is greater than or equal to effective end
@pytest.mark.parametrize(
    ("start_seconds", "end_seconds"),
    [
        (40, 10),
        (20, 20),
        (60, None),
        (70, 90),
        (None, 0),
        (-5, 10),
    ],
)
def test_run_download_invalid_clip_range_fails(
    tmp_path: Path, start_seconds: int | None, end_seconds: int | None
) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()
    fake_cls = make_ydl()

    run_download(
        store,
        job_id,
        URL,
        360,
        info_fetcher=fake_info,
        ydl_factory=fake_cls,
        start_seconds=start_seconds,
        end_seconds=end_seconds,
    )

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "failed"
    assert progress.message == "The start time must be before the end time, and inside the video."
    assert fake_cls.created == []


# 33. run_download with only end_seconds starts the clip at 0
def test_run_download_only_end_starts_at_zero(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()
    fake_cls = make_ydl()

    run_download(
        store,
        job_id,
        URL,
        360,
        info_fetcher=fake_info,
        ydl_factory=fake_cls,
        end_seconds=25,
    )

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "finished"
    opts = fake_cls.created[0]
    assert opts["download_ranges"]({}, None) == [{"start_time": 0, "end_time": 25}]


# 34. run_download with only start_seconds ends the clip at the video duration
def test_run_download_only_start_ends_at_duration(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()
    fake_cls = make_ydl()

    run_download(
        store,
        job_id,
        URL,
        360,
        info_fetcher=fake_info,
        ydl_factory=fake_cls,
        start_seconds=15,
    )

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "finished"
    opts = fake_cls.created[0]
    assert opts["download_ranges"]({}, None) == [{"start_time": 15, "end_time": 60}]


# 35. run_download scales the size estimate for max_bytes checks on a clip
def test_run_download_scales_estimate_for_max_bytes(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())

    # Full video estimate is 1000, so a 30s clip of a 60s video estimates 500 bytes.
    job_pass = store.create_job()
    fake_cls_pass = make_ydl()
    run_download(
        store,
        job_pass,
        URL,
        360,
        max_bytes=600,
        info_fetcher=fake_info,
        ydl_factory=fake_cls_pass,
        start_seconds=10,
        end_seconds=40,
    )
    p_pass = store.get_progress(job_pass)
    assert p_pass is not None
    assert p_pass.status == "finished"

    job_fail = store.create_job()
    fake_cls_fail = make_ydl()
    run_download(
        store,
        job_fail,
        URL,
        360,
        max_bytes=400,
        info_fetcher=fake_info,
        ydl_factory=fake_cls_fail,
        start_seconds=10,
        end_seconds=40,
    )
    p_fail = store.get_progress(job_fail)
    assert p_fail is not None
    assert p_fail.status == "failed"
    assert p_fail.message == "This quality is bigger than the file size limit."
    assert fake_cls_fail.created == []


# 36. run_download scales the size estimate for disk space checks on a clip
def test_run_download_scales_estimate_for_disk_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeUsage:
        free = 1500

    monkeypatch.setattr(dl.shutil, "disk_usage", lambda _path: FakeUsage())
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())

    job_full = store.create_job()
    run_download(
        store,
        job_full,
        URL,
        360,
        min_free_bytes=900,
        info_fetcher=fake_info,
        ydl_factory=make_ydl(),
    )
    p_full = store.get_progress(job_full)
    assert p_full is not None
    assert p_full.status == "failed"
    assert p_full.message == "Not enough free disk space."

    job_clip = store.create_job()
    run_download(
        store,
        job_clip,
        URL,
        360,
        min_free_bytes=900,
        info_fetcher=fake_info,
        ydl_factory=make_ydl(),
        start_seconds=10,
        end_seconds=40,
    )
    p_clip = store.get_progress(job_clip)
    assert p_clip is not None
    assert p_clip.status == "finished"


# 37. run_download scales the size estimate used to calculate clip progress percent
def test_run_download_scales_estimate_for_progress(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()
    snapshots = []

    def behaviour(ydl: object, urls: list[str]) -> None:
        for hook in ydl.opts["progress_hooks"]:
            hook(
                {
                    "status": "downloading",
                    "filename": "a.f1",
                    "downloaded_bytes": 250,
                    "total_bytes": 1000,
                }
            )
        snapshots.append(store.get_progress(job_id))
        (Path(ydl.opts["paths"]["home"]) / "aqz-KE-bpKQ.mkv").write_bytes(b"x" * 10)

    fake_cls = make_ydl(behaviour)
    run_download(
        store,
        job_id,
        URL,
        360,
        info_fetcher=fake_info,
        ydl_factory=fake_cls,
        start_seconds=10,
        end_seconds=40,
    )

    assert len(snapshots) == 1
    assert snapshots[0] is not None
    assert snapshots[0].status == "downloading"
    assert snapshots[0].percent == 50.0


# 38. run_download fails when the finished output file is empty
def test_run_download_empty_output_file(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()

    def behaviour(ydl: object, urls: list[str]) -> None:
        (Path(ydl.opts["paths"]["home"]) / "aqz-KE-bpKQ.mkv").write_bytes(b"")

    fake_cls = make_ydl(behaviour)
    run_download(store, job_id, URL, 360, info_fetcher=fake_info, ydl_factory=fake_cls)

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "failed"
    assert (
        progress.message
        == "The download produced an empty file. Try another quality, or download the full video and trim it in your editor."
    )
    assert store.get_file(job_id) is None
    assert not store.job_dir(job_id).exists()


# 39. run_download finishes normally when the output file is non-empty
def test_run_download_non_empty_output_file_finishes(tmp_path: Path) -> None:
    store = JobStore(downloads_dir=tmp_path, max_concurrent=5, clock=FakeClock())
    job_id = store.create_job()

    def behaviour(ydl: object, urls: list[str]) -> None:
        (Path(ydl.opts["paths"]["home"]) / "aqz-KE-bpKQ.mkv").write_bytes(b"x" * 10)

    fake_cls = make_ydl(behaviour)
    run_download(store, job_id, URL, 360, info_fetcher=fake_info, ydl_factory=fake_cls)

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "finished"
    assert progress.percent == 100.0
    assert progress.filename == "Big Buck Bunny 4K.mkv"
    file_info = store.get_file(job_id)
    assert file_info is not None
    assert file_info[0].is_file()
