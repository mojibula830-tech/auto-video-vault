import os
import re
import json
import signal
import asyncio
import logging
import subprocess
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
SUPER_ADMIN_ID = int(os.environ.get("ADMIN_ID", "0").strip())


def normalize_chat_id(raw_val: str) -> int:
    s = str(raw_val).strip()
    if not s or s == "0":
        return 0
    if s.startswith("100") and len(s) > 10:
        s = "-" + s
    return int(s)


DEFAULT_TARGET_ID = normalize_chat_id(os.environ.get("TARGET_GROUP_ID", "0"))

bot = TelegramClient("bot_session", API_ID, API_HASH, loop=loop)
userbot = TelegramClient(StringSession(STRING_SESSION), API_ID, API_HASH, loop=loop)

DOWNLOAD_DIR = "downloads"
CONFIG_FILE = "vault_config.json"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

state = {
    "target_id": DEFAULT_TARGET_ID,
    "target_title": "Not Checked Yet",
    "target_approved": False,       # Must be explicitly approved by SUPER_ADMIN_ID
    "pending_target_id": 0,
    "pending_target_title": "",
    "sub_admins": [],               # Optional sub-admins who CANNOT change channel
    "topic": "trending viral short video",
    "site_url": "",
    "mode": "topic",                # "topic" or "site"
    "auto_fetch": False,
    "hourly_target": 10,
    "daily_limit": 200,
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
    "waiting_for": None,
}

# Active handles for instant hard-kill on Stop
active_handles = {
    "batch_task": None,
    "upload_task": None,
    "dl_proc": None,
}


def is_super_admin(user_id: int) -> bool:
    return user_id == SUPER_ADMIN_ID


def is_authorized_admin(user_id: int) -> bool:
    return user_id == SUPER_ADMIN_ID or user_id in state["sub_admins"]


def load_saved_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("target_id"):
                state["target_id"] = int(data["target_id"])
            if data.get("target_title"):
                state["target_title"] = data["target_title"]
            if "target_approved" in data:
                state["target_approved"] = bool(data["target_approved"])
            if isinstance(data.get("sub_admins"), list):
                state["sub_admins"] = [int(x) for x in data["sub_admins"]]
            if data.get("topic"):
                state["topic"] = data["topic"]
            if data.get("site_url"):
                state["site_url"] = data["site_url"]
            if data.get("mode"):
                state["mode"] = data["mode"]
            if data.get("hourly_target"):
                state["hourly_target"] = int(data["hourly_target"])
            if data.get("daily_limit"):
                state["daily_limit"] = int(data["daily_limit"])
            logger.info(f"Loaded config. Approved Target: {state['target_id']} ({state['target_approved']})")
        except Exception as e:
            logger.error(f"Config load error: {e}")


def save_config():
    try:
        data = {
            "target_id": state["target_id"],
            "target_title": state["target_title"],
            "target_approved": state["target_approved"],
            "sub_admins": state["sub_admins"],
            "topic": state["topic"],
            "site_url": state["site_url"],
            "mode": state["mode"],
            "hourly_target": state["hourly_target"],
            "daily_limit": state["daily_limit"],
        }
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        logger.error(f"Config save error: {e}")


load_saved_config()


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


def kill_active_download_process():
    """Immediately kill any running yt-dlp subprocess and delete partial files."""
    proc = active_handles.get("dl_proc")
    if proc is not None:
        try:
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    proc.kill()
                logger.info("Killed active yt-dlp download subprocess immediately!")
        except Exception as e:
            logger.error(f"Error killing download subprocess: {e}")
        finally:
            active_handles["dl_proc"] = None


def trigger_instant_stop():
    """Hard-stop all downloading, uploading, and auto-fetch loops immediately."""
    state["stop_requested"] = True
    state["auto_fetch"] = False
    state["current_status"] = "🛑 Stopped Immediately"

    # 1. Kill active yt-dlp subprocess right away
    kill_active_download_process()

    # 2. Cancel ongoing Telegram upload task if running
    up_task = active_handles.get("upload_task")
    if up_task and not up_task.done():
        up_task.cancel()
        active_handles["upload_task"] = None

    # 3. Cancel main batch task if running
    b_task = active_handles.get("batch_task")
    if b_task and not b_task.done():
        b_task.cancel()
        active_handles["batch_task"] = None

    # 4. Wipe partial downloads from server disk
    cleanup_downloads()
    state["is_fetching"] = False


async def safe_edit(msg, text, buttons=None):
    if not msg:
        return
    try:
        await msg.edit(text, buttons=buttons)
    except Exception:
        pass


async def resolve_and_verify_target(raw_input: str):
    """Verify userbot access AND check that SUPER_ADMIN_ID is an admin/creator in that channel."""
    target_arg = raw_input.strip()
    if re.fullmatch(r"-?\d+", target_arg):
        target_arg = normalize_chat_id(target_arg)

    entity = await userbot.get_entity(target_arg)
    chat_id = getattr(entity, "id", 0)
    if isinstance(entity, types.Channel) and not str(chat_id).startswith("-100"):
        chat_id = int(f"-100{chat_id}")
    elif isinstance(entity, types.Chat) and chat_id > 0:
        chat_id = -chat_id

    title = getattr(entity, "title", None) or getattr(entity, "username", str(chat_id))

    try:
        perms = await userbot.get_permissions(entity, SUPER_ADMIN_ID)
        if not (perms.is_admin or perms.is_creator):
            raise PermissionError("Aap (Super Admin) is channel ke Admin nahi hain! Pehle khud ko Admin banayein.")
    except PermissionError:
        raise
    except Exception as e:
        raise PermissionError(f"Super Admin verification fail hui ({e}). Check karein ki aap is channel mein Admin hain.")

    return chat_id, title


async def crawl_website_links(start_url: str):
    if state["stop_requested"]:
        return []
    if not state["page_queue"] and start_url not in state["visited_pages"]:
        state["page_queue"].append(start_url)

    found_video_urls = []
    base_domain = urlparse(start_url).netloc

    headers = {
        "User-Agent": "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 Chrome/120.0.0.0 Mobile Safari/537.36"
    }

    video_regex = re.compile(r'https?://[^\s"\'<>]+?\.(?:mp4|m3u8)(?:\?[^\s"\'<>]*)?', re.IGNORECASE)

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

            if state["stop_requested"]:
                break

            direct_matches = video_regex.findall(html)
            for m in direct_matches:
                if "_TPL_" in m or "{{" in m or "%7B" in m:
                    continue
                if m not in state["uploaded_urls"] and m not in found_video_urls:
                    found_video_urls.append(m)

            soup = BeautifulSoup(html, "html.parser")
            for a in soup.find_all("a", href=True):
                full_url = urljoin(current_page, a["href"]).split("#")[0]
                if "_TPL_" in full_url:
                    continue
                parsed = urlparse(full_url)
                if parsed.netloc != base_domain:
                    continue
                if full_url in state["uploaded_urls"]:
                    continue

                lower = full_url.lower()
                if any(k in lower for k in ["/video", "/watch", "/v/", "/embed", "/play", "/view", ".mp4"]):
                    if full_url not in found_video_urls:
                        found_video_urls.append(full_url)
                elif full_url not in state["visited_pages"] and full_url not in state["page_queue"]:
                    if len(state["page_queue"]) < 100:
                        state["page_queue"].append(full_url)

            if current_page not in state["uploaded_urls"] and current_page not in found_video_urls:
                found_video_urls.insert(0, current_page)

    return found_video_urls


def extract_entries_sync(target: str):
    if state["stop_requested"]:
        return []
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


def download_single_subprocess_sync(video_url: str):
    """Run yt-dlp in an isolated OS process group so Stop kills it within milliseconds."""
    if state["stop_requested"]:
        return None

    cleanup_downloads()
    out_template = os.path.join(DOWNLOAD_DIR, "%(id)s.%(ext)s")
    fmt = "bestvideo[vcodec^=avc1][height<=720][ext=mp4]+bestaudio[ext=m4a]/best[vcodec^=avc1][height<=720][ext=mp4]/best[height<=720][ext=mp4]/best"

    cmd = [
        "yt-dlp",
        "-f", fmt,
        "--merge-output-format", "mp4",
        "--no-playlist",
        "--max-filesize", "450M",
        "--no-warnings",
        "--quiet",
        "--print", "after_move:filepath",
        "--print", "title",
        "-o", out_template,
        video_url,
    ]

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        active_handles["dl_proc"] = proc

        stdout, stderr = proc.communicate(timeout=180)
        active_handles["dl_proc"] = None

        if state["stop_requested"] or proc.returncode != 0:
            cleanup_downloads()
            return None

        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        # Find downloaded file in DOWNLOAD_DIR
        files = [
            os.path.join(DOWNLOAD_DIR, f)
            for f in os.listdir(DOWNLOAD_DIR)
            if os.path.isfile(os.path.join(DOWNLOAD_DIR, f)) and not f.endswith(".part")
        ]
        if not files:
            return None

        final_path = max(files, key=os.path.getsize)
        title = lines[0] if lines and not lines[0].startswith(DOWNLOAD_DIR) else os.path.splitext(os.path.basename(final_path))[0]
        if "_TPL_" in title:
            cleanup_downloads()
            return None

        return {
            "path": final_path,
            "title": title,
            "url": video_url,
        }
    except subprocess.TimeoutExpired:
        kill_active_download_process()
        cleanup_downloads()
        return None
    except Exception as e:
        logger.error(f"Subprocess download error for {video_url}: {e}")
        kill_active_download_process()
        cleanup_downloads()
        return None


async def process_video_list(urls: list, status_msg, max_to_upload: int):
    curr_loop = asyncio.get_running_loop()
    uploaded = 0

    for idx, url in enumerate(urls, start=1):
        if state["stop_requested"]:
            break

        if not state["target_approved"] or not state["target_id"]:
            state["current_status"] = "Waiting for Super Admin Channel Approval"
            await safe_edit(status_msg, "🔒 **Upload Paused:** Target Channel par Super Admin ka approval nahi hai! `/channel` se approve karein.")
            break

        reset_daily_counter_if_needed()
        if state["uploaded_today"] >= state["daily_limit"]:
            state["current_status"] = "Daily 24h limit reached"
            await safe_edit(status_msg, f"⏸️ **24-Hour Limit ({state['daily_limit']} videos) poori ho gayi!** Kal automatic reset hoga.")
            break

        if uploaded >= max_to_upload:
            break

        if url in state["uploaded_urls"] or "_TPL_" in url:
            continue

        state["current_status"] = f"Downloading ({uploaded + 1}/{max_to_upload})"
        await safe_edit(
            status_msg,
            f"⏳ **Progress [{uploaded + 1}/{max_to_upload}]**\n"
            f"📥 **Status:** Downloading video...\n"
            f"🔗 `{url[:55]}...`",
            buttons=[[Button.inline("🛑 Stop Now", b"stop_now")]]
        )

        item = await curr_loop.run_in_executor(None, download_single_subprocess_sync, url)

        if state["stop_requested"]:
            cleanup_downloads()
            break

        if not item:
            state["uploaded_urls"].add(url)
            continue

        filepath = item["path"]
        try:
            state["current_status"] = f"Uploading ({uploaded + 1}/{max_to_upload})"
            await safe_edit(
                status_msg,
                f"⬆️ **Progress [{uploaded + 1}/{max_to_upload}]**\n"
                f"📤 **Status:** Uploading to `{state['target_title']}`...\n"
                f"🎬 `{item['title'][:50]}`",
                buttons=[[Button.inline("🛑 Stop Now", b"stop_now")]]
            )

            caption = f"🎬 **{item['title']}**"
            upload_coro = userbot.send_file(
                state["target_id"],
                filepath,
                caption=caption,
                supports_streaming=True,
            )
            up_task = asyncio.create_task(upload_coro)
            active_handles["upload_task"] = up_task
            await asyncio.wait_for(up_task, timeout=240)
            active_handles["upload_task"] = None

            if state["stop_requested"]:
                break

            state["uploaded_urls"].add(url)
            state["uploaded_urls"].add(item["url"])
            state["total_uploaded"] += 1
            state["uploaded_today"] += 1
            uploaded += 1
            state["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        except asyncio.CancelledError:
            logger.info("Upload cancelled immediately by Stop button!")
            break
        except asyncio.TimeoutError:
            logger.error(f"Upload timeout for {item['title']}")
            state["uploaded_urls"].add(url)
            continue
        except Exception as e:
            if state["stop_requested"]:
                break
            logger.error(f"Upload failed: {e}")
            await bot.send_message(
                SUPER_ADMIN_ID,
                f"❌ **Channel Upload Error:** `{e}`\n"
                f"Target: `{state['target_title']}` (`{state['target_id']}`)"
            )
            break
        finally:
            active_handles["upload_task"] = None
            if os.path.exists(filepath):
                os.remove(filepath)
            cleanup_downloads()

        if uploaded < max_to_upload and not state["stop_requested"]:
            delay = max(5, int(3600 / max(1, state["hourly_target"])) - 15)
            delay = min(delay, 120)
            state["current_status"] = f"Waiting {delay}s before next video"
            await safe_edit(
                status_msg,
                f"✅ **Uploaded [{uploaded}/{max_to_upload}] to `{state['target_title']}`!**\n"
                f"⏱️ Agla video `{delay}s` mein download hoga...\n"
                f"📊 Today: `{state['uploaded_today']}/{state['daily_limit']}`",
                buttons=[[Button.inline("🛑 Stop Now", b"stop_now")]]
            )
            for _ in range(delay):
                if state["stop_requested"]:
                    break
                await asyncio.sleep(1)

    return uploaded


async def run_batch_job(mode: str, custom_target: str = None, notify_chat_id: int = None):
    notify_id = notify_chat_id or SUPER_ADMIN_ID
    if state["is_fetching"]:
        await bot.send_message(notify_id, "⏳ Ek task pehle se chal raha hai! Pehle use complete hone dein ya `/stop` dabayein.")
        return

    if not state["target_id"] or not state["target_approved"]:
        await bot.send_message(
            notify_id,
            "🔒 **Channel Approved Nahi Hai!**\n"
            "Pehle Super Admin ko `/channel` bhej kar apna Channel verify aur **✅ Approve** karna hoga."
        )
        return

    state["is_fetching"] = True
    state["stop_requested"] = False
    status_msg = await bot.send_message(
        notify_id,
        f"🚀 **Task Shuru Ho Gaya!**\n📢 Target: `{state['target_title']}`\n🔍 Videos search/scan kiye ja rahe hain...",
        buttons=[[Button.inline("🛑 Stop Now", b"stop_now")]]
    )

    try:
        curr_loop = asyncio.get_running_loop()

        if mode == "single_link" and custom_target:
            entries = await curr_loop.run_in_executor(None, extract_entries_sync, custom_target)
            if state["stop_requested"]:
                return
            urls = []
            for e in entries:
                u = e.get("webpage_url") or e.get("url")
                if u:
                    urls.append(u)
            if len(urls) <= 1 and not state["stop_requested"]:
                crawled = await crawl_website_links(custom_target)
                for u in crawled:
                    if u not in urls:
                        urls.append(u)
            uploaded = await process_video_list(urls, status_msg, max_to_upload=state["hourly_target"])
            if not state["stop_requested"]:
                await safe_edit(status_msg, f"✅ **Link Task Complete!** Total `{uploaded}` videos `{state['target_title']}` mein upload hue.")

        elif mode == "site":
            target_site = custom_target or state["site_url"]
            if not target_site:
                await safe_edit(status_msg, "⚠️ Pehle **Set Website** se kisi video website ka link set karein.")
                return
            urls = await crawl_website_links(target_site)
            if state["stop_requested"]:
                return
            if not urls:
                await safe_edit(status_msg, "⚠️ Is website par aur naye playable videos nahi mile.")
                return
            uploaded = await process_video_list(urls, status_msg, max_to_upload=state["hourly_target"])
            if not state["stop_requested"]:
                await safe_edit(status_msg, f"✅ **Website Batch Complete!** `{uploaded}` videos `{state['target_title']}` mein upload hue.")

        else:  # "topic" mode
            query = custom_target or state["topic"]
            fetch_count = max(state["hourly_target"] + 10, 45)
            search_target = f"ytsearch{fetch_count}:{query}"
            entries = await curr_loop.run_in_executor(None, extract_entries_sync, search_target)
            if state["stop_requested"]:
                return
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
                await safe_edit(status_msg, f"✅ **Topic Batch Complete!** `{uploaded}` videos `{state['target_title']}` mein upload hue.")

    except asyncio.CancelledError:
        logger.info("Batch task cancelled immediately by Stop button!")
        await safe_edit(status_msg, "🛑 **Instant Stop!** Downloading/Uploading turant rok di gayi hai aur Auto-Mode OFF kar diya gaya hai.")
    finally:
        kill_active_download_process()
        cleanup_downloads()
        active_handles["batch_task"] = None
        active_handles["upload_task"] = None
        state["is_fetching"] = False
        if state["stop_requested"]:
            state["current_status"] = "🛑 Stopped Immediately"
            await safe_edit(status_msg, "🛑 **Instant Stop!** Downloading/Uploading turant rok di gayi hai aur Auto-Mode OFF kar diya gaya hai.")
        else:
            state["current_status"] = "Idle (Ready)"


def start_batch_background(mode: str, custom_target: str = None, notify_chat_id: int = None):
    state["stop_requested"] = False
    task = loop.create_task(run_batch_job(mode, custom_target=custom_target, notify_chat_id=notify_chat_id))
    active_handles["batch_task"] = task
    return task


async def continuous_scheduler():
    while True:
        await asyncio.sleep(10)
        reset_daily_counter_if_needed()
        if state["auto_fetch"] and state["target_approved"] and not state["is_fetching"] and not state["stop_requested"]:
            if state["uploaded_today"] < state["daily_limit"]:
                start_batch_background(state["mode"], notify_chat_id=SUPER_ADMIN_ID)
                await asyncio.sleep(15)


def get_admin_buttons(viewer_id: int):
    auto_label = "🟢 Auto-Mode: ON" if state["auto_fetch"] else "🔴 Auto-Mode: OFF"
    mode_label = f"⚙️ Mode: {state['mode'].upper()}"
    rows = [
        [Button.inline("📊 Live Status", b"status"), Button.inline("🚀 Start / Fetch Now", b"fetch_now")],
    ]
    if is_super_admin(viewer_id):
        rows.append([Button.inline("📢 Set / Approve Channel 🔒", b"set_target"), Button.inline("👥 Manage Sub-Admins", b"manage_subs")])
    rows.extend([
        [Button.inline("✏️ Set Topic", b"set_topic"), Button.inline("🌐 Set Website (All Videos)", b"set_site")],
        [Button.inline("⏱️ Hourly Speed", b"set_hourly"), Button.inline("📅 24h Daily Limit", b"set_daily")],
        [Button.inline(auto_label, b"toggle_auto"), Button.inline(mode_label, b"toggle_mode")],
        [Button.inline("🔗 Single Link", b"dl_link"), Button.inline("🛑 Stop Now", b"stop_now")],
        [Button.inline("🧹 Clean Storage", b"clean_storage")],
    ])
    return rows


def get_status_text(viewer_id: int):
    reset_daily_counter_if_needed()
    storage_files = len(os.listdir(DOWNLOAD_DIR))
    site_display = state["site_url"] if state["site_url"] else "Not Set"
    approval_badge = "✅ APPROVED & LOCKED" if state["target_approved"] else "🔒 NOT APPROVED (Blocked)"
    role_label = "👑 Super Admin (Owner)" if is_super_admin(viewer_id) else "👤 Sub-Admin (Restricted)"
    return (
        "🤖 **Auto Video Vault Pro — Control Panel**\n\n"
        f"• **Your Role:** `{role_label}`\n"
        f"• **Target Channel:** `{state['target_title']}` (`{state['target_id']}`)\n"
        f"• **Channel Status:** `{approval_badge}`\n"
        f"• **Current Activity:** `{state['current_status']}`\n"
        f"• **Active Mode:** `{state['mode'].upper()}`\n"
        f"• **Auto-Mode:** `{'ON (Continuous)' if state['auto_fetch'] else 'OFF'}`\n"
        f"• **Topic:** `{state['topic']}`\n"
        f"• **Website URL:** `{site_display}`\n"
        f"• **Speed Target:** `{state['hourly_target']} videos / hour`\n"
        f"• **24h Quota:** `{state['uploaded_today']} / {state['daily_limit']} videos`\n"
        f"• **Total Uploaded:** `{state['total_uploaded']} videos`\n"
        f"• **Last Upload:** `{state['last_run']}`\n"
        f"• **Server Temp Files:** `{storage_files}`"
    )


async def register_bot_commands():
    try:
        commands = [
            types.BotCommand(command="admin", description="Open Admin Control Panel"),
            types.BotCommand(command="channel", description="[Super Admin Only] Set & Approve Target Channel"),
            types.BotCommand(command="status", description="Check live download & upload progress"),
            types.BotCommand(command="fetch", description="Start fetching videos immediately"),
            types.BotCommand(command="topic", description="Set video search topic/keyword"),
            types.BotCommand(command="site", description="Set website URL to crawl all videos"),
            types.BotCommand(command="quota", description="Set hourly speed & 24h daily limit"),
            types.BotCommand(command="stop", description="INSTANT STOP all downloads, uploads & Auto-Mode"),
            types.BotCommand(command="clean", description="Clean server temporary storage"),
        ]
        await bot(functions.bots.SetBotCommandsRequest(
            scope=types.BotCommandScopeDefault(),
            lang_code="",
            commands=commands
        ))
    except Exception as e:
        logger.error(f"Failed to register commands: {e}")


@bot.on(events.NewMessage(pattern="^/(start|admin)$"))
async def admin_cmd(event):
    if not is_authorized_admin(event.sender_id):
        await event.respond("⛔ Unauthorized! Yeh private bot hai.")
        return
    state["waiting_for"] = None
    await event.respond(get_status_text(event.sender_id), buttons=get_admin_buttons(event.sender_id))


@bot.on(events.NewMessage(pattern="^/channel$"))
async def channel_cmd(event):
    if not is_super_admin(event.sender_id):
        await event.respond("🔒 **Access Denied!** Sirf **Super Admin (Owner)** hi Target Channel set ya approve kar sakta hai. Koi dusra admin yeh nahi kar sakta.")
        return
    state["waiting_for"] = "target"
    await event.respond(
        "📢 **Super Admin Channel Setup:**\n\n"
        "1. Kisi bhi Private/Public Channel ki **ID (`-100xxxxxxxxxx`)** bhejein, **YA**\n"
        "2. Us Channel ka koi bhi ek message **yahan Forward** kar dein.\n\n"
        "*(Bot verify karega ki aap us Channel ke Admin hain, aur phir aapse final **✅ Approve** button maangega.)*"
    )


@bot.on(events.NewMessage(pattern="^/status$"))
async def status_cmd(event):
    if not is_authorized_admin(event.sender_id):
        return
    await event.respond(get_status_text(event.sender_id), buttons=get_admin_buttons(event.sender_id))


@bot.on(events.NewMessage(pattern="^/fetch$"))
async def fetch_cmd(event):
    if not is_authorized_admin(event.sender_id):
        return
    start_batch_background(state["mode"], notify_chat_id=event.sender_id)


@bot.on(events.NewMessage(pattern="^/topic$"))
async def topic_cmd(event):
    if not is_authorized_admin(event.sender_id):
        return
    state["waiting_for"] = "topic"
    await event.respond("✏️ Naya search topic likh kar bhejein (jaise: `viral reels 4k`):")


@bot.on(events.NewMessage(pattern="^/site$"))
async def site_cmd(event):
    if not is_authorized_admin(event.sender_id):
        return
    state["waiting_for"] = "site"
    await event.respond("🌐 Video website ka link bhejein:")


@bot.on(events.NewMessage(pattern="^/quota$"))
async def quota_cmd(event):
    if not is_authorized_admin(event.sender_id):
        return
    state["waiting_for"] = "hourly"
    await event.respond("⏱️ **1 ghante mein kitne videos** download/upload karne hain? Number likhein (jaise `35`):")


@bot.on(events.NewMessage(pattern="^/stop$"))
async def stop_cmd(event):
    if not is_authorized_admin(event.sender_id):
        return
    trigger_instant_stop()
    await event.respond(
        "🛑 **INSTANT STOP EXECUTED!**\n\n"
        "• Chal raha download process turant kill kar diya gaya hai.\n"
        "• Upload aur Auto-Mode band kar diya gaya hai.\n"
        "• Ab koi bhi video download nahi hoga jab tak aap khud Start nahi karte.",
        buttons=get_admin_buttons(event.sender_id)
    )


@bot.on(events.NewMessage(pattern="^/clean$"))
async def clean_cmd(event):
    if not is_authorized_admin(event.sender_id):
        return
    cleanup_downloads()
    await event.respond("🧹 Server storage saaf kar diya gaya!", buttons=get_admin_buttons(event.sender_id))


@bot.on(events.CallbackQuery)
async def callback_handler(event):
    uid = event.sender_id
    if not is_authorized_admin(uid):
        await event.answer("⛔ Unauthorized!", alert=True)
        return

    data = event.data.decode("utf-8")

    if data in ("set_target", "approve_target", "reject_target", "manage_subs", "add_sub", "clear_subs"):
        if not is_super_admin(uid):
            await event.answer("🔒 Sirf Super Admin (Owner) hi yeh badal sakta hai!", alert=True)
            return

    if data == "status":
        await event.edit(get_status_text(uid), buttons=get_admin_buttons(uid))
        await event.answer("Status refreshed!")

    elif data == "fetch_now":
        await event.answer("Starting batch...")
        start_batch_background(state["mode"], notify_chat_id=uid)

    elif data == "set_target":
        state["waiting_for"] = "target"
        await event.respond(
            "📢 **Naya Channel Set Karein (Super Admin Only):**\n\n"
            "• Channel ki **ID (`-100xxxxxxxxxx`)** paste karein, **YA**\n"
            "• Us Channel ka koi message **yahan Forward** kar dein!"
        )
        await event.answer()

    elif data == "approve_target":
        if not state["pending_target_id"]:
            await event.answer("⚠️ Koi pending channel approval ke liye nahi hai.", alert=True)
            return
        state["target_id"] = state["pending_target_id"]
        state["target_title"] = state["pending_target_title"]
        state["target_approved"] = True
        state["pending_target_id"] = 0
        state["pending_target_title"] = ""
        save_config()
        await event.edit(
            f"✅ **Channel Approved & Locked by Super Admin!**\n\n"
            f"• **Channel:** `{state['target_title']}`\n"
            f"• **ID:** `{state['target_id']}`\n\n"
            f"Ab sirf isi approved channel mein videos upload honge. Koi dusra admin ise change nahi kar sakta!",
            buttons=get_admin_buttons(uid)
        )
        await event.answer("✅ Channel Approved!")

    elif data == "reject_target":
        state["pending_target_id"] = 0
        state["pending_target_title"] = ""
        await event.edit("❌ **Channel Request Cancelled!** Purana channel hi active rahega.", buttons=get_admin_buttons(uid))
        await event.answer("Cancelled")

    elif data == "manage_subs":
        subs_str = ", ".join(str(x) for x in state["sub_admins"]) if state["sub_admins"] else "None"
        await event.respond(
            f"👥 **Sub-Admin Management (Super Admin Only)**\n\n"
            f"• **Current Sub-Admins:** `{subs_str}`\n"
            f"• *(Note: Sub-admins sirf videos fetch/stop kar sakte hain, woh Target Channel kabhi change nahi kar sakte.)*",
            buttons=[
                [Button.inline("➕ Add Sub-Admin", b"add_sub"), Button.inline("🗑️ Remove All Sub-Admins", b"clear_subs")],
                [Button.inline("🔙 Back to Panel", b"status")]
            ]
        )
        await event.answer()

    elif data == "add_sub":
        state["waiting_for"] = "add_subadmin"
        await event.respond("👤 Jis user ko Sub-Admin banana hai uski numeric **Telegram User ID** bhejein (woh Channel change nahi kar payega):")
        await event.answer()

    elif data == "clear_subs":
        state["sub_admins"] = []
        save_config()
        await event.answer("🗑️ Saare Sub-Admins hata diye gaye!", alert=True)
        await event.edit(get_status_text(uid), buttons=get_admin_buttons(uid))

    elif data == "set_topic":
        state["waiting_for"] = "topic"
        await event.respond("✏️ Naya topic/keyword likh kar bhejein:")
        await event.answer()

    elif data == "set_site":
        state["waiting_for"] = "site"
        await event.respond("🌐 Kisi bhi video website ka URL paste karein:")
        await event.answer()

    elif data == "set_hourly":
        state["waiting_for"] = "hourly"
        await event.respond("⏱️ **1 ghante mein kitne videos** upload karne hain? Number likhein (jaise `30` ya `40`):")
        await event.answer()

    elif data == "set_daily":
        state["waiting_for"] = "daily"
        await event.respond("📅 **24 ghante mein total kitne videos** upload karne hain? Number likhein (jaise `200` ya `500`):")
        await event.answer()

    elif data == "toggle_auto":
        state["auto_fetch"] = not state["auto_fetch"]
        if state["auto_fetch"]:
            state["stop_requested"] = False
        else:
            trigger_instant_stop()
        await event.edit(get_status_text(uid), buttons=get_admin_buttons(uid))
        await event.answer(f"Auto-Mode {'ON' if state['auto_fetch'] else 'OFF (Stopped)'}!")

    elif data == "toggle_mode":
        state["mode"] = "site" if state["mode"] == "topic" else "topic"
        await event.edit(get_status_text(uid), buttons=get_admin_buttons(uid))
        await event.answer(f"Mode switched to {state['mode'].upper()}")

    elif data == "dl_link":
        state["waiting_for"] = "link"
        await event.respond("🔗 Koi bhi video ya website page link bhejein:")
        await event.answer()

    elif data == "stop_now":
        trigger_instant_stop()
        await event.answer("🛑 INSTANT STOP! Download aur Auto-Mode turant band ho gaya!", alert=True)
        await event.edit(
            "🛑 **INSTANT STOP EXECUTED!**\n\n"
            "• Chal raha download process turant kill kar diya gaya hai.\n"
            "• Upload aur Auto-Mode band kar diya gaya hai.\n"
            "• Ab koi bhi video download nahi hoga.",
            buttons=get_admin_buttons(uid)
        )

    elif data == "clean_storage":
        cleanup_downloads()
        await event.edit(get_status_text(uid), buttons=get_admin_buttons(uid))
        await event.answer("🧹 Storage Cleaned!", alert=True)


async def handle_channel_candidate(event, candidate_str: str):
    if not is_super_admin(event.sender_id):
        await event.respond("🔒 Sirf Super Admin hi channel change kar sakta hai!")
        return

    try:
        cid, title = await resolve_and_verify_target(candidate_str)
        state["pending_target_id"] = cid
        state["pending_target_title"] = title
        await event.respond(
            f"🔐 **Super Admin Channel Verification & Approval**\n\n"
            f"• **Channel Name:** `{title}`\n"
            f"• **Channel ID:** `{cid}`\n"
            f"• **Admin Check:** `Verified (You are Admin)`\n\n"
            f"Kya aap is channel ko approve karte hain? Jab tak aap **Approve** nahi karenge, upload shuru nahi hoga:",
            buttons=[
                [Button.inline("✅ Approve & Lock Channel", b"approve_target")],
                [Button.inline("❌ Cancel", b"reject_target")]
            ]
        )
    except Exception as e:
        await event.respond(
            f"❌ **Channel Verify Nahi Ho Paya:** `{e}`\n\n"
            f"• Check karein ki aap khud (`{SUPER_ADMIN_ID}`) us channel mein **Admin** hain.\n"
            f"• Sahi format: `-100xxxxxxxxxx`, `@username`, ya us channel ka message yahan **Forward** karein."
        )


@bot.on(events.NewMessage)
async def text_input_handler(event):
    uid = event.sender_id
    if not is_authorized_admin(uid):
        return

    if state["waiting_for"] == "target" and is_super_admin(uid) and event.fwd_from and event.fwd_from.from_id:
        peer = event.fwd_from.from_id
        raw_cid = getattr(peer, "channel_id", None) or getattr(peer, "chat_id", None)
        if raw_cid:
            full_id = f"-100{raw_cid}" if getattr(peer, "channel_id", None) else f"-{raw_cid}"
            state["waiting_for"] = None
            await handle_channel_candidate(event, full_id)
            return

    text = (event.raw_text or "").strip()
    if not text or text.startswith("/"):
        return

    mode = state["waiting_for"]
    if not mode:
        return

    state["waiting_for"] = None

    if mode == "target":
        await handle_channel_candidate(event, text)

    elif mode == "add_subadmin":
        if not is_super_admin(uid):
            return
        if text.isdigit() and int(text) != SUPER_ADMIN_ID:
            sub_id = int(text)
            if sub_id not in state["sub_admins"]:
                state["sub_admins"].append(sub_id)
                save_config()
            await event.respond(
                f"✅ Sub-Admin (`{sub_id}`) add kar diya gaya!\n"
                f"🔒 **Security Active:** Woh sirf videos fetch/stop kar sakta hai, Target Channel badalne ka adhikar sirf aapke paas hai.",
                buttons=get_admin_buttons(uid)
            )
        else:
            await event.respond("⚠️ Valid numeric User ID dalein.")

    elif mode == "topic":
        state["topic"] = text
        state["mode"] = "topic"
        save_config()
        await event.respond(f"✅ Topic set ho gaya: `{text}`", buttons=get_admin_buttons(uid))

    elif mode == "site":
        if not text.startswith("http"):
            text = "https://" + text
        state["site_url"] = text
        state["mode"] = "site"
        state["visited_pages"].clear()
        state["page_queue"] = [text]
        state["auto_fetch"] = True
        state["stop_requested"] = False
        save_config()
        await event.respond(
            f"🌐 **Website Set & Auto-Mode ON!**\nURL: `{text}`\nApproved Channel: `{state['target_title']}`",
            buttons=get_admin_buttons(uid)
        )
        start_batch_background("site", custom_target=text, notify_chat_id=uid)

    elif mode == "hourly":
        if text.isdigit() and 1 <= int(text) <= 200:
            state["hourly_target"] = int(text)
            save_config()
            await event.respond(f"✅ Speed set: **{text} videos / hour**!", buttons=get_admin_buttons(uid))
        else:
            await event.respond("⚠️ 1 se 200 ke beech valid number dalein.")

    elif mode == "daily":
        if text.isdigit() and 1 <= int(text) <= 5000:
            state["daily_limit"] = int(text)
            save_config()
            await event.respond(f"✅ 24-Hour Limit set: **{text} videos / day**!", buttons=get_admin_buttons(uid))
        else:
            await event.respond("⚠️ 1 se 5000 ke beech valid number dalein.")

    elif mode == "link":
        if not text.startswith("http"):
            text = "https://" + text
        start_batch_background("single_link", custom_target=text, notify_chat_id=uid)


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
    if state["target_id"]:
        try:
            cid, title = await resolve_and_verify_target(str(state["target_id"]))
            state["target_id"] = cid
            state["target_title"] = title
            state["target_approved"] = True
            save_config()
        except Exception as e:
            state["target_approved"] = False
            logger.warning(f"Initial target requires Super Admin approval: {e}")
    await register_bot_commands()
    loop.create_task(continuous_scheduler())
    await bot.run_until_disconnected()


if __name__ == "__main__":
    loop.run_until_complete(main())
