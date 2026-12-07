"""Tk controls for manually choosing the language input during a physical trial."""

import json
import tkinter as tk
from tkinter import messagebox, ttk

from common import TASKS
from subtasks import instructions, save_instructions, training_instructions


class InstructionPanel:
    def __init__(self, panel, parent):
        self.panel = panel
        self.main = panel.task
        # The panel calls load() with the saved sub_task settings whenever this experiment is shown.
        self.selected = tk.StringVar(value="")
        self.slot = ()
        self.applied = tk.StringVar(value="시험 시작 전")
        self.sequence = 0
        self.stopping = False
        self.buttons = []
        top = ttk.Frame(parent)
        top.pack(fill="x")
        ttk.Label(top, text="메인 작업", font=("Noto Sans CJK KR", 12, "bold")).pack(side="left")
        self.edit = ttk.Button(top, text="버튼 문구 편집", command=self.edit_text)
        self.edit.pack(side="right")
        self.combo = ttk.Combobox(parent, textvariable=self.main, values=TASKS, state="readonly", font=("Noto Sans CJK KR", 13))
        self.combo.pack(fill="x", pady=(5, 10))
        self.combo.bind("<<ComboboxSelected>>", self.change_main)
        ttk.Label(parent, text="팔의 동작을 보고 다음 하위 지시를 누르세요. 이전 단계로 돌아가거나 단계를 건너뛸 수 있습니다.").pack(anchor="w")
        self.choices = ttk.Frame(parent)
        self.choices.pack(fill="x", pady=(5, 10))
        display = ttk.Frame(parent)
        display.pack(fill="x")
        for index, (label, var) in enumerate((("선택한 지시", self.selected), ("마지막 적용 지시", self.applied))):
            ttk.Label(display, text=label, foreground="#4d6572").grid(row=index, column=0, sticky="w", padx=(0, 16))
            ttk.Label(display, textvariable=var, font=("Noto Sans CJK KR", 12, "bold"), wraplength=680).grid(row=index, column=1, sticky="w")
        ttk.Separator(parent).pack(fill="x", pady=10)
        row = ttk.Frame(parent)
        row.pack(fill="x")
        self.start = ttk.Button(row, text="실기 시험 시작", style="Go.TButton", command=panel.trial)
        self.stop = ttk.Button(row, text="시험 정지  Esc", style="Stop.TButton", command=panel.stop)
        self.server = ttk.Button(row, text="서버 시작", command=lambda: panel.server_command("server-start"))
        self.configure = ttk.Button(row, text="체크포인트 · 시험 설정", command=lambda: panel.tabs.select(panel.work))
        self.cameras = ttk.Button(row, text="카메라 창", command=lambda: panel.open_camera_window())
        for btn in (self.configure, self.server, self.start, self.stop, self.cameras):
            btn.pack(side="left", padx=(0, 7))
        ttk.Label(parent, textvariable=panel.status, foreground="#142c3c").pack(anchor="w", pady=(7, 0))
        ttk.Label(parent, textvariable=panel.server_text, foreground="#4d6572").pack(anchor="w")
        ttk.Label(parent, textvariable=panel.station_text, foreground="#4d6572").pack(anchor="w")

    def load(self, cfg):
        """Restore the saved main task and button selection of the sub_task experiment."""
        if self.main.get() not in TASKS:
            self.main.set(TASKS[0])
        self.selected.set(cfg.get("instruction", ""))
        self.slot = tuple(cfg.get("instruction_slot", ()))
        self.applied.set("시험 시작 전")
        self.sequence = 0
        self.stopping = False
        self.render()

    def change_main(self, _event=None):
        self.selected.set("")
        self.applied.set("시험 시작 전")
        self.render()

    def render(self):
        for child in self.choices.winfo_children():
            child.destroy()
        self.buttons.clear()
        groups = instructions(self.main.get())
        texts = [text for options in groups.values() for text in options]
        if self.selected.get() not in texts:
            self.selected.set(texts[0])
        for group, options in groups.items():
            box = ttk.LabelFrame(self.choices, text=group, padding=(8, 3, 8, 7))
            box.pack(side="left", fill="both", expand=True, padx=(0, 5))
            for idx, text in enumerate(options, 1):
                slot = (group, idx)
                btn = ttk.Button(box, text=f"{idx}   {text}", command=lambda s=text, k=slot: self.choose(s, k))
                btn.instruction_slot = slot
                btn.pack(fill="x", pady=2)
                self.buttons.append((text, btn))
        matches = [btn.instruction_slot for text, btn in self.buttons if text == self.selected.get()]
        if self.slot not in matches:
            self.slot = matches[0]
        self.highlight()

    def highlight(self):
        for _, btn in self.buttons:
            btn.configure(style="Go.TButton" if btn.instruction_slot == self.slot else "TButton")

    def choose(self, text, slot):
        if self.stopping:
            return
        if text == self.selected.get():
            self.slot = slot
            self.highlight()
            return
        if self.panel.op == "trial":
            seq = self.sequence + 1
            try:
                pipe = self.panel.proc.stdin
                pipe.write(json.dumps({"op": "select", "seq": seq, "text": text}) + "\n")
                pipe.flush()
            except (OSError, ValueError):
                self.panel.append("시험이 종료되어 지시를 전달할 수 없습니다.")
                return
            self.sequence = seq
        else:
            self.applied.set("시험 시작 전")
        self.selected.set(text)
        self.slot = slot
        self.highlight()

    def started(self):
        self.sequence = 0
        self.stopping = False
        self.applied.set("첫 명령 대기 중")

    def finished(self):
        if self.applied.get() == "첫 명령 대기 중":
            self.applied.set("시험 종료 · 전송된 명령 없음")

    def acknowledge(self, line):
        item = json.loads(line.removeprefix("SUBTASK_APPLIED "))
        self.applied.set(item["text"])
        self.panel.append(f"첫 명령 전송 · {item['text']}")

    def refresh(self):
        running = self.panel.op == "trial"
        self.combo.configure(state="disabled" if running else "readonly")
        self.edit.state(["disabled" if running else "!disabled"])
        self.stopping = running and self.stopping
        for _, btn in self.buttons:
            btn.state(["disabled" if self.stopping else "!disabled"])
        for local, original in ((self.start, self.panel.trial_btn), (self.stop, self.panel.stop_btn),
                                (self.server, self.panel.server_start_btn)):
            local.state(["disabled" if original.instate(["disabled"]) else "!disabled"])

    def edit_text(self):
        main = self.main.get()
        window = tk.Toplevel(self.panel.root)
        window.title("하위 지시 버튼 편집")
        window.transient(self.panel.root)
        window.grab_set()
        area = ttk.Frame(window, padding=14)
        area.pack(fill="both", expand=True)
        ttk.Label(area, text=main, font=("Noto Sans CJK KR", 12, "bold")).pack(anchor="w")
        fields = {}
        defaults = training_instructions(main)
        for group, options in instructions(main).items():
            ttk.Label(area, text=group).pack(anchor="w", pady=(7, 1))
            fields[group] = []
            for text in options:
                var = tk.StringVar(value=text)
                ttk.Entry(area, textvariable=var, width=56).pack(fill="x", pady=2)
                fields[group].append(var)

        def restore():
            for group, variables in fields.items():
                for var, text in zip(variables, defaults[group]):
                    var.set(text)

        def apply():
            values = {group: [v.get().strip() for v in variables] for group, variables in fields.items()}
            if any(not text or len(text) > 512 for options in values.values() for text in options):
                messagebox.showerror("지시문 확인", "각 버튼에 1~512자의 지시문을 입력하세요.", parent=window)
                return
            save_instructions(main, values)
            self.render()
            window.destroy()

        actions = ttk.Frame(area)
        actions.pack(fill="x", pady=(10, 0))
        ttk.Button(actions, text="학습 문구 복원", command=restore).pack(side="left")
        ttk.Button(actions, text="저장", command=apply, style="Go.TButton").pack(side="right")
        ttk.Button(actions, text="취소", command=window.destroy).pack(side="right", padx=6)
