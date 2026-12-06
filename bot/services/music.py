"""
Music search & full-track download.

* search_songs("shahzoda yor yor") -> list of results (YouTube, SoundCloud fallback)
* download_song(result)             -> full track file (m4a / mp3)
* find_full_song("Artist - Title")  -> best matching full track, used after
                                       Shazam recognition of a video's music.
"""
import logging
import os
import re
import subprocess
import uuid
from dataclasses import dataclass
from difflib import SequenceMatcher

import yt_dlp

from bot.config import DOWNLOADS_DIR
from bot.services.ytdlp_common import base_ydl_opts

logger = logging.getLogger(__name__)

MAX_AUDIO_BYTES = 48 * 1024 * 1024

_BAD_WORDS = (
    "live", "cover", "remix", "karaoke", "slowed", "speed up", "sped up", "8d",
    "reverb", "minus", "instrumental", "lyrics video", "1 hour", "10 hours",
    "nightcore", "bass boosted", "tiktok", "reaction", "mashup", "concert",
)
_GOOD_WORDS = ("official audio", "audio", "official music", "official video", "music video")
_TITLE_NOISE = re.compile(
    r"\s*[\(\[\|【].*?(official|video|audio|lyric|clip|klip|music|mv|hd|4k|премьера|клип).*?[\)\]】]?\s*$",
    re.IGNORECASE,
)


@dataclass
class SongResult:
    source: str  # "yt" or "sc"
    ref: str  # YouTube video id or SoundCloud URL
    title: str
    artist: str
    duration: int = 0

    @property
    def key(self) -> str:
        return f"{self.source}:{self.ref}"

    @property
    def url(self) -> str:
        if self.source == "yt":
            return f"https://www.youtube.com/watch?v={self.ref}"
        return self.ref

    @property
    def display(self) -> str:
        name = f"{self.artist} - {self.title}" if self.artist else self.title
        if self.duration:
            name += f" ({format_duration(self.duration)})"
        return name


@dataclass
class DownloadedSong:
    file_path: str
    title: str
    artist: str
    duration: int
    key: str


class MusicError(Exception):
    pass


def format_duration(seconds: int) -> str:
    seconds = int(seconds or 0)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _norm(text: str) -> str:
    text = (text or "").lower()
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _split_artist_title(raw_title: str, channel: str) -> tuple[str, str]:
    title = (raw_title or "").strip()
    artist = (channel or "").strip()
    artist = re.sub(r"\s*-\s*Topic$", "", artist)
    artist = re.sub(r"VEVO$", "", artist).strip()

    for sep in (" - ", " – ", " — ", " | "):
        if sep in title:
            left, right = title.split(sep, 1)
            if left.strip() and right.strip():
                artist, title = left.strip(), right.strip()
                break

    # Remove "(Official Video)", "[Audio]", "| Official ..." tails
    for _ in range(2):
        title = _TITLE_NOISE.sub("", title).strip() or title
    title = title.split(" | ")[0].strip()
    return artist[:60], title[:90]


def _yt_search(query: str, limit: int) -> list[SongResult]:
    opts = base_ydl_opts("ytsearch")
    opts.update({"extract_flat": "in_playlist", "skip_download": True})
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{limit * 2}:{query}", download=False)

    results: list[SongResult] = []
    for e in (info or {}).get("entries") or []:
        if not e or not e.get("id"):
            continue
        duration = int(e.get("duration") or 0)
        if e.get("live_status") in ("is_live", "is_upcoming") or not (30 <= duration <= 1500):
            continue
        artist, title = _split_artist_title(e.get("title") or "", e.get("channel") or e.get("uploader") or "")
        results.append(SongResult("yt", e["id"], title, artist, duration))
        if len(results) >= limit:
            break
    return results


def _sc_search(query: str, limit: int) -> list[SongResult]:
    opts = base_ydl_opts("scsearch")
    opts.update({"extract_flat": "in_playlist", "skip_download": True})
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"scsearch{limit * 2}:{query}", download=False)

    results: list[SongResult] = []
    for e in (info or {}).get("entries") or []:
        url = e and (e.get("webpage_url") or e.get("url"))
        if not url:
            continue
        duration = int(e.get("duration") or 0)
        if duration and not (30 <= duration <= 1500):
            continue
        artist, title = _split_artist_title(e.get("title") or "", e.get("uploader") or "")
        results.append(SongResult("sc", url, title, artist, duration))
        if len(results) >= limit:
            break
    return results


def search_songs(query: str, limit: int = 8) -> list[SongResult]:
    """Search songs by name. YouTube first, SoundCloud as a fallback."""
    query = query.strip()[:120]
    if not query:
        return []
    try:
        res = _yt_search(query, limit)
        if res:
            return res
    except Exception as e:
        logger.warning("YouTube search failed for %r: %s", query, e)
    try:
        return _sc_search(query, limit)
    except Exception as e:
        logger.warning("SoundCloud search failed for %r: %s", query, e)
    return []


def _to_telegram_audio(path: str) -> str:
    """Telegram 'audio' accepts MP3/M4A. Convert anything else to MP3."""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".mp3", ".m4a"):
        return path
    from bot.services.audio import get_ffmpeg_bin

    out = os.path.splitext(path)[0] + ".mp3"
    cmd = [get_ffmpeg_bin(), "-y", "-i", path, "-vn", "-c:a", "libmp3lame", "-q:a", "4", out]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=240)
    if proc.returncode != 0 or not os.path.exists(out):
        raise MusicError("Audio conversion failed")
    try:
        os.remove(path)
    except OSError:
        pass
    return out


def download_song(result: SongResult) -> DownloadedSong:
    """Download the full audio of a search result."""
    file_id = uuid.uuid4().hex
    opts = base_ydl_opts(result.url)
    opts.update(
        {
            "outtmpl": os.path.join(DOWNLOADS_DIR, f"{file_id}.%(ext)s"),
            "max_filesize": MAX_AUDIO_BYTES,
        }
    )
    if result.source == "sc":
        # Never accept 30-second SoundCloud Go+ previews
        opts["format"] = "bestaudio[format_id!*=preview]/best[format_id!*=preview]"
    else:
        opts["format"] = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best[height<=360]/best"

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(result.url, download=True)
            path = None
            for d in info.get("requested_downloads") or []:
                if d.get("filepath") and os.path.exists(d["filepath"]):
                    path = d["filepath"]
            if not path:
                for name in os.listdir(DOWNLOADS_DIR):
                    if name.startswith(file_id):
                        path = os.path.join(DOWNLOADS_DIR, name)
                        break
    except Exception as e:
        _cleanup_prefix(file_id)
        raise MusicError(str(e)) from e

    if not path:
        raise MusicError("Audio file was not created")

    path = _to_telegram_audio(path)
    duration = int(info.get("duration") or result.duration or 0)
    return DownloadedSong(
        file_path=path,
        title=result.title or info.get("track") or info.get("title") or "Audio",
        artist=result.artist or info.get("artist") or info.get("uploader") or "",
        duration=duration,
        key=result.key,
    )


def _cleanup_prefix(prefix: str) -> None:
    try:
        for name in os.listdir(DOWNLOADS_DIR):
            if name.startswith(prefix):
                os.remove(os.path.join(DOWNLOADS_DIR, name))
    except OSError:
        pass


def _score(result: SongResult, query: str) -> float:
    q = _norm(query)
    cand = _norm(f"{result.artist} {result.title}")
    score = SequenceMatcher(None, q, cand).ratio()
    q_tokens = set(q.split())
    if q_tokens:
        score += len(q_tokens & set(cand.split())) / len(q_tokens)
    raw = f"{result.artist} {result.title}".lower()
    for w in _BAD_WORDS:
        if w in raw and w not in q:
            score -= 0.6
    for w in _GOOD_WORDS:
        if w in raw:
            score += 0.1
            break
    if 90 <= result.duration <= 600:
        score += 0.3
    return score


def find_full_song(query: str, max_tries: int = 3) -> DownloadedSong | None:
    """
    Find and download the full version of a song ("Artist - Title").
    Tries the best YouTube matches, then SoundCloud.
    """
    query = query.strip()
    if not query:
        return None

    sources = (("yt", _yt_search), ("sc", _sc_search))
    for name, searcher in sources:
        try:
            candidates = searcher(query, 6)
        except Exception as e:
            logger.warning("%s search failed for %r: %s", name, query, e)
            continue
        candidates.sort(key=lambda r: _score(r, query), reverse=True)
        for cand in candidates[:max_tries]:
            try:
                return download_song(cand)
            except Exception as e:
                logger.warning("Download %s failed: %s", cand.key, e)
                low = str(e).lower()
                if name == "yt" and ("confirm you" in low or "sign in" in low):
                    break  # YouTube blocks this server; go straight to SoundCloud
    return None
