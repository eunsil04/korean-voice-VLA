"""FK-checked return legs in normalized joint units. Each leg includes both ends."""
import math

import numpy as np

from guard import ARM_KEYS, flange_pose


class ReturnPlanError(ValueError):
    """No safe return route from this pose. Nothing has been commanded for the route."""


# Feedback at a joint limit may read slightly past it (the default pose itself sits on two limits).
LIMIT_TOLERANCE = 1.0
# A start that is already below a floor may not go lower than this far under where it started [mm].
FLOOR_TOLERANCE_MM = 0.5


def radius_height(guard, pose):
    position, axis = flange_pose(guard.hardware_deg(pose))
    x, y, z = (p + guard.tool_length * a for p, a in zip(position, axis))
    return np.array([math.hypot(x, y), z])


def _lift(guard, start, lift_z):
    radius, z = radius_height(guard, start)
    path = [start]
    shoulder, elbow = ARM_KEYS[1:3]
    while z < lift_z - 0.05:
        target = np.array([radius, min(z + 10, lift_z)])
        origin = path[-1]
        pose = origin.copy()
        for _ in range(12):
            current = radius_height(guard, pose)
            error = target - current
            if np.max(np.abs(error)) < 0.01:
                break
            columns = []
            for key in (shoulder, elbow):
                probe = {**pose, key: pose[key] + 0.05}
                columns.append((radius_height(guard, probe) - current) / 0.05)
            jac = np.column_stack(columns)
            delta = np.linalg.solve(jac.T @ jac + 0.001 * np.eye(2), jac.T @ error)
            for key, change in zip((shoulder, elbow), np.clip(delta, -4, 4)):
                pose[key] += float(change)
        # Intersect this short FK step with the first hardware limit. Independent
        # clipping of both joints would let the tool drift sideways along a limit.
        fraction = 1.0
        for key in (shoulder, elbow):
            if abs(pose[key]) > 100:
                limit = math.copysign(100, pose[key])
                fraction = min(fraction, (limit - origin[key]) / (pose[key] - origin[key]))
        if fraction < 1:
            if fraction > 0:
                path.append({key: max(-100, min(100, origin[key] + fraction * (pose[key] - origin[key])))
                             for key in ARM_KEYS})
            break
        reached = radius_height(guard, pose)
        if np.max(np.abs(reached - target)) > 0.05 or reached[1] <= z:
            raise ReturnPlanError("수직 복귀 경로를 계산할 수 없습니다.")
        path.append(pose)
        z = reached[1]
    return path


def _samples(leg, stream_steps):
    yield leg[0]
    for origin, dest in zip(leg, leg[1:]):
        count = max(1, math.ceil(max(abs(dest[k] - origin[k]) for k in ARM_KEYS)))
        if stream_steps:
            # Include each exact controller waypoint as well as the finer FK samples.
            steps = stream_steps(origin, dest)
            count = steps * math.ceil(count / steps)
        for i in range(1, count + 1):
            yield {k: origin[k] + (dest[k] - origin[k]) * i / count for k in ARM_KEYS}


def plan_return(guard, start, goal, lift_z, stream_steps=None):
    """Try simultaneous restore, then shoulder/elbow first, then wrist first."""
    start, goal = ({k: float(p[k]) for k in ARM_KEYS} for p in (start, goal))
    if not all(abs(v) <= 100 + LIMIT_TOLERANCE for v in start.values()):
        raise ReturnPlanError("복귀 시작 자세가 관절 범위를 벗어납니다.")
    start = {k: max(-100.0, min(100.0, v)) for k, v in start.items()}
    if not all(-100 <= v <= 100 for v in goal.values()):
        raise ReturnPlanError("복귀 목표 자세가 관절 범위를 벗어납니다.")
    if guard.clearance(goal) < 0:
        raise ReturnPlanError(f"복귀 목표 자세가 안전 높이보다 {-guard.clearance(goal):.3f} mm 낮습니다.")
    # The trial's floor guard limits commands, so the measured end pose can sit a little below a
    # floor. The lift only goes up from there: it must never go lower than where it started.
    lift_floor = min(0.0, guard.clearance(start)) - FLOOR_TOLERANCE_MM
    lift = _lift(guard, start, lift_z)
    radius, last_z = radius_height(guard, start)
    for point in _samples(lift, stream_steps):
        r, z = radius_height(guard, point)
        if guard.clearance(point) < lift_floor or abs(r - radius) > 5 or z < last_z - 0.01:
            raise ReturnPlanError("복귀 상승 경로가 수직 이동 또는 안전 높이 기준을 벗어납니다.")
        last_z = z

    top = lift[-1]
    if guard.clearance(top) < 0:
        raise ReturnPlanError("들어 올린 뒤에도 안전 높이에 미치지 못해 복귀하지 않습니다.")
    transit = {**top, ARM_KEYS[0]: goal[ARM_KEYS[0]]}
    min_z = min(last_z, guard.heights(goal)[0]) - 10
    for first in ((), ARM_KEYS[1:3], ARM_KEYS[3:]):
        stops = [top, transit]
        if first:
            stops.append({**transit, **{key: goal[key] for key in first}})
        stops.append(goal)
        legs = [[a, b] for a, b in zip(stops, stops[1:]) if a != b]
        if all(guard.clearance(p) >= 0 and guard.heights(p)[0] >= min_z
               for leg in legs for p in _samples(leg, stream_steps)):
            return lift, legs
    raise ReturnPlanError("기본 시작 자세로 복귀할 안전 높이를 확보할 수 없습니다.")
