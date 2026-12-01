"""The firmware's own pre-programmed walk (`kwkF`), played once through the arbiter.

The walk demo page's left button: send the firmware's default walk command exactly once and let it play out. Nothing
cuts it short. On this firmware `send_command("kwkF")` returns only when the gait has finished, and until then the
firmware answers nothing else (tilt reads, even its abort), so it cannot be interrupted or timed. That is the point of
the button: it shows what the robot does out of the box, next to the learned policy.

All or nothing: ONE `kwkF`, no timer, nothing sent after it. The command returns early (2026-12-01, hotspot WiFi: the
step came back after ~0.25 s, four runs out of four) while the gait carries on in the firmware, so anything sent right
after it cuts the walk off. The old stand-up that always followed did exactly that: she showed the first frame of the
stride and stopped. A walk that ends normally therefore sends nothing; only one that was interrupted or failed gets the
stand-up (the safety net), because then she may be left mid-motion.

It runs as an arbiter behavior at manual priority, so it cannot race the walking policy for the servos.
"""
import threading
import time

from app.behavior_store import PRIORITY_MANUAL, PRIORITY_SAFETY

WALK_BEHAVIOR = "firmware_walk"
RESTORE_BEHAVIOR = "firmware_walk_stand"
WALK_COMMAND = "kwkF"
STAND_SETTLE_S = 1.5
WALK_QUIET_S = 3.0      # background sensor reads stay off the firmware this long (one cycle is ~1.55 s)


class WalkRefused(RuntimeError):
    """The walk was not started (something else is moving her)."""


class FirmwareWalkService:
    def __init__(self, arbiter, blocked_by=lambda: None, log=lambda kind, message: None,
                 wall=time.time, clock=time.monotonic):
        self.arbiter = arbiter
        self._blocked_by = blocked_by           # () -> reason text when another walk owns her, else None
        self._log = log
        self._wall, self._clock = wall, clock
        self._lock = threading.RLock()
        self.phase = "idle"                     # idle | standing | walking
        self._started: float | None = None
        self.last_stop: dict | None = None

    @property
    def active(self) -> bool:
        return self.phase != "idle"

    def start(self) -> dict:
        with self._lock:
            if self.active:
                raise WalkRefused("the firmware walk is already running")
            other = self._blocked_by()
            if other:
                raise WalkRefused(other)
            self.phase, self._started = "standing", self._clock()
            self.last_stop = None
        result = self.arbiter.submit_generator(
            WALK_BEHAVIOR, self._steps, source="manual", priority=PRIORITY_MANUAL,
            cause={"type": "firmware-walk"}, on_end=self._ended)
        if result.get("status") == "rejected":
            with self._lock:
                self.phase, self._started = "idle", None
            raise WalkRefused(f"the arbiter rejected it: {result.get('reason') or result.get('status')}")
        self._log("walk", f"Firmware walk started ({WALK_COMMAND}, played once)")
        return self.status()

    def _steps(self):
        yield {"command": "kbalance", "label": "FIRMWARE WALK: stand", "settleS": STAND_SETTLE_S}
        with self._lock:
            self.phase, self._started = "walking", self._clock()
        # Hold the background pollers off her for the gait. Found 2026-12-01 in the frame trace: kwkF starts the
        # navigator's "moving" window, its ranger then sends `XU` ~5x/s, and each new command cuts the running gait
        # off, so she showed the first frame of the stride and froze. Not a timer on the walk: the walk is untouched.
        self.arbiter.controller.quiet_until = self._wall() + WALK_QUIET_S
        yield {"command": WALK_COMMAND, "label": "FIRMWARE WALK: kwkF", "settleS": 0.3}

    def _ended(self, status: str, detail: str) -> None:
        with self._lock:
            self.phase, self._started = "idle", None
            reason = "finished" if status == "complete" else (
                "interrupted by a higher-priority behavior" if status == "interrupted" else f"{status}: {detail}")
            self.last_stop = {"reason": reason, "status": status, "at": self._wall()}
        # A walk that ended normally is still gaiting in the firmware: send NOTHING, a stand-up would cut it off.
        # Only an interrupted or failed one is stood up.
        if status != "complete":
            self.arbiter.submit_generator(
                RESTORE_BEHAVIOR, lambda: iter([{"command": "kbalance", "label": "stand", "settleS": 1.0}]),
                source="safety", priority=PRIORITY_SAFETY, cause={"type": "firmware-walk", "cleanup": "stand"})
        self._log("walk", f"Firmware walk ended: {reason}")

    def status(self) -> dict:
        with self._lock:
            elapsed = (self._clock() - self._started) if self._started is not None else 0.0
            return {"active": self.active, "phase": self.phase, "elapsedS": round(elapsed, 2),
                    "lastStop": self.last_stop}
