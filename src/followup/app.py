"""Entry points: Twilio webhook + scheduler, MCP server, and a time-travel demo.

    followup serve      # inbound SMS webhook on :8080 and a scheduler that sends due texts
    followup mcp        # MCP server so an agent / n8n / Claude can add leads and read the pipeline
    followup demo       # simulate three weeks of follow-ups in a few seconds
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .cadence import SendWindow
from .engine import Business, FollowupEngine
from .messages import ClaudeWriter, TemplateWriter
from .sms import ConsoleSMS, TwilioSMS, verify_twilio_signature


def engine_from_env(db: str | None = None) -> FollowupEngine:
    business = Business(
        name=os.getenv("BUSINESS_NAME", "Peachtree Comfort HVAC"),
        phone=os.getenv("BUSINESS_PHONE", "(404) 555-0100"),
        window=SendWindow(timezone=os.getenv("BUSINESS_TIMEZONE", "America/New_York")),
    )
    if os.getenv("TWILIO_ACCOUNT_SID"):
        sms = TwilioSMS(os.environ["TWILIO_ACCOUNT_SID"], os.environ["TWILIO_AUTH_TOKEN"],
                        from_number=os.getenv("TWILIO_FROM", ""),
                        messaging_service_sid=os.getenv("TWILIO_MESSAGING_SERVICE_SID", ""))
    else:
        sms = ConsoleSMS()
    writer = ClaudeWriter() if os.getenv("ANTHROPIC_API_KEY") else TemplateWriter()
    return FollowupEngine(business, sms, db or os.getenv("FOLLOWUP_DB", "followup.db"), writer=writer)


# ---------------------------------------------------------------- webhook


def make_handler(engine: FollowupEngine, auth_token: str | None, public_url: str | None):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            if self.path.split("?")[0] != "/sms/inbound":
                self.send_error(404)
                return
            length = int(self.headers.get("Content-Length", 0))
            params = dict(urllib.parse.parse_qsl(self.rfile.read(length).decode()))
            if auth_token:
                url = (public_url or f"http://{self.headers['Host']}") + self.path
                if not verify_twilio_signature(auth_token, url, params, self.headers.get("X-Twilio-Signature", "")):
                    self.send_error(403, "bad signature")
                    return
            if params.get("From") and params.get("Body") is not None:
                engine.handle_reply(params["From"], params["Body"])
            self.send_response(200)
            self.send_header("Content-Type", "text/xml")
            self.end_headers()
            self.wfile.write(b"<?xml version=\"1.0\" encoding=\"UTF-8\"?><Response></Response>")

        def log_message(self, *args):
            pass

    return Handler


def serve(port: int, interval: int) -> None:
    engine = engine_from_env()
    token = os.getenv("TWILIO_AUTH_TOKEN")
    if not token:
        print("WARNING: TWILIO_AUTH_TOKEN not set, so inbound webhooks are NOT signature-checked (dev only).")

    def scheduler():
        while True:
            try:
                n = engine.tick()
                if n:
                    print(f"sent {n} follow-up(s)")
            except Exception as exc:  # noqa: BLE001 - keep the loop alive; next tick retries
                print(f"tick failed: {exc}")
            time.sleep(interval)

    threading.Thread(target=scheduler, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(engine, token, os.getenv("PUBLIC_URL")))
    print(f"Inbound SMS webhook: POST http://127.0.0.1:{port}/sms/inbound (expose with a tunnel or reverse proxy)")
    server.serve_forever()


# ---------------------------------------------------------------- MCP


def mcp_server(engine: FollowupEngine):
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    mcp = MCPServer(name="estimate-followup", version="0.1.0",
                    instructions="Track contractor leads and estimates and automate SMS follow-up. "
                                 "Add a lead right after a missed call or web form; add an estimate after "
                                 "sending a quote. Record outcomes so follow-ups stop.")
    writes = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)

    def guard(fn):
        try:
            return fn()
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(annotations=writes)
    def add_lead(name: str, phone: str, service: str) -> dict:
        """Start speed-to-lead follow-up for a new inquiry (texts within a minute, then day 1/3/7).

        Args:
            name: Customer's name.
            phone: Customer's mobile number, any format.
            service: What they asked about, e.g. "AC not cooling".
        """
        return {"opportunity_id": guard(lambda: engine.add("lead", name, phone, service))}

    @mcp.tool(annotations=writes)
    def add_estimate(name: str, phone: str, service: str, amount: float | None = None) -> dict:
        """Start follow-up on a sent estimate (texts on day 2/5/10/21 unless they reply).

        Args:
            name: Customer's name.
            phone: Customer's mobile number.
            service: Job quoted, e.g. "3-ton heat pump replacement".
            amount: Estimate total in dollars.
        """
        return {"opportunity_id": guard(lambda: engine.add("estimate", name, phone, service, amount))}

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True))
    def mark_outcome(opportunity_id: str, outcome: str) -> dict:
        """Record that a lead/estimate was booked, won, or lost. Stops remaining follow-ups.

        Args:
            opportunity_id: Id returned by add_lead / add_estimate.
            outcome: One of booked, won, lost.
        """
        guard(lambda: engine.mark(opportunity_id, outcome))
        return {"ok": True}

    @mcp.tool(annotations=writes)
    def record_reply(phone: str, body: str) -> dict:
        """Process a customer's text reply (if your SMS webhook goes through n8n/Zapier instead of this app)."""
        return guard(lambda: engine.handle_reply(phone, body))

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
    def pipeline_summary() -> dict:
        """Counts and dollar value of leads/estimates by status, plus reply rate."""
        return engine.pipeline()

    @mcp.tool(annotations=writes)
    def send_due_followups() -> dict:
        """Send every follow-up text that is due now (normally the scheduler does this)."""
        return {"sent": engine.tick()}

    return mcp


# ---------------------------------------------------------------- demo


def demo() -> None:
    clock = {"now": datetime(2026, 12, 7, 14, 0, tzinfo=timezone.utc)}  # Mon 9:00 ET
    sms = ConsoleSMS()
    engine = FollowupEngine(Business("Peachtree Comfort HVAC", "(404) 555-0100"), sms,
                            now=lambda: clock["now"], notify=lambda m: print(f"  [OWNER ALERT] {m}"))

    def at(hours: float, label: str):
        clock["now"] += timedelta(hours=hours)
        local = clock["now"].astimezone(engine.business.window.next_allowed(clock["now"]).tzinfo)
        print(f"\n{local:%a %b %d %I:%M %p}: {label}")

    print("== Day 0")
    at(0, "Missed call from Dana -> add lead; estimate already sent to Marcus last week")
    dana = engine.add("lead", "Dana Brooks", "404-555-0123", "AC not cooling")
    engine.add("estimate", "Marcus Hill", "404-555-0188", "heat pump replacement", 8400,
               created_at=clock["now"] - timedelta(days=2))
    engine.add("lead", "Priya Shah", "404-555-0144", "furnace tune-up")
    at(0.05, "scheduler tick"); engine.tick()
    at(2, "Priya replies"); engine.handle_reply("404-555-0144", "STOP")
    at(10, "scheduler tick at 9pm: quiet hours, nothing goes out"); print(f"  sent {engine.tick()}")
    at(13, "next morning tick"); engine.tick()
    at(48, "Marcus replies"); engine.handle_reply("4045550188", "Honestly it's more than we budgeted")
    at(2, "Dana replies"); engine.handle_reply("+14045550123", "yes can you come tomorrow at 10am?")
    engine.mark(dana, "booked")
    at(24 * 14, "two weeks later: tick"); print(f"  sent {engine.tick()}")
    print("\nPipeline:", json.dumps(engine.pipeline(), indent=2))


def main() -> None:
    p = argparse.ArgumentParser(prog="followup")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=8080)
    s.add_argument("--interval", type=int, default=60, help="seconds between scheduler ticks")
    m = sub.add_parser("mcp")
    m.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    sub.add_parser("demo")
    args = p.parse_args()
    if args.cmd == "serve":
        serve(args.port, args.interval)
    elif args.cmd == "mcp":
        mcp_server(engine_from_env()).run(args.transport)
    else:
        demo()


if __name__ == "__main__":
    main()
