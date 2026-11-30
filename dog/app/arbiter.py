"""The behavior arbiter: single owner of all robot motion.

Every behavior source (lifecycle events, manual GUI, agents, safety
responses) submits here. Priority convention: LOWER number wins
(1 safety · 2 manual · 3 agent · 4 lifecycle · 5 idle).

Semantics:
- Idle arbiter: submission executes immediately.
- Busy: a strictly higher-priority submission preempts an interruptible
  current behavior AT THE NEXT STEP BOUNDARY; non-interruptible behaviors
  finish first (the submission waits at the front of the queue).
- Equal/lower priority queues (bounded, max 10) or is explicitly rejected —
  never silently dropped.
- Per-behavior cooldowns reject rapid re-triggers.
- Every run and transition lands in the store's run log and is pushed to
  listeners (activity log / STOMP via the app layer).
- Provenance: every submission carries a `cause` dict (raw event + matched
  binding, or manual/agent origin) that lands in the run log; interrupted
  runs record `preempted_by` — the preemptor's run id, or "manual_stop".
"""
import logging
import threading
import time
import uuid

from app import action_feed as action_feed_mod

logger = logging.getLogger(__name__)

QUEUE_MAX = 10


class Arbiter:
    def __init__(self, controller, store, on_change=None,
                 sleep_fn=time.sleep, action_feed=None):
        self.controller = controller
        self.store = store
        self.on_change = on_change or (lambda status: None)
        self._sleep = sleep_fn
        # Optional per-step feed (action_feed.py). The store's run log is one
        # row per submission; this is one entry per step actually dispatched,
        # which is the only place a continuous generator's individual
        # decisions (a Fruitfly burst, a route leg) are ever visible.
        self.action_feed = action_feed

        self._lock = threading.RLock()
        self._work = threading.Condition(self._lock)
        self._queue: list[dict] = []      # sorted: (priority, seq)
        self._current: dict | None = None
        self._interrupt = False
        self._interrupted_by: str | None = None  # preemptor run id | "manual_stop"
        self._seq = 0
        self._last_start: dict[str, float] = {}
        # Wall-clock of the last command THIS arbiter sent. The idle ladder
        # compares it with controller.last_motion_at to tell arbiter motion
        # (must not reset the ladder) from external motion (must).
        self.last_motion_at: float | None = None
        self._stop_thread = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    # ---- public API --------------------------------------------------------

    def submit(self, behavior_name: str, source: str = "manual",
               priority: int = 2, cause: dict | None = None,
               suppress_avoidance: bool = False) -> dict:
        behavior = self.store.behavior(behavior_name)
        if behavior is None:
            from app.metrics import metrics
            metrics.inc("behavior.rejected")
            return {"status": "rejected", "reason": "behavior not found"}
        return self._enqueue(behavior_name, source, priority, cause,
                             cooldown=behavior.get("cooldownS") or 0,
                             suppress_avoidance=suppress_avoidance)

    def submit_generator(self, name: str, factory, source: str = "manual",
                         priority: int = 2, cause: dict | None = None,
                         interruptible: bool = True,
                         suppress_avoidance: bool = False, on_end=None) -> dict:
        """A behavior whose steps come from code: `factory()` returns an
        iterable of step dicts ({command, settleS}), typically a generator
        that decides the next step after the previous one settled (a route
        that re-reads the ranger between bursts). The arbiter still owns
        execution, preemption at step boundaries and the run log."""
        return self._enqueue(name, source, priority, cause, cooldown=0,
                             suppress_avoidance=suppress_avoidance,
                             factory=factory, interruptible=interruptible,
                             on_end=on_end)

    def interrupt_requested(self) -> bool:
        """True once a preemption or stop is pending for the running behavior,
        so a generator busy between yields can wind down early."""
        with self._lock:
            return bool(self._interrupt and self._current
                        and self._current.get("interruptible", True))

    def current_behavior(self) -> str | None:
        """Name of the running behavior, without the run-log query status() makes."""
        with self._lock:
            return self._current["behavior"] if self._current else None

    def avoidance_suppressed(self) -> bool:
        """True while the running behavior asked reactive avoidance to stand
        down (an explicit override such as a jump over an obstacle)."""
        with self._lock:
            return bool(self._current and self._current.get("suppress_avoidance"))

    def _enqueue(self, behavior_name: str, source: str, priority: int,
                 cause: dict | None, cooldown: float, suppress_avoidance: bool,
                 factory=None, interruptible: bool | None = None,
                 on_end=None) -> dict:
        from app.metrics import metrics

        with self._lock:
            last = self._last_start.get(behavior_name, 0)
            if cooldown and time.time() - last < cooldown:
                metrics.inc("behavior.rejected")
                return {"status": "rejected", "reason": "cooldown"}
            # Duplicate suppression: same behavior already running or queued.
            if self._current and self._current["behavior"] == behavior_name:
                metrics.inc("behavior.rejected")
                return {"status": "rejected", "reason": "already running"}
            if any(s["behavior"] == behavior_name for s in self._queue):
                metrics.inc("behavior.rejected")
                return {"status": "rejected", "reason": "already queued"}
            if len(self._queue) >= QUEUE_MAX:
                metrics.inc("behavior.rejected")
                return {"status": "rejected", "reason": "queue full"}
            metrics.inc("behavior.submitted")
            metrics.inc(f"behavior.priority.{priority}")

            self._seq += 1
            submission = {"behavior": behavior_name, "source": source,
                          "priority": priority, "seq": self._seq,
                          "cause": cause or {"type": source},
                          "run_id": str(uuid.uuid4()),
                          "suppress_avoidance": suppress_avoidance,
                          "factory": factory, "on_end": on_end}
            if interruptible is not None:
                submission["interruptible"] = interruptible
            self._queue.append(submission)
            self._queue.sort(key=lambda s: (s["priority"], s["seq"]))

            preempting = (self._current is not None
                          and priority < self._current["priority"]
                          and self._current.get("interruptible", True))
            if preempting:
                self._interrupt = True
                self._interrupted_by = submission["run_id"]
                metrics.inc("behavior.preemptions")
            self._work.notify_all()
            position = self._queue.index(submission)
            return {"status": "preempting" if preempting else
                    ("executing" if self._current is None and position == 0
                     else "queued"),
                    "position": position}

    def stop_current(self) -> dict:
        with self._lock:
            if self._current is None:
                return {"stopped": False, "reason": "nothing running"}
            if not self._current.get("interruptible", True):
                # The executor ignores the flag for these; say so instead
                # of promising a stop that will not happen.
                return {"stopped": False, "reason": "not interruptible",
                        "behavior": self._current["behavior"]}
            self._interrupt = True
            self._interrupted_by = "manual_stop"
            self._work.notify_all()
            return {"stopped": True, "behavior": self._current["behavior"]}

    def status(self) -> dict:
        with self._lock:
            current = None
            if self._current:
                current = {k: self._current[k] for k in
                           ("behavior", "source", "priority")}
                current["step"] = self._current.get("step", 0)
                current["stepTotal"] = self._current.get("stepTotal", 0)
                current["cause"] = self._current.get("cause")
                current["runId"] = self._current.get("run_id")
                current["suppressAvoidance"] = bool(self._current.get("suppress_avoidance"))
                current["generated"] = self._current.get("factory") is not None
            queued = [{**{k: s[k] for k in ("behavior", "source", "priority")},
                       "cause": s.get("cause"), "runId": s.get("run_id")}
                      for s in self._queue]
        return {"current": current, "queued": queued,
                "recentRuns": self.store.recent_runs(10)}

    def shutdown(self) -> None:
        with self._lock:
            self._stop_thread = True
            self._interrupt = True
            self._work.notify_all()

    # ---- executor ----------------------------------------------------------

    def _run(self) -> None:
        while True:
            with self._lock:
                while not self._queue and not self._stop_thread:
                    self._work.wait()
                if self._stop_thread:
                    return
                submission = self._queue.pop(0)
                if submission.get("factory") is not None:
                    behavior = {"name": submission["behavior"], "steps": None,
                                "interruptible": submission.get("interruptible", True)}
                else:
                    behavior = self.store.behavior(submission["behavior"])
                    if behavior is None:
                        continue
                submission["interruptible"] = behavior.get("interruptible", True)
                submission["stepTotal"] = (len(behavior["steps"])
                                           if behavior["steps"] is not None else 0)
                submission["step"] = 0
                self._current = submission
                self._interrupt = False
                self._interrupted_by = None
                self._last_start[behavior["name"]] = time.time()
            self._execute(submission, behavior)

    def _execute(self, submission: dict, behavior: dict) -> None:
        run_id = self.store.log_start(behavior["name"], submission["source"],
                                      submission["priority"],
                                      cause=submission["cause"],
                                      run_id=submission["run_id"])
        self._notify()
        status, detail = "complete", ""
        steps = behavior["steps"]
        generated = steps is None
        entry = None
        try:
            if generated:
                steps = submission["factory"]()
            for index, step in enumerate(steps):
                with self._lock:
                    if self._interrupt and submission["interruptible"]:
                        status, detail = "interrupted", "preempted/stopped"
                        break
                    submission["step"] = index + 1
                command = (step or {}).get("command")
                # One feed entry per dispatched step, labelled by whatever the
                # generator called it ("FORWARD") or the raw skill it sent.
                entry = self._feed_push(submission, behavior, step, index + 1, command)
                if command:
                    sent = self.controller.send_command(command)
                    self.last_motion_at = time.time()
                    if not sent and command != "kup":
                        logger.warning("Behavior %s step failed: %s",
                                       behavior["name"], command)
                        self._feed_finish(entry, "failed")
                        if generated:
                            step["failed"] = True   # the generator decides
                        else:
                            status = "failed"
                            detail = f"step {index + 1} failed: {command}"
                joints = (step or {}).get("joints")
                if joints and not command:
                    # A direct joint move [(index, angle), ...] (the walking policy's
                    # 10 Hz targets). Same ownership, same failure handling as a skill.
                    if step.get("readTilt"):
                        # the move and a tilt read in one exchange; the reply lines go back to the generator
                        sent, step["tiltLines"] = self.controller.move_joints_and_read(joints)
                    else:
                        sent = self.controller.move_joints(joints)
                    self.last_motion_at = time.time()
                    if not sent:
                        logger.warning("Behavior %s joint move failed: %s",
                                       behavior["name"], joints)
                        self._feed_finish(entry, "failed")
                        if generated:
                            step["failed"] = True
                        else:
                            status = "failed"
                            detail = f"step {index + 1} joint move failed"
                if step and step.get("status"):
                    status, detail = step["status"], step.get("detail", "")
                self._sleep(float((step or {}).get("settleS", 1.0)))
                self._feed_finish(entry, "done")
                entry = None
                self._notify()
        except Exception as exc:
            logger.exception("Behavior %s crashed", behavior["name"])
            status, detail = "failed", str(exc)
        finally:
            # A step still in flight when the run ends (crash, or a stop that
            # landed mid-settle) must not be left reading "executing" forever.
            self._feed_finish(entry, "interrupted" if status == "interrupted" else status)
            if generated and hasattr(steps, "close"):
                try:
                    steps.close()
                except Exception:
                    logger.exception("Generator for %s did not close cleanly",
                                     behavior["name"])
            with self._lock:
                preempted_by = (self._interrupted_by
                                if status == "interrupted" else None)
                self._current = None
                self._interrupt = False
                self._interrupted_by = None
            self.store.log_end(run_id, status, detail,
                               preempted_by=preempted_by)
            on_end = submission.get("on_end")
            if on_end is not None:
                try:
                    on_end(status, detail)
                except Exception:
                    logger.exception("on_end for %s failed", behavior["name"])
            self._notify()

    # ---- per-action feed ---------------------------------------------------

    def _feed_push(self, submission: dict, behavior: dict, step: dict | None,
                   index: int, command: str | None) -> dict | None:
        """One entry per dispatched step. `label` lets a generator name what
        it decided ("FORWARD") instead of the raw skill token it maps to."""
        if self.action_feed is None:
            return None
        label = (step or {}).get("label")
        if not label and not command:
            return None          # a pure pause/status step isn't an action
        try:
            return self.action_feed.push(
                tag=action_feed_mod.source_tag(submission.get("cause"),
                                               submission.get("source", "")),
                action=label or command,
                command=command,
                behavior=behavior["name"],
                run_id=submission.get("run_id"),
                step=index)
        except Exception:
            logger.exception("Action feed push failed")
            return None

    def _feed_finish(self, entry: dict | None, status: str) -> None:
        if self.action_feed is None or entry is None:
            return
        try:
            self.action_feed.finish(entry, status)
        except Exception:
            logger.exception("Action feed finish failed")

    def _notify(self) -> None:
        try:
            self.on_change(self.status())
        except Exception:
            logger.exception("Arbiter on_change listener failed")
