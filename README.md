# MEGA → Telegram Uploader Bot

A Telegram bot that takes MEGA file or folder links and uploads the videos to your Telegram channels as
**playable videos** (not documents), up to 2 GB per file (4 GB with a Premium uploader account).
Larger files are split automatically.

## Features

- MEGA file links and folder links (sub-folders included), with a preview (file count, size per folder) before anything starts
- Several MEGA accounts: when one hits its transfer quota the bot rotates to the next, and when all are used it waits and resumes by itself
- Several destination channels, chosen with buttons per link; one upload is copied to the other channels instead of being uploaded again
- Upload through MTProto user sessions (Pyrogram/Pyrofork), so files up to 2 GB work; more sessions can be added from inside the bot with `/addsession`
- Sent with `supports_streaming`, correct duration and resolution, and a generated thumbnail
- Fast path: MP4 with H.264/H.265 + AAC/MP3 is uploaded untouched; MKV and friends are only remuxed (`-c copy`); audio or video is re-encoded only when the codec needs it
- Auto split of videos above the part limit into playable MP4 parts
- Pipeline: while file N uploads, file N+1 downloads. Bounded queue and a disk watchdog keep disk use small
- Duplicate check (a file already uploaded to a channel is skipped), resume after restart, `/retry` for failed files
- Per-channel caption templates, natural sort (Ep 2 before Ep 10), cleaned file names, `S01E02` detection
- Live progress message with bars, speed and ETA, a cancel button, FloodWait handling and retries with back-off
- Admin and allow-list access control; session strings and MEGA passwords are stored encrypted (Fernet)

## What you need

- A VPS with Python 3.11+, `ffmpeg` and `megatools` 1.11 or newer (Docker takes care of all of this)
- `API_ID` and `API_HASH` from <https://my.telegram.org> → API development tools
- A bot token from [@BotFather](https://t.me/BotFather)
- At least one **separate** Telegram account for uploading (not your personal one), made **admin with permission to post** in every target channel

## Setup with Docker

```bash
cp .env.example .env          # fill in API_ID, API_HASH, BOT_TOKEN, ADMIN_IDS
python3 gen_key.py            # put the output into ENCRYPTION_KEY (pip install cryptography first)
python3 gen_session.py        # log in with the uploader account, put the output into SESSION_STRING
docker compose up -d --build
docker compose logs -f
```

`gen_session.py` needs `pip install pyrofork tgcrypto`. You can also leave `SESSION_STRING` empty, start the bot,
and add the first session in chat with `/addsession`.

## Setup without Docker

```bash
sudo apt install ffmpeg megatools
python3 -m venv venv && . venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # edit it
python main.py
```

Check `megadl --version`: it should be 1.11 or newer. Run it under systemd with `Restart=always` for production.

## Using the bot

Send `/start` (or `/menu`) for the button menu: New download, Status, Queue (tap a job to cancel or retry it),
Pause/Resume, and for admins Channels, MEGA accounts, Sessions and Users. You only type when the bot needs a
value, such as a channel id, an e-mail or a caption template. The slash commands below still work too.

1. In the bot (as admin): Menu → Channels → Add channel, or `/addchannel -100123456789` (or `@username`). The bot reports which sessions are admins there.
2. Optional: `/addmega email password` for extra MEGA quota (the message is deleted right away and the login is tested).
3. Send a MEGA link. Pick channel(s), press **Start**.
4. Watch the progress message. `/queue`, `/status`, `/pause`, `/resume`, `/cancel <job>`, `/retry <job>`.

More Telegram sessions: `/addsession`, send the phone number, then the login code **with spaces between digits**
(`1 2 3 4 5`), then the 2-step password if there is one. The new account must be admin in your channels.

### Caption templates

`/setcaption <channel_id> <template>` with these fields: `{title}` (cleaned file name), `{name}` (raw name),
`{folder}` (parent folder), `{size}`, `{part}` ("Part 2/3", empty if not split), `{se}` (`S01E02`).
Example: `🎬 {title}\n📁 {folder} · {size}`.

### Commands

| Command | Who | What it does |
|---|---|---|
| link message | allowed users | scan link, choose channels, start job |
| `/queue` `/status` | allowed users | jobs, pipeline, MEGA slots, sessions |
| `/pause` `/resume` | allowed users | stop or continue **new downloads** (queued uploads finish) |
| `/cancel <job>` `/retry <job>` | job owner or admin | cancel, or re-queue failed files |
| `/addchannel` `/delchannel` `/setdefault` `/setcaption` `/channels` | admin | channel management |
| `/addmega` `/accounts` `/delmega` | admin | MEGA account pool |
| `/addsession` `/sessions` `/removesession` | admin | Telegram uploader sessions |
| `/allow` `/disallow` | admin | allow-list |

## Speed tips

- `tgcrypto` must be installed (it is in `requirements.txt`); without it uploads are slow
- Add 2–3 uploader sessions: files are spread over them and FloodWait hurts less
- Keep `ALLOW_HEVC=true` and prefer MP4 sources, so most files are never re-encoded
- Raise `MAX_PARALLEL_DOWNLOADS` while your MEGA quota lasts; pick a VPS near a Telegram data centre with a fast uplink
- Keep `PROGRESS_INTERVAL` at 5 or more

## How quota handling works

Every download uses one "slot": the server's anonymous quota and/or one of your MEGA accounts, least recently used first.
If `megadl` reports a quota error, that slot is parked for `MEGA_COOLDOWN_HOURS` and the same file is retried on the next slot.
When every slot is parked, the job message says when the first one returns and downloading resumes automatically.

## Important notes

- **Only upload content you own or have permission to share.** Posting copyrighted material can get your channels banned.
- Treat session strings like passwords. They are encrypted in the database, but whoever has `ENCRYPTION_KEY` plus the database can use them. Back up `data/` and `.env` separately.
- Using extra Telegram accounts for automation can be rate-limited or banned by Telegram. Use dedicated accounts and ramp up volume slowly.
- If you change `SESSION_STRING` later, remove the old `primary` session first (`/sessions`, `/removesession <id>`) and restart.
- Single-file MEGA links cannot be listed in advance, so their name and size appear after the download starts.
- `/pause` only stops new downloads. Subtitles are dropped when files are converted to MP4 (most subtitle formats do not fit in MP4).

## Troubleshooting

| Problem | Cause / fix |
|---|---|
| `PeerIdInvalid` when uploading | The session account has not joined the channel. Join it, add it as admin, then `/addchannel` again. The bot reloads the chat list at start-up |
| "Could not list the folder" | Old megatools, or a wrong link. Run `megals -l -R "<link>"` by hand to see the output; update to megatools 1.11+ |
| Every download fails immediately | Run `megadl "<link>"` manually on the VPS to see the real error (key missing, link removed, IP blocked) |
| Uploads stop with FloodWait | The bot sleeps and continues. Add more sessions to spread the load |
| "Low disk space" | Free space dropped below `MIN_FREE_GB`; downloads resume automatically |
| Login code rejected in `/addsession` | Send the code with spaces between digits and quickly |

## Smoke test checklist

1. `docker compose logs` shows `Bot @... is up with 1 upload session(s)`
2. `/addchannel`, and the reply shows ✅ for the uploader account
3. Send a link to a small folder (2–3 short videos), start it, check the videos play in the channel
4. `/cancel` a running job; restart the container during a job and confirm it resumes
5. Send a file larger than 2 GB to check the split path
