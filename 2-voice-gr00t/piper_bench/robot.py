"""Actual Piper control, run only in the installed robot-client environment.

"station" keeps the cameras and the CAN connection open for the panel and runs the
trials that workflow.py requests through STATION_SOCKET, one at a time.
"""

import contextlib
import csv
import ctypes
import fcntl
import functools
import gzip
import http.client
import json
import logging
import math
import os
import signal
import socket
import struct
import sys
import threading
import time
import traceback
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

import numpy as np

from common import (
    CAM_PROFILE, DEFAULT_HOME_SPEED, DEFAULT_TRIAL_SPEED, IDLE_SKIP_ARM_EPS, IDLE_SKIP_GRIPPER_EPS,
    IDLE_SKIP_LAUNCH_UNITS, LIVE, MAX_GRIPPER_SPEED, MAX_JOINT_SPEED,
    PIPER, PREVIEW, SAFETY, SMOOTH_WINDOW, STATION_LOCK, STATION_SOCKET, read, save, validate_speed_percent,
)
from guard import ARM_KEYS, GRIPPER_KEY, SafetyGuard, load_config
from return_path import ReturnPlanError, plan_return
from subtasks import instruction_lock

sys.path.insert(0, str(PIPER / "scripts/inference"))
sys.path.insert(0, str(PIPER / "scripts/control"))
import gr00t_n17_piper_task_suite as suite
from gr00t_n17_piper_task_suite import sync_eval as sync
from lerobot.cameras.configs import Cv2Rotation
from piper_settling import PositionSettling


def prepare_standby(interface):
    """Let the live LeLab process check its session ownership when it is running."""
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", 8000, timeout=6)) as conn:
        try:
            conn.connect()
        except ConnectionRefusedError:
            # Standalone bench: use the same SocketCAN checks without a web service.
            sys.path.insert(0, str(PIPER / "apps/lelab"))
            from lelab.piper_status import prepare_trial_standby

            return prepare_trial_standby(interface)
        query = urlencode({"interface": interface, "trial_start": "true"})
        conn.request("POST", f"/piper-standby?{query}")
        response = conn.getresponse()
        payload = json.loads(response.read())
        if response.status != 200:
            raise RuntimeError(f"PiPER 대기 전환 중단 · {payload.get('detail', response.reason)}")
        if (payload.get("interface") != interface or payload.get("ctrl_mode", {}).get("code") != 0
                or payload.get("arm_status", {}).get("code") != 0 or payload.get("err_code") != 0
                or "previous_ctrl_mode" not in payload):
            raise RuntimeError("PiPER 실기 시험용 대기 응답을 확인하지 못했습니다.")
        return payload


# /dev/videoN numbers shift with plug order and reboots, so the profile index is checked
# against the device actually behind it. Each camera is matched by its V4L2 card name and
# its color stream's pixel formats (the D405 also exposes depth/IR nodes).
CAMERA_IDENTITY = {
    "usb_front": ("C922", {"YUYV", "MJPG"}),
    "d405_rgb": ("RealSense", {"YUYV"}),
}


def _video_formats(index):
    try:
        fd = os.open(f"/dev/video{index}", os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        return set()
    formats = set()
    try:
        for i in range(32):
            buf = bytearray(struct.pack("II", i, 1) + bytes(56))  # V4L2_BUF_TYPE_VIDEO_CAPTURE
            try:
                fcntl.ioctl(fd, 0xC0405602, buf)  # VIDIOC_ENUM_FMT
            except OSError:
                break
            formats.add(bytes(buf[44:48]).decode(errors="replace").strip())
    finally:
        os.close(fd)
    return formats


def _matches_camera(index, key):
    card, formats = CAMERA_IDENTITY[key]
    try:
        name = Path(f"/sys/class/video4linux/video{index}/name").read_text()
    except OSError:
        return False
    return card in name and _video_formats(index) == formats


def resolve_camera_index(key, configured):
    if isinstance(configured, int) and _matches_camera(configured, key):
        return configured
    nodes = sorted(int(p.name[5:]) for p in Path("/sys/class/video4linux").glob("video*")
                   if p.name[5:].isdigit())
    found = [i for i in nodes if _matches_camera(i, key)]
    if not found:
        return configured  # let OpenCV report the failure with the profile's index
    print(f"카메라 {key} 번호 보정 · 프로필 /dev/video{configured} → 실제 /dev/video{found[0]}", flush=True)
    return found[0]


# The training data was recorded with the D405 at 90 fps, where auto-exposure can never
# exceed one frame (1/90 s). At 30 fps auto-exposure stretches up to 1/30 s and the image
# comes out ~1.6x brighter, so the wrist camera runs with exposure fixed at 1/90 s instead.
# Measured 2026-12-02: 90 fps auto Y=132, 30 fps auto Y=215, 30 fps fixed 11111 us Y=141.
D405_EXPOSURE_US = round(1_000_000 / 90)
_UVCIOC_CTRL_QUERY = 0xC0107521
_RS_DEPTH_XU = 3            # RealSense D4xx depth extension unit
_RS_XU_EXPOSURE = 0x03      # u32, microseconds
_RS_XU_AUTO_EXPOSURE = 0x0B  # u8, 0 = manual


class _UvcXuQuery(ctypes.Structure):
    _fields_ = [("unit", ctypes.c_uint8), ("selector", ctypes.c_uint8), ("query", ctypes.c_uint8),
                ("size", ctypes.c_uint16), ("data", ctypes.c_void_p)]


def _rs_xu_set(fd, selector, size, value):
    buf = ctypes.create_string_buffer(int(value).to_bytes(size, "little"), size)
    query = _UvcXuQuery(_RS_DEPTH_XU, selector, 0x01, size, ctypes.cast(buf, ctypes.c_void_p))  # SET_CUR
    for attempt in range(40):  # the camera answers EBUSY while it applies the previous SET
        try:
            fcntl.ioctl(fd, _UVCIOC_CTRL_QUERY, query)
            return
        except OSError as e:
            if e.errno != 16 or attempt == 39:
                raise
            time.sleep(0.05)


def fix_d405_exposure(index, exposure_us=D405_EXPOSURE_US):
    fd = os.open(f"/dev/video{index}", os.O_RDWR | os.O_NONBLOCK)
    try:
        _rs_xu_set(fd, _RS_XU_AUTO_EXPOSURE, 1, 0)
        _rs_xu_set(fd, _RS_XU_EXPOSURE, 4, exposure_us)
    finally:
        os.close(fd)
    print(f"손목 카메라 노출 고정 · {exposure_us}µs (90fps 한 프레임 길이, 자동노출 끔)", flush=True)


def robot_config():
    profile = read(CAM_PROFILE)
    configs = {}
    for c in profile["cameras"]:
        key = {"external_camera": "usb_front", "wirst_camera": "d405_rgb"}.get(c["name"])
        if key is None:
            continue
        if (c["width"], c["height"]) != (640, 480):
            raise ValueError("LeLab 프로필의 카메라 해상도를 640×480으로 설정하세요.")
        index = resolve_camera_index(key, c["camera_index"])
        if key == "d405_rgb" and isinstance(index, int) and c["fps"] < 90:
            try:
                fix_d405_exposure(index)
            except OSError as e:
                print(f"경고 · 손목 카메라 노출 고정 실패 ({e}) · 자동노출이라 학습 때보다 밝게 보일 수 있습니다", flush=True)
        configs[key] = sync.OpenCVCameraConfig(
            index_or_path=index,
            width=640,
            height=480,
            fps=c["fps"],
            fourcc=c.get("fourcc"),
            rotation=Cv2Rotation(c.get("rotation", 0)),
        )
    if set(configs) != {"usb_front", "d405_rgb"}:
        raise ValueError("LeLab 프로필에서 external_camera와 wirst_camera를 확인하세요.")
    return sync.PiperConfig(
        can_interface=profile["follower_port"],
        include_gripper=True,
        use_degrees=False,
        observe_only=True,
        strict_control=True,
        cameras=configs,
    )


class TrialPiper(sync.Piper):
    guard = None
    tick = None
    first_open_floor = None
    _currents_available = True

    def __init__(self, config, stop):
        super().__init__(config)
        self.stop = stop
        self.command_lock = threading.Lock()
        self.manual = None
        # Set only while a trial streams policy commands; send_action refuses otherwise.
        self.armed = threading.Event()

    def connect_cameras(self):
        for camera in self.cameras.values():
            if not camera.is_connected:
                camera.connect()

    def connect_arm(self):
        """Open CAN in the strict observation-only mode. This sends no motion command."""
        if self._iface is not None:
            return
        c = self.config
        if c.joint_names != [f"joint_{i}" for i in range(1, 7)] or len(c.joint_signs) != 6 or any(
            s not in (-1, 1) for s in c.joint_signs
        ):
            raise ValueError("PiPER 관절 이름과 부호 설정을 확인하세요.")
        self._iface = sync.PiperSDKInterface(
            port=c.can_interface,
            enable_timeout=c.enable_timeout,
            observe_only=c.observe_only,
            abort_on_teaching_mode=c.abort_on_teaching_mode,
            strict_control=c.strict_control,
        )

    def disconnect_arm(self):
        """Close CAN only. Like disconnect(), this never moves, resumes or disables the motors."""
        iface, self._iface = self._iface, None
        if iface is not None:
            iface.disconnect()

    def begin_trial(self):
        self.stop = threading.Event()
        self.armed.clear()
        self.guard = self.tick = self.manual = self.first_open_floor = None
        self.__dict__.pop("_reported", None)

    def disarm(self):
        """Refuse every further command. The arm keeps holding its last commanded pose."""
        with self.command_lock:
            self.armed.clear()
            self.stop.set()
            self.guard = self.manual = None
            if self._iface is not None:
                # The strict driver refuses joint commands without this flag (ensure_active_control);
                # enable_motion() sets it again at the start of the next trial.
                self._iface._motion_enabled = False

    def start_pose_hardware(self, pose):
        """Convert a normalized start pose to hardware degrees and the driver's gripper scale."""
        lo, hi = self._get_oriented_limits()
        joints = []
        for i, key in enumerate(ARM_KEYS):
            value = float(pose[key])
            if not -100.0 <= value <= 100.0:
                raise ValueError(f"시작 자세 {key} 범위 초과: {value}")
            joints.append((lo[i] + (value + 100.0) / 200.0 * (hi[i] - lo[i])) * self.config.joint_signs[i])
        grip = pose.get(GRIPPER_KEY)
        if grip is not None:
            if not 0.0 <= float(grip) <= 100.0:
                raise ValueError(f"시작 자세 그리퍼 범위 초과: {grip}")
            g_lo, g_hi = self._iface.min_pos[6], self._iface.max_pos[6]
            grip = g_lo + float(grip) / 100.0 * (g_hi - g_lo)
        return joints, grip

    def move_to_start(self, home_speed=DEFAULT_HOME_SPEED, trial_speed=DEFAULT_TRIAL_SPEED, start_pose=None):
        """Move to the trial's start in hardware degrees. Policy commands use normalized coordinates.

        With start_pose (normalized joints and gripper) the arm goes straight from where
        it is to that pose at the homing speed and then sets the gripper, so a trial
        begins where the demonstrations began. Without it the arm goes to the zero pose.
        """
        validate_speed_percent(home_speed)
        validate_speed_percent(trial_speed)
        iface = self._iface
        limits = list(zip(iface.min_pos[:6], iface.max_pos[:6], strict=True))
        if len(limits) != 6 or any(not lo <= 0 <= hi for lo, hi in limits):
            raise ValueError(f"영점이 하드웨어 관절 범위를 벗어납니다. {limits}")
        goal, grip = self.start_pose_hardware(start_pose) if start_pose else (None, None)
        if goal is not None and any(not lo <= q <= hi for q, (lo, hi) in zip(goal, limits)):
            raise ValueError(f"시작 자세가 하드웨어 관절 범위를 벗어납니다. {goal}")

        def start_leg(seed):
            return [("시작 자세" if start_pose else "영점", [seed["seed_hardware"][:6], goal or [0.] * 6])]

        return self._follow_legs(start_leg, home_speed, trial_speed, grip)

    def return_to_default(self, goal, config, result, check_stop):
        speed = config["speed_percent"]
        _, grip = self.start_pose_hardware(goal)
        if grip is None:
            raise ValueError("기본 시작 자세의 그리퍼 목표가 없습니다.")
        lo, hi = self._get_oriented_limits()

        def plan(measured):
            start = {key: (q * sign - low) / (high - low) * 200 - 100
                     for key, q, sign, low, high in zip(
                         ARM_KEYS, measured, self.config.joint_signs, lo[:6], hi[:6], strict=True)}
            if not all(math.isfinite(v) for v in start.values()):
                raise ValueError("복귀 시작 관절 측정값이 유효하지 않습니다.")
            result["lift_from_tool_z_mm"] = self.guard.heights(start)[0]

            def steps(a, b):
                return self._segment_timing(self.guard.hardware_deg(a), self.guard.hardware_deg(b), speed)[0]

            lift, remaining = plan_return(self.guard, start, goal, config["lift_tool_z_mm"], steps)
            result["lift_to_tool_z_mm"] = self.guard.heights(lift[-1])[0]
            legs = [lift] if len(lift) > 1 else []
            legs.extend(remaining)
            return [("기본 자세 복귀", [self.guard.hardware_deg(p) for p in leg])
                    for leg in legs or [[start, goal]]]

        # Validate the entire route while still holding, before explicitly enabling motion.
        feedback = self._iface.get_status_deg()
        measured = [feedback[key] for key in ARM_KEYS]
        legs = plan(measured)

        def from_seed(seed):
            # enable_motion samples again. Use the actual measurement if the arm shifted.
            actual = seed["measured_hardware"][:6]
            route = legs if measured == actual else plan(actual)
            check_stop()
            result["executed"] = True
            return route

        return self._follow_legs(from_seed, speed, speed, grip, check_stop)

    def _segment_timing(self, origin, dest, speed):
        duration = max(abs(b - a) / (limit * speed / 100)
                       for a, b, limit in zip(origin, dest, self._iface.max_joint_speeds_deg_s, strict=True))
        steps = max(1, math.ceil(duration / self._waypoint_period))
        lag = max(1.0, 2 * max(abs(b - a) for a, b in zip(origin, dest)) / steps)
        return steps, duration, lag

    _waypoint_period = 0.05

    def _follow_legs(self, make_legs, speed, final_speed, grip, check_stop=None):
        """Stream each polyline continuously. Require fresh settled feedback at each leg end."""
        iface = self._iface
        period = self._waypoint_period

        def running():
            if self.stop.is_set():
                raise suite.TrialStopped("자세 이동 중 정지 요청")
            if check_stop:
                check_stop()

        running()
        recovery_speed = min(speed, 10)
        seed = iface.enable_motion(recovery_speed, recover_near_limits=True, preserve_gripper_target=True)
        try:
            legs = make_legs(seed)
            recovering = recovery_speed < speed
            settled = PositionSettling(error_deg=0.5)
            for name, points in legs:
                timings = [self._segment_timing(a, b, speed) for a, b in zip(points, points[1:])]
                deadline = time.monotonic() + 8 + 2 * sum(t[1] for t in timings)
                # Account for rounding individual knot intervals up to whole control ticks.
                if len(timings) > 1:
                    deadline += len(timings) * period
                target = points[0]
                segment = step = 0
                while True:
                    running()
                    feedback = iface.get_status_deg()
                    actual = [feedback[key] for key in sync.JOINT_KEYS]
                    now = time.monotonic()
                    if now >= deadline:
                        raise TimeoutError(f"{name} 도착을 확인하지 못했습니다. 관절 각도(°) {actual}")
                    stamp = iface.feedback_metadata["timestamps"]["joint"]
                    if recovering:
                        if settled.update(now, actual, seed["seed_hardware"][:6], stamp):
                            running()
                            self.set_motion_speed_percent(speed)
                            recovering = False
                    elif segment == len(timings):
                        if settled.update(now, actual, points[-1], stamp):
                            break
                    else:
                        steps, _, lag = timings[segment]
                        if max(abs(q - ref) for q, ref in zip(actual, target)) <= lag:
                            step += 1
                            target = [(a * (steps - step) + b * step) / steps
                                      for a, b in zip(points[segment], points[segment + 1])]
                            running()
                            iface.set_joint_positions_deg(target, None)
                            if step == steps:
                                segment += 1
                                step = 0
                    self.stop.wait(period)
            running()
            self.set_motion_speed_percent(final_speed)
            running()
            if grip is not None:
                self.close_gripper_for_start(points[-1], grip)
                running()
            return actual
        except BaseException as exc:
            try:
                measured = iface.get_status_deg()
                hold = []
                for key, lo, hi in zip(sync.JOINT_KEYS, iface.min_pos, iface.max_pos):
                    q = measured[key]
                    if not lo - seed["near_limit_tolerance_deg"] <= q <= hi + seed["near_limit_tolerance_deg"]:
                        raise ValueError(f"{key} 유지 범위 초과: {q}°")
                    hold.append(min(hi, max(lo, q)))
                iface.set_joint_positions_deg(hold, None)
            except Exception as hold_error:
                if check_stop:
                    raise RuntimeError(f"복귀 중 정지 자세 명령 실패 · {hold_error}") from exc
                exc.add_note(f"정지 자세 명령 실패: {hold_error}")
            raise

    def close_gripper_for_start(self, joints, grip):
        """Set the gripper to its demonstrated starting opening. An object already held stops it early."""
        iface = self._iface
        iface.set_joint_positions_deg(joints, grip)
        deadline = time.monotonic() + 1.5
        while not self.stop.is_set() and time.monotonic() < deadline:
            if abs(iface.get_status_deg()["gripper.pos"] - grip) <= 0.3:
                return
            self.stop.wait(0.05)

    def motor_currents(self):
        """Latest motor currents from the driver's feedback cache (raw driver units), if available."""
        if not self._currents_available:
            return None
        try:
            info = self._iface.piper.GetArmHighSpdInfoMsgs()
            return [int(getattr(info, f"motor_{i}").current) for i in range(1, 7)]
        except (AttributeError, TypeError, ValueError):
            self._currents_available = False
            return None

    def report_guard(self, info):
        """Tell the operator when a limit starts acting, at most once every two seconds per kind."""
        reported = self.__dict__.setdefault("_reported", {})
        for event in info.get("event", ()):
            kind = event.split(":")[0]
            now = time.monotonic()
            if now - reported.get(kind, -math.inf) < 2.0:
                continue
            reported[kind] = now
            if kind == "floor":
                print(f"안전 제한 · 바닥 높이에서 하강을 멈춥니다 (도구 끝 {info['tool_z']} mm)", flush=True)
            elif kind == "stall":
                print(f"안전 제한 · {', '.join(info['stall'])} 정지 감지, 목표를 측정값 근처로 유지합니다", flush=True)
            else:
                print("안전 제한 · 모터 전류 초과, 목표를 측정값 근처로 유지합니다", flush=True)

    def send_action(self, action):
        with self.command_lock:
            if self.stop.is_set():
                raise suite.TrialStopped()
            if not self.armed.is_set():
                raise suite.TrialStopped("팔 명령 차단 중 · 진행 중인 시험이 없습니다.")
            fence = instruction_lock(self.manual.run) if self.manual else contextlib.nullcontext()
            with fence:
                if self.manual and self.manual.interrupt_if_changed():
                    raise suite.TrialStopped("전환 또는 종료에 따른 자세 유지 명령이 이미 처리되었습니다.")
                measured = self.get_motor_observation()
                command = dict(action)
                command["joint_4.pos"] = measured["joint_4.pos"]
                tick = {"measured": {key: measured[key] for key in (*ARM_KEYS, GRIPPER_KEY)}}
                currents = self.motor_currents()
                if currents is not None:
                    tick["motor_current"] = currents
                if self.guard is not None:
                    if self.first_open_floor is not None:
                        self.guard.extra_tool_z, self.guard.extra_tool_y_max = self.first_open_floor.update(
                            measured[GRIPPER_KEY], command[GRIPPER_KEY])
                        tick["first_open_floor"] = self.first_open_floor.phase
                    command, info = self.guard.apply(command, measured, currents=currents)
                    self.report_guard(info)
                    tick["guard"] = info
                sent = super().send_action(command)
                # The suite records the dictionary after this call as the issued command:
                # joint_4 and anything the guard changed.
                action.update(command)
                self.tick = tick
                return sent


class FirstOpenFloor:
    """Tool-point height floor for the first approach of a drawer trial.

    The policy sinks a few millimetres at every re-plan while it hovers in front of the handle
    and then closes below it. From the first time the gripper is open until it closes, the tool
    point may not go below floor_mm (sideways motion continues, see SafetyGuard). The floor is
    off while the gripper is closed, because the demonstrated pull goes lower, and the whole
    limit ends for the rest of the trial when the gripper opens again after that first close.
    Gripper values are the normalized 0..100 units.
    """

    OPEN_ABOVE = 30.0   # measured: the gripper counts as open
    CLOSED_BELOW = 10.0  # commanded: the first close
    REOPEN_ABOVE = 20.0  # commanded: open again after the close

    def __init__(self, floor_mm, y_max_mm=None):
        self.floor_mm = float(floor_mm)
        # Optional lateral limit of the same phase: the tool point stays right of this y [mm].
        self.y_max_mm = None if y_max_mm is None else float(y_max_mm)
        self.phase = "waiting"  # waiting -> open -> closed -> ended

    def update(self, measured_gripper, commanded_gripper):
        """Advance the phase and return (floor, lateral limit) for this command; None = not applied."""
        before = self.phase
        if self.phase == "waiting" and measured_gripper > self.OPEN_ABOVE:
            self.phase = "open"
        if self.phase == "open" and commanded_gripper < self.CLOSED_BELOW:
            self.phase = "closed"
        elif self.phase == "closed" and commanded_gripper > self.REOPEN_ABOVE:
            self.phase = "ended"
        if self.phase != before:
            side = "" if self.y_max_mm is None else f" · 좌우 한계 y {self.y_max_mm:g} mm"
            print({"open": f"첫 접근 높이 하한 시작 · 도구 끝 {self.floor_mm:g} mm 아래로 내려가지 않습니다{side}",
                   "closed": "첫 접근 높이 하한 해제 · 그리퍼 닫힘" + (" · 좌우 한계는 다시 열릴 때까지 유지" if side else ""),
                   "ended": "첫 접근 높이 하한 종료 · 그리퍼 다시 열림"}[self.phase], flush=True)
        # The lateral limit stays while the gripper is closed: releasing it at the close would let
        # the queued targets jump sideways with the handle in the fingers. It loosens by itself
        # as the pull brings the tool point back (SafetyGuard.LATERAL_SLOPE).
        floor = self.floor_mm if self.phase == "open" and self.floor_mm > 0 else None
        return floor, (self.y_max_mm if self.phase in ("open", "closed") else None)


class TickLog:
    """Add the feedback and guard record of the command just sent to its action row."""

    def __init__(self, writer, robot):
        self.writer = writer
        self.robot = robot

    def write(self, record):
        tick, self.robot.tick = self.robot.tick, None
        if tick:
            record.update(tick)
        self.writer.write(record)


FEEDBACK_JOINTS = range(1, 7)
# Seconds of feedback recorded at the start pose by a noise-floor run of the experiment tab.
NOISE_HOLD_S = 30.0


class FeedbackLog:
    """Record the arm's own feedback on a thread of its own, independent of the command rate.

    The SDK keeps the latest joint, motor-driver (high-speed) and gripper frames with their
    receive times. Every 2.5 ms this thread writes one row when any of them is newer than
    the last row, so the file follows the arm's feedback rate whether the trial commands
    at 15 or 120 Hz. Values are the SDK's integers: joints 0.001 deg, motor speed
    0.001 rad/s, motor current 0.001 A, gripper 0.001 mm. armed is 1 while policy commands
    reach the arm.
    """

    PERIOD_S = 0.0025
    COLUMNS = (
        "t_mono", "t_unix", "armed",
        "joint_t", *(f"joint_{i}" for i in FEEDBACK_JOINTS),
        "motor_t", *(f"speed_{i}" for i in FEEDBACK_JOINTS), *(f"current_{i}" for i in FEEDBACK_JOINTS),
        "gripper_t", "gripper", "gripper_effort",
    )
    UNITS = {"joint": "0.001 deg", "speed": "0.001 rad/s", "current": "0.001 A", "gripper": "0.001 mm",
             "times": "t_mono/t_unix: poll time; *_t: SDK receive time of the frame"}

    def __init__(self, robot, folder):
        self.robot = robot
        self.piper = robot._iface.piper
        self.path = folder / "feedback.csv.gz"
        self.meta = folder / "feedback.json"
        self.done = threading.Event()
        self.rows = 0
        self.error = None
        self.started = None
        self.temperatures_start = None
        self.thread = threading.Thread(target=self._run, name="feedback-log", daemon=True)

    def start(self):
        self.started = time.time()
        self.temperatures_start = self.temperatures()
        self.thread.start()
        return self

    def temperatures(self):
        try:
            low = self.piper.GetArmLowSpdInfoMsgs()
            return {
                f"motor_{i}": {"motor_temp": getattr(low, f"motor_{i}").motor_temp,
                               "driver_temp": getattr(low, f"motor_{i}").foc_temp}
                for i in FEEDBACK_JOINTS
            }
        except Exception:  # Temperatures are a convenience; never stop a trial for them.
            return None

    def stop(self):
        if self.done.is_set():
            return
        self.done.set()
        self.thread.join(5)
        rates = {}
        for name, getter in (("joint", "GetArmJointMsgs"), ("motor", "GetArmHighSpdInfoMsgs"),
                             ("gripper", "GetArmGripperMsgs")):
            try:
                rates[name] = float(getattr(self.piper, getter)().Hz)
            except Exception:
                rates[name] = None
        save(self.meta, {
            "file": self.path.name, "columns": list(self.COLUMNS), "units": self.UNITS, "rows": self.rows,
            "poll_period_s": self.PERIOD_S, "sdk_rates_hz": rates, "started_unix": self.started,
            "ended_unix": time.time(), "temperatures_start": self.temperatures_start,
            "temperatures_end": self.temperatures(), "error": self.error,
        })
        if self.error:
            print(f"피드백 기록 중 오류 · {self.error}", flush=True)

    def _run(self):
        try:
            with gzip.open(self.path, "wt", compresslevel=3, newline="", encoding="utf-8") as f:
                out = csv.writer(f)
                out.writerow(self.COLUMNS)
                last = None
                due = time.monotonic()
                while not self.done.is_set():
                    joint = self.piper.GetArmJointMsgs()
                    motor = self.piper.GetArmHighSpdInfoMsgs()
                    grip = self.piper.GetArmGripperMsgs()
                    stamp = (joint.time_stamp, motor.time_stamp, grip.time_stamp)
                    if stamp != last:
                        last = stamp
                        js, g = joint.joint_state, grip.gripper_state
                        drivers = [getattr(motor, f"motor_{i}") for i in FEEDBACK_JOINTS]
                        out.writerow((
                            f"{time.monotonic():.6f}", f"{time.time():.6f}", int(self.robot.armed.is_set()),
                            f"{joint.time_stamp:.6f}", *(int(getattr(js, f"joint_{i}")) for i in FEEDBACK_JOINTS),
                            f"{motor.time_stamp:.6f}", *(int(d.motor_speed) for d in drivers),
                            *(int(d.current) for d in drivers),
                            f"{grip.time_stamp:.6f}", int(g.grippers_angle), int(g.grippers_effort),
                        ))
                        self.rows += 1
                    due += self.PERIOD_S
                    delay = due - time.monotonic()
                    if delay > 0:
                        self.done.wait(delay)
                    else:
                        due = time.monotonic()  # Fell behind; resume the grid from now.
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"


def record_noise_floor(run, stopped, hold_s, state):
    """Hold the start pose without policy commands while the feedback log runs."""
    print(f"정지 잡음 기록 중 · 시작 자세에서 {hold_s:g}초 동안 힘을 유지한 채 피드백만 기록합니다", flush=True)
    state.log_event("noise_floor_started", hold_s=hold_s)
    start = time.monotonic()
    reason = "noise_floor_complete"
    while time.monotonic() - start < hold_s:
        if stopped.is_set() or (run / "stop").exists():
            reason = "manual_stop"
            break
        time.sleep(0.05)
    duration = time.monotonic() - start
    state.log_event("noise_floor_finished", duration_s=duration, reason=reason)
    print(f"정지 잡음 기록 끝 · {duration:.1f}초", flush=True)
    return {
        "time_unix_ms": int(time.time() * 1000), "kind": "noise_floor", "execute": True, "actions_executed": 0,
        "abort_reason": reason, "control_duration_s": duration, "hold_s": hold_s,
    }


def load_replay_chunks(source):
    """Chunks of an earlier trial in request order: 16x7 targets before smoothing, latency in ms."""
    path = Path(source) / "requests.jsonl"
    chunks = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            record = json.loads(line)
            if record.get("async_discarded_after_trial") or "raw_chunk" not in record:
                continue
            steps = np.asarray(record["raw_chunk"], dtype=np.float32)
            if steps.ndim != 2 or steps.shape[1] != 7 or not np.isfinite(steps).all():
                raise ValueError(f"재생 원본의 청크 형식이 다릅니다 · {path}")
            latency = record.get("client_total_ms") or record.get("async_total_ms") or 0.0
            chunks.append((int(record.get("async_request_id") or len(chunks) + 1), steps, float(latency)))
    if not chunks:
        raise ValueError(f"재생할 청크가 없습니다. --log-raw-chunks로 기록한 시험인지 확인하세요 · {path}")
    chunks.sort(key=lambda chunk: chunk[0])
    return [(steps, latency) for _, steps, latency in chunks]


class ReplayClient:
    """Stands in for the policy server in an open-loop replay.

    Each request gets the next recorded chunk after the recorded inference time, so the
    async source drops stale steps and merges chunks as it did in the original trial. The
    chunks are the raw predictions; smoothing, blending, interpolation, speed limits and
    the safety guard run as in any trial. After the last chunk the trial is stopped through
    its stop file, which holds the arm where it is.
    """

    def __init__(self, chunks, run, source):
        self.chunks = chunks
        self.run = run
        self.source = str(source)
        self.used = 0

    def get_action(self, observation):
        start = time.perf_counter()
        if self.used < len(self.chunks):
            steps, latency_ms = self.chunks[self.used]
            self.used += 1
        else:
            (self.run / "stop").touch()
            steps, latency_ms = np.repeat(self.chunks[-1][0][-1:], len(self.chunks[-1][0]), axis=0), 1000.0
        time.sleep(max(0.0, latency_ms) / 1000.0)
        elapsed = (time.perf_counter() - start) * 1000.0
        action = {"arm": steps[None, :, :6].copy(), "gripper": steps[None, :, 6:7].copy()}
        info = {"server_action_horizon": int(steps.shape[0]), "replay_chunk": self.used}
        timing = {"client_roundtrip_ms": elapsed, "client_total_ms": elapsed}
        return action, info, timing

    def close(self):
        pass

    def summary(self):
        return {"replay_source": self.source, "replay_chunks_total": len(self.chunks),
                "replay_chunks_used": min(self.used, len(self.chunks)), "replay_complete": self.used >= len(self.chunks)}


@contextlib.contextmanager
def replay_policy(run, source):
    """Serve the async worker of this trial from a recorded chunk log instead of the TRT server."""
    client = ReplayClient(load_replay_chunks(source), run, source)
    worker = functools.partial(suite.async_eval.AsyncInferenceWorker, client_factory=lambda *_: client)
    print(f"재생 시험 · 원본 {Path(source).name} · 청크 {len(client.chunks)}개를 기록된 지연으로 재생합니다", flush=True)
    with mock.patch.object(suite.async_eval, "AsyncInferenceWorker", worker):
        yield client


def preview_rgb(frame):
    """Mirror the official deterministic evaluation transforms for display only."""
    import cv2

    h, w = frame.shape[:2]
    dh, dw = max(h, w) - h, max(h, w) - w
    padded = cv2.copyMakeBorder(
        frame, dh // 2, dh - dh // 2, dw // 2, dw - dw // 2, cv2.BORDER_CONSTANT, value=0
    )
    square = cv2.resize(padded, (256, 256), interpolation=cv2.INTER_AREA)
    size = int(256 * 0.95)
    start = (256 - size) // 2
    return cv2.resize(
        square[start : start + size, start : start + size], (256, 256), interpolation=cv2.INTER_AREA
    )


def snapshot(name, frame, folder=None):
    import cv2

    folder = folder or PREVIEW
    folder.mkdir(exist_ok=True)
    image = cv2.cvtColor(preview_rgb(frame), cv2.COLOR_RGB2BGR)
    temp = folder / (name + ".tmp.png")
    if not cv2.imwrite(str(temp), image):
        raise OSError(str(temp))
    temp.replace(folder / (name + ".png"))


def write_live(cameras, stop, period=0.1, give_up_s=math.inf):
    """Keep the newest model-input frame of every camera in LIVE for the panel.

    Reads the cameras' cached frames only, so it never delays capture or control.
    Stops when asked, or when a camera has delivered nothing for give_up_s, and
    returns the seconds since every camera last delivered a frame.
    """
    if not cameras:
        return 0.0
    LIVE.mkdir(mode=0o700, exist_ok=True)
    last = dict.fromkeys(cameras, time.monotonic())
    while not stop.wait(period):
        for name, camera in cameras.items():
            try:
                snapshot(name, camera.read_latest(max_age_ms=1000), LIVE)
                last[name] = time.monotonic()
            except Exception:
                # A late frame or a camera that is closing must not disturb the trial.
                continue
        if time.monotonic() - min(last.values()) > give_up_s:
            break
    return time.monotonic() - min(last.values())


def preview():
    """Show the live camera input in the panel without touching the arm."""
    config = robot_config()
    from lerobot.cameras.opencv.camera_opencv import OpenCVCamera

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    def orphaned():
        while not stop.wait(0.5):
            if os.getppid() == 1:
                stop.set()

    threading.Thread(target=orphaned, daemon=True).start()
    cameras = {}
    try:
        for name, cfg in config.cameras.items():
            cameras[name] = OpenCVCamera(cfg)
            cameras[name].connect()
        print("실시간 카메라 입력 표시 중 · 팔은 움직이지 않습니다", flush=True)
        if write_live(cameras, stop, give_up_s=5.0) > 5.0:
            raise RuntimeError("카메라 프레임이 5초 넘게 들어오지 않았습니다.")
    finally:
        for camera in cameras.values():
            if camera.is_connected:
                camera.disconnect()


def probe():
    config = robot_config()
    from lerobot.cameras.opencv.camera_opencv import OpenCVCamera

    errors = []
    for name, cfg in config.cameras.items():
        camera = OpenCVCamera(cfg)
        try:
            camera.connect()
            frame = camera.read_latest(max_age_ms=200)
            if frame.shape != (480, 640, 3):
                raise ValueError(str(frame.shape))
            snapshot(name, frame)
            print(
                f"카메라 {name} /dev/video{cfg.index_or_path} · 실제 RGB {frame.shape} · 회전 {cfg.rotation.value}°",
                flush=True,
            )
        except Exception as e:
            errors.append(f"{name}: {e}")
        finally:
            if camera.is_connected:
                camera.disconnect()
    try:
        status = suite.check_can_bus_alive(config.can_interface, 1000000, 2.0)
        if not set(status["arbitration_ids"]).intersection({0x2A1, 0x2A5, 0x2A6, 0x2A7, 0x2A8}):
            # The first five arbitrary frames may contain only high-speed motor feedback.
            import can

            with can.Bus(
                channel=config.can_interface,
                interface="socketcan",
                can_filters=[{"can_id": 0x2A1, "can_mask": 0x7FF, "extended": False}],
            ) as bus:
                if bus.recv(2.0) is None:
                    raise ValueError("Piper 상태 프레임을 수신하지 못했습니다.")
        print(f"{config.can_interface} · 실제 CAN 프레임 수신", flush=True)
    except Exception as e:
        errors.append(str(e))
    if errors:
        raise RuntimeError("\n".join(errors))


class ManualTrial:
    """Run each instruction with fresh observations, chunks and interpolation state."""

    def __init__(self, run, robot, state, action_log):
        self.run = run
        self.robot = robot
        self.state = state
        self.action_log = action_log
        self.selection = None
        self.deadline = None
        self.interrupted = False
        self.hold_error = None

    def interrupt_if_changed(self):
        # Called under the robot command lock, including while inference is blocked.
        if self.selection is None:
            return False
        if not self.interrupted:
            latest = read(self.run / "instruction.json")
            if (latest["seq"] == self.selection["seq"] and time.monotonic() < self.deadline
                    and not (self.run / "stop").exists()):
                return False
            self.interrupted = True
            try:
                detail = suite.hold_position_now(self.robot, True)
                self.state.log_event("subtask_hold", instruction_seq=self.selection["seq"], **detail)
            except Exception as exc:
                self.hold_error = exc
                self.robot.stop.set()
                self.state.request_quit()
                print(f"전환 중 자세 유지 실패 · {exc}", flush=True)
        self.state.stop_trial.set()
        return True

    def write(self, action):
        self.action_log.write(action)
        # The suite writes this record only after a policy command is actually sent.
        if action["action_index"] == 1:
            print("SUBTASK_APPLIED " + json.dumps(self.selection, ensure_ascii=False), flush=True)

    def execute(self, settings, args, client, requests, segments):
        start = time.monotonic()
        self.deadline = start + settings["seconds"]
        rows = []
        reason = "duration_complete"
        while True:
            with self.robot.command_lock:
                if self.hold_error:
                    raise RuntimeError("자세 유지 실패") from self.hold_error
                if self.robot.stop.is_set() or (self.run / "stop").exists():
                    reason = "hold_stop:GUI"
                    break
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.selection = read(self.run / "instruction.json")
                self.interrupted = False
            seq, text = self.selection["seq"], self.selection["text"]
            row = suite.run_trial(
                {"id": 1, "task": text, "trial_time_s": remaining}, seq + 1, args, self.robot,
                client, requests, self, self.state,
                sync.command_from_observation(self.robot.get_motor_observation()),
            )
            row["instruction_seq"] = seq
            rows.append(row)
            with self.robot.command_lock:
                # Cover a change that arrived as the previous chunk was closing.
                self.interrupt_if_changed()
                if self.hold_error:
                    raise RuntimeError("자세 유지 실패") from self.hold_error
                reason = row["abort_reason"]
                switched = (reason == "manual_stop" and self.interrupted
                            and read(self.run / "instruction.json")["seq"] != seq)
                if reason in ("manual_stop", "quit_requested", "hold_stop:GUI", "duration_complete"):
                    if self.robot.stop.is_set() or (self.run / "stop").exists():
                        reason, switched = "hold_stop:GUI", False
                    elif time.monotonic() >= self.deadline:
                        reason, switched = "duration_complete", False
                row["end_reason"] = "instruction_changed" if switched else reason
                segments.write(sync.to_jsonable(row))
            if not switched:
                break
        elapsed = time.monotonic() - start
        totals = {field: sum(row[field] for row in rows) for field in (
            "actions_executed", "policy_requests", "interpolated_commands", "async_buffer_underruns",
            "bound_clamps", "smooth_clamps", "policy_steps_executed",
        )}
        return {
            **totals, "execute": args.execute, "task": settings["main_task"],
            "initial_sub_task": settings["task"], "segments": len(rows), "abort_reason": reason,
            "trial_time_s": settings["seconds"], "control_duration_s": elapsed,
            "effective_action_hz": totals["actions_executed"] / elapsed,
            "action_hz": args.action_hz, "control_hz": args.control_hz,
            "inference_mode": args.inference_mode, "blend_steps": args.blend_steps if args.inference_mode == "async" else 0,
        }



def trial_arguments(settings, port):
    return [
        sys.argv[0],
        "--execute",
        "--policy-host",
        "127.0.0.1",
        "--policy-port",
        str(port),
        "--task",
        settings["task"],
        "--action-hz",
        str(settings["action_hz"]),
        "--control-hz",
        str(settings["control_hz"]),
        "--inference-mode",
        settings["mode"],
        "--blend-steps",
        str(settings["blend"]),
        # The suite adds measured round-trip latency to this many policy steps. With margin 1 a
        # chunk runs for about 12 of its 16 steps before the next one takes over (was
        # max(1, blend), about 8 steps): every re-plan near the drawer handle moved the target
        # about 3 mm down, so fewer re-plans mean less sinking before the grasp.
        "--async-prefetch-margin-steps",
        "1",
        # Sync waits for every inference, so it replans after 8 steps. Async already
        # drops the steps that pass during inference and needs the whole chunk.
        "--exec-horizon",
        "8" if settings["mode"] == "sync" else str(settings.get("exec_steps", 16)),
        "--max-joint-speed",
        str(MAX_JOINT_SPEED),
        "--max-gripper-speed",
        str(MAX_GRIPPER_SPEED),
        "--chunk-smooth-window",
        str(SMOOTH_WINDOW if settings.get("smooth", True) else 0),
        # Skip the idle head of chunks predicted from a resting arm and execute their motion (async only).
        *(("--idle-skip-arm-eps", str(IDLE_SKIP_ARM_EPS), "--idle-skip-gripper-eps", str(IDLE_SKIP_GRIPPER_EPS),
           "--idle-skip-launch-units", str(IDLE_SKIP_LAUNCH_UNITS), "--launch-commit")
          if settings.get("idle_skip") and settings["mode"] == "async" else ()),
        "--log-raw-chunks",
        "--hard-joint-bound",
        "100",
        "--trial-time-s",
        str(settings["seconds"]),
        "--no-restore-start-state",
        "--no-return-after-trial",
        "--checkpoint-label",
        settings["label"],
    ]


def watch_trial(robot, state, run, lost, closing, done_requested, subtask):
    while not closing.wait(0.025):
        if (run / "stop").exists() or lost():
            robot.stop.set()
            with robot.command_lock:
                if robot.armed.is_set():
                    state.request_estop("GUI")
                    state.send_estop()
            state.request_quit()
            return
        if not subtask and robot.armed.is_set() and (run / "done").exists():
            done_requested.set()
            state.stop_trial.set()
        if robot.manual and robot.armed.is_set():
            with robot.command_lock:
                robot.manual.interrupt_if_changed()


def return_decision(reason, done, stopped, enabled, subtask, kind):
    end = "task_done" if done and reason == "manual_stop" and not stopped else reason
    if stopped:
        return end, "operator_stop"
    if not enabled:
        return end, "disabled"
    if subtask or kind in ("noise", "replay"):
        return end, "unsupported_trial"
    if reason == "duration_complete" or (reason == "manual_stop" and done):
        return end, None
    return end, reason or "unknown_end_reason"


def finish_trial(robot, run, row, state, safety, enabled, subtask, kind, done, lost):
    def stopped():
        return (robot.stop.is_set() or (run / "stop").exists() or lost()
                or state.estop_requested.is_set() or state.estop_sent.is_set() or state.quit_requested.is_set())

    def check_stop():
        if stopped():
            raise suite.TrialStopped("기본 시작 자세 복귀 중 정지 요청")

    end, skip = return_decision(row["abort_reason"], done, stopped(), enabled, subtask, kind)
    config = safety["return_home"]
    speed, lift = config["speed_percent"], config["lift_tool_z_mm"]
    result = dict(enabled=enabled, executed=False, skipped_reason=skip, stopped=False, duration_s=0.0,
                  lift_from_tool_z_mm=None, lift_to_tool_z_mm=None, speed_percent=speed)
    row.update(end_reason=end, return_home=result)
    save(run / "trial.json", sync.to_jsonable(row))
    if skip is not None:
        return
    start = time.monotonic()
    try:
        check_stop()
        state.log_event("return_home_started", end_reason=end, speed_percent=speed, lift_tool_z_mm=lift)
        label = "작업 완료" if end == "task_done" else "시험 시간 종료"
        print(f"{label} · 기본 시작 자세로 복귀 중 · 들어 올림 {lift:g} mm · 속도 {speed}%", flush=True)
        robot.return_to_default(safety["start_pose"]["default"], config, result, check_stop)
        check_stop()
        state.log_event("return_home_reached", lift_to_tool_z_mm=result["lift_to_tool_z_mm"])
        print("기본 시작 자세 도착", flush=True)
    except suite.TrialStopped:
        result["stopped"] = True
        state.log_event("return_home_stopped")
        print("기본 시작 자세 복귀 정지 · 현재 자세 유지", flush=True)
    except ReturnPlanError as exc:
        # No safe route from this pose: the arm keeps holding where the trial ended.
        result["skipped_reason"] = "plan_failed"
        result["error"] = str(exc)
        state.log_event("return_home_skipped", reason="plan_failed", error=str(exc))
        print(f"기본 시작 자세 복귀 생략 · {exc} · 현재 자세 유지", flush=True)
    except Exception as exc:
        result["stopped"] = stopped()
        result["error"] = str(exc)
        if not result["executed"]:
            result["skipped_reason"] = "return_home_failed"
        state.log_event("return_home_failed", error=str(exc))
        print(f"기본 시작 자세 복귀 실패 · {exc}", flush=True)
        raise
    finally:
        result["duration_s"] = time.monotonic() - start
        save(run / "trial.json", sync.to_jsonable(row))


def execute_trial(robot, run, port, lost, on_connected=None, on_arm=None):
    """Run one trial of run/settings.json on robot.

    Policy commands reach the arm only between robot.armed.set() (after the start pose)
    and the final hold. lost() reports a requester that went away.
    """
    settings = read(run / "settings.json")
    subtask = settings.get("profile") == "subtask" or settings.get("language_key") == "sub_task"
    # Runs of the control-scheme experiment tab: main/pilot trials, noise floor or open-loop replay.
    experiment = settings.get("experiment") or {}
    kind = experiment.get("kind")
    if kind == "replay" and (subtask or settings["mode"] != "async"):
        raise ValueError("재생 시험은 메인 작업의 async 모드에서만 할 수 있습니다.")
    home_speed = validate_speed_percent(settings.get("home_speed", DEFAULT_HOME_SPEED))
    trial_speed = validate_speed_percent(settings.get("trial_speed", DEFAULT_TRIAL_SPEED))
    sys.argv = trial_arguments(settings, port)
    args = suite.parse_args()
    suite.validate_args(args)
    cfg = robot.config
    safety = load_config(SAFETY)
    start_pose = None
    if settings.get("start_pose", "zero") == "training":
        poses = safety.get("start_pose") or {}
        start_pose = poses.get(settings.get("main_task") or settings["task"]) or poses.get("default")
    suite.check_can_bus_alive(cfg.can_interface, 1000000, 2.0)
    robot.begin_trial()
    stopped = robot.stop
    closing = threading.Event()
    with contextlib.ExitStack() as stack:
        client = sync.GrootClient(args.policy_host, port, args.policy_timeout_ms)
        stack.callback(client.close)
        if not client.ping()[0]:
            raise RuntimeError("로컬 TRT 서버에 연결할 수 없습니다.")
        expected = read(run / "endpoint.json")
        if expected.get("instance"):
            identity, _ = client.call_endpoint("server_info", requires_input=False)
            if (identity.get("job_id") != settings["id"] or identity.get("instance") != expected["instance"]
                    or identity.get("pid") != expected["pid"]):
                raise RuntimeError("연결된 TensorRT 서버가 선택한 체크포인트의 서버와 다릅니다.")
        client.reset()

        def writer(name):
            obj = suite.AppendJsonlWriter(run / name)
            stack.callback(obj.close)
            return obj

        state = suite.SuiteState(robot, writer("events.jsonl"), execute=True)

        done_requested = threading.Event()

        watcher = threading.Thread(target=watch_trial, args=(robot, state, run, lost, closing, done_requested, subtask),
                                   daemon=True)
        watcher.start()

        def finish():
            closing.set()
            watcher.join()

        stack.callback(finish)
        if stopped.is_set() or (run / "stop").exists():
            raise suite.TrialStopped("대기 모드 점검 전에 정지했습니다.")
        print("PiPER 대기 모드 확인 중", flush=True)
        status = prepare_standby(cfg.can_interface)
        previous = status["previous_ctrl_mode"]["name"]
        state.log_event("standby_confirmed", previous_mode=previous, feedback_time=status["received_at"])
        print(f"PiPER 대기 확인 · {previous} → STANDBY", flush=True)
        if stopped.is_set() or (run / "stop").exists():
            raise suite.TrialStopped("대기 모드에서 정지했습니다.")
        # Both are already open when the station keeps them between trials.
        robot.connect_arm()
        robot.connect_cameras()
        if on_connected:
            on_connected()
        # Exercise camera orientation, both model inputs and a real TRT response before enabling.
        raw = robot.get_latest_observation()
        for name in ("usb_front", "d405_rgb"):
            snapshot(name, raw[name])
        warmup_text = read(run / "instruction.json")["text"] if subtask else settings["task"]
        action, _, _ = client.get_action(sync.build_gr00t_observation(raw, warmup_text))
        if sync.action_horizon(action) != 16:
            raise ValueError("16스텝 액션 청크가 필요합니다.")
        if stopped.is_set() or (run / "stop").exists():
            raise RuntimeError("구동 전에 종료했습니다.")
        guard = SafetyGuard(robot._iface.min_pos, robot._iface.max_pos, cfg.joint_signs, safety)
        if start_pose and guard.clearance(start_pose) < 20.0:
            raise ValueError("시작 자세가 안전 높이 기준에 너무 가깝습니다. safety.json을 확인하세요.")
        if start_pose:
            print(f"시작 자세 이동 중 · 현재 자세에서 학습 시작 자세로 바로 이동 · 속도 {home_speed}% · 이후 그리퍼 닫기",
                  flush=True)
        else:
            print(f"기본자세 이동 중 · 여섯 관절 0° · 속도 {home_speed}% · 그리퍼 유지", flush=True)
        target = "training_start_pose" if start_pose else "zero"
        state.log_event("zero_pose_started", home_speed=home_speed, target=target)
        angles = robot.move_to_start(home_speed, trial_speed, start_pose)
        state.log_event("zero_pose_reached", joints_deg=angles, start_pose=start_pose, target=target)
        robot.guard = guard
        floor_mm = float(settings.get("first_open_floor") or 0.0)
        y_max = settings.get("first_open_y_max")
        if (floor_mm > 0 or y_max is not None) and not subtask and kind is None:
            robot.first_open_floor = FirstOpenFloor(floor_mm, y_max)
        if experiment:
            # The arm's own feedback at its native rate, the same whatever the command rate.
            stack.callback(FeedbackLog(robot, run).start().stop)
        if kind == "noise":
            row = record_noise_floor(run, stopped, float(experiment.get("hold_s", NOISE_HOLD_S)), state)
        else:
            replay = stack.enter_context(replay_policy(run, experiment["source"])) if kind == "replay" else None
            with robot.command_lock:
                if stopped.is_set() or (run / "stop").exists():
                    raise suite.TrialStopped("시작 자세에서 정지했습니다.")
                robot.armed.set()
            if on_arm:
                on_arm(True)
            print(
                f"실기 시험 중 · 시험 속도 {trial_speed}% · 청크 평활 {args.chunk_smooth_window or '끔'} · "
                f"도구 끝 하한 {safety.get('min_tool_z_mm')} mm · 정지 버튼으로 현재 자세에서 종료",
                flush=True,
            )
            try:
                requests, actions = writer("requests.jsonl"), TickLog(writer("actions.jsonl"), robot)
                if subtask:
                    robot.manual = ManualTrial(run, robot, state, actions)
                    row = robot.manual.execute(settings, args, client, requests, writer("segments.jsonl"))
                else:
                    row = suite.run_trial(
                        {"id": 1, "task": settings["task"]}, 1, args, robot, client,
                        requests, actions, state, sync.command_from_observation(robot.get_motor_observation()),
                    )
            finally:
                with robot.command_lock:
                    if not state.estop_sent.is_set():
                        suite.hold_position_now(robot, True)
                    robot.armed.clear()
                if on_arm:
                    on_arm(False)
            if replay is not None:
                row.update(replay.summary())
        main_trial = settings.get("profile", "main") == "main" and not subtask and robot.manual is None
        finish_trial(robot, run, row, state, safety, settings.get("return_home") is True,
                     not main_trial, kind, done_requested.is_set(), lost)
    print(f"실제 명령 {row['actions_executed']}회 · 종료 사유 {row['abort_reason']}", flush=True)


def trial(run, port):
    """One trial with its own camera and CAN connection (command line use without a station)."""
    sync.setup_logging("INFO")
    robot = TrialPiper(robot_config(), threading.Event())
    live_stop = threading.Event()
    live = threading.Thread(target=write_live, args=(robot.cameras, live_stop), daemon=True)
    try:
        execute_trial(robot, run, port, lost=lambda: os.getppid() == 1, on_connected=live.start)
    finally:
        live_stop.set()
        if live.is_alive():
            live.join(2)
        robot.disarm()
        robot.disconnect()


class Relay:
    """stdout of one station trial: every line goes to the workflow process that asked for it."""

    def __init__(self, conn, fallback):
        self.conn = conn
        self.fallback = fallback
        self.lock = threading.Lock()
        self.broken = False

    def write(self, text):
        if not text:
            return 0
        with self.lock:
            if not self.broken:
                try:
                    self.conn.sendall(text.encode("utf-8", "replace"))
                    return len(text)
                except OSError:
                    self.broken = True
            self.fallback.write(text)
            self.fallback.flush()
        return len(text)

    def flush(self):
        pass

    def isatty(self):
        return False


@contextlib.contextmanager
def output_to(stream):
    root = logging.getLogger()
    handlers, stdout = root.handlers[:], sys.stdout
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s:%(name)s:%(message)s"))
    root.handlers = [handler]
    sys.stdout = stream
    try:
        yield
    finally:
        sys.stdout = stdout
        root.handlers = handlers


def serve_client(conn, robot, say, quit_event):
    """Handle one request on the station socket: ping, or one trial."""
    conn.settimeout(5.0)
    data = b""
    try:
        while not data.endswith(b"\n"):
            chunk = conn.recv(4096)
            if not chunk or len(data) > 65536:
                return
            data += chunk
        request = json.loads(data)
    except (OSError, ValueError):
        return
    conn.settimeout(None)

    def reply(result):
        try:
            conn.sendall(("STATION_RESULT " + json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8"))
        except OSError:
            pass

    if request.get("op") == "ping":
        reply({"ok": True, "arm_connected": robot._iface is not None})
        return
    if request.get("op") != "trial":
        reply({"ok": False, "error": "알 수 없는 요청입니다."})
        return
    closed = threading.Event()

    def watch_client():
        try:
            while conn.recv(4096):
                pass
        except OSError:
            pass
        closed.set()

    threading.Thread(target=watch_client, daemon=True).start()
    relay = Relay(conn, sys.__stdout__)
    result, failure = {"ok": True}, None
    say("STATION_TRIAL start")
    try:
        with output_to(relay):
            try:
                execute_trial(
                    robot, Path(request["run"]), int(request["port"]),
                    lost=lambda: closed.is_set() or quit_event.is_set(),
                    on_arm=lambda on: say("STATION_ARM " + ("on" if on else "off")),
                )
            except Exception as exc:
                failure = exc
                if not isinstance(exc, suite.TrialStopped):
                    traceback.print_exc(file=relay)
                result = {"ok": False, "error": str(exc) or type(exc).__name__}
    finally:
        robot.disarm()
        if failure is not None and not isinstance(failure, suite.TrialStopped):
            # Cameras stay open; the next trial reconnects CAN with a fresh preflight.
            robot.disconnect_arm()
            say(f"PiPER CAN 연결을 닫았습니다 · 다음 시험에서 다시 연결합니다 · {failure}")
        say("STATION_TRIAL end")
        reply(result)


def station():
    """Keep the cameras and the CAN connection open between trials (a child of the panel).

    Live camera frames are written all the time. Policy commands reach the arm only
    while a trial requested through STATION_SOCKET runs; between trials nothing is
    sent and the arm keeps holding the pose where the last trial stopped it.
    """
    out = sys.stdout
    say_lock = threading.Lock()

    def say(text):
        with say_lock:
            out.write(text.rstrip() + "\n")
            out.flush()

    STATION_LOCK.parent.mkdir(parents=True, exist_ok=True)
    lock = STATION_LOCK.open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise RuntimeError("카메라·로봇 연결이 이미 열려 있습니다.") from None
    quit_event = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: quit_event.set())

    def panel():
        for line in sys.stdin:
            if line.strip() == "quit":
                break
        quit_event.set()

    def orphaned():
        while not quit_event.wait(0.5):
            if os.getppid() == 1:
                quit_event.set()

    threading.Thread(target=panel, daemon=True).start()
    threading.Thread(target=orphaned, daemon=True).start()
    sync.setup_logging("INFO")
    cfg = robot_config()
    robot = TrialPiper(cfg, threading.Event())
    robot.stop.set()
    live_stop = threading.Event()
    live = threading.Thread(target=write_live, args=(robot.cameras, live_stop), daemon=True)
    server = None
    try:
        say("카메라 연결 중 · 팔에는 명령을 보내지 않습니다")
        robot.connect_cameras()
        live.start()
        say("카메라 연결 완료 · 실시간 입력 표시 중")
        try:
            suite.check_can_bus_alive(cfg.can_interface, 1000000, 2.0)
            robot.connect_arm()
            say(f"PiPER {cfg.can_interface} 연결 · 관절 피드백 수신 · 팔 명령 차단")
        except Exception as exc:
            robot.disconnect_arm()
            say(f"PiPER 연결 보류 · 시험을 시작할 때 다시 연결합니다 · {exc}")
        STATION_SOCKET.unlink(missing_ok=True)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(STATION_SOCKET))
        os.chmod(STATION_SOCKET, 0o600)
        server.listen(2)
        server.settimeout(0.25)
        say("STATION_READY")
        while not quit_event.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            with conn:
                serve_client(conn, robot, say, quit_event)
    finally:
        if server is not None:
            server.close()
            STATION_SOCKET.unlink(missing_ok=True)
        live_stop.set()
        if live.is_alive():
            live.join(2)
        robot.disarm()
        robot.disconnect()
        say("카메라·로봇 연결 해제 · 팔은 마지막 자세를 유지합니다")


if __name__ == "__main__":
    if sys.argv[1] == "probe":
        probe()
    elif sys.argv[1] == "preview":
        preview()
    elif sys.argv[1] == "station":
        try:
            station()
        except Exception as exc:
            print(f"카메라·로봇 연결 실패 · {exc}", file=sys.stderr, flush=True)
            sys.exit(1)
    else:
        trial(Path(sys.argv[1]), int(sys.argv[2]))
