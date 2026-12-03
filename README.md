# Dispute Desk

Stripe dispute evidence builder. Reads a dispute + the merchant's own activity data, drafts Stripe's
evidence fields and PDFs per reason code, and waits for a person to review, stage and approve before
anything is submitted. Stripe allows one submission per dispute, so nothing is ever sent automatically.

## Run

```
pip install -r requirements.txt
uvicorn app.main:app          # http://localhost:8000
```

No `STRIPE_API_KEY` = demo mode with made-up data and no login. Settings are in `.env.example`.
To deploy: [DEPLOY-FLY.md](DEPLOY-FLY.md) (Fly.io, free plan), [DEPLOY-AZURE.md](DEPLOY-AZURE.md) (Azure App
Service) or [DEPLOY.md](DEPLOY.md) (any Docker host).
Releasing to clients: [RELEASE.md](RELEASE.md). Public website and legal pages: `site/`.
Before trusting a deploy, `python scripts/check_config.py` checks settings, storage and Stripe permissions.

## Pages

- **Disputes**: open disputes with case strength and suggested action, plus recently closed ones.
- **Dispute page**: timeline, editable evidence, generated PDFs and Stripe receipt, then Stage →
  Submit (with confirmation), or Accept if the customer is right. Every action is in the audit log.
- **Results**: how well it works. Win rate and money recovered for disputes answered through Dispute
  Desk, against every other dispute on the account (the baseline), with a likely range because small
  numbers swing a lot. Also checks whether "strong" cases really win more often than "weak" ones. Outcomes
  arrive by webhook (`charge.dispute.closed`, `.updated`, `.funds_*`) and are re-read from Stripe on each visit.

## Safety rails

- Live keys refused unless `ALLOW_LIVE_MODE=1`; unknown key types, short passwords or missing
  `SECRET_KEY` stop the app at startup.
- Login with per-IP and global throttling, session rotation, CSRF tokens on every form, strict
  security headers, HttpOnly/SameSite=strict/Secure cookies.
- Only evidence fields Stripe accepts are sent; text is capped at Stripe's 150,000 characters; nothing
  can be staged, submitted or accepted after the deadline or once a dispute is closed.
- Merchant data is schema-checked (types, timezones, IPs) and escaped in pages and PDFs.
- Stripe errors show a readable page; one broken dispute never hides the others.
- Webhooks: signature checked, retries deduplicated, test/live mismatch ignored.
- Abuse limits (tested by attacking a local copy): the client IP comes from the platform's own header so it
  can't be faked; 240 requests a minute per IP; requests over 2 MB (1 MB for webhooks) are cut off while
  streaming; failed logins can't fill the disk. Memory stays flat under a 300 MB junk upload.
- Deadline alarm: every 6 hours it checks for disputes due within 3 days and not submitted, logs them,
  shows a banner, and (with `ALERT_WEBHOOK_URL`) posts to Slack or Discord. It never submits anything.

## Test

```
pip install -r requirements-dev.txt
python -m pytest            # unit, flow, security, startup and property-based tests
pip-audit -r requirements.txt
bandit -r app -ll
```

CI runs all of this on Python 3.12 and 3.13, builds the Docker image and checks it starts healthy.

Demo scenarios in `app/fixtures.py`: dp_dd_* (should contest), dp_fr_1 (Visa fraud, CE 3.0 candidate),
dp_lo_1 (customer really cancelled → engine says accept), dp_hist_* (closed, for the results baseline).

## Not built yet

Stripe Connect (several merchants in one deployment), an LLM polish pass (templates stay the source of
truth for facts), Postgres for multi-instance hosting.
