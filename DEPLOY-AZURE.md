# Deploying to Azure App Service (test mode first)

The app runs as plain Python code on App Service (no Docker, no container registry). GitHub Actions
runs the tests and deploys every push to `main`. Data (database, PDFs, backups) lives in `/home/data`,
which survives restarts and deploys. The app detects Azure and uses SQLite's network-safe journal there.

Portal labels move around now and then; if a name differs slightly, look for the nearest match.

## 1. Create the Web App

1. Activate **Azure for Students** (GitHub Student Pack) and sign in at portal.azure.com.
2. Create a resource > **Web App**:
   - Resource group: new, e.g. `dispute-desk`
   - Name: your choice (it becomes part of the URL)
   - Publish: **Code** · Runtime stack: **Python 3.12** · Operating system: **Linux**
   - Region: the one closest to you
   - Pricing plan: **Basic B1**. The free F1 tier sleeps when idle (webhooks would time out) and
     has no "Always on".
   - Deployment tab: leave GitHub Actions **off** (this repo already has its own workflow).
     Turn **Basic authentication on** (the deploy uses a publish profile, which needs it).
3. Create, then open the app.

## 2. Settings (Settings > Environment variables > App settings)

| Name | Value |
|---|---|
| `STRIPE_API_KEY` | your **test** key (`rk_test_...`). Never a live key at this stage. |
| `DASHBOARD_PASSWORD` | 12+ characters from a password manager. **Not** the one in your local `.env`. |
| `SECRET_KEY` | new random value: `python -c "import secrets;print(secrets.token_hex(32))"` |
| `MERCHANT_NAME` | shown on the dashboard and PDFs |
| `SCM_DO_BUILD_DURING_DEPLOYMENT` | `true` (Azure installs requirements.txt on deploy) |

Do **not** set `DATA_DIR`, `DB_JOURNAL_MODE` or `COOKIE_SECURE`: the defaults are right for Azure.
Optional, more secure: store the Stripe key in Key Vault and reference it from the setting.

The restricted key needs: Disputes **write**, Files **write**, Charges / Customers / Invoices **read**.
The key you used for the local test run already passed these checks.

## 3. Configuration (Settings > Configuration)

- General settings > **Startup command**: `bash startup.sh`
- **Always on**: On · **HTTPS only**: On · Minimum TLS: 1.2 · FTP: disabled · Session affinity: Off
- Monitoring > **Health check**: On, path `/healthz`
- Scale out: keep **1 instance**. Never more: the database is a single file.

## 4. GitHub

1. On github.com create a new **private** repository (empty: no README, no .gitignore).
2. In this project folder:
   ```
   git remote add origin https://github.com/<you>/<repo>.git
   git push -u origin main
   ```
3. Repo > Settings > Secrets and variables > Actions:
   - Secret `AZURE_WEBAPP_PUBLISH_PROFILE`: the whole file from the Web App's Overview >
     **Download publish profile**
   - Variable `AZURE_WEBAPP_NAME`: the Web App name
   - Variable `AZURE_WEBAPP_URL`: the `https://...` default domain from Overview (no trailing slash)
4. Actions tab > **deploy-azure** > Run workflow (or push any commit). It runs the tests, deploys,
   then checks `/healthz` and that `/` redirects to the login page.

## 5. Check it

- Monitoring > **Log stream**: after each start you'll see the pre-flight check (`[PASS]`/`[FAIL]` lines)
  and `Dispute Desk starting: mode=test ... azure=True journal=DELETE`. Fix any `[FAIL]`.
- Open the URL, sign in, open a test dispute. The orange "STRIPE TEST MODE" banner must be showing.

## 6. Stripe webhook

1. Stripe Dashboard (test mode) > Developers > Webhooks > Add endpoint:
   `https://<your default domain>/webhooks/stripe`, events `charge.dispute.created`,
   `charge.dispute.updated`, `charge.dispute.closed`, `charge.dispute.funds_withdrawn`,
   `charge.dispute.funds_reinstated`.
2. Copy its signing secret into the app setting `STRIPE_WEBHOOK_SECRET` (the app restarts).
3. Create a test dispute (locally: `python scripts/make_test_disputes.py`). Its audit log on the
   deployed site should show `webhook · drafted` without you opening it first.

## Day to day

- **Updates**: push to `main`. Tests must pass before anything deploys.
- **Roll back**: Actions > an older successful deploy-azure run > Re-run, or revert the commit.
- **Backups**: a consistent copy of the database is written daily to `/home/data/backups` (newest 14
  kept). Download them from Development Tools > Advanced Tools (Kudu) > Debug console now and then;
  they contain customer data, so keep them somewhere private.
- **Costs**: B1 is billed per hour against the student credit. Set a budget alert in Cost Management.

## Before live mode

Privacy policy, a data processing agreement with each merchant, and at least one real dispute run in
draft-only mode. Then put the live key in `STRIPE_API_KEY` and add `ALLOW_LIVE_MODE=1`; the banner
turns red.
