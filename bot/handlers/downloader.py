import os
import uuid
import logging
import re
import asyncio

from aiogram import Router, F
from aiogram.filters import StateFilter
from aiogram.types import (
    Message,
    CallbackQuery,
    FSInputFile,
    InputMediaPhoto,
    InputMediaVideo,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)

from bot.database.requests import (
    is_user_blocked,
    log_download,
    log_recognition,
    touch_user,
    get_user_language,
)
from bot.services.subscription import get_unsubscribed_channels
from bot.keyboards.subscription_kb import subscription_keyboard
from bot.keyboards.download_kb import audio_download_keyboard, song_results_keyboard
from bot.services.downloader import (
    download_media,
    detect_platform,
    cleanup_media,
    cleanup_file,
    DownloadError,
    MediaItem,
)
from bot.services.audio import extract_fast_audio, probe_media
from bot.services.music import (
    SongResult,
    DownloadedSong,
    search_songs,
    download_song,
    find_full_song,
)
from bot.services.recognizer import recognize_song_from_file, parse_shazam_url
from bot.services.audio_cache import audio_cache, media_cache, song_cache, search_cache
from bot.services.i18n import t
from bot.config import MEDIA_DIR

logger = logging.getLogger(__name__)

router = Router()

URL_PATTERN = re.compile(r"https?://\S+")
_bot_username: str | None = None

# Render's free instance has 512 MB RAM: limit parallel heavy downloads
_DOWNLOAD_SLOTS = asyncio.Semaphore(int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "3")))
_background_tasks: set[asyncio.Task] = set()


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _get_bot_username(bot) -> str:
    global _bot_username
    if not _bot_username:
        try:
            me = await bot.get_me()
            _bot_username = me.username or "instasavebot"
        except Exception:
            _bot_username = "instasavebot"
    return _bot_username


def _format_caption(original_caption: str | None, bot_username: str, lang: str = "uz") -> str:
    from html import escape

    credit = t("credit", lang, bot_username=bot_username)
    if original_caption and original_caption.strip():
        text = original_caption.strip()
        max_len = 900 - len(credit)
        if len(text) > max_len:
            text = text[:max_len] + "..."
        return f"{escape(text)}\n\n{credit}"
    return credit


async def _check_access(message: Message, lang: str) -> bool:
    if await is_user_blocked(message.from_user.id):
        await message.answer(t("user_blocked", lang))
        return False
    await touch_user(message.from_user.id)
    unsubscribed = await get_unsubscribed_channels(message.bot, message.from_user.id)
    if unsubscribed:
        await message.answer(
            t("subscribe_text", lang),
            reply_markup=subscription_keyboard(unsubscribed, lang=lang),
        )
        return False
    return True


async def _send_song(
    message: Message,
    song: DownloadedSong,
    bot_username: str,
    lang: str,
    cache_keys: tuple[str, ...] = (),
) -> str | None:
    """Send a downloaded song, remember its Telegram file_id, delete the file."""
    caption = t("audio_caption_found", lang, artist=song.artist, title=song.title, bot_username=bot_username)
    try:
        sent = await message.reply_audio(
            audio=FSInputFile(song.file_path),
            caption=caption,
            title=song.title,
            performer=song.artist,
            duration=song.duration or None,
        )
    finally:
        cleanup_file(song.file_path)
    file_id = sent.audio.file_id if sent and sent.audio else None
    if file_id:
        for key in (song.key, *cache_keys):
            if key:
                song_cache.set(key, (file_id, song.title, song.artist))
    return file_id


async def _send_cached_song(message: Message, key: str, bot_username: str, lang: str) -> bool:
    cached = song_cache.get(key)
    if not cached:
        return False
    file_id, title, artist = cached
    try:
        await message.reply_audio(
            audio=file_id,
            caption=t("audio_caption_found", lang, artist=artist, title=title, bot_username=bot_username),
            title=title,
            performer=artist,
        )
        return True
    except Exception:
        return False


def _query_key(query: str) -> str:
    return "q:" + re.sub(r"\W+", " ", query.lower()).strip()


async def _find_and_send_full_song(
    message: Message, artist: str, title: str, bot_username: str, lang: str
) -> bool:
    """Find the FULL version of a song and send it. True on success."""
    query = f"{artist} - {title}" if artist else title
    qkey = _query_key(query)
    if await _send_cached_song(message, qkey, bot_username, lang):
        return True
    async with _DOWNLOAD_SLOTS:
        song = await asyncio.to_thread(find_full_song, query)
    if not song:
        return False
    song.title, song.artist = title or song.title, artist or song.artist
    await _send_song(message, song, bot_username, lang, cache_keys=(qkey,))
    return True


# ==========================================
# Links
# ==========================================
@router.message(F.text.regexp(URL_PATTERN))
async def handle_video_link(message: Message):
    lang = await get_user_language(message.from_user.id) or "uz"
    if not await _check_access(message, lang):
        return

    url = URL_PATTERN.search(message.text).group(0)
    platform = detect_platform(url)
    bot_username = await _get_bot_username(message.bot)

    if platform == "Shazam":
        await _handle_shazam_link(message, url, bot_username, lang)
        return

    # Same link sent before: answer instantly from Telegram's servers
    cached = media_cache.get(url)
    if cached and await _send_from_cache(message, cached, bot_username, lang):
        await log_download(message.from_user.id, platform, success=True)
        return

    status_message = await message.answer(t("downloading", lang))

    items: list[MediaItem] = []
    try:
        async with _DOWNLOAD_SLOTS:
            items = await asyncio.to_thread(download_media, url)
    except DownloadError as e:
        logger.error("DownloadError for url %s: %s", url, e)
        await log_download(message.from_user.id, platform, success=False)
        await status_message.edit_text(t("download_error", lang, error=_escape(str(e))[:200]))
        return
    except Exception as e:
        logger.exception("Unexpected error downloading %s: %s", url, e)
        await log_download(message.from_user.id, platform, success=False)
        await status_message.edit_text(t("unexpected_error", lang, error=_escape(str(e))[:200]))
        return

    await log_download(message.from_user.id, platform, success=True)

    first_video = next((it for it in items if it.media_type == "video"), None)
    audio_token = uuid.uuid4().hex[:12] if first_video else None
    keyboard = audio_download_keyboard(audio_token, lang=lang) if audio_token else None
    if audio_token:
        # Audio is extracted in the background AFTER the video is sent
        audio_cache.store(
            token=audio_token,
            audio_path=None,
            title="Audio track",
            artist=f"@{bot_username}",
            bot_username=bot_username,
            video_caption=first_video.caption or "",
            music_title=first_video.music_title,
            music_artist=first_video.music_artist,
            ready=False,
        )

    sent_cache: list[tuple[str, str, str]] = []
    keep_for_audio = False
    try:
        try:
            await status_message.edit_text(t("sending", lang))
        except Exception:
            pass

        if len(items) == 1:
            item = items[0]
            caption = _format_caption(item.caption, bot_username, lang=lang)
            if item.media_type == "video":
                probe = await asyncio.to_thread(probe_media, item.file_path)
                sent = await message.answer_video(
                    FSInputFile(item.file_path),
                    caption=caption,
                    reply_markup=keyboard,
                    supports_streaming=True,
                    width=probe.width or None,
                    height=probe.height or None,
                    duration=probe.duration or None,
                )
                if sent.video:
                    sent_cache.append(("video", sent.video.file_id, item.caption))
            elif item.media_type == "audio":
                sent = await message.answer_audio(
                    FSInputFile(item.file_path),
                    caption=caption,
                    title=item.music_title or None,
                    performer=item.music_artist or None,
                )
                if sent.audio:
                    sent_cache.append(("audio", sent.audio.file_id, item.caption))
            else:
                sent = await message.answer_photo(FSInputFile(item.file_path), caption=caption)
                if sent.photo:
                    sent_cache.append(("photo", sent.photo[-1].file_id, item.caption))
        else:
            for i in range(0, len(items), 10):
                chunk = items[i : i + 10]
                media_group = []
                for idx, it in enumerate(chunk):
                    file_input = FSInputFile(it.file_path)
                    caption = _format_caption(it.caption, bot_username, lang=lang) if (i == 0 and idx == 0) else None
                    if it.media_type == "video":
                        media_group.append(
                            InputMediaVideo(media=file_input, caption=caption, supports_streaming=True)
                        )
                    else:
                        media_group.append(InputMediaPhoto(media=file_input, caption=caption))
                sent_msgs = await message.answer_media_group(media=media_group)
                for idx, m in enumerate(sent_msgs):
                    cap = chunk[idx].caption if idx < len(chunk) else ""
                    if m.video:
                        sent_cache.append(("video", m.video.file_id, cap))
                    elif m.photo:
                        sent_cache.append(("photo", m.photo[-1].file_id, cap))

            if keyboard:
                await message.answer(t("credit", lang, bot_username=bot_username), reply_markup=keyboard)

        if sent_cache and len(sent_cache) == len(items):
            media_cache.set(url, {"items": sent_cache, "audio_token": audio_token})

        try:
            await status_message.delete()
        except Exception:
            pass

        if first_video and audio_token:
            keep_for_audio = True
            _spawn(_prepare_audio(audio_token, first_video.file_path, items, bot_username))

    except Exception as e:
        logger.exception("Failed to send media: %s", e)
        try:
            await status_message.edit_text(t("send_error", lang))
        except Exception:
            pass
    finally:
        if not keep_for_audio:
            cleanup_media(items)
            if audio_token and (item := audio_cache.get(audio_token)):
                item.ready.set()


async def _prepare_audio(token: str, video_path: str, items: list[MediaItem], bot_username: str) -> None:
    """Background: copy the audio track out of the sent video, then delete the video."""
    item = audio_cache.get(token)
    try:
        audio_path = await asyncio.to_thread(extract_fast_audio, video_path, "Audio track", f"@{bot_username}")
        if item:
            item.audio_path = audio_path
    except Exception as e:
        logger.warning("Could not extract audio track: %s", e)
    finally:
        cleanup_media(items)
        if item:
            item.ready.set()


async def _send_from_cache(message: Message, cached: dict, bot_username: str, lang: str) -> bool:
    items = cached.get("items") or []
    token = cached.get("audio_token")
    keyboard = audio_download_keyboard(token, lang=lang) if token and audio_cache.get(token) else None
    try:
        if len(items) == 1:
            kind, file_id, cap = items[0]
            caption = _format_caption(cap, bot_username, lang=lang)
            if kind == "video":
                await message.answer_video(file_id, caption=caption, reply_markup=keyboard, supports_streaming=True)
            elif kind == "audio":
                await message.answer_audio(file_id, caption=caption)
            else:
                await message.answer_photo(file_id, caption=caption)
        else:
            for i in range(0, len(items), 10):
                group = []
                for idx, (kind, file_id, cap) in enumerate(items[i : i + 10]):
                    caption = _format_caption(cap, bot_username, lang=lang) if (i == 0 and idx == 0) else None
                    if kind == "video":
                        group.append(InputMediaVideo(media=file_id, caption=caption))
                    else:
                        group.append(InputMediaPhoto(media=file_id, caption=caption))
                await message.answer_media_group(media=group)
            if keyboard:
                await message.answer(t("credit", lang, bot_username=bot_username), reply_markup=keyboard)
        return True
    except Exception as e:
        logger.info("Cached resend failed, downloading again: %s", e)
        return False


async def _handle_shazam_link(message: Message, url: str, bot_username: str, lang: str) -> None:
    status_message = await message.answer(t("shazam_searching", lang))
    try:
        song_info = await parse_shazam_url(url)
        if not song_info or not song_info.title:
            await status_message.edit_text(t("audio_send_error", lang))
            return
        await status_message.edit_text(t("audio_found", lang, artist=song_info.artist, title=song_info.title))
        ok = await _find_and_send_full_song(message, song_info.artist, song_info.title, bot_username, lang)
        if ok:
            await log_download(message.from_user.id, "Shazam", success=True)
            try:
                await status_message.delete()
            except Exception:
                pass
        else:
            await status_message.edit_text(t("song_download_error", lang))
    except Exception as e:
        logger.exception("Error processing Shazam URL %s: %s", url, e)
        await status_message.edit_text(t("audio_send_error", lang))


def _escape(text: str) -> str:
    from html import escape

    return escape(text)


# ==========================================
# Identify music from uploaded video, audio, voice or video_note
# ==========================================
@router.message(F.video | F.audio | F.voice | F.video_note)
async def handle_user_media(message: Message):
    lang = await get_user_language(message.from_user.id) or "uz"
    if not await _check_access(message, lang):
        return

    status_message = await message.answer(t("media_searching", lang))
    bot_username = await _get_bot_username(message.bot)

    media_obj = message.video or message.audio or message.voice or message.video_note
    ext = "mp4" if (message.video or message.video_note) else ("ogg" if message.voice else "mp3")
    temp_media_path = os.path.join(MEDIA_DIR, f"{uuid.uuid4()}.{ext}")

    try:
        await message.bot.download(media_obj, destination=temp_media_path)
        song_info = await recognize_song_from_file(temp_media_path)

        if song_info and song_info.title:
            await log_recognition(message.from_user.id, success=True)
            try:
                await status_message.edit_text(
                    t("audio_found", lang, artist=song_info.artist, title=song_info.title)
                )
            except Exception:
                pass

            ok = await _find_and_send_full_song(message, song_info.artist, song_info.title, bot_username, lang)
            if not ok:
                extracted = await asyncio.to_thread(
                    extract_fast_audio, temp_media_path, song_info.title, song_info.artist
                )
                if extracted and os.path.exists(extracted):
                    try:
                        await message.reply_audio(
                            audio=FSInputFile(extracted),
                            caption=t(
                                "audio_caption_found",
                                lang,
                                artist=song_info.artist,
                                title=song_info.title,
                                bot_username=bot_username,
                            ),
                            title=song_info.title,
                            performer=song_info.artist,
                        )
                    finally:
                        cleanup_file(extracted)
            try:
                await status_message.delete()
            except Exception:
                pass
        else:
            await log_recognition(message.from_user.id, success=False)
            if message.video or message.video_note:
                extracted = await asyncio.to_thread(
                    extract_fast_audio, temp_media_path, "Extracted Audio", f"@{bot_username}"
                )
                token = uuid.uuid4().hex[:12]
                audio_cache.store(
                    token=token,
                    audio_path=extracted,
                    title="Audio track",
                    artist=f"@{bot_username}",
                    bot_username=bot_username,
                )
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text=t("extract_track_btn", lang), callback_data=f"get_audio:{token}")]
                    ]
                )
                await status_message.edit_text(t("media_not_found", lang), reply_markup=kb)
            else:
                await status_message.edit_text(t("media_not_found", lang))

    except Exception as e:
        logger.exception("Error identifying music from user media: %s", e)
        try:
            await status_message.edit_text(t("audio_send_error", lang))
        except Exception:
            pass
    finally:
        cleanup_file(temp_media_path)


# ==========================================
# "Download song" button under a video
# ==========================================
@router.callback_query(F.data.startswith("get_audio:"))
async def handle_get_audio(callback: CallbackQuery):
    lang = await get_user_language(callback.from_user.id) or "uz"
    token = callback.data.split(":", 1)[1]
    item = audio_cache.get(token)

    if not item:
        await callback.answer(t("audio_expired", lang), show_alert=True)
        return

    bot_username = item.bot_username or "bot"

    # The full song was already found for this video: resend instantly
    if item.file_id:
        await callback.answer(t("audio_sending", lang))
        try:
            await callback.message.reply_audio(
                audio=item.file_id,
                caption=t("credit", lang, bot_username=bot_username),
                title=item.title,
                performer=item.artist,
            )
            return
        except Exception:
            pass

    await callback.answer(t("audio_searching_short", lang))
    status_msg = await callback.message.reply(t("audio_searching", lang))

    try:
        await asyncio.wait_for(item.ready.wait(), timeout=120)
    except asyncio.TimeoutError:
        pass

    if not item.audio_path or not os.path.exists(item.audio_path):
        await status_msg.edit_text(t("audio_file_missing", lang))
        return

    # Step 1: recognize the song (Shazam -> ACRCloud), else use the source's metadata
    song_title, song_artist = None, None
    try:
        rec_result = await recognize_song_from_file(item.audio_path)
        if rec_result:
            song_title, song_artist = rec_result.title, rec_result.artist
        await log_recognition(callback.from_user.id, success=bool(rec_result))
    except Exception as e:
        logger.debug("Music recognition error: %s", e)
    if not song_title and item.music_title:
        song_title, song_artist = item.music_title, item.music_artist

    try:
        # Step 2: send the FULL version of the song
        if song_title:
            try:
                await status_msg.edit_text(t("audio_found", lang, artist=song_artist or "", title=song_title))
            except Exception:
                pass
            ok = await _find_and_send_full_song(
                callback.message, song_artist or "", song_title, bot_username, lang
            )
            if ok:
                cached = song_cache.get(_query_key(f"{song_artist} - {song_title}" if song_artist else song_title))
                if cached:
                    item.file_id, item.title, item.artist = cached
                try:
                    await status_msg.delete()
                except Exception:
                    pass
                return

        # Step 3: not found -> send the audio track of the video itself
        clean_title = song_title or "Audio track"
        if not song_title and item.video_caption and item.video_caption.strip():
            clean_title = item.video_caption.strip().split("\n")[0][:50]
        performer = song_artist or f"@{bot_username}"
        sent = await callback.message.reply_audio(
            audio=FSInputFile(item.audio_path),
            caption=t("audio_not_full", lang, bot_username=bot_username)
            if song_title
            else t("credit", lang, bot_username=bot_username),
            title=clean_title,
            performer=performer,
        )
        if sent.audio:
            item.file_id = sent.audio.file_id
            item.title, item.artist = clean_title, performer
        try:
            await status_msg.delete()
        except Exception:
            pass

    except Exception as e:
        logger.exception("Failed to send audio for token %s: %s", token, e)
        try:
            await status_msg.edit_text(t("audio_send_error", lang))
        except Exception:
            pass


# ==========================================
# Song search by name (plain text in private chat)
# ==========================================
@router.message(StateFilter(None), F.chat.type == "private", F.text, ~F.text.startswith("/"))
async def handle_song_search(message: Message):
    query = message.text.strip()
    lang = await get_user_language(message.from_user.id) or "uz"
    if len(query) < 2:
        await message.answer(t("song_query_short", lang))
        return
    if not await _check_access(message, lang):
        return

    status = await message.answer(t("song_searching", lang, query=_escape(query[:60])))
    try:
        results: list[SongResult] = await asyncio.to_thread(search_songs, query, 8)
    except Exception as e:
        logger.warning("Song search failed: %s", e)
        results = []

    if not results:
        await status.edit_text(t("song_not_found", lang, query=_escape(query[:60])))
        return

    token = uuid.uuid4().hex[:10]
    search_cache.set(token, results)
    lines = [t("song_results_header", lang, query=_escape(query[:60])), ""]
    for i, r in enumerate(results, 1):
        lines.append(f"<b>{i}.</b> {_escape(r.display)}")
    await status.edit_text("\n".join(lines), reply_markup=song_results_keyboard(token, len(results)))


@router.callback_query(F.data == "song_close")
async def handle_song_close(callback: CallbackQuery):
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("song:"))
async def handle_song_pick(callback: CallbackQuery):
    lang = await get_user_language(callback.from_user.id) or "uz"
    try:
        _, token, idx = callback.data.split(":")
        results: list[SongResult] | None = search_cache.get(token)
        result = results[int(idx)] if results else None
    except (ValueError, IndexError, TypeError):
        result = None
    if not result:
        await callback.answer(t("search_expired", lang), show_alert=True)
        return

    bot_username = await _get_bot_username(callback.bot)
    if await _send_cached_song(callback.message, result.key, bot_username, lang):
        await callback.answer()
        return

    await callback.answer(t("song_downloading_short", lang))
    status = await callback.message.answer(
        t("song_downloading", lang, name=_escape(result.display))
    )
    song: DownloadedSong | None = None
    try:
        async with _DOWNLOAD_SLOTS:
            try:
                song = await asyncio.to_thread(download_song, result)
            except Exception as e:
                logger.warning("Song download %s failed: %s", result.key, e)
                # YouTube blocked? find the same song on another source
                song = await asyncio.to_thread(
                    find_full_song, f"{result.artist} - {result.title}" if result.artist else result.title
                )
        if not song:
            await status.edit_text(t("song_download_error", lang))
            await log_download(callback.from_user.id, "Music search", success=False)
            return
        song.title, song.artist = result.title or song.title, result.artist or song.artist
        song.duration = song.duration or result.duration
        await _send_song(callback.message, song, bot_username, lang, cache_keys=(result.key,))
        await log_download(callback.from_user.id, "Music search", success=True)
        try:
            await status.delete()
        except Exception:
            pass
    except Exception as e:
        logger.exception("Failed to send song %s: %s", result.key, e)
        if song:
            cleanup_file(song.file_path)
        try:
            await status.edit_text(t("song_download_error", lang))
        except Exception:
            pass
