"""How well is Dispute Desk doing?

Compares disputes we responded to (submitted evidence through Dispute Desk) against every other dispute
on the account (the baseline: handled by hand or not answered at all). Also checks whether the engine's
"strong / moderate / weak" rating predicts real outcomes.

Pure function over plain data so it is easy to test. Win rates come with a 95% Wilson interval, because
with a handful of disputes a single result swings the percentage a lot.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

WON, LOST = "won", "lost"
OPEN = {"needs_response", "warning_needs_response", "under_review", "warning_under_review",
        "appeal_needs_response", "appeal_under_review"}
MIN_FOR_CONCLUSION = 20


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    if n == 0:
        return None
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, centre - half), min(1.0, centre + half)


@dataclass
class Group:
    won: int = 0
    lost: int = 0
    pending: int = 0
    other: int = 0  # prevented, inquiry closed, ...
    recovered: dict[str, int] = field(default_factory=dict)  # currency -> minor units
    lost_amount: dict[str, int] = field(default_factory=dict)

    @property
    def decided(self) -> int:
        return self.won + self.lost

    @property
    def total(self) -> int:
        return self.decided + self.pending + self.other

    @property
    def win_rate(self) -> float | None:
        return self.won / self.decided if self.decided else None

    @property
    def interval(self) -> tuple[float, float] | None:
        return wilson(self.won, self.decided)

    @property
    def enough_data(self) -> bool:
        return self.decided >= MIN_FOR_CONCLUSION

    def add(self, status: str, amount: int, currency: str) -> None:
        if status == WON:
            self.won += 1
            self.recovered[currency] = self.recovered.get(currency, 0) + amount
        elif status == LOST:
            self.lost += 1
            self.lost_amount[currency] = self.lost_amount.get(currency, 0) + amount
        elif status in OPEN:
            self.pending += 1
        else:
            self.other += 1


@dataclass
class Stats:
    handled: Group
    baseline: Group
    accepted: Group
    by_strength: dict[str, Group]
    by_reason: dict[str, Group]
    open_now: int
    total: int


def compute(disputes: list[dict], responses: dict[str, dict], outcomes: dict[str, dict]) -> Stats:
    """disputes: Stripe dispute dicts (id, status, reason, amount, currency).
    responses: db.responses()  outcomes: db.outcomes() (covers disputes older than the Stripe list)."""
    merged: dict[str, dict] = {}
    for o in outcomes.values():
        merged[o["dispute_id"]] = {"id": o["dispute_id"], "status": o["status"], "reason": o["reason"],
                                   "amount": o["amount"], "currency": o["currency"]}
    for d in disputes:  # Stripe's live status wins over what a webhook told us earlier
        merged[d["id"]] = d

    handled, baseline, accepted = Group(), Group(), Group()
    by_strength: dict[str, Group] = {}
    by_reason: dict[str, Group] = {}
    open_now = 0
    for d in merged.values():
        status, amount, cur = d["status"], int(d.get("amount") or 0), d.get("currency") or "usd"
        if status in ("needs_response", "warning_needs_response", "appeal_needs_response"):
            open_now += 1
        r = responses.get(d["id"])
        if r and r["action"] == "accepted":
            accepted.add(status, amount, cur)
            continue
        if r and r["action"] == "submitted":
            handled.add(status, amount, cur)
            by_strength.setdefault(r["strength"] or "unknown", Group()).add(status, amount, cur)
            by_reason.setdefault(d.get("reason") or r["reason"] or "unknown", Group()).add(status, amount, cur)
        else:
            baseline.add(status, amount, cur)
    order = {"strong": 0, "moderate": 1, "weak": 2}
    by_strength = dict(sorted(by_strength.items(), key=lambda kv: order.get(kv[0], 9)))
    return Stats(handled, baseline, accepted, by_strength, dict(sorted(by_reason.items())),
                 open_now, len(merged))
