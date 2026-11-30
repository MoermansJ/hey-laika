"""Train a walking policy with PPO. Runs unattended (no prompts).

    conda-env\\python.exe walk_train.py --name walk01
    conda-env\\python.exe walk_train.py --name walk01b --resume runs/walk01 --steps 500000

Everything lands in runs/<name>/:
    model.zip          the policy
    vecnormalize.pkl   observation/reward normalisation stats (needed to run the policy)
    config.toml        the exact walk_config.toml used
    progress.csv       one row per PPO update, incl. every reward term (reward_terms/*)
    tb/                the same numbers for tensorboard
"""
import argparse
import os
import shutil
import time
from collections import deque
from pathlib import Path

import numpy as np
import torch
from stable_baselines3 import PPO
from stable_baselines3.common.callbacks import BaseCallback
from stable_baselines3.common.logger import configure
from stable_baselines3.common.monitor import Monitor
from stable_baselines3.common.vec_env import SubprocVecEnv, VecNormalize

from walk_env import DEFAULT_CONFIG, RUNS_DIR, BittleWalkEnv, load_config


class RewardTermLogger(BaseCallback):
    """Logs the mean of each reward term (and a few gait stats) over the last 100 episodes."""

    def __init__(self, window=100):
        super().__init__()
        self.terms = {}
        self.stats = {}
        self.window = window

    def _on_step(self):
        for info in self.locals["infos"]:
            if "episode_terms" in info:
                for k, v in info["episode_terms"].items():
                    self.terms.setdefault(k, deque(maxlen=self.window)).append(v)
                for k, v in info["episode_stats"].items():
                    self.stats.setdefault(k, deque(maxlen=self.window)).append(v)
        return True

    def _on_rollout_end(self):
        for k, buf in self.terms.items():
            self.logger.record(f"reward_terms/{k}", float(np.mean(buf)))
        for k, buf in self.stats.items():
            self.logger.record(f"walk/{k}", float(np.mean(buf)))


class SnapshotSaver(BaseCallback):
    """Saves model.zip + vecnormalize.pkl into the run folder every `every` steps while training,
    so walk_watch.py can show the policy as it improves. The final save at the end replaces the last
    snapshot; snapshot_steps.txt (how far training had got) is removed then."""

    def __init__(self, run_dir, every=40000):
        super().__init__()
        self.run_dir, self.every, self.last = run_dir, every, 0

    def _on_step(self):
        return True

    def _on_rollout_end(self):
        if self.num_timesteps - self.last < self.every:
            return
        self.last = self.num_timesteps
        # write beside the real files, then swap in, so a viewer never reads a half-written file
        try:
            self.model.save(str(self.run_dir / "tmp_model.zip"))
            self.training_env.save(str(self.run_dir / "tmp_vecnormalize.pkl"))
            os.replace(self.run_dir / "tmp_vecnormalize.pkl", self.run_dir / "vecnormalize.pkl")
            os.replace(self.run_dir / "tmp_model.zip", self.run_dir / "model.zip")
            (self.run_dir / "snapshot_steps.txt").write_text(str(self.num_timesteps))
        except OSError as err:
            # On Windows the swap fails while a viewer has the file open. Skip this snapshot;
            # the next one, or the final save, replaces it. Training must not die for this.
            print(f"snapshot at {self.num_timesteps} steps skipped: {err}", flush=True)


def make_env(config_path, seed):
    def _init():
        env = BittleWalkEnv(config_path)
        env.reset(seed=seed)
        return Monitor(env)
    return _init


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True, help="run name; output goes to runs/<name>/")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--steps", type=int, default=None, help="override ppo.total_steps")
    ap.add_argument("--resume", default=None, help="run folder to continue training from")
    args = ap.parse_args()

    cfg = load_config(args.config)
    ppo = cfg["ppo"]
    total_steps = args.steps or ppo["total_steps"]

    run_dir = RUNS_DIR / args.name
    if (run_dir / "model.zip").exists() and not (run_dir / "snapshot_steps.txt").exists():
        raise SystemExit(f"{run_dir} already holds a trained model - pick another --name")
    if (run_dir / "snapshot_steps.txt").exists():
        raise SystemExit(f"{run_dir} holds an interrupted run's snapshots - pick another --name or delete it")
    run_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(args.config, run_dir / "config.toml")
    config_path = str(run_dir / "config.toml")

    torch.set_num_threads(2)
    venv = SubprocVecEnv([make_env(config_path, ppo["seed"] + i) for i in range(ppo["n_envs"])])
    if args.resume:
        resume = Path(args.resume)
        venv = VecNormalize.load(str(resume / "vecnormalize.pkl"), venv)
        venv.training = True
        model = PPO.load(str(resume / "model.zip"), env=venv, device="cpu")
    else:
        venv = VecNormalize(venv, norm_obs=True, norm_reward=True, clip_obs=10.0, gamma=ppo["gamma"])
        model = PPO(
            "MlpPolicy", venv, device="cpu", seed=ppo["seed"], verbose=0,
            n_steps=ppo["n_steps"], batch_size=ppo["batch_size"], n_epochs=ppo["n_epochs"],
            learning_rate=ppo["learning_rate"], gamma=ppo["gamma"], gae_lambda=ppo["gae_lambda"],
            clip_range=ppo["clip_range"], ent_coef=ppo["ent_coef"],
            policy_kwargs={"net_arch": list(ppo["net_arch"]), "log_std_init": ppo["log_std_init"]},
        )
    model.set_logger(configure(str(run_dir), ["csv", "tensorboard"]))

    print(f"training {args.name}: {total_steps} steps on {ppo['n_envs']} envs -> {run_dir}", flush=True)
    t0 = time.time()
    model.learn(total_timesteps=total_steps, callback=[RewardTermLogger(), SnapshotSaver(run_dir)],
                reset_num_timesteps=not args.resume)
    model.save(str(run_dir / "model.zip"))
    venv.save(str(run_dir / "vecnormalize.pkl"))
    (run_dir / "snapshot_steps.txt").unlink(missing_ok=True)
    venv.close()
    dt = time.time() - t0
    print(f"done: {model.num_timesteps} steps in {dt:.0f}s ({model.num_timesteps / dt:.0f} steps/s)", flush=True)


if __name__ == "__main__":
    main()
