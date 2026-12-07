"""PiPER 로봇팔 GUI - 애플 웹사이트 스타일 (화면만 구성, 아무 기능도 연결되어 있지 않음)"""
import os
import sys
import tkinter as tk
from PIL import Image, ImageTk, ImageOps, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
IMG = os.path.join(HERE, "IMG_8385.JPG")
ARM = os.path.join(HERE, "piper_arm.png")

BLACK = "#000000"      # 애플 워치 울트라식 어두운 섹션
NAVBG = "#161617"
ORANGE = "#ff9f0a"
WHITE = "#fbfbfd"      # 페이지 배경
GRAY = "#f5f5f7"       # 섹션 배경
CARD = "#ffffff"
INK = "#1d1d1f"        # 본문
SUB = "#6e6e73"        # 보조 글씨
LINE = "#d2d2d7"
BLUE = "#0071e3"
BLUE_H = "#0077ed"
RED = "#e30000"
GREEN = "#34c759"
FONT = "Pretendard"            # 애플 SF Pro + Apple SD Gothic Neo 느낌의 무료 글꼴
# 첫 화면 문구 글꼴: python3 gui.py [bodoni|montecarlo|greatvibes]
TAG_STYLES = {   # 파일, 글자 크기(px), 자간(글자 크기 비율), 가변 축
    "bodoni":     ("BodoniModa-Italic.ttf", 78, -0.045, [500, 96]),
    "montecarlo": ("MonteCarlo-Regular.ttf", 92, 0.0, None),
    "greatvibes": ("GreatVibes-Regular.ttf", 92, 0.0, None),
}
TAG_STYLE = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] in TAG_STYLES else "bodoni"
W = 1080               # 콘텐츠 폭


def rounded(c, x1, y1, x2, y2, r, **kw):
    pts = [x1+r, y1, x2-r, y1, x2, y1, x2, y1+r, x2, y2-r, x2, y2, x2-r, y2,
           x1+r, y2, x1, y2, x1, y2-r, x1, y1+r, x1, y1]
    return c.create_polygon(pts, smooth=True, **kw)


def lab(master, text, size=12, color=INK, bold=False, bg=CARD, **kw):
    return tk.Label(master, text=text, bg=bg, fg=color, anchor=kw.pop("anchor", "w"),
                    font=(FONT, size, "bold" if bold else "normal"), **kw)


class Card(tk.Canvas):
    """둥근 흰 카드. 내용은 self.body에 넣는다."""
    def __init__(self, master, width, pad=28, fill=CARD, bg=GRAY):
        super().__init__(master, width=width, height=100, bg=bg, highlightthickness=0)
        self.fill, self.pad = fill, pad
        self.body = tk.Frame(self, bg=fill)
        self._win = self.create_window(pad, pad, window=self.body, anchor="nw", width=width-2*pad)
        self.body.bind("<Configure>", lambda e: self.configure(height=self.body.winfo_reqheight() + 2*pad))
        self.bind("<Configure>", self._draw)

    def _draw(self, e):
        self.delete("bg")
        rounded(self, 0, 0, e.width, e.height, 26, fill=self.fill, outline="", tags="bg")
        self.tag_lower("bg")


class Pill(tk.Canvas):
    """알약형 버튼. style: primary(파랑) / soft(회색) / danger"""
    def __init__(self, master, text, w=120, h=40, style="primary", bg=CARD, size=11):
        super().__init__(master, width=w, height=h, bg=bg, highlightthickness=0, cursor="hand2")
        self.t, self.w, self.h, self.style, self.size, self.bgc = text, w, h, style, size, bg
        self._paint(False)
        self.bind("<Enter>", lambda e: self._paint(True))
        self.bind("<Leave>", lambda e: self._paint(False))

    def _paint(self, hv):
        self.delete("all")
        if self.style == "primary":
            fill, fg = (BLUE_H if hv else BLUE), "#ffffff"
        elif self.style == "danger":
            fill, fg = ("#ffe5e5" if hv else "#fff0f0"), RED
        else:
            fill, fg = ("#e8e8ed" if hv else (CARD if self.bgc == GRAY else GRAY)), INK
        rounded(self, 0, 0, self.w, self.h, self.h/2, fill=fill, outline="")
        self.create_text(self.w/2, self.h/2, text=self.t, fill=fg, font=(FONT, self.size, "bold"))


class Link(tk.Label):
    """파란 텍스트 링크 (예: 홈 위치 ›)"""
    def __init__(self, master, text, bg=WHITE, size=14):
        super().__init__(master, text=text, bg=bg, fg=BLUE, cursor="hand2", font=(FONT, size))
        self.bind("<Enter>", lambda e: self.configure(font=(FONT, size, "underline")))
        self.bind("<Leave>", lambda e: self.configure(font=(FONT, size)))


class Bar(tk.Canvas):
    def __init__(self, master, value, w, color=INK, bg=CARD):
        super().__init__(master, width=w, height=6, bg=bg, highlightthickness=0)
        rounded(self, 0, 0, w, 6, 3, fill=GRAY, outline="")
        rounded(self, 0, 0, max(6, w*value), 6, 3, fill=color, outline="")


def ensure_fonts():
    """./fonts 의 Pretendard 가 시스템에 없으면 사용자 글꼴 폴더에 복사 (Tk 시작 전에 실행)"""
    import glob, shutil
    dst = os.path.expanduser("~/.local/share/fonts")
    os.makedirs(dst, exist_ok=True)
    for f in glob.glob(os.path.join(HERE, "fonts", "Pretendard-*.otf")):
        t = os.path.join(dst, os.path.basename(f))
        if not os.path.exists(t):
            shutil.copy(f, t)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("PiPER")
        self.configure(bg=WHITE)
        self.geometry("1280x860")
        self.minsize(1180, 700)
        self.nav()
        self.scroller()
        self.hero()
        self.bento()
        self.footer()

    # ------------------------------------------------------------ 상단 내비게이션 (AgileX 제품 페이지식)
    def nav(self):
        bar = tk.Frame(self, bg=WHITE, height=64)
        bar.pack(fill="x")
        bar.pack_propagate(False)
        inner = tk.Frame(bar, bg=WHITE)
        inner.pack(fill="both", expand=True, padx=44)
        lab(inner, "PiPER", 20, INK, True, WHITE).pack(side="left")
        # 오른쪽: 언어 느낌의 외곽선 버튼
        ob = tk.Canvas(inner, width=96, height=38, bg=WHITE, highlightthickness=0, cursor="hand2")
        rounded(ob, 1, 1, 95, 37, 19, fill=WHITE, outline=INK, width=2)
        ob.create_text(48, 19, text="KO / EN", fill=INK, font=(FONT, 10, "bold"))
        ob.pack(side="right")
        mid = tk.Frame(inner, bg=WHITE)
        mid.place(relx=0.5, rely=0.5, anchor="center")
        for t in ["로봇팔", "음성", "카메라", "관절", "로그"]:
            tk.Label(mid, text=t + "  \u2304", bg=WHITE, fg="#424245", font=(FONT, 12),
                     cursor="hand2").pack(side="left", padx=22)
        tk.Frame(self, bg=LINE, height=1).pack(fill="x")

    # ------------------------------------------------------------ 스크롤 영역
    def scroller(self):
        self.cv = tk.Canvas(self, bg=WHITE, highlightthickness=0)
        self.cv.pack(fill="both", expand=True)
        self.page = tk.Frame(self.cv, bg=WHITE)
        self._pw = self.cv.create_window(0, 0, window=self.page, anchor="nw")
        self.cv.bind("<Configure>", lambda e: self.cv.itemconfigure(self._pw, width=e.width))
        self.page.bind("<Configure>", lambda e: self.cv.configure(scrollregion=self.cv.bbox("all")))
        self.bind_all("<Button-4>", lambda e: self.cv.yview_scroll(-3, "units"))
        self.bind_all("<Button-5>", lambda e: self.cv.yview_scroll(3, "units"))
        self.bind_all("<MouseWheel>", lambda e: self.cv.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        self.cv.configure(yscrollincrement=24)

    def script_text(self, parts, bg=None, stack=False, center=False, style=None):
        """문구를 필기체 이미지로 그려 반환. stack=True 면 구절마다 줄바꿈."""
        from PIL import ImageFont
        file, px, track, axes = TAG_STYLES[style or TAG_STYLE]
        font = ImageFont.truetype(os.path.join(HERE, "fonts", file), px)
        if axes:
            font.set_variation_by_axes(axes)
        tr = px * track
        gap = px * 0.30
        wid = [font.getlength(t) + tr * len(t) for t, _ in parts]
        if stack:
            w, h = int(max(wid) + 40), int(px * (1.25 * len(parts) + 0.35))
        else:
            w, h = int(sum(wid) + gap * (len(parts) - 1) + 40), int(px * 1.6)
        im = Image.new("RGBA", (w, h), (0, 0, 0, 0) if bg is None else bg)
        d = ImageDraw.Draw(im)
        x, y = (2.0 if stack else 20.0), px * 0.15
        for (t, c), ww in zip(parts, wid):
            if stack and center:
                x = (w - ww) / 2
            for i, ch in enumerate(t):
                d.text((x + font.getlength(t[:i]) + tr * i, y), ch, font=font, fill=c)
            if stack:
                y += px * 1.25
            else:
                x += font.getlength(t) + tr * len(t) + gap
        return ImageTk.PhotoImage(im)

    @staticmethod
    def rounded_img(path_or_img, size, radius, bg, fit=True, centering=(0.5, 0.5)):
        img = Image.open(path_or_img) if isinstance(path_or_img, str) else path_or_img
        img = ImageOps.exif_transpose(img).convert("RGB")
        img = ImageOps.fit(img, size, Image.LANCZOS, centering=centering)
        mask = Image.new("L", size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0]-1, size[1]-1), radius, fill=255)
        out = Image.new("RGB", size, bg)
        out.paste(img, (0, 0), mask)
        return ImageTk.PhotoImage(out)

    # ------------------------------------------------------------ 히어로 (AgileX 제품 페이지식: 가운데 큰 제목 + 큰 로봇팔 사진)
    def hero(self):
        from PIL import ImageFilter
        AW = 960
        arm = Image.open(ARM).convert("RGB")
        ah = int(AW * arm.height / arm.width)
        arm = arm.resize((AW, ah), Image.LANCZOS)
        # 사진 좌우 가장자리 색을 행마다 읽어서 배경 그라데이션으로 이어 붙인다 (이음매가 안 보이게)
        L = arm.crop((0, 0, 6, ah)).resize((1, ah), Image.BOX)
        R = arm.crop((AW-6, 0, AW, ah)).resize((1, ah), Image.BOX)
        rows = [tuple((a + b) // 2 for a, b in zip(L.getpixel((0, y)), R.getpixel((0, y)))) for y in range(ah)]
        mask = Image.new("L", (AW, ah), 0)
        ImageDraw.Draw(mask).rectangle((50, 50, AW-50, ah-50), fill=255)
        arm.putalpha(mask.filter(ImageFilter.GaussianBlur(26)))
        self.arm = ImageTk.PhotoImage(arm)

        tag = self.script_text([("Tu parli,", INK), ("io mi muovo.", INK)], stack=True, center=True)
        sub_y = 70 + tag.height() + 40          # 부제 위치
        btn_y = sub_y + 70                      # 버튼 위치
        top_h = btn_y + 80                      # 문구 영역 높이
        H = top_h + ah + 30
        self.tagline = tag
        hexc = lambda c: "#%02x%02x%02x" % c
        cv = tk.Canvas(self.page, height=H, highlightthickness=0, bg=hexc(rows[0]))
        cv.pack(fill="x")
        pill_bg = hexc(rows[0])
        p1 = Pill(cv, "듣기 시작", 124, 46, "primary", pill_bg, 12)
        p2 = Link(cv, "홈 위치로 이동 ›", pill_bg, 15)

        def draw(e=None):
            cw = cv.winfo_width()
            cv.delete("all")
            bg = Image.new("RGB", (1, H))
            for y in range(H):
                bg.putpixel((0, y), rows[0] if y < top_h else rows[min(y - top_h, ah - 1)])
            self.herobg = ImageTk.PhotoImage(bg.resize((cw, H)))
            cv.create_image(0, 0, image=self.herobg, anchor="nw")
            cv.create_text(cw/2, 46, text="AgileX PiPER", fill=SUB, font=(FONT, 13, "bold"))
            cv.create_image(cw/2, 70, image=self.tagline, anchor="n")
            cv.create_text(cw/2, sub_y, text="음성과 카메라로 제어하는 6축 로봇팔 워크스테이션.",
                           fill="#424245", font=(FONT, 18))
            cv.create_window(cw/2 - 80, btn_y, window=p1)
            cv.create_window(cw/2 + 90, btn_y, window=p2)
            cv.create_image(cw/2, top_h, image=self.arm, anchor="n")
        cv.bind("<Configure>", draw)

        # 작업 공간 사진 섹션
        sec2 = tk.Frame(self.page, bg=WHITE)
        sec2.pack(fill="x")
        lab(sec2, "작업 공간.", 40, INK, True, WHITE, anchor="center").pack(pady=(40, 6))
        lab(sec2, "조명, 카메라, 마이크까지 한 상자 안에.", 17, SUB, False, WHITE, anchor="center").pack()
        self.photo = self.rounded_img(IMG, (W, 470), 28, WHITE, centering=(0.5, 0.70))
        tk.Label(sec2, image=self.photo, bg=WHITE, bd=0).pack(pady=(36, 0))
        lab(sec2, "IMG_8385", 10, SUB, False, WHITE, anchor="center").pack(pady=(10, 72))

    # ------------------------------------------------------------ 아래 섹션들 (제품 페이지처럼 큰 제목 + 큰 카드가 번갈아)
    def section(self, bg, title, sub):
        sec = tk.Frame(self.page, bg=bg)
        sec.pack(fill="x")
        lab(sec, title, 44, INK, True, bg, anchor="center").pack(pady=(84, 8))
        lab(sec, sub, 18, SUB, False, bg, anchor="center").pack()
        body = tk.Frame(sec, bg=bg)
        body.pack(pady=(44, 88))
        return body

    def bento(self):
        # ---- 음성 -------------------------------------------------
        b = self.section(GRAY, "듣고, 이해합니다.", "버튼을 누르고 명령을 말씀해 주세요.")
        c = Card(b, W, pad=44)
        c.pack()
        left = tk.Frame(c.body, bg=CARD)
        left.pack(side="left", fill="x", expand=True)
        lab(left, "대기 중", 36, INK, True).pack(anchor="w")
        lab(left, "인식된 문장이 여기에 표시됩니다.", 15, SUB).pack(anchor="w", pady=(8, 0))
        Bar(left, 0.35, 360, INK).pack(anchor="w", pady=(24, 0))
        right = tk.Frame(c.body, bg=CARD)
        right.pack(side="right")
        Pill(right, "듣기 시작", 150, 50, "primary", size=13).pack()
        Link(right, "다시 듣기 ›", CARD, 13).pack(pady=(12, 0))

        # ---- 카메라 -----------------------------------------------
        b = self.section(WHITE, "보고, 찾습니다.", "카메라가 연결되면 영상이 여기에 표시됩니다.")
        cam = tk.Canvas(b, width=W, height=420, bg=WHITE, highlightthickness=0)
        cam.pack()
        rounded(cam, 0, 0, W, 420, 28, fill=GRAY, outline="")
        cam.create_text(W/2, 190, text="신호 없음", fill=INK, font=(FONT, 28, "bold"))
        cam.create_text(W/2, 234, text="카메라 연결 대기 중", fill=SUB, font=(FONT, 14))

        # ---- 관절 / 그리퍼 (사양표처럼 큰 숫자) ---------------------
        b = self.section(GRAY, "정확하게 움직입니다.", "6축 관절과 그리퍼의 현재 상태.")
        c = Card(b, W, pad=0)
        c.pack()
        grid = tk.Frame(c.body, bg=CARD)
        grid.pack(fill="x")
        stats = [("J1 Base", "0.0°"), ("J2 Shoulder", "−24.5°"), ("J3 Elbow", "38.2°"),
                 ("J4 Wrist Roll", "0.0°"), ("J5 Wrist Pitch", "15.0°"), ("J6 Wrist Yaw", "0.0°"),
                 ("그리퍼 열림", "70%"), ("로봇팔", "연결됨"), ("LED", "켜짐")]
        for i, (n, v) in enumerate(stats):
            cell = tk.Frame(grid, bg=CARD)
            cell.grid(row=i // 3, column=i % 3, sticky="nsew")
            grid.columnconfigure(i % 3, weight=1, uniform="c")
            lab(cell, v, 40, INK, True, anchor="center").pack(pady=(40, 2), fill="x")
            lab(cell, n, 12, SUB, anchor="center").pack(pady=(0, 36), fill="x")
            if i % 3 < 2:
                tk.Frame(grid, bg=GRAY, width=1).place(in_=cell, relx=1.0, rely=0.15, relheight=0.7, anchor="n")
        for r in (1, 2):
            tk.Frame(grid, bg=GRAY, height=1).grid(row=r, column=0, columnspan=3, sticky="new")

        # ---- 로그 / 제어 ------------------------------------------
        b = self.section(WHITE, "기록하고, 제어합니다.", "최근 작업 기록과 기본 제어.")
        row = tk.Frame(b, bg=WHITE)
        row.pack()
        row.rowconfigure(0, weight=1)
        lw, cw = 640, W - 640 - 20
        lg = Card(row, lw, fill=GRAY, bg=WHITE)
        lg.grid(row=0, column=0, sticky="ns", padx=(0, 20))
        lab(lg.body, "작업 로그", 11, SUB, True, GRAY).pack(fill="x")
        for ts, msg in [("20:41:02", "시스템 시작"), ("20:41:05", "PiPER 팔 초기화 완료"),
                        ("20:41:09", "카메라 연결 대기"), ("20:41:09", "마이크 연결 대기"),
                        ("20:41:12", "LED 조명 켜짐")]:
            tk.Frame(lg.body, bg=LINE, height=1).pack(fill="x", pady=(10, 0))
            r = tk.Frame(lg.body, bg=GRAY)
            r.pack(fill="x", pady=9)
            lab(r, ts, 11, SUB, bg=GRAY).pack(side="left")
            lab(r, msg, 13, INK, bg=GRAY).pack(side="left", padx=18)
        ct = Card(row, cw, fill=GRAY, bg=WHITE)
        ct.grid(row=0, column=1, sticky="ns")
        lab(ct.body, "제어", 11, SUB, True, GRAY).pack(fill="x", pady=(0, 10))
        for t, st in [("시작", "primary"), ("홈 위치", "soft"), ("LED", "soft"),
                      ("초기화", "soft"), ("비상 정지", "danger")]:
            Pill(ct.body, t, cw - 56, 44, st, GRAY).pack(pady=5)

    # ------------------------------------------------------------ 푸터 (어두운 링크 열 구성)
    def footer(self):
        f = tk.Frame(self.page, bg="#1d1d1f")
        f.pack(fill="x")
        top = tk.Frame(f, bg="#1d1d1f")
        top.pack(pady=(56, 28))
        cols = [("PiPER", ["개요", "사양", "작업 공간"]),
                ("제어", ["음성 명령", "카메라", "관절"]),
                ("기록", ["작업 로그", "내보내기", "설정"]),
                ("도움말", ["사용 안내", "문의", "정보"])]
        for i, (h, items) in enumerate(cols):
            c = tk.Frame(top, bg="#1d1d1f")
            c.grid(row=0, column=i, padx=60, sticky="n")
            lab(c, h, 13, "#f5f5f7", True, "#1d1d1f").pack(anchor="w", pady=(0, 12))
            for t in items:
                tk.Label(c, text=t, bg="#1d1d1f", fg="#a1a1a6", font=(FONT, 11),
                         cursor="hand2").pack(anchor="w", pady=3)
        tk.Frame(f, bg="#3a3a3c", height=1).pack(fill="x", padx=120)
        lab(f, "PiPER Workstation · 화면 시안 (기능 미연결)", 10, "#6e6e73", False, "#1d1d1f",
            anchor="center").pack(pady=26)


if __name__ == "__main__":
    ensure_fonts()
    App().mainloop()
