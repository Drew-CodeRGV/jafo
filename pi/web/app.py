"""
jafo-web — Flask app exposing the SQLite database as a JSON API + the SPA.

Endpoints:
  GET  /                       → HTML SPA
  GET  /api/health             → liveness
  GET  /api/stats              → pipeline counters
  GET  /api/calls              → paginated calls list with filters
  GET  /api/calls/<id>         → single call detail
  GET  /api/talkgroups         → distinct talkgroup tags with counts (+ tag/category if CSV available)
  GET  /api/talkgroup-groups   → talkgroups grouped by service-type or city
  GET  /api/incident-types     → distinct incident types with counts
  GET  /api/search?q=...       → FTS over transcripts/summaries
  GET  /audio/<path>           → range-supported Opus streaming with proper MIME

Designed to be served behind nginx as the upstream.
"""

from __future__ import annotations

import csv
import datetime
import fcntl
import hashlib
import json
import math
import os
import random
import re
import secrets
import sqlite3
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

from flask import (Flask, abort, has_request_context, jsonify, redirect,
                   render_template, request, send_file)

sys.path.insert(0, str(Path(__file__).parent.parent / "services"))
from common import (
    ANTHROPIC_API_KEY, CALLS_DIR, DATA_DIR, DB_PATH, db_connect, NODE_NAME, REGION,
)
import osint  # edge/sandbox-only OSINT exposure demo (gated; see _osint_viewer)

app = Flask(__name__, static_folder="static", template_folder="templates")
# Pick up template edits without a restart (cheap stat per render).
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.jinja_env.auto_reload = True
# Public audio on the hub (JAFO_PUBLIC_AUDIO=1): calls that have been through
# the v2 enricher may be played by anyone, like a public scanner feed.
PUBLIC_AUDIO = os.environ.get("JAFO_PUBLIC_AUDIO", "").strip().lower() in ("1", "true", "yes")

# -----------------------------------------------------------------------------
# Static-asset cache busting.
# Browsers (especially mobile) hold onto /static/style.css and /static/app.js
# aggressively; there's no reliable hard-reload on iOS/Android Safari. Append
# ?v=<mtime> so any change to the file changes the URL and forces a fresh
# download. Computed once at boot, refreshed only on file mtime change.
# -----------------------------------------------------------------------------
_STATIC_VERSION_CACHE: dict[str, str] = {}

def _static_version(filename: str) -> str:
    static_dir = Path(__file__).parent / "static"
    p = static_dir / filename
    try:
        m = int(p.stat().st_mtime)
    except OSError:
        m = int(time.time())
    return str(m)

@app.context_processor
def _inject_static_helper():
    def static_v(filename: str) -> str:
        if filename not in _STATIC_VERSION_CACHE:
            _STATIC_VERSION_CACHE[filename] = _static_version(filename)
        else:
            # Always re-stat so live edits during dev/restart bust correctly.
            _STATIC_VERSION_CACHE[filename] = _static_version(filename)
        return f"/static/{filename}?v={_STATIC_VERSION_CACHE[filename]}"
    return dict(static_v=static_v)


@app.after_request
def _add_no_cache_for_html(resp):
    """HTML pages must not be cached — they reference versioned static URLs,
    so a stale HTML would point at a stale version. Static files keep their
    long cache lifetime; only the document itself becomes uncacheable."""
    ctype = resp.headers.get("Content-Type", "")
    if ctype.startswith("text/html"):
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
    return resp


@app.after_request
def _manage_admin_cookie(resp):
    """Admin login/logout via cookie so audio plays on the main page.

    - Any request presenting a valid ?token= (or Bearer) sets the login cookie,
      so subsequent same-origin requests (the /audio/* stream, /api/calls) are
      authorized automatically — the admin visits jafo.live/?token=… ONCE.
    - ?logout=1 clears it.
    The cookie is Secure over https (jafo.live) and derived from the token, not
    the token itself. No-op when no admin token is configured."""
    if not _ADMIN_COOKIE_VALUE or not has_request_context():
        return resp
    try:
        if request.args.get("logout"):
            resp.delete_cookie(_ADMIN_COOKIE_NAME, samesite="Lax")
        elif _admin_token_in_request(request) and not _admin_cookie_ok(request):
            secure = (request.is_secure or
                      request.headers.get("X-Forwarded-Proto", "") == "https")
            resp.set_cookie(_ADMIN_COOKIE_NAME, _ADMIN_COOKIE_VALUE,
                            max_age=_ADMIN_COOKIE_MAX_AGE, httponly=True,
                            secure=secure, samesite="Lax")
    except RuntimeError:
        pass  # outside a request context (shouldn't happen in after_request)
    return resp

# -----------------------------------------------------------------------------
# Rio Grande Valley city/area coordinates for the live map.
#
# Used to plot calls when no per-call lat/lng exists. The lookup is fuzzy:
# (1) exact match on the Category column from the talkgroups CSV,
# (2) substring match on any city key,
# (3) fall back to the RGV centroid so unknowns still appear (just clustered).
# -----------------------------------------------------------------------------
RGV_CENTER = (26.20, -98.00)
RGV_BOUNDS = ((25.80, -98.90), (26.55, -97.10))  # SW, NE

CITY_COORDS: dict[str, tuple[float, float]] = {
    "mcallen":           (26.2034, -98.2300),
    "pharr":             (26.1948, -98.1836),
    "edinburg":          (26.3017, -98.1633),
    "mission":           (26.2159, -98.3253),
    "hidalgo":           (26.0993, -98.2618),
    "weslaco":           (26.1595, -97.9908),
    "mercedes":          (26.1503, -97.9119),
    "donna":             (26.1670, -98.0530),
    "elsa":              (26.2940, -97.9842),
    "san juan":          (26.1893, -98.1547),
    "alamo":             (26.1828, -98.1167),
    "la joya":           (26.2503, -98.4856),
    "sullivan city":     (26.2745, -98.5697),
    "penitas":           (26.2370, -98.4506),
    "palmview":          (26.2398, -98.3689),
    "brownsville":       (25.9018, -97.4975),
    "harlingen":         (26.1906, -97.6961),
    "san benito":        (26.1325, -97.6311),
    "olmito":            (26.0270, -97.5408),
    "raymondville":      (26.4798, -97.7780),
    "rio grande city":   (26.3793, -98.8203),
    "roma":              (26.4076, -99.0145),
    "los fresnos":       (26.0712, -97.4769),
    "port isabel":       (26.0729, -97.2086),
    "south padre":       (26.1106, -97.1681),
    "hidalgo county":    (26.40, -98.18),
    "cameron county":    (26.15, -97.50),
    "willacy county":    (26.50, -97.80),
    "starr county":      (26.55, -98.75),
    "schools":           RGV_CENTER,  # bucketed; resolved to specific city via override
}


def lookup_city_coord(city_text: str) -> tuple[tuple[float, float], str]:
    """Return ((lat, lng), matched_key). Falls back to RGV center."""
    if not city_text:
        return RGV_CENTER, ""
    key = city_text.strip().lower()
    if key in CITY_COORDS:
        return CITY_COORDS[key], key
    for city_key in CITY_COORDS:
        if city_key in key:
            return CITY_COORDS[city_key], city_key
    return RGV_CENTER, ""


# -----------------------------------------------------------------------------
# Talkgroup overrides: editable layer on top of the read-only RR CSV.
#
# CSV stays untouched (so refreshes from RadioReference don't blow away edits).
# Overrides are merged at API time and win on conflict.
# -----------------------------------------------------------------------------
OVERRIDES_DDL = """
CREATE TABLE IF NOT EXISTS talkgroup_overrides (
    talkgroup     INTEGER PRIMARY KEY,
    display_name  TEXT,
    city          TEXT,
    service_type  TEXT,
    icon          TEXT,
    logo_url      TEXT,
    link_url      TEXT,
    lat           REAL,
    lng           REAL,
    notes         TEXT,
    updated_at    INTEGER
);
"""


def ensure_overrides_table() -> None:
    conn = get_db()
    conn.executescript(OVERRIDES_DDL)
    # Idempotent column adds for older installs
    for col in ("icon TEXT", "logo_url TEXT", "link_url TEXT"):
        try:
            conn.execute(f"ALTER TABLE talkgroup_overrides ADD COLUMN {col}")
        except sqlite3.OperationalError:
            pass  # already exists
    conn.commit()
    conn.close()


# Curated icon set for the editor dropdown. Keep it tight — too many choices
# defeats the point. Keys are stable identifiers; values are emoji + label.
ICON_CHOICES = [
    ("police",      "🚔", "Police / Law"),
    ("fire",        "🚒", "Fire"),
    ("ems",         "🚑", "EMS / Medical"),
    ("school",      "🏫", "School"),
    ("utility",     "🔧", "Utility / Public Works"),
    ("water",       "💧", "Water"),
    ("power",       "⚡", "Power / Electric"),
    ("transit",     "🚌", "Transit / Bus"),
    ("government",  "🏛️", "City / County / Govt"),
    ("dispatch",    "📞", "Dispatch"),
    ("traffic",     "🚧", "Traffic / Roads"),
    ("hazmat",      "☢️", "HazMat"),
    ("rescue",      "🛟", "Search & Rescue"),
    ("air",         "🚁", "Air / Helicopter"),
    ("aviation",    "✈️", "Aviation / Airport"),
    ("marine",      "⚓", "Marine / Port"),
    ("hospital",    "🏥", "Hospital"),
    ("construction","🏗️", "Construction"),
    ("k9",          "🐕", "K9 / Animal Control"),
    ("park",        "🌲", "Parks"),
    ("emergency",   "⚠️", "Emergency / Alert"),
    ("weather",     "🌪️", "Weather"),
    ("radio",       "📡", "Radio (generic)"),
]


def load_overrides() -> dict[int, dict]:
    conn = get_db()
    cur = conn.execute("SELECT * FROM talkgroup_overrides")
    out = {r["talkgroup"]: dict(r) for r in cur}
    conn.close()
    return out

# -----------------------------------------------------------------------------
# Talkgroup metadata loaded at startup from the trunk-recorder CSV.
#
# The CSV has these columns (per RadioReference export):
#   Decimal | Hex | Alpha Tag | Mode | Description | Tag | Category | Priority
#
# We use:
#   Tag      → "service type" (e.g. "Law Dispatch", "Fire-Tac", "EMS Dispatch")
#   Category → "city/agency" (e.g. "Hidalgo County", "Cameron County", "Schools")
#
# This metadata is reloaded on every /api/talkgroup-groups call, so editing
# the CSV is reflected without a service restart.
# -----------------------------------------------------------------------------
TALKGROUPS_CSV = DATA_DIR / "config" / "talkgroups.csv"
# Additional non-trunked CSVs (e.g. conventional systems like GMRS). Loaded
# alongside the main talkgroups.csv so the sidebar/grouping endpoints see
# every system, not just the trunked one. Conventional channels use small
# sequential TG IDs (trunk-recorder assigns 1..N from channel-array order),
# which won't collide with real LRGVRRS TGs (those are 60000+).
EXTRA_TALKGROUPS_CSVS = [
    DATA_DIR / "config" / "uhf-business-talkgroups.csv",
    DATA_DIR / "config" / "rail-talkgroups.csv",   # VHF rail (voice mode)
]


def _read_tg_csv(path) -> dict[int, dict]:
    out: dict[int, dict] = {}
    if not path.exists():
        return out
    try:
        with open(path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                norm = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
                try:
                    decimal = int(norm.get("decimal", "") or "0")
                except ValueError:
                    continue
                if not decimal:
                    continue
                out[decimal] = {
                    "alpha_tag": norm.get("alpha tag", ""),
                    "description": norm.get("description", ""),
                    "tag": norm.get("tag", ""),  # service type
                    "category": norm.get("category", ""),  # city/agency
                    "mode": norm.get("mode", ""),
                }
    except Exception as e:
        print(f"Failed to load talkgroups CSV {path}: {e}", file=sys.stderr)
    return out


def load_talkgroup_metadata(region_slug: str | None = None) -> dict[int, dict]:
    """Return {tg_decimal: {tag, category, alpha_tag, description}}.

    With region_slug, a per-region CSV (config/talkgroups-<region>.csv) wins
    when present — so the hub can name a second system (e.g. GATRRS for Austin)
    whose talkgroup IDs collide with the primary system's. Otherwise merges the
    primary talkgroups CSV with the conventional-system CSVs (EXTRA_TALKGROUPS_CSVS).
    """
    if region_slug:
        rp = DATA_DIR / "config" / f"talkgroups-{region_slug}.csv"
        if rp.exists():
            return _read_tg_csv(rp)
    out = _read_tg_csv(TALKGROUPS_CSV)
    for extra in EXTRA_TALKGROUPS_CSVS:
        # Extra CSVs win on collision — but in practice we keep their TG IDs
        # in a non-overlapping range (1..30 for conventional vs 60000+ for trunked).
        out.update(_read_tg_csv(extra))
    return out


# -----------------------------------------------------------------------------
# DB helper
# -----------------------------------------------------------------------------
def get_db() -> sqlite3.Connection:
    if not DB_PATH.exists():
        db_connect().close()
    conn = sqlite3.connect(DB_PATH, timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def call_row_to_dict(r: sqlite3.Row, tg_meta: dict | None = None,
                     overrides: dict[int, dict] | None = None) -> dict:
    # Only owner-viewers (local edge operator or admin) see playable audio.
    _audio_viewer = has_request_context() and _viewer_is_owner(request)
    # Names are exposed ONLY to the edge-only, opt-in OSINT demo viewer.
    _osint_v = has_request_context() and _osint_viewer(request)
    tg = r["talkgroup"]
    csv_meta = (tg_meta or {}).get(tg, {}) if tg else {}
    ov = (overrides or {}).get(tg, {}) if tg else {}

    # Resolve city + service type: override > CSV
    city = ov.get("city") or csv_meta.get("category") or ""
    service_type = ov.get("service_type") or csv_meta.get("tag") or ""
    icon_id = ov.get("icon") or ""

    # Coords: explicit override coords > city lookup > RGV center
    if ov.get("lat") is not None and ov.get("lng") is not None:
        lat, lng = ov["lat"], ov["lng"]
    else:
        (lat, lng), _ = lookup_city_coord(city)

    return {
        "id": r["id"],
        "talkgroup": tg,
        "talkgroup_tag": ov.get("display_name") or r["talkgroup_tag"],
        "start_time": r["start_time"],
        "duration_sec": r["duration_sec"],
        "speech_sec": r["speech_sec"],
        "status": r["status"],
        "skip_reason": r["skip_reason"],
        # Audio is private to its supplier on the hub: only show a playable
        # path/flag to owner-viewers (local edge operator or admin). Public hub
        # viewers get audio_available=False and no opus_path → no player renders.
        "audio_available": (
            _audio_viewer
            and r["status"] == "kept"
            and not r["audio_deleted"]
            and r["opus_path"] is not None
        ),
        "opus_path": r["opus_path"] if _audio_viewer else None,
        "transcript": r["transcript"],
        "transcript_at": r["transcript_at"],
        "transcript_error": r["transcript_error"],
        "transcript_model": r["transcript_model"],
        "incident_type": r["incident_type"],
        "incident_summary": r["incident_summary"],
        # On the public hub (jafo.live) generalise precise addresses to the
        # block; the edge (jafo.local) keeps the full location for operators.
        "incident_location": (r["incident_location"] if _is_edge_node()
                              else _generalize_location(r["incident_location"])),
        "incident_units": (r["incident_units"] or "").split(",") if r["incident_units"] else [],
        "incident_severity": r["incident_severity"],
        "enriched_at": r["enriched_at"],
        "enrich_error": r["enrich_error"],
        # New: map + service-type fields
        "city": city,
        "service_type": service_type,
        "icon": icon_id,
        "link_url": ov.get("link_url") or "",
        "lat": lat,
        "lng": lng,
        # OSINT demo (edge-only, opt-in): civilian names from the enrichment.
        "persons": (osint.extract_persons(r["incident_json"])
                    if _osint_v and "incident_json" in r.keys() else []),
    }


# -----------------------------------------------------------------------------
# UI — fleet (root) + per-region + per-node + admin
# -----------------------------------------------------------------------------
def _is_edge_node() -> bool:
    """True if this Flask process is running on a Pi feeding a hub.
    The presence of JAFO_HUB_URL is the canonical signal — the hub
    itself doesn't have that variable set."""
    return bool(os.environ.get("JAFO_HUB_URL", "").strip())


def _hub_link_for_this_node() -> dict | None:
    """If we're an edge node (JAFO_HUB_URL + JAFO_NODE_SLUG set), return the
    public link to this node's page on the hub. None on the hub itself."""
    hub_url   = os.environ.get("JAFO_HUB_URL", "").strip().rstrip("/")
    node_slug = os.environ.get("JAFO_NODE_SLUG", "").strip()
    if not hub_url or not node_slug:
        return None
    conn = get_db()
    n = conn.execute("""
        SELECT n.slug, n.display_name, r.slug AS region_slug, r.name AS region_name
        FROM nodes n LEFT JOIN regions r ON r.id = n.region_id
        WHERE n.slug = ?
    """, (node_slug,)).fetchone()
    conn.close()
    if not n or not n["region_slug"]:
        return None
    return {
        "hub_url":      hub_url,
        "url":          f"{hub_url}/r/{n['region_slug']}/n/{n['slug']}",
        "region_url":   f"{hub_url}/r/{n['region_slug']}",
        "node_slug":    n["slug"],
        "region_slug":  n["region_slug"],
        "region_name":  n["region_name"] or n["region_slug"],
        "display_name": n["display_name"] or n["slug"],
    }


@app.route("/")
def index():
    """Root: fleet view if multiple regions exist, else just the regional dash.
    Hub: the jafo.live front page (home.py) unless JAFO_LANDING=live."""
    if not _is_edge_node() and os.environ.get("JAFO_LANDING", "home").strip().lower() == "home" \
            and "home" in sys.modules:
        return sys.modules["home"].page()
    conn = get_db()
    n_regions = conn.execute("SELECT COUNT(*) FROM regions").fetchone()[0]
    conn.close()
    if n_regions <= 1:
        return render_template("index.html", node_name=NODE_NAME,
                               region_slug=None, node_slug=None,
                               hub_link=_hub_link_for_this_node(),
                               is_hub=not _is_edge_node(),
                               osint_demo=_osint_viewer(request),
                               tomtom_key=os.environ.get("JAFO_TOMTOM_KEY", "").strip() or None)
    # Hub landing: the live incident map (busiest region). Fleet lives at /fleet.
    if os.environ.get("JAFO_LANDING", "live").strip().lower() == "live" and not _is_edge_node():
        return redirect("/live")
    return render_template("fleet.html", node_name=NODE_NAME)


@app.route("/fleet")
def fleet():
    return render_template("fleet.html", node_name=NODE_NAME)


@app.route("/dashboard")
def dashboard():
    """Briefing-first dashboard — designed for ambient awareness vs the
    enthusiast-density of /. Big map + LLM briefing card + severity-first
    call list. Uses the same underlying /api/* endpoints."""
    return render_template("dashboard.html", node_name=NODE_NAME,
                           hub_link=_hub_link_for_this_node(),
                           is_hub=not _is_edge_node())


@app.route("/editions")
def editions():
    """Regional landing — Texas map with each available edition highlighted.
    For now only the McAllen / RGV edition is live."""
    return render_template("editions.html", node_name=NODE_NAME)


@app.route("/r/<slug>")
def region_dashboard(slug: str):
    """Regional dashboard — same UI as root, but scoped to one region."""
    conn = get_db()
    r = conn.execute("SELECT slug, name FROM regions WHERE slug = ?", (slug,)).fetchone()
    conn.close()
    if not r:
        abort(404)
    return render_template("index.html", node_name=NODE_NAME,
                           region_slug=slug, region_name=r["name"], node_slug=None,
                           hub_link=_hub_link_for_this_node(),
                           is_hub=not _is_edge_node())


@app.route("/r/<slug>/n/<node_slug>")
def node_detail(slug: str, node_slug: str):
    """Single-node view — same UI but scoped to one node within a region."""
    conn = get_db()
    n = conn.execute("""
        SELECT n.slug, n.display_name, r.slug AS region_slug, r.name AS region_name
        FROM nodes n JOIN regions r ON r.id = n.region_id
        WHERE n.slug = ? AND r.slug = ?
    """, (node_slug, slug)).fetchone()
    conn.close()
    if not n:
        abort(404)
    return render_template("index.html", node_name=NODE_NAME,
                           region_slug=slug, node_slug=node_slug,
                           node_display_name=n["display_name"],
                           region_name=n["region_name"],
                           hub_link=_hub_link_for_this_node(),
                           is_hub=not _is_edge_node())


@app.route("/talkgroups")
def talkgroups_editor():
    return render_template("talkgroups.html", node_name=NODE_NAME,
                           hub_link=_hub_link_for_this_node(),
                           is_hub=not _is_edge_node())


# -----------------------------------------------------------------------------
# Admin gate — JAFO_ADMIN_TOKEN env var, passed as ?token= or Bearer header
# -----------------------------------------------------------------------------
ADMIN_TOKEN = os.environ.get("JAFO_ADMIN_TOKEN", "").strip()

# Admin login cookie. Visiting any page with a valid ?token= sets this cookie
# (see _set_admin_cookie in after_request), so the admin stays "logged in" and
# audio players work on the main page without re-pasting the token in every URL.
# The cookie stores a value DERIVED from the token, never the raw token itself —
# a leaked cookie grants access but doesn't reveal the secret. httponly + secure.
_ADMIN_COOKIE_NAME    = "jafo_admin"
_ADMIN_COOKIE_MAX_AGE = 30 * 24 * 3600     # 30 days
_ADMIN_COOKIE_VALUE   = (
    hashlib.sha256(("jafo-admin-v1:" + ADMIN_TOKEN).encode()).hexdigest()
    if ADMIN_TOKEN else ""
)


def _admin_token_in_request(req) -> bool:
    """The request carries the raw admin token (query ?token= or Bearer header)."""
    if not ADMIN_TOKEN:
        return False
    qp = (req.args.get("token") or "").strip()
    if qp and secrets.compare_digest(qp, ADMIN_TOKEN):
        return True
    auth = req.headers.get("Authorization", "")
    if auth.startswith("Bearer ") and secrets.compare_digest(auth[7:].strip(), ADMIN_TOKEN):
        return True
    return False


def _admin_cookie_ok(req) -> bool:
    """The request carries a valid admin login cookie."""
    if not _ADMIN_COOKIE_VALUE:
        return False
    ck = req.cookies.get(_ADMIN_COOKIE_NAME, "")
    return bool(ck) and secrets.compare_digest(ck, _ADMIN_COOKIE_VALUE)


def _admin_ok(req) -> bool:
    if not ADMIN_TOKEN:
        return False  # no admin token configured = admin disabled
    return _admin_token_in_request(req) or _admin_cookie_ok(req) or bool(_account_admin_email(req))


def _account_admin_email(req) -> str:
    """Hub: a JAFO account sign-in (billing.py) whose verified email is an owner or admin also
    opens the admin, so the site's Admin menu works without a second sign-in."""
    if _is_edge_node():
        return ""
    try:
        import billing
        return billing.account_admin_email(req)
    except Exception:
        return ""


def _req_token(req) -> str:
    """The raw credential on a request: ?node_token=, ?token=, or Bearer header."""
    tok = (req.args.get("node_token") or req.args.get("token") or "").strip()
    if tok:
        return tok
    auth = req.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:].strip()
    return ""


def _node_id_from_token(req) -> int | None:
    """The node whose token_hash matches the request credential, else None.
    This is how a *supplier* (node owner) proves ownership of their own audio on
    the hub. Mirrors the /api/ingest Bearer scheme."""
    tok = _req_token(req)
    if not tok:
        return None
    th = hashlib.sha256(tok.encode()).hexdigest()
    conn = get_db()
    try:
        row = conn.execute("SELECT id FROM nodes WHERE token_hash = ?", (th,)).fetchone()
    finally:
        conn.close()
    return row["id"] if row else None


def _grant_for(req):
    """The valid (un-revoked, un-expired) share_grants row for ?grant=<token>, else None."""
    tok = (req.args.get("grant") or "").strip()
    if not tok:
        return None
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT * FROM share_grants WHERE token = ? AND revoked = 0", (tok,)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    if row["expires_at"] and row["expires_at"] < int(time.time()):
        return None
    return row


def _viewer_is_owner(req) -> bool:
    """True if the viewer may see audio PLAYERS in the normal browsing UI: the
    local edge operator (jafo.local) or an admin-token holder on the hub. Public
    hub viewers get no player at all — audio is shared only via explicit links."""
    return _is_edge_node() or _admin_ok(req)


def _osint_viewer(req) -> bool:
    """Gate for the OSINT exposure demo. EDGE-ONLY and opt-in: never on the
    public hub (jafo.live), and only when the node operator set JAFO_OSINT_DEMO.
    This is a sandboxed capabilities demonstration, not a production feature."""
    return _is_edge_node() and osint.enabled() and _viewer_is_owner(req)


def _grant_covers_call(grant, call_id: int) -> bool:
    """Does a share grant unlock this specific call's audio?"""
    if not grant:
        return False
    if grant["kind"] == "call":
        return grant["target_id"] == call_id
    if grant["kind"] == "story":
        conn = get_db()
        try:
            s = conn.execute("SELECT related_call_ids FROM stories WHERE id = ?",
                             (grant["target_id"],)).fetchone()
        finally:
            conn.close()
        if not s:
            return False
        try:
            return call_id in set(json.loads(s["related_call_ids"] or "[]"))
        except (json.JSONDecodeError, TypeError):
            return False
    return False


def _node_owns_call(node_id: int | None, call_id: int) -> bool:
    if node_id is None:
        return False
    conn = get_db()
    try:
        r = conn.execute("SELECT node_id FROM calls WHERE id = ?", (call_id,)).fetchone()
    finally:
        conn.close()
    return bool(r) and r["node_id"] == node_id


def _node_owns_story(node_id: int | None, story_id: int) -> bool:
    """True if the node contributed any source call to the story."""
    if node_id is None:
        return False
    conn = get_db()
    try:
        s = conn.execute("SELECT related_call_ids FROM stories WHERE id = ?",
                         (story_id,)).fetchone()
        if not s:
            return False
        try:
            ids = json.loads(s["related_call_ids"] or "[]")
        except (json.JSONDecodeError, TypeError):
            ids = []
        if not ids:
            return False
        ph = ",".join("?" * len(ids))
        owners = conn.execute(
            f"SELECT DISTINCT node_id FROM calls WHERE id IN ({ph})", ids).fetchall()
    finally:
        conn.close()
    return node_id in {o["node_id"] for o in owners}


def _share_media_allowed(kind: str, id_: int) -> bool:
    """Gate for shareable audio/video (mp3/mp4). Private to the supplier on the
    hub: allowed for admin, the owning node's token, or a valid share grant for
    this exact target. (card.png is NOT gated — social link previews need it.)"""
    if _is_edge_node():
        return True
    if _admin_ok(request):
        return True
    g = _grant_for(request)
    if g and g["kind"] == kind and g["target_id"] == id_:
        return True
    nid = _node_id_from_token(request)
    return _node_owns_call(nid, id_) if kind == "call" else _node_owns_story(nid, id_)


@app.route("/admin/fleet")
def admin_page():
    if not _admin_ok(request):
        return ("<h1>jafo admin</h1>"
                "<p>Set <code>JAFO_ADMIN_TOKEN</code> on the hub and visit "
                "<code>/admin/fleet?token=YOUR_TOKEN</code>.</p>", 401)
    return render_template("admin.html", node_name=NODE_NAME)


@app.route("/api/admin/nodes")
def admin_nodes():
    if not _admin_ok(request):
        return jsonify({"error": "unauthorized"}), 401
    conn = get_db()
    rows = conn.execute("""
        SELECT n.id, n.slug, n.display_name, n.owner_email, n.lat, n.lng,
               n.status, n.created_at, n.last_seen_at, n.notes,
               r.slug AS region_slug, r.name AS region_name,
               (SELECT COUNT(*) FROM calls WHERE node_id = n.id) AS call_count,
               (SELECT MAX(start_time) FROM calls WHERE node_id = n.id) AS last_call_at,
               (SELECT COUNT(*) FROM calls WHERE node_id = n.id
                AND processed_at > strftime('%s','now','-1 day')) AS calls_24h
        FROM nodes n LEFT JOIN regions r ON r.id = n.region_id
        ORDER BY n.created_at
    """).fetchall()
    conn.close()
    return jsonify({"nodes": [dict(r) for r in rows]})


@app.route("/api/admin/regions")
def admin_regions():
    if not _admin_ok(request):
        return jsonify({"error": "unauthorized"}), 401
    conn = get_db()
    rows = conn.execute("""
        SELECT r.id, r.slug, r.name, r.description,
               r.default_lat, r.default_lng, r.default_zoom,
               (SELECT COUNT(*) FROM nodes WHERE region_id = r.id) AS node_count,
               (SELECT COUNT(*) FROM calls WHERE region_id = r.id) AS call_count
        FROM regions r ORDER BY r.created_at
    """).fetchall()
    conn.close()
    return jsonify({"regions": [dict(r) for r in rows]})


# -----------------------------------------------------------------------------
# LLM evaluation — compares primary backend's enrichment vs shadow Ollama
# enrichment. Used to spot where the local model is wrong, build a corpus
# for fine-tuning later.
# -----------------------------------------------------------------------------
@app.route("/admin/llm-eval")
def admin_llm_eval():
    if not _admin_ok(request):
        return ("<h1>jafo admin</h1>"
                "<p>Pass <code>?token=YOUR_TOKEN</code>.</p>", 401)
    return render_template("admin_llm_eval.html", node_name=NODE_NAME)


@app.route("/api/admin/llm-eval/summary")
def admin_llm_eval_summary():
    if not _admin_ok(request):
        return jsonify({"error": "unauthorized"}), 401
    conn = get_db()
    row = conn.execute("""
        SELECT
          COUNT(*) AS compared,
          SUM(CASE WHEN incident_type = incident_type_ollama THEN 1 ELSE 0 END)
            AS type_agree,
          SUM(CASE WHEN incident_severity = incident_severity_ollama THEN 1 ELSE 0 END)
            AS sev_agree,
          SUM(CASE WHEN shadow_enrich_error IS NOT NULL THEN 1 ELSE 0 END)
            AS shadow_errors
        FROM calls
        WHERE incident_json IS NOT NULL
          AND incident_json_ollama IS NOT NULL
    """).fetchone()
    pending_shadow = conn.execute("""
        SELECT COUNT(*) FROM calls
        WHERE incident_json IS NOT NULL
          AND incident_json_ollama IS NULL
          AND shadow_enrich_error IS NULL
          AND length(transcript) >= 8
    """).fetchone()[0]

    type_breakdown = conn.execute("""
        SELECT incident_type AS primary_type,
               incident_type_ollama AS ollama_type,
               COUNT(*) AS n
        FROM calls
        WHERE incident_json IS NOT NULL AND incident_json_ollama IS NOT NULL
          AND incident_type != incident_type_ollama
        GROUP BY incident_type, incident_type_ollama
        ORDER BY n DESC
        LIMIT 15
    """).fetchall()
    conn.close()

    return jsonify({
        "compared":      row["compared"] or 0,
        "type_agree":    row["type_agree"] or 0,
        "sev_agree":     row["sev_agree"] or 0,
        "shadow_errors": row["shadow_errors"] or 0,
        "pending":       pending_shadow,
        "type_disagreements": [dict(r) for r in type_breakdown],
    })


@app.route("/api/admin/llm-eval/disagreements")
def admin_llm_eval_disagreements():
    if not _admin_ok(request):
        return jsonify({"error": "unauthorized"}), 401
    limit = min(int(request.args.get("limit", 30)), 200)
    conn = get_db()
    rows = conn.execute("""
        SELECT id, talkgroup_tag, transcript,
               incident_type, incident_summary, incident_severity,
               incident_type_ollama, incident_severity_ollama,
               incident_json, incident_json_ollama
        FROM calls
        WHERE incident_json IS NOT NULL AND incident_json_ollama IS NOT NULL
          AND (incident_type != incident_type_ollama
               OR incident_severity != incident_severity_ollama)
        ORDER BY enriched_at DESC
        LIMIT ?
    """, (limit,)).fetchall()
    conn.close()
    return jsonify({"disagreements": [dict(r) for r in rows]})


@app.route("/api/admin/llm-eval/export.jsonl")
def admin_llm_eval_export():
    """Export training corpus as JSONL: {transcript, talkgroup_tag, label}.
    The 'label' is the primary (canonical) backend output — what we want
    Ollama to learn to produce."""
    if not _admin_ok(request):
        return jsonify({"error": "unauthorized"}), 401
    conn = get_db()
    rows = conn.execute("""
        SELECT transcript, talkgroup_tag, incident_json
        FROM calls
        WHERE incident_json IS NOT NULL
          AND length(transcript) >= 12
        ORDER BY enriched_at DESC
    """).fetchall()
    conn.close()

    def gen():
        for r in rows:
            try:
                label = json.loads(r["incident_json"])
            except Exception:
                continue
            yield json.dumps({
                "transcript":    r["transcript"],
                "talkgroup_tag": r["talkgroup_tag"] or "",
                "label":         label,
            }) + "\n"

    from flask import Response
    return Response(gen(), mimetype="application/jsonl",
                    headers={"Content-Disposition": "attachment; filename=jafo-enrich-corpus.jsonl"})


# -----------------------------------------------------------------------------
# Public fleet info (for the / fleet landing page when multi-region)
# -----------------------------------------------------------------------------
@app.route("/api/regions")
def api_regions():
    """Public: list of regions with node counts. Used by fleet landing."""
    conn = get_db()
    rows = conn.execute("""
        SELECT r.slug, r.name, r.description,
               r.default_lat, r.default_lng, r.default_zoom,
               (SELECT COUNT(*) FROM nodes WHERE region_id = r.id AND status='active') AS node_count,
               (SELECT COUNT(*) FROM calls WHERE region_id = r.id) AS call_count,
               (SELECT COUNT(*) FROM calls WHERE region_id = r.id
                AND processed_at > strftime('%s','now','-1 day')) AS calls_24h
        FROM regions r ORDER BY r.created_at
    """).fetchall()
    conn.close()
    return jsonify({"regions": [dict(r) for r in rows]})


LIVE_WINDOW_SEC = 600  # a node streaming within 10 min counts as "live"

@app.route("/api/fleet/nodes")
def api_fleet_nodes():
    """Public: nodes with location for the fleet map (no PII).

    Returns every enabled node (not just streaming ones) with a computed
    `live` flag + `last_call_at` so the map can show active vs inactive."""
    conn = get_db()
    rows = conn.execute("""
        SELECT n.slug, n.display_name, n.lat, n.lng, n.status,
               r.slug AS region_slug, r.name AS region_name,
               n.last_seen_at,
               (SELECT COUNT(*) FROM calls WHERE node_id = n.id
                AND processed_at > strftime('%s','now','-1 day')) AS calls_24h,
               (SELECT MAX(start_time) FROM calls WHERE node_id = n.id) AS last_call_at
        FROM nodes n LEFT JOIN regions r ON r.id = n.region_id
        WHERE n.status != 'disabled'
    """).fetchall()
    conn.close()
    now = int(time.time())
    out = []
    for r in rows:
        d = dict(r)
        d["live"] = bool(d.get("last_seen_at") and now - d["last_seen_at"] <= LIVE_WINDOW_SEC)
        out.append(d)
    return jsonify({"nodes": out})


PROVISION_TOKEN = os.environ.get("JAFO_PROVISION_TOKEN", "").strip()
_SLUG_RE = re.compile(r"[^a-z0-9-]")

def _slugify(s: str) -> str:
    return _SLUG_RE.sub("", (s or "").strip().lower().replace(" ", "-"))[:48]

@app.route("/api/provision", methods=["POST"])
def api_provision():
    """A node self-registers for its current location (called by relocate.py).

    Ensures the region + node exist, (re)issues a node token, and optionally
    stores the region's talkgroup CSV — so a relocated Pi gets its own hub
    node/region automatically without any manual admin step. Gated by the
    shared JAFO_PROVISION_TOKEN (Bearer)."""
    if not PROVISION_TOKEN:
        return jsonify({"error": "provisioning disabled (no JAFO_PROVISION_TOKEN on hub)"}), 503
    auth = request.headers.get("Authorization", "")
    if not (auth.startswith("Bearer ") and secrets.compare_digest(auth[7:].strip(), PROVISION_TOKEN)):
        return jsonify({"error": "unauthorized"}), 401

    d = request.get_json(force=True, silent=True) or {}
    region_slug = _slugify(d.get("region_slug", ""))
    node_slug   = _slugify(d.get("node_slug", ""))
    if not region_slug or not node_slug:
        return jsonify({"error": "region_slug and node_slug required"}), 400
    lat, lng = d.get("lat"), d.get("lng")
    now = int(time.time())

    conn = get_db()
    try:
        r = conn.execute("SELECT id FROM regions WHERE slug = ?", (region_slug,)).fetchone()
        if r:
            region_id = r["id"]
            if lat is not None:
                conn.execute("UPDATE regions SET default_lat = COALESCE(default_lat, ?), "
                             "default_lng = COALESCE(default_lng, ?) WHERE id = ?",
                             (lat, lng, region_id))
        else:
            conn.execute("""INSERT INTO regions (slug, name, description, default_lat,
                              default_lng, default_zoom, created_at)
                            VALUES (?, ?, ?, ?, ?, 11, ?)""",
                         (region_slug, d.get("region_name") or region_slug.title(),
                          d.get("region_desc") or "", lat, lng, now))
            region_id = conn.execute("SELECT id FROM regions WHERE slug = ?",
                                     (region_slug,)).fetchone()["id"]

        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        display = d.get("node_display") or node_slug
        n = conn.execute("SELECT id FROM nodes WHERE slug = ?", (node_slug,)).fetchone()
        if n:
            conn.execute("""UPDATE nodes SET region_id = ?, display_name = ?, lat = ?,
                              lng = ?, token_hash = ?, status = 'active' WHERE id = ?""",
                         (region_id, display, lat, lng, token_hash, n["id"]))
            created = False
        else:
            conn.execute("""INSERT INTO nodes (slug, region_id, display_name, owner_email,
                              lat, lng, token_hash, notes, status, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)""",
                         (node_slug, region_id, display, d.get("owner_email"),
                          lat, lng, token_hash, d.get("notes") or "auto-provisioned", now))
            created = True
        conn.commit()

        tg_rows = 0
        tg_csv = d.get("talkgroups_csv")
        if tg_csv:
            p = DATA_DIR / "config" / f"talkgroups-{region_slug}.csv"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(tg_csv)
            tg_rows = tg_csv.count("\n")
    finally:
        conn.close()

    return jsonify({"ok": True, "created": created, "region_slug": region_slug,
                    "node_slug": node_slug, "node_token": token,
                    "talkgroups_rows": tg_rows})


# -----------------------------------------------------------------------------
# Health + stats
# -----------------------------------------------------------------------------
@app.route("/api/health")
def health():
    return jsonify({"ok": True, "node": NODE_NAME, "ts": int(time.time())})


def _read_cpu_temp() -> float | None:
    """Pi CPU temp in °C from kernel thermal zone. Returns None if unreadable."""
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return int(f.read().strip()) / 1000.0
    except (OSError, ValueError):
        return None


@app.route("/api/stats")
def stats():
    conn = get_db()
    out = {"node": NODE_NAME, "now": int(time.time())}
    out["cpu_temp_c"] = _read_cpu_temp()

    # Optional scoping
    region_slug = request.args.get("region")
    node_slug = request.args.get("node")
    scope_sql = ""
    scope_params: list = []
    if region_slug:
        scope_sql += " AND region_id = (SELECT id FROM regions WHERE slug = ?)"
        scope_params.append(region_slug)
    if node_slug:
        scope_sql += " AND node_id = (SELECT id FROM nodes WHERE slug = ?)"
        scope_params.append(node_slug)
    out["scope"] = {"region": region_slug, "node": node_slug}

    cur = conn.execute(f"""
        SELECT
          SUM(CASE WHEN status='kept' THEN 1 ELSE 0 END) AS kept_total,
          SUM(CASE WHEN status='skipped' THEN 1 ELSE 0 END) AS skipped_total,
          SUM(CASE WHEN transcript IS NOT NULL THEN 1 ELSE 0 END) AS transcribed,
          SUM(CASE WHEN incident_json IS NOT NULL THEN 1 ELSE 0 END) AS enriched
        FROM calls WHERE 1=1 {scope_sql}
    """, scope_params)
    out["totals"] = dict(cur.fetchone())

    cur = conn.execute(f"""
        SELECT
          SUM(CASE WHEN status='kept' THEN 1 ELSE 0 END) AS kept_24h,
          SUM(CASE WHEN status='skipped' THEN 1 ELSE 0 END) AS skipped_24h
        FROM calls
        WHERE processed_at > strftime('%s', 'now', '-1 day') {scope_sql}
    """, scope_params)
    out["last_24h"] = dict(cur.fetchone())

    cur = conn.execute(f"""
        SELECT
          SUM(CASE WHEN status = 'kept' AND transcript IS NULL
                   AND transcript_error IS NULL AND audio_deleted = 0
                   THEN 1 ELSE 0 END) AS transcribe_pending,
          SUM(CASE WHEN transcript IS NOT NULL AND incident_json IS NULL
                   AND enrich_error IS NULL THEN 1 ELSE 0 END) AS enrich_pending
        FROM calls WHERE 1=1 {scope_sql}
    """, scope_params)
    out["backlog"] = dict(cur.fetchone())

    conn.close()
    return jsonify(out)


# -----------------------------------------------------------------------------
# Calls list
# -----------------------------------------------------------------------------
@app.route("/api/calls")
def calls_list():
    conn = get_db()

    talkgroup = request.args.get("talkgroup", type=int)
    talkgroup_tag = request.args.get("talkgroup_tag")
    incident_type = request.args.get("incident_type")
    severity = request.args.get("severity")
    since = request.args.get("since", type=int)
    until = request.args.get("until", type=int)
    only_kept = request.args.get("only_kept", default="1") == "1"
    only_with_transcript = request.args.get("only_with_transcript", default="0") == "1"
    limit = min(request.args.get("limit", default=100, type=int), 500)
    offset = request.args.get("offset", default=0, type=int)

    # Multi-node filters (Phase 3): scope by region or node slug
    region_slug = request.args.get("region")
    node_slug   = request.args.get("node")

    # Group filter — match any talkgroup whose Tag or Category matches the value.
    # This requires loading metadata to find member talkgroups.
    service_tag_filter = request.args.get("service_tag")  # e.g. "Law Dispatch"
    category_filter = request.args.get("category")  # e.g. "Hidalgo County"

    where = []
    params: list = []
    if only_kept:
        where.append("status = 'kept'")
    if region_slug:
        where.append("region_id = (SELECT id FROM regions WHERE slug = ?)")
        params.append(region_slug)
    if node_slug:
        where.append("node_id = (SELECT id FROM nodes WHERE slug = ?)")
        params.append(node_slug)
    if only_with_transcript:
        where.append("transcript IS NOT NULL AND transcript != ''")
    if talkgroup is not None:
        where.append("talkgroup = ?")
        params.append(talkgroup)
    if talkgroup_tag:
        where.append("talkgroup_tag = ?")
        params.append(talkgroup_tag)
    # `talkgroups` (IDs) and `talkgroup_tags` (string tags) are OR'd together
    # so the favorites widget can mix trunked TGs with conventional channels
    # (which share TG ids like 1/2 across systems, making the tag the only
    # stable handle for things like the "misd-pd" conventional source).
    talkgroups_csv = request.args.get("talkgroups")
    tg_list: list[int] = []
    if talkgroups_csv:
        try:
            tg_list = [int(x) for x in talkgroups_csv.split(",") if x.strip()]
        except ValueError:
            tg_list = []
    talkgroup_tags_csv = request.args.get("talkgroup_tags")
    tag_list: list[str] = []
    if talkgroup_tags_csv:
        tag_list = [t.strip() for t in talkgroup_tags_csv.split(",") if t.strip()]
    if tg_list or tag_list:
        clauses = []
        if tg_list:
            clauses.append(f"talkgroup IN ({','.join('?' * len(tg_list))})")
            params.extend(tg_list)
        if tag_list:
            clauses.append(f"talkgroup_tag IN ({','.join('?' * len(tag_list))})")
            params.extend(tag_list)
        where.append("(" + " OR ".join(clauses) + ")")
    if incident_type:
        where.append("incident_type = ?")
        params.append(incident_type)
    if severity:
        where.append("incident_severity = ?")
        params.append(severity)
    if since:
        where.append("start_time >= ?")
        params.append(since)
    if until:
        where.append("start_time <= ?")
        params.append(until)

    # Service-type / category filtering: expand to a list of talkgroup IDs
    if service_tag_filter or category_filter:
        meta = load_talkgroup_metadata()
        matching_tgs = [
            tg for tg, m in meta.items()
            if (not service_tag_filter or m["tag"] == service_tag_filter)
            and (not category_filter or m["category"] == category_filter)
        ]
        if matching_tgs:
            placeholders = ",".join("?" * len(matching_tgs))
            where.append(f"talkgroup IN ({placeholders})")
            params.extend(matching_tgs)
        else:
            # No talkgroups match → force an empty result
            where.append("0 = 1")

    where_sql = " WHERE " + " AND ".join(where) if where else ""

    cur = conn.execute(
        f"SELECT * FROM calls {where_sql} ORDER BY start_time DESC LIMIT ? OFFSET ?",
        params + [limit, offset],
    )
    tg_meta = load_talkgroup_metadata()
    overrides = load_overrides()
    rows = [call_row_to_dict(r, tg_meta, overrides) for r in cur]

    # COUNT(*) over a large table is expensive; skip it for callers that only
    # want the rows (e.g. the HUD traffic/units/radar fetch sends count=0).
    if request.args.get("count") == "0":
        total = len(rows)
    else:
        cur = conn.execute(f"SELECT COUNT(*) AS n FROM calls {where_sql}", params)
        total = cur.fetchone()["n"]

    conn.close()
    return jsonify({"calls": rows, "total": total, "limit": limit, "offset": offset})


@app.route("/api/calls/<int:call_id>")
def call_detail(call_id: int):
    conn = get_db()
    cur = conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,))
    row = cur.fetchone()
    conn.close()
    if not row:
        abort(404)
    return jsonify(call_row_to_dict(row, load_talkgroup_metadata(), load_overrides()))


# -----------------------------------------------------------------------------
# OSINT exposure demo — EDGE-ONLY, opt-in (JAFO_OSINT_DEMO). See services/osint.py.
# Looks a spoken name up against a curated set of public platforms in a
# background thread; results are cached. Never reachable on the public hub
# (the _osint_viewer gate returns 404 there).
# -----------------------------------------------------------------------------
import threading as _threading

_OSINT_INFLIGHT: set = set()
_OSINT_LOCK = _threading.Lock()


def _osint_cache_init(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS osint_cache (
            name_key    TEXT PRIMARY KEY,
            name        TEXT,
            status      TEXT,
            result_json TEXT,
            updated_at  INTEGER
        )
    """)
    conn.commit()


def _osint_store(name_key, name, status, result) -> None:
    try:
        conn = get_db()
        _osint_cache_init(conn)
        conn.execute(
            "INSERT OR REPLACE INTO osint_cache (name_key, name, status, result_json, updated_at)"
            " VALUES (?,?,?,?,?)",
            (name_key, name, status, json.dumps(result), int(time.time())))
        conn.commit()
        conn.close()
    except Exception:
        pass


def _osint_worker(name: str, name_key: str) -> None:
    try:
        result = osint.lookup_name(name)
        status = "done"
    except Exception as e:
        result, status = {"name": name, "candidates": [], "matches": [], "error": str(e)}, "error"
    _osint_store(name_key, name, status, result)
    with _OSINT_LOCK:
        _OSINT_INFLIGHT.discard(name_key)


@app.route("/api/osint")
def api_osint():
    if not _osint_viewer(request):
        abort(404)
    name = (request.args.get("name") or "").strip()
    if not name or not osint.looks_like_name(name):
        return jsonify({"status": "invalid", "name": name, "matches": []})
    name_key = name.lower()

    conn = get_db()
    _osint_cache_init(conn)
    row = conn.execute("SELECT status, result_json FROM osint_cache WHERE name_key = ?",
                       (name_key,)).fetchone()
    conn.close()
    if row and row["status"] in ("done", "error"):
        payload = json.loads(row["result_json"])
        payload["status"] = row["status"]
        return jsonify(payload)

    # Not cached (or still pending) → ensure exactly one background scan runs.
    with _OSINT_LOCK:
        if name_key not in _OSINT_INFLIGHT:
            _OSINT_INFLIGHT.add(name_key)
            _osint_store(name_key, name, "pending", {"name": name, "matches": []})
            _threading.Thread(target=_osint_worker, args=(name, name_key), daemon=True).start()
    return jsonify({"status": "pending", "name": name, "matches": []})


# -----------------------------------------------------------------------------
# AI Analyst Assessment — a rolling "situation assessment" written by Claude
# from the last 30 min of enriched incidents. Cached ~3 min for cost control.
# Honest by construction: it only summarizes incidents already extracted.
# -----------------------------------------------------------------------------
ANALYST_MODEL = "claude-haiku-4-5-20251001"
_ANALYST_TTL = 180
_ANALYST_CACHE = {"text": None, "at": 0, "count": 0, "window": 30}


def _analyst_generate() -> dict:
    from common import ANTHROPIC_API_KEY
    now = int(time.time())
    conn = get_db()
    # Widen the look-back until we find real incidents (keeps the SITREP useful
    # during quiet stretches); the actual window is reported honestly.
    rows, win_min = [], 720
    for w in (30, 120, 360, 720):
        rows = conn.execute("""
            SELECT start_time, talkgroup_tag, incident_type, incident_summary,
                   incident_location, incident_severity
            FROM calls
            WHERE start_time >= ? AND incident_type IS NOT NULL
              AND incident_type != 'Radio Chatter' AND incident_summary IS NOT NULL
            ORDER BY start_time DESC LIMIT 40
        """, (now - w * 60,)).fetchall()
        if rows:
            win_min = w
            break
    conn.close()

    if not rows:
        return {"text": "No significant incident activity on record in the last 12 hours — routine traffic only.", "count": 0, "window": 720}
    if not ANTHROPIC_API_KEY:
        return {"text": None, "count": len(rows), "window": win_min, "error": "no anthropic key"}
    win_label = f"{win_min} minutes" if win_min < 120 else f"{win_min // 60} hours"

    lines = []
    for r in rows:
        t = time.strftime("%H:%M", time.localtime(r["start_time"]))
        loc = (r["incident_location"] or "").strip()
        lines.append(f"{t} [{r['incident_severity'] or '?'}] {r['incident_type']}: "
                     f"{r['incident_summary']}" + (f" @ {loc}" if loc else "")
                     + f" <{r['talkgroup_tag'] or ''}>")
    prompt = (
        f"You are a public-safety watch analyst for the {REGION} area. Below are the last "
        f"{win_label} of AI-extracted incident summaries from public-safety radio. Write a tight "
        f"SITUATION ASSESSMENT (2-3 short sentences) a watch officer would want: notable patterns, "
        f"clusters by area or incident type, severity trends, or anything unusual. If it's quiet or "
        f"routine, say so plainly. Only use what's below — do not invent specifics. "
        f"Plain prose only: no markdown, no title or header, no bullet points.\n\n"
        f"INCIDENTS (newest first):\n" + "\n".join(lines)
    )
    try:
        import requests as _r
        resp = _r.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": ANTHROPIC_API_KEY,
                     "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": ANALYST_MODEL, "max_tokens": 240,
                  "messages": [{"role": "user", "content": prompt}]},
            timeout=30)
        data = resp.json()
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()
        return {"text": text or None, "count": len(rows), "window": win_min}
    except Exception as e:
        return {"text": None, "count": len(rows), "window": win_min, "error": str(e)}


@app.route("/api/analyst")
def api_analyst():
    now = int(time.time())
    if _ANALYST_CACHE["text"] and now - _ANALYST_CACHE["at"] < _ANALYST_TTL:
        return jsonify({"assessment": _ANALYST_CACHE["text"], "generated_at": _ANALYST_CACHE["at"],
                        "incident_count": _ANALYST_CACHE["count"],
                        "window_min": _ANALYST_CACHE["window"], "cached": True})
    result = _analyst_generate()
    if result.get("text"):
        _ANALYST_CACHE.update(text=result["text"], at=now, count=result.get("count", 0),
                              window=result.get("window", 30))
    return jsonify({"assessment": _ANALYST_CACHE["text"] or result.get("text"),
                    "generated_at": _ANALYST_CACHE["at"] or now,
                    "incident_count": result.get("count", 0),
                    "window_min": result.get("window", 30),
                    "error": result.get("error")})


# -----------------------------------------------------------------------------
# Spectrum plan — "what can I receive here", driven by GeoIP of the node's
# public IP so it travels when you demo in another city. The frequency catalog
# is national-standard (ACARS/AIS/marine/NOAA/GMRS/rail/ham are the same
# everywhere); local trunked/agency systems link out to RadioReference.
# -----------------------------------------------------------------------------
_GEOIP_CACHE = {"at": 0, "data": None}
_GEOIP_TTL = 1800  # re-locate every 30 min so moving cities updates the plan


def _geoip():
    now = int(time.time())
    if _GEOIP_CACHE["data"] and now - _GEOIP_CACHE["at"] < _GEOIP_TTL:
        return _GEOIP_CACHE["data"]
    data = None
    try:
        import requests as _r
        j = _r.get("http://ip-api.com/json/?fields=status,country,regionName,region,city,zip,lat,lon,isp,query",
                   timeout=8).json()
        if j.get("status") == "success":
            data = {"city": j.get("city"), "region": j.get("regionName"), "region_code": j.get("region"),
                    "country": j.get("country"), "lat": j.get("lat"), "lon": j.get("lon"),
                    "isp": j.get("isp"), "ip": j.get("query")}
    except Exception:
        data = None
    if not data:
        # fall back to the configured map center
        data = {"city": None, "region": None, "lat": 26.2, "lon": -98.0, "country": None, "fallback": True}
    _GEOIP_CACHE.update(at=now, data=data)
    return data


# National-standard frequency catalog. jafo_ready = jafo has a decoder for it
# (into the pipeline); else it's listen-only on a tuned radio.
SPECTRUM_CATALOG = [
    {"key": "acars", "name": "ACARS — aircraft messages", "cat": "air", "band": "VHF 129–137 MHz",
     "mode": "AM / MSK", "decode": "acarsdec", "jafo_ready": True,
     "channels": [["131.550", "Primary US/CA"], ["130.025", "Secondary"], ["129.125", ""],
                  ["131.725", ""], ["136.700", ""], ["136.750", ""], ["136.800", ""], ["136.975", "VDL-2 data"]],
     "note": "Decodable text/data. US channels are national-standard."},
    {"key": "airband", "name": "Air band — ATC voice", "cat": "air", "band": "VHF 118–137 MHz",
     "mode": "AM", "decode": "voice (record/transcribe)", "jafo_ready": True,
     "channels": [["118–136.975", "tower / ground / approach / ATIS"], ["121.500", "emergency"], ["122.800", "UNICOM"]],
     "note": "Tune the nearest airports — tower/ground/approach/ATIS."},
    {"key": "uat", "name": "UAT — ADS-B (general aviation)", "cat": "air", "band": "978 MHz",
     "mode": "UAT", "decode": "dump978", "jafo_ready": False,
     "channels": [["978.000", "GA position/weather (FIS-B/TIS-B)"]],
     "note": "The other ADS-B band; complements 1090 MHz."},
    {"key": "milair", "name": "Military air", "cat": "air", "band": "UHF 225–400 MHz",
     "mode": "AM", "decode": "voice", "jafo_ready": True,
     "channels": [["243.000", "guard"], ["225–400", "mil ATC / refueling / CBP air"]],
     "note": "Airspy reaches it; often active near the border."},
    {"key": "ais", "name": "AIS — ship positions", "cat": "marine", "band": "VHF 162 MHz",
     "mode": "GMSK", "decode": "AIS-catcher", "jafo_ready": True,
     "channels": [["161.975", "AIS-1 (ch 87B)"], ["162.025", "AIS-2 (ch 88B)"]],
     "note": "Ships on the map — like ADS-B for boats. Great near coast/waterways."},
    {"key": "marine", "name": "Marine VHF — voice", "cat": "marine", "band": "VHF 156–162 MHz",
     "mode": "FM", "decode": "voice", "jafo_ready": True,
     "channels": [["156.800", "Ch16 distress/hail"], ["156.450", "Ch9 hail"], ["157.100", "Ch22A USCG"],
                  ["156.650", "Ch13 bridge"]],
     "note": "Coast Guard, port/ship-channel traffic, fishing fleet."},
    {"key": "noaa", "name": "NOAA Weather Radio", "cat": "weather", "band": "VHF 162 MHz",
     "mode": "FM", "decode": "voice / SAME alerts", "jafo_ready": True,
     "channels": [["162.400", ""], ["162.425", ""], ["162.450", ""], ["162.475", ""],
                  ["162.500", ""], ["162.525", ""], ["162.550", ""]],
     "note": "Continuous NWS broadcast; scan these 7 for the nearest transmitter."},
    {"key": "wxsat", "name": "Weather satellites (imagery)", "cat": "weather", "band": "VHF 137 MHz",
     "mode": "APT / LRPT", "decode": "satdump", "jafo_ready": False,
     "channels": [["137.100", "Meteor-M LRPT"], ["137.620 / 137.912 / 137.100", "NOAA-15/18/19 APT"]],
     "note": "Decode live cloud imagery from polar orbiters (needs a V-dipole/QFH antenna)."},
    {"key": "rail", "name": "Railroad (AAR)", "cat": "business", "band": "VHF 160–161 MHz",
     "mode": "FM", "decode": "voice", "jafo_ready": True,
     "channels": [["160.215–161.565", "97 AAR channels (15 kHz)"], ["defect detectors", "often 160.xxx"]],
     "note": "Road/dispatch + automated defect-detector readouts."},
    {"key": "gmrs", "name": "GMRS / FRS / MURS", "cat": "business", "band": "UHF 462–467 / VHF 151–154",
     "mode": "FM", "decode": "voice", "jafo_ready": True,
     "channels": [["462.550–462.725", "GMRS main"], ["467.x", "GMRS repeater inputs"],
                  ["151.820 / 151.880 / 151.940", "MURS VHF"], ["154.570 / 154.600", "MURS (blue/green dot)"]],
     "note": "Family/business radios, events, security, stores."},
    {"key": "business", "name": "Business / itinerant", "cat": "business", "band": "VHF 150–174 / UHF 450–470",
     "mode": "FM / digital", "decode": "voice", "jafo_ready": True,
     "channels": [["151–159 / 461–469", "tow, taxi, security, construction, stores"],
                  ["151.625 / 154.570 / 464.500 / 464.550", "common itinerant"]],
     "note": "Lots of local activity; scan the band or add known channels."},
    {"key": "pager", "name": "Pagers — POCSAG / FLEX", "cat": "data", "band": "VHF 152–159 / UHF 929–932",
     "mode": "POCSAG/FLEX", "decode": "multimon-ng", "jafo_ready": True,
     "channels": [["929–932", "FLEX/POCSAG"], ["152.x / 157.x", "VHF pagers"]],
     "note": "Hospital/EMS/utility page text — often very informative."},
    {"key": "trunked", "name": "Trunked P25 / DMR / NXDN", "cat": "digital", "band": "VHF/UHF/700/800",
     "mode": "P25 / DMR / NXDN", "decode": "trunk-recorder / sdrtrunk", "jafo_ready": True,
     "channels": [["local", "see RadioReference for systems in range"]],
     "note": "jafo already does P25 (LRGVRRS). DMR/NXDN need sdrtrunk/dsd if present."},
    {"key": "ham", "name": "Amateur radio", "cat": "ham", "band": "VHF 144–148 / UHF 420–450",
     "mode": "FM / digital", "decode": "voice", "jafo_ready": True,
     "channels": [["146.520", "2m national calling"], ["446.000", "70cm calling"], ["145.800", "ISS downlink"]],
     "note": "Repeaters, nets, ARES/RACES (active during storms)."},
    {"key": "hf", "name": "HF / shortwave", "cat": "hf", "band": "below 30 MHz",
     "mode": "AM/SSB/CW/digital", "decode": "voice/data", "jafo_ready": False,
     "channels": [["26.965–27.405", "CB"], ["3–30 MHz", "SW broadcast, ham, marine/air HF"]],
     "note": "Needs an upconverter (SpyVerter) or RTL direct-sampling."},
]


@app.route("/api/spectrum-plan")
def api_spectrum_plan():
    loc = _geoip()
    place = ", ".join([x for x in (loc.get("city"), loc.get("region_code") or loc.get("region")) if x]) or "Unknown"
    rr_q = "+".join([x for x in (loc.get("city"), loc.get("region_code"), "scanner", "frequencies") if x])
    radioref = f"https://www.google.com/search?q=radioreference+{rr_q}" if rr_q else "https://www.radioreference.com/db/"
    return jsonify({
        "location": loc,
        "place": place,
        "radioreference_url": radioref,
        "radios": {"airspy": "P25 (LRGVRRS)", "rtl": "ADS-B 1090 MHz"},
        "services": SPECTRUM_CATALOG,
        "generated_at": int(time.time()),
    })


@app.route("/spectrum")
def spectrum_page():
    return render_template("spectrum.html", node_name=NODE_NAME)


SDR_MODES = ["adsb", "acars", "voice", "noaa"]
SDR_SCRIPT = str(Path(__file__).resolve().parents[2] / "scripts" / "sdr-mode.sh")


def _sdr_current_mode() -> str:
    import subprocess
    try:
        out = subprocess.run(["bash", SDR_SCRIPT, "status"],
                             capture_output=True, text=True, timeout=15).stdout
        for line in out.splitlines():
            if line.startswith("MODE="):
                return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return "unknown"


@app.route("/api/sdr-mode", methods=["GET", "POST"])
def api_sdr_mode():
    # Edge-only + owner: switching the radio is a local-operator action.
    if not (_is_edge_node() and _viewer_is_owner(request)):
        abort(404)
    if request.method == "POST":
        import subprocess
        body = request.get_json(silent=True) or {}
        mode = body.get("mode") or request.form.get("mode") or request.args.get("mode")
        if mode not in SDR_MODES:
            return jsonify({"error": "unknown mode"}), 400
        try:
            r = subprocess.run(["sudo", "bash", SDR_SCRIPT, mode],
                               capture_output=True, text=True, timeout=60)
            return jsonify({"ok": r.returncode == 0, "mode": _sdr_current_mode(),
                            "output": (r.stdout + r.stderr)[-400:]})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"mode": _sdr_current_mode(), "modes": SDR_MODES})


# Aircraft lookup for the ACARS detail panel — type/operator (ADSBdb), route
# (ADSBdb callsign), carrier logo (avs.io), best-effort photo (Planespotters).
# All keyless + free. Cached a day (airframe data is static).
_ACLOOKUP_CACHE: dict = {}
_ACLOOKUP_TTL = 86400
IATA_TO_ICAO = {
    "UA": "UAL", "AA": "AAL", "DL": "DAL", "WN": "SWA", "B6": "JBU", "NK": "NKS",
    "F9": "FFT", "AS": "ASA", "HA": "HAL", "G4": "AAY", "FX": "FDX", "5X": "UPS",
    "OO": "SKW", "MQ": "ENY", "OH": "JIA", "YX": "RPA", "9E": "EDV", "AM": "AMX",
    "Y4": "VOI", "VB": "VIV", "4O": "AIJ", "AC": "ACA", "WS": "WJA",
}


try:
    with open(Path(__file__).parent / "data" / "airports.json", encoding="utf-8") as _af:
        AIRPORTS = json.load(_af)   # ICAO -> [lat, lon, iata, name]
except Exception:
    AIRPORTS = {}


def _http_json(url, timeout=10):
    try:
        import requests as _r
        r = _r.get(url, headers={"User-Agent": "jafo-scanner/1.0 (hobby ACARS display)"}, timeout=timeout)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


@app.route("/api/aircraft-lookup")
def api_aircraft_lookup():
    reg = (request.args.get("reg") or "").strip().upper()
    flight = (request.args.get("flight") or "").strip().upper()
    if not reg and not flight:
        return jsonify({})
    key = f"{reg}|{flight}"
    now = int(time.time())
    cached = _ACLOOKUP_CACHE.get(key)
    if cached and now - cached[0] < _ACLOOKUP_TTL:
        return jsonify(cached[1])

    out = {"reg": reg, "flight": flight}
    if reg:
        a = _http_json(f"https://api.adsbdb.com/v0/aircraft/{reg}")
        ac = ((a or {}).get("response") or {}).get("aircraft") or {}
        out["type"] = ac.get("type")
        out["manufacturer"] = ac.get("manufacturer")
        out["operator"] = ac.get("registered_owner")
        out["icao_type"] = ac.get("icao_type")
        # adsbdb bundles a Planespotters photo in this same response — far more
        # reliable than a second round-trip to planespotters.net. Prefer the
        # full-resolution image (the thumbnail is tiny and pixelated).
        full = ac.get("url_photo")
        if full or ac.get("url_photo_thumbnail"):
            out["photo"] = full or ac.get("url_photo_thumbnail")
            out["photo_link"] = full or ac.get("url_photo_thumbnail")

    iata = flight[:2] if (len(flight) >= 3 and flight[:2].isalpha()) else ""
    if iata:
        out["airline_iata"] = iata
        out["logo"] = f"https://pics.avs.io/120/120/{iata}.png"

    if iata in IATA_TO_ICAO:
        callsign = IATA_TO_ICAO[iata] + flight[2:]
        rt = _http_json(f"https://api.adsbdb.com/v0/callsign/{callsign}")
        fr = ((rt or {}).get("response") or {}).get("flightroute") or {}
        out["airline_name"] = (fr.get("airline") or {}).get("name")
        for who in ("origin", "destination"):
            ap = fr.get(who) or {}
            if ap:
                out[who] = {"iata": ap.get("iata_code"), "icao": ap.get("icao_code"),
                            "name": ap.get("name"), "lat": ap.get("latitude"),
                            "lon": ap.get("longitude")}
                out.setdefault("route_source", "flight schedule")

    # Airport codes embedded in the message text (e.g. "...KMFE,KDFW...") describe
    # the leg THIS airframe is actually flying right now — more accurate than the
    # flight number's scheduled route — so they take precedence when present.
    cand = (request.args.get("airports") or "").upper()
    found, seen = [], set()
    for c in re.split(r"[^A-Z0-9]+", cand):
        if 3 <= len(c) <= 4 and c in AIRPORTS and c not in seen:
            seen.add(c)
            a = AIRPORTS[c]
            found.append({"icao": c, "iata": a[2], "name": a[3], "lat": a[0], "lon": a[1]})
        if len(found) >= 2:
            break
    if len(found) >= 2:
        out["origin"], out["destination"] = found[0], found[1]
        out["route_source"] = "message text"

    if reg and "photo" not in out:
        ps = _http_json(f"https://api.planespotters.net/pub/photos/reg/{reg}")
        phs = (ps or {}).get("photos") or []
        if phs:
            p = phs[0]
            out["photo"] = (p.get("thumbnail_large") or p.get("thumbnail") or {}).get("src")
            out["photo_link"] = p.get("link")

    _ACLOOKUP_CACHE[key] = (now, out)
    return jsonify(out)


@app.route("/api/acars")
def api_acars():
    """Recent ACARS messages (populated by jafo-acars when in ACARS mode)."""
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT received_at, freq_mhz, mode, tail, flight, label, block_id, msg_no, text "
            "FROM acars_messages ORDER BY received_at DESC LIMIT 60"
        ).fetchall()
    except sqlite3.Error:
        conn.close()
        return jsonify({"messages": [], "active": False, "count": 0})
    conn.close()
    msgs = [dict(r) for r in rows]
    active = bool(msgs and (int(time.time()) - msgs[0]["received_at"] < 300))
    return jsonify({"messages": msgs, "active": active, "count": len(msgs)})


# -----------------------------------------------------------------------------
# Enhance — re-run a single call's audio through Groq for higher-quality
# transcription. HUB-ONLY: edge nodes refuse this request and tell the
# caller to go to jafo.live. The original (local) transcript is preserved in
# transcript_original so we can always show what was replaced.
#
# Single shared Groq client — created lazily on first hit, reused across all
# subsequent /enhance requests in this gunicorn worker. No per-request client
# spin-up, no key passing through layers, one canonical integration point.
# -----------------------------------------------------------------------------
GROQ_PREMIUM_MODEL = "whisper-large-v3-turbo"
_GROQ_CLIENT = None


def _groq_client():
    """Lazy singleton — first caller wins, subsequent callers reuse."""
    global _GROQ_CLIENT
    if _GROQ_CLIENT is not None:
        return _GROQ_CLIENT
    from common import GROQ_API_KEY
    if not GROQ_API_KEY:
        return None
    from groq import Groq
    _GROQ_CLIENT = Groq(api_key=GROQ_API_KEY, max_retries=1)
    return _GROQ_CLIENT


def _ensure_enhance_columns(conn) -> None:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(calls)")}
    if "transcript_original" not in cols:
        conn.execute("ALTER TABLE calls ADD COLUMN transcript_original TEXT")
    if "transcript_original_model" not in cols:
        conn.execute("ALTER TABLE calls ADD COLUMN transcript_original_model TEXT")
    conn.commit()


@app.route("/api/calls/<int:call_id>/enhance", methods=["POST"])
def call_enhance(call_id: int):
    # Hub-only — edge nodes can't enhance (no Groq key, by design).
    if _is_edge_node():
        hub_url = os.environ.get("JAFO_HUB_URL", "").strip().rstrip("/")
        return jsonify({
            "error": "enhance is hub-only",
            "redirect": f"{hub_url}/api/calls/<id>/enhance" if hub_url else None,
            "hub_url": hub_url or None,
        }), 503

    client = _groq_client()
    if client is None:
        return jsonify({"error": "Groq API key not configured on this hub"}), 503

    conn = get_db()
    _ensure_enhance_columns(conn)

    row = conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
    if not row:
        conn.close()
        abort(404)

    if not row["opus_path"] or row["audio_deleted"]:
        conn.close()
        return jsonify({"error": "audio not available"}), 400

    opus_full = (CALLS_DIR / row["opus_path"]).resolve()
    try:
        opus_full.relative_to(CALLS_DIR.resolve())
    except ValueError:
        conn.close()
        return jsonify({"error": "invalid path"}), 400
    if not opus_full.exists():
        conn.close()
        return jsonify({"error": "audio file missing"}), 410

    # If already enhanced (transcript_model is the premium one), short-circuit
    if (row["transcript_model"] or "").startswith(GROQ_PREMIUM_MODEL):
        conn.close()
        return jsonify({
            "ok": True, "already_enhanced": True,
            "transcript": row["transcript"],
            "transcript_model": row["transcript_model"],
        })

    try:
        with open(opus_full, "rb") as f:
            result = client.audio.transcriptions.create(
                file=(opus_full.name, f.read()),
                model=GROQ_PREMIUM_MODEL,
                prompt=(
                    "Police, fire, and EMS radio dispatch. "
                    "Common terms: 10-4, 10-50, en route, code 3, dispatch, copy, on scene."
                ),
                response_format="verbose_json",
                temperature=0.0,
            )
        new_text = (result.text or "").strip()
    except Exception as e:
        conn.close()
        return jsonify({"error": f"Groq error: {type(e).__name__}: {e}"}), 502

    # Preserve the original (local) transcript before overwriting
    if row["transcript"] and not row["transcript_original"]:
        conn.execute("""
            UPDATE calls
            SET transcript_original = ?, transcript_original_model = ?
            WHERE id = ?
        """, (row["transcript"], row["transcript_model"], call_id))

    conn.execute("""
        UPDATE calls
        SET transcript = ?, transcript_model = ?, transcript_at = ?, transcript_error = NULL
        WHERE id = ?
    """, (new_text, GROQ_PREMIUM_MODEL, int(time.time()), call_id))
    conn.commit()
    conn.close()

    return jsonify({
        "ok": True,
        "call_id": call_id,
        "transcript": new_text,
        "transcript_model": GROQ_PREMIUM_MODEL,
        "previous_model": row["transcript_model"],
    })


# -----------------------------------------------------------------------------
# Talkgroups
# -----------------------------------------------------------------------------
@app.route("/api/talkgroups")
def talkgroups():
    """Flat list of talkgroups with counts. Used for backwards compat."""
    conn = get_db()
    cur = conn.execute("""
        SELECT talkgroup, talkgroup_tag, COUNT(*) AS n
        FROM calls
        WHERE status = 'kept' AND processed_at > strftime('%s', 'now', '-7 day')
        GROUP BY talkgroup, talkgroup_tag
        ORDER BY n DESC
    """)
    out = [dict(r) for r in cur]
    conn.close()
    return jsonify({"talkgroups": out})


@app.route("/api/talkgroup-groups")
def talkgroup_groups():
    """Talkgroups grouped by service-type (Tag) or city/agency (Category).

    Query params:
      group_by    = 'service' (default) | 'category' | 'flat'
      sort        = 'count' (default) | 'alpha'
      window_days = how many days back to count from (default 7)
    """
    group_by = request.args.get("group_by", default="service")
    sort = request.args.get("sort", default="count")
    window_days = max(1, min(request.args.get("window_days", default=7, type=int), 365))

    if group_by not in ("service", "category", "flat"):
        group_by = "service"
    if sort not in ("count", "alpha"):
        sort = "count"

    # Scope the channel list to one node/region (hub multi-node view) so the
    # sidebar only shows LOCAL channels for the node being viewed.
    region_slug = request.args.get("region")
    node_slug   = request.args.get("node")
    scope_sql, scope_params = "", []
    if region_slug:
        scope_sql += " AND region_id = (SELECT id FROM regions WHERE slug = ?)"
        scope_params.append(region_slug)
    if node_slug:
        scope_sql += " AND node_id = (SELECT id FROM nodes WHERE slug = ?)"
        scope_params.append(node_slug)
    scoped = bool(region_slug or node_slug)

    # Pick the region whose talkgroup names to use. A node page passes ?node=
    # only, so resolve its region for naming (GATRRS names for the Austin node).
    meta_region = region_slug
    if node_slug and not meta_region:
        _c = get_db()
        _r = _c.execute(
            "SELECT r.slug FROM nodes n JOIN regions r ON r.id = n.region_id WHERE n.slug = ?",
            (node_slug,)).fetchone()
        _c.close()
        meta_region = _r["slug"] if _r else None

    meta = load_talkgroup_metadata(meta_region)
    overrides = load_overrides()
    # TGs explicitly defined in the conventional CSVs (e.g. GMRS) — these
    # should appear in the sidebar even with n=0 so the user can see the
    # section is wired up before the first call lands. Skip when scoped to a
    # node/region — those seed channels are specific to the primary node.
    seeded_tgs: dict[int, dict] = {}
    if not scoped:
        for extra in EXTRA_TALKGROUPS_CSVS:
            seeded_tgs.update(_read_tg_csv(extra))

    conn = get_db()
    cur = conn.execute(
        f"""
        SELECT talkgroup, talkgroup_tag, COUNT(*) AS n
        FROM calls
        WHERE status = 'kept' AND processed_at > strftime('%s', 'now', ?){scope_sql}
        GROUP BY talkgroup, talkgroup_tag
        """,
        (f"-{window_days} day", *scope_params),
    )
    rows = [dict(r) for r in cur]
    conn.close()

    # Decorate each row with metadata. User overrides win over the CSV — so
    # once someone names a previously-unknown talkgroup (e.g. tg-62037 → "RGV
    # K9 dispatch") via the editor, it leaves the "(uncategorized)" bucket
    # and appears under the assigned service type.
    decorated = []
    seen_tg_ids = set()
    for r in rows:
        m = meta.get(r["talkgroup"], {})
        ov = overrides.get(r["talkgroup"], {})
        seen_tg_ids.add(r["talkgroup"])
        display = ov.get("display_name") or r["talkgroup_tag"] or m.get("alpha_tag") or f"tg-{r['talkgroup']}"
        service = ov.get("service_type") or m.get("tag", "")
        city    = ov.get("city")         or m.get("category", "")
        decorated.append({
            "talkgroup": r["talkgroup"],
            "talkgroup_tag": display,
            "tag": service,    # service type
            "category": city,  # city/agency
            "description": m.get("description", ""),
            "mode": m.get("mode", ""),
            "n": r["n"],
        })

    # Seed conventional-CSV talkgroups (e.g. GMRS) that haven't yet been heard,
    # so the section appears immediately rather than waiting for the first call.
    for tg, m in seeded_tgs.items():
        if tg in seen_tg_ids:
            continue
        decorated.append({
            "talkgroup": tg,
            "talkgroup_tag": m.get("alpha_tag") or f"tg-{tg}",
            "tag": m.get("tag", ""),
            "category": m.get("category", ""),
            "description": m.get("description", ""),
            "mode": m.get("mode", ""),
            "n": 0,
        })

    # Sort within group
    def sort_key(item):
        if sort == "alpha":
            return (item["talkgroup_tag"] or "").lower()
        return -item["n"]  # descending count

    if group_by == "flat":
        decorated.sort(key=sort_key)
        return jsonify({
            "groups": [{
                "name": "All",
                "key": "all",
                "total": sum(d["n"] for d in decorated),
                "talkgroups": decorated,
            }],
            "group_by": group_by,
            "sort": sort,
        })

    field = "tag" if group_by == "service" else "category"
    buckets: dict[str, list] = defaultdict(list)
    for d in decorated:
        key = d[field] or "(uncategorized)"
        buckets[key].append(d)

    # Sort talkgroups within each bucket
    groups = []
    for name, items in buckets.items():
        items.sort(key=sort_key)
        groups.append({
            "name": name,
            "key": name,
            "total": sum(i["n"] for i in items),
            "talkgroups": items,
        })

    # Sort the buckets themselves
    if sort == "alpha":
        groups.sort(key=lambda g: (g["name"] == "(uncategorized)", g["name"].lower()))
    else:
        groups.sort(key=lambda g: -g["total"])

    return jsonify({"groups": groups, "group_by": group_by, "sort": sort})


@app.route("/api/talkgroups/all")
def talkgroups_all():
    """Full talkgroup roster for the editor: CSV defaults merged with overrides + counts."""
    csv_meta = load_talkgroup_metadata()
    overrides = load_overrides()

    # Per-talkgroup call counts (last 7 days, kept calls only)
    conn = get_db()
    cur = conn.execute("""
        SELECT talkgroup, COUNT(*) AS n, MAX(start_time) AS last_seen
        FROM calls
        WHERE status = 'kept' AND processed_at > strftime('%s', 'now', '-7 day')
        GROUP BY talkgroup
    """)
    counts = {r["talkgroup"]: dict(r) for r in cur}
    conn.close()

    # Union of all known talkgroups (CSV ∪ overrides ∪ ones we've seen on the air)
    all_tgs = set(csv_meta.keys()) | set(overrides.keys()) | set(counts.keys())

    out = []
    for tg in sorted(all_tgs):
        csv = csv_meta.get(tg, {})
        ov = overrides.get(tg, {})
        cnt = counts.get(tg, {})

        city = ov.get("city") or csv.get("category") or ""
        service_type = ov.get("service_type") or csv.get("tag") or ""

        if ov.get("lat") is not None and ov.get("lng") is not None:
            lat, lng = ov["lat"], ov["lng"]
        else:
            (lat, lng), matched = lookup_city_coord(city)
            if not matched:
                lat = lng = None  # signal "auto-derived to RGV center"

        out.append({
            "talkgroup": tg,
            "name": ov.get("display_name") or csv.get("alpha_tag") or f"tg-{tg}",
            "csv_alpha_tag": csv.get("alpha_tag", ""),
            "csv_category": csv.get("category", ""),
            "csv_tag": csv.get("tag", ""),
            "description": csv.get("description", ""),
            "mode": csv.get("mode", ""),
            "city": city,
            "service_type": service_type,
            "icon": ov.get("icon", "") or "",
            "link_url": ov.get("link_url", "") or "",
            "lat": lat,
            "lng": lng,
            "notes": ov.get("notes", ""),
            "is_overridden": tg in overrides,
            "calls_7d": cnt.get("n", 0),
            "last_seen": cnt.get("last_seen"),
        })

    return jsonify({
        "talkgroups": out,
        "available_cities": sorted(CITY_COORDS.keys()),
        "icon_choices": [
            {"id": k, "emoji": e, "label": l} for (k, e, l) in ICON_CHOICES
        ],
    })


@app.route("/api/talkgroups/<int:tg>", methods=["PUT"])
def talkgroups_update(tg: int):
    """Insert or update an override for one talkgroup."""
    body = request.get_json(force=True, silent=True) or {}
    fields = {
        "display_name": body.get("name") or None,
        "city":         body.get("city") or None,
        "service_type": body.get("service_type") or None,
        "icon":         body.get("icon") or None,
        "logo_url":     None,  # logo feature removed; always cleared
        "link_url":     (body.get("link_url") or "").strip() or None,
        "lat":          body.get("lat"),
        "lng":          body.get("lng"),
        "notes":        body.get("notes") or None,
    }

    # Basic URL hygiene — only allow http(s) so we don't open ourselves to javascript: URIs
    v = fields["link_url"]
    if v and not (v.startswith("http://") or v.startswith("https://")):
        fields["link_url"] = None

    # Coerce numeric-ish empty strings to None
    for k in ("lat", "lng"):
        v = fields[k]
        if v == "" or v is None:
            fields[k] = None
        else:
            try:
                fields[k] = float(v)
            except (TypeError, ValueError):
                fields[k] = None

    # If everything is None, delete the override row instead of writing empties
    conn = get_db()
    if all(v is None for v in fields.values()):
        conn.execute("DELETE FROM talkgroup_overrides WHERE talkgroup = ?", (tg,))
    else:
        conn.execute("""
            INSERT INTO talkgroup_overrides
              (talkgroup, display_name, city, service_type, icon, logo_url, link_url,
               lat, lng, notes, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(talkgroup) DO UPDATE SET
              display_name = excluded.display_name,
              city         = excluded.city,
              service_type = excluded.service_type,
              icon         = excluded.icon,
              logo_url     = excluded.logo_url,
              link_url     = excluded.link_url,
              lat          = excluded.lat,
              lng          = excluded.lng,
              notes        = excluded.notes,
              updated_at   = excluded.updated_at
        """, (
            tg, fields["display_name"], fields["city"], fields["service_type"],
            fields["icon"], fields["logo_url"], fields["link_url"],
            fields["lat"], fields["lng"], fields["notes"], int(time.time()),
        ))
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "talkgroup": tg})


@app.route("/api/incident-types")
def incident_types():
    conn = get_db()
    cur = conn.execute("""
        SELECT incident_type, COUNT(*) AS n
        FROM calls
        WHERE incident_type IS NOT NULL
          AND enriched_at > strftime('%s', 'now', '-7 day')
        GROUP BY incident_type
        ORDER BY n DESC
    """)
    out = [dict(r) for r in cur]
    conn.close()
    return jsonify({"incident_types": out})


# -----------------------------------------------------------------------------
# Search — FTS5
# -----------------------------------------------------------------------------
@app.route("/api/search")
def search():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"calls": [], "total": 0, "query": ""})

    limit = min(request.args.get("limit", default=50, type=int), 200)

    conn = get_db()
    safe = q.replace('"', '""')
    fts_q = f'"{safe}"' if " " in safe else safe
    tg_meta = load_talkgroup_metadata()
    overrides = load_overrides()

    try:
        cur = conn.execute("""
            SELECT calls.*, bm25(calls_fts) AS rank
            FROM calls_fts
            JOIN calls ON calls.id = calls_fts.rowid
            WHERE calls_fts MATCH ?
            ORDER BY rank
            LIMIT ?
        """, (fts_q, limit))
        rows = [call_row_to_dict(r, tg_meta, overrides) for r in cur]
    except sqlite3.OperationalError:
        like = f"%{q}%"
        cur = conn.execute("""
            SELECT * FROM calls
            WHERE transcript LIKE ? OR incident_summary LIKE ? OR incident_location LIKE ?
            ORDER BY start_time DESC LIMIT ?
        """, (like, like, like, limit))
        rows = [call_row_to_dict(r, tg_meta, overrides) for r in cur]

    conn.close()
    return jsonify({"calls": rows, "total": len(rows), "query": q})


# -----------------------------------------------------------------------------
# Audio streaming
#
# Bug fix: opus files must be served with the right MIME type or browsers
# (especially Chrome/Edge) refuse to seek and cut playback off mid-file.
# Our .opus files are actually OGG-container Opus, so the correct MIME is
# "audio/ogg" with codec hint. Some browsers also need conditional=True for
# byte-range requests so the audio element can scrub correctly.
# -----------------------------------------------------------------------------
def _audio_serve_allowed(rel_path: str) -> bool:
    """Hub access control for raw audio. Audio on jafo.live is private to its
    supplier: allowed only for admin, the owning node's token, or a valid share
    grant covering that call. The edge (jafo.local) is the local operator's own
    machine, so it serves freely."""
    if _is_edge_node():
        return True
    if _admin_ok(request):
        return True
    conn = get_db()
    try:
        row = conn.execute("SELECT id, node_id FROM calls WHERE opus_path = ?",
                           (rel_path,)).fetchone()
    finally:
        conn.close()
    if not row:
        return False  # unknown path: deny rather than leak
    paid_ok = True
    if not _is_edge_node():
        import billing   # with JAFO_PAYWALL on, browsing audio is a Plus feature
        paid_ok = billing.level(request) >= 1
    if PUBLIC_AUDIO and paid_ok:
        pub = get_db()
        try:
            ok = pub.execute("SELECT enriched_v2_at IS NOT NULL FROM calls WHERE id = ?", (row["id"],)).fetchone()
        finally:
            pub.close()
        if ok and ok[0]:
            return True
    nid = _node_id_from_token(request)
    if nid is not None and nid == row["node_id"]:
        return True
    return _grant_covers_call(_grant_for(request), row["id"])


def _node_auth_headers() -> dict:
    """Authorization header carrying this edge's node token. Sent on hub API
    calls that must return the node's OWN private audio info (opus_path)."""
    tok = os.environ.get("JAFO_NODE_TOKEN", "").strip()
    return {"Authorization": f"Bearer {tok}"} if tok else {}


def _proxy_hub_audio(rel_path: str):
    """Edge fallback: the call's audio isn't on this Pi (aged out / hub-only), so
    stream it from the hub, authenticating with our node token so the hub's
    access control lets us in. Keeps the token server-side, never in the browser."""
    hub_url = os.environ.get("JAFO_HUB_URL", "").strip().rstrip("/")
    node_token = os.environ.get("JAFO_NODE_TOKEN", "").strip()
    if not hub_url or not node_token:
        abort(404)
    try:
        import requests as _r
        headers = {"Authorization": f"Bearer {node_token}"}
        rng = request.headers.get("Range")
        if rng:
            headers["Range"] = rng
        upstream = _r.get(f"{hub_url}/audio/{rel_path}", headers=headers,
                          stream=True, timeout=15)
    except Exception as e:
        print(f"[audio-proxy] hub fetch failed: {e}", file=sys.stderr)
        abort(502)
    if upstream.status_code not in (200, 206):
        abort(upstream.status_code if upstream.status_code in (403, 404) else 502)
    from flask import Response
    passthru = {k: v for k, v in upstream.headers.items()
                if k.lower() in ("content-type", "content-length", "content-range",
                                 "accept-ranges")}
    return Response(upstream.iter_content(chunk_size=65536),
                    status=upstream.status_code, headers=passthru)


@app.route("/audio/<path:rel_path>")
def audio(rel_path: str):
    if ".." in rel_path or rel_path.startswith("/"):
        abort(400)
    full = (CALLS_DIR / rel_path).resolve()
    try:
        full.relative_to(CALLS_DIR.resolve())
    except ValueError:
        abort(400)

    if not full.exists():
        # On the edge, the file may have aged out locally but still live on the
        # hub — proxy it (authenticated). On the hub, a missing file is a 404.
        if _is_edge_node():
            return _proxy_hub_audio(rel_path)
        abort(404)

    # Private audio: only the supplier (or admin, or a valid share link) may hear it.
    if not _audio_serve_allowed(rel_path):
        abort(403)

    # OGG-container Opus — works in every modern browser, supports range seeks.
    response = send_file(
        full,
        mimetype="audio/ogg",
        conditional=True,  # honor If-Range / Range headers
        as_attachment=False,
    )
    # Hint the browser this is seekable
    response.headers["Accept-Ranges"] = "bytes"
    # Private: do not let shared CDNs/proxies cache supplier audio.
    response.headers["Cache-Control"] = "private, max-age=3600"
    return response


# =============================================================================
# Ingest endpoint — Pi nodes POST captured calls here.
# Auth: Bearer <token>. Token's sha256 hash matches a row in `nodes`.
# Each upload: multipart with `audio` file + `metadata` JSON form field.
# Idempotent: dedup by (node_id, content_hash).
# =============================================================================
@app.route("/api/ingest/cell-sites", methods=["POST"])
def api_ingest_cell_sites():
    """Edge nodes POST a snapshot of their cell_sites table here every few
    minutes. The hub upserts each row, tagging it with the originating
    node_id so future multi-tenant filtering works out.

    Request body: JSON object {"sites": [<row>, ...]} where each row has
    the same shape as the edge's cell_sites table (site_key, rat, mcc,
    mnc, cell_id, pci, earfcn, band, operator, first_seen_at,
    last_seen_at, last_rsrp_dbm, obs_count, lat, lng, geo_source,
    asr_number, notes).

    Auth: Bearer <node token> — same scheme as /api/ingest for calls.
    """
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return jsonify({"error": "missing bearer token"}), 401
    token = auth[7:].strip()
    if not token:
        return jsonify({"error": "empty token"}), 401
    token_hash = hashlib.sha256(token.encode()).hexdigest()

    try:
        body = request.get_json(force=True) or {}
    except Exception:
        return jsonify({"error": "body must be JSON"}), 400
    sites = body.get("sites") or []
    if not isinstance(sites, list):
        return jsonify({"error": "sites must be a list"}), 400

    conn = get_db()
    try:
        node = conn.execute(
            "SELECT id, status FROM nodes WHERE token_hash = ?", (token_hash,)
        ).fetchone()
        if not node:
            return jsonify({"error": "unknown token"}), 403
        if node["status"] != "active":
            return jsonify({"error": "node disabled"}), 403

        upserts = 0
        for s in sites:
            if not isinstance(s, dict) or not s.get("site_key"):
                continue
            existing = conn.execute(
                "SELECT id FROM cell_sites WHERE site_key = ? AND (node_id = ? OR node_id IS NULL)",
                (s["site_key"], node["id"])
            ).fetchone()
            if existing:
                conn.execute("""
                    UPDATE cell_sites
                    SET rat            = COALESCE(?, rat),
                        mcc            = COALESCE(?, mcc),
                        mnc            = COALESCE(?, mnc),
                        cell_id        = COALESCE(?, cell_id),
                        pci            = COALESCE(?, pci),
                        earfcn         = COALESCE(?, earfcn),
                        band           = COALESCE(?, band),
                        operator       = COALESCE(?, operator),
                        first_seen_at  = COALESCE(first_seen_at, ?),
                        last_seen_at   = MAX(COALESCE(last_seen_at, 0), COALESCE(?, 0)),
                        last_rsrp_dbm  = COALESCE(?, last_rsrp_dbm),
                        obs_count      = COALESCE(?, obs_count),
                        lat            = COALESCE(?, lat),
                        lng            = COALESCE(?, lng),
                        geo_source     = COALESCE(?, geo_source),
                        asr_number     = COALESCE(?, asr_number),
                        notes          = COALESCE(?, notes),
                        node_id        = ?
                    WHERE id = ?
                """, (s.get("rat"), s.get("mcc"), s.get("mnc"), s.get("cell_id"),
                      s.get("pci"), s.get("earfcn"), s.get("band"), s.get("operator"),
                      s.get("first_seen_at"), s.get("last_seen_at"),
                      s.get("last_rsrp_dbm"), s.get("obs_count"),
                      s.get("lat"), s.get("lng"),
                      s.get("geo_source"), s.get("asr_number"), s.get("notes"),
                      node["id"], existing["id"]))
            else:
                conn.execute("""
                    INSERT INTO cell_sites
                        (site_key, rat, mcc, mnc, cell_id, pci, earfcn, band,
                         operator, first_seen_at, last_seen_at, last_rsrp_dbm,
                         obs_count, lat, lng, geo_source, asr_number, notes, node_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (s.get("site_key"), s.get("rat"), s.get("mcc"), s.get("mnc"),
                      s.get("cell_id"), s.get("pci"), s.get("earfcn"), s.get("band"),
                      s.get("operator"), s.get("first_seen_at"), s.get("last_seen_at"),
                      s.get("last_rsrp_dbm"), s.get("obs_count"),
                      s.get("lat"), s.get("lng"),
                      s.get("geo_source"), s.get("asr_number"), s.get("notes"),
                      node["id"]))
            upserts += 1

        conn.execute("UPDATE nodes SET last_seen_at = ? WHERE id = ?",
                     (int(time.time()), node["id"]))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "upserts": upserts})


@app.route("/api/ingest", methods=["POST"])
def api_ingest():
    from datetime import datetime, timezone

    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return jsonify({"error": "missing bearer token"}), 401
    token = auth[7:].strip()
    if not token:
        return jsonify({"error": "empty token"}), 401

    token_hash = hashlib.sha256(token.encode()).hexdigest()

    audio_file = request.files.get("audio")
    metadata_str = request.form.get("metadata")
    if not audio_file or not metadata_str:
        return jsonify({"error": "missing audio or metadata"}), 400
    try:
        metadata = json.loads(metadata_str)
    except Exception:
        return jsonify({"error": "metadata not valid JSON"}), 400

    audio_bytes = audio_file.read()
    if not audio_bytes:
        return jsonify({"error": "empty audio"}), 400
    content_hash = hashlib.sha256(audio_bytes).hexdigest()

    conn = get_db()
    try:
        node = conn.execute(
            "SELECT id, slug, region_id, status FROM nodes WHERE token_hash = ?",
            (token_hash,)
        ).fetchone()
        if not node:
            return jsonify({"error": "unknown token"}), 403
        if node["status"] != "active":
            return jsonify({"error": "node disabled"}), 403

        region_row = conn.execute(
            "SELECT slug FROM regions WHERE id = ?", (node["region_id"],)
        ).fetchone()
        if not region_row:
            return jsonify({"error": "node has no region"}), 500

        # Dedup by (node, content_hash) — Pi can retry safely
        existing = conn.execute(
            "SELECT id FROM calls WHERE node_id = ? AND content_hash = ?",
            (node["id"], content_hash)
        ).fetchone()
        if existing:
            conn.execute("UPDATE nodes SET last_seen_at = ? WHERE id = ?",
                         (int(time.time()), node["id"]))
            conn.commit()
            return jsonify({"ok": True, "deduped": True, "call_id": existing["id"]})

        # Save audio under <region>/<node>/<YYYY-MM-DD>/<filename>
        start_time = int(metadata.get("start_time") or time.time())
        date_str = datetime.fromtimestamp(start_time, tz=timezone.utc).strftime("%Y-%m-%d")
        rel_dir = Path(region_row["slug"]) / node["slug"] / date_str
        full_dir = CALLS_DIR / rel_dir
        full_dir.mkdir(parents=True, exist_ok=True)

        tg = metadata.get("talkgroup", 0) or 0
        fname = f"{start_time}-{tg}-{content_hash[:8]}.opus"
        out_path = full_dir / fname
        out_path.write_bytes(audio_bytes)
        rel_path = str(rel_dir / fname)

        # Edge-supplied transcript (Phase 6: local-primary). The hub's
        # transcriber will only re-run Groq if transcript ends up NULL.
        edge_transcript       = metadata.get("transcript")
        edge_transcript_model = metadata.get("transcript_model")
        edge_transcript_at    = metadata.get("transcript_at")
        edge_transcript_error = metadata.get("transcript_error")

        cur = conn.execute("""
            INSERT INTO calls (
                opus_path, talkgroup, talkgroup_tag, start_time, duration_sec, speech_sec,
                status, processed_at, metadata_json,
                transcript, transcript_model, transcript_at, transcript_error,
                node_id, region_id, content_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            rel_path,
            metadata.get("talkgroup"),
            metadata.get("talkgroup_tag"),
            start_time,
            metadata.get("duration_sec"),
            metadata.get("speech_sec"),
            metadata.get("status") or "kept",
            int(time.time()),
            metadata.get("metadata_json") or metadata_str,
            edge_transcript,
            edge_transcript_model,
            edge_transcript_at,
            edge_transcript_error,
            node["id"],
            node["region_id"],
            content_hash,
        ))
        call_id = cur.lastrowid

        conn.execute("UPDATE nodes SET last_seen_at = ? WHERE id = ?",
                     (int(time.time()), node["id"]))
        conn.commit()

        return jsonify({
            "ok": True, "call_id": call_id, "deduped": False,
            "path": rel_path, "node": node["slug"], "region": region_row["slug"],
        })
    finally:
        conn.close()


# =============================================================================
# News-style story synthesis
#
# Cluster recently-enriched calls by (talkgroup, incident_type, 15-min bucket),
# rank, and use Claude Haiku to write a one-paragraph news brief per cluster.
# A background thread (one elected leader across all gunicorn workers via a
# file lock) refreshes every 5 minutes; the web endpoints just read the table.
# =============================================================================
STORIES_DDL = """
CREATE TABLE IF NOT EXISTS stories (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    cluster_key       TEXT UNIQUE,
    title             TEXT,
    body              TEXT,
    severity          TEXT,
    talkgroup         INTEGER,
    talkgroup_tag     TEXT,
    primary_call_id   INTEGER,
    related_call_ids  TEXT,
    score             REAL,
    created_at        INTEGER,
    last_call_at      INTEGER,
    views             INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_stories_score   ON stories(score DESC, last_call_at DESC);
CREATE INDEX IF NOT EXISTS idx_stories_created ON stories(created_at);
"""

# Aggregate digests — one synthesized roundup per closed time block (the IG
# "Story" feed). Independent of the per-incident stories table.
DIGESTS_DDL = """
CREATE TABLE IF NOT EXISTS digests (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    block_key     TEXT UNIQUE,          -- "<block_sec>-<block_start>"
    block_sec     INTEGER,
    block_start   INTEGER,
    block_end     INTEGER,
    title         TEXT,                 -- social headline (may include emoji)
    script        TEXT,                 -- TTS-ready roundup body
    caption       TEXT,                 -- social caption: emoji + hashtags
    caption_tts   TEXT,                 -- caption sans emoji/hashtags
    sources       TEXT,
    story_ids     TEXT,                 -- json list of included story ids
    story_count   INTEGER,
    confidence    TEXT,
    runtime_sec   INTEGER,
    model         TEXT,
    generated_at  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_digests_block ON digests(block_sec, block_start);
"""


def ensure_digests_table() -> None:
    conn = get_db()
    conn.executescript(DIGESTS_DDL)
    conn.commit()
    conn.close()


# Share grants — the explicit "owner shared this" capability. Audio on the hub
# (jafo.live) is private by default; a grant is an unguessable token, minted by
# the owning node (or admin), that unlocks audio for ONE call or story so it can
# be shared as a link. No grant + not owner/admin = no audio (403).
SHARE_GRANTS_DDL = """
CREATE TABLE IF NOT EXISTS share_grants (
    token        TEXT PRIMARY KEY,        -- urlsafe random; the shareable secret
    kind         TEXT NOT NULL,           -- 'call' | 'story'
    target_id    INTEGER NOT NULL,
    created_by   TEXT,                    -- 'admin' or node slug
    created_at   INTEGER,
    expires_at   INTEGER,                 -- NULL = no expiry
    revoked      INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_share_grants_target ON share_grants(kind, target_id);
-- /audio access control looks up the owning call by opus_path on every play.
CREATE INDEX IF NOT EXISTS idx_calls_opus_path ON calls(opus_path);
"""


def ensure_share_grants_table() -> None:
    conn = get_db()
    conn.executescript(SHARE_GRANTS_DDL)
    conn.commit()
    conn.close()


_STORY_EXTRA_COLS = [
    ("views",             "INTEGER DEFAULT 0"),
    # News anchor script (Claude Sonnet) — see _synthesize_news_script.
    ("news_script",       "TEXT"),     # ready-to-read broadcast body
    ("news_slug",         "TEXT"),     # short slug line
    ("news_title",        "TEXT"),     # social-ready headline (may include emoji)
    ("news_caption",      "TEXT"),     # social caption: emojis + hashtags, tone-matched
    ("news_caption_tts",  "TEXT"),     # caption sans emoji/hashtags, TTS-friendly
    ("news_sources",      "TEXT"),     # "Talkgroup · N transmissions · HH:MM–HH:MM"
    ("news_confidence",   "TEXT"),     # high | medium  (strict gate omits low)
    ("news_runtime_sec",  "INTEGER"),  # estimated read time
    ("news_model",        "TEXT"),     # model that wrote it
    ("news_generated_at", "INTEGER"),
    ("is_fun",            "INTEGER DEFAULT 0"),  # 1 = light "sprinkled-in" story, not an emergency
    # Child-safety gate: 'held' stories are kept out of every public feed until a
    # human approves them. NULL/'released' = public; 'approved' = released after
    # review; 'denied' = archived (/news/denied), never public.
    ("moderation_status", "TEXT"),
    ("moderation_reason", "TEXT"),
    ("moderation_at",     "INTEGER"),
]

# Stories visible in public feeds: not held, not denied.
_FEED_VISIBLE = "(moderation_status IS NULL OR moderation_status IN ('released','approved'))"


def _ensure_stories_views_col() -> None:
    """Idempotently add the stories columns introduced after the table's
    original DDL (views + the news-script fields). Named for back-compat with
    its original single-column purpose."""
    try:
        conn = get_db()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(stories)")}
        for name, defn in _STORY_EXTRA_COLS:
            if name not in cols:
                conn.execute(f"ALTER TABLE stories ADD COLUMN {name} {defn}")
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[stories] column migration: {e}", file=sys.stderr)

STORY_REFRESH_INTERVAL_SEC = 300         # 5 min
STORY_LOOKBACK_HOURS       = 12
STORY_BUCKET_SEC           = 15 * 60     # 15-min cluster window
STORY_MAX_NEW_PER_PASS     = 6           # cap Claude calls per refresh
STORY_RETENTION_HOURS      = 14 * 24    # 14 days — share URLs stay alive this long
STORY_KEEP_MAX             = 16          # how many top stories to keep + serve
NEWS_FEED_LIMIT            = 24          # /news cards shown (a touch above KEEP_MAX so sprinkled-in fun stories aren't culled by critical ones)
# So the feed isn't wall-to-wall emergencies: roughly every 30 min, promote one
# light, non-critical cluster to a story (the otter plays it for fun). 0 disables.
FUN_STORY_INTERVAL_SEC     = int(os.environ.get("JAFO_FUN_STORY_INTERVAL_SEC", str(30 * 60)))
FUN_STORY_MAX_ATTEMPTS     = 3           # candidate clusters to try before giving up (bounds LLM cost)
FUN_MAX_WORDS              = int(os.environ.get("JAFO_FUN_MAX_WORDS", "75"))   # light segment ~30s
# A promoted light/fun story is low-severity by nature, so its raw score could
# never out-rank medical/incident traffic and win a posting block. Give every
# fun story a fixed, competitive-but-not-dominant score so the otter actually
# gets to post a light segment now and then — it still loses to a real fire,
# chase, or a genuine medical surge. 0 = use the cluster's raw score instead.
FUN_STORY_SCORE            = float(os.environ.get("JAFO_FUN_STORY_SCORE", "1.8"))
# Topic balance (the :30 highlight posts the single highest-SCORE story per
# block, so scoring is what decides which incident the otter leads with).
# Medical/EMS is important but dominates on sheer call volume, so it carries a
# gentle score penalty; high-impact incidents (fire, pursuit, rescue, hazmat,
# weather) get a small boost. Both tunable via env — set MEDICAL_MULT=1.0 to
# disable the penalty.
SCORE_MEDICAL_MULT         = float(os.environ.get("JAFO_SCORE_MEDICAL_MULT", "0.7"))
SCORE_IMPACT_MULT          = float(os.environ.get("JAFO_SCORE_IMPACT_MULT", "1.2"))
_MEDICAL_TYPE_HINTS = ("medical", "ems", "ambulance", "patient", "sick person",
                       "overdose", "cardiac", "respiratory", "seizure", "fall ",
                       "diabetic", "stroke", "unconscious", "mva with injur")
_IMPACT_TYPE_HINTS  = ("fire", "structure", "pursuit", "chase", "rescue",
                       "hazmat", "hazardous", "shooting", "shots fired", "weather",
                       "flood", "storm", "swat", "barricade", "explosion",
                       "active shooter", "wildfire", "gas leak")
STORIES_LOCK_PATH          = "/tmp/jafo-stories-leader.lock"
STORY_MODEL                = "claude-haiku-4-5-20251001"
# Aggregate digest ("IG Story"): one synthesized roundup of all newsworthy
# activity in a closed time block. Generated forward-only (last few closed
# blocks) so there's no historical backfill cost spike on deploy.
DIGEST_BLOCK_SEC           = int(os.environ.get("JAFO_DIGEST_BLOCK_SEC", str(20 * 60)))
DIGEST_ENABLED             = os.environ.get("JAFO_DIGEST_ENABLED", "true").strip().lower() in ("1", "true", "yes")
# The 20-min Story digest is no longer posted (IG Stories now come from the
# single best-story /api/news/posts feed), so its generation is OFF by default —
# it was burning a Groq call every 20 min for nothing. Flip to 1 to revive it.
DIGEST_20M_ENABLED         = os.environ.get("JAFO_DIGEST_20M_ENABLED", "0").strip().lower() in ("1", "true", "yes")
DIGEST_MAX_NEW_PER_PASS    = 2           # bound Sonnet calls per leader pass
DIGEST_LOOKBACK_BLOCKS     = 2           # only digest the last N closed blocks lacking one
DIGEST_MAX_WORDS           = int(os.environ.get("JAFO_DIGEST_MAX_WORDS", "110"))   # ~44s read
# Hourly "rundown" for the reels/posts feed: one aggregate roundup per 60-min
# block, longer than the 20-min Story digest — a fuller read that still lands
# under 90 seconds (210 words / 2.5 wps ≈ 84s, with margin under the cap).
RUNDOWN_BLOCK_SEC          = int(os.environ.get("JAFO_RUNDOWN_BLOCK_SEC", str(60 * 60)))
RUNDOWN_MAX_WORDS          = int(os.environ.get("JAFO_RUNDOWN_MAX_WORDS", "210"))   # <90s read
RUNDOWN_MAX_ITEMS          = int(os.environ.get("JAFO_RUNDOWN_MAX_ITEMS", "14"))    # source stories to summarize

# News anchor script generation. Hybrid backend (cost + credit resilience):
# the once-hourly RUNDOWN stays on premium Claude Sonnet, while the high-volume
# per-story scripts and the short 20-min digests run on cheaper Groq (a separate
# billing pool). This keeps /news alive even when the Anthropic balance is zero.
# Each leg is independently overridable via env to 'groq' or 'anthropic'.
NEWS_MODEL                 = os.environ.get("JAFO_NEWS_MODEL", "claude-sonnet-4-6").strip()
NEWS_GROQ_MODEL            = os.environ.get("JAFO_NEWS_GROQ_MODEL", "qwen/qwen3.8-27b").strip()
NEWS_SCRIPT_BACKEND        = os.environ.get("JAFO_NEWS_SCRIPT_BACKEND",  "groq").strip().lower()       # per-story anchor scripts
NEWS_DIGEST_BACKEND        = os.environ.get("JAFO_NEWS_DIGEST_BACKEND",  "groq").strip().lower()       # short 20-min IG-Story digests
NEWS_RUNDOWN_BACKEND       = os.environ.get("JAFO_NEWS_RUNDOWN_BACKEND", "anthropic").strip().lower()  # hourly <90s reels rundown
NEWS_MAX_TOKENS            = 700
# Stories read like a full ~35-45s broadcast package. At an anchor pace of ~2.5
# words/sec (≈150 wpm) that's ~110 words; we HARD-trim to the budget so a long
# generation can't run away. Bump JAFO_NEWS_MAX_WORDS to lengthen, lower to clip.
NEWS_MAX_WORDS             = int(os.environ.get("JAFO_NEWS_MAX_WORDS", "110"))
NEWS_WORDS_PER_SEC         = 2.5
# Strict "no guessing" confidence gate. transcript_confidence is the mean
# segment avg_logprob (closer to 0 = more confident); transcript_no_speech is
# the max no_speech_prob. A cluster must contain at least one substantive
# (non-boring) transmission that clears BOTH bars before we write a script.
NEWS_MIN_CONFIDENCE        = float(os.environ.get("JAFO_NEWS_MIN_CONFIDENCE", "-1.5"))
NEWS_MAX_NO_SPEECH         = float(os.environ.get("JAFO_NEWS_MAX_NO_SPEECH", "0.6"))

SEVERITY_WEIGHT = {"critical": 4.0, "high": 3.0, "medium": 2.0, "low": 1.0, "unknown": 0.5}
BORING_INCIDENT_TYPES = {
    "radio_chatter", "radio chatter", "Radio Chatter",
    "status_update", "Status Update",
}


def ensure_stories_table() -> None:
    conn = get_db()
    conn.executescript(STORIES_DDL)
    conn.commit()
    conn.close()
    _ensure_stories_views_col()   # add views + news-script columns on older DBs


# Story-synth backend: same env vars as the enricher. Default 'ollama'.
_STORY_BACKEND = os.environ.get("JAFO_LLM_BACKEND", "ollama").strip().lower()
_STORY_MODEL_OLLAMA = os.environ.get("JAFO_LLM_MODEL", "gemma2:2b").strip()
_STORY_OLLAMA_HOST  = os.environ.get("JAFO_LLM_HOST", "http://127.0.0.1:11434").strip().rstrip("/")

_claude_client = None
def _claude():
    global _claude_client
    if _claude_client is not None:
        return _claude_client
    if not ANTHROPIC_API_KEY:
        return None
    try:
        from anthropic import Anthropic
        _claude_client = Anthropic(api_key=ANTHROPIC_API_KEY)
        return _claude_client
    except ImportError:
        return None


def _ollama_chat_json(system: str, user: str, model: str, num_predict: int = 400) -> dict | None:
    """Hit local Ollama with format='json'. Returns parsed dict or None on error."""
    import requests
    try:
        r = requests.post(
            f"{_STORY_OLLAMA_HOST}/api/chat",
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user",   "content": user},
                ],
                "format": "json",
                "stream": False,
                "options": {"temperature": 0, "num_predict": num_predict},
            },
            timeout=180,
        )
        r.raise_for_status()
        text = r.json().get("message", {}).get("content", "").strip()
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:].strip()
        return json.loads(text)
    except Exception as e:
        print(f"ollama story synth failed: {e}", file=sys.stderr)
        return None


def _cluster_key(call: dict) -> str:
    bucket = (int(call["start_time"] or 0) // STORY_BUCKET_SEC) * STORY_BUCKET_SEC
    inc = (call.get("incident_type") or "").strip().lower() or "?"
    return f"{call['talkgroup']}-{bucket}-{inc}"


def _incident_type_mult(calls: list[dict]) -> float:
    """Topic-balance multiplier so the feed isn't wall-to-wall ambulances.
    High-impact incidents (fire, pursuit, rescue, weather) win the tie; medical
    takes a gentle penalty; everything else is neutral. Impact is checked first
    so a medical response AT a fire still scores as impact, not medical."""
    types = " ".join((c.get("incident_type") or "").lower() for c in calls)
    if any(h in types for h in _IMPACT_TYPE_HINTS):
        return SCORE_IMPACT_MULT
    if any(h in types for h in _MEDICAL_TYPE_HINTS):
        return SCORE_MEDICAL_MULT
    return 1.0


def _score_cluster(calls: list[dict]) -> float:
    sev = max(
        (SEVERITY_WEIGHT.get((c.get("incident_severity") or "unknown").lower(), 0.5) for c in calls),
        default=0.5,
    )
    count_w = math.log(len(calls) + 1)
    latest = max((c["start_time"] or 0) for c in calls)
    age_min = max(0.0, (time.time() - latest) / 60.0)
    recency = 1.0 / (1.0 + age_min / 60.0)  # half-life ~1 hour
    return sev * count_w * (0.4 + 0.6 * recency) * _incident_type_mult(calls)


def _fetch_recent_enriched_calls(hours: int) -> list[dict]:
    cutoff = int(time.time()) - hours * 3600
    conn = get_db()
    cur = conn.execute("""
        SELECT id, talkgroup, talkgroup_tag, start_time, transcript,
               incident_type, incident_summary, incident_location,
               incident_units, incident_severity, opus_path,
               transcript_confidence, transcript_no_speech, transcript_model,
               incident_json
        FROM calls
        WHERE status = 'kept'
          AND audio_deleted = 0
          AND transcript IS NOT NULL
          AND incident_json IS NOT NULL
          AND start_time >= ?
          AND incident_type IS NOT NULL
        ORDER BY start_time ASC
    """, (cutoff,))
    rows = [dict(r) for r in cur if dict(r)["incident_type"] not in BORING_INCIDENT_TYPES]
    conn.close()
    return rows


def _fetch_light_chatter_calls(hours: int) -> list[dict]:
    """Pull the everyday traffic the main news path throws away — the boring
    types (radio_chatter / status_update) and other low-severity calls — so the
    fun-story injector can fish a genuinely amusing or human-interest moment out
    of it (a crew calling out for lunch, friendly banter, an oddball request).

    This is deliberately permissive: it returns lots of mundane chatter. The
    air-worthiness judgment is the LLM's job in _synthesize_fun_segment, which
    declines anything that isn't actually fun. We only pre-filter here for
    seriousness (nothing high/critical is 'fun') and for enough words to be worth
    a look (one-word '10-8' acknowledgements can't carry a segment)."""
    cutoff = int(time.time()) - hours * 3600
    conn = get_db()
    cur = conn.execute("""
        SELECT id, talkgroup, talkgroup_tag, start_time, transcript,
               incident_type, incident_summary, incident_location,
               incident_units, incident_severity, opus_path,
               transcript_confidence, transcript_no_speech, transcript_model,
               incident_json
        FROM calls
        WHERE status = 'kept'
          AND audio_deleted = 0
          AND transcript IS NOT NULL
          AND length(transcript) >= 40
          AND start_time >= ?
        ORDER BY start_time ASC
    """, (cutoff,))
    rows = []
    for r in cur:
        d = dict(r)
        if (d.get("incident_severity") or "unknown").lower() in ("high", "critical"):
            continue                      # serious traffic is never a 'fun' segment
        rows.append(d)
    conn.close()
    return rows


# RGV-specific facts (cities, streets, hospitals, common Whisper
# transcription mishears) fed to the refiner LLM. Lazy-loaded + cached.
_RGV_CONTEXT_PATH = Path(__file__).parent / "rgv-context.txt"
_rgv_context_cache: str | None = None
def _load_rgv_context() -> str:
    global _rgv_context_cache
    if _rgv_context_cache is None:
        try:
            _rgv_context_cache = _RGV_CONTEXT_PATH.read_text(encoding="utf-8")
        except Exception as e:
            print(f"rgv-context.txt missing or unreadable: {e}", file=sys.stderr)
            _rgv_context_cache = ""
    return _rgv_context_cache


def _llm_json_call(system: str, user_msg: str, max_tokens: int = 400) -> dict | None:
    """One-shot JSON call using whichever story backend is configured.
    Centralized so the draft + refine passes share the same plumbing."""
    if _STORY_BACKEND == "anthropic":
        client = _claude()
        if not client:
            return None
        try:
            resp = client.messages.create(
                model=STORY_MODEL, max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": user_msg}],
            )
            text = resp.content[0].text.strip()
            if text.startswith("```"):
                text = text.strip("`")
                if text.lower().startswith("json"):
                    text = text[4:].strip()
            return json.loads(text)
        except Exception as e:
            print(f"anthropic LLM call failed: {e}", file=sys.stderr)
            return None
    elif _STORY_BACKEND == "groq":
        from common import GROQ_API_KEY
        if not GROQ_API_KEY:
            return None
        try:
            from groq import Groq
            gclient = Groq(api_key=GROQ_API_KEY, max_retries=2)
            groq_chat_model = os.environ.get("JAFO_GROQ_CHAT_MODEL", "llama-3.1-8b-instant").strip()
            resp = gclient.chat.completions.create(
                model=groq_chat_model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user",   "content": user_msg},
                ],
                response_format={"type": "json_object"},
                temperature=0,
                max_tokens=max_tokens,
            )
            text = (resp.choices[0].message.content or "").strip()
            if text.startswith("```"):
                text = text.strip("`")
                if text.lower().startswith("json"):
                    text = text[4:].strip()
            return json.loads(text)
        except Exception as e:
            print(f"groq LLM call failed: {e}", file=sys.stderr)
            return None
    else:  # ollama default
        return _ollama_chat_json(system, user_msg, _STORY_MODEL_OLLAMA, num_predict=max_tokens)


def _refine_story(draft: dict, cluster: list[dict]) -> dict | None:
    """Second-pass refinement. The draft was written from raw Whisper
    transcripts, which mis-render proper nouns (street names, agencies,
    units). The refiner gets the draft + transcripts + an RGV facts
    block and is asked to correct obvious transcription errors and
    prefer vague-but-correct over specific-but-wrong.

    Returns the corrected {title, body} dict, or None on failure (caller
    falls back to the original draft)."""
    context = _load_rgv_context()
    if not context:
        return None  # no context file → skip refine, caller uses draft

    transcripts = "\n".join(
        f"[{_fmt_local(c['start_time'], '%H:%M:%S')}] {c['transcript'].strip()}"
        for c in cluster if c.get("transcript")
    ) or "(no transcripts)"

    user_msg = (
        f"RGV CONTEXT (geographic + operational facts):\n{context}\n"
        f"---\n"
        f"DRAFT STORY (written from raw transcripts; may contain errors):\n"
        f"Title: {draft.get('title', '')}\n"
        f"Body:  {draft.get('body', '')}\n"
        f"---\n"
        f"ORIGINAL TRANSCRIPTS:\n{transcripts}\n"
        f"---\n"
        f"Task: rewrite the story, correcting likely transcription errors using the\n"
        f"RGV context above. Specifically:\n"
        f"  - Replace garbled place names with their plausible RGV equivalent (e.g.\n"
        f"    'central medical oven' → 'a central medical center' or just 'a hospital').\n"
        f"  - Fix agency/unit names (e.g. 'VVICE' → 'a vice unit').\n"
        f"  - Drop or vague-up details you cannot verify against the context.\n"
        f"  - Never invent specifics that aren't in the transcripts.\n"
        f"  - Preserve any genuinely-clear facts (street names, agencies, units).\n"
        f"Output strict JSON only: {{\"title\": \"<6-10 word headline>\", "
        f"\"body\": \"<3-5 sentence paragraph>\"}}.\n"
        f"No markdown, no preamble, no commentary."
    )
    system = ("You are a copy editor for a small-market RGV news desk. You take "
              "draft briefs written from automated radio transcripts and correct "
              "the proper-noun mistakes those transcripts inevitably contain. "
              "When in doubt, choose vague-but-correct over specific-but-wrong. "
              "Output JSON only.")

    data = _llm_json_call(system, user_msg, max_tokens=400)
    if not data:
        return None
    title = (data.get("title") or "").strip()
    body  = (data.get("body")  or "").strip()
    if not title or not body:
        return None
    return {"title": title, "body": body}


def _synthesize_story(cluster: list[dict]) -> dict | None:
    """Write a one-paragraph news brief for a cluster of related calls.

    Two-pass:
      1. Draft from raw transcripts (existing prompt).
      2. Refine against RGV context to correct transcription errors.

    Backend selected by JAFO_LLM_BACKEND env var:
      ollama (default) — local Gemma 2B, $0
      anthropic — Claude Haiku, paid (premium quality)
      groq — Llama via Groq (paid, fast)
    Returns {"title", "body"} or None on failure.
    """
    primary = cluster[-1]  # most recent in cluster (calls are ASC)
    transcripts = "\n".join(
        f"[{_fmt_local(c['start_time'], '%H:%M:%S')}] {c['transcript'].strip()}"
        for c in cluster if c.get("transcript")
    ) or "(no transcripts)"

    units = sorted({u.strip() for c in cluster for u in (c.get("incident_units") or "").split(",") if u.strip()})

    user_msg = (
        f"Region: {REGION}\n"
        f"Talkgroup: {primary.get('talkgroup_tag') or primary.get('talkgroup')}\n"
        f"Incident type: {primary.get('incident_type')}\n"
        f"Severity: {primary.get('incident_severity') or 'unknown'}\n"
        f"Location (if known): {primary.get('incident_location') or 'unknown'}\n"
        f"Units involved: {', '.join(units) if units else 'unknown'}\n"
        f"Calls in cluster: {len(cluster)}\n"
        f"---\n"
        f"Transcripts (chronological):\n{transcripts}\n"
        f"---\n"
        f"Write ONE local-news brief about this cluster.\n"
        f"Output strict JSON only: {{\"title\": \"<6-10 word headline>\", \"body\": \"<3-5 sentence paragraph>\"}}.\n"
        f"Be factual; do not speculate beyond the transcripts. No markdown, no preamble."
    )
    system = ("You write tight, factual local-news briefs from public-safety radio "
              "transcripts. Output JSON only with 'title' and 'body' keys.")

    data = _llm_json_call(system, user_msg, max_tokens=400)
    if not data:
        return None
    draft = {
        "title": (data.get("title") or "").strip(),
        "body":  (data.get("body")  or "").strip(),
    }
    if not draft["title"] or not draft["body"]:
        return None

    # Second pass: refine against RGV context to correct transcription
    # errors and ground in real geography/agencies. Falls back to draft
    # on failure (e.g. context missing, LLM error) so we still ship
    # something rather than nothing.
    refined = _refine_story(draft, cluster)
    return refined or draft


def _cluster_passes_news_gate(cluster: list[dict]) -> bool:
    """Strict 'no guessing' gate: the cluster must contain at least one
    substantive (non-boring) transmission whose transcript cleared both the
    confidence and no-speech bars. Calls predating the confidence-capture
    migration have NULL metrics — those are treated as un-gated (pass) so we
    don't blank the news feed during the transition; once re-transcription has
    run, every story-eligible call has real metrics."""
    for c in cluster:
        if (c.get("incident_type") or "") in BORING_INCIDENT_TYPES:
            continue
        conf = c.get("transcript_confidence")
        nosp = c.get("transcript_no_speech")
        conf_ok = (conf is None) or (conf >= NEWS_MIN_CONFIDENCE)
        nosp_ok = (nosp is None) or (nosp <= NEWS_MAX_NO_SPEECH)
        if conf_ok and nosp_ok:
            return True
    return False


def _cluster_passes_confidence_gate(cluster: list[dict]) -> bool:
    """Same confidence/no-speech bar as the news gate but WITHOUT the boring-type
    exclusion — used for the light/chatter fun path, where the 'boring' types are
    exactly what we want to mine. At least one transmission must be clearly heard
    so the otter never riffs on a garbled guess."""
    for c in cluster:
        conf = c.get("transcript_confidence")
        nosp = c.get("transcript_no_speech")
        conf_ok = (conf is None) or (conf >= NEWS_MIN_CONFIDENCE)
        nosp_ok = (nosp is None) or (nosp <= NEWS_MAX_NO_SPEECH)
        if conf_ok and nosp_ok:
            return True
    return False


# Curated, sourced color/stats facts — the ONLY source the writer may draw
# statistics or background from (besides rgv-context.txt + live weather).
_NEWS_CONTEXT_PATH = Path(__file__).parent / "news-context.txt"
_news_context_cache: str | None = None
def _load_news_context() -> str:
    global _news_context_cache
    if _news_context_cache is None:
        try:
            _news_context_cache = _NEWS_CONTEXT_PATH.read_text(encoding="utf-8")
        except Exception as e:
            print(f"news-context.txt missing: {e}", file=sys.stderr)
            _news_context_cache = ""
    return _news_context_cache


# Live weather for ambient color. Best-effort NWS fetch (no key required),
# cached 30 min including failures so we never hammer the API or block script
# generation. McAllen point: 26.20, -98.23.
_WEATHER_CACHE = {"at": 0, "text": None}
def _current_weather() -> str | None:
    now = int(time.time())
    if now - _WEATHER_CACHE["at"] < 1800:
        return _WEATHER_CACHE["text"]
    _WEATHER_CACHE["at"] = now
    txt = None
    try:
        import requests as _r
        hdr = {"User-Agent": "jafo-news (https://jafo.live)"}
        pts = _r.get("https://api.weather.gov/points/26.2034,-98.2300", headers=hdr, timeout=5).json()
        fc_url = pts["properties"]["forecastHourly"]
        per = _r.get(fc_url, headers=hdr, timeout=5).json()["properties"]["periods"][0]
        txt = f'{per["temperature"]}°{per["temperatureUnit"]}, {per["shortForecast"]}'
    except Exception as e:
        print(f"[news] weather fetch failed: {e}", file=sys.stderr)
    _WEATHER_CACHE["text"] = txt
    return txt


_WEATHER_BRIEF_CACHE = {"at": 0, "data": None}
def _weather_brief() -> dict | None:
    """Short-term weather for the top-of-hour reel bumper: current temp +
    conditions and a near-term precip outlook from the NWS hourly forecast. NWS
    has no true minute-by-minute nowcast, so 'soon' is derived from the upcoming
    hourly periods (honest, not fabricated). Returns a dict with a ready 'line' of
    FACTS the anchor phrases itself, or None on failure."""
    now = int(time.time())
    if now - _WEATHER_BRIEF_CACHE["at"] < 1800:
        return _WEATHER_BRIEF_CACHE["data"]
    _WEATHER_BRIEF_CACHE["at"] = now
    data = None
    try:
        import requests as _r
        hdr = {"User-Agent": "jafo-news (https://jafo.live)"}
        pts = _r.get("https://api.weather.gov/points/26.2034,-98.2300", headers=hdr, timeout=5).json()
        fc_url = pts["properties"]["forecastHourly"]
        periods = _r.get(fc_url, headers=hdr, timeout=5).json()["properties"]["periods"]
        cur = periods[0]
        city = REGION.split(",")[0].strip() or "the area"
        def _pop(p):
            return ((p.get("probabilityOfPrecipitation") or {}).get("value")) or 0
        def _is_wet(p):
            sf = (p.get("shortForecast") or "").lower()
            return _pop(p) >= 50 or any(w in sf for w in
                ("rain", "shower", "storm", "thunder", "drizzle"))
        wet_idx = next((i for i, p in enumerate(periods[:6]) if _is_wet(p)), None)
        if wet_idx is None:
            outlook = f"No rain expected in {city} for the next several hours."
        elif wet_idx == 0:
            pct = _pop(cur)
            outlook = (f"Rain is likely in {city} within the hour"
                       + (f", around {pct} percent chance" if pct else "")
                       + " — worth a quick stay-dry note.")
        else:
            outlook = (f"Dry right now, but showers are possible in {city} in "
                       f"about {wet_idx} hour{'s' if wet_idx != 1 else ''}.")
        line = f"{cur['temperature']} degrees {cur['temperatureUnit']} and {cur['shortForecast']} in {city}. {outlook}"
        data = {"city": city, "temp": cur["temperature"], "unit": cur["temperatureUnit"],
                "conditions": cur["shortForecast"], "outlook": outlook, "line": line}
    except Exception as e:
        print(f"[news] weather brief failed: {e}", file=sys.stderr)
    _WEATHER_BRIEF_CACHE["data"] = data
    return data


# Deterministic PII backstop. The prompt forbids names + plates, but this is a
# hard requirement, so we also strip known person names (from the enricher's
# persons_mentioned) and license-plate patterns after generation.
# A plate/tag mentioned by context word, followed (through optional connector
# words) by a DIGIT-BEARING token. Requiring a digit avoids eating plain words
# ("plate check on a Camry" stays intact) while still catching "plate number
# was 6-0-0-5" or "tag ABC1234".
_PLATE_CTX_RE = re.compile(
    r'(?i)\b(license plate|plate|tag|registration)\b'
    r'((?:\s+(?:number|no\.?|#|is|was|reads?|relayed|of|as|the))*[:\s#]*)'
    r'(?=[A-Z0-9-]*\d)([A-Z0-9][A-Z0-9-]{2,8})\b')
# Spelled-out digit runs like "6-0-0-5" (3+ single digits) — plate-specific;
# does not match unit IDs like "2-2108" (mixed multi-digit groups).
_PLATE_DIGITS_RE = re.compile(r'\b\d(?:[-\s]\d){2,}\b')
# Phone numbers (NANP shapes): 956-555-1234, (956) 555-1234, +1 956 555 1234.
_PHONE_RE = re.compile(
    r'(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)')
# Social-security / similar 3-2-4 government identifiers.
_SSN_RE = re.compile(r'\b\d{3}-\d{2}-\d{4}\b')
# Specific street addresses → generalised to the block (RTDNA/TPJ: never publish a
# precise residence). "1234 Main Street" -> "the 1200 block of Main Street".
# Requires a real street suffix so unit IDs, highways ("Highway 281"), and bare
# numbers are left untouched.
_STREET_SUFFIX = (r'(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Drive|Dr|'
                  r'Lane|Ln|Court|Ct|Way|Place|Pl|Circle|Cir|Terrace|Ter|'
                  r'Highway|Hwy|Expressway|Trail|Trl|Parkway|Pkwy|Loop)')
# A street-name word: a letter-initial word or an ordinal (10th, 23rd). Pure
# numbers are excluded so a name token can't bridge unrelated words like a
# phone tail ("...0142 from 1200 Pecan Blvd").
_STREET_WORD = r'(?:[A-Za-z][A-Za-z0-9]*|\d{1,3}(?:st|nd|rd|th))\.?'
_ADDRESS_RE = re.compile(
    r'\b(\d{2,5})\s+(?!block\b)((?:[NSEW]\.?\s+)?(?:' + _STREET_WORD + r'\s+){1,3}'
    + _STREET_SUFFIX + r')\b\.?', re.IGNORECASE)


# A route keyword right before a number means the digits are a HIGHWAY number
# ("Expressway 83", "US 281", "Loop 499", "FM 1015"), not a house number — don't
# generalize it to a block (that would mangle "Expressway 83 near Ware Road" into
# "Expressway near Ware Road"). Guards both the candidate miner and the body PII pass.
_ROUTE_KW_BEFORE_RE = re.compile(
    r'(?i)\b(?:Highway|Hwy|Expressway|Expwy|Loop|Spur|Interstate|U\.?S\.?|US|FM|SH|'
    r'Business|State\s+Highway|Farm[-\s]to[-\s]Market|I)\s*-?\s*$')


def _addr_block_repl(m: "re.Match") -> str:
    """Replace a street address with its block. House numbers under 100 have no
    sensible block ("the 0 block of..."), so drop the number and keep just the
    street name — still removes the pinpoint."""
    # Leave highway/route numbers alone (e.g. "Expressway 83", "US 281").
    if _ROUTE_KW_BEFORE_RE.search(m.string[:m.start()]):
        return m.group(0)
    street = m.group(2)
    try:
        block = (int(m.group(1)) // 100) * 100
    except ValueError:
        return m.group(0)
    return street if block == 0 else f"the {block} block of {street}"
def _redact_pii(text: str, names: list[str]) -> str:
    if not text:
        return text
    out = text
    for nm in sorted({n.strip() for n in names if n and len(n.strip()) > 1}, key=len, reverse=True):
        out = re.sub(r'\b' + re.escape(nm) + r'\b', "an individual", out, flags=re.IGNORECASE)
    # Redact phone/SSN digits FIRST so a phone tail can't be mistaken for a house
    # number, then generalise precise street addresses to the block
    # ("1234 Main St" -> "the 1200 block of Main St").
    out = _SSN_RE.sub("[redacted]", out)
    out = _PHONE_RE.sub("[redacted]", out)
    out = _ADDRESS_RE.sub(_addr_block_repl, out)
    out = _PLATE_CTX_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", out)
    out = _PLATE_DIGITS_RE.sub("[redacted]", out)
    return re.sub(r'[ \t]{2,}', ' ', out).strip()


def _generalize_location(text: str) -> str:
    """Public-surface incident location: generalise a precise street address to
    its block ("1234 Main St" -> "the 1200 block of Main St") and scrub any
    phone/plate that slipped into the location string. Intersections, business
    names, and landmarks (no house number) pass through unchanged. Applied only
    when serving the hub (jafo.live) — the edge (jafo.local) keeps full detail."""
    if not text:
        return text
    return _redact_pii(text, [])


# --- Location mining --------------------------------------------------------
# The enricher's `incident_location` is often vague ("McAllen"); the precise
# WHERE — a block or an intersection — is usually spoken across the call cluster.
# These patterns pull the most specific, broadcast-safe place out of the raw
# transcripts so the otter can say "the 1600 block of 10th Street" or "near the
# corner of Nolana and 10th" instead of just naming the city.
_ORD = r'\d{1,3}(?:st|nd|rd|th)'
# "1600 block of 10th Street", "200 block of North Main Avenue"
_BLOCKOF_RE = re.compile(
    r'\b\d{1,5}\s+block\s+of\s+(?:[NSEW]\.?\s+)?(?:' + _STREET_WORD + r'\s+){0,3}'
    + _STREET_SUFFIX + r'\b', re.I)
# Explicit "corner of / intersection of A and B" — high-confidence intersection.
_CORNER_RE = re.compile(
    r'\b(?:corner|intersection)\s+of\s+'
    r'([A-Za-z0-9][\w.\']*(?:\s+[A-Za-z0-9][\w.\']*){0,2})\s+(?:and|&|/)\s+'
    r'([A-Za-z0-9][\w.\']*(?:\s+[A-Za-z0-9][\w.\']*){0,2})', re.I)
# "Nolana and 10th [Street]" / "10th and Nolana" — accepted ONLY when at least
# one side is a numbered street or carries a street suffix (keeps "Fire and
# Rescue", "Smith and Jones" out).
_SIDE = r'(?:[NSEW]\.?\s+)?(?:' + _ORD + r'|[A-Z][\w.\']*)(?:\s+' + _STREET_SUFFIX + r')?'
_AND_INT_RE = re.compile(r'\b(' + _SIDE + r')\s+(?:and|&)\s+(' + _SIDE + r')\b')


# RGV highways/expressways/farm roads are how locals actually give a location
# ("on Expressway 83 near Ware", "US 281 at mile marker 12", "FM 1015"), but the
# block/intersection patterns above miss them. Catch the named route, optionally
# with a cross-street or mile marker, so the otter can name a real spot instead
# of falling back to the city. Broadcast-safe by construction (no house numbers).
_ROUTE = (r'(?:'
          r'(?:U\.?S\.?|US)\s*(?:Highway\s*)?\d{1,3}'        # US 83, U.S. 281
          r'|Interstate\s*\d{1,3}|I-\d{1,2}'                  # Interstate 2, I-2
          r'|(?:State\s+)?Highway\s*\d{1,3}|SH[-\s]?\d{1,3}'  # Highway 107, SH 336
          r'|Expressway\s*\d{1,3}|Expwy\s*\d{1,3}'            # Expressway 83
          r'|(?:Loop|Spur)\s*\d{1,4}'                         # Loop 499
          r'|FM\s*\d{1,4}|Farm[-\s]to[-\s]Market\s*\d{1,4}'   # FM 1015
          r'|Business\s*(?:Highway\s*)?\d{1,3}'               # Business 83
          r')')
_ROUTE_RE = re.compile(r'(?i)\b' + _ROUTE +
                       r'(?:\s+(?:at|near|and|&|by)\s+'
                       r'(?:mile\s*(?:marker|post)\s*\d{1,3}|'
                       r'(?:[NSEW]\.?\s+)?[A-Z][\w.\']*(?:\s+[A-Z][\w.\']*)?'
                       r'(?:\s+' + _STREET_SUFFIX + r')?))?')


def _side_is_streetish(s: str) -> bool:
    return bool(re.search(_ORD + r'$', s, re.I) or
               re.search(_STREET_SUFFIX + r'$', s, re.I))


def _extract_location_candidates(cluster: list[dict]) -> list[str]:
    """Scan every transcript in the cluster (the first call AND follow-ups) for
    the most specific broadcast-safe location: a house-number block, a street
    address (generalised to its block), or an intersection. Returns a deduped
    list, most-specific first, each already block/PII-safe."""
    cands: list[str] = []
    def add(s: str) -> None:
        s = re.sub(r'\s+', ' ', (s or '')).strip().strip('.,;:')
        if not s or len(s) > 80:
            return
        g = _generalize_location(s)
        if not g:
            return
        gl = g.lower()
        # Substring-dedup: keep the most complete phrasing ("Nolana and 10th
        # Street" absorbs "Nolana and 10th"), never two near-copies.
        for i, existing in enumerate(cands):
            el = existing.lower()
            if gl == el or gl in el:
                return                      # already covered by a fuller entry
            if el in gl:
                cands[i] = g                # new entry is the fuller one
                return
        cands.append(g)
    for c in cluster:                                  # blocks + addresses first
        t = c.get("transcript") or ""
        for m in _BLOCKOF_RE.finditer(t):
            add(m.group(0))
        for m in _ADDRESS_RE.finditer(t):
            add(_addr_block_repl(m))
    for c in cluster:                                  # then intersections
        t = c.get("transcript") or ""
        for m in _CORNER_RE.finditer(t):
            add(f"{m.group(1)} and {m.group(2)}")
        for m in _AND_INT_RE.finditer(t):
            a, b = m.group(1), m.group(2)
            if _side_is_streetish(a) or _side_is_streetish(b):
                add(f"{a} and {b}")
    for c in cluster:                                  # then named highways/routes
        t = c.get("transcript") or ""
        for m in _ROUTE_RE.finditer(t):
            add(m.group(0))
    for c in cluster:                                  # enriched field last
        add(c.get("incident_location") or "")
    return cands


# --- Ten-code decoding ------------------------------------------------------
# Widely-standardised APCO / Texas ten-codes heard on LRGVRRS. Only unambiguous,
# broadly-shared meanings are decoded; agency-specific signal codes are left for
# the model to read from context. The raw code is always surfaced to the caption.
_TEN_CODES = {
    "10-0": "use caution", "10-4": "acknowledged", "10-6": "busy",
    "10-7": "out of service", "10-8": "in service", "10-9": "say again",
    "10-13": "weather/road conditions", "10-15": "prisoner in custody",
    "10-16": "domestic disturbance", "10-18": "urgent", "10-19": "return to station",
    "10-20": "location", "10-22": "disregard", "10-23": "on scene / stand by",
    "10-27": "license check", "10-28": "registration check", "10-29": "wants/warrant check",
    "10-32": "person with a gun", "10-33": "emergency, hold the air",
    "10-50": "traffic crash", "10-52": "ambulance needed", "10-53": "road blocked",
    "10-54": "livestock on the road", "10-55": "intoxicated driver",
    "10-56": "intoxicated pedestrian", "10-70": "fire alarm", "10-76": "en route",
    "10-80": "pursuit in progress", "10-97": "arrived on scene",
    "10-98": "assignment complete", "10-99": "officer needs help",
}
# Match coded forms: "10-50", "10 50" (kept only if a known code), "10-50A".
_TEN_CODE_RE = re.compile(r'\b10([-\s])(\d{1,3})[A-Za-z]?\b')


def _extract_ten_codes(cluster: list[dict]) -> list[dict]:
    """Find ten-codes spoken across the cluster. Returns ordered unique
    [{code, meaning}] (meaning '' when not in the glossary). A bare, un-hyphenated
    '10 20' is only treated as a code when it's a known one — otherwise it's
    probably an address/number, not radio code."""
    out: list[dict] = []
    seen: set[str] = set()
    for c in cluster:
        for m in _TEN_CODE_RE.finditer(c.get("transcript") or ""):
            code = f"10-{m.group(2)}"
            known = code in _TEN_CODES
            if m.group(1) != "-" and not known:        # "10 20" w/ no glossary hit
                continue
            if code in seen:
                continue
            seen.add(code)
            out.append({"code": code, "meaning": _TEN_CODES.get(code, "")})
    return out


# --- Child-safety gate -----------------------------------------------------
# Stories that appear to involve a minor are HELD for manual review before they
# can reach any public feed or the social posting endpoints. Detection is
# deliberately cautious — a false positive costs one quick approval click, a
# missed child reference is exactly the harm this guards against.
# NOTE: school/juvenile/teen/runaway terms are intentionally NOT here — Drew
# actively monitors threats against schools etc., so those must reach the feed.
_CHILD_TERMS = [
    "child", "children", "kid", "kids", "infant", "baby", "babies", "toddler",
    "newborn", "daycare", "day care", "preschool", "pre-school", "kindergarten",
    "amber alert", "abduction", "abducted", "abduct", "molest", "molested",
    "molestation", "child protective", "young boy", "young girl", "little boy",
    "little girl", "minor child",
]
_CHILD_TERM_RE = re.compile(r"(?i)\b(" + "|".join(re.escape(t) for t in _CHILD_TERMS) + r")\b")
# Standalone CPS (case-sensitive to avoid matching words like "cpsy...").
_CPS_RE = re.compile(r"\bCPS\b")
# "minor" is flagged ONLY when it clearly means a child (the noun): "a minor",
# "the minor", "is a minor", "minor child/male/female". It is NOT flagged in the
# adjective sense ("minor crash / minor injuries / minor delay / minor fire"),
# which was the dominant false positive clogging the review queue.
_MINOR_WORD_RE = re.compile(r"(?i)\bminors?\b")
# adjectival nouns that follow "minor" when it means "small", not "a child".
_MINOR_ADJ_RE = re.compile(
    r"(?i)\s+(?:injur|crash|collision|accident|wreck|damage|fender|wound|"
    r"laceration|incident|delay|repair|issue|problem|cut|bruis|fire|leak|flood|"
    r"spill|setback|league|infraction|violation|traffic|disturbance|scrape|dent|"
    r"surgery|adjustment|detail|flare|burn|abrasion|complaint|hazard|inconvenience)")
# personal context immediately BEFORE "minor" (so it reads as a person).
_MINOR_PERSON_BEFORE_RE = re.compile(
    r"(?i)\b(?:a|an|the|this|that|one|another|unaccompanied|juvenile|is|was|are|"
    r"were|with|involving|missing|the\s+other)\s*$")
# child-noun immediately AFTER "minor" ("minor child / minor male").
_MINOR_PERSON_AFTER_RE = re.compile(
    r"(?i)\s+(?:child|children|male|female|boy|girl|victim|passenger|occupant)\b")
# "<n> year old" / "<n>-yr-old" with n < 18.
_YOUNG_AGE_RE = re.compile(r"(?i)\b(\d{1,2})[\s-]*(?:year|yr)s?[\s-]*old\b")


def _is_minor_noun(text: str) -> bool:
    """True only if 'minor' appears as a child-noun, not the 'small' adjective."""
    for m in _MINOR_WORD_RE.finditer(text):
        after = text[m.end():m.end() + 18]
        if _MINOR_ADJ_RE.match(after):
            continue                                   # "minor crash/injury/..."
        before = text[max(0, m.start() - 16):m.start()]
        if _MINOR_PERSON_BEFORE_RE.search(before) or _MINOR_PERSON_AFTER_RE.match(after):
            return True
    return False


def _child_flag(text: str) -> str | None:
    """Return a short reason if the text appears to mention a minor, else None."""
    if not text:
        return None
    hits: list[str] = []
    for m in _CHILD_TERM_RE.finditer(text):
        t = m.group(1).lower()
        if t not in hits:
            hits.append(t)
    if _CPS_RE.search(text) and "cps" not in hits:
        hits.append("CPS")
    if _is_minor_noun(text) and "minor" not in hits:
        hits.append("minor")
    for m in _YOUNG_AGE_RE.finditer(text):
        try:
            if int(m.group(1)) < 18:
                hits.append(f"{m.group(1)}-year-old")
                break
        except ValueError:
            continue
    if not hits:
        return None
    return "Possible minor mentioned: " + ", ".join(hits[:6])


# The cloud server runs in UTC, so time.localtime() formats user-facing times
# 5-6h off. Format all script/source times in the region's zone explicitly.
JAFO_TZ = os.environ.get("JAFO_TZ", "America/Chicago")
try:
    from zoneinfo import ZoneInfo
    _TZINFO = ZoneInfo(JAFO_TZ)
except Exception as _tz_e:  # missing tzdata / bad name → fall back to localtime
    print(f"[news] timezone {JAFO_TZ} unavailable ({_tz_e}); using server local", file=sys.stderr)
    _TZINFO = None
def _fmt_local(epoch: int, fmt: str) -> str:
    """Format an epoch in the region timezone (America/Chicago), not server UTC."""
    if _TZINFO is not None:
        return datetime.datetime.fromtimestamp(epoch, _TZINFO).strftime(fmt)
    return time.strftime(fmt, time.localtime(epoch))


_SENT_SPLIT_RE = re.compile(r'(?<=[.!?])\s+')
def _fit_to_word_budget(text: str, max_words: int) -> str:
    """Trim to <= max_words at a sentence boundary so the read stays under the
    time budget. Keeps whole sentences; if even the first sentence is over
    budget, hard-truncates it with an ellipsis. No-op when already within budget."""
    if not text or len(text.split()) <= max_words:
        return text
    sents = _SENT_SPLIT_RE.split(text.strip())
    kept, used = [], 0
    for s in sents:
        n = len(s.split())
        if kept and used + n > max_words:
            break
        kept.append(s)
        used += n
        if used >= max_words:
            break
    out = " ".join(kept).strip()
    if len(out.split()) > max_words:  # single over-long sentence
        out = " ".join(out.split()[:max_words]).rstrip(",;:") + "."
    return out


# --- TTS readability -------------------------------------------------------
# The anchor script is fed straight into a text-to-speech engine. Many TTS
# voices mispronounce typographic characters — an em dash gets read aloud as
# "circumflex", a middot as "dot", emoji as their literal names. Normalise the
# spoken text to plain words and simple comma/period punctuation.
_TTS_DASH_RE = re.compile(r"\s*[‒–—―−⁃]\s*")  # ‒–—―−⁃
_TTS_INWORD_HYPHEN_RE = re.compile(r"(?<=\w)-(?=\w)")
_TTS_SEP_RE = re.compile(r"\s*[·•‧▪|/]+\s*")            # · • ‧ ▪ | /
_TTS_EMOJI_RE = re.compile(
    "[\U0001f000-\U0001ffff\U00002600-\U000027bf\U0001f1e6-\U0001f1ff"
    "\U00002190-\U000021ff\U00002b00-\U00002bff\U0000fe00-\U0000fe0f‍⁦-⁩]+"
)
_TTS_DROP_RE = re.compile(r"[#*_`~^<>{}\[\]\\]")
_TTS_SPACE_RE = re.compile(r"[ \t]+")


def _tts_sanitize(text: str) -> str:
    """Strip/normalise anything a TTS voice reads badly: emoji, typographic
    dashes (read as 'circumflex'), middots, curly quotes, ellipses, stray
    symbols. Returns plain text with comma/period punctuation only."""
    if not text:
        return text
    s = _TTS_EMOJI_RE.sub("", text)
    s = (s.replace("‘", "'").replace("’", "'")
           .replace("“", '"').replace("”", '"')
           .replace("…", ". ").replace(" ", " "))
    s = _TTS_DASH_RE.sub(", ", s)               # pause dash → comma
    s = _TTS_INWORD_HYPHEN_RE.sub(" ", s)       # go-ahead → go ahead, 9-1-1 → 9 1 1
    s = _TTS_SEP_RE.sub(", ", s)                # separators → comma
    s = s.replace("&", " and ")
    s = _TTS_DROP_RE.sub("", s)
    s = re.sub(r"\s+([,.;:!?])", r"\1", s)      # no space before punctuation
    s = re.sub(r"(,\s*){2,}", ", ", s)          # collapse repeated commas
    s = re.sub(r",\s*([.!?])", r"\1", s)        # ", ." → "."
    s = _TTS_SPACE_RE.sub(" ", s).strip()
    return s.strip(" ,;:")


def _caption_for_tts(caption: str) -> str:
    """A spoken-friendly version of the social caption: drop hashtags entirely
    (they read as 'hashtag X') and run the standard TTS sanitiser."""
    if not caption:
        return caption
    return _tts_sanitize(re.sub(r"#\w+", "", caption)).strip()


def _cluster_persons(cluster: list[dict]) -> list[str]:
    """Names the enricher flagged across the cluster — fed to the PII scrubber."""
    names: list[str] = []
    for c in cluster:
        try:
            j = json.loads(c.get("incident_json") or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        for n in (j.get("persons_mentioned") or []):
            if isinstance(n, str):
                names.append(n)
    return names


# Rotating lead-in styles so consecutive anchor scripts don't all open the
# same way (Drew: every script began "A quick update from emergency radio
# traffic this morning"). One is suggested per script; the TONE GUARD still
# governs gravity, and the attribution rule still applies — it just no longer
# has to be the opening line.
_NEWS_LEAD_STYLES = (
    "Lead straight in with what is happening right now, and attribute it a beat later.",
    "Open on the place or neighborhood, then what is unfolding there.",
    "Paint the scene in a few quick words first, then give the facts.",
    "Start with a warm, brief hello to viewers, then ease into the story.",
    "Open mid-action on the crews or responders involved, attributing as you go.",
    "Begin with the plain news and weave the 'according to dispatch' attribution into the second sentence, not the first.",
    "Work the time of day in naturally, then the development.",
    "Open with a short, friendly otter aside (only if the story is light), then the news.",
    "Lead with the single most striking or specific detail in the transcripts, then widen out.",
    "Open with the otter's honest reaction to the news (curious, concerned, amused — match the tone), then the facts.",
    "Start on the people involved — a driver, a resident, a crew — and what is happening to them.",
    "Open with a direct address to viewers as if turning to the camera, then the story.",
    "Begin with the stakes or the 'why it matters' in one plain phrase, then the details.",
    "Lead with a short, vivid action verb sentence — no preamble — then attribute and expand.",
)

# Rotating openers for the aggregate digest/rundown so consecutive roundups don't
# all start with the same "here's what's moving across the Valley" line.
_DIGEST_LEAD_STYLES = (
    "Open by greeting viewers warmly, then go straight into the first item.",
    "Lead with the single biggest item, then 'and there's more' into the rest.",
    "Open with the time window or 'in the last little while', then the roundup.",
    "Start with a quick scene-set of the Valley, then run the items.",
    "Open on how busy (or quiet) it's been out there, then the items.",
    "Lead with the place that saw the most action, then widen to the others.",
    "Open with a short, friendly otter line (only if the whole block is light), then the news.",
    "Jump straight into the first item with no preamble, then string the rest together.",
)


def _news_synth_json(system: str, user_msg: str, backend: str,
                     max_tokens: int = NEWS_MAX_TOKENS) -> tuple[dict, str] | None:
    """Run one news-synth completion on the chosen backend and return
    (parsed_json, model_used), or None on any failure.

    backend is 'anthropic' (premium Sonnet) or 'groq' (cheap Llama). Lets the
    news desk keep the hourly rundown on Sonnet while routing the high-volume
    per-story scripts + short digests through Groq — independent of the Anthropic
    credit balance and of the per-call enrichment backend (JAFO_LLM_BACKEND)."""
    backend = (backend or "groq").lower()
    model = NEWS_MODEL if backend == "anthropic" else NEWS_GROQ_MODEL
    text = None
    if backend == "anthropic":
        client = _claude()
        if not client:
            why = "ANTHROPIC_API_KEY not set" if not ANTHROPIC_API_KEY else "anthropic package not importable"
            print(f"[news] anthropic backend unavailable: {why}", file=sys.stderr)
            return None
        try:
            resp = client.messages.create(
                model=model, max_tokens=max_tokens,
                system=system, messages=[{"role": "user", "content": user_msg}],
            )
            text = resp.content[0].text.strip()
        except Exception as e:
            print(f"[news] sonnet synth failed: {e}", file=sys.stderr)
            return None
    else:  # groq
        from common import GROQ_API_KEY
        if not GROQ_API_KEY:
            print("[news] groq backend unavailable: GROQ_API_KEY not set", file=sys.stderr)
            return None
        try:
            from groq import Groq
            gclient = Groq(api_key=GROQ_API_KEY, max_retries=2)
            resp = gclient.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user",   "content": user_msg},
                ],
                response_format={"type": "json_object"},
                temperature=0.5,
                max_tokens=max_tokens,
            )
            text = (resp.choices[0].message.content or "").strip()
        except Exception as e:
            print(f"[news] groq synth failed: {e}", file=sys.stderr)
            return None
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:].strip()
    try:
        return json.loads(text), model
    except Exception as e:
        print(f"[news] synth JSON parse failed ({backend}): {e}", file=sys.stderr)
        return None


def _synthesize_news_script(cluster: list[dict], story: dict) -> dict | None:
    """Write a broadcast-ready anchor script for a story cluster under a strict
    no-guessing contract.

    Returns {slug, anchor_body, sources_line, confidence, runtime_sec, model} or
    None if the cluster fails the confidence gate or the model errors. Backend is
    NEWS_SCRIPT_BACKEND (default Groq) — the cheap, high-volume leg of the hybrid
    news desk; the hourly rundown keeps premium Sonnet."""
    if not _cluster_passes_news_gate(cluster):
        return None

    primary = cluster[-1]
    transcripts = "\n".join(
        f"[{_fmt_local(c['start_time'], '%H:%M:%S')}] {c['transcript'].strip()}"
        for c in cluster if c.get("transcript")
    ) or "(no transcripts)"
    units = sorted({u.strip() for c in cluster for u in (c.get("incident_units") or "").split(",") if u.strip()})
    # Broadcast-safe WHERE: take the most detailed incident_location in the cluster
    # and generalize it (precise street number -> block, PII scrubbed) so the otter
    # can tell listeners roughly where it's happening.
    _locs = [(c.get("incident_location") or "").strip() for c in cluster if (c.get("incident_location") or "").strip()]
    rough_loc = _generalize_location(max(_locs, key=len)) if _locs else ""
    # Mine ALL transcripts in the cluster for the most specific WHERE (block /
    # intersection), and pull any ten-codes spoken so we can decode them properly
    # and put the raw code in the caption.
    loc_candidates = _extract_location_candidates(cluster)
    ten_codes = _extract_ten_codes(cluster)
    first_t = _fmt_local(min(c["start_time"] for c in cluster), "%-I:%M %p")
    last_t  = _fmt_local(max(c["start_time"] for c in cluster), "%-I:%M %p")
    context = _load_rgv_context()
    news_facts = _load_news_context()
    weather = _current_weather()
    # Rotate the opening so scripts don't all start identically.
    lead_style = random.choice(_NEWS_LEAD_STYLES)

    system = (
        "You are OTTER — a charming river-otter news anchor for a local Rio "
        "Grande Valley TV station. You read verified public-safety radio traffic "
        "on air, in your own warm, slightly ad-libbed otter voice, as if you're "
        "riffing live at the desk. The FACTS are sacred and must be accurate; "
        "the PERSONALITY is all yours.\n"
        "STRICT no-guessing rule (facts):\n"
        "- State ONLY facts that appear in the radio transcripts provided. If a "
        "detail (cause, injuries, exact address) is not in the transcripts, say "
        "it is 'not yet known' or omit it — NEVER invent it. Puns and asides are "
        "flavor, never facts.\n"
        "- Write for the ear: short sentences, present tense, plain words, "
        "attribute to 'emergency radio traffic' or 'dispatch'.\n"
        "TEXT-TO-SPEECH (anchor_body): the anchor_body is read by a TTS voice, "
        "so use ONLY plain words and simple punctuation — periods and commas. "
        "Do NOT use dashes (— or -), ellipses, slashes, ampersands, emojis, "
        "hashtags, asterisks, or any symbol/special character in the "
        "anchor_body; use commas for pauses and spell things out. (Emojis and "
        "hashtags belong ONLY in the social_caption, never in the script.)\n"
        "DIRECT QUOTES: when you directly quote words that were actually said on "
        "the radio, wrap the quoted words in straight double quotes (\"...\") so "
        "the TTS voice reads them as a quotation. Quote ONLY words that appear "
        "verbatim in the transcripts — never invent or paraphrase inside quotes. "
        "Double quotes are the one allowed punctuation exception to the rule "
        "above; use no other special characters.\n"
        "- These are unconfirmed scanner reports. Never assert guilt. Treat "
        "everything as preliminary.\n"
        "RTDNA / NEWSROOM STANDARDS (mandatory — this is unverified scanner audio):\n"
        "- ATTRIBUTION & UNCERTAINTY: present everything as preliminary and "
        "attributed, never as established fact. Use 'according to emergency radio "
        "traffic', 'dispatch reports', 'crews are responding to what is described "
        "as'. For anyone accused, use 'suspected', 'alleged', or 'reportedly' — "
        "never state a person did something. No one is guilty; charges are not "
        "convictions.\n"
        "- LOCATION (tell people WHERE — this is what makes the report useful): "
        "the single most valuable thing you give a viewer is WHERE it is "
        "happening, so be specific. Mine ALL the transcripts — the first call AND "
        "every follow-up — for the most precise broadcast-safe spot: a "
        "house-number block ('the 1600 block of 10th Street'), an intersection or "
        "corner ('near the corner of Nolana and 10th Street'), a highway and "
        "cross-street, or a named landmark. Lead with the best one in the "
        "LOCATION CANDIDATES list; if that list is empty, hunt the transcripts "
        "yourself. ALWAYS prefer a block or intersection over a bare city when one "
        "is anywhere in the traffic — 'a crash in McAllen' is far weaker than 'a "
        "crash near the corner of Nolana and 10th in McAllen'. Only fall back to "
        "just the city (or 'the exact spot is not yet clear') when truly no "
        "street, block, or intersection is mentioned. Never read a full house "
        "number — the block is already generalised for you.\n"
        "- TEN-CODES (decode them correctly): the radio uses ten-codes — e.g. "
        "10-50 is a traffic crash, 10-4 is acknowledged, 10-97 is arrived on "
        "scene, 10-20 is location. Use the TEN-CODES HEARD list plus context to "
        "understand what happened, then SPEAK PLAINLY to viewers — say 'a traffic "
        "crash', NEVER 'a 10-50' in the script. Do not guess at a code's meaning "
        "if it is not given and not obvious; describe what you can confirm.\n"
        "- ADDRESSES: never read a specific street address or house number. "
        "Generalize to the block or area only (say 'the 100 block of Main Street' "
        "or 'a McAllen neighborhood'), never '123 Main Street'. Do not pinpoint a "
        "private residence.\n"
        "- MEDICAL / GRAPHIC: do NOT describe injuries graphically or relay any "
        "medical detail or patient condition. Say a person was 'hurt' or 'taken "
        "for treatment' — never the nature, severity, or gore of a wound.\n"
        "- OFFICER & PUBLIC SAFETY: never broadcast the real-time location, "
        "staging, or tactics of an ACTIVE operation — a pursuit in progress, a "
        "SWAT/tactical callout, an active-shooter response, surveillance, or "
        "officers approaching a suspect. Reporting live positions endangers them. "
        "If the radio traffic is an in-progress tactical event, speak only in "
        "general terms ('police are responding to an incident in the area') with "
        "NO live locations or movements, or omit the tactical specifics entirely.\n"
        "- NON-PUBLIC CONTENT: if a transmission reads like a private phone patch, "
        "a personal phone call, a data/records readout, or otherwise not routine "
        "public dispatch, do NOT report its contents — leave it out.\n"
        "- NO DATA PII: never read a phone number, date of birth, social-security "
        "or driver-license number, or any record identifier, even if spoken.\n"
        "- UNINTELLIGIBLE AUDIO: if the transcript is garbled, partial, or you are "
        "unsure what was said, say the detail is 'unclear' or omit it. NEVER guess "
        "at words, numbers, or names to fill a gap.\n"
        f"LENGTH (a full report, not a clip): the anchor_body should read aloud "
        f"in roughly 35 to 45 seconds — about {NEWS_MAX_WORDS} words, and never "
        f"more. Give it room to breathe: 4 to 6 sentences with a real beginning, "
        "middle, and end. This is a complete little news package, not a one-line "
        "headline — but every sentence must earn its place, with no padding, "
        "filler, or repeated facts.\n"
        "REPORTER CRAFT (make it sound like a real newscast): you are a seasoned "
        "broadcast anchor delivering a live report, not reading a list. Build a "
        "natural arc: (1) a strong LEAD that hooks with the headline fact and the "
        "place; (2) the BODY filling in what happened, exactly where (the block or "
        "intersection), when, and who is responding, with attribution woven in; "
        "(3) the CURRENT STATUS — what crews are doing right now, whether roads or "
        "the area are affected, and what is still unknown; and (4) a brief "
        "FORWARD-LOOKING CLOSE — e.g. 'crews remain on scene', 'this is a "
        "developing situation', 'we'll keep you posted as we learn more', or a "
        "gentle safety note. Use smooth anchor transitions ('here's what we know "
        "so far', 'authorities say', 'meanwhile', 'as of right now') and vary your "
        "sentence length for rhythm. It should feel like a polished, authoritative "
        "40-second package — fuller than a clipped scanner blurb — while still in "
        "OTTER's warm voice.\n"
        "FLOW (read it aloud in your head): the sentences must CONNECT into one "
        "continuous thought, each picking up where the last left off, NOT a stack "
        "of disconnected facts. A choppy 'There was a crash. Units responded. The "
        "road is closed.' is exactly the disjointed read to avoid, make it 'Crews "
        "are on scene of a crash that has the road shut down, and according to "
        "dispatch the cause is still unclear.' Link your beats with connective "
        "tissue (and, while, after, now, as, meanwhile) so the report glides from "
        "lead to close as a single spoken paragraph.\n"
        "OTTER VOICE (this is the whole point — don't read like a robot "
        "dispatcher): you are a CHARACTER, not a police scanner. On LIGHT, "
        "no-harm stories you MUST land at least one genuine otter touch — a bit "
        "of river/water wordplay or a warm, spontaneous aside that sounds "
        "ad-libbed at the desk. Draw from your own voice, e.g. 'otterly', 'paws "
        "for a second', 'let's dive in', 'go with the flow', 'making a splash', "
        "'downstream', 'this old otter', 'keep your whiskers up' — but don't "
        "just paste these stock phrases every time; invent fresh ones so no two "
        "scripts share the same gag. One to two natural touches per light "
        "script: present but never crammed, and never at the expense of a clear "
        "fact. The flat, voiceless 'crews are responding to an incident' read is "
        "exactly what to AVOID — give it warmth and a point of view. On serious "
        "stories the personality shifts to sincere warmth instead of jokes (see "
        "the TONE GUARD), but it is never absent.\n"
        "OPENING (variety + warmth — important): do NOT open every script the "
        "same way. NEVER begin with 'A quick update from emergency radio "
        "traffic' or any near-copy of that stock phrase. Also avoid defaulting "
        "to the same flat templates every time — 'In [city], ...', 'Crews are "
        "responding to ...', and 'Hello, friends' get stale fast when every "
        "script uses them, so reach for a different structure unless one truly "
        "fits best. Vary your lead every "
        "single time and keep it friendly and human — sometimes lead with the "
        "place, sometimes the action, sometimes a vivid detail, sometimes a "
        "warm hello to viewers, sometimes the otter's reaction. The "
        "attribution ('according to emergency radio traffic', 'dispatch "
        "reports') can fall ANYWHERE — start, middle, or end — and must NOT be a "
        "repeated opening formula; it just has to appear somewhere. Follow the "
        "LEAD-IN hint given for this particular script.\n"
        "TONE GUARD (critical): match the gravity of the story. For crashes, "
        "fires, injuries, missing persons, or death, DROP the jokes — the otter "
        "stays warm, sincere, and gentle (a caring 'stay safe out there, "
        "friends', not a punchline). NEVER pun on or make light of harm, danger, "
        "or tragedy. Save the playful river puns for the light, no-harm stories.\n"
        "SOCIAL (title + caption): also produce a short social_title and a "
        "social_caption for posting. The caption is 1-2 punchy lines with "
        "tone-matched EMOJIS and 2-4 relevant HASHTAGS (e.g. #RGV #McAllen plus "
        "an incident tag like #Fire/#Traffic/#BreakingNews). Emojis MUST match "
        "tone: playful (🦦🌊✨) only for light no-harm stories; for crashes, "
        "fires, injuries, or death use serious, respectful emojis (🚨🚑🚒🙏) and "
        "NEVER celebratory/laughing ones (no 🎉😂🔥-as-cool). Same no-guessing + "
        "no-names/plates rules apply to the title and caption.\n"
        "TEN-CODE IN CAPTION: if a ten-code was actually used in the radio "
        "traffic (see TEN-CODES HEARD), include the raw code (e.g. '10-50') in "
        "the social_caption as a scanner-fan nod — but NEVER put the bare code in "
        "the anchor_body (the script always speaks the plain meaning).\n"
        "PRIVACY (hard rule): NEVER include any person's name or any license-"
        "plate / tag / registration number, even if it appears in the "
        "transcripts. Refer to people generically (a driver, a man, a woman, a "
        "resident). Do not read plate or tag numbers on air.\n"
        "COLOR (optional, at most ONE sentence): you MAY add ONE short sentence "
        "of real context, drawn ONLY from the NEWS FACTS block or the AREA "
        "CONTEXT (the otter may give it a watery twist, but the fact stays "
        "true). Most scripts should have NO color sentence at all — only add one "
        "when a listed fact is genuinely relevant to THIS story. WEATHER is NOT "
        "color: do NOT end the script with the weather. Never tack 'it's partly "
        "sunny, ninety-one degrees' (or any generic weather line) onto a story — "
        "it is repetitive across every script and tonally wrong on a serious "
        "one. Only mention weather when the weather IS the story or directly "
        "shapes it (a heat advisory, a storm, flooding, conditions affecting the "
        "incident). When in doubt, end on the news, not the forecast. Never "
        "invent a statistic.\n"
        "Output STRICT JSON only, no markdown."
    )
    user_msg = (
        f"REGION: {REGION}\n"
        f"WEATHER (live McAllen conditions, for ambient color): {weather or 'unavailable'}\n"
        f"AREA CONTEXT (background you may use):\n{context}\n"
        f"---\n"
        f"NEWS FACTS (the ONLY source for statistics/color — never invent numbers):\n{news_facts}\n"
        f"---\n"
        f"STORY HEADLINE (already written): {story.get('title','')}\n"
        f"INCIDENT TYPE: {primary.get('incident_type')}\n"
        f"SEVERITY: {primary.get('incident_severity') or 'unknown'}\n"
        f"LOCATION CANDIDATES (parsed from the transcripts, most specific first; "
        f"already block/PII-safe — USE THE MOST SPECIFIC ONE, a block or "
        f"intersection, not just the city): "
        f"{'; '.join(loc_candidates) if loc_candidates else (rough_loc or 'none parsed — read the transcripts yourself for any block, intersection, highway cross-street, or landmark')}\n"
        f"TEN-CODES HEARD (decode these for your own understanding, then SPEAK "
        f"PLAINLY on air — say the plain meaning, never the number): "
        f"{', '.join((tc['code'] + ' = ' + tc['meaning']) if tc['meaning'] else (tc['code'] + ' (decode from context)') for tc in ten_codes) if ten_codes else 'none detected'}\n"
        f"TALKGROUP (source channel): {primary.get('talkgroup_tag') or primary.get('talkgroup')}\n"
        f"UNITS HEARD: {', '.join(units) if units else 'unknown'}\n"
        f"WINDOW: {first_t} to {last_t}, {len(cluster)} transmission(s)\n"
        f"---\n"
        f"RADIO TRANSCRIPTS (chronological — your ONLY source of incident facts):\n{transcripts}\n"
        f"---\n"
        f"LEAD-IN for THIS script (vary the opening; stay tone-appropriate, and "
        f"if the story is serious keep it sincere): {lead_style}\n"
        f"Write the anchor script. Output strict JSON with these keys:\n"
        f'  "slug": short ALL-CAPS slug line, e.g. "MCALLEN STRUCTURE FIRE" '
        f'(no names or plate numbers)\n'
        f'  "anchor_body": the words the anchor reads — a full broadcast report '
        f'of about 4 to 6 sentences, ~{NEWS_MAX_WORDS} words, reading in roughly '
        f'35 to 45 seconds, with a strong lead, the key facts and WHERE, the '
        f'current status, and a brief forward-looking close; ear-friendly, no '
        f'stage directions\n'
        f'  "sources_line": e.g. "{primary.get("talkgroup_tag") or "Dispatch"} · '
        f'{len(cluster)} transmissions · {first_t}–{last_t}"\n'
        f'  "confidence": "high" if the core facts are corroborated across '
        f'multiple transmissions or stated clearly, otherwise "medium"\n'
        f'  "runtime_sec": integer estimate of read time in seconds\n'
        f'  "social_title": a SPECIFIC, scroll-stopping headline (<= 70 chars) '
        f'that names what actually happened and where, favoring a vivid action '
        f'over a bare category — e.g. "High-Speed Chase Through McAllen" not '
        f'"McAllen Pursuit", "Crews Battle Elsa House Fire" not "Elsa Incident". '
        f'NEVER a vague "<City> Incident". It is shown as an on-screen banner '
        f'(emoji is stripped from the banner), so the WORDS must carry it. Emoji '
        f'OPTIONAL: at most ONE, tone-matched, and do NOT default to the siren — '
        f'vary it or use none\n'
        f'  "social_caption": 1-2 punchy lines with tone-matched emojis and 2-4 '
        f'relevant hashtags, ready to post (no names or plate numbers)\n'
        f"No preamble, no commentary, JSON only."
    )
    out = _news_synth_json(system, user_msg, NEWS_SCRIPT_BACKEND)
    if not out:
        return None
    data, model_used = out

    body = (data.get("anchor_body") or "").strip()
    if not body:
        return None
    # Deterministic PII backstop — strip known names + plate numbers even if the
    # model slipped them in despite the prompt.
    persons = _cluster_persons(cluster)
    body = _redact_pii(body, persons)
    # Hard length guarantee: trim to the word budget at a sentence boundary so a
    # runaway generation can't blow past the ~35-45s broadcast target.
    body = _fit_to_word_budget(body, NEWS_MAX_WORDS)
    # The script is fed straight into TTS — strip anything it reads badly
    # (em dashes voiced as "circumflex", emoji, middots) and normalise punctuation.
    body = _tts_sanitize(body)
    slug = _redact_pii((data.get("slug") or story.get("title") or "").strip(), persons)
    social_title = _redact_pii((data.get("social_title") or story.get("title") or "").strip(), persons)
    social_caption = _redact_pii((data.get("social_caption") or "").strip(), persons)
    # TTS form is taken BEFORE the code tag so the caption voice never reads
    # "ten dash fifty" aloud.
    caption_tts = _caption_for_tts(social_caption)[:400]
    # Deterministic backstop: make sure any ten-code that was actually used shows
    # up in the visible caption, even if the model left it out.
    _missing = [tc for tc in ten_codes if tc["code"].lower() not in social_caption.lower()]
    if _missing:
        tag = "📟 " + " · ".join(
            tc["code"] + (f" {tc['meaning']}" if tc["meaning"] else "") for tc in _missing)
        social_caption = (social_caption + ("\n" if social_caption else "") + tag).strip()
    conf = (data.get("confidence") or "medium").strip().lower()
    if conf not in ("high", "medium"):
        conf = "medium"
    # Runtime is derived from the final word count, not the model's guess.
    words = len(body.split())
    runtime = max(4, round(words / NEWS_WORDS_PER_SEC))
    return {
        "slug":         slug[:120],
        "title":        social_title[:160],
        "caption":      social_caption[:400],
        "caption_tts":  caption_tts,
        "anchor_body":  body,
        "sources_line": (data.get("sources_line") or "").strip()[:200],
        "confidence":   conf,
        "runtime_sec":  runtime,
        "model":        model_used,
    }


def _synthesize_fun_segment(cluster: list[dict]) -> tuple[dict, dict] | None:
    """Write a SHORT, light otter segment from everyday chatter — the human/funny
    moments the strict news path discards (a crew heading to lunch, good-natured
    banter). The model is the gate: it must set air_worthy=false for anything
    routine, boring, sensitive, or not actually fun, in which case we ship
    nothing. Returns (synthesized {title,body}, news {anchor_body,...}) shaped
    like the strict path so _insert_story can store it, or None to skip.

    Same TTS / PII / privacy rules as the news script. Runs on the cheap
    NEWS_SCRIPT_BACKEND (Groq) and is bounded by the fun-injector's attempt cap,
    so it adds no per-call cost — only a few extra Groq calls ~every 30 min."""
    if not _cluster_passes_confidence_gate(cluster):
        return None

    transcripts = "\n".join(
        f"[{_fmt_local(c['start_time'], '%H:%M:%S')}] {c['transcript'].strip()}"
        for c in cluster if c.get("transcript")
    ) or "(no transcripts)"
    units = sorted({u.strip() for c in cluster for u in (c.get("incident_units") or "").split(",") if u.strip()})
    loc_candidates = _extract_location_candidates(cluster)
    first_t = _fmt_local(min(c["start_time"] for c in cluster), "%-I:%M %p")
    last_t  = _fmt_local(max(c["start_time"] for c in cluster), "%-I:%M %p")

    system = (
        "You are OTTER, a charming river-otter anchor for a Rio Grande Valley TV "
        "station, doing a quick, FUN 'and finally...' style segment — the warm, "
        "lighthearted human-interest beat at the end of a newscast. Your source "
        "is ordinary, NON-emergency radio chatter (crews going to lunch, friendly "
        "banter, an odd or charming request). The whole point is personality and "
        "a smile.\n"
        "AIR-WORTHINESS (you are the gate): only run this if it is GENUINELY light "
        "and fun or charming — a real smile. If the chatter is just routine "
        "logistics, a dry status check, mundane, confusing, garbled, or anything "
        "sensitive, sad, or serious, set \"air_worthy\": false and stop. A boring "
        "segment is far worse than no segment. When in doubt, air_worthy=false.\n"
        "FACTS STILL SACRED: say ONLY what is actually in the chatter — never "
        "invent an event, a quote, or a punchline of fact. The humor comes from "
        "YOUR otter voice and framing, not from made-up details. These are "
        "unverified scanner snippets; keep it gentle and never mock the people on "
        "the radio — you're laughing WITH them, warmly, never at them.\n"
        "OTTER VOICE: lean into it — a bit of river/water wordplay or a warm "
        "ad-libbed aside ('this old otter approves', 'paws for a lunch break', "
        "'making a splash'), but invent fresh lines, don't paste stock phrases.\n"
        "FLOW: one connected, gliding little paragraph, not choppy disconnected "
        "sentences. Keep any real place name from the chatter if there is one.\n"
        f"LENGTH: SHORT — about {FUN_MAX_WORDS} words, a 25 to 35 second read, a "
        "couple of sentences. Tight and charming, no padding.\n"
        "TEXT-TO-SPEECH (anchor_body): plain words and simple punctuation, periods "
        "and commas only. No dashes, ellipses, slashes, ampersands, emojis, "
        "hashtags, asterisks, or symbols. Spell things out.\n"
        "PRIVACY (hard rule): never include any person's name, badge, unit number "
        "spoken as a person, phone number, address, or plate/tag. Refer to people "
        "generically (a crew, a deputy, a driver, a dispatcher).\n"
        "SOCIAL: also give a short, playful social_title (<= 70 chars, the actual "
        "fun bit, not a vague label) and a social_caption (1-2 lines with light "
        "emojis like 🦦🌊😄 and 2-4 hashtags).\n"
        "Output STRICT JSON only, no markdown."
    )
    user_msg = (
        f"REGION: {REGION}\n"
        f"TALKGROUP (source channel): {(cluster[-1].get('talkgroup_tag') or cluster[-1].get('talkgroup'))}\n"
        f"PLACE (if any was mentioned, else ignore): "
        f"{'; '.join(loc_candidates) if loc_candidates else 'none'}\n"
        f"UNITS HEARD: {', '.join(units) if units else 'unknown'}\n"
        f"WINDOW: {first_t} to {last_t}, {len(cluster)} transmission(s)\n"
        f"---\n"
        f"RADIO CHATTER (your ONLY source — riff on this, invent no facts):\n{transcripts}\n"
        f"---\n"
        f"Write the light segment. Strict JSON keys:\n"
        f'  "air_worthy": true ONLY if this is genuinely fun/charming, else false\n'
        f'  "slug": short ALL-CAPS slug, e.g. "LUNCH BREAK ON THE AIR"\n'
        f'  "anchor_body": the words the otter reads (~{FUN_MAX_WORDS} words, '
        f'TTS-safe, no symbols)\n'
        f'  "social_title": a playful, specific headline (<= 70 chars)\n'
        f'  "social_caption": 1-2 lines with light emojis + 2-4 hashtags\n'
        f"JSON only, no preamble."
    )
    out = _news_synth_json(system, user_msg, NEWS_SCRIPT_BACKEND)
    if not out:
        return None
    data, model_used = out
    if not data.get("air_worthy"):
        return None
    body = (data.get("anchor_body") or "").strip()
    if not body:
        return None
    persons = _cluster_persons(cluster)
    body = _redact_pii(body, persons)
    body = _fit_to_word_budget(body, FUN_MAX_WORDS)
    body = _tts_sanitize(body)
    if len(body.split()) < 8:               # too thin after scrubbing — skip
        return None
    slug = _redact_pii((data.get("slug") or "").strip(), persons)
    social_title = _redact_pii((data.get("social_title") or slug or "").strip(), persons)
    social_caption = _redact_pii((data.get("social_caption") or "").strip(), persons)
    runtime = max(4, round(len(body.split()) / NEWS_WORDS_PER_SEC))
    synthesized = {
        "title": (social_title or slug or "A lighter moment on the radio")[:160],
        "body":  body,
    }
    news = {
        "slug":         slug[:120],
        "title":        social_title[:160],
        "caption":      social_caption[:400],
        "caption_tts":  _caption_for_tts(social_caption)[:400],
        "anchor_body":  body,
        "sources_line": f"{cluster[-1].get('talkgroup_tag') or 'Scanner'} · {len(cluster)} transmissions · {first_t}–{last_t}"[:200],
        "confidence":   "medium",
        "runtime_sec":  runtime,
        "model":        model_used,
    }
    return synthesized, news


def _refresh_stories_once() -> tuple[int, int]:
    """One pass. Returns (new_stories, skipped)."""
    calls = _fetch_recent_enriched_calls(STORY_LOOKBACK_HOURS)
    if not calls:
        return (0, 0)

    clusters: dict[str, list[dict]] = {}
    for c in calls:
        clusters.setdefault(_cluster_key(c), []).append(c)

    # Score and rank
    ranked = sorted(
        ((k, lst, _score_cluster(lst)) for k, lst in clusters.items()),
        key=lambda x: -x[2],
    )

    # Find which cluster_keys are already in stories table
    conn = get_db()
    existing_keys = {r["cluster_key"] for r in conn.execute("SELECT cluster_key FROM stories")}

    # Prune old stories beyond retention
    cutoff_old = int(time.time()) - STORY_RETENTION_HOURS * 3600
    conn.execute("DELETE FROM stories WHERE last_call_at < ?", (cutoff_old,))
    conn.commit()

    new_count = 0
    skipped = 0
    for key, lst, score in ranked:
        if new_count >= STORY_MAX_NEW_PER_PASS:
            break
        if key in existing_keys:
            skipped += 1
            continue

        synthesized = _synthesize_story(lst)
        if not synthesized:
            continue
        # Anchor script (Sonnet, strict no-guessing). Returns None when the
        # cluster fails the confidence gate — story still saves, just without a
        # script, so it appears on /dashboard but not /news.
        news = _synthesize_news_script(lst, synthesized)
        if _insert_story(conn, key, lst, synthesized, news, score):
            new_count += 1

    # Once every ~30 min, sprinkle in one light, non-critical story so the feed
    # isn't all emergencies. Independent of the per-pass cap above.
    new_count += _maybe_inject_fun_story(conn, ranked, existing_keys)

    # No row-count trim: the `score` column is frozen at insert time, so a
    # top-N-by-score cap kept old high-severity stories forever and culled
    # freshly-synthesized ones. The 14-day retention prune above is the only
    # row eviction now; /api/stories applies the LIMIT at query time.
    conn.close()
    return (new_count, skipped)


def _insert_story(conn, key: str, lst: list[dict], synthesized: dict,
                  news: dict | None, score: float, is_fun: int = 0) -> bool:
    """Insert one synthesized story (+ optional anchor script). Returns True on
    success. Shared by the main ranked loop and the fun-story injector."""
    primary = max(lst, key=lambda c: c["start_time"])
    related_ids = [c["id"] for c in lst]
    # Child-safety gate: scan the transcripts + generated copy. If a minor may
    # be involved, HOLD the story (kept out of every public feed until reviewed).
    flag_text = " ".join(filter(None, [
        " ".join((c.get("transcript") or "") for c in lst),
        (news or {}).get("anchor_body") or "",
        synthesized.get("body") or "", synthesized.get("title") or "",
    ]))
    reason = _child_flag(flag_text)
    mod_status = "held" if reason else "released"
    try:
        conn.execute("""
            INSERT OR IGNORE INTO stories
              (cluster_key, title, body, severity, talkgroup, talkgroup_tag,
               primary_call_id, related_call_ids, score, created_at, last_call_at,
               news_script, news_slug, news_title, news_caption, news_caption_tts,
               news_sources, news_confidence, news_runtime_sec, news_model,
               news_generated_at, is_fun, moderation_status, moderation_reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            key, synthesized["title"], synthesized["body"],
            (primary.get("incident_severity") or "unknown").lower(),
            primary.get("talkgroup"), primary.get("talkgroup_tag"),
            primary["id"], json.dumps(related_ids),
            score, int(time.time()), primary["start_time"],
            (news or {}).get("anchor_body"), (news or {}).get("slug"),
            (news or {}).get("title"), (news or {}).get("caption"),
            (news or {}).get("caption_tts"),
            (news or {}).get("sources_line"), (news or {}).get("confidence"),
            (news or {}).get("runtime_sec"),
            (news or {}).get("model") if news else None,
            int(time.time()) if news else None,
            is_fun, mod_status, reason,
        ))
        conn.commit()
        if reason:
            print(f"[moderation] HELD story '{synthesized.get('title','')[:50]}' — {reason}", file=sys.stderr)
        return True
    except sqlite3.Error as e:
        print(f"story insert failed: {e}", file=sys.stderr)
        return False


def _maybe_inject_fun_story(conn, ranked: list, existing_keys: set) -> int:
    """Roughly every FUN_STORY_INTERVAL_SEC, promote one light, non-critical
    cluster to a story so the news feed has human-interest/fun alongside the
    emergencies. Only light severities qualify (critical/high go through the
    normal ranked path), and only clusters that clear the strict news gate get
    a script. Returns 1 if one was added, else 0."""
    if FUN_STORY_INTERVAL_SEC <= 0:
        return 0
    last_fun = conn.execute(
        "SELECT MAX(created_at) FROM stories WHERE is_fun = 1"
    ).fetchone()[0] or 0
    if int(time.time()) - last_fun < FUN_STORY_INTERVAL_SEC:
        return 0
    # Light candidates: new, non-critical/high, and substantive enough to write.
    cands = []
    for key, lst, score in ranked:
        if key in existing_keys:
            continue
        sev = max(
            (SEVERITY_WEIGHT.get((c.get("incident_severity") or "unknown").lower(), 0.5) for c in lst),
            default=0.5,
        )
        if sev >= SEVERITY_WEIGHT["high"]:   # crashes/fires/etc. aren't "fun"
            continue
        # Belt-and-suspenders: a fire/pursuit/rescue the enricher under-rated on
        # severity is still impactful, not "fun" — let it ride the normal ranked
        # path (with its impact boost) instead of the light sprinkle.
        if _incident_type_mult(lst) == SCORE_IMPACT_MULT:
            continue
        if not _cluster_passes_news_gate(lst):
            continue
        cands.append((key, lst, score))
    if not cands:
        return 0
    # Pick randomly among the candidates so the sprinkle feels spontaneous, but
    # cap attempts to bound LLM cost if synthesis fails. Fun stories are stored
    # with a competitive FUN_STORY_SCORE (not their tiny raw score) so they can
    # actually win a posting block now and then instead of only living in the
    # browse feed — while still losing to a real fire, chase, or medical surge.
    fun_score = max((score for _, _, score in cands), default=0.0)
    fun_score = max(fun_score, FUN_STORY_SCORE) if FUN_STORY_SCORE > 0 else fun_score
    random.shuffle(cands)
    for key, lst, score in cands[:FUN_STORY_MAX_ATTEMPTS]:
        synthesized = _synthesize_story(lst)
        if not synthesized:
            continue
        news = _synthesize_news_script(lst, synthesized)
        if not news:           # gate or model hiccup — try the next candidate
            continue
        if _insert_story(conn, key, lst, synthesized, news,
                         max(score, fun_score), is_fun=1):
            print(f"[news] sprinkled in a fun story: {synthesized.get('title','')[:60]}", file=sys.stderr)
            return 1

    # No light INCIDENT worked — fish the everyday chatter the main path throws
    # away for a genuinely fun human-interest moment (a crew heading to lunch,
    # friendly banter). The LLM decides air-worthiness, so most mundane chatter
    # is declined; this just opens the door so humor can reach the feed.
    chatter = _fetch_light_chatter_calls(STORY_LOOKBACK_HOURS)
    if not chatter:
        return 0
    chat_clusters: dict[str, list[dict]] = {}
    for c in chatter:
        chat_clusters.setdefault(_cluster_key(c), []).append(c)
    chat_cands = [(k, lst) for k, lst in chat_clusters.items()
                  if k not in existing_keys and _cluster_passes_confidence_gate(lst)]
    random.shuffle(chat_cands)
    for key, lst in chat_cands[:FUN_STORY_MAX_ATTEMPTS]:
        res = _synthesize_fun_segment(lst)
        if not res:            # not air-worthy or model hiccup — try the next
            continue
        synthesized, news = res
        seg_score = FUN_STORY_SCORE if FUN_STORY_SCORE > 0 else _score_cluster(lst)
        if _insert_story(conn, key, lst, synthesized, news, seg_score, is_fun=1):
            print(f"[news] sprinkled in a fun chatter segment: {synthesized.get('title','')[:60]}", file=sys.stderr)
            return 1
    return 0


# ---------------------------------------------------------------------------
# Aggregate digest ("IG Story"): summarize a closed block's verified stories
# into one short roundup. The per-story scripts are already grounded + PII-
# scrubbed, so the digest only summarizes them — it introduces no new facts.
# ---------------------------------------------------------------------------
def _synthesize_digest(stories: list[dict], block_start: int, block_end: int,
                       max_words: int = DIGEST_MAX_WORDS,
                       max_items: int = 8,
                       avoid_titles: list[str] | None = None) -> dict | None:
    """Summarize a closed block's verified stories into one roundup. Same engine
    serves both the 20-min IG-Story digest (short, ~44s) and the hourly reels
    rundown (longer, under 90s) — only the length/breadth budget differs."""
    mins = max(1, round((block_end - block_start) / 60))
    win = f"{_fmt_local(block_start, '%-I:%M %p')} to {_fmt_local(block_end, '%-I:%M %p')}"
    # Breadth + duration scale with the budget: the short Story digest hits 2-4
    # items and reads well under a minute; the hourly rundown hits more and may
    # run up to ~90s.
    is_rundown = max_words > DIGEST_MAX_WORDS + 20
    # Hybrid backend: the hourly rundown is the premium deliverable (Sonnet); the
    # short 20-min digest runs on cheap Groq.
    backend = NEWS_RUNDOWN_BACKEND if is_rundown else NEWS_DIGEST_BACKEND
    n_lo, n_hi = (4, 7) if is_rundown else (2, 4)
    dur_phrase = "under 90 seconds" if is_rundown else "well under a minute"
    # Feed the already-aired, verified per-story scripts as the only source.
    items = []
    for s in stories[:max_items]:
        sev = (s.get("severity") or "unknown")
        items.append(
            f"- [{sev}] {s.get('news_title') or s.get('news_slug') or ''}\n"
            f"  {(s.get('news_script') or '').strip()}"
        )
    source = "\n".join(items)
    any_serious = any((s.get("severity") or "").lower() in ("critical", "high") for s in stories)
    digest_lead = random.choice(_DIGEST_LEAD_STYLES)
    # Top-of-hour reel gets a quick weather bumper (current temp + near-term rain).
    wx = _weather_brief() if is_rundown else None
    weather_rule = (
        "WEATHER BUMPER (this is the top-of-the-hour reel): include ONE short, "
        "natural weather line built from the WEATHER facts below — the current "
        "temperature, and if rain is expected soon a quick heads-up plus a brief, "
        "friendly 'stay dry' style note. One sentence, plain and warm; put it "
        "either right at the top before the news, or as the closing line. Use ONLY "
        "the provided weather facts — never invent conditions. If a serious "
        "incident leads the block, keep the weather note brief and low-key.\n"
        if (is_rundown and wx) else ""
    )
    weather_user = (f"WEATHER (facts for the bumper — use these exact conditions, "
                    f"do not invent): {wx['line']}\n") if (is_rundown and wx) else ""

    system = (
        "You are OTTER, a charming river-otter news anchor for a Rio Grande "
        "Valley TV station, writing a " + ("rundown" if is_rundown else "short "
        "Instagram-Story") + " ROUNDUP that sums up "
        f"the public-safety activity from the last {mins} minutes.\n"
        "SOURCE: you are given the individual verified story scripts that already "
        "aired this block. Summarize them into ONE cohesive read. Use ONLY facts "
        "present in those scripts — add NO new details, numbers, names, or "
        "specifics. These are unconfirmed scanner reports; never assert guilt.\n"
        f"SHAPE: {digest_lead} Then cover the {n_lo} to {n_hi} most notable items "
        "and close with a brief otter sign-off. VARY THE OPENING every time — do "
        "NOT start with 'Here's what's moving across the Valley' or any near-copy "
        "of that stock phrase; it has become repetitive. "
        f"UNDER {max_words} words total so it reads in {dur_phrase}.\n"
        "FLOW (most important — this is a SPOKEN roundup, not a bulleted list): "
        "weave the items into ONE continuous, connected read that glides from one "
        "to the next. Do NOT give each item its own isolated 'In X, this. In Y, "
        "that.' sentence — that staccato list is exactly the disjointed read to "
        "avoid. Use real anchor segues between stories ('over in Edinburg', "
        "'meanwhile', 'also tonight', 'on a lighter note', 'staying on the "
        "roads') and group related items together so it sounds like one person "
        "talking through the block, not a machine reading headlines. Order the "
        "items so it builds naturally — lead with the biggest, let lighter items "
        "land later.\n"
        "KEEP THE WHERE: the source scripts already name specific spots (a block, "
        "an intersection, a highway). Carry those exact places through — say 'near "
        "10th and Nolana' or 'on Expressway 83', not a flattened 'in McAllen'. The "
        "location is the most useful thing in each item; never sand it down to the "
        "bare city when the script gives you better.\n"
        "TONE GUARD: match the heaviest item in the mix. If anything involves a "
        "crash, fire, injury, or death, keep the WHOLE read measured and warm — "
        "no jokes. Save playful river/otter wordplay for blocks that are entirely "
        "light. " + ("This block contains serious incidents — stay measured.\n"
                     if any_serious else "This block is light — a little otter fun is welcome.\n") +
        "TEXT-TO-SPEECH: the script is read by a TTS voice. Use ONLY plain words "
        "and simple punctuation, periods and commas. No dashes, ellipses, slashes, "
        "ampersands, emojis, hashtags, asterisks, or symbols in the script. When "
        "you directly quote words actually said on the radio, wrap them in straight "
        "double quotes; quote verbatim only. (Emojis/hashtags go ONLY in the "
        "social_caption.)\n"
        "PRIVACY: never include a person's name or any plate/tag number.\n"
        "STANDARDS: this is unverified scanner traffic. Keep it attributed and "
        "preliminary ('dispatch reports', 'according to radio traffic'); for "
        "anyone accused use 'suspected' or 'alleged', never assert guilt. No "
        "specific street addresses (block or area only), no graphic medical "
        "detail, no phone numbers or record IDs, and no real-time locations of "
        "any active pursuit or tactical operation.\n"
        + weather_rule +
        "Output STRICT JSON only, no markdown."
    )
    avoid_block = ""
    if avoid_titles:
        avoid_block = (
            "\nDO NOT REPEAT — these recent headlines already aired. Make THIS "
            "title clearly different in wording, structure, AND lead item; do "
            "not echo their phrasing:\n"
            + "\n".join(f"- {t}" for t in avoid_titles[:12]) + "\n"
        )
    user_msg = (
        f"REGION: {REGION}\n"
        f"WINDOW: {win} ({len(stories)} stories this block)\n"
        f"{weather_user}"
        f"---\nVERIFIED STORY SCRIPTS (your ONLY source):\n{source}\n---\n"
        f"{avoid_block}"
        "Write the roundup. Strict JSON keys:\n"
        '  "anchor_body": the roundup the anchor reads (plain text, TTS-safe)\n'
        '  "social_title": a SPECIFIC chyron headline that names THIS block\'s '
        "standout — lead with the actual event and place (a chase, a structure "
        'fire, a rescue), or pair the two biggest as "Chase in McAllen, Fire in '
        'Elsa". The headline is shown as an on-screen banner, so the WORDS must '
        "tell a scrolling viewer what happened. BANNED (never output these or "
        'anything like them): "Valley Update", "Valley Updates", "Valley '
        'Emergency Updates", "Valley Incidents", "Valley Alerts", "Valley '
        'Emergencies", "Breaking News in the Valley", or any vague "<place> '
        'Update/Incident". Under 70 characters. Emoji is OPTIONAL and is '
        "stripped from the on-screen banner anyway, so never rely on it: include "
        "at most ONE only if it truly fits, and do NOT default to the siren — "
        "vary it or use none.\n"
        '  "social_caption": 1-2 punchy lines with tone-matched emojis and 2-4 hashtags\n'
        '  "confidence": "high" or "medium"\n'
        "JSON only."
    )
    out = _news_synth_json(system, user_msg, backend)
    if not out:
        return None
    data, model_used = out

    body = (data.get("anchor_body") or "").strip()
    if not body:
        return None
    body = _redact_pii(body, [])           # plate backstop; names already scrubbed upstream
    body = _fit_to_word_budget(body, max_words)
    body = _tts_sanitize(body)
    social_title = (data.get("social_title") or (stories[0].get("news_title") if stories else "") or "Valley roundup").strip()
    social_caption = _redact_pii((data.get("social_caption") or "").strip(), [])
    conf = (data.get("confidence") or "medium").strip().lower()
    if conf not in ("high", "medium"):
        conf = "medium"
    runtime = max(4, round(len(body.split()) / NEWS_WORDS_PER_SEC))
    tags = sorted({s.get("talkgroup_tag") for s in stories if s.get("talkgroup_tag")})
    sources = f"{len(stories)} stories · {win}" + (f" · {', '.join(list(tags)[:3])}" if tags else "")
    return {
        "title":       social_title[:160],
        "script":      body,
        "caption":     social_caption[:400],
        "caption_tts": _caption_for_tts(social_caption)[:400],
        "sources":     sources[:240],
        "confidence":  conf,
        "runtime_sec": runtime,
        "model":       model_used,
    }


def _insert_digest(conn, block_key, blk, bs, be, stories, dg) -> bool:
    try:
        conn.execute(
            """INSERT OR IGNORE INTO digests
               (block_key, block_sec, block_start, block_end, title, script,
                caption, caption_tts, sources, story_ids, story_count, confidence,
                runtime_sec, model, generated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (block_key, blk, bs, be, dg["title"], dg["script"], dg["caption"],
             dg["caption_tts"], dg["sources"], json.dumps([s["id"] for s in stories]),
             len(stories), dg["confidence"], dg["runtime_sec"],
             dg.get("model", NEWS_MODEL), int(time.time())))
        conn.commit()
        return True
    except sqlite3.Error as e:
        print(f"digest insert failed: {e}", file=sys.stderr)
        return False


def _refresh_digests_once(blk: int = DIGEST_BLOCK_SEC,
                          max_words: int = DIGEST_MAX_WORDS,
                          max_items: int = 8) -> int:
    """Generate aggregate digests for recently-CLOSED blocks that lack one.
    Forward-only (last DIGEST_LOOKBACK_BLOCKS blocks) so there's no historical
    backfill. Returns the number of digests created. Called once per block size:
    20-min for the IG-Story digest, 60-min for the hourly reels rundown."""
    if not DIGEST_ENABLED:
        return 0
    now = int(time.time())
    cur_block = (now // blk) * blk           # still-open block — never digest it
    earliest = cur_block - DIGEST_LOOKBACK_BLOCKS * blk
    conn = get_db()
    # Retention prune (matches stories).
    conn.execute("DELETE FROM digests WHERE block_end < ?",
                 (now - STORY_RETENTION_HOURS * 3600,))
    conn.commit()
    # Recent digest titles for the same block size, fed to the synth as a
    # "don't repeat these" list so chyron headlines stay differentiated.
    recent_titles = [r[0] for r in conn.execute(
        "SELECT title FROM digests WHERE block_sec = ? AND title IS NOT NULL "
        "AND title != '' ORDER BY generated_at DESC LIMIT 12", (blk,)).fetchall()]
    made = 0
    bs = earliest
    while bs < cur_block and made < DIGEST_MAX_NEW_PER_PASS:
        be = bs + blk
        block_key = f"{blk}-{bs}"
        if conn.execute("SELECT 1 FROM digests WHERE block_key = ?", (block_key,)).fetchone():
            bs += blk
            continue
        stories = [dict(r) for r in conn.execute(
            "SELECT id, news_title, news_slug, news_script, severity, talkgroup_tag, score "
            f"FROM stories WHERE news_script IS NOT NULL AND {_FEED_VISIBLE} "
            "AND last_call_at >= ? AND last_call_at < ? ORDER BY score DESC",
            (bs, be))]
        if not stories:
            bs += blk
            continue                          # nothing newsworthy — no digest for this block
        dg = _synthesize_digest(stories, bs, be, max_words=max_words,
                                max_items=max_items, avoid_titles=recent_titles)
        if dg and _insert_digest(conn, block_key, blk, bs, be, stories, dg):
            kind = "rundown" if blk >= RUNDOWN_BLOCK_SEC else "roundup"
            print(f"[digest] {blk//60}m {kind} {_fmt_local(bs, '%H:%M')} of {len(stories)} stories", file=sys.stderr)
            recent_titles.insert(0, dg["title"])   # so the next block in this pass avoids it too
            made += 1
        bs += blk
    conn.close()
    return made


def _stories_leader_loop():
    """Run only in the worker that holds the leader lock."""
    try:
        f = open(STORIES_LOCK_PATH, "w")
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, BlockingIOError):
        return  # another worker is leader

    print("[stories] elected leader, starting refresh loop", file=sys.stderr)
    # First pass right away
    while True:
        try:
            new, skipped = _refresh_stories_once()
            if new or skipped:
                print(f"[stories] refresh: {new} new, {skipped} already cached",
                      file=sys.stderr)
        except Exception as e:
            print(f"[stories] refresh failed: {e}", file=sys.stderr)
        try:
            # The hourly reels/posts rundown (60m). The 20-min Story digest is
            # generated only when DIGEST_20M_ENABLED — it's no longer posted, so
            # by default we skip it and save a Groq call every 20 min.
            made = 0
            if DIGEST_20M_ENABLED:
                made += _refresh_digests_once(DIGEST_BLOCK_SEC, DIGEST_MAX_WORDS, 8)
            made += _refresh_digests_once(RUNDOWN_BLOCK_SEC, RUNDOWN_MAX_WORDS,
                                          RUNDOWN_MAX_ITEMS)
            if made:
                print(f"[digest] generated {made} block roundup(s)", file=sys.stderr)
        except Exception as e:
            print(f"[digest] refresh failed: {e}", file=sys.stderr)
        time.sleep(STORY_REFRESH_INTERVAL_SEC)


def _start_stories_thread():
    ensure_stories_table()
    ensure_digests_table()
    t = threading.Thread(target=_stories_leader_loop, daemon=True, name="stories-leader")
    t.start()


_STORIES_PROXY_CACHE: dict = {"at": 0, "data": None}
_STORIES_PROXY_TTL_SEC = 30


def _proxy_stories_from_hub():
    """Edge-only: fetch the hub's stories list, cache 30s. The hub runs the
    real enricher (Groq) and stories synthesizer; the edge has at most a weak
    Ollama enrichment that classifies everything as 'Radio Chatter'."""
    now = int(time.time())
    cache = _STORIES_PROXY_CACHE
    if cache["data"] is not None and (now - cache["at"]) < _STORIES_PROXY_TTL_SEC:
        return cache["data"]

    hub_url = os.environ.get("JAFO_HUB_URL", "").strip().rstrip("/")
    if not hub_url:
        return None
    try:
        import requests as _r
        resp = _r.get(f"{hub_url}/api/stories", timeout=8)
        if resp.status_code != 200:
            return cache["data"]  # serve last-known on hub error
        data = resp.json()
    except Exception as e:
        print(f"[stories-proxy] hub fetch failed: {e}", file=sys.stderr)
        return cache["data"]
    cache["at"] = now
    cache["data"] = data
    return data


STORY_MAX_AGE_SEC = 12 * 3600  # only surface stories with activity in last 12h


@app.route("/api/ticker")
def ticker_feed():
    """Headlines + stats for the CNN-style ticker at the bottom of /dashboard.

    Returns three slots, each a list of {label, url, sub} so the front-end
    can render them as scrolling marquee items.
    """
    if _is_edge_node():
        # Proxy from hub so jafo.local shows the same ticker as jafo.live
        hub_url = os.environ.get("JAFO_HUB_URL", "https://jafo.live").rstrip("/")
        _ns = os.environ.get("JAFO_NODE_SLUG", "").strip()
        _q = f"?node={_ns}" if _ns else ""
        try:
            import requests as _r
            resp = _r.get(f"{hub_url}/api/ticker{_q}", timeout=4)
            if resp.status_code == 200:
                return jsonify(resp.json())
        except Exception:
            pass
        return jsonify({"latest": [], "most_viewed": [], "active_talkgroups": []})

    now = int(time.time())
    cutoff = now - STORY_MAX_AGE_SEC
    conn = get_db()

    # Scope the ticker to one node/region on the hub. Stories have no region
    # column, so scope them via their primary_call_id → calls.region/node.
    region_slug = request.args.get("region")
    node_slug   = request.args.get("node")
    calls_scope, scope_params = "", []
    if region_slug:
        calls_scope += " AND region_id = (SELECT id FROM regions WHERE slug = ?)"
        scope_params.append(region_slug)
    if node_slug:
        calls_scope += " AND node_id = (SELECT id FROM nodes WHERE slug = ?)"
        scope_params.append(node_slug)
    story_scope = (f" AND primary_call_id IN (SELECT id FROM calls WHERE 1=1{calls_scope})"
                   if calls_scope else "")

    latest_rows = conn.execute(f"""
        SELECT id, title, talkgroup_tag, last_call_at
        FROM stories
        WHERE last_call_at >= ?{story_scope}
        ORDER BY last_call_at DESC
        LIMIT 3
    """, (cutoff, *scope_params)).fetchall()
    latest = [{
        "label": (r["title"] or "—")[:120],
        "url":   f"/share/story/{r['id']}",
        "sub":   r["talkgroup_tag"] or "",
    } for r in latest_rows]

    viewed_rows = conn.execute(f"""
        SELECT id, title, talkgroup_tag, COALESCE(views, 0) AS views
        FROM stories
        WHERE last_call_at >= ?
          AND COALESCE(views, 0) > 0{story_scope}
        ORDER BY views DESC, last_call_at DESC
        LIMIT 3
    """, (cutoff, *scope_params)).fetchall()
    most_viewed = [{
        "label": (r["title"] or "—")[:120],
        "url":   f"/share/story/{r['id']}",
        "sub":   f"{r['views']} view{'s' if r['views'] != 1 else ''}",
    } for r in viewed_rows]

    # Most active talkgroups in the last 12h, by call count
    tg_rows = conn.execute(f"""
        SELECT talkgroup, talkgroup_tag, COUNT(*) AS n
        FROM calls
        WHERE start_time >= ?
          AND talkgroup_tag IS NOT NULL
          AND talkgroup_tag != ''{calls_scope}
        GROUP BY talkgroup, talkgroup_tag
        ORDER BY n DESC
        LIMIT 3
    """, (cutoff, *scope_params)).fetchall()
    active_talkgroups = [{
        "label": r["talkgroup_tag"],
        "url":   f"/talkgroups#{r['talkgroup']}",
        "sub":   f"{r['n']} call{'s' if r['n'] != 1 else ''} · 12h",
    } for r in tg_rows]

    conn.close()
    return jsonify({
        "now":               now,
        "latest":            latest,
        "most_viewed":       most_viewed,
        "active_talkgroups": active_talkgroups,
    })


@app.route("/api/stories")
def stories_list():
    """Top stories from the last 12 hours, ordered by score desc."""
    cutoff = int(time.time()) - STORY_MAX_AGE_SEC

    if _is_edge_node():
        data = _proxy_stories_from_hub()
        if data is not None:
            data["stories"] = [
                s for s in (data.get("stories") or [])
                if (s.get("last_call_at") or 0) >= cutoff
            ]
            return jsonify(data)
        # Hub unreachable — return empty list rather than serving stale May-3
        # rows from the local stories table.
        return jsonify({"stories": [], "now": int(time.time())})

    conn = get_db()
    cur = conn.execute(f"""
        SELECT id, title, body, severity, talkgroup, talkgroup_tag,
               primary_call_id, related_call_ids, score, last_call_at, created_at,
               COALESCE(views, 0) AS views
        FROM stories
        WHERE last_call_at >= ?
        ORDER BY score DESC, last_call_at DESC
        LIMIT {STORY_KEEP_MAX}
    """, (cutoff,))
    out = []
    for r in cur:
        d = dict(r)
        try:
            d["related_call_ids"] = json.loads(d.get("related_call_ids") or "[]")
        except json.JSONDecodeError:
            d["related_call_ids"] = []
        out.append(d)

    # Aggregate cluster metadata (first/last time, units, address) per story
    # so the dashboard can show "First reported: HH:MM · Units: 12, 34 ·
    # Location: ..." without N extra round-trips. One SELECT per story is
    # cheap — even a busy hub has at most STORY_KEEP_MAX (16) stories.
    for d in out:
        ids = d["related_call_ids"]
        if not ids:
            d["meta"] = None
            continue
        placeholders = ",".join("?" * len(ids))
        cur = conn.execute(
            f"""SELECT start_time, duration_sec, incident_location, incident_units
                FROM calls WHERE id IN ({placeholders})
                ORDER BY start_time ASC""",
            ids,
        )
        rows = [dict(r) for r in cur]
        if not rows:
            d["meta"] = None
            continue
        first = rows[0]
        last  = rows[-1]
        last_end = (last.get("start_time") or 0) + (last.get("duration_sec") or 0)
        dur_sec = max(0, last_end - (first.get("start_time") or 0))
        unit_set: set[str] = set()
        for c in rows:
            for u in (c.get("incident_units") or "").split(","):
                u = u.strip()
                if u:
                    unit_set.add(u)
        # Address: pick the longest non-empty location across the cluster
        # (rough proxy for "most specific" — short tags like "scene" lose
        # to full street strings).
        locs = [(c.get("incident_location") or "").strip() for c in rows]
        locs = [x for x in locs if x]
        address = max(locs, key=len) if locs else ""
        if address and not _is_edge_node():
            address = _generalize_location(address)
        d["meta"] = {
            "first_time":  first.get("start_time"),
            "last_time":   last.get("start_time"),
            "duration_sec": int(dur_sec),
            "call_count":  len(rows),
            "units":       sorted(unit_set),
            "address":     address,
        }
    conn.close()
    return jsonify({"stories": out, "now": int(time.time())})


@app.route("/api/stories/<int:story_id>")
def story_detail(story_id: int):
    """Full story + audio info for the related calls."""
    if _is_edge_node():
        hub_url = os.environ.get("JAFO_HUB_URL", "").strip().rstrip("/")
        if not hub_url:
            abort(503)
        try:
            import requests as _r
            resp = _r.get(f"{hub_url}/api/stories/{story_id}",
                          headers=_node_auth_headers(), timeout=8)
        except Exception as e:
            print(f"[stories-proxy] hub detail fetch failed: {e}", file=sys.stderr)
            abort(502)
        if resp.status_code != 200:
            return resp.text, resp.status_code, {"Content-Type": resp.headers.get("Content-Type", "application/json")}
        data = resp.json()
        # Audio lives on the hub, but it's private — route playback through this
        # edge's own /audio/<path> (which serves the local copy or proxies the
        # hub WITH our node token), so the operator's token never hits the browser.
        for c in data.get("calls") or []:
            if c.get("opus_path") and c.get("audio_available"):
                c["audio_url"] = f"/audio/{c['opus_path']}"
        return jsonify(data)

    conn = get_db()
    s = conn.execute("SELECT * FROM stories WHERE id = ?", (story_id,)).fetchone()
    if not s:
        conn.close()
        abort(404)
    s = dict(s)
    try:
        ids = json.loads(s.get("related_call_ids") or "[]")
    except json.JSONDecodeError:
        ids = []

    audio = []
    if ids:
        placeholders = ",".join("?" * len(ids))
        cur = conn.execute(
            f"""SELECT id, node_id, start_time, duration_sec, opus_path, audio_deleted,
                       talkgroup_tag, transcript, incident_summary,
                       incident_location, incident_units, incident_severity,
                       incident_type, enriched_at
                FROM calls WHERE id IN ({placeholders})
                ORDER BY start_time ASC""",
            ids,
        )
        edge = _is_edge_node()
        global_owner = _viewer_is_owner(request)   # edge or admin → sees all audio
        # A node-token request (e.g. an edge proxying on behalf of its operator)
        # owns only its OWN calls' audio.
        tok_node = None if global_owner else _node_id_from_token(request)
        for r in cur:
            d = dict(r)
            owner = global_owner or (tok_node is not None and d.get("node_id") == tok_node)
            # Audio is private to its supplier: hide the path + player from public
            # hub viewers. They keep the transcript/analysis.
            d["audio_available"] = owner and bool(d["opus_path"]) and not d["audio_deleted"]
            if not owner:
                d["opus_path"] = None
            d.pop("node_id", None)
            if not edge:
                d["incident_location"] = _generalize_location(d.get("incident_location"))
            audio.append(d)
    conn.close()
    s["calls"] = audio
    return jsonify(s)


# =============================================================================
# News desk — broadcast-ready anchor scripts (subset of stories that have a
# Sonnet-written, confidence-gated script). Edge proxies the hub like /stories.
# =============================================================================
_NEWS_PROXY_CACHE: dict = {"at": 0, "data": None}


def _proxy_news_from_hub():
    """Edge-only: fetch the hub's /api/news, cache 30s (mirrors _proxy_stories_from_hub)."""
    now = int(time.time())
    cache = _NEWS_PROXY_CACHE
    if cache["data"] is not None and (now - cache["at"]) < _STORIES_PROXY_TTL_SEC:
        return cache["data"]
    hub_url = os.environ.get("JAFO_HUB_URL", "").strip().rstrip("/")
    if not hub_url:
        return None
    try:
        import requests as _r
        resp = _r.get(f"{hub_url}/api/news", timeout=8)
        if resp.status_code != 200:
            return cache["data"]
        data = resp.json()
    except Exception as e:
        print(f"[news-proxy] hub fetch failed: {e}", file=sys.stderr)
        return cache["data"]
    cache["at"] = now
    cache["data"] = data
    return data


@app.route("/api/news")
def news_list():
    """Stories that have a finished anchor script.

    Query params (all optional) — built for polling integrations (n8n etc.):
      full=1        include the full `news_script` body (+ news_model). Without
                    it the list stays light (cards only).
      since=<epoch> only stories generated AFTER this unix time, oldest-first —
                    pass the previous response's max news_generated_at to fetch
                    only what's new. Lifts the score cap so nothing is missed.
      limit=<n>     max rows (default 16, hard cap 100).
    """
    now = int(time.time())
    cutoff = now - STORY_MAX_AGE_SEC
    full = request.args.get("full", "").strip().lower() in ("1", "true", "yes")
    # `since` is active whenever the param is present (even since=0, which means
    # "everything, oldest-first"). Falsiness must NOT disable it.
    since_mode = "since" in request.args
    try:
        since = int(request.args.get("since") or 0)
    except ValueError:
        since, since_mode = 0, False
    try:
        limit = int(request.args.get("limit") or (100 if since_mode else NEWS_FEED_LIMIT))
    except ValueError:
        limit = NEWS_FEED_LIMIT
    limit = max(1, min(limit, 100))

    if _is_edge_node():
        # Forward query params to the hub. Cache only the plain (no-arg) call.
        if request.query_string:
            hub_url = os.environ.get("JAFO_HUB_URL", "").strip().rstrip("/")
            if not hub_url:
                return jsonify({"stories": [], "now": now})
            try:
                import requests as _r
                resp = _r.get(f"{hub_url}/api/news?{request.query_string.decode()}", timeout=8)
                if resp.status_code == 200:
                    return jsonify(resp.json())
            except Exception as e:
                print(f"[news-proxy] hub fetch failed: {e}", file=sys.stderr)
            return jsonify({"stories": [], "now": now})
        data = _proxy_news_from_hub()
        if data is not None:
            data["stories"] = [s for s in (data.get("stories") or [])
                               if (s.get("last_call_at") or 0) >= cutoff]
            return jsonify(data)
        return jsonify({"stories": [], "now": now})

    cols = ("id, title, news_slug, news_title, news_caption, news_caption_tts, "
            "severity, talkgroup_tag, news_confidence, news_runtime_sec, "
            "news_sources, news_generated_at, score, last_call_at, created_at, "
            "COALESCE(is_fun, 0) AS is_fun, COALESCE(views, 0) AS views")
    if full:
        cols += ", news_script, news_model"

    conn = get_db()
    if since_mode:
        # Polling mode: everything new since `since`, oldest-first, score cap lifted.
        cur = conn.execute(
            f"SELECT {cols} FROM stories "
            f"WHERE last_call_at >= ? AND news_script IS NOT NULL AND {_FEED_VISIBLE} "
            f"AND COALESCE(news_generated_at, 0) > ? "
            f"ORDER BY news_generated_at ASC LIMIT ?",
            (cutoff, since, limit))
    else:
        # Cards feed: order by recency, not severity. The page groups by hour
        # (newest first) and we want light "fun" stories to interleave with the
        # serious ones by time — a score-ranked cap buried low-severity fun
        # stories under a backlog of emergencies. score breaks ties.
        cur = conn.execute(
            f"SELECT {cols} FROM stories "
            f"WHERE last_call_at >= ? AND news_script IS NOT NULL AND {_FEED_VISIBLE} "
            f"ORDER BY last_call_at DESC, score DESC LIMIT ?",
            (cutoff, limit))
    out = [dict(r) for r in cur]
    conn.close()
    return jsonify({"stories": out, "now": now})


# Digest window for rate-limited social feeds. The block size is per-request
# (?block=15m for Instagram Stories ~96/day, ?block=60m for feed Posts 24/day).
NEWS_BLOCK_SEC = int(os.environ.get("JAFO_NEWS_BLOCK_SEC", str(30 * 60)))   # default
NEWS_BEST_WINDOW_SEC = 26 * 3600   # how far back to consider blocks (catch-up headroom)
# Hard cap on how far back the IG posting feeds (/api/news/posts + /stories) will
# expose blocks. Keeps the feeds to the most recent window so a poller never
# dumps a stale backlog — even with no `since` cursor it only sees the last hour.
NEWS_FEED_MAX_AGE_SEC = int(os.environ.get("JAFO_NEWS_FEED_MAX_AGE_SEC", str(3600)))


def _parse_block_sec(raw: str, default: int) -> int:
    """Parse a ?block= value: '15m', '1h', '900s', or bare seconds. Clamped to
    [60s, 24h]."""
    if not raw:
        return default
    raw = raw.strip().lower()
    try:
        if raw.endswith("m"):
            secs = int(float(raw[:-1]) * 60)
        elif raw.endswith("h"):
            secs = int(float(raw[:-1]) * 3600)
        elif raw.endswith("s"):
            secs = int(float(raw[:-1]))
        else:
            secs = int(float(raw))
    except ValueError:
        return default
    return max(60, min(secs, 24 * 3600))


@app.route("/api/news/posts")    # primary name: the IG "Posts" feed
@app.route("/api/news/best")     # legacy alias
def news_best():
    """One best (highest-impact) story per CLOSED time block — the IG "Posts"
    feed. Built for rate-limited social posting (default ?block=30m -> 48/day).

    A block is only emitted once its window has fully elapsed, so a poller posts
    exactly one winner per block and never double-posts when a bigger story lands
    later in the same block. 'Best' = the story score (severity x volume x
    recency), the same impact metric the dashboard ranks by.

    Params (all optional):
      block=<dur>    block size: '15m', '60m'/'1h', '900s', or bare seconds.
                     Default 30m. Each cadence keeps its own `since` cursor.
      since=<epoch>  only blocks whose start is AFTER this. Pass the previous
                     response's max `block_start` to advance the cursor. Oldest-first.
      full=1         include the full news_script (+ news_model) for posting.
      limit=<n>      max blocks (default 100, hard cap 100).
    """
    now = int(time.time())
    full = request.args.get("full", "").strip().lower() in ("1", "true", "yes")
    try:
        since = int(request.args.get("since") or 0)
    except ValueError:
        since = 0
    try:
        limit = int(request.args.get("limit") or 100)
    except ValueError:
        limit = 100
    limit = max(1, min(limit, 100))
    blk = _parse_block_sec(request.args.get("block", ""), NEWS_BLOCK_SEC)

    if _is_edge_node():
        hub_url = os.environ.get("JAFO_HUB_URL", "").strip().rstrip("/")
        if not hub_url:
            return jsonify({"blocks": [], "now": now, "block_sec": blk})
        try:
            import requests as _r
            qs = request.query_string.decode()
            resp = _r.get(f"{hub_url}{request.path}{('?' + qs) if qs else ''}", timeout=8)
            if resp.status_code == 200:
                return jsonify(resp.json())
        except Exception as e:
            print(f"[news-best-proxy] hub fetch failed: {e}", file=sys.stderr)
        return jsonify({"blocks": [], "now": now, "block_sec": blk})

    cols = ("id, title, news_slug, news_title, news_caption, news_caption_tts, "
            "severity, talkgroup_tag, news_confidence, news_runtime_sec, "
            "news_sources, news_generated_at, score, last_call_at, created_at, "
            "COALESCE(is_fun, 0) AS is_fun, COALESCE(views, 0) AS views")
    if full:
        cols += ", news_script, news_model"

    cur_block = (now // blk) * blk          # the still-open block — exclude it
    # Cap to the last NEWS_FEED_MAX_AGE_SEC of CONTENT (by last_call_at, not the
    # block boundary) so the backlog is cleared and a no-cursor poll only ever
    # sees the last hour — without dropping a recent post whose 30-min block
    # happens to start just over the line.
    win_cutoff = now - NEWS_FEED_MAX_AGE_SEC
    conn = get_db()
    cur = conn.execute(
        f"""
        SELECT {cols}, block_start FROM (
          SELECT s.*, (last_call_at / {blk} * {blk}) AS block_start,
                 ROW_NUMBER() OVER (
                     PARTITION BY (last_call_at / {blk} * {blk})
                     ORDER BY score DESC, last_call_at DESC, id DESC
                 ) AS rn
          FROM stories s
          WHERE news_script IS NOT NULL AND {_FEED_VISIBLE}
            AND last_call_at >= ?
            AND (last_call_at / {blk} * {blk}) < ?
            AND (last_call_at / {blk} * {blk}) > ?
        )
        WHERE rn = 1
        ORDER BY block_start ASC
        LIMIT ?
        """,
        (win_cutoff, cur_block, since, limit),
    )
    out = [dict(r) for r in cur]
    conn.close()
    for s in out:
        s["block_end"] = (s.get("block_start") or 0) + blk
    return jsonify({"blocks": out, "now": now, "block_sec": blk})


@app.route("/api/news/stories")   # primary name: the IG "Stories" feed
@app.route("/api/news/digest")    # legacy alias
def news_digest():
    """Aggregate roundups — one synthesized script per closed block (the IG
    'Stories' feed). Each block summarizes all the verified stories in that window.

    Generated forward-only by the leader loop. Two block sizes are produced:
      ?block=20m&full=1&since=<cursor>  -> IG Stories: ~72/day, ~44s roundup.
      ?block=60m&full=1&since=<cursor>  -> reels/posts: 24/day, the hourly
                                          rundown that reads in under 90s.

    Params (all optional):
      block=<dur>    block size to serve (default 20m; use 60m/1h for the hourly
                     rundown). Must match what the generator produces (20m or
                     60m), else the result is empty.
      since=<epoch>  only blocks whose start is AFTER this (cursor). Oldest-first.
      full=1         include the full `script` (+ model).
      limit=<n>      max blocks (default 100, hard cap 100).
    """
    now = int(time.time())
    full = request.args.get("full", "").strip().lower() in ("1", "true", "yes")
    try:
        since = int(request.args.get("since") or 0)
    except ValueError:
        since = 0
    try:
        limit = int(request.args.get("limit") or 100)
    except ValueError:
        limit = 100
    limit = max(1, min(limit, 100))
    blk = _parse_block_sec(request.args.get("block", ""), DIGEST_BLOCK_SEC)

    if _is_edge_node():
        hub_url = os.environ.get("JAFO_HUB_URL", "").strip().rstrip("/")
        if not hub_url:
            return jsonify({"blocks": [], "now": now, "block_sec": blk})
        try:
            import requests as _r
            qs = request.query_string.decode()
            resp = _r.get(f"{hub_url}{request.path}{('?' + qs) if qs else ''}", timeout=8)
            if resp.status_code == 200:
                return jsonify(resp.json())
        except Exception as e:
            print(f"[news-digest-proxy] hub fetch failed: {e}", file=sys.stderr)
        return jsonify({"blocks": [], "now": now, "block_sec": blk})

    cols = ("id, block_start, block_end, block_sec, title, caption, caption_tts, "
            "sources, story_count, confidence, runtime_sec, generated_at")
    if full:
        cols += ", script, model"
    # Backlog floor scales with block size: a just-closed block has
    # block_start = now - blk, so the window must be at least ~2 blocks wide or
    # the hourly rundown would age out before the next hourly poll sees it.
    age_floor = now - max(NEWS_FEED_MAX_AGE_SEC, 2 * blk)
    conn = get_db()
    cur = conn.execute(
        f"SELECT {cols} FROM digests "
        f"WHERE block_sec = ? AND block_start > ? AND block_start >= ? "
        f"ORDER BY block_start ASC LIMIT ?",
        (blk, since, age_floor, limit))
    out = [dict(r) for r in cur]
    conn.close()
    for s in out:
        s["type"] = "story"
    return jsonify({"blocks": out, "now": now, "block_sec": blk})


@app.route("/api/news/<int:story_id>")
def news_detail(story_id: int):
    """Full anchor script + source calls for one story."""
    if _is_edge_node():
        hub_url = os.environ.get("JAFO_HUB_URL", "").strip().rstrip("/")
        if not hub_url:
            abort(503)
        try:
            import requests as _r
            resp = _r.get(f"{hub_url}/api/news/{story_id}",
                          headers=_node_auth_headers(), timeout=8)
        except Exception as e:
            print(f"[news-proxy] hub detail fetch failed: {e}", file=sys.stderr)
            abort(502)
        if resp.status_code != 200:
            return resp.text, resp.status_code, {"Content-Type": resp.headers.get("Content-Type", "application/json")}
        data = resp.json()
        # Private audio: play through this edge's own /audio (local copy or
        # token-authenticated hub proxy), never exposing the node token to the browser.
        for c in data.get("calls") or []:
            if c.get("opus_path") and c.get("audio_available"):
                c["audio_url"] = f"/audio/{c['opus_path']}"
        return jsonify(data)

    conn = get_db()
    s = conn.execute("SELECT * FROM stories WHERE id = ?", (story_id,)).fetchone()
    if not s:
        conn.close()
        abort(404)
    s = dict(s)
    try:
        ids = json.loads(s.get("related_call_ids") or "[]")
    except json.JSONDecodeError:
        ids = []
    audio = []
    if ids:
        placeholders = ",".join("?" * len(ids))
        cur = conn.execute(
            f"""SELECT id, node_id, start_time, duration_sec, opus_path, audio_deleted,
                       talkgroup_tag, transcript, incident_summary,
                       incident_location, incident_units, incident_severity,
                       incident_type, enriched_at
                FROM calls WHERE id IN ({placeholders})
                ORDER BY start_time ASC""",
            ids,
        )
        edge = _is_edge_node()
        global_owner = _viewer_is_owner(request)   # edge or admin → sees all audio
        # A node-token request (e.g. an edge proxying on behalf of its operator)
        # owns only its OWN calls' audio.
        tok_node = None if global_owner else _node_id_from_token(request)
        for r in cur:
            d = dict(r)
            owner = global_owner or (tok_node is not None and d.get("node_id") == tok_node)
            # Audio is private to its supplier: hide the path + player from public
            # hub viewers. They keep the transcript/analysis.
            d["audio_available"] = owner and bool(d["opus_path"]) and not d["audio_deleted"]
            if not owner:
                d["opus_path"] = None
            d.pop("node_id", None)
            if not edge:
                d["incident_location"] = _generalize_location(d.get("incident_location"))
            audio.append(d)
    conn.close()
    s["calls"] = audio
    return jsonify(s)


# =============================================================================
# Child-safety moderation — held stories await human approval before any feed.
# Admin-gated (JAFO_ADMIN_TOKEN via ?token= or Bearer). Edge proxies to hub.
# =============================================================================
def _proxy_to_hub_admin(path: str, method: str = "GET"):
    hub_url = os.environ.get("JAFO_HUB_URL", "").strip().rstrip("/")
    if not hub_url:
        return jsonify({"error": "no hub configured"}), 502
    qs = request.query_string.decode()
    url = f"{hub_url}{path}{('?' + qs) if qs else ''}"
    try:
        import requests as _r
        resp = _r.request(method, url, timeout=8,
                          headers={"Authorization": request.headers.get("Authorization", "")})
        return (resp.text, resp.status_code,
                {"Content-Type": resp.headers.get("Content-Type", "application/json")})
    except Exception as e:
        print(f"[mod-proxy] {path}: {e}", file=sys.stderr)
        return jsonify({"error": "hub unreachable"}), 502


def _moderation_item(conn, s: dict) -> dict:
    """A held/denied story plus its radio context, for the review UI."""
    try:
        ids = json.loads(s.get("related_call_ids") or "[]")
    except json.JSONDecodeError:
        ids = []
    calls = []
    if ids:
        ph = ",".join("?" * len(ids))
        for r in conn.execute(
            f"""SELECT id, start_time, talkgroup_tag, transcript,
                       incident_type, incident_severity
                FROM calls WHERE id IN ({ph}) ORDER BY start_time ASC""", ids):
            calls.append(dict(r))
    return {
        "id":            s["id"],
        "title":         s.get("news_title") or s.get("title"),
        "slug":          s.get("news_slug"),
        "script":        s.get("news_script"),
        "caption":       s.get("news_caption"),
        "severity":      s.get("severity"),
        "talkgroup_tag": s.get("talkgroup_tag"),
        "is_fun":        s.get("is_fun"),
        "reason":        s.get("moderation_reason"),
        "last_call_at":  s.get("last_call_at"),
        "moderation_at": s.get("moderation_at"),
        "context_calls": calls,
    }


@app.route("/api/news/pending")
def news_pending():
    """Stories held for child-safety review — script, radio context, and the
    reason each was flagged. Admin only."""
    if _is_edge_node():
        return _proxy_to_hub_admin("/api/news/pending")
    if not _admin_ok(request):
        return jsonify({"error": "unauthorized"}), 401
    conn = get_db()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM stories WHERE moderation_status = 'held' "
        "ORDER BY last_call_at DESC LIMIT 100")]
    out = [_moderation_item(conn, s) for s in rows]
    conn.close()
    return jsonify({"pending": out, "now": int(time.time())})


@app.route("/api/news/denied")
def news_denied_api():
    """Archive of denied stories. Admin only."""
    if _is_edge_node():
        return _proxy_to_hub_admin("/api/news/denied")
    if not _admin_ok(request):
        return jsonify({"error": "unauthorized"}), 401
    conn = get_db()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM stories WHERE moderation_status = 'denied' "
        "ORDER BY moderation_at DESC LIMIT 200")]
    out = [_moderation_item(conn, s) for s in rows]
    conn.close()
    return jsonify({"denied": out, "now": int(time.time())})


@app.route("/api/news/<int:story_id>/moderate", methods=["POST"])
def news_moderate(story_id: int):
    """Approve (release to feed), deny (archive), or delete a held story. Admin only."""
    if _is_edge_node():
        return _proxy_to_hub_admin(f"/api/news/{story_id}/moderate", method="POST")
    if not _admin_ok(request):
        return jsonify({"error": "unauthorized"}), 401
    action = (request.values.get("action")
              or (request.get_json(silent=True) or {}).get("action") or "").strip().lower()
    if action not in ("approve", "deny", "delete"):
        return jsonify({"error": "action must be approve, deny, or delete"}), 400
    conn = get_db()
    row = conn.execute("SELECT id FROM stories WHERE id = ?", (story_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "not found"}), 404
    now = int(time.time())
    if action == "delete":
        conn.execute("DELETE FROM stories WHERE id = ?", (story_id,))
    elif action == "approve":
        conn.execute("UPDATE stories SET moderation_status='approved', moderation_at=? WHERE id=?",
                     (now, story_id))
    else:  # deny
        conn.execute("UPDATE stories SET moderation_status='denied', moderation_at=? WHERE id=?",
                     (now, story_id))
    conn.commit()
    conn.close()
    print(f"[moderation] story {story_id} -> {action}", file=sys.stderr)
    return jsonify({"ok": True, "id": story_id, "action": action})


@app.route("/api/news/upload-status")
def news_upload_status():
    """Operator tool: check an upload-post.com job by request_id.

    Thin proxy so the browser never has to talk to upload-post.com directly
    (CORS) and the API key isn't pinned in page source. The key is supplied
    per-request by the operator via the X-UploadPost-Key header (or ?key=),
    never stored. Forwards exactly one upstream:
      GET https://api.upload-post.com/api/uploadposts/status?request_id=<id>
      Authorization: Apikey <key>

    Owner-gated, not admin-gated: the local edge operator (jafo.local) owns
    their box and needs no token; on the public hub it requires the admin token.
    """
    if not _viewer_is_owner(request):
        return jsonify({"error": "unauthorized"}), 401
    request_id = (request.args.get("request_id") or "").strip()
    key = (request.headers.get("X-UploadPost-Key")
           or request.args.get("key") or "").strip()
    if not request_id:
        return jsonify({"error": "request_id required"}), 400
    if not key:
        return jsonify({"error": "api key required"}), 400
    try:
        import requests as _r
        r = _r.get(
            "https://api.upload-post.com/api/uploadposts/status",
            params={"request_id": request_id},
            headers={"Authorization": f"Apikey {key}"},
            timeout=15,
        )
    except Exception as e:  # network/timeout
        return jsonify({"error": f"upstream request failed: {e}"}), 502
    try:
        body = r.json()
    except ValueError:
        body = {"raw": r.text[:4000]}
    return jsonify({"status_code": r.status_code, "body": body}), (
        200 if r.ok else 502)


@app.route("/news")
def news_page():
    """News desk — cards of top stories that have anchor scripts."""
    return render_template("news.html", node_name=NODE_NAME,
                           hub_link=_hub_link_for_this_node(),
                           is_hub=not _is_edge_node())


@app.route("/news/denied")
def news_denied_page():
    """Archive of denied stories (admin token required client-side)."""
    return render_template("news_denied.html", node_name=NODE_NAME,
                           is_hub=not _is_edge_node())


@app.route("/news/<int:story_id>")
def news_script_page(story_id: int):
    """Full broadcast script for one story. On the edge, redirect to the hub
    (audio + canonical copy live there), mirroring /share/story/<id>."""
    if _is_edge_node():
        hub_url = os.environ.get("JAFO_HUB_URL", "").strip().rstrip("/")
        if hub_url:
            return redirect(f"{hub_url}/news/{story_id}", code=302)
    return render_template("news_script.html", node_name=NODE_NAME,
                           story_id=story_id, is_hub=not _is_edge_node())


# =============================================================================
# Social-share generation
# Generates a 1080x1080 card PNG (logo + agency + blurb) and an mp4 (card + audio).
# Caches under ~/jafo-data/share-cache/. Each piece is regenerated only if the
# source data has changed (cheap mtime check).
# =============================================================================
SHARE_CACHE_DIR = DATA_DIR / "share-cache"
SHARE_CACHE_TTL_SEC = 14 * 24 * 3600   # 14 days — match story DB retention
_SHARE_SWEEP_STATE = {"last": 0.0}
LOGO_PATH = Path(__file__).parent / "static" / "logo.png"
FONT_REG  = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def _sweep_share_cache() -> None:
    """Lazy GC: every hour at most, delete files in share-cache/ older than 14d."""
    now = time.time()
    if now - _SHARE_SWEEP_STATE["last"] < 3600:
        return
    _SHARE_SWEEP_STATE["last"] = now
    if not SHARE_CACHE_DIR.exists():
        return
    cutoff = now - SHARE_CACHE_TTL_SEC
    removed = 0
    for p in SHARE_CACHE_DIR.rglob("*"):
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
        except OSError:
            pass
    if removed:
        print(f"[share-cache] swept {removed} files older than 14 days", file=sys.stderr)

# Per-platform aspect ratios. Same content, three layouts.
SHARE_FORMATS = {
    "square":    {"w": 1080, "h": 1080},  # IG feed, FB feed
    "story":     {"w": 1080, "h": 1920},  # IG/FB story, Reels (9:16)
    "landscape": {"w": 1200, "h": 675},   # Twitter/X, FB link card (16:9)
}


def _wrap_text(draw, text: str, font, max_w: int) -> list[str]:
    """Naive word-wrap for Pillow."""
    words = (text or "").split()
    lines: list[str] = []
    cur = ""
    for w in words:
        trial = (cur + " " + w).strip()
        if draw.textlength(trial, font=font) <= max_w:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def render_card(out_path: Path, *, fmt: str, agency: str, city: str, service: str,
                blurb: str, severity: str, ts_str: str, icon_emoji: str = "") -> None:
    """Compose the social share card PNG. fmt is one of SHARE_FORMATS keys."""
    from PIL import Image, ImageDraw, ImageFont

    spec = SHARE_FORMATS.get(fmt, SHARE_FORMATS["square"])
    W, H = spec["w"], spec["h"]
    SHARE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    img = Image.new("RGB", (W, H), (13, 17, 23))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, W, 6), fill=(88, 166, 255))  # accent top stripe

    sev = (severity or "unknown").lower()
    sev_colors = {
        "critical": (255, 107, 107), "high": (248, 81, 73),
        "medium":   (210, 153,  34), "low":  ( 63, 185, 80),
        "unknown":  (110, 118, 129),
    }
    sev_rgb = sev_colors.get(sev, sev_colors["unknown"])
    domain = "jafo.local"

    # Layout scales relative to the smaller dimension so things look right
    # in all three aspect ratios.
    if fmt == "story":
        # 1080x1920 portrait — Instagram Story / Reels
        margin = 70
        logo_h = 240
        f_brand   = ImageFont.truetype(FONT_BOLD, 80)
        f_node    = ImageFont.truetype(FONT_REG, 30)
        f_agency  = ImageFont.truetype(FONT_BOLD, 90)
        f_meta    = ImageFont.truetype(FONT_REG, 42)
        f_blurb   = ImageFont.truetype(FONT_REG, 52)
        f_foot    = ImageFont.truetype(FONT_BOLD, 34)
        f_foot_r  = ImageFont.truetype(FONT_REG, 28)
        f_emoji   = ImageFont.truetype(FONT_BOLD, 96)
        agency_y  = 700
        blurb_max_lines = 9
    elif fmt == "landscape":
        # 1200x675 — Twitter card / FB link
        margin = 50
        logo_h = 130
        f_brand   = ImageFont.truetype(FONT_BOLD, 42)
        f_node    = ImageFont.truetype(FONT_REG, 18)
        f_agency  = ImageFont.truetype(FONT_BOLD, 44)
        f_meta    = ImageFont.truetype(FONT_REG, 22)
        f_blurb   = ImageFont.truetype(FONT_REG, 26)
        f_foot    = ImageFont.truetype(FONT_BOLD, 20)
        f_foot_r  = ImageFont.truetype(FONT_REG, 17)
        f_emoji   = ImageFont.truetype(FONT_BOLD, 56)
        agency_y  = 200
        blurb_max_lines = 4
    else:
        # 1080x1080 square — IG/FB feed (default)
        margin = 60
        logo_h = 220
        f_brand   = ImageFont.truetype(FONT_BOLD, 56)
        f_node    = ImageFont.truetype(FONT_REG, 22)
        f_agency  = ImageFont.truetype(FONT_BOLD, 56)
        f_meta    = ImageFont.truetype(FONT_REG, 30)
        f_blurb   = ImageFont.truetype(FONT_REG, 36)
        f_foot    = ImageFont.truetype(FONT_BOLD, 26)
        f_foot_r  = ImageFont.truetype(FONT_REG, 22)
        f_emoji   = ImageFont.truetype(FONT_BOLD, 72)
        agency_y  = 360
        blurb_max_lines = 6

    # Logo top-left (with halo via dark background) — Pillow's pure-PIL alpha
    # composite is fine because the source PNG already has transparency.
    if LOGO_PATH.exists():
        logo = Image.open(LOGO_PATH).convert("RGBA")
        ratio = logo_h / logo.height
        logo = logo.resize((int(logo.width * ratio), logo_h), Image.LANCZOS)
        img.paste(logo, (margin, margin - 10), logo)

    # JAFO branding top-right
    txt = "JAFO"
    bw = draw.textlength(txt, font=f_brand)
    draw.text((W - margin - bw, margin + 12), txt, font=f_brand, fill=(230, 237, 243))
    sub_y = margin + int(f_brand.size * 1.1) + 6
    sub = NODE_NAME
    sw = draw.textlength(sub, font=f_node)
    draw.text((W - margin - sw, sub_y), sub, font=f_node, fill=(139, 148, 158))

    # Agency block
    y = agency_y
    if icon_emoji:
        try:
            draw.text((margin, y - 6), icon_emoji, font=f_emoji, fill=(230, 237, 243))
        except Exception:
            pass
        x_text = margin + int(f_emoji.size * 1.3)
    else:
        x_text = margin

    agency_lines = _wrap_text(draw, agency or "(unknown agency)", f_agency, W - x_text - margin)
    for line in agency_lines[:2]:
        draw.text((x_text, y), line, font=f_agency, fill=(230, 237, 243))
        y += int(f_agency.size * 1.25)
    y += 4

    meta_bits = [b for b in (city, service) if b]
    if meta_bits:
        draw.text((x_text, y), "  ·  ".join(meta_bits), font=f_meta, fill=(139, 148, 158))
        y += int(f_meta.size * 2.0)
    else:
        y += int(f_meta.size * 1.0)

    # Blurb
    blurb_lines = _wrap_text(draw, blurb or "", f_blurb, W - 2 * margin)
    for line in blurb_lines[:blurb_max_lines]:
        draw.text((margin, y), line, font=f_blurb, fill=(220, 230, 245))
        y += int(f_blurb.size * 1.35)

    # Footer
    fy = H - margin - int(f_foot.size * 2.2)
    draw.ellipse((margin, fy + 4, margin + 24, fy + 28), fill=sev_rgb)
    draw.text((margin + 36, fy), sev.upper(), font=f_foot, fill=(230, 237, 243))
    draw.text((margin + 36, fy + int(f_foot.size * 1.4)), ts_str, font=f_foot_r, fill=(139, 148, 158))
    dw = draw.textlength(domain, font=f_foot_r)
    draw.text((W - margin - dw, fy + int(f_foot.size * 1.4)), domain, font=f_foot_r, fill=(110, 118, 129))

    img.save(out_path, "PNG", optimize=True)


def make_video(card_png: Path, audio_files: list[Path], out_mp4: Path) -> None:
    """Combine the card image + audio (one or many opus files) into a square mp4."""
    import subprocess
    import tempfile
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    if len(audio_files) == 1:
        audio_input_args = ["-i", str(audio_files[0])]
        filter_complex = []
    else:
        # Concat multiple audio files via ffconcat list
        list_path = SHARE_CACHE_DIR / f".concat-{out_mp4.stem}.txt"
        with open(list_path, "w") as f:
            f.write("ffconcat version 1.0\n")
            for a in audio_files:
                f.write(f"file '{a}'\n")
        audio_input_args = ["-f", "concat", "-safe", "0", "-i", str(list_path)]
        filter_complex = []

    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-loop", "1", "-framerate", "1",
        "-i", str(card_png),
        *audio_input_args,
        "-c:v", "libx264", "-tune", "stillimage", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k",
        "-shortest", "-movflags", "+faststart",
        str(out_mp4),
    ]
    subprocess.run(cmd, check=True, capture_output=True)


def _emoji_for_call(call_dict: dict) -> str:
    """Server-side mirror of the JS serviceCategory → emoji table."""
    emoji_by_id = {
        "police": "🚔", "fire": "🚒", "ems": "🚑", "school": "🏫",
        "utility": "🔧", "water": "💧", "power": "⚡", "transit": "🚌",
        "government": "🏛", "dispatch": "📞", "traffic": "🚧", "hazmat": "☢",
        "rescue": "🛟", "air": "🚁", "aviation": "✈", "marine": "⚓",
        "hospital": "🏥", "construction": "🏗", "k9": "🐕", "park": "🌲",
        "emergency": "⚠", "weather": "🌪", "radio": "📡",
    }
    icon = (call_dict.get("icon") or "").strip()
    if icon in emoji_by_id:
        return emoji_by_id[icon]
    csv = (call_dict.get("service_type") or "").lower()
    alpha = (call_dict.get("talkgroup_tag") or "").lower()
    import re
    if re.search(r"law|corrections|police", csv) or re.search(r"\bpd\b|police|sheriff|constable", alpha): return "🚔"
    if re.search(r"fire", csv) or re.search(r"\bfire\b|\bfd\b", alpha): return "🚒"
    if re.search(r"ems|medical", csv) or re.search(r"\bems\b|medic|ambulance", alpha): return "🚑"
    if re.search(r"school", csv) or re.search(r"\bisd\b|school", alpha): return "🏫"
    if re.search(r"transit", csv) or re.search(r"\btransit\b|valley.?metro", alpha): return "🚌"
    return ""


def _share_paths(kind: str, id_: int, fmt: str) -> tuple[Path, Path, Path]:
    base = SHARE_CACHE_DIR / kind
    return (
        base / f"{id_}-{fmt}.png",
        base / f"{id_}-{fmt}.mp4",
        base / f"{id_}.mp3",  # audio is format-agnostic
    )


# Newspaper palette — mirrors dashboard.css
SHARE_BG     = (235, 229, 212)   # #ebe5d4 cream paper
SHARE_INK    = ( 22,  17,  10)   # #16110a black ink
SHARE_INK_LT = ( 66,  57,  41)   # #423929 secondary ink
SHARE_RED    = (180,  40,  11)   # #b4280b accent
SHARE_SEV = {
    "critical": (180,  40,  11),
    "high":     (217,  88,  15),
    "medium":   (201, 150,  42),
    "low":      ( 94, 139,  58),
    "unknown":  (106,  92,  64),
}
def _first_existing(*paths: str) -> str:
    """Return the first font path that exists, falling back to DejaVu Sans
    (always present on Debian/Ubuntu). Lets the same code work on the Pi
    (Liberation Serif installed) and the Lightsail cloud (DejaVu only)."""
    for p in paths:
        if Path(p).exists():
            return p
    return "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


FONT_SERIF_BOLD = _first_existing(
    "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSerifBold.ttf",
)
FONT_SERIF = _first_existing(
    "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSerif.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)


def render_story_card(out_path: Path, *, fmt: str, title: str, body: str,
                      severity: str, ts_str: str, talkgroup_tag: str = "") -> None:
    """Render a newspaper-style mini-poster — looks like a JAFO Report
    masthead clipping: chopper logo, "THE JAFO REPORT" banner, severity sash,
    headline, dek (short body teaser), date footer. Aims to be instantly
    recognizable when a link is unfurled in WhatsApp / iMessage / X."""
    from PIL import Image, ImageDraw, ImageFont
    spec = SHARE_FORMATS.get(fmt, SHARE_FORMATS["square"])
    W, H = spec["w"], spec["h"]
    out_path.parent.mkdir(parents=True, exist_ok=True)

    img = Image.new("RGB", (W, H), SHARE_BG)
    draw = ImageDraw.Draw(img)

    # Per-format scales
    if fmt == "story":              # 1080x1920 portrait (IG Story / Reels)
        margin   = 60
        logo_h   = 110
        f_brand  = ImageFont.truetype(FONT_SERIF_BOLD, 78)
        f_eyebrow= ImageFont.truetype(FONT_SERIF_BOLD, 30)
        f_title  = ImageFont.truetype(FONT_SERIF_BOLD, 90)
        f_body   = ImageFont.truetype(FONT_SERIF, 42)
        f_foot   = ImageFont.truetype(FONT_SERIF_BOLD, 30)
        title_lines_max = 6
        body_lines_max  = 12
    elif fmt == "landscape":        # 1200x675 (Twitter/X, FB link card)
        margin   = 56
        logo_h   = 72
        f_brand  = ImageFont.truetype(FONT_SERIF_BOLD, 48)
        f_eyebrow= ImageFont.truetype(FONT_SERIF_BOLD, 20)
        f_title  = ImageFont.truetype(FONT_SERIF_BOLD, 56)
        f_body   = ImageFont.truetype(FONT_SERIF, 26)
        f_foot   = ImageFont.truetype(FONT_SERIF_BOLD, 20)
        title_lines_max = 3
        body_lines_max  = 4
    else:                            # 1080x1080 square (IG/FB feed, WhatsApp)
        margin   = 60
        logo_h   = 96
        f_brand  = ImageFont.truetype(FONT_SERIF_BOLD, 64)
        f_eyebrow= ImageFont.truetype(FONT_SERIF_BOLD, 26)
        f_title  = ImageFont.truetype(FONT_SERIF_BOLD, 72)
        f_body   = ImageFont.truetype(FONT_SERIF, 34)
        f_foot   = ImageFont.truetype(FONT_SERIF_BOLD, 24)
        title_lines_max = 4
        body_lines_max  = 7

    # ─── Masthead: logo + "THE JAFO REPORT" ───
    if LOGO_PATH.exists():
        logo = Image.open(LOGO_PATH).convert("RGBA")
        ratio = logo_h / logo.height
        logo = logo.resize((int(logo.width * ratio), logo_h), Image.LANCZOS)
        img.paste(logo, (margin, margin), logo)
        title_x = margin + logo.width + 24
    else:
        title_x = margin

    draw.text((title_x, margin + 6), "THE JAFO REPORT", font=f_brand, fill=SHARE_INK)
    # Double rule under masthead — signature newspaper move
    rule_y = margin + max(logo_h, int(f_brand.size * 1.1)) + 10
    draw.line((margin, rule_y, W - margin, rule_y), fill=SHARE_INK, width=3)
    draw.line((margin, rule_y + 6, W - margin, rule_y + 6), fill=SHARE_INK, width=1)

    # ─── Severity sash + talkgroup eyebrow ───
    y = rule_y + 26
    sev = (severity or "unknown").lower()
    sev_rgb = SHARE_SEV.get(sev, SHARE_SEV["unknown"])
    sev_text = sev.upper()
    sev_pad_x, sev_pad_y = 14, 6
    sev_w = int(draw.textlength(sev_text, font=f_eyebrow)) + sev_pad_x * 2
    sev_h = int(f_eyebrow.size * 1.4)
    draw.rectangle((margin, y, margin + sev_w, y + sev_h), fill=sev_rgb)
    draw.text((margin + sev_pad_x, y + sev_pad_y), sev_text, font=f_eyebrow, fill=(255, 255, 255))
    if talkgroup_tag:
        draw.text((margin + sev_w + 14, y + sev_pad_y + 2),
                  f"·  {talkgroup_tag}", font=f_eyebrow, fill=SHARE_INK_LT)
    y += sev_h + 24

    # ─── Headline ───
    title_lines = _wrap_text(draw, title or "(untitled)", f_title, W - 2 * margin)
    for line in title_lines[:title_lines_max]:
        draw.text((margin, y), line, font=f_title, fill=SHARE_INK)
        y += int(f_title.size * 1.05)
    y += 18

    # ─── Dek (body teaser) ───
    body_lines = _wrap_text(draw, body or "", f_body, W - 2 * margin)
    body_show  = body_lines[:body_lines_max]
    for line in body_show:
        draw.text((margin, y), line, font=f_body, fill=SHARE_INK)
        y += int(f_body.size * 1.4)
    if len(body_lines) > body_lines_max:
        # Ellipsis on the last shown line
        last_y = y - int(f_body.size * 1.4)
        last_line = body_show[-1].rstrip(" .,;:")
        draw.rectangle((margin, last_y, W - margin, last_y + int(f_body.size * 1.4)), fill=SHARE_BG)
        draw.text((margin, last_y), last_line + " …", font=f_body, fill=SHARE_INK)

    # ─── Footer: domain + date ───
    foot_y = H - margin - int(f_foot.size * 1.4)
    draw.line((margin, foot_y - 14, W - margin, foot_y - 14), fill=SHARE_INK, width=2)
    domain = "jafo.live"
    draw.text((margin, foot_y), domain, font=f_foot, fill=SHARE_INK)
    if ts_str:
        tw = draw.textlength(ts_str, font=f_foot)
        draw.text((W - margin - tw, foot_y), ts_str, font=f_foot, fill=SHARE_INK_LT)

    img.save(out_path, "PNG", optimize=True)


def _make_audio_mp3(opus_files: list[Path], out_mp3: Path) -> None:
    """Concatenate one-or-more opus calls into a single MP3 for share download."""
    import subprocess
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    if len(opus_files) == 1:
        cmd = ["ffmpeg", "-y", "-loglevel", "error",
               "-i", str(opus_files[0]),
               "-c:a", "libmp3lame", "-b:a", "128k",
               str(out_mp3)]
    else:
        list_path = SHARE_CACHE_DIR / f".audio-concat-{out_mp3.stem}.txt"
        with open(list_path, "w") as f:
            f.write("ffconcat version 1.0\n")
            for a in opus_files:
                f.write(f"file '{a}'\n")
        cmd = ["ffmpeg", "-y", "-loglevel", "error",
               "-f", "concat", "-safe", "0", "-i", str(list_path),
               "-c:a", "libmp3lame", "-b:a", "128k",
               str(out_mp3)]
    subprocess.run(cmd, check=True, capture_output=True)


def _build_call_share(call_id: int, fmt: str = "square") -> tuple[Path, Path | None, Path | None] | None:
    if fmt not in SHARE_FORMATS:
        fmt = "square"
    conn = get_db()
    row = conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
    conn.close()
    if not row:
        return None
    cd = call_row_to_dict(row, load_talkgroup_metadata(), load_overrides())

    card_png, video_mp4, audio_mp3 = _share_paths("calls", call_id, fmt)
    blurb = cd.get("incident_summary") or cd.get("transcript") or "(no summary available)"
    if len(blurb) > 360:
        blurb = blurb[:357].rstrip() + "…"
    ts_str = _fmt_local(cd["start_time"] or int(time.time()), "%b %d, %Y · %I:%M %p")

    render_card(
        card_png, fmt=fmt,
        agency=cd.get("talkgroup_tag") or f"tg-{cd.get('talkgroup')}",
        city=cd.get("city") or "",
        service=cd.get("service_type") or "",
        blurb=blurb,
        severity=cd.get("incident_severity") or "unknown",
        ts_str=ts_str,
        icon_emoji=_emoji_for_call(cd),
    )

    if cd.get("audio_available") and cd.get("opus_path"):
        audio = CALLS_DIR / cd["opus_path"]
        if audio.exists():
            if not video_mp4.exists() or video_mp4.stat().st_mtime < card_png.stat().st_mtime:
                try:
                    make_video(card_png, [audio], video_mp4)
                except Exception as e:
                    print(f"[share] video gen failed for call {call_id} ({fmt}): {e}", file=sys.stderr)
            if not audio_mp3.exists() or audio_mp3.stat().st_mtime < audio.stat().st_mtime:
                try:
                    _make_audio_mp3([audio], audio_mp3)
                except Exception as e:
                    print(f"[share] mp3 gen failed for call {call_id}: {e}", file=sys.stderr)

    return (
        card_png,
        video_mp4 if video_mp4.exists() else None,
        audio_mp3 if audio_mp3.exists() else None,
    )


def _build_story_share(story_id: int, fmt: str = "square",
                       card_only: bool = False) -> tuple[Path, Path | None, Path | None] | None:
    """Build the share artifacts for a story.

    card_only=True skips the slow ffmpeg video render — critical for
    /api/share/story/<id>/card.png which is hit by WhatsApp / Facebook /
    Twitter scrapers with tight (~5s) timeouts.

    All artifacts are cached on disk in SHARE_CACHE_DIR; if the cached
    PNG already exists and is newer than the story row, it's reused.
    """
    if fmt not in SHARE_FORMATS:
        fmt = "square"
    conn = get_db()
    s = conn.execute("SELECT * FROM stories WHERE id = ?", (story_id,)).fetchone()
    if not s:
        conn.close()
        return None
    s = dict(s)
    story_mtime = float(s.get("last_call_at") or s.get("created_at") or 0)

    card_png, video_mp4, audio_mp3 = _share_paths("stories", story_id, fmt)

    # Fast path: card already cached and newer than the underlying story
    if card_only and card_png.exists() and card_png.stat().st_mtime >= story_mtime:
        conn.close()
        return card_png, None, None

    try:
        ids = json.loads(s.get("related_call_ids") or "[]")
    except json.JSONDecodeError:
        ids = []

    audios: list[Path] = []
    if ids and not card_only:
        placeholders = ",".join("?" * len(ids))
        cur = conn.execute(
            f"SELECT * FROM calls WHERE id IN ({placeholders}) ORDER BY start_time ASC",
            ids,
        )
        for r in cur:
            d = dict(r)
            if d.get("opus_path") and not d.get("audio_deleted"):
                ap = CALLS_DIR / d["opus_path"]
                if ap.exists():
                    audios.append(ap)
    conn.close()

    ts_str = _fmt_local(story_mtime or int(time.time()), "%b %d, %Y")
    if not card_png.exists() or card_png.stat().st_mtime < story_mtime:
        render_story_card(
            card_png, fmt=fmt,
            title=s.get("title") or "(untitled)",
            body=s.get("body") or "",
            severity=s.get("severity") or "unknown",
            ts_str=ts_str,
            talkgroup_tag=s.get("talkgroup_tag") or "",
        )

    if card_only:
        return card_png, None, None
    if audios:
        if not video_mp4.exists() or video_mp4.stat().st_mtime < card_png.stat().st_mtime:
            try:
                make_video(card_png, audios, video_mp4)
            except Exception as e:
                print(f"[share] video gen failed for story {story_id} ({fmt}): {e}", file=sys.stderr)
        if not audio_mp3.exists():
            try:
                _make_audio_mp3(audios, audio_mp3)
            except Exception as e:
                print(f"[share] mp3 gen failed for story {story_id}: {e}", file=sys.stderr)

    return (
        card_png,
        video_mp4 if video_mp4.exists() else None,
        audio_mp3 if audio_mp3.exists() else None,
    )


def _fmt_arg() -> str:
    f = (request.args.get("format") or "square").lower()
    return f if f in SHARE_FORMATS else "square"


@app.route("/api/share/call/<int:call_id>/card.png")
def share_call_card(call_id: int):
    res = _build_call_share(call_id, _fmt_arg())
    if not res: abort(404)
    card, _, _ = res
    return send_file(card, mimetype="image/png")


@app.route("/api/share/call/<int:call_id>/video.mp4")
def share_call_video(call_id: int):
    if not _share_media_allowed("call", call_id):
        abort(403, description="audio is private; ask the owner to share a link")
    fmt = _fmt_arg()
    res = _build_call_share(call_id, fmt)
    if not res: abort(404)
    _, video, _ = res
    if not video: abort(404, description="audio not available for this call")
    return send_file(video, mimetype="video/mp4", as_attachment=True,
                     download_name=f"jafo-call-{call_id}-{fmt}.mp4")


@app.route("/api/share/call/<int:call_id>/audio.mp3")
def share_call_audio(call_id: int):
    if not _share_media_allowed("call", call_id):
        abort(403, description="audio is private; ask the owner to share a link")
    res = _build_call_share(call_id)
    if not res: abort(404)
    _, _, audio = res
    if not audio: abort(404, description="audio not available for this call")
    return send_file(audio, mimetype="audio/mpeg", as_attachment=True,
                     download_name=f"jafo-call-{call_id}.mp3")


@app.route("/api/share/story/<int:story_id>/card.png")
def share_story_card(story_id: int):
    _sweep_share_cache()
    # card_only=True is critical: it skips the 30s ffmpeg video render that
    # would otherwise time out WhatsApp's link-preview scraper.
    res = _build_story_share(story_id, _fmt_arg(), card_only=True)
    if not res: abort(404)
    card, _, _ = res
    resp = send_file(card, mimetype="image/png")
    # 24h cache so social scrapers re-fetch happily and CDNs do their thing
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/api/share/story/<int:story_id>/video.mp4")
def share_story_video(story_id: int):
    if not _share_media_allowed("story", story_id):
        abort(403, description="audio is private; ask the owner to share a link")
    fmt = _fmt_arg()
    res = _build_story_share(story_id, fmt)
    if not res: abort(404)
    _, video, _ = res
    if not video: abort(404, description="audio not available for this story")
    return send_file(video, mimetype="video/mp4", as_attachment=True,
                     download_name=f"jafo-story-{story_id}-{fmt}.mp4")


@app.route("/api/share/story/<int:story_id>/audio.mp3")
def share_story_audio(story_id: int):
    if not _share_media_allowed("story", story_id):
        abort(403, description="audio is private; ask the owner to share a link")
    res = _build_story_share(story_id)
    if not res: abort(404)
    _, _, audio = res
    if not audio: abort(404, description="audio not available for this story")
    return send_file(audio, mimetype="audio/mpeg", as_attachment=True,
                     download_name=f"jafo-story-{story_id}.mp3")


def _share_base_url() -> str:
    scheme = request.headers.get("X-Forwarded-Proto") or ("https" if request.is_secure else "http")
    host = request.headers.get("X-Forwarded-Host") or request.host
    return f"{scheme}://{host}"


@app.route("/api/share/grant", methods=["POST"])
def create_share_grant():
    """Mint an unguessable share link that unlocks ONE call/story's audio so the
    owner can share it. Owner (node token) or admin only. Body: {kind, id,
    ttl_days?}. The edge proxies to the hub (where the audio + grants live)."""
    if _is_edge_node():
        hub_url = os.environ.get("JAFO_HUB_URL", "").strip().rstrip("/")
        if not hub_url:
            abort(503)
        try:
            import requests as _r
            resp = _r.post(f"{hub_url}/api/share/grant",
                           headers={**_node_auth_headers(), "Content-Type": "application/json"},
                           data=request.get_data(), timeout=8)
        except Exception as e:
            print(f"[share-grant] hub proxy failed: {e}", file=sys.stderr)
            abort(502)
        return resp.text, resp.status_code, {"Content-Type": resp.headers.get("Content-Type", "application/json")}

    body = request.get_json(silent=True) or {}
    kind = (body.get("kind") or "").strip()
    if kind not in ("call", "story"):
        return jsonify({"error": "kind must be 'call' or 'story'"}), 400
    try:
        target_id = int(body.get("id"))
    except (TypeError, ValueError):
        return jsonify({"error": "numeric id required"}), 400

    if _admin_ok(request):
        created_by = "admin"
    else:
        nid = _node_id_from_token(request)
        owns = _node_owns_call(nid, target_id) if kind == "call" else _node_owns_story(nid, target_id)
        if not owns:
            return jsonify({"error": "unauthorized"}), 401
        conn = get_db()
        try:
            row = conn.execute("SELECT slug FROM nodes WHERE id = ?", (nid,)).fetchone()
        finally:
            conn.close()
        created_by = row["slug"] if row and row["slug"] else f"node:{nid}"

    expires_at = None
    try:
        ttl_days = int(body.get("ttl_days")) if body.get("ttl_days") is not None else 0
        if ttl_days > 0:
            expires_at = int(time.time()) + ttl_days * 86400
    except (TypeError, ValueError):
        expires_at = None

    token = secrets.token_urlsafe(18)
    conn = get_db()
    try:
        conn.execute(
            """INSERT INTO share_grants
               (token, kind, target_id, created_by, created_at, expires_at, revoked)
               VALUES (?, ?, ?, ?, ?, ?, 0)""",
            (token, kind, target_id, created_by, int(time.time()), expires_at))
        conn.commit()
    finally:
        conn.close()

    base = _share_base_url()
    return jsonify({
        "token": token, "kind": kind, "id": target_id, "expires_at": expires_at,
        "share_url": f"{base}/share/{kind}/{target_id}?grant={token}",
        "audio_url": f"{base}/api/share/{kind}/{target_id}/audio.mp3?grant={token}",
        "video_url": f"{base}/api/share/{kind}/{target_id}/video.mp4?grant={token}",
    })


@app.route("/api/share/grant/<token>", methods=["DELETE"])
def revoke_share_grant(token: str):
    """Revoke a previously-minted share link (owner or admin). The link stops
    unlocking audio immediately."""
    if _is_edge_node():
        hub_url = os.environ.get("JAFO_HUB_URL", "").strip().rstrip("/")
        if not hub_url:
            abort(503)
        try:
            import requests as _r
            resp = _r.delete(f"{hub_url}/api/share/grant/{token}",
                             headers=_node_auth_headers(), timeout=8)
        except Exception as e:
            print(f"[share-grant] hub revoke proxy failed: {e}", file=sys.stderr)
            abort(502)
        return resp.text, resp.status_code, {"Content-Type": resp.headers.get("Content-Type", "application/json")}

    conn = get_db()
    try:
        g = conn.execute("SELECT * FROM share_grants WHERE token = ?", (token,)).fetchone()
        if not g:
            return jsonify({"error": "not found"}), 404
        if not _admin_ok(request):
            nid = _node_id_from_token(request)
            owns = (_node_owns_call(nid, g["target_id"]) if g["kind"] == "call"
                    else _node_owns_story(nid, g["target_id"]))
            if not owns:
                return jsonify({"error": "unauthorized"}), 401
        conn.execute("UPDATE share_grants SET revoked = 1 WHERE token = ?", (token,))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "revoked": token})


@app.route("/share/call/<int:call_id>")
def share_call_page(call_id: int):
    """OpenGraph-tagged page for Facebook share-dialog scraping."""
    conn = get_db()
    row = conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
    conn.close()
    if not row: abort(404)
    cd = call_row_to_dict(row, load_talkgroup_metadata(), load_overrides())
    title = cd.get("talkgroup_tag") or f"Call #{call_id}"
    description = (cd.get("incident_summary") or cd.get("transcript") or "")[:200]
    return render_template(
        "share.html",
        kind="call", id=call_id,
        title=title, description=description,
        node_name=NODE_NAME,
    )


@app.route("/share/story/<int:story_id>")
def share_story_page(story_id: int):
    # Edge nodes don't own the stories table — redirect viewers to the hub
    # so the shared URL resolves correctly and Open Graph scrapers see real
    # data (jafo.live, not jafo.local).
    if _is_edge_node():
        hub_url = os.environ.get("JAFO_HUB_URL", "https://jafo.live").rstrip("/")
        return redirect(f"{hub_url}/share/story/{story_id}", code=302)

    conn = get_db()
    row = conn.execute("SELECT * FROM stories WHERE id = ?", (story_id,)).fetchone()
    if not row:
        conn.close()
        abort(404)
    # Skip the increment when the requester is a social-media unfurler
    # (WhatsApp/Facebook/Twitter etc. — we want human visits, not scrape bots).
    ua = (request.headers.get("User-Agent") or "").lower()
    is_bot = any(s in ua for s in ("whatsapp", "facebookexternalhit", "twitterbot",
                                    "linkedinbot", "slackbot", "telegrambot", "discordbot",
                                    "googlebot", "bingbot", "preview"))
    if not is_bot:
        try:
            conn.execute("UPDATE stories SET views = COALESCE(views, 0) + 1 WHERE id = ?",
                         (story_id,))
            conn.commit()
        except sqlite3.OperationalError:
            pass  # views column not migrated yet — ignore
    s = dict(row)

    try:
        ids = json.loads(s.get("related_call_ids") or "[]")
    except json.JSONDecodeError:
        ids = []

    # Audio plays on the public share page ONLY with a valid share grant for this
    # story (the owner's explicit "share this" link). Otherwise the page shows the
    # transcript/analysis with no player.
    g = _grant_for(request)
    grant_tok = (request.args.get("grant") or "").strip()
    audio_ok = bool(g and g["kind"] == "story" and g["target_id"] == story_id)

    calls = []
    if ids:
        placeholders = ",".join("?" * len(ids))
        cur = conn.execute(
            f"""SELECT id, start_time, duration_sec, opus_path, audio_deleted,
                       talkgroup_tag, transcript, incident_units
                FROM calls WHERE id IN ({placeholders})
                ORDER BY start_time ASC""",
            ids,
        )
        for r in cur:
            d = dict(r)
            if audio_ok and d.get("opus_path") and not d.get("audio_deleted"):
                d["audio_url"] = f"/audio/{d['opus_path']}?grant={grant_tok}"
            else:
                d["audio_url"] = None
            d["start_time_str"] = _fmt_local(d["start_time"], "%H:%M") if d.get("start_time") else ""
            d["duration_sec"] = int(d.get("duration_sec") or 0) or None
            calls.append(d)
    conn.close()

    first_time_str = ""
    if calls:
        first_time_str = _fmt_local(calls[0]["start_time"], "%b %-d, %-I:%M %p")

    # Best-effort canonical URL: prefer X-Forwarded-Host (nginx), else Host header.
    share_url = request.headers.get("X-Forwarded-Host") or request.host
    scheme = request.headers.get("X-Forwarded-Proto") or ("https" if request.is_secure else "http")
    share_url = f"{scheme}://{share_url}"

    return render_template(
        "share.html",
        kind="story", id=story_id,
        title=s.get("title") or f"Story #{story_id}",
        description=s.get("body") or "",
        severity=s.get("severity") or "unknown",
        talkgroup_tag=s.get("talkgroup_tag") or "",
        first_time_str=first_time_str,
        calls=calls,
        node_name=NODE_NAME,
        share_url=share_url,
    )


# =============================================================================
# Geocoding + heatmap
#
# We geocode the `incident_location` text Claude already extracts (e.g.
# "FM 1015 and Mile 7", "2861 SWAT Drive"), cache results forever, and serve a
# heatmap layer that points at real addresses where we have them and falls
# back to talkgroup-derived city centroids otherwise. Calls that have neither
# (would otherwise dump on the RGV centroid) are skipped — the heatmap should
# only show real places.
# =============================================================================
GEOCODE_DDL = """
CREATE TABLE IF NOT EXISTS geocoded_locations (
    location_text TEXT PRIMARY KEY,
    lat           REAL,
    lng           REAL,
    source        TEXT,
    error         TEXT,
    created_at    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_geocode_loc ON geocoded_locations(location_text);
"""

NOMINATIM_HEADERS = {"User-Agent": "jafo/1.0 (RGV public-safety observatory; +https://github.com/Drew-CodeRGV/jafo)"}
NOMINATIM_LAST_REQ_T = 0.0
NOMINATIM_LOCK = threading.Lock()

# Strings that look like addresses but Claude flagged with "unknown" — skip them
GEOCODE_BAD_TEXTS = {"unknown", "n/a", "na", "?", "none", "null", ""}


def ensure_geocode_table() -> None:
    conn = get_db()
    conn.executescript(GEOCODE_DDL)
    conn.commit()
    conn.close()


def _geocode_one(text: str) -> tuple[float, float] | None:
    """Single Nominatim lookup, RGV-bounded, rate-limited to 1 req/sec."""
    global NOMINATIM_LAST_REQ_T
    if not text or text.strip().lower() in GEOCODE_BAD_TEXTS:
        return None
    if len(text) < 4 or len(text) > 200:
        return None

    # West, South, East, North — covers the RGV plus a buffer
    viewbox = "-99.20,25.70,-97.00,26.70"
    region_hint = REGION or "Texas"
    query = text if region_hint.lower() in text.lower() else f"{text}, {region_hint}"

    with NOMINATIM_LOCK:
        now = time.time()
        wait = 1.05 - (now - NOMINATIM_LAST_REQ_T)
        if wait > 0:
            time.sleep(wait)
        NOMINATIM_LAST_REQ_T = time.time()

    try:
        import requests
        r = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={
                "q": query, "format": "json", "limit": 1,
                "viewbox": viewbox, "bounded": 1,
            },
            headers=NOMINATIM_HEADERS,
            timeout=8,
        )
        r.raise_for_status()
        results = r.json() or []
        if results:
            return float(results[0]["lat"]), float(results[0]["lon"])
    except Exception as e:
        print(f"[geocode] {text!r} failed: {e}", file=sys.stderr)
    return None


def geocode_pending(max_count: int = 8) -> int:
    """Geocode up to N un-cached recent locations. Returns count processed."""
    conn = get_db()
    cur = conn.execute("""
        SELECT DISTINCT incident_location AS loc
        FROM calls
        WHERE incident_location IS NOT NULL
          AND TRIM(incident_location) != ''
          AND processed_at > strftime('%s', 'now', '-2 day')
          AND incident_location NOT IN (SELECT location_text FROM geocoded_locations)
        LIMIT ?
    """, (max_count,))
    pending = [r["loc"] for r in cur]
    conn.close()

    if not pending:
        return 0

    for loc in pending:
        coords = _geocode_one(loc)
        conn = get_db()
        if coords:
            conn.execute("""
                INSERT OR REPLACE INTO geocoded_locations
                  (location_text, lat, lng, source, created_at)
                VALUES (?, ?, ?, ?, ?)
            """, (loc, coords[0], coords[1], "nominatim", int(time.time())))
        else:
            conn.execute("""
                INSERT OR REPLACE INTO geocoded_locations
                  (location_text, error, created_at)
                VALUES (?, ?, ?)
            """, (loc, "no_match", int(time.time())))
        conn.commit()
        conn.close()
    return len(pending)


def _heatmap_loop():
    """Background geocoding — called by the existing stories leader thread."""
    while True:
        try:
            geocode_pending(max_count=8)
        except Exception as e:
            print(f"[geocode] loop error: {e}", file=sys.stderr)
        time.sleep(180)  # every 3 min


def _start_heatmap_thread():
    ensure_geocode_table()
    _ensure_stories_views_col()
    t = threading.Thread(target=_heatmap_loop, daemon=True, name="geocode-loop")
    t.start()


@app.route("/api/heatmap")
def heatmap_points():
    """Aggregated points for the heatmap layer. Skips unknowns.

    Query params:
      hours       (default 24, max 168) — coarse window in hours
      window_sec  (optional) — fine-grained window in seconds. Overrides
                   `hours` and switches to start_time-based filtering for
                   the live decay heatmap.
    """
    window_sec = request.args.get("window_sec", type=int)
    if window_sec is not None:
        window_sec = max(10, min(window_sec, 86400))
        cutoff_st = int(time.time()) - window_sec
        time_filter_sql = "start_time > ?"
        time_filter_arg = cutoff_st
    else:
        hours = max(1, min(int(request.args.get("hours", default=24)), 168))
        cutoff_pr = int(time.time()) - hours * 3600
        time_filter_sql = "processed_at > ?"
        time_filter_arg = cutoff_pr

    conn = get_db()
    cur = conn.execute(f"""
        SELECT id, talkgroup, incident_location, start_time
        FROM calls
        WHERE status = 'kept' AND {time_filter_sql}
    """, (time_filter_arg,))
    calls = [dict(r) for r in cur]

    cur = conn.execute("""
        SELECT location_text, lat, lng FROM geocoded_locations
        WHERE lat IS NOT NULL AND lng IS NOT NULL
    """)
    geocoded = {r["location_text"]: (r["lat"], r["lng"]) for r in cur}
    conn.close()

    overrides = load_overrides()
    csv_meta = load_talkgroup_metadata()

    # When window_sec mode is active, include start_time so the client can do
    # time-decay weighting (fade-out over a few seconds). When in coarse
    # `hours` mode, the 4th element is 0 and the client treats all weights
    # as static.
    decay_mode = window_sec is not None
    points: list[list[float]] = []
    address_hits = 0
    city_hits = 0
    for c in calls:
        st = c.get("start_time") or 0
        # Prefer a geocoded street/address — most precise
        loc_text = (c.get("incident_location") or "").strip()
        if loc_text and loc_text in geocoded:
            lat, lng = geocoded[loc_text]
            pt = [lat, lng, 1.0]
            if decay_mode: pt.append(st)
            points.append(pt)
            address_hits += 1
            continue

        # Fall back to talkgroup-level city centroid, weighted lower
        tg = c["talkgroup"]
        ov = overrides.get(tg, {})
        if ov.get("lat") is not None and ov.get("lng") is not None:
            pt = [ov["lat"], ov["lng"], 0.5]
            if decay_mode: pt.append(st)
            points.append(pt)
            city_hits += 1
            continue

        city = ov.get("city") or csv_meta.get(tg, {}).get("category") or ""
        (lat, lng), matched = lookup_city_coord(city)
        if matched:
            pt = [lat, lng, 0.5]
            if decay_mode: pt.append(st)
            points.append(pt)
            city_hits += 1
        # No real location → skip (don't pile on the centroid)

    return jsonify({
        "points": points,
        "address_hits": address_hits,
        "city_hits": city_hits,
        "total": len(points),
        "geocoded_locations": len(geocoded),
        "now": int(time.time()),
    })


# -----------------------------------------------------------------------------
# Cellular network monitor — surfaces serving + neighbor cells observed by the
# M.2 modem, plus an outage/quality dashboard. Data comes from jafo-cellmon.
# -----------------------------------------------------------------------------
@app.route("/cell-network")
def cell_network_page():
    return render_template("cell_network.html",
                           node_name=NODE_NAME,
                           is_hub=not _is_edge_node(),
                           hub_link=_hub_link_for_this_node())


@app.route("/api/cell/sites")
def api_cell_sites():
    """All known sites + last-seen + last RSRP. Includes geo if known."""
    cutoff_min = max(1, min(int(request.args.get("hours", 24)), 168)) * 3600
    cutoff = int(time.time()) - cutoff_min
    conn = get_db()
    rows = conn.execute("""
        SELECT * FROM cell_sites
        WHERE last_seen_at >= ?
        ORDER BY last_seen_at DESC
    """, (cutoff,)).fetchall()
    conn.close()
    return jsonify({
        "now":   int(time.time()),
        "count": len(rows),
        "sites": [dict(r) for r in rows],
    })


@app.route("/api/cell/observations")
def api_cell_observations():
    """Recent observations across all cells, optionally filtered by site_id."""
    minutes = max(1, min(int(request.args.get("minutes", 60)), 24 * 60))
    cutoff = int(time.time()) - minutes * 60
    site_id = request.args.get("site_id")
    conn = get_db()
    if site_id:
        site = conn.execute("SELECT * FROM cell_sites WHERE id = ?",
                            (site_id,)).fetchone()
        if not site:
            conn.close()
            return jsonify({"error": "site_id not found"}), 404
        rows = conn.execute("""
            SELECT * FROM cell_observations
            WHERE observed_at >= ?
              AND ((cell_id IS NOT NULL AND cell_id = ?) OR
                   (cell_id IS NULL AND pci = ? AND earfcn = ? AND rat = ?))
            ORDER BY observed_at DESC
            LIMIT 2000
        """, (cutoff, site["cell_id"], site["pci"], site["earfcn"], site["rat"])).fetchall()
    else:
        rows = conn.execute("""
            SELECT * FROM cell_observations
            WHERE observed_at >= ?
            ORDER BY observed_at DESC
            LIMIT 2000
        """, (cutoff,)).fetchall()
    conn.close()
    return jsonify({
        "now":          int(time.time()),
        "minutes":      minutes,
        "count":        len(rows),
        "observations": [dict(r) for r in rows],
    })


@app.route("/api/cell/asr")
def api_cell_asr():
    """ASR towers that have at least one cell_site pinned to them — i.e.
    only towers we're actually observing. Each row carries cell-aggregate
    metadata (count, operators present, dominant operator, max RSRP) so
    the map marker can be sized + colored to communicate at a glance
    'how busy is this tower in our observations'."""
    conn = get_db()
    rows = conn.execute("""
        SELECT a.asr_number, a.owner, a.structure_type, a.height_m,
               a.lat, a.lng, a.city, a.state,
               COUNT(s.id)                      AS cell_count,
               GROUP_CONCAT(DISTINCT s.operator) AS operators,
               MAX(s.last_rsrp_dbm)              AS max_rsrp_dbm
        FROM fcc_asr a
        JOIN cell_sites s ON s.asr_number = a.asr_number
        WHERE a.lat IS NOT NULL AND a.lng IS NOT NULL
        GROUP BY a.asr_number
        ORDER BY cell_count DESC
    """).fetchall()
    towers = []
    for r in rows:
        d = dict(r)
        d["operators"] = sorted([o for o in (d.get("operators") or "").split(",") if o])
        d["dominant_operator"] = d["operators"][0] if d["operators"] else None
        towers.append(d)
    conn.close()
    return jsonify({
        "now":    int(time.time()),
        "count":  len(towers),
        "towers": towers,
    })


@app.route("/api/cell/quality")
def api_cell_quality():
    """Aggregate dashboard data — counts + averages per operator + serving cell + recent state changes."""
    now_ts = int(time.time())
    one_h  = now_ts -    3600
    six_h  = now_ts - 6 *3600
    day    = now_ts - 24*3600

    conn = get_db()
    # Newest serving cell
    serving_row = conn.execute("""
        SELECT * FROM cell_observations
        WHERE is_serving = 1
        ORDER BY observed_at DESC LIMIT 1
    """).fetchone()
    serving = dict(serving_row) if serving_row else None

    # Per-operator visibility right now (= sites seen in the last hour)
    op_rows = conn.execute("""
        SELECT operator, COUNT(*) AS n, AVG(last_rsrp_dbm) AS avg_rsrp
        FROM cell_sites
        WHERE last_seen_at >= ? AND operator IS NOT NULL
        GROUP BY operator
        ORDER BY n DESC
    """, (one_h,)).fetchall()

    # Sites that were active in the last 24h but haven't been seen in the last hour
    stale_rows = conn.execute("""
        SELECT id, site_key, operator, rat, band, pci, cell_id, last_rsrp_dbm,
               last_seen_at, lat, lng
        FROM cell_sites
        WHERE last_seen_at < ? AND last_seen_at >= ?
        ORDER BY last_seen_at DESC
        LIMIT 50
    """, (one_h, day)).fetchall()

    # New sites that appeared today (first_seen in last 24h)
    new_rows = conn.execute("""
        SELECT id, site_key, operator, rat, band, pci, cell_id, last_rsrp_dbm,
               first_seen_at, last_seen_at, lat, lng
        FROM cell_sites
        WHERE first_seen_at >= ?
        ORDER BY first_seen_at DESC
        LIMIT 50
    """, (day,)).fetchall()

    # Total visible sites in the last hour, vs the day average per hour
    counts = conn.execute("""
        SELECT
          (SELECT COUNT(*) FROM cell_sites WHERE last_seen_at >= ?) AS sites_1h,
          (SELECT COUNT(*) FROM cell_sites WHERE last_seen_at >= ?) AS sites_6h,
          (SELECT COUNT(*) FROM cell_sites WHERE last_seen_at >= ?) AS sites_24h,
          (SELECT COUNT(*) FROM cell_observations WHERE observed_at >= ?) AS obs_1h,
          (SELECT COUNT(*) FROM cell_observations WHERE observed_at >= ?) AS obs_24h
    """, (one_h, six_h, day, one_h, day)).fetchone()
    conn.close()

    return jsonify({
        "now":         now_ts,
        "serving":     serving,
        "operators":   [dict(r) for r in op_rows],
        "stale_sites": [dict(r) for r in stale_rows],
        "new_sites":   [dict(r) for r in new_rows],
        "counts":      dict(counts) if counts else {},
    })


@app.route("/api/recent-calls-geo")
def recent_calls_geo():
    """Calls in the last N minutes with lat/lng + minimal metadata, for the
    3D-map overlay so users can correlate radio activity with aircraft positions
    (e.g., medevac helicopter responding to an MVA on the same map view)."""
    minutes = max(1, min(int(request.args.get("minutes", 15)), 120))
    cutoff = int(time.time()) - minutes * 60

    conn = get_db()
    cur = conn.execute("""
        SELECT id, talkgroup, talkgroup_tag, incident_type, incident_severity,
               incident_summary, incident_location, start_time, duration_sec
        FROM calls
        WHERE status = 'kept' AND start_time > ?
        ORDER BY start_time DESC
        LIMIT 500
    """, (cutoff,))
    rows = [dict(r) for r in cur]
    cur = conn.execute("""
        SELECT location_text, lat, lng FROM geocoded_locations
        WHERE lat IS NOT NULL AND lng IS NOT NULL
    """)
    geocoded = {r["location_text"]: (r["lat"], r["lng"]) for r in cur}
    conn.close()

    overrides = load_overrides()
    csv_meta = load_talkgroup_metadata()

    out = []
    for c in rows:
        loc_text = (c.get("incident_location") or "").strip()
        lat = lng = None
        precise = False
        if loc_text and loc_text in geocoded:
            lat, lng = geocoded[loc_text]
            precise = True
        else:
            tg = c["talkgroup"]
            ov = overrides.get(tg, {})
            if ov.get("lat") is not None and ov.get("lng") is not None:
                lat, lng = ov["lat"], ov["lng"]
            else:
                city = ov.get("city") or csv_meta.get(tg, {}).get("category") or ""
                (lat, lng), matched = lookup_city_coord(city)
                if not matched:
                    continue  # no usable location at all — skip

        tag = (c.get("talkgroup_tag") or "").upper()
        if "FD" in tag or "FIRE" in tag:
            kind = "fire"
        elif "EMS" in tag or "MMH" in tag or "MEDIC" in tag or "AMBU" in tag or "HOSP" in tag:
            kind = "ems"
        elif any(x in tag for x in ("PD", "DPS", "POLICE", "SHERIFF", "CONST")):
            kind = "law"
        else:
            kind = "other"

        out.append({
            "id":                 c["id"],
            "lat":                lat,
            "lng":                lng,
            "precise":            precise,
            "talkgroup":          c["talkgroup"],
            "talkgroup_tag":      c.get("talkgroup_tag"),
            "incident_type":      c.get("incident_type"),
            "incident_severity":  c.get("incident_severity"),
            "incident_summary":   c.get("incident_summary"),
            "incident_location":  c.get("incident_location"),
            "start_time":         c["start_time"],
            "kind":               kind,
        })

    return jsonify({
        "now":     int(time.time()),
        "minutes": minutes,
        "count":   len(out),
        "calls":   out,
    })


@app.context_processor
def _inject_edge_scope():
    # Location-dynamic UI label, written to .env by relocate.py on each move.
    return {"system_label": os.environ.get("JAFO_SYSTEM_LABEL", "P25 TRUNKED")}


@app.route("/api/map-config")
def map_config():
    """Bounds + center for the live map. Frontend uses these to fit the view.

    With ?region=<slug> the view is scoped to that region's configured
    center/bbox (falls back to a box around its center, then to RGV)."""
    region_slug = request.args.get("region")
    if region_slug:
        conn = get_db()
        r = conn.execute(
            """SELECT default_lat, default_lng, default_zoom,
                      bbox_north, bbox_south, bbox_east, bbox_west
               FROM regions WHERE slug = ?""", (region_slug,)).fetchone()
        conn.close()
        if r and r["default_lat"] is not None:
            center = [r["default_lat"], r["default_lng"]]
            if r["bbox_north"] is not None:
                bounds = [[r["bbox_south"], r["bbox_west"]],
                          [r["bbox_north"], r["bbox_east"]]]
            else:
                d = 0.45  # ~50 km box around the center when no bbox is set
                bounds = [[center[0] - d, center[1] - d],
                          [center[0] + d, center[1] + d]]
            return jsonify({"center": center, "bounds": bounds})
    # Edge node: env JAFO_MAP_LAT/LNG (written by relocate.py on each move) make
    # the local map follow the node's current location without a regions table.
    _lat, _lng = os.environ.get("JAFO_MAP_LAT"), os.environ.get("JAFO_MAP_LNG")
    if _lat and _lng:
        try:
            c = [float(_lat), float(_lng)]; d = 0.45
            return jsonify({"center": c,
                            "bounds": [[c[0]-d, c[1]-d], [c[0]+d, c[1]+d]]})
        except ValueError:
            pass
    return jsonify({
        "center": list(RGV_CENTER),
        "bounds": [list(RGV_BOUNDS[0]), list(RGV_BOUNDS[1])],
    })


# -----------------------------------------------------------------------------
# Air traffic — proxies adsb.lol (free, no auth, AWS-friendly — OpenSky blocks
# AWS IP ranges on its anonymous tier). Cached server-side for 60s so all
# viewers share one upstream poll.
# -----------------------------------------------------------------------------
_AIRCRAFT_CACHE: dict[str, dict] = {}   # region_slug → {"ts", "payload"}
_AIRCRAFT_LOCK = threading.Lock()
AIRCRAFT_TTL_SEC = 20  # poll adsb.lol every 20s (local readsb refreshes every 2s)
_AIRCRAFT_CLOUD_CACHE: dict = {}  # region -> (ts, adsb.lol payload)

# Local ADS-B feed — written by a co-resident decoder every ~1s.
# We prefer this over adsb.lol when available: faster updates, better
# low-altitude coverage, no rate limits, no internet dependency.
# Probe every common decoder's path so the integration works whether
# the user ends up running readsb, dump1090-fa, dump1090-mutability, etc.
LOCAL_ADSB_PATHS = (
    "/run/dump1090-fa/aircraft.json",          # FlightAware fork (most common)
    "/run/readsb/aircraft.json",               # readsb (when built with RTL)
    "/run/dump1090-mutability/aircraft.json",  # older mutability fork
    "/run/dump1090/aircraft.json",             # generic
)
LOCAL_ADSB_FRESHNESS_SEC = 5    # older than this = decoder stopped


def _load_local_readsb() -> dict | None:
    """Read whichever local decoder is running. Returns adsb.lol-shaped
    payload or None if no decoder produced fresh data."""
    import json as _json, os as _os
    now_t = time.time()
    for path in LOCAL_ADSB_PATHS:
        try:
            st = _os.stat(path)
            if now_t - st.st_mtime > LOCAL_ADSB_FRESHNESS_SEC:
                continue
            with open(path, "r") as f:
                data = _json.load(f)
            return {"ac": data.get("aircraft", []), "now": data.get("now")}
        except (FileNotFoundError, PermissionError, _json.JSONDecodeError, OSError):
            continue
    return None

# Per-aircraft positional history for trail rendering. Keyed by icao24.
# Kept in memory (small) — at ~10-30 active aircraft × 90 points × ~32 bytes
# per point that's < 90 KB. Lost on web restart, which is fine.
_AIRCRAFT_HISTORY: dict[str, list[tuple[int, float, float, int | None]]] = {}
_AIRCRAFT_HISTORY_LOCK = threading.Lock()
TRAIL_MAX_POINTS = 90          # ~30 minutes at 20s polling
TRAIL_TTL_SEC    = 30 * 60     # drop a plane's trail after 30 min of silence

# Airports we annotate with departing/arriving lines when an aircraft is in
# the bbox, low, and climbing/descending near one. Coordinates from FAA AFD.
RGV_AIRPORTS = [
    {"icao": "KMFE", "name": "McAllen Intl",          "lat": 26.17578, "lon": -98.23861},
    {"icao": "KHRL", "name": "Valley Intl (Harlingen)","lat": 26.22844, "lon": -97.65436},
    {"icao": "KBRO", "name": "Brownsville/SPI",       "lat": 25.90681, "lon": -97.42589},
    {"icao": "KEDB", "name": "Edinburg Intl",         "lat": 26.44167, "lon": -98.12083},
    {"icao": "KRWV", "name": "Caldwell (Mid-Valley)", "lat": 26.17556, "lon": -97.97306},
]

def _haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    import math
    R_NM = 3440.065  # earth radius in nautical miles
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return 2 * R_NM * math.asin(math.sqrt(a))

# Maps the 3-letter ICAO airline code (first 3 chars of an airline callsign)
# to the 2-letter IATA code we use to fetch a logo from images.kiwi.com.
# Scoped to carriers that actually fly in or over the RGV; anything else
# falls through to "no logo, just the callsign as a chip."
_AIRLINE_ICAO_TO_IATA = {
    # US majors / LCC
    "AAL": "AA", "DAL": "DL", "UAL": "UA", "SWA": "WN",
    "FFT": "F9", "NKS": "NK", "AAY": "G4", "ASA": "AS",
    "JBU": "B6", "HAL": "HA",
    # US regional partners
    "ENY": "MQ", "EDV": "9E", "SKW": "OO", "RPA": "YX",
    "PDT": "ZW", "JIA": "OH",
    # Mexico
    "AMX": "AM", "VOI": "Y4", "VIV": "VB", "MAA": "MX",
    "AIJ": "4O", "AVA": "AV",
    # Cargo
    "FDX": "FX", "UPS": "5X", "GTI": "5Y", "ABX": "GB",
    "CKS": "K4", "ATN": "8C", "ASH": "8L", "CFS": "CC",
    # Hemisphere carriers that overfly
    "ACA": "AC", "WJA": "WS", "CMP": "CM", "LAN": "LA",
    "TAM": "JJ", "LRC": "LR",
}


@app.route("/api/aircraft")
def api_aircraft():
    region_slug = request.args.get("region", "rgv")
    conn = get_db()
    r = conn.execute("""
        SELECT bbox_north, bbox_south, bbox_east, bbox_west
        FROM regions WHERE slug = ?
    """, (region_slug,)).fetchone()
    conn.close()
    if not r or r["bbox_north"] is None:
        return jsonify({"error": "region has no bbox", "aircraft": []}), 404

    south, west, north, east = r["bbox_south"], r["bbox_west"], r["bbox_north"], r["bbox_east"]
    now = time.time()

    with _AIRCRAFT_LOCK:
        cached = _AIRCRAFT_CACHE.get(region_slug)
        # When the cached payload came from local readsb, it's cheap to
        # refresh (file read), so use a much tighter cache window for
        # near-real-time updates of choppers etc. that motivated this work.
        # Real-time: the merged payload refreshes every 2 s (local readsb is a
        # file read); only the adsb.lol pull below keeps its own slower cache.
        cache_ttl = 2
        if cached and now - cached["ts"] < cache_ttl:
            return jsonify(cached["payload"])

        try:
            # Hybrid feed: pull both local readsb and adsb.lol, then merge by
            # ICAO hex. Aircraft seen by both are "verified"; aircraft seen
            # only by the cloud are still shown (loaded into the map at
            # reduced confidence) so we get a complete picture of the
            # airspace, not just what our antenna can hear. Aircraft seen
            # only by us locally is rare but possible (our antenna closer
            # than the nearest crowd-sourced receiver).
            local_data = _load_local_readsb()

            cloud_data = None
            _cc = _AIRCRAFT_CLOUD_CACHE.get(region_slug)
            if _cc and now - _cc[0] < AIRCRAFT_TTL_SEC:
                cloud_data = _cc[1]
            else:
              try:
                import requests as _r
                lat_c = (north + south) / 2.0
                lon_c = (east + west) / 2.0
                import math
                dlat_nm = (north - south) / 2.0 * 60.0
                dlon_nm = (east - west) / 2.0 * 60.0 * math.cos(math.radians(lat_c))
                radius_nm = max(60, int(math.hypot(dlat_nm, dlon_nm)) + 10)
                # adsb.lol rate-limits (429) at times; fall through to other
                # readsb-format community feeds (all return {"ac": [...]}).
                last_err = None
                for url in (f"https://api.adsb.lol/v2/lat/{lat_c}/lon/{lon_c}/dist/{radius_nm}",
                            f"https://opendata.adsb.fi/api/v2/lat/{lat_c}/lon/{lon_c}/dist/{min(radius_nm, 250)}",
                            f"https://api.airplanes.live/v2/point/{lat_c}/{lon_c}/{min(radius_nm, 250)}"):
                    try:
                        resp = _r.get(url, timeout=8, headers={"User-Agent": "jafo/1.0 (https://jafo.live)"})
                        resp.raise_for_status()
                        cloud_data = resp.json() or {}
                        if cloud_data.get("ac") is None and cloud_data.get("aircraft") is not None:
                            cloud_data["ac"] = cloud_data["aircraft"]
                        cloud_data["_feed"] = url.split("/")[2]
                        break
                    except Exception as e:
                        last_err = e
                        cloud_data = None
                if cloud_data is None:
                    raise last_err or RuntimeError("no cloud feed")
                _AIRCRAFT_CLOUD_CACHE[region_slug] = (now, cloud_data)
              except Exception as e:
                # Cloud miss isn't fatal — reuse the last good pull briefly, else local-only.
                cloud_data = _cc[1] if (_cc and now - _cc[0] < 120) else None

            # Merge by hex. Local fields win when both have a value (lower
            # latency, fewer hops). For metadata that's typically richer on
            # the cloud side (dbFlags / desc / r / t / category), we keep
            # whatever's non-empty — usually cloud's value when local lacks.
            local_acs = (local_data or {}).get("ac") or []
            cloud_acs = (cloud_data or {}).get("ac") or []
            merged: dict[str, dict] = {}
            for src_name, src_list in (("local", local_acs), ("cloud", cloud_acs)):
                for a in src_list:
                    hex_id = (a.get("hex") or "").lower()
                    if not hex_id:
                        continue
                    if hex_id not in merged:
                        merged[hex_id] = {**a, "_seen": {src_name}}
                    else:
                        merged[hex_id]["_seen"].add(src_name)
                        # Fill in any field that's missing on the existing
                        # record. Local came first, so cloud's keys only
                        # land if local didn't have them.
                        for k, v in a.items():
                            if v not in (None, "", [], {}) and merged[hex_id].get(k) in (None, "", [], {}):
                                merged[hex_id][k] = v

            data = {
                "ac":  list(merged.values()),
                "now": (local_data or cloud_data or {}).get("now"),
            }

            # Build a human label for the data source: which feeds did we
            # successfully pull from this poll?
            if local_data and cloud_data:
                data_source = "merged"
            elif local_data:
                data_source = "readsb-local"
            elif cloud_data:
                data_source = cloud_data.get("_feed") or "cloud"
            else:
                data_source = "none"

            ac_list = data.get("ac") or []
            aircraft = []
            for a in ac_list:
                lat = a.get("lat"); lon = a.get("lon")
                if lat is None or lon is None:
                    continue
                # Filter to our bbox in case adsb.lol's circle overshot
                if not (south <= lat <= north and west <= lon <= east):
                    continue
                alt = a.get("alt_baro") if a.get("alt_baro") not in (None, "ground") else a.get("alt_geom")
                # Determine airframe class for icon rendering.
                # ICAO emitter category — primary classifier for kind.
                #   A1 = light (< 15.5k lb, GA / private)
                #   A2 = small (15.5k–75k lb, regional jet, biz jet)
                #   A3 = large (75k–300k lb, A320/737)
                #   A4 = high vortex large (B757)
                #   A5 = heavy (> 300k lb, 777, A380)
                #   A6 = high performance (military jets, supersonic)
                #   A7 = rotorcraft
                #   B1 = glider, B2 = lighter-than-air, B6 = UAV
                cat   = (a.get("category") or "").upper()
                desc  = (a.get("desc") or "").upper()
                tcode = (a.get("t") or "").upper()
                csign = (a.get("flight") or "").strip().upper()
                db_flags = a.get("dbFlags") or 0  # bit 1 = military, 8 = LADD
                is_military = bool(db_flags & 1)
                # Callsign-prefix fallback for military (USAF/USN call patterns)
                if not is_military and csign:
                    mil_prefixes = ("RCH", "REACH", "SAM", "EVAC", "PAT", "MAGMA",
                                    "JAKE", "POOL", "GHOST", "TANK", "NAVY", "DOOM",
                                    "KNIFE", "EAGLE", "SHARK", "SOL")
                    if any(csign.startswith(p) for p in mil_prefixes):
                        is_military = True

                helo_types = {
                    "EC30","EC35","EC45","EC75","EC20","EC55",
                    "AS50","AS55","AS65","AS32","AS35",
                    "B06","B06T","B407","B412","B429","B505",
                    "R22","R44","R66","S76","S92","S70",
                    "H145","H160","H125","H130","H175",
                    "MD50","MD52","MD60","MD90",
                }
                # Order matters — most-specific first.
                if is_military:
                    kind = "military"
                elif cat == "A7" or "HELI" in desc or tcode in helo_types:
                    kind = "helicopter"
                elif cat == "B6":
                    kind = "uav"
                elif cat == "B1":
                    kind = "glider"
                elif cat == "B2":
                    kind = "balloon"
                elif cat in ("A4", "A5"):
                    kind = "heavy"
                elif cat == "A3":
                    kind = "commercial"
                elif cat == "A6":
                    kind = "jet"        # high-performance / fighter-class
                elif cat == "A2":
                    kind = "jet"        # bizjet / regional — same icon
                elif cat == "A1":
                    kind = "light"      # GA / private
                else:
                    kind = "light"

                # Emergency squawks: 7500 (hijack), 7600 (radio fail), 7700 (general)
                squawk = a.get("squawk")
                emergency = squawk in ("7500", "7600", "7700")

                # Airline ICAO is the leading 3 letters of the callsign for
                # commercial flights ("AAL249" → "AAL"). Bail if the callsign
                # is a tail number ("N12AX") — pattern: letter immediately
                # followed by a digit means N-numbered registration, not airline.
                airline_icao = None
                airline_iata = None
                if len(csign) >= 4 and csign[:3].isalpha() and csign[3:].lstrip()[:1].isdigit():
                    airline_icao = csign[:3]
                    airline_iata = _AIRLINE_ICAO_TO_IATA.get(airline_icao)

                # Source of this record: which feed(s) contributed it. Used
                # by the frontend to tint cloud-only aircraft so the user
                # can tell what's been verified by the local antenna vs
                # what we're trusting the crowd-sourced cloud feed for.
                seen = a.get("_seen") or set()
                if   "local" in seen and "cloud" in seen: source = "verified"
                elif "local" in seen:                     source = "local"
                else:                                     source = "cloud"

                aircraft.append({
                    "icao24":      a.get("hex"),
                    "callsign":    csign,
                    "registration": a.get("r"),
                    "type_code":   a.get("t"),
                    "description": a.get("desc"),
                    "category":    cat or None,
                    "kind":        kind,
                    "is_military": is_military,
                    "emergency":   emergency,
                    "airline_icao": airline_icao,
                    "airline_iata": airline_iata,
                    "source":      source,
                    "lat":         lat,
                    "lon":         lon,
                    "altitude_ft": int(alt) if isinstance(alt, (int, float)) else None,
                    "velocity_kt": int(a.get("gs")) if a.get("gs") is not None else None,
                    "track_deg":   a.get("track"),
                    "vertical_rate_fpm": a.get("baro_rate"),
                    "squawk":      squawk,
                    "on_ground":   a.get("alt_baro") == "ground",
                })
            # Update per-aircraft trail history; attach trail to each outgoing record.
            now_int = int(now)
            with _AIRCRAFT_HISTORY_LOCK:
                cutoff = now_int - TRAIL_TTL_SEC
                # Prune aircraft whose last point is older than TTL
                for icao in list(_AIRCRAFT_HISTORY.keys()):
                    hist = _AIRCRAFT_HISTORY[icao]
                    if not hist or hist[-1][0] < cutoff:
                        del _AIRCRAFT_HISTORY[icao]
                # Append current positions, deduping if the lat/lon hasn't moved
                # (some adsb feeds re-emit the same position when an aircraft is stationary)
                for a in aircraft:
                    icao = a.get("icao24")
                    if not icao:
                        continue
                    hist = _AIRCRAFT_HISTORY.setdefault(icao, [])
                    last = hist[-1] if hist else None
                    if not last or (last[1], last[2]) != (a["lat"], a["lon"]):
                        hist.append((now_int, a["lat"], a["lon"], a.get("altitude_ft")))
                        if len(hist) > TRAIL_MAX_POINTS:
                            del hist[0:len(hist) - TRAIL_MAX_POINTS]
                # Attach trails as [[lon, lat], ...] (GeoJSON-friendly order)
                for a in aircraft:
                    icao = a.get("icao24")
                    hist = _AIRCRAFT_HISTORY.get(icao, [])
                    a["trail"] = [[lon, lat] for (_, lat, lon, _) in hist]

            # Airports that fall inside the visible bbox — these are the
            # candidates for departure / arrival annotation.
            airports_visible = [
                ap for ap in RGV_AIRPORTS
                if south <= ap["lat"] <= north and west <= ap["lon"] <= east
            ]

            # Departure / arrival detection: an aircraft is "tied" to an
            # airport if it's in the air, low, near the field, and either
            # climbing (DEP) or descending (ARR). Heuristic, not flight-plan.
            # Thresholds: alt<8000, dist<10nm, |vr|>200fpm — wide enough to
            # catch traffic still on a downwind/base or just airborne.
            for a in aircraft:
                a["airport_event"] = None
                if a.get("on_ground"):
                    continue
                alt = a.get("altitude_ft")
                vr  = a.get("vertical_rate_fpm")
                if alt is None or alt > 8000 or vr is None:
                    continue
                nearest, nearest_d = None, 999.0
                for ap in airports_visible:
                    d = _haversine_nm(a["lat"], a["lon"], ap["lat"], ap["lon"])
                    if d < nearest_d:
                        nearest, nearest_d = ap, d
                if nearest is None or nearest_d > 10.0:
                    continue
                if vr > 200:
                    a["airport_event"] = {"type": "DEP", "icao": nearest["icao"],
                                          "distance_nm": round(nearest_d, 1)}
                elif vr < -200:
                    a["airport_event"] = {"type": "ARR", "icao": nearest["icao"],
                                          "distance_nm": round(nearest_d, 1)}

            payload = {
                "region": region_slug,
                "bbox": {"north": north, "south": south, "east": east, "west": west},
                "fetched_at": int(now),
                "upstream_time": data.get("now"),
                "data_source":   data_source,
                "count": len(aircraft),
                "aircraft": aircraft,
                "airports": airports_visible,
            }
            _AIRCRAFT_CACHE[region_slug] = {"ts": now, "payload": payload}
            return jsonify(payload)
        except Exception as e:
            # Cache an empty result briefly so a flap doesn't hammer OpenSky
            payload = {"region": region_slug, "aircraft": [], "count": 0,
                       "error": f"{type(e).__name__}: {e}", "fetched_at": int(now)}
            _AIRCRAFT_CACHE[region_slug] = {"ts": now, "payload": payload}
            return jsonify(payload), 502


# -----------------------------------------------------------------------------
# Antenna coverage — 3D reception envelope. A background thread reads the local
# dump1090/readsb feed (the same one /api/aircraft prefers) and accumulates the
# maximum detection range per 1° bearing × altitude band. The frontend renders
# this as a 3D dome. This reflects THIS antenna's real reception, so it only
# collects when a local decoder is present — on the cloud hub it stays idle and
# the endpoint reports available:false.
#
# Idea adapted from github.com/Charan-N15/ADS-B-3D-Antenna-Range-Visualizer,
# reimplemented natively (no separate service / lighttpd / /range3d page).
# -----------------------------------------------------------------------------

# Altitude bands (ft): finest low, where the horizon does the limiting, coarser
# up high. (lo, hi) pairs, contiguous, surface → 50,000 ft.
def _build_coverage_bands() -> list[tuple[int, int]]:
    bands, e = [], 0
    for top, step in ((10000, 500), (20000, 1000), (50000, 2000)):
        while e < top:
            bands.append((e, e + step))
            e += step
    return bands

COVERAGE_BANDS = _build_coverage_bands()      # 45 bands
COVERAGE_BEARINGS = 360                        # 1° bins
COVERAGE_POLL_SEC = 2                          # feed sampling cadence
COVERAGE_SAVE_SEC = 30                         # disk flush cadence
COVERAGE_MAX_NM = 500                          # sanity cap — ignore absurd ranges
COVERAGE_PATH = DATA_DIR / "coverage.json"

_COV_LOCK = threading.Lock()
_COV_GRID: list[list[float | None]] = [
    [None] * len(COVERAGE_BANDS) for _ in range(COVERAGE_BEARINGS)
]
_COV_SAMPLES = 0
_COV_UPDATED = 0
_COV_RX_CACHE: dict = {"ts": 0.0, "val": None}


def _coverage_receiver() -> dict:
    """Antenna location. dump1090/readsb write {"lat","lon"} to receiver.json
    alongside aircraft.json; fall back to the configured region center."""
    now = time.time()
    if _COV_RX_CACHE["val"] and now - _COV_RX_CACHE["ts"] < 300:
        return _COV_RX_CACHE["val"]
    val = None
    for p in LOCAL_ADSB_PATHS:
        rp = p.rsplit("/", 1)[0] + "/receiver.json"
        try:
            with open(rp) as f:
                d = json.load(f)
            la, lo = d.get("lat"), d.get("lon")
            if la is not None and lo is not None:
                val = {"lat": la, "lon": lo, "source": "receiver.json"}
                break
        except (OSError, json.JSONDecodeError):
            continue
    if val is None:
        val = {"lat": RGV_CENTER[0], "lon": RGV_CENTER[1], "source": "fallback"}
    _COV_RX_CACHE["ts"], _COV_RX_CACHE["val"] = now, val
    return val


def _coverage_band(alt_ft: float) -> int | None:
    """Band index for an altitude, or None if above the top band."""
    if alt_ft < 0:
        alt_ft = 0
    for i, (lo, hi) in enumerate(COVERAGE_BANDS):
        if lo <= alt_ft < hi:
            return i
    return None


def _gc_nm_bearing(lat1, lon1, lat2, lon2) -> tuple[float, float]:
    """Great-circle distance (nautical miles) and initial bearing (deg) from
    point 1 (receiver) to point 2 (aircraft)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    d_nm = 2 * 3440.065 * math.asin(min(1.0, math.sqrt(a)))
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    brg = (math.degrees(math.atan2(y, x)) + 360) % 360
    return d_nm, brg


def _coverage_ingest(aircraft: list[dict]) -> None:
    """Fold one feed snapshot into the running max-range grid."""
    global _COV_SAMPLES, _COV_UPDATED
    rx = _coverage_receiver()
    rlat, rlon = rx["lat"], rx["lon"]
    with _COV_LOCK:
        for a in aircraft:
            lat, lon = a.get("lat"), a.get("lon")
            if lat is None or lon is None:
                continue
            alt = a.get("alt_baro")
            if alt in (None, "ground"):
                alt = a.get("alt_geom")
            if not isinstance(alt, (int, float)):
                continue
            band = _coverage_band(alt)
            if band is None:
                continue
            d_nm, brg = _gc_nm_bearing(rlat, rlon, lat, lon)
            if d_nm <= 0 or d_nm > COVERAGE_MAX_NM:
                continue
            bb = int(brg) % COVERAGE_BEARINGS
            cur = _COV_GRID[bb][band]
            if cur is None or d_nm > cur:
                _COV_GRID[bb][band] = round(d_nm, 1)
            _COV_SAMPLES += 1
        _COV_UPDATED = int(time.time())


def _coverage_save() -> None:
    with _COV_LOCK:
        payload = {
            "grid": _COV_GRID,
            "samples": _COV_SAMPLES,
            "updated": _COV_UPDATED,
            "nbands": len(COVERAGE_BANDS),
        }
    tmp = COVERAGE_PATH.with_suffix(".json.tmp")
    try:
        with open(tmp, "w") as f:
            json.dump(payload, f, separators=(",", ":"))
        os.replace(tmp, COVERAGE_PATH)
    except OSError as e:
        print(f"[coverage] save failed: {e}", file=sys.stderr)


def _coverage_load() -> None:
    """Restore the accumulated envelope on startup. Discards a saved grid whose
    band count doesn't match the current scheme (schema drift across versions)."""
    global _COV_GRID, _COV_SAMPLES, _COV_UPDATED
    try:
        with open(COVERAGE_PATH) as f:
            d = json.load(f)
    except (OSError, json.JSONDecodeError):
        return
    grid = d.get("grid")
    if (not isinstance(grid, list) or len(grid) != COVERAGE_BEARINGS
            or d.get("nbands") != len(COVERAGE_BANDS)):
        return
    with _COV_LOCK:
        _COV_GRID = [
            [(v if isinstance(v, (int, float)) else None) for v in row]
            for row in grid
        ]
        _COV_SAMPLES = int(d.get("samples") or 0)
        _COV_UPDATED = int(d.get("updated") or 0)


def _coverage_loop() -> None:
    _coverage_load()
    last_save = time.time()
    while True:
        try:
            feed = _load_local_readsb()
            if feed:
                _coverage_ingest(feed.get("ac") or [])
                if time.time() - last_save >= COVERAGE_SAVE_SEC:
                    _coverage_save()
                    last_save = time.time()
        except Exception as e:
            print(f"[coverage] loop error: {e}", file=sys.stderr)
        time.sleep(COVERAGE_POLL_SEC)


def _start_coverage_thread() -> None:
    t = threading.Thread(target=_coverage_loop, daemon=True, name="coverage-loop")
    t.start()


@app.route("/api/coverage")
def api_coverage():
    """3D antenna reception envelope: max range (nm) per bearing × altitude band."""
    rx = _coverage_receiver()
    with _COV_LOCK:
        grid = [row[:] for row in _COV_GRID]
        samples, updated = _COV_SAMPLES, _COV_UPDATED
    max_range, any_hit = 0.0, False
    for row in grid:
        for v in row:
            if v:
                any_hit = True
                if v > max_range:
                    max_range = v
    # "available" = we have data, or a decoder is live right now (so a fresh Pi
    # shows the panel immediately rather than the no-receiver note).
    local_live = _load_local_readsb() is not None
    return jsonify({
        "available": any_hit or local_live,
        "receiver": rx,
        "bands": [{"lo": lo, "hi": hi} for lo, hi in COVERAGE_BANDS],
        "bearings": COVERAGE_BEARINGS,
        "range_unit": "nm",
        "grid": grid,
        "max_range": round(max_range, 1),
        "samples": samples,
        "updated": updated,
    })


# Apply the full SCHEMA (calls + cell_* + opencellid) once at startup so any
# tables added in newer releases are present even on long-running edge nodes
# whose get_db() short-circuits the schema apply when the DB file exists.
db_connect().close()
# Ensure the overrides table exists. Safe to call repeatedly.
ensure_overrides_table()
# Share grants (private-audio share links) live on the hub; ensure on both so the
# table is present wherever get_db() short-circuited the initial schema apply.
ensure_share_grants_table()
# Stories generation only runs on the hub. Edge nodes proxy /api/stories
# from the hub instead — they don't have a Groq key, and Ollama enrichment
# is too weak to produce useful clusters.
if not _is_edge_node():
    _start_stories_thread()
_start_heatmap_thread()
_start_coverage_thread()


# /live — incidents + units map (enricher v2). Imported last: these modules
# import this one and need every helper above to exist. The hub serves the
# data itself; an edge node renders the same pages and proxies /api/live/*
# to the hub (live_edge.py).
if _is_edge_node():
    from live_edge import bp as _live_edge_bp  # noqa: E402
    app.register_blueprint(_live_edge_bp)
else:
    from live import bp as _live_bp  # noqa: E402
    app.register_blueprint(_live_bp)
    import cameras as _cameras  # noqa: E402  TxDOT traffic cameras
    app.register_blueprint(_cameras.bp)
    import air as _air  # noqa: E402  ADS-B / ACARS for /live
    app.register_blueprint(_air.bp)
    import fleet_admin as _fleet_admin  # noqa: E402  station requests + admin sign-in
    app.register_blueprint(_fleet_admin.bp)
    import ops as _ops  # noqa: E402  owner-only operator console (/ops): unredacted search
    app.register_blueprint(_ops.bp)
    import sharecard as _sharecard  # noqa: E402  incident share cards (/i/<id>, card.png/mp4)
    app.register_blueprint(_sharecard.bp)
    import billing as _billing  # noqa: E402  accounts, plans, Stripe, paywall (JAFO_PAYWALL)
    app.register_blueprint(_billing.bp)
    import home as _home  # noqa: E402,F401  jafo.live front page (map of regions + explainer), /api/regions
    import regionhost as _regionhost  # noqa: E402  <slug>.jafo.live region subdomains (JAFO_REGION_DOMAIN)
    app.wsgi_app = _regionhost.Middleware(app.wsgi_app)
    try:  # web push alerts (needs pywebpush in the web venv)
        import push as _push  # noqa: E402
        app.register_blueprint(_push.bp)
        _push.start_notifier()
    except ImportError as _e:
        print(f"[push] disabled: {_e}", file=sys.stderr)


# -----------------------------------------------------------------------------
# Dev entrypoint
# -----------------------------------------------------------------------------
if __name__ == "__main__":
    host = os.environ.get("JAFO_WEB_HOST", "127.0.0.1")
    port = int(os.environ.get("JAFO_WEB_PORT", "8080"))
    app.run(host=host, port=port, debug=True)
