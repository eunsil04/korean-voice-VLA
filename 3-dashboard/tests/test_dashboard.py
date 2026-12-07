#!/usr/bin/env python3
"""Unit tests for the dashboard's state logic (no robot, no network). python3 tests/test_dashboard.py"""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

import sources  # noqa: E402
from dashboard import VoiceState  # noqa: E402
from tasks import describe  # noqa: E402

JOB = "a" * 32


def make_bench(root, trial_files):
    bench = Path(root)
    run = bench / "reports" / JOB / "trial-1"
    run.mkdir(parents=True)
    (bench / "active.json").write_text(json.dumps({"id": JOB, "step": 20000, "last_trial": "trial-1"}))
    for name, content in trial_files.items():
        path = run / name
        path.write_text(content if isinstance(content, str) else json.dumps(content))
    return bench, run


SETTINGS = {"task": "Put the barley tea bottle in the box", "timestamp": time.time() - 5, "label": "checkpoint-20000"}


def ev(name):
    return json.dumps({"event": name}) + "\n"


class TrialTests(unittest.TestCase):
    def poll(self, files):
        with tempfile.TemporaryDirectory() as d:
            bench, _ = make_bench(d, files)
            return sources.TrialWatcher(bench).poll()

    def test_preparing(self):
        t = self.poll({"settings.json": SETTINGS})
        self.assertEqual((t["phase"], t["ended"]), ("preparing", False))

    def test_phases(self):
        self.assertEqual(self.poll({"settings.json": SETTINGS, "events.jsonl": ev("standby_confirmed")})["phase"], "start_pose")
        t = self.poll({"settings.json": SETTINGS, "events.jsonl": ev("zero_pose_started") + ev("zero_pose_reached"),
                       "requests.jsonl": "{}\n{}\n{}\n"})
        self.assertEqual((t["phase"], t["requests"]), ("control", 3))
        self.assertEqual(self.poll({"settings.json": SETTINGS, "events.jsonl": ev("zero_pose_reached"), "done": ""})["phase"],
                         "done_signal")
        self.assertEqual(self.poll({"settings.json": SETTINGS,
                                    "events.jsonl": ev("zero_pose_reached") + ev("return_home_started")})["phase"], "returning")

    def test_outcomes(self):
        cases = [
            ({"end_reason": "task_done", "abort_reason": "manual_stop"}, ("completed", "operator_done")),
            ({"end_reason": "hold_stop:GUI", "abort_reason": "hold_stop:GUI"}, ("stopped", "operator_stop")),
            ({"abort_reason": "duration_complete"}, ("completed", "time_limit")),
            ({"abort_reason": "OpenCVCamera(4) read thread is not running."}, ("error", "error")),
            ({"end_reason": "task_done", "emergency_stop": True}, ("stopped", "emergency_stop")),
        ]
        for trial, expected in cases:
            t = self.poll({"settings.json": SETTINGS, "trial.json": dict(trial, success=None)})
            self.assertEqual((t["outcome"], t["phase"]), expected, trial)
            self.assertIsNone(t["success"])  # the system never judges success itself

    def test_no_active_job(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(sources.TrialWatcher(d).poll())


class VoiceTests(unittest.TestCase):
    def test_voice_command_flow(self):
        v, t = VoiceState("다시 한 번 말씀해주세요"), 100.0
        v.on_tap({"k": "hb", "pid": 1, "ready": True}, t)
        v.on_tap({"k": "op", "pid": 1, "op": "start"}, t)
        v.on_tap({"k": "ev", "pid": 1, "event": "recording"}, t)
        self.assertEqual(v.phase, "listening")
        v.on_tap({"k": "op", "pid": 1, "op": "stop"}, t + 2)
        self.assertEqual((v.phase, v.stages["mic"]["state"], v.stages["asr"]["state"]), ("processing", "done", "active"))
        v.on_tap({"k": "asr", "pid": 1, "ko": "보리차를 상자에 넣어줘", "asr_s": 1.3}, t + 3.3)
        self.assertEqual((v.ko, v.stages["match"]["state"]), ("보리차를 상자에 넣어줘", "active"))
        v.on_tap({"k": "ev", "pid": 1, "event": "result", "ko": "보리차를 상자에 넣어줘",
                  "command": "Put the barley tea bottle in the box", "p": 0.97, "asr_s": 1.3, "match_s": 0.2}, t + 3.5)
        self.assertEqual((v.phase, v.stages["vla"]["state"], v.awaiting), ("idle", "active", True))
        v.on_trial_started({"id": "trial-1", "task": "Put the barley tea bottle in the box", "started": t + 4}, t + 4)
        self.assertEqual((v.stages["vla"]["state"], v.history[-1]["status"]), ("done", "running"))
        v.on_trial_ended({"id": "trial-1", "outcome": "completed"})
        self.assertEqual(v.history[-1]["status"], "completed")

    def test_rejected_and_not_started(self):
        v = VoiceState("다시 한 번 말씀해주세요")
        v.on_tap({"k": "op", "pid": 1, "op": "text"}, 0)
        v.on_tap({"k": "ev", "pid": 1, "event": "empty", "reason": "다시 한 번 말씀해주세요"}, 0.2)
        self.assertEqual((v.stages["match"]["state"], v.history[-1]["status"]), ("error", "rejected"))
        v.on_tap({"k": "op", "pid": 1, "op": "text"}, 1)
        v.on_tap({"k": "ev", "pid": 1, "event": "result", "ko": "콜라", "command": "Put the cola can in the box",
                  "p": 0.9, "asr_s": 0.0, "match_s": 0.2}, 1.2)
        v.tick(20.0, {"pid": 1})
        self.assertEqual((v.stages["vla"]["state"], v.history[-1]["status"]), ("error", "not_started"))

    def test_panel_trial_without_voice(self):
        v = VoiceState("x")
        v.on_trial_started({"id": "trial-9", "task": "Put the tape in the box", "started": 5}, 5)
        self.assertEqual((v.input, v.en, v.stages["asr"]["state"]), ("panel", "Put the tape in the box", "skipped"))

    def test_mic_status(self):
        v = VoiceState("x")
        self.assertEqual(v.mic_status(0, None), "off")
        self.assertEqual(v.mic_status(0, {"pid": 5, "tapped": False}), "unlinked")
        self.assertEqual(v.mic_status(0, {"pid": 5, "tapped": True}), "tap_silent")
        v.on_tap({"k": "hb", "pid": 5, "ready": False}, 0)
        self.assertEqual(v.mic_status(0.5, {"pid": 5, "tapped": True}), "loading")
        v.on_tap({"k": "hb", "pid": 5, "ready": True, "rec": True}, 1)
        self.assertEqual(v.mic_status(1.5, {"pid": 5, "tapped": True}), "listening")

    def test_log_fallback(self):
        tail_items = [{"kind": "match", "ko": "테이프를 상자에 정리해 줘.", "asr_s": 1.3, "match_s": 0.19, "rejected": None}]
        v = VoiceState("x")
        v.on_log(tail_items[0], 0)
        self.assertEqual((v.ko, v.stages["match"]["state"], v.awaiting), ("테이프를 상자에 정리해 줘.", "done", True))


class MiscTests(unittest.TestCase):
    def test_log_parse(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "voice.log"
            path.write_text("old line\n")
            tail = sources.VoiceLogTail(path)
            self.assertEqual(tail.poll(), [])  # history is not replayed as live
            with path.open("a") as f:
                f.write("[match] KO: 껌통을 서랍장 아래에다 정리해줄래? (ASR 1.482s, match 0.197s) -> rejected: drawer is only for chocolate\n")
                f.write("[match] KO: 보리차를 상자에 옮겨줘. (ASR 1.233s, match 0.191s)\n")
            items = tail.poll()
            self.assertEqual(items[0]["rejected"], "drawer is only for chocolate")
            self.assertEqual((items[1]["ko"], items[1]["rejected"]), ("보리차를 상자에 옮겨줘.", None))

    def test_crop_box(self):
        self.assertEqual(sources.crop_box(640, 480), (0, 27, 256, 230))

    def test_describe(self):
        d = describe("Put all the chocolate bars in the upper drawer")
        self.assertEqual((d["task"]["en"], d["object"]["ko"], d["destination"]["ko"]),
                         ("Drawer Manipulation", "초콜릿", "위 서랍"))
        d = describe("Put the barley tea bottle in the box")
        self.assertEqual((d["task"]["en"], d["object"]["ko"], d["destination"]["ko"]), ("Pick & Place", "보리차", "상자"))
        self.assertFalse(describe("wave hello")["parsed"])
        self.assertIsNone(describe(""))


if __name__ == "__main__":
    unittest.main(verbosity=1)
