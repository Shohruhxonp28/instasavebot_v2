import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from bot.config import BOT_TOKEN
from bot.database.db import init_db, close_db

from bot.handlers import start as start_handler
from bot.handlers import downloader as downloader_handler

from bot.admin import panel as admin_panel
from bot.admin import users as admin_users
from bot.admin import stats as admin_stats
from bot.admin import broadcast as admin_broadcast
from bot.admin import channels as admin_channels
from bot.admin import settings as admin_settings

logging.basicConfig(level=logging.INFO)

# Automatically enable static-ffmpeg on Linux/Windows without needing root/sudo
try:
    import static_ffmpeg
    static_ffmpeg.add_paths()
    logging.info("static_ffmpeg paths initialized successfully.")
except Exception as e:
    logging.warning("static_ffmpeg initialization skipped or failed: %s", e)


async def _keep_alive(url: str, interval: int = 600) -> None:
    from aiohttp import ClientSession, ClientTimeout

    async with ClientSession(timeout=ClientTimeout(total=20)) as session:
        while True:
            await asyncio.sleep(interval)
            try:
                async with session.get(url) as resp:
                    logging.debug("Keep-alive ping %s -> %s", url, resp.status)
            except Exception as e:
                logging.warning("Keep-alive ping failed: %s", e)


def _log_environment() -> None:
    """Print what the downloader can use, to make server problems easy to spot."""
    import shutil
    import yt_dlp
    from bot.services.ytdlp_common import get_cookies_path, YT_PROXY
    from bot.services.audio import get_ffmpeg_bin

    logging.info("yt-dlp version: %s", yt_dlp.version.__version__)
    logging.info("ffmpeg: %s", get_ffmpeg_bin())
    logging.info(
        "JS runtime for YouTube: %s",
        ", ".join(r for r in ("node", "deno", "bun") if shutil.which(r)) or "NOT FOUND",
    )
    logging.info("cookies: %s", "found" if get_cookies_path() else "not set")
    logging.info("YouTube proxy: %s", "set" if YT_PROXY else "not set")


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is not set. Please configure it in your .env file.")

    await init_db()

    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()

    # Admin routers first so admin-only commands/callbacks take priority
    dp.include_router(admin_panel.router)
    dp.include_router(admin_users.router)
    dp.include_router(admin_stats.router)
    dp.include_router(admin_broadcast.router)
    dp.include_router(admin_channels.router)
    dp.include_router(admin_settings.router)

    # User-facing routers
    dp.include_router(start_handler.router)
    dp.include_router(downloader_handler.router)

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        
        # Start bot polling as a background task
        polling_task = asyncio.create_task(dp.start_polling(bot))
        
        # Start dummy web server for Render Free Web Service
        from aiohttp import web
        import os
        
        async def health_check(request):
            return web.Response(text="Bot is running!")
            
        app = web.Application()
        app.router.add_get('/', health_check)
        runner = web.AppRunner(app)
        await runner.setup()
        port = int(os.environ.get("PORT", 10000))
        site = web.TCPSite(runner, '0.0.0.0', port)
        await site.start()
        
        logging.info(f"Dummy web server started on port {port}")

        _log_environment()

        # Render free instances fall asleep after 15 min without HTTP traffic,
        # and the first message after that waits ~1 minute for a cold start.
        # Pinging our own public URL keeps the instance awake.
        keepalive_task = None
        self_url = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("KEEPALIVE_URL")
        if self_url and os.environ.get("KEEPALIVE", "1") != "0":
            keepalive_task = asyncio.create_task(_keep_alive(self_url))

        # Wait for the bot polling task
        await polling_task
        if keepalive_task:
            keepalive_task.cancel()
    finally:
        await close_db()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
