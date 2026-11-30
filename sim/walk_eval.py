"""Headless evaluation: what does the dog actually do? No window needed.

    conda-env\\python.exe walk_eval.py walk01
    conda-env\\python.exe walk_eval.py --baseline stand

Runs the policy for several episodes and prints distance, speed, falls, drift,
each reward term, which parts of the dog touch the floor, and how the feet
step. Also saves a strip of side-view frames (one every 0.5 s) of the first
episode to runs/<name>/eval_strip.png so the motion can be looked at.

Straightness (2026-11-18): the heading error (true nose direction minus the line the dog was asked
to follow) is recorded at every command. The summary gives its average size in each second of the
episode and its worst size after the first 3 s, so a dog that veers and stays off (or veers and
comes back) shows up, which an end-of-episode number or a left/right average can hide. Every
episode's trace is saved to eval_heading.json. --out DIR writes all results there instead of into
the run folder.
"""
import argparse
import json
from pathlib import Path

import numpy as np
from PIL import Image

from walk_env import FOOT_LINKS, REWARD_TERMS, RUNS_DIR, UPPER_LEG_LINKS, BittleWalkEnv
from walk_policy import baseline_policy, load_policy, resolve_run

HEADING_BINS = 10           # one bin per second of a 10 s episode; the last also holds any stall overrun


def _straightness(env):
    """(sim time s, heading error rad, cross-track m) right now, measured the way the reward does:
    true yaw against the goal direction of this episode, sideways distance from the goal line."""
    ep = env._ep
    pos, orn = env.p.getBasePositionAndOrientation(env.robot)
    err = env.p.getEulerFromQuaternion(orn)[2] - ep["goal_yaw"]
    off = np.array(pos[:2]) - ep["start"][:2]
    cross = off[0] * ep["goal_dir"][1] - off[1] * ep["goal_dir"][0]
    return ep["substeps"] * env.sim_dt, float(np.arctan2(np.sin(err), np.cos(err))), float(cross)


def run_episode(env, act, seed, grab_frames=False):
    obs, _ = env.reset(seed=seed)
    foot_ids = list(FOOT_LINKS)
    contacts, actions, frames, heights, vxs = [], [], [], [], []
    trace = [_straightness(env)]
    upper_touch = body_touch = 0
    done, step = False, 0
    frame_every = max(1, int(round(0.5 / env.ctrl_dt)))
    while not done:
        if grab_frames and step % frame_every == 0:
            frames.append(env.frame())
        action = act(obs)
        obs, _, terminated, truncated, info = env.step(action)
        touching = env.contact_links()
        contacts.append([f in touching for f in foot_ids])
        upper_touch += bool(touching & set(UPPER_LEG_LINKS))
        body_touch += bool(touching - set(FOOT_LINKS) - set(UPPER_LEG_LINKS))
        actions.append(np.clip(action, -1, 1))
        heights.append(env.p.getBasePositionAndOrientation(env.robot)[0][2])
        vxs.append(info["vx"])
        trace.append(_straightness(env))
        done = terminated or truncated
        step += 1

    contacts, actions = np.array(contacts), np.array(actions)
    n = len(contacts)
    # a "step" of a foot = it lands (contact goes off -> on)
    touchdowns = (~contacts[:-1] & contacts[1:]).sum(axis=0) if n > 1 else np.zeros(4)
    secs = n * env.ctrl_dt
    tr = np.array(trace)
    t, err = tr[:, 0], np.abs(tr[:, 1])
    bins = np.minimum(t.astype(int), HEADING_BINS - 1)
    by_s = np.array([err[bins == b].mean() if np.any(bins == b) else np.nan for b in range(HEADING_BINS)])
    out = {
        # true yaw change from start to end, as a size (left and right turns must not cancel)
        "yaw_change_abs": abs(info["episode_stats"]["yaw_change"]),
        # average size of the heading error in each second of the episode (rad)
        "heading_err_by_s": by_s,
        # worst heading error once the dog has had 3 s to correct its start offset (rad)
        "heading_err_max_after3s": float(err[t >= 3.0].max()) if np.any(t >= 3.0) else np.nan,
        "cross_max_abs": float(np.abs(tr[:, 2]).max()),
        **info["episode_stats"],
        **{f"term_{k}": v for k, v in info["episode_terms"].items()},
        "reward": float(sum(info["episode_terms"].values())),
        "duty": contacts.mean(axis=0),                       # fraction of time each foot is on the floor
        "step_hz": touchdowns / secs,                        # footfalls per second, per foot
        "feet_down_mean": float(contacts.sum(axis=1).mean()),
        "airborne_frac": float((contacts.sum(axis=1) == 0).mean()),
        "upper_leg_on_floor_frac": upper_touch / n,
        "body_on_floor_frac": body_touch / n,
        "saturated_frac": float((np.abs(actions) > 0.98).mean()),
        "action_change_rms": float(np.sqrt(np.mean(np.diff(actions, axis=0) ** 2))) if n > 1 else 0.0,
        "action_range": actions.max(axis=0) - actions.min(axis=0),
        "vx_std": float(np.std(vxs)),
        "second_half_speed": float(np.mean(vxs[n // 2:])),
    }
    return out, frames, tr


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run", nargs="?")
    ap.add_argument("--baseline", choices=["stand", "random"])
    ap.add_argument("--episodes", type=int, default=10)
    ap.add_argument("--stochastic", action="store_true", help="sample actions instead of taking the mean")
    ap.add_argument("--config", default=None,
                    help="evaluate the policy in this config's world instead of the one it trained in "
                         "(a stress test); results are saved with a _stress suffix, not over the originals")
    ap.add_argument("--out", default=None,
                    help="write eval_summary.json, eval_strip.png and eval_heading.json into this folder "
                         "instead of the run folder (keeps finished runs untouched)")
    args = ap.parse_args()
    suffix = "_stress" if args.config else ""

    if args.baseline:
        env = BittleWalkEnv()
        act = baseline_policy(args.baseline, env)
        out_dir, label = RUNS_DIR / f"_baseline_{args.baseline}", f"baseline:{args.baseline}"
        out_dir.mkdir(parents=True, exist_ok=True)
    else:
        out_dir = resolve_run(args.run)
        act, config_path = load_policy(out_dir, deterministic=not args.stochastic)
        env = BittleWalkEnv(args.config or config_path)
        label = out_dir.name + (" (stress test)" if args.config else "")
    if args.out:
        out_dir = Path(args.out)
        out_dir.mkdir(parents=True, exist_ok=True)

    results, traces = [], []
    for ep in range(args.episodes):
        res, frames, trace = run_episode(env, act, seed=5000 + ep, grab_frames=(ep == 0))
        results.append(res)
        traces.append(trace)
        if frames:
            rows = [np.concatenate(frames[i:i + 7] + [np.full_like(frames[0], 255)] * (7 - len(frames[i:i + 7])), axis=1)
                    for i in range(0, len(frames), 7)]
            Image.fromarray(np.concatenate(rows, axis=0)).save(out_dir / f"eval_strip{suffix}.png")

    def mean(key):
        return np.nanmean([r[key] for r in results], axis=0)

    feet = list(FOOT_LINKS.values())
    print(f"=== {label}: {args.episodes} episodes, stand height {env.stand_height * 100:.1f} cm, "
          f"control {1 / env.ctrl_dt:.0f} Hz ===")
    print(f"falls:            {int(sum(r['fell'] for r in results))}/{args.episodes}   "
          f"mean episode length {mean('seconds'):.1f} s")
    print(f"distance forward: {mean('distance_x'):+.3f} m  (min {min(r['distance_x'] for r in results):+.3f}, "
          f"max {max(r['distance_x'] for r in results):+.3f})")
    print(f"mean speed:       {mean('mean_speed'):+.3f} m/s   second half of episode {mean('second_half_speed'):+.3f} m/s   "
          f"speed std within episode {mean('vx_std'):.3f}")
    # yaw_change = true yaw at the end minus at the start. For a walk10-style run (goal = a fixed line, start
    # turned up to +-15 deg off it) much of this is the dog correcting its start offset, so judge "straight"
    # by the heading error lines below. (turn_abs in the logs is the END heading error, not this.)
    print(f"sideways drift:   {mean('drift_abs'):.3f} m   true yaw change start->end {np.rad2deg(mean('yaw_change_abs')):.1f} deg   "
          f"(average size; net of left and right: {mean('drift_y'):+.3f} m, {np.rad2deg(mean('yaw_change')):+.1f} deg)")
    # Heading error = nose direction minus the line the dog was asked to follow: world +x for goal = "world"
    # (walk10 onward), the start direction for goal = "nose" (walk06-walk09), so all runs compare.
    print(f"straightness:     nose off the goal line {np.rad2deg(mean('heading_err_mean_abs')):.1f} deg on average, "
          f"{np.rad2deg(mean('heading_err_final_abs')):.1f} deg at the end, worst after the first 3 s "
          f"{np.rad2deg(mean('heading_err_max_after3s')):.1f} deg   "
          f"sideways of the line {mean('cross_mean_abs'):.3f} m on average, {mean('cross_final_abs'):.3f} m at the end   "
          f"income kept by the heading gate {mean('heading_gate_mean') * 100:.0f}%")
    print("  heading error by second (average size, deg): " +
          " ".join(f"{d:.1f}" for d in np.rad2deg(mean("heading_err_by_s"))))
    print(f"torso:            bobs {mean('bob_height_std') * 1000:.1f} mm up and down (std)   "
          f"paws slide {mean('paw_slip'):.3f} m/s while on the floor (sum of 4)   "
          f"non-paw contact {mean('off_paw_frac') * 100:.0f}% of the time")
    print(f"body height:      {mean('mean_height_frac') * 100:.0f}% of standing   mean tilt {np.rad2deg(mean('mean_tilt')):.1f} deg")
    print(f"floor contact:    upper legs {mean('upper_leg_on_floor_frac') * 100:.0f}% of the time, "
          f"body {mean('body_on_floor_frac') * 100:.0f}%, all feet in the air {mean('airborne_frac') * 100:.0f}%")
    print("feet (" + ", ".join(feet) + "):")
    print("  on floor:       " + ", ".join(f"{d * 100:.0f}%" for d in mean("duty")) + f"   mean feet down {mean('feet_down_mean'):.2f}")
    print("  footfalls/s:    " + ", ".join(f"{h:.1f}" for h in mean("step_hz")))
    print(f"steps (all paws): {mean('landings_per_s'):.1f} landings/s, of which {mean('real_steps_per_s'):.1f}/s are real steps "
          f"(at least half marks); those average {mean('mean_step_length') * 100:.1f} cm forward, "
          f"{mean('mean_step_clearance') * 100:.1f} cm lift")
    print(f"actions:          saturated {mean('saturated_frac') * 100:.0f}% of values, change per step rms {mean('action_change_rms'):.3f}")
    print("  range used per joint: " + ", ".join(f"{a:.2f}" for a in mean("action_range")))
    print(f"reward/episode:   {mean('reward'):+.1f}   = " +
          "  ".join(f"{k} {mean('term_' + k):+.1f}" for k in env.active_terms()))

    summary = {k: (np.asarray(mean(k)).tolist()) for k in results[0]}
    (out_dir / f"eval_summary{suffix}.json").write_text(json.dumps(summary, indent=2))
    # every episode's straightness trace: [sim time s, heading error rad, cross-track m] per command
    (out_dir / f"eval_heading{suffix}.json").write_text(json.dumps(
        {"run": label, "columns": ["t_s", "heading_err_rad", "cross_m"],
         "episodes": [np.round(tr, 5).tolist() for tr in traces]}))
    print(f"frames: {out_dir / f'eval_strip{suffix}.png'}")
    env.close()


if __name__ == "__main__":
    main()
