import threading
from pathlib import Path

import pytest

import app.jobs as jobs
from app.jobs import JobStore, TooManyJobs


class FakeClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_store(
    downloads_dir: Path,
    clock: FakeClock | None = None,
    max_concurrent: int = 1,
    timeout_seconds: int = 100,
    ttl_seconds: int = 10,
) -> JobStore:
    return JobStore(
        downloads_dir=downloads_dir,
        max_concurrent=max_concurrent,
        timeout_seconds=timeout_seconds,
        ttl_seconds=ttl_seconds,
        clock=clock if clock is not None else FakeClock(),
    )


def test_create_job_returns_hex_id_and_creates_folder(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    job_id = store.create_job()

    assert isinstance(job_id, str)
    assert len(job_id) == 32
    assert all(ch in "0123456789abcdef" for ch in job_id)
    assert (tmp_path / job_id).is_dir()


@pytest.mark.parametrize(
    ("job_id", "valid"),
    [
        ("", False),
        ("abc", False),
        ("../etc", False),
        ("0" * 31, False),
        ("0" * 33, False),
        ("A" * 32, False),
        ("g" * 32, False),
        (None, False),
        (123, False),
        ("a" * 32, True),
    ],
)
def test_job_dir_validation(tmp_path: Path, job_id: object, valid: bool) -> None:
    store = make_store(tmp_path)
    if valid:
        assert store.job_dir(job_id) == tmp_path / str(job_id)  # type: ignore[arg-type]
    else:
        with pytest.raises(ValueError):
            store.job_dir(job_id)  # type: ignore[arg-type]


def test_get_progress_returns_none_for_invalid_or_unknown_id(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    assert store.get_progress("not-a-valid-id") is None
    assert store.get_progress("a" * 32) is None


def test_concurrency_limit_and_recovery_after_done(tmp_path: Path) -> None:
    finish_dir = tmp_path / "finish_case"
    finish_dir.mkdir()
    store_finish = make_store(finish_dir)
    first_finish = store_finish.create_job()
    with pytest.raises(TooManyJobs):
        store_finish.create_job()
    out_file = store_finish.job_dir(first_finish) / "video.mp4"
    out_file.write_bytes(b"video")
    store_finish.finish(first_finish, out_file, "video.mp4")
    second_finish = store_finish.create_job()
    assert second_finish != first_finish

    fail_dir = tmp_path / "fail_case"
    fail_dir.mkdir()
    store_fail = make_store(fail_dir)
    first_fail = store_fail.create_job()
    with pytest.raises(TooManyJobs):
        store_fail.create_job()
    store_fail.fail(first_fail, "boom")
    second_fail = store_fail.create_job()
    assert second_fail != first_fail


def test_create_job_race_allows_only_one(tmp_path: Path) -> None:
    store = make_store(tmp_path, max_concurrent=1)
    total_threads = 20
    barrier = threading.Barrier(total_threads)
    results_lock = threading.Lock()
    created_ids: list[str] = []
    too_many_count = 0

    def worker() -> None:
        nonlocal too_many_count
        barrier.wait(timeout=5)
        try:
            job_id = store.create_job()
        except TooManyJobs:
            with results_lock:
                too_many_count += 1
        else:
            with results_lock:
                created_ids.append(job_id)

    threads = [threading.Thread(target=worker) for _ in range(total_threads)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()

    assert len(created_ids) == 1
    assert too_many_count == 19
    entries = list(tmp_path.iterdir())
    assert len(entries) == 1
    assert entries[0] == tmp_path / created_ids[0]


def test_timeouts_and_finished_job_never_times_out(tmp_path: Path) -> None:
    clock = FakeClock(0.0)
    store = make_store(tmp_path, clock=clock, timeout_seconds=100, max_concurrent=1)

    first = store.create_job()
    clock.now = 100.0
    assert store.has_timed_out(first) is False

    clock.now = 101.0
    assert store.has_timed_out(first) is True

    second = store.create_job()
    assert second != first
    first_progress = store.get_progress(first)
    assert first_progress is not None
    assert first_progress.status == "failed"
    assert first_progress.message == "Timed out."
    assert not store.job_dir(first).exists()

    out_file = store.job_dir(second) / "done.mp4"
    out_file.write_bytes(b"ok")
    store.finish(second, out_file, "done.mp4")
    clock.now = 1000.0
    assert store.has_timed_out(second) is False


def test_update_progress_clamping_and_guards(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    job_id = store.create_job()

    store.update_progress(job_id, "downloading", 150, "high")
    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "downloading"
    assert progress.percent == 100.0
    assert progress.message == "high"

    store.update_progress(job_id, "downloading", -5, "low")
    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.percent == 0.0

    store.update_progress(job_id, "merging", float("nan"), "nan")
    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "merging"
    assert progress.percent == 0.0

    with pytest.raises(ValueError):
        store.update_progress(job_id, "finished", 50)

    store.update_progress("a" * 32, "downloading", 50, "unknown")

    out_file = store.job_dir(job_id) / "video.mp4"
    out_file.write_bytes(b"data")
    store.finish(job_id, out_file, "video.mp4")
    store.update_progress(job_id, "downloading", 10, "late")
    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "finished"
    assert progress.percent == 100.0
    assert progress.filename == "video.mp4"


def test_finish_path_validation_and_get_file(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir()
    outside_file = tmp_path / "outside.mp4"
    outside_file.write_bytes(b"outside")

    store = make_store(downloads_dir)
    job_id = store.create_job()
    job_folder = store.job_dir(job_id)

    with pytest.raises(ValueError):
        store.finish(job_id, outside_file, "outside.mp4")

    with pytest.raises(ValueError):
        store.finish(job_id, job_folder, "folder")

    with pytest.raises(ValueError):
        store.finish(job_id, job_folder / ".." / "outside.mp4", "outside.mp4")

    escape_symlink = job_folder / "escape.mp4"
    escape_symlink.symlink_to(outside_file)
    with pytest.raises(ValueError):
        store.finish(job_id, escape_symlink, "escape.mp4")

    progress = store.get_progress(job_id)
    assert progress is not None
    assert progress.status == "queued"

    valid_file = job_folder / "inside.mp4"
    valid_file.write_bytes(b"inside")
    store.finish(job_id, valid_file, "inside.mp4")
    assert store.get_file(job_id) == (valid_file, "inside.mp4")


def test_get_file_none_cases(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    job_id = store.create_job()
    assert store.get_file(job_id) is None

    out_file = store.job_dir(job_id) / "clip.mp4"
    out_file.write_bytes(b"data")
    store.finish(job_id, out_file, "clip.mp4")
    out_file.unlink()
    assert store.get_file(job_id) is None

    assert store.get_file("invalid-id") is None


def test_fail_truncation_idempotency_and_late_fail(tmp_path: Path) -> None:
    store = make_store(tmp_path, max_concurrent=2)
    failed_id = store.create_job()

    store.fail(failed_id, "e" * 500)
    assert not store.job_dir(failed_id).exists()
    progress = store.get_progress(failed_id)
    assert progress is not None
    assert progress.status == "failed"
    assert progress.message == "e" * 300
    assert len(progress.message) == 300

    store.fail(failed_id, "second error")
    progress_again = store.get_progress(failed_id)
    assert progress_again is not None
    assert progress_again.message == "e" * 300

    finished_id = store.create_job()
    out_file = store.job_dir(finished_id) / "v.mkv"
    out_file.write_bytes(b"x")
    store.finish(finished_id, out_file, "v.mkv")
    store.fail(finished_id, "late error")
    finished_progress = store.get_progress(finished_id)
    assert finished_progress is not None
    assert finished_progress.status == "finished"
    assert out_file.exists()


def test_cleanup_expired_ttl_active_and_delete_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(0.0)
    store = make_store(
        tmp_path, clock=clock, max_concurrent=3, timeout_seconds=1000, ttl_seconds=10
    )

    finished_first = store.create_job()
    out_first = store.job_dir(finished_first) / "a.mp4"
    out_first.write_bytes(b"a")
    store.finish(finished_first, out_first, "a.mp4")

    active_job = store.create_job()

    clock.now = 10.0
    assert store.cleanup_expired() == 0
    assert store.job_dir(finished_first).exists()
    assert store.get_progress(finished_first) is not None

    clock.now = 11.0
    assert store.cleanup_expired() == 1
    assert not store.job_dir(finished_first).exists()
    assert store.get_progress(finished_first) is None
    assert store.get_progress(active_job) is not None

    finished_second = store.create_job()
    out_second = store.job_dir(finished_second) / "b.mp4"
    out_second.write_bytes(b"b")
    store.finish(finished_second, out_second, "b.mp4")

    real_rmtree = jobs.shutil.rmtree

    def flaky_rmtree(path: object, *args: object, **kwargs: object) -> None:
        if Path(path) == store.job_dir(finished_second):  # type: ignore[arg-type]
            raise PermissionError("nope")
        real_rmtree(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(jobs.shutil, "rmtree", flaky_rmtree)

    clock.now = 22.0
    assert store.cleanup_expired() == 0
    assert store.get_progress(finished_second) is not None
    assert store.job_dir(finished_second).exists()

    monkeypatch.undo()
    assert store.cleanup_expired() == 1
    assert store.get_progress(finished_second) is None
    assert not store.job_dir(finished_second).exists()
    assert store.get_progress(active_job) is not None


def test_clear_downloads_dir_preserves_gitkeep_and_handles_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "keep.txt"
    outside_file.write_text("safe")

    store = make_store(downloads_dir, max_concurrent=3)
    gitkeep = downloads_dir / ".gitkeep"
    gitkeep.write_text("")
    stray_file = downloads_dir / "stray.txt"
    stray_file.write_text("remove")
    stray_folder = downloads_dir / "stray_dir"
    stray_folder.mkdir()
    (stray_folder / "inner.txt").write_text("remove")
    ext_symlink = downloads_dir / "ext_link"
    ext_symlink.symlink_to(outside_dir)

    blocked_job = store.create_job()
    removable_job = store.create_job()

    real_rmtree = jobs.shutil.rmtree

    def flaky_rmtree(path: object, *args: object, **kwargs: object) -> None:
        if Path(path) == store.job_dir(blocked_job):  # type: ignore[arg-type]
            raise PermissionError("nope")
        real_rmtree(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(jobs.shutil, "rmtree", flaky_rmtree)

    store.clear_downloads_dir()

    assert gitkeep.is_file()
    assert not stray_file.exists()
    assert not stray_folder.exists()
    assert not ext_symlink.exists() and not ext_symlink.is_symlink()
    assert outside_dir.is_dir()
    assert outside_file.read_text() == "safe"
    assert not store.job_dir(removable_job).exists()
    assert store.job_dir(blocked_job).exists()
    assert store.get_progress(blocked_job) is None
    assert store.get_progress(removable_job) is None


def test_delete_entry_refuses_unsafe_targets(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    job_id = store.create_job()
    sub = store.job_dir(job_id) / "sub"
    sub.mkdir()

    with pytest.raises(ValueError):
        store._delete_entry(tmp_path.parent / "x")
    with pytest.raises(ValueError):
        store._delete_entry(sub)
    assert sub.is_dir()


def test_bracket_path_cleanup_expired(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "[10] Projects" / "[7] dl"
    downloads_dir.mkdir(parents=True)
    clock = FakeClock(0.0)
    store = make_store(downloads_dir, clock=clock, ttl_seconds=10)

    job_id = store.create_job()
    out_file = store.job_dir(job_id) / "video.mp4"
    out_file.write_bytes(b"data")
    store.finish(job_id, out_file, "video.mp4")

    clock.now = 11.0
    assert store.cleanup_expired() == 1
    assert not store.job_dir(job_id).exists()

