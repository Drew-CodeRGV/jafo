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
    r"shoot\w*", r"shots? fired", "gunfire", r"gunshots?", "gsw", r"stab(?:bed|bing|bings|s)?", "homicide", r"murder\w*",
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
_MED_STRONG = [r"shoot\w*", r"shots? fired", r"gunshots?", "gsw", r"stab(?:bed|bing|bings|s)?", "homicide", r"drown\w*",
               "water rescue", "mass casualty", "mci", "multiple patients", "multiple victims", r"multiple injur\w*",
               "explosion", "hazmat", r"electrocut\w*", "overdoses"]
_MED_SUMMARY = re.compile(r"\b(" + "|".join(_MED_STRONG) + r")\b", re.I)
_MED_TITLE = re.compile(r"\b(" + "|".join(_MED_STRONG + [r"assault\w*", r"fatal\w*", "rollover", r"entrap\w*",
                        r"extricat\w*", "house fire", "structure fire", "collision", "crash", "fell from",
                        "construction"]) + r")\b", re.I)
_NOTHING = re.compile(r"\b(no fire|false|unfounded|nothing (?:found|showing)|cancel+ed|no smoke|alarm only|accidental)\b", re.I)
# the call turned out to be nothing (summary wording); keeps "no patient found" calls off Instagram
_FIZZLED = re.compile(r"\b(no patient (?:was )?(?:found|located|on scene|at the scene)|unable to locate|gone on arrival|"
                      r"nothing found|no (?:fire|smoke) (?:found|showing)|false alarm|unfounded|cancel+ed (?:the )?call)\b", re.I)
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
    if _NOTHING.search(title_type) or _FIZZLED.search(it.get("summary") or ""):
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
def post_incident(region: str, it: dict, info: dict, dry: bool, st: dict, breaking: dict | None = None) -> bool:
    """Render (card + spoken lead-in) and publish one incident. breaking = the judge's verdict
    for a breaking alert (red banner, breaking script, BREAKING caption). Returns True if posted
    (or would have been, in a dry run)."""
    posted = st.setdefault("posted", {})
    t0 = time.time()
    work = DATA_DIR / "social" / "work"
    work.mkdir(parents=True, exist_ok=True)
    card_mp4, card_png = work / f"{it['id']}.card.mp4", work / f"{it['id']}.card.png"
    fetch(info["mp4"].replace(PUBLIC, LOCAL, 1), card_mp4)
    fetch(info["png"].replace(PUBLIC, LOCAL, 1), card_png)
    log(f"[{region}] card video ready: {card_mp4.stat().st_size // 1024} KB in {time.time() - t0:.0f} s")
    video_url, script = info["mp4"], None
    name = f"jafo-{'breaking' if breaking else 'reel'}-{it['id']}-{int(time.time())}.mp4"
    reel = REEL_DIR / name
    if V.have_voice() or VOICE == "piper":
        try:
            t0 = time.time()
            recent = [v.get("script", {}).get("hook_style") for v in sorted(
                posted.values(), key=lambda v: v.get("at", 0)) if isinstance(v.get("script"), dict)]
            script = V.build_reel(it, info, card_png, card_mp4, reel, region_name(region), voice=VOICE,
                                  recent_styles=recent, breaking=breaking)
            video_url = f"{REEL_BASE}/{name}"
            log(f"[{region}] lead-in ({VOICE}, {script['intro_sec']} s, {time.time() - t0:.0f} s to build):\n"
                f"    hook:     [{script.get('hook_style')}] {script['hook']}\n    headline: {script['headline']}\n"
                f"    sting:    {script['sting']}\n    file:     {reel}")
        except Exception as e:
            log(f"[{region}] lead-in failed, posting the card without it: {e}")
    else:
        log(f"[{region}] no ELEVENLABS_API_KEY; posting the card without a spoken lead-in")
    if breaking and video_url == info["mp4"]:          # no lead-in: still put the banner on
        try:
            V.banner_only(card_mp4, reel)
            video_url = f"{REEL_BASE}/{name}"
        except Exception as e:
            log(f"[{region}] banner overlay failed: {e}")
    cap = caption_for(info)
    if breaking:
        cap = f"\U0001F534 BREAKING: {breaking.get('banner_line') or info.get('title')}\n\n" + cap
    if dry:
        log(f"[{region}] DRY RUN, would post {video_url}\n---\n{cap}\n---")
        st.setdefault("dry_runs", []).append({"at": int(time.time()), "id": it["id"], "video": video_url,
                                              "script": script, "breaking": breaking})
        st["dry_runs"] = st["dry_runs"][-20:]
        save_state(st)
        return True
    res = publish_reel(video_url, cap)
    posted[str(it["id"])] = {"at": int(time.time()), "region": region, "title": it.get("title"), "ig": res,
                             "video": video_url, "script": script, "breaking": breaking}
    save_state(st)
    log(f"[{region}] posted{' BREAKING' if breaking else ''} #{it['id']} -> {res}")
    return True


# ---- breaking alerts ------------------------------------------------------------------
# Checked every 5 minutes (jafo-breaking.timer). Cheap regex shortlist, then a strict Claude check,
# then post at once with the red banner. Only live incidents (radio traffic in the last 30 min).
_HWY = re.compile(r"\b(expressway|expwy|interstate|i-?\s?(?:2|69[ce]?)\b|u\.?s\.?\s?(?:83|77|281)\b|highway|hwy|"
                  r"frontage|bypass|spur|state highway|sh\s?\d+|loop)\b", re.I)
_CLOSED = re.compile(r"\b(clos(?:ed|ing|ure)|shut(?:ting)? down|blocked|blocking|all lanes|lanes? (?:closed|blocked)|"
                     r"divert\w*|rerout\w*|detour|shut the road|traffic (?:stopped|backed up|at a standstill))\b", re.I)
_AREA = re.compile(r"\b(evacuat\w*|shelter[- ]in[- ]place|perimeter|cordon\w*|blocked off|road ?block\w*|"
                   r"several blocks|neighborhood|boil[- ]water|water main|power outage|outage|lockdown|"
                   r"mass casualty|mci|multiple (?:patients|victims|casualties)|active shooter|hazmat|haz-mat|"
                   r"chemical|explosion|derail\w*|plane crash|aircraft down|tornado|flash flood\w*|flooded|"
                   r"(?:second|third|2nd|3rd|multiple) alarm|gas leak)\b", re.I)
BREAKING_MAX_DAY = int(os.environ.get("JAFO_BREAKING_MAX_PER_DAY", "4"))
BREAKING_GAP_MIN = int(os.environ.get("JAFO_BREAKING_GAP_MIN", "30"))


def breaking_shortlist(it: dict) -> bool:
    text = " ".join(str(it.get(k) or "") for k in ("title", "type", "summary", "location")) + " " + \
        str((it.get("last_line") or {}).get("text") or "")
    units = sum(int(v or 0) for v in (it.get("units") or {}).values())
    if it.get("sensitive") or it.get("softened"):
        return False
    road = bool(_HWY.search(text) and _CLOSED.search(text))
    area = bool(_AREA.search(text))
    return (road or area) and (units >= 4 or it.get("severity") in ("high", "critical"))


def run_breaking(region: str, dry: bool, st: dict) -> None:
    now = int(time.time())
    posted = st.setdefault("posted", {})
    judged = st.setdefault("judged", {})
    recent_breaking = [v["at"] for v in posted.values() if v.get("breaking") and now - v.get("at", 0) < 86400]
    if len(recent_breaking) >= BREAKING_MAX_DAY:
        return log(f"[{region}] breaking: daily cap ({BREAKING_MAX_DAY}) reached")
    if recent_breaking and now - max(recent_breaking) < BREAKING_GAP_MIN * 60:
        return log(f"[{region}] breaking: last alert under {BREAKING_GAP_MIN} min ago")
    items = get_json(f"{LOCAL}/api/live/incidents?" + urllib.parse.urlencode(
        {"region": region, "window": "active", "limit": 300})).get("items", [])
    live = [i for i in items if now - int(i.get("last_at") or 0) <= 30 * 60
            and now - int(i.get("first_at") or 0) <= 4 * 3600 and str(i["id"]) not in posted]
    short = [i for i in live if breaking_shortlist(i)]
    for it in short:
        key = str(it["id"])
        sig = f"{it.get('title')}|{it.get('summary')}"
        j = judged.get(key) or {"n": 0}
        if j.get("sig") == sig or j["n"] >= 4:
            if not (j.get("verdict") or {}).get("breaking"):
                continue
        else:
            j = {"n": j["n"] + 1, "sig": sig, "at": now, "verdict": V.judge_breaking(it)}
            judged[key] = j
            save_state(st)
            log(f"[{region}] breaking check #{key} {it.get('title')!r}: {j['verdict']}")
        v = j["verdict"]
        if not v.get("breaking"):
            continue
        info = get_json(f"{LOCAL}/api/live/incidents/{it['id']}/share.json")
        if info.get("sensitive") or not info.get("video"):
            log(f"[{region}] breaking #{key}: {'sensitive' if info.get('sensitive') else 'no radio audio yet'}, waiting")
            continue
        post_incident(region, it, info, dry, st, breaking=v)
        return
    # keep the judged cache small
    for k in [k for k, j in judged.items() if now - j.get("at", 0) > 2 * 86400]:
        judged.pop(k, None)
    log(f"[{region}] breaking: {len(live)} live, {len(short)} shortlisted, nothing to alert")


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
        if post_incident(region, it, info, dry, st):
            return
    log(f"[{region}] nothing to post")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--region", action="append")
    ap.add_argument("--window", default=os.environ.get("JAFO_SOCIAL_WINDOW", "3h"))
    ap.add_argument("--breaking", action="store_true", help="check for breaking alerts (every 5 min)")
    ap.add_argument("--sample-breaking", type=int, metavar="ID", help="render a breaking alert for this incident (dry run)")
    ap.add_argument("--at", type=int, help="replay: pick as of this unix time (implies --dry-run)")
    a = ap.parse_args()
    dry = a.dry_run or bool(a.at) or bool(a.sample_breaking) or os.environ.get("JAFO_SOCIAL_DRY_RUN", "0") == "1" \
        or (a.breaking and os.environ.get("JAFO_BREAKING_DRY_RUN", "0") == "1")
    if VOICE == "piper" and not dry:
        log("JAFO_SOCIAL_VOICE=piper is a stand-in for previews; running as a dry run")
        dry = True
    if not dry and not (IG_USER and IG_TOKEN):
        log("no JAFO_IG_USER_ID / JAFO_IG_ACCESS_TOKEN; running as a dry run")
        dry = True
    if not dry and not a.breaking:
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
            if a.sample_breaking:
                items = get_json(f"{LOCAL}/api/live/incidents?" + urllib.parse.urlencode(
                    {"region": region, "window": "7d", "limit": 1000})).get("items", [])
                it = next(i for i in items if i["id"] == a.sample_breaking)
                now = int(time.time())     # judge and script it as if it were still live
                it = dict(it, closed=False, status="on_scene", first_at=now - 1800, last_at=now - 120)
                v = V.judge_breaking(it)
                log(f"[{region}] judge: {v}")
                v["breaking"] = True
                post_incident(region, it, get_json(f"{LOCAL}/api/live/incidents/{it['id']}/share.json"), True, st, v)
            elif a.breaking:
                run_breaking(region, dry, st)
            else:
                run_region(region, a.window, dry, a.at, st)
        except Exception as e:   # one region failing must not stop the others
            log(f"[{region}] FAILED: {e}")
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
