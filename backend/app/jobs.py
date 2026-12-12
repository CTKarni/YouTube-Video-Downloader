from dataclasses import dataclass, replace
from pathlib import Path
import logging
import re
import shutil
import threading
import time
import uuid

from app.config import (
    DOWNLOADS_DIR,
    FINISHED_FILE_TTL_SECONDS,
    JOB_TIMEOUT_SECONDS,
    MAX_CONCURRENT_JOBS,
)
from app.schemas import JobProgress

_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_ACTIVE_STATUSES = frozenset({"queued", "downloading", "merging"})
_DONE_STATUSES = frozenset({"finished", "failed"})

_log = logging.getLogger(__name__)


# Return True if job_id is a valid 32-character lowercase hexadecimal string.
def _is_valid_job_id(job_id: str) -> bool:
    return isinstance(job_id, str) and _JOB_ID_RE.fullmatch(job_id) is not None


# Error raised when a new job cannot start because too many jobs are active.
class TooManyJobs(Exception):
    pass


# Internal record holding the mutable state and paths for a single download job.
@dataclass
class _Job:
    job_id: str
    status: str = "queued"
    percent: float = 0.0
    message: str | None = None
    filename: str | None = None
    file_path: Path | None = None
    created_at: float = 0.0
    finished_at: float | None = None


# Thread-safe in-memory store for managing download jobs and their directories.
class JobStore:
    # Initialize the job store with directory, concurrency, timeout, TTL, and clock settings.
    def __init__(
        self,
        downloads_dir: Path = DOWNLOADS_DIR,
        max_concurrent: int = MAX_CONCURRENT_JOBS,
        timeout_seconds: int = JOB_TIMEOUT_SECONDS,
        ttl_seconds: int = FINISHED_FILE_TTL_SECONDS,
        clock=time.monotonic,
    ) -> None:
        self._downloads_dir = Path(downloads_dir)
        self._max_concurrent = max_concurrent
        self._timeout_seconds = timeout_seconds
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._jobs: dict[str, _Job] = {}

    # Safely delete a direct child inside downloads_dir; return True if gone or False on OS error.
    def _delete_entry(self, target: Path) -> bool:
        if target.name in ("", ".", "..") or target.parent != self._downloads_dir:
            raise ValueError("Refusing to delete path outside the downloads directory.")
        try:
            if target.is_symlink():
                target.unlink(missing_ok=True)
            elif target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink(missing_ok=True)
        except FileNotFoundError:
            return True
        except OSError as exc:
            _log.warning("Could not delete %s: %s", target.name, exc)
            return False
        return True

    # Fail any timed-out active jobs, then create a new queued job and its folder if the active limit allows.
    def create_job(self) -> str:
        with self._lock:
            timed_out_jobs = [
                job
                for job in self._jobs.values()
                if job.status in _ACTIVE_STATUSES
                and self._clock() - job.created_at > self._timeout_seconds
            ]
            for job in timed_out_jobs:
                job.status = "failed"
                job.message = "Timed out."
                job.finished_at = self._clock()
                job.file_path = None
                self._delete_entry(self.job_dir(job.job_id))

            active_count = sum(
                1 for job in self._jobs.values() if job.status in _ACTIVE_STATUSES
            )
            if active_count >= self._max_concurrent:
                raise TooManyJobs("Another download is already running.")

            job_id = uuid.uuid4().hex
            job_folder = self.job_dir(job_id)
            job_folder.mkdir(parents=True, exist_ok=True)
            self._jobs[job_id] = _Job(job_id=job_id, created_at=self._clock())
            return job_id

    # Validate the job ID format and return its folder path under downloads_dir.
    def job_dir(self, job_id: str) -> Path:
        if not _is_valid_job_id(job_id):
            raise ValueError("Invalid job ID.")
        return self._downloads_dir / job_id

    # Update status, clamped progress percentage, and message for an active job.
    def update_progress(
        self,
        job_id: str,
        status: str,
        percent: float,
        message: str | None = None,
    ) -> None:
        if status not in _ACTIVE_STATUSES:
            raise ValueError("Status must be an active job status.")

        clamped_percent = (
            0.0 if percent != percent else max(0.0, min(100.0, float(percent)))
        )

        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status in _DONE_STATUSES:
                return
            job.status = status
            job.percent = clamped_percent
            job.message = message

    # Mark an active job as finished after confirming file_path resolves inside its job folder.
    def finish(self, job_id: str, file_path: Path, filename: str) -> None:
        expected_dir = self.job_dir(job_id)
        candidate_path = Path(file_path)

        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status in _DONE_STATUSES:
                return

            resolved_file = candidate_path.resolve()
            resolved_dir = expected_dir.resolve()
            if resolved_file == resolved_dir or not resolved_file.is_relative_to(
                resolved_dir
            ):
                raise ValueError("Finished file path must be inside the job directory.")

            job.status = "finished"
            job.percent = 100.0
            job.message = None
            job.file_path = candidate_path
            job.filename = filename
            job.finished_at = self._clock()

    # Mark an active job as failed with a truncated message and delete its job folder; finished or failed jobs are left unchanged so a late failure cannot delete a finished file.
    def fail(self, job_id: str, message: str) -> None:
        target_dir = self.job_dir(job_id)

        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status in _DONE_STATUSES:
                return
            job.status = "failed"
            job.message = message[:300]
            job.finished_at = self._clock()
            job.file_path = None
            self._delete_entry(target_dir)

    # Return a JobProgress view copied from a valid known job, or None if missing or invalid.
    def get_progress(self, job_id: str) -> JobProgress | None:
        if not _is_valid_job_id(job_id):
            return None

        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            snapshot = replace(job)

        return JobProgress(
            status=snapshot.status,
            percent=snapshot.percent,
            message=snapshot.message,
            filename=snapshot.filename,
        )

    # Return the file path and download filename for a finished job whose file exists.
    def get_file(self, job_id: str) -> tuple[Path, str] | None:
        if not _is_valid_job_id(job_id):
            return None

        with self._lock:
            job = self._jobs.get(job_id)
            if (
                job is None
                or job.status != "finished"
                or job.file_path is None
                or job.filename is None
            ):
                return None
            file_path = job.file_path
            filename = job.filename

        if not file_path.is_file():
            return None
        return (file_path, filename)

    # Return True only if the job is active and has exceeded the timeout duration.
    def has_timed_out(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in _ACTIVE_STATUSES:
                return False
            return (self._clock() - job.created_at) > self._timeout_seconds

    # Remove expired finished or failed jobs and delete their folders, returning how many were removed.
    def cleanup_expired(self) -> int:
        with self._lock:
            now = self._clock()
            expired_ids = [
                job_id
                for job_id, job in self._jobs.items()
                if (
                    job.status in _DONE_STATUSES
                    and job.finished_at is not None
                    and (now - job.finished_at) > self._ttl_seconds
                )
            ]
            removed = 0
            for job_id in expired_ids:
                if self._delete_entry(self.job_dir(job_id)):
                    del self._jobs[job_id]
                    removed += 1
            return removed

    # Clear all jobs in memory and remove everything in downloads_dir except .gitkeep.
    def clear_downloads_dir(self) -> None:
        with self._lock:
            if self._downloads_dir.is_dir():
                for entry in self._downloads_dir.iterdir():
                    if (
                        entry.name == ".gitkeep"
                        and not entry.is_symlink()
                        and entry.is_file()
                    ):
                        continue
                    if not self._delete_entry(entry):
                        continue
            self._jobs.clear()


store = JobStore()

