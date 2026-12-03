"""Three simulated merchant scenarios, shaped like real Stripe objects.

A. deep_dream  - the PDF case: 'subscription cancelled' on two renewals (should be won)
B. visa_fraud  - 'fraudulent' with a long clean history on the card (CE 3.0 candidate)
C. cancelled   - customer DID cancel before the charge (engine should say accept)
"""
from __future__ import annotations

from datetime import datetime, timezone


def ts(s: str) -> int:
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


CHECKS = {"cvc_check": "pass", "address_postal_code_check": "pass"}

TERMS_DD = {
    "version_date": "30 May 2026",
    "url": "https://example.com/terms",
    "shown_at": "through Stripe Checkout, which showed the price per month and linked to our Terms of Service",
    "cancellation_text": (
        "Subscriptions are charged in advance and renew automatically unless cancelled before the end of "
        "the current billing period. You may cancel at any time from the Billing or Subscription section of "
        "your account. Cancellation stops future renewal charges."),
    "refund_text": "Except where required by law, fees already paid are non-refundable.",
}

PRODUCT = {"description": (
    "Professional plan on example.com, an online AI image, video and music generation service: $39.00 a "
    "month, charged in advance and renewing automatically each month until cancelled. Each billing period "
    "adds 5,000 energy (the credits used to generate content). Delivered instantly in the customer's "
    "online account; no physical goods.")}


def charge(id_, created, amount, customer, *, reason=None, desc=None, disputed=False,
           brand="mastercard", last4="4242", email="customer@example.com", name="A. Customer"):
    return {
        "id": id_, "created": created, "amount": amount, "currency": "usd", "customer": customer,
        "billing_reason": reason, "description": desc, "disputed": disputed,
        "billing_details": {"name": name, "email": email,
                            "address": {"line1": "1 Example Road", "city": "Essex", "postal_code": "CM1 1AA",
                                        "country": "GB"}},
        "payment_method_details": {"card": {"brand": brand, "last4": last4, "checks": dict(CHECKS)}},
    }


def dispute(id_, charge_id, reason, created, due_by, amount=3900):
    return {"id": id_, "charge": charge_id, "reason": reason, "amount": amount, "currency": "usd",
            "status": "needs_response", "created": ts(created),
            "evidence_details": {"due_by": ts(due_by), "has_evidence": False, "submission_count": 0},
            "evidence": {}}


def build() -> dict:
    # ---- A: Deep Dream replica ------------------------------------------
    a_charges = [
        charge("ch_dd_pack", "2026-06-17T16:54:00Z", 3900, "cus_dd", desc="Energy Pack"),
        charge("ch_dd_sub1", "2026-06-17T17:39:00Z", 3900, "cus_dd", reason="subscription_create"),
        charge("ch_dd_ren1", "2026-07-17T18:40:00Z", 3900, "cus_dd", reason="subscription_cycle", disputed=True),
        charge("ch_dd_ren2", "2026-08-17T18:40:00Z", 3900, "cus_dd", reason="subscription_cycle", disputed=True),
    ]
    a_activity = {
        "customer_email": "customer@example.com", "purchase_ip": "203.0.113.7",
        "product": PRODUCT, "terms": TERMS_DD,
        "contacts": {"emails": 0, "tickets": 0, "refund_requests": 0},
        "events": [
            {"at": "2026-06-17T16:38:00Z", "type": "signup", "detail": "Account created", "ip": "203.0.113.7"},
            {"at": "2026-06-17T16:58:00Z", "type": "usage", "detail": "Generated a 10-second video", "ip": "203.0.113.7"},
            {"at": "2026-06-17T17:15:00Z", "type": "usage", "detail": "Generated a music track", "ip": "203.0.113.7"},
            {"at": "2026-06-17T17:40:00Z", "type": "delivery", "detail": "5,000 energy added (Professional plan)"},
            {"at": "2026-06-17T18:01:00Z", "type": "usage", "detail": "Ran a 2K video upscale, using 599 energy", "ip": "203.0.113.7"},
            {"at": "2026-07-17T18:41:00Z", "type": "delivery", "detail": "5,000 energy added (renewal)"},
            {"at": "2026-08-17T18:41:00Z", "type": "delivery", "detail": "5,000 energy added (renewal)"},
            {"at": "2026-08-27T15:07:00Z", "type": "login", "detail": "Signed in", "ip": "203.0.113.7"},
            {"at": "2026-08-27T15:08:00Z", "type": "account_deleted",
             "detail": "Deleted their own account; the subscription ended with it", "ip": "203.0.113.7"},
        ],
    }
    a_disputes = [
        dispute("dp_dd_1", "ch_dd_ren1", "subscription_canceled", "2026-09-02T09:00:00Z", "2026-09-16T23:59:00Z"),
        dispute("dp_dd_2", "ch_dd_ren2", "subscription_canceled", "2026-09-02T09:00:00Z", "2026-09-16T23:59:00Z"),
    ]

    # ---- B: Visa fraud claim with clean history -------------------------
    b_charges = [
        charge("ch_fr_1", "2026-02-03T10:12:00Z", 1900, "cus_fr", brand="visa", last4="1111",
               email="jo@example.com", name="Jo Example", desc="Starter pack"),
        charge("ch_fr_2", "2026-03-05T10:20:00Z", 1900, "cus_fr", brand="visa", last4="1111",
               email="jo@example.com", name="Jo Example", desc="Starter pack"),
        charge("ch_fr_3", "2026-09-01T20:05:00Z", 4900, "cus_fr", brand="visa", last4="1111",
               email="jo@example.com", name="Jo Example", desc="Studio pack", disputed=True),
    ]
    b_activity = {
        "customer_email": "jo@example.com", "purchase_ip": "198.51.100.23",
        "product": {"description": "Credit packs for an online AI generation service. Credits are added to the "
                    "customer's account instantly and spent on generating content."},
        "contacts": {"emails": 0, "tickets": 0, "refund_requests": 0},
        "events": [
            {"at": "2026-02-03T10:05:00Z", "type": "signup", "detail": "Account created", "ip": "198.51.100.23"},
            {"at": "2026-02-03T10:30:00Z", "type": "usage", "detail": "Generated 12 images", "ip": "198.51.100.23"},
            {"at": "2026-03-05T11:00:00Z", "type": "usage", "detail": "Generated 8 images", "ip": "198.51.100.23"},
            {"at": "2026-09-01T20:06:00Z", "type": "delivery", "detail": "Credits added (Studio pack)"},
            {"at": "2026-09-01T20:20:00Z", "type": "usage", "detail": "Generated 40 images", "ip": "198.51.100.23"},
            {"at": "2026-09-02T08:10:00Z", "type": "login", "detail": "Signed in", "ip": "198.51.100.23"},
        ],
    }
    b_disputes = [dispute("dp_fr_1", "ch_fr_3", "fraudulent", "2026-10-01T09:00:00Z", "2026-10-15T23:59:00Z", 4900)]

    # ---- C: customer genuinely cancelled before the charge --------------
    c_charges = [
        charge("ch_lo_1", "2026-07-10T09:00:00Z", 3900, "cus_lo", reason="subscription_create",
               email="sam@example.com", name="Sam Example"),
        charge("ch_lo_2", "2026-08-10T09:00:00Z", 3900, "cus_lo", reason="subscription_cycle", disputed=True,
               email="sam@example.com", name="Sam Example"),
    ]
    c_activity = {
        "customer_email": "sam@example.com", "purchase_ip": "192.0.2.50",
        "product": PRODUCT, "terms": TERMS_DD,
        "contacts": {"emails": 1, "tickets": 0, "refund_requests": 0},
        "events": [
            {"at": "2026-07-10T08:50:00Z", "type": "signup", "detail": "Account created", "ip": "192.0.2.50"},
            {"at": "2026-07-10T09:30:00Z", "type": "usage", "detail": "Generated 5 images", "ip": "192.0.2.50"},
            {"at": "2026-08-05T14:00:00Z", "type": "cancel_requested",
             "detail": "Emailed support asking to cancel the subscription"},
        ],
    }
    c_disputes = [dispute("dp_lo_1", "ch_lo_2", "subscription_canceled", "2026-08-30T09:00:00Z", "2026-09-13T23:59:00Z")]

    charges = a_charges + b_charges + c_charges
    # make deadlines relative to today so the demo always shows live disputes
    now = int(datetime.now(timezone.utc).timestamp())
    for i, dsp in enumerate(a_disputes + b_disputes + c_disputes):
        dsp["evidence_details"]["due_by"] = now + (4 + 3 * i) * 86400
    # ---- D: older, already-closed disputes handled before Dispute Desk ---
    # DEMO DATA ONLY. Gives the results page a baseline to compare against.
    hist = []
    for i, (reason, status, amount) in enumerate([
            ("subscription_canceled", "lost", 3900), ("fraudulent", "lost", 4900),
            ("subscription_canceled", "won", 3900), ("product_not_received", "lost", 1900),
            ("fraudulent", "lost", 4900), ("subscription_canceled", "lost", 3900)]):
        cid = f"ch_hist_{i + 1}"
        charges.append(charge(cid, f"2026-0{i + 1}-05T10:00:00Z", amount, f"cus_hist_{i + 1}", disputed=True,
                              email=f"past{i + 1}@example.com", name=f"Past Customer {i + 1}"))
        d = dispute(f"dp_hist_{i + 1}", cid, reason, f"2026-0{i + 1}-20T09:00:00Z", f"2026-0{i + 2}-03T23:59:00Z",
                    amount)
        d["status"] = status
        d["evidence_details"]["due_by"] = ts(f"2026-0{i + 2}-03T23:59:00Z")
        hist.append(d)

    return {
        "charges": {c["id"]: c for c in charges},
        "disputes": {d["id"]: d for d in a_disputes + b_disputes + c_disputes + hist},
        "activity": {"customer@example.com": a_activity, "jo@example.com": b_activity, "sam@example.com": c_activity},
    }
