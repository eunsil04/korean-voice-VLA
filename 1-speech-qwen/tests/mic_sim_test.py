"""Realistic mic test without a human: real room noise (recorded from the webcam mic) +
Korean commands with mid-sentence hesitations + short non-speech blips, streamed frame by
frame through the same Segmenter the live mic loop uses, then transcribed by Qwen3-ASR.

Compares the new Silero segmenter against the old energy-threshold VAD.

  .venv/bin/python tests/mic_sim_test.py <room_noise.wav>
"""
import os, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("HF_HOME", str(ROOT / "hf_cache"))
import warnings; warnings.filterwarnings("ignore")
import numpy as np, soundfile as sf, librosa, torch

SR = 16000
CACHE = ROOT / "tests" / "audio" / "sim"
import hashlib
_key = lambda p: hashlib.md5(p.encode()).hexdigest()[:10]
# each command is a list of pieces; between pieces the speaker hesitates for `gap` seconds
COMMANDS = [
    (["필통을 집어서", "노란색 상자에 놔둬."], 0.7),
    (["테이프를 집어서 노란색 상자에 넣어줘."], 0.0),
    (["노란색 상자에", "옮겨줘."], 0.6),
    (["빨간 컵을 들어서", "오른쪽으로 조금만 옮겨 줘."], 0.8),
    (["휴지를 집어서 파란색 상자 안에 넣어 주세요."], 0.0),
    (["로봇 팔을", "처음 위치로 돌려놔."], 0.7),
]


def pieces():
    CACHE.mkdir(parents=True, exist_ok=True)
    need = [p for c, _ in COMMANDS for p in c if not (CACHE / f"{_key(p)}.wav").exists()]
    if need:
        from faster_qwen3_tts import FasterQwen3TTS
        m = FasterQwen3TTS.from_pretrained("Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice")
        for p in need:
            w, sr = m.generate_custom_voice(text=p, speaker="Sohee", language="Korean")
            sf.write(CACHE / f"{_key(p)}.wav", librosa.resample(np.asarray(w[0]), orig_sr=sr, target_sr=SR), SR)
        del m; torch.cuda.empty_cache()
    return {p: sf.read(CACHE / f"{_key(p)}.wav", dtype="float32")[0] for c, _ in COMMANDS for p in c}


def trim(x, thr=0.01):
    idx = np.where(np.abs(x) > thr)[0]
    return x[idx[0]:idx[-1] + 1] if len(idx) else x


def build_stream(noise, clips, rng):
    """noise bed + commands (and blips) at realistic level; returns stream, reference list."""
    speech_rms = 0.06                                   # ~4-5x the room noise rms
    parts, refs = [np.zeros(int(2.0 * SR), np.float32)], []
    for i, (cmd, gap) in enumerate(COMMANDS):
        utt = []
        for j, p in enumerate(cmd):
            x = trim(clips[p]); x = x / (np.sqrt(np.mean(x ** 2)) + 1e-9) * speech_rms
            if j:
                utt.append(np.zeros(int(gap * SR), np.float32))
            utt.append(x.astype(np.float32))
        parts += utt
        refs.append(" ".join(cmd))
        parts.append(np.zeros(int(2.5 * SR), np.float32))
        if i % 2 == 0:                                  # a knock / cough-like blip between commands
            n = int(rng.uniform(0.08, 0.25) * SR)
            blip = rng.normal(0, 0.15, n).astype(np.float32) * np.hanning(n).astype(np.float32)
            parts += [blip, np.zeros(int(2.0 * SR), np.float32)]
    sig = np.concatenate(parts)
    bed = np.tile(noise, int(np.ceil(len(sig) / len(noise))))[:len(sig)]
    return np.clip(sig + bed, -1, 1).astype(np.float32), refs


def old_energy_vad(stream):
    """The previous mic loop: RMS threshold = max(0.01, 3*noise floor), 0.8 s pause ends."""
    block = int(SR * 0.03)
    frames = [stream[i:i + block] for i in range(0, len(stream) - block, block)]
    floor = float(np.median([np.sqrt(np.mean(f ** 2)) for f in frames[:33]]))
    thr = max(0.01, floor * 3.0)
    out, buf, speaking, silent, pre = [], [], False, 0, []
    for x in frames[33:]:
        e = float(np.sqrt(np.mean(x ** 2)))
        if not speaking:
            pre = (pre + [x])[-10:]
            if e > thr:
                speaking, buf, silent = True, pre[:], 0
            continue
        buf.append(x)
        silent = silent + 1 if e < thr * 0.6 else 0
        if silent * 0.03 >= 0.8:
            w = np.concatenate(buf); speaking = False
            if len(w) / SR >= 0.5:
                out.append(w)
    return out


def new_silero(stream):
    from s2st import Segmenter
    seg = Segmenter()
    out, F = [], Segmenter.FRAME
    for i in range(0, len(stream) - F, F):
        r = seg.feed(stream[i:i + F])
        if r is not None:
            out.append(r[0])
    return out, seg


def cer(ref, hyp):
    norm = lambda s: "".join(ch for ch in s if ch.isalnum())
    r, h = norm(ref), norm(hyp)
    d = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(h) + 1):
            prev, d[j] = d[j], min(d[j] + 1, d[j - 1] + 1, prev + (r[i - 1] != h[j - 1]))
    return d[len(h)] / max(1, len(r))


def main():
    noise, sr = sf.read(sys.argv[1], dtype="float32")
    assert sr == SR
    rng = np.random.default_rng(0)
    stream, refs = build_stream(noise, pieces(), rng)
    sf.write(ROOT / "tests" / "audio" / "sim_stream.wav", stream, SR)
    print(f"stream {len(stream) / SR:.1f}s, {len(refs)} commands (4 with a hesitation pause), 3 blips\n")

    from qwen_asr import Qwen3ASRModel
    asr = Qwen3ASRModel.from_pretrained("Qwen/Qwen3-ASR-1.7B", dtype=torch.bfloat16, device_map="cuda:0")
    tr = lambda w: asr.transcribe(audio=(w * (0.5 / max(1e-6, np.abs(w).max())), SR), language="Korean")[0].text.strip()

    new_segs, seg = new_silero(stream)
    for name, segs in [("OLD energy VAD", old_energy_vad(stream)), ("NEW Silero VAD", new_segs)]:
        hyps = [tr(w) for w in segs]
        print(f"=== {name}: {len(segs)} segments for {len(refs)} commands")
        for h, w in zip(hyps, segs):
            print(f"  [{len(w) / SR:4.1f}s] {h}")
        if name.startswith("NEW"):
            print(f"  (ignored blips: {[round(b, 2) for b in seg.ignored]})")
            if len(hyps) == len(refs):
                cs = [cer(r, h) for r, h in zip(refs, hyps)]
                for r, h, c in zip(refs, hyps, cs):
                    print(f"    ref {r}\n    hyp {h}   CER {c:.0%}")
                print(f"  mean CER {np.mean(cs):.1%}")
        print()


if __name__ == "__main__":
    main()
