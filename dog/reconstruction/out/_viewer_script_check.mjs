
import * as THREE from "./vendor/three.module.min.js";

// ---- scene -----------------------------------------------------------------
const scene = new THREE.Scene();
scene.background = new THREE.Color(0x071c11);
scene.fog = new THREE.FogExp2(0x071c11, 0.035);

const camera = new THREE.PerspectiveCamera(55, innerWidth / innerHeight, 0.05, 200);
const renderer = new THREE.WebGLRenderer({ antialias: true });
renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
renderer.setSize(innerWidth, innerHeight);
document.body.appendChild(renderer.domElement);

const grid = new THREE.GridHelper(20, 40, 0x1d5235, 0x113322);
grid.position.y = -1.2;
scene.add(grid);

// The cloud arrives in the camera's own frame: +x right, +y up, +z forward.
// Three.js looks down -z, so the whole cloud is turned to face the viewer.
const room = new THREE.Group();
room.rotation.y = Math.PI;
scene.add(room);

const geometry = new THREE.BufferGeometry();
geometry.setAttribute("position", new THREE.BufferAttribute(new Float32Array(0), 3));
geometry.setAttribute("color", new THREE.BufferAttribute(new Float32Array(0), 3));
const points = new THREE.Points(geometry, new THREE.PointsMaterial({
  size: 0.035, vertexColors: true, sizeAttenuation: true,
}));
room.add(points);

// ---- the fly ---------------------------------------------------------------
// Oversized, chunky, deliberately janky: low-poly primitives in wireframe,
// no asset sourcing. A better model drops in later (AGENT-27).
function fly() {
  const group = new THREE.Group();
  // The parts are built along +X. The hover animation owns the avatar's own
  // rotation.y, so the resting 90 deg CCW turn lives on an inner group it
  // cannot overwrite (+Y is counter-clockwise seen from above).
  const turned = new THREE.Group();
  turned.rotation.y = Math.PI / 2;
  group.add(turned);
  const wire = (geo, colour) => new THREE.LineSegments(
    new THREE.WireframeGeometry(geo),
    new THREE.LineBasicMaterial({ color: colour }));

  const body = wire(new THREE.IcosahedronGeometry(0.42, 0), 0x4dff8c);
  body.scale.set(1.5, 0.95, 1);
  turned.add(body);

  const head = wire(new THREE.IcosahedronGeometry(0.3, 0), 0x9dffc4);
  head.position.set(0.62, 0.1, 0);
  turned.add(head);

  for (const side of [-1, 1]) {
    const eye = wire(new THREE.IcosahedronGeometry(0.17, 0), 0xff6b6b);
    eye.position.set(0.76, 0.16, 0.17 * side);
    turned.add(eye);

    const wing = wire(new THREE.ConeGeometry(0.3, 1.15, 3), 0xd8ffe8);
    wing.rotation.set(Math.PI / 2, 0, side * 0.5);
    wing.position.set(-0.15, 0.4, 0.62 * side);
    turned.add(wing);

    for (const [index, forward] of [0.3, 0, -0.3].entries()) {
      const leg = wire(new THREE.CylinderGeometry(0.035, 0.02, 0.6, 3), 0x7fbf9a);
      leg.position.set(forward, -0.42, 0.26 * side);
      leg.rotation.z = side * 0.55;
      leg.rotation.x = (index - 1) * 0.25;
      turned.add(leg);
    }
  }
  return group;
}
const avatar = fly();
scene.add(avatar);

// The dog: the same low-poly wireframe treatment as the fly, built along
// the same +X axis the fly's hover animation turns. One avatar on screen
// at a time -- the fly stands in for her autonomous fruitfly mode, this
// one for every other mode (room-mapping session, 2026-11-01).
function dog() {
  const group = new THREE.Group();
  const turned = new THREE.Group();
  turned.rotation.y = Math.PI / 2;
  group.add(turned);
  const wire = (geo, colour) => new THREE.LineSegments(
    new THREE.WireframeGeometry(geo),
    new THREE.LineBasicMaterial({ color: colour }));

  const body = wire(new THREE.BoxGeometry(0.9, 0.34, 0.34), 0xd8ffe8);
  body.position.y = 0.26;
  turned.add(body);

  const head = wire(new THREE.BoxGeometry(0.3, 0.28, 0.26), 0x9dffc4);
  head.position.set(0.56, 0.34, 0);
  turned.add(head);

  for (const side of [-1, 1]) {
    const ear = wire(new THREE.ConeGeometry(0.07, 0.17, 3), 0x9dffc4);
    ear.position.set(0.6, 0.5, 0.1 * side);
    turned.add(ear);
    for (const forward of [0.32, -0.32]) {
      const leg = wire(new THREE.CylinderGeometry(0.04, 0.045, 0.3, 4), 0x7fbf9a);
      leg.position.set(forward, 0.09, 0.13 * side);
      turned.add(leg);
    }
  }
  return group;
}
const dogAvatar = dog();
dogAvatar.visible = false;
scene.add(dogAvatar);

// Whichever avatar is showing sits on this base position; the hover
// animation below adds its bob/turn on top rather than owning the
// position outright, so a live pose can move the avatar without
// fighting the idle animation.
const avatarBase = new THREE.Vector3(0, 0, 0);
let avatarHeadingRad = 0;

// ---- a hand-rolled orbit (one less vendored file) --------------------------
// theta starts half a turn round because the room above is rotated by PI to
// bring it in front of the camera: viewed from +z that rotation also swaps
// left and right against the photo, so the opening view is taken from the
// side she was looking from, where screen-right is the photo's right.
const orbit = { theta: 0.5 + Math.PI, phi: 1.15, radius: 6.5, dragging: false, x: 0, y: 0 };
function place() {
  const { theta, phi, radius } = orbit;
  camera.position.set(
    radius * Math.sin(phi) * Math.sin(theta),
    radius * Math.cos(phi),
    radius * Math.sin(phi) * Math.cos(theta));
  camera.lookAt(0, 0, 0);
}
place();
renderer.domElement.addEventListener("pointerdown", (event) => {
  orbit.dragging = true; orbit.x = event.clientX; orbit.y = event.clientY;
});
addEventListener("pointerup", () => { orbit.dragging = false; });
addEventListener("pointermove", (event) => {
  if (!orbit.dragging) return;
  orbit.theta -= (event.clientX - orbit.x) * 0.006;
  orbit.phi = Math.min(Math.PI - 0.12, Math.max(0.12,
    orbit.phi - (event.clientY - orbit.y) * 0.006));
  orbit.x = event.clientX; orbit.y = event.clientY;
  place();
});
renderer.domElement.addEventListener("wheel", (event) => {
  event.preventDefault();
  orbit.radius = Math.min(40, Math.max(1.2, orbit.radius * (1 + Math.sign(event.deltaY) * 0.1)));
  place();
}, { passive: false });
addEventListener("resize", () => {
  camera.aspect = innerWidth / innerHeight;
  camera.updateProjectionMatrix();
  renderer.setSize(innerWidth, innerHeight);
});

let spin = 0;
(function animate() {
  requestAnimationFrame(animate);
  spin += 0.02;
  const current = dogAvatar.visible ? dogAvatar : avatar;
  current.position.set(avatarBase.x, avatarBase.y + Math.sin(spin) * 0.06, avatarBase.z);
  current.rotation.y = avatarHeadingRad + Math.sin(spin * 0.3) * 0.12;
  renderer.render(scene, camera);
})();

// ---- the occupancy grid -----------------------------------------------------
// Low-poly wireframe blocks, occupied cells only (free/unknown add nothing
// a reader needs). World frame (x east, y north, metres) onto the floor
// plane the GridHelper already sits on: scene x = world x, scene z =
// -world y (north reads as "away from camera"), scene y = the floor.
const FLOOR_Y = -1.2;
const mapGroup = new THREE.Group();
scene.add(mapGroup);
let mapBlocks = [];       // reused THREE.Mesh pool, grown on demand

function cellMesh() {
  const mesh = new THREE.Mesh(
    new THREE.BoxGeometry(1, 1, 1),
    new THREE.MeshBasicMaterial({ color: 0x4dff8c, wireframe: true }));
  mapGroup.add(mesh);
  return mesh;
}

function worldToScene(x, y) {
  return [x, -y];
}

// A cell that just changed occupancy (either direction) flashes amber for
// a couple of seconds -- cheapest possible way to make "a moved wall
// updates the map" visible on screen rather than something read off a
// counter (embellishment, 2026-11-01, flagged in the scratchpad).
const FLIP_FLASH_MS = 2500;
const FLIP_COLOUR = 0xffd34d, SETTLED_COLOUR = 0x4dff8c;
let prevCellState = new Map();   // "cx,cy" -> last known state
let flippedAt = new Map();       // "cx,cy" -> performance.now() of its last flip

function renderGrid(data) {
  const res = data.resolutionM || 0.1;
  const now = performance.now();
  const toDraw = [];
  for (const [cx, cy, state] of (data.cells || [])) {
    const key = `${cx},${cy}`;
    const previous = prevCellState.get(key);
    if (previous !== undefined && previous !== state) flippedAt.set(key, now);
    prevCellState.set(key, state);
    const flipped = (now - (flippedAt.get(key) ?? -Infinity)) < FLIP_FLASH_MS;
    if (state === "o" || (flipped && previous === "o")) toDraw.push({ cx, cy, flipped });
  }
  while (mapBlocks.length < toDraw.length) mapBlocks.push(cellMesh());
  toDraw.forEach(({ cx, cy, flipped }, index) => {
    const [sx, sz] = worldToScene((cx + 0.5) * res, (cy + 0.5) * res);
    const mesh = mapBlocks[index];
    mesh.scale.set(res * 0.92, res * 1.4, res * 0.92);
    mesh.position.set(sx, FLOOR_Y + (res * 1.4) / 2, sz);
    mesh.material.color.setHex(flipped ? FLIP_COLOUR : SETTLED_COLOUR);
    mesh.visible = true;
  });
  for (let i = toDraw.length; i < mapBlocks.length; i++) mapBlocks[i].visible = false;

  const pose = data.pose;
  if (pose && typeof pose.x === "number") {
    const [sx, sz] = worldToScene(pose.x, pose.y);
    avatarBase.set(sx, FLOOR_Y, sz);
    avatarHeadingRad = -(pose.heading || 0) * Math.PI / 180;
  }
}

// ---- the cloud socket ------------------------------------------------------
// Binary, not JSON: 20,000 points is ~300 KB here and lands straight in a
// BufferAttribute. /topic on the orchestrator stays for toggle and settings.
const status = document.getElementById("status");
const errorBox = document.getElementById("error");

function showError(text) {
  errorBox.style.display = text ? "block" : "none";
  errorBox.textContent = text || "";
}

function applyCloud(buffer) {
  const view = new DataView(buffer);
  const magic = String.fromCharCode(view.getUint8(0), view.getUint8(1),
                                    view.getUint8(2), view.getUint8(3));
  if (magic !== "FLYC") { showError(`unknown cloud frame ${magic}`); return; }
  const count = view.getUint32(4, true);
  const stride = view.getUint32(8, true);
  const positions = new Float32Array(count * 3);
  const colours = new Float32Array(count * 3);
  let offset = 16;
  for (let i = 0; i < count; i++) {
    positions[i * 3] = view.getFloat32(offset, true);
    positions[i * 3 + 1] = view.getFloat32(offset + 4, true);
    positions[i * 3 + 2] = view.getFloat32(offset + 8, true);
    colours[i * 3] = view.getUint8(offset + 12) / 255;
    colours[i * 3 + 1] = view.getUint8(offset + 13) / 255;
    colours[i * 3 + 2] = view.getUint8(offset + 14) / 255;
    offset += stride;
  }
  geometry.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  geometry.setAttribute("color", new THREE.BufferAttribute(colours, 3));
  geometry.computeBoundingSphere();
  return count;
}

function connect() {
  const socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/cloud`);
  socket.binaryType = "arraybuffer";
  socket.onmessage = (event) => {
    if (typeof event.data === "string") return;    // keepalive
    const count = applyCloud(event.data);
    if (count !== undefined) refreshState();
  };
  socket.onclose = () => {
    status.textContent = "socket closed, retrying...";
    setTimeout(connect, 2000);                     // the last cloud stays on screen
  };
  socket.onerror = () => socket.close();
}
connect();

// ---- controls --------------------------------------------------------------
const SETTINGS = ["source", "model", "pointDensity", "confidenceCutoff",
                  "edgeReject", "hfovDeg", "nearM", "farM", "captureIntervalS"];

async function refreshState() {
  const state = await (await fetch("/state")).json();
  const last = state.lastCapture;
  status.textContent = [
    `points   ${state.points}`,
    `source   ${state.source}${state.looping ? " (looping)" : ""}`,
    last ? `provider ${last.provider.replace("ExecutionProvider", "")}` : "provider -",
    last ? `depth    ${last.inferenceMs} ms / total ${last.totalMs} ms` : "depth    -",
    last ? `frame    ${last.frameSize[0]}x${last.frameSize[1]}, ${last.frameBytes} B` : "frame    -",
  ].join("\n");
  showError(state.lastError || "");
  return state;
}

async function loadSettings() {
  const { settings } = await (await fetch("/settings")).json();
  const models = await (await fetch("/models")).json();
  const select = document.getElementById("model");
  select.innerHTML = models.models.map((name) =>
    `<option value="${name}"${name === settings.model ? " selected" : ""}>${name}</option>`).join("");
  for (const key of SETTINGS) {
    const field = document.getElementById(key);
    if (field && key !== "model") field.value = settings[key];
  }
}

for (const key of SETTINGS) {
  document.getElementById(key).addEventListener("change", async (event) => {
    const raw = event.target.value;
    const value = event.target.type === "number" ? Number(raw) : raw;
    const reply = await (await fetch("/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ [key]: value }),
    })).json();
    event.target.value = reply.settings[key];      // show what was clamped to
    showError(reply.notes.join(" · "));
    const state = await refreshState();
    if (key === "source") setLiveAdapter(state.source === "adapter");
  });
}

const shot = document.getElementById("shot");
const shotbox = document.getElementById("shotbox");
function showShot() {
  // Cache-busted: the path never changes, only the picture behind it.
  shot.src = `/frame?t=${Date.now()}`;
}
shot.addEventListener("load", () => { shotbox.hidden = false; });
shot.addEventListener("error", () => { shotbox.hidden = true; });

// Only the width is ever chosen. The height follows the frame's own pixel
// ratio, so the preview cannot be stretched away from what the camera sent
// - and a firmware change to a different frame size re-locks it on load.
const SHOT_WIDTH_KEY = "flyview.shot.width";
const MIN_W = 90;
function aspect() {
  return (shot.naturalWidth && shot.naturalHeight)
      ? shot.naturalWidth / shot.naturalHeight : 4 / 3;
}
function sizeShot(width) {
  const max = Math.min(window.innerWidth * 0.7, window.innerHeight * 0.7 * aspect());
  const w = Math.round(Math.max(MIN_W, Math.min(width, max)));
  shotbox.style.width = `${w}px`;
  shotbox.style.height = `${Math.round(w / aspect())}px`;
  return w;
}
try {
  const saved = Number(localStorage.getItem(SHOT_WIDTH_KEY));
  if (saved) sizeShot(saved);
} catch (error) { /* no stored width, keep the default */ }
shot.addEventListener("load", () => sizeShot(shotbox.clientWidth));

const handle = document.getElementById("shothandle");
handle.addEventListener("pointerdown", (event) => {
  event.preventDefault();
  handle.setPointerCapture(event.pointerId);
  const startX = event.clientX, startW = shotbox.clientWidth;
  const drag = (move) => sizeShot(startW + (startX - move.clientX));  // left = bigger
  const drop = () => {
    handle.removeEventListener("pointermove", drag);
    handle.removeEventListener("pointerup", drop);
    handle.removeEventListener("pointercancel", drop);
    try {
      localStorage.setItem(SHOT_WIDTH_KEY, String(shotbox.clientWidth));
    } catch (error) { /* the size just will not persist */ }
  };
  handle.addEventListener("pointermove", drag);
  handle.addEventListener("pointerup", drop);
  handle.addEventListener("pointercancel", drop);
});

// The timeline. Nodes are placed by the moment they were taken, so a burst
// of captures bunches up and a pause opens a gap - that shape is the point.
// It never scrolls: zoom is the only way through, and "fit" always gets you
// back to the whole scan.
const timeline = document.getElementById("timeline");
const nodesEl = document.getElementById("tl-nodes");
const scanInfo = document.getElementById("scaninfo");
const NODE_MARGIN = 26;            // keeps the first and last node off the edges
let tlPoints = [], selectedId = null, pxPerSecond = null;

function trackWidth() {
  return Math.max(120, timeline.clientWidth - 66 - NODE_MARGIN * 2);
}

function fitZoom() {
  if (tlPoints.length < 2) return 1;
  const span = tlPoints[tlPoints.length - 1].at - tlPoints[0].at;
  return span > 0 ? trackWidth() / span : 1;
}

function layoutTimeline() {
  if (!tlPoints.length) return;
  if (pxPerSecond === null) pxPerSecond = fitZoom();
  const first = tlPoints[0].at;
  const at = (point) => NODE_MARGIN + (point.at - first) * pxPerSecond;
  nodesEl.querySelectorAll("button").forEach((node) => {
    const point = tlPoints.find((p) => String(p.id) === node.dataset.id);
    node.style.left = `${at(point)}px`;
  });
  nodesEl.querySelectorAll(".tl-time").forEach((label) => {
    const point = tlPoints.find((p) => String(p.id) === label.dataset.id);
    label.style.left = `${at(point)}px`;
  });
  // No scrollbar, so the view is panned for you: the selected node is held
  // in sight, and a scan narrower than the bar simply sits at the start.
  const total = at(tlPoints[tlPoints.length - 1]) + NODE_MARGIN;
  const width = trackWidth() + NODE_MARGIN * 2;
  let shift = 0;
  if (total > width) {
    const focus = tlPoints.find((p) => p.id === selectedId) || tlPoints[tlPoints.length - 1];
    shift = Math.min(0, Math.max(width - total, width / 2 - at(focus)));
  }
  nodesEl.style.transform = `translateX(${shift}px)`;
}

function zoom(factor) {
  pxPerSecond = Math.max(0.02, Math.min((pxPerSecond ?? fitZoom()) * factor, 400));
  layoutTimeline();
}

document.getElementById("tl-zoom").addEventListener("click", (event) => {
  const how = event.target.closest("button")?.dataset.zoom;
  if (how === "in") zoom(1.6);
  else if (how === "out") zoom(1 / 1.6);
  else if (how === "fit") { pxPerSecond = fitZoom(); layoutTimeline(); }
});
timeline.addEventListener("wheel", (event) => {
  event.preventDefault();
  zoom(event.deltaY < 0 ? 1.25 : 1 / 1.25);
}, { passive: false });
window.addEventListener("resize", layoutTimeline);

async function refreshTimeline() {
  let data;
  try {
    data = await (await fetch("/captures")).json();
  } catch (error) { return; }
  tlPoints = data.captures || [];
  selectedId = data.selected;
  timeline.hidden = tlPoints.length === 0;
  scanInfo.hidden = tlPoints.length === 0;
  nodesEl.innerHTML = tlPoints.map((point) => {
    const when = new Date(point.at * 1000).toLocaleTimeString();
    const count = point.cloud?.points ?? 0;
    return `<button data-id="${point.id}" aria-current="${point.id === selectedId}"` +
        ` title="${when} · ${count} points">${point.id}</button>` +
        `<span class="tl-time" data-id="${point.id}">${when.slice(0, 5)}</span>`;
  }).join("");
  layoutTimeline();
  renderScanInfo(tlPoints.find((p) => p.id === selectedId));
}

// Everything that point knew, not only what it looked like: the room as it
// stood there, the ranger, the head angle, the WiFi it could hear.
function renderScanInfo(point) {
  if (!point) { scanInfo.hidden = true; return; }
  const t = point.telemetry || {};
  const room = point.room;
  const rows = [];
  const add = (label, value) => { if (value !== undefined && value !== null && value !== "") rows.push([label, value]); };

  add("taken", new Date(point.at * 1000).toLocaleTimeString());
  add("this frame", `${(point.cloud?.points ?? 0).toLocaleString()} points`);
  if (room) {
    add("room here", `${room.points.toLocaleString()} points from ${room.frames} capture${room.frames === 1 ? "" : "s"}`);
    add("agreement", `${room.agreement.mean} captures per voxel, up to ${room.agreement.max}`);
    add("voxel", `${(room.voxelM * 100).toFixed(1)} cm`);
  }
  add("sonar", t.rangeCm == null ? (t.gated ? "gated (stationary)" : "no echo")
      : `${t.rangeCm} cm${t.rangeOk ? "" : " (miss)"}`);
  add("head", t.panDeg == null ? null : `${t.panDeg}°`);
  add("pose", t.x == null ? null : `${t.x}, ${t.y} m · ${t.heading}° · drift ${t.driftM} m`);
  add("yaw", t.yaw == null ? null : `${t.yaw}°`);
  add("battery", t.battery == null ? null : `${t.battery}%`);
  add("doing", t.behavior || t.command);
  if (t.wifi?.aps?.length) {
    const best = [...t.wifi.aps].sort((a, b) => b.rssi - a.rssi).slice(0, 3)
        .map((ap) => `${ap.ssid || ap.bssid} ${ap.rssi}`).join(", ");
    add("wifi", `${t.wifi.aps.length} APs · ${best}`);
  }
  add("satellite", t.satelliteRssi == null ? null : `${t.satelliteRssi} dBm`);

  scanInfo.hidden = false;
  scanInfo.innerHTML = `<h2>point ${point.id}${point.accumulated ? " · room so far" : ""}</h2>` +
      `<dl>${rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>`;
}

nodesEl.addEventListener("click", async (event) => {
  const node = event.target.closest("button[data-id]");
  if (!node) return;
  try {
    const shown = await (await fetch(`/captures/${node.dataset.id}/select`,
        { method: "POST" })).json();
    renderScanInfo(shown);
  } catch (error) { showError(String(error)); return; }
  showShot();                       // /frame follows the selection
  refreshTimeline();
  refreshState();
});

const button = document.getElementById("capture");
button.addEventListener("click", async () => {
  button.disabled = true;
  button.textContent = "LOOKING...";
  try {
    const reply = await fetch("/capture", { method: "POST" });
    if (!reply.ok) showError((await reply.json()).detail || "capture failed");
  } catch (error) {
    showError(String(error));
  } finally {
    button.disabled = false;
    button.textContent = "CAPTURE";
    showShot();
    refreshTimeline();
    refreshState();
  }
});

// The head scan: one request that takes several seconds, because each
// angle needs the neck to settle before the frame is worth taking. There is
// no progress stream, so the button counts the expected angles itself and
// says plainly that it is an estimate rather than a report.
const scanButton = document.getElementById("headscan");
const scanProgress = document.getElementById("scanprogress");

function scanTicker(angles, settleS) {
  const total = angles.length;
  const perAngle = (settleS + 0.7) * 1000;      // settle plus a rough inference
  let done = 0;
  scanProgress.hidden = false;
  scanProgress.innerHTML = `<span class="label"></span><div class="bar"><i></i></div>`;
  const label = scanProgress.querySelector(".label");
  const fill = scanProgress.querySelector("i");
  const tick = () => {
    done = Math.min(done + 1, total);
    label.textContent = `panning to ${angles[Math.min(done, total) - 1]}° ` +
        `(${done} of ${total}, estimated)`;
    fill.style.width = `${(done / total) * 100}%`;
  };
  tick();
  const timer = setInterval(tick, perAngle);
  return {
    stop: (text) => {
      clearInterval(timer);
      label.textContent = text;
      fill.style.width = "100%";
    },
  };
}

scanButton.addEventListener("click", async () => {
  let defaults = { angles: [-60, -30, 0, 30, 60], settleS: 0.9 };
  try {
    const state = await (await fetch("/scan")).json();
    if (state.defaults) defaults = state.defaults;
  } catch (error) { /* the defaults above are the server's own */ }

  scanButton.disabled = true;
  scanButton.textContent = "SCANNING...";
  const ticker = scanTicker(defaults.angles, defaults.settleS);
  try {
    const reply = await fetch("/scan", { method: "POST" });
    const body = await reply.json();
    if (!reply.ok) {
      ticker.stop(body.detail || "the scan failed");
      showError(body.detail || "the scan failed");
    } else {
      const failed = (body.failures || []).length;
      ticker.stop(`${body.captures.length} of ${body.angles.length} captured` +
          `${failed ? `, ${failed} failed` : ""}` +
          `${body.room ? ` - room ${body.room.points.toLocaleString()} points ` +
              `from ${body.room.frames}` : ""}` +
          `${body.sensorLease ? "" : " (ranger gated: no sensor lease)"}`);
    }
  } catch (error) {
    ticker.stop(String(error));
    showError(String(error));
  } finally {
    scanButton.disabled = false;
    scanButton.textContent = "HEAD SCAN";
    showShot();
    refreshTimeline();
    refreshState();
  }
});

// ---- the map: LIVE / SNAPSHOTS / REPLAY -------------------------------------
// Both SNAPSHOTS ("pick one and look at it") and REPLAY ("the frozen
// cumulative map up to a chosen point") read the same frozen-grid rows --
// a snapshot already *is* the cumulative grid at one instant, sweep- or
// capture-triggered, so there is nothing a "replay" needs that a snapshot
// does not already have. Simplification flagged in the scratchpad rather
// than building a second, separate store for the same shape of data.
const mapModeSelect = document.getElementById("mapMode");
const mapSnapshotRow = document.getElementById("mapSnapshotRow");
const mapSnapshotSelect = document.getElementById("mapSnapshot");
const mapStatus = document.getElementById("mapstatus");
const mapFlyControls = document.getElementById("mapFlyControls");
const mapErrorBox = document.getElementById("maperror");
const mapSweepButton = document.getElementById("mapSweep");
let liveAdapter = false;    // set by refreshState(); gates all map polling
let currentSnapshots = [];

function formatMapStatus(data, label) {
  const counts = data.counts || {};
  const pose = data.pose;
  const lines = [`${label}  v${data.version ?? "-"}`,
    `cells  ${counts.occupied ?? 0} occupied / ${counts.free ?? 0} free`];
  if (pose && typeof pose.x === "number") {
    lines.push(`pose   ${pose.x.toFixed(2)}, ${pose.y.toFixed(2)} m · ${Math.round(pose.heading ?? 0)}°`);
  }
  return lines.join("\n");
}

function formatSessionLine(session) {
  if (!session || session.id == null) return "";
  const runtime = Math.round((session.runtimeS ?? 0) / 60);
  const battery = session.batteryNow;
  return `\nsession #${session.id}  ${runtime}m` +
      (battery == null ? "" : `  battery ${battery}%` +
          (session.batteryStart == null ? "" : ` (started ${session.batteryStart}%)`));
}

async function refreshLive() {
  try {
    const [data, session] = await Promise.all([
      (await fetch("/map/live")).json(),
      (await fetch("/map/session")).json(),
    ]);
    renderGrid(data);
    mapStatus.textContent = formatMapStatus(data, "LIVE") + formatSessionLine(session);
  } catch (error) { mapStatus.textContent = `map: ${error}`; }
}

async function refreshSnapshotList() {
  try {
    const { snapshots } = await (await fetch("/map/snapshots")).json();
    currentSnapshots = snapshots || [];
  } catch (error) { currentSnapshots = []; }
  const previous = mapSnapshotSelect.value;
  mapSnapshotSelect.innerHTML = currentSnapshots.map((s) => {
    const when = new Date(s.at * 1000).toLocaleTimeString();
    return `<option value="${s.id}">${when} · ${s.trigger} · ${(s.counts || {}).occupied ?? 0} occ</option>`;
  }).join("") || `<option value="">no snapshots yet</option>`;
  if (previous && currentSnapshots.some((s) => String(s.id) === previous)) {
    mapSnapshotSelect.value = previous;
  } else if (currentSnapshots.length) {
    mapSnapshotSelect.value = currentSnapshots[currentSnapshots.length - 1].id;
  }
}

async function refreshSelectedSnapshot(label) {
  const id = mapSnapshotSelect.value;
  if (!id) { mapStatus.textContent = `${label}: no snapshots yet`; return; }
  try {
    const data = await (await fetch(`/map/snapshots/${id}`)).json();
    renderGrid(data);
    mapStatus.textContent = formatMapStatus(data, `${label} #${id}`);
  } catch (error) { mapStatus.textContent = `map: ${error}`; }
}

let mapPollTimer = null;
async function refreshMap() {
  if (!liveAdapter) { mapStatus.textContent = "map: off (fixture source)"; return; }
  const mode = mapModeSelect.value;
  if (mode === "live") {
    await refreshLive();
  } else {
    await refreshSnapshotList();
    await refreshSelectedSnapshot(mode === "replay" ? "REPLAY" : "SNAPSHOT");
  }
}

mapModeSelect.addEventListener("change", () => {
  const picking = mapModeSelect.value !== "live";
  mapSnapshotRow.hidden = !picking;
  refreshMap();
});
mapSnapshotSelect.addEventListener("change", () =>
  refreshSelectedSnapshot(mapModeSelect.value === "replay" ? "REPLAY" : "SNAPSHOT"));

// The avatar: the fly stands in for fruitfly mode, the dog for everything
// else. Jon's only controls inside fly mode are pause and resume -- named
// routes over the mode switch (server.py), not free driving.
async function refreshAvatarMode() {
  if (!liveAdapter) return;
  try {
    const { mode } = await (await fetch("/map/mode")).json();
    const flying = mode === "fruitfly";
    avatar.visible = flying;
    dogAvatar.visible = !flying;
    mapFlyControls.hidden = !flying;
  } catch (error) { /* keep the last known avatar on screen */ }
}

document.getElementById("mapPause").addEventListener("click", () =>
  fetch("/map/mode/pause", { method: "POST" }).then(refreshAvatarMode));
document.getElementById("mapResume").addEventListener("click", () =>
  fetch("/map/mode/resume", { method: "POST" }).then(refreshAvatarMode));

mapSweepButton.addEventListener("click", async () => {
  mapSweepButton.disabled = true;
  mapSweepButton.textContent = "SWEEPING...";
  try {
    await fetch("/map/sweep", { method: "POST" });
  } catch (error) { /* the next poll's status line will say so */ }
  mapSweepButton.disabled = false;
  mapSweepButton.textContent = "SWEEP NOW";
  if (mapModeSelect.value === "live") refreshMap();
});

// Read-only heads-up: resolving a contradiction stays on the
// orchestrator's own Map tab, which already has the three answer
// buttons (embellishment, 2026-11-01) -- this just stops the demo from
// looking broken when sweeps quietly stop integrating mid-wall-move.
async function refreshErrorBanner() {
  if (!liveAdapter) { mapErrorBox.hidden = true; return; }
  try {
    const errors = await (await fetch("/map/errors")).json();
    if (errors.blocked && errors.active) {
      mapErrorBox.hidden = false;
      mapErrorBox.textContent = `nav waiting on you: ${errors.active.kind} - ` +
          `${errors.active.message} (answer on the orchestrator's Map tab)`;
    } else {
      mapErrorBox.hidden = true;
    }
  } catch (error) { mapErrorBox.hidden = true; }
}

function setLiveAdapter(isLive) {
  if (isLive === liveAdapter) return;
  liveAdapter = isLive;
  if (mapPollTimer) clearInterval(mapPollTimer);
  if (liveAdapter) {
    refreshMap();
    refreshAvatarMode();
    refreshErrorBanner();
    mapPollTimer = setInterval(() => {
      if (mapModeSelect.value === "live") refreshMap();
      refreshAvatarMode();
      refreshErrorBanner();
    }, 2000);
  } else {
    dogAvatar.visible = false;
    avatar.visible = true;          // the fly is the fixture-mode default
    mapFlyControls.hidden = true;
    mapErrorBox.hidden = true;
    mapStatus.textContent = "map: off (fixture source)";
  }
}

loadSettings();
refreshState().then((state) => setLiveAdapter(state.source === "adapter"));
showShot();            // a cloud may already be loaded from an earlier press
refreshTimeline();
