# Deploying to Fly.io (free plan, test mode first)

The app runs as one small always-on machine built from this repo's Dockerfile. Data (database, PDFs,
backups) lives on a 1 GB Fly volume mounted at `/data`, which survives restarts and deploys.

**Cost:** Fly's Free plan gives $5 of usage a month. One always-on `shared-cpu-1x` machine with 256 MB
fits in it (the app peaked at 66 MB under load). The volume is $0.15 per GB-month, so 1 GB stays well
inside the allowance. Fly may ask for a card to stop abuse; check **Billing** after the first week to
confirm you are at $0.

Commands below are for PowerShell. Replace `dd-yourname` with your app name everywhere.

## 1. Install and sign in

```powershell
iwr https://fly.io/install.ps1 -useb | iex
```

Open a new terminal, then:

```powershell
fly auth signup
```

(or `fly auth login` if you already have an account). Choose the **Free** plan.

## 2. Create the app and its volume

In the project folder:

```powershell
fly apps create dd-yourname
```

```powershell
fly volumes create dd_data --size 1 --region lhr -a dd-yourname
```

Use the same region as `primary_region` in `fly.toml` (London, `lhr`, by default; change both if you
want another). Answer **yes** to the warning about a single volume: the app is meant to run on one
machine because the database is a single file.

## 3. Secrets

Secrets are set from your own terminal and never typed into a chat. Each command asks for the value
with hidden input. (Values are passed as arguments, not piped: Windows PowerShell can add an invisible
byte-order mark to piped text, which Fly rejects as `"﻿NAME" is not a valid secret name`.)

```powershell
foreach ($n in "STRIPE_API_KEY","DASHBOARD_PASSWORD") { $v = Read-Host "$n" -AsSecureString; $p = [Net.NetworkCredential]::new('', $v).Password; fly secrets set "$n=$p" -a dd-yourname --stage; Remove-Variable v, p }
```

```powershell
$b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b); fly secrets set "SECRET_KEY=$(-join ($b | % { $_.ToString('x2') }))" -a dd-yourname --stage; Remove-Variable b
```

```powershell
fly secrets set MERCHANT_NAME="Your Shop" -a dd-yourname --stage
```

At the hidden prompt, paste with right-click or Ctrl+V and press Enter. If you ever paste a key at the
normal `PS>` prompt by mistake, it is saved in PowerShell's history: roll the key in Stripe.

| Name | Value |
|---|---|
| `STRIPE_API_KEY` | your **test** key (`rk_test_...`). Never a live key at this stage. |
| `DASHBOARD_PASSWORD` | 12+ characters from a password manager, **not** the one in your local `.env` |
| `SECRET_KEY` | the random value the second command makes |
| `MERCHANT_NAME` | shown on the dashboard and PDFs |

Do **not** set `DATA_DIR`, `COOKIE_SECURE` or `DB_JOURNAL_MODE`: the defaults are right for Fly.

## 4. First deploy

```powershell
fly deploy --ha=false -a dd-yourname
```

`--ha=false` keeps it to one machine. Never scale above one (`fly scale count 1` if in doubt).

## 5. Check it

```powershell
fly logs -a dd-yourname
```

After each start you'll see the pre-flight check (`[PASS]` / `[FAIL]` lines, including
`Fly volume mounted at /data`) and `Dispute Desk starting: mode=test ...`. Fix any `[FAIL]`.

Open `https://dd-yourname.fly.dev`, sign in and open a test dispute. The orange "STRIPE TEST MODE"
banner must be showing.

## 6. Stripe webhook

1. Stripe Dashboard (test mode) > Developers > Webhooks > Add endpoint:
   `https://dd-yourname.fly.dev/webhooks/stripe`, events `charge.dispute.created`,
   `charge.dispute.updated`, `charge.dispute.closed`, `charge.dispute.funds_withdrawn`,
   `charge.dispute.funds_reinstated`.
2. Copy its signing secret in the same hidden way:
   ```powershell
   $v = Read-Host "STRIPE_WEBHOOK_SECRET" -AsSecureString; $p = [Net.NetworkCredential]::new('', $v).Password; fly secrets set "STRIPE_WEBHOOK_SECRET=$p" -a dd-yourname; Remove-Variable v, p
   ```
   The app restarts with it.
3. Create a test dispute (locally: `python scripts/make_test_disputes.py`). Its audit log on the
   deployed site should show `webhook · drafted` without you opening it first.

## 7. Deadline alarm (recommended)

The app checks every 6 hours for disputes due within 3 days that are not submitted. It always writes a
`DEADLINE` line to `fly logs` and shows a banner on the dashboard. To get a phone notification as well,
make a Slack or Discord incoming webhook (Slack: api.slack.com/messaging/webhooks; Discord: channel >
Edit > Integrations > Webhooks), then set it the hidden way:

```powershell
$v = Read-Host "ALERT_WEBHOOK_URL" -AsSecureString; $p = [Net.NetworkCredential]::new('', $v).Password; fly secrets set "ALERT_WEBHOOK_URL=$p" -a dd-yourname; Remove-Variable v, p
```

Alerts contain the dispute id, amount, reason and deadline, never the customer's name or email.

## 8. Deploy from GitHub (optional)

1. Make a deploy token: `fly tokens create deploy -a dd-yourname`.
2. On GitHub, open the repo, then Settings > Secrets and variables > Actions:
   - Secret `FLY_API_TOKEN`: the token from step 1
   - Variable `FLY_APP_NAME`: `dd-yourname`
3. Every push to `main` now runs the tests, deploys, then checks `/healthz` and that `/` redirects to
   the login page (workflow **deploy-fly**).

If you only use Fly, leave the Azure variables unset; the Azure workflow then only runs the tests.

## What can and can't cost money

- **Fixed:** one machine and one 1 GB volume. Fly never adds machines on its own with this config
  (`min_machines_running = 1`, no autoscaling). Only `fly scale count` or `fly machine clone`, run by you,
  adds more, so never run them.
- **Variable:** outbound data. Pages are a few KB, each IP is limited to 240 requests a minute, and
  oversized requests are cut off, so a stranger hammering the site costs cents, not dollars.
- **Stripe:** reading disputes is free. Stripe's counter fee is charged only when a person submits
  evidence, and the app never submits on its own.
- **Check:** Fly dashboard > Billing once a week for the first month.

## Day to day

- **Updates**: push to `main` (with step 7), or run `fly deploy --ha=false -a dd-yourname`.
- **Roll back**: `fly releases -a dd-yourname`, then `fly deploy --image <older image> -a dd-yourname`,
  or revert the commit and push.
- **Backups**: a consistent copy of the database is written daily to `/data/backups` (newest 14 kept).
  Fly also snapshots the volume daily. To download the newest backup:
  ```powershell
  fly ssh sftp get /data/backups/<file>.db -a dd-yourname
  ```
  (`fly ssh console -a dd-yourname -C "ls /data/backups"` lists them). They contain customer data, so
  keep them somewhere private.
- **Costs**: Billing in the Fly dashboard. One machine plus a 1 GB volume should stay inside the free
  allowance.

## Before live mode

Privacy policy, a data processing agreement with each merchant, and at least one real dispute run in
draft-only mode. Then set the live key as `STRIPE_API_KEY` and add `ALLOW_LIVE_MODE=1` (both with the
hidden-input command above); the banner turns red.
