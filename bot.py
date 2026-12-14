import os
import re
import asyncio
import logging
from datetime import datetime
from aiohttp import web
from telethon import TelegramClient, events, Button
from telethon.sessions import StringSession
import yt_dlp

# Logging setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# Environment Variables
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
API_ID = int(os.environ.get("API_ID", "0").strip())
API_HASH = os.environ.get("API_HASH", "").strip()
STRING_SESSION = os.environ.get("STRING_SESSION", "").strip()
TARGET_GROUP_ID = int(os.environ.get("TARGET_GROUP_ID", "0").strip())
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0").strip())

# Clients
bot = TelegramClient("bot_session", API_ID, API_HASH)
userbot = TelegramClient(StringSession(STRING_SESSION), API_ID, API_HASH)

# State & Storage
DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

state = {
    "topic": "trending viral short video",
    "auto_fetch": False,
    "interval_minutes": 60,
    "max_results": 3,
    "uploaded_urls": set(),
    "total_uploaded": 0,
    "last_run": "Never",
    "is_fetching": False,
    "waiting_for_topic": False,
    "waiting_for_interval": False,
    "waiting_for_url": False,
}


def clean_filename(name: str) -> str:
    return re.sub(r'[\\/*?:"<>|]', "", name)[:80]


def cleanup_downloads():
    """Ensure local cloud storage stays clean for Render 512MB RAM/disk limits."""
    for fname in os.listdir(DOWNLOAD_DIR):
        fpath = os.path.join(DOWNLOAD_DIR, fname)
        try:
            if os.path.isfile(fpath):
                os.remove(fpath)
        except Exception as e:
            logger.error(f"Cleanup error for {fpath}: {e}")


def search_and_download_sync(query_or_url: str, is_direct_url: bool = False):
    """Search web/YouTube or download direct URL using yt-dlp."""
    cleanup_downloads()
    ydl_opts = {
        "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best",
        "outtmpl": os.path.join(DOWNLOAD_DIR, "%(id)s.%(ext)s"),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "max_filesize": 1900 * 1024 * 1024,  # Keep under Telegram 2GB Userbot limit
    }

    target = query_or_url if is_direct_url else f"ytsearch{state['max_results']}:{query_or_url}"
    downloaded_items = []

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(target, download=False)
        entries = info.get("entries", [info]) if "entries" in info else [info]

        for entry in entries:
            if not entry:
                continue
            webpage_url = entry.get("webpage_url") or entry.get("url")
            if not is_direct_url and webpage_url in state["uploaded_urls"]:
                logger.info(f"Skipping duplicate: {webpage_url}")
                continue

            try:
                res = ydl.extract_info(webpage_url, download=True)
                filepath = ydl.prepare_filename(res)
                base, _ = os.path.splitext(filepath)
                mp4_path = base + ".mp4"
                final_path = mp4_path if os.path.exists(mp4_path) else filepath

                if os.path.exists(final_path):
                    downloaded_items.append({
                        "path": final_path,
                        "title": res.get("title", "Video"),
                        "url": webpage_url,
                        "duration": res.get("duration", 0),
                    })
                    if is_direct_url:
                        break
            except Exception as e:
                logger.error(f"Download failed for {webpage_url}: {e}")

    return downloaded_items


async def run_fetch_job(query_or_url: str, is_direct_url: bool = False, notify_chat_id: int = None):
    if state["is_fetching"]:
        if notify_chat_id:
            await bot.send_message(notify_chat_id, "⏳ Ek fetch process pehle se chal raha hai. Kripya thoda intezar karein.")
        return

    state["is_fetching"] = True
    try:
        if notify_chat_id:
            await bot.send_message(notify_chat_id, f"🔍 Searching & downloading: `{query_or_url}`...")

        loop = asyncio.get_running_loop()
        items = await loop.run_in_executor(None, search_and_download_sync, query_or_url, is_direct_url)

        if not items:
            if notify_chat_id:
                await bot.send_message(notify_chat_id, "⚠️ Koi naya video nahi mila (ya sab pehle upload ho chuke hain).")
            return

        uploaded_count = 0
        for item in items:
            filepath = item["path"]
            try:
                caption = f"🎬 **{item['title']}**\n🔗 [Source]({item['url']})"
                await userbot.send_file(
                    TARGET_GROUP_ID,
                    filepath,
                    caption=caption,
                    supports_streaming=True,
                )
                state["uploaded_urls"].add(item["url"])
                state["total_uploaded"] += 1
                uploaded_count += 1
            except Exception as e:
                logger.error(f"Telegram upload error: {e}")
                if notify_chat_id:
                    await bot.send_message(notify_chat_id, f"❌ Upload error: `{e}`")
            finally:
                # Immediately delete from cloud server after upload attempt
                if os.path.exists(filepath):
                    os.remove(filepath)

        state["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if notify_chat_id:
            await bot.send_message(
                notify_chat_id,
                f"✅ **{uploaded_count} video(s)** Private Group mein upload ho gaye aur server storage clean kar diya gaya!"
            )
    finally:
        cleanup_downloads()
        state["is_fetching"] = False


async def auto_scheduler():
    while True:
        await asyncio.sleep(30)
        if state["auto_fetch"] and not state["is_fetching"]:
            await run_fetch_job(state["topic"], is_direct_url=False, notify_chat_id=ADMIN_ID)
            await asyncio.sleep(state["interval_minutes"] * 60)


def get_admin_buttons():
    auto_label = "🟢 Auto-Fetch: ON" if state["auto_fetch"] else "🔴 Auto-Fetch: OFF"
    return [
        [Button.inline("📊 Bot Status", b"status"), Button.inline("🚀 Fetch Now", b"fetch_now")],
        [Button.inline("✏️ Set Topic", b"set_topic"), Button.inline("🔗 Download Link", b"dl_link")],
        [Button.inline(auto_label, b"toggle_auto"), Button.inline("⏱️ Set Interval", b"set_interval")],
        [Button.inline("🧹 Clean Storage", b"clean_storage")],
    ]


def get_status_text():
    storage_files = len(os.listdir(DOWNLOAD_DIR))
    return (
        "🤖 **Auto Video Vault — Admin Panel**\n\n"
        f"• **Current Topic:** `{state['topic']}`\n"
        f"• **Auto-Fetch:** `{'ON' if state['auto_fetch'] else 'OFF'}`\n"
        f"• **Interval:** `{state['interval_minutes']} mins`\n"
        f"• **Total Uploaded:** `{state['total_uploaded']} videos`\n"
        f"• **Last Run:** `{state['last_run']}`\n"
        f"• **Temp Files on Server:** `{storage_files}`\n"
        f"• **Target Group ID:** `{TARGET_GROUP_ID}`"
    )


@bot.on(events.NewMessage(pattern="^/start$", from_users=ADMIN_ID))
async def start_handler(event):
    await event.respond(
        "👋 **Welcome to Auto Video Vault!**\n\nControl panel kholne ke liye /admin bhejein.",
        buttons=get_admin_buttons()
    )


@bot.on(events.NewMessage(pattern="^/admin$", from_users=ADMIN_ID))
async def admin_handler(event):
    state["waiting_for_topic"] = False
    state["waiting_for_interval"] = False
    state["waiting_for_url"] = False
    await event.respond(get_status_text(), buttons=get_admin_buttons())


@bot.on(events.CallbackQuery)
async def callback_handler(event):
    if event.sender_id != ADMIN_ID:
        await event.answer("⛔ Unauthorized!", alert=True)
        return

    data = event.data.decode("utf-8")

    if data == "status":
        await event.edit(get_status_text(), buttons=get_admin_buttons())
        await event.answer("Status refreshed!")

    elif data == "fetch_now":
        await event.answer("Fetching started...")
        asyncio.create_task(run_fetch_job(state["topic"], is_direct_url=False, notify_chat_id=ADMIN_ID))

    elif data == "set_topic":
        state["waiting_for_topic"] = True
        state["waiting_for_interval"] = False
        state["waiting_for_url"] = False
        await event.respond("✏️ Naya search topic/keyword likh kar bhejein (jaise: `funny cat videos 4k`):")
        await event.answer()

    elif data == "dl_link":
        state["waiting_for_url"] = True
        state["waiting_for_topic"] = False
        state["waiting_for_interval"] = False
        await event.respond("🔗 Direct video link paste karke bhejein (YouTube, Instagram, Twitter, etc.):")
        await event.answer()

    elif data == "toggle_auto":
        state["auto_fetch"] = not state["auto_fetch"]
        await event.edit(get_status_text(), buttons=get_admin_buttons())
        await event.answer(f"Auto-Fetch {'ON' if state['auto_fetch'] else 'OFF'} kar diya gaya!")

    elif data == "set_interval":
        state["waiting_for_interval"] = True
        state["waiting_for_topic"] = False
        state["waiting_for_url"] = False
        await event.respond("⏱️ Auto-fetch interval minutes mein likhein (jaise `30` ya `60`):")
        await event.answer()

    elif data == "clean_storage":
        cleanup_downloads()
        await event.edit(get_status_text(), buttons=get_admin_buttons())
        await event.answer("🧹 Server storage clean kar diya gaya!", alert=True)


@bot.on(events.NewMessage(from_users=ADMIN_ID))
async def text_input_handler(event):
    text = event.raw_text.strip()
    if text.startswith("/"):
        return

    if state["waiting_for_topic"]:
        state["topic"] = text
        state["waiting_for_topic"] = False
        await event.respond(f"✅ Topic update ho gaya: `{text}`", buttons=get_admin_buttons())

    elif state["waiting_for_interval"]:
        if text.isdigit() and int(text) >= 5:
            state["interval_minutes"] = int(text)
            state["waiting_for_interval"] = False
            await event.respond(f"✅ Interval `{text} minutes` set ho gaya!", buttons=get_admin_buttons())
        else:
            await event.respond("⚠️ Kripya kam se kam `5` ya usse bada number dalein.")

    elif state["waiting_for_url"]:
        state["waiting_for_url"] = False
        asyncio.create_task(run_fetch_job(text, is_direct_url=True, notify_chat_id=ADMIN_ID))


# Dummy Web Server for Render Free Tier Health Check
async def health_check(request):
    return web.Response(text="Auto Video Vault Bot is Running!")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"Web server started on port {port}")


async def main():
    await start_web_server()
    await userbot.start()
    logger.info("Userbot connected successfully!")
    await bot.start(bot_token=BOT_TOKEN)
    logger.info("Control Bot connected successfully!")
    asyncio.create_task(auto_scheduler())
    await bot.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
