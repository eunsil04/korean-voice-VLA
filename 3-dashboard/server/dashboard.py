#!/usr/bin/env python3
"""ArmStrong exhibition dashboard: a read-only web monitor of the voice → GR00T → Piper system.

Runs on the Jetson next to the existing programs and serves one page that a laptop browser
shows full screen. It never sends anything to the robot, the panel, the voice worker or the
TensorRT server; see sources.py for exactly what it reads.

    python3 dashboard.py [--config ../config.json] [--host 0.0.0.0] [--port 8765]
"""

import argparse
import collections
import json
import mimetypes
import os
import signal
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import sources  # noqa: E402
from teleop import TeleopMonitor  # noqa: E402
from tasks import describe  # noqa: E402

ROOT = HERE.parent
WEB = ROOT / "web"
DEFAULTS = {
    "host": "0.0.0.0",
    "port": 8765,
    "tap_port": 47811,
    "bench_dir": "/mnt/ssd/gr00t-piper-bench-2026-11-26",
    "voice_log": "/mnt/ssd/voice-gr00t/voice.log",
    "live_dir": f"/dev/shm/piper-bench-{os.getuid()}-station",
    "camera_profile": "/mnt/ssd/piper-vla/.runtime/lelab-state/robots/piper-so101.json",
    "cameras": {
        "fpv": {"file": "d405_rgb.png", "profile_name": "wirst_camera"},
        "tpv": {"file": "usb_front.png", "profile_name": "external_camera"},
    },
    "retry_msg": "다시 한 번 말씀해주세요",
    "lelab_url": "http://127.0.0.1:8000",
}

STAGES = ("mic", "asr", "match", "vla")
TAP_ALIVE_S = 3.0
AWAIT_TRIAL_S = 12.0
PAIR_WINDOW_S = 20.0
RESULT_HOLD_S = 600.0


def log(*args):
    print(time.strftime("[%H:%M:%S]"), *args, file=sys.stderr, flush=True)


# ====================================================================== voice state

class VoiceState:
    """What the voice side is doing, built from tap datagrams (or voice.log as a fallback)."""

    def __init__(self, retry_msg):
        self.retry_msg = retry_msg
        self.phase = "idle"          # idle | listening | processing | error
        self.phase_t = 0.0
        self.ready = False
        self.tap_pid = None
        self.tap_seen = 0.0
        self.level = 0.0
        self.level_rec = False
        self.level_t = 0.0
        self.level_seq = 0
        self.history = collections.deque(maxlen=8)
        self._clear(None, 0.0)

    def _clear(self, kind, now):
        self.input = kind            # voice | text | file | panel | log
        self.ko = None
        self.en = None
        self.p = None
        self.asr_s = None
        self.match_s = None
        self.message = None
        self.error = None
        self.cmd_t = now if kind else None
        self.result_t = None
        self.awaiting = False
        self.stages = {s: {"state": "idle", "detail": ""} for s in STAGES}

    def _stage(self, name, state, detail=""):
        self.stages[name] = {"state": state, "detail": detail}

    def _active_stage(self):
        for name in STAGES:
            if self.stages[name]["state"] == "active":
                return name
        return None

    def _set_phase(self, phase, now):
        self.phase, self.phase_t = phase, now

    # -------------------------------------------------- tap datagrams

    def on_tap(self, pkt, now):
        """Apply one datagram. Returns 'state', 'level' or None (what changed)."""
        kind = pkt.get("k")
        pid = pkt.get("pid")
        if pid != self.tap_pid:
            self.tap_pid = pid
            self.ready = False
            self._set_phase("idle", now)
        self.tap_seen = now
        if kind == "lvl":
            try:
                self.level = max(0.0, float(pkt.get("rms", 0.0)))
            except (TypeError, ValueError):
                return None
            self.level_rec = bool(pkt.get("rec"))
            self.level_t = now
            self.level_seq += 1
            return "level"
        if kind == "hb":
            changed = self.ready != bool(pkt.get("ready"))
            self.ready = bool(pkt.get("ready"))
            # Catch up when the dashboard started in the middle of something.
            if pkt.get("rec") and self.phase != "listening":
                self._set_phase("listening", now)
                changed = True
            elif pkt.get("busy") and self.phase not in ("processing",):
                self._set_phase("processing", now)
                changed = True
            elif (not pkt.get("rec") and not pkt.get("busy") and self.phase in ("listening", "processing")
                  and now - self.phase_t > 3.0):
                self._set_phase("idle", now)
                changed = True
            return "state" if changed else None
        if kind == "op":
            self._on_op(pkt.get("op"), now)
            return "state"
        if kind == "asr":
            ko = pkt.get("ko") or ""
            self.asr_s = pkt.get("asr_s")
            if ko:
                self.ko = ko
                self._stage("asr", "done", _secs(self.asr_s))
                self._stage("match", "active", "명령 선택 중")
            return "state"
        if kind == "ev":
            self._on_event(pkt, now)
            return "state"
        return None

    def _on_op(self, op, now):
        if op == "start":
            self._clear("voice", now)
            self._set_phase("listening", now)
            self._stage("mic", "active", "마이크 여는 중")
        elif op == "stop":
            started = self.cmd_t
            self._set_phase("processing", now)
            self._stage("mic", "done", f"{now - started:.1f}초 녹음" if started else "")
            self._stage("asr", "active", "받아쓰는 중")
        elif op == "cancel":
            self._clear(None, now)
            self._set_phase("idle", now)
            self.message = "녹음 취소"
        elif op == "text":
            self._clear("text", now)
            self._set_phase("processing", now)
            self._stage("mic", "skipped", "직접 입력")
            self._stage("asr", "skipped", "직접 입력")
            self._stage("match", "active", "명령 선택 중")
        elif op == "file":
            self._clear("file", now)
            self._set_phase("processing", now)
            self._stage("mic", "skipped", "음성 파일")
            self._stage("asr", "active", "받아쓰는 중")

    def _on_event(self, pkt, now):
        event = pkt.get("event")
        if event == "ready":
            self.ready = True
            if self.phase != "listening":
                self._set_phase("idle", now)
        elif event == "recording":
            self._set_phase("listening", now)
            self._stage("mic", "active", "듣는 중")
        elif event == "result":
            self.ko = pkt.get("ko") or self.ko
            self.en = pkt.get("command")
            self.p = pkt.get("p")
            self.asr_s = pkt.get("asr_s", self.asr_s)
            self.match_s = pkt.get("match_s")
            if self.stages["asr"]["state"] != "skipped":
                self._stage("asr", "done", _secs(self.asr_s))
            pct = f"{self.p:.0%} · " if isinstance(self.p, (int, float)) else ""
            self._stage("match", "done", pct + _secs(self.match_s))
            self._expect_trial(now)
            self._set_phase("idle", now)
            self.history.append({"t": now, "ko": self.ko, "en": self.en, "status": "matched", "trial": None})
        elif event == "empty":
            reason = str(pkt.get("reason") or "")
            self._set_phase("idle", now)
            self.message = reason
            if reason.startswith("No speech"):
                self._stage("asr", "error", "음성이 인식되지 않음")
            elif reason.startswith("Recording shorter"):
                self._stage("mic", "error", "녹음이 너무 짧음")
            elif reason == self.retry_msg:
                if self.stages["asr"]["state"] == "active":
                    self._stage("asr", "done", _secs(self.asr_s))
                self._stage("match", "error", "등록된 명령이 아님")
                self.history.append({"t": now, "ko": self.ko, "en": None, "status": "rejected", "trial": None})
            else:
                self._stage(self._active_stage() or "match", "error", reason[:40])
        elif event == "error":
            message = str(pkt.get("message") or "오류")
            self.error = message
            self._set_phase("error", now)
            self._stage(self._active_stage() or "mic", "error", message[:40])

    def _expect_trial(self, now):
        self.result_t = now
        self.awaiting = True
        self._stage("vla", "active", "시험 시작 대기")

    # -------------------------------------------------- voice.log fallback

    def on_log(self, item, now):
        if item["kind"] == "ready":
            self.ready = True
            return
        if item["kind"] == "nospeech":
            self._clear("log", now)
            self._stage("asr", "error", "음성이 인식되지 않음")
            return
        self._clear("log", now)
        self.ko = item["ko"]
        self.asr_s, self.match_s = item["asr_s"], item["match_s"]
        if item["asr_s"] > 0:
            self._stage("asr", "done", _secs(item["asr_s"]))
        else:
            self._stage("mic", "skipped", "직접 입력")
            self._stage("asr", "skipped", "직접 입력")
        if item["rejected"]:
            self._stage("match", "error", "등록된 명령이 아님")
            self.message = self.retry_msg
            self.history.append({"t": now, "ko": self.ko, "en": None, "status": "rejected", "trial": None})
        else:
            self._stage("match", "done", _secs(item["match_s"]))
            self._expect_trial(now)
            self.history.append({"t": now, "ko": self.ko, "en": None, "status": "matched", "trial": None})

    # -------------------------------------------------- trials

    def on_trial_started(self, trial, now):
        task = trial.get("task")
        started = trial.get("started") or now
        paired = (self.awaiting and self.result_t is not None and abs(started - self.result_t) <= PAIR_WINDOW_S
                  and (self.en is None or self.en == task))
        if paired:
            self.en = task
            self.awaiting = False
            self._stage("vla", "done", "GR00T 입력 완료")
            for item in reversed(self.history):
                if item["status"] == "matched" and item["trial"] is None:
                    item.update(en=task, trial=trial["id"], status="running")
                    break
        else:
            self._clear("panel", now)
            self.en = task
            for name in ("mic", "asr", "match"):
                self._stage(name, "skipped", "패널에서 시작")
            self._stage("vla", "done", "GR00T 입력 완료")
            self.history.append({"t": started, "ko": None, "en": task, "status": "running", "trial": trial["id"]})

    def on_trial_ended(self, trial):
        for item in self.history:
            if item["trial"] == trial["id"]:
                item["status"] = trial.get("outcome") or "completed"

    def tick(self, now, voice_proc):
        if self.awaiting and self.result_t and now - self.result_t > AWAIT_TRIAL_S:
            self.awaiting = False
            self._stage("vla", "error", "시험이 시작되지 않음")
            for item in reversed(self.history):
                if item["status"] == "matched" and item["trial"] is None:
                    item["status"] = "not_started"
                    break
        if voice_proc is None and (self.ready or self.phase != "idle"):
            self.ready = False
            self._set_phase("idle", now)

    def tap_alive(self, now):
        return self.tap_pid is not None and now - self.tap_seen < TAP_ALIVE_S

    def mic_status(self, now, voice_proc):
        if voice_proc is None:
            return "off"
        if self.tap_alive(now):
            if not self.ready:
                return "loading"
            return {"listening": "listening", "processing": "processing", "error": "error"}.get(self.phase, "idle")
        if voice_proc.get("tapped"):
            return "tap_silent"
        return "unlinked"


def _summary(instruction):
    """Short Korean label of an instruction ("초콜릿 → 아래 서랍"), derived from the real text."""
    info = describe(instruction)
    if not info or not info.get("parsed") or not info["object"].get("ko") or not info["destination"].get("ko"):
        return None
    return f"{info['object']['ko']} → {info['destination']['ko']}"


def _secs(value):
    return f"{value:.2f}초" if isinstance(value, (int, float)) and value > 0 else ""


# ====================================================================== hub

class Hub:
    def __init__(self, config):
        self.config = config
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.stop = threading.Event()
        self.version = 0
        self.snapshot = {}
        self._snapshot_key = None
        self.started = time.time()
        self.voice = VoiceState(config["retry_msg"])
        self.bench_dir = Path(config["bench_dir"])
        self.trials = sources.TrialWatcher(self.bench_dir)
        self.voice_log = sources.VoiceLogTail(config["voice_log"])
        self.procs = {}
        self._procs_t = 0.0
        self.trial = None
        self._trial_id = None
        self._trial_ended = False
        self._history_seeded = False
        self.trt = "off"
        self.cameras = {}
        live = Path(config["live_dir"])
        profile = sources.read_json(config["camera_profile"]) or {}
        dims = {c.get("name"): (c.get("width"), c.get("height")) for c in profile.get("cameras", [])}
        for key, cam in config["cameras"].items():
            w, h = dims.get(cam.get("profile_name"), (640, 480))
            box = sources.crop_box(int(w or 640), int(h or 480))
            self.cameras[key] = {"cache": sources.FrameCache(live / cam["file"], box), "fps": collections.deque()}
        self.udp = None
        self.history_file = ROOT / "run" / "history.json"
        self._history_key = None
        for item in (sources.read_json(self.history_file) or [])[-8:]:
            if isinstance(item, dict):
                self.voice.history.append(item)
        self.teleop = TeleopMonitor(config.get("lelab_url", DEFAULTS["lelab_url"]), profile.get("leader_port"),
                                    profile.get("follower_port"), ROOT / "run" / "teleop_history.json",
                                    self._teleop_changed, profile=profile,
                                    lelab_log=str(ROOT / "run" / "lelab.log"))
        if config.get("lelab_ws_url"):
            self.teleop._ws_url = config["lelab_ws_url"]

    VOICE_SOCK = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "armstrong-voice.sock"

    def voice_command(self, command):
        """Press the Piper panel's own 말하기 / 말하기 끝 (install_panel_remote.sh). Returns (ok, message)."""
        if "panel" not in self.procs:
            return False, "Piper 패널이 꺼져 있습니다"
        if not self.VOICE_SOCK.exists():
            return False, "패널을 다시 켜야 마이크 버튼이 동작합니다"
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(2)
                s.connect(str(self.VOICE_SOCK))
                s.sendall(command.encode())
                reply = s.recv(16).decode(errors="replace").strip()
        except OSError as exc:
            return False, f"패널에 연결할 수 없습니다 · {exc}"
        if reply == "unknown":
            return False, "패널을 다시 켜야 이 기능이 동작합니다"
        return reply == "ok", reply

    def emergency_stop(self):
        """Esc on the dashboard = stop everything, as fast as the system allows.

        1. Touch <trial>/stop directly: robot.py watch_trial() polls that file every 25 ms and sends
           the hold stop. It is the file the workflow itself creates when the panel's Esc is pressed,
           so this works even if the panel is busy or an older version.
        2. Send the panel its own Esc ("estop") so its screen/state follow, and a queued trial is dropped.
        3. Stop LeLab teleoperation if it is running.
        """
        done = []
        run = self.trials.run
        trial = self.trial
        # Only a trial that can really be running: station up (it executes trials) and not a stale record
        # left by a reboot/crash.
        live = "station" in self.procs and trial and not trial["ended"] and not trial.get("stale")
        if run is not None and live and run.is_dir():
            try:
                (run / "stop").touch()
                done.append("작업 정지")
            except OSError as exc:
                log(f"estop: could not touch {run / 'stop'}: {exc}")
        if "panel" in self.procs and self.VOICE_SOCK.exists():
            ok, _ = self.voice_command("estop")
            if ok and "작업 정지" not in done:
                done.append("패널 정지")
        if self.teleop.active:
            ok, _ = self.teleop.request_stop()
            if ok:
                done.append("리더암 조작 종료")
        log(f"EMERGENCY STOP: {done or 'nothing running'}")
        return bool(done), " · ".join(done) or "멈출 작업이 없습니다"

    def teleop_start(self):
        with self.lock:
            # A demo trial runs only while its panel workflow process exists (dead records do not count).
            busy = self.trial is not None and not self.trial["ended"] and "workflow" in self.procs
        return self.teleop.request_start(refuse="데모 작업이 실행 중입니다 · 끝난 뒤 눌러 주세요" if busy else None)

    def _teleop_changed(self, level_only=False):
        with self.cond:
            if level_only:
                self.cond.notify_all()
            else:
                self._rebuild()

    # -------------------------------------------------- loops

    def start(self):
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.udp.bind(("127.0.0.1", int(self.config["tap_port"])))
        self.udp.settimeout(0.5)
        threading.Thread(target=self._udp_loop, daemon=True, name="tap-udp").start()
        threading.Thread(target=self._poll_loop, daemon=True, name="poll").start()
        threading.Thread(target=self._frame_counter, daemon=True, name="frames").start()
        self.teleop.start()

    def _frame_counter(self):
        while not self.stop.wait(0.02):
            for cam in self.cameras.values():
                cam["cache"].observe()

    def close(self):
        self.stop.set()
        self.teleop.close()
        with self.cond:
            self.cond.notify_all()
        if self.udp is not None:
            try:
                self.udp.close()
            except OSError:
                pass

    def _udp_loop(self):
        while not self.stop.is_set():
            try:
                data, _ = self.udp.recvfrom(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                pkt = json.loads(data.decode("utf-8"))
            except ValueError:
                continue
            if not isinstance(pkt, dict):
                continue
            with self.cond:
                changed = self.voice.on_tap(pkt, time.time())
                if changed == "state":
                    self._rebuild()
                elif changed == "level":
                    self.cond.notify_all()

    def _poll_loop(self):
        while not self.stop.is_set():
            try:
                self.poll()
            except Exception as exc:  # keep monitoring whatever happens
                log(f"poll error: {type(exc).__name__}: {exc}")
            self.stop.wait(0.25)

    def poll(self):
        now = time.time()
        if now - self._procs_t >= 1.0:
            procs = sources.scan_processes()
            self._procs_t = now
            bench = None
            if "panel" in procs:
                bench = sources.process_environ(procs["panel"]["pid"], "PIPER_BENCH_DIR")
            with self.lock:
                self.procs = procs
                if bench and Path(bench) != self.bench_dir:
                    log(f"bench dir from running panel: {bench}")
                    self.bench_dir = Path(bench)
                    self.trials.set_bench(bench)
                self.trt = self._trt_status(procs)
        trial = self.trials.poll(now)
        log_items = self.voice_log.poll()
        with self.cond:
            if not self._history_seeded:
                known = {h.get("trial") for h in self.voice.history if h.get("trial")}
                newest = max((h.get("t") or 0 for h in self.voice.history), default=0)
                for item in reversed(sources.recent_trials(self.bench_dir, 3)):
                    if item["trial"] not in known and (item.get("t") or 0) > newest:
                        self.voice.history.append(item)
                self._history_seeded = True
            if not self.voice.tap_alive(now):
                for item in log_items:
                    self.voice.on_log(item, now)
            self._track_trial(trial, now)
            self._settle_history(now)
            self.voice.tick(now, self.procs.get("voice"))
            self._rebuild()

    def _track_trial(self, trial, now):
        self.trial = trial
        if trial is None:
            self._trial_id = None
            return
        if trial["id"] != self._trial_id:
            first = self._trial_id is None and now - self.started < 2.0
            self._trial_id = trial["id"]
            self._trial_ended = trial["ended"]
            # A trial already running (or finished) when the dashboard started is shown, but
            # not treated as the reply to a voice command.
            if not first:
                self.voice.on_trial_started(trial, now)
            if trial["ended"] and not first:
                self.voice.on_trial_ended(trial)
        elif trial["ended"] and not self._trial_ended:
            self._trial_ended = True
            self.voice.on_trial_ended(trial)

    def _trt_status(self, procs):
        job = sources.read_json(self.bench_dir / "active.json")
        if not job or "id" not in job:
            return "off"
        endpoint = sources.read_json(self.bench_dir / "jobs" / str(job["id"]) / "server-endpoint.json")
        proc = procs.get("trt")
        alive = proc is not None and any(str(job["id"]) in a for a in proc["args"])
        if endpoint and isinstance(endpoint.get("port"), int) and alive:
            return "ready"
        if endpoint and alive:
            return "starting"
        if endpoint and not alive:
            return "starting" if "port" not in endpoint else "failed"
        return "off"

    # -------------------------------------------------- snapshot

    def _camera_state(self, key, now, station):
        cam = self.cameras[key]
        cache = cam["cache"]
        seq = cache.writes
        fps = cam["fps"]
        fps.append((now, seq))
        while fps and now - fps[0][0] > 3.0:
            fps.popleft()
        rate = None
        if len(fps) >= 2 and fps[-1][0] > fps[0][0]:
            rate = (fps[-1][1] - fps[0][1]) / (fps[-1][0] - fps[0][0])
        age = cache.age(now)
        if age is None:
            status = "missing" if station else "offline"
        elif age < 1.5:
            status = "live"
        elif age < 5.0:
            status = "delayed"
        else:
            status = "lost" if station else "offline"
        return {"status": status, "age": None if age is None else round(age, 2),
                "fps": None if rate is None else round(rate, 1)}

    def _rebuild(self):
        now = time.time()
        procs = self.procs
        voice = self.voice
        voice_proc = procs.get("voice")
        station = "station" in procs
        mic = voice.mic_status(now, voice_proc)
        trial = self.trial
        # A trial record that never got its trial.json (reboot/crash mid-trial) while no station is
        # running cannot be executing: show it as the last task, not as a live error.
        station_started = None
        if station:
            try:
                station_started = os.stat(f"/proc/{procs['station']['pid']}").st_mtime
            except OSError:
                pass
        dead = not station or (station_started is not None and (trial or {}).get("started", now) < station_started)
        # No panel workflow process = no trial can be running, whatever the record says.
        if trial and not trial["ended"] and "workflow" not in procs and now - (trial.get("started") or now) > 10:
            dead, trial = True, dict(trial, stale=True)
        if trial and not trial["ended"] and trial["stale"] and dead and not trial.get("events"):
            trial = None            # never got past setup: the robot did nothing, show Idle
        if trial and not trial["ended"] and trial["stale"] and dead:
            trial = dict(trial, ended=True, outcome="stopped", phase="operator_stop",
                         end_time=trial.get("last_write") or trial.get("started"))

        if trial and not trial["ended"]:
            if trial["stale"]:
                robot_state = "error"
            elif trial["phase"] == "preparing":
                robot_state = "processing"
            else:
                robot_state = "executing"
        elif mic == "listening":
            robot_state = "listening"
        elif mic == "processing" or voice.awaiting:
            robot_state = "processing"
        elif mic == "error":
            robot_state = "error"
        elif (trial and trial["ended"] and trial.get("end_time") and now - trial["end_time"] < RESULT_HOLD_S
              and (voice.cmd_t is None or trial["end_time"] >= voice.cmd_t)):
            robot_state = trial["outcome"] or "completed"
        else:
            robot_state = "idle"

        current = bool(trial) and (not trial["ended"] or robot_state in ("completed", "stopped", "error"))
        if current:
            instruction, task_source = trial["task"], "trial"
        elif voice.en and robot_state == "processing":
            instruction, task_source = voice.en, "voice"
        elif trial:
            instruction, task_source = trial["task"], "recent"
        else:
            instruction, task_source = None, None

        job = self.trials.job or {}
        voice_status = "off" if voice_proc is None else ("ready" if voice.ready else
                                                         ("loading" if voice.tap_alive(now) else "running"))
        ready = bool(procs.get("panel")) and station and self.trt == "ready" and voice_status in ("ready", "running")
        missing = [name for name, ok in (
            ("Piper 패널", bool(procs.get("panel"))), ("카메라·로봇 연결", station),
            ("GR00T 서버", self.trt == "ready"), ("음성 인식", voice_status in ("ready", "running"))) if not ok]

        snap = {
            "system": {
                "ready": ready,
                "missing": missing,
                "panel": bool(procs.get("panel")),
                "station": station,
                "voice": voice_status,
                "trt": self.trt,
                "checkpoint": f"checkpoint-{job['step']}" if job.get("step") else None,
                "voice_button": "panel" in procs and self.VOICE_SOCK.exists(),
                "tap": "live" if voice.tap_alive(now) else ("silent" if voice_proc and voice_proc.get("tapped") else
                                                           ("absent" if voice_proc else "idle")),
            },
            "cameras": {key: self._camera_state(key, now, station) for key in self.cameras},
            "voice": {
                "mic": mic,
                "input": voice.input,
                "ko": voice.ko,
                "en": voice.en,
                "p": voice.p,
                "stages": voice.stages,
                "message": voice.message,
                "error": voice.error,
                "cmd_t": voice.cmd_t,
            },
            "robot": {
                "state": robot_state,
                "instruction": instruction,
                "task_source": task_source,
                "info": describe(instruction),
                "trial": None if not trial else {
                    k: trial.get(k) for k in ("id", "started", "ended", "end_time", "phase", "outcome",
                                              "end_reason", "abort_reason", "success", "operator_done",
                                              "requests", "control_s", "stale", "seconds_limit")
                },
            },
            "history": [dict(h, summary=_summary(h.get("en"))) for h in reversed(voice.history)][:4],
            "teleop": self.teleop.snapshot(),
        }
        self._save_history()
        key = json.dumps(snap, sort_keys=True, ensure_ascii=False, default=str)
        snap["server_time"] = now
        self.snapshot = snap
        if key != self._snapshot_key:
            self._snapshot_key = key
            self.version += 1
            self.cond.notify_all()

    def _settle_history(self, now):
        """Close history items still shown as "running" whose trial is not running any more:
        a later trial has started, or the record is dead (no trial.json, nothing written for a while).
        Uses the trial's own files only: trial.json → its outcome; no events at all → 미시작; else 오류."""
        if now - getattr(self, "_settle_t", 0) < 2.0:
            return
        self._settle_t = now
        job = (self.trials.job or {}).get("id")
        if not job:
            return
        running = "workflow" in self.procs
        current = self.trial["id"] if self.trial and not self.trial["ended"] and running else None
        for item in self.voice.history:
            if item.get("status") != "running" or not item.get("trial") or item["trial"] == current:
                continue
            run = self.bench_dir / "reports" / str(job) / item["trial"]
            if not run.is_dir():
                continue
            trial_json = sources.read_json(run / "trial.json")
            if trial_json is not None:
                outcome, _ = sources.TrialWatcher._outcome({
                    "end_reason": trial_json.get("end_reason"), "abort_reason": trial_json.get("abort_reason"),
                    "emergency": bool(trial_json.get("emergency_stop"))})
                item["status"] = outcome
            else:
                newest = max(filter(None, (sources.mtime(f) for f in run.iterdir())), default=0)
                if running and now - newest < sources.STALE_AFTER_S:
                    continue            # a trial is running; give this one time
                item["status"] = "error" if (run / "events.jsonl").exists() else "not_started"

    def _save_history(self):
        """Keep the recent commands (with the Korean the dashboard heard) across restarts."""
        items = list(self.voice.history)
        key = json.dumps(items, ensure_ascii=False, default=str)
        if key == self._history_key:
            return
        self._history_key = key
        try:
            self.history_file.parent.mkdir(exist_ok=True)
            tmp = self.history_file.with_suffix(".tmp")
            tmp.write_text(key, encoding="utf-8")
            tmp.replace(self.history_file)
        except OSError as exc:
            log(f"history save failed: {exc}")

    def level(self):
        v = self.voice
        fresh = time.time() - v.level_t < 0.5
        tl = self.teleop.level()
        return {"rms": v.level if fresh else 0.0, "rec": v.level_rec and fresh,
                "motion": tl["motion"], "joints": tl["joints"], "seq": v.level_seq + tl["seq"]}


# ====================================================================== HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "ArmStrongDashboard/1.0"
    protocol_version = "HTTP/1.1"
    hub: Hub = None

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/state":
                with self.hub.lock:
                    body = json.dumps(self.hub.snapshot, ensure_ascii=False, default=str).encode()
                self._send(200, body, "application/json; charset=utf-8")
            elif path == "/api/events":
                self._events()
            elif path.startswith("/stream/") and path[8:] in self.hub.cameras:
                self._stream(path[8:])
            elif path.startswith("/frame/") and path[7:].removesuffix(".jpg") in self.hub.cameras:
                _, jpeg, _ = self.hub.cameras[path[7:].removesuffix(".jpg")]["cache"].get()
                if jpeg is None:
                    self._send(404, b"no frame", "text/plain")
                else:
                    self._send(200, jpeg, "image/jpeg")
            elif path == "/healthz":
                self._send(200, b"ok", "text/plain")
            else:
                self._static(path)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/api/teleop/start", "/api/teleop/stop", "/api/voice/start", "/api/voice/stop",
                        "/api/voice/done", "/api/estop"):
            self._send(404, b"not found", "text/plain")
            return
        # Only this dashboard page may press the button (blocks cross-site requests).
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            self._send(403, b"forbidden", "text/plain")
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(min(length, 4096))
        action = path.rsplit("/", 1)[1]
        if path == "/api/estop":
            ok, message = self.hub.emergency_stop()
        elif path.startswith("/api/voice/"):
            ok, message = self.hub.voice_command(action)
        else:
            ok, message = self.hub.teleop_start() if action == "start" else self.hub.teleop.request_stop()
        log(f"{path} from {self.client_address[0]}: {ok} {message}")
        body = json.dumps({"ok": ok, "message": message}, ensure_ascii=False).encode()
        self._send(200 if ok else 409, body, "application/json; charset=utf-8")

    def _static(self, path):
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        target = (WEB / rel).resolve()
        if not target.is_relative_to(WEB.resolve()) or not target.is_file():
            self._send(404, b"not found", "text/plain")
            return
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript",):
            ctype += "; charset=utf-8"
        self._send(200, target.read_bytes(), ctype)

    def _events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        hub = self.hub
        seen_version = -1
        seen_level = -1
        last_level_t = 0.0
        last_beat = time.monotonic()
        self.wfile.write(b"retry: 1000\n\n")
        while not hub.stop.is_set():
            with hub.cond:
                hub.cond.wait(timeout=0.05)
                state = hub.snapshot if hub.version != seen_version else None
                version = hub.version
                level = hub.level()
            out = b""
            if state is not None:
                seen_version = version
                out += b"event: state\ndata: " + json.dumps(state, ensure_ascii=False, default=str).encode() + b"\n\n"
            mono = time.monotonic()
            if level["seq"] != seen_level and mono - last_level_t >= 0.05:
                seen_level, last_level_t = level["seq"], mono
                out += b"event: level\ndata: " + json.dumps(level).encode() + b"\n\n"
            if not out and mono - last_beat > 5:
                out = b": keepalive\n\n"
            if out:
                self.wfile.write(out)
                self.wfile.flush()
                last_beat = mono

    def _stream(self, key):
        cache = self.hub.cameras[key]["cache"]
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.wfile.write(b"--frame\r\n")
        last = None
        while not self.hub.stop.is_set():
            seq, jpeg, _ = cache.get()
            if jpeg is not None and seq != last:
                last = seq
                # Close each part with the next boundary so browsers paint it immediately.
                self.wfile.write(b"Content-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpeg)
                                 + jpeg + b"\r\n--frame\r\n")
                self.wfile.flush()
            time.sleep(0.02)


def load_config(path):
    config = json.loads(json.dumps(DEFAULTS))
    if path and Path(path).is_file():
        user = json.loads(Path(path).read_text(encoding="utf-8"))
        for k, v in user.items():
            if k.startswith("_"):
                continue
            config[k] = v
    return config


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=str(ROOT / "config.json"))
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    config = load_config(args.config)
    if args.host:
        config["host"] = args.host
    if args.port:
        config["port"] = args.port

    hub = Hub(config)
    hub.start()
    Handler.hub = hub
    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer.allow_reuse_address = True
    httpd = ThreadingHTTPServer((config["host"], int(config["port"])), Handler)

    def shutdown(signum, _frame):
        log(f"signal {signum}: shutting down")
        hub.close()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    log(f"ArmStrong dashboard on http://{config['host']}:{config['port']}  (voice tap udp 127.0.0.1:{config['tap_port']})")
    log(f"bench {hub.bench_dir} · live frames {config['live_dir']}")
    try:
        httpd.serve_forever(poll_interval=0.25)
    finally:
        hub.close()
        httpd.server_close()
        log("stopped; sockets closed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
