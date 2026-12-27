# Quran radio 24/7 -> Telegram live stream

Runs a Telegram group call (RTMP) on one channel and pushes a light live stream
with ffmpeg: still-image video at 5 fps + AAC mono 64k audio.

## Env vars
- `API_ID`, `API_HASH` - Telegram API credentials
- `TELEGRAM_SESSION` - Telethon StringSession (or mount a session file at `/data/session.session`)
- `STREAM_CHANNEL_ID` - target channel id
- `STREAM_SOURCE` - audio stream URL / video URL / file / playlist
- `STREAM_TITLE` - group call title
- `STREAM_COVER` - cover image for audio-only sources (default `/app/cover.png`)

## Behaviour
- creates the group call if absent, reuses it if present
- refetches the RTMP url/key on every attempt
- restarts ffmpeg forever on crash/disconnect
- tiny keepalive request every 2 min so a free-plan service never idles out
