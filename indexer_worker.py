import os
import time
import signal
import asyncio
import logging
import logging.config
from aiohttp import web
from pyrogram.errors import FloodWait

if os.path.exists("logging.conf"):
    logging.config.fileConfig("logging.conf")
logging.getLogger().setLevel(logging.INFO)
logging.getLogger("pyrogram").setLevel(logging.ERROR)

from info import PORT, URL, ON_HEROKU, INDEX_REQ_CHANNEL, LOG_CHANNEL
from utils import temp
from database.config_db import mdb
from database.ia_filterdb import save_file
from database.api_db import api_db
from util.fast_index import extract_media
from util.autoindex import autoindex
from util.keepalive import ping_server
from ftmbotzx_botz import FtmbotzxBot

logger = logging.getLogger("indexer_worker")
_manual_idx_col = mdb.db["manual_index_job"]
_auto_idx_col = mdb.db["autoindex"]
_MANUAL_IDX_ID = "active"
_stop_event = asyncio.Event()
_target_log = INDEX_REQ_CHANNEL or LOG_CHANNEL
_manual_lock = asyncio.Lock()


async def _health(request):
    hb_age = round(time.time() - (getattr(temp, "LAST_HEARTBEAT", 0) or 0), 1)
    ok = bool(getattr(temp, "BOT_HEALTHY", False)) and hb_age < 90
    return web.json_response({
        "status": "ok" if ok else "degraded",
        "service": "amamaa9-indexer",
        "bot_healthy": bool(getattr(temp, "BOT_HEALTHY", False)),
        "heartbeat_age_sec": hb_age,
        "manual_job_active": _manual_lock.locked(),
        "autoindex_running": bool(autoindex.running),
        "autoindex_job_running": bool(autoindex.job_running),
    }, status=200 if ok else 503)


async def _start_health_server():
    app = web.Application()
    app.router.add_get("/health", _health)
    app.router.add_get("/", _health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("Indexer health server listening on 0.0.0.0:%s", PORT)
    return runner


async def _save_manual_state(**fields):
    fields["updated_at"] = time.time()
    try:
        await _manual_idx_col.update_one({"_id": _MANUAL_IDX_ID}, {"$set": fields}, upsert=True)
    except Exception as e:
        logger.warning("Failed to save manual_index_job state: %s", e)


async def _is_cancelled() -> bool:
    try:
        doc = await _manual_idx_col.find_one({"_id": _MANUAL_IDX_ID}, {"status": 1})
        return bool(doc and doc.get("status") == "cancelled")
    except Exception:
        return False


async def _run_manual_job(doc: dict):
    """Execute a manual index job queued by Main Bot and save to Movie DB + API catalog."""
    chat = doc.get("chat")
    lst_msg_id = int(doc.get("lst_msg_id", 0))
    if not chat or lst_msg_id <= 0:
        await _save_manual_state(status="failed", error="Invalid chat or lst_msg_id")
        return

    try:
        skip_doc = await _manual_idx_col.find_one({"_id": "skip"})
        default_skip = int(skip_doc["skip"]) if skip_doc and isinstance(skip_doc.get("skip"), int) else 0
    except Exception:
        default_skip = 0

    current = int(doc.get("current_id") or default_skip or 1)
    total_files = int(doc.get("total_files", 0))
    duplicate = int(doc.get("duplicate", 0))
    errors = int(doc.get("errors", 0))
    deleted = int(doc.get("deleted", 0))
    no_media = int(doc.get("no_media", 0))
    unsupported = int(doc.get("unsupported", 0))

    async with _manual_lock:
        await _save_manual_state(status="running", worker="indexer-bot-2", current_id=current)
        logger.info("Bot 2 starting manual index: chat=%s start=%s end=%s", chat, current, lst_msg_id)
        if _target_log:
            try:
                await FtmbotzxBot.send_message(
                    _target_log,
                    f"🤖 <b>Bot 2 (Indexer) Started Job</b>\n\n"
                    f"Chat: <code>{chat}</code>\n"
                    f"Range: <code>{current}</code> → <code>{lst_msg_id}</code>"
                )
            except Exception:
                pass

        sem = asyncio.Semaphore(8)

        async def _save_one(m):
            nonlocal total_files, duplicate, errors, deleted, no_media, unsupported
            if not m or m.empty:
                deleted += 1
                return
            if not m.media:
                no_media += 1
                return
            media, file_type = extract_media(m)
            if not media or not file_type:
                unsupported += 1
                return
            media.file_type = file_type
            media.caption = m.caption
            async with sem:
                try:
                    saved, code = await save_file(media, enrich=False)
                    if saved:
                        total_files += 1
                    elif code == 0:
                        duplicate += 1
                    else:
                        errors += 1
                except Exception as e:
                    errors += 1
                    logger.warning("save_file error msg=%s: %s", getattr(m, "id", "?"), e)

                try:
                    await api_db.upsert_from_file(media, enrich=False)
                except Exception:
                    pass

        batch_size = 100
        cancelled = False
        try:
            while current <= lst_msg_id and not _stop_event.is_set():
                if await _is_cancelled():
                    cancelled = True
                    break
                end_id = min(current + batch_size - 1, lst_msg_id)
                ids = list(range(current, end_id + 1))
                try:
                    msgs = await FtmbotzxBot.get_messages(chat, ids)
                    if not isinstance(msgs, list):
                        msgs = [msgs]
                except FloodWait as fw:
                    logger.warning("FloodWait %ss during get_messages", fw.value)
                    await asyncio.sleep(fw.value + 1)
                    continue
                except Exception as e:
                    errors += len(ids)
                    logger.error("get_messages failed %s-%s: %s", current, end_id, e)
                    current = end_id + 1
                    await _save_manual_state(current_id=current, errors=errors)
                    await asyncio.sleep(2)
                    continue

                await asyncio.gather(*[_save_one(m) for m in msgs], return_exceptions=True)
                current = end_id + 1
                await _save_manual_state(
                    status="running",
                    current_id=current,
                    total_files=total_files,
                    duplicate=duplicate,
                    errors=errors,
                    deleted=deleted,
                    no_media=no_media,
                    unsupported=unsupported,
                )
                await asyncio.sleep(0.15)
        except Exception as e:
            logger.exception("Manual index worker fatal error: %s", e)
            await _save_manual_state(status="failed", error=str(e), current_id=current)
            return

        final_status = "cancelled" if cancelled else ("completed" if current > lst_msg_id else "running")
        await _save_manual_state(
            status=final_status,
            current_id=current,
            total_files=total_files,
            duplicate=duplicate,
            errors=errors,
            deleted=deleted,
            no_media=no_media,
            unsupported=unsupported,
        )
        logger.info("Bot 2 finished manual index: status=%s saved=%s dup=%s err=%s",
                    final_status, total_files, duplicate, errors)
        if _target_log:
            try:
                await FtmbotzxBot.send_message(
                    _target_log,
                    f"✅ <b>Bot 2 (Indexer) {final_status.title()}</b>\n\n"
                    f"Chat: <code>{chat}</code>\n"
                    f"Saved (DB + API): <code>{total_files}</code>\n"
                    f"Duplicates: <code>{duplicate}</code>\n"
                    f"Deleted: <code>{deleted}</code> | No media: <code>{no_media}</code> | Errors: <code>{errors}</code>"
                )
            except Exception:
                pass


async def _job_poller():
    """Poll MongoDB every 5s for manual_index_job & autoindex jobs submitted from Main Bot."""
    while not _stop_event.is_set():
        temp.LAST_HEARTBEAT = time.time()
        try:
            if not _manual_lock.locked():
                doc = await _manual_idx_col.find_one({"_id": _MANUAL_IDX_ID})
                if doc and doc.get("status") in ("queued", "running"):
                    await _run_manual_job(doc)

            cfg = await _auto_idx_col.find_one({"_id": "cfg"})
            if cfg and cfg.get("session") and not autoindex.running:
                try:
                    await autoindex.start_saved()
                except Exception as e:
                    logger.warning("AutoIndex start_saved failed: %s", e)

            if autoindex.running and not autoindex.job_running:
                queued_ai = await _auto_idx_col.find_one({
                    "_id": {"$regex": r"^job:"},
                    "status": {"$in": ["queued", "running"]},
                })
                if queued_ai:
                    await autoindex.auto_resume_jobs(FtmbotzxBot)
        except Exception as e:
            logger.warning("Indexer job_poller error: %s", e)
        await asyncio.sleep(5)


async def _watchdog():
    fail_count = 0
    while not _stop_event.is_set():
        temp.LAST_HEARTBEAT = time.time()
        await asyncio.sleep(20)
        try:
            await asyncio.wait_for(FtmbotzxBot.get_me(), timeout=20)
            temp.BOT_HEALTHY = True
            fail_count = 0
        except Exception as e:
            fail_count += 1
            temp.BOT_HEALTHY = False
            logger.warning("Indexer watchdog failed (%d/3): %s", fail_count, e)
        if fail_count >= 3:
            logger.critical("Indexer unresponsive 3x. Exiting for Railway restart...")
            os._exit(1)


async def main():
    temp.LAST_HEARTBEAT = time.time()
    temp.BOT_HEALTHY = False

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _stop_event.set)
        except NotImplementedError:
            pass

    runner = await _start_health_server()
    await FtmbotzxBot.start()
    me = await FtmbotzxBot.get_me()
    temp.ME = me.id
    temp.U_NAME = me.username
    temp.B_NAME = me.first_name
    temp.BOT_HEALTHY = True
    logger.info("Indexer Bot 2 connected as @%s (no_updates=True — Main Bot receives all commands)", me.username)

    tasks = [
        asyncio.create_task(_job_poller(), name="job_poller"),
        asyncio.create_task(_watchdog(), name="indexer_watchdog"),
    ]
    is_railway = bool(os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RAILWAY_PUBLIC_DOMAIN"))
    if (ON_HEROKU or is_railway) and URL:
        tasks.append(asyncio.create_task(ping_server(), name="keepalive"))

    await _stop_event.wait()
    logger.info("Shutting down Indexer Bot 2...")
    for t in tasks:
        t.cancel()
    try:
        await autoindex.stop()
    except Exception:
        pass
    try:
        await FtmbotzxBot.stop()
    except Exception:
        pass
    try:
        await runner.cleanup()
    except Exception:
        pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
