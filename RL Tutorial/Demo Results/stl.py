from collections import deque

import numpy as np
from gymnasium import spaces

from race_env import GateSequenceMonitor, point_segment_distance

__all__ = ["H_NONE", "H_NEG", "H_POS", "REWARD_MODES", "STL_REWARDS", "STL_CONFIG", "validate_stl_config",
           "until_robustness", "h_label", "n_h_classes", "BHNRWindow", "bhnr_series",
           "HOVER_RHO_HAT", "hover_gain_per_step", "robustness_weight",
           "STLOrderMonitor"]


H_NONE = 0
H_NEG = 1   # window closed with rho <= 0  (boundary counts as not satisfied)
H_POS = 2   # window closed with rho  > 0

REWARD_MODES = ("robustness", "delta")
STL_REWARDS = {"neutral": -1, "midpoint": 1000, "endpoint": 1000, "pylon_field": -300, "stl_order": 0.1938}


def until_robustness(rho_target, rho_avoid):
    rho_target = np.asarray(rho_target, dtype=float)
    rho_avoid = np.asarray(rho_avoid, dtype=float)
    if rho_target.ndim != 1 or rho_target.shape != rho_avoid.shape or rho_target.size == 0:
        raise ValueError("rho_target and rho_avoid must be equal-length, non-empty 1-D sequences")
    running_avoid = np.minimum.accumulate(rho_avoid)  # inf_{t'' <= t'} rho_avoid(t'')
    return float(np.max(np.minimum(rho_target, running_avoid)))


def h_label(rho, h_bins=(0.0,)):
    return 1 + int(np.digitize(rho, h_bins, right=True))


def n_h_classes(h_bins=(0.0,)):
    return len(h_bins) + 2


class BHNRWindow:

    def __init__(self, window_len=3, overlap=0):
        window_len, overlap = int(window_len), int(overlap)
        if window_len < 1:
            raise ValueError(f"window_len must be >= 1, got {window_len}")
        if not 0 <= overlap < window_len:
            raise ValueError(f"overlap must satisfy 0 <= overlap < window_len, got overlap={overlap}, window_len={window_len}")
        self.window_len = window_len
        self.overlap = overlap
        self.stride = window_len - overlap
        self.stop()

    def stop(self):
        self.active = False
        self.n = 0  # actions taken since start()
        self._target = deque(maxlen=self.window_len + 1)
        self._avoid = deque(maxlen=self.window_len + 1)

    def start(self, rho_target, rho_avoid):
        self.stop()
        self.active = True
        self._target.append(float(rho_target))
        self._avoid.append(float(rho_avoid))

    def push(self, rho_target, rho_avoid):
        if not self.active:
            return None
        self._target.append(float(rho_target))
        self._avoid.append(float(rho_avoid))
        self.n += 1
        if self.n >= self.window_len and (self.n - self.window_len) % self.stride == 0:
            return until_robustness(self._target, self._avoid)
        return None


def bhnr_series(rho_target, rho_avoid, window_len=3, overlap=0):
    rho_target = np.asarray(rho_target, dtype=float)
    rho_avoid = np.asarray(rho_avoid, dtype=float)
    if rho_target.shape != rho_avoid.shape or rho_target.ndim != 1 or rho_target.size == 0:
        raise ValueError("rho_target and rho_avoid must be equal-length, non-empty 1-D sequences")
    window = BHNRWindow(window_len, overlap)
    window.start(rho_target[0], rho_avoid[0])
    out = []
    for t in range(1, rho_target.size):
        rho = window.push(rho_target[t], rho_avoid[t])
        if rho is not None:
            out.append((t, rho))
    return out

HOVER_RHO_HAT = 2.58

def hover_gain_per_step(w, window_len, overlap, mode, rho_hat=HOVER_RHO_HAT):
    return w * rho_hat / (window_len - overlap) if mode == "robustness" else 0.0   # In delta mode becomes ~0


def robustness_weight(f, window_len, overlap, rho_hat=HOVER_RHO_HAT):
    return f * (window_len - overlap) / rho_hat


# Default configuration
STL_CONFIG = {
    "mode": "robustness",
    "stl_order": round(robustness_weight(f=0.5, window_len=1, overlap=0), 4),
    "window_length": 1,       # one action; each window contains two states
    "overlap": 0,             # stride = 1; a window closes on every step after the first
    "r1": 3.0,                # target-gate radius (m)
    "r2": 9.5,                # exclusion radius around the next gate (m)
    "first_stage": 1,         # skip stage 0; score the G2 and G3 clauses
    "H_BINS": [0.0],          # NONE / NEG (rho <= 0) / POS (rho > 0)
}

# Keep the reward dictionary and the monitor defaults synchronized with STL_CONFIG.
STL_REWARDS["stl_order"] = STL_CONFIG["stl_order"]


def validate_stl_config(config=STL_CONFIG):
    required = ("mode", "stl_order", "window_length", "overlap",
                "r1", "r2", "first_stage", "H_BINS")
    missing = [key for key in required if key not in config]
    if missing:
        raise KeyError(f"Missing STL configuration keys: {missing}")

    if config["mode"] not in REWARD_MODES:
        raise ValueError(f"mode must be one of {REWARD_MODES}, got {config['mode']!r}")
    if int(config["window_length"]) < 1:
        raise ValueError("window_length must be >= 1")
    if not 0 <= int(config["overlap"]) < int(config["window_length"]):
        raise ValueError("overlap must satisfy 0 <= overlap < window_length")
    if float(config["r1"]) <= 0 or float(config["r2"]) <= 0:
        raise ValueError("r1 and r2 must be positive")
    if int(config["first_stage"]) < 0:
        raise ValueError("first_stage must be >= 0")
    if not np.isfinite(float(config["stl_order"])):
        raise ValueError("stl_order must be finite")

    bins = tuple(float(b) for b in config["H_BINS"])
    if any(not np.isfinite(b) for b in bins) or tuple(sorted(bins)) != bins:
        raise ValueError("H_BINS must contain finite, ascending thresholds")

    return True

validate_stl_config()

# Monitor class that wraps GateSequenceMonitor, which wraps the RaceEnv
class STLOrderMonitor(GateSequenceMonitor):
    def __init__(self, env, REWARDS=STL_REWARDS,
                 r1=STL_CONFIG["r1"], r2=STL_CONFIG["r2"],
                 first_stage=STL_CONFIG["first_stage"],
                 window_len=STL_CONFIG["window_length"], overlap=STL_CONFIG["overlap"],
                 reward_mode=STL_CONFIG["mode"], H_BINS=None, observe_label=True):
        if r1 <= 0 or r2 <= 0:
            raise ValueError(f"r1 and r2 must be positive, got r1={r1}, r2={r2}")
        if reward_mode not in REWARD_MODES:
            raise ValueError(f"reward_mode must be one of {REWARD_MODES}, got {reward_mode!r}")
        super().__init__(env, REWARDS)
        self.r1 = float(r1)
        self.r2 = float(r2)
        # Stage 0 (target G1) starts on G1 itself, so its distance to G2 is fixed by the start position,
        # not the policy. Order clauses are scored from first_stage on (default 1: skip stage 0).
        self.first_stage = int(first_stage)
        self.reward_mode = reward_mode
        self.observe_label = bool(observe_label)   # False: H_t is never shown (plain-Q-learning control; reward unchanged)
        self.window = BHNRWindow(window_len, overlap)
        # H_BINS are thresholds on rho(window). Default (0.0,): NONE / NEG (rho <= 0) / POS (rho > 0).
        bins = STL_CONFIG["H_BINS"] if H_BINS is None else H_BINS
        self.h_bins = tuple(sorted(float(b) for b in bins))

        self.observation_space = spaces.Tuple((
            env.observation_space,
            spaces.Discrete(env.n_gates + 1),
            spaces.Discrete(n_h_classes(self.h_bins)),
        ))

        self.rho_avoidance = np.inf
        self.reset_order()
        self.observe()

    def gate_distance(self, xy, gate_index):
        gate = self.env.GATES[gate_index]
        return float(point_segment_distance(xy, gate["p1"], gate["p2"]))

    def rho_gate(self, xy, gate_index):
        return self.r1 - self.gate_distance(xy, gate_index)

    def rho_not_gate(self, xy, gate_index):
        return self.gate_distance(xy, gate_index) - self.r2

    def targets(self):
        # phi_order (Eq. 21) only has pairs i = 1..N_G-1: target G_k, avoid G_k+1.
        # Stages q >= N_G-1 (target G_NG, then the return to G1) carry no order clause,
        # and stages q < first_stage are skipped.
        if self.first_stage <= self.q < self.env.n_gates - 1:
            return self.q, self.q + 1
        return None, None

    def current_xy(self):
        return self.env.grid_to_xy(self.env.state)

    def reset_stage(self):
        # Called when a stage begins (episode start or a gate crossing), with env and q already updated.
        self.W = np.inf   # metric: inf of rho_not_gate over the stage so far
        self.H = -np.inf  # metric: sup of min(rho_gate, W) over the stage so far
        self._prev_window_rho = None
        target, nxt = self.targets()
        if target is None:
            self.window.stop()
        else:
            xy = self.current_xy()
            self.window.start(self.rho_gate(xy, target), self.rho_not_gate(xy, nxt))

    def reset_order(self):
        self.rho_final = []
        self.order_history = []
        self.h_label = H_NONE
        self.reset_stage()

    # measurement metric only
    def order_robustness(self):
        values = self.rho_final + ([self.H] if np.isfinite(self.H) else [])
        return float(min(values)) if values else -np.inf

    def order_reward(self, window_rho):
        weight = float(self.REWARDS["stl_order"])
        prev, self._prev_window_rho = self._prev_window_rho, window_rho
        if self.reward_mode == "delta":
            return 0.0 if prev is None else weight * (window_rho - prev)
        return weight * window_rho

    # gym API
    def reset(self):
        self.rho_avoidance = np.inf
        _, info = super().reset()
        self.reset_order()  # after super().reset(): needs q = 0 and the start position
        return self.observe(), info

    def step(self, action, ignore_truncation=False):
        target, nxt = self.targets()
        q_before = self.q
        _, reward, done, truncated, info = super().step(action, ignore_truncation)
        xy = info["new_xy"]
        self.rho_avoidance = min(self.rho_avoidance, info["pylon_robustness"])

        self.h_label = H_NONE
        window_rho = np.nan
        r_order = 0.0
        if target is not None:
            rho_target = self.rho_gate(xy, target)
            rho_not_next = self.rho_not_gate(xy, nxt)
            # Metric: full-stage robustness, exactly as before, but no longer rewarded.
            self.W = min(self.W, rho_not_next)
            self.H = max(self.H, min(rho_target, self.W))
            # BHNR: a closing window pays out and sets H_t; every other step leaves both at NONE / 0.
            closed = self.window.push(rho_target, rho_not_next)
            if closed is not None:
                window_rho = closed
                self.h_label = h_label(window_rho, self.h_bins)
                r_order = self.order_reward(window_rho)
        else:
            # No order clause is active: no window, H_t stays NONE
            rho_target = rho_not_next = np.nan

        info["reward_parts"]["stl_order"] = r_order
        reward += r_order
        self.reward_history[-1] = reward
        W, H = self.W, self.H
        if self.q != q_before:
            if target is not None:
                self.rho_final.append(self.H)
            self.reset_stage()  # fresh trackers + a window anchored on the crossing position
        rho_order = self.order_robustness()

        self.order_history.append({"W": W, "H": H, "rho_order": rho_order,
                                   "window_rho": window_rho, "h_label": self.h_label})
        info.update({"W": W, "H": H, "rho_target": rho_target, "rho_not_next": rho_not_next,
                     "rho_order": rho_order, "rho_final": list(self.rho_final),
                     "window_rho": window_rho, "window_closed": self.h_label != H_NONE,
                     "h_label": self.h_label,
                     "order_history": self.order_history, "rho_avoidance": self.rho_avoidance})
        return self.observe(), reward, done, truncated, info

    def get_info(self):
        return {**super().get_info(), "rho_avoidance": self.rho_avoidance}

    def observe(self):
        self.state = (int(self.env.state), int(self.q), int(self.h_label if self.observe_label else H_NONE))
        self.state_history[-1] = self.state
        return self.state
