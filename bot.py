import json
import logging
from telethon.tl.types import MessageEntityCustomEmoji, User
import os
import time
import asyncio
import httpx
from datetime import datetime, timedelta, timezone
from telethon import TelegramClient, events, utils
from telethon.sessions import StringSession
from telethon.errors import SlowModeWaitError, FloodWaitError, UnauthorizedError, AuthKeyDuplicatedError
from telethon.tl.functions import PingRequest
from telethon.tl.types import Channel, Chat, InputNotifyPeer, InputPeerNotifySettings
from telethon.tl.functions.channels import GetParticipantRequest, LeaveChannelRequest
from telethon.tl.functions.account import UpdateNotifySettingsRequest

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION_STRING = os.environ["SESSION_STRING"]
SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_KEY"]  # service_role key

GROUP_COOLDOWN = 30
MIN_INTERVAL = GROUP_COOLDOWN
clock = time.monotonic
pause = asyncio.sleep
startup_ready_at = 0.0
flood_until = 0.0
group_senders = {}
pending_replies = set()
reply_generation = 0
post_generation = 0
MAX_GROUPS = 5      # max groups
GROUP_GAP = 3       # ek group ke baad dusre group tak gap (seconds)
LEAVE_BATCH = 10    # ek baar me max itne group/channel leave karega
LEAVE_GAP = 8       # do leave ke beech gap (seconds)
MUTE_FOREVER = 2**31 - 1

TABLE_URL = f"{SUPABASE_URL}/rest/v1/bot_settings?id=eq.1"
HEADERS = {
    "apikey": SUPABASE_KEY,
    "Authorization": f"Bearer {SUPABASE_KEY}",
    "Content-Type": "application/json",
    "Prefer": "return=representation",
}

log = logging.getLogger("userbot")
client: TelegramClient
http: httpx.AsyncClient
telegram_ready = False
CHECK_INTERVAL = 60
CHECK_TIMEOUT = 15


async def get_settings():
    r = await http.get(TABLE_URL + "&select=*", headers=HEADERS)
    r.raise_for_status()
    rows = r.json()
    return rows[0] if rows else {}


async def update_settings(**fields):
    r = await http.patch(TABLE_URL, headers=HEADERS, json=fields)
    r.raise_for_status()


def parse_target(t):
    t = t.strip()
    return int(t) if t.lstrip("-").isdigit() else t


def clean(g):
    g = g.strip()
    g = g.replace("https://t.me/", "@").replace("http://t.me/", "@")
    return g


def get_groups(settings):
    """group_target column me groups comma se alag hoke store hote hain."""
    raw = settings.get("group_target") or ""
    return [g.strip() for g in raw.split(",") if g.strip()]


async def save_groups(groups):
    global post_generation
    await update_settings(group_target=",".join(groups))
    post_generation += 1


def fmt_groups(groups):
    if not groups:
        return "(koi group nahi)"
    return "\n".join(f"{i}. {g}" for i, g in enumerate(groups, 1))


EMOJI_PREFIX = "tg-custom-emoji:v1:"


def utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


def encode_message(event, arg):
    # Telegram counts offsets in UTF-16 units, including the command prefix.
    raw = event.raw_text.rstrip()
    start = utf16_length(raw[:-len(arg)])
    end = start + utf16_length(arg)
    emojis = [
        [e.offset - start, e.length, str(e.document_id)]
        for e in event.message.entities or []
        if isinstance(e, MessageEntityCustomEmoji)
        and start <= e.offset and e.offset + e.length <= end
    ]
    if not emojis and not arg.startswith(EMOJI_PREFIX):
        return arg
    return EMOJI_PREFIX + json.dumps([arg, emojis], ensure_ascii=False)


def decode_message(message):
    if message.startswith(EMOJI_PREFIX):
        try:
            body, emojis = json.loads(message[len(EMOJI_PREFIX):])
            if isinstance(body, str):
                return body, [MessageEntityCustomEmoji(int(pos), int(size), int(doc))
                              for pos, size, doc in emojis]
        except (TypeError, ValueError):
            pass
    return message, []


async def prepare_message(message):
    body, entities = decode_message(message)
    if not entities:
        return body, {}
    try:
        premium = getattr(await client.get_me(), "premium", False)
    except FloodWaitError:
        raise
    except Exception as exc:
        print("Premium check failed, using normal emoji:", type(exc).__name__)
        premium = False
    # Keep the original Unicode emoji and avoid Markdown changing offsets.
    return body, dict(parse_mode=None, formatting_entities=entities if premium else [])


# A single FIFO send lock per marked Telegram ID, even if an ad uses @username.
class GroupSender:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.ready_at = startup_ready_at
        self.last_reply = float("-inf")

    async def send(self, action, valid=None, *, reply=False):
        global flood_until
        retries = 0
        while True:
            if valid is not None and not valid():
                return False
            if reply:
                # Never reserve the shared slot during a longer reply-only interval.
                remaining = self.last_reply + reply_config["reply_interval_seconds"] - clock()
                if remaining > 0:
                    await pause(min(remaining, GROUP_COOLDOWN))
                    continue
            async with self.lock:
                delay = max(self.ready_at, flood_until) - clock()
                if delay > 0:
                    await pause(delay)
                if valid is not None and not valid():
                    return False
                if clock() < flood_until:
                    continue
                if reply and clock() < self.last_reply + reply_config["reply_interval_seconds"]:
                    continue
                try:
                    await action()
                except SlowModeWaitError as exc:
                    self.ready_at = clock() + exc.seconds + 1
                    if retries:
                        raise
                    retries += 1
                    log.info("Telegram slow mode: waiting %ds", exc.seconds + 1)
                    continue
                except FloodWaitError as exc:
                    flood_until = max(flood_until, clock() + exc.seconds + 1)
                    raise
                except asyncio.CancelledError:
                    # Telegram may have received an in-flight send before disconnect.
                    self.ready_at = clock() + GROUP_COOLDOWN
                    raise
                self.ready_at = clock() + GROUP_COOLDOWN
                if reply:
                    self.last_reply = clock()
                return True


def group_sender(chat_id):
    if chat_id not in group_senders:
        group_senders[chat_id] = GroupSender()
    return group_senders[chat_id]


async def send_post(target, body, options, valid=None):
    sender = group_sender(utils.get_peer_id(target))
    return await sender.send(lambda: client.send_message(target, body, **options), valid)


# Group auto-replies. Only commands in Saved Messages can change these settings.
REPLY_HELP = (
    "Group auto-reply commands (Saved Messages)\n"
    "/addreplygroup @group  ya  -100...\n"
    "/replygroups\n/removereplygroup 1\n"
    "/setreply Apna reply yahan likho\n"
    "/setreplyinterval 30 (minimum 30 sec)\n"
    "/replyon  /replyoff  /replystatus\n"
    "/replyreset 1  (group number se naya round)"
)
REPLY_COMMANDS = {
    "/addreplygroup", "/replygroups", "/removereplygroup", "/setreply",
    "/replyon", "/replyoff", "/replystatus", "/replyreset", "/replyhelp", "/setreplyinterval",
}
reply_config = None
reply_lock = asyncio.Lock()
group_locks = {}
reply_pause_until = 0.0
reply_retry_after = 0.0


async def load_replies():
    """Caller holds reply_lock. One cached copy per running bot."""
    global reply_config, reply_retry_after
    if reply_config is None:
        settings = await get_settings()
        if not {"reply_enabled", "reply_text", "reply_groups"} <= settings.keys():
            reply_retry_after = time.monotonic() + 60
            raise ValueError("Supabase SQL Editor mein upgrade.sql run karo.")
        reply_config = {k: settings[k] for k in ("reply_enabled", "reply_text", "reply_groups")}
        reply_config["reply_interval_seconds"] = max(
            GROUP_COOLDOWN, settings.get("reply_interval_seconds") or GROUP_COOLDOWN)
        reply_retry_after = 0.0
    return reply_config


async def change_replies(**fields):
    # Commands/replies share a write lock so two groups cannot overwrite each other.
    await update_settings(**fields)
    reply_config.update(fields)


def human(sender):
    return (isinstance(sender, User) and sender.id != ME_ID
            and not (sender.bot or sender.deleted or sender.is_self))


async def resolve_reply_group(arg):
    target = parse_target(clean(arg))
    try:
        entity = await client.get_entity(target)
    except ValueError:
        # A StringSession can lack the access hash for a private group's numeric ID.
        if not isinstance(target, int) or target >= 0:
            raise
        async for dialog in client.iter_dialogs():
            if dialog.id == target:
                entity = dialog.entity
                break
        else:
            raise ValueError("Group nahi mila. Group ka @username ya -100... ID check karo.")
    if not (isinstance(entity, Chat) or
            isinstance(entity, Channel) and entity.megagroup) or entity.left:
        raise ValueError("Sirf joined Telegram group select karo.")
    return entity


async def seed_group(entity):
    # Bootstrap only. No replies are sent to historical messages.
    active = set()
    last_id = 0
    async for msg in client.iter_messages(entity, limit=100):
        last_id = max(last_id, msg.id)
        if not msg.action and human(msg.sender):
            active.add(msg.sender_id)
    return dict(title=entity.title, target=sorted(active), replied=[], round=1, last_id=last_id)


def group_summary(groups):
    lines = []
    for i, key in enumerate(sorted(groups), 1):
        g = groups[key]
        target = set(g["target"])
        done = len(target.intersection(g["replied"]))
        progress = f"{done}/{len(target)}" if target else f"{len(g['replied'])}/2 (pehla round)"
        lines.append(f"{i}. {g['title']} ({key}) • Round {g['round']} • {progress}")
    return "\n".join(lines) or "Koi reply group set nahi hai."


async def reply_command(cmd, event, arg):
    global reply_generation
    if cmd == "/replyhelp":
        return REPLY_HELP
    if cmd == "/addreplygroup":
        if not arg:
            return "Use /addreplygroup @group ya /addreplygroup -100..."
        entity = await resolve_reply_group(arg)
        key = str(utils.get_peer_id(entity))
        group = await seed_group(entity)

    async with reply_lock:
        config = await load_replies()
        groups = config["reply_groups"].copy()
        enabled = config["reply_enabled"]
        message = config["reply_text"] or ""
        if cmd == "/addreplygroup":
            if key in groups:
                return "Ye group pehle se selected hai."
            if len(groups) >= MAX_GROUPS:
                return f"Max {MAX_GROUPS} reply groups select kar sakte ho."
            groups[key] = group
            await change_replies(reply_groups=groups)
            return "✅ Reply group add ho gaya.\n" + group_summary(groups)
        if cmd == "/replygroups":
            return group_summary(groups)
        if cmd in ("/removereplygroup", "/replyreset"):
            if arg in groups:
                key = arg
            elif arg.isdecimal() and 1 <= int(arg) <= len(groups):
                key = sorted(groups)[int(arg) - 1]
            else:
                return f"Use {cmd} 1 (number /replygroups se dekho)"
            g = groups[key]
            if cmd == "/removereplygroup":
                del groups[key]
                await change_replies(reply_groups=groups, reply_enabled=enabled and bool(groups))
                return f"Reply group hata diya: {g['title']}"
            groups[key] = dict(g, target=g["replied"] or g["target"], replied=[], round=g["round"] + 1)
            await change_replies(reply_groups=groups)
            return "✅ Naya round shuru.\n" + group_summary(groups)
        if cmd == "/setreplyinterval":
            if not arg.isdecimal() or len(arg) > 9 or int(arg) < GROUP_COOLDOWN:
                return f"Use /setreplyinterval 60 (minimum {GROUP_COOLDOWN} sec)"
            try:
                await change_replies(reply_interval_seconds=int(arg))
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 400 and "reply_interval_seconds" in exc.response.text:
                    return "Custom interval ke liye Supabase mein updated upgrade.sql run karo."
                raise
            return f"✅ Auto-reply interval: {int(arg)} sec per group"
        if cmd == "/setreply":
            if not arg:
                return "Use /setreply Apna reply yahan likho"
            await change_replies(reply_text=encode_message(event, arg))
            return "✅ Reply save ho gaya." + (" Auto-reply ON hai." if enabled else " Start ke liye /replyon.")
        if cmd == "/replyon":
            if not groups or not message:
                return "Pehle /addreplygroup aur /setreply use karo."
            await change_replies(reply_enabled=True)
            return "✅ Auto-reply ON. Har selected group mein ek user ko ek round mein ek reply."
        if cmd == "/replyoff":
            await change_replies(reply_enabled=False)
            reply_generation += 1
            return "⏹ Auto-reply OFF. Round progress save hai."
        preview = decode_message(message)[0] or "(reply set nahi hai)"
        return f"Auto-reply: {'ON' if enabled else 'OFF'}\nReply interval: {config['reply_interval_seconds']} sec\nGroup cooldown: {GROUP_COOLDOWN} sec\n{preview[:1600]}\n\n" + group_summary(groups)


def after_reply(group, user_id, message_id):
    """Only a successful Telegram reply counts toward the next round."""
    replied = set(group["replied"])
    replied.add(user_id)
    target = set(group["target"])
    complete = target <= replied if target else len(replied) >= 2
    if complete:
        return dict(group, target=sorted(replied), replied=[], round=group["round"] + 1,
                    last_id=message_id)
    return dict(group, replied=sorted(replied), last_id=message_id)


async def auto_reply(event):
    global reply_pause_until, reply_retry_after
    if (not event.is_group or event.is_private or event.out or not ME_ID or
            not event.sender_id or event.sender_id <= 0 or event.sender_id == ME_ID):
        return
    key = str(event.chat_id)
    ticket = (key, event.sender_id)
    if ticket in pending_replies:
        return
    if time.monotonic() < max(reply_pause_until, reply_retry_after):
        return
    generation = reply_generation
    pending_replies.add(ticket)
    try:
        if reply_config is None:
            async with reply_lock:
                if time.monotonic() < reply_retry_after:
                    return
                await load_replies()
        if not reply_config["reply_enabled"] or key not in reply_config["reply_groups"]:
            return
        if event.sender_id in reply_config["reply_groups"][key]["replied"]:
            return
        async with group_locks.setdefault(key, asyncio.Lock()):
            group = reply_config["reply_groups"].get(key)
            message = reply_config["reply_text"]
            if (generation != reply_generation or not group or not message or not reply_config["reply_enabled"]
                    or event.id <= group["last_id"] or event.sender_id in group["replied"]
                    or time.monotonic() < reply_pause_until):
                return
            if not human(await event.get_sender()):
                return
            body, options = await prepare_message(message)
            options.setdefault("parse_mode", None)

            def still_enabled():
                return (generation == reply_generation and reply_config["reply_enabled"]
                        and reply_config["reply_text"] == message
                        and reply_config["reply_groups"].get(key) is group)

            sent = await group_sender(event.chat_id).send(
                lambda: event.reply(body, link_preview=False, **options), still_enabled, reply=True)
            if not sent:
                return
            async with reply_lock:
                groups = reply_config["reply_groups"].copy()
                if groups.get(key) is not group:
                    return  # removed or manually reset during the send
                groups[key] = after_reply(group, event.sender_id, event.id)
                # Even if Supabase is down, never repeat a successful reply in this process.
                reply_config["reply_groups"] = groups
                await update_settings(reply_groups=groups)
    except FloodWaitError as exc:
        reply_pause_until = max(reply_pause_until, time.monotonic() + exc.seconds + 1)
        log.warning("Auto-reply paused for Telegram FloodWait (%ds)", exc.seconds)
    except Exception as exc:
        if reply_config is None:
            reply_retry_after = time.monotonic() + 60
        log.warning("Auto-reply error: %s", type(exc).__name__)
    finally:
        pending_replies.discard(ticket)


# ---------- Commands: Telegram ke "Saved Messages" me bhejo ----------
async def commands(event):
    text = (event.raw_text or "").strip()
    if not text.startswith("/"):
        return
    log.info("Saved Messages command received")
    try:
        await handle_command(event, text)
    except FloodWaitError as e:
        log.warning("Telegram command rate limited for %ds", e.seconds)
    except httpx.HTTPStatusError as e:
        code = e.response.status_code
        body = e.response.text[:300]
        log.error("Supabase error %d", code)
        await event.reply(f"❌ Supabase error {code}\n{body}")
    except Exception as e:
        print("Command error:", repr(e))
        await event.reply(f"❌ Error: {repr(e)[:300]}")


async def handle_command(event, text):
    global post_generation
    parts = text.split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd == "/ping":
        await event.reply("Pong ✅ Telegram connected")

    elif cmd in REPLY_COMMANDS:
        result = await reply_command(cmd, event, arg)
        await event.reply(result, parse_mode=None, link_preview=False)

    elif cmd == "/addgroup" and arg:
        s = await get_settings()
        groups = get_groups(s)
        new = clean(arg)
        if len(groups) >= MAX_GROUPS:
            await event.reply(f"❌ Max {MAX_GROUPS} groups hi add ho sakte hain.\n\n{fmt_groups(groups)}")
        elif new.lower() in [g.lower() for g in groups]:
            await event.reply("Ye group pehle se add hai.")
        else:
            groups.append(new)
            await save_groups(groups)
            await event.reply(f"✅ Added ({len(groups)}/{MAX_GROUPS})\n\n{fmt_groups(groups)}")

    elif cmd == "/removegroup" and arg:
        s = await get_settings()
        groups = get_groups(s)
        target = clean(arg)
        if arg.isdigit() and 1 <= int(arg) <= len(groups):
            removed = groups.pop(int(arg) - 1)   # number se bhi hata sakte ho
        else:
            match = [g for g in groups if g.lower() == target.lower()]
            if not match:
                await event.reply(f"❌ Ye group list me nahi mila.\n\n{fmt_groups(groups)}")
                return
            removed = match[0]
            groups.remove(removed)
        await save_groups(groups)
        await event.reply(f"🗑 Removed: {removed}\n\n{fmt_groups(groups)}")

    elif cmd == "/groups":
        s = await get_settings()
        groups = get_groups(s)
        await event.reply(f"Groups ({len(groups)}/{MAX_GROUPS}):\n{fmt_groups(groups)}")

    elif cmd == "/cleargroups":
        await save_groups([])
        await event.reply("Saare groups hata diye ✅")

    elif cmd == "/setgroup" and arg:
        # purane saare groups hata ke naye set karta hai (comma se 5 tak)
        groups = [clean(g) for g in arg.split(",") if g.strip()][:MAX_GROUPS]
        await save_groups(groups)
        await event.reply(f"Groups set ✅\n\n{fmt_groups(groups)}")

    elif cmd == "/setmsg" and arg:
        await update_settings(message=encode_message(event, arg))
        post_generation += 1
        await event.reply("Message set ✅")

    elif cmd == "/setinterval" and arg.isdigit():
        sec = max(int(arg), MIN_INTERVAL)
        await update_settings(interval_seconds=sec)
        await event.reply(f"Interval: {sec} sec")

    elif cmd == "/on":
        await update_settings(enabled=True)
        await event.reply("Sending ON ▶️")

    elif cmd == "/off":
        await update_settings(enabled=False)
        post_generation += 1
        await event.reply("Sending OFF ⏹")

    elif cmd == "/status":
        s = await get_settings()
        groups = get_groups(s)
        await event.reply(
            f"enabled: {s.get('enabled')}\n"
            f"interval: {max(s.get('interval_seconds') or 40, MIN_INTERVAL)} sec\n"
            f"Group cooldown: {GROUP_COOLDOWN} sec\n"
            f"message: {decode_message(s.get('message') or '')[0]}\n"
            f"auto_mute: {s.get('auto_mute', True)}\n"
            f"auto_leave: {s.get('auto_leave', False)} "
            f"({s.get('leave_days') or 7} din)\n\n"
            f"Groups ({len(groups)}/{MAX_GROUPS}):\n{fmt_groups(groups)}"
        )

    elif cmd == "/test":
        st = await get_settings()
        groups = get_groups(st)
        message = st.get("message")
        if not groups:
            await event.reply("❌ Koi group set nahi hai. Pehle /addgroup karo.")
            return
        if not message:
            await event.reply("❌ Message set nahi hai. Pehle /setmsg karo.")
            return
        message, options = await prepare_message(message)
        await event.reply("Test bhej raha hu...")
        lines = []
        for g in groups:
            try:
                target = await client.get_entity(parse_target(g))
                await send_post(target, message, options)
                lines.append(f"✅ {g}: gaya")
            except FloodWaitError as e:
                lines.append(f"⏳ {g}: FloodWait {e.seconds}s")
            except Exception as e:
                lines.append(f"❌ {g}: {type(e).__name__}: {str(e)[:120]}")
            await asyncio.sleep(GROUP_GAP)
        await event.reply("\n".join(lines))

    elif cmd in ("/automute", "/autoleave"):
        if arg.lower() not in ("on", "off"):
            await event.reply(f"Use: {cmd} on  ya  {cmd} off")
            return
        on = arg.lower() == "on"
        field = "auto_mute" if cmd == "/automute" else "auto_leave"
        await update_settings(**{field: on})
        if cmd == "/autoleave" and on:
            maint["last_leave"] = 0
        await event.reply(f"{cmd[1:]}: {'ON ✅' if on else 'OFF ⏹'}")

    elif cmd == "/leavedays" and arg.isdigit():
        d = max(int(arg), 1)
        await update_settings(leave_days=d)
        await event.reply(f"Leave days: {d}")

    elif cmd == "/keep" and arg:
        st = await get_settings()
        keep = get_keep(st)
        new = clean(arg)
        if new.lower() not in [k.lower() for k in keep]:
            keep.append(new)
            await update_settings(keep_list=",".join(keep))
        await event.reply(f"🔒 Keep list ({len(keep)}):\n{fmt_groups(keep)}")

    elif cmd == "/unkeep" and arg:
        st = await get_settings()
        keep = [k for k in get_keep(st) if k.lower() != clean(arg).lower()]
        await update_settings(keep_list=",".join(keep))
        await event.reply(f"Keep list ({len(keep)}):\n{fmt_groups(keep)}")

    elif cmd == "/keeplist":
        st = await get_settings()
        keep = get_keep(st)
        await event.reply(f"🔒 Keep list ({len(keep)}):\n{fmt_groups(keep)}")

    elif cmd == "/leavepreview":
        await run_preview(event)

    elif cmd == "/muteall":
        await run_muteall(event)

    elif cmd == "/help":
        await event.reply(
            "Commands in Saved Messages:\n/ping\n"
            "/addgroup @group_ya_id\n"
            "/removegroup @group_ya_number\n"
            "/groups\n"
            "/cleargroups\n"
            "/setgroup @a,@b,@c (sabko replace)\n"
            "/setmsg text\n"
            "/setinterval 300\n"
            "/test (abhi ek baar bhej ke check)\n/on\n/off\n/status\n\n" + REPLY_HELP
        )


# ---------- Sender loop ----------
last_alert = {}
next_send = {}


async def alert(g, text):
    """Fail hone par Saved Messages me batata hai (har group ka 10 min me ek baar)."""
    now = time.monotonic()
    if now - last_alert.get(g, -9999) < 600:
        return
    last_alert[g] = now
    try:
        await client.send_message("me", f"⚠️ {g} me message nahi gaya:\n{text[:200]}")
    except Exception as e:
        print("alert failed:", repr(e))


async def scheduled_post(g, message, options, interval, generation):
    global flood_until
    # Reserve one slot until the send completes, including reconnect cancellation.
    next_send[g] = clock() + interval
    try:
        target = await client.get_entity(parse_target(g))
        sent = await send_post(target, message, options, lambda: generation == post_generation)
        if sent:
            next_send[g] = clock() + interval
            log.info("Scheduled message sent")
        else:
            next_send.pop(g, None)
    except FloodWaitError as exc:
        flood_until = max(flood_until, clock() + exc.seconds + 1)
        log.warning("Scheduled send paused for Telegram FloodWait (%ds)", exc.seconds)
        await alert(g, f"FloodWait: Telegram ne {exc.seconds} sec rok diya")
    except Exception as exc:
        log.warning("Scheduled send failed: %s", type(exc).__name__)
        await alert(g, f"{type(exc).__name__}: {exc}")


async def sender_loop():
    # One pending post per group. A busy group's cooldown never stalls another.
    active = {}
    try:
        while True:
            try:
                generation = post_generation
                settings = await get_settings()
                message = settings.get("message")
                due = [g for g in dict.fromkeys(get_groups(settings))
                       if (g not in active or active[g].done())
                       and clock() >= max(next_send.get(g, 0), flood_until)]
                if due and settings.get("enabled") and message:
                    interval = max(settings.get("interval_seconds") or 40, MIN_INTERVAL)
                    body, options = await prepare_message(message)
                    for g in due:
                        if generation != post_generation or clock() < flood_until:
                            break
                        active[g] = asyncio.create_task(
                            scheduled_post(g, body, options, interval, generation))
                        await asyncio.sleep(GROUP_GAP)
                await asyncio.sleep(5)
            except Exception:
                log.exception("Sender loop error")
                await asyncio.sleep(10)
    finally:
        for task in active.values():
            task.cancel()
        await asyncio.gather(*active.values(), return_exceptions=True)


# ---------- Auto mute + Auto leave ----------
ME_ID = None
join_cache = {}                 # channel_id -> join datetime (False = pata nahi)
maint = {"last_leave": 0, "gap": 6 * 3600}


def get_keep(settings):
    raw = settings.get("keep_list") or ""
    return [g.strip() for g in raw.split(",") if g.strip()]


def norm(g):
    g = clean(g)
    if g.lstrip("-").isdigit():
        n = str(abs(int(g)))
        if n.startswith("100") and len(n) > 10:
            n = n[3:]
        return ("id", int(n))
    return ("un", g.lstrip("@").lower())


def build_protected(settings):
    """Jo groups bhejne ke liye set hain + keep list = kabhi leave nahi honge."""
    ids, names = set(), set()
    for g in get_groups(settings) + get_keep(settings):
        kind, val = norm(g)
        (ids if kind == "id" else names).add(val)
    for chat_id in (settings.get("reply_groups") or {}):
        ids.add(utils.resolve_id(int(chat_id))[0])
    return ids, names


def is_protected(ent, prot):
    ids, names = prot
    if ent.id in ids:
        return True
    un = set()
    if getattr(ent, "username", None):
        un.add(ent.username.lower())
    for u in getattr(ent, "usernames", None) or []:
        un.add(u.username.lower())
    return bool(un & names)


def is_muted(d):
    ns = getattr(d.dialog, "notify_settings", None)
    mu = getattr(ns, "mute_until", None)
    if isinstance(mu, datetime):
        return mu.timestamp() > time.time()
    return bool(mu and mu > time.time())


async def mute_entity(ent):
    peer = await client.get_input_entity(ent)
    await client(UpdateNotifySettingsRequest(
        peer=InputNotifyPeer(peer=peer),
        settings=InputPeerNotifySettings(mute_until=MUTE_FOREVER),
    ))


async def mute_sweep(limit=30):
    """Jo group/channel unmuted hain unko mute karta hai."""
    n = 0
    async for d in client.iter_dialogs():
        if not isinstance(d.entity, (Channel, Chat)):
            continue
        if is_muted(d):
            continue
        try:
            await mute_entity(d.entity)
            n += 1
            print("muted:", getattr(d.entity, "title", "?"))
        except FloodWaitError as e:
            await asyncio.sleep(e.seconds + 1)
            break
        except Exception as e:
            print("mute fail:", repr(e))
        await asyncio.sleep(1)
        if n >= limit:
            break
    return n


async def get_join_date(ent):
    r = await client(GetParticipantRequest(ent, "me"))
    return getattr(r.participant, "date", None)


async def find_old(days, prot, limit=None):
    """days se purane join wale (entity, date) list. Owner/admin aur protected skip."""
    out = []
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    async for d in client.iter_dialogs():
        ent = d.entity
        if not isinstance(ent, Channel):
            continue            # purane type ke basic groups ka join date nahi milta
        if getattr(ent, "creator", False) or getattr(ent, "admin_rights", None):
            continue
        if is_protected(ent, prot):
            continue
        jd = join_cache.get(ent.id)
        if jd is None:
            try:
                jd = await get_join_date(ent) or False
            except FloodWaitError as e:
                await asyncio.sleep(e.seconds + 1)
                continue
            except Exception:
                jd = False
            join_cache[ent.id] = jd
            await asyncio.sleep(1.5)
        if jd and jd <= cutoff:
            out.append((ent, jd))
            if limit and len(out) >= limit:
                break
    return out


async def leave_sweep(settings):
    days = settings.get("leave_days") or 7
    old = await find_old(days, build_protected(settings), limit=LEAVE_BATCH)
    for ent, jd in old:
        try:
            await client(LeaveChannelRequest(ent))
            join_cache.pop(ent.id, None)
            await client.send_message("me", f"🚪 Left: {ent.title}\nJoined: {jd:%d %b %Y}")
        except FloodWaitError as e:
            await asyncio.sleep(e.seconds + 1)
            break
        except Exception as e:
            print("leave fail:", repr(e))
        await asyncio.sleep(LEAVE_GAP)
    return len(old) >= LEAVE_BATCH     # True = abhi aur bache honge


async def run_preview(event):
    try:
        st = await get_settings()
        days = st.get("leave_days") or 7
        await event.reply(f"Scan ho raha hai ({days} din se purane)... thoda time lagega.")
        old = await find_old(days, build_protected(st))
        if not old:
            await event.reply("Koi group/channel leave hone wala nahi hai ✅")
            return
        lines = [f"{i}. {e.title} ({jd:%d %b %Y})" for i, (e, jd) in enumerate(old[:40], 1)]
        more = f"\n...aur {len(old) - 40}" if len(old) > 40 else ""
        await event.reply(f"Ye {len(old)} leave honge (autoleave ON hone par):\n" + "\n".join(lines) + more)
    except Exception as e:
        await event.reply(f"❌ Error: {repr(e)[:300]}")


async def run_muteall(event):
    try:
        await event.reply("Mute ho raha hai...")
        total = 0
        while True:
            n = await mute_sweep()
            total += n
            if n == 0:
                break
        await event.reply(f"🔕 {total} group/channel mute kiye.")
    except Exception as e:
        await event.reply(f"❌ Error: {repr(e)[:300]}")


async def on_join(event):
    """Khud kisi group/channel me join karte hi mute."""
    try:
        if not (event.user_joined or event.user_added):
            return
        if ME_ID not in (event.user_ids or []):
            return
        st = await get_settings()
        if st.get("auto_mute") is False:
            return
        ent = await event.get_chat()
        await mute_entity(ent)
        await client.send_message("me", f"🔕 Muted: {getattr(ent, 'title', '?')}")
    except Exception as e:
        print("join-mute fail:", repr(e))


async def maintenance_loop():
    await asyncio.sleep(30)
    while True:
        try:
            st = await get_settings()
            if st.get("auto_mute") is not False:
                await mute_sweep()
            if st.get("auto_leave") and time.time() - maint["last_leave"] > maint["gap"]:
                more = await leave_sweep(st)
                maint["last_leave"] = time.time()
                maint["gap"] = 30 * 60 if more else 6 * 3600
        except Exception as e:
            print("maintenance error:", repr(e))
        await asyncio.sleep(600)


# ---------- Mini web server (Render free Web Service ke liye) ----------
async def handle_http(reader, writer):
    try:
        # UptimeRobot may send HEAD. No Telegram calls per public request.
        request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
        ready = telegram_ready and client.is_connected()
        status = b"200 OK" if ready else b"503 Service Unavailable"
        body = b"OK" if ready else b"Telegram unavailable"
        writer.write(
            b"HTTP/1.1 " + status + b"\r\nContent-Type: text/plain\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Cache-Control: no-store\r\nConnection: close\r\n\r\n"
        )
        if not request.startswith(b"HEAD "):
            writer.write(body)
        await writer.drain()
    except (TimeoutError, ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        pass
    finally:
        writer.close()


async def check_telegram():
    global telegram_ready
    failures = 0
    last_report = time.monotonic()
    while True:
        await asyncio.sleep(CHECK_INTERVAL if not failures else 10)
        try:
            await asyncio.wait_for(client(PingRequest(time.monotonic_ns())), CHECK_TIMEOUT)
        except (TimeoutError, ConnectionError) as exc:
            telegram_ready = False
            failures += 1
            log.warning("Telegram ping failed (%d/2): %s", failures, type(exc).__name__)
            if failures >= 2:
                raise
        else:
            if failures:
                log.info("Telegram ping recovered")
            elif time.monotonic() - last_report >= 300:
                log.info("Telegram ping OK")
                last_report = time.monotonic()
            telegram_ready = True
            failures = 0


async def run_connected():
    global telegram_ready
    tasks = [
        asyncio.create_task(client.run_until_disconnected(), name="Telegram"),
        asyncio.create_task(check_telegram(), name="heartbeat"),
        asyncio.create_task(sender_loop(), name="sender"),
        asyncio.create_task(maintenance_loop(), name="maintenance"),
    ]
    telegram_ready = True
    try:
        # A clean disconnect must also stop this generation of workers.
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if not task.cancelled():
                task.result()  # propagate errors, including session revocation
        log.warning("Task ended: %s", ", ".join(t.get_name() for t in done))
    finally:
        telegram_ready = False
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class InvalidSession(RuntimeError):
    pass


async def supervise():
    global ME_ID
    delay = 5
    while True:
        connected_at = None
        flood_delay = 0
        try:
            # A server cannot answer interactive login prompts.
            await asyncio.wait_for(client.connect(), timeout=60)
            me = await asyncio.wait_for(client.get_me(), timeout=30)
            if me is None:
                raise InvalidSession("SESSION_STRING is no longer authorized")
            ME_ID = me.id
            connected_at = time.monotonic()
            log.info("Userbot started")
            await run_connected()
        except (AuthKeyDuplicatedError, UnauthorizedError, InvalidSession):
            log.error("Telegram session invalid. Check SESSION_STRING and other deployments.")
            raise
        except FloodWaitError as exc:
            flood_delay = exc.seconds + 1
            log.warning("Telegram FloodWait for %ds", exc.seconds)
        except Exception:
            log.exception("Telegram connection or worker failed")
        finally:
            await client.disconnect()

        if connected_at is not None and time.monotonic() - connected_at > 300:
            delay = 5
        wait = max(delay, flood_delay)
        log.warning("Reconnecting to Telegram in %ds", wait)
        await asyncio.sleep(wait)
        delay = min(60, delay * 2)


async def main():
    global client, http, startup_ready_at
    startup_ready_at = clock() + GROUP_COOLDOWN
    client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
    client.add_event_handler(commands, events.NewMessage(chats="me", outgoing=True))
    client.add_event_handler(on_join, events.ChatAction)
    client.add_event_handler(auto_reply, events.NewMessage(incoming=True))
    port = int(os.environ.get("PORT", 10000))
    server = await asyncio.start_server(handle_http, "0.0.0.0", port)
    log.info("Health server on port %d", port)
    async with server, httpx.AsyncClient(timeout=15) as http:
        await supervise()


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    log.setLevel(logging.INFO)
    logging.getLogger("telethon.client.users").setLevel(logging.INFO)
    asyncio.run(main())
