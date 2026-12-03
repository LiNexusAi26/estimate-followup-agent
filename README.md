# estimate-followup-agent

**Automated text follow-up for contractors: new leads get a reply in under a minute, and unsold estimates get chased until the customer answers.** Replies are sorted by AI, and anything that needs a human goes straight to the owner's phone.

![What it does](docs/explainer.gif)

*Animated overview of what it does. Full-resolution video: [docs/explainer.mp4](docs/explainer.mp4)*

## The problem

Home-service businesses lose most of their revenue *after* the phone rings:

- **Slow speed to lead.** Homeowners with a broken AC call down the list until someone answers. The first company to respond usually gets the job, yet many contractors take hours to call back.
- **Estimates go cold.** A $6,000 replacement quote gets emailed and never followed up. Most homeowners who go quiet are undecided, not lost, and a short check-in at day 2 or day 5 converts a real share of them.
- **No time.** The owner is on a roof or under a house. Follow-up is the first thing that slips.

## What it does

```
Missed call / web form ──► add lead ──► text in < 1 min ──► day 1 ──► day 3 ──► day 7
Quote sent ──────────────► add estimate ──► day 2 ──► day 5 ──► day 10 ──► day 21
                                    │
              customer replies ◄────┘
                    │
     STOP ──► unsubscribe instantly, confirm, never text again
     "yes, Thursday?" / "too expensive" / question ──► pause automation, alert the owner with context
     "went with someone else" ──► mark lost, stop
```

```
$ followup demo
Mon Dec 07 09:03 AM: scheduler tick
  [SMS -> +14045550123] Hi Dana, this is Peachtree Comfort HVAC. Thanks for reaching out about AC not cooling! What's a good time for us to come take a look? Reply here or call (404) 555-0100. Reply STOP to opt out.
  [SMS -> +14045550188] Hi Marcus, it's Peachtree Comfort HVAC. Did you get a chance to look over the heat pump replacement estimate ($8,400)? ...
Mon Dec 07 09:03 PM: scheduler tick at 9pm: quiet hours, nothing goes out
Thu Dec 10 10:03 AM: Marcus replies
  [OWNER ALERT] Marcus Hill +14045550188 re heat pump replacement ($8,400): Price concern: consider options or financing. They said: "Honestly it's more than we budgeted"
```

## Design decisions

- **Compliance is not left to the model.** STOP, HELP and START are handled by exact keyword rules before any AI runs. The opt-out footer goes on the first message to each person, even after AI rewording. Scheduled texts only go out from 9am to 8pm in the business's timezone, and the instant reply to someone who just called is the only exception.
- **A human reply ends automation.** Any real response pauses the sequence and alerts the owner, so customers never get a canned "just checking in!" after they've asked a question.
- **One sequence per person.** Sending an estimate supersedes their open lead sequence, so nobody gets texts from both.
- **AI is optional and bounded.** It works with templates and keyword triage out of the box. With `ANTHROPIC_API_KEY` set, Claude classifies ambiguous replies and lightly personalizes drafts, and is constrained by length checks, a fallback to the template, and prompts that forbid inventing prices or deadlines.
- **Inbound webhooks are signature-verified** with Twilio's HMAC scheme, so a forged POST can't mark leads as booked or opt people out.
- **No dependencies in the core.** It uses only the Python standard library (SQLite, `urllib`, `http.server`). MCP support is an optional extra.

## Run it

```bash
pip install -e ".[mcp]"
followup demo                     # 3 weeks of follow-ups in 2 seconds, no accounts needed
```

Production, with Twilio:

```bash
export TWILIO_ACCOUNT_SID=AC... TWILIO_AUTH_TOKEN=... TWILIO_FROM=+14045550100
export BUSINESS_NAME="Peachtree Comfort HVAC" BUSINESS_PHONE="(404) 555-0100"
export PUBLIC_URL=https://followup.example.com   # used to verify webhook signatures
export ANTHROPIC_API_KEY=...                      # optional
followup serve --port 8080
```

Point your Twilio number's "A message comes in" webhook at `https://<your-host>/sms/inbound`. A US 10DLC campaign registration is required for business texting.

## Use it from an agent or n8n (MCP)

```bash
followup mcp     # stdio; or: followup mcp --transport streamable-http
```

| Tool | Use |
|---|---|
| `add_lead` | Missed call, web form or voicemail: start speed-to-lead |
| `add_estimate` | Quote sent: start estimate follow-up |
| `record_reply` | Feed in a reply if SMS arrives via n8n or Zapier instead of the webhook |
| `mark_outcome` | booked / won / lost (stops follow-ups) |
| `pipeline_summary` | Counts, dollar value by status, reply rate |
| `send_due_followups` | Manual tick |

It pairs with [receptionist-mcp](https://github.com/LiNexusAi26/receptionist-mcp). When the voice receptionist can't book a caller, `add_lead` keeps them from slipping away.

## Prompts

- [`classify-reply.md`](prompts/classify-reply.md): the reply-intent classifier Claude uses.
- [`write-followup-sms.md`](prompts/write-followup-sms.md): rewrites template drafts to sound human, with guardrails against invented prices or pressure tactics.
- [`estimate-objection-playbook.md`](prompts/estimate-objection-playbook.md): drafts the owner's personal reply to price objections and questions.

## Tests

`pytest` covers sequence timing, quiet hours, STOP, HELP and START handling, superseding, outcome tracking, 11 reply-classification cases, the Twilio request shape, signature verification (including a live webhook rejecting a forged POST), and the MCP tools end to end.

## License

MIT
