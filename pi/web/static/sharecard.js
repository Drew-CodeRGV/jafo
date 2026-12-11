/* jafo — "Share" sheet for an incident: a 9:16 card video (incident + up to 60 s of radio
   traffic, captioned) made for Instagram Stories/Reels, plus the short link jafo.live/i/<id>.
   Any element with data-sharecard="<incident id>" opens it; window.jafoShareCard(id) too.
   Phones: the native share sheet gets the video file (Instagram, Messages, TikTok...).
   Desktop: download the video/image, copy the link and caption. */
(function () {
  "use strict";
  const CSS = `
.jsc-bg{position:fixed;inset:0;z-index:10000;background:rgba(5,8,15,.72);display:grid;place-items:center;padding:16px;overscroll-behavior:contain}
.jsc{width:min(440px,100%);max-height:calc(100vh - 32px);overflow:auto;background:#131a29;color:#eceff7;border-radius:20px;padding:20px 20px 16px;box-shadow:0 20px 60px rgba(0,0,0,.5);font:15px/1.45 "Public Sans",-apple-system,"Segoe UI",Roboto,sans-serif}
.jsc h2{margin:0 0 4px;font:700 19px/1.25 "Bricolage Grotesque","Public Sans",system-ui,sans-serif}
.jsc .jsc-sub{margin:0 0 14px;color:#a3abc0;font-size:13.5px}
.jsc .jsc-pv{display:grid;place-items:center;background:#0a0e18;border-radius:14px;padding:12px;margin-bottom:14px}
.jsc .jsc-pv img,.jsc .jsc-pv video{width:min(220px,60vw);aspect-ratio:9/16;border-radius:10px;display:block;background:#0a0e18;object-fit:cover}
.jsc .jsc-row{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px}
.jsc button,.jsc a.jsc-btn{flex:1 1 auto;display:inline-flex;align-items:center;justify-content:center;gap:8px;min-height:44px;padding:10px 14px;border-radius:12px;border:1px solid rgba(255,255,255,.15);background:transparent;color:inherit;font-weight:600;font-size:14.5px;line-height:1.2;font-family:inherit;text-decoration:none;cursor:pointer}
.jsc .jsc-main{background:linear-gradient(135deg,#f58529,#dd2a7b 50%,#8134af);border:0;color:#fff;font-size:15.5px}
.jsc .jsc-main[disabled]{opacity:.75;cursor:progress}
.jsc button:focus-visible,.jsc a.jsc-btn:focus-visible{outline:2px solid #6d8cff;outline-offset:2px}
.jsc .jsc-link{display:flex;align-items:center;gap:8px;background:#0a0e18;border-radius:12px;padding:8px 8px 8px 14px;margin:6px 0 10px}
.jsc .jsc-link code{flex:1;font:600 16px/1.2 ui-monospace,"SF Mono",Menlo,monospace;color:#6d8cff;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.jsc .jsc-link button{flex:0 0 auto;min-height:36px;padding:6px 12px}
.jsc .jsc-tip{color:#a3abc0;font-size:12.5px;margin:8px 0 0}
.jsc .jsc-close{position:absolute;right:10px;top:10px;flex:none;width:40px;min-height:40px;padding:0;border:0;font-size:22px;color:#a3abc0}
.jsc-wrap{position:relative}
.jsc .jsc-spin{width:16px;height:16px;border-radius:50%;border:2px solid rgba(255,255,255,.4);border-top-color:#fff;animation:jscs .8s linear infinite}
@keyframes jscs{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion:reduce){.jsc .jsc-spin{animation:none}}
.jsc [hidden]{display:none!important}
.share-card-btn{display:inline-flex;align-items:center;gap:6px;cursor:pointer}`;
  let styled = false, cur = null;
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const isPhone = () => matchMedia("(pointer:coarse)").matches || /Android|iPhone|iPad/i.test(navigator.userAgent);
  const canShareFiles = (f) => { try { return !!(navigator.canShare && navigator.canShare({ files: [f] })); } catch (e) { return false; } };

  async function copy(text, okMsg) {
    try { await navigator.clipboard.writeText(text); flash(okMsg || "Copied"); return true; }
    catch (e) { flash(text); return false; }
  }
  function flash(msg) {
    const el = cur?.box.querySelector("[data-msg]"); if (!el) return;
    el.textContent = msg; el.hidden = false; clearTimeout(flash.t); flash.t = setTimeout(() => { el.hidden = true; }, 4000);
  }
  function close() {
    if (!cur) return;
    cur.abort?.abort(); cur.bg.remove(); if (cur.blobUrl) setTimeout(((u) => () => URL.revokeObjectURL(u))(cur.blobUrl), 60000); document.removeEventListener("keydown", onKey);
    cur.opener?.focus?.(); cur = null;
  }
  function onKey(e) { if (e.key === "Escape") close(); }

  async function open(id, opener) {
    if (!styled) { const s = document.createElement("style"); s.textContent = CSS; document.head.appendChild(s); styled = true; }
    close();
    const bg = document.createElement("div"); bg.className = "jsc-bg";
    bg.innerHTML = `<div class="jsc jsc-wrap" role="dialog" aria-modal="true" aria-labelledby="jsc-h"><button type="button" class="jsc-close" data-x aria-label="Close">×</button>
      <h2 id="jsc-h">Share this story</h2><p class="jsc-sub">Loading…</p></div>`;
    document.body.appendChild(bg);
    cur = { bg, box: bg.firstElementChild, id, opener, abort: new AbortController(), file: null };
    bg.addEventListener("click", (e) => { if (e.target === bg || e.target.closest("[data-x]")) close(); });
    document.addEventListener("keydown", onKey);
    cur.box.querySelector("[data-x]").focus();
    let info;
    try {
      const r = await fetch(`/api/live/incidents/${id}/share.json`, { signal: cur.abort.signal });
      if (r.status === 402) {   // sharing is a JAFO Pro feature
        close();
        if (window.jafoUpsell) window.jafoUpsell("pro", "share"); else location.href = "/pricing?need=pro";
        return;
      }
      if (!r.ok) throw new Error(r.status);
      info = await r.json();
    } catch (e) {
      if (cur) cur.box.querySelector(".jsc-sub").textContent = "Couldn't load this story's card. Try again in a moment.";
      return;
    }
    if (!cur || cur.id !== id) return;
    cur.info = info;
    render();
    if (info.video) makeVideo();
    else loadImageFile();
  }

  function render() {
    const { info, box } = cur;
    const phone = isPhone();
    const what = info.video ? `A video card with ${info.audio_sec} seconds of the radio traffic, ready for Instagram Stories and Reels.`
      : info.sensitive ? "An image card. Radio traffic isn't included for sensitive calls." : "An image card for Instagram Stories.";
    box.innerHTML = `<button type="button" class="jsc-close" data-x aria-label="Close">×</button>
      <h2 id="jsc-h">Share this story</h2><p class="jsc-sub">${esc(what)}</p>
      <div class="jsc-pv"><img src="${esc(info.png)}" alt="Share card preview: ${esc(info.title)}" data-pv></div>
      <div class="jsc-row"><button type="button" class="jsc-main" data-main ${info.video ? "disabled" : ""}>${info.video ? `<span class="jsc-spin" aria-hidden="true"></span>Making the video…` : phone ? "Share to Instagram" : "Download image"}</button></div>
      <div class="jsc-row">${info.video ? `<a class="jsc-btn" href="${esc(info.mp4)}&dl=1" download="jafo-${info.id}.mp4" data-dlv>Download video</a>` : ""}
        <a class="jsc-btn" href="${esc(info.png)}" download="jafo-${info.id}.png" target="_blank" rel="noopener">Image</a>
        <button type="button" data-cap>Copy caption</button></div>
      <div class="jsc-link"><code>${esc(info.short)}</code><button type="button" data-copy>Copy link</button></div>
      <p class="jsc-tip" data-msg role="status" hidden></p>
      <p class="jsc-tip">${phone ? "Tap the button, pick Instagram, then Story or Reel. Add a <b>Link</b> sticker and paste the link (it's copied for you) so people can tap through to hear every call."
        : "Download the video, send it to your phone, and post it as a Story or Reel. Add a Link sticker with the link above so people can hear every call."}</p>`;
    box.querySelector("[data-main]").addEventListener("click", primary);
    box.querySelector("[data-copy]").addEventListener("click", () => copy(info.short_url, "Link copied"));
    box.querySelector("[data-cap]").addEventListener("click", () => copy(info.caption, "Caption copied"));
  }

  async function makeVideo() {
    const c = cur; const btn = c.box.querySelector("[data-main]");
    try {
      const r = await fetch(c.info.mp4, { signal: c.abort.signal });
      if (!r.ok) {
        const msg = r.status === 429 ? "Lots of videos are being made right now. Try again in a few minutes." : "Couldn't make the video.";
        throw new Error(msg);
      }
      const blob = await r.blob();
      if (cur !== c) return;
      c.file = new File([blob], `jafo-${c.info.id}.mp4`, { type: "video/mp4" });
      c.blobUrl = URL.createObjectURL(blob);
      const pv = c.box.querySelector("[data-pv]");
      if (pv) {
        const v = document.createElement("video");
        v.src = c.blobUrl; v.poster = c.info.png; v.controls = true; v.playsInline = true; v.preload = "metadata";
        v.setAttribute("aria-label", "Share video preview"); pv.replaceWith(v);
      }
      btn.disabled = false;
      const native = isPhone() && canShareFiles(c.file);
      btn.textContent = native ? "Share to Instagram" : "Download video";
      const dl = c.box.querySelector("[data-dlv]"); if (dl && !native) dl.hidden = true;
    } catch (e) {
      if (e.name === "AbortError" || cur !== c) return;
      btn.disabled = false; btn.textContent = "Try again"; btn.dataset.retry = "1";
      flash(e.message || "Couldn't make the video.");
    }
  }

  async function loadImageFile() {
    const c = cur;
    try { const b = await (await fetch(c.info.png, { signal: c.abort.signal })).blob(); if (cur === c) c.file = new File([b], `jafo-${c.info.id}.png`, { type: "image/png" }); }
    catch (e) { /* download link still works */ }
  }

  async function primary(e) {
    const c = cur; const btn = e.currentTarget;
    if (btn.dataset.retry) { delete btn.dataset.retry; btn.disabled = true; btn.innerHTML = `<span class="jsc-spin" aria-hidden="true"></span>Making the video…`; return makeVideo(); }
    // copy the link first (needs the tap), so it's ready for Instagram's Link sticker
    // (not awaited: iOS only allows navigator.share straight from the tap)
    try { navigator.clipboard?.writeText(c.info.short_url).catch(() => {}); } catch (err) { /* ignore */ }
    if (c.file && isPhone() && canShareFiles(c.file)) {
      try { await navigator.share({ files: [c.file] }); flash("Link copied. Paste it into a Link sticker."); return; }
      catch (err) { if (err.name === "AbortError") return; }
    }
    const a = document.createElement("a");
    a.href = c.blobUrl || (c.info.video ? `${c.info.mp4}&dl=1` : c.info.png);
    a.download = c.file?.name || `jafo-${c.info.id}.${c.info.video ? "mp4" : "png"}`;
    document.body.appendChild(a); a.click(); a.remove();
    flash("Saved. The link is copied too.");
  }

  window.jafoShareCard = (id, opener) => open(+id, opener || document.activeElement);
  document.addEventListener("click", (e) => {
    const t = e.target.closest("[data-sharecard]"); if (!t) return;
    e.preventDefault(); e.stopPropagation();
    open(+t.dataset.sharecard, t);
  }, true);
})();
