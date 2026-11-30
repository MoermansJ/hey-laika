"""Chronological overview of every training run, as one standalone HTML page.

    conda-env\\python.exe runs_overview.py                 -> D:\\bittle-sim\\runs_overview.html
    conda-env\\python.exe runs_overview.py --out some.html

Reads runs/*/ (and runs/_archive/*/): config.toml (the settings the run used), progress.csv (the training log:
steps, time elapsed, reward, speed, steps per second ...), label.txt, eval_summary*.json. Nothing is written
into the run folders. Run it again after a new run to refresh the page.

What each column means, and what is NOT comparable, is written on the page itself. The short version:
ep_rew_mean is in the units of that run's own reward, so it cannot be compared between reward versions;
speed, steps per second, step length and falls can.
"""
import argparse
import csv
import datetime as dt
import json
import os
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNS = Path(os.environ.get("BITTLE_RUNS_DIR", r"D:\bittle-sim\runs"))

# Which run's policy a run continued from (labels in runs/*/label.txt). Everything else started from scratch.
PARENT = {"walk03b": "walk03", "walk08b": "walk08", "walk11": "walk10", "walk14": "walk09",
          "walk15": "walk14", "walk16": "walk15"}
# Which run's settings a run is compared against in the "what changed" list, when that is not the run before it in time.
DIFF_BASE = {"walk12": "walk10", "walk13": "walk10", "walk14": "walk12"}

# Eras, in order: (first run, title, one line). A run belongs to the last era that starts at or before it.
ERAS = [
    ("walk01", "Idealised sim", "Reads its own joint angles, 30 Hz, no dropped commands. Speed-only rewards get gamed (archived)."),
    ("walk04", "Real-dog inputs", "Only what Laika can report: the tilt sensor and its own commands. Slower servos, dropped commands, noise, random mass and grip."),
    ("walk06", "Reward redesign", "Steady torso, no sliding paws, a rhythm clock (one paw at a time), then pay for the stride itself."),
    ("walk09", "Laika-measured world, straight walking", "Rates from angle reads, missed reads, stalls, heavier dog; then a heading input and a goal line."),
    ("walk15", "Real floor trials", "walk14 fell within 3 s on the floor. The world is refitted to Laika's floor tests; the reward now pays for a level back."),
]

# Things that happened on the real dog (CLAUDE.md hardware rows, session notes). (date, text)
REAL_DOG = [
    ("2026-11-14", "Laika I/O limits measured: servo feedback only between moves, about 10 Hz read-and-command loop, commands 1 ms apart get lost."),
    ("2026-11-29", "walk14 driven on Laika from the GUI: three floor walks (carpet, wood), each fell within about 3 s."),
    ("2026-11-29", "Stand-still crouch tests on the floor: she swings 3.5 to 4.7 degrees in pitch where the simulated dog moved 0.2. World refitted for walk15."),
    ("2026-11-30", "Firmware walk check: a bare kwkF is one 1.5 s gait cycle and tilt cannot be read during a longer one, so the earlier 5.4 to 5.9 degree figure is not a measurement of continuous walking."),
    ("2026-11-30", "walk16 driven on Laika: two 10 s walks on the wood floor stayed upright (roll swing 6 degrees, once to -27); on carpet she flipped over after about 2 s. Lower grip helps her."),
]

# One factual line per run that was used or tested beyond the training log. Only what is on record.
NOTES = {
    "walk04": "First run with real-dog inputs.",
    "walk11": "Exported as the adapter's policy (observe only) until walk14 replaced it.",
    "walk14": "Driven on Laika on 2026-11-29: fell within about 3 s on carpet and on wood.",
    "walk15": "In its own fitted world it never falls, but walk14 does not fall there either, so that test does not tell them apart.",
    "walk16": "Reward for a level back: tilt penalty 3 to 30, rock 0.02 to 0.2, jerk 0.02 to 0.1. On Laika (30 Nov): two 10 s walks on wood stayed up; on carpet she flipped after 2 s (roll swing growing each step).",
    "walk17": "Slippery floors first: grip 0.25 to 0.6, and roll counts 3x pitch in the tilt penalty (roll_weight). In the sim, walk16's tilt rises with grip (6.1 deg at 0.4, 11 at 1.0).",
}


def flat(d, prefix=""):
    out = {}
    for k, v in d.items():
        if isinstance(v, dict):
            out.update(flat(v, prefix + k + "."))
        else:
            out[prefix + k] = v
    return out


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def tail_mean(rows, key, n=10):
    v = [x for x in (num(r.get(key)) for r in rows[-n:]) if x is not None]
    return sum(v) / len(v) if v else None


def curve(rows, key, bins=60):
    pts = [(num(r.get("time/total_timesteps")), num(r.get(key))) for r in rows]
    pts = [(a, b) for a, b in pts if a is not None and b is not None]
    out = []
    size = max(1, -(-len(pts) // bins))
    for i in range(0, len(pts), size):
        ch = pts[i:i + size]
        out.append([round(sum(a for a, _ in ch) / len(ch)), round(sum(b for _, b in ch) / len(ch), 5)])
    return out


def stamp(p):
    return dt.datetime.fromtimestamp(os.path.getmtime(p)).isoformat(timespec="minutes")


def collect():
    runs = []
    for base, group in ((RUNS, "main"), (RUNS / "_archive", "archive")):
        if not base.is_dir():
            continue
        for d in sorted(base.iterdir()):
            if not (d.name.startswith("walk") and (d / "progress.csv").is_file()):
                continue
            rows = list(csv.DictReader(open(d / "progress.csv")))
            if not rows:
                continue
            cfg = tomllib.load(open(d / "config.toml", "rb"))
            label = (d / "label.txt").read_text(encoding="utf-8").strip() if (d / "label.txt").exists() else ""
            steps = [num(r["time/total_timesteps"]) for r in rows]
            per_rollout = cfg["ppo"]["n_envs"] * cfg["ppo"]["n_steps"]
            started, ended = stamp(d / "config.toml"), stamp(d / "progress.csv")
            elapsed = num(rows[-1].get("time/time_elapsed"))
            new_steps = steps[-1] - steps[0] + per_rollout
            age_min = (dt.datetime.now().timestamp() - os.path.getmtime(d / "progress.csv")) / 60
            ev = None
            for fn, key in (("eval_summary.json", "eval"), ("eval_summary_stress.json", "stress")):
                if (d / fn).exists():
                    ev = ev or {}
                    e = json.load(open(d / fn))
                    ev[key] = {k: e.get(k) for k in ("mean_speed", "distance_x", "fell", "real_steps_per_s", "mean_step_length",
                                                       "mean_tilt", "paw_slip", "seconds")}
            runs.append({
                "name": d.name, "group": group, "label": label, "parent": PARENT.get(d.name), "note": NOTES.get(d.name),
                "started": started, "ended": ended, "running": age_min < 10,
                "steps_from": steps[0] - per_rollout if steps[0] else 0, "steps_to": steps[-1], "new_steps": new_steps,
                "train_s": elapsed, "fps": (new_steps / elapsed) if elapsed else None,
                "cfg": flat(cfg),
                "final": {k: tail_mean(rows, key) for k, key in (
                    ("ep_rew", "rollout/ep_rew_mean"), ("ep_len", "rollout/ep_len_mean"), ("speed", "walk/mean_speed"),
                    ("steps_s", "walk/real_steps_per_s"), ("step_len", "walk/mean_step_length"), ("fell", "walk/fell"),
                    ("tilt", "walk/mean_tilt"), ("slip", "walk/paw_slip"), ("heading_err", "walk/heading_err_mean_abs"))},
                "curves": {k: curve(rows, key) for k, key in (
                    ("ep_len", "rollout/ep_len_mean"), ("ep_rew", "rollout/ep_rew_mean"), ("speed", "walk/mean_speed"),
                    ("steps_s", "walk/real_steps_per_s"), ("tilt", "walk/mean_tilt"))},
                "eval": ev,
            })
    runs.sort(key=lambda r: r["started"])
    by = {r["name"]: r for r in runs}
    for i, r in enumerate(runs):
        ref = by.get(DIFF_BASE.get(r["name"]) or r["parent"] or "") or (runs[i - 1] if i else None)
        r["diff_against"] = ref["name"] if ref else None
        r["diff"] = [[k, ref["cfg"].get(k), r["cfg"].get(k)] for k in sorted(set(ref["cfg"]) | set(r["cfg"]))
                     if k != "ppo.total_steps" and ref["cfg"].get(k) != r["cfg"].get(k)] if ref else []
    era_start = {n: i for i, (n, _, _) in enumerate(ERAS)}
    cur = 0
    for r in runs:
        if r["name"] in era_start:
            cur = era_start[r["name"]]
        r["era"] = cur
    return runs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(RUNS.parent / "runs_overview.html"))
    ap.add_argument("--raw", action="store_true", help="no document wrapper (for the Artifact publisher)")
    a = ap.parse_args()
    runs = collect()
    data = {"generated": dt.datetime.now().isoformat(timespec="minutes"), "runs": runs,
            "eras": [{"first": n, "title": t, "line": l} for n, t, l in ERAS],
            "real": [{"date": d, "text": t} for d, t in REAL_DOG]}
    tpl = (HERE / "runs_overview.template.html").read_text(encoding="utf-8")
    html = tpl.replace("/*__DATA__*/null", json.dumps(data, separators=(",", ":")))
    if not a.raw:       # a file opened from disk needs the document wrapper; the artifact publisher adds its own
        html = '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">' \
               '<meta name="viewport" content="width=device-width, initial-scale=1"></head><body>\n' + html + "\n</body></html>\n"
    Path(a.out).write_text(html, encoding="utf-8")
    print(f"{len(runs)} runs -> {a.out} ({len(html) / 1024:.0f} KB)")


if __name__ == "__main__":
    main()
