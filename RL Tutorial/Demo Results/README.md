# 2D Kinematics Race Environment & RL Demos

## 1. Gymnasium Environment (`2D_Kinematics_Demo.py`)
`PureKinematicGrid` is a custom `gymnasium.Env` for 2D fixed-wing pylon racing loaded from the course YAML (`purt_course2.yaml` by default, via `race_env.py`). Keeping a standard Gymnasium interface lets us swap between tabular RL (Q-Learning / SARSA) and deep RL (DQN / PPO / SAC) without changing the physics.

- **Analytical Kinematics:** Instead of simple grid moves, each action selects a discrete `(tangential acceleration, turn rate)` pair—by default 63 actions (9 signed accelerations from `−4.92` to `+4.92 m/s²` × 7 turn rates from `−30` to `+30 °/s`). Motion is integrated analytically over `dt` with continuous position, speed (`[v_min, v_max]`), and heading (`psi`).
- **Sensor Noise & Discretization:** Gaussian noise is applied to position, speed, and heading when building observations (never mutating the true physical state), then discretized to keep state estimates realistic.
- **Visualization:** `render()` and `plot_step()` draw the course gates, pylon safety radii, the Dubins reference line, and the aircraft trajectory in Matplotlib.

## 2. Multi-Radius Dubins Pre-Planner Integration
`PureKinematicGrid` connects directly to `dubins_preplanner/` to guide the aircraft through the gate sequence:

- **Pre-Planned Nominal Lap:** On initialization (cached per course and turn-radius set), dynamic programming solves for a collision-free Dubins lap through all gates using `DubinsGateEnv`. Multiple candidate turn radii are supported (defaulting to cruise, mid, and high-speed turns at `max_turn_rate_deg_s`), so different legs can pick different constant turn radii while each individual turn keeps a constant radius and required turn speed `v_req`.
- **Observation Space (10-D `Box`, or 5-D with `use_dubins=False`):**
  `[x, y, speed, psi, q, dubins_dist, dubins_cross_track, dubins_heading_err, dubins_turn_dir, dubins_turn_speed_err]`
- **Reward Function (`step()` & `calculate_reward()`):** Combines gate-crossing and lap-completion rewards, pylon safety-field / collision / bounds / speed penalties, and Dubins shaping—rewarding Dubins progress and tangent alignment while penalizing large off-path deviations (beyond `dubins_corridor_m`), deviations from the required turn velocity `v_req`, and speed changes during a turn.

## 3. Tabular RL Agents (`kinematics_agents.ipynb`)
Trains and compares **Q-Learning** and **SARSA** on `PureKinematicGrid`:
- Uses `course_offset` so the course and Dubins path sit cleanly inside the `101 × 101 m` grid.
- Wraps the 10-D continuous observation in `DubinsRelativeObservation` (10,080 discrete states) for tabular training; when moving to deep RL, this wrapper can be removed to feed the 10-D `Box` directly into a neural network.
- Evaluates held-out seeds and plots speed-colored trajectories alongside the DP Dubins path and archive reference line.

## 4. Next Steps


## 5. Required Packages & Quick Start
Install the required third-party Python packages (standard library modules `sys`, `enum`, `typing`, `pathlib`, `importlib` are built in):

```bash
pip install gymnasium numpy matplotlib pyyaml pytest
```

- **Run built-in environment unit tests:**
  ```bash
  python "RL Tutorial/Demo Results/2D_Kinematics_Demo.py"
  ```
- **Run Dubins pre-planner tests:**
  ```bash
  python -m pytest dubins_preplanner -q
  ```
- **Train & plot agents:** Open `RL Tutorial/Demo Results/kinematics_agents.ipynb`, select your Python environment kernel, and run all cells.
