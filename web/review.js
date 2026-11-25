/* Plate review: a person checks a plate the reader wasn't sure of, and confirms or corrects it.
   Shared by the Reader (/app) and History (/history). Saves to POST /api/review (events/reviews.jsonl);
   the reader's own read is kept, the correction is stored beside it.

   PlateReview.open(items, { onSaved(item, row), start }) opens the review panel over a list (a
   queue: after each save it moves to the next). An item:
     { event_id, date, read, status, alternatives: [plate], alternatives_clear: [plate],
       thumb, scene, time, camera, review }
   onSaved gets the item and the updated history row from the server. */
(function () {
  "use strict";
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const norm = (s) => String(s || "").toUpperCase().replace(/[^0-9A-Z]/g, "");
  const STATUS = { likely: "Likely · please check", check: "Needs a manual check", confirmed: "Confirmed",
    reviewed: "Checked by a person", dismissed: "Not a plate" };

  const css = `
  .rv-dlg { border: 1px solid var(--line); padding: 0; border-radius: var(--r); background: var(--panel); color: var(--text);
    width: min(760px, calc(100vw - 24px)); box-shadow: 0 30px 80px rgba(0,0,0,.6); }
  .rv-dlg::backdrop { background: rgba(8, 10, 13, .7); }
  .rv { padding: 20px; display: grid; gap: 14px; max-height: calc(100vh - 32px); overflow: auto; }
  .rv-head { display: flex; align-items: center; gap: 12px; }
  .rv-head h2 { margin: 0; font: 800 18px var(--f-display); font-stretch: 125%; text-transform: uppercase; }
  .rv-head .rv-pos { color: var(--muted); font-size: 13px; }
  .rv-head .btn { margin-left: auto; }
  .rv-pics { display: grid; grid-template-columns: minmax(0, 1fr) 220px; gap: 12px; align-items: start; }
  @media (max-width: 640px) { .rv-pics { grid-template-columns: minmax(0, 1fr); } }
  .rv-scene { background: #000; border-radius: 8px; overflow: hidden; display: grid; place-items: center; min-height: 160px; }
  .rv-scene img { display: block; width: 100%; height: auto; max-height: 46vh; object-fit: contain; }
  .rv-crop { display: grid; gap: 6px; font-size: 12.5px; color: var(--muted); }
  .rv-crop img { width: 100%; image-rendering: auto; border-radius: 6px; background: #000; }
  .rv-read { font-size: 14px; display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; }
  .rv-read .plate { font-size: 16px; }
  .rv-meta { color: var(--muted); font-size: 12.5px; }
  .rv-choices { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .rv-choices .lbl { color: var(--muted); font-size: 13px; }
  .rv-alt { font: 700 14px var(--f-plate); letter-spacing: 1.5px; }
  .rv-alt.clear::after { content: " ●"; color: var(--good); font-size: 10px; vertical-align: 2px; }
  .rv-fix { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 8px; }
  .rv-fix input { padding: 10px 12px; border-radius: var(--r-sm); border: 1px solid var(--line); background: var(--bg-2); color: var(--text);
    font: 700 18px var(--f-plate); letter-spacing: 3px; text-transform: uppercase; min-width: 0; }
  .rv-fix input::placeholder { font: 400 14px var(--f-body); letter-spacing: 0; text-transform: none; color: #6b747e; }
  .rv-foot { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; border-top: 1px solid var(--line); padding-top: 14px; }
  .rv-foot .rv-help { margin-left: auto; color: var(--muted); font-size: 12px; }
  .rv-msg { font-size: 13.5px; border-radius: 6px; padding: 8px 12px; }
  .rv-msg.ok { background: var(--good-soft); color: var(--good); }
  .rv-msg.err { background: var(--warn-soft); color: var(--warn); }
  .rv-done { text-align: center; padding: 30px 10px; display: grid; gap: 8px; }
  .rv-done b { font: 800 18px var(--f-display); font-stretch: 125%; text-transform: uppercase; color: var(--good); }
  kbd { font: 600 11px var(--f-plate); background: var(--panel-2); border: 1px solid var(--line); border-radius: 4px; padding: 0 5px; }`;

  let dlg, items = [], idx = 0, opts = {}, saved = 0;

  function ensure() {
    if (dlg) return;
    const st = document.createElement("style"); st.textContent = css; document.head.appendChild(st);
    dlg = document.createElement("dialog"); dlg.className = "rv-dlg"; dlg.setAttribute("aria-label", "Check a plate");
    document.body.appendChild(dlg);
    dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); });
    dlg.addEventListener("keydown", (e) => {
      // Enter in the box: save what's typed; with the box empty, the reader's read is right.
      if (e.key === "Enter" && e.target.id === "rvInput") {
        e.preventDefault();
        if (e.target.value.trim()) save("correct", e.target.value);
        else if (items[idx]?.read) save("confirm");
        else msg("Type the plate as it is written on the car.", "err");
      }
    });
  }

  async function save(action, plate) {
    const it = items[idx];
    if (action === "correct" && norm(plate) === norm(it.read) && it.read) action = "confirm";
    if (action === "correct" && norm(plate).length < 2) { msg("Type the plate as it is written on the car.", "err"); return; }
    let res;
    try {
      const r = await fetch("/api/review", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ event_id: it.event_id, date: it.date, action, plate: action === "correct" ? norm(plate) : undefined }) });
      res = await r.json();
      if (!r.ok) throw new Error(res.error || "Couldn't save");
    } catch (e) { msg(e.message === "Failed to fetch" ? "The reader isn't running, so this couldn't be saved." : e.message, "err"); return; }
    saved += action !== "undo";
    Object.assign(it, { status: res.status, review: res.review, plate: res.plate });
    if (opts.onSaved) opts.onSaved(it, res);
    if (action === "undo") { render(`Back to "${STATUS[res.status] || res.status}".`); return; }
    if (items.length > 1) next(); else { dlg.close(); }
  }

  function next() {
    const from = idx;
    for (let k = 1; k <= items.length; k++) {
      const j = (from + k) % items.length;
      if (items[j].status === "likely" || items[j].status === "check") { idx = j; render(); return; }
    }
    finished();
  }

  function finished() {
    dlg.innerHTML = `<div class="rv"><div class="rv-head"><h2>Check plates</h2><button class="btn ghost" data-close>Close</button></div>
      <div class="rv-done"><b>All checked</b><span>${saved ? `${saved} plate${saved === 1 ? "" : "s"} checked. ` : ""}Nothing left to check here.</span></div></div>`;
    dlg.querySelector("[data-close]").onclick = () => dlg.close();
  }

  function msg(text, kind) { const m = dlg.querySelector(".rv-msg"); if (m) { m.textContent = text; m.className = `rv-msg ${kind}`; m.hidden = false; } }

  function render(note) {
    const it = items[idx];
    const queue = items.length > 1;
    const left = items.filter((x) => x.status === "likely" || x.status === "check").length;
    const alts = (it.alternatives || []).filter((a) => norm(a) !== norm(it.read));
    const clear = new Set(it.alternatives_clear || []);
    const done = it.status === "reviewed" || it.status === "dismissed";
    const big = it.scene || it.thumb;
    dlg.innerHTML = `<div class="rv">
      <div class="rv-head"><h2>Check plate</h2>${queue ? `<span class="rv-pos">${left} left to check</span>` : ""}<button class="btn ghost" data-close>Close</button></div>
      <div class="rv-pics">
        <div class="rv-scene">${big ? `<img src="${esc(big)}" alt="The vehicle and its plate">` : `<span class="rv-meta">No picture kept for this one.</span>`}</div>
        <div class="rv-crop">${it.thumb && it.scene ? `<span>What the reader saw</span><img src="${esc(it.thumb)}" alt="Plate as the reader saw it">` : ""}
          <span class="rv-meta">${esc(it.date)} ${esc(it.time || "")}${it.camera ? ` · ${esc(it.camera)}` : ""}</span></div>
      </div>
      <div class="rv-read">The reader read <span class="plate">${esc(it.read || "nothing")}</span>
        <span class="rv-meta">${STATUS[done ? it.status : it.status] || ""}</span>
        ${done && it.review ? `<span class="rv-meta">· ${it.review.action === "dismiss" ? "marked as not a plate" : `checked as <b>${esc(it.review.plate)}</b>`} at ${esc(it.review.at)}</span>` : ""}</div>
      <div class="rv-msg" ${note ? "" : "hidden"}>${note ? esc(note) : ""}</div>
      ${it.read ? `<div class="rv-choices"><button class="btn primary" data-confirm>✓ ${esc(it.read)} is right</button>
        ${alts.length ? `<span class="lbl">or tap:</span>${alts.map((a) => `<button class="btn rv-alt${clear.has(a) ? " clear" : ""}" data-alt="${esc(a)}" title="${clear.has(a) ? "Also read clearly by the reader" : "Another possible reading"}">${esc(a)}</button>`).join("")}` : ""}</div>` : ""}
      <div class="rv-fix"><input id="rvInput" placeholder="Or type the plate as written on the car" autocomplete="off" spellcheck="false" aria-label="Correct plate">
        <button class="btn primary" data-fix>Save</button></div>
      <div class="rv-foot">
        <button class="btn" data-dismiss title="A sign, a sticker or another vehicle part, not a number plate">Not a plate</button>
        ${queue ? `<button class="btn" data-skip>Skip</button>` : ""}
        ${done ? `<button class="btn ghost" data-undo>Undo my check</button>` : ""}
        <span class="rv-help"><kbd>Enter</kbd> saves what you typed${it.read ? ", or with the box empty confirms the read" : ""}${queue ? ", then shows the next" : ""}</span>
      </div></div>`;
    dlg.querySelector("[data-close]").onclick = () => dlg.close();
    dlg.querySelector("[data-confirm]")?.addEventListener("click", () => save("confirm"));
    dlg.querySelectorAll("[data-alt]").forEach((b) => b.onclick = () => save("correct", b.dataset.alt));
    dlg.querySelector("[data-fix]").onclick = () => save("correct", dlg.querySelector("#rvInput").value);
    dlg.querySelector("[data-dismiss]").onclick = () => save("dismiss");
    dlg.querySelector("[data-skip]")?.addEventListener("click", () => {
      const j = items.findIndex((x, k) => k > idx && (x.status === "likely" || x.status === "check"));
      if (j >= 0) { idx = j; render(); } else next();
    });
    dlg.querySelector("[data-undo]")?.addEventListener("click", () => save("undo"));
    setTimeout(() => dlg.querySelector("#rvInput")?.focus(), 30);
  }

  window.PlateReview = {
    open(list, o = {}) {
      ensure();
      items = list.filter((x) => x && x.event_id && x.date); opts = o; saved = 0;
      if (!items.length) return false;
      idx = Math.min(Math.max(0, o.start || 0), items.length - 1);
      render();
      if (!dlg.open) dlg.showModal();
      return true;
    },
    needsReview: (it) => it && (it.status === "likely" || it.status === "check"),
    STATUS,
  };
})();
