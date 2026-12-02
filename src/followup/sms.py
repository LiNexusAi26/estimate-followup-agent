"""SMS providers and inbound-webhook verification."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol


class SMSProvider(Protocol):
    def send(self, to: str, body: str) -> str: ...


@dataclass
class ConsoleSMS:
    """Prints instead of sending. Default for local runs and demos."""

    sent: list[tuple[str, str]] = field(default_factory=list)
    echo: bool = True

    def send(self, to: str, body: str) -> str:
        self.sent.append((to, body))
        if self.echo:
            print(f"  [SMS -> {to}] {body}")
        return f"console-{len(self.sent)}"


# (url, form fields, headers) -> parsed JSON response
Poster = Callable[[str, dict[str, str], dict[str, str]], dict]


def _urllib_post(url: str, form: dict[str, str], headers: dict[str, str]) -> dict:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read())


class TwilioSMS:
    def __init__(self, account_sid: str, auth_token: str, from_number: str = "",
                 messaging_service_sid: str = "", post: Poster | None = None) -> None:
        if not (from_number or messaging_service_sid):
            raise ValueError("Set a from number or a messaging service SID")
        self.url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json"
        token = base64.b64encode(f"{account_sid}:{auth_token}".encode()).decode()
        self.headers = {"Authorization": f"Basic {token}"}
        self.sender = ({"MessagingServiceSid": messaging_service_sid} if messaging_service_sid
                       else {"From": from_number})
        self.post = post or _urllib_post

    def send(self, to: str, body: str) -> str:
        return self.post(self.url, {"To": to, "Body": body, **self.sender}, self.headers)["sid"]


def verify_twilio_signature(auth_token: str, url: str, params: dict[str, str], signature: str) -> bool:
    """Reject forged inbound webhooks. Twilio signs URL + sorted POST params with HMAC-SHA1."""
    payload = url + "".join(k + params[k] for k in sorted(params))
    expected = base64.b64encode(hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()).decode()
    return hmac.compare_digest(expected, signature or "")
