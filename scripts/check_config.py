"""Pre-flight check: run where the app runs (locally, or in Azure's SSH console) before trusting a deploy.

    python scripts/check_config.py

Checks settings, the data folder, the database, and that the Stripe key can do everything the app needs.
Only reads from Stripe. Never prints secret values. Exit code 1 if anything FAILs.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
results = []


def report(level, msg):
    results.append(level)
    print(f"[{level}] {msg}")


try:
    import app.main as m  # runs every startup safety check
except Exception as e:  # noqa: BLE001
    report("FAIL", f"App refuses to start: {e}")
    sys.exit(1)
from app import db  # noqa: E402

report("PASS", f"Settings accepted. Mode: {m.MODE}. Login required: {m.LOGIN_REQUIRED}.")
if m.MODE == "live":
    report("WARN", "LIVE mode: real banks and money. Make sure this was a deliberate decision.")
if m.MODE != "demo" and not m.COOKIE_SECURE:
    report("FAIL", "COOKIE_SECURE is off with a Stripe key. Only acceptable for local http testing.")

# ---- storage
try:
    db.ping()
    c = db.conn()
    actual = c.execute("PRAGMA journal_mode").fetchone()[0].upper()
    c.close()
    report("PASS", f"Database OK at {db.DB_PATH} (journal mode {actual}).")
    if db.ON_AZURE and actual == "WAL":
        report("FAIL", "WAL journal on Azure's network storage can corrupt the database. Unset DB_JOURNAL_MODE.")
    probe = db.DATA_DIR / ".write-test"
    probe.write_text("ok")
    probe.unlink()
    report("PASS", f"Data folder writable: {db.DATA_DIR}")
    if db.ON_AZURE and not str(db.DATA_DIR).startswith("/home/"):
        report("FAIL", "On Azure, DATA_DIR must be under /home (everything else is wiped on restart/deploy).")
    if db.ON_AZURE and str(db.DATA_DIR).startswith("/home/site/wwwroot"):
        report("FAIL", "DATA_DIR is inside the app folder, which every deploy replaces.")
    if os.environ.get("FLY_APP_NAME"):
        if os.path.ismount(db.DATA_DIR):
            report("PASS", f"Fly volume mounted at {db.DATA_DIR}.")
        else:
            report("FAIL", f"No Fly volume mounted at {db.DATA_DIR}: all data is lost on the next deploy. "
                           "Create one (fly volumes create dd_data) and check [mounts] in fly.toml.")
except Exception as e:  # noqa: BLE001
    report("FAIL", f"Storage problem: {e}")

# ---- Stripe permissions (read-only calls)
if m.MODE != "demo":
    import stripe
    stripe.api_key = m.API_KEY
    checks = [
        ("Disputes (read)", lambda: stripe.Dispute.list(limit=1)),
        ("Charges (read)", lambda: stripe.Charge.list(limit=1)),
        ("Customers (read)", lambda: stripe.Customer.list(limit=1)),
        ("Invoices (read)", lambda: stripe.Invoice.list(limit=1)),
        ("Files (read)", lambda: stripe.File.list(limit=1, purpose="dispute_evidence")),
    ]
    for name, call in checks:
        try:
            call()
            report("PASS", f"Stripe {name}")
        except stripe.PermissionError:
            report("FAIL", f"Stripe key lacks {name}. Add it to the restricted key in the Stripe Dashboard.")
        except stripe.AuthenticationError:
            report("FAIL", "Stripe rejected the key (revoked or mistyped).")
            break
        except stripe.StripeError as e:
            report("FAIL", f"Stripe {name}: {e.user_message or type(e).__name__}")
    report("INFO", "Write access (Disputes write, Files write) cannot be checked without changing data. "
                   "Stage evidence on a test dispute to confirm it.")
    try:
        acct = stripe.Account.retrieve().to_dict()
        name = ((acct.get("settings") or {}).get("dashboard") or {}).get("display_name") or acct.get("id")
        report("PASS", f"Stripe account: {name}")
    except stripe.StripeError:
        report("INFO", "Could not read the account name (restricted keys often can't; that's fine).")

# ---- webhook + merchant data
wh = os.environ.get("STRIPE_WEBHOOK_SECRET") or ""
if not wh and m.MODE == "live":
    report("FAIL", "STRIPE_WEBHOOK_SECRET is required in live mode: without it outcomes and new disputes are "
                   "only seen when someone opens the dashboard.")
elif not wh:
    report("WARN", "STRIPE_WEBHOOK_SECRET not set: new disputes are only drafted when you open them, and "
                   "outcomes only update when you visit Results.")
elif not wh.startswith("whsec_"):
    report("FAIL", "STRIPE_WEBHOOK_SECRET should start with whsec_ (the endpoint's signing secret).")
else:
    report("PASS", "Webhook signing secret set.")
if m.MODE == "live" and not os.environ.get("ALERT_WEBHOOK_URL"):
    report("WARN", "No ALERT_WEBHOOK_URL: deadline warnings only appear in the logs and on the dashboard.")
if m.MODE == "live" and not m.SITE_URL:
    report("WARN", "No SITE_URL: the dashboard won't link to your Terms and Privacy pages.")
report("PASS" if os.environ.get("ACTIVITY_URL") else "WARN",
       "Merchant activity endpoint configured." if os.environ.get("ACTIVITY_URL") else
       "No ACTIVITY_URL: evidence uses Stripe data plus demo/test activity only.")

fails = results.count("FAIL")
print(f"\n{fails} problem(s)." if fails else "\nAll checks passed.")
sys.exit(1 if fails else 0)
