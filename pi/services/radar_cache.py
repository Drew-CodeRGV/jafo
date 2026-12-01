#!/usr/bin/env python3
"""Rolling 24 h weather-radar cache for the hub (jafo.live). Hub only — never run on a Pi.

Every 5 minutes (jafo-radar.timer) this fetches one PNG per region per NEXRAD composite
scan from the Iowa Environmental Mesonet's time-enabled WMS (NWS NEXRAD base reflectivity,
n0q, 5-minute archive), cropped to a fixed web-mercator box around the region, and keeps the
last 24 hours on disk:

    DATA_DIR/radar/<region>/<YYYYmmddHHMM>.png      one frame per 5-min scan (UTC)
    DATA_DIR/radar/<region>/meta.json               {"bounds": [[s, w], [n, e]], "size": 1024}

The web app (/api/live/radar) samples these frames for 1/2/4/12/24 h loops, and every map
(Console, full map, Briefing, walls) draws them as image overlays, so viewers never hit IEM.

Backfills missing frames (oldest first, capped per run) and prunes anything past 24 h.
Usage:  radar_cache.py [--once] [--max N] [--region SLUG]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

DATA_DIR = Path(os.environ.get("JAFO_DATA_DIR", "/home/pi/jafo-data"))
DB = Path(os.environ.get("JAFO_DB", DATA_DIR / "jafo.db"))
OUT = DATA_DIR / "radar"
KEEP_H = float(os.environ.get("JAFO_RADAR_HOURS", "24"))
HALF_M = float(os.environ.get("JAFO_RADAR_HALF_M", "450000"))   # half-width of the box, mercator metres (~400 km)
SIZE = 1024
IEM = "https://mesonet.agron.iastate.edu"
WMS = IEM + "/cgi-bin/wms/nexrad/n0q-t.cgi"
LATEST = IEM + "/data/gis/images/4326/USCOMP/n0q_0.json"
UA = {"User-Agent": "jafo-radar-cache/1.0 (+https://jafo.live)"}
R = 6378137.0


def merc(lat: float, lng: float) -> tuple[float, float]:
    return R * math.radians(lng), R * math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))


def unmerc(x: float, y: float) -> tuple[float, float]:
    return math.degrees(2 * math.atan(math.exp(y / R)) - math.pi / 2), math.degrees(x / R)


def regions(only: str | None) -> list[dict]:
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT slug, default_lat, default_lng, bbox_north, bbox_south, bbox_east, bbox_west FROM regions").fetchall()
    con.close()
    out = []
    for r in rows:
        if only and r["slug"] != only:
            continue
        lat, lng = r["default_lat"], r["default_lng"]
        if r["bbox_north"] is not None and r["bbox_south"] is not None:
            lat, lng = (r["bbox_north"] + r["bbox_south"]) / 2, (r["bbox_east"] + r["bbox_west"]) / 2
        if lat is None or lng is None:
            continue
        cx, cy = merc(lat, lng)
        box = (cx - HALF_M, cy - HALF_M, cx + HALF_M, cy + HALF_M)
        s, w = unmerc(box[0], box[1])
        n, e = unmerc(box[2], box[3])
        out.append({"slug": r["slug"], "box": box, "bounds": [[round(s, 5), round(w, 5)], [round(n, 5), round(e, 5)]]})
    return out


def latest_scan(sess: requests.Session) -> datetime:
    try:
        v = sess.get(LATEST, timeout=15).json()["meta"]["valid"]
        return datetime.strptime(v, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:
        now = datetime.now(timezone.utc) - timedelta(minutes=8)
        return now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)


def fetch(sess: requests.Session, box, t: datetime) -> bytes | None:
    params = {"SERVICE": "WMS", "REQUEST": "GetMap", "VERSION": "1.1.1", "LAYERS": "nexrad-n0q-wmst", "STYLES": "",
              "FORMAT": "image/png", "TRANSPARENT": "true", "SRS": "EPSG:3857",
              "BBOX": ",".join(f"{v:.0f}" for v in box), "WIDTH": SIZE, "HEIGHT": SIZE,
              "TIME": t.strftime("%Y-%m-%dT%H:%M:00Z")}
    try:
        r = sess.get(WMS, params=params, timeout=40)
    except requests.RequestException as e:
        print(f"  fetch {t:%H:%M} failed: {e}", file=sys.stderr)
        return None
    if r.status_code != 200 or not r.content.startswith(b"\x89PNG"):
        print(f"  fetch {t:%H:%M} -> {r.status_code} {r.headers.get('content-type')}", file=sys.stderr)
        return None
    return r.content


def run(max_fetch: int, only: str | None) -> int:
    sess = requests.Session()
    sess.headers.update(UA)
    last = latest_scan(sess)
    oldest = last - timedelta(hours=KEEP_H)
    got = 0
    for reg in regions(only):
        d = OUT / reg["slug"]
        d.mkdir(parents=True, exist_ok=True)
        meta = {"bounds": reg["bounds"], "size": SIZE, "source": "NWS NEXRAD n0q via IEM"}
        (d / "meta.json.tmp").write_text(json.dumps(meta))
        os.replace(d / "meta.json.tmp", d / "meta.json")
        # prune
        cutoff = (oldest - timedelta(minutes=10)).strftime("%Y%m%d%H%M")
        for f in d.glob("*.png"):
            if f.stem < cutoff:
                f.unlink(missing_ok=True)
        # newest first so the live end is always fresh, then backfill
        want, t = [], last
        while t >= oldest:
            want.append(t)
            t -= timedelta(minutes=5)
        for t in want:
            f = d / f"{t:%Y%m%d%H%M}.png"
            if f.exists():
                continue
            if got >= max_fetch:
                break
            png = fetch(sess, reg["box"], t)
            got += 1
            if png:
                tmp = f.with_suffix(".tmp")
                tmp.write_bytes(png)
                os.replace(tmp, f)
            time.sleep(0.25)
        n = len(list(d.glob("*.png")))
        print(f"{reg['slug']}: {n} frames, latest {last:%Y-%m-%d %H:%MZ}")
    return got


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max", type=int, default=int(os.environ.get("JAFO_RADAR_MAX_FETCH", "400")))
    ap.add_argument("--region")
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    n = run(a.max, a.region)
    print(f"fetched {n}")


if __name__ == "__main__":
    main()
