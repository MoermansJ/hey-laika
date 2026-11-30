"""The firmware's own pre-programmed walk (`kwkF`), played once through the arbiter.

The walk demo page's left button: send the firmware's default walk command exactly once and let it play out. Nothing
cuts it short. On this firmware `send_command("kwkF")` returns only when the gait has finished, and until then the
firmware answers nothing else (tilt reads, even its abort), so it cannot be interrupted or timed. That is the point of
the button: it shows what the robot does out of the box, next to the learned policy.

It runs as an arbiter behavior at manual priority, so it cannot race the walking policy for the servos.
"""
import threading
import time

from app.behavior_store import PRIORITY_MANUAL, PRIORITY_SAFETY

WALK_BEHAVIOR = "firmware_walk"
RESTORE_BEHAVIOR = "firmware_walk_stand"
WALK_COMMAND = "kwkF"
STAND_SETTLE_S = 1.5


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
        yield {"command": WALK_COMMAND, "label": "FIRMWARE WALK: kwkF", "settleS": 0.3}

    def _ended(self, status: str, detail: str) -> None:
        with self._lock:
            self.phase, self._started = "idle", None
            reason = "finished" if status == "complete" else (
                "interrupted by a higher-priority behavior" if status == "interrupted" else f"{status}: {detail}")
            self.last_stop = {"reason": reason, "status": status, "at": self._wall()}
        # Leave her standing whatever ended it.
        self.arbiter.submit_generator(
            RESTORE_BEHAVIOR, lambda: iter([{"command": "kbalance", "label": "stand", "settleS": 1.0}]),
            source="safety", priority=PRIORITY_SAFETY, cause={"type": "firmware-walk", "cleanup": "stand"})
        self._log("walk", f"Firmware walk ended: {reason}")

    def status(self) -> dict:
        with self._lock:
            elapsed = (self._clock() - self._started) if self._started is not None else 0.0
            return {"active": self.active, "phase": self.phase, "elapsedS": round(elapsed, 2),
                    "lastStop": self.last_stop}
