"""Read-only monitor of LeLab leader-arm teleoperation (SO101 leader → Piper follower).

LeLab (/mnt/ssd/piper-vla/apps/lelab, http://127.0.0.1:8000) runs the teleoperation loop. This
module only *reads* it:

  * GET  /teleoperation-status   every second (is a session active?)
  * WS   /ws/joint-data          only while a session is active; LeLab already computes the
                                 joint frame every 1/30 s and keeps just the newest one per
                                 client, so subscribing adds no work to the control loop.
  * /dev/serial/by-id/…          is the SO101 leader plugged in?
  * /sys/class/net/<can>/flags   is the Piper CAN interface up?

Control (only when a visitor presses the hand button): request_start() launches LeLab if it is not
running (systemd user unit "armstrong-lelab", same command as `make lelab`) and then sends the very
same POST /move-arm body the LeLab UI sends (the saved robot profile). request_stop() sends
POST /stop-teleoperation. Nothing else is ever sent.
"""

import asyncio
import collections
import json
import math
import subprocess
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

MOTION_FULL_SCALE = 120.0   # normalized joint units / s that light the whole meter
STREAM_STALE_S = 1.5


def _iface_up(name):
    try:
        return bool(int(Path(f"/sys/class/net/{name}/flags").read_text().strip(), 16) & 0x1)
    except (OSError, ValueError):
        return False


class TeleopMonitor:
    def __init__(self, base_url, leader_port, follower_iface, history_file, on_change, profile=None,
                 lelab_script="/mnt/ssd/piper-vla/scripts/run_lelab.sh", lelab_log=None):
        self.base_url = base_url.rstrip("/")
        self.leader_port = leader_port
        self.follower_iface = follower_iface
        self.profile = profile or {}
        self.lelab_script = lelab_script
        self.lelab_log = lelab_log
        self.pending = None                 # launching | starting | stopping
        self.error = None
        self.error_t = 0.0
        self.history_file = Path(history_file)
        self.on_change = on_change          # called (from worker threads) when something changed
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.lelab = "unknown"              # on | off
        self.active = False
        self.follower_type = None
        self.session_start = None
        self.session_end = None
        self.joints = {}
        self.joint_t = 0.0
        self.motion = 0.0
        self.motion_seq = 0
        self._prev = None
        self._ws_thread = None
        self.history = collections.deque(maxlen=8)
        try:
            for item in json.loads(self.history_file.read_text(encoding="utf-8"))[-8:]:
                if isinstance(item, dict):
                    self.history.append(item)
        except (OSError, ValueError):
            pass

    # ------------------------------------------------------------ threads
    def start(self):
        threading.Thread(target=self._status_loop, daemon=True, name="teleop-status").start()

    def close(self):
        self.stop.set()

    def _status_loop(self):
        while not self.stop.is_set():
            self._poll_status()
            self.stop.wait(1.0)

    def _poll_status(self):
        try:
            with urllib.request.urlopen(self.base_url + "/teleoperation-status", timeout=0.8) as resp:
                data = json.loads(resp.read())
            lelab, active, ftype = "on", bool(data.get("teleoperation_active")), data.get("follower_type")
        except (urllib.error.URLError, OSError, ValueError):
            lelab, active, ftype = "off", False, None
        now = time.time()
        changed = False
        with self.lock:
            if lelab != self.lelab:
                self.lelab, changed = lelab, True
            if active and not self.active:
                self.active, self.session_start, self.session_end = True, now, None
                self.history.append({"t": now, "duration": None, "status": "running"})
                changed = True
            elif not active and self.active:
                self.active, self.session_end = False, now
                if self.history and self.history[-1].get("status") == "running":
                    self.history[-1].update(duration=round(now - self.history[-1]["t"], 1), status="completed")
                self._save_history()
                changed = True
            self.follower_type = ftype
            want_ws = self.active and (self._ws_thread is None or not self._ws_thread.is_alive())
        if want_ws:
            self._ws_thread = threading.Thread(target=self._ws_run, daemon=True, name="teleop-ws")
            self._ws_thread.start()
        if changed:
            self.on_change()

    def _ws_run(self):
        try:
            asyncio.run(self._ws_main())
        except Exception:
            pass

    async def _ws_main(self):
        import websockets  # system python3: websockets 10.x (async client)

        url = getattr(self, "_ws_url", None) or "ws" + self.base_url[4:] + "/ws/joint-data"
        async with websockets.connect(url, open_timeout=2, ping_interval=None, max_size=1 << 20) as ws:
            while not self.stop.is_set() and self.active:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(msg, dict) and msg.get("type") == "joint_update" and isinstance(msg.get("joints"), dict):
                    self._on_joints(msg["joints"])

    def _on_joints(self, joints):
        now = time.time()
        values = {k: float(v) for k, v in joints.items() if isinstance(v, (int, float)) and math.isfinite(v)}
        with self.lock:
            if self._prev is not None:
                dt = max(1e-3, now - self._prev[0])
                speed = sum(abs(values[k] - self._prev[1][k]) for k in values if k in self._prev[1]) / dt
                level = min(1.0, speed / MOTION_FULL_SCALE)
                self.motion = 0.6 * self.motion + 0.4 * level
            self._prev = (now, values)
            self.joints, self.joint_t = values, now
            self.motion_seq += 1
        self.on_change(level_only=True)

    # ------------------------------------------------------------ control (hand button)
    def _http(self, method, path, body=None, timeout=1.0):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base_url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b"{}")

    def _healthy(self):
        try:
            return self._http("GET", "/health", timeout=0.8).get("status") == "ok"
        except (urllib.error.URLError, OSError, ValueError):
            return False

    def _fail(self, message):
        with self.lock:
            self.error, self.error_t = message, time.time()

    def request_start(self, refuse=None):
        """Start teleoperation in the background. Returns (accepted, message)."""
        with self.lock:
            if self.pending:
                return False, "이미 처리 중입니다"
            if self.active:
                return False, "이미 조작 중입니다"
        if refuse:
            self._fail(refuse)
            self.on_change()
            return False, refuse
        if not (self.leader_port and os.path.exists(self.leader_port)):
            self._fail("리더암 USB가 연결되지 않았습니다")
            self.on_change()
            return False, self.error
        if not _iface_up(self.follower_iface or ""):
            self._fail(f"Piper CAN({self.follower_iface})이 꺼져 있습니다")
            self.on_change()
            return False, self.error
        need = ("leader_port", "follower_port", "leader_config")
        if any(not self.profile.get(k) for k in need):
            self._fail("로봇 프로필(piper-so101.json)에 리더암 설정이 없습니다")
            self.on_change()
            return False, self.error
        with self.lock:
            self.pending = "starting" if self.lelab == "on" else "launching"
            self.error = None
        threading.Thread(target=self._start_worker, daemon=True, name="teleop-start").start()
        self.on_change()
        return True, "시작 중"

    def _start_worker(self):
        try:
            if not self._healthy():
                self._launch_lelab()
                deadline = time.time() + 120
                while not self._healthy():
                    if self.stop.is_set() or time.time() > deadline:
                        raise RuntimeError("조작 프로그램(LeLab)이 시작되지 않았습니다 · run/lelab.log 확인")
                    time.sleep(1.0)
            with self.lock:
                self.pending = "starting"
            self.on_change()
            body = {k: self.profile.get(k) for k in
                    ("leader_port", "follower_type", "follower_port", "leader_config", "follower_config")}
            body["follower_type"] = body.get("follower_type") or "piper"
            body["follower_config"] = body.get("follower_config") or ""
            result = self._http("POST", "/move-arm", body, timeout=60)
            if not result.get("success"):
                raise RuntimeError(result.get("message") or "리더암 조작을 시작하지 못했습니다")
        except Exception as exc:  # shown on screen; nothing else to undo (LeLab cleans up itself)
            self._fail(str(exc)[:160])
        finally:
            with self.lock:
                self.pending = None
            self._poll_status()
            self.on_change()

    def _launch_lelab(self):
        cmd = ["systemd-run", "--user", "--collect", "--unit=armstrong-lelab",
               "--property=StandardError=inherit"]
        if self.lelab_log:
            Path(self.lelab_log).parent.mkdir(parents=True, exist_ok=True)
            cmd.append(f"--property=StandardOutput=append:{self.lelab_log}")
        cmd += ["bash", self.lelab_script]
        # Fails harmlessly if the unit is already running (still starting up); we just wait for /health.
        subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=15)

    def request_stop(self):
        with self.lock:
            if self.pending:
                return False, "이미 처리 중입니다"
            if not self.active:
                return False, "조작 중이 아닙니다"
            self.pending = "stopping"
        threading.Thread(target=self._stop_worker, daemon=True, name="teleop-stop").start()
        self.on_change()
        return True, "종료 중"

    def _stop_worker(self):
        try:
            result = self._http("POST", "/stop-teleoperation", {}, timeout=15)
            if not result.get("success"):
                raise RuntimeError(result.get("message") or "조작을 종료하지 못했습니다")
        except Exception as exc:
            self._fail(str(exc)[:160])
        finally:
            with self.lock:
                self.pending = None
            self._poll_status()
            self.on_change()

    def _save_history(self):
        try:
            self.history_file.parent.mkdir(exist_ok=True)
            tmp = self.history_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(list(self.history), ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.history_file)
        except OSError:
            pass

    # ------------------------------------------------------------ snapshot
    def snapshot(self):
        now = time.time()
        with self.lock:
            streaming = self.active and now - self.joint_t < STREAM_STALE_S
            gripper = next((v for k, v in self.joints.items() if "gripper" in k.lower()), None)
            leader = bool(self.leader_port) and os.path.exists(self.leader_port)
            can = _iface_up(self.follower_iface) if self.follower_iface else False
            missing = [name for name, ok in (("LeLab", self.lelab == "on"), ("리더암", leader),
                                             ("Piper CAN", can)) if not ok]
            return {
                "lelab": self.lelab,
                "active": self.active,
                "follower_type": self.follower_type,
                "leader": leader,
                "leader_port": self.leader_port,
                "can": can,
                "can_iface": self.follower_iface,
                "ready": not missing,
                "missing": missing,
                "streaming": streaming,
                "joint_count": len(self.joints) if streaming else 0,
                "gripper": gripper if streaming else None,
                "pending": self.pending,
                "error": self.error if now - self.error_t < 20 else None,
                "session_start": self.session_start,
                "session_end": self.session_end,
                "history": [dict(h) for h in reversed(self.history)][:4],
            }

    def level(self):
        with self.lock:
            fresh = self.active and time.time() - self.joint_t < 0.5
            return {"motion": round(self.motion, 3) if fresh else 0.0, "seq": self.motion_seq,
                    "joints": {k: round(v, 2) for k, v in self.joints.items()} if fresh else None}
