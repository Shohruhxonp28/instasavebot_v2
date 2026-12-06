"""
In-memory caches.

* audio_cache  - audio extracted from a downloaded video (for the
                 "Download song" button). Extraction runs in the background
                 AFTER the video is sent, so users get the video faster.
* media_cache  - Telegram file_ids of already sent links: the same link is
                 answered instantly, without downloading again.
* song_cache   - Telegram file_ids of songs already sent (search / Shazam).
* search_cache - results of a song search, for the result buttons.
"""
import asyncio
import os
import time
import logging
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


@dataclass
class CachedAudio:
    audio_path: str | None
    title: str
    artist: str
    bot_username: str
    video_caption: str = ""
    file_id: str | None = None
    created_at: float = 0.0
    # Song name reported by the source (TikTok/YouTube metadata), if any
    music_title: str = ""
    music_artist: str = ""
    ready: asyncio.Event = field(default_factory=asyncio.Event)


class AudioCache:
    def __init__(self, ttl_seconds: int = 3600):
        self._cache: dict[str, CachedAudio] = {}
        self.ttl = ttl_seconds

    def store(
        self,
        token: str,
        audio_path: str | None,
        title: str,
        artist: str,
        bot_username: str,
        video_caption: str = "",
        music_title: str = "",
        music_artist: str = "",
        ready: bool = True,
    ) -> CachedAudio:
        self.cleanup_expired()
        item = CachedAudio(
            audio_path=audio_path,
            title=title,
            artist=artist,
            bot_username=bot_username,
            video_caption=video_caption,
            created_at=time.time(),
            music_title=music_title,
            music_artist=music_artist,
        )
        if ready:
            item.ready.set()
        self._cache[token] = item
        return item

    def get(self, token: str) -> CachedAudio | None:
        return self._cache.get(token)

    def cleanup_expired(self) -> None:
        now = time.time()
        expired_keys = [k for k, v in self._cache.items() if now - v.created_at > self.ttl]
        for k in expired_keys:
            item = self._cache.pop(k, None)
            if item and item.audio_path and os.path.exists(item.audio_path):
                try:
                    os.remove(item.audio_path)
                except OSError:
                    pass


class TTLCache:
    """Small dict with expiry and a size limit."""

    def __init__(self, ttl_seconds: int, max_items: int = 2000):
        self.ttl = ttl_seconds
        self.max_items = max_items
        self._data: dict[str, tuple[float, object]] = {}

    def get(self, key: str):
        entry = self._data.get(key)
        if not entry:
            return None
        ts, value = entry
        if time.time() - ts > self.ttl:
            self._data.pop(key, None)
            return None
        return value

    def set(self, key: str, value) -> None:
        if len(self._data) >= self.max_items:
            oldest = sorted(self._data.items(), key=lambda kv: kv[1][0])[: self.max_items // 10 or 1]
            for k, _ in oldest:
                self._data.pop(k, None)
        self._data[key] = (time.time(), value)


audio_cache = AudioCache()
media_cache = TTLCache(ttl_seconds=24 * 3600)
song_cache = TTLCache(ttl_seconds=7 * 24 * 3600, max_items=5000)
search_cache = TTLCache(ttl_seconds=3600, max_items=3000)
