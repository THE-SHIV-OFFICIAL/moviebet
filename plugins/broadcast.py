import datetime
import time
import os
import asyncio
import logging
from collections import Counter

from pyrogram.errors import InputUserDeactivated, FloodWait, UserIsBlocked, PeerIdInvalid
from pyrogram.errors.exceptions.bad_request_400 import MessageTooLong
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from pyrogram import Client, filters

from database.users_chats_db import db
from database.config_db import mdb
from info import ADMINS, GRP_LNK, LOG_CHANNEL

logger = logging.getLogger("broadcast")

_bc_col = mdb.db["broadcast_state"]
_BC_ID = "active"

_bc_lock = asyncio.Lock()
_bc_task = None
_bc_stop = False

_SEND_DELAY = 0.05       # gentle pacing to avoid Telegram flood bans
_PROGRESS_INTERVAL = 5.0 # edit progress message max once every 5s
_SAVE_EVERY = 25         # persist progress checkpoint every N recipients
_MAX_RETRIES = 3         # cap FloodWait retries (no infinite recursion)


def _build_markup():
    """Return reply markup only if GRP_LNK is a valid http(s) URL."""
    link = (GRP_LNK or "").strip()
    if link.startswith(("https://", "http://")):
        return InlineKeyboardMarkup([[InlineKeyboardButton("🔍 Search Here", url=link)]])
    return None


def _bar(done: int, total: int, width: int = 20) -> tuple[str, float]:
    pct = (done / total * 100.0) if total > 0 else 100.0
    filled = int(max(0, min(width, (done / total) * width))) if total > 0 else width
    return "█" * filled + "░" * (width - filled), pct


async def _save_state(state: dict):
    try:
        data = {k: v for k, v in state.items() if k != "_id"}
        await _bc_col.update_one({"_id": _BC_ID}, {"$set": data}, upsert=True)
    except Exception as e:
        logger.warning("Failed to save broadcast state: %s", e)


async def _fetch_all_ids(collection) -> list[int]:
    """Load only integer IDs into memory so MongoDB cursors never time out mid-broadcast."""
    docs = await collection.find({}, {"id": 1, "_id": 0}).to_list(length=None)
    ids = []
    for d in docs:
        try:
            ids.append(int(d["id"]))
        except (KeyError, TypeError, ValueError):
            continue
    return ids


async def _send_user_copy(user_id: int, message, reply_markup=None):
    """Iterative FloodWait-safe send (no recursion, real error reporting)."""
    last_err = ""
    for _attempt in range(_MAX_RETRIES):
        try:
            await message.copy(chat_id=user_id, reply_markup=reply_markup)
            return True, "Success", ""
        except FloodWait as e:
            wait = min(int(getattr(e, "value", 5)) + 1, 60)
            logger.warning("Broadcast FloodWait %ss on user %s", wait, user_id)
            await asyncio.sleep(wait)
        except InputUserDeactivated:
            try:
                await db.delete_user(int(user_id))
            except Exception:
                pass
            return False, "Deleted", ""
        except UserIsBlocked:
            return False, "Blocked", ""
        except PeerIdInvalid:
            try:
                await db.delete_user(int(user_id))
            except Exception:
                pass
            return False, "Error", "PeerIdInvalid"
        except Exception as e:
            last_err = type(e).__name__
            logger.warning("Broadcast user %s failed (%s): %s", user_id, last_err, e)
            return False, "Error", last_err
    return False, "Error", last_err or "FloodWaitExhausted"


async def _send_group_copy(chat_id: int, message):
    """Iterative FloodWait-safe group send (no recursion)."""
    for _attempt in range(_MAX_RETRIES):
        try:
            await message.copy(chat_id=chat_id)
            return True, "Success", ""
        except FloodWait as e:
            wait = min(int(getattr(e, "value", 5)) + 1, 60)
            logger.warning("Broadcast FloodWait %ss on group %s", wait, chat_id)
            await asyncio.sleep(wait)
        except Exception as e:
            err_name = type(e).__name__
            logger.warning("Broadcast group %s failed (%s): %s", chat_id, err_name, e)
            try:
                await db.delete_chat(int(chat_id))
            except Exception:
                pass
            return False, "deleted", f"{err_name}: {e}\n"
    return False, "Error", "FloodWaitExhausted\n"


async def _run_broadcast(bot, state: dict, b_msg, sts=None):
    global _bc_stop
    _bc_stop = False

    notify_chat = int(state["admin_chat_id"])
    btn = _build_markup()
    err_counter = Counter(state.get("err_counts") or {})
    start_ts = float(state.get("started_at") or time.time())
    last_edit = 0.0

    async def update_progress(label: str, done: int, total: int):
        nonlocal last_edit
        if sts is None:
            return
        now = time.monotonic()
        if done < total and (now - last_edit) < _PROGRESS_INTERVAL:
            return
        last_edit = now
        bar, pct = _bar(done, total)
        text = (
            f"📡 **{label} Broadcast In Progress**\n\n"
            f"`[{bar}] {pct:.1f}%`\n\n"
            f"**Completed:** `{done}/{total}`\n"
            f"_(Stop anytime with /bc_stop)_"
        )
        try:
            await sts.edit(text)
        except FloodWait as e:
            await asyncio.sleep(min(int(e.value) + 1, 30))
        except Exception:
            pass

    async with _bc_lock:
        try:
            # 1. Users phase
            if state.get("phase", "users") == "users":
                user_ids = await _fetch_all_ids(db.col)
                total_users = len(user_ids)
                state["total_users"] = total_users
                idx = int(state.get("user_index", 0))
                if idx > 0:
                    logger.info("Resuming user broadcast from %s/%s", idx, total_users)

                while idx < total_users:
                    if _bc_stop:
                        state["status"] = "stopped"
                        state["user_index"] = idx
                        state["err_counts"] = dict(err_counter)
                        await _save_state(state)
                        break

                    uid = user_ids[idx]
                    ok, reason, err_name = await _send_user_copy(uid, b_msg, reply_markup=btn)
                    if ok:
                        state["u_success"] = state.get("u_success", 0) + 1
                    elif reason == "Blocked":
                        state["u_blocked"] = state.get("u_blocked", 0) + 1
                    elif reason == "Deleted":
                        state["u_deleted"] = state.get("u_deleted", 0) + 1
                    else:
                        state["u_failed"] = state.get("u_failed", 0) + 1
                        if err_name:
                            err_counter[err_name] += 1

                    idx += 1
                    state["user_index"] = idx

                    if idx % _SAVE_EVERY == 0 or idx == total_users:
                        state["err_counts"] = dict(err_counter)
                        await _save_state(state)
                    await update_progress("User", idx, total_users)
                    await asyncio.sleep(_SEND_DELAY)

                if not _bc_stop:
                    state["phase"] = "groups"
                    await _save_state(state)

            # 2. Groups phase
            if not _bc_stop and state.get("phase") == "groups":
                group_ids = await _fetch_all_ids(db.grp)
                total_groups = len(group_ids)
                state["total_groups"] = total_groups
                gidx = int(state.get("group_index", 0))
                if gidx > 0:
                    logger.info("Resuming group broadcast from %s/%s", gidx, total_groups)

                while gidx < total_groups:
                    if _bc_stop:
                        state["status"] = "stopped"
                        state["group_index"] = gidx
                        await _save_state(state)
                        break

                    cid = group_ids[gidx]
                    ok, reason, _ = await _send_group_copy(cid, b_msg)
                    if ok:
                        state["g_success"] = state.get("g_success", 0) + 1
                    elif reason == "deleted":
                        state["g_deleted"] = state.get("g_deleted", 0) + 1
                        try:
                            await bot.leave_chat(cid)
                        except Exception:
                            pass
                    gidx += 1
                    state["group_index"] = gidx

                    if gidx % _SAVE_EVERY == 0 or gidx == total_groups:
                        await _save_state(state)
                    await update_progress("Group", gidx, total_groups)
                    await asyncio.sleep(_SEND_DELAY)

            if not _bc_stop:
                state["status"] = "done"
            state["err_counts"] = dict(err_counter)
            await _save_state(state)

            time_taken = datetime.timedelta(seconds=max(0, int(time.time() - start_ts)))
            if sts:
                try:
                    await sts.delete()
                except Exception:
                    pass

            top_errs = ""
            if err_counter:
                summary = ", ".join(f"{k}: {v}" for k, v in err_counter.most_common(5))
                top_errs = f"\n\n⚠️ **Top Errors:** `{summary}`"

            head = "⏹ **Broadcast Stopped**" if state["status"] == "stopped" else "✅ **Broadcast Completed Successfully!**"
            await bot.send_message(
                notify_chat,
                f"{head}\n\n"
                f"⏱ **Time Taken:** `{time_taken}`\n\n"
                f"👤 **USER STATS:**\n"
                f"┣ 📊 **Total Users:** `{state.get('total_users', 0)}`\n"
                f"┣ ✅ **Success:** `{state.get('u_success', 0)}`\n"
                f"┣ 🚫 **Blocked:** `{state.get('u_blocked', 0)}`\n"
                f"┣ 🗑 **Deleted:** `{state.get('u_deleted', 0)}`\n"
                f"┗ ❌ **Failed:** `{state.get('u_failed', 0)}`\n\n"
                f"👥 **GROUP STATS:**\n"
                f"┣ 📊 **Total Groups:** `{state.get('total_groups', 0)}`\n"
                f"┣ ✅ **Success:** `{state.get('g_success', 0)}`\n"
                f"┗ 🗑 **Removed/Failed:** `{state.get('g_deleted', 0)}`"
                f"{top_errs}",
            )
        except Exception as e:
            logger.exception("Broadcast crashed: %s", e)
            state["status"] = "error"
            state["error"] = str(e)
            await _save_state(state)
            try:
                await bot.send_message(notify_chat, f"❌ **Broadcast error:** `{e}`")
            except Exception:
                pass


@Client.on_message(filters.command("broadcast") & filters.user(ADMINS))
async def broadcast(bot, message):
    global _bc_task
    b_msg = message.reply_to_message
    if not b_msg:
        return await message.reply_text("⚠️ **Error:** Please reply to a message to broadcast it.")

    if _bc_lock.locked():
        return await message.reply_text("⏳ **A broadcast is already running.** Use `/bc_stop` to stop it.")

    sts = await message.reply_text("⏳ **Preparing Broadcast for Users & Groups...**")
    total_users = await db.total_users_count()
    total_groups = await db.total_chat_count()

    if total_users == 0 and total_groups == 0:
        return await sts.edit("❌ **No users or groups found in the database.**")

    state = {
        "_id": _BC_ID,
        "status": "running",
        "phase": "users",
        "admin_chat_id": message.chat.id,
        "src_chat_id": b_msg.chat.id,
        "src_msg_id": b_msg.id,
        "started_at": time.time(),
        "total_users": total_users,
        "total_groups": total_groups,
        "user_index": 0,
        "group_index": 0,
        "u_success": 0,
        "u_blocked": 0,
        "u_deleted": 0,
        "u_failed": 0,
        "g_success": 0,
        "g_deleted": 0,
        "err_counts": {},
    }
    await _save_state(state)
    _bc_task = asyncio.create_task(_run_broadcast(bot, state, b_msg, sts))


@Client.on_message(filters.command(["bc_stop", "stopbroadcast"]) & filters.user(ADMINS))
async def bc_stop_cmd(bot, message):
    global _bc_stop
    if not _bc_lock.locked():
        await _bc_col.update_one({"_id": _BC_ID}, {"$set": {"status": "stopped"}}, upsert=True)
        return await message.reply_text("ℹ️ No broadcast is currently running.")
    _bc_stop = True
    await message.reply_text("⏹ **Stopping broadcast after current message...**")


@Client.on_message(filters.command("bc_status") & filters.user(ADMINS))
async def bc_status_cmd(bot, message):
    doc = await _bc_col.find_one({"_id": _BC_ID})
    if not doc:
        return await message.reply_text("ℹ️ No broadcast history found.")
    await message.reply_text(
        f"📡 **Broadcast Status:** `{doc.get('status')}`\n"
        f"Phase: `{doc.get('phase')}`\n"
        f"Users: `{doc.get('user_index', 0)}/{doc.get('total_users', 0)}` (✅ {doc.get('u_success', 0)}, ❌ {doc.get('u_failed', 0)})\n"
        f"Groups: `{doc.get('group_index', 0)}/{doc.get('total_groups', 0)}` (✅ {doc.get('g_success', 0)})"
    )


async def resume_broadcast_if_needed(bot):
    """Auto-resume an interrupted broadcast right after bot restart."""
    global _bc_task
    if _bc_lock.locked():
        return
    doc = await _bc_col.find_one({"_id": _BC_ID})
    if not doc or doc.get("status") != "running":
        return
    try:
        src_chat = int(doc["src_chat_id"])
        src_msg_id = int(doc["src_msg_id"])
        b_msg = await bot.get_messages(src_chat, src_msg_id)
        if not b_msg or getattr(b_msg, "empty", False):
            doc["status"] = "error"
            doc["error"] = "Source message deleted before resume"
            await _save_state(doc)
            return
        admin_chat = int(doc["admin_chat_id"])
        sts = None
        try:
            sts = await bot.send_message(
                admin_chat,
                f"🔁 **Auto-Resuming Broadcast after restart...**\n"
                f"Users: `{doc.get('user_index', 0)}/{doc.get('total_users', 0)}` | "
                f"Groups: `{doc.get('group_index', 0)}/{doc.get('total_groups', 0)}`",
            )
        except Exception:
            pass
        logger.info("Auto-resuming broadcast from user_index=%s, group_index=%s",
                    doc.get("user_index", 0), doc.get("group_index", 0))
        _bc_task = asyncio.create_task(_run_broadcast(bot, doc, b_msg, sts))
    except Exception as e:
        logger.warning("Failed to auto-resume broadcast: %s", e)


@Client.on_message(filters.command("clear_junk") & filters.user(ADMINS))
async def remove_junkuser__db(bot, message):
    user_ids = await _fetch_all_ids(db.col)
    total_users = len(user_ids)
    sts = await message.reply_text("⏳ **Scanning for junk users...**")
    if total_users == 0:
        return await sts.edit("❌ **No users found in the database.**")

    start_time = time.time()
    last_edit = 0.0
    blocked = deleted = failed = done = 0

    for uid in user_ids:
        ok, sh = await clear_junk(uid, message)
        if not ok:
            if sh == "Blocked":
                blocked += 1
            elif sh == "Deleted":
                deleted += 1
            elif sh == "Error":
                failed += 1
        done += 1
        now = time.monotonic()
        if done == total_users or (now - last_edit) >= _PROGRESS_INTERVAL:
            last_edit = now
            bar, pct = _bar(done, total_users)
            try:
                await sts.edit(
                    f"🧹 **Clearing Junk Users**\n\n"
                    f"`[{bar}] {pct:.1f}%`\n\n"
                    f"**Total Users:** `{total_users}`\n"
                    f"**Checked:** `{done}`\n"
                    f"**Blocked Found:** `{blocked}`\n"
                    f"**Deleted Found:** `{deleted}`"
                )
            except FloodWait as e:
                await asyncio.sleep(min(int(e.value) + 1, 30))
            except Exception:
                pass
        await asyncio.sleep(_SEND_DELAY)

    time_taken = datetime.timedelta(seconds=int(time.time() - start_time))
    await sts.delete()
    await bot.send_message(
        message.chat.id,
        f"✅ **Junk Clearing Completed**\n\n"
        f"⏱ **Time Taken:** `{time_taken}`\n\n"
        f"📊 **Total Users:** `{total_users}`\n"
        f"✅ **Checked:** `{done}`\n"
        f"🚫 **Removed Blocked:** `{blocked}`\n"
        f"🗑 **Removed Deleted:** `{deleted}`"
    )


@Client.on_message(filters.command(["junk_group", "clear_junk_group"]) & filters.user(ADMINS))
async def junk_clear_group(bot, message):
    group_ids = await _fetch_all_ids(db.grp)
    total_groups = len(group_ids)
    sts = await message.reply_text("⏳ **Scanning for junk groups...**")
    if total_groups == 0:
        return await sts.edit("❌ **No groups found in the database.**")

    start_time = time.time()
    last_edit = 0.0
    done = deleted = 0
    failed_reasons = ""

    for chat_id in group_ids:
        ok, sh, ex = await junk_group_helper(chat_id, message)
        if not ok and sh == "deleted":
            deleted += 1
            failed_reasons += f"ID {chat_id}: {ex}"
            try:
                await bot.leave_chat(chat_id)
            except Exception:
                pass
        done += 1
        now = time.monotonic()
        if done == total_groups or (now - last_edit) >= _PROGRESS_INTERVAL:
            last_edit = now
            bar, pct = _bar(done, total_groups)
            try:
                await sts.edit(
                    f"🧹 **Clearing Junk Groups**\n\n"
                    f"`[{bar}] {pct:.1f}%`\n\n"
                    f"**Total Groups:** `{total_groups}`\n"
                    f"**Checked:** `{done}`\n"
                    f"**Removed:** `{deleted}`"
                )
            except FloodWait as e:
                await asyncio.sleep(min(int(e.value) + 1, 30))
            except Exception:
                pass
        await asyncio.sleep(_SEND_DELAY)

    time_taken = datetime.timedelta(seconds=int(time.time() - start_time))
    await sts.delete()
    final_text = (
        f"✅ **Group Junk Clearing Completed**\n\n"
        f"⏱ **Time Taken:** `{time_taken}`\n\n"
        f"📊 **Total Groups:** `{total_groups}`\n"
        f"✅ **Checked:** `{done}`\n"
        f"🗑 **Removed:** `{deleted}`"
    )
    if failed_reasons:
        try:
            await bot.send_message(message.chat.id, f"{final_text}\n\n**Failure Reasons (Preview):**\n`{failed_reasons[:1000]}`")
        except MessageTooLong:
            with open("junk_groups.txt", "w+", encoding="utf-8") as outfile:
                outfile.write(failed_reasons)
            await message.reply_document("junk_groups.txt", caption=final_text)
            os.remove("junk_groups.txt")
    else:
        await bot.send_message(message.chat.id, final_text)


# ================== HELPER FUNCTIONS (kept for backwards compatibility) ==================

async def broadcast_messages_group(chat_id, message):
    return await _send_group_copy(chat_id, message)


async def junk_group_helper(chat_id, message):
    for _ in range(_MAX_RETRIES):
        try:
            kk = await message.copy(chat_id=chat_id)
            await kk.delete(True)
            return True, "Success", "None"
        except FloodWait as e:
            await asyncio.sleep(min(int(e.value) + 1, 60))
        except Exception as e:
            try:
                await db.delete_chat(int(chat_id))
            except Exception:
                pass
            return False, "deleted", f"{e}\n"
    return False, "Error", "FloodWaitExhausted\n"


async def clear_junk(user_id, message):
    for _ in range(_MAX_RETRIES):
        try:
            key = await message.copy(chat_id=user_id)
            await key.delete(True)
            return True, "Success"
        except FloodWait as e:
            await asyncio.sleep(min(int(e.value) + 1, 60))
        except InputUserDeactivated:
            await db.delete_user(int(user_id))
            return False, "Deleted"
        except UserIsBlocked:
            return False, "Blocked"
        except PeerIdInvalid:
            await db.delete_user(int(user_id))
            return False, "Error"
        except Exception:
            return False, "Error"
    return False, "Error"


async def broadcast_messages(user_id, message, reply_markup=None):
    ok, reason, _ = await _send_user_copy(user_id, message, reply_markup=reply_markup)
    return ok, reason
