"""The follow-up engine: track leads/estimates, send what's due, react to replies."""

from __future__ import annotations

import re
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .cadence import SEQUENCES, SendWindow, due_at
from .messages import Context, TemplateWriter, Writer, render
from .sms import SMSProvider

SCHEMA = """
CREATE TABLE IF NOT EXISTS contacts (
    phone       TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    opted_out   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS opportunities (
    id          TEXT PRIMARY KEY,
    phone       TEXT NOT NULL REFERENCES contacts(phone),
    kind        TEXT NOT NULL CHECK (kind IN ('lead', 'estimate')),
    service     TEXT NOT NULL,
    amount      REAL,
    created_at  TEXT NOT NULL,
    next_step   INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'engaged', 'booked', 'won', 'lost', 'opted_out', 'completed')),
    outcome     TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity TEXT,
    phone       TEXT NOT NULL,
    direction   TEXT NOT NULL CHECK (direction IN ('out', 'in')),
    body        TEXT NOT NULL,
    intent      TEXT,
    at          TEXT NOT NULL
);
"""

# What a reply means for the sequence, and who needs to know.
REPLY_ACTIONS = {
    "stop": ("opted_out", None),
    "book": ("engaged", "Ready to book: call or text back to set a time."),
    "reschedule": ("engaged", "Wants a different time."),
    "question": ("engaged", "Has a question: reply personally."),
    "price_objection": ("engaged", "Price concern: consider options or financing."),
    "not_interested": ("lost", None),
    "already_hired": ("lost", None),
    "other": ("engaged", "Replied: read and respond."),
}

HELP_REPLY = "{business}: text us here or call {phone} for help. Msg & data rates may apply. Reply STOP to opt out."
STOP_REPLY = "{business}: you're unsubscribed and won't get more texts from us. Reply START to resubscribe."


def normalize_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 10:
        digits = "1" + digits
    if not 11 <= len(digits) <= 15:
        raise ValueError(f"Invalid phone number: {raw!r}")
    return "+" + digits


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Business:
    name: str
    phone: str
    window: SendWindow = SendWindow()


class FollowupEngine:
    def __init__(self, business: Business, sms: SMSProvider, db: str | Path = ":memory:",
                 writer: Writer | None = None, notify: Callable[[str], None] | None = None,
                 now: Callable[[], datetime] | None = None) -> None:
        self.business = business
        self.sms = sms
        self.writer = writer or TemplateWriter()
        self.notify = notify or (lambda msg: print(f"  [OWNER ALERT] {msg}"))
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.db = sqlite3.connect(str(db), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # ---------------------------------------------------------------- intake

    def add(self, kind: str, name: str, phone: str, service: str, amount: float | None = None,
            created_at: datetime | None = None) -> str:
        if kind not in SEQUENCES:
            raise ValueError(f"kind must be one of {', '.join(SEQUENCES)}")
        phone = normalize_phone(phone)
        with self.db:
            self.db.execute("INSERT INTO contacts (phone, name) VALUES (?, ?) "
                            "ON CONFLICT(phone) DO UPDATE SET name=excluded.name", (phone, name))
            # A new estimate replaces the lead sequence for the same person, so they don't get both.
            self.db.execute("UPDATE opportunities SET status='completed', outcome='superseded' "
                            "WHERE phone=? AND status IN ('active','engaged')", (phone,))
            opp_id = f"{kind[:3]}_{uuid.uuid4().hex[:8]}"
            self.db.execute("INSERT INTO opportunities (id, phone, kind, service, amount, created_at) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (opp_id, phone, kind, service, amount, _iso(created_at or self.now())))
        return opp_id

    # ---------------------------------------------------------------- outbound

    def due(self) -> list[sqlite3.Row]:
        now = self.now()
        rows = self.db.execute(
            "SELECT o.*, c.name, c.opted_out FROM opportunities o JOIN contacts c USING (phone) "
            "WHERE o.status='active' AND c.opted_out=0").fetchall()
        out = []
        for r in rows:
            seq = SEQUENCES[r["kind"]]
            if r["next_step"] >= len(seq):
                continue
            created = datetime.fromisoformat(r["created_at"])
            if due_at(created, r["next_step"], r["kind"], self.business.window) <= now:
                out.append(r)
        return out

    def tick(self) -> int:
        """Send everything that's due. Run from cron / a scheduler every few minutes."""
        sent = 0
        for r in self.due():
            seq = SEQUENCES[r["kind"]]
            step = seq[r["next_step"]]
            first_ever = self.db.execute(
                "SELECT COUNT(*) FROM messages WHERE phone=? AND direction='out'", (r["phone"],)).fetchone()[0] == 0
            ctx = Context(first=r["name"].split()[0], business=self.business.name, service=r["service"],
                          phone=self.business.phone, amount=r["amount"])
            body = self.writer.personalize(render(step.template, ctx, first_ever), ctx, self._history(r["phone"]))
            self.sms.send(r["phone"], body)
            last = r["next_step"] + 1 >= len(seq)
            with self.db:
                self.db.execute("UPDATE opportunities SET next_step=next_step+1, status=? WHERE id=?",
                                ("completed" if last else "active", r["id"]))
                self._log(r["id"], r["phone"], "out", body)
            sent += 1
        return sent

    # ---------------------------------------------------------------- inbound

    def handle_reply(self, phone: str, body: str) -> dict:
        phone = normalize_phone(phone)
        opp = self.db.execute(
            "SELECT o.*, c.name FROM opportunities o JOIN contacts c USING (phone) WHERE o.phone=? "
            "ORDER BY o.created_at DESC LIMIT 1", (phone,)).fetchone()
        text = body.strip()
        if text.lower() in ("start", "unstop", "yes start"):
            with self.db:
                self.db.execute("UPDATE contacts SET opted_out=0 WHERE phone=?", (phone,))
                self._log(opp["id"] if opp else None, phone, "in", body, "start")
            return {"intent": "start", "status": opp["status"] if opp else None}

        intent = self.writer.classify(text, self._history(phone))
        with self.db:
            self._log(opp["id"] if opp else None, phone, "in", body, intent)
        if intent == "help":
            self.sms.send(phone, HELP_REPLY.format(business=self.business.name, phone=self.business.phone))
            return {"intent": intent, "status": opp["status"] if opp else None}
        if intent == "stop":
            with self.db:
                self.db.execute("UPDATE contacts SET opted_out=1 WHERE phone=?", (phone,))
                self.db.execute("UPDATE opportunities SET status='opted_out' WHERE phone=? "
                                "AND status IN ('active','engaged')", (phone,))
            self.sms.send(phone, STOP_REPLY.format(business=self.business.name))
            return {"intent": intent, "status": "opted_out"}
        if opp is None:
            self.notify(f"Text from unknown number {phone}: {body!r}")
            return {"intent": intent, "status": None}

        status, alert = REPLY_ACTIONS[intent]
        # Any human reply pauses automation; a person takes it from here.
        if opp["status"] in ("active", "engaged"):
            with self.db:
                self.db.execute("UPDATE opportunities SET status=?, outcome=COALESCE(outcome, ?) WHERE id=?",
                                (status, intent if status == "lost" else None, opp["id"]))
        if alert:
            amount = f" (${opp['amount']:,.0f})" if opp["amount"] else ""
            self.notify(f"{opp['name']} {phone} re {opp['service']}{amount}: {alert} They said: {body!r}")
        return {"intent": intent, "status": status, "opportunity": opp["id"]}

    def mark(self, opportunity_id: str, outcome: str) -> None:
        """Record the result: booked, won, or lost (stops any remaining follow-ups)."""
        if outcome not in ("booked", "won", "lost"):
            raise ValueError("outcome must be booked, won, or lost")
        with self.db:
            cur = self.db.execute("UPDATE opportunities SET status=?, outcome=? WHERE id=?",
                                  (outcome, outcome, opportunity_id))
        if cur.rowcount == 0:
            raise ValueError(f"No opportunity {opportunity_id}")

    # ---------------------------------------------------------------- reporting

    def pipeline(self) -> dict:
        rows = self.db.execute(
            "SELECT kind, status, COUNT(*) n, COALESCE(SUM(amount), 0) value FROM opportunities "
            "GROUP BY kind, status").fetchall()
        summary: dict[str, dict] = {}
        for r in rows:
            summary.setdefault(r["kind"], {})[r["status"]] = {"count": r["n"], "value": r["value"]}
        replies = self.db.execute("SELECT COUNT(DISTINCT phone) FROM messages WHERE direction='in'").fetchone()[0]
        contacted = self.db.execute("SELECT COUNT(DISTINCT phone) FROM messages WHERE direction='out'").fetchone()[0]
        return {"by_kind": summary, "contacted": contacted, "replied": replies,
                "reply_rate": round(replies / contacted, 3) if contacted else None}

    # ---------------------------------------------------------------- internals

    def _history(self, phone: str) -> list[str]:
        rows = self.db.execute("SELECT direction, body FROM messages WHERE phone=? ORDER BY id", (phone,)).fetchall()
        return [f"{r['direction']}: {r['body']}" for r in rows]

    def _log(self, opp: str | None, phone: str, direction: str, body: str, intent: str | None = None) -> None:
        self.db.execute("INSERT INTO messages (opportunity, phone, direction, body, intent, at) VALUES (?,?,?,?,?,?)",
                        (opp, phone, direction, body, intent, _iso(self.now())))
