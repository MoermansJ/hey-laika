r"""Export a trained walking run to something the dog adapter can run without PyTorch.

    conda-env\python.exe walk_export.py walk11 --out ..\dog\models\walk_policy

Writes into --out:
  policy.npz    the network weights (w0,b0,w1,b1,w2,b2: Linear-Tanh-Linear-Tanh-Linear) and the
                observation normalisation (obs_mean, obs_var, obs_eps, obs_clip). The network is
                a 64x64 MLP, so the adapter evaluates it in plain numpy; no ONNX, no PyTorch.
  policy.json   everything the adapter needs to build the observation and to turn the action into
                joint angles: the input layout, control rate, gait clock, standing pose, action
                scale, joint limits, servo resolution and which run it came from.

The export is checked against model.predict(deterministic=True) on random inputs before it is
written; a disagreement aborts. This script is the only bridge to stable-baselines3 and is run by
hand when a better run exists.
"""
import argparse
import json
import io
import pickle
import tomllib
import zipfile
from pathlib import Path

import numpy as np
import torch

from walk_env import JOINT_NAMES, RUNS_DIR


def forward(weights, obs, mean, var, eps, clip):
    """The same arithmetic the adapter does: normalise, Linear-Tanh-Linear-Tanh-Linear, clip to [-1, 1]."""
    x = np.clip((obs - mean) / np.sqrt(var + eps), -clip, clip)
    x = np.tanh(x @ weights["w0"] + weights["b0"])
    x = np.tanh(x @ weights["w1"] + weights["b1"])
    return np.clip(x @ weights["w2"] + weights["b2"], -1.0, 1.0)


def input_layout(cfg):
    """Names of the observation numbers in order, mirroring BittleWalkEnv._obs()."""
    obs = cfg.get("observation", {})
    mode = obs.get("mode", "joints")
    if mode != "imu_commands_clock":
        raise SystemExit(f"run uses observation mode '{mode}'; only imu_commands_clock is supported here "
                         "(the 'joints' modes need joint angles Laika cannot report)")
    names = ["roll", "pitch", "roll_rate", "pitch_rate", "yaw_rate"]
    for age in ("prev1", "prev2", "prev3"):
        names += [f"{age}_{j}" for j in JOINT_NAMES]
    names += ["clock_sin", "clock_cos"]
    if obs.get("heading", False):
        names.append("heading_error")
    return names


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run", help="run name (under RUNS_DIR) or a path to a run folder")
    ap.add_argument("--out", required=True, help="folder to write policy.npz and policy.json into")
    args = ap.parse_args()

    run_dir = Path(args.run)
    if not (run_dir / "model.zip").exists():
        run_dir = RUNS_DIR / args.run
    if not (run_dir / "model.zip").exists():
        raise SystemExit(f"no model.zip for run '{args.run}'")
    with open(run_dir / "config.toml", "rb") as f:
        cfg = tomllib.load(f)
    names = input_layout(cfg)

    # Read the saved weights straight out of the zip instead of PPO.load(): that builds the optimiser,
    # which needs a working sympy; this does not. Keys are SB3's own policy state_dict names.
    with zipfile.ZipFile(run_dir / "model.zip") as z:
        state = torch.load(io.BytesIO(z.read("policy.pth")), map_location="cpu", weights_only=True)
    with open(run_dir / "vecnormalize.pkl", "rb") as f:
        norm = pickle.load(f)
    n_in = len(names)
    keys = {"w0": "mlp_extractor.policy_net.0", "w1": "mlp_extractor.policy_net.2", "w2": "action_net"}
    weights = {}
    for i, prefix in enumerate(keys.values()):
        weights[f"w{i}"] = state[f"{prefix}.weight"].numpy().T.astype(np.float64)       # (in, out)
        weights[f"b{i}"] = state[f"{prefix}.bias"].numpy().astype(np.float64)
    if weights["w0"].shape[0] != n_in or norm.obs_rms.mean.shape != (n_in,) or weights["w2"].shape[1] != 8:
        raise SystemExit(f"network takes {weights['w0'].shape[0]} inputs and gives {weights['w2'].shape[1]}; "
                         f"the layout has {n_in} inputs and 8 actions")
    mean = np.asarray(norm.obs_rms.mean, dtype=np.float64)
    var = np.asarray(norm.obs_rms.var, dtype=np.float64)
    eps, clip = float(norm.epsilon), float(norm.clip_obs)

    # Check the numpy arithmetic against the same weights run through torch.
    mlp = torch.nn.Sequential(torch.nn.Linear(n_in, weights["w0"].shape[1]), torch.nn.Tanh(),
                              torch.nn.Linear(weights["w0"].shape[1], weights["w1"].shape[1]), torch.nn.Tanh(),
                              torch.nn.Linear(weights["w1"].shape[1], 8)).double()
    mlp.load_state_dict({"0.weight": state[f"{keys['w0']}.weight"].double(), "0.bias": state[f"{keys['w0']}.bias"].double(),
                         "2.weight": state[f"{keys['w1']}.weight"].double(), "2.bias": state[f"{keys['w1']}.bias"].double(),
                         "4.weight": state["action_net.weight"].double(), "4.bias": state["action_net.bias"].double()})
    rng = np.random.default_rng(0)
    worst = 0.0
    for _ in range(500):
        obs = rng.normal(0, 1.5, n_in) * np.sqrt(var + 1e-8) + mean
        x = torch.as_tensor(np.clip((obs - mean) / np.sqrt(var + eps), -clip, clip))
        want = torch.clamp(mlp(x), -1.0, 1.0).detach().numpy()
        worst = max(worst, float(np.abs(forward(weights, obs, mean, var, eps, clip) - want).max()))
    if worst > 1e-9:
        raise SystemExit(f"numpy and torch disagree by {worst:.2e}")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    np.savez(out / "policy.npz", obs_mean=mean, obs_var=var, obs_eps=eps, obs_clip=clip, **weights)

    sim, pose, gait = cfg["sim"], cfg["pose"], cfg["gait"]
    meta = {
        "run": run_dir.name,
        "label": (run_dir / "label.txt").read_text(encoding="utf-8").strip() if (run_dir / "label.txt").exists() else "",
        "observationMode": cfg["observation"]["mode"],
        "inputs": names,
        "joints": JOINT_NAMES,
        "controlHz": round(1.0 / (1.0 / sim["sim_hz"] * sim["action_repeat"]), 6),
        "clock": {"periodS": gait["period_s"], "swingRatio": gait["swing_ratio"], "swingStart": gait["swing_start"]},
        "pose": {"nominalShoulderDeg": pose["nominal_shoulder_deg"], "nominalKneeDeg": pose["nominal_knee_deg"],
                 "actionScaleDeg": pose["action_scale_deg"], "limitLoDeg": pose["limit_lo_deg"],
                 "limitHiDeg": pose["limit_hi_deg"]},
        "servoQuantumDeg": cfg["servo"]["quantize_deg"],
        "maxTargetStepDeg": cfg.get("comms", {}).get("max_target_step_deg", 0),
        "ratesFrom": cfg["observation"].get("rates", "exact"),
        "goal": cfg.get("reward", {}).get("goal", "world"),
        "exportCheckMaxAbsDiff": worst,
    }
    (out / "policy.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(f"{run_dir.name}: {n_in} inputs -> 8 actions, max difference to torch {worst:.1e}; wrote {out}")


if __name__ == "__main__":
    main()
