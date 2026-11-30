"""Letting the walking policy drive: what it sends through the arbiter, when it stops, and what it
leaves behind (gyro balancing back on). Uses the mock controller and a stubbed tilt sensor."""
import time
from pathlib import Path

import numpy as np
import pytest

from app.arbiter import Arbiter
from app.behavior_store import BehaviorStore
from app.bittle_controller import MockBittleController
from app.config import Config
from app.models import init_db
from app.policy import PolicyService
from app.policy_drive import FIRMWARE_JOINT, DriveRefused, PolicyDriveService

MODEL_DIR = Path(Config.WALK_POLICY_DIR)


def setup_module(module):
    init_db()


class Recorder(MockBittleController):
    """The mock controller, remembering every command and joint move in order."""

    def __init__(self):
        super().__init__()
        self.log = []
        self.fail_moves = False
        self.tilt = None                    # the stubbed sensor, set by build()

    def send_command(self, command):
        self.log.append(("cmd", command))
        return super().send_command(command)

    def move_joints(self, moves):
        self.log.append(("joints", list(moves)))
        return False if self.fail_moves else super().move_joints(moves)

    def move_joints_and_read(self, moves):
        """One exchange: the move, and the `gp` line the sensor stub would print (or just the echo)."""
        if not self.move_joints_logged(moves):
            return False, None
        value = self.tilt.value if self.tilt else None
        if value is None:
            return True, ["g"]
        return True, [f"ICM: 0.00 0.00 9.81 {value['yaw']:.1f} {value['pitch']:.1f} {value['roll']:.1f}	g"]

    def move_joints_logged(self, moves):
        return self.move_joints(moves)


class Tilt:
    """A tilt sensor: level unless told otherwise (None = the read fails)."""

    def __init__(self):
        self.value = {"roll": 0.0, "pitch": 0.0, "yaw": 0.0}

    def __call__(self):
        return None if self.value is None else dict(self.value)


def build(config=None, blocked=None):
    ctrl = Recorder()
    ctrl.connect()
    store = BehaviorStore()
    store.init()
    arbiter = Arbiter(ctrl, store, sleep_fn=lambda s: None)
    tilt = Tilt()
    ctrl.tilt = tilt
    policy = PolicyService(MODEL_DIR, tilt)
    drive = PolicyDriveService(arbiter, ctrl, policy, tilt, config={"maxDurationS": 5.0, **(config or {})},
                               blocked_by=blocked, sleep=lambda s: None)
    return ctrl, arbiter, policy, drive, tilt


def wait_for(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def finished(drive, arbiter):
    def idle():
        status = arbiter.status()
        return not drive.active and status["current"] is None and not status["queued"]
    return wait_for(idle)


def moves(ctrl):
    return [m for kind, m in ctrl.log if kind == "joints"]


def stop_after(policy, drive, n):
    """Wrap policy.tick so the console's stop arrives on the n-th tick."""
    real, count = policy.tick, {"n": 0}

    def tick():
        count["n"] += 1
        if count["n"] == n:
            drive.stop()
        return real()

    policy.tick = tick


def test_the_firmware_mapping_covers_the_eight_leg_joints_once():
    assert sorted(FIRMWARE_JOINT.values()) == [8, 9, 10, 11, 12, 13, 14, 15]
    assert [FIRMWARE_JOINT[n] for n in ("LF_shoulder", "LF_knee")] == [8, 12]     # front-left hip, knee
    assert [FIRMWARE_JOINT[n] for n in ("RB_shoulder", "RB_knee")] == [10, 14]    # back-right hip, knee


def test_walk_stands_switches_balance_off_walks_then_stands_and_switches_it_on():
    ctrl, arbiter, policy, drive, tilt = build()
    stop_after(policy, drive, 6)
    drive.start()
    assert finished(drive, arbiter)
    assert ctrl.log[0] == ("cmd", "kbalance") and ctrl.log[1] == ("cmd", "gb")
    assert ctrl.log[-2:] == [("cmd", "kbalance"), ("cmd", "gB")]
    sent = moves(ctrl)
    assert len(sent) >= 5
    for move in sent:
        assert [j for j, _ in move] == [8, 9, 10, 11, 12, 13, 14, 15]
        assert all(isinstance(a, int) for _, a in move)
    assert drive.last_stop["reason"] == "stopped from the console"
    assert policy.sends is False and drive.status()["gyroBalanceOff"] is False


def test_frames_say_they_are_sent_while_driving_and_not_after():
    ctrl, arbiter, policy, drive, tilt = build()
    drive.start()
    assert wait_for(lambda: len(moves(ctrl)) >= 3)
    assert policy.status()["sendsToRobot"] is True and policy.frames()[-1]["sentToRobot"] is True
    drive.stop()
    assert finished(drive, arbiter)
    assert policy.status()["sendsToRobot"] is False


def test_targets_stay_inside_the_envelope_and_the_step_limit():
    ctrl, arbiter, policy, drive, tilt = build()
    policy.policy.act = lambda obs: np.full(8, 1.0)                          # always ask for the maximum
    stop_after(policy, drive, 12)
    drive.start()
    assert finished(drive, arbiter)
    sent = moves(ctrl)
    first = dict(sent[0])
    step = int(policy.policy.meta["maxTargetStepDeg"])                       # the exported model's own cap (18 to walk13, 12 since walk15)
    assert {first[j] for j in (8, 9, 10, 11)} == {30 + step}                 # one capped step from the stand
    assert {first[j] for j in (12, 13, 14, 15)} == {min(45, 30 + step)}      # the knee envelope bites when the step is larger
    prev = [30] * 8
    for move in sent:
        now = dict(move)
        assert all(now[j] <= 45 for j in (12, 13, 14, 15))                   # knee envelope
        assert all(now[j] <= 75 for j in (8, 9, 10, 11))                     # hip envelope
        assert max(abs(a - b) for (_, a), b in zip(move, prev)) <= step
        prev = [a for _, a in move]
    assert all(a == 45 for j, a in sent[-1] if j >= 12)                      # knees arrive at the envelope, not 65


def test_time_limit_ends_the_walk_by_itself():
    ctrl, arbiter, policy, drive, tilt = build()
    clock = {"t": 0.0}
    drive._clock = lambda: clock["t"]
    real = policy.tick

    def tick():
        clock["t"] += 1.0                                                     # one simulated second per tick
        return real()

    policy.tick = tick
    drive.start(max_duration_s=3)
    assert finished(drive, arbiter)
    assert "time limit" in drive.last_stop["reason"]
    assert ctrl.log[-2:] == [("cmd", "kbalance"), ("cmd", "gB")]


def test_a_tip_over_lies_her_down_instead_of_standing():
    ctrl, arbiter, policy, drive, tilt = build()
    real, n = policy.tick, {"i": 0}

    def tick():
        n["i"] += 1
        if n["i"] == 4:
            tilt.value = {"roll": 55.0, "pitch": 3.0, "yaw": 0.0}
        return real()

    policy.tick = tick
    drive.start()
    assert finished(drive, arbiter)
    assert "tipped over" in drive.last_stop["reason"]
    assert ctrl.log[-2:] == [("cmd", "krest"), ("cmd", "gB")]


def test_it_does_not_walk_if_she_is_not_standing_level():
    ctrl, arbiter, policy, drive, tilt = build()
    tilt.value = {"roll": 0.0, "pitch": 30.0, "yaw": 0.0}
    drive.start()
    assert finished(drive, arbiter)
    assert moves(ctrl) == [] and "not standing level" in drive.last_stop["reason"]
    assert ctrl.log[-1] == ("cmd", "gB")                                      # restored by the cleanup behavior


def test_a_lost_tilt_sensor_stops_the_walk():
    ctrl, arbiter, policy, drive, tilt = build({"maxMissedReads": 4})
    real, n = policy.tick, {"i": 0}

    def tick():
        n["i"] += 1
        if n["i"] == 3:
            tilt.value = None
        return real()

    policy.tick = tick
    drive.start()
    assert finished(drive, arbiter)
    assert "no tilt reading" in drive.last_stop["reason"]


def test_failed_joint_moves_stop_the_walk():
    ctrl, arbiter, policy, drive, tilt = build({"maxFailedMoves": 2})
    ctrl.fail_moves = True
    drive.start()
    assert finished(drive, arbiter)
    assert "completion echo" in drive.last_stop["reason"]
    assert len(moves(ctrl)) == 2


def test_a_preemption_restores_the_gyro_through_the_arbiter():
    ctrl, arbiter, policy, drive, tilt = build()
    drive.start()
    assert wait_for(lambda: len(moves(ctrl)) >= 3)
    arbiter.submit_generator("safety_probe", lambda: iter([{"command": "krest", "settleS": 0}]),
                             source="safety", priority=1)
    assert finished(drive, arbiter)
    assert drive.last_stop["status"] == "interrupted"
    assert ctrl.log.count(("cmd", "gB")) == 1 and drive.status()["gyroBalanceOff"] is False


def test_refusals_send_nothing():
    ctrl, arbiter, policy, drive, tilt = build(blocked=lambda: "autonomous loop is running")
    with pytest.raises(DriveRefused, match="autonomous"):
        drive.start()
    ctrl, arbiter, policy, drive, tilt = build()
    ctrl.get_telemetry = lambda: {"battery": 10.0}
    with pytest.raises(DriveRefused, match="battery"):
        drive.start()
    ctrl.get_telemetry = lambda: {"battery": None}
    with pytest.raises(DriveRefused, match="unavailable"):
        drive.start()
    ctrl.get_telemetry = lambda: {"battery": 80.0}
    drive.knee = {"verdict": "reversed"}
    with pytest.raises(DriveRefused, match="opposite"):
        drive.start()
    drive.knee = None
    with pytest.raises(DriveRefused, match="between 1 and 600"):
        drive.start(max_duration_s=0)
    assert ctrl.log == []


def test_without_an_exported_policy_it_refuses(tmp_path):
    ctrl, arbiter, _, _, tilt = build()
    drive = PolicyDriveService(arbiter, ctrl, PolicyService(tmp_path / "none", tilt), tilt)
    with pytest.raises(DriveRefused, match="no exported policy"):
        drive.start()


@pytest.mark.parametrize("delta,verdict", [(-3.0, "as simulated"), (3.0, "reversed"), (0.3, "inconclusive")])
def test_knee_check_reads_the_pitch_change_and_puts_everything_back(delta, verdict):
    ctrl, arbiter, policy, drive, tilt = build()

    def sensor():                                     # pitch changes while the front knees are raised
        raised = [(12, 45), (13, 45)] in moves(ctrl)
        restored = [(12, 30), (13, 30)] in moves(ctrl)
        return {"roll": 0.0, "pitch": delta if raised and not restored else 0.0, "yaw": 0.0}

    drive._read_orientation = sensor
    drive.knee_check()
    assert finished(drive, arbiter)
    assert drive.knee["verdict"] == verdict
    assert moves(ctrl) == [[(12, 45), (13, 45)], [(12, 30), (13, 30)]]
    assert ctrl.log[0] == ("cmd", "kbalance") and ctrl.log[-1] == ("cmd", "gB")


def test_the_check_refuses_while_walking():
    ctrl, arbiter, policy, drive, tilt = build()
    drive.start()
    with pytest.raises(DriveRefused, match="stop it first"):
        drive.knee_check()
    drive.stop()
    assert finished(drive, arbiter)


# ---- through the HTTP API, with the mock controller (the app's own arbiter) ---------------------

def test_api_drive_toggle_walks_through_the_arbiter_and_blocks_the_observer():
    from app.app import app, policy_drive, policy as app_policy, bittle
    app.config["TESTING"] = True
    rid = Config.ROBOT_ID
    with app.test_client() as client:
        assert client.post(f"/api/robots/{rid}/policy/drive", json={"enabled": "yes"}).status_code == 400
        resp = client.post(f"/api/robots/{rid}/policy/drive", json={"enabled": True, "maxDurationS": 30})
        assert resp.status_code == 200 and resp.get_json()["active"] is True
        try:
            assert wait_for(lambda: policy_drive.phase == "walking")
            assert wait_for(lambda: client.get(f"/api/robots/{rid}/policy").get_json()["sendsToRobot"] is True)
            # the observe-only controls are locked while she walks
            assert client.post(f"/api/robots/{rid}/policy", json={"enabled": True}).status_code == 409
            assert client.post(f"/api/robots/{rid}/policy/reset").status_code == 409
            assert client.post(f"/api/robots/{rid}/policy/knee-check").status_code == 409
            status = client.get(f"/api/robots/{rid}/policy").get_json()
            assert status["drive"]["phase"] == "walking" and status["frames"]
        finally:
            off = client.post(f"/api/robots/{rid}/policy/drive", json={"enabled": False})
        assert off.status_code == 200
        assert wait_for(lambda: not policy_drive.active)
        assert policy_drive.last_stop["reason"] == "stopped from the console"
        assert client.get(f"/api/robots/{rid}/policy").get_json()["sendsToRobot"] is False
        app_policy.reset()
