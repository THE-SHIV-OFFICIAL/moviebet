"""Movie Box report for Telegram admins in a private chat only."""
import asyncio
import os
import aiohttp
from pyrogram import Client, filters
from info import ADMINS


@Client.on_message(filters.private & filters.command(["appstats", "live"]) & filters.user(ADMINS), group=-25)
async def app_stats(client, message):
    if not message.from_user or message.from_user.id not in ADMINS or message.chat.id != message.from_user.id:
        return
    arg = message.command[1] if len(message.command) > 1 else "1"
    if arg not in ("1", "7", "30"):
        return await message.reply_text("Use /live, /live 7 or /live 30.")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
            async with session.get("https://anjalimovie.up.railway.app/internal/moviebox/report",
                                   params={"days": arg}, allow_redirects=False,
                                   headers={"Authorization": "Bearer " + os.environ["MB_STATS_READ"]}) as r:
                r.raise_for_status()
                data = await r.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, ValueError):
        return await message.reply_text("Report unavailable. Please retry shortly.")
    stats = data["results"]
    downloads, plays = stats.get("download", {}), stats.get("play", {})
    live = data.get("live", {})
    online = live.get("online")
    watching = live.get("play")
    seconds = int(plays.get("seconds", 0))
    count = int(plays.get("count", 0))
    average = seconds // max(1, count)
    period = "Today" if arg == "1" else f"Last {arg} days"
    await message.reply_text(
        f"📊 <b>MOVIE BOX</b>  ·  {period} (IST)\n"
        f"Through {data['through']}\n\n"
        f"🟢 Online now   <b>{online if online is not None else 'Unavailable'}</b>\n"
        f"🔴 Watching now   <b>{watching if watching is not None else 'Unavailable'}</b>\n"
        f"👥 Active clients   {stats.get('online',{}).get('unique',0):,}\n\n"
        f"🎬 Movie download starts   <b>{stats.get('movie_download',{}).get('count',0):,}</b>\n"
        f"📥 APK download requests   <b>{downloads.get('count',0):,}</b>\n"
        f"Unique download clients   {downloads.get('unique',0):,}\n"
        f"Active app clients   {stats.get('open',{}).get('unique',0):,}\n\n"
        f"▶️ Plays   <b>{count:,}</b>\n"
        f"Unique viewers   {plays.get('unique',0):,}\n"
        f"Watch time   <b>{seconds//3600}h {seconds%3600//60}m {seconds%60}s</b>\n"
        f"Average per play   {average//60}m {average%60}s\n\n"
        "Website + app web player • Anonymous estimates\n"
        "Requests/starts do not confirm installs or completed downloads.\n"
        "/live 7  ·  /live 30")
