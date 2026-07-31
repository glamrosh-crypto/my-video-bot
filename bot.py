"""
Telegram Video Download Bot
----------------------------
- User sends a video URL
- Bot downloads it via yt-dlp on the server
- A single status message is edited live to show progress
  (download %, speed, ETA, then "Uploading...")
- Old status/prompt messages are deleted to keep the chat clean
- Final video is sent to the user, then temp files are removed

Requirements: see requirements.txt
Run: python bot.py   (set BOT_TOKEN env var first, or edit below)

IMPORTANT: Only use this to download content you have the legal right to
download (your own uploads, public domain material, openly licensed content,
or platforms that explicitly permit it). This bot will not and cannot bypass
DRM-protected streams (Netflix, Disney+, etc.).
"""

import os
import re
import time
import asyncio
import logging
import tempfile
import shutil
from pathlib import Path

import yt_dlp
import imageio_ffmpeg
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# --------------------------------------------------------------------------
# CONFIG
# --------------------------------------------------------------------------
BOT_TOKEN = os.environ.get("BOT_TOKEN", "PUT_YOUR_BOT_TOKEN_HERE")
DOWNLOAD_DIR = Path(tempfile.gettempdir()) / "tg_video_bot_downloads"
MAX_TELEGRAM_FILE_MB = 50  # Bots can only send files up to 50MB via normal API
PROGRESS_EDIT_INTERVAL = 3  # seconds between message edits (avoid rate limits)

DOWNLOAD_DIR.mkdir(exist_ok=True)

# imageio-ffmpeg ships a portable ffmpeg binary — no system install needed.
# This gives us a guaranteed working path to it on any host (Render, Fly.io, etc.)
FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("tg-video-bot")

URL_REGEX = re.compile(r"https?://\S+")


# --------------------------------------------------------------------------
# Per-chat state: tracks last bot message so we can delete/replace it
# --------------------------------------------------------------------------
class ChatState:
    def __init__(self):
        self.last_bot_message_id: int | None = None


chat_states: dict[int, ChatState] = {}


def get_state(chat_id: int) -> ChatState:
    if chat_id not in chat_states:
        chat_states[chat_id] = ChatState()
    return chat_states[chat_id]


async def clear_old_message(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    """Delete the previous bot status message, if any."""
    state = get_state(chat_id)
    if state.last_bot_message_id:
        try:
            await context.bot.delete_message(chat_id, state.last_bot_message_id)
        except Exception:
            pass  # already deleted / too old to delete, ignore
        state.last_bot_message_id = None


async def set_status(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str, replace=True
):
    """
    Send a new status message, deleting the previous one first (if replace=True).
    Returns the new message id.
    """
    state = get_state(chat_id)
    if replace:
        await clear_old_message(context, chat_id)
    msg = await context.bot.send_message(
        chat_id, text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )
    state.last_bot_message_id = msg.message_id
    return msg


async def edit_status(context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str):
    """Edit the existing status message in place instead of sending a new one."""
    state = get_state(chat_id)
    if not state.last_bot_message_id:
        await set_status(context, chat_id, text)
        return
    try:
        await context.bot.edit_message_text(
            chat_id=chat_id,
            message_id=state.last_bot_message_id,
            text=text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception:
        # message may be identical (edit fails) or deleted -> ignore
        pass


# --------------------------------------------------------------------------
# Progress bar helper
# --------------------------------------------------------------------------
def progress_bar(pct: float, width: int = 20) -> str:
    filled = int(width * pct / 100)
    return "█" * filled + "░" * (width - filled)


def format_bytes(n: float) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


# --------------------------------------------------------------------------
# Compression helper (used when downloaded file exceeds Telegram's limit)
# --------------------------------------------------------------------------
async def compress_video(filepath: Path, target_mb: int) -> Path:
    """
    Re-encode the video with ffmpeg to bring it under target_mb.
    Uses a simple two-pass bitrate calculation based on duration.
    Returns path to the new (smaller) file.
    """
    loop = asyncio.get_event_loop()
    out_path = filepath.with_name(filepath.stem + "_compressed.mp4")

    def probe_duration() -> float:
        """
        imageio-ffmpeg only bundles ffmpeg, not ffprobe, so we get duration
        by parsing ffmpeg's own stderr output instead.
        """
        import subprocess
        result = subprocess.run(
            [FFMPEG_PATH, "-i", str(filepath)],
            capture_output=True, text=True,
        )
        match = re.search(
            r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", result.stderr
        )
        if not match:
            return 0.0
        h, m, s = match.groups()
        return int(h) * 3600 + int(m) * 60 + float(s)

    def run_compress():
        import subprocess
        duration = probe_duration()
        if duration <= 0:
            duration = 60  # fallback guess

        # Leave headroom for audio + container overhead
        target_total_kbits = target_mb * 8192 * 0.92
        audio_kbps = 96
        video_kbps = max(int(target_total_kbits / duration - audio_kbps), 150)

        subprocess.run(
            [
                FFMPEG_PATH, "-y", "-i", str(filepath),
                "-c:v", "libx264", "-b:v", f"{video_kbps}k",
                "-preset", "fast",
                "-c:a", "aac", "-b:a", f"{audio_kbps}k",
                str(out_path),
            ],
            capture_output=True,
        )
        return out_path

    return await loop.run_in_executor(None, run_compress)


# --------------------------------------------------------------------------
# yt-dlp download logic
# --------------------------------------------------------------------------
async def download_video(url: str, chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> Path:
    loop = asyncio.get_event_loop()
    out_template = str(DOWNLOAD_DIR / f"{chat_id}_%(id)s.%(ext)s")

    last_edit_time = {"t": 0.0}

    def hook(d):
        if d["status"] == "downloading":
            now = time.time()
            if now - last_edit_time["t"] < PROGRESS_EDIT_INTERVAL:
                return
            last_edit_time["t"] = now

            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes", 0)
            pct = (downloaded / total * 100) if total else 0.0
            speed = d.get("speed") or 0
            eta = d.get("eta") or 0

            text = (
                "⬇️ <b>Downloading...</b>\n"
                f"<code>{progress_bar(pct)}</code> {pct:.1f}%\n"
                f"📦 {format_bytes(downloaded)} / {format_bytes(total) if total else '?'}\n"
                f"⚡ {format_bytes(speed)}/s   ⏳ {eta}s left"
            )
            asyncio.run_coroutine_threadsafe(
                edit_status(context, chat_id, text), loop
            )
        elif d["status"] == "finished":
            asyncio.run_coroutine_threadsafe(
                edit_status(context, chat_id, "✅ Download complete. Processing file..."),
                loop,
            )

    ydl_opts = {
        "outtmpl": out_template,
        "progress_hooks": [hook],
        "format": "best[ext=mp4]/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "ffmpeg_location": FFMPEG_PATH,
        "max_filesize": MAX_TELEGRAM_FILE_MB * 1024 * 1024 * 4,  # soft cap; hard check after
    }

    def run_download():
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            return Path(ydl.prepare_filename(info))

    filepath = await loop.run_in_executor(None, run_download)
    return filepath


# --------------------------------------------------------------------------
# Handlers
# --------------------------------------------------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Send me a video link and I'll download it and send it back to you here.\n\n"
        "⚠️ Only use this for content you have the right to download."
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    text = update.message.text or ""
    match = URL_REGEX.search(text)

    # delete the user's own link message too, to keep chat clean (optional)
    try:
        await update.message.delete()
    except Exception:
        pass

    if not match:
        await set_status(context, chat_id, "❌ That doesn't look like a valid URL.")
        return

    url = match.group(0)
    await set_status(context, chat_id, "🔎 Fetching video info...")

    filepath = None
    try:
        filepath = await download_video(url, chat_id, context)

        size_mb = filepath.stat().st_size / (1024 * 1024)
        if size_mb > MAX_TELEGRAM_FILE_MB:
            await edit_status(
                context,
                chat_id,
                f"⚠️ File is {size_mb:.1f}MB (limit is {MAX_TELEGRAM_FILE_MB}MB).\n"
                f"🗜️ Compressing to fit...",
            )
            compressed_path = await compress_video(filepath, MAX_TELEGRAM_FILE_MB - 2)
            if compressed_path.exists() and compressed_path.stat().st_size > 0:
                filepath.unlink(missing_ok=True)
                filepath = compressed_path
                size_mb = filepath.stat().st_size / (1024 * 1024)

            if size_mb > MAX_TELEGRAM_FILE_MB:
                await edit_status(
                    context,
                    chat_id,
                    f"❌ Still too large after compression ({size_mb:.1f}MB). "
                    f"Try a shorter clip or lower source quality.",
                )
                return

        await edit_status(context, chat_id, "📤 Uploading to Telegram...")

        with open(filepath, "rb") as f:
            await context.bot.send_video(
                chat_id=chat_id,
                video=f,
                caption=f"✅ Done: {filepath.name}",
                supports_streaming=True,
                read_timeout=120,
                write_timeout=120,
                connect_timeout=60,
            )

        # clear the "uploading..." status message once video is sent
        await clear_old_message(context, chat_id)

    except yt_dlp.utils.DownloadError as e:
        await edit_status(context, chat_id, f"❌ Download failed:\n<code>{str(e)[:300]}</code>")
    except Exception as e:
        log.exception("Unexpected error")
        await edit_status(context, chat_id, f"❌ Something went wrong:\n<code>{str(e)[:300]}</code>")
    finally:
        if filepath and filepath.exists():
            try:
                filepath.unlink()
            except Exception:
                pass


# --------------------------------------------------------------------------
# Entrypoint
# --------------------------------------------------------------------------
def main():
    if BOT_TOKEN == "PUT_YOUR_BOT_TOKEN_HERE":
        raise SystemExit(
            "Set your bot token first: export BOT_TOKEN='123456:ABC-yourtoken'"
        )

    app: Application = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    log.info("Bot started. Listening for messages...")
    app.run_polling()


if __name__ == "__main__":
    main()