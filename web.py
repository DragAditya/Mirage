"""
Web server for the Mirage bot: runs on any host that gives you a port.

  * Keeps the Telegram bot running (webhook when the host has a public URL, polling otherwise)
  * /           setup page (first run), then a password-protected dashboard
  * /health     for the host's health checks
  * /tg/<path>  Telegram webhook (secret path + secret header)
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import logging
import os
import secrets
import signal
import time
from pathlib import Path

from aiohttp import web
from telegram import Update
from telegram.error import Conflict

import bot

log = logging.getLogger("mirage.web")
SESSION_HOURS = 12

# --------------------------------------------------------------------------
# Bot lifecycle
# --------------------------------------------------------------------------


class BotRunner:
    def __init__(self):
        self.app = None
        self.username = ""
        self.mode = "stopped"
        self.error = ""
        self.embedded = False      # True when running inside the terminal app (no printing)
        self.panel_error = ""
        self.lock = asyncio.Lock()

    @staticmethod
    def hook_path(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()[:32]

    @staticmethod
    def hook_secret(token: str) -> str:
        return os.environ.get("WEBHOOK_SECRET") or hashlib.sha256(("wh" + token).encode()).hexdigest()[:48]

    async def start(self):
        async with self.lock:
            await self._stop()
            token = bot.get_token()
            if not token:
                self.mode, self.error = "no token", ""
                return
            try:
                app = bot.build_app(token=token)
                await app.initialize()
                await bot.set_commands(app)
                await app.start()
                url = bot.public_url()
                if url:
                    await app.bot.set_webhook(f"{url}/tg/{self.hook_path(token)}",
                                              secret_token=self.hook_secret(token),
                                              drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)
                    self.mode = "webhook"
                else:
                    await app.bot.delete_webhook(drop_pending_updates=True)
                    await app.updater.start_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES,
                                                    error_callback=self._poll_error)
                    self.mode = "polling"
                self.app, self.username, self.error = app, app.bot.username, ""
                log.info("Bot @%s running (%s)", self.username, self.mode)
                announce()
            except Exception as ex:
                self.mode, self.error = "error", f"{type(ex).__name__}: {ex}"
                log.error("Bot didn't start: %s", self.error)
                try:
                    await app.shutdown()
                except Exception:
                    pass

    def _poll_error(self, ex):
        if isinstance(ex, Conflict):
            self.error = ("Another copy of this bot is running somewhere else (your PC or a server). "
                          "Telegram splits messages between them, so stop one of them.")
            log.error(self.error)
        else:
            log.warning("Polling error: %s", ex)

    async def _stop(self):
        app, self.app = self.app, None
        if not app:
            return
        try:
            if app.updater and app.updater.running:
                await app.updater.stop()
            if app.running:
                await app.stop()
            await app.shutdown()
        except Exception as ex:
            log.warning("Stopping bot: %s", ex)
        self.mode = "stopped"

    async def stop(self):
        async with self.lock:
            await self._stop()

    async def keep_alive(self):
        """Retry every 30s if the bot failed to start (e.g. no internet yet)."""
        while True:
            await asyncio.sleep(30)
            if self.mode == "error" and bot.get_token():
                await self.start()


RUNNER = BotRunner()

# --------------------------------------------------------------------------
# Panel auth: scrypt-hashed password, in-memory sessions, login limits
# --------------------------------------------------------------------------

SETUP = {"code": secrets.token_hex(4).upper()}
SESSIONS: dict[str, float] = {}
FAILS: dict[str, list[float]] = {}
ALL_FAILS: list[float] = []


def hash_pw(pw: str, salt: bytes) -> str:
    return hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex()


def set_password(pw: str):
    salt = secrets.token_bytes(16)
    bot.CONFIG["panel_salt"] = salt.hex()
    bot.CONFIG["panel_hash"] = hash_pw(pw, salt)
    bot.save_config(bot.CONFIG)


def check_password(pw: str) -> bool:
    c = bot.CONFIG
    if not c.get("panel_hash"):
        return False
    return hmac.compare_digest(hash_pw(pw, bytes.fromhex(c["panel_salt"])), c["panel_hash"])


def panel_ready() -> bool:
    return bool(bot.CONFIG.get("panel_hash"))


def client_ip(req: web.Request) -> str:
    fwd = req.headers.get("X-Forwarded-For", "")
    return (fwd.split(",")[0].strip() if fwd else req.remote) or "?"


def too_many_fails(ip: str) -> bool:
    now = time.time()
    FAILS[ip] = [t for t in FAILS.get(ip, []) if now - t < 900]
    ALL_FAILS[:] = [t for t in ALL_FAILS if now - t < 900]
    return len(FAILS[ip]) >= 5 or len(ALL_FAILS) >= 30


def note_fail(ip: str):
    FAILS.setdefault(ip, []).append(time.time())
    ALL_FAILS.append(time.time())


def is_https(req: web.Request) -> bool:
    return req.secure or req.headers.get("X-Forwarded-Proto", "").lower() == "https"


def logged_in(req: web.Request) -> bool:
    sid = req.cookies.get("mm_session", "")
    exp = SESSIONS.get(sid)
    if exp and exp > time.time():
        return True
    SESSIONS.pop(sid, None)
    return False


def start_session(req: web.Request, resp: web.Response):
    sid = secrets.token_urlsafe(32)
    SESSIONS[sid] = time.time() + SESSION_HOURS * 3600
    resp.set_cookie("mm_session", sid, max_age=SESSION_HOURS * 3600, httponly=True, samesite="Strict",
                    secure=is_https(req), path="/")


def same_origin(req: web.Request) -> bool:
    """Block cross-site form posts (on top of SameSite cookies).

    Modern browsers say where a request came from in Sec-Fetch-Site; that is checked first.
    Older ones fall back to comparing the Origin / Referer host with this site's host.
    """
    site = req.headers.get("Sec-Fetch-Site", "").lower()
    if site:
        return site in ("same-origin", "none")
    src = req.headers.get("Origin") or req.headers.get("Referer") or ""
    if not src or src == "null":
        return False
    from urllib.parse import urlparse
    hosts = {req.host, req.headers.get("Host", ""), req.headers.get("X-Forwarded-Host", "")}
    return urlparse(src).netloc in {h for h in hosts if h}


@web.middleware
async def security_headers(req: web.Request, handler):
    try:
        resp = await handler(req)
    except web.HTTPException as ex:
        resp = ex
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Content-Security-Policy"] = ("default-src 'self'; script-src 'self'; style-src 'self'; "
                                               "img-src 'self' data:; form-action 'self'; frame-ancestors 'none'")
    resp.headers["Cache-Control"] = "no-store"
    if is_https(req):
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    return resp

# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------

CSS = """
:root{--bg:#f6f6f4;--card:#fff;--ink:#1d1d1f;--muted:#6b6b70;--line:#e4e4e0;--accent:#2457c5;--ok:#1f7a45;--bad:#b42318}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 "Inter","Segoe UI",system-ui,-apple-system,Roboto,sans-serif}
main{max-width:760px;margin:0 auto;padding:32px 20px 48px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:15px;margin:0 0 12px}
p{margin:0 0 12px}.muted{color:var(--muted)}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:20px;margin-top:16px}
.row{display:flex;gap:12px;align-items:center;flex-wrap:wrap}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.stat b{display:block;font-size:22px}.stat span{color:var(--muted);font-size:13px}
label{display:block;font-weight:600;margin:12px 0 4px}
input{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:8px;font:inherit;background:#fff}
button,.btn{display:inline-block;padding:9px 16px;border-radius:8px;border:1px solid var(--accent);background:var(--accent);
  color:#fff;font:inherit;font-weight:600;cursor:pointer;text-decoration:none}
.btn.ghost,button.ghost{background:#fff;color:var(--accent)}
.pill{font-size:13px;padding:2px 10px;border-radius:999px;border:1px solid var(--line)}
.pill.ok{color:var(--ok);border-color:#bfe3cc}.pill.bad{color:var(--bad);border-color:#f3c7c2}
.bar{height:10px;background:#ececE8;border-radius:999px;overflow:hidden;margin:10px 0}
.bar i{display:block;height:100%;width:0;background:var(--accent);transition:width .4s}
.code{font:600 26px/1.2 ui-monospace,Consolas,monospace;letter-spacing:4px}
.err{color:var(--bad)}ul{margin:8px 0 0;padding-left:18px}li{margin:2px 0}
form.inline{display:inline}
"""

JS = """
async function tick(){
  try{
    const r = await fetch('/api/status',{credentials:'same-origin'});
    if(!r.ok) return;
    const s = await r.json();
    const set=(id,v)=>{const e=document.getElementById(id); if(e) e.textContent=v;};
    set('bot-state', s.bot.mode==='webhook'||s.bot.mode==='polling' ? 'Online ('+s.bot.mode+')' : s.bot.mode);
    set('c-state', s.campaign.state_label); set('c-done', s.campaign.done+' / '+s.campaign.total);
    set('c-ok', s.campaign.ok); set('c-fail', s.campaign.fail); set('c-note', s.campaign.note||'');
    set('t-ok', s.totals.sent); set('t-fail', s.totals.failed);
    const b=document.getElementById('c-bar'); if(b) b.style.width=(s.campaign.total? 100*s.campaign.done/s.campaign.total:0)+'%';
    const ul=document.getElementById('c-recent');
    if(ul){ ul.replaceChildren(...s.campaign.recent.map(t=>{const li=document.createElement('li'); li.textContent=t; return li;})); }
  }catch(e){}
}
tick(); setInterval(tick, 3000);
"""


def page(title: str, body: str, script: bool = False) -> web.Response:
    js = '<script src="/app.js" defer></script>' if script else ""
    return web.Response(text=f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<link rel="icon" href="/logo.svg" type="image/svg+xml"><link rel="stylesheet" href="/app.css">{js}</head><body><main>{body}</main></body></html>""",
                        content_type="text/html")


def e(s) -> str:
    return html.escape(str(s))


def setup_page(error: str = "") -> web.Response:
    has_token = bool(bot.get_token())
    token_field = "" if has_token else """
<label for="token">Telegram bot token</label>
<input id="token" name="token" type="password" autocomplete="off" required placeholder="123456789:AA...">
<p class="muted">Create a bot with @BotFather in Telegram and paste its token.</p>"""
    return page("Set up Mirage", f"""
<div class="row"><img src="/logo.svg" alt="" width="44" height="44"><h1>Set up Mirage</h1></div>
<p class="muted">First run. This page works once: after setup it asks for your password.</p>
<div class="card"><form method="post" action="/setup">
{f'<p class="err">{e(error)}</p>' if error else ''}
<label for="code">Setup code</label>
<input id="code" name="code" required autocomplete="off" placeholder="8 characters">
<p class="muted">Printed in the server log or terminal where the bot is running. It stops strangers from setting up your bot.</p>
{token_field}
<label for="pw">Dashboard password</label>
<input id="pw" name="password" type="password" minlength="10" required autocomplete="new-password">
<label for="pw2">Password again</label>
<input id="pw2" name="password2" type="password" minlength="10" required autocomplete="new-password">
<p style="margin-top:16px"><button type="submit">Save and start the bot</button></p>
</form></div>""")


def login_page(error: str = "") -> web.Response:
    return page("Sign in", f"""
<div class="row"><img src="/logo.svg" alt="" width="44" height="44"><h1>Mirage</h1></div><div class="card"><form method="post" action="/login">
{f'<p class="err">{e(error)}</p>' if error else ''}
<label for="pw">Password</label><input id="pw" name="password" type="password" required autofocus
autocomplete="current-password"><p style="margin-top:16px"><button type="submit">Sign in</button></p></form></div>""")


def backup_card() -> str:
    import backup
    if not backup.enabled():
        if bot.FREE_PLAN or os.environ.get("RENDER"):
            return f'<div class="card"><h2>Backup</h2><p class="err">{e(backup.why_off())}</p></div>'
        return ""
    st = backup.STATE
    when = time.strftime("%H:%M", time.localtime(st["last_time"])) if st["last_time"] else "not yet"
    note = f'<p class="muted">{e(st["note"])}</p>' if st["note"] else ""
    return (f'<div class="card"><h2>Backup</h2><p>Saved to your Telegram chat as a pinned, encrypted file. '
            f'Last saved: <strong>{e(when)}</strong>.</p>{note}</div>')


def dashboard(msg: str = "", error: str = "") -> web.Response:
    acc = bot.STORE.active
    ok, bad = bot.log_stats()
    tg = f"https://t.me/{RUNNER.username}" if RUNNER.username else ""
    if bot.owners():
        owner_html = (f"<p>Paired with {len(bot.owners())} Telegram account(s). Only they can use the bot.</p>"
                      '<form method="post" action="/owners/reset" class="inline"><button class="ghost">'
                      "Unpair and show a new code</button></form>")
    else:
        owner_html = (f"<p>Open the bot in Telegram and send:</p><p class=\"code\">/start {e(bot.PAIR['code'])}</p>"
                      "<p class=\"muted\">The first account to send this becomes the owner.</p>")
    status = "ok" if RUNNER.mode in ("webhook", "polling") else "bad"
    return page("Mirage", f"""
<div class="row" style="justify-content:space-between"><div class="row"><img src="/logo.svg" alt="" width="44" height="44"><div><h1>Mirage</h1>
<p class="muted">Control it from Telegram. This page shows what it's doing.</p></div></div>
<form method="post" action="/logout"><button class="ghost">Sign out</button></form></div>
{f'<p class="card" style="color:var(--ok)">{e(msg)}</p>' if msg else ''}
{f'<p class="card err">{e(error)}</p>' if error else ''}
<div class="card"><h2>Telegram bot</h2>
<div class="row"><span class="pill {status}" id="bot-state">{e(RUNNER.mode)}</span>
{f'<a class="btn" href="{e(tg)}" target="_blank" rel="noopener">Open @{e(RUNNER.username)}</a>' if tg else ''}</div>
{f'<p class="err" style="margin-top:10px">{e(RUNNER.error)}</p>' if RUNNER.error else ''}
<div style="margin-top:12px">{owner_html}</div></div>

<div class="card"><h2>Campaign</h2>
<div class="row"><strong id="c-state">-</strong><span class="muted" id="c-done"></span></div>
<div class="bar"><i id="c-bar"></i></div>
<div class="grid"><div class="stat"><b id="c-ok">0</b><span>sent</span></div>
<div class="stat"><b id="c-fail">0</b><span>failed</span></div></div>
<p class="muted" id="c-note" style="margin-top:10px"></p><ul id="c-recent"></ul></div>

{backup_card()}
<div class="card"><h2>Sending account</h2>
<p>{e(bot.acc_label(acc)) if acc else 'None yet. Add one in Telegram: Accounts → Add account.'}</p></div>

<div class="card"><h2>Sent log</h2>
<div class="grid"><div class="stat"><b id="t-ok">{ok}</b><span>sent in total</span></div>
<div class="stat"><b id="t-fail">{bad}</b><span>failed in total</span></div></div>
<p style="margin-top:12px"><a class="btn ghost" href="/log.csv">Download sent_log.csv</a></p></div>

<div class="card"><h2>Bot token</h2><form method="post" action="/token">
<label for="token">New token from @BotFather</label>
<input id="token" name="token" type="password" autocomplete="off" required>
<p style="margin-top:12px"><button>Change token and restart</button></p></form></div>
""", script=True)


# --------------------------------------------------------------------------
# Handlers
# --------------------------------------------------------------------------

async def h_index(req):
    if not panel_ready():
        return setup_page()
    return dashboard() if logged_in(req) else login_page()


async def h_setup(req):
    if panel_ready():
        raise web.HTTPFound("/")
    if not same_origin(req):
        raise web.HTTPForbidden(text="Cross-site request blocked")
    ip = client_ip(req)
    if too_many_fails(ip):
        return setup_page("Too many attempts. Wait 15 minutes.")
    f = await req.post()
    if not hmac.compare_digest(str(f.get("code", "")).strip().upper(), SETUP["code"]):
        note_fail(ip)
        return setup_page("Wrong setup code. Look in the server log.")
    pw, pw2 = str(f.get("password", "")), str(f.get("password2", ""))
    if len(pw) < 10 or pw != pw2:
        return setup_page("Passwords must match and be at least 10 characters.")
    if not bot.get_token():
        tok = str(f.get("token", "")).strip()
        name = await asyncio.to_thread(bot.check_token, tok)
        if not name:
            return setup_page("That bot token didn't work. Copy it again from @BotFather.")
        bot.CONFIG["token"] = tok
    set_password(pw)
    resp = web.HTTPFound("/")
    start_session(req, resp)
    asyncio.get_running_loop().create_task(RUNNER.start())
    raise resp


async def h_login(req):
    if not same_origin(req):
        raise web.HTTPForbidden(text="Cross-site request blocked")
    ip = client_ip(req)
    if too_many_fails(ip):
        return login_page("Too many attempts. Wait 15 minutes.")
    f = await req.post()
    if not check_password(str(f.get("password", ""))):
        note_fail(ip)
        await asyncio.sleep(1)
        return login_page("Wrong password.")
    resp = web.HTTPFound("/")
    start_session(req, resp)
    raise resp


def require_login(fn):
    async def wrapper(req):
        if not logged_in(req):
            raise web.HTTPFound("/")
        if req.method == "POST" and not same_origin(req):
            raise web.HTTPForbidden(text="Cross-site request blocked")
        return await fn(req)
    return wrapper


@require_login
async def h_logout(req):
    SESSIONS.pop(req.cookies.get("mm_session", ""), None)
    resp = web.HTTPFound("/")
    resp.del_cookie("mm_session", path="/")
    raise resp


@require_login
async def h_token(req):
    f = await req.post()
    tok = str(f.get("token", "")).strip()
    name = await asyncio.to_thread(bot.check_token, tok)
    if not name:
        return dashboard(error="That bot token didn't work.")
    if os.environ.get("TELEGRAM_BOT_TOKEN"):
        return dashboard(error="The token is set by the TELEGRAM_BOT_TOKEN environment variable. Change it there.")
    bot.CONFIG["token"] = tok
    bot.save_config(bot.CONFIG)
    await RUNNER.start()
    return dashboard(msg=f"Switched to @{name}.")


@require_login
async def h_owners_reset(req):
    bot.CONFIG["owners"] = []
    bot.save_config(bot.CONFIG)
    bot.new_pair_code()
    announce()
    return dashboard(msg="Unpaired. Send the new code to the bot from your Telegram account.")


@require_login
async def h_status(req):
    c = bot.CAMPAIGN
    running = bool(c.get("task") and not c["task"].done())
    labels = {"running": "Sending", "paused": "Paused", "stopped": "Stopped", "done": "Finished", "error": "Stopped"}
    import re
    recent = [re.sub(r"<[^>]+>", "", html.unescape(t)) for t in c.get("recent", [])[-8:]]
    ok, bad = bot.log_stats()
    return web.json_response({
        "bot": {"mode": RUNNER.mode, "username": RUNNER.username},
        "campaign": {"running": running, "state_label": labels.get(c.get("state"), "Nothing sending"),
                     "total": c.get("total", 0), "ok": c.get("ok", 0), "fail": c.get("fail", 0),
                     "done": c.get("ok", 0) + c.get("fail", 0), "note": c.get("note", "") if running else "",
                     "recent": recent},
        "totals": {"sent": ok, "failed": bad},
    })


@require_login
async def h_log(req):
    if not bot.LOG.exists():
        return web.Response(text="time,email,company,subject,status,detail\n", content_type="text/csv")
    return web.FileResponse(bot.LOG, headers={"Content-Disposition": 'attachment; filename="sent_log.csv"'})


async def h_webhook(req):
    token = bot.get_token()
    app = RUNNER.app
    if not token or not app or RUNNER.mode != "webhook" \
            or not hmac.compare_digest(req.match_info["path"], RUNNER.hook_path(token)) \
            or not hmac.compare_digest(req.headers.get("X-Telegram-Bot-Api-Secret-Token", ""),
                                       RUNNER.hook_secret(token)):
        raise web.HTTPNotFound()
    try:
        data = await req.json()
    except Exception:
        raise web.HTTPBadRequest()
    await app.update_queue.put(Update.de_json(data, app.bot))
    return web.Response(text="ok")


async def h_health(req):
    return web.Response(text="ok")


async def h_css(req):
    return web.Response(text=CSS, content_type="text/css")


LOGO = Path(__file__).resolve().parent / "assets" / "logo.svg"


async def h_logo(req):
    if not LOGO.exists():
        raise web.HTTPNotFound()
    return web.Response(body=LOGO.read_bytes(), content_type="image/svg+xml",
                        headers={"Cache-Control": "public, max-age=86400"})


async def h_js(req):
    return web.Response(text=JS, content_type="application/javascript")


def make_app() -> web.Application:
    app = web.Application(middlewares=[security_headers], client_max_size=1024 * 1024)
    app.add_routes([
        web.get("/", h_index), web.post("/setup", h_setup), web.post("/login", h_login),
        web.post("/logout", h_logout), web.post("/token", h_token), web.post("/owners/reset", h_owners_reset),
        web.get("/api/status", h_status), web.get("/log.csv", h_log), web.post("/tg/{path}", h_webhook),
        web.get("/health", h_health), web.get("/app.css", h_css), web.get("/app.js", h_js), web.get("/logo.svg", h_logo),
    ])
    return app


# --------------------------------------------------------------------------
# Start-up messages and main loop
# --------------------------------------------------------------------------

def announce():
    if RUNNER.embedded:  # the terminal app shows codes on its own screen
        return
    lines = []
    if not panel_ready():
        lines.append(f"Web panel setup code: {SETUP['code']}")
    if bot.get_token() and not bot.owners():
        name = f"@{RUNNER.username}" if RUNNER.username else "your bot"
        lines.append(f"Pair your Telegram: open {name} and send   /start {bot.PAIR['code']}")
    if lines:
        bar = "=" * 60
        print(f"\n{bar}\n" + "\n".join(lines) + f"\n{bar}\n", flush=True)


async def serve(port: int, stop: asyncio.Event | None = None, embedded: bool = False):
    """Run the web panel and the Telegram bot until `stop` is set (or Ctrl+C / SIGTERM)."""
    RUNNER.embedded = embedded
    if not panel_ready() and os.environ.get("PANEL_PASSWORD", ""):
        set_password(os.environ["PANEL_PASSWORD"])
    runner = web.AppRunner(make_app(), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "0.0.0.0", port).start()
        RUNNER.panel_error = ""
    except OSError as ex:  # port busy: keep the bot running without the panel
        RUNNER.panel_error = f"Web panel couldn't use port {port} ({ex.strerror or ex})."
        log.warning(RUNNER.panel_error)
    url = bot.public_url() or f"http://localhost:{port}"
    if not embedded:
        print(f"\nMirage is running.  Web panel: {url}", flush=True)
    import backup
    if backup.enabled() and bot.get_token():
        restored = await backup.restore(bot.get_token())
        if restored and not embedded:
            print(f"Restored from your Telegram backup: {', '.join(restored)}", flush=True)
    elif (bot.FREE_PLAN or os.environ.get("RENDER")) and not embedded:
        print(f"Note: {backup.why_off()} Without it this host forgets your setup on every restart.", flush=True)
    await RUNNER.start()
    asyncio.get_running_loop().create_task(backup.loop(RUNNER))
    if not bot.get_token() and not embedded:
        print("No bot token yet: open the web panel to add it.", flush=True)
    announce()
    asyncio.get_running_loop().create_task(RUNNER.keep_alive())

    stop = stop or asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError, ValueError):
            pass  # Windows, or not the main thread
    try:
        await stop.wait()
    finally:
        if RUNNER.app is not None:  # last backup before the host stops us
            try:
                await asyncio.wait_for(backup.save(RUNNER.app.bot), 15)
            except Exception:
                pass
        await RUNNER.stop()
        await runner.cleanup()


def run(port: int):
    try:
        asyncio.run(serve(port))
    except KeyboardInterrupt:
        pass
    print("Stopped.")
