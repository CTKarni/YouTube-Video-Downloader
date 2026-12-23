import asyncio
import logging
import shutil
import socket
from contextlib import asynccontextmanager, suppress

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

from app.config import HOST, PORT, PROJECT_ROOT
from app.downloader import DownloadRefused, get_video_info, run_download
from app.jobs import JobStore, TooManyJobs, store as default_store
from app.schemas import InfoRequest, InfoResponse, JobCreated, JobRequest
from app.security import InvalidYouTubeURL, validate_youtube_url

_log = logging.getLogger(__name__)

# Interval in seconds between background cleanups of expired download jobs.
CLEANUP_INTERVAL_SECONDS = 60

# Browser Origin header values allowed to call local API endpoints.
ALLOWED_ORIGINS = frozenset({f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"})

# Delay in seconds between progress checks in the Server-Sent Events stream.
EVENT_POLL_SECONDS = 0.5

# Number of unchanged polling ticks before emitting an SSE keep-alive comment.
KEEPALIVE_AFTER_TICKS = 20

# Job statuses that represent an in-progress download job.
ACTIVE_STATUSES = ("queued", "downloading", "merging")

# Job statuses that represent a completed or failed download job.
FINAL_STATUSES = ("finished", "failed")

# MIME content types mapped by supported output video file extension.
MEDIA_TYPES = {
    ".mkv": "video/x-matroska",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}

# Directory containing the frontend HTML page and static assets.
FRONTEND_DIR = PROJECT_ROOT / "frontend"

# Security and cache-control headers sent with the main HTML page.
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    # Restrict script, style, image, frame, and network sources on the HTML page.
    "Content-Security-Policy": "default-src 'self'; img-src 'self' https://*.ytimg.com; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
}

# External command-line programs required at startup and how to install them.
REQUIRED_PROGRAMS = (
    ("ffmpeg", "Install it with: brew install ffmpeg"),
    ("ffprobe", "It comes with ffmpeg. Install it with: brew install ffmpeg"),
    ("node", "Install Node.js 22 or newer, for example with: brew install node"),
)


# Verify that all required external programs are available on PATH.
def check_environment(which=shutil.which) -> None:
    missing_lines = []
    for name, hint in REQUIRED_PROGRAMS:
        if which(name) is None:
            missing_lines.append(
                f"Required program '{name}' was not found on this computer. {hint}"
            )
    if missing_lines:
        raise RuntimeError("\n".join(missing_lines))
    return None


# Raise RuntimeError if something is already listening on the given host and port.
def check_port_free(host: str = HOST, port: int = PORT) -> None:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        probe.bind((host, port))
    except OSError:
        raise RuntimeError(
            f"Port {port} is already in use. Is ytdl-app already running in another window?"
        ) from None
    finally:
        probe.close()
    return None


# Periodically remove expired jobs and their download folders in the background.
async def _cleanup_loop(
    job_store: JobStore, interval: float = CLEANUP_INTERVAL_SECONDS
) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await asyncio.to_thread(job_store.cleanup_expired)
        except Exception:
            _log.exception("Cleanup failed")


# Create and configure the FastAPI application instance with lifecycle hooks and host filtering.
def create_app(
    job_store: JobStore = default_store,
    run_checks: bool = True,
    info_fetcher=get_video_info,
    download_runner=run_download,
) -> FastAPI:
    # Run startup checks, clear old downloads, and run the background cleanup loop while active.
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        if run_checks:
            check_environment()
        await asyncio.to_thread(job_store.clear_downloads_dir)
        task = asyncio.create_task(_cleanup_loop(job_store))
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    application = FastAPI(
        title="ytdl-app",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    application.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost"],
    )

    # Reject browser requests whose Origin header is not from the local app origin.
    def require_local_origin(request: Request) -> None:
        origin = request.headers.get("origin")
        if origin is not None and origin not in ALLOWED_ORIGINS:
            raise HTTPException(
                status_code=403, detail="Request origin is not allowed."
            )
        return None

    # Fetch video title, thumbnail, duration, and available quality options for a YouTube URL.
    @application.post("/api/info", response_model=InfoResponse)
    def get_info(
        body: InfoRequest, _: None = Depends(require_local_origin)
    ) -> InfoResponse:
        try:
            return info_fetcher(body.url)
        except DownloadRefused as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    # Validate a YouTube URL, create a queued download job, and start downloading in the background.
    @application.post("/api/jobs", response_model=JobCreated, status_code=202)
    def create_job(
        body: JobRequest,
        background: BackgroundTasks,
        _: None = Depends(require_local_origin),
    ) -> JobCreated:
        try:
            clean_url = validate_youtube_url(body.url)
        except InvalidYouTubeURL as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        try:
            job_id = job_store.create_job()
        except TooManyJobs as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

        background.add_task(
            download_runner,
            job_store,
            job_id,
            clean_url,
            body.height,
            start_seconds=body.start_seconds,
            end_seconds=body.end_seconds,
        )
        return JobCreated(job_id=job_id)

    # Stream job progress updates for a download job via Server-Sent Events.
    @application.get("/api/jobs/{job_id}/events")
    async def job_events(job_id: str) -> StreamingResponse:
        if job_store.get_progress(job_id) is None:
            raise HTTPException(status_code=404, detail="Job not found.")

        # Yield serialized job progress events until the job finishes, fails, or disappears.
        async def event_stream():
            last = None
            idle = 0
            while True:
                progress = job_store.get_progress(job_id)
                if progress is None:
                    break
                if progress.status in ACTIVE_STATUSES and job_store.has_timed_out(
                    job_id
                ):
                    await asyncio.to_thread(
                        job_store.fail,
                        job_id,
                        "The download took too long and was stopped.",
                    )
                    progress = job_store.get_progress(job_id)
                    if progress is None:
                        break
                payload = progress.model_dump_json()
                if payload != last:
                    last = payload
                    idle = 0
                    yield f"data: {payload}\n\n"
                else:
                    idle += 1
                    if idle >= KEEPALIVE_AFTER_TICKS:
                        idle = 0
                        yield ": keep-alive\n\n"
                if progress.status in FINAL_STATUSES:
                    break
                await asyncio.sleep(EVENT_POLL_SECONDS)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    # Serve the finished video file for download with safe content headers.
    @application.get("/api/jobs/{job_id}/file")
    def job_file(job_id: str) -> FileResponse:
        result = job_store.get_file(job_id)
        if result is None:
            raise HTTPException(status_code=404, detail="File not found.")
        path, filename = result
        media_type = MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")
        return FileResponse(
            path,
            filename=filename,
            media_type=media_type,
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
        )

    application.mount(
        "/static",
        StaticFiles(directory=str(FRONTEND_DIR / "static")),
        name="static",
    )

    # Serve the single-page web interface with strict security and no-store headers.
    @application.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(
            FRONTEND_DIR / "index.html",
            media_type="text/html; charset=utf-8",
            headers=PAGE_HEADERS,
        )

    return application


# Default FastAPI application object served by uvicorn.
app = create_app()

if __name__ == "__main__":
    if HOST != "127.0.0.1":
        raise SystemExit("Refusing to start: HOST in config.py must be 127.0.0.1.")
    try:
        check_environment()
        check_port_free()
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    _log.info("Open http://127.0.0.1:%s in your browser. Press Ctrl+C to stop.", PORT)
    uvicorn.run(app, host=HOST, port=PORT)
