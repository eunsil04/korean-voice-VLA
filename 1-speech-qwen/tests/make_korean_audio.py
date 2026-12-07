"""Generate Korean test utterances with Qwen3-TTS (Korean preset speaker)."""
import os, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("HF_HOME", str(ROOT / "hf_cache"))
import torch, soundfile as sf
from qwen_tts import Qwen3TTSModel

SENTENCES = [
    "안녕하세요, 만나서 반갑습니다.",
    "오늘 날씨가 정말 좋네요. 같이 산책하러 갈까요?",
    "로봇 팔로 휴지를 집어서 상자 안에 넣어 주세요.",
    "회의는 내일 오후 세 시에 시작합니다.",
    "이 근처에 맛있는 식당이 있으면 추천해 주세요.",
]
out = ROOT / "tests" / "audio"; out.mkdir(parents=True, exist_ok=True)
m = Qwen3TTSModel.from_pretrained("Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
                                  dtype=torch.bfloat16, device_map="cuda:0", attn_implementation="sdpa")
print("speakers:", m.get_supported_speakers())
ko = [s for s in m.get_supported_speakers() if s.lower() == "sohee"][0]
for i, s in enumerate(SENTENCES, 1):
    wavs, sr = m.generate_custom_voice(text=s, language="Korean", speaker=ko)
    p = out / f"ko_{i:02d}.wav"; sf.write(p, wavs[0], sr); print(p, len(wavs[0]) / sr, "s:", s)
(out / "reference.txt").write_text("\n".join(SENTENCES) + "\n", encoding="utf-8")
