"""Read-only views of the running voice → GR00T → Piper system.

Nothing here opens a device, takes a lock, connects to a robot socket or writes into the
robot project. Every source reads files the existing programs already write:

  * /proc/<pid>/cmdline, environ          which programs are running (panel, station, worker, TRT)
  * <bench>/active.json + trial folders    the current trial (settings, events, done/stop, trial.json)
  * /mnt/ssd/voice-gr00t/voice.log         Korean transcripts (fallback when the voice tap is absent)
  * /dev/shm/piper-bench-<uid>-station     newest camera frames written by robot.py station
"""

import io
import json
import os
import re
import threading
import time
from pathlib import Path


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def mtime(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


# ---------------------------------------------------------------- processes

def _cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            raw = f.read()
    except OSError:
        return None
    if not raw:
        return None
    return [part.decode("utf-8", "replace") for part in raw.rstrip(b"\0").split(b"\0")]


def process_environ(pid, key):
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            for item in f.read().split(b"\0"):
                name, _, value = item.partition(b"=")
                if name.decode(errors="replace") == key:
                    return value.decode("utf-8", "replace")
    except OSError:
        pass
    return None


def scan_processes():
    """{role: {"pid", "args"}} for the panel, station, voice worker and TensorRT server."""
    found = {}
    me = os.getpid()
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == me:
            continue
        args = _cmdline(entry)
        if not args:
            continue
        if "python" not in os.path.basename(args[0]):
            continue  # skip wrappers (timeout, bash -c, nice …); the python process itself is the program
        names = [os.path.basename(a) for a in args[:4]]
        role = None
        if "app.py" in names and "--profile" in args:
            role = "panel"
        elif "robot.py" in names and "station" in args:
            role = "station"
        elif "voice_worker.py" in names or "voice_tap.py" in names:
            role = "voice"
        elif "runtime.py" in names and "serve" in args:
            role = "trt"
        elif "workflow.py" in names and "trial" in args:
            role = "workflow"          # exists for exactly as long as a panel trial runs
        if role and role not in found:
            found[role] = {"pid": int(entry), "args": args, "tapped": "voice_tap.py" in names}
    return found


# ---------------------------------------------------------------- trials

NORMAL_ABORTS = ("duration_complete", "manual_stop", "hold_stop:GUI", "quit_requested")
STALE_AFTER_S = 45.0


class TrialWatcher:
    """Follow <bench>/active.json → reports/<job>/<last_trial>/ and summarise it."""

    def __init__(self, bench_dir):
        self.bench_dir = Path(bench_dir)
        self.run = None
        self._events_off = 0
        self._events = []
        self._req_off = 0
        self._requests = 0
        self.job = None

    def set_bench(self, bench_dir):
        bench_dir = Path(bench_dir)
        if bench_dir != self.bench_dir:
            self.bench_dir = bench_dir
            self.run = None

    def _follow(self, run):
        if run != self.run:
            self.run = run
            self._events_off = self._req_off = self._requests = 0
            self._events = []

    def _read_events(self):
        path = self.run / "events.jsonl"
        try:
            with open(path, "rb") as f:
                f.seek(self._events_off)
                chunk = f.read()
        except OSError:
            return
        end = chunk.rfind(b"\n") + 1  # only complete lines
        for line in chunk[:end].splitlines():
            try:
                self._events.append(json.loads(line))
            except ValueError:
                continue
        self._events_off += end

    def _count_requests(self):
        try:
            with open(self.run / "requests.jsonl", "rb") as f:
                f.seek(self._req_off)
                chunk = f.read()
        except OSError:
            return
        self._requests += chunk.count(b"\n")
        self._req_off += len(chunk)

    def poll(self, now=None):
        """Return a dict describing the current/last trial, or None."""
        now = time.time() if now is None else now
        job = read_json(self.bench_dir / "active.json")
        self.job = job
        if not job or not job.get("last_trial") or not re.fullmatch(r"[0-9a-f]{32}", str(job.get("id", ""))):
            self._follow(None)
            return None
        run = self.bench_dir / "reports" / job["id"] / job["last_trial"]
        if not run.is_dir():
            self._follow(None)
            return None
        self._follow(run)
        settings = read_json(run / "settings.json") or {}
        self._read_events()
        self._count_requests()
        trial = read_json(run / "trial.json")
        names = [e.get("event") for e in self._events]
        info = {
            "id": run.name,
            "task": settings.get("task"),
            "started": settings.get("timestamp") or mtime(run),
            "checkpoint": settings.get("label"),
            "mode": settings.get("mode"),
            "seconds_limit": settings.get("seconds"),
            "requests": self._requests,
            "operator_done": (run / "done").exists(),
            "stop_requested": (run / "stop").exists(),
            "events": names[-6:],
            "ended": trial is not None,
            "end_time": None,
            "end_reason": None,
            "abort_reason": None,
            "success": None,
            "control_s": None,
            "outcome": None,
            "phase": None,
            "stale": False,
        }
        if trial is not None:
            info.update(
                end_time=mtime(run / "trial.json"),
                end_reason=trial.get("end_reason"),
                abort_reason=trial.get("abort_reason"),
                success=trial.get("success"),
                control_s=trial.get("control_duration_s"),
                emergency=bool(trial.get("emergency_stop")),
            )
            info["outcome"], info["phase"] = self._outcome(info)
            result = read_json(self.bench_dir / "reports" / job["id"] / "result.json")
            if result and result.get("trial") == run.name and result.get("outcome") in ("success", "failure"):
                info["success"] = result["outcome"] == "success"
        else:
            info["phase"] = self._phase(names, info)
            newest = max(filter(None, (mtime(p) for p in run.iterdir())), default=info["started"] or now)
            if info["phase"] != "preparing" and now - newest > STALE_AFTER_S:
                info["stale"] = True
            info["last_write"] = newest
        return info

    @staticmethod
    def _phase(names, info):
        last = names[-1] if names else None
        if last == "return_home_started":
            return "returning"
        if last == "hold_stop_sent":
            return "stopping"
        if info["operator_done"]:
            return "done_signal"
        if info["stop_requested"]:
            return "stopping"
        if "zero_pose_reached" in names:
            return "control"
        if "zero_pose_started" in names or "standby_confirmed" in names:
            return "start_pose"
        return "preparing"

    @staticmethod
    def _outcome(info):
        """(outcome, phase) of an ended trial. outcome ∈ completed / stopped / error."""
        end, abort = info["end_reason"], info["abort_reason"]
        if info.get("emergency"):
            return "stopped", "emergency_stop"
        if end == "task_done":
            return "completed", "operator_done"
        if (end or "").startswith("hold_stop") or abort == "hold_stop:GUI":
            return "stopped", "operator_stop"
        if abort == "duration_complete":
            return "completed", "time_limit"
        if abort in NORMAL_ABORTS:
            return "stopped", "operator_stop"
        return "error", "error"


def recent_trials(bench_dir, limit=4):
    """The newest few ended trials of the active job, for the command history."""
    job = read_json(Path(bench_dir) / "active.json")
    if not job or not re.fullmatch(r"[0-9a-f]{32}", str(job.get("id", ""))):
        return []
    report = Path(bench_dir) / "reports" / job["id"]
    try:
        runs = sorted((p for p in report.iterdir() if p.name.startswith("trial-")), key=mtime, reverse=True)
    except OSError:
        return []
    out = []
    for run in runs[: limit * 3]:
        settings = read_json(run / "settings.json")
        trial = read_json(run / "trial.json")
        if not settings or not trial:
            continue
        outcome, _ = TrialWatcher._outcome({
            "end_reason": trial.get("end_reason"), "abort_reason": trial.get("abort_reason"),
            "emergency": bool(trial.get("emergency_stop"))})
        out.append({"trial": run.name, "t": settings.get("timestamp"), "ko": None,
                    "en": settings.get("task"), "status": outcome})
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- voice.log

_MATCH = re.compile(r"^\[match\] KO: (?P<ko>.*) \(ASR (?P<asr>[\d.]+)s, match (?P<match>[\d.]+)s\)"
                    r"(?: -> rejected: (?P<reason>.*))?\s*$")


class VoiceLogTail:
    """New lines of voice.log, parsed. Starts at the end of the file (history is not live)."""

    def __init__(self, path):
        self.path = Path(path)
        self._off = None
        self._ino = None

    def poll(self):
        try:
            st = os.stat(self.path)
        except OSError:
            return []
        if self._off is None or st.st_ino != self._ino or st.st_size < self._off:
            first = self._off is None
            self._ino, self._off = st.st_ino, (st.st_size if first else 0)
        if st.st_size == self._off:
            return []
        try:
            with open(self.path, "rb") as f:
                f.seek(self._off)
                chunk = f.read(1 << 20)
        except OSError:
            return []
        end = chunk.rfind(b"\n") + 1
        self._off += end
        out = []
        for raw in chunk[:end].decode("utf-8", "replace").splitlines():
            # tqdm progress bars use carriage returns; keep the last segment.
            line = raw.split("\r")[-1].strip()
            m = _MATCH.match(line)
            if m:
                out.append({"kind": "match", "ko": m["ko"], "asr_s": float(m["asr"]),
                            "match_s": float(m["match"]), "rejected": m["reason"]})
            elif line.startswith("[asr] No speech recognised"):
                out.append({"kind": "nospeech"})
            elif line.startswith("[load] ready"):
                out.append({"kind": "ready"})
        return out


# ---------------------------------------------------------------- cameras

def crop_box(width, height, size=256, crop=0.95):
    """Region of robot.py's preview frame that holds real image (not letterbox padding).

    robot.py preview_rgb(): pad to a square, resize to 256, centre-crop 95 %, resize to 256.
    """
    side = max(width, height)
    top, left = (side - height) // 2, (side - width) // 2
    inner = int(size * crop)
    start = (size - inner) // 2

    def project(v):
        return min(size, max(0.0, (v * size / side - start) * size / inner))

    return (round(project(left)), round(project(top)), round(project(left + width)), round(project(top + height)))


class FrameCache:
    """Newest JPEG of one live camera PNG, re-encoded once per new frame for all viewers."""

    def __init__(self, path, box=None, quality=88):
        self.path = Path(path)
        self.box = box
        self.quality = quality
        self._lock = threading.Lock()
        self._mtime_ns = None
        self._jpeg = None
        self.seq = 0
        self.writes = 0          # distinct frame writes seen by observe() (for the fps figure)
        self._seen_ns = None

    def observe(self):
        """Cheap stat-only check, called often, to count frames even without viewers."""
        try:
            ns = os.stat(self.path).st_mtime_ns
        except OSError:
            return
        if ns != self._seen_ns:
            self._seen_ns = ns
            self.writes += 1

    def get(self):
        """(seq, jpeg bytes or None, frame mtime or None)."""
        try:
            st = os.stat(self.path)
        except OSError:
            return self.seq, None, None
        with self._lock:
            if st.st_mtime_ns != self._mtime_ns:
                try:
                    from PIL import Image
                    with open(self.path, "rb") as f:
                        data = f.read()
                    image = Image.open(io.BytesIO(data))
                    image.load()
                    if self.box:
                        image = image.crop(self.box)
                    out = io.BytesIO()
                    image.convert("RGB").save(out, "JPEG", quality=self.quality)
                    self._jpeg = out.getvalue()
                    self._mtime_ns = st.st_mtime_ns
                    self.seq += 1
                except Exception:
                    # Half-written or vanished file: keep the previous frame.
                    pass
            return self.seq, self._jpeg, (self._mtime_ns / 1e9 if self._mtime_ns else None)

    def age(self, now=None):
        t = mtime(self.path)
        return None if t is None else max(0.0, (time.time() if now is None else now) - t)
