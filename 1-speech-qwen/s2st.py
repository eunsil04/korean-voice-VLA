#!/usr/bin/env python3
"""Korean speech -> English speech (speech-to-speech translation), all Qwen models.

  1) Qwen3-ASR-1.7B          : Korean audio  -> Korean text
  2) Qwen3-4B-Instruct-2507  : Korean text   -> English text
  3) Qwen3-TTS-12Hz-1.7B     : English text  -> English audio
       --voice preset (default) : CustomVoice model, preset speaker (e.g. Ryan, Aiden)
       --voice clone            : Base model, speaks English in the *input speaker's* voice
     TTS runs through faster-qwen3-tts (CUDA graphs); with --play the English audio is
     streamed to the speaker while it is still being generated.

Usage:
  ./run.sh --input korean.wav                 # file -> out/xxx_en.wav (+ play with --play)
  ./run.sh --mic --play                       # live: speak Korean, hear English
  ./run.sh --mic --play --voice clone         # live, in your own voice
"""
import argparse
import json
import os
import queue
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.environ.setdefault("HF_HOME", str(ROOT / "hf_cache"))
os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")

import warnings  # noqa: E402
warnings.filterwarnings("ignore")

import numpy as np  # noqa: E402
import soundfile as sf  # noqa: E402
import librosa  # noqa: E402
import torch  # noqa: E402

SR = 16000
ASR_MODEL = "Qwen/Qwen3-ASR-1.7B"
LLM_MODEL = "Qwen/Qwen3-4B-Instruct-2507"
TTS_PRESET = "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"
TTS_BASE = "Qwen/Qwen3-TTS-12Hz-1.7B-Base"

# Streaming RTF measured on Orin at STREAM_CHUNK=12 (tests/bench_latency.py); used to size the prebuffer.
STREAM_RTF = {"preset": 0.95, "clone": 1.15}  # steady-state prior (after 1st chunk); StreamPlayer re-measures every chunk
EN_CHARS_PER_S = 14.0  # Qwen3-TTS English speaking rate, measured on the test sentences
STREAM_CHUNK = 12  # codec frames per streamed chunk (12.5 frames = 1 s). Measured on Orin: 4 -> RTF 1.25, playback gaps up to 1 s; 12 -> RTF 1.01, no gaps
REF_DIR = Path(os.environ.get("TMPDIR", "/tmp"))

SYSTEM_PROMPT = (
    "You are a professional Korean-to-English interpreter. Translate the user's Korean "
    "speech transcript into natural, fluent spoken English. Output ONLY the English "
    "translation, with no quotes, notes, or explanations. If the input is already English, "
    "return it unchanged."
)


def log(*a):
    print(*a, flush=True)


class Translator:
    def __init__(self, voice: str, speaker: str, context: str = ""):
        from qwen_asr import Qwen3ASRModel
        from faster_qwen3_tts import FasterQwen3TTS
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.voice, self.speaker, self.context = voice, speaker, context
        t0 = time.time()
        log(f"[load] ASR  {ASR_MODEL}")
        self.asr = Qwen3ASRModel.from_pretrained(
            ASR_MODEL, dtype=torch.bfloat16, device_map="cuda:0", max_new_tokens=448)
        log(f"[load] LLM  {LLM_MODEL}")
        self.tok = AutoTokenizer.from_pretrained(LLM_MODEL)
        self.llm = AutoModelForCausalLM.from_pretrained(
            LLM_MODEL, dtype=torch.bfloat16, device_map="cuda:0").eval()
        tts_id = TTS_BASE if voice == "clone" else TTS_PRESET
        log(f"[load] TTS  {tts_id}")
        self.tts = FasterQwen3TTS.from_pretrained(tts_id, dtype=torch.bfloat16)
        self.tts.warmup()  # capture CUDA graphs once, up front
        log(f"[load] all models ready in {time.time() - t0:.1f}s")
        # warm-up
        self.asr.transcribe(audio=(np.zeros(SR, dtype=np.float32), SR), language="Korean")
        self.translate("안녕하세요")
        # the streaming path has its own first-call setup; pay it now, not on the first utterance
        ref = (0.1 * np.sin(2 * np.pi * 220 * np.arange(SR) / SR)).astype(np.float32)
        self.speak("Hello there.", ref, "안녕하세요", player=_NullPlayer())
        log("[load] warm-up done")

    def transcribe(self, wav: np.ndarray) -> str:
        r = self.asr.transcribe(audio=(wav, SR), language="Korean", context=self.context)[0]
        return r.text.strip()

    @torch.inference_mode()
    def translate(self, ko: str) -> str:
        msgs = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": ko}]
        ids = self.tok.apply_chat_template(
            msgs, add_generation_prompt=True, return_tensors="pt").to(self.llm.device)
        out = self.llm.generate(ids, max_new_tokens=256, do_sample=False)
        return self.tok.decode(out[0, ids.shape[1]:], skip_special_tokens=True).strip()

    def speak(self, en: str, ref_wav: np.ndarray, ref_text: str, player=None):
        """English text -> audio. If `player` is given, chunks are streamed to it as they come."""
        kw = dict(text=en, language="English")
        if self.voice == "clone":
            # faster-qwen3-tts takes the reference voice as a file path (cached by path)
            ref_path = REF_DIR / f"ref_{time.time_ns()}.wav"
            sf.write(ref_path, ref_wav, SR)
            kw.update(ref_audio=str(ref_path), ref_text=ref_text)
        try:
            if player is None:
                fn = self.tts.generate_voice_clone if self.voice == "clone" else self.tts.generate_custom_voice
                if self.voice != "clone":
                    kw["speaker"] = self.speaker
                wavs, sr = fn(**kw)
                return np.asarray(wavs[0], dtype=np.float32), sr, None
            fn = (self.tts.generate_voice_clone_streaming if self.voice == "clone"
                  else self.tts.generate_custom_voice_streaming)
            if self.voice != "clone":
                kw["speaker"] = self.speaker
            player.expected_s = len(en) / EN_CHARS_PER_S * 1.15  # guess of the English audio length
            player.rtf_prior = STREAM_RTF[self.voice]
            chunks, sr, t0 = [], None, time.perf_counter()
            for chunk, sr, _ in fn(chunk_size=STREAM_CHUNK, **kw):
                chunk = np.asarray(chunk, dtype=np.float32).reshape(-1)
                player.write(chunk, sr)
                chunks.append(chunk)
            if player.t_start is None and chunks:           # short sentence: never reached the prebuffer
                player.start()
            first = (player.t_start - t0) if player.t_start is not None else None
            return np.concatenate(chunks), sr, first
        finally:
            if self.voice == "clone":
                ref_path.unlink(missing_ok=True)
                self.tts._voice_prompt_cache.clear()

    def run(self, wav: np.ndarray, player=None) -> dict:
        t = {}
        t0 = time.time()
        ko = self.transcribe(wav)
        t["asr"] = time.time() - t0
        if not ko:
            return {"ko": "", "en": "", "audio": None, "sr": None, "timing": t}
        t1 = time.time()
        en = self.translate(ko)
        t["mt"] = time.time() - t1
        t2 = time.time()
        audio, sr, first = self.speak(en, wav, ko, player)
        t["tts"] = time.time() - t2
        if first is not None:
            t["first_audio"] = t2 - t0 + first  # speech end -> first English sound
        t["total"] = time.time() - t0
        return {"ko": ko, "en": en, "audio": audio, "sr": sr, "timing": t}


class _NullPlayer:
    expected_s, rtf_prior, t_start = 0.0, 1.0, None

    def write(self, chunk, sr):
        if self.t_start is None:
            self.t_start = time.perf_counter()

    def start(self):
        self.t_start = time.perf_counter()


class StreamPlayer:
    """Plays float32 chunks through `aplay` while they are still being generated.

    - Adaptive start: playback is held back until, at the generation speed measured so far
      (RTF = wall time / audio produced), the rest of the sentence (expected_s, estimated from
      the text) will arrive before it is needed. With RTF <= 1 that is right after the first chunk.
    - underrun_s: total time playback had nothing to play after it started (0 = real-time kept).
    Writing to aplay happens on a separate thread so generation is never blocked by the pipe.
    """

    def __init__(self, device: str | None):
        import threading
        self.device, self.expected_s, self.rtf_prior = device, 0.0, 1.0
        self.t_first, self.first_len = None, 0.0
        self.q: queue.Queue = queue.Queue()
        self.pending, self.sr, self.t_start, self.played_s = [], None, None, 0.0
        self.underrun_s, self.gaps = 0.0, 0
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.proc = None

    def _pump(self):
        while (pcm := self.q.get()) is not None:
            self.proc.stdin.write(pcm)
            self.proc.stdin.flush()

    def start(self):
        cmd = ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-c", "1", "-r", str(self.sr)]
        if self.device:
            cmd += ["-D", self.device]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        self.thread.start()
        self.t_start = time.perf_counter()
        for c in self.pending:
            self._push(c, account=False)
        self.pending = []

    def _push(self, chunk, account=True):
        if account:  # did this chunk arrive after the audio queued before it ran out?
            late = time.perf_counter() - (self.t_start + self.played_s)
            if late > 0.02:
                self.underrun_s += late; self.gaps += 1
                self.t_start += late
        self.played_s += len(chunk) / self.sr
        self.q.put((np.clip(chunk, -1.0, 1.0) * 32767).astype("<i2").tobytes())

    def _ready(self) -> bool:
        have = sum(len(c) for c in self.pending) / self.sr
        now = time.perf_counter()
        if len(self.pending) >= 2 and have > self.first_len:
            rtf = (now - self.t_first) / (have - self.first_len)   # measured after the first chunk
        else:
            rtf = self.rtf_prior
        c = len(self.pending[-1]) / self.sr                          # chunk length
        L = max(self.expected_s, have)
        # a chunk ending at x arrives at now + rtf*(x - have); it must be there by the time
        # playback reaches x - c.  Worst case is x = L.
        return rtf * (L - have) <= L - c - 0.1 or rtf <= 1.0 and len(self.pending) >= 1

    def write(self, chunk: np.ndarray, sr: int):
        self.sr = sr
        if self.t_start is None:
            if self.t_first is None:
                self.t_first, self.first_len = time.perf_counter(), len(chunk) / sr
            self.pending.append(chunk)
            if self._ready():
                self.start()
        else:
            self._push(chunk)

    def close(self):
        """Flush and wait until everything has been played."""
        if self.t_start is None and self.pending:
            self.start()
        if self.proc is not None:
            self.q.put(None)
            self.thread.join()
            self.proc.stdin.close()
            self.proc.wait()
            self.proc = None


def handle(tr: Translator, wav: np.ndarray, name: str, out_dir: Path, args) -> dict:
    player = StreamPlayer(args.play_device) if args.play else None
    try:
        res = tr.run(wav, player)
    finally:
        if player:
            player.close()
    t = res["timing"]
    if player and res["ko"]:
        t["underrun"] = player.underrun_s
    if not res["ko"]:
        log("  (no speech recognised)")
        return res
    out = out_dir / f"{name}_en.wav"
    sf.write(out, res["audio"], res["sr"])
    log(f"  KO : {res['ko']}")
    log(f"  EN : {res['en']}")
    log(f"  -> {out}   [ASR {t['asr']:.2f}s | MT {t['mt']:.2f}s | TTS {t['tts']:.2f}s | "
        + (f"first sound {t['first_audio']:.2f}s | " if "first_audio" in t else "")
        + (f"underrun {t['underrun']:.2f}s | " if "underrun" in t else "")
        + f"total {t['total']:.2f}s, audio {len(wav) / SR:.1f}s -> {len(res['audio']) / res['sr']:.1f}s]")
    with (out_dir / "log.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"name": name, "ko": res["ko"], "en": res["en"], "out": str(out),
                            "timing": {k: round(v, 3) for k, v in t.items()}},
                           ensure_ascii=False) + "\n")
    return res


class Segmenter:
    """Silero-VAD utterance segmenter. feed() 32 ms frames; returns a finished utterance or None."""
    FRAME = 512  # samples @16 kHz

    def __init__(self, on: float = 0.5, silence_s: float = 1.0, min_speech_s: float = 0.4, max_s: float = 30.0,
                 min_level: float = 0.0):
        from silero_vad import load_silero_vad
        self.vad = load_silero_vad(onnx=True)
        fs = self.FRAME / SR
        self.fs, self.on, self.off = fs, on, max(0.15, on - 0.15)
        self.start_frames, self.end_frames = 3, int(round(silence_s / fs))
        self.max_frames, self.min_speech_s, self.min_level = int(max_s / fs), min_speech_s, min_level
        self.ignored = []          # reasons for dropped segments (for logging)
        self.reset()

    def reset(self):
        self.vad.reset_states()
        self.pre, self.buf, self.run_on, self.silent, self.voiced, self.speaking = [], [], 0, 0, 0, False
        self.level = 0.0  # loudest 32 ms frame (RMS) in the current segment

    def feed(self, x: np.ndarray):
        pr = float(self.vad(torch.from_numpy(x), SR).item())
        if not self.speaking:
            self.pre = (self.pre + [x])[-10:]              # ~320 ms pre-roll
            self.run_on = self.run_on + 1 if pr > self.on else 0
            if self.run_on >= self.start_frames:
                self.speaking, self.buf, self.voiced = True, self.pre[:], self.run_on
            return None
        self.buf.append(x)
        if pr > self.on:
            self.voiced += 1
            self.level = max(self.level, float(np.sqrt(np.mean(x ** 2))))
        self.silent = self.silent + 1 if pr < self.off else 0
        if self.silent < self.end_frames and len(self.buf) < self.max_frames:
            return None
        buf, silent, voiced, level = self.buf, self.silent, self.voiced, self.level
        self.reset()
        if voiced * self.fs < self.min_speech_s:
            self.ignored.append(f"too short: {voiced * self.fs:.2f}s voice, level {level:.3f}")
            return None
        if level < self.min_level:
            self.ignored.append(f"too quiet: level {level:.3f} < {self.min_level:.3f}")
            return None
        wav = np.concatenate(buf[:len(buf) - max(0, silent - 8)])  # trim trailing pause, keep ~250 ms
        return wav, voiced * self.fs, level


def mic_loop(tr: Translator, out_dir: Path, args):
    """Silero-VAD on the microphone: speak, pause, hear the English."""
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

    import threading
    threading.Thread(target=reader, daemon=True).start()
    n = 0
    if args.ptt:
        log("[mic] 누르고 말하기: Enter 누르고 말한 뒤 다시 Enter (Ctrl+C 종료)")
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
            if len(buf) * frame / SR < 0.3:
                continue
            n += 1
            _process(tr, np.concatenate(buf), out_dir, args, n, "")
            while not q.empty():
                q.get_nowait()
    log(f"[mic] Silero VAD (voice>{args.vad_threshold:.2f}, end after {args.silence_s:.1f}s pause, "
        f"ignore <{args.min_speech_s:.1f}s voice" + (f" or level <{args.min_level:.3f}" if args.min_level else "") + ")")
    log("[mic] 준비됐습니다. 한국어로 말씀하세요 (Ctrl+C 종료)")
    while True:
        r = seg.feed(q.get())
        while seg.ignored:
            log(f"[mic] (ignored — {seg.ignored.pop(0)})")
        if r is None:
            continue
        wav, voiced, level = r
        n += 1
        _process(tr, wav, out_dir, args, n, f", voice {voiced:.1f}s, level {level:.3f}")
        # drop audio captured while we were translating / playing back (avoid feedback)
        while not q.empty():
            q.get_nowait()
        seg.reset()


def _process(tr: Translator, wav: np.ndarray, out_dir: Path, args, n: int, info: str):
    name = time.strftime("mic_%H%M%S")
    log(f"\n[mic] utterance {n} ({len(wav) / SR:.1f}s{info})")
    sf.write(out_dir / f"{name}_ko.wav", wav, SR)   # keep the raw input for debugging
    peak = float(np.abs(wav).max())
    if 0 < peak < 0.5:
        wav = wav * (0.5 / peak)
    handle(tr, wav, name, out_dir, args)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--input", nargs="+", help="Korean audio file(s)")
    src.add_argument("--mic", action="store_true", help="live microphone mode")
    p.add_argument("--voice", choices=["preset", "clone"], default="preset")
    p.add_argument("--speaker", default="Ryan", help="preset speaker (Ryan, Aiden, Vivian, Serena, ...)")
    p.add_argument("--out-dir", default=str(ROOT / "out"))
    p.add_argument("--play", action="store_true", help="play the English audio")
    p.add_argument("--play-device", default="plughw:CARD=Device,DEV=0", help="aplay -D device (default: USB ENC Audio speaker)")
    p.add_argument("--mic-device", default="plughw:CARD=Webcam,DEV=0", help="arecord -D device (default: C922 webcam mic)")
    p.add_argument("--vad-threshold", type=float, default=0.5, help="Silero speech probability to count as voice")
    p.add_argument("--silence-s", type=float, default=1.0, help="pause that ends an utterance")
    p.add_argument("--min-level", type=float, default=0.06,
                   help="ignore utterances whose loudest frame RMS is below this (each utterance logs its level)")
    p.add_argument("--ptt", action="store_true", help="push-to-talk: Enter to start, Enter to stop")
    p.add_argument("--min-speech-s", type=float, default=0.4, help="ignore segments with less voice than this")
    p.add_argument("--context", default="", help="hint words for ASR, e.g. \"필통, 테이프, 노란색 상자\"")
    args = p.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tr = Translator(args.voice, args.speaker, args.context)

    if args.mic:
        try:
            mic_loop(tr, out_dir, args)
        except (KeyboardInterrupt, EOFError):
            log("\nbye")
        return
    for path in args.input:
        wav, _ = librosa.load(path, sr=SR, mono=True)
        log(f"\n[file] {path} ({len(wav) / SR:.1f}s)")
        handle(tr, wav.astype(np.float32), Path(path).stem, out_dir, args)


if __name__ == "__main__":
    sys.exit(main())
