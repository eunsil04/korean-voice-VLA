"""Tk tab of the control-scheme experiment: four execution schemes, one task, one checkpoint.

Trials go through the panel (Panel.run_request), so Esc, the header stop button, the
camera/robot station and the arm-command badge behave as in any trial. Results are
written to the experiment folder (control_experiment.py). Unlike the result buttons of
the checkpoint tab, nothing here deletes the checkpoint, so all trials use one engine.
"""

import queue
import subprocess as sp
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

import control_experiment as ce
from common import HERE, read, validate_speed_percent

NAVY = "#142c3c"
TEAL = "#08746d"
MUTED = "#4d6572"
WARN = "#ae413a"
FONT = "Noto Sans CJK KR"
COLORS = {"A": "#4d6572", "A+B": "#1f6aa5", "A+C": "#9a6100", "A+B+C": TEAL}
KIND_TEXT = {"main": "본 시행", "pilot": "파일럿", "noise": "정지 잡음", "replay": "재생"}
ANALYSIS = HERE / "analyze_control_experiment.py"


class ExperimentPanel:
    def __init__(self, panel, parent):
        self.panel = panel
        self.exp = None
        self.folders = []
        self.running = None  # launched request that has not ended yet
        self.pending = None  # ended run waiting to be recorded
        self.analysis = None
        self.analysis_lines = queue.Queue()
        self.view_key = None
        self.source_rows = {}
        self.choice = tk.StringVar()
        self.info = tk.StringVar()
        self.state_text = tk.StringVar()
        self.next_title = tk.StringVar()
        self.next_detail = tk.StringVar()
        self.position = tk.StringVar()
        self.cond_name = tk.StringVar()
        self.cond_detail = tk.StringVar()
        self.pilot_cond = tk.StringVar(value=ce.CONDITIONS[0])
        self.noise_text = tk.StringVar()
        self.plan_text = tk.StringVar()
        self.replay_title = tk.StringVar()
        self.replay_detail = tk.StringVar()
        self.score_title = tk.StringVar(value="시행이 끝나면 여기서 기록합니다")
        self.score_detail = tk.StringVar()
        self.stage = tk.IntVar(value=-1)
        self.failure = tk.StringVar()
        self.note = tk.StringVar()
        self.redo_reason = tk.StringVar()
        self.build(parent)
        self.load(None)

    # ----------------------------------------------------------------- layout
    def build(self, parent):
        parent.columnconfigure(0, weight=0)
        parent.columnconfigure(1, weight=1)
        parent.rowconfigure(2, weight=1)
        bar = ttk.Frame(parent)
        bar.grid(row=0, column=0, columnspan=2, sticky="ew")
        ttk.Label(bar, text="제어 방안 실험", font=(FONT, 13, "bold")).pack(side="left")
        self.combo = ttk.Combobox(bar, textvariable=self.choice, state="readonly", width=46)
        self.combo.pack(side="left", padx=(10, 6))
        self.combo.bind("<<ComboboxSelected>>", self.select)
        self.new_btn = ttk.Button(bar, text="새 실험", command=self.new_experiment)
        self.new_btn.pack(side="left")
        self.analysis_btn = ttk.Button(bar, text="분석 실행", command=self.run_analysis)
        self.analysis_btn.pack(side="right")
        self.folder_btn = ttk.Button(bar, text="실험 폴더", command=self.open_folder)
        self.folder_btn.pack(side="right", padx=6)
        top = ttk.Frame(parent)
        top.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 6))
        ttk.Label(top, textvariable=self.info, foreground=MUTED, wraplength=1100).pack(anchor="w")
        links = ttk.Frame(top)
        links.pack(fill="x", pady=(3, 0))
        ttk.Label(links, textvariable=self.panel.server_text).pack(side="left")
        self.server_btn = ttk.Button(links, text="서버 시작", command=lambda: self.panel.server_command("server-start"))
        self.server_btn.pack(side="left", padx=(6, 18))
        ttk.Label(links, textvariable=self.panel.station_text).pack(side="left")
        self.link_btn = ttk.Button(links, text="카메라·로봇 연결", command=self.panel.toggle_station)
        self.link_btn.pack(side="left", padx=6)
        self.state_label = ttk.Label(top, textvariable=self.state_text, font=(FONT, 10, "bold"))
        self.state_label.pack(anchor="w", pady=(3, 0))

        left = ttk.Frame(parent)
        left.grid(row=2, column=0, sticky="nsw", padx=(0, 14))
        self.modes = ttk.Notebook(left)
        self.modes.pack(fill="x")
        self.main_tab = ttk.Frame(self.modes, padding=(12, 8))
        self.pilot_tab = ttk.Frame(self.modes, padding=(12, 8))
        self.replay_tab = ttk.Frame(self.modes, padding=(12, 8))
        self.modes.add(self.main_tab, text="  본 실험  ")
        self.modes.add(self.pilot_tab, text="  파일럿 · 정지 잡음  ")
        self.modes.add(self.replay_tab, text="  재생 진동 시험  ")
        self.build_main(self.main_tab)
        self.build_pilot(self.pilot_tab)
        self.build_replay(self.replay_tab)
        self.build_score(left)

        right = ttk.Frame(parent)
        right.grid(row=2, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(3, weight=1)
        ttk.Label(right, text="조건별 결과 (본 시행)", font=(FONT, 11, "bold")).grid(row=0, column=0, sticky="w")
        cols = (("cond", "조건", 150), ("n", "완료", 62), ("k", "성공", 48), ("rate", "성공률", 62),
                ("ci", "95% 구간", 92), ("prog", "평균 진행도", 82), ("redo", "재시행", 52))
        self.summary = ttk.Treeview(right, columns=[c[0] for c in cols], show="headings", height=5, selectmode="none")
        for key, name, width in cols:
            self.summary.heading(key, text=name)
            self.summary.column(key, width=width, anchor="center", stretch=key == "cond")
        self.summary.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(3, 8))
        ttk.Label(right, text="시행 일정", font=(FONT, 11, "bold")).grid(row=2, column=0, sticky="w")
        cols = (("slot", "번호", 46), ("block", "블록", 46), ("pos", "위치", 46), ("rep", "반복", 46),
                ("order", "순서", 46), ("cond", "조건", 70), ("state", "결과", 150))
        self.table = ttk.Treeview(right, columns=[c[0] for c in cols], show="headings", height=9, selectmode="browse")
        for key, name, width in cols:
            self.table.heading(key, text=name)
            self.table.column(key, width=width, anchor="center", stretch=key == "state")
        self.table.tag_configure("next", background="#d8efec")
        self.table.tag_configure("fail", foreground=WARN)
        self.table.tag_configure("redo", foreground="#9a6100")
        self.table.grid(row=3, column=0, sticky="nsew", pady=(3, 4))
        scroll = ttk.Scrollbar(right, orient="vertical", command=self.table.yview)
        scroll.grid(row=3, column=1, sticky="ns", pady=(3, 4))
        self.table.configure(yscrollcommand=scroll.set)
        row = ttk.Frame(right)
        row.grid(row=4, column=0, columnspan=2, sticky="ew")
        self.edit_btn = ttk.Button(row, text="선택한 시행 다시 기록", command=self.edit_selected)
        self.edit_btn.pack(side="left")
        ttk.Label(row, text="기록은 덮어쓰지 않고 새 줄로 남깁니다. 마지막 기록이 집계됩니다.", foreground=MUTED).pack(
            side="left", padx=8)

    def build_main(self, tab):
        ttk.Label(tab, textvariable=self.next_title, font=(FONT, 15, "bold")).pack(anchor="w")
        ttk.Label(tab, textvariable=self.next_detail, foreground=MUTED).pack(anchor="w")
        card = ttk.Frame(tab)
        card.pack(fill="x", pady=(6, 4))
        place = ttk.Frame(card)
        place.pack(side="left", padx=(0, 22))
        ttk.Label(place, text="캔 위치", foreground=MUTED).pack(anchor="w")
        ttk.Label(place, textvariable=self.position, font=(FONT, 26, "bold")).pack(anchor="w")
        cond = ttk.Frame(card)
        cond.pack(side="left", fill="x")
        ttk.Label(cond, text="조건", foreground=MUTED).pack(anchor="w")
        self.cond_label = tk.Label(cond, textvariable=self.cond_name, font=(FONT, 17, "bold"), fg="white",
                                   bg=MUTED, padx=10, pady=2)
        self.cond_label.pack(anchor="w")
        ttk.Label(cond, textvariable=self.cond_detail, foreground=MUTED).pack(anchor="w", pady=(2, 0))
        row = ttk.Frame(tab)
        row.pack(fill="x", pady=(6, 0))
        self.main_btn = ttk.Button(row, text="본 시행 시작", style="Go.TButton", command=self.start_main)
        self.main_btn.pack(side="left")
        self.stop_btns = [ttk.Button(row, text="시험 정지  Esc", style="Stop.TButton", command=self.panel.stop)]
        self.stop_btns[-1].pack(side="left", padx=6)
        ttk.Label(row, text="캔을 넣었거나 더 진행할 수 없으면 정지하세요.", foreground=MUTED).pack(side="left", padx=4)

    def build_pilot(self, tab):
        row = ttk.Frame(tab)
        row.pack(fill="x")
        ttk.Label(row, text="파일럿 조건").pack(side="left")
        ttk.Combobox(row, textvariable=self.pilot_cond, values=ce.CONDITIONS, state="readonly", width=8).pack(
            side="left", padx=6)
        self.pilot_btn = ttk.Button(row, text="파일럿 시행", style="Go.TButton", command=self.start_pilot)
        self.pilot_btn.pack(side="left", padx=(4, 6))
        self.stop_btns.append(ttk.Button(row, text="정지  Esc", style="Stop.TButton", command=self.panel.stop))
        self.stop_btns[-1].pack(side="left")
        ttk.Label(tab, text="파일럿은 집계에 들어가지 않습니다. 기록한 파일럿은 재생 원본으로 쓸 수 있습니다.",
                  foreground=MUTED).pack(anchor="w", pady=(4, 0))
        ttk.Separator(tab).pack(fill="x", pady=8)
        row = ttk.Frame(tab)
        row.pack(fill="x")
        self.noise_btn = ttk.Button(row, text=f"정지 잡음 {ce.NOISE_HOLD_S:g}초 기록", command=self.start_noise)
        self.noise_btn.pack(side="left")
        ttk.Label(row, textvariable=self.noise_text, font=(FONT, 10, "bold")).pack(side="left", padx=8)
        ttk.Label(tab, text="시작 자세에서 정책 명령 없이 힘을 유지한 채 엔코더와 전류만 기록합니다. "
                            "진동 지표의 바닥값이니 세션 시작과 끝에 한 번씩 기록하세요.",
                  foreground=MUTED, wraplength=520).pack(anchor="w", pady=(4, 0))

    def build_replay(self, tab):
        ttk.Label(tab, text=f"재생 원본 · 기록한 시행에서 최대 {ce.MAX_REPLAY_SOURCES}개 (Ctrl로 여러 개)").pack(anchor="w")
        cols = (("run", "시행", 150), ("cond", "조건", 64), ("stage", "단계", 70), ("dur", "길이", 64))
        self.sources = ttk.Treeview(tab, columns=[c[0] for c in cols], show="headings", height=3, selectmode="extended")
        for key, name, width in cols:
            self.sources.heading(key, text=name)
            self.sources.column(key, width=width, anchor="center", stretch=key == "run")
        self.sources.pack(fill="x", pady=(3, 4))
        row = ttk.Frame(tab)
        row.pack(fill="x")
        self.plan_btn = ttk.Button(row, text=f"재생 계획 만들기 · 원본 × 4조건 × {ce.REPLAY_REPS}회", command=self.make_plan)
        self.plan_btn.pack(side="left")
        ttk.Label(row, textvariable=self.plan_text, foreground=MUTED).pack(side="left", padx=8)
        ttk.Separator(tab).pack(fill="x", pady=6)
        ttk.Label(tab, textvariable=self.replay_title, font=(FONT, 12, "bold")).pack(anchor="w")
        ttk.Label(tab, textvariable=self.replay_detail, foreground=MUTED, wraplength=520).pack(anchor="w")
        row = ttk.Frame(tab)
        row.pack(fill="x", pady=(5, 0))
        self.replay_btn = ttk.Button(row, text="재생 시작", style="Go.TButton", command=self.start_replay)
        self.replay_btn.pack(side="left")
        self.stop_btns.append(ttk.Button(row, text="정지  Esc", style="Stop.TButton", command=self.panel.stop))
        self.stop_btns[-1].pack(side="left", padx=6)

    def build_score(self, parent):
        box = ttk.LabelFrame(parent, text="시행 결과 기록", padding=(12, 6, 12, 8))
        box.pack(fill="x", pady=(8, 0))
        ttk.Label(box, textvariable=self.score_title, font=(FONT, 11, "bold"), wraplength=540).pack(anchor="w")
        ttk.Label(box, textvariable=self.score_detail, foreground=MUTED, wraplength=540).pack(anchor="w")
        stages = ttk.Frame(box)
        stages.pack(fill="x", pady=(5, 3))
        ttk.Label(stages, text="도달 단계").pack(side="left", padx=(0, 6))
        self.stage_btns = []
        for value, name in enumerate(ce.STAGES):
            label = f"{value} {name}" + (" · 성공" if value == 5 else "")
            button = ttk.Radiobutton(stages, text=label, value=value, variable=self.stage, command=self.stage_changed)
            button.pack(side="left", padx=(0, 6))
            self.stage_btns.append(button)
        row = ttk.Frame(box)
        row.pack(fill="x", pady=(2, 4))
        ttk.Label(row, text="실패 유형").pack(side="left")
        self.failure_box = ttk.Combobox(row, textvariable=self.failure, values=ce.FAILURES, state="readonly", width=15)
        self.failure_box.pack(side="left", padx=(4, 12))
        ttk.Label(row, text="메모").pack(side="left")
        self.note_entry = ttk.Entry(row, textvariable=self.note)
        self.note_entry.pack(side="left", fill="x", expand=True, padx=(4, 0))
        row = ttk.Frame(box)
        row.pack(fill="x")
        self.record_btn = ttk.Button(row, text="기록 · 다음", style="Go.TButton", command=self.record)
        self.record_btn.pack(side="left")
        self.redo_btn = ttk.Button(row, text="시스템 오류 · 재시행", command=self.redo)
        self.redo_btn.pack(side="right")
        self.redo_box = ttk.Combobox(row, textvariable=self.redo_reason, values=ce.REDO_REASONS, state="readonly",
                                     width=15)
        self.redo_box.pack(side="right", padx=6)
        ttk.Label(row, text="사유").pack(side="right")

    # ------------------------------------------------------------ experiment
    def load(self, folder):
        self.folders = ce.Experiment.list_all()
        if folder is None and self.folders:
            folder = self.folders[0]
        try:
            self.exp = ce.Experiment(folder) if folder else None
        except (OSError, ValueError, KeyError):
            self.exp = None
        labels = [self.label(f) for f in self.folders]
        self.combo["values"] = labels
        self.choice.set(self.label(self.exp.folder) if self.exp else "")
        self.view_key = None

    @staticmethod
    def label(folder):
        try:
            meta = read(Path(folder) / "experiment.json")
        except (OSError, ValueError):
            return Path(folder).name
        step = meta.get("checkpoint", {}).get("step")
        hz = meta.get("fixed", {}).get("action_hz")
        note = f" · {meta['note']}" if meta.get("note") else ""
        return f"{meta['id']} · checkpoint-{step} · 액션 {hz:g} Hz · {len(meta.get('schedule', []))}회{note}"

    def select(self, _event=None):
        index = self.combo.current()
        if self.running or self.pending:
            self.choice.set(self.label(self.exp.folder) if self.exp else "")
            messagebox.showinfo("제어 방안 실험", "진행 중이거나 기록하지 않은 시행이 있습니다. 먼저 끝내세요.")
            return
        if 0 <= index < len(self.folders):
            self.load(self.folders[index])
            self.panel.refresh()

    def new_experiment(self):
        p = self.panel
        job = p.p.active()
        if self.running or self.pending:
            messagebox.showinfo("새 실험", "진행 중이거나 기록하지 않은 시행이 있습니다.")
            return
        if p.p.subtask or not job or job.get("stage") != "ready" or not p.p.matches_model(job):
            messagebox.showerror("새 실험", "메인 작업 실험의 실기 검증 탭에서 체크포인트를 시험 대기까지 준비하세요.")
            return
        try:
            home = validate_speed_percent(int(p.home_speed.get()))
        except ValueError:
            messagebox.showerror("새 실험", "실기 검증 탭의 시작 자세 이동 속도를 1~100% 정수로 정하세요.")
            return
        win = tk.Toplevel(p.root)
        win.title("새 제어 방안 실험")
        win.transient(p.root)
        win.resizable(False, False)
        body = ttk.Frame(win, padding=18)
        body.pack(fill="both")
        positions, reps, note = tk.StringVar(value="10"), tk.StringVar(value="3"), tk.StringVar()
        engine = "K/V 재사용 엔진" if job.get("execution_profile") == "optimized" else "기본 엔진"
        fixed = ce.FIXED
        ttk.Label(body, text=f"checkpoint-{job['step']} · {engine}", font=(FONT, 12, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(body, foreground=MUTED, wraplength=430, text=(
            f"{fixed['task']} · {fixed['mode']} · 액션 {fixed['action_hz']:g} Hz · 블렌드 {fixed['blend']} · "
            f"제한 {fixed['seconds']:g}초 · 시험 속도 {fixed['trial_speed']}% · 시작 자세 이동 {home}%\n"
            "조건 A / A+B / A+C / A+B+C를 블록마다 라틴방진 순서로 한 번씩 진행합니다."
        )).grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 10))
        for i, (text, var) in enumerate((("캔 위치 수", positions), ("위치별 반복", reps)), 2):
            ttk.Label(body, text=text).grid(row=i, column=0, sticky="w", pady=2)
            ttk.Spinbox(body, from_=1, to=50, textvariable=var, width=6).grid(row=i, column=1, sticky="w", pady=2)
        ttk.Label(body, text="메모").grid(row=4, column=0, sticky="w", pady=2)
        ttk.Entry(body, textvariable=note, width=34).grid(row=4, column=1, sticky="w", pady=2)
        total = tk.StringVar()

        def update(*_):
            try:
                total.set(f"총 {int(positions.get()) * int(reps.get()) * len(ce.CONDITIONS)}회 · 조건당 "
                          f"{int(positions.get()) * int(reps.get())}회")
            except ValueError:
                total.set("")

        positions.trace_add("write", update)
        reps.trace_add("write", update)
        update()
        ttk.Label(body, textvariable=total, font=(FONT, 10, "bold")).grid(row=5, column=0, columnspan=2, sticky="w",
                                                                         pady=(8, 0))

        def create():
            try:
                exp = ce.Experiment.create(job, int(positions.get()), int(reps.get()), home, note.get().strip())
            except (ValueError, OSError) as exc:
                messagebox.showerror("새 실험", str(exc), parent=win)
                return
            win.destroy()
            self.load(exp.folder)
            p.append(f"제어 방안 실험 생성 · {exp.ident} · {len(exp.schedule)}회 · {exp.folder}")
            p.refresh()

        buttons = ttk.Frame(body)
        buttons.grid(row=6, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(buttons, text="취소", command=win.destroy).pack(side="right")
        ttk.Button(buttons, text="실험 만들기", style="Go.TButton", command=create).pack(side="right", padx=6)
        win.grab_set()

    def open_folder(self):
        if self.exp:
            sp.Popen(["xdg-open", str(self.exp.folder)], stdout=sp.DEVNULL, stderr=sp.DEVNULL)

    # ----------------------------------------------------------------- runs
    def blocked(self):
        """Why no run can start now, or None."""
        p = self.panel
        if p.p.subtask:
            return "메인 작업 실험에서 진행합니다."
        if self.exp is None:
            return "새 실험을 만들거나 목록에서 고르세요."
        if self.running:
            return "시행 진행 중 · 정지 버튼이나 Esc로 끝냅니다."
        if p.proc is not None or p.station_queue:
            return "다른 작업이 끝나면 시작할 수 있습니다."
        if self.pending:
            return "방금 끝난 시행을 먼저 기록하세요."
        job = p.p.active()
        if not job or job.get("stage") != "ready":
            return "실기 검증 탭에서 체크포인트를 시험 대기까지 준비하세요."
        if not self.exp.matches(job):
            return (f"이 실험은 checkpoint-{self.exp.meta['checkpoint']['step']} 기준입니다. "
                    "같은 체크포인트와 엔진을 준비하세요.")
        if p.server_phase != "ready":
            return "TensorRT 서버가 준비되면 시작할 수 있습니다."
        if p.station_phase not in ("off", "ready"):
            return "카메라·로봇 연결이 끝나면 시작할 수 있습니다."
        return None

    def fixed_short(self):
        f = self.exp.fixed
        return f"액션 {f['action_hz']:g} Hz · 블렌드 {f['blend']} · 제한 {f['seconds']:g}초"

    def condition_line(self, name):
        cond = self.exp.condition(name)
        return f"명령 {cond['control_hz']:g} Hz · 청크 평활 {'켬' if cond['smooth'] else '끔'} · {self.fixed_short()}"

    def launch(self, kind, condition, tag, message):
        reason = self.blocked()
        if reason:
            messagebox.showinfo("제어 방안 실험", reason)
            return
        if not messagebox.askokcancel("Piper 실기 구동", message):
            return
        job = self.panel.p.active()
        args, full = self.exp.request(job, kind, condition, **tag)
        self.running = {"kind": kind, "condition": condition, "tag": full, "job": job["id"]}
        name = KIND_TEXT[kind] + (f" {tag['slot']}" if "slot" in tag else "")
        self.panel.append(f"제어 방안 실험 · {name} · 조건 {condition} 시작 요청")
        if not self.panel.run_request(args):
            self.running = None
        self.panel.refresh()

    def start_main(self):
        slot = self.exp.next_slot() if self.exp else None
        if not slot:
            messagebox.showinfo("제어 방안 실험", "모든 본 시행을 기록했습니다.")
            return
        name = slot["condition"]
        message = (
            f"[제어 방안 실험 {self.exp.ident}]\n본 시행 {slot['slot']} / {len(self.exp.schedule)} · 블록 {slot['block']}\n\n"
            f"콜라 캔을 위치 {slot['position']}에 놓고 박스 위치를 확인하세요.\n\n"
            f"조건 {name} · {ce.CONDITION_TEXT[name]}\n{self.condition_line(name)}\n\n"
            f"현재 자세에서 학습 시작 자세로 이동(속도 {self.exp.fixed['home_speed']}%)한 뒤 시험을 시작합니다.\n"
            "캔을 넣었거나 더 진행할 수 없으면 정지하세요. Esc로도 정지합니다."
        )
        self.launch("main", name, {k: slot[k] for k in ("slot", "block", "position", "rep", "order")}, message)

    def start_pilot(self):
        name = self.pilot_cond.get()
        message = (
            f"[제어 방안 실험 {self.exp.ident}] 파일럿 · 집계 제외\n\n"
            f"조건 {name} · {ce.CONDITION_TEXT[name]}\n{self.condition_line(name)}\n\n"
            "캔과 박스를 놓고 작업 공간을 확인하세요. 시작 자세로 이동한 뒤 시험을 시작합니다."
        )
        self.launch("pilot", name, {}, message)

    def start_noise(self):
        message = (
            f"[제어 방안 실험 {self.exp.ident}] 정지 잡음 기록\n\n"
            f"학습 시작 자세로 이동한 뒤 {ce.NOISE_HOLD_S:g}초 동안 정책 명령 없이 자세를 유지하며 "
            "엔코더와 전류만 기록합니다.\n팔 주변을 건드리지 마세요."
        )
        self.launch("noise", ce.CONDITIONS[0], {"hold_s": ce.NOISE_HOLD_S}, message)

    def start_replay(self):
        slot = self.exp.next_replay_slot() if self.exp else None
        if not slot:
            messagebox.showinfo("재생 진동 시험", "재생 계획을 만들거나, 계획의 모든 재생을 마쳤습니다.")
            return
        plan = self.exp.replay
        name = slot["condition"]
        message = (
            f"[제어 방안 실험 {self.exp.ident}] 재생 {slot['slot']} / {len(plan['schedule'])}\n\n"
            f"원본 {slot['source_index']}의 정책 청크를 조건 {name}로 다시 실행합니다(개루프, 정책 추론 없음).\n"
            f"{self.condition_line(name)}\n\n"
            "캔을 치우고 원본 시행과 같은 작업 공간을 비워 두세요. 팔은 원본과 같은 경로로 움직입니다.\n"
            "원본의 마지막 청크까지 재생하면 그 자리에서 자동으로 정지합니다."
        )
        tag = {"slot": slot["slot"], "rep": slot["rep"], "source": slot["source"],
               "source_index": slot["source_index"], "plan": plan["plan"]}
        self.launch("replay", name, tag, message)

    def make_plan(self):
        if not self.exp or self.running or self.pending:
            return
        picked = [self.source_rows[i] for i in self.sources.selection() if i in self.source_rows]
        if not 1 <= len(picked) <= ce.MAX_REPLAY_SOURCES:
            messagebox.showinfo("재생 계획", f"재생 원본을 1~{ce.MAX_REPLAY_SOURCES}개 고르세요.")
            return
        if self.exp.replay and not messagebox.askyesno(
            "재생 계획", "이미 재생 계획이 있습니다. 새 계획으로 바꿀까요? 이전 재생 기록은 보관하지만 집계에서는 빠집니다."
        ):
            return
        sources = [{"run": r["run"], "label": self.source_label(r)} for r in picked]
        self.exp.set_replay(sources)
        self.panel.append(f"재생 계획 · 원본 {len(sources)}개 × 4조건 × {ce.REPLAY_REPS}회 = {len(self.exp.replay['schedule'])}회")
        self.view_key = None
        self.panel.refresh()

    @staticmethod
    def source_label(row):
        where = f"{KIND_TEXT[row['kind']]} {row['slot']}" if row.get("slot") else KIND_TEXT[row["kind"]]
        return f"{where} · {row['condition']} · {row.get('stage', 0)}단계"

    # ------------------------------------------------------ panel callbacks
    def request_dropped(self):
        """The trial request was cancelled before it started (station failed or the operator stopped)."""
        if self.running:
            self.running = None
            self.panel.append("제어 방안 실험 · 시작 요청이 취소되었습니다. 같은 시행을 다시 시작할 수 있습니다.")

    def trial_ended(self, code):
        launched, self.running = self.running, None
        if launched is None:
            return
        run, row = self.find_run(launched)
        if run is None:
            self.panel.append("제어 방안 실험 · 시험 기록 폴더가 생기기 전에 끝났습니다. 같은 시행을 다시 시작할 수 있습니다.")
            return
        self.pending = {**launched, "run": str(run), "row": row, "code": code}
        self.stage.set(-1)
        self.note.set("")
        self.redo_reason.set("" if row else ce.REDO_REASONS[3])
        self.failure.set("시간 초과" if row and row.get("abort_reason") == "duration_complete" else "")
        tab = {"main": self.main_tab, "pilot": self.pilot_tab, "noise": self.pilot_tab, "replay": self.replay_tab}
        self.modes.select(tab[launched["kind"]])
        self.panel.tabs.select(self.panel.exp_tab)

    def find_run(self, launched):
        p = self.panel
        job = p.p.active()
        if not job or job["id"] != launched["job"] or not job.get("last_trial"):
            return None, None
        run = p.p.job_paths(job)[1] / job["last_trial"]
        try:
            settings = read(run / "settings.json")
        except (OSError, ValueError):
            return None, None
        if (settings.get("experiment") or {}).get("request") != launched["tag"]["request"]:
            return None, None
        try:
            row = read(run / "trial.json")
        except (OSError, ValueError):
            row = None
        return run, row

    # --------------------------------------------------------------- record
    def base_record(self, pending):
        row = pending.get("row") or {}
        tag = pending["tag"]
        try:
            feedback = read(Path(pending["run"]) / "feedback.json")
        except (OSError, ValueError):
            feedback = {}
        record = {
            "kind": pending["kind"],
            "condition": pending["condition"],
            **{k: tag[k] for k in ("slot", "block", "position", "rep", "order", "source", "source_index", "plan")
               if k in tag},
            "run": pending["run"],
            "job": pending["job"],
            "request": tag["request"],
            "note": self.note.get().strip(),
            "feedback_rows": feedback.get("rows"),
            "feedback_rates_hz": feedback.get("sdk_rates_hz"),
        }
        for key in ("abort_reason", "actions_executed", "control_duration_s", "effective_action_hz", "mean_loop_hz",
                    "interpolated_commands", "async_buffer_underruns", "bound_clamps", "smooth_clamps",
                    "replay_complete", "replay_chunks_used", "replay_chunks_total"):
            if key in row:
                record[key] = row[key]
        if pending.get("edit"):
            record["edit"] = True
        return record

    def record(self):
        pending = self.pending
        if not pending:
            return
        if not pending.get("row"):
            messagebox.showinfo("시행 기록", "시험 결과 파일이 없습니다. 사유를 골라 재시행으로 기록하세요.")
            return
        record = self.base_record(pending)
        if pending["kind"] in ("main", "pilot"):
            stage = self.stage.get()
            failure = self.failure.get().strip()
            if stage not in range(6):
                messagebox.showinfo("시행 기록", "도달 단계를 고르세요.")
                return
            if stage < 5 and not failure:
                messagebox.showinfo("시행 기록", "실패 유형을 고르세요.")
                return
            record.update(status="scored", stage=stage, success=stage == 5, failure=None if stage == 5 else failure)
            result = "성공" if stage == 5 else f"{stage}단계 · {failure}"
        else:
            record.update(status="done")
            result = "완료"
        self.exp.append(record)
        name = KIND_TEXT[pending["kind"]] + (f" {record['slot']}" if record.get("slot") else "")
        self.panel.append(f"제어 방안 실험 · {name} · 조건 {record['condition']} · {result} 기록")
        self.pending = None
        self.panel.refresh()

    def redo(self):
        pending = self.pending
        if not pending:
            return
        reason = self.redo_reason.get().strip()
        if not reason:
            messagebox.showinfo("재시행", "재시행 사유를 고르세요.")
            return
        record = self.base_record(pending)
        record.update(status="redo", redo_reason=reason)
        self.exp.append(record)
        self.panel.append(f"제어 방안 실험 · {KIND_TEXT[pending['kind']]} 재시행 기록 · {reason}")
        self.pending = None
        self.panel.refresh()

    def stage_changed(self):
        if self.stage.get() == 5:
            self.failure.set("")

    def edit_selected(self):
        if not self.exp or self.running or self.pending:
            return
        selection = self.table.selection()
        if not selection:
            messagebox.showinfo("다시 기록", "일정표에서 시행을 고르세요.")
            return
        latest = self.exp.latest("main").get(int(selection[0]))
        if not latest or latest.get("status") not in ("scored", "redo") or not latest.get("run"):
            messagebox.showinfo("다시 기록", "아직 기록한 결과가 없는 시행입니다.")
            return
        run = Path(latest["run"])
        try:
            row = read(run / "trial.json")
        except (OSError, ValueError):
            row = None
        tag = {k: latest[k] for k in ("slot", "block", "position", "rep", "order") if k in latest}
        tag["request"] = latest.get("request")
        self.pending = {"kind": "main", "condition": latest["condition"], "tag": tag, "job": latest.get("job"),
                        "run": str(run), "row": row, "code": 0, "edit": True}
        self.stage.set(int(latest.get("stage", -1)) if latest.get("status") == "scored" else -1)
        self.failure.set(latest.get("failure") or "")
        self.note.set(latest.get("note") or "")
        self.redo_reason.set(latest.get("redo_reason") or "")
        self.modes.select(self.main_tab)
        self.panel.refresh()

    # -------------------------------------------------------------- analysis
    def run_analysis(self):
        if not self.exp or self.analysis:
            return
        try:
            self.analysis = sp.Popen([sys.executable, "-u", str(ANALYSIS), str(self.exp.folder)], stdout=sp.PIPE,
                                     stderr=sp.STDOUT, text=True, errors="replace")
        except OSError as exc:
            messagebox.showerror("분석 실행", str(exc))
            return
        self.panel.append(f"제어 방안 실험 분석 시작 · {self.exp.folder}")
        process = self.analysis

        def drain():
            for line in process.stdout:
                self.analysis_lines.put(line)
            self.analysis_lines.put(process.wait())

        threading.Thread(target=drain, daemon=True).start()
        self.panel.refresh()

    def tick(self):
        """Forward analysis output to the panel log; called from the panel's poll loop."""
        while not self.analysis_lines.empty():
            item = self.analysis_lines.get()
            if isinstance(item, int):
                self.analysis = None
                self.panel.append("분석 완료 · 실험 폴더의 analysis/summary.md" if item == 0 else f"분석 중단 (코드 {item})")
                self.panel.refresh()
            else:
                self.panel.append(item)

    # --------------------------------------------------------------- display
    def checks(self, pending):
        """Execution checks of an ended run: interpolation, command rate, buffer and feedback log."""
        row = pending.get("row")
        if not row:
            return "시험 결과 파일이 없습니다 · 시작 전에 끝났거나 오류가 났습니다."
        notes = []
        if pending["kind"] != "noise":
            cond = self.exp.condition(pending["condition"])
            # Tick rate of the control loop; effective_action_hz also counts the wait for the first chunk.
            hz, interp = row.get("mean_loop_hz") or row.get("effective_action_hz"), row.get("interpolated_commands")
            if cond["control_hz"] > self.exp.fixed["action_hz"]:
                if hz is not None and hz < 0.95 * cond["control_hz"]:
                    notes.append(f"⚠ 실효 명령 {hz:.1f} Hz")
                elif hz is not None:
                    notes.append(f"명령 {hz:.1f} Hz")
            elif interp:
                notes.append(f"⚠ 보간 명령 {interp}회 (이 조건은 0이어야 합니다)")
            else:
                notes.append(f"명령 {hz:.1f} Hz · 보간 없음" if hz else "보간 없음")
            if row.get("async_buffer_underruns"):
                notes.append(f"⚠ 버퍼 부족 {row['async_buffer_underruns']}회")
            if row.get("replay_complete") is False:
                notes.append(f"재생 청크 {row.get('replay_chunks_used')}/{row.get('replay_chunks_total')}")
        try:
            feedback = read(Path(pending["run"]) / "feedback.json")
            rate = (feedback.get("sdk_rates_hz") or {}).get("motor")
            notes.append(f"피드백 {feedback.get('rows', 0):,}행" + (f" · 모터 {rate:.0f} Hz" if rate else ""))
            if feedback.get("error"):
                notes.append(f"⚠ 피드백 오류 {feedback['error']}")
        except (OSError, ValueError):
            notes.append("⚠ 피드백 기록 없음")
        return " · ".join(notes)

    def refresh(self):
        p = self.panel
        exp = self.exp
        reason = self.blocked()
        self.state_text.set(reason or "시작할 수 있습니다 · 카메라·로봇이 연결되어 있지 않으면 자동으로 연결합니다.")
        self.state_label.configure(foreground=TEAL if reason is None else (NAVY if self.running else WARN))
        if exp:
            want = exp.meta["checkpoint"]
            engine = "K/V 재사용" if want.get("execution_profile") == "optimized" else "기본 엔진"
            f = exp.fixed
            self.info.set(
                f"checkpoint-{want['step']} · {engine} · {f['task']} · {f['mode']} · 액션 {f['action_hz']:g} Hz · "
                f"블렌드 {f['blend']} · 제한 {f['seconds']:g}초 · 시험 속도 {f['trial_speed']}% · "
                f"시작 자세 이동 {f['home_speed']}% · SG 창 {f['smooth_window']} · 기록 {exp.folder}"
            )
        else:
            self.info.set("체크포인트를 시험 대기까지 준비한 뒤 '새 실험'으로 120회 일정을 만듭니다.")
        self.refresh_tables()
        self.refresh_cards()
        self.refresh_score()
        idle = reason is None
        job = p.p.active()
        ready_job = bool(job) and job.get("stage") == "ready"
        states = [
            (self.main_btn, idle and exp is not None and exp.next_slot() is not None),
            (self.pilot_btn, idle),
            (self.noise_btn, idle),
            (self.replay_btn, idle and exp is not None and exp.next_replay_slot() is not None),
            (self.plan_btn, exp is not None and not self.running and not self.pending and bool(self.source_rows)),
            (self.new_btn, not self.running and not self.pending and p.proc is None),
            (self.combo, not self.running and not self.pending),
            (self.edit_btn, exp is not None and not self.running and not self.pending),
            (self.folder_btn, exp is not None),
            (self.analysis_btn, exp is not None and self.analysis is None),
            (self.server_btn, p.proc is None and ready_job and p.server_phase in ("off", "failed")),
            (self.link_btn, "disabled" not in p.station_btn.state()),
        ]
        for stop in self.stop_btns:
            states.append((stop, self.running is not None and (p.op == "trial" or bool(p.station_queue))))
        for widget, allowed in states:
            if widget is self.combo:
                widget.state(["!disabled", "readonly"] if allowed else ["disabled"])
            else:
                widget.state(["!disabled" if allowed else "disabled"])
        self.link_btn.configure(text=p.station_btn.cget("text"))

    def refresh_tables(self):
        exp = self.exp
        key = None if exp is None else (str(exp.folder), exp.records() and len(exp.records()),
                                        (exp.replay or {}).get("plan"), self.next_key())
        if key == self.view_key:
            return
        self.view_key = key
        self.summary.delete(*self.summary.get_children())
        self.table.delete(*self.table.get_children())
        self.sources.delete(*self.sources.get_children())
        self.source_rows = {}
        if exp is None:
            return
        for s in exp.summary():
            rate = "-" if s["rate"] is None else f"{100 * s['rate']:.0f}%"
            ci = "-" if s["ci"] is None else f"{100 * s['ci'][0]:.0f}–{100 * s['ci'][1]:.0f}%"
            prog = "-" if s["progress"] is None else f"{s['progress']:.0f}%"
            name = s["condition"] if s["condition"] == "전체" else f"{s['condition']} · {ce.CONDITION_SHORT[s['condition']]}"
            self.summary.insert("", "end", values=(name, f"{s['n']}/{s['planned']}", s["successes"], rate, ci, prog,
                                                   s["redo"]))
        latest = exp.latest("main")
        nxt = exp.next_slot()
        for slot in exp.schedule:
            row = latest.get(slot["slot"])
            tags = ()
            if row is None:
                state = "대기"
            elif row.get("status") == "redo":
                state, tags = f"재시행 필요 · {row.get('redo_reason', '')}", ("redo",)
            elif row.get("success"):
                state = "성공"
            else:
                state, tags = f"{row.get('stage')}단계 · {row.get('failure') or ''}", ("fail",)
            if nxt and slot["slot"] == nxt["slot"]:
                tags = ("next",)
                state = "다음 시행" if row is None else state + " · 다음"
            self.table.insert("", "end", iid=str(slot["slot"]), tags=tags, values=(
                slot["slot"], slot["block"], slot["position"], slot["rep"], slot["order"], slot["condition"], state))
        if nxt:
            self.table.see(str(nxt["slot"]))
        for index, row in enumerate(exp.replay_candidates()):
            iid = f"src{index}"
            self.source_rows[iid] = row
            where = f"{KIND_TEXT[row['kind']]} {row['slot']}" if row.get("slot") else KIND_TEXT[row["kind"]]
            dur = row.get("control_duration_s")
            self.sources.insert("", "end", iid=iid, values=(
                where, row["condition"], f"{row.get('stage', 0)}단계", "-" if dur is None else f"{dur:.0f}초"))

    def next_key(self):
        exp = self.exp
        slot = exp.next_slot() if exp else None
        return slot["slot"] if slot else None

    def refresh_cards(self):
        exp = self.exp
        if exp is None:
            for var in (self.next_title, self.next_detail, self.position, self.cond_name, self.cond_detail,
                        self.replay_title, self.replay_detail, self.plan_text, self.noise_text):
                var.set("")
            self.cond_label.configure(bg=MUTED)
            return
        slot = exp.next_slot()
        total = len(exp.schedule)
        if slot is None:
            self.next_title.set(f"본 시행 {total}회를 모두 기록했습니다")
            self.next_detail.set("분석 실행으로 결과를 정리하세요.")
            self.position.set("-")
            self.cond_name.set("완료")
            self.cond_detail.set("")
            self.cond_label.configure(bg=MUTED)
        else:
            blocks = max(s["block"] for s in exp.schedule)
            self.next_title.set(f"다음 본 시행 {slot['slot']} / {total}")
            self.next_detail.set(f"블록 {slot['block']} / {blocks} · 반복 {slot['rep']} · 블록 안 순서 {slot['order']}/4")
            self.position.set(str(slot["position"]))
            self.cond_name.set(f"{slot['condition']} · {ce.CONDITION_TEXT[slot['condition']]}")
            self.cond_detail.set(self.condition_line(slot["condition"]))
            self.cond_label.configure(bg=COLORS[slot["condition"]])
        self.noise_text.set(f"기록 {len(exp.noise_runs())}회")
        plan = exp.replay
        if not plan:
            self.plan_text.set("계획 없음")
            self.replay_title.set("재생 계획이 없습니다")
            self.replay_detail.set("성공한 시행을 원본으로 골라 계획을 만드세요. 같은 청크를 네 조건으로 다시 실행해 "
                                   "조건 사이의 진동만 비교합니다.")
            return
        done = sum(1 for r in exp.latest("replay", plan["plan"]).values() if r.get("status") == "done")
        self.plan_text.set(f"원본 {len(plan['sources'])}개 · {done}/{len(plan['schedule'])} 완료")
        slot = exp.next_replay_slot()
        if slot is None:
            self.replay_title.set("재생 계획을 모두 마쳤습니다")
            self.replay_detail.set("분석 실행으로 조건별 진동을 비교하세요.")
        else:
            label = plan["sources"][slot["source_index"] - 1]["label"]
            self.replay_title.set(f"다음 재생 {slot['slot']} / {len(plan['schedule'])} · 조건 {slot['condition']}")
            self.replay_detail.set(f"원본 {slot['source_index']} ({label}) · 반복 {slot['rep']} · "
                                   f"{self.condition_line(slot['condition'])} · 캔을 치우고 재생합니다.")

    def refresh_score(self):
        pending = self.pending
        scoring = pending is not None and pending["kind"] in ("main", "pilot") and bool(pending.get("row"))
        if pending is None:
            self.score_title.set("시행이 끝나면 여기서 기록합니다")
            self.score_detail.set("성공은 5단계(캔이 박스 안, 그리퍼 열림)입니다. 단계는 시행 중 도달한 최대 단계입니다.")
        else:
            row = pending.get("row") or {}
            tag = pending["tag"]
            name = KIND_TEXT[pending["kind"]] + (f" {tag['slot']}" if "slot" in tag else "")
            if pending.get("edit"):
                name += " · 다시 기록"
            dur = row.get("control_duration_s")
            parts = [name, f"조건 {pending['condition']}"]
            if row:
                parts.append(f"종료 {row.get('abort_reason')}")
                parts.append(f"명령 {row.get('actions_executed', 0):,}회")
                if dur is not None:
                    parts.append(f"{dur:.1f}초")
            self.score_title.set(" · ".join(parts))
            self.score_detail.set(self.checks(pending))
        for button in self.stage_btns:
            button.state(["!disabled" if scoring else "disabled"])
        self.failure_box.state(["!disabled", "readonly"] if scoring and self.stage.get() != 5 else ["disabled"])
        self.note_entry.state(["!disabled" if pending else "disabled"])
        self.record_btn.state(["!disabled" if pending and pending.get("row") else "disabled"])
        self.record_btn.configure(text="기록 · 다음" if pending is None or scoring else "기록 완료")
        self.redo_btn.state(["!disabled" if pending else "disabled"])
        self.redo_box.state(["!disabled", "readonly"] if pending else ["disabled"])
