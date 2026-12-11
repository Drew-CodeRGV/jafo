"""
jafo.live front page (hub only): what JAFO is, a map of the regions it covers, pick yours.

/api/live/regions is the same data as JSON. app.index() renders it on the hub (JAFO_LANDING=home, the default; JAFO_LANDING=live restores the
old redirect to the busiest region). Region links go to <slug>.jafo.live when regionhost is on.
Screenshots live in static/landing/*.webp (made from the live site with sensitive calls softened).
"""
from __future__ import annotations

import math
import time

from flask import jsonify, render_template, request

import app as A
import regionhost as RH
from newsworthy import news_score


def _client_ip() -> str:
    return request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()


def _km(a_lat, a_lng, b_lat, b_lng) -> float:
    p = math.pi / 180
    h = (math.sin((b_lat - a_lat) * p / 2) ** 2 +
         math.cos(a_lat * p) * math.cos(b_lat * p) * math.sin((b_lng - a_lng) * p / 2) ** 2)
    return 12742 * math.asin(math.sqrt(h))


def regions_live() -> list[dict]:
    """Every region with its live numbers and top story right now."""
    now = int(time.time())
    conn = A.get_db()
    try:
        regions = [dict(r) for r in conn.execute("SELECT * FROM regions ORDER BY id")]
        seen = {r[0]: r[1] for r in conn.execute(
            "SELECT region_id, MAX(last_seen_at) FROM nodes WHERE status = 'active' GROUP BY region_id")}
        calls = {r[0]: r[1] for r in conn.execute(
            "SELECT n.region_id, COUNT(*) FROM calls c JOIN nodes n ON n.id = c.node_id "
            "WHERE c.start_time > ? GROUP BY 1", (now - 3600,))}
        inc = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT region_id, COUNT(*), SUM(last_call_at > ?) FROM incidents WHERE last_call_at > ? GROUP BY 1",
            (now - 1800, now - 86400))}
        out = []
        for r in regions:
            rows = [dict(x) for x in conn.execute(
                "SELECT id, kind, type, title, summary, severity, city, sensitive, call_count AS calls, last_call_at "
                "FROM incidents WHERE region_id = ? AND last_call_at > ? AND COALESCE(sensitive, 0) = 0 "
                "ORDER BY last_call_at DESC LIMIT 200", (r["id"], now - 3 * 3600))]
            sev = {"critical": 3, "high": 2, "medium": 1}
            best = max(rows, key=lambda it: (news_score(it)[0], sev.get(it["severity"], 0), it["last_call_at"]),
                       default=None)
            # unit counts aren't loaded here, so allow one point under the social/newsroom bar
            top = best if best and news_score(best)[0] >= 2 else None
            last = seen.get(r["id"]) or 0
            lat, lng = r.get("default_lat"), r.get("default_lng")
            out.append({
                "slug": r["slug"], "name": r["name"], "lat": lat, "lng": lng,
                "bbox": [r["bbox_south"], r["bbox_west"], r["bbox_north"], r["bbox_east"]]
                if r.get("bbox_north") is not None else None,
                "url": RH.region_url(r["slug"]),
                "host": f"{r['slug']}.{RH.DOMAIN}" if RH.DOMAIN else f"jafo.live/live/{r['slug']}",
                "live": bool(last and now - last < 900),
                "last_seen": last or None,
                "calls_hour": calls.get(r["id"], 0),
                "incidents_day": (inc.get(r["id"]) or (0, 0))[0],
                "active": (inc.get(r["id"]) or (0, 0))[1] or 0,
                "top": {"id": top["id"], "title": top["title"], "city": top["city"]} if top else None,
            })
        return out
    finally:
        conn.close()


def _near(regions: list[dict]) -> tuple[str | None, str | None]:
    """(slug of the closest region within ~350 km, the visitor's city) from GeoIP."""
    try:
        import geoip
        g = geoip.lookup(_client_ip())
    except Exception:
        g = None
    if not g:
        return None, None
    best = min((r for r in regions if r["lat"] is not None),
               key=lambda r: _km(g["lat"], g["lng"], r["lat"], r["lng"]), default=None)
    if best and _km(g["lat"], g["lng"], best["lat"], best["lng"]) < 350:
        return best["slug"], g["name"]
    return None, g["name"]


def page():
    regions = regions_live()
    near, city = _near(regions)
    try:
        import billing
        me = billing.me()
    except Exception:
        me = {"signed_in": False, "mode": "open"}
    first = next((r for r in regions if r["slug"] == near), None) or \
        max(regions, key=lambda r: (r["live"], r["calls_hour"]), default=None)
    resp = A.app.make_response(render_template(
        "home.html", regions=regions, near=near, city=city, me=me,
        about_url=RH.region_url(first["slug"], "/about") if first else "/",
        build_url=RH.region_url(first["slug"], "/build") if first else "/",
        primary=first))
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@A.app.route("/api/live/regions")
def home_regions():
    resp = jsonify(regions=regions_live(), now=int(time.time()))
    resp.headers["Cache-Control"] = "public, max-age=30"
    return resp
