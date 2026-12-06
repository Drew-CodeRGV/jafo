"""
jafo — Operator console (hub only): /ops

The unlocked view of everything the hub has: raw (unredacted) transcripts with full-text
search, complete incidents (people, vehicles, every call, unit timeline), unit histories and
aircraft ACARS messages, plus CSV export. Built for the station owner to demo to agencies.

Access: OWNER ONLY. The viewer must be signed in to /admin with Google as one of the
JAFO_ADMIN_EMAILS owners. Other admins (admin_users) and the shared admin token are refused.
Every request is logged (who, what, query) to the jafo-web journal. Pages and API responses
are no-store and noindex.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import sqlite3
import time

from flask import Blueprint, Response, abort, jsonify, redirect, render_template, request

import app as A
import fleet_admin as F

bp = Blueprint("ops", __name__)
log = logging.getLogger("jafo.ops")
MAX_ROWS = 200
_cache: dict[str, tuple[float, object]] = {}


def _cached(key: str, ttl: int, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


# ----------------------------------------------------------------------------- access
def _owner_email() -> str:
    who = (F._who() or "").lower()
    return who if who and who != "token" and who in F.OWNERS else ""


@bp.before_request
def _gate():
    who = _owner_email()
    if not who:
        if request.path.startswith("/api/"):
            abort(403)
        # signed in to /admin some other way (token, older session): go straight to Google as the owner
        if A._admin_ok(request):
            return redirect("/admin/auth/google?next=/ops")
        return redirect("/admin/login?next=/ops")
    log.warning("ops access %s %s %s", who, request.path,
                json.dumps({k: v for k, v in request.args.items()})[:300])
    return None


@bp.after_request
def _headers(resp):
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


def _db():
    return A.get_db()


def _jl(s):
    try:
        return json.loads(s) if s else []
    except Exception:
        return []


def _ts(name: str, end: bool = False):
    """?from= / ?to= as epoch seconds, or YYYY-MM-DD / YYYY-MM-DDTHH:MM (UTC offset from tz param)."""
    v = (request.args.get(name) or "").strip()
    if not v:
        return None
    if v.isdigit():
        return int(v)
    try:
        import datetime as dt
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(request.args.get("tz") or "America/Chicago")
        if len(v) == 10:
            d = dt.datetime.strptime(v, "%Y-%m-%d").replace(tzinfo=tz)
            if end:
                d += dt.timedelta(days=1)
        else:
            d = dt.datetime.fromisoformat(v).replace(tzinfo=tz)
        return int(d.timestamp())
    except Exception:
        return None


def _fts_query(q: str) -> str:
    """Pass FTS5 syntax through when it parses; otherwise quote each word."""
    q = q.strip()
    if re.search(r'["*()]|\b(AND|OR|NOT|NEAR)\b', q):
        return q
    words = re.findall(r"[\w'-]+", q)
    return " ".join(f'"{w}"' for w in words)


def _audio(row):
    if not row["opus_path"] or row["audio_deleted"]:
        return None
    return f"/audio/{row['opus_path']}"


def _call(row, hl=None) -> dict:
    return {
        "id": row["id"], "at": row["start_time"], "dur": row["duration_sec"],
        "talkgroup": row["talkgroup"], "channel": row["talkgroup_tag"] or f"TG {row['talkgroup']}",
        "transcript": row["transcript"], "hl": hl, "line": row["call_line"],
        "service": row["call_service"], "kind": row["call_kind"], "type": row["incident_type"],
        "codes": _jl(row["codes_json"]), "redacted_publicly": _jl(row["redact_json"]),
        "radio_srcs": row["radio_srcs"], "audio": _audio(row),
        "incident_id": row["incident_id"],
        "incident": {"id": row["incident_id"], "title": row["inc_title"], "kind": row["inc_kind"]}
        if row["incident_id"] else None,
    }


CALL_SQL = """SELECT c.id, c.start_time, c.duration_sec, c.talkgroup, c.talkgroup_tag, c.transcript, c.call_line,
                     c.call_service, c.call_kind, c.incident_type, c.codes_json, c.redact_json, c.radio_srcs,
                     c.opus_path, c.audio_deleted, c.incident_id, i.title inc_title, i.kind inc_kind {extra}
              FROM {src} LEFT JOIN incidents i ON i.id = c.incident_id"""


def _search_calls(conn, limit: int):
    q = (request.args.get("q") or "").strip()
    where, args = ["c.transcript IS NOT NULL", "c.transcript != ''"], []
    f, t = _ts("from"), _ts("to", end=True)
    if f:
        where.append("c.start_time >= ?"); args.append(f)
    if t:
        where.append("c.start_time < ?"); args.append(t)
    before = request.args.get("before", type=int)
    if before:
        where.append("c.start_time < ?"); args.append(before)
    tgs = [int(x) for x in (request.args.get("tg") or "").split(",") if x.strip().isdigit()]
    if tgs:
        where.append(f"c.talkgroup IN ({','.join('?' * len(tgs))})"); args += tgs
    if request.args.get("service"):
        where.append("c.call_service = ?"); args.append(request.args["service"])
    if request.args.get("linked") == "1":
        where.append("c.incident_id IS NOT NULL")
    if request.args.get("audio") == "1":
        where.append("c.opus_path IS NOT NULL AND COALESCE(c.audio_deleted,0) = 0")
    if q:
        sql = CALL_SQL.format(extra=", highlight(calls_fts, 0, '⟪', '⟫') hl",
                              src="calls_fts JOIN calls c ON c.id = calls_fts.rowid")
        sql += " WHERE calls_fts MATCH ? AND " + " AND ".join(where) + " ORDER BY c.start_time DESC LIMIT ?"
        try:
            rows = conn.execute(sql, [_fts_query(q)] + args + [limit]).fetchall()
        except sqlite3.OperationalError:
            words = re.findall(r"[\w'-]+", q)
            rows = conn.execute(sql, [" ".join(f'"{w}"' for w in words) or '""'] + args + [limit]).fetchall()
        return [_call(r, r["hl"]) for r in rows]
    sql = CALL_SQL.format(extra="", src="calls c") + " WHERE " + " AND ".join(where) \
        + " ORDER BY c.start_time DESC LIMIT ?"
    return [_call(r) for r in conn.execute(sql, args + [limit]).fetchall()]


# ----------------------------------------------------------------------------- page
@bp.route("/ops")
def ops_page():
    return render_template("ops.html", who=_owner_email(), tz=os.environ.get("JAFO_TZ", "America/Chicago"))


# ----------------------------------------------------------------------------- calls
@bp.route("/api/ops/calls")
def api_calls():
    limit = min(request.args.get("limit", type=int) or 100, MAX_ROWS)
    conn = _db()
    try:
        items = _search_calls(conn, limit)
    finally:
        conn.close()
    return jsonify({"items": items, "more": len(items) == limit})


@bp.route("/api/ops/calls.csv")
def api_calls_csv():
    conn = _db()
    try:
        items = _search_calls(conn, 5000)
    finally:
        conn.close()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["call_id", "time_utc", "duration_s", "talkgroup", "channel", "transcript", "incident_id",
                "incident_title", "service", "audio_url"])
    base = (os.environ.get("JAFO_PUBLIC_URL") or "").rstrip("/")
    for c in items:
        w.writerow([c["id"], time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(c["at"])), c["dur"], c["talkgroup"],
                    c["channel"], c["transcript"], c["incident_id"] or "",
                    (c["incident"] or {}).get("title") or "", c["service"] or "",
                    (base + c["audio"]) if c["audio"] else ""])
    name = "jafo-calls-" + time.strftime("%Y%m%d-%H%M") + ".csv"
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@bp.route("/api/ops/channels")
def api_channels():
    return jsonify(_cached("channels", 900, _channels))


def _channels():
    conn = _db()
    rows = conn.execute("""SELECT talkgroup, MAX(talkgroup_tag) tag, COUNT(*) n, MAX(start_time) last
                           FROM calls WHERE start_time >= ? GROUP BY talkgroup ORDER BY n DESC""",
                        (int(time.time()) - 30 * 86400,)).fetchall()
    conn.close()
    return [{"talkgroup": r["talkgroup"], "name": r["tag"] or f"TG {r['talkgroup']}",
             "calls_30d": r["n"], "last": r["last"]} for r in rows]


# ----------------------------------------------------------------------------- incidents
def _incident(r) -> dict:
    return {
        "id": r["id"], "title": r["title"], "kind": r["kind"], "service": r["service"], "type": r["type"],
        "summary": r["summary"], "severity": r["severity"], "status": r["status"],
        "location": r["location_text"], "street": r["street"], "cross_street": r["cross_street"],
        "city": r["city"], "lat": r["lat"], "lng": r["lng"], "precision": r["geo_precision"],
        "people": _jl(r["people_json"]), "vehicles": _jl(r["vehicles_json"]),
        "first_at": r["first_call_at"], "last_at": r["last_call_at"], "calls": r["call_count"],
        "closed_at": r["closed_at"], "sensitive": bool(r["sensitive"]), "notable": r["notable"],
        "talkgroups": r["talkgroups"],
    }


@bp.route("/api/ops/incidents")
def api_incidents():
    q = (request.args.get("q") or "").strip()
    limit = min(request.args.get("limit", type=int) or 100, MAX_ROWS)
    where, args = ["1=1"], []
    f, t = _ts("from"), _ts("to", end=True)
    if f:
        where.append("last_call_at >= ?"); args.append(f)
    if t:
        where.append("first_call_at < ?"); args.append(t)
    if request.args.get("kind"):
        where.append("kind = ?"); args.append(request.args["kind"])
    if request.args.get("severity"):
        where.append("severity = ?"); args.append(request.args["severity"])
    before = request.args.get("before", type=int)
    if before:
        where.append("last_call_at < ?"); args.append(before)
    if q:
        # words must all appear somewhere in the incident or in one of its calls' raw transcripts
        for w in re.findall(r"[\w'-]+", q)[:8]:
            like = f"%{w}%"
            where.append("""(title LIKE ? OR summary LIKE ? OR location_text LIKE ? OR street LIKE ? OR city LIKE ?
                             OR people_json LIKE ? OR vehicles_json LIKE ? OR type LIKE ?
                             OR id IN (SELECT incident_id FROM calls WHERE incident_id IS NOT NULL
                                       AND id IN (SELECT rowid FROM calls_fts WHERE calls_fts MATCH ?)))""")
            args += [like] * 8 + [f'"{w}"']
    conn = _db()
    rows = conn.execute(f"SELECT * FROM incidents WHERE {' AND '.join(where)} ORDER BY last_call_at DESC LIMIT ?",
                        args + [limit]).fetchall()
    conn.close()
    return jsonify({"items": [_incident(r) for r in rows], "more": len(rows) == limit})


@bp.route("/api/ops/incidents/<int:iid>")
def api_incident(iid: int):
    conn = _db()
    r = conn.execute("SELECT * FROM incidents WHERE id = ?", (iid,)).fetchone()
    if not r:
        conn.close()
        abort(404)
    d = _incident(r)
    calls = conn.execute(CALL_SQL.format(extra="", src="calls c")
                         + " WHERE c.incident_id = ? ORDER BY c.start_time", (iid,)).fetchall()
    d["timeline"] = [_call(c) for c in calls]
    d["units"] = [dict(u) for u in conn.execute(
        """SELECT u.id, u.callsign, u.service, u.role, e.status, e.at, e.location_text, e.call_id
           FROM unit_events e JOIN units u ON u.id = e.unit_id WHERE e.incident_id = ? ORDER BY e.at""", (iid,))]
    conn.close()
    return d


# ----------------------------------------------------------------------------- units
@bp.route("/api/ops/units")
def api_units():
    q = (request.args.get("q") or "").strip()
    conn = _db()
    if q:
        rows = conn.execute("""SELECT * FROM units WHERE callsign LIKE ? OR callsign_key LIKE ? OR role LIKE ?
                               ORDER BY last_heard DESC LIMIT 200""", (f"%{q}%",) * 3).fetchall()
    else:
        rows = conn.execute("SELECT * FROM units ORDER BY last_heard DESC LIMIT 200").fetchall()
    conn.close()
    return jsonify({"items": [dict(r) for r in rows]})


@bp.route("/api/ops/units/<int:uid>")
def api_unit(uid: int):
    conn = _db()
    u = conn.execute("SELECT * FROM units WHERE id = ?", (uid,)).fetchone()
    if not u:
        conn.close()
        abort(404)
    ev = conn.execute("""SELECT e.status, e.at, e.location_text, e.call_id, e.incident_id, i.title, i.kind
                         FROM unit_events e LEFT JOIN incidents i ON i.id = e.incident_id
                         WHERE e.unit_id = ? ORDER BY e.at DESC LIMIT 300""", (uid,)).fetchall()
    conn.close()
    return jsonify({"unit": dict(u), "events": [dict(e) for e in ev]})


# ----------------------------------------------------------------------------- aircraft messages
@bp.route("/api/ops/acars")
def api_acars():
    q = (request.args.get("q") or "").strip()
    where, args = ["1=1"], []
    f, t = _ts("from"), _ts("to", end=True)
    if f:
        where.append("received_at >= ?"); args.append(f)
    if t:
        where.append("received_at < ?"); args.append(t)
    for w in re.findall(r"[\w'-]+", q)[:6]:
        where.append("(text LIKE ? OR tail LIKE ? OR flight LIKE ? OR label LIKE ?)"); args += [f"%{w}%"] * 4
    conn = _db()
    rows = conn.execute(f"""SELECT id, received_at, freq_mhz, mode, tail, flight, label, msg_no, text
                            FROM acars_messages WHERE {' AND '.join(where)} ORDER BY received_at DESC LIMIT 200""",
                        args).fetchall()
    conn.close()
    return jsonify({"items": [dict(r) for r in rows]})


# ----------------------------------------------------------------------------- overview
@bp.route("/api/ops/stats")
def api_stats():
    return jsonify(_cached("stats", 600, _stats))


def _stats():
    conn = _db()
    now = int(time.time())
    one = lambda sql, *a: conn.execute(sql, a).fetchone()[0]  # noqa: E731
    d = {
        "calls_total": one("SELECT COUNT(*) FROM calls"),
        "calls_24h": one("SELECT COUNT(*) FROM calls WHERE start_time >= ?", now - 86400),
        "transcribed_total": one("SELECT COUNT(*) FROM calls WHERE transcript IS NOT NULL AND transcript != ''"),
        "first_call": one("SELECT MIN(start_time) FROM calls"),
        "incidents_total": one("SELECT COUNT(*) FROM incidents"),
        "units_total": one("SELECT COUNT(*) FROM units"),
        "acars_total": one("SELECT COUNT(*) FROM acars_messages"),
        "audio_kept": one("SELECT COUNT(*) FROM calls WHERE opus_path IS NOT NULL AND COALESCE(audio_deleted,0)=0"),
    }
    conn.close()
    return d
