// Laika's 3D wireframe model, shared by the Robot page's Posture dial (app.js)
// and the Walking policy card (cards.js).
//
//   hlPostureSvg(posture, { camera, zoom, colors, ground, contacts })  -> an <svg> string
//   hlStanceShift(from, to)                          -> how far the body travelled between two poses
//   hlPostureView(host, { colors })                  -> orbit/zoom view with a smooth show()
//   hlClampZoom(z)
//
// `posture` is { joints: [{index, angle}], orientation: {pitch, roll} | null }:
// joint indices are the firmware's (0 head pan, 8..11 hips FL FR BR BL,
// 12..15 knees FL FR BR BL), angles in degrees, pitch/roll as the `gp` read
// reports them. Nothing in here talks to the robot.
//
// Geometry is approximate, not a precision CAD overlay: segment lengths and
// shoulder-mount offsets are scaled from sim/bittle-simulation/models/
// bittle.urdf (a real Petoi-published kinematic model already in this repo)
// against the Bittle X's published 190x153x107mm standing footprint
// (petoi.com/pages/robot-dog-bittle-x-technical-specifications). The
// URDF's own units aren't literal meters, so the scale (~146mm per URDF
// unit) was derived by matching its shoulder-span geometry to that real
// footprint, cross-checked against width and height for consistency. Shin
// length doubles the URDF knee-link's own inertial offset (a COM-to-joint
// proxy, doubled on the assumption of roughly uniform mass along the
// segment) since the URDF has no separate foot/toe link to measure to
// directly. Good enough to read posture and body lean; refine if a truer
// source (measured unit or official CAD) turns up.
//
// Hip/knee rotate in the sagittal (fore-aft/vertical) plane per
// robot_schema.py's own joint descriptions ("Hip flexion forward/back",
// "Knee bend extend/contract") rather than replicating the URDF's raw
// per-joint rpy/axis math — mechanically equivalent for a hinge-chain leg,
// much simpler to keep correct. Left/right "forward" sign per leg is a
// single consistent convention, not independently verified against which
// way each physical servo actually swings — the stance width/height and
// relative articulation will still read correctly either way.
// Proportions cross-checked 2026-11 against F:\petoi_bittle_side.jpg (a
// real side-on photo of the robot): slimmer body, near-even thigh/shin
// lengths, legs hanging straight at a neutral (0,0) stance, each segment
// drawn with real width instead of a bare centerline.
const { hlPostureSvg, hlPostureView, hlClampZoom, hlStanceShift } = (() => {
  const BITTLE_SKELETON = {
    bodyHalfWidth: 60,   // mm, body center to shoulder, left/right
    bodyHalfLength: 78,  // mm, body center to shoulder, front/back
    bodyHeight: 42,      // mm, box extends from bodyZ (bottom) up by this much
    bodyZ: -3,           // mm, shoulder height relative to body center
    headLen: 50,         // mm, neck pivot to nose
    tailLen: 60,         // mm, rump to tail tip (fixed — no tail servo to drive it)
    thighLen: 70,        // mm, hip to knee
    shinLen: 58,         // mm, knee to foot
    tubeHalfWidth: 7,    // mm, half-thickness of the leg/head/tail "tube" wireframe
    // No fixed per-leg knee sign (front/back constants were tried and both
    // failed — see legPoints()'s comment for what actually governs fold
    // direction, derived from real Sit/Stand/Lay poses on Laika, 2026-11).
    legs: [
      { id: "fl", dx: -1, dy: +1, hipIdx: 8, kneeIdx: 12 },
      { id: "fr", dx: +1, dy: +1, hipIdx: 9, kneeIdx: 13 },
      { id: "br", dx: +1, dy: -1, hipIdx: 10, kneeIdx: 14 },
      { id: "bl", dx: -1, dy: -1, hipIdx: 11, kneeIdx: 15 },
    ],
  };

  const ZOOM_MIN = 0.4, ZOOM_MAX = 2.5;
  const clampZoom = (z) => Math.max(ZOOM_MIN, Math.min(ZOOM_MAX, z));
  const clampPitch = (p) => Math.max(-85, Math.min(85, p));
  const lerp = (a, b, t) => a + (b - a) * t;
  const deg = (n) => n * Math.PI / 180;

  // Body-frame tilt (IMU pitch/roll) applied before the view's own rotation.
  // Pitch negated: confirmed live against Laika mid-sit (gp reported pitch
  // -34.9 while physically rear-down/nose-up) that the firmware's sign
  // convention is opposite ours — unnegated, a sit pitched the front down
  // into a handstand instead of raising it.
  function applyBodyTilt([x, y, z], pitchDeg, rollDeg) {
    const p = deg(-pitchDeg), r = deg(rollDeg);
    const x1 = x * Math.cos(r) + z * Math.sin(r);
    const z1 = -x * Math.sin(r) + z * Math.cos(r);
    const y2 = y * Math.cos(p) - z1 * Math.sin(p);
    const z2 = y * Math.sin(p) + z1 * Math.cos(p);
    return [x1, y2, z2];
  }

  // Camera orbit (drag-controlled view rotation): yaw around world Z, then
  // pitch around the resulting X, then roll around the resulting Y — a fixed
  // order so each of the three axis buttons spins a stable, predictable axis
  // regardless of the other two's current values.
  function applyCamera([x, y, z], yawDeg, pitchDeg, rollDeg) {
    const yaw = deg(yawDeg), pitch = deg(pitchDeg), roll = deg(rollDeg);
    const x1 = x * Math.cos(yaw) - y * Math.sin(yaw);
    const y1 = x * Math.sin(yaw) + y * Math.cos(yaw);
    const y2 = y1 * Math.cos(pitch) - z * Math.sin(pitch);
    const z2 = y1 * Math.sin(pitch) + z * Math.cos(pitch);
    const x3 = x1 * Math.cos(roll) + z2 * Math.sin(roll);
    const z3 = -x1 * Math.sin(roll) + z2 * Math.cos(roll);
    return [x3, y2, z3];
  }

  function legPoints(leg, hipDeg, kneeDeg) {
    const SK = BITTLE_SKELETON;
    const anchor = [leg.dx * SK.bodyHalfWidth, leg.dy * SK.bodyHalfLength, SK.bodyZ];
    const hip = deg(hipDeg);
    const knee = [anchor[0], anchor[1] - SK.thighLen * Math.sin(hip),
                  anchor[2] - SK.thighLen * Math.cos(hip)];
    // What actually governs fold direction (checked against real Stand/Sit/
    // Lay angles from Laika, 2026-11 — a fixed per-leg sign and a cos(hip)
    // threshold were both tried and both broke one of the three): whether
    // hip and knee pull the SAME way or OPPOSITE ways.
    //   same sign (stand: 28/28, a sit's front leg: 45/45) -> plain
    //     hip-knee already matches real Laika and must stay untouched.
    //   opposite signs (a sit's hind leg: 105/-45, lay's legs: 75/-55) ->
    //     plain hip-knee pointed the shin up through the body/into the
    //     torso instead of down to the ground; a full 180° flip (negating
    //     both the fore-aft and vertical component) fixes both at once —
    //     lay's legs now descend properly, and a sit's hind foot lands
    //     much closer under the hip instead of floating out behind it.
    const sameSign = hipDeg === 0 || kneeDeg === 0 || Math.sign(hipDeg) === Math.sign(kneeDeg);
    let bend = hip - deg(kneeDeg);
    if (!sameSign) bend += Math.PI;
    // Small constant forward lean on every foot — a standing pose's paws
    // read as very slightly behind the hip without it; purely cosmetic, not
    // tied to any joint reading.
    bend -= deg(8);
    const foot = [knee[0], knee[1] - SK.shinLen * Math.sin(bend),
                  knee[2] - SK.shinLen * Math.cos(bend)];
    return [anchor, knee, foot];
  }

  function headPoint(panDeg) {
    const SK = BITTLE_SKELETON;
    const rad = deg(panDeg);
    const base = [0, SK.bodyHalfLength, SK.bodyZ + SK.bodyHeight * 0.85];
    return [base[0] - SK.headLen * Math.sin(rad), base[1] + SK.headLen * Math.cos(rad), base[2]];
  }

  // Fixed (no servo drives it): a simple back-and-up curl, matching the
  // reference photos' tail shape closely enough to read as a tail.
  function tailPoints() {
    const SK = BITTLE_SKELETON;
    const base = [0, -SK.bodyHalfLength, SK.bodyZ + SK.bodyHeight * 0.75];
    const mid = [0, -SK.bodyHalfLength - SK.tailLen * 0.6, base[2] + SK.tailLen * 0.55];
    const tip = [0, -SK.bodyHalfLength - SK.tailLen * 0.35, base[2] + SK.tailLen * 1.05];
    return [base, mid, tip];
  }

  function bodyBox() {
    const SK = BITTLE_SKELETON;
    const w = SK.bodyHalfWidth, l = SK.bodyHalfLength;
    const zBot = SK.bodyZ, zTop = SK.bodyZ + SK.bodyHeight;
    const corners = (z) => [[-w, l, z], [w, l, z], [w, -l, z], [-w, -l, z]];
    return { bottom: corners(zBot), top: corners(zTop) };
  }

  // Gives a bare centerline segment real width: two parallel edges offset
  // in local X (legs/head/tail mostly sweep in the Y-Z plane, so an X
  // offset reads as thickness from most camera angles) plus end caps —
  // a wireframe "tube", not a single line, per the volume ask.
  function tubeEdges(p0, p1, half = BITTLE_SKELETON.tubeHalfWidth) {
    const a0 = [p0[0] - half, p0[1], p0[2]], a1 = [p0[0] + half, p0[1], p0[2]];
    const b0 = [p1[0] - half, p1[1], p1[2]], b1 = [p1[0] + half, p1[1], p1[2]];
    return [[a0, b0], [a1, b1], [a0, a1], [b0, b1]];
  }

  // Ground level: the foot height at a neutral (all-zero) stance — a fixed
  // plane, not recomputed per pose, so the grid doesn't jump around as the
  // legs move (the real floor doesn't move just because she shifts her feet).
  const GROUND_Z = legPoints(BITTLE_SKELETON.legs[0], 0, 0)[2][2] - 4;
  const GRID_EXTENT = 560, GRID_STEP = 140;   // 4x the footprint, same cell density

  // Treadmill odometry. A foot that is on the floor does not slide, so when it moves by (a, b) relative to
  // the body the body has moved by (-a, -b) over the floor. Feet count as on the floor when they are
  // within STANCE_TOL_MM of the lowest foot in BOTH poses (the model rests its lowest foot on the ground).
  // Needs only the commanded joint angles and the approximate leg geometry above: an estimate of what this
  // pose sequence would do on a firm floor, not a measurement. Body frame: +y forward, +x to her right.
  const STANCE_TOL_MM = 8;
  function feetOf(posture) {
    const angleOf = (idx) => posture.joints.find((j) => j.index === idx)?.angle ?? 0;
    return BITTLE_SKELETON.legs.map((leg) => legPoints(leg, angleOf(leg.hipIdx), angleOf(leg.kneeIdx))[2]);
  }
  function hlStanceShift(from, to) {
    const a = feetOf(from), b = feetOf(to);
    const lowA = Math.min(...a.map((f) => f[2])), lowB = Math.min(...b.map((f) => f[2]));
    const contacts = b.map((f) => f[2] <= lowB + STANCE_TOL_MM);
    let n = 0, dx = 0, dy = 0;
    b.forEach((f, i) => {
      if (contacts[i] && a[i][2] <= lowA + STANCE_TOL_MM) { n++; dx -= f[0] - a[i][0]; dy -= f[1] - a[i][1]; }
    });
    return n ? { dx: dx / n, dy: dy / n, contacts } : { dx: 0, dy: 0, contacts };
  }

  const DEFAULT_COLORS = {
    grid: "var(--border)", body: "var(--border)", leg: "var(--accent)",
    head: "#ffcc4d", centre: "var(--text)", contact: "#3ddcff",
  };

  function hlPostureSvg(posture, { camera = { yaw: 80, pitch: -8, roll: 0 }, zoom = 1, colors = {}, ground = [0, 0], contacts = null } = {}) {
    const C = { ...DEFAULT_COLORS, ...colors };
    const angleOf = (idx) => posture.joints.find((j) => j.index === idx)?.angle ?? 0;
    const { pitch = 0, roll = 0 } = posture.orientation || {};

    // Scale picked so the tail tip down through the ground grid both fit the
    // viewBox at zoom 1 — it was clipping the feet/floor off the bottom
    // before, which read as "paws not touching the ground" even though the
    // underlying geometry was fine.
    const W = 320, H = 200, cx = W / 2, cy = H / 2;
    const scale = 0.48 * zoom;
    const { yaw: camYaw, pitch: camPitch, roll: camRoll } = camera;

    const legChains = BITTLE_SKELETON.legs.map((leg) =>
        legPoints(leg, angleOf(leg.hipIdx), angleOf(leg.kneeIdx)));
    // Body height isn't fixed — a real standing/sitting/lying robot's body
    // settles at whatever height its most-extended leg allows, paws on the
    // floor. Shift the whole rigid body+legs assembly (computed at the
    // skeleton's nominal bodyZ above) so the lowest foot lands exactly on
    // the ground, instead of letting bodyZ stay constant and leaving a sit
    // or lie's feet floating or clipping through the grid.
    const bodyZShift = GROUND_Z - Math.min(...legChains.map((c) => c[2][2]));
    // Body (tilt + camera): the robot's own frame, visibly leaning per the
    // IMU, and now riding at the height its legs actually support. Ground
    // (camera only): the real floor, which doesn't tilt or rise just
    // because the robot does — that's the whole point of drawing it.
    const toScreenBody = ([x0, y0, z0]) => {
      const tilted = applyBodyTilt([x0, y0, z0 + bodyZShift], pitch, roll);
      const [x, , z] = applyCamera(tilted, camYaw, camPitch, camRoll);
      return [cx + x * scale, cy - z * scale];
    };
    const toScreenWorld = (p3) => {
      const [x, , z] = applyCamera(p3, camYaw, camPitch, camRoll);
      return [cx + x * scale, cy - z * scale];
    };

    const head = headPoint(angleOf(0));
    const tail = tailPoints();
    const box = bodyBox();

    const poly = (points, proj, extra = "") =>
        `<polyline points="${points.map((p) => proj(p).map((n) => n.toFixed(1)).join(",")).join(" ")}" ${extra}/>`;
    const line = (p0, p1, proj, extra = "") => poly([p0, p1], proj, extra);
    const dot = (p3, proj, r = 2.5, fill = C.leg) => {
      const [x, y] = proj(p3);
      return `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${r}" fill="${fill}"/>`;
    };
    // Draws a centerline segment as a thin wireframe "tube" (two side edges
    // + end caps) instead of a bare line — the volume for legs/head/tail.
    const tube = (p0, p1, proj, extra, half) =>
        tubeEdges(p0, p1, half).map(([a, b]) => line(a, b, proj, extra)).join("");

    let html = `<svg viewBox="0 0 ${W} ${H}">`;
    // ground grid — world frame, stays level regardless of body tilt. `ground` is how far the body has
    // travelled over the floor (mm, x to her right, y forward): the lines slide the other way.
    const gridAt = (travelled) => {
      const shift = ((travelled % GRID_STEP) + GRID_STEP) % GRID_STEP;
      const at = [];
      for (let k = -5; k <= 5; k++) { const c = k * GRID_STEP - shift; if (Math.abs(c) <= GRID_EXTENT) at.push(c); }
      return at;
    };
    gridAt(ground[0]).forEach((c) => {
      html += line([c, -GRID_EXTENT, GROUND_Z], [c, GRID_EXTENT, GROUND_Z],
                  toScreenWorld, `fill="none" stroke="${C.grid}" stroke-width="1"`);
    });
    gridAt(ground[1]).forEach((c) => {
      html += line([-GRID_EXTENT, c, GROUND_Z], [GRID_EXTENT, c, GROUND_Z],
                  toScreenWorld, `fill="none" stroke="${C.grid}" stroke-width="1"`);
    });
    // body: a real box (bottom loop, top loop, verticals), not a flat outline
    const bodyStroke = `fill="none" stroke="${C.body}" stroke-width="1.5"`;
    html += poly([...box.bottom, box.bottom[0]], toScreenBody, bodyStroke);
    html += poly([...box.top, box.top[0]], toScreenBody, bodyStroke);
    box.bottom.forEach((p, i) => { html += line(p, box.top[i], toScreenBody, bodyStroke); });
    // legs, each segment a tube
    legChains.forEach((chain, li) => {
      html += tube(chain[0], chain[1], toScreenBody, `fill="none" stroke="${C.leg}" stroke-width="1.5"`);
      html += tube(chain[1], chain[2], toScreenBody, `fill="none" stroke="${C.leg}" stroke-width="1.5"`);
      html += contacts && contacts[li] ? dot(chain[2], toScreenBody, 4, C.contact) : dot(chain[2], toScreenBody, 2.5, C.leg);   // foot, bigger and bright while it is on the floor
    });
    // head + tail, also tubes
    const neck = [0, BITTLE_SKELETON.bodyHalfLength, BITTLE_SKELETON.bodyZ + BITTLE_SKELETON.bodyHeight * 0.85];
    html += tube(neck, head, toScreenBody, `fill="none" stroke="${C.head}" stroke-width="1.5"`);
    html += dot(head, toScreenBody, 3, C.head);
    for (let i = 0; i < tail.length - 1; i++) {
      html += tube(tail[i], tail[i + 1], toScreenBody, `fill="none" stroke="${C.body}" stroke-width="1.5"`, 4);
    }
    // body center
    html += dot([0, 0, BITTLE_SKELETON.bodyZ + BITTLE_SKELETON.bodyHeight / 2], toScreenBody, 3, C.centre);
    html += `</svg>`;
    return html;
  }

  // The model in a box: drag to orbit, wheel to zoom, double-click to reset
  // the view. show(posture, ms) glides from whatever is on screen to the new
  // pose over `ms` (0 = jump), linearly, so a stream of poses reads as motion.
  function hlPostureView(host, { colors = {} } = {}) {
    const DEFAULT_CAMERA = { yaw: 80, pitch: -8, roll: 0 };
    const camera = { ...DEFAULT_CAMERA };
    let zoom = 1;
    let shown = null;
    let anim = null;
    let lastTarget = null, contacts = null;
    let groundShown = [0, 0], groundTarget = [0, 0];

    host.style.cssText += ";border:1px solid var(--ring,#1f6b3f);border-radius:6px;background:#000;" +
        "max-width:420px;aspect-ratio:8/5;overflow:hidden;cursor:grab;touch-action:none;";
    function paint() {
      if (!shown) return;
      host.innerHTML = hlPostureSvg(shown, { camera, zoom, colors, ground: groundShown, contacts });
      host.firstElementChild.style.cssText = "display:block;width:100%;height:100%";
    }

    function blend(from, to, t) {
      const joints = to.joints.map((j) => ({
        index: j.index, angle: lerp(from.joints.find((f) => f.index === j.index)?.angle ?? j.angle, j.angle, t),
      }));
      const f = from.orientation, g = to.orientation;
      const orientation = g ? {
        pitch: lerp(f?.pitch ?? g.pitch, g.pitch, t),
        roll: lerp(f?.roll ?? g.roll, g.roll, t),
        yaw: g.yaw,
      } : null;
      return { joints, orientation };
    }

    // track: the floor scrolls by the distance the stance feet imply (see hlStanceShift). Returns that
    // step ({dx, dy} in mm, +y forward) or null when the pose just jumps.
    function show(posture, ms = 0, { track = false } = {}) {
      if (anim) cancelAnimationFrame(anim);
      anim = null;
      let step = null;
      if (track && lastTarget) {
        step = hlStanceShift(lastTarget, posture);
        contacts = step.contacts;
        groundTarget = [groundTarget[0] + step.dx, groundTarget[1] + step.dy];
      }
      lastTarget = posture;
      if (!shown || ms <= 0) { shown = posture; groundShown = groundTarget.slice(); paint(); return step; }
      const from = shown, gFrom = groundShown, start = performance.now();
      const step_ = (now) => {
        const t = Math.min(1, (now - start) / ms);
        shown = blend(from, posture, t);
        groundShown = [lerp(gFrom[0], groundTarget[0], t), lerp(gFrom[1], groundTarget[1], t)];
        paint();
        anim = t < 1 ? requestAnimationFrame(step_) : null;
      };
      anim = requestAnimationFrame(step_);
      return step;
    }

    function resetGround() {
      groundShown = [0, 0]; groundTarget = [0, 0]; lastTarget = null; contacts = null;
      if (anim) cancelAnimationFrame(anim);
      anim = null;
      paint();
    }

    let dragging = false, lastX = 0, lastY = 0;
    host.addEventListener("pointerdown", (e) => {
      dragging = true; lastX = e.clientX; lastY = e.clientY;
      host.style.cursor = "grabbing"; host.setPointerCapture(e.pointerId);
    });
    host.addEventListener("pointermove", (e) => {
      if (!dragging) return;
      camera.yaw += (e.clientX - lastX) * 0.5;
      camera.pitch = clampPitch(camera.pitch - (e.clientY - lastY) * 0.5);
      lastX = e.clientX; lastY = e.clientY;
      paint();
    });
    const stopDrag = () => { dragging = false; host.style.cursor = "grab"; };
    host.addEventListener("pointerup", stopDrag);
    host.addEventListener("pointercancel", stopDrag);
    host.addEventListener("wheel", (e) => {
      e.preventDefault();
      zoom = clampZoom(zoom * (e.deltaY < 0 ? 1.1 : 1 / 1.1));
      paint();
    }, { passive: false });
    host.addEventListener("dblclick", () => { Object.assign(camera, DEFAULT_CAMERA); zoom = 1; paint(); });

    return { show, resetGround, stop: () => { if (anim) cancelAnimationFrame(anim); anim = null; } };
  }

  return { hlPostureSvg, hlPostureView, hlClampZoom: clampZoom, hlStanceShift };
})();
