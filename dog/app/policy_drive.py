"""Walking policy drive: lets the trained policy (policy.py) move Laika, through the arbiter.

policy.py stays pure (it is given a tilt reader and nothing else); this module is the deliberate
wiring the design note asked for. It submits ONE long-running generator to the arbiter at `manual`
priority with cause {"type": "policy"}; every 10 Hz tick the generator

    reads the tilt sensor and runs the policy      (PolicyService.tick, synchronously)
    maps the 8 leg targets to firmware joints      LF 8/12, RF 9/13, RB 10/14, LB 11/15 (hip/knee)
    yields {"joints": [...]}                       the arbiter sends one binary `I` move and waits
                                                   for its completion echo (~100 ms over WiFi)

Why it is built this way, from what was measured on Laika (CLAUDE.md, 2026-11-14):
- A command sent while a move runs is silently dropped. The policy already limits each target to
  18 deg per step; the arbiter waits for each move's echo, so the next tick starts after it.
- The firmware's gyro balancing adds up to 45 deg of correction to every move and the policy was
  trained without it, so `gb` (balance OFF, explicit, not the `g` toggle) is sent after standing up
  and `gB` (ON) when the walk ends, however it ends (the end of the generator, or `on_end` when the
  arbiter interrupted it).
- Each tick is ONE exchange with the firmware: the joint move and a `gp` read in one WebSocket frame
  (about 100 ms). A separate read after the move cost a second ~100 ms firmware slot, which made the
  first floor walk run at 5 Hz (2026-11-29). The firmware prints a tilt line at most every 200 ms
  (imu.h), so about every second tick has no new reading and the policy holds its old angles for it.

Stopping. The console's toggle only sets a flag; the generator notices it within one tick, stands
her up (`kbalance`) and restores the gyro. A fall (|roll| or |pitch| past `fallTiltDeg`) lies her
down (`krest`) instead. It also stops by itself on: the time limit, too many missed tilt reads, too
many failed moves. A higher-priority behavior (safety) can still preempt it at a step boundary.

What is NOT verified on hardware (see WALKING_POLICY.md): the knee direction (open question 13).
`knee_check` measures it: it stands her up, raises both front knees 15 deg and reads the body pitch.
The simulation predicts about -3 deg (nose up; the sensor's pitch is positive nose down). A reversed
reading refuses to start the walk; a missing or inconclusive one only shows on the card.
"""
import logging
import statistics
import threading
import time

from app.behavior_store import PRIORITY_MANUAL, PRIORITY_SAFETY
from app.senses import parse_orientation

logger = logging.getLogger(__name__)

DRIVE_BEHAVIOR = "policy_walk"
KNEE_CHECK_BEHAVIOR = "policy_knee_check"
RESTORE_BEHAVIOR = "policy_restore_gyro"

# The policy's leg frame (policy.json `joints`) -> firmware joint index. The firmware mirrors the
# right side itself, so the same angle means the same posture on all four legs (balance = 30 on
# joints 8..15 in InstinctBittleESP.h; the simulation's stand is 30/30 too).
FIRMWARE_JOINT = {"LF_shoulder": 8, "RF_shoulder": 9, "RB_shoulder": 10, "LB_shoulder": 11,
                  "LF_knee": 12, "RF_knee": 13, "RB_knee": 14, "LB_knee": 15}
FRONT_KNEES = (12, 13)
STAND_DEG = 30

# Extra limits on top of the exported policy's -15..75, from what the firmware's own Bittle gaits use
# (InstinctBittleESP.h: wkF hips 13..75, knees -9..33; trF hips -2..69, knees -4..44). Not measured
# limits of Laika's legs. walk14 stays inside them (hips 4..58, knees 2..44 over 30 s of simulated input).
HIP_RANGE_DEG = (-5.0, 75.0)
KNEE_RANGE_DEG = (-10.0, 45.0)

DEFAULTS = {
    "maxDurationS": 60.0,       # one toggle-on walks at most this long (0.06 m/s: about 3.6 m)
    "minBatteryPct": 25.0,      # of the 6.8..8.35 V span, about 7.2 V; USB-only (pack off) reads 0
    "fallTiltDeg": 30.0,        # |roll| or |pitch| beyond this: lie down and stop (40 let the first walk flip)
    "startTiltDeg": 20.0,       # she must stand this level after kbalance, or the walk does not start
    "maxMissedReads": 10,       # consecutive tilt reads without an answer (about 1 s)
    "maxFailedMoves": 3,        # consecutive joint moves without a completion echo
    "standSettleS": 1.5,
    "kneeCheckDeg": 15,
    "kneeCheckMinDeltaDeg": 1.0,
}
KNEE_CHECK_EXPECTED_DEG = -3.3      # simulation: front knees +15 -> body pitch -3.3 (nose up)


class DriveRefused(Exception):
    """The walk (or the check) was not started; the message says why."""


def _median_pitch(read, n=5, gap=0.12, sleep=time.sleep):
    values = []
    for _ in range(n):
        o = read()
        if o:
            values.append(o["pitch"])
        sleep(gap)
    return statistics.median(values) if len(values) >= 3 else None


class PolicyDriveService:
    def __init__(self, arbiter, controller, policy, read_orientation, config=None, blocked_by=None,
                 log=None, clock=time.monotonic, sleep=time.sleep, wall=time.time):
        self.arbiter, self.controller, self.policy = arbiter, controller, policy
        self._read_orientation = read_orientation
        self._raw_policy_read = policy._read_orientation          # the policy's own reader, before timing wraps it
        self.config = {**DEFAULTS, **(config or {})}
        self._blocked_by = blocked_by or (lambda: None)
        self._log = log or (lambda kind, message: None)
        self._clock, self._sleep, self._wall = clock, sleep, wall
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self.phase = "idle"             # idle | starting | standing | walking | stopping | knee_check
        self._started: float | None = None
        self._max_s = float(self.config["maxDurationS"])
        self._gyro_off = False
        self._ended_reason: str | None = None
        self.last_stop: dict | None = None
        self.knee: dict | None = None
        self._timing = {"moveMs": [], "tickMs": []}     # the last 100 of each, this walk
        self._fresh_tilt: dict | None = None

    # ---- public --------------------------------------------------------------------------------

    @property
    def active(self) -> bool:
        return self.phase != "idle"

    def start(self, max_duration_s: float | None = None) -> dict:
        with self._lock:
            if self.active:
                return self.status()
            self._refuse_unless_ready()
            if self.knee and self.knee["verdict"] == "reversed":
                raise DriveRefused("the knee check read the front knees the opposite way to the simulation "
                                   "(open question 13); the policy would walk her wrongly. Not starting.")
            if max_duration_s is not None:
                max_duration_s = float(max_duration_s)
                if not 1.0 <= max_duration_s <= 600.0:
                    raise DriveRefused("maxDurationS must be between 1 and 600")
            self._max_s = max_duration_s or float(self.config["maxDurationS"])
            self.policy.configure(enabled=False)            # the observe-only loop must not tick alongside
            self.policy.configure(source="live")
            self.policy.reset()
            self.policy.set_envelope(*self._envelope())
            self._stop = threading.Event()
            self._ended_reason = None
            self.phase = "starting"
            result = self.arbiter.submit_generator(
                DRIVE_BEHAVIOR, self._walk_steps, source="manual", priority=PRIORITY_MANUAL,
                cause={"type": "policy", "run": self.policy.policy.meta.get("run")},
                on_end=self._walk_ended)
            if result.get("status") == "rejected":
                self.phase = "idle"
                raise DriveRefused(f"the arbiter rejected it: {result.get('reason')}")
        self._log("policy", f"Walking policy driving Laika ({self.policy.policy.meta.get('run')}, "
                            f"up to {self._max_s:g} s)")
        return self.status()

    def stop(self) -> dict:
        """Ask the walk to end: she stands (or lies down after a fall) and the gyro comes back on."""
        with self._lock:
            if self.phase in ("walking", "standing", "starting"):
                self._ended_reason = self._ended_reason or "stopped from the console"
                self.phase = "stopping"
            self._stop.set()
        return self.status()

    def knee_check(self) -> dict:
        with self._lock:
            if self.active:
                raise DriveRefused("the policy is running; stop it first")
            self._refuse_unless_ready()
            self.phase = "knee_check"
            self._stop = threading.Event()
            result = self.arbiter.submit_generator(
                KNEE_CHECK_BEHAVIOR, self._knee_steps, source="manual", priority=PRIORITY_MANUAL,
                cause={"type": "policy", "check": "knee"}, on_end=self._knee_ended)
            if result.get("status") == "rejected":
                self.phase = "idle"
                raise DriveRefused(f"the arbiter rejected it: {result.get('reason')}")
        return self.status()

    def _take_tilt(self) -> dict | None:
        tilt, self._fresh_tilt = self._fresh_tilt, None
        return tilt

    def _timed(self, key: str, ms: float) -> None:
        series = self._timing[key]
        series.append(ms)
        del series[:-100]

    def timing(self) -> dict:
        """Where each control step's time goes, in ms (mean, 95th percentile, max) over the last 100 steps."""
        out = {}
        for key, series in self._timing.items():
            if series:
                ordered = sorted(series)
                out[key] = {"mean": round(sum(ordered) / len(ordered), 1),
                            "p95": round(ordered[int(0.95 * (len(ordered) - 1))], 1),
                            "max": round(ordered[-1], 1), "n": len(ordered)}
        return out

    def status(self) -> dict:
        with self._lock:
            elapsed = (self._clock() - self._started) if (self._started and self.phase == "walking") else 0.0
            return {"active": self.active, "phase": self.phase, "elapsedS": round(elapsed, 1),
                    "maxDurationS": self._max_s, "lastStop": self.last_stop, "kneeCheck": self.knee,
                    "gyroBalanceOff": self._gyro_off, "timingMs": self.timing(),
                    "limits": {"hipDeg": list(HIP_RANGE_DEG), "kneeDeg": list(KNEE_RANGE_DEG)},
                    "config": {k: self.config[k] for k in ("minBatteryPct", "fallTiltDeg", "maxDurationS")}}

    # ---- checks --------------------------------------------------------------------------------

    def _refuse_unless_ready(self) -> None:
        if self.policy.policy is None:
            raise DriveRefused(self.policy.unavailable or "no policy exported (run sim/walk_export.py)")
        why = self._blocked_by()
        if why:
            raise DriveRefused(why)
        battery = (self.controller.get_telemetry() or {}).get("battery")
        if battery is None:
            raise DriveRefused("the battery reading is unavailable: is the pack switched on and the link up?")
        if battery < float(self.config["minBatteryPct"]):
            raise DriveRefused(f"battery at {battery:g}%, below the {self.config['minBatteryPct']:g}% minimum "
                               "(a pack that is off reads 0 over USB)")

    def _envelope(self):
        joints = self.policy.policy.meta["joints"]
        lo = [KNEE_RANGE_DEG[0] if "knee" in j else HIP_RANGE_DEG[0] for j in joints]
        hi = [KNEE_RANGE_DEG[1] if "knee" in j else HIP_RANGE_DEG[1] for j in joints]
        return lo, hi

    # ---- the walk ------------------------------------------------------------------------------

    def _walk_steps(self):
        cfg, policy = self.config, self.policy
        period = 1.0 / policy.policy.meta["controlHz"]
        reason, fell = None, False
        with self._lock:
            self.phase = "standing" if not self._stop.is_set() else "stopping"
        try:
            if self._stop.is_set():
                reason = "stopped before it began"
                return
            yield {"command": "kbalance", "label": "POLICY WALK: stand", "settleS": cfg["standSettleS"]}
            yield {"command": "gb", "label": "gyro balance off", "settleS": 0.2}
            self._gyro_off = True
            level = self._read_orientation()
            if level is None or max(abs(level["roll"]), abs(level["pitch"])) > cfg["startTiltDeg"]:
                reason = ("no tilt reading after standing up" if level is None else
                          f"not standing level (roll {level['roll']}, pitch {level['pitch']}); not walking")
                return
            policy.reset()
            policy.sends = True
            self._timing = {"moveMs": [], "tickMs": []}
            # The tilt arrives with each joint move (one exchange, see PolicyDriveService docs): the policy
            # reads what the last exchange brought, once. No new reading (the firmware prints at most every
            # 200 ms) means the policy holds its old angles for that tick, as in its simulated missed reads.
            self._fresh_tilt = level
            policy._read_orientation = self._take_tilt
            with self._lock:
                self.phase = "walking" if not self._stop.is_set() else "stopping"
                self._started = self._clock()
            missed = failed = 0
            while True:
                if self._stop.is_set():
                    reason = reason or self._ended_reason or "stopped"
                    break
                if self._clock() - self._started > self._max_s:
                    reason = f"time limit ({self._max_s:g} s)"
                    break
                tick_started = self._clock()
                frame = policy.tick()
                if frame["read"]:
                    missed = 0
                else:
                    missed += 1
                    if missed >= cfg["maxMissedReads"]:
                        reason = f"no tilt reading for {missed} ticks"
                        break
                s = frame.get("sensor")
                if s and max(abs(s["rollDeg"]), abs(s["pitchDeg"])) > cfg["fallTiltDeg"]:
                    reason, fell = (f"tipped over (roll {s['rollDeg']}, pitch {s['pitchDeg']}); lying down"), True
                    break
                targets = frame.get("legTargetDeg")
                if targets:
                    step = {"joints": sorted((FIRMWARE_JOINT[name], int(angle)) for name, angle in targets.items()),
                            "readTilt": True, "settleS": 0.0}
                    moved_at = self._clock()
                    yield step
                    self._timed("moveMs", (self._clock() - moved_at) * 1000)
                    parsed = parse_orientation(step.get("tiltLines"))
                    if parsed:
                        self._fresh_tilt = {"yaw": parsed[0], "pitch": parsed[1], "roll": parsed[2]}
                    failed = failed + 1 if step.get("failed") else 0
                    if failed >= cfg["maxFailedMoves"]:
                        reason = f"{failed} joint moves in a row got no completion echo"
                        break
                self._timed("tickMs", (self._clock() - tick_started) * 1000)
                slack = period - (self._clock() - tick_started)
                if slack > 0:
                    self._sleep(slack)
            with self._lock:
                self.phase = "stopping"
            yield {"command": "krest" if fell else "kbalance",
                   "label": "POLICY WALK: " + ("lie down" if fell else "stand"), "settleS": 1.0}
        finally:
            policy._read_orientation = self._raw_policy_read          # the observe-only card reads on its own
            policy.sends = False
            self._ended_reason = reason or self._ended_reason
        # reached only when the loop ended normally (a closed generator never gets here)
        yield {"command": "gB", "label": "gyro balance on", "settleS": 0.1}
        self._gyro_off = False

    def _walk_ended(self, status: str, detail: str) -> None:
        with self._lock:
            self.phase = "idle"
            self._started = None
            self.policy.sends = False
            reason = self._ended_reason or (
                "interrupted by a higher-priority behavior" if status == "interrupted" else f"{status}: {detail}")
            self.last_stop = {"reason": reason, "status": status, "at": self._wall()}
        self._restore_gyro_if_needed()
        self._log("policy", f"Walking policy stopped: {reason}")

    def _restore_gyro_if_needed(self) -> None:
        with self._lock:
            if not self._gyro_off:
                return
            self._gyro_off = False
        self.arbiter.submit_generator(
            RESTORE_BEHAVIOR, lambda: iter([{"command": "gB", "label": "gyro balance on", "settleS": 0.1}]),
            source="safety", priority=PRIORITY_SAFETY, cause={"type": "policy", "cleanup": "gyro"})

    # ---- the knee check ------------------------------------------------------------------------

    def _knee_steps(self):
        cfg = self.config
        up = STAND_DEG + int(cfg["kneeCheckDeg"])
        yield {"command": "kbalance", "label": "KNEE CHECK: stand", "settleS": cfg["standSettleS"]}
        yield {"command": "gb", "label": "gyro balance off", "settleS": 0.2}
        self._gyro_off = True
        before = _median_pitch(self._read_orientation, sleep=self._sleep)
        yield {"joints": [(j, up) for j in FRONT_KNEES], "settleS": 0.8}
        after = _median_pitch(self._read_orientation, sleep=self._sleep)
        yield {"joints": [(j, STAND_DEG) for j in FRONT_KNEES], "settleS": 0.5}
        yield {"command": "gB", "label": "gyro balance on", "settleS": 0.1}
        self._gyro_off = False
        if before is None or after is None:
            self.knee = {"verdict": "unreadable", "note": "too few tilt readings", "at": self._wall()}
            return
        delta = round(after - before, 2)
        floor = float(cfg["kneeCheckMinDeltaDeg"])
        verdict = "as simulated" if delta <= -floor else "reversed" if delta >= floor else "inconclusive"
        self.knee = {"verdict": verdict, "deltaPitchDeg": delta, "expectedDeltaDeg": KNEE_CHECK_EXPECTED_DEG,
                     "raisedByDeg": int(cfg["kneeCheckDeg"]), "at": self._wall()}

    def _knee_ended(self, status: str, detail: str) -> None:
        with self._lock:
            self.phase = "idle"
        self._restore_gyro_if_needed()
        k = self.knee
        self._log("policy", "Knee check: " + (f"{k['verdict']} ({k.get('deltaPitchDeg')} deg)" if k else status))
