"""Gmail through Google sign-in (OAuth): gmail.send + gmail.readonly only.

Privacy rule: the inbox is only ever searched for mail addressed to the bot alias. Nothing else is fetched.
"""
from __future__ import annotations

import base64
import time as _time
from email.message import EmailMessage
from email.utils import parseaddr

import httpx
from sqlalchemy import insert

from .config import Settings
from .db import emails_out

API = "https://gmail.googleapis.com/gmail/v1/users/me"


class Gmail:
    def __init__(self, s: Settings, http: httpx.Client | None = None):
        self.s, self.http = s, http or httpx.Client(timeout=30)
        self._tok, self._exp = None, 0.0

    @property
    def configured(self) -> bool:
        return bool(self.s.google_refresh_token and self.s.google_client_id and self.s.gmail_address)

    def _auth(self) -> dict:
        if not self._tok or _time.time() > self._exp - 60:
            r = self.http.post("https://oauth2.googleapis.com/token", data=dict(
                client_id=self.s.google_client_id, client_secret=self.s.google_client_secret,
                refresh_token=self.s.google_refresh_token, grant_type="refresh_token"))
            r.raise_for_status()
            j = r.json()
            self._tok, self._exp = j["access_token"], _time.time() + j.get("expires_in", 3600)
        return {"Authorization": f"Bearer {self._tok}"}

    def send(self, to: str, subject: str, text: str, html: str | None = None, in_reply_to: str | None = None,
             thread_id: str | None = None) -> str:
        m = EmailMessage()
        m["From"] = f"Anchorline Pilot <{self.s.bot_email or self.s.gmail_address}>"
        m["To"] = to
        m["Subject"] = subject
        if in_reply_to:
            m["In-Reply-To"] = m["References"] = in_reply_to
        m.set_content(text)
        if html:
            m.add_alternative(html, subtype="html")
        body = {"raw": base64.urlsafe_b64encode(m.as_bytes()).decode()}
        if thread_id:
            body["threadId"] = thread_id
        r = self.http.post(f"{API}/messages/send", headers=self._auth(), json=body)
        r.raise_for_status()
        return r.json()["id"]

    def alias_message_ids(self, newer_than_days: int = 3) -> list[str]:
        """Only mail addressed to the bot alias (the privacy rule). The bot sends as the alias, so -from:alias skips its own mail."""
        q = f"to:{self.s.bot_email} -from:{self.s.bot_email} newer_than:{newer_than_days}d"  # skip only the bot's own sends
        r = self.http.get(f"{API}/messages", headers=self._auth(), params={"q": q, "maxResults": 50})
        r.raise_for_status()
        return [m["id"] for m in r.json().get("messages", [])]

    def get(self, mid: str) -> dict:
        r = self.http.get(f"{API}/messages/{mid}", headers=self._auth(), params={"format": "full"})
        r.raise_for_status()
        j = r.json()
        headers = {}
        for h in j["payload"].get("headers", []):
            headers.setdefault(h["name"].lower(), []).append(h["value"])
        to_all = " ".join(headers.get("to", []) + headers.get("cc", []) + headers.get("delivered-to", []))
        return dict(id=mid, thread_id=j.get("threadId"), message_id=(headers.get("message-id") or [mid])[0],
                    from_addr=parseaddr((headers.get("from") or [""])[0])[1].lower(),
                    to=to_all.lower(), subject=(headers.get("subject") or [""])[0],
                    auth_results=(headers.get("authentication-results") or [""])[0],  # topmost = Google's; lower ones could be forged
                    received_at=int(j.get("internalDate", 0)) / 1000, body=_plain(j["payload"])[:8000])


def _plain(p: dict) -> str:
    if p.get("mimeType") == "text/plain" and p.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(p["body"]["data"]).decode("utf-8", "replace")
    for part in p.get("parts", []) or []:
        t = _plain(part)
        if t:
            return t
    return ""


def send_logged(gm: Gmail, eng, kind: str, to: str, subject: str, text: str, html: str | None = None,
                report_date: str | None = None, **kw) -> bool:
    """Send and record in emails_out. Never raises: a failed email is logged and shows on the dashboard."""
    err = None
    try:
        gm.send(to, subject, text, html, **kw)
    except Exception as e:
        err = str(e)[:300]
    with eng.begin() as c:
        c.execute(insert(emails_out).values(kind=kind, to_addr=to, subject=subject, body=text, sent=err is None,
                                            error=err, report_date=report_date))
    return err is None
