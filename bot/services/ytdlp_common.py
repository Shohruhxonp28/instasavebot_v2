"""
Shared yt-dlp settings: cookies, JavaScript runtime, proxy and ffmpeg.

YouTube blocks most cloud servers (Render, Heroku, VPS) with
"Sign in to confirm you're not a bot". The reliable fixes are:
  1. cookies of a YouTube account (Render "Secret File" named cookies.txt,
     or the COOKIES_FILE / COOKIES_B64 environment variables), and/or
  2. a residential proxy (YT_PROXY environment variable).
yt-dlp also needs a JavaScript runtime (Node.js or Deno) for YouTube.
"""
import base64
import logging
import os
import shutil

from bot.config import BASE_DIR, FFMPEG_PATH

logger = logging.getLogger(__name__)

# Render mounts "Secret Files" here (read-only).
_COOKIE_CANDIDATES = (
    os.getenv("COOKIES_FILE", ""),
    "/etc/secrets/cookies.txt",
    os.path.join(BASE_DIR, "cookies.txt"),
)
_RUNTIME_COOKIES = os.path.join(BASE_DIR, "downloads", ".runtime_cookies.txt")

# Proxy only for YouTube (saves proxy traffic), and an optional global one.
YT_PROXY: str = os.getenv("YT_PROXY", "").strip()
YTDLP_PROXY: str = os.getenv("YTDLP_PROXY", "").strip()

_cookies_ready: str | None | bool = False  # False = not resolved yet


def get_cookies_path() -> str | None:
    """
    Return a *writable* copy of the cookies file (yt-dlp rewrites the file on
    exit, which fails on read-only Render secret files), or None.
    """
    global _cookies_ready
    if _cookies_ready is not False:
        return _cookies_ready  # type: ignore[return-value]

    source_text: str | None = None
    b64 = os.getenv("COOKIES_B64", "").strip()
    if b64:
        try:
            source_text = base64.b64decode(b64).decode("utf-8", errors="ignore")
        except Exception as e:
            logger.warning("COOKIES_B64 could not be decoded: %s", e)

    if source_text is None:
        for cand in _COOKIE_CANDIDATES:
            if cand and os.path.isfile(cand):
                try:
                    with open(cand, "r", encoding="utf-8", errors="ignore") as f:
                        source_text = f.read()
                    logger.info("Using cookies from %s", cand)
                    break
                except OSError as e:
                    logger.warning("Cannot read cookies %s: %s", cand, e)

    if not source_text or "\t" not in source_text:
        _cookies_ready = None
        return None

    try:
        os.makedirs(os.path.dirname(_RUNTIME_COOKIES), exist_ok=True)
        with open(_RUNTIME_COOKIES, "w", encoding="utf-8") as f:
            if not source_text.lstrip().startswith("# Netscape"):
                f.write("# Netscape HTTP Cookie File\n")
            f.write(source_text)
        _cookies_ready = _RUNTIME_COOKIES
    except OSError as e:
        logger.warning("Cannot write runtime cookies: %s", e)
        _cookies_ready = None
    return _cookies_ready  # type: ignore[return-value]


def _js_runtimes() -> dict:
    runtimes: dict = {}
    if shutil.which("deno"):
        runtimes["deno"] = {}
    if shutil.which("node"):
        runtimes["node"] = {}
    if shutil.which("bun"):
        runtimes["bun"] = {}
    return runtimes or {"deno": {}}


def _ffmpeg_location() -> str | None:
    from bot.services.audio import get_ffmpeg_bin

    ffmpeg_bin = get_ffmpeg_bin()
    if ffmpeg_bin and ffmpeg_bin != "ffmpeg":
        return ffmpeg_bin
    return FFMPEG_PATH or None


def is_youtube(url: str) -> bool:
    u = url.lower()
    return any(x in u for x in ("youtube.com", "youtu.be", "ytsearch", "music.youtube"))


def base_ydl_opts(url: str = "", use_cookies: bool = True) -> dict:
    """Common yt-dlp options for every request."""
    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 20,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 2,
        "concurrent_fragment_downloads": 4,
        "noplaylist": True,
        "js_runtimes": _js_runtimes(),
        "remote_components": ["ejs:github"],
        "geo_bypass": True,
    }

    cookies = get_cookies_path() if use_cookies else None
    if cookies:
        opts["cookiefile"] = cookies

    proxy = YT_PROXY if (YT_PROXY and is_youtube(url)) else YTDLP_PROXY
    if proxy:
        opts["proxy"] = proxy

    ffmpeg_loc = _ffmpeg_location()
    if ffmpeg_loc:
        opts["ffmpeg_location"] = ffmpeg_loc

    return opts


def friendly_error(err: Exception | str) -> str:
    """Turn long yt-dlp errors into a short human readable reason."""
    text = str(err)
    low = text.lower()
    if "confirm you" in low and "bot" in low:
        return "YouTube serverni vaqtincha blokladi (bot tekshiruvi). Admin cookies yoki proxy sozlashi kerak."
    if "private" in low or "login required" in low or "log in" in low:
        return "Post yopiq (private) yoki kirish talab qilinadi."
    if "larger than max-filesize" in low or "exceeds maximum size" in low:
        return "Fayl hajmi Telegram limitidan (50MB) katta."
    if "unsupported url" in low:
        return "Bu havola qo'llab-quvvatlanmaydi."
    if "video unavailable" in low or "not available" in low or "404" in low:
        return "Media topilmadi yoki o'chirilgan."
    if "timed out" in low or "timeout" in low:
        return "Manba juda sekin javob berdi, qayta urinib ko'ring."
    text = text.replace("ERROR: ", "").strip()
    return text[:180]
