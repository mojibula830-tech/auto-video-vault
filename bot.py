import os
import shutil
import asyncio
import logging
from aiohttp import web
from telethon import TelegramClient, events, Button
from telethon.sessions import StringSession
from duckduckgo_search import DDGS
import yt_dlp

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# Environment Variables
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
API_ID = int(os.environ.get("API_ID", 0))
API_HASH = os.environ.get("API_HASH", "").strip()
STRING_SESSION = os.environ.get("STRING_SESSION", "").strip()
TARGET_GROUP_ID = int(os.environ.get("TARGET_GROUP_ID", 0))
ADMIN_ID = int(os.environ.get("ADMIN_ID", 0))

# Dynamic Bot Settings (Controlled via Admin Panel)
CONFIG = {
    "topic": os.environ.get("DEFAULT_TOPIC", "trending tech shorts"),
    "auto_mode": True,
    "max_size_mb": 500,       # Max file size limit (up to 2000 MB)
    "batch_count": 3,         # Videos fetched per cycle
    "delay_sec": 180,         # Delay between uploads in auto mode (seconds)
    "cycle_wait_sec": 1800,   # Wait between auto-search cycles (seconds)
    "uploaded_count": 0,
}

UPLOADED_URLS = set()
WAITING_FOR_INPUT = {}
DOWNLOAD_DIR = "/tmp/videos"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# Telegram Clients
bot = TelegramClient("bot_session", API_ID, API_HASH)
uploader = TelegramClient(StringSession(STRING_SESSION), API_ID, API_HASH)


def get_storage_status():
    """Check Render server temporary storage usage."""
    if not os.path.exists(DOWNLOAD_DIR):
        return 0, 0.0
    files_list = os.listdir(DOWNLOAD_DIR)
    total_bytes = sum(
        os.path.getsize(os.path.join(DOWNLOAD_DIR, f))
        for f in files_list
        if os.path.isfile(os.path.join(DOWNLOAD_DIR, f))
    )
    return len(files_list), round(total_bytes / (1024 * 1024), 2)


def admin_panel_text():
    file_cnt, used_mb = get_storage_status()
    status_icon = "🟢 CHALU (24/7)" if CONFIG["auto_mode"] else "🔴 BAND"
    return (
        "🎛 **AUTO VIDEO VAULT — ADMIN PANEL**\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🔍 **Current Topic:** `{CONFIG['topic']}`\n"
        f"⚙️ **Auto-Upload Mode:** {status_icon}\n"
        f"📦 **Max Video Size:** `{CONFIG['max_size_mb']} MB`\n"
        f"🎬 **Videos Per Cycle:** `{CONFIG['batch_count']} videos`\n"
        f"⏱ **Gap Between Videos:** `{CONFIG['delay_sec']} sec`\n"
        f"✅ **Total Uploaded (Session):** `{CONFIG['uploaded_count']}`\n"
        f"🧹 **Render Temp Storage:** `{used_mb} MB` ({file_cnt} files)\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Niche diye gaye buttons se sab kuch control karein:"
    )


def admin_panel_buttons():
    auto_btn_text = "⏸️ Auto-Mode Band Karein" if CONFIG["auto_mode"] else "▶️ Auto-Mode Chalu Karein"
    return [
        [Button.inline("🔍 Topic Badlein", b"set_topic"), Button.inline("🚀 Abhi Fetch Karein", b"fetch_now")],
        [Button.inline(auto_btn_text, b"toggle_auto")],
        [Button.inline("📦 Max Size (MB)", b"set_size"), Button.inline("🎬 Batch Count", b"set_batch")],
        [Button.inline("⏱ Video Gap (Sec)", b"set_delay"), Button.inline("🧹 Storage Clean Karein", b"clean_disk")],
        [Button.inline("🔄 Refresh Panel", b"refresh_panel"), Button.inline("📋 Sabhi Commands", b"show_help")]
    ]


def search_videos_on_web(query, max_results=6):
    video_links = []
    try:
        with DDGS() as ddgs:
            results = ddgs.videos(keywords=query, max_results=max_results * 3)
            for r in results:
                url = r.get("content")
                if url and url not in UPLOADED_URLS:
                    video_links.append(url)
                if len(video_links) >= max_results:
                    break
    except Exception as e:
        logger.error(f"Search error: {e}")
    return video_links


def download_best_quality(url):
    max_bytes = CONFIG["max_size_mb"] * 1024 * 1024
    ydl_opts = {
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "outtmpl": f"{DOWNLOAD_DIR}/%(id)s.%(ext)s",
        "max_filesize": max_bytes,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "merge_output_format": "mp4",
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        filename = ydl.prepare_filename(info)
        if not os.path.exists(filename):
            base, _ = os.path.splitext(filename)
            filename = base + ".mp4"
        title = info.get("title", "Video")
        return filename, title


async def process_and_upload(url):
    file_path = None
    try:
        loop = asyncio.get_event_loop()
        file_path, title = await loop.run_in_executor(None, download_best_quality, url)

        if file_path and os.path.exists(file_path):
            await uploader.send_file(
                TARGET_GROUP_ID,
                file_path,
                caption=f"🎬 **{title}**\n🔍 Topic: `{CONFIG['topic']}`",
                supports_streaming=True,
                force_document=False
            )
            UPLOADED_URLS.add(url)
            CONFIG["uploaded_count"] += 1
            logger.info(f"Uploaded successfully: {title}")
            return True
    except Exception as e:
        logger.error(f"Error processing {url}: {e}")
        return False
    finally:
        # Automatic instant delete from Render disk
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
                logger.info(f"Deleted from Render storage: {file_path}")
            except Exception as cleanup_err:
                logger.error(f"Cleanup error: {cleanup_err}")


# --- Commands & Admin Panel Handlers ---

@bot.on(events.NewMessage(from_users=ADMIN_ID, pattern=r"^(/start|/admin|/panel)$"))
async def open_admin_panel(event):
    WAITING_FOR_INPUT.pop(ADMIN_ID, None)
    await event.reply(admin_panel_text(), buttons=admin_panel_buttons())


@bot.on(events.NewMessage(from_users=ADMIN_ID, pattern=r"^/help$"))
async def help_command(event):
    await event.reply(
        "📋 **AVAILABLE COMMANDS LIST**\n\n"
        "• `/admin` ya `/panel` — Full Button Admin Panel kholne ke liye\n"
        "• `/topic <naam>` — Direct topic set karne ke liye (e.g. `/topic funny cats`)\n"
        "• `/fetch` — Turant videos dhoondh kar Private Group mein dalne ke liye\n"
        "• `/auto_on` — 24/7 Automatic download/upload chalu karne ke liye\n"
        "• `/auto_off` — Automatic mode band karne ke liye\n"
        "• `/status` — Render storage aur upload stats check karne ke liye\n"
        "• `/clean` — Render server ki temporary storage khali karne ke liye"
    )


@bot.on(events.NewMessage(from_users=ADMIN_ID, pattern=r"^/topic (.+)"))
async def cmd_topic(event):
    CONFIG["topic"] = event.pattern_match.group(1).strip()
    await event.reply(f"✅ Topic update ho gaya: **{CONFIG['topic']}**", buttons=admin_panel_buttons())


@bot.on(events.NewMessage(from_users=ADMIN_ID, pattern=r"^/auto_on$"))
async def cmd_auto_on(event):
    CONFIG["auto_mode"] = True
    await event.reply("▶️ **Auto-Mode CHALU** kar diya gaya hai.", buttons=admin_panel_buttons())


@bot.on(events.NewMessage(from_users=ADMIN_ID, pattern=r"^/auto_off$"))
async def cmd_auto_off(event):
    CONFIG["auto_mode"] = False
    await event.reply("⏸️ **Auto-Mode BAND** kar diya gaya hai.", buttons=admin_panel_buttons())


@bot.on(events.NewMessage(from_users=ADMIN_ID, pattern=r"^/status$"))
async def cmd_status(event):
    await event.reply(admin_panel_text(), buttons=admin_panel_buttons())


@bot.on(events.NewMessage(from_users=ADMIN_ID, pattern=r"^/clean$"))
async def cmd_clean(event):
    shutil.rmtree(DOWNLOAD_DIR, ignore_errors=True)
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    await event.reply("🧹 Render server ki temporary storage poori tarah saaf (0 MB) kar di gayi hai!", buttons=admin_panel_buttons())


@bot.on(events.NewMessage(from_users=ADMIN_ID, pattern=r"^/fetch$"))
async def cmd_fetch(event):
    msg = await event.reply(f"🔍 Internet par **{CONFIG['topic']}** search kar raha hoon...")
    links = search_videos_on_web(CONFIG["topic"], max_results=CONFIG["batch_count"])
    if not links:
        await msg.edit("❌ Koi naya video link nahi mila. Topic badal kar dekhein.", buttons=admin_panel_buttons())
        return
    count = 0
    for link in links:
        if await process_and_upload(link):
            count += 1
        await asyncio.sleep(3)
    await msg.edit(
        f"✅ **{count} videos** original quality mein Private Group mein upload ho gaye aur Render storage clean hai!",
        buttons=admin_panel_buttons()
    )


# --- Inline Button Callbacks ---

@bot.on(events.CallbackQuery(from_users=ADMIN_ID))
async def callback_handler(event):
    data = event.data.decode("utf-8")

    if data == "refresh_panel":
        await event.edit(admin_panel_text(), buttons=admin_panel_buttons())

    elif data == "toggle_auto":
        CONFIG["auto_mode"] = not CONFIG["auto_mode"]
        await event.edit(admin_panel_text(), buttons=admin_panel_buttons())

    elif data == "set_topic":
        WAITING_FOR_INPUT[ADMIN_ID] = "topic"
        await event.edit(
            "✍️ **Naya Topic Likhein:**\n\nAbhi chat mein woh topic type karke bhejein jiski videos aap chahte hain (jaise: `motivational reels`, `hindi comedy`, `tech gadgets`):",
            buttons=[[Button.inline("❌ Cancel", b"cancel_input")]]
        )

    elif data == "set_size":
        WAITING_FOR_INPUT[ADMIN_ID] = "max_size"
        await event.edit(
            "📦 **Max Video Size (MB mein) Likhein:**\n\nEk number bhejein (jaise `200`, `500`, ya `1500` — max 2000 MB):",
            buttons=[[Button.inline("❌ Cancel", b"cancel_input")]]
        )

    elif data == "set_batch":
        WAITING_FOR_INPUT[ADMIN_ID] = "batch_count"
        await event.edit(
            "🎬 **Ek Baar Mein Kitne Videos Fetch Hon?**\n\n1 se 15 ke beech koi number likh kar bhejein (jaise `3` ya `5`):",
            buttons=[[Button.inline("❌ Cancel", b"cancel_input")]]
        )

    elif data == "set_delay":
        WAITING_FOR_INPUT[ADMIN_ID] = "delay_sec"
        await event.edit(
            "⏱ **Har Video Upload Ke Beech Gap (Seconds Mein):**\n\n30 se 3600 ke beech number bhejein (jaise `120` ya `180`):",
            buttons=[[Button.inline("❌ Cancel", b"cancel_input")]]
        )

    elif data == "clean_disk":
        shutil.rmtree(DOWNLOAD_DIR, ignore_errors=True)
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        await event.answer("🧹 Render Storage Clean Ho Gayi!", alert=True)
        await event.edit(admin_panel_text(), buttons=admin_panel_buttons())

    elif data == "show_help":
        await event.edit(
            "📋 **SABHI COMMANDS KI LIST:**\n\n"
            "• `/admin` — Admin Panel kholein\n"
            "• `/topic <naam>` — Topic set karein\n"
            "• `/fetch` — Turant videos upload karein\n"
            "• `/auto_on` / `/auto_off` — Auto mode control karein\n"
            "• `/status` — Live status & storage dekhein\n"
            "• `/clean` — Server disk saaf karein",
            buttons=[[Button.inline("🔙 Admin Panel Par Wapas Jayein", b"refresh_panel")]]
        )

    elif data == "fetch_now":
        await event.edit(f"🚀 **{CONFIG['topic']}** ke {CONFIG['batch_count']} videos fetch aur upload ho rahe hain... Kripya intezar karein.")
        links = search_videos_on_web(CONFIG["topic"], max_results=CONFIG["batch_count"])
        count = 0
        for link in links:
            if await process_and_upload(link):
                count += 1
            await asyncio.sleep(3)
        await event.edit(
            f"✅ **{count} naye videos** Private Group mein upload ho gaye!\n\n" + admin_panel_text(),
            buttons=admin_panel_buttons()
        )

    elif data == "cancel_input":
        WAITING_FOR_INPUT.pop(ADMIN_ID, None)
        await event.edit(admin_panel_text(), buttons=admin_panel_buttons())


# --- Handle Text Inputs from Admin Panel ---

@bot.on(events.NewMessage(from_users=ADMIN_ID))
async def text_input_handler(event):
    if not event.text or event.text.startswith("/") or ADMIN_ID not in WAITING_FOR_INPUT:
        return

    action = WAITING_FOR_INPUT.pop(ADMIN_ID)
    val = event.text.strip()

    if action == "topic":
        CONFIG["topic"] = val
        await event.reply(f"✅ Naya topic set ho gaya: **{val}**", buttons=admin_panel_buttons())

    elif action == "max_size" and val.isdigit():
        size = max(10, min(2000, int(val)))
        CONFIG["max_size_mb"] = size
        await event.reply(f"✅ Max size limit `{size} MB` set ho gayi hai.", buttons=admin_panel_buttons())

    elif action == "batch_count" and val.isdigit():
        cnt = max(1, min(15, int(val)))
        CONFIG["batch_count"] = cnt
        await event.reply(f"✅ Batch count `{cnt} videos` set ho gaya hai.", buttons=admin_panel_buttons())

    elif action == "delay_sec" and val.isdigit():
        sec = max(30, min(3600, int(val)))
        CONFIG["delay_sec"] = sec
        await event.reply(f"✅ Video upload gap `{sec} seconds` set ho gaya hai.", buttons=admin_panel_buttons())


# --- 24/7 Background Auto Worker ---

async def auto_background_worker():
    await asyncio.sleep(15)
    while True:
        if CONFIG["auto_mode"] and CONFIG["topic"]:
            links = search_videos_on_web(CONFIG["topic"], max_results=CONFIG["batch_count"])
            for link in links:
                if not CONFIG["auto_mode"]:
                    break
                await process_and_upload(link)
                await asyncio.sleep(CONFIG["delay_sec"])
        await asyncio.sleep(CONFIG["cycle_wait_sec"])


# --- Render Web Server ---

async def health_check(request):
    return web.Response(text="Auto Video Vault Admin Bot is Running 24/7!")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()


async def main():
    await start_web_server()
    await bot.start(bot_token=BOT_TOKEN)
    await uploader.start()
    logger.info("Admin Panel Bot & 2GB Uploader Started!")
    asyncio.create_task(auto_background_worker())
    await asyncio.gather(bot.run_until_disconnected(), uploader.run_until_disconnected())


if __name__ == "__main__":
    asyncio.run(main())
