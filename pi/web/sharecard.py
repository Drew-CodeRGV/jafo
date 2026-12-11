"""
jafo — incident share cards (hub only).

  /i/<id>                              short link: OG preview page that opens the story on /live
  /api/live/incidents/<id>/share.json  short URL, caption, whether a video is available
  /api/live/incidents/<id>/card.png    1080x1920 story card (first frame of the video)
  /api/live/incidents/<id>/og.png      1200x630 link-preview card
  /api/live/incidents/<id>/card.mp4    1080x1920 video: the card + up to 60 s of the incident's
                                       radio traffic, each call captioned with its transcript line

Built for Instagram Stories/Reels: everything important sits inside the 9:16 safe zone
(top ~200 px and bottom ~260 px are covered by Instagram's UI). Sensitive incidents
(self-harm, deaths, abuse...) get a softened card with no audio and no transcript.

Renders are cached per incident and invalidated when the incident gets a new call.
One ffmpeg render runs at a time, niced, so a burst of shares can't starve the hub.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from flask import Blueprint, abort, jsonify, render_template_string, request, send_file

import app as A
import live as L

bp = Blueprint("sharecard", __name__)

VERSION = 5                        # bump to invalidate every cached render
MAX_AUDIO_SEC = 60.0
GAP_SEC = 0.45                     # silence between calls
MIN_CALL_SEC = 1.2                 # skip blips
FPS = 15
W, H = 1080, 1920
CACHE = A.DATA_DIR / "share-cache" / "incidents"
FONT_DIR = Path(__file__).parent / "fonts"
PUBLIC_URL = os.environ.get("JAFO_PUBLIC_URL", "https://jafo.live").rstrip("/")
SHORT_HOST = PUBLIC_URL.split("://", 1)[-1]
_render_lock = threading.Lock()
_fonts: dict = {}

# palette (dark Briefing theme)
BG = (10, 14, 24)
CARD = (19, 26, 41)
INK = (236, 239, 247)
INK2 = (163, 171, 192)
INK3 = (109, 118, 144)
BRAND = (109, 140, 255)
KIND = {  # label, colour
    "fire": ("FIRE", (240, 98, 90)), "violence": ("POLICE", (235, 98, 99)),
    "traffic": ("TRAFFIC", (227, 160, 58)), "medical": ("MEDICAL", (0, 168, 136)),
    "property": ("POLICE", (51, 140, 237)), "suspicious": ("POLICE", (51, 140, 237)),
    "other": ("EMERGENCY", (138, 146, 158)),
}


def _font(name: str, size: int):
    from PIL import ImageFont
    key = (name, size)
    if key not in _fonts:
        files = {"display": "BricolageGrotesque-wght-800.ttf", "display6": "BricolageGrotesque-wght-600.ttf",
                 "body": "PublicSans-wght-400.ttf", "body6": "PublicSans-wght-600.ttf", "body7": "PublicSans-wght-700.ttf"}
        p = FONT_DIR / files[name]
        try:
            _fonts[key] = ImageFont.truetype(str(p), size)
        except OSError:
            _fonts[key] = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", size)
    return _fonts[key]


def _wrap(draw, text: str, font, max_w: int, max_lines: int) -> list[str]:
    words, lines, cur = (text or "").split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if draw.textlength(t, font=font) <= max_w:
            cur = t
            continue
        if cur:
            lines.append(cur)
        cur = w
        if len(lines) == max_lines:
            break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    used = sum(len(l.split()) for l in lines)
    if used < len(words) and lines:  # truncated: ellipsis on the last line
        last = lines[-1]
        while last and draw.textlength(last + "…", font=font) > max_w:
            last = last.rsplit(" ", 1)[0] if " " in last else last[:-1]
        lines[-1] = last.rstrip(",.;:—- ") + "…"
    return lines


def _tz():
    return L.A_TZ()


def _when(ts: int | None) -> str:
    if not ts:
        return ""
    d = datetime.fromtimestamp(ts, _tz())
    today = datetime.now(_tz()).date()
    t = d.strftime("%-I:%M %p")
    if d.date() == today:
        return f"Today · {t}"
    return d.strftime("%a %b %-d · ") + t


# -----------------------------------------------------------------------------
# data
# -----------------------------------------------------------------------------
def _load(iid: int) -> dict | None:
    conn = L._db()
    inc = conn.execute("SELECT * FROM incidents WHERE id = ?", (iid,)).fetchone()
    if not inc:
        conn.close()
        return None
    region = conn.execute("SELECT slug, name FROM regions WHERE id = ?", (inc["region_id"],)).fetchone()
    counts = L._unit_counts(conn, [iid]).get(iid, {})
    sensitive = L._is_sensitive(inc)
    calls = [] if sensitive else conn.execute(
        f"SELECT {L.CALL_COLS} FROM calls c WHERE c.incident_id = ? ORDER BY c.start_time", (iid,)).fetchall()
    conn.close()
    now = int(time.time())
    status = L._public_status(inc, now)
    d = {
        "id": iid, "kind": inc["kind"] or "other", "severity": inc["severity"],
        "title": L._soft_title(inc["kind"]) if sensitive else (inc["title"] or "Incident"),
        "summary": None if sensitive else L._scrub(inc["summary"]),
        "location": inc["city"] if sensitive else (L._scrub(inc["location_text"]) or inc["city"]),
        "city": inc["city"], "first_at": inc["first_call_at"], "last_at": inc["last_call_at"],
        "status": status, "active": status not in ("ended", "quiet"), "calls": inc["call_count"] or 0,
        "units": counts, "sensitive": sensitive,
        "region": region["slug"] if region else "rgv", "region_name": region["name"] if region else "",
    }
    d["clips"] = _pick_clips(calls) if A.PUBLIC_AUDIO else []
    d["stamp"] = hashlib.sha1(json.dumps([VERSION, inc["last_call_at"], inc["title"], inc["summary"], inc["status"],
                                          inc["closed_at"], counts, [c["id"] for c in d["clips"]]],
                                         default=str).encode()).hexdigest()[:12]
    return d


def _probe(path: Path) -> float:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        return float(out)
    except Exception:
        return 0.0


def _caption(c: dict) -> str:
    if c.get("line"):
        return c["line"]
    return " ".join(s["text"] for s in c.get("speakers") or [] if s.get("text")).strip()


def _pick_clips(rows) -> list[dict]:
    """Chronological calls with audio and words, until MAX_AUDIO_SEC is filled."""
    out, total = [], 0.0
    for r in rows:
        if not r["opus_path"] or r["audio_deleted"]:
            continue
        path = (A.CALLS_DIR / r["opus_path"]).resolve()
        try:
            path.relative_to(A.CALLS_DIR.resolve())
        except ValueError:
            continue
        if not path.exists():
            continue
        c = L._call_public(r, owner=False)
        text = _caption(c)
        if len(text) < 4:
            continue
        dur = _probe(path)
        if dur < MIN_CALL_SEC:
            continue
        take = min(dur, MAX_AUDIO_SEC - total)
        if take < MIN_CALL_SEC:
            break
        out.append({"id": r["id"], "path": str(path), "dur": round(take, 2), "at": r["start_time"],
                    "channel": c["channel"], "text": text})
        total += take + GAP_SEC
        if total >= MAX_AUDIO_SEC - MIN_CALL_SEC:
            break
    return out


def _short(iid: int) -> str:
    return f"{SHORT_HOST}/i/{iid}"


def _units_line(d: dict) -> str:
    u = d["units"] or {}
    parts = []
    for k, one, many in (("fire", "fire unit", "fire units"), ("police", "police unit", "police units"),
                         ("ems", "ambulance", "ambulances"), ("other", "other unit", "other units")):
        n = u.get(k) or 0
        if n:
            parts.append(f"{n} {one if n == 1 else many}")
    if d["calls"]:
        parts.append(f"{d['calls']} radio call{'s' if d['calls'] != 1 else ''}")
    return " · ".join(parts)


# -----------------------------------------------------------------------------
# drawing
# -----------------------------------------------------------------------------
def _logo(size: int):
    from PIL import Image
    for name in ("jafo-heli-192.png", "pwa-192.png", "logo.png"):
        p = Path(__file__).parent / "static" / name
        if p.exists():
            im = Image.open(p).convert("RGBA")
            return im.resize((size, int(im.height * size / im.width)), Image.LANCZOS)
    return None


def _pill(draw, x, y, text, font, fg, bg, pad_x=22, pad_y=10):
    w = draw.textlength(text, font=font)
    asc, desc = font.getmetrics()
    h = asc + desc + pad_y * 2
    draw.rounded_rectangle((x, y, x + w + pad_x * 2, y + h), radius=h // 2, fill=bg)
    draw.text((x + pad_x, y + pad_y), text, font=font, fill=fg)
    return x + w + pad_x * 2


def _base(d: dict):
    """Everything except the radio panel's caption. Returns (image, panel_box)."""
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (W, H), BG)
    dr = ImageDraw.Draw(img)
    label, colour = KIND.get(d["kind"], KIND["other"])
    M = 80
    # soft colour wash at the top
    wash = Image.new("RGB", (W, 700), colour)
    mask = Image.linear_gradient("L").resize((W, 700)).point(lambda v: int((255 - v) * 0.16))
    img.paste(wash, (0, 0), mask)

    # masthead
    y = 200
    lg = _logo(64)
    x = M
    if lg:
        img.paste(lg, (M, y - 6), lg)
        x = M + lg.width + 18
    dr.text((x, y), "JAFO", font=_font("display", 46), fill=INK)
    x2 = x + dr.textlength("JAFO ", font=_font("display", 46))
    dr.text((x2, y + 2), "LIVE", font=_font("display6", 46), fill=BRAND)
    rn = (d["region_name"] or "").replace("Lower ", "")
    if rn:
        f = _font("body6", 28)
        dr.text((W - M - dr.textlength(rn, font=f), y + 14), rn, font=f, fill=INK2)

    # kind + status
    y = 320
    x = _pill(dr, M, y, label, _font("body7", 28), (255, 255, 255), colour)
    st = "HAPPENING NOW" if d["active"] else "EARLIER"
    if d["active"]:
        dr.ellipse((x + 26, y + 18, x + 42, y + 34), fill=(53, 184, 102))
        dr.text((x + 52, y + 9), st, font=_font("body7", 28), fill=INK)
    else:
        dr.text((x + 26, y + 9), st, font=_font("body7", 28), fill=INK2)
    y += 82
    dr.text((M, y), _when(d["first_at"]), font=_font("body6", 32), fill=INK2)
    y += 64

    # headline: shrink to fit four lines
    for size in (92, 84, 76, 68, 60):
        f = _font("display", size)
        lines = _wrap(dr, d["title"], f, W - 2 * M, 4)
        if not lines[-1].endswith("…") or size == 60:
            break
    for ln in lines:
        dr.text((M, y), ln, font=f, fill=INK)
        y += int(size * 1.08)
    y += 18

    if d["location"]:
        f = _font("body6", 36)
        dr.ellipse((M, y + 10, M + 22, y + 32), outline=colour, width=6)
        for ln in _wrap(dr, d["location"], f, W - 2 * M - 40, 2):
            dr.text((M + 40, y), ln, font=f, fill=INK)
            y += 46
        y += 14
    if d["summary"]:
        f = _font("body", 34)
        room = max(2, min(4 if d["clips"] else 6, (1000 - y) // 46))
        for ln in _wrap(dr, d["summary"], f, W - 2 * M, room):
            dr.text((M, y), ln, font=f, fill=INK2)
            y += 46
        y += 12
    ul = _units_line(d)
    if ul:
        f = _font("body6", 30)
        for ln in _wrap(dr, ul, f, W - 2 * M, 2):
            dr.text((M, y), ln, font=f, fill=INK3)
            y += 40

    # radio panel
    top = max(y + 36, 960 if d["clips"] else 1120)
    panel = (M - 20, top, W - M + 20, 1560)
    dr.rounded_rectangle(panel, radius=34, fill=CARD)

    # footer: the short link
    f1, f2 = _font("body6", 30), _font("display", 58)
    dr.text((M, 1590), "Hear the whole story", font=f1, fill=INK2)
    dr.text((M, 1630), _short(d["id"]), font=f2, fill=BRAND)
    return img, panel


def _frame(d: dict, base, panel, clip: dict | None, k: int, n: int):
    from PIL import ImageDraw
    img = base.copy()
    dr = ImageDraw.Draw(img)
    x0, y0, x1, y1 = panel
    px = x0 + 44
    _, colour = KIND.get(d["kind"], KIND["other"])
    y = y0 + 36
    if clip:
        f = _font("body7", 26)
        dr.ellipse((px, y + 6, px + 18, y + 24), fill=(235, 70, 71))
        dr.text((px + 30, y), "RADIO TRAFFIC", font=f, fill=INK)
        cnt = f"{k + 1} of {n}"
        dr.text((x1 - 44 - dr.textlength(cnt, font=f), y), cnt, font=f, fill=INK3)
        y += 50
        meta = f"{datetime.fromtimestamp(clip['at'], _tz()).strftime('%-I:%M %p')} · {clip['channel']}"
        dr.text((px, y), meta, font=_font("body6", 30), fill=INK2)
        y += 58
        avail = (y1 - 150) - y   # leave room for the waveform
        for size in (46, 42, 38, 34, 31):
            fq = _font("body6", size)
            lines = _wrap(dr, f"“{clip['text']}”", fq, x1 - x0 - 88, max(1, avail // int(size * 1.3)))
            if not lines[-1].endswith("…") or size == 31:
                break
        for ln in lines:
            dr.text((px, y), ln, font=fq, fill=INK)
            y += int(size * 1.3)
    else:
        f = _font("body7", 26)
        dr.text((px, y), "RADIO TRAFFIC" if not d["sensitive"] else "DETAILS WITHHELD", font=f, fill=INK)
        y += 60
        msg = ("Out of respect for the people involved, the radio traffic and details for this call aren't shared."
               if d["sensitive"] else "Listen to every call, with transcripts, on JAFO Live.")
        for ln in _wrap(dr, msg, _font("body", 38), x1 - x0 - 88, 5):
            dr.text((px, y), ln, font=_font("body", 38), fill=INK2)
            y += 52
    return img


def _og(d: dict, out: Path):
    from PIL import Image, ImageDraw
    w, h = 1200, 630
    img = Image.new("RGB", (w, h), BG)
    dr = ImageDraw.Draw(img)
    label, colour = KIND.get(d["kind"], KIND["other"])
    dr.rectangle((0, 0, 14, h), fill=colour)
    M = 64
    lg = _logo(52)
    if lg:
        img.paste(lg, (M, 54), lg)
    dr.text((M + 70, 56), "JAFO", font=_font("display", 38), fill=INK)
    dr.text((M + 70 + dr.textlength("JAFO ", font=_font("display", 38)), 58), "LIVE", font=_font("display6", 38), fill=BRAND)
    x = _pill(dr, M, 140, label, _font("body7", 24), (255, 255, 255), colour, 18, 8)
    dr.text((x + 20, 148), _when(d["first_at"]), font=_font("body6", 26), fill=INK2)
    y = 214
    for size in (72, 64, 56, 50):
        f = _font("display", size)
        lines = _wrap(dr, d["title"], f, w - 2 * M, 3)
        if not lines[-1].endswith("…") or size == 50:
            break
    for ln in lines:
        dr.text((M, y), ln, font=f, fill=INK)
        y += int(size * 1.08)
    if d["location"]:
        dr.text((M, y + 16), _wrap(dr, d["location"], _font("body6", 30), w - 2 * M, 1)[0], font=_font("body6", 30), fill=INK2)
    foot = "Listen to the radio traffic" if d["clips"] else "Read the full story"
    fx = M
    if d["clips"]:
        dr.polygon([(M, h - 80), (M, h - 52), (M + 24, h - 66)], fill=BRAND)
        fx = M + 40
    dr.text((fx, h - 84), foot, font=_font("body7", 30), fill=BRAND)
    img.save(out, optimize=True)


# -----------------------------------------------------------------------------
# rendering + cache
# -----------------------------------------------------------------------------
def _paths(d: dict) -> dict:
    base = CACHE / str(d["id"])
    return {k: base / f"{d['stamp']}.{k}" for k in ("png", "og.png", "mp4")} | {"dir": base}


def _prune(dirp: Path, keep: str):
    for p in dirp.glob("*"):
        if not p.name.startswith(keep):
            try:
                p.unlink()
            except OSError:
                pass


def _ensure_png(d: dict) -> Path:
    p = _paths(d)
    if not p["png"].exists():
        p["dir"].mkdir(parents=True, exist_ok=True)
        base, panel = _base(d)
        clip = d["clips"][0] if d["clips"] else None
        _frame(d, base, panel, clip, 0, len(d["clips"])).save(p["png"], optimize=True)
    return p["png"]


def _ensure_og(d: dict) -> Path:
    p = _paths(d)
    if not p["og.png"].exists():
        p["dir"].mkdir(parents=True, exist_ok=True)
        _og(d, p["og.png"])
    return p["og.png"]


_renders: dict = {"global": [], "ip": {}}
RENDERS_PER_HOUR = int(os.environ.get("JAFO_SHARE_RENDERS_PER_HOUR", "40"))   # whole hub
RENDERS_PER_IP_HOUR = int(os.environ.get("JAFO_SHARE_RENDERS_PER_IP_HOUR", "8"))


def _allow_render() -> bool:
    """New videos cost ~45 s of CPU on the hub: cap them (cached ones are free)."""
    if L._owner():
        return True
    now = time.time()
    g = [t for t in _renders["global"] if now - t < 3600]
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    mine = [t for t in _renders["ip"].get(ip, []) if now - t < 3600]
    if len(g) >= RENDERS_PER_HOUR or len(mine) >= RENDERS_PER_IP_HOUR:
        return False
    _renders["global"] = g + [now]
    _renders["ip"] = {k: v for k, v in _renders["ip"].items() if v and now - v[-1] < 3600}
    _renders["ip"][ip] = mine + [now]
    return True


def _ensure_mp4(d: dict) -> Path | None:
    p = _paths(d)
    if p["mp4"].exists():
        return p["mp4"]
    if not d["clips"]:
        return None
    if not _allow_render():
        abort(429, description="lots of videos being made right now, try again in a few minutes")
    if not _render_lock.acquire(timeout=150):
        abort(503, description="busy making other videos, try again in a minute")
    try:
        if p["mp4"].exists():
            return p["mp4"]
        p["dir"].mkdir(parents=True, exist_ok=True)
        _prune(p["dir"], d["stamp"])
        tmp = p["dir"] / f"tmp-{os.getpid()}-{threading.get_ident()}"
        tmp.mkdir(exist_ok=True)
        try:
            base, panel = _base(d)
            clips = d["clips"]
            n = len(clips)
            lst = []
            for k, c in enumerate(clips):
                fp = tmp / f"f{k}.png"
                _frame(d, base, panel, c, k, n).save(fp)
                seg = c["dur"] + (GAP_SEC if k < n - 1 else 0.6)
                lst += [f"file '{fp}'", f"duration {seg:.2f}"]
            lst.append(f"file '{tmp / f'f{n - 1}.png'}'")
            (tmp / "frames.txt").write_text("\n".join(lst) + "\n")
            total = sum(c["dur"] for c in clips) + GAP_SEC * (n - 1) + 0.6

            x0, y0, x1, y1 = panel
            wave_w, wave_h = (x1 - x0) - 88, 96
            wave_x, wave_y = x0 + 44, y1 - 44 - wave_h
            cmd = ["nice", "-n", "10", "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                   "-f", "concat", "-safe", "0", "-i", str(tmp / "frames.txt")]
            for c in clips:
                cmd += ["-i", c["path"]]
            fl = []
            for k, c in enumerate(clips):
                pad = GAP_SEC if k < n - 1 else 0.6
                fl.append(f"[{k + 1}:a]aresample=48000,aformat=channel_layouts=mono,atrim=0:{c['dur']},"
                          f"asetpts=PTS-STARTPTS,apad=pad_dur={pad}[a{k}]")
            fl.append("".join(f"[a{k}]" for k in range(n)) + f"concat=n={n}:v=0:a=1,dynaudnorm=f=150:g=15,"
                      f"aformat=channel_layouts=stereo,asplit=2[aout][aw]")
            fl.append(f"[aw]aformat=channel_layouts=mono,volume=3,showwaves=s={wave_w}x{wave_h}:mode=cline:rate={FPS}:colors=0x6d8cff:scale=sqrt,"
                      f"format=yuva420p[wv]")
            fl.append(f"color=c=0x6d8cff:s={wave_w}x8:r={FPS}[bar]")
            fl.append(f"[0:v]fps={FPS},format=yuv420p[bg]")
            fl.append(f"[bg][wv]overlay={wave_x}:{wave_y}:shortest=1[v1]")
            fl.append(f"[v1][bar]overlay=x='{wave_x}-{wave_w}+{wave_w}*t/{total:.2f}':y={y1 - 30}:shortest=1,"
                      f"drawbox=x=0:y={y1 - 30}:w={x0}:h=8:color=0x0a0e18:t=fill,"
                      f"drawbox=x={x0}:y={y1 - 30}:w={wave_x - x0}:h=8:color=0x131a29:t=fill[vout]")
            cmd += ["-filter_complex", ";".join(fl), "-map", "[vout]", "-map", "[aout]",
                    "-t", f"{total:.2f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
                    "-pix_fmt", "yuv420p", "-r", str(FPS), "-g", str(FPS * 2), "-threads", "2",
                    "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-movflags", "+faststart",
                    str(tmp / "out.mp4")]
            t0 = time.time()
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
            if r.returncode != 0 or not (tmp / "out.mp4").exists():
                A.app.logger.warning("share video %s failed: %s", d["id"], r.stderr[-800:])
                abort(500, description="couldn't make the video")
            os.replace(tmp / "out.mp4", p["mp4"])
            A.app.logger.info("share video %s: %d clips, %.0f s audio, rendered in %.1f s",
                              d["id"], n, total, time.time() - t0)
        finally:
            for f in tmp.glob("*"):
                f.unlink(missing_ok=True)
            tmp.rmdir()
        return p["mp4"]
    finally:
        _render_lock.release()


def _get(iid: int) -> dict:
    d = _load(iid)
    if not d:
        abort(404)
    return d


def caption(d: dict) -> str:
    bits = [d["title"] + (f" in {d['city']}" if d["city"] and d["city"].lower() not in d["title"].lower() else "") + "."]
    if d["summary"]:
        bits.append(d["summary"])
    bits.append(f"Hear the radio traffic: {_short(d['id'])}")
    tag = "#RGV #RioGrandeValley" if d["region"] == "rgv" else ""
    if tag:
        bits.append(tag)
    return "\n\n".join(bits)


# -----------------------------------------------------------------------------
# routes
# -----------------------------------------------------------------------------
def _need_pro_to_share():
    """Sharing is a Pro feature (billing.can_share). 402 like the other plan gates."""
    import billing
    if not billing.can_share():
        abort(A.app.make_response((jsonify(error="upgrade", need="pro", what="share", pricing="/pricing"), 402)))


@bp.route("/api/live/incidents/<int:iid>/share.json")
def share_info(iid: int):
    _need_pro_to_share()
    d = _get(iid)
    return jsonify({
        "id": iid, "title": d["title"], "short_url": f"https://{_short(iid)}", "short": _short(iid),
        "caption": caption(d), "video": bool(d["clips"]), "clips": len(d["clips"]),
        "audio_sec": round(sum(c["dur"] for c in d["clips"])),
        # absolute hub URLs so edge pages (jafo.local) load media straight from the hub
        "png": f"{PUBLIC_URL}/api/live/incidents/{iid}/card.png?s={d['stamp']}",
        "mp4": f"{PUBLIC_URL}/api/live/incidents/{iid}/card.mp4?s={d['stamp']}" if d["clips"] else None,
        "ready": _paths(d)["mp4"].exists(), "sensitive": d["sensitive"],
    })


def _send(path: Path, mime: str, name: str | None = None):
    resp = send_file(path, mimetype=mime, as_attachment=bool(name), download_name=name, conditional=True)
    resp.headers["Cache-Control"] = "public, max-age=600"
    resp.headers["Access-Control-Allow-Origin"] = "*"   # fetched as a blob for the share sheet
    return resp


@bp.route("/api/live/incidents/<int:iid>/card.png")
def share_png(iid: int):
    d = _get(iid)
    if not _paths(d)["png"].exists():   # already-made cards stay public (link previews); making one is Pro
        _need_pro_to_share()
    return _send(_ensure_png(d), "image/png")


@bp.route("/api/live/incidents/<int:iid>/og.png")
def share_og(iid: int):
    return _send(_ensure_og(_get(iid)), "image/png")


@bp.route("/api/live/incidents/<int:iid>/card.mp4")
def share_mp4(iid: int):
    d = _get(iid)
    if not _paths(d)["mp4"].exists():
        _need_pro_to_share()
    p = _ensure_mp4(d)
    if not p:
        abort(404, description="no radio audio for this incident")
    name = f"jafo-{iid}.mp4" if request.args.get("dl") else None
    return _send(p, "video/mp4", name)


SHORT_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ d.title }} · JAFO Live</title>
<meta name="description" content="{{ desc }}">
<meta property="og:type" content="article">
<meta property="og:site_name" content="JAFO Live">
<meta property="og:title" content="{{ d.title }}">
<meta property="og:description" content="{{ desc }}">
<meta property="og:url" content="{{ short_url }}">
<meta property="og:image" content="{{ base }}/api/live/incidents/{{ d.id }}/og.png?s={{ d.stamp }}">
<meta property="og:image:width" content="1200"><meta property="og:image:height" content="630">
<meta property="og:image:type" content="image/png">
{% if video_ready %}<meta property="og:video" content="{{ base }}/api/live/incidents/{{ d.id }}/card.mp4?s={{ d.stamp }}">
<meta property="og:video:type" content="video/mp4"><meta property="og:video:width" content="1080"><meta property="og:video:height" content="1920">{% endif %}
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:image" content="{{ base }}/api/live/incidents/{{ d.id }}/og.png?s={{ d.stamp }}">
<link rel="canonical" href="{{ target_abs }}">
<style>body{margin:0;font:16px system-ui,sans-serif;background:#0a0e18;color:#eceff7;display:grid;place-items:center;min-height:100vh;padding:24px;box-sizing:border-box;text-align:center}a{color:#6d8cff}</style>
</head><body><p>Opening <a href="{{ target }}">{{ d.title }}</a> on JAFO Live…</p>
<script>location.replace({{ target|tojson }});</script></body></html>"""


@bp.route("/i/<int:iid>")
def short_link(iid: int):
    d = _get(iid)
    target = f"/live/{d['region']}#i/{iid}"
    import regionhost as RH
    if RH.enabled() and RH.REDIRECT_OLD:
        target = RH.region_url(d["region"], f"/#i/{iid}")
    desc = (d["summary"] or _units_line(d) or "Live from local police, fire and EMS radio.")[:280]
    resp = A.app.make_response(render_template_string(
        SHORT_PAGE, d=d, desc=desc, base=PUBLIC_URL, short_url=f"https://{_short(iid)}",
        target=target, target_abs=target if target.startswith("http") else PUBLIC_URL + target, video_ready=_paths(d)["mp4"].exists()))
    resp.headers["Cache-Control"] = "public, max-age=300"
    return resp
