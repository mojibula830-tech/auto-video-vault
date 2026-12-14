import os
import re
import asyncio
import logging
from urllib.parse import urljoin, urlparse
from datetime import datetime
from aiohttp import web
import aiohttp
from bs4 import BeautifulSoup
from telethon import TelegramClient, events, Button, functions, types
from telethon.sessions import StringSession
import yt_dlp

# Python 3.14 event loop fix
loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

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
RAW_GROUP_ID = os.environ.get("TARGET_GROUP_ID", "0").strip()
# Ensure supergroup ID starts with -100 if user missed the minus sign
if RAW_GROUP_ID.startswith("100") and len(RAW_GROUP_ID) > 10:
    RAW_GROUP_ID = "-" + RAW_GROUP_ID
TARGET_GROUP_ID = int(RAW_GROUP_ID)
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0").strip())

bot = TelegramClient("bot_session", API_ID, API_HASH, loop=loop)
userbot = TelegramClient(StringSession(STRING_SESSION), API_ID, API_HASH, loop=loop)

DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

state = {
    "topic": "trending viral short video",
    "site_url": "",
    "mode": "topic",            # "topic" or "site"
    "auto_fetch": False,
    "hourly_target": 10,        # Videos per hour (e.g., 30-40/hr or custom)
    "daily_limit": 200,         # Max videos in 24 hours
    "uploaded_today": 0,
    "last_reset_day": datetime.now().strftime("%Y-%m-%d"),
    "uploaded_urls": set(),
    "visited_pages": set(),
    "page_queue": [],
    "total_uploaded": 0,
    "last_run": "Never",
    "current_status": "Idle (Waiting)",
    "is_fetching": False,
    "stop_requested": False,
    "waiting_for": None,        # "topic", "site", "hourly", "daily", "link"
}


def reset_daily_counter_if_needed():
    today = datetime.now().strftime("%Y-%m-%d")
    if state["last_reset_day"] != today:
        state["last_reset_day"] = today
        state["uploaded_today"] = 0


def cleanup_downloads():
    for fname in os.listdir(DOWNLOAD_DIR):
        fpath = os.path.join(DOWNLOAD_DIR, fname)
        try:
            if os.path.isfile(fpath):
                os.remove(fpath)
        except Exception as e:
            logger.error(f"Cleanup error: {e}")


async def safe_edit(msg, text, buttons=None):
    if not msg:
        return
    try:
        await msg.edit(text, buttons=buttons)
    except Exception:
        pass


async def crawl_website_links(start_url: str):
    """Crawl a video watching website to find video URLs and next pages."""
    if not state["page_queue"] and start_url not in state["visited_pages"]:
        state["page_queue"].append(start_url)

    found_video_urls = []
    base_domain = urlparse(start_url).netloc

    headers = {
        "User-Agent": "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 Chrome/120.0.0.0 Mobile Safari/537.36"
    }

    async with aiohttp.ClientSession(headers=headers) as session:
        pages_checked = 0
        while state["page_queue"] and pages_checked < 5 and len(found_video_urls) < 40:
            if state["stop_requested"]:
                break
            current_page = state["page_queue"].pop(0)
            if current_page in state["visited_pages"]:
                continue
            state["visited_pages"].add(current_page)
            pages_checked += 1

            try:
                async with session.get(current_page, timeout=15) as resp:
                    if resp.status != 200:
                        continue
                    html = await resp.text(errors="ignore")
            except Exception as e:
                logger.error(f"Crawl error on {current_page}: {e}")
                continue

            # Direct video file links (.mp4, .m3u8) in HTML
            direct_matches = re.findall(r'https?://[^\s"'<>]+?\.(?:mp4|m3u8)(?:\?[^\s"'<>]*)?', html)
            for m in direct_matches:
                if m not in state["uploaded_urls"] and m not in found_video_urls:
                    found_video_urls.append(m)

            soup = BeautifulSoup(html, "html.parser")
            for a in soup.find_all("a", href=True):
                full_url = urljoin(current_page, a["href"]).split("#")[0]
                parsed = urlparse(full_url)
                if parsed.netloc != base_domain:
                    continue
                if full_url in state["uploaded_urls"]:
                    continue

                # Likely video page patterns or internal pages
                lower = full_url.lower()
                if any(k in lower for k in ["/video", "/watch", "/v/", "/embed", "/play", "/view", ".mp4"]):
                    if full_url not in found_video_urls:
                        found_video_urls.append(full_url)
                elif full_url not in state["visited_pages"] and full_url not in state["page_queue"]:
                    if len(state["page_queue"]) < 100:
                        state["page_queue"].append(full_url)

            # Always include the current page itself for yt-dlp generic extractor
            if current_page not in state["uploaded_urls"] and current_page not in found_video_urls:
                found_video_urls.insert(0, current_page)

    return found_video_urls


def extract_entries_sync(target: str):
    """Get video metadata/entries without downloading first."""
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "ignoreerrors": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(target, download=False)
        if not info:
            return []
        if "entries" in info:
            return [e for e in info["entries"] if e]
        return [info]


def download_single_sync(video_url: str):
    """Download a single video cleanly with fallback formats."""
    cleanup_downloads()
    ydl_opts = {
        "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best",
        "outtmpl": os.path.join(DOWNLOAD_DIR, "%(id)s.%(ext)s"),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": False,
        "max_filesize": 1900 * 1024 * 1024,
        "http_headers": {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
        },
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        res = ydl.extract_info(video_url, download=True)
        if not res:
            return None
        filepath = ydl.prepare_filename(res)
        base, _ = os.path.splitext(filepath)
        mp4_path = base + ".mp4"
        final_path = mp4_path if os.path.exists(mp4_path) else filepath
        if os.path.exists(final_path):
            return {
                "path": final_path,
                "title": res.get("title", "Video"),
                "url": res.get("webpage_url") or video_url,
            }
    return None


async def process_video_list(urls: list, status_msg, max_to_upload: int):
    curr_loop = asyncio.get_running_loop()
    uploaded = 0

    for idx, url in enumerate(urls, start=1):
        if state["stop_requested"]:
            state["current_status"] = "Stopped by Admin"
            await safe_edit(status_msg, f"🛑 **Process Stopped!**
Uploaded in this batch: `{uploaded}`")
            break

        reset_daily_counter_if_needed()
        if state["uploaded_today"] >= state["daily_limit"]:
            state["current_status"] = "Daily 24h limit reached"
            await safe_edit(status_msg, f"⏸️ **24-Hour Limit ({state['daily_limit']} videos) poori ho gayi!** Kal automatic reset hoga.")
            break

        if uploaded >= max_to_upload:
            break

        if url in state["uploaded_urls"]:
            continue

        state["current_status"] = f"Downloading ({uploaded + 1}/{max_to_upload})"
        await safe_edit(
            status_msg,
            f"⏳ **Progress [{uploaded + 1}/{max_to_upload}]**
"
            f"📥 **Status:** Downloading video...
"
            f"🔗 `{url[:60]}...`",
            buttons=[[Button.inline("🛑 Stop Now", b"stop_now")]]
        )

        try:
            item = await curr_loop.run_in_executor(None, download_single_sync, url)
        except Exception as e:
            logger.error(f"Download error for {url}: {e}")
            state["uploaded_urls"].add(url)  # Skip broken/unsupported link next time
            continue

        if not item:
            state["uploaded_urls"].add(url)
            continue

        filepath = item["path"]
        try:
            state["current_status"] = f"Uploading ({uploaded + 1}/{max_to_upload})"
            await safe_edit(
                status_msg,
                f"⬆️ **Progress [{uploaded + 1}/{max_to_upload}]**
"
                f"📤 **Status:** Uploading to Group...
"
                f"🎬 `{item['title'][:50]}`",
                buttons=[[Button.inline("🛑 Stop Now", b"stop_now")]]
            )

            caption = f"🎬 **{item['title']}**
🔗 [Source]({item['url']})"
            await userbot.send_file(
                TARGET_GROUP_ID,
                filepath,
                caption=caption,
                supports_streaming=True,
            )

            state["uploaded_urls"].add(url)
            state["uploaded_urls"].add(item["url"])
            state["total_uploaded"] += 1
            state["uploaded_today"] += 1
            uploaded += 1
            state["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        except Exception as e:
            logger.error(f"Upload failed: {e}")
            await bot.send_message(ADMIN_ID, f"❌ Group Upload Error: `{e}`
Check karein ki `TARGET_GROUP_ID` (`{TARGET_GROUP_ID}`) sahi hai aur aap group mein hain.")
            break
        finally:
            if os.path.exists(filepath):
                os.remove(filepath)
            cleanup_downloads()

        # Pacing delay to match hourly_target smoothly without Telegram flood limits
        if uploaded < max_to_upload and not state["stop_requested"]:
            delay = max(5, int(3600 / max(1, state["hourly_target"])) - 15)
            delay = min(delay, 120)
            state["current_status"] = f"Waiting {delay}s before next video"
            await safe_edit(
                status_msg,
                f"✅ **Uploaded [{uploaded}/{max_to_upload}]!**
"
                f"⏱️ Agla video `{delay}s` mein download hoga...
"
                f"📊 Today: `{state['uploaded_today']}/{state['daily_limit']}`",
                buttons=[[Button.inline("🛑 Stop Now", b"stop_now")]]
            )
            for _ in range(delay):
                if state["stop_requested"]:
                    break
                await asyncio.sleep(1)

    return uploaded


async def run_batch_job(mode: str, custom_target: str = None, notify: bool = True):
    if state["is_fetching"]:
        if notify:
            await bot.send_message(ADMIN_ID, "⏳ Ek task pehle se chal raha hai! Pehle use complete hone dein ya `/stop` dabayein.")
        return

    state["is_fetching"] = True
    state["stop_requested"] = False
    status_msg = None

    try:
        if notify:
            status_msg = await bot.send_message(
                ADMIN_ID,
                "🚀 **Task Shuru Ho Gaya!**
🔍 Videos search/scan kiye ja rahe hain...",
                buttons=[[Button.inline("🛑 Stop Now", b"stop_now")]]
            )

        curr_loop = asyncio.get_running_loop()

        if mode == "single_link" and custom_target:
            # First try yt-dlp playlist/channel extraction; if single video, downloads that; if site, crawls!
            entries = await curr_loop.run_in_executor(None, extract_entries_sync, custom_target)
            urls = []
            for e in entries:
                u = e.get("webpage_url") or e.get("url")
                if u:
                    urls.append(u)
            if len(urls) <= 1:
                crawled = await crawl_website_links(custom_target)
                for u in crawled:
                    if u not in urls:
                        urls.append(u)
            uploaded = await process_video_list(urls, status_msg, max_to_upload=state["hourly_target"])
            if not state["stop_requested"]:
                await safe_edit(status_msg, f"✅ **Link Task Complete!** Total `{uploaded}` videos upload hue.")

        elif mode == "site":
            target_site = custom_target or state["site_url"]
            if not target_site:
                await safe_edit(status_msg, "⚠️ Pehle **Set Website** se kisi video website ka link set karein.")
                return
            urls = await crawl_website_links(target_site)
            if not urls:
                await safe_edit(status_msg, "⚠️ Is website par aur naye videos nahi mile (queue khali hai).")
                return
            uploaded = await process_video_list(urls, status_msg, max_to_upload=state["hourly_target"])
            if not state["stop_requested"]:
                await safe_edit(status_msg, f"✅ **Website Batch Complete!** `{uploaded}` videos upload hue. Auto-mode ON hone par agla batch chalta rahega.")

        else:  # "topic" mode
            query = custom_target or state["topic"]
            fetch_count = max(state["hourly_target"] + 10, 45)
            search_target = f"ytsearch{fetch_count}:{query}"
            entries = await curr_loop.run_in_executor(None, extract_entries_sync, search_target)
            urls = []
            for e in entries:
                u = e.get("webpage_url") or e.get("url")
                if u and not u.startswith("http"):
                    u = f"https://www.youtube.com/watch?v={u}"
                if u and u not in state["uploaded_urls"]:
                    urls.append(u)
            if not urls:
                await safe_edit(status_msg, f"⚠️ Topic `{query}` par koi naya video nahi mila.")
                return
            uploaded = await process_video_list(urls, status_msg, max_to_upload=state["hourly_target"])
            if not state["stop_requested"]:
                await safe_edit(status_msg, f"✅ **Topic Batch Complete!** `{uploaded}` videos upload hue.")

    finally:
        cleanup_downloads()
        state["is_fetching"] = False
        state["current_status"] = "Idle (Ready)"


async def continuous_scheduler():
    """Runs automatically in background when Auto-Fetch is ON."""
    while True:
        await asyncio.sleep(10)
        reset_daily_counter_if_needed()
        if state["auto_fetch"] and not state["is_fetching"] and not state["stop_requested"]:
            if state["uploaded_today"] < state["daily_limit"]:
                await run_batch_job(state["mode"], notify=True)
                await asyncio.sleep(15)


def get_admin_buttons():
    auto_label = "🟢 Auto-Mode: ON" if state["auto_fetch"] else "🔴 Auto-Mode: OFF"
    mode_label = f"⚙️ Mode: {state['mode'].upper()}"
    return [
        [Button.inline("📊 Live Status", b"status"), Button.inline("🚀 Start / Fetch Now", b"fetch_now")],
        [Button.inline("✏️ Set Topic", b"set_topic"), Button.inline("🌐 Set Website (All Videos)", b"set_site")],
        [Button.inline("⏱️ Hourly Speed", b"set_hourly"), Button.inline("📅 24h Daily Limit", b"set_daily")],
        [Button.inline(auto_label, b"toggle_auto"), Button.inline(mode_label, b"toggle_mode")],
        [Button.inline("🔗 Single Link", b"dl_link"), Button.inline("🛑 Stop Now", b"stop_now")],
        [Button.inline("🧹 Clean Storage", b"clean_storage")],
    ]


def get_status_text():
    reset_daily_counter_if_needed()
    storage_files = len(os.listdir(DOWNLOAD_DIR))
    site_display = state["site_url"] if state["site_url"] else "Not Set"
    return (
        "🤖 **Auto Video Vault Pro — Control Panel**

"
        f"• **Current Activity:** `{state['current_status']}`
"
        f"• **Active Mode:** `{state['mode'].upper()}`
"
        f"• **Auto-Mode:** `{'ON (Continuous)' if state['auto_fetch'] else 'OFF'}`
"
        f"• **Topic:** `{state['topic']}`
"
        f"• **Website URL:** `{site_display}`
"
        f"• **Speed Target:** `{state['hourly_target']} videos / hour`
"
        f"• **24h Quota:** `{state['uploaded_today']} / {state['daily_limit']} videos`
"
        f"• **Total Uploaded:** `{state['total_uploaded']} videos`
"
        f"• **Last Upload:** `{state['last_run']}`
"
        f"• **Server Temp Files:** `{storage_files}`
"
        f"• **Target Group ID:** `{TARGET_GROUP_ID}`"
    )


async def register_bot_commands():
    """Register / commands menu in Telegram so typing / shows all commands."""
    try:
        commands = [
            types.BotCommand(command="admin", description="Open full Admin Control Panel"),
            types.BotCommand(command="status", description="Check live download & upload progress"),
            types.BotCommand(command="fetch", description="Start fetching videos immediately"),
            types.BotCommand(command="topic", description="Set video search topic/keyword"),
            types.BotCommand(command="site", description="Set website URL to crawl all videos"),
            types.BotCommand(command="quota", description="Set hourly speed & 24h daily limit"),
            types.BotCommand(command="stop", description="Stop ongoing download/upload & Auto-Mode"),
            types.BotCommand(command="clean", description="Clean server temporary storage"),
        ]
        await bot(functions.bots.SetBotCommandsRequest(
            scope=types.BotCommandScopeDefault(),
            lang_code="",
            commands=commands
        ))
        logger.info("Bot slash commands registered successfully!")
    except Exception as e:
        logger.error(f"Failed to register commands: {e}")


@bot.on(events.NewMessage(pattern="^/(start|admin)$", from_users=ADMIN_ID))
async def admin_cmd(event):
    state["waiting_for"] = None
    await event.respond(get_status_text(), buttons=get_admin_buttons())


@bot.on(events.NewMessage(pattern="^/status$", from_users=ADMIN_ID))
async def status_cmd(event):
    await event.respond(get_status_text(), buttons=get_admin_buttons())


@bot.on(events.NewMessage(pattern="^/fetch$", from_users=ADMIN_ID))
async def fetch_cmd(event):
    loop.create_task(run_batch_job(state["mode"], notify=True))


@bot.on(events.NewMessage(pattern="^/topic$", from_users=ADMIN_ID))
async def topic_cmd(event):
    state["waiting_for"] = "topic"
    await event.respond("✏️ Naya search topic likh kar bhejein (jaise: `viral reels 4k`):")


@bot.on(events.NewMessage(pattern="^/site$", from_users=ADMIN_ID))
async def site_cmd(event):
    state["waiting_for"] = "site"
    await event.respond("🌐 Video website ka link bhejein—bot us site ke saare videos ek-ek karke upload karega jab tak aap Stop na karein:")


@bot.on(events.NewMessage(pattern="^/quota$", from_users=ADMIN_ID))
async def quota_cmd(event):
    state["waiting_for"] = "hourly"
    await event.respond("⏱️ **1 ghante mein kitne videos** download/upload karne hain? Number likhein (jaise `35`):")


@bot.on(events.NewMessage(pattern="^/stop$", from_users=ADMIN_ID))
async def stop_cmd(event):
    state["stop_requested"] = True
    state["auto_fetch"] = False
    await event.respond("🛑 **Stop Command Received!** Ongoing process aur Auto-Mode band kar diya gaya hai.", buttons=get_admin_buttons())


@bot.on(events.NewMessage(pattern="^/clean$", from_users=ADMIN_ID))
async def clean_cmd(event):
    cleanup_downloads()
    await event.respond("🧹 Server temporary storage saaf kar diya gaya!", buttons=get_admin_buttons())


@bot.on(events.CallbackQuery)
async def callback_handler(event):
    if event.sender_id != ADMIN_ID:
        await event.answer("⛔ Unauthorized!", alert=True)
        return

    data = event.data.decode("utf-8")

    if data == "status":
        await event.edit(get_status_text(), buttons=get_admin_buttons())
        await event.answer("Live status updated!")

    elif data == "fetch_now":
        await event.answer("Starting batch...")
        loop.create_task(run_batch_job(state["mode"], notify=True))

    elif data == "set_topic":
        state["waiting_for"] = "topic"
        await event.respond("✏️ Naya topic/keyword likh kar bhejein:")
        await event.answer()

    elif data == "set_site":
        state["waiting_for"] = "site"
        await event.respond("🌐 Kisi bhi video website ka URL paste karein (bot us website ke saare videos continuously fetch karega):")
        await event.answer()

    elif data == "set_hourly":
        state["waiting_for"] = "hourly"
        await event.respond("⏱️ **1 ghante mein kitne videos** download & upload karne hain? Number likhein (jaise `30` ya `40`):")
        await event.answer()

    elif data == "set_daily":
        state["waiting_for"] = "daily"
        await event.respond("📅 **24 ghante mein total kitne videos** upload karne hain? Number likhein (jaise `200` ya `500`):")
        await event.answer()

    elif data == "toggle_auto":
        state["auto_fetch"] = not state["auto_fetch"]
        if state["auto_fetch"]:
            state["stop_requested"] = False
        await event.edit(get_status_text(), buttons=get_admin_buttons())
        await event.answer(f"Auto-Mode {'ON' if state['auto_fetch'] else 'OFF'}!")

    elif data == "toggle_mode":
        state["mode"] = "site" if state["mode"] == "topic" else "topic"
        await event.edit(get_status_text(), buttons=get_admin_buttons())
        await event.answer(f"Mode switched to {state['mode'].upper()}")

    elif data == "dl_link":
        state["waiting_for"] = "link"
        await event.respond("🔗 Koi bhi video ya website page link bhejein:")
        await event.answer()

    elif data == "stop_now":
        state["stop_requested"] = True
        state["auto_fetch"] = False
        await event.answer("🛑 Stopping process & turning OFF Auto-Mode...", alert=True)
        await event.edit(get_status_text(), buttons=get_admin_buttons())

    elif data == "clean_storage":
        cleanup_downloads()
        await event.edit(get_status_text(), buttons=get_admin_buttons())
        await event.answer("🧹 Storage Cleaned!", alert=True)


@bot.on(events.NewMessage(from_users=ADMIN_ID))
async def text_input_handler(event):
    text = event.raw_text.strip()
    if text.startswith("/"):
        return

    mode = state["waiting_for"]
    if not mode:
        return

    state["waiting_for"] = None

    if mode == "topic":
        state["topic"] = text
        state["mode"] = "topic"
        await event.respond(f"✅ Topic set ho gaya: `{text}`
Ab **Start / Fetch Now** ya **Auto-Mode ON** dabayein!", buttons=get_admin_buttons())

    elif mode == "site":
        if not text.startswith("http"):
            text = "https://" + text
        state["site_url"] = text
        state["mode"] = "site"
        state["visited_pages"].clear()
        state["page_queue"] = [text]
        state["auto_fetch"] = True
        state["stop_requested"] = False
        await event.respond(
            f"🌐 **Website Set & Auto-Mode ON!**
URL: `{text}`
Bot ab is website se videos continuously fetch karke group mein dalega jab tak aap **Stop Now** nahi dabate!",
            buttons=get_admin_buttons()
        )
        loop.create_task(run_batch_job("site", custom_target=text, notify=True))

    elif mode == "hourly":
        if text.isdigit() and 1 <= int(text) <= 200:
            state["hourly_target"] = int(text)
            await event.respond(f"✅ Speed set: **{text} videos / hour**!", buttons=get_admin_buttons())
        else:
            await event.respond("⚠️ 1 se 200 ke beech valid number dalein.")

    elif mode == "daily":
        if text.isdigit() and 1 <= int(text) <= 5000:
            state["daily_limit"] = int(text)
            await event.respond(f"✅ 24-Hour Limit set: **{text} videos / day**!", buttons=get_admin_buttons())
        else:
            await event.respond("⚠️ 1 se 5000 ke beech valid number dalein.")

    elif mode == "link":
        if not text.startswith("http"):
            text = "https://" + text
        loop.create_task(run_batch_job("single_link", custom_target=text, notify=True))


async def health_check(request):
    return web.Response(text="Auto Video Vault Pro is Running!")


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
    logger.info("Userbot connected!")
    await bot.start(bot_token=BOT_TOKEN)
    logger.info("Control Bot connected!")
    await register_bot_commands()
    loop.create_task(continuous_scheduler())
    await bot.run_until_disconnected()


if __name__ == "__main__":
    loop.run_until_complete(main())
