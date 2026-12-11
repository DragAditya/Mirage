"""
Telegram backup: keeps Mirage's data alive on hosts that wipe files (like Render's free plan).

When something changes, the data folder is zipped, encrypted with SECRET_KEY and sent to the
owner's Telegram chat as one pinned file ("mirage-backup.bin"). On start-up, if the data folder
is empty, the pinned file is downloaded and unpacked again.

Needs: SECRET_KEY and ALLOWED_USER_IDS as environment variables (so they survive restarts too).
On by default on Render's free plan; set TELEGRAM_BACKUP=1 to turn it on anywhere, 0 to turn it off.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import time
import zipfile

import bot

log = logging.getLogger("mirage.backup")

FILES = ["config.json", "state.json", "secrets.json", "sent_log.csv", "template.txt"]
NAME = "mirage-backup.bin"
STATE = {"last_hash": "", "msg_id": None, "last_time": 0.0, "note": ""}


def enabled() -> bool:
    flag = (os.environ.get("TELEGRAM_BACKUP") or bot.CONFIG.get("telegram_backup") or "auto").lower()
    if flag in ("0", "false", "no", "off"):
        return False
    wanted = flag in ("1", "true", "yes", "on") or bot.FREE_PLAN or bool(os.environ.get("RENDER"))
    return wanted and bool(os.environ.get("SECRET_KEY", "").strip())


def why_off() -> str:
    if not os.environ.get("SECRET_KEY", "").strip():
        return "Set SECRET_KEY as an environment variable to turn on Telegram backup."
    return "Telegram backup is off."


def _env_owner() -> int | None:
    ids = [int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x.isdigit()]
    return ids[0] if ids else None


def owner() -> int | None:
    o = _env_owner()
    if o:
        return o
    owners = sorted(bot.owners())
    return owners[0] if owners else None


def _pack() -> tuple[bytes, str]:
    buf = io.BytesIO()
    h = hashlib.sha256()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in FILES:
            p = bot.DATA / name
            if p.exists():
                data = p.read_bytes()
                z.writestr(name, data)
                h.update(name.encode() + b"\0" + data)
    return bot._fernet().encrypt(buf.getvalue()), h.hexdigest()


def _unpack(blob: bytes) -> list[str]:
    raw = bot._fernet().decrypt(blob)
    restored = []
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        for name in z.namelist():
            if name not in FILES:  # only our own files, never paths
                continue
            target = bot.DATA / name  # restore only runs when the data was lost, so the backup wins
            target.write_bytes(z.read(name))
            try:
                os.chmod(target, 0o600)
            except Exception:
                pass
            restored.append(name)
    return restored


async def restore(token: str) -> list[str]:
    """Bring the data back from the pinned backup, if the data folder lost it."""
    if not enabled():
        return []
    if (bot.DATA / "state.json").exists() and (bot.DATA / "sent_log.csv").exists():
        return []  # nothing was lost
    chat_id = _env_owner()
    if not chat_id:
        STATE["note"] = "Set ALLOWED_USER_IDS so the backup can be found after a restart."
        return []
    from telegram import Bot
    try:
        async with Bot(token) as b:
            chat = await b.get_chat(chat_id)
            pm = chat.pinned_message
            if not (pm and pm.document and pm.document.file_name == NAME):
                STATE["note"] = "No backup in Telegram yet."
                return []
            f = await b.get_file(pm.document.file_id)
            blob = bytes(await f.download_as_bytearray())
        restored = _unpack(blob)
        STATE["msg_id"] = pm.message_id
        bot.reload_state()
        STATE["last_hash"] = _pack()[1]
        STATE["note"] = f"Restored from Telegram: {', '.join(restored) or 'nothing new'}"
        log.info(STATE["note"])
        return restored
    except Exception as ex:
        STATE["note"] = f"Couldn't restore the backup ({type(ex).__name__}: {ex})"
        log.warning(STATE["note"])
        return []


async def save(tg_bot, force: bool = False) -> bool:
    """Send a new backup if anything changed. Returns True if one was sent."""
    if not enabled() or tg_bot is None:
        return False
    chat_id = owner()
    if not chat_id:
        return False
    blob, digest = await asyncio.to_thread(_pack)
    if digest == STATE["last_hash"] and not force:
        return False
    try:
        msg = await tg_bot.send_document(
            chat_id, io.BytesIO(blob), filename=NAME, disable_notification=True,
            caption="🔒 Mirage backup (encrypted). Keep it pinned: I use it to remember everything after a restart.")
        try:
            await tg_bot.pin_chat_message(chat_id, msg.message_id, disable_notification=True)
        except Exception as ex:
            log.warning("Couldn't pin the backup: %s", ex)
        old, STATE["msg_id"] = STATE["msg_id"], msg.message_id
        if old and old != msg.message_id:
            try:
                await tg_bot.delete_message(chat_id, old)
            except Exception:
                pass
        STATE.update(last_hash=digest, last_time=time.time(), note="")
        log.info("Backup saved to Telegram (%d bytes)", len(blob))
        return True
    except Exception as ex:
        STATE["note"] = f"Backup failed ({type(ex).__name__}: {ex})"
        log.warning(STATE["note"])
        return False


async def loop(runner, every: float = 30):
    """Check for changes every `every` seconds and back them up."""
    while True:
        await asyncio.sleep(every)
        app = runner.app
        if app is not None:
            await save(app.bot)
