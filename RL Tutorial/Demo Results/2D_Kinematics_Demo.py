import sys
import gymnasium as gym
from gymnasium import spaces
import numpy as np
import yaml
import matplotlib.pyplot as plt
from matplotlib.collections import LineCollection
from matplotlib.patches import Circle
from matplotlib.lines import Line2D
from enum import Enum
from typing import Optional
from race_env import RaceEnv, segment_intersection
from pathlib import Path

# Make dubins_preplanner importable directly without modifying that folder.
_DUBINS_DIR = Path(__file__).resolve().parents[2] / "dubins_preplanner"
if str(_DUBINS_DIR) not in sys.path:
    sys.path.insert(0, str(_DUBINS_DIR))
from dubins import shortest_path
from dubins_env import DubinsGateEnv

_DUBINS_PLAN_CACHE = {}


def _segment_distances(path, centers):
    """Closest distance from each pylon center to a polyline trajectory."""
    path, centers = np.asarray(path, dtype=float), np.asarray(centers, dtype=float)
    if len(path) < 2:
        return np.linalg.norm(centers - path[0], axis=-1)
    a, ab = path[:-1, None, :], np.diff(path, axis=0)[:, None, :]
    t = np.clip(np.sum((centers - a) * ab, axis=-1) / np.maximum(np.sum(ab * ab, axis=-1), 1e-12), 0.0, 1.0)
    return np.linalg.norm(centers - (a + t[..., None] * ab), axis=-1).min(axis=0)


def _sample_dubins_leg(dubins_path, ds, max_turn_rate_rad_s, v_min, v_max, lookahead_m, offset=None):
    """Sample a DubinsPath into dense arrays for fast per-step cross-track and turn-speed lookups."""
    shift = np.zeros(2) if offset is None else np.asarray(offset, dtype=float)
    segs = dubins_path.segments()
    if not segs:
        xy = np.asarray(dubins_path.start[:2], dtype=float) + shift
        th = float((dubins_path.start[2] + np.pi) % (2.0 * np.pi) - np.pi)
        return dict(xy=xy[None], tangent=np.array([[np.cos(th), np.sin(th)]]), heading=np.array([th]),
                    s_remaining=np.array([0.0]), turn_dir=np.array([0.0]), v_req=np.array([float(v_max)]),
                    lookahead_idx=np.array([0]), radius=float(dubins_path.radius))

    # Sample each line/arc segment while tracking arc length, turn direction, and required turn speed.
    xy_l, th_l, s_l, dir_l, vreq_l, s_cur = [], [], [], [], [], 0.0
    for i, seg in enumerate(segs):
        local_s = np.linspace(0.0, seg.length, max(2, int(np.ceil(seg.length / ds)) + 1))[1 if i else 0:]
        poses = seg.poses_at(local_s)
        xy_l.append(poses[:, :2] + shift)
        th_l.append((poses[:, 2] + np.pi) % (2.0 * np.pi) - np.pi)
        s_l.append(s_cur + local_s)
        dir_l.append(np.full(len(local_s), float(seg.direction)))
        v_turn = float(np.clip(seg.radius * max_turn_rate_rad_s, v_min, v_max)) if seg.direction else np.nan
        vreq_l.append(np.full(len(local_s), v_turn))
        s_cur += seg.length

    heading = np.concatenate(th_l)
    s_along = np.concatenate(s_l)
    total_len = float(s_along[-1])
    la_idx = np.clip(np.searchsorted(s_along, np.minimum(total_len, s_along + lookahead_m)), 0, len(s_along) - 1)
    return dict(xy=np.vstack(xy_l), tangent=np.column_stack((np.cos(heading), np.sin(heading))),
                heading=heading, s_remaining=np.maximum(0.0, total_len - s_along),
                turn_dir=np.concatenate(dir_l), v_req=np.concatenate(vreq_l),
                lookahead_idx=la_idx, radius=float(dubins_path.radius))


def _build_dubins_reference(course_path, radii, v_min, v_cruise, v_max, max_turn_rate_rad_s):
    """Solve and cache the DP-optimal Dubins lap using DubinsGateEnv (single- or multi-radius)."""
    resolved = str(Path(course_path).resolve())
    radii_vals = tuple(float(r) for r in radii)
    key = (resolved, tuple(round(r, 6) for r in radii_vals),
           round(v_min, 4), round(v_cruise, 4), round(v_max, 4), round(max_turn_rate_rad_s, 6))
    if key in _DUBINS_PLAN_CACHE:
        return _DUBINS_PLAN_CACHE[key]

    # Build one DubinsGateEnv per candidate radius so each leg can select its own constant turn radius.
    envs = [
        DubinsGateEnv(resolved, TURN_RADIUS_M=r, SAMPLE_DS_M=0.5,
                      HEADING_OFFSETS_DEG=(-45, -22, 0, 22, 45),
                      PYLON_PENALTY=7.0, OOB_PENALTY=35.0)
        for r in radii_vals
    ]
    n_gates, n_poses = envs[0].n_gates, envs[0].P

    # Score candidate radii per leg: meters for single-radius, estimated lap time for multi-radius.
    if len(envs) == 1:
        best_cost, best_r = envs[0].cost, np.zeros((n_gates, n_poses, n_poses), dtype=int)
    else:
        costs = []
        for e, r in zip(envs, radii_vals):
            v_turn = float(np.clip(r * max_turn_rate_rad_s, v_min, v_max))
            penalties_m = e.cost - e.length_m
            costs.append(np.where(np.isfinite(e.cost), e.length_m / v_turn + penalties_m / v_cruise, np.inf))
        costs = np.stack(costs, axis=0)
        best_r = np.argmin(costs, axis=0)
        best_cost = np.take_along_axis(costs, best_r[None], axis=0)[0]

    # Backward DP across gates 0..n_gates-1 (closing back on G1) to find the optimal lap.
    V = np.zeros((n_gates + 1, n_poses))
    policy = np.zeros((n_gates, n_poses), dtype=int)
    for k in range(n_gates - 1, -1, -1):
        tot = best_cost[k] + V[k + 1][None, :]
        policy[k] = np.argmin(tot, axis=1)
        V[k] = tot[np.arange(n_poses), policy[k]]

    start_idx = int(np.argmin(V[0]))
    if not np.isfinite(V[0, start_idx]):
        raise RuntimeError(f"No collision-free Dubins lap found for {resolved} with radii {radii_vals}")
    seq = [start_idx]
    for k in range(n_gates):
        seq.append(int(policy[k, seq[-1]]))

    leg_radii = [radii_vals[int(best_r[k, seq[k], seq[k + 1]])] for k in range(n_gates)]
    leg_paths = [envs[int(best_r[k, seq[k], seq[k + 1]])].leg_path(k, seq[k], seq[k + 1]) for k in range(n_gates)]
    plan = dict(
        gate_poses=[envs[0].poses[k][seq[k]].copy() for k in range(n_gates)],
        leg_paths=leg_paths,
        leg_radii=leg_radii,
        total_length_m=float(sum(leg.length for leg in leg_paths)),
    )
    _DUBINS_PLAN_CACHE[key] = plan
    return plan

class PureKinematicGrid(gym.Env):
    def __init__(self, grid_size=38, v_max=8.0, a_max=4.92, grid_density=20, lambda_accel=0.0001,
    MAX_TIME=200.0, course_path= None, rewards=None, dt=0.1,
    reward_field_exponent=0.5, num_a_values=9, num_angle_values=7,
    max_turn_rate_deg_s=30.0, course_offset=None, use_dubins=True,
    dubins_turn_radius_m=None, dubins_corridor_m=3.0, dubins_lookahead_m=3.0):
        super().__init__()
        if (isinstance(num_angle_values, (bool, np.bool_))
                or not isinstance(num_angle_values, (int, np.integer))
                or num_angle_values < 3 or num_angle_values % 2 == 0):
            raise ValueError(
                "num_angle_values must be an odd integer >= 3 "
                "(e.g., 3, 5, or 7) so the turn-rate bins include zero; "
                f"got {num_angle_values!r}."
            )
        self.grid_size = grid_size
        self.grid_density = grid_density # how many sub lines appear between whole integer values

        self.v_max = v_max
        self.v_min = 3.39 # m/s: underspeed penalty applies at or below this speed. Stall Speed
        self.v_cruise = 4.83 # airborne starting speed m/s
        self.max_turn_rate_rad_s = np.deg2rad(max_turn_rate_deg_s)

        self.a_max = float(a_max)
        self.num_a_values = int(num_a_values)
        self.num_angle_values = int(num_angle_values)

        self.reward_field_exponent = reward_field_exponent # Postponing this for now

        self.integration_dt = 0.01 # maximum time spacing between analytical trajectory samples
        self.dt = float(dt) # Seconds per action, independent of spatial resolution.
        self.plot_dt = min(self.dt / 10.0, 0.01)

        self.agent_circle = None
        self.trajectory_line = None
        self.plot_path = []
        self.lambda_accel = lambda_accel

        self.MAX_TIME = float(MAX_TIME)
        self.n_steps = 0
        self.elapsed_time = 0.0

        # the state includes [x, y, velocity, direction of velocity (angle in radians, psi)]
        self.INIT_STATE = np.array(
        [grid_size / 2, grid_size / 2, self.v_cruise, 0.0],
        dtype=np.float32,
        )

        self.state = self.INIT_STATE.copy()
        self.state_history = [self.state.copy()]
        self.action_history = []
        self._last_step_path = [self.state[:2].copy()] # stores immediate positions when turning

        # Selecting course yaml file
        if course_path is None:
            course_path = (
            Path(__file__).resolve().parents[2]
            / "ros2_ws/src/pylon_2026_world/purt_course2.yaml"
        )
        self.course_path = Path(course_path)
        self.race_env = RaceEnv(self.course_path)
        # Inside PureKinematicGrid.__init__()

        self.PYLONS = self.race_env.PYLONS
        self.GATES = self.race_env.GATES
        self.n_gates = self.race_env.n_gates
        self.GATE_MARGIN_M = self.race_env.GATE_MARGIN_M
        self.PYLON_FIELD_R_M = self.race_env.PYLON_FIELD_R_M

        # Shift pylons (and gates, which share their arrays) so course & Dubins frames match.
        self.course_offset = np.zeros(2) if course_offset is None else np.asarray(course_offset, dtype=float).reshape(2)
        if np.any(self.course_offset != 0.0):
            for pylon in self.PYLONS:
                pylon["xy"] += self.course_offset

        # Configure candidate Dubins turn radii (defaults to cruise, mid, and high-speed turns).
        self.use_dubins = bool(use_dubins)
        self.dubins_corridor_m = float(dubins_corridor_m)
        self.dubins_lookahead_m = float(dubins_lookahead_m)
        if dubins_turn_radius_m is None:
            speeds = sorted({round(self.v_cruise, 4), round(0.5 * (self.v_cruise + self.v_max), 4),
                             round(max(self.v_cruise, self.v_max - 0.5), 4)})
            self.dubins_radii = tuple(float(v / self.max_turn_rate_rad_s) for v in speeds)
        else:
            raw_r = (dubins_turn_radius_m,) if np.ndim(dubins_turn_radius_m) == 0 else dubins_turn_radius_m
            self.dubins_radii = tuple(float(r) for r in raw_r)
            if not self.dubins_radii or any(r <= 0.0 for r in self.dubins_radii):
                raise ValueError(f"dubins_turn_radius_m must contain positive values; got {self.dubins_radii!r}.")

        self.dubins_plan = self.dubins_gate_poses = self.dubins_leg_paths = None
        self.dubins_leg_radii = self.dubins_legs = self._approach_leg = None
        if self.use_dubins:
            self._init_dubins_reference()

        self.REWARDS = {
            "neutral": -2.0,
            "midpoint": 9000.0,
            "endpoint": 24000.0,
            "pylon_field": -500.0,
            "overspeed": -1500.0,
            "underspeed": -5.0,
            "out_of_bounds": -20000.0,
            "crash": -20000.0,
            "reward_field": 1.0,
            "progress": 50.0,
            "dubins_progress": 50.0,
            "dubins_cross_track": -3.0,
            "dubins_excess_deviation": -25.0,
            "dubins_heading": 2.0,
            "dubins_turn_speed_err": -10.0,
            "dubins_turn_vel_change": -3.0,
        }
        if rewards is not None:
            self.REWARDS.update(rewards)
        self.q = 0

        # Observation space: [x, y, speed, psi, q] + 5 Dubins tracking features when use_dubins=True.
        low = [0.0, 0.0, self.v_min, -np.pi, 0.0]
        high = [self.grid_size - 1, self.grid_size - 1, self.v_max, np.pi, self.n_gates]
        if self.use_dubins:
            diag = float(np.hypot(self.grid_size, self.grid_size))
            self._max_dubins_dist = float(max(2.0 * diag, self.dubins_plan["total_length_m"]))
            self._max_cte = diag
            self._max_speed_err = float(self.v_max - self.v_min)
            low += [0.0, -self._max_cte, -np.pi, -1.0, -self._max_speed_err]
            high += [self._max_dubins_dist, self._max_cte, np.pi, 1.0, self._max_speed_err]
        self.observation_space = spaces.Box(
            low=np.array(low, dtype=np.float32),
            high=np.array(high, dtype=np.float32),
            shape=(len(low),), dtype=np.float32,
        )

        # Bin counts are exact; turn_values contains heading rates in rad/s.
        self.accel_values = np.linspace(-self.a_max, self.a_max, self.num_a_values)
        self.turn_values = np.linspace(
            -self.max_turn_rate_rad_s, self.max_turn_rate_rad_s,
            self.num_angle_values,
        )

        #Creates dictionary with each combination of accel and turn rate
        self.action_to_control = {
            i * self.num_angle_values + j: (float(a), float(w))
            for i, a in enumerate(self.accel_values)
            for j, w in enumerate(self.turn_values)
        }

        self.action_space = spaces.Discrete(len(self.action_to_control))

        
        self.fig = None
        self.ax = None

    def reset(self, seed: Optional[int] = None, x=None, y=None, speed=None, psi_deg=None, options=None): # resets the environment to the default starting state
        super().reset(seed=seed)
        self.q = 0

        initial_speed = self.v_cruise if speed is None else float(speed)

        if not (self.v_min <= initial_speed <= self.v_max):
            raise ValueError("Initial airborne speed must lie in [v_min, v_max]")

        initial_angle = 0.0 if psi_deg is None else np.deg2rad(psi_deg)

        self.state = np.array([self.INIT_STATE[0] if x is None else x, 
                               self.INIT_STATE[1] if y is None else y, 
                               initial_speed, 
                               self.wrap_angle(initial_angle)], dtype=np.float32)

        self.n_steps = 0
        self.elapsed_time = 0.0
        self.state_history = [self.state.copy()]
        self.action_history = []
        self.plot_path = []
        self._last_step_path = [self.state[:2].copy()]
        if self.use_dubins:
            self._build_approach_leg(self.state)

        return self.get_observation(), self.get_info()

    def _init_dubins_reference(self):
        """Load cached multi-radius DP Dubins lap and shift poses/legs into this grid frame."""
        self.dubins_plan = _build_dubins_reference(
            self.course_path, self.dubins_radii,
            self.v_min, self.v_cruise, self.v_max, self.max_turn_rate_rad_s,
        )
        self.dubins_leg_paths = self.dubins_plan["leg_paths"]
        self.dubins_leg_radii = list(self.dubins_plan["leg_radii"])
        self.dubins_gate_poses = [
            np.array([p[0] + self.course_offset[0], p[1] + self.course_offset[1], p[2]], dtype=float)
            for p in self.dubins_plan["gate_poses"]
        ]
        self.dubins_legs = [
            _sample_dubins_leg(leg, 0.25, self.max_turn_rate_rad_s, self.v_min, self.v_max,
                               self.dubins_lookahead_m, offset=self.course_offset)
            for leg in self.dubins_leg_paths
        ]

    def _build_approach_leg(self, start_state):
        """Build the q=0 Dubins approach leg from start_state to G1's optimal crossing pose."""
        if not self.use_dubins or not self.dubins_gate_poses:
            self._approach_leg = None
            return
        start_pose = np.array([float(start_state[0]), float(start_state[1]), float(start_state[3])])
        r_app = float(np.clip(float(start_state[2]) / self.max_turn_rate_rad_s,
                              min(self.dubins_radii), max(self.dubins_radii)))
        self._approach_leg = _sample_dubins_leg(
            shortest_path(start_pose, self.dubins_gate_poses[0], r_app),
            0.25, self.max_turn_rate_rad_s, self.v_min, self.v_max, self.dubins_lookahead_m,
        )

    def compute_dubins_metrics(self, state, q=None):
        """Project state onto the active Dubins leg for distance, cross-track, heading, and turn speed."""
        stage = self.q if q is None else int(q)
        if stage == 0 and self._approach_leg is None:
            self._build_approach_leg(state)
        leg = self._approach_leg if stage == 0 else self.dubins_legs[(stage - 1) % self.n_gates]

        # Nearest sample point on the active Dubins leg and its lookahead index.
        pos, speed, psi = np.asarray(state[:2], dtype=float), float(state[2]), float(state[3])
        diff = pos - leg["xy"]
        idx = int(np.argmin(diff[:, 0] ** 2 + diff[:, 1] ** 2))
        la_idx = int(leg["lookahead_idx"][idx])

        # Signed cross-track error (+ = left of path) and wrapped heading error to lookahead tangent.
        t_ref, d_vec = leg["tangent"][idx], diff[idx]
        cte = float(-d_vec[0] * t_ref[1] + d_vec[1] * t_ref[0])
        heading_err = self.wrap_angle(psi - float(leg["heading"][la_idx]))
        dubins_dist = float(leg["s_remaining"][idx]) + abs(cte)

        # Active turn takes priority; otherwise preview an upcoming turn within dubins_lookahead_m.
        curr_dir, la_dir = float(leg["turn_dir"][idx]), float(leg["turn_dir"][la_idx])
        in_turn = curr_dir != 0.0
        ref_idx = idx if in_turn else (la_idx if la_dir != 0.0 else None)
        obs_turn_dir = curr_dir if in_turn else (la_dir if ref_idx is not None else 0.0)
        v_req = float(leg["v_req"][ref_idx]) if ref_idx is not None else float(self.v_max)
        turn_speed_err = (speed - v_req) if ref_idx is not None else 0.0

        return dict(dubins_dist=dubins_dist, cross_track_err=cte, heading_err=heading_err,
                    turn_dir=obs_turn_dir, in_turn=in_turn, v_req=v_req,
                    turn_speed_err=turn_speed_err, leg_radius=float(leg["radius"]))

    @staticmethod
    def wrap_angle(angle): # wraps all angles into the [-pi, pi) range, eg. 2pi -> 0
        """Wrap a course angle [-pi, pi)"""
        return (float(angle) + np.pi) % (2.0 * np.pi) - np.pi

    def integrate_control_action(self, action):
        """Apply the analytical motion updates in equations (18), (21)-(23)."""

        # RL chooses tangential acceleration and turning rate
        a_parallel, omega = self.action_to_control[int(action)]
        x_k, y_k, v_k, psi_k = map(float, self.state)
        
        # Hold the control constant over the RL interval. Sample its exact
        # trajectory for gate/boundary checks and plotting, with at least
        # ten segments and spacing no greater than integration_dt.
        n_substeps = max(10, int(np.ceil(self.dt / self.integration_dt)))

        sub_dt = self.dt / n_substeps
        path = [np.array([x_k, y_k])]

        for index in range(1, n_substeps + 1):
            # Evaluate every sample from the initial state, avoiding integration drift.
            t = index * sub_dt
            psi_next = psi_k + omega * t

            if omega == 0.0:
                # Equation (23): straight-line motion.
                x_next = x_k + (v_k * t + 0.5 * a_parallel * t**2) * np.cos(psi_k)
                y_next = y_k + (v_k * t + 0.5 * a_parallel * t**2) * np.sin(psi_k)
            else:
                # Equation (21).
                x_next = (
                    x_k
                    + v_k / omega * (np.sin(psi_next) - np.sin(psi_k))
                    + a_parallel * t / omega * np.sin(psi_next)
                    + a_parallel / omega**2 * (np.cos(psi_next) - np.cos(psi_k))
                )
                # Equation (22).
                y_next = (
                    y_k
                    + v_k / omega * (np.cos(psi_k) - np.cos(psi_next))
                    - a_parallel * t / omega * np.cos(psi_next)
                    + a_parallel / omega**2 * (np.sin(psi_next) - np.sin(psi_k))
                )
            path.append(np.array([x_next, y_next]))

        # Equation (18): speed and heading at the next RL time step.
        v_next = v_k + a_parallel * self.dt
        psi_next = self.wrap_angle(psi_k + omega * self.dt)

        self.state = np.array([x_next, y_next, v_next, psi_next], dtype=np.float32)

        return path, {
            "applied_a_m_s2": float(a_parallel),
            "applied_omega_deg_s": float(np.rad2deg(omega)),
        }

    def step(self, action, ignore_truncation=False):
        # Store prev state
        start_state = self.state.copy()
        prev_xy = start_state[:2].copy()
        q_before = self.q
        prev_dubins = self.compute_dubins_metrics(start_state, q=q_before) if self.use_dubins else None

        # Update pos and vel
        path, control_info = self.integrate_control_action(action)

        # Save calculated trajectory for plotting
        self._last_step_path = path
        new_xy = self.state[:2].copy()

        # Get the commanded accel and turn rate
        a, omega = self.action_to_control[int(action)]

        # Converting init vel to cartesian
        prev_velocity_xy = start_state[2] * np.array([
            np.cos(start_state[3]),
            np.sin(start_state[3])
        ])

        # Converting final vel to cartesian
        new_velocity_xy = self.state[2] * np.array([
            np.cos(self.state[3]),
            np.sin(self.state[3])
        ])

        # Calculate actual average Cartesian acceleration
        accel_xy = (new_velocity_xy - prev_velocity_xy) / self.dt

        # Check if the aircraft left the boundaries
        out_of_bounds = any(
            np.any(xy < 0.0)
            or np.any(xy > self.grid_size - 1)
            for xy in path
        )

        # Check pylon collisions along the analytical substeps and compute safety robustness.
        pylon_dists = _segment_distances(path, [p["xy"] for p in self.PYLONS])
        hit_pylon = bool(np.any(pylon_dists <= [p["r"] for p in self.PYLONS]))
        pylon_robustness = self.race_env.pylon_robustness(pylon_dists)

        # Speed constraints
        speed = float(self.state[2])
        stalled = speed < self.v_min
        overspeed = speed > self.v_max

        # Evaluate Dubins metrics on q_before (before gate crossing) to avoid progress jumps.
        curr_dubins = self.compute_dubins_metrics(self.state, q=q_before) if self.use_dubins else None

        # Calculate step reward (including Dubins shaping) and advance self.q on gate crossing.
        reward, reward_parts, event = self.calculate_reward(
            accel_xy, prev_xy, new_xy, pylon_robustness, hit_pylon, out_of_bounds,
            path=path, prev_dubins=prev_dubins, curr_dubins=curr_dubins,
            applied_accel=a, applied_omega=omega,
        )

        # Episode termination conditions
        terminated = bool(out_of_bounds or stalled or overspeed or hit_pylon or event["lap_finished"])

        # Preserve the new time based episode tracking
        self.n_steps += 1
        self.elapsed_time = self.n_steps * self.dt

        truncated = (
            not ignore_truncation
            and self.elapsed_time >= self.MAX_TIME
        )

        # Save histories
        self.state_history.append(self.state.copy())
        self.action_history.append(int(action))

        # Return diagnostic information (including pylon, gate, and Dubins tracking metrics).
        info = self.get_info()
        info.update({
            "prev_xy": prev_xy, "new_xy": new_xy,
            "out_of_bounds": out_of_bounds, "hit_pylon": hit_pylon,
            "min_pylon_m": float(pylon_dists.min()), "pylon_robustness": float(pylon_robustness),
            "stalled": stalled, "overspeed": overspeed,
            "speed_m_s": speed, "course_deg": float(np.rad2deg(self.state[3])),
            "reward_parts": reward_parts, **control_info, **event,
        })
        if curr_dubins is not None:
            info.update({
                "dubins_dist": curr_dubins["dubins_dist"],
                "dubins_cross_track": curr_dubins["cross_track_err"],
                "dubins_heading_err": curr_dubins["heading_err"],
                "dubins_turn_dir": curr_dubins["turn_dir"],
                "dubins_in_turn": curr_dubins["in_turn"],
                "dubins_v_req": curr_dubins["v_req"],
                "dubins_turn_speed_err": curr_dubins["turn_speed_err"],
                "dubins_leg_radius": curr_dubins["leg_radius"],
            })

        return self.get_observation(), float(reward), terminated, truncated, info

    def get_observation(self):
        noisy_state = self.noise(self.state)
        physical_observation = self.discretize_state(noisy_state)
        base_obs = np.concatenate((physical_observation, np.array([self.q], dtype=np.float32)))
        if not self.use_dubins:
            return base_obs
        # Append clipped Dubins features computed from the noisy observation (never mutates self.state).
        m = self.compute_dubins_metrics(physical_observation, q=self.q)
        dubins_obs = np.array([
            np.clip(m["dubins_dist"], 0.0, self._max_dubins_dist),
            np.clip(m["cross_track_err"], -self._max_cte, self._max_cte),
            np.clip(m["heading_err"], -np.pi, np.pi),
            np.clip(m["turn_dir"], -1.0, 1.0),
            np.clip(m["turn_speed_err"], -self._max_speed_err, self._max_speed_err),
        ], dtype=np.float32)
        return np.concatenate((base_obs, dubins_obs))

    def get_info(self):
        return {"state_history": self.state_history, "action_history": self.action_history,
                "q": self.q, "elapsed_time": self.elapsed_time}

    def plot_step(self, start_state, action):
        """Animate the trajectory calculated by integrate_control_action()."""

        if self.ax is None or self.agent_circle is None:
            raise RuntimeError(
                "Call render() once before plot_step()."
            )

        # Use the already-calculated intermediate positions
        for xy in self._last_step_path[1:]:

            self.agent_circle.set_center(
                (float(xy[0]), float(xy[1]))
            )

            self.plot_path.append(
                np.asarray(xy, dtype=float).copy()
            )

            path = np.asarray(self.plot_path)

            self.trajectory_line.set_data(
                path[:, 0],
                path[:, 1]
            )

            self.fig.canvas.draw_idle()
            self.fig.canvas.flush_events()

            plt.pause(
                self.dt / (len(self._last_step_path) - 1)
            )

    def shortest_distance_vec(self, agent_pos, pylon1_pos, pylon2_pos, Pylon_R):
        # Returns the shortest distance from the agent to the gate
        agent_pos = np.asarray(agent_pos, dtype=float)
        pylon1_pos = np.asarray(pylon1_pos, dtype=float)
        pylon2_pos = np.asarray(pylon2_pos, dtype=float)
        d1 = pylon2_pos - pylon1_pos
        d2 = agent_pos - pylon1_pos
        d3 = agent_pos - pylon2_pos
        if np.linalg.norm(d1) <= 2 * Pylon_R:
            raise ValueError("Pylons must leave a nonzero gate opening.")
        t = np.dot(d2, d1)/np.dot(d1, d1)
        margin = Pylon_R/np.linalg.norm(d1)
        match t:
            case t if t<margin:
                vec = d2 - margin*d1
            case t if t>1-margin:
                vec = d3 + margin * d1
            case _:
                vec = d2 - t*d1
        return vec

    def segment_proportion(self, r, agent_pos, pylon_centers, Pylon_R):
        # Proportion of segment in any pylon safety circle compared to total segment length
        r = np.asarray(r, dtype=float)
        agent_pos = np.asarray(agent_pos, dtype=float)
        start = agent_pos - r
        centers = np.asarray(pylon_centers, dtype=float)
        intervals = []
        a = np.dot(r, r)
        if a == 0:
            return 0.0, 0.0
        for center in centers:
            offset = start - center
            # Solve ||start + t*r - center||² <= Pylon_R².
            b = 2.0 * np.dot(offset, r)
            c = np.dot(offset, offset) - Pylon_R**2
            discriminant = b*b - 4.0*a*c
            if discriminant < 0:
                continue # No intersection
            root = np.sqrt(discriminant)
            enter = max(0.0, (-b - root) / (2.0*a))
            leave = min(1.0, (-b + root) / (2.0*a))

            if enter < leave:
                intervals.append((enter, leave))

        # Merge overlaps so each portion is counted once.
        proportion1 = 0.0
        covered_until = 0.0
        proportion2 = 0.0
        midpoint_sum = 0.0
        for enter, leave in sorted(intervals):
            effective_enter = max(enter, covered_until)
            length = max(0.0, leave - effective_enter)

            proportion1 += length
            midpoint_sum += length * (effective_enter + leave) / 2.0
            covered_until = max(covered_until, leave)

        proportion2 = midpoint_sum / proportion1 if proportion1 > 0 else 0.0

        return float(np.clip(proportion1, 0.0, 1.0)), float(np.clip(proportion2, 0.0, 1.0))

    def gate_order(self):
        """Return the active gate; after all gates, target G1 again to finish."""
        if not self.GATES:
            return None
        gate_index = self.q if self.q < self.n_gates else 0
        return self.GATES[gate_index]

    def reward_field(self, state, pylons, gate_segment=None):
        """Inverse fractional power of gate distance, reduced by pylon obstruction."""
        if gate_segment is None:
            gate = self.gate_order()
            if gate is None:
                return 0.0
            gate_segment = (gate["p1"], gate["p2"])
        r = self.shortest_distance_vec(state[:2], gate_segment[0], gate_segment[1], self.PYLON_FIELD_R_M)
        centers = [p["xy"] for p in pylons]
        proportion1, proportion2 = self.segment_proportion(r, state[:2], centers, self.PYLON_FIELD_R_M)
        # Keep the inverse finite when the agent is on the gate.
        distance = max(float(np.linalg.norm(r)), 1e-6)
        return float((1.0 - proportion1) * (1.0 - proportion2)
                     / distance ** self.reward_field_exponent)

    def calculate_reward(self, accel, start_pos, end_pos, pylon_robustness,
                       hit_pylon, out_of_bounds, path=None,
                       prev_dubins=None, curr_dubins=None,
                       applied_accel=0.0, applied_omega=0.0):
        """Combine kinematic penalties, Dubins path shaping, and race rewards."""
        # Physical speed: reward is evaluated before observation discretization.
        speed = float(self.state[2])
        stalled = speed < self.v_min
        overspeed = speed > self.v_max
        field_reward = float(self.REWARDS["reward_field"]
                             * self.reward_field(self.state, self.PYLONS))

        parts = {
            "neutral": float(self.REWARDS["neutral"]),
            "pylon_field": float(self.REWARDS["pylon_field"] * max(0.0, -pylon_robustness)),
            "progress": 0.0,
            "dubins_progress": 0.0,
            "dubins_cross_track": 0.0,
            "dubins_excess_deviation": 0.0,
            "dubins_heading": 0.0,
            "dubins_turn_speed_err": 0.0,
            "dubins_turn_vel_change": 0.0,
            "midpoint": 0.0,
            "endpoint": 0.0,
            "overspeed": float(self.REWARDS["overspeed"]) if overspeed else 0.0,
            "underspeed": float(self.REWARDS["underspeed"]) if speed <= self.v_min else 0.0,
            "out_of_bounds": float(self.REWARDS["out_of_bounds"]) if out_of_bounds else 0.0,
            "crash": float(self.REWARDS["crash"]) if (hit_pylon or stalled or overspeed) else 0.0,
            "reward_field": field_reward,
        }
        event = {"gate_index": None, "gate_name": None, "gate_u": None,
                 "lap_finished": False}

        # Dubins path-following rewards: penalize off-path deviation (extra strongly outside
        # dubins_corridor_m), reward tangent alignment, and enforce constant v_req during turns.
        if self.use_dubins and curr_dubins is not None:
            abs_cte = abs(curr_dubins["cross_track_err"])
            parts["dubins_cross_track"] = float(self.REWARDS["dubins_cross_track"] * abs_cte)
            parts["dubins_excess_deviation"] = float(
                self.REWARDS["dubins_excess_deviation"] * max(0.0, abs_cte - self.dubins_corridor_m)
            )
            parts["dubins_heading"] = float(self.REWARDS["dubins_heading"] * np.cos(curr_dubins["heading_err"]))
            if curr_dubins["in_turn"]:
                parts["dubins_turn_speed_err"] = float(
                    self.REWARDS["dubins_turn_speed_err"] * abs(speed - curr_dubins["v_req"])
                )
                parts["dubins_turn_vel_change"] = float(
                    self.REWARDS["dubins_turn_vel_change"] * abs(float(applied_accel))
                )

        if (
            not hit_pylon
            and not out_of_bounds
            and self.v_min <= speed <= self.v_max # checking both speed limits before awarding a gate crossing
            and self.GATES
            ):
            gate = self.gate_order()
            gate_index = self.q if self.q < self.n_gates else 0
            # Reward progress toward the current gate before advancing self.q.
            if self.use_dubins and prev_dubins is not None and curr_dubins is not None:
                parts["dubins_progress"] = float(self.REWARDS["dubins_progress"] * (
                    prev_dubins["dubins_dist"] - curr_dubins["dubins_dist"]
                ))
            else:
                target = (gate["p1"] + gate["p2"]) / 2
                parts["progress"] = float(self.REWARDS["progress"] * (
                    np.linalg.norm(start_pos - target) - np.linalg.norm(end_pos - target)
                ))

            # Check each intermediate segment of the trajectory
            crossing = None

            segments = (
                zip(path[:-1], path[1:])
                if path is not None
                else [(start_pos, end_pos)]
            )

            for p0, p1 in segments:

                crossing = segment_intersection(
                    p0,
                    p1,
                    gate["p1"],
                    gate["p2"]
                )

                if crossing is not None:
                    break

            if crossing is not None:
                _, u = crossing
                event.update({"gate_index": gate_index, "gate_name": gate["name"],
                              "gate_u": float(u)})
                if self.q < self.n_gates:
                    parts["midpoint"] = float(self.REWARDS["midpoint"])
                    self.q += 1
                else:
                    parts["endpoint"] = float(self.REWARDS["endpoint"])
                    event["lap_finished"] = True

        return float(sum(parts.values())), parts, event
        
    def discretize_state(self, state):
        """Discretize position, speed, and course angle independently."""

        obs = np.asarray(state, dtype=float).copy()

        # Discretize x/y pos using the grid density
        obs[:2] = np.clip(np.round(obs[:2] * self.grid_density) / self.grid_density,
            0.0,
            self.grid_size - 1)

        # Discretize speed into 0.25 m/s intervals
        obs[2] = np.clip(np.round(obs[2] / 0.25) * 0.25,
            self.v_min,
            self.v_max)
        
        # Discretize angle into 10-degree intervals
        heading_bin = np.deg2rad(10.0)
        obs[3] = self.wrap_angle(np.round(self.wrap_angle(obs[3]) / heading_bin) * heading_bin)

        return obs.astype(np.float32)

    def noise(self, state, pos_noise_std=0.1, speed_noise_std=0.1, heading_noise_deg=0.1):
        """Add measurement noise without changing the physical state."""

        # Pos measurement noise
        noisy_state = state.astype(float).copy()
        noisy_state[:2] += self.np_random.normal(0.0, pos_noise_std, size=2)

        # Speed measurement noise
        noisy_state[2] += self.np_random.normal(0.0, speed_noise_std)

        # Angle measurement noise
        noisy_state[3] = self.wrap_angle(
            noisy_state[3] + self.np_random.normal(0.0, np.deg2rad(heading_noise_deg))
        )

        return noisy_state

    def render(self, discrete_state):
        """Draw the discrete position and velocity supplied by the caller."""
        position = discrete_state[:2]
        if self.fig is None or self.ax is None:
            self.fig, self.ax = plt.subplots()
            self.ax.set_xlim(0, self.grid_size)
            self.ax.set_ylim(0, self.grid_size)
            self.ax.set_aspect('equal')
            self.ax.set_title('Pure Kinematic Grid')
            self.ax.set_xlabel('X Position')
            self.ax.set_ylabel('Y Position')

        self.ax.clear()
        self.ax.set_xlim(0, self.grid_size)
        self.ax.set_ylim(0, self.grid_size)
        self.ax.set_aspect('equal')
        self.ax.set_title('Pure Kinematic Grid')
        self.ax.set_xlabel('X Position')
        self.ax.set_ylabel('Y Position')

        num_lines = (self.grid_size * self.grid_density) + 1
        grid_points = np.linspace(0, self.grid_size, num_lines)

        # Draw the dense grid
        for x in grid_points:
            self.ax.plot([x, x], [0, self.grid_size], color='lightgray', linewidth=0.5)
        for y in grid_points:
            self.ax.plot([0, self.grid_size], [y, y], color='lightgray', linewidth=0.5)

        self.ax.add_patch(plt.Rectangle(
            (0, 0), self.grid_size - 1, self.grid_size - 1,
            fill=False, edgecolor='black', linestyle='--', label='Boundary', zorder=2,
        ))
        for index, gate in enumerate(self.GATES):
            endpoints = np.array([gate['p1'], gate['p2']])
            self.ax.plot(endpoints[:, 0], endpoints[:, 1], color='darkorange',
                         linewidth=2, label='Gates' if index == 0 else None, zorder=3)
            midpoint = endpoints.mean(axis=0)
            self.ax.text(*midpoint, gate['name'], color='darkorange', zorder=5)
        for index, pylon in enumerate(self.PYLONS):
            self.ax.add_patch(Circle(
                pylon['xy'], self.PYLON_FIELD_R_M, fill=False,
                edgecolor='firebrick', linestyle=':', alpha=0.5,
                label='Safety radius' if index == 0 else None, zorder=2,
            ))
            self.ax.add_patch(Circle(
                pylon['xy'], pylon['r'], color='firebrick',
                label='Pylons' if index == 0 else None, zorder=4,
            ))
            self.ax.annotate(pylon['name'], pylon['xy'], xytext=(5, 5),
                             textcoords='offset points', color='firebrick', zorder=5)
        if self.use_dubins and self.dubins_legs:
            dubins_xy = np.vstack([leg["xy"] for leg in self.dubins_legs])
            self.ax.plot(
                dubins_xy[:, 0], dubins_xy[:, 1],
                color='tab:purple', linestyle='--', linewidth=1.5, alpha=0.8,
                label='Dubins reference', zorder=3,
            )
        self.ax.legend(loc='upper right')

        self.agent_circle = plt.Circle((position[0], position[1]), 0.3, color='black', alpha=0.7, zorder=5)
        self.ax.add_patch(self.agent_circle)
        self.plot_path = [np.asarray(position, dtype=float).copy()]
        self.trajectory_line, = self.ax.plot(
            [position[0]], [position[1]], color='tab:blue', linewidth=1.5
        )
        
        plt.pause(0.01)

    def close(self):
        if self.fig is not None:
            plt.close(self.fig)
            self.fig = None
            self.ax = None

if __name__ == "__main__":
    import unittest

    class KinematicsTests(unittest.TestCase):
        """Run this file to check the signed-acceleration kinematics model."""

        def setUp(self):
            self.env = PureKinematicGrid()
            self.addCleanup(self.env.close)
            self.env.reset(seed=42)

        def action(self, a, turn_deg_s):
            matches = [
                i for i, (accel, omega) in self.env.action_to_control.items()
                if np.isclose(accel, a)
                and np.isclose(omega, np.deg2rad(turn_deg_s))
            ]
            self.assertEqual(len(matches), 1, "Expected exactly one matching control")
            return matches[0]

        def close(self, actual, expected, atol=3e-6):
            np.testing.assert_allclose(actual, expected, rtol=0, atol=atol)

        # TEST 1: Exact bin counts, endpoints, spacing, and unique action IDs.
        def test_01_default_bins(self):
            env = self.env
            self.close(env.accel_values, [-4.92, -3.69, -2.46, -1.23, 0, 1.23, 2.46, 3.69, 4.92])
            self.close(np.rad2deg(env.turn_values), [-30, -20, -10, 0, 10, 20, 30])
            self.assertEqual(env.action_space.n, 63)
            self.assertEqual(set(env.action_to_control), set(range(63)))
            controls = list(env.action_to_control.values())
            self.assertEqual(len(set(controls)), 63)
            self.assertEqual(controls.count((0.0, 0.0)), 1)

        # TEST 2: Reject even counts with a clear message before initialization.
        def test_02_even_turn_bins(self):
            for count in (2, 4, 6, 8):
                with self.subTest(count=count):
                    with self.assertRaisesRegex(ValueError, "num_angle_values must be an odd integer"):
                        PureKinematicGrid(num_angle_values=count)

        # TEST 3: Returned observations must match their declared Box.
        def test_03_observation_contract(self):
            observation, info = self.env.reset(seed=42)
            self.assertIsInstance(info, dict)
            self.assertEqual(observation.shape, self.env.observation_space.shape)
            self.assertEqual(observation.dtype, np.float32)
            self.assertTrue(self.env.observation_space.contains(observation))
            observation, _, _, _, _ = self.env.step(self.action(2.46, 0))
            self.assertTrue(self.env.observation_space.contains(observation))

        # TEST 4: Exact straight-line motion for every acceleration bin.
        def test_04_straight_motion(self):
            for a in self.env.accel_values:
                for heading in (0, 90, -135):
                    with self.subTest(acceleration=a, heading=heading):
                        self.env.reset(seed=42, psi_deg=heading)
                        start = self.env.state.astype(float).copy()
                        _, _, done, truncated, _ = self.env.step(self.action(a, 0))
                        distance = start[2] * self.env.dt + 0.5 * a * self.env.dt**2
                        expected = start[:2] + distance * np.array([np.cos(start[3]), np.sin(start[3])])
                        self.close(self.env.state[:2], expected)
                        self.close(self.env.state[2], start[2] + a * self.env.dt)
                        self.close(self.env.state[3], start[3])
                        self.assertFalse(done or truncated)

        # TEST 5: Every intermediate point follows the exact constant-speed arc.
        def test_05_circular_motion(self):
            for turn in (-30, 30):
                with self.subTest(turn=turn):
                    self.env.reset(seed=42, psi_deg=25)
                    start = self.env.state.astype(float).copy()
                    self.env.step(self.action(0, turn))
                    path = np.asarray(self.env._last_step_path)
                    self.assertGreaterEqual(len(path), 11)
                    omega = np.deg2rad(turn)
                    times = np.linspace(0, self.env.dt, len(path))
                    headings = start[3] + omega * times
                    expected = start[:2] + np.column_stack((
                        start[2] / omega * (np.sin(headings) - np.sin(start[3])),
                        start[2] / omega * (np.cos(start[3]) - np.cos(headings)),
                    ))
                    self.close(path, expected, atol=2e-6)
                    self.close(self.env.state[2], start[2])

        # TEST 6: All controls produce the commanded signed heading change.
        def test_06_turn_rate_and_wrap(self):
            for action, (a, omega) in self.env.action_to_control.items():
                with self.subTest(action=action):
                    self.env.reset(seed=42, psi_deg=179 if omega >= 0 else -179)
                    initial_heading = float(self.env.state[3])
                    _, _, _, _, info = self.env.step(action)
                    delta = self.env.wrap_angle(float(self.env.state[3]) - initial_heading)
                    self.close(delta, omega * self.env.dt)
                    self.assertLessEqual(abs(delta), self.env.max_turn_rate_rad_s * self.env.dt + 1e-7)
                    self.assertTrue(-np.pi <= float(self.env.state[3]) < np.pi)
                    self.close(info["applied_omega_deg_s"], np.rad2deg(omega))

        # TEST 7: Overspeed and stall terminate without clamping physical speed.
        def test_07_speed_limits(self):
            self.env.reset(seed=42, speed=7.99)
            speed = float(self.env.state[2])
            _, _, done, truncated, info = self.env.step(self.action(self.env.a_max, 0))
            self.close(self.env.state[2], speed + self.env.a_max * self.env.dt)
            self.assertTrue(done and info["overspeed"])
            self.assertFalse(truncated or info["stalled"])
            self.env.reset(seed=42, speed=self.env.v_min + 0.01)
            speed = float(self.env.state[2])
            _, _, done, truncated, info = self.env.step(self.action(-self.env.a_max, 0))
            self.close(self.env.state[2], speed - self.env.a_max * self.env.dt)
            self.assertTrue(done and info["stalled"])
            self.assertFalse(truncated or info["overspeed"])

            for speed in (self.env.v_min - 0.1, self.env.v_max + 0.1):
                with self.assertRaises(ValueError):
                    self.env.reset(speed=speed)

        # TEST 8: Crossing each of the four boundaries terminates.
        def test_08_boundaries(self):
            edge = self.env.grid_size - 1
            for x, y, heading in ((0.01, 19, 180), (edge - 0.01, 19, 0),
                                  (19, 0.01, -90), (19, edge - 0.01, 90)):
                with self.subTest(heading=heading):
                    self.env.reset(seed=42, x=x, y=y, psi_deg=heading)
                    _, _, done, truncated, info = self.env.step(self.action(0, 0))
                    self.assertTrue(done and info["out_of_bounds"])
                    self.assertFalse(truncated)
                    self.assertTrue(any(np.any(p < 0) or np.any(p > edge)
                                        for p in self.env._last_step_path))

        # TEST 9: Time limit, ignore_truncation, histories, and reset bookkeeping.
        def test_09_time_and_reset(self):
            env = self.env
            env.MAX_TIME = 2 * env.dt
            action = self.action(0, 0)
            self.assertFalse(env.step(action)[3])
            self.assertTrue(env.step(action)[3])
            self.assertFalse(env.step(action, ignore_truncation=True)[3])
            self.close(env.elapsed_time, 3 * env.dt)
            self.assertEqual(len(env.state_history), 4)
            self.assertEqual(len(env.action_history), 3)
            env.reset(seed=42)
            self.assertEqual((env.n_steps, env.elapsed_time, env.q), (0, 0.0, 0))
            self.assertEqual(len(env.state_history), 1)
            self.assertEqual(env.action_history, [])

        # TEST 10: Seeded observations repeat; noise never changes physical state.
        def test_10_noise_and_discretization(self):
            first, _ = self.env.reset(seed=123)
            second, _ = self.env.reset(seed=123)
            np.testing.assert_array_equal(first, second)
            state = self.env.state.copy()
            self.env.get_observation()
            np.testing.assert_array_equal(self.env.state, state)
            raw = np.array([10.023, 11.077, 4.83, np.deg2rad(16)])
            original = raw.copy()
            result = self.env.discretize_state(raw)
            self.close(result, [10.0, 11.1, 4.75, np.deg2rad(20)])
            np.testing.assert_array_equal(raw, original)

        # TEST 11: Custom bin counts and limits generate the complete action grid.
        def test_11_custom_bins(self):
            for na, nt in ((3, 3), (4, 5), (7, 9)):
                with self.subTest(accel_bins=na, turn_bins=nt):
                    env = PureKinematicGrid(num_a_values=na, num_angle_values=nt,
                                            a_max=3.0, max_turn_rate_deg_s=20.0)
                    self.addCleanup(env.close)
                    self.assertEqual(env.action_space.n, na * nt)
                    self.close(env.accel_values[[0, -1]], [-3.0, 3.0])
                    self.close(np.diff(env.accel_values), 6.0 / (na - 1))
                    self.close(np.rad2deg(env.turn_values[[0, -1]]), [-20.0, 20.0])
                    self.close(np.diff(np.rad2deg(env.turn_values)), 40.0 / (nt - 1))
                    expected = {(float(a), float(w))
                                for a in env.accel_values for w in env.turn_values}
                    self.assertEqual(set(env.action_to_control.values()), expected)
                    self.assertEqual(list(env.action_to_control.values()).count((0.0, 0.0)),
                                     1 if na % 2 else 0)

        # TEST 12: Acceleration while turning, using independent high-order quadrature
        # of (v0 + a*t)*[cos(psi0 + omega*t), sin(psi0 + omega*t)].
        def test_12_accelerating_turn(self):
            nodes, weights = np.polynomial.legendre.leggauss(32)
            for turn in (-30, 30):
                with self.subTest(turn=turn):
                    self.env.reset(seed=42, psi_deg=40)
                    start = self.env.state.astype(float).copy()
                    a = self.env.a_max
                    omega = np.deg2rad(turn)
                    self.env.step(self.action(a, turn))
                    path = np.asarray(self.env._last_step_path)
                    for index, time in enumerate(np.linspace(0, self.env.dt, len(path))):
                        times = (nodes + 1) * time / 2
                        speeds = start[2] + a * times
                        headings = start[3] + omega * times
                        dx = time / 2 * np.dot(weights, speeds * np.cos(headings))
                        dy = time / 2 * np.dot(weights, speeds * np.sin(headings))
                        self.close(path[index], start[:2] + [dx, dy], atol=1e-11)
                    self.close(self.env.state[2], start[2] + a * self.env.dt)

        # TEST 13: A control interval need not be a multiple of integration_dt.
        def test_13_nonstandard_dt(self):
            env = PureKinematicGrid(dt=0.135)
            self.addCleanup(env.close)
            env.reset(seed=42)
            start = env.state.astype(float).copy()
            action = next(i for i, (a, w) in env.action_to_control.items()
                          if a == 0.0 and w == 0.0)
            env.step(action)
            self.close(env.state[:2], start[:2] + [start[2] * env.dt, 0])
            self.close(env.elapsed_time, env.dt)
            self.assertGreaterEqual(len(env._last_step_path) - 1,
                                    int(np.ceil(env.dt / env.integration_dt)))
            self.close(env._last_step_path[0], start[:2])
            self.close(env._last_step_path[-1], env.state[:2])

        # TEST 14: Observation matches declared Box (10-D with Dubins, 5-D without).
        def test_14_minimal_observation(self):
            observation, _ = self.env.reset(seed=42)
            self.assertEqual(observation.shape, (10,))
            observation, _, _, _, _ = self.env.step(self.action(2.46, -30))
            self.assertEqual(observation.shape, (10,))
            self.assertTrue(self.env.observation_space.contains(observation))
            self.assertEqual(observation[4], self.env.q)

        def test_15_exact_trajectory_edge_cases(self):
            """Check straight motion and wrapped turns by independent quadrature."""
            nodes, weights = np.polynomial.legendre.leggauss(64)
            env = self.env
            for dt in (0.135, 1.7):
                env.dt = dt
                # Deliberately use coarse samples: accuracy must not depend on them.
                env.integration_dt = dt
                # The literal equations lose precision for near-zero nonzero
                # rates; check finite turns and the separate exact-zero branch.
                for angle in (0.0, 0.05, -0.05, 2.0, -2.0):
                    for acceleration in (0.0, env.a_max):
                        with self.subTest(dt=dt, angle=angle, a=acceleration):
                            env.reset(psi_deg=179)
                            start = env.state.astype(float).copy()
                            omega = angle / dt
                            env.action_to_control[0] = (acceleration, omega)
                            path, _ = env.integrate_control_action(0)
                            for point, t in zip(path, np.linspace(0, dt, len(path))):
                                times = (nodes + 1) * t / 2
                                speeds = start[2] + acceleration * times
                                headings = start[3] + omega * times
                                expected = start[:2] + t / 2 * np.array([
                                    np.dot(weights, speeds * np.cos(headings)),
                                    np.dot(weights, speeds * np.sin(headings)),
                                ])
                                self.close(point, expected, atol=1e-10)
                            self.close(env.state[:2], path[-1])
                            self.close(env.state[2], start[2] + acceleration * dt)
                            self.close(env.state[3], env.wrap_angle(start[3] + angle))

    unittest.main(verbosity=2)
