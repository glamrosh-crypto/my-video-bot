# Telegram Video Download Bot

Downloads a video from a user-supplied URL using `yt-dlp`, shows a live
progress bar in Telegram (editing one message instead of spamming), then
uploads the finished video and cleans up.

## Setup

1. **Create a bot** via [@BotFather](https://t.me/BotFather) on Telegram → `/newbot` → copy the token it gives you.

2. **Install dependencies** (Python 3.10+ recommended):
   ```bash
   cd tg-video-bot
   python -m venv venv
   source venv/bin/activate      # Windows: venv\Scripts\activate
   pip install -r requirements.txt
   ```

3. **Install ffmpeg** (yt-dlp needs it to merge video+audio streams):
   - Mac: `brew install ffmpeg`
   - Ubuntu/Debian: `sudo apt install ffmpeg`
   - Windows: download from ffmpeg.org and add to PATH

4. **Set your bot token**:
   ```bash
   export BOT_TOKEN="123456789:AAExampleTokenFromBotFather"
   ```

5. **Run it**:
   ```bash
   python bot.py
   ```

6. Open Telegram, find your bot, send `/start`, then paste any video URL.

## How the "clean chat" behavior works
- Every time the bot posts a status update, it edits the **same** message
  (download %, speed, ETA) rather than sending new ones — no spam.
- When a new download starts, any leftover status message from the previous
  job is deleted first.
- The user's own link message is deleted immediately after being read, to
  keep the chat tidy.
- Once the final video is uploaded, the "Uploading..." status message is
  deleted, leaving just the video itself in the chat.

## Limits & notes
- **50MB file size limit**: this is a hard limit for regular Telegram bots
  sending files via the standard Bot API. Local Bot API server setups can
  raise this to 2GB, but that requires running your own Bot API server
  (not covered here).
- **Format**: defaults to best available `mp4`, falling back to yt-dlp's
  `best` if no mp4 stream exists.
- **Legal use only**: this bot works on any site yt-dlp supports, but you
  are responsible for only downloading content you have the right to
  download (your own uploads, public domain, openly licensed content, or
  platforms that explicitly permit downloading). It will not bypass
  DRM-protected streams (Netflix, Disney+, etc.) — those will simply fail.

## Optional improvements you may want to add
- A queue system if multiple users can use the bot at once (currently a
  single download blocks that chat until finished, but different chats run
  concurrently since each `handle_message` call is independent).
- `/cancel` command to abort an in-progress download.
- Format/quality selection via inline buttons before downloading.
- Automatic video compression (via ffmpeg) if the file exceeds 50MB.
