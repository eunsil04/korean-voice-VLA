"""Re-transcribe the English outputs with Qwen3-ASR to confirm they are intelligible English."""
import os, sys, json
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("HF_HOME", str(ROOT / "hf_cache"))
import torch, librosa
from qwen_asr import Qwen3ASRModel
asr = Qwen3ASRModel.from_pretrained("Qwen/Qwen3-ASR-1.7B", dtype=torch.bfloat16, device_map="cuda:0")
out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "out"
for line in (out_dir / "log.jsonl").read_text(encoding="utf-8").splitlines():
    r = json.loads(line)
    wav, _ = librosa.load(out_dir / Path(r["out"]).name, sr=16000)
    back = asr.transcribe(audio=(wav, 16000))[0]
    print(f"{r['name']}\n  target EN : {r['en']}\n  heard     : ({back.language}) {back.text}\n")
