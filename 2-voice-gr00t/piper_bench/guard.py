"""Command limits applied between the policy and the Piper driver.

Everything here is a pure calculation with no hardware access, so the same
code can be replayed over recorded commands. Joint commands use the policy's
normalized units (-100..100, gripper 0..100); heights are millimetres in the
robot base frame.

Two limits are applied to every arm command:

* height floor   The tool point (a point tool_length_mm along the gripper axis)
                 and the flange stay above the lowest level reached in the
                 demonstrations. A command below the floor is moved to the
                 nearest joint values on the floor, so sideways motion continues.
* stall clamp    When a joint has stopped although its command is still ahead
                 of it, the command is kept close to the measured angle until
                 the joint moves again or the command reverses.

Motor currents can also be given to apply(); with a configured limit a
sustained excess is handled like a stall on every arm joint.
"""

from __future__ import annotations

from collections import deque
import json
import math
from pathlib import Path
import time
from typing import Any, Callable

ARM_KEYS = tuple(f"joint_{index}.pos" for index in range(1, 7))
GRIPPER_KEY = "gripper.pos"
# Joints the guard may change. joint_4 always follows its measured angle.
ADJUSTABLE = ("joint_1.pos", "joint_2.pos", "joint_3.pos", "joint_5.pos", "joint_6.pos")
# Joints that change the height of the tool; the floor projection moves only these.
HEIGHT_KEYS = ("joint_2.pos", "joint_3.pos", "joint_5.pos")

# Modified DH parameters of the Piper arm as used by piper_sdk (dh_is_offset=1):
# link length a [mm], twist alpha [rad], joint offset theta [rad], link offset d [mm].
_DH = (
    (0.0, 0.0, 0.0, 123.0),
    (0.0, -math.pi / 2, -math.pi * 172.22 / 180, 0.0),
    (285.03, 0.0, -102.78 / 180 * math.pi, 0.0),
    (-21.98, math.pi / 2, 0.0, 250.75),
    (0.0, -math.pi / 2, 0.0, 0.0),
    (0.0, math.pi / 2, 0.0, 91.0),
)
_TRIG = tuple((math.cos(alpha), math.sin(alpha)) for _, alpha, _, _ in _DH)


def flange_pose(hardware_deg: list[float]) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    """Flange position [mm] and gripper axis (unit vector) for six hardware joint angles [deg]."""

    r = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
    p = [0.0, 0.0, 0.0]
    for (a, _alpha, theta, d), (ca, sa), angle in zip(_DH, _TRIG, hardware_deg):
        q = math.radians(angle) + theta
        ct, st = math.cos(q), math.sin(q)
        link = (ct, -st, 0.0, st * ca, ct * ca, -sa, st * sa, ct * sa, ca)
        offset = (a, -sa * d, ca * d)
        p = [p[i] + r[3 * i] * offset[0] + r[3 * i + 1] * offset[1] + r[3 * i + 2] * offset[2] for i in range(3)]
        r = [
            r[3 * i] * link[j] + r[3 * i + 1] * link[3 + j] + r[3 * i + 2] * link[6 + j]
            for i in range(3)
            for j in range(3)
        ]
    return (p[0], p[1], p[2]), (r[2], r[5], r[8])


def load_config(path: Path) -> dict[str, Any]:
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in ("tool_length_mm", "min_tool_z_mm", "min_flange_z_mm"):
        value = config.get(key)
        if value is not None and (isinstance(value, bool) or not math.isfinite(float(value))):
            raise ValueError(f"{path}: {key} must be a number or null")
    # Older safety files have no return section: use the values chosen for this bench.
    home = config.setdefault("return_home", {"speed_percent": 50, "lift_tool_z_mm": 250})
    speed, lift = home["speed_percent"], home["lift_tool_z_mm"]
    if type(speed) is not int or not 1 <= speed <= 100:
        raise ValueError(f"{path}: return_home.speed_percent must be an integer in [1, 100]")
    if type(lift) not in (int, float) or not 0 < lift <= 450:
        raise ValueError(f"{path}: return_home.lift_tool_z_mm must be in (0, 450]")
    stall = config.get("stall")
    if stall is not None:
        for key in ("lead_units", "speed_units_s", "hold_s", "release_lead_units"):
            if not math.isfinite(float(stall[key])) or float(stall[key]) <= 0:
                raise ValueError(f"{path}: stall.{key} must be positive")
        if stall["release_lead_units"] >= stall["lead_units"]:
            raise ValueError(f"{path}: stall.release_lead_units must be below stall.lead_units")
    return config


class SafetyGuard:
    """Height floor and stall clamp for normalized Piper joint commands."""

    def __init__(
        self,
        limits_min: list[float],
        limits_max: list[float],
        signs: list[int],
        config: dict[str, Any],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if len(limits_min) < 6 or len(limits_max) < 6 or len(signs) != 6:
            raise ValueError("Six joint limits and signs are required")
        self._oriented = []
        for lo, hi, sign in zip(limits_min[:6], limits_max[:6], signs):
            if sign not in (-1, 1) or not math.isfinite(lo) or not math.isfinite(hi) or lo >= hi:
                raise ValueError("Invalid joint limits or signs")
            self._oriented.append(((lo, hi) if sign > 0 else (-hi, -lo), sign))
        self.tool_length = float(config.get("tool_length_mm") or 0.0)
        self.min_tool_z = config.get("min_tool_z_mm")
        self.min_flange_z = config.get("min_flange_z_mm")
        # A second, temporary tool-point floor [mm] set by the caller (FirstOpenFloor in robot.py).
        self.extra_tool_z = None
        # Temporary limit on how far left (+y, robot base frame) the tool point may be [mm], set by
        # the same caller. It tightens to this value as the tool point reaches LATERAL_FULL_X_MM
        # and is looser by LATERAL_SLOPE mm per mm before that, so it eases in during the approach.
        self.extra_tool_y_max = None
        self.stall = config.get("stall")
        self.max_current = config.get("max_motor_current_ma")
        self.current_hold_s = float(config.get("motor_current_hold_s", 0.2))
        self._clock = clock
        self.reset()

    def reset(self) -> None:
        self._last: dict[str, float] | None = None
        self._history: deque[tuple[float, dict[str, float]]] = deque()
        self._lead_since: dict[str, float] = {}
        self._clamped: dict[str, int] = {}
        self._current_since: float | None = None
        self._floor_active = False
        self._over_current = False

    # --- geometry ---------------------------------------------------------
    def hardware_deg(self, command: dict[str, float]) -> list[float]:
        angles = []
        for key, ((lo, hi), sign) in zip(ARM_KEYS, self._oriented):
            angles.append((lo + (float(command[key]) + 100.0) / 200.0 * (hi - lo)) * sign)
        return angles

    def heights(self, command: dict[str, float]) -> tuple[float, float]:
        """Height of the tool point and of the flange for a command [mm]."""

        position, axis = flange_pose(self.hardware_deg(command))
        return position[2] + self.tool_length * axis[2], position[2]

    LATERAL_FULL_X_MM = 520.0
    LATERAL_SLOPE = 0.5

    def tool_point(self, command: dict[str, float]) -> tuple[float, float, float]:
        position, axis = flange_pose(self.hardware_deg(command))
        return tuple(position[i] + self.tool_length * axis[i] for i in range(3))

    def _limit_left(self, command: dict[str, float]) -> float:
        """Turn joint_1 so the tool point is not left of the lateral limit. Returns the shift [mm]."""

        x, y, _ = self.tool_point(command)
        limit = float(self.extra_tool_y_max) + max(0.0, self.LATERAL_FULL_X_MM - x) * self.LATERAL_SLOPE
        radius = math.hypot(x, y)
        if y <= limit or x <= 0.0 or radius <= abs(limit):
            return 0.0
        # Rotating about the base axis keeps the reach and the height; only the bearing changes.
        turn = math.degrees(math.asin(limit / radius) - math.atan2(y, x))
        probe = dict(command)
        probe["joint_1.pos"] = command["joint_1.pos"] + 1.0
        per_unit = self.hardware_deg(probe)[0] - self.hardware_deg(command)[0]
        command["joint_1.pos"] = min(100.0, max(-100.0, command["joint_1.pos"] + turn / per_unit))
        return y - self.tool_point(command)[1]

    def _margin(self, tool_z: float, flange_z: float) -> float:
        margin = math.inf
        if self.min_tool_z is not None:
            margin = min(margin, tool_z - float(self.min_tool_z))
        if self.extra_tool_z is not None:
            margin = min(margin, tool_z - float(self.extra_tool_z))
        if self.min_flange_z is not None:
            margin = min(margin, flange_z - float(self.min_flange_z))
        return margin

    def clearance(self, command: dict[str, float]) -> float:
        """Smallest distance above the configured floors; negative below a floor."""

        return self._margin(*self.heights(command))

    # --- limits -----------------------------------------------------------
    def _raise_to_floor(self, command: dict[str, float], reference: dict[str, float]) -> dict[str, float]:
        """Nearest command on the floor; falls back to stopping on the way down.

        A reference that is itself below the floor (the arm started there) is
        never lifted by the guard: the command may rise, but not go lower.
        """

        held = {**command, **{key: reference[key] for key in ADJUSTABLE}}
        reference_gap = self.clearance(held)
        if reference_gap < -1.0:
            return command if self.clearance(command) >= reference_gap else held
        candidate = dict(command)
        for _ in range(6):
            gap = self.clearance(candidate)
            if gap >= 0.0:
                return candidate
            gradient = {}
            for key in HEIGHT_KEYS:
                probe = dict(candidate)
                probe[key] = candidate[key] + 0.5
                gradient[key] = (self.clearance(probe) - gap) / 0.5
            norm = sum(value * value for value in gradient.values())
            if norm < 1e-6:
                break
            scale = (0.05 - gap) / norm
            for key, value in gradient.items():
                candidate[key] = min(100.0, max(-100.0, candidate[key] + scale * value))
        if self.clearance(candidate) >= 0.0:
            return candidate
        # Projection failed (joint limit or flat gradient): advance from the last
        # issued command only as far as the floor allows.
        if reference_gap < 0.0:
            return held
        low, high = 0.0, 1.0
        for _ in range(10):
            middle = (low + high) / 2
            probe = {**command, **{k: reference[k] + middle * (command[k] - reference[k]) for k in ADJUSTABLE}}
            if self.clearance(probe) >= 0.0:
                low = middle
            else:
                high = middle
        return {**command, **{k: reference[k] + low * (command[k] - reference[k]) for k in ADJUSTABLE}}

    def _speeds(self, now: float, measured: dict[str, float]) -> dict[str, float] | None:
        """Measured joint speed over the last 0.1 s [units/s]; None until enough history exists."""

        sample = {key: float(measured[key]) for key in ADJUSTABLE}
        self._history.append((now, sample))
        while len(self._history) > 2 and now - self._history[1][0] >= 0.1:
            self._history.popleft()
        then, old = self._history[0]
        if now - then < 0.05:
            return None
        return {key: abs(sample[key] - old[key]) / (now - then) for key in ADJUSTABLE}

    def _apply_stall(
        self, command: dict[str, float], measured: dict[str, float], now: float, force: bool
    ) -> list[str]:
        cfg = self.stall
        speeds = self._speeds(now, measured)
        if cfg is None:
            return []
        lead_on, release = float(cfg["lead_units"]), float(cfg["release_lead_units"])
        slow, hold = float(cfg["speed_units_s"]), float(cfg["hold_s"])
        for key in ADJUSTABLE:
            lead = command[key] - float(measured[key])
            direction = 1 if lead > 0 else -1
            speed = None if speeds is None else speeds[key]
            if key in self._clamped:
                moving = speed is not None and speed >= 2 * slow
                if direction != self._clamped[key] or abs(lead) <= release or (moving and not force):
                    del self._clamped[key]
                    self._lead_since.pop(key, None)
            if key not in self._clamped:
                stalled = speed is not None and speed < slow and abs(lead) > lead_on
                if force and abs(lead) > release:
                    self._clamped[key] = direction
                elif stalled:
                    since = self._lead_since.setdefault(key, now)
                    if now - since >= hold:
                        self._clamped[key] = direction
                else:
                    self._lead_since.pop(key, None)
            if key in self._clamped:
                command[key] = float(measured[key]) + self._clamped[key] * release
        return sorted(self._clamped)

    def _current_exceeded(self, currents: list[float] | None, now: float) -> bool:
        if self.max_current is None or not currents:
            self._current_since = None
            return False
        limits = self.max_current if isinstance(self.max_current, list) else [self.max_current] * len(currents)
        if any(abs(float(value)) > float(limit) for value, limit in zip(currents, limits)):
            if self._current_since is None:
                self._current_since = now
            return now - self._current_since >= self.current_hold_s
        self._current_since = None
        return False

    def apply(
        self,
        command: dict[str, float],
        measured: dict[str, float],
        now: float | None = None,
        currents: list[float] | None = None,
    ) -> tuple[dict[str, float], dict[str, Any]]:
        """Return the command to send and a small record of what was limited."""

        now = self._clock() if now is None else float(now)
        result = {key: float(value) for key, value in command.items()}
        if not all(math.isfinite(result[key]) for key in ARM_KEYS):
            raise ValueError("Non-finite joint command")
        reference = self._last or {key: float(measured[key]) for key in ARM_KEYS}
        over_current = self._current_exceeded(currents, now)
        before = set(self._clamped)
        stalled = self._apply_stall(result, measured, now, over_current)
        shifted = self._limit_left(result) if self.extra_tool_y_max is not None else 0.0
        tool_z, flange_z = self.heights(result)
        requested = self._margin(tool_z, flange_z)
        limited = requested < 0.0
        if limited:
            result = self._raise_to_floor(result, reference)
            tool_z, flange_z = self.heights(result)
        self._last = {key: result[key] for key in ARM_KEYS}
        info: dict[str, Any] = {"tool_z": round(tool_z, 1), "flange_z": round(flange_z, 1)}
        if limited:
            info["floor"] = round(-requested, 1)
        if shifted:
            info["right"] = round(shifted, 1)
        if stalled:
            info["stall"] = stalled
        if over_current:
            info["over_current"] = True
        events = [f"stall:{key}" for key in stalled if key not in before]
        if limited and not self._floor_active:
            events.append("floor")
        if over_current and not self._over_current:
            events.append("over_current")
        self._floor_active = limited
        self._over_current = over_current
        if events:
            info["event"] = events
        return result, info

