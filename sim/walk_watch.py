"""Watch trained walking policies in the PyBullet window, in real time.

    python walk_watch.py                 all trained policies; starts on the newest
    python walk_watch.py walk10 walk09   just these; starts on the first one named (walk10)
    python walk_watch.py --tour          play each policy for one episode, then the next
    python walk_watch.py --list          print the table of policies and exit
    python walk_watch.py --baseline stand    (no model: just hold the standing pose)

Keys (click the 3D window or the panel first so it has keyboard focus):
    1..9   switch to that policy          0   restart the current episode

A small panel sits on top of the 3D window. It shows which policy is playing
and what was different about its training, then every objective the dog is
rewarded or penalised for: a bar and number for what each one pays right now
(reward per second, averaged over the last second) and its total this
episode. Green = reward, red = penalty, grey = switched off for that policy.

Each paw landing leaves a peg on the floor: the taller and greener, the more
that step earned; a short red one earned nothing.

Drag with the mouse to turn the view, scroll to zoom; the camera keeps
following the dog. Close the 3D window or press Ctrl+C to stop.
"""
import argparse
import json
from collections import deque

import numpy as np
import pybullet

from walk_env import REWARD_INFO, REWARD_TERMS, RUNS_DIR, BittleWalkEnv, load_config
from walk_policy import baseline_policy, load_policy, resolve_run

PANEL_HZ = 5              # panel refreshes per second
MARKER_POOL = 48          # floor pegs kept on screen; the oldest is reused
PEG_LENGTH = 0.036        # m; a peg is sunk into the floor so only part of it shows
VIEWER_TITLE = "Bullet Physics ExampleBrowser"

# Catppuccin Mocha
BG, FG, DIM = "#1e1e2e", "#cdd6f4", "#6c7086"
GREEN, RED, YELLOW, BAR_BG = "#a6e3a1", "#f38ba8", "#f9e2af", "#313244"


def describe(cfg):
    """One line saying how a policy was trained, built from its saved config."""
    r, sim, obs = cfg["reward"], cfg["sim"], cfg.get("observation", {})
    # "imu_commands" and "imu_commands_clock" both use only what the real dog can give; "joints" does not.
    # (Until 2026-11-18 the clock mode, walk07 onward, was mislabelled "sim-only".)
    inputs = "real-dog inputs" if obs.get("mode", "joints").startswith("imu_commands") else "sim-only inputs"
    if obs.get("heading"):
        inputs += " + heading error"
    rate = f"{sim['sim_hz'] / sim['action_repeat']:.0f} actions/s"
    if r.get("track", 0):                                # the walk06+ reward design
        how = "penalties take a share of the earnings" if r.get("combine") == "multiply" else "penalties subtracted"
        g = cfg.get("gait")
        rhythm = (f"rhythm clock: {g.get('name', 'custom')}, one cycle per {g['period_s']} s" if g
                  else "no rhythm clock")
        line = "along a fixed goal line" if r.get("goal") == "world" else "the way the nose points"
        return (f"{inputs}, {rate}, target speed {r.get('track_speed', 0.12)} m/s {line}, "
                f"steady torso, no sliding paws, {rhythm}; {how}")
    step = "no step reward"
    if r.get("step", 0):
        step = "step reward" + (f", hops cost {r['step_hop_cost']}" if r.get("step_hop_cost", 0) else "")
    return (f"{inputs}, {rate}, servo {cfg['servo']['max_speed']} rad/s, "
            f"speed cap {r['forward_velocity_cap']} m/s, {step}")


def find_runs(names):
    """[(name, folder)] for the named runs, or every run with a trained model."""
    if names:
        return [(resolve_run(n).name, resolve_run(n)) for n in names]
    return sorted((d.name, d) for d in RUNS_DIR.iterdir() if (d / "model.zip").exists())


def load_run(name, folder):
    label = (folder / "label.txt").read_text(encoding="utf-8").strip() if (folder / "label.txt").exists() else ""
    act, config_path = load_policy(folder)
    return {"name": name, "folder": folder, "act": act, "cfg": load_config(config_path), "label": label,
            "stamp": (folder / "model.zip").stat().st_mtime}


def refresh_policy(run):
    """A run that is still training saves snapshots; pick up the newest one between episodes."""
    model = run["folder"] / "model.zip"
    try:
        stamp = model.stat().st_mtime
        if stamp == run["stamp"]:
            return
        act, _ = load_policy(run["folder"])
    except (OSError, EOFError, ValueError):          # mid-write or briefly unreadable: keep the old policy
        return
    run["act"], run["stamp"] = act, stamp
    steps = run["folder"] / "snapshot_steps.txt"
    note = f"{int(steps.read_text()):,} steps" if steps.exists() else "final model"
    print(f"{run['name']}: loaded newer policy ({note})", flush=True)


def print_runs(runs):
    print("Policies (press the number in the viewer to switch):")
    for i, run in enumerate(runs, 1):
        line = f"  {i}  {run['name']:9s} {run['label'] or ''}"
        summary = run["folder"] / "eval_summary.json"
        if summary.exists():
            s = json.loads(summary.read_text())
            # Summaries from 2026-11-18 on measure the heading error over the whole episode. Older ones have
            # turn_abs (average size of the turn; for a walk10-style run that is the END error from the goal
            # line) or only the signed average, in which left and right turns cancel.
            if "heading_err_max_after3s" in s:
                turn = (f"nose off its line {np.rad2deg(s['heading_err_mean_abs']):.0f} deg on average, "
                        f"worst after 3 s {np.rad2deg(s['heading_err_max_after3s']):.0f} deg")
            elif "turn_abs" in s:
                turn = f"turns {np.rad2deg(s['turn_abs']):.0f} deg in 10 s"
            else:
                turn = f"net turn {abs(np.rad2deg(s['yaw_change'])):.0f} deg in 10 s (left and right cancel)"
            line += (f"\n       measured: {s['mean_speed']:.2f} m/s, {turn}, "
                     f"falls in {s['fell'] * 100:.0f}% of episodes")
            if "real_steps_per_s" in s:
                line += f", {s['real_steps_per_s']:.1f} real steps/s of {s['landings_per_s']:.1f} landings/s"
        print(line + f"\n       trained with: {describe(run['cfg'])}")
    print(flush=True)


def print_objectives(env, name):
    w = env.w
    weights = {"forward": f"{w['forward']} per m/s, capped at {w['forward_cap']} m/s",
               "step": f"up to {w['step']} per landing (full marks: {w['step_length'] * 100:.0f} cm forward, "
                       f"{w['step_clearance'] * 100:.1f} cm lift), minus {w['step'] * w['step_hop_cost']} per landing",
               "alive": f"{w['alive']} per 1/30 s", "tilt": f"{w['tilt']} per rad^2",
               "jerk": f"{w['jerk']} per squared action change", "energy": f"{w['energy']} per watt",
               "fall": f"{w['fall']} once",
               "track": f"up to {w['track']} per 1/30 s, target {w['track_speed']} m/s",
               "heading": f"{w['heading']} per rad^2", "bob": f"{w['bob']} per (m/s)^2",
               "yawrate": f"{w['yawrate']} per (rad/s)^2", "cross": f"{w['cross']} per m^2",
               "progress": f"{w['progress']} per rad of heading error removed (the same charged per rad added)",
               "rock": f"{w['rock']} per (rad/s)^2", "height": f"{w['height']} per (fraction of standing height)^2",
               "slip": f"{w['slip']} per m/s per paw", "contact": f"{w['contact']} while it lasts",
               "stance": f"{w['stance']} per (action unit)^2",
               "lift": f"up to {w['lift']} per 1/30 s, full marks at {w['lift_height'] * 100:.1f} cm off the floor",
               "plant": f"{w['plant']} per paw wrongly in the air",
               "stride": f"up to {w['stride']} per landing, full marks at {w['stride_length'] * 100:.0f} cm carried forward"}
    print(f"Objectives {name} was trained on:")
    for term in env.active_terms():
        sign, meaning = REWARD_INFO[term]
        # a term added later without a line above still shows its weight instead of stopping the viewer
        # (walk10's yawrate and cross did exactly that until 2026-11-18: KeyError, so walk10 could not be shown)
        print(f"  {sign} {term:8s} {meaning}  ->  {weights.get(term, f'weight {w[term]}')}")
    if env.combine == "multiply":
        print("  The '-' objectives take away a share of what the '+' ones earn (they are not subtracted).")
    print(flush=True)


class Panel:
    """Reward panel in its own small always-on-top window, parked over the 3D window's corner.

    Drawing text inside the PyBullet window costs about 75 ms per line (each call waits for a
    redraw), which slowed the dog to a fifth of real time. A separate window costs almost nothing.
    """

    def __init__(self, n_runs):
        import tkinter as tk
        self.tk = tk
        self.root = tk.Tk()
        self.root.title("Bittle reward panel")
        self.root.configure(bg=BG, padx=10, pady=8)
        self.root.attributes("-topmost", True)
        self.root.resizable(False, False)
        self.keys = set()
        self.root.bind("<Key>", lambda e: self.keys.add(ord(e.char)) if e.char and e.char.isdigit() else None)
        self.alive = True
        self.root.protocol("WM_DELETE_WINDOW", self._closed)

        mono, bold = ("Consolas", 11), ("Consolas", 12, "bold")
        self.title = tk.Label(self.root, text="", font=bold, fg=YELLOW, bg=BG, anchor="w")
        self.title.grid(row=0, column=0, columnspan=4, sticky="w")
        self.subtitle = tk.Label(self.root, text="", font=("Consolas", 10), fg=YELLOW, bg=BG, anchor="w",
                                 wraplength=400, justify="left")
        self.subtitle.grid(row=1, column=0, columnspan=4, sticky="w")
        for col, text in enumerate(["objective", "", "now /s", "episode"]):
            tk.Label(self.root, text=text, font=("Consolas", 9), fg=DIM, bg=BG).grid(
                row=2, column=col, sticky="e" if col >= 2 else "w", pady=(6, 0))

        self.rows = {}
        for i, name in enumerate([*REWARD_TERMS, "TOTAL"]):
            row = 3 + i
            label = tk.Label(self.root, text=name, font=mono, fg=FG, bg=BG, anchor="w", width=9)
            label.grid(row=row, column=0, sticky="w")
            bar = tk.Canvas(self.root, width=130, height=12, bg=BAR_BG, highlightthickness=0)
            bar.grid(row=row, column=1, padx=8)
            now = tk.Label(self.root, text="", font=mono, fg=FG, bg=BG, anchor="e", width=8)
            now.grid(row=row, column=2, sticky="e")
            total = tk.Label(self.root, text="", font=mono, fg=FG, bg=BG, anchor="e", width=9)
            total.grid(row=row, column=3, sticky="e")
            self.rows[name] = (label, bar, bar.create_rectangle(0, 0, 0, 12, width=0), now, total)

        hint = f"keys 1-{n_runs}: switch policy    0: restart" if n_runs > 1 else "key 0: restart episode"
        tk.Label(self.root, text=hint, font=("Consolas", 9), fg=DIM, bg=BG).grid(
            row=4 + len(REWARD_TERMS), column=0, columnspan=4, sticky="w", pady=(6, 0))
        self._park_tick = 0
        self.env = None
        self.window = deque()
        self.totals = dict.fromkeys(REWARD_TERMS, 0.0)
        self.root.update()

    def _closed(self):
        self.alive = False
        self.root.destroy()

    def _park(self):
        """Sit over the top-left corner of the 3D window (Windows only; otherwise stay where the OS put us)."""
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            found = []

            @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def visit(hwnd, _):
                buf = ctypes.create_unicode_buffer(128)
                user32.GetWindowTextW(hwnd, buf, 128)
                if buf.value.startswith(VIEWER_TITLE) and user32.IsWindowVisible(hwnd):
                    found.append(hwnd)
                return True

            user32.EnumWindows(visit, 0)
            if found:
                rect = wintypes.RECT()
                user32.GetWindowRect(found[0], ctypes.byref(rect))
                self.root.geometry(f"+{rect.left + 16}+{rect.top + 40}")
        except Exception:
            pass

    def set_policy(self, env, title, subtitle):
        self.env = env
        self.active = set(env.active_terms())
        if self.alive:
            for name, widgets in self.rows.items():        # show only the objectives this policy was trained on
                for widget in (widgets[0], widgets[1], widgets[3], widgets[4]):
                    if name == "TOTAL" or name in self.active:
                        widget.grid()
                    else:
                        widget.grid_remove()
        self.every = max(1, int(round(1.0 / env.ctrl_dt / PANEL_HZ)))
        self.window = deque(maxlen=max(1, int(round(1.0 / env.ctrl_dt))))      # last second of per-step terms
        if self.alive:
            self.title.config(text=title)
            self.subtitle.config(text=subtitle)
        self.new_episode()

    def new_episode(self):
        self.window.clear()
        self.totals = dict.fromkeys(REWARD_TERMS, 0.0)

    def pop_keys(self):
        keys, self.keys = self.keys, set()
        return keys

    def update(self, info, step):
        terms = info["reward_terms"]
        self.window.append(terms)
        for k, v in terms.items():
            self.totals[k] += v
        if not self.alive:
            return
        try:
            if step % self.every == 0:
                self._draw()
            if step % 2 == 0:                      # handling window events costs ~5 ms; every other step is plenty
                self.root.update()
        except self.tk.TclError:
            self.alive = False

    def _draw(self):
        per_s = {k: float(np.mean([t[k] for t in self.window])) / self.env.ctrl_dt for k in REWARD_TERMS}
        scale = max(1e-6, max(abs(v) for v in per_s.values()))
        values = {**per_s, "TOTAL": sum(per_s.values())}
        totals = {**self.totals, "TOTAL": sum(self.totals.values())}
        for name, (label, bar, rect, now, total) in self.rows.items():
            off = name != "TOTAL" and name not in self.active
            if off:
                continue
            if name == "TOTAL":
                color = FG
            else:
                color = DIM if off else (GREEN if REWARD_INFO[name][0] == "+" else RED)
            label.config(fg=color)
            now.config(text="off" if off else f"{values[name]:+.2f}", fg=color)
            total.config(text="" if off else f"{totals[name]:+.1f}", fg=color)
            width = 0 if (off or name == "TOTAL") else 130 * min(1.0, abs(values[name]) / scale)
            bar.coords(rect, 0, 0, width, 12)
            bar.itemconfig(rect, fill=color)
        self._park_tick += 1
        if self._park_tick % (PANEL_HZ * 2) == 1:          # follow the 3D window if it is moved
            self._park()


class Markers:
    """A peg on the floor at every paw landing. Pegs are pre-made objects that get moved and
    recoloured, which is cheap; drawing debug lines instead cost about 75 ms each."""

    def __init__(self, env):
        self.p = env.p
        # Two fixed-colour pools, each made in one call: recolouring a peg costs ~65 ms and making
        # them one by one ~150 ms each, while moving one is free.
        self.pools = {"real": self._pool([0.15, 0.8, 0.15, 1]), "hop": self._pool([0.9, 0.15, 0.1, 1])}
        self.next = {"real": 0, "hop": 0}

    def _pool(self, rgba):
        shape = self.p.createVisualShape(self.p.GEOM_CYLINDER, radius=0.0025, length=PEG_LENGTH, rgbaColor=rgba)
        ids = self.p.createMultiBody(baseMass=0, baseVisualShapeIndex=shape, basePosition=[0, 0, -1],
                                     batchPositions=[[0.01 * i, 0, -1] for i in range(MARKER_POOL // 2)])
        return list(ids) if isinstance(ids, (tuple, list)) else [ids]      # a batch call returns every new id

    def clear(self):
        for pool in self.pools.values():
            for peg in pool:
                self.p.resetBasePositionAndOrientation(peg, [0, 0, -1], [0, 0, 0, 1])

    def add(self, events):
        for e in events:
            x, y, _ = e["pos"]
            q = e["quality"]
            kind = "real" if q >= 0.5 else "hop"                     # green = a real step, red = a hop
            shown = 0.005 + (PEG_LENGTH - 0.005) * q                 # how much of the peg sticks out of the floor
            pool = self.pools[kind]
            peg = pool[self.next[kind]]
            self.next[kind] = (self.next[kind] + 1) % len(pool)
            self.p.resetBasePositionAndOrientation(peg, [x, y, shown - PEG_LENGTH / 2], [0, 0, 0, 1])


def play(env, act, panel, markers, seed, n_runs):
    """One episode. Returns (info, total, request): request = index of a policy to switch to, 'restart', or None."""
    obs, _ = env.reset(seed=seed)
    if panel:
        panel.new_episode()
    if markers:
        markers.clear()
    total, step = 0.0, 0
    while True:
        obs, reward, terminated, truncated, info = env.step(act(obs))
        if markers:
            markers.add(info["step_events"])
        if panel:
            panel.update(info, step)
        total += reward
        step += 1
        keys = {k for k, state in env.p.getKeyboardEvents().items() if state & env.p.KEY_WAS_TRIGGERED}
        if panel:
            keys |= panel.pop_keys()
        for i in range(n_runs):
            if ord("1") + i in keys:
                return info, total, i
        if ord("0") in keys:
            return info, total, "restart"
        if terminated or truncated:
            return info, total, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("runs", nargs="*", help="run names or folders (default: every trained policy)")
    ap.add_argument("--baseline", choices=["stand", "random"])
    ap.add_argument("--start", help="policy to start on (default: the first one named, or the newest "
                                    "when none are named)")
    ap.add_argument("--tour", action="store_true", help="move to the next policy after every episode")
    ap.add_argument("--list", action="store_true", help="print the policies and exit")
    ap.add_argument("--episodes", type=int, default=0, help="stop after this many episodes (0 = forever)")
    ap.add_argument("--no-hud", action="store_true", help="hide the reward panel and step markers")
    args = ap.parse_args()

    env = None
    if args.baseline:
        env = BittleWalkEnv(render_mode="human")
        runs = [{"name": f"baseline:{args.baseline}", "act": baseline_policy(args.baseline, env), "cfg": env.cfg,
                 "label": "no trained policy"}]
    else:
        runs = [load_run(name, folder) for name, folder in find_runs(args.runs)[:9]]
        if not runs:
            raise SystemExit(f"no trained policies in {RUNS_DIR}")
        print_runs(runs)
        if args.list:
            return

    names = [r["name"] for r in runs]
    # Named runs start on the first one named; with no names, on the newest (the list is sorted by name).
    # Until 2026-11-18 it always started on the LAST one listed, so "walk_watch.py walk10 walk09" played
    # walk09 while it looked like a walk10 session.
    if args.start in names:
        current = names.index(args.start)
    else:
        current = 0 if (args.tour or args.runs) else len(runs) - 1
    print(f"Starting on {names[current]}.", flush=True)
    episode, loaded, panel, markers = 0, None, None, None
    try:
        while not args.episodes or episode < args.episodes:
            run = runs[current]
            if loaded != current:                      # switch this window over to the policy's own settings
                if env is None:
                    env = BittleWalkEnv(run["cfg"], render_mode="human")
                elif not args.baseline:
                    env.apply_config(run["cfg"])
                loaded = current
                print_objectives(env, run["name"])
                if not args.no_hud:
                    markers = markers or Markers(env)
                    panel = panel or Panel(len(runs))
                    panel.set_policy(env, f"{current + 1} of {len(runs)}: {run['name']}",
                                     f"{run['label']}\n{describe(run['cfg'])}" if run["label"] else describe(run["cfg"]))
            refresh_policy(run)
            info, total, request = play(env, run["act"], panel, markers, 1000 + episode, len(runs))
            if isinstance(request, int):
                current = request
                continue
            if request == "restart":
                continue
            s, t = info["episode_stats"], info["episode_terms"]
            print(f"{run['name']} episode {episode}: {s['seconds']:.1f}s  walked {s['distance_x']:+.2f} m ({s['mean_speed']:+.3f} m/s)  "
                  f"sideways {s['drift_y']:+.2f} m  turned {np.rad2deg(s['yaw_change']):+.0f} deg  "
                  f"nose off its line at the end {np.rad2deg(s['heading_err_final_abs']):.0f} deg  "
                  f"real steps {s['real_steps_per_s']:.1f}/s of {s['landings_per_s']:.1f} landings/s  "
                  f"torso bob {s['bob_height_std'] * 1000:.1f} mm  paw slide {s['paw_slip']:.2f} m/s  "
                  f"{'FELL' if s['fell'] else 'upright'}  reward {total:+.1f} = "
                  + " ".join(f"{k} {t[k]:+.1f}" for k in env.active_terms()), flush=True)
            episode += 1
            if args.tour:
                current = (current + 1) % len(runs)
    except (KeyboardInterrupt, pybullet.error):
        pass
    if env is not None:
        env.close()


if __name__ == "__main__":
    main()
