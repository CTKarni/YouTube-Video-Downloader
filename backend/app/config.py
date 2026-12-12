from pathlib import Path

# Local loopback address so the server only accepts connections from this machine.
HOST = "127.0.0.1"

# Port number where the local web server listens.
PORT = 8000

# Root directory of the ytdl-app project.
PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Directory where downloaded video files are stored.
DOWNLOADS_DIR = PROJECT_ROOT / "downloads"

# Allowed YouTube hostnames accepted when validating video URLs.
ALLOWED_YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"})

# Maximum allowed video length in seconds (2 hours).
MAX_VIDEO_DURATION_SECONDS = 7200

# Maximum allowed size in bytes for a single downloaded file (8 GiB).
MAX_FILE_SIZE_BYTES = 8 * 1024**3

# Minimum free disk space in bytes required before starting a download (2 GiB).
MIN_FREE_DISK_BYTES = 2 * 1024**3

# Maximum number of download jobs allowed to run at the same time.
MAX_CONCURRENT_JOBS = 1

# Maximum time in seconds a single download job may run before timing out (1 hour).
JOB_TIMEOUT_SECONDS = 3600

# Time in seconds to keep finished download files before cleanup (30 minutes).
FINISHED_FILE_TTL_SECONDS = 1800

