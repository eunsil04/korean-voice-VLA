"""Panel and workflow signal tests without Tk windows or subprocesses."""
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "piper_bench"))
from app import Panel
from voice_panel import VoicePanel
from workflow import monitor_trial


class WorkflowTests(unittest.TestCase):
    def test_done_keeps_listening_until_stop_or_eof(self):
        for explicit_stop in (False, True):
            with self.subTest(explicit_stop=explicit_stop), tempfile.TemporaryDirectory(dir=HERE) as tmp:
                run = Path(tmp)

                def lines():
                    yield "done\n"
                    self.assertTrue((run / "done").exists())
                    self.assertFalse((run / "stop").exists())
                    yield "done\n"
                    if explicit_stop:
                        yield "stop\n"
                        self.fail("reading continued after stop")
                monitor_trial(lines(), run)
                self.assertTrue((run / "stop").exists())

    def test_stop_and_eof_without_done(self):
        for line in ("stop\n", ""):
            with tempfile.TemporaryDirectory(dir=HERE) as tmp:
                run = Path(tmp)
                monitor_trial(io.StringIO(line), run)
                self.assertTrue((run / "stop").exists())
                self.assertFalse((run / "done").exists())


class PanelTests(unittest.TestCase):
    def setUp(self):
        self.panel = object.__new__(Panel)
        self.panel.op = "trial"
        self.panel.trial_phase = "running"
        self.panel.trial_returns = True
        self.panel.station_queue = None
        self.panel.proc = SimpleNamespace(stdin=io.StringIO(), poll=lambda: None)
        self.panel.p = SimpleNamespace(subtask=False)
        self.panel.refresh = Mock()
        self.panel.status = Mock()
        self.voice = object.__new__(VoicePanel)
        self.voice.panel = self.panel
        self.voice.trial_active = True
        self.voice.declared_done = False
        self.panel.voice = self.voice

    def test_done_then_esc(self):
        self.voice.finish_task()
        self.assertFalse(self.panel.can_finish_task())
        self.voice.finish_task()
        self.assertEqual(self.panel.proc.stdin.getvalue(), "done\n")
        self.panel.stop()
        self.assertEqual(self.panel.proc.stdin.getvalue(), "done\nstop\n")

    def test_disabled_return_holds_in_place(self):
        self.panel.trial_returns = False
        self.voice.finish_task()
        self.assertEqual(self.panel.proc.stdin.getvalue(), "stop\n")
        self.voice.trial_ended(0)
        self.assertEqual(self.voice.completion, "완료 · 다음 음성 대기")

    def test_voice_state_during_automatic_return(self):
        self.panel.trial_phase = "returning"
        self.panel.closing = False
        self.panel.server_start_btn = Mock()
        self.voice.phase = "ready"
        self.voice.process = object()
        for name in ("state_text", "toggle", "talk", "cancel", "entry", "send", "done", "stop", "server"):
            setattr(self.voice, name, Mock())
        self.voice.refresh()
        self.voice.state_text.set.assert_called_with("복귀 중")
        self.voice.done.state.assert_called_with(["disabled"])
        self.voice.stop.state.assert_called_with(["!disabled"])
