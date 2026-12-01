/*
 * Camera orientation controls, shared by every page that shows the satellite's camera.
 *
 * The satellite firmware already flips the frame, and how she is mounted decides what looks right, so the console
 * lets you correct it by hand: "Flip ↔" mirrors left/right, "Flip ↕" turns it upside down. The choice is kept in this
 * browser (localStorage) and applies to the image and to the detection boxes drawn over it, on every page.
 *
 * A page opts in with an empty <div class="camflip"></div> next to its camera. Pages that build their camera later
 * (the dashboard) are picked up by the observer at the bottom.
 */
(function () {
  const KEY = "hl.camflip";
  const state = { h: false, v: true };          // default: upside-down correction only
  try { Object.assign(state, JSON.parse(localStorage.getItem(KEY) || "{}")); } catch { /* private window: keep defaults */ }

  const style = document.createElement("style");
  style.textContent =
    "#camera-img,#camera-feed-img,#cam-img,#cam-boxes,#boxes,img#cam{transform:var(--cam-tf,scale(1,-1))}" +
    ".camflip{display:flex;gap:.5rem;margin:.5rem 0;flex-wrap:wrap}" +
    ".camflip button{font:inherit;font-size:.82rem;padding:.25rem .7rem;border-radius:6px;cursor:pointer;" +
    "background:transparent;color:inherit;border:1px solid currentColor;opacity:.6}" +
    ".camflip button[aria-pressed=true]{opacity:1;font-weight:600}";
  document.head.appendChild(style);

  function apply() {
    document.documentElement.style.setProperty("--cam-tf", `scale(${state.h ? -1 : 1}, ${state.v ? -1 : 1})`);
    document.querySelectorAll(".camflip button").forEach((b) => b.setAttribute("aria-pressed", String(!!state[b.dataset.axis])));
  }

  function toggle(axis) {
    state[axis] = !state[axis];
    try { localStorage.setItem(KEY, JSON.stringify(state)); } catch { /* not persisted, still applied */ }
    apply();
  }

  function mount() {
    document.querySelectorAll(".camflip:not([data-ready])").forEach((host) => {
      host.dataset.ready = "1";
      [["h", "Flip ↔", "Mirror the camera left/right"], ["v", "Flip ↕", "Turn the camera upside down"]].forEach(([axis, label, tip]) => {
        const b = document.createElement("button");
        b.type = "button"; b.dataset.axis = axis; b.textContent = label; b.title = tip;
        b.addEventListener("click", () => toggle(axis));
        host.appendChild(b);
      });
    });
    apply();
  }

  // ---- feed health, shown in the image's top-right corner: fps, lost frames, and a connection dot ----
  // The camera is a polled snapshot, so "packet loss" here means frames that failed to load (the satellite did not
  // answer, or answered with an error) out of the frames requested, over the last 10 s. The dot is green while
  // frames arrive and few fail, amber when they are patchy or late, red when they have stopped. A deliberately
  // paused camera therefore reads "stalled" too.
  const CAM_IMG = "#camera-img,#camera-feed-img,#cam-img,img#cam";
  const FPS_WINDOW_MS = 4000, LOSS_WINDOW_MS = 10000;
  const feeds = new WeakMap();                  // img -> { events: [{t, ok}], badge, dot, l1, l2 }

  const badgeCss = document.createElement("style");
  badgeCss.textContent =
    ".camfps{position:absolute;z-index:5;pointer-events:none;font:600 .72rem/1.35 ui-monospace,Menlo,monospace;" +
    "padding:.3rem .5rem;border-radius:4px;background:rgba(0,0,0,.62);color:#fff;display:none;text-align:right;white-space:nowrap}" +
    ".camfps .dot{display:inline-block;width:.55rem;height:.55rem;border-radius:50%;margin-right:.35rem;vertical-align:baseline}";
  document.head.appendChild(badgeCss);

  function feedOf(img) {
    let f = feeds.get(img);
    if (!f) {
      const badge = document.createElement("div");
      badge.className = "camfps";
      badge.innerHTML = '<div class="l1"></div><div class="l2"><span class="dot"></span><span class="txt"></span></div>';
      const parent = img.parentElement;
      if (getComputedStyle(parent).position === "static") parent.style.position = "relative";
      parent.appendChild(badge);
      f = { events: [], badge, l1: badge.querySelector(".l1"), dot: badge.querySelector(".dot"), txt: badge.querySelector(".txt") };
      feeds.set(img, f);
    }
    return f;
  }

  function health(f, now) {
    f.events = f.events.filter((e) => now - e.t <= LOSS_WINDOW_MS);
    const okRecent = f.events.filter((e) => e.ok && now - e.t <= FPS_WINDOW_MS);
    let fps = 0;
    if (okRecent.length >= 2) {
      const span = (okRecent[okRecent.length - 1].t - okRecent[0].t) / 1000;
      if (span > 0) fps = (okRecent.length - 1) / span;
    }
    const failed = f.events.filter((e) => !e.ok).length;
    const loss = f.events.length ? (100 * failed) / f.events.length : 0;
    const lastOk = [...f.events].reverse().find((e) => e.ok);
    const age = lastOk ? (now - lastOk.t) / 1000 : Infinity;
    let colour = "#3ddc84", word = "ok";                                  // green
    if (age > 8 || (f.events.length && failed === f.events.length)) { colour = "#ff5252"; word = "stalled"; }
    else if (age > 3 || loss >= 10) { colour = "#ffb300"; word = "patchy"; }
    return { fps, loss, failed, total: f.events.length, age, colour, word };
  }

  function paint(img) {
    const f = feeds.get(img);
    if (!f) return;
    const shown = img.offsetParent !== null && img.offsetWidth > 0;       // hidden or removed image: no badge
    f.badge.style.display = shown ? "block" : "none";
    if (!shown) return;
    const h = health(f, performance.now());
    f.l1.textContent = h.fps.toFixed(1) + " fps";
    f.dot.style.background = h.colour;
    f.txt.textContent = `${h.word} · loss ${h.loss.toFixed(0)}% (${h.failed}/${h.total})` +
      (h.age > 3 && isFinite(h.age) ? ` · last ${h.age.toFixed(0)}s ago` : "");
    f.badge.title = "Frames that failed to load out of those requested in the last 10 s; the dot shows how the feed is doing";
    f.badge.style.top = (img.offsetTop + 6) + "px";
    f.badge.style.left = (img.offsetLeft + img.offsetWidth - f.badge.offsetWidth - 6) + "px";
  }

  function record(e, ok) {
    const img = e.target;
    if (!(img instanceof HTMLImageElement) || !img.matches(CAM_IMG)) return;
    feedOf(img).events.push({ t: performance.now(), ok });
    paint(img);
  }
  document.addEventListener("load", (e) => record(e, true), true);
  document.addEventListener("error", (e) => record(e, false), true);
  setInterval(() => document.querySelectorAll(CAM_IMG).forEach((img) => { if (feeds.has(img)) paint(img); }), 500);

  apply();
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mount); else mount();
  new MutationObserver(mount).observe(document.documentElement, { childList: true, subtree: true });
})();
