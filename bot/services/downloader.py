"""
Media downloading service supporting Instagram (Reels, Posts, Carousel),
Pinterest (Images, Videos), TikTok, YouTube, Facebook, Twitter (X) and more.

Every platform has an ordered list of strategies. A result whose video has
no sound is not accepted right away: the next strategy is tried and the silent
result is only used if nothing better is found.
"""
import json
import logging
import os
import re
import subprocess
import uuid
from dataclasses import dataclass
from typing import Callable, Literal

import requests
import yt_dlp
from yt_dlp.extractor.instagram import InstagramIE

try:
    import static_ffmpeg
    static_ffmpeg.add_paths()
except Exception:
    pass

from bot.config import DOWNLOADS_DIR, MAX_VIDEO_SIZE_MB
from bot.services.ytdlp_common import base_ydl_opts, friendly_error, get_cookies_path

logger = logging.getLogger(__name__)


# Monkey-patch InstagramIE to prevent raising ExtractorError on photo-only posts
_orig_raise_no_formats = InstagramIE.raise_no_formats


def _patched_raise_no_formats(self, msg, *args, **kwargs):
    if "There is no video in this post" in str(msg):
        return
    return _orig_raise_no_formats(self, msg, *args, **kwargs)


InstagramIE.raise_no_formats = _patched_raise_no_formats


from bot.services.universal import (  # noqa: E402
    call_universal_downloader,
    parse_and_download_universal,
    download_hls_stream,
)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})


@dataclass
class MediaItem:
    media_type: Literal["video", "photo", "audio"]
    file_path: str
    caption: str = ""
    # Music used in the video, when the source tells us (TikTok, YouTube...)
    music_title: str = ""
    music_artist: str = ""


class DownloadError(Exception):
    """Raised when media could not be downloaded."""


# ---------------------------------------------------------------------------
# URL helpers
# ---------------------------------------------------------------------------
_PINTEREST_RE = re.compile(r"(?:^|[/.])pinterest\.[a-z.]{2,8}/|//pin\.it/", re.IGNORECASE)
_TWITTER_RE = re.compile(r"(?:^|//|\.)(?:twitter|x)\.com/", re.IGNORECASE)


def detect_platform(url: str) -> str:
    """Roughly detect the platform name from the URL, used for stats/logging."""
    url = url.lower()
    if "tiktok.com" in url:
        return "TikTok"
    if "douyin.com" in url or "iesdouyin.com" in url:
        return "Douyin"
    if "kuaishou.com" in url or "kwai.com" in url or "kwai-video.com" in url:
        return "Kuaishou"
    if "instagram.com" in url or "instagr.am" in url:
        return "Instagram"
    if _PINTEREST_RE.search(url):
        return "Pinterest"
    if "shazam.com" in url:
        return "Shazam"
    if "threads.net" in url or "threads.com" in url:
        return "Threads"
    if "spotify.com" in url or "spotify.link" in url:
        return "Spotify"
    if "snapchat.com" in url:
        return "Snapchat"
    if "capcut.com" in url:
        return "CapCut"
    if any(x in url for x in ("terabox", "1024tera", "terafileshare", "teraboxapp", "mirrobox", "nephobox")):
        return "TeraBox"
    if "soundcloud.com" in url:
        return "SoundCloud"
    if "bsky.app" in url:
        return "Bluesky"
    if "reddit.com" in url or "redd.it" in url:
        return "Reddit"
    if "dailymotion.com" in url or "dai.ly" in url:
        return "Dailymotion"
    if "tumblr.com" in url:
        return "Tumblr"
    if "linkedin.com" in url:
        return "LinkedIn"
    if "youtube.com" in url or "youtu.be" in url:
        return "YouTube"
    if "facebook.com" in url or "fb.watch" in url or "fb.com" in url:
        return "Facebook"
    if _TWITTER_RE.search(url):
        return "Twitter (X)"
    return "Unknown"


def normalize_url(url: str) -> str:
    """Resolve shortened URLs and normalize domains."""
    clean_url = url.strip().rstrip(").,!")
    low = clean_url.lower()
    if "threads.com" in low:
        clean_url = clean_url.replace("threads.com", "threads.net")
    if "instagram.com" in low:
        clean_url = re.sub(
            r"https?://(?:[a-zA-Z0-9_-]+\.)?instagram\.com",
            "https://www.instagram.com",
            clean_url,
            flags=re.IGNORECASE,
        )
        clean_url = re.sub(r"/reels/", "/reel/", clean_url, flags=re.IGNORECASE)
    if "youtube.com/shorts/" in low:
        clean_url = re.sub(r"youtube\.com/shorts/([\w-]{11}).*", r"youtube.com/watch?v=\1", clean_url)
    if _PINTEREST_RE.search(clean_url):
        clean_url = _normalize_pinterest(clean_url)
    return clean_url


def _normalize_pinterest(url: str) -> str:
    """pin.it/xyz or ru.pinterest.com/pin/123/... -> https://www.pinterest.com/pin/123/"""
    if "pin.it/" in url.lower():
        try:
            resp = _SESSION.get(url, allow_redirects=True, timeout=10)
            url = resp.url or url
        except Exception as e:
            logger.info("pin.it resolve failed: %s", e)
    m = re.search(r"/pin/(?:[\w-]+--)?(\d+)", url)
    if m:
        return f"https://www.pinterest.com/pin/{m.group(1)}/"
    return url


# ---------------------------------------------------------------------------
# Low level helpers
# ---------------------------------------------------------------------------
def download_file_from_url(url: str, ext: str = "jpg", headers: dict | None = None) -> str:
    """Download a raw file from a direct HTTP URL and save to downloads folder."""
    file_path = os.path.join(DOWNLOADS_DIR, f"{uuid.uuid4()}.{ext}")
    resp = _SESSION.get(url, headers=headers or {}, stream=True, timeout=30)
    resp.raise_for_status()

    max_bytes = MAX_VIDEO_SIZE_MB * 1024 * 1024
    total_bytes = 0
    try:
        with open(file_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=256 * 1024):
                if chunk:
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise DownloadError(f"File exceeds maximum size of {MAX_VIDEO_SIZE_MB}MB.")
                    f.write(chunk)
    except Exception:
        cleanup_file(file_path)
        raise

    if not os.path.exists(file_path) or os.path.getsize(file_path) == 0:
        cleanup_file(file_path)
        raise DownloadError("Downloaded file is empty.")
    return file_path


def _merge_av_urls(video_url: str, audio_url: str) -> str:
    """Download separate video-only and audio-only streams and mux them."""
    from bot.services.audio import get_ffmpeg_bin

    out = os.path.join(DOWNLOADS_DIR, f"{uuid.uuid4()}.mp4")
    cmd = [
        get_ffmpeg_bin(), "-y", "-user_agent", UA,
        "-i", video_url, "-user_agent", UA, "-i", audio_url,
        "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
        "-movflags", "+faststart", out,
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    if proc.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) == 0:
        cleanup_file(out)
        raise DownloadError("Could not merge video and audio streams.")
    return out


def _video_has_audio(path: str) -> bool:
    from bot.services.audio import probe_media

    return probe_media(path).has_audio


def _all_videos_have_audio(items: list[MediaItem]) -> bool:
    return all(_video_has_audio(it.file_path) for it in items if it.media_type == "video")


def _from_universal(url: str, platform: str | None = None) -> list[MediaItem]:
    resp = call_universal_downloader(url, platform)
    if not resp:
        return []
    return [
        MediaItem(media_type=it.media_type, file_path=it.file_path, caption=it.caption)
        for it in parse_and_download_universal(resp)
    ]


# ---------------------------------------------------------------------------
# yt-dlp
# ---------------------------------------------------------------------------
def _video_ydl_opts(url: str, outtmpl: str, use_cookies: bool = True) -> dict:
    opts = base_ydl_opts(url, use_cookies=use_cookies)
    max_res = 720 if detect_platform(url) == "YouTube" else 1080
    opts.update(
        {
            "outtmpl": outtmpl,
            # Always video+audio; prefer H.264/AAC MP4 so Telegram plays it inline
            "format": "bv*+ba/b",
            "format_sort": [f"res:{max_res}", "vcodec:h264", "acodec:aac", "ext:mp4:m4a"],
            "merge_output_format": "mp4",
            "max_filesize": MAX_VIDEO_SIZE_MB * 1024 * 1024,
        }
    )
    return opts


def _music_hint(info: dict) -> tuple[str, str]:
    title = info.get("track") or ""
    artists = info.get("artists") or ([info["artist"]] if info.get("artist") else [])
    artist = ", ".join(a for a in artists if a) if artists else ""
    # TikTok "original sound" is not a real song
    if title and "original sound" in title.lower():
        return "", ""
    return title, artist


def _ytdlp_download(url: str, use_cookies: bool = True) -> MediaItem:
    """Download a single video using yt-dlp (merges audio properly)."""
    file_id = uuid.uuid4().hex
    opts = _video_ydl_opts(url, os.path.join(DOWNLOADS_DIR, f"{file_id}.%(ext)s"), use_cookies)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Exception as e:
        _cleanup_prefix(file_id)
        raise DownloadError(friendly_error(e)) from e

    if info.get("_type") == "playlist":
        entries = [e for e in info.get("entries") or [] if e]
        info = entries[0] if entries else info

    file_path = None
    for d in info.get("requested_downloads") or []:
        if d.get("filepath") and os.path.exists(d["filepath"]):
            file_path = d["filepath"]
    if not file_path:
        for name in os.listdir(DOWNLOADS_DIR):
            if name.startswith(file_id) and not name.endswith((".part", ".ytdl")):
                file_path = os.path.join(DOWNLOADS_DIR, name)
                break
    if not file_path:
        raise DownloadError("File was not created after download.")

    caption = (info.get("description") or info.get("title") or "").strip()
    if detect_platform(url) == "YouTube":
        caption = info.get("title") or ""
    music_title, music_artist = _music_hint(info)
    return MediaItem(
        media_type="video",
        file_path=file_path,
        caption=caption[:900],
        music_title=music_title,
        music_artist=music_artist,
    )


def _download_generic(url: str) -> list[MediaItem]:
    """Download a video with yt-dlp; if it is an image post, send the image."""
    try:
        return [_ytdlp_download(url)]
    except DownloadError as e:
        if "no video" not in str(e).lower() and "no formats" not in str(e).lower():
            raise
        opts = base_ydl_opts(url)
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False, process=False)
        thumbs = (info or {}).get("thumbnails") or []
        if thumbs and thumbs[-1].get("url"):
            return [MediaItem(media_type="photo", file_path=download_file_from_url(thumbs[-1]["url"], "jpg"))]
        raise


def _cleanup_prefix(prefix: str) -> None:
    try:
        for name in os.listdir(DOWNLOADS_DIR):
            if name.startswith(prefix):
                os.remove(os.path.join(DOWNLOADS_DIR, name))
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Instagram (yt-dlp fallback, handles carousels)
# ---------------------------------------------------------------------------
def _pick_av(formats: list[dict]) -> tuple[str | None, str | None]:
    """
    Choose streams for an Instagram entry. Returns (url, None) for a format that
    already has sound, or (video_url, audio_url) when they must be merged.
    """
    def height(f):
        return f.get("height") or 0

    combined = [
        f for f in formats
        if f.get("url") and f.get("vcodec") != "none" and f.get("acodec") != "none"
        and not (f.get("vcodec") is None and f.get("acodec") is None and f.get("format_note") == "DASH")
    ]
    video_only = [f for f in formats if f.get("url") and f.get("acodec") == "none" and f.get("vcodec") != "none"]
    audio_only = [f for f in formats if f.get("url") and f.get("vcodec") == "none" and f.get("acodec") != "none"]

    if combined:
        return max(combined, key=height)["url"], None
    if video_only and audio_only:
        best_a = max(audio_only, key=lambda f: f.get("abr") or f.get("tbr") or 0)
        return max(video_only, key=height)["url"], best_a["url"]
    if video_only:
        return max(video_only, key=height)["url"], None
    return None, None


def _download_instagram(url: str, use_cookies: bool = False) -> list[MediaItem]:
    """
    Download Instagram post (single photo, single video/reel, or carousel).
    Public posts work best WITHOUT cookies: an expired Instagram session in
    cookies.txt makes Instagram answer 401 Unauthorized.
    """
    opts = base_ydl_opts(url, use_cookies=use_cookies)

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False, process=False)
    except Exception as e:
        raise DownloadError(friendly_error(e)) from e
    if not info:
        raise DownloadError("No media information found for this Instagram post.")

    caption = (info.get("description") or "").strip()
    items: list[MediaItem] = []

    if info.get("_type") == "playlist":
        for entry in info.get("entries") or []:
            if not entry:
                continue
            formats = entry.get("formats") or []
            if formats:
                v_url, a_url = _pick_av(formats)
                if v_url and a_url:
                    path = _merge_av_urls(v_url, a_url)
                elif v_url:
                    path = download_file_from_url(v_url, ext="mp4")
                else:
                    continue
                items.append(MediaItem(media_type="video", file_path=path, caption=caption))
            else:
                thumbs = entry.get("thumbnails") or []
                if thumbs and thumbs[-1].get("url"):
                    path = download_file_from_url(thumbs[-1]["url"], ext="jpg")
                    items.append(MediaItem(media_type="photo", file_path=path, caption=caption))
    elif info.get("formats"):
        item = _ytdlp_download(url, use_cookies=use_cookies)
        item.caption = item.caption or caption
        items.append(item)
    else:
        thumbs = info.get("thumbnails") or []
        if thumbs and thumbs[-1].get("url"):
            path = download_file_from_url(thumbs[-1]["url"], ext="jpg")
            items.append(MediaItem(media_type="photo", file_path=path, caption=caption))

    if not items:
        raise DownloadError("Could not extract any media from this Instagram post.")
    return items


# ---------------------------------------------------------------------------
# Pinterest
# ---------------------------------------------------------------------------
_PIN_VIDEO_RE = re.compile(r"https://v\d*\.pinimg\.com/videos/[^\"'\s\\]+?\.(?:mp4|m3u8)")


def _find_video_lists(obj, out: list) -> list:
    """Collect every video_list dict in nested Pinterest JSON."""
    if isinstance(obj, dict):
        vl = obj.get("video_list")
        if isinstance(vl, dict) and vl:
            out.append(vl)
        for v in obj.values():
            _find_video_lists(v, out)
    elif isinstance(obj, list):
        for item in obj:
            _find_video_lists(item, out)
    return out


def _pin_images(data: dict) -> list[str]:
    """Original-size image URLs of a pin (including multi-image carousel pins)."""
    urls: list[str] = []
    slots = ((data.get("carousel_data") or {}).get("carousel_slots")) or []
    for slot in slots:
        imgs = slot.get("images") or {}
        best = imgs.get("orig") or imgs.get("736x") or (list(imgs.values())[-1] if imgs else None)
        if isinstance(best, dict) and best.get("url"):
            urls.append(best["url"])
    if not urls:
        imgs = data.get("images") or {}
        best = imgs.get("orig") or imgs.get("736x") or imgs.get("564x") or (list(imgs.values())[-1] if imgs else None)
        if isinstance(best, dict) and best.get("url"):
            urls.append(best["url"])
    return urls


def _download_pin_video(video_lists: list[dict], extra_urls: list[str] = (), title: str = "") -> list[MediaItem]:
    """Pick the best MP4 (with sound), fall back to HLS (always has the sound track)."""
    mp4s: list[tuple[int, str]] = []
    hls: list[str] = []
    for vl in video_lists:
        for _, v in vl.items():
            if not isinstance(v, dict) or not v.get("url"):
                continue
            u = v["url"]
            if ".mp4" in u.lower():
                mp4s.append((int(v.get("height") or 0) * 10 + (5 if "/720p/" in u else 0), u))
            elif ".m3u8" in u.lower():
                hls.append(u)
    for u in extra_urls:
        if u.lower().endswith(".mp4"):
            mp4s.append((7200 if "/720p/" in u else 0, u))
        elif u.lower().endswith(".m3u8"):
            hls.append(u)

    silent: str | None = None
    for _, u in sorted(mp4s, key=lambda x: x[0], reverse=True)[:2]:
        try:
            path = download_file_from_url(u, ext="mp4")
        except Exception as e:
            logger.info("Pinterest mp4 failed: %s", e)
            continue
        if _video_has_audio(path):
            if silent:
                cleanup_file(silent)
            return [MediaItem(media_type="video", file_path=path, caption=title)]
        if silent is None:
            silent = path
        else:
            cleanup_file(path)

    for u in dict.fromkeys(hls):
        try:
            path = download_hls_stream(u)
            if silent:
                cleanup_file(silent)
            return [MediaItem(media_type="video", file_path=path, caption=title)]
        except Exception as e:
            logger.info("Pinterest HLS failed: %s", e)

    if silent:
        return [MediaItem(media_type="video", file_path=silent, caption=title)]
    return []


def _pinterest_api(url: str) -> list[MediaItem]:
    m = re.search(r"/pin/(?:[\w-]+--)?(\d+)", url)
    if not m:
        return []
    params = {
        "source_url": f"/pin/{m.group(1)}/",
        "data": json.dumps({"options": {"field_set_key": "unauth_react_main_pin", "id": m.group(1)}}),
    }
    resp = _SESSION.get(
        "https://www.pinterest.com/resource/PinResource/get/",
        params=params,
        headers={"X-Pinterest-PWS-Handler": "www/[username].js", "X-Requested-With": "XMLHttpRequest"},
        timeout=12,
    )
    resp.raise_for_status()
    data = (resp.json().get("resource_response") or {}).get("data") or {}
    title = data.get("title") or data.get("grid_title") or ""

    video_lists = _find_video_lists(data, [])
    if video_lists:
        items = _download_pin_video(video_lists, title=title)
        if items:
            return items
        # A video pin: never answer with its preview picture
        raise DownloadError("Pinterest video could not be downloaded.")

    return [
        MediaItem(media_type="photo", file_path=download_file_from_url(u, "jpg"), caption=title)
        for u in _pin_images(data)[:10]
    ]


def _pinterest_html(url: str) -> list[MediaItem]:
    resp = _SESSION.get(url, timeout=12)
    resp.raise_for_status()
    html = resp.text
    title_m = re.search(r'<meta property="og:title" content="([^"]+)"', html)
    title = title_m.group(1) if title_m else ""

    video_lists: list[dict] = []
    for m in re.finditer(r'<script[^>]+id="(?:__PWS_INITIAL_PROPS__|__PWS_DATA__)"[^>]*>(.*?)</script>', html, re.S):
        try:
            _find_video_lists(json.loads(m.group(1)), video_lists)
        except Exception:
            pass
    video_urls = list(dict.fromkeys(_PIN_VIDEO_RE.findall(html)))
    if video_lists or video_urls:
        items = _download_pin_video(video_lists, video_urls, title)
        if items:
            return items
        raise DownloadError("Pinterest video could not be downloaded.")

    img = re.search(r'https://i\.pinimg\.com/originals/[^"\'\s\\]+\.(?:jpg|jpeg|png|webp|gif)', html)
    if img:
        img_url = img.group(0)
    else:
        og = re.search(r'<meta property="og:image" content="([^"]+)"', html)
        img_url = og.group(1) if og else None
    if img_url:
        return [MediaItem(media_type="photo", file_path=download_file_from_url(img_url, "jpg"), caption=title)]
    return []


# ---------------------------------------------------------------------------
# Spotify: find the same song by name and download the full track
# ---------------------------------------------------------------------------
def _spotify_via_search(url: str) -> list[MediaItem]:
    resp = _SESSION.get(url, timeout=12)
    html = resp.text
    title_m = re.search(r'<meta property="og:title" content="([^"]+)"', html)
    desc_m = re.search(r'<meta property="og:description" content="([^"]+)"', html)
    if not title_m:
        return []
    import html as html_lib

    title = html_lib.unescape(title_m.group(1)).strip()
    artist = ""
    if desc_m:
        artist = html_lib.unescape(desc_m.group(1)).split("·")[0].strip()
    from bot.services.music import find_full_song

    found = find_full_song(f"{artist} - {title}" if artist else title)
    if not found:
        return []
    return [
        MediaItem(
            media_type="audio",
            file_path=found.file_path,
            caption=f"🎵 {artist} - {title}" if artist else f"🎵 {title}",
            music_title=title,
            music_artist=artist,
        )
    ]


# ---------------------------------------------------------------------------
# Strategy runner
# ---------------------------------------------------------------------------
Strategy = tuple[str, Callable[[], list[MediaItem]]]


def _run_strategies(strategies: list[Strategy]) -> list[MediaItem]:
    silent: list[MediaItem] | None = None
    tries_after_silent = 0
    last_err: Exception | None = None

    for name, fn in strategies:
        if silent is not None:
            if tries_after_silent >= 1:
                break
            tries_after_silent += 1
        try:
            items = fn()
        except Exception as e:
            last_err = e
            logger.info("Strategy %s failed: %s", name, str(e)[:300])
            continue
        if not items:
            continue
        if _all_videos_have_audio(items):
            if silent:
                cleanup_media(silent)
            logger.info("Strategy %s succeeded", name)
            return items
        logger.info("Strategy %s returned a video without sound, trying next", name)
        if silent is None:
            silent = items
        else:
            cleanup_media(items)

    if silent:
        return silent
    if isinstance(last_err, DownloadError):
        raise last_err
    raise DownloadError(friendly_error(last_err) if last_err else "Media topilmadi.")


def _strategies_for(url: str, platform: str) -> list[Strategy]:
    universal = ("universal", lambda: _from_universal(url))
    generic = ("yt-dlp", lambda: _download_generic(url))

    if platform == "Pinterest":
        return [
            ("pinterest-api", lambda: _pinterest_api(url)),
            ("pinterest-html", lambda: _pinterest_html(url)),
            ("universal-pinterest", lambda: _from_universal(url, "pinterest")),
            generic,
        ]
    if platform == "Instagram":
        strategies = [
            ("universal-meta", lambda: _from_universal(url, "meta")),
            ("yt-dlp-instagram", lambda: _download_instagram(url)),
        ]
        if get_cookies_path():
            strategies.append(("yt-dlp-instagram-cookies", lambda: _download_instagram(url, use_cookies=True)))
        return strategies
    if platform == "Facebook":
        return [("universal-meta", lambda: _from_universal(url, "meta")), generic]
    if platform == "TikTok":
        return [generic, ("universal-tiktok", lambda: _from_universal(url, "tiktok"))]
    if platform == "YouTube":
        return [generic]
    if platform == "Twitter (X)":
        return [("universal-twitter", lambda: _from_universal(url, "twitter")), generic]
    if platform == "Spotify":
        return [universal, ("spotify-search", lambda: _spotify_via_search(url))]
    if platform in {
        "Threads", "Snapchat", "CapCut", "TeraBox", "Douyin", "Kuaishou",
        "Bluesky", "SoundCloud", "Reddit", "Dailymotion", "Tumblr", "LinkedIn",
    }:
        return [universal, generic]
    return [generic, universal]


def download_media(url: str) -> list[MediaItem]:
    """
    Download media (photos, videos, carousels, audio) from supported platforms.
    Returns a list of MediaItem objects. Raises DownloadError on failure.
    """
    url = normalize_url(url)
    platform = detect_platform(url)

    if platform == "Shazam":
        import asyncio
        from bot.services.recognizer import parse_shazam_url
        from bot.services.music import find_full_song

        try:
            song_info = asyncio.run(parse_shazam_url(url))
        except Exception as e:
            logger.warning("Error parsing Shazam URL %s: %s", url, e)
            song_info = None
        if song_info and song_info.title:
            query = f"{song_info.artist} - {song_info.title}"
            found = find_full_song(query)
            if found:
                return [MediaItem(media_type="audio", file_path=found.file_path, caption=f"🎵 {query}")]
            raise DownloadError(f"Qo'shiq topildi ({query}), ammo yuklab bo'lmadi.")
        raise DownloadError("Shazam havolasidan qo'shiqni aniqlab bo'lmadi.")

    return _run_strategies(_strategies_for(url, platform))


def download_video(url: str) -> str:
    """Legacy wrapper: download a video and return its local file path."""
    items = download_media(url)
    if not items:
        raise DownloadError("No media found.")
    return items[0].file_path


def cleanup_file(file_path: str) -> None:
    """Remove a downloaded file if it exists."""
    try:
        if file_path and os.path.exists(file_path):
            os.remove(file_path)
    except OSError:
        pass


def cleanup_media(items: list[MediaItem]) -> None:
    """Remove all files associated with a list of MediaItems."""
    for item in items:
        cleanup_file(item.file_path)
