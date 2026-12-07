#!/usr/bin/env python3
"""Summarize one control-scheme experiment: task results and vibration from the arm's own feedback.

    python3 analyze_control_experiment.py <experiment folder>

Writes into <folder>/analysis/:
    trials.csv     one row per counted run (main, pilot, replay, noise) with its metrics
    summary.md     per-condition tables of the closed-loop trials and of the replays
    summary.json   the same numbers for further scripts

Vibration uses joints 1, 2, 3, 5 and 6 (joint 4 is held) while policy commands reach
the arm (armed rows of feedback.csv.gz), resampled to 200 Hz:

    V1  RMS of motor speed above 3 Hz (rad/s), mean over joints            main metric
    V2  direction reversals per second; deadband = 3 sigma of the noise floor
    V3  share of speed power above 3 Hz
    V4  speed power at the policy step rate +-1 Hz and twice that (command steps of A / A+C)
    V5  RMS of motor current above 3 Hz (A), joints 2 and 3
    V6  merge response: speed RMS above 8 Hz 40-120 ms after a chunk merge divided by 0-30 ms after it
        (merges come about every 0.2 s at 30 Hz, so the comparison stays inside one merge interval)
    T1  RMS of command minus measured joint position at command ticks (normalized units, actions.jsonl);
        sampled at the command rate, so compare it only between conditions with the same command rate
"""

import csv
import gzip
import json
import math
import sys
import warnings
from pathlib import Path

import numpy as np
from scipy import signal, stats

JOINTS = (1, 2, 3, 5, 6)
LOADED = (2, 3)
FS = 200.0
HP_HZ = 3.0
MERGE_EARLY_S = (0.0, 0.03)
MERGE_LATE_S = (0.04, 0.12)
CONDITIONS = ("A", "A+B", "A+C", "A+B+C")
DEFAULT_DEADBAND = 0.005  # rad/s, used until a noise-floor run exists
METRICS = ("v1_hf_speed_rms", "v2_reversals_per_s", "v3_hf_share", "v4_step", "v4_step_2x", "v5_hf_current_rms",
           "v6_merge_ratio", "t1_tracking_rms")


def read_jsonl(path):
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
    except FileNotFoundError:
        pass
    return rows


def load_feedback(run):
    path = Path(run) / "feedback.csv.gz"
    if not path.is_file():
        return None
    with gzip.open(path, "rt", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        rows = [r for r in reader if len(r) == len(header)]
    if header is None or len(rows) < 20:
        return None
    a = np.asarray(rows, dtype=float)
    col = {name: i for i, name in enumerate(header)}
    t_unix, motor_t = a[:, col["t_unix"]], a[:, col["motor_t"]]
    # SDK receive time when it shares the poll clock, else the poll time.
    t = motor_t if abs(float(np.median(t_unix - motor_t))) < 2.0 else t_unix
    previous = np.maximum.accumulate(np.r_[-np.inf, t[:-1]])
    keep = t > previous  # one row per new motor frame, strictly increasing time
    return {
        "t": t[keep],
        "unix_offset": float(np.median(t_unix[keep] - t[keep])),
        "speed": a[keep][:, [col[f"speed_{j}"] for j in JOINTS]] / 1000.0,
        "current": a[keep][:, [col[f"current_{j}"] for j in JOINTS]] / 1000.0,
        "armed": a[keep][:, col["armed"]] > 0.5,
    }


def uniform(t, x):
    grid = np.arange(t[0], t[-1], 1.0 / FS)
    return grid, np.column_stack([np.interp(grid, t, x[:, k]) for k in range(x.shape[1])])


def highpass(x):
    sos = signal.butter(4, HP_HZ, "highpass", fs=FS, output="sos")
    return signal.sosfiltfilt(sos, x, axis=0)


def rms(x, axis=0):
    return np.sqrt(np.mean(np.square(x), axis=axis))


def reversals(v, band):
    """Sign changes of each joint speed, ignoring values inside the deadband."""
    flips = []
    for k in range(v.shape[1]):
        s = np.where(v[:, k] > band[k], 1, np.where(v[:, k] < -band[k], -1, 0))
        s = s[s != 0]
        flips.append(int(np.count_nonzero(s[1:] != s[:-1])) if len(s) > 1 else 0)
    return np.asarray(flips, dtype=float)


def segment(run, armed_only):
    fb = load_feedback(run)
    if fb is None:
        return None
    mask = fb["armed"] if armed_only else np.ones(len(fb["t"]), bool)
    if mask.sum() < 2 * FS:
        return None
    t = fb["t"][mask]
    grid, speed = uniform(t, fb["speed"][mask])
    _, current = uniform(t, fb["current"][mask])
    return {"grid": grid, "unix": grid + fb["unix_offset"], "speed": speed, "current": current}


def noise_deadband(runs):
    sigmas = []
    for run in runs:
        seg = segment(run, armed_only=False)
        if seg is not None:
            sigmas.append(np.std(seg["speed"], axis=0))
    if not sigmas:
        return np.full(len(JOINTS), DEFAULT_DEADBAND), 0
    return 3.0 * np.mean(sigmas, axis=0), len(sigmas)


def command_log(run):
    """Chunk merge times (unix s) and tracking RMS from the per-tick action log."""
    merges, errors, previous = [], [], None
    path = Path(run) / "actions.jsonl"
    if not path.is_file():
        return merges, None
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                tick = json.loads(line)
            except ValueError:
                continue
            queue = tick.get("queue_remaining")
            if previous is not None and queue is not None and queue > previous:
                merges.append(tick["time_unix_ms"] / 1000.0)
            previous = queue
            command, measured = tick.get("command"), tick.get("measured")
            if command and measured:
                errors.append([command[f"joint_{j}.pos"] - measured[f"joint_{j}.pos"] for j in JOINTS])
    return merges, float(np.mean(rms(np.asarray(errors)))) if errors else None


def step_bands(action_hz):
    """Bands of the staircase left by one command per policy step, below the 100 Hz Nyquist limit."""
    return {key: (k * action_hz - 1.0, k * action_hz + 1.0)
            for key, k in (("v4_step", 1), ("v4_step_2x", 2)) if k * action_hz + 1.0 < FS / 2}


def vibration(run, band, bands, armed_only=True):
    seg = segment(run, armed_only)
    if seg is None:
        return {}
    speed, current = seg["speed"], seg["current"]
    duration = seg["grid"][-1] - seg["grid"][0]
    hp_speed = highpass(speed)
    hp_current = highpass(current)
    f, pxx = signal.welch(speed - speed.mean(0), fs=FS, nperseg=min(len(speed), 512), axis=0)
    df = f[1] - f[0]
    total = pxx.sum(0)
    out = {
        "feedback_s": duration,
        "v1_hf_speed_rms": float(np.mean(rms(hp_speed))),
        "v2_reversals_per_s": float(np.mean(reversals(speed, band)) / duration),
        "v3_hf_share": float(np.mean(pxx[f >= HP_HZ].sum(0) / np.where(total > 0, total, np.nan))),
        "v5_hf_current_rms": float(np.mean(rms(hp_current[:, [JOINTS.index(j) for j in LOADED]]))),
    }
    for key, (lo, hi) in bands.items():
        out[key] = float(np.mean(pxx[(f >= lo) & (f <= hi)].sum(0) * df))
    for j, value in zip(JOINTS, rms(hp_speed)):
        out[f"v1_joint_{j}"] = float(value)
    if armed_only:
        merges, tracking = command_log(run)
        out["t1_tracking_rms"] = tracking
        out["merges"] = len(merges)
        if len(merges) > 2:
            sos8 = signal.butter(4, 8.0, "highpass", fs=FS, output="sos")
            env = np.sqrt(np.mean(np.square(signal.sosfiltfilt(sos8, speed, axis=0)), axis=1))
            m = np.asarray(merges)
            j = np.searchsorted(m, seg["unix"], side="right") - 1
            since = np.where(j >= 0, seg["unix"] - m[np.clip(j, 0, None)], np.nan)
            early = (since >= MERGE_EARLY_S[0]) & (since < MERGE_EARLY_S[1])
            late = (since >= MERGE_LATE_S[0]) & (since < MERGE_LATE_S[1])
            if early.any() and late.any():
                out["v6_merge_ratio"] = float(np.mean(env[late]) / np.mean(env[early]))
    return out


def holm(pvalues):
    order = sorted(range(len(pvalues)), key=lambda i: pvalues[i])
    adjusted, running = [None] * len(pvalues), 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, (len(pvalues) - rank) * pvalues[i]))
        adjusted[i] = running
    return adjusted


def wilson(k, n, z=1.96):
    if n == 0:
        return None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [max(0.0, c - h), min(1.0, c + h)]


def median(values):
    values = [v for v in values if v is not None and not (isinstance(v, float) and math.isnan(v))]
    return float(np.median(values)) if values else None


def paired_tests(main):
    """A against each other condition, paired by block: McNemar (success), Wilcoxon (progress, V1)."""
    blocks = {}
    for row in main:
        blocks.setdefault(row["block"], {})[row["condition"]] = row
    tests = []
    for other in CONDITIONS[1:]:
        pairs = [(b["A"], b[other]) for b in blocks.values() if "A" in b and other in b]
        b = sum(1 for x, y in pairs if x["success"] and not y["success"])
        c = sum(1 for x, y in pairs if not x["success"] and y["success"])
        p_success = stats.binomtest(min(b, c), b + c, 0.5).pvalue if b + c else 1.0
        result = {"pair": f"A vs {other}", "blocks": len(pairs), "A_only_success": b, "other_only_success": c,
                  "p_success": p_success}
        for key, getter in (("progress", lambda r: r["stage"]), ("v1", lambda r: r.get("v1_hf_speed_rms"))):
            xs = [(getter(x), getter(y)) for x, y in pairs if getter(x) is not None and getter(y) is not None]
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    result[f"p_{key}"] = float(stats.wilcoxon([x for x, _ in xs], [y for _, y in xs]).pvalue)
            except ValueError:
                result[f"p_{key}"] = None
        tests.append(result)
    for key in ("p_success", "p_progress", "p_v1"):
        values = [t[key] for t in tests]
        if all(v is not None for v in values):
            for t, adj in zip(tests, holm(values)):
                t[key + "_holm"] = adj
    complete = [b for b in blocks.values() if all(c in b for c in CONDITIONS)]
    friedman = None
    if len(complete) >= 3:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                friedman = float(stats.friedmanchisquare(*[[b[c]["stage"] for b in complete] for c in CONDITIONS]).pvalue)
        except ValueError:
            friedman = None
    return tests, {"complete_blocks": len(complete), "friedman_progress_p": friedman}


def fmt(value, digits=3):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return "-"
    if isinstance(value, float):
        return f"{value:.{digits}g}"
    return str(value)


def main(folder):
    folder = Path(folder)
    meta = json.loads((folder / "experiment.json").read_text(encoding="utf-8"))
    records = read_jsonl(folder / "trials.jsonl")
    plan = (meta.get("replay") or {}).get("plan")
    latest = {}
    for r in records:
        if r.get("kind") in ("main", "replay") and r.get("slot") is not None:
            if r["kind"] == "replay" and r.get("plan") != plan:
                continue
            latest[(r["kind"], r["slot"])] = r
    counted = [r for (kind, _), r in latest.items() if r.get("status") in ("scored", "done")]
    counted += [r for r in records if r.get("kind") == "pilot" and r.get("status") == "scored"]
    noise = [r for r in records if r.get("kind") == "noise" and r.get("status") == "done"]
    band, noise_runs = noise_deadband([r["run"] for r in noise])
    action_hz = float(meta["fixed"]["action_hz"])
    bands = step_bands(action_hz)
    print(f"정지 잡음 {noise_runs}회 · 방향 반전 데드밴드(rad/s) {np.round(band, 4).tolist()}", flush=True)
    rows = []
    for r in noise + counted:
        metrics = vibration(r["run"], band, bands, armed_only=r["kind"] != "noise")
        rows.append({**{k: r.get(k) for k in ("kind", "slot", "block", "position", "rep", "order", "condition",
                                               "stage", "success", "failure", "source_index", "abort_reason",
                                               "control_duration_s", "effective_action_hz", "mean_loop_hz",
                                               "async_buffer_underruns", "run")}, **metrics})
        print(f"{r['kind']} {r.get('slot') or ''} {r.get('condition')} · V1 {fmt(metrics.get('v1_hf_speed_rms'))}",
              flush=True)
    out = folder / "analysis"
    out.mkdir(exist_ok=True)
    columns = sorted({k for row in rows for k in row}, key=lambda k: (k not in rows[0] if rows else 0, k))
    with open(out / "trials.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)

    main_rows = [r for r in rows if r["kind"] == "main"]
    replay_rows = [r for r in rows if r["kind"] == "replay"]
    table = []
    for c in CONDITIONS:
        sel = [r for r in main_rows if r["condition"] == c]
        k = sum(1 for r in sel if r["success"])
        table.append({"condition": c, "n": len(sel), "successes": k, "rate": k / len(sel) if sel else None,
                      "ci": wilson(k, len(sel)),
                      "progress_pct": 100 * float(np.mean([r["stage"] for r in sel])) / 5 if sel else None,
                      **{m: median([r.get(m) for r in sel]) for m in METRICS}})
    tests, overall = paired_tests(main_rows)
    replay = []
    base = {}
    for r in replay_rows:
        if r["condition"] == "A" and r.get("v1_hf_speed_rms") is not None:
            base.setdefault(r["source_index"], []).append(r["v1_hf_speed_rms"])
    for c in CONDITIONS:
        sel = [r for r in replay_rows if r["condition"] == c]
        ratios = []
        for source, values in base.items():
            mine = [r["v1_hf_speed_rms"] for r in sel if r["source_index"] == source and r.get("v1_hf_speed_rms")]
            if mine and values:
                ratios.append(float(np.median(mine) / np.median(values)))
        replay.append({"condition": c, "n": len(sel), **{m: median([r.get(m) for r in sel]) for m in METRICS},
                       "v1_vs_A": float(np.exp(np.mean(np.log(ratios)))) if ratios else None})
    summary = {"experiment": meta["id"], "checkpoint": meta["checkpoint"], "fixed": meta["fixed"], "v4_bands_hz": bands,
               "noise_floor_runs": noise_runs, "deadband_rad_s": band.tolist(), "main": table, "tests": tests,
               "overall": overall, "replay": replay}
    (out / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    f1, f2 = f"V4 {action_hz:g} Hz", f"V4 {2 * action_hz:g} Hz"
    lines = [f"# 제어 방안 실험 {meta['id']} · checkpoint-{meta['checkpoint']['step']}", "",
             f"액션 {action_hz:g} Hz · 정지 잡음 {noise_runs}회 · 진동 지표는 정책 명령 구간의 모터 피드백"
             "(200 Hz 재표본) 기준입니다.", "",
             "## 본 시행 (폐루프)", "",
             f"| 조건 | 완료 | 성공 | 성공률 | 95% 구간 | 평균 진행도 | V1 고주파 속도 RMS | V2 반전/초 | {f1} | V5 전류 리플 | V6 병합 비 | T1 추종 오차 |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for t in table:
        ci = "-" if t["ci"] is None else f"{100 * t['ci'][0]:.0f}–{100 * t['ci'][1]:.0f}%"
        rate = "-" if t["rate"] is None else f"{100 * t['rate']:.0f}%"
        progress = "-" if t["progress_pct"] is None else f"{t['progress_pct']:.0f}%"
        lines.append(f"| {t['condition']} | {t['n']} | {t['successes']} | {rate} | {ci} | {progress} | "
                     f"{fmt(t['v1_hf_speed_rms'])} | {fmt(t['v2_reversals_per_s'])} | {fmt(t['v4_step'])} | "
                     f"{fmt(t['v5_hf_current_rms'])} | {fmt(t['v6_merge_ratio'])} | {fmt(t['t1_tracking_rms'])} |")
    lines += ["", f"블록 단위 짝 비교 · 네 조건이 모두 있는 블록 {overall['complete_blocks']}개 · "
                  f"진행도 Friedman p = {fmt(overall['friedman_progress_p'])}", "",
              "| 비교 | 블록 | A만 성공 | 상대만 성공 | 성공 McNemar p (Holm) | 진행도 Wilcoxon p (Holm) | V1 Wilcoxon p (Holm) |",
              "|---|---|---|---|---|---|---|"]
    for t in tests:
        def pv(key):
            return f"{fmt(t.get(key))} ({fmt(t.get(key + '_holm'))})"
        lines.append(f"| {t['pair']} | {t['blocks']} | {t['A_only_success']} | {t['other_only_success']} | "
                     f"{pv('p_success')} | {pv('p_progress')} | {pv('p_v1')} |")
    lines += ["", "## 재생 진동 시험 (개루프, 같은 청크)", "",
              f"| 조건 | 재생 | V1 고주파 속도 RMS | A 대비 V1 | V2 반전/초 | V3 고주파 비율 | {f1} | {f2} | V5 전류 리플 | V6 병합 비 | T1 추종 오차 |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
    for t in replay:
        lines.append(f"| {t['condition']} | {t['n']} | {fmt(t['v1_hf_speed_rms'])} | {fmt(t['v1_vs_A'])} | "
                     f"{fmt(t['v2_reversals_per_s'])} | {fmt(t['v3_hf_share'])} | {fmt(t['v4_step'])} | "
                     f"{fmt(t['v4_step_2x'])} | {fmt(t['v5_hf_current_rms'])} | {fmt(t['v6_merge_ratio'])} | "
                     f"{fmt(t['t1_tracking_rms'])} |")
    lines += ["", "값은 조건별 중앙값입니다. 시행별 값은 trials.csv에 있습니다. V6은 청크 병합 후 40–120 ms와 0–30 ms의 "
                  "8 Hz 이상 진동 비입니다. T1은 명령 틱에서 잰 값이라 명령 주기가 같은 조건끼리만 비교하세요."]
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines), flush=True)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("사용법: analyze_control_experiment.py <실험 폴더>")
    main(sys.argv[1])
