"""Userbot AutoIndex engine with admin-controlled dynamic destinations & video, photo and PDF indexing.

Config MongoDB me `admin_database.autoindex` collection (doc _id="cfg") me save hota hai:
    {
        "session":  "<pyrogram string session>",
        "enabled":  True,
        "routes":   {"-100111": -100222, ...}      # source -> destination
    }
"""
import asyncio
import logging
import os
import time
from typing import Dict, Optional, Set

from pyrogram import Client, enums, filters
from pyrogram.errors import (
    ChatForwardsRestricted,
    FloodWait,
    PeerIdInvalid,
)
from pyrogram.handlers import MessageHandler
from pyrogram.types import Message

from database.config_db import mdb
from info import API_ID, API_HASH, SLEEP_THRESHOLD

logger = logging.getLogger("autoindex")

_col = mdb.db["autoindex"]
_CFG_ID = "cfg"
_media_col = mdb.db["indexed_media"]
INDEX_VERSION = 2
COPY_TIMEOUT = 45
DB_TIMEOUT = 20
SCAN_TIMEOUT = 60
COUNT_TIMEOUT = 12
STATUS_TIMEOUT = 10
MAX_INLINE_FLOOD_WAIT = 20


class IndexRateLimited(RuntimeError):
    def __init__(self, seconds):
        self.retry_at = time.time() + seconds
        super().__init__(f"Telegram flood wait: {seconds}s. Resume after the wait.")


async def bounded_messages(iterator, timeout=SCAN_TIMEOUT):
    # Bound each network-backed iterator step, not the whole channel scan.
    iterator = iterator.__aiter__()
    while True:
        try:
            item = await asyncio.wait_for(iterator.__anext__(), timeout=timeout)
        except StopAsyncIteration:
            return
        yield item


async def safe_notify(notify, job, final=False):
    try:
        await asyncio.wait_for(notify(job, final), timeout=STATUS_TIMEOUT)
    except Exception:
        # A Telegram status-message failure must not stop file indexing.
        logger.debug("Index status notification failed", exc_info=True)


ENV_SESSION = os.environ.get("USERBOT_SESSION", "").strip()
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif", ".bmp", ".tif", ".tiff")
VIDEO_EXTS = (".mkv", ".mp4", ".avi", ".webm", ".mov", ".m4v", ".ts", ".flv", ".3gp", ".mpg", ".mpeg")


class AutoIndex:
    def __init__(self) -> None:
        self.app: Optional[Client] = None
        self.enabled: bool = True
        self.all_media_routes: Set[int] = set()
        self._copy_lock = asyncio.Lock()
        self.routes: Dict[int, int] = {}          # source_id -> destination_id
        self.me = None                            # userbot account info
        self._queue: "asyncio.Queue[tuple]" = asyncio.Queue()
        self._worker: Optional[asyncio.Task] = None
        self.stats = {"copied": 0, "failed": 0, "dup": 0, "protected": 0}
        self._pending_copies: Dict[str, Message] = {}  # successful copies awaiting Mongo write
        self.job: Optional[dict] = None             # running full-channel index job
        self._job_task: Optional[asyncio.Task] = None
        self._job_stop = False

    def all_destinations(self) -> Set[int]:
        """Sirf wahi destinations allow karo jo admin ne /addindex (jab ON ho) ya /indexall se set kiye hain."""
        dests: Set[int] = set()
        if self.enabled:
            dests.update(self.routes.values())
        if self.job_running and self.job and self.job.get("dest"):
            dests.add(int(self.job["dest"]))
        return dests

    def is_archive_only_message(self, message: Message) -> bool:
        """Keep document photos/PDFs in the private index, not in the public movie catalog."""
        if not message.chat or self.media_kind(message) not in ("photo", "pdf"):
            return False
        dests = {self.routes[s] for s in self.all_media_routes if s in self.routes}
        if self.job_running and self.job:
            dests.add(self.job["dest"])
        return message.chat.id in dests

    # ------------------------------------------------------------------ config
    async def _load(self) -> dict:
        doc = await _col.find_one({"_id": _CFG_ID}) or {}
        self.enabled = doc.get("enabled", True)
        self.routes = {int(k): int(v) for k, v in (doc.get("routes") or {}).items()}
        self.all_media_routes = {int(v) for v in doc.get("all_media_routes", [])}
        return doc

    async def _save(self, **fields) -> None:
        await _col.update_one({"_id": _CFG_ID}, {"$set": fields}, upsert=True)

    async def get_session(self) -> str:
        doc = await _col.find_one({"_id": _CFG_ID}) or {}
        return doc.get("session") or ENV_SESSION

    # ------------------------------------------------------------- lifecycle
    @property
    def running(self) -> bool:
        return bool(self.app and self.app.is_connected)

    async def start_saved(self) -> None:
        """Bot start hone par saved session se userbot chalu karo (agar hai)."""
        await self._load()
        session = await self.get_session()
        if not session:
            logger.info("AutoIndex: koi userbot session saved nahi hai (skip).")
            return
        for attempt in range(1, 4):
            try:
                await self.start(session, persist=False)
                return
            except Exception as e:
                logger.error(f"AutoIndex: userbot start attempt {attempt}/3 failed: {e}")
                if attempt < 3:
                    await asyncio.sleep(5 * attempt)

    async def start(self, session: str, persist: bool = True) -> str:
        """Userbot start karo. Account ka naam return karta hai."""
        await self.stop()
        await self._load()

        app = Client(
            name="autoindex_userbot",
            api_id=API_ID,
            api_hash=API_HASH,
            session_string=session,
            sleep_threshold=0,  # report flood waits explicitly instead of silently hanging
            in_memory=True,
        )
        app.add_handler(MessageHandler(self._on_message, filters.create(self._media_filter)))
        await app.start()
        self.app = app
        self.me = await app.get_me()

        if persist:
            await self._save(session=session)

        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run_worker())
        asyncio.create_task(self.warm_peers())
        logger.info(f"AutoIndex: userbot started as {self.me.first_name} ({self.me.id})")
        return self.me.first_name or str(self.me.id)

    async def stop(self) -> None:
        if self.app:
            try:
                await self.app.stop()
            except Exception as e:
                logger.debug(f"AutoIndex stop ignored: {e}")
        self.app = None
        self.me = None

    async def logout(self) -> None:
        await self.stop()
        await _col.update_one({"_id": _CFG_ID}, {"$unset": {"session": ""}}, upsert=True)

    async def warm_peers(self) -> None:
        """In-memory session me peers cache nahi hote; dialogs fetch karke cache bharo."""
        if not self.app:
            return
        try:
            async for _ in self.app.get_dialogs():
                pass
        except Exception as e:
            logger.debug(f"AutoIndex warm_peers: {e}")

    # ---------------------------------------------------------------- routes
    async def set_enabled(self, value: bool) -> None:
        self.enabled = value
        await self._save(enabled=value)

    async def add_route(self, source: int, dest: int, all_media: bool = False) -> None:
        self.routes[source] = dest
        if all_media:
            self.all_media_routes.add(source)
        await self._save(routes={str(k): v for k, v in self.routes.items()},
                         all_media_routes=sorted(self.all_media_routes))

    async def del_route(self, source: int) -> bool:
        if source not in self.routes:
            return False
        self.routes.pop(source)
        self.all_media_routes.discard(source)
        await self._save(routes={str(k): v for k, v in self.routes.items()},
                         all_media_routes=sorted(self.all_media_routes))
        return True

    async def resolve_chat(self, ref):
        """Userbot ke through chat resolve karo (id ya @username)."""
        if not self.app:
            raise RuntimeError("Userbot login nahi hai")
        try:
            return await self.app.get_chat(ref)
        except (PeerIdInvalid, KeyError, ValueError):
            await self.warm_peers()
            return await self.app.get_chat(ref)

    # ---------------------------------------------------------------- filter
    @staticmethod
    def media_kind(m: Message) -> Optional[str]:
        """Recognise native media and files sent as documents without downloading."""
        if not m or getattr(m, "empty", False):
            return None
        if getattr(m, "video", None):
            return "video"
        if getattr(m, "photo", None):
            return "photo"
        doc = getattr(m, "document", None)
        if doc:
            mime = (getattr(doc, "mime_type", None) or "").lower().split(";")[0].strip()
            name = (getattr(doc, "file_name", None) or "").lower()
            if mime == "application/pdf" or name.endswith(".pdf"):
                return "pdf"
            if mime.startswith("video/") or name.endswith(VIDEO_EXTS):
                return "video"
            if mime.startswith("image/") or name.endswith(IMAGE_EXTS):
                return "photo"
        return None

    @classmethod
    def _is_video(cls, m: Message) -> bool:
        return cls.media_kind(m) == "video"

    @classmethod
    def _is_wanted_media(cls, m: Message) -> bool:
        return cls.media_kind(m) is not None

    async def _media_filter(self, _, m: Message) -> bool:
        if not self.enabled or not m.chat or m.chat.id not in self.routes:
            return False
        kind = self.media_kind(m)
        return kind is not None and (kind == "video" or m.chat.id in self.all_media_routes)

    async def _on_message(self, _, m: Message) -> None:
        dest = self.routes.get(m.chat.id)
        if dest is not None:
            # Process album entries individually: mixed media are filtered correctly.
            await self._queue.put((m.chat.id, m.id, dest))

    async def _run_worker(self) -> None:
        while True:
            src, msg_id, dest = await self._queue.get()
            try:
                if not self.app or not self.enabled or self.routes.get(src) != dest:
                    continue
                m = await asyncio.wait_for(self.app.get_messages(src, msg_id), timeout=SCAN_TIMEOUT)
                kind = self.media_kind(m)
                if not kind or (kind != "video" and src not in self.all_media_routes):
                    continue
                result = await self._copy_one(m, dest)
                self.stats[result] += 1
            except Exception as e:
                self.stats["failed"] += 1
                logger.error("AutoIndex transfer failed (%s/%s -> %s): %s", src, msg_id, dest, e)
            finally:
                self._queue.task_done()
            await asyncio.sleep(0.25)

    async def _record_copy(self, m: Message, copied: Message, dest: int, kind: str, key: str) -> None:
        """Persist a private, destination-addressable index; no media is stored in Mongo."""
        media = getattr(m, "video", None) or getattr(m, "photo", None) or getattr(m, "document", None)
        await asyncio.wait_for(_media_col.update_one(
            {"_id": key},
            {"$set": {
                "source_chat_id": m.chat.id,
                "source_message_id": m.id,
                "destination_chat_id": dest,
                "destination_message_id": copied.id,
                "media_type": kind,
                "file_name": getattr(media, "file_name", None) or f"{kind}_{m.id}",
                "mime_type": getattr(media, "mime_type", None) or ("image/jpeg" if kind == "photo" else None),
                "file_size": getattr(media, "file_size", 0) or 0,
                "file_unique_id": getattr(media, "file_unique_id", None),
                "caption": str(getattr(m, "caption", None) or ""),
                "indexed_at": time.time(),
            }},
            upsert=True,
        ), timeout=DB_TIMEOUT)

    async def _copy_one(self, m: Message, dest: int) -> str:
        """Copy only forwardable content. Duplicate checking is per source/destination."""
        kind = self.media_kind(m)
        if not kind:
            return "failed"
        if getattr(m, "has_protected_content", False) or getattr(m.chat, "has_protected_content", False):
            return "protected"
        key = f"{m.chat.id}:{dest}:{m.id}"
        async with self._copy_lock:
            if await asyncio.wait_for(_media_col.find_one({"_id": key}, {"_id": 1}), timeout=DB_TIMEOUT):
                self._pending_copies.pop(key, None)
                return "dup"
            copied = self._pending_copies.get(key)
            if copied is None:
                for _ in range(4):
                    try:
                        copied = await asyncio.wait_for(self.app.copy_message(dest, m.chat.id, m.id), timeout=COPY_TIMEOUT)
                        break
                    except FloodWait as e:
                        logger.warning("AutoIndex FloodWait %ss", e.value)
                        wait = int(e.value) + 1
                        if wait > MAX_INLINE_FLOOD_WAIT:
                            raise IndexRateLimited(wait)
                        await asyncio.sleep(wait)
                    except ChatForwardsRestricted:
                        return "protected"
                    except Exception as e:
                        logger.warning("AutoIndex copy failed (%s): %s", m.id, e)
                        return "failed"
                else:
                    return "failed"
                if not copied or not getattr(copied, "id", None):
                    return "failed"
                self._pending_copies[key] = copied
            # Index only after a confirmed copy; a retry in this process reuses the message.
            for attempt in range(3):
                try:
                    await self._record_copy(m, copied, dest, kind, key)
                    self._pending_copies.pop(key, None)
                    return "copied"
                except Exception:
                    if attempt == 2:
                        # Retain cursor on error rather than silently marking it indexed.
                        raise
                    await asyncio.sleep(2 ** attempt)

    # ------------------------------------------------------- full channel index
    async def job_status(self, src: int) -> Optional[dict]:
        return await asyncio.wait_for(_col.find_one({"_id": f"job:{src}"}), timeout=DB_TIMEOUT)

    @property
    def job_running(self) -> bool:
        return bool(self._job_task and not self._job_task.done())

    async def start_job(self, src: int, dest: int, notify, resume: bool = True, start_id: int = 1) -> dict:
        if not self.app:
            raise RuntimeError("Userbot login nahi hai")
        if self.job_running:
            raise RuntimeError("Ek index job pehle se chal raha hai (/indexstop se roko)")

        doc = await self.job_status(src) if resume else None
        same_route = bool(doc and doc.get("dest") == dest)
        if same_route and doc.get("version") == INDEX_VERSION and doc.get("status") in ("stopped", "error", "running", "partial", "rate_wait") and start_id == 1:
            job = doc
            delay = float(job.get("retry_at", 0)) - time.time()
            if delay > 0:
                raise RuntimeError(f"Telegram rate limit active. Wait {int(delay) + 1}s, then /indexall.")
        else:
            top = 0
            async for m in bounded_messages(self.app.get_chat_history(src, limit=1)):
                top = m.id
            lower = max(1, start_id)
            if same_route and doc.get("version") == INDEX_VERSION and doc.get("status") == "done" and start_id == 1:
                lower = max(lower, int(doc.get("last_id", 0)) + 1)
            job = {
                "_id": f"job:{src}", "version": INDEX_VERSION, "src": src, "dest": dest,
                "next_id": lower, "last_id": top, "total_media": 0,
                "copied": 0, "dup": 0, "skipped": 0, "protected": 0,
                "failed": 0, "failed_ids": [], "scanned": 0,
                "video_copied": 0, "photo_copied": 0, "pdf_copied": 0,
            }
            # A previous video-only run has no destination ledger. Preserve its known
            # scanned video range while rescanning for previously unsupported media.
            if (same_route and doc.get("version") != INDEX_VERSION and start_id == 1
                    and doc.get("copied", 0) > 0 and not doc.get("failed", 0)):
                job["legacy_video"] = {
                    "last_id": int(doc.get("last_id", 0)),
                    "lower": 1 if doc.get("status") == "done" else int(doc.get("next_id", 1)),
                    "video_done": bool(doc.get("video_done")),
                    "doc_done": bool(doc.get("doc_done")),
                    "video_offset_id": int(doc.get("video_offset_id", 0)),
                    "doc_offset_id": int(doc.get("doc_offset_id", 0)),
                }
            try:
                counts = await asyncio.wait_for(asyncio.gather(*(
                    self.app.search_messages_count(src, filter=f)
                    for f in (enums.MessagesFilter.VIDEO, enums.MessagesFilter.PHOTO, enums.MessagesFilter.DOCUMENT)
                )), timeout=COUNT_TIMEOUT)
                # Full-history total is an estimate; incremental runs have no accurate total.
                if lower == 1:
                    job["total_media"] = sum(int(n or 0) for n in counts)
            except Exception:
                pass
        job["status"] = "running"
        job["error"] = None
        job["retry_at"] = 0
        job.setdefault("failed_ids", [])
        job["activity"] = "Starting scan"
        job["activity_at"] = time.time()
        self.job = job
        self._job_stop = False
        await asyncio.wait_for(_col.replace_one({"_id": job["_id"]}, job, upsert=True), timeout=DB_TIMEOUT)
        self._job_task = asyncio.create_task(self._run_job(job, notify))
        return job

    async def stop_job(self) -> bool:
        if not self.job_running:
            return False
        self._job_stop = True
        return True

    async def _save_job(self, job):
        await asyncio.wait_for(
            _col.update_one({"_id": job["_id"]}, {"$set": {k: v for k, v in job.items() if k != "_id"}}, upsert=True),
            timeout=DB_TIMEOUT,
        )

    @staticmethod
    def _legacy_video_seen(job, m, phase, kind):
        previous = job.get("legacy_video")
        if kind != "video" or not previous or phase not in ("video", "doc"):
            return False
        if not previous["lower"] <= m.id <= previous["last_id"]:
            return False
        offset = previous.get(f"{phase}_offset_id", 0)
        return previous.get(f"{phase}_done", False) or bool(offset and m.id >= offset)

    @staticmethod
    def _set_activity(job, activity, current_id=None):
        job["activity"] = activity
        job["current_id"] = current_id
        job["activity_at"] = time.time()

    async def _process_item(self, job, m, dest):
        kind = self.media_kind(m)
        if not kind:
            return "skipped"
        self._set_activity(job, f"Copying {kind}", m.id)
        try:
            result = await self._copy_one(m, dest)
        except IndexRateLimited:
            raise
        except Exception as e:
            logger.warning("AutoIndex item %s failed: %s", m.id, type(e).__name__)
            result = "failed"
        if result == "copied":
            job[f"{kind}_copied"] += 1
        return result

    async def _run_job(self, job: dict, notify) -> None:
        app, src, dest = self.app, job["src"], job["dest"]
        last_update = 0.0
        phases = (
            ("video", enums.MessagesFilter.VIDEO),
            ("photo", enums.MessagesFilter.PHOTO),
            ("doc", enums.MessagesFilter.DOCUMENT),
        )
        try:
            # Retry unresolved items from the previous invocation once. Other media
            # are scanned even when one particular copy could not be completed.
            for mid in list(job["failed_ids"]):
                if self._job_stop:
                    break
                self._set_activity(job, "Retrying failed item", mid)
                try:
                    m = await asyncio.wait_for(app.get_messages(src, mid), timeout=SCAN_TIMEOUT)
                    result = await self._process_item(job, m, dest)
                except IndexRateLimited:
                    raise
                except Exception as e:
                    logger.warning("AutoIndex retry %s failed: %s", mid, type(e).__name__)
                    result = "failed"
                if result != "failed":
                    job["failed_ids"].remove(mid)
                    job["failed"] = len(job["failed_ids"])
                    job[result] += 1
                    await self._save_job(job)
                await asyncio.sleep(0.25)
            for phase, media_filter in phases:
                if self._job_stop:
                    break
                offset_key, done_key = f"{phase}_offset_id", f"{phase}_done"
                if job.get(done_key):
                    continue
                self._set_activity(job, f"Scanning {phase} messages")
                before = int(job.get(offset_key, 0) or 0)
                async for m in bounded_messages(app.search_messages(src, filter=media_filter)):
                    if self._job_stop:
                        break
                    if m.id > job["last_id"] or (before and m.id >= before):
                        continue
                    if m.id < job["next_id"]:
                        break
                    kind = self.media_kind(m)
                    is_document = bool(getattr(m, "document", None))
                    # Native photos/videos have dedicated phases; documents use doc phase.
                    belongs = (phase == "doc" and is_document) or (phase != "doc" and not is_document and kind == phase)
                    if not kind or not belongs:
                        result = "skipped"
                    elif self._legacy_video_seen(job, m, phase, kind):
                        result = "dup"
                    else:
                        result = await self._process_item(job, m, dest)
                        await asyncio.sleep(0.25)
                    if result == "failed":
                        if m.id not in job["failed_ids"]:
                            job["failed_ids"].append(m.id)
                        job["failed"] = len(job["failed_ids"])
                    else:
                        job[result] += 1
                    job["scanned"] += 1
                    job[offset_key] = m.id
                    self._set_activity(job, f"Scanning {phase} messages", m.id)
                    await self._save_job(job)
                    now = time.monotonic()
                    if now - last_update >= 4:
                        await safe_notify(notify, job)
                        last_update = now
                if not self._job_stop:
                    job[done_key] = True
                    await self._save_job(job)
            if self._job_stop:
                job["status"] = "stopped"
            elif job["failed_ids"]:
                job["status"] = "partial"
                job["error"] = "Some items could not be copied. Run /indexall to retry only failed items."
            else:
                job["status"] = "done"
                job["next_id"] = job["last_id"] + 1
        except IndexRateLimited as e:
            job["status"], job["error"] = "rate_wait", str(e)
            job["retry_at"] = e.retry_at
        except asyncio.TimeoutError:
            job["status"], job["error"] = "error", "Telegram or MongoDB timed out. Resume with /indexall."
        except Exception as e:
            logger.exception("AutoIndex job interrupted")
            job["status"], job["error"] = "error", str(e)
        self._set_activity(job, job["status"], job.get("current_id"))
        try:
            await self._save_job(job)
        except Exception:
            logger.exception("AutoIndex final checkpoint could not be saved")
        await safe_notify(notify, job, True)

    async def auto_resume_jobs(self, bot_client=None) -> None:
        """Restart ke baad koi bhi interrupted (status='running') index job automatically resume karo."""
        for _ in range(15):
            if self.running:
                break
            await asyncio.sleep(2)
        if not self.running:
            logger.info("AutoIndex auto-resume skipped: userbot not connected.")
            return
        if self.job_running:
            return
        doc = await _col.find_one({"_id": {"$regex": r"^job:"}, "status": "running"})
        if not doc:
            return
        if doc.get("version") != INDEX_VERSION:
            # Do not silently broaden an interrupted video-only job on deployment.
            doc["status"] = "stopped"
            self.job = doc
            await _col.update_one({"_id": doc["_id"]}, {"$set": {"status": "stopped"}})
            logger.info("Legacy index job paused. Run /indexall to opt into video/photo/PDF.")
            return
        src = int(doc["src"])
        dest = int(doc["dest"])
        logger.info("AutoIndex: auto-resuming interrupted job %s -> %s (scanned=%s, copied=%s)",
                    src, dest, doc.get("scanned", 0), doc.get("copied", 0))
        if not self.enabled:
            await self.set_enabled(True)
        await self.add_route(src, dest, all_media=True)

        from info import LOG_CHANNEL

        async def _notify(job, final):
            if final and bot_client and LOG_CHANNEL:
                try:
                    await _send_bot2_log(
                        bot_client, LOG_CHANNEL,
                        f"🔁 <b>AutoIndex Resumed Job Finished</b>\n\n"
                        f"Status: <code>{job.get('status')}</code>\n"
                        f"Source: <code>{job.get('src')}</code> → Dest: <code>{job.get('dest')}</code>\n"
                        f"Scanned: <code>{job.get('scanned', 0)}</code> | "
                        f"Copied: <code>{job.get('copied', 0)}</code> | "
                        f"Dup: <code>{job.get('dup', 0)}</code> | "
                        f"Failed: <code>{job.get('failed', 0)}</code>",
                    )
                except Exception:
                    pass

        try:
            await self.start_job(src, dest, _notify, resume=True)
            if bot_client and LOG_CHANNEL:
                try:
                    await _send_bot2_log(
                        bot_client, LOG_CHANNEL,
                        f"🔁 <b>AutoIndex Auto-Resumed After Restart!</b>\n\n"
                        f"Source: <code>{src}</code> → Dest: <code>{dest}</code>\n"
                        f"Continuing from Scanned: <code>{doc.get('scanned', 0)}</code>, "
                        f"Copied: <code>{doc.get('copied', 0)}</code>",
                    )
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"AutoIndex auto-resume failed for {src}: {e}")



async def _send_bot2_log(bot_client, chat_id, text: str) -> None:
    """Send AutoIndex logger message via Bot 2 (INDEXER_BOT_TOKEN) when set."""
    import os
    import aiohttp
    token = os.environ.get("INDEXER_BOT_TOKEN", "").strip()
    if token and chat_id:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as sess:
                async with sess.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
                ) as resp:
                    if resp.status < 400:
                        return
        except Exception as e:
            logger.warning("Bot 2 logger send failed: %s", e)
    if bot_client and chat_id:
        try:
            await bot_client.send_message(chat_id, text)
        except Exception:
            pass

autoindex = AutoIndex()


