#!/usr/bin/env python3
"""Local, Korean-language control panel for serial GR00T trials.

One window serves both experiments: "메인 작업" (one task instruction per episode)
and "서브태스크" (sub_task instructions chosen while the arm moves). The cameras
and the CAN connection stay open between trials in robot.py station; the arm
receives policy commands only while a trial runs.
"""

import fcntl
import os
import queue
import shutil
import signal
import subprocess as sp
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from trt_service import server_status

try:  # Used to enlarge the camera view and to overlay the training reference frame.
    from PIL import Image, ImageTk
except ImportError:
    Image = ImageTk = None

from common import (
    BENCH_ROOT,
    CAMERAS,
    DEFAULT_ACTION_HZ,
    DEFAULT_BLEND_STEPS,
    DEFAULT_CONTROL_HZ,
    DEFAULT_HOME_SPEED,
    DEFAULT_TRIAL_SPEED,
    GIB,
    GROOT,
    HERE,
    LIVE,
    PREVIEW,
    PROFILE_NAMES,
    REFERENCE,
    ROBOT_PY,
    SAMPLE,
    SETTINGS_REV,
    TASKS,
    gpu_env,
    profile,
    read,
    save,
    validate_speed_percent,
)

NAVY = "#142c3c"
TEAL = "#08746d"
MUTED = "#4d6572"
BG = "#edf2f3"
ARM_OFF = "#3d5867"
ARM_ON = "#ae413a"
VIEW = 384  # displayed size of the 256×256 model input
PANEL_STATE = BENCH_ROOT / "panel-state.json"
SHOW_PANEL = BENCH_ROOT / "show-panel"
STAGE = {
    "legacy": "이전 저장소 · 작업 폐기 후 전환",
    "download": "다운로드",
    "export": "ONNX 내보내기",
    "build": "TensorRT 빌드",
    "verify": "수치 비교",
    "ready": "실기 시험 대기",
    "cleanup": "파일 정리",
}
SERVER_LABELS = {
    "off": "꺼짐", "starting": "모델·엔진 로딩 중", "ready": "연결 준비 완료",
    "stopping": "종료 중", "failed": "중단됨 · 서버 로그 확인", "unknown": "상태 확인 실패",
}


# Tasks with a first-approach tool-point floor and the value [mm] shown until the operator saves
# another one. The field is disabled for every other task.
DEFAULT_FIRST_FLOOR = {
    "Put all the chocolate bars in the upper drawer": "115",
    "Put all the chocolate bars in the lower drawer": "33",
}

# Lateral limit [mm] of the same phase shown for a task until the operator saves another value.
# Lower-drawer trials closed at y about -26 mm, the demonstrations at about -35 mm.
DEFAULT_FIRST_Y = {"Put all the chocolate bars in the lower drawer": "-32"}


class Panel:
    def __init__(self, root, wanted=None):
        self.root = root
        root.title("GR00T · Piper 실기 시험 · 2026-11-26 · 음성 지시")
        root.geometry("1180x840")
        root.minsize(960, 740)
        root.configure(bg=BG)
        root.option_add("*Font", ("Noto Sans CJK KR", 10))
        st = ttk.Style(root)
        st.theme_use("clam")
        st.configure(".", font=("Noto Sans CJK KR", 10))
        st.configure("TFrame", background=BG)
        st.configure("TLabel", background=BG, foreground=NAVY)
        st.configure("TLabelframe", background=BG, bordercolor="#c7d3d6")
        st.configure("TLabelframe.Label", background=BG, foreground=MUTED)
        st.configure("TButton", padding=(9, 6))
        st.configure("Go.TButton", background=TEAL, foreground="white")
        st.map("Go.TButton", background=[("disabled", "#c3ced0"), ("active", "#075951")])
        st.configure("Stop.TButton", foreground="white", background="#ae413a")
        st.map("Stop.TButton", background=[("disabled", "#c3ced0"), ("active", "#8c302c")])
        st.configure("Profile.Toolbutton", padding=(14, 5), background="#2b4555", foreground="#dbe6ea",
                     font=("Noto Sans CJK KR", 11, "bold"))
        st.map("Profile.Toolbutton",
               background=[("selected", TEAL), ("disabled", "#2b4555"), ("active", "#3b5868")],
               foreground=[("selected", "white"), ("disabled", "#7d939d")])
        st.configure("Treeview", rowheight=27, background="white", fieldbackground="white")
        st.map("Treeview", background=[("selected", "#cee9e5")], foreground=[("selected", NAVY)])
        self.profiles = {name: profile(name) for name in PROFILE_NAMES}
        try:
            last = read(PANEL_STATE).get("profile")
        except (OSError, ValueError, AttributeError):
            last = None
        self.p = self.profiles[wanted if wanted in self.profiles else last if last in self.profiles else "main"]
        self.profile_var = tk.StringVar(value=self.p.name)
        self.cfg = {}
        self.pending = []
        self.proc = None
        self.op = None
        self.server_phase = "off"
        self.messages = queue.Queue()
        self.closing = False
        self.confirming_trial = False
        # robot.py station: cameras and CAN stay open between trials.
        self.station = None
        self.station_phase = "off"  # off | connecting | ready | closing
        self.station_closing_since = None
        self.station_queue = None  # trial request waiting for the connection
        self.arm_live = False  # True while the station lets policy commands reach the arm
        self.status = tk.StringVar(value="체크포인트를 선택하세요")
        self.space = tk.StringVar()
        self.detail = tk.StringVar()
        self.repo_text = tk.StringVar()
        self.station_text = tk.StringVar()
        self.arm_text = tk.StringVar()
        self.server_text = tk.StringVar()
        self.root_text = tk.StringVar()
        self.task = tk.StringVar(value=TASKS[0])
        self.mode = tk.StringVar(value="async")
        self.rate = tk.StringVar(value=str(DEFAULT_ACTION_HZ))
        self.hz = tk.StringVar(value=str(DEFAULT_CONTROL_HZ))
        self.blend = tk.StringVar(value=str(DEFAULT_BLEND_STEPS))
        self.seconds = tk.StringVar(value="30")
        self.home_speed = tk.StringVar(value=str(DEFAULT_HOME_SPEED))
        self.trial_speed = tk.StringVar(value=str(DEFAULT_TRIAL_SPEED))
        self.smooth = tk.BooleanVar(value=True)
        self.return_home = tk.BooleanVar(value=True)
        self.idle_skip = tk.BooleanVar(value=True)
        self.exec_steps = tk.StringVar(value="16")
        # Tool-point floor [mm] of the first approach (robot.FirstOpenFloor), kept per drawer task.
        self.first_floor = tk.StringVar(value="0")
        self.task_floors = {}  # task -> text
        # Lateral limit of the same phase: tool-point y [mm]; smaller = further right; empty = off.
        self.first_y = tk.StringVar(value="")
        self.task_ys = {}  # task -> text
        self.y_box = None
        self.floor_task = None  # task whose value the field holds
        self.floor_box = None
        self.task.trace_add("write", lambda *_: self.show_task_floor())
        self.trial_returns = False  # Frozen at launch, independently of edits to the next trial.
        self.trial_phase = None
        self.start_pose = tk.BooleanVar(value=True)
        self.overlay = tk.BooleanVar(value=False)
        self.dataset = tk.StringVar(value=str(SAMPLE))
        self.execution_profile = tk.StringVar(value=self.p.default_execution_profile)
        self.note = tk.StringVar()
        self.header()
        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True, padx=18, pady=(13, 8))
        self.voice_tab = ttk.Frame(self.tabs, padding=(18, 12))
        self.manual_tab = ttk.Frame(self.tabs, padding=(18, 12))
        self.work = ttk.Frame(self.tabs, padding=12)
        self.exp_tab = ttk.Frame(self.tabs, padding=(14, 10))
        self.env = ttk.Frame(self.tabs, padding=18)
        self.camera = ttk.Frame(self.tabs, padding=18)
        self.tabs.add(self.voice_tab, text="   음성 지시   ")
        self.tabs.add(self.manual_tab, text="   수동 지시   ")
        self.tabs.add(self.work, text="   실기 검증   ")
        self.tabs.add(self.exp_tab, text="   제어 방안 실험   ")
        self.tabs.add(self.env, text="   환경 · 장치   ")
        self.tabs.add(self.camera, text="   카메라 입력   ")
        self.work.columnconfigure(1, weight=1)
        self.work.rowconfigure(0, weight=1)
        self.build_work()
        from instruction_panel import InstructionPanel

        self.manual = InstructionPanel(self, self.manual_tab)
        from experiment_panel import ExperimentPanel

        self.experiment = ExperimentPanel(self, self.exp_tab)
        from voice_panel import VoicePanel

        self.voice = VoicePanel(self, self.voice_tab)
        self.build_env()
        self.build_camera()
        self.log = tk.Text(
            root,
            height=6,
            bg="#172e3c",
            fg="#dfebee",
            insertbackground="white",
            font=("DejaVu Sans Mono", 9),
            padx=10,
            pady=7,
            relief="flat",
            state="disabled",
        )
        self.log.pack(fill="x", padx=18, pady=(0, 12))
        self.append("실기 결과는 SSD reports 폴더에 보관됩니다.")
        self.activate()
        self.tabs.select(self.voice_tab)
        self.refresh()
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Escape>", lambda _: self.stop() if self.op == "trial" or self.station_queue else None)
        root.after(100, self.poll)

    # ----------------------------------------------------------------- layout
    def header(self):
        box = tk.Frame(self.root, bg=NAVY, padx=22, pady=11)
        box.pack(fill="x")
        self.header_stop = ttk.Button(
            box, text="시험 정지  Esc", style="Stop.TButton", command=self.stop
        )
        tk.Label(
            box, text="Piper 실기 시험", font=("Noto Sans CJK KR", 19, "bold"), fg="white", bg=NAVY
        ).pack(side="left")
        chooser = tk.Frame(box, bg=NAVY)
        chooser.pack(side="left", padx=(18, 0))
        self.profile_buttons = []
        for name in PROFILE_NAMES:
            button = ttk.Radiobutton(
                chooser, text=self.profiles[name].title, value=name, variable=self.profile_var,
                command=self.switch_profile, style="Profile.Toolbutton",
            )
            button.pack(side="left", padx=(0, 4))
            self.profile_buttons.append(button)
        tk.Label(box, textvariable=self.repo_text, font=("Noto Sans CJK KR", 10), fg="#c4d5dc", bg=NAVY).pack(
            side="left", padx=14
        )
        tk.Label(box, textvariable=self.space, fg="white", bg=NAVY).pack(side="right")
        self.arm_badge = tk.Label(
            box, textvariable=self.arm_text, fg="white", bg=ARM_OFF, padx=10, pady=3,
            font=("Noto Sans CJK KR", 10, "bold"),
        )
        self.arm_badge.pack(side="right", padx=12)

    def build_work(self):
        side = ttk.Frame(self.work, padding=(0, 0, 14, 0))
        side.grid(row=0, column=0, sticky="ns")
        ttk.Label(side, text="체크포인트", font=("Noto Sans CJK KR", 13, "bold")).pack(anchor="w")
        ttk.Label(side, text="여러 개 선택  Ctrl / Shift", foreground=MUTED).pack(
            anchor="w", pady=(0, 6)
        )
        self.tree = ttk.Treeview(
            side, columns=("step", "state"), show="headings", height=15, selectmode="extended"
        )
        for k, name, w in [("step", "학습 스텝", 96), ("state", "상태", 125)]:
            self.tree.heading(k, text=name)
            self.tree.column(k, width=w, anchor="center", stretch=False)
        self.tree.pack(fill="y", expand=True)
        group = ttk.Frame(side)
        group.pack(fill="x", pady=(6, 0))
        ttk.Button(
            group, text="전체 선택", command=lambda: self.tree.selection_set(self.tree.get_children())
        ).pack(side="left")
        self.prepare_btn = ttk.Button(
            group, text="준비 시작", style="Go.TButton", command=self.prepare
        )
        self.prepare_btn.pack(side="right")
        ttk.Checkbutton(
            side, text="새 변환에 액션 K/V 재사용", variable=self.execution_profile,
            onvalue="optimized", offvalue="baseline",
        ).pack(anchor="w", pady=(5, 0))
        body = ttk.Frame(self.work)
        body.grid(row=0, column=1, sticky="nsew")
        ttk.Label(
            body, textvariable=self.status, font=("Noto Sans CJK KR", 16, "bold"), wraplength=700
        ).pack(anchor="w")
        ttk.Label(body, textvariable=self.detail, foreground=MUTED, wraplength=680).pack(
            anchor="w", pady=(0, 7)
        )
        self.progress = ttk.Progressbar(body, mode="determinate", maximum=5)
        self.progress.pack(fill="x", pady=(0, 10))
        server_row = ttk.Frame(body)
        server_row.pack(fill="x", pady=(0, 4))
        ttk.Label(server_row, textvariable=self.server_text).pack(side="left")
        self.server_start_btn = ttk.Button(
            server_row, text="서버 시작", command=lambda: self.server_command("server-start")
        )
        self.server_stop_btn = ttk.Button(
            server_row, text="서버 종료", command=lambda: self.server_command("server-stop")
        )
        self.server_stop_btn.pack(side="right")
        self.server_start_btn.pack(side="right", padx=6)
        station_row = ttk.Frame(body)
        station_row.pack(fill="x", pady=(0, 8))
        ttk.Label(station_row, textvariable=self.station_text).pack(side="left")
        self.station_btn = ttk.Button(station_row, text="카메라·로봇 연결", command=self.toggle_station)
        self.station_btn.pack(side="right")
        form = ttk.LabelFrame(body, text="실제 Piper 시험", padding=(12, 7, 12, 9))
        form.pack(fill="x")
        task_box = ttk.Frame(form)
        task_box.pack(fill="x")
        self.task_main = ttk.Frame(task_box)
        ttk.Label(self.task_main, text="에피소드 전체 작업 지시  (task)").pack(anchor="w")
        ttk.Combobox(self.task_main, textvariable=self.task, values=TASKS).pack(fill="x", pady=(2, 7))
        self.task_sub = ttk.Frame(task_box)
        ttk.Label(self.task_sub, textvariable=self.task).pack(anchor="w")
        ttk.Label(self.task_sub, text="하위 지시는 수동 지시 탭에서 고릅니다.", foreground=MUTED).pack(
            anchor="w", pady=(0, 7)
        )
        fields = ttk.Frame(form)
        fields.pack(fill="x")
        for i, (label, var, opts) in enumerate(
            [
                ("추론 방식", self.mode, ("async", "sync")),
                ("액션 재생 Hz", self.rate, None),
                ("명령 전송 Hz", self.hz, None),
                ("블렌드 스텝", self.blend, None),
                ("실행 스텝 (async)", self.exec_steps, ("16", "8")),
                ("시험 시간(초)", self.seconds, None),
            ]
        ):
            fields.columnconfigure(i, weight=1)
            ttk.Label(fields, text=label).grid(row=0, column=i, sticky="w", padx=(0, 8))
            widget = (
                ttk.Combobox(fields, textvariable=var, values=opts, state="readonly", width=7)
                if opts
                else ttk.Entry(fields, textvariable=var, width=6)
            )
            widget.grid(row=1, column=i, sticky="ew", padx=(0, 8))
        speeds = ttk.Frame(form)
        speeds.pack(fill="x", pady=(7, 0))
        for label, var in (("시험 속도 (%)", self.trial_speed), ("시작 자세 이동 속도 (%)", self.home_speed)):
            ttk.Label(speeds, text=label).pack(side="left", padx=(0, 4))
            ttk.Spinbox(speeds, from_=1, to=100, increment=1, textvariable=var, width=5).pack(
                side="left", padx=(0, 16)
            )
        ttk.Label(speeds, text="초기 한계 복구 최대 10% · 이동 100% = 관절 최대 속도", foreground=MUTED).pack(side="left")
        options = ttk.Frame(form)
        options.pack(fill="x", pady=(5, 0))
        ttk.Checkbutton(options, text="청크 평활 (팔 관절)", variable=self.smooth).pack(side="left", padx=(0, 16))
        ttk.Checkbutton(
            options, text="학습 시작 자세로 바로 이동 · 그리퍼 닫기  (끄면 영점)", variable=self.start_pose
        ).pack(side="left", padx=(0, 16))
        ttk.Label(options, text="데이터 수집 속도는 100%입니다", foreground=MUTED).pack(side="left")
        ttk.Checkbutton(form, text="종료 후 기본 시작 자세로 복귀", variable=self.return_home).pack(anchor="w")
        ttk.Checkbutton(
            form, text="출발 구간 정지 건너뛰기 · 출발 정체 완화 (async)", variable=self.idle_skip
        ).pack(anchor="w")
        floor_row = ttk.Frame(form)
        floor_row.pack(fill="x", pady=(5, 0))
        ttk.Label(floor_row, text="첫 접근 높이 하한 · 작업별 (mm)").pack(side="left", padx=(0, 8))
        self.floor_box = ttk.Spinbox(floor_row, from_=0, to=300, increment=1, textvariable=self.first_floor, width=6)
        self.floor_box.pack(side="left", padx=(0, 12))
        ttk.Label(floor_row, text="좌우 한계 y (mm)").pack(side="left", padx=(0, 3))
        self.y_box = ttk.Spinbox(floor_row, from_=-150, to=150, increment=1, textvariable=self.first_y, width=6)
        self.y_box.pack(side="left", padx=(0, 12))
        ttk.Label(floor_row, text="서랍 작업 전용 · 그리퍼가 처음 열린 뒤 닫힐 때까지 · 높이 0 = 끔 · "
                                  "y는 작을수록 오른쪽에서 잡음, 빈칸 = 끔", foreground=MUTED).pack(side="left")
        ttk.Label(
            form, text="액션 사이를 B-spline으로 보간합니다. async는 겹치는 액션 스텝을 블렌딩합니다.", foreground=MUTED
        ).pack(anchor="w", pady=(5, 0))
        row = ttk.Frame(form)
        row.pack(fill="x", pady=(8, 0))
        self.trial_btn = ttk.Button(
            row, text="실기 시험 시작", style="Go.TButton", command=self.trial
        )
        self.trial_btn.pack(side="left")
        self.done_btn = ttk.Button(row, text="작업 완료", command=self.finish_task)
        self.done_btn.pack(side="left", padx=(6, 0))
        self.stop_btn = ttk.Button(
            row, text="시험 정지  Esc", style="Stop.TButton", command=self.stop
        )
        self.stop_btn.pack(side="left", padx=6)
        ttk.Label(row, text="시험이 끝나면 카메라와 연결은 유지하고 팔 명령만 차단합니다.", foreground=MUTED).pack(
            side="left", padx=8
        )
        score = ttk.LabelFrame(body, text="실기 결과", padding=(12, 7, 12, 10))
        score.pack(fill="x", pady=(9, 6))
        ttk.Label(score, text="관찰 메모").pack(anchor="w")
        ttk.Entry(score, textvariable=self.note).pack(fill="x", pady=(2, 7))
        row = ttk.Frame(score)
        row.pack(fill="x")
        self.win = ttk.Button(row, text="성공 기록 · 다음", command=lambda: self.score("success"))
        self.lose = ttk.Button(row, text="실패 기록 · 다음", command=lambda: self.score("failure"))
        self.win.pack(side="left")
        self.lose.pack(side="left", padx=5)
        ttk.Label(
            score, text="결과를 기록하면 현재 가중치와 엔진을 삭제합니다.", foreground=MUTED
        ).pack(anchor="w", pady=(5, 0))
        tools = ttk.Frame(body)
        tools.pack(fill="x", pady=3)
        ttk.Button(tools, text="기록 폴더", command=self.reports).pack(side="left")
        self.discard_btn = ttk.Button(tools, text="현재 작업 폐기", command=self.discard)
        self.discard_btn.pack(side="right")
        self.pause_btn = ttk.Button(tools, text="준비 중단", command=self.stop)
        self.pause_btn.pack(side="right", padx=4)

    def build_camera(self):
        ttk.Label(self.camera, text="카메라 입력", font=("Noto Sans CJK KR", 15, "bold")).pack(
            anchor="w"
        )
        ttk.Label(
            self.camera,
            text="모델에 들어가는 256×256 RGB 영상입니다. 카메라·로봇을 연결하면 시험과 시험 사이에도 계속 표시됩니다.",
        ).pack(anchor="w", pady=4)
        ttk.Label(self.camera, textvariable=self.station_text, foreground=MUTED).pack(anchor="w")
        row = ttk.Frame(self.camera)
        row.pack(fill="x", pady=6)
        self.live_btn = ttk.Button(row, text="카메라·로봇 연결", style="Go.TButton", command=self.toggle_station)
        self.live_btn.pack(side="left")
        self.snap_btn = ttk.Button(
            row, text="두 카메라 다시 촬영", command=lambda: self.start("probe")
        )
        self.snap_btn.pack(side="left", padx=6)
        ttk.Button(row, text="별도 창으로 보기", command=self.open_camera_window).pack(side="left")
        self.reference = None
        if Image is not None and (REFERENCE / "usb_front.png").is_file():
            with Image.open(REFERENCE / "usb_front.png") as source:
                self.reference = source.convert("RGB")
            ttk.Checkbutton(
                row, text="학습 때 외부 카메라 화면 겹쳐 보기", variable=self.overlay,
                command=lambda: self.update_snapshots(force=True),
            ).pack(side="left", padx=14)
        self.camera_views = []
        self.camera_shown = {}
        self.camera_window = None
        self.add_camera_view(self.camera)
        ttk.Label(
            self.camera,
            text="겹쳐 보기에서 책상 모서리와 로봇 받침이 하나로 겹치도록 외부 카메라를 맞추세요.",
            foreground=MUTED,
        ).pack(anchor="w", pady=(8, 0))

    def add_camera_view(self, parent):
        """Two labelled pictures; every view shows the same frames."""
        row = ttk.Frame(parent)
        row.pack(anchor="w")
        view = {}
        for i, (key, title) in enumerate(CAMERAS):
            ttk.Label(row, text=title).grid(row=0, column=i, sticky="w", padx=(0, 20), pady=5)
            pic = ttk.Label(row, text="촬영 대기", anchor="center")
            pic.grid(row=1, column=i, padx=(0, 20))
            stamp = ttk.Label(row, foreground=MUTED)
            stamp.grid(row=2, column=i, sticky="w")
            view[key] = (pic, stamp)
        self.camera_views.append(view)
        self.update_snapshots(force=True)
        return view

    def open_camera_window(self):
        """Keep the camera input visible while another tab is in use."""
        if self.camera_window is not None:
            self.camera_window.deiconify()
            self.camera_window.lift()
            return
        window = tk.Toplevel(self.root)
        window.title("카메라 입력 · Piper 실기 시험")
        window.configure(bg=BG)
        area = ttk.Frame(window, padding=12)
        area.pack(fill="both", expand=True)
        view = self.add_camera_view(area)

        def closed():
            self.camera_views.remove(view)
            self.camera_window = None
            window.destroy()

        window.protocol("WM_DELETE_WINDOW", closed)
        self.camera_window = window

    def camera_source(self, key):
        """Newest frame of a camera: (path, modification time, live), or None before any capture."""
        newest = None
        for path in (LIVE / (key + ".png"), PREVIEW / (key + ".png")):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if newest is None or mtime > newest[1]:
                newest = (path, mtime, path.parent == LIVE and time.time() - mtime < 2.0)
        return newest

    def camera_image(self, path, overlay):
        if Image is None:
            return tk.PhotoImage(file=str(path))
        with Image.open(path) as source:
            image = source.convert("RGB")
        if overlay:
            image = Image.blend(image, self.reference.resize(image.size), 0.5)
        if image.size != (VIEW, VIEW):
            image = image.resize((VIEW, VIEW), Image.BILINEAR)
        return ImageTk.PhotoImage(image)

    def update_snapshots(self, force=False):
        for key, _ in CAMERAS:
            source = self.camera_source(key)
            if source is None:
                continue
            path, mtime, live = source
            overlay = bool(self.overlay.get() and key == "usb_front" and self.reference is not None)
            shown = (str(path), mtime, live, overlay)
            if not force and self.camera_shown.get(key) == shown:
                continue
            try:
                image = self.camera_image(path, overlay)
            except (OSError, SyntaxError, ValueError, tk.TclError):
                continue  # The frame is being replaced; the next poll shows it.
            self.camera_shown[key] = shown
            clock = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))
            text = ("실시간 · " if live else "정지 화면 · ") + clock + (" · 학습 화면 겹침" if overlay else "")
            for view in self.camera_views:
                label, stamp = view[key]
                label.configure(image=image, text="")
                label.image = image
                stamp.configure(text=text)

    def build_env(self):
        area = self.env
        ttk.Label(area, text="환경 준비", font=("Noto Sans CJK KR", 15, "bold")).pack(anchor="w")
        self.envline = tk.StringVar()
        ttk.Label(area, textvariable=self.envline, foreground=MUTED, wraplength=900).pack(
            anchor="w", pady=6
        )
        row = ttk.Frame(area)
        row.pack(fill="x", pady=(2, 4))
        self.check_btn = ttk.Button(
            row,
            text="GPU 환경 점검",
            command=lambda: self.start("check", "--dataset", self.dataset.get()),
        )
        self.install_btn = ttk.Button(row, text="Orin 환경 설치", command=self.install)
        self.probe_btn = ttk.Button(
            row, text="카메라 · CAN 수신 점검", command=lambda: self.start("probe")
        )
        for b in (self.check_btn, self.install_btn, self.probe_btn):
            b.pack(side="left", padx=(0, 6))
        ttk.Label(
            area, text="카메라·로봇이 연결된 동안에는 카메라를 따로 열 수 없어 점검 버튼이 꺼집니다.", foreground=MUTED
        ).pack(anchor="w", pady=(0, 14))
        ttk.Label(area, text="변환 · 수치 비교 입력", font=("Noto Sans CJK KR", 13, "bold")).pack(
            anchor="w"
        )
        ttk.Label(
            area,
            text="기본 표본은 로컬 보리차 병 녹화의 첫 32프레임입니다. 실기 시험은 연결된 카메라와 관절 피드백을 사용합니다.",
            wraplength=880,
        ).pack(anchor="w", pady=(4, 6))
        row = ttk.Frame(area)
        row.pack(fill="x")
        ttk.Entry(row, textvariable=self.dataset).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="폴더 선택", command=self.browse).pack(side="left", padx=5)
        ttk.Button(row, text="기본 표본", command=lambda: self.dataset.set(str(SAMPLE))).pack(
            side="left"
        )
        ttk.Separator(area).pack(fill="x", pady=20)
        for line in (
            "전처리   검은 정사각 여백 → 256×256 → 중앙 95% → 256×256",
            "관절 입력   joint 1·2·3 / joint 5·6 / gripper  ·  joint 4는 실측 위치 유지",
            "검증 기록   작업 지시, 실기 성공·실패, 액션, 추론 지연, 수치 비교 결과",
        ):
            ttk.Label(area, text=line, wraplength=900).pack(anchor="w", pady=4)
        ttk.Label(area, textvariable=self.root_text, wraplength=900).pack(anchor="w", pady=4)

    def append(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text.rstrip() + "\n")
        if int(self.log.index("end-1c").split(".")[0]) > 400:
            self.log.delete("1.0", "60.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    # ------------------------------------------------------- experiment state
    def activate(self):
        """Show the selected experiment: its saved settings, checkpoints and tabs."""
        p = self.p
        path = p.root / "panel.json"
        try:
            self.cfg = read(path) if path.exists() else {}
        except (OSError, ValueError):
            self.cfg = {}
        cfg = self.cfg
        self.pending = [s for s in cfg.get("pending", []) if s in p.steps] if p.matches_model(cfg) else []
        saved = str(cfg.get("task", "")).strip()
        if p.subtask:
            self.task.set(saved if saved in TASKS else TASKS[0])
        else:
            self.task.set(saved if saved in TASKS or (p.matches_model(cfg) and saved) else TASKS[0])
        self.mode.set(cfg.get("mode", "async"))
        self.rate.set(str(cfg.get("rate", DEFAULT_ACTION_HZ)))
        self.hz.set(str(cfg.get("hz", DEFAULT_CONTROL_HZ)))
        self.blend.set(str(cfg.get("blend", DEFAULT_BLEND_STEPS)))
        self.seconds.set(str(cfg.get("seconds", 30)))
        self.home_speed.set(str(cfg.get("home_speed", DEFAULT_HOME_SPEED)))
        # A trial speed saved before the recording speed became the default is replaced once.
        current = cfg.get("settings_rev", 1) >= SETTINGS_REV
        self.trial_speed.set(str(cfg.get("trial_speed", DEFAULT_TRIAL_SPEED) if current else DEFAULT_TRIAL_SPEED))
        self.smooth.set(bool(cfg.get("smooth", True)))
        self.return_home.set(cfg.get("return_home", True))
        self.idle_skip.set(bool(cfg.get("idle_skip", True)))
        self.exec_steps.set("8" if str(cfg.get("exec_steps", "16")) == "8" else "16")
        saved_floors = cfg.get("task_floors")
        self.task_floors = {task: str(text) for task, text in saved_floors.items() if task in DEFAULT_FIRST_FLOOR} \
            if isinstance(saved_floors, dict) else {}
        saved_ys = cfg.get("task_ys")
        self.task_ys = {task: str(text) for task, text in saved_ys.items() if task in DEFAULT_FIRST_FLOOR} \
            if isinstance(saved_ys, dict) else {}
        self.floor_task = None
        self.show_task_floor()
        self.start_pose.set(cfg.get("start_pose", "training") == "training")
        self.dataset.set(cfg.get("dataset", str(SAMPLE)))
        self.execution_profile.set(cfg.get("execution_profile", p.default_execution_profile))
        self.note.set("")
        self.profile_var.set(p.name)
        self.repo_text.set(f"GR00T N1.7  /  {p.repo}")
        self.root_text.set(f"SSD 작업 위치   {p.root}")
        self.tree.delete(*self.tree.get_children())
        for step in reversed(p.steps):
            self.tree.insert("", "end", iid=str(step), values=(f"{step:,}", "대기"))
        self.task_main.pack_forget()
        self.task_sub.pack_forget()
        (self.task_sub if p.subtask else self.task_main).pack(fill="x")
        if p.subtask:
            self.tabs.add(self.manual_tab)  # restores the hidden tab at its place
            self.tabs.hide(self.exp_tab)  # the control-scheme experiment uses the main-task model
            self.tabs.tab(self.work, text="   체크포인트 · 시험 설정   ")
            self.manual.load(cfg)
            self.tabs.select(self.manual_tab)
        else:
            self.tabs.hide(self.manual_tab)
            self.tabs.add(self.exp_tab)
            self.tabs.tab(self.work, text="   실기 검증   ")
            self.tabs.select(self.work)
        self.restore_selection()
        try:
            save(PANEL_STATE, {"profile": p.name})
        except OSError:
            pass

    def switch_profile(self):
        name = self.profile_var.get()
        if name == self.p.name:
            return
        if self.proc is not None or self.station_queue:
            self.profile_var.set(self.p.name)
            messagebox.showinfo("실험 전환", "진행 중인 작업이 끝난 뒤 전환하세요.")
            return
        self.stash()
        leaving = self.p
        self.p = self.profiles[name]
        self.activate()
        self.append(f"실험 전환 · {leaving.title} → {self.p.title}")
        self.refresh()  # Show the new experiment's server state before the old server stops.
        # Keep one TensorRT server on the GPU: stop the server of the experiment we left.
        job = leaving.active()
        try:
            phase = server_status(job, leaving)[0] if job else "off"
        except (OSError, ValueError, KeyError, sp.SubprocessError):
            phase = "unknown"
        if job and phase != "off":
            self.append(f"{leaving.title} TensorRT 서버를 종료합니다 · checkpoint-{job['step']}")
            self.start("server-stop", "--id", job["id"], prof=leaving)
        self.refresh()

    def keep_task_floor(self):
        """Store the field under the drawer task it belongs to."""
        if self.floor_task in DEFAULT_FIRST_FLOOR:
            self.task_floors[self.floor_task] = self.first_floor.get().strip()
            self.task_ys[self.floor_task] = self.first_y.get().strip()
        return self.task_floors

    def show_task_floor(self):
        """Called when the task changes: the field is usable for the drawer tasks only."""
        task = self.task.get().strip()
        if task != self.floor_task:
            self.keep_task_floor()
            self.floor_task = task
            self.first_floor.set(self.task_floors.get(task, DEFAULT_FIRST_FLOOR.get(task, "0")))
            self.first_y.set(self.task_ys.get(task, DEFAULT_FIRST_Y.get(task, "")))
        for box in (self.floor_box, self.y_box):
            if box is not None:
                box.configure(state="normal" if task in DEFAULT_FIRST_FLOOR else "disabled")

    def stash(self):
        p = self.p
        data = {
            "repo": p.repo,
            "revision": p.revision,
            "pending": self.pending,
            "task": self.task.get(),
            **({"instruction": self.manual.selected.get(), "instruction_slot": list(self.manual.slot)}
               if p.subtask else {}),
            "mode": self.mode.get(),
            "rate": self.rate.get(),
            "hz": self.hz.get(),
            "blend": self.blend.get(),
            "seconds": self.seconds.get(),
            "home_speed": self.home_speed.get(),
            "trial_speed": self.trial_speed.get(),
            "smooth": self.smooth.get(),
            "return_home": self.return_home.get(),
            "idle_skip": self.idle_skip.get(),
            "exec_steps": self.exec_steps.get(),
            "task_floors": self.keep_task_floor(),
            "task_ys": self.task_ys,
            "start_pose": "training" if self.start_pose.get() else "zero",
            "settings_rev": SETTINGS_REV,
            "dataset": self.dataset.get(),
            "execution_profile": self.execution_profile.get(),
        }
        save(p.root / "panel.json", data)
        self.cfg = data

    def restore_selection(self):
        p = self.p
        j = p.active()
        steps = list(self.pending) or ([j["step"]] if j and p.matches_model(j) else [max(p.steps)])
        self.tree.selection_set([str(s) for s in steps if s in p.steps])

    def refresh(self):
        self.update_snapshots()
        p = self.p
        j = p.active()
        foreign = bool(j) and not p.matches_model(j)
        stage = "legacy" if foreign else j["stage"] if j else ""
        free = shutil.disk_usage(BENCH_ROOT)
        self.space.set(f"SSD 여유  {free.free / GIB:.1f} GiB")
        exists = (Path(gpu_env()["VIRTUAL_ENV"]) / "bin/python").is_file()
        self.envline.set(
            "GPU 환경 경로가 있습니다. 점검 버튼으로 CUDA와 TensorRT를 확인하세요."
            if exists
            else "GR00T GPU 환경 설치가 필요합니다. 설치 버튼을 누르면 Jetson 터미널에서 관리자 암호를 입력할 수 있습니다."
        )
        busy = self.proc is not None
        if not busy:
            try:
                self.server_phase = server_status(j, p)[0] if j else "off"
            except (OSError, ValueError, KeyError, sp.SubprocessError):
                self.server_phase = "unknown"
        phase = self.server_phase
        self.server_text.set(f"TensorRT 서버 · {SERVER_LABELS[phase]}")
        link = self.station_phase
        returning = self.trial_phase == "returning"
        arm_status = "기본 자세 복귀 중" if returning else ("팔 명령 전송 중" if self.arm_live else "팔 명령 차단")
        if link == "ready":
            station = "연결됨 · " + arm_status
        elif link == "connecting":
            station = "연결 중" + (" · 연결되면 시험을 시작합니다" if self.station_queue else "")
        elif link == "closing":
            station = "연결 해제 중"
        else:
            station = "연결 안 됨 · 시험을 시작하면 자동으로 연결합니다"
        self.station_text.set("카메라·로봇 · " + station)
        self.arm_text.set(arm_status)
        self.arm_badge.configure(bg=ARM_ON if self.arm_live or returning else ARM_OFF)
        if self.op == "trial":
            self.header_stop.pack(side="right", padx=8)
        else:
            self.header_stop.pack_forget()
        if not busy and not self.station_queue:
            self.status.set(
                f"{p.title} · checkpoint-{j['step']}  ·  {STAGE[stage]}"
                if j
                else ("체크포인트 준비" if exists else "Orin 환경 설치 필요")
            )
        if j:
            desc = (
                str(j["step"])
                + f" 스텝  ·  대기열 {len([s for s in self.pending if s != j['step']])}개"
            )
            report = p.job_paths(j)[1]
            num = report / "numeric.json"
            desc += "  ·  K/V 재사용" if j.get("execution_profile") == "optimized" else "  ·  기본 엔진"
            if num.exists():
                numeric = read(num)
                desc += f"  ·  cosine {numeric['cosine']} ({numeric['status']})"
            timing = report / "timing.json"
            if timing.is_file():
                stats = read(timing)
                desc += (f"  ·  액션 헤드 {stats['action_head']['mean_ms']:.1f} ms"
                         f" / 전체 {stats['e2e']['mean_ms']:.1f} ms")
        else:
            desc = (
                "환경 · 장치 탭에서 GPU 환경을 설치하세요."
                if not exists
                else "왼쪽에서 준비할 가중치를 선택하세요."
            )
        self.detail.set(desc)
        if busy and self.op == "prepare" and j:
            self.status.set(f"{p.title} · checkpoint-{j['step']}  ·  {STAGE[stage]}")
        self.progress["value"] = {
            "download": 0,
            "export": 1,
            "build": 2,
            "verify": 3,
            "ready": 4,
            "cleanup": 5,
        }.get(stage, 0)
        done = {}
        for f in sorted((p.root / "reports").glob("*/result.json"), key=lambda f: f.stat().st_mtime):
            r = read(f)
            if not p.matches_model(r):
                continue
            done[r["checkpoint"]] = "실기 성공" if r["outcome"] == "success" else "실기 실패"
        for step in p.steps:
            state = (
                STAGE[stage]
                if j and not foreign and j["step"] == step
                else ("예약" if step in self.pending else done.get(step, "대기"))
            )
            self.tree.item(str(step), values=(f"{step:,}", state))
        row = {}
        if j and j.get("last_trial"):
            path = p.job_paths(j)[1] / j["last_trial"] / "trial.json"
            if path.is_file():
                row = read(path)
                self.detail.set(desc + f"  ·  최근 시험 명령 {row['actions_executed']}회")
        scored = bool(
            not busy
            and stage == "ready"
            and row.get("execute")
            and row.get("actions_executed", 0) > 0
            # Experiment runs are scored in their tab; these buttons would delete the checkpoint.
            and not self.experiment_run(j)
        )
        waiting = bool(self.station_queue)
        link_free = self.station is None
        link_toggle = self.op != "trial" and not waiting and link in ("off", "connecting", "ready")
        for b, allowed in [
            (self.prepare_btn, not busy and not waiting and stage not in ("ready", "legacy")),
            (self.server_start_btn, not busy and stage == "ready" and phase in ("off", "failed")),
            (self.server_stop_btn, not busy and phase in ("starting", "ready", "failed")),
            (self.trial_btn, self.can_start_trial(j)),
            (
                self.win,
                scored
                and row.get("abort_reason")
                in ("duration_complete", "manual_stop", "hold_stop:GUI", "quit_requested"),
            ),
            (self.lose, scored),
            (self.done_btn, self.can_finish_task()),
            (self.stop_btn, self.op == "trial" or waiting),
            (self.pause_btn, self.op == "prepare"),
            (self.discard_btn, not busy and not waiting and bool(j)),
            (self.install_btn, not busy and phase in ("off", "failed")),
            (self.check_btn, not busy),
            (self.probe_btn, not busy and link_free),
            (self.snap_btn, not busy and link_free),
            (self.live_btn, link_toggle),
            (self.station_btn, link_toggle),
            *((b, not busy and not waiting) for b in self.profile_buttons),
        ]:
            b.state(["!disabled" if allowed else "disabled"])
        for b in (self.live_btn, self.station_btn):
            b.configure(
                text="카메라·로봇 연결" if link_free else "연결 해제",
                style="Go.TButton" if link_free else "TButton",
            )
        if p.subtask:
            self.manual.refresh()
        else:
            self.experiment.refresh()
        self.voice.refresh()

    def experiment_run(self, job):
        """True when the job's last trial was a run of the control-scheme experiment tab."""
        try:
            return "experiment" in read(self.p.job_paths(job)[1] / job["last_trial"] / "settings.json")
        except (OSError, ValueError, KeyError, TypeError):
            return False

    # ---------------------------------------------------------------- actions
    def browse(self):
        path = filedialog.askdirectory(title="GR00T LeRobot v2.1 데이터셋")
        if path:
            self.dataset.set(path)

    def reports(self):
        j = self.p.active()
        path = self.p.job_paths(j)[1] if j else self.p.root / "reports"
        sp.Popen(["xdg-open", str(path)], stdout=sp.DEVNULL, stderr=sp.DEVNULL)

    def server_command(self, op):
        job = self.p.active()
        if job:
            self.start(op, "--id", job["id"])

    def install(self):
        if messagebox.askokcancel(
            "Orin 환경 설치",
            "NVIDIA의 JetPack 7.2 설치 프로그램을 열까요? 시스템 CUDA 패키지와 SSD의 GR00T 가상환경을 설치합니다.",
        ):
            self.start("install")

    def prepare(self):
        p = self.p
        j = p.active()
        if j and j["stage"] == "cleanup":
            self.start("cleanup", "--id", j["id"])
            return
        selected = list(map(int, self.tree.selection()))
        if j:
            self.pending = [j["step"]] + [s for s in selected if s != j["step"]]
        else:
            self.pending = sorted(selected, reverse=True)
        if not self.pending:
            messagebox.showinfo("체크포인트 선택", "준비할 체크포인트를 선택하세요.")
            return
        self.stash()
        self.start_prepare(j)

    def start_prepare(self, job=None):
        execution = job.get("execution_profile", "baseline") if job else self.execution_profile.get()
        self.start("prepare", "--step", str(self.pending[0]), "--dataset", self.dataset.get(),
                   "--execution-profile", execution)

    def can_start_trial(self, job=None):
        if (self.closing or self.confirming_trial or self.p.name != "main"
                or self.proc is not None or self.station_queue or self.server_phase != "ready"
                or self.station_phase not in ("off", "ready")):
            return False
        job = self.p.active() if job is None else job
        return bool(job and job["stage"] == "ready" and self.p.matches_model(job))

    def trial_request(self, instruction, quiet=False, *, job=None):
        p = self.p
        j = p.active() if job is None else job
        if not j:
            return None
        try:
            home_speed = validate_speed_percent(int(self.home_speed.get()))
            trial_speed = validate_speed_percent(int(self.trial_speed.get()))
            hz = float(self.hz.get())
            rate = float(self.rate.get())
            blend = int(self.blend.get())
            sec = float(self.seconds.get())
            drawer = not p.subtask and instruction.strip() in DEFAULT_FIRST_FLOOR
            first_floor = float(self.first_floor.get() or 0) if drawer else 0.0
            if not 0 <= first_floor <= 300:
                raise ValueError
            y_text = self.first_y.get().strip().replace("−", "-") if drawer else ""
            first_y = float(y_text) if y_text else None
            if first_y is not None and not -150 <= first_y <= 150:
                raise ValueError
            if not (
                1 <= hz <= 200
                and 1 <= rate <= 60
                and 0 <= blend <= 15
                and 1 <= sec <= 600
                and (self.task.get() if p.subtask else instruction).strip()
            ):
                raise ValueError
        except ValueError:
            if not quiet:
                messagebox.showerror(
                    "시험 설정",
                    "작업 지시와 범위를 확인하세요. 속도 1~100% 정수, 액션 1~60 Hz, 제어 1~200 Hz, 블렌드 0~15, 시간 1~600초, 높이 하한 0~300 mm, 좌우 한계 -150~150 mm입니다.",
                )
            return None
        return (
            "trial",
            "--id",
            j["id"],
            "--task",
            instruction,
            *(("--main-task", self.task.get()) if p.subtask else ()),
            "--mode",
            self.mode.get(),
            "--action-hz",
            str(rate),
            "--control-hz",
            str(hz),
            "--blend",
            str(blend),
            "--seconds",
            str(sec),
            "--home-speed",
            str(home_speed),
            "--trial-speed",
            str(trial_speed),
            "--start-pose",
            "training" if self.start_pose.get() else "zero",
            "--smooth" if self.smooth.get() else "--no-smooth",
            "--return-home" if self.return_home.get() and not p.subtask else "--no-return-home",
            "--idle-skip" if self.idle_skip.get() and not p.subtask else "--no-idle-skip",
            "--exec-steps",
            self.exec_steps.get(),
            f"--first-open-floor={first_floor}",
            *(() if first_y is None else (f"--first-open-y-max={first_y}",)),
        )

    def trial(self):
        p = self.p
        j = p.active()
        if not j:
            return
        instruction = self.manual.selected.get() if p.subtask else self.task.get()
        request = self.trial_request(instruction, job=j)
        if request is None:
            return
        home_speed = int(self.home_speed.get())
        trial_speed = int(self.trial_speed.get())
        rate, hz, sec = (float(var.get()) for var in (self.rate, self.hz, self.seconds))
        prompt = f"{self.task.get()}\n첫 하위 지시 · {instruction}" if p.subtask else instruction
        move = (
            f"현재 자세에서 학습 시작 자세로 바로 이동하고 그리퍼를 닫습니다. 이동 속도 설정은 {home_speed}%입니다."
            if self.start_pose.get()
            else f"여섯 관절이 영점(0°)으로 이동합니다. 이동 속도 설정은 {home_speed}%이고 그리퍼는 현재 상태를 유지합니다."
        )
        after = ("작업 완료 또는 시간 종료 시 기본 시작 자세로 복귀합니다. 복귀 중에도 Esc로 정지할 수 있습니다."
                 if "--return-home" in request else "시험 종료 후 현재 자세를 유지합니다.")
        self.confirming_trial = True
        try:
            confirmed = messagebox.askokcancel(
                "Piper 실기 구동",
                f"[{p.title}] checkpoint-{j['step']}으로 실제 팔을 구동합니다.\n\n"
                f"{move}\n"
                f"도착 후 시험을 시작합니다.\n{prompt}\n"
                f"{self.mode.get()} · 액션 {rate:g} Hz · 제어 {hz:g} Hz · {sec:g}초 · 시험 속도 설정 {trial_speed}%"
                f" · 청크 평활 {'켬' if self.smooth.get() else '끔'}"
                f" · 정지 구간 건너뛰기 {'켬' if '--idle-skip' in request and self.mode.get() == 'async' else '끔'}"
                f" · 첫 접근 높이 하한 {next(a.split('=')[1] for a in request if a.startswith('--first-open-floor'))} mm"
                f" · 좌우 한계 y {next((a.split('=')[1] for a in request if a.startswith('--first-open-y-max')), '끔')}\n\n"
                "이동 경로와 작업 공간을 확인하세요. Esc로 정지할 수 있습니다.\n"
                f"{after}",
            )
        finally:
            self.confirming_trial = False
        if not confirmed:
            return
        self.stash()
        self.run_request(request)

    def start_voice_trial(self, command) -> bool:
        try:
            job = self.p.active()
            if command not in TASKS or not job or not self.can_start_trial(job):
                return False
            self.task.set(command)
            request = self.trial_request(command, quiet=True, job=job)
            if request is None:
                return False
            self.stash()
        except (OSError, ValueError) as exc:
            self.append(f"음성 시험 설정 오류 · {exc}")
            return False
        return self.run_request(request, quiet=True)

    def run_request(self, request, *, quiet=False):
        """Start a workflow trial now, or once the camera/robot connection is ready. False if it cannot."""
        if self.station_phase == "ready":
            return self.start(*request, quiet=quiet)
        # The trial starts when the camera/robot connection reports ready.
        self.station_queue = request
        self.status.set("카메라·로봇 연결 중 · 연결되면 시험을 시작합니다")
        if self.station is None and not self.station_connect(quiet=quiet):
            self.station_queue = None
            self.refresh()
            return False
        self.refresh()
        return True

    def score(self, outcome):
        j = self.p.active()
        if j:
            self.start("score", "--id", j["id"], "--outcome", outcome, "--note", self.note.get())

    def discard(self):
        j = self.p.active()
        if j and messagebox.askyesno(
            "체크포인트 폐기",
            f"checkpoint-{j['step']}의 가중치와 변환 파일을 지울까요? 기록은 보관하며 대기열을 중단합니다.",
        ):
            self.pending = []
            self.stash()
            self.start("discard", "--id", j["id"])

    def start(self, op, *args, prof=None, quiet=False):
        if self.proc:
            return False
        prof = prof or self.p
        labels = {
            "server-start": "TensorRT 서버 시작 요청",
            "server-stop": "TensorRT 서버 종료 중",
            "prepare": "체크포인트 준비 중",
            "check": "GPU 환경 점검 중",
            "install": "Orin 환경 설치 중",
            "probe": "실제 장치 수신 점검 중",
            "trial": "실기 시험 시작 중",
            "score": "결과 저장 중",
            "discard": "작업 정리 중",
            "cleanup": "작업 정리 중",
        }
        cmd = [sys.executable, "-u", str(HERE / "workflow.py"), op, *map(str, args)]
        if op == "install":
            cmd = [
                "gnome-terminal",
                "--wait",
                "--",
                "bash",
                "-c",
                'bash "$@" || { echo "설치 실패. Enter를 누르면 닫힙니다."; read -r; exit 1; }',
                "setup",
                str(HERE / "setup.sh"),
                str(BENCH_ROOT),
                str(GROOT),
            ]
        env = dict(os.environ, PIPER_BENCH_PROFILE=prof.name, PYTHONDONTWRITEBYTECODE="1")
        try:
            self.proc = sp.Popen(
                cmd,
                stdout=sp.PIPE,
                stderr=sp.STDOUT,
                stdin=sp.PIPE,
                text=True,
                errors="replace",
                start_new_session=True,
                env=env,
            )
        except OSError as e:
            if quiet:
                self.append(f"시작 오류 · {e}")
            else:
                messagebox.showerror("시작 오류", str(e))
            return False
        self.op = op
        if op == "trial":
            self.trial_returns = "--return-home" in args
            self.trial_phase = "starting"
        if op == "trial" and self.p.subtask:
            self.manual.started()
            self.tabs.select(self.manual_tab)
        self.status.set(labels[op])
        self.append(labels[op] + ("" if prof is self.p else f" · {prof.title}"))
        self.refresh()
        process = self.proc

        def drain():
            for line in process.stdout:
                self.messages.put(("log", line))
            self.messages.put(("end", process.wait()))

        threading.Thread(target=drain, daemon=True).start()
        return True

    def can_finish_task(self):
        if self.station_queue:
            return "--return-home" not in self.station_queue
        # arm_live covers a missed "실기 시험 중" log line: the station reports the armed state itself.
        running = self.trial_phase == "running" or (self.trial_phase == "starting" and self.arm_live)
        return self.op == "trial" and (not self.trial_returns or running)

    def finish_task(self):
        if not self.can_finish_task():
            return
        if self.station_queue or not self.trial_returns:
            self.voice.declared_done = self.voice.trial_active
            self.stop()
            return
        try:
            self.proc.stdin.write("done\n")
            self.proc.stdin.flush()
        except (OSError, ValueError):
            return
        self.trial_phase = "finishing"
        self.status.set("작업 완료 요청 중")
        self.refresh()

    def stop(self):
        if not self.proc:
            if self.station_queue:
                self.station_queue = None
                self.status.set("시험 시작을 취소했습니다 · 카메라·로봇 연결은 계속 진행합니다")
                self.experiment.request_dropped()
                self.voice.trial_ended(0)
                self.refresh()
            return
        if self.op == "trial":
            if self.proc.poll() is not None or self.proc.stdin.closed:
                return
            self.trial_phase = "stopping"
            try:
                self.proc.stdin.write("stop\n")
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            self.status.set("시험 정지 요청 중")
            if self.p.subtask:
                self.manual.stopping = True
                self.manual.refresh()
        elif self.op == "prepare":
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    # ------------------------------------------------- camera/robot station
    def toggle_station(self):
        if self.station is None:
            self.station_connect()
        else:
            self.station_disconnect()

    def station_connect(self, *, quiet=False):
        if self.station is not None:
            return True
        if not ROBOT_PY.is_file():
            error = f"로봇 실행 환경이 없습니다.\n{ROBOT_PY}"
            if quiet:
                self.append(error)
            else:
                messagebox.showerror("카메라·로봇 연결", error)
            return False
        try:
            self.station = sp.Popen(
                [str(ROBOT_PY), "-u", str(HERE / "robot.py"), "station"],
                cwd=str(HERE),
                stdin=sp.PIPE,
                stdout=sp.PIPE,
                stderr=sp.STDOUT,
                text=True,
                errors="replace",
                start_new_session=True,
                env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
            )
        except OSError as e:
            if quiet:
                self.append(f"카메라·로봇 연결 오류 · {e}")
            else:
                messagebox.showerror("카메라·로봇 연결", str(e))
            return False
        self.station_phase = "connecting"
        self.arm_live = False
        self.append("카메라·로봇 연결 시작 · 카메라를 여는 데 10초쯤 걸립니다")
        process = self.station

        def drain():
            for line in process.stdout:
                self.messages.put(("station", line))
            self.messages.put(("station-end", process.wait()))

        threading.Thread(target=drain, daemon=True).start()
        self.refresh()
        return True

    def station_disconnect(self):
        if self.station is None or self.op == "trial" or self.station_phase == "closing":
            return
        self.station_queue = None
        self.station_phase = "closing"
        self.station_closing_since = time.monotonic()
        try:
            self.station.stdin.write("quit\n")
            self.station.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        self.refresh()

    def station_line(self, line):
        text = line.strip()
        if text == "STATION_READY":
            self.station_phase = "ready"
            self.append("카메라·로봇 연결 완료 · 시험 사이에는 팔 명령을 차단합니다")
            request, self.station_queue = self.station_queue, None
            if request and not (self.proc is None and not self.closing
                                and self.start(*request, quiet=self.voice.trial_active)):
                self.experiment.request_dropped()
                self.voice.trial_ended(1)
        elif text.startswith("STATION_ARM "):
            self.arm_live = text.endswith(" on")
        elif text.startswith("STATION_TRIAL "):
            pass
        elif text:
            self.append(text)

    def station_ended(self, code):
        self.station = None
        self.station_phase = "off"
        self.station_closing_since = None
        self.arm_live = False
        if code != 0:
            self.append(f"카메라·로봇 연결이 끊겼습니다 (코드 {code}). 카메라를 다른 프로그램이 쓰는지 확인하세요.")
        if self.station_queue:
            self.station_queue = None
            self.status.set("카메라·로봇 연결 실패 · 시험을 시작하지 않았습니다")
            self.experiment.request_dropped()
            self.voice.trial_ended(code or 1)

    # ------------------------------------------------------------------ loop
    def poll(self):
        if SHOW_PANEL.exists():
            try:
                wanted = SHOW_PANEL.read_text(encoding="utf-8").strip()
            except OSError:
                wanted = ""
            SHOW_PANEL.unlink(missing_ok=True)
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
            if wanted in self.profiles and wanted != self.p.name and self.proc is None and not self.station_queue:
                self.profile_var.set(wanted)
                self.switch_profile()
        changed = False
        while not self.messages.empty():
            kind, data = self.messages.get()
            changed = True
            if kind == "station":
                self.station_line(data)
                continue
            if kind == "station-end":
                self.station_ended(data)
                continue
            if kind == "voice":
                self.voice.handle_line(data)
                continue
            if kind == "voice-end":
                self.voice.worker_ended(data)
                continue
            if kind == "log":
                if self.p.subtask and self.op == "trial" and data.startswith("SUBTASK_APPLIED "):
                    self.manual.acknowledge(data)
                    continue
                self.append(data)
                if self.op == "trial":
                    if "시작 자세 이동 중" in data:
                        self.status.set("Piper 학습 시작 자세로 이동 중")
                    elif "기본자세 이동 중" in data:
                        self.status.set("Piper 영점 이동 중")
                    elif "정지 잡음 기록 중" in data:
                        self.status.set("정지 잡음 기록 중 · 시작 자세 유지")
                    elif "기본 시작 자세로 복귀 중" in data and self.trial_phase != "stopping":
                        self.trial_phase = "returning"
                        self.status.set("기본 시작 자세로 복귀 중")
                    elif data.strip() == "기본 시작 자세 도착":
                        self.voice.declared_done = self.voice.trial_active
                        self.status.set("기본 시작 자세 도착")
                    elif data.startswith("실기 시험 중 · 시험 속도") and self.trial_phase == "starting":
                        self.trial_phase = "running"
                        self.status.set("Piper 실기 시험 중")
                continue
            op = self.op
            try:
                self.proc.stdin.close()
            except BrokenPipeError:
                pass  # The child may have exited before reading the last stop request.
            self.proc.stdout.close()
            self.proc = None
            self.op = None
            self.trial_phase = None
            if op == "trial" and self.p.subtask:
                self.manual.finished()
            if op == "trial":
                self.experiment.trial_ended(data)
                self.voice.trial_ended(data)
            if data != 0:
                self.append(f"작업 중단 (코드 {data}). 원인을 확인한 뒤 재시도하세요.")
            elif op in ("score", "cleanup"):
                self.pending = self.pending[1:]
                self.note.set("")
                self.stash()
                if self.pending and not self.closing:
                    self.start_prepare()
            if op == "trial" and self.station is not None:
                self.append("시험 종료 · 카메라와 연결은 유지하고 팔 명령을 차단했습니다")
        if self.closing and self.proc is None:
            if self.station is None:
                self.root.destroy()
                return
            self.station_disconnect()
            if self.station_closing_since and time.monotonic() - self.station_closing_since > 15:
                self.station.terminate()  # SIGTERM still disconnects without moving the arm.
                self.station_closing_since = time.monotonic()
        if changed:
            self.refresh()
        self.experiment.tick()
        self.update_snapshots()
        if int(time.monotonic()) != getattr(self, "last_update", 0):
            self.last_update = int(time.monotonic())
            self.refresh()
        self.root.after(120, self.poll)

    def close(self):
        if self.proc:
            if self.op == "install":
                messagebox.showinfo("설치 진행 중", "설치 터미널을 완료하거나 종료한 후 닫으세요.")
                return
            self.closing = True
            self.voice.shutdown(immediate=True)
            self.stop()
            self.status.set("작업 종료를 기다리는 중")
            return
        self.stash()
        self.closing = True
        self.voice.shutdown(immediate=True)
        if self.station is None:
            self.root.destroy()
            return
        self.station_disconnect()
        self.status.set("카메라·로봇 연결 해제 중")


if __name__ == "__main__":
    wanted = None
    if "--profile" in sys.argv[1:]:
        index = sys.argv.index("--profile")
        wanted = sys.argv[index + 1] if index + 1 < len(sys.argv) else None
        if wanted not in PROFILE_NAMES:
            sys.exit(f"--profile 은 {', '.join(PROFILE_NAMES)} 중 하나입니다.")
    root = tk.Tk()
    try:
        for name in PROFILE_NAMES:
            profile(name).init()
        lock = (BENCH_ROOT / "panel.lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, RuntimeError) as exc:
        if isinstance(exc, BlockingIOError):
            # Bring the open window forward, switched to the requested experiment when idle.
            SHOW_PANEL.write_text(wanted or "", encoding="utf-8")
            root.destroy()
            sys.exit(0)
        messagebox.showerror("Piper 실기 시험", str(exc))
        sys.exit(1)
    Panel(root, wanted)
    root.mainloop()
