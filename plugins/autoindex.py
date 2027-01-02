"""Admin/Owner commands for the Userbot AutoIndex feature.

/login          - phone number se userbot account login (OTP + 2FA supported)
/setsession     - ready-made Pyrogram string session set karo
/logout         - userbot session hatao
/cancel         - chalu login process cancel karo
/autoindex      - status dekho   |  /autoindex on  |  /autoindex off
/addindex       - /addindex <source_channel> <destination_channel>
/delindex       - /delindex <source_channel>
/listindex      - saare routes dekho
/indexall       - /indexall <source_channel> [destination] [start_id|fresh]
/indexstatus    - chalte hue full-index ka progress
/indexstop      - full-index rok do (baad me /indexall se wahi se resume hota hai)
/apidedupe      - API me pehle se pade duplicate hatao
/apienrich      - purane movies ko TMDB poster/name/year/id do
"""
import asyncio
import logging
from html import escape
import re

from pyrogram import Client, filters, enums
from pyrogram.errors import (
    FloodWait,
    PasswordHashInvalid,
    PhoneCodeExpired,
    PhoneCodeInvalid,
    PhoneNumberInvalid,
    SessionPasswordNeeded,
)

from info import API_ID, API_HASH, ADMINS, CHANNELS
from util.autoindex import autoindex

logger = logging.getLogger(__name__)

PM_ADMIN = filters.private & filters.user(ADMINS)

# uid -> {"step": "phone"|"code"|"password", "client": Client, "phone": str, "hash": str}
LOGIN_STATE: dict = {}


def _parse_ref(ref: str):
    ref = ref.strip()
    if re.fullmatch(r"-?\d+", ref):
        return int(ref)
    ref = re.sub(r"^(https?://)?(t\.me|telegram\.me)/", "", ref).lstrip("@")
    return ref


async def _safe_delete(message):
    try:
        await message.delete()
    except Exception:
        pass


async def _drop_login(uid: int):
    st = LOGIN_STATE.pop(uid, None)
    if st and st.get("client"):
        try:
            await st["client"].disconnect()
        except Exception:
            pass


# --------------------------------------------------------------------- status
def _status_text() -> str:
    ai = autoindex
    if ai.running and ai.me:
        acc = f"✅ <b>{ai.me.first_name}</b> (<code>{ai.me.id}</code>)"
    else:
        acc = "❌ Login nahi hai (/login ya /setsession use karo)"
    state = "🟢 ON" if ai.enabled else "🔴 OFF"
    lines = [
        "<b>⚡ ᴀᴜᴛᴏ ɪɴᴅᴇx (ᴜsᴇʀʙᴏᴛ)</b>\n",
        f"👤 Userbot : {acc}",
        f"🔁 Status  : {state}",
        f"📦 Routes  : <code>{len(ai.routes)}</code>",
        "📁 /indexall: Video • Photo • PDF",
        f"✅ Copied  : <code>{ai.stats['copied']}</code>   ❌ Failed : <code>{ai.stats['failed']}</code>",
        "",
        "<b>Commands</b>",
        "/login - phone se userbot login",
        "/setsession <code>&lt;string&gt;</code> - string session set karo",
        "/logout - userbot session hatao",
        "/addindex <code>&lt;source&gt; &lt;destination&gt;</code>",
        "/delindex <code>&lt;source&gt;</code>",
        "/listindex - saare routes",
        "/indexall <code>&lt;source&gt; [destination] [start_id]</code>",
        "/indexstatus  /indexstop",
        "/autoindex <code>on|off</code>",
    ]
    return "\n".join(lines)


@Client.on_message(filters.command("autoindex") & PM_ADMIN)
async def autoindex_cmd(client, message):
    if len(message.command) > 1:
        arg = message.command[1].lower()
        if arg in ("on", "off"):
            await autoindex.set_enabled(arg == "on")
        else:
            return await message.reply_text("Usage: <code>/autoindex on</code> ya <code>/autoindex off</code>", parse_mode=enums.ParseMode.HTML)
    await message.reply_text(_status_text(), parse_mode=enums.ParseMode.HTML, disable_web_page_preview=True)


# ---------------------------------------------------------------------- routes
@Client.on_message(filters.command("addindex") & PM_ADMIN)
async def addindex_cmd(client, message):
    if len(message.command) != 3:
        return await message.reply_text(
            "Usage: <code>/addindex &lt;source_channel&gt; &lt;destination_channel&gt;</code>\n\n"
            "Example: <code>/addindex -1001234567890 -1009876543210</code>\n"
            "(ID ya @username dono chalega)",
            parse_mode=enums.ParseMode.HTML,
        )
    if not autoindex.running:
        return await message.reply_text("❌ Pehle userbot login karo: /login ya /setsession")

    src_ref, dst_ref = _parse_ref(message.command[1]), _parse_ref(message.command[2])
    try:
        src = await autoindex.resolve_chat(src_ref)
    except Exception as e:
        return await message.reply_text(f"❌ Source channel nahi mila: <code>{e}</code>\nUserbot account us channel/group me hona chahiye.", parse_mode=enums.ParseMode.HTML)
    try:
        dst = await autoindex.resolve_chat(dst_ref)
    except Exception as e:
        return await message.reply_text(f"❌ Destination channel nahi mila: <code>{e}</code>\nUserbot aur Bot dono destination me admin hone chahiye.", parse_mode=enums.ParseMode.HTML)

    if src.id == dst.id:
        return await message.reply_text("❌ Source aur destination same nahi ho sakte.")

    await autoindex.add_route(src.id, dst.id)
    await message.reply_text(
        f"✅ <b>Route added</b>\n\n"
        f"📥 Source : <b>{src.title}</b> (<code>{src.id}</code>)\n"
        f"📤 Destination : <b>{dst.title}</b> (<code>{dst.id}</code>)\n\n"
        f"Ab source me aane wali video files apne aap destination me transfer hokar DB & API me index ho jayengi.",
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(filters.command("delindex") & PM_ADMIN)
async def delindex_cmd(client, message):
    if len(message.command) != 2:
        return await message.reply_text("Usage: <code>/delindex &lt;source_channel_id&gt;</code>", parse_mode=enums.ParseMode.HTML)
    ref = _parse_ref(message.command[1])
    src_id = ref
    if not isinstance(ref, int):
        if not autoindex.running:
            return await message.reply_text("❌ Username se hatane ke liye userbot login hona chahiye, ya numeric ID do.")
        try:
            src_id = (await autoindex.resolve_chat(ref)).id
        except Exception as e:
            return await message.reply_text(f"❌ Channel nahi mila: <code>{e}</code>", parse_mode=enums.ParseMode.HTML)
    if await autoindex.del_route(src_id):
        await message.reply_text(f"🗑 Route hata diya: <code>{src_id}</code>", parse_mode=enums.ParseMode.HTML)
    else:
        await message.reply_text("❌ Is source ka koi route nahi mila.")


@Client.on_message(filters.command("listindex") & PM_ADMIN)
async def listindex_cmd(client, message):
    if not autoindex.routes:
        return await message.reply_text("Koi route nahi hai. /addindex se add karo.")
    lines = ["<b>📦 AutoIndex Routes</b>\n"]
    for i, (s, d) in enumerate(autoindex.routes.items(), 1):
        lines.append(f"{i}. <code>{s}</code> ➜ <code>{d}</code>")
    await message.reply_text("\n".join(lines), parse_mode=enums.ParseMode.HTML)


# ------------------------------------------------------------- session / login
@Client.on_message(filters.command("setsession") & PM_ADMIN)
async def setsession_cmd(client, message):
    if len(message.command) != 2:
        return await message.reply_text("Usage: <code>/setsession &lt;pyrogram_string_session&gt;</code>", parse_mode=enums.ParseMode.HTML)
    session = message.command[1].strip()
    await _safe_delete(message)
    try:
        name = await autoindex.start(session)
    except Exception as e:
        return await client.send_message(message.chat.id, f"❌ Session invalid / login fail: <code>{e}</code>", parse_mode=enums.ParseMode.HTML)
    await client.send_message(
        message.chat.id,
        f"✅ Userbot login ho gaya: <b>{name}</b>\n\nAb /addindex ya /indexall se source ➜ destination set karo.",
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(filters.command("logout") & PM_ADMIN)
async def logout_cmd(client, message):
    await autoindex.logout()
    await message.reply_text("✅ Userbot logout ho gaya aur saved session hata diya gaya.")


@Client.on_message(filters.command("cancel") & PM_ADMIN)
async def cancel_cmd(client, message):
    if message.from_user.id in LOGIN_STATE:
        await _drop_login(message.from_user.id)
        await message.reply_text("❌ Login cancel kar diya.")


@Client.on_message(filters.command("login") & PM_ADMIN)
async def login_cmd(client, message):
    uid = message.from_user.id
    await _drop_login(uid)
    LOGIN_STATE[uid] = {"step": "phone", "client": None, "phone": None, "hash": None}
    await message.reply_text(
        "📱 <b>Userbot Login</b>\n\n"
        "Apna phone number country code ke sath bhejo.\n"
        "Example: <code>+919876543210</code>\n\n"
        "Cancel karne ke liye /cancel",
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(
    PM_ADMIN
    & filters.text
    & ~filters.command(["cancel", "login", "start", "help", "autoindex", "addindex", "delindex", "listindex", "setsession", "logout",
                        "indexall", "indexstatus", "indexstop", "apidedupe", "apienrich"]),
    group=-2,
)
async def login_flow(client, message):
    uid = message.from_user.id
    st = LOGIN_STATE.get(uid)
    if not st:
        return
    message.stop_propagation()
    text = message.text.strip()

    try:
        # ---- Step 1: phone number
        if st["step"] == "phone":
            phone = text.replace(" ", "")
            lc = Client(f"login_{uid}", api_id=API_ID, api_hash=API_HASH, in_memory=True)
            await lc.connect()
            try:
                sent = await lc.send_code(phone)
            except Exception:
                await lc.disconnect()
                raise
            st.update(step="code", client=lc, phone=phone, hash=sent.phone_code_hash)
            return await message.reply_text(
                "📨 Telegram ne aapko code bheja hai.\n\n"
                "Code <b>spaces ke sath</b> bhejo, jaise <code>1 2 3 4 5</code>\n"
                "(bina space ke bhejoge to Telegram code block kar sakta hai)",
                parse_mode=enums.ParseMode.HTML,
            )

        lc: Client = st["client"]

        # ---- Step 2: OTP code
        if st["step"] == "code":
            code = re.sub(r"\D", "", text)
            try:
                await lc.sign_in(st["phone"], st["hash"], code)
            except SessionPasswordNeeded:
                st["step"] = "password"
                return await message.reply_text("🔐 2-Step Verification ON hai. Apna password bhejo.")
            return await _finish_login(client, message, uid)

        # ---- Step 3: 2FA password
        if st["step"] == "password":
            await lc.check_password(text)
            await _safe_delete(message)
            return await _finish_login(client, message, uid)

    except PhoneNumberInvalid:
        await _drop_login(uid)
        await message.reply_text("❌ Phone number galat hai. /login se dubara try karo.")
    except PhoneCodeInvalid:
        await message.reply_text("❌ Code galat hai, dubara bhejo (ya /cancel).")
    except PhoneCodeExpired:
        await _drop_login(uid)
        await message.reply_text("❌ Code expire ho gaya. /login se dubara try karo.")
    except PasswordHashInvalid:
        await message.reply_text("❌ Password galat hai, dubara bhejo (ya /cancel).")
    except FloodWait as e:
        await _drop_login(uid)
        await message.reply_text(f"⏳ Telegram flood limit: {e.value} sec baad try karo.")
    except Exception as e:
        logger.exception("login flow error")
        await _drop_login(uid)
        await message.reply_text(f"❌ Login error: <code>{e}</code>", parse_mode=enums.ParseMode.HTML)


async def _finish_login(client, message, uid: int):
    st = LOGIN_STATE.get(uid)
    lc: Client = st["client"]
    session = await lc.export_session_string()
    await _drop_login(uid)
    name = await autoindex.start(session)
    await client.send_message(
        message.chat.id,
        f"✅ <b>Login successful!</b>\n\nUserbot account: <b>{name}</b>\n\n"
        f"Ab /addindex ya /indexall <code>&lt;source&gt; &lt;destination&gt;</code> se channels set karo.",
        parse_mode=enums.ParseMode.HTML,
    )


# ------------------------------------------------------------ full channel index
def _progress_bar(pct: int, width: int = 12) -> str:
    pct = max(0, min(100, pct))
    filled = int(round(width * pct / 100))
    return "▰" * filled + "▱" * (width - filled)


def _job_text(job: dict, final: bool = False) -> str:
    status = job.get("status")
    head = {
        "running": "⏳ <b>Indexing chal rahi hai...</b>",
        "done": "✅ <b>Indexing complete!</b>",
        "stopped": "⏹ <b>Indexing ruki</b> (/indexall se resume)",
        "error": "❌ <b>Indexing error</b> (/indexall se resume)",
        "partial": "⚠️ <b>Scan complete — failed files pending</b> (/indexall se retry)",
        "rate_wait": "⏱ <b>Telegram rate limit — paused</b>",
    }.get(status, "ℹ️")

    scanned = int(job.get("scanned", 0))
    total_media = int(job.get("total_media", 0))

    if status in ("done", "partial"):
        pct = 100
    elif total_media > 0:
        pct = min(99, int(scanned * 100 / total_media))
    else:
        low = int(job.get("next_id", 1))
        high = int(job.get("last_id", 0))
        span = max(1, high - low + 1)
        phases = ("video", "photo", "doc")
        progress = sum(
            1 if job.get(f"{phase}_done") else
            max(0, min(1, (high - int(job[f"{phase}_offset_id"]) + 1) / span))
            if job.get(f"{phase}_offset_id") else 0
            for phase in phases
        )
        pct = min(99, int(100 * progress / len(phases)))

    bar = _progress_bar(pct)
    count_line = (
        f"📊 Media Scanned : <code>{scanned:,} / {total_media:,}</code>"
        if total_media > 0
        else f"📊 Media Scanned : <code>{scanned:,}</code>"
    )

    return (
        f"{head}\n\n"
        f"<code>[{bar}] {pct}%</code>\n"
        f"{count_line}\n\n"
        f"📥 Source : <code>{job['src']}</code>\n"
        f"📤 Destination : <code>{job['dest']}</code>\n"
        f"✅ Copied & indexed : <code>{job['copied']}</code>\n"
        f"🎬 Video : <code>{job.get('video_copied', 0)}</code>\n"
        f"🖼 Photo : <code>{job.get('photo_copied', 0)}</code>\n"
        f"📄 PDF : <code>{job.get('pdf_copied', 0)}</code>\n"
        f"♻️ Duplicate skip : <code>{job['dup']}</code>\n"
        f"⏭ Unsupported skip : <code>{job['skipped']}</code>\n"
        f"🔒 Protected skip : <code>{job.get('protected', 0)}</code>\n"
        f"⚠️ Failed (retry pending) : <code>{job['failed']}</code>"
        + (f"\n🔎 Current : <code>{escape(str(job.get('activity')))}</code>"
           + (f" | ID: <code>{int(job['current_id'])}</code>" if job.get("current_id") else "")
           + f" ({max(0, int(time.time() - job.get('activity_at', time.time())))}s)"
           if job.get("activity") else "")
        + (f"\n⏳ Retry after : <code>{max(0, int(job['retry_at'] - time.time()) + 1)}s</code>" if job.get("retry_at") else "")
        + (f"\n\n<code>{escape(str(job.get('error')))}</code>" if job.get("error") else "")
    )


@Client.on_message(filters.command("indexall") & PM_ADMIN)
async def indexall_cmd(client, message):
    args = message.command[1:]
    if not args or len(args) > 3:
        return await message.reply_text(
            "Usage: <code>/indexall &lt;source&gt; [destination] [start_id|fresh]</code>\n\n"
            "Video, Photo aur PDF copy + index honge. Sirf authorized, forwardable content use karein.\n\n"
            "Examples:\n"
            "• <code>/indexall -1001164025429 -1003910381589</code>\n"
            "• <code>/indexall -1001164025429 -1003910381589 5000</code> (5000th message se start)\n"
            "• <code>/indexall -1001164025429 -1003910381589 fresh</code> (shuru se reset)",
            parse_mode=enums.ParseMode.HTML,
        )
    if not autoindex.running:
        return await message.reply_text("❌ Pehle userbot login karo: /login ya /setsession")

    resume = True
    start_id = 1
    dst_ref = None

    if len(args) == 2:
        if args[1].lower() == "fresh":
            resume = False
        elif args[1].isdigit() and int(args[1]) > 0:
            start_id = int(args[1])
        else:
            dst_ref = _parse_ref(args[1])
    elif len(args) == 3:
        dst_ref = _parse_ref(args[1])
        if args[2].lower() == "fresh":
            resume = False
        elif args[2].isdigit() and int(args[2]) > 0:
            start_id = int(args[2])
        else:
            return await message.reply_text("❌ Last argument positive message ID ya fresh hona chahiye.")

    try:
        src = await autoindex.resolve_chat(_parse_ref(args[0]))
        dst_ref = dst_ref or autoindex.routes.get(src.id) or (CHANNELS[0] if CHANNELS else None)
        if not dst_ref:
            return await message.reply_text("❌ Destination channel do ya /addindex se route set karo.")
        dst = await autoindex.resolve_chat(dst_ref)
    except Exception as e:
        return await message.reply_text(
            f"❌ Channel/Group nahi mila: <code>{e}</code>\nUserbot dono chats me hona chahiye.",
            parse_mode=enums.ParseMode.HTML,
        )

    if src.id == dst.id:
        return await message.reply_text("❌ Source aur destination same nahi ho sakte.")

    status = await message.reply_text("🚀 Index job shuru ho raha hai...")

    async def notify(job, final):
        try:
            await status.edit_text(_job_text(job, final), parse_mode=enums.ParseMode.HTML)
            if final:
                await client.send_message(message.from_user.id, _job_text(job, True), parse_mode=enums.ParseMode.HTML)
        except Exception:
            pass
        if final and job.get("status") in ("done", "stopped"):
            asyncio.create_task(_sync_after_job(client, message.from_user.id))

    try:
        job = await autoindex.start_job(src.id, dst.id, notify, resume=resume, start_id=start_id)
    except Exception as e:
        return await status.edit_text(f"❌ {e}")
    # Explicit /indexall opts this route into all three supported media kinds.
    await autoindex.add_route(src.id, dst.id, all_media=True)
    if not autoindex.enabled:
        await autoindex.set_enabled(True)
    await status.edit_text(_job_text(job), parse_mode=enums.ParseMode.HTML)


async def _sync_after_job(client, uid: int):
    """Index job khatam: thodi der ruko (files DB me save hoti hain), phir saare Mongo DBs ko API DB me sync karo."""
    from database.api_db import api_db
    from plugins.api_plans import sync_report
    await asyncio.sleep(60)
    try:
        res = await api_db.sync_all()
        if res is None:
            return await client.send_message(uid, "⏳ Sync pehle se chal raha hai, dobara nahi chalaya.")
        await client.send_message(uid, "🔄 <b>Auto sync (index ke baad)</b>\n\n" + sync_report(*res), parse_mode=enums.ParseMode.HTML)
    except Exception as e:
        logger.exception("post-index sync failed")
        await client.send_message(uid, f"❌ Auto sync failed: <code>{e}</code>", parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("indexstatus") & PM_ADMIN)
async def indexstatus_cmd(client, message):
    job = autoindex.job
    if not job:
        return await message.reply_text("Koi index job nahi mila.")
    await message.reply_text(_job_text(job), parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("indexstop") & PM_ADMIN)
async def indexstop_cmd(client, message):
    if await autoindex.stop_job():
        await message.reply_text("⏹ Rok raha hu... current file ke baad ruk jayega. Resume: /indexall <source>")
    else:
        await message.reply_text("Koi job chal nahi raha.")


@Client.on_message(filters.command("apidedupe") & PM_ADMIN)
async def apidedupe_cmd(client, message):
    from database.api_db import api_db
    sts = await message.reply_text("♻️ Duplicates dhundh raha hu...")
    n = await api_db.dedupe_existing()
    await sts.edit_text(f"✅ {n} duplicate movie entries hata di gayi (TMDB-matched wali rakhi gayi).")


@Client.on_message(filters.command("apienrich") & PM_ADMIN)
async def apienrich_cmd(client, message):
    from database.api_db import api_db
    if _ENRICH["running"]:
        return await message.reply_text("⏳ /apienrich pehle se background me chal raha hai.")
    sts = await message.reply_text("🎞 Background me shuru: pehle season/episode fix, phir TMDB poster/name/year/id...\n"
                                   "Bot chalta rahega, report yahin aayegi.")
    asyncio.create_task(_run_apienrich(api_db, sts))


_ENRICH = {"running": False}


async def _run_apienrich(api_db, sts):
    import time
    _ENRICH["running"] = True
    last = [0.0]

    async def show(text):
        if time.monotonic() - last[0] < 8:   # Telegram flood-safe progress
            return
        last[0] = time.monotonic()
        try:
            await sts.edit_text(text)
        except Exception:
            pass
    try:
        fixed = await api_db.migrate_all_legacy(lambda n: show(f"🧩 {n} purani entries ka season/episode fix..."))
        total = 0
        while True:
            n = await api_db.enrich_pending(40)
            total += n
            if not n:
                break
            await show(f"🎞 {total} movies/episodes TMDB se check ho gaye...")
            await asyncio.sleep(0)
        legacy = await api_db.legacy_count()
        await sts.edit_text(f"✅ /apienrich complete\n\n"
                            f"Season/episode fix (legacy): {fixed}\n"
                            f"TMDB match/check: {total}\n"
                            f"Legacy baaki: {legacy}")
    except Exception as e:
        logger.exception("apienrich failed")
        try:
            await sts.edit_text(f"❌ /apienrich failed: {e}")
        except Exception:
            pass
    finally:
        _ENRICH["running"] = False


