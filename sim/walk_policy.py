"""Shared loader: turn a run folder (or a built-in baseline) into a function obs -> action."""
import pickle
from pathlib import Path

import numpy as np

from walk_env import RUNS_DIR


def resolve_run(run):
    """Accepts a run name ('walk01') or a full path to a run folder."""
    path = Path(run)
    if not (path / "model.zip").exists():
        path = RUNS_DIR / run
    if not (path / "model.zip").exists():
        raise SystemExit(f"no model.zip found for run '{run}'")
    return path


def load_policy(run_dir, deterministic=True):
    """Returns (act, config_path). act(obs) applies the saved observation normalisation, then the policy."""
    from stable_baselines3 import PPO

    model = PPO.load(str(run_dir / "model.zip"), device="cpu")
    with open(run_dir / "vecnormalize.pkl", "rb") as f:
        norm = pickle.load(f)
    mean, var, eps, clip = norm.obs_rms.mean, norm.obs_rms.var, norm.epsilon, norm.clip_obs

    def act(obs):
        obs = np.clip((obs - mean) / np.sqrt(var + eps), -clip, clip)
        return model.predict(obs, deterministic=deterministic)[0]

    return act, str(run_dir / "config.toml")


def baseline_policy(name, env):
    """'stand' = hold the standing pose; 'random' = uniform random actions."""
    if name == "stand":
        return lambda obs: np.zeros(8, dtype=np.float32)
    if name == "random":
        return lambda obs: env.action_space.sample()
    raise SystemExit(f"unknown baseline '{name}'")
