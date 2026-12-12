import re
import urllib.parse

from app.config import ALLOWED_YOUTUBE_HOSTS

_MAX_URL_LENGTH = 2048
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_WATCH_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com"})
_SHORTS_HOSTS = frozenset({"youtube.com", "www.youtube.com"})


class InvalidYouTubeURL(ValueError):
    """Raised when a YouTube URL fails validation."""


def validate_youtube_url(raw: str) -> str:
    """Validate a YouTube video URL and return its canonical watch URL."""
    if not isinstance(raw, str):
        raise InvalidYouTubeURL("URL must be a string.")

    cleaned = raw.strip()
    if not cleaned:
        raise InvalidYouTubeURL("URL cannot be empty.")
    if len(cleaned) > _MAX_URL_LENGTH:
        raise InvalidYouTubeURL("URL must be at most 2048 characters.")

    if "\\" in cleaned:
        raise InvalidYouTubeURL("URL must not contain backslash characters.")
    if any(ch.isspace() for ch in cleaned):
        raise InvalidYouTubeURL("URL must not contain whitespace.")
    if any(ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in cleaned):
        raise InvalidYouTubeURL("URL must not contain control characters.")

    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError as exc:
        raise InvalidYouTubeURL("URL could not be parsed.") from exc

    if parsed.scheme != "https":
        raise InvalidYouTubeURL("URL must use the https scheme.")

    if parsed.username is not None or parsed.password is not None:
        raise InvalidYouTubeURL("URL must not contain a username or password.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise InvalidYouTubeURL("URL contains an invalid port.") from exc

    if port not in (None, 443):
        raise InvalidYouTubeURL("URL port must be omitted or 443.")

    hostname = parsed.hostname.lower() if parsed.hostname is not None else ""
    if hostname not in ALLOWED_YOUTUBE_HOSTS:
        raise InvalidYouTubeURL("URL host is not an allowed YouTube domain.")

    if hostname in _WATCH_HOSTS and parsed.path == "/watch":
        query_params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        v_values = query_params.get("v")
        if not v_values or len(v_values) != 1:
            raise InvalidYouTubeURL("Watch URL must contain exactly one 'v' query parameter.")
        video_id = v_values[0]
    elif hostname == "youtu.be":
        segments = parsed.path.split("/")
        if len(segments) != 2 or segments[0] != "":
            raise InvalidYouTubeURL("Short youtu.be URL must contain only a single video ID path.")
        video_id = segments[1]
    elif hostname in _SHORTS_HOSTS:
        segments = parsed.path.split("/")
        if len(segments) != 3 or segments[0] != "" or segments[1] != "shorts":
            raise InvalidYouTubeURL("Unsupported YouTube URL path.")
        video_id = segments[2]
    else:
        raise InvalidYouTubeURL("Unsupported YouTube URL shape.")

    if _VIDEO_ID_RE.fullmatch(video_id) is None:
        raise InvalidYouTubeURL("Invalid YouTube video ID.")

    return f"https://www.youtube.com/watch?v={video_id}"

