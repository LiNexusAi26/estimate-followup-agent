from datetime import datetime, timedelta, timezone

import pytest

from followup.cadence import SendWindow, due_at
from followup.engine import Business, FollowupEngine
from followup.messages import OPT_OUT_FOOTER, classify_rules
from followup.sms import ConsoleSMS, TwilioSMS, verify_twilio_signature

MON_9AM_ET = datetime(2026, 12, 7, 14, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


@pytest.fixture
def setup():
    clock, sms, alerts = Clock(MON_9AM_ET), ConsoleSMS(echo=False), []
    eng = FollowupEngine(Business("Acme HVAC", "(404) 555-0100"), sms, now=clock, notify=alerts.append)
    return eng, sms, clock, alerts


def test_quiet_hours_defer_to_next_morning():
    w = SendWindow(timezone="America/New_York")
    late = datetime(2026, 12, 8, 2, 30, tzinfo=timezone.utc)  # Mon 9:30pm ET
    assert w.next_allowed(late).isoformat() == "2026-12-08T09:00:00-05:00"
    # ...but an instant reply to someone who just called is fine
    assert due_at(late, 0, "lead", w) == late + timedelta(minutes=1)
    assert due_at(late - timedelta(days=1), 1, "lead", w).hour == 9


def test_lead_sequence_runs_and_completes(setup):
    eng, sms, clock, _ = setup
    eng.add("lead", "Dana Brooks", "404-555-0123", "AC repair")
    assert eng.tick() == 0  # nothing until a minute passes
    clock.advance(minutes=1)
    assert eng.tick() == 1 and sms.sent[-1][1].endswith(OPT_OUT_FOOTER)
    for days in (1, 2, 4):
        clock.advance(days=days)
        assert eng.tick() == 1
        assert not sms.sent[-1][1].endswith(OPT_OUT_FOOTER)  # footer only on first contact
    clock.advance(days=30)
    assert eng.tick() == 0
    assert eng.pipeline()["by_kind"]["lead"]["completed"]["count"] == 1


def test_stop_is_immediate_and_permanent(setup):
    eng, sms, clock, _ = setup
    eng.add("lead", "Dana", "4045550123", "AC repair")
    clock.advance(minutes=1); eng.tick()
    eng.handle_reply("+1 (404) 555-0123", "Stop")
    assert "unsubscribed" in sms.sent[-1][1]
    eng.add("estimate", "Dana", "4045550123", "AC install", 5000)  # even a new estimate
    clock.advance(days=30)
    assert eng.tick() == 0


def test_reply_pauses_automation_and_alerts_owner(setup):
    eng, sms, clock, alerts = setup
    eng.add("estimate", "Marcus Hill", "4045550188", "heat pump", 8400, created_at=clock() - timedelta(days=2))
    assert eng.tick() == 1 and "$8,400" in sms.sent[-1][1]
    r = eng.handle_reply("4045550188", "It's more than we budgeted honestly")
    assert r["intent"] == "price_objection" and r["status"] == "engaged"
    assert "Price concern" in alerts[-1] and "$8,400" in alerts[-1]
    clock.advance(days=30)
    assert eng.tick() == 0


def test_lost_and_help(setup):
    eng, sms, _, _ = setup
    eng.add("lead", "Lee", "4045550999", "duct cleaning")
    assert eng.handle_reply("4045550999", "help")["intent"] == "help" and "STOP" in sms.sent[-1][1]
    assert eng.handle_reply("4045550999", "we went with another company, thanks")["status"] == "lost"


def test_new_estimate_supersedes_open_lead(setup):
    eng, sms, clock, _ = setup
    eng.add("lead", "Dana", "4045550123", "AC repair")
    eng.add("estimate", "Dana", "4045550123", "AC replacement", 6200)
    clock.advance(days=30)
    eng.tick()
    assert all("estimate" in b or "replacement" in b for _, b in sms.sent)


def test_mark_outcome(setup):
    eng, _, clock, _ = setup
    opp = eng.add("estimate", "Ana", "4045550111", "water heater", 1800)
    eng.mark(opp, "won")
    clock.advance(days=30)
    assert eng.tick() == 0
    with pytest.raises(ValueError):
        eng.mark("nope", "won")


@pytest.mark.parametrize("text,intent", [
    ("STOP", "stop"), ("unsubscribe", "stop"), ("Yes", "book"), ("can you do thursday at 2pm", "book"),
    ("how much for the 16 SEER option?", "question"), ("not interested", "not_interested"),
    ("Can we do another day instead?", "reschedule"), ("way too expensive", "price_objection"),
    ("already got it fixed", "already_hired"), ("ok cool", "book"), ("👍", "other"),
])
def test_classifier(text, intent):
    assert classify_rules(text) == intent


def test_twilio_request_and_signature():
    calls = []
    sms = TwilioSMS("AC123", "secret", from_number="+14045550100",
                    post=lambda url, form, headers: calls.append((url, form, headers)) or {"sid": "SM1"})
    assert sms.send("+14045550123", "hi") == "SM1"
    url, form, headers = calls[0]
    assert url.endswith("/Accounts/AC123/Messages.json") and form["From"] == "+14045550100"
    assert headers["Authorization"].startswith("Basic ")
    # Independent computation of Twilio's scheme: HMAC-SHA1(token, url + sorted k+v), base64.
    import base64, hashlib, hmac
    url = "https://example.com/sms/inbound"
    params = {"From": "+14045550123", "Body": "yes", "To": "+14045550100"}
    payload = url + "Body" + "yes" + "From" + "+14045550123" + "To" + "+14045550100"
    good = base64.b64encode(hmac.new(b"tok", payload.encode(), hashlib.sha1).digest()).decode()
    assert verify_twilio_signature("tok", url, params, good)
    assert not verify_twilio_signature("tok", url, {**params, "Body": "STOP"}, good)  # tampered
    assert not verify_twilio_signature("tok", url, params, "")


def test_webhook_rejects_forged_requests(setup):
    import base64, hashlib, hmac, threading, urllib.error, urllib.parse, urllib.request
    from http.server import ThreadingHTTPServer
    from followup.app import make_handler

    eng, _, _, alerts = setup
    eng.add("lead", "Dana", "4045550123", "AC repair")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(eng, "tok", None))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}/sms/inbound"
    params = {"From": "+14045550123", "Body": "yes please come tomorrow"}

    def post(sig):
        req = urllib.request.Request(url, urllib.parse.urlencode(params).encode(), {"X-Twilio-Signature": sig})
        try:
            return urllib.request.urlopen(req, timeout=5).status
        except urllib.error.HTTPError as e:
            return e.code

    assert post("forged") == 403 and not alerts
    payload = url + "".join(k + params[k] for k in sorted(params))
    sig = base64.b64encode(hmac.new(b"tok", payload.encode(), hashlib.sha1).digest()).decode()
    assert post(sig) == 200 and "Ready to book" in alerts[-1]
    srv.shutdown()


def test_mcp_tools():
    import anyio
    from mcp.client import Client
    from followup.app import mcp_server

    eng = FollowupEngine(Business("Acme", "1"), ConsoleSMS(echo=False), now=lambda: MON_9AM_ET)

    async def go():
        async with Client(mcp_server(eng)) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert {"add_lead", "add_estimate", "mark_outcome", "pipeline_summary"} <= names
            r = await c.call_tool("add_estimate", {"name": "Ana", "phone": "4045550111",
                                                   "service": "water heater", "amount": 1800})
            assert not r.is_error
            bad = await c.call_tool("add_lead", {"name": "x", "phone": "12", "service": "y"})
            assert bad.is_error and "Invalid phone" in bad.content[0].text

    anyio.run(go)
