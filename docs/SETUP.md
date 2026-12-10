# Setup

[← Back to the README](../README.md) · [Command line](CLI.md) · [How it works](HOW_IT_WORKS.md)

## Install and run

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# With fake data (no API access needed):
python -m retrack sample_catalog.csv --mock

# With the real MLC API (after you're approved):
cp .env.example .env   # then fill in your MLC login
python -m retrack your_catalog.csv --out report.csv
```

The web UI:

```bash
python -m retrack.web --mock       # try it with sample data: nothing leaves your computer
python -m retrack.web --mock-mlc   # sample data, but real Stripe test checkout (needs test keys)
python -m retrack.web              # the real thing (needs MLC_USERNAME / MLC_PASSWORD)
```

Your browser opens **http://localhost:8000**. Use `--port 8001` if 8000 is taken.

Retrack reads `.env` by itself when it starts, so there's nothing to `export`. A variable you set in the terminal wins over `.env`. `.env` is git-ignored; never put real values in `.env.example`, which is committed.

Run the tests: `pytest`. They never read your `.env` and never call Stripe.

## Set up `.env`

`.env.example` lists every setting, all blank. Copy it to `.env` and fill in only what you use:

| Variable | What it's for | Needed? |
|---|---|---|
| `MLC_USERNAME`, `MLC_PASSWORD` | Your Public Search API login from The MLC | For real checks |
| `ANTHROPIC_API_KEY` | The AI features (Smart names, AI search, `--smart-import`) | Optional |
| `RETRACK_AI_DAILY_LIMIT_USD` | The most the web UI's AI checks may cost per day, in dollars (estimated from token counts) | Optional: blank means 5; 0 turns the AI off |
| `STRIPE_SECRET_KEY`, `STRIPE_PUBLISHABLE_KEY` | Taking payment for the fix pack in the web UI | Optional: without them, "Pay (demo)" |
| `STRIPE_WEBHOOK_SECRET` | Lets Stripe confirm payments directly (`whsec_...`) | Optional, recommended |
| `RETRACK_PAYMENTS_LIVE` | Set to `1` only to allow a live Stripe key (real money) | Leave blank |
| `RETRACK_HOSTED`, `RETRACK_ORIGIN`, `RETRACK_INVITE_CODE`, `PORT` | Hosted mode on Render (see [Hosting on Render](#hosting-on-render)) | Leave blank on your computer |

## Getting Stripe test keys

1. Make a free account at [stripe.com](https://stripe.com), or a sandbox with the Stripe CLI (`stripe sandbox create`), which needs no sign-up.
2. In the Dashboard, make sure you're in **test mode** or a **sandbox** (not live), then go to **Developers → API keys**.
3. Copy the **Publishable key** (`pk_test_...`) into `STRIPE_PUBLISHABLE_KEY`.
4. For the secret key, use a **restricted key** (see below). Copy it (`rk_test_...`) into `STRIPE_SECRET_KEY`. A full secret key (`sk_test_...`) works too, but can do far more than Retrack needs.
5. Start Retrack. It prints "Payments: Stripe test mode". On the pay step, use card **4242 4242 4242 4242**, any future date and any CVC.

Retrack refuses to start with a live key (`sk_live_...` or `rk_live_...`) unless `RETRACK_PAYMENTS_LIVE=1` is also set, and it never prints your keys.

**Try payments before you have MLC access:** `python -m retrack.web --mock-mlc` uses sample MLC data and offline AI (like `--mock`, with the "Sample data, not real results" banner on every page), but a real Stripe test checkout when your test keys are set. `--mock` stays fully offline with Pay (demo).

### The restricted key

A restricted key only lets Retrack do what it needs, so a leaked key can do little harm. In **Developers → API keys**, choose **Create restricted key**, name it "Retrack", set **Checkout Sessions** to **Write**, and leave everything else at **None**. Write covers the three calls Retrack makes: create a checkout, look one up, and close an old one.

## Test the Stripe webhook on your computer

Besides sending customers back to Retrack, Stripe tells Retrack directly when a payment succeeds, with a signed message called a *webhook*. That way a payment still unlocks the fixes even if the customer closes the tab on Stripe's page. Retrack only trusts webhooks signed with your `STRIPE_WEBHOOK_SECRET`.

Stripe can't reach `localhost` by itself, so locally the Stripe CLI forwards webhooks to you:

1. Install the Stripe CLI: on a Mac, `brew install stripe/stripe-cli/stripe`; otherwise see [docs.stripe.com/stripe-cli](https://docs.stripe.com/stripe-cli).
2. Log in: `stripe login` (it opens your browser once).
3. In a second terminal window, start forwarding the two events Retrack handles (use Retrack's port, 8000 unless you changed it):

   ```bash
   stripe listen --events checkout.session.completed,checkout.session.async_payment_succeeded --forward-to localhost:8000/stripe/webhook
   ```

4. It prints `Your webhook signing secret is whsec_...`. Copy that into `.env` as `STRIPE_WEBHOOK_SECRET=whsec_...`, then restart Retrack.
5. Pay with the 4242 card. In the `stripe listen` window you'll see `checkout.session.completed` and `[200]`.

Keep `stripe listen` running while you test. Its secret stays the same between runs.

## Getting MLC API access

Apply for The MLC's **Public Search API** on their Data Programs page: https://www.themlc.com/dqi. Once approved, put the login in `.env` as `MLC_USERNAME` and `MLC_PASSWORD`.

## Hosting on Render

Locally Retrack only answers this computer (127.0.0.1). For outside testers it can run on [Render](https://render.com) in **hosted mode** (`RETRACK_HOSTED=1`): it listens on Render's `PORT`, asks for an invite code once, accepts form posts only from your own address (`RETRACK_ORIGIN`), and limits how often one connection can upload, run a check or start a payment. Files live on Retrack's server, not the tester's computer, and are deleted within 60 minutes. Every compliance rule is the same as locally.

`render.yaml` in this repository describes the service (a *Blueprint*): one **Starter** web service, **one instance** (sessions live in the server's memory, so a second copy wouldn't know them), a health check at `/health`, and manual deploys. Not the free plan: it goes to sleep when idle, which wipes sessions.

### 1. Connect GitHub

1. Push this repository to GitHub (it's already there if `git push` works).
2. Make an account at [render.com](https://render.com) and choose **Sign in with GitHub**.
3. In the Render Dashboard, choose **New → Blueprint**. Allow Render to see the Retrack repository, pick it, and press **Connect**.
4. Render reads `render.yaml` and shows one service, **retrack**. It asks for a value for each secret setting (next step).

### 2. Set the environment variables

Render asks for these because `render.yaml` marks them `sync: false`: their values are typed into Render and never stored in git. You can change them later in the service's **Environment** tab. Retrack prints a warning at startup naming any that are missing (never their values).

| Variable | What to put | Notes |
|---|---|---|
| `RETRACK_ORIGIN` | The public address, e.g. `https://retrack.onrender.com` | No trailing path. You see the real address after the first deploy (top of the service page); put your best guess now and fix it then. Several are allowed, comma-separated. Without it every form is refused. |
| `RETRACK_INVITE_CODE` | A long random code | Make one with `python3 -c "import secrets; print(secrets.token_urlsafe(12))"`. Without it nobody can get in. Changing it locks every tester out until they type the new one. |
| `MLC_USERNAME`, `MLC_PASSWORD` | Retrack's Public Search API login | Needed for real checks. |
| `STRIPE_SECRET_KEY`, `STRIPE_PUBLISHABLE_KEY` | Test keys (`rk_test_…`, `pk_test_…`) | See [Getting Stripe test keys](#getting-stripe-test-keys). A live key is refused unless `RETRACK_PAYMENTS_LIVE=1`. |
| `STRIPE_WEBHOOK_SECRET` | The hosted endpoint's `whsec_…` secret | Leave it blank for now; step 5 makes it. |
| `ANTHROPIC_API_KEY` | Your Claude API key | For the paid add-ons. |

`RETRACK_HOSTED=1`, `PYTHON_VERSION` and `RETRACK_AI_DAILY_LIMIT_USD=5` are already set by `render.yaml`. Render sets `PORT` itself.

Press **Apply**. Render installs `requirements.txt` and starts `python -m retrack.web`.

### 3. Check it's running

1. Open `https://<your address>/health`. It should say `{"ok": true}`.
2. In the service's **Logs** tab, look for "Retrack is running in hosted mode" and any `Warning: … is not set` lines.
3. If the address differs from what you put in `RETRACK_ORIGIN`, fix it in **Environment** and save (Render restarts the service).
4. Open the address. You should see "Retrack is invite-only for now". Enter the code; you land on the upload page.

### 4. Add a custom domain (optional)

1. In the service, open **Settings → Custom Domains → Add Custom Domain** and enter e.g. `retrack.yourdomain.com`.
2. Render shows a DNS record to add. At your domain provider (where you bought the domain), add that **CNAME** record pointing `retrack` to your `….onrender.com` address.
3. Wait until Render shows the domain as **Verified** and the certificate as issued (minutes to an hour). Render handles HTTPS for you.
4. Update `RETRACK_ORIGIN` to list the new address first: `https://retrack.yourdomain.com,https://retrack.onrender.com`. The first one is where Stripe sends customers back after paying.

### 5. Add the hosted Stripe webhook

The `whsec_…` secret from `stripe listen` only works for the CLI on your computer. The hosted Retrack needs its own endpoint and its own secret.

1. In the Stripe Dashboard, in **test mode**, go to **Developers → Webhooks → Add endpoint**.
2. Endpoint URL: `https://retrack.yourdomain.com/stripe/webhook` (your address from `RETRACK_ORIGIN`, plus `/stripe/webhook`).
3. Events: choose exactly `checkout.session.completed` and `checkout.session.async_payment_succeeded`, then **Add endpoint**.
4. On the endpoint's page, reveal the **Signing secret** (`whsec_…`) and copy it into Render as `STRIPE_WEBHOOK_SECRET`. Save (Render restarts the service).
5. Test: upload a catalog, pay with card **4242 4242 4242 4242**, then check the endpoint's page in Stripe: the event should show **200**.

The webhook is the one route that needs neither the invite code nor the Origin check: Stripe isn't a browser. Its signature check protects it instead.

### 6. Invite testers

Send each tester the address and the invite code. They type the code once; a cookie remembers it until they close the browser (no accounts). To lock everyone out, change `RETRACK_INVITE_CODE`.

### 7. Deploying updates: deploy when nobody is mid-order

Sessions live in the server's memory, so **a redeploy or restart wipes every session in progress** (uploads, results, open orders and paid-for fix pages) and resets the daily AI cap. So:

- Deploys are manual (`autoDeployTrigger: "off"` in `render.yaml`): pushing to GitHub doesn't deploy by itself.
- **Deploy when nobody is mid-order.** Tell testers first, or wait for a quiet hour. Then in Render press **Manual Deploy → Deploy latest commit**. Saving an environment variable restarts the service too, so the same rule applies.
- Run `pytest` before you deploy.

### Limits per connection

Hosted, each connection (IP address) may upload 10 files, run 20 checks and start 20 payments an hour, and try 10 invite codes in 15 minutes (`RATE_LIMITS` in `retrack/hosting.py`). Over that, the page says "Too many tries" and nothing is charged. The address is taken from the last entry of `X-Forwarded-For`, the one Render's proxy adds; it is kept only in memory and never logged. The 5 MB upload, 500-song and AI limits are the same as locally.
