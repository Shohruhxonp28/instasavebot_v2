from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton


from bot.services.i18n import t


def audio_download_keyboard(audio_token: str, lang: str = "uz") -> InlineKeyboardMarkup:
    """
    Inline keyboard with a button to download the song/audio track.
    """
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("download_audio_btn", lang),
                    callback_data=f"get_audio:{audio_token}",
                )
            ]
        ]
    )


def song_results_keyboard(token: str, count: int, lang: str = "uz") -> InlineKeyboardMarkup:
    """Number buttons (1..count) for song search results, 4 per row, plus close."""
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for i in range(count):
        row.append(InlineKeyboardButton(text=str(i + 1), callback_data=f"song:{token}:{i}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="❌", callback_data="song_close")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
