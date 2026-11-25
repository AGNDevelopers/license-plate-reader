/* Console shell for /app and /history (web/console.css): the "Needs checking" badge + bell, "Last updated",
   the reader status line (History only; the Reader runs its own health check) and bottom-right toasts. Load after the page's own script. No page logic lives here. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const page = document.body.dataset.page;  // "reader" | "history"

  function stamp() {
    const el = $("lastUpdated");
    if (el) el.textContent = new Date().toLocaleTimeString();
  }

  /* plates waiting for a person's check, across all saved days (lpr_history.search -> todo) */
  async function todoCount() {
    try {
      const r = await fetch("/api/history?limit=1", { cache: "no-store", signal: AbortSignal.timeout(8000) });
      if (!r.ok) throw 0;
      const n = (await r.json()).todo || 0;
      document.querySelectorAll("[data-todo]").forEach((b) => { b.textContent = n; b.hidden = n <= 0; });
      const dot = $("bellDot"); if (dot) dot.hidden = n <= 0;
      const bell = $("bellBtn");
      if (bell) bell.title = n > 0 ? `${n} plate${n === 1 ? "" : "s"} need checking` : "No plates need checking";
      stamp();
    } catch { /* the status line already says when the reader is off */ }
  }

  /* History: the same "Reader on / off" line as the Reader page */
  async function health() {
    const dot = $("hsDot"), text = $("hsText");
    if (!dot) return;
    try {
      const r = await fetch("/api/health", { cache: "no-store", signal: AbortSignal.timeout(4000) });
      if (!r.ok) throw 0;
      dot.className = "dot on"; text.textContent = "Reader on";
      dot.parentElement.title = "The plate reader on this computer is running and ready.";
      stamp();
    } catch {
      dot.className = "dot err"; text.textContent = "Reader off";
      dot.parentElement.title = "The plate reader isn't running. Start it with start.bat, then refresh this page.";
    }
  }

  /* highlight the sidebar entry for what's on screen */
  function markNav() {
    let key = page === "reader" ? "reader" : "history";
    if (page === "history") {
      if (location.hash === "#summary") key = "summary";
      else if (location.hash === "#todo") key = "todo";
    }
    document.querySelectorAll(".cx-nav [data-nav]").forEach((a) => {
      if (a.dataset.nav === key) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    });
    const label = $("pageLabel");
    if (label) label.textContent = { reader: "Live reader", todo: "Needs checking", history: "History", summary: "Daily summary" }[key];
  }
  window.addEventListener("hashchange", markNav);
  document.querySelectorAll(".tabs a").forEach((a) => a.addEventListener("click", () => setTimeout(markNav)));  // History's own tabs use replaceState

  /* toasts */
  window.Console = {
    toast(message, kind = "info", title = "") {
      const host = $("toastHost"); if (!host) return;
      const el = document.createElement("div");
      el.className = `cx-toast ${kind}`;
      el.setAttribute("role", kind === "bad" || kind === "warn" ? "alert" : "status");
      el.innerHTML = `<div style="flex:1;min-width:0">${title ? "<b></b>" : ""}<span></span></div>`;
      if (title) el.querySelector("b").textContent = title;
      el.querySelector("span").textContent = message;
      host.appendChild(el);
      setTimeout(() => { el.style.transition = "opacity .3s"; el.style.opacity = "0"; setTimeout(() => el.remove(), 300); }, 4500);
    },
    refreshTodo: todoCount,
  };

  markNav(); todoCount(); health(); stamp();
  setInterval(todoCount, 10000);
  setInterval(health, 5000);
})();
