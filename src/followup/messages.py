"""Writing outbound texts and understanding replies.

Templates work with no API key. Set ANTHROPIC_API_KEY to let Claude personalize
messages and classify replies the keyword rules can't.
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

_HERE = Path(__file__).resolve().parent
PROMPTS = _HERE / "prompts" if (_HERE / "prompts").is_dir() else _HERE.parents[1] / "prompts"

TEMPLATES = {
    "lead_instant": "Hi {first}, this is {business}. Thanks for reaching out about {service}! "
                    "What's a good time for us to come take a look? Reply here or call {phone}.",
    "lead_day1": "Hi {first}, {business} here following up on {service}. We have openings this week. "
                 "Want me to grab one for you?",
    "lead_day3": "Hi {first}, still need help with {service}? Happy to answer any questions by text.",
    "lead_final": "Hi {first}, last check-in from {business} about {service}. If the timing's not right, "
                  "no worries. Just text us whenever you're ready.",
    "estimate_checkin": "Hi {first}, it's {business}. Did you get a chance to look over the {service} "
                        "estimate{amount_clause}? Happy to walk through any of it.",
    "estimate_value": "Hi {first}, quick note on your {service} estimate: questions about options, "
                      "timing, or financing are common. Want to talk through any of those?",
    "estimate_offer": "Hi {first}, {business} here. We can still get your {service} on the schedule. "
                      "Reply YES and we'll find a time that works.",
    "estimate_final": "Hi {first}, closing out your {service} estimate on our end. If you'd still like "
                      "to move forward later, just reply and we'll pick it back up.",
}

OPT_OUT_FOOTER = " Reply STOP to opt out."
STOP_WORDS = {"stop", "stopall", "unsubscribe", "cancel", "end", "quit", "revoke", "optout", "opt out"}
HELP_WORDS = {"help", "info"}


@dataclass
class Context:
    first: str
    business: str
    service: str
    phone: str = ""
    amount: float | None = None


def render(template: str, ctx: Context, first_message: bool) -> str:
    amount_clause = f" (${ctx.amount:,.0f})" if ctx.amount else ""
    text = TEMPLATES[template].format(first=ctx.first, business=ctx.business, service=ctx.service,
                                      phone=ctx.phone, amount_clause=amount_clause)
    return text + (OPT_OUT_FOOTER if first_message else "")


# ---------------------------------------------------------------- reply intents

INTENTS = ("stop", "help", "book", "question", "reschedule", "price_objection", "not_interested",
           "already_hired", "other")

RULES: list[tuple[str, re.Pattern]] = [
    ("already_hired", re.compile(r"\b(went with|hired|chose|picked) (someone|another|a different)|already (got|had|done|fixed|taken care)", re.I)),
    ("not_interested", re.compile(r"\b(not interested|no thanks|no thank you|don'?t (need|want)|leave me alone|wrong number)\b", re.I)),
    ("price_objection", re.compile(r"\b(too (much|expensive|high|pricey)|cheaper|lower (price|quote)|discount|can'?t afford|budget\w*|price match|more than (we|i) (wanted|expected|thought|budgeted|can)|out of (our|my) (price range|budget))", re.I)),
    ("reschedule", re.compile(r"\b(reschedul|another (day|time)|push (it )?back|next week instead|different (day|time))", re.I)),
    ("book", re.compile(r"^\s*(yes|yep|yeah|sure|ok|okay|y)\b|\b(book|schedule|come out|set (it|that) up|let'?s do it|go ahead|move forward|available|tomorrow|today|monday|tuesday|wednesday|thursday|friday|saturday|\d{1,2}(:\d{2})?\s*(am|pm))\b", re.I)),
    ("question", re.compile(r"\?|\b(how (much|long)|what|when|do you|does it|is there|warranty|financing)\b", re.I)),
]


def classify_rules(body: str) -> str:
    text = body.strip()
    if text.lower().strip(" .!") in STOP_WORDS:
        return "stop"
    if text.lower().strip(" .!?") in HELP_WORDS:
        return "help"
    for intent, pattern in RULES:
        if pattern.search(text):
            return intent
    return "other"


class Writer(Protocol):
    def classify(self, body: str, history: list[str]) -> str: ...
    def personalize(self, draft: str, ctx: Context, history: list[str]) -> str: ...


class TemplateWriter:
    def classify(self, body, history):
        return classify_rules(body)

    def personalize(self, draft, ctx, history):
        return draft


class ClaudeWriter:
    """Uses Claude for ambiguous replies and light personalization.
    Compliance-critical paths (STOP/HELP) never depend on the model."""

    def __init__(self, api_key: str | None = None, model: str = "claude-haiku-5-5") -> None:
        self.api_key = api_key or os.environ["ANTHROPIC_API_KEY"]
        self.model = model

    def _call(self, system: str, user: str, max_tokens: int = 300) -> str:
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=json.dumps({"model": self.model, "max_tokens": max_tokens, "system": system,
                             "messages": [{"role": "user", "content": user}]}).encode(),
            headers={"x-api-key": self.api_key, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read())["content"][0]["text"].strip()

    def classify(self, body, history):
        quick = classify_rules(body)
        if quick in ("stop", "help"):
            return quick
        system = (PROMPTS / "classify-reply.md").read_text()
        out = self._call(system, json.dumps({"reply": body, "our_previous_texts": history[-3:]}), 20).lower()
        return out if out in INTENTS else quick

    def personalize(self, draft, ctx, history):
        system = (PROMPTS / "write-followup-sms.md").read_text()
        out = self._call(system, json.dumps({"draft": draft, "customer_first_name": ctx.first,
                                             "service": ctx.service, "business": ctx.business,
                                             "previous_texts": history[-3:]}))
        # Keep the compliance footer and length limits no matter what the model returns.
        if not out or len(out) > 320:
            return draft
        if draft.endswith(OPT_OUT_FOOTER) and not out.endswith(OPT_OUT_FOOTER):
            out += OPT_OUT_FOOTER
        return out
