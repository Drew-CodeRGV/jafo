"""jafo — spoken lead-in for the auto-posted Reels (hub only; used by social_post.py).

  hook      Claude writes a short spoken teaser from the incident ("Did you hear about the
            gas line that ruptured in McAllen this afternoon?")
  headline  a spoken version of the incident headline
  sting     a recurring catchphrase ("Here's what came across the airwaves.")

Each part is read by Drew's ElevenLabs voice clone ("Drew Too"), then a short intro clip is
rendered (hook screen, then the story card) and joined in front of the share-card video.

Env: ELEVENLABS_API_KEY, JAFO_ELEVEN_VOICE (voice name or id, default "Drew Too"),
JAFO_ELEVEN_MODEL (eleven_multilingual_v2), JAFO_SOCIAL_STINGS ("a|b|c", rotated by incident id),
ANTHROPIC_API_KEY. Without an ElevenLabs key the Reel is posted without the lead-in
(voice="piper" makes a stand-in preview with the otter's Piper voice; never posted).
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]
FONT_DIR = ROOT / "pi" / "web" / "fonts"
LOGO = ROOT / "pi" / "web" / "static" / "logo.png"
DATA_DIR = Path(os.environ.get("JAFO_DATA_DIR", "/var/jafo"))
VOICE_CACHE = DATA_DIR / "social" / "voice"
ELEVEN_KEY = os.environ.get("ELEVENLABS_API_KEY", "").strip()
ELEVEN_VOICE = os.environ.get("JAFO_ELEVEN_VOICE", "Drew Too").strip()
ELEVEN_MODEL = os.environ.get("JAFO_ELEVEN_MODEL", "eleven_multilingual_v2").strip()
PIPER_PY = "/var/jafo/venv-otter/bin/python"
PIPER_VOICE = "/var/jafo/otter/voices/en_US-ryan-high.onnx"
TZ = ZoneInfo(os.environ.get("JAFO_TZ", "America/Chicago"))
STINGS = [s.strip() for s in os.environ.get("JAFO_SOCIAL_STINGS", "|".join([
    "Here's what came across the airwaves.",
    "Now let's hear what it sounded like on the radio.",
    "Here's what it sounded like over the air.",
])).split("|") if s.strip()]
SCRIPT_MODEL = "claude-haiku-5-5"
GAP = 0.35          # silence between hook / headline / sting
W, H, FPS = 1080, 1920, 15

BG = (10, 14, 24)
INK = (236, 239, 247)
INK2 = (163, 171, 192)
KIND = {"fire": (240, 98, 90), "violence": (235, 98, 99), "traffic": (227, 160, 58), "medical": (0, 168, 136),
        "property": (51, 140, 237), "suspicious": (51, 140, 237), "other": (138, 146, 158)}


def have_voice() -> bool:
    return bool(ELEVEN_KEY)


# ---- 1. the script ---------------------------------------------------------------------
SYSTEM = """You write the spoken lead-in for a short Instagram Reel from JAFO, a local news account \
that listens to public emergency radio in the Rio Grande Valley of South Texas. The Reel plays your \
lead-in in the owner's voice, then the real radio traffic.

Write two lines:
- hook: one spoken teaser, 6 to 16 words, that makes a local scroller stop. Usually a question like \
"Did you hear about ..." or a short "Heads up, <town>: ..." line. Plain spoken English, no hashtags, \
no emoji, no exclamation-mark hype, no clickbait the facts don't support.
- headline: the story as a news anchor would read it: one short sentence, 8 to 16 words, with the \
town. Lead with what happened; leave out street names, unit numbers and secondary details.

Rules: accuracy beats flair. Use only facts in the incident notes and keep each one exactly as stated \
(counts, who did what, which vehicle rolled, whether a leak was "possible"); when in doubt, stay close \
to the given headline's wording. Don't add effects the notes don't mention (traffic backups, crowds, \
fear). The hook is a single sentence. Never name or describe a private person (no names, ages \
with genders, plates, house numbers); never guess at injuries, deaths, causes or charges that the notes \
don't state; keep it calm and factual for serious events. Say "today", "this morning", "tonight" etc. \
only if it matches the times given. Write numbers and road names the way a person says them \
("Expressway 83", "two vehicles"). The headline must add something the hook didn't say; don't reuse \
the hook's key phrase."""

SCHEMA = {"type": "object", "additionalProperties": False, "required": ["hook", "headline"],
          "properties": {"hook": {"type": "string"}, "headline": {"type": "string"}}}


def _when_words(ts: int | None) -> str:
    if not ts:
        return "unknown"
    t = datetime.fromtimestamp(ts, TZ)
    return t.strftime("%A %-I:%M %p")


def write_script(it: dict, info: dict) -> dict:
    """it = /api/live/incidents list item, info = share.json."""
    import anthropic
    notes = "\n".join([
        f"Now (local): {_when_words(int(datetime.now(TZ).timestamp()))}",
        f"First heard: {_when_words(it.get('first_at'))}; last radio traffic: {_when_words(it.get('last_at'))}",
        f"Kind: {it.get('kind')}; type: {it.get('type') or ''}; severity: {it.get('severity') or ''}",
        f"Headline: {info.get('title') or it.get('title')}",
        f"Town: {it.get('city') or 'not stated'}; location: {it.get('location') or 'not stated'}",
        f"Summary: {it.get('summary') or ''}",
        f"Units: {json.dumps(it.get('units') or {})}; radio calls: {it.get('calls')}",
    ])
    client = anthropic.Anthropic()
    resp = client.messages.create(
        model=SCRIPT_MODEL, max_tokens=4000,
        system=SYSTEM,
        messages=[{"role": "user", "content": notes}],
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
    )
    if resp.stop_reason in ("refusal", "max_tokens"):
        raise RuntimeError(f"script: stop_reason {resp.stop_reason}")
    text = next((b.text for b in resp.content if b.type == "text"), "")
    out = json.loads(text)
    ids = int(it.get("id") or 0)
    out["sting"] = STINGS[ids % len(STINGS)]
    return out


# ---- 2. the voice ----------------------------------------------------------------------
_voice_id: str | None = None


def _eleven(method: str, path: str, body: dict | None = None, timeout: int = 60) -> bytes:
    req = urllib.request.Request(f"https://api.elevenlabs.io{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"xi-api-key": ELEVEN_KEY, "Content-Type": "application/json",
                                          "User-Agent": "jafo-social/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"ElevenLabs {e.code} on {path}: {e.read().decode('utf-8', 'replace')[:300]}") from None


def voice_id() -> str:
    global _voice_id
    if _voice_id:
        return _voice_id
    v = ELEVEN_VOICE
    voices = json.loads(_eleven("GET", "/v1/voices")).get("voices", [])
    for x in voices:
        if x.get("voice_id") == v or (x.get("name") or "").strip().lower() == v.lower():
            _voice_id = x["voice_id"]
            return _voice_id
    raise RuntimeError(f"no ElevenLabs voice named {v!r} (have: {', '.join(x.get('name', '') for x in voices)})")


def speak(text: str, voice: str = "eleven") -> Path:
    """TTS one line -> cached audio file. voice: 'eleven' (Drew Too) or 'piper' (stand-in)."""
    VOICE_CACHE.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(f"{voice}|{ELEVEN_VOICE}|{ELEVEN_MODEL}|{text}".encode()).hexdigest()[:16]
    if voice == "piper":
        out = VOICE_CACHE / f"{key}.wav"
        if not out.exists():
            subprocess.run([PIPER_PY, "-m", "piper", "--model", PIPER_VOICE, "--output_file", str(out)],
                           input=text.encode(), check=True, capture_output=True, timeout=120)
        return out
    out = VOICE_CACHE / f"{key}.mp3"
    if not out.exists():
        audio = _eleven("POST", f"/v1/text-to-speech/{voice_id()}?output_format=mp3_44100_128", {
            "text": text, "model_id": ELEVEN_MODEL,
            "voice_settings": {"stability": 0.45, "similarity_boost": 0.85, "style": 0.2, "use_speaker_boost": True},
        }, timeout=120)
        out.write_bytes(audio)
    return out


def _dur(p: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                       capture_output=True, text=True, check=True)
    return float(r.stdout.strip())


# ---- 3. the intro picture ---------------------------------------------------------------
def _font(name: str, size: int):
    return ImageFont.truetype(str(FONT_DIR / name), size)


def _wrap(draw, text, font, max_w):
    lines, cur = [], ""
    for w in text.split():
        t = (cur + " " + w).strip()
        if draw.textlength(t, font=font) <= max_w or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def hook_frame(hook: str, kind: str, region_name: str, out: Path):
    col = KIND.get(kind, KIND["other"])
    im = Image.new("RGB", (W, H), BG)
    # kind-colour glow from the top
    glow = Image.new("RGB", (W, H), col)
    mask = Image.linear_gradient("L").resize((W, H)).point(lambda v: int((255 - v) * 0.30))
    im.paste(glow, (0, 0), mask)
    d = ImageDraw.Draw(im)
    try:
        logo = Image.open(LOGO).convert("RGBA")
        logo = logo.crop(logo.getbbox())
        logo.thumbnail((150, 120))
        im.paste(logo, (80, 110), logo)
        lx = 80 + logo.width + 26
    except Exception:
        lx = 80
    d.text((lx, 118), "JAFO LIVE", font=_font("BricolageGrotesque-wght-800.ttf", 52), fill=INK)
    d.text((lx, 182), region_name, font=_font("PublicSans-wght-600.ttf", 34), fill=INK2)
    # the hook, as big as fits
    for size in (104, 96, 88, 80, 72, 64):
        f = _font("BricolageGrotesque-wght-800.ttf", size)
        lines = _wrap(d, hook, f, W - 160)
        if len(lines) <= 6:
            break
    lh = int(size * 1.14)
    y = (H - lh * len(lines)) // 2 - 60
    d.rectangle((80, y - 50, 80 + 120, y - 38), fill=col)
    for ln in lines:
        d.text((80, y), ln, font=f, fill=INK)
        y += lh
    d.text((80, H - 300), "Real radio traffic, coming up", font=_font("PublicSans-wght-600.ttf", 38), fill=INK2)
    im.save(out)


CARD = (19, 26, 41)


def upnext_frame(card_png: Path, sting: str, n_calls: int, out: Path):
    """The story card with its radio panel swapped for an "up next" note, shown while Drew
    reads the headline (so no radio quote is on screen before the radio starts)."""
    im = Image.open(card_png).convert("RGB")
    px = im.load()
    y0 = None
    for y in range(760, 1500):
        if all(max(abs(a - b) for a, b in zip(px[540, y + k], CARD)) <= 3 for k in range(12)):
            y0 = y
            break
    if y0 is None:
        im.save(out)
        return
    x0, x1, y1 = 60, 1020, 1560
    d = ImageDraw.Draw(im)
    d.rectangle((x0 + 30, y0 + 10, x1 - 30, y1 - 10), fill=CARD)
    lx, y = x0 + 44, y0 + 36
    f = _font("PublicSans-wght-700.ttf", 26)
    d.ellipse((lx, y + 6, lx + 18, y + 24), fill=(235, 70, 71))
    d.text((lx + 30, y), "UP NEXT: THE REAL RADIO TRAFFIC", font=f, fill=INK)
    y += 70
    for size in (58, 52, 46, 40):
        fq = _font("BricolageGrotesque-wght-800.ttf", size)
        lines = _wrap(d, sting, fq, x1 - x0 - 88)
        if len(lines) * size * 1.2 <= (y1 - 120) - y:
            break
    for ln in lines:
        d.text((lx, y), ln, font=fq, fill=INK)
        y += int(size * 1.2)
    calls = f"{n_calls} radio call{'s' if n_calls != 1 else ''}, as they were heard"
    d.text((lx, y1 - 90), calls, font=_font("PublicSans-wght-600.ttf", 30), fill=INK2)
    im.save(out)


# ---- 4. assemble -----------------------------------------------------------------------
def build_reel(it: dict, info: dict, card_png: Path, card_mp4: Path, out: Path,
               region_name: str, voice: str = "eleven", script: dict | None = None) -> dict:
    """Write `out` = spoken intro + share-card video. Returns the script used."""
    script = script or write_script(it, info)
    parts = [speak(script["hook"], voice), speak(script["headline"], voice), speak(script["sting"], voice)]
    durs = [_dur(p) for p in parts]
    t_hook = durs[0] + GAP                       # hook screen until the headline starts
    total = sum(durs) + GAP * 2 + 0.45           # a breath before the radio starts
    with tempfile.TemporaryDirectory(prefix="jafo-reel-") as td:
        td = Path(td)
        hook_png = td / "hook.png"
        hook_frame(script["hook"], it.get("kind") or "other", region_name, hook_png)
        story_png = td / "story.png"
        upnext_frame(card_png, script["sting"], int(info.get("clips") or 0), story_png)
        # voice: hook, gap, headline, gap, sting, tail -> one 48 kHz stereo track
        flt = []
        for i in range(3):
            flt.append(f"[{i + 2}:a]aresample=48000,aformat=channel_layouts=stereo,"
                       f"apad=pad_dur={GAP if i < 2 else 0.45}[a{i}]")
        flt.append("[a0][a1][a2]concat=n=3:v=0:a=1,loudnorm=I=-16:TP=-1.5:LRA=11,"
                   f"atrim=0:{total:.3f},aresample=48000[aout]")
        # pictures: hook screen, then the story card, gentle zoom on each
        flt.append(f"[0:v]scale={W}:{H},setsar=1,trim=0:{t_hook:.3f},setpts=PTS-STARTPTS[v0]")
        flt.append(f"[1:v]scale={W}:{H},setsar=1,trim=0:{total - t_hook:.3f},setpts=PTS-STARTPTS[v1]")
        flt.append("[v0][v1]concat=n=2:v=1:a=0,format=yuv420p[vout]")
        intro = td / "intro.mp4"
        cmd = ["nice", "-n", "10", "ffmpeg", "-y", "-v", "error",
               "-loop", "1", "-framerate", str(FPS), "-i", str(hook_png),
               "-loop", "1", "-framerate", str(FPS), "-i", str(story_png),
               *sum((["-i", str(p)] for p in parts), []),
               "-filter_complex", ";".join(flt), "-map", "[vout]", "-map", "[aout]",
               "-t", f"{total:.3f}", "-r", str(FPS),
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-profile:v", "high",
               "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
               "-threads", "2", str(intro)]
        subprocess.run(cmd, check=True, timeout=300)
        # join intro + card (re-encode once: safe across encoder settings, ~30 s CPU)
        tmp = out.with_suffix(".tmp.mp4")
        subprocess.run(["nice", "-n", "10", "ffmpeg", "-y", "-v", "error", "-i", str(intro), "-i", str(card_mp4),
                        "-filter_complex", "[0:v][0:a][1:v][1:a]concat=n=2:v=1:a=1[v][a]",
                        "-map", "[v]", "-map", "[a]", "-r", str(FPS),
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-movflags", "+faststart",
                        "-threads", "2", str(tmp)], check=True, timeout=600)
        os.replace(tmp, out)
    script["intro_sec"] = round(total, 1)
    return script
