"""Stripe backends.

MockStripe  - in-memory, uses fixtures. Works with no account (demo mode).
RealStripe  - the same interface over the official Stripe SDK.

Safety rules baked in:
  * stage_evidence() always sends submit=False. Stripe allows ONE submission per dispute,
    so nothing is final until submit() is called after a human approves.
  * submit() and close() are only called by the app after explicit confirmation.
  * Live keys (sk_live_/rk_live_) are refused unless ALLOW_LIVE_MODE=1 (checked in main.py).
"""
from __future__ import annotations

import copy
import io
import os
import re
from typing import Protocol
from urllib.parse import urljoin, urlparse

from . import fixtures

MAX_RECEIPT_BYTES = 4 * 1024 * 1024  # Stripe caps combined dispute evidence at 4.5 MB
MAX_DISPUTES = 1000                   # how far back the dashboard and stats read

# Statuses where evidence can still be changed and submitted through the API.
RESPONDABLE = {"needs_response", "warning_needs_response"}
OPEN = RESPONDABLE | {"under_review", "warning_under_review", "appeal_needs_response", "appeal_under_review"}

# Evidence fields Stripe accepts (from stripe-python's DisputeUpdateParamsEvidence).
TEXT_FIELDS = {
    "access_activity_log", "billing_address", "cancellation_policy_disclosure", "cancellation_rebuttal",
    "customer_email_address", "customer_name", "customer_purchase_ip", "duplicate_charge_explanation",
    "duplicate_charge_id", "product_description", "refund_policy_disclosure", "refund_refusal_explanation",
    "service_date", "shipping_address", "shipping_carrier", "shipping_date", "shipping_tracking_number",
    "uncategorized_text",
}
FILE_FIELDS = {
    "cancellation_policy", "customer_communication", "customer_signature", "duplicate_charge_documentation",
    "receipt", "refund_policy", "service_documentation", "shipping_documentation", "uncategorized_file",
}
MAX_TEXT_TOTAL = 150_000  # Stripe's combined character limit for text evidence


class ReceiptError(Exception):
    pass


class NotFound(Exception):
    pass


class StripeActionError(Exception):
    """Stripe refused or failed an action. The message is safe to show to the user."""


def key_mode(api_key: str | None) -> str:
    if not api_key:
        return "demo"
    if api_key.startswith(("sk_live_", "rk_live_")):
        return "live"
    if api_key.startswith(("sk_test_", "rk_test_")):
        return "test"
    return "unknown"


# Stripe serves invoice PDFs by redirecting to its own S3 bucket. Only that exact bucket is allowed,
# and only as a redirect target: the first URL must be on stripe.com.
STRIPE_FILE_BUCKET = re.compile(r"^stripe-upload-api\.s3(\.[a-z0-9-]+)?\.amazonaws\.com$")


def _is_stripe_host(url: str, redirect: bool = False) -> bool:
    u = urlparse(url)
    host = (u.hostname or "").lower()
    if u.scheme != "https":
        return False
    return host == "stripe.com" or host.endswith(".stripe.com") or (redirect and bool(STRIPE_FILE_BUCKET.match(host)))


def download_stripe_pdf(url: str, get=None) -> bytes:
    """Fetch an invoice PDF from Stripe. Only https *.stripe.com, every redirect hop checked,
    size-capped, and the body must actually be a PDF."""
    if get is None:
        import httpx
        get = lambda u: httpx.get(u, timeout=20, follow_redirects=False)  # noqa: E731
    for hop in range(5):
        if not _is_stripe_host(url, redirect=hop > 0):
            raise ReceiptError(f"Refusing to fetch receipt from non-Stripe URL {urlparse(url).hostname!r}.")
        try:
            r = get(url)
        except Exception as e:  # network trouble must not break the dispute page
            raise ReceiptError(f"Could not download the invoice PDF ({type(e).__name__}).") from e
        if r.status_code in (301, 302, 303, 307, 308):
            url = urljoin(url, r.headers.get("location", ""))
            continue
        if r.status_code != 200:
            raise ReceiptError(f"Stripe returned HTTP {r.status_code} for the invoice PDF.")
        body = r.content
        if len(body) > MAX_RECEIPT_BYTES:
            raise ReceiptError("Invoice PDF is too large to attach.")
        if not body.startswith(b"%PDF"):
            raise ReceiptError("Stripe's invoice download was not a PDF.")
        return body
    raise ReceiptError("Too many redirects fetching the invoice PDF.")


class StripeBackend(Protocol):
    mode: str
    def list_disputes(self) -> list[dict]: ...
    def get_dispute(self, dispute_id: str) -> dict: ...
    def get_charge(self, charge_id: str) -> dict: ...
    def list_customer_charges(self, customer_id: str) -> list[dict]: ...
    def upload_evidence_file(self, path: str) -> str: ...
    def get_receipt_pdf(self, charge: dict) -> bytes | None: ...
    def stage_evidence(self, dispute_id: str, evidence: dict) -> dict: ...
    def submit(self, dispute_id: str) -> dict: ...
    def close(self, dispute_id: str) -> dict: ...


class MockStripe:
    mode = "demo"

    def __init__(self):
        data = fixtures.build()
        self.charges = data["charges"]
        self.disputes = data["disputes"]
        self.files: dict[str, str] = {}

    def list_disputes(self):
        return sorted(self.disputes.values(), key=lambda d: -d["created"])

    def get_dispute(self, dispute_id):
        try:
            return self.disputes[dispute_id]
        except KeyError:
            raise NotFound(dispute_id)

    def get_charge(self, charge_id):
        try:
            return self.charges[charge_id]
        except KeyError:
            raise NotFound(charge_id)

    def list_customer_charges(self, customer_id):
        return [c for c in self.charges.values() if c["customer"] == customer_id]

    def upload_evidence_file(self, path):
        fid = f"file_mock_{len(self.files) + 1}"
        self.files[fid] = path
        return fid

    def get_receipt_pdf(self, charge):
        """Subscription charges have a Stripe invoice; one-off fixture charges do not."""
        if not charge.get("billing_reason"):
            return None
        from reportlab.pdfgen import canvas
        buf = io.BytesIO()
        cv = canvas.Canvas(buf)
        cv.drawString(72, 770, f"MOCK Stripe invoice for {charge['id']}")
        cv.save()
        return buf.getvalue()

    def stage_evidence(self, dispute_id, evidence):
        d = self.get_dispute(dispute_id)
        if d["status"] not in RESPONDABLE:
            raise StripeActionError(f"Dispute is {d['status']}; evidence can no longer be changed.")
        d["evidence"] = copy.deepcopy(evidence)
        d["evidence_details"]["has_evidence"] = True
        return d

    def submit(self, dispute_id):
        d = self.get_dispute(dispute_id)
        if d["status"] not in RESPONDABLE:
            raise StripeActionError(f"Dispute is {d['status']}; it can no longer be submitted.")
        if not d["evidence_details"]["has_evidence"]:
            raise StripeActionError("Stage evidence before submitting.")
        if d["evidence_details"]["submission_count"] >= 1:
            raise StripeActionError("Stripe allows only one submission per dispute.")
        d["evidence_details"]["submission_count"] = 1
        d["status"] = "under_review" if d["status"] == "needs_response" else "warning_under_review"
        return d

    def close(self, dispute_id):
        d = self.get_dispute(dispute_id)
        if d["status"] not in RESPONDABLE:
            raise StripeActionError(f"Dispute is {d['status']}; it can no longer be accepted.")
        d["status"] = "lost" if d["status"] == "needs_response" else "warning_closed"
        return d

    def resolve(self, dispute_id, status):
        """DEMO ONLY: pretend the bank decided. Lets you see the results page work without real disputes."""
        if status not in ("won", "lost"):
            raise StripeActionError("Demo outcome must be won or lost.")
        d = self.get_dispute(dispute_id)
        if d["status"] not in ("under_review", "warning_under_review"):
            raise StripeActionError("Only a submitted dispute can be given a demo outcome.")
        d["status"] = status
        return d


class RealStripe:
    """Same interface over stripe-python."""

    def __init__(self, api_key: str, stripe_account: str | None = None):
        import stripe
        self.s = stripe
        self.s.api_key = api_key
        self.s.max_network_retries = 2  # stripe-python retries safely with idempotency keys
        self.mode = key_mode(api_key)
        self.kw = {"stripe_account": stripe_account} if stripe_account else {}

    # -- error mapping: never leak a raw SDK exception / 500 to the user
    def _call(self, fn, *a, **k):
        try:
            return fn(*a, **k, **self.kw)
        except self.s.InvalidRequestError as e:
            if getattr(e, "code", None) == "resource_missing":
                raise NotFound(str(e.user_message or e)) from e
            raise StripeActionError(e.user_message or str(e)) from e
        except self.s.StripeError as e:
            raise StripeActionError(e.user_message or f"Stripe error ({type(e).__name__}).") from e

    def list_disputes(self):
        page = self._call(self.s.Dispute.list, limit=100)
        out = []
        for d in page.auto_paging_iter():
            out.append(self._dispute(d))
            if len(out) >= MAX_DISPUTES:
                break
        return out

    def get_dispute(self, dispute_id):
        return self._dispute(self._call(self.s.Dispute.retrieve, dispute_id))

    def get_charge(self, charge_id):
        return self._charge(self._call(self.s.Charge.retrieve, charge_id))

    def list_customer_charges(self, customer_id):
        if not customer_id:
            return []
        res = self._call(self.s.Charge.list, customer=customer_id, limit=100)
        return [self._charge(c) for c in res.data]

    def upload_evidence_file(self, path):
        # Send only the short file name: the SDK would otherwise send the full server path, which Stripe
        # rejects past 255 characters and which the bank has no business seeing.
        with open(path, "rb") as f:
            buf = io.BytesIO(f.read())
        buf.name = os.path.basename(path)
        return self._call(self.s.File.create, purpose="dispute_evidence", file=buf).id

    def get_receipt_pdf(self, charge):
        url = charge.get("invoice_pdf")
        return download_stripe_pdf(url) if url else None

    def stage_evidence(self, dispute_id, evidence):
        return self._dispute(self._call(self.s.Dispute.modify, dispute_id, evidence=evidence, submit=False))

    def submit(self, dispute_id):
        return self._dispute(self._call(self.s.Dispute.modify, dispute_id, submit=True))

    def close(self, dispute_id):
        return self._dispute(self._call(self.s.Dispute.close, dispute_id))

    # -- normalise Stripe objects into plain dicts the engine understands
    @staticmethod
    def _dispute(d):
        d = d.to_dict() if hasattr(d, "to_dict") else dict(d)
        ch = d.get("charge")
        if isinstance(ch, dict):
            d["charge"] = ch.get("id")
        return d

    def _charge(self, c):
        c = c.to_dict() if hasattr(c, "to_dict") else dict(c)
        c["billing_reason"] = None
        c["invoice_pdf"] = None
        bd = c.get("billing_details") or {}
        if not bd.get("email") and c.get("customer"):
            cust = self._call(self.s.Customer.retrieve, c["customer"])
            bd["email"] = bd.get("email") or getattr(cust, "email", None)
            bd["name"] = bd.get("name") or getattr(cust, "name", None)
            c["billing_details"] = bd
        inv = self._invoice_for(c)
        if inv is not None:
            c["billing_reason"] = getattr(inv, "billing_reason", None)
            c["invoice_pdf"] = getattr(inv, "invoice_pdf", None)
        return c

    def _invoice_for(self, c: dict):
        """Find the invoice a charge paid. API versions since 2025-03-31 removed charge.invoice;
        the link now lives on InvoicePayment (keyed by PaymentIntent). Older versions still send it."""
        inv = c.get("invoice")
        if inv:
            return self._call(self.s.Invoice.retrieve, inv if isinstance(inv, str) else inv["id"])
        pi = c.get("payment_intent")
        pi = pi.get("id") if isinstance(pi, dict) else pi
        if not pi:
            return None
        res = self._call(self.s.InvoicePayment.list, payment={"type": "payment_intent", "payment_intent": pi},
                         limit=1, expand=["data.invoice"])
        if not res.data:
            return None
        inv = res.data[0].invoice
        return self._call(self.s.Invoice.retrieve, inv) if isinstance(inv, str) else inv
