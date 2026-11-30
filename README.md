# VK (`@dom_na_lesnoy`) to Telegram 24×7 Automation

Monitors the VK community **Дом на Лесной** (`@dom_na_lesnoy`) every 5 minutes via GitHub Actions and sends new videos/clips to Telegram.

## How It Works
- Fetches recent wall video/clip attachments (`wall.get`) and channel videos (`video.get`) via the VK API (`VK_TOKEN`).
- Downloads the video with `yt-dlp` (`--no-write-subs`) and automatically compresses videos over 49 MB below 45 MB with `ffmpeg` (`libx264`, `aac`, `-movflags +faststart`).
- Falls back to sending a direct VK link message if a video exceeds Telegram's 50 MB limit after compression or cannot be downloaded.
- Tracks the last 200 sent video IDs in `posted_ids.json` and auto-commits updates on GitHub Actions.

## Required GitHub Repository Secrets
- `TG_BOT_TOKEN` — Telegram Bot token
- `TG_CHAT_ID` — Destination Telegram chat ID
- `VK_TARGETS` — VK page URL or handle (e.g. `https://vk.com/dom_na_lesnoy`)
- `VK_TOKEN` — VK API access token
- `VK_COOKIES` *(optional)* — Netscape-format cookies if needed for age/auth-restricted `vkvideo.ru` downloads
