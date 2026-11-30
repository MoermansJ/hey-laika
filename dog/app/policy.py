"""Walking policy, observed and never obeyed.

A trained PPO walking policy (exported by sim/walk_export.py as policy.npz + policy.json) is run
here at its own control rate. Each tick it is fed the observation the simulation trained it on and
its answer is recorded. NOTHING is sent to the robot: this module is given one thing, a function
that reads the tilt sensor, and has no handle on the arbiter, the controller or any servo. The
console shows the frames so Jon can see what goes in and what would come out before anything is
allowed to move her (tests/test_policy.py pins that this file never reaches the motion code).

The observation mirrors BittleWalkEnv._obs() in imu_commands_clock mode with the heading input,
and the sensing mirrors its `rates = "differenced"` path, because that is what Laika can supply
(her tilt sensor reports angles only, so a turning rate is the change between two reads over the
time between them; a read that fails keeps the old angles and rates):

    roll, pitch                      rad, simulation sign convention
    roll rate, pitch rate, yaw rate  rad/s, differenced
    the last three actions, newest first (8 each): the actions as SENT, after the per-step limit
        and whole-degree rounding the real command link imposes
    sin, cos of the rhythm clock     the clock is plain arithmetic here, as in the simulation
    heading error                    yaw minus the yaw at the moment the policy was started, wrapped

Sign convention. The sensor and the simulation agree on pitch (positive nose down) and yaw (left
positive). They differ on roll: Laika's `gp` roll is negative with the right side down
(CLAUDE.md, verified 2026-11-14), the simulation's roll is positive there (walk_env._body_state),
so the live roll is negated on the way in. That flip is derived from reading the two, not tested
by feeding the policy from the dog.

The output is the policy's 8 actions in [-1, 1] and the joint targets they mean in the
simulation's mirrored "leg frame" (right-side angles sign-flipped so one number means one posture
on both sides). They are deliberately NOT mapped to firmware joint indices or signs: which way a
positive knee angle moves Laika's lower leg is an open question (CLAUDE.md, open question 13).
"""
import json
import logging
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

FRAMES_MAX = 300
SOURCES = ("live", "manual")
LIMITS_DEG = {"rollDeg": 90.0, "pitchDeg": 90.0}      # manual input bounds; yaw is unbounded (it is unwrapped)
_HISTORY = 3


class PolicyUnavailable(RuntimeError):
    """No exported policy is present (run sim/walk_export.py)."""


class WalkPolicy:
    """The exported network and what it needs to be used: pure numpy, no PyTorch."""

    def __init__(self, model_dir: Path):
        meta_path, weights_path = Path(model_dir) / "policy.json", Path(model_dir) / "policy.npz"
        if not (meta_path.exists() and weights_path.exists()):
            raise PolicyUnavailable(f"no exported policy in {model_dir} (run sim/walk_export.py)")
        self.meta = json.loads(meta_path.read_text(encoding="utf-8"))
        with np.load(weights_path) as z:
            self.w = [(z[f"w{i}"], z[f"b{i}"]) for i in range(3)]
            self.mean, self.var = z["obs_mean"], z["obs_var"]
            self.eps, self.clip = float(z["obs_eps"]), float(z["obs_clip"])
        self.inputs = list(self.meta["inputs"])
        if self.w[0][0].shape[0] != len(self.inputs) or self.w[2][0].shape[1] != len(self.meta["joints"]):
            raise PolicyUnavailable("policy.json and policy.npz disagree about the input/output sizes")

    def act(self, obs: np.ndarray) -> np.ndarray:
        x = np.clip((obs - self.mean) / np.sqrt(self.var + self.eps), -self.clip, self.clip)
        (w0, b0), (w1, b1), (w2, b2) = self.w
        x = np.tanh(x @ w0 + b0)
        x = np.tanh(x @ w1 + b1)
        return np.clip(x @ w2 + b2, -1.0, 1.0)


def list_models(root) -> list[dict]:
    """Every exported policy folder under `root` (a `walk_policy*` folder holding policy.json + policy.npz),
    one entry per training run, sorted by run name. The folder named plain `walk_policy` is the default."""
    found: dict[str, dict] = {}
    for folder in sorted(Path(root).glob("walk_policy*")):
        if not (folder / "policy.npz").exists():
            continue
        try:
            meta = json.loads((folder / "policy.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        run = meta.get("run") or folder.name
        found.setdefault(run, {"id": run, "dir": folder.name, "label": meta.get("label"),
                               "maxTargetStepDeg": meta.get("maxTargetStepDeg"), "controlHz": meta.get("controlHz")})
    return [found[k] for k in sorted(found)]


def _wrap(angle: float) -> float:
    return float(np.arctan2(np.sin(angle), np.cos(angle)))


class PolicyService:
    """Runs the policy on a timer while enabled and keeps the last frames for the console."""

    def __init__(self, model_dir, read_orientation, clock=time.monotonic, wall=time.time):
        self._read_orientation = read_orientation       # () -> {"yaw","pitch","roll"} degrees, or None
        self._clock, self._wall = clock, wall
        self._lock = threading.RLock()
        self._frames: deque = deque(maxlen=FRAMES_MAX)
        self._seq = 0
        self._stop = threading.Event()          # a fresh one per run, so a quick off-on cannot revive the old loop
        self._sensor: dict | None = None
        self.enabled = False
        self.sends = False                      # set by whoever relays the output to the robot (policy_drive.py)
        self.envelope: tuple[np.ndarray, np.ndarray] | None = None   # extra per-joint limits, deg (lo, hi)
        self.source = "live"
        self.manual = {"rollDeg": 0.0, "pitchDeg": 0.0, "yawDeg": 0.0}
        self.policy: WalkPolicy | None = None
        self.unavailable: str | None = None
        try:
            self.policy = WalkPolicy(model_dir)
        except PolicyUnavailable as exc:
            self.unavailable = str(exc)
            logger.warning("walking policy not loaded: %s", exc)
        self._start_episode()

    # ---- episode state -------------------------------------------------------------------------

    def _start_episode(self) -> None:
        """Forget the history: the next tick behaves like the first step of a fresh episode."""
        pose = self.policy.meta["pose"] if self.policy else {"nominalShoulderDeg": 30.0, "nominalKneeDeg": 30.0}
        joints = self.policy.meta["joints"] if self.policy else ["shoulder", "knee"] * 4
        self._nominal = np.array([pose["nominalKneeDeg"] if "knee" in name else pose["nominalShoulderDeg"]
                                  for name in joints], dtype=np.float64)
        self._action_hist = [np.zeros(8) for _ in range(_HISTORY)]          # newest first
        self._last_target = self._nominal.copy()
        self._phase = 0.0
        self._last_angles: np.ndarray | None = None                        # roll, pitch, yaw in rad
        self._rates = np.zeros(3)
        self._age = 0.0
        self._goal_yaw = 0.0
        self._last_tick: float | None = None
        self._ticks = 0
        self._misses = 0

    # ---- control -------------------------------------------------------------------------------

    def load_model(self, model_dir) -> None:
        """Swap in another exported policy and start a fresh episode. Raises PolicyUnavailable (and keeps
        the current policy) when the folder holds no usable export. The caller makes sure nothing is
        driving on the old one."""
        policy = WalkPolicy(model_dir)
        with self._lock:
            self.policy = policy
            self.unavailable = None
            self._frames.clear()
            self._start_episode()

    def configure(self, enabled=None, source=None, manual=None) -> dict:
        if source is not None and source not in SOURCES:
            raise ValueError(f"source must be one of {SOURCES}")
        if enabled and self.policy is None:
            raise PolicyUnavailable(self.unavailable or "no policy loaded")
        with self._lock:
            if manual is not None:
                for key, value in manual.items():
                    if key not in self.manual:
                        raise ValueError(f"unknown manual input '{key}'")
                    value = float(value)
                    if key in LIMITS_DEG and abs(value) > LIMITS_DEG[key]:
                        raise ValueError(f"'{key}' must be within +-{LIMITS_DEG[key]:g}")
                    self.manual[key] = value
            if source is not None and source != self.source:
                self.source = source
                self._start_episode()
            if enabled is True and not self.enabled:
                self._start_episode()
                self.enabled = True
                self._stop = threading.Event()
                threading.Thread(target=self._loop, args=(self._stop,), name="walk-policy", daemon=True).start()
            elif enabled is False and self.enabled:
                self.enabled = False
                self._stop.set()
        return self.status()

    def set_envelope(self, lo, hi) -> None:
        """Tighten the joint limits below the exported ones (per joint, degrees, in `joints` order).
        Applied before the per-step limit, so the previous-action inputs stay what was really sent."""
        lo, hi = np.asarray(lo, dtype=np.float64), np.asarray(hi, dtype=np.float64)
        if lo.shape != (8,) or hi.shape != (8,) or np.any(lo > hi):
            raise ValueError("envelope needs 8 (lo, hi) pairs with lo <= hi")
        self.envelope = (lo, hi)

    def reset(self) -> dict:
        """New episode: clears the action history, the clock and the heading goal, and the frame log."""
        with self._lock:
            self._start_episode()
            self._frames.clear()
        return self.status()

    def stop(self) -> None:
        self.enabled = False
        self._stop.set()

    def _loop(self, stop: threading.Event) -> None:
        period = 1.0 / self.policy.meta["controlHz"]
        while not stop.is_set():
            started = self._clock()
            try:
                self.tick()
            except Exception:
                logger.exception("policy tick failed")
            if stop.wait(max(0.0, period - (self._clock() - started))):
                break

    # ---- one control step ----------------------------------------------------------------------

    def _read(self) -> np.ndarray | None:
        """(roll, pitch, yaw) in rad in the simulation's convention, None when no reading came back."""
        if self.source == "manual":
            m = self.manual
            roll_deg, pitch_deg, yaw_deg = m["rollDeg"], m["pitchDeg"], m["yawDeg"]
        else:
            read = self._read_orientation()
            if not read:
                return None
            roll_deg, pitch_deg, yaw_deg = read["roll"], read["pitch"], read["yaw"]
        self._sensor = {"rollDeg": roll_deg, "pitchDeg": pitch_deg, "yawDeg": yaw_deg}
        return np.deg2rad([-roll_deg, pitch_deg, yaw_deg])          # roll: the sensor's sign is the opposite

    def tick(self) -> dict:
        """One control step: read, build the observation, run the policy, record the frame."""
        policy = self.policy
        if policy is None:
            raise PolicyUnavailable(self.unavailable or "no policy loaded")
        with self._lock:
            now = self._clock()
            dt = (now - self._last_tick) if self._last_tick is not None else 0.0
            self._last_tick = now
            self._sensor = None
            angles = self._read()
            got = angles is not None
            if self._last_angles is None:
                if got:                                            # the first read starts the episode
                    self._last_angles, self._rates, self._age = angles, np.zeros(3), 0.0
                    self._goal_yaw = float(angles[2])
            else:
                self._age += dt
                if got:
                    d = angles - self._last_angles
                    d[2] = _wrap(d[2])
                    self._rates = d / max(self._age, 1e-6)
                    self._last_angles, self._age = angles, 0.0
                else:
                    self._misses += 1
            if self._last_angles is None:
                return self._record(None, None, None, None, dt, got)

            roll, pitch, yaw = self._last_angles
            angle = 2.0 * np.pi * self._phase
            obs = np.concatenate([[roll, pitch], self._rates, *self._action_hist,
                                  [np.sin(angle), np.cos(angle)],
                                  [_wrap(float(yaw) - self._goal_yaw)]]).astype(np.float64)
            raw = policy.act(obs)
            sent, target, limited = self._to_command(raw)
            self._action_hist = [sent] + self._action_hist[:_HISTORY - 1]
            self._phase = (self._phase + (dt if dt else 1.0 / policy.meta["controlHz"])
                           / policy.meta["clock"]["periodS"]) % 1.0
            return self._record(obs, raw, sent, (target, limited), dt, got)

    def _to_command(self, raw: np.ndarray):
        """What the real command link would let through: clamp to the joint limits, move each target
        at most maxTargetStepDeg from the last one (the firmware drops a command sent while the last
        move runs), round to whole degrees. Returns (action as sent, target deg, which were limited)."""
        meta, pose = self.policy.meta, self.policy.meta["pose"]
        scale, lo, hi = pose["actionScaleDeg"], pose["limitLoDeg"], pose["limitHiDeg"]
        if self.envelope is not None:
            lo, hi = np.maximum(lo, self.envelope[0]), np.minimum(hi, self.envelope[1])
        wanted = np.clip(self._nominal + raw * scale, lo, hi)
        target, limited = wanted, np.zeros(8, dtype=bool)
        step = meta.get("maxTargetStepDeg", 0)
        if step:
            target = self._last_target + np.clip(wanted - self._last_target, -step, step)
            limited = np.abs(target - wanted) > 1e-9
        quantum = meta.get("servoQuantumDeg", 0)
        if quantum:
            target = np.round(target / quantum) * quantum
        target = np.clip(target, lo, hi)
        self._last_target = target
        return (target - self._nominal) / scale, target, limited

    def _record(self, obs, raw, sent, command, dt, got) -> dict:
        meta = self.policy.meta
        frame = {"seq": self._seq + 1, "at": self._wall(), "tick": self._ticks, "source": self.source,
                 "dtS": round(dt, 4), "read": got, "sensor": self._sensor, "sentToRobot": self.sends}
        if obs is None:
            frame.update({"inputs": None, "action": None})
        else:
            target, limited = command
            frame.update({
                "inputs": {name: round(float(v), 5) for name, v in zip(self.policy.inputs, obs)},
                "obs": [round(float(v), 5) for v in obs],
                "action": [round(float(v), 4) for v in raw],
                "actionSent": [round(float(v), 4) for v in sent],
                "legTargetDeg": dict(zip(meta["joints"], (int(round(float(v))) for v in target))),
                "stepLimited": [bool(v) for v in limited],
                "phase": round(self._phase, 4),
            })
            self._ticks += 1
        self._seq += 1
        self._frames.append(frame)
        return frame

    # ---- views ---------------------------------------------------------------------------------

    def frames(self, since: int = 0, limit: int = 50) -> list[dict]:
        """Frames newer than `since`, oldest first, at most `limit` of the newest."""
        with self._lock:
            rows = [f for f in self._frames if f["seq"] > since]
        return rows[-max(1, int(limit)):]

    def status(self) -> dict:
        meta = self.policy.meta if self.policy else {}
        with self._lock:
            return {
                "available": self.policy is not None, "unavailable": self.unavailable,
                "enabled": self.enabled, "source": self.source, "sources": list(SOURCES),
                "manual": dict(self.manual), "sendsToRobot": self.sends,
                "run": meta.get("run"), "label": meta.get("label"), "controlHz": meta.get("controlHz"),
                "inputs": meta.get("inputs"), "joints": meta.get("joints"),
                "ticks": self._ticks, "missedReads": self._misses, "lastSeq": self._seq,
            }
