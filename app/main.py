"""Dispute Desk. Run:  uvicorn app.main:app

Config (environment, or a .env file next to this project):
  STRIPE_API_KEY          unset -> demo mode: MockStripe + fixtures, no login unless DASHBOARD_PASSWORD is set
                          sk_test_/rk_test_ -> Stripe TEST mode (login required)
                          sk_live_/rk_live_ -> refused unless ALLOW_LIVE_MODE=1
  DASHBOARD_PASSWORD      12+ chars, required with a Stripe key
  SECRET_KEY              32+ chars, required whenever DASHBOARD_PASSWORD is set
  STRIPE_WEBHOOK_SECRET   enables POST /webhooks/stripe
  ACTIVITY_URL / ACTIVITY_SECRET   merchant's activity endpoint (else fixtures)
  MERCHANT_NAME, DATA_DIR (database + generated PDFs), COOKIE_SECURE (default on with a Stripe key)
"""
from __future__ import annotations

import hmac
import logging
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from . import config  # noqa: F401  (loads .env)
from . import activity, db, guard, stats as stats_mod
from .engine import build_packet, money
from .pdfgen import build_files, write_atomic
from .stripe_adapter import (FILE_FIELDS, MAX_TEXT_TOTAL, OPEN, RESPONDABLE, TEXT_FIELDS, MockStripe, NotFound,
                             RealStripe, ReceiptError, StripeActionError, key_mode)

logging.basicConfig(level=os.environ.get("LOG_LEVEL") or "INFO",
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("dispute_desk")

BASE = Path(__file__).parent
OUT = db.DATA_DIR / "evidence"

# ---------- startup checks: refuse to run in an unsafe configuration -------

API_KEY = (os.environ.get("STRIPE_API_KEY") or "").strip()
MODE = key_mode(API_KEY)
if MODE == "unknown":
    raise RuntimeError("STRIPE_API_KEY must start with sk_test_, rk_test_, sk_live_ or rk_live_.")
if MODE == "live" and os.environ.get("ALLOW_LIVE_MODE") != "1":
    raise RuntimeError("Refusing to start with a LIVE Stripe key. Set ALLOW_LIVE_MODE=1 only after a "
                       "deliberate decision to go live.")
LOGIN_REQUIRED = MODE != "demo" or bool(os.environ.get("DASHBOARD_PASSWORD"))
PASSWORD = os.environ.get("DASHBOARD_PASSWORD") or ""
SECRET_KEY = os.environ.get("SECRET_KEY") or ""
if MODE != "demo" and (len(PASSWORD) < 12 or len(SECRET_KEY) < 32):
    raise RuntimeError("A Stripe key needs DASHBOARD_PASSWORD (12+ chars) and SECRET_KEY (32+ chars).")
if PASSWORD and len(SECRET_KEY) < 32:
    # Without a real key the session cookie could be forged.
    raise RuntimeError("DASHBOARD_PASSWORD is set, so SECRET_KEY (32+ chars) is required too.")
COOKIE_SECURE = (os.environ.get("COOKIE_SECURE") or ("1" if MODE != "demo" else "0")) == "1"

MERCHANT = os.environ.get("MERCHANT_NAME") or "Example Co"
stripe = RealStripe(API_KEY) if MODE != "demo" else MockStripe()
activity_source = activity.from_env()

BACKUP_HOURS = float(os.environ.get("BACKUP_INTERVAL_HOURS") or 24)
RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS") or 180)  # evidence files kept this long after closing
SITE_URL = (os.environ.get("SITE_URL") or "").rstrip("/")      # public site with Terms and Privacy pages
ALERT_DAYS = float(os.environ.get("DEADLINE_ALERT_DAYS") or 3)   # 0 turns the deadline alarm off
ALERT_CHECK_HOURS = 6
ALERT_URL = os.environ.get("ALERT_WEBHOOK_URL") or ""
if ALERT_URL and not ALERT_URL.startswith("https://"):
    raise RuntimeError("ALERT_WEBHOOK_URL must be an https:// URL (a Slack or Discord incoming webhook).")


def _backup_loop(stop: threading.Event) -> None:
    while not stop.wait(BACKUP_HOURS * 3600):
        try:
            log.info("backup written: %s", db.backup().name)
            db.prune_login_noise()
            purge_old_evidence()
        except Exception:
            log.exception("backup failed")


def purge_old_evidence(now: float | None = None) -> list[str]:
    """Delete the generated PDFs and receipt copies of disputes closed more than RETENTION_DAYS ago.
    Stripe keeps its own copy of whatever was submitted; this app only needs files while a case is open.
    The audit log and outcome rows stay (they hold no customer documents) so Results keep working."""
    import shutil
    if RETENTION_DAYS <= 0:
        return []
    cutoff = (now or time.time()) - RETENTION_DAYS * 86400
    gone = []
    for dispute_id, row in db.outcomes().items():
        folder = (OUT / dispute_id).resolve()
        if (row["status"] not in OPEN and (row["updated_ts"] or 0) < cutoff
                and folder.parent == OUT.resolve() and folder.is_dir()):
            shutil.rmtree(folder, ignore_errors=True)
            invalidate(dispute_id)
            gone.append(dispute_id)
    if gone:
        log.info("retention: deleted evidence files of %d closed dispute(s)", len(gone))
    return gone


# ---------- deadline alarm ---------------------------------------------------
# A missed deadline is an automatic loss, so the app checks on its own every few hours instead of relying
# on someone opening the dashboard. It only reads from Stripe and never submits anything.

_alerted: dict[str, str] = {}  # dispute id -> UTC date it was last alerted (one alert per dispute per day)


def due_soon(disputes: list[dict], now: float | None = None) -> list[dict]:
    """Disputes that still need an answer, are not submitted, and are due within ALERT_DAYS."""
    now = now or time.time()
    out = []
    for d in disputes:
        ev = d.get("evidence_details") or {}
        due = ev.get("due_by") or 0
        if (d["status"] in RESPONDABLE and due > now and not (ev.get("submission_count") or 0)
                and due - now <= ALERT_DAYS * 86400):
            out.append(d)
    return sorted(out, key=lambda d: d["evidence_details"]["due_by"])


def _alert_text(d: dict) -> str:
    due = datetime.fromtimestamp(d["evidence_details"]["due_by"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    staged = "evidence staged, not submitted" if d["evidence_details"].get("has_evidence") else "nothing staged yet"
    return (f"Dispute Desk ({MODE}): dispute {d['id']} ({money(d.get('amount') or 0, d.get('currency') or 'usd')}, "
            f"{d.get('reason')}) is due {due}; {staged}. Missing the deadline loses it automatically.")


def send_alert(text: str) -> bool:
    if not ALERT_URL:
        return False
    import json
    import urllib.request
    req = urllib.request.Request(ALERT_URL, data=json.dumps({"text": text, "content": text}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10):  # nosec B310 - https:// enforced at startup
            return True
    except Exception as e:  # noqa: BLE001 - an alert failing must never break the app
        log.warning("deadline alert could not be sent: %s", type(e).__name__)
        return False


def check_deadlines(now: float | None = None) -> list[str]:
    """Log (and send, if ALERT_WEBHOOK_URL is set) one alert per due-soon dispute per day."""
    if ALERT_DAYS <= 0:
        return []
    today = datetime.fromtimestamp(now or time.time(), tz=timezone.utc).strftime("%Y-%m-%d")
    fresh = [d for d in due_soon(stripe.list_disputes(), now) if _alerted.get(d["id"]) != today]
    for d in fresh:
        text = _alert_text(d)
        log.warning("DEADLINE %s", text)
        send_alert(text)
        _alerted[d["id"]] = today
        db.log(d["id"], "alarm", "deadline_alert", f"due within {ALERT_DAYS:g} days, not submitted")
    return [d["id"] for d in fresh]


def _deadline_loop(stop: threading.Event) -> None:
    delay = 60  # first check a minute after start, then every few hours
    while not stop.wait(delay):
        delay = ALERT_CHECK_HOURS * 3600
        try:
            check_deadlines()
        except Exception:
            log.exception("deadline check failed")


@asynccontextmanager
async def lifespan(_app):
    log.info("Dispute Desk starting: mode=%s data_dir=%s journal=%s azure=%s login=%s webhook=%s activity=%s "
             "backups_every=%sh deadline_alarm=%sd alert_webhook=%s client_ip_from=%s", MODE, db.DATA_DIR, db.JOURNAL_MODE, db.ON_AZURE, LOGIN_REQUIRED,
             bool(os.environ.get("STRIPE_WEBHOOK_SECRET")), type(activity_source).__name__, BACKUP_HOURS or "off",
             ALERT_DAYS or "off", bool(ALERT_URL), guard.CLIENT_IP_HEADER or "peer")
    db.ping()  # fail fast if the data folder is not writable
    db.prune_login_noise()
    purge_old_evidence()
    stop = threading.Event()
    if BACKUP_HOURS > 0:
        threading.Thread(target=_backup_loop, args=(stop,), daemon=True, name="backups").start()
    if ALERT_DAYS > 0:
        threading.Thread(target=_deadline_loop, args=(stop,), daemon=True, name="deadlines").start()
    yield
    stop.set()


app = FastAPI(title="Dispute Desk", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
# No SECRET_KEY only happens in the open demo; a random per-process key means nothing can be forged.
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY or secrets.token_hex(32),
                   session_cookie="dd_session", same_site="strict", https_only=COOKIE_SECURE,
                   max_age=60 * 60 * 12)
# Outermost: per-IP rate limit and request size cap, before any route code or body parsing runs.
app.add_middleware(guard.Guard)

templates = Jinja2Templates(directory=str(BASE / "templates"))
templates.env.filters["basename"] = os.path.basename  # handles \ and / on Windows
templates.env.filters["money"] = lambda amount, cur: money(int(amount or 0), cur or "usd")
templates.env.filters["dt"] = lambda ts: datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
templates.env.filters["pct"] = lambda x: "–" if x is None else f"{x * 100:.0f}%"


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    h = resp.headers
    h["Content-Security-Policy"] = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                                    "frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
    h["X-Content-Type-Options"] = "nosniff"
    h["X-Frame-Options"] = "DENY"
    h["Referrer-Policy"] = "no-referrer"
    h["Cache-Control"] = "no-store"
    if COOKIE_SECURE:
        h["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return resp


# ---------- errors ---------------------------------------------------------

class NeedLogin(Exception):
    pass


@app.exception_handler(NeedLogin)
def _need_login(request, exc):
    return RedirectResponse("/login", status_code=303)


def _is_api(request: Request) -> bool:
    return request.url.path.startswith(("/webhooks", "/healthz"))


@app.exception_handler(StarletteHTTPException)
def _http_error(request: Request, exc: StarletteHTTPException):
    if _is_api(request):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    return templates.TemplateResponse(request, "error.html", ctx(request, message=exc.detail),
                                      status_code=exc.status_code)


@app.exception_handler(NotFound)
def _not_found(request: Request, exc: NotFound):
    return _http_error(request, HTTPException(404, "Not found in Stripe."))


@app.exception_handler(StripeActionError)
def _stripe_error(request: Request, exc: StripeActionError):
    log.warning("stripe error on %s: %s", request.url.path, exc)
    return _http_error(request, HTTPException(502, f"Stripe: {exc}"))


@app.exception_handler(Exception)
def _crash(request: Request, exc: Exception):
    log.error("unhandled error on %s", request.url.path, exc_info=exc)
    return _http_error(request, HTTPException(500, "Something went wrong. Nothing was sent to Stripe."))


# ---------- auth, CSRF, login throttling ----------------------------------

def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = request.session["csrf"] = secrets.token_urlsafe(32)
    return tok


async def csrf_ok(request: Request) -> None:
    form = await request.form()
    sent = str(form.get("csrf", ""))
    if not sent or not hmac.compare_digest(sent, request.session.get("csrf", "")):
        raise HTTPException(403, "This form expired. Go back, reload the page and try again.")


def _pw_tag() -> str:
    """Changes whenever DASHBOARD_PASSWORD or SECRET_KEY changes, which signs everyone out."""
    return hmac.new(SECRET_KEY.encode() or b"-", PASSWORD.encode(), "sha256").hexdigest()[:20]


def _signed_in(request: Request) -> bool:
    s = request.session
    return bool(s.get("ok")) and hmac.compare_digest(str(s.get("pw", "")), _pw_tag())


def ctx(request: Request, **kw) -> dict:
    has_session = "session" in request.scope  # not available inside the outermost crash handler
    return {"merchant": MERCHANT, "mode": MODE, "csrf": csrf_token(request) if has_session else "",
            "signed_in": has_session and _signed_in(request), "site_url": SITE_URL, **kw}


def user(request: Request) -> str:
    if not LOGIN_REQUIRED:
        return "demo"
    if _signed_in(request):
        return "admin"
    raise NeedLogin()


# Per IP: 5 wrong passwords per 15 minutes. Globally: 500, which stops a botnet guessing at speed but needs
# 100 different real IPs to lock the owner out (IPs come from guard.client_ip, so they can't be faked).
FAIL_WINDOW, FAIL_PER_IP, FAIL_GLOBAL = 15 * 60, 5, 500
_fails: dict[str, list[float]] = {}
_fail_times: list[float] = []
_fails_lock = threading.Lock()
_last_throttle_log = [0.0]


def _prune(now: float) -> None:
    for k in list(_fails):
        _fails[k] = [t for t in _fails[k] if now - t < FAIL_WINDOW]
        if not _fails[k]:
            del _fails[k]
    _fail_times[:] = [t for t in _fail_times if now - t < FAIL_WINDOW]


def _throttled(ip: str) -> bool:
    now = time.time()
    with _fails_lock:
        _prune(now)
        return len(_fails.get(ip, [])) >= FAIL_PER_IP or len(_fail_times) >= FAIL_GLOBAL


def _fail(ip: str) -> None:
    now = time.time()
    with _fails_lock:
        _fail_times.append(now)
        if ip in _fails or len(_fails) < guard.MAX_TRACKED_IPS:  # memory stays bounded
            _fails.setdefault(ip, []).append(now)


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    return templates.TemplateResponse(request, "login.html", ctx(request, error=None))


@app.post("/login", dependencies=[Depends(csrf_ok)])
def login(request: Request, password: str = Form("")):
    ip = guard.client_ip(request.headers, request.client.host if request.client else None)
    if _throttled(ip):
        # Not written to the database: an attacker could otherwise fill the disk. One log line a minute.
        if time.time() - _last_throttle_log[0] > 60:
            _last_throttle_log[0] = time.time()
            log.warning("login throttled (latest ip %s)", ip)
        return templates.TemplateResponse(request, "login.html", ctx(
            request, error="Too many wrong passwords. Wait 15 minutes."), status_code=429)
    if PASSWORD and hmac.compare_digest(password.encode(), PASSWORD.encode()):
        request.session.clear()  # new session on login (no fixation)
        request.session["ok"] = True
        request.session["pw"] = _pw_tag()
        db.log("-", "admin", "login", ip)
        return RedirectResponse("/", status_code=303)
    _fail(ip)
    db.log("-", ip, "login_failed")
    return templates.TemplateResponse(request, "login.html", ctx(request, error="Wrong password."), status_code=401)


@app.post("/logout", dependencies=[Depends(csrf_ok)])
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# ---------- building a case (cached) --------------------------------------

@dataclass
class Case:
    d: dict
    ch: dict
    p: object
    act: dict
    files_built: bool = False
    built_at: float = field(default_factory=time.time)


CACHE_TTL = 300
_cache: dict[str, Case] = {}
_cache_lock = threading.Lock()


def invalidate(dispute_id: str) -> None:
    with _cache_lock:
        _cache.pop(dispute_id, None)


def get_case(dispute_id: str, fresh: bool = False) -> Case:
    if not fresh:
        with _cache_lock:
            c = _cache.get(dispute_id)
        if c and time.time() - c.built_at < CACHE_TTL:
            return c
    d = stripe.get_dispute(dispute_id)
    ch = stripe.get_charge(d["charge"])
    email = (ch.get("billing_details") or {}).get("email")
    fetch_error = None
    try:
        act = activity_source.get(email)
    except activity.ActivityError as e:
        act, fetch_error = {}, str(e)
    hist = stripe.list_customer_charges(ch.get("customer"))
    if not any(h["id"] == ch["id"] for h in hist):
        hist.append(ch)  # guest checkouts have no customer; the disputed charge must still appear
    p = build_packet(d, ch, hist, act)
    if fetch_error:
        p.warnings.insert(0, f"Merchant data unavailable: {fetch_error} The packet below uses Stripe data only.")
    c = Case(d, ch, p, act)
    with _cache_lock:
        _cache[dispute_id] = c
    return c


def ensure_files(c: Case) -> None:
    """Build the PDFs and fetch the receipt once per case."""
    if c.files_built:
        return
    version = (c.act.get("terms") or {}).get("version_date", "the sign-up date")
    build_files(c.p, MERCHANT, version, str(OUT / c.d["id"]))
    attach_receipt(c.p, c.ch, OUT / c.d["id"])
    c.files_built = True


def attach_receipt(p, ch: dict, out_dir: Path) -> None:
    """Attach Stripe's own invoice PDF as the `receipt` evidence file. Downloaded once, then cached."""
    path = out_dir / f"{p.dispute_id}_receipt.pdf"
    if not path.exists():
        try:
            pdf = stripe.get_receipt_pdf(ch)
        except ReceiptError as e:
            p.warnings.append(f"Receipt not attached: {e}")
            return
        if pdf is None:
            p.warnings.append("No Stripe invoice for this charge, so no receipt is attached. "
                              "Add one by hand if you have it.")
            return
        out_dir.mkdir(parents=True, exist_ok=True)
        write_atomic(str(path), pdf)
    p.files["receipt"] = str(path)


def deadline(d: dict) -> tuple[bool, str]:
    """(can_respond_in_time, label)."""
    due = (d.get("evidence_details") or {}).get("due_by") or 0
    if not due:
        return False, "no response allowed"
    left = due - time.time()
    if left <= 0:
        return False, "deadline passed"
    days = int(left // 86400)
    return True, f"{days} day{'s' if days != 1 else ''}" if days else f"{int(left // 3600)} hours"


def require_respondable(d: dict) -> None:
    if d["status"] not in RESPONDABLE:
        raise HTTPException(409, f"This dispute is {d['status'].replace('_', ' ')}; it can no longer be changed.")
    ok, label = deadline(d)
    if not ok:
        raise HTTPException(409, f"Too late to respond: {label}.")


# ---------- pages ---------------------------------------------------------

@app.get("/healthz")
def healthz():
    try:
        db.ping()
    except Exception:
        log.exception("health check: database")
        return JSONResponse({"ok": False}, status_code=503)
    return {"ok": True, "mode": MODE}


@app.get("/")
def index(request: Request, who: str = Depends(user)):
    disputes = stripe.list_disputes()
    open_rows, closed_rows = [], []
    for d in disputes:
        if d["status"] in OPEN:
            row = {"d": d, "due": deadline(d)[1], "p": None, "error": None, "email": ""}
            if d["status"] in RESPONDABLE:
                try:
                    c = get_case(d["id"])
                    row["p"], row["email"] = c.p, (c.ch.get("billing_details") or {}).get("email") or ""
                except Exception as e:  # one broken dispute must not hide the others
                    log.exception("could not build %s", d["id"])
                    row["error"] = str(e) or type(e).__name__
            open_rows.append(row)
        else:
            closed_rows.append(d)
    open_rows.sort(key=lambda r: (r["d"]["status"] not in RESPONDABLE,
                                  (r["d"].get("evidence_details") or {}).get("due_by") or 0))
    return templates.TemplateResponse(request, "index.html", ctx(
        request, rows=open_rows, closed=closed_rows[:25], soon=due_soon(disputes), alert_days=ALERT_DAYS))


@app.get("/disputes/{dispute_id}")
def detail(request: Request, dispute_id: str, who: str = Depends(user)):
    c = get_case(dispute_id, fresh=True)
    ensure_files(c)
    d = c.d
    ok, label = deadline(d)
    ev = d.get("evidence_details") or {}
    return templates.TemplateResponse(request, "detail.html", ctx(
        request, d=d, ch=c.ch, p=c.p, audit=db.audit_for(dispute_id), due=label,
        respondable=d["status"] in RESPONDABLE and ok,
        staged=bool(ev.get("has_evidence")), submitted=(ev.get("submission_count") or 0) >= 1,
        response=db.responses().get(dispute_id)))


@app.post("/disputes/{dispute_id}/stage", dependencies=[Depends(csrf_ok)])
async def stage(request: Request, dispute_id: str, who: str = Depends(user)):
    c = get_case(dispute_id, fresh=True)
    require_respondable(c.d)
    form = await request.form()
    evidence = {}
    for k, v in form.items():
        if k.startswith("ev_") and k[3:] in TEXT_FIELDS and str(v).strip():
            evidence[k[3:]] = str(v).strip()
    total = sum(len(v) for v in evidence.values())
    if total > MAX_TEXT_TOTAL:
        raise HTTPException(400, f"Evidence text is {total:,} characters; Stripe allows {MAX_TEXT_TOTAL:,}.")
    ensure_files(c)
    for field_name, path in c.p.files.items():
        if field_name in FILE_FIELDS:
            evidence[field_name] = stripe.upload_evidence_file(path)
    stripe.stage_evidence(dispute_id, evidence)
    invalidate(dispute_id)
    db.log(dispute_id, who, "staged", f"fields: {', '.join(sorted(evidence))}")
    return RedirectResponse(f"/disputes/{dispute_id}", status_code=303)


@app.post("/disputes/{dispute_id}/submit", dependencies=[Depends(csrf_ok)])
def submit(request: Request, dispute_id: str, confirm: str = Form(""), who: str = Depends(user)):
    if confirm != "yes":
        raise HTTPException(400, "Tick the confirmation box. Stripe allows only one submission.")
    c = get_case(dispute_id, fresh=True)
    require_respondable(c.d)
    if not (c.d.get("evidence_details") or {}).get("has_evidence"):
        raise HTTPException(400, "Stage evidence before submitting.")
    stripe.submit(dispute_id)
    invalidate(dispute_id)
    db.record_response(dispute_id, "submitted", who, c.p.reason, c.p.strength, c.p.recommendation,
                       c.d["amount"], c.d["currency"])
    db.log(dispute_id, who, "submitted", f"confirmed all statements are true; strength={c.p.strength}")
    return RedirectResponse(f"/disputes/{dispute_id}", status_code=303)


@app.post("/disputes/{dispute_id}/accept", dependencies=[Depends(csrf_ok)])
def accept(request: Request, dispute_id: str, confirm: str = Form(""), who: str = Depends(user)):
    if confirm != "yes":
        raise HTTPException(400, "Tick the confirmation box. Accepting a dispute cannot be undone.")
    c = get_case(dispute_id, fresh=True)
    require_respondable(c.d)
    stripe.close(dispute_id)
    invalidate(dispute_id)
    db.record_response(dispute_id, "accepted", who, c.p.reason, c.p.strength, c.p.recommendation,
                       c.d["amount"], c.d["currency"])
    db.log(dispute_id, who, "accepted", f"dispute accepted (not contested); suggested={c.p.recommendation}")
    return RedirectResponse(f"/disputes/{dispute_id}", status_code=303)


@app.post("/demo/disputes/{dispute_id}/resolve", dependencies=[Depends(csrf_ok)])
def demo_resolve(request: Request, dispute_id: str, outcome: str = Form(""), who: str = Depends(user)):
    if MODE != "demo":
        raise HTTPException(404)
    d = stripe.resolve(dispute_id, outcome)
    invalidate(dispute_id)
    db.record_outcome(dispute_id, d["status"], d["reason"], d["amount"], d["currency"])
    db.log(dispute_id, who, "demo_outcome", outcome)
    return RedirectResponse(f"/disputes/{dispute_id}", status_code=303)


@app.get("/results")
def results(request: Request, who: str = Depends(user)):
    disputes = stripe.list_disputes()
    known = db.outcomes()
    for d in disputes:  # remember closed outcomes so they survive past Stripe's list window
        if d["status"] not in OPEN and known.get(d["id"], {}).get("status") != d["status"]:
            db.record_outcome(d["id"], d["status"], d.get("reason") or "", d.get("amount") or 0,
                              d.get("currency") or "usd")
    s = stats_mod.compute(disputes, db.responses(), db.outcomes())
    return templates.TemplateResponse(request, "results.html", ctx(
        request, s=s, min_n=stats_mod.MIN_FOR_CONCLUSION))


@app.get("/files/{dispute_id}/{name}")
def get_file(dispute_id: str, name: str, who: str = Depends(user)):
    base = (OUT / dispute_id).resolve()
    path = (base / name).resolve()
    if base.parent != OUT.resolve() or path.parent != base or path.suffix != ".pdf" or not path.is_file():
        raise HTTPException(404, "File not found.")
    return FileResponse(path, media_type="application/pdf")


# ---------- webhook -------------------------------------------------------

STATUS_EVENTS = {"charge.dispute.updated", "charge.dispute.closed", "charge.dispute.funds_withdrawn",
                 "charge.dispute.funds_reinstated"}


@app.post("/webhooks/stripe")
async def stripe_webhook(request: Request):
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET")
    if not secret:
        raise HTTPException(503, "Webhook not configured.")
    payload = await request.body()
    try:
        import stripe as stripe_sdk
        event = stripe_sdk.Webhook.construct_event(payload, request.headers.get("stripe-signature", ""), secret)
    except Exception:
        raise HTTPException(400, "Bad signature.")
    event = event.to_dict()  # stripe-python 15+ objects are not dicts
    if MODE in ("test", "live") and bool(event.get("livemode")) != (MODE == "live"):
        log.warning("ignored %s event %s: livemode does not match this app", event["type"], event.get("id"))
        return {"received": True, "ignored": "mode mismatch"}
    obj = event["data"]["object"]
    dispute_id = obj["id"]
    if event["type"] == "charge.dispute.created":
        try:
            c = get_case(dispute_id, fresh=True)
        except Exception:  # we still draft on first view; don't make Stripe retry for days
            log.exception("webhook: could not draft %s", dispute_id)
            db.log(dispute_id, "webhook", "draft_failed")
            return {"received": True, "drafted": False}
        if db.record_case(dispute_id, c.p.reason, c.p.strength, c.p.recommendation):
            db.log(dispute_id, "webhook", "drafted",
                   f"reason={c.p.reason} strength={c.p.strength} suggested={c.p.recommendation}")
    elif event["type"] in STATUS_EVENTS:
        status = obj.get("status")
        if status and db.outcomes().get(dispute_id, {}).get("status") != status:
            db.record_outcome(dispute_id, status, obj.get("reason") or "", obj.get("amount") or 0,
                              obj.get("currency") or "usd")
            db.log(dispute_id, "webhook", "status", status)
        invalidate(dispute_id)
    return {"received": True}
