# 한국어 음성 → VLA(GR00T N1.7) → Piper 로봇팔

한국어로 말하면 Piper 로봇팔이 그 작업을 수행하는 시스템입니다. Jetson AGX Orin 64GB 한 대에서 인터넷 없이 돌아갑니다.

```
 마이크 ──► [1] 음성 인식   Qwen3-ASR-1.7B             한국어 음성 → 한국어 문장
                 ▼
            [2] 명령 매칭   Qwen3-4B-Instruct-2507     한국어 문장 → 영어 instruction 7개 중 하나
                 ▼                                     (목록에 없는 말은 "다시 한 번 말씀해주세요")
            [3] VLA        GR00T N1.7 (TensorRT)       instruction + 카메라 2대 + 관절 → 16스텝 동작 청크
                 ▼
            [4] 로봇       Piper (CAN)                 안전 검사(guard) 후 실행, 완료 후 기본 자세 복귀

            [모니터링] 전시용 대시보드 (읽기 전용 웹, :8765)
```

## 폴더 구성

| 폴더 | 원래 위치 | 내용 |
|---|---|---|
| [1-speech-qwen/](1-speech-qwen/) | `/mnt/ssd/Qwen` | 한국어 음성 → 영어 음성 실시간 통역(`s2st.py`), 음성 명령 매칭(`command_match.py`), 지연 측정 |
| [2-voice-gr00t/](2-voice-gr00t/) | `/mnt/ssd/voice-gr00t` | 음성 워커(`voice_worker.py`) + Piper 패널(`piper_bench/`): GR00T 추론 서버, 로봇 제어, 안전 검사, 복귀 경로 |
| [3-dashboard/](3-dashboard/) | `/mnt/ssd/sy` | ArmStrong 전시용 대시보드 (Demo / Teleoperation 탭, 3D 팔 표시) |
| [4-gui-mockup/](4-gui-mockup/) | `/mnt/ssd/eunsil` | Piper GUI 디자인 시안 (tkinter, 기능 연결 없음) |

각 폴더의 `README.md`에 실행 방법과 세부 설명이 있습니다.

## 빠른 실행 (Jetson)

```bash
/mnt/ssd/voice-gr00t/start.sh          # Piper 패널 → "음성 지시" 탭
/mnt/ssd/sy/run_gui.sh                 # 대시보드 + 패널 + 음성/서버 한 번에 켜기
/mnt/ssd/Qwen/run.sh --mic --play      # (별도) 한국어 → 영어 음성 통역
```

## 저장소에 없는 것

스크립트는 Jetson의 원래 경로(`/mnt/ssd/...`)를 그대로 가리킵니다. 아래는 용량 때문에 저장소에 넣지 않았습니다.

- Python 환경: `/mnt/ssd/Qwen/.venv`, `/mnt/ssd/gr00t-piper-bench/venv`
- 모델 캐시: `/mnt/ssd/Qwen/hf_cache` (Qwen3-ASR / Qwen3-4B / Qwen3-TTS, 약 7.6 GB)
- GR00T 코드·체크포인트·TensorRT 엔진·시험 기록: `/mnt/ssd/gr00t-piper-bench`, `/mnt/ssd/gr00t-piper-bench-2026-11-26`
- 학습 데이터·LeRobot Piper: `/mnt/ssd/piper-vla`
- 로그, 출력 wav, 백업 파일(`*.bak*`, `*.orig*`)
