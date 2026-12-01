"""Flask API for one Bittle robot instance.

This service is the hardware/AI adapter for exactly ONE robot, identified by
Config.ROBOT_ID. All robot routes are scoped as /api/robots/<robot_id>/... and
validate that the id in the URL matches this instance — the Java orchestrator
addresses fleet members by routing to the right service.

There is no UI here; the orchestrator serves the frontend.
"""
import logging
import os
import threading
import time
from datetime import datetime, timezone
from wave import Error as wave_error
from functools import wraps

from flask import Flask, g, jsonify, request
from flask_cors import CORS

from pathlib import Path

from app.action_executor import execute_action
from app.bittle_controller import create_bittle_controller
from app.choreography import ChoreographyLibrary
from app.action_feed import ActionFeed
from app.arbiter import Arbiter
from app.behavior_store import (PRIORITY_AGENT, PRIORITY_LIFECYCLE,
                                PRIORITY_MANUAL, BehaviorStore)
from app.conversation import ConversationService, InfoTool, battery_sentence
from app.power_saver import PowerSaver
from app.ears import EarsService, build_transcriber
from app.event_binder import EventBinder
from app.fruitfly_drive import FruitflyDriveService
from app.eyes import EyesService, build_detector
from app.mode import ModeService
from app.mood import MoodService
from app.mouth import MouthService
from app.ranger import RangerService
from app.satellite import SatelliteClient, SatelliteError
from app.gait_learner import GaitLearner
from app.leash import LeashService
from app.metrics import instrument_controller, metrics
from app.voice import (BEEP_PATTERNS, TtsNotConfiguredError, ollama_health,
                       play_beep, query_ollama, save_tts_audio,
                       synthesize_speech)
from app.config import Config
from app.models import init_db
from app.personality_engine import MissingCredentialsError, PersonalityEngine
from app.firmware_walk import FirmwareWalkService, WalkRefused
from app.policy import PolicyService, PolicyUnavailable, list_models
from app.policy_drive import DriveRefused, PolicyDriveService
from app.poll_policy import PollPolicy
from app.power import PowerTracker
from app.robot_schema import SERVO_LIMITS, build_schema
from app.senses import SensesService
from app.map_builder import MapBuilder
from app.nav_errors import ErrorHandler, ErrorState
from app.navigator import NavigationRefused, NavigationService
from app.occupancy import OccupancyGrid, FREE, OCCUPIED, UNKNOWN
from app.path_planner import PathPlanner
from app.sensor_log import ActionLog, SensorLog, readings_csv

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

app = Flask(__name__)
CORS(app)

init_db()
bittle = create_bittle_controller()
metrics.init()
instrument_controller(bittle)
# Behavior framework: single arbiter owns all motion; lifecycle events
# (online/idle/battery/exception) flow through stored bindings. Wired
# BEFORE the first connect so startup counts as a came-online event.
behavior_store = BehaviorStore()
behavior_store.init()
# Per-step action feed (action_feed.py): the run log records one row per
# submission, so a continuous generator's individual decisions — every
# Fruitfly burst, every leg of a route — are invisible there. The arbiter
# pushes each dispatched step here instead, tagged by what generated it.
action_feed = ActionFeed()
arbiter = Arbiter(bittle, behavior_store, action_feed=action_feed)
# Adaptive polling: idle postures (rest/sit/lie) stretch dog-facing pings.
poll_policy = PollPolicy()
bittle.telemetry_ttl = poll_policy.telemetry_ttl
event_binder = EventBinder(arbiter, behavior_store, bittle,
                           battery_poll_s=poll_policy.battery_interval)
bittle.on_online = event_binder.on_online
bittle.on_output_line = event_binder.handle_output_line
# Proximity leash: consumes the firmware's event_rssi push; zone changes
# become leash.* events through the ordinary bindings.
leash = LeashService(bittle, event_binder)
# Senses layer: always-on odometry shadow + opportunistic WiFi sniffer.
# Away mode (leash enabled) suppresses sniffing — hotspot scans don't belong
# in the home map.
# Away mode (leash on) suppresses home-map sniffing — except for the rich
# mock, a GUI fixture that should produce BOTH leash and fingerprint data.
senses = SensesService(
    bittle, is_away=lambda: leash.enabled and not Config.MOCK_RICH)
senses.instrument(bittle)
senses.init()
# Walking policy: reads the tilt sensor and records what the trained policy would
# do. It is handed ONLY the sensor read, never the arbiter or the controller.
policy = PolicyService(Config.WALK_POLICY_DIR, senses.read_orientation)
# ...until the console's "Walk" toggle: policy_drive.py then submits its targets through the arbiter
# (manual priority, cause "policy"). `autonomous` is defined further down; looked up when asked.
policy_drive = PolicyDriveService(
    arbiter, bittle, policy, senses.read_orientation,
    config={"maxDurationS": Config.POLICY_MAX_DURATION_S, "minBatteryPct": Config.POLICY_MIN_BATTERY_PCT},
    blocked_by=lambda: ("the adapter's own autonomous loop is running; stop it first"
                        if autonomous.running else
                        "the firmware walk is running; stop it first" if firmware_walk.active else None),
    log=lambda kind, message: log_activity(kind, message))
# The firmware's own `kwkF` walk for a set number of seconds, through the arbiter (the walk demo page's left button).
firmware_walk = FirmwareWalkService(
    arbiter,
    blocked_by=lambda: ("the adapter's own autonomous loop is running; stop it first" if autonomous.running else
                        "the walking policy is driving; stop it first" if policy_drive.active else None),
    log=lambda kind, message: log_activity(kind, message))
# Power sessions: snapshot stats at power-on/off for battery-health trends
# and runtime prediction.
power = PowerTracker(bittle)
power.init()
# Ears: the XIAO satellite's microphone stream -> transcripts -> voice.phrase.
ears = EarsService(event_binder, transcriber=build_transcriber(Config.WHISPER_MODEL),
                   wake_transcriber=(build_transcriber(Config.WHISPER_WAKE_MODEL)
                                     if Config.WHISPER_WAKE_MODEL not in ("", Config.WHISPER_MODEL)
                                     else None),
                   sample_rate=Config.EARS_SAMPLE_RATE,
                   udp_port=Config.EARS_UDP_PORT,
                   wake_phrase=Config.WAKE_PHRASE,
                   energy_floor=Config.EARS_ENERGY_FLOOR,
                   silence_s=Config.EARS_SILENCE_S)
if Config.EARS_ENABLED:
    ears.init()
# Mouth: host TTS -> 8 kHz PCM -> firmware PWM on the Grove Speaker Plus.
mouth = MouthService(bittle, Config.SPEAKER_PIN, feed=action_feed)
mouth.init()
# Everything she plays mutes the microphone for its whole length plus a tail, from the first moment.
mouth.on_play = lambda seconds: ears.mute(seconds + 0.8)
# Ultrasonic ranger on the UART socket: throttled one-shot reads.
ranger = RangerService(bittle, Config.ULTRASONIC_PIN)
# Satellite (camera + mood light) over HTTP; eyes and mood are inert
# without SATELLITE_HOST.
satellite = SatelliteClient(Config.SATELLITE_HOST, Config.SATELLITE_TIMEOUT_S)
ears.satellite = satellite   # built before `satellite` exists; wired here instead
eyes = EyesService(satellite, event_binder,
                   detector=build_detector(Config.EYES_MODEL, Config.EYES_CONFIDENCE),
                   fps=Config.EYES_FPS, enabled=Config.EYES_ENABLED)
eyes.init()
mood = MoodService(satellite, enabled=Config.MOOD_ENABLED)
mood.init()
event_binder.listeners.append(mood.on_event)
# Conversation: wake -> sit and listen -> LLM router -> behavior and/or speech.
def _battery_reading() -> dict:
    try:
        battery = bittle.get_telemetry().get("battery")
    except Exception:
        battery = None
    summary = power.summary()
    return {"battery": battery, "minutesLeft": summary.get("predictedMinutesLeft")}


conversation = ConversationService(
    ears, mood, mouth, event_binder, behavior_store,
    info_tools=[InfoTool("battery", "say the battery level and how long it will last",
                         lambda: battery_sentence(_battery_reading),
                         keywords=r"\bbatter(y|ies)\b|\bcharge\b|\bpower level\b"),
                # "Hey Laika, introduce yourself". The keyword pattern answers
                # it without the LLM, so the demo says the same words every
                # time; the LLM can still pick the tool for phrasings it misses.
                InfoTool("introduce", "introduce yourself: say who you are and what you can do",
                         lambda: conversation.introduction,
                         keywords=r"introduce (your ?self|her ?self)|tell (me|us) about your ?self"
                                  r"|\bwho are you\b|\bwhat are you\b")],
    llm=lambda prompt, system, as_json: query_ollama(prompt, system=system,
                                                     format_json=as_json, max_tokens=160,
                                                     temperature=0.2),
    beep=lambda pattern: play_beep(bittle, pattern),
    enabled=Config.CONVERSATION_ENABLED, listen_s=Config.CONVERSATION_LISTEN_S,
    reply_chars=Config.CONVERSATION_REPLY_CHARS)
conversation.init()
# Battery saver: eco / doze / critical tiers from battery level and quiet time.
power_saver = PowerSaver(
    event_binder, eyes, mood, senses,
    battery_reader=lambda: _battery_reading().get("battery"),
    idle_seconds=event_binder.idle_seconds,
    speak=lambda text: mouth.say(text) if mouth.enabled else None,
    enabled=Config.POWER_SAVER_ENABLED,
    ranger=ranger, motion_at=lambda: bittle.last_motion_at)
power_saver.init()
conversation.motion_allowed = power_saver.motion_allowed
# Navigation (docs/design/NAVIGATION_PHASE1.md): occupancy grid, the sensor
# loop with the reactive stop, click-to-go routes, sonar sweeps, and the
# two-tier errors that end in the error state asking a human.
nav_grid = OccupancyGrid(Config.NAV_GRID_RES_M)
nav_builder = MapBuilder(nav_grid)
nav_planner = PathPlanner(nav_grid)
nav_errors = ErrorHandler()
nav_error_state = ErrorState(
    arbiter, mood=mood, handler=nav_errors, trigger=event_binder.trigger,
    speak=(lambda text: mouth.say(text)) if Config.NAV_SPEAK else None)
navigation = NavigationService(
    bittle, arbiter, senses, ranger, nav_grid, nav_builder, nav_planner,
    SensorLog(), ActionLog(), nav_errors, nav_error_state,
    trigger=event_binder.trigger,
    config={"stopCm": Config.NAV_STOP_CM, "sensorHz": Config.NAV_SENSOR_HZ,
            "rangerOnHead": Config.NAV_RANGER_ON_HEAD,
            "alwaysSample": Config.NAV_ALWAYS_SAMPLE},
    battery_reader=lambda: _battery_reading().get("battery"),
    is_away=lambda: leash.enabled and not Config.MOCK_RICH)
navigation.instrument(bittle)
if Config.NAV_ENABLED:
    navigation.init()
# Fruitfly's connectome bridge (PERSONALITY_MODES_BRIEF.md §6.3, F2): polls
# the live sim (a separate dog/fruitfly/server.py process) and submits one
# short gait burst per decoded command at `agent` priority. Started/stopped
# by mode switches.
fruitfly_drive = FruitflyDriveService(
    arbiter, Config.FRUITFLY_SIM_URL, gf_url=Config.FRUITFLY_GF_URL,
    trigger=event_binder.trigger,
    config={"burstS": Config.FRUITFLY_BURST_S,
            "gfCooldownS": Config.FRUITFLY_GF_COOLDOWN_S})
# Personality modes (docs/design/PERSONALITY_MODES_BRIEF.md): the
# orchestrator owns the mode itself and pushes changes here; this mirror
# flips conversation/eyes/arbiter on the adapter side.
mode = ModeService(arbiter, conversation, eyes, event_binder, behavior_store,
                   fruitfly_drive=fruitfly_drive)


def _fan_out_event_frame(frame: dict) -> None:
    """Single dispatch point for unsolicited firmware event frames
    (event_rssi, event_us, event_exception, ...)."""
    leash.handle_event_frame(frame)
    kind = frame.get("type")
    if kind == "event_rssi":
        metrics.inc("ws.event_rssi")
    elif kind == "event_exception":
        # hey-laika firmware pushes IMU exceptions even while idle (the
        # EXCEPTION_REPORT line only rides along inside task results).
        metrics.inc("ws.event_exception")
        name = str(frame.get("name") or frame.get("code") or "?").lower()
        event_binder.handle_output_line(f"EXCEPTION_REPORT {name}")


class BadParam(ValueError):
    """A request parameter failed validation; becomes a 400."""


def _num_param(data: dict, key: str, default, lo=None, hi=None, kind=int):
    """Parse a numeric JSON field with bounds; raises BadParam on junk."""
    raw = data.get(key)
    if raw is None or raw == "":
        return default
    try:
        value = kind(raw)
    except (TypeError, ValueError):
        raise BadParam(f"'{key}' must be a {kind.__name__}")
    if lo is not None and value < lo:
        raise BadParam(f"'{key}' must be >= {lo}")
    if hi is not None and value > hi:
        raise BadParam(f"'{key}' must be <= {hi}")
    return value


@app.errorhandler(BadParam)
def _bad_param(exc):
    return jsonify({"error": "bad_request", "message": str(exc)}), 400


def _observe_for_poll_policy(original_send):
    def wrapped(command: str) -> bool:
        ok = original_send(command)
        if ok:
            poll_policy.observe_command(command)
            power_saver.note_activity("command")
        return ok
    return wrapped


bittle.send_command = _observe_for_poll_policy(bittle.send_command)


if hasattr(bittle, "on_event_frame"):
    bittle.on_event_frame = _fan_out_event_frame
if Config.MOCK_RICH:
    leash.set_enabled(True)  # GUI fixture: live zone data out of the box
# Env toggles are authoritative only when explicitly set; otherwise the DB
# (Behavior Lab edits) owns the enabled flags across restarts.
if "GREETING_ENABLED" in os.environ:
    behavior_store.set_binding_enabled("robot.online", "startup_greeting",
                                       Config.GREETING_ENABLED)
if "IDLE_ENABLED" in os.environ:
    behavior_store.set_binding_enabled("idle.timeout", "idle_sit",
                                       Config.IDLE_ENABLED)
    behavior_store.set_binding_enabled("idle.timeout", "idle_rest",
                                       Config.IDLE_ENABLED)
event_binder.start()
bittle.connect()
choreography = ChoreographyLibrary()
personality = PersonalityEngine()
gait_learner = GaitLearner(bittle)

# In-memory state surfaced to the orchestrator UI
_started_at = time.time()
_display_content = {"type": "text", "value": "Hello! I'm Bittle 🐕", "updatedAt": None}
_activity_log: list[dict] = []
_activity_lock = threading.Lock()


def log_activity(kind: str, message: str, feed: bool = True) -> None:
    with _activity_lock:
        _activity_log.append({
            "kind": kind,
            "message": message,
            "at": datetime.now(timezone.utc).isoformat(),
        })
        del _activity_log[:-100]
    # The console's Actions tab reads the action feed, not this list, so
    # lifecycle messages have to land there too or they vanish from the UI.
    # /activity stays for anything still polling it. `feed=False` is for
    # callers whose act already landed there (the mouth writes its own
    # SPEECH/SOUND entry), so one utterance doesn't show twice.
    if feed:
        action_feed.note(kind.upper(), message)


def set_display(value: str, content_type: str = "text") -> None:
    _display_content.update({
        "type": content_type,
        "value": value,
        "updatedAt": datetime.now(timezone.utc).isoformat(),
    })


def execute_animation(name: str) -> bool:
    frames = choreography.build_command_sequence(name)
    if not frames:
        return False
    for frame in frames:
        if not bittle.send_command(frame.command):
            logger.warning("Animation %s aborted: %s not acknowledged",
                           name, frame.command)
            return False
        # In mock mode don't actually sleep full durations; keep responses snappy.
        time.sleep(0.05 if Config.MOCK_MODE else frame.duration)
    personality.apply_behavior_effects(name)
    return True


class AutonomousLoop:
    def __init__(self):
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        if self.running:
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        log_activity("autonomous", "Autonomous mode started")
        return True

    def stop(self) -> bool:
        if not self.running:
            return False
        self._stop.set()
        self._thread.join(timeout=3)
        log_activity("autonomous", "Autonomous mode stopped")
        return True

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                personality.tick()
                decision = personality.get_next_behavior(choreography.names())
                source = decision.get("source", "mock")
                log_activity("behavior",
                             f"[{source}] {decision['behavior']}: {decision['reason']}")
                set_display(f"{decision['behavior']} — {decision['reason']}")
                execute_animation(decision["behavior"])
            except MissingCredentialsError as exc:
                # Credentials won't fix themselves mid-loop — halt instead of
                # failing every interval.
                logger.error("Autonomous mode halted: %s", exc)
                log_activity("error", f"Autonomous mode halted: {exc}")
                set_display("Missing credentials — check ANTHROPIC_API_KEY in .env")
                self._stop.set()
                break
            except Exception:
                logger.exception("Autonomous loop iteration failed")
            self._stop.wait(Config.AUTONOMOUS_INTERVAL)


autonomous = AutonomousLoop()


def robot_scoped(fn):
    """Reject requests addressed to a robot this instance doesn't serve."""
    @wraps(fn)
    def wrapper(robot_id: str, *args, **kwargs):
        if robot_id != Config.ROBOT_ID:
            return jsonify({
                "error": "unknown_robot",
                "message": (f"Robot '{robot_id}' is not served here; "
                            f"this service handles '{Config.ROBOT_ID}'."),
            }), 404
        return fn(robot_id, *args, **kwargs)
    return wrapper


@app.errorhandler(MissingCredentialsError)
def handle_missing_credentials(exc):
    return jsonify({"error": "missing_credentials", "message": str(exc)}), 503


# ---------- Health (unscoped — used by Docker/orchestrator probes) ----------

# ---------- Metrics ----------

@app.before_request
def _metrics_start():
    g.metrics_t0 = time.time()


@app.after_request
def _metrics_end(response):
    start = getattr(g, "metrics_t0", None)
    # The rule is the route TEMPLATE (/api/robots/<robot_id>/...), so
    # cardinality stays bounded. /metrics itself is excluded — the
    # orchestrator polls it and would inflate its own numbers.
    if start is not None and request.url_rule and \
            request.url_rule.rule != "/metrics":
        key = f"http.{request.method} {request.url_rule.rule}"
        metrics.observe(key, (time.time() - start) * 1000.0,
                        ok=response.status_code < 500)
    return response


@app.get("/metrics")
def metrics_snapshot():
    # Battery rides along as a gauge: served from the controller's 40s
    # telemetry cache (no extra robot traffic), persisted forever by the
    # orchestrator's hourly rollups -> long-term discharge history.
    try:
        battery = bittle.get_telemetry().get("battery")
    except Exception:
        battery = None
    return jsonify({"robotId": Config.ROBOT_ID, "battery": battery,
                    **metrics.snapshot()})


@app.get("/api/health")
def health():
    return jsonify({
        "status": "healthy",
        "service": "bittle-python",
        "robotId": Config.ROBOT_ID,
        "environment": Config.ENVIRONMENT,
        "mockMode": Config.MOCK_MODE,
        "decisionEngine": Config.DECISION_ENGINE,
        "apiKeyConfigured": bool(Config.ANTHROPIC_API_KEY),
        "model": Config.decision_model(),
        "autonomous": autonomous.running,
    })


# ---------- Robot-scoped API ----------

@app.get("/api/robots/<robot_id>/status")
@robot_scoped
def robot_status(robot_id: str):
    hw = bittle.get_status()
    telemetry = bittle.get_telemetry()
    return jsonify({
        "robotId": robot_id,
        "connected": hw.get("connected", False),
        "mode": hw.get("mode"),
        "lastCommand": hw.get("last_command"),
        "commandsSent": hw.get("commands_sent"),
        "autonomous": autonomous.running,
        "mood": personality.get_state()["mood"],
        "battery": telemetry.get("battery"),
        "signal": telemetry.get("signal"),
        "uptimeSeconds": int(time.time() - _started_at),
        # Epoch of adapter start: the FE derives a smoothly ticking uptime
        # from this instead of re-rendering the polled integer.
        "startedAt": _started_at,
    })


@app.get("/api/robots/<robot_id>/power")
@robot_scoped
def robot_power(robot_id: str):
    return jsonify({"robotId": robot_id, **power.summary()})


@app.get("/api/robots/<robot_id>/polling")
@robot_scoped
def polling_status(robot_id: str):
    return jsonify({"robotId": robot_id, **poll_policy.status()})


@app.post("/api/robots/<robot_id>/polling")
@robot_scoped
def polling_config(robot_id: str):
    data = request.get_json(silent=True) or {}
    result = poll_policy.configure(data)
    log_activity("polling", f"poll policy updated: "
                            f"x{result['config']['idleMultiplier']} when idle")
    return jsonify({"robotId": robot_id, **result})


@app.get("/api/robots/<robot_id>/personality")
@robot_scoped
def robot_personality(robot_id: str):
    state = personality.get_state()
    return jsonify({
        "robotId": robot_id,
        "energy": state["energy"],
        "happiness": state["happiness"],
        "boredom": state["boredom"],
        "curiosity": state["curiosity"],
        "mood": state["mood"],
    })


@app.get("/api/robots/<robot_id>/behavior")
@robot_scoped
def robot_next_behavior(robot_id: str):
    decision = personality.get_next_behavior(choreography.names())
    log_activity("behavior",
                 f"[{decision.get('source', 'mock')}] {decision['behavior']}: {decision['reason']}")
    return jsonify({
        "robotId": robot_id,
        "behavior": decision["behavior"],
        "reason": decision["reason"],
        "source": decision.get("source", "mock"),
    })


@app.post("/api/robots/<robot_id>/command")
@robot_scoped
def robot_command(robot_id: str):
    data = request.get_json(silent=True) or {}
    command = data.get("command")
    if not command:
        return jsonify({"error": "bad_request", "message": "'command' is required"}), 400
    success = bittle.send_command(command)
    log_activity("command", f"Raw command: {command}")
    return jsonify({"robotId": robot_id, "command": command, "success": success})


@app.post("/api/robots/<robot_id>/interact/<interaction_type>")
@robot_scoped
def robot_interact(robot_id: str, interaction_type: str):
    try:
        state = personality.record_interaction(interaction_type)
    except ValueError as exc:
        return jsonify({"error": "bad_request", "message": str(exc)}), 400
    log_activity("interaction", f"User interaction: {interaction_type}")
    return jsonify({"robotId": robot_id, "interaction": interaction_type,
                    "personality": state})


@app.get("/api/robots/<robot_id>/choreography/list")
@robot_scoped
def robot_choreography_list(robot_id: str):
    return jsonify({"robotId": robot_id, "animations": choreography.list_animations()})


@app.post("/api/robots/<robot_id>/choreography/execute/<animation>")
@robot_scoped
def robot_choreography_execute(robot_id: str, animation: str):
    if not execute_animation(animation):
        return jsonify({"error": "not_found",
                        "message": f"Unknown animation: {animation}"}), 404
    log_activity("animation", f"Executed animation: {animation}")
    return jsonify({"robotId": robot_id, "animation": animation, "success": True})


@app.post("/api/robots/<robot_id>/autonomous/start")
@robot_scoped
def robot_autonomous_start(robot_id: str):
    changed = autonomous.start()
    return jsonify({"robotId": robot_id, "running": autonomous.running,
                    "changed": changed})


@app.post("/api/robots/<robot_id>/autonomous/stop")
@robot_scoped
def robot_autonomous_stop(robot_id: str):
    changed = autonomous.stop()
    return jsonify({"robotId": robot_id, "running": autonomous.running,
                    "changed": changed})


@app.get("/api/robots/<robot_id>/autonomous/status")
@robot_scoped
def robot_autonomous_status(robot_id: str):
    return jsonify({"robotId": robot_id, "running": autonomous.running,
                    "intervalSeconds": Config.AUTONOMOUS_INTERVAL})


@app.get("/api/robots/<robot_id>/schema")
@robot_scoped
def robot_schema(robot_id: str):
    info = bittle.get_info()
    return jsonify({
        "robotId": robot_id,
        "robotType": "bittle_x_v2",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "schema": build_schema(),
        "metadata": {
            "model": info.get("model"),
            "firmwareVersion": info.get("firmwareVersion"),
            "mode": bittle.get_status().get("mode"),
            # The orchestrator prices AI usage per model; it must know which
            # engine and model this adapter actually calls.
            "decisionEngine": Config.DECISION_ENGINE,
            "decisionModel": Config.decision_model(),
            "servoCount": len(SERVO_LIMITS),
            # Verified 2026-08-30: non-zero offsets stored in EEPROM. Do not
            # query 'c' live here — it physically moves the robot.
            "calibrated": True,
        },
    })


@app.get("/api/robots/<robot_id>/servo")
@robot_scoped
def robot_servo_read(robot_id: str):
    angles = bittle.read_joint_angles()
    if angles is None:
        return jsonify({"robotId": robot_id, "success": False,
                        "message": "Failed to read joint angles"}), 502
    return jsonify({
        "robotId": robot_id,
        "success": True,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        # Only physical joints; indices 1-7 are placeholders that report
        # garbage until a skill zeroes them.
        "joints": [{"index": i, "angle": angles[i]} for i in SERVO_LIMITS],
    })


@app.get("/api/robots/<robot_id>/posture")
@robot_scoped
def robot_posture(robot_id: str):
    """Joint angles + body tilt in one call — the GUI's 3D posture dial polls
    this instead of /servo + a separate IMU read. Angles are commanded
    targets (no servo position feedback); pitch/roll are body-frame tilt
    from the same `gp` read /mood and /senses use for yaw."""
    angles = bittle.read_joint_angles()
    orientation = senses.read_orientation()
    return jsonify({
        "robotId": robot_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "joints": (None if angles is None else
                   [{"index": i, "angle": angles[i]} for i in SERVO_LIMITS]),
        "orientation": orientation,
    })


@app.post("/api/robots/<robot_id>/servo")
@robot_scoped
def robot_servo_move(robot_id: str):
    if autonomous.running:
        return jsonify({"error": "autonomy_running",
                        "message": "Stop autonomous mode before manual servo "
                                   "control."}), 409
    data = request.get_json(silent=True) or {}
    joints = data.get("joints")
    if not isinstance(joints, list) or not joints:
        return jsonify({"error": "bad_request",
                        "message": "'joints' must be a non-empty list"}), 400
    moves: list[tuple[int, int]] = []
    clamped = False
    for joint in joints:
        try:
            index = int(joint["index"])
            angle = int(joint["angle"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "bad_request",
                            "message": "each joint needs integer 'index' and "
                                       "'angle'"}), 400
        limits = SERVO_LIMITS.get(index)
        if limits is None:
            return jsonify({"error": "bad_request",
                            "message": f"Invalid joint index {index}"}), 400
        lo, hi = limits
        safe = max(lo, min(hi, angle))
        if safe != angle:
            clamped = True
            logger.warning("Clamped joint %d: %d -> %d", index, angle, safe)
        moves.append((index, safe))
    success = bittle.move_joints(moves)
    log_activity("servo", "Servo move: " +
                 ", ".join(f"{i}->{a}°" for i, a in moves))
    return jsonify({
        "robotId": robot_id,
        "success": success,
        "clamped": clamped,
        "message": f"Moved {len(moves)} joint(s)" if success
                   else "Move failed (no completion echo)",
        "movedJoints": [{"index": i, "angle": a} for i, a in moves],
    }), (200 if success else 502)


@app.post("/api/robots/<robot_id>/execute_action")
@robot_scoped
def robot_execute_action(robot_id: str):
    """Phase 1b: the orchestrator's behavior loop drives the hardware here.

    The adapter's own autonomous loop is the deprecated old brain — running
    both would race on the servos, so this endpoint refuses while it's active.
    """
    if autonomous.running:
        return jsonify({"error": "autonomy_running",
                        "message": "Stop the adapter's autonomous loop before "
                                   "orchestrator-driven execution."}), 409
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    if not action:
        return jsonify({"error": "bad_request",
                        "message": "'action' is required"}), 400
    duration_ms = _num_param(data, "durationMs", 0, lo=0,
                             hi=Config.MAX_ACTION_DURATION_MS)
    try:
        success, actual_ms, message = execute_action(bittle, action, duration_ms)
    except KeyError:
        return jsonify({"error": "bad_request",
                        "message": f"Unknown action: {action}"}), 400
    log_activity("action", f"[orchestrator] {action}: {message}")
    return jsonify({
        "robotId": robot_id,
        "action": action,
        "success": success,
        "actualDurationMs": actual_ms,
        "message": message,
    })


# ---------- Gait learning (autonomous IMU-based calibration) ----------

@app.post("/api/robots/<robot_id>/gait/start")
@robot_scoped
def gait_start(robot_id: str):
    """Start a learning session (moves the robot in supervised batches)."""
    if autonomous.running:
        return jsonify({"error": "autonomy_running",
                        "message": "Stop the autonomous loop first."}), 409
    data = request.get_json(silent=True) or {}
    sequence = data.get("sequence")
    if sequence is not None and (not isinstance(sequence, list) or
                                 not all(isinstance(c, str) for c in sequence)):
        return jsonify({"error": "bad_request",
                        "message": "'sequence' must be a list of command "
                                   "strings"}), 400
    started = gait_learner.start(
        sequence=sequence,
        iterations=_num_param(data, "iterations", 1, lo=1,
                              hi=Config.MAX_GAIT_ITERATIONS),
        batch_size=_num_param(data, "batchSize", 2, lo=1, hi=20),
        recenter=data.get("recenter") or "manual",
        verify_every=_num_param(data, "verifyEvery", 3, lo=1, hi=100),
        arena_half_m=_num_param(data, "arenaHalfM", 0.5, lo=0.1, hi=5.0,
                                kind=float))
    if not started:
        return jsonify({"error": "busy",
                        "message": "A learning session is already running"}), 409
    log_activity("gait", "Gait learning session started")
    return jsonify({"robotId": robot_id, "started": True,
                    "status": gait_learner.get_status()})


@app.get("/api/robots/<robot_id>/gait/status")
@robot_scoped
def gait_status(robot_id: str):
    return jsonify({"robotId": robot_id, **gait_learner.get_status()})


@app.post("/api/robots/<robot_id>/gait/continue")
@robot_scoped
def gait_continue(robot_id: str):
    """Operator confirms the robot is re-centered; next batch proceeds."""
    gait_learner.confirm_recenter()
    return jsonify({"robotId": robot_id, "status": gait_learner.get_status()})


@app.post("/api/robots/<robot_id>/gait/stop")
@robot_scoped
def gait_stop(robot_id: str):
    gait_learner.stop()
    log_activity("gait", "Gait learning session stopped")
    return jsonify({"robotId": robot_id, "status": gait_learner.get_status()})


@app.get("/api/robots/<robot_id>/gait/model")
@robot_scoped
def gait_model(robot_id: str):
    return jsonify({"robotId": robot_id, **gait_learner.get_model()})


# ---------- Behavior framework (single arbiter owns all motion) ----------

@app.get("/api/robots/<robot_id>/behaviors")
@robot_scoped
def behaviors_list(robot_id: str):
    return jsonify({"robotId": robot_id,
                    "behaviors": behavior_store.behaviors()})


@app.post("/api/robots/<robot_id>/behaviors")
@robot_scoped
def behaviors_upsert(robot_id: str):
    data = request.get_json(silent=True) or {}
    if not data.get("name") or not isinstance(data.get("steps"), list):
        return jsonify({"error": "bad_request",
                        "message": "'name' and 'steps' list required"}), 400
    data["cooldownS"] = _num_param(data, "cooldownS", 0, lo=0, hi=86400)
    return jsonify(behavior_store.upsert_behavior(data))


@app.get("/api/robots/<robot_id>/behaviors/<name>")
@robot_scoped
def behaviors_get(robot_id: str, name: str):
    behavior = behavior_store.behavior(name)
    if behavior is None:
        return jsonify({"error": "not_found"}), 404
    return jsonify(behavior)


@app.get("/api/robots/<robot_id>/bindings")
@robot_scoped
def bindings_list(robot_id: str):
    return jsonify({"robotId": robot_id,
                    "bindings": behavior_store.bindings()})


@app.post("/api/robots/<robot_id>/bindings")
@robot_scoped
def bindings_upsert(robot_id: str):
    data = request.get_json(silent=True) or {}
    if not data.get("event") or not data.get("behavior"):
        return jsonify({"error": "bad_request",
                        "message": "'event' and 'behavior' required"}), 400
    data["priority"] = _num_param(data, "priority", PRIORITY_LIFECYCLE,
                                  lo=1, hi=9)
    return jsonify(behavior_store.upsert_binding(data))


# ---- Senses layer ----

@app.get("/api/robots/<robot_id>/senses")
@robot_scoped
def senses_status(robot_id: str):
    return jsonify({"robotId": robot_id, **senses.status()})


@app.get("/api/robots/<robot_id>/senses/range")
@robot_scoped
def senses_range(robot_id: str):
    """One-shot ultrasonic read. The pin defaults to ULTRASONIC_PIN (set once
    the UART-socket wiring is known); ?pin=9|10 overrides for validation."""
    pin = _num_param(request.args, "pin", Config.ULTRASONIC_PIN, lo=0, hi=48)
    if not pin:
        return jsonify({"error": "not_configured",
                        "message": "ULTRASONIC_PIN is not set"}), 409
    reading = ranger.read(pin)
    return jsonify({"robotId": robot_id, **reading,
                    "recent": ranger.status()["recent"], **ranger.stats})


@app.get("/api/robots/<robot_id>/senses/range/status")
@robot_scoped
def senses_range_status(robot_id: str):
    """Read-only, unlike /senses/range above: no firmware round trip."""
    return jsonify({"robotId": robot_id, **ranger.status()})


@app.post("/api/robots/<robot_id>/senses/range/enable")
@robot_scoped
def senses_range_enable(robot_id: str):
    ranger.gated = False
    log_activity("ranger", "Distance sensor enabled")
    return jsonify({"robotId": robot_id, **ranger.status()})


@app.post("/api/robots/<robot_id>/senses/range/disable")
@robot_scoped
def senses_range_disable(robot_id: str):
    ranger.gated = True
    log_activity("ranger", "Distance sensor disabled")
    return jsonify({"robotId": robot_id, **ranger.status()})


@app.post("/api/robots/<robot_id>/senses/enable")
@robot_scoped
def senses_enable(robot_id: str):
    senses.enabled = True
    log_activity("senses", "WiFi sniffer enabled")
    return jsonify({"robotId": robot_id, **senses.status()})


@app.post("/api/robots/<robot_id>/senses/disable")
@robot_scoped
def senses_disable(robot_id: str):
    senses.enabled = False
    log_activity("senses", "WiFi sniffer disabled")
    return jsonify({"robotId": robot_id, **senses.status()})


# ---- Mouth (host TTS -> firmware PWM -> Grove Speaker Plus) ----

@app.get("/api/robots/<robot_id>/mouth")
@robot_scoped
def mouth_status(robot_id: str):
    return jsonify({"robotId": robot_id, **mouth.status()})


@app.post("/api/robots/<robot_id>/mouth/enable")
@robot_scoped
def mouth_enable(robot_id: str):
    mouth.set_user_enabled(True)
    log_activity("mouth", "Speaker enabled")
    return jsonify({"robotId": robot_id, **mouth.status()})


@app.post("/api/robots/<robot_id>/mouth/disable")
@robot_scoped
def mouth_disable(robot_id: str):
    mouth.set_user_enabled(False)
    log_activity("mouth", "Speaker disabled")
    return jsonify({"robotId": robot_id, **mouth.status()})


@app.post("/api/robots/<robot_id>/mouth/say")
@robot_scoped
def mouth_say(robot_id: str):
    text = str((request.get_json(silent=True) or {}).get("text", "")).strip()
    if not text or len(text) > 400:
        return jsonify({"error": "bad_request",
                        "message": "'text' required (max 400 chars)"}), 400
    def flash_on_start(seconds: float) -> None:
        # Fired once the clip's real duration is known but before any chunk
        # is queued, so the LED starts with playback instead of after it —
        # play_wav() paces its chunk loop close to real time, so flashing
        # only once mouth.say() returns meant the flash landed near the end
        # of the clip, not the start.
        if mood.enabled and seconds:
            mood.flash("speaking", float(seconds))

    try:
        result = mouth.say(text, on_start=flash_on_start)
    except RuntimeError as exc:
        return _speaker_error(exc)
    except Exception as exc:
        return jsonify({"error": "tts_failed", "message": str(exc)}), 502
    log_activity("voice", f"Said: {text}", feed=False)
    return jsonify({"robotId": robot_id, **result})


def _speaker_error(exc: RuntimeError):
    """SPEAKER_PIN unset is a configuration problem; a lost acknowledgement is
    the WiFi link to the dog dropping mid-clip (2026-09-04), not config."""
    if "not acknowledged" in str(exc) or "refused" in str(exc):
        return jsonify({"error": "speaker_unreachable", "message": str(exc)}), 502
    return jsonify({"error": "not_configured", "message": str(exc)}), 409


@app.post("/api/robots/<robot_id>/mouth/wav")
@robot_scoped
def mouth_wav(robot_id: str):
    """Play an uploaded PCM WAV (multipart field 'file'); arrival-day check
    of the speaker wiring without any TTS engine."""
    upload = request.files.get("file")
    if upload is None:
        return jsonify({"error": "bad_request", "message": "upload 'file'"}), 400
    try:
        result = mouth.play_wav(upload.read(), label=upload.filename or "wav")
    except RuntimeError as exc:
        return _speaker_error(exc)
    except (wave_error, EOFError, ValueError) as exc:
        return jsonify({"error": "bad_request", "message": str(exc)}), 400
    return jsonify({"robotId": robot_id, **result})


@app.get("/api/robots/<robot_id>/mouth/sounds")
@robot_scoped
def mouth_sounds(robot_id: str):
    return jsonify({"robotId": robot_id, "sounds": mouth.sounds.names(),
                    "enabled": mouth.enabled})


@app.post("/api/robots/<robot_id>/mouth/play")
@robot_scoped
def mouth_play(robot_id: str):
    """{"sound": "positive_bark"}: a library clip on the dog's speaker."""
    name = str((request.get_json(silent=True) or {}).get("sound", "")).strip()
    if not name:
        return jsonify({"error": "bad_request", "message": "'sound' required"}), 400
    def flash_on_start(seconds: float) -> None:
        if mood.enabled and seconds:
            mood.flash("speaking", float(seconds))

    try:
        result = mouth.play_sound(name, on_start=flash_on_start)
    except KeyError as exc:
        return jsonify({"error": "bad_request", "message": str(exc.args[0])}), 400
    except RuntimeError as exc:
        return _speaker_error(exc)
    except Exception as exc:
        return jsonify({"error": "playback_failed", "message": str(exc)}), 502
    log_activity("voice", f"Played sound: {name}", feed=False)
    return jsonify({"robotId": robot_id, **result})


@app.get("/api/robots/<robot_id>/mouth/voices")
@robot_scoped
def mouth_voices(robot_id: str):
    """The voices the TTS engine offers, the current choice and the variants."""
    return jsonify({"robotId": robot_id, **mouth.voices_view()})


@app.post("/api/robots/<robot_id>/mouth/voice")
@robot_scoped
def mouth_voice_set(robot_id: str):
    """{"voice", "variant", "speed", "pitch", "preview"}: pick the speaking
    voice; preview says a sample sentence on the speaker."""
    body = request.get_json(silent=True) or {}
    try:
        view = mouth.set_voice(body.get("voice"), body.get("variant"), body.get("speed"),
                               body.get("pitch"), preview=bool(body.get("preview")))
    except ValueError as exc:
        return jsonify({"error": "bad_request", "message": str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({"error": "speaker_error", "message": str(exc)}), 502
    log_activity("voice", f"Voice set to {mouth.voice['voice']}"
                          f"{'+' + mouth.voice['variant'] if mouth.voice['variant'] else ''}")
    return jsonify({"robotId": robot_id, **view})


@app.post("/api/robots/<robot_id>/mouth/stop")
@robot_scoped
def mouth_stop(robot_id: str):
    return jsonify({"robotId": robot_id, "stopped": mouth.stop()})


# ---- Battery saver ----

@app.get("/api/robots/<robot_id>/power/saver")
@robot_scoped
def power_saver_status(robot_id: str):
    return jsonify({"robotId": robot_id, **power_saver.status()})


@app.post("/api/robots/<robot_id>/power/saver")
@robot_scoped
def power_saver_override(robot_id: str):
    """{"tier": "active"|"eco"|"doze"|"critical"} pins a tier; {"tier": null}
    returns to automatic."""
    body = request.get_json(silent=True) or {}
    try:
        status = power_saver.override(body.get("tier"))
    except ValueError as exc:
        return jsonify({"error": "bad_request", "message": str(exc)}), 400
    log_activity("power", f"Battery saver: {status['tier']}"
                          f"{' (manual)' if status['manual'] else ' (automatic)'}")
    return jsonify({"robotId": robot_id, **status})


@app.post("/api/robots/<robot_id>/power/saver/config")
@robot_scoped
def power_saver_config(robot_id: str):
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"robotId": robot_id, **power_saver.configure(body)})
    except ValueError as exc:
        return jsonify({"error": "bad_request", "message": str(exc)}), 400


# ---- Conversation ("Hey Laika" -> listen -> LLM router -> speak) ----

@app.get("/api/robots/<robot_id>/conversation")
@robot_scoped
def conversation_status(robot_id: str):
    limit = _num_param(request.args, "limit", 10, lo=1, hi=100)
    return jsonify({"robotId": robot_id, **conversation.status(),
                    "turns": conversation.turns(limit)})


@app.post("/api/robots/<robot_id>/conversation/say")
@robot_scoped
def conversation_say(robot_id: str):
    """A turn from typed text in place of the microphone (the console's
    conversation card); the same router, behaviors and speaker."""
    body = request.get_json(silent=True) or {}
    text = str(body.get("text") or "").strip()
    if not text:
        return jsonify({"error": "bad_request", "message": "'text' is required"}), 400
    status = conversation.start(text, source="text")
    log_activity("voice", f"Conversation (typed): {text[:60]}")
    return jsonify({"robotId": robot_id, **status})


@app.post("/api/robots/<robot_id>/conversation/listen")
@robot_scoped
def conversation_listen(robot_id: str):
    """Start a turn as if the wake phrase had been heard: sit, listen, answer."""
    log_activity("voice", "Conversation started from the console")
    return jsonify({"robotId": robot_id, **conversation.start(None, source="console")})


@app.post("/api/robots/<robot_id>/conversation/cancel")
@robot_scoped
def conversation_cancel(robot_id: str):
    return jsonify({"robotId": robot_id, **conversation.cancel()})


@app.get("/api/robots/<robot_id>/conversation/prompt")
@robot_scoped
def conversation_prompt(robot_id: str):
    return jsonify({"robotId": robot_id, **conversation.prompt_view()})


@app.post("/api/robots/<robot_id>/conversation/prompt")
@robot_scoped
def conversation_prompt_set(robot_id: str):
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"robotId": robot_id,
                        **conversation.set_prompt(body.get("prompt"), body.get("replyChars"))})
    except ValueError as exc:
        return jsonify({"error": "bad_request", "message": str(exc)}), 400


@app.get("/api/robots/<robot_id>/conversation/introduction")
@robot_scoped
def conversation_introduction(robot_id: str):
    return jsonify({"robotId": robot_id, **conversation.introduction_view()})


@app.post("/api/robots/<robot_id>/conversation/introduction")
@robot_scoped
def conversation_introduction_set(robot_id: str):
    """The orchestrator's push, mirroring POST /mode: Postgres owns the text,
    this is the adapter-side mirror the info tool reads."""
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"robotId": robot_id,
                        **conversation.set_introduction(body.get("introduction"))})
    except ValueError as exc:
        return jsonify({"error": "bad_request", "message": str(exc)}), 400


# ---- Ears (XIAO satellite microphone -> whisper -> voice.phrase) ----

@app.get("/api/robots/<robot_id>/ears")
@robot_scoped
def ears_status(robot_id: str):
    return jsonify({"robotId": robot_id, **ears.status()})


@app.post("/api/robots/<robot_id>/ears/enable")
@robot_scoped
def ears_enable(robot_id: str):
    ears.set_user_enabled(True)
    log_activity("ears", "Microphone enabled")
    return jsonify({"robotId": robot_id, **ears.status()})


@app.post("/api/robots/<robot_id>/ears/disable")
@robot_scoped
def ears_disable(robot_id: str):
    ears.set_user_enabled(False)
    log_activity("ears", "Microphone disabled")
    return jsonify({"robotId": robot_id, **ears.status()})


@app.get("/api/robots/<robot_id>/ears/transcripts")
@robot_scoped
def ears_transcripts(robot_id: str):
    limit = _num_param(request.args, "limit", 20, lo=1, hi=200)
    return jsonify({"robotId": robot_id, "transcripts": ears.transcripts(limit)})


@app.post("/api/robots/<robot_id>/ears/record")
@robot_scoped
def ears_record(robot_id: str):
    """Console recorder: {"seconds": 3} captures the live mic for that long,
    transcribes it and reports the wake match without firing voice.phrase."""
    body = request.get_json(silent=True) or {}
    try:
        seconds = float(body.get("seconds", 3))
    except (TypeError, ValueError):
        return jsonify({"error": "bad_request", "message": "'seconds' must be a number"}), 400
    result = ears.record(seconds)
    log_activity("voice", f"Ears recorder: {result.get('text') or 'silence'}")
    return jsonify({"robotId": robot_id, **result})


@app.get("/api/robots/<robot_id>/ears/vocabulary")
@robot_scoped
def ears_vocabulary(robot_id: str):
    return jsonify({"robotId": robot_id, **ears.vocabulary_view()})


@app.post("/api/robots/<robot_id>/ears/vocabulary")
@robot_scoped
def ears_vocabulary_set(robot_id: str):
    """{"phrases": [...]} extra text whisper is primed with; {"variants": [...]}
    extra spellings accepted as the name after a leader ("hey", "okay", ...);
    {"wakePhrase": "hey laika"} the phrase itself."""
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"robotId": robot_id,
                        **ears.set_vocabulary(body.get("phrases"), body.get("variants"),
                                              body.get("wakePhrase"))})
    except ValueError as exc:
        return jsonify({"error": "bad_request", "message": str(exc)}), 400


@app.post("/api/robots/<robot_id>/ears/clip")
@robot_scoped
def ears_clip(robot_id: str):
    """Bench test without the satellite: upload a 16-bit mono WAV (multipart
    field 'file') or pass {"path": "<server-side wav>"}; runs the whole
    pipeline synchronously and returns the transcript row."""
    import tempfile

    upload = request.files.get("file")
    if upload is not None:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            upload.save(tmp.name)
            path = tmp.name
    else:
        path = (request.get_json(silent=True) or {}).get("path")
        if not path:
            return jsonify({"error": "bad_request",
                            "message": "upload 'file' or pass 'path'"}), 400
    try:
        row = ears.feed_wav(path)
    except (ValueError, OSError, wave_error) as exc:
        return jsonify({"error": "bad_request", "message": str(exc)}), 400
    log_activity("voice", f"Ears clip: {row['text'] if row else 'silence'}")
    return jsonify({"robotId": robot_id, "transcript": row})


# ---- Satellite: eyes (camera -> YOLO -> vision.*) and mood light ----

@app.get("/api/robots/<robot_id>/satellite")
@robot_scoped
def satellite_status(robot_id: str):
    """The XIAO's own status JSON (mic, camera, packets, rssi, led)."""
    if not satellite.enabled:
        return jsonify({"error": "not_configured",
                        "message": "SATELLITE_HOST is not set"}), 409
    try:
        return jsonify({"robotId": robot_id, **satellite.info(),
                        "device": satellite.status()})
    except SatelliteError as exc:
        return jsonify({"error": "satellite_unreachable", "message": str(exc),
                        **satellite.info()}), 502


@app.get("/api/robots/<robot_id>/satellite/wifi")
@robot_scoped
def satellite_wifi_get(robot_id: str):
    if not satellite.enabled:
        return jsonify({"error": "not_configured",
                        "message": "SATELLITE_HOST is not set"}), 409
    try:
        return jsonify({"robotId": robot_id, **satellite.wifi()})
    except SatelliteError as exc:
        return jsonify({"error": "satellite_unreachable", "message": str(exc)}), 502


@app.post("/api/robots/<robot_id>/satellite/wifi")
@robot_scoped
def satellite_wifi_set(robot_id: str):
    if not satellite.enabled:
        return jsonify({"error": "not_configured",
                        "message": "SATELLITE_HOST is not set"}), 409
    data = request.get_json(silent=True) or {}
    ssid = data.get("ssid")
    if not ssid:
        return jsonify({"error": "bad_request", "message": "'ssid' is required"}), 400
    try:
        slot = int(data.get("slot", 2))
    except (TypeError, ValueError):
        return jsonify({"error": "bad_request", "message": "'slot' must be 1 or 2"}), 400
    try:
        result = satellite.set_wifi(slot, ssid, data.get("password", ""))
    except ValueError as exc:
        return jsonify({"error": "bad_request", "message": str(exc)}), 400
    except SatelliteError as exc:
        return jsonify({"error": "satellite_unreachable", "message": str(exc)}), 502
    log_activity("satellite_wifi", f"Satellite WiFi slot {slot} stored: {ssid}")
    return jsonify({"robotId": robot_id, **result})


@app.get("/api/robots/<robot_id>/eyes")
@robot_scoped
def eyes_status(robot_id: str):
    return jsonify({"robotId": robot_id, **eyes.status()})


@app.get("/api/robots/<robot_id>/eyes/snap")
@robot_scoped
def eyes_snap(robot_id: str):
    """The latest cached frame as image/jpeg (?fresh=1 fetches a new one,
    *unless* the camera is disabled: the Adapters > Camera toggle is meant
    to mean "stop pointing this at anything," not just "stop running person
    detection on it" -- ?fresh=1 bypassing that would let any caller (the
    fly-brain-loom sidecars, in practice) keep pulling real images off the
    satellite after the GUI says it's off. Disabled callers still get
    whatever frame was already cached before it was turned off."""
    if request.args.get("fresh") == "1":
        if not eyes.enabled:
            return jsonify({"error": "camera_disabled",
                            "message": "camera is disabled; not capturing a new frame"}), 409
        try:
            eyes.capture()
        except SatelliteError as exc:
            return jsonify({"error": "satellite_unreachable", "message": str(exc)}), 502
    jpeg, at = eyes.frame()
    if jpeg is None:
        return jsonify({"error": "no_frame",
                        "message": "no frame received from the satellite yet"}), 404
    return app.response_class(jpeg, mimetype="image/jpeg", headers={
        "Cache-Control": "no-store", "X-Frame-At": str(at)})


@app.post("/api/robots/<robot_id>/eyes/config")
@robot_scoped
def eyes_config(robot_id: str):
    data = request.get_json(silent=True) or {}
    if "enabled" in data:
        try:
            eyes.set_enabled(bool(data["enabled"]))
        except RuntimeError as exc:
            return jsonify({"error": "not_configured", "message": str(exc)}), 409
        log_activity("eyes", f"Eyes {'enabled' if eyes.enabled else 'paused'}")
    return jsonify({"robotId": robot_id, **eyes.status()})


@app.post("/api/robots/<robot_id>/eyes/detect")
@robot_scoped
def eyes_detect(robot_id: str):
    """Bench test without the satellite: upload a JPEG (multipart field
    'file'); runs the detector synchronously, events included."""
    upload = request.files.get("file")
    if upload is None:
        return jsonify({"error": "bad_request", "message": "upload 'file'"}), 400
    jpeg = upload.read()
    if not jpeg.startswith(b"\xff\xd8"):
        return jsonify({"error": "bad_request", "message": "not a JPEG"}), 400
    try:
        persons = eyes.process(jpeg)
    except FileNotFoundError as exc:
        return jsonify({"error": "not_configured", "message": str(exc)}), 409
    return jsonify({"robotId": robot_id, "persons": persons,
                    "inferenceMs": eyes.stats["inferenceMs"]})


@app.get("/api/robots/<robot_id>/policy")
@robot_scoped
def policy_status(robot_id: str):
    """Status plus the newest frames (?since=<seq>&limit=<n>): what goes into the walking
    policy and what comes out. Nothing here moves her."""
    since = _num_param(request.args, "since", 0, lo=0)
    limit = _num_param(request.args, "limit", 50, lo=1, hi=300)
    return jsonify({"robotId": robot_id, **policy.status(), "drive": policy_drive.status(),
                    "frames": policy.frames(since, limit)})


@app.post("/api/robots/<robot_id>/policy")
@robot_scoped
def policy_config(robot_id: str):
    """{"enabled": bool, "source": "live"|"manual", "manual": {"rollDeg","pitchDeg","yawDeg"}}.
    Any subset. Enabling starts a fresh episode; the output is recorded, not sent."""
    data = request.get_json(silent=True) or {}
    if policy_drive.active and any(data.get(k) is not None for k in ("enabled", "source")):
        return jsonify({"error": "driving", "message": "The policy is driving Laika: stop the walk first."}), 409
    try:
        before = policy.enabled
        result = policy.configure(enabled=data.get("enabled"), source=data.get("source"),
                                  manual=data.get("manual"))
    except PolicyUnavailable as exc:
        return jsonify({"error": "not_configured", "message": str(exc)}), 409
    except (TypeError, ValueError) as exc:
        return jsonify({"error": "bad_request", "message": str(exc)}), 400
    if result["enabled"] != before:
        log_activity("policy", f"Walking policy {'on' if result['enabled'] else 'off'} "
                               f"({result['source']} input, output not sent to the robot)", feed=False)
    return jsonify({"robotId": robot_id, **result, "frames": []})


@app.get("/api/robots/<robot_id>/firmware-walk")
@robot_scoped
def firmware_walk_status(robot_id: str):
    return jsonify({"robotId": robot_id, **firmware_walk.status()})


@app.post("/api/robots/<robot_id>/firmware-walk")
@robot_scoped
def firmware_walk_toggle(robot_id: str):
    """{"enabled": true}: stand her up, play the firmware's default walk (`kwkF`) once and stand her up after.
    It cannot be interrupted (the firmware answers nothing until the gait is done), so there is no stop: 409
    for {"enabled": false}."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get("enabled"), bool):
        return jsonify({"error": "bad_request", "message": "'enabled' must be true or false"}), 400
    if not data["enabled"]:
        return jsonify({"error": "not_stoppable", "message": "the firmware walk plays out once and cannot be interrupted"}), 409
    try:
        result = firmware_walk.start()
    except WalkRefused as exc:
        return jsonify({"error": "refused", "message": str(exc)}), 409
    return jsonify({"robotId": robot_id, **result})


def _policy_models_payload(robot_id: str) -> dict:
    active = policy.policy.meta.get("run") if policy.policy else None
    return {"robotId": robot_id, "active": active, "models": list_models(Path(Config.WALK_POLICY_DIR).parent)}


@app.get("/api/robots/<robot_id>/policy/models")
@robot_scoped
def policy_models(robot_id: str):
    """The exported policies installed next to the default one (models/walk_policy*), and which is loaded."""
    return jsonify(_policy_models_payload(robot_id))


@app.post("/api/robots/<robot_id>/policy/model")
@robot_scoped
def policy_select_model(robot_id: str):
    """{"id": "walk16"}: load that exported policy. Refused while a walk is running."""
    if policy_drive.active:
        return jsonify({"error": "driving", "message": "The policy is driving Laika: stop the walk first."}), 409
    wanted = (request.get_json(silent=True) or {}).get("id")
    models = list_models(Path(Config.WALK_POLICY_DIR).parent)
    chosen = next((m for m in models if m["id"] == wanted), None)
    if chosen is None:
        return jsonify({"error": "not_found", "message": f"no installed policy '{wanted}'",
                        "available": [m["id"] for m in models]}), 404
    try:
        policy.load_model(Path(Config.WALK_POLICY_DIR).parent / chosen["dir"])
    except PolicyUnavailable as exc:
        return jsonify({"error": "not_configured", "message": str(exc)}), 409
    log_activity("policy", f"Walking policy {chosen['id']} loaded", feed=False)
    return jsonify(_policy_models_payload(robot_id))


@app.post("/api/robots/<robot_id>/policy/reset")
@robot_scoped
def policy_reset(robot_id: str):
    if policy_drive.active:
        return jsonify({"error": "driving", "message": "The policy is driving Laika: stop the walk first."}), 409
    return jsonify({"robotId": robot_id, **policy.reset(), "frames": []})


@app.post("/api/robots/<robot_id>/policy/drive")
@robot_scoped
def policy_drive_config(robot_id: str):
    """{"enabled": bool, "maxDurationS": number}. Enabling stands Laika up, switches the firmware's gyro
    balancing off and walks with the policy's 10 Hz targets through the arbiter; disabling (or the time
    limit, a fall, a lost sensor) stands her up again and switches balancing back on."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get("enabled"), bool):
        return jsonify({"error": "bad_request", "message": "'enabled' must be true or false"}), 400
    try:
        result = policy_drive.start(data.get("maxDurationS")) if data["enabled"] else policy_drive.stop()
    except (TypeError, ValueError) as exc:
        return jsonify({"error": "bad_request", "message": str(exc)}), 400
    except DriveRefused as exc:
        return jsonify({"error": "refused", "message": str(exc)}), 409
    return jsonify({"robotId": robot_id, **result})


@app.post("/api/robots/<robot_id>/policy/knee-check")
@robot_scoped
def policy_knee_check(robot_id: str):
    """Stand, raise both front knees 15 deg, read the body pitch, put them back: tells whether a
    positive knee angle moves her lower leg the way the simulation (and so the policy) assumes.
    Run it on the floor, not in the harness (a harness holds her level)."""
    try:
        result = policy_drive.knee_check()
    except DriveRefused as exc:
        return jsonify({"error": "refused", "message": str(exc)}), 409
    return jsonify({"robotId": robot_id, **result})


@app.get("/api/robots/<robot_id>/mood")
@robot_scoped
def mood_status(robot_id: str):
    return jsonify({"robotId": robot_id, **mood.status()})


@app.post("/api/robots/<robot_id>/mood")
@robot_scoped
def mood_set(robot_id: str):
    """{"mood": "happy"} pins a named mood; {"mood": "happy", "seconds": 3}
    flashes it; {"r","g","b","effect","periodMs","brightness"} pins a
    custom colour; add "seconds" to hold the custom colour for that long
    instead of pinning it (the dev-mode LED toast's colour picker) — a hold,
    not a flash, so a person in the camera's view can't reclaim the LED
    mid-toast the way they would mid-flash."""
    if not mood.enabled:
        return jsonify({"error": "not_configured",
                        "message": "SATELLITE_HOST is not set (or MOOD_ENABLED=false)"}), 409
    data = request.get_json(silent=True) or {}
    try:
        if data.get("mood"):
            seconds = _num_param(data, "seconds", None, lo=0.1, hi=600, kind=float)
            name = str(data["mood"])
            result = mood.flash(name, seconds) if seconds else mood.set(name)
            log_activity("mood", f"Mood {name}" + (f" for {seconds}s" if seconds else ""))
        else:
            r = _num_param(data, "r", 0, lo=0, hi=255)
            g = _num_param(data, "g", 0, lo=0, hi=255)
            b = _num_param(data, "b", 0, lo=0, hi=255)
            effect = str(data.get("effect", "solid"))
            period_ms = _num_param(data, "periodMs", 1500, lo=100, hi=60000)
            brightness = _num_param(data, "brightness", 255, lo=0, hi=255)
            seconds = _num_param(data, "seconds", None, lo=0.1, hi=600, kind=float)
            result = (mood.hold_color(r, g, b, effect, period_ms, brightness, seconds)
                      if seconds else mood.set_color(r, g, b, effect, period_ms, brightness))
            log_activity("mood", "Mood custom colour" + (f" for {seconds}s" if seconds else ""))
    except ValueError as exc:
        return jsonify({"error": "bad_request", "message": str(exc)}), 400
    if result.get("lastError"):
        return jsonify({"robotId": robot_id, **result}), 502
    return jsonify({"robotId": robot_id, **result})


@app.post("/api/robots/<robot_id>/mood/led/enable")
@robot_scoped
def mood_led_enable(robot_id: str):
    log_activity("mood", "LED enabled")
    return jsonify({"robotId": robot_id, **mood.set_user_enabled(True)})


@app.post("/api/robots/<robot_id>/mood/led/disable")
@robot_scoped
def mood_led_disable(robot_id: str):
    log_activity("mood", "LED disabled")
    return jsonify({"robotId": robot_id, **mood.set_user_enabled(False)})


@app.get("/api/robots/<robot_id>/senses/samples")
@robot_scoped
def senses_samples(robot_id: str):
    """Filtered slice of the fingerprint store for the map page.
    ?since= / ?until= are epoch seconds; ?every=N thins to one row in N;
    ?minAps= drops sparse scans; ?source=auto|manual."""
    args = request.args
    source = args.get("source") or None
    if source not in (None, "auto", "manual"):
        return jsonify({"error": "bad_request",
                        "message": "'source' must be auto or manual"}), 400
    result = senses.samples(
        limit=_num_param(args, "limit", 200, lo=1, hi=2000),
        since=_num_param(args, "since", None, lo=0, kind=float),
        until=_num_param(args, "until", None, lo=0, kind=float),
        source=source,
        min_aps=_num_param(args, "minAps", 0, lo=0, hi=100),
        every=_num_param(args, "every", 1, lo=1, hi=1000))
    return jsonify({"robotId": robot_id, "pose": senses.pose(), **result})


@app.post("/api/robots/<robot_id>/senses/pose/reset")
@robot_scoped
def senses_pose_reset(robot_id: str):
    """Re-anchor the dead-reckoned origin (dog placed at its home spot)."""
    data = request.get_json(silent=True) or {}
    heading = _num_param(data, "heading", 0.0, lo=-180, hi=180, kind=float)
    log_activity("senses", "Pose reset to origin")
    return jsonify({"robotId": robot_id, "pose": senses.reset_pose(heading)})


@app.post("/api/robots/<robot_id>/senses/sniff")
@robot_scoped
def senses_sniff(robot_id: str):
    """Manual sniff (ignores the politeness clock; still one blocking scan)."""
    sample = senses.sniff(source="manual")
    if sample is None:
        return jsonify({"error": "scan_failed",
                        "message": "no scan data (transport can't capture "
                                   "output, or no APs visible)"}), 502
    return jsonify({"robotId": robot_id, "sample": sample})


# ---- Navigation: sensors, map, routes, errors (NAVIGATION_PHASE1.md) ----

@app.errorhandler(NavigationRefused)
def _navigation_refused(exc):
    return jsonify({"error": "navigation_refused", "message": str(exc)}), 409


@app.get("/api/robots/<robot_id>/sensors/latest")
@robot_scoped
def sensors_latest(robot_id: str):
    """The newest sensor-loop reading (range ahead, pose, yaw, battery, the
    command in flight). ?fresh=1 takes a reading now instead."""
    fresh = request.args.get("fresh") == "1"
    latest = navigation.sample() if fresh else navigation.sensor_log.latest()
    return jsonify({"robotId": robot_id, "latest": latest,
                    "fresh": fresh, **navigation.sensor_log.status()})


@app.get("/api/robots/<robot_id>/sensors/recent")
@robot_scoped
def sensors_recent(robot_id: str):
    """Readings newest first from the ring buffer, or ?stored=1 from SQLite
    (with ?since= epoch seconds). ?format=csv for a file."""
    limit = _num_param(request.args, "limit", 200, lo=1, hi=20000)
    since = _num_param(request.args, "since", None, lo=0, kind=float)
    if request.args.get("stored") == "1":
        rows = navigation.sensor_log.stored(since=since, limit=limit)
    else:
        rows = navigation.sensor_log.recent(limit)
        if since is not None:
            rows = [r for r in rows if r["t"] >= since]
    if request.args.get("format") == "csv":
        return readings_csv(rows), 200, {"Content-Type": "text/csv; charset=utf-8"}
    return jsonify({"robotId": robot_id, "readings": rows, "returned": len(rows)})


@app.get("/api/robots/<robot_id>/navigation")
@robot_scoped
def navigation_status(robot_id: str):
    return jsonify({"robotId": robot_id, **navigation.status()})


@app.post("/api/robots/<robot_id>/navigation/config")
@robot_scoped
def navigation_config(robot_id: str):
    data = request.get_json(silent=True) or {}
    return jsonify({"robotId": robot_id, **navigation.configure(data)})


@app.post("/api/robots/<robot_id>/navigation/target")
@robot_scoped
def navigation_target(robot_id: str):
    """Go to a map position: {"x", "y"} in metres (the Map tab's click).
    409 while an error waits for an answer or in away mode."""
    data = request.get_json(silent=True) or {}
    if data.get("x") is None or data.get("y") is None:
        return jsonify({"error": "bad_request", "message": "'x' and 'y' required"}), 400
    x = _num_param(data, "x", 0.0, lo=-100, hi=100, kind=float)
    y = _num_param(data, "y", 0.0, lo=-100, hi=100, kind=float)
    source = "agent" if data.get("source") == "agent" else "manual"
    event_binder.reset_idle()
    result = navigation.set_target(x, y, source=source)
    log_activity("navigation", f"Target ({x:.2f}, {y:.2f}): {result['status']}")
    return jsonify({"robotId": robot_id, **result})


@app.post("/api/robots/<robot_id>/navigation/cancel")
@robot_scoped
def navigation_cancel(robot_id: str):
    result = navigation.cancel()
    log_activity("navigation", f"Route cancelled (was {result['was']})")
    return jsonify({"robotId": robot_id, **result})


@app.get("/api/robots/<robot_id>/navigation/map")
@robot_scoped
def navigation_map(robot_id: str):
    """The occupancy grid for display: cells as [cx, cy, f|o, logodds],
    plus the pose, target and route."""
    return jsonify({"robotId": robot_id, **navigation.map_json()})


@app.post("/api/robots/<robot_id>/navigation/map/reset")
@robot_scoped
def navigation_map_reset(robot_id: str):
    count = nav_grid.counts()["touched"]
    nav_grid.clear()
    nav_grid.save()
    log_activity("navigation", f"Map cleared ({count} cells)")
    return jsonify({"robotId": robot_id, "cleared": count})


@app.post("/api/robots/<robot_id>/navigation/map/cell")
@robot_scoped
def navigation_map_cell(robot_id: str):
    """Human correction of one cell: {"cx", "cy", "state": free|occupied|unknown}."""
    data = request.get_json(silent=True) or {}
    state = data.get("state")
    if state not in (FREE, OCCUPIED, UNKNOWN):
        return jsonify({"error": "bad_request",
                        "message": "'state' must be free, occupied or unknown"}), 400
    cx = _num_param(data, "cx", None, lo=-10000, hi=10000)
    cy = _num_param(data, "cy", None, lo=-10000, hi=10000)
    if cx is None or cy is None:
        return jsonify({"error": "bad_request", "message": "'cx' and 'cy' required"}), 400
    return jsonify({"robotId": robot_id, "cell": nav_grid.set_state(cx, cy, state)})


@app.post("/api/robots/<robot_id>/navigation/sweep")
@robot_scoped
def navigation_sweep(robot_id: str):
    """Head-pan sonar sweep from where she stands (an arbiter behavior)."""
    data = request.get_json(silent=True) or {}
    result = navigation.sweep(source="agent" if data.get("source") == "agent" else "manual")
    return jsonify({"robotId": robot_id, **result})


@app.post("/api/robots/<robot_id>/navigation/override")
@robot_scoped
def navigation_override(robot_id: str):
    """Run a behavior or one skill with reactive avoidance stood down until
    it completes: {"behavior"} or {"command": "kjmp", "settleS"}."""
    data = request.get_json(silent=True) or {}
    try:
        result = navigation.override(
            behavior=data.get("behavior"), command=data.get("command"),
            settle_s=_num_param(data, "settleS", 3.0, lo=0, hi=60, kind=float))
    except ValueError as exc:
        return jsonify({"error": "bad_request", "message": str(exc)}), 400
    log_activity("navigation", f"Override {data.get('behavior') or data.get('command')}: "
                               f"{result['status']}")
    return jsonify({"robotId": robot_id, **result})


@app.get("/api/robots/<robot_id>/navigation/errors")
@robot_scoped
def navigation_errors(robot_id: str):
    limit = _num_param(request.args, "limit", 50, lo=1, hi=500)
    return jsonify({"robotId": robot_id, **nav_error_state.status(),
                    "handler": nav_errors.status(),
                    "history": nav_errors.history(limit)})


@app.post("/api/robots/<robot_id>/navigation/errors/respond")
@robot_scoped
def navigation_errors_respond(robot_id: str):
    """The human's answer to the error state:
    {"choice": trust_map|trust_sensor|manual, "note"}."""
    data = request.get_json(silent=True) or {}
    try:
        result = nav_error_state.respond(str(data.get("choice")), note=data.get("note"))
    except ValueError as exc:
        return jsonify({"error": "bad_request", "message": str(exc)}), 400
    except LookupError as exc:
        return jsonify({"error": "no_error", "message": str(exc)}), 409
    log_activity("navigation", f"Error {result['errorId']} resolved: {result['choice']}")
    return jsonify({"robotId": robot_id, **result})


@app.get("/api/robots/<robot_id>/navigation/data/export")
@robot_scoped
def navigation_data_export(robot_id: str):
    """Training data: motion actions with their sensor snapshot and outcome
    (?kind=actions, default) or raw readings (?kind=readings), as JSON or
    ?format=csv, optionally ?since= epoch seconds."""
    since = _num_param(request.args, "since", None, lo=0, kind=float)
    limit = _num_param(request.args, "limit", 20000, lo=1, hi=20000)
    kind = request.args.get("kind", "actions")
    as_csv = request.args.get("format") == "csv"
    if kind == "readings":
        rows = navigation.sensor_log.stored(since=since, limit=limit)
        if as_csv:
            return readings_csv(rows), 200, {"Content-Type": "text/csv; charset=utf-8"}
    elif kind == "actions":
        if as_csv:
            return (navigation.action_log.export_csv(since=since, limit=limit), 200,
                    {"Content-Type": "text/csv; charset=utf-8"})
        rows = navigation.action_log.export(since=since, limit=limit)
    else:
        return jsonify({"error": "bad_request",
                        "message": "'kind' must be actions or readings"}), 400
    return jsonify({"robotId": robot_id, "kind": kind, "rows": rows, "returned": len(rows)})


# ---- Proximity leash ----

@app.get("/api/robots/<robot_id>/leash")
@robot_scoped
def leash_status(robot_id: str):
    return jsonify({"robotId": robot_id, **leash.status()})


@app.post("/api/robots/<robot_id>/leash/config")
@robot_scoped
def leash_config(robot_id: str):
    data = request.get_json(silent=True) or {}
    if "enabled" in data:
        leash.set_enabled(bool(data["enabled"]))
    leash.configure(data)
    log_activity("leash", f"leash config: enabled={leash.enabled}")
    return jsonify({"robotId": robot_id, **leash.status()})


@app.post("/api/robots/<robot_id>/leash/mark")
@robot_scoped
def leash_mark(robot_id: str):
    data = request.get_json(silent=True) or {}
    label = str(data.get("label") or "mark")
    entry = leash.mark(label)
    return jsonify({"robotId": robot_id, "mark": entry, **leash.status()})


@app.get("/api/robots/<robot_id>/mode")
@robot_scoped
def mode_status(robot_id: str):
    return jsonify({"robotId": robot_id, **mode.status()})


@app.post("/api/robots/<robot_id>/mode")
@robot_scoped
def mode_set(robot_id: str):
    data = request.get_json(silent=True) or {}
    requested = data.get("mode")
    if requested not in ("stationary", "fruitfly"):
        return jsonify({"error": "bad_request",
                        "message": "'mode' must be stationary or fruitfly"}), 400
    # The orchestrator resyncs the persisted mode on every boot (and the
    # console may re-POST the mode it already shows); only a real transition
    # is activity-log-worthy, or every idempotent resync spams the feed.
    changed = requested != mode.status()["mode"]
    result = mode.set_mode(requested)
    if changed:
        log_activity("mode", f"mode -> {requested}")
    return jsonify({"robotId": robot_id, **result})


@app.get("/api/robots/<robot_id>/arbiter/status")
@robot_scoped
def arbiter_status(robot_id: str):
    return jsonify({"robotId": robot_id, **arbiter.status()})


@app.get("/api/robots/<robot_id>/actions/feed")
@robot_scoped
def actions_feed(robot_id: str):
    """Every step the arbiter has dispatched, newest first, tagged with the
    mode that generated it — the grain the run log doesn't have."""
    limit = _num_param(request.args, "limit", 20, lo=1, hi=50)
    return jsonify({"robotId": robot_id, "actions": action_feed.recent(int(limit))})


@app.post("/api/robots/<robot_id>/arbiter/invoke")
@robot_scoped
def arbiter_invoke(robot_id: str):
    data = request.get_json(silent=True) or {}
    name = data.get("behavior")
    if not name:
        return jsonify({"error": "bad_request",
                        "message": "'behavior' required"}), 400
    source = data.get("source", "manual")
    priority = _num_param(
        data, "priority",
        PRIORITY_AGENT if source == "agent" else PRIORITY_MANUAL, lo=1, hi=9)
    if source == "agent":
        cause = {"type": "agent", "decisionId": data.get("decisionId")}
    else:
        cause = {"type": "manual", "via": data.get("via", "api")}
    event_binder.reset_idle()
    result = arbiter.submit(name, source=source, priority=priority, cause=cause)
    log_activity("behavior", f"invoke {name} ({source}): {result['status']}")
    return jsonify({"robotId": robot_id, "behavior": name, **result})


@app.post("/api/robots/<robot_id>/arbiter/stop")
@robot_scoped
def arbiter_stop(robot_id: str):
    return jsonify({"robotId": robot_id, **arbiter.stop_current()})


@app.post("/api/robots/<robot_id>/abort")
@robot_scoped
def robot_abort(robot_id: str):
    """Emergency stop: interrupt the arbiter's current behavior and ask the
    firmware (hey-laika abort frame) to drop its queue and rest now."""
    stopped = arbiter.stop_current()
    aborted = bittle.abort()
    event_binder.reset_idle()
    log_activity("safety", f"Abort requested (firmware ack: {aborted})")
    return jsonify({"robotId": robot_id, "aborted": aborted,
                    "arbiter": stopped})


# ---- Back-compat shims: the /greeting and /idle endpoints the GUI already
# uses, reimplemented on the framework (greeting.py/idle_keeper.py retired).

def _greeting_shim() -> dict:
    behavior = behavior_store.behavior("startup_greeting") or {"steps": []}
    bindings = behavior_store.bindings(event="robot.online")
    enabled = any(b["enabled"] and b["behavior"] == "startup_greeting"
                  for b in bindings)
    runs = [r for r in behavior_store.recent_runs(50)
            if r["behavior"] == "startup_greeting" and r["status"] != "running"]
    return {"enabled": enabled, "runs": len(runs),
            "lastResult": ("ok" if runs and runs[0]["status"] == "complete"
                           else (runs[0]["status"] if runs else None)),
            "trigger": "robot comes online (binding: robot.online)",
            "sequence": behavior["steps"]}


def _idle_shim() -> dict:
    bindings = [b for b in behavior_store.bindings(event="idle.timeout")]
    thresholds = sorted(float((b.get("filter") or {}).get("seconds", 0))
                        for b in bindings) or [0, 0]
    idle_runs = [r for r in behavior_store.recent_runs(20)
                 if r["behavior"].startswith("idle_")]
    state = "active"
    if idle_runs and idle_runs[0]["status"] == "complete":
        state = "lying" if idle_runs[0]["behavior"] == "idle_rest" else "sitting"
    return {"enabled": any(b["enabled"] for b in bindings), "state": state,
            "sitAfterS": thresholds[0], "restAfterS": thresholds[-1],
            "transitions": len(idle_runs)}


@app.get("/api/robots/<robot_id>/greeting")
@robot_scoped
def greeting_status(robot_id: str):
    return jsonify({"robotId": robot_id, **_greeting_shim()})


@app.post("/api/robots/<robot_id>/greeting/run")
@robot_scoped
def greeting_run(robot_id: str):
    result = arbiter.submit("startup_greeting", source="manual",
                            priority=PRIORITY_MANUAL,
                            cause={"type": "manual", "via": "greeting"})
    log_activity("greeting", f"Go-mode greeting: {result['status']}")
    return jsonify({"robotId": robot_id,
                    "started": result["status"] != "rejected", **result})


@app.post("/api/robots/<robot_id>/greeting/enable")
@robot_scoped
def greeting_enable(robot_id: str):
    behavior_store.set_binding_enabled("robot.online", "startup_greeting", True)
    return jsonify({"robotId": robot_id, **_greeting_shim()})


@app.post("/api/robots/<robot_id>/greeting/disable")
@robot_scoped
def greeting_disable(robot_id: str):
    behavior_store.set_binding_enabled("robot.online", "startup_greeting", False)
    return jsonify({"robotId": robot_id, **_greeting_shim()})


@app.get("/api/robots/<robot_id>/idle")
@robot_scoped
def idle_status(robot_id: str):
    return jsonify({"robotId": robot_id, **_idle_shim()})


@app.post("/api/robots/<robot_id>/idle/enable")
@robot_scoped
def idle_enable(robot_id: str):
    behavior_store.set_binding_enabled("idle.timeout", "idle_sit", True)
    behavior_store.set_binding_enabled("idle.timeout", "idle_rest", True)
    return jsonify({"robotId": robot_id, **_idle_shim()})


@app.post("/api/robots/<robot_id>/idle/disable")
@robot_scoped
def idle_disable(robot_id: str):
    behavior_store.set_binding_enabled("idle.timeout", "idle_sit", False)
    behavior_store.set_binding_enabled("idle.timeout", "idle_rest", False)
    return jsonify({"robotId": robot_id, **_idle_shim()})


# ---------- Voice ("Hey Laika") — MVP with stubbed audio I/O ----------

@app.post("/api/robots/<robot_id>/sound")
@robot_scoped
def robot_sound(robot_id: str):
    """Buzzer feedback patterns (wake-word / recording / processing / ready)."""
    data = request.get_json(silent=True) or {}
    pattern = data.get("pattern", "beep_wake_word")
    if pattern not in BEEP_PATTERNS:
        return jsonify({"error": "bad_request",
                        "message": f"Unknown pattern '{pattern}'; one of "
                                   f"{sorted(BEEP_PATTERNS)}"}), 400
    success = play_beep(bittle, pattern)
    return jsonify({"robotId": robot_id, "pattern": pattern,
                    "command": BEEP_PATTERNS[pattern], "success": success})


@app.get("/api/robots/<robot_id>/voice/health")
@robot_scoped
def robot_voice_health(robot_id: str):
    return jsonify({
        "robotId": robot_id,
        "ollama": ollama_health(),
        "ttsConfigured": bool(Config.ELEVENLABS_API_KEY),
        "microphone": "stubbed (text input via /voice/demo)",
        "speaker": "stubbed (buzzer beeps + optional TTS file)",
    })


@app.post("/api/robots/<robot_id>/voice/demo")
@robot_scoped
def robot_voice_demo(robot_id: str):
    """End-to-end voice chain without hardware: text in, LLM reply out.

    Stubs: wake-word + recording are simulated (buzzer feedback only) and the
    input text stands in for a Whisper transcription. Real: local Ollama, the
    buzzer, and (optionally, with an API key) Eleven Labs TTS.
    """
    started = time.time()
    data = request.get_json(silent=True) or {}
    user_input = (data.get("input") or "").strip()
    if not user_input:
        return jsonify({"error": "bad_request",
                        "message": "'input' is required"}), 400

    wake_start = time.time()
    play_beep(bittle, "beep_wake_word")      # [STUB] wake-word detected
    wake_time = time.time() - wake_start

    record_start = time.time()
    play_beep(bittle, "recording")           # [STUB] recording
    record_time = time.time() - record_start

    ollama_start = time.time()
    response_text, error = query_ollama(
        user_input,
        model=data.get("model"),
        temperature=_num_param(data, "temperature", 0.7, lo=0.0, hi=2.0,
                               kind=float))
    ollama_time = time.time() - ollama_start
    if error:
        log_activity("voice", f"Voice demo failed: {error}")
        return jsonify({"status": "error", "error": "llm_unavailable",
                        "message": error}), 502

    audio_url = None
    tts_time = 0.0
    tts_error = None
    if data.get("use_tts"):
        tts_start = time.time()
        try:
            audio_url = save_tts_audio(synthesize_speech(response_text),
                                       Path(app.static_folder))
        except TtsNotConfiguredError as exc:
            tts_error = str(exc)
        except Exception as exc:
            tts_error = f"TTS failed: {exc}"
        tts_time = time.time() - tts_start

    play_beep(bittle, "ready")
    log_activity("voice", f"Voice: '{user_input[:60]}' -> "
                          f"'{response_text[:60]}'")
    set_display(response_text)

    return jsonify({
        "status": "success",
        "robotId": robot_id,
        "userInput": user_input,
        "transcribedText": user_input,     # stub: no Whisper yet
        "response": response_text,
        "model": data.get("model") or Config.OLLAMA_MODEL,
        "audioUrl": audio_url,
        "ttsError": tts_error,
        "latencySec": {
            "wakeWord": round(wake_time, 2),
            "recording": round(record_time, 2),
            "ollama": round(ollama_time, 2),
            "tts": round(tts_time, 2),
            "total": round(time.time() - started, 2),
        },
    })


@app.post("/api/robots/<robot_id>/voice/speak")
@robot_scoped
def robot_voice_speak(robot_id: str):
    """Standalone TTS: text -> MP3 under /static/responses/."""
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "bad_request",
                        "message": "'text' is required"}), 400
    try:
        audio_url = save_tts_audio(synthesize_speech(text),
                                   Path(app.static_folder))
    except TtsNotConfiguredError as exc:
        return jsonify({"error": "tts_not_configured", "message": str(exc)}), 503
    except Exception as exc:
        return jsonify({"error": "tts_failed", "message": str(exc)}), 502
    return jsonify({"robotId": robot_id, "status": "success",
                    "audioUrl": audio_url})


@app.get("/api/robots/<robot_id>/activity")
@robot_scoped
def robot_activity(robot_id: str):
    with _activity_lock:
        return jsonify({"robotId": robot_id, "activity": list(reversed(_activity_log))})


@app.get("/api/robots/<robot_id>/fruitfly/status")
@robot_scoped
def robot_fruitfly_status(robot_id: str):
    """Observability only (PERSONALITY_MODES_BRIEF.md §3.3/§7c): the last
    decoded command fruitfly_drive.py submitted. The orchestrator polls this
    to rebroadcast over STOMP for the Mind/Fruitfly GUI card; it never
    drives anything from here — the arbiter submission already happened by
    the time this is read."""
    return jsonify({"robotId": robot_id, **fruitfly_drive.status()})


@app.get("/api/robots/<robot_id>/display")
@robot_scoped
def robot_display(robot_id: str):
    return jsonify({"robotId": robot_id, **_display_content})


if __name__ == "__main__":
    app.run(host=Config.HOST, port=5000, debug=Config.DEBUG,
            use_reloader=False)
