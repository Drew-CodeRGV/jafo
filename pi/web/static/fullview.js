/* jafo — the human-gated "All content" switch (billing.full_view). Only for the owner and people the
   owner has identified (law enforcement, medical...). Shows a thin red line across the top while it's on, wires any
   [data-fullsw] toggle, exposes window.jafoFull.toggle(). Does nothing for everyone else. */
(function () {
  "use strict";
  // A thin red line across the very top of the page while it's on (turn it off from the menu,
  // /account or the /admin header switch).
  const CSS = `.jfv{position:fixed;top:0;left:0;right:0;height:3px;background:#e5332a;z-index:2147483000;pointer-events:none;
box-shadow:0 0 6px rgba(229,51,42,.55)}
.jfv-sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
/* stories the public sees moderated/redacted (incident "moderated" flag): thick red outline */
.card.mod,.row.mod,tr.mod,.bar.mod{outline:4px solid #e5332a!important;outline-offset:-2px}
tr.mod>td:first-child{box-shadow:inset 4px 0 0 #e5332a}`;
  let state = null;
  async function set(on) {
    const r = await fetch("/api/account/full", { method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ on }) });
    if (r.ok) location.reload();
  }
  function badge() {
    const s = document.createElement("style"); s.textContent = CSS; document.head.appendChild(s);
    const b = document.createElement("div"); b.className = "jfv"; b.setAttribute("role", "status");
    b.title = "All content is on: transcripts are shown as spoken";
    b.innerHTML = `<span class="jfv-sr">All content is on. Transcripts are shown unredacted.</span>`;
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
