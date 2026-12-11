#!/usr/bin/env python3
"""
jafo-transcriber — local-first faster-whisper, optional Groq fallback.

Default behavior: every call gets transcribed locally with faster-whisper-base
(int8, 2 cpu threads). The transcript stays on the Pi until the uploader
ships it to jafo.live alongside the audio. The hub's cloud transcriber acts
as a backup-of-backup for calls that arrive without a transcript.

Set JAFO_TRANSCRIBE_GROQ_FALLBACK=true in .env to use Groq when the local
engine fails (rare — model is robust). Off by default to keep edges
self-contained, no API keys at the edge, predictable monthly spend.
"""

from __future__ import annotations

import csv
import io
import os
import re
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

from common import (
    CALLS_DIR, DATA_DIR, GROQ_API_KEY, db_connect, setup_logging,
)

log = setup_logging("jafo-transcriber")

GROQ_MODEL = "whisper-large-v3-turbo"
# faster-whisper size, env-tunable. base = light/fast (safe on a 4GB box but weak
# on Spanish); small = much better bilingual EN/ES, ~3x RAM + ~2-3x slower (fine on
# an 8GB box). medium/large need more RAM+cores than this hardware has.
LOCAL_MODEL_NAME = os.environ.get("JAFO_LOCAL_WHISPER_MODEL", "base").strip()
LOCAL_COMPUTE = os.environ.get("JAFO_LOCAL_WHISPER_COMPUTE", "int8").strip()
LOCAL_CPU_THREADS = int(os.environ.get("JAFO_LOCAL_WHISPER_THREADS", "2"))  # bump to 4 on a 4-vCPU box
POLL_INTERVAL_SEC = 10
BATCH_SIZE = 5

# --- Groq cost controls (hub) -------------------------------------------------
# Groq bills every request as at least 10 s of audio and ~70% of radio calls are
# shorter, so:
#  * JAFO_TRANSCRIBE_LOCAL_TAGS: talkgroup Tags (RR "Tag" column, comma list) that
#    never go to Groq; a separate thread runs them through local faster-whisper
#    (JAFO_LOCAL_WHISPER_MODEL). Hub: "Transportation,Public Works,Utilities,Schools".
#  * JAFO_GROQ_BATCH_MAX > 1: calls from the SAME talkgroup are silence-trimmed and
#    stitched into one request (GAP seconds of silence between them), then split
#    back by word timestamps. A group goes out when it has BATCH_MAX calls,
#    BATCH_AUDIO_SEC of audio, or its oldest call has waited BATCH_WAIT_SEC.
LOCAL_TAGS = {t.strip().lower() for t in os.environ.get("JAFO_TRANSCRIBE_LOCAL_TAGS", "").split(",") if t.strip()}
#  * JAFO_TRANSCRIBE_SKIP_TAGS (edges): don't transcribe these at all; the uploader
#    ships them untranscribed after 90 s and the hub's local worker does them.
SKIP_TAGS = {t.strip().lower() for t in os.environ.get("JAFO_TRANSCRIBE_SKIP_TAGS", "").split(",") if t.strip()}
GROQ_BATCH_MAX = max(1, int(os.environ.get("JAFO_GROQ_BATCH_MAX", "1")))
GROQ_BATCH_WAIT_SEC = float(os.environ.get("JAFO_GROQ_BATCH_WAIT_SEC", "30"))
GROQ_BATCH_AUDIO_SEC = float(os.environ.get("JAFO_GROQ_BATCH_AUDIO_SEC", "90"))
GROQ_BATCH_GAP_SEC = float(os.environ.get("JAFO_GROQ_BATCH_GAP_SEC", "2.0"))
_SR = 16000

GROQ_FALLBACK_ENABLED = os.environ.get("JAFO_TRANSCRIBE_GROQ_FALLBACK", "").strip().lower() in ("1", "true", "yes")
# Primary backend: "local" (default) tries faster-whisper first; "groq" tries
# Groq's hosted Whisper first and falls back to local on Groq errors. "groq"
# is what you want on a cloud node with the Groq paid tier — it's an order of
# magnitude faster than local CPU inference.
TRANSCRIBE_BACKEND = os.environ.get("JAFO_TRANSCRIBE_BACKEND", "local").strip().lower()
if TRANSCRIBE_BACKEND not in ("local", "groq"):
    TRANSCRIBE_BACKEND = "local"
# Backlog-driven auto-escalation: when JAFO_TRANSCRIBE_GROQ_THRESHOLD > 0 and
# the pending-call count rises above it, the transcriber temporarily routes
# through Groq to catch up — then drops back to the configured primary once
# the backlog clears. Useful on the Pi where local CPU is fine for steady
# state but falls behind during burst activity. 0 (default) = disabled.
TRANSCRIBE_GROQ_THRESHOLD = max(0, int(os.environ.get("JAFO_TRANSCRIBE_GROQ_THRESHOLD", "0")))
_groq_override_active = False  # mutated by main() before each batch

# News-grade re-transcription (HUB ONLY). When JAFO_NEWS_RETRANSCRIBE=true, kept
# calls that arrived with a weak edge-model transcript get re-run through Groq
# large-v3-turbo so the news pipeline is built on the best possible text. The
# original (edge) transcript is preserved in transcript_original. Runs at low
# priority — only when the primary pending queue is empty — and re-nulls
# incident_json so the enricher re-extracts from the upgraded transcript.
NEWS_RETRANSCRIBE = os.environ.get("JAFO_NEWS_RETRANSCRIBE", "").strip().lower() in ("1", "true", "yes")
NEWS_RETRANSCRIBE_BATCH = 3
NEWS_RETRANSCRIBE_MIN_SPEECH = 1.0   # seconds of detected speech to bother upgrading
# Hard age bound — only upgrade RECENT calls. Without this the candidate query
# would eventually walk the entire historical corpus during idle periods,
# blowing up Groq cost and re-enriching everything. News only needs ~last day.
NEWS_RETRANSCRIBE_MAX_AGE_SEC = int(os.environ.get("JAFO_NEWS_RETRANSCRIBE_MAX_AGE_SEC", str(24 * 3600)))

# Whisper context prompt — primes the model for our domain. Loading it with
# real local place/agency names biases the decoder toward correct spellings of
# Rio Grande Valley cities and streets instead of phonetic guesses.
# Proper nouns only. Whisper treats the prompt as "previous text" and, on weak or
# near-silent audio, echoes it back: the old "Common terms: dispatch, copy, ..."
# list came back as "Common terms." in ~13% of transcripts (Dec 2026). Generic
# radio words don't need priming; place/agency spellings do.
INITIAL_PROMPT = (
    "Police, fire and EMS radio in the Rio Grande Valley, Texas: McAllen, Edinburg, Pharr, "
    "Mission, San Juan, Alamo, Donna, Weslaco, Mercedes, Hidalgo, Alton, Palmview, Penitas, "
    "La Joya, Brownsville, Harlingen, San Benito, Los Fresnos, Rio Grande City, Roma, "
    "Raymondville. Expressway 83, Expressway 281, Military Highway, Ware Road, Nolana, "
    "Bicentennial, 23rd Street, 10th Street, Pecan, Trenton, Dove. HCSO, MPD, DPS, "
    "Border Patrol, McAllen Fire, Hidalgo EMS."
)
# Belt and braces for prompt echoes that still slip through.
_ECHO = re.compile(r"\b(?:Common terms|Common terms:)[.,:]?\s*", re.I)


def _scrub(text: str) -> str:
    return re.sub(r"\s{2,}", " ", _ECHO.sub("", text or "")).strip(" ,")


# -----------------------------------------------------------------------------
# Local backend (faster-whisper) — lazy-loaded
# -----------------------------------------------------------------------------
_local_model = None

def get_local_model():
    global _local_model
    if _local_model is not None:
        return _local_model
    log.info("Loading local faster-whisper '%s' (%s, %d threads)...",
             LOCAL_MODEL_NAME, LOCAL_COMPUTE, LOCAL_CPU_THREADS)
    from faster_whisper import WhisperModel
    _local_model = WhisperModel(
        LOCAL_MODEL_NAME,
        device="cpu",
        compute_type=LOCAL_COMPUTE,
        cpu_threads=LOCAL_CPU_THREADS,
        num_workers=1,
    )
    log.info("Local model ready.")
    return _local_model


def transcribe_via_local(opus_path: Path) -> tuple[str, str, dict]:
    """Returns (text, model_label, meta). Auto-detects language.

    meta = {confidence: mean segment avg_logprob, no_speech: max segment
    no_speech_prob, lang: detected language}. The threshold params below drop
    hallucinated segments (the "25-25-25..." repeat loops and confident-nonsense
    Whisper invents from noise) rather than emitting them as fake text.
    """
    model = get_local_model()
    segments, info = model.transcribe(
        str(opus_path),
        beam_size=1,                # fastest
        language=None,              # auto: EN or ES
        initial_prompt=INITIAL_PROMPT,
        vad_filter=False,           # processor.py already VAD-filtered
        temperature=0.0,
        condition_on_previous_text=False,   # stops repeat-loop hallucinations
        compression_ratio_threshold=2.4,    # drop gibberish-dense segments
        log_prob_threshold=-1.0,             # drop low-confidence segments
        no_speech_threshold=0.6,             # drop silence/noise segments
    )
    seg_list = list(segments)
    text = " ".join(seg.text.strip() for seg in seg_list).strip()
    logprobs = [s.avg_logprob for s in seg_list if s.avg_logprob is not None]
    nospeech = [s.no_speech_prob for s in seg_list if s.no_speech_prob is not None]
    meta = {
        "confidence": (sum(logprobs) / len(logprobs)) if logprobs else None,
        "no_speech":  max(nospeech) if nospeech else None,
        "lang":       info.language,
    }
    label = f"faster-whisper-{LOCAL_MODEL_NAME}/{info.language}"
    return _scrub(text), label, meta


# -----------------------------------------------------------------------------
# Groq backend
# -----------------------------------------------------------------------------
def make_groq_client():
    if not GROQ_API_KEY:
        return None
    from groq import Groq
    # max_retries=0 — we want immediate failure on 429 so we can fall through
    # to local. Default SDK retries with Retry-After (~45s) which would defeat
    # the point of the fallback.
    return Groq(api_key=GROQ_API_KEY, max_retries=0)


def transcribe_via_groq(client, opus_path: Path) -> tuple[str, str, dict]:
    """Returns (text, model_label, meta). verbose_json carries per-segment
    avg_logprob / no_speech_prob — we parse it for the confidence gate instead
    of discarding it."""
    with open(opus_path, "rb") as f:
        result = client.audio.transcriptions.create(
            file=(opus_path.name, f.read()),
            model=GROQ_MODEL,
            prompt=INITIAL_PROMPT,
            response_format="verbose_json",
            temperature=0.0,
        )
    # Groq returns a pydantic-ish object; segments may be dicts or attr objects.
    segs = getattr(result, "segments", None) or []
    def _g(s, k):
        return s.get(k) if isinstance(s, dict) else getattr(s, k, None)
    logprobs = [_g(s, "avg_logprob") for s in segs if _g(s, "avg_logprob") is not None]
    nospeech = [_g(s, "no_speech_prob") for s in segs if _g(s, "no_speech_prob") is not None]
    meta = {
        "confidence": (sum(logprobs) / len(logprobs)) if logprobs else None,
        "no_speech":  max(nospeech) if nospeech else None,
        "lang":       getattr(result, "language", None),
    }
    return _scrub(result.text or ""), GROQ_MODEL, meta


# -----------------------------------------------------------------------------
# Routing + stitched Groq batches
# -----------------------------------------------------------------------------
_tags: dict[int, str] = {}
_tags_at = 0.0


def tg_tag(talkgroup) -> str:
    """RR 'Tag' (lower-case) for a talkgroup id, from every talkgroups*.csv in
    DATA_DIR/config. Reloaded every 10 min. Unknown -> ''."""
    global _tags, _tags_at
    if time.time() - _tags_at > 600:
        m: dict[int, str] = {}
        for f in sorted((DATA_DIR / "config").glob("talkgroups*.csv")):
            try:
                for r in csv.DictReader(open(f, newline="", encoding="utf-8", errors="replace")):
                    try:
                        m.setdefault(int(r.get("Decimal") or 0), (r.get("Tag") or "").strip().lower())
                    except ValueError:
                        pass
            except OSError:
                pass
        _tags, _tags_at = m, time.time()
    try:
        return _tags.get(int(talkgroup or 0), "")
    except (TypeError, ValueError):
        return ""


def tg_ids(tags: set[str]) -> list[int]:
    """Talkgroup ids whose Tag is in `tags`."""
    if not tags:
        return []
    tg_tag(0)   # (re)load the map
    return sorted(i for i, t in _tags.items() if t in tags)


def _trimmed_pcm(path: Path) -> bytes:
    """16 kHz mono s16 PCM with leading/trailing silence removed."""
    af = ("silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.15,areverse,"
          "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.25,areverse")
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-af", af, "-ac", "1",
                           "-ar", str(_SR), "-f", "s16le", "-"],
                          capture_output=True, check=True, timeout=60).stdout


def transcribe_batch_via_groq(client, paths: list[Path]) -> list[tuple[str, str, dict]]:
    """One Groq request for several calls. Returns (text, model, meta) per path,
    in order. Raises on any API/decode problem (caller falls back per call)."""
    buf = bytearray()
    spans: list[tuple[float, float] | None] = []
    gap = b"\0\0" * int(_SR * GROQ_BATCH_GAP_SEC)
    for p in paths:
        a = _trimmed_pcm(p)
        if len(a) < _SR * 2 * 0.2:          # <0.2 s of sound left: nothing to say
            spans.append(None)
            continue
        if buf:
            buf += gap
        st = len(buf) / 2 / _SR
        buf += a
        spans.append((st, len(buf) / 2 / _SR))
    out: list[tuple[str, str, dict]] = [("", GROQ_MODEL, {}) for _ in paths]
    if not buf:
        return out
    w = io.BytesIO()
    with wave.open(w, "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(_SR); wf.writeframes(bytes(buf))
    flac = subprocess.run(["ffmpeg", "-v", "error", "-f", "wav", "-i", "-", "-c:a", "flac", "-f", "flac", "-"],
                          input=w.getvalue(), capture_output=True, check=True, timeout=60).stdout
    res = client.audio.transcriptions.create(
        file=("batch.flac", flac), model=GROQ_MODEL, prompt=INITIAL_PROMPT,
        response_format="verbose_json", timestamp_granularities=["word", "segment"],
        temperature=0.0,
    )
    d = res.model_dump() if hasattr(res, "model_dump") else dict(res)
    words, segs = d.get("words") or [], d.get("segments") or []
    if segs and not words:
        raise RuntimeError("batch response had no word timestamps")
    slack = 0.3

    def nearest(t0: float, t1: float):
        mid, best, bd = (t0 + t1) / 2, None, 9e9
        for i, sp in enumerate(spans):
            if not sp:
                continue
            dd = 0.0 if sp[0] - slack <= mid <= sp[1] + slack else min(abs(mid - sp[0]), abs(mid - sp[1]))
            if dd < bd:
                bd, best = dd, i
        return best

    texts: list[list[str]] = [[] for _ in paths]
    for wd in words:
        i = nearest(float(wd["start"]), float(wd["end"]))
        if i is not None:
            texts[i].append(str(wd["word"]).strip())
    lps: list[list[float]] = [[] for _ in paths]
    nss: list[list[float]] = [[] for _ in paths]
    for sg in segs:
        for i, sp in enumerate(spans):
            if sp and sg["start"] < sp[1] and sg["end"] > sp[0]:
                if sg.get("avg_logprob") is not None:
                    lps[i].append(sg["avg_logprob"])
                if sg.get("no_speech_prob") is not None:
                    nss[i].append(sg["no_speech_prob"])
    lang = d.get("language")
    for i in range(len(paths)):
        out[i] = (_scrub(" ".join(t for t in texts[i] if t)), GROQ_MODEL, {
            "confidence": (sum(lps[i]) / len(lps[i])) if lps[i] else None,
            "no_speech": max(nss[i]) if nss[i] else None,
            "lang": lang,
        })
    return out


# -----------------------------------------------------------------------------
# DB
# -----------------------------------------------------------------------------
def _tg_filter(only: list[int] | None, exclude: list[int] | None) -> tuple[str, list]:
    if only is not None:
        return f"AND talkgroup IN ({','.join('?' * len(only)) or 'NULL'})", list(only)
    if exclude:
        return f"AND talkgroup NOT IN ({','.join('?' * len(exclude))})", list(exclude)
    return "", []


def get_pending_calls(conn, limit: int, only: list[int] | None = None, exclude: list[int] | None = None):
    flt, args = _tg_filter(only, exclude)
    cur = conn.execute(f"""
        SELECT id, opus_path, talkgroup, talkgroup_tag, duration_sec,
               COALESCE(uploaded_at, processed_at, start_time) AS arrived
        FROM calls
        WHERE status = 'kept'
          AND audio_deleted = 0
          AND opus_path IS NOT NULL
          AND transcript IS NULL
          AND transcript_error IS NULL
          {flt}
        ORDER BY processed_at ASC
        LIMIT ?
    """, (*args, limit))
    return cur.fetchall()


def get_news_retranscribe_candidates(conn, limit: int, exclude: list[int] | None = None):
    """HUB-only: kept calls with a weak (non-large-v3) transcript and enough
    speech to be worth upgrading, that haven't already been upgraded. Newest
    first — recent calls are the ones that feed live news."""
    flt, args = _tg_filter(None, exclude)
    cur = conn.execute(f"""
        SELECT id, opus_path, talkgroup_tag, duration_sec
        FROM calls
        WHERE status = 'kept'
          AND audio_deleted = 0
          AND opus_path IS NOT NULL
          AND transcript IS NOT NULL
          AND transcript_original IS NULL
          AND (transcript_model IS NULL OR transcript_model NOT LIKE 'whisper-large-v3%')
          AND COALESCE(speech_sec, duration_sec, 0) >= ?
          AND start_time >= ?
          {flt}
        ORDER BY start_time DESC
        LIMIT ?
    """, (NEWS_RETRANSCRIBE_MIN_SPEECH, int(time.time()) - NEWS_RETRANSCRIBE_MAX_AGE_SEC, *args, limit))
    return cur.fetchall()


# -----------------------------------------------------------------------------
# Main loop
# -----------------------------------------------------------------------------
def transcribe_one(groq_client, opus_path: Path) -> tuple[str, str, dict]:
    """Backend-selected primary; falls back to the other on errors.
    Returns (text, model_label, meta)."""
    use_groq_primary = (
        (TRANSCRIBE_BACKEND == "groq" and groq_client is not None)
        or (_groq_override_active and groq_client is not None)
    )
    if use_groq_primary:
        try:
            return transcribe_via_groq(groq_client, opus_path)
        except Exception as e:
            log.warning("Groq transcribe failed (%s: %s) — falling back to local",
                        type(e).__name__, str(e)[:120])
            return transcribe_via_local(opus_path)
    # local primary (default): try faster-whisper, optional Groq fallback on err
    try:
        return transcribe_via_local(opus_path)
    except Exception as e:
        log.warning("Local transcribe raised (%s: %s)", type(e).__name__, str(e)[:120])
        if groq_client is not None and GROQ_FALLBACK_ENABLED:
            log.info("falling back to Groq")
            return transcribe_via_groq(groq_client, opus_path)
        raise


def retranscribe_news_batch(conn, groq_client) -> int:
    """HUB-only news upgrade. Re-run weak transcripts through Groq large-v3,
    preserving the original and re-queuing the call for enrichment. Returns the
    number upgraded this batch. Best-effort: any single failure is logged and
    skipped without disturbing the call's existing transcript."""
    if not (NEWS_RETRANSCRIBE and groq_client is not None):
        return 0
    try:
        cands = get_news_retranscribe_candidates(conn, NEWS_RETRANSCRIBE_BATCH, tg_ids(LOCAL_TAGS | SKIP_TAGS))
    except Exception as e:
        log.warning("news-retranscribe query failed: %s", e)
        return 0
    n = 0
    for call in cands:
        opus_full = CALLS_DIR / call["opus_path"]
        if not opus_full.exists():
            continue
        try:
            text, model_used, meta = transcribe_via_groq(groq_client, opus_full)
            if not text:
                # Mark it tried, or it is re-sent to Groq every few seconds forever
                # (this was ~2,900 wasted requests a day).
                conn.execute("UPDATE calls SET transcript_original = COALESCE(transcript_original, transcript), "
                             "transcript_original_model = COALESCE(transcript_original_model, transcript_model) "
                             "WHERE id = ?", (call["id"],))
                conn.commit()
                continue
            # Preserve the edge transcript and install the large-v3 upgrade.
            # We do NOT re-null the enrichment: the news script reads the
            # (now-better) transcript directly, and keeping the existing
            # incident_json avoids flooding the enricher with thousands of
            # re-enrichment jobs (which previously stalled the whole feed).
            conn.execute("""
                UPDATE calls
                SET transcript_original       = COALESCE(transcript_original, transcript),
                    transcript_original_model = COALESCE(transcript_original_model, transcript_model),
                    transcript = ?, transcript_model = ?,
                    transcript_confidence = ?, transcript_no_speech = ?, transcript_lang = ?
                WHERE id = ?
            """, (text, model_used,
                  meta.get("confidence"), meta.get("no_speech"), meta.get("lang"),
                  call["id"]))
            conn.commit()
            n += 1
            log.info("UPGRADE id=%s tag=%s → %s: %s",
                     call["id"], call["talkgroup_tag"], model_used,
                     text[:60] + ("..." if len(text) > 60 else ""))
        except Exception as e:
            log.warning("news-retranscribe id=%s failed (%s) — keeping original",
                        call["id"], str(e)[:100])
    return n


def _pending_count(conn) -> int:
    """How many kept calls still need a transcript (audio not yet expired)."""
    cur = conn.execute("""
        SELECT COUNT(*) FROM calls
        WHERE status = 'kept' AND audio_deleted = 0 AND transcript IS NULL
    """)
    return cur.fetchone()[0]


def main() -> None:
    global _groq_override_active
    # Build the Groq client when ANY mode would need it: primary=groq, legacy
    # local-primary fallback flag, or backlog auto-escalation threshold.
    needs_groq = (
        TRANSCRIBE_BACKEND == "groq"
        or GROQ_FALLBACK_ENABLED
        or TRANSCRIBE_GROQ_THRESHOLD > 0
    )
    groq_client = make_groq_client() if needs_groq else None
    if TRANSCRIBE_BACKEND == "groq" and groq_client is None:
        log.warning("JAFO_TRANSCRIBE_BACKEND=groq but GROQ_API_KEY not set — silently downgrading to local.")
    if GROQ_FALLBACK_ENABLED and groq_client is None and TRANSCRIBE_BACKEND != "groq":
        log.warning("JAFO_TRANSCRIBE_GROQ_FALLBACK=true but GROQ_API_KEY not set — local-only.")
    if TRANSCRIBE_GROQ_THRESHOLD > 0 and groq_client is None:
        log.warning("JAFO_TRANSCRIBE_GROQ_THRESHOLD=%d but GROQ_API_KEY not set — escalation disabled.",
                    TRANSCRIBE_GROQ_THRESHOLD)
    log.info("Starting jafo-transcriber. backend=%s primary_model=%s groq_available=%s threshold=%d",
             TRANSCRIBE_BACKEND,
             GROQ_MODEL if TRANSCRIBE_BACKEND == "groq" else f"faster-whisper-{LOCAL_MODEL_NAME}",
             "yes" if groq_client else "no",
             TRANSCRIBE_GROQ_THRESHOLD)

    conn = db_connect()
    if LOCAL_TAGS and groq_client is not None:
        threading.Thread(target=local_worker, name="local-whisper", daemon=True).start()
    if GROQ_BATCH_MAX > 1:
        log.info("Groq batching: up to %d calls / %.0f s per request, wait %.0f s",
                 GROQ_BATCH_MAX, GROQ_BATCH_AUDIO_SEC, GROQ_BATCH_WAIT_SEC)

    while True:
        # Backlog-driven escalation: check pending count and flip _groq_override_active
        # so transcribe_one() routes through Groq while we're behind.
        if TRANSCRIBE_GROQ_THRESHOLD > 0 and groq_client is not None:
            try:
                pending = _pending_count(conn)
            except Exception:
                pending = 0
            new_override = pending >= TRANSCRIBE_GROQ_THRESHOLD
            if new_override != _groq_override_active:
                log.info("Backlog %d %s threshold %d → switching primary to %s",
                         pending, ">=" if new_override else "<", TRANSCRIBE_GROQ_THRESHOLD,
                         "Groq" if new_override else "local")
                _groq_override_active = new_override

        try:
            away = tg_ids(SKIP_TAGS | (LOCAL_TAGS if groq_client is not None else set()))
            calls = get_pending_calls(conn, 200 if GROQ_BATCH_MAX > 1 else BATCH_SIZE, exclude=away)
        except Exception as e:
            log.exception("DB query failed: %s", e)
            time.sleep(POLL_INTERVAL_SEC)
            continue

        if not calls:
            # Primary queue is empty — spend idle cycles upgrading weak
            # transcripts to large-v3 for the news pipeline (hub only).
            upgraded = retranscribe_news_batch(conn, groq_client)
            time.sleep(1 if upgraded else POLL_INTERVAL_SEC)
            continue

        if GROQ_BATCH_MAX > 1 and groq_client is not None and use_groq_now():
            work = ready_groups(calls)
            if not work:
                time.sleep(2)
                continue
            for group in work:
                process_group(conn, groq_client, group)
            continue
        if not calls:
            time.sleep(POLL_INTERVAL_SEC)
            continue
        for call in calls:
            process_one(conn, groq_client, call)


def use_groq_now() -> bool:
    return TRANSCRIBE_BACKEND == "groq" or _groq_override_active


def ready_groups(calls) -> list[list]:
    """Group pending calls by talkgroup; return the groups that should go now."""
    groups: dict = {}
    for c in calls:
        groups.setdefault(c["talkgroup"], []).append(c)
    now, ready = time.time(), []
    for g in groups.values():
        while g:
            chunk, audio = [], 0.0
            for c in g:
                if chunk and (len(chunk) >= GROQ_BATCH_MAX or audio + (c["duration_sec"] or 0) > GROQ_BATCH_AUDIO_SEC):
                    break
                chunk.append(c); audio += c["duration_sec"] or 0
            full = len(chunk) >= GROQ_BATCH_MAX or len(chunk) < len(g) or audio >= GROQ_BATCH_AUDIO_SEC
            old = now - min((c["arrived"] or now) for c in chunk) >= GROQ_BATCH_WAIT_SEC
            if not (full or old):
                break
            ready.append(chunk)
            g = g[len(chunk):]
    return ready


def _save(conn, call, text, model_used, meta, elapsed) -> None:
    text = text or ""
    log.info("%s id=%s tag=%s dur=%.1fs (%.2fs %s)%s",
             "OK   " if text else "EMPTY", call["id"], call["talkgroup_tag"], call["duration_sec"] or 0,
             elapsed, model_used, (": " + text[:80] + ("..." if len(text) > 80 else "")) if text else "")
    conn.execute("""
        UPDATE calls
        SET transcript = ?, transcript_model = ?,
            transcript_at = ?, transcript_error = NULL,
            transcript_confidence = ?, transcript_no_speech = ?,
            transcript_lang = ?
        WHERE id = ?
    """, (text, model_used, int(time.time()),
          meta.get("confidence"), meta.get("no_speech"), meta.get("lang"),
          call["id"]))
    conn.commit()


def _missing(conn, call, opus_full) -> bool:
    if opus_full.exists():
        return False
    msg = f"Opus file gone before transcription: {opus_full}"
    log.warning(msg)
    conn.execute("UPDATE calls SET transcript_error = ?, transcript_at = ? WHERE id = ?",
                 (msg, int(time.time()), call["id"]))
    conn.commit()
    return True


def process_one(conn, groq_client, call, local_only: bool = False) -> None:
    opus_full = CALLS_DIR / call["opus_path"]
    if _missing(conn, call, opus_full):
        return
    try:
        t0 = time.time()
        if local_only:
            text, model_used, meta = transcribe_via_local(opus_full)
        else:
            text, model_used, meta = transcribe_one(groq_client, opus_full)
        _save(conn, call, text, model_used, meta, time.time() - t0)
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        log.error("FAIL  id=%s: %s", call["id"], err)
        conn.execute("UPDATE calls SET transcript_error = ?, transcript_at = ? WHERE id = ?",
                     (err[:500], int(time.time()), call["id"]))
        conn.commit()
        time.sleep(2)


def process_group(conn, groq_client, group) -> None:
    group = [c for c in group if not _missing(conn, c, CALLS_DIR / c["opus_path"])]
    if len(group) == 1:
        process_one(conn, groq_client, group[0])
    if len(group) <= 1:
        return
    t0 = time.time()
    try:
        results = transcribe_batch_via_groq(groq_client, [CALLS_DIR / c["opus_path"] for c in group])
    except Exception as e:
        log.warning("Groq batch of %d failed (%s: %s) — one at a time",
                    len(group), type(e).__name__, str(e)[:120])
        for c in group:
            process_one(conn, groq_client, c)
        return
    el = (time.time() - t0) / len(group)
    for c, (text, model_used, meta) in zip(group, results):
        _save(conn, c, text, model_used, meta, el)
    log.info("BATCH tg=%s %d calls in one request", group[0]["talkgroup"], len(group))


def local_worker() -> None:
    """Thread: talkgroups in JAFO_TRANSCRIBE_LOCAL_TAGS, via local faster-whisper."""
    try:   # niced so live Groq work, the web app and share renders come first
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
    except Exception:
        pass
    conn = db_connect()
    log.info("Local worker: tags=%s model=faster-whisper-%s", sorted(LOCAL_TAGS), LOCAL_MODEL_NAME)
    while True:
        try:
            calls = get_pending_calls(conn, 10, only=tg_ids(LOCAL_TAGS))
        except Exception as e:
            log.warning("local worker query failed: %s", e)
            calls = []
        if not calls:
            time.sleep(POLL_INTERVAL_SEC)
            continue
        for c in calls:
            process_one(conn, None, c, local_only=True)

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Interrupted, exiting.")
        sys.exit(0)
