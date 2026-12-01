"""The firmware's own walk (`kwkF`), played once through the arbiter."""
import time

import pytest

from app.arbiter import Arbiter
from app.behavior_store import BehaviorStore
from app.bittle_controller import MockBittleController
from app.config import Config
from app.firmware_walk import FirmwareWalkService, WalkRefused
from app.models import init_db


def setup_module(module):
    init_db()


class Recorder(MockBittleController):
    def __init__(self):
        super().__init__()
        self.log = []

    def send_command(self, command):
        self.log.append(command)
        return super().send_command(command)


def wait_for(predicate, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def build(blocked=None):
    ctrl = Recorder()
    ctrl.connect()
    store = BehaviorStore()
    store.init()
    arbiter = Arbiter(ctrl, store, sleep_fn=lambda s: None)
    return ctrl, arbiter, FirmwareWalkService(arbiter, blocked_by=blocked or (lambda: None))


def idle(svc, arbiter):
    status = arbiter.status()
    return not svc.active and status["current"] is None and not status["queued"]


def test_walk_stands_then_sends_the_default_walk_once_and_nothing_after():
    ctrl, arbiter, svc = build()
    assert svc.start()["active"] is True
    assert wait_for(lambda: idle(svc, arbiter))
    # stand, then the default walk exactly once and NOTHING after it: kwkF returns early on the real dog while the
    # gait carries on, so a stand-up sent behind it cut the walk off at its first frame (2026-12-01)
    assert ctrl.log == ["kbalance", "kwkF"]
    assert ctrl.quiet_until > 0      # the navigator's ranger polling is held off while the gait plays
    assert svc.last_stop["reason"] == "finished"
    assert svc.status()["phase"] == "idle"


def test_an_interrupted_or_failed_walk_is_still_stood_up():
    ctrl, arbiter, svc = build()
    svc.phase = "walking"
    svc._ended("interrupted", "a higher-priority behavior took over")
    assert wait_for(lambda: idle(svc, arbiter))
    assert ctrl.log == ["kbalance"]
    assert svc.last_stop["reason"].startswith("interrupted")


def test_another_walk_owning_her_refuses_the_start():
    ctrl, arbiter, svc = build(blocked=lambda: "the walking policy is driving; stop it first")
    with pytest.raises(WalkRefused, match="walking policy"):
        svc.start()
    assert ctrl.log == [] and not svc.active


def test_a_second_start_while_walking_is_refused():
    ctrl, arbiter, svc = build()
    svc.phase = "walking"
    with pytest.raises(WalkRefused, match="already running"):
        svc.start()
    svc.phase = "idle"


def test_api_toggle_validates_walks_and_blocks_the_policy_meanwhile():
    from app.app import app, firmware_walk, policy_drive
    app.config["TESTING"] = True
    rid = Config.ROBOT_ID
    with app.test_client() as client:
        assert client.post(f"/api/robots/{rid}/firmware-walk", json={"enabled": "yes"}).status_code == 400
        assert client.post(f"/api/robots/{rid}/firmware-walk", json={"enabled": False}).status_code == 409   # cannot be stopped

        firmware_walk.phase = "walking"                      # pretend it is mid-walk: the policy must refuse
        try:
            refused = client.post(f"/api/robots/{rid}/policy/drive", json={"enabled": True})
            assert refused.status_code == 409 and "firmware walk" in refused.get_json()["message"]
            assert client.get(f"/api/robots/{rid}/firmware-walk").get_json()["active"] is True
        finally:
            firmware_walk.phase = "idle"

        ok = client.post(f"/api/robots/{rid}/firmware-walk", json={"enabled": True})
        assert ok.status_code == 200
        assert wait_for(lambda: not firmware_walk.active and not policy_drive.active)
        assert client.get(f"/api/robots/{rid}/firmware-walk").get_json()["lastStop"]["reason"] == "finished"
