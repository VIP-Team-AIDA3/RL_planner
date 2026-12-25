this is a readme.md file for the stl logic & training loop implementations 

## BHNR Window Eq, Vars, & how they're tracked/repr in our implementation:

### BHNR Window Eqs:
$$
t_m=\tau_k+L+mS, \\
{W}_m=\{t_m-L,\ldots,t_m\}
$$

### Vars:
$m$ - window index. Not explicitly tracked in code, but accounted for.\
$t$ - the current time of the agent for the current stage progression k (indicated by the stage pair (G_k, G_k+1) ). Tracked as the n attr in the BHNRWindow class, indicating the number of actions taken + 1 in stl.py (equivalent to current time).\
$tm$ - the closing time for window of index m. Window robustness reward is payed at this time. Not explicitly tracked, but the current time t, is checked to see if it's a multiple of the window length (accounting for overlaps), which achieves the same thing.\
$\tau_k$ - the time at which the current stage k begins. Always represented in code as n = 0 (n resets to 0 after each stage).\
$L$ - the window length. Tracked as the window_len attr in stl.py's BHNR Class.\
$O$ - overlap, the time between the **starting** of consecutive windows. Tracked as the overlap attr in the BHNRWindow class.\
$S$ - stride, the amount of time that passes between the **closing** of consequtive windows. Calculated as S = L - O. Tracked as the stride attr in the BHNRWindow class.\

mode - “robustness” mode. configures the reward contribution to be the reward by itself * weight\

## Training Loop

### Example:

```python
import os
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

# run from the folder that contains stl.py and race_env.py
sys.path.insert(0, os.getcwd()) 

from race_env import RaceEnv
from stl import (BHNRWindow, H_NEG, H_NONE, H_POS, STL_REWARDS, STLOrderMonitor, bhnr_series, h_label, hover_gain_per_step, n_h_classes, robustness_weight, until_robustness)

# run from "RL_planner/Demo Results/" directory
COURSE_1 = "../../ros2_ws/src/pylon_2026_world/purt_course.yaml"
COURSE_2 = "../../ros2_ws/src/pylon_2026_world/purt_course2.yaml"


# STL environment constructor (wrapped)
def make_STL_monitor(course=COURSE_1, weight=1.0, r1=3.0, r2=9.5, noise=0.25, **kw):
    env = RaceEnv(course, CELL_SIZE_M=1.0, MAX_STEPS=1000, NOISE=noise)
    return STLOrderMonitor(env, REWARDS={**STL_REWARDS, "stl_order": weight}, r1=r1, r2=r2, **kw)

# training function
def train(mode, weight, window_len, overlap, episodes=40000, seed=0, bins=[0.0]):
    print("Training in progress...")
    np.random.seed(seed)

    # mon creates an STLOrderMonitor obj instance
    mon = make_STL_monitor(course=COURSE_2, weight=weight, r1=3.0, r2=9.5, noise=0.25, first_stage=1,
                       window_len=window_len, overlap=overlap, reward_mode=mode, H_BINS=bins)
    # Q-table
    Q = defaultdict(lambda: np.random.random(4))

    closed = pos = neg = steps = 0
    stl_total, rho_finite, t0 = 0.0, 0, time.perf_counter()
    laps = []

    # training loop (per episode)
    for _ in range(episodes):
        curr_state, _ = mon.reset()

        while True:
            action = np.random.randint(4) if np.random.random() < 0.3 else int(np.argmax(Q[curr_state]))
            next_state, reward, done, trunc, info = mon.step(action) # STL logic occurs in STLOrderMonitoring's .step()

            # alpha (learning rate) = 0.1, gamma (discount factor) = 0.99 | hard coded values
            Q[curr_state][action] += 0.1 * (reward + 0.99 * np.max(Q[next_state]) * (1 - done) - Q[curr_state][action])
            
            curr_state, steps = next_state, steps + 1
            stl_total += info["reward_parts"]["stl_order"]

            if info["lap_finished"]:
                laps.append(len(mon.reward_history)) # lap is lenght (assume each action results in same distance traveled) of a lap
            if info["window_closed"]:
                closed += 1; pos += info["h_label"] == H_POS; neg += info["h_label"] == H_NEG

            if done or trunc:
                break

        # tracks how many times rho_order went beserk (rho_order reward was Nan or inf)
        rho_finite += np.isfinite(info["rho_order"])
        
    return dict(mode=mode, weight=weight, window=f"({window_len},{overlap})", episodes=episodes, total_steps=steps, finished_laps=len(laps), windows_closed=closed, POS=int(pos), NEG=int(neg), stl_reward_total=round(stl_total, 1), eps_with_finite_rho_order=int(rho_finite), time_in_seconds=f"{round(time.perf_counter() - t0, 1)} s")

res = pd.DataFrame([train("robustness", 0.1938, 1, 0)])
print(res.to_string(index=False))
```

## Parameter Sweep using sweep.py

### Experiment Setup

Each experiment in ```experiments``` sweeps through a list of different weights for a given STL configuration: 
- mode = "robustness" -> where the stl reward contribution directly becomes weight * window_robustness for a given window
- window = (window_len, overlap)
- weights = [list of weights to sweep through]

```python
import os
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

# run from the folder that contains stl.py and race_env.py
sys.path.insert(0, os.getcwd()) 

from race_env import RaceEnv
from stl import (STLOrderMonitor, STL_REWARDS, robustness_weight, BHNRWindow)
from sweep import (SETTINGS, run_jobs, job_id, train, greedy_action, PLAIN, LABEL_ONLY, BASELINE, load_results, summarize, compare)
from sweep import SETTINGS as SWEEP_SETTINGS

# run from "RL_planner/Demo Results/test_experiments" directory
COURSE_1 = "../../ros2_ws/src/pylon_2026_world/purt_course.yaml"
COURSE_2 = "../../ros2_ws/src/pylon_2026_world/purt_course2.yaml"

# configs
cell_size = 1.0
first_stage = 1
r1, r2 = 3.0, 9.5
h_bins = [0.0]

seeds = [1, 3, 42, 67, 99, 2027]


# Setting up the experiments
experiments = [ # also called "arms" in sweep.py
    dict(mode="robustness", window=(1, 0), weights=[round(robustness_weight(f, 1, 0), 4) for f in (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0)])
    # dict(mode="robustness", window=(2, 1), weights=[round(robustness_weight(f, 1, 0), 4) for f in (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0)]),
    # dict(mode="robustness", window=(2, 0), weights=[round(robustness_weight(f, 1, 0), 4) for f in (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0)]),
    # dict(mode="robustness", window=(3, 1), weights=[round(robustness_weight(f, 1, 0), 4) for f in (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0)]),
    # dict(mode="robustness", window=(3, 0), weights=[round(robustness_weight(f, 1, 0), 4) for f in (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0)])
]
run_settings = {**SWEEP_SETTINGS, **SETTINGS, "CELL_SIZE": cell_size, "FIRST_STAGE": first_stage, "R1": r1, "R2": r2, "H_BINS": h_bins}

```


### Setting up & Running Jobs (for each experiments)

Each job in ```jobs``` correspond to a specific weight configuration for the given STL configuration and seed. The aggregate results of all the runned jobs are stored in ```results.jsonl``` in the "RL planner/RL Tutorial/Demo Results" directory.\

```python
# Creating jobs for the experiments
N_JOBS = max(1, (os.cpu_count() or 2) - 2) # enables parallel computing
RESULTS_PATH = "results.jsonl" # assuming running from the same "RL_planner/Demo Results/test_experiments" directory

# list of jobs that corresponds to each experiment
jobs = []

for seed in seeds:
    # BASELINE as Q-learning only (q, H_t excluded, STL & stage reward excluded)
    # PLAIN as Q-learning w/ stage label & reward, no STL label or reward
    jobs += [dict(BASELINE, seed=seed), dict(PLAIN, seed=seed)] # adding jobs for PLAIN & BASELINE
    
    for experiment in experiments:
        length, overlap = experiment["window"]

        # LABEL_ONLY as Q-learning, stage label & reward, and H_t label (STL reward excluded)
        jobs.append(dict(LABEL_ONLY(length, overlap), seed=seed)) # adding jobs for LABEL_ONLY
        jobs += [dict(mode=experiment["mode"], window_len=length, overlap=overlap, w=weight, seed=seed) for weight in experiment["weights"]] # adding jobs for STL w/ label & reward

jobs = list({job_id(j): j for j in jobs}.values()) # removes redundant experiments 


def main():
    # Running the experiments
    run_jobs(jobs, RESULTS_PATH, workers=N_JOBS, course_path=COURSE_1, settings=run_settings)


if __name__ == "__main__":
    main()

```

An example of a job is included below:

```python
jobs[3] = {
    mode=experiment["mode"], 
    window_len=1, 
    overlap=0, 
    w=round(robustness_weight(0.5, 1, 0), 4), 
    seed=1
}
```

## TODO outline:
- BHNR Window Eq, Vars, & how they're tracked/repr in our implementation — done 
    - basic training loop ex w/ user specified values for STL_CONFIG dict + printed result + comments to clarify - done
    - annotate the training loop myself — done
    - figure out what the exit condition is (convergence built in from the wrapped race_env) - dsone
    - modify the performance metrics a little (lap rate, etc...) - done
    - paste it back in here - done
- parameter sweep experiment setups - done
    - setting up the parameter sweep arms w/ user defined values or ranges - done
    - setting up experiments w/ the arm - done
    - running experiments w/ the arm - done