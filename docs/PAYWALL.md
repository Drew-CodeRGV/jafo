# jafo.live paywall: accounts, plans and billing

Code: `pi/web/billing.py` (accounts, plans, Stripe, Apple, sign-in wall), gates in `live.py`, `air.py`,
`cameras.py`, `app.py` (`/audio`), front end in `static/brief.js` + `static/paywall.js`, pages in
`templates/{pricing,account,account_login,account_password,email_login}.html`.
Admin: the **Users** tab at `jafo.live/admin#users` (code in `billing.py`, UI in `templates/admin_stations.html`).

## Rollout: three access modes (`JAFO_ACCESS` in the hub's `/home/ubuntu/jafo/.env`, then restart jafo-web)

| Phase | `JAFO_ACCESS` | What visitors get |
|---|---|---|
| 1. Logins (live since 2026-12-11) | `open` (default) | Everything open. "Sign in" in the Briefing header; accounts are optional. |
| 2. Feature blocking | `login` | Anonymous = Free tier (big stories, no audio/map). **Any signed-in account gets everything** (`JAFO_SIGNIN_LEVEL=2`; set 1 to keep Console/walls for granted Pro). Upsells say "Create a free account". |
| 3. Payments | `paid` | Free tier for everyone; Plus/Pro need Stripe, Apple, or a plan granted in the admin. |

`JAFO_PAYWALL=1` is the old spelling of `JAFO_ACCESS=paid`. Before phase 2, sign the wall TVs in (any account; cookie lasts 400 days).

## Plans

| | Free | Plus $6/mo | Pro $12/mo |
|---|---|---|---|
| Big stories (newsworthy.py, ~9% of incidents) | ✓ | ✓ | ✓ |
| Push alerts, weather | ✓ | ✓ | ✓ |
| Radio audio, every incident, story detail for all | | ✓ | ✓ |
| Map, Near me, cameras, radar, units, radio wire, replay | | ✓ | ✓ |
| Console (`/pro`) and walls (`/wall/*`) | | | ✓ |
| Share stories (share sheet, Instagram-ready video/card) | | | ✓ |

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
   `live.jafo.plus.monthly` ($5.99) and `live.jafo.pro.monthly` ($11.99), Server Notifications V2 URL
   `https://jafo.live/api/billing/apple/notifications`. Then set `JAFO_APPLE_BUNDLE_ID`, `JAFO_APPLE_APP_ID`,
   `JAFO_APPLE_ENV=Production`. Apple keeps 15% (Small Business Program) to 30%. US apps may also link out to
   web checkout instead of using in-app purchase; check current App Review rules before choosing.

## User administration (`/admin` → User manager)

Getting there: owners and admins see an **Admin** link and an Admin section in the Briefing menu (User manager,
Station requests, Stations; owners also Admins and the Operator console). Signing in to your JAFO account with
Google is enough: a verified owner/admin account opens `/admin` without the separate admin sign-in.

**Roles.** Owners = `JAFO_ADMIN_EMAILS` (hub .env). **Only an owner can make or remove an admin** (User manager →
Manage → Make admin, or the Admins tab; the API refuses everyone else). Roles and owner Pro only count for a
verified address (Google or an emailed link), so a password sign-up with someone else's email gets nothing, and
the real owner's first Google sign-in wipes that password and ends its sessions.

**Subscriber level** (what /account and the list show): Free, Plus or Pro from what the account pays for or was
given; owners are always Pro. In login mode a free account still *sees* everything, but its level stays Free.

Any admin can:
* search by email, name or note; filter Everyone / Seen this week / New this week / Paying / On trial / Granted / Turned off; export CSV
* **Set the subscriber level**: give Plus or Pro free for 1/3/6 months, 1/2/3 years, a custom number of months or
  years, or unlimited; Free takes the gift away. It stacks with anything they pay for (change or cancel a paid
  Stripe plan in Stripe).
* **Make a sign-in link** (24 h, lands on "choose a new password"; emailed instead once Resend is set up)
* **Sign out everywhere**, **Remove password**, **Turn off account** (signs them out, blocks sign-in), **Delete**
  (refused while a Stripe/App Store subscription is live: cancel it first)
* see sign-in method, email verified, Stripe/App Store state (link to the Stripe customer), and the admin history
Every action is in `user_admin_log` and the jafo-web journal (`user admin <who> <action> <email>`).
Sessions carry `users.session_ver`; bumping it (sign out everywhere, turn off, new password) ends old cookies.

## Station owners: memberships + 50% revenue share

Anyone running a JAFO station (a jafo.local Pi) gets, once their request is approved and the station is reporting
(active, checked in within `JAFO_STATION_FRESH_DAYS`, 30):
* **1 Pro + 2 Plus memberships** (`station_seats`; the Pro one starts on the owner). They hand them out on /account
  ("Memberships to give away"); the person signs in with that email and the plan shows up (`billing.tier` via
  `seat_level`). Off when the station goes quiet; back when it reports again.
* **50% of every subscription from their region** (`JAFO_STATION_REV_SHARE`, 0.5). The subscriber's region is
  where they subscribed from (`users.region_slug`, set at checkout from the region subdomain / `?region=` /
  the page they came from; also on the Stripe subscription metadata `jafo_region`). Each paid invoice
  (`invoice.paid` webhook) adds `revenue_share` rows: half the amount paid, split evenly among that region's live
  stations; JAFO owners and self-subscriptions excluded. Refunds (`charge.refunded`) reverse or shrink what's
  still owed. Owners see this month / owed / paid on /account.
* **Payouts**: /admin → Station owners shows memberships per station and what's owed per owner; send the money
  yourself (PayPal, Zelle, check) and click "Mark paid" (owner only). Stripe Connect could automate this later.
* Requests sent from a station (jafo.local's `/join` redirects to `jafo.live/join?from=jafo.local`) carry a
  "from a jafo.local station" badge; the perks still only start when the approved station actually reports.
* Apple (App Store) subscriptions don't feed the revenue share yet.
* `scripts/stripe_setup.py` subscribes the webhook to `invoice.paid` and `charge.refunded` too (re-run it).

## Sharing is Pro-only

`billing.can_share()`: subscriber level Pro (paid, granted, comp, owner), in every access mode (open/login don't
count). Gates `share.json` and rendering a new `card.png`/`card.mp4` (402 `need: pro, what: share` -> the Pro upsell);
cards already rendered, `og.png` and `/i/<id>` stay public so link previews of posts keep working. The hub's own
jobs are exempt: social_post.py calls `http://127.0.0.1:8080` with no proxy headers (nginx always adds
X-Forwarded-For, so this can't be spoofed from outside); so are the edge and node/admin tokens.

## Site access switch (owner)

User manager → **Site access**: Everything open / Free account required / Paid plans (needs Stripe). Owner-only;
stored in `site_settings.access`, overrides `JAFO_ACCESS`, takes effect within ~5 s on every worker.

## All content (unredacted), human-gated

Not a plan and never sold. The owner always has it; only the owner can grant it (User manager → Manage →
**All content**: pick Law enforcement / Medical / Fire-EMS / Press / Other and 6 months / 1 year / 2 years / no
end). The person's email must be verified (Google or a sign-in link). Granted people also get Pro-level access.
They switch it on themselves (switch in the /admin header, the Briefing menu, or /account); it lasts 12 h
(cookie `jafo_full`). With it on, `/api/live/incidents/<id>`, `/api/live/radio` and `/api/live/units/<id>` return
transcripts as spoken (masked words restored from `redact_json`), and a thin red line runs across the very
top of every page while it is on. Never on walls, share cards or anything cached. Every unredacted API request is logged
(`journalctl -u jafo-web | grep "full view"`); grants/revocations are in `user_admin_log`.

Station owners get the switch too, but only for their own region (while their station reports). On jafo.local
there are no accounts: the station operator's switch is in the Briefing menu (Station section) and the hub
returns unredacted text to that station's token only for its own region.

With all content on, every story the public sees moderated (sensitive/softened, or with a name, house number,
plate etc. masked in its radio traffic: incident `moderated` flag from `live._attach_list_extras` / detail) gets a
thick red outline on the Briefing cards, the map list and the Console queue + River. The rule lives in
`static/fullview.js`, so nobody else ever sees it.

## Upgrade / downgrade (subscribers, on /account)

Plan tiles Free / Plus / Pro with Upgrade / Downgrade buttons (`POST /api/billing/change {plan}`): Plus <-> Pro
switches the Stripe subscription in place (prorated); Free sets cancel-at-period-end (they keep the plan until then,
`users.cancel_at`), and picking a paid plan again undoes it; no subscription yet -> Checkout. Buttons stay disabled
("Paid plans open soon") until Stripe is configured; App Store subscribers are sent to iPhone Settings.

## Operations

* Check a user: `sqlite3 /var/jafo/jafo.db "SELECT email, plan, status, datetime(period_end,'unixepoch'), apple_plan, apple_status FROM users WHERE email='…'"`
* Comp someone: Users tab → Give a plan (or `JAFO_COMP_EMAILS` + restart for permanent ones).
* Webhook problems: `journalctl -u jafo-web | grep stripe`; Stripe Dashboard → Developers → Webhooks shows deliveries.
* Kill switch: `JAFO_ACCESS=open` + restart jafo-web; everyone is back to full access, accounts and subscriptions untouched.
