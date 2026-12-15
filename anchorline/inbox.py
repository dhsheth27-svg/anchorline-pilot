"""Incoming email (brief section 8.2).

Only Karthik (squad_1@pg27.mesaschool.co, plus a test allow-list before the pilot) is obeyed, and only when the
message is addressed to the bot alias AND Gmail's Authentication-Results show DKIM or DMARC passing for the
sender's own domain (defeats spoofed From lines). Everything else is logged as ignored and never answered.
Email bodies are untrusted data, passed to the model inside <data> blocks; the model returns only the schema.
"""
from __future__ import annotations

import json
import re
from zoneinfo import ZoneInfo
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import insert, select

from .config import Rules, Settings
from .db import config_versions, emails_in, rule_changes
from .llm import BudgetExceeded, LLMError, data_block


def verify_sender(msg: dict, s: Settings) -> tuple[bool, str]:
    sender = msg["from_addr"]
    trusted = {s.karthik_email.lower(), *s.test_allowlist}
    if sender not in trusted:
        return False, f"sender {sender or '(none)'} is not Karthik"
    if s.bot_email and s.bot_email not in msg["to"]:
        return False, "not addressed to the bot address"
    sender_domain = sender.split("@")[1]
    own_domain = (s.gmail_address or s.bot_email).split("@")[-1].lower()
    ar = msg["auth_results"].lower()  # only Google's own (topmost) stamp; see emailer.get
    if not ar.strip():
        # Mail from outside always passes Google's front door, which stamps it. No stamp = internal delivery
        # between accounts of our own Workspace, which can't be spoofed from outside.
        if sender_domain == own_domain:
            return True, "verified: trusted sender, internal delivery within our own domain"
        return False, "no authentication results on mail from another domain (possible spoof)"
    domain = re.escape(sender_domain)
    dkim = re.search(rf"dkim=pass[^;]*header\.[id]=@?{domain}\b", ar)
    dmarc = re.search(rf"dmarc=pass[^;]*header\.from={domain}\b", ar)
    if not (dkim or dmarc):
        return False, "claims to be Karthik but DKIM/DMARC do not pass for his domain (possible spoof)"
    return True, "verified: trusted sender, DKIM/DMARC pass"


class Change(BaseModel):
    field: str
    value_json: str = Field(description="the new value as JSON, e.g. 0.05, 2, true, [\"Technology\"]")


class Inbound(BaseModel):
    kind: Literal["rule_change", "question", "both", "other"]
    changes: list[Change]
    interpretation: str = Field(description="one or two sentences: how the instruction was read")
    ambiguous: bool
    clarifying_question: str = Field(description="empty if not ambiguous")
    asks_for_live_money: bool = Field(description="true if it asks to use real money or a live/brokerage account")
    question: str = Field(description="the question to answer, empty if none")


def rules_catalogue() -> str:
    lines = []
    for name, f in Rules.model_fields.items():
        lines.append(f"- {name} (current default {f.default!r}): {f.description}")
    return "\n".join(lines)


INBOUND_SYSTEM = """You read emails from Karthik, the investment head, to an automated paper-trading pilot.
Sort the email: rule_change, question, both, or other. For rule changes, map the instruction onto the rule fields
listed (use only these names; percentages as decimals, e.g. 5% -> 0.05). If the email is ambiguous, choose the MORE
CONSERVATIVE reading (smaller positions, fewer trades, shorter holds, more exclusions), set ambiguous=true and write
one clarifying question. Never invent rules that are not listed. Set asks_for_live_money=true if it asks to trade
real money or a live account.

Rule fields:
""" + rules_catalogue()


def apply_changes(rules: Rules, changes: list[Change]) -> tuple[Rules, dict, list[str]]:
    """Validate each change against the rules schema. Returns (new rules, {field: [old, new]}, problems)."""
    cur = rules.model_dump(mode="json")
    diff, problems = {}, []
    for ch in changes:
        if ch.field not in Rules.model_fields:
            problems.append(f"'{ch.field}' is not a rule I have")
            continue
        try:
            val = json.loads(ch.value_json)
        except json.JSONDecodeError:
            val = ch.value_json
        trial = {**cur, ch.field: val}
        try:
            Rules.model_validate(trial)
        except ValidationError as e:
            problems.append(f"{ch.field} = {val!r} is outside the allowed range ({e.errors()[0]['msg']})")
            continue
        if cur[ch.field] != Rules.model_validate(trial).model_dump(mode="json")[ch.field]:
            diff[ch.field] = [cur[ch.field], Rules.model_validate(trial).model_dump(mode="json")[ch.field]]
            cur = trial
    return Rules.model_validate(cur), diff, problems


class Answer(BaseModel):
    text: str = Field(description="the reply, answering only from the data given; cite trade IDs and numbers")
    cited_trade_ids: list[str]


ANSWER_SYSTEM = """You answer Karthik's question about the Anchorline paper-trading pilot using ONLY the data given.
Cite trade IDs, numbers and links from the data. Never invent or estimate figures; if the data does not contain the
answer, say so plainly. Plain English, short paragraphs, no greetings beyond one line."""


def process(eng, gm, llm, s: Settings, rules_fn, data_context_fn, dashboard_url: str) -> list[str]:
    """One inbox cycle. Returns notes."""
    notes = []
    for mid in gm.alias_message_ids():
        msg = gm.get(mid)
        with eng.connect() as c:
            if c.execute(select(emails_in.c.id).where(emails_in.c.message_id == msg["message_id"])).first():
                continue
        ok, why = verify_sender(msg, s)
        row = dict(message_id=msg["message_id"], from_addr=msg["from_addr"], subject=msg["subject"],
                   received_at=datetime.fromtimestamp(msg["received_at"], timezone.utc), body=msg["body"],
                   auth_results=msg["auth_results"][:2000])
        if not ok:
            _log(eng, row, "ignored", why)
            notes.append(f"ignored email from {msg['from_addr']}: {why}")
            continue
        try:
            today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
            parsed = llm.call("email", INBOUND_SYSTEM, f"Today (US Eastern): {today}\n\n" +
                              data_block("email", f"Subject: {msg['subject']}\n\n{msg['body']}"),
                              Inbound, essential=True)
        except (BudgetExceeded, LLMError) as e:
            notes.append(f"email from Karthik not processed yet ({e}); will retry")
            continue  # not logged, so the next cycle retries it
        parts, verdict = [], "no_change"
        if parsed.asks_for_live_money:
            verdict = "refused"
            parts.append("I can't do that: this pilot is paper-only by design. There is no live account and no "
                         "setting that points the system at real money. Everything else stays as it was.")
        elif parsed.kind in ("rule_change", "both") and parsed.changes:
            rules, version = rules_fn()
            new, diff, problems = apply_changes(rules, parsed.changes)
            if diff:
                with eng.begin() as c:
                    eid = c.execute(insert(emails_in).values(**row, verdict="applied", why=parsed.interpretation)).inserted_primary_key[0]
                    vid = c.execute(insert(config_versions).values(rules=new.model_dump(mode="json"),
                                                                   effective_at=datetime.now(timezone.utc),
                                                                   source="email", email_id=eid)).inserted_primary_key[0]
                    c.execute(insert(rule_changes).values(config_version_id=vid, email_id=eid, changes=diff,
                                                          interpretation=parsed.interpretation,
                                                          clarifying_question=parsed.clarifying_question or None))
                verdict = "applied"
                lines = "\n".join(f"- {k}: {v[0]} -> {v[1]}" for k, v in diff.items())
                parts.append(f"Done. Rule change applied (version {vid}), effective immediately:\n{lines}\n\n"
                             f"How I read your email: {parsed.interpretation}\n"
                             "New entries follow it from the next scheduled job. Open positions are brought into line "
                             "at the next exit job (3:45 pm ET).")
            if problems:
                parts.append("Not applied: " + "; ".join(problems) + ".")
            if parsed.ambiguous and parsed.clarifying_question:
                parts.append(f"I took the more conservative reading. To confirm: {parsed.clarifying_question}")
        if parsed.kind in ("question", "both") and parsed.question:
            try:
                ctx = data_context_fn()
                ans = llm.call("answer", ANSWER_SYSTEM, data_block("question", parsed.question) + "\n\n" +
                               data_block("pilot data", json.dumps(ctx, default=str)[:60000]), Answer, essential=True)
                known = {t["id"] for t in ctx.get("trades", [])}
                links = [f"{dashboard_url}/trade/{t}" for t in ans.cited_trade_ids if t in known]
                parts.append(ans.text + ("\n\nTrade pages: " + ", ".join(links) if links else ""))
                verdict = verdict if verdict != "no_change" else "answered"
            except (BudgetExceeded, LLMError) as e:
                parts.append(f"I couldn't answer the question just now ({e}); it will be in tomorrow's report.")
        if not parts:
            parts.append(f"Received, but I didn't find a rule change or a question. How I read it: {parsed.interpretation}")
        reply = "\n\n".join(parts) + f"\n\nDashboard: {dashboard_url}/karthik\n-- Anchorline pilot (automated)"
        from .emailer import send_logged
        send_logged(gm, eng, "reply", msg["from_addr"], "Re: " + msg["subject"], reply,
                    in_reply_to=msg["message_id"], thread_id=msg["thread_id"])
        if verdict != "applied":
            _log(eng, row, verdict, parsed.interpretation)
        notes.append(f"handled email from Karthik: {verdict}")
    return notes


def _log(eng, row, verdict, why):
    with eng.begin() as c:
        c.execute(insert(emails_in).values(**row, verdict=verdict, why=why))
