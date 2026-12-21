"""Media services for ClaftarMusic.

Handles yt-dlp downloads, FFmpeg audio extraction and variants, AudD
recognition, Genius lyrics, and the short-lived callback session store.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import weakref
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import aiohttp
import yt_dlp
from yt_dlp.utils import DownloadError as YtDlpDownloadError

from config import (
    AUDD_ENDPOINT,
    CACHE_DIR,
    CACHE_MAX_BYTES,
    CACHE_TTL_SECONDS,
    EPHEMERAL_STORAGE,
    GENIUS_API_URL,
    HTTP_USER_AGENT,
    LYRICS_OVH_URL,
    MAX_OUTPUT_BYTES,
    lyrics_fallback_provider,
    MAX_TRACK_SECONDS,
    MEDIA_WORKERS,
    YTDLP_CONCURRENT_FRAGMENTS,
    YTDLP_FORCE_IPV4,
    YTDLP_MAX_CONCURRENT_DOWNLOADS,
    YTDLP_SOCKET_TIMEOUT,
    find_ffmpeg,
    ytdlp_cookies_file,
)
from texts import (
    ERR_AUDIO_EXTRACT,
    ERR_FFMPEG,
    ERR_TOO_BIG,
    ERR_TOO_LONG,
    ERR_VARIANT,
    ERR_YTDLP_AGE,
    ERR_YTDLP_BOTCHECK,
    ERR_YTDLP_GEO,
    ERR_YTDLP_RATE_LIMIT,
)

logger = logging.getLogger("claftar.music")

# All yt-dlp and FFmpeg calls are submitted to this pool so the aiogram event
# loop stays free to answer other users while media is being processed.
MEDIA_EXECUTOR = ThreadPoolExecutor(
    max_workers=MEDIA_WORKERS, thread_name_prefix="claftar-media"
)


async def run_media_job(func: Any, /, *args: Any, **kwargs: Any) -> Any:
    """Run a blocking media function in the dedicated thread pool."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        MEDIA_EXECUTOR, functools.partial(func, *args, **kwargs)
    )


# At most this many yt-dlp downloads run at once; extra requests block inside
# the media thread pool (never on the event loop) and then reuse the cache.
YTDLP_SEMAPHORE = threading.BoundedSemaphore(max(1, YTDLP_MAX_CONCURRENT_DOWNLOADS))


@dataclass
class RequestTimings:
    """Per-request timings aggregated into one concise TIMING log line."""

    cache_key: str = ""
    url_hash: str = ""
    extract_s: float = 0.0
    audd_s: float = 0.0
    genius_s: float = 0.0
    download_s: float = 0.0
    ffmpeg_s: float = 0.0
    upload_s: float = 0.0
    cache_hit: bool = False
    started_at: float = field(default_factory=time.perf_counter)

    def log(self) -> None:
        digest = self.url_hash or (self.cache_key[:12] if self.cache_key else "none")
        total_s = time.perf_counter() - self.started_at
        logger.info(
            "TIMING request url_hash=%s extract_s=%.3f audd_s=%.3f genius_s=%.3f "
            "download_s=%.3f ffmpeg_s=%.3f upload_s=%.3f total_s=%.3f cache_hit=%s",
            digest,
            self.extract_s,
            self.audd_s,
            self.genius_s,
            self.download_s,
            self.ffmpeg_s,
            self.upload_s,
            total_s,
            "true" if self.cache_hit else "false",
        )


def shutdown_media_executor(*, wait: bool = False) -> None:
    MEDIA_EXECUTOR.shutdown(wait=wait, cancel_futures=True)


URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
SUPPORTED_HOSTS = (
    "youtube.com",
    "youtu.be",
    "instagram.com",
    "tiktok.com",
    "snapchat.com",
    "likee.video",
    "likee.com",
    "pinterest.com",
    "pin.it",
    "threads.net",
    "threads.com",
    "soundcloud.com",
)

# 44.1 kHz stereo MP3 is the common baseline for every FFmpeg effect below.
class MediaError(Exception):
    """A processing problem with a user-safe Uzbek message."""


class RecognitionError(Exception):
    """AudD could not be reached or returned an error."""


class LyricsError(Exception):
    """Genius could not be reached or returned an error."""


class CommandError(Exception):
    """An FFmpeg/ffprobe subprocess failed."""


@dataclass(frozen=True)
class Variant:
    code: str
    label: str
    kind: str  # "original", "audio", or "lyrics"
    audio_filter: str | None = None


VARIANTS: tuple[Variant, ...] = (
    Variant("orig", "💿 Original", "original"),
    Variant(
        "slow",
        "🐢 Slowed",
        "audio",
        "asetrate=44100*0.82,aresample=44100",
    ),
    Variant(
        "rev",
        "🌊 Reverb",
        "audio",
        "aecho=0.8:0.88:60|120:0.4|0.25",
    ),
    Variant(
        "night",
        "⚡ Nightcore",
        "audio",
        "asetrate=44100*1.25,aresample=44100",
    ),
    Variant(
        "remix",
        "🎚️ Remix",
        "audio",
        "bass=g=7:f=110:w=0.6,stereotools=mlev=1.15,"
        "aecho=0.6:0.5:40:0.2",
    ),
    Variant("lyr", "📜 Lyrics", "lyrics"),
)
VARIANTS_BY_CODE: dict[str, Variant] = {variant.code: variant for variant in VARIANTS}


@dataclass(frozen=True)
class AudioFile:
    path: Path
    title: str
    artist: str | None = None
    webpage_url: str | None = None
    cache_key: str = ""
    cache_hit: bool = False
    download_seconds: float = 0.0
    extract_seconds: float = 0.0


@dataclass(frozen=True)
class Recognition:
    title: str
    artist: str | None = None


@dataclass(frozen=True)
class TrackMetadata:
    """Official track identity; source channel is kept separate, never artist."""

    title: str
    artist: str | None = None
    channel: str | None = None
    duration: float | None = None
    webpage_url: str | None = None
    track_id: str | None = None
    source: str = ""

    @property
    def display_title(self) -> str:
        if self.artist:
            return f"{self.artist} - {self.title}"
        return self.title


@dataclass(frozen=True)
class SearchHit:
    title: str
    artist: str | None
    channel: str | None
    duration: float | None
    target: str
    source: str
    webpage_url: str | None = None

    @property
    def display_title(self) -> str:
        if self.artist:
            return f"{self.artist} - {self.title}"
        return self.title


@dataclass(frozen=True)
class TrackProbe:
    metadata: TrackMetadata
    extract_seconds: float = 0.0


@dataclass
class BrowserItem:
    number: int
    title: str
    artist: str | None = None
    channel: str | None = None
    duration: float | None = None
    source: str = ""
    kind: str = "url"  # "url", "search", or "cached"
    target: str = ""
    audio_key: str = ""
    raw: bool = False
    unavailable: bool = False

    @property
    def display_title(self) -> str:
        if self.unavailable:
            return "Not available"
        if self.artist:
            return f"{self.artist} - {self.title}"
        return self.title


@dataclass
class BrowserSession:
    token: str
    cache_key: str
    items: list[BrowserItem]
    identified: str | None = None
    query: str | None = None
    title: str | None = None
    artist: str | None = None
    show_extract: bool = False
    created_at: float = field(default_factory=time.time)
    active: int | None = None


@dataclass
class TrackSession:
    token: str
    title: str
    artist: str | None = None
    cache_key: str = ""
    created_at: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)


class TrackStore:
    """Short-lived callback sessions that point at cached original audio."""

    def __init__(self, *, ttl_seconds: float = 3600, max_sessions: int = 80) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_sessions = max_sessions
        self._items: OrderedDict[str, TrackSession] = OrderedDict()

    def new_token(self) -> str:
        token = secrets.token_hex(5)
        while token in self._items:
            token = secrets.token_hex(5)
        return token

    def put(self, session: TrackSession) -> None:
        self._purge(time.monotonic())
        while self._items and len(self._items) >= self.max_sessions:
            self._items.popitem(last=False)
        self._items[session.token] = session

    def get(self, token: str) -> TrackSession | None:
        self._purge(time.monotonic())
        session = self._items.get(token)
        if session is not None:
            self._items.move_to_end(token)
        return session

    def __len__(self) -> int:
        return len(self._items)

    def _purge(self, now: float) -> None:
        expired = [
            token
            for token, session in self._items.items()
            if now - session.created_at > self.ttl_seconds
        ]
        for token in expired:
            self._items.pop(token, None)


store = TrackStore()
# In-flight work is serialized per (session_id, item_index) only; tapping
# item 1 never blocks items 2..10 and the browser keyboard stays active.
_ITEM_LOCKS: "weakref.WeakValueDictionary[tuple[str, int], asyncio.Lock]" = (
    weakref.WeakValueDictionary()
)
_ITEM_LOCKS_GUARD = threading.Lock()


def browser_item_lock(session_id: str, item_index: int) -> asyncio.Lock:
    """Return the asyncio.Lock scoped to (session_id, item_index)."""
    key = (str(session_id), int(item_index))
    with _ITEM_LOCKS_GUARD:
        lock = _ITEM_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _ITEM_LOCKS[key] = lock
        return lock


class BrowserSessionStore:
    """Persistent browser search sessions keyed by short session_id.

    Results are stored in cache/browser_sessions.json so repeated clicks (even
    after a restart) resolve the same items and reuse the persistent
    (cache_key, item_index) Telegram file_id cache. Expired sessions are purged
    by TTL and the oldest sessions are evicted beyond max_sessions.
    """

    def __init__(self, *, ttl_seconds: float = 6 * 3600, max_sessions: int = 1000) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_sessions = max_sessions
        self._sessions: OrderedDict[str, BrowserSession] = OrderedDict()
        self._loaded = False
        self._guard = threading.RLock()

    def _path(self) -> Path:
        return _cache_dir() / "browser_sessions.json"

    def _item_to_dict(self, item: BrowserItem) -> dict[str, Any]:
        return {
            "number": item.number,
            "title": item.title,
            "artist": item.artist,
            "channel": item.channel,
            "duration": item.duration,
            "source": item.source,
            "kind": item.kind,
            "target": item.target,
            "audio_key": item.audio_key,
            "raw": item.raw,
            "unavailable": item.unavailable,
        }

    def _item_from_dict(self, data: Any) -> BrowserItem | None:
        if not isinstance(data, dict):
            return None
        try:
            number = int(data.get("number"))
        except (TypeError, ValueError):
            return None
        raw_duration = data.get("duration")
        duration = (
            float(raw_duration)
            if isinstance(raw_duration, (int, float))
            and not isinstance(raw_duration, bool)
            else None
        )
        return BrowserItem(
            number=number,
            title=str(data.get("title") or "Not available"),
            artist=str(data["artist"]) if data.get("artist") else None,
            channel=str(data["channel"]) if data.get("channel") else None,
            duration=duration,
            source=str(data.get("source") or ""),
            kind=str(data.get("kind") or "url"),
            target=str(data.get("target") or ""),
            audio_key=str(data.get("audio_key") or ""),
            raw=bool(data.get("raw")),
            unavailable=bool(data.get("unavailable")),
        )

    def _load_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            payload = json.loads(self._path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        raw_sessions = payload.get("sessions") if isinstance(payload, dict) else None
        if not isinstance(raw_sessions, dict):
            return
        for token, data in raw_sessions.items():
            if not isinstance(token, str) or not isinstance(data, dict):
                continue
            raw_items = data.get("items")
            items = [
                item
                for item in (
                    self._item_from_dict(entry)
                    for entry in (raw_items if isinstance(raw_items, list) else [])
                )
                if item is not None
            ]
            if not items:
                continue
            try:
                created_at = float(data.get("created_at") or 0.0)
            except (TypeError, ValueError):
                created_at = 0.0
            active_value = data.get("active")
            self._sessions[token] = BrowserSession(
                token=token,
                cache_key=str(data.get("cache_key") or ""),
                items=items,
                identified=data.get("identified") or None,
                query=data.get("query") or None,
                title=data.get("title") or None,
                artist=data.get("artist") or None,
                show_extract=bool(data.get("show_extract")),
                created_at=created_at,
                active=int(active_value) if isinstance(active_value, int) else None,
            )

    def _save_locked(self) -> None:
        payload = {
            "version": 1,
            "updated_at": time.time(),
            "sessions": {
                token: {
                    "cache_key": session.cache_key,
                    "identified": session.identified,
                    "query": session.query,
                    "title": session.title,
                    "artist": session.artist,
                    "show_extract": session.show_extract,
                    "created_at": session.created_at,
                    "active": session.active,
                    "items": [self._item_to_dict(item) for item in session.items],
                }
                for token, session in self._sessions.items()
            },
        }
        try:
            directory = _ensure_cache_dir()
            with _cache_lock:
                _atomic_write_json(self._path(), payload)
        except OSError:
            logger.warning("Could not persist browser sessions", exc_info=True)

    def _purge_locked(self, now: float) -> bool:
        expired = [
            token
            for token, session in self._sessions.items()
            if now - session.created_at > self.ttl_seconds
        ]
        for token in expired:
            self._sessions.pop(token, None)
        return bool(expired)

    def new_token(self) -> str:
        with self._guard:
            self._load_locked()
            token = secrets.token_hex(4)
            while token in self._sessions:
                token = secrets.token_hex(4)
            return token

    def put(self, session: BrowserSession) -> None:
        with self._guard:
            self._load_locked()
            now = time.time()
            self._purge_locked(now)
            if not session.created_at:
                session.created_at = now
            self._sessions[session.token] = session
            self._sessions.move_to_end(session.token)
            while len(self._sessions) > self.max_sessions:
                self._sessions.popitem(last=False)
            self._save_locked()

    def get(self, token: str) -> BrowserSession | None:
        if not token:
            return None
        with self._guard:
            self._load_locked()
            purged = self._purge_locked(time.time())
            session = self._sessions.get(token)
            if session is not None:
                self._sessions.move_to_end(token)
            elif purged:
                self._save_locked()
            return session

    def delete(self, token: str) -> None:
        with self._guard:
            self._load_locked()
            if self._sessions.pop(token, None) is not None:
                self._save_locked()

    def __len__(self) -> int:
        with self._guard:
            self._load_locked()
            return len(self._sessions)


browser_store = BrowserSessionStore()


# ---------------------------------------------------------------------------
# Original-audio disk cache (D:\MusicStore\cache\<sha256>.<native-ext> + .json)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CacheRecord:
    key: str
    path: Path
    title: str
    artist: str | None = None
    webpage_url: str | None = None

    @property
    def extension(self) -> str:
        return self.path.suffix.lower().lstrip(".") or "mp3"


@dataclass(frozen=True)
class CachedFileId:
    file_id: str
    method: str


FILE_ID_METHODS = {"audio", "voice", "document", "video"}
VIDEO_FILE_ID_METHODS = {"video", "document"}
CACHE_KEY_RE = re.compile(r"^[0-9a-f]{32,128}$")
AUDIO_EXT_RE = re.compile(r"^[a-z0-9]{1,5}$")
_cache_lock = threading.Lock()


def _cache_dir() -> Path:
    return Path(CACHE_DIR)


def _ensure_cache_dir() -> Path:
    directory = _cache_dir()
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _cache_meta_path(key: str) -> Path:
    return _cache_dir() / f"{key}.json"


def _normalize_extension(value: str | None) -> str:
    extension = (value or "").lower().lstrip(".")
    return extension if AUDIO_EXT_RE.fullmatch(extension) else "mp3"


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.debug("Could not remove cache file %s", path, exc_info=True)


def _ytdlp_options(options: dict[str, Any]) -> dict[str, Any]:
    """Attach optional cookies (env/file) to yt-dlp options when configured."""
    cookies = ytdlp_cookies_file()
    if cookies:
        options["cookiefile"] = cookies
    return options


_YTDLP_BOTCHECK_MARKERS = (
    "not a bot",
    "sign in to confirm",
    "use --cookies",
    "cookies-from-browser",
    "login required",
    "please sign in",
    "requires authentication",
)
_YTDLP_RATE_LIMIT_MARKERS = (
    "429",
    "too many requests",
    "rate limit",
    "rate-limit",
    "ratelimit",
)
_YTDLP_GEO_MARKERS = (
    "not available in your country",
    "not available from your location",
    "not available in your region",
    "geo restrict",
    "geo-restrict",
    "georestrict",
    "blocked it in your country",
    "blocked in your country",
    "unavailable in your country",
)
_YTDLP_AGE_MARKERS = (
    "age-restricted",
    "age restricted",
    "confirm your age",
    "inappropriate for some users",
)


def classify_ytdlp_error(exc: BaseException | str, fallback: str) -> MediaError:
    """Map yt-dlp failures (bot check, 429, geo/age block) to a clear reply."""
    text = str(exc or "").lower()
    if any(marker in text for marker in _YTDLP_BOTCHECK_MARKERS):
        return MediaError(ERR_YTDLP_BOTCHECK)
    if any(marker in text for marker in _YTDLP_RATE_LIMIT_MARKERS):
        return MediaError(ERR_YTDLP_RATE_LIMIT)
    if any(marker in text for marker in _YTDLP_GEO_MARKERS):
        return MediaError(ERR_YTDLP_GEO)
    if any(marker in text for marker in _YTDLP_AGE_MARKERS):
        return MediaError(ERR_YTDLP_AGE)
    return MediaError(fallback)


def cache_key_for_url(source: str) -> str:
    return hashlib.sha256(f"url:{source}".encode("utf-8")).hexdigest()


def cache_key_for_file(path: Path) -> str:
    digest = hashlib.sha256(b"content:")
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Normalized URL / track_id alias index (cache/lookup.json)
# ---------------------------------------------------------------------------
# Raw share links differ only by tracking params, youtu.be vs youtube.com,
# /shorts/ vs /watch?v=, etc. Aliases map every normalized form (and the
# YouTube video id) to an existing cache key so fetch_track can answer BEFORE
# yt-dlp is ever invoked.

_TRACKING_QUERY_KEYS = {
    "si",
    "feature",
    "fbclid",
    "gclid",
    "igshid",
    "igsh",
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "pp",
    "ab_channel",
    "ref",
    "ref_src",
    "ref_url",
    "s",
    "t",
    "start",
    "time_continue",
    "app",
    "next",
    "index",
    "is_from_webapp",
    "is_copy_url",
    "_r",
    "share_app_id",
    "timestamp",
    "web_id",
}
_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YOUTUBE_HOSTS = {"youtube.com", "youtu.be", "youtube-nocookie.com"}


def normalize_source(source: str) -> str:
    """Return a canonical alias for a URL, video id link, or search target."""
    raw = " ".join(str(source or "").split())
    if not raw:
        return ""
    if not raw.startswith(("http://", "https://")):
        return "target:" + raw.lower()
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "raw:" + raw
    host = (parts.hostname or "").lower()
    for prefix in ("www.", "m.", "music."):
        if host.startswith(prefix):
            host = host[len(prefix) :]
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    pairs = parse_qsl(parts.query, keep_blank_values=False)

    if host in _YOUTUBE_HOSTS:
        video_id = ""
        if host == "youtu.be":
            candidate = path.lstrip("/").split("/", 1)[0]
            if _YOUTUBE_ID_RE.fullmatch(candidate):
                video_id = candidate
        elif path == "/watch":
            for name, value in pairs:
                if name == "v" and _YOUTUBE_ID_RE.fullmatch(value):
                    video_id = value
                    break
        else:
            match = re.match(
                r"^/(?:shorts|embed|live|v|watch)/([A-Za-z0-9_-]{11})(?:/|$)", path
            )
            if match:
                video_id = match.group(1)
        if video_id:
            return f"track:youtube:{video_id}"

    kept = sorted(
        (name, value)
        for name, value in pairs
        if name.lower() not in _TRACKING_QUERY_KEYS
    )
    return "url:" + urlunsplit(("https", host, path, urlencode(kept), ""))


def track_aliases(source: str) -> list[str]:
    """Aliases for one source: canonical URL/track id plus a short hash."""
    normalized = normalize_source(source)
    if not normalized:
        return []
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:40]
    return [normalized, f"hash:{digest}"]


def _lookup_index_path(directory: Path) -> Path:
    return directory / "lookup.json"


def _read_lookup_locked(directory: Path) -> dict[str, str]:
    try:
        payload = json.loads(
            _lookup_index_path(directory).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return {}
    aliases = payload.get("aliases") if isinstance(payload, dict) else None
    if not isinstance(aliases, dict):
        return {}
    return {
        str(alias): str(key)
        for alias, key in aliases.items()
        if isinstance(alias, str) and isinstance(key, str)
    }


def _write_lookup_locked(directory: Path, aliases: dict[str, str]) -> None:
    _atomic_write_json(
        _lookup_index_path(directory), {"version": 1, "aliases": aliases}
    )


def register_cache_aliases(cache_key: str, *sources: str | None) -> None:
    """Index a cache key under normalized URL/track_id aliases."""
    if not cache_key:
        return
    with _cache_lock:
        directory = _ensure_cache_dir()
        aliases = _read_lookup_locked(directory)
        changed = False
        for source in sources:
            if not source:
                continue
            for alias in track_aliases(str(source)):
                if aliases.get(alias) != cache_key:
                    aliases[alias] = cache_key
                    changed = True
        if changed:
            _write_lookup_locked(directory, aliases)


def lookup_cached_key(source: str) -> str | None:
    """Resolve a normalized URL/track_id alias to a cache key without yt-dlp."""
    if not source:
        return None
    with _cache_lock:
        directory = _cache_dir()
        aliases = _read_lookup_locked(directory)
        for alias in track_aliases(source):
            key = aliases.get(alias)
            if key:
                return key
    return None


def _atomic_copy(source: Path, destination: Path) -> None:
    temp_path = destination.with_name(
        f".{destination.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        shutil.copyfile(source, temp_path)
        os.replace(temp_path, destination)
    finally:
        _safe_unlink(temp_path)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    temp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        temp_path.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        os.replace(temp_path, path)
    finally:
        _safe_unlink(temp_path)


def _read_meta_locked(directory: Path, key: str) -> dict[str, Any] | None:
    try:
        payload = json.loads((directory / f"{key}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _find_audio_locked(
    directory: Path, key: str, meta: dict[str, Any] | None = None
) -> Path | None:
    """Locate <key>.<ext> using metadata first, then any native extension."""
    if meta is not None:
        extension = _normalize_extension(str(meta.get("ext") or ""))
        candidate = directory / f"{key}.{extension}"
        if candidate.is_file():
            return candidate
    for candidate in sorted(directory.glob(f"{key}.*")):
        if not candidate.is_file() or candidate.name.startswith("."):
            continue
        if candidate.suffix.lower() == ".json":
            continue
        extension = candidate.suffix.lower().lstrip(".")
        if AUDIO_EXT_RE.fullmatch(extension):
            return candidate
    return None


def _delete_cache_entry(directory: Path, key: str) -> None:
    _safe_unlink(directory / f"{key}.json")
    for path in list(directory.glob(f"{key}.*")):
        if path.is_file() and path.suffix.lower() != ".json":
            _safe_unlink(path)


def _prune_cache_locked(
    directory: Path, *, now: float, keep_key: str | None = None
) -> None:
    entries: dict[str, tuple[float, int]] = {}
    seen_paths: set[Path] = set()

    for meta_path in list(directory.glob("*.json")):
        key = meta_path.stem
        if not CACHE_KEY_RE.fullmatch(key):
            continue
        meta = _read_meta_locked(directory, key) or {}
        audio_path = _find_audio_locked(directory, key, meta)
        if audio_path is None:
            _safe_unlink(meta_path)
            continue
        try:
            stat = audio_path.stat()
        except OSError:
            _safe_unlink(meta_path)
            continue
        if stat.st_size <= 0 or (
            key != keep_key and now - stat.st_mtime > CACHE_TTL_SECONDS
        ):
            _delete_cache_entry(directory, key)
            continue
        entries[key] = (stat.st_mtime, stat.st_size)
        seen_paths.add(audio_path)

    # Legacy/unreferenced audio files are still valid cache entries.
    for audio_path in list(directory.iterdir()):
        if (
            not audio_path.is_file()
            or audio_path.name.startswith(".")
            or audio_path.suffix.lower() == ".json"
            or audio_path in seen_paths
        ):
            continue
        key = audio_path.name.split(".", 1)[0]
        if not CACHE_KEY_RE.fullmatch(key) or key in entries:
            continue
        try:
            stat = audio_path.stat()
        except OSError:
            continue
        if stat.st_size <= 0 or (
            key != keep_key and now - stat.st_mtime > CACHE_TTL_SECONDS
        ):
            _safe_unlink(audio_path)
            continue
        entries[key] = (stat.st_mtime, stat.st_size)
        seen_paths.add(audio_path)

    total_bytes = sum(size for _, size in entries.values())
    if total_bytes > CACHE_MAX_BYTES:
        for key, (_, size) in sorted(entries.items(), key=lambda item: item[1][0]):
            if total_bytes <= CACHE_MAX_BYTES:
                break
            if key == keep_key:
                continue
            _delete_cache_entry(directory, key)
            entries.pop(key, None)
            total_bytes -= size

    for meta_path in list(directory.glob("*.json")):
        key = meta_path.stem
        if CACHE_KEY_RE.fullmatch(key) and key not in entries:
            _safe_unlink(meta_path)
    for temp_path in list(directory.glob(".*.tmp")):
        try:
            if now - temp_path.stat().st_mtime > 3600:
                _safe_unlink(temp_path)
        except OSError:
            continue


def initialize_cache() -> Path:
    """Create the cache directory, evict excess entries, rebuild alias index."""
    with _cache_lock:
        directory = _ensure_cache_dir()
        _prune_cache_locked(directory, now=time.time())
        valid_keys: set[str] = set()
        metas: dict[str, dict[str, Any]] = {}
        for meta_path in list(directory.glob("*.json")):
            key = meta_path.stem
            if not CACHE_KEY_RE.fullmatch(key):
                continue
            meta = _read_meta_locked(directory, key) or {}
            if _find_audio_locked(directory, key, meta) is not None:
                valid_keys.add(key)
                metas[key] = meta
        aliases = {
            alias: key
            for alias, key in _read_lookup_locked(directory).items()
            if key in valid_keys
        }
        for key, meta in metas.items():
            for source in (meta.get("source"), meta.get("webpage_url")):
                if isinstance(source, str) and source:
                    for alias in track_aliases(source):
                        aliases.setdefault(alias, key)
        _write_lookup_locked(directory, aliases)
        # Clean old cached link videos as well.
        videos_dir = directory / "videos"
        if videos_dir.is_dir():
            now = time.time()
            for video_path in list(videos_dir.iterdir()):
                if not video_path.is_file():
                    continue
                if video_path.name.startswith("."):
                    _safe_unlink(video_path)
                    continue
                try:
                    if now - video_path.stat().st_mtime > CACHE_TTL_SECONDS:
                        _safe_unlink(video_path)
                except OSError:
                    continue
            for meta_path in list(videos_dir.glob("*.json")):
                meta = _read_video_meta_locked(meta_path.stem) or {}
                if resolve_cached_video(str(meta.get("filename") or "")) is None:
                    _safe_unlink(meta_path)
        return directory


def save_cached_audio(
    source_path: Path,
    key: str,
    *,
    title: str,
    artist: str | None = None,
    webpage_url: str | None = None,
    source: str | None = None,
) -> Path:
    """Persist the native original audio (no re-encode) and its metadata.

    In ephemeral mode (Render free instance) the audio itself is NOT copied:
    only the small JSON metadata (source URL, title, Telegram file_ids) is
    kept, and the caller's temporary file is deleted right after upload.
    """
    extension = _normalize_extension(source_path.suffix)
    if EPHEMERAL_STORAGE:
        with _cache_lock:
            directory = _ensure_cache_dir()
            existing_meta = _read_meta_locked(directory, key) or {}
            file_ids = (
                existing_meta.get("file_ids")
                if isinstance(existing_meta.get("file_ids"), dict)
                else {}
            )
            _atomic_write_json(
                directory / f"{key}.json",
                {
                    "title": title,
                    "artist": artist,
                    "webpage_url": webpage_url,
                    "source": source or existing_meta.get("source"),
                    "ext": extension,
                    "saved_at": time.time(),
                    "file_ids": file_ids,
                    "ephemeral": True,
                },
            )
        return source_path
    with _cache_lock:
        directory = _ensure_cache_dir()
        audio_path = directory / f"{key}.{extension}"
        existing_meta = _read_meta_locked(directory, key) or {}
        existing_audio = _find_audio_locked(directory, key, existing_meta)
        file_ids: dict[str, Any] = {}
        if existing_audio == audio_path and isinstance(existing_meta.get("file_ids"), dict):
            file_ids = existing_meta["file_ids"]
        stored_source = source or existing_meta.get("source")

        if not audio_path.exists() or audio_path.stat().st_size <= 0:
            if existing_audio is not None and existing_audio != audio_path:
                _safe_unlink(existing_audio)
            _atomic_copy(source_path, audio_path)
        _atomic_write_json(
            directory / f"{key}.json",
            {
                "title": title,
                "artist": artist,
                "webpage_url": webpage_url,
                "source": stored_source,
                "ext": extension,
                "saved_at": time.time(),
                "file_ids": file_ids,
            },
        )
        _prune_cache_locked(directory, now=time.time(), keep_key=key)
        try:
            os.utime(audio_path, None)
        except OSError:
            pass
        return audio_path


def cache_uploaded_audio(
    source_path: Path, title: str, artist: str | None = None
) -> tuple[str, Path, bool]:
    """Cache native upload audio by the SHA-256 hash of its original content."""
    key = cache_key_for_file(source_path)
    cache_hit = get_cached_audio(key) is not None
    audio_path = save_cached_audio(
        source_path, key, title=title, artist=artist, webpage_url=None
    )
    return key, audio_path, cache_hit


def get_cached_audio(key: str) -> CacheRecord | None:
    """Return a cached original by key, refreshing its LRU timestamp."""
    if not key:
        return None
    with _cache_lock:
        directory = _cache_dir()
        meta = _read_meta_locked(directory, key)
        audio_path = _find_audio_locked(directory, key, meta)
        if audio_path is None:
            return None
        try:
            stat = audio_path.stat()
        except OSError:
            return None
        if not audio_path.is_file() or stat.st_size <= 0:
            return None
        now = time.time()
        if now - stat.st_mtime > CACHE_TTL_SECONDS:
            _delete_cache_entry(directory, key)
            return None

        title = "Audio"
        artist: str | None = None
        webpage_url: str | None = None
        if meta is not None:
            title = " ".join(str(meta.get("title") or "Audio").split()) or "Audio"
            raw_artist = meta.get("artist")
            artist = " ".join(str(raw_artist).split()) if raw_artist else None
            raw_url = meta.get("webpage_url")
            if isinstance(raw_url, str) and raw_url.startswith(("http://", "https://")):
                webpage_url = raw_url
        try:
            os.utime(audio_path, None)
        except OSError:
            pass
        return CacheRecord(
            key=key,
            path=audio_path,
            title=title,
            artist=artist,
            webpage_url=webpage_url,
        )


def get_cached_source(key: str) -> str | None:
    """Return the original http(s) source URL stored in cache metadata."""
    if not key:
        return None
    with _cache_lock:
        meta = _read_meta_locked(_cache_dir(), key)
    if not meta:
        return None
    for field_name in ("source", "webpage_url"):
        value = meta.get(field_name)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value
    return None


def copy_cached_audio(key: str, work_dir: Path) -> Path | None:
    """Copy the cached native original into a temporary working folder."""
    if not key:
        return None
    with _cache_lock:
        directory = _cache_dir()
        meta = _read_meta_locked(directory, key)
        audio_path = _find_audio_locked(directory, key, meta)
        if audio_path is None:
            return None
        extension = _normalize_extension(audio_path.suffix)
        destination = work_dir / f"original.{extension}"
        try:
            if not audio_path.is_file() or audio_path.stat().st_size <= 0:
                return None
            work_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(audio_path, destination)
            os.utime(audio_path, None)
        except OSError:
            logger.debug("Could not copy cached audio for key %s", key, exc_info=True)
            return None
    if destination.exists() and destination.stat().st_size > 0:
        return destination
    return None


def get_cached_file_id(cache_key: str, effect: str) -> CachedFileId | None:
    """Return a previously uploaded Telegram file_id for (cache_key, effect)."""
    if not cache_key or not effect:
        return None
    with _cache_lock:
        meta = _read_meta_locked(_cache_dir(), cache_key)
        if meta is None:
            return None
        file_ids = meta.get("file_ids")
        item = file_ids.get(effect) if isinstance(file_ids, dict) else None
        if not isinstance(item, dict):
            return None
        file_id = item.get("file_id")
        method = item.get("method")
        if (
            isinstance(file_id, str)
            and file_id
            and isinstance(method, str)
            and method in FILE_ID_METHODS
        ):
            return CachedFileId(file_id=file_id, method=method)
    return None


def save_cached_file_id(
    cache_key: str, effect: str, file_id: str, method: str
) -> None:
    """Persist a Telegram file_id under (cache_key, effect) in cache metadata."""
    if not cache_key or not effect or not file_id or method not in FILE_ID_METHODS:
        return
    with _cache_lock:
        directory = _cache_dir()
        meta = _read_meta_locked(directory, cache_key)
        audio_path = _find_audio_locked(directory, cache_key, meta)
        if meta is None:
            if audio_path is None:
                return
            meta = {}
        if audio_path is not None:
            meta.setdefault("ext", _normalize_extension(audio_path.suffix))
        file_ids = meta.get("file_ids")
        if not isinstance(file_ids, dict):
            file_ids = {}
        file_ids[effect] = {"file_id": file_id, "method": method}
        meta["file_ids"] = file_ids
        _atomic_write_json(directory / f"{cache_key}.json", meta)


def _item_fileids_path() -> Path:
    return _cache_dir() / "item_fileids.json"


def _read_item_fileids_locked(directory: Path) -> dict[str, Any]:
    try:
        payload = json.loads(
            _item_fileids_path().read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return {}
    items = payload.get("items") if isinstance(payload, dict) else None
    return items if isinstance(items, dict) else {}


def get_item_file_id(cache_key: str, number: int | str) -> CachedFileId | None:
    """Return the cached Telegram file_id for (cache_key, item number N)."""
    if not cache_key or not number:
        return None
    with _cache_lock:
        directory = _cache_dir()
        items = _read_item_fileids_locked(directory)
        item = items.get(f"{cache_key}:{number}")
        if not isinstance(item, dict):
            return None
        file_id = item.get("file_id")
        method = item.get("method")
        if (
            isinstance(file_id, str)
            and file_id
            and isinstance(method, str)
            and method in FILE_ID_METHODS
        ):
            return CachedFileId(file_id=file_id, method=method)
    return None


def save_item_file_id(
    cache_key: str, number: int | str, file_id: str, method: str
) -> None:
    """Persist a Telegram file_id under (cache_key, item number N)."""
    if not cache_key or not number or not file_id or method not in FILE_ID_METHODS:
        return
    with _cache_lock:
        directory = _ensure_cache_dir()
        items = _read_item_fileids_locked(directory)
        items[f"{cache_key}:{number}"] = {
            "file_id": file_id,
            "method": method,
            "saved_at": time.time(),
        }
        _atomic_write_json(_item_fileids_path(), {"version": 1, "items": items})


def invalidate_item_file_id(cache_key: str, number: int | str) -> None:
    if not cache_key or not number:
        return
    with _cache_lock:
        directory = _cache_dir()
        items = _read_item_fileids_locked(directory)
        if items.pop(f"{cache_key}:{number}", None) is not None:
            _atomic_write_json(_item_fileids_path(), {"version": 1, "items": items})


@dataclass(frozen=True)
class VideoFile:
    path: Path
    cache_key: str
    title: str
    artist: str | None = None
    channel: str | None = None
    duration: float | None = None
    webpage_url: str | None = None
    source: str = ""
    cache_hit: bool = False
    extract_seconds: float = 0.0
    download_seconds: float = 0.0


@dataclass
class MediaCard:
    token: str
    cache_key: str
    url: str
    video_name: str
    title: str
    artist: str | None = None
    channel: str | None = None
    duration: float | None = None
    source: str = ""
    identified_title: str | None = None
    identified_artist: str | None = None
    audio_cache_key: str = ""
    created_at: float = field(default_factory=time.time)


class MediaCardStore:
    """Persistent media-card sessions (video cards) keyed by short token."""

    def __init__(self, *, ttl_seconds: float = 24 * 3600, max_cards: int = 500) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_cards = max_cards
        self._cards: OrderedDict[str, MediaCard] = OrderedDict()
        self._loaded = False
        self._guard = threading.RLock()

    def _path(self) -> Path:
        return _cache_dir() / "media_cards.json"

    def _to_dict(self, card: MediaCard) -> dict[str, Any]:
        return {
            "cache_key": card.cache_key,
            "url": card.url,
            "video_name": card.video_name,
            "title": card.title,
            "artist": card.artist,
            "channel": card.channel,
            "duration": card.duration,
            "source": card.source,
            "identified_title": card.identified_title,
            "identified_artist": card.identified_artist,
            "audio_cache_key": card.audio_cache_key,
            "created_at": card.created_at,
        }

    def _load_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            payload = json.loads(self._path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        raw_cards = payload.get("cards") if isinstance(payload, dict) else None
        if not isinstance(raw_cards, dict):
            return
        for token, data in raw_cards.items():
            if not isinstance(token, str) or not isinstance(data, dict):
                continue
            cache_key = str(data.get("cache_key") or "")
            video_name = str(data.get("video_name") or "")
            if not cache_key or not video_name:
                continue
            try:
                created_at = float(data.get("created_at") or 0.0)
            except (TypeError, ValueError):
                created_at = 0.0
            raw_duration = data.get("duration")
            duration = (
                float(raw_duration)
                if isinstance(raw_duration, (int, float))
                and not isinstance(raw_duration, bool)
                else None
            )
            self._cards[token] = MediaCard(
                token=token,
                cache_key=cache_key,
                url=str(data.get("url") or ""),
                video_name=video_name,
                title=str(data.get("title") or "Video"),
                artist=data.get("artist") or None,
                channel=data.get("channel") or None,
                duration=duration,
                source=str(data.get("source") or ""),
                identified_title=data.get("identified_title") or None,
                identified_artist=data.get("identified_artist") or None,
                audio_cache_key=str(data.get("audio_cache_key") or ""),
                created_at=created_at,
            )

    def _save_locked(self) -> None:
        payload = {
            "version": 1,
            "updated_at": time.time(),
            "cards": {
                token: self._to_dict(card) for token, card in self._cards.items()
            },
        }
        try:
            _ensure_cache_dir()
            with _cache_lock:
                _atomic_write_json(self._path(), payload)
        except OSError:
            logger.warning("Could not persist media cards", exc_info=True)

    def _purge_locked(self, now: float) -> bool:
        expired = [
            token
            for token, card in self._cards.items()
            if now - card.created_at > self.ttl_seconds
        ]
        for token in expired:
            self._cards.pop(token, None)
        return bool(expired)

    def new_token(self) -> str:
        with self._guard:
            self._load_locked()
            token = secrets.token_hex(4)
            while token in self._cards:
                token = secrets.token_hex(4)
            return token

    def put(self, card: MediaCard) -> None:
        with self._guard:
            self._load_locked()
            now = time.time()
            self._purge_locked(now)
            if not card.created_at:
                card.created_at = now
            self._cards[card.token] = card
            self._cards.move_to_end(card.token)
            while len(self._cards) > self.max_cards:
                self._cards.popitem(last=False)
            self._save_locked()

    def get(self, token: str) -> MediaCard | None:
        if not token:
            return None
        with self._guard:
            self._load_locked()
            purged = self._purge_locked(time.time())
            card = self._cards.get(token)
            if card is not None:
                self._cards.move_to_end(token)
            elif purged:
                self._save_locked()
            return card

    def delete(self, token: str) -> None:
        with self._guard:
            self._load_locked()
            if self._cards.pop(token, None) is not None:
                self._save_locked()


media_card_store = MediaCardStore()


def _videos_dir() -> Path:
    return _cache_dir() / "videos"


def _video_meta_path(cache_key: str) -> Path:
    return _videos_dir() / f"{cache_key}.json"


def _read_video_meta_locked(cache_key: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(_video_meta_path(cache_key).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def resolve_cached_video(video_name: str) -> Path | None:
    """Resolve a bare video file name inside cache/videos safely."""
    if not video_name or Path(str(video_name)).name != str(video_name):
        return None
    candidate = _videos_dir() / str(video_name)
    try:
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    except OSError:
        return None
    return None


def get_cached_video(cache_key: str) -> tuple[Path, dict[str, Any]] | None:
    if not cache_key:
        return None
    with _cache_lock:
        meta = _read_video_meta_locked(cache_key)
        if meta is None:
            return None
        filename = str(meta.get("filename") or "")
        video_path = resolve_cached_video(filename)
        if video_path is None:
            return None
        try:
            stat = video_path.stat()
        except OSError:
            return None
        if time.time() - stat.st_mtime > CACHE_TTL_SECONDS:
            _safe_unlink(video_path)
            _safe_unlink(_video_meta_path(cache_key))
            return None
        return video_path, meta


def save_cached_video(
    source_path: Path, cache_key: str, **fields: Any
) -> Path:
    extension = _normalize_extension(source_path.suffix)
    with _cache_lock:
        directory = _videos_dir()
        directory.mkdir(parents=True, exist_ok=True)
        existing = _read_video_meta_locked(cache_key) or {}
        meta = dict(existing)
        meta.update(fields)
        meta["ext"] = extension
        meta["saved_at"] = time.time()
        if EPHEMERAL_STORAGE:
            # Metadata only (Telegram file_id reuse); no video copy on disk.
            meta["filename"] = source_path.name
            meta["ephemeral"] = True
            _atomic_write_json(_video_meta_path(cache_key), meta)
            return source_path
        destination = directory / f"{cache_key}.{extension}"
        if not destination.exists() or destination.stat().st_size <= 0:
            _atomic_copy(source_path, destination)
        meta["filename"] = destination.name
        _atomic_write_json(_video_meta_path(cache_key), meta)
        return destination


def get_video_file_id(cache_key: str) -> CachedFileId | None:
    if not cache_key:
        return None
    with _cache_lock:
        meta = _read_video_meta_locked(cache_key)
        if meta is None:
            return None
        file_id = meta.get("file_id")
        method = meta.get("file_method")
        if (
            isinstance(file_id, str)
            and file_id
            and isinstance(method, str)
            and method in VIDEO_FILE_ID_METHODS
        ):
            return CachedFileId(file_id=file_id, method=method)
    return None


def save_video_file_id(cache_key: str, file_id: str, method: str) -> None:
    if not cache_key or not file_id or method not in VIDEO_FILE_ID_METHODS:
        return
    with _cache_lock:
        meta = _read_video_meta_locked(cache_key)
        if meta is None:
            return
        meta["file_id"] = file_id
        meta["file_method"] = method
        _atomic_write_json(_video_meta_path(cache_key), meta)


def invalidate_video_file_id(cache_key: str) -> None:
    if not cache_key:
        return
    with _cache_lock:
        meta = _read_video_meta_locked(cache_key)
        if meta is None:
            return
        if meta.pop("file_id", None) is not None or meta.pop("file_method", None) is not None:
            _atomic_write_json(_video_meta_path(cache_key), meta)


def browser_cache_key(kind: str, value: str) -> str:
    """Stable cache key for a browser list source (link, query, or upload)."""
    normalized = normalize_source(value) or " ".join(str(value or "").split()).lower()
    return hashlib.sha256(f"browser:{kind}:{normalized}".encode("utf-8")).hexdigest()


def invalidate_cached_file_id(cache_key: str, effect: str) -> None:
    """Forget a stale Telegram file_id so the next send uploads a fresh copy."""
    if not cache_key or not effect:
        return
    with _cache_lock:
        directory = _cache_dir()
        meta = _read_meta_locked(directory, cache_key)
        if meta is None:
            return
        file_ids = meta.get("file_ids")
        if not isinstance(file_ids, dict) or effect not in file_ids:
            return
        file_ids.pop(effect, None)
        meta["file_ids"] = file_ids
        _atomic_write_json(directory / f"{cache_key}.json", meta)


def truncate(value: str, limit: int) -> str:
    value = " ".join(str(value).split())
    if len(value) <= limit:
        return value
    if limit <= 3:
        return value[:limit]
    return value[: limit - 3].rstrip() + "..."


def build_filename(title: str, extension: str = "mp3") -> str:
    safe_title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title)
    safe_title = re.sub(r"\s+", " ", safe_title).strip(" .")[:80].rstrip(" .")
    extension = re.sub(r"[^a-zA-Z0-9]", "", extension).lower() or "mp3"
    return f"{safe_title or 'audio'}.{extension}"


def clean_artist(value: Any) -> str | None:
    artist = " ".join(str(value or "").split())
    if artist.lower().endswith(" - topic"):
        artist = artist[:-8].strip()
    return artist or None


def parse_title_artist(text: str) -> tuple[str, str | None]:
    """Turn 'Artist - Title' into (title, artist); otherwise use text as title."""
    artist, title = parse_artist_title(text)
    return title, artist


_TITLE_NOISE_PATTERNS = (
    re.compile(
        r"[\(\[\{][^\)\]\}]*\b(?:official|lyrics?|lyric\s*video|audio|video|"
        r"visuali[sz]er|remaster(?:ed)?|hd|4k|m/?v)\b[^\)\]\}]*[\)\]\}]",
        re.IGNORECASE,
    ),
    re.compile(
        r"\|\s*(?:official\s*)?(?:lyrics?|video|audio|visuali[sz]er).*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"\s[-–—]\s*(?:official\s*)?(?:lyrics?|video|audio|visuali[sz]er)\s*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:official\s*(?:music\s*)?video|official\s*audio|official\s*lyric[s]?)\b",
        re.IGNORECASE,
    ),
)
_GENERIC_ARTIST_WORDS = {
    "official",
    "music",
    "lyrics",
    "lyric",
    "audio",
    "video",
    "topic",
    "hd",
    "4k",
}


def clean_track_title(value: Any) -> str:
    """Strip release noise such as '(Official Video)' or '| Lyrics'."""
    text = " ".join(str(value or "").split())
    for pattern in _TITLE_NOISE_PATTERNS:
        text = pattern.sub(" ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip(" -–—|,.;:")


def parse_artist_title(text: Any) -> tuple[str | None, str]:
    """Return (artist, title) parsed from 'Artist - Title' when present."""
    cleaned = clean_track_title(text)
    for separator in (" - ", " – ", " — "):
        if separator in cleaned:
            left, right = cleaned.split(separator, 1)
            left, right = left.strip(" -–—|"), right.strip(" -–—|")
            if (
                left
                and right
                and left.lower() not in _GENERIC_ARTIST_WORDS
                and 1 <= len(left) <= 80
            ):
                return left, right
    return None, cleaned


def metadata_from_info(
    info: dict[str, Any], *, fallback_title: str = "Unknown track"
) -> TrackMetadata:
    """Build official track metadata without using uploader/channel as artist."""
    raw_title = info.get("track") or info.get("title") or fallback_title
    explicit_artist = clean_artist(
        info.get("artist") or info.get("album_artist") or info.get("track_artist")
    )
    # Channel/uploader/creator are source info only, never the track artist.
    channel = clean_artist(
        info.get("channel") or info.get("uploader") or info.get("uploader_id")
    )
    cleaned_title = clean_track_title(raw_title)
    parsed_artist, parsed_title = parse_artist_title(cleaned_title)
    title = parsed_title or cleaned_title or fallback_title
    artist = explicit_artist or parsed_artist
    if explicit_artist and parsed_artist and parsed_title:
        if parsed_artist.casefold() == explicit_artist.casefold():
            title = parsed_title

    duration_value = info.get("duration")
    duration = (
        float(duration_value)
        if isinstance(duration_value, (int, float))
        and not isinstance(duration_value, bool)
        else None
    )
    webpage_url = info.get("webpage_url") or info.get("original_url")
    if not (
        isinstance(webpage_url, str)
        and webpage_url.startswith(("http://", "https://"))
    ):
        webpage_url = None
    raw_id = info.get("id")
    track_id = str(raw_id) if isinstance(raw_id, str) and raw_id else None
    extractor = str(info.get("extractor_key") or info.get("extractor") or "")
    if not extractor and webpage_url:
        extractor = urlsplit(webpage_url).hostname or ""
    return TrackMetadata(
        title=title,
        artist=artist,
        channel=channel,
        duration=duration,
        webpage_url=webpage_url,
        track_id=track_id,
        source=extractor,
    )


def identify_uploaded_metadata(
    media_title: Any,
    media_performer: Any,
    caption: Any,
    file_name: Any,
    *,
    fallback_title: str = "Unknown track",
) -> tuple[str, str | None]:
    """Identify (title, artist) from media tags/caption/file name; no uploader."""
    tag_title = " ".join(str(media_title or "").split())
    tag_artist = clean_artist(media_performer)
    hint_artist = tag_artist
    if tag_title:
        parsed_artist, parsed_title = parse_artist_title(tag_title)
        title = parsed_title or clean_track_title(tag_title) or tag_title
        artist = tag_artist or parsed_artist
        return title, artist

    caption_text = " ".join(str(caption or "").split())
    if caption_text and not extract_url(caption_text):
        artist, title = parse_artist_title(caption_text)
        if title:
            return title, artist or hint_artist

    if file_name:
        stem = Path(str(file_name)).stem.strip()
        if stem:
            artist, title = parse_artist_title(stem)
            return title or stem, artist or hint_artist
    if hint_artist:
        return fallback_title, hint_artist
    return fallback_title, None


def extract_url(text: str) -> str | None:
    match = URL_PATTERN.search(text or "")
    if not match:
        return None
    url = match.group(0).rstrip(".,;!?")
    while url.endswith(")") and url.count("(") < url.count(")"):
        url = url[:-1].rstrip(".,;!?")
    return url or None


def is_supported_url(url: str) -> bool:
    hostname = (urlsplit(url).hostname or "").lower()
    return any(
        hostname == host or hostname.endswith(f".{host}") for host in SUPPORTED_HOSTS
    )


def split_text(text: str, limit: int = 3900) -> list[str]:
    """Split long plain text on line boundaries for Telegram messages."""
    chunks: list[str] = []
    current = ""
    for line in text.strip().splitlines():
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        addition = line if not current else f"\n{line}"
        if len(current) + len(addition) > limit:
            chunks.append(current)
            current = line
        else:
            current += addition
    if current:
        chunks.append(current)
    return chunks


# ---------------------------------------------------------------------------
# FFmpeg / ffprobe helpers (blocking; handlers run these via run_media_job)
# ---------------------------------------------------------------------------


def require_ffmpeg() -> tuple[str, str]:
    ffmpeg, ffprobe = find_ffmpeg()
    if not ffmpeg or not ffprobe:
        missing = ", ".join(
            name for name, value in (("ffmpeg", ffmpeg), ("ffprobe", ffprobe)) if not value
        )
        logger.error("Missing from PATH: %s", missing)
        raise MediaError(ERR_FFMPEG)
    return ffmpeg, ffprobe


def _run_command(args: list[str], timeout: int = 240) -> subprocess.CompletedProcess[str]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=creationflags,
            check=False,
        )
    except FileNotFoundError as exc:
        raise CommandError(f"Executable not found: {args[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CommandError(f"Timed out: {Path(args[0]).name}") from exc
    if result.returncode != 0:
        stderr = " ".join((result.stderr or "").split())[-700:]
        raise CommandError(f"{Path(args[0]).name} exited with {result.returncode}: {stderr}")
    return result


def _check_size(path: Path, empty_message: str) -> int:
    if not path.exists():
        raise MediaError(empty_message)
    size = path.stat().st_size
    if size <= 0:
        raise MediaError(empty_message)
    if size > MAX_OUTPUT_BYTES:
        raise MediaError(ERR_TOO_BIG)
    return size


def probe_duration(path: Path) -> float | None:
    _, ffprobe = require_ffmpeg()
    try:
        result = _run_command(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            timeout=30,
        )
    except CommandError as exc:
        logger.warning("ffprobe could not read %s: %s", path.name, exc)
        return None
    try:
        return float(result.stdout.strip())
    except ValueError:
        return None


# Audio codecs that can be stream-copied from a video into a Telegram-friendly
# native audio container without any re-encode.
_NATIVE_AUDIO_EXTENSIONS = {
    "aac": "m4a",
    "mp3": "mp3",
    "opus": "ogg",
    "vorbis": "ogg",
    "flac": "flac",
}


def _probe_audio_codec(source: Path, ffprobe: str) -> str:
    result = _run_command(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_name",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(source),
        ],
        timeout=30,
    )
    lines = [line.strip().lower() for line in result.stdout.splitlines() if line.strip()]
    return lines[0] if lines else ""


def extract_video_audio(source: Path, work_dir: Path) -> Path:
    """Extract audio from an uploaded video/video note.

    Uses FFmpeg stream copy (no re-encode) whenever the codec maps to a native
    container such as m4a or ogg/opus. AAC encoding is only a fallback for
    uncommon codecs or a failed stream copy.
    """
    ffmpeg, ffprobe = require_ffmpeg()
    try:
        codec = _probe_audio_codec(source, ffprobe)
    except CommandError as exc:
        logger.warning("ffprobe could not inspect video audio: %s", exc)
        raise MediaError(ERR_AUDIO_EXTRACT) from exc
    if not codec:
        raise MediaError(ERR_AUDIO_EXTRACT)

    extension = _NATIVE_AUDIO_EXTENSIONS.get(codec)
    if extension:
        destination = work_dir / f"native_audio.{extension}"
        try:
            _run_command(
                [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(source),
                    "-vn",
                    "-sn",
                    "-dn",
                    "-map",
                    "0:a:0",
                    "-c:a",
                    "copy",
                    str(destination),
                ],
                timeout=120,
            )
            _check_size(destination, ERR_AUDIO_EXTRACT)
            return destination
        except CommandError as exc:
            logger.warning(
                "Native audio stream copy failed for codec %s; encoding AAC instead: %s",
                codec,
                exc,
            )
            _safe_unlink(destination)

    destination = work_dir / "native_audio.m4a"
    try:
        _run_command(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(source),
                "-vn",
                "-sn",
                "-dn",
                "-map",
                "0:a:0",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                str(destination),
            ],
            timeout=240,
        )
    except CommandError as exc:
        logger.warning("Video audio extraction failed: %s", exc)
        raise MediaError(ERR_AUDIO_EXTRACT) from exc
    _check_size(destination, ERR_AUDIO_EXTRACT)
    return destination


RECOGNITION_SNIPPET_SECONDS = 12


def extract_recognition_snippet(
    source: Path,
    work_dir: Path,
    seconds: int = RECOGNITION_SNIPPET_SECONDS,
) -> Path:
    """Cut a short mono MP3 snippet (12 s) for audio fingerprinting."""
    ffmpeg, _ = require_ffmpeg()
    seconds = max(1, min(int(seconds), 15))
    destination = work_dir / "recognition_snippet.mp3"
    try:
        _run_command(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                "0",
                "-t",
                str(seconds),
                "-i",
                str(source),
                "-vn",
                "-sn",
                "-dn",
                "-map",
                "0:a:0",
                "-ac",
                "1",
                "-ar",
                "44100",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "64k",
                "-threads",
                "0",
                str(destination),
            ],
            timeout=60,
        )
    except CommandError as exc:
        logger.warning("Recognition snippet extraction failed: %s", exc)
        raise MediaError(ERR_AUDIO_EXTRACT) from exc
    if not destination.exists() or destination.stat().st_size <= 0:
        raise MediaError(ERR_AUDIO_EXTRACT)
    return destination


def build_variant(
    source: Path,
    variant: Variant,
    destination: Path,
    title: str,
    artist: str | None,
) -> Path:
    """Build one audio effect from the cached native original using FFmpeg."""
    if variant.kind == "original":
        if source.resolve() != destination.resolve():
            shutil.copyfile(source, destination)
        _check_size(destination, ERR_VARIANT)
        return destination

    if variant.kind != "audio" or not variant.audio_filter:
        raise ValueError(f"Unsupported audio variant: {variant.kind}")

    ffmpeg, _ = require_ffmpeg()
    variant_name = variant.label.split(" ", 1)[-1]
    # Native AAC in m4a with the fast coder/flags encodes ~2x faster than
    # libmp3lame and uploads without any further conversion.
    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source),
        "-vn",
        "-sn",
        "-dn",
        "-map",
        "0:a:0",
        "-af",
        variant.audio_filter,
        "-ac",
        "2",
        "-ar",
        "44100",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-aac_coder",
        "fast",
        "-movflags",
        "+faststart",
        "-threads",
        "0",
        "-metadata",
        f"title={variant_name} - {title}",
        "-metadata",
        f"artist={artist or 'ClaftarMusic'}",
        str(destination),
    ]
    try:
        _run_command(command, timeout=360)
    except CommandError as exc:
        logger.warning("Variant %s failed: %s", variant.code, exc)
        raise MediaError(ERR_VARIANT) from exc
    _check_size(destination, ERR_VARIANT)
    return destination


# ---------------------------------------------------------------------------
# yt-dlp search / link extraction
# ---------------------------------------------------------------------------


def _pick_entry(info: Any) -> dict[str, Any] | None:
    if not isinstance(info, dict):
        return None
    if info.get("_type") == "playlist":
        return next(
            (entry for entry in (info.get("entries") or []) if isinstance(entry, dict)),
            None,
        )
    return info


_STREAM_FORMAT = (
    "bestaudio[ext=m4a]/bestaudio[ext=opus]/bestaudio[ext=ogg]/"
    "bestaudio[ext=mp3]/bestaudio[ext=webm]/bestaudio/best"
)


def probe_link(target: str, error_message: str) -> TrackProbe:
    """Metadata-only yt-dlp extraction for a link (downloads zero media bytes)."""
    options: dict[str, Any] = {
        "format": _STREAM_FORMAT,
        "noplaylist": True,
        "playlist_items": "1",
        "socket_timeout": YTDLP_SOCKET_TIMEOUT,
        "force_ipv4": YTDLP_FORCE_IPV4,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 3,
        "cachedir": False,
    }
    _ytdlp_options(options)
    started = time.perf_counter()
    try:
        with YTDLP_SEMAPHORE:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(target, download=False)
    except YtDlpDownloadError as exc:
        logger.warning("yt-dlp could not probe the link: %s", exc)
        raise classify_ytdlp_error(exc, error_message) from exc
    except Exception as exc:
        logger.exception("Unexpected yt-dlp probe failure")
        raise MediaError(error_message) from exc
    elapsed = time.perf_counter() - started
    entry = _pick_entry(info)
    if entry is None:
        raise MediaError(error_message)
    return TrackProbe(metadata=metadata_from_info(entry), extract_seconds=elapsed)


def _entry_target(entry: dict[str, Any]) -> str | None:
    webpage_url = entry.get("webpage_url")
    if isinstance(webpage_url, str) and webpage_url.startswith(("http://", "https://")):
        return webpage_url
    url = entry.get("url")
    if isinstance(url, str):
        if url.startswith(("http://", "https://")):
            return url
        ie_key = str(entry.get("ie_key") or entry.get("extractor_key") or "").lower()
        if "youtube" in ie_key and _YOUTUBE_ID_RE.fullmatch(url):
            return f"https://www.youtube.com/watch?v={url}"
    entry_id = entry.get("id")
    ie_key = str(entry.get("ie_key") or entry.get("extractor_key") or "").lower()
    if isinstance(entry_id, str) and _YOUTUBE_ID_RE.fullmatch(entry_id) and "youtube" in ie_key:
        return f"https://www.youtube.com/watch?v={entry_id}"
    return None


def search_tracks(query: str, limit: int = 10) -> tuple[list[SearchHit], float]:
    """Flat metadata search (no audio download) returning up to `limit` hits."""
    cleaned = " ".join(str(query or "").split())
    if not cleaned or limit <= 0:
        return [], 0.0
    options: dict[str, Any] = {
        "extract_flat": "in_playlist",
        "noplaylist": True,
        "socket_timeout": YTDLP_SOCKET_TIMEOUT,
        "force_ipv4": YTDLP_FORCE_IPV4,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 2,
        "cachedir": False,
    }
    _ytdlp_options(options)
    started = time.perf_counter()
    try:
        with YTDLP_SEMAPHORE:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(f"ytsearch{limit}:{cleaned}", download=False)
    except Exception as exc:
        logger.warning("yt-dlp metadata search failed: %s", exc)
        return [], time.perf_counter() - started
    elapsed = time.perf_counter() - started
    raw_entries = info.get("entries") if isinstance(info, dict) else None
    entries = list(raw_entries) if raw_entries is not None else []
    hits: list[SearchHit] = []
    for entry in entries:
        if not isinstance(entry, dict) or len(hits) >= limit:
            continue
        target = _entry_target(entry)
        if not target:
            continue
        meta = metadata_from_info(entry)
        extractor = meta.source
        if not extractor or extractor.lower() == "web":
            extractor = urlsplit(target).hostname or "web"
        hits.append(
            SearchHit(
                title=meta.title,
                artist=meta.artist,
                channel=meta.channel,
                duration=meta.duration,
                target=target,
                source=extractor,
                webpage_url=meta.webpage_url or target,
            )
        )
    return hits, elapsed


_VIDEO_FORMAT = (
    "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/"
    "best[height<=720][ext=mp4]/best[ext=mp4]/best[height<=720]/best"
)


def download_link_video(
    url: str, work_dir: Path, error_message: str
) -> VideoFile:
    """Download the actual video for an incoming link, cached in cache/videos."""
    cache_key = browser_cache_key("link", url)
    started = time.perf_counter()
    cached = get_cached_video(cache_key)
    if cached is not None:
        path, meta = cached
        raw_duration = meta.get("duration")
        return VideoFile(
            path=path,
            cache_key=cache_key,
            title=str(meta.get("title") or "Video"),
            artist=meta.get("artist") or None,
            channel=meta.get("channel") or None,
            duration=(
                float(raw_duration)
                if isinstance(raw_duration, (int, float))
                and not isinstance(raw_duration, bool)
                else None
            ),
            webpage_url=meta.get("webpage_url") or url,
            source=str(meta.get("source") or ""),
            cache_hit=True,
            download_seconds=time.perf_counter() - started,
        )

    ffmpeg, _ = require_ffmpeg()
    options: dict[str, Any] = {
        "format": _VIDEO_FORMAT,
        "merge_output_format": "mp4",
        "outtmpl": str(work_dir / "video.%(ext)s"),
        "noplaylist": True,
        "playlist_items": "1",
        "concurrent_fragment_downloads": YTDLP_CONCURRENT_FRAGMENTS,
        "socket_timeout": YTDLP_SOCKET_TIMEOUT,
        "force_ipv4": YTDLP_FORCE_IPV4,
        "max_filesize": MAX_OUTPUT_BYTES,
        "ffmpeg_location": ffmpeg,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 3,
        "cachedir": False,
    }
    _ytdlp_options(options)
    extract_started = extract_done = download_done = 0.0
    with YTDLP_SEMAPHORE:
        cached = get_cached_video(cache_key)
        if cached is not None:
            path, meta = cached
            return VideoFile(
                path=path,
                cache_key=cache_key,
                title=str(meta.get("title") or "Video"),
                artist=meta.get("artist") or None,
                channel=meta.get("channel") or None,
                webpage_url=meta.get("webpage_url") or url,
                source=str(meta.get("source") or ""),
                cache_hit=True,
                download_seconds=time.perf_counter() - started,
            )
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                extract_started = time.perf_counter()
                info = ydl.extract_info(url, download=False)
                extract_done = time.perf_counter()
                if info is not None:
                    info = ydl.process_ie_result(info, download=True)
                download_done = time.perf_counter()
        except YtDlpDownloadError as exc:
            logger.warning("yt-dlp could not download the link video: %s", exc)
            if "larger than max-filesize" in str(exc).lower():
                raise MediaError(ERR_TOO_BIG) from exc
            raise classify_ytdlp_error(exc, error_message) from exc
        except Exception as exc:
            logger.exception("Unexpected yt-dlp video download failure")
            raise MediaError(error_message) from exc

    entry = _pick_entry(info)
    if entry is None:
        raise MediaError(error_message)
    duration = entry.get("duration")
    if (
        isinstance(duration, (int, float))
        and not isinstance(duration, bool)
        and duration > MAX_TRACK_SECONDS
    ):
        raise MediaError(ERR_TOO_LONG)

    downloaded = sorted(
        (
            path
            for path in work_dir.glob("video.*")
            if path.is_file()
            and path.suffix.lower() not in {".part", ".ytdl", ".temp"}
        ),
        key=lambda path: path.stat().st_size,
        reverse=True,
    )
    if not downloaded:
        raise MediaError(error_message)
    native_video = downloaded[0]
    _check_size(native_video, error_message)
    meta = metadata_from_info(entry)
    video_path = save_cached_video(
        native_video,
        cache_key,
        title=meta.title,
        artist=meta.artist,
        channel=meta.channel,
        duration=meta.duration,
        webpage_url=meta.webpage_url or url,
        source=meta.source,
    )
    return VideoFile(
        path=video_path,
        cache_key=cache_key,
        title=meta.title,
        artist=meta.artist,
        channel=meta.channel,
        duration=meta.duration,
        webpage_url=meta.webpage_url or url,
        source=meta.source,
        cache_hit=False,
        extract_seconds=max(0.0, extract_done - extract_started),
        download_seconds=max(0.0, download_done - extract_done),
    )


def fetch_track(target: str, work_dir: Path, error_message: str) -> AudioFile:
    """Fetch the native original audio for a URL/search target via disk cache.

    The cache key is the SHA-256 hash of the URL (or of the ytsearch target).
    On a hit yt-dlp is not called. On a miss yt-dlp downloads the best native
    audio stream (m4a/opus/webm/mp3 as provided by the source) and it is cached
    as-is: no FFmpeg call happens until an effect button is actually pressed.
    """
    started = time.perf_counter()
    # 1) Alias lookup by normalized URL / track_id BEFORE touching yt-dlp.
    cache_key = lookup_cached_key(target) or ""
    if cache_key:
        cached = get_cached_audio(cache_key)
        if cached is not None:
            register_cache_aliases(cache_key, target, cached.webpage_url)
            return AudioFile(
                path=cached.path,
                title=cached.title,
                artist=cached.artist,
                webpage_url=cached.webpage_url,
                cache_key=cache_key,
                cache_hit=True,
                download_seconds=time.perf_counter() - started,
            )

    # 2) Legacy lookup by raw target hash.
    cache_key = cache_key_for_url(target)
    cached = get_cached_audio(cache_key)
    if cached is not None:
        register_cache_aliases(cache_key, target, cached.webpage_url)
        return AudioFile(
            path=cached.path,
            title=cached.title,
            artist=cached.artist,
            webpage_url=cached.webpage_url,
            cache_key=cache_key,
            cache_hit=True,
            download_seconds=time.perf_counter() - started,
        )

    ffmpeg, _ = require_ffmpeg()
    options: dict[str, Any] = {
        # Prefer native m4a/opus audio so the original can be sent without an
        # MP3 re-encode. The downloaded container is preserved in the cache.
        "format": (
            "bestaudio[ext=m4a]/bestaudio[ext=opus]/bestaudio[ext=ogg]/"
            "bestaudio[ext=mp3]/bestaudio[ext=webm]/bestaudio/best"
        ),
        "outtmpl": str(work_dir / "download.%(ext)s"),
        "noplaylist": True,
        "playlist_items": "1",
        "concurrent_fragment_downloads": YTDLP_CONCURRENT_FRAGMENTS,
        "socket_timeout": YTDLP_SOCKET_TIMEOUT,
        "force_ipv4": YTDLP_FORCE_IPV4,
        "max_filesize": MAX_OUTPUT_BYTES,
        "ffmpeg_location": ffmpeg,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 3,
        "cachedir": False,
    }
    _ytdlp_options(options)

    extract_started = 0.0
    extract_done = 0.0
    download_done = 0.0
    with YTDLP_SEMAPHORE:
        # A parallel request for the same URL may have filled the cache while
        # this one was waiting for a download slot.
        cached = get_cached_audio(cache_key)
        if cached is None:
            alias_key = lookup_cached_key(target)
            if alias_key:
                cached = get_cached_audio(alias_key)
                if cached is not None:
                    cache_key = alias_key
        if cached is not None:
            return AudioFile(
                path=cached.path,
                title=cached.title,
                artist=cached.artist,
                webpage_url=cached.webpage_url,
                cache_key=cache_key,
                cache_hit=True,
                download_seconds=time.perf_counter() - started,
            )
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                # Phase 1: metadata/search/format extraction (no media bytes).
                extract_started = time.perf_counter()
                info = ydl.extract_info(target, download=False)
                extract_done = time.perf_counter()
                # Phase 2: download only the selected native audio stream.
                if info is not None:
                    info = ydl.process_ie_result(info, download=True)
                download_done = time.perf_counter()
        except YtDlpDownloadError as exc:
            logger.warning("yt-dlp could not fetch the requested media: %s", exc)
            if "larger than max-filesize" in str(exc).lower():
                raise MediaError(ERR_TOO_BIG) from exc
            raise classify_ytdlp_error(exc, error_message) from exc
        except Exception as exc:
            logger.exception("Unexpected yt-dlp failure")
            raise MediaError(error_message) from exc

    extract_seconds = max(0.0, extract_done - extract_started)
    download_seconds = max(0.0, download_done - extract_done)

    entry = _pick_entry(info)
    if entry is None:
        raise MediaError(error_message)

    duration = entry.get("duration")
    if (
        isinstance(duration, (int, float))
        and not isinstance(duration, bool)
        and duration > MAX_TRACK_SECONDS
    ):
        raise MediaError(ERR_TOO_LONG)

    downloaded = sorted(
        (
            path
            for path in work_dir.glob("download.*")
            if path.is_file()
            and path.suffix.lower() not in {".part", ".ytdl", ".temp"}
        ),
        key=lambda path: path.stat().st_size,
        reverse=True,
    )
    if not downloaded:
        raise MediaError(error_message)

    native_path = downloaded[0]
    _check_size(native_path, error_message)

    meta = metadata_from_info(entry)
    title = meta.title
    artist = meta.artist
    webpage_url = meta.webpage_url

    cached_path = save_cached_audio(
        native_path,
        cache_key,
        title=title,
        artist=artist,
        webpage_url=webpage_url,
        source=target,
    )
    alias_sources: list[str | None] = [target, webpage_url]
    entry_id = entry.get("id")
    extractor_name = str(
        entry.get("extractor_key") or entry.get("extractor") or ""
    ).lower()
    if (
        isinstance(entry_id, str)
        and _YOUTUBE_ID_RE.fullmatch(entry_id)
        and "youtube" in extractor_name
    ):
        alias_sources.append(f"https://www.youtube.com/watch?v={entry_id}")
    register_cache_aliases(cache_key, *alias_sources)
    return AudioFile(
        path=cached_path,
        title=title,
        artist=artist,
        webpage_url=webpage_url,
        cache_key=cache_key,
        cache_hit=False,
        download_seconds=download_seconds,
        extract_seconds=extract_seconds,
    )


# ---------------------------------------------------------------------------
# AudD recognition
# ---------------------------------------------------------------------------


AUDD_TIMEOUT_SECONDS = 8
ACRCLOUD_TIMEOUT_SECONDS = 8


async def recognize_audd(audio_path: Path, api_key: str) -> Recognition | None:
    """Recognize a track with AudD. Returns None when AudD has no match."""
    if not api_key:
        return None

    form = aiohttp.FormData()
    form.add_field("api_token", api_key)
    form.add_field("return", "timecode")
    timeout = aiohttp.ClientTimeout(
        total=AUDD_TIMEOUT_SECONDS, connect=4, sock_read=AUDD_TIMEOUT_SECONDS - 1
    )
    extension = _normalize_extension(audio_path.suffix)
    content_type = {
        "mp3": "audio/mpeg",
        "m4a": "audio/mp4",
        "ogg": "audio/ogg",
        "opus": "audio/ogg",
        "webm": "audio/webm",
        "wav": "audio/wav",
        "flac": "audio/flac",
        "aac": "audio/aac",
    }.get(extension, "application/octet-stream")

    try:
        with audio_path.open("rb") as audio_file:
            form.add_field(
                "file",
                audio_file,
                filename=f"audio.{extension}",
                content_type=content_type,
            )
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(AUDD_ENDPOINT, data=form) as response:
                    payload = await response.json(content_type=None)
    except asyncio.TimeoutError as exc:
        raise RecognitionError(
            f"AudD request timed out after {AUDD_TIMEOUT_SECONDS}s"
        ) from exc
    except (aiohttp.ClientError, ValueError, OSError) as exc:
        raise RecognitionError(str(exc)) from exc

    if not isinstance(payload, dict):
        raise RecognitionError("AudD returned an unexpected response")
    if payload.get("status") != "success":
        error = payload.get("error")
        if isinstance(error, dict):
            message = str(error.get("error_message") or error.get("error_code") or "")
        else:
            message = str(error or "")
        raise RecognitionError(message or "AudD returned an error")

    result = payload.get("result")
    if not isinstance(result, dict):
        return None
    title = " ".join(str(result.get("title") or "").split())
    if not title:
        return None
    artist = " ".join(str(result.get("artist") or "").split()) or None
    return Recognition(title=title, artist=artist)


async def recognize_acrcloud(
    audio_path: Path, host: str, access_key: str, access_secret: str
) -> Recognition | None:
    """Optional ACRCloud fingerprint hook. Returns None when there is no match."""
    if not (host and access_key and access_secret):
        return None
    timestamp = str(int(time.time()))
    string_to_sign = "\n".join(
        ("POST", "/v1/identify", access_key, "audio", "1", timestamp)
    )
    signature = base64.b64encode(
        hmac.new(
            access_secret.encode("utf-8"),
            string_to_sign.encode("utf-8"),
            hashlib.sha1,
        ).digest()
    ).decode("ascii")

    try:
        sample = await asyncio.to_thread(audio_path.read_bytes)
    except OSError as exc:
        raise RecognitionError(str(exc)) from exc
    # Fingerprinting only needs the beginning of the track; cap at 2 MB.
    sample = sample[: 2 * 1024 * 1024]
    form = aiohttp.FormData()
    form.add_field("access_key", access_key)
    form.add_field("data_type", "audio")
    form.add_field("signature_version", "1")
    form.add_field("signature", signature)
    form.add_field("sample_bytes", str(len(sample)))
    form.add_field("timestamp", timestamp)
    form.add_field(
        "sample",
        sample,
        filename=f"sample{_normalize_extension(audio_path.suffix)}",
        content_type="application/octet-stream",
    )
    timeout = aiohttp.ClientTimeout(
        total=ACRCLOUD_TIMEOUT_SECONDS,
        connect=4,
        sock_read=ACRCLOUD_TIMEOUT_SECONDS - 1,
    )
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                f"https://{host}/v1/identify", data=form
            ) as response:
                payload = await response.json(content_type=None)
    except asyncio.TimeoutError as exc:
        raise RecognitionError(
            f"ACRCloud request timed out after {ACRCLOUD_TIMEOUT_SECONDS}s"
        ) from exc
    except (aiohttp.ClientError, ValueError) as exc:
        raise RecognitionError(str(exc)) from exc
    if not isinstance(payload, dict):
        raise RecognitionError("ACRCloud returned an unexpected response")
    status = payload.get("status")
    if isinstance(status, dict) and status.get("code") not in (0, "0", None):
        if str(status.get("code")) == "1001":
            return None
        raise RecognitionError(str(status.get("msg") or "ACRCloud returned an error"))
    metadata = payload.get("metadata")
    music = metadata.get("music") if isinstance(metadata, dict) else None
    if not isinstance(music, list) or not music or not isinstance(music[0], dict):
        return None
    first = music[0]
    title = " ".join(str(first.get("title") or "").split())
    if not title:
        return None
    artists = first.get("artists")
    artist_name = None
    if isinstance(artists, list) and artists and isinstance(artists[0], dict):
        artist_name = " ".join(str(artists[0].get("name") or "").split()) or None
    return Recognition(title=title, artist=artist_name)


# ---------------------------------------------------------------------------
# Genius lyrics
# ---------------------------------------------------------------------------


class _GeniusLyricsParser(HTMLParser):
    """Collect text from Genius lyrics containers, preserving line breaks."""

    _VOID_TAGS = {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
    _BLOCK_TAGS = {"div", "p"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if self._depth == 0:
            classes = attributes.get("class") or ""
            if (
                attributes.get("data-lyrics-container") == "true"
                or "Lyrics__Container" in classes
            ):
                self._depth = 1
                self._parts.append("\n")
            return
        if tag == "br":
            self._parts.append("\n")
            return
        if tag in self._BLOCK_TAGS:
            self._parts.append("\n")
        if tag not in self._VOID_TAGS:
            self._depth += 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._depth > 0 and tag == "br":
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self._depth == 0 or tag in self._VOID_TAGS:
            return
        self._depth -= 1
        if self._depth == 0:
            self._parts.append("\n\n")
        elif tag in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._depth > 0:
            # Genius separates lyric lines with <br>; raw newlines here are just
            # HTML source formatting and must not create extra blank lines.
            self._parts.append(data.replace("\r", " ").replace("\n", " "))

    def lyrics(self) -> str:
        return _clean_lyrics("".join(self._parts))


def _clean_lyrics(raw: str) -> str:
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cleaned: list[str] = []
    blank_pending = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if cleaned:
                blank_pending = True
            continue
        if blank_pending and cleaned:
            cleaned.append("")
        blank_pending = False
        cleaned.append(stripped)
    while cleaned and not cleaned[-1]:
        cleaned.pop()
    return "\n".join(cleaned).strip()


def extract_lyrics_from_html(html: str) -> str:
    parser = _GeniusLyricsParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # HTMLParser is lenient, but never let bad markup crash a callback.
        logger.debug("Genius HTML parsing stopped early", exc_info=True)
    return parser.lyrics()


@dataclass(frozen=True)
class LyricsResult:
    """Genius lyrics plus song URL/metadata even when lyrics text is missing."""

    title: str
    artist: str | None = None
    lyrics: str | None = None
    genius_url: str | None = None
    provider: str | None = None
    error: str | None = None


GENIUS_TIMEOUT_SECONDS = 7
GENIUS_TOTAL_TIMEOUT_SECONDS = 8


async def _fetch_lyrics_ovh(
    title: str, artist: str, timeout_seconds: float | None = None
) -> str | None:
    """Keyless fallback used only when explicitly configured and Genius fails."""
    budget = max(0.5, min(GENIUS_TIMEOUT_SECONDS, timeout_seconds or GENIUS_TIMEOUT_SECONDS))
    timeout = aiohttp.ClientTimeout(
        total=budget, connect=min(3, budget), sock_read=max(0.5, budget - 0.5)
    )
    url = f"{LYRICS_OVH_URL}/{quote(artist, safe='')}/{quote(title, safe='')}"
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                url,
                headers={"Accept": "application/json", "User-Agent": HTTP_USER_AGENT},
            ) as response:
                if response.status == 404:
                    return None
                if response.status != 200:
                    body = (await response.text(errors="replace"))[:200]
                    raise LyricsError(
                        f"lyrics.ovh returned HTTP {response.status}: {body}"
                    )
                payload = await response.json(content_type=None)
    except LyricsError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        raise LyricsError(f"{type(exc).__name__}: {exc}") from exc

    lyrics = payload.get("lyrics") if isinstance(payload, dict) else None
    if not isinstance(lyrics, str) or not lyrics.strip():
        return None
    return _clean_lyrics(lyrics)


async def fetch_lyrics_result(
    title: str, artist: str | None, token: str
) -> LyricsResult:
    """Look up lyrics on Genius; never lose the Genius URL/metadata on failure.

    Every HTTP status and exception is logged with full detail so failures are
    debuggable instead of being swallowed.
    """
    token = (token or "").strip()
    clean_title = " ".join(str(title or "").split())
    clean_artist = " ".join(str(artist or "").split()) or None
    query = " ".join(part for part in (clean_title, clean_artist) if part).strip()
    if not query:
        message = "No title or artist available for lyrics lookup"
        logger.warning("Lyrics lookup skipped: %s", message)
        return LyricsResult(title=clean_title, artist=clean_artist, error=message)

    result_title = clean_title
    result_artist = clean_artist
    song_url: str | None = None
    lyrics_text: str | None = None
    provider: str | None = None
    errors: list[str] = []
    deadline = time.monotonic() + GENIUS_TOTAL_TIMEOUT_SECONDS

    def _remaining() -> float:
        return deadline - time.monotonic()

    def _budget_timeout() -> aiohttp.ClientTimeout:
        budget = max(0.5, min(GENIUS_TIMEOUT_SECONDS, _remaining()))
        return aiohttp.ClientTimeout(
            total=budget, connect=min(3, budget), sock_read=max(0.5, budget - 0.5)
        )

    if not token:
        errors.append("GENIUS_API_TOKEN is not configured")
        logger.warning("Genius lyrics lookup skipped: GENIUS_API_TOKEN is empty")
    else:
        timeout = aiohttp.ClientTimeout(
            total=GENIUS_TIMEOUT_SECONDS,
            connect=3,
            sock_read=GENIUS_TIMEOUT_SECONDS - 1,
        )
        api_headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": HTTP_USER_AGENT,
        }
        page_headers = {
            "Accept": "text/html,application/xhtml+xml",
            "User-Agent": HTTP_USER_AGENT,
        }
        payload: Any = None
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                try:
                    async with session.get(
                        f"{GENIUS_API_URL}/search",
                        params={"q": query},
                        headers=api_headers,
                        timeout=_budget_timeout(),
                    ) as response:
                        if response.status != 200:
                            body = " ".join(
                                (await response.text(errors="replace")).split()
                            )[:300]
                            message = (
                                f"Genius search returned HTTP {response.status} "
                                f"for query={query!r}: {body}"
                            )
                            logger.warning("%s", message)
                            errors.append(message)
                        else:
                            payload = await response.json(content_type=None)
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                    message = (
                        f"Genius search request failed for query={query!r}: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    logger.warning("%s", message)
                    errors.append(message)

                if isinstance(payload, dict):
                    search_response = payload.get("response")
                    hits = (
                        search_response.get("hits")
                        if isinstance(search_response, dict)
                        else None
                    )
                    for hit in hits or []:
                        if not isinstance(hit, dict):
                            continue
                        result = hit.get("result")
                        if (
                            isinstance(result, dict)
                            and hit.get("type") in (None, "song")
                            and result.get("_type") in (None, "song")
                            and isinstance(result.get("url"), str)
                            and result["url"].startswith("https://genius.com/")
                        ):
                            song_url = result["url"]
                            hit_title = " ".join(str(result.get("title") or "").split())
                            if hit_title:
                                result_title = hit_title
                            primary = result.get("primary_artist")
                            if isinstance(primary, dict):
                                hit_artist = " ".join(
                                    str(primary.get("name") or "").split()
                                )
                                if hit_artist:
                                    result_artist = hit_artist
                            break
                    if not song_url:
                        message = (
                            f"Genius search returned HTTP 200 but no song hit for "
                            f"query={query!r}"
                        )
                        logger.warning("%s", message)
                        errors.append(message)

                if song_url and _remaining() <= 0.5:
                    message = (
                        f"Genius lyrics lookup timed out after "
                        f"{GENIUS_TOTAL_TIMEOUT_SECONDS}s before fetching {song_url}"
                    )
                    logger.warning("%s", message)
                    errors.append(message)
                elif song_url:
                    try:
                        async with session.get(
                            song_url, headers=page_headers, timeout=_budget_timeout()
                        ) as response:
                            if response.status != 200:
                                body = " ".join(
                                    (await response.text(errors="replace")).split()
                                )[:300]
                                message = (
                                    f"Genius song page returned HTTP {response.status} "
                                    f"for {song_url}: {body}"
                                )
                                logger.warning("%s", message)
                                errors.append(message)
                            else:
                                page_html = await response.text(errors="replace")
                                lyrics_text = (
                                    extract_lyrics_from_html(page_html) or None
                                )
                                if lyrics_text:
                                    provider = "Genius"
                                else:
                                    message = (
                                        f"Genius song page returned HTTP 200 but no "
                                        f"lyrics container matched for {song_url}"
                                    )
                                    logger.warning("%s", message)
                                    errors.append(message)
                    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                        message = (
                            f"Genius song page request failed for {song_url}: "
                            f"{type(exc).__name__}: {exc}"
                        )
                        logger.warning("%s", message)
                        errors.append(message)
        except Exception as exc:  # session setup / unexpected aiohttp failure
            message = f"Genius lyrics request failed: {type(exc).__name__}: {exc}"
            logger.warning("%s", message)
            errors.append(message)

    # Optional fallback provider, only when explicitly configured via env.
    fallback_provider = lyrics_fallback_provider() if clean_artist else ""
    fallback_budget = _remaining()
    if (
        not lyrics_text
        and clean_artist
        and fallback_budget > 0.5
        and fallback_provider in {"lyrics.ovh", "lyricsovh", "ovh"}
    ):
        try:
            fallback = await _fetch_lyrics_ovh(
                clean_title, clean_artist, timeout_seconds=fallback_budget
            )
        except LyricsError as exc:
            message = f"Fallback lyrics provider lyrics.ovh failed: {exc}"
            logger.warning("%s", message)
            errors.append(message)
        else:
            if fallback:
                lyrics_text = fallback
                provider = "lyrics.ovh"
                logger.info(
                    "Lyrics served by fallback provider lyrics.ovh for title=%r artist=%r",
                    clean_title,
                    clean_artist,
                )
            else:
                message = "Fallback lyrics provider lyrics.ovh returned no lyrics"
                logger.warning("%s", message)
                errors.append(message)

    error = "; ".join(errors) if errors and not lyrics_text else None
    return LyricsResult(
        title=result_title or clean_title,
        artist=result_artist,
        lyrics=lyrics_text,
        genius_url=song_url,
        provider=provider,
        error=error,
    )


async def fetch_lyrics(title: str, artist: str | None, token: str) -> str | None:
    """Backward-compatible wrapper returning only the lyrics text (or None)."""
    result = await fetch_lyrics_result(title, artist, token)
    return result.lyrics
