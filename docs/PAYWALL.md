# jafo.live paywall: accounts, plans and billing

Code: `pi/web/billing.py` (accounts, plans, Stripe, Apple, sign-in wall), gates in `live.py`, `air.py`,
`cameras.py`, `app.py` (`/audio`), front end in `static/brief.js` + `static/paywall.js`, pages in
`templates/{pricing,account,account_login,account_password,email_login}.html`.
Everything is **off** until `JAFO_PAYWALL=1` in the hub's `/home/ubuntu/jafo/.env`.

## Plans

| | Free | Plus $5/mo | Pro $11/mo |
|---|---|---|---|
| Big stories (newsworthy.py, ~9% of incidents) | ✓ | ✓ | ✓ |
| Push alerts, weather | ✓ | ✓ | ✓ |
| Radio audio, every incident, story detail for all | | ✓ | ✓ |
| Map, Near me, cameras, radar, units, radio wire, replay | | ✓ | ✓ |
| Console (`/pro`) and walls (`/wall/*`) | | | ✓ |

Always Pro: owners (`JAFO_ADMIN_EMAILS`), admins, the edge (jafo.local sends its node token),
`JAFO_COMP_EMAILS` (comma list: press partners, friends). 7-day trial, once per account (`JAFO_TRIAL_DAYS`).
`JAFO_LOGIN_REQUIRED=1` additionally makes the free tier sign-in only (an account wall in front of /live).

## Sign-in

* **Google**: works today. Uses the admin OAuth client; no Google Cloud changes needed.
* **Email + password**: works today (scrypt hashes, rate limited, "account exists" on duplicate sign-up).
* **Forgot password**: needs Resend (below). Until then the page tells people to use Google.
* A Google sign-in proves the address and wipes any password that was never verified, so nobody can
  pre-register your email with their own password and ride along on your subscription.

## Billing

* **Stripe (web)**: Checkout for new subscriptions, prorated switch Plus <-> Pro, Customer Portal for
  card/cancel/invoices, webhook keeps `users.plan/status/period_end` in sync (3-day grace on failed renewals).
  **Apple Pay and Google Pay appear in Stripe Checkout automatically** on Safari/iPhone and Chrome/Android:
  that is the quickest "pay with Apple" and needs no App Store app.
* **Apple App Store (in-app subscriptions)**: server side is built (`/api/billing/apple/transaction`,
  `/api/billing/apple/notifications`, StoreKit 2 JWS verified against Apple's root CAs in
  `/var/jafo/config/apple/`). It needs an iOS app to sell from; see step 5. A user's plan is the better of
  their Stripe and Apple subscriptions; web checkout is refused while an Apple subscription is active.

## Next steps (Drew)

1. **Stripe keys (5 min).** Stripe Dashboard → Developers → API keys → copy the **test** secret key
   (`sk_test_…`) and send it. I run `scripts/stripe_setup.py sk_test_…`, which creates the Plus/Pro prices,
   the webhook and the Customer Portal and prints the `.env` lines. Also in Stripe: Settings → Payment
   methods → make sure **Apple Pay** and **Google Pay** are on (they are by default).
2. **Resend for password-reset emails (10 min).** resend.com → sign up → Domains → add `jafo.live` → put
   the 3 DNS records it shows (SPF/DKIM) into the jafo.live DNS → API Keys → create one → send it.
   It goes in as `JAFO_RESEND_API_KEY` and `JAFO_MAIL_FROM="JAFO <hello@jafo.live>"`.
3. **Test run together (15 min).** Paywall on for a test window, you sign up with a second email, buy Plus
   with Stripe's test card `4242 4242 4242 4242`, check audio/map unlock, switch to Pro, cancel in the portal.
4. **Go live.** Swap to the **live** key (`sk_live_…`), re-run `stripe_setup.py` (live mode has its own prices
   and webhook), set `JAFO_PAYWALL=1`, restart jafo-web. Decide first: free tier open to everyone (default)
   or sign-in required (`JAFO_LOGIN_REQUIRED=1`). Sign the wall TVs in with a Pro or comp account, or add
   their emails to `JAFO_COMP_EMAILS`.
5. **Apple subscriptions (optional, longer).** Needs: an Apple Developer account ($99/yr), an iOS app
   (realistically a native shell around jafo.live with push + StoreKit; a bare website wrapper risks rejection
   under App Review guideline 4.2), and in App Store Connect a subscription group with
   `live.jafo.plus.monthly` ($4.99) and `live.jafo.pro.monthly` ($10.99), Server Notifications V2 URL
   `https://jafo.live/api/billing/apple/notifications`. Then set `JAFO_APPLE_BUNDLE_ID`, `JAFO_APPLE_APP_ID`,
   `JAFO_APPLE_ENV=Production`. Apple keeps 15% (Small Business Program) to 30%. US apps may also link out to
   web checkout instead of using in-app purchase; check current App Review rules before choosing.

## Operations

* Check a user: `sqlite3 /var/jafo/jafo.db "SELECT email, plan, status, datetime(period_end,'unixepoch'), apple_plan, apple_status FROM users WHERE email='…'"`
* Comp someone: add to `JAFO_COMP_EMAILS`, restart jafo-web.
* Webhook problems: `journalctl -u jafo-web | grep stripe`; Stripe Dashboard → Developers → Webhooks shows deliveries.
* Kill switch: `JAFO_PAYWALL=0` + restart jafo-web; everyone is back to full access, accounts and subscriptions untouched.
