"""Korean voice input and task matching for the main-task trial controls."""

import json
import math
import os
import signal
import subprocess as sp
import threading
import tkinter as tk
from tkinter import ttk

from common import TASKS, VOICE_LOG, VOICE_WORKER


STATES = {
    "off": "꺼짐",
    "stopping": "꺼짐",
    "loading": "모델 불러오는 중 (약 40초)",
    "ready": "준비됨",
    "starting": "녹음 중",
    "recording": "녹음 중",
    "recognizing": "인식 중",
    "discarding": "인식 중",
}


class VoicePanel:
    def __init__(self, panel, parent):
        self.panel = panel
        self.process = None
        self.phase = "off"
        self.trial_active = False
        self.declared_done = False
        self.completion = ""
        self.state_text = tk.StringVar(master=parent, value=STATES[self.phase])
        self.feedback = tk.StringVar(master=parent)
        self.recognized = tk.StringVar(master=parent)
        self.chosen = tk.StringVar(master=parent)
        self.timing = tk.StringVar(master=parent)
        self.text = tk.StringVar(master=parent)

        style = ttk.Style(parent)
        style.configure("Voice.Go.TButton", font=("Noto Sans CJK KR", 15, "bold"), padding=(18, 8))
        style.configure("VoiceSelected.TLabel", background="#cee9e5", foreground="#142c3c",
                        font=("Noto Sans CJK KR", 10, "bold"))
        style.configure("VoiceSelected.Horizontal.TProgressbar", background="#08746d")

        top = ttk.Frame(parent)
        top.pack(fill="x")
        self.toggle = ttk.Button(top, text="음성 인식 켜기", command=self.toggle_worker)
        self.toggle.pack(side="left")
        ttk.Label(top, textvariable=self.state_text, font=("Noto Sans CJK KR", 12, "bold")).pack(
            side="left", padx=12
        )

        actions = ttk.Frame(parent)
        actions.pack(fill="x", pady=(8, 6))
        self.talk = ttk.Button(actions, text="말하기", style="Voice.Go.TButton", command=self.toggle_recording)
        self.talk.pack(side="left")
        self.cancel = ttk.Button(actions, text="취소", command=self.cancel_recording)
        self.cancel.pack(side="left", padx=(6, 20))
        self.done = ttk.Button(actions, text="작업 완료", style="Voice.Go.TButton", command=self.finish_task)
        self.done.pack(side="left")
        self.stop = ttk.Button(actions, text="시험 정지  Esc", style="Stop.TButton", command=panel.stop)
        self.stop.pack(side="left", padx=6)

        row = ttk.Frame(parent)
        row.pack(fill="x")
        ttk.Label(row, text="직접 입력").pack(side="left", padx=(0, 8))
        self.entry = ttk.Entry(row, textvariable=self.text)
        self.entry.pack(side="left", fill="x", expand=True)
        self.entry.bind("<Return>", self.submit_text)
        self.send = ttk.Button(row, text="보내기", command=self.submit_text)
        self.send.pack(side="left", padx=(6, 0))

        ttk.Label(parent, textvariable=self.feedback, foreground="#ae413a", wraplength=810).pack(anchor="w")
        result = ttk.LabelFrame(parent, text="인식 결과", padding=(10, 4))
        result.pack(fill="x", pady=(3, 7))
        ttk.Label(result, text="인식된 한국어", foreground="#4d6572").pack(anchor="w")
        ttk.Label(result, textvariable=self.recognized, wraplength=810).pack(anchor="w")
        ttk.Label(result, textvariable=self.chosen, font=("Noto Sans CJK KR", 16, "bold"), wraplength=810).pack(
            anchor="w"
        )
        ttk.Label(result, textvariable=self.timing, foreground="#4d6572").pack(anchor="w")
        scores = ttk.Frame(result)
        scores.pack(fill="x", pady=(4, 0))
        scores.columnconfigure(1, weight=1)
        self.rows = []
        for i, task in enumerate(TASKS):
            label = ttk.Label(scores, text=task)
            bar = ttk.Progressbar(scores, mode="determinate", maximum=1)
            percent = ttk.Label(scores, text="–", width=8, anchor="e")
            label.grid(row=i, column=0, sticky="ew")
            bar.grid(row=i, column=1, sticky="ew", padx=10)
            percent.grid(row=i, column=2, sticky="ew")
            self.rows.append((label, bar, percent))

        tools = ttk.Frame(parent)
        tools.pack(fill="x")
        ttk.Button(tools, text="체크포인트 · 시험 설정", command=lambda: panel.tabs.select(panel.work)).pack(
            side="left", padx=(0, 7)
        )
        self.server = ttk.Button(tools, text="서버 시작", command=lambda: panel.server_command("server-start"))
        self.server.pack(side="left", padx=(0, 7))
        ttk.Button(tools, text="카메라 창", command=panel.open_camera_window).pack(side="left")
        ttk.Label(parent, textvariable=panel.status).pack(anchor="w", pady=(5, 0))
        ttk.Label(parent, textvariable=panel.server_text, foreground="#4d6572").pack(anchor="w")
        ttk.Label(parent, textvariable=panel.station_text, foreground="#4d6572").pack(anchor="w")
        self._armstrong_remote(parent)  # ARMSTRONG-REMOTE (dashboard mic button)

    # ARMSTRONG-REMOTE: the exhibition dashboard (/mnt/ssd/sy) presses 말하기 / 말하기 끝 through a
    # local socket (this user only). Commands run the panel's own handlers on the Tk thread, so all
    # existing checks apply. Any failure here only disables the remote; the panel works as before.
    # Undo: /mnt/ssd/sy/bridge/uninstall_panel_remote.sh
    def _armstrong_remote(self, widget):
        import queue
        import socket
        self._remote_cmds = queue.Queue()
        try:
            runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
            path = os.path.join(runtime, "armstrong-voice.sock")
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            os.chmod(path, 0o600)
            server.listen(4)
        except OSError as exc:
            self.panel.append(f"대시보드 마이크 버튼 비활성 · {exc}")
            return

        def serve():
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                with conn:
                    try:
                        conn.settimeout(2)
                        command = conn.recv(64).decode("ascii", "replace").strip()
                        if command in ("start", "stop", "cancel", "done", "bringup", "estop"):
                            self._remote_cmds.put(command)
                            conn.sendall(b"ok\n")
                        else:
                            conn.sendall(b"unknown\n")
                    except OSError:
                        pass

        threading.Thread(target=serve, daemon=True, name="armstrong-remote").start()

        def poll():
            try:
                while True:
                    command = self._remote_cmds.get_nowait()
                    if command == "start" and self.phase == "ready":
                        self.toggle_recording()
                    elif command == "stop" and self.phase == "recording":
                        self.toggle_recording()
                    elif command == "cancel":
                        self.cancel_recording()
                    elif command == "done":
                        self.finish_task()  # same as the 작업 완료 button (it checks can_finish_task)
                    elif command == "estop":
                        # Same as the panel's own Esc key: stop the running/queued trial where it is.
                        if self.phase == "recording":
                            self.cancel_recording()
                        if self.panel.op == "trial" or self.panel.station_queue:
                            self.panel.stop()
                    elif command == "bringup":
                        # Turn on what is still off, with the panel's own buttons' handlers. None of these
                        # moves the arm: the station connects cameras + CAN feedback with arm commands blocked.
                        if self.process is None:
                            self.toggle_worker()                          # 음성 인식 켜기
                        if self.panel.station is None:
                            self.panel.station_connect(quiet=True)        # 카메라·로봇 연결
                        if self.panel.server_phase in ("off", "failed") and self.panel.proc is None:
                            self.panel.server_command("server-start")     # GR00T TensorRT 서버 시작
            except queue.Empty:
                pass
            except Exception as exc:  # never let the remote disturb the panel
                self.panel.append(f"대시보드 마이크 버튼 오류 · {exc}")
            if not self.panel.closing:
                widget.after(20, poll)

        widget.after(20, poll)

    def toggle_worker(self):
        if self.phase == "stopping" or self.panel.closing:
            return
        self.feedback.set("")
        if self.process is not None:
            self.shutdown()
            return
        try:
            with VOICE_LOG.open("a", encoding="utf-8") as log:
                process = sp.Popen(
                    [str(VOICE_WORKER)], stdin=sp.PIPE, stdout=sp.PIPE, stderr=log,
                    text=True, encoding="utf-8", errors="replace", bufsize=1, start_new_session=True,
                )
        except OSError as exc:
            self.feedback.set("음성 인식을 시작할 수 없습니다")
            self.panel.append(f"음성 인식 시작 오류 · {exc}")
            return
        self.process = process
        self.phase = "loading"
        self.completion = ""

        def drain():
            with process.stdout:
                for line in process.stdout:
                    self.panel.messages.put(("voice", line))
            self.panel.messages.put(("voice-end", process.wait()))

        threading.Thread(target=drain, daemon=True).start()
        self.refresh()

    def shutdown(self, *, immediate=False):
        process = self.process
        if process is None:
            return
        if self.phase != "stopping":
            self.phase = "stopping"
            self.completion = ""
            try:
                process.stdin.close()
            except OSError:
                pass
            if not immediate:
                self.panel.root.after(2500, self.terminate_worker, process, signal.SIGTERM)
                self.panel.root.after(3500, self.terminate_worker, process, signal.SIGKILL)
                self.refresh()
        if immediate:
            # The root may be destroyed before a delayed callback can run.
            self.terminate_worker(process, signal.SIGKILL)

    def terminate_worker(self, process, sig):
        if self.process is process and process.poll() is None:
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                pass

    def worker_ended(self, code):
        unexpected = self.phase != "stopping"
        if self.process is not None:
            try:
                self.process.stdin.close()
            except OSError:
                pass
        self.process = None
        self.phase = "off"
        if unexpected:
            reason = f"음성 인식 종료 (코드 {code}) · 음성 로그 확인"
            if not self.feedback.get():
                self.feedback.set(reason)
            self.panel.append(reason)

    def send_op(self, op, **data):
        try:
            pipe = self.process.stdin
            pipe.write(json.dumps({"op": op, **data}, ensure_ascii=False) + "\n")
            pipe.flush()
        except (OSError, ValueError) as exc:
            self.panel.append(f"음성 인식 명령 전송 오류 · {exc}")
            self.shutdown()
            self.feedback.set("음성 인식에 명령을 보낼 수 없습니다")
            return False
        self.feedback.set("")
        self.completion = ""
        return True

    def toggle_recording(self):
        if self.phase not in ("ready", "recording") or not self.panel.can_start_trial():
            return
        op, next_phase = ("stop", "recognizing") if self.phase == "recording" else ("start", "starting")
        if self.send_op(op):
            self.phase = next_phase
            self.refresh()

    def cancel_recording(self):
        if self.phase == "recording" and self.send_op("cancel"):
            self.phase = "ready"
            self.refresh()

    def submit_text(self, _event=None):
        if self.phase != "ready" or not self.panel.can_start_trial():
            return
        text = self.text.get().strip()
        if text and self.send_op("text", text=text):
            self.text.set("")
            self.phase = "recognizing"
            self.refresh()

    def handle_line(self, line):
        event = None
        try:
            item = json.loads(line)
            event = item["event"]
            if event == "result":
                ko, command = item["ko"], item["command"]
                probs = item["probs"]
                p, asr, match = item["p"], item["asr_s"], item["match_s"]
                if (not isinstance(probs, list) or len(probs) != len(TASKS)
                        or not all(type(score) in (int, float) and 0 <= score <= 1 for score in [p, *probs])
                        or not all(type(sec) in (int, float) and sec >= 0 and math.isfinite(sec)
                                   for sec in (asr, match))
                        or type(item["index"]) is not int or type(item["override"]) is not bool):
                    raise ValueError("점수 또는 처리 시간 형식 오류")
                for value in (ko, command):
                    if not isinstance(value, str):
                        raise ValueError("지시문 형식 오류")
                    value.encode("utf-8")
            elif event in ("empty", "error"):
                reason = item["reason" if event == "empty" else "message"]
                if not isinstance(reason, str):
                    raise ValueError("오류 메시지 형식 오류")
                reason.encode("utf-8")
            elif event not in ("ready", "recording"):
                raise ValueError("알 수 없는 이벤트")
        except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
            self.panel.append(f"잘못된 음성 응답 · {line[:240].strip()!r}")
            if event in ("result", "empty", "error") and self.phase == "recognizing":
                self.phase = "ready"
                self.feedback.set("다시 말해 주세요 · 음성 응답 형식 오류")
            elif event in ("result", "empty", "error") and self.phase == "discarding":
                self.phase = "ready"
            return

        if event == "ready" and self.phase == "loading":
            self.phase = "ready"
        elif event == "recording" and self.phase == "starting":
            self.phase = "recording"
        elif event in ("result", "empty", "error") and self.phase == "discarding":
            self.phase = "ready"
        elif event == "result" and self.phase == "recognizing":
            self.phase = "ready"
            self.recognized.set(ko)
            self.chosen.set(command)
            correction = " (키워드 보정)" if item["override"] else ""
            self.timing.set(f"선택 {p:.1%} · 음성 인식 {asr:.2f}초 · 지시 매칭 {match:.2f}초{correction}")
            for task, score, (label, bar, percent) in zip(TASKS, probs, self.rows):
                selected = task == command
                label_style = "VoiceSelected.TLabel" if selected else "TLabel"
                label.configure(style=label_style)
                percent.configure(text=f"{score:.1%}", style=label_style)
                bar.configure(value=score, style="VoiceSelected.Horizontal.TProgressbar" if selected
                              else "Horizontal.TProgressbar")
            if command not in TASKS:
                self.feedback.set("등록되지 않은 작업 지시입니다")
            elif self.panel.start_voice_trial(command):
                self.trial_active = True
                self.declared_done = False
            else:
                self.feedback.set("지금은 시험을 시작할 수 없습니다")
        elif event in ("empty", "error") and self.phase not in ("off", "stopping"):
            if self.phase != "loading":
                self.phase = "ready"
            self.feedback.set(reason if reason.startswith("다시") else f"다시 말해 주세요 · {reason}")

    def finish_task(self):
        self.panel.finish_task()

    def trial_ended(self, code):
        if self.trial_active:
            self.trial_active = False
            self.completion = ("완료 · 다음 음성 대기" if self.declared_done and code == 0
                               else "시험 종료 · 다음 음성 대기")
            self.declared_done = False

    def refresh(self):
        running = self.panel.op == "trial" or bool(self.panel.station_queue)
        if running:
            if self.phase in ("starting", "recording") and self.send_op("cancel"):
                self.phase = "ready"
            elif self.phase == "recognizing":
                # Consume the outstanding reply so an earlier request cannot start a later trial.
                self.phase = "discarding"
        eligible = not running and self.phase in ("ready", "recording") and self.panel.can_start_trial()
        recording = self.phase in ("starting", "recording")
        self.talk.configure(text="말하기 끝" if recording else "말하기")
        enabled = self.process is not None and self.phase != "stopping"
        self.toggle.configure(text="음성 인식 끄기" if enabled else "음성 인식 켜기")
        state = STATES[self.phase]
        if self.panel.trial_phase in ("finishing", "returning"):
            state = "복귀 중"
        elif self.trial_active:
            state = "정지 중" if self.panel.trial_returns and self.panel.trial_phase == "stopping" else "실행 중"
        elif self.completion and self.phase in ("off", "ready"):
            state = self.completion
        self.state_text.set(state)
        for button, allowed in (
            (self.toggle, self.phase != "stopping" and not self.panel.closing),
            (self.talk, eligible),
            (self.cancel, self.phase == "recording" and not running),
            (self.entry, eligible and not recording),
            (self.send, eligible and not recording),
            (self.done, self.panel.can_finish_task()),
            (self.stop, running),
            (self.server, not self.panel.server_start_btn.instate(["disabled"])),
        ):
            button.state(["!disabled" if allowed else "disabled"])
