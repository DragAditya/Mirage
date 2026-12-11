#!/usr/bin/env python3
"""
mirage.py - pull email addresses out of any document and send each one a
personalised email, one at a time, with a preview, a test send and a log.

Reads:  .xlsx .xlsm .csv .tsv .docx .pdf .txt .md .html .htm
Sends:  over SMTP (Gmail, Outlook, Zoho, any provider), credentials from .env

Quick start:
    python mirage.py contacts.xlsx --template template.txt            # preview only
    python mirage.py contacts.xlsx --template template.txt --test-to you@gmail.com
    python mirage.py contacts.xlsx --template template.txt --send

Nothing is ever sent unless you pass --send (or --test-to) AND type SEND to confirm.
"""

from __future__ import annotations

__version__ = "1.6.0"
REPO_URL = "https://github.com/DragAditya/Mirage"

import argparse
import csv
import html
import mimetypes
import os
import random
import re
import smtplib
import ssl
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, formatdate
from pathlib import Path

# --------------------------------------------------------------------------
# Email detection
# --------------------------------------------------------------------------

EMAIL_RE = re.compile(
    r"(?<![\w.+-])([A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24})(?![\w-])"
)
# Things that match the pattern but are not mailboxes (retina image names etc.)
FAKE_TLDS = {"png", "jpg", "jpeg", "gif", "svg", "webp", "css", "js", "ico", "bmp", "tif", "tiff"}
SKIP_LOCALPARTS = {"noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster"}
EXAMPLE_DOMAINS = {"example.com", "example.org", "example.net", "domain.com", "email.com", "test.com"}


def clean_email(raw: str) -> str | None:
    e = raw.strip().strip(".,;:()[]<>\"'").lower()
    if e.startswith("mailto:"):
        e = e[7:]
    if not EMAIL_RE.fullmatch(e):
        return None
    local, _, domain = e.rpartition("@")
    tld = domain.rsplit(".", 1)[-1]
    if tld in FAKE_TLDS or domain in EXAMPLE_DOMAINS:
        return None
    if local in SKIP_LOCALPARTS or ".." in e or len(e) > 254:
        return None
    return e


def find_emails(text: str) -> list[str]:
    if not text:
        return []
    # Catch obfuscated addresses such as "sales [at] widgets [dot] co"
    text = re.sub(r"\s*[\[(]\s*at\s*[\])]\s*", "@", text, flags=re.I)
    text = re.sub(r"\s*[\[(]\s*dot\s*[\])]\s*", ".", text, flags=re.I)
    out = []
    for m in EMAIL_RE.findall(text):
        e = clean_email(m)
        if e and e not in out:
            out.append(e)
    return out


# --------------------------------------------------------------------------
# Records: one per email address, with whatever context came with it
# --------------------------------------------------------------------------

@dataclass
class Record:
    email: str
    fields: dict[str, str] = field(default_factory=dict)  # column name -> value
    source: str = ""                                       # where it was found

    def lookup(self) -> dict[str, str]:
        """Case-insensitive placeholder values, plus a few built-ins."""
        domain = self.email.split("@", 1)[1]
        guess = domain.split(".")[0].replace("-", " ").title()
        vals = {
            "email": self.email,
            "domain": domain,
            "company_guess": guess,
        }
        for k, v in self.fields.items():
            key = norm_key(k)
            if key:
                vals[key] = str(v).strip()
        # Sensible fall-backs so {Company} works even for PDFs and Word docs
        vals.setdefault("company", guess)
        vals.setdefault("website", "https://" + domain)
        return vals


def norm_key(k: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(k).strip().lower()).strip("_")


# --------------------------------------------------------------------------
# Readers
# --------------------------------------------------------------------------

def rows_to_records(rows: list[list], source: str) -> list[Record]:
    """Treat the first row that has 2+ filled cells as the header."""
    rows = [[("" if c is None else str(c)).strip() for c in r] for r in rows]
    header_idx = next((i for i, r in enumerate(rows) if sum(1 for c in r if c) >= 2), None)
    if header_idx is None:
        return [Record(e, {}, source) for r in rows for c in r for e in find_emails(c)]

    header = rows[header_idx]
    header_has_email = any(find_emails(c) for c in header)
    if header_has_email:  # no real header, just data
        header = [f"column_{i + 1}" for i in range(len(header))]
        data = rows[header_idx:]
    else:
        header = [h or f"column_{i + 1}" for i, h in enumerate(header)]
        data = rows[header_idx + 1:]

    recs = []
    for n, r in enumerate(data, start=header_idx + 2):
        fields = {header[i]: r[i] for i in range(min(len(header), len(r)))}
        for c in r:
            for e in find_emails(c):
                recs.append(Record(e, fields, f"{source} row {n}"))
    return recs


def read_xlsx(p: Path) -> list[Record]:
    import openpyxl
    wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
    recs = []
    for ws in wb.worksheets:
        if ws.sheet_state != "visible":
            continue
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        recs += rows_to_records(rows, f"{p.name} [{ws.title}]")
    # Hyperlinks (mailto:) are only visible in non read-only mode
    try:
        wb2 = openpyxl.load_workbook(p, data_only=True)
        for ws in wb2.worksheets:
            for row in ws.iter_rows():
                for c in row:
                    if c.hyperlink and c.hyperlink.target and "mailto:" in c.hyperlink.target.lower():
                        for e in find_emails(c.hyperlink.target):
                            recs.append(Record(e, {}, f"{p.name} [{ws.title}] link {c.coordinate}"))
    except Exception:
        pass
    return recs


def read_csv(p: Path) -> list[Record]:
    raw = p.read_text(encoding="utf-8-sig", errors="replace")
    try:
        dialect = csv.Sniffer().sniff(raw[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel_tab if p.suffix.lower() == ".tsv" else csv.excel
    rows = list(csv.reader(raw.splitlines(), dialect))
    return rows_to_records(rows, p.name)


def read_docx(p: Path) -> list[Record]:
    import docx
    d = docx.Document(str(p))
    recs: list[Record] = []
    for ti, t in enumerate(d.tables, start=1):
        rows = [[cell.text for cell in row.cells] for row in t.rows]
        recs += rows_to_records(rows, f"{p.name} table {ti}")
    text = "\n".join(par.text for par in d.paragraphs)
    # hyperlinks in the document relationships
    for rel in d.part.rels.values():
        if "hyperlink" in rel.reltype and rel.is_external:
            text += "\n" + rel.target_ref
    recs += [Record(e, {}, p.name) for e in find_emails(text)]
    return recs


def read_pdf(p: Path) -> list[Record]:
    from pypdf import PdfReader
    reader = PdfReader(str(p))
    recs = []
    for i, page in enumerate(reader.pages, start=1):
        text = page.extract_text() or ""
        for annot in (page.get("/Annots") or []):
            try:
                uri = annot.get_object().get("/A", {}).get("/URI")
                if uri:
                    text += "\n" + str(uri)
            except Exception:
                pass
        recs += [Record(e, {}, f"{p.name} page {i}") for e in find_emails(text)]
    return recs


def read_text(p: Path) -> list[Record]:
    text = p.read_text(encoding="utf-8", errors="replace")
    if p.suffix.lower() in {".html", ".htm"}:
        text = html.unescape(re.sub(r"<[^>]+>", " ", text.replace("mailto:", " ")))
    return [Record(e, {}, p.name) for e in find_emails(text)]


READERS = {
    ".xlsx": read_xlsx, ".xlsm": read_xlsx,
    ".csv": read_csv, ".tsv": read_csv,
    ".docx": read_docx,
    ".pdf": read_pdf,
    ".txt": read_text, ".md": read_text, ".html": read_text, ".htm": read_text,
}


def load_records(paths: list[Path]) -> list[Record]:
    recs: list[Record] = []
    for p in paths:
        reader = READERS.get(p.suffix.lower())
        if not reader:
            sys.exit(f"Can't read {p.name}: supported types are {', '.join(sorted(READERS))}")
        if not p.exists():
            sys.exit(f"File not found: {p}")
        recs += reader(p)
    # De-duplicate: keep the record with the most context for each address
    best: dict[str, Record] = {}
    for r in recs:
        if r.email not in best or len(r.fields) > len(best[r.email].fields):
            best[r.email] = r
    return list(best.values())


# --------------------------------------------------------------------------
# Template
# --------------------------------------------------------------------------

PLACEHOLDER_RE = re.compile(r"\{([A-Za-z0-9 _\-]+)\}")


def load_template(path: Path) -> tuple[str, str]:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or not lines[0].lower().startswith("subject:"):
        sys.exit("Template's first line must be 'Subject: ...' followed by a blank line and the body.")
    subject = lines[0].split(":", 1)[1].strip()
    body = "\n".join(lines[1:]).lstrip("\n")
    return subject, body


def render(tmpl: str, values: dict[str, str]) -> tuple[str, list[str]]:
    missing: list[str] = []

    def sub(m: re.Match) -> str:
        key = norm_key(m.group(1))
        v = values.get(key, "")
        if not v:
            missing.append(m.group(1))
            return m.group(0)
        return v

    return PLACEHOLDER_RE.sub(sub, tmpl), missing


def one_line(s: str) -> str:
    """Stop header injection: subjects can't contain line breaks."""
    return re.sub(r"[\r\n]+", " ", s).strip()


# --------------------------------------------------------------------------
# Settings (.env) - credentials never come from the command line
# --------------------------------------------------------------------------

def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def smtp_settings() -> dict:
    need = ["SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD"]
    missing = [k for k in need if not os.environ.get(k)]
    if missing:
        sys.exit(f"Missing in .env: {', '.join(missing)}  (copy .env.example to .env and fill it in)")
    return {
        "host": os.environ["SMTP_HOST"],
        "port": int(os.environ["SMTP_PORT"]),
        "user": os.environ["SMTP_USER"],
        "password": os.environ["SMTP_PASSWORD"],
        "from_name": os.environ.get("FROM_NAME", ""),
        "from_email": os.environ.get("FROM_EMAIL") or os.environ["SMTP_USER"],
        "reply_to": os.environ.get("REPLY_TO", ""),
    }


# --------------------------------------------------------------------------
# Sending
# --------------------------------------------------------------------------

MAX_ATTACH_MB = 20


def build_message(cfg: dict, to: str, subject: str, body: str, attachments: list[Path]) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((cfg["from_name"], cfg["from_email"]))
    msg["To"] = to
    msg["Subject"] = one_line(subject)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=cfg["from_email"].split("@")[1])
    if cfg["reply_to"]:
        msg["Reply-To"] = cfg["reply_to"]
    msg.set_content(body)
    # A simple HTML twin so links are clickable in every client
    html_body = html.escape(body).replace("\n", "<br>\n")
    html_body = re.sub(r"(https?://[^\s<]+)", r'<a href="\1">\1</a>', html_body)
    msg.add_alternative(f"<div style=\"font-family:Arial,sans-serif;font-size:14px;line-height:1.5\">{html_body}</div>",
                        subtype="html")
    for a in attachments:
        ctype, _ = mimetypes.guess_type(a.name)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        msg.add_attachment(a.read_bytes(), maintype=maintype, subtype=subtype, filename=a.name)
    return msg


class Sender:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.conn: smtplib.SMTP | None = None

    def connect(self):
        ctx = ssl.create_default_context()
        if os.environ.get("SMTP_SECURITY", "").lower() == "none":
            # Only for a local test server - never send real mail unencrypted
            if self.cfg["host"] not in {"localhost", "127.0.0.1"}:
                sys.exit("SMTP_SECURITY=none is only allowed for localhost testing.")
            self.conn = smtplib.SMTP(self.cfg["host"], self.cfg["port"], timeout=30)
            self.conn.login(self.cfg["user"], self.cfg["password"])
            return
        if self.cfg["port"] == 465:
            self.conn = smtplib.SMTP_SSL(self.cfg["host"], self.cfg["port"], context=ctx, timeout=30)
        else:
            self.conn = smtplib.SMTP(self.cfg["host"], self.cfg["port"], timeout=30)
            self.conn.ehlo()
            self.conn.starttls(context=ctx)
            self.conn.ehlo()
        self.conn.login(self.cfg["user"], self.cfg["password"])

    def send(self, msg: EmailMessage):
        for attempt in range(3):
            try:
                if self.conn is None:
                    self.connect()
                self.conn.send_message(msg)
                return
            except smtplib.SMTPAuthenticationError:
                raise
            except (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, OSError):
                self.conn = None
                if attempt == 2:
                    raise
                time.sleep(5 * (attempt + 1))

    def close(self):
        if self.conn:
            try:
                self.conn.quit()
            except Exception:
                pass


class HttpApiSender:
    """
    Sends through an email service's HTTPS API instead of SMTP.
    Works where SMTP ports are blocked (e.g. Render's free plan), since it only uses port 443.
    Same interface as Sender: connect() checks the key, send(msg), close().
    """
    import json as _json
    import urllib.request as _req
    import urllib.error as _err
    import base64 as _b64

    def __init__(self, provider: str, api_key: str, from_email: str, from_name: str = "", reply_to: str = ""):
        if provider not in ("brevo", "sendgrid"):
            raise ValueError("provider must be 'brevo' or 'sendgrid'")
        self.provider, self.key = provider, api_key
        self.from_email, self.from_name, self.reply_to = from_email, from_name, reply_to

    def _call(self, method: str, url: str, payload: dict | None = None):
        headers = {"Accept": "application/json", "Content-Type": "application/json",
                   "User-Agent": "mirage/1.0"}
        if self.provider == "brevo":
            headers["api-key"] = self.key
        else:
            headers["Authorization"] = f"Bearer {self.key}"
        data = self._json.dumps(payload).encode() if payload is not None else None
        req = self._req.Request(url, data=data, headers=headers, method=method)
        try:
            with self._req.urlopen(req, timeout=30, context=ssl.create_default_context()) as r:
                return r.status, r.read().decode(errors="replace")
        except self._err.HTTPError as ex:
            body = ex.read().decode(errors="replace")[:300]
            if ex.code in (401, 403):
                raise smtplib.SMTPAuthenticationError(ex.code, f"API key rejected: {body}".encode())
            if ex.code == 400 and "recipient" in body.lower():
                raise smtplib.SMTPRecipientsRefused({"?": (ex.code, body.encode())})
            raise RuntimeError(f"{self.provider} API error {ex.code}: {body}")

    def connect(self):
        if self.provider == "brevo":
            self._call("GET", "https://api.brevo.com/v3/account")
        else:
            self._call("GET", "https://api.sendgrid.com/v3/scopes")

    def send(self, msg: EmailMessage):
        def part(kind):
            p = msg.get_body((kind,))
            return p.get_content() if p else ""
        text, html_body = part("plain"), part("html")
        atts = [{"name": a.get_filename() or "attachment",
                 "content": self._b64.b64encode(a.get_content() if isinstance(a.get_content(), bytes)
                                                else a.get_content().encode()).decode(),
                 "type": a.get_content_type()} for a in msg.iter_attachments()]
        to, subject = str(msg["To"]), str(msg["Subject"])
        if self.provider == "brevo":
            p = {"sender": {"email": self.from_email, **({"name": self.from_name} if self.from_name else {})},
                 "to": [{"email": to}], "subject": subject, "textContent": text, "htmlContent": html_body or None}
            if self.reply_to:
                p["replyTo"] = {"email": self.reply_to}
            if atts:
                p["attachment"] = [{"name": a["name"], "content": a["content"]} for a in atts]
            p = {k: v for k, v in p.items() if v is not None}
            self._call("POST", "https://api.brevo.com/v3/smtp/email", p)
        else:
            p = {"personalizations": [{"to": [{"email": to}]}],
                 "from": {"email": self.from_email, **({"name": self.from_name} if self.from_name else {})},
                 "subject": subject,
                 "content": [{"type": "text/plain", "value": text}]
                 + ([{"type": "text/html", "value": html_body}] if html_body else [])}
            if self.reply_to:
                p["reply_to"] = {"email": self.reply_to}
            if atts:
                p["attachments"] = [{"content": a["content"], "filename": a["name"], "type": a["type"]}
                                    for a in atts]
            self._call("POST", "https://api.sendgrid.com/v3/mail/send", p)

    def close(self):
        pass


# --------------------------------------------------------------------------
# Gmail API (Sign in with Google): sends over HTTPS, no password, free
# --------------------------------------------------------------------------

GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GMAIL_SCOPES = "openid email https://www.googleapis.com/auth/gmail.send"
GOOGLE_REDIRECT = "http://localhost:1"  # "Desktop app" clients may use any localhost port


def _post_form(url: str, data: dict) -> dict:
    import json as _json
    import urllib.parse as _up
    import urllib.request as _ur
    import urllib.error as _ue
    req = _ur.Request(url, data=_up.urlencode(data).encode(), method="POST",
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with _ur.urlopen(req, timeout=30, context=ssl.create_default_context()) as r:
            return _json.loads(r.read())
    except _ue.HTTPError as ex:
        body = ex.read().decode(errors="replace")
        try:
            err = _json.loads(body)
        except Exception:
            err = {"error": body[:200]}
        err["_status"] = ex.code
        return err


def _email_from_id_token(id_token: str) -> str:
    import base64 as _b
    import json as _json
    try:
        part = id_token.split(".")[1]
        return _json.loads(_b.urlsafe_b64decode(part + "=" * (-len(part) % 4))).get("email", "")
    except Exception:
        return ""


def google_auth_link(client_id: str) -> tuple[str, str, str]:
    """Returns (url, state, code_verifier) for 'Sign in with Google' with PKCE."""
    import base64 as _b
    import hashlib as _h
    import secrets as _s
    import urllib.parse as _up
    state = _s.token_urlsafe(16)
    verifier = _s.token_urlsafe(48)
    challenge = _b.urlsafe_b64encode(_h.sha256(verifier.encode()).digest()).decode().rstrip("=")
    q = {"client_id": client_id, "redirect_uri": GOOGLE_REDIRECT, "response_type": "code", "scope": GMAIL_SCOPES,
         "access_type": "offline", "prompt": "consent", "state": state,
         "code_challenge": challenge, "code_challenge_method": "S256"}
    return f"{GOOGLE_AUTH}?{_up.urlencode(q)}", state, verifier


def google_exchange(pasted: str, client_id: str, client_secret: str, state: str, verifier: str) -> dict:
    """Turn the address Google redirected to (or just the code) into tokens.
    Returns {"refresh_token", "email"} or raises ValueError with a readable reason."""
    import urllib.parse as _up
    pasted = pasted.strip()
    code = pasted
    if "code=" in pasted:
        q = _up.parse_qs(_up.urlparse(pasted).query or pasted.split("?", 1)[-1])
        if q.get("error"):
            raise ValueError(f"Google said: {q['error'][0]}")
        if q.get("state", [state])[0] != state:
            raise ValueError("That link is from an older sign-in. Tap the newest Sign in button and try again.")
        code = q.get("code", [""])[0]
    if not code or " " in code:
        raise ValueError("Paste the whole address from the browser's address bar after you tap Allow.")
    r = _post_form(GOOGLE_TOKEN, {"code": code, "client_id": client_id, "client_secret": client_secret,
                                  "redirect_uri": GOOGLE_REDIRECT, "grant_type": "authorization_code",
                                  "code_verifier": verifier})
    if "refresh_token" not in r:
        why = r.get("error_description") or r.get("error") or "no refresh token"
        raise ValueError(f"Google didn't finish the sign-in ({why}). Tap Sign in again.")
    return {"refresh_token": r["refresh_token"], "email": _email_from_id_token(r.get("id_token", ""))}


class GmailApiSender:
    """Sends through the Gmail API with a Google sign-in (OAuth refresh token)."""

    def __init__(self, refresh_token: str, client_id: str, client_secret: str,
                 from_email: str = "", from_name: str = "", reply_to: str = ""):
        self.refresh_token, self.client_id, self.client_secret = refresh_token, client_id, client_secret
        self.from_email, self.from_name, self.reply_to = from_email, from_name, reply_to
        self._token, self._expires = "", 0.0

    def _access_token(self) -> str:
        if self._token and time.time() < self._expires - 60:
            return self._token
        r = _post_form(GOOGLE_TOKEN, {"refresh_token": self.refresh_token, "client_id": self.client_id,
                                      "client_secret": self.client_secret, "grant_type": "refresh_token"})
        if "access_token" not in r:
            why = r.get("error_description") or r.get("error") or "unknown"
            raise smtplib.SMTPAuthenticationError(
                401, f"Google sign-in expired or was removed ({why}). Sign in with Google again.".encode())
        self._token, self._expires = r["access_token"], time.time() + int(r.get("expires_in", 3600))
        if not self.from_email:
            self.from_email = _email_from_id_token(r.get("id_token", ""))
        return self._token

    def connect(self):
        self._access_token()

    def send(self, msg: EmailMessage):
        import base64 as _b
        import json as _json
        import urllib.request as _ur
        import urllib.error as _ue
        raw = _b.urlsafe_b64encode(msg.as_bytes()).decode()
        for attempt in range(2):
            req = _ur.Request("https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
                              data=_json.dumps({"raw": raw}).encode(), method="POST",
                              headers={"Authorization": f"Bearer {self._access_token()}",
                                       "Content-Type": "application/json"})
            try:
                with _ur.urlopen(req, timeout=30, context=ssl.create_default_context()):
                    return
            except _ue.HTTPError as ex:
                body = ex.read().decode(errors="replace")[:300]
                if ex.code == 401 and attempt == 0:
                    self._token = ""  # stale token: refresh once
                    continue
                if ex.code == 403 and ("has not been used" in body or "is disabled" in body):
                    raise RuntimeError("The Gmail API is turned off in your Google Cloud project. "
                                       "Open APIs & Services > Library > Gmail API > Enable.")
                if ex.code in (401, 403):
                    raise smtplib.SMTPAuthenticationError(ex.code, body.encode())
                if ex.code == 400 and "invalid to header" in body.lower():
                    raise smtplib.SMTPRecipientsRefused({"?": (400, body.encode())})
                raise RuntimeError(f"Gmail API error {ex.code}: {body}")

    def close(self):
        pass


LOG_FIELDS = ["time", "email", "company", "subject", "status", "detail"]


def already_sent(log: Path) -> set[str]:
    if not log.exists():
        return set()
    with log.open(encoding="utf-8") as f:
        return {r["email"].lower() for r in csv.DictReader(f) if r.get("status") == "sent"}


def log_row(log: Path, row: dict):
    new = not log.exists()
    with log.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Extract emails from documents and send a personalised email to each.")
    ap.add_argument("files", nargs="+", type=Path, help="xlsx, csv, docx, pdf, txt or html files")
    ap.add_argument("--template", type=Path, help="template file: 'Subject: ...' line, blank line, body")
    ap.add_argument("--extract-only", action="store_true", help="just list the emails found (and save emails_found.csv)")
    ap.add_argument("--preview", type=int, default=3, help="how many rendered emails to show (default 3)")
    ap.add_argument("--test-to", help="send ONE rendered email to this address (yourself) to check it")
    ap.add_argument("--send", action="store_true", help="really send to everyone (asks you to type SEND)")
    ap.add_argument("--attach", type=Path, action="append", default=[], help="file to attach (repeatable)")
    ap.add_argument("--exclude", type=Path, help="file listing addresses never to email")
    ap.add_argument("--only-domain", action="append", default=[], help="only email these domains (repeatable)")
    ap.add_argument("--delay", type=float, default=45, help="seconds between emails (default 45, random +/-30%%)")
    ap.add_argument("--max", type=int, default=30, help="max emails this run (default 30)")
    ap.add_argument("--allow-missing", action="store_true", help="send even if a {placeholder} has no value")
    ap.add_argument("--log", type=Path, default=Path("sent_log.csv"), help="log file (also used to skip repeats)")
    ap.add_argument("--env", type=Path, default=Path(".env"), help="settings file (default .env)")
    args = ap.parse_args()

    records = load_records(args.files)

    if args.exclude and args.exclude.exists():
        bad = set(find_emails(args.exclude.read_text(encoding="utf-8", errors="replace")))
        records = [r for r in records if r.email not in bad]
    if args.only_domain:
        doms = {d.lower().lstrip("@") for d in args.only_domain}
        records = [r for r in records if r.email.split("@")[1] in doms]

    print(f"\nFound {len(records)} unique email address(es):\n")
    for r in records:
        print(f"  {r.email:<40} {r.lookup().get('company', ''):<28} ({r.source})")

    if args.extract_only or not args.template:
        out = Path("emails_found.csv")
        with out.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["email", "company", "source"])
            for r in records:
                w.writerow([r.email, r.lookup().get("company", ""), r.source])
        print(f"\nSaved to {out}. Add --template template.txt to write emails.")
        return

    for a in args.attach:
        if not a.is_file():
            sys.exit(f"Attachment not found: {a}")
        if a.stat().st_size > MAX_ATTACH_MB * 1024 * 1024:
            sys.exit(f"Attachment {a.name} is over {MAX_ATTACH_MB} MB")

    subj_t, body_t = load_template(args.template)

    sent_before = already_sent(args.log)
    jobs, problems = [], []
    for r in records:
        vals = r.lookup()
        subj, m1 = render(subj_t, vals)
        body, m2 = render(body_t, vals)
        missing = sorted(set(m1 + m2))
        if r.email in sent_before:
            problems.append((r.email, "already sent (in log), skipped"))
            continue
        if missing and not args.allow_missing:
            problems.append((r.email, f"no value for {', '.join('{'+m+'}' for m in missing)}, skipped"))
            continue
        jobs.append((r, subj, body))

    print(f"\nReady to email: {len(jobs)}")
    for e, why in problems:
        print(f"  ! {e}: {why}")

    for r, subj, body in jobs[: args.preview]:
        print("\n" + "=" * 70)
        print(f"To:      {r.email}\nSubject: {one_line(subj)}\n")
        print(body)
    print("=" * 70)

    if not (args.send or args.test_to):
        print("\nPreview only, nothing sent. Use --test-to you@example.com to try one, or --send to send all.")
        return
    if not jobs:
        print("\nNothing to send.")
        return

    load_env(args.env)
    cfg = smtp_settings()
    sender = Sender(cfg)

    if args.test_to:
        to = clean_email(args.test_to)
        if not to:
            sys.exit("--test-to is not a valid email address")
        r, subj, body = jobs[0]
        try:
            sender.send(build_message(cfg, to, "[TEST] " + subj, body, args.attach))
            print(f"\nTest email (rendered for {r.email}) sent to {to}. Check your inbox and spam folder.")
        except smtplib.SMTPAuthenticationError:
            sys.exit("Login failed. For Gmail, use a 16-character App Password, not your normal password.")
        finally:
            sender.close()
        return

    batch = jobs[: args.max]
    print(f"\nAbout to send {len(batch)} email(s) from {cfg['from_email']}, "
          f"about {args.delay:.0f}s apart (~{len(batch) * args.delay / 60:.0f} min).")
    if len(jobs) > len(batch):
        print(f"{len(jobs) - len(batch)} more will wait for the next run (--max {args.max}).")
    if input("Type SEND to go ahead: ").strip() != "SEND":
        print("Cancelled. Nothing sent.")
        return

    ok = fail = 0
    try:
        for i, (r, subj, body) in enumerate(batch, start=1):
            company = r.lookup().get("company", "")
            try:
                sender.send(build_message(cfg, r.email, subj, body, args.attach))
                ok += 1
                status, detail = "sent", ""
                print(f"[{i}/{len(batch)}] sent    {r.email}")
            except smtplib.SMTPAuthenticationError:
                sys.exit("Login failed. For Gmail, use a 16-character App Password, not your normal password.")
            except smtplib.SMTPRecipientsRefused as ex:
                fail += 1
                status, detail = "failed", f"recipient refused: {list(ex.recipients.values())[0]}"
                print(f"[{i}/{len(batch)}] FAILED  {r.email}  ({detail})")
            except Exception as ex:
                fail += 1
                status, detail = "failed", f"{type(ex).__name__}: {ex}"
                print(f"[{i}/{len(batch)}] FAILED  {r.email}  ({detail})")
            log_row(args.log, {"time": datetime.now().isoformat(timespec="seconds"), "email": r.email,
                               "company": company, "subject": one_line(subj), "status": status, "detail": detail})
            if i < len(batch):
                time.sleep(max(5.0, args.delay * random.uniform(0.7, 1.3)))
    except KeyboardInterrupt:
        print("\nStopped. Already-sent emails are in the log and will be skipped next time.")
    finally:
        sender.close()

    print(f"\nDone: {ok} sent, {fail} failed. Log: {args.log}")


if __name__ == "__main__":
    main()
