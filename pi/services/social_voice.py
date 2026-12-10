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
BREAKING_STING = os.environ.get("JAFO_BREAKING_STING", "Here's what's coming across the radio right now.")
RED = (214, 32, 39)
BANNER_Y = 298          # covers the card's kind pill row and date line; the headline starts below (~466)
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
# The hook library. Short-form viewers decide in the first ~3 seconds, so every hook is an
# OPEN LOOP: it states something real and specific, then withholds the part the radio pays off.
# Built from the common short-form patterns (curiosity gap, pattern interrupt, specific numbers,
# direct "you" address, escalation, cold open) adapted for scanner news, where the promise has to
# be paid off by real audio and nothing may be invented. ~8-12 spoken words = about 3 seconds.
# Fields: id, name, template ({slots}), use = when it fits / what facts it needs, ex = a model line.
HOOKS = [
    {"id": "breaking", "name": "Breaking alert (only for breaking alerts)",
     "template": "Breaking news in {town}: {what is closed or affected}.",
     "use": "ONLY when told this is a breaking alert. Never for regular posts.",
     "ex": "Breaking news in Pharr: Expressway 83 is shut down near Cage."},
    {"id": "numbers", "name": "The body count of trucks",
     "template": "{N} {unit type} and {N2} {other}, all headed to one {place}.",
     "use": "Big response. Needs real unit counts from the notes.",
     "ex": "Eleven fire units and three ambulances, all headed to one wastewater plant in Elsa."},
    {"id": "why_trucks", "name": "The question everyone nearby asked",
     "template": "Why were {N} {fire trucks / police units} at {place} {when}?",
     "use": "Visible response people may have seen. Needs a count and a place or town.",
     "ex": "Why were eleven fire trucks at a wastewater plant in Elsa today?"},
    {"id": "escalation", "name": "It started as...",
     "template": "It started as {first report}. Then {what it became}.",
     "use": "Only when the notes show the incident grew or changed (car fire spread, alarm became a real fire, stop became a chase).",
     "ex": "It started as a car fire in Donna. Then it reached a home."},
    {"id": "cold_open", "name": "Staccato cold open",
     "template": "{time}, {place}, and the call is {thing}.",
     "use": "Any strong single event; set the scene like an anchor opening a segment.",
     "ex": "Ten this morning in north McAllen, and the call is a ruptured gas line."},
    {"id": "you_were_there", "name": "If you were there",
     "template": "If you were on {road / in town} {when}, this is why.",
     "use": "Road closures, crashes, heavy response on a named road or area people drive.",
     "ex": "If you drove Expressway 83 Monday morning, this is why."},
    {"id": "saw_the_lights", "name": "You saw the lights",
     "template": "You saw the lights in {town} {when}. Here's what the radio heard.",
     "use": "Any big visible response; good for night calls.",
     "ex": "You saw the lights in Weslaco this morning. Here's what crews heard."},
    {"id": "the_call", "name": "The first call",
     "template": "{time}. A call comes in: {what was reported}.",
     "use": "Any incident with a clear first report; present tense, like a countdown.",
     "ex": "One twenty-one p.m. A call comes in: a possible chlorine leak."},
    {"id": "nobody_knew", "name": "Before anyone knew",
     "template": "When the first crew pulled up {where}, they didn't know {the open question} yet.",
     "use": "When the outcome was uncertain at first (possible leak, possible entrapment, unknown cause). The open question must really have been open in the notes.",
     "ex": "When the first crew reached the Elsa plant, nobody knew if the chlorine was leaking."},
    {"id": "heads_up", "name": "Heads up, town",
     "template": "Heads up, {town}. {Specific thing} {when}.",
     "use": "Hazards and closures people should know about: gas leaks, spills, flooding, road closures.",
     "ex": "Heads up, McAllen. A gas line ruptured on North 24th this morning."},
    {"id": "didyouhear", "name": "Did you hear (withheld)",
     "template": "Did you hear what happened {at place / in town} {when}?",
     "use": "Fallback for anything; withholds the what entirely so the headline lands it.",
     "ex": "Did you hear what happened at the Elsa wastewater plant today?"},
    {"id": "ran", "name": "The chase",
     "template": "{Subject} decided to run, and {agency} wasn't far behind.",
     "use": "Pursuits, foot chases, fleeing a stop. Subject stays generic (the driver, a suspect).",
     "ex": "A driver decided to run from DPS tonight, and troopers weren't far behind."},
    {"id": "ordinary_until", "name": "An ordinary day, until",
     "template": "Just another {weekday} {time of day} on {road / in town}. Until {event}.",
     "use": "Crashes, fires and leaks that interrupted a normal routine.",
     "ex": "Just another Monday morning on Expressway 83. Until three vehicles collided."},
    {"id": "listen_close", "name": "Listen to the dispatcher",
     "template": "Listen to how fast {dispatch / crews} {did the thing}.",
     "use": "When the radio shows fast or calm professional work (units stacking up, quick knockdown, quick find).",
     "ex": "Listen to how fast Elsa crews locked down this plant."},
    {"id": "one_word", "name": "One word on the radio",
     "template": "One word on the radio in {town} {when}: {word}.",
     "use": "When a single dramatic word was really reported: entrapment, rollover, hazmat, pursuit, chlorine, evacuate.",
     "ex": "One word on the radio in Weslaco this morning: rollover."},
    {"id": "everyone_out", "name": "The outcome first",
     "template": "Everyone {made it out / is accounted for}. {But / Here's} how close {it got / it was}.",
     "use": "Only when the notes say everyone was accounted for / got out; never imply danger the notes don't show.",
     "ex": "Everyone in that Donna mobile home was accounted for. Here's how it unfolded."},
    {"id": "inside_the_radio", "name": "Inside the radio",
     "template": "This is what {N} {crews} heard on the radio {when} in {town}.",
     "use": "Any incident with lots of radio calls; promises insider access.",
     "ex": "This is what twenty Donna firefighters heard on the radio tonight."},
]

SYSTEM = """You write the first seconds of an Instagram Reel from JAFO, a local news account \
that listens to public emergency radio in the Rio Grande Valley of South Texas. The owner's voice \
reads a hook and a headline, then the real radio traffic plays. Viewers decide in about three \
seconds whether to keep watching, so the hook has to stop the scroll.

THE HOOK
- Pick the hook style from the library below that best fits the facts, fill its slots, and adapt \
the wording freely. Avoid the styles listed as recently used.
- Open a loop: say something real and specific (a number, a place, a time, a striking word) and \
withhold the part the radio and headline will pay off. Suspense comes from what you leave out, \
never from things you make up.
- 6 to 14 words, speakable in about three seconds. Lead with the strongest detail; no \
throat-clearing ("So,", "Okay,", "Breaking:"). No hashtags, emoji or exclamation marks.

VOICE AND TONE
Sound like a warm, conversational local TV news anchor talking to neighbors, not a movie trailer \
and not a robot. Full, natural sentences with contractions ("here's", "didn't", "we're"); no clipped \
fragment lists. Suspense comes from the anchor's tease ("and you'll want to hear how it ended"), not \
from drama words.
- Use the town. Local names make locals stop.

THE HEADLINE
- One or two short, conversational sentences, 10 to 24 words in all, the way an anchor tells \
viewers what happened and where ("Here's what we know: ..." or "Crews in Weslaco say ..."). \
It closes the hook's loop, adds facts the hook held back, and doesn't reuse the hook's key phrase. \
Leave out street numbers, unit numbers and minor details.

ACCURACY (overrides everything above)
Use only facts in the incident notes and keep each exactly as stated (counts, who did what, which \
vehicle rolled, whether a leak was "possible"). Don't add effects the notes don't mention (traffic \
backups, crowds, panic, danger, injuries, deaths, causes, charges). Never name or describe a private \
person (no names, ages with genders, plates, house numbers). For homes and residences, never say the \
street: use the town ("a home in Mission"). Streets are fine for highways, businesses and public places. Refer to people generically ("the \
driver", "a suspect", "the residents"). Say "today", "this morning", "tonight" only if it matches \
the times given. Write numbers and roads the way a person says them ("eleven", "Expressway 83"). \
For deaths, self-harm or children hurt, use only the calm styles (didyouhear, heads_up, \
inside_the_radio) and no suspense tricks.

HOOK LIBRARY
""" + "\n".join(f"- {h['id']} ({h['name']}): {h['template']} | when: {h['use']} | e.g. \"{h['ex']}\""
                for h in HOOKS)

SCHEMA = {"type": "object", "additionalProperties": False, "required": ["hook_style", "hook", "headline"],
          "properties": {"hook_style": {"type": "string", "enum": [h["id"] for h in HOOKS]},
                         "hook": {"type": "string"}, "headline": {"type": "string"}}}


BREAKING_SYSTEM = """You decide whether a live emergency-radio incident in the Rio Grande Valley is \
BREAKING NEWS for a local news account. Breaking means it is happening now and affects lots of \
people beyond those directly involved. Say yes only when the notes clearly show one of:
- an expressway / interstate / US highway / state highway (Expressway 83, I-2, I-69C, I-69E, US 77, \
US 281, SH 107, SH 495 and similar) shut down or lanes closed or blocked;
- a section of a city closed or blocked off (multiple blocks, a neighborhood, a major road through town);
- a mass-impact event: evacuation or shelter-in-place, hazmat/chemical or gas release with evacuation, \
explosion, multi-alarm fire, mass casualty or multiple victims, active shooter, school lockdown, \
derailment, aircraft down, widespread flooding, major water or power outage.
Say no for: a single crash or fire that only blocks a lane briefly or is already clearing, routine \
traffic stops, alarms, medical calls, anything sensitive (deaths, self-harm, children hurt), and \
anything the notes only hint at. Being wrong in public is worse than being late.
banner_line: if yes, 4-9 words for an on-screen strip stating the impact, e.g. "Expressway 83 \
eastbound closed at Ware Road" or "Evacuations near 10th and Nolana". Facts only, no private addresses."""

BREAKING_SCHEMA = {"type": "object", "additionalProperties": False,
                   "required": ["breaking", "category", "reason", "banner_line"],
                   "properties": {"breaking": {"type": "boolean"},
                                  "category": {"type": "string", "enum": ["highway_closure", "city_closure", "mass_impact", "none"]},
                                  "reason": {"type": "string"}, "banner_line": {"type": "string"}}}


def _notes(it: dict, info: dict | None = None) -> str:
    return "\n".join([
        f"Now (local): {_when_words(int(datetime.now(TZ).timestamp()))}",
        f"First heard: {_when_words(it.get('first_at'))}; last radio traffic: {_when_words(it.get('last_at'))}",
        f"Status: {it.get('status')}; closed: {it.get('closed')}",
        f"Kind: {it.get('kind')}; type: {it.get('type') or ''}; severity: {it.get('severity') or ''}",
        f"Headline: {(info or {}).get('title') or it.get('title')}",
        f"Town: {it.get('city') or 'not stated'}; location: {it.get('location') or 'not stated'}",
        f"Summary: {it.get('summary') or ''}",
        f"Units: {json.dumps(it.get('units') or {})}; radio calls: {it.get('calls')}",
        f"Latest radio line: {(it.get('last_line') or {}).get('text') or ''}",
    ])


def judge_breaking(it: dict) -> dict:
    import anthropic
    resp = anthropic.Anthropic().messages.create(
        model=SCRIPT_MODEL, max_tokens=3000, system=BREAKING_SYSTEM,
        messages=[{"role": "user", "content": _notes(it)}],
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": BREAKING_SCHEMA}},
    )
    if resp.stop_reason in ("refusal", "max_tokens"):
        return {"breaking": False, "category": "none", "reason": f"judge stop {resp.stop_reason}", "banner_line": ""}
    return json.loads(next((b.text for b in resp.content if b.type == "text"), "{}"))


BREAKING_NOTE = """
THIS IS A BREAKING ALERT (it is happening right now and affects a lot of people). Use hook_style \
"breaking". The hook starts with "Breaking news" and says plainly what is closed or affected and \
where ("Breaking news in Pharr: Expressway 83 is shut down near Cage."). No tease, no suspense \
tricks; urgency comes from the facts. The headline adds what crews are doing. Only tell people to avoid \
the area or find another route if the notes say officials asked for that. Impact on screen: {banner}"""


def _when_words(ts: int | None) -> str:
    if not ts:
        return "unknown"
    t = datetime.fromtimestamp(ts, TZ)
    return t.strftime("%A %-I:%M %p")


def write_script(it: dict, info: dict, recent_styles: list[str] | None = None,
                 breaking: dict | None = None) -> dict:
    """it = /api/live/incidents list item, info = share.json, recent_styles = hook styles used by
    the last few posts (so the feed doesn't open the same way twice in a row)."""
    import anthropic
    recent = [s for s in (recent_styles or []) if s][-4:]
    notes = "\n".join([
        f"Now (local): {_when_words(int(datetime.now(TZ).timestamp()))}",
        f"First heard: {_when_words(it.get('first_at'))}; last radio traffic: {_when_words(it.get('last_at'))}",
        f"Kind: {it.get('kind')}; type: {it.get('type') or ''}; severity: {it.get('severity') or ''}",
        f"Headline: {info.get('title') or it.get('title')}",
        f"Town: {it.get('city') or 'not stated'}; location: {it.get('location') or 'not stated'}",
        f"Summary: {it.get('summary') or ''}",
        f"Units: {json.dumps(it.get('units') or {})}; radio calls: {it.get('calls')}",
        f"Latest radio line: {(it.get('last_line') or {}).get('text') or ''}",
        f"Recently used hook styles (avoid): {', '.join(recent) or 'none'}",
    ]) + (BREAKING_NOTE.format(banner=breaking.get("banner_line", "")) if breaking else "")
    client = anthropic.Anthropic()
    out = None
    for _ in range(2):           # one retry if the hook runs long
        resp = client.messages.create(
            model=SCRIPT_MODEL, max_tokens=4000,
            system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": notes}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
        )
        if resp.stop_reason in ("refusal", "max_tokens"):
            raise RuntimeError(f"script: stop_reason {resp.stop_reason}")
        out = json.loads(next((b.text for b in resp.content if b.type == "text"), "{}"))
        if len(out.get("hook", "").split()) <= 13:
            break
        notes += "\nYour last hook was too long. Keep it to 12 words or fewer."
    out["sting"] = BREAKING_STING if breaking else STINGS[int(it.get("id") or 0) % len(STINGS)]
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
    norm = lambda t: "".join(ch for ch in (t or "").lower() if ch.isalnum())   # "Drew Too" ~ "DrewToo v1"
    for x in voices:
        if x.get("voice_id") == v or norm(x.get("name")) == norm(v):
            _voice_id = x["voice_id"]
            return _voice_id
    for x in voices:
        if norm(x.get("name")).startswith(norm(v)):
            _voice_id = x["voice_id"]
            return _voice_id
    raise RuntimeError(f"no ElevenLabs voice named {v!r} (have: {', '.join(x.get('name', '') for x in voices)})")


# hook: a little less stable / more style = more tension in the read; headline: steady anchor read
READS = {"hook": {"stability": 0.42, "similarity_boost": 0.85, "style": 0.3, "use_speaker_boost": True},
         "anchor": {"stability": 0.5, "similarity_boost": 0.85, "style": 0.25, "use_speaker_boost": True}}


def speak(text: str, voice: str = "eleven", read: str = "anchor") -> Path:
    """TTS one line -> cached audio file. voice: 'eleven' (Drew Too) or 'piper' (stand-in)."""
    VOICE_CACHE.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(f"{voice}|{ELEVEN_VOICE}|{ELEVEN_MODEL}|{read}|{text}".encode()).hexdigest()[:16]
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
            "voice_settings": READS.get(read, READS["anchor"]),
        }, timeout=120)
        out.write_bytes(audio)
    return out


def speak_take(script: dict, voice: str = "eleven") -> tuple[Path, float]:
    """Read hook + headline + sting as ONE take, so the delivery flows like an anchor read instead
    of three separately generated clips stitched together. Returns (audio, seconds when the
    headline starts) so the hook screen can hand over to the story card on the right word."""
    hook, head, sting = script["hook"].strip(), script["headline"].strip(), script["sting"].strip()
    VOICE_CACHE.mkdir(parents=True, exist_ok=True)
    if voice == "piper":                       # stand-in: no timestamps, stitch three clips
        parts = [speak(hook, voice), speak(head, voice), speak(sting, voice)]
        out = VOICE_CACHE / ("take-" + hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:16] + ".wav")
        if not out.exists():
            subprocess.run(["ffmpeg", "-y", "-v", "error", *sum((["-i", str(p)] for p in parts), []),
                            "-filter_complex", "".join(f"[{i}:a]apad=pad_dur={GAP}[p{i}];" for i in range(3))
                            + "[p0][p1][p2]concat=n=3:v=0:a=1", str(out)], check=True)
        return out, _dur(parts[0]) + GAP
    text = f'{hook} <break time="0.45s" /> {head} <break time="0.4s" /> {sting}'
    key = hashlib.sha1(f"take|{ELEVEN_VOICE}|{ELEVEN_MODEL}|{text}".encode()).hexdigest()[:16]
    out, meta = VOICE_CACHE / f"take-{key}.mp3", VOICE_CACHE / f"take-{key}.json"
    if not (out.exists() and meta.exists()):
        import base64
        r = json.loads(_eleven("POST", f"/v1/text-to-speech/{voice_id()}/with-timestamps?output_format=mp3_44100_128", {
            "text": text, "model_id": ELEVEN_MODEL, "voice_settings": READS["anchor"],
        }, timeout=180))
        al = r.get("alignment") or r.get("normalized_alignment") or {}
        chars = "".join(al.get("characters") or [])
        starts = al.get("character_start_times_seconds") or []
        i = chars.find(head[:24])
        split = (starts[i] - 0.12) if i > 0 and i < len(starts) else None
        out.write_bytes(base64.b64decode(r["audio_base64"]))
        meta.write_text(json.dumps({"split": split}))
    split = json.loads(meta.read_text()).get("split")
    if not split:                              # no alignment: estimate from character share
        split = _dur(out) * len(hook) / max(1, len(hook) + len(head) + len(sting)) + 0.3
    return out, float(split)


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


def breaking_banner(out: Path, line: str = "") -> Path:
    """Full-width red BREAKING NEWS strip (1080 x 84) with the impact line on a darker second row
    (+ 64 px) when given. PNG with alpha."""
    h = 84 + (64 if line else 0)
    im = Image.new("RGBA", (W, h), RED + (255,))
    d = ImageDraw.Draw(im)
    d.rectangle((0, 0, W, 5), fill=(255, 255, 255, 255))
    d.text((80, 14), "BREAKING NEWS", font=_font("BricolageGrotesque-wght-800.ttf", 54), fill=(255, 255, 255, 255))
    if line:
        d.rectangle((0, 84, W, h), fill=(120, 12, 18, 255))
        size = 36
        fl = _font("PublicSans-wght-700.ttf", size)
        while size > 24 and d.textlength(line, font=fl) > W - 160:
            size -= 2
            fl = _font("PublicSans-wght-700.ttf", size)
        d.text((80, 84 + (64 - size) // 2 - 2), line, font=fl, fill=(255, 255, 255, 255))
    im.save(out)
    return out


def banner_only(card_mp4: Path, out: Path):
    """The card video with the red banner over it (used when there's no spoken lead-in)."""
    with tempfile.TemporaryDirectory(prefix="jafo-brk-") as td:
        b = breaking_banner(Path(td) / "b.png")
        subprocess.run(["nice", "-n", "10", "ffmpeg", "-y", "-v", "error", "-i", str(card_mp4), "-i", str(b),
                        "-filter_complex", f"[0:v][1:v]overlay=0:{BANNER_Y}[v]", "-map", "[v]", "-map", "0:a",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p",
                        "-c:a", "copy", "-movflags", "+faststart", "-threads", "2", str(out)],
                       check=True, timeout=600)


def hook_frame(hook: str, kind: str, region_name: str, out: Path, breaking: dict | None = None):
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
    d.text((80, H - 300), "Live radio traffic, coming up" if breaking else "Real radio traffic, coming up",
           font=_font("PublicSans-wght-600.ttf", 38), fill=INK2)
    if breaking:
        b = Image.open(breaking_banner(out.with_suffix(".banner.png"), breaking.get("banner_line", ""))).convert("RGBA")
        im.paste(b, (0, BANNER_Y), b)
    im.save(out)


CARD = (19, 26, 41)


def upnext_frame(card_png: Path, sting: str, n_calls: int, out: Path, breaking: dict | None = None):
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
    if breaking:
        b = Image.open(breaking_banner(out.with_suffix(".banner.png"), breaking.get("banner_line", ""))).convert("RGBA")
        im.paste(b, (0, BANNER_Y), b)
    im.save(out)


# ---- 4. assemble -----------------------------------------------------------------------
def build_reel(it: dict, info: dict, card_png: Path, card_mp4: Path, out: Path,
               region_name: str, voice: str = "eleven", script: dict | None = None,
               recent_styles: list[str] | None = None, breaking: dict | None = None) -> dict:
    """Write `out` = spoken intro + share-card video. Returns the script used."""
    script = script or write_script(it, info, recent_styles, breaking)
    take, t_hook = speak_take(script, voice)
    XF = 0.35                                    # hook screen -> story card crossfade
    t_hook = max(t_hook, 1.5)
    total = _dur(take) + 0.6                     # a breath before the radio starts
    with tempfile.TemporaryDirectory(prefix="jafo-reel-") as td:
        td = Path(td)
        hook_png = td / "hook.png"
        hook_frame(script["hook"], it.get("kind") or "other", region_name, hook_png, breaking)
        story_png = td / "story.png"
        upnext_frame(card_png, script["sting"], int(info.get("clips") or 0), story_png, breaking)
        flt = [
            # voice: one take, levelled, soft 0.25 s fade at the very end, then a short breath
            "[2:a]aresample=48000,aformat=channel_layouts=stereo,loudnorm=I=-16:TP=-1.5:LRA=11,"
            f"aresample=48000,apad=pad_dur=0.6,atrim=0:{total:.3f},"
            f"afade=t=out:st={max(0.0, total - 0.85):.3f}:d=0.25[aout]",
            f"[0:v]scale={W}:{H},setsar=1,fps={FPS},trim=0:{t_hook + XF / 2:.3f},setpts=PTS-STARTPTS[v0]",
            f"[1:v]scale={W}:{H},setsar=1,fps={FPS},trim=0:{total - t_hook + XF:.3f},setpts=PTS-STARTPTS[v1]",
            f"[v0][v1]xfade=transition=fade:duration={XF}:offset={max(0.1, t_hook - XF / 2):.3f},format=yuv420p[vout]",
        ]
        parts = [take]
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
        join_in, join_f = [], "[0:v][0:a][1:v][1:a]concat=n=2:v=1:a=1[v][a]"
        if breaking:    # banner stays on through the radio traffic
            join_in = ["-i", str(breaking_banner(td / "banner.png", breaking.get("banner_line", "")))]
            join_f = (f"[1:v][2:v]overlay=0:{BANNER_Y}[cv];"
                      "[0:v][0:a][cv][1:a]concat=n=2:v=1:a=1[v][a]")
        subprocess.run(["nice", "-n", "10", "ffmpeg", "-y", "-v", "error", "-i", str(intro), "-i", str(card_mp4),
                        *join_in, "-filter_complex", join_f,
                        "-map", "[v]", "-map", "[a]", "-r", str(FPS),
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-movflags", "+faststart",
                        "-threads", "2", str(tmp)], check=True, timeout=600)
        os.replace(tmp, out)
    script["intro_sec"] = round(total, 1)
    script["hook_ends"] = round(t_hook, 2)
    return script
