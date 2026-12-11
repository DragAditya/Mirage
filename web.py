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
SESSIONS: dict[str, dict] = {}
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


def session_id(req: web.Request) -> str | None:
    """The signed-in session's id, or None."""
    sid = req.cookies.get("mm_session", "")
    s = SESSIONS.get(sid)
    if s and s["exp"] > time.time():
        return sid
    SESSIONS.pop(sid, None)
    return None


def logged_in(req: web.Request) -> bool:
    return session_id(req) is not None


def start_session(req: web.Request, resp: web.Response):
    sid = secrets.token_urlsafe(32)
    SESSIONS[sid] = {"exp": time.time() + SESSION_HOURS * 3600, "csrf": secrets.token_urlsafe(32),
                     "ip": client_ip(req), "started": time.time()}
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


def api_guard(req: web.Request):
    """Signed in; and for changes: same site and the session's CSRF token."""
    sid = session_id(req)
    if not sid:
        raise web.HTTPUnauthorized(text='{"ok":false,"error":"Signed out. Reload the page."}',
                                   content_type="application/json")
    if req.method != "GET":
        if not same_origin(req) or not hmac.compare_digest(req.headers.get("X-CSRF-Token", ""),
                                                           SESSIONS[sid]["csrf"]):
            raise web.HTTPForbidden(text='{"ok":false,"error":"Blocked: reload the page and try again."}',
                                    content_type="application/json")
    req["sid"] = sid


@web.middleware
async def security_headers(req: web.Request, handler):
    try:
        resp = await handler(req)
    except web.HTTPException as ex:
        resp = ex
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    resp.headers["Content-Security-Policy"] = ("default-src 'self'; script-src 'self'; style-src 'self'; "
                                               "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
                                               "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
    if "Cache-Control" not in resp.headers:
        resp.headers["Cache-Control"] = "no-store"
    if is_https(req):
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    return resp

# --------------------------------------------------------------------------
# Pages: setup and sign-in are plain forms; the dashboard is assets/app.js
# --------------------------------------------------------------------------

ASSETS = Path(__file__).resolve().parent / "assets"


def page(title: str, body: str, script: bool = False, csrf: str = "") -> web.Response:
    js = '<script src="/app.js" defer></script>' if script else ""
    meta = f'<meta name="csrf" content="{html.escape(csrf)}">' if csrf else ""
    return web.Response(text=f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>{meta}
<link rel="icon" href="/logo.svg" type="image/svg+xml"><link rel="stylesheet" href="/app.css">{js}</head>
<body>{body}</body></html>""", content_type="text/html")


def e(s) -> str:
    return html.escape(str(s))


def brand(title: str, sub: str = "") -> str:
    return (f'<div class="auth-brand"><img src="/logo.svg" alt="" width="48" height="48">'
            f'<div><h1>{e(title)}</h1>{f"<p class=muted>{e(sub)}</p>" if sub else ""}</div></div>')


def setup_page(error: str = "") -> web.Response:
    has_token = bool(bot.get_token())
    token_field = "" if has_token else """
<label for="token">Telegram bot token</label>
<input id="token" name="token" type="password" autocomplete="off" required placeholder="123456789:AA...">
<p class="hint">Create a bot with @BotFather in Telegram and paste its token.</p>"""
    return page("Set up Mirage", f"""<main class="auth">{brand("Set up Mirage", "First run. After this, the page asks for your password.")}
<form class="card" method="post" action="/setup">
{f'<p class="alert err">{e(error)}</p>' if error else ''}
<label for="code">Setup code</label>
<input id="code" name="code" required autocomplete="off" placeholder="8 characters">
<p class="hint">Printed in the server log or terminal where Mirage is running. It stops strangers from setting up your bot.</p>
{token_field}
<label for="pw">Dashboard password</label>
<input id="pw" name="password" type="password" minlength="10" required autocomplete="new-password">
<label for="pw2">Password again</label>
<input id="pw2" name="password2" type="password" minlength="10" required autocomplete="new-password">
<button class="btn primary wide" type="submit">Save and start</button>
</form></main>""")


def login_page(error: str = "") -> web.Response:
    return page("Sign in · Mirage", f"""<main class="auth">{brand("Mirage", "Sign in to your dashboard")}
<form class="card" method="post" action="/login">
{f'<p class="alert err">{e(error)}</p>' if error else ''}
<label for="pw">Password</label><input id="pw" name="password" type="password" required autofocus
autocomplete="current-password"><button class="btn primary wide" type="submit">Sign in</button></form></main>""")


def app_page(req: web.Request) -> web.Response:
    sid = session_id(req)
    return page("Mirage", '<div id="app" class="boot"><p class="muted">Loading…</p></div>'
                          '<noscript><p class="card">The dashboard needs JavaScript.</p></noscript>',
                script=True, csrf=SESSIONS[sid]["csrf"])


# --------------------------------------------------------------------------
# Handlers
# --------------------------------------------------------------------------

async def h_index(req):
    if not panel_ready():
        return setup_page()
    return app_page(req) if logged_in(req) else login_page()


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


async def h_logout(req):
    if not same_origin(req):
        raise web.HTTPForbidden(text="Cross-site request blocked")
    SESSIONS.pop(req.cookies.get("mm_session", ""), None)
    resp = web.HTTPFound("/")
    resp.del_cookie("mm_session", path="/")
    raise resp


async def h_status(req):
    """Small status for scripts and older pages (signed in only)."""
    if not logged_in(req):
        raise web.HTTPUnauthorized()
    import dashboard
    c = dashboard.campaign_json()
    ok, bad = bot.log_stats()
    return web.json_response({"bot": {"mode": RUNNER.mode, "username": RUNNER.username},
                              "campaign": {**c, "state_label": c["label"]}, "totals": {"sent": ok, "failed": bad}})


async def h_log(req):
    if not logged_in(req):
        raise web.HTTPFound("/")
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


def static(name: str, ctype: str, cache: bool = False):
    async def handler(req):
        p = ASSETS / name
        if not p.exists():
            raise web.HTTPNotFound()
        headers = {"Cache-Control": "public, max-age=86400"} if cache else {"Cache-Control": "no-cache"}
        return web.Response(body=p.read_bytes(), content_type=ctype, headers=headers)
    return handler


async def h_font(req):
    name = req.match_info["name"]
    if not (name.startswith("inter-latin-") and name.endswith(".woff2") and "/" not in name and ".." not in name):
        raise web.HTTPNotFound()
    p = ASSETS / "fonts" / name
    if not p.exists():
        raise web.HTTPNotFound()
    return web.Response(body=p.read_bytes(), content_type="font/woff2",
                        headers={"Cache-Control": "public, max-age=2592000"})


def make_app() -> web.Application:
    import dashboard
    app = web.Application(middlewares=[security_headers], client_max_size=dashboard.MAX_UPLOAD + 1024 * 1024)
    app.add_routes([
        web.get("/", h_index), web.post("/setup", h_setup), web.post("/login", h_login),
        web.post("/logout", h_logout), web.get("/api/status", h_status), web.get("/log.csv", h_log),
        web.post("/tg/{path}", h_webhook), web.get("/health", h_health),
        web.get("/app.css", static("app.css", "text/css")), web.get("/app.js", static("app.js", "application/javascript")),
        web.get("/logo.svg", static("logo.svg", "image/svg+xml", cache=True)),
        web.get("/fonts/{name}", h_font),
    ])
    app.add_routes(dashboard.routes(api_guard))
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
