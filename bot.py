"""ClaftarMusic — Telegram music recognition and audio variant assistant."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramUnauthorizedError,
)
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, FSInputFile, Message
from aiogram.utils.token import TokenValidationError

import texts as T
from config import (
    BASE_DIR,
    BOT_USERNAME,
    CACHE_DIR,
    EPHEMERAL_STORAGE,
    MAX_INPUT_BYTES,
    MAX_OUTPUT_BYTES,
    MAX_QUERY_LENGTH,
    MAX_TRACK_SECONDS,
    acrcloud_credentials,
    audd_api_key,
    find_ffmpeg,
    genius_api_token,
    get_bot_token,
    lyrics_fallback_provider,
)
from keyboards import (
    build_browser_keyboard,
    build_media_card_keyboard,
    build_start_keyboard,
    build_variants_keyboard,
)
from music import (
    VARIANTS_BY_CODE,
    BrowserItem,
    BrowserSession,
    CachedFileId,
    LyricsError,
    MediaCard,
    MediaError,
    RecognitionError,
    RequestTimings,
    TrackMetadata,
    TrackSession,
    browser_cache_key,
    browser_item_lock,
    browser_store,
    build_filename,
    build_variant,
    cache_key_for_url,
    cache_uploaded_audio,
    copy_cached_audio,
    download_link_video,
    extract_recognition_snippet,
    extract_url,
    extract_video_audio,
    fetch_lyrics_result,
    fetch_track,
    get_cached_audio,
    get_cached_file_id,
    get_cached_source,
    get_item_file_id,
    get_video_file_id,
    identify_uploaded_metadata,
    initialize_cache,
    invalidate_cached_file_id,
    invalidate_item_file_id,
    invalidate_video_file_id,
    is_supported_url,
    media_card_store,
    parse_title_artist,
    probe_link,
    recognize_acrcloud,
    recognize_audd,
    resolve_cached_video,
    run_media_job,
    save_cached_file_id,
    save_item_file_id,
    save_video_file_id,
    search_tracks,
    shutdown_media_executor,
    split_text,
    store,
    truncate,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("claftar")

router = Router(name="claftarmusic")

MENTION_PATTERN = re.compile(rf"@{re.escape(BOT_USERNAME)}\b", re.IGNORECASE)
MIME_EXTENSIONS = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/flac": ".flac",
    "audio/webm": ".webm",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
}
DEFAULT_EXTENSIONS = {
    "voice": ".ogg",
    "video": ".mp4",
    "video_note": ".mp4",
    "audio": ".mp3",
}


def load_token() -> str:
    """Load BOT_TOKEN and stop early when it is missing or still a placeholder."""
    token = get_bot_token()
    if not token or token == "YOUR_TOKEN":
        print(
            "ERROR: BOT_TOKEN is missing or still set to 'YOUR_TOKEN'. "
            f"Paste your Telegram token into {BASE_DIR / '.env'} and try again.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    return token


# ---------------------------------------------------------------------------
# Small message helpers
# ---------------------------------------------------------------------------


def _from_bot(message: Message) -> bool:
    return bool(message.from_user and message.from_user.is_bot)


def _is_private(message: Message) -> bool:
    return message.chat.type == "private"


def _is_reply_to_us(message: Message) -> bool:
    reply = message.reply_to_message
    user = reply.from_user if reply else None
    return bool(user and (user.username or "").lower() == BOT_USERNAME.lower())


def _strip_mention(text: str) -> str:
    cleaned = " ".join(MENTION_PATTERN.sub(" ", text).split())
    return cleaned.lstrip(":,-—– ").strip()


def _addressed_text(message: Message, text: str) -> tuple[bool, str]:
    """Return (was addressed to us, text without our @mention)."""
    mentioned = bool(MENTION_PATTERN.search(text))
    cleaned = _strip_mention(text) if mentioned else " ".join(text.split()).strip()
    return (mentioned or _is_reply_to_us(message)), cleaned


def _media_extension(media: object, kind: str) -> str:
    file_name = getattr(media, "file_name", None)
    if file_name:
        suffix = Path(str(file_name)).suffix.lower()
        if 2 <= len(suffix) <= 9 and suffix[1:].isalnum():
            return suffix
    mime_type = (getattr(media, "mime_type", None) or "").lower()
    return MIME_EXTENSIONS.get(mime_type, DEFAULT_EXTENSIONS.get(kind, ".bin"))


async def _safe_edit(status: Message, text: str) -> bool:
    try:
        await status.edit_text(text)
        return True
    except TelegramAPIError:
        logger.debug("Could not edit status message", exc_info=True)
        return False


async def _delete_status(status: Message) -> None:
    try:
        await status.delete()
    except TelegramAPIError:
        logger.debug("Could not delete status message", exc_info=True)


async def _finish_status(status: Message, text: str) -> None:
    """Replace a status message with a final note/error, or send a new message."""
    if await _safe_edit(status, text):
        return
    try:
        await status.answer(text)
    except TelegramAPIError:
        logger.debug("Could not send final status message", exc_info=True)


async def _finish_failure(message: Message, status: Message | None, text: str) -> None:
    if status is not None:
        await _finish_status(status, text)
        return
    try:
        await message.answer(text)
    except TelegramAPIError:
        logger.debug("Could not report failure", exc_info=True)


# ---------------------------------------------------------------------------
# 10-item browser list rendering
# ---------------------------------------------------------------------------


def _format_duration(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or seconds <= 0:
        return "—"
    total = int(round(seconds))
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _item_source_line(item: BrowserItem) -> str:
    label = T.RAW_CLIP_LABEL if item.raw else T.FULL_TRACK_LABEL
    source = item.source or "Media"
    channel = f" · {truncate(item.channel, 28)}" if item.channel else ""
    return f"{label} • {source}{channel}"


def _build_browser_items(
    raw_item: BrowserItem | None,
    hits: list[Any],
    *,
    identified: str | None = None,
) -> list[BrowserItem]:
    """Combine an optional Raw clip item with search hits into exactly 10 items."""
    items: list[BrowserItem] = []
    if raw_item is not None:
        items.append(raw_item)
    for hit in hits:
        if len(items) >= 10:
            break
        items.append(
            BrowserItem(
                number=len(items) + 1,
                title=hit.title,
                artist=hit.artist,
                channel=hit.channel,
                duration=hit.duration,
                source=_pretty_source(hit.source, hit.target),
                kind="url",
                target=hit.target,
                raw=False,
            )
        )
    while len(items) < 10:
        items.append(
            BrowserItem(
                number=len(items) + 1,
                title="Not available",
                unavailable=True,
            )
        )
    for index, item in enumerate(items, start=1):
        item.number = index
    return items


def _browser_list_text(session: BrowserSession, note: str | None = None) -> str:
    lines = [T.list_header(session.identified)]
    if note:
        lines.append(note)
    lines.append("")
    for item in session.items[:10]:
        if item.unavailable:
            lines.append(f"{item.number}. — (not available)")
            continue
        duration = _format_duration(item.duration)
        lines.append(
            f"{item.number}. {truncate(item.display_title, 72)} ({duration}) — "
            f"{_item_source_line(item)}"
        )
    return "\n".join(lines)


async def _show_browser_list(
    message: Message,
    status: Message | None,
    session: BrowserSession,
    note: str | None = None,
) -> None:
    text = _browser_list_text(session, note)
    keyboard = build_browser_keyboard(
        session.token,
        active=session.active,
        include_extract=session.show_extract,
    )
    if status is not None:
        try:
            await status.edit_text(text, reply_markup=keyboard)
            return
        except TelegramAPIError:
            logger.debug("Could not turn status into the browser list", exc_info=True)
    try:
        await message.answer(text, reply_markup=keyboard)
    except TelegramAPIError:
        logger.exception("Could not send the browser list")


# ---------------------------------------------------------------------------
# Result delivery (native original uploads, Telegram file_id cache, timings)
# ---------------------------------------------------------------------------


def _upload_methods(extension: str) -> tuple[str, ...]:
    """Send m4a/mp3 as audio, ogg/opus as voice, with document fallback."""
    if extension in {"ogg", "opus"}:
        return ("voice", "audio", "document")
    return ("audio", "document")


async def _call_send_method(
    message: Message,
    *,
    payload: Any,
    method: str,
    caption: str,
    reply_markup: Any = None,
    title: str | None = None,
    performer: str | None = None,
) -> Any:
    if method == "voice":
        return await message.answer_voice(
            payload, caption=caption, reply_markup=reply_markup
        )
    if method == "document":
        return await message.answer_document(
            payload, caption=caption, reply_markup=reply_markup
        )
    return await message.answer_audio(
        payload,
        caption=caption,
        title=title,
        performer=performer,
        reply_markup=reply_markup,
    )


def _extract_sent_file_id(sent: Any, method: str) -> str | None:
    if sent is None:
        return None
    target = getattr(sent, method, None)
    if target is None:
        for attribute in ("audio", "voice", "document"):
            target = getattr(sent, attribute, None)
            if target is not None:
                break
    file_id = getattr(target, "file_id", None)
    return file_id if isinstance(file_id, str) and file_id else None


async def _upload_media_with_fallback(
    message: Message,
    audio_path: Path,
    *,
    caption: str,
    reply_markup: Any = None,
    title: str,
    performer: str,
    filename_title: str | None = None,
) -> tuple[Any, str]:
    """Upload a native file without re-encoding; fall back to document if needed."""
    extension = audio_path.suffix.lower().lstrip(".") or "mp3"
    filename = build_filename(filename_title or title, extension)
    last_error: TelegramBadRequest | None = None
    for method in _upload_methods(extension):
        payload = FSInputFile(audio_path, filename=filename)
        try:
            sent = await _call_send_method(
                message,
                payload=payload,
                method=method,
                caption=caption,
                reply_markup=reply_markup,
                title=title,
                performer=performer,
            )
            return sent, method
        except TelegramBadRequest as exc:
            last_error = exc
            logger.info(
                "Telegram rejected upload method=%s for ext=%s; trying fallback",
                method,
                extension,
            )
    if last_error is not None:
        raise last_error
    raise RuntimeError("No Telegram upload method configured")


async def _send_result(
    message: Message,
    *,
    audio_path: Path,
    title: str,
    artist: str | None,
    origin: str,
    cache_key: str,
    timings: RequestTimings,
) -> None:
    token = store.new_token()
    store.put(
        TrackSession(
            token=token,
            title=title,
            artist=artist,
            cache_key=cache_key,
        )
    )
    display_artist = artist or T.UNKNOWN_ARTIST
    display_title = truncate(title, 64)
    display_performer = truncate(display_artist, 64)
    caption = T.result_caption(
        truncate(title, 110), truncate(display_artist, 80), origin
    )
    keyboard = build_variants_keyboard(token)
    cache_prefix = cache_key[:12]
    effect = "orig"

    # 1) Reuse the previously uploaded Telegram file_id: zero upload bytes.
    cached = await asyncio.to_thread(get_cached_file_id, cache_key, effect)
    if cached is not None:
        started = time.perf_counter()
        try:
            await _call_send_method(
                message,
                payload=cached.file_id,
                method=cached.method,
                caption=caption,
                reply_markup=keyboard,
                title=display_title,
                performer=display_performer,
            )
        except TelegramBadRequest:
            logger.info(
                "Cached file_id rejected effect=%s cache_key=%s; uploading a fresh copy",
                effect,
                cache_prefix,
            )
            await asyncio.to_thread(invalidate_cached_file_id, cache_key, effect)
        else:
            timings.upload_s = time.perf_counter() - started
            return

    # 2) First send for this cache entry: upload the native file as-is.
    upload_started = time.perf_counter()
    sent, method = await _upload_media_with_fallback(
        message,
        audio_path,
        caption=caption,
        reply_markup=keyboard,
        title=display_title,
        performer=display_performer,
    )
    timings.upload_s = time.perf_counter() - upload_started
    file_id = _extract_sent_file_id(sent, method)
    if file_id:
        await asyncio.to_thread(save_cached_file_id, cache_key, effect, file_id, method)


def _variant_send_meta(
    session: TrackSession, variant_code: str
) -> tuple[str, str, str, str]:
    variant = VARIANTS_BY_CODE[variant_code]
    variant_name = variant.label.split(" ", 1)[-1]
    title = truncate(f"{session.title} ({variant_name})", 64)
    artist = truncate(session.artist or T.UNKNOWN_ARTIST, 64)
    caption = T.variant_caption(
        variant.label,
        truncate(session.title, 110),
        artist,
    )
    filename_title = f"{session.title} - {variant_name}"
    return title, artist, caption, filename_title


async def _send_variant_by_file_id(
    message: Message,
    session: TrackSession,
    variant_code: str,
    cached: CachedFileId,
) -> Any:
    title, artist, caption, _ = _variant_send_meta(session, variant_code)
    return await _call_send_method(
        message,
        payload=cached.file_id,
        method=cached.method,
        caption=caption,
        title=title,
        performer=artist,
    )


async def _send_variant_result(
    message: Message,
    session: TrackSession,
    variant_code: str,
    audio_path: Path,
) -> tuple[Any, str]:
    title, artist, caption, filename_title = _variant_send_meta(session, variant_code)
    return await _upload_media_with_fallback(
        message,
        audio_path,
        caption=caption,
        title=title,
        performer=artist,
        filename_title=filename_title,
    )


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(T.WELCOME_TEXT, reply_markup=build_start_keyboard())


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(T.WELCOME_TEXT, reply_markup=build_start_keyboard())


@router.message(Command("search"))
async def cmd_search(message: Message) -> None:
    if _from_bot(message):
        return
    _, _, args = (message.text or "").partition(" ")
    query = args.strip()
    if not query:
        await message.answer(T.ERR_QUERY_EMPTY)
        return
    await _process_query(message, query)


# ---------------------------------------------------------------------------
# URL and text query processing
# ---------------------------------------------------------------------------


_SOURCE_NAMES = {
    "youtube": "YouTube",
    "instagram": "Instagram",
    "tiktok": "TikTok",
    "snapchat": "Snapchat",
    "likee": "Likee",
    "pinterest": "Pinterest",
    "threads": "Threads",
    "soundcloud": "SoundCloud",
}


def _pretty_source(source: str | None, url: str | None = None) -> str:
    raw = " ".join(str(source or "").split())
    lowered = raw.lower()
    for key, name in _SOURCE_NAMES.items():
        if key in lowered:
            return name
    if not raw and url:
        host = (urlsplit(url).hostname or "").lower()
        for key, name in _SOURCE_NAMES.items():
            if key in host:
                return name
        return host.removeprefix("www.") or "Web"
    return raw or "Web"


def _media_card_caption(card: MediaCard) -> str:
    caption = T.MEDIA_CARD_CAPTION
    if card.identified_title:
        line = (
            f"{card.identified_artist} - {card.identified_title}"
            if card.identified_artist
            else card.identified_title
        )
        caption += f"\n🎵 {line}"
    return caption


def _card_audio_caption(card: MediaCard) -> str:
    title = card.identified_title or card.title
    artist = card.identified_artist or card.artist
    lines: list[str] = []
    if title:
        lines.append(f"🎵 {artist + ' - ' if artist else ''}{title}")
    lines.append(T.MEDIA_CARD_CAPTION)
    return "\n".join(lines)


async def _call_video_send(
    message: Any, *, payload: Any, method: str, caption: str, reply_markup: Any
) -> Any:
    if method == "document":
        return await message.answer_document(
            payload, caption=caption, reply_markup=reply_markup
        )
    return await message.answer_video(
        payload,
        caption=caption,
        reply_markup=reply_markup,
        supports_streaming=True,
    )


async def _upload_video_with_fallback(
    message: Any, video_path: Path, *, caption: str, reply_markup: Any, title: str
) -> tuple[Any, str]:
    extension = video_path.suffix.lower().lstrip(".") or "mp4"
    filename = build_filename(title or "video", extension)
    last_error: TelegramBadRequest | None = None
    for method in ("video", "document"):
        payload = FSInputFile(video_path, filename=filename)
        try:
            sent = await _call_video_send(
                message,
                payload=payload,
                method=method,
                caption=caption,
                reply_markup=reply_markup,
            )
            return sent, method
        except TelegramBadRequest as exc:
            last_error = exc
            logger.info(
                "Telegram rejected video upload method=%s for ext=%s; trying fallback",
                method,
                extension,
            )
    if last_error is not None:
        raise last_error
    raise RuntimeError("No Telegram video upload method configured")


async def _send_video_card(
    message: Any,
    card: MediaCard,
    video_path: Path,
    timings: RequestTimings,
) -> Any:
    caption = _media_card_caption(card)
    keyboard = build_media_card_keyboard(card.token)
    cached = await asyncio.to_thread(get_video_file_id, card.cache_key)
    if cached is not None:
        started = time.perf_counter()
        try:
            sent = await _call_video_send(
                message,
                payload=cached.file_id,
                method=cached.method,
                caption=caption,
                reply_markup=keyboard,
            )
        except TelegramBadRequest:
            logger.info(
                "Cached video file_id rejected cache_key=%s; uploading fresh copy",
                card.cache_key[:12],
            )
            await asyncio.to_thread(invalidate_video_file_id, card.cache_key)
        else:
            timings.upload_s += time.perf_counter() - started
            timings.cache_hit = True
            return sent
    upload_started = time.perf_counter()
    sent, method = await _upload_video_with_fallback(
        message,
        video_path,
        caption=caption,
        reply_markup=keyboard,
        title=card.title,
    )
    timings.upload_s += time.perf_counter() - upload_started
    file_id = _extract_sent_file_id(sent, method)
    if file_id:
        await asyncio.to_thread(save_video_file_id, card.cache_key, file_id, method)
    return sent


async def _ensure_card_audio(
    card: MediaCard, work_dir: Path, timings: RequestTimings
) -> tuple[Path, str]:
    """Return cached raw audio extracted from the card video (ffmpeg if needed)."""
    if card.audio_cache_key:
        record = await asyncio.to_thread(get_cached_audio, card.audio_cache_key)
        if record is not None:
            timings.cache_hit = True
            return record.path, record.key
    video_path = await asyncio.to_thread(resolve_cached_video, card.video_name)
    if video_path is None:
        video = await run_media_job(download_link_video, card.url, work_dir, T.ERR_URL)
        timings.download_s += video.download_seconds
        timings.extract_s += video.extract_seconds
        timings.cache_hit = timings.cache_hit or video.cache_hit
        card.video_name = video.path.name
        if not card.title or card.title == "Video":
            card.title = video.title
        if not card.artist and video.artist:
            card.artist = video.artist
        if not card.channel and video.channel:
            card.channel = video.channel
        media_card_store.put(card)
        video_path = video.path
    ffmpeg_started = time.perf_counter()
    native_audio = await run_media_job(extract_video_audio, video_path, work_dir)
    timings.ffmpeg_s += time.perf_counter() - ffmpeg_started
    audio_key, cached_path, audio_hit = await run_media_job(
        cache_uploaded_audio, native_audio, card.title or "Audio", card.artist
    )
    timings.cache_hit = timings.cache_hit or audio_hit
    card.audio_cache_key = audio_key
    media_card_store.put(card)
    return cached_path, audio_key


async def _process_url(message: Message, url: str) -> None:
    """Incoming link flow: send the video card first, then optional AudD line."""
    status: Message | None = None
    key = browser_cache_key("link", url)
    timings = RequestTimings(cache_key=key, url_hash=key[:12])
    try:
        status = await message.answer(T.STATUS_LOOKUP)
        with tempfile.TemporaryDirectory(prefix="claftar_link_") as temp_name:
            temp_dir = Path(temp_name)
            video = await run_media_job(download_link_video, url, temp_dir, T.ERR_URL)
            timings.extract_s += video.extract_seconds
            timings.download_s += video.download_seconds
            timings.cache_hit = timings.cache_hit or video.cache_hit
            card = MediaCard(
                token=media_card_store.new_token(),
                cache_key=video.cache_key,
                url=url,
                video_name=video.path.name,
                title=video.title,
                artist=video.artist,
                channel=video.channel,
                duration=video.duration,
                source=video.source,
            )
            media_card_store.put(card)
            # AudD is NOT run here: the video card is delivered immediately and
            # recognition happens only when the user taps "Download song".
            await _send_video_card(message, card, video.path, timings)
            await _delete_status(status)
            status = None
    except MediaError as exc:
        await _finish_failure(message, status, str(exc))
    except TelegramAPIError:
        logger.exception("Telegram error while processing a link")
        await _finish_failure(message, status, T.ERR_TELEGRAM)
    except Exception:
        logger.exception("Unexpected error while processing a link")
        await _finish_failure(message, status, T.ERR_GENERIC)
    finally:
        timings.log()


async def _process_query(message: Message, raw_query: str) -> None:
    query = " ".join(raw_query.split())[:MAX_QUERY_LENGTH]
    if len(query) < 2:
        await message.answer(T.ERR_QUERY_EMPTY)
        return

    status: Message | None = None
    key = browser_cache_key("query", query)
    timings = RequestTimings(cache_key=key, url_hash=key[:12])
    try:
        status = await message.answer(T.search_status(truncate(query, 70)))
        hits, search_s = await run_media_job(search_tracks, query, 10)
        timings.extract_s = search_s
        if not hits:
            await _finish_failure(message, status, T.ERR_NOT_FOUND)
            return
        items = _build_browser_items(None, hits, identified=None)
        parsed_artist, parsed_title = parse_title_artist(query)
        session = BrowserSession(
            token=browser_store.new_token(),
            cache_key=key,
            items=items,
            identified=None,
            query=query,
            title=parsed_title or query,
            artist=parsed_artist,
        )
        browser_store.put(session)
        await _show_browser_list(message, status, session)
    except TelegramAPIError:
        logger.exception("Telegram error while processing a search query")
        await _finish_failure(message, status, T.ERR_TELEGRAM)
    except Exception:
        logger.exception("Unexpected error while processing a search query")
        await _finish_failure(message, status, T.ERR_GENERIC)
    finally:
        timings.log()


# ---------------------------------------------------------------------------
# Voice / video / video note / audio processing
# ---------------------------------------------------------------------------


async def _fingerprint_audio(
    audio_path: Path,
    status: Message | None,
    timings: RequestTimings | None = None,
) -> tuple[Any, str, str | None]:
    """Run the optional AudD / ACRCloud fingerprint hooks on local audio.

    Returns (Recognition | None, origin, note). note is None when a hook
    answered cleanly (match or clean no-match handled by caller).
    """
    audd_key = audd_api_key()
    acr = None if audd_key else acrcloud_credentials()
    if not audd_key and not acr:
        return None, T.ORIGIN_AUDD, "unavailable"
    if status is not None:
        await _safe_edit(status, T.STATUS_RECOGNIZE)
    recognized = None
    origin = T.ORIGIN_AUDD
    started = time.perf_counter()
    try:
        if audd_key:
            recognized = await recognize_audd(audio_path, audd_key)
        if recognized is None:
            if acr is None:
                acr = acrcloud_credentials()
            if acr is not None:
                origin = T.ORIGIN_ACRCLOUD
                recognized = await recognize_acrcloud(audio_path, *acr)
    except (RecognitionError, MediaError) as exc:
        logger.warning("Audio fingerprinting unavailable: %s", exc)
        return None, origin, "failed"
    except Exception:
        logger.exception("Unexpected audio fingerprinting failure")
        return None, origin, "failed"
    finally:
        if timings is not None:
            timings.audd_s += time.perf_counter() - started
    return recognized, origin, None


async def _identify_media(
    message: Message,
    media: object,
    kind: str,
    audio_path: Path,
    status: Message,
    timings: RequestTimings | None = None,
) -> tuple[str, str | None, str, str | None]:
    """Return (title, artist, origin, note). Metadata first, then fingerprinting."""
    tag_title = getattr(media, "title", None)
    tag_artist = getattr(media, "performer", None)
    caption = message.caption or ""
    file_name = getattr(media, "file_name", None)
    if tag_title or tag_artist:
        origin = T.ORIGIN_AUDIO_TAGS
    elif caption and not extract_url(caption):
        origin = T.ORIGIN_CAPTION
    elif file_name:
        origin = T.ORIGIN_FILE
    else:
        origin = T.ORIGIN_MEDIA

    title, artist = identify_uploaded_metadata(
        tag_title, tag_artist, caption, file_name, fallback_title=T.UNKNOWN_TITLE
    )
    has_artist = bool(artist)
    has_title = bool(title) and title != T.UNKNOWN_TITLE
    fallback_note = None if (has_artist and has_title) else T.NOTE_METADATA_ONLY
    if has_artist and has_title:
        return title, artist, origin, None

    recognized, recognition_origin, fp_note = await _fingerprint_audio(
        audio_path, status, timings
    )
    if recognized is not None:
        return (
            recognized.title,
            recognized.artist or artist,
            recognition_origin,
            None,
        )
    if fp_note == "unavailable":
        return title, artist, origin, T.NOTE_AUDD_UNCONFIGURED
    if fp_note == "failed":
        return title, artist, origin, T.NOTE_AUDD_FAILED
    return title, artist, origin, T.NOTE_AUDD_NO_MATCH


@router.message(F.voice)
@router.message(F.video)
@router.message(F.video_note)
@router.message(F.audio)
async def handle_media(message: Message) -> None:
    if _from_bot(message):
        return

    if message.voice is not None:
        media, kind = message.voice, "voice"
    elif message.video is not None:
        media, kind = message.video, "video"
    elif message.video_note is not None:
        media, kind = message.video_note, "video_note"
    elif message.audio is not None:
        media, kind = message.audio, "audio"
    else:
        return

    if media.file_size and media.file_size > MAX_INPUT_BYTES:
        await message.answer(T.ERR_INPUT_TOO_BIG)
        return
    duration = getattr(media, "duration", None)
    if (
        isinstance(duration, (int, float))
        and not isinstance(duration, bool)
        and duration > MAX_TRACK_SECONDS
    ):
        await message.answer(T.ERR_TOO_LONG)
        return

    status: Message | None = None
    timings = RequestTimings()
    try:
        status = await message.answer(T.STATUS_MEDIA_DOWNLOAD)
        with tempfile.TemporaryDirectory(prefix="claftar_") as temp_name:
            temp_dir = Path(temp_name)
            source_path = temp_dir / f"input{_media_extension(media, kind)}"
            if message.bot is None:
                raise MediaError(T.ERR_TELEGRAM)
            download_started = time.perf_counter()
            try:
                await message.bot.download(media, destination=source_path, timeout=120)
            except TelegramAPIError as exc:
                logger.warning("Telegram media download failed: %s", exc)
                raise MediaError(T.ERR_MEDIA_DOWNLOAD) from exc
            timings.download_s = time.perf_counter() - download_started

            if not source_path.exists() or source_path.stat().st_size == 0:
                raise MediaError(T.ERR_MEDIA_DOWNLOAD)
            if source_path.stat().st_size > MAX_INPUT_BYTES:
                raise MediaError(T.ERR_INPUT_TOO_BIG)

            if kind in {"audio", "voice"}:
                # Already native audio: cache and send it as-is, no FFmpeg.
                native_audio = source_path
            else:
                # A video/video-note container cannot be sent as audio, so
                # extract its audio stream once; stream copy is tried first.
                await _safe_edit(status, T.STATUS_EXTRACT)
                ffmpeg_started = time.perf_counter()
                native_audio = await run_media_job(
                    extract_video_audio, source_path, temp_dir
                )
                timings.ffmpeg_s += time.perf_counter() - ffmpeg_started

            # Metadata first; if incomplete and a fingerprint hook is configured,
            # cut a short 12 s snippet with ffmpeg and send only that to AudD.
            pre_title, pre_artist = identify_uploaded_metadata(
                getattr(media, "title", None),
                getattr(media, "performer", None),
                message.caption or "",
                getattr(media, "file_name", None),
                fallback_title=T.UNKNOWN_TITLE,
            )
            metadata_complete = bool(pre_artist) and bool(pre_title) and pre_title != T.UNKNOWN_TITLE
            recognition_audio = native_audio
            if not metadata_complete and (audd_api_key() or acrcloud_credentials()):
                await _safe_edit(status, T.STATUS_RECOGNIZE)
                ffmpeg_started = time.perf_counter()
                try:
                    recognition_audio = await run_media_job(
                        extract_recognition_snippet, native_audio, temp_dir
                    )
                except MediaError as exc:
                    logger.warning("Recognition snippet failed, using native audio: %s", exc)
                    recognition_audio = native_audio
                else:
                    timings.ffmpeg_s += time.perf_counter() - ffmpeg_started

            title, artist, origin, note = await _identify_media(
                message, media, kind, recognition_audio, status, timings
            )
            cache_key, _, cache_hit = await run_media_job(
                cache_uploaded_audio, native_audio, title, artist
            )
            timings.cache_key = cache_key
            timings.cache_hit = cache_hit

            # List-first: build the 10-item list from metadata; download only
            # the item the user taps later.
            if artist:
                query = f"{artist} {title}"
            elif title and title != T.UNKNOWN_TITLE:
                query = title
            else:
                query = ""
            if query:
                hits, search_s = await run_media_job(search_tracks, query, 9)
                timings.extract_s += search_s
            else:
                hits = []
            identified = (
                f"{artist} - {title}" if artist else (title if title != T.UNKNOWN_TITLE else None)
            )
            raw_item = BrowserItem(
                number=1,
                title=title,
                artist=artist,
                duration=duration if isinstance(duration, (int, float)) else None,
                source=T.SOURCE_LABEL_UPLOAD,
                kind="cached",
                audio_key=cache_key,
                raw=True,
            )
            items = _build_browser_items(raw_item, hits, identified=identified)
            session = BrowserSession(
                token=browser_store.new_token(),
                cache_key=cache_key,
                items=items,
                identified=identified,
                query=query or None,
                title=title,
                artist=artist,
                show_extract=True,
            )
            browser_store.put(session)
            await _show_browser_list(message, status, session, note)
    except MediaError as exc:
        await _finish_failure(message, status, str(exc))
    except TelegramAPIError:
        logger.exception("Telegram error while processing media")
        await _finish_failure(message, status, T.ERR_TELEGRAM)
    except Exception:
        logger.exception("Unexpected error while processing media")
        await _finish_failure(message, status, T.ERR_GENERIC)
    finally:
        timings.log()


# ---------------------------------------------------------------------------
# Plain text: links and search queries (private chats and groups)
# ---------------------------------------------------------------------------


@router.message(F.text)
async def handle_text(message: Message) -> None:
    if _from_bot(message):
        return
    text = " ".join((message.text or "").split()).strip()
    if not text:
        return

    private = _is_private(message)
    url = extract_url(text)
    if url:
        addressed, _ = _addressed_text(message, text)
        # In groups only react to supported media hosts or an explicit mention/reply.
        if private or addressed or is_supported_url(url):
            await _process_url(message, url)
        return

    if text.startswith("/"):
        if private:
            await message.answer(T.ERR_UNKNOWN_COMMAND)
        return

    if private:
        await _process_query(message, text)
        return

    addressed, cleaned = _addressed_text(message, text)
    if addressed and len(cleaned) >= 2:
        await _process_query(message, cleaned)


# ---------------------------------------------------------------------------
# Inline callback handlers
# ---------------------------------------------------------------------------


async def _prepare_session_audio(session: TrackSession, work_dir: Path) -> Path:
    """Copy the cached native original into a temporary effect workspace.

    On ephemeral storage (Render free) the original is not kept on disk, so it
    is re-fetched from the stored source URL directly into the temporary
    workspace, which is deleted right after the result is sent.
    """
    source_path = await run_media_job(copy_cached_audio, session.cache_key, work_dir)
    if source_path is None:
        source_url = await asyncio.to_thread(get_cached_source, session.cache_key)
        if not source_url:
            raise MediaError(T.ERR_CALLBACK_EXPIRED)
        fetched = await run_media_job(
            fetch_track, source_url, work_dir, T.ERR_CALLBACK_EXPIRED
        )
        source_path = fetched.path
    if source_path is None:
        raise MediaError(T.ERR_CALLBACK_EXPIRED)
    size = source_path.stat().st_size
    if size <= 0:
        raise MediaError(T.ERR_CALLBACK_EXPIRED)
    if size > MAX_OUTPUT_BYTES:
        raise MediaError(T.ERR_TOO_BIG)
    return source_path


async def _handle_lyrics_callback(
    callback: CallbackQuery,
    message: Message,
    session: TrackSession,
    variant_label: str,
) -> None:
    has_identity = bool(session.artist) or (
        bool(session.title) and session.title != T.UNKNOWN_TITLE
    )
    if not has_identity:
        await callback.answer(T.ERR_LYRICS_NO_TRACK, show_alert=True)
        return

    token = genius_api_token()
    fallback_ready = bool(lyrics_fallback_provider()) and bool(session.artist)
    if not token and not fallback_ready:
        await callback.answer(T.ERR_LYRICS_TOKEN, show_alert=True)
        return

    await callback.answer(T.variant_short_status(variant_label))
    status: Message | None = None
    timings = RequestTimings(
        cache_key=session.cache_key,
        url_hash=session.cache_key[:12],
        cache_hit=True,
    )
    try:
        status = await message.answer(T.STATUS_LYRICS)
        lookup_started = time.perf_counter()
        result = await fetch_lyrics_result(session.title, session.artist, token)
        timings.genius_s += time.perf_counter() - lookup_started
        if result.error:
            logger.warning(
                "Lyrics lookup for title=%r artist=%r finished without lyrics: %s",
                session.title,
                session.artist,
                result.error,
            )
        send_started = time.perf_counter()
        await _deliver_lyrics_result(message, status, result)
        timings.upload_s += time.perf_counter() - send_started
    except LyricsError as exc:
        logger.warning(
            "Lyrics lookup failed for title=%r artist=%r: %s: %s",
            session.title,
            session.artist,
            type(exc).__name__,
            exc,
        )
        await _finish_failure(message, status, T.ERR_LYRICS_FAILED)
    except TelegramAPIError:
        logger.exception("Telegram error while fetching lyrics")
        await _finish_failure(message, status, T.ERR_TELEGRAM)
    except Exception:
        logger.exception("Unexpected error while fetching lyrics")
        await _finish_failure(message, status, T.ERR_GENERIC)
    finally:
        timings.log()


def _effect_keyboard(audio_key: str, title: str, artist: str | None) -> Any:
    if not audio_key:
        return None
    token = store.new_token()
    store.put(
        TrackSession(
            token=token,
            title=title or T.UNKNOWN_TITLE,
            artist=artist,
            cache_key=audio_key,
        )
    )
    return build_variants_keyboard(token)


def _browser_item_payload(item: BrowserItem) -> tuple[str, str, str | None]:
    caption = T.item_caption(
        truncate(item.title, 100),
        item.artist,
        _item_source_line(item),
        raw=item.raw,
    )
    return caption, item.title, item.artist


async def _send_item_by_file_id(
    message: Message,
    item: BrowserItem,
    cached: CachedFileId,
    timings: RequestTimings,
) -> None:
    caption, title, artist = _browser_item_payload(item)
    keyboard = _effect_keyboard(item.audio_key, title, artist)
    started = time.perf_counter()
    await _call_send_method(
        message,
        payload=cached.file_id,
        method=cached.method,
        caption=caption,
        reply_markup=keyboard,
        title=truncate(title, 64),
        performer=truncate(artist or T.UNKNOWN_ARTIST, 64),
    )
    timings.upload_s += time.perf_counter() - started
    timings.cache_hit = True


async def _run_browser_item(
    callback: CallbackQuery,
    message_obj: Any,
    session: BrowserSession,
    item: BrowserItem,
    *,
    highlight: bool,
    answer_text: str,
) -> None:
    """Lazily load and send one browser item (shared by N, Extract and raw)."""
    number = item.number
    message: Any = message_obj
    await callback.answer(answer_text)
    if highlight:
        session.active = number
        try:
            await message.edit_reply_markup(
                reply_markup=build_browser_keyboard(
                    session.token,
                    active=number,
                    include_extract=session.show_extract,
                )
            )
        except TelegramAPIError:
            logger.debug("Could not highlight the active browser button", exc_info=True)

    timings = RequestTimings(cache_key=session.cache_key, url_hash=session.cache_key[:12])
    status: Message | None = None
    try:
        # 1) Persistent (cache_key, N) file_id hit: send immediately, no yt-dlp.
        cached = await asyncio.to_thread(get_item_file_id, session.cache_key, number)
        if cached is not None:
            try:
                await _send_item_by_file_id(message, item, cached, timings)
            except TelegramBadRequest:
                logger.info(
                    "Cached item file_id rejected item=%d cache_key=%s; reloading",
                    number,
                    session.cache_key[:12],
                )
                await asyncio.to_thread(
                    invalidate_item_file_id, session.cache_key, number
                )
            else:
                return

        status = await message.answer(T.STATUS_PREPARE_ITEM)
        # Lock only (session_id, item_index): other numbers download in parallel
        # and the browser message/keyboard is never locked or removed.
        async with browser_item_lock(session.token, number):
            # Another click may have filled the item cache while waiting.
            cached = await asyncio.to_thread(
                get_item_file_id, session.cache_key, number
            )
            if cached is not None:
                try:
                    await _send_item_by_file_id(message, item, cached, timings)
                except TelegramBadRequest:
                    await asyncio.to_thread(
                        invalidate_item_file_id, session.cache_key, number
                    )
                else:
                    await _delete_status(status)
                    return

            with tempfile.TemporaryDirectory(prefix="claftar_item_") as temp_name:
                if item.kind == "video":
                    # Raw clip audio extracted lazily from a cached link video.
                    video_path = await asyncio.to_thread(
                        resolve_cached_video, item.target
                    )
                    if video_path is None:
                        raise MediaError(T.ERR_CALLBACK_EXPIRED)
                    ffmpeg_started = time.perf_counter()
                    native_audio = await run_media_job(
                        extract_video_audio, video_path, Path(temp_name)
                    )
                    timings.ffmpeg_s += time.perf_counter() - ffmpeg_started
                    audio_key, cached_path, audio_hit = await run_media_job(
                        cache_uploaded_audio,
                        native_audio,
                        item.title or "Audio",
                        item.artist,
                    )
                    timings.cache_hit = timings.cache_hit or audio_hit
                    audio_path = cached_path
                    title = item.title or "Audio"
                    artist = item.artist
                    item.kind = "cached"
                    item.audio_key = audio_key
                    browser_store.put(session)
                elif item.kind == "cached":
                    record = await asyncio.to_thread(get_cached_audio, item.audio_key)
                    if record is not None:
                        audio_path = record.path
                        audio_key = record.key
                        title = item.title
                        artist = item.artist
                        timings.cache_hit = True
                    else:
                        # Ephemeral storage: audio was not kept on disk, so
                        # re-fetch it into the per-request temp workspace.
                        source_url = await asyncio.to_thread(
                            get_cached_source, item.audio_key
                        )
                        if not source_url:
                            raise MediaError(T.ERR_CALLBACK_EXPIRED)
                        fetched = await run_media_job(
                            fetch_track, source_url, Path(temp_name), T.ERR_URL
                        )
                        timings.extract_s += fetched.extract_seconds
                        timings.download_s += fetched.download_seconds
                        audio_path = fetched.path
                        audio_key = fetched.cache_key or item.audio_key
                        title = fetched.title or item.title
                        artist = fetched.artist or item.artist
                else:
                    fetched = await run_media_job(
                        fetch_track, item.target, Path(temp_name), T.ERR_URL
                    )
                    timings.extract_s = fetched.extract_seconds
                    timings.download_s = fetched.download_seconds
                    timings.cache_hit = timings.cache_hit or fetched.cache_hit
                    audio_path = fetched.path
                    audio_key = fetched.cache_key
                    title = fetched.title or item.title
                    artist = fetched.artist or item.artist
                    item.title = title
                    item.artist = artist
                    item.audio_key = audio_key

                caption, _, _ = _browser_item_payload(item)
                keyboard = _effect_keyboard(audio_key, title, artist)
                await _safe_edit(status, T.STATUS_UPLOAD)
                upload_started = time.perf_counter()
                sent, method = await _upload_media_with_fallback(
                    message,
                    audio_path,
                    caption=caption,
                    reply_markup=keyboard,
                    title=truncate(title, 64),
                    performer=truncate(artist or T.UNKNOWN_ARTIST, 64),
                    filename_title=title,
                )
                timings.upload_s += time.perf_counter() - upload_started
                file_id = _extract_sent_file_id(sent, method)
                if file_id:
                    await asyncio.to_thread(
                        save_item_file_id,
                        session.cache_key,
                        number,
                        file_id,
                        method,
                    )
                    await asyncio.to_thread(
                        save_cached_file_id, audio_key, "orig", file_id, method
                    )
    except MediaError as exc:
        await _finish_failure(message, status, str(exc))
    except TelegramBadRequest:
        logger.exception("Telegram rejected the selected browser item upload")
        await _finish_failure(message, status, T.ERR_VARIANT)
    except TelegramAPIError:
        logger.exception("Telegram error while loading the selected item")
        await _finish_failure(message, status, T.ERR_TELEGRAM)
    except Exception:
        logger.exception("Unexpected error while loading the selected item")
        await _finish_failure(message, status, T.ERR_GENERIC)
    else:
        if status is not None:
            await _delete_status(status)
    finally:
        timings.log()


@router.callback_query(F.data.startswith("b:"))
async def handle_browser_callback(callback: CallbackQuery) -> None:
    if callback.from_user and callback.from_user.is_bot:
        await callback.answer()
        return
    parts = (callback.data or "").split(":")
    message_obj = callback.message
    if (
        len(parts) != 3
        or message_obj is None
        or not hasattr(message_obj, "answer_audio")
    ):
        await callback.answer(T.ERR_CALLBACK_EXPIRED, show_alert=True)
        return
    _, token, number_text = parts
    try:
        number = int(number_text)
    except ValueError:
        await callback.answer(T.ERR_CALLBACK_EXPIRED, show_alert=True)
        return
    session = browser_store.get(token)
    item = (
        next((entry for entry in session.items if entry.number == number), None)
        if session is not None
        else None
    )
    if session is None or item is None:
        await callback.answer(T.ERR_LIST_EXPIRED, show_alert=True)
        return
    if item.unavailable:
        await callback.answer(T.ERR_ITEM_UNAVAILABLE, show_alert=True)
        return
    await _run_browser_item(
        callback,
        message_obj,
        session,
        item,
        highlight=True,
        answer_text=T.STATUS_PREPARE_ITEM,
    )


@router.callback_query(F.data.startswith("x:"))
async def handle_extract_callback(callback: CallbackQuery) -> None:
    """Explicit 'Extract audio from video' action -> raw clip audio item."""
    if callback.from_user and callback.from_user.is_bot:
        await callback.answer()
        return
    parts = (callback.data or "").split(":")
    message_obj = callback.message
    token = parts[1] if len(parts) == 2 else ""
    session = browser_store.get(token) if token else None
    if (
        session is None
        or message_obj is None
        or not hasattr(message_obj, "answer_audio")
    ):
        await callback.answer(T.ERR_LIST_EXPIRED, show_alert=True)
        return
    item = next(
        (entry for entry in session.items if entry.raw and not entry.unavailable),
        None,
    )
    if item is None:
        await callback.answer(T.ERR_ITEM_UNAVAILABLE, show_alert=True)
        return
    await _run_browser_item(
        callback,
        message_obj,
        session,
        item,
        highlight=False,
        answer_text=T.STATUS_EXTRACT,
    )


def _lyrics_unavailable_text(result: Any) -> str:
    """English fallback view with Genius song URL/metadata instead of dead error."""
    lines = [
        "📜 Lyrics text is not available for this track.",
        f"🎵 Title: {truncate(result.title, 140)}",
        f"🧑‍🎤 Artist: {truncate(result.artist or T.UNKNOWN_ARTIST, 100)}",
    ]
    if result.genius_url:
        lines.append(f"🌐 Genius page: {result.genius_url}")
    if result.error:
        lines.append(f"⚠️ Details: {truncate(result.error, 350)}")
    return "\n".join(lines)


async def _deliver_lyrics_text(
    message: Any,
    status: Message,
    title: str,
    artist: str | None,
    lyrics: str,
    provider: str | None = None,
) -> None:
    header = f"📜 {truncate(title, 120)}"
    if artist:
        header += f" — {truncate(artist, 80)}"
    if provider and provider.lower() != "genius":
        header += f"\n🌐 Source: {provider}"
    chunks = split_text(f"{header}\n\n{lyrics}", limit=3900)
    if not chunks:
        await _finish_status(status, T.ERR_LYRICS_NOT_FOUND)
        return
    try:
        await status.edit_text(chunks[0])
    except TelegramAPIError:
        logger.debug("Could not put lyrics into the status message", exc_info=True)
        try:
            await message.answer(chunks[0])
            await _delete_status(status)
        except TelegramAPIError:
            logger.exception("Could not send lyrics")
            return
    try:
        for chunk in chunks[1:]:
            await message.answer(chunk)
    except TelegramAPIError:
        logger.exception("Could not send remaining lyrics chunks")


async def _deliver_lyrics_result(message: Any, status: Message, result: Any) -> None:
    if result.lyrics:
        await _deliver_lyrics_text(
            message,
            status,
            result.title,
            result.artist,
            result.lyrics,
            provider=result.provider,
        )
        return
    await _finish_status(status, _lyrics_unavailable_text(result))


@router.callback_query(F.data.startswith("l:"))
async def handle_browser_lyrics_callback(callback: CallbackQuery) -> None:
    """Lyrics button on the browser list: Genius lookup for active/top track."""
    if callback.from_user and callback.from_user.is_bot:
        await callback.answer()
        return
    parts = (callback.data or "").split(":")
    message_obj = callback.message
    token = parts[1] if len(parts) == 2 else ""
    session = browser_store.get(token) if token else None
    if (
        session is None
        or message_obj is None
        or not hasattr(message_obj, "answer")
    ):
        await callback.answer(T.ERR_LIST_EXPIRED, show_alert=True)
        return
    message: Any = message_obj
    title = session.title
    artist = session.artist
    if session.active is not None:
        active_item = next(
            (entry for entry in session.items if entry.number == session.active),
            None,
        )
        if active_item is not None and not active_item.unavailable:
            title = active_item.title
            artist = active_item.artist or artist
    if not title and session.query:
        parsed_artist, parsed_title = parse_title_artist(session.query)
        title = parsed_title
        artist = artist or parsed_artist
    if not title or (title == T.UNKNOWN_TITLE and not artist):
        await callback.answer(T.ERR_LYRICS_NO_TRACK, show_alert=True)
        return
    genius_token = genius_api_token()
    fallback_ready = bool(lyrics_fallback_provider()) and bool(artist)
    if not genius_token and not fallback_ready:
        await callback.answer(T.ERR_LYRICS_TOKEN, show_alert=True)
        return

    await callback.answer(T.variant_short_status("📜 Lyrics"))
    timings = RequestTimings(
        cache_key=session.cache_key,
        url_hash=session.cache_key[:12],
        cache_hit=True,
    )
    status: Message | None = None
    try:
        status = await message.answer(T.STATUS_LYRICS)
        lookup_started = time.perf_counter()
        result = await fetch_lyrics_result(title, artist, genius_token)
        timings.genius_s += time.perf_counter() - lookup_started
        if result.error:
            logger.warning(
                "Browser lyrics lookup for title=%r artist=%r finished without lyrics: %s",
                title,
                artist,
                result.error,
            )
        send_started = time.perf_counter()
        await _deliver_lyrics_result(message, status, result)
        timings.upload_s += time.perf_counter() - send_started
    except LyricsError as exc:
        logger.warning(
            "Browser lyrics lookup failed for title=%r artist=%r: %s: %s",
            title,
            artist,
            type(exc).__name__,
            exc,
        )
        await _finish_failure(message, status, T.ERR_LYRICS_FAILED)
    except TelegramAPIError:
        logger.exception("Telegram error while fetching browser lyrics")
        await _finish_failure(message, status, T.ERR_TELEGRAM)
    except Exception:
        logger.exception("Unexpected error while fetching browser lyrics")
        await _finish_failure(message, status, T.ERR_GENERIC)
    finally:
        timings.log()


async def _send_card_audio_by_file_id(
    message: Any,
    card: MediaCard,
    cached: CachedFileId,
    timings: RequestTimings,
) -> None:
    title = card.identified_title or card.title or "Audio"
    artist = card.identified_artist or card.artist
    caption = _card_audio_caption(card)
    keyboard = _effect_keyboard(card.audio_cache_key, title, artist)
    started = time.perf_counter()
    await _call_send_method(
        message,
        payload=cached.file_id,
        method=cached.method,
        caption=caption,
        reply_markup=keyboard,
        title=truncate(title, 64),
        performer=truncate(artist or T.UNKNOWN_ARTIST, 64),
    )
    timings.upload_s += time.perf_counter() - started
    timings.cache_hit = True


async def _upload_card_audio(
    message: Any,
    card: MediaCard,
    audio_path: Path,
    audio_key: str,
    timings: RequestTimings,
) -> None:
    title = card.identified_title or card.title or "Audio"
    artist = card.identified_artist or card.artist
    caption = _card_audio_caption(card)
    keyboard = _effect_keyboard(audio_key, title, artist)
    upload_started = time.perf_counter()
    sent, method = await _upload_media_with_fallback(
        message,
        audio_path,
        caption=caption,
        reply_markup=keyboard,
        title=truncate(title, 64),
        performer=truncate(artist or T.UNKNOWN_ARTIST, 64),
        filename_title=title,
    )
    timings.upload_s += time.perf_counter() - upload_started
    file_id = _extract_sent_file_id(sent, method)
    if file_id:
        await asyncio.to_thread(
            save_item_file_id, card.cache_key, "save", file_id, method
        )
        await asyncio.to_thread(
            save_cached_file_id, audio_key, "orig", file_id, method
        )


async def _handle_card_save(
    callback: CallbackQuery, message: Any, card: MediaCard
) -> None:
    """'Save' button: extract raw audio from the video via ffmpeg + file_id cache."""
    await callback.answer(T.STATUS_PREPARE_ITEM)
    timings = RequestTimings(cache_key=card.cache_key, url_hash=card.cache_key[:12])
    status: Message | None = None
    try:
        cached = await asyncio.to_thread(get_item_file_id, card.cache_key, "save")
        if cached is not None:
            try:
                await _send_card_audio_by_file_id(message, card, cached, timings)
            except TelegramBadRequest:
                logger.info(
                    "Cached Save file_id rejected cache_key=%s; rebuilding",
                    card.cache_key[:12],
                )
                await asyncio.to_thread(
                    invalidate_item_file_id, card.cache_key, "save"
                )
            else:
                return

        status = await message.answer(T.STATUS_EXTRACT)
        # Lock scoped to (card token, Save slot): never blocks browser items.
        async with browser_item_lock(card.token, 0):
            cached = await asyncio.to_thread(
                get_item_file_id, card.cache_key, "save"
            )
            if cached is not None:
                try:
                    await _send_card_audio_by_file_id(message, card, cached, timings)
                except TelegramBadRequest:
                    await asyncio.to_thread(
                        invalidate_item_file_id, card.cache_key, "save"
                    )
                else:
                    await _delete_status(status)
                    status = None
                    return
            with tempfile.TemporaryDirectory(prefix="claftar_card_") as temp_name:
                audio_path, audio_key = await _ensure_card_audio(
                    card, Path(temp_name), timings
                )
                await _safe_edit(status, T.STATUS_UPLOAD)
                await _upload_card_audio(
                    message, card, audio_path, audio_key, timings
                )
    except MediaError as exc:
        await _finish_failure(message, status, str(exc))
    except TelegramBadRequest:
        logger.exception("Telegram rejected the Save audio upload")
        await _finish_failure(message, status, T.ERR_VARIANT)
    except TelegramAPIError:
        logger.exception("Telegram error while saving card audio")
        await _finish_failure(message, status, T.ERR_TELEGRAM)
    except Exception:
        logger.exception("Unexpected error while saving card audio")
        await _finish_failure(message, status, T.ERR_GENERIC)
    else:
        if status is not None:
            await _delete_status(status)
    finally:
        timings.log()


async def _handle_card_song(
    callback: CallbackQuery, message: Any, card: MediaCard
) -> None:
    """'Download song' button: AudD recognition -> 10-item browser + Lyrics."""
    await callback.answer(T.STATUS_PREPARE_ITEM)
    timings = RequestTimings(cache_key=card.cache_key, url_hash=card.cache_key[:12])
    status: Message | None = None
    try:
        title = card.identified_title
        artist = card.identified_artist
        hooks_configured = bool(audd_api_key() or acrcloud_credentials())
        if not (title and artist):
            if hooks_configured:
                status = await message.answer(T.STATUS_RECOGNIZE)
                with tempfile.TemporaryDirectory(prefix="claftar_card_id_") as temp_name:
                    temp_dir = Path(temp_name)
                    video_path = await asyncio.to_thread(
                        resolve_cached_video, card.video_name
                    )
                    if video_path is None:
                        video = await run_media_job(
                            download_link_video, card.url, temp_dir, T.ERR_URL
                        )
                        timings.download_s += video.download_seconds
                        timings.extract_s += video.extract_seconds
                        timings.cache_hit = timings.cache_hit or video.cache_hit
                        card.video_name = video.path.name
                        media_card_store.put(card)
                        video_path = video.path
                    ffmpeg_started = time.perf_counter()
                    snippet = await run_media_job(
                        extract_recognition_snippet, video_path, temp_dir
                    )
                    timings.ffmpeg_s += time.perf_counter() - ffmpeg_started
                    recognized, _, _ = await _fingerprint_audio(
                        snippet, status, timings
                    )
                if recognized is not None:
                    title = recognized.title
                    artist = recognized.artist
                    card.identified_title = title
                    card.identified_artist = artist
                    media_card_store.put(card)
                    if hasattr(message, "edit_caption"):
                        try:
                            await message.edit_caption(
                                caption=_media_card_caption(card)
                            )
                        except TelegramAPIError:
                            logger.debug(
                                "Could not update media card caption", exc_info=True
                            )
            if not (title and artist):
                prompt = (
                    T.CARD_NO_MATCH_PROMPT
                    if hooks_configured
                    else T.CARD_UNCONFIGURED_PROMPT
                )
                if status is not None:
                    await _finish_status(status, prompt)
                else:
                    await message.answer(prompt)
                return

        display_title = title or card.title or T.UNKNOWN_TITLE
        query = f"{artist} {display_title}" if artist else display_title
        search_line = T.search_status(truncate(query, 70))
        if status is not None:
            await _safe_edit(status, search_line)
        else:
            status = await message.answer(search_line)
        hits, search_s = await run_media_job(search_tracks, query, 9)
        timings.extract_s += search_s

        raw_item: BrowserItem | None = None
        record = None
        if card.audio_cache_key:
            record = await asyncio.to_thread(get_cached_audio, card.audio_cache_key)
        if record is not None:
            raw_item = BrowserItem(
                number=1,
                title=card.title or display_title,
                artist=artist,
                channel=card.channel,
                duration=card.duration,
                source=_pretty_source(card.source, card.url),
                kind="cached",
                audio_key=record.key,
                raw=True,
            )
            timings.cache_hit = True
        elif await asyncio.to_thread(resolve_cached_video, card.video_name) is not None:
            raw_item = BrowserItem(
                number=1,
                title=card.title or display_title,
                artist=artist,
                channel=card.channel,
                duration=card.duration,
                source=_pretty_source(card.source, card.url),
                kind="video",
                target=card.video_name,
                raw=True,
            )
        else:
            raw_item = BrowserItem(
                number=1,
                title=card.title or display_title,
                artist=artist,
                channel=card.channel,
                duration=card.duration,
                source=_pretty_source(card.source, card.url),
                kind="url",
                target=card.url,
                raw=True,
            )
        identified_label = f"{artist} - {display_title}" if artist else display_title
        items = _build_browser_items(raw_item, hits, identified=identified_label)
        session = BrowserSession(
            token=browser_store.new_token(),
            cache_key=card.cache_key,
            items=items,
            identified=identified_label,
            query=query,
            title=display_title,
            artist=artist,
            show_extract=True,
        )
        browser_store.put(session)
        await _show_browser_list(message, status, session)
    except MediaError as exc:
        await _finish_failure(message, status, str(exc))
    except TelegramBadRequest:
        logger.exception("Telegram rejected the Download song request")
        await _finish_failure(message, status, T.ERR_VARIANT)
    except TelegramAPIError:
        logger.exception("Telegram error while downloading song list")
        await _finish_failure(message, status, T.ERR_TELEGRAM)
    except Exception:
        logger.exception("Unexpected error while downloading song list")
        await _finish_failure(message, status, T.ERR_GENERIC)
    finally:
        timings.log()


@router.callback_query(F.data.startswith("m:"))
async def handle_media_card_callback(callback: CallbackQuery) -> None:
    if callback.from_user and callback.from_user.is_bot:
        await callback.answer()
        return
    parts = (callback.data or "").split(":")
    message_obj = callback.message
    if (
        len(parts) != 3
        or message_obj is None
        or not hasattr(message_obj, "answer_audio")
    ):
        await callback.answer(T.ERR_CALLBACK_EXPIRED, show_alert=True)
        return
    _, token, action = parts
    card = media_card_store.get(token)
    if card is None:
        await callback.answer(T.ERR_LIST_EXPIRED, show_alert=True)
        return
    message: Any = message_obj
    if action == "save":
        await _handle_card_save(callback, message, card)
    elif action == "song":
        await _handle_card_song(callback, message, card)
    else:
        await callback.answer(T.ERR_CALLBACK_EXPIRED, show_alert=True)


@router.callback_query(F.data.startswith("v:"))
async def handle_variant_callback(callback: CallbackQuery) -> None:
    if callback.from_user and callback.from_user.is_bot:
        await callback.answer()
        return

    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        await callback.answer(T.ERR_CALLBACK_EXPIRED, show_alert=True)
        return

    _, token, code = parts
    variant = VARIANTS_BY_CODE.get(code)
    session = store.get(token) if variant is not None else None
    if (
        variant is None
        or session is None
        or not isinstance(callback.message, Message)
    ):
        await callback.answer(T.ERR_CALLBACK_EXPIRED, show_alert=True)
        return

    message = callback.message
    if variant.kind == "lyrics":
        await _handle_lyrics_callback(callback, message, session, variant.label)
        return

    await callback.answer(T.variant_short_status(variant.label))
    effect = code
    cache_prefix = session.cache_key[:12]
    status: Message | None = None
    timings = RequestTimings(cache_key=session.cache_key, cache_hit=True)

    # Fast path: (cache_key, effect) was uploaded before, so Telegram can send
    # it by file_id with no FFmpeg work, no temp files, and no upload bytes.
    cached = await asyncio.to_thread(get_cached_file_id, session.cache_key, effect)
    if cached is not None:
        started = time.perf_counter()
        try:
            await _send_variant_by_file_id(message, session, code, cached)
        except TelegramBadRequest:
            logger.info(
                "Cached file_id rejected effect=%s cache_key=%s; rebuilding",
                effect,
                cache_prefix,
            )
            await asyncio.to_thread(invalidate_cached_file_id, session.cache_key, effect)
        else:
            timings.upload_s = time.perf_counter() - started
            timings.log()
            return

    try:
        status = await message.answer(T.variant_status(variant.label))
        async with session.lock:
            # Another click may have populated the file_id while this one waited.
            cached = await asyncio.to_thread(
                get_cached_file_id, session.cache_key, effect
            )
            if cached is not None:
                started = time.perf_counter()
                try:
                    await _send_variant_by_file_id(message, session, code, cached)
                except TelegramBadRequest:
                    await asyncio.to_thread(
                        invalidate_cached_file_id, session.cache_key, effect
                    )
                else:
                    timings.upload_s = time.perf_counter() - started
                    await _delete_status(status)
                    return

            # The workspace holds a temporary copy of the cached native
            # original and the generated effect. Leaving this block deletes
            # both immediately after the audio has been sent.
            with tempfile.TemporaryDirectory(prefix="claftar_effect_") as temp_name:
                temp_dir = Path(temp_name)
                source_audio = await _prepare_session_audio(session, temp_dir)
                if variant.kind == "original":
                    output_path = source_audio
                else:
                    output_path = temp_dir / f"effect_{variant.code}.m4a"
                    ffmpeg_started = time.perf_counter()
                    await run_media_job(
                        build_variant,
                        source_audio,
                        variant,
                        output_path,
                        session.title,
                        session.artist,
                    )
                    timings.ffmpeg_s += time.perf_counter() - ffmpeg_started
                if not output_path.exists() or output_path.stat().st_size == 0:
                    raise MediaError(T.ERR_VARIANT)
                if output_path.stat().st_size > MAX_OUTPUT_BYTES:
                    raise MediaError(T.ERR_TOO_BIG)

                await _safe_edit(status, T.STATUS_UPLOAD)
                upload_started = time.perf_counter()
                sent, method = await _send_variant_result(
                    message, session, code, output_path
                )
                timings.upload_s += time.perf_counter() - upload_started
                file_id = _extract_sent_file_id(sent, method)
                if file_id:
                    await asyncio.to_thread(
                        save_cached_file_id, session.cache_key, effect, file_id, method
                    )
    except MediaError as exc:
        await _finish_failure(message, status, str(exc))
    except TelegramBadRequest:
        logger.exception("Telegram rejected the variant upload")
        await _finish_failure(message, status, T.ERR_VARIANT)
    except TelegramAPIError:
        logger.exception("Telegram error while building a variant")
        await _finish_failure(message, status, T.ERR_TELEGRAM)
    except Exception:
        logger.exception("Unexpected error while building a variant")
        await _finish_failure(message, status, T.ERR_GENERIC)
    else:
        if status is not None:
            await _delete_status(status)
    finally:
        timings.log()


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

HEALTH_HOST = "0.0.0.0"
DEFAULT_HEALTH_PORT = 10000


def _health_port() -> int:
    """Port for the health-check web server (Render sets PORT, default 10000)."""
    raw = (os.environ.get("PORT") or str(DEFAULT_HEALTH_PORT)).strip()
    try:
        port = int(raw)
    except ValueError:
        logger.warning("Invalid PORT=%r; falling back to %d", raw, DEFAULT_HEALTH_PORT)
        return DEFAULT_HEALTH_PORT
    if not (1 <= port <= 65535):
        logger.warning("Out-of-range PORT=%r; falling back to %d", raw, DEFAULT_HEALTH_PORT)
        return DEFAULT_HEALTH_PORT
    return port


async def _health_check(request: web.Request) -> web.Response:
    """GET / and GET /health: always 200 OK so Render marks us healthy."""
    return web.Response(text="OK", status=200, content_type="text/plain")


async def _start_health_server() -> web.AppRunner:
    """Start the lightweight aiohttp health server on 0.0.0.0:$PORT."""
    app = web.Application()
    app.router.add_get("/", _health_check)
    app.router.add_get("/health", _health_check)
    app.router.add_get("/healthz", _health_check)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    port = _health_port()
    site = web.TCPSite(runner, HEALTH_HOST, port)
    try:
        await site.start()
    except OSError:
        await runner.cleanup()
        raise
    logger.info("Health check server listening on http://%s:%d/", HEALTH_HOST, port)
    return runner


async def main() -> None:
    token = load_token()

    ffmpeg, ffprobe = find_ffmpeg()
    missing = [
        name for name, value in (("ffmpeg", ffmpeg), ("ffprobe", ffprobe)) if not value
    ]
    if missing:
        print(
            "ERROR: Missing from PATH: "
            + ", ".join(missing)
            + ". Install FFmpeg and restart.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    try:
        bot = Bot(token=token)
    except TokenValidationError as exc:
        print(
            f"ERROR: BOT_TOKEN has an invalid format ({exc}). "
            f"Check {BASE_DIR / '.env'} and try again.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None

    dispatcher = Dispatcher()
    dispatcher.include_router(router)

    health_runner: web.AppRunner | None = None
    try:
        # Keep-alive web server for Hugging Face Spaces / UptimeRobot.
        try:
            health_runner = await _start_health_server()
        except OSError as exc:
            logger.error(
                "Could not start health server on port %s: %s", _health_port(), exc
            )
            raise SystemExit(1) from None

        try:
            await run_media_job(initialize_cache)
        except OSError as exc:
            print(
                f"ERROR: Could not prepare cache directory {CACHE_DIR}: {exc}",
                file=sys.stderr,
            )
            shutdown_media_executor(wait=False)
            await bot.session.close()
            raise SystemExit(1) from None

        try:
            me = await bot.me()
        except TelegramUnauthorizedError:
            logger.error(
                "Telegram rejected BOT_TOKEN. Check that %s contains the full token from @BotFather.",
                BASE_DIR / ".env",
            )
            raise SystemExit(1) from None
        except TelegramAPIError as exc:
            logger.error("Could not connect to Telegram: %s", exc)
            raise SystemExit(1) from None

        if (me.username or "").lower() != BOT_USERNAME.lower():
            logger.warning(
                "BOT_TOKEN belongs to @%s, expected @%s", me.username, BOT_USERNAME
            )
        logger.info("ClaftarMusic started as @%s", me.username)
        logger.info("Original audio cache: %s", CACHE_DIR)
        logger.info(
            "Storage mode: %s",
            "ephemeral (no media kept on disk)" if EPHEMERAL_STORAGE else "persistent cache",
        )
        logger.info(
            "API hooks: AUDD_API_TOKEN=%s, GENIUS_API_TOKEN=%s, ACRCloud=%s",
            "set" if audd_api_key() else "missing",
            "set" if genius_api_token() else "missing",
            "set" if acrcloud_credentials() else "missing",
        )

        await dispatcher.start_polling(bot)
    finally:
        if health_runner is not None:
            await health_runner.cleanup()
        await bot.session.close()
        shutdown_media_executor(wait=False)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("ClaftarMusic stopped.")
