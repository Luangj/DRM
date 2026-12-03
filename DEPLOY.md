# Deploying Dispute Desk

One deployment serves **one merchant** (one Stripe account). Serving several merchants from one
deployment needs Stripe Connect, which is not built yet.

## What you need

- A host that runs a Docker container and gives it **HTTPS** and a **persistent disk**: Azure App Service
  (GitHub Student Pack credits), Fly.io, Render or Railway all work.
- A Stripe **test** secret key to start. The app refuses `sk_live_` keys unless `ALLOW_LIVE_MODE=1`.

## Steps

1. Build the image: `docker build -t dispute-desk .`
2. Mount a persistent volume at `/data`. The database (audit log, results) and the generated PDFs live there.
   **Back it up.** The audit log is your record of what was submitted.
3. Set these environment variables in the host's settings, not in the image:

   | Variable | Value |
   |---|---|
   | `STRIPE_API_KEY` | `sk_test_...` (or a restricted `rk_test_...` key: Disputes and Files write; Charges, Customers and Invoices read) |
   | `DASHBOARD_PASSWORD` | 12+ characters, from a password manager |
   | `SECRET_KEY` | `python -c "import secrets;print(secrets.token_hex(32))"` |
   | `MERCHANT_NAME` | shown on the dashboard and PDFs |
   | `STRIPE_WEBHOOK_SECRET` | from step 5 |
   | `ACTIVITY_URL`, `ACTIVITY_SECRET` | the merchant's activity endpoint (see `docs/merchant_endpoint_example.py`) |

   Expose the container **only through the host's HTTPS load balancer**. Login throttling and the
   rate limit need the real client IP: on Fly.io and Azure the app finds it by itself. Elsewhere set
   `CLIENT_IP_HEADER` to the header your proxy overwrites (e.g. `cf-connecting-ip` behind Cloudflare,
   `x-forwarded-for` if the proxy appends the client IP as the last entry).
4. Run **one** instance with **one** worker (the Dockerfile already does this). SQLite, the login throttle and
   the page cache live in that one process. Do not scale out.
5. In Stripe (Developers > Webhooks) add an endpoint `https://<your-host>/webhooks/stripe` with events
   `charge.dispute.created`, `charge.dispute.updated`, `charge.dispute.closed`,
   `charge.dispute.funds_withdrawn` and `charge.dispute.funds_reinstated`. Copy its signing secret into
   `STRIPE_WEBHOOK_SECRET`.
6. Check `https://<your-host>/healthz` returns `{"ok": true, "mode": "test"}`. Sign in and open a dispute.

## Before live mode

- Privacy policy and a data processing agreement with each merchant (you will see their customers' data).
- At least one real dispute run end to end in draft-only mode, with the merchant reading every field.
- Then set `ALLOW_LIVE_MODE=1` with an `sk_live_`/`rk_live_` key. The red banner shows you are live.

## Run locally without Docker

```
pip install -r requirements.txt
uvicorn app.main:app
```

No `STRIPE_API_KEY` = demo mode with made-up data. With a test key over plain `http://127.0.0.1`, set
`COOKIE_SECURE=0` or the login cookie will not stick.
