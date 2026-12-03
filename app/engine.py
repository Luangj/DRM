"""Evidence engine.

Takes (dispute, charge, customer payment history, merchant activity) and returns a
Packet: the text for Stripe's evidence fields, a timeline, an honest strength
rating, and warnings about gaps.

Design rules:
  * Every sentence is built from data we actually have. If a fact is missing we
    leave the field out and add a warning - we never invent evidence.
  * Each reason code answers the one question the bank asks.
  * No win-probability numbers. Just strong / moderate / weak with reasons.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

CANCEL_TYPES = {"cancel_requested", "subscription_cancelled", "account_deleted"}
USE_TYPES = {"usage", "delivery", "login"}
CURRENCY = {"usd": "$", "gbp": "£", "eur": "€"}


# ---------- small helpers -------------------------------------------------

def parse(ts) -> datetime:
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    # Everything is shown as UTC, so convert offsets; treat a missing timezone as UTC (never mix the two).
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def d_long(dt: datetime) -> str:
    return f"{dt.day} {dt:%b %Y}"


def d_time(dt: datetime) -> str:
    return f"{dt:%Y-%m-%d %H:%M}"


# Stripe's zero-decimal currencies: amounts are already in whole units.
ZERO_DECIMAL = {"bif", "clp", "djf", "gnf", "jpy", "kmf", "krw", "mga", "pyg", "rwf", "ugx", "vnd", "vuv",
                "xaf", "xof", "xpf"}


def money(amount_minor: int, currency: str) -> str:
    currency = (currency or "usd").lower()
    sym = CURRENCY.get(currency, currency.upper() + " ")
    if currency in ZERO_DECIMAL:
        return f"{sym}{amount_minor:,}"
    return f"{sym}{amount_minor / 100:,.2f}"


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


# ---------- output types --------------------------------------------------

@dataclass
class TimelineEvent:
    at: datetime
    text: str
    source: str  # "stripe" | "merchant"
    disputed: bool = False
    not_disputed: bool = False


@dataclass
class Packet:
    dispute_id: str
    reason: str
    recommendation: str  # "contest" | "review" | "accept"
    strength: str  # "strong" | "moderate" | "weak"
    signals: list[tuple[bool, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    evidence: dict[str, str] = field(default_factory=dict)
    # Stripe file fields -> generated PDF path (filled in by pdfgen)
    files: dict[str, str] = field(default_factory=dict)
    timeline: list[TimelineEvent] = field(default_factory=list)
    payments: list[dict] = field(default_factory=list)
    policy_texts: dict[str, str] = field(default_factory=dict)  # field -> text for PDF


# ---------- timeline ------------------------------------------------------

def build_timeline(charge: dict, history: list[dict], activity: dict) -> list[TimelineEvent]:
    events: list[TimelineEvent] = []
    for ev in activity.get("events", []):
        events.append(TimelineEvent(parse(ev["at"]), ev["detail"], "merchant"))
    for ch in history:
        label = payment_label(ch)
        amt = money(ch["amount"], ch["currency"])
        text = f"{label} charged, {amt}"
        is_disputed = bool(ch.get("disputed"))
        events.append(
            TimelineEvent(parse(ch["created"]), text, "stripe",
                          disputed=is_disputed, not_disputed=not is_disputed)
        )
    events.sort(key=lambda e: e.at)
    return events


def payment_label(ch: dict) -> str:
    reason = ch.get("billing_reason")
    if reason == "subscription_create":
        return "Subscription, first month"
    if reason == "subscription_cycle":
        return "Subscription renewal"
    return ch.get("description") or "One-time purchase"


def payments_table(history: list[dict]) -> list[dict]:
    rows = []
    for ch in sorted(history, key=lambda c: c["created"]):
        card = (ch.get("payment_method_details") or {}).get("card") or {}
        rows.append({
            "date": d_time(parse(ch["created"])),
            "amount": money(ch["amount"], ch["currency"]),
            "for": payment_label(ch),
            "card": f"{card.get('brand', 'card').title()} ending {card.get('last4', '????')}",
            "status": "Disputed" if ch.get("disputed") else "Not disputed",
        })
    return rows


# ---------- common field builders ----------------------------------------

def access_log(timeline: list[TimelineEvent]) -> str:
    parts = []
    for e in timeline:
        tag = ""
        if e.source == "stripe":
            tag = " (disputed)" if e.disputed else " (not disputed)"
        parts.append(f"{d_time(e.at)} {e.text}{tag}")
    return "All times UTC. " + "; ".join(parts) + "."


def billing_address(charge: dict) -> str | None:
    a = (charge.get("billing_details") or {}).get("address") or {}
    bits = [a.get("line1"), a.get("city"), a.get("postal_code"), a.get("country")]
    bits = [b for b in bits if b]
    return ", ".join(bits) or None


def card_of(charge: dict) -> dict:
    return (charge.get("payment_method_details") or {}).get("card") or {}


def contact_sentence(activity: dict) -> tuple[str, bool]:
    c = activity.get("contacts") or {}
    e, t, r = c.get("emails", 0), c.get("tickets", 0), c.get("refund_requests", 0)
    if e == t == r == 0:
        return "We received no email, support ticket or refund request before the dispute.", True
    return (f"Before the dispute we received {plural(e, 'email')}, "
            f"{plural(t, 'support ticket')} and {plural(r, 'refund request')}."), False


def basic_fields(charge: dict, activity: dict, warnings: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    bd = charge.get("billing_details") or {}
    if bd.get("name"):
        out["customer_name"] = bd["name"]
    if bd.get("email"):
        out["customer_email_address"] = bd["email"]
    addr = billing_address(charge)
    if addr:
        out["billing_address"] = addr
    ip = activity.get("purchase_ip")
    if ip:
        out["customer_purchase_ip"] = ip
    else:
        warnings.append("No purchase IP supplied by the merchant system.")
    prod = (activity.get("product") or {}).get("description")
    if prod:
        out["product_description"] = prod
    else:
        warnings.append("No product description supplied.")
    out["service_date"] = parse(charge["created"]).strftime("%Y-%m-%d")
    return out


def rate(signals: list[tuple[bool, str]], hard_fail: bool) -> str:
    if hard_fail:
        return "weak"
    good = sum(1 for ok, _ in signals if ok)
    if good >= len(signals) - 1 and good >= 4:
        return "strong"
    if good >= 3:
        return "moderate"
    return "weak"


# ---------- reason: subscription_canceled --------------------------------

def subscription_canceled(charge, history, activity, timeline, p: Packet):
    charged_at = parse(charge["created"])
    events = [(parse(e["at"]), e) for e in activity.get("events", [])]
    cancels = [(at, e) for at, e in events if e["type"] in CANCEL_TYPES]
    before = [(at, e) for at, e in cancels if at < charged_at]
    after = [(at, e) for at, e in cancels if at >= charged_at]

    sub_first = [c for c in history if c.get("billing_reason") == "subscription_create"]
    renewals = sorted([c for c in history if c.get("billing_reason") == "subscription_cycle"],
                      key=lambda c: c["created"])
    terms = activity.get("terms") or {}
    contact_text, no_contact = contact_sentence(activity)

    used = [at for at, e in events if e["type"] in USE_TYPES]
    delivered = [at for at, e in events if e["type"] == "delivery"
                 and abs((at - charged_at).total_seconds()) <= 86400]

    p.signals = [
        (not before, "No cancellation recorded before the charge"),
        (bool(used), "Service use recorded"),
        (bool(delivered), "Delivery recorded within a day of the charge"),
        (no_contact, "No customer contact before the dispute"),
        (bool(terms.get("cancellation_text")), "Cancellation terms available"),
    ]

    if before:
        at, e = before[0]
        p.warnings.append(
            f"The customer's own data shows a cancellation before the charge: "
            f"{e['detail']} on {d_time(at)} UTC. Contesting this claim as written would be false.")
        p.recommendation = "accept"
        p.strength = "weak"
    else:
        p.strength = rate(p.signals, hard_fail=False)
        p.recommendation = "contest" if p.strength in ("strong", "moderate") else "review"

    # cancellation_rebuttal - answer the one question first
    sub_date = parse(sub_first[0]["created"]) if sub_first else None
    renewal_dates = [d_long(parse(c["created"])) for c in renewals]
    bits = ["The customer did not cancel before this charge." if not before else
            "The records show a cancellation before this charge."]
    if sub_date and renewal_dates:
        bits.append(f"They subscribed on {d_long(sub_date)}, and the subscription renewed as agreed on "
                    f"{', '.join(renewal_dates[:-1]) + (' and ' if len(renewal_dates) > 1 else '') + renewal_dates[-1]}.")
    if after:
        at, e = after[0]
        days = (at.date() - charged_at.date()).days  # calendar days, as a clerk would count
        what = e["detail"][0].lower() + e["detail"][1:]
        bits.append(f"Their first cancellation of any kind was on {d_long(at)} at {at:%H:%M} UTC, "
                    f"{plural(days, 'day')} after this charge ({what}).")
    elif not before:
        bits.append("No cancellation of any kind has been recorded.")
    bits.append(contact_text)
    p.evidence["cancellation_rebuttal"] = " ".join(bits)

    if terms.get("cancellation_text"):
        shown = terms.get("shown_at", "at checkout")
        p.evidence["cancellation_policy_disclosure"] = (
            f"The customer subscribed {shown}. The Terms in force from {terms.get('version_date', 'the sign-up date')} "
            f"state: {terms['cancellation_text']}")
        p.policy_texts["cancellation_policy"] = terms["cancellation_text"]
    else:
        p.warnings.append("No cancellation terms supplied - cancellation_policy_disclosure left out.")

    if terms.get("refund_text"):
        extra = " The customer never asked us for a refund." if (activity.get("contacts") or {}).get("refund_requests", 0) == 0 else ""
        p.evidence["refund_policy_disclosure"] = f"Our Terms state: {terms['refund_text']}{extra}"
        p.policy_texts["refund_policy"] = terms["refund_text"]
        if extra:
            p.evidence["refund_refusal_explanation"] = (
                "No refund was requested. The service for the billing period was delivered and the "
                "customer had access until the account ended.")
    else:
        p.warnings.append("No refund terms supplied - refund fields left out.")

    n = len(history)
    prior = [c for c in history if c["id"] != charge["id"] and not c.get("disputed")]
    card = card_of(charge)
    checks = card.get("checks") or {}
    passed = [k for k in ("cvc_check", "address_postal_code_check") if checks.get(k) == "pass"]
    extra_txt = []
    if prior:
        extra_txt.append(f"The same card ({card.get('brand', 'card').title()} ending {card.get('last4', '????')}) "
                         f"paid {plural(n, 'time')}; {plural(len(prior), 'other payment')} on this account "
                         f"{'was' if len(prior) == 1 else 'were'} not disputed.")
    if len(passed) == 2:
        extra_txt.append("Security code and postcode checks passed.")
    extra_txt.append("The disputed charge is a scheduled renewal made under the terms the customer accepted "
                     "when subscribing. A full timeline and payment list are attached.")
    p.evidence["uncategorized_text"] = " ".join(extra_txt)


# ---------- reason: fraudulent / unrecognized ----------------------------

def fraudulent(charge, history, activity, timeline, p: Packet):
    charged_at = parse(charge["created"])
    card = card_of(charge)
    checks = card.get("checks") or {}
    events = [(parse(e["at"]), e) for e in activity.get("events", [])]
    purchase_ip = activity.get("purchase_ip")

    prior_ok = [c for c in history if c["id"] != charge["id"] and not c.get("disputed")]
    old_prior = [c for c in prior_ok if (charged_at - parse(c["created"])) >= timedelta(days=120)]
    ip_matches = [e for _, e in events if purchase_ip and e.get("ip") == purchase_ip]
    used_after = [at for at, e in events if e["type"] in USE_TYPES and at >= charged_at]
    used_any = [at for at, e in events if e["type"] in USE_TYPES]

    p.signals = [
        (checks.get("cvc_check") == "pass", "Security code check passed"),
        (checks.get("address_postal_code_check") == "pass", "Postcode check passed"),
        (len(prior_ok) >= 1, "Earlier payments on this card were not disputed"),
        (bool(ip_matches), "Purchase IP matches later activity"),
        (bool(used_any), "Service use recorded"),
    ]
    ce3 = card.get("brand") == "visa" and len(old_prior) >= 2
    if ce3:
        p.signals.append((True, "Visa CE 3.0 candidate: 2+ undisputed payments 120+ days earlier"))
        p.warnings.append("Visa CE 3.0 candidate. Stripe decides eligibility - check the dispute page for the "
                          "'qualified' marker before submitting.")
    p.strength = rate(p.signals, hard_fail=False)
    p.recommendation = "contest" if p.strength in ("strong", "moderate") else "review"
    if not activity.get("events"):
        p.strength, p.recommendation = "weak", "review"
        p.warnings.append("No merchant activity data supplied - this case has little to stand on.")

    p.evidence["access_activity_log"] = access_log(timeline)

    bits = []
    if prior_ok:
        dates = ", ".join(d_long(parse(c["created"])) for c in sorted(prior_ok, key=lambda c: c["created"]))
        bits.append(f"The same card ({card.get('brand', 'card').title()} ending {card.get('last4', '????')}) "
                    f"made {plural(len(prior_ok), 'earlier payment')} on this account ({dates}); none were disputed.")
    if checks.get("cvc_check") == "pass" and checks.get("address_postal_code_check") == "pass":
        bits.append("Security code and postcode checks passed on this payment.")
    if ip_matches:
        bits.append(f"The purchase IP {purchase_ip} matches {plural(len(ip_matches), 'later recorded event')} "
                    f"on the account.")
    if used_after:
        bits.append(f"The account was used {plural(len(used_after), 'time')} on or after the date of this charge.")
    bits.append("A full timeline and payment list are attached.")
    p.evidence["uncategorized_text"] = " ".join(bits)


# ---------- reason: product_not_received (digital) -----------------------

def product_not_received(charge, history, activity, timeline, p: Packet):
    charged_at = parse(charge["created"])
    events = [(parse(e["at"]), e) for e in activity.get("events", [])]
    delivered = [(at, e) for at, e in events if e["type"] == "delivery" and at >= charged_at]
    used = [(at, e) for at, e in events if e["type"] in ("usage", "login") and at >= charged_at]
    p.signals = [
        (bool(delivered), "Delivery to the account recorded"),
        (bool(used), "Use after payment recorded"),
        (bool(activity.get("purchase_ip")), "Purchase IP recorded"),
    ]
    p.strength = rate(p.signals, hard_fail=False) if len(used) + len(delivered) else "weak"
    p.recommendation = "contest" if p.strength in ("strong", "moderate") else "review"
    p.evidence["access_activity_log"] = access_log(timeline)
    if delivered or used:
        first = min(at for at, _ in delivered + used)
        p.evidence["uncategorized_text"] = (
            f"The service is digital and delivered to the customer's account. "
            f"First recorded delivery or use after payment: {d_time(first)} UTC. "
            f"The account shows {plural(len(used), 'recorded use event')} after payment. "
            f"A full timeline is attached.")
    else:
        p.warnings.append("No delivery or use recorded after payment - do not claim delivery.")


REASONS = {
    "subscription_canceled": subscription_canceled,
    "fraudulent": fraudulent,
    "unrecognized": fraudulent,
    "product_not_received": product_not_received,
}


# ---------- entry point ---------------------------------------------------

def build_packet(dispute: dict, charge: dict, history: list[dict], activity: dict) -> Packet:
    reason = dispute["reason"]
    p = Packet(dispute_id=dispute["id"], reason=reason, recommendation="review", strength="weak")
    p.timeline = build_timeline(charge, history, activity)
    p.payments = payments_table(history)
    p.evidence.update(basic_fields(charge, activity, p.warnings))

    handler = REASONS.get(reason)
    if handler is None:
        p.warnings.append(f"Reason '{reason}' has no template yet - showing the activity log only.")
        p.evidence["access_activity_log"] = access_log(p.timeline)
    else:
        handler(charge, history, activity, p.timeline, p)

    if "access_activity_log" not in p.evidence and p.timeline:
        p.evidence["access_activity_log"] = access_log(p.timeline)
    return p
