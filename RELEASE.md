# Release checklist

The software side is done. What's left is a few things only you can do, in this order.

## Once

1. **Fill in `site/details.txt`** (your name or company, an address, a contact email, a start date).
   Push it to GitHub.
2. **Turn on the website**: on GitHub, open the repo, then Settings > Pages > Source: **GitHub Actions**.
   The site publishes by itself once every detail is filled in. A private repo needs GitHub Pro, which
   is free with the GitHub Student Pack; otherwise make the repo public. Everything secret is kept out
   of the repo, so that's safe.
3. **Have the Terms, Privacy Policy and Data Processing Agreement read by a solicitor** before your
   first paying client. They are complete drafts written for this exact product under UK law, but they
   are not legal advice.
4. **Register with the ICO** (ico.org.uk/fee). Most UK businesses that handle personal data pay a small
   yearly data protection fee.

## For each new client

1. They agree to the Terms (an email saying "I agree to the terms at <your site>/terms.html" is enough).
2. Create one Fly app for them, following [DEPLOY-FLY.md](DEPLOY-FLY.md). Never put two clients in one app.
3. They create a **restricted** Stripe key with exactly: Disputes write, Files write, Charges /
   Customers / Invoices read. They set it with the hidden-input command; nobody pastes it in chat or email.
4. Set `SITE_URL` (your website address) and `ALERT_WEBHOOK_URL` (their Slack or Discord), add the Stripe
   webhook, then check `fly logs` shows only `[PASS]` lines.
5. Run their first real dispute in **draft-only mode**: build it, review it together, but submit it
   from Stripe's own dashboard if unsure.
6. Only then switch to live: set the live restricted key and `ALLOW_LIVE_MODE=1`. The banner turns red.

## When a client leaves

They revoke the Stripe key. You run `fly apps destroy <their app>`, which deletes the app, its data
and its volume, within 30 days of the end, as the agreement promises.
