"""
Render environment sync: writes Mirage's settings into the Render service's environment variables,
so they survive restarts on Render's free plan even without the Telegram backup.

Render gives every service its own ID in RENDER_SERVICE_ID. You add a Render API key once in the
dashboard (Render > Account settings > API keys); it is stored encrypted. With auto-sync on,
ALLOWED_USER_IDS is updated by itself whenever someone pairs or an owner is removed.

Values are written with Render's API:  PUT /v1/services/{serviceId}/env-vars/{key}  {"value": ...}
Render uses new values from the next deploy or restart; Mirage keeps working with them right away.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import ssl
import urllib.error
import urllib.request

import bot

log = logging.getLogger("mirage.render")
API = "https://api.render.com/v1"
STATE = {"last": "", "results": {}}


def service_id() -> str:
    return os.environ.get("RENDER_SERVICE_ID", "").strip() or bot.CONFIG.get("render_service_id", "")


def api_key() -> str:
    return bot.STORE.secrets.get("render_api_key", "")


def available() -> bool:
    return bool(service_id() and api_key())


def auto() -> bool:
    return bool(bot.CONFIG.get("render_auto_sync", True))


def _put(key: str, value: str) -> str | None:
    """Set one environment variable. Returns None on success, else the reason."""
    req = urllib.request.Request(
        f"{API}/services/{service_id()}/env-vars/{key}", method="PUT",
        data=json.dumps({"value": value}).encode(),
        headers={"Authorization": f"Bearer {api_key()}", "Accept": "application/json",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20, context=ssl.create_default_context()):
            return None
    except urllib.error.HTTPError as ex:
        if ex.code in (401, 403):
            return "Render refused the API key"
        if ex.code == 404:
            return "Render couldn't find this service (check the service ID)"
        return f"Render error {ex.code}"
    except Exception as ex:
        return f"{type(ex).__name__}: {ex}"


def check_key(key: str, sid: str) -> str | None:
    """Return None if the key can read this service, else a reason."""
    req = urllib.request.Request(f"{API}/services/{sid}", headers={"Authorization": f"Bearer {key}",
                                                                   "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20, context=ssl.create_default_context()):
            return None
    except urllib.error.HTTPError as ex:
        return {401: "Render refused that API key", 403: "That API key can't open this service",
                404: "No Render service with that ID"}.get(ex.code, f"Render error {ex.code}")
    except Exception as ex:
        return f"{type(ex).__name__}: {ex}"


def values() -> dict[str, str]:
    """Everything worth keeping in Render's environment, from Mirage's current settings."""
    v: dict[str, str] = {}
    owners = sorted(bot.owners())
    if owners:
        v["ALLOWED_USER_IDS"] = ",".join(str(o) for o in owners)
    if bot.CONFIG.get("token"):
        v["TELEGRAM_BOT_TOKEN"] = bot.CONFIG["token"]
    acc = bot.STORE.active
    if acc and not acc.get("env"):
        if acc.get("from_name"):
            v["FROM_NAME"] = acc["from_name"]
        if acc["kind"] == "gmail":
            g = json.loads(bot.STORE.secrets.get(acc["id"], "{}"))
            v.update(GOOGLE_CLIENT_ID=g.get("client_id", ""), GOOGLE_CLIENT_SECRET=g.get("client_secret", ""),
                     GOOGLE_REFRESH_TOKEN=g.get("refresh_token", ""), FROM_EMAIL=acc.get("from_email", ""))
        elif acc["kind"] == "api":
            v["BREVO_API_KEY" if acc["api"] == "brevo" else "SENDGRID_API_KEY"] = bot.STORE.secrets.get(acc["id"], "")
            v["FROM_EMAIL"] = acc.get("from_email", "")
    return {k: val for k, val in v.items() if val}


def push(keys: list[str] | None = None) -> dict[str, str]:
    """Write the chosen keys (default: all) to Render. Returns {key: "ok" or reason}."""
    if not available():
        return {}
    vals = values()
    out = {}
    for k in (keys or list(vals)):
        if k in vals:
            err = _put(k, vals[k])
            out[k] = "ok" if not err else err
            if err and "refused" in err:
                break
    STATE["results"] = out
    from datetime import datetime
    STATE["last"] = datetime.now().strftime("%d %b %H:%M")
    log.info("Render sync: %s", out)
    return out


def push_soon(keys: list[str] | None = None):
    """Fire-and-forget push from async code, when auto-sync is on."""
    if not (available() and auto()):
        return
    try:
        asyncio.get_running_loop().create_task(asyncio.to_thread(push, keys))
    except RuntimeError:
        pass
