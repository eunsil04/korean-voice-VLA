"""Per-stage inference speed (ms, Hz, RTF) and real-time check for the Korean->English pipeline.

  cd /mnt/ssd/Qwen && HF_HOME=$PWD/hf_cache .venv/bin/python tests/bench_latency.py

Every number is the median of REPEAT runs over the test clips, after warm-up.
Results are printed and written to tests/bench_latency.json.
"""
import os, sys, json, time, statistics as st
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("HF_HOME", str(ROOT / "hf_cache"))
os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
import warnings; warnings.filterwarnings("ignore")
import logging; logging.disable(logging.WARNING)
import numpy as np, soundfile as sf, librosa, torch

import s2st
SR = s2st.SR
REPEAT = 3
CLIPS = sorted((ROOT / "tests" / "audio").glob("ko_0*.wav"))
med = st.median


def sync():
    torch.cuda.synchronize()


def timed(fn):
    sync(); t = time.perf_counter(); r = fn(); sync()
    return r, (time.perf_counter() - t) * 1000


def main():
    R = {"device": torch.cuda.get_device_name(0), "repeat": REPEAT, "clips": [c.name for c in CLIPS]}
    wavs = [librosa.load(c, sr=SR, mono=True)[0].astype(np.float32) for c in CLIPS]

    # ---------- VAD ----------
    seg = s2st.Segmenter()
    x = sf.read(ROOT / "tests" / "audio" / "sim_stream.wav", dtype="float32")[0]
    F = s2st.Segmenter.FRAME
    frames = [x[i:i + F] for i in range(0, len(x) - F, F)][:600]
    for f in frames[:50]:
        seg.feed(f)
    per = []
    for f in frames:
        t = time.perf_counter(); seg.feed(f); per.append((time.perf_counter() - t) * 1000)
    fms = F / SR * 1000
    R["vad"] = {"ms_per_frame": med(per), "p95_ms": float(np.percentile(per, 95)), "frame_ms": fms,
                "need_hz": 1000 / fms, "capacity_hz": 1000 / med(per), "rtf": med(per) / fms}

    # ---------- models ----------
    tr = s2st.Translator("preset", "Ryan")          # loads ASR + LLM + CustomVoice TTS, captures graphs
    from faster_qwen3_tts import FasterQwen3TTS
    base = FasterQwen3TTS.from_pretrained(s2st.TTS_BASE, dtype=torch.bfloat16); base.warmup()

    # ---------- ASR ----------
    rows = []
    for w in wavs:
        ms = med([timed(lambda: tr.transcribe(w))[1] for _ in range(REPEAT)])
        rows.append({"audio_s": len(w) / SR, "ms": ms, "rtf": ms / 1000 / (len(w) / SR)})
    ko = [tr.transcribe(w) for w in wavs]
    R["asr"] = {"per_clip": rows, "ms": med([r["ms"] for r in rows]), "rtf": med([r["rtf"] for r in rows])}

    # ---------- MT (LLM) ----------
    rows, en = [], []
    for k in ko:
        msgs = [{"role": "system", "content": s2st.SYSTEM_PROMPT}, {"role": "user", "content": k}]
        ids = tr.tok.apply_chat_template(msgs, add_generation_prompt=True, return_tensors="pt").to(tr.llm.device)
        ts, n = [], 0
        for _ in range(REPEAT):
            out, ms = timed(lambda: tr.llm.generate(ids, max_new_tokens=256, do_sample=False))
            ts.append(ms); n = out.shape[1] - ids.shape[1]
        _, pre = timed(lambda: tr.llm(ids))                       # prefill only (prompt -> first token)
        ms = med(ts)
        rows.append({"in_tokens": ids.shape[1], "out_tokens": n, "ms": ms, "prefill_ms": pre,
                     "ms_per_token": (ms - pre) / max(1, n - 1), "tokens_per_s": (n - 1) / max(1e-6, (ms - pre) / 1000)})
        en.append(tr.tok.decode(out[0, ids.shape[1]:], skip_special_tokens=True).strip())
    R["mt"] = {"per_clip": rows, "ms": med([r["ms"] for r in rows]),
               "ms_per_token": med([r["ms_per_token"] for r in rows]), "tokens_per_s": med([r["tokens_per_s"] for r in rows])}

    # ---------- TTS (streaming, per codec frame) ----------
    def tts_stream(model, kind, text, wav, ref_text, chunk):
        kw = dict(text=text, language="English", chunk_size=chunk)
        if kind == "clone":
            p = Path(os.environ.get("TMPDIR", "/tmp")) / "bench_ref.wav"; sf.write(p, wav, SR)
            kw.update(ref_audio=str(p), ref_text=ref_text); fn = model.generate_voice_clone_streaming
        else:
            kw.update(speaker="Ryan"); fn = model.generate_custom_voice_streaming
        sync(); t0 = time.perf_counter(); first = None; steps = 0; samples = 0; prefill = 0.0; decode = 0.0; sr = 24000
        for a, sr, info in fn(**kw):
            if first is None:
                sync(); first = (time.perf_counter() - t0) * 1000
            steps = info["total_steps_so_far"]; samples += len(np.asarray(a).reshape(-1))
            prefill += info["prefill_ms"]; decode += info["decode_ms"]
        sync(); total = (time.perf_counter() - t0) * 1000
        if kind == "clone":
            model._voice_prompt_cache.clear()
        return {"ttfa_ms": first, "total_ms": total, "steps": steps, "audio_s": samples / sr,
                "prefill_ms": prefill, "ms_per_step": (decode) / max(1, steps)}

    R["tts"] = {}
    for kind, model in (("preset", tr.tts), ("clone", base)):
        rows = []
        for e, w, k in zip(en, wavs, ko):
            rs = [tts_stream(model, kind, e, w, k, s2st.STREAM_CHUNK) for _ in range(REPEAT)]
            r = {key: med([x[key] for x in rs]) for key in rs[0]}
            r["codec_hz"] = r["steps"] / r["audio_s"]
            r["gen_hz"] = 1000 / r["ms_per_step"]
            r["rtf"] = r["total_ms"] / 1000 / r["audio_s"]
            rows.append(r)
        ttfa_by_chunk = {}
        for c in (1, 2, 4, 12):
            ttfa_by_chunk[c] = med([tts_stream(model, kind, en[1], wavs[1], ko[1], c)["ttfa_ms"] for _ in range(REPEAT)])
        R["tts"][kind] = {"per_clip": rows,
                          **{k: med([r[k] for r in rows]) for k in ("ttfa_ms", "ms_per_step", "gen_hz", "codec_hz", "rtf", "prefill_ms")},
                          "ttfa_by_chunk_ms": ttfa_by_chunk}

    # ---------- end-to-end ----------
    for kind in ("preset", "clone"):
        comp = R["asr"]["ms"] + R["mt"]["ms"] + R["tts"][kind]["ttfa_ms"]
        R.setdefault("e2e", {})[kind] = {"compute_to_first_sound_ms": comp,
                                         "with_end_of_speech_wait_ms": comp + 1000.0}
    R["gpu_peak_gb"] = torch.cuda.max_memory_allocated() / 1e9
    (ROOT / "tests" / "bench_latency.json").write_text(json.dumps(R, indent=1, ensure_ascii=False))
    report(R)


def report(R):
    v, a, m = R["vad"], R["asr"], R["mt"]
    print(f"\n### {R['device']}  (median of {R['repeat']} runs, {len(R['clips'])} clips)\n")
    print(f"VAD  Silero    : {v['ms_per_frame']:.2f} ms / 32 ms frame (p95 {v['p95_ms']:.2f})  "
          f"-> {v['capacity_hz']:.0f} Hz possible vs {v['need_hz']:.2f} Hz needed  RTF {v['rtf']:.3f}")
    print(f"ASR  1.7B      : {a['ms']:.0f} ms per utterance  RTF {a['rtf']:.3f}  "
          + " ".join(f"[{r['audio_s']:.1f}s->{r['ms']:.0f}ms]" for r in a["per_clip"]))
    print(f"MT   4B        : {m['ms']:.0f} ms per sentence  {m['ms_per_token']:.1f} ms/token = {m['tokens_per_s']:.1f} tok/s  "
          + " ".join(f"[{r['out_tokens']}tok {r['ms']:.0f}ms]" for r in m["per_clip"]))
    for k, t in R["tts"].items():
        print(f"TTS  {k:<9} : {t['ms_per_step']:.1f} ms/frame = {t['gen_hz']:.1f} Hz vs {t['codec_hz']:.1f} Hz needed "
              f"({t['gen_hz'] / t['codec_hz']:.2f}x real-time)  RTF {t['rtf']:.2f}  first audio {t['ttfa_ms']:.0f} ms  "
              f"(chunk 1/2/4/12: " + "/".join(f"{x:.0f}" for x in t["ttfa_by_chunk_ms"].values()) + " ms)")
    for k, e in R["e2e"].items():
        print(f"E2E  {k:<9} : ASR+MT+TTS first audio = {e['compute_to_first_sound_ms']:.0f} ms  "
              f"(+1.0 s end-of-speech pause = {e['with_end_of_speech_wait_ms']:.0f} ms)")
    print(f"GPU peak allocated: {R['gpu_peak_gb']:.1f} GB")


if __name__ == "__main__":
    main()
