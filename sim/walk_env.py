"""Gymnasium environment: Bittle learns to walk forward in PyBullet.

Everything tunable lives in walk_config.toml (physics, servo model, reset
noise, reward weights). This file only turns those numbers into a simulation.

Observation (29 numbers). Two modes, chosen by [observation] mode in the config:

  "imu_commands"  - what the real dog has. Its servos report no measured
                    angles (tested 2026-08-30 and 2026-10-25), so the policy
                    sees only the IMU and its own recent commands:
       0..1   body roll, pitch [rad]
       2..4   body angular velocity (roll, pitch, yaw rate) [rad/s]
       5..28  the previous three actions, newest first
  "joints"        - the first design (runs walk01..walk03b); needs measured
                    joint angles and speeds, which the real dog cannot give:
       0..7   joint angles, leg frame, as offset from the standing pose / action scale
       8..15  joint velocities, leg frame / servo max speed
      16..17  body roll, pitch [rad]
      18..20  body angular velocity (roll, pitch, yaw rate) [rad/s]
      21..28  the previous action

Action (8 numbers in [-1, 1]): target angle for each leg servo, as an offset
from the standing pose. +-1 = +-action_scale_deg, then clamped to the hard
limits and rounded to whole degrees like the real servos.

Joint order everywhere (same as gait.py / the URDF's revolute joints):
  0 left-back-shoulder   1 left-back-knee
  2 left-front-shoulder  3 left-front-knee
  4 right-back-shoulder  5 right-back-knee
  6 right-front-shoulder 7 right-front-knee
"Leg frame" = right-side angles are sign-flipped, so one number means the
same posture on both sides.
"""
import os
import time
import tomllib
from collections import deque
from pathlib import Path

import gymnasium as gym
import numpy as np
import pybullet
import pybullet_data
from gymnasium import spaces
from pybullet_utils import bullet_client

SIM_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SIM_DIR / "walk_config.toml"
# Where trained models and logs go. Set BITTLE_RUNS_DIR to keep them on another drive.
RUNS_DIR = Path(os.environ.get("BITTLE_RUNS_DIR") or SIM_DIR / "runs")

JOINT_IDS = [2, 3, 4, 5, 8, 9, 10, 11]
JOINT_NAMES = ["LB_shoulder", "LB_knee", "LF_shoulder", "LF_knee",
               "RB_shoulder", "RB_knee", "RF_shoulder", "RF_knee"]
SIDE = np.array([1, 1, 1, 1, -1, -1, -1, -1], dtype=np.float64)
IS_KNEE = np.array([0, 1, 0, 1, 0, 1, 0, 1], dtype=bool)
FOOT_LINKS = {3: "LB", 5: "LF", 9: "RB", 11: "RF"}      # lower-leg links: the only ones that should touch the floor
UPPER_LEG_LINKS = {2: "LB", 4: "LF", 8: "RB", 10: "RF"}
START_YAW = -np.pi / 2                                    # turns the model so its front faces world +x

# Every objective the dog is rewarded or penalised for, in one place.
# name -> (sign shown to people, plain-language meaning). Weights are in walk_config.toml [reward].
REWARD_INFO = {
    "track":   ("+", "moving at the target speed along the goal direction ([reward] goal: 'world' = a fixed line, "
                     "'nose' = wherever the nose points), with no sideways speed"),
    "forward": ("+", "moving forward (speed along the start direction, up to the cap)"),
    "step":    ("+", "a paw landing after being lifted and carried forward (a real step); tiny hops cost instead"),
    "stride":  ("+", "a paw put down further forward than where it was lifted (the step itself)"),
    "lift":    ("+", "a paw lifted clear of the floor when the rhythm says it is that paw's turn"),
    "alive":   ("+", "every moment it has not fallen"),
    "progress": ("+", "heading error shrinking (paid) or growing (charged the same); added after the penalty share"),
    "plant":   ("-", "a paw off the floor when the rhythm says it should be standing on it"),
    "heading": ("-", "nose turned away from the goal direction"),
    "yawrate": ("-", "the nose swinging left and right (turning speed)"),
    "cross":   ("-", "sideways distance from the straight line through the start along the goal direction"),
    "bob":     ("-", "torso moving up and down"),
    "rock":    ("-", "torso rolling or pitching back and forth"),
    "tilt":    ("-", "body leaning (roll / pitch)"),
    "height":  ("-", "torso higher or lower than its standing height"),
    "slip":    ("-", "a paw sliding while it is on the floor"),
    "contact": ("-", "anything other than a paw touching the floor"),
    "stance":  ("-", "legs held away from the standing pose, averaged over about a second"),
    "jerk":    ("-", "abrupt changes in servo targets"),
    "energy":  ("-", "mechanical power spent by the servos"),
    "fall":    ("-", "falling over (once, ends the episode)"),
}
REWARD_TERMS = tuple(REWARD_INFO)
# Terms that stay outside the "penalties take a share of the earnings" multiplication (combine = "multiply"):
# fall is a one-off cost, progress can be negative (walk13), so neither may be scaled by the share.
OUTSIDE_SHARE = ("fall", "progress")
# Which earnings the heading gate cuts ([reward] heading_gate_terms). "move" = walk10/walk11: only the pay for
# moving. "all" = walk12: every earning, so lifting a paw in place is cut as much as striding when off the line.
GATE_TERMS = {"move": ("track", "stride"), "all": ("track", "stride", "lift", "alive")}
PAW_RADIUS = 0.02         # m; a lower-leg contact further than this from the paw tip is not a paw contact
                          # (paw contacts sit within 11.4 mm of the tip in a measured walk)

BODY_COLOR = [0.95, 0.55, 0.10, 1.0]
LEG_COLOR = [0.15, 0.65, 0.85, 1.0]
GROUND_COLOR = [0.35, 0.55, 0.35, 1.0]


def load_config(path=None):
    with open(path or DEFAULT_CONFIG, "rb") as f:
        return tomllib.load(f)


class BittleWalkEnv(gym.Env):
    metadata = {"render_modes": ["human", "rgb_array"], "render_fps": 30}

    def __init__(self, config=None, render_mode=None):
        cfg = config if isinstance(config, dict) else load_config(config)
        self.render_mode = render_mode
        self.action_space = spaces.Box(-1.0, 1.0, shape=(8,), dtype=np.float32)
        self.observation_space = spaces.Box(-np.inf, np.inf, shape=(29,), dtype=np.float32)

        mode = pybullet.GUI if render_mode == "human" else pybullet.DIRECT
        self.p = bullet_client.BulletClient(connection_mode=mode)
        self.p.setAdditionalSearchPath(pybullet_data.getDataPath())
        self.p.setGravity(0, 0, -9.81)

        sim = cfg["sim"]
        self._world = (sim["urdf"], sim["global_scaling"])
        self.plane = self.p.loadURDF("plane.urdf")
        self.robot = self.p.loadURDF(str(SIM_DIR / sim["urdf"]), [0, 0, 0.12],
                                     self.p.getQuaternionFromEuler([0, 0, START_YAW]),
                                     globalScaling=sim["global_scaling"])
        self.foot_ids = list(FOOT_LINKS)
        # Original mass and inertia of every link, so each episode can rescale them from the same start.
        self._links = list(range(-1, self.p.getNumJoints(self.robot)))
        self._base_dyn = {}
        for link in self._links:
            info = self.p.getDynamicsInfo(self.robot, link)
            self._base_dyn[link] = (info[0], info[2])
        if render_mode == "human":
            self._dress_up()
        self._camera_frames = 0
        self._next_tick = None
        self.apply_config(cfg)

    def apply_config(self, cfg):
        """Take every setting from a config: control rate, servo model, inputs, reward weights.

        The viewer calls this to switch to another policy's settings without rebuilding the
        world, which keeps the window open and the switch instant. Only a different robot model
        or size needs a fresh environment.
        """
        sim, servo, pose = cfg["sim"], cfg["servo"], cfg["pose"]
        if (sim["urdf"], sim["global_scaling"]) != self._world:
            raise ValueError("this config uses a different robot model or size; create a new environment for it")
        self.cfg = cfg

        self.sim_dt = 1.0 / sim["sim_hz"]
        self.repeat = int(sim["action_repeat"])
        self.ctrl_dt = self.sim_dt * self.repeat
        self.max_steps = int(round(self.cfg["episode"]["max_seconds"] / self.ctrl_dt))
        # Reward weights for continuous terms are written per 1/30 s; this keeps them meaning the
        # same thing when the control rate changes.
        self.rate_scale = self.ctrl_dt * 30.0
        self.obs_mode = self.cfg.get("observation", {}).get("mode", "joints")
        if self.obs_mode not in ("joints", "imu_commands", "imu_commands_clock"):
            raise ValueError(f"unknown observation mode '{self.obs_mode}'")
        # walk10 onward: one more input, the heading error (how far the nose is turned from the goal direction)
        self.obs_heading = bool(self.cfg.get("observation", {}).get("heading", False))
        n_obs = (31 if self.obs_mode == "imu_commands_clock" else 29) + int(self.obs_heading)
        self.observation_space = spaces.Box(-np.inf, np.inf, shape=(n_obs,), dtype=np.float32)

        # Rhythm clock ([gait], optional): a repeating cycle that says when each paw should be in
        # the air. The policy sees where the cycle is (clock mode) and the reward checks the paws
        # against it. The clock is plain arithmetic on the controlling computer, so the real dog has it too.
        gait = self.cfg.get("gait")
        self.gait = None
        if gait:
            self.gait = (float(gait["period_s"]), float(gait["swing_ratio"]), [float(x) for x in gait["swing_start"]])
        elif self.obs_mode == "imu_commands_clock":
            raise ValueError("observation mode 'imu_commands_clock' needs a [gait] section")
        self.phase = 0.0                                 # where in the cycle we are, 0..1

        self.nominal = np.deg2rad(np.where(IS_KNEE, pose["nominal_knee_deg"], pose["nominal_shoulder_deg"]))
        self.action_scale = np.deg2rad(pose["action_scale_deg"])
        self.limit_lo = np.deg2rad(pose["limit_lo_deg"])
        self.limit_hi = np.deg2rad(pose["limit_hi_deg"])
        self.quantum = np.deg2rad(servo["quantize_deg"])
        self.max_torque = float(servo["max_torque"])
        self.max_speed = float(servo["max_speed"])
        self.kp = [float(servo["position_gain"])] * 8
        self.kd = [float(servo["velocity_gain"])] * 8

        # Command link and sensors ([comms], [randomize]). Both blocks are optional, so older
        # runs' configs still load and behave exactly as they did.
        comms = self.cfg.get("comms", {})
        step_deg = comms.get("max_target_step_deg", 0)
        self.max_target_step = np.deg2rad(step_deg) if step_deg else None
        self.latency_nominal = float(comms.get("latency_s", 0.0))
        self.rand = self.cfg.get("randomize", {})
        self.imu_angle_noise = float(self.rand.get("imu_angle_noise_rad", 0.0))
        self.imu_rate_noise = float(self.rand.get("imu_rate_noise_rads", 0.0))
        # walk09 onward, all optional: turning rates worked out from successive angle reads, the
        # sensor's printed resolution, reads that do not come back, and commands that stall.
        rates = self.cfg.get("observation", {}).get("rates", "exact")
        if rates not in ("exact", "differenced"):
            raise ValueError(f"unknown observation rates '{rates}'")
        self.diff_rates = rates == "differenced"
        self.imu_quantum = np.deg2rad(float(self.rand.get("imu_angle_quantum_deg", 0.0)))
        self.imu_miss_prob = float(self.rand.get("imu_miss_prob", 0.0))
        self.stall_prob = float(comms.get("stall_prob", 0.0))
        self.stall_s = [float(x) for x in comms.get("stall_s", [0.0, 0.0])]
        # walk18: random sideways kicks (a paw catching a floor seam, a bump). At the start of a control step, with
        # chance kick_prob, the body gets a roll speed about its nose axis of kick_rad_s (low, high) rad/s, either way.
        self.kick_prob = float(self.rand.get("kick_prob", 0.0))
        self.kick_rad_s = [float(x) for x in self.rand.get("kick_rad_s", [0.0, 0.0])]
        self._imu_last, self._imu_rates, self._imu_age = np.zeros(3), np.zeros(3), 0.0

        # Reward weights. Terms missing from an older run's config count as switched off.
        w = self.cfg["reward"]
        self.w = {
            "forward": w.get("forward_velocity", 0.0), "forward_cap": w.get("forward_velocity_cap", 0.25),
            "alive": w["alive"], "tilt": w["tilt"], "fall": w["fall"], "jerk": w["jerk"], "energy": w["energy"],
            "roll_weight": w.get("roll_weight", 1.0),     # walk17: roll counts this many times as much as pitch in the tilt term
            "step": w.get("step", 0.0),
            "step_length": w.get("step_length_target", 0.03),
            "step_clearance": w.get("step_clearance_target", 0.010),
            "step_hop_cost": w.get("step_hop_cost", 0.0),
            "track": w.get("track", 0.0),
            "track_speed": w.get("track_speed", 0.12),
            "track_sigma": w.get("track_sigma", 0.08),
            "heading": w.get("heading", 0.0),
            "yawrate": w.get("yawrate", 0.0), "cross": w.get("cross", 0.0),
            "heading_gate": np.deg2rad(w.get("heading_gate_deg", 0.0)),   # 0 = no gate
            "gate_terms": w.get("heading_gate_terms", "move"),            # walk12: "all"
            "progress": w.get("heading_progress", 0.0),                   # walk13: per rad of heading error removed
            "bob": w.get("bob", 0.0), "rock": w.get("rock", 0.0),
            "height": w.get("height", 0.0), "slip": w.get("slip", 0.0), "contact": w.get("contact", 0.0),
            "stance": w.get("stance", 0.0),
            "lift": w.get("lift", 0.0) if self.gait else 0.0,
            "lift_height": w.get("lift_height", 0.012),
            "plant": w.get("plant", 0.0) if self.gait else 0.0,
            "stride": w.get("stride", 0.0),
            # one full stride = how far the body travels in one cycle at the target speed
            "stride_length": w.get("stride_length",
                                   w.get("track_speed", 0.12) * (self.gait[0] if self.gait else 0.5)),
        }
        # Speed is compared to the target as an average over this many commands (1 = each command
        # on its own, as in walk06/walk07). A stepping dog surges and dips within every step.
        # What "straight" means. "nose": the direction the dog started in (walk06-walk09), and speed is
        # counted along wherever the nose points now. "world": a fixed line, world +x, whatever way the
        # dog starts (walk10): speed is counted along that line, heading error is measured from it.
        self.goal = w.get("goal", "nose")
        if self.goal not in ("nose", "world"):
            raise ValueError(f"unknown reward goal '{self.goal}'")
        if self.w["gate_terms"] not in GATE_TERMS:
            raise ValueError(f"unknown heading_gate_terms '{self.w['gate_terms']}'")
        self.track_window = max(1, int(round(w.get("track_window_s", 0.0) / self.ctrl_dt)))
        self._vel_hist = deque(maxlen=self.track_window)
        self.combine = w.get("combine", "add")       # "add": penalties are subtracted (walk01-walk05); "multiply": see step()
        if self.combine not in ("add", "multiply"):
            raise ValueError(f"unknown reward combine mode '{self.combine}'")
        self.penalty_scale = float(w.get("penalty_scale", 1.0))
        # A paw must be off the floor at least this long to count as lifted; shorter gaps are contact flicker.
        self.min_air_substeps = max(1, int(round(w.get("step_min_air_s", 0.02) / self.sim_dt)))
        self._foot_index = {link: k for k, link in enumerate(self.foot_ids)}

        self.p.setTimeStep(self.sim_dt)
        self.p.setPhysicsEngineParameter(numSolverIterations=int(sim["solver_iterations"]))
        self.p.changeDynamics(self.plane, -1, lateralFriction=sim["floor_friction"])
        for link in self.foot_ids:
            self.p.changeDynamics(self.robot, link, lateralFriction=sim["foot_friction"])

        self._set_episode_params(1.0, sim["foot_friction"], 1.0, 1.0, self.latency_nominal)
        self.servo_target = SIDE * self.nominal      # where the (speed-limited) servo setpoint currently is
        self.sent_command = self.servo_target.copy() # the command sent one step ago (still in effect during the latency)
        self.last_leg_target = self.nominal.copy()   # last target sent, leg frame
        self.last_action = np.zeros(8)
        self.action_hist = [np.zeros(8) for _ in range(3)]
        self.step_count = 0
        self.stand_height = self._measure_stand()
        self.action_avg = np.zeros(8)                # about one second's running average of the sent actions
        self._ep = {}

    def active_terms(self):
        """The objectives this config actually uses (non-zero weight), in display order."""
        return [t for t in REWARD_TERMS if self.w[t] != 0]

    def _set_episode_params(self, mass, friction, torque, speed, latency):
        """Set this episode's physical conditions: body mass (x), paw friction, servo torque (x),
        servo top speed (x) and command latency (s). The viewer's non-random configs use 1/1/1."""
        for link in self._links:
            m, inertia = self._base_dyn[link]
            if m > 0:
                self.p.changeDynamics(self.robot, link, mass=m * mass,
                                      localInertiaDiagonal=[i * mass for i in inertia])
        for link in self.foot_ids:
            self.p.changeDynamics(self.robot, link, lateralFriction=friction)
        self.ep_torque = self.max_torque * torque
        self.ep_speed = self.max_speed * speed
        self.ep_latency = latency
        self.ep_params = {"mass_scale": mass, "foot_friction": friction, "torque_scale": torque,
                          "speed_scale": speed, "latency_s": latency}

    def _draw(self, key, default):
        """A random value from the [lo, hi] range named `key` in [randomize], or `default` if there is none."""
        r = self.rand.get(key)
        return float(self.np_random.uniform(r[0], r[1])) if r else default

    def _pace(self):
        """Viewer only: wait until this physics step is due on the wall clock, so playback runs at
        real speed even when drawing takes time (a fixed sleep per step would fall behind)."""
        now = time.perf_counter()
        if self._next_tick is None or now - self._next_tick > 0.25:
            self._next_tick = now
        self._next_tick += self.sim_dt
        delay = self._next_tick - time.perf_counter()
        if delay > 0:
            time.sleep(delay)

    # ------------------------------------------------------------------ setup helpers
    def _dress_up(self):
        p = self.p
        p.configureDebugVisualizer(p.COV_ENABLE_GUI, 0)
        p.configureDebugVisualizer(p.COV_ENABLE_SHADOWS, 1)
        p.changeVisualShape(self.plane, -1, rgbaColor=GROUND_COLOR)
        p.changeVisualShape(self.robot, -1, rgbaColor=BODY_COLOR)
        for j in range(p.getNumJoints(self.robot)):
            color = LEG_COLOR if j in JOINT_IDS else BODY_COLOR
            p.changeVisualShape(self.robot, j, rgbaColor=color)

    def _place(self, leg_angles, height, roll=0.0, pitch=0.0, yaw=START_YAW):
        q = SIDE * leg_angles
        self.p.resetBasePositionAndOrientation(self.robot, [0, 0, height],
                                               self.p.getQuaternionFromEuler([roll, pitch, yaw]))
        self.p.resetBaseVelocity(self.robot, [0, 0, 0], [0, 0, 0])
        for k, j in enumerate(JOINT_IDS):
            self.p.resetJointState(self.robot, j, q[k], 0.0)
        self.servo_target = q.copy()

    def _hold(self, seconds):
        for _ in range(int(round(seconds / self.sim_dt))):
            self._motors(self.servo_target)
            self.p.stepSimulation()

    def _motors(self, q_target):
        self.p.setJointMotorControlArray(self.robot, JOINT_IDS, self.p.POSITION_CONTROL,
                                         targetPositions=q_target.tolist(),
                                         forces=[self.ep_torque] * 8,
                                         positionGains=self.kp, velocityGains=self.kd)

    def _measure_stand(self):
        """Stand the dog up once to learn its standing height and where each paw tip sits on its lower leg."""
        self._place(self.nominal, 0.12)
        self._hold(1.0)
        self.paw_local = []                      # paw tip in each lower-leg link's own frame
        for link in self.foot_ids:
            pts = [c[5] for c in self.p.getContactPoints(self.robot, self.plane, linkIndexA=link)]
            if not pts:
                raise RuntimeError(f"paw {FOOT_LINKS[link]} is not on the floor in the standing pose")
            state = self.p.getLinkState(self.robot, link, computeForwardKinematics=1)
            inv_pos, inv_orn = self.p.invertTransform(state[4], state[5])
            local, _ = self.p.multiplyTransforms(inv_pos, inv_orn, np.mean(pts, axis=0).tolist(), [0, 0, 0, 1])
            self.paw_local.append(local)
        self.paw_floor_z = self._paws()[:, 2].copy()      # paw-tip height while standing (about 0)
        return self.p.getBasePositionAndOrientation(self.robot)[0][2]

    # ------------------------------------------------------------------ state readout
    def _paws(self):
        """World position of the four paw tips, in FOOT_LINKS order."""
        states = self.p.getLinkStates(self.robot, self.foot_ids, computeForwardKinematics=1)
        return np.array([self.p.multiplyTransforms(s[4], s[5], local, [0, 0, 0, 1])[0]
                         for s, local in zip(states, self.paw_local)])

    def _body_state(self):
        pos, orn = self.p.getBasePositionAndOrientation(self.robot)
        rot = np.array(self.p.getMatrixFromQuaternion(orn)).reshape(3, 3)   # columns = body axes in world
        g = rot.T @ np.array([0.0, 0.0, -1.0])       # gravity direction seen from the body (what an accelerometer reads)
        # body +y is the dog's forward axis, +x its right side, +z up
        roll = np.arctan2(g[0], -g[2])
        pitch = np.arctan2(g[1], -g[2])
        tilt = np.arccos(np.clip(-g[2], -1.0, 1.0))
        _, ang_world = self.p.getBaseVelocity(self.robot)
        w = rot.T @ np.array(ang_world)
        gyro = np.array([w[1], w[0], w[2]])          # roll rate, pitch rate, yaw rate
        yaw = self.p.getEulerFromQuaternion(orn)[2]
        fwd = rot[:2, 1] / (np.linalg.norm(rot[:2, 1]) + 1e-9)   # where the nose points, on the floor plane
        return np.array(pos), roll, pitch, tilt, gyro, yaw, fwd

    def _joint_state(self):
        states = self.p.getJointStates(self.robot, JOINT_IDS)
        q = np.array([s[0] for s in states])
        qd = np.array([s[1] for s in states])
        tau = np.array([s[3] for s in states])
        return q, qd, tau

    def _tilt_reading(self, roll, pitch, yaw):
        """What the tilt sensor reports for these true angles: noise, then rounding to its printed step."""
        v = np.array([roll, pitch, yaw]) + self.np_random.normal(0.0, self.imu_angle_noise, 3)
        if self.imu_quantum > 0:
            v = np.round(v / self.imu_quantum) * self.imu_quantum
        return v

    def _sense(self, roll, pitch, yaw, dt, first=False):
        """Laika's way of getting turning rates (2026-11-14): the sensor gives angles only, so a rate
        is the change between two reads divided by the time between them. A read that does not come
        back leaves the previous angles and rates in place. Returns (roll, pitch, rates)."""
        if first:
            self._imu_last = self._tilt_reading(roll, pitch, yaw)
            self._imu_rates = np.zeros(3)
            self._imu_age = 0.0
        else:
            self._imu_age += dt
            if not (self.imu_miss_prob and self.np_random.random() < self.imu_miss_prob):
                new = self._tilt_reading(roll, pitch, yaw)
                d = new - self._imu_last
                d[2] = np.arctan2(np.sin(d[2]), np.cos(d[2]))
                self._imu_rates = d / max(self._imu_age, 1e-6)
                self._imu_last, self._imu_age = new, 0.0
        return self._imu_last[0], self._imu_last[1], self._imu_rates

    def _obs(self, roll, pitch, gyro, yaw=0.0, dt=None, first=False):
        # sensor noise goes on what the policy sees, never on the reward
        if self.diff_rates:
            roll, pitch, gyro = self._sense(roll, pitch, yaw, self.ctrl_dt if dt is None else dt, first)
            yaw_read = self._imu_last[2]                 # the yaw the sensor last reported (noise, 0.1 deg steps)
        else:
            yaw_read = yaw + self.np_random.normal(0.0, self.imu_angle_noise)
            if self.imu_angle_noise or self.imu_rate_noise:
                roll = roll + self.np_random.normal(0.0, self.imu_angle_noise)
                pitch = pitch + self.np_random.normal(0.0, self.imu_angle_noise)
                gyro = gyro + self.np_random.normal(0.0, self.imu_rate_noise, 3)
        # Heading error: sensor yaw minus the goal direction. The controlling computer knows the goal
        # (the yaw it wants, e.g. the reading when it started walking), so the real dog can supply this.
        tail = []
        if self.obs_heading:
            e = yaw_read - self._ep["goal_yaw"]
            tail = [float(np.arctan2(np.sin(e), np.cos(e)))]
        if self.obs_mode == "imu_commands":
            return np.concatenate([[roll, pitch], gyro, *self.action_hist, tail]).astype(np.float32)
        if self.obs_mode == "imu_commands_clock":
            angle = 2.0 * np.pi * self.phase             # the clock as a point on a circle, so 0.99 and 0.0 are neighbours
            return np.concatenate([[roll, pitch], gyro, *self.action_hist,
                                   [np.sin(angle), np.cos(angle)], tail]).astype(np.float32)
        q, qd, _ = self._joint_state()
        q_leg = (SIDE * q - self.nominal) / self.action_scale
        qd_leg = SIDE * qd / self.max_speed
        return np.concatenate([q_leg, qd_leg, [roll, pitch], gyro, self.last_action, tail]).astype(np.float32)

    def contact_links(self):
        """Robot link ids currently touching the floor (-1 = the body itself)."""
        return {c[3] for c in self.p.getContactPoints(self.robot, self.plane)}

    # ------------------------------------------------------------------ gym API
    def reset(self, *, seed=None, options=None):
        super().reset(seed=seed)
        r, rng = self.cfg["reset"], self.np_random
        pose_noise = np.deg2rad(r["pose_noise_deg"])
        tilt_noise = np.deg2rad(r["tilt_noise_deg"])
        yaw_noise = np.deg2rad(r["yaw_noise_deg"])

        leg = np.clip(self.nominal + rng.uniform(-pose_noise, pose_noise, 8), self.limit_lo, self.limit_hi)
        self._set_episode_params(self._draw("mass_scale", 1.0),
                                 self._draw("foot_friction", self.cfg["sim"]["foot_friction"]),
                                 self._draw("torque_scale", 1.0), self._draw("speed_scale", 1.0),
                                 self._draw("latency_s", self.latency_nominal))
        self._place(leg, self.stand_height + 0.005,
                    roll=rng.uniform(-tilt_noise, tilt_noise),
                    pitch=rng.uniform(-tilt_noise, tilt_noise),
                    yaw=START_YAW + rng.uniform(-yaw_noise, yaw_noise))
        self._hold(r["settle_s"])
        self.sent_command = self.servo_target.copy()
        self.last_leg_target = leg.copy()

        self.last_action = (leg - self.nominal) / self.action_scale
        self.action_hist = [self.last_action.copy() for _ in range(3)]      # newest first
        self.step_count = 0
        pos, roll, pitch, _, gyro, yaw, fwd = self._body_state()
        paws = self._paws()
        # per paw: None while on the floor, else [where it lifted off (ahead of the body, m),
        # highest point so far, physics steps in the air]
        self._swing = [None] * 4
        self._stance_reach = [float((paws[i, :2] - pos[:2]) @ fwd) for i in range(4)]
        self.action_avg = np.zeros(8)
        self._vel_hist.clear()
        self.phase = float(rng.uniform(0.0, 1.0)) if self.gait else 0.0     # start anywhere in the cycle
        goal_yaw = START_YAW if self.goal == "world" else yaw      # the direction that counts as straight
        self._ep = {"terms": dict.fromkeys(REWARD_TERMS, 0.0), "start": pos.copy(), "yaw0": yaw,
                    "goal_yaw": goal_yaw, "goal_dir": np.array([-np.sin(goal_yaw), np.cos(goal_yaw)]),
                    "gate_sum": 0.0, "head_abs_sum": 0.0, "cross_abs_sum": 0.0, "yaw_sq": 0.0,
                    "abs_err_prev": abs(float(np.arctan2(np.sin(yaw - goal_yaw), np.cos(yaw - goal_yaw)))),
                    "lift_sum": 0.0, "unplanted": 0, "strides": 0,
                    "height_sum": 0.0, "tilt_sum": 0.0, "steps": 0, "step_len_sum": 0.0, "step_clear_sum": 0.0,
                    "landings": 0, "substeps": 0, "z_sum": 0.0, "z_sq_sum": 0.0, "slip_sum": 0.0,
                    "off_paw": 0, "paw_down": [0, 0, 0, 0], "stalls": 0}
        if self.render_mode == "human":
            self._follow_camera(pos)
        return self._obs(roll, pitch, gyro, yaw, first=True), {}

    def step(self, action):
        w = self.w
        action = np.clip(np.asarray(action, dtype=np.float64), -1.0, 1.0)

        leg_target = np.clip(self.nominal + action * self.action_scale, self.limit_lo, self.limit_hi)
        if self.max_target_step is not None:
            # The real firmware drops a command sent while the last move is still running, so the
            # target may only move as far as the servos can finish within one control step.
            leg_target = self.last_leg_target + np.clip(leg_target - self.last_leg_target,
                                                        -self.max_target_step, self.max_target_step)
        if self.quantum > 0:
            leg_target = np.round(leg_target / self.quantum) * self.quantum
        leg_target = np.clip(leg_target, self.limit_lo, self.limit_hi)
        self.last_leg_target = leg_target
        action = (leg_target - self.nominal) / self.action_scale      # what was actually sent
        command = SIDE * leg_target

        start_xy = self.p.getBasePositionAndOrientation(self.robot)[0][:2]
        max_move = self.ep_speed * self.sim_dt
        ep = self._ep
        energy = bob = rock = slip = z_sum = lift = yaw_sq = 0.0
        off_paw = 0                       # physics steps in which something other than a paw touched the floor
        unplanted = 0                     # paw-steps off the floor while the rhythm wanted that paw down
        step_reward, stride_reward, step_events = 0.0, 0.0, []
        # A stalled command: the link takes much longer than one control period to report back, so
        # the loop sends nothing new and the dog carries on with this command for that long.
        n_sub = self.repeat
        if self.stall_prob and self.np_random.random() < self.stall_prob:
            stall = self.np_random.uniform(self.stall_s[0], self.stall_s[1])
            n_sub += int(round(stall / self.sim_dt))
            ep["stalls"] += 1
        step_dt = n_sub * self.sim_dt
        for i in range(n_sub):
            # the command takes effect after the link latency; until then the old one is still in force
            active = self.sent_command if i * self.sim_dt < self.ep_latency else command
            # the servo setpoint slews toward the command at the servo's top speed
            self.servo_target += np.clip(active - self.servo_target, -max_move, max_move)
            self._motors(self.servo_target)
            if i == 0 and self.kick_prob and self.np_random.random() < self.kick_prob:
                _, korn = self.p.getBasePositionAndOrientation(self.robot)
                nose = np.array(self.p.getMatrixFromQuaternion(korn)).reshape(3, 3)[:, 1]    # body +y in the world frame
                klin, kang = self.p.getBaseVelocity(self.robot)
                kick = self.np_random.uniform(self.kick_rad_s[0], self.kick_rad_s[1]) * self.np_random.choice([-1.0, 1.0])
                self.p.resetBaseVelocity(self.robot, klin, (np.array(kang) + kick * nose).tolist())
            self.p.stepSimulation()
            _, qd, tau = self._joint_state()
            energy += float(np.sum(np.abs(tau * qd))) * self.sim_dt

            # --- everything below is measured every physics step, so nothing between two commands is missed
            (bx, by, bz), (qx, qy, qz, qw) = self.p.getBasePositionAndOrientation(self.robot)
            lin, ang = self.p.getBaseVelocity(self.robot)
            bob += lin[2] ** 2                                   # torso moving up/down
            rock += ang[0] ** 2 + ang[1] ** 2                    # torso rolling/pitching
            yaw_sq += ang[2] ** 2                                # nose swinging left/right
            z_sum += bz
            ep["z_sq_sum"] += bz * bz
            # where the nose points on the floor plane (the body's +y axis)
            fx, fy = 2.0 * (qx * qy - qw * qz), 1.0 - 2.0 * (qx * qx + qz * qz)
            norm = (fx * fx + fy * fy) ** 0.5 + 1e-9
            fx, fy = fx / norm, fy / norm

            links = self.p.getLinkStates(self.robot, self.foot_ids, computeLinkVelocity=1, computeForwardKinematics=1)
            tips = [self.p.multiplyTransforms(s[4], s[5], local, [0, 0, 0, 1])[0]
                    for s, local in zip(links, self.paw_local)]
            down, slide, other = [False] * 4, [0.0] * 4, False
            for c in self.p.getContactPoints(self.robot, self.plane):
                n = self._foot_index.get(c[3])
                if n is None:
                    other = True                                 # a knee, upper leg or the belly
                    continue
                cx, cy, cz = c[5]
                tx, ty, tz = tips[n]
                if (cx - tx) ** 2 + (cy - ty) ** 2 + (cz - tz) ** 2 > PAW_RADIUS ** 2:
                    other = True                                 # the lower leg is lying on the floor
                    continue
                down[n] = True
                # speed of the paw at the point where it touches the floor: zero for a planted or
                # rolling paw, more when it slides
                (mx, my, mz), v, om = links[n][0], links[n][6], links[n][7]
                rx, ry, rz = cx - mx, cy - my, cz - mz
                sx = v[0] + om[1] * rz - om[2] * ry
                sy = v[1] + om[2] * rx - om[0] * rz
                slide[n] = max(slide[n], (sx * sx + sy * sy) ** 0.5)
            slip += sum(slide)
            off_paw += other

            # stepping: when a lifted paw lands, score how far forward it was carried and how high it was lifted
            for n in range(4):
                tx, ty, tz = tips[n]
                sw = self._swing[n]
                if down[n]:
                    ep["paw_down"][n] += 1
                    reach = (tx - bx) * fx + (ty - by) * fy      # how far ahead of the body centre this paw is
                    if sw is not None:
                        if sw[2] >= self.min_air_substeps:
                            length = reach - sw[0]
                            clearance = max(sw[1], tz) - self.paw_floor_z[n]
                            quality = float(np.clip(length / w["step_length"], 0, 1)
                                            * np.clip(clearance / w["step_clearance"], 0, 1))
                            step_reward += w["step"] * (quality - w["step_hop_cost"])
                            # the step itself: how far forward the paw was carried, as a share of a full
                            # stride. Squared, so one full stride pays more than two half ones.
                            carried = min(max(length / w["stride_length"], 0.0), 1.0)
                            stride_reward += w["stride"] * carried ** 2
                            ep["strides"] += carried >= 0.5
                            step_events.append({"paw": FOOT_LINKS[self.foot_ids[n]], "length": length,
                                                "clearance": clearance, "quality": quality, "pos": [tx, ty, tz]})
                        self._swing[n] = None
                    self._stance_reach[n] = reach
                elif sw is None:
                    self._swing[n] = [self._stance_reach[n], tz, 1]
                else:
                    sw[1] = max(sw[1], tz)
                    sw[2] += 1

            # rhythm: is each paw doing what the clock says it should right now?
            if self.gait:
                period, ratio, starts = self.gait
                now = self.phase + i * self.sim_dt / period
                for n in range(4):
                    turn = (now - starts[n]) % 1.0               # this paw's place in its own cycle
                    if turn < ratio:                             # its turn to be in the air
                        # scored only in the middle of the turn, to leave room for lifting and landing
                        if 0.2 * ratio <= turn <= 0.8 * ratio:
                            lift += min(max((tips[n][2] - self.paw_floor_z[n]) / w["lift_height"], 0.0), 1.0)
                    elif ratio + 0.05 <= turn <= 0.95 and not down[n]:
                        unplanted += 1                           # should be standing on it
            if self.render_mode == "human":
                self._pace()

        if self.gait:
            self.phase = (self.phase + step_dt / self.gait[0]) % 1.0
        self.sent_command = command
        pos, roll, pitch, tilt, gyro, yaw, fwd = self._body_state()
        moved = (pos[:2] - np.array(start_xy)) / step_dt         # mean velocity over this control step
        vx = float(moved[0])                                      # along world x (the old "forward" term)
        # "nose" goal: speed is counted along wherever the nose points now. "world" goal: along a fixed line.
        axis = ep["goal_dir"] if self.goal == "world" else fwd
        v_ahead = float(moved @ axis)
        v_side = float(moved[0] * axis[1] - moved[1] * axis[0])   # to the right of that direction
        turned = float(np.arctan2(np.sin(yaw - ep["goal_yaw"]), np.cos(yaw - ep["goal_yaw"])))   # heading error
        off = pos[:2] - ep["start"][:2]
        cross = float(off[0] * ep["goal_dir"][1] - off[1] * ep["goal_dir"][0])   # sideways distance from the goal line
        # earnings for moving are cut when the nose is off the goal direction (walk10): exp(-(error / gate)^2)
        gate = float(np.exp(-(turned / w["heading_gate"]) ** 2)) if w["heading_gate"] > 0 else 1.0
        gated = GATE_TERMS[w["gate_terms"]]
        # walk13: pay for the heading error getting smaller this step, charge the same for it growing.
        # Over an episode this adds up to (error at the start - error at the end), so wobbling earns nothing.
        progress = w["progress"] * (ep["abs_err_prev"] - abs(turned))
        ep["abs_err_prev"] = abs(turned)
        fell = bool(tilt > self.cfg["episode"]["fall_tilt_rad"]
                    or pos[2] < self.cfg["episode"]["fall_height_frac"] * self.stand_height)

        self.action_avg += (action - self.action_avg) * min(1.0, step_dt / 1.0)
        self._vel_hist.append((v_ahead, v_side))
        avg_ahead, avg_side = np.mean(self._vel_hist, axis=0)    # over the last track_window commands
        k = self.rate_scale * n_sub / self.repeat                # a stalled step lasts longer and counts for more
        terms = {
            "track": float(gate * k * w["track"] * np.exp(-((avg_ahead - w["track_speed"]) ** 2 + avg_side ** 2)
                                                          / w["track_sigma"] ** 2)),
            "forward": float(k * w["forward"] * min(vx, w["forward_cap"])),
            "step": float(step_reward),
            "stride": float(gate * stride_reward),
            # 1.0 = every paw fully lifted through the scored middle of its turn
            "lift": float(k * w["lift"] * lift / (n_sub * 4 * self.gait[1] * 0.6)) if self.gait else 0.0,
            "alive": float(k * w["alive"]),
            "progress": float(progress),
            "plant": float(-k * w["plant"] * unplanted / n_sub),
            "heading": float(-k * w["heading"] * turned ** 2),
            "yawrate": float(-k * w["yawrate"] * yaw_sq / n_sub),
            "cross": float(-k * w["cross"] * cross ** 2),
            "bob": float(-k * w["bob"] * bob / n_sub),
            "rock": float(-k * w["rock"] * rock / n_sub),
            "tilt": float(-k * w["tilt"] * (w["roll_weight"] * roll ** 2 + pitch ** 2)),
            "height": float(-k * w["height"] * ((z_sum / n_sub - self.stand_height) / self.stand_height) ** 2),
            "slip": float(-k * w["slip"] * slip / n_sub),
            "contact": float(-k * w["contact"] * off_paw / n_sub),
            "stance": float(-k * w["stance"] * np.mean(self.action_avg ** 2)),
            "jerk": float(-w["jerk"] * np.sum((action - self.last_action) ** 2)),
            "energy": float(-k * w["energy"] * energy / step_dt),
            "fall": float(-w["fall"]) if fell else 0.0,
        }
        if "lift" in gated:                                       # walk12: the gate cuts every earning
            terms["lift"] *= gate
            terms["alive"] *= gate
        if self.combine == "multiply":
            # Penalties take away a share of what the dog earned this step instead of being subtracted:
            #     reward = earned * exp(penalties / penalty_scale) - fall
            # A dog that earns little loses little, so trying to move is never worse than standing
            # still, and the reward never goes negative (no reason to fall over to stop the pain).
            # Each penalty is then shown as its share of the loss, so the terms still add up to the reward.
            earned = sum(v for t, v in terms.items() if REWARD_INFO[t][0] == "+" and t not in OUTSIDE_SHARE)
            penalties = sum(v for t, v in terms.items() if REWARD_INFO[t][0] == "-" and t not in OUTSIDE_SHARE)
            if earned > 0 and penalties < 0:
                lost = earned * (1.0 - float(np.exp(penalties / (k * self.penalty_scale))))
                for t in terms:
                    if REWARD_INFO[t][0] == "-" and t not in OUTSIDE_SHARE:
                        terms[t] = -lost * terms[t] / penalties
        reward = float(sum(terms.values()))

        self.last_action = action
        self.action_hist = [action.copy(), *self.action_hist[:2]]
        self.step_count += 1
        truncated = self.step_count >= self.max_steps and not fell

        for k, v in terms.items():
            ep["terms"][k] += v
        ep["height_sum"] += pos[2]
        ep["tilt_sum"] += tilt
        ep["landings"] += len(step_events)
        ep["substeps"] += n_sub
        ep["z_sum"] += z_sum
        ep["gate_sum"] += gate
        ep["head_abs_sum"] += abs(turned)
        ep["cross_abs_sum"] += abs(cross)
        ep["slip_sum"] += slip
        ep["off_paw"] += off_paw
        ep["lift_sum"] += lift
        ep["unplanted"] += unplanted
        for e in step_events:
            if e["quality"] >= 0.5:                              # count only landings that look like real steps
                ep["steps"] += 1
                ep["step_len_sum"] += e["length"]
                ep["step_clear_sum"] += e["clearance"]

        info = {"reward_terms": terms, "vx": vx, "fell": fell, "step_events": step_events}
        if fell or truncated:
            n = self.step_count
            secs = ep["substeps"] * self.sim_dt
            info["episode_terms"] = dict(ep["terms"])
            info["episode_stats"] = {
                "distance_x": float(pos[0] - ep["start"][0]),
                "drift_y": float(pos[1] - ep["start"][1]),
                "yaw_change": float(np.arctan2(np.sin(yaw - ep["yaw0"]), np.cos(yaw - ep["yaw0"]))),
                # walk10: error against the goal direction (world +x), which is not the start direction
                # any more. The first two are the numbers to compare when judging "straight".
                "heading_err_mean_abs": float(ep["head_abs_sum"] / n),
                "heading_err_final_abs": abs(turned),
                "cross_final_abs": abs(cross),
                "cross_mean_abs": float(ep["cross_abs_sum"] / n),
                "heading_gate_mean": float(ep["gate_sum"] / n),
                "mean_speed": float((pos[0] - ep["start"][0]) / secs),
                "mean_height_frac": float(ep["height_sum"] / n / self.stand_height),
                "mean_tilt": float(ep["tilt_sum"] / n),
                "seconds": float(secs),
                "fell": float(fell),
                "landings_per_s": float(ep["landings"] / secs),          # every paw touchdown, all four paws
                "real_steps_per_s": float(ep["steps"] / secs),           # touchdowns scoring at least half marks
                "mean_step_length": float(ep["step_len_sum"] / max(ep["steps"], 1)),
                "mean_step_clearance": float(ep["step_clear_sum"] / max(ep["steps"], 1)),
                # sizes, so that left and right do not cancel when episodes are averaged
                "turn_abs": abs(turned),
                "drift_abs": abs(float(pos[1] - ep["start"][1])),
                # torso bobbing: how much the body height varies (standard deviation, m)
                "bob_height_std": float(max(ep["z_sq_sum"] / ep["substeps"] - (ep["z_sum"] / ep["substeps"]) ** 2, 0.0) ** 0.5),
                # sliding speed of the paws that are on the floor, added over the four paws (m/s)
                "paw_slip": float(ep["slip_sum"] / ep["substeps"]),
                "off_paw_frac": float(ep["off_paw"] / ep["substeps"]),   # time something other than a paw is down
                # rhythm (0 when there is no clock): how fully paws are lifted on their turn (0..1), and
                # how many paws on average are off the floor when they should be planted
                "gait_lift": float(ep["lift_sum"] / (ep["substeps"] * 4 * self.gait[1] * 0.6)) if self.gait else 0.0,
                "gait_unplanted": float(ep["unplanted"] / ep["substeps"]),
                # landings in which the paw was carried forward at least half a full stride
                "strides_per_s": float(ep["strides"] / secs),
                "stalls": float(ep["stalls"]),                           # commands that stalled this episode
                **{f"duty_{name}": ep["paw_down"][j] / ep["substeps"] for j, name in enumerate(FOOT_LINKS.values())},
            }
        if self.render_mode == "human":
            self._follow_camera(pos)
        return self._obs(roll, pitch, gyro, yaw, dt=step_dt), reward, fell, truncated, info

    # ------------------------------------------------------------------ rendering
    def _follow_camera(self, pos):
        """Keep the dog centred. After the first frame the viewer's own angle/zoom is kept, so the mouse still works."""
        target = [pos[0], pos[1], 0.05]
        if self._camera_frames < 20:
            # The window applies camera changes a moment later, so hold the starting view for the
            # first frames before trusting what the viewer reports back.
            self.p.resetDebugVisualizerCamera(cameraDistance=0.6, cameraYaw=-35, cameraPitch=-22,
                                              cameraTargetPosition=target)
            self._camera_frames += 1
            return
        cam = self.p.getDebugVisualizerCamera()
        self.p.resetDebugVisualizerCamera(cameraDistance=cam[10], cameraYaw=cam[8], cameraPitch=cam[9],
                                          cameraTargetPosition=target)

    def render(self):
        if self.render_mode == "rgb_array":
            return self.frame()
        return None

    def frame(self, width=320, height=240, yaw=0.0, pitch=-12.0, distance=0.42):
        """Off-screen camera image following the dog (works without a window)."""
        pos = self.p.getBasePositionAndOrientation(self.robot)[0]
        view = self.p.computeViewMatrixFromYawPitchRoll([pos[0], pos[1], 0.04], distance, yaw, pitch, 0, 2)
        proj = self.p.computeProjectionMatrixFOV(45, width / height, 0.01, 5.0)
        img = self.p.getCameraImage(width, height, view, proj, renderer=self.p.ER_TINY_RENDERER)[2]
        return np.reshape(img, (height, width, 4))[:, :, :3].astype(np.uint8)

    def close(self):
        try:
            self.p.disconnect()
        except pybullet.error:
            pass
