# ArmStrong 전시용 대시보드

음성 명령 → GR00T N1.7 → Piper 로봇팔 시스템의 처리 과정과 로봇 상태를 관람객에게 보여 주는 **읽기 전용 모니터링 화면**입니다.
Jetson에서 작은 웹 서버가 돌고, 노트북은 브라우저 전체 화면으로 접속합니다. 노트북에는 아무것도 설치하지 않습니다.

이 대시보드는 로봇·패널·음성 워커·TensorRT 서버에 **어떤 명령도 보내지 않습니다**. 기존 프로그램이 이미 쓰고 있는 파일과 (선택 설치하는) 음성 탭 신호만 읽습니다.

---

## 1. 빠른 실행

**Jetson** (기존 Piper 패널 `/mnt/ssd/voice-gr00t/start.sh`가 떠 있는 상태에서):

```bash
/mnt/ssd/sy/run_gui.sh                # Jetson 화면에 전체 화면 GUI (서버가 떠 있으면 그대로 사용)
/mnt/ssd/sy/run_gui.sh --window       # 일반 창으로 (Piper 패널 창과 나란히)
/mnt/ssd/sy/run_gui.sh --no-browser   # 서버만 실행, 노트북에서 접속 (Ctrl+C로 종료)
/mnt/ssd/sy/start_dashboard.sh        # 백그라운드 실행, 접속 주소 출력
/mnt/ssd/sy/stop_dashboard.sh         # 종료 (HTTP·UDP 소켓 정리 후 종료)
/mnt/ssd/sy/start_dashboard.sh --foreground   # 터미널에서 직접 실행 (Ctrl+C로 종료)
```

**노트북**: 브라우저에서 `http://<Jetson 주소>:8765/` 를 엽니다.

| 연결 | 주소 |
|---|---|
| 같은 LAN (유선 end0) | `http://10.0.86.11:8765/` |
| Tailscale | `http://100.120.226.64:8765/` |
| 방화벽 등으로 직접 접속이 안 될 때 | `ssh -L 8765:localhost:8765 pearl@<Jetson>` 후 `http://localhost:8765/` |

- 전체 화면: 화면 더블클릭 또는 **F** 키. 키오스크 모드로 바로 열려면 `scripts/open_dashboard.sh <주소>` (Linux/macOS), `scripts\open_dashboard.bat <주소>` (Windows).
- 전체 화면에서 마우스를 3초 움직이지 않으면 커서가 숨겨집니다.
- 화면은 1920×1080 기준으로 디자인되었고 창 크기에 맞춰 비율을 유지하며 확대/축소됩니다.
- 로그인 시 자동 실행하려면 `scripts/armstrong-dashboard.service` 상단 주석을 따르세요 (systemd 사용자 서비스).

## 1-1. 탭: Demo / Teleoperation

화면 오른쪽 위의 탭으로 두 모드를 오갑니다. 키보드 **1**/**2**로도 바꿀 수 있고, `http://pearl-jetson:8765/#teleop`처럼 주소에 붙이면 해당 탭으로 바로 열립니다. 마지막으로 고른 탭은 브라우저에 저장됩니다.
탭 전환은 **화면만 바꿉니다.** 로봇이나 프로그램에 명령을 보내지 않습니다.

| | Demo | Teleoperation |
|---|---|---|
| 내용 | 음성 → GR00T → Piper 자동 시연 | 사람이 SO101 리더암을 움직이면 Piper가 따라 움직이는 체험 |
| 실행 프로그램 | Piper 패널 (`/mnt/ssd/voice-gr00t/start.sh`) | LeLab (`cd /mnt/ssd/piper-vla && make lelab`, http://localhost:8000)에서 Teleoperate 시작 |
| 왼쪽 아래 | 음성 입력, 마이크 레벨 | 리더암 입력. 파형은 실제 관절 속도, 관절 수와 그리퍼 값도 표시 |
| PROCESS | 음성 인식 → 명령 변환 → 로봇 동작 | 리더암 입력 (SO101) → 관절 변환 (SO101→Piper) → 로봇 동작 (Piper 실시간 추종) |
| ROBOT STATUS | Idle / Executing / Completed … | Idle / Teleoperating / Completed, 조작 시간 |
| 최근 기록 | 최근 명령 기록 | 최근 조작 기록 (세션 시작 시각, 길이) → `run/teleop_history.json` |
| SYSTEM ONLINE 조건 | 패널, station, GR00T 서버, 음성 인식 | LeLab 실행 중, 리더암 USB 연결, Piper CAN(can2) 켜짐 |

**Teleoperation 화면 구성**: 위쪽은 큰 카메라 두 대이고, 아래 한 줄에 제목 | 손 버튼 | 최근 조작 기록이 놓입니다. PROCESS와 ROBOT STATUS는 이 탭에서 표시하지 않습니다.

**손 버튼(조작 시작/종료)**: 대시보드에서 로봇을 움직이는 유일한 기능입니다.
- 누르면 `POST /api/teleop/start`가 호출됩니다. LeLab이 꺼져 있으면 `systemd-run --user --unit=armstrong-lelab bash scripts/run_lelab.sh`(= `make lelab`)로 실행하고(로그 `run/lelab.log`), `/health`가 응답할 때까지 최대 2분 기다립니다. 그다음 LeLab 화면의 Teleoperate 버튼과 **같은** `POST /move-arm` 요청을 보냅니다. 요청 본문은 로봇 프로필 `piper-so101.json`의 leader_port, follower_type, follower_port, leader_config, follower_config 값입니다.
- 다시 누르면 `POST /stop-teleoperation`을 보냅니다.
- 시작을 거부하는 경우: Demo 작업(GR00T 시험)이 실행 중일 때, 리더암 USB가 없을 때, CAN이 꺼져 있을 때, 다른 사이트에서 온 요청(Origin 불일치, 403)일 때.
- LeLab은 버튼으로 실행된 뒤 계속 켜져 있습니다. 끄려면 `systemctl --user stop armstrong-lelab`을 실행합니다.
- 주의: 대시보드 주소에 접속할 수 있는 사람은 누구나 이 버튼을 누를 수 있습니다. 전시장 밖으로 열려 있지 않은 네트워크(Tailscale/LAN)에서만 쓰세요.
- 검증: 가짜 LeLab으로 시작 → 관절 수신 → 종료, 요청 본문, 다른 사이트 요청 차단(403)을 확인했습니다. **실제 리더암과 Piper로는 아직 시험하지 않았습니다.**

**실시간 로봇 동작(3D)**: Teleoperation 탭 아래 오른쪽 칸입니다. LeLab이 조작 중에 보내는 Piper 관절값(정규화 −100~100)을 각도로 바꿔 Piper 팔 모형을 그립니다(`web/sim.js`, three.js는 `web/vendor/`에 포함되어 인터넷이 필요 없습니다).
- 각도 변환은 `lerobot_robot_piper`와 같은 식(관절 부호 [−1, 1, 1, −1, 1, −1], 관절 한계 사이 선형 변환)입니다. 한계값 J1 ±150°, J3 −170~0°, J5 ±70°, J6 ±180°는 시험 기록 277건(목표 정규화 값 ↔ 도착 실측 각도)으로 맞췄고 오차는 0.05° 이하입니다. J2(0~180°)와 J4(±100°)는 기록상 값이 변하지 않아 Piper 사양값을 썼습니다. **이 두 관절은 실제 조작으로 한 번 확인이 필요합니다.**
- 팔 모양은 piper_sdk 공식 DH 파라미터로 계산합니다. `guard.py`의 정기구학과 1 mm 이내로 일치하는 것을 확인했습니다. 링크는 원통과 박스로 단순화했으며, 실제 외형(CAD) 모델은 아닙니다.
- **좌표 그리드**: 바닥에 100 mm 격자가 있습니다(x −150~450, y ±300 mm). 좌표 원점은 로봇 받침 중심이고 X는 앞, Y는 왼쪽, Z는 위입니다. 축 표시는 팔에 가리지 않도록 격자 앞쪽 모서리에 그립니다.
- **그리퍼 끝 점과 좌표**: 주황 점은 그리퍼 끝(플랜지 + 도구 길이 135.8 mm, `safety.json`, `guard.py`의 바닥 검사와 같은 기준)입니다. 바닥까지 점선을 내려 높이를 보여 주고, 칸 오른쪽 위에 X·Y·Z 값(mm)을 실시간으로 표시합니다. 조작 세션마다 최근 120개 위치를 궤적으로 남깁니다.
- 조작 중이 아닐 때는 마지막 자세(처음에는 기본 자세)를 회색 표시와 함께 보여 줍니다. WebGL이 없는 브라우저에서는 같은 계산을 2D 캔버스로 그립니다.

Teleoperation 데이터 출처(모두 읽기 전용): LeLab의 `GET /teleoperation-status`(1초마다), 조작 중일 때만 구독하는 `WS /ws/joint-data`, 리더암 시리얼 장치 파일 존재 여부, `/sys/class/net/can2`.
LeLab은 관절 프레임을 이미 1/30초마다 계산하고 클라이언트별로 최신 프레임 하나만 보내므로, 대시보드가 구독해도 조작 루프에 부담을 주지 않습니다. 제어 API(`/move-arm`, `/stop-teleoperation`)는 손 버튼을 눌렀을 때만 호출합니다.

**카메라 주의**: LeLab의 Piper 조작은 카메라를 열지 않습니다. 대시보드 영상은 패널의 카메라·로봇 연결(station)이 쓰는 프레임이므로, Teleoperation 탭에서도 영상을 보려면 station이 켜져 있어야 합니다. station(CAN 피드백 수신만 함)과 LeLab 조작을 동시에 켰을 때 문제가 없는지는 아직 실기로 확인하지 않았습니다.
검증: `python3 tests/test_teleop.py` (가짜 LeLab으로 대기 → 조작 → 종료 흐름과 기록 저장을 확인합니다. 통과)

## 2-0. 한 번에 켜기 (run_gui.sh)

`/mnt/ssd/sy/run_gui.sh`(또는 `--window`, `--no-browser`)를 실행하면 다음을 순서대로 합니다.
1. 대시보드 서버가 꺼져 있으면 켜고, 켜져 있으면 그대로 씁니다.
2. Piper 패널이 꺼져 있으면 `/mnt/ssd/voice-gr00t/start.sh`로 띄웁니다(로그 `run/panel.log`).
3. 패널 입구에 `bringup`을 보냅니다. 패널은 **꺼져 있는 것만** 자기 버튼 함수로 켭니다: 음성 인식 켜기(`toggle_worker`), 카메라·로봇 연결(`station_connect`, 관절 피드백만 받고 팔 명령은 차단), GR00T 서버 시작(`server-start`). 셋 다 팔을 움직이지 않습니다. 음성 모델은 약 40초 뒤 준비됩니다.
4. 대시보드 화면을 엽니다.
- 패널을 그냥 켤 때는 지금처럼 아무것도 자동으로 켜지지 않습니다(체크포인트 실험 등에 영향 없음).
- 자동 켜기를 빼려면 `ARMSTRONG_NO_BRINGUP=1 ./run_gui.sh`
- 수정 전 패널이 떠 있으면 "패널을 닫고 다시 실행하면 자동 연결이 동작합니다"를 출력합니다.

## 2-0-1. Enter = 작업 완료 (Demo 탭)

Demo 탭에서 Enter를 누르면 패널의 "작업 완료" 버튼과 같습니다(`POST /api/voice/done` → 패널 `finish_task()`, 실행 중인 작업이 있을 때만 받아들임).

## 2-0-3. 스페이스바 = 마이크 버튼 (Demo 탭)

Demo 탭에서 스페이스바를 누르면 빨간 마이크 버튼을 누른 것과 같습니다(말하기 시작 → 다시 누르면 말하기 끝). 키를 누르고 있어도 한 번만 동작합니다.

## 2-0-2. Esc = 비상 정지 (두 탭 공통)

대시보드에서 Esc를 누르면 진행 중인 것을 모두 멈춥니다(`POST /api/estop`).
1. 실행 중인 시험 폴더에 `stop` 파일을 **직접** 만듭니다. `robot.py`는 이 파일을 0.025초마다 확인하고, 보이면 바로 정지(hold stop)를 보냅니다. 패널의 "시험 정지 Esc"가 결국 만드는 것과 같은 파일이므로, 패널이 바쁘거나 이전 버전이어도 동작합니다. 팔은 현재 자세에서 멈춥니다(복귀 안 함).
2. 패널에 `estop`(패널의 Esc와 같음)을 보내 패널 화면 상태를 맞추고, 대기 중인 시험과 녹음을 취소합니다(패널 입구는 0.02초마다 확인).
3. LeLab 리더암 조작이 실행 중이면 종료합니다.
- 화면에는 누르는 즉시 "정지 요청"이 뜨고, 결과("정지 · 작업 정지" 등)로 바뀝니다.
- 주의: 브라우저 전체 화면(F 키/더블클릭)에서는 첫 Esc가 전체 화면을 끄는 데 쓰여 페이지에 전달되지 않을 수 있습니다. 키오스크 모드(`run_gui.sh`, `open_dashboard`)에서는 Esc가 그대로 전달됩니다.

## 2-1. 빨간 마이크 버튼 (Demo 탭: 말하기 / 말하기 끝)

Demo 탭의 마이크 버튼을 누르면 Piper 패널의 **"말하기"를 누른 것과 똑같이** 동작하고, 다시 누르면 "말하기 끝"이 됩니다. 인식이 끝나면 패널이 평소처럼 해당 작업을 시작합니다(로봇이 움직임).
- 구현: `bridge/install_panel_remote.sh`로 `/mnt/ssd/voice-gr00t/piper_bench/voice_panel.py`에 로컬 소켓 입구(`$XDG_RUNTIME_DIR/armstrong-voice.sock`, 권한 0600)를 추가했습니다(2026-11-30, 사용자 승인. 백업: `voice_panel.py.orig-armstrong`). 이 입구는 `start`, `stop`, `cancel`만 받고, 패널 자신의 `toggle_recording()`/`cancel_recording()`을 Tk 메인 스레드에서 호출합니다. 그래서 기존 조건(음성 인식 준비됨, GR00T 서버 준비됨, 실행 중인 작업 없음 등)이 그대로 적용됩니다.
- 대시보드 API: `POST /api/voice/start`, `POST /api/voice/stop`. 다른 사이트에서 온 요청은 403으로 막습니다.
- **패널을 다시 켜야 적용됩니다.** 패널이 꺼져 있거나 수정 전 패널이 떠 있으면 버튼을 눌렀을 때 그 이유가 빨간 글씨로 표시됩니다.
- 색: 대기 중(누를 수 있음)·인식 중 빨강, 듣는 중(실제 입력) 초록 + 맥박 테두리 + 초록 파형, 꺼짐 회색.
- 되돌리기: `bridge/uninstall_panel_remote.sh`
- 검증: 수정본 사본에 소켓 명령을 보내 동작을 확인했습니다(중복 start 무시, 알 수 없는 명령 거부). 가짜 패널 소켓으로 대시보드 API를 끝까지 시험했습니다. **실제 패널과 마이크로는 아직 시험하지 않았습니다.**

## 2. 음성 탭 (마이크 상태·레벨 표시에 필요, **설치됨** 2026-11-27 21:45)

패널과 음성 워커는 비공개 stdin/stdout 파이프로 통신하므로 밖에서는 "녹음 중/인식 중" 상태와 마이크 레벨을 볼 수 없습니다.
이를 보여 주려면 아래 명령을 **한 번** 실행합니다.

```bash
/mnt/ssd/sy/bridge/install_voice_tap.sh      # 설치 (run_worker.sh 백업: run_worker.sh.orig-armstrong)
/mnt/ssd/sy/bridge/uninstall_voice_tap.sh    # 원상 복구
```

- 바뀌는 것은 `/mnt/ssd/voice-gr00t/run_worker.sh`의 **마지막 exec 줄 하나**입니다. 이 줄이 `voice_worker.py` 대신 `/mnt/ssd/sy/bridge/voice_tap.py`를 실행하게 됩니다.
- `voice_tap.py`는 원본 `voice_worker.py`를 **수정 없이 import해서 그대로 실행**하고, 다음 내용만 127.0.0.1 UDP(포트 47811)로 복사해 보냅니다: 패널이 보낸 조작(start/stop/cancel/text/file), 워커 이벤트(ready/recording/result/empty/error), ASR 결과 문장, 32 ms마다 계산한 마이크 RMS 숫자. 음성 데이터 자체는 보내지 않습니다.
- 전송은 비차단 fire-and-forget입니다. 대시보드가 꺼져 있으면 패킷은 그냥 버려지고, 패치에 실패하면 워커가 원래대로 실행됩니다.
- 설치는 다음에 패널에서 **"음성 인식 켜기"**를 누를 때부터 적용됩니다. 실행 중인 워커와 패널은 건드리지 않습니다.
- 한 번만 탭 없이 실행하려면 `ARMSTRONG_NO_TAP=1`을 지정합니다.
- 검증: `python3 tests/test_voice_tap.py --mic plughw:CARD=Device,DEV=0`. 실제 `voice_worker.py`에 모델만 스텁으로 바꿔 실행하며 GPU는 쓰지 않습니다. 패널 쪽 프로토콜 출력이 바뀌지 않는지, 탭 신호가 오는지 확인합니다. 2026-11-27 실행 결과 전부 통과했습니다.

탭이 없으면 화면은 `voice.log`로 대신 동작합니다. 이때는 한국어 문장, 인식·매칭 시간, 거절 여부만 표시되고, 마이크 상태는 "미연동"으로 표시됩니다.

## 3. 환경 조사 결과 (2026-11-27)

| 항목 | 실제 시스템 |
|---|---|
| 실행 환경 | GUI가 도는 곳도 Jetson AGX Orin(L4T R39, `end0` 10.0.86.11, Tailscale 100.120.226.64)입니다. 노트북은 네트워크로 접속만 합니다. 노트북이 직접 연결된 흔적(USB 네트워크 등)은 없습니다. |
| 로봇 프로젝트 | `/mnt/ssd/voice-gr00t`: 패널 `piper_bench/app.py`(Tk, 시스템 python3), 음성 탭 `voice_panel.py`, 워커 `voice_worker.py`. 시험 기록은 `/mnt/ssd/gr00t-piper-bench-2026-11-26`(`PIPER_BENCH_DIR`)에 있습니다. |
| 음성 인식 | **Whisper가 아니라 Qwen3-ASR-1.7B**입니다(`/mnt/ssd/Qwen/command_match.py`). 마이크는 `arecord`(C922 웹캠 마이크 또는 USB ENC)를 씁니다. 패널 ↔ 워커는 stdin/stdout JSON lines, 로그는 `voice.log`입니다. |
| 한국어 → 영어 | **번역 모델이 아닙니다.** Qwen3-4B-Instruct가 고정된 영어 instruction **7개 중 하나를 점수로 선택**하고, 목록에 없는 말은 "다시 한 번 말씀해주세요"로 거절합니다. 그래서 화면에는 "명령 변환 (KR → EN · Qwen3-4B)"로 표시합니다. |
| GR00T 추론 | `runtime.py serve`가 TensorRT 엔진으로 systemd 사용자 서비스 형태로 돌며 127.0.0.1의 ZMQ 포트로 서비스합니다. 엔드포인트는 `jobs/<id>/server-endpoint.json`에 있습니다. |
| Piper 제어 | `robot.py station`이 CAN(can2)과 카메라를 계속 열어 두고, 시험은 `station.sock`으로 받습니다. 진행 기록은 `reports/<job>/trial-*/`에 남습니다: `settings.json`(영어 instruction), `events.jsonl`(대기·시작 자세·복귀), `requests.jsonl`(GR00T 추론 요청), `done`/`stop`, `trial.json`(종료 사유). |
| 카메라 | 외부 `usb_front`(OpenCV index 6, 640×480, 180° 회전)와 손목 `d405_rgb`(index 5)가 있습니다. station이 장치를 점유하고 **모델 입력 프레임(256×256, 약 9 fps)**을 `/dev/shm/piper-bench-1000-station/*.png`에 계속 덮어씁니다. |
| 프로세스·포트 | `app.py --profile main`, `voice_worker.py`(+`arecord`), `robot.py station`, `runtime.py serve`(ZMQ 127.0.0.1)가 돌고 있습니다. 외부에 열린 포트는 ssh(22)뿐입니다. |

## 4. 구조

```
노트북 브라우저 ──HTTP──▶ Jetson: server/dashboard.py (표준 라이브러리 + Pillow, 포트 8765, nice 10)
                              │  /                 화면 (web/)
                              │  /api/events       상태 SSE (변경 즉시, 레벨 최대 20 Hz)
                              │  /stream/fpv|tpv   카메라 MJPEG (새 프레임마다 1회 인코딩, 모든 뷰어 공유)
                              │  /api/state        현재 상태 JSON
                              ▼  읽기만 함
   /proc (프로세스)  ·  <bench>/active.json + trial-*/  ·  voice.log  ·  /dev/shm/…station/*.png
   UDP 127.0.0.1:47811 ◀── bridge/voice_tap.py (음성 워커 안, 선택 설치)
```

- 카메라 장치를 직접 열지 않으므로 station과 충돌하지 않습니다. 모델을 중복으로 실행하지 않고, 로봇 소켓에도 접속하지 않습니다.
- 잠금 파일(`station.lock`, `operation.lock`)은 검사하지 않습니다. 검사하는 동안 잠금을 잠시 잡게 되기 때문입니다. 실행 여부는 `/proc`으로만 판단합니다.
- `bench_dir`는 실행 중인 패널의 `PIPER_BENCH_DIR` 환경 변수를 자동으로 따라갑니다.
- 대시보드 CPU 사용은 뷰어 1명 기준 코어 하나의 10% 안팎입니다(JPEG 재인코딩). `nice 10`과 `ionice idle`로 실행합니다.

## 5. 화면 항목과 데이터 출처

| 영역 | 항목 | 출처 | 비고 |
|---|---|---|---|
| 상단 | SYSTEM ONLINE / NOT READY | `/proc`의 패널·station·음성 워커, GR00T 서버 엔드포인트 | 빠진 항목 이름을 표시합니다. 마우스를 올리면 상세 내용이 보입니다. 서버 연결이 끊기면 OFFLINE으로 바뀝니다. |
| 상단 | LIVE DEMO | 고정 라벨 | 상태 표시가 아닙니다. |
| 카메라 | ROBOT VIEW (손목 `d405_rgb`), EXTERNAL VIEW (`usb_front`) | `/dev/shm/piper-bench-1000-station` | 레터박스를 잘라 표시합니다. 프레임 수신 1.5초 이내면 LIVE, 5초 이내면 DELAYED, 그 이상이면 NO SIGNAL과 오류 문구를 띄웁니다. station이 꺼져 있으면 그 사실을 표시합니다. |
| 음성 | 마이크 상태 + 파형 | 음성 탭 | 상태: LISTENING / PROCESSING / IDLE / ERROR / LOADING / OFF / 미연동. 파형 높이는 실제 RMS로 정합니다(−60~−10 dBFS). |
| 음성 | VOICE COMMAND (KR) | 탭 `asr`·`result` 이벤트, 없으면 `voice.log` | |
| 음성 | 영어 문장 | 탭 `result.command`, 시험 시작 후에는 `settings.json`의 `task` | 실제로 GR00T에 들어간 문장입니다. |
| PROCESS | 음성 인식 → 명령 변환 → 로봇 동작 | 탭 이벤트 + 시험 기록 | 대기, 진행 중(회전 표시), 완료(체크), 오류(!), 건너뜀(점선, 직접 입력·패널 시작). 새 명령이 들어오면 초기화됩니다. 매칭 후 12초 안에 시험이 시작되지 않으면 "시험이 시작되지 않음" 오류로 표시합니다. |
| 로봇 | Idle / Listening / Processing / Executing / Completed / Stopped / Error | 시험 기록 + 음성 상태 | "Stopped"는 정지 버튼(Esc)으로 끝난 경우입니다. 요청 목록에 없던 상태를 정직하게 표시하려고 추가했습니다. |
| 로봇 | 막대 | 상태만 표시 | **진행률이 아닙니다.** GR00T는 작업 진행률을 제공하지 않으므로 실행 중에는 움직이는 막대, 종료 후에는 꽉 찬 막대로만 보여 줍니다. |
| 로봇 | 실행 시간 | `settings.json` timestamp부터 현재(또는 `trial.json` 기록 시각)까지 | 함께 표시: 시스템이 기록한 단계(시작 자세 이동 / 폐루프 제어 / 복귀), 추론 요청 횟수, 종료 후 VLA 제어 시간. |
| 로봇 | 작업 / 대상 물체 / 목표 위치 | 실제 영어 instruction을 해석 (`server/tasks.py`) | 7개 instruction은 표로 매핑하고, 그 밖의 문장은 "Put … in …" 형식으로 해석합니다. |
| 로봇 | 실행 결과 | `trial.json`의 `end_reason`·`abort_reason`·`success` | **실행 종료와 작업 성공을 구분합니다.** 시스템은 `success`를 항상 `null`로 기록하므로 "작업 성공 여부: 시스템 판정 없음"으로 표시합니다. 실기 검증 탭에서 결과를 기록하면(`result.json`) 그 값을 보여 줍니다. |
| 좌측 | 최근 명령 3개 | 대시보드가 실행 중 본 명령 + 시작 시점의 최근 시험 기록 | 상태: 매칭됨, 실행 중, 실행 종료, 정지, 오류, 거절, 미시작 |

## 6. 연동 상태

| 기능 | 상태 |
|---|---|
| 1·3인칭 카메라 실시간 표시, 연결 감지, 오류 표시 | ✅ 연동 완료 (실측 9 fps, 장치 점유 없음) |
| 시스템 구성 요소 상태 (패널, station, 음성 워커, GR00T 서버, 체크포인트) | ✅ 연동 완료 |
| 로봇 실행 상태·단계·실행 시간·종료 사유·추론 횟수 | ✅ 연동 완료 (실제 시험 기록으로 확인) |
| 작업 유형 / 대상 물체 / 목표 위치 | ✅ 연동 완료 (실제 instruction 기반) |
| 한국어 문장, 인식·매칭 시간, 거절 | ✅ `voice.log`로 연동 완료. 탭을 설치하면 실시간 단계 표시까지 가능합니다. |
| 마이크 상태(Listening/Processing), 실시간 레벨, 단계별 진행 | ✅ 음성 탭 설치됨(`run_worker.sh` 마지막 줄, 백업 `run_worker.sh.orig-armstrong`). 패널에서 음성 인식을 켜면 동작합니다. |
| 작업 성공 여부 자동 판정 | ❌ 시스템에 해당 정보가 없습니다. 지금은 "판정 없음"으로 표시합니다. 연동하려면 패널이나 운영자가 시험마다 성공 여부를 기록해야 합니다(예: 실기 검증 탭의 결과 기록 → `result.json`). |
| 고해상도 카메라 영상 | ❌ station은 256×256 모델 입력 프레임만 공유합니다. 고해상도로 보려면 station의 `write_live()`가 원본 프레임도 함께 쓰도록 바꿔야 합니다. 로봇 코드를 수정하는 일이라 하지 않았습니다. |
| 로봇을 실제로 움직이는 테스트 | 하지 않았습니다. 모든 시험은 기존 시스템의 출력을 읽는 방식으로만 진행했습니다. |

## 7. 테스트

```bash
python3 tests/test_dashboard.py                                  # 상태 판정 단위 테스트 (12개)
python3 tests/test_voice_tap.py --mic plughw:CARD=Device,DEV=0   # 탭 E2E (스텁 모델, GPU 미사용)
```

실제 시스템을 대상으로 한 확인(2026-11-27): 패널, station, GR00T 서버 감지 정상. 카메라 두 대 LIVE(9 fps). 진행 중이던 서랍 작업을 "Executing"으로, 끝난 뒤에는 "운영자 완료 신호 · 판정 없음"으로 표시. 종료 시 소켓 정리 확인.

## 8. 파일 구조

```
/mnt/ssd/sy
├── README.md
├── config.json                 포트, 경로, 카메라 파일 이름
├── start_dashboard.sh / stop_dashboard.sh
├── server/
│   ├── dashboard.py            HTTP·SSE·MJPEG 서버, 음성/로봇 상태 판정
│   ├── sources.py              읽기 전용 데이터 소스 (/proc, 시험 기록, voice.log, 카메라 프레임)
│   └── tasks.py                instruction → 작업/물체/위치
├── web/                        index.html, app.css, app.js, fonts/ (Pretendard, OFL)
├── bridge/
│   ├── voice_tap.py            음성 워커 래퍼 (원본 무수정 실행 + UDP 미러)
│   └── install_voice_tap.sh / uninstall_voice_tap.sh
├── scripts/                    노트북용 키오스크 실행, systemd 서비스 예시
├── tests/                      단위 테스트, 탭 E2E 테스트, Qwen 스텁
└── run/                        PID, 로그 (실행 시 생성)
```

## 9. 문제 해결

- **카메라가 NO SIGNAL**: 패널에서 카메라·로봇 연결(station)이 켜져 있는지 확인하세요. 대시보드는 패널과 같은 사용자(`pearl`)로 실행해야 합니다(`/dev/shm` 폴더 권한이 0700).
- **마이크 상태 "미연동"**: 2절의 탭을 설치한 뒤 패널에서 음성 인식을 껐다 켭니다.
- **"ERROR · 음성 탭 신호 없음"**: 탭은 설치됐지만 신호가 오지 않는 상태입니다. 대시보드가 꺼져 있었거나 포트 47811을 다른 프로그램이 쓰고 있는지 확인하세요.
- **노트북에서 접속이 안 됨**: `curl http://localhost:8765/healthz`를 Jetson에서 실행해 보고, 네트워크 경로 문제라면 SSH 터널을 쓰세요.
- 대시보드 서버에는 제어 기능이 없지만 LAN에 카메라 영상을 공개합니다. 필요하면 `config.json`의 `host`를 Tailscale IP로 제한하세요.
