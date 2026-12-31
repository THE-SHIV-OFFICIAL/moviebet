import os
import sys
import signal
import glob
import importlib
from pathlib import Path
import logging
import logging.config
import time
import asyncio
from datetime import date, datetime
import pytz
from aiohttp import web

# Set up specific loggers
logger = logging.getLogger('bot')
pyrogram_logger = logging.getLogger("pyrogram")
pyrogram_logger.setLevel(logging.WARNING)
imdb_logger = logging.getLogger("imdbpy")
imdb_logger.setLevel(logging.ERROR)
aiohttp_logger = logging.getLogger("aiohttp")
aiohttp_logger.setLevel(logging.WARNING)


class ColoredFormatter(logging.Formatter):
    COLORS = {
        'DEBUG': '\033[36m',
        'INFO': '\033[32m',
        'WARNING': '\033[33m',
        'ERROR': '\033[31m',
        'CRITICAL': '\033[35m',
        'RESET': '\033[0m'
    }
    EMOJIS = {
        'DEBUG': '🔍',
        'INFO': '✅',
        'WARNING': '⚠️',
        'ERROR': '🔴',
        'CRITICAL': '💥'
    }

    def format(self, record):
        color = self.COLORS.get(record.levelname, '')
        emoji = self.EMOJIS.get(record.levelname, '')
        reset = self.COLORS['RESET']
        record.levelname = f"{color}{emoji} {record.levelname}{reset}"
        return super().format(record)


from pyrogram import idle
from database.ia_filterdb import Media, Media2, tempDict, choose_mediaDB, db as clientDB
from database.users_chats_db import db
from info import *
from utils import temp
from Script import script
from plugins import web_server, check_expired_premium
from ftmbotzx_botz import FtmbotzxBot
from util.keepalive import ping_server
from util.autoindex import autoindex
from ftmbotzx_botz.clients import initialize_clients

botStartTime = time.time()
ppath = "plugins/*.py"
files = glob.glob(ppath)
loop = asyncio.get_event_loop()

# Tracked background tasks so exceptions are always logged
_bg_tasks = set()


def _spawn(coro, name="bg_task"):
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)

    def _done(t):
        _bg_tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc:
            logger.error("Background task '%s' crashed: %s", name, exc, exc_info=exc)

    task.add_done_callback(_done)
    return task


async def _watchdog(bot):
    """Self-healing watchdog:
    - Updates temp.LAST_HEARTBEAT every 20s so /health knows the event loop is alive.
    - Detects silent Telegram disconnects or event-loop freezes under load.
    - Tries a reconnect once; if still unresponsive 3 times in a row, exits with code 1
      so Railway immediately restarts the container instead of staying stuck 'ON'.
    """
    interval = 20
    ping_every = 120
    last_ping = time.monotonic()
    consecutive_failures = 0
    max_failures = 3

    temp.LAST_HEARTBEAT = time.monotonic()
    temp.BOT_HEALTHY = True

    while True:
        expected = time.monotonic() + interval
        await asyncio.sleep(interval)
        now = time.monotonic()
        lag = now - expected
        temp.LAST_HEARTBEAT = now

        if lag > 45:
            logger.warning("⚠️ Event loop lag detected: %.1fs behind schedule", lag)

        connected = bool(getattr(bot, "is_connected", False))
        need_ping = (not connected) or (now - last_ping >= ping_every)
        if need_ping:
            last_ping = now
            try:
                await asyncio.wait_for(bot.get_me(), timeout=20)
                if consecutive_failures:
                    logger.info("✅ Watchdog recovered after %s failed check(s)", consecutive_failures)
                consecutive_failures = 0
                temp.BOT_HEALTHY = True
            except asyncio.CancelledError:
                raise
            except Exception as e:
                consecutive_failures += 1
                temp.BOT_HEALTHY = False
                logger.error(
                    "🔴 Watchdog Telegram check failed (%s/%s): %s",
                    consecutive_failures, max_failures, e,
                )
                # Try soft reconnect on failure 2
                if consecutive_failures == 2:
                    try:
                        logger.warning("🔄 Watchdog attempting bot reconnect...")
                        if not getattr(bot, "is_connected", False):
                            await asyncio.wait_for(bot.connect(), timeout=20)
                    except Exception as rec_err:
                        logger.error("🔴 Watchdog reconnect failed: %s", rec_err)
                # Hard exit so Railway restarts the container cleanly
                if consecutive_failures >= max_failures:
                    logger.critical(
                        "💥 Watchdog: bot unresponsive for %s checks. "
                        "Exiting with code 1 so Railway auto-restarts!",
                        consecutive_failures,
                    )
                    try:
                        from database.api_db import api_db
                        await asyncio.wait_for(api_db.flush_buffers(), timeout=5)
                    except Exception:
                        pass
                    os._exit(1)


async def _resume_interrupted_work(bot):
    """Automatically resume tasks that were running before the restart."""
    await asyncio.sleep(3)
    # 1. Resume AutoIndex full-channel jobs (if userbot connected)
    try:
        from info import REMOTE_INDEXER
        if not REMOTE_INDEXER:
            await autoindex.auto_resume_jobs(bot)
    except Exception as e:
        logger.error("Auto-resume AutoIndex jobs failed: %s", e)

    # 2. Resume manual /index job (if any was interrupted)
    try:
        from plugins.index import resume_manual_index
        from info import REMOTE_INDEXER
        if not REMOTE_INDEXER:
            await resume_manual_index(bot)
    except Exception as e:
        logger.error("Auto-resume manual index failed: %s", e)

    # 3. Resume interrupted /broadcast (if any was interrupted)
    try:
        from plugins.broadcast import resume_broadcast_if_needed
        await resume_broadcast_if_needed(bot)
    except Exception as e:
        logger.error("Auto-resume broadcast failed: %s", e)


async def _graceful_shutdown():
    """Flush buffered API stats on SIGTERM/SIGINT so zero data is lost on restart."""
    logger.info("🛑 Shutdown signal received — flushing buffers...")
    try:
        from database.api_db import api_db
        await asyncio.wait_for(api_db.flush_buffers(), timeout=8)
    except Exception as e:
        logger.warning("Buffer flush on shutdown failed: %s", e)



# Isolated legacy Android migration page. This listener does not use the
# Telegram bot, database, admin endpoints, cookies, or user-supplied redirects.
LEGACY_UPDATE_PORT = 8091
LEGACY_UPDATE_URL = "https://betamovies4u.vercel.app/app"
LEGACY_UPDATE_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MOVIE BOX update</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#080b11;color:#f4f7fc;font-family:system-ui,sans-serif;min-height:100vh;display:grid;place-items:center;padding:20px}
main{width:min(100%,420px);padding:26px;background:#111827;border:1px solid #22617c;border-radius:22px;box-shadow:0 16px 48px #0008}
small{color:#79d9ff;font-weight:700;letter-spacing:.08em}h1{font-size:26px;margin:10px 0 14px}p{font-size:15px;line-height:1.6;color:#ced6e3}
a{display:block;text-align:center;text-decoration:none;background:#16b6eb;color:#04111a;font-weight:800;padding:15px;border-radius:13px;margin-top:22px}
.note{font-size:13px;color:#aab5c5;margin:14px 0 0;overflow-wrap:anywhere}
</style></head><body><main role="dialog" aria-labelledby="title">
<small>BETA BOT HUB</small><h1 id="title">MOVIE BOX update available</h1>
<p>This older app uses a retired website address. Get the current Android app from our official download page.</p>
<p>Back up important app data first. The original signing identity has changed, so the first migration may require uninstalling the old app. Future updates signed with the same new key can install in place.</p>
<a href="https://betamovies4u.vercel.app/app">Open official download page</a>
<p class="note">If the button does not open your browser, visit betamovies4u.vercel.app/app directly. Installation is optional.</p>
</main></body></html>"""
LEGACY_UPDATE_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

def create_legacy_update_app():
    app = web.Application(client_max_size=1024)
    async def notice(request):
        return web.Response(text=LEGACY_UPDATE_HTML, content_type="text/html", headers=LEGACY_UPDATE_HEADERS)
    async def download_page(request):
        return web.HTTPFound(location=LEGACY_UPDATE_URL, headers=LEGACY_UPDATE_HEADERS)
    app.router.add_get("/", notice)
    app.router.add_get("/app", download_page)
    app.router.add_get("/api/apk", download_page)
    return app

async def start_legacy_update_listener():
    # Never expose or repurpose the bot's regular HTTP port.
    if int(PORT) == LEGACY_UPDATE_PORT:
        logger.warning("Legacy update listener disabled: dedicated port conflicts with bot port")
        return None
    runner = web.AppRunner(create_legacy_update_app(), access_log=None)
    try:
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", LEGACY_UPDATE_PORT).start()
        logger.info("Isolated legacy Android update notice listening on port %d", LEGACY_UPDATE_PORT)
        return runner
    except Exception:
        await runner.cleanup()
        logger.exception("Legacy update listener could not start; bot remains unchanged")
        return None

async def Ftmbotzx_start():
    runner = None
    legacy_runner = None
    try:
        legacy_runner = await start_legacy_update_listener()
        temp.LAST_HEARTBEAT = time.monotonic()
        temp.BOT_HEALTHY = True

        logger.info("🚀 Starting FtmBotzx Bot...")
        await FtmbotzxBot.start()

        bot_info = await FtmbotzxBot.get_me()
        FtmbotzxBot.username = bot_info.username
        logger.info(f"✅ Bot authenticated as: @{bot_info.username}")

        logger.info("🔧 Initializing additional clients...")
        await initialize_clients()

        # Start web server early so Railway /health responds right away
        logger.info(f"🌐 Starting web server on port {PORT}...")
        runner = web.AppRunner(await web_server())
        await runner.setup()
        bind_address = "0.0.0.0"
        await web.TCPSite(runner, bind_address, PORT).start()
        logger.info(f"✅ Web server started successfully on {bind_address}:{PORT}")

        logger.info("⚡ Starting AutoIndex userbot (if session saved)...")
        from info import REMOTE_INDEXER
        if not REMOTE_INDEXER:
            _spawn(autoindex.start_saved(), name="autoindex_start_saved")

        logger.info("🔄 Setting up keep-alive...")
        if ON_HEROKU or os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RAILWAY_PUBLIC_DOMAIN"):
            logger.info("☁️ Cloud environment detected - Starting keep-alive service")
            _spawn(ping_server(), name="keepalive")

        logger.info("🚫 Loading banned users and chats...")
        b_users, b_chats = await db.get_banned()
        temp.BANNED_USERS = b_users
        temp.BANNED_CHATS = b_chats
        logger.info(f"📊 Loaded {len(b_users)} banned users and {len(b_chats)} banned chats")

        logger.info("🗂️ Ensuring database indexes...")
        await Media.ensure_indexes()
        await Media2.ensure_indexes()

        logger.info("💾 Checking database storage...")
        stats = await clientDB.command('dbStats')
        free_dbSize = round(512 - ((stats['dataSize'] / (1024 * 1024)) + (stats['indexSize'] / (1024 * 1024))), 2)
        if DATABASE_URI2 and free_dbSize < 62:
            tempDict["indexDB"] = DATABASE_URI2
            logger.warning(f"⚠️ Primary DB has only {free_dbSize} MB left - Using secondary DB")
        elif DATABASE_URI2 is None:
            logger.error("❌ Missing second DB URI! Add SECONDDB_URI now! Exiting...")
            sys.exit(1)
        else:
            logger.info(f"💚 Primary DB has enough space ({free_dbSize}MB) - Using primary DB")

        await choose_mediaDB()
        me = await FtmbotzxBot.get_me()
        temp.ME = me.id
        temp.U_NAME = me.username
        temp.B_NAME = me.first_name
        temp.B_LINK = me.mention
        FtmbotzxBot.username = '@' + me.username

        logger.info("⏰ Starting premium check task...")
        _spawn(check_expired_premium(FtmbotzxBot), name="check_expired_premium")

        logger.info("🔑 Starting API key shop (payment watcher, expiry watcher, movie sync, buffer flush)...")
        from plugins.api_plans import start_api_tasks
        start_api_tasks(FtmbotzxBot)

        logger.info("🛡️ Starting self-healing watchdog...")
        _spawn(_watchdog(FtmbotzxBot), name="watchdog")

        logger.info("🔁 Scheduling auto-resume for interrupted index/broadcast jobs...")
        _spawn(_resume_interrupted_work(FtmbotzxBot), name="auto_resume")

        logger.info("🎯 Movie Box Bot v5.0.2025 started successfully!")
        logger.info(LOG_STR)
        logger.info(script.LOGO)

        # Send restart notification
        tz = pytz.timezone('Asia/Kolkata')
        today = date.today()
        now = datetime.now(tz)
        time_str = now.strftime("%H:%M:%S %p")

        try:
            if LOG_CHANNEL:
                await FtmbotzxBot.send_message(
                    chat_id=LOG_CHANNEL,
                    text=script.RESTART_TXT.format(temp.B_LINK, today, time_str),
                )
                logger.info("✅ Restart notification sent to log channel")
            else:
                logger.warning("⚠️ LOG_CHANNEL not configured - Skipping restart notification")
        except Exception as e:
            logger.warning(f"⚠️ Failed to send restart notification: {e}")

        # Install graceful SIGTERM handler (Railway sends SIGTERM before restart)
        try:
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, lambda: _spawn(_graceful_shutdown(), name="graceful_shutdown"))
        except NotImplementedError:
            pass

        logger.info("🎉 Shiv Bot is now running and ready to serve!")
        await idle()

    except Exception as e:
        logger.error(f"💥 Fatal error during bot startup: {e}")
        raise
    finally:
        await _graceful_shutdown()
        if legacy_runner is not None:
            try:
                await legacy_runner.cleanup()
            except Exception:
                pass
        if runner is not None:
            try:
                await runner.cleanup()
            except Exception:
                pass


if __name__ == '__main__':
    try:
        loop.run_until_complete(Ftmbotzx_start())
    except KeyboardInterrupt:
        logging.info('Service Stopped Bye 👋')
