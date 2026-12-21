"""User-facing text for ClaftarMusic."""

from __future__ import annotations

WELCOME_TEXT = """⚡ ClaftarMusic | @claftarmusic_bot
🎵 YouTube • Instagram • TikTok • Snapchat • Likee • Pinterest • Threads

🎧 𝗠𝘂𝘀𝗶𝗰 𝗜𝗗 & 𝗗𝗼𝘄𝗻𝗹𝗼𝗮𝗱:
🔎 Title & artist
📝 Lyrics
🎙️ Voice & audio
🎥 Video & video note

🎛️ 𝗔𝘂𝗱𝗶𝗼 𝗘𝗳𝗳𝗲𝗰𝘁𝘀:
💿 Original
🐢 Slowed
🌊 Reverb
⚡ Nightcore
🎚️ Remix
📜 Lyrics

👥 Works in groups too!
🚀 Send a link, audio, or video — ClaftarMusic handles the rest!"""

STATUS_LOOKUP = "⏳ Checking link..."
STATUS_DOWNLOAD = "⬇️ Downloading audio..."
STATUS_MEDIA_DOWNLOAD = "⬇️ Downloading media..."
STATUS_EXTRACT = "🎧 Extracting audio..."
STATUS_RECOGNIZE = "🔎 Recognizing song..."
STATUS_UPLOAD = "📤 Sending audio..."
STATUS_SEARCH = "🔎 Searching: {query}"
STATUS_VARIANT = "🎛️ Preparing {label}..."
STATUS_PREPARE_ITEM = "🎛️ Preparing selected track..."
MEDIA_CARD_CAPTION = "Downloaded via @claftarmusic_bot"
CARD_NO_MATCH_PROMPT = (
    "🔎 I couldn't recognize this song. "
    "Please send the song name (for example: Artist - Title)."
)
CARD_UNCONFIGURED_PROMPT = (
    "⚠️ Audio recognition is not configured, so I couldn't identify this song. "
    "Please send the song name (for example: Artist - Title)."
)
STATUS_LYRICS = "📜 Searching for lyrics..."

ERR_ITEM_UNAVAILABLE = "⌛ This option is not available. Send the link or audio again."
ERR_LIST_EXPIRED = "⌛ This list has expired. Send the link, audio, or search again."

ERR_URL = (
    "❌ Could not download audio from the link. The link may be invalid, private, or "
    "unsupported."
)
ERR_YTDLP_BOTCHECK = (
    "🤖 The source asked for a human verification (bot check). "
    "Please try again later or send a different link."
)
ERR_YTDLP_RATE_LIMIT = (
    "⏳ The source is rate-limiting requests right now (HTTP 429). "
    "Please wait a few minutes and try again."
)
ERR_YTDLP_GEO = (
    "🌍 This media is geo-blocked or not available in the server's region."
)
ERR_YTDLP_AGE = (
    "🔞 This media is age-restricted and requires sign-in cookies, which are not configured."
)
ERR_NOT_FOUND = "🔎 No results found. Try another song name or link."
ERR_QUERY_EMPTY = "🔎 Enter an artist or song name to search. Example: «Artist - Title»."
ERR_UNKNOWN_COMMAND = "❓ Unknown command. Use /start or /help."
ERR_INPUT_TOO_BIG = "❌ The media is larger than 20 MB. Please send a smaller file."
ERR_MEDIA_DOWNLOAD = "❌ Could not download the media file. The file may be too large or unavailable."
ERR_AUDIO_EXTRACT = "❌ Could not extract audio. The file may have no sound or an unsupported format."
ERR_TOO_LONG = (
    "❌ This media is too long. Please send audio or video up to 15 minutes long."
)
ERR_TOO_BIG = "❌ The result exceeds 50 MB. Try a shorter track."
ERR_VARIANT = "❌ Could not prepare the variant. Try another option."
ERR_GENERIC = "❌ An unexpected error occurred. Please try again later."
ERR_TELEGRAM = "⚠️ A Telegram communication error occurred. Please try again."
ERR_CALLBACK_EXPIRED = "⌛ This result has expired. Send the link or audio again."
ERR_FFMPEG = "❌ FFmpeg or ffprobe not found. Check your PATH settings."

ERR_LYRICS_TOKEN = (
    "📜 GENIUS_API_TOKEN is not configured. Add it to the .env file to enable "
    "Genius lyrics lookup."
)
NOTE_AUDD_UNCONFIGURED = (
    "⚠️ AUDD_API_TOKEN is not configured, so audio recognition was skipped. "
    "Tap “Extract audio from video” (or item 1) to get the exact clip audio."
)
NOTE_AUDD_NO_MATCH = (
    "🔎 AudD found no match for this audio. "
    "Tap “Extract audio from video” (or item 1) to get the exact clip audio."
)
NOTE_AUDD_FAILED = (
    "⚠️ AudD recognition failed. "
    "Tap “Extract audio from video” (or item 1) to get the exact clip audio."
)

ERR_LYRICS_KEY = (
    "📜 Artist could not be identified and GENIUS_API_TOKEN is not configured. Add the "
    "key to the .env file or search in the «Artist - Title» format."
)
ERR_LYRICS_NO_TRACK = "📜 The song title and artist must be identified first to find lyrics."
ERR_LYRICS_NOT_FOUND = "📜 No lyrics found for this track."
ERR_LYRICS_FAILED = "⚠️ Could not connect to the lyrics service. Please try again later."

UNKNOWN_TITLE = "Unknown track"
UNKNOWN_ARTIST = "Unknown artist"
UNKNOWN_ARTIST_SHORT = "Unknown artist"
SOURCE_LABEL_UPLOAD = "Uploaded media"
RAW_CLIP_LABEL = "Raw clip audio"
FULL_TRACK_LABEL = "Full track"

NOTE_METADATA_ONLY = (
    "ℹ️ Track identified from available metadata. "
    "Audio recognition is not configured."
)
NOTE_FP_FAILED = (
    "⚠️ Audio recognition is unavailable. The result is based on available metadata."
)
NOTE_FP_NO_MATCH = (
    "🔎 Audio recognition did not match a song. The result is based on available metadata."
)


def list_header(identified: str | None = None) -> str:
    if identified:
        return f"🎧 ClaftarMusic | Identified: {identified}\nTap a number (1–10) to load only that track:"
    return "🎧 ClaftarMusic | Tap a number (1–10) to load only that track:"


def item_caption(title: str, artist: str | None, source: str, raw: bool = False) -> str:
    artist_line = artist or UNKNOWN_ARTIST
    tag = RAW_CLIP_LABEL if raw else FULL_TRACK_LABEL
    return f"🎵 {title}\n🧑‍🎤 {artist_line}\n📝 {tag} • {source}"

ORIGIN_AUDD = "AudD"
ORIGIN_ACRCLOUD = "ACRCloud"
ORIGIN_LINK = "Link"
ORIGIN_SEARCH = "Search"
ORIGIN_AUDIO_TAGS = "Audio tags"
ORIGIN_CAPTION = "Media caption"
ORIGIN_FILE = "File name"
ORIGIN_MEDIA = "Media file"

NOTE_NO_AUDD_FALLBACK = (
    "ℹ️ AUDD_API_KEY is not set. The result was identified from the available description."
)
NOTE_NO_AUDD_UNKNOWN = (
    "ℹ️ AUDD_API_KEY is not set and the song could not be identified. "
    "Variants will be generated from the audio you sent."
)
NOTE_AUDD_FAILED_FALLBACK = (
    "⚠️ Could not connect to the recognition service. The result was identified from the available description."
)
NOTE_AUDD_FAILED_UNKNOWN = (
    "⚠️ Could not connect to the recognition service. Variants will be generated from the audio you sent."
)
NOTE_AUDD_NO_MATCH_FALLBACK = (
    "🔎 AudD could not recognize the song. The result was identified from the available description."
)
NOTE_AUDD_NO_MATCH_UNKNOWN = (
    "🔎 AudD could not recognize the song. Variants will be generated from the audio you sent."
)


def search_status(query: str) -> str:
    return STATUS_SEARCH.format(query=query)


def variant_status(label: str) -> str:
    return STATUS_VARIANT.format(label=label)


def variant_short_status(label: str) -> str:
    return f"⏳ Preparing {label.split(' ', 1)[-1]}..."


def result_caption(title: str, artist: str, origin: str) -> str:
    return f"🔎 Title: {title}\n🧑‍🎤 Artist: {artist}\n📝 Source: {origin}"


def variant_caption(label: str, title: str, artist: str) -> str:
    return f"🎛️ {label}\n" + result_caption(title, artist, "ClaftarMusic")
