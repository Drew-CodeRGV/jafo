"""Newsworthiness score: a Python port of static/newsworthy.js (keep the two in sync).

news_score(item) -> (score, is_news, why) for an /api/live/incidents list item.
Used by the Instagram auto-poster (services/social_post.py) and the paywall's
free tier (live.py: free viewers see only stories that pass).
"""
from __future__ import annotations

import os
import re

MIN_SCORE = int(os.environ.get("JAFO_SOCIAL_MIN_SCORE", "3"))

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
