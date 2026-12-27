"""بث إذاعة القرآن الكريم ٢٤/٧ على كل قنوات تيليجرام اللي الحساب مشرف فيها.

الفكرة:
  * يجيب كل القنوات اللي الحساب عنده صلاحية manage_call فيها.
  * لكل قناة: ينشئ RTMP call لو مفيش، أو يعيد استخدامه لو موجود، ويبث بـffmpeg.
  * أي ffmpeg يقع أو الاتصال يقطع → إعادة محاولة في لوب للأبد.
  * كل شوية يعيد قراءة قائمة القنوات، فأي قناة جديدة تاخد صلاحية فيها يشتغل عليها لوحده.

كل الإعدادات من متغيرات البيئة (أو ملف .env).
"""
import asyncio
import logging
import os
import random
import shutil
import sys
import threading
import time
import urllib.request

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:  # noqa: BLE001
    pass

from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.messages import GetDialogsRequest
from telethon.tl.functions.phone import (
    CreateGroupCallRequest,
    DiscardGroupCallRequest,
    GetGroupCallStreamRtmpUrlRequest,
)
from telethon.tl.types import InputGroupCall, PeerChannel

API_ID = int(os.environ.get("API_ID", "2040"))
API_HASH = os.environ.get("API_HASH", "").strip()
SOURCE = os.environ.get("STREAM_SOURCE", "").strip()
TITLE = os.environ.get("STREAM_TITLE", "إذاعة القرآن الكريم")
COVER = os.environ.get("STREAM_COVER", "cover.png")
DATA_DIR = os.environ.get("DATA_DIR", ".")
ONLY_CHANNEL = int(os.environ.get("STREAM_CHANNEL_ID", "0") or 0)
EXCLUDE_IDS = {int(x) for x in (os.environ.get("STREAM_EXCLUDE_IDS", "") or "").replace(",", " ").split() if x.strip().isdigit()}
AUDIO_BITRATE = os.environ.get("AUDIO_BITRATE", "48k")
VIDEO_BITRATE = os.environ.get("VIDEO_BITRATE", "200k")
VIDEO_MAXRATE = os.environ.get("VIDEO_MAXRATE", "220k")
VIDEO_FPS = os.environ.get("VIDEO_FPS", "5")
VIDEO_SIZE = os.environ.get("VIDEO_SIZE", "720:1280")
PRESET = os.environ.get("VIDEO_PRESET", "veryfast")
THREADS = os.environ.get("VIDEO_THREADS", "1")
DISCOVERY_SECONDS = int(os.environ.get("DISCOVERY_SECONDS", "600"))

logging.basicConfig(stream=sys.stdout, level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("stream")


def fail(msg):
    log.error(msg)
    sys.exit(2)


def check_env():
    if not API_HASH:
        fail("API_HASH missing")
    if not SOURCE:
        fail("STREAM_SOURCE missing")


def ffmpeg_bin():
    explicit = os.environ.get("FFMPEG_PATH", "").strip()
    if explicit and os.path.exists(explicit):
        return explicit
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        path = imageio_ffmpeg.get_ffmpeg_exe()
        if path and os.path.exists(path):
            log.info("using bundled ffmpeg: %s", path)
            return path
    except Exception as exc:  # noqa: BLE001
        log.warning("imageio-ffmpeg unavailable: %s", exc)
    fail("no ffmpeg binary found")


def build_client():
    os.makedirs(DATA_DIR, exist_ok=True)
    session_file = os.path.join(DATA_DIR, "session")
    raw = os.environ.get("TELEGRAM_SESSION", "").strip()
    if os.path.exists(session_file + ".session"):
        log.info("using session file %s.session", session_file)
        return TelegramClient(session_file, API_ID, API_HASH, connection_retries=None)
    if not raw:
        fail("no session file and no TELEGRAM_SESSION")
    log.info("session from TELEGRAM_SESSION")
    return TelegramClient(StringSession(raw), API_ID, API_HASH, connection_retries=None)


def can_manage_calls(entity):
    """Channel where our account may create/manage group calls."""
    if entity is None:
        return False
    rights = getattr(entity, "admin_rights", None)
    if rights is not None and getattr(rights, "manage_call", False):
        return True
    creator = getattr(entity, "creator", False)
    return bool(creator)


async def discover_channels(client):
    channels = []
    async for dialog in client.iter_dialogs():
        ent = dialog.entity
        if getattr(ent, "broadcast", False) or getattr(ent, "megagroup", False):
            if can_manage_calls(ent) and ent.id not in EXCLUDE_IDS:
                channels.append(ent)
    ids = [c.id for c in channels]
    log.info("channels with manage_call: %s", ids)
    return channels


async def ensure_rtmp_url(client, entity):
    full = await client(GetFullChannelRequest(entity))
    call = full.full_chat.call
    if call is not None and not getattr(call, "rtmp_stream", False):
        count = getattr(call, "participants_count", 0) or 0
        if count > 0:
            raise RuntimeError(
                "call %s on %s is a voice chat with %s participants; leaving it alone"
                % (call.id, entity.id, count))
        log.info("[%s] discarding empty non-RTMP call %s", entity.id, call.id)
        await client(DiscardGroupCallRequest(
            call=InputGroupCall(id=call.id, access_hash=call.access_hash)))
        await asyncio.sleep(2)
        call = None
    if call is None:
        log.info("[%s] creating RTMP group call", entity.id)
        await client(CreateGroupCallRequest(
            peer=entity, random_id=random.randint(1, 2**31 - 1),
            title=TITLE, rtmp_stream=True))
        await asyncio.sleep(2)
    else:
        log.info("[%s] reusing RTMP call %s", entity.id, call.id)
    res = await client(GetGroupCallStreamRtmpUrlRequest(peer=entity, revoke=False))
    url = res.url
    if url.startswith("https://"):
        url = "rtmps://" + url[len("https://"):]
    elif url.startswith("http://"):
        url = "rtmp://" + url[len("http://"):]
    if not url.endswith("/"):
        url += "/"
    return url + res.key


def ffmpeg_cmd(rtmp):
    ff = ffmpeg_bin()
    is_url = SOURCE.startswith("http://") or SOURCE.startswith("https://")
    gop = str(max(2, int(float(VIDEO_FPS) * 2)))
    cmd = [ff, "-hide_banner", "-nostdin", "-loglevel", "info",
           "-stats", "-progress", "pipe:2",
           "-re", "-loop", "1", "-framerate", VIDEO_FPS, "-i", COVER]
    if is_url:
        cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
    cmd += ["-i", SOURCE,
            "-map", "0:v", "-map", "1:a",
            "-vf", "scale=%s,fps=%s" % (VIDEO_SIZE, VIDEO_FPS),
            "-c:v", "libx264", "-preset", PRESET, "-tune", "stillimage",
            "-threads", THREADS,
            "-pix_fmt", "yuv420p", "-g", gop, "-keyint_min", gop,
            "-sc_threshold", "0", "-b:v", VIDEO_BITRATE, "-maxrate", VIDEO_MAXRATE,
            "-bufsize", str(int(VIDEO_MAXRATE.rstrip("k")) * 2) + "k",
            "-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ac", "1", "-ar", "44100",
            "-flvflags", "no_duration_filesize", "-f", "flv", rtmp]
    return cmd


async def channel_worker(client, entity, stop):
    cid = entity.id
    attempt = 0
    while not stop.is_set():
        attempt += 1
        try:
            if not client.is_connected():
                await client.connect()
            rtmp = await ensure_rtmp_url(client, entity)
            log.info("[%s] attempt %s: starting ffmpeg", cid, attempt)
            started = time.time()
            proc = await asyncio.create_subprocess_exec(
                *ffmpeg_cmd(rtmp), stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE)
            prog, last = {}, 0.0
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue
                if "=" in text:
                    k, _, v = text.partition("=")
                    prog[k] = v
                    if k == "total_size":
                        now = time.time()
                        if now - last > 20:
                            last = now
                            try:
                                kbps = float((prog.get("bitrate") or "0")
                                             .replace("kbits/s", "").strip() or 0)
                            except ValueError:
                                kbps = 0.0
                            log.info("[%s] heartbeat stream alive %ds frames=%s kbps=%.0f MB=%.2f",
                                     cid, int(now - started), prog.get("frame"),
                                     kbps, int(v or 0) / 1048576)
                    continue
                log.info("[%s] ffmpeg: %s", cid, text[-300:])
            code = await proc.wait()
            log.warning("[%s] ffmpeg exited code=%s after %ds", cid, code,
                        int(time.time() - started))
        except FloodWaitError as exc:
            log.warning("[%s] flood wait %ss", cid, exc.seconds)
            await asyncio.sleep(exc.seconds + 5)
        except Exception as exc:  # noqa: BLE001
            log.error("[%s] loop error: %s: %s", cid, type(exc).__name__, exc)
        for _ in range(5):
            log.info("[%s] retry backoff…", cid)
            await asyncio.sleep(1)


def keepalive():
    while True:
        try:
            urllib.request.urlopen("https://api.telegram.org/", timeout=10).read(64)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(120)


async def run():
    client = build_client()
    await client.connect()
    if not await client.is_user_authorized():
        fail("session not authorized")
    me = await client.get_me()
    log.info("connected as id=%s @%s", me.id, me.username)
    stop = asyncio.Event()
    workers = {}

    def spawn(ent):
        if ent.id in workers:
            return
        workers[ent.id] = asyncio.create_task(channel_worker(client, ent, stop))
        log.info("worker started for %s (%s)", ent.id, getattr(ent, "title", ""))

    if ONLY_CHANNEL:
        ent = await client.get_entity(PeerChannel(ONLY_CHANNEL))
        spawn(ent)
    while True:
        try:
            if not client.is_connected():
                await client.connect()
            if ONLY_CHANNEL:
                channels = [await client.get_entity(PeerChannel(ONLY_CHANNEL))]
            else:
                channels = await discover_channels(client)
            for ent in channels:
                spawn(ent)
        except Exception as exc:  # noqa: BLE001
            log.error("discovery error: %s: %s", type(exc).__name__, exc)
        await asyncio.sleep(DISCOVERY_SECONDS)


def main():
    check_env()
    threading.Thread(target=keepalive, daemon=True).start()
    while True:
        try:
            asyncio.run(run())
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001
            log.error("fatal: %s: %s", type(exc).__name__, exc)
            time.sleep(15)


if __name__ == "__main__":
    main()
