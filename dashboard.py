"""
Mirage dashboard: JSON API behind the web dashboard.

Everything the Telegram bot can do, plus settings that otherwise need environment variables.
Every call needs a signed-in session; every change also needs the session's CSRF token in the
X-CSRF-Token header and a same-site request. Inputs are checked here, never trusted from the page.
"""

from __future__ import annotations

import asyncio
import csv
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from aiohttp import web

import bot
import mirage as mm

MAX_UPLOAD = 20 * 1024 * 1024
DRAFTS: dict[str, dict] = {}       # per session: contacts, exclusions, prepared emails
GOOGLE: dict[str, dict] = {}       # per session: Google sign-in state + PKCE verifier
SAMPLE = {"Company": "Ambak", "Website": "https://ambak.com"}


class Bad(Exception):
    """A readable error for the page."""


def ok(**data) -> web.Response:
    return web.json_response({"ok": True, **data})


def mask(value: str, keep: int = 4) -> str:
    if not value:
        return ""
    return value[:keep] + "…" + value[-keep:] if len(value) > keep * 2 + 2 else "•" * 8


async def body(req: web.Request) -> dict:
    try:
        data = await req.json()
    except Exception:
        raise Bad("Bad request.")
    if not isinstance(data, dict):
        raise Bad("Bad request.")
    return data


def as_int(v, lo: int, hi: int, name: str) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise Bad(f"{name} must be a whole number.")
    if not lo <= n <= hi:
        raise Bad(f"{name} must be between {lo} and {hi}.")
    return n


def text(v, limit: int, name: str, required: bool = False) -> str:
    s = str(v or "").strip()
    if required and not s:
        raise Bad(f"{name} is required.")
    if len(s) > limit:
        raise Bad(f"{name} is too long (max {limit} characters).")
    return s


async def save_upload(req: web.Request, allowed: set[str]) -> tuple[Path, str]:
    """Read one uploaded file into a private temp folder. Caller deletes the folder."""
    reader = await req.multipart()
    part = await reader.next()
    while part is not None and part.name != "file":
        part = await reader.next()
    if part is None or not part.filename:
        raise Bad("No file was sent.")
    suffix = Path(part.filename).suffix.lower()
    if suffix not in allowed:
        raise Bad(f"That file type isn't supported. Use: {', '.join(sorted(allowed))}")
    tmp = Path(tempfile.mkdtemp(prefix="mirage_"))
    path = tmp / f"upload{suffix}"  # never use the sender's file name as a path
    size = 0
    with path.open("wb") as f:
        while chunk := await part.read_chunk(64 * 1024):
            size += len(chunk)
            if size > MAX_UPLOAD:
                shutil.rmtree(tmp, ignore_errors=True)
                raise Bad("That file is over 20 MB.")
            f.write(chunk)
    return path, part.filename


# --------------------------------------------------------------------------
# State for the page
# --------------------------------------------------------------------------

def campaign_json() -> dict:
    c = bot.CAMPAIGN
    running = bool(c.get("task") and not c["task"].done())
    labels = {"running": "Sending", "paused": "Paused", "stopped": "Stopped", "done": "Finished", "error": "Stopped"}
    return {"running": running, "state": c.get("state", ""), "label": labels.get(c.get("state"), "Nothing sending"),
            "total": c.get("total", 0), "ok": c.get("ok", 0), "fail": c.get("fail", 0),
            "done": c.get("ok", 0) + c.get("fail", 0), "note": c.get("note", ""),
            "started": c.get("started", 0), "source": c.get("source", ""), "account": c.get("account", ""),
            "recent": c.get("recent_plain", [])[-12:]}


def accounts_json() -> list[dict]:
    out = []
    for a in bot.STORE.accounts:
        out.append({"id": a["id"], "label": bot.acc_label(a), "kind": a["kind"], "provider": a.get("provider", ""),
                    "from_email": a.get("from_email", ""), "from_name": a.get("from_name", ""),
                    "reply_to": a.get("reply_to", ""), "env": bool(a.get("env")),
                    "active": a["id"] == bot.STORE.state.get("active"),
                    "signed_in": a["id"] in bot.STORE.secrets})
    return out


def env_json() -> list[dict]:
    import backup
    import render_sync
    e = os.environ

    def row(key, label, value, source, editable=False, note=""):
        return {"key": key, "label": label, "value": value, "source": source, "editable": editable, "note": note}

    def secret_row(key, label, saved_value="", note=""):
        if e.get(key):
            return row(key, label, mask(e[key]), "environment", note=note)
        if saved_value:
            return row(key, label, mask(saved_value), "saved in Mirage", note=note)
        return row(key, label, "", "not set", note=note)

    pub = bot.public_url()
    pub_src = next((("environment", k) for k in ("PUBLIC_URL", "WEBHOOK_URL", "RENDER_EXTERNAL_URL",
                                                  "RAILWAY_PUBLIC_DOMAIN", "KOYEB_PUBLIC_DOMAIN", "SPACE_HOST",
                                                  "FLY_APP_NAME") if e.get(k)), None)
    env_owners = e.get("ALLOWED_USER_IDS", "")
    cfg_owners = ",".join(str(o) for o in bot.CONFIG.get("owners", []))
    backup_flag = e.get("TELEGRAM_BACKUP") or bot.CONFIG.get("telegram_backup") or "auto"
    rows = [
        secret_row("TELEGRAM_BOT_TOKEN", "Telegram bot token", bot.CONFIG.get("token", ""),
                   "Change it on the Telegram page."),
        row("ALLOWED_USER_IDS", "Telegram users allowed",
            ", ".join(x for x in (env_owners, cfg_owners) if x) or "",
            "environment" if env_owners else ("saved in Mirage" if cfg_owners else "not set"),
            note="Add or remove people on the Telegram page."),
        row("PANEL_PASSWORD", "Dashboard password", "set" if bot.CONFIG.get("panel_hash") else "",
            "environment" if e.get("PANEL_PASSWORD") else "saved in Mirage (hashed)",
            note="Change it on the Security page."),
        row("SECRET_KEY", "Encryption key", "set",
            "environment" if e.get("SECRET_KEY") else "generated file (data/secret.key)",
            note="Encrypts saved logins and the backup. Never change it once set."),
        row("PUBLIC_URL", "Public address", pub,
            f"environment ({pub_src[1]})" if pub_src else ("saved in Mirage" if pub else "not set"),
            editable=not pub_src, note="With an https address, Telegram uses a webhook."),
        row("TELEGRAM_BACKUP", "Telegram backup", f"{backup_flag} ({'on' if backup.enabled() else 'off'})",
            "environment" if e.get("TELEGRAM_BACKUP") else ("saved in Mirage" if bot.CONFIG.get("telegram_backup")
                                                            else "default"),
            editable=not e.get("TELEGRAM_BACKUP"), note="auto = on for Render's free plan. Needs SECRET_KEY."),
        row("FREE_PLAN", "Free-plan warnings", "on" if bot.FREE_PLAN else "off",
            "environment" if e.get("FREE_PLAN") else "default"),
        row("DATA_DIR", "Data folder", str(bot.DATA), "environment" if e.get("DATA_DIR") else "default"),
        row("PORT", "Web port", str(bot.PORT), "environment" if e.get("PORT") else "default"),
        row("RENDER_SERVICE_ID", "Render service ID", render_sync.service_id(),
            "environment" if e.get("RENDER_SERVICE_ID") else ("saved in Mirage" if render_sync.service_id()
                                                              else "not set"),
            editable=not e.get("RENDER_SERVICE_ID"), note="Render sets this by itself."),
        secret_row("GOOGLE_CLIENT_ID", "Google client ID"),
        secret_row("GOOGLE_CLIENT_SECRET", "Google client secret"),
        secret_row("GOOGLE_REFRESH_TOKEN", "Google sign-in"),
        secret_row("BREVO_API_KEY", "Brevo API key"),
        secret_row("SENDGRID_API_KEY", "SendGrid API key"),
        secret_row("SMTP_PASSWORD", "SMTP password"),
        row("FROM_EMAIL", "Send from", e.get("FROM_EMAIL", ""), "environment" if e.get("FROM_EMAIL") else "not set"),
        row("FROM_NAME", "Name shown", e.get("FROM_NAME", ""), "environment" if e.get("FROM_NAME") else "not set"),
    ]
    return rows


def state_json() -> dict:
    import backup
    import render_sync
    import web as webmod
    r = webmod.RUNNER
    ok_n, bad_n = bot.log_stats()
    s = bot.STORE.state
    subj, tbody = ("", "")
    if bot.TEMPLATE.exists():
        try:
            subj, tbody = mm.load_template(bot.TEMPLATE)
        except SystemExit:
            pass
    env_owner_ids = {int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x.isdigit()}
    owners = [{"id": o, "source": "environment" if o in env_owner_ids else "paired"} for o in sorted(bot.owners())]
    vals = render_sync.values() if render_sync.available() else {}
    return {
        "version": mm.__version__, "repo": mm.REPO_URL,
        "host": {"name": bot.host_name(), "public_url": bot.public_url(), "uptime": bot.uptime()},
        "bot": {"mode": r.mode, "username": r.username, "error": r.error,
                "token": mask(bot.get_token()), "token_from_env": bool(os.environ.get("TELEGRAM_BOT_TOKEN")),
                "link": f"https://t.me/{r.username}" if r.username else ""},
        "owners": owners, "pair_code": "" if owners else bot.PAIR["code"],
        "campaign": campaign_json(),
        "stats": {"today": bot.sent_since(0), "week": bot.sent_since(6), "sent": ok_n, "failed": bad_n,
                  "daily_left": bot.daily_left(), "daily": s.get("daily", 0)},
        "settings": {k: s.get(k) for k in ("delay", "max", "daily", "test_to", "signature", "opt_out", "log_after")},
        "accounts": accounts_json(),
        "active_account": next((a for a in accounts_json() if a["active"]), None),
        "google_client": bool(bot.google_client()),
        "template": {"subject": subj, "body": tbody},
        "backup": {"enabled": backup.enabled(), "why_off": "" if backup.enabled() else backup.why_off(),
                   "last": time.strftime("%d %b %H:%M", time.localtime(backup.STATE["last_time"]))
                   if backup.STATE["last_time"] else "", "note": backup.STATE["note"]},
        "render": {"service_id": render_sync.service_id(), "key_set": bool(render_sync.api_key()),
                   "auto": render_sync.auto(), "on_render": bool(os.environ.get("RENDER")),
                   "last": render_sync.STATE["last"], "results": render_sync.STATE["results"],
                   "keys": sorted(vals)},
        "env": env_json(),
    }


# --------------------------------------------------------------------------
# Handlers
# --------------------------------------------------------------------------

async def h_state(req):
    return ok(state=state_json())


async def h_settings(req):
    d = await body(req)
    s = bot.STORE.state
    if "delay" in d:
        s["delay"] = as_int(d["delay"], 5, 600, "Gap between emails")
    if "max" in d:
        s["max"] = as_int(d["max"], 1, 1000, "Max per campaign")
    if "daily" in d:
        s["daily"] = as_int(d["daily"], 0, 2000, "Daily limit")
    if "test_to" in d:
        t = text(d["test_to"], 254, "Test address")
        if t and not mm.clean_email(t):
            raise Bad("Test address isn't a valid email.")
        s["test_to"] = mm.clean_email(t) or ""
    if "signature" in d:
        s["signature"] = text(d["signature"], 1000, "Signature")
    for k in ("opt_out", "log_after"):
        if k in d:
            s[k] = bool(d[k])
    acc = bot.STORE.active
    if acc and not acc.get("env"):
        if "from_name" in d:
            acc["from_name"] = mm.one_line(text(d["from_name"], 80, "Name shown"))
        if "reply_to" in d:
            rt = text(d["reply_to"], 254, "Reply-to")
            if rt and not mm.clean_email(rt):
                raise Bad("Reply-to isn't a valid email.")
            acc["reply_to"] = mm.clean_email(rt) or ""
    bot.STORE.save()
    return ok(message="Settings saved.")


def render_sample(subject: str, tbody: str) -> dict:
    rec = mm.Record("info@ambak.com", dict(SAMPLE), "sample")
    vals = rec.lookup()
    s, m1 = mm.render(subject, vals)
    b, m2 = mm.render(tbody, vals)
    return {"subject": mm.one_line(s), "body": bot.finish_body(b), "missing": sorted(set(m1 + m2))}


async def h_template(req):
    d = await body(req)
    subject = mm.one_line(text(d.get("subject"), 300, "Subject", required=True))
    tbody = text(d.get("body"), 20000, "Body", required=True)
    bot.TEMPLATE.write_text(f"Subject: {subject}\n\n{tbody}\n", encoding="utf-8")
    return ok(message="Template saved.")


async def h_template_preview(req):
    d = await body(req)
    return ok(preview=render_sample(text(d.get("subject"), 300, "Subject"), text(d.get("body"), 20000, "Body")))


# ---- accounts ----

async def h_acc_add(req):
    d = await body(req)
    mode = d.get("mode")
    email = mm.clean_email(text(d.get("email"), 254, "Email", required=True))
    if not email:
        raise Bad("That email address isn't valid.")
    secret = text(d.get("secret"), 4000, "Password / key", required=True)
    name = text(d.get("from_name") or bot.DEFAULT_NAME, 80, "Name shown")
    if mode == "smtp":
        preset = d.get("preset", "custom")
        if preset not in bot.SMTP_PRESETS:
            raise Bad("Unknown email service.")
        label, host, port, _ = bot.SMTP_PRESETS[preset]
        if preset == "custom":
            host = text(d.get("host"), 255, "SMTP server", required=True)
            if not re.fullmatch(r"[A-Za-z0-9.-]+", host):
                raise Bad("SMTP server should look like smtp.example.com")
            port = as_int(d.get("port"), 1, 65535, "Port")
        acc = {"id": f"smtp:{email}", "kind": "smtp", "provider": label, "host": host, "port": port,
               "user": email, "from_email": email, "from_name": name, "reply_to": ""}
        secret = secret.replace(" ", "")
    elif mode == "api":
        api = d.get("api")
        if api not in bot.API_PRESETS:
            raise Bad("Unknown sending service.")
        acc = {"id": f"api:{api}:{email}", "kind": "api", "api": api, "provider": bot.API_PRESETS[api][0],
               "from_email": email, "user": email, "from_name": name, "reply_to": ""}
    else:
        raise Bad("Unknown sign-in type.")
    bot.STORE.secrets[acc["id"]] = secret
    err = await asyncio.to_thread(bot.check_account, acc)
    if err:
        bot.STORE.secrets.pop(acc["id"], None)
        raise Bad(err)
    bot.STORE.add(acc, secret)
    import render_sync
    render_sync.push_soon()
    return ok(message=f"Signed in as {bot.acc_label(acc)}.")


def find_acc(aid) -> dict:
    a = next((x for x in bot.STORE.accounts if x["id"] == aid), None)
    if not a:
        raise Bad("That account doesn't exist any more.")
    return a


async def h_acc_use(req):
    a = find_acc((await body(req)).get("id"))
    if a["id"] not in bot.STORE.secrets:
        raise Bad("That account needs signing in again. Remove it and add it.")
    bot.STORE.state["active"] = a["id"]
    bot.STORE.save()
    import render_sync
    render_sync.push_soon()
    return ok(message=f"Now sending from {bot.acc_label(a)}.")


async def h_acc_remove(req):
    a = find_acc((await body(req)).get("id"))
    if a.get("env"):
        raise Bad("This account comes from environment variables. Remove it in your host's settings.")
    bot.STORE.remove(a["id"])
    return ok(message="Account removed.")


async def h_acc_test(req):
    a = find_acc((await body(req)).get("id"))
    err = await asyncio.to_thread(bot.check_account, a)
    if err:
        raise Bad(err)
    return ok(message="Login works.")


# ---- Google sign-in ----

async def h_google_client(req):
    d = await body(req)
    c = bot.parse_google_client(text(d.get("text"), 20000, "Client file", required=True))
    if not c:
        raise Bad("That isn't the Google client file. Paste the downloaded JSON, or the Client ID and secret.")
    bot.STORE.secrets["google_client"] = json.dumps({"client_id": c[0], "client_secret": c[1]})
    bot.STORE.save()
    return ok(message="Google app saved.")


async def h_google_link(req):
    c = bot.google_client()
    if not c:
        raise Bad("Add the Google client file first.")
    url, state, verifier = mm.google_auth_link(c[0])
    GOOGLE[req["sid"]] = {"state": state, "verifier": verifier, "t": time.time()}
    return ok(url=url)


async def h_google_finish(req):
    d = await body(req)
    g = GOOGLE.get(req["sid"])
    c = bot.google_client()
    if not g or not c or time.time() - g["t"] > 900:
        raise Bad("Start again: tap Sign in with Google.")
    try:
        res = await asyncio.to_thread(mm.google_exchange, text(d.get("pasted"), 4000, "Address", required=True),
                                      c[0], c[1], g["state"], g["verifier"])
    except ValueError as ex:
        raise Bad(str(ex))
    email = res["email"]
    acc = {"id": f"gmail:{email or 'google'}", "kind": "gmail", "provider": "Google", "from_email": email,
           "user": email, "from_name": bot.DEFAULT_NAME, "reply_to": ""}
    secret = json.dumps({"refresh_token": res["refresh_token"], "client_id": c[0], "client_secret": c[1]})
    bot.STORE.secrets[acc["id"]] = secret
    err = await asyncio.to_thread(bot.check_account, acc)
    if err:
        bot.STORE.secrets.pop(acc["id"], None)
        raise Bad(err)
    bot.STORE.add(acc, secret)
    GOOGLE.pop(req["sid"], None)
    import render_sync
    render_sync.push_soon()
    return ok(message=f"Signed in with Google as {email or 'your Gmail'}.")


# ---- Telegram ----

async def h_bot_token(req):
    import web as webmod
    tok = text((await body(req)).get("token"), 200, "Token", required=True)
    if os.environ.get("TELEGRAM_BOT_TOKEN"):
        raise Bad("The token comes from the TELEGRAM_BOT_TOKEN environment variable. Change it there.")
    name = await asyncio.to_thread(bot.check_token, tok)
    if not name:
        raise Bad("Telegram didn't accept that token.")
    bot.CONFIG["token"] = tok
    bot.save_config(bot.CONFIG)
    await webmod.RUNNER.start()
    import render_sync
    render_sync.push_soon(["TELEGRAM_BOT_TOKEN"])
    return ok(message=f"Connected to @{name}.")


async def h_bot_restart(req):
    import web as webmod
    await webmod.RUNNER.start()
    return ok(message=f"Bot restarted ({webmod.RUNNER.mode}).")


async def h_owner_add(req):
    uid = as_int((await body(req)).get("id"), 1, 10**13, "Telegram user ID")
    bot.CONFIG["owners"] = sorted(set(bot.CONFIG.get("owners", [])) | {uid})
    bot.save_config(bot.CONFIG)
    import render_sync
    render_sync.push_soon(["ALLOWED_USER_IDS"])
    return ok(message=f"{uid} can now use the bot.")


async def h_owner_remove(req):
    uid = as_int((await body(req)).get("id"), 1, 10**13, "Telegram user ID")
    env_ids = {int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x.isdigit()}
    if uid in env_ids:
        raise Bad("This person comes from ALLOWED_USER_IDS in your host's settings. Remove them there.")
    bot.CONFIG["owners"] = [o for o in bot.CONFIG.get("owners", []) if o != uid]
    bot.save_config(bot.CONFIG)
    if not bot.owners():
        bot.new_pair_code()
    import render_sync
    render_sync.push_soon(["ALLOWED_USER_IDS"])
    return ok(message="Removed.")


async def h_pair_new(req):
    bot.new_pair_code()
    return ok(message="New pairing code made.")


# ---- campaign ----

def draft(req) -> dict:
    return DRAFTS.setdefault(req["sid"], {})


def contacts_json(d: dict) -> dict:
    sent = mm.already_sent(bot.LOG)
    rows = [{"email": r.email, "company": r.lookup().get("company", ""), "source": r.source,
             "already": r.email in sent, "excluded": r.email in d.get("excluded", set())} for r in d["all"]]
    return {"rows": rows[:2000], "found": len(rows), "already": sum(r["already"] for r in rows),
            "ready": sum(1 for r in rows if not r["already"] and not r["excluded"])}


async def h_contacts(req):
    d = draft(req)
    if req.content_type.startswith("multipart/"):
        path, name = await save_upload(req, set(mm.READERS))
        try:
            recs = await asyncio.to_thread(mm.load_records, [path])
        except SystemExit as ex:
            raise Bad(str(ex))
        except Exception as ex:
            raise Bad(f"Couldn't read that file ({type(ex).__name__}).")
        finally:
            shutil.rmtree(path.parent, ignore_errors=True)
        for r in recs:
            r.source = r.source.replace(path.name, name)
    else:
        recs = bot.parse_pasted(text((await body(req)).get("text"), 500000, "Contacts", required=True))
    if not recs:
        raise Bad("No email addresses found there.")
    d.clear()
    d.update(all=recs, excluded=set())
    return ok(contacts=contacts_json(d))


async def h_exclude(req):
    d = draft(req)
    if "all" not in d:
        raise Bad("Add contacts first.")
    emails = (await body(req)).get("excluded", [])
    if not isinstance(emails, list):
        raise Bad("Bad request.")
    known = {r.email for r in d["all"]}
    d["excluded"] = {e for e in emails if isinstance(e, str) and e in known}
    d.pop("jobs", None)
    return ok(contacts=contacts_json(d))


async def h_prepare(req):
    d = draft(req)
    if "all" not in d:
        raise Bad("Add contacts first.")
    q = await body(req)
    if q.get("use") == "custom":
        subj = mm.one_line(text(q.get("subject"), 300, "Subject", required=True))
        tbody = text(q.get("body"), 20000, "Body", required=True)
        if q.get("save"):
            bot.TEMPLATE.write_text(f"Subject: {subj}\n\n{tbody}\n", encoding="utf-8")
    else:
        if not bot.TEMPLATE.exists():
            raise Bad("There's no saved template yet.")
        subj, tbody = mm.load_template(bot.TEMPLATE)
    sent = mm.already_sent(bot.LOG)
    jobs, skipped = [], []
    for r in d["all"]:
        if r.email in sent or r.email in d["excluded"]:
            continue
        vals = r.lookup()
        s, m1 = mm.render(subj, vals)
        b, m2 = mm.render(tbody, vals)
        miss = sorted(set(m1 + m2))
        if miss:
            skipped.append({"email": r.email, "missing": miss})
        else:
            jobs.append((r, mm.one_line(s), bot.finish_body(b)))
    if not jobs:
        raise Bad("Nobody to email: everyone was already emailed, left out, or missing a {placeholder} value.")
    d["jobs"] = jobs
    size = bot.campaign_size(len(jobs))
    return ok(count=len(jobs), size=size, skipped=skipped, daily_left=bot.daily_left(),
              delay=bot.STORE.state["delay"],
              previews=[{"to": r.email, "subject": s, "body": b} for r, s, b in jobs[:100]])


async def h_test(req):
    d = draft(req)
    acc = bot.STORE.active
    if not acc:
        raise Bad("Add an email account first.")
    to = mm.clean_email(text((await body(req)).get("to"), 254, "Address")) or \
        bot.STORE.state.get("test_to") or acc.get("from_email")
    if not to:
        raise Bad("Enter an address for the test.")
    if d.get("jobs"):
        r, subj, b = d["jobs"][0]
        subj = "[TEST] " + subj
    else:
        subj, b = "Mirage test email", bot.finish_body("This is a test email from Mirage.\n"
                                                       "If you can read this, your sending account works.")

    def go():
        s = bot.make_sender(acc)
        try:
            s.send(mm.build_message(bot.smtp_cfg(acc), to, subj, b, []))
        finally:
            s.close()
    try:
        await asyncio.to_thread(go)
    except Exception as ex:
        raise Bad(f"{type(ex).__name__}: {ex}")
    return ok(message=f"Test sent to {to}. Check the inbox and spam.")


async def h_start(req):
    import web as webmod
    d = draft(req)
    if not d.get("jobs"):
        raise Bad("Prepare the emails first.")
    if bot.CAMPAIGN.get("task") and not bot.CAMPAIGN["task"].done():
        raise Bad("A campaign is already running.")
    acc = bot.STORE.active
    if not acc:
        raise Bad("Add an email account first.")
    n = bot.campaign_size(len(d["jobs"]))
    if n == 0:
        raise Bad("Today's daily limit is used up.")
    jobs = d["jobs"][:n]
    app = webmod.RUNNER.app
    owners = sorted(bot.owners())
    chat = owners[0] if app is not None and owners else None
    bot.CAMPAIGN["task"] = asyncio.get_running_loop().create_task(
        bot.run_campaign(app, chat, acc, jobs, source="dashboard"))
    DRAFTS.pop(req["sid"], None)
    return ok(message=f"Sending {n} email{'' if n == 1 else 's'}.")


async def h_control(req):
    action = (await body(req)).get("action")
    if action not in ("pause", "resume", "stop"):
        raise Bad("Unknown action.")
    if not bot.campaign_control(action):
        raise Bad("No campaign is running.")
    return ok(message={"pause": "Pausing.", "resume": "Resuming.", "stop": "Stopping."}[action])


# ---- sent log ----

def log_rows() -> list[dict]:
    if not bot.LOG.exists():
        return []
    with bot.LOG.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


async def h_log(req):
    q = req.query.get("q", "").strip().lower()[:200]
    rows = log_rows()
    if q:
        rows = [r for r in rows if q in (r.get("email", "") + " " + r.get("company", "") + " " +
                                         r.get("subject", "")).lower()]
    rows = rows[::-1][:500]
    return ok(rows=[{k: r.get(k, "") for k in mm.LOG_FIELDS} for r in rows], total=len(log_rows()))


async def h_log_forget(req):
    email = mm.clean_email(text((await body(req)).get("email"), 254, "Email", required=True))
    rows = log_rows()
    keep = [r for r in rows if mm.clean_email(r.get("email", "")) != email]
    if len(keep) == len(rows):
        raise Bad("That address isn't in the log.")
    with bot.LOG.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=mm.LOG_FIELDS)
        w.writeheader()
        for r in keep:
            w.writerow({k: r.get(k, "") for k in mm.LOG_FIELDS})
    return ok(message=f"{email} removed from the log. They can be emailed again.")


async def h_log_import(req):
    path, _ = await save_upload(req, {".csv"})
    try:
        with path.open(encoding="utf-8-sig", errors="replace") as f:
            rows = [r for r in csv.DictReader(f) if mm.clean_email(r.get("email", ""))]
    finally:
        shutil.rmtree(path.parent, ignore_errors=True)
    have = mm.already_sent(bot.LOG)
    added = 0
    for r in rows:
        e = mm.clean_email(r["email"])
        if r.get("status", "sent") == "sent" and e not in have:
            mm.log_row(bot.LOG, {k: r.get(k, "") for k in mm.LOG_FIELDS} | {"email": e, "status": "sent"})
            have.add(e)
            added += 1
    return ok(message=f"Imported {added} sent address(es).")


# ---- environment, Render, security, backup ----

async def h_env_set(req):
    import web as webmod
    d = await body(req)
    key, value = d.get("key"), text(d.get("value"), 500, "Value")
    if key == "PUBLIC_URL":
        if os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL"):
            raise Bad("The public address comes from your host. Change it there.")
        if value and not re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d+)?(/[^\s]*)?", value):
            raise Bad("The public address must start with https://")
        bot.CONFIG["public_url"] = value.rstrip("/")
        bot.save_config(bot.CONFIG)
        await webmod.RUNNER.start()
        return ok(message=f"Saved. Bot restarted ({webmod.RUNNER.mode}).")
    if key == "TELEGRAM_BACKUP":
        if os.environ.get("TELEGRAM_BACKUP"):
            raise Bad("TELEGRAM_BACKUP is set in your host's settings. Change it there.")
        if value not in ("auto", "on", "off"):
            raise Bad("Choose auto, on or off.")
        bot.CONFIG["telegram_backup"] = value
        bot.save_config(bot.CONFIG)
        return ok(message="Saved.")
    if key == "RENDER_SERVICE_ID":
        if os.environ.get("RENDER_SERVICE_ID"):
            raise Bad("Render sets this one itself.")
        if value and not re.fullmatch(r"srv-[a-z0-9]+", value):
            raise Bad("A Render service ID looks like srv-abc123...")
        bot.CONFIG["render_service_id"] = value
        bot.save_config(bot.CONFIG)
        return ok(message="Saved.")
    raise Bad("That setting can't be changed from here.")


async def h_render_key(req):
    import render_sync
    d = await body(req)
    key = text(d.get("key"), 200, "API key", required=True)
    sid = render_sync.service_id()
    if not sid:
        raise Bad("No Render service ID. On Render it's set by itself; elsewhere add it on this page first.")
    err = await asyncio.to_thread(render_sync.check_key, key, sid)
    if err:
        raise Bad(err)
    bot.STORE.secrets["render_api_key"] = key
    bot.STORE.save()
    return ok(message="Render API key saved (encrypted).")


async def h_render_auto(req):
    bot.CONFIG["render_auto_sync"] = bool((await body(req)).get("on"))
    bot.save_config(bot.CONFIG)
    return ok(message="Saved.")


async def h_render_sync(req):
    import render_sync
    if not render_sync.available():
        raise Bad("Add a Render API key first.")
    res = await asyncio.to_thread(render_sync.push)
    bad = {k: v for k, v in res.items() if v != "ok"}
    if bad:
        raise Bad("Some values weren't saved: " + "; ".join(f"{k}: {v}" for k, v in bad.items()))
    return ok(message=f"Saved {len(res)} value(s) to Render. They apply from the next deploy or restart.")


async def h_render_forget(req):
    bot.STORE.secrets.pop("render_api_key", None)
    bot.STORE.save()
    return ok(message="Render API key removed.")


async def h_password(req):
    import web as webmod
    d = await body(req)
    if not webmod.check_password(str(d.get("current", ""))):
        await asyncio.sleep(1)
        raise Bad("The current password is wrong.")
    new = str(d.get("new", ""))
    if len(new) < 10:
        raise Bad("The new password needs at least 10 characters.")
    webmod.set_password(new)
    keep = req["sid"]
    for sid in list(webmod.SESSIONS):
        if sid != keep:
            webmod.SESSIONS.pop(sid, None)
    return ok(message="Password changed. Other devices were signed out.")


async def h_sessions_end(req):
    import web as webmod
    keep = req["sid"]
    n = 0
    for sid in list(webmod.SESSIONS):
        if sid != keep:
            webmod.SESSIONS.pop(sid, None)
            n += 1
    return ok(message=f"Signed out {n} other session(s).")


async def h_backup_now(req):
    import backup
    import web as webmod
    if not backup.enabled():
        raise Bad(backup.why_off())
    if webmod.RUNNER.app is None:
        raise Bad("The Telegram bot isn't running.")
    if not await backup.save(webmod.RUNNER.app.bot, force=True):
        raise Bad(backup.STATE.get("note") or "Backup failed.")
    return ok(message="Backup saved and pinned in your Telegram chat.")


async def h_backup_download(req):
    import backup
    blob, _ = await asyncio.to_thread(backup._pack)
    return web.Response(body=blob, content_type="application/octet-stream",
                        headers={"Content-Disposition": 'attachment; filename="mirage-backup.bin"'})


async def h_backup_restore(req):
    import backup
    path, _ = await save_upload(req, {".bin"})
    try:
        blob = path.read_bytes()
    finally:
        shutil.rmtree(path.parent, ignore_errors=True)
    try:
        restored = await asyncio.to_thread(backup._unpack, blob)
    except Exception:
        raise Bad("That backup can't be opened with this SECRET_KEY.")
    bot.reload_state()
    return ok(message=f"Restored: {', '.join(restored) or 'nothing'}.")


ROUTES = [
    ("GET", "/api/state", h_state), ("POST", "/api/settings", h_settings),
    ("POST", "/api/template", h_template), ("POST", "/api/template/preview", h_template_preview),
    ("POST", "/api/accounts/add", h_acc_add), ("POST", "/api/accounts/use", h_acc_use),
    ("POST", "/api/accounts/remove", h_acc_remove), ("POST", "/api/accounts/test", h_acc_test),
    ("POST", "/api/google/client", h_google_client), ("POST", "/api/google/link", h_google_link),
    ("POST", "/api/google/finish", h_google_finish),
    ("POST", "/api/bot/token", h_bot_token), ("POST", "/api/bot/restart", h_bot_restart),
    ("POST", "/api/owners/add", h_owner_add), ("POST", "/api/owners/remove", h_owner_remove),
    ("POST", "/api/owners/newcode", h_pair_new),
    ("POST", "/api/campaign/contacts", h_contacts), ("POST", "/api/campaign/exclude", h_exclude),
    ("POST", "/api/campaign/prepare", h_prepare), ("POST", "/api/campaign/test", h_test),
    ("POST", "/api/campaign/start", h_start), ("POST", "/api/campaign/control", h_control),
    ("GET", "/api/log", h_log), ("POST", "/api/log/forget", h_log_forget), ("POST", "/api/log/import", h_log_import),
    ("POST", "/api/env", h_env_set),
    ("POST", "/api/render/key", h_render_key), ("POST", "/api/render/auto", h_render_auto),
    ("POST", "/api/render/sync", h_render_sync), ("POST", "/api/render/forget", h_render_forget),
    ("POST", "/api/password", h_password), ("POST", "/api/sessions/end", h_sessions_end),
    ("POST", "/api/backup/now", h_backup_now), ("GET", "/api/backup/download", h_backup_download),
    ("POST", "/api/backup/restore", h_backup_restore),
]


def wrap(fn, guard):
    async def handler(req):
        try:
            guard(req)
            return await fn(req)
        except Bad as ex:
            return web.json_response({"ok": False, "error": str(ex)}, status=400)
    return handler


def routes(guard) -> list:
    out = []
    for method, path, fn in ROUTES:
        out.append(web.route(method, path, wrap(fn, guard)))
    return out

