#!/usr/bin/env python3
"""
Mirage - Telegram bot.

Runs anywhere:
  * on your computer:   python bot.py            (polling, no public URL needed)
  * on Render:          web service (webhook) or background worker (polling)

Everything the terminal app does, from Telegram: sign in, send a file or paste
contacts, review, choose the email, preview, test, send with live progress,
pause / resume / stop, download and import the log, change settings.

No .env needed: on first run it asks for the bot token (in the terminal, or on
the web panel when hosted), then you pair your Telegram account with a one-time
code. Only paired owners can use the bot.
"""

from __future__ import annotations

import asyncio
import functools
import csv
import hashlib
import html
import json
import logging
import os
import random
import shutil
import smtplib
import tempfile
import time
from datetime import datetime
from pathlib import Path

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (Application, ApplicationBuilder, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, TypeHandler, filters)

import mirage as mm

# --------------------------------------------------------------------------
# Configuration (environment variables)
# --------------------------------------------------------------------------

HERE = Path(__file__).resolve().parent
mm.load_env(HERE / ".env")

DATA = Path(os.environ.get("DATA_DIR", HERE / "data"))
DATA.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = DATA / "config.json"
PORT = int(os.environ.get("PORT", "8080"))


def _private_write(path: Path, text: str):
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def load_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8")) if CONFIG_FILE.exists() else {}
    except Exception:
        return {}


def save_config(cfg: dict):
    _private_write(CONFIG_FILE, json.dumps(cfg, indent=2))


CONFIG = load_config()


def get_token() -> str:
    return os.environ.get("TELEGRAM_BOT_TOKEN", "").strip() or CONFIG.get("token", "")


def owners() -> set[int]:
    env = {int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x.isdigit()}
    return env | {int(x) for x in CONFIG.get("owners", [])}


def _secret_key() -> str:
    """SECRET_KEY from the environment, or one generated once and kept in the data folder."""
    if os.environ.get("SECRET_KEY", "").strip():
        return os.environ["SECRET_KEY"].strip()
    f = DATA / "secret.key"
    if not f.exists():
        import secrets as _s
        _private_write(f, _s.token_urlsafe(32))
    return f.read_text(encoding="utf-8").strip()


SECRET_KEY = _secret_key()


def public_url() -> str:
    """The public https address, when the host gives one (then Telegram uses a webhook)."""
    e = os.environ
    for k in ("PUBLIC_URL", "WEBHOOK_URL", "RENDER_EXTERNAL_URL"):
        if e.get(k):
            return e[k].rstrip("/")
    for k in ("RAILWAY_PUBLIC_DOMAIN", "KOYEB_PUBLIC_DOMAIN", "SPACE_HOST", "FLY_APP_NAME"):
        if e.get(k):
            host = e[k] + (".fly.dev" if k == "FLY_APP_NAME" else "")
            return "https://" + host.rstrip("/")
    return CONFIG.get("public_url", "").rstrip("/")


# One-time code to pair your Telegram account as the owner (shown in the terminal / web panel / log).
# Kept in config.json until someone pairs, so every way of running Mirage shows the same code.
import secrets as _secrets


def new_pair_code() -> str:
    code = f"{_secrets.randbelow(10**6):06d}"
    CONFIG["pair_code"] = code
    save_config(CONFIG)
    PAIR.update(code=code, fails=0)
    return code


PAIR = {"code": CONFIG.get("pair_code") or "", "fails": 0}
if not PAIR["code"]:
    new_pair_code()
FREE_PLAN = os.environ.get("FREE_PLAN", "").lower() in {"1", "true", "yes"}
DEFAULT_NAME = os.environ.get("FROM_NAME", "")

DATA.mkdir(parents=True, exist_ok=True)
STATE_FILE, SECRETS_FILE = DATA / "state.json", DATA / "secrets.json"
LOG = DATA / "sent_log.csv"
TEMPLATE = DATA / "template.txt"
if not TEMPLATE.exists() and (HERE / "template.txt").exists():
    shutil.copy(HERE / "template.txt", TEMPLATE)

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # the bot token appears in request URLs
log = logging.getLogger("mirage.bot")

SMTP_PRESETS = {
    "gmail": ("Gmail", "smtp.gmail.com", 587, "Create one at myaccount.google.com/apppasswords (2-Step Verification on)"),
    "outlook": ("Outlook", "smtp-mail.outlook.com", 587, "Your password, or an app password if 2-step sign-in is on"),
    "yahoo": ("Yahoo", "smtp.mail.yahoo.com", 465, "Yahoo Account Security > Generate app password"),
    "zoho": ("Zoho (India)", "smtp.zoho.in", 465, "Zoho Accounts > Security > App passwords"),
    "custom": ("Custom SMTP", "", 0, "The SMTP password or app password from your provider"),
}
API_PRESETS = {
    "brevo": ("Brevo", "Brevo > SMTP & API > API Keys > Generate. Free plan: 300 emails a day"),
    "sendgrid": ("SendGrid", "SendGrid > Settings > API Keys > Create, with Mail Send access"),
}

# --------------------------------------------------------------------------
# Storage: settings in state.json, secrets encrypted with SECRET_KEY
# --------------------------------------------------------------------------


def _fernet():
    if not SECRET_KEY:
        return None
    from cryptography.fernet import Fernet
    import base64
    key = base64.urlsafe_b64encode(hashlib.sha256(SECRET_KEY.encode()).digest())
    return Fernet(key)


class Store:
    def __init__(self):
        self.state = {"accounts": [], "active": None, "delay": 45, "max": 50, "daily": 0, "test_to": "",
                      "signature": "", "opt_out": False, "log_after": True}
        self.secrets: dict[str, str] = {}  # in memory, decrypted
        if STATE_FILE.exists():
            try:
                self.state.update(json.loads(STATE_FILE.read_text(encoding="utf-8")))
            except Exception:
                log.warning("state.json unreadable, starting fresh")
        f = _fernet()
        if f and SECRETS_FILE.exists():
            try:
                enc = json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
                self.secrets = {k: f.decrypt(v.encode()).decode() for k, v in enc.items()}
            except Exception:
                log.warning("secrets.json could not be decrypted (SECRET_KEY changed?), ignoring it")
        self._add_env_account()

    def _add_env_account(self):
        """An account defined by environment variables (recommended on servers)."""
        e = os.environ
        acc = None
        if e.get("GOOGLE_REFRESH_TOKEN") and e.get("GOOGLE_CLIENT_ID") and e.get("GOOGLE_CLIENT_SECRET"):
            sender = mm.clean_email(e.get("FROM_EMAIL", "")) or ""
            acc = {"id": "env", "kind": "gmail", "provider": "Google", "from_email": sender, "user": sender}
            self.secrets["env"] = json.dumps({"refresh_token": e["GOOGLE_REFRESH_TOKEN"],
                                              "client_id": e["GOOGLE_CLIENT_ID"],
                                              "client_secret": e["GOOGLE_CLIENT_SECRET"]})
        elif e.get("BREVO_API_KEY") or e.get("SENDGRID_API_KEY"):
            api = "brevo" if e.get("BREVO_API_KEY") else "sendgrid"
            sender = e.get("FROM_EMAIL", "")
            if mm.clean_email(sender):
                acc = {"id": "env", "kind": "api", "api": api, "provider": API_PRESETS[api][0],
                       "from_email": sender, "user": sender}
                self.secrets["env"] = e.get("BREVO_API_KEY") or e.get("SENDGRID_API_KEY")
        elif e.get("SMTP_HOST") and e.get("SMTP_USER") and e.get("SMTP_PASSWORD"):
            acc = {"id": "env", "kind": "smtp", "provider": "SMTP (env)", "host": e["SMTP_HOST"],
                   "port": int(e.get("SMTP_PORT", "587")), "user": e["SMTP_USER"],
                   "from_email": e.get("FROM_EMAIL") or e["SMTP_USER"]}
            self.secrets["env"] = e["SMTP_PASSWORD"]
        if acc:
            acc.update(from_name=e.get("FROM_NAME", ""), reply_to=e.get("REPLY_TO", ""), env=True)
            self.state["accounts"] = [a for a in self.state["accounts"] if a["id"] != "env"] + [acc]
            if not self.active:
                self.state["active"] = "env"

    def save(self):
        STATE_FILE.write_text(json.dumps(
            {**self.state, "accounts": [a for a in self.state["accounts"] if not a.get("env")]}, indent=2),
            encoding="utf-8")
        f = _fernet()
        if f:
            keep = {k: f.encrypt(v.encode()).decode() for k, v in self.secrets.items() if k != "env"}
            SECRETS_FILE.write_text(json.dumps(keep), encoding="utf-8")
        for p in (STATE_FILE, SECRETS_FILE):
            try:
                os.chmod(p, 0o600)
            except Exception:
                pass

    @property
    def accounts(self) -> list[dict]:
        return self.state["accounts"]

    @property
    def active(self) -> dict | None:
        a = next((a for a in self.accounts if a["id"] == self.state.get("active")), None)
        return a if a and a["id"] in self.secrets else None

    def add(self, acc: dict, secret: str):
        self.state["accounts"] = [a for a in self.accounts if a["id"] != acc["id"]] + [acc]
        self.secrets[acc["id"]] = secret
        self.state["active"] = acc["id"]
        self.save()

    def remove(self, aid: str):
        self.state["accounts"] = [a for a in self.accounts if a["id"] != aid or a.get("env")]
        self.secrets.pop(aid, None) if aid != "env" else None
        if self.state.get("active") == aid:
            self.state["active"] = None
        self.save()


STORE = Store()


def reload_state():
    """Re-read the data folder (after a backup was restored into it)."""
    global STORE
    CONFIG.clear()
    CONFIG.update(load_config())
    if CONFIG.get("pair_code"):
        PAIR.update(code=CONFIG["pair_code"], fails=0)
    STORE = Store()


def make_sender(acc: dict):
    secret = STORE.secrets.get(acc["id"], "")
    if acc["kind"] == "gmail":
        g = json.loads(secret or "{}")
        s = mm.GmailApiSender(g.get("refresh_token", ""), g.get("client_id", ""), g.get("client_secret", ""),
                              acc.get("from_email", ""), acc.get("from_name", ""), acc.get("reply_to", ""))
        return s
    if acc["kind"] == "api":
        return mm.HttpApiSender(acc["api"], secret, acc["from_email"], acc.get("from_name", ""),
                                acc.get("reply_to", ""))
    return mm.Sender(smtp_cfg(acc))


def smtp_cfg(acc: dict) -> dict:
    return {"host": acc.get("host", ""), "port": int(acc.get("port", 587)), "user": acc.get("user", ""),
            "password": STORE.secrets.get(acc["id"], ""), "from_name": acc.get("from_name", ""),
            "from_email": acc.get("from_email") or acc.get("user", ""), "reply_to": acc.get("reply_to", "")}


def check_account(acc: dict) -> str | None:
    s = make_sender(acc)
    try:
        s.connect()
        return None
    except smtplib.SMTPAuthenticationError:
        if acc["kind"] == "gmail":
            return "Google sign-in expired or was removed. Sign in with Google again."
        return "Login rejected. Check the app password / API key."
    except smtplib.SMTPServerDisconnected:
        return "The server closed the connection while signing in (often a wrong password)."
    except (OSError, smtplib.SMTPException) as ex:
        hint = ""
        if acc["kind"] == "smtp" and public_url():
            hint = (" If this runs on Render's free plan, SMTP ports are blocked there: "
                    "use a Brevo or SendGrid API account instead.")
        return f"Couldn't connect ({type(ex).__name__}: {ex}).{hint}"
    except Exception as ex:
        return f"{type(ex).__name__}: {ex}"
    finally:
        s.close()


def acc_label(a: dict) -> str:
    how = {"api": "API", "gmail": "Google sign-in"}.get(a["kind"], "SMTP")
    return f"{a.get('from_email') or a.get('user')} · {a.get('provider', '')} ({how})" + (" · env" if a.get("env") else "")


# --------------------------------------------------------------------------
# Telegram helpers
# --------------------------------------------------------------------------

def esc(s) -> str:
    return html.escape(str(s), quote=False)


def kb(*rows) -> Kb:
    return Kb([[Btn(t, callback_data=d) for t, d in row] for row in rows])


def host_name() -> str:
    e = os.environ
    for key, name in (("RENDER", "Render"), ("KOYEB_PUBLIC_DOMAIN", "Koyeb"), ("RAILWAY_PUBLIC_DOMAIN", "Railway"),
                      ("FLY_APP_NAME", "Fly.io"), ("SPACE_HOST", "Hugging Face")):
        if e.get(key):
            return name
    return "a server" if public_url() else "your computer"


def dashboard_url() -> str:
    """The web dashboard's address, when this copy of Mirage has a public one."""
    return public_url()


def main_kb() -> Kb:
    rows = [[Btn("✉️ New campaign", callback_data="new"), Btn("📊 Status", callback_data="status")],
            [Btn("👤 Accounts", callback_data="accounts"), Btn("⚙️ Settings", callback_data="settings")],
            [Btn("📋 Sent log", callback_data="log"), Btn("❓ Help", callback_data="help")]]
    last = [Btn("ℹ️ About", callback_data="about")]
    if dashboard_url():
        last.insert(0, Btn("🌐 Dashboard", url=dashboard_url()))
    rows.append(last)
    return Kb(rows)


BACK_KB = kb([("⬅️ Menu", "menu")])


async def say(update: Update, text: str, markup=None, edit: bool = False):
    """Send (or edit, when answering a button) an HTML message."""
    if edit and update.callback_query:
        try:
            return await update.callback_query.edit_message_text(text, parse_mode=ParseMode.HTML,
                                                                 reply_markup=markup, disable_web_page_preview=True)
        except BadRequest as ex:
            if "not modified" in str(ex):
                return None
    return await update.effective_chat.send_message(text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                                    disable_web_page_preview=True)


def authorised(fn):
    @functools.wraps(fn)
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if not user or user.id not in owners():
            if update.effective_chat and update.effective_chat.type == "private":
                if not owners():
                    msg = ("👋 <b>Hi, I'm Mirage.</b> I'm running, but I don't have an owner yet.\n\n"
                           "To make me yours, send <code>/start</code> followed by the 6-digit code shown where "
                           "Mirage is running (the terminal app's Telegram screen, the server log, or the web panel).\n\n"
                           "Example: <code>/start 123456</code>")
                else:
                    msg = (f"⛔ This bot is private and belongs to someone else.\n"
                           f"Your Telegram user ID is <code>{user.id if user else '?'}</code>.")
                await update.effective_chat.send_message(msg, parse_mode=ParseMode.HTML)
            if update.callback_query:
                await update.callback_query.answer()
            log.warning("Blocked user %s", user.id if user else None)
            return
        if update.callback_query:
            await update.callback_query.answer()
        return await fn(update, ctx)
    return wrapper


STARTED = time.time()
OPT_OUT_LINE = "P.S. If you'd rather not get emails from me, just reply \"no\" and I won't write again."


def sent_since(days: int = 0) -> int:
    """Emails sent today (days=0) or in the last `days` days, from the sent log."""
    if not LOG.exists():
        return 0
    from datetime import date, timedelta
    first = (date.today() - timedelta(days=days)).isoformat()
    with LOG.open(encoding="utf-8") as f:
        return sum(1 for r in csv.DictReader(f) if r.get("status") == "sent" and r.get("time", "")[:10] >= first)


def daily_left() -> int | None:
    """How many more emails today's limit allows (None = no limit)."""
    lim = int(STORE.state.get("daily") or 0)
    return max(0, lim - sent_since(0)) if lim else None


def campaign_size(n_jobs: int) -> int:
    n = min(n_jobs, STORE.state["max"])
    left = daily_left()
    return n if left is None else min(n, left)


def finish_body(body: str) -> str:
    """Add the signature and opt-out line from Settings to an email body."""
    sig = (STORE.state.get("signature") or "").strip()
    if sig and sig not in body:
        body = body.rstrip() + "\n\n" + sig
    if STORE.state.get("opt_out") and OPT_OUT_LINE not in body:
        body = body.rstrip() + "\n\n" + OPT_OUT_LINE
    return body


def uptime() -> str:
    m = int(time.time() - STARTED) // 60
    return f"{m // 1440}d {m // 60 % 24}h {m % 60}m" if m >= 1440 else f"{m // 60}h {m % 60}m"


def bar(done: int, total: int, width: int = 18) -> str:
    filled = round(width * done / total) if total else width
    return "▓" * filled + "░" * (width - filled)


# --------------------------------------------------------------------------
# Screens
# --------------------------------------------------------------------------

def menu_text() -> str:
    acc = STORE.active
    who = f"Signed in as <b>{esc(acc_label(acc))}</b>" if acc else "⚠️ No account yet: tap <b>Accounts</b> to sign in"
    running = CAMPAIGN.get("task") and not CAMPAIGN["task"].done()
    extra = "\n🟢 A campaign is running: tap <b>Status</b>." if running else ""
    return f"<b>📬 Mirage</b>\n{who}{extra}"


@authorised
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    await say(update, menu_text(), main_kb())


async def cmd_start_or_pair(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/start, or /start CODE to become the owner while the bot has none."""
    user = update.effective_user
    if user and not owners() and update.effective_chat.type == "private":
        code = (ctx.args[0] if ctx.args else "").strip()
        if code and _secrets.compare_digest(code, PAIR["code"]):
            CONFIG["owners"] = sorted(set(CONFIG.get("owners", [])) | {user.id})
            new_pair_code()  # the used code stops working
            import render_sync
            render_sync.push_soon(["ALLOWED_USER_IDS"])
            log.info("Paired owner %s", user.id)
            extra = ""
            import render_sync as _rs
            if (FREE_PLAN or os.environ.get("RENDER")) and not os.environ.get("ALLOWED_USER_IDS") \
                    and not (_rs.available() and _rs.auto()):
                extra = (f"\n\n⚠️ This host forgets files when it restarts. So I always remember you, add this "
                         f"in your host's Environment settings:\n<code>ALLOWED_USER_IDS</code> = <code>{user.id}</code>")
            await update.effective_chat.send_message("✅ Paired. This bot now answers only you." + extra,
                                                     parse_mode=ParseMode.HTML)
        elif code:
            PAIR["fails"] += 1
            if PAIR["fails"] >= 5:  # stop guessing: new code
                new_pair_code()
                log.warning("Too many wrong pairing codes. New code: %s", PAIR["code"])
            await update.effective_chat.send_message("❌ Wrong code. Check the terminal or web panel.")
            return
    return await cmd_start(update, ctx)


@authorised
async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await say(update, HELP, BACK_KB, edit=bool(update.callback_query))


HELP = (
    "<b>❓ What Mirage can do</b>\n\n"
    "<b>Contacts</b>: send a file (<code>.xlsx .csv .docx .pdf .txt .html</code>) or paste lines like "
    "<code>Ambak, info@ambak.com, https://ambak.com</code>. Duplicates and fake addresses are dropped.\n\n"
    "<b>Email accounts</b>: 🔐 Sign in with Google (works on free hosts) · Gmail, Outlook, Yahoo, Zoho or any SMTP "
    "with an app password · Brevo or SendGrid API key.\n\n"
    "<b>Template</b>: first line <code>Subject: ...</code>, blank line, then the body. <code>{Company}</code>, "
    "<code>{Website}</code>, <code>{email}</code> and any column from your file are filled in per person.\n\n"
    "<b>Sending</b>: preview every email with ◀ ▶, send a test to yourself, then send. Live progress with "
    "⏸ Pause, ▶️ Resume and ⏹ Stop. One email at a time, about 45s apart.\n\n"
    "<b>Safety</b>: nobody is emailed twice (sent log), only you can use this bot, passwords and codes are "
    "deleted from the chat and stored encrypted.\n\n"
    "<b>Settings</b>: gap between emails, max per campaign, daily limit, name, reply-to, signature, "
    "test address, opt-out line, log after each campaign.\n\n"
    "<b>Commands</b>\n"
    "/new start a campaign · /status live progress · /pause /resume /stop\n"
    "/template see or replace the template · /testmail send yourself a test\n"
    "/stats totals · /log sent log · /accounts email login · /settings\n"
    "/dashboard web dashboard · /backup save a backup now · /id your Telegram ID\n"
    "/ping is it alive · /about version · /cancel · /help"
)



def about_text() -> str:
    from web import RUNNER
    mode = {"webhook": "webhook", "polling": "polling"}.get(RUNNER.mode, RUNNER.mode)
    acc = STORE.active
    ok, bad = log_stats()
    where = host_name()
    lines = [f"<b>📬 Mirage</b> v{mm.__version__}",
             "Personalised email, one at a time, from Telegram, your terminal or a server.", "",
             f"<b>Running on</b>: {esc(where)} ({esc(mode)})"]
    if dashboard_url():
        lines.append(f"<b>Dashboard</b>: {esc(dashboard_url())}")
    lines += [f"<b>Sending from</b>: {esc(acc_label(acc)) if acc else 'no account yet'}",
              f"<b>Sent so far</b>: {ok} · failed {bad}"]
    try:
        import backup
        if backup.enabled():
            lines.append("<b>Backup</b>: encrypted, pinned in this chat")
    except Exception:
        pass
    lines += ["", f"Open source: {mm.REPO_URL}"]
    return "\n".join(lines)


def about_kb() -> Kb:
    rows = []
    if dashboard_url():
        rows.append([Btn("🌐 Open dashboard", url=dashboard_url())])
    rows.append([Btn("⭐ GitHub", url=mm.REPO_URL), Btn("❓ Help", callback_data="help")])
    rows.append([Btn("⬅️ Menu", callback_data="menu")])
    return Kb(rows)


@authorised
async def cmd_about(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await say(update, about_text(), about_kb(), edit=bool(update.callback_query))


BOT_DESCRIPTION = (
    "Mirage sends personalised emails, one at a time, from your Gmail or any email account.\n\n"
    "• Send a spreadsheet, Word file, PDF or a pasted list\n"
    "• Each person gets their own email with their name filled in\n"
    "• Preview, test, then send with live progress, pause and stop\n"
    "• Nobody gets the same email twice\n\n"
    "This is a private bot: it only answers its owner. Tap Start to begin."
)
BOT_SHORT = "Personalised email from Telegram: upload a list, preview, send one by one."


async def setup_profile(app: Application):
    """Description, short description and logo, set once so the bot looks right in Telegram."""
    b = app.bot
    try:
        if (await b.get_my_description()).description != BOT_DESCRIPTION:
            await b.set_my_description(BOT_DESCRIPTION)
        if (await b.get_my_short_description()).short_description != BOT_SHORT:
            await b.set_my_short_description(BOT_SHORT)
    except Exception as ex:
        log.info("Couldn't set the bot description: %s", ex)
    try:
        photos = await b.get_user_profile_photos(b.id, limit=1)
        avatar = HERE / "assets" / "telegram-avatar.jpg"
        if photos.total_count == 0 and avatar.exists():  # never replace a photo you chose yourself
            from telegram import InputProfilePhotoStatic
            await b.set_my_profile_photo(InputProfilePhotoStatic(avatar.read_bytes()))
            log.info("Set the Mirage logo as the bot's profile photo")
    except Exception as ex:
        log.info("Couldn't set the bot photo: %s", ex)


# ---- Accounts ----

@authorised
async def show_accounts(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    rows = []
    for a in STORE.accounts:
        mark = "● " if a["id"] == STORE.state.get("active") else ""
        ok = "" if a["id"] in STORE.secrets else " (needs sign-in)"
        rows.append([(f"{mark}{acc_label(a)}{ok}"[:60], f"acc:{a['id']}"[:64])])
    rows += [[("➕ Add account", "accadd")], [("⬅️ Menu", "menu")]]
    note = ""
    await say(update, "<b>👤 Accounts</b>\nTap one to use or remove it." + note, kb(*rows), edit=True)


async def account_actions(update: Update, ctx, aid: str):
    a = next((x for x in STORE.accounts if x["id"] == aid), None)
    if not a:
        return await show_accounts(update, ctx)
    rows = [[("✅ Use this account", f"accuse:{aid}"[:64])], [("🔌 Test login", f"acctest:{aid}"[:64])]]
    if not a.get("env"):
        rows.append([("🗑 Sign out and remove", f"accdel:{aid}"[:64])])
    rows.append([("⬅️ Accounts", "accounts")])
    await say(update, f"<b>{esc(acc_label(a))}</b>", kb(*rows), edit=True)


async def add_account_menu(update: Update, ctx):
    await say(update, "<b>Add an account</b>\nHow do you want to send?\n\n"
                      "🔐 <b>Sign in with Google</b> works everywhere, including Render's free plan, with no password.\n"
                      "<i>The Gmail / Outlook / Yahoo password options use SMTP, which Render's free plan blocks.</i>",
              kb([("🔐 Sign in with Google (Gmail)", "accnew:google")],
                 [("Gmail (app password)", "accnew:smtp:gmail"), ("Outlook", "accnew:smtp:outlook")],
                 [("Yahoo", "accnew:smtp:yahoo"), ("Zoho", "accnew:smtp:zoho")],
                 [("Custom SMTP server", "accnew:smtp:custom")],
                 [("☁️ Brevo API", "accnew:api:brevo"), ("☁️ SendGrid API", "accnew:api:sendgrid")],
                 [("⬅️ Accounts", "accounts")]), edit=True)


async def start_account_wizard(update: Update, ctx, kind: str, preset: str):
    w = {"kind": kind, "preset": preset}
    if kind == "smtp":
        name, host, port, hint = SMTP_PRESETS[preset]
        w.update(provider=name, host=host, port=port, hint=hint)
        steps = (["host", "port"] if preset == "custom" else []) + ["email", "secret"]
    else:
        name, hint = API_PRESETS[preset]
        w.update(provider=name, api=preset, hint=hint)
        steps = ["email", "secret"]
    w["steps"] = steps
    ctx.user_data["wizard"] = w
    ctx.user_data["await"] = "wizard"
    await ask_wizard_step(update, ctx)


async def ask_wizard_step(update: Update, ctx):
    w = ctx.user_data["wizard"]
    step = w["steps"][0]
    q = {
        "host": "Send the SMTP server, e.g. <code>smtp.example.com</code>",
        "port": "Send the port: <code>587</code> (STARTTLS) or <code>465</code> (SSL)",
        "email": ("Send the address you'll send from" + (" (verified with the service)" if w["kind"] == "api" else "")),
        "secret": (f"Send the {'API key' if w['kind'] == 'api' else 'app password'}.\n<i>{esc(w['hint'])}</i>\n\n"
                   "🔒 I delete your message straight away, test the login, and store it encrypted."),
    }[step]
    await say(update, f"<b>{esc(w['provider'])}</b>\n{q}", kb([("✖ Cancel", "accounts")]))


async def wizard_input(update: Update, ctx, text: str):
    w = ctx.user_data["wizard"]
    step = w["steps"][0]
    if step == "secret":
        try:
            await update.message.delete()
        except Exception:
            await say(update, "⚠️ I couldn't delete your message. Delete it yourself.")
    text = text.strip()
    if step == "host":
        if not text or " " in text:
            return await say(update, "That doesn't look like a server name. Try again.")
        w["host"] = text
    elif step == "port":
        if not text.isdigit() or not 0 < int(text) < 65536:
            return await say(update, "Send a port number, like 587.")
        w["port"] = int(text)
    elif step == "email":
        e = mm.clean_email(text)
        if not e:
            return await say(update, "That's not a valid email address. Try again.")
        w["email"] = e
    elif step == "secret":
        secret = text.replace(" ", "") if w["kind"] == "smtp" else text
        if w["kind"] == "api":
            acc = {"id": f"api:{w['api']}:{w['email']}", "kind": "api", "api": w["api"], "provider": w["provider"],
                   "from_email": w["email"], "user": w["email"], "from_name": DEFAULT_NAME, "reply_to": ""}
        else:
            acc = {"id": f"smtp:{w['email']}", "kind": "smtp", "provider": w["provider"], "host": w["host"],
                   "port": w["port"], "user": w["email"], "from_email": w["email"],
                   "from_name": DEFAULT_NAME, "reply_to": ""}
        msg = await say(update, "⏳ Checking login...")
        STORE.secrets[acc["id"]] = secret
        err = await asyncio.to_thread(check_account, acc)
        if err:
            STORE.secrets.pop(acc["id"], None)
            await msg.edit_text(f"❌ {esc(err)}\n\nSend the {'key' if w['kind'] == 'api' else 'password'} again, "
                                "or tap Cancel.", parse_mode=ParseMode.HTML, reply_markup=kb([("✖ Cancel", "accounts")]))
            return
        STORE.add(acc, secret)
        ctx.user_data.pop("wizard", None)
        ctx.user_data.pop("await", None)
        kept = "saved (encrypted)"
        await msg.edit_text(f"✅ Signed in as <b>{esc(acc_label(acc))}</b>, login {kept}.\n"
                            "Set the name people see under ⚙️ Settings.",
                            parse_mode=ParseMode.HTML, reply_markup=main_kb())
        return
    w["steps"].pop(0)
    await ask_wizard_step(update, ctx)


# ---- Sign in with Google (Gmail API over HTTPS) ----

GOOGLE_SETUP = (
    "<b>🔐 Sign in with Google: one-time setup (about 10 min, free)</b>\n"
    "Google needs to know which app is asking. You make that app once in Google Cloud:\n\n"
    "1. Open <a href=\"https://console.cloud.google.com/projectcreate\">console.cloud.google.com</a> and create "
    "a project called <code>Mirage</code>.\n"
    "2. Turn on the <a href=\"https://console.cloud.google.com/apis/library/gmail.googleapis.com\">Gmail API</a> "
    "(tap <b>Enable</b>).\n"
    "3. Open <a href=\"https://console.cloud.google.com/auth/overview\">Google Auth Platform</a> → <b>Get started</b>: "
    "app name <code>Mirage</code>, your Gmail as support email, audience <b>External</b>.\n"
    "4. <b>Audience</b> → <b>Test users</b> → add your own Gmail.\n"
    "5. <b>Clients</b> → <b>Create client</b> → type <b>Desktop app</b> → Create → <b>Download JSON</b>.\n\n"
    "📎 Now send me that JSON file here (or paste the Client ID and Client secret, separated by a space)."
)


def google_client() -> tuple[str, str] | None:
    if os.environ.get("GOOGLE_CLIENT_ID") and os.environ.get("GOOGLE_CLIENT_SECRET"):
        return os.environ["GOOGLE_CLIENT_ID"], os.environ["GOOGLE_CLIENT_SECRET"]
    raw = STORE.secrets.get("google_client")
    if raw:
        c = json.loads(raw)
        return c["client_id"], c["client_secret"]
    return None


def parse_google_client(text: str) -> tuple[str, str] | None:
    text = text.strip()
    try:
        data = json.loads(text)
        c = data.get("installed") or data.get("web") or data
        if c.get("client_id") and c.get("client_secret"):
            return c["client_id"], c["client_secret"]
    except Exception:
        pass
    parts = text.split()
    if len(parts) == 2 and parts[0].endswith(".apps.googleusercontent.com"):
        return parts[0], parts[1]
    return None


async def start_google(update: Update, ctx):
    c = google_client()
    if not c:
        ctx.user_data["await"] = "gclient"
        return await say(update, GOOGLE_SETUP, kb([("✖ Cancel", "accounts")]), edit=bool(update.callback_query))
    url, state, verifier = mm.google_auth_link(c[0])
    ctx.user_data["google"] = {"state": state, "verifier": verifier}
    ctx.user_data["await"] = "gcode"
    await say(update,
              "<b>🔐 Sign in with Google</b>\n"
              "1. Tap <b>Sign in</b> below and choose your Gmail.\n"
              "2. If Google says the app isn't verified, tap <b>Continue</b> (it's your own app).\n"
              "3. Tap <b>Allow</b>.\n"
              "4. Your browser then shows <i>\"This site can't be reached\"</i>. That's expected: "
              "<b>copy the whole address</b> from the address bar (it starts with <code>http://localhost</code>) "
              "and paste it here.",
              Kb([[Btn("🔐 Sign in with Google", url=url)], [Btn("✖ Cancel", callback_data="accounts")]]),
              edit=bool(update.callback_query))


async def google_got_client(update: Update, ctx, text: str):
    c = parse_google_client(text)
    if not c:
        return await say(update, "That doesn't look like the Google client file. Send the downloaded JSON file, "
                                 "or paste the Client ID and Client secret separated by a space.",
                         kb([("✖ Cancel", "accounts")]))
    if update.message and update.message.text:
        try:
            await update.message.delete()
        except Exception:
            pass
    STORE.secrets["google_client"] = json.dumps({"client_id": c[0], "client_secret": c[1]})
    STORE.save()
    await say(update, "✅ Google app saved.")
    await start_google(update, ctx)


async def google_got_code(update: Update, ctx, text: str):
    g = ctx.user_data.get("google")
    c = google_client()
    if not g or not c:
        return await start_google(update, ctx)
    try:
        await update.message.delete()  # the address contains a one-time code
    except Exception:
        pass
    note = await say(update, "⏳ Finishing sign-in with Google...")
    try:
        res = await asyncio.to_thread(mm.google_exchange, text, c[0], c[1], g["state"], g["verifier"])
    except ValueError as ex:
        return await note.edit_text(f"❌ {esc(ex)}", parse_mode=ParseMode.HTML,
                                    reply_markup=kb([("🔐 Try again", "accnew:google")], [("✖ Cancel", "accounts")]))
    email = res["email"] or ""
    acc = {"id": f"gmail:{email or 'google'}", "kind": "gmail", "provider": "Google", "from_email": email,
           "user": email, "from_name": DEFAULT_NAME, "reply_to": ""}
    secret = json.dumps({"refresh_token": res["refresh_token"], "client_id": c[0], "client_secret": c[1]})
    STORE.secrets[acc["id"]] = secret
    err = await asyncio.to_thread(check_account, acc)
    if err:
        STORE.secrets.pop(acc["id"], None)
        return await note.edit_text(f"❌ {esc(err)}", parse_mode=ParseMode.HTML, reply_markup=main_kb())
    STORE.add(acc, secret)
    import render_sync
    render_sync.push_soon(["GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN", "FROM_EMAIL"])
    ctx.user_data.pop("google", None)
    ctx.user_data.pop("await", None)
    rows = [[("📧 Send a test mail now", "new")]]
    extra = ""
    if FREE_PLAN or public_url():
        extra = ("\n\n⚠️ Some free hosts (like Render's free plan) forget this when they restart. "
                 "Tap below to get 4 values to paste into your host's environment settings, so it never forgets.")
        rows.insert(0, [("🔑 Show values for my host", "genv")])
    rows.append([("⬅️ Menu", "menu")])
    await note.edit_text(f"✅ Signed in with Google as <b>{esc(email or 'your Gmail')}</b>. "
                         f"Emails now go out through Gmail over HTTPS.{extra}",
                         parse_mode=ParseMode.HTML, reply_markup=kb(*rows))


async def google_env_values(update: Update, ctx):
    acc = STORE.active
    if not acc or acc["kind"] != "gmail":
        return await say(update, "Sign in with Google first.", main_kb())
    g = json.loads(STORE.secrets.get(acc["id"], "{}"))
    text = ("<b>Add these in your host's Environment settings</b> (Render: your service → Environment). "
            "This message deletes itself in 2 minutes.\n\n"
            f"<code>GOOGLE_CLIENT_ID</code>\n<tg-spoiler>{esc(g.get('client_id', ''))}</tg-spoiler>\n\n"
            f"<code>GOOGLE_CLIENT_SECRET</code>\n<tg-spoiler>{esc(g.get('client_secret', ''))}</tg-spoiler>\n\n"
            f"<code>GOOGLE_REFRESH_TOKEN</code>\n<tg-spoiler>{esc(g.get('refresh_token', ''))}</tg-spoiler>\n\n"
            f"<code>FROM_EMAIL</code>\n{esc(acc.get('from_email', ''))}\n\n"
            "Keep these private: together they can send email as you.")
    msg = await update.effective_chat.send_message(text, parse_mode=ParseMode.HTML)

    async def later():
        await asyncio.sleep(120)
        try:
            await msg.delete()
        except Exception:
            pass
    asyncio.get_running_loop().create_task(later())  # not tracked, so it never delays a shutdown


# ---- Settings ----

@authorised
async def show_settings(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    acc = STORE.active
    s = STORE.state
    name = esc(acc.get("from_name") or "(not set)") if acc else "-"
    reply = esc(acc.get("reply_to") or "(same as sender)") if acc else "-"
    test_to = esc(s.get("test_to") or (acc.get("from_email") if acc else "") or "-")
    sig = esc((s.get("signature") or "(none)").splitlines()[0][:40])
    on = lambda v: "On" if v else "Off"
    daily = f"{s['daily']} a day" if s.get("daily") else "no limit"
    left = daily_left()
    text = ("<b>⚙️ Settings</b>\n"
            f"Gap between emails: <b>{s['delay']}s</b> (random ±30%)\n"
            f"Most emails per campaign: <b>{s['max']}</b>\n"
            f"Daily limit: <b>{daily}</b>" + (f" · {left} left today" if left is not None else "") + "\n"
            f"Name shown: <b>{name}</b>\nReply-to: <b>{reply}</b>\n"
            f"Test emails go to: <b>{test_to}</b>\n"
            f"Signature: <b>{sig}</b>\n"
            f"Opt-out line at the end: <b>{on(s.get('opt_out'))}</b>\n"
            f"Send me the log after each campaign: <b>{on(s.get('log_after', True))}</b>")
    rows = [[(f"{'✓ ' if s['delay'] == d else ''}{d}s", f"delay:{d}") for d in (15, 30, 45, 60, 90)],
            [(f"{'✓ ' if s['max'] == m else ''}max {m}", f"max:{m}") for m in (10, 25, 50, 100)],
            [(f"{'✓ ' if (s.get('daily') or 0) == m else ''}{'no daily limit' if not m else f'{m}/day'}", f"daily:{m}")
             for m in (0, 20, 50, 100)]]
    if acc and not acc.get("env"):
        rows.append([("✏️ Name shown", "setname"), ("✏️ Reply-to", "setreply")])
    rows.append([("✏️ Signature", "setsig"), ("📧 Test address", "settest")])
    rows.append([(f"✋ Opt-out line: {on(s.get('opt_out'))}", "toggle:opt_out")])
    rows.append([(f"📋 Log after campaign: {on(s.get('log_after', True))}", "toggle:log_after")])
    rows.append([("📝 Template", "tplshow"), ("⬅️ Menu", "menu")])
    await say(update, text, kb(*rows), edit=True)


# ---- Log ----

def log_stats() -> tuple[int, int]:
    if not LOG.exists():
        return 0, 0
    with LOG.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    ok = sum(r.get("status") == "sent" for r in rows)
    return ok, len(rows) - ok


@authorised
async def show_log(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ok, bad = log_stats()
    markup = kb([("📥 Import a log file", "logimport")], [("⬅️ Menu", "menu")])
    if not LOG.exists():
        return await say(update, "📋 Nothing sent yet.", markup, edit=bool(update.callback_query))
    await update.effective_chat.send_document(LOG.open("rb"), filename="sent_log.csv",
                                              caption=f"📋 {ok} sent, {bad} failed in total.", reply_markup=markup)


async def import_log(update: Update, ctx, path: Path):
    with path.open(encoding="utf-8-sig", errors="replace") as f:
        rows = [r for r in csv.DictReader(f) if mm.clean_email(r.get("email", ""))]
    if not rows:
        return await say(update, "That file has no rows with an <code>email</code> column.", BACK_KB)
    have = mm.already_sent(LOG)
    added = 0
    for r in rows:
        e = mm.clean_email(r["email"])
        if r.get("status") == "sent" and e not in have:
            mm.log_row(LOG, {k: r.get(k, "") for k in mm.LOG_FIELDS} | {"email": e})
            have.add(e)
            added += 1
    await say(update, f"📥 Imported {added} sent address(es). They'll be skipped from now on.", main_kb())


# --------------------------------------------------------------------------
# Campaign: contacts -> review -> template -> preview -> test / send
# --------------------------------------------------------------------------

CAMPAIGN: dict = {}  # the one running campaign: task, pause/stop events, counters


@authorised
async def new_campaign(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not STORE.active:
        return await say(update, "First sign in under 👤 Accounts.", kb([("👤 Accounts", "accounts")]),
                         edit=bool(update.callback_query))
    if CAMPAIGN.get("task") and not CAMPAIGN["task"].done():
        return await say(update, "A campaign is already running. Wait for it or stop it first.",
                         kb([("📊 Status", "status")]), edit=bool(update.callback_query))
    ctx.user_data["draft"] = {}
    ctx.user_data["await"] = "contacts"
    await say(update, "<b>Step 1 · Contacts</b>\n📎 Send a file (xlsx, csv, docx, pdf, txt, html)\n"
                      "✍️ or paste contacts, one per line:\n<code>Ambak, info@ambak.com, https://ambak.com\n"
                      "hello@ripik.ai</code>", kb([("✖ Cancel", "menu")]), edit=bool(update.callback_query))


def parse_pasted(text: str) -> list[mm.Record]:
    recs: dict[str, mm.Record] = {}
    for line in text.splitlines():
        emails = mm.find_emails(line)
        if not emails:
            continue
        parts = [p.strip() for p in line.replace("\t", ",").split(",") if p.strip()]
        others = [p for p in parts if not mm.find_emails(p)]
        sites = [p for p in others if p.lower().startswith(("http://", "https://", "www."))]
        names = [p for p in others if p not in sites]
        fields = {}
        if names and len(names[0]) <= 80:
            fields["Company"] = names[0]
        if sites:
            fields["Website"] = sites[0] if sites[0].startswith("http") else "https://" + sites[0]
        for e in emails:
            recs.setdefault(e, mm.Record(e, fields, "pasted"))
    return list(recs.values())


async def got_contacts(update: Update, ctx, recs: list[mm.Record]):
    d = ctx.user_data["draft"]
    sent = mm.already_sent(LOG)
    fresh = [r for r in recs if r.email not in sent]
    if not recs:
        return await say(update, "I couldn't find any email addresses there. Send another file or paste them.")
    d["recs"] = fresh
    d["excluded"] = set()
    ctx.user_data["await"] = None
    lines = [f"{'✅' if r.email not in sent else '↩️'} {esc(r.email)} · {esc(r.lookup().get('company', ''))}"
             for r in recs[:30]]
    more = f"\n…and {len(recs) - 30} more" if len(recs) > 30 else ""
    text = (f"<b>Step 2 · Review</b>\nFound <b>{len(recs)}</b> · already emailed <b>{len(recs) - len(fresh)}</b> (↩️, "
            f"skipped) · new <b>{len(fresh)}</b>\n\n" + "\n".join(lines) + more)
    if not fresh:
        return await say(update, text + "\n\nEveryone here has already been emailed.", main_kb())
    await say(update, text, kb([(f"✅ Continue with {len(fresh)}", "review_ok")],
                               [("🚫 Leave some out", "exclude")], [("✖ Cancel", "menu")]))


async def ask_template(update: Update, ctx, edit=True):
    d = ctx.user_data["draft"]
    n = len([r for r in d["recs"] if r.email not in d["excluded"]])
    rows = []
    if TEMPLATE.exists():
        subj, _ = mm.load_template(TEMPLATE)
        rows.append([(f"📝 Saved: {subj[:40]}", "tpl:saved")])
    rows += [[("✍️ Send a new one", "tpl:new")], [("✖ Cancel", "menu")]]
    await say(update, f"<b>Step 3 · Email</b> for {n} contact(s)\nUse the saved template, or send a new one "
                      "(as a message or a .txt file):\n<code>Subject: ...\n\nHi {Company} team, ...</code>",
              kb(*rows), edit=edit)


def parse_template_text(text: str) -> tuple[str, str] | None:
    lines = text.strip().splitlines()
    if not lines or not lines[0].lower().startswith("subject:"):
        return None
    return lines[0].split(":", 1)[1].strip(), "\n".join(lines[1:]).strip("\n")


async def use_template(update: Update, ctx, subj: str, body: str, save: bool):
    d = ctx.user_data["draft"]
    if save:
        TEMPLATE.write_text(f"Subject: {subj}\n\n{body}\n", encoding="utf-8")
    recs = [r for r in d["recs"] if r.email not in d["excluded"]]
    jobs, skipped = [], []
    for r in recs:
        vals = r.lookup()
        s, m1 = mm.render(subj, vals)
        b, m2 = mm.render(body, vals)
        miss = sorted(set(m1 + m2))
        (skipped.append((r.email, miss)) if miss else jobs.append((r, mm.one_line(s), finish_body(b))))
    d["jobs"], d["skipped"], d["i"] = jobs, skipped, 0
    ctx.user_data["await"] = None
    if not jobs:
        return await say(update, "Every contact is missing a value for a {placeholder} in that template.", main_kb())
    await show_preview(update, ctx, edit=False)


async def show_preview(update: Update, ctx, edit=True):
    d = ctx.user_data["draft"]
    jobs, i = d["jobs"], d["i"]
    r, subj, body = jobs[i]
    warn = ""
    if d["skipped"]:
        warn = (f"\n⚠️ {len(d['skipped'])} skipped (empty placeholder): "
                + ", ".join(esc(e) for e, _ in d["skipped"][:3]) + "\n")
    body_show = body if len(body) < 3000 else body[:3000] + "…"
    text = (f"<b>Step 4 · Preview</b> {i + 1}/{len(jobs)}{warn}\n<b>To:</b> {esc(r.email)}\n"
            f"<b>Subject:</b> {esc(subj)}\n\n{esc(body_show)}")
    nav = []
    if i > 0:
        nav.append(("◀️", "pv:prev"))
    if i < len(jobs) - 1:
        nav.append(("▶️", "pv:next"))
    rows = ([nav] if nav else []) + [[("✅ Looks good", "pv:ok")], [("✖ Cancel", "menu")]]
    await say(update, text, kb(*rows), edit=edit)


async def show_ready(update: Update, ctx, edit=True):
    d = ctx.user_data["draft"]
    n = campaign_size(len(d["jobs"]))
    mins = n * STORE.state["delay"] / 60
    acc = STORE.active
    left = daily_left()
    if n == 0:
        return await say(update, f"⛔ Today's limit of <b>{STORE.state['daily']}</b> emails is used up. "
                                  "Send the rest tomorrow, or change the daily limit in ⚙️ Settings.",
                         kb([("⚙️ Settings", "settings")], [("⬅️ Menu", "menu")]), edit=edit)
    later = f"\n{len(d['jobs']) - n} more will wait for the next campaign." if len(d["jobs"]) > n else ""
    if left is not None:
        later += f"\nDaily limit: {STORE.state['daily']} · left today: {left}."
    warn = ""
    if FREE_PLAN and mins > 12:
        warn = ("\n\n⚠️ On Render's free plan the bot may be put to sleep after 15 minutes with no messages from you. "
                "Lower the gap or the max in Settings, or keep chatting with the bot while it sends.")
    await say(update, f"<b>Ready</b>\n<b>{n}</b> email(s) from <b>{esc(acc['from_email'])}</b>, about "
                      f"{STORE.state['delay']}s apart (~{mins:.0f} min).{later}{warn}",
              kb([("🧪 Send a test", "test")], [(f"🚀 Send to {n}", "send1")], [("✖ Cancel", "menu")]),
              edit=edit)


async def send_test(update: Update, ctx, to: str):
    d = ctx.user_data["draft"]
    acc = STORE.active
    r, subj, body = d["jobs"][0]
    msg = await say(update, f"⏳ Sending test to {esc(to)}...")

    def go():
        s = make_sender(acc)
        try:
            s.send(mm.build_message(smtp_cfg(acc), to, "[TEST] " + subj, body, []))
        finally:
            s.close()
    try:
        await asyncio.to_thread(go)
        await msg.edit_text(f"✅ Test sent to {esc(to)} (rendered for {esc(r.email)}). Check the inbox and spam.",
                            parse_mode=ParseMode.HTML)
    except Exception as ex:
        await msg.edit_text(f"❌ Test failed: {esc(type(ex).__name__)}: {esc(ex)}", parse_mode=ParseMode.HTML)
    ctx.user_data["await"] = None
    await show_ready(update, ctx, edit=False)


def progress_text(c: dict) -> str:
    done = c["ok"] + c["fail"]
    state = {"running": "🟢 Sending", "paused": "⏸ Paused", "stopped": "⏹ Stopped", "done": "✅ Finished",
             "error": "❌ Stopped"}[c["state"]]
    lines = [f"<b>{state}</b>  {done}/{c['total']}", f"<code>{bar(done, c['total'])}</code>",
             f"✓ {c['ok']} sent   ✗ {c['fail']} failed   ⏱ {int(time.time() - c['started']) // 60} min"]
    if c.get("note"):
        lines.append(f"<i>{esc(c['note'])}</i>")
    if c["recent"]:
        lines.append("")
        lines += c["recent"][-8:]
    return "\n".join(lines)


def progress_kb(c: dict):
    if c["state"] == "running":
        return kb([("⏸ Pause", "pause"), ("⏹ Stop", "stop")])
    if c["state"] == "paused":
        return kb([("▶️ Resume", "resume"), ("⏹ Stop", "stop")])
    return kb([("📋 Sent log", "log"), ("⬅️ Menu", "menu")])


async def run_campaign(app: Application | None, chat_id: int | None, acc: dict, jobs: list, source: str = "telegram"):
    """Send the emails. With no app/chat (started from the dashboard while the bot is off) it just sends."""
    c = CAMPAIGN
    c.update(total=len(jobs), ok=0, fail=0, state="running", started=time.time(), recent=[], note="Connecting...",
             resume=asyncio.Event(), stop=False, chat_id=chat_id, source=source,
             recent_plain=[], account=acc_label(acc))
    c["resume"].set()
    tg = app is not None and chat_id is not None
    c["msg_id"] = None
    if tg:
        try:
            msg = await app.bot.send_message(chat_id, progress_text(c), parse_mode=ParseMode.HTML,
                                             reply_markup=progress_kb(c))
            c["msg_id"] = msg.message_id
        except Exception as ex:
            log.info("No progress card in Telegram: %s", ex)
            tg = False
    last_edit = [0.0]

    async def refresh(force=False):
        if not tg:
            return
        if not force and time.time() - last_edit[0] < 3:
            return
        last_edit[0] = time.time()
        try:
            await app.bot.edit_message_text(progress_text(c), chat_id=chat_id, message_id=c["msg_id"],
                                            parse_mode=ParseMode.HTML, reply_markup=progress_kb(c))
        except BadRequest:
            pass
        except Exception as ex:
            log.info("progress edit failed: %s", ex)

    sender = make_sender(acc)
    cfg = smtp_cfg(acc)
    limit = int(STORE.state.get("daily") or 0)
    today = sent_since(0)
    try:
        for i, (r, subj, body) in enumerate(jobs):
            if limit and today >= limit:
                c["stop"] = True
                c["note"] = f"Daily limit of {limit} reached. The rest can go tomorrow."
                break
            if not c["resume"].is_set():
                c["note"] = "Paused. Tap Resume to carry on."
                await refresh(force=True)
                await c["resume"].wait()
            if c["stop"]:
                break
            c["note"] = f"Sending to {r.email}..."
            await refresh()
            company = r.lookup().get("company", "")
            try:
                await asyncio.to_thread(sender.send, mm.build_message(cfg, r.email, subj, body, []))
                c["ok"] += 1
                today += 1
                c["recent"].append(f"✅ {esc(r.email)}")
                c["recent_plain"].append({"email": r.email, "ok": True, "detail": ""})
                status, detail = "sent", ""
            except smtplib.SMTPAuthenticationError:
                c["state"], c["note"] = "error", "The login was rejected. Sign in again under Accounts."
                mm.log_row(LOG, {"time": datetime.now().isoformat(timespec="seconds"), "email": r.email,
                                 "company": company, "subject": subj, "status": "failed", "detail": "login rejected"})
                break
            except Exception as ex:
                c["fail"] += 1
                detail = f"{type(ex).__name__}: {ex}"[:200]
                c["recent"].append(f"❌ {esc(r.email)} · {esc(detail[:60])}")
                c["recent_plain"].append({"email": r.email, "ok": False, "detail": detail[:120]})
                status = "failed"
            mm.log_row(LOG, {"time": datetime.now().isoformat(timespec="seconds"), "email": r.email,
                             "company": company, "subject": subj, "status": status, "detail": detail})
            if i < len(jobs) - 1 and not c["stop"]:
                end = time.time() + max(5.0, STORE.state["delay"] * random.uniform(0.7, 1.3))
                while (left := end - time.time()) > 0 and not c["stop"]:
                    if c["resume"].is_set():
                        c["note"] = f"Next email in {left:.0f}s"
                    await refresh()
                    await asyncio.sleep(min(1.0, left))
        if c["state"] == "running" or c["state"] == "paused":
            c["state"] = "stopped" if c["stop"] else "done"
            if c["stop"] and "Daily limit" not in c.get("note", ""):
                c["note"] = "Stopped. Everyone not reached can be emailed in a new campaign."
            elif not c["stop"]:
                c["note"] = ""
    except Exception as ex:
        log.exception("campaign crashed")
        c["state"], c["note"] = "error", f"{type(ex).__name__}: {ex}"
    finally:
        sender.close()
        await refresh(force=True)
        if tg and LOG.exists() and STORE.state.get("log_after", True):
            await app.bot.send_document(chat_id, LOG.open("rb"), filename="sent_log.csv",
                                        caption=f"Campaign over: {c['ok']} sent, {c['fail']} failed."
                                        + ("\nKeep this file: on a free server the log is lost when it restarts. "
                                           "Send it back with 📥 Import." if FREE_PLAN else ""))


# --------------------------------------------------------------------------
# Router for buttons, text and files
# --------------------------------------------------------------------------

@authorised
async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    data = update.callback_query.data
    d = ctx.user_data.get("draft", {})

    if data == "menu":
        ctx.user_data.pop("await", None)
        return await say(update, menu_text(), main_kb(), edit=True)
    if data == "help":
        return await say(update, HELP, BACK_KB, edit=True)
    if data == "about":
        return await say(update, about_text(), about_kb(), edit=True)
    if data == "new":
        return await _new(update, ctx)
    if data == "status":
        return await _status(update, ctx, edit=True)
    if data == "accounts":
        ctx.user_data.pop("await", None)
        return await _accounts(update, ctx)
    if data == "accadd":
        return await add_account_menu(update, ctx)
    if data == "accnew:google":
        return await start_google(update, ctx)
    if data == "genv":
        return await google_env_values(update, ctx)
    if data.startswith("accnew:"):
        _, kind, preset = data.split(":")
        return await start_account_wizard(update, ctx, kind, preset)
    if data.startswith("acc:"):
        return await account_actions(update, ctx, data[4:])
    if data.startswith("accuse:"):
        aid = data[7:]
        if aid not in STORE.secrets:
            return await say(update, "That account needs signing in again: remove it and add it.", BACK_KB, edit=True)
        STORE.state["active"] = aid
        STORE.save()
        return await say(update, menu_text(), main_kb(), edit=True)
    if data.startswith("acctest:"):
        a = next((x for x in STORE.accounts if x["id"] == data[8:]), None)
        if a:
            await say(update, "⏳ Testing login...", edit=True)
            err = await asyncio.to_thread(check_account, a)
            return await say(update, f"{'✅ Login works.' if not err else '❌ ' + esc(err)}",
                             kb([("⬅️ Accounts", "accounts")]), edit=True)
    if data.startswith("accdel:"):
        STORE.remove(data[7:])
        return await _accounts(update, ctx)
    if data == "settings":
        return await _settings(update, ctx)
    if data.startswith("delay:"):
        STORE.state["delay"] = int(data[6:])
        STORE.save()
        return await _settings(update, ctx)
    if data.startswith("max:"):
        STORE.state["max"] = int(data[4:])
        STORE.save()
        return await _settings(update, ctx)
    if data.startswith("daily:"):
        STORE.state["daily"] = int(data[6:])
        STORE.save()
        return await _settings(update, ctx)
    if data.startswith("toggle:") and data[7:] in ("opt_out", "log_after"):
        key = data[7:]
        STORE.state[key] = not STORE.state.get(key, key == "log_after")
        STORE.save()
        return await _settings(update, ctx)
    if data in ("setname", "setreply", "setsig", "settest"):
        ctx.user_data["await"] = data
        ask_for = {
            "setname": "Send the name people should see, e.g. <code>Aditya Wagh</code>.",
            "setreply": "Send the reply-to address, or <code>-</code> to clear it.",
            "setsig": "Send your signature (it can be several lines). It's added to the end of every email. "
                      "Send <code>-</code> to remove it.",
            "settest": "Send the address test emails should go to, or <code>-</code> to use your sending address.",
        }[data]
        return await say(update, ask_for, kb([("✖ Cancel", "settings")]))
    if data == "tplreplace":
        ctx.user_data["await"] = "tplreplace"
        return await say(update, "Send the new template as a message or a .txt file. First line "
                                 "<code>Subject: ...</code>, then a blank line, then the body.",
                         kb([("✖ Cancel", "menu")]))
    if data == "tplshow":
        return await say(update, template_text(), template_kb(), edit=True)
    if data == "log":
        return await _log(update, ctx)
    if data == "logimport":
        ctx.user_data["await"] = "importlog"
        return await say(update, "Send a <code>sent_log.csv</code> file.", kb([("✖ Cancel", "menu")]))

    # campaign steps
    if not d and data in ("review_ok", "exclude", "pv:prev", "pv:next", "pv:ok", "test", "testme", "send1", "send2") \
            or data.startswith("tpl:") and not d:
        return await say(update, "That draft has expired. Start a new campaign.", main_kb(), edit=True)
    if data == "review_ok":
        return await ask_template(update, ctx)
    if data == "exclude":
        ctx.user_data["await"] = "exclude"
        return await say(update, "Send the addresses (or domains) to leave out, separated by spaces or lines.",
                         kb([("✖ Cancel", "menu")]))
    if data == "tpl:saved":
        subj, body = mm.load_template(TEMPLATE)
        return await use_template(update, ctx, subj, body, save=False)
    if data == "tpl:new":
        ctx.user_data["await"] = "template"
        return await say(update, "Send the email as a message or a .txt file. First line "
                                 "<code>Subject: ...</code>, then a blank line, then the body.",
                         kb([("✖ Cancel", "menu")]))
    if data in ("pv:prev", "pv:next"):
        d["i"] += -1 if data == "pv:prev" else 1
        d["i"] = max(0, min(d["i"], len(d["jobs"]) - 1))
        return await show_preview(update, ctx)
    if data == "pv:ok":
        return await show_ready(update, ctx)
    if data == "test":
        ctx.user_data["await"] = "test_to"
        default = STORE.state.get("test_to") or (STORE.active["from_email"] if STORE.active else "")
        return await say(update, "Send the address for the test, or tap below.",
                         kb([(f"Send to {default}"[:60], "testme")], [("✖ Cancel", "menu")]))
    if data == "testme":
        return await send_test(update, ctx, STORE.state.get("test_to") or STORE.active["from_email"])
    if data == "send1":
        n = campaign_size(len(d["jobs"]))
        if n == 0:
            return await show_ready(update, ctx)
        return await say(update, f"⚠️ Send to <b>{n}</b> people now? This can't be undone.",
                         kb([(f"Yes, send {n}", "send2")], [("✖ No", "menu")]), edit=True)
    if data == "send2":
        if CAMPAIGN.get("task") and not CAMPAIGN["task"].done():
            return await say(update, "A campaign is already running.", kb([("📊 Status", "status")]), edit=True)
        jobs = d["jobs"][:campaign_size(len(d["jobs"]))]
        acc = STORE.active
        if not acc:
            return await say(update, "No account signed in.", main_kb(), edit=True)
        await say(update, f"🚀 Starting: {len(jobs)} email(s).", edit=True)
        ctx.user_data.pop("draft", None)
        CAMPAIGN["task"] = ctx.application.create_task(
            run_campaign(ctx.application, update.effective_chat.id, acc, jobs))
        return

    # live controls
    if data in ("pause", "resume", "stop"):
        c = CAMPAIGN
        if not campaign_control(data):
            return await say(update, "No campaign is running.", main_kb())
        try:
            await update.callback_query.edit_message_text(progress_text(c), parse_mode=ParseMode.HTML,
                                                          reply_markup=progress_kb(c))
        except BadRequest:
            pass


def campaign_control(action: str) -> bool:
    """Pause, resume or stop the running campaign. False if nothing is running."""
    c = CAMPAIGN
    if not c.get("task") or c["task"].done():
        return False
    if action == "pause":
        c["resume"].clear()
        c["state"], c["note"] = "paused", "Pausing after the current email..."
    elif action == "resume":
        c["state"], c["note"] = "running", "Resuming..."
        c["resume"].set()
    else:
        c["stop"] = True
        c["note"] = "Stopping after the current email..."
        c["resume"].set()
    return True


# plain (unwrapped) versions used from the button router, which is already authorised
async def _new(update, ctx):
    return await new_campaign.__wrapped__(update, ctx)


async def _status(update, ctx, edit=False):
    c = CAMPAIGN
    if c.get("task") and not c["task"].done():
        return await say(update, progress_text(c), progress_kb(c), edit=edit)
    ok, bad = log_stats()
    last = ""
    if c.get("state"):
        last = f"\nLast campaign: {c['ok']} sent, {c['fail']} failed ({c['state']})."
    acc = STORE.active
    await say(update, f"<b>📊 Status</b>\nNothing sending right now.{last}\nAll time: {ok} sent, {bad} failed.\n"
                      f"Account: {esc(acc_label(acc)) if acc else 'none'}", main_kb(), edit=edit)


async def _accounts(update, ctx):
    return await show_accounts.__wrapped__(update, ctx)


async def _settings(update, ctx):
    return await show_settings.__wrapped__(update, ctx)


async def _log(update, ctx):
    return await show_log.__wrapped__(update, ctx)


@authorised
async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text or ""
    waiting = ctx.user_data.get("await")
    if waiting == "wizard":
        return await wizard_input(update, ctx, text)
    if waiting == "gclient":
        return await google_got_client(update, ctx, text)
    if waiting == "gcode":
        return await google_got_code(update, ctx, text)
    if waiting == "contacts":
        return await got_contacts(update, ctx, parse_pasted(text))
    if waiting == "exclude":
        d = ctx.user_data.get("draft", {})
        words = {w.strip().lower().lstrip("@") for w in text.replace(",", " ").split() if w.strip()}
        d["excluded"] = {r.email for r in d.get("recs", [])
                         if r.email in words or r.email.split("@")[1] in words}
        ctx.user_data["await"] = None
        await say(update, f"🚫 Leaving out {len(d['excluded'])} address(es).")
        return await ask_template(update, ctx, edit=False)
    if waiting == "template":
        t = parse_template_text(text)
        if not t:
            return await say(update, "The first line must start with <code>Subject:</code>. Try again.")
        ctx.user_data["pending_tpl"] = t
        return await say(update, "Save this as your template for next time?",
                         kb([("💾 Yes, save it", "tplsave:1"), ("Just this once", "tplsave:0")]))
    if waiting == "test_to":
        to = mm.clean_email(text)
        if not to:
            return await say(update, "That's not a valid email address.")
        return await send_test(update, ctx, to)
    if waiting == "tplreplace":
        t = parse_template_text(text)
        if not t:
            return await say(update, "The first line must start with <code>Subject:</code>. Try again.")
        TEMPLATE.write_text(f"Subject: {t[0]}\n\n{t[1]}\n", encoding="utf-8")
        ctx.user_data["await"] = None
        return await say(update, "✅ Template saved.\n\n" + template_text(), template_kb())
    if waiting == "settest":
        clear = text.strip() == "-"
        to = "" if clear else mm.clean_email(text)
        if not clear and not to:
            return await say(update, "That's not a valid email address. Try again, or send <code>-</code>.")
        STORE.state["test_to"] = to
        STORE.save()
        ctx.user_data["await"] = None
        return await say(update, "✅ Saved.", kb([("⚙️ Settings", "settings"), ("⬅️ Menu", "menu")]))
    if waiting == "setsig":
        STORE.state["signature"] = "" if text.strip() == "-" else text.strip()[:1000]
        STORE.save()
        ctx.user_data["await"] = None
        return await say(update, "✅ Saved.", kb([("⚙️ Settings", "settings"), ("⬅️ Menu", "menu")]))
    if waiting in ("setname", "setreply"):
        acc = STORE.active
        if acc and not acc.get("env"):
            if waiting == "setname":
                acc["from_name"] = mm.one_line(text)[:80]
            else:
                acc["reply_to"] = "" if text.strip() == "-" else (mm.clean_email(text) or acc.get("reply_to", ""))
            STORE.save()
        ctx.user_data["await"] = None
        return await say(update, "✅ Saved.", kb([("⚙️ Settings", "settings"), ("⬅️ Menu", "menu")]))
    # Not waiting for anything: emails pasted straight in start a campaign
    if mm.find_emails(text) and STORE.active:
        ctx.user_data["draft"] = {}
        return await got_contacts(update, ctx, parse_pasted(text))
    await say(update, menu_text(), main_kb())


@authorised
async def on_template_choice(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    t = ctx.user_data.pop("pending_tpl", None)
    if not t or "draft" not in ctx.user_data:
        return await say(update, "That draft has expired. Start a new campaign.", main_kb(), edit=True)
    await say(update, "👍", edit=True)
    await use_template(update, ctx, *t, save=update.callback_query.data.endswith("1"))


MAX_UPLOAD = 20 * 1024 * 1024


@authorised
async def on_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    waiting = ctx.user_data.get("await")
    suffix = Path(doc.file_name or "").suffix.lower()
    if doc.file_size and doc.file_size > MAX_UPLOAD:
        return await say(update, "That file is over 20 MB, which Telegram won't let bots download.")
    if waiting == "gclient":
        if suffix != ".json" or (doc.file_size or 0) > 100_000:
            return await say(update, "Send the JSON file you downloaded from Google Cloud.")
        f = await doc.get_file()
        data = bytes(await f.download_as_bytearray()).decode("utf-8", errors="replace")
        try:
            await update.message.delete()
        except Exception:
            pass
        return await google_got_client(update, ctx, data)
    if waiting not in ("contacts", "template", "tplreplace", "importlog"):
        if suffix in mm.READERS and STORE.active:  # a file sent from the menu starts a campaign
            ctx.user_data["draft"] = {}
            waiting = "contacts"
        else:
            return await say(update, "Tap ✉️ New campaign first, then send the file.", main_kb())
    allowed = {"contacts": set(mm.READERS), "template": {".txt"}, "tplreplace": {".txt"},
               "importlog": {".csv"}}[waiting]
    if suffix not in allowed:
        return await say(update, f"I need one of: {', '.join(sorted(allowed))}")
    tmp = Path(tempfile.mkdtemp(prefix="mm_"))
    try:
        path = tmp / f"upload{suffix}"  # never trust the sender's file name
        f = await doc.get_file()
        await f.download_to_drive(custom_path=str(path))
        if waiting == "contacts":
            note = await say(update, f"⏳ Reading {esc(doc.file_name)}...")
            try:
                recs = await asyncio.to_thread(mm.load_records, [path])
            except SystemExit as ex:
                return await note.edit_text(f"❌ {esc(ex)}")
            except Exception as ex:
                return await note.edit_text(f"❌ Couldn't read that file: {esc(type(ex).__name__)}")
            for r in recs:
                r.source = r.source.replace("upload" + suffix, doc.file_name or "file")
            await note.delete()
            await got_contacts(update, ctx, recs)
        elif waiting == "tplreplace":
            t = parse_template_text(path.read_text(encoding="utf-8", errors="replace"))
            if not t:
                return await say(update, "The first line must start with <code>Subject:</code>.")
            TEMPLATE.write_text(f"Subject: {t[0]}\n\n{t[1]}\n", encoding="utf-8")
            ctx.user_data["await"] = None
            await say(update, "✅ Template saved.\n\n" + template_text(), template_kb())
        elif waiting == "template":
            t = parse_template_text(path.read_text(encoding="utf-8", errors="replace"))
            if not t:
                return await say(update, "The first line must start with <code>Subject:</code>.")
            ctx.user_data["pending_tpl"] = t
            await say(update, "Save this as your template for next time?",
                      kb([("💾 Yes, save it", "tplsave:1"), ("Just this once", "tplsave:0")]))
        else:
            ctx.user_data["await"] = None
            await import_log(update, ctx, path)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)



# ---- Extra commands ----

async def cmd_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/id works for everyone: it only shows the sender their own IDs."""
    u, ch = update.effective_user, update.effective_chat
    role = "owner of this bot" if u and u.id in owners() else ("not paired yet" if not owners() else "not the owner")
    await ch.send_message(
        f"🆔 <b>Your Telegram user ID</b>: <code>{u.id if u else '?'}</code>\n"
        f"Chat ID: <code>{ch.id}</code>\nUsername: {esc('@' + u.username) if u and u.username else '(none)'}\n"
        f"You are: {role}\n\n<i>Use the user ID for ALLOWED_USER_IDS.</i>", parse_mode=ParseMode.HTML)


@authorised
async def cmd_ping(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    from web import RUNNER
    t0 = time.perf_counter()
    msg = await update.effective_chat.send_message("🏓 Pong...")
    ms = (time.perf_counter() - t0) * 1000
    running = CAMPAIGN.get("task") and not CAMPAIGN["task"].done()
    await msg.edit_text(f"🏓 <b>Pong</b> · {ms:.0f} ms\nUp for {uptime()} on {esc(host_name())} ({esc(RUNNER.mode)})\n"
                        f"Campaign: {'running' if running else 'none'}", parse_mode=ParseMode.HTML)


async def _control_cmd(update: Update, action: str):
    if not campaign_control(action):
        return await say(update, "No campaign is running.", main_kb())
    await say(update, progress_text(CAMPAIGN), progress_kb(CAMPAIGN))


@authorised
async def cmd_pause(update, ctx):
    await _control_cmd(update, "pause")


@authorised
async def cmd_resume(update, ctx):
    await _control_cmd(update, "resume")


@authorised
async def cmd_stop(update, ctx):
    await _control_cmd(update, "stop")


def template_text() -> str:
    if not TEMPLATE.exists():
        return "<b>📝 Template</b>\nNo saved template yet."
    txt = TEMPLATE.read_text(encoding="utf-8")
    extra = []
    if STORE.state.get("signature"):
        extra.append("signature")
    if STORE.state.get("opt_out"):
        extra.append("opt-out line")
    note = f"\n\n<i>Also added to every email: {', '.join(extra)} (⚙️ Settings).</i>" if extra else ""
    return f"<b>📝 Saved template</b>\n\n{esc(txt[:3300])}{note}"


def template_kb() -> Kb:
    return kb([("✍️ Replace it", "tplreplace")], [("✉️ New campaign", "new"), ("⬅️ Menu", "menu")])


@authorised
async def cmd_template(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await say(update, template_text(), template_kb())


@authorised
async def cmd_testmail(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/testmail [address]: check the sending account with a short email."""
    acc = STORE.active
    if not acc:
        return await say(update, "First sign in under 👤 Accounts.", kb([("👤 Accounts", "accounts")]))
    to = mm.clean_email(ctx.args[0]) if ctx.args else (STORE.state.get("test_to") or acc.get("from_email"))
    if not to:
        return await say(update, "Usage: <code>/testmail you@example.com</code>")
    note = await say(update, f"⏳ Sending a test email to {esc(to)}...")
    body = finish_body("This is a test email from Mirage.\nIf you can read this, your sending account works.\n\n"
                       f"Sent {datetime.now().strftime('%d %b %Y, %H:%M')} from {host_name()}.")

    def go():
        s = make_sender(acc)
        try:
            s.send(mm.build_message(smtp_cfg(acc), to, "Mirage test email", body, []))
        finally:
            s.close()
    try:
        await asyncio.to_thread(go)
        await note.edit_text(f"✅ Sent to {esc(to)} from {esc(acc_label(acc))}. Check the inbox and spam.",
                             parse_mode=ParseMode.HTML)
    except Exception as ex:
        await note.edit_text(f"❌ {esc(type(ex).__name__)}: {esc(ex)}", parse_mode=ParseMode.HTML)


@authorised
async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ok, bad = log_stats()
    left = daily_left()
    c = CAMPAIGN
    last = f"\nLast campaign: {c['ok']} sent, {c['fail']} failed ({c['state']})" if c.get("state") else ""
    await say(update, "<b>📈 Stats</b>\n"
                      f"Today: <b>{sent_since(0)}</b> sent" + (f" · {left} left of your daily limit" if left is not None else "")
              + f"\nLast 7 days: <b>{sent_since(6)}</b> sent\nAll time: <b>{ok}</b> sent · {bad} failed{last}",
              kb([("📋 Sent log", "log"), ("⬅️ Menu", "menu")]))


@authorised
async def cmd_dashboard(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    url = dashboard_url()
    if not url:
        return await say(update, f"This copy of Mirage runs on {esc(host_name())} without a public address, so the "
                                 f"dashboard is only on that machine: <code>http://localhost:{PORT}</code>")
    await say(update, f"🌐 Your dashboard: {esc(url)}", Kb([[Btn("🌐 Open dashboard", url=url)]]))


@authorised
async def cmd_backup(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    import backup
    if not backup.enabled():
        return await say(update, f"Backup is off here. {esc(backup.why_off())}")
    sent = await backup.save(ctx.bot, force=True)
    await say(update, "🔒 Backup saved and pinned in this chat." if sent
              else f"❌ Backup failed: {esc(backup.STATE.get('note', ''))}")


@authorised
async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    await say(update, "Cancelled.\n\n" + menu_text(), main_kb())


@authorised
async def cmd_status(update, ctx):
    await _status(update, ctx)


async def log_update(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Every update is logged, so you can see in the log that Telegram reaches the bot."""
    u = update.effective_user
    what = (update.message.text if update.message and update.message.text else
            f"button {update.callback_query.data}" if update.callback_query else
            "file" if update.message and update.message.document else "update")
    if what.lower().startswith(("/start ",)):
        what = "/start <code>"
    log.info("Telegram: %s (%s) sent %s", u.first_name if u else "?", u.id if u else "?", what[:40])


@authorised
async def cmd_unknown(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await say(update, "I don't know that command. Here's the menu:\n\n" + menu_text(), main_kb())


@authorised
async def on_other(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await say(update, "I can read files (xlsx, csv, docx, pdf, txt, html) and text. Here's the menu:\n\n"
              + menu_text(), main_kb())


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    log.error("Error while handling an update: %s", ctx.error, exc_info=ctx.error)
    try:
        if isinstance(update, Update) and update.effective_chat and update.effective_user \
                and update.effective_user.id in owners():
            await update.effective_chat.send_message(
                f"⚠️ Something went wrong ({type(ctx.error).__name__}). Your data is safe. Try /start.")
    except Exception:
        pass


# --------------------------------------------------------------------------
# Wiring
# --------------------------------------------------------------------------

def build_app(request=None, token: str | None = None) -> Application:
    b = ApplicationBuilder().token(token or get_token()).concurrent_updates(False)
    if request is not None:  # used by tests
        b = b.request(request).get_updates_request(request)
    app = b.build()
    app.add_handler(CommandHandler("start", cmd_start_or_pair))
    app.add_handler(CommandHandler("menu", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("about", cmd_about))
    app.add_handler(CommandHandler("new", new_campaign))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("log", show_log))
    app.add_handler(CommandHandler("accounts", show_accounts))
    app.add_handler(CommandHandler("settings", show_settings))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("ping", cmd_ping))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("template", cmd_template))
    app.add_handler(CommandHandler(["testmail", "test"], cmd_testmail))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("dashboard", cmd_dashboard))
    app.add_handler(CommandHandler("backup", cmd_backup))
    app.add_handler(CommandHandler("version", cmd_about))
    app.add_handler(CallbackQueryHandler(on_template_choice, pattern=r"^tplsave:"))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(filters.COMMAND, cmd_unknown))     # any other /command
    app.add_handler(MessageHandler(filters.ALL, on_other))            # photos, stickers, voice...
    app.add_handler(TypeHandler(Update, log_update), group=-1)        # log every incoming update
    app.add_error_handler(on_error)
    return app


async def set_commands(app: Application):
    from telegram import BotCommand
    await app.bot.set_my_commands([
        BotCommand("start", "Main menu"),
        BotCommand("new", "New email campaign"),
        BotCommand("status", "Live progress of the campaign"),
        BotCommand("pause", "Pause sending"),
        BotCommand("resume", "Resume sending"),
        BotCommand("stop", "Stop sending"),
        BotCommand("template", "See or replace your email template"),
        BotCommand("testmail", "Send yourself a test email"),
        BotCommand("stats", "Sent today, this week, all time"),
        BotCommand("log", "Download the sent log"),
        BotCommand("accounts", "Sign in / switch email account"),
        BotCommand("settings", "Speed, daily limit, signature and more"),
        BotCommand("dashboard", "Open the web dashboard"),
        BotCommand("backup", "Save a backup to this chat now"),
        BotCommand("id", "Show your Telegram user ID"),
        BotCommand("ping", "Check the bot is alive"),
        BotCommand("about", "Version and where it runs"),
        BotCommand("help", "Everything Mirage can do"),
        BotCommand("cancel", "Cancel what you're doing")])
    await setup_profile(app)


# --------------------------------------------------------------------------
# Running: terminal, any host, with or without a public URL
# --------------------------------------------------------------------------

def check_token(token: str) -> str | None:
    """Return the bot's @username if the token works, else None."""
    import urllib.request
    import ssl as _ssl
    if not token or ":" not in token or any(c.isspace() for c in token):
        return None
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getMe", timeout=15,
                                    context=_ssl.create_default_context()) as r:
            data = json.loads(r.read())
        return data["result"]["username"] if data.get("ok") else None
    except Exception:
        return None


def ask_token_in_terminal() -> bool:
    import getpass
    import sys
    if not sys.stdin or not sys.stdin.isatty():
        return False
    print("\n=== Mirage bot setup ===\nCreate a bot with @BotFather in Telegram and paste its token.")
    for _ in range(3):
        tok = getpass.getpass("Bot token (hidden as you type): ").strip()
        name = check_token(tok)
        if name:
            CONFIG["token"] = tok
            save_config(CONFIG)
            print(f"✓ Connected to @{name}. Saved, so you won't be asked again.\n")
            return True
        print("✗ That token didn't work. Check it and try again.")
    return False


def main():
    import web
    if not get_token():
        ask_token_in_terminal()
    web.run(PORT)


if __name__ == "__main__":
    main()
