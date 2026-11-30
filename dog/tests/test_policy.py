"""Walking policy service: the observation it builds, the command limits it applies, and above all
that it never moves the robot. Uses the exported policy checked in under models/walk_policy (walk14 since 2026-11-29)."""
import math
import re
import time
from pathlib import Path

import numpy as np
import pytest

from app.app import app, bittle, policy as app_policy
from app.config import Config
from app.policy import PolicyService, PolicyUnavailable, WalkPolicy

MODEL_DIR = Path(Config.WALK_POLICY_DIR)
RID = Config.ROBOT_ID


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def make(reads=None, clock=None):
    """A service whose sensor yields the given orientations in turn (None = a read that fails)."""
    reads = list(reads or [])
    return PolicyService(MODEL_DIR, lambda: reads.pop(0) if reads else None, clock=clock or Clock(),
                         wall=lambda: 0.0)


def manual(svc, roll=0.0, pitch=0.0, yaw=0.0):
    svc.configure(source="manual", manual={"rollDeg": roll, "pitchDeg": pitch, "yawDeg": yaw})


def test_exported_policy_matches_the_reference_answer():
    # computed when walk17 was exported (walk16 and walk14 earlier on 2026-11-30, walk11 before 2026-11-29); guards the weights, the normalisation and the arithmetic
    obs = [0.104, 0.246, 0.099, -0.391, 0.272, 0.134, -0.161, 0.174, 0.109, 0.088, 0.009, 0.164, -0.221, -0.049,
           -0.145, 0.18, 0.012, -0.088, -0.235, -0.077, 0.002, -0.083, 0.388, 0.302, -0.813, -0.567, -0.052,
           -0.127, 0.064, 0.065, 0.635, -0.334]
    want = [0.270887, 0.454838, -0.264561, -0.49953, 0.201536, 0.533087, -0.593711, -0.161296]
    got = WalkPolicy(MODEL_DIR).act(np.array(obs))
    assert np.allclose(got, want, atol=1e-5)


def test_output_is_always_inside_the_action_range():
    p = WalkPolicy(MODEL_DIR)
    rng = np.random.default_rng(0)
    for _ in range(50):
        act = p.act(rng.normal(0, 50.0, len(p.inputs)))
        assert act.shape == (8,) and np.all(np.abs(act) <= 1.0)


def test_input_layout_names_all_32_numbers():
    inputs = WalkPolicy(MODEL_DIR).inputs
    assert len(inputs) == 32
    assert inputs[:5] == ["roll", "pitch", "roll_rate", "pitch_rate", "yaw_rate"]
    assert inputs[5] == "prev1_LB_shoulder" and inputs[29:] == ["clock_sin", "clock_cos", "heading_error"]


def test_first_tick_has_no_rates_no_history_and_zero_heading_error():
    svc = make()
    manual(svc, roll=0.0, pitch=0.0, yaw=123.0)
    frame = svc.tick()
    inp = frame["inputs"]
    assert inp["roll_rate"] == inp["pitch_rate"] == inp["yaw_rate"] == 0.0
    assert inp["heading_error"] == 0.0                       # the goal is the yaw it started at
    assert all(inp[k] == 0.0 for k in inp if k.startswith("prev"))
    assert (inp["clock_sin"], inp["clock_cos"]) == (0.0, 1.0)
    assert frame["sentToRobot"] is False and frame["source"] == "manual"


def test_pitch_keeps_its_sign_and_roll_is_flipped_into_the_simulations_convention():
    svc = make()
    manual(svc, roll=-10.0, pitch=5.0)        # right side down, nose down, as the sensor reports them
    inp = svc.tick()["inputs"]
    assert inp["pitch"] == pytest.approx(math.radians(5.0), abs=1e-5)
    assert inp["roll"] == pytest.approx(math.radians(10.0), abs=1e-5)


def test_rates_are_the_change_between_reads_over_the_time_between_them():
    clock = Clock()
    svc = make(clock=clock)
    manual(svc, pitch=0.0, yaw=0.0)
    svc.tick()
    clock.now += 0.2
    manual(svc, pitch=6.0, yaw=-30.0)
    inp = svc.tick()["inputs"]
    assert inp["pitch_rate"] == pytest.approx(math.radians(6.0) / 0.2, abs=1e-3)
    assert inp["yaw_rate"] == pytest.approx(math.radians(-30.0) / 0.2, abs=1e-3)
    assert inp["heading_error"] == pytest.approx(math.radians(-30.0), abs=1e-4)


def test_yaw_is_unwrapped_by_the_sensor_so_a_full_turn_is_no_heading_error():
    clock = Clock()
    svc = make(clock=clock)
    manual(svc, yaw=-160.9)
    svc.tick()
    clock.now += 0.1
    manual(svc, yaw=-160.9 - 360.0)
    inp = svc.tick()["inputs"]
    assert abs(inp["heading_error"]) < 1e-4 and abs(inp["yaw_rate"]) < 1e-3


def test_the_last_three_actions_come_back_newest_first_and_the_clock_advances():
    clock = Clock()
    svc = make(clock=clock)
    manual(svc)
    frames = []
    for _ in range(4):
        frames.append(svc.tick())
        clock.now += 0.1
    n = len(WalkPolicy(MODEL_DIR).inputs)
    obs = frames[3]["obs"]
    assert obs[5:13] == pytest.approx(frames[2]["actionSent"], abs=1e-4)
    assert obs[13:21] == pytest.approx(frames[1]["actionSent"], abs=1e-4)
    assert obs[21:29] == pytest.approx(frames[0]["actionSent"], abs=1e-4)
    assert len(obs) == n
    assert frames[3]["phase"] == pytest.approx(0.4, abs=1e-6)   # 4 ticks of 0.1 s on a 1 s cycle


def test_targets_move_at_most_the_step_limit_and_in_whole_degrees(monkeypatch):
    clock = Clock()
    svc = make(clock=clock)
    manual(svc)
    meta = svc.policy.meta
    monkeypatch.setattr(svc.policy, "act", lambda obs: np.full(8, 1.0))     # always ask for the maximum
    nominal = meta["pose"]["nominalShoulderDeg"]
    assert meta["pose"]["nominalKneeDeg"] == nominal                         # the test below assumes 30/30
    step, reach = meta["maxTargetStepDeg"], nominal + meta["pose"]["actionScaleDeg"]     # action 1.0 = 65 deg
    first = svc.tick()
    assert set(first["legTargetDeg"].values()) == {nominal + step}          # 65 wanted, only the step limit allowed
    assert all(first["stepLimited"])
    clock.now += 0.1
    second = svc.tick()
    assert set(second["legTargetDeg"].values()) == {min(reach, nominal + 2 * step)}
    assert all(isinstance(v, int) for v in second["legTargetDeg"].values())
    for _ in range(5):
        clock.now += 0.1
        frame = svc.tick()
    assert set(frame["legTargetDeg"].values()) == {reach}                    # arrived, and no longer limited
    assert not any(frame["stepLimited"])


def test_a_missed_read_keeps_the_old_angles_and_rates_and_is_counted():
    clock = Clock()
    svc = make(reads=[{"roll": 0.0, "pitch": 2.0, "yaw": 5.0}, None,
                      {"roll": 0.0, "pitch": 4.0, "yaw": 5.0}], clock=clock)
    svc.configure(source="live")
    first = svc.tick()
    clock.now += 0.1
    missed = svc.tick()
    clock.now += 0.1
    third = svc.tick()
    assert missed["read"] is False and svc.status()["missedReads"] == 1
    assert missed["inputs"]["pitch"] == first["inputs"]["pitch"]
    # the rate after the miss spans both periods, as in the simulation
    assert third["inputs"]["pitch_rate"] == pytest.approx(math.radians(2.0) / 0.2, abs=1e-3)


def test_no_reading_yet_gives_an_empty_frame_not_an_error():
    svc = make(reads=[None])
    svc.configure(source="live")
    frame = svc.tick()
    assert frame["read"] is False and frame["inputs"] is None and frame["action"] is None


def test_reset_starts_a_fresh_episode():
    clock = Clock()
    svc = make(clock=clock)
    manual(svc, yaw=50.0)
    svc.tick()
    clock.now += 0.1
    svc.tick()
    svc.reset()
    assert svc.frames() == []
    manual(svc, yaw=90.0)
    inp = svc.tick()["inputs"]
    assert inp["heading_error"] == 0.0 and inp["yaw_rate"] == 0.0 and inp["prev1_LB_shoulder"] == 0.0


def test_manual_input_is_validated():
    svc = make()
    with pytest.raises(ValueError):
        svc.configure(manual={"rollDeg": 120})
    with pytest.raises(ValueError):
        svc.configure(manual={"bogus": 1})
    with pytest.raises(ValueError):
        svc.configure(source="telepathy")


def test_without_an_exported_policy_it_says_so_and_refuses_to_start(tmp_path):
    svc = PolicyService(tmp_path, lambda: None)
    status = svc.status()
    assert status["available"] is False and "walk_export" in status["unavailable"]
    with pytest.raises(PolicyUnavailable):
        svc.configure(enabled=True)


def test_the_loop_runs_while_enabled_and_stops_when_disabled():
    svc = PolicyService(MODEL_DIR, lambda: {"roll": 0.0, "pitch": 0.0, "yaw": 0.0})
    svc.configure(enabled=True)
    deadline = time.time() + 3
    while svc.status()["ticks"] < 3 and time.time() < deadline:
        time.sleep(0.02)
    svc.configure(enabled=False)
    time.sleep(0.3)
    settled = svc.status()["lastSeq"]
    assert settled >= 3
    time.sleep(0.3)
    assert svc.status()["lastSeq"] == settled


def test_the_module_has_no_way_to_reach_the_robot():
    source = (Path(__file__).resolve().parent.parent / "app" / "policy.py").read_text(encoding="utf-8")
    code = re.sub(r'"""[\s\S]*?"""', "", source)
    imports = re.findall(r"^\s*(?:from|import)\s+(\S+)", code, flags=re.M)
    assert not [m for m in imports if m.startswith("app")], imports
    for forbidden in ("arbiter", "controller", "send_command", "submit("):
        assert forbidden not in code, forbidden


# ---- through the HTTP API, with the mock controller -------------------------------------------

@pytest.fixture
def client():
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c
    app_policy.configure(enabled=False)
    app_policy.reset()


def test_api_toggle_streams_frames_and_sends_nothing_to_the_robot(client):
    sent_before = bittle.get_status()["commands_sent"]
    log_before = len(getattr(bittle, "command_log", []))
    resp = client.post(f"/api/robots/{RID}/policy", json={"enabled": True, "source": "manual",
                                                            "manual": {"pitchDeg": 4.0}})
    assert resp.status_code == 200 and resp.get_json()["enabled"] is True
    data = {}
    deadline = time.time() + 4
    while time.time() < deadline and len(data.get("frames", [])) < 3:
        time.sleep(0.05)
        data = client.get(f"/api/robots/{RID}/policy?since=0").get_json()
    assert len(data["frames"]) >= 3
    frame = data["frames"][-1]
    assert frame["sentToRobot"] is False and data["sendsToRobot"] is False
    assert len(frame["obs"]) == 32 and len(frame["action"]) == 8 and set(frame["legTargetDeg"]) == set(data["joints"])
    newer = client.get(f"/api/robots/{RID}/policy?since={frame['seq']}").get_json()
    assert all(f["seq"] > frame["seq"] for f in newer["frames"])
    off = client.post(f"/api/robots/{RID}/policy", json={"enabled": False}).get_json()
    assert off["enabled"] is False
    assert bittle.get_status()["commands_sent"] == sent_before
    assert len(getattr(bittle, "command_log", [])) == log_before


def test_api_rejects_bad_input_and_unknown_robot(client):
    assert client.post(f"/api/robots/{RID}/policy", json={"source": "psychic"}).status_code == 400
    assert client.post(f"/api/robots/{RID}/policy", json={"manual": {"pitchDeg": 999}}).status_code == 400
    assert client.get("/api/robots/nobody/policy").status_code == 404
    assert client.get(f"/api/robots/{RID}/policy?limit=0").status_code == 400


def test_api_reset_clears_the_frames(client):
    client.post(f"/api/robots/{RID}/policy", json={"source": "manual"})
    app_policy.tick()
    assert client.get(f"/api/robots/{RID}/policy").get_json()["frames"]
    assert client.post(f"/api/robots/{RID}/policy/reset").get_json()["lastSeq"] >= 1
    assert client.get(f"/api/robots/{RID}/policy").get_json()["frames"] == []
