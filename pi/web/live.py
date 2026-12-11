"""
jafo — /live : the public "what's happening right now" map.

Blueprint registered at the bottom of app.py. Reads the incidents / units model
built by the hub enricher (pi/services/incidents.py).

Privacy posture (public hub):
  * transcripts are served as speaker turns with model redactions applied, then
    a second regex scrub (_redact_pii) for phones/SSNs/plates/house numbers;
  * locations are block-level (the enricher never stores the house number in
    incidents.location_text);
  * audio URLs are only emitted for owner viewers (edge operator / admin),
    matching the rest of the app — public viewers get text only.
"""

from __future__ import annotations

import json
import math
import os
import re
import statistics
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import requests
from flask import Blueprint, abort, jsonify, redirect, render_template, request

import app as A  # the main Flask module (already fully imported when this loads)
import billing as B  # plans + paywall (JAFO_PAYWALL)
import regionhost as RH  # <slug>.jafo.live
from newsworthy import news_score
import geoip

bp = Blueprint("live", __name__)

ACTIVE_STATUSES = ("dispatched", "en_route", "on_scene", "transporting", "busy")
QUIET_AFTER_SEC = 20 * 60
WINDOWS = {"1h": 3600, "3h": 3 * 3600, "4h": 4 * 3600, "6h": 6 * 3600, "8h": 8 * 3600, "12h": 12 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
KIND_LABELS = {
    "violence": "Violence and danger", "traffic": "Traffic", "medical": "Medical and welfare",
    "property": "Property and alarms", "suspicious": "Suspicious and disputes", "fire": "Fire",
    "other": "Other calls",
}
UA = {"User-Agent": "jafo/1.0 (public-safety radio observatory; +https://github.com/Drew-CodeRGV/jafo)"}


# -----------------------------------------------------------------------------
# helpers
# -----------------------------------------------------------------------------
def _db():
    return A.get_db()


def _region(conn, slug: str | None):
    if not slug:   # on a region subdomain (rgv.jafo.live) the host names the region
        try:
            slug = request.environ.get("jafo.region")
        except RuntimeError:
            pass
    if slug:
        r = conn.execute("SELECT * FROM regions WHERE slug = ?", (slug,)).fetchone()
        if r:
            return dict(r)
    r = conn.execute("""SELECT r.* FROM regions r JOIN incidents i ON i.region_id = r.id
                        GROUP BY r.id ORDER BY MAX(i.last_call_at) DESC LIMIT 1""").fetchone()
    if not r:
        r = conn.execute("SELECT * FROM regions ORDER BY id LIMIT 1").fetchone()
    return dict(r) if r else {"id": None, "slug": None, "name": "jafo"}


def _full(region_id=None) -> bool:
    """All-content (unredacted) view for this request and this region (station owners and jafo.local
    stations only see their own area); never for wall pages."""
    try:
        return not _wall() and "/wall/" not in (request.referrer or "") and B.full_view(region_id=region_id)
    except Exception:
        return False


def _owner() -> bool:
    try:
        return A._viewer_is_owner(request)
    except Exception:
        return False


def _scrub(text: str | None) -> str | None:
    if not text:
        return text
    try:
        return A._redact_pii(text, [])
    except Exception:
        return text


def _jl(s, default=None):
    try:
        return json.loads(s) if s else (default if default is not None else [])
    except Exception:
        return default if default is not None else []


def _audio_ok() -> bool:
    """May this viewer play radio audio? With the paywall on: Plus and up."""
    return B.level() >= 1 if B.PAYWALL else A.PUBLIC_AUDIO


def _free() -> bool:
    return B.PAYWALL and B.level() < 1


def _audio_url(row, owner: bool):
    if not (owner or _audio_ok()) or not row["opus_path"] or row["audio_deleted"]:
        return None
    return f"/audio/{row['opus_path']}"


def _public_status(inc, now: int) -> str:
    if inc["closed_at"]:
        return "ended"
    if now - (inc["last_call_at"] or 0) > QUIET_AFTER_SEC and inc["status"] in ("new", "cleared", None):
        return "quiet"
    return inc["status"] or "new"


def _haversine_mi(a_lat, a_lng, b_lat, b_lng):
    r = 3958.8
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp, dl = p2 - p1, math.radians(b_lng - a_lng)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


_UNIT_LISTS: dict[int, list] = {}


def _unit_counts(conn, ids: list[int]) -> dict[int, dict]:
    out: dict[int, dict] = defaultdict(lambda: {"police": 0, "fire": 0, "ems": 0, "other": 0})
    if not ids:
        return out
    q = ",".join("?" * len(ids))
    for r in conn.execute(f"""
        SELECT e.incident_id, u.service, COUNT(DISTINCT u.id) n
        FROM unit_events e JOIN units u ON u.id = e.unit_id
        WHERE e.incident_id IN ({q}) GROUP BY e.incident_id, u.service""", ids):
        out[r["incident_id"]][r["service"] or "other"] += r["n"]
    for iid in ids:
        _UNIT_LISTS.pop(iid, None)
    for r in conn.execute(f"""
        SELECT DISTINCT e.incident_id, u.callsign, u.role, u.service
        FROM unit_events e JOIN units u ON u.id = e.unit_id WHERE e.incident_id IN ({q})""", ids):
        _UNIT_LISTS.setdefault(r["incident_id"], []).append((r["callsign"] or "", r["role"] or "", r["service"] or ""))
    return out


# --- who is responding (icons on incidents) ----------------------------------
# Specialised resources detected from unit callsigns/roles, and — for things that
# are requested rather than heard (tow, utility, examiner) — from the summary.
RESPONDER_RULES = [
    ("hazmat", "Hazmat", re.compile(r"haz ?-?mat|\bhm ?\d|decon", re.I), True),
    ("air", "Air unit", re.compile(r"\bair ?\d|helicopter|\bheli|aviation|air evac|life ?flight|airlife|\bomaha\b", re.I), True),
    ("k9", "K-9", re.compile(r"\bk-? ?9\b", re.I), True),
    ("swat", "SWAT / tactical", re.compile(r"\bswat\b|tactical|\bsrt\b|bomb squad", re.I), True),
    ("command", "Command", re.compile(r"battalion|\bbc ?\d|\bchief\b|incident command|\bcommand\b|supervisor|sergeant|lieutenant|captain", re.I), False),
    ("rescue", "Rescue", re.compile(r"\brescue\b|\bsquad\b|extricat", re.I), True),
    ("ladder", "Ladder truck", re.compile(r"ladder|\btruck ?\d|\bquint\b|aerial|tower ?\d", re.I), False),
    ("tow", "Tow truck", re.compile(r"wrecker|\btow\b|tow truck|towing", re.I), True),
    ("utility", "Utility crew", re.compile(r"\baep\b|magic valley|power company|electric co|utility|gas company|texas gas|water dept", re.I), True),
    ("examiner", "Medical examiner", re.compile(r"medical examiner|justice of the peace|\bjp\b|coroner", re.I), True),
    ("border", "Border Patrol", re.compile(r"border patrol|\busbp\b|\bcbp\b", re.I), True),
    ("dps", "State troopers", re.compile(r"\bdps\b|trooper|highway patrol", re.I), True),
]


def _responders(iid: int, counts: dict, text: str) -> list[dict]:
    c = counts.get(iid) or {}
    out = []
    for key, label in (("police", "Police"), ("fire", "Fire"), ("ems", "EMS")):
        if c.get(key):
            out.append({"key": key, "label": label, "n": c[key]})
    units = _UNIT_LISTS.get(iid, [])
    for key, label, rx, from_text in RESPONDER_RULES:
        n = sum(1 for cs, role, _svc in units if rx.search(f"{cs} {role}"))
        if not n and from_text and text and rx.search(text):
            n = 1
        if n:
            out.append({"key": key, "label": label, "n": n})
    if not out and c.get("other"):
        out.append({"key": "other", "label": "Units", "n": c["other"]})
    return out


# --- wall-display softening -------------------------------------------------
# Office walls must not put self-harm, mental-health crises, deaths, sexual
# assault or child abuse up in large type. /live keeps full detail; requests
# from a wall page (Referer .../wall/...) or with ?safe=1 get neutral text.
SENSITIVE_RE = re.compile(r"suicid|self[- ]?(inflicted|harm)|overdos|mental|psych|crisis|\bdoa\b|deceased|dead body|"
                          r"\bdeath\b|\bdied\b|fatal|unattended death|sexual|rape|molest|child abuse|\bcps\b|"
                          r"jumper|hanging|cutting (him|her)self", re.I)
SOFT_TITLE = {"medical": "Medical emergency", "violence": "Police emergency", "fire": "Fire department call",
              "traffic": "Traffic incident", "property": "Police call", "suspicious": "Police call",
              "other": "Emergency call"}


WALL_SENSITIVE_DEFAULT = os.environ.get("JAFO_WALL_SENSITIVE", "soften").strip().lower()  # soften | show


def _wall_sensitive_mode() -> str:
    """'show' = full detail tagged sensitive; 'soften' = neutral text.
    Set per wall with ?sensitive=show|soften on the wall URL (it rides on the
    Referer of the wall's API calls), or hub-wide with JAFO_WALL_SENSITIVE."""
    try:
        ref = request.referrer or ""
        for src in (request.args.get("sensitive", ""), ref):
            if "sensitive=show" in src or src == "show":
                return "show"
            if "sensitive=soften" in src or src == "soften":
                return "soften"
    except RuntimeError:
        pass
    return "show" if WALL_SENSITIVE_DEFAULT == "show" else "soften"


def _wall() -> bool:
    """True when this request should be SOFTENED (a wall page in soften mode)."""
    try:
        is_wall = request.args.get("safe") == "1" or "/wall/" in (request.referrer or "")
    except RuntimeError:
        return False
    return is_wall and _wall_sensitive_mode() == "soften"


def _is_sensitive(row) -> bool:
    keys = row.keys() if hasattr(row, "keys") else []
    if "sensitive" in keys and row["sensitive"]:
        return True
    text = " ".join(str(row[k] or "") for k in ("title", "summary", "type") if k in keys)
    return bool(SENSITIVE_RE.search(text))


def _soft_title(kind) -> str:
    return SOFT_TITLE.get(kind or "other", "Emergency call")


def _incident_brief(inc, counts, now) -> dict:
    if _wall() and _is_sensitive(inc):
        d = _incident_brief_raw(inc, counts, now)
        d.update(title=_soft_title(inc["kind"]), summary=None, location=inc["city"] or None, softened=True)
        return d
    d = _incident_brief_raw(inc, counts, now)
    d["sensitive"] = _is_sensitive(inc)
    return d


def _incident_brief_raw(inc, counts, now) -> dict:
    return {
        "id": inc["id"], "title": inc["title"], "kind": inc["kind"] or "other",
        "service": inc["service"], "type": inc["type"], "severity": inc["severity"],
        "status": _public_status(inc, now), "location": _scrub(inc["location_text"]),
        "city": inc["city"], "lat": inc["lat"], "lng": inc["lng"], "precision": inc["geo_precision"],
        "first_at": inc["first_call_at"], "last_at": inc["last_call_at"], "calls": inc["call_count"],
        "units": counts.get(inc["id"], {}), "closed": bool(inc["closed_at"]),
        "summary": _scrub(inc["summary"]),
        "responders": _responders(inc["id"], counts, f"{inc['title'] or ''} {inc['summary'] or ''}"),
    }


def _speakers_public(row, full: bool = False) -> list[dict]:
    sp = _jl(row["speakers_json"])
    if not sp and row["transcript"]:
        sp = [{"who": "", "text": row["transcript"]}]
    if full:   # owner-granted "all content" switch: as spoken, nothing hidden (billing.full_view)
        return _speakers_unredacted(row, sp)
    redact = _jl(row["redact_json"])
    out = []
    for s in sp:
        t = s.get("text") or ""
        for r in redact:
            if r and len(r) >= 2:
                t = t.replace(r, "⟦" + "•" * min(len(r), 12) + "⟧")
        out.append({"who": s.get("who") or "", "text": _scrub(t)})
    return out


_MASK = re.compile("\u27e6\u2022+\u27e7")


def _speakers_unredacted(row, sp: list) -> list[dict]:
    """Speaker turns with the masked words put back (the enricher stores speakers_json already
    masked; redact_json lists the words in order). If that doesn't line up, the raw transcript."""
    words = [w for w in _jl(row["redact_json"]) if w and len(w) >= 2]
    out, ok = [], True
    for s_ in sp:
        t = s_.get("text") or ""

        def put(m):
            nonlocal ok
            n = len(m.group(0)) - 2
            for i, w in enumerate(words):
                if min(len(w), 12) == n:
                    return words.pop(i)
            ok = False
            return m.group(0)
        out.append({"who": s_.get("who") or "", "text": _MASK.sub(put, t)})
    if ok:
        return out
    return [{"who": "", "text": row["transcript"] or ""}]


CALL_COLS = """c.id, c.start_time, c.duration_sec, c.talkgroup, c.talkgroup_tag, c.transcript,
               c.call_line, c.call_kind, c.call_service, c.speakers_json, c.redact_json, c.codes_json,
               c.incident_id, c.opus_path, c.audio_deleted, c.incident_type"""


def _soften_call(d: dict, kind) -> dict:
    d.update(line=f"Units are handling a {_soft_title(kind).lower()}.", speakers=[], codes=[], audio=None)
    if d.get("incident"):
        d["incident"] = {**d["incident"], "title": _soft_title(kind)}
    return d


def _call_public(row, owner: bool, incident=None, full: bool = False) -> dict:
    """full=True only from /api/live/* views for a viewer with the all-content switch on (_full());
    never for anything cached or shared (share cards, pulse cache, walls)."""
    d = {
        "id": row["id"], "at": row["start_time"], "dur": row["duration_sec"],
        "talkgroup": row["talkgroup"], "channel": row["talkgroup_tag"] or f"TG {row['talkgroup']}",
        "line": (row["call_line"] if full else _scrub(row["call_line"])) if row["call_line"] else None,
        "kind": row["call_kind"], "service": row["call_service"], "type": row["incident_type"],
        "speakers": _speakers_public(row, full), "codes": _jl(row["codes_json"]),
        "incident_id": row["incident_id"], "audio": _audio_url(row, owner),
    }
    if incident is not None:
        d["incident"] = incident
    return d


# -----------------------------------------------------------------------------
# pages
# -----------------------------------------------------------------------------
@bp.route("/live")
def live_root():
    conn = _db()
    r = _region(conn, request.args.get("region"))
    conn.close()
    if not r.get("slug"):
        abort(404)
    if RH.enabled() and RH.REDIRECT_OLD:
        return redirect(RH.region_url(r["slug"]))
    return redirect(f"/live/{r['slug']}")


def _page_ctx(slug: str) -> dict:
    conn = _db()
    r = conn.execute("SELECT * FROM regions WHERE slug = ?", (slug,)).fetchone()
    regions = conn.execute("SELECT slug, name FROM regions ORDER BY id").fetchall()
    conn.close()
    if not r:
        abort(404)
    return dict(region_slug=r["slug"], region_name=r["name"], region=dict(r),
                regions=[dict(x) for x in regions], owner=_owner(), tz=str(A_TZ()),
                audio=_owner() or _audio_ok(), edge=False, walls=WALLS, concepts=CONCEPTS,
                plan=B.me())


@bp.route("/live/<slug>")
def live_page(slug: str):
    """Front door: the Briefing (with the Near-me lens)."""
    return render_template(["live_brief.html", "v_brief.html"], view="brief", concept="brief", **_page_ctx(slug))


@bp.route("/live/<slug>/map")
def live_map(slug: str):
    """The full-screen map (the original /live)."""
    if (gate := B.page_gate(1)):
        return gate
    return render_template("live.html", view="map", **_page_ctx(slug))


@bp.route("/live/<slug>/about")
def live_about(slug: str):
    """About: sources, what is hidden, legality, accuracy, retention."""
    return render_template("about.html", view="about", audio_days=int(os.environ.get("AUDIO_RETENTION_DAYS", "30")),
                           air_hours=int(float(os.environ.get("JAFO_AIR_HISTORY_HOURS", "48"))), **_page_ctx(slug))


@bp.route("/live/<slug>/build")
def live_build(slug: str):
    """Build guide: wiring, antenna placement, Pi setup, own credentials."""
    return render_template("build.html", view="build", **_page_ctx(slug))


@bp.route("/join")
def join_page():
    """Request form: add your own station to jafo.live (national, any US town)."""
    conn = _db()
    r = conn.execute("SELECT slug FROM regions ORDER BY id LIMIT 1").fetchone()
    conn.close()
    ctx = _page_ctx(os.environ.get("JAFO_DEFAULT_REGION") or (r["slug"] if r else "rgv"))
    ctx["region_name"] = ""
    return render_template("join.html", view="join", national=True, **ctx)


@bp.route("/live/<slug>/join")
def live_join(slug: str):
    return redirect("/join", 301)


@bp.route("/live/<slug>/pro")
def live_pro(slug: str):
    """Console: the multi-pane pro view, with the River timeline as a pane."""
    if (gate := B.page_gate(2)):
        return gate
    return render_template(["pro.html", "v_console.html"], view="pro", concept="console", **_page_ctx(slug))


WALLS = ("command", "newsroom", "grid", "pulse", "river")
CONCEPTS = ("river", "brief", "console", "near")   # /live redesign prototypes (now redirects)
CONCEPT_HOME = {"brief": "", "near": "?lens=near", "console": "/pro", "river": "/wall/river"}


@bp.route("/live/<slug>/v/<name>")
def concept_page(slug: str, name: str):
    """The redesign prototypes graduated; old links land on their new homes.
    ?proto=1 still renders the original prototype."""
    if name not in CONCEPTS:
        abort(404)
    if request.args.get("proto") != "1":
        home = CONCEPT_HOME[name]
        qs = request.query_string.decode()
        url = f"/live/{slug}{home}"
        if qs:
            url += ("&" if "?" in url else "?") + qs
        return redirect(url)
    return render_template(f"v_{name}.html", concept=name, **_page_ctx(slug))


@bp.route("/live/<slug>/wall")
def wall_index(slug: str):
    return redirect(f"/live/{slug}/wall/command")


@bp.route("/live/<slug>/wall/<name>")
def wall_page(slug: str, name: str):
    """Office wall displays (always-on dashboards). Each layout lives in
    templates/wall_<name>.html + static/wall_<name>.{js,css}."""
    if name not in WALLS:
        abort(404)
    if (gate := B.page_gate(2)):
        return gate
    conn = _db()
    r = conn.execute("SELECT * FROM regions WHERE slug = ?", (slug,)).fetchone()
    conn.close()
    if not r:
        abort(404)
    r = dict(r)
    return render_template([f"wall_{name}.html"] + (["v_river.html"] if name == "river" else []),
                           concept=name, concepts=CONCEPTS, owner=False, region_slug=slug, region_name=r["name"],
                           region=r, tz=str(A_TZ()), walls=WALLS, wall=name,
                           audio=_owner() or _audio_ok())


_PULSE_CACHE: dict[str, tuple[float, dict]] = {}


@bp.route("/api/live/pulse")
def api_pulse():
    key = (request.args.get("region") or "") + ("|soft" if _wall() else "|full")
    hit = _PULSE_CACHE.get(key)
    if hit and time.time() - hit[0] < 10:
        return jsonify(hit[1])
    data = _pulse_data()
    _PULSE_CACHE[key] = (time.time(), data)
    return jsonify(data)


def _pulse_data() -> dict:
    """One cheap call with everything an ambient wall display needs:
    24h activity in 10-minute bins (calls, by service), incidents opened per
    hour by kind, active counts by kind/status, units by status/service, and
    headline numbers. Poll every 15-30 s."""
    now = int(time.time())
    conn = _db()
    r = _region(conn, request.args.get("region"))
    rid = r.get("id")
    start = now - 86400
    bins = [{"calls": 0, "police": 0, "fire": 0, "ems": 0, "other": 0} for _ in range(144)]
    for c in conn.execute("""SELECT start_time, COALESCE(call_service,'other') svc FROM calls
                             WHERE region_id IS ? AND start_time >= ? AND status = 'kept'""", (rid, start)):
        i = min(143, max(0, (c["start_time"] - start) // 600))
        bins[i]["calls"] += 1
        bins[i][c["svc"] if c["svc"] in ("police", "fire", "ems") else "other"] += 1
    hourly = [{k: 0 for k in KIND_LABELS} for _ in range(24)]
    opened_24h = Counter()
    for i in conn.execute("""SELECT first_call_at, COALESCE(kind,'other') kind FROM incidents
                             WHERE region_id IS ? AND first_call_at >= ?""", (rid, start)):
        h = min(23, (i["first_call_at"] - start) // 3600)
        hourly[h][i["kind"]] = hourly[h].get(i["kind"], 0) + 1
        opened_24h[i["kind"]] += 1
    active = conn.execute("""SELECT * FROM incidents WHERE region_id IS ? AND closed_at IS NULL
                             ORDER BY last_call_at DESC""", (rid,)).fetchall()
    counts = _unit_counts(conn, [a["id"] for a in active])
    active_items = [_incident_brief(a, counts, now) for a in active]
    for it, a in zip(active_items, active):
        it["summary"] = _scrub(a["summary"])
    units = conn.execute("""SELECT COALESCE(service,'other') service, status, COUNT(*) n FROM units
                            WHERE region_id IS ? AND last_heard >= ? GROUP BY 1, 2""",
                         (rid, now - 4 * 3600)).fetchall()
    unit_status = defaultdict(lambda: defaultdict(int))
    for u in units:
        unit_status[u["service"]][u["status"] or "unknown"] += u["n"]
    last_call = conn.execute("""SELECT c.start_time, c.call_line, c.talkgroup_tag, c.talkgroup, c.incident_id,
                                       (SELECT kind FROM incidents WHERE id = c.incident_id) incident_kind,
                                       (SELECT title FROM incidents WHERE id = c.incident_id) incident_title
                                FROM calls c WHERE c.region_id IS ? AND c.enriched_v2_at IS NOT NULL
                                ORDER BY c.start_time DESC LIMIT 1""", (rid,)).fetchone()
    calls_1h = sum(b["calls"] for b in bins[-6:])
    calls_prev_1h = sum(b["calls"] for b in bins[-12:-6])
    midnight = int(datetime.now(A_TZ()).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    today = conn.execute("""SELECT COUNT(*) n, SUM(kind IN ('violence','fire')) danger FROM incidents
                            WHERE region_id IS ? AND first_call_at >= ?""", (rid, midnight)).fetchone()
    latest_enriched = conn.execute("""SELECT MAX(start_time) FROM calls WHERE region_id IS ? AND start_time >= ?
                                      AND enriched_v2_at IS NOT NULL""", (rid, start)).fetchone()[0]
    latest_heard = conn.execute("SELECT MAX(start_time) FROM calls WHERE region_id IS ? AND start_time >= ?",
                                (rid, start)).fetchone()[0]
    conn.close()
    conn2 = _db()
    cleared_24h = conn2.execute("""SELECT COUNT(*) FROM incidents WHERE region_id IS ? AND closed_at IS NOT NULL
                                   AND last_call_at >= ?""", (rid, start)).fetchone()[0]
    conn2.close()
    return ({
        "cleared_24h": cleared_24h,
        "active_by_severity": Counter(it["severity"] or "unknown" for it in active_items),
        "today": {"since": midnight, "incidents": today["n"] or 0, "danger": today["danger"] or 0},
        # How far behind the AI pipeline is: walls can show "catching up" honestly.
        "pipeline": {"latest_heard": latest_heard, "latest_enriched": latest_enriched,
                     "lag_sec": (latest_heard - latest_enriched) if latest_heard and latest_enriched else None},
        "now": now, "region": {k: r.get(k) for k in ("slug", "name", "default_lat", "default_lng",
                                                     "bbox_north", "bbox_south", "bbox_east", "bbox_west")},
        "bins_10min": bins, "bins_start": start,
        "incidents_by_hour": hourly, "opened_24h": opened_24h,
        "active": active_items,
        "active_by_kind": Counter(it["kind"] for it in active_items),
        "active_by_status": Counter(it["status"] for it in active_items),
        "units_by_service_status": {k: dict(v) for k, v in unit_status.items()},
        "headline": {"active": len(active_items), "calls_1h": calls_1h, "calls_prev_1h": calls_prev_1h,
                     "opened_24h": sum(opened_24h.values()),
                     "units_out": sum(n for svc in unit_status.values() for st, n in svc.items()
                                      if st in ACTIVE_STATUSES)},
        "last_call": _last_call_public(last_call),
    })


# -----------------------------------------------------------------------------
# API
# -----------------------------------------------------------------------------
@bp.route("/api/live/config")
def api_config():
    conn = _db()
    r = _region(conn, request.args.get("region"))
    conn.close()
    return jsonify({
        "region": {k: r.get(k) for k in ("id", "slug", "name", "default_lat", "default_lng",
                                          "default_zoom", "bbox_north", "bbox_south",
                                          "bbox_east", "bbox_west")},
        "kinds": KIND_LABELS, "owner": _owner(), "now": int(time.time()),
    })


@bp.route("/api/live/incidents")
def api_incidents():
    now = int(time.time())
    at = request.args.get("at", type=int)            # replay: state as of this moment
    window = request.args.get("window", "active")
    kind = request.args.get("kind") or None
    service = request.args.get("service") or None
    q = (request.args.get("q") or "").strip()
    near = request.args.get("near")
    radius = request.args.get("radius", type=float) or 1.0
    limit = min(request.args.get("limit", type=int) or 300, 1000)
    conn = _db()
    r = _region(conn, request.args.get("region"))
    where, args = ["i.region_id IS ?"], [r.get("id")]
    if at:
        where.append("i.first_call_at <= ? AND i.last_call_at >= ?")
        args += [at, at - 45 * 60]
        now = at
    elif window == "active":
        where.append("i.closed_at IS NULL")
    else:
        where.append("i.last_call_at >= ?")
        args.append(now - WINDOWS.get(window, 86400))
    if kind:
        where.append("i.kind IN (%s)" % ",".join("?" * len(kind.split(","))))
        args += kind.split(",")
    if service:
        where.append("i.service = ?")
        args.append(service)
    if q:
        like = f"%{q}%"
        where.append("""(i.title LIKE ? OR i.summary LIKE ? OR i.location_text LIKE ? OR i.street LIKE ?
                        OR i.cross_street LIKE ? OR i.id = ? OR i.id IN (
                          SELECT e.incident_id FROM unit_events e JOIN units u ON u.id = e.unit_id
                          WHERE u.callsign LIKE ?))""")
        args += [like, like, like, like, like, q.lstrip("#") if q.lstrip("#").isdigit() else -1, like]
    rows = conn.execute(f"""SELECT * FROM incidents i WHERE {' AND '.join(where)}
                            ORDER BY i.last_call_at DESC LIMIT ?""", args + [limit]).fetchall()
    counts = _unit_counts(conn, [x["id"] for x in rows])
    items = [_incident_brief(x, counts, now) for x in rows]
    if at:  # at replay time an incident is "ended" if it had gone quiet
        for it in items:
            it["closed"] = False
            it["status"] = "quiet" if at - it["last_at"] > QUIET_AFTER_SEC else it["status"].replace("ended", "on_scene")
    if near:
        try:
            nlat, nlng = (float(x) for x in near.split(","))
            for it in items:
                it["distance_mi"] = (round(_haversine_mi(nlat, nlng, it["lat"], it["lng"]), 2)
                                     if it["lat"] is not None else None)
            items = [it for it in items if it["distance_mi"] is not None and it["distance_mi"] <= radius]
            items.sort(key=lambda it: it["distance_mi"])
        except ValueError:
            pass
    locked = 0
    if _free():   # free tier: the big stories only (newsworthy.py), the rest is Plus
        keep = [it for it in items if news_score(it)[1]]
        locked, items = len(items) - len(keep), keep
    _attach_list_extras(conn, items)
    kinds = Counter(it["kind"] for it in items)
    ended_today = 0
    if window == "active" and not at:
        midnight = int(datetime.now(A_TZ()).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        ended_today = conn.execute("""SELECT COUNT(*) FROM incidents WHERE region_id IS ? AND closed_at IS NOT NULL
                                      AND last_call_at >= ?""", (r.get("id"), midnight)).fetchone()[0]
    conn.close()
    return jsonify({"region": r.get("slug"), "now": now, "items": items, "kinds": kinds,
                    "ended_today": ended_today, "locked": locked})


def _attach_list_extras(conn, items):
    """Latest radio line + responding units on each list item (one query each)."""
    ids = [it["id"] for it in items]
    if not ids:
        return
    q = ",".join("?" * len(ids))
    last = {r["incident_id"]: r for r in conn.execute(f"""
        SELECT incident_id, call_line, start_time, talkgroup_tag FROM calls WHERE id IN (
          SELECT MAX(id) FROM calls WHERE incident_id IN ({q}) AND call_line IS NOT NULL
          AND call_line != '' GROUP BY incident_id)""", ids)}
    units = defaultdict(list)
    for r in conn.execute(f"""
        SELECT e.incident_id, u.callsign, u.service,
               CASE WHEN u.incident_id = e.incident_id THEN u.status ELSE 'left' END st, MIN(e.at) first_at,
               CASE WHEN u.incident_id = e.incident_id THEN u.status_since ELSE MAX(e.at) END since
        FROM unit_events e JOIN units u ON u.id = e.unit_id WHERE e.incident_id IN ({q})
        GROUP BY e.incident_id, u.id ORDER BY first_at""", ids):
        units[r["incident_id"]].append({"callsign": r["callsign"], "service": r["service"], "status": r["st"],
                                        "since": r["since"]})
    times = defaultdict(list)
    for r in conn.execute(f"""SELECT incident_id, start_time FROM calls WHERE incident_id IN ({q})
                              ORDER BY start_time""", ids):
        times[r["incident_id"]].append(int(r["start_time"]))
    # "moderated": the public sees this story softened or with words hidden (sensitive call, or a name /
    # address / plate masked in its radio traffic). The all-content view outlines these in red.
    masked = {r[0] for r in conn.execute(f"""SELECT DISTINCT incident_id FROM calls WHERE incident_id IN ({q})
                                             AND redact_json IS NOT NULL AND redact_json NOT IN ('', '[]')""", ids)}
    stages = defaultdict(dict)
    for r in conn.execute(f"""SELECT incident_id, status, MIN(at) at FROM unit_events WHERE incident_id IN ({q})
                              AND status IN ('dispatched','en_route','on_scene','transporting','cleared')
                              GROUP BY incident_id, status""", ids):
        stages[r["incident_id"]][r["status"]] = r["at"]
    for it in items:
        it["call_times"] = times.get(it["id"], [])[-200:]
        st = stages.get(it["id"], {})
        it["en_route_at"] = st.get("en_route") or st.get("dispatched")
        it["on_scene_at"] = st.get("on_scene")
        it["transport_at"] = st.get("transporting")
        it["cleared_at"] = st.get("cleared")
        it["score"] = _importance(it)
        lr = last.get(it["id"])
        if it.get("softened"):
            it["last_line"] = {"text": f"Units are handling a {it['title'].lower()}.",
                               "at": lr["start_time"] if lr else it["last_at"], "channel": None}
        elif lr:
            it["last_line"] = {"text": _scrub(lr["call_line"]), "at": lr["start_time"], "channel": lr["talkgroup_tag"]}
        else:
            it["last_line"] = None
        it["unit_list"] = units.get(it["id"], [])[:12]
        it["moderated"] = bool(it.get("sensitive") or it.get("softened") or it["id"] in masked)


SEV_WEIGHT = {"critical": 40, "high": 25, "medium": 10, "moderate": 10, "low": 3}
BIG_RESOURCES = {"hazmat", "air", "swat", "rescue", "examiner", "ladder", "dps", "k9"}


def _importance(it) -> float:
    """How big an incident was: severity, how many units, how much radio,
    special resources and how long it ran. Used to pick 'the
    biggest' for recaps; not shown as a number."""
    units = len(it.get("unit_list") or [])
    specials = sum(1 for r in it.get("responders") or [] if r["key"] in BIG_RESOURCES)
    mins = max(0, (it.get("last_at") or 0) - (it.get("first_at") or 0)) / 60
    return round(SEV_WEIGHT.get(it.get("severity"), 2) + 4 * min(units, 12) + 1.5 * min(it.get("calls") or 0, 20)
                 + 8 * specials + min(mins, 120) / 6, 1)


STATUS_LABELS = {"reported": "Reported", "dispatched": "Units dispatched", "en_route": "Units en route",
                 "on_scene": "On scene", "transporting": "Transporting", "cleared": "Units clearing",
                 "closed": "Closed"}


def _status_history(conn, inc) -> list[dict]:
    """Milestones derived from unit events: first time each stage was reached."""
    out = [{"at": inc["first_call_at"], "status": "reported", "label": "Reported", "unit": None}]
    seen = set()
    for r in conn.execute("""SELECT e.status, e.at, u.callsign FROM unit_events e JOIN units u ON u.id = e.unit_id
                             WHERE e.incident_id = ? AND e.status IN
                             ('dispatched','en_route','on_scene','transporting','cleared')
                             ORDER BY e.at""", (inc["id"],)):
        if r["status"] in seen:
            continue
        seen.add(r["status"])
        out.append({"at": r["at"], "status": r["status"], "label": STATUS_LABELS[r["status"]], "unit": r["callsign"]})
    if inc["closed_at"]:
        out.append({"at": inc["closed_at"], "status": "closed", "label": "Closed", "unit": None})
    # canonical stage order (radio is messy: a transport can be heard before "on scene")
    rank = {k: n for n, k in enumerate(STATUS_LABELS)}
    out.sort(key=lambda x: rank[x["status"]])
    return out


# --- place search -------------------------------------------------------------
_PLACE_CACHE: dict[tuple, tuple[float, list]] = {}
_NOM_LOCK = threading.Lock()
_NOM_LAST = [0.0]


@bp.route("/api/live/places")
def api_places():
    """JAFO place search: towns and blocks JAFO has heard, then OpenStreetMap
    (bounded to the region). Never returns house numbers."""
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"items": []})
    conn = _db()
    r = _region(conn, request.args.get("region"))
    key = (r.get("slug"), q.lower())
    hit = _PLACE_CACHE.get(key)
    if hit and time.time() - hit[0] < 3600:
        conn.close()
        return jsonify({"items": hit[1]})
    like = f"%{q}%"
    items, seen = [], set()
    for c in conn.execute("""SELECT city, AVG(lat) lat, AVG(lng) lng, COUNT(*) n FROM incidents
                             WHERE region_id IS ? AND city LIKE ? AND lat IS NOT NULL
                             GROUP BY city ORDER BY n DESC LIMIT 5""", (r.get("id"), like)):
        items.append({"label": c["city"], "sub": f"Town · {c['n']} incidents heard", "lat": c["lat"],
                      "lng": c["lng"], "kind": "town", "zoom": 13})
        seen.add(c["city"].lower())
    for c in conn.execute("""SELECT location_text, city, AVG(lat) lat, AVG(lng) lng, COUNT(*) n FROM incidents
                             WHERE region_id IS ? AND (location_text LIKE ? OR street LIKE ? OR cross_street LIKE ?)
                             AND lat IS NOT NULL AND geo_precision != 'city'
                             GROUP BY location_text ORDER BY n DESC, MAX(last_call_at) DESC LIMIT 8""",
                          (r.get("id"), like, like, like)):
        lab = _scrub(c["location_text"])
        if not lab or lab.lower() in seen:
            continue
        seen.add(lab.lower())
        items.append({"label": lab, "sub": f"{c['city'] or ''} · heard {c['n']}×".strip(" ·"),
                      "lat": c["lat"], "lng": c["lng"], "kind": "block", "zoom": 16})
    conn.close()
    if len(items) < 5 and r.get("bbox_west") is not None:
        try:
            with _NOM_LOCK:
                wait = 1.1 - (time.time() - _NOM_LAST[0])
                if wait > 0:
                    time.sleep(wait)
                _NOM_LAST[0] = time.time()
                res = requests.get("https://nominatim.openstreetmap.org/search", params={
                    "q": q, "format": "jsonv2", "limit": 6, "bounded": 1, "countrycodes": "us",
                    "viewbox": f"{r['bbox_west']},{r['bbox_north']},{r['bbox_east']},{r['bbox_south']}"},
                    headers={"User-Agent": "jafo-live/1.0"}, timeout=8).json()
            for n in res:
                name = n.get("name") or (n.get("display_name") or "").split(",")[0]
                if not name or name.lower() in seen or (name[:1].isdigit() and n.get("type") == "house"):
                    continue
                seen.add(name.lower())
                parts = [p.strip() for p in (n.get("display_name") or "").split(",")]
                items.append({"label": name, "sub": ", ".join(parts[1:3]), "lat": float(n["lat"]),
                              "lng": float(n["lon"]), "kind": n.get("category") or "place", "zoom": 15})
        except Exception:
            pass
    _PLACE_CACHE[key] = (time.time(), items[:10])
    return jsonify({"items": items[:10]})


def A_TZ():
    from zoneinfo import ZoneInfo
    import os
    return ZoneInfo(os.environ.get("JAFO_TZ", "America/Chicago"))


@bp.route("/api/live/incidents/<int:iid>")
def api_incident(iid: int):
    now = int(time.time())
    owner = _owner()
    conn = _db()
    inc = conn.execute("SELECT * FROM incidents WHERE id = ?", (iid,)).fetchone()
    if not inc:
        conn.close()
        abort(404)
    counts = _unit_counts(conn, [iid])
    d = _incident_brief(inc, counts, now)
    if _free() and not news_score(d)[1]:
        conn.close()
        B.need(1)
    d["summary"] = _scrub(inc["summary"])
    d["people"] = _jl(inc["people_json"])
    d["vehicles"] = _jl(inc["vehicles_json"])
    calls = conn.execute(f"SELECT {CALL_COLS} FROM calls c WHERE c.incident_id = ? ORDER BY c.start_time",
                         (iid,)).fetchall()
    full = _full(inc["region_id"])
    d["timeline"] = [_call_public(c, owner, full=full) for c in calls]
    if full:
        d["unredacted"] = True
    d["moderated"] = bool(d.get("sensitive") or d.get("softened") or any(_jl(c["redact_json"]) for c in calls))
    d["duration_sec"] = int(sum((c["duration_sec"] or 0) for c in calls))
    units = conn.execute("""
        SELECT u.id, u.callsign, u.service, u.role, u.status, u.status_since, u.incident_id,
               MIN(e.at) first_at, MAX(e.at) last_at
        FROM unit_events e JOIN units u ON u.id = e.unit_id
        WHERE e.incident_id = ? GROUP BY u.id ORDER BY first_at""", (iid,)).fetchall()
    d["units_list"] = []
    for u in units:
        on_this = u["incident_id"] == iid
        last_ev = conn.execute("""SELECT status, at FROM unit_events WHERE unit_id = ? AND incident_id = ?
                                  AND status != 'unknown' ORDER BY at DESC LIMIT 1""", (u["id"], iid)).fetchone()
        d["units_list"].append({
            "id": u["id"], "callsign": u["callsign"], "service": u["service"], "role": u["role"],
            "status": (u["status"] if on_this else (last_ev["status"] if last_ev else "unknown")),
            "since": u["status_since"] if on_this else (last_ev["at"] if last_ev else u["last_at"]),
            "on_this": on_this,
        })
    # responding-unit trails: where each unit was (incident pins) before this one
    d["trails"] = _unit_trails(conn, [u["id"] for u in units], inc["first_call_at"] - 3 * 3600,
                               inc["last_call_at"], iid)
    d["related_news"] = _related_news(conn, inc)
    d["status_history"] = _status_history(conn, inc)
    if _wall() and _is_sensitive(inc):
        d.update(summary=None, people=[], vehicles=[], related_news=[], trails=[])
        d["timeline"] = [_soften_call(t, inc["kind"]) for t in d["timeline"]]
    elif d.get("sensitive"):
        for t in d["timeline"]:
            t["sensitive"] = True
    slug_row = conn.execute("SELECT slug FROM regions WHERE id = ?", (inc["region_id"],)).fetchone()
    conn.close()
    try:
        import cameras
        d["cameras"] = cameras.nearby(slug_row["slug"] if slug_row else None, inc["lat"], inc["lng"]) \
            if inc["lat"] is not None and inc["geo_precision"] not in ("city",) else []
    except Exception:
        d["cameras"] = []
    return jsonify(d)


def _unit_trails(conn, unit_ids, since, until, iid):
    out = []
    for uid in unit_ids[:8]:
        pts = conn.execute("""
            SELECT e.at, i.lat, i.lng, i.id FROM unit_events e JOIN incidents i ON i.id = e.incident_id
            WHERE e.unit_id = ? AND e.at BETWEEN ? AND ? AND i.lat IS NOT NULL ORDER BY e.at""",
            (uid, since, until)).fetchall()
        seq = []
        for p in pts:
            if not seq or seq[-1]["incident_id"] != p["id"]:
                seq.append({"at": p["at"], "lat": p["lat"], "lng": p["lng"], "incident_id": p["id"]})
        if len(seq) >= 2 and seq[-1]["incident_id"] == iid:
            out.append({"unit_id": uid, "points": seq[-2:]})
    return out


def _related_news(conn, inc):
    """Our own News Desk stories built from calls in this incident (feed-visible only)."""
    try:
        ids = {r[0] for r in conn.execute("SELECT id FROM calls WHERE incident_id = ?", (inc["id"],))}
        if not ids:
            return []
        out = []
        for s in conn.execute(f"""SELECT id, COALESCE(news_title, title) title, primary_call_id, related_call_ids
                                  FROM stories WHERE last_call_at >= ? AND created_at <= ? AND {A._FEED_VISIBLE}
                                  ORDER BY created_at DESC LIMIT 300""",
                              (inc["first_call_at"] - 600, (inc["last_call_at"] or 0) + 6 * 3600)):
            rel = {int(x) for x in str(s["related_call_ids"] or "").replace("[", "").replace("]", "").split(",")
                   if x.strip().isdigit()}
            if s["primary_call_id"] in ids or rel & ids:
                out.append({"id": s["id"], "title": s["title"], "url": f"/news/{s['id']}"})
        return out[:5]
    except Exception:
        return []


@bp.route("/api/live/units")
def api_units():
    B.need(1)
    now = int(time.time())
    scope = request.args.get("scope", "out")
    conn = _db()
    r = _region(conn, request.args.get("region"))
    if scope == "out":
        rows = conn.execute(f"""
            SELECT u.*, i.title inc_title, i.kind inc_kind, i.lat inc_lat, i.lng inc_lng,
                   i.sensitive inc_sensitive, i.summary inc_summary, i.type inc_type
            FROM units u LEFT JOIN incidents i ON i.id = u.incident_id
            WHERE u.region_id IS ? AND u.status IN ({','.join('?' * len(ACTIVE_STATUSES))})
              AND u.last_heard >= ?
            ORDER BY u.service, u.callsign""", (r.get("id"), *ACTIVE_STATUSES, now - 4 * 3600)).fetchall()
    else:
        rows = conn.execute("""
            SELECT u.*, i.title inc_title, i.kind inc_kind, i.lat inc_lat, i.lng inc_lng,
                   i.sensitive inc_sensitive, i.summary inc_summary, i.type inc_type
            FROM units u LEFT JOIN incidents i ON i.id = u.incident_id
            WHERE u.region_id IS ? AND u.last_heard >= ?
            ORDER BY u.last_heard DESC LIMIT 400""", (r.get("id"), now - 24 * 3600)).fetchall()
    conn.close()
    wall = _wall()
    items = [{
        "id": u["id"], "callsign": u["callsign"], "service": u["service"] or "other", "role": u["role"],
        "status": u["status"] or "unknown", "since": u["status_since"], "last_heard": u["last_heard"],
        "incident_id": u["incident_id"],
        "incident_title": (_soft_title(u["inc_kind"]) if wall and u["incident_id"] and _is_sensitive(
            {"sensitive": u["inc_sensitive"], "title": u["inc_title"], "summary": u["inc_summary"],
             "type": u["inc_type"]}) else u["inc_title"]),
        "incident_kind": u["inc_kind"],
        "incident_sensitive": bool(u["incident_id"]) and _is_sensitive(
            {"sensitive": u["inc_sensitive"], "title": u["inc_title"], "summary": u["inc_summary"],
             "type": u["inc_type"]}),
        "lat": u["inc_lat"], "lng": u["inc_lng"], "location": _scrub(u["location_text"]),
    } for u in rows]
    return jsonify({"items": items, "now": now})


@bp.route("/api/live/units/<int:uid>")
def api_unit(uid: int):
    B.need(1)
    owner = _owner()
    conn = _db()
    u = conn.execute("SELECT * FROM units WHERE id = ?", (uid,)).fetchone()
    if not u:
        conn.close()
        abort(404)
    since = int(time.time()) - 7 * 86400
    evs = conn.execute("""
        SELECT e.at, e.status, e.incident_id, e.call_id, e.location_text,
               i.title, i.kind, i.lat, i.lng, i.location_text inc_loc
        FROM unit_events e LEFT JOIN incidents i ON i.id = e.incident_id
        WHERE e.unit_id = ? AND e.at >= ? ORDER BY e.at""", (uid, since)).fetchall()
    # Activity: collapse consecutive events into status steps
    steps = []
    for e in evs:
        st = e["status"]
        key = (st, e["incident_id"])
        if steps and (steps[-1]["status"], steps[-1]["incident_id"]) == key:
            steps[-1]["until"] = e["at"]
            continue
        if steps:
            steps[-1]["until"] = e["at"]
        steps.append({"at": e["at"], "until": e["at"], "status": st, "incident_id": e["incident_id"],
                      "title": e["title"], "kind": e["kind"],
                      "location": _scrub(e["inc_loc"] or e["location_text"]),
                      "lat": e["lat"], "lng": e["lng"]})
    call_ids = [e["call_id"] for e in evs if e["call_id"]]
    calls = []
    if call_ids:
        q = ",".join("?" * len(call_ids[-200:]))
        calls = [_call_public(c, owner, full=_full(u["region_id"] if "region_id" in u.keys() else None)) for c in conn.execute(
            f"SELECT {CALL_COLS} FROM calls c WHERE c.id IN ({q}) ORDER BY c.start_time", call_ids[-200:])]
    inc = None
    if u["incident_id"]:
        i = conn.execute("SELECT id, title, kind, lat, lng, location_text FROM incidents WHERE id = ?",
                         (u["incident_id"],)).fetchone()
        inc = dict(i) if i else None
    conn.close()
    return jsonify({
        "id": u["id"], "callsign": u["callsign"], "service": u["service"], "role": u["role"],
        "status": u["status"] or "unknown", "since": u["status_since"], "last_heard": u["last_heard"],
        "location": _scrub(u["location_text"]), "incident": inc,
        "activity": [s for s in steps if s["status"] != "unknown" or s["incident_id"]],
        "radio": calls,
    })


@bp.route("/api/live/radio")
def api_radio():
    B.need(1)
    owner = _owner()
    since = request.args.get("since", type=int)
    before = request.args.get("before", type=int)
    limit = min(request.args.get("limit", type=int) or 60, 300)
    conn = _db()
    r = _region(conn, request.args.get("region"))
    where, args = ["c.region_id IS ?", "c.enriched_v2_at IS NOT NULL"], [r.get("id")]
    if since:
        where.append("c.start_time > ?")
        args.append(since)
    if before:
        where.append("c.start_time < ?")
        args.append(before)
    if request.args.get("channels"):
        chans = [int(x) for x in request.args["channels"].split(",") if x.strip().isdigit()]
        if chans:
            where.append("c.talkgroup NOT IN (%s)" % ",".join("?" * len(chans)))
            args += chans
    if request.args.get("hide_chatter") == "1":
        where.append("(c.incident_id IS NOT NULL OR c.incident_type NOT IN ('Radio Chatter'))")
    rows = conn.execute(f"""SELECT {CALL_COLS}, i.title inc_title, i.kind inc_kind, i.sensitive inc_sensitive,
                                   i.summary inc_summary, i.type inc_type
                            FROM calls c LEFT JOIN incidents i ON i.id = c.incident_id
                            WHERE {' AND '.join(where)}
                            ORDER BY c.start_time {'ASC' if since and not before else 'DESC'} LIMIT ?""",
                        args + [limit]).fetchall()
    wall = _wall()
    items = []
    full_view = _full(r.get("id"))
    for c in rows:
        d = _call_public(c, owner, {"id": c["incident_id"], "title": c["inc_title"], "kind": c["inc_kind"]}
                         if c["incident_id"] else None, full=full_view)
        sens = bool(c["incident_id"]) and _is_sensitive({"sensitive": c["inc_sensitive"], "title": c["inc_title"],
                                                          "summary": c["inc_summary"], "type": c["inc_type"]})
        if wall and sens:
            d = _soften_call(d, c["inc_kind"])
        elif sens:
            d["sensitive"] = True
            if d.get("incident"):
                d["incident"]["sensitive"] = True
        items.append(d)
    if since and not before:
        items.reverse()
    chans = conn.execute("""SELECT talkgroup, MAX(talkgroup_tag) tag, COUNT(*) n FROM calls
                            WHERE region_id IS ? AND start_time >= ? GROUP BY talkgroup ORDER BY n DESC LIMIT 60""",
                         (r.get("id"), int(time.time()) - 86400)).fetchall()
    conn.close()
    return jsonify({"items": items, "channels": [{"talkgroup": c["talkgroup"], "name": c["tag"] or f"TG {c['talkgroup']}",
                                                  "calls_24h": c["n"]} for c in chans],
                    "now": int(time.time())})


@bp.route("/api/live/codes")
def api_codes():
    conn = _db()
    r = _region(conn, request.args.get("region"))
    tally: dict[str, Counter] = defaultdict(Counter)
    for row in conn.execute("""SELECT codes_json FROM calls WHERE region_id IS ? AND start_time >= ?
                               AND codes_json IS NOT NULL AND codes_json != '[]'""",
                            (r.get("id"), int(time.time()) - 30 * 86400)):
        for c in _jl(row["codes_json"]):
            code = (c.get("code") or "").strip()
            if code and c.get("meaning"):
                tally[code.upper()][c["meaning"].strip()] += 1
    conn.close()
    items = sorted(({"code": k, "meaning": v.most_common(1)[0][0], "heard": sum(v.values())}
                    for k, v in tally.items()), key=lambda x: -x["heard"])
    return jsonify({"items": items[:150]})


@bp.route("/api/live/stats")
def api_stats():
    days = min(request.args.get("days", type=int) or 30, 365)
    kind = request.args.get("kind") or None
    now = int(time.time())
    tz = A_TZ()
    conn = _db()
    r = _region(conn, request.args.get("region"))
    args = [r.get("id"), now - days * 86400]
    kw = ""
    if kind:
        kw = " AND kind = ?"
        args.append(kind)
    incs = conn.execute(f"""SELECT * FROM incidents WHERE region_id IS ? AND first_call_at >= ?{kw}""",
                        args).fetchall()
    by_hour, by_wd, by_day = [0] * 24, [0] * 7, Counter()
    streets, places, crash_spots = Counter(), Counter(), defaultdict(list)
    for i in incs:
        dt = datetime.fromtimestamp(i["first_call_at"], tz)
        by_hour[dt.hour] += 1
        by_wd[dt.weekday()] += 1
        night = (dt - timedelta(hours=6)).date().isoformat()   # "night of" grouping
        by_day[night] += 1
        if i["street"]:
            streets[i["street"].strip()] += 1
        if i["geo_precision"] == "place" and i["location_text"]:
            places[i["location_text"].split(",")[0].strip()] += 1
        if i["kind"] == "traffic" and i["street"] and i["cross_street"]:
            crash_spots[f"{i['street']} & {i['cross_street']}"].append(dt.hour)
    ndays = max(1, min(days, (now - min([i["first_call_at"] for i in incs], default=now)) // 86400 + 1))

    def tod(h):
        return "Overnight" if h < 6 else "Morning" if h < 12 else "Afternoon" if h < 18 else "Evening"
    # Response: first dispatched/en_route -> first on_scene per (unit, incident)
    resp = defaultdict(list)
    ids = [i["id"] for i in incs]
    city_of = {i["id"]: (i["city"] or "Unknown") for i in incs}
    for chunk in range(0, len(ids), 500):
        part = ids[chunk:chunk + 500]
        q = ",".join("?" * len(part))
        first = {}
        for e in conn.execute(f"""SELECT unit_id, incident_id, status, MIN(at) at FROM unit_events
                                  WHERE incident_id IN ({q}) AND status IN ('dispatched','en_route','on_scene')
                                  GROUP BY unit_id, incident_id, status""", part):
            first.setdefault((e["unit_id"], e["incident_id"]), {})[e["status"]] = e["at"]
        for (uid, iid), st in first.items():
            t0 = min([st[k] for k in ("dispatched", "en_route") if k in st], default=None)
            t1 = st.get("on_scene")
            if t0 and t1 and 30 <= t1 - t0 <= 3600:
                h = datetime.fromtimestamp(t0, tz).hour
                mins = (t1 - t0) / 60
                resp[(tod(h), city_of[iid])].append(mins)
                resp[(tod(h), "All")].append(mins)
                resp[("All day", city_of[iid])].append(mins)
                resp[("All day", "All")].append(mins)
    top_cities = sorted({k[1] for k in resp if k[1] != "All"},
                        key=lambda c: -len(resp.get(("All day", c), [])))[:4]
    response = {"cities": top_cities + ["All"], "rows": []}
    for t in ["Overnight", "Morning", "Afternoon", "Evening", "All day"]:
        row = {"tod": t}
        for c in top_cities + ["All"]:
            v = resp.get((t, c))
            row[c] = round(statistics.median(v), 1) if v and len(v) >= 3 else None
        response["rows"].append(row)
    allv = resp.get(("All day", "All"), [])
    response["median"] = round(statistics.median(allv), 1) if allv else None
    response["samples"] = len(allv)

    def top(sort_key, filt=lambda i: True, n=10):
        rows = sorted((i for i in incs if filt(i)), key=sort_key, reverse=True)[:n]
        return [{"id": i["id"], "title": _soft_title(i["kind"]) if _wall() and _is_sensitive(i) else i["title"],
                 "sensitive": _is_sensitive(i) and not _wall(),
                 "at": i["first_call_at"], "kind": i["kind"],
                 "location": _scrub(i["location_text"]), "calls": i["call_count"]} for i in rows]
    sev = {"critical": 4, "high": 3, "medium": 2, "low": 1}
    unit_n = Counter()
    for chunk in range(0, len(ids), 500):
        part = ids[chunk:chunk + 500]
        q = ",".join("?" * len(part))
        for e in conn.execute(f"""SELECT incident_id, COUNT(DISTINCT unit_id) n FROM unit_events
                                  WHERE incident_id IN ({q}) GROUP BY incident_id""", part):
            unit_n[e["incident_id"]] = e["n"]
    conn.close()

    def kw_filter(*words):
        return lambda i: any(w in f"{i['title']} {i['type']} {i['summary']}".lower() for w in words)
    lists = {
        "serious": top(lambda i: (sev.get(i["severity"], 0), unit_n[i["id"]], i["call_count"]),
                       lambda i: sev.get(i["severity"], 0) >= 3),
        "pursuits": top(lambda i: i["call_count"], kw_filter("pursuit", "chase", "fled", "fleeing", "evading")),
        "fires": top(lambda i: i["call_count"], lambda i: i["kind"] == "fire"),
        "traffic": top(lambda i: (unit_n[i["id"]], i["call_count"]), lambda i: i["kind"] == "traffic"),
        "animals": top(lambda i: i["call_count"], lambda i: i["notable"] == "animal" or kw_filter(
            "animal", "dog", "cow", "horse", "cattle", "snake", "goat", "livestock", "loose")(i)),
        "funniest": top(lambda i: i["call_count"], lambda i: i["notable"] == "funny"),
        "strangest": top(lambda i: i["call_count"], lambda i: i["notable"] == "strange"),
        "most_units": top(lambda i: unit_n[i["id"]]),
        "most_calls": top(lambda i: i["call_count"]),
        "longest": top(lambda i: (i["last_call_at"] or 0) - (i["first_call_at"] or 0)),
    }
    for k in ("most_units", "serious", "traffic"):
        for it in lists[k]:
            it["units"] = unit_n[it["id"]]
    for it in lists["longest"]:
        src = next(i for i in incs if i["id"] == it["id"])
        it["minutes"] = round(((src["last_call_at"] or 0) - (src["first_call_at"] or 0)) / 60)
    wd_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    return jsonify({
        "days": days, "total": len(incs), "per_day": round(len(incs) / ndays, 1),
        "by_hour": by_hour, "by_weekday": [{"day": wd_names[i], "n": by_wd[i]} for i in range(7)],
        "busiest_nights": [{"night": d, "n": n} for d, n in by_day.most_common(3)],
        "streets": [{"name": s, "n": n} for s, n in streets.most_common(8)],
        "places": [{"name": s, "n": n} for s, n in places.most_common(8)],
        "crash_spots": [{"name": s, "n": len(h), "typical": tod(statistics.median(h))}
                        for s, h in sorted(crash_spots.items(), key=lambda kv: -len(kv[1]))[:8]],
        "response": response, "lists": lists,
        "kinds": Counter(i["kind"] or "other" for i in incs),
    })


def _last_call_public(row):
    if not row:
        return None
    d = dict(row)
    if _wall() and d.get("incident_id"):
        conn = _db()
        inc = conn.execute("SELECT * FROM incidents WHERE id = ?", (d["incident_id"],)).fetchone()
        conn.close()
        if inc and _is_sensitive(inc):
            d.update(call_line=f"Units are handling a {_soft_title(inc['kind']).lower()}.",
                     incident_title=_soft_title(inc["kind"]))
    elif d.get("incident_id"):
        conn = _db()
        inc = conn.execute("SELECT * FROM incidents WHERE id = ?", (d["incident_id"],)).fetchone()
        conn.close()
        d["incident_sensitive"] = bool(inc) and _is_sensitive(inc)
    return d


@bp.route("/api/live/replay")
def api_replay():
    """Calls-per-5-minutes histogram for a day plus the call index, so the
    client can scrub through time and re-query incidents?at=..."""
    B.need(1)
    tz = A_TZ()
    day = request.args.get("day")
    try:
        d0 = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=tz) if day else \
            datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    except ValueError:
        abort(400)
    start, end = int(d0.timestamp()), int((d0 + timedelta(days=1)).timestamp())
    owner = _owner()
    conn = _db()
    r = _region(conn, request.args.get("region"))
    rows = conn.execute(f"""SELECT {CALL_COLS} FROM calls c WHERE c.region_id IS ? AND c.start_time >= ?
                            AND c.start_time < ? AND c.enriched_v2_at IS NOT NULL ORDER BY c.start_time""",
                        (r.get("id"), start, end)).fetchall()
    conn.close()
    bins = [0] * 288
    for c in rows:
        bins[min(287, max(0, (c["start_time"] - start) // 300))] += 1
    calls = [{"id": c["id"], "at": c["start_time"], "dur": c["duration_sec"],
              "channel": c["talkgroup_tag"] or f"TG {c['talkgroup']}", "line": _scrub(c["call_line"]),
              "incident_id": c["incident_id"], "audio": _audio_url(c, owner)} for c in rows]
    return jsonify({"day": d0.date().isoformat(), "start": start, "end": end, "bins": bins, "calls": calls})


@bp.route("/api/live/report", methods=["POST"])
def api_report():
    body = request.get_json(silent=True) or {}
    reason = str(body.get("reason") or "")[:60]
    note = str(body.get("note") or "")[:1000]
    if not reason:
        abort(400)
    conn = _db()
    conn.execute("INSERT INTO call_reports (call_id, incident_id, reason, note, created_at) VALUES (?, ?, ?, ?, ?)",
                 (body.get("call_id"), body.get("incident_id"), reason, note, int(time.time())))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


_presence_cols = False


def _presence_schema(conn):
    """City-level place for each viewer (never the IP itself)."""
    global _presence_cols
    if _presence_cols:
        return
    cols = {row[1] for row in conn.execute("PRAGMA table_info(presence)")}
    for c, t in (("place", "TEXT"), ("lat", "REAL"), ("lng", "REAL")):
        if c not in cols:
            conn.execute(f"ALTER TABLE presence ADD COLUMN {c} {t}")
    _presence_cols = True


def _viewer_ip() -> str:
    return (request.headers.get("X-Real-IP") or request.remote_addr or "").strip()


@bp.route("/api/live/presence", methods=["POST"])
def api_presence():
    body = request.get_json(silent=True) or {}
    cid = str(body.get("client_id") or "")[:64]
    now = int(time.time())
    conn = _db()
    _presence_schema(conn)
    r = _region(conn, body.get("region"))
    if cid:
        geoip.maybe_refresh()
        g = geoip.lookup(_viewer_ip())
        conn.execute("INSERT OR REPLACE INTO presence (client_id, region_id, seen_at, place, lat, lng) VALUES (?, ?, ?, ?, ?, ?)",
                     (cid, r.get("id"), now, g and g["name"], g and g["lat"], g and g["lng"]))
        conn.execute("DELETE FROM presence WHERE seen_at < ?", (now - 600,))
        conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM presence WHERE region_id IS ? AND seen_at >= ?",
                     (r.get("id"), now - 75)).fetchone()[0]
    conn.close()
    return jsonify({"watching": max(1, n)})


@bp.route("/api/live/presence/map")
def api_presence_map():
    """Where people are watching from right now, by city. Counts only; no IPs,
    no client ids, nothing finer than a city centroid."""
    now = int(time.time())
    conn = _db()
    _presence_schema(conn)
    r = _region(conn, request.args.get("region"))
    rows = conn.execute("""SELECT place, lat, lng, COUNT(*) n FROM presence
                           WHERE region_id IS ? AND seen_at >= ? GROUP BY place, lat, lng ORDER BY n DESC""",
                        (r.get("id"), now - 75)).fetchall()
    allr = conn.execute("SELECT COUNT(*) FROM presence WHERE seen_at >= ?", (now - 75,)).fetchone()[0]
    conn.close()
    places = [{"name": x["place"], "lat": x["lat"], "lng": x["lng"], "n": x["n"]} for x in rows if x["place"]]
    unknown = sum(x["n"] for x in rows if not x["place"])
    resp = jsonify({"region": r.get("slug"), "watching": max(1, sum(x["n"] for x in rows)), "places": places,
                    "unknown": unknown, "all_regions": allr, "window_sec": 75,
                    "source": "City estimated from internet address (IP to City Lite by DB-IP.com, CC BY 4.0)"})
    resp.headers["Cache-Control"] = "public, max-age=10"
    return resp


# --- weather / warnings (NWS, no key; cached) ---------------------------------
_WX_CACHE: dict[str, tuple[float, dict]] = {}
_WX_LOCK = threading.Lock()


def _nws(url: str, ttl: int):
    with _WX_LOCK:
        hit = _WX_CACHE.get(url)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    r = requests.get(url, headers={**UA, "Accept": "application/geo+json"}, timeout=10)
    r.raise_for_status()
    data = r.json()
    with _WX_LOCK:
        _WX_CACHE[url] = (time.time(), data)
    return data


# ----------------------------------------------------------------------------- CB radio
# CB (27 MHz AM) is one band of the Pi's HackRF hopper (pi/services/sdr_hop.py). Calls arrive as
# talkgroups 927001-927040 tagged "Private · CB n". /api/live/cb = activity for the Console chip;
# admins can make the HackRF sit on CB and hear it live (Pi icecast, proxied over Tailscale).
CB_TG = (927001, 927040)
_HOP_URL = os.environ.get("JAFO_HOP_CONTROL_URL", "").rstrip("/")
_HOP_SECRET = os.environ.get("JAFO_HOP_SECRET", "")
_CB_STREAM = os.environ.get("JAFO_CB_STREAM_URL", "")
_hop_cache = {"at": 0.0, "v": None}
_cb_streams = [0]


def _hop_state():
    if not (_HOP_URL and _HOP_SECRET):
        return None
    if time.time() - _hop_cache["at"] < 10:
        return _hop_cache["v"]
    try:
        v = requests.get(_HOP_URL + "/state", headers={"X-Jafo-Hop-Secret": _HOP_SECRET}, timeout=3).json()
    except (requests.RequestException, ValueError):
        v = None
    _hop_cache.update(at=time.time(), v=v)
    return v


@bp.route("/api/live/cb")
def api_cb():
    owner = _owner()
    conn = _db()
    r = _region(conn, request.args.get("region"))
    now = int(time.time())
    base = "c.region_id IS ? AND c.talkgroup BETWEEN ? AND ?"
    args = [r.get("id"), *CB_TG]
    n10 = conn.execute(f"SELECT COUNT(*) FROM calls c WHERE {base} AND c.start_time > ?", (*args, now - 600)).fetchone()[0]
    n60 = conn.execute(f"SELECT COUNT(*) FROM calls c WHERE {base} AND c.start_time > ?", (*args, now - 3600)).fetchone()[0]
    chans = [{"ch": tg - 927000, "n": n, "last": last} for tg, n, last in conn.execute(
        f"SELECT c.talkgroup, COUNT(*), MAX(c.start_time) FROM calls c WHERE {base} AND c.start_time > ? "
        "GROUP BY c.talkgroup ORDER BY 2 DESC", (*args, now - 3600))]
    rows = conn.execute(f"SELECT {CALL_COLS} FROM calls c WHERE {base} AND c.enriched_v2_at IS NOT NULL "
                        "ORDER BY c.start_time DESC LIMIT 25", args).fetchall()
    last = conn.execute(f"SELECT MAX(c.start_time) FROM calls c WHERE {base}", args).fetchone()[0]
    conn.close()
    hop = _hop_state() or {}
    on_cb = hop.get("band") == "cb"
    heat = "hot" if n10 >= 5 else "warm" if n10 >= 1 or n60 >= 5 else "quiet"
    return jsonify({
        "calls_10m": n10, "calls_60m": n60, "last_at": last, "heat": heat, "channels": chans,
        "recent": [_call_public(x, owner) for x in rows],
        "radio": {"on_cb": on_cb, "band": hop.get("label") or hop.get("band"), "since": hop.get("since"),
                  "hold_until": (hop.get("hold") or {}).get("until") if hop.get("hold") else None} if hop else None,
        "can_listen": bool(A._admin_ok(request) and _CB_STREAM and _HOP_URL),
    })


@bp.route("/api/live/cb/listen", methods=["POST"])
def api_cb_listen():
    if not A._admin_ok(request):
        return jsonify({"error": "unauthorized"}), 401
    if not (_HOP_URL and _HOP_SECRET):
        return jsonify({"error": "radio control not configured"}), 503
    mins = 0 if (request.get_json(silent=True) or {}).get("stop") else 15
    try:
        r = requests.post(_HOP_URL + "/hold", json={"band": "cb", "minutes": mins},
                          headers={"X-Jafo-Hop-Secret": _HOP_SECRET}, timeout=5)
        r.raise_for_status()
    except requests.RequestException as e:
        return jsonify({"error": f"couldn't reach the station: {e.__class__.__name__}"}), 502
    _hop_cache["at"] = 0
    return jsonify({"ok": True, "minutes": mins, "stream": "/api/live/cb/stream"})


@bp.route("/api/live/cb/stream")
def api_cb_stream():
    from flask import Response, stream_with_context
    if not A._admin_ok(request):
        abort(401)
    if not _CB_STREAM:
        abort(503)
    if _cb_streams[0] >= 2:                     # gunicorn has 4 threads; keep 2 for everything else
        return jsonify({"error": "already 2 listeners"}), 429
    try:
        up = requests.get(_CB_STREAM, stream=True, timeout=(5, 30))
        up.raise_for_status()
    except requests.RequestException:
        return jsonify({"error": "stream not available (is the radio on CB yet?)"}), 503

    def gen():
        _cb_streams[0] += 1
        try:
            for chunk in up.iter_content(4096):
                if chunk:
                    yield chunk
        finally:
            _cb_streams[0] -= 1
            up.close()
    resp = Response(stream_with_context(gen()), mimetype="audio/mpeg")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


# ----------------------------------------------------------------------------- radar
# Frames come from the hub's rolling cache (pi/services/radar_cache.py, jafo-radar.timer):
# DATA_DIR/radar/<region>/<YYYYmmddHHMM>.png, one per 5-min NEXRAD scan, kept 24 h.
RADAR_STEPS = {1: 5, 2: 5, 4: 10, 12: 20, 24: 30}   # loop length (h) -> minutes between frames
_RADAR_SLUG = re.compile(r"^[a-z0-9_-]{1,40}$")
_RADAR_STAMP = re.compile(r"^\d{12}$")


@bp.route("/api/live/radar")
def api_radar():
    B.need(1)
    conn = _db()
    r = _region(conn, request.args.get("region"))
    conn.close()
    slug = (r or {}).get("slug", "")
    try:
        hours = int(request.args.get("hours", "1"))
    except ValueError:
        hours = 1
    hours = hours if hours in RADAR_STEPS else 1
    d = A.DATA_DIR / "radar" / slug
    try:
        meta = json.loads((d / "meta.json").read_text())
        stamps = sorted(f.stem for f in d.glob("*.png") if _RADAR_STAMP.match(f.stem))
    except (OSError, ValueError):
        return jsonify({"ok": False, "frames": [], "error": "no radar cache"}), 200
    if not stamps:
        return jsonify({"ok": False, "frames": []})
    def ts(st):
        return int(datetime.strptime(st, "%Y%m%d%H%M").replace(tzinfo=timezone.utc).timestamp())
    latest = ts(stamps[-1])
    have = {ts(st): st for st in stamps}
    step = RADAR_STEPS[hours] * 60
    frames = []
    t = latest
    while t > latest - hours * 3600:          # walk back from the newest scan, one frame per step
        st = have.get(t) or have.get(t - 300) or have.get(t + 300)
        if st and (not frames or frames[-1]["s"] != st):
            frames.append({"s": st, "t": ts(st)})
        t -= step
    frames.reverse()
    # absolute: edges (jafo.local) proxy this JSON, and their browsers should fetch images from the hub, not the Pi
    base = os.environ.get("JAFO_PUBLIC_URL", "https://jafo.live").rstrip("/")
    for f in frames:
        f["url"] = f"{base}/api/live/radar/{slug}/{f.pop('s')}.png"
    resp = jsonify({"ok": True, "region": slug, "hours": hours, "step_min": RADAR_STEPS[hours],
                    "bounds": meta["bounds"], "latest": latest, "frames": frames,
                    "attribution": "Radar: NWS NEXRAD via Iowa Environmental Mesonet"})
    resp.headers["Cache-Control"] = "public, max-age=60"
    return resp


@bp.route("/api/live/radar/<slug>/<stamp>.png")
def api_radar_img(slug: str, stamp: str):
    from flask import send_file
    if not _RADAR_SLUG.match(slug) or not _RADAR_STAMP.match(stamp):
        abort(404)
    f = A.DATA_DIR / "radar" / slug / f"{stamp}.png"
    if not f.is_file():
        abort(404)
    resp = send_file(f, mimetype="image/png", max_age=31536000)
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


@bp.route("/api/live/weather")
def api_weather():
    conn = _db()
    r = _region(conn, request.args.get("region"))
    conn.close()
    lat, lng = r.get("default_lat"), r.get("default_lng")
    if lat is None:
        return jsonify({})
    out: dict = {}
    try:
        pt = _nws(f"https://api.weather.gov/points/{lat:.4f},{lng:.4f}", 86400)["properties"]
        fc = _nws(pt["forecast"], 1800)["properties"]["periods"][:3]
        out["forecast"] = [{"name": p["name"], "temp": p["temperature"], "short": p["shortForecast"],
                            "pop": (p.get("probabilityOfPrecipitation") or {}).get("value"),
                            "icon": p.get("icon"), "is_day": p.get("isDaytime")} for p in fc]
        out["forecast_url"] = f"https://forecast.weather.gov/MapClick.php?lat={lat}&lon={lng}"
        stations = _nws(pt["observationStations"], 86400)["features"]
        if stations:
            ob = _nws(stations[0]["id"] + "/observations/latest", 600)["properties"]

            def f(v):
                x = (ob.get(v) or {}).get("value")
                return None if x is None else round(x * 9 / 5 + 32)
            wind = (ob.get("windSpeed") or {}).get("value")
            out["now"] = {"temp": f("temperature"), "feels": f("heatIndex") or f("windChill") or f("temperature"),
                          "text": ob.get("textDescription"), "humidity": round((ob.get("relativeHumidity") or {}).get("value") or 0),
                          "wind_mph": None if wind is None else round(wind * 0.621371),
                          "wind_dir": _compass((ob.get("windDirection") or {}).get("value"))}
    except Exception as e:
        out["error"] = str(e)[:120]
    try:
        al = _nws(f"https://api.weather.gov/alerts/active?point={lat:.4f},{lng:.4f}", 300)
        out["alerts"] = [{"event": a["properties"]["event"], "headline": a["properties"]["headline"],
                          "severity": a["properties"]["severity"], "ends": a["properties"].get("ends"),
                          "geometry": a.get("geometry")} for a in al.get("features", [])]
    except Exception:
        out["alerts"] = []
    return jsonify(out)


def _compass(deg):
    if deg is None:
        return None
    return ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"][
        int((deg % 360) / 22.5 + 0.5) % 16]
