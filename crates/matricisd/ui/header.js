// The daemon puts this text in the head of each dashboard page. It must run before the first paint.
(() => { "use strict";
// Each tab opens its page at the place that the reader left: the task, or the commit and the folder.
// Only the address goes to the storage, no text of a task or of a commit.
const PLACES = "matricis-places";
const places = () => { try { return JSON.parse(sessionStorage.getItem(PLACES)) || {}; } catch { return {}; } };
addEventListener("pagehide", () => { try { sessionStorage.setItem(PLACES, JSON.stringify({ ...places(), [location.pathname]: location.search })); } catch { /* The tab then opens at the start. */ } });
document.addEventListener("DOMContentLoaded", () => {
  // Only the window of the app has this connection. The app then shows the same menu as its icon beside the clock.
  const menu = document.getElementById("app-menu");
  menu.hidden = !window.ipc;
  menu.addEventListener("click", () => window.ipc.postMessage("menu"));
  const saved = places();
  document.querySelectorAll(".app-header nav a").forEach(link => {
    if (link.pathname === location.pathname) link.addEventListener("click", event => { if (!event.ctrlKey && !event.shiftKey && !event.metaKey) event.preventDefault(); });
    else link.search = saved[link.pathname] || "";
  });
});
// Keep the picture of the old page until the new page sends "matricis-drawn", but not longer than HOLD_MS.
const HOLD_MS = 800;
const drawn = new Promise(resolve => { document.addEventListener("matricis-drawn", resolve, { once: true }); setTimeout(resolve, HOLD_MS); });
addEventListener("pagereveal", event => {
  event.viewTransition?.ready.then(() => {
    const fades = document.getAnimations().filter(item => item.effect?.pseudoElement?.startsWith("::view-transition"));
    fades.forEach(item => item.pause());
    drawn.then(() => fades.forEach(item => item.play()));
  }, () => { /* The browser made no transition. The page shows at once. */ });
});
})();
