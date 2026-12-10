#!/usr/bin/env python3
"""jafo — post the top story of the last few hours to Instagram (hub only).

Run by jafo-social.timer every 3 hours. For each region in JAFO_SOCIAL_REGIONS:
  1. list incidents heard in the last JAFO_SOCIAL_WINDOW (3h) from the local web app,
  2. score them with the same "is this news?" rules as the Newsroom wall
     (static/newsworthy.js, ported below; keep the two in sync),
  3. take the best one that is news, not sensitive and never posted before,
  4. render its share card video (sharecard.py, up to 60 s of captioned radio traffic),
  5. publish it as an Instagram Reel through the Graph API (Meta pulls the mp4 from
     JAFO_PUBLIC_URL/api/live/incidents/<id>/card.mp4).
Nothing newsworthy in the window -> nothing is posted (routine calls are never posted).

Env: JAFO_IG_USER_ID / JAFO_IG_ACCESS_TOKEN / JAFO_IG_GRAPH_VERSION (/var/jafo/.env.instagram),
JAFO_SOCIAL_REGIONS (rgv), JAFO_SOCIAL_WINDOW (3h), JAFO_SOCIAL_MIN_SCORE (3),
JAFO_SOCIAL_DRY_RUN=1 (pick + render, don't publish). State: DATA_DIR/social/posted.json.
Usage: social_post.py [--dry-run] [--region rgv] [--window 3h] [--at <unix ts>]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DATA_DIR = Path(os.environ.get("JAFO_DATA_DIR", "/var/jafo"))
STATE = DATA_DIR / "social" / "posted.json"
LOCAL = os.environ.get("JAFO_SOCIAL_LOCAL_URL", "http://127.0.0.1:8080").rstrip("/")
PUBLIC = os.environ.get("JAFO_PUBLIC_URL", "https://jafo.live").rstrip("/")
IG_USER = (os.environ.get("JAFO_SOCIAL_IG_USER_ID") or os.environ.get("JAFO_IG_USER_ID", "")).strip()
IG_TOKEN = os.environ.get("JAFO_IG_ACCESS_TOKEN", "").strip()
IG_GRAPH = os.environ.get("JAFO_IG_GRAPH_VERSION", "v21.0").strip()
MIN_SCORE = int(os.environ.get("JAFO_SOCIAL_MIN_SCORE", "3"))
UA = "jafo-social/1"
# finished Reels go where nginx serves /m/ (the otter output dir, reaped after 12 h)
REEL_DIR = Path(os.environ.get("JAFO_SOCIAL_REEL_DIR", "/var/jafo/otter/output"))
REEL_BASE = os.environ.get("JAFO_IG_PUBLIC_BASE", f"{PUBLIC}/m").rstrip("/")
VOICE = os.environ.get("JAFO_SOCIAL_VOICE", "eleven")   # eleven | piper (stand-in, dry runs only)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import social_voice as V  # noqa: E402

# ---- newsworthy.js, ported -------------------------------------------------------------
_BIG = re.compile(r"\b(" + "|".join([
    r"shoot\w*", r"shots? fired", "gunfire", r"gunshots?", "gsw", r"stab\w*", "homicide", r"murder\w*",
    r"body (?:found|located)", "dead body", r"fatal\w*", "deceased", "killed", r"kidnap\w*", r"abduct\w*",
    "amber alert", "hostage", r"barricad\w*", "swat", "standoff", "manhunt", "armed",
    "robbery", r"carjack\w*", "bank", "pursuit", "chase", "evading", r"eject\w*", "pedestrian", "struck by", "hit by",
    "explosion", "exploded", "bomb", "hazmat", "haz-mat", "gas leak", "fuel spill", r"evacuat\w*",
    "structure fire", "house fire", "residential fire", "building fire", "commercial fire", "apartment fire",
    "business fire", "fully involved", "working fire", "flames showing", "heavy smoke", "second alarm",
    "2nd alarm", "third alarm", r"multiple alarms?", "mutual aid", "brush fire", "grass fire", "wildfire",
    "rollover", "roll-over", "rolled over", r"entrap\w*", "pinned", r"extricat\w*", "head-on",
    "multi-vehicle", "multiple vehicles", "pile-?up", "18-wheeler", "tractor[- ]trailer", r"semi(?:-truck)?",
    "school bus", "train", "railroad", r"derail\w*", "plane", "aircraft", r"drown\w*", "water rescue",
    r"missing (?:child|juvenile|person|elderly)", r"flood\w*", r"road (?:is )?closed", r"lanes? (?:are )?(?:closed|blocked)",
    "shut down", "officer down", "officer injured", "officer needs assistance", "mass casualty", "mci",
    "multiple patients", "multiple victims", r"multiple injur\w*", "life ?flight", "air ?ambulance",
    "air ?evac", "careflight", "medevac", "helicopter", "trauma",
]) + r")\b", re.I)
_MED_STRONG = [r"shoot\w*", r"shots? fired", r"gunshots?", "gsw", r"stab\w*", "homicide", r"drown\w*",
               "water rescue", "mass casualty", "mci", "multiple patients", "multiple victims", r"multiple injur\w*",
               "explosion", "hazmat", r"electrocut\w*", "overdoses"]
_MED_SUMMARY = re.compile(r"\b(" + "|".join(_MED_STRONG) + r")\b", re.I)
_MED_TITLE = re.compile(r"\b(" + "|".join(_MED_STRONG + [r"assault\w*", r"fatal\w*", "rollover", r"entrap\w*",
                        r"extricat\w*", "house fire", "structure fire", "collision", "crash", "fell from",
                        "construction"]) + r")\b", re.I)
_NOTHING = re.compile(r"\b(no fire|false|unfounded|nothing (?:found|showing)|cancel+ed|no smoke|alarm only|accidental)\b", re.I)
_ROUTINE = re.compile(r"\b(alarm|false alarm|smoke detector|co detector|dumpster|trash|controlled burn|burn ban|cooking|stove|odor investigation|traffic stop|disabled vehicle|stalled|lift assist|welfare|noise|parking|flag down|citizen assist|utility|locate|animal|loose (?:dog|livestock|cattle)|minor|no injur\w*|non-injury|fender|private property)\b", re.I)
_SEV = {"critical": 3, "high": 2, "medium": 1, "low": -1}
_KIND = {"violence": 1, "fire": 1, "traffic": 0, "property": 0, "suspicious": -1, "medical": 0, "other": -1}


def news_score(it: dict) -> tuple[int, bool, str]:
    title_type = " ".join(str(it.get(k) or "") for k in ("title", "type"))
    text = " · ".join(str(it.get(k)) for k in ("title", "type", "summary") if it.get(k))
    units = sum(int(v or 0) for v in (it.get("units") or {}).values() if str(v or 0).isdigit())
    calls = int(it.get("calls") or 0)
    big = _BIG.search(text)
    if it.get("kind") == "medical":
        m = _MED_TITLE.search(title_type) or _MED_SUMMARY.search(it.get("summary") or "")
        return (4, True, m.group(0)) if m else (0, False, "medical")
    if it.get("softened") or it.get("sensitive"):
        return 0, False, "sensitive"
    if _NOTHING.search(title_type):
        return 0, False, "nothing"
    if _ROUTINE.search(" ".join(str(it.get(k) or "") for k in ("type", "title"))) and not big:
        return 0, False, "routine"
    s = _SEV.get(it.get("severity"), 0) + _KIND.get(it.get("kind"), -1)
    if big:
        s += 2
    if units >= 5:
        s += 1
    if units >= 10:
        s += 1
    if calls >= 25:
        s += 1
    return s, s >= MIN_SCORE, big.group(0) if big else f"{it.get('severity') or '?'}/{units}u/{calls}c"


# ---- helpers ---------------------------------------------------------------------------
def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def get_json(url: str, timeout: int = 60) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {"posted": {}}


def save_state(st: dict):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    tmp.replace(STATE)


def graph(method: str, path: str, params: dict, timeout: int = 60) -> dict:
    url = f"https://graph.facebook.com/{IG_GRAPH}/{path}"
    data = None
    if method == "GET":
        url += "?" + urllib.parse.urlencode(params)
    else:
        data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Authorization": f"Bearer {IG_TOKEN}", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"Graph {e.code} on {path}: {body}") from None


def publish_reel(video_url: str, caption: str) -> str:
    c = graph("POST", f"{IG_USER}/media", {"media_type": "REELS", "video_url": video_url,
                                            "caption": caption, "share_to_feed": "true"})
    cid = c.get("id")
    if not cid:
        raise RuntimeError(f"no container id: {c}")
    for _ in range(60):                      # up to ~5 min for Meta to fetch + transcode
        time.sleep(5)
        st = graph("GET", cid, {"fields": "status_code,status"}, timeout=30)
        code = st.get("status_code")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"container {cid} {code}: {st.get('status')}")
    else:
        raise RuntimeError(f"container {cid} never finished")
    p = graph("POST", f"{IG_USER}/media_publish", {"creation_id": cid})
    mid = p.get("id") or ""
    try:
        link = graph("GET", mid, {"fields": "permalink"}, timeout=30).get("permalink", "")
    except Exception:
        link = ""
    return f"{mid} {link}".strip()


def fetch(url: str, dest: Path, timeout: int = 300) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        tmp = dest.with_suffix(dest.suffix + ".part")
        tmp.write_bytes(r.read())
        tmp.replace(dest)


def region_name(slug: str) -> str:
    try:
        import sqlite3
        c = sqlite3.connect(f"file:{DATA_DIR / 'jafo.db'}?mode=ro", uri=True, timeout=10)
        row = c.execute("SELECT name FROM regions WHERE slug = ?", (slug,)).fetchone()
        return row[0] if row else slug.upper()
    except Exception:
        return slug.upper()


def caption_for(info: dict) -> str:
    cap = (info.get("caption") or "").strip()
    cap = cap.replace("Hear the radio traffic:", "Hear the radio traffic (link in bio):")
    return cap[:2100]


# ---- main ------------------------------------------------------------------------------
def run_region(region: str, window: str, dry: bool, at: int | None, st: dict) -> None:
    q = {"region": region, "window": window, "limit": 300}
    if at:
        q = {"region": region, "at": at, "limit": 300}
    items = get_json(f"{LOCAL}/api/live/incidents?" + urllib.parse.urlencode(q)).get("items", [])
    posted = st.setdefault("posted", {})
    ranked = []
    for it in items:
        s, news, why = news_score(it)
        if news and str(it["id"]) not in posted:
            ranked.append((s, int(it.get("calls") or 0), it, why))
    ranked.sort(key=lambda r: (r[0], r[1]), reverse=True)
    log(f"[{region}] {len(items)} incidents in {window}, {len(ranked)} newsworthy and unposted")
    for s, _, it, why in ranked[:5]:
        info = get_json(f"{LOCAL}/api/live/incidents/{it['id']}/share.json")
        if info.get("sensitive"):
            log(f"[{region}] skip #{it['id']} (sensitive)")
            continue
        log(f"[{region}] top story #{it['id']} score {s} ({why}): {it.get('title')!r}, "
            f"{info.get('clips', 0)} clips / {info.get('audio_sec', 0)} s audio")
        if not info.get("video"):
            log(f"[{region}] #{it['id']} has no radio audio; trying the next one")
            continue
        # render (or reuse) the card video locally, then put Drew's spoken lead-in in front of it
        t0 = time.time()
        work = DATA_DIR / "social" / "work"
        work.mkdir(parents=True, exist_ok=True)
        card_mp4, card_png = work / f"{it['id']}.card.mp4", work / f"{it['id']}.card.png"
        fetch(info["mp4"].replace(PUBLIC, LOCAL, 1), card_mp4)
        fetch(info["png"].replace(PUBLIC, LOCAL, 1), card_png)
        log(f"[{region}] card video ready: {card_mp4.stat().st_size // 1024} KB in {time.time() - t0:.0f} s")
        video_url, script = info["mp4"], None
        if V.have_voice() or VOICE == "piper":
            try:
                t0 = time.time()
                name = f"jafo-reel-{it['id']}-{int(time.time())}.mp4"
                reel = REEL_DIR / name
                recent = [v.get("script", {}).get("hook_style") for v in sorted(
                    posted.values(), key=lambda v: v.get("at", 0)) if isinstance(v.get("script"), dict)]
                script = V.build_reel(it, info, card_png, card_mp4, reel, region_name(region), voice=VOICE,
                                      recent_styles=recent)
                video_url = f"{REEL_BASE}/{name}"
                log(f"[{region}] lead-in ({VOICE}, {script['intro_sec']} s, {time.time() - t0:.0f} s to build):\n"
                    f"    hook:     [{script.get('hook_style')}] {script['hook']}\n    headline: {script['headline']}\n    sting:    {script['sting']}\n"
                    f"    file:     {reel}")
            except Exception as e:
                log(f"[{region}] lead-in failed, posting the plain card: {e}")
        else:
            log(f"[{region}] no ELEVENLABS_API_KEY; posting the plain card (no spoken lead-in)")
        cap = caption_for(info)
        if dry:
            log(f"[{region}] DRY RUN, would post {video_url}\n---\n{cap}\n---")
            st.setdefault("dry_runs", []).append({"at": int(time.time()), "id": it["id"], "video": video_url, "script": script})
            st["dry_runs"] = st["dry_runs"][-20:]
            save_state(st)
            return
        res = publish_reel(video_url, cap)
        posted[str(it["id"])] = {"at": int(time.time()), "region": region, "title": it.get("title"), "ig": res,
                                 "video": video_url, "script": script}
        save_state(st)
        log(f"[{region}] posted #{it['id']} -> {res}")
        return
    log(f"[{region}] nothing to post")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--region", action="append")
    ap.add_argument("--window", default=os.environ.get("JAFO_SOCIAL_WINDOW", "3h"))
    ap.add_argument("--at", type=int, help="replay: pick as of this unix time (implies --dry-run)")
    a = ap.parse_args()
    dry = a.dry_run or bool(a.at) or os.environ.get("JAFO_SOCIAL_DRY_RUN", "0") == "1"
    if VOICE == "piper" and not dry:
        log("JAFO_SOCIAL_VOICE=piper is a stand-in for previews; running as a dry run")
        dry = True
    if not dry and not (IG_USER and IG_TOKEN):
        log("no JAFO_IG_USER_ID / JAFO_IG_ACCESS_TOKEN; running as a dry run")
        dry = True
    if not dry:
        try:
            who = graph("GET", IG_USER, {"fields": "username"}, timeout=30)
            log(f"posting as @{who.get('username')}")
        except Exception as e:
            log(f"Instagram token not working, nothing will be posted: {e}")
            return 2
    regions = a.region or [r.strip() for r in os.environ.get("JAFO_SOCIAL_REGIONS", "rgv").split(",") if r.strip()]
    st = load_state()
    rc = 0
    for region in regions:
        try:
            run_region(region, a.window, dry, a.at, st)
        except Exception as e:   # one region failing must not stop the others
            log(f"[{region}] FAILED: {e}")
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
