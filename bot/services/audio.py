"""
Audio extraction from video using FFmpeg and search via yt-dlp.
"""
import json
import os
import re
import uuid
import subprocess
import shutil
from dataclasses import dataclass

from bot.config import MEDIA_DIR, FFMPEG_PATH

try:
    import static_ffmpeg
    static_ffmpeg.add_paths()
except Exception:
    pass


def get_ffmpeg_bin() -> str:
    """Return a working path to ffmpeg executable, validating existence."""
    if FFMPEG_PATH and os.path.exists(FFMPEG_PATH):
        return FFMPEG_PATH

    cand = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
    if cand:
        return cand

    try:
        import static_ffmpeg
        static_ffmpeg.add_paths()
        cand = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
        if cand:
            return cand
    except Exception:
        pass

    return "ffmpeg"


FFMPEG_BIN = get_ffmpeg_bin()


class AudioExtractionError(Exception):
    """Raised when audio extraction fails."""


def extract_audio(video_path: str, duration_seconds: int = 20) -> str:
    """
    Extract a short audio clip (mono, 16kHz WAV) from a video file for
    music recognition. Returns the path to the generated audio file.
    """
    audio_path = os.path.join(MEDIA_DIR, f"{uuid.uuid4()}.wav")

    command = [
        FFMPEG_BIN,
        "-y",
        "-i", video_path,
        "-t", str(duration_seconds),
        "-vn",
        "-ac", "1",
        "-ar", "16000",
        "-f", "wav",
        audio_path,
    ]

    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )
        if result.returncode != 0 or not os.path.exists(audio_path):
            raise AudioExtractionError(result.stderr.decode(errors="ignore"))
        return audio_path
    except subprocess.TimeoutExpired as e:
        raise AudioExtractionError("FFmpeg timed out.") from e


def get_ffprobe_bin() -> str | None:
    """Return ffprobe located next to ffmpeg (static_ffmpeg ships both)."""
    ffmpeg_bin = get_ffmpeg_bin()
    folder = os.path.dirname(ffmpeg_bin)
    if folder:
        for name in ("ffprobe", "ffprobe.exe", "ffprobe.EXE"):
            cand = os.path.join(folder, name)
            if os.path.exists(cand):
                return cand
    return shutil.which("ffprobe") or shutil.which("ffprobe.exe")


@dataclass
class MediaProbe:
    has_audio: bool = False
    has_video: bool = False
    audio_codec: str | None = None
    duration: int = 0
    width: int = 0
    height: int = 0


def probe_media(path: str) -> MediaProbe:
    """Inspect streams of a media file (audio present?, size, duration)."""
    info = MediaProbe()
    if not path or not os.path.exists(path):
        return info

    ffprobe = get_ffprobe_bin()
    if ffprobe:
        try:
            result = subprocess.run(
                [
                    ffprobe, "-v", "error",
                    "-show_entries", "stream=codec_type,codec_name,width,height:format=duration",
                    "-of", "json", path,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=20,
            )
            data = json.loads(result.stdout.decode(errors="ignore") or "{}")
            for st in data.get("streams", []):
                if st.get("codec_type") == "audio":
                    info.has_audio = True
                    info.audio_codec = info.audio_codec or st.get("codec_name")
                elif st.get("codec_type") == "video" and st.get("codec_name") not in ("mjpeg", "png"):
                    info.has_video = True
                    info.width = info.width or int(st.get("width") or 0)
                    info.height = info.height or int(st.get("height") or 0)
            try:
                info.duration = int(float(data.get("format", {}).get("duration") or 0))
            except (TypeError, ValueError):
                pass
            return info
        except Exception:
            pass

    # Fallback: parse "ffmpeg -i" banner
    try:
        result = subprocess.run(
            [FFMPEG_BIN, "-hide_banner", "-i", path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=20,
        )
        err = result.stderr.decode(errors="ignore")
        a = re.search(r"Stream #.*?Audio: (\w+)", err)
        if a:
            info.has_audio = True
            info.audio_codec = a.group(1)
        v = re.search(r"Stream #.*?Video: (?!mjpeg|png)\w+.*?(\d{2,5})x(\d{2,5})", err)
        if v:
            info.has_video = True
            info.width, info.height = int(v.group(1)), int(v.group(2))
        d = re.search(r"Duration: (\d+):(\d+):(\d+)", err)
        if d:
            info.duration = int(d.group(1)) * 3600 + int(d.group(2)) * 60 + int(d.group(3))
    except Exception:
        pass
    return info


def extract_fast_audio(
    video_path: str,
    title: str | None = None,
    artist: str | None = None,
) -> str:
    """
    Quickly extract audio from video. AAC audio is copied without
    re-encoding into .m4a (instant, Telegram plays it as music);
    anything else is encoded to MP3.
    """
    probe = probe_media(video_path)
    if probe.audio_codec == "aac":
        audio_path = os.path.join(MEDIA_DIR, f"{uuid.uuid4()}.m4a")
        command = [FFMPEG_BIN, "-y", "-i", video_path, "-vn", "-c:a", "copy"]
        if title:
            command.extend(["-metadata", f"title={title}"])
        if artist:
            command.extend(["-metadata", f"artist={artist}"])
        command.extend(["-movflags", "+faststart", audio_path])
        try:
            result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            if result.returncode == 0 and os.path.exists(audio_path) and os.path.getsize(audio_path) > 0:
                return audio_path
        except Exception:
            pass
        cleanup_file(audio_path)

    audio_path = os.path.join(MEDIA_DIR, f"{uuid.uuid4()}.mp3")

    command = [
        FFMPEG_BIN,
        "-y",
        "-i", video_path,
        "-vn",
        "-c:a", "libmp3lame",
        "-q:a", "5",
    ]
    if title:
        command.extend(["-metadata", f"title={title}"])
    if artist:
        command.extend(["-metadata", f"artist={artist}"])
    command.append(audio_path)

    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
        )
        if result.returncode == 0 and os.path.exists(audio_path) and os.path.getsize(audio_path) > 0:
            return audio_path
    except Exception:
        pass

    return extract_full_audio(video_path, title, artist)


def extract_full_audio(
    video_path: str,
    title: str | None = None,
    artist: str | None = None,
) -> str:
    """
    Extract the full audio from a video file as MP3.
    Returns the path to the generated MP3 file.
    """
    audio_path = os.path.join(MEDIA_DIR, f"{uuid.uuid4()}.mp3")

    command = [
        FFMPEG_BIN,
        "-y",
        "-i", video_path,
        "-vn",
        "-c:a", "libmp3lame",
        "-q:a", "2",
    ]
    if title:
        command.extend(["-metadata", f"title={title}"])
    if artist:
        command.extend(["-metadata", f"artist={artist}"])
    command.append(audio_path)

    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=180,
        )
        if result.returncode != 0 or not os.path.exists(audio_path) or os.path.getsize(audio_path) == 0:
            raise AudioExtractionError(result.stderr.decode(errors="ignore"))
        return audio_path
    except subprocess.TimeoutExpired as e:
        raise AudioExtractionError("FFmpeg timed out while extracting full audio.") from e


def cleanup_file(file_path: str) -> None:
    try:
        if file_path and os.path.exists(file_path):
            os.remove(file_path)
    except OSError:
        pass


def download_audio_by_query(query: str) -> str | None:
    """
    Search and download the FULL studio track (YouTube, then SoundCloud).
    Returns the path to the downloaded audio file or None on failure.
    """
    from bot.services.music import find_full_song

    found = find_full_song(query)
    return found.file_path if found else None
