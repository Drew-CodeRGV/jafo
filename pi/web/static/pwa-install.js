// JAFO Live: install-as-an-app prompt for phones.
// Android/Chrome/Edge/Samsung: uses the browser's own install prompt.
// iPhone/iPad: shows the Share → "Add to Home Screen" steps (Apple has no prompt API).
// In-app browsers (Instagram, Facebook, TikTok…): tells people to open the page in their browser.
// Self-contained: injects its own styles. window.jafoInstall() opens it on demand.
(() => {
  if (window.__jafoPwa) return; window.__jafoPwa = true;
  const ua = navigator.userAgent || "";
  const standalone = matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
  const ios = /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
  const android = /Android/.test(ua);
  const mobile = ios || android || /Mobi/.test(ua);
  const inApp = /Instagram|FBAN|FBAV|FB_IAB|Line\/|TikTok|musical_ly|Snapchat|Twitter|LinkedInApp/i.test(ua);
  const KEY = "jafoPwaDismissed", DAYS = 14;
  const ls = { get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
               set(k, v) { try { localStorage.setItem(k, v); } catch (e) {} } };

  // Register the service worker on every /live page (makes the site installable).
  if ("serviceWorker" in navigator && window.isSecureContext && location.pathname.startsWith("/live")) {
    navigator.serviceWorker.register("/live/sw.js", { scope: "/live/" }).catch(() => {});
  }

  let deferred = null, shown = false, el = null;
  const css = `
.jpwa{position:fixed;z-index:1000;left:50%;transform:translate(-50%,120%);bottom:calc(12px + env(safe-area-inset-bottom,0px));
 width:min(460px,calc(100% - 24px));background:#fff;color:#14202e;border-radius:20px;box-shadow:0 18px 50px -12px rgba(0,0,0,.45),0 0 0 1px rgba(20,32,46,.08);
 padding:16px 16px 14px;font:400 15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;transition:transform .35s cubic-bezier(.2,.9,.3,1.2)}
.jpwa.on{transform:translate(-50%,0)}
.jpwa-h{display:flex;gap:12px;align-items:center;margin-right:28px}
.jpwa-h img{width:52px;height:52px;border-radius:13px;background:#eef2f8;flex:none;object-fit:contain}
.jpwa-h b{display:block;font-size:17px;font-weight:700}
.jpwa-h span{color:#5a6878;font-size:14px}
.jpwa-x{position:absolute;top:8px;right:8px;width:36px;height:36px;border:0;border-radius:50%;background:transparent;color:#5a6878;font-size:22px;line-height:1;cursor:pointer}
.jpwa-steps{margin:12px 0 2px;padding:0;list-style:none;display:grid;gap:8px}
.jpwa-steps li{display:flex;gap:10px;align-items:center;background:#f2f5f9;border-radius:12px;padding:9px 12px}
.jpwa-steps i{font-style:normal;font-weight:700;color:#1f6fe0;flex:none;width:1.2em;text-align:center}
.jpwa-steps svg{width:20px;height:20px;vertical-align:-4px;stroke:#1f6fe0;fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.jpwa-row{display:flex;gap:8px;justify-content:flex-end;margin-top:12px}
.jpwa-b{font:650 15px system-ui,-apple-system,sans-serif;border-radius:999px;padding:10px 18px;border:1px solid rgba(20,32,46,.15);background:transparent;color:inherit;cursor:pointer}
.jpwa-b.p{background:#1f6fe0;border-color:#1f6fe0;color:#fff}
.jpwa-note{color:#5a6878;font-size:13px;margin:10px 2px 0}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]) .jpwa{background:#18202b;color:#e8edf3;box-shadow:0 18px 50px -12px rgba(0,0,0,.7),0 0 0 1px rgba(255,255,255,.08)}:root:not([data-theme="light"]) .jpwa-h span,:root:not([data-theme="light"]) .jpwa-x,:root:not([data-theme="light"]) .jpwa-note{color:#9aa8b8}:root:not([data-theme="light"]) .jpwa-steps li{background:#222c39}:root:not([data-theme="light"]) .jpwa-h img{background:#222c39}:root:not([data-theme="light"]) .jpwa-b{border-color:rgba(255,255,255,.18)}}
:root[data-theme="dark"] .jpwa{background:#18202b;color:#e8edf3;box-shadow:0 18px 50px -12px rgba(0,0,0,.7),0 0 0 1px rgba(255,255,255,.08)}:root[data-theme="dark"] .jpwa-h span,:root[data-theme="dark"] .jpwa-x,:root[data-theme="dark"] .jpwa-note{color:#9aa8b8}:root[data-theme="dark"] .jpwa-steps li{background:#222c39}:root[data-theme="dark"] .jpwa-h img{background:#222c39}:root[data-theme="dark"] .jpwa-b{border-color:rgba(255,255,255,.18)}
@media (prefers-reduced-motion:reduce){.jpwa{transition:none}}`;
  const share = `<svg viewBox="0 0 24 24" aria-label="Share"><path d="M12 3v12M7.5 7.5 12 3l4.5 4.5"/><path d="M5 11v8a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-8"/></svg>`;
  const plusBox = `<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3.5" y="3.5" width="17" height="17" rx="4"/><path d="M12 8v8M8 12h8"/></svg>`;
  const dots = `<svg viewBox="0 0 24 24" aria-label="menu"><circle cx="12" cy="5" r="1.3"/><circle cx="12" cy="12" r="1.3"/><circle cx="12" cy="19" r="1.3"/></svg>`;

  function body() {
    if (deferred) return { text: "Live calls, the map and alerts on your home screen. Free, no app store.", install: true };
    if (inApp) return { text: "You're inside another app's browser. To install JAFO:", steps: [
      [dots, `Tap the <b>⋯</b> or <b>⋮</b> menu in this app`],
      ["2", ios ? `Choose <b>Open in Safari</b>` : `Choose <b>Open in browser</b>`],
      ["3", `Come back to this page and install from there`]] };
    if (ios) return { text: "Add it to your home screen. Free, no app store.", steps: [
      [share, `Tap <b>Share</b> in the toolbar${/CriOS|FxiOS|EdgiOS/.test(ua) ? "" : " (bottom of Safari)"}`],
      [plusBox, `Scroll and tap <b>Add to Home Screen</b>`],
      ["3", `Tap <b>Add</b>. JAFO opens like an app.`]],
      note: "On iPhone, alerts only work from the home-screen app." };
    return { text: "Add it to your home screen. Free, no app store.", steps: [
      [dots, `Open your browser's <b>⋮</b> menu`],
      [plusBox, `Tap <b>Install app</b> or <b>Add to Home screen</b>`]] };
  }

  function open(force) {
    if (shown || standalone) return;
    if (!force && !mobile) return;
    shown = true;
    if (!document.getElementById("jpwa-css")) {
      const s = document.createElement("style"); s.id = "jpwa-css"; s.textContent = css; document.head.appendChild(s);
    }
    const b = body();
    el = document.createElement("div");
    el.className = "jpwa"; el.setAttribute("role", "dialog"); el.setAttribute("aria-label", "Install JAFO Live");
    el.innerHTML = `<button class="jpwa-x" aria-label="Close">×</button>
      <div class="jpwa-h"><img src="/static/pwa-192.png" alt=""><div><b>Get the JAFO Live app</b><span>${b.text}</span></div></div>
      ${b.steps ? `<ol class="jpwa-steps">${b.steps.map(([i, t]) => `<li><i>${i}</i><span>${t}</span></li>`).join("")}</ol>` : ""}
      ${b.note ? `<p class="jpwa-note">${b.note}</p>` : ""}
      <div class="jpwa-row">${b.install ? `<button class="jpwa-b" data-a="later">Not now</button><button class="jpwa-b p" data-a="install">Install</button>`
                                       : `<button class="jpwa-b" data-a="later">Got it</button>`}</div>`;
    document.body.appendChild(el);
    requestAnimationFrame(() => requestAnimationFrame(() => el.classList.add("on")));
    el.addEventListener("click", async (e) => {
      const a = e.target.closest("[data-a],.jpwa-x"); if (!a) return;
      if (a.dataset.a === "install" && deferred) {
        deferred.prompt();
        const r = await deferred.userChoice.catch(() => ({}));
        deferred = null;
        if (r.outcome !== "accepted") ls.set(KEY, String(Date.now()));
      } else {
        ls.set(KEY, String(Date.now()));
      }
      close();
    });
  }
  function close() {
    if (!el) return;
    el.classList.remove("on");
    const x = el; el = null; setTimeout(() => x.remove(), 400);
    shown = false;
  }

  window.addEventListener("beforeinstallprompt", (e) => {
    e.preventDefault(); deferred = e;
    if (shown && el) { close(); setTimeout(() => open(true), 420); }   // upgrade the steps to a real Install button
  });
  window.addEventListener("appinstalled", () => { deferred = null; close(); ls.set(KEY, String(Date.now() + 3650 * 864e5)); });

  // Manual entry point (menu links): always shows, ignores "not now".
  window.jafoInstall = () => { if (standalone) return; close(); setTimeout(() => open(true), el ? 420 : 0); };
  document.addEventListener("click", (e) => {
    const a = e.target.closest("[data-install-app]"); if (!a) return;
    e.preventDefault();
    const m = document.getElementById("menu"), sc = document.getElementById("scrim"), bm = document.getElementById("btn-menu");
    if (m && a.closest("#menu")) { m.hidden = true; if (sc) sc.hidden = true; if (bm) bm.setAttribute("aria-expanded", "false"); }
    window.jafoInstall();
  });
  if (standalone) document.querySelectorAll("[data-install-app]").forEach((n) => (n.hidden = true));

  // Automatic pop-up: phones only, once per 14 days, a few seconds after the page settles.
  const last = +ls.get(KEY) || 0;
  if (standalone || !mobile || !window.isSecureContext || Date.now() - last < DAYS * 864e5) return;
  if (/\/wall\//.test(location.pathname)) return;
  setTimeout(() => open(false), 6000);
})();
