# Station requests & admin (jafo.live)

How a new station gets onto jafo.live, and how admins manage stations, tokens and other admins.

## URLs

| URL | Who | What |
|---|---|---|
| `https://jafo.live/join` | Public | Station request form (any US town) |
| `https://jafo.live/live/<region>/build` | Public | Build guide (parts, wiring, Pi setup, own keys) |
| `https://jafo.live/admin` | Admins | Requests · Stations · Admins (signed out → `/admin/login`) |
| `https://jafo.live/admin/login` | Admins | Sign in with Google, or with the admin token |
| `https://jafo.live/admin/logout` | Admins | Sign out |
| `https://jafo.live/admin/fleet` | Admins | Older fleet overview (nodes, regions, call counts) |

Old addresses redirect: `/live/<region>/join` → `/join`, `/admin/stations` → `/admin`.
On a Pi (edge), `jafo.local/join` redirects to the hub's `/join`.

## The flow

1. **Builder** follows the build guide, then runs `bash ~/jafo/scripts/setup-keys.sh` on the Pi (their own Groq / Anthropic / RadioReference keys) and `python3 ~/jafo/pi/tools/relocate.py`. The station works on its own at `http://jafo.local`.
2. **Builder** fills in `jafo.live/join`: name, email, town (or "Use my location", which reverse-geocodes to town level), radios, radio system, message, and ticks the legal box.
3. **Admin** opens `jafo.live/admin` → **Requests**. A new request shows a count badge (there's no email or push alert yet).
4. **Approve**: choose an existing region or create one (name and slug prefilled from the town), set the station slug (prefilled `jafo-<town>-01`) and display name. This creates the region if needed and the node, and issues a **node token**. **The token is shown once.** Copy it, or use the ready-to-send email or the mailto link. jafo.live doesn't send email itself.
5. **Builder** runs `bash ~/jafo/scripts/setup-keys.sh` again and pastes the token. That sets `JAFO_NODE_TOKEN`, `JAFO_HUB_URL` and `JAFO_NODE_SLUG`, then installs and enables `jafo-uploader`. Calls start arriving, and the region gets its Briefing, map and alerts.

**Decline** marks a request declined. It stays in the list, filtered out of pending.

## Stations tab

- **New token**: rotates the token (lost or leaked). The old token stops working immediately, and the new one is shown once.
- **Disable / Enable**: a disabled node gets `403 node disabled` on every ingest endpoint. Nothing is deleted.

## Admins tab

- **Owners** are listed in `JAFO_ADMIN_EMAILS` (hub `.env`, comma-separated). They can always sign in and can't be removed from the page.
- Other admins are added or removed here (the `admin_users` table). They sign in with that Google account.

## Configuration (hub `~/jafo/.env`, never committed)

```
JAFO_ADMIN_TOKEN=...              # fallback sign-in (?token= / Bearer); also derives the cookie secret
JAFO_ADMIN_EMAILS=owner@example.com
JAFO_GOOGLE_CLIENT_ID=...apps.googleusercontent.com
JAFO_GOOGLE_CLIENT_SECRET=...
JAFO_PUBLIC_URL=https://jafo.live   # optional, default shown
JAFO_SECRET_KEY=...                 # optional, otherwise derived from JAFO_ADMIN_TOKEN
```

After a change: `sudo systemctl restart jafo-web`.

**Google OAuth client** (Google Cloud Console → APIs & Services → Credentials): type *Web application*, authorised redirect URI `https://jafo.live/admin/auth/google/callback`. If the consent screen is in *Testing*, add each admin as a test user, or publish the app (scopes are only openid/email/profile, so no Google review is needed). Set up 2026-11-28.

## How it works (code)

| Piece | File |
|---|---|
| Routes, tables, Google OIDC, admin APIs | `pi/web/fleet_admin.py` (hub only; registered in `app.py`) |
| `/join` page (hub) | `pi/web/live.py` `join_page` → `templates/join.html` |
| Edge redirect | `pi/web/live_edge.py` `live_join` |
| Admin UI | `templates/admin_stations.html`, `templates/admin_login.html` |
| Admin gate | `app._admin_ok`: admin token or the `jafo_admin` cookie (Google sign-in sets it too) |

- **Tables:** `station_requests` holds the requests (lat/lng rounded to 0.01, about town level). Repeat submissions from the same email update the pending row. `admin_users` holds the added admins. Node tokens are stored only as sha256 in `nodes.token_hash`.
- **Abuse limits on `/api/live/join` and `/api/live/reverse`:** a honeypot field (`website`) and 5 requests per hour per IP. Reverse lookups go to Nominatim and are serialised to 1 per second.
- **Google sign-in security:** state and nonce travel in a signed, time-limited cookie. The `id_token` comes straight from Google's token endpoint over TLS, and its aud, iss, exp, nonce and `email_verified` are all checked.

## Not built yet

- Emailing the token automatically (no mail service on the hub).
- A notification when a new request arrives (a push alert to admins would be the easy add).
