import logging
import re
import shutil
import unicodedata
from pathlib import Path

import yt_dlp

from app.config import (
    MAX_FILE_SIZE_BYTES,
    MAX_VIDEO_DURATION_SECONDS,
    MIN_FREE_DISK_BYTES,
)
from app.jobs import JobStore
from app.schemas import InfoResponse, QualityOption
from app.security import InvalidYouTubeURL, validate_youtube_url

_log = logging.getLogger(__name__)

# Minimum supported video height in pixels.
MIN_HEIGHT = 144

# Maximum supported video height in pixels (4K).
MAX_HEIGHT = 2160

# True = re-encode at the cut points for exact start/end; False = fast cuts that may be a few seconds off.
EXACT_CUTS = True


# Error raised for problems whose message is safe to show to the user.
class DownloadRefused(Exception):
    pass


# Return a fresh dictionary of base yt-dlp options for each call.
def _base_options() -> dict:
    return {
        "quiet": True,
        "noprogress": True,
        "noplaylist": True,
        "ignoreerrors": False,
        "retries": 3,
        "socket_timeout": 20,
        "js_runtimes": {"node": {}},
    }


# Return True if value is a finite int or float and not a boolean.
def _is_number(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return value == value and abs(value) != float("inf")
    return False


# Return a format's byte size from filesize or filesize_approx, or None if unavailable.
def _format_size(fmt: dict) -> int | float | None:
    filesize = fmt.get("filesize")
    if _is_number(filesize):
        return filesize
    approx = fmt.get("filesize_approx")
    if _is_number(approx):
        return approx
    return None


# Build a sorted list of selectable QualityOption objects from a yt-dlp info dictionary.
def build_quality_options(info: dict) -> list[QualityOption]:
    formats = info.get("formats") if isinstance(info, dict) else None
    if not isinstance(formats, (list, tuple)):
        return []

    best_by_height: dict[
        int, tuple[tuple[bool, int | float], int | float | None, dict]
    ] = {}
    best_audio: tuple[tuple[bool, int | float], int | float | None] | None = None

    for fmt in formats:
        if not isinstance(fmt, dict):
            continue

        vcodec = fmt.get("vcodec")
        acodec = fmt.get("acodec")

        if isinstance(vcodec, str) and vcodec != "none":
            height = fmt.get("height")
            if (
                isinstance(height, int)
                and not isinstance(height, bool)
                and MIN_HEIGHT <= height <= MAX_HEIGHT
            ):
                raw_tbr = fmt.get("tbr")
                tbr = raw_tbr if _is_number(raw_tbr) else 0
                video_size = _format_size(fmt)
                score = (video_size is not None, tbr)
                existing = best_by_height.get(height)
                if existing is None or score > existing[0]:
                    best_by_height[height] = (score, video_size, fmt)
        elif vcodec == "none" and isinstance(acodec, str) and acodec != "none":
            raw_abr = fmt.get("abr")
            abr = raw_abr if _is_number(raw_abr) else 0
            audio_size = _format_size(fmt)
            score = (audio_size is not None, abr)
            if best_audio is None or score > best_audio[0]:
                best_audio = (score, audio_size)

    best_audio_size = best_audio[1] if best_audio is not None else None

    options: list[QualityOption] = []
    for height in sorted(best_by_height):
        _, video_size, fmt = best_by_height[height]
        acodec = fmt.get("acodec")
        has_audio = isinstance(acodec, str) and acodec != "none"

        if video_size is None:
            estimated_size = None
        elif has_audio or best_audio_size is None:
            estimated_size = int(video_size)
        else:
            estimated_size = int(video_size + best_audio_size)

        label = "4K" if height == 2160 else f"{height}p"
        options.append(
            QualityOption(
                height=height,
                label=label,
                estimated_size_bytes=estimated_size,
            )
        )

    return options


# Sanitize a video title and extension into a safe bounded filename.
def make_safe_filename(title: str | None, ext: str) -> str:
    if not isinstance(ext, str) or re.fullmatch(r"[a-z0-9]{2,5}", ext) is None:
        raise ValueError("Invalid file extension.")

    raw_title = title if isinstance(title, str) else ""
    normalized = unicodedata.normalize("NFC", raw_title)

    kept_chars = [
        ch
        if unicodedata.category(ch).startswith(("L", "N", "M")) or ch in " -_()."
        else " "
        for ch in normalized
    ]
    name = re.sub(r"\s+", " ", "".join(kept_chars)).strip(" ._-")

    while len(name.encode("utf-8")) > 120:
        name = name[:-1]
    name = name.rstrip(" ._-")

    if not name:
        name = "video"

    return f"{name}.{ext}"


# Validate extracted yt-dlp video metadata and raise DownloadRefused on unsupported videos.
def check_video_info(info: dict) -> None:
    if not isinstance(info, dict):
        raise DownloadRefused("Could not read this video.")

    if info.get("_type", "video") != "video":
        raise DownloadRefused("This link is not a single video.")

    if info.get("is_live") or info.get("live_status") in (
        "is_live",
        "is_upcoming",
        "post_live",
    ):
        raise DownloadRefused("Live streams and premieres are not supported.")

    duration = info.get("duration")
    if not _is_number(duration) or duration <= 0:
        raise DownloadRefused("Could not find the video length.")

    if duration > MAX_VIDEO_DURATION_SECONDS:
        raise DownloadRefused(
            "This video is longer than 2 hours, which is over the limit."
        )

    if not build_quality_options(info):
        raise DownloadRefused(
            "No downloadable video qualities were found. YouTube may be blocking the request, or yt-dlp may be out of date."
        )


# Build an InfoResponse schema object from a validated yt-dlp info dictionary.
def build_info_response(info: dict) -> InfoResponse:
    title = str(info.get("title") or "Untitled")[:200]
    raw_thumbnail = info.get("thumbnail")
    thumbnail_url = (
        raw_thumbnail
        if isinstance(raw_thumbnail, str) and raw_thumbnail.startswith("https://")
        else None
    )
    return InfoResponse(
        title=title,
        thumbnail_url=thumbnail_url,
        duration_seconds=int(info["duration"]),
        qualities=build_quality_options(info),
    )


# Validate a YouTube URL, fetch its metadata via yt-dlp without downloading, and return InfoResponse.
def get_video_info(url: str) -> InfoResponse:
    try:
        clean_url = validate_youtube_url(url)
    except InvalidYouTubeURL as exc:
        raise DownloadRefused(str(exc)) from exc

    options = _base_options()
    options["skip_download"] = True

    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(clean_url, download=False)
    except Exception:
        _log.exception("Could not read video info")
        raise DownloadRefused(
            "Could not read this video. It may be private, removed or age-restricted, or YouTube may be blocking the request. Check the server console for details."
        ) from None

    check_video_info(info)
    return build_info_response(info)


# Private exception raised inside progress hooks to stop an active download.
class _Abort(Exception):
    pass


# Return the first expected regular non-symlink video file in folder, or None.
def _find_output_file(folder: Path, video_id: str) -> Path | None:
    for name in (f"{video_id}.mkv", f"{video_id}.mp4", f"{video_id}.webm"):
        candidate = folder / name
        if not candidate.is_symlink() and candidate.is_file():
            return candidate
    return None


# Download a validated YouTube video at the requested height while tracking job progress and limits.
def run_download(
    store: JobStore,
    job_id: str,
    url: str,
    height: int,
    *,
    max_bytes: int = MAX_FILE_SIZE_BYTES,
    min_free_bytes: int = MIN_FREE_DISK_BYTES,
    info_fetcher=get_video_info,
    ydl_factory=yt_dlp.YoutubeDL,
    start_seconds: int | None = None,
    end_seconds: int | None = None,
) -> None:
    job_folder = store.job_dir(job_id)

    try:
        if (
            not isinstance(height, int)
            or isinstance(height, bool)
            or not (MIN_HEIGHT <= height <= MAX_HEIGHT)
        ):
            store.fail(job_id, "Unsupported video quality.")
            return

        try:
            clean_url = validate_youtube_url(url)
        except InvalidYouTubeURL as exc:
            store.fail(job_id, str(exc))
            return

        try:
            response = info_fetcher(clean_url)
        except DownloadRefused as exc:
            store.fail(job_id, str(exc))
            return

        # Resolve and check the optional clip range against the video length.
        clip_range: tuple[int, int] | None = None
        if start_seconds is not None or end_seconds is not None:
            duration = response.duration_seconds
            effective_start = start_seconds or 0
            effective_end = end_seconds if end_seconds is not None else duration
            if effective_end > duration:
                effective_end = duration
            if effective_start < 0 or effective_start >= effective_end:
                store.fail(
                    job_id,
                    "The start time must be before the end time, and inside the video.",
                )
                return
            clip_range = (effective_start, effective_end)

        selected_quality = next(
            (q for q in response.qualities if q.height == height),
            None,
        )
        if selected_quality is None:
            store.fail(job_id, "That quality is not available for this video.")
            return

        # Scale the size estimate to the clip so checks and progress reflect the trim.
        estimated_size = selected_quality.estimated_size_bytes
        if clip_range is not None and estimated_size is not None:
            estimated_size = int(
                estimated_size
                * (clip_range[1] - clip_range[0])
                / response.duration_seconds
            )

        if estimated_size is not None and estimated_size > max_bytes:
            store.fail(job_id, "This quality is bigger than the file size limit.")
            return

        free = shutil.disk_usage(job_folder).free
        estimate = estimated_size or 0
        if free - estimate < min_free_bytes:
            store.fail(job_id, "Not enough free disk space.")
            return

        store.update_progress(job_id, "downloading", 0.0, "Starting...")

        abort_reason: list[str | None] = [None]
        downloaded: dict[object, int | float] = {}

        def progress_hook(d: dict) -> None:
            p = store.get_progress(job_id)
            if p is None or p.status in ("finished", "failed"):
                reason = "The download was cancelled."
                abort_reason[0] = reason
                raise _Abort(reason)
            if store.has_timed_out(job_id):
                reason = "The download took too long and was stopped."
                abort_reason[0] = reason
                raise _Abort(reason)

            if d.get("status") == "downloading":
                filename = d.get("filename")
                downloaded_bytes = d.get("downloaded_bytes")
                if _is_number(downloaded_bytes):
                    downloaded[filename] = downloaded_bytes

                total_done = sum(downloaded.values())
                if total_done > max_bytes:
                    reason = "The download grew past the file size limit and was stopped."
                    abort_reason[0] = reason
                    raise _Abort(reason)

                if estimate > 0:
                    percent = total_done / estimate * 100
                else:
                    total = (
                        d.get("total_bytes")
                        or d.get("total_estimate_bytes")
                        or d.get("total_bytes_estimate")
                    )
                    if _is_number(total) and total > 0 and _is_number(downloaded_bytes):
                        percent = downloaded_bytes / total * 100
                    else:
                        percent = 0.0

                percent = max(0.0, min(99.0, float(percent)))
                store.update_progress(job_id, "downloading", percent)

        def postprocessor_hook(d: dict) -> None:
            if d.get("status") == "started":
                store.update_progress(
                    job_id, "merging", 99.0, "Merging video and audio..."
                )

        options = _base_options()
        options["format"] = f"bestvideo[height<={height}]+bestaudio/best[height<={height}]"
        options["merge_output_format"] = "mkv"
        options["paths"] = {"home": str(job_folder)}
        options["outtmpl"] = {"default": "%(id)s.%(ext)s"}
        options["progress_hooks"] = [progress_hook]
        options["postprocessor_hooks"] = [postprocessor_hook]
        if clip_range is not None:
            clip_start, clip_end = clip_range

            # Return the requested clip range in the structure yt-dlp expects.
            def _download_ranges(info_dict: dict, ydl: object) -> list[dict[str, int]]:
                return [{"start_time": clip_start, "end_time": clip_end}]

            options["download_ranges"] = _download_ranges
            options["force_keyframes_at_cuts"] = EXACT_CUTS

        try:
            with ydl_factory(options) as ydl:
                ydl.download([clean_url])
        except Exception:
            if abort_reason[0] is not None:
                store.fail(job_id, abort_reason[0])
                return
            raise

        if abort_reason[0] is not None:
            store.fail(job_id, abort_reason[0])
            return

        video_id = clean_url.split("v=", 1)[1]
        output = _find_output_file(job_folder, video_id)
        if output is None:
            store.fail(job_id, "The download finished but no video file was found.")
            return

        # Reject empty output files before finishing the job.
        if output.stat().st_size == 0:
            store.fail(
                job_id,
                "The download produced an empty file. Try another quality, or download the full video and trim it in your editor.",
            )
            return

        if output.stat().st_size > max_bytes:
            store.fail(job_id, "The finished file is bigger than the size limit.")
            return

        ext = output.suffix.lstrip(".").lower()
        try:
            filename = make_safe_filename(response.title, ext)
        except ValueError:
            filename = make_safe_filename(response.title, "mkv")

        try:
            store.finish(job_id, output, filename)
        except ValueError:
            _log.exception("Download failed")
            store.fail(
                job_id, "The download failed. Check the server console for details."
            )
    except Exception:
        _log.exception("Download failed")
        store.fail(
            job_id, "The download failed. Check the server console for details."
        )
