#!/usr/bin/env python3
"""Korean speech -> ONE fixed English command (printed to stdout, nothing else).

  1) Qwen3-ASR-1.7B         : Korean audio -> Korean text
  2) Qwen3-4B-Instruct-2507 : picks the closest of the fixed commands below. The answer is the
                              argmax over the logits of the digits "1".."7", so the output can
                              only ever be one of COMMANDS (never free-form text).

stdout gets only the chosen sentence; all logs go to stderr (use 2>/dev/null to hide them).

Usage:
  ./run_cmd.sh --mic                  # push-to-talk: Enter to start / Enter to stop
  ./run_cmd.sh --mic --auto           # automatic VAD: speak Korean, pause -> printed
  ./run_cmd.sh --input a.wav b.wav    # audio files
  ./run_cmd.sh --text "콜라 캔 좀 상자에 넣어줘"   # skip ASR (typed Korean)
"""
import argparse
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.environ.setdefault("HF_HOME", str(ROOT / "hf_cache"))
os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
sys.path.insert(0, str(ROOT))

import warnings  # noqa: E402
warnings.filterwarnings("ignore")

import numpy as np  # noqa: E402
import librosa  # noqa: E402
import torch  # noqa: E402

from s2st import ASR_MODEL, LLM_MODEL, SR, Segmenter  # noqa: E402


def compact(text: str) -> str:
    return "".join(ch for ch in text if ch.isalnum())

COMMANDS = [
    "Put the barley tea bottle in the box",
    "Put the cola can in the box",
    "Put all the chocolate bars in the upper drawer",
    "Put all the chocolate bars in the lower drawer",
    "Put the gum bottle in the box",
    "Put the pencil case in the box",
    "Put the tape in the box",
]

# Korean hints for the LLM (what each number means) and for the ASR vocabulary bias.
HINTS_KO = [
    "보리차 병(갈색 음료병, 페트병, 음료수 병)을 상자에 넣기",
    "콜라 캔(펩시, 콜라, 코카콜라)을 상자에 넣기",
    "초콜릿(초코바, 자유시간, 자유 시간) 전부를 위쪽(위, 윗) 서랍에 넣기",
    "초콜릿(초코바, 자유시간, 자유 시간) 전부를 아래쪽(아래, 밑) 서랍에 넣기",
    "껌 통(껌 병, 자일리톨)을 상자에 넣기",
    "필통을 상자에 넣기",
    "테이프를 상자에 넣기",
]
ASR_CONTEXT = "노란색 상자, 보리차, 펩시, 갈색 음료병, 페트병, 콜라, 초콜릿, 초코바, 자유시간, 자유 시간, 껌, 자일리톨, 필통, 테이프, 상자, 위쪽 서랍, 아래쪽 서랍, 윗서랍, 아랫서랍"

BARLEY_WORDS = ("보리", "갈색", "갈색음료", "음료병", "음료수", "페트", "pet", "차병", "차음료", "물병")
CHOCOLATE_WORDS = ("초콜", "초코", "쪼꼬", "chocolate", "자유시간", "자유시")  # 자유시간 = a chocolate bar brand
# objects of the other commands: a drawer command that also names one of them is ambiguous
GUM_WORDS = ("껌", "자일리톨", "xylitol")  # 자일리톨 = a chewing gum brand
COLA_WORDS = ("콜라", "펩시", "pepsi", "코크", "coke")  # 펩시 = a cola
OBJECT_GROUPS = (  # words naming the same object; two groups in one sentence = ambiguous
    COLA_WORDS, GUM_WORDS, ("필통", "연필"), ("테이프", "테잎"), ("보리", "페트", "음료병", "음료수", "갈색"),
    CHOCOLATE_WORDS)
OTHER_OBJECT_WORDS = ("콜라", "펩시", "pepsi", "껌", "자일리톨", "필통", "연필", "테이프", "테잎", "보리", "페트", "음료")
UP_WORDS = ("위", "윗", "상단", "첫번째", "첫째", "1번")
DOWN_WORDS = ("아래", "아랫", "밑", "하단", "두번째", "둘째", "2번")

CORRECTION = re.compile(r"아니[가-힣]*|아냐|말고")  # "아니 ...", "X 말고 Y": the speaker corrected themself


def final_clause(ko: str) -> str:
    """Keep what follows the last self-correction ("보리차 아니 테이프 말고 껌통을 ..." -> "껌통을 ...")."""
    last = CORRECTION.split(ko)[-1].strip(" ,.!?~")
    return last if len(compact(last)) >= 3 else ko


RETRY_MSG = "다시 한 번 말씀해주세요"   # printed when the speech is not one of the fixed commands
MIN_PROB = 0.5
# Colours that do not exist in the scene. The box is yellow ("노란색 상자" is fine) and "갈색" describes
# the barley-tea bottle, so neither is listed.
COLOR_WORDS = ("빨간", "빨강", "파란", "파랑", "초록", "녹색", "하얀", "흰", "검정", "검은", "까만",
               "분홍", "핑크", "주황", "보라", "회색", "은색", "금색")

SYSTEM_PROMPT = (
    "You map a Korean voice command (an ASR transcript that may contain recognition errors) "
    "to the single closest command from this fixed list:\n"
    + "\n".join(f"{i + 1}. {c}  ({k})" for i, (c, k) in enumerate(zip(COMMANDS, HINTS_KO)))
    + "\n0. NONE  (anything else: other objects, other destinations such as a coloured box, "
      "chocolate without saying upper/lower drawer, questions, chit-chat, or unclear speech)"
    + "\nThe command must match the list in object AND destination. Answer with ONLY the number "
      "(0-%d)." % len(COMMANDS)
)


def log(*a):
    print(*a, file=sys.stderr, flush=True)


class CommandMatcher:
    def __init__(self, need_asr: bool = True):
        from transformers import AutoModelForCausalLM, AutoTokenizer
        t0 = time.time()
        self.asr = None
        if need_asr:
            from qwen_asr import Qwen3ASRModel
            log(f"[load] ASR  {ASR_MODEL}")
            self.asr = Qwen3ASRModel.from_pretrained(
                ASR_MODEL, dtype=torch.bfloat16, device_map="cuda:0", max_new_tokens=448)
        log(f"[load] LLM  {LLM_MODEL}")
        self.tok = AutoTokenizer.from_pretrained(LLM_MODEL)
        self.llm = AutoModelForCausalLM.from_pretrained(
            LLM_MODEL, dtype=torch.bfloat16, device_map="cuda:0").eval()
        self.digit_ids = [self.tok.encode(str(i), add_special_tokens=False)[0] for i in range(len(COMMANDS) + 1)]  # 0 = none
        if self.asr is not None:
            self.asr.transcribe(audio=(np.zeros(SR, dtype=np.float32), SR), language="Korean")
        self.match("콜라 넣어줘")  # warm-up
        log(f"[load] ready in {time.time() - t0:.1f}s")

    def transcribe(self, wav: np.ndarray) -> str:
        text = self.asr.transcribe(audio=(wav, SR), language="Korean", context=ASR_CONTEXT)[0].text.strip()
        # On silence / noise the ASR can echo its own hint words back: treat that as "no speech".
        words = [w for w in re.split(r"[\s,]+", text) if w]
        if len(words) >= 6 and sum(w in ASR_CONTEXT for w in words) >= 0.9 * len(words):
            return ""
        return text

    @torch.inference_mode()
    def match(self, ko: str) -> tuple[str | None, float, str]:
        """Return (one of COMMANDS or None if rejected, probability, reason)."""
        ko = final_clause(ko)
        msgs = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": ko}]
        ids = self.tok.apply_chat_template(
            msgs, add_generation_prompt=True, return_tensors="pt").to(self.llm.device)
        logits = self.llm(ids).logits[0, -1]
        probs = torch.softmax(logits[self.digit_ids].float(), dim=-1)  # index 0 = NONE, i = COMMANDS[i-1]
        n = int(probs.argmax())
        p = float(probs[n])
        k = n - 1 if n > 0 else None
        c = compact(ko)
        up = any(w in c for w in UP_WORDS)
        down = any(w in c for w in DOWN_WORDS)
        if any(w in c for w in COLOR_WORDS):
            return None, p, "color word (no such box)"
        if sum(any(w in c for w in group) for group in OBJECT_GROUPS) > 1:
            return None, p, "several objects named"
        if (not any(w in c for w in GUM_WORDS) and "서랍" not in c and not any(w in c for w in COLA_WORDS)
                and any(w in c for w in BARLEY_WORDS)):
            k, p = 0, max(p, 1.0)  # brown drink bottle / PET bottle = barley tea
        if (k not in (2, 3) and any(w in c for w in CHOCOLATE_WORDS) and "서랍" in c and up != down
                and not any(w in c for w in OTHER_OBJECT_WORDS)):
            k, p = (2 if up else 3), max(p, 1.0)  # chocolate named + drawer + upper/lower: the LLM missed it
        if (k != 1 and any(w in c for w in COLA_WORDS) and ("상자" in c or "박스" in c) and "서랍" not in c
                and not any(w in c for w in ("껌", "자일리톨", "필통", "연필", "테이프", "테잎", "보리", "페트", "음료", "초콜", "초코", "자유시"))):
            k, p = 1, max(p, 1.0)  # cola / Pepsi + box: the LLM missed it
        if (k != 4 and any(w in c for w in GUM_WORDS) and ("상자" in c or "박스" in c) and "서랍" not in c
                and not any(w in c for w in COLA_WORDS + ("필통", "연필", "테이프", "테잎", "보리", "페트", "음료")
                            + CHOCOLATE_WORDS)):
            k, p = 4, max(p, 1.0)  # gum / Xylitol + box: the LLM missed it
        if k is None:
            return None, p, "LLM: not a listed command"
        if k in (2, 3):  # chocolate -> drawer, decided by keyword (the LLM confuses upper/lower)
            if not any(w in c for w in CHOCOLATE_WORDS):
                return None, p, "drawer command needs the chocolate to be named"
            if any(w in c for w in OTHER_OBJECT_WORDS):
                return None, p, "chocolate together with another object"
            if up == down:
                return None, p, "chocolate: upper/lower drawer not specified"
            if "서랍" not in c and "상자" in c:
                return None, p, "chocolate goes in a drawer, not the box"
            k = 2 if up else 3
        elif "서랍" in c:
            return None, p, "drawer is only for chocolate"
        if p < MIN_PROB:
            return None, p, f"low confidence {p:.2f}"
        return COMMANDS[k], p, "ok"

    def run_wav(self, wav: np.ndarray):
        ko = self.transcribe(wav)
        if not ko:
            log("  (no speech recognised)")
            return
        self.run_text(ko)

    def run_text(self, ko: str):
        cmd, p, why = self.match(ko)
        log(f"  KO : {ko}\n  -> p={p:.2f} ({why})")
        print(cmd or RETRY_MSG, flush=True)  # the ONLY thing written to stdout


def mic_loop(m: CommandMatcher, args):
    seg = Segmenter(args.vad_threshold, args.silence_s, args.min_speech_s, min_level=args.min_level)
    frame = Segmenter.FRAME
    cmd = ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(SR), "-c", "1"]
    if args.mic_device:
        cmd += ["-D", args.mic_device]
    rec = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    q: queue.Queue = queue.Queue()

    def reader():
        while True:
            b = rec.stdout.read(frame * 2)
            if len(b) < frame * 2:
                break
            q.put(np.frombuffer(b, dtype=np.int16).astype(np.float32) / 32768.0)

    threading.Thread(target=reader, daemon=True).start()

    def prep(wav):
        peak = float(np.abs(wav).max())
        return wav * (0.5 / peak) if 0 < peak < 0.5 else wav

    if args.ptt:
        log("[mic] Enter 누르고 말한 뒤 다시 Enter (Ctrl+C 종료)")
        while True:
            input("\n[Enter] 녹음 시작 > ")
            while not q.empty():
                q.get_nowait()
            buf, stop = [], threading.Event()
            threading.Thread(target=lambda: (input("  ● 녹음 중... 끝나면 [Enter] "), stop.set()), daemon=True).start()
            while not stop.is_set():
                try:
                    buf.append(q.get(timeout=0.1))
                except queue.Empty:
                    pass
            if len(buf) * frame / SR >= 0.3:
                m.run_wav(prep(np.concatenate(buf)))
    log("[mic] 준비됐습니다. 한국어로 말씀하세요 (Ctrl+C 종료)")
    while True:
        r = seg.feed(q.get())
        while seg.ignored:
            log(f"[mic] (ignored — {seg.ignored.pop(0)})")
        if r is None:
            continue
        m.run_wav(prep(r[0]))
        while not q.empty():
            q.get_nowait()
        seg.reset()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--input", nargs="+", help="Korean audio file(s)")
    src.add_argument("--mic", action="store_true", help="live microphone mode")
    src.add_argument("--text", nargs="+", help="Korean text (skips ASR)")
    p.add_argument("--mic-device", default="plughw:CARD=Webcam,DEV=0", help="arecord -D device")
    p.add_argument("--vad-threshold", type=float, default=0.5)
    p.add_argument("--silence-s", type=float, default=1.0, help="pause that ends an utterance")
    p.add_argument("--min-level", type=float, default=0.06)
    p.add_argument("--min-speech-s", type=float, default=0.4)
    p.add_argument("--ptt", dest="ptt", action="store_true", default=True,
                   help="push-to-talk: Enter to start, Enter to stop (default)")
    p.add_argument("--auto", dest="ptt", action="store_false",
                   help="automatic VAD instead of push-to-talk: speak, pause, done")
    args = p.parse_args()

    m = CommandMatcher(need_asr=args.text is None)
    try:
        if args.text:
            for t in args.text:
                m.run_text(t)
        elif args.mic:
            mic_loop(m, args)
        else:
            for path in args.input:
                wav, _ = librosa.load(path, sr=SR, mono=True)
                log(f"\n[file] {path}")
                m.run_wav(wav.astype(np.float32))
    except (KeyboardInterrupt, EOFError):
        log("\nbye")


if __name__ == "__main__":
    sys.exit(main())
