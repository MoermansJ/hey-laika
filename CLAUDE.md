# hey-laika — working notes for Claude

An AI companion robot built around **Laika**, a Petoi Bittle X V2. A Java
orchestrator runs the fleet console and personality modes, a Python adapter
owns the hardware, a XIAO ESP32S3 satellite gives her ears/eyes/mood light.
One dog, not a product — there is no genericity for a hypothetical second
robot, and the docs say so wherever it matters.

`orchestrator/` Java 21 / Spring Boot 3.5 · `dog/` Python 3.11 / Flask ·
`satellite/` Arduino · `dog/fruitfly/` the connectome sim (own process).
`petoi/`, `opencat-esp32/`, `noncodefiles/` are gitignored third-party/scratch.

## Laika ground truth — read before touching the hardware

Compiled 2026-11-14 from the repo docs, the Claude Code session transcripts of
2026-10-14..11-14, the August–September project memories and the shared
scratchpad docs. Each fact carries a date and a source. Where a source is a
session, it is named by the first 8 characters of its id (transcripts live in
`C:\Users\jonne\.claude\projects\C--Users-jonne\`).

**Rules for this section**

1. Anything under *Verified on hardware* must not be re-derived or contradicted
   without a new hardware test. If you doubt it, ask Jon.
2. Every fact needs a source and a date. Mark guesses **assumed**.
3. When you learn a new hardware fact, update this file **in the same change**
   and say so in the pull request.
4. Never claim a hardware capability from documentation alone.
   `FIRMWARE_CAPABILITIES.md` lists what the firmware *source* contains, not what
   Laika does: on 2026-11-13 four walking policies were trained on joint angles
   the dog cannot give, because that file was trusted over the test results.
5. Before touching servos, sensing, the control loop or the simulation, read
   these files first: `orchestrator/docs/robot/VALIDATION_RESULTS.md`,
   `HARDWARE.md`, `SENSOR_DATA.md`, `FIRMWARE_CAPABILITIES.md` (source list only),
   `orchestrator/docs/reports/CALIBRATION_2026-08-31.md`, `sim/walk_config.toml`
   (provenance-tagged numbers; untracked on every branch as of 2026-11-14, so it
   exists only in Jon's working tree at `F:/projects/robot/sim`).

### Hardware

| Part | Spec | Source |
|---|---|---|
| Robot | Petoi **Bittle X V2** (voice edition), named Laika | HARDWARE.md, 2026-09-03 |
| Board | **BiBoard V1.0**, ESP32 (ESP32-U4WDH, embedded flash), WiFi + BLE + classic BT, IMU ICM42670 at I2C 0x69 | HARDWARE.md; firmware-reset notes 2026-08-31 |
| Servos | **9 physical**: idx 0 head pan (no tilt servo); hips 8 FL, 9 FR, 10 BR, 11 BL; knees 12 FL, 13 FR, 14 BR, 15 BL. Indices 1–7 are placeholders that report garbage and ignore writes | HARDWARE.md; VALIDATION_RESULTS.md 2026-08-30 |
| Servo label | Every servo is printed **2510**; Jon reads it as year-month, October 2025. The reading is Jon's interpretation, Petoi's label format is unverified | Jon, hand inspection, 2026-10-25 (session a867d0e4; scratchpad doc YQCvvN8v9qf2AoVLLPbm5C, entry "servo label finding") |
| Joint limits | Head ±90°, hips ±60°, knees −90..30° are the **adapter's** safety clamps (`dog/app/robot_schema.py`), not firmware limits. Firmware angles are int8 ±125, calibration offsets ±25° | HARDWARE.md; servo protocol notes 2026-08-30 |
| Calibration | Offsets for idx 0..15: `1,0,0,0,0,0,0,0,-1,-3,-5,-2,-6,-9,11,-2` (all 9 physical joints non-zero) | VALIDATION_RESULTS.md test 2.5, 2026-08-30; `calibration_backup_2026-09-01.txt` |
| Battery | 2S LiPo 7.4 V nominal, 1000 mAh, full ≈ 8.35 V, firmware low-power floor ≈ 6.8 V (rest + melody every 10 s). Long-press the pack's own button to power the servos | HARDWARE.md |
| Firmware | Reports `B10_251121` over the wire. **hey-laika fork** of OpenCat ESP32 (vendored in gitignored `opencat-esp32/`), flashed 2026-09-04 as `fce29da`. Banner third line `hey-laika-A2` identifies the fork | HARDWARE.md; firmware-build notes 2026-09-04 |
| Link | WebSocket `ws://192.168.0.246:81` (home router; DHCP). Max 2 clients, 40 s idle drop. Also USB CH343 on COM3 115200 8N1, BLE, classic BT | HARDWARE.md, NETWORK_API.md |
| Ultrasonic ranger | Grove one-pin, SIG on GPIO 9 (yellow lead of the UART socket cable). ~2 m window, `-1` = no echo | HARDWARE.md, SENSOR_DATA.md |
| Speaker | Grove Speaker Plus on GPIO 10, 8 kHz 8-bit PCM via LEDC PWM; its **volume pot** decides clean vs distorted | HARDWARE.md, 2026-09-04 |
| Satellite (head) | XIAO ESP32S3 Sense, own WiFi 192.168.0.189: OV2640 camera (QVGA 320×240 JPEG), PDM mic (16 kHz UDP), Grove P9813 mood LED on D2/D3 | HARDWARE.md, SENSOR_DATA.md |
| Not present | IR receiver, NeoPixel, OLED, MP3 module, servo position feedback (see below) | HARDWARE.md; session a867d0e4 |

### Verified on hardware

Newest first within a group. "Stock" = firmware `B10_251121` before the fork.

**Servo and command link**

| Fact | Date | Source |
|---|---|---|
| `j` read-back returns the **commanded** angles, not measured ones: a powered-off servo still "read" the 15° it was told. Phantom joints 1–3 read garbage until a skill zeroes them | 2026-08-30 | VALIDATION_RESULTS.md 2.4, 2.1 (hand-move confirmation still marked PENDING there; the 2026-10-25 `fp` test agrees) |
| `fp` (true-angle query) returned **no servo values** on Laika although `query("P")` in the same breath returned the battery, so the link was fine. Commanded angles at the time: `[-1, 43, 43, 103, 102, 44, 44, -46, -46]` for joints 0 and 8–15 | 2026-10-25 | session a867d0e4; scratchpad doc YQCvvN8v9qf2AoVLLPbm5C, rev 95; commit `afc9b26` |
| A command sent while a move is in flight is **silently dropped**: no echo, no error, no garbling. Stock firmware over USB serial | 2026-08-30 | VALIDATION_RESULTS.md 1.2 |
| The echo is a **completion** signal, not a receipt. Moves are interpolated at **≈250°/s (4.4 rad/s, ≈4 ms/°)**: 10° took 0.054 s, 30° 0.092–0.135 s, 40° 0.174 s | 2026-08-30 | VALIDATION_RESULTS.md 1.1, 2.3 |
| Skills echo a bare `k` after the skill-name line; `p` echoes uppercase `P`; line endings `\r\n`; unsolicited `X…` voice-module lines appear in the stream | 2026-08-30 | VALIDATION_RESULTS.md |
| Opening COM3 with pyserial defaults did **not** reboot the stock board. (Fork since 2026-09-04: DTR asserted = BOOT pressed, open with `dtr=False, rts=False`) | 2026-08-30 / 09-04 | VALIDATION_RESULTS.md 1.3; HARDWARE.md |
| `kwkF`/`kwkL`/`kwkR` bounded walk and closed-loop turn work; the `k` echo for parameterised gaits is **immediate**, so completion must be waited for. `kup` between bounded gaits or the next one is dropped | 2026-08-31 | firmware mount probe; CALIBRATION_2026-08-31.md |

**Motion and balance**

| Fact | Date | Source |
|---|---|---|
| Stride **0.112 m per gait cycle** (first cycle 0.10 m), under 2% residual; rightward heading drift ≈ 2.5–3°/cycle. Turns are **arcs, never pivots** (R ≈ 0.33 m at 90°). Yaw left = +, right = −, unwrapped. Gym mat, 1×1 m grid | 2026-08-31 | CALIBRATION_2026-08-31.md |
| Fresh-pack turns overshoot (+38° at 7.5 V vs −3% on a drained pack): stamp measurements with the `P` voltage | 2026-08-31 | calibration notes |
| `ksit` declares an expected body pitch of **−30°** (`skill.h:80`). Exceptions per sit: harness + hardware on hind legs, gyro on **5**; harness, legs free, gyro on **65**; gyro off **0**; **floor, gyro on 0**. A harness holds her level, so the gyro corrects forever. On the floor sit and `krest` settle cleanly. The sit's rear-hip arc reaches ≈105° (rear hips read 103/102) | 2026-10-25 | session a867d0e4; commit `84bb3dc` |
| Extra hardware Jon had mounted on the hind legs blocked their range; it now sits on her back | 2026-10-25 | scratchpad rev 80 (Jon) |
| Stock firmware: a mat edge = drop → firmware auto-flip recovery fires and invalidated 3 calibration runs; keep ≥60 cm margin (the fork has reflexes off by default) | 2026-08-31 | calibration notes |
| After handling, IMU gyro drifted 2.5–4°/s. Fix: `d` (rest + shut servos), wait 6 s, `gci`, hands off: stable to ±0.3° | 2026-08-31 | firmware-reset notes |

**Power and board**

| Fact | Date | Source |
|---|---|---|
| USB-only power (no battery) causes brownout resets and endless flakiness: always attach and switch on the pack for serial work | 2026-08-31 | firmware-reset notes |
| Boot takes 15–20 s; wait for `Ready!`. The first skill after boot can take > 8 s | 2026-08-31 | firmware-reset / WiFi notes |
| Holding the BOOT button ≥ 10 s while the firmware runs **wipes the WiFi credentials** (happened twice) | 2026-08-31 | firmware-reset notes |
| The BiBoard's CH343 has DTR wired to BOOT and RTS **not** wired to EN: flashing needs the owner to hold BOOT and tap Reset | 2026-09-04 | firmware-build notes |
| The voice module injected idle animations (e.g. `kpd`); `Xa` silences it persistently | 2026-08-31 | firmware-reset notes |

**Sensors and satellite**

| Fact | Date | Source |
|---|---|---|
| Ranger: 0 misses in 120 reads on a stationary target; ~50–90 ms round trip over WiFi; misses come in bursts on moving targets; the nearest thing in the beam wins (a leg, the floor) | 2026-09-03 | SENSOR_DATA.md |
| `gp` returns `ICM: ax ay az yaw pitch roll` (**angles, not rates**); yaw is unwrapped; polling during gaits is safe; one `gp` costs **≈0.2 s** over WiFi | 2026-08-31 | SPATIAL_MVP_REVIEW.md; CALIBRATION_2026-08-31.md |
| Satellite camera needs the ESP-IDF `driver/i2s.h` mic driver: with Arduino's `I2S.h` the camera returns NULL | 2026-09-03 | satellite notes |
| Satellite LED must take 3V3, **never the 5 V socket** (stuck pure white) and use the LED's IN port | 2026-09-04 | HARDWARE.md |
| Satellite mic mute `/mic?on=0\|1`: packets froze while muted, camera kept returning frames in both states | 2026-11-08 | session db7c8be6 |
| RSSI: satellite −84..−90 dBm vs BiBoard −61 dBm to the same router | 2026-09-05 | HARDWARE.md |
| The camera is mounted upside down on the head; the satellite firmware asks for `vflip`+`hmirror` (commit `73432a0`) | 2026-10-25 | session a867d0e4 |

### Assumed, not verified

- **Servo torque.** Sim uses 0.20 N·m (assumed, weak side), randomised 0.12–0.24. Unofficial retailer listings say 3 kg·cm (0.29 N·m) stall, 0.07 s per 60° no-load. No official Petoi datasheet found. (`sim/walk_config.toml`, 2026-11-13)
- **Servo model / part number:** unknown. Whether servos are feedback-capable: **Jon's reading of the labels says likely, the test says no** (see open questions).
- **Whole-degree servo targets:** tagged MEASURED in `walk_config.toml` but no dated test found; Jabbour et al. 2022 report the same on a Bittle.
- **Mass.** The sim URDF is the stock 0.271 kg; Laika carries a satellite, speaker and 1000 mAh pack, so she is heavier (sim randomises 0.9–1.4×). Nobody has weighed her. Paw friction (0.4–1.1) is a guess.
- **Command rate and latency.** Sim uses 10 Hz control, an 18°-per-command cap so no command lands mid-move, and 0–80 ms latency. All conservative guesses.
- **Camera `hfovDeg` 65°** is an uncalibrated default (Fly View sidecar).
- **Satellite power:** WiFi bursts ≈340 mA and the LED up to 60 mA, per `satellite/README.md`: a design note, not measured by us.
- **`FIRMWARE_CAPABILITIES.md`:** everything in it is "the source says so" until a hardware test says otherwise.

### Open questions

1. **Why did `fp` return no servo values on 2026-10-25** when the servos are labelled 2510 and Petoi's documentation says feedback needs firmware support, *all* servos being feedback servos, and an ESP32 BiBoard? Candidate causes from session a867d0e4: (a) the flashed firmware is older than the vendored source, as happened with the camera flip (cheap check: does the `?` banner show `hey-laika-A2`?); (b) the servos genuinely lack feedback and 2510 is not a date code, or not the right one; (c) one non-feedback servo in the chain disables the lot. **Jon ruled NO REFLASH (2026-10-25).** The agreed next step is to compare a servo's full marking with Petoi's published part numbers, which needs no flashing.
2. **Does the fork still drop commands?** The drop finding is from stock firmware over USB serial. The fork added a bounded WS task queue (back-to-back tasks both completed, 2026-08-31, `FIRMWARE_RESET.md`); a raw mid-move joint command on the current fork has not been retested. Until it is, keep treating mid-move commands as dropped.
3. **Command rate and IMU rate while walking**: not measured. `gp` ≈ 0.2 s per read was measured at rest, 2026-08-31.
4. **Servo torque, Laika's mass, paw friction**: not measured.
5. **Battery drop of 88.4% → 74.8% in a few minutes while she held a sit in the harness (2026-10-25).** The "servos carry her weight" explanation was wrong (the harness supports her). Cause unknown, parked by Jon. If it recurs, compare before/after a hold with the gyro on vs off and servos released.
6. **IMU axis/frame check on the real dog** (sim sign conventions), not yet done.
7. **Camera orientation after the 2026-11-08 satellite reflash**: assumed fixed, not re-checked.
8. **Flash mode.** The 2026-08-31 notes say DIO (QIO = boot loop on this ESP32-U4WDH); the 2026-09-04 recipe compiles with `FlashMode=qio` and flashes with `--flash_mode keep`. Reconcile before the next flash.
9. Eyes-on checks still PENDING from 2026-08-30: `p` limp→stiff cycle, hand-moving the head while passive.

### Known side effects

- **`f` / `fp` / `fP` switch every servo to soft and turn gyro balancing off** (firmware `f` handler: `setServoP(P_SOFT)`, `gyroBalanceQ = false`). Never use it mid-walk; whoever sends it must restore stiffness (any indexed joint move such as `m 0 0` does) and the gyro. Observed 2026-10-25.
- `g` **toggles** the gyro and the firmware cannot report its state, so the adapter tracks the intended state (`gyroOn`). Gyro off also disables fall, knock and free-fall protection: fine on a stand, dangerous on the floor.
- `gc` (IMU calibration) blocks the firmware ~15 s; `!` factory reset then prompts `Y/n` on serial and waits; `c`/calibration mode disables the gyro until `a` aborts.
- `d` rests and releases all servos; `z` random mode causes unsolicited motion.
- Low battery forces rest and plays a melody every 10 s. Power-saver forces `krest` after 60 s idle.
- Enabling the `XC` camera module turns the IMU off (from source, unverified).
- Falling over or being lifted triggers firmware reflexes; the fork keeps them behind `gR/gr`, default off.

### Pointers

- Raw protocol captures and decisions: `orchestrator/docs/robot/VALIDATION_RESULTS.md`
- Hardware, wiring, network: `orchestrator/docs/robot/HARDWARE.md`, `NETWORK_API.md`
- What each sensor yields: `orchestrator/docs/robot/SENSOR_DATA.md`
- Firmware source catalogue (not test results): `orchestrator/docs/robot/FIRMWARE_CAPABILITIES.md`
- Calibration and driver rules: `orchestrator/docs/reports/CALIBRATION_2026-08-31.md`, `SPATIAL_MVP_REVIEW.md`
- Firmware reset and flash recipe: `orchestrator/docs/design/FIRMWARE_RESET.md`, `FIRMWARE_QUEUE.md`
- Simulation and tagged assumptions: `sim/walk_config.toml` (not yet committed, see rule 5), `sim/README.md`; shared doc "Bittle Simulation Scratchpad" (claude.ai/artifact/9uhnisE3aKkACx5wbqf1jp)
- Servo-feedback investigation: shared doc claude.ai/artifact/YQCvvN8v9qf2AoVLLPbm5C (Fly View), entries of 2026-10-25

**Before touching servos, sensing, the control loop or the simulation, read these files first.**

## Commands

```bash
cd dog && ./.venv/Scripts/python.exe -m pytest tests     # adapter suite
cd orchestrator && ./mvnw -o test                        # orchestrator suite
cd orchestrator && MOCK_MODE=True docker compose up -d   # the whole stack
```

To run or drive the stack, use the **`run-stack` skill** in
`.claude/skills/run-stack/` — it has the verified path, including the parts
that are easy to get wrong.

## Hazards

- **`MOCK_MODE=True` before any `docker compose up`.** Compose defaults
  `python-bittle-1` to the real robot over WiFi, and the orchestrator pushes
  the *persisted* mode to the adapter on boot — so a plain `up` can start
  driving real hardware with no human in the loop. Shell env beats `.env`, so
  no file edit is needed.
- **Static console assets are baked into the JAR.** Editing
  `orchestrator/src/main/resources/static/*` changes nothing until that image
  is rebuilt, and the browser then serves the cached copy. Rebuild the
  orchestrator, hard-reload, and `curl` the asset off :8080 if in doubt.
- **Never commit secrets.** Keys live in gitignored `.env` only; the
  orchestrator never sees the Anthropic key, only the adapter containers do.

## Conventions that will bite if ignored

- **The arbiter (`dog/app/arbiter.py`) owns all motion.** Everything submits
  through it with a `cause`; priority ladder is safety > manual > agent >
  lifecycle > idle. Nothing dispatches to firmware around it.
- **The arbiter queue is behavior-grained, not action-grained.** Roaming and
  Fruitfly each submit ONE long-running generator, so per-decision detail
  (FORWARD, a route leg) lives in `dog/app/action_feed.py`, not in `queued`
  or the run log. A generator names its decision with `step["label"]`.
- **Use cases self-register.** Anything in `application.usecase` named
  `*UseCase` becomes a bean via `ApplicationConfig`'s ComponentScan — no
  wiring needed. But `RobotControllerTest`'s `@MockitoBean(types = {...})`
  list must gain every new constructor parameter or the context won't start.
- **`OpenApiSpecTest` self-heals.** Adding a route fails the build once while
  it rewrites `docs/api/openapi.json`; re-run to go green and commit the
  regenerated spec alongside the controller.
- **Every file under `docs/` gets one line in `docs/README.md`.**
- Commits are Conventional Commits (`feat(scope): …`).

## Where the truth lives

Check these before building from a diagram or a pasted spec — twice now, a
doc has described Java components that do not and should not exist:

- `orchestrator/docs/design/ARCHITECTURE.md` — authoritative for the Java side
- `orchestrator/docs/design/PERSONALITY_MODES_BRIEF.md` — the four modes,
  Fruitfly's design, phase status
- `orchestrator/docs/design/LESSONS.md` — traps already hit, with the rules
  that came out of them. Read it before a long debugging detour.
- `orchestrator/docs/README.md` — index of every doc

Where a brief and the code disagree, the code wins and the brief is the
better guide to intent. A fresh diagram is the weakest of the three.
