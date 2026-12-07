"""Offline only. No SDK, camera, policy client or station is constructed."""
import contextlib
import io
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
BENCH = HERE.parent / "piper_bench"
sys.path.insert(0, str(BENCH))
from guard import ARM_KEYS, SafetyGuard, load_config
from return_path import ReturnPlanError, plan_return, radius_height

# Import only the local robot adapter and the hardware-free settling implementation.
class TrialStopped(Exception):
    pass


sync_stub = SimpleNamespace(Piper=object, JOINT_KEYS=ARM_KEYS, to_jsonable=lambda row: row)
with patch.dict(sys.modules, {
    "gr00t_n17_piper_task_suite": SimpleNamespace(sync_eval=sync_stub, TrialStopped=TrialStopped),
    "lerobot.cameras.configs": SimpleNamespace(Cv2Rotation=None),
}):
    import robot

MIN = [-150, 0, -170, -100, -70, -120]
MAX = [150, 180, 0, 100, 70, 120]
SIGNS = [-1, 1, 1, -1, 1, -1]
CONFIG = load_config(BENCH / "safety.json")
GOAL = CONFIG["start_pose"]["default"]
ENDS = [
    [-25,26,40,0,-73,-4], [-6,32,20,2,19,-1], [-32,27,9,3,50,-13], [-6,20,32,0,54,1],
    [8,12,50,-2,23,14], [-27,29,-6,0,53,17], [-27,39,-15,0,80,13], [2,38,42,0,-63,-13],
    [2,27,34,0,-36,-4], [3,31,23,0,-19,1], [4,43,20,0,-28,2], [-24,18,37,0,-54,-8],
    [6,23,19,1,53,27], [25,20,8,-7,59,31], [2,44,36,0,-65,-14], [-28,21,-3,3,67,-8],
    [-29,31,36,0,-72,-9],
]


def arm(values):
    return dict(zip(ARM_KEYS, values, strict=True))


def samples(leg):
    yield leg[0]
    for a, b in zip(leg, leg[1:]):
        for i in range(1, 101):
            yield {k: a[k] + (b[k] - a[k]) * i / 100 for k in ARM_KEYS}


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.guard = SafetyGuard(MIN, MAX, SIGNS, CONFIG)

    def test_recorded_ends(self):
        for i, end in enumerate(ENDS):
            with self.subTest(end=end):
                start = arm(end)
                floor = min(0.0, self.guard.clearance(start)) - 0.5
                if i == 10:
                    # Rounded fixture starts 0.114 mm below the bench floor, as measured end poses
                    # at the floor do. The return is planned; the lift may only go up from there.
                    self.assertAlmostEqual(self.guard.clearance(start), -0.114, places=3)
                lift, legs = plan_return(self.guard, start, GOAL, 250)
                radius, last_z = radius_height(self.guard, start)
                for p in samples(lift):
                    r, z = radius_height(self.guard, p)
                    self.assertLess(abs(r - radius), 5)
                    self.assertGreaterEqual(z + 0.01, last_z)
                    self.assertGreaterEqual(self.guard.clearance(p), floor)
                    for k in (ARM_KEYS[0], *ARM_KEYS[3:]):
                        self.assertEqual(p[k], start[k])
                    last_z = z
                self.assertAlmostEqual(last_z, 250, delta=0.05)
                self.assertEqual(len(legs), 2)
                self.assertEqual(legs[0][0], lift[-1])
                self.assertEqual(legs[0][-1], {**lift[-1], ARM_KEYS[0]: GOAL[ARM_KEYS[0]]})
                self.assertEqual(legs[-1][-1], {k: GOAL[k] for k in ARM_KEYS})
                for leg in [lift, *legs]:
                    for p in leg:
                        for deg, lo, hi in zip(self.guard.hardware_deg(p), MIN, MAX):
                            self.assertTrue(lo <= deg <= hi)
                for leg in legs:
                    for p in samples(leg):
                        self.assertGreaterEqual(self.guard.clearance(p), 0)
                        self.assertGreaterEqual(self.guard.heights(p)[0], min(last_z, self.guard.heights(GOAL)[0]) - 10)

    def test_limit_and_already_high(self):
        start = arm([-6, 82, -88, -58, 88, 29])
        lift, _ = plan_return(self.guard, start, GOAL, 250)
        self.assertLess(self.guard.heights(lift[-1])[0], 250)
        self.assertEqual(max(abs(lift[-1][k]) for k in ARM_KEYS[1:3]), 100)
        high, _ = plan_return(self.guard, arm(ENDS[0]), GOAL, 300)
        skipped, _ = plan_return(self.guard, high[-1], GOAL, 250)
        self.assertEqual(skipped, [high[-1]])

    def test_start_at_a_joint_limit(self):
        # Feedback at a limit reads slightly past it (seen as joint_3 = 100.02 in the 11/26 logs).
        lift, legs = plan_return(self.guard, arm([3.11, -98.76, 100.02, 0, 11.45, 0.55]), GOAL, 250)
        for leg in [lift, *legs]:
            for p in leg:
                self.assertTrue(all(-100 <= p[k] <= 100 for k in ARM_KEYS))
        self.assertEqual(legs[-1][-1], {k: GOAL[k] for k in ARM_KEYS})
        with self.assertRaisesRegex(ReturnPlanError, "관절 범위"):
            plan_return(self.guard, arm([3.11, -98.76, 101.5, 0, 11.45, 0.55]), GOAL, 250)

    def test_start_below_floor_never_goes_lower(self):
        # 2 mm below the tool floor (largest value seen in the 11/26 logs).
        start = arm([3.84, 42.38, 21.51, 0.0, -28.16, 2.52])
        gap = self.guard.clearance(start)
        self.assertLess(gap, -1.0)
        lift, _ = plan_return(self.guard, start, GOAL, 250)
        self.assertGreaterEqual(min(self.guard.clearance(p) for p in samples(lift)), gap - 0.5)
        self.assertGreaterEqual(self.guard.clearance(lift[-1]), 0)

    def test_restore_fallback_and_no_safe_variant(self):
        _, legs = plan_return(self.guard, arm([-69, -63, 79, 97, 54, -9]), GOAL, 250)
        self.assertEqual(len(legs), 3)
        self.assertTrue(all(legs[1][-1][k] == GOAL[k] for k in ARM_KEYS[3:]))
        with self.assertRaisesRegex(ValueError, "안전 높이"):
            plan_return(self.guard, arm([-32, 90, 92, 15, 80, 41]), GOAL, 250)

    def test_invalid_config(self):
        with tempfile.TemporaryDirectory(dir=HERE) as folder:
            path = Path(folder) / "config.json"
            for key, value in [("speed_percent", n) for n in (0, 101, 50.5, True)] + [
                    ("lift_tool_z_mm", n) for n in (0, 450.1, False, float("nan"))]:
                path.write_text(json.dumps({**CONFIG, "return_home": {**CONFIG["return_home"], key: value}}))
                with self.assertRaises(ValueError):
                    load_config(path)


class ClockStop:
    def __init__(self):
        self.now = 1.
        self.stopped = False
        self.on_tick = lambda: None

    def wait(self, seconds):
        self.now += seconds
        self.on_tick()
        return self.stopped

    def is_set(self):
        return self.stopped


class FakeInterface:
    def __init__(self, clock, start):
        self.clock = clock
        self.min_pos, self.max_pos = MIN + [0], MAX + [7]
        self.max_joint_speeds_deg_s = [60] * 6
        self.actual = start
        self.target = start
        self.grip = 4
        self.commands = []
        self.speeds = []
        self.feedback_metadata = {"timestamps": {}}
        self.frozen = False

    def get_status_deg(self):
        self.feedback_metadata["timestamps"]["joint"] = self.clock.now
        if not self.frozen:
            self.actual = [q + 0.65 * (t - q) for q, t in zip(self.actual, self.target)]
        return {**arm(self.actual), "gripper.pos": self.grip}

    def enable_motion(self, speed, **opts):
        self.enable_args = (speed, opts)
        return dict(seed_hardware=self.actual.copy(), measured_hardware=self.actual.copy(), near_limit_tolerance_deg=3)

    def set_joint_positions_deg(self, target, grip):
        self.commands.append((self.clock.now, target, grip))
        self.target = target
        if grip is not None:
            self.grip = grip

    def set_motion_speed_percent(self, speed):
        self.speeds.append(speed)


class FollowerTests(unittest.TestCase):
    def setUp(self):
        self.clock = ClockStop()
        self.guard = SafetyGuard(MIN, MAX, SIGNS, CONFIG)
        self.iface = FakeInterface(self.clock, self.guard.hardware_deg(arm(ENDS[2])))
        self.robot = object.__new__(robot.TrialPiper)
        self.robot.stop = self.clock
        self.robot.guard = self.guard
        self.robot._iface = self.iface
        self.robot.config = SimpleNamespace(joint_signs=SIGNS)
        self.robot._get_oriented_limits = lambda: (
            [min(lo*s, hi*s) for lo, hi, s in zip(MIN, MAX, SIGNS)],
            [max(lo*s, hi*s) for lo, hi, s in zip(MIN, MAX, SIGNS)])
        self.robot.set_motion_speed_percent = self.iface.set_motion_speed_percent
        self.result = dict(executed=False)
        fake_time = patch.object(robot, "time", SimpleNamespace(monotonic=lambda: self.clock.now))
        fake_time.start()
        self.addCleanup(fake_time.stop)

    def run_return(self):
        self.robot.return_to_default(GOAL, CONFIG["return_home"], self.result, lambda: None)

    def test_return_arrival(self):
        self.run_return()
        self.assertEqual(self.iface.enable_args, (10, dict(recover_near_limits=True, preserve_gripper_target=True)))
        self.assertEqual(self.iface.speeds, [50, 50])
        self.assertTrue(self.result["executed"])
        self.assertAlmostEqual(self.result["lift_to_tool_z_mm"], 250, delta=0.05)
        commands = self.iface.commands
        for _, _, grip in commands[:-1]:
            self.assertIsNone(grip)
        self.assertEqual(commands[-1][1], self.guard.hardware_deg(GOAL))
        self.assertAlmostEqual(commands[-1][2], 7 * GOAL["gripper.pos"] / 100)
        # Several lift knots are streamed before any settle pause.
        gaps = [b[0] - a[0] for a, b in zip(commands, commands[1:])]
        self.assertEqual(sum(gap > 0.3 for gap in gaps), 3)

    def test_return_from_just_below_the_floor(self):
        self.iface.actual = self.iface.target = self.guard.hardware_deg(arm(ENDS[10]))
        self.run_return()
        self.assertTrue(self.result["executed"])
        self.assertEqual(self.iface.commands[-1][1], self.guard.hardware_deg(GOAL))

    def test_no_route_never_enables_motion(self):
        # joint_3 reads 1.5 units past its limit: no plan, so the hold is left untouched.
        self.iface.actual = self.iface.target = self.guard.hardware_deg(arm([3, -98, 101.5, 0, 11, 1]))
        with self.assertRaisesRegex(ReturnPlanError, "관절 범위"):
            self.run_return()
        self.assertFalse(hasattr(self.iface, "enable_args"))
        self.assertEqual(self.iface.commands, [])

    def test_move_to_start_zero_and_training(self):
        self.robot.move_to_start(10, 90)
        self.assertEqual(self.iface.commands[-1][1:], ([0.] * 6, None))
        self.assertEqual(self.iface.speeds, [90])
        self.robot.move_to_start(20, 80, GOAL)
        self.assertEqual(self.iface.commands[-1][1], self.guard.hardware_deg(GOAL))
        self.assertEqual(self.iface.speeds[-2:], [20, 80])

    def test_esc_holds_measured_position(self):
        def stop_after_commands():
            if len(self.iface.commands) == 4:
                self.clock.stopped = True
        self.clock.on_tick = stop_after_commands
        with self.assertRaises(TrialStopped):
            self.run_return()
        self.assertEqual(self.iface.commands[-1][1:], (self.iface.actual, None))
        self.assertNotEqual(self.iface.commands[-2][1], self.iface.actual)

    def test_stop_during_gripper_wait(self):
        def stalled_grip():
            if self.iface.commands and self.iface.commands[-1][2] is not None:
                self.clock.stopped = True
        self.clock.on_tick = stalled_grip
        with patch.object(self.iface, "get_status_deg", side_effect=lambda: {
                **FakeInterface.get_status_deg(self.iface), "gripper.pos": 4}):
            with self.assertRaises(TrialStopped):
                self.run_return()
        self.assertIsNotNone(self.iface.commands[-2][2])
        self.assertEqual(self.iface.commands[-1][1:], (self.iface.actual, None))

    def test_timeout_holds_and_limits_lead(self):
        self.iface.frozen = True
        with self.assertRaises(TimeoutError):
            self.run_return()
        self.assertEqual(self.iface.commands[-1][1:], (self.iface.actual, None))
        self.assertLess(len(self.iface.commands), 10)


class TrialEndTests(unittest.TestCase):
    def test_decision(self):
        for reason, done, stopped, enabled, subtask, kind, end, skip in [
            ("manual_stop", True, False, True, False, None, "task_done", None),
            ("duration_complete", False, False, True, False, None, "duration_complete", None),
            ("duration_complete", False, False, False, False, None, "duration_complete", "disabled"),
            ("manual_stop", True, True, True, False, None, "manual_stop", "operator_stop"),
            ("duration_complete", True, True, True, False, None, "duration_complete", "operator_stop"),
            ("duration_complete", False, False, True, True, None, "duration_complete", "unsupported_trial"),
            ("noise_floor_complete", False, False, True, False, "noise", "noise_floor_complete", "unsupported_trial"),
            ("manual_stop", True, False, True, False, "replay", "task_done", "unsupported_trial"),
        ]:
            self.assertEqual(robot.return_decision(reason, done, stopped, enabled, subtask, kind), (end, skip))
        self.assertEqual(robot.return_decision(None, False, False, True, False, None), (None, "unknown_end_reason"))
        for reason in ("task_done", "manual_stop", "hold_stop:GUI", "quit_requested", "camera_error", "torque_off_stop:x"):
            self.assertEqual(robot.return_decision(reason, False, False, True, False, None), (reason, reason))

    def test_watcher_survives_done_and_stops_after_disarm(self):
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            run = Path(tmp)
            arm = SimpleNamespace(armed=threading.Event(), stop=threading.Event(), command_lock=threading.Lock(),
                                  manual=None)
            arm.armed.set()
            state = Mock(stop_trial=threading.Event())
            done, closing = threading.Event(), threading.Event()
            (run / "done").touch()
            thread = threading.Thread(target=robot.watch_trial,
                                      args=(arm, state, run, lambda: False, closing, done, False))
            thread.start()
            try:
                self.assertTrue(state.stop_trial.wait(2))
                self.assertTrue(done.is_set())
                self.assertFalse(arm.stop.is_set())
                state.request_estop.assert_not_called()
                state.request_quit.assert_not_called()
                arm.armed.clear()
                (run / "stop").touch()
                self.assertTrue(arm.stop.wait(2))
            finally:
                closing.set()
                thread.join(2)
            self.assertFalse(thread.is_alive())
            state.request_quit.assert_called_once()
            state.send_estop.assert_not_called()

    def test_trial_row_saved_before_and_after_return(self):
        for event, exc in (("reached", None), ("stopped", TrialStopped()), ("failed", ValueError("unsafe"))):
            with self.subTest(event=event), tempfile.TemporaryDirectory(dir=HERE) as tmp:
                run = Path(tmp)
                state = Mock(**{k: threading.Event() for k in ("estop_sent", "estop_requested", "quit_requested")})
                arm = Mock(stop=threading.Event())
                def attempt(goal, cfg, result, check_stop):
                    self.assertEqual(goal, GOAL)
                    before = json.loads((run / "trial.json").read_text())
                    self.assertEqual(before["end_reason"], "task_done")
                    self.assertEqual(before["abort_reason"], "manual_stop")
                    self.assertFalse(before["return_home"]["executed"])
                    check_stop()
                    if exc:
                        raise exc
                    result["executed"] = True
                arm.return_to_default.side_effect = attempt
                with contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(ValueError) if event == "failed" else contextlib.nullcontext():
                        robot.finish_trial(arm, run, {"abort_reason": "manual_stop"}, state, CONFIG, True,
                                           False, None, True, lambda: False)
                record = json.loads((run / "trial.json").read_text())["return_home"]
                self.assertEqual(record["stopped"], event == "stopped")
                self.assertEqual(record["executed"], event == "reached")
                self.assertGreater(record["duration_s"], 0)
                self.assertEqual([call.args[0] for call in state.log_event.call_args_list],
                                 ["return_home_started", "return_home_" + event])

    def test_no_safe_route_is_skipped_without_failing_the_trial(self):
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            run = Path(tmp)
            state = Mock(**{k: threading.Event() for k in ("estop_sent", "estop_requested", "quit_requested")})
            arm = Mock(stop=threading.Event())
            arm.return_to_default.side_effect = ReturnPlanError("경로 없음")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                robot.finish_trial(arm, run, {"abort_reason": "duration_complete"}, state, CONFIG, True,
                                   False, None, False, lambda: False)
            record = json.loads((run / "trial.json").read_text())["return_home"]
            self.assertEqual((record["executed"], record["stopped"], record["skipped_reason"]),
                             (False, False, "plan_failed"))
            self.assertIn("현재 자세 유지", out.getvalue())
            self.assertEqual([call.args[0] for call in state.log_event.call_args_list],
                             ["return_home_started", "return_home_skipped"])
