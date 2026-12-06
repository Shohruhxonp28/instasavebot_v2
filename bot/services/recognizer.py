"""
Song recognition service using Shazam (via shazamio) with ACRCloud fallback.
Identifies songs from audio/video files and parses Shazam URLs.
"""
import asyncio
import logging
import os
import re
from dataclasses import dataclass
import requests

from bot.services.acrcloud import recognize_audio as acr_recognize
from bot.services.audio import extract_audio, cleanup_file

logger = logging.getLogger(__name__)


@dataclass
class SongInfo:
    title: str
    artist: str
    album: str | None = None
    cover_url: str | None = None
    shazam_url: str | None = None


async def recognize_song_from_file(file_path: str) -> SongInfo | None:
    """
    Recognize song from an audio or video file using Shazam.
    Falls back to ACRCloud if Shazam does not return a match.
    """
    if not file_path or not os.path.exists(file_path):
        return None

    # Step 1: Try Shazam recognition
    shazam = None
    try:
        from shazamio import Shazam
        shazam = Shazam()
        result = await shazam.recognize(file_path)
        track = result.get("track")
        if track:
            title = track.get("title")
            artist = track.get("subtitle") or ", ".join(
                a.get("name", "") for a in track.get("artists", [])
            )
            images = track.get("images", {})
            cover_url = images.get("coverart") or images.get("background")
            share = track.get("share", {})
            shazam_url = share.get("href")

            # Extract album if available
            album = None
            sections = track.get("sections", [])
            for sec in sections:
                if sec.get("type") == "SONG":
                    for meta in sec.get("metadata", []):
                        if meta.get("title", "").lower() == "album":
                            album = meta.get("text")
                            break

            if title:
                logger.info("Shazam recognized: %s - %s", artist, title)
                return SongInfo(
                    title=title,
                    artist=artist or "Unknown Artist",
                    album=album,
                    cover_url=cover_url,
                    shazam_url=shazam_url,
                )
    except Exception as e:
        logger.warning("Shazam recognition failed: %s", e)
    finally:
        if shazam:
            try:
                await shazam.close()
            except Exception:
                pass

    # Step 2: Fallback to ACRCloud if available
    sample_path = None
    try:
        sample_path = extract_audio(file_path, duration_seconds=20)
        acr_result = acr_recognize(sample_path)
        if acr_result and acr_result.title:
            logger.info("ACRCloud recognized: %s - %s", acr_result.artist, acr_result.title)
            return SongInfo(
                title=acr_result.title,
                artist=acr_result.artist or "Unknown Artist",
                album=acr_result.album,
            )
    except Exception as e:
        logger.debug("ACRCloud fallback error: %s", e)
    finally:
        if sample_path:
            cleanup_file(sample_path)

    return None


async def parse_shazam_url(url: str) -> SongInfo | None:
    """
    Extract song metadata (artist, title, cover) from a Shazam URL.
    Handles URLs like:
      https://www.shazam.com/track/548231908/shape-of-you
      https://www.shazam.com/song/548231908
      https://shazam.com/...
    """
    clean_url = url.strip()

    # Try extracting track ID from URL
    track_id_match = re.search(r"/(?:track|song)/(\d+)", clean_url)
    if track_id_match:
        track_id = int(track_id_match.group(1))
        shazam = None
        try:
            from shazamio import Shazam
            shazam = Shazam()
            data = await shazam.track_about(track_id=track_id)
            if data and data.get("title"):
                title = data.get("title")
                artist = data.get("subtitle") or "Unknown Artist"
                images = data.get("images", {})
                cover_url = images.get("coverart") or images.get("background")
                return SongInfo(
                    title=title,
                    artist=artist,
                    cover_url=cover_url,
                    shazam_url=clean_url,
                )
        except Exception as e:
            logger.warning("Failed to fetch track_about for %s: %s", track_id, e)
        finally:
            if shazam:
                try:
                    await shazam.close()
                except Exception:
                    pass

    # Fallback: scrape metadata from the Shazam web page
    try:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        }
        resp = await asyncio.to_thread(requests.get, clean_url, headers=headers, timeout=10)
        if resp.status_code == 200:
            html = resp.text
            # Look for og:title: e.g. "Song Title by Artist | Shazam" or "Artist - Song Title"
            og_title_match = re.search(r'<meta property="og:title" content="([^"]+)"', html)
            if og_title_match:
                raw_title = og_title_match.group(1).replace(" | Shazam", "").strip()
                if " by " in raw_title:
                    title, artist = raw_title.split(" by ", 1)
                    return SongInfo(title=title.strip(), artist=artist.strip(), shazam_url=clean_url)
                elif " - " in raw_title:
                    artist, title = raw_title.split(" - ", 1)
                    return SongInfo(title=title.strip(), artist=artist.strip(), shazam_url=clean_url)
                return SongInfo(title=raw_title, artist="Unknown Artist", shazam_url=clean_url)
    except Exception as e:
        logger.warning("Failed to scrape Shazam page: %s", e)

    return None
