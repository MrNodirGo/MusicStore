"""Inline keyboards for ClaftarMusic."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from music import VARIANTS

CALLBACK_PREFIX = "v"
BROWSER_PREFIX = "b"
ADD_TO_GROUP_URL = "https://t.me/claftarmusic_bot?startgroup=true"


def build_variants_keyboard(token: str) -> InlineKeyboardMarkup:
    """Build the 10-button result keyboard (9 audio options + Lyrics)."""
    buttons = [
        InlineKeyboardButton(
            text=variant.label,
            callback_data=f"{CALLBACK_PREFIX}:{token}:{variant.code}",
        )
        for variant in VARIANTS
    ]
    rows = [buttons[index : index + 2] for index in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_start_keyboard() -> InlineKeyboardMarkup:
    """Keyboard under /start with an inline URL button to add the bot to a group."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ Add to Group", url=ADD_TO_GROUP_URL)]
        ]
    )


def build_media_card_keyboard(token: str) -> InlineKeyboardMarkup:
    """3-button card under a downloaded link video."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Save", callback_data=f"m:{token}:save"
                ),
                InlineKeyboardButton(
                    text="Download song", callback_data=f"m:{token}:song"
                ),
            ],
            [InlineKeyboardButton(text="Add to Group", url=ADD_TO_GROUP_URL)],
        ]
    )


def build_browser_keyboard(
    token: str,
    *,
    active: int | None = None,
    total: int = 10,
    include_extract: bool = False,
    include_lyrics: bool = True,
) -> InlineKeyboardMarkup:
    """Two-row 1-10 keyboard: row 1 = 1..5, row 2 = 6..10, active highlighted."""
    buttons = [
        InlineKeyboardButton(
            text=f"✅ {number}" if active == number else str(number),
            callback_data=f"{BROWSER_PREFIX}:{token}:{number}",
        )
        for number in range(1, total + 1)
    ]
    rows = [buttons[0:5], buttons[5:10]]
    if include_extract:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🎬 Extract audio from video",
                    callback_data=f"x:{token}",
                )
            ]
        )
    if include_lyrics:
        rows.append(
            [InlineKeyboardButton(text="📜 Lyrics", callback_data=f"l:{token}")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)
