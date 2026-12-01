// JAFO shared weather radar for every Leaflet map (Console, full map, Briefing, walls).
// Frames come from the hub's rolling 24 h cache via /api/live/radar (one PNG per frame,
// web-mercator box around the region), drawn as image overlays and looped.
//
//   const r = JafoRadar(map, { region: "rgv", tz: "America/Chicago" });
//   r.toggle(true);  r.toggle(false);  r.on
//   options: position ("bottomleft"), controls ("full" | "mini" | false), hours (1|2|4|12|24),
//            opacity (0.7), autoplay (true)
(() => {
  const HOURS = [1, 2, 4, 12, 24];
  const ls = { get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch (e) { return d; } },
               set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) {} } };
  const CSS = `
.jradar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;max-width:calc(100vw - 40px);padding:6px 10px 6px 6px;border-radius:12px;
 background:var(--jr-bg);color:var(--jr-ink);border:1px solid var(--jr-line);box-shadow:0 6px 18px -8px rgba(0,0,0,.45);
 font:500 12px/1.2 ui-monospace,SFMono-Regular,Menlo,monospace;--jr-bg:#fff;--jr-ink:#14202e;--jr-dim:#6b7785;--jr-line:rgba(20,32,46,.14);--jr-on:#1f6fe0}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]) .jradar{--jr-bg:#121821;--jr-ink:#e6ebf1;--jr-dim:#8f9bab;--jr-line:rgba(255,255,255,.12)}}
:root[data-theme="dark"] .jradar{--jr-bg:#121821;--jr-ink:#e6ebf1;--jr-dim:#8f9bab;--jr-line:rgba(255,255,255,.12)}
.jradar button{font:inherit;color:inherit;background:transparent;border:1px solid var(--jr-line);border-radius:8px;cursor:pointer}
.jradar .jr-play{width:28px;height:28px;font-size:11px}
.jradar .jr-hrs{display:flex;border:1px solid var(--jr-line);border-radius:8px;overflow:hidden}
.jradar .jr-hrs button{border:0;border-radius:0;padding:5px 7px;font-size:11px}
.jradar .jr-hrs button[aria-pressed="true"]{background:var(--jr-on);color:#fff}
.jradar input[type=range]{width:130px;accent-color:var(--jr-on)}
.jradar .jr-lab{display:grid;min-width:74px}
.jradar .jr-ago{color:var(--jr-dim);font-size:11px}
.jradar .jr-key{display:grid;grid-template-columns:auto auto;gap:0 6px;font-size:9.5px;color:var(--jr-dim)}
.jradar .jr-key i{grid-column:1/-1;display:block;width:70px;height:6px;border-radius:3px;background:linear-gradient(90deg,#04e9e7,#019ff4,#02fd02,#01c501,#fdf802,#fd9500,#fd0000,#bc0000,#f800fd)}
.jradar .jr-key small:last-child{text-align:right}
.jradar.mini{padding:4px 10px;gap:6px;font-size:13px;pointer-events:none}
.jradar .jr-load{color:var(--jr-dim);font-size:11px}
.jradar.dark{--jr-bg:rgba(10,14,20,.86);--jr-ink:#e6ebf1;--jr-dim:#8f9bab;--jr-line:rgba(255,255,255,.14)}
@media (max-width:760px){.jradar .jr-key{display:none}.jradar input[type=range]{width:96px}}
.leaflet-jradar-pane img{image-rendering:auto;transition:none}`;

  function ago(sec) {
    if (sec < 150) return "latest";
    const m = Math.round(sec / 60);
    if (m < 60) return `${m} min ago`;
    const h = Math.floor(m / 60), r = m % 60;
    return r ? `${h}h ${r}m ago` : `${h}h ago`;
  }

  window.JafoRadar = function (map, opts = {}) {
    const o = Object.assign({ position: "bottomleft", controls: "full", opacity: 0.7, autoplay: true }, opts);
    if (!document.getElementById("jradar-css")) {
      const s = document.createElement("style"); s.id = "jradar-css"; s.textContent = CSS; document.head.appendChild(s);
    }
    if (!map.getPane("jradar")) map.createPane("jradar").style.zIndex = 420;
    map.getPane("jradar").style.pointerEvents = "none";
    const st = { on: false, frames: [], i: 0, timer: null, refresh: null, gen: 0, ctl: null, latest: 0,
                 hours: HOURS.includes(+o.hours) ? +o.hours : ls.get("jafo.radar.hours", 1),
                 playing: o.controls === "full" ? ls.get("jafo.radar.play", o.autoplay) : true };
    const fmt = (t) => new Date(t * 1000).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit", timeZone: o.tz || undefined }).toLowerCase().replace(" ", "");
    const fmtDay = (t) => new Date(t * 1000).toLocaleDateString("en-US", { weekday: "short", timeZone: o.tz || undefined });

    async function load() {
      const gen = ++st.gen;
      if (st.ctl) st.ctl.getContainer().classList.add("loading");
      let d;
      try {
        const q = new URLSearchParams({ hours: st.hours }); if (o.region) q.set("region", o.region);
        d = await (await fetch(`/api/live/radar?${q}`)).json();
      } catch (e) { d = null; }
      if (gen !== st.gen || !st.on) return;
      if (!d || !d.ok || !d.frames.length) { label("radar unavailable", ""); return; }
      const bounds = d.bounds, old = st.frames;
      st.latest = d.latest;
      st.frames = d.frames.map((f) => ({ t: f.t, ov: L.imageOverlay(f.url, bounds, { pane: "jradar", opacity: 0, interactive: false, attribution: d.attribution }).addTo(map) }));
      // keep the old loop on screen until the newest new frame has loaded (no flash on refresh / range change)
      const newest = st.frames[st.frames.length - 1].ov;
      const swap = () => { old.forEach((f) => map.removeLayer(f.ov)); };
      if (old.length) { newest.once("load error", swap); setTimeout(swap, 4000); }
      st.i = st.frames.length - 1;
      if (st.ctl) { const inp = st.ctl.getContainer().querySelector("input"); if (inp) inp.max = st.frames.length - 1; st.ctl.getContainer().classList.remove("loading"); }
      show();
      clearTimeout(st.timer); if (st.playing) st.timer = setTimeout(tick, 1500);
    }
    function show() {
      st.frames.forEach((f, j) => f.ov.setOpacity(j === st.i ? o.opacity : 0));
      const f = st.frames[st.i]; if (!f) return;
      const dkey = (ms) => new Date(ms).toLocaleDateString("en-US", { timeZone: o.tz || undefined });
      const old = dkey(f.t * 1000) !== dkey(Date.now());
      label((old ? fmtDay(f.t) + " " : "") + fmt(f.t), ago(Date.now() / 1000 - f.t));
      if (!st.ctl || o.controls !== "full") return;
      const el = st.ctl.getContainer();
      el.querySelector("input").value = st.i;
      const p = el.querySelector(".jr-play"); p.textContent = st.playing ? "❚❚" : "▶"; p.setAttribute("aria-label", st.playing ? "Pause radar" : "Play radar");
    }
    function label(a, b) {
      if (!st.ctl) return;
      const el = st.ctl.getContainer();
      el.querySelector(".jr-t").textContent = a; el.querySelector(".jr-ago").textContent = b;
    }
    function tick() {
      if (!st.on || !st.playing || !st.frames.length) return;
      st.i = (st.i + 1) % st.frames.length; show();
      const n = st.frames.length, last = st.i === n - 1;
      st.timer = setTimeout(tick, last ? 1800 : Math.max(180, Math.min(450, 11000 / n)));
    }
    function control() {
      const C = L.Control.extend({ options: { position: o.position }, onAdd() {
        const d = L.DomUtil.create("div", "jradar" + (o.controls === "mini" ? " mini" : "") + (o.dark ? " dark" : ""));
        if (o.controls === "mini") {
          d.innerHTML = `<span>Radar</span><b class="jr-t"></b><span class="jr-ago"></span>`;
          return d;
        }
        d.innerHTML = `<button type="button" class="jr-play" aria-label="Pause radar">❚❚</button>
          <span class="jr-hrs" role="group" aria-label="Radar loop length">${HOURS.map((h) => `<button type="button" data-h="${h}" aria-pressed="${h === st.hours}">${h}h</button>`).join("")}</span>
          <input type="range" min="0" max="11" step="1" aria-label="Radar frame">
          <span class="jr-lab"><b class="jr-t">…</b><span class="jr-ago">loading</span></span>
          <span class="jr-key" title="Light rain → heavy rain / hail"><i></i><small>light</small><small>heavy</small></span>`;
        L.DomEvent.disableClickPropagation(d); L.DomEvent.disableScrollPropagation(d);
        d.querySelector(".jr-play").onclick = () => {
          st.playing = !st.playing; ls.set("jafo.radar.play", st.playing); clearTimeout(st.timer);
          if (st.playing) tick(); else show();
        };
        d.querySelector("input").oninput = (e) => { st.playing = false; clearTimeout(st.timer); st.i = +e.target.value; show(); };
        d.querySelector(".jr-hrs").onclick = (e) => {
          const b = e.target.closest("[data-h]"); if (!b) return;
          st.hours = +b.dataset.h; ls.set("jafo.radar.hours", st.hours);
          d.querySelectorAll(".jr-hrs button").forEach((x) => x.setAttribute("aria-pressed", x === b));
          load();
        };
        return d;
      } });
      st.ctl = new C().addTo(map);
    }
    function toggle(on) {
      st.on = !!on;
      clearTimeout(st.timer); clearInterval(st.refresh); st.timer = st.refresh = null;
      if (!st.on) {
        st.gen++;
        st.frames.forEach((f) => map.removeLayer(f.ov)); st.frames = [];
        if (st.ctl) { st.ctl.remove(); st.ctl = null; }
        return;
      }
      if (o.controls && !st.ctl) control();
      load();
      st.refresh = setInterval(() => { if (!document.hidden) load(); }, 5 * 60e3);
    }
    return { toggle, get on() { return st.on; }, reload: load };
  };
})();
