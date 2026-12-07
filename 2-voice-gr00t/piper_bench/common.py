"""Paths and persisted state shared by the Jetson launcher and its workers.

Two experiment profiles share one bench: "main" (episode task instructions) and
"subtask" (operator-selected sub_task instructions). The panel works with both
through profile(name). Worker processes (workflow, runtime, TRT service) serve one
profile, chosen by PIPER_BENCH_PROFILE, and use the module-level names below.
"""

import contextlib
import fcntl
import json
import os
import re
import shutil
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
VOICE_WORKER = HERE.parent / "run_worker.sh"
VOICE_LOG = HERE.parent / "voice.log"
BENCH_ROOT = Path(os.environ.get("PIPER_BENCH_DIR", "/mnt/ssd/gr00t-piper-bench")).absolute()
SHARED_BENCH_ROOT = Path("/mnt/ssd/gr00t-piper-bench")
PIPER = Path("/mnt/ssd/piper-vla")
GROOT = Path(os.environ.get("ISAAC_GROOT_DIR", str(BENCH_ROOT / "Isaac-GR00T")))
REV = "708617f5716c63fc0a327391492ea2b91977ae90"
CAM_PROFILE = PIPER / ".runtime/lelab-state/robots/piper-so101.json"
ROBOT_PY = PIPER / "hardware/piper_setting/.venv-gr00t/bin/python"
SAMPLE = HERE / "build_sample"
GIB = 1024**3
TASKS = (
    "Put the barley tea bottle in the box",
    "Put the cola can in the box",
    "Put all the chocolate bars in the upper drawer",
    "Put all the chocolate bars in the lower drawer",
    "Put the gum bottle in the box",
    "Put the pencil case in the box",
    "Put the tape in the box",
)
DEFAULT_ACTION_HZ = 6
DEFAULT_CONTROL_HZ = 15
DEFAULT_BLEND_STEPS = 4
DEFAULT_HOME_SPEED = 10
# LeLab records demonstrations at 100% (apps/lelab/lelab/piper.py), so trials use the same.
DEFAULT_TRIAL_SPEED = 100
# Client-side command speed caps in normalized units per second. Demonstrated joint
# commands reach about 210 units/s and gripper commands about 250, so these only
# stop outliers. Slow a trial down with the action rate instead.
MAX_JOINT_SPEED = 250.0
MAX_GRIPPER_SPEED = 300.0
# Savitzky-Golay window (policy steps) applied to the arm joints of every chunk.
SMOOTH_WINDOW = 7
# Start-of-motion stall fix for async trials ("정지 구간 건너뛰기" in the panel).
# Demonstrations begin with idle frames (median 12, top 10 % over 29), so from a resting arm the
# model predicts a chunk whose first steps stay at the observed pose and whose motion sits in the
# tail. Re-planning replaced that tail with the next chunk's idle head, and the arm crept or
# wiggled in place for up to 19 s. With this on, steps that stay within these tolerances of the
# observed pose are dropped from the head of a new chunk (normalized units; gripper 0..100) and
# the next request waits until that chunk is nearly used up. Replays of the stalled 11/26 trials
# start moving in 1.1-4.6 s instead of 7.6-17.0 s; trials that started well are unchanged.
IDLE_SKIP_ARM_EPS = 1.5
IDLE_SKIP_GRIPPER_EPS = 2.0
# The skip and the delayed request apply only until the arm has moved this far from its pose at
# the start of the trial (normalized units, largest joint). Slow starts crept up to 34 units on
# 11/26; fine manipulation (first gripper close) starts 97 units or more from the start pose, and
# skipping there made the drawer tasks fail on 11/27. After the limit execution is the old logic.
IDLE_SKIP_LAUNCH_UNITS = 50.0
# Initial value of the action head's flow-matching integration on the trial server.
# "zero" starts every inference from the same point, so equal observations give equal
# chunks and consecutive chunks differ only as much as the observations do. In a replay of
# the drawer approach it cut 2-5 Hz tool motion by about 60% and lowered the error to the
# demonstrations. "random" restores a fresh noise sample per call. Restart the server after a change.
INITIAL_NOISE = "zero"
# Bump when a saved panel value must be replaced by a new default.
SETTINGS_REV = 2
SAFETY = HERE / "safety.json"
REFERENCE = HERE / "reference"
CAMERAS = (("usb_front", "외부 · external_camera"), ("d405_rgb", "손목 · wirst_camera"))
# One camera/robot connection (robot.py station) serves both profiles. Its live frames are
# rewritten several times a second, so they stay in memory.
_SHM = Path("/dev/shm")
LIVE = (_SHM if _SHM.is_dir() else BENCH_ROOT) / f"piper-bench-{os.getuid()}-station"
PREVIEW = BENCH_ROOT / "preview"
STATION_SOCKET = SHARED_BENCH_ROOT / "station.sock"
STATION_LOCK = SHARED_BENCH_ROOT / "station.lock"
PROFILE_NAMES = ("main",)


def validate_speed_percent(value):
    if type(value) is not int or not 1 <= value <= 100:
        raise ValueError("PiPER 속도는 1~100% 사이의 정수여야 합니다.")
    return value


def save(path, obj):
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    with tmp.open("x", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


class Profile:
    """One experiment: its model repository, checkpoints and SSD folders."""

    def __init__(self, name):
        if name not in ("main", "subtask"):
            raise ValueError(f"알 수 없는 실험 종류 {name}")
        self.name = name
        self.subtask = name == "subtask"
        self.title = "서브태스크" if self.subtask else "메인 작업"
        self.language_key = "sub_task" if self.subtask else "task"
        self.default_execution_profile = "baseline" if self.subtask else "optimized"
        self.root = BENCH_ROOT / "subtask" if self.subtask else BENCH_ROOT
        self.manifest = json.loads(
            (HERE / ("subtask_manifest.json" if self.subtask else "manifest.json")).read_text(encoding="utf-8")
        )
        self.repo = self.manifest["repo"]
        self.revision = self.manifest["revision"]
        self.steps = tuple(sorted(int(n.removeprefix("checkpoint-")) for n in self.manifest["files"]))

    def __repr__(self):
        return f"Profile({self.name!r})"

    def init(self):
        if self.root.is_relative_to("/mnt/ssd") and not os.path.ismount("/mnt/ssd"):
            raise RuntimeError("SSD /mnt/ssd 마운트를 확인하세요.")
        self.root.mkdir(parents=True, exist_ok=True)
        for d in ("reports", "jobs"):
            (self.root / d).mkdir(exist_ok=True)

    def active(self):
        try:
            return read(self.root / "active.json")
        except FileNotFoundError:
            return None

    def matches_model(self, job):
        return job.get("repo") == self.repo and job.get("revision") == self.revision

    def job_paths(self, job):
        ident = job["id"]
        if not re.fullmatch("[a-f0-9]{32}", ident) or type(job["step"]) is not int or job["step"] <= 0:
            raise ValueError("작업 기록이 올바르지 않습니다.")
        return self.root / "jobs" / ident, self.root / "reports" / ident

    def new_job(self, step, dataset, execution_profile=None):
        if step not in self.steps:
            raise ValueError("체크포인트 번호를 확인하세요.")
        job = {
            "id": uuid.uuid4().hex,
            "step": step,
            "dataset": str(dataset.resolve()),
            "stage": "download",
            "execution_profile": execution_profile or self.default_execution_profile,
            "repo": self.repo,
            "revision": self.revision,
        }
        payload, report = self.job_paths(job)
        payload.mkdir()
        save(payload / "owner.json", {"id": job["id"]})
        report.mkdir()
        self.persist(job)
        return job

    def persist(self, job):
        _, report = self.job_paths(job)
        save(report / "job.json", job)
        save(self.root / "active.json", job)

    def clear_job(self, job):
        path, report = self.job_paths(job)
        trash = path.with_name(path.name + ".deleting")
        if path.exists():
            if path.resolve() != path or read(path / "owner.json") != {"id": job["id"]}:
                raise RuntimeError("이 프로그램이 생성한 작업 폴더인지 확인할 수 없습니다.")
            path.rename(trash)
        if trash.exists():
            if trash.is_symlink() or trash.parent.resolve() != self.root / "jobs":
                raise RuntimeError("작업 폴더 경로가 변경되었습니다.")
            shutil.rmtree(trash)
        save(report / "job.json", dict(job, stage="closed"))
        (self.root / "active.json").unlink()


_PROFILES = {}


def profile(name):
    if name not in _PROFILES:
        _PROFILES[name] = Profile(name)
    return _PROFILES[name]


# The profile of this worker process. The panel passes it to every worker it starts.
PROFILE = profile("subtask" if os.environ.get("PIPER_BENCH_PROFILE", "main") == "subtask" else "main")
SUBTASK = PROFILE.subtask
DEFAULT_EXECUTION_PROFILE = PROFILE.default_execution_profile
LANGUAGE_KEY = PROFILE.language_key
ROOT = PROFILE.root
MANIFEST = PROFILE.manifest
HF_REPO = PROFILE.repo
HF_REV = PROFILE.revision
STEPS = PROFILE.steps
active = PROFILE.active
matches_model = PROFILE.matches_model
job_paths = PROFILE.job_paths
new_job = PROFILE.new_job
persist = PROFILE.persist
clear_job = PROFILE.clear_job


def init():
    PROFILE.init()


@contextlib.contextmanager
def locked():
    init()
    with (SHARED_BENCH_ROOT / "operation.lock").open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            raise RuntimeError("다른 작업이 진행 중입니다. 끝난 뒤 다시 시도하세요.") from e
        yield


def station_running():
    """True while robot.py station holds the cameras and the CAN connection."""
    try:
        with STATION_LOCK.open("a") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        return False
    return False


def gpu_env():
    env = os.environ.copy()
    venv = Path(env.get("GROOT_VENV", str(BENCH_ROOT / "venv")))
    if not (venv / "bin/python").is_file() and (GROOT / ".venv/bin/python").is_file():
        venv = GROOT / ".venv"
    env.update(
        VIRTUAL_ENV=str(venv),
        PATH=f"{venv}/bin:{env['PATH']}",
        PYTHONUNBUFFERED="1",
        MPLBACKEND="Agg",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONPATH=str(GROOT) + ":" + str(GROOT / "scripts/deployment"),
    )
    home = PIPER / ".runtime/lelab-cache/huggingface"
    env.setdefault("HF_HOME", str(home if home.is_dir() else BENCH_ROOT / "huggingface"))
    return env


def gpu_cmd(*args):
    env = gpu_env()
    python = Path(env["VIRTUAL_ENV"]) / "bin/python"
    if not python.is_file():
        raise RuntimeError("GR00T GPU 환경이 없습니다. 환경 탭에서 Orin 환경 설치를 실행하세요.")
    return [
        "bash",
        "-c",
        'source "$1" >/dev/null && shift && exec "$@"',
        "orin",
        str(GROOT / "scripts/activate_orin.sh"),
        str(python),
        *map(str, args),
    ]
