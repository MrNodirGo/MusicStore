"""Shared configuration for ClaftarMusic."""

from __future__ import annotations

import base64
import binascii
import logging
import os
import shutil
import tempfile
import threading
from pathlib import Path

from dotenv import load_dotenv

logger = logging.getLogger("claftar.config")

BASE_DIR = Path(__file__).resolve().parent
BOT_USERNAME = "claftarmusic_bot"


def load_environment() -> None:
    """Load D:\\MusicStore\\.env without overriding real environment variables."""
    load_dotenv(dotenv_path=BASE_DIR / ".env")


# Make .env values (e.g. EPHEMERAL_STORAGE, PORT, cookies) visible to the
# module-level settings below. Real environment variables always win.
load_environment()


def _env_flag(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in {"0", "false", "no", "off"}


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Invalid %s=%r; using %d", name, raw, default)
        return default
    return value if value >= minimum else max(minimum, default)


# Render (and similar PaaS) containers have an ephemeral filesystem and a small
# RAM budget. RENDER=1 is set automatically by Render; EPHEMERAL_STORAGE can
# also be forced explicitly. In ephemeral mode downloaded media is only kept
# inside per-request temporary directories (deleted right after upload) and
# the cache directory holds small JSON metadata (Telegram file_ids) only.
RENDER_RUNTIME = bool(os.getenv("RENDER") or os.getenv("RENDER_EXTERNAL_URL"))
EPHEMERAL_STORAGE = _env_flag("EPHEMERAL_STORAGE", RENDER_RUNTIME)


def _default_cache_dir() -> Path:
    override = (os.getenv("CACHE_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    if EPHEMERAL_STORAGE:
        # Keep tiny metadata files out of the app folder; the OS temp dir is
        # wiped when the instance is replaced.
        return Path(tempfile.gettempdir()) / "claftarmusic_cache"
    return BASE_DIR / "cache"


# Downloaded originals are cached here by URL/content hash (persistent mode)
# so effects never need to re-download or search for a pre-made variant.
CACHE_DIR = _default_cache_dir()
CACHE_MAX_BYTES = _env_int("CACHE_MAX_MB", 256 if EPHEMERAL_STORAGE else 1024) * 1024 * 1024
CACHE_TTL_SECONDS = 7 * 24 * 60 * 60

# Heavy yt-dlp/FFmpeg jobs run in this dedicated thread pool, never on the loop.
MEDIA_WORKERS = _env_int("MEDIA_WORKERS", 2 if EPHEMERAL_STORAGE else 4)
# Cap simultaneous yt-dlp downloads so parallel requests do not starve the
# network/CPU (extra requests wait for a slot and then reuse the cache).
YTDLP_MAX_CONCURRENT_DOWNLOADS = _env_int(
    "YTDLP_MAX_CONCURRENT_DOWNLOADS", 1 if EPHEMERAL_STORAGE else 2
)
YTDLP_CONCURRENT_FRAGMENTS = _env_int("YTDLP_CONCURRENT_FRAGMENTS", 2 if EPHEMERAL_STORAGE else 4)
YTDLP_SOCKET_TIMEOUT = _env_int("YTDLP_SOCKET_TIMEOUT", 30)
# Avoid slow/broken IPv6 routes on this machine; set False if IPv4 is blocked.
YTDLP_FORCE_IPV4 = _env_flag("YTDLP_FORCE_IPV4", True)

# Optional YouTube cookies (never hardcode secrets): either point
# YTDLP_COOKIES_FILE / COOKIES_FILE at a Netscape cookies.txt file, or provide
# its content via YTDLP_COOKIES_BASE64 (base64) / YTDLP_COOKIES (raw text).
_COOKIES_LOCK = threading.Lock()
_COOKIES_TEMP_PATH: Path | None = None

# Telegram Bot API limits: 20 MB for downloads, 50 MB for uploads.
MAX_INPUT_BYTES = 20 * 1024 * 1024
MAX_OUTPUT_BYTES = 50 * 1024 * 1024
# Keep synthesis bounded so a single request cannot exhaust CPU or memory.
MAX_TRACK_SECONDS = 15 * 60
MAX_QUERY_LENGTH = 200

AUDD_ENDPOINT = "https://api.audd.io/"
GENIUS_API_URL = "https://api.genius.com"
LYRICS_OVH_URL = "https://api.lyrics.ovh/v1"
HTTP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36 ClaftarMusic/1.0"
)


def get_bot_token() -> str:
    load_environment()
    return (os.getenv("BOT_TOKEN") or "").strip()


def audd_api_key() -> str:
    """AudD token from AUDD_API_TOKEN (legacy AUDD_API_KEY also accepted)."""
    load_environment()
    return (os.getenv("AUDD_API_TOKEN") or os.getenv("AUDD_API_KEY") or "").strip()


def genius_api_token() -> str:
    load_environment()
    raw = (os.getenv("GENIUS_API_TOKEN") or "").strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {"'", '"'}:
        raw = raw[1:-1].strip()
    return raw


def lyrics_fallback_provider() -> str:
    """Optional fallback lyrics provider configured via env (e.g. lyrics.ovh)."""
    load_environment()
    return (os.getenv("LYRICS_FALLBACK_PROVIDER") or "").strip().lower()


def acrcloud_credentials() -> tuple[str, str, str] | None:
    """Optional ACRCloud fingerprinting hook: (host, access_key, secret)."""
    load_environment()
    host = (os.getenv("ACRCLOUD_HOST") or "").strip().removeprefix("https://").rstrip("/")
    access_key = (os.getenv("ACRCLOUD_ACCESS_KEY") or "").strip()
    access_secret = (os.getenv("ACRCLOUD_ACCESS_SECRET") or "").strip()
    if host and access_key and access_secret:
        return host, access_key, access_secret
    return None


def ytdlp_cookies_file() -> str | None:
    """Return a cookies.txt path for yt-dlp, or None when cookies are unused.

    Sources (first match wins), no secrets are stored in the repository:
      1. YTDLP_COOKIES_FILE / COOKIES_FILE: path to an existing cookies.txt
      2. YTDLP_COOKIES_BASE64: base64-encoded Netscape cookies.txt content
      3. YTDLP_COOKIES: raw Netscape cookies.txt content
    """
    global _COOKIES_TEMP_PATH
    load_environment()
    for name in ("YTDLP_COOKIES_FILE", "COOKIES_FILE"):
        raw_path = (os.getenv(name) or "").strip().strip('"')
        if not raw_path:
            continue
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = BASE_DIR / candidate
        if candidate.is_file():
            return str(candidate)
        logger.warning("%s points to a missing file; ignoring cookies", name)

    raw_b64 = (os.getenv("YTDLP_COOKIES_BASE64") or "").strip()
    raw_text = (os.getenv("YTDLP_COOKIES") or "").strip()
    if not raw_b64 and not raw_text:
        return None

    content: str
    if raw_b64:
        try:
            content = base64.b64decode(raw_b64, validate=False).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            logger.warning("YTDLP_COOKIES_BASE64 could not be decoded; ignoring cookies")
            return None
    else:
        content = raw_text.replace("\\n", "\n")
    if not content.strip():
        return None

    with _COOKIES_LOCK:
        if _COOKIES_TEMP_PATH is None or not _COOKIES_TEMP_PATH.is_file():
            fd, temp_name = tempfile.mkstemp(prefix="claftar_cookies_", suffix=".txt")
            try:
                os.chmod(temp_name, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
                if not content.endswith("\n"):
                    handle.write("\n")
            _COOKIES_TEMP_PATH = Path(temp_name)
        return str(_COOKIES_TEMP_PATH)


def find_ffmpeg() -> tuple[str | None, str | None]:
    """Return (ffmpeg, ffprobe) paths from PATH, or None for anything missing."""
    return shutil.which("ffmpeg"), shutil.which("ffprobe")
