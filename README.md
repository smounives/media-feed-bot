# Media Feed Bot

[![Python >= 3.11](https://img.shields.io/badge/Python-%3E%3D%203.11-blue)](https://www.python.org/)
[![python-telegram-bot >= 20](https://img.shields.io/badge/python--telegram--bot-%3E%3D%2020-blue)](https://github.com/python-telegram-bot/python-telegram-bot)
[![License: GPL v3](https://img.shields.io/badge/License-GPL%20v3-blue)](https://www.gnu.org/licenses/gpl-3.0)

Universal media link parser & uploader bot for Telegram and Discord, forked from [simonsmh/telegram-bili-feed-helper](https://github.com/simonsmh/telegram-bili-feed-helper) and extended with `yt-dlp` multi-platform support.

## Features

- **Bilibili Native Parser**: Videos, Bangumi, Live, Audio, Opus/Dynamic, Articles, AV/BV/`b23.tv` short links, plus `/login` admin QR authentication.
- **Universal `yt-dlp` Parser**: Supports YouTube, X/Twitter, TikTok, Instagram, SoundCloud, Twitch, NetEase Cloud Music, and other `yt-dlp` extractors.
- **NetEase Cloud Music Enhancements**: Automatic `X-Real-IP` geo-bypass (`NETEASE_REAL_IP`), clear copyright/VIP unavailability messages, and interactive album track/full-album selection menu.
- **Admin Maintenance Commands**:
  - `/login`: Admin QR-code Bilibili login
  - `/ytlogin`: Admin SmartTube-style YouTube TV OAuth2 device-code authorization (`/ytlogin status`, `/ytlogin clear`)
  - `/ytdlp`: Admin check/persist/hot-reload `yt-dlp` & `yt-dlp-ejs` into `/app/data/ytdlp_pkg`
- **Multi-Channel**: Telegram (including Inline queries & Local Bot API up to 2GB) and Discord.

## Commands

- `/parse <url>` — Parse video, audio, or dynamic links
- `/video <quality> <url>` — Specify resolution (e.g. `720P`, `1080P`, `4K`)
- `/audio <url>` — Extract audio only
- `/file <url>` / `/cover <url>` — Download original file or cover image
- `/clear <url>` — Clear cached parse results
- `/tasks` / `/cancel` — Inspect or cancel active queue tasks

## Deployment

See [stack.env](stack.env) and [docker-compose.yml](docker-compose.yml).

## Credit

- Upstream project: [simonsmh/telegram-bili-feed-helper](https://github.com/simonsmh/telegram-bili-feed-helper)
- [yt-dlp](https://github.com/yt-dlp/yt-dlp)
- [Bilibili API](https://github.com/Nemo2011/bilibili-api)
