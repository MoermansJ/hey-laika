"""The installed walking policies: listing them, swapping the loaded one, and the two HTTP routes for it."""
import json
import time
from pathlib import Path

import pytest

from app.config import Config
from app.policy import PolicyService, PolicyUnavailable, list_models

MODELS = Path(Config.WALK_POLICY_DIR).parent
DEFAULT_RUN = json.loads((Path(Config.WALK_POLICY_DIR) / "policy.json").read_text(encoding="utf-8"))["run"]


def wait_for(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_list_models_finds_the_default_and_the_other_exports():
    models = list_models(MODELS)
    ids = [m["id"] for m in models]
    assert DEFAULT_RUN in ids and len(ids) >= 2
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)                                        # one entry per training run
    assert all(m["dir"].startswith("walk_policy") and m["label"] for m in models)


def test_list_models_skips_folders_without_a_usable_export(tmp_path):
    (tmp_path / "walk_policy_empty").mkdir()
    (tmp_path / "walk_policy_broken").mkdir()
    (tmp_path / "walk_policy_broken" / "policy.npz").write_bytes(b"x")
    (tmp_path / "walk_policy_broken" / "policy.json").write_text("{not json", encoding="utf-8")
    assert list_models(tmp_path) == []


def test_load_model_swaps_the_policy_and_keeps_the_old_one_on_failure(tmp_path):
    svc = PolicyService(Config.WALK_POLICY_DIR, lambda: None)
    other = next(m for m in list_models(MODELS) if m["id"] != DEFAULT_RUN)
    svc.load_model(MODELS / other["dir"])
    assert svc.policy.meta["run"] == other["id"]
    assert svc.status()["run"] == other["id"]
    with pytest.raises(PolicyUnavailable):
        svc.load_model(tmp_path)                                            # nothing exported there
    assert svc.policy.meta["run"] == other["id"]


def test_api_models_list_and_select_and_refuse_while_walking():
    from app.app import app, policy as app_policy, policy_drive
    app.config["TESTING"] = True
    rid = Config.ROBOT_ID
    other = next(m for m in list_models(MODELS) if m["id"] != DEFAULT_RUN)
    with app.test_client() as client:
        listing = client.get(f"/api/robots/{rid}/policy/models").get_json()
        assert listing["active"] == DEFAULT_RUN
        assert {m["id"] for m in listing["models"]} >= {DEFAULT_RUN, other["id"]}

        assert client.post(f"/api/robots/{rid}/policy/model", json={"id": "walk999"}).status_code == 404
        assert client.post(f"/api/robots/{rid}/policy/model", json={}).status_code == 404

        try:
            picked = client.post(f"/api/robots/{rid}/policy/model", json={"id": other["id"]})
            assert picked.status_code == 200 and picked.get_json()["active"] == other["id"]
            assert client.get(f"/api/robots/{rid}/policy").get_json()["run"] == other["id"]

            # not while she walks
            assert client.post(f"/api/robots/{rid}/policy/drive", json={"enabled": True, "maxDurationS": 30}).status_code == 200
            try:
                assert wait_for(lambda: policy_drive.phase == "walking")
                blocked = client.post(f"/api/robots/{rid}/policy/model", json={"id": DEFAULT_RUN})
                assert blocked.status_code == 409 and blocked.get_json()["error"] == "driving"
            finally:
                client.post(f"/api/robots/{rid}/policy/drive", json={"enabled": False})
            assert wait_for(lambda: not policy_drive.active)
        finally:
            client.post(f"/api/robots/{rid}/policy/model", json={"id": DEFAULT_RUN})     # leave the app as found
            app_policy.reset()
        assert client.get(f"/api/robots/{rid}/policy/models").get_json()["active"] == DEFAULT_RUN
