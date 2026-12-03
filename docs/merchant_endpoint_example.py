"""Add this endpoint to your app so Dispute Desk can read a customer's activity.
You return ONLY what is needed as evidence - we never get database access.
Set ACTIVITY_SECRET to the same value you give Dispute Desk."""
import os
from fastapi import FastAPI, Header, HTTPException
from app.activity import verify   # or copy sign/verify from app/activity.py

app = FastAPI()

@app.get("/dispute-activity")
def dispute_activity(email: str, x_timestamp: str = Header(""), x_signature: str = Header("")):
    if not verify(os.environ["ACTIVITY_SECRET"], email, x_timestamp, x_signature):
        raise HTTPException(401)
    # TODO: replace with real lookups in YOUR database
    return {
        "customer_email": email, "purchase_ip": "203.0.113.7",
        "product": {"description": "What the customer bought, price, billing period, how it is delivered."},
        "terms": {"version_date": "30 May 2026", "shown_at": "at checkout",
                  "cancellation_text": "...", "refund_text": "..."},
        "contacts": {"emails": 0, "tickets": 0, "refund_requests": 0},
        "events": [  # type: signup|login|usage|delivery|cancel_requested|subscription_cancelled|account_deleted
            {"at": "2026-06-17T16:38:00Z", "type": "signup", "detail": "Account created", "ip": "203.0.113.7"},
        ],
    }
