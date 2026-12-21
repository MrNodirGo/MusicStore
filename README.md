---
title: ClaftarMusic
emoji: 🎵
colorFrom: indigo
colorTo: purple
sdk: docker
app_port: 10000
pinned: false
---

# ClaftarMusic

Telegram music assistant bot built with aiogram 3.x, yt-dlp, FFmpeg and aiohttp.
The Docker image runs on **Render Free Web Service** (512 MB RAM, ephemeral disk).

## Deploy on Render (Docker Web Service)

1. Push this repository to GitHub (never commit `.env` or `cookies.txt`).
2. Render Dashboard → **New → Web Service** → connect the repo.
3. Settings:
   - **Runtime:** Docker (uses the repo `Dockerfile`)
   - **Instance Type:** Free
   - **Health Check Path:** `/health`
   - **Port:** Render injects `PORT` automatically; the app binds `0.0.0.0:$PORT`
     and also defaults to `10000` locally.
4. **Environment → Environment Variables** (secrets):
   - `BOT_TOKEN` (required)
   - `AUDD_API_TOKEN` (audio recognition, optional)
   - `GENIUS_API_TOKEN` (lyrics lookup, optional)
   - `LYRICS_FALLBACK_PROVIDER=lyrics.ovh` (optional)
   - `ACRCLOUD_HOST`, `ACRCLOUD_ACCESS_KEY`, `ACRCLOUD_ACCESS_SECRET` (optional)
   - `YTDLP_COOKIES_BASE64` (optional, base64 of a Netscape `cookies.txt` for
     bot-check / age-restricted videos) or `YTDLP_COOKIES_FILE` (path to a
     mounted cookies file). Never hardcode cookies.
   - `EPHEMERAL_STORAGE=1` (already the default in the image and auto-enabled
     when Render's `RENDER` variable is present).
5. Deploy and check the logs for `Health check server listening on
   http://0.0.0.0:<port>/` and `ClaftarMusic started as @...`.

## Health checks

- `GET /` → `200 OK`
- `GET /health` (and `/healthz`) → `200 OK`

## Storage, memory and temp files

- **Ephemeral mode** (`EPHEMERAL_STORAGE=1`, default on Render): downloaded audio
  and video stay only inside per-request `TemporaryDirectory` folders, which are
  deleted in `finally` right after the upload to Telegram. yt-dlp prefers
  lightweight native audio streams (`m4a`/`opus`). Only tiny JSON metadata
  (titles, source URLs and Telegram `file_id`s) is kept under the OS temp dir,
  so effects are rebuilt from the source URL when needed.
- **Persistent mode** (`EPHEMERAL_STORAGE=0`): originals are cached on disk in
  `cache/` (bounded by `CACHE_MAX_MB`, default 1024, 7-day TTL).
- **No external database is required.** All state (browser sessions, media
  cards, metadata) lives in memory or on the ephemeral filesystem and is reset
  when Render restarts the free instance. If you need state or Telegram
  `file_id`s to survive deploys, attach a Render Disk (`cache/`) or add an
  external database (e.g. Postgres/Redis) and move `TrackStore`,
  `BrowserSessionStore`, `MediaCardStore` and the file_id metadata there.
  Storing large media in a database is not recommended — Telegram `file_id`s
  are the cheap persistent layer.

## YouTube / yt-dlp resilience

Bot-check, HTTP 429 rate-limits, geo-blocks and age-restricted videos are
detected in `music.classify_ytdlp_error()` and answered with a clear user
message instead of an unhandled exception. Add cookies via
`YTDLP_COOKIES_BASE64` (or `YTDLP_COOKIES_FILE`) if your server IP gets
challenged.

## Local run (Docker)

```bash
docker build -t claftarmusic .
docker run --rm -p 10000:10000 --env-file .env claftarmusic
```
