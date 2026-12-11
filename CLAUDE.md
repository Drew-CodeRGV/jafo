# Claude Code — jafo project context

> *Just Another F\*\*\*ing Observer* — Pi-based passive observer for the
> Lower Rio Grande Valley Regional Radio System (LRGVRRS).

When you start a new session in this repo, also read **HANDOFF.md** for the
full backstory and the rationale behind every weird-looking choice. This file
is the short, action-oriented summary.

---

## What this is

A 5-service pipeline running on a Raspberry Pi 5:

```
SDR(s) ──► trunk-recorder ──► processor ──► transcriber ──► enricher ──► web
                              (Silero VAD,    (Groq         (Claude        (Flask)
                               opus encode)    Whisper)      Haiku)
```

All five services are systemd units (`jafo-recorder`, `jafo-processor`,
`jafo-transcriber`, `jafo-enricher`, `jafo-web`). Single SQLite DB at
`~/jafo-data/jafo.db` with FTS5 search.

---

## Quick orientation

| Path | What lives here |
|---|---|
| `~/jafo/` | This repo (code) |
| `~/jafo-data/` | All runtime state (writable) |
| `~/jafo-data/recordings/` | Raw WAVs from trunk-recorder (transient) |
| `~/jafo-data/calls/YYYY-MM-DD/` | Filtered Opus archive (kept N days) |
| `~/jafo-data/jafo.db` | SQLite — calls, transcripts, incidents |
| `~/jafo-data/config/config.json` | Active trunk-recorder config |
| `~/jafo-data/config/talkgroups.csv` | Active talkgroups (RR export) |
| `~/jafo/.env` | API keys + node config (gitignored) |
| `~/jafo/config/profiles/*.json` | SDR profile templates (read-only source) |
| `~/jafo/pi/services/*.py` | The 4 Python services |
| `~/jafo/pi/web/` | Flask app + static frontend |

---

## Common tasks

### Bulletproof a fresh (or existing) Pi node — single command

```bash
sudo bash ~/jafo/scripts/harden-pi.sh           # disable bloat services
sudo bash ~/jafo/scripts/harden-pi.sh --purge   # also apt-purge GUI bloat
sudo bash ~/jafo/scripts/harden-pi.sh --dry-run # show what would change
```

Idempotent — re-run any time. Masks non-jafo services (lightdm,
bluetooth, cups, NFS, sdrplay, tar1090, cloud-init, man-db.timer, etc.),
moves the systemd journal off the SD onto the NVMe with rate-limiting +
500 MB cap, idle-classes the nightly maintenance timers (logrotate,
fstrim, dpkg-db-backup), applies sysctl tunings, reinstalls all
hardened jafo unit files, and verifies every jafo-* service is active.

### Restart services after editing code

```bash
sudo systemctl restart jafo-web              # web changes
sudo systemctl restart jafo-processor        # VAD/Opus changes
sudo systemctl restart jafo-transcriber      # Groq/Whisper changes
sudo systemctl restart jafo-enricher         # Claude prompt changes
sudo systemctl restart jafo-recorder         # config.json or talkgroups.csv changes
```

### Watch live activity

```bash
sudo journalctl -u jafo-recorder -f          # decoder + capture
sudo journalctl -u jafo-processor -f         # VAD filtering, opus encode
sudo journalctl -u jafo-transcriber -f       # transcripts as they arrive
sudo journalctl -u jafo-enricher -f          # Claude incident extraction
sudo journalctl -u jafo-web -f               # web requests
```

### Check pipeline health

```bash
~/jafo-data/venv-services/bin/python ~/jafo/pi/services/stats.py
```

### Inspect the DB

```bash
sqlite3 ~/jafo-data/jafo.db
.schema calls
SELECT id, talkgroup_tag, transcript FROM calls ORDER BY id DESC LIMIT 10;
```

The schema's primary key column is `id`, **not** `call_id`. The view layer
maps it to `id` in JSON responses too.

---

## Conventions and gotchas

### 1. Use the user-prefix venvs

The services run in dedicated venvs to keep their dependency graphs separate
from the system Python:

- `~/jafo-data/venv-services/` for processor/transcriber/enricher/stats
- `~/jafo-data/venv-web/` for the Flask web app

Always invoke Python via these venvs:

```bash
~/jafo-data/venv-services/bin/python ~/jafo/pi/services/stats.py
```

Don't `pip install` into the system Python — Bookworm rejects it without
`--break-system-packages` and that's a footgun.

### 2. trunk-recorder config rules

- **Sample rate must be a multiple of 24000.** Common valid values:
  `2,400,000` (RTL on control), `7,968,000` (HackRF voice), `9,984,000`
  (single-SDR HackRF wide). Setting an arbitrary rate like `2,000,000`
  fails with `OsmoSDR must have a sample rate that is a multiple of 24000`.
- **HackRF gain is three stages.** Use `gain` (RF amp, only `0` or `14`),
  `ifGain` (LNA, 0-40 step 8), `bbGain` (VGA, 0-62 step 2). Don't put `40`
  in the `gain` field — that crashes with "Requested Gain of 40 not supported".
- **Multiple control channels are listed for redundancy.** Pharr +
  McAllen sites in one array. trunk-recorder picks the strongest. Don't
  collapse to one frequency unless you know which site you can hear.

### 3. .env values must be quoted if they contain commas/spaces

```
JAFO_REGION="McAllen, Hidalgo County, Texas"   # right
JAFO_REGION=McAllen, Hidalgo County, Texas     # WRONG — bash sourcing fails
```

systemd's `EnvironmentFile=` parses this slightly differently from bash, but
quote anyway — both backends are happy with quoted values.

### 4. Audio files are Ogg-container Opus

Served as `audio/ogg` MIME, **not** `audio/opus`. The frontend uses
`<audio><source type="audio/ogg; codecs=opus"></audio>`. If you change the
encoder, keep `-f ogg` in the ffmpeg command — without explicit container,
some browsers truncate playback.

### 5. nginx and `/home/pi`

nginx runs as `www-data` and needs traverse permission on `/home/pi`:

```bash
chmod o+x /home/pi
chmod -R o+rX /home/pi/jafo/pi/web/static/
```

The installer does this automatically. If you ever see 403 on `/static/*`,
this is why.

### 6. Talkgroups CSV lives in two places

- `~/jafo/config/talkgroups-monitored.csv` — **starter** (committed to repo,
  ~25 example rows)
- `~/jafo-data/config/talkgroups.csv` — **active** (the real RR export, ~400
  rows, never commit)

The web app reads the active file at runtime to provide the Service/City
groupings. Updating it doesn't require a service restart for the sidebar — the
Flask endpoint re-reads on each call. Trunk-recorder DOES need a restart
to pick up new talkgroups.

### 7. Don't commit secrets

`.env` is `.gitignore`d. The `scripts/push-to-github.sh` script verifies
this before allowing a push.

### 8. Don't commit Pi-specific runtime state

Anything under `~/jafo-data/` is Pi-local. The repo only contains source.

---

## Frequencies of LRGVRRS sites (System ID 0x2B5, WACN 0xBEE00)

| Site | Control channels (MHz) |
|---|---|
| McAllen | 851.075, 851.3125, 852.9625 |
| Pharr | 851.0675, 851.3375 |
| La Joya | 852.6875, 853.950 |
| Brownsville | 851.9125, 852.9125, 853.9125 |
| Olmito | 854.8625, 856.7875 |
| San Manuel-Linn | 853.4625, 853.9875 |
| Raymondville | 852.0375, 853.5375 |
| Harlingen | 851.9875, 856.6375, 857.0875 |

Default profiles list McAllen + Pharr in one array. For other locations,
pick the closest 2-3 sites' control channels and put them in the profile's
`control_channels` array.

---

## Where to look for what

| Question | File |
|---|---|
| How does VAD filter calls? | `pi/services/processor.py` |
| How is Whisper called? | `pi/services/transcriber.py` |
| What prompt do we send Claude? | `pi/services/enricher.py` |
| What columns does a `call` have? | `pi/services/common.py` (SCHEMA) |
| How are talkgroups grouped in UI? | `pi/web/app.py` (`/api/talkgroup-groups`) |
| Why did we hit X bug? | `docs/TROUBLESHOOTING.md` |
| Why this SDR config? | `docs/SDR_PROFILES.md` |
| What was Drew thinking? | `HANDOFF.md` |

---

## When in doubt

- **Read HANDOFF.md** for context and history.
- **Look at the systemd unit** in `pi/systemd/*.service` to see how each
  service is invoked.
- **Run `stats.py`** to see if the pipeline is healthy before debugging.
- **Don't sudo install Python packages.** Use the venvs.
- **Don't reformat the talkgroups CSV.** Trunk-recorder is picky.
- **Ask Drew before pushing breaking changes.** This is a working capture
  station as of last commit; preserve that.

---

## Live map, incidents & units (enricher v2) — hub

The public front door of the hub is **`/live/<region>`** (`/` redirects there;
the old fleet view is `/fleet`). Views:

| URL | View | Files |
|---|---|---|
| `/live/<region>` | **Briefing** (front door; `?lens=near` = Near-me mode; `#i/<id>` opens a story) | `templates/live_brief.html`, `static/brief.{js,css}` |
| `/live/<region>/map` | full-screen map (the original /live) | `templates/live.html`, `static/live.{js,css}` |
| `/live/<region>/pro` | **Console** pro view, River timeline as a pane | `templates/pro.html`, `static/pro.{js,css}` |
| `/live/<region>/wall/<command\|newsroom\|grid\|pulse\|river>` | wall displays | `templates/wall_*.html` |
| `/live/<region>/v/<brief\|near\|console\|river>` | redirects to the above; `?proto=1` shows the original prototype | `templates/v_*.html` |

It is built on an incidents/units model:

| Piece | File |
|---|---|
| LLM prompt + schema, incident linking, unit state machine, geocoding, sweeper | `pi/services/incidents.py` |
| Enricher loop (v2 runs when `JAFO_LLM_BACKEND=anthropic`; `JAFO_ENRICH_V2=0` to disable) | `pi/services/enricher.py` (`run_v2_loop`) |
| Replay/backfill a window in order | `pi/services/backfill_incidents.py --hours N` |
| `/live` pages + `/api/live/*` (incidents, units, radio, codes, stats, replay, pulse, weather, report, presence) | `pi/web/live.py` |
| Wall displays `/live/<region>/wall/<command\|newsroom\|grid\|pulse>` | `pi/web/templates/wall_*.html`, `pi/web/static/wall_*.{js,css}` |
| Web push alerts + manifest + service worker (`/live/sw.js`) | `pi/web/push.py`, `pi/web/static/live-sw.js` |
| TxDOT cameras (catalog + snapshot proxy) | `pi/web/cameras.py` |
| Edge (jafo.local) /live + walls: same templates, `/api/live/*` proxied to the hub | `pi/web/live_edge.py` (app.py picks it when `JAFO_HUB_URL` is set) |

Gotchas:
- **Haiku 5.5 thinks by default** and thinking counts toward `max_tokens`. Keep
  `output_config.effort="low"`, a generous `max_tokens`, structured outputs
  (`output_config.format`), and read content blocks by `type`.
- Incident locations are **block-level by design**; the house number is never
  stored on `incidents`. Transcripts shown publicly go through the model's
  `redact` list *and* `_redact_pii`.
- `JAFO_PUBLIC_AUDIO=1` (hub .env) lets anyone play v2-enriched calls. Audio
  itself is not bleeped.
- Talkgroup city context comes from `DATA_DIR/config/talkgroups-<slug>.csv`
  on the hub (`talkgroups-rgv.csv`, `talkgroups-austin.csv`).
- Region → TxDOT district: `rgv→PHR`, `austin→AUS` (`JAFO_TXDOT_DISTRICTS`).
- Wall displays soften sensitive incidents (self-harm, mental health, death,
  sexual assault, child abuse) for any request whose Referer is a `/wall/` page
  or that passes `?safe=1`; `/live` keeps full detail. Open a wall with
  `?sensitive=show` (or set `JAFO_WALL_SENSITIVE=show` hub-wide) to get full
  detail with a "Sensitive" tag instead; `?sensitive=soften` forces softening.
- The Pi's app.py is diverged (ACARS): it got live_edge registered by an
  appended block (backup `app.py.bak-live-*`), not a wholesale copy.
- **RTL time-share (Pi):** `jafo-sdr-timeshare` shares the RTL between ADS-B
  and ACARS (`JAFO_TIMESHARE=45:10`, `JAFO_TIMESHARE_SMART=1` in the Pi .env).
  Any manual `scripts/sdr-mode.sh adsb|acars|voice|noaa` pauses it (writes
  `jafo-data/config/timeshare.pause`); `sdr-mode.sh auto` resumes. Decoded
  ACARS reaches the hub via `jafo-acars-upload` → `/api/ingest/acars`.
- Shared APIs added for the redesign: incident list items carry `last_line` +
  `unit_list`; incident detail has `status_history` (derived from unit_events);
  `/api/live/places?q=` (towns/blocks JAFO has heard, then Nominatim bounded to
  the region bbox, never house numbers); `/api/live/air/history` (`?hex=` one
  track, or `?since=&until=` all aircraft) backed by the `air_positions` table,
  sampled every 15 s from `/api/live/air` polls, kept `JAFO_AIR_HISTORY_HOURS`
  (48).
- The ADS-B cloud feed falls back adsb.lol → adsb.fi → airplanes.live
  (adsb.lol returns 429 at times). The time-share does not skip ACARS when the
  hub has no community feed (an empty sky may just be the Pi antenna).
- Push VAPID key: `DATA_DIR/config/vapid_private.pem` (never commit).
- **Aircraft side profiles:** `static/acprofile.js` draws original parametric
  SVG profiles by type family in operator colours (`acProfileCard(a)`), used by
  the map detail, Console aircraft pane and Briefing map card. Add a type to
  `TYPES`/`FAMILY`, an airline to `AIRLINES` (colours only, no logos).
  Licensed stock illustrations go in `static/ac-art/` + `manifest.json`
  (`"UAL_A319": "file.webp"` or `"A319": …`); the folder is gitignored except
  its README. Norebbo-style stock art needs a licence covering web/app display.
- **ACARS in plain English:** `pi/web/acars_human.py` `humanize()` decodes the
  formats heard here (OOOI, position reports, ramp/weather/ATIS/landing-data
  requests, ETAs, faults, free text); `air._acars` hides noise (pings, link
  tests, machine data), scrubs crew names, and adds `human:{tag,text}` to each
  message. Frontends render it via `window.acarsHuman(m)` with raw text in a
  `<details>`. Add new airline formats in `_humanize` and test with real rows
  from `acars_messages`.
- **Radios (Pi) — full write-up in `docs/RADIOS.md`.** Airspy = P25 only (analog conventional
  channels on its 10 MS/s source cost ~20-45% of a core EACH and overheated the Pi on 2026-11-30 —
  don't add them there). HackRF = `jafo-recorder-hop` (`pi/services/sdr_hop.py`, `config/hop-bands.json`),
  a second trunk-recorder that owns only the HackRF and hops bands: `misd` (McAllen ISD PD
  856.0375/857.2125, 2.4 MS/s, TGs 908571-2; home Mon-Fri 06:30-18:00 via `home_schedule`), `rail`
  (160.98 MHz, TGs 90161-6; home otherwise), `uhf` (462.98 MHz: GMRS/FRS 904001-22 + UHF business
  905001+, MED 463.000-463.1875 excluded). Stays while recordings are written, moves on when quiet,
  heat guard (`JAFO_HOP_HOT_STAY` 80 C / `JAFO_HOP_HOT_HOME` 83 C). Needs `kernel.shmmni=32768`.
  GMRS/business calls are public on jafo.live by Drew's choice. RTL = ADS-B/ACARS time-share.
  Conventional TGs use 90xxx+ (low numbers collide). `scripts/add-rail-rtl.sh` = unused alternative.
  **CB** is a 4th hop band (`kind: "am"`) run by RTLSDR-Airband (trunk-recorder can't do AM): MP3 per
  transmission -> AM adapter thread in sdr_hop -> WAV+JSON for the processor (TGs 927001-40). Live mix ->
  Pi icecast :8001/cb.mp3; hub `/api/live/cb` (activity), admin `/api/live/cb/listen` (holds the HackRF on
  CB via the hopper's control API :8755, `JAFO_HOP_SECRET`) and `/api/live/cb/stream` (proxy). Console
  CB chip (key c). Channels named `Private · …` (CB, GMRS, business) skip the LLM and never make incidents.
- **Weather radar (all maps):** hub-only `pi/services/radar_cache.py` (`jafo-radar.timer`, every
  5 min, units in `pi/systemd/`, install on the hub only) saves one 1024² web-mercator PNG per region
  per 5-min NEXRAD scan from IEM's time-enabled WMS (`n0q-t.cgi`, layer `nexrad-n0q-wmst`) into
  `DATA_DIR/radar/<region>/<YYYYmmddHHMM>.png` + `meta.json` (bounds, ~400 km box), keeps
  `JAFO_RADAR_HOURS` (24), backfills gaps, prunes the rest (~15–40 MB per region).
  `/api/live/radar?region=&hours=1|2|4|12|24` returns sampled frames (5/5/10/20/30 min apart) with
  absolute `JAFO_PUBLIC_URL` image URLs (`/api/live/radar/<slug>/<stamp>.png`, immutable), so edges
  proxy only the JSON and browsers pull images from the hub. `static/radar.js` (`JafoRadar(map, opts)`)
  draws them as image overlays with play/pause, 1–24 h buttons, scrubber and legend. Used by Console
  (Radar layer, `Shift+R`), full map (Radar toggle), Briefing map sheet + Near-me map (Radar button,
  `jafo.radar.on` shared), and walls via `?radar=1` (or `?radar=4` etc., mini label).
- **Installable app (PWA):** manifest `/live/manifest.webmanifest?region=` (push.py: icons
  `static/pwa-{192,512,maskable-512}.png`, `apple-touch-icon.png`, shortcuts), SW `/live/sw.js`
  (push + offline page for navigations only, no caching). `static/pwa-install.js` (on Briefing, map,
  Console, About, build) pops an install sheet on phones 6 s in, once per 14 days: Chrome's real
  prompt on Android, Share → Add to Home Screen steps on iOS, "open in browser" in Instagram/FB
  in-app browsers. `[data-install-app]` links / `window.jafoInstall()` open it on demand. Needs
  HTTPS, so it never shows on jafo.local.
- **Operator console `/ops` (hub, OWNER ONLY):** `pi/web/ops.py` + `templates/ops.html`. Unredacted raw
  transcripts with FTS5 search (`calls_fts`, highlight, phrases/OR/prefix*), date/channel/service filters,
  CSV export (5,000 rows), full incidents (people, vehicles, coordinates, every call, unit timeline), unit
  histories, ACARS search. Gate: signed in with Google as a `JAFO_ADMIN_EMAILS` owner; other admins and
  the admin token get 403. Every request is logged to the jafo-web journal (`ops access <email> <path>`).
  no-store + noindex. Built for Drew's law-enforcement demo; never expose it more widely.
- **Newsroom wall = news only.** `static/newsworthy.js` (`jafoNews(it)` -> `{score, news, why}`) keeps the
  newsroom wall to stories a TV station/paper would cover: serious crimes, working fires, major/fatal
  crashes, pursuits, hazmat/gas leaks/spills, closures, water rescues. Routine EMS (falls, chest pain,
  lift assists), alarms, traffic stops and softened sensitive incidents are dropped; medical only counts
  when its title says shooting/stabbing/MCI/drowning/crash etc. The wire shows police/fire/sheriff
  channels only (no transit, public works, airport, private radio). `?all=1` restores everything. Tune the
  regexes against real rows (`/api/live/incidents?window=7d`), about 5-10% of incidents should pass.
- **Incident share cards (hub):** `pi/web/sharecard.py` + `static/sharecard.js`. Any `[data-sharecard="<id>"]`
  button (Briefing Share, map detail, Console) opens a sheet with a 1080x1920 video made for Instagram
  Stories/Reels: incident card + up to 60 s of its radio traffic (chronological calls with words), each
  call captioned, waveform + progress bar, footer short link `jafo.live/i/<id>` (OG preview page that
  redirects to `/live/<region>#i/<id>`). Phones get the native share sheet (file), desktop downloads.
  Endpoints `/api/live/incidents/<id>/{share.json,card.png,og.png,card.mp4}`; cached in
  `DATA_DIR/share-cache/incidents/<id>/<stamp>.*` (stamp changes when the incident does; bump `VERSION`
  after layout changes). A render costs ~45 s CPU: one at a time, niced, capped at
  `JAFO_SHARE_RENDERS_PER_HOUR` (40) / `_PER_IP_HOUR` (8); owners exempt. Sensitive incidents get a
  softened card with no audio/transcript. Fonts (OFL Bricolage Grotesque + Public Sans) in `pi/web/fonts/`.
- **Auto-post top story (hub):** `pi/services/social_post.py` via `jafo-social.timer` (every 3 h at :07 Central).
  Picks the highest-scoring incident of the last `JAFO_SOCIAL_WINDOW` (3h) using a Python port of
  `newsworthy.js` (keep in sync), skips sensitive/never-news/already-posted (`DATA_DIR/social/posted.json`),
  renders its share-card mp4 and publishes it as an Instagram Reel (Graph API, creds in `/var/jafo/.env.instagram`).
  Nothing newsworthy -> no post. `--dry-run` / `JAFO_SOCIAL_DRY_RUN=1` to test; logs in `journalctl -u jafo-social`.
  **Spoken lead-in** (`pi/services/social_voice.py`): Claude Haiku picks one of 16 hook styles (`HOOKS`, open-loop
  "first 3 seconds" patterns, avoids the last 4 used) and writes the hook + spoken headline, a rotating
  sting (`JAFO_SOCIAL_STINGS`, "a|b|c") closes it; Drew's ElevenLabs clone (`ELEVENLABS_API_KEY`,
  `JAFO_ELEVEN_VOICE`="Drew Too") reads them; intro = hook screen, then the card with an "up next" panel, joined
  in front of the card mp4 and served from `/m/` (otter output dir). No ElevenLabs key -> plain card.
  `JAFO_SOCIAL_VOICE=piper` = stand-in voice for previews, never posts. Script + video saved in posted.json.
  **Breaking alerts:** `jafo-breaking.timer` (every 5 min, `social_post.py --breaking`, shares a flock with
  jafo-social). Live incidents only (radio in last 30 min); regex shortlist (highway + closed, area closures,
  evacuations, hazmat, MCI, multi-alarm...) -> strict Haiku judge (`judge_breaking`, cached per incident) ->
  post at once with a red BREAKING NEWS banner + impact line, "Breaking news in <town>: ..." hook. Caps
  `JAFO_BREAKING_MAX_PER_DAY` (4), `JAFO_BREAKING_GAP_MIN` (30). `JAFO_BREAKING_DRY_RUN=1` holds them;
  `--sample-breaking <id>` renders one as if live.
- **Paywall + accounts (hub):** `pi/web/billing.py` (+ `templates/{pricing,account,account_login,email_login}.html`,
  `static/{account.css,paywall.js}`). `JAFO_ACCESS` = `open` (default, everything open, accounts optional; `level()` always 2) | `login` (anonymous =
  Free tier, any signed-in account = `JAFO_SIGNIN_LEVEL`, default 2) | `paid` (`JAFO_PAYWALL=1` = old spelling).
  Admin **Users** tab (`/admin#users`, `/api/admin/users*`): grant plan (`comp_plan/comp_until`), turn off, sign out
  everywhere (`session_ver` in the cookie), sign-in link, delete; logged to `user_admin_log`.
  Roles: owners (`JAFO_ADMIN_EMAILS`) and admins (`admin_users`); only owners add/remove admins. A verified account
  session of an owner/admin passes `A._admin_ok` (`_account_admin_email`), so the Briefing's Admin menu needs no
  second sign-in. `billing.tier(u)` = subscriber level (shown on /account + User manager), separate from access
  level; owner/comp perks need `email_verified`. Self-serve plan change: `/api/billing/change`.
  **All content (unredacted)** is human-gated, not a plan: `billing.full_allowed/full_view` (owner, or
  `users.full_access` granted by an owner with a reason) + the viewer's `jafo_full` cookie. `live._full()` passes
  `full=True` into `_call_public` only from incident detail / radio / unit detail; never walls, share cards or
  caches (the pulse cache key includes it). **Site access switch**: `site_settings.access` (owner, /admin) overrides
  `JAFO_ACCESS`; `billing._load_access()` refreshes the module globals each request. **Sharing is Pro-only** (`billing.can_share`,
  subscriber level, any mode): `sharecard._need_pro_to_share()` on share.json and on rendering a new card; the hub's
  social_post.py is exempt as a direct 127.0.0.1 call without proxy headers. All-content indicator = thin red line at
  the top (`static/fullview.js`). **Station owners** (node `owner_email`, node active + seen within 30 days): 1 Pro + 2 Plus
  memberships (`station_seats`, assigned on /account, counted in `tier()`), and 50% of local subscriptions
  (`revenue_share` from `invoice.paid`, region = `users.region_slug`); /admin → Station owners = payouts. Prices: Plus $6,
  Pro $12 (`scripts/stripe_setup.py` replaces a price whose amount changed).
  Levels: 0 Free (Briefing limited to `newsworthy.py` stories, no audio/map; push alerts free), 1 Plus $6/mo
  (audio, every incident, map/Near me/cameras/radar/units/radio wire/replay), 2 Pro $12/mo (Console + walls).
  Always Pro: owners/admins, the edge, node-token requests (`live_edge.py` sends `JAFO_NODE_TOKEN`), `JAFO_COMP_EMAILS`.
  Gates: `B.page_gate(n)` on pages (redirect to /pricing), `B.need(n)` on APIs (402 JSON), `/api/live/incidents`
  filters free viewers and returns `locked`; `/audio/*` needs Plus. Sign-in: Google reuses the admin OAuth client
  and its `/admin/auth/google/callback` (mode "user" in the oauth cookie), or email + password (forgot-password
  links via Resend, `JAFO_RESEND_API_KEY`, `JAFO_MAIL_FROM`); `JAFO_LOGIN_REQUIRED=1` puts the free tier behind
  sign-in too. Apple App Store subscriptions (StoreKit 2 JWS + Server Notifications V2, `JAFO_APPLE_*`) are
  server-ready for a future iOS app. Runbook and Drew's next steps: `docs/PAYWALL.md`. Stripe: `scripts/stripe_setup.py <key>` creates prices, webhook
  (`/api/billing/webhook`) and portal and prints the env lines (`JAFO_STRIPE_*`); `JAFO_TRIAL_DAYS` (7, once per
  account). The webhook is the source of truth (`users.plan/status/period_end`, 3-day grace).
  `pi/web/newsworthy.py` is the Python port of `newsworthy.js` shared with social_post.py.
- **Groq cost controls (transcriber):** Groq bills each request as >= 10 s. `JAFO_TRANSCRIBE_SKIP_TAGS` (Pi) leaves
  talkgroups with those RR Tags untranscribed (uploaded after 90 s); `JAFO_TRANSCRIBE_LOCAL_TAGS` (hub) runs them
  through local faster-whisper (`JAFO_LOCAL_WHISPER_MODEL=base`, niced thread). Both set to
  "Transportation,Public Works,Utilities,Schools". The Whisper prompt is proper nouns only (the old "Common terms:"
  list was echoed into ~13% of transcripts). `JAFO_GROQ_BATCH_MAX>1` stitches same-talkgroup calls into one request
  (off: the first clip of a batch sometimes came back garbled). The hub's news upgrade marks empty results done
  (it used to re-send them forever, ~2,900 requests/day).
- The Pi's jafo-web caches templates: restart it after deploying template changes.
- **jafo.local has no accounts.** The edge never shows sign-in, plans or upsells (templates key them off `plan`,
  which the edge doesn't pass). Its operator's **redacted/unredacted switch** is in the Briefing menu ("Station"):
  `live_edge.py` stores it in `DATA_DIR/config/edge_settings.json`, answers `/api/me` + `/api/account/full`
  locally, and adds `X-Jafo-Full: 1` to its node-token proxy requests; the hub honours that only for the
  station's own region (`billing._node_full_scope`). Station owners on jafo.live get the same, scoped to their
  region (`billing.full_scope`). **Keeping the Pi in sync:** everything under pi/services, pi/web (except the
  diverged `app.py`), scripts, pi/systemd and config should match the repo; hub-only files (billing, home,
  regionhost, ops, live, push, sharecard, social_*, radar_cache, account/pricing templates...) are simply absent on
  the Pi. Compare with md5sum before copying; back up to `~/jafo-data/backup-*` first.
- **Listener map:** clicking "N watching" opens `static/listeners.js`, fed by
  `/api/live/presence/map` (per-city counts, last 75 s). Cities come from
  `pi/web/geoip.py` using the DB-IP City Lite mmdb at `DATA_DIR/geo/` (hub only,
  refreshed monthly, needs `maxminddb` in venv-web). IPs are never stored —
  only the city name and centroid on the `presence` row.
- **Build guide:** `/live/<region>/build` (`templates/build.html`) walks a newcomer
  through parts, wiring, antenna placement, Pi Imager, SSH, `bootstrap.sh`, their
  own keys (`scripts/setup-keys.sh` writes `.env` + `radioreference.json`, chmod 600)
  and `relocate.py`. relocate.py runs standalone without `JAFO_PROVISION_TOKEN`
  (configures the radio locally, keeps the owner's own node token). The installer
  detects the Airspy (1d50:60a1) → `airspy-only` profile, RTL left for ADS-B.
  `bootstrap.sh` clones **main**, so the guide only matches once this branch merges.
- **Station requests + admin:** `/join` (national; `/live/<region>/join` redirects; edges redirect to the hub) (`templates/join.html`) posts to
  `/api/live/join` → `station_requests` table (town-level lat/lng, honeypot, 5/h/IP).
  `fleet_admin.py` (hub only) adds `/admin/login` (Google sign-in for
  `JAFO_ADMIN_EMAILS` owners + `admin_users` table, or the admin token),
  `/admin` (old fleet overview moved to `/admin/fleet`; Requests → approve creates region/node + one-time token and a
  ready-to-send email; Stations → rotate/disable; Admins → add/remove). Google needs
  `JAFO_GOOGLE_CLIENT_ID/SECRET` in the hub .env and the redirect URI
  `https://jafo.live/admin/auth/google/callback` on the OAuth client. Signing in sets
  the existing `jafo_admin` cookie, so every older admin endpoint works too.
  Runbook: `docs/STATIONS_ADMIN.md`.
- **Region subdomains (hub, LIVE since 2026-12-11: rgv.jafo.live, austin.jafo.live; redirect not on yet):** `pi/web/regionhost.py` (WSGI middleware wrapped in app.py). Off until
  `JAFO_REGION_DOMAIN=jafo.live`. Then `<slug>.jafo.live` serves that region: `/`, `/map`, `/pro`, `/about`,
  `/build`, `/join`, `/wall[/<name>]`, `/v/<name>` are rewritten to `/live/<slug>/...`; `/live/<slug>/...` still works
  (installed PWAs + the service worker, scope `/live/`); `/api/live/*` without `?region=` defaults to the host's region
  (`live._region` reads `environ["jafo.region"]`); `/admin`, `/ops`, `/fleet` bounce to the apex. The `jafo_user` and
  `jafo_oauth` cookies get `Domain=jafo.live` so one sign-in covers every region (Google callback stays on the apex;
  `next` may be an absolute `https://<region>.jafo.live/...`). `JAFO_REGION_REDIRECT=1` sends `jafo.live/`, `/live`,
  `/live/<slug>/...` pages (not `?source=pwa`) and `/i/<id>` to the subdomain (302). DNS is GoDaddy: wildcard
  `*` A -> 52.206.80.232; certs via `sudo bash scripts/region-domains.sh` (adds names to nginx + `certbot --expand`,
  HTTP-01; re-run per new region). Edges (jafo.local) never set it.
- **jafo.live front page (hub):** `pi/web/home.py` + `templates/home.html`, served by `app.index()` on the hub
  (`JAFO_LANDING=live` restores the old redirect). Hero = Leaflet map of the regions + one card per region (live /
  station off the air from `nodes.last_seen_at`, calls last hour, incidents today, top story via `newsworthy.py`,
  GeoIP "Near you"), links to `<slug>.jafo.live`. Below: what it is, screenshots (`static/landing/*.webp`, captured
  from the live site with a `/wall/` Referer so sensitive calls are softened; re-shoot when the UI changes), how it
  works, privacy/legal, join/build CTA. JSON: `/api/live/regions` (`/api/regions` is the older fleet API).
