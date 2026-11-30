# Walking policy: observed, and now allowed to drive

Status 2026-11-29. A trained PPO walking policy (from the PyBullet work in `sim/`) runs in the dog adapter.
The Control tab's "Walking policy" card has two modes:

- **Observe** (the 2026-11-23 step): the adapter runs the policy and shows what goes in and what would come
  out. Nothing is sent to Laika.
- **Walk with policy** (2026-11-29): the same policy drives her. Never run on the real dog yet: the first
  walk is the test. Read "First walk checklist" below.

## What it is

- Default policy: run `walk14` (walk09's gait plus a heading input, 1M steps more; the newest run). In 20
  simulated episodes: 0 falls, +0.65 m in 10.8 s (0.06 m/s), nose 4.1 degrees off the goal line on average,
  3.3 real steps/s, see `D:/bittle-sim/runs/_eval_2026-11-18/walk14_eval.log`. Simulation results only.
  walk11 (straighter, 2.6 steps/s) is kept in `dog/models/walk_policy_walk11/`; point `WALK_POLICY_DIR` at it
  to switch.
- Observation: 32 numbers at 10 Hz (`imu_commands_clock` + heading input). Named in
  `dog/models/walk_policy/policy.json`: roll, pitch, three turning rates, the last three actions
  (8 each), sin/cos of a 1 s rhythm clock, heading error.
- Action: 8 numbers in [-1, 1], one per leg joint, meaning "offset from the standing pose, times 35
  degrees" in the simulation's mirrored leg frame.

## Driving Laika (`dog/app/policy_drive.py`)

The console's **Walk with policy** button posts `/policy/drive`. The adapter then submits one long-running
generator to the arbiter (manual priority, cause `policy`), which:

1. refuses if the battery is under 25 % (a pack that is off reads 0), unreadable, the autonomous loop runs,
   no policy is exported, or the knee check came out *reversed*;
2. `kbalance` (stand), then `gb`: **gyro balancing off**. The firmware adds up to 45 degrees of its own
   correction to every move while it is on, and the policy was trained without it;
3. checks she stands level (under 20 degrees), then every 100 ms: read `gp`, run the policy, send one binary
   `I` move for 8 joints (LF 8/12, RF 9/13, RB 10/14, LB 11/15, hip/knee, same angle on all four legs because
   the firmware mirrors the right side itself) and wait for its completion echo, which is how a move is never
   sent while the last one runs;
4. ends on: the Stop button, the time limit (default 60 s, a field on the card), a tip-over (roll or pitch
   past 30 degrees: `krest`, lie down), 10 tilt reads missed in a row, or 3 joint moves in a row without an
   echo. Every normal end is `kbalance` then `gB` (balancing on). If a higher-priority behavior preempts the
   walk, `on_end` sends `gB` through the arbiter at safety priority.

Targets are clamped to hips -5..75 and knees -10..45 degrees on top of the policy's own limits. Those are the
ranges the firmware's own Bittle gaits use (`wkF`, `trF` in `InstinctBittleESP.h`), **not** measured limits of
Laika's legs. The adapter's `/servo` clamps (knee max 30) do not apply here: they are conservative guesses and
walk14 needs knees up to 44. While driving, the observe controls are locked (409).

The **Check knee direction** button stands her up, raises both front knees 15 degrees and reads the pitch
change (median of 5 reads before and after). The simulation says -3.3 degrees (nose up; the sensor's pitch is
positive nose down). `as simulated` is at or under -1, `reversed` at or over +1, otherwise `inconclusive`
(typical in the harness, which holds her level). Only `reversed` blocks the walk. It answers open question 13
in CLAUDE.md; **do not edit that file until it has been run on the floor.**

## Result of the first real walk (2026-11-29)

Knee check: **as simulated** (-2.65 degrees against the predicted -3.3), so open question 13 is answered.
Walk (walk14, floor, gyro off): she staggered and jiggled on every pace (Jon) and flipped after about 3 s;
the tip-over stop lay her down and balancing came back on. Measured in that run: **0.18-0.21 s per step (5 Hz)
against the 0.1 s the policy was trained at**, 5 of 19 tilt reads unanswered, roll swinging +-15 degrees. The
sim assumed a 10 Hz loop with 18 degree steps; at 5 Hz each target is held twice as long. Not yet isolated:
the loop rate, the gyro being off, or the policy simply not transferring. Do not retry the walk before one of
those is changed on purpose.

Cause of the 5 Hz, found the same day: the adapter read the tilt in a separate exchange after each move, and
the firmware handles one web task per ~100 ms slot. The drive now sends move and `gp` in one frame; the tick
averages about 130 ms in the harness (moves of 18 degrees sometimes need two slots) and the tilt refreshes on
every second tick (the firmware prints at most every 200 ms), so the policy runs with half its readings "held",
which the simulation only modelled as rare missed reads. The tip-over stop is now 30 degrees.

## Retrain for the real conditions (walk15, 2026-11-29)

Three floor walks of walk14 fell within 3 s. What was measured instead of guessed (CLAUDE.md rows of 2026-11-29): a move+tilt exchange is one 100 ms slot with 2-10% stalls of 0.4-0.7 s, the tilt line arrives on every second reply, and she is far tippier than the simulated dog. `sim/walk_config.toml` was changed to match: step limit 12 degrees, stalls 6% of 0.4-0.7 s, tilt missing half the time, mass x1.3-2.0, servo torque x0.3-0.55, grip 0.3-0.7. walk15 = walk14 retrained 2M steps in that world. Not matched: her left-right asymmetry (roll wobble). Export with `walk_export.py walk15` and re-run the first-walk checklist only after the simulated eval shows it staying up.

## Walk page (2026-11-30)

`/walk.html` is the console's home page (`/` forwards to it; the full console stays at `/index.html`; `?robot=<id>`). Left, **Default**: plays the firmware's own default walk (`kwkF`) once via `POST /firmware-walk {enabled: true}` (`dog/app/firmware_walk.py`). On this firmware `send_command("kwkF")` holds the link until the gait is done and nothing else gets through meanwhile (tilt reads, even the firmware's abort), so it has no timer and no stop; `enabled: false` is a 409. Right, **Policy**: plays the selected trained policy with a time limit; the dropdown reads `GET /policy/models` and switches with `POST /policy/model {id}` (adapter `policy.list_models` / `PolicyService.load_model`; 404 for an unknown run, 409 while walking). The page has no STOP button; the policy walk ends at its time limit or on a tip-over (the drive's own stops). Under them, the adapter toggles of the old home page (camera, microphone, distance sensor, WiFi sniffer, speaker, LED). Only one walk runs at a time.

Models are the `dog/models/walk_policy*` folders baked into the adapter image: `walk_policy` is the default (walk17), `walk_policy_walkNN` the earlier exports (11, 14, 15, 16). To add one: `walk_export.py <run> --out ../dog/models/walk_policy_<run>` and rebuild the adapter image. The earlier "firmware walk tilt yardstick" was not a measurement of continuous walking (see CLAUDE.md, 2026-11-30 rows).

## First walk checklist

1. Battery pack on and charged; she is on the floor on a mat or rug, about a metre clear ahead, not in the harness.
2. Start the stack with the real dog only when you mean to: `cd orchestrator && docker compose up -d` (without
   `MOCK_MODE=True`; her persisted mode is STATIONARY, checked 2026-11-29). Open Control, pick Laika.
3. Press **Check knee direction**. Expect `as simulated` with about -3 degrees. `reversed` means stop here.
4. Press **Walk with policy** with a short limit (10 s). Watch her, and keep the Stop button under the mouse.
5. Things that would be news, worth writing into CLAUDE.md as hardware facts: which way she goes, drift per
   10 s, steps she really takes, battery drop, whether a command was lost (the adapter log shows `joint move
   failed`), the real loop rate (frame `dtS` in the card log).

Not in the loop: the ultrasonic ranger (she will not stop for a wall), the map and the heading fusion. The
heading goal is the yaw when the walk starts, and her yaw drifted about 7 degrees a minute standing still
(2026-11-14).

## Data flow

```
console (Control tab, "Walking policy" card)
   -> GET/POST /api/robots/{id}/policy[/reset]        orchestrator PolicyController (relay only)
   -> adapter /api/robots/{id}/policy[/reset]         dog/app/policy.py PolicyService
        live source:   senses.read_orientation()  = one `gp` read, no motion
        manual source: roll / pitch / yaw sliders
   <- frames {sensor, 32 named inputs, 8 raw actions, 8 actions as sent, leg targets in degrees}
```

The console polls every 400 ms with `since=<last seq>` and prints each frame in the log and in
the browser console (`console.debug("[policy]", frame)`).

The card also draws Laika's 3D wireframe (`static/posture3d.js`, the same model as the Robot page's
Posture dial) from each frame's leg targets, queued and played back at the policy's own rate. It shows
the *commanded* pose, not a measured one. The body tilts with the input's roll and pitch. The floor is a
treadmill: feet within 8 mm of the lowest foot (drawn bright) count as planted, and the body is taken to
move opposite to how they move relative to it (`hlStanceShift`). That is an estimate from the viewer's
approximate leg geometry of what the commanded poses would do on a firm floor, not a measurement and not
the simulator's result. The leg-frame to firmware-index mapping (LF = hips/knees 8/12, RF 9/13, RB 10/14,
LB 11/15, same angle on all four legs) is the obvious one.

**The simulation and the viewer disagree on the knee** (open question 13). On 13 s of walk11 frames
(manual source, level, 2026-11-24) the viewer's convention gives -0.02 m, i.e. the gait goes nowhere;
mirroring the knee about the standing angle (30) gives +0.54 m (0.04 m/s), in line with the +0.62 m in
10 s the simulation's own evaluation reported. The card's "knee direction" switch picks between them and
defaults to the simulation's, because that is where the policy was trained. Before any policy drives Laika,
this needs the hardware check described under question 13, since a wrong knee sign would walk her backwards
or not at all.

`PolicyService` is constructed with one thing, the tilt-read function. It has no reference to the
arbiter or the controller, and `tests/test_policy.py` fails if `policy.py` imports anything from
`app.*` or mentions the arbiter, a controller or `send_command`. The driving lives in `policy_drive.py`,
which calls `PolicyService.tick()` and submits the result through the arbiter; the arbiter learned one new
step shape for it, `{"joints": [(index, angle), ...]}`, sent with `move_joints`.

## What the adapter does to the output

Mirrors what the simulation did to a target before the physics saw it, because the previous-action
inputs are the actions *as sent*: clamp to the joint limits (-15..75), move at most 18 degrees per
step from the last target (the firmware drops a command sent while a move is running), round to
whole degrees. Frames carry both the raw action and the sent one, and which joints were held back.

## Exporting a run

`sim/walk_export.py` turns a run folder into `dog/models/walk_policy/policy.npz` (weights and
observation normalisation) and `policy.json` (layout, rate, clock, pose, limits). It reads the saved
weights straight from `model.zip` and checks its numpy arithmetic against the same weights run through
torch. The adapter evaluates the 64x64 network in plain numpy: no PyTorch, no ONNX in the adapter.

```bash
cd sim
BITTLE_RUNS_DIR='D:\bittle-sim\runs' ./conda-env/python.exe walk_export.py walk11 --out ../dog/models/walk_policy
```

Only `imu_commands_clock` runs can be exported; the older `joints` runs need joint angles Laika cannot
report. `WALK_POLICY_DIR` points the adapter somewhere else. Without exported files the card says
"no policy exported" and refuses to start.

## Not verified on hardware (read before trusting any number on the card)

- **Roll sign.** Laika's `gp` roll is negative with the right side down (CLAUDE.md, verified
  2026-11-14); the simulation's roll is positive there (`walk_env._body_state`). The live source
  negates roll on the way in. Derived from reading both, never tested by feeding the policy from the
  dog. Pitch and yaw agree in sign.
- **Leg frame to servo numbers.** The mapping above is the obvious one and rests on the firmware's stand
  (30 on all of joints 8..15) matching the simulation's 30/30. The sign of a positive knee angle is open
  question 13: the knee check measures it, nothing has measured it yet.
- **`gb` / `gB` come from the vendored fork source** (`reaction.h`, `C_GYRO_BALANCE`), not from a test on
  the flashed firmware. The echo the controller waits for is the bare `g`.
- **Rates come from differenced angle reads**, as in training (`rates = "differenced"`), using the
  measured time between ticks. The simulation assumed 10 Hz; the live loop is paced to 10 Hz but a
  slow `gp` read stretches a tick (14 ms typical over WiFi, stalls up to 0.5 s measured 2026-11-14).
- The simulation's physics, mass, friction and servo torque are assumptions (`sim/walk_config.toml`
  provenance tags). A policy that walks in the simulation has not been shown to walk on her.
- Heading goal = the yaw at the moment the policy was switched on (or "New episode"), as the
  simulation's `goal = "world"` does at the start of an episode.
