"""
Integration bridge for universalDownloader (Node.js engine).
Provides access to Threads, Spotify, Snapchat, CapCut, TeraBox, Douyin,
Kuaishou, Bluesky, SoundCloud, Reddit, Tumblr, LinkedIn and more.
"""
import json
import logging
import os
import subprocess
from dataclasses import dataclass
from typing import Literal

from bot.config import BASE_DIR, DOWNLOADS_DIR, MAX_VIDEO_SIZE_MB

logger = logging.getLogger(__name__)

CLI_PATH = os.path.join(BASE_DIR, "universalDownloader", "cli.js")


@dataclass
class UniversalMediaItem:
    media_type: Literal["video", "photo", "audio"]
    file_path: str
    caption: str = ""


def is_node_available() -> bool:
    """Check if Node.js is installed on the host system."""
    try:
        subprocess.run(
            ["node", "-v"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
            timeout=5,
        )
        return True
    except Exception:
        return False


def call_universal_downloader(url: str, platform: str | None = None) -> dict | None:
    """
    Execute universalDownloader/cli.js using Node.js and return parsed JSON data.
    """
    if not os.path.exists(CLI_PATH):
        logger.warning("universalDownloader cli.js not found at %s", CLI_PATH)
        return None

    cmd = ["node", CLI_PATH, url]
    if platform:
        cmd.append(platform)

    try:
        proc = subprocess.run(
            cmd,
            cwd=os.path.dirname(CLI_PATH),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=25,
        )
        if proc.returncode == 0 and proc.stdout:
            data = json.loads(proc.stdout.strip())
            if data.get("success"):
                return data
        else:
            logger.warning("universalDownloader failed (code %s): %s", proc.returncode, proc.stderr)
            return None
    except Exception as e:
        logger.error("Error executing universalDownloader: %s", e)
        return None


def download_hls_stream(m3u8_url: str) -> str:
    """Convert and download an HLS m3u8 stream to an MP4 video file using ffmpeg."""
    import uuid
    from bot.services.audio import get_ffmpeg_bin
    ffmpeg_bin = get_ffmpeg_bin()
    file_id = str(uuid.uuid4())
    file_path = os.path.join(DOWNLOADS_DIR, f"{file_id}.mp4")
    cmd = [
        ffmpeg_bin,
        "-y",
        "-user_agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "-i", m3u8_url,
        "-c", "copy",
        "-bsf:a", "aac_adtstoasc",
        "-movflags", "+faststart",
        file_path,
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)
        if proc.returncode == 0 and os.path.exists(file_path) and os.path.getsize(file_path) > 0:
            return file_path
    except Exception as e:
        logger.warning("HLS ffmpeg download failed: %s", e)
    raise Exception("Failed to convert HLS stream to MP4.")


def download_remote_file(
    url: str,
    preferred_ext: str | None = None,
    preferred_type: Literal["video", "photo", "audio"] | None = None,
) -> tuple[str, Literal["video", "photo", "audio"]]:
    """Download a direct remote file to the downloads directory with automatic Content-Type detection."""
    import uuid
    import requests

    if ".m3u8" in url.lower():
        try:
            hls_path = download_hls_stream(url)
            return hls_path, "video"
        except Exception:
            pass

    file_id = str(uuid.uuid4())
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    }
    resp = requests.get(url, headers=headers, stream=True, timeout=35)
    resp.raise_for_status()

    # Detect media type from Content-Type header or URL
    content_type = (resp.headers.get("content-type") or "").lower()
    media_type: Literal["video", "photo", "audio"] = preferred_type or "video"
    ext = preferred_ext or "mp4"

    if "image/" in content_type:
        media_type = "photo"
        ext = "jpg"
    elif "audio/" in content_type:
        media_type = "audio"
        ext = "mp3"
    elif "video/" in content_type:
        media_type = "video"
        ext = "mp4"
    elif any(x in url.lower() for x in (".jpg", ".jpeg", ".png", ".webp")):
        media_type = "photo"
        ext = "jpg"
    elif any(x in url.lower() for x in (".mp3", ".m4a", ".ogg")):
        media_type = "audio"
        ext = "mp3"

    file_path = os.path.join(DOWNLOADS_DIR, f"{file_id}.{ext}")
    max_bytes = MAX_VIDEO_SIZE_MB * 1024 * 1024
    total_bytes = 0

    with open(file_path, "wb") as f:
        for chunk in resp.iter_content(chunk_size=256 * 1024):
            if chunk:
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise Exception(f"File exceeds maximum size of {MAX_VIDEO_SIZE_MB}MB.")
                f.write(chunk)

    # Magic bytes check for guaranteed accurate media type detection
    try:
        with open(file_path, "rb") as f:
            head = f.read(32)

        detected_type = media_type
        new_ext = ext

        if head.startswith(b"\xff\xd8\xff") or head.startswith(b"\x89PNG") or (head.startswith(b"RIFF") and b"WEBP" in head):
            detected_type = "photo"
            new_ext = "jpg"
        elif b"ftyp" in head or head.startswith(b"\x1aE\xdf\xa3") or b"moov" in head or head.startswith(b"\x00\x00\x00"):
            detected_type = "video"
            new_ext = "mp4"
        elif head.startswith(b"ID3") or head.startswith(b"\xff\xfb") or head.startswith(b"OggS") or head.startswith(b"fLaC"):
            detected_type = "audio"
            new_ext = "mp3"

        if new_ext != ext:
            new_path = file_path.rsplit(".", 1)[0] + f".{new_ext}"
            if os.path.exists(new_path):
                os.remove(new_path)
            os.rename(file_path, new_path)
            file_path = new_path
            media_type = detected_type
    except Exception:
        pass

    return file_path, media_type


def _is_valid_http_url(url: str) -> bool:
    """Reject broken links such as 'https://snapsave.app&dl=1'."""
    from urllib.parse import urlparse

    try:
        parsed = urlparse(url)
    except Exception:
        return False
    host = parsed.hostname or ""
    return parsed.scheme in ("http", "https") and "." in host and "&" not in parsed.netloc


def _snapsave_media_key(url: str) -> str:
    """Snapsave links carry a JWT whose payload holds the real CDN file URL."""
    import base64
    import re

    m = re.search(r"token=([\w-]+)\.([\w-]+)\.", url)
    if m:
        try:
            payload = m.group(2) + "=" * (-len(m.group(2)) % 4)
            real = json.loads(base64.urlsafe_b64decode(payload)).get("url") or ""
            if real:
                return real.split("?")[0]
        except Exception:
            pass
    return url


def parse_and_download_universal(resp_data: dict) -> list[UniversalMediaItem]:
    """
    Parse the JSON result returned by universalDownloader and download the actual media files.
    """
    platform = resp_data.get("platform", "").lower()
    data = resp_data.get("data", {})
    items: list[UniversalMediaItem] = []

    if not data:
        return items

    # 1. Meta (Instagram & Facebook via Snapsave)
    if platform in ("meta", "instagram", "facebook"):
        items_list = []
        if isinstance(data, dict):
            if isinstance(data.get("data"), list):
                items_list = data["data"]
            elif isinstance(data.get("media"), list):
                items_list = data["media"]
            elif data.get("url"):
                items_list = [data]
        elif isinstance(data, list):
            items_list = data

        seen: set[str] = set()
        for entry in items_list:
            if not isinstance(entry, dict):
                continue
            media_url = entry.get("url") or entry.get("download_url") or entry.get("video")
            if not media_url or not _is_valid_http_url(media_url):
                continue
            # Snapsave repeats the same file once per quality: skip duplicates
            key = _snapsave_media_key(media_url)
            if key in seen:
                continue
            seen.add(key)

            try:
                fpath, mtype = download_remote_file(media_url)
                items.append(UniversalMediaItem(media_type=mtype, file_path=fpath))
            except Exception as e:
                logger.warning("Failed to download Meta item: %s", e)

    # 2. Threads
    elif platform == "threads":
        # Photos
        for photo in data.get("photos", []):
            variants = photo.get("variants", [])
            img_url = variants[0].get("url") if variants else photo.get("thumbnail")
            if img_url:
                try:
                    fpath, mtype = download_remote_file(img_url, preferred_ext="jpg", preferred_type="photo")
                    items.append(UniversalMediaItem(media_type=mtype, file_path=fpath))
                except Exception as e:
                    logger.warning("Failed to download Threads photo: %s", e)
        # Videos
        for video in data.get("videos", []):
            v_url = video.get("url")
            if v_url:
                try:
                    fpath, mtype = download_remote_file(v_url, preferred_ext="mp4", preferred_type="video")
                    items.append(UniversalMediaItem(media_type=mtype, file_path=fpath))
                except Exception as e:
                    logger.warning("Failed to download Threads video: %s", e)

    # 3. Bluesky
    elif platform == "bluesky":
        caption = data.get("caption") or ""
        for photo in data.get("photos", []):
            p_url = photo.get("url") or photo.get("thumbnail")
            if p_url:
                try:
                    fpath, mtype = download_remote_file(p_url, preferred_ext="jpg", preferred_type="photo")
                    items.append(UniversalMediaItem(media_type=mtype, file_path=fpath, caption=caption))
                except Exception:
                    pass
        for video in data.get("videos", []):
            v_url = video.get("url")
            if v_url:
                try:
                    fpath, mtype = download_remote_file(v_url, preferred_ext="mp4", preferred_type="video")
                    items.append(UniversalMediaItem(media_type=mtype, file_path=fpath, caption=caption))
                except Exception:
                    pass

    # 4. Douyin
    elif platform == "douyin":
        title = data.get("title") or ""
        links = data.get("links", [])
        if links:
            v_url = links[0].get("url")
            if v_url:
                try:
                    fpath, mtype = download_remote_file(v_url, preferred_ext="mp4", preferred_type="video")
                    items.append(UniversalMediaItem(media_type=mtype, file_path=fpath, caption=title))
                except Exception:
                    pass

    # 5. CapCut
    elif platform == "capcut":
        title = data.get("title") or ""
        v_url = data.get("video_url") or data.get("url") or data.get("download_url") or data.get("media_url")
        if v_url:
            try:
                fpath, mtype = download_remote_file(v_url, preferred_ext="mp4", preferred_type="video")
                items.append(UniversalMediaItem(media_type=mtype, file_path=fpath, caption=title))
            except Exception:
                pass

    # 6. Snapchat
    elif platform == "snapchat":
        v_url = data.get("video_url") or data.get("url") or data.get("download_url")
        if v_url:
            try:
                fpath, mtype = download_remote_file(v_url, preferred_ext="mp4", preferred_type="video")
                items.append(UniversalMediaItem(media_type=mtype, file_path=fpath))
            except Exception:
                pass

    # 7. Spotify
    elif platform == "spotify":
        meta = {}
        if isinstance(data, dict):
            if isinstance(data.get("data"), dict) and isinstance(data["data"].get("metadata"), dict):
                meta = data["data"]["metadata"]
            elif isinstance(data.get("metadata"), dict):
                meta = data["metadata"]
            else:
                meta = data

        title = meta.get("name") or meta.get("title") or meta.get("songTitle") or "Spotify Track"
        artist = meta.get("artist") or ""
        caption = f"🎵 {title} - {artist}" if artist else f"🎵 {title}"
        audio_url = (
            meta.get("download")
            or meta.get("downloadUrl")
            or meta.get("download_url")
            or meta.get("url")
            or meta.get("audio")
            or meta.get("link")
        )
        if audio_url:
            try:
                fpath, mtype = download_remote_file(audio_url, preferred_ext="mp3", preferred_type="audio")
                items.append(UniversalMediaItem(media_type=mtype, file_path=fpath, caption=caption))
            except Exception as e:
                logger.warning("Failed to download Spotify audio: %s", e)

    # 8. TeraBox
    elif platform == "terabox":
        v_url = data.get("download_link") or data.get("fast_download_link") or data.get("url")
        if v_url:
            try:
                fpath, mtype = download_remote_file(v_url, preferred_ext="mp4", preferred_type="video")
                items.append(UniversalMediaItem(media_type=mtype, file_path=fpath))
            except Exception:
                pass

    # 9. TikTok
    elif platform == "tiktok":
        title = data.get("title") or ""
        downloads = data.get("downloads", [])
        for dl in downloads:
            url_dl = dl.get("url")
            if url_dl and (".mp4" in url_dl.lower() or "video" in dl.get("text", "").lower() or not dl.get("text")):
                try:
                    fpath, mtype = download_remote_file(url_dl, preferred_ext="mp4", preferred_type="video")
                    items.append(UniversalMediaItem(media_type=mtype, file_path=fpath, caption=title))
                    break
                except Exception:
                    pass

    # 10. Twitter / X
    elif platform in ("twitter", "x"):
        title = data.get("title") or ""
        videos = data.get("videos", [])
        images = data.get("images", [])
        if videos:
            v_url = videos[0].get("url")
            if v_url:
                try:
                    fpath, mtype = download_remote_file(v_url, preferred_ext="mp4", preferred_type="video")
                    items.append(UniversalMediaItem(media_type=mtype, file_path=fpath, caption=title))
                except Exception:
                    pass
        for img in images:
            img_url = img.get("url") if isinstance(img, dict) else img
            if img_url:
                try:
                    fpath, mtype = download_remote_file(img_url, preferred_ext="jpg", preferred_type="photo")
                    items.append(UniversalMediaItem(media_type=mtype, file_path=fpath, caption=title))
                except Exception:
                    pass

    # 11. Reddit
    elif platform == "reddit":
        r_url = data if isinstance(data, str) else (data.get("downloadUrl") or data.get("url"))
        if r_url and isinstance(r_url, str) and r_url.startswith("http"):
            try:
                fpath, mtype = download_remote_file(r_url, preferred_ext="mp4", preferred_type="video")
                items.append(UniversalMediaItem(media_type=mtype, file_path=fpath))
            except Exception:
                pass

    # 12. YouTube
    elif platform == "youtube":
        title = data.get("title") or ""
        videos = data.get("videos", [])
        audios = data.get("audios", [])
        best_v = None
        for v in videos:
            if v.get("url"):
                best_v = v
                break
        if best_v:
            try:
                fpath, mtype = download_remote_file(best_v["url"], preferred_ext="mp4", preferred_type="video")
                items.append(UniversalMediaItem(media_type=mtype, file_path=fpath, caption=title))
            except Exception:
                pass
        elif audios:
            a_url = audios[0].get("url")
            if a_url:
                try:
                    fpath, mtype = download_remote_file(a_url, preferred_ext="mp3", preferred_type="audio")
                    items.append(UniversalMediaItem(media_type=mtype, file_path=fpath, caption=title))
                except Exception:
                    pass

    # 13. Pinterest
    elif platform == "pinterest":
        title = data.get("title") or ""
        downloads = data.get("downloads", [])
        if downloads:
            best_dl = downloads[0]
            d_url = best_dl.get("url")
            if d_url:
                pref_ext = "mp4" if "mp4" in best_dl.get("format", "").lower() else "jpg"
                pref_type = "video" if pref_ext == "mp4" else "photo"
                try:
                    fpath, mtype = download_remote_file(d_url, preferred_ext=pref_ext, preferred_type=pref_type)
                    items.append(UniversalMediaItem(media_type=mtype, file_path=fpath, caption=title))
                except Exception:
                    pass

    # 14. SoundCloud
    elif platform == "soundcloud":
        title = data.get("title") or "SoundCloud Track"
        medias = data.get("medias", [])
        s_url = None
        if medias:
            s_url = medias[0].get("url")
        if not s_url:
            s_url = data.get("url") or data.get("download_url")
        if s_url:
            try:
                fpath, mtype = download_remote_file(s_url, preferred_ext="mp3", preferred_type="audio")
                items.append(UniversalMediaItem(media_type=mtype, file_path=fpath, caption=title))
            except Exception:
                pass

    # 15. Kuaishou, Dailymotion, Tumblr, LinkedIn
    elif platform in ("kuaishou", "dailymotion", "tumblr", "linkedin"):
        cand_url = None
        title = data.get("title") or "" if isinstance(data, dict) else ""
        if isinstance(data, dict):
            cand_url = (
                data.get("url")
                or data.get("downloadUrl")
                or data.get("download_url")
                or data.get("videoUrl")
                or data.get("video_url")
                or data.get("media_url")
            )
            if not cand_url and isinstance(data.get("data"), dict):
                sub = data["data"]
                cand_url = sub.get("url") or sub.get("download_url") or sub.get("video_url")
        elif isinstance(data, str) and data.startswith("http"):
            cand_url = data

        if cand_url:
            try:
                fpath, mtype = download_remote_file(cand_url)
                items.append(UniversalMediaItem(media_type=mtype, file_path=fpath, caption=title))
            except Exception:
                pass

    # 16. Generic fallback: check common URL fields or string data
    if not items:
        url_candidates = []
        if isinstance(data, str) and data.startswith("http"):
            url_candidates.append(data)
        elif isinstance(data, dict):
            for k in ("url", "download_url", "downloadUrl", "video_url", "videoUrl", "media_url", "direct_url", "video"):
                if data.get(k) and isinstance(data[k], str) and data[k].startswith("http"):
                    url_candidates.append(data[k])
            if "downloads" in data and isinstance(data["downloads"], list):
                for d in data["downloads"]:
                    if isinstance(d, dict) and d.get("url"):
                        url_candidates.append(d["url"])
            if "videos" in data and isinstance(data["videos"], list):
                for v in data["videos"]:
                    if isinstance(v, dict) and v.get("url"):
                        url_candidates.append(v["url"])
            if "links" in data and isinstance(data["links"], list):
                for link in data["links"]:
                    if isinstance(link, dict) and link.get("url"):
                        url_candidates.append(link["url"])

        for cand in url_candidates:
            try:
                fpath, mtype = download_remote_file(cand)
                items.append(UniversalMediaItem(media_type=mtype, file_path=fpath))
                break
            except Exception:
                pass

    return items
