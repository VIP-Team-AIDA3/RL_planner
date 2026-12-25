"""Run and analyze STL sweep experiments

Running the experiments:
- experiment_jobs()
    - run_jobs()
        - run_job()
            - train()
            - evaluate()
python sweep.py run phase3 results.jsonl --workers 8

Analyzing the experiments' results:
- load_results()
    - print_analysis()
        - summarize()
        - compare()
python sweep.py analyze results.jsonl --min-seeds 5 [--csv summary.csv]
"""

import json
import os
import time
from collections import defaultdict
from typing import NamedTuple

import numpy as np
import pandas as pd

from race_env import RaceEnv
from stl import STL_REWARDS, STLOrderMonitor, hover_gain_per_step, robustness_weight

__all__ = ["COURSE_PATH", "SETTINGS", "job_id", "greedy_action", "Trained", "train", "evaluate", "run_job", "run_jobs",
           "rob", "delta", "BASELINE", "PLAIN", "LABEL_ONLY", "EXPERIMENTS", "experiment_jobs",
           "KEYS", "METRICS", "load_results", "summarize", "welch_t", "control_for", "compare"]


COURSE_PATH = "purt_course.yaml"
SETTINGS = {"MAX_STEPS": 400, "NOISE": 0.25, "DISCOUNT_FACTOR": 0.99, "ALPHA": 0.1, "EPSILON": 0.3,
            "test_rollouts": 200, "episodes": 8000, "checkpoint_every": 250, "checkpoint_rollouts": 30,
            "CELL_SIZE": 1.0, "FIRST_STAGE": 1, "R1": 3.0, "R2": 9.5, "H_BINS": [0.0]}

OPTIONAL_KEYS = ("first_stage", "label")


# The major helpers

# Assigns unique identifier to each "experiment"
def job_id(job, default_episodes=SETTINGS["episodes"]):
    base = (f"{job['mode']}|L{job['window_len']}|ov{job['overlap']}|w{job['w']:.4g}|s{job['seed']}"
            f"|ep{job.get('episodes', default_episodes)}")
    
    if "first_stage" in job:
        base += f"|fs{job['first_stage']}"
    if "label" in job and not job["label"]:
        base += "|nolabel"

    return base

def greedy_action(Q, state, n_actions):
    return int(np.argmax(Q[state])) if state in Q else np.random.randint(n_actions)

# Runs evaluation episodes and collects successful lap lengths and STL robustness scores
def _rollouts(monitor, Q, n):
    laps, rho_order, rho_avoid, stl_sums = [], [], [], []

    for _ in range(n):
        state, _ = monitor.reset()
        stl = 0.0

        while True:
            state, _, done, truncated, info = monitor.step(greedy_action(Q, state, monitor.action_space.n))
            stl += info["reward_parts"]["stl_order"]
            if done or truncated:
                break

        if info["lap_finished"]:
            laps.append(len(monitor.reward_history)) # lap is lenght of a lap; operates on the premise that each action (which yields a reward) results in the same distance traveled. Will have to be tweaked to fit physics
            rho_order.append(info["rho_order"])
            rho_avoid.append(info["rho_avoidance"])
            stl_sums.append(stl)

    return laps, rho_order, rho_avoid, stl_sums

# Callback to preserve np randomness (fn() to execute on a seperate thread)
def _isolated(fn):
    state = np.random.get_state()
    try:
        return fn()
    finally:
        np.random.set_state(state)


class Trained(NamedTuple):
    monitor: STLOrderMonitor
    Q: dict
    visited: set
    curve: list
    train_s: float
    ep_total: np.ndarray
    ep_stl: np.ndarray
    ep_gate: np.ndarray
    ep_pylon: np.ndarray
    ep_steps: np.ndarray
    ep_lap: np.ndarray

# Core Q-learning training loop w/ metrics for a trained agent
def train(job, course_path=COURSE_PATH, settings=SETTINGS):
    mode, L, ov, w, seed = job["mode"], int(job["window_len"]), int(job["overlap"]), float(job["w"]), int(job["seed"])
    episodes = int(job.get("episodes", settings["episodes"]))
    np.random.seed(seed)

    env = RaceEnv(course_path, CELL_SIZE_M=settings["CELL_SIZE"], MAX_STEPS=settings["MAX_STEPS"], NOISE=settings["NOISE"])
    stages_from = int(job.get("first_stage", 0 if w == 0 else settings["FIRST_STAGE"]))
    monitor = STLOrderMonitor(env, REWARDS={**STL_REWARDS, "stl_order": w}, r1=settings["R1"], r2=settings["R2"], first_stage=stages_from,
                              window_len=L, overlap=ov, reward_mode=mode, H_BINS=settings["H_BINS"],
                              observe_label=bool(job.get("label", True)))
    n_actions = monitor.action_space.n
    Q = defaultdict(lambda: np.random.random(n_actions))
    visited = set()

    ep_total, ep_stl, ep_gate, ep_pylon, ep_steps, ep_lap = (np.zeros(episodes) for _ in range(6))
    curve, eval_time, t0 = [], 0.0, time.perf_counter()
    for ep in range(episodes):
        state, _ = monitor.reset()
        visited.add(state)

        while True:
            action = np.random.randint(n_actions) if np.random.random() < settings["EPSILON"] else int(np.argmax(Q[state]))
            nxt, reward, done, truncated, info = monitor.step(action)
            Q[state][action] += settings["ALPHA"] * (reward + settings["DISCOUNT_FACTOR"] * np.max(Q[nxt]) * (1 - done) - Q[state][action])
            visited.add(nxt)
            
            parts = info["reward_parts"]
            ep_total[ep] += reward
            ep_stl[ep] += parts["stl_order"]
            ep_gate[ep] += parts["midpoint"] + parts["endpoint"]
            ep_pylon[ep] += parts["pylon_field"]
            ep_steps[ep] += 1
            state = nxt
            
            if done or truncated:
                break

        ep_lap[ep] = float(info["lap_finished"])
        if (ep + 1) % settings["checkpoint_every"] == 0:
            t_eval = time.perf_counter()

            laps = _isolated(lambda: _rollouts(monitor, Q, settings["checkpoint_rollouts"])[0])
            curve.append((ep + 1, len(laps) / settings["checkpoint_rollouts"]))
            eval_time += time.perf_counter() - t_eval

    train_s = time.perf_counter() - t0 - eval_time

    # Returns a Trained obj
    return Trained(monitor, Q, visited, curve, train_s, ep_total, ep_stl, ep_gate, ep_pylon, ep_steps, ep_lap)

# Evaluates the performance of the Trained obj's Q-learning policy under no noise/yes noise
def evaluate(trained, settings=SETTINGS):
    monitor, Q = trained.monitor, trained.Q
    laps, rho_order, rho_avoid, stl_sums = _isolated(lambda: _rollouts(monitor, Q, settings["test_rollouts"]))

    monitor.env.NOISE = 0 
    nf_laps, *_ = _isolated(lambda: _rollouts(monitor, Q, 1))
    monitor.env.NOISE = settings["NOISE"]

    return {"laps": laps, "rho_order": rho_order, "rho_avoid": rho_avoid, "stl_sums": stl_sums, "nf_laps": nf_laps} # nf_laps = num of finished laps

# Combines the returned metrics from evaluate() and train() into one overall dictionary
def run_job(job, course_path=COURSE_PATH, settings=SETTINGS):
    mode, L, ov, w = job["mode"], int(job["window_len"]), int(job["overlap"]), float(job["w"])
    tr = train(job, course_path, settings)
    ev = evaluate(tr, settings)
    laps, rho_order, rho_avoid, stl_sums, nf_laps = ev["laps"], ev["rho_order"], ev["rho_avoid"], ev["stl_sums"], ev["nf_laps"]

    last = slice(-500, None)
    stride = L - ov
    ep90 = next((e for e, rate in tr.curve if rate >= 0.9), np.nan)
    finished = bool(laps)

    return {
        **{k: job[k] for k in ("mode", "window_len", "overlap", "w", "seed") + OPTIONAL_KEYS if k in job},
        "episodes": len(tr.ep_steps), "stride": stride,
        "hover_gain_per_step": hover_gain_per_step(w, L, ov, mode),
        "lap_rate": len(laps) / settings["test_rollouts"],
        "lap_steps": float(np.mean(laps)) if finished else np.nan, #steps = number of actions taken
        "lap_steps_min": int(np.min(laps)) if finished else np.nan,
        "lap_steps_median": float(np.median(laps)) if finished else np.nan,
        "noisefree_lap_steps": int(nf_laps[0]) if nf_laps else np.nan,
        "rho_order": float(np.mean(rho_order)) if finished else np.nan,
        "rho_order_min": float(np.min(rho_order)) if finished else np.nan,
        "rho_avoidance": float(np.mean(rho_avoid)) if finished else np.nan, #rho_avoidance = not rho_G_k+1
        "rho_avoidance_min": float(np.min(rho_avoid)) if finished else np.nan,
        "greedy_stl_per_lap": float(np.mean(stl_sums)) if finished else np.nan,
        "train_s": tr.train_s, "train_steps": int(tr.ep_steps.sum()), "states": len(tr.visited),
        "ep_to_90": ep90, "curve": tr.curve,
        "tr_total": float(tr.ep_total[last].mean()), 
        "tr_stl": float(tr.ep_stl[last].mean()),
        "tr_gate": float(tr.ep_gate[last].mean()), 
        "tr_pylon": float(tr.ep_pylon[last].mean()),
        "tr_neutral": float(-tr.ep_steps[last].mean()), 
        "tr_steps": float(tr.ep_steps[last].mean()),
        "tr_lap_rate": float(tr.ep_lap[last].mean()),
    }


def run_jobs(jobs, out_path, workers=1, log=print, course_path=COURSE_PATH, settings=SETTINGS):
    """Run jobs not already in out_path, appending one line per result. Keep workers <= physical cores."""
    done_ids = set()
    if os.path.exists(out_path):
        with open(out_path) as f:
            done_ids = {job_id(json.loads(line)) for line in f if line.strip()}
    todo = [j for j in jobs if job_id(j, settings["episodes"]) not in done_ids]
    log(f"{len(jobs)} jobs, {len(done_ids)} results already in {out_path}, {len(todo)} to run on {workers} worker(s)")
    start = time.perf_counter()

    def finish(i, job, res):
        with open(out_path, "a") as f:
            f.write(json.dumps(res) + "\n")
        log(f"[{i}/{len(todo)}] {time.perf_counter() - start:>6.0f}s  {job_id(job, settings['episodes'])}: lap {res['lap_rate']:.0%}, "
            f"steps {res['lap_steps']:.1f} (nf {res['noisefree_lap_steps']}), train {res['train_s']:.0f}s")

    if workers <= 1:
        for i, job in enumerate(todo, start=1):
            finish(i, job, run_job(job, course_path, settings))
        return
    
    from concurrent.futures import ProcessPoolExecutor, as_completed
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(run_job, job, course_path, settings): job for job in todo}
        for i, fut in enumerate(as_completed(futures), start=1):
            finish(i, futures[fut], fut.result())


# Experimental configs

SEEDS_2 = (67, 123)
SEEDS_6 = (67, 123, 42, 7, 99, 2024)
SEEDS_10 = (67, 123, 42, 7, 99, 2024, 11, 31, 58, 76)


def rob(L, ov, f):
    return dict(mode="robustness", window_len=L, overlap=ov, w=round(robustness_weight(f, L, ov), 4))

# All things "delta" mode remain unused in the stl_replay.ipynb implementation 
def delta(L, ov, w):
    return dict(mode="delta", window_len=L, overlap=ov, w=w)

# Clarification: hover weight for "robustness" mode (f) = STL Robustness weight for "delta" mode (w)


# Q-learning only (q, H_t excluded), no STL reward (STL weight = 0)
BASELINE = dict(mode="robustness", window_len=3, overlap=1, w=0)

# Q-learning w/ stage label (q, num gates passed), no STL reward
PLAIN = dict(BASELINE, first_stage=1, label=False)

# Q-Learning w/ stage label and robustness label (H_t), no STL reward
LABEL_ONLY = lambda L, ov: dict(mode="robustness", window_len=L, overlap=ov, w=0, first_stage=1)

CONFIRM = [PLAIN, LABEL_ONLY(3, 1), LABEL_ONLY(1, 0),
           rob(1, 0, 0.5), rob(3, 1, 0.5), rob(6, 5, 0.5),
           delta(2, 1, 3), delta(3, 1, 3), delta(2, 1, 30)]

# Generates the jobs for testing window lengths and overlaps (experiments)
def phase1():
    configs = [(1, 0), (2, 1), (3, 2), (6, 5), (2, 0), (3, 1), (4, 2), (3, 0), (6, 3), (6, 0)]
    jobs = []
    for seed in SEEDS_2:
        jobs.append(dict(BASELINE, seed=seed))
        for L, ov in configs:
            jobs += [dict(rob(L, ov, 0.5), seed=seed), dict(delta(L, ov, 3), seed=seed)]
    jobs.append(dict(BASELINE, seed=42))
    return jobs

# Generates jobs for diff reward weights and control config experiments
def phase2():
    jobs = [dict(c, seed=s) for s in (67, 123, 42) for c in (PLAIN, LABEL_ONLY(3, 1))]
    jobs += [dict(LABEL_ONLY(1, 0), seed=s) for s in SEEDS_2]
    for seed in SEEDS_2:
        for L, ov in [(1, 0), (3, 1)]:
            jobs += [dict(rob(L, ov, f), seed=seed) for f in (0.25, 0.9, 2.0)]
        for L, ov in [(2, 1), (3, 1)]:
            jobs += [dict(delta(L, ov, w), seed=seed) for w in (1, 10, 30)]
    return jobs

# Generates jobs to confirm the selected configs over 10 seeds
def phase3():
    return [dict(c, seed=s) for s in SEEDS_10 for c in CONFIRM]

# Generates jobs for more diff window and weight combinations experiments
def phase4():
    trend = [rob(2, 1, 0.5), rob(3, 2, 0.5), delta(1, 0, 3), delta(3, 2, 3), delta(6, 5, 3)]
    weights = [rob(1, 0, f) for f in (0.25, 0.9, 2.0)] + [delta(2, 1, w) for w in (1, 10)]
    return [dict(c, seed=s) for s in SEEDS_6 for c in trend + weights]

# Generates jobs for diff robustness hover weights (reward weights)
def phase5():
    hover = [rob(1, 0, f) for f in (4, 8, 16, 32)]
    finalists = [delta(3, 2, 3), rob(1, 0, 2.0)]
    return ([dict(c, seed=s) for s in SEEDS_6 for c in hover] +
            [dict(c, seed=s) for s in SEEDS_10[6:] for c in finalists])

EXPERIMENTS = {f.__name__: f for f in (phase1, phase2, phase3, phase4, phase5)}

# Executes the given type of experiment (phase) in EXPERIMENTS 
def experiment_jobs(name):
    if name not in EXPERIMENTS:
        raise ValueError(f"unknown experiment {name!r}; choose one of {sorted(EXPERIMENTS)}")
    return EXPERIMENTS[name]()


KEYS = ["cond", "mode", "window_len", "overlap", "w"]
METRICS = ["lap_rate", "lap_steps", "lap_steps_min", "noisefree_lap_steps", "rho_order", "rho_avoidance", "ep_to_90", "auc_1500",
           "lap@500", "lap@1000", "lap@1500", "train_s", "train_steps", "states", "tr_stl", "tr_gate", "tr_pylon",
           "tr_neutral", "tr_total", "tr_lap_rate", "greedy_stl_per_lap", "hover_gain_per_step"]

# curve metric measures the learning curve (episode checkpoint, lap rate over the interval btwn curr ep checkpoint and prev ep checkpoint)
def _curve_features(curve):
    c = {int(e): r for e, r in curve}
    early = [c[e] for e in (250, 500, 750, 1000, 1250, 1500) if e in c]
    return pd.Series({"auc_1500": np.mean(early) if early else np.nan,
                      "lap@500": c.get(500), "lap@1000": c.get(1000), "lap@1500": c.get(1500)})


def load_results(path):
    with open(path) as f:
        df = pd.DataFrame([json.loads(line) for line in f if line.strip()])
    for col in ("first_stage", "label"):
        if col not in df:
            df[col] = np.nan
    df["first_stage"] = df["first_stage"].fillna(pd.Series(np.where(df["w"] == 0, 0, 1), index=df.index)).astype(int)
    df["label"] = df["label"].fillna(True).astype(bool)

    def name(r):
        if not r.label:
            return "plain"
        return "STL" if r.w != 0 else ("label-only" if r.first_stage == 1 else "baseline(fs0)")
    df["cond"] = df.apply(name, axis=1)
    return pd.concat([df, df["curve"].apply(_curve_features)], axis=1)


def summarize(df):
    g = df.groupby(KEYS)
    out = g[METRICS].mean()
    out["n_seeds"] = g.size()
    for m in ("lap_rate", "lap_steps", "noisefree_lap_steps", "auc_1500", "train_s"):
        out[m + "_sd"] = g[m].std()
    out["stride"] = out.index.get_level_values("window_len") - out.index.get_level_values("overlap")
    comp = out[["tr_stl", "tr_gate", "tr_pylon", "tr_neutral"]].abs()
    out["stl_share"] = comp["tr_stl"] / comp.sum(axis=1)
    return out.reset_index()


def welch_t(a, b):
    a, b = np.asarray(a, float), np.asarray(b, float)
    if len(a) < 2 or len(b) < 2:
        return np.nan
    se = np.sqrt(a.var(ddof=1) / len(a) + b.var(ddof=1) / len(b))
    return (a.mean() - b.mean()) / se if se > 0 else np.nan


def _select(df, cond, L=None, ov=None, stride=None):
    m = df["cond"] == cond
    if L is not None:
        m &= (df["window_len"] == L) & (df["overlap"] == ov)
    if stride is not None:
        m &= (df["window_len"] - df["overlap"]) == stride
    return df[m]


def control_for(df, row):
    same = _select(df, "label-only", row["window_len"], row["overlap"])
    return same if len(same) >= 2 else _select(df, "label-only", stride=row["window_len"] - row["overlap"])


def compare(df, metric, min_seeds=5):
    plain = _select(df, "plain")[metric].dropna()
    rows = []
    for key, grp in df[df["cond"] == "STL"].groupby(KEYS):
        vals = grp[metric].dropna()
        if len(vals) < min_seeds:
            continue
        row = dict(zip(KEYS, key))
        ctrl = control_for(df, row)[metric].dropna()
        rows.append({**{k: row[k] for k in ("mode", "window_len", "overlap", "w")}, "n": len(vals), "mean": vals.mean(),
                     "d_vs_plain": vals.mean() - plain.mean() if len(plain) else np.nan, "t_plain": welch_t(vals, plain),
                     "d_vs_label": vals.mean() - ctrl.mean() if len(ctrl) else np.nan, "t_label": welch_t(vals, ctrl)})
    cols = ["mode", "window_len", "overlap", "w", "n", "mean", "d_vs_plain", "t_plain", "d_vs_label", "t_label"]
    out = pd.DataFrame(rows, columns=cols)
    return out.sort_values(["mode", "window_len", "overlap", "w"])


def _print_analysis(df, min_seeds, csv_path=None):
    s = summarize(df)
    if csv_path:
        s.to_csv(csv_path, index=False)
    pd.set_option("display.width", 260, "display.max_columns", 40)
    cols = ["cond", "mode", "window_len", "overlap", "stride", "w", "n_seeds", "lap_rate", "lap_steps", "lap_steps_sd",
            "noisefree_lap_steps", "auc_1500", "lap@1000", "ep_to_90", "train_s", "tr_stl", "stl_share"]
    print(f"=== per condition (means over seeds; conditions with >= {min_seeds} seeds) ===")
    print(s[s.n_seeds >= min_seeds].sort_values(["cond", "mode", "window_len", "overlap", "w"])[cols].round(2).to_string(index=False))
    for metric, note in [("lap_steps", "lower = better"), ("noisefree_lap_steps", "lower = better"),
                         ("lap_rate", "higher = better"), ("auc_1500", "higher = learns faster")]:
        out = compare(df, metric, min_seeds)
        if len(out):
            print(f"\n=== {metric} ({note}); t > 2 in magnitude is roughly significant ===")
            print(out.round(3).to_string(index=False))


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run", help="run a phase (or a jobs .json file); results are appended and finished jobs skipped")
    p_run.add_argument("jobs", help=f"one of {sorted(EXPERIMENTS)}, or the path of a jobs .json file")
    p_run.add_argument("results", help="results .jsonl file")
    p_run.add_argument("--workers", type=int, default=1, help="parallel processes (default 1); keep <= physical cores")
    p_an = sub.add_parser("analyze", help="per-condition table and comparisons against the plain / label-only controls")
    p_an.add_argument("results", help="results .jsonl file")
    p_an.add_argument("--min-seeds", type=int, default=5)
    p_an.add_argument("--csv", help="also write the per-condition table to this csv file")
    args = ap.parse_args(argv)
    if args.cmd == "run":
        if args.jobs in EXPERIMENTS:
            jobs = experiment_jobs(args.jobs)
        elif os.path.exists(args.jobs):
            jobs = json.load(open(args.jobs))
        else:
            ap.error(f"{args.jobs!r} is neither a phase ({', '.join(sorted(EXPERIMENTS))}) nor an existing jobs .json file")
        run_jobs(jobs, args.results, workers=args.workers, log=lambda m: print(m, flush=True))
    else:
        _print_analysis(load_results(args.results), args.min_seeds, args.csv)


if __name__ == "__main__":
    main()
