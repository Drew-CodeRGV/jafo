/* jafo — the "that's a Plus/Pro feature" sheet. window.jafoUpsell(need, what).
   need: "plus" | "pro"; what: a short key for the copy below. Pricing lives at /pricing. */
(function () {
  "use strict";
  const COPY = {
    map: "The live map, Near me and traffic cameras come with JAFO Plus.",
    near: "Near me shows everything around you on a map. It comes with JAFO Plus.",
    audio: "Hear the actual radio calls with JAFO Plus.",
    story: "This one isn't one of the big stories. Every incident comes with JAFO Plus.",
    radio: "The live radio wire comes with JAFO Plus.",
    more: "See every incident, not just the big stories, with JAFO Plus.",
    pro: "The Console and wall displays come with JAFO Pro.",
    share: "Sharing stories, as Instagram-ready videos and links, comes with JAFO Pro.",
  };
  const SIGNIN_COPY = {
    map: "The live map, Near me and traffic cameras open up with a JAFO account.",
    near: "Near me puts everything around you on a map. It opens up with a JAFO account.",
    audio: "Hear the actual radio calls with a JAFO account.",
    story: "This one isn't one of the big stories. A JAFO account shows you every incident.",
    radio: "The live radio wire opens up with a JAFO account.",
    more: "A JAFO account shows every incident, not just the big stories, with the audio and the map.",
    pro: "The Console and the wall displays open up with a JAFO account.",
  };
  const CSS = `
.jpw-bg{position:fixed;inset:0;z-index:10001;background:rgba(5,8,15,.6);display:grid;place-items:end center;padding:12px;overscroll-behavior:contain}
@media(min-width:640px){.jpw-bg{place-items:center}}
.jpw{width:min(420px,100%);background:#131a29;color:#eceff7;border-radius:20px;padding:22px 20px 16px;box-shadow:0 20px 60px rgba(0,0,0,.5);font:15.5px/1.5 "Public Sans",-apple-system,"Segoe UI",Roboto,sans-serif;position:relative}
.jpw h2{margin:0 0 6px;font:750 21px/1.25 "Bricolage Grotesque","Public Sans",system-ui,sans-serif}
.jpw p{margin:0 0 16px;color:#c3cad6}
.jpw .jpw-price{font:800 15px "Public Sans",system-ui,sans-serif;color:#fff;margin:0 0 14px}
.jpw a,.jpw button{display:flex;align-items:center;justify-content:center;min-height:48px;border-radius:14px;font:700 16px "Public Sans",system-ui,sans-serif;text-decoration:none;cursor:pointer;width:100%}
.jpw a.jpw-go{background:#7ea2ff;color:#0b1020;border:0;margin-bottom:8px}
.jpw button.jpw-no{background:transparent;color:#c3cad6;border:1px solid rgba(255,255,255,.15)}
.jpw .jpw-in{display:block;min-height:0;text-align:center;font-weight:600;font-size:14px;color:#a3abc0;margin-top:10px}
.jpw a:focus-visible,.jpw button:focus-visible{outline:2px solid #fff;outline-offset:2px}`;
  let styled = false, open = null;
  function close() { if (!open) return; open.bg.remove(); document.removeEventListener("keydown", onKey); open.opener?.focus?.(); open = null; }
  function onKey(e) { if (e.key === "Escape") close(); }
  window.jafoUpsell = function (need, what) {
    need = need === "pro" ? "pro" : "plus";
    if (!styled) { const s = document.createElement("style"); s.textContent = CSS; document.head.appendChild(s); styled = true; }
    close();
    const plan = window.JAFO_LIVE?.plan || {};
    const next = location.pathname + location.search + location.hash;
    const bg = document.createElement("div"); bg.className = "jpw-bg";
    const name = need === "pro" ? "JAFO Pro" : "JAFO Plus";
    if (plan.gate === "signin" && what !== "share") {   // sharing always needs Pro, not just an account   // JAFO_ACCESS=login: a free account is all it takes
      const lead = SIGNIN_COPY[what] || SIGNIN_COPY[need === "pro" ? "pro" : "more"];
      bg.innerHTML = `<div class="jpw" role="dialog" aria-modal="true" aria-labelledby="jpw-h">
        <h2 id="jpw-h">Sign in to keep going</h2>
        <p>${lead} It's free, and takes a few seconds with Google or your email.</p>
        <a class="jpw-go" href="/account/login?mode=signup&next=${encodeURIComponent(next)}">Create a free account</a>
        <button type="button" class="jpw-no">Not now</button>
        <a class="jpw-in" href="/account/login?next=${encodeURIComponent(next)}">Already have one? Sign in</a></div>`;
    } else
    bg.innerHTML = `<div class="jpw" role="dialog" aria-modal="true" aria-labelledby="jpw-h">
      <h2 id="jpw-h">Get ${name}</h2>
      <p>${COPY[what] || COPY[need === "pro" ? "pro" : "more"]}</p>
      <div class="jpw-price">${need === "pro" ? "$12" : "$6"} a month${plan.trial_available ? " · 7 days free" : ""} · cancel any time</div>
      <a class="jpw-go" href="/pricing?need=${need}&region=${encodeURIComponent(window.JAFO_LIVE?.region || "")}&next=${encodeURIComponent(next)}">See ${name}</a>
      <button type="button" class="jpw-no">Not now</button>
      ${plan.signed_in ? "" : `<a class="jpw-in" href="/account/login?next=${encodeURIComponent(next)}">Already subscribed? Sign in</a>`}</div>`;
    document.body.appendChild(bg);
    open = { bg, opener: document.activeElement };
    bg.addEventListener("click", (e) => { if (e.target === bg || e.target.closest(".jpw-no")) close(); });
    document.addEventListener("keydown", onKey);
    bg.querySelector(".jpw-go").focus();
  };
})();
