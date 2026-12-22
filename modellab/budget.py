"""Keeping a trial within its spending limit, and adding up what it spent.

Every call is paid for in advance at the most it could cost. When it finishes, that reservation is
replaced by what the call did cost. If the cost of a call cannot be known, its whole reservation counts
as spent. So "upper" never understates spending, and no call starts that could break the limit.
"""

import json
import threading
import time


class Ledger:
    """Money reserved and spent in one trial. Safe to use from several threads."""

    def __init__(self, limit_usd):
        self.limit = limit_usd
        self.spent = 0.0
        self.reserved = {}
        self.closed = None
        self.changed = threading.Condition()

    def available(self):
        with self.changed:
            return self.limit - self.spent - sum(self.reserved.values())

    def reserve(self, call, usd, patience=0.0):
        """Set money aside for a call. Waits for calls in flight, which usually return some of theirs."""
        give_up = time.monotonic() + patience
        with self.changed:
            while not self.closed:
                if self.spent + sum(self.reserved.values()) + usd <= self.limit:
                    self.reserved[call] = usd
                    return True
                remaining = give_up - time.monotonic()
                if not self.reserved or remaining <= 0:
                    return False
                self.changed.wait(remaining)
            return False

    def settle(self, call, usd):
        """Replace a call's reservation with what it cost, or could have cost at most."""
        with self.changed:
            del self.reserved[call]
            self.spent += usd
            self.changed.notify_all()

    def close(self, reason):
        """Let no further call start. The first reason is kept."""
        with self.changed:
            self.closed = self.closed or reason
            self.changed.notify_all()
            return self.closed


def read_log(path):
    """Read a gateway's log. If ModelLab was killed, the last line may be incomplete."""
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            break
    return events


def account(events):
    """Add up a gateway's log. Works on an incomplete log: a call with no outcome counts in full."""
    calls, stopped, refused = {}, None, []
    for event in events:
        kind = event.get("event")
        if kind == "call":
            calls[event["call"]] = {
                **event,
                "outcome": "unknown",
                "measured_usd": 0.0,
                "upper_usd": event["reserved_usd"],
            }
        elif kind == "result":
            calls[event["call"]].update({key: value for key, value in event.items() if key != "event"})
        elif kind == "refused":
            refused.append(event)
        elif kind == "stopped":
            stopped = stopped or event
    ordered = [calls[number] for number in sorted(calls)]
    tokens = {}
    for call in ordered:
        for name, count in (call.get("tokens") or {}).items():
            tokens[name] = tokens.get(name, 0) + count
    return {
        "calls": ordered,
        "refused": refused,
        "stopped": stopped,
        "tokens": tokens,
        "measured_usd": sum(call["measured_usd"] for call in ordered),
        "upper_usd": sum(call["upper_usd"] for call in ordered),
    }
