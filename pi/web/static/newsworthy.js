/* jafo — "is this a news story?" for the Newsroom wall (and anything else that wants it).
   Newsrooms want big, public-interest events: serious crimes, working fires, major crashes,
   pursuits, hazards, closures. Everyday EMS calls (falls, chest pain, lift assists) are useful
   on the map but are not news, so medical incidents only count when the text says they are part
   of something bigger (shooting, drowning, multiple patients, fatal crash...).
   jafoNews(it) -> { score, news: bool, why: string }.  Works on incident list items and details
   (fields: kind, type, title, summary, severity, units {police,fire,ems,other}, calls, sensitive). */
(function (root) {
  "use strict";
  // events that make something a story regardless of category
  const BIG = new RegExp("\\b(" + [
    "shoot\\w*", "shots? fired", "gunfire", "gunshots?", "gsw", "stab(?:bed|bing|bings|s)?", "homicide", "murder\\w*",
    "body (?:found|located)", "dead body", "fatal\\w*", "deceased", "killed", "kidnap\\w*", "abduct\\w*",
    "amber alert", "hostage", "barricad\\w*", "swat", "standoff", "manhunt", "armed",
    "robbery", "carjack\\w*", "bank", "pursuit", "chase", "evading", "eject\\w*", "pedestrian", "struck by", "hit by",
    "explosion", "exploded", "bomb", "hazmat", "haz-mat", "gas leak", "fuel spill", "evacuat\\w*",
    "structure fire", "house fire", "residential fire", "building fire", "commercial fire", "apartment fire",
    "business fire", "fully involved", "working fire", "flames showing", "heavy smoke", "second alarm",
    "2nd alarm", "third alarm", "multiple alarms?", "mutual aid", "brush fire", "grass fire", "wildfire",
    "rollover", "roll-over", "rolled over", "entrap\\w*", "pinned", "extricat\\w*", "head-on",
    "multi-vehicle", "multiple vehicles", "pile-?up", "18-wheeler", "tractor[- ]trailer", "semi(?:-truck)?",
    "school bus", "train", "railroad", "derail\\w*", "plane", "aircraft", "drown\\w*", "water rescue",
    "missing (?:child|juvenile|person|elderly)", "flood\\w*", "road (?:is )?closed", "lanes? (?:are )?(?:closed|blocked)",
    "shut down", "officer down", "officer injured", "officer needs assistance", "mass casualty", "mci",
    "multiple patients", "multiple victims", "multiple injur\\w*", "life ?flight", "air ?ambulance",
    "air ?evac", "careflight", "medevac", "helicopter", "trauma",
  ].join("|") + ")\\b", "i");
  // what a medical call needs to say to be part of a bigger story. Only strong words count in the
  // summary ("Fire" there is usually just the fire department responding).
  const MED_STRONG = ["shoot\\w*", "shots? fired", "gunshots?", "gsw", "stab(?:bed|bing|bings|s)?", "homicide", "drown\\w*",
    "water rescue", "mass casualty", "mci", "multiple patients", "multiple victims", "multiple injur\\w*",
    "explosion", "hazmat", "electrocut\\w*", "overdoses"];
  const MED_SUMMARY = new RegExp("\\b(" + MED_STRONG.join("|") + ")\\b", "i");
  const MED_TITLE = new RegExp("\\b(" + MED_STRONG.concat(["assault\\w*", "fatal\\w*", "rollover", "entrap\\w*",
    "extricat\\w*", "house fire", "structure fire", "collision", "crash", "fell from", "construction"]).join("|") + ")\\b", "i");
  // the call turned out to be nothing
  const NOTHING = /\b(no fire|false|unfounded|nothing (?:found|showing)|cancel+ed|no smoke|alarm only|accidental)\b/i;
  // routine calls that are almost never stories (unless BIG also matches)
  const ROUTINE = /\b(alarm|false alarm|smoke detector|co detector|dumpster|trash|controlled burn|burn ban|cooking|stove|odor investigation|traffic stop|disabled vehicle|stalled|lift assist|welfare|noise|parking|flag down|citizen assist|utility|locate|animal|loose (?:dog|livestock|cattle)|minor|no injur\w*|non-injury|fender|private property)\b/i;
  const SEV = { critical: 3, high: 2, medium: 1, low: -1 };
  const KIND = { violence: 1, fire: 1, traffic: 0, property: 0, suspicious: -1, medical: 0, other: -1 };

  function jafoNews(it) {
    if (!it) return { score: 0, news: false, why: "" };
    const text = [it.title, it.type, it.summary].filter(Boolean).join(" · ");
    const units = Object.values(it.units || {}).reduce((a, b) => a + (+b || 0), 0);
    const calls = +it.calls || 0;
    const big = BIG.exec(text);
    if (it.kind === "medical") {
      const m = MED_TITLE.exec([it.title, it.type].join(" ")) || MED_SUMMARY.exec(it.summary || "");
      return m ? { score: 4, news: true, why: m[0] } : { score: 0, news: false, why: "medical" };
    }
    // softened sensitive incidents (self-harm, deaths at home, abuse) are not for a news wall
    if (it.softened) return { score: 0, news: false, why: "sensitive" };
    if (NOTHING.test([it.title, it.type].join(" "))) return { score: 0, news: false, why: "nothing" };
    if (ROUTINE.test([it.type, it.title].join(" ")) && !big) return { score: 0, news: false, why: "routine" };
    let s = (SEV[it.severity] || 0) + (KIND[it.kind] ?? -1);
    if (big) s += 2;
    if (units >= 5) s += 1;
    if (units >= 10) s += 1;
    if (calls >= 25) s += 1;
    return { score: s, news: s >= 3, why: big ? big[0] : `${it.severity || "?"}/${units}u/${calls}c` };
  }
  root.jafoNews = jafoNews;
  if (typeof module !== "undefined") module.exports = jafoNews;
})(typeof window !== "undefined" ? window : globalThis);
