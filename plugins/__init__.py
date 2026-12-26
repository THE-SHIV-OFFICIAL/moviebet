import logging
import time
from aiohttp import web
from asyncio import sleep, CancelledError
from datetime import datetime
from database.users_chats_db import db
from info import LOG_CHANNEL, RUN_API_SERVER, API_PUBLIC_URL
from utils import temp

logger = logging.getLogger(__name__)


async def _bot_health(request):
    now = time.time()
    last_hb = getattr(temp, "LAST_HEARTBEAT", 0) or 0
    hb_age = round(now - last_hb, 1) if last_hb else None
    healthy = bool(getattr(temp, "BOT_HEALTHY", False)) and (hb_age is None or hb_age < 90)
    payload = {
        "status": "ok" if healthy else "degraded",
        "service": "bot",
        "bot_healthy": bool(getattr(temp, "BOT_HEALTHY", False)),
        "heartbeat_age_sec": hb_age,
        "api_server": API_PUBLIC_URL,
    }
    return web.json_response(payload, status=200 if healthy else 503)


async def _bot_root(request):
    return web.json_response({
        "service": "amamaa9-bot",
        "status": "online",
        "api_url": API_PUBLIC_URL,
        "note": "API delivery runs on the separate API server.",
    })


async def web_server():
    if RUN_API_SERVER:
        from .route import routes
        from .api_routes import api_routes, cors_middleware
        from .admin_panel import admin_routes
        web_app = web.Application(client_max_size=30000000, middlewares=[cors_middleware])
        web_app.add_routes(api_routes)
        web_app.add_routes(admin_routes)
        web_app.add_routes(routes)
        return web_app

    web_app = web.Application(client_max_size=1000000)
    web_app.router.add_get("/health", _bot_health)
    web_app.router.add_get("/", _bot_root)
    return web_app


async def check_expired_premium(client):
    """Periodically expire premium access without hammering MongoDB."""
    while True:
        try:
            data = await db.get_expired(datetime.now())
            for user in data:
                user_id = user["id"]
                await db.remove_premium_access(user_id)
                try:
                    u = await client.get_users(user_id)
                    await client.send_message(
                        chat_id=user_id,
                        text=(
                            f"<b>ʜᴇʏ {u.mention},\n\n"
                            "𝑌𝑜𝑢𝑟 𝑃𝑟𝑒𝑚𝑖𝑢𝑚 𝐴𝑐𝑐𝑒𝑠𝑠 𝐻𝑎𝑠 𝐸𝑥𝑝𝑖𝑟𝑒𝑑 𝑇ℎ𝑎𝑛𝑘 𝑌𝑜𝑢 𝐹𝑜𝑟 𝑈𝑠𝑖𝑛𝑔 𝑂𝑢𝑟 𝑆𝑒𝑟𝑣𝑖𝑐𝑒 😊. "
                            "𝐼𝑓 𝑌𝑜𝑢 𝑊𝑎𝑛𝑡 𝑇𝑜 𝑇𝑎𝑘𝑒 𝑃𝑟𝑒𝑚𝑖𝑢𝑚 𝐴𝑔𝑎𝑖𝑛, 𝑇ℎ𝑒𝑛 𝐶𝑙𝑖𝑐𝑘 𝑂𝑛 𝑇ℎ𝑒 /plan "
                            "𝐹𝑜𝑟 𝑇ℎ𝑒 𝐷𝑒𝑡𝑎𝑖𝑙𝑠 𝑂𝐹 𝑇ℎ𝑒 𝑃𝑙𝑎𝑛𝑠..\n\n\n"
                            "<blockquote>आपका 𝑷𝒓𝒆𝒎𝒊𝒖𝒎 𝑨𝒄𝒄𝒆𝒔𝒔 समाप्त हो गया है हमारी सेवा का उपयोग करने के लिए धन्यवाद 😊। "
                            "यदि आप फिर से 𝑷𝒓𝒆𝒎𝒊𝒖𝒎 लेना चाहते हैं, तो योजनाओं के विवरण के लिए /plan पर 𝑪𝒍𝒊𝒄𝒌 करें।</blockquote></b>"
                        )
                    )
                    await client.send_message(
                        LOG_CHANNEL,
                        text=f"<b>#Premium_Expire\n\nUser name: {u.mention}\nUser id: <code>{user_id}</code></b>"
                    )
                except Exception as e:
                    logger.warning("Premium expiry notify failed for %s: %s", user_id, e)
                await sleep(0.5)
        except CancelledError:
            raise
        except Exception as e:
            logger.warning("check_expired_premium error: %s", e)
        await sleep(60)
