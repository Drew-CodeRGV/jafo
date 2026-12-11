/* jafo — the human-gated "All content" switch (billing.full_view). Only for the owner and people the
   owner has identified (law enforcement, medical...). Shows a red badge while it's on, wires any
   [data-fullsw] toggle, exposes window.jafoFull.toggle(). Does nothing for everyone else. */
(function () {
  "use strict";
  const CSS = `.jfv{position:fixed;left:12px;bottom:calc(12px + env(safe-area-inset-bottom,0px));z-index:9999;display:flex;align-items:center;gap:8px;
background:#b42318;color:#fff;border-radius:999px;padding:6px 6px 6px 12px;font:700 13px "Public Sans",system-ui,sans-serif;box-shadow:0 6px 18px rgba(0,0,0,.35)}
.jfv button{font:700 12.5px "Public Sans",system-ui,sans-serif;background:rgba(255,255,255,.18);color:#fff;border:0;border-radius:999px;padding:5px 10px;cursor:pointer}
.jfv button:focus-visible{outline:2px solid #fff;outline-offset:2px}`;
  let state = null;
  async function set(on) {
    const r = await fetch("/api/account/full", { method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ on }) });
    if (r.ok) location.reload();
  }
  function badge() {
    const s = document.createElement("style"); s.textContent = CSS; document.head.appendChild(s);
    const b = document.createElement("div"); b.className = "jfv"; b.setAttribute("role", "status");
    b.innerHTML = `<span title="Transcripts are shown as spoken: names, house numbers and plates">All content · unredacted</span><button type="button">Turn off</button>`;
    b.querySelector("button").onclick = () => set(false);
    document.body.appendChild(b);
  }
  function wire() {
    document.querySelectorAll("[data-fullsw]").forEach((el) => {
      el.hidden = false;
      const lab = el.querySelector("[data-fullsw-l]");
      if (lab) lab.textContent = state.full_on ? "All content: on" : "All content: off";
      el.setAttribute("aria-pressed", state.full_on ? "true" : "false");
      el.onclick = (e) => { e.preventDefault(); set(!state.full_on); };
    });
  }
  window.jafoFull = { toggle: () => state && set(!state.full_on) };
  fetch("/api/me", { credentials: "same-origin" }).then((r) => (r.ok ? r.json() : null)).then((m) => {
    if (!m || !m.full_allowed) return;
    state = m;
    if (m.full_on) badge();
    wire();
  }).catch(() => {});
})();
