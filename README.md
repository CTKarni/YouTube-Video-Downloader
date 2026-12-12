# ytdl-app

A free, private YouTube downloader that runs only on your own Mac.

## What you need

- macOS
- Homebrew
- Python 3.11
- ffmpeg and Node.js (install both with Homebrew):

```bash
brew install ffmpeg node
```

## First-time setup

Run these commands from the project root folder. Keep paths in quotes if your folder path has spaces or brackets (for example, `cd "/path/to/ytdl-app"`):

```bash
python3 -m venv .venv
.venv/bin/pip install -r backend/requirements.txt
```

## Run it

From the project root folder, start the app:

```bash
cd backend && ../.venv/bin/python -m app.main
```

Then open http://127.0.0.1:8000 in a browser. Stop the app with Ctrl+C.

## How to use

1. Paste a link.
2. Click **Get video**.
3. Choose a quality.
4. Click **Start download**.
5. Click **Save video**.

## Good to know

- Only `127.0.0.1` is allowed.
- Only one download runs at a time.
- Videos can be up to 2 hours long and up to 8 GB.
- At least 2 GB of free disk space is kept.
- Finished files are deleted after 30 minutes, and the downloads folder is cleared when the app starts.
- Output is `.mkv` (play it in VLC; QuickTime may not play AV1).
- Expect about 7 seconds of "preparing" before a download starts.
- The progress bar is approximate.
- The app refuses to start if `ffmpeg`, `ffprobe`, or `node` is missing, or if port 8000 is busy.

## Run the tests

From the project root folder, run:

```bash
cd backend && ../.venv/bin/python -m pytest tests -q
```

## Responsible use

Use this only for videos you own, videos with a Creative Commons license, or personal offline viewing. You are responsible for how you use it.
