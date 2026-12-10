#!/usr/bin/env python3
"""
Mirage - interactive app.

    python app.py

Logs you in (once - the password is kept in your system's secure credential
store), lets you paste contacts or pick a file, previews every email, sends a
test to yourself, then sends to everyone with live progress.
"""

from __future__ import annotations

import json
import logging
import os
import random
import smtplib
import ssl
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import questionary
    from questionary import Choice, Style
    from rich.console import Console, Group
    from rich.live import Live
    from rich.panel import Panel
    from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
    from rich.table import Table
    from rich.text import Text
except ImportError:
    sys.exit("Missing libraries. Run:  pip install -r requirements.txt")

import mirage as mm

APP = "mirage"
HERE = Path(__file__).resolve().parent
CONFIG_DIR = Path.home() / ".mirage"
CONFIG = CONFIG_DIR / "config.json"
# Shared with the Telegram bot: same log, same template
DATA = Path(os.environ.get("DATA_DIR", HERE / "data"))
DATA.mkdir(parents=True, exist_ok=True)
LOG = DATA / "sent_log.csv"
DEFAULT_TEMPLATE = DATA / "template.txt"
if not LOG.exists() and (HERE / "sent_log.csv").exists():      # older versions kept it next to app.py
    (HERE / "sent_log.csv").replace(LOG)
if not DEFAULT_TEMPLATE.exists() and (HERE / "template.txt").exists():
    DEFAULT_TEMPLATE.write_text((HERE / "template.txt").read_text(encoding="utf-8"), encoding="utf-8")
PORT = int(os.environ.get("PORT", "8080"))

console = Console()
STYLE = Style([
    ("qmark", "fg:#2f6fde bold"), ("question", "bold"), ("answer", "fg:#2f6fde bold"),
    ("pointer", "fg:#2f6fde bold"), ("highlighted", "fg:#2f6fde bold"), ("selected", "fg:#2f6fde"),
    ("instruction", "fg:#888888"),
])

PROVIDERS = {
    "Gmail": ("smtp.gmail.com", 587, "Use an App Password: myaccount.google.com/apppasswords (needs 2-Step Verification)"),
    "Outlook / Hotmail": ("smtp.office365.com", 587, "Use your password, or an app password if 2-step sign-in is on"),
    "Zoho Mail (India)": ("smtp.zoho.in", 465, "Use an app-specific password from Zoho account security"),
    "Zoho Mail (global)": ("smtp.zoho.com", 465, "Use an app-specific password from Zoho account security"),
}


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def ask(q):
    """Run a questionary prompt; Ctrl+C anywhere returns to the main menu."""
    ans = q.ask()
    if ans is None:
        raise KeyboardInterrupt
    return ans


def header(subtitle: str = ""):
    console.clear()
    console.print(Panel.fit(
        Text.assemble(("Mirage", "bold"), ("  ·  personalised email, one at a time", "dim")),
        border_style="blue"))
    if TG.running:
        console.print(TG.status_line() + "\n")
    if subtitle:
        console.print(f"[bold]{subtitle}[/]\n")


def pause():
    try:
        questionary.press_any_key_to_continue("Press any key to go back...", style=STYLE).ask()
    except KeyboardInterrupt:
        pass


# --------------------------------------------------------------------------
# Accounts
#   Settings for every saved account live in ~/.mirage/config.json.
#   Passwords, API keys and Google tokens live in the OS credential store
#   (Windows Credential Manager / macOS Keychain), never in a file.
# --------------------------------------------------------------------------

APP_PASSWORD_SERVICES = {
    "Gmail": ("smtp.gmail.com", 587,
              "Create an App Password at https://myaccount.google.com/apppasswords (2-Step Verification must be on)."),
    "Outlook / Hotmail / Live": ("smtp-mail.outlook.com", 587,
                                 "Use your password, or an app password from account.live.com/proofs/AppPassword "
                                 "if 2-step sign-in is on. Some Microsoft accounts have SMTP sign-in turned off."),
    "Yahoo Mail": ("smtp.mail.yahoo.com", 465,
                   "Create an app password under Yahoo Account Security > Generate app password."),
    "iCloud Mail": ("smtp.mail.me.com", 587,
                    "Create an app-specific password at appleid.apple.com > Sign-In and Security."),
    "Zoho Mail (India)": ("smtp.zoho.in", 465, "Create an app-specific password in Zoho Accounts > Security."),
    "Zoho Mail (global)": ("smtp.zoho.com", 465, "Create an app-specific password in Zoho Accounts > Security."),
}

# Sending services: you log in with an API key, and send from an address you verified with them.
API_KEY_SERVICES = {
    "Brevo (free 300/day)": ("smtp-relay.brevo.com", 587, None,
                             "Brevo > SMTP & API > SMTP tab: copy the SMTP login and generate an SMTP key."),
    "SendGrid": ("smtp.sendgrid.net", 587, "apikey",
                 "SendGrid > Settings > API Keys: create a key with Mail Send access."),
    "Mailgun": ("smtp.mailgun.org", 587, None,
                "Mailgun > Sending > Domain settings > SMTP credentials."),
    "Amazon SES (Mumbai)": ("email-smtp.ap-south-1.amazonaws.com", 587, None,
                            "SES console > SMTP settings > Create SMTP credentials."),
}

GOOGLE_SCOPES = ["https://mail.google.com/", "openid", "https://www.googleapis.com/auth/userinfo.email"]
METHOD_LABEL = {"password": "App password", "apikey": "API key (SMTP)", "httpapi": "API key (HTTPS)",
                "google": "Google sign-in", "gmailapi": "Google sign-in (Gmail API)", "env": ".env file"}


def _keyring():
    try:
        import keyring
        keyring.get_keyring()
        return keyring
    except Exception:
        return None


class Account:
    """One saved account. `secret` is a password, an API key, or Google token JSON."""

    def __init__(self, data: dict):
        self.data = data
        self.secret: str | None = None

    id = property(lambda s: s.data["id"])
    user = property(lambda s: s.data["user"])
    method = property(lambda s: s.data["method"])

    @property
    def label(self) -> str:
        return f"{self.data.get('from_email') or self.user}  ·  {self.data.get('provider', '')} · {METHOD_LABEL[self.method]}"

    def smtp_cfg(self) -> dict:
        d = self.data
        return {"host": d["host"], "port": int(d["port"]), "user": d["user"], "password": self.secret or "",
                "from_name": d.get("from_name", ""), "from_email": d.get("from_email") or d["user"],
                "reply_to": d.get("reply_to", "")}

    def sender(self) -> mm.Sender:
        if self.method == "google":
            return GoogleSender(self)
        if self.method == "gmailapi":
            g = json.loads(self.secret or "{}")
            c = self.smtp_cfg()
            return mm.GmailApiSender(g.get("refresh_token", ""), g.get("client_id", ""), g.get("client_secret", ""),
                                     c["from_email"], c["from_name"], c["reply_to"])
        if self.method == "httpapi":
            c = self.smtp_cfg()
            return mm.HttpApiSender(self.data["api"], self.secret or "", c["from_email"], c["from_name"], c["reply_to"])
        return mm.Sender(self.smtp_cfg())


class GoogleSender(mm.Sender):
    """SMTP with XOAUTH2: signs in with a fresh Google access token instead of a password."""

    def __init__(self, acc: Account):
        super().__init__(acc.smtp_cfg())
        self.acc = acc

    def access_token(self) -> str:
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request
        info = json.loads(self.acc.secret)
        creds = Credentials(None, refresh_token=info["refresh_token"], client_id=info["client_id"],
                            client_secret=info["client_secret"], token_uri=info["token_uri"], scopes=GOOGLE_SCOPES)
        try:
            creds.refresh(Request())
        except Exception as ex:
            raise smtplib.SMTPAuthenticationError(535, f"Google sign-in expired or was revoked ({ex})".encode())
        return creds.token

    def connect(self):
        import base64
        token = self.access_token()
        self.conn = smtplib.SMTP("smtp.gmail.com", 587, timeout=30)
        self.conn.ehlo()
        self.conn.starttls(context=ssl.create_default_context())
        self.conn.ehlo()
        auth = base64.b64encode(f"user={self.acc.user}\1auth=Bearer {token}\1\1".encode()).decode()
        code, resp = self.conn.docmd("AUTH", "XOAUTH2 " + auth)
        if code != 235:
            raise smtplib.SMTPAuthenticationError(code, resp)


class Accounts:
    def __init__(self):
        self.items: list[Account] = []
        self.active_id: str | None = None
        self.kr = _keyring()
        self.load()

    # ---- storage ----
    def load(self):
        if CONFIG.exists():
            try:
                raw = json.loads(CONFIG.read_text(encoding="utf-8"))
                if "user" in raw and "accounts" not in raw:  # older single-account file
                    raw = {"accounts": [dict(raw, id=raw["user"], method="password", provider="Custom SMTP")],
                           "active": raw["user"]}
                self.items = [Account(a) for a in raw.get("accounts", [])]
                self.active_id = raw.get("active")
                self.delay = float(raw.get("delay", 45))
            except Exception:
                self.items, self.delay = [], 45.0
        else:
            self.delay = 45.0
        for a in self.items:
            a.secret = self._get(a.id)
        # A .env file shows up as an extra account
        mm.load_env(HERE / ".env")
        if os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASSWORD") and not self.get("env"):
            a = Account({"id": "env", "method": "env", "provider": ".env",
                         "host": os.environ.get("SMTP_HOST", ""), "port": int(os.environ.get("SMTP_PORT", "587")),
                         "user": os.environ["SMTP_USER"], "from_name": os.environ.get("FROM_NAME", ""),
                         "from_email": os.environ.get("FROM_EMAIL", ""), "reply_to": os.environ.get("REPLY_TO", "")})
            a.secret = os.environ["SMTP_PASSWORD"]
            self.items.append(a)

    def save(self):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        data = {"accounts": [a.data for a in self.items if a.method != "env"],
                "active": self.active_id, "delay": self.delay}
        CONFIG.write_text(json.dumps(data, indent=2), encoding="utf-8")
        try:
            os.chmod(CONFIG, 0o600)
        except Exception:
            pass

    def _get(self, key):
        try:
            return self.kr.get_password(APP, key) if self.kr else None
        except Exception:
            return None

    def _set(self, key, value) -> bool:
        try:
            if self.kr:
                self.kr.set_password(APP, key, value)
                return True
        except Exception:
            pass
        return False

    def _del(self, key):
        try:
            if self.kr:
                self.kr.delete_password(APP, key)
        except Exception:
            pass

    # ---- queries ----
    def get(self, aid):
        return next((a for a in self.items if a.id == aid), None)

    @property
    def active(self) -> Account | None:
        a = self.get(self.active_id)
        return a if a and a.secret else None

    def add(self, acc: Account) -> bool:
        self.items = [a for a in self.items if a.id != acc.id] + [acc]
        self.active_id = acc.id
        stored = self._set(acc.id, acc.secret)
        self.save()
        return stored

    def remove(self, acc: Account):
        self._del(acc.id)
        self.items = [a for a in self.items if a.id != acc.id]
        if self.active_id == acc.id:
            self.active_id = None
        self.save()


def check_login(acc: Account) -> str | None:
    """None if the account can sign in, else a readable reason."""
    s = acc.sender()
    try:
        s.connect()
        return None
    except smtplib.SMTPAuthenticationError as ex:
        msg = ex.smtp_error.decode(errors="replace") if isinstance(ex.smtp_error, bytes) else str(ex.smtp_error)
        if "expired" in msg or "revoked" in msg:
            return msg
        return "Wrong login. Most services need an app password or SMTP key, not your normal password."
    except smtplib.SMTPServerDisconnected:
        return "The server closed the connection while signing in. Usually this means a wrong password."
    except ImportError:
        return "Google sign-in libraries are missing. Run:  pip install google-auth-oauthlib"
    except (OSError, smtplib.SMTPException) as ex:
        return f"Couldn't reach {acc.data['host']}:{acc.data['port']} ({type(ex).__name__}: {ex})"
    finally:
        s.close()


def _ask_secret(prompt: str) -> str:
    return ask(questionary.password(prompt, style=STYLE, validate=lambda t: bool(t.strip()) or "Required")).strip()


def _try_until_ok(acc: Account, get_secret) -> bool:
    for attempt in range(3):
        acc.secret = get_secret()
        with console.status("Checking login..."):
            err = check_login(acc)
        if not err:
            return True
        console.print(f"[red]✗ {err}[/]")
        if attempt == 2 or not ask(questionary.confirm("Try again?", default=True, style=STYLE)):
            return False
    return False


def login_app_password() -> Account | None:
    provider = ask(questionary.select("Which email service?", style=STYLE,
                                      choices=list(APP_PASSWORD_SERVICES) + ["Other (custom SMTP server)"]))
    if provider in APP_PASSWORD_SERVICES:
        host, port, hint = APP_PASSWORD_SERVICES[provider]
    else:
        provider = "Custom SMTP"
        host = ask(questionary.text("SMTP server (e.g. smtp.example.com):", style=STYLE,
                                    validate=lambda t: bool(t.strip()) or "Required")).strip()
        p = ask(questionary.select("Port:", choices=["587 (STARTTLS)", "465 (SSL)", "Other"], style=STYLE))
        if p == "Other":
            p = ask(questionary.text("Port number:", style=STYLE,
                                     validate=lambda t: (t.isdigit() and 0 < int(t) < 65536) or "1-65535"))
        port = int(p.split()[0])
        hint = "Use the password or app password your provider gives for SMTP."
    user = ask(questionary.text("Your email address:", style=STYLE,
                                validate=lambda t: bool(mm.clean_email(t)) or "Enter a valid email")).strip().lower()
    console.print(f"[dim]{hint}[/]")
    acc = Account({"id": f"pw:{user}", "method": "password", "provider": provider,
                   "host": host, "port": port, "user": user, "from_email": user})
    ok = _try_until_ok(acc, lambda: _ask_secret("App password:").replace(" ", ""))
    return acc if ok else None


def login_api_key() -> Account | None:
    provider = ask(questionary.select("Which sending service?", choices=list(API_KEY_SERVICES), style=STYLE))
    host, port, fixed_user, hint = API_KEY_SERVICES[provider]
    console.print(f"[dim]{hint}[/]")
    login = fixed_user or ask(questionary.text("SMTP login (username):", style=STYLE,
                                               validate=lambda t: bool(t.strip()) or "Required")).strip()
    from_email = ask(questionary.text("Send from (an address you verified with them):", style=STYLE,
                                      validate=lambda t: bool(mm.clean_email(t)) or "Enter a valid email")).strip().lower()
    acc = Account({"id": f"key:{provider}:{from_email}", "method": "apikey", "provider": provider.split(" (")[0],
                   "host": host, "port": port, "user": login, "from_email": from_email})
    ok = _try_until_ok(acc, lambda: _ask_secret("API key / SMTP key:"))
    return acc if ok else None


def login_google() -> Account | None:
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        console.print("[yellow]Google sign-in needs one more library. Run this, then try again:[/]\n"
                      "  pip install google-auth-oauthlib")
        pause()
        return None
    console.print(Panel(
        "Sign in with Google in your browser: no password or app password needed.\n\n"
        "Google needs a one-time 'OAuth client' file from you (about 5 minutes, free):\n"
        " 1. console.cloud.google.com > create a project\n"
        " 2. APIs & Services > OAuth consent screen > External > add yourself under Test users\n"
        " 3. Credentials > Create credentials > OAuth client ID > Desktop app\n"
        " 4. Download the JSON file\n\n"
        "[dim]While the app is in 'Testing', Google asks you to sign in again every 7 days.[/]",
        title="Sign in with Google", border_style="blue"))
    if not ask(questionary.confirm("Got the JSON file?", default=True, style=STYLE)):
        return None
    files = pick_file_dialog(title="Choose the client_secret JSON file", json_only=True)
    if not files:
        return None
    try:
        flow = InstalledAppFlow.from_client_secrets_file(str(files[0]), scopes=GOOGLE_SCOPES)
        console.print("Opening your browser. Finish signing in there...")
        creds = flow.run_local_server(port=0, prompt="consent", access_type="offline",
                                      authorization_prompt_message="",
                                      success_message="Signed in. You can close this tab and go back to Mirage.")
    except Exception as ex:
        console.print(f"[red]✗ Google sign-in didn't finish: {ex}[/]")
        pause()
        return None
    import base64
    payload = creds.id_token.split(".")[1] if getattr(creds, "id_token", None) else ""
    email = ""
    if payload:
        email = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("email", "")
    email = email or ask(questionary.text("Which Gmail address did you sign in with?", style=STYLE,
                                          validate=lambda t: bool(mm.clean_email(t)) or "Enter a valid email"))
    if not creds.refresh_token:
        console.print("[red]✗ Google didn't return a refresh token. Remove the app at "
                      "myaccount.google.com/permissions and try again.[/]")
        pause()
        return None
    acc = Account({"id": f"google:{email}", "method": "google", "provider": "Gmail",
                   "host": "smtp.gmail.com", "port": 587, "user": email.lower(), "from_email": email.lower()})
    acc.secret = json.dumps({"refresh_token": creds.refresh_token, "client_id": creds.client_id,
                             "client_secret": creds.client_secret, "token_uri": creds.token_uri})
    with console.status("Checking Gmail access..."):
        err = check_login(acc)
    if err:
        console.print(f"[red]✗ {err}[/]")
        pause()
        return None
    return acc


def login_http_api() -> Account | None:
    console.print(Panel(
        "Sends over HTTPS (port 443) instead of SMTP, so it works even where SMTP ports are blocked, "
        "such as Render's free plan. Brevo's free plan allows 300 emails a day.", border_style="blue"))
    api = ask(questionary.select("Which service?", style=STYLE, choices=[
        Choice("Brevo   (API key from Brevo > SMTP & API > API Keys)", "brevo"),
        Choice("SendGrid   (API key with Mail Send access)", "sendgrid")]))
    from_email = ask(questionary.text("Send from (an address you verified with them):", style=STYLE,
                                      validate=lambda t: bool(mm.clean_email(t)) or "Enter a valid email")).strip().lower()
    acc = Account({"id": f"http:{api}:{from_email}", "method": "httpapi", "api": api,
                   "provider": api.title(), "host": f"api.{api}.com", "port": 443,
                   "user": from_email, "from_email": from_email})
    ok = _try_until_ok(acc, lambda: _ask_secret("API key:"))
    return acc if ok else None


def add_account_flow(accs: Accounts) -> bool:
    header("Add an email account")
    method = ask(questionary.select("How do you want to sign in?", style=STYLE, choices=[
        Choice("🔑  Email + app password   (Gmail, Outlook, Yahoo, iCloud, Zoho, any SMTP)", "password"),
        Choice("🌐  Sign in with Google in the browser   (OAuth, no app password)", "google"),
        Choice("📨  Sending service + SMTP key   (Brevo, SendGrid, Mailgun, Amazon SES)", "apikey"),
        Choice("☁️   Sending service over HTTPS   (Brevo / SendGrid API, works where SMTP is blocked)", "httpapi"),
        Choice("↩   Back", "back"),
    ]))
    if method == "back":
        return False
    acc = {"password": login_app_password, "apikey": login_api_key, "httpapi": login_http_api,
           "google": login_google}[method]()
    if not acc:
        return False
    acc.data["from_name"] = ask(questionary.text("Name shown to recipients:", default="Aditya Wagh",
                                                 style=STYLE)).strip()
    if accs.add(acc):
        console.print("[green]✓ Signed in and saved securely. You won't be asked again on this computer.[/]")
    else:
        console.print("[yellow]✓ Signed in for this session only: no secure credential store is available, "
                      "so the secret was not saved.[/]")
    time.sleep(1.3)
    return True


def accounts_menu(accs: Accounts):
    while True:
        header("Accounts")
        choices = [Choice(("● " if a.id == accs.active_id else "  ") + a.label
                          + ("" if a.secret else "   [needs sign-in]"), a) for a in accs.items]
        choices += [Choice("＋ Add another account", "add"), Choice("↩  Back", "back")]
        pick = ask(questionary.select("Choose an account:", choices=choices, style=STYLE))
        if pick == "back":
            return
        if pick == "add":
            add_account_flow(accs)
            continue
        act = ask(questionary.select(pick.label, style=STYLE, choices=[
            Choice("Use this account", "use"), Choice("Sign out and forget it", "remove"), Choice("↩  Back", "back")]))
        if act == "use":
            if not pick.secret:
                console.print("[yellow]This account needs signing in again.[/]")
                accs.remove(pick)
                add_account_flow(accs)
            else:
                accs.active_id = pick.id
                accs.save()
                return
        elif act == "remove":
            if pick.method == "env":
                console.print("[yellow]This one comes from the .env file. Edit or delete .env to remove it.[/]")
                pause()
            elif ask(questionary.confirm(f"Forget {pick.label}?", default=False, style=STYLE)):
                accs.remove(pick)


# --------------------------------------------------------------------------
# Getting contacts: paste them, or pick a file
# --------------------------------------------------------------------------

def pick_file_dialog(title: str = "Choose your contact file(s)", json_only: bool = False) -> list[Path]:
    """Native file chooser; falls back to typing a path."""
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        exts = " ".join(f"*{e}" for e in sorted(mm.READERS))
        types = [("JSON file", "*.json")] if json_only else [("Contact files", exts), ("All files", "*.*")]
        files = filedialog.askopenfilenames(title=title, filetypes=types)
        root.destroy()
        return [Path(f) for f in files]
    except Exception:
        console.print("[yellow]No file window available here, type the path instead.[/]")
        raw = ask(questionary.path("File path (Tab completes):", style=STYLE,
                                   validate=lambda t: Path(t.strip().strip('"')).is_file() or "File not found"))
        if not raw.strip():
            return []
        return [Path(raw.strip().strip('"'))]


def paste_contacts() -> list[mm.Record]:
    console.print(
        "Paste or type your contacts, one per line. Any of these work:\n"
        "  [cyan]info@ambak.com[/]\n"
        "  [cyan]Ambak, info@ambak.com[/]\n"
        "  [cyan]Ambak, info@ambak.com, https://ambak.com[/]\n"
        "or paste any text with emails in it. When you're done, type [bold]done[/] on its own line.\n")
    lines = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if line.strip().lower() == "done":
            break
        lines.append(line)

    recs: dict[str, mm.Record] = {}
    for line in lines:
        emails = mm.find_emails(line)
        if not emails:
            continue
        parts = [p.strip() for p in line.replace("\t", ",").split(",") if p.strip()]
        fields = {}
        others = [p for p in parts if not mm.find_emails(p)]
        sites = [p for p in others if p.lower().startswith(("http://", "https://", "www."))]
        names = [p for p in others if p not in sites]
        if names and len(names[0]) <= 80:
            fields["Company"] = names[0]
        if sites:
            fields["Website"] = sites[0] if sites[0].startswith("http") else "https://" + sites[0]
        for e in emails:
            if e not in recs:
                recs[e] = mm.Record(e, fields, "pasted")
    return list(recs.values())


def get_contacts() -> list[mm.Record]:
    header("Step 1 of 4 · Contacts")
    how = ask(questionary.select("How do you want to add contacts?", style=STYLE, choices=[
        Choice("📁  Choose a file  (Excel, CSV, Word, PDF, text, HTML)", "file"),
        Choice("✍️   Paste or type them here", "paste"),
    ]))
    if how == "file":
        files = pick_file_dialog()
        if not files:
            console.print("[yellow]No file chosen.[/]")
            time.sleep(1)
            return []
        bad = [f.name for f in files if f.suffix.lower() not in mm.READERS]
        if bad:
            console.print(f"[red]Can't read: {', '.join(bad)}[/]")
            time.sleep(2)
            return []
        with console.status(f"Reading {', '.join(f.name for f in files)}..."):
            recs = mm.load_records(files)
    else:
        recs = paste_contacts()
    return recs


def review_contacts(recs: list[mm.Record]) -> list[mm.Record]:
    sent = mm.already_sent(LOG)
    header("Step 2 of 4 · Review contacts")
    t = Table(show_lines=False, header_style="bold", expand=False)
    t.add_column("#", justify="right", style="dim")
    t.add_column("Email")
    t.add_column("Company")
    t.add_column("Found in", style="dim")
    t.add_column("Note")
    for i, r in enumerate(recs, 1):
        note = "[yellow]already sent[/]" if r.email in sent else ""
        t.add_row(str(i), r.email, r.lookup().get("company", ""), r.source[:38], note)
    console.print(t)
    fresh = [r for r in recs if r.email not in sent]
    console.print(f"\n[bold]{len(recs)}[/] found · [bold]{len(fresh)}[/] not emailed yet")
    if not fresh:
        return []
    keep = ask(questionary.select("Who should get the email?", style=STYLE, choices=[
        Choice(f"Everyone not emailed yet ({len(fresh)})", "all"),
        Choice("Let me tick them one by one", "pick"),
    ]))
    if keep == "pick":
        chosen = ask(questionary.checkbox(
            "Space to tick/untick, Enter to confirm:", style=STYLE,
            choices=[Choice(f"{r.email}  ·  {r.lookup().get('company', '')}", r, checked=True) for r in fresh],
            validate=lambda c: len(c) > 0 or "Pick at least one"))
        return chosen
    return fresh


# --------------------------------------------------------------------------
# Template
# --------------------------------------------------------------------------

def get_template() -> tuple[str, str] | None:
    header("Step 3 of 4 · Email")
    choices = []
    if DEFAULT_TEMPLATE.exists():
        s, _ = mm.load_template(DEFAULT_TEMPLATE)
        choices.append(Choice(f"Use template.txt  (“{s[:50]}”)", "default"))
    choices += [Choice("Choose another template file", "file"), Choice("Write it here", "write")]
    how = ask(questionary.select("Which email?", choices=choices, style=STYLE))
    if how == "default":
        return mm.load_template(DEFAULT_TEMPLATE)
    if how == "file":
        files = pick_file_dialog()
        if not files:
            return None
        return mm.load_template(files[0])
    subject = ask(questionary.text("Subject:", style=STYLE, validate=lambda t: bool(t.strip()) or "Required"))
    console.print("Type or paste the body. {Company}, {Website} and {email} are filled in for each person. "
                  "Type [bold]done[/] on its own line to finish.\n")
    lines = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if line.strip().lower() == "done":
            break
        lines.append(line)
    body = "\n".join(lines).strip("\n")
    if ask(questionary.confirm("Save this as template.txt for next time?", default=False, style=STYLE)):
        DEFAULT_TEMPLATE.write_text(f"Subject: {subject}\n\n{body}\n", encoding="utf-8")
    return subject, body


def build_jobs(recs, subj_t, body_t):
    jobs, skipped = [], []
    for r in recs:
        vals = r.lookup()
        subj, m1 = mm.render(subj_t, vals)
        body, m2 = mm.render(body_t, vals)
        missing = sorted(set(m1 + m2))
        if missing:
            skipped.append((r, missing))
        else:
            jobs.append((r, mm.one_line(subj), body))
    return jobs, skipped


def preview(jobs, skipped) -> bool:
    i = 0
    while True:
        header("Step 4 of 4 · Preview")
        if skipped:
            console.print(f"[yellow]{len(skipped)} contact(s) skipped, a placeholder had no value: "
                          + ", ".join(f"{r.email} ({', '.join(m)})" for r, m in skipped[:5]) + "[/]\n")
        r, subj, body = jobs[i]
        console.print(Panel(Text(body), title=f"[bold]{subj}[/]",
                            subtitle=f"To: {r.email}  ·  {i + 1} of {len(jobs)}", border_style="blue"))
        choice = ask(questionary.select("", style=STYLE, choices=[
            Choice("✓  Looks good, continue", "ok"),
            Choice("→  Next email", "next", disabled=None if i < len(jobs) - 1 else "last one"),
            Choice("←  Previous email", "prev", disabled=None if i > 0 else "first one"),
            Choice("✗  Cancel", "cancel"),
        ]))
        if choice == "ok":
            return True
        if choice == "cancel":
            return False
        i += 1 if choice == "next" else -1


# --------------------------------------------------------------------------
# Sending with live status
# --------------------------------------------------------------------------

def send_test(acc: Account, jobs, attachments):
    to = ask(questionary.text("Send the test to:", default=acc.user, style=STYLE,
                              validate=lambda t: bool(mm.clean_email(t)) or "Enter a valid email"))
    cfg = acc.smtp_cfg()
    r, subj, body = jobs[0]
    s = acc.sender()
    try:
        with console.status(f"Sending test to {to}..."):
            s.send(mm.build_message(cfg, mm.clean_email(to), "[TEST] " + subj, body, attachments))
        console.print(f"[green]✓ Test sent to {to}. Check the inbox and the spam folder.[/]")
    except Exception as ex:
        console.print(f"[red]✗ Test failed: {type(ex).__name__}: {ex}[/]")
    finally:
        s.close()


def run_campaign(acc: Account, jobs, attachments, delay: float):
    cfg = acc.smtp_cfg()
    status = {r.email: ("waiting", "") for r, _, _ in jobs}
    progress = Progress(TextColumn("[bold]Sending"), BarColumn(bar_width=None), MofNCompleteColumn(),
                        TextColumn("·"), TimeElapsedColumn(), expand=True)
    task = progress.add_task("send", total=len(jobs))
    state = {"note": "Connecting...", "ok": 0, "fail": 0}

    def view():
        t = Table(expand=True, header_style="bold", show_edge=False)
        t.add_column("Email")
        t.add_column("Company")
        t.add_column("Status", width=12)
        t.add_column("Detail", style="dim", overflow="fold")
        icons = {"waiting": "[dim]· waiting[/]", "sending": "[blue]↻ sending[/]",
                 "sent": "[green]✓ sent[/]", "failed": "[red]✗ failed[/]", "stopped": "[yellow]■ not sent[/]"}
        # keep the table short: show around the current position
        rows = list(status.items())
        cur = next((k for k, (s, _) in enumerate(rows) if s in ("sending", "waiting")), len(rows))
        start = max(0, min(cur - 6, len(rows) - 14))
        for email, (s, d) in rows[start:start + 14]:
            company = next(r.lookup().get("company", "") for r, _, _ in jobs if r.email == email)
            t.add_row(email, company, icons[s], d)
        summary = Text.assemble((f"✓ {state['ok']} sent   ", "green"), (f"✗ {state['fail']} failed   ", "red"),
                                (state["note"], "dim"))
        return Panel(Group(progress, Text(""), t, Text(""), summary),
                     title="[bold]Live status[/]", subtitle="Ctrl+C to stop safely", border_style="blue")

    sender = acc.sender()
    try:
        with Live(view(), console=console, refresh_per_second=8, transient=False) as live:
            for i, (r, subj, body) in enumerate(jobs):
                status[r.email] = ("sending", "")
                state["note"] = f"Sending to {r.email}..."
                live.update(view())
                try:
                    sender.send(mm.build_message(cfg, r.email, subj, body, attachments))
                    status[r.email] = ("sent", datetime.now().strftime("%H:%M:%S"))
                    state["ok"] += 1
                    st, det = "sent", ""
                except smtplib.SMTPAuthenticationError:
                    status[r.email] = ("failed", "login rejected")
                    state["note"] = "Login was rejected. Sign in again from the main menu."
                    live.update(view())
                    raise
                except smtplib.SMTPRecipientsRefused as ex:
                    det = f"address refused: {list(ex.recipients.values())[0]}"
                    status[r.email] = ("failed", det)
                    state["fail"] += 1
                    st = "failed"
                except Exception as ex:
                    det = f"{type(ex).__name__}: {ex}"
                    status[r.email] = ("failed", det)
                    state["fail"] += 1
                    st = "failed"
                mm.log_row(LOG, {"time": datetime.now().isoformat(timespec="seconds"), "email": r.email,
                                 "company": r.lookup().get("company", ""), "subject": subj,
                                 "status": st, "detail": det if st == "failed" else ""})
                progress.advance(task)
                if i < len(jobs) - 1:
                    wait = max(5.0, delay * random.uniform(0.7, 1.3))
                    end = time.time() + wait
                    while (left := end - time.time()) > 0:
                        state["note"] = f"Next email in {left:4.0f}s (spacing them out keeps you out of spam)"
                        live.update(view())
                        time.sleep(0.25)
            state["note"] = "Finished."
            live.update(view())
    except KeyboardInterrupt:
        for e, (s, _) in status.items():
            if s in ("waiting", "sending"):
                status[e] = ("stopped", "")
        console.print("\n[yellow]Stopped. Sent emails are logged and will be skipped next time.[/]")
    except smtplib.SMTPAuthenticationError:
        acc.secret = None
        console.print("\n[red]Your login was rejected mid-way. Sign in again from the main menu.[/]")
    finally:
        sender.close()
    console.print(f"\n[bold]Done:[/] [green]{state['ok']} sent[/], [red]{state['fail']} failed[/]. Log: {LOG.name}")
    pause()


# --------------------------------------------------------------------------
# Screens
# --------------------------------------------------------------------------

def new_campaign(accs: Accounts):
    acc = accs.active
    recs = get_contacts()
    if not recs:
        console.print("[yellow]No email addresses found.[/]")
        pause()
        return
    recs = review_contacts(recs)
    if not recs:
        console.print("[yellow]Everyone here has already been emailed.[/]")
        pause()
        return
    tmpl = get_template()
    if not tmpl:
        return
    jobs, skipped = build_jobs(recs, *tmpl)
    if not jobs:
        console.print("[red]Every contact is missing a placeholder value. Check the template's {fields}.[/]")
        pause()
        return
    if not preview(jobs, skipped):
        return

    attachments: list[Path] = []
    if ask(questionary.confirm("Attach a file?", default=False, style=STYLE)):
        attachments = [f for f in pick_file_dialog() if f.is_file()
                       and f.stat().st_size <= mm.MAX_ATTACH_MB * 1024 * 1024]

    while True:
        header("Ready")
        mins = len(jobs) * accs.delay / 60
        console.print(f"[bold]{len(jobs)}[/] email(s) from [bold]{acc.smtp_cfg()['from_email']}[/], "
                      f"about {accs.delay:.0f}s apart (~{mins:.0f} min)."
                      + (f"  Attachments: {', '.join(a.name for a in attachments)}" if attachments else ""))
        action = ask(questionary.select("What next?", style=STYLE, choices=[
            Choice("🧪  Send a test to myself first", "test"),
            Choice(f"🚀  Send to all {len(jobs)}", "send"),
            Choice("✗  Cancel", "cancel"),
        ]))
        if action == "cancel":
            return
        if action == "test":
            send_test(acc, jobs, attachments)
            pause()
            continue
        if ask(questionary.text(f"Type SEND to email {len(jobs)} people:", style=STYLE)).strip() != "SEND":
            console.print("[yellow]Not sent.[/]")
            time.sleep(1)
            continue
        run_campaign(acc, jobs, attachments, accs.delay)
        return


def show_log():
    header("Sent log")
    if not LOG.exists():
        console.print("Nothing sent yet.")
        pause()
        return
    import csv
    with LOG.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    t = Table(header_style="bold")
    for c in ("Time", "Email", "Company", "Status", "Detail"):
        t.add_column(c)
    for r in rows[-40:]:
        st = "[green]sent[/]" if r["status"] == "sent" else f"[red]{r['status']}[/]"
        t.add_row(r["time"].replace("T", " "), r["email"], r["company"], st, r["detail"][:50])
    console.print(t)
    ok = sum(r["status"] == "sent" for r in rows)
    console.print(f"\n{ok} sent, {len(rows) - ok} failed in total (showing the last 40).")
    pause()


def settings_menu(accs: Accounts):
    header("Settings")
    acc = accs.active
    d = ask(questionary.text("Seconds between emails (min 5):", default=str(int(accs.delay)), style=STYLE,
                             validate=lambda t: (t.isdigit() and int(t) >= 5) or "Whole number, 5 or more"))
    accs.delay = float(d)
    acc.data["from_name"] = ask(questionary.text("Name shown to recipients:",
                                                 default=acc.data.get("from_name", ""), style=STYLE)).strip()
    acc.data["reply_to"] = ask(questionary.text("Reply-to address (blank = same as sender):",
                                                default=acc.data.get("reply_to", ""), style=STYLE,
                                                validate=lambda t: not t.strip() or bool(mm.clean_email(t))
                                                or "Enter a valid email")).strip()
    accs.save()
    console.print("[green]✓ Saved.[/]")
    time.sleep(0.8)


# --------------------------------------------------------------------------
# Telegram bot, running inside this app on a background thread
# --------------------------------------------------------------------------

class TelegramService:
    """Runs the Telegram bot and web panel (web.serve) on their own event loop and thread."""

    def __init__(self):
        self.thread = None
        self.loop = None
        self.stop_event = None
        self.running = False

    def start(self):
        import threading
        if self.running:
            return
        ready = threading.Event()

        def run():
            import asyncio
            import web
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            self.stop_event = asyncio.Event()
            ready.set()
            try:
                self.loop.run_until_complete(web.serve(PORT, self.stop_event, embedded=True))
            except Exception as ex:
                logging.getLogger("mirage").exception("Telegram service stopped: %s", ex)
            finally:
                self.running = False

        self.thread = threading.Thread(target=run, name="mirage-telegram", daemon=True)
        self.running = True
        self.thread.start()
        ready.wait(5)

    def call(self, coro, timeout=60):
        """Run a coroutine on the bot's loop from the terminal thread."""
        import asyncio
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def restart_bot(self):
        import web
        self.call(web.RUNNER.start())

    def stop(self):
        if self.running and self.loop and self.stop_event:
            self.loop.call_soon_threadsafe(self.stop_event.set)
            self.thread.join(10)
        self.running = False

    def status_line(self) -> str:
        import bot
        import web
        r = web.RUNNER
        if not bot.get_token():
            return "[dim]Telegram: not connected (menu → Telegram bot)[/]"
        if r.error:
            return f"[red]Telegram: {r.error}[/]"
        if r.mode in ("polling", "webhook"):
            if bot.owners():
                return f"[green]Telegram: @{r.username} online[/] [dim]· paired[/]"
            return (f"[yellow]Telegram: @{r.username} online · not paired yet: send it[/] "
                    f"[bold]/start {bot.PAIR['code']}[/]")
        return "[yellow]Telegram: starting...[/]"


TG = TelegramService()


def telegram_first_run() -> None:
    """First launch: offer to connect the Telegram bot before anything else."""
    import bot
    if bot.get_token() or bot.CONFIG.get("telegram_skipped"):
        return
    header("Step 1 · Connect Telegram (optional)")
    console.print("With Telegram connected you can run campaigns from your phone too. The bot runs "
                  "while this app is open, or 24/7 on a server.\n\n"
                  "Get a token: in Telegram open [bold]@BotFather[/], send [bold]/newbot[/], pick a name, "
                  "and copy the token it gives you.\n")
    if ask(questionary.select("Connect a Telegram bot now?", style=STYLE, choices=[
            Choice("Paste my bot token", "yes"), Choice("Skip for now (add it later from the menu)", "skip")])) == "skip":
        bot.CONFIG["telegram_skipped"] = True
        bot.save_config(bot.CONFIG)
        return
    connect_token()


def connect_token() -> bool:
    import bot
    for _ in range(3):
        tok = ask(questionary.password("Bot token:", style=STYLE,
                                       validate=lambda t: (":" in t and len(t) > 20) or "That doesn't look like a token")).strip()
        with console.status("Checking token with Telegram..."):
            name = bot.check_token(tok)
        if name:
            bot.CONFIG["token"] = tok
            bot.CONFIG.pop("telegram_skipped", None)
            bot.save_config(bot.CONFIG)
            console.print(f"[green]✓ Connected to @{name}.[/]")
            if TG.running:
                with console.status("Restarting the bot..."):
                    TG.restart_bot()
            time.sleep(1)
            return True
        console.print("[red]✗ Telegram didn't accept that token. Copy it again from @BotFather.[/]")
    return False


def telegram_menu():
    import bot
    import web
    while True:
        header("Telegram bot")
        r = web.RUNNER
        if bot.get_token():
            if not bot.owners():
                console.print(Panel(f"Open [bold]@{r.username or 'your bot'}[/] in Telegram and send:\n\n"
                                    f"[bold]   /start {bot.PAIR['code']}[/]\n\nThe first account to send this becomes "
                                    "the owner. Everyone else is refused.", border_style="yellow"))
            else:
                console.print(f"Paired with {len(bot.owners())} Telegram account(s).")
            panel = f"http://localhost:{PORT}"
            console.print(f"Web dashboard: {panel}" + (f"  [dim](first time: setup code {web.SETUP['code']})[/]"
                                                      if not web.panel_ready() else ""))
            if r.panel_error:
                console.print(f"[yellow]{r.panel_error}[/]")
            console.print("[dim]Log of what the bot receives: data/mirage.log[/]\n")
        choices = [Choice("🔑  Connect / change bot token", "token")]
        if bot.get_token():
            choices += [Choice("🔄  Restart the bot", "restart"),
                        Choice("🧹  Unpair owners and make a new code", "unpair")]
        choices.append(Choice("↩   Back", "back"))
        pick = ask(questionary.select("", choices=choices, style=STYLE))
        if pick == "back":
            return
        if pick == "token":
            connect_token()
        elif pick == "restart":
            with console.status("Restarting..."):
                TG.restart_bot()
        elif pick == "unpair" and ask(questionary.confirm("Unpair everyone?", default=False, style=STYLE)):
            bot.CONFIG["owners"] = []
            bot.new_pair_code()


# --------------------------------------------------------------------------
# One email login for both: sync accounts between the terminal app and the bot
# --------------------------------------------------------------------------

def sync_to_bot(acc: "Account | None"):
    """Make the terminal's active account the bot's active account too."""
    if not acc or not acc.secret:
        return
    import bot
    d = acc.data
    common = {"from_email": d.get("from_email") or d["user"], "user": d["user"], "from_name": d.get("from_name", ""),
              "reply_to": d.get("reply_to", ""), "provider": d.get("provider", ""), "id": f"term:{acc.id}"}
    if acc.method in ("google", "gmailapi"):
        g = json.loads(acc.secret)
        b = {**common, "kind": "gmail"}
        secret = json.dumps({k: g[k] for k in ("refresh_token", "client_id", "client_secret")})
        cur = bot.STORE.active
        if not (cur and cur["id"] == b["id"] and bot.STORE.secrets.get(b["id"]) == secret):
            bot.STORE.add(b, secret)
        return
    if acc.method == "httpapi":
        b = {**common, "kind": "api", "api": d["api"]}
    else:
        b = {**common, "kind": "smtp", "host": d["host"], "port": int(d["port"])}
    cur = bot.STORE.active
    if cur and cur["id"] == b["id"] and bot.STORE.secrets.get(b["id"]) == acc.secret:
        return
    bot.STORE.add(b, acc.secret)


def adopt_from_bot(accs: "Accounts"):
    """If you signed in through Telegram, use that account here too."""
    import bot
    b = bot.STORE.active
    if not b or b.get("env") or b["id"].startswith("term:"):
        return
    secret = bot.STORE.secrets.get(b["id"])
    if b["kind"] == "gmail":
        data = {"id": f"tg:{b['id']}", "method": "gmailapi", "provider": "Google",
                "host": "gmail.googleapis.com", "port": 443}
    elif b["kind"] == "api":
        data = {"id": f"tg:{b['id']}", "method": "httpapi", "api": b["api"], "provider": b.get("provider", ""),
                "host": f"api.{b['api']}.com", "port": 443}
    else:
        data = {"id": f"tg:{b['id']}", "method": "password", "provider": b.get("provider", ""),
                "host": b["host"], "port": b["port"]}
    data.update(user=b["user"], from_email=b.get("from_email", b["user"]), from_name=b.get("from_name", ""),
                reply_to=b.get("reply_to", ""))
    a = Account(data)
    a.secret = secret
    accs.add(a)


def startup(accs: Accounts):
    """Use the saved account if it still works; otherwise ask to sign in."""
    acc = accs.active
    if acc is None and accs.items:
        acc = next((a for a in accs.items if a.secret), None)
        if acc:
            accs.active_id = acc.id
    if acc:
        header()
        with console.status(f"Signing in as {acc.user}..."):
            err = check_login(acc)
        if not err:
            return
        console.print(f"[red]✗ Saved login for {acc.user} didn't work: {err}[/]")
        acc.secret = None
        time.sleep(1.5)


def run_server():
    """No terminal (a server, Manus, Docker): run the Telegram bot and web panel only."""
    import web
    web.run(PORT)


def cli_flags() -> bool:
    """Small helpers for servers. Returns True if a flag was handled."""
    args = sys.argv[1:]
    if "--set-token" in args:
        import bot
        i = args.index("--set-token")
        tok = args[i + 1].strip() if i + 1 < len(args) else ""
        name = bot.check_token(tok)
        if not name:
            sys.exit("Telegram didn't accept that token. Copy it again from @BotFather.")
        bot.CONFIG["token"] = tok
        bot.CONFIG.pop("telegram_skipped", None)
        bot.save_config(bot.CONFIG)
        print(f"Saved. Bot: @{name}")
        if not bot.owners():
            print(f"Pair it: open @{name} in Telegram and send   /start {bot.PAIR['code']}")
        print("Restart Mirage if it's already running.")
        return True
    if "--pair-code" in args:
        import bot
        if bot.owners():
            print(f"Already paired with {len(bot.owners())} account(s). Unpair from the app's Telegram menu "
                  "or the web dashboard to get a new code.")
        else:
            print(f"Send your bot:   /start {bot.PAIR['code']}")
        return True
    if "--help" in args or "-h" in args:
        print("python app.py                 interactive app + Telegram bot\n"
              "python app.py --server        bot + web panel only (servers, Manus, Docker)\n"
              "python app.py --set-token T   save the Telegram bot token\n"
              "python app.py --pair-code     show the code to pair your Telegram account")
        return True
    return False


def main():
    if cli_flags():
        return
    if "--server" in sys.argv or not sys.stdin or not sys.stdin.isatty():
        return run_server()

    # The bot's log goes to a file so it doesn't draw over this screen
    logging.basicConfig(filename=str(DATA / "mirage.log"), level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        import importlib
        importlib.import_module("bot")  # loads settings shared with the Telegram bot
    except ImportError:
        console.print("[yellow]Telegram libraries missing, so the bot is off. Run: pip install -r requirements.txt[/]")
        time.sleep(2)
        return main_menu(None)

    try:
        telegram_first_run()
    except KeyboardInterrupt:
        pass
    TG.start()
    try:
        main_menu(TG)
    finally:
        with console.status("Stopping the Telegram bot..."):
            TG.stop()


def main_menu(tg):
    accs = Accounts()
    if tg and not accs.active:
        adopt_from_bot(accs)
    startup(accs)
    while True:
        try:
            if not accs.active:
                if accs.items and any(a.secret for a in accs.items):
                    accounts_menu(accs)
                elif not add_account_flow(accs):
                    header()
                    if not ask(questionary.confirm("Not signed in. Try again?", default=True, style=STYLE)):
                        return
                continue
            acc = accs.active
            if tg:
                sync_to_bot(acc)
            header()
            console.print(f"Signed in as [bold green]{acc.smtp_cfg()['from_email']}[/]   "
                          f"[dim]{acc.data.get('provider', '')} · {METHOD_LABEL[acc.method]}[/]\n")
            choices = [
                Choice("✉️   New email campaign", "new"),
                Choice("📋  View sent log", "log"),
                Choice(f"👤  Accounts ({len(accs.items)} saved): switch, add, sign out", "accounts"),
            ]
            if tg:
                choices.append(Choice("🤖  Telegram bot: token, pairing, dashboard", "telegram"))
            choices += [Choice("⚙️   Settings", "settings"), Choice("🚪  Exit", "exit")]
            choice = ask(questionary.select("What do you want to do?", style=STYLE, choices=choices))
            if choice == "new":
                new_campaign(accs)
            elif choice == "log":
                show_log()
            elif choice == "accounts":
                accounts_menu(accs)
            elif choice == "telegram":
                telegram_menu()
            elif choice == "settings":
                settings_menu(accs)
                if tg:
                    sync_to_bot(accs.active)
            else:
                console.print("Bye 👋")
                return
        except KeyboardInterrupt:
            # Ctrl+C inside any screen goes back to the main menu; twice exits.
            try:
                console.print("\n[dim]Back to menu (Ctrl+C again to quit)[/]")
                time.sleep(0.8)
            except KeyboardInterrupt:
                return


if __name__ == "__main__":
    main()
