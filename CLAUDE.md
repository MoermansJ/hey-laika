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
2. Every fact needs a source and a date. Guesses do not go in this file: an
   unknown belongs under *Open questions*, a simulation setting belongs in
   `sim/walk_config.toml`.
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
| Servo label | Every servo is printed **Petoi P2S** and **2510**; Jon reads 2510 as year-month, October 2025 (his interpretation, Petoi's label format is unverified). No Petoi page or shop listing found on 2026-11-14 names a "P2S" | Jon, hand inspection, 2026-10-25 and 2026-11-14; SESSION_2026-11-14.md |
| Kit | Bought as a DIY kit, assembled by Jon; the box is dated 25-12-26. Head with pan servo, not the gripper-arm version | Jon, 2026-11-14 |
| Joint limits | Head ±90°, hips ±60°, knees −90..30° are the **adapter's** safety clamps (`dog/app/robot_schema.py`), not firmware limits. Firmware angles are int8 ±125, calibration offsets ±25° | HARDWARE.md; servo protocol notes 2026-08-30 |
| Calibration | Offsets for idx 0..15: `1,0,0,0,0,0,0,0,-1,-3,-5,-2,-6,-9,11,-2` (all 9 physical joints non-zero) | VALIDATION_RESULTS.md test 2.5, 2026-08-30; `calibration_backup_2026-09-01.txt` |
| Battery | 2S LiPo 7.4 V nominal, 1000 mAh, full ≈ 8.35 V, firmware low-power floor ≈ 6.8 V (rest + melody every 10 s). Long-press the pack's own button to power the servos | HARDWARE.md |
| Firmware | Reports `B10_251121` over the wire. **hey-laika fork** of OpenCat ESP32 (vendored in gitignored `opencat-esp32/`), flashed 2026-09-04 as `fce29da`. Banner third line `hey-laika-A2` identifies the fork | HARDWARE.md; firmware-build notes 2026-09-04 |
| Link | WebSocket `ws://192.168.0.246:81` (home router; DHCP). Max 2 clients, 40 s idle drop. Also USB CH343 on COM3 115200 8N1, BLE, classic BT | HARDWARE.md, NETWORK_API.md |
| Ultrasonic ranger | Grove one-pin, SIG on GPIO 9 (yellow lead of the UART socket cable). ~2 m window, `-1` = no echo | HARDWARE.md, SENSOR_DATA.md |
| Speaker | Grove Speaker Plus on GPIO 10, 8 kHz 8-bit PCM via LEDC PWM; its **volume pot** decides clean vs distorted | HARDWARE.md, 2026-09-04 |
| Satellite (head) | XIAO ESP32S3 Sense, own WiFi 192.168.0.189: OV2640 camera (QVGA 320×240 JPEG), PDM mic (16 kHz UDP), Grove P9813 mood LED on D2/D3 | HARDWARE.md, SENSOR_DATA.md |
| Not present | IR receiver, NeoPixel, OLED, MP3 module | HARDWARE.md |

### Verified on hardware

Newest first within a group. "Stock" = firmware `B10_251121` before the fork.

**Servo and command link**

| Fact | Date | Source |
|---|---|---|
| **All nine servos report their measured position.** `f` over USB prints one row of 9 angles (joint 0, joints 8–15) about every 248 ms. A leg swung by hand shows in its own value (joint 8: 73 → 17 → 47°); at rest each value wanders 2–3°. Straight after a move is reported done, every joint reads within 2° of the command. Harness, fork `hey-laika-A2` | 2026-11-14 | SESSION_2026-11-14.md §1 |
| **Over WiFi the angles do not come back in the reply:** `fp` returns only the echo `f` (4 of 4). The servos are read all the same, and `j` straight after returns the measured angles in whole degrees. This is what the 2026-10-25 test hit. Bare `f` then `j` gives the same read-out without the `fp` side effect listed under *Known side effects* | 2026-11-14 | SESSION_2026-11-14.md §1, §5 |
| After `f`/`fp` the firmware **overwrites its commanded angles with the measured ones**, so `j` no longer shows what was commanded | 2026-11-14 | SESSION_2026-11-14.md §1 |
| Joint 8 is the front-left hip and joint 9 the front-right hip (her own left and right). **A positive hip angle swings the paw toward her tail**; all four hips were moved +20° from 30. The knee direction seen in the same pass is disputed, see open question 13 | 2026-11-14 | Jon's eyes; SESSION_2026-11-14.md §2 (joints 10, 11, 12–15 not checked one by one) |
| `i` with all 8 leg joints, waited for: **USB** 0° 40 ms, 5° 61 ms, 10° 92 ms, 18° 122 ms, 40° 200 ms (≈ 40 ms fixed + ≈ 245°/s). **WiFi** 0° 47 ms, 5–18° 102 ms, 40° 205 ms: completion is reported in ≈ 100 ms steps, with one 512 ms stall in 48 commands. A single-joint `m` of 20° takes 0.21 s | 2026-11-14 | SESSION_2026-11-14.md §3 |
| Commands sent without waiting over USB (5° steps, 3 s): **0 lost at 5, 10 and 20 per second, 4 of 90 lost at 30 per second**. A command sent 1 ms behind another is lost every time (8 of 8): no reply, no echo | 2026-11-14 | SESSION_2026-11-14.md §3 |
| `?` answers `Bittle X`, `B10_251121`, `hey-laika-A2`: the fork is what runs | 2026-11-14 | SESSION_2026-11-14.md |
| `j` read-back returns the **commanded** angles, not measured ones: a powered-off servo still "read" the 15° it was told (but see the `f` rows above). Phantom joints 1–3 read garbage until a skill zeroes them | 2026-08-30 | VALIDATION_RESULTS.md 2.4, 2.1 |
| `fp` over WiFi through the adapter returned **no servo values** although `query("P")` in the same breath returned the battery. Explained on 2026-11-14: the reply never carries the angles (row above) | 2026-10-25 | session a867d0e4; scratchpad doc YQCvvN8v9qf2AoVLLPbm5C, rev 95; commit `afc9b26` |
| A command sent while a move is in flight is **silently dropped**: no echo, no error, no garbling. Stock firmware over USB serial | 2026-08-30 | VALIDATION_RESULTS.md 1.2 |
| The echo is a **completion** signal, not a receipt. Moves are interpolated at **≈250°/s (4.4 rad/s, ≈4 ms/°)**: 10° took 0.054 s, 30° 0.092–0.135 s, 40° 0.174 s | 2026-08-30 | VALIDATION_RESULTS.md 1.1, 2.3 |
| Skills echo a bare `k` after the skill-name line; `p` echoes uppercase `P`; line endings `\r\n`; unsolicited `X…` voice-module lines appear in the stream | 2026-08-30 | VALIDATION_RESULTS.md |
| Opening COM3 with pyserial defaults did **not** reboot the stock board. (Fork since 2026-09-04: DTR asserted = BOOT pressed, open with `dtr=False, rts=False`) | 2026-08-30 / 09-04 | VALIDATION_RESULTS.md 1.3; HARDWARE.md |
| `kwkF`/`kwkL`/`kwkR` bounded walk and closed-loop turn work; the `k` echo for parameterised gaits is **immediate**, so completion must be waited for. `kup` between bounded gaits or the next one is dropped | 2026-08-31 | firmware mount probe; CALIBRATION_2026-08-31.md |

**Motion and balance**

| Fact | Date | Source |
|---|---|---|
| **Knee direction: standing on the floor, both front knees 30 → 45 (+15°) moved the body pitch by −2.65°** (median of 5 reads before and after; nose up, since pitch is positive nose down). The simulation predicted −3.3°. So a positive knee angle moves the paw toward the tail as the simulation assumes, and the sim leg frame equals the firmware's (30 on joints 8–15 stands). Gyro balancing was off (`gb`), restored with `gB`: both commands worked over WiFi | 2026-11-29 | `POST /policy/knee-check`, `dog/app/policy_drive.py`; adapter log |
| **Over the WiFi WebSocket every firmware task takes about one ~100 ms slot, and `gp` prints a tilt line at most once per 200 ms** (imu.h `PRINT6AXIS_MIN_INTERVAL`; a sooner `gp` answers with the bare `g`). Harness, adapter-side timing: `gp` alone 14 ms median (p95 80); an 8-joint `I` move of 5 or 10 degrees 102 ms, of 18 degrees 102 ms with occasional 204 and 510 ms; a `gp` straight after a move another ~100 ms (one tick 199 ms median). **A move and a `gp` in one WebSocket frame (`commands: [move, gp]`) takes 100 ms (p95 104)**, and about every second reply carries the tilt line. Cost of the old separate read: the first floor walk ran at 5 Hz | 2026-11-29 | timing scripts run in the adapter container; `dog/app/bittle_controller.py` `move_joints_and_read` |
| **Floor, standing, firmware balancing off: loaded timing equals unloaded.** One move+`gp` frame took 102 ms median (90-95% inside one slot, 2-10% stalls of 400-717 ms) at steps of 4, 8 and 12 degrees on all eight joints, and 4-18 degrees in the harness. The 0.18-0.21 s steps of the walk trials were stalls, not a slower servo | 2026-11-29 | timing scripts in the adapter container, adapter stopped so there was one client |
| **She is dynamically tippy with balancing off.** Crouch-and-rise commands of +-4 / +-8 degrees on all joints at 10 Hz swung her pitch with std 3.5 / 4.7 degrees (range -6..+4 / -11..+4) and roll with std 1.7 / 2.6; at +-12 she went over. Standing still: pitch std 0.5, roll std 1.2. The old simulated dog moved 0.2 degrees (or flipped at grip 0.7 or more); a dog 2-3x heavier with servo torque x0.25-0.4 matches the pitch swing, the sim's roll (std 0.1-0.6) does not. Traces: `floor_traces.json` of that session | 2026-11-29 | stand-still tests; fit in `sim/walk_config.toml` header |
| **A second WebSocket client that times out can wedge the firmware's web server**: ping answered but port 81 accepted and dropped connections for about 6 minutes until the pack was power-cycled. Use ONE client when testing (stop the adapter first) | 2026-11-29 | adapter log, `Test-NetConnection` |
| **CORRECTED 2026-11-30 (later that day): not a measurement of continuous firmware walking.** A bare `kwkF` is ONE bounded gait cycle (about 1.5 s, 10-11 cm) and `kwkF n` is n cycles; a sent `kwkF n` holds the link until the gait is done, so no tilt read (`gp`) can be taken DURING a longer gait and not even the firmware's abort ends it early. The numbers in this row came from a bare `kwkF` followed by 8 s of `gp`, so most of the window was after the cycle. Do not use them as the continuous-walk yardstick; the claim that walk17 matches her firmware walk is NOT established. Original row: **The firmware walk (`kwkF`) on the wood floor is not dead level: she rocks side to side.** `gp` at about 5 Hz for 8 s: standing still pitch -2.8 / roll -1.1 (tilt 3.0 deg, wobble 1.1); walking with gyro balance on pitch std 3.2 (range -7..+4), roll std 5.3 (-9..+8), mean tilt 5.9 deg, max 9.4; balance off pitch std 2.9, roll std 5.1 (-8..+13), mean tilt 5.4, max 16.9. She never tipped either way. This is the real "level back" yardstick for the policy rewards (walk16 raised tilt/rock/jerk penalties) | 2026-11-30 | `fwwalk.py` run in the adapter container; traces `fwwalk_traces.json` in the job tmp |
| **Firmware walk timing and stopping (plastic mat, 2026-11-30):** `send_command("kwkF n")` returns only after the gait has finished, about 1.55 s per cycle (`kwkF 4` held it 6.2 s; the navigator's 1.3 s per cycle plus 0.8 s was too short a model). While it runs, a tilt read hangs until the end and the firmware's abort does not stop it either (a 6-cycle walk with STOP sent 2.6 s in still ran its full 9.3 s). The walk demo page therefore plays the default `kwkF` once (Jon's decision: no timer, no STOP, it plays out); three back-to-back `kwkF 2` bursts also all ran without a `kup` between them, so bursts are possible if an interruptible walk is ever wanted | 2026-11-30 | `firmware_walk.py`, adapter timing runs |
| **walk16 (policy drive, 10 s limit) on the floor: stays up on wood, flips on carpet.** Wood, two runs: upright for the whole 10 s, pitch std 2.5, roll std 6.1-6.4 (range -17..+11 and -27..+5), mean tilt 6.2-7.3, (comparison with the firmware walk withdrawn, see the row above); the loop ran at about 10 Hz with 0-6 stalls over 0.3 s. Carpet: roll swing grew each cycle (-7, +6, -6, -14, -24) and she flipped at 2.05 s (roll -86, pitch -178), safety stop laid her down. Jon's reading: the lower friction of the wood lets her paws slide and absorbs the body's jiggle. In the sim walk16's mean tilt rises with grip (0.4: 6.1 deg, 0.7: 9.0, 1.0: 11.0) but the sim never flips her, so it underestimates tipping. The adapter refuses to start when she reads over 20 deg off level (twice read about +-50 deg after she was moved) and a firmware `flipped` report from lifting her triggers the safety recovery, which interrupts a drive | 2026-11-30 | adapter drive trials, `trial16_*.json` in the job tmp; sim grip sweep |
| **First walk with the walk14 policy on the floor failed: she flipped over about 3 s in.** The loop ran at **0.18–0.21 s per step (about 5 Hz), not the 0.1 s the policy was trained at**, 5 of 19 tilt reads got no answer, roll swung ±15° before the flip, and the firmware reported `EXCEPTION_REPORT flipped` (pitch 134°, roll 73°). The drive's tip-over stop then lay her down and `gB` restored balancing. Jon's eyes: she staggered and jiggled on every pace before falling. Cause not isolated: half rate and gyro off are both candidates | 2026-11-29 | policy frames and adapter log of that run; see WALKING_POLICY.md |

| Stride **0.112 m per gait cycle** (first cycle 0.10 m), under 2% residual; rightward heading drift ≈ 2.5–3°/cycle. Turns are **arcs, never pivots** (R ≈ 0.33 m at 90°). Yaw left = +, right = −, unwrapped. Gym mat, 1×1 m grid | 2026-08-31 | CALIBRATION_2026-08-31.md |
| Fresh-pack turns overshoot (+38° at 7.5 V vs −3% on a drained pack): stamp measurements with the `P` voltage | 2026-08-31 | calibration notes |
| `ksit` declares an expected body pitch of **−30°** (`skill.h:80`). Exceptions per sit: harness + hardware on hind legs, gyro on **5**; harness, legs free, gyro on **65**; gyro off **0**; **floor, gyro on 0**. A harness holds her level, so the gyro corrects forever. On the floor sit and `krest` settle cleanly. The sit's rear-hip arc reaches ≈105° (rear hips read 103/102) | 2026-10-25 | session a867d0e4; commit `84bb3dc` |
| Extra hardware Jon had mounted on the hind legs blocked their range; it now sits on her back | 2026-10-25 | scratchpad rev 80 (Jon) |
| Stock firmware: a mat edge = drop → firmware auto-flip recovery fires and invalidated 3 calibration runs; keep ≥60 cm margin (the fork has reflexes off by default) | 2026-08-31 | calibration notes |
| After handling, IMU gyro drifted 2.5–4°/s. Fix: `d` (rest + shut servos), wait 6 s, `gci`, hands off: stable to ±0.3° | 2026-08-31 | firmware-reset notes |

**Power and board**

| Fact | Date | Source |
|---|---|---|
| With the pack switched off and USB connected the board reads `Voltage: 2.21 V` and prints `Low power … The robot won't move. Long-press the battery's button to turn it on!`. Queries (`?`, `j`, `gp`) still answer. A 50-minute harness session took the pack from 7.9 V to 7.7 V | 2026-11-14 | SESSION_2026-11-14.md §5 |
| USB-only power (no battery) causes brownout resets and endless flakiness: always attach and switch on the pack for serial work | 2026-08-31 | firmware-reset notes |
| Boot takes 15–20 s; wait for `Ready!`. The first skill after boot can take > 8 s | 2026-08-31 | firmware-reset / WiFi notes |
| Holding the BOOT button ≥ 10 s while the firmware runs **wipes the WiFi credentials** (happened twice) | 2026-08-31 | firmware-reset notes |
| The BiBoard's CH343 has DTR wired to BOOT and RTS **not** wired to EN: flashing needs the owner to hold BOOT and tap Reset | 2026-09-04 | firmware-build notes |
| The voice module injected idle animations (e.g. `kpd`); `Xa` silences it persistently | 2026-08-31 | firmware-reset notes |

**Sensors and satellite**

| Fact | Date | Source |
|---|---|---|
| Ranger: 0 misses in 120 reads on a stationary target; ~50–90 ms round trip over WiFi; misses come in bursts on moving targets; the nearest thing in the beam wins (a leg, the floor) | 2026-09-03 | SENSOR_DATA.md |
| One `gp` tilt read takes **25 ms over USB** (24–42, 20 of 20) and **14 ms over raw WiFi** (11–116, 25 of 25). The `gP` stream gives **exactly 5 lines per second** (200 ms apart), so polling is faster than streaming | 2026-11-14 | SESSION_2026-11-14.md §4 |
| Tilt read + 5° command for all 8 leg joints, each waited for, in a loop: **107 ms over USB (9.3 per second), 102 ms over WiFi (9.8 per second)**, with WiFi stalls up to 0.5 s. Harness, legs unloaded | 2026-11-14 | SESSION_2026-11-14.md §4 |
| **Tilt signs: pitch is positive nose down, roll is negative right side down** (positive left side down). Level in the harness she reads pitch −0.1°, roll −1.9°; nose down +11.4° pitch (`ax` +1.98); right side down −19.5° roll (`ay` −3.38) | 2026-11-14 | Jon tilted the harness with a box; SESSION_2026-11-14.md §4 |
| Standing still, pitch and roll scatter by **0.10° (std)** over 100 reads; angles are printed to 0.1°. Yaw moved from −160.9 to −474.4 in about 45 minutes without her leaving the harness: not a stable heading over that time | 2026-11-14 | SESSION_2026-11-14.md §4 |
| `gp` returns `ICM: ax ay az yaw pitch roll` (**angles, not rates**); yaw is unwrapped; polling during gaits is safe; one `gp` cost ≈0.2 s through the adapter on stock firmware (see the 2026-11-14 row for the fork) | 2026-08-31 | SPATIAL_MVP_REVIEW.md; CALIBRATION_2026-08-31.md |
| Satellite camera needs the ESP-IDF `driver/i2s.h` mic driver: with Arduino's `I2S.h` the camera returns NULL | 2026-09-03 | satellite notes |
| Satellite LED must take 3V3, **never the 5 V socket** (stuck pure white) and use the LED's IN port | 2026-09-04 | HARDWARE.md |
| Satellite mic mute `/mic?on=0\|1`: packets froze while muted, camera kept returning frames in both states | 2026-11-08 | session db7c8be6 |
| RSSI: satellite −84..−90 dBm vs BiBoard −61 dBm to the same router | 2026-09-05 | HARDWARE.md |
| The camera is mounted upside down on the head; the satellite firmware asks for `vflip`+`hmirror` (commit `73432a0`) | 2026-10-25 | session a867d0e4 |

### Open questions

1. **Servo feedback: answered on 2026-11-14** (it works; see *Verified on hardware*). Still open: no published specification for the "P2S" servo, and whether the adapter should expose `fp` + `j`. **Jon ruled NO REFLASH (2026-10-25)**; that ruling stands.
2. **Does the fork still drop commands? Partly answered on 2026-11-14** for USB serial: a command 1 ms behind another is lost; commands 50 ms apart are all answered. Not tested: the same over WiFi, where the fork has a bounded task queue, and spacings between 1 and 33 ms.
3. **Command rate and tilt rate while walking on the floor**: not measured. The 2026-11-14 figures are from the harness with unloaded legs.
4. **Servo torque, Laika's mass, paw friction**: not measured. Jon's kitchen scale had no battery on 2026-11-14, so she is still unweighed. From product pages only (not a measurement): robot 265–290 g, plus about 35–40 g of listed add-ons (satellite ≈ 5 g, speaker 12 g, ranger 13–17 g, LED ≈ 5 g), plus cables and printed mounts of unknown weight: roughly 315–370 g.
5. **Battery drop of 88.4% → 74.8% in a few minutes while she held a sit in the harness (2026-10-25).** The "servos carry her weight" explanation was wrong (the harness supports her). Cause unknown, parked by Jon. If it recurs, compare before/after a hold with the gyro on vs off and servos released.
6. **Not checked one by one against the servo map:** joints 10, 11 and 12–15 (pitch and roll signs were settled on 2026-11-14). Yaw sign was last checked on 2026-08-31 (left = positive).
7. **Camera orientation after the 2026-11-08 satellite reflash**: assumed fixed, not re-checked.
8. **Flash mode.** The 2026-08-31 notes say DIO (QIO = boot loop on this ESP32-U4WDH); the 2026-09-04 recipe compiles with `FlashMode=qio` and flashes with `--flash_mode keep`. Reconcile before the next flash.
9. Eyes-on checks still PENDING from 2026-08-30: `p` limp→stiff cycle, hand-moving the head while passive.
10. **Whole-degree servo targets**: follows from the int8 angle protocol, but no dated test on Laika shows what a fractional target does.
11. **Camera field of view**: not calibrated (the Fly View sidecar uses a 65° default).
13. **ANSWERED 2026-11-29 (see *Verified on hardware*): a positive knee angle behaves as in the simulation.** The text below is the older doubt, kept for the record. On 2026-11-14 Jon saw the knees go "toward the head" for +20° from 30, in the same pass in which his reported leg order turned out wrong. The leg geometry says the opposite: with the firmware's own stand (30/30) and rest (75/−55) angles the simulated leg stands with the paw under the hip and folds compactly only if a positive knee angle moves the paw toward the tail and down. Unresolved. A check that needs no eyes: standing on the floor, add +20° to both front knees and read the pitch; nose up means the front legs got longer (paw toward the tail).
12. **Satellite current draw**: not measured by us (`satellite/README.md` quotes ≈ 340 mA WiFi bursts and up to 60 mA for the LED as design figures).

### Known side effects

- **`f` / `fp` / `fP` switch every servo to soft and turn gyro balancing off** (firmware `f` handler: `setServoP(P_SOFT)`, `gyroBalanceQ = false`). Never use it mid-walk; whoever sends it must restore stiffness (any indexed joint move such as `m 0 0` does) and the gyro. Observed 2026-10-25 and 2026-11-14 (legs limp enough to swing by hand). Plain `f` keeps printing until another command arrives.
- **After a one-shot `fp`, later leg commands can be echoed without the legs moving.** On 2026-11-14 an `i` for all eight leg joints was acknowledged in 0.2 s, three joints kept their old commanded value and a position read showed no leg had moved. A bare `f` followed by any other command (`j`) fixed it, and the same `i` then worked. To read positions over WiFi use bare `f` then `j`, not `fp`; after any `fp`, send `f` + `j` before trusting a move (SESSION_2026-11-14.md §5).
- `g` **toggles** the gyro and the firmware cannot report its state, so the adapter tracks the intended state (`gyroOn`). Gyro off also disables fall, knock and free-fall protection: fine on a stand, dangerous on the floor.
- `gc` (IMU calibration) blocks the firmware ~15 s; `!` factory reset then prompts `Y/n` on serial and waits; `c`/calibration mode disables the gyro until `a` aborts.
- `d` rests and releases all servos; `z` random mode causes unsolicited motion.
- Low battery forces rest and plays a melody every 10 s. Power-saver forces `krest` after 60 s idle.
- Enabling the `XC` camera module turns the IMU off (from source, unverified).
- Falling over or being lifted triggers firmware reflexes; the fork keeps them behind `gR/gr`, default off.

### Pointers

- Harness session of 2026-11-14 (servo feedback, timing, tilt sensor) with raw transcripts: `orchestrator/docs/robot/SESSION_2026-11-14.md`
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
- **The arbiter queue is behavior-grained, not action-grained.** Fruitfly and
  `navigate` each submit ONE long-running generator, so per-decision detail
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
