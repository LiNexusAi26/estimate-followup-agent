"""When to send each follow-up: sequences, quiet hours, and stop conditions."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Step:
    after: timedelta      # measured from when the lead/estimate was created
    template: str         # key into the message templates


# Speed-to-lead: first touch inside a minute, then 1 / 3 / 7 days.
NEW_LEAD = (
    Step(timedelta(minutes=1), "lead_instant"),
    Step(timedelta(days=1), "lead_day1"),
    Step(timedelta(days=3), "lead_day3"),
    Step(timedelta(days=7), "lead_final"),
)

# Unsold estimates: most homeowners who go quiet are undecided, not lost.
ESTIMATE = (
    Step(timedelta(days=2), "estimate_checkin"),
    Step(timedelta(days=5), "estimate_value"),
    Step(timedelta(days=10), "estimate_offer"),
    Step(timedelta(days=21), "estimate_final"),
)

SEQUENCES = {"lead": NEW_LEAD, "estimate": ESTIMATE}


@dataclass(frozen=True)
class SendWindow:
    """Only text people at reasonable hours, in *their* timezone. Many US states restrict
    marketing texts to roughly 8am-8pm (some 9pm); default to the conservative window."""

    timezone: str = "America/New_York"
    start: time = time(9, 0)
    end: time = time(20, 0)
    days: frozenset[int] = field(default_factory=lambda: frozenset(range(7)))  # 0=Mon
    instant_ok_after_hours: bool = True  # replying to someone who just reached out is fine

    def next_allowed(self, when: datetime) -> datetime:
        """Earliest moment at or after `when` inside the window."""
        tz = ZoneInfo(self.timezone)
        local = when.astimezone(tz)
        for _ in range(8):
            if local.weekday() in self.days:
                day_start = local.replace(hour=self.start.hour, minute=self.start.minute, second=0, microsecond=0)
                day_end = local.replace(hour=self.end.hour, minute=self.end.minute, second=0, microsecond=0)
                if local < day_start:
                    return day_start
                if local < day_end:
                    return local
            local = (local + timedelta(days=1)).replace(hour=self.start.hour, minute=self.start.minute,
                                                         second=0, microsecond=0)
        raise ValueError("Send window allows no days")


def due_at(created: datetime, step_index: int, kind: str, window: SendWindow) -> datetime:
    step = SEQUENCES[kind][step_index]
    raw = created + step.after
    if step_index == 0 and kind == "lead" and window.instant_ok_after_hours:
        return raw  # they just contacted us; answering right away is expected, not spam
    return window.next_allowed(raw)
