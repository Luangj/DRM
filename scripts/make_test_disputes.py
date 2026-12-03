"""Create fake disputes in Stripe TEST mode using Stripe's official test payment methods.

Usage (from the project folder):  python scripts/make_test_disputes.py
Reads STRIPE_API_KEY from .env (or the environment). Refuses to run with anything that is not a test key.
Writes matching TEST merchant activity to <DATA_DIR>/test_activity.json so the app has data to build
evidence from. Every object it creates is tagged metadata.dispute_desk_test=1.
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import config  # noqa: E402,F401  (loads .env)
from app.db import DATA_DIR  # noqa: E402

import stripe  # noqa: E402

key = (os.environ.get("STRIPE_API_KEY") or "").strip()
if not key.startswith(("sk_test_", "rk_test_")):
    sys.exit("Refusing to run: STRIPE_API_KEY must be a TEST key (sk_test_... or rk_test_...).")
stripe.api_key = key
TAG = {"dispute_desk_test": "1"}
iso = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731

# (email, name, test payment method, what it simulates, subscription?)
SCENARIOS = [
    ("jo.test@example.com", "Jo Test", "pm_card_createDispute", "fraudulent", False),
    ("pat.test@example.com", "Pat Test", "pm_card_createDisputeProductNotReceived", "product_not_received", False),
    ("kim.test@example.com", "Kim Test", "pm_card_createCe3EligibleDispute", "fraudulent (Visa CE 3.0)", False),
    ("sub.test@example.com", "Sub Test", "pm_card_createDispute", "fraudulent on a subscription", True),
]
TERMS = {
    "version_date": "1 Dec 2026",
    "shown_at": "at checkout, which showed the monthly price and linked to the Terms",
    "cancellation_text": "Subscriptions renew monthly until cancelled from the account page.",
    "refund_text": "Fees already paid are non-refundable except where required by law.",
}


def charge_for_subscription(cust_id: str, pm_id: str):
    price = stripe.Price.create(unit_amount=3900, currency="usd", recurring={"interval": "month"},
                                product_data={"name": "Dispute Desk test plan"}, metadata=TAG)
    stripe.Subscription.create(customer=cust_id, items=[{"price": price.id}], default_payment_method=pm_id,
                               metadata=TAG)
    for _ in range(20):
        charges = stripe.Charge.list(customer=cust_id, limit=1).data
        if charges:
            return charges[0]
        time.sleep(1)
    sys.exit("Subscription created but no charge appeared.")


activity = {}
made = []
for email, name, pm, what, is_sub in SCENARIOS:
    cust = stripe.Customer.create(email=email, name=name, metadata={**TAG, "test_scenario": what})
    attached = stripe.PaymentMethod.attach(pm, customer=cust.id)
    if is_sub:
        ch = charge_for_subscription(cust.id, attached.id)
    else:
        pi = stripe.PaymentIntent.create(
            amount=3900, currency="usd", customer=cust.id, payment_method=attached.id, confirm=True,
            description="Test credit pack", metadata=TAG,
            automatic_payment_methods={"enabled": True, "allow_redirects": "never"})
        ch = stripe.Charge.retrieve(pi.latest_charge)
    t0 = datetime.fromtimestamp(ch.created, tz=timezone.utc)
    ip = "198.51.100." + str(len(activity) + 20)
    activity[email] = {  # TEST DATA ONLY - synthetic, relative to the real test charge time
        "customer_email": email, "purchase_ip": ip,
        "product": {"description": "Test plan for an online generation service. Credits are added to the "
                    "account instantly after payment and spent on generating content."},
        "contacts": {"emails": 0, "tickets": 0, "refund_requests": 0},
        **({"terms": TERMS} if is_sub else {}),
        "events": [
            {"at": iso(t0 - timedelta(minutes=12)), "type": "signup", "detail": "Account created", "ip": ip},
            {"at": iso(t0 + timedelta(seconds=30)), "type": "delivery", "detail": "Credits added to the account"},
            {"at": iso(t0 + timedelta(minutes=4)), "type": "usage", "detail": "Generated 10 images", "ip": ip},
        ],
    }
    made.append(ch.id)
    print(f"{what:32s} charge {ch.id}")

DATA_DIR.mkdir(parents=True, exist_ok=True)
path = DATA_DIR / "test_activity.json"
old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
path.write_text(json.dumps({**old, **activity}, indent=2), encoding="utf-8")
print(f"\nTest activity written to {path}")

print("Waiting for Stripe to open the disputes...")
for _ in range(30):
    found = {d.charge: d for d in stripe.Dispute.list(limit=100).data if d.charge in made}
    if len(found) == len(made):
        break
    time.sleep(2)
for cid in made:
    d = found.get(cid)
    print(f"  {d.id}  {d.reason:22s} {d.status}" if d else f"  (no dispute yet for {cid})")
