"""Control-scheme comparison on Piper: schedules, trial records and summaries.

Four ways of executing the same GR00T checkpoint on the same task are compared:

    A       chunks executed as predicted, one command per policy step
    A+B     cubic B-spline between policy steps, commands at 120 Hz
    A+C     Savitzky-Golay smoothing of every chunk, one command per policy step
    A+B+C   both

Everything else is fixed for the whole experiment (FIXED). The panel tab
(experiment_panel.py) and analyze_control_experiment.py share the files defined here;
this module touches neither Tk, the robot nor the policy server.

One experiment is one folder:

    <bench>/control_experiments/<id>/experiment.json   settings, checkpoint, schedules
    <bench>/control_experiments/<id>/trials.jsonl      one line per recorded trial

The raw logs of a trial stay in the checkpoint's report folder (reports/<job>/trial-*)
and the record keeps that path. trials.jsonl is append-only: the latest line of a
schedule slot counts, so a correction is a new line, and a "redo" line leaves the slot
open for another run.
"""

import json
import math
import os
import random
import time
import uuid
from pathlib import Path

from common import SMOOTH_WINDOW, profile, read, save

TASK = "Put the cola can in the box"
INTERP_HZ = 120.0
FIXED = {
    "task": TASK,
    "mode": "async",
    # Dataset rate: the arm moves at the demonstrated speed and A / A+C command at 30 Hz.
    # An experiment keeps the values it was created with (experiment.json).
    "action_hz": 30.0,
    "blend": 4,
    "seconds": 300.0,
    "trial_speed": 100,
    "start_pose": "training",
}
CONDITIONS = ("A", "A+B", "A+C", "A+B+C")
CONDITION_TEXT = {
    "A": "단순 연결",
    "A+B": "큐빅 보간 120 Hz",
    "A+C": "SG 스무딩",
    "A+B+C": "SG 스무딩 + 큐빅 120 Hz",
}
CONDITION_SHORT = {"A": "단순 연결", "A+B": "큐빅 120Hz", "A+C": "SG", "A+B+C": "SG+큐빅"}
# Williams Latin square for four conditions: every condition takes every position in a
# block equally often and follows every other condition equally often.
WILLIAMS = ((0, 1, 3, 2), (1, 2, 0, 3), (2, 3, 1, 0), (3, 0, 2, 1))
STAGES = ("진행 없음", "접근", "파지", "들어올림", "이동", "놓기")
FAILURES = (
    "접근 실패",
    "빈 파지",
    "캔 넘어뜨림",
    "들어올림 중 낙하",
    "이동 중 낙하",
    "박스 밖에 놓음",
    "시간 초과",
    "안전 정지",
    "충돌",
    "기타",
)
REDO_REASONS = ("카메라 프레임 끊김", "CAN 오류", "추론 서버 오류", "시작 전 중단", "기타 시스템 오류")
KINDS = ("main", "pilot", "noise", "replay")
NOISE_HOLD_S = 30.0
REPLAY_REPS = 5
MAX_REPLAY_SOURCES = 3


def experiments_root():
    return profile("main").root / "control_experiments"


def condition_settings(name, action_hz):
    """Command rate and chunk smoothing of one condition; B adds 120 Hz cubic, C adds SG."""
    parts = name.split("+")
    if name not in CONDITIONS:
        raise ValueError(f"알 수 없는 조건 {name}")
    return {"control_hz": INTERP_HZ if "B" in parts else float(action_hz), "smooth": "C" in parts}


def build_schedule(positions, reps, seed):
    """Blocks of four trials (one can position, one repetition, every condition once).

    Repetition r covers every position once in a random order before repetition r+1
    starts, so slow drifts (temperature, lighting) spread over all positions. Each block
    takes one row of the Williams square; rows are dealt out as evenly as possible.
    """
    rng = random.Random(seed)
    blocks = []
    for rep in range(1, reps + 1):
        order = list(range(1, positions + 1))
        rng.shuffle(order)
        blocks.extend((position, rep) for position in order)
    rows = [index % len(WILLIAMS) for index in range(len(blocks))]
    rng.shuffle(rows)
    slots = []
    for block, ((position, rep), row) in enumerate(zip(blocks, rows), 1):
        for order, condition in enumerate(WILLIAMS[row], 1):
            slots.append({
                "slot": len(slots) + 1,
                "block": block,
                "position": position,
                "rep": rep,
                "order": order,
                "square_row": row + 1,
                "condition": CONDITIONS[condition],
            })
    return slots


def build_replay_schedule(sources, reps, seed):
    """Every source replayed reps times under every condition, conditions shuffled per source."""
    rng = random.Random(seed)
    slots = []
    for index, source in enumerate(sources, 1):
        order = [condition for condition in CONDITIONS for _ in range(reps)]
        rng.shuffle(order)
        count = dict.fromkeys(CONDITIONS, 0)
        for condition in order:
            count[condition] += 1
            slots.append({
                "slot": len(slots) + 1,
                "source_index": index,
                "source": source["run"],
                "condition": condition,
                "rep": count[condition],
            })
    return slots


def wilson(successes, n, z=1.96):
    """95% Wilson score interval of a success rate (None without trials)."""
    if n == 0:
        return None
    p = successes / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, centre - half), min(1.0, centre + half)


class Experiment:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.meta = read(self.folder / "experiment.json")
        self.trials = self.folder / "trials.jsonl"
        self._cache_key = None
        self._records = []

    # ------------------------------------------------------------ creation
    @classmethod
    def create(cls, job, positions, reps, home_speed, note=""):
        if job is None or job.get("stage") != "ready":
            raise ValueError("실기 검증 탭에서 체크포인트를 시험 대기 상태까지 준비하세요.")
        if not (1 <= positions <= 50 and 1 <= reps <= 20):
            raise ValueError("캔 위치는 1~50곳, 반복은 1~20회로 정하세요.")
        root = experiments_root()
        root.mkdir(parents=True, exist_ok=True)
        ident = time.strftime("%Y%m%d-%H%M%S")
        folder = root / ident
        while folder.exists():
            ident = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
            folder = root / ident
        folder.mkdir()
        seed = random.SystemRandom().randrange(2**31)
        meta = {
            "id": ident,
            "created": time.time(),
            "note": note,
            "checkpoint": {key: job.get(key) for key in ("id", "step", "repo", "revision", "execution_profile")},
            "fixed": dict(FIXED, home_speed=int(home_speed), smooth_window=SMOOTH_WINDOW, smooth_polyorder=2,
                          interp_hz=INTERP_HZ),
            "conditions": {name: condition_settings(name, FIXED["action_hz"]) for name in CONDITIONS},
            "positions": positions,
            "reps": reps,
            "seed": seed,
            "schedule": build_schedule(positions, reps, seed),
            "replay": None,
        }
        save(folder / "experiment.json", meta)
        (folder / "trials.jsonl").touch()
        return cls(folder)

    @staticmethod
    def list_all():
        root = experiments_root()
        if not root.is_dir():
            return []
        found = [d for d in root.iterdir() if (d / "experiment.json").is_file()]
        return sorted(found, key=lambda d: d.name, reverse=True)

    # ------------------------------------------------------------ settings
    @property
    def ident(self):
        return self.meta["id"]

    @property
    def fixed(self):
        return self.meta["fixed"]

    @property
    def schedule(self):
        return self.meta["schedule"]

    def condition(self, name):
        return self.meta["conditions"][name]

    def matches(self, job):
        """The prepared checkpoint is the one the experiment started with (same weights and engine type)."""
        if not job:
            return False
        want = self.meta["checkpoint"]
        return all(job.get(key) == want[key] for key in ("step", "repo", "revision", "execution_profile"))

    def request(self, job, kind, condition, **tag):
        """workflow.py trial arguments for one run of this experiment and the tag stored with it."""
        if kind not in KINDS:
            raise ValueError(kind)
        fixed = self.fixed
        cond = self.condition(condition)
        tag = {"experiment": self.ident, "kind": kind, "condition": condition, "request": uuid.uuid4().hex, **tag}
        args = (
            "trial", "--id", job["id"],
            "--task", fixed["task"],
            "--mode", fixed["mode"],
            "--action-hz", str(fixed["action_hz"]),
            "--control-hz", str(cond["control_hz"]),
            "--blend", str(fixed["blend"]),
            "--seconds", str(fixed["seconds"]),
            "--home-speed", str(fixed["home_speed"]),
            "--trial-speed", str(fixed["trial_speed"]),
            "--start-pose", fixed["start_pose"],
            "--smooth" if cond["smooth"] else "--no-smooth",
            "--experiment", json.dumps(tag, ensure_ascii=False),
        )
        return args, tag

    # ------------------------------------------------------------- records
    def records(self):
        try:
            stat = self.trials.stat()
            key = (stat.st_mtime_ns, stat.st_size)
        except FileNotFoundError:
            return []
        if key != self._cache_key:
            rows = []
            with self.trials.open(encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            rows.append(json.loads(line))
                        except ValueError:
                            continue  # A line cut by a power loss; the rest stays readable.
            self._records, self._cache_key = rows, key
        return self._records

    def append(self, record):
        record = dict(record, time=time.time(), experiment=self.ident)
        with self.trials.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return record

    def latest(self, kind, plan=None):
        """Latest record of every slot of one kind (replay records of the current plan only)."""
        out = {}
        for row in self.records():
            if row.get("kind") != kind or row.get("slot") is None:
                continue
            if kind == "replay" and row.get("plan") != plan:
                continue
            out[row["slot"]] = row
        return out

    def redo_counts(self, kind, plan=None):
        counts = {}
        for row in self.records():
            if row.get("kind") == kind and row.get("status") == "redo" and (kind != "replay" or row.get("plan") == plan):
                counts[row.get("slot")] = counts.get(row.get("slot"), 0) + 1
        return counts

    def next_slot(self):
        done = self.latest("main")
        for slot in self.schedule:
            row = done.get(slot["slot"])
            if not row or row.get("status") != "scored":
                return slot
        return None

    def summary(self):
        """Per condition: scored trials, successes, Wilson interval, mean progress, redo count."""
        latest = [r for r in self.latest("main").values() if r.get("status") == "scored"]
        redo = {}
        for row in self.records():
            if row.get("kind") == "main" and row.get("status") == "redo":
                redo[row.get("condition")] = redo.get(row.get("condition"), 0) + 1
        planned = {name: sum(1 for s in self.schedule if s["condition"] == name) for name in CONDITIONS}
        out = []
        for name in (*CONDITIONS, None):
            rows = [r for r in latest if name is None or r.get("condition") == name]
            n = len(rows)
            k = sum(1 for r in rows if r.get("success"))
            stages = [int(r.get("stage", 0)) for r in rows]
            out.append({
                "condition": name or "전체",
                "planned": sum(planned.values()) if name is None else planned[name],
                "n": n,
                "successes": k,
                "rate": k / n if n else None,
                "ci": wilson(k, n),
                "progress": 100.0 * sum(stages) / (5 * n) if n else None,
                "redo": sum(redo.values()) if name is None else redo.get(name, 0),
            })
        return out

    # --------------------------------------------------------------- replay
    @property
    def replay(self):
        return self.meta.get("replay")

    def replay_candidates(self):
        """Scored closed-loop runs (main or pilot) whose chunk log can be replayed, successes first."""
        seen, out = set(), []
        for row in reversed(self.records()):
            if row.get("kind") not in ("main", "pilot") or row.get("status") != "scored":
                continue
            run = row.get("run")
            if not run or run in seen or not (Path(run) / "requests.jsonl").is_file():
                continue
            seen.add(run)
            out.append(row)
        return sorted(out, key=lambda r: (-int(r.get("stage", 0)), -r.get("time", 0)))

    def set_replay(self, sources, reps=REPLAY_REPS):
        if not 1 <= len(sources) <= MAX_REPLAY_SOURCES:
            raise ValueError(f"재생 원본은 1~{MAX_REPLAY_SOURCES}개를 고르세요.")
        seed = random.SystemRandom().randrange(2**31)
        plan = uuid.uuid4().hex[:8]
        picked = [{"run": s["run"], "label": s["label"]} for s in sources]
        self.meta["replay"] = {
            "plan": plan,
            "created": time.time(),
            "reps": reps,
            "seed": seed,
            "sources": picked,
            "schedule": build_replay_schedule(picked, reps, seed),
        }
        save(self.folder / "experiment.json", self.meta)

    def next_replay_slot(self):
        plan = self.replay
        if not plan:
            return None
        done = self.latest("replay", plan["plan"])
        for slot in plan["schedule"]:
            row = done.get(slot["slot"])
            if not row or row.get("status") != "done":
                return slot
        return None

    def noise_runs(self):
        return [r for r in self.records() if r.get("kind") == "noise" and r.get("status") == "done"]
