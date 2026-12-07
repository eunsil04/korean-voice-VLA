"""One managed checkpoint at a time. Only physical trials can advance the queue."""

import argparse
import hashlib
import json
import math
import shutil
import signal
import socket
import subprocess as sp
import sys
import threading
import time
import uuid
from pathlib import Path

import requests
from trt_service import server_status, start_server, stop_server
from common import (
    DEFAULT_ACTION_HZ,
    DEFAULT_BLEND_STEPS,
    DEFAULT_CONTROL_HZ,
    DEFAULT_EXECUTION_PROFILE,
    DEFAULT_HOME_SPEED,
    DEFAULT_TRIAL_SPEED,
    GIB,
    GROOT,
    HERE,
    HF_REPO,
    HF_REV,
    MANIFEST,
    PROFILE,
    LANGUAGE_KEY,
    SUBTASK,
    TASKS,
    REV,
    ROBOT_PY,
    ROOT,
    SAMPLE,
    STATION_SOCKET,
    STEPS,
    active,
    clear_job,
    gpu_cmd,
    gpu_env,
    job_paths,
    locked,
    matches_model,
    new_job,
    persist,
    read,
    save,
    station_running,
    validate_speed_percent,
)


def check_source():
    head = sp.check_output(["git", "-C", GROOT, "rev-parse", "HEAD"], text=True).strip()
    if head != REV:
        raise ValueError(f"모델 카드 기준 Isaac-GR00T {REV[:7]}이 필요합니다. 현재 {head[:7]}")


def check_sample(path):
    for name in ("info.json", "stats.json", "modality.json", "episodes.jsonl", "tasks.jsonl"):
        if not (path / "meta" / name).is_file():
            raise ValueError(f"GR00T v2.1 표본에 meta/{name} 파일이 필요합니다.")
    layout = read(path / "meta/modality.json")
    for group, keys in {
        "video": ["external_camera", "wirst_camera"],
        "state": ["arm_1", "arm_2", "gripper"],
        "action": ["arm_1", "arm_2", "gripper"],
    }.items():
        if not all(k in layout[group] for k in keys):
            raise ValueError(f"학습 모델과 다른 데이터셋 {group} 키")


def check_runtime():
    check_source()
    sp.run(gpu_cmd(HERE / "runtime.py", "check"), env=gpu_env(), check=True)


def space(required):
    free = shutil.disk_usage(ROOT).free
    if free < required:
        raise OSError(
            f"SSD 여유 {free / GIB:.1f} GiB · 이 단계 예상 필요 공간 {required / GIB:.1f} GiB"
        )


def digest(path, meta):
    if path.stat().st_size != meta["size"]:
        return False
    if meta["sha256"]:
        h = hashlib.sha256()
    else:
        h = hashlib.sha1(f"blob {meta['size']}\0".encode())
    with path.open("rb") as src:
        for block in iter(lambda: src.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest() == (meta["sha256"] or meta["blob"])


def fetch(url, dest, meta):
    if dest.is_file() and digest(dest, meta):
        return
    part = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(3):
        try:
            offset = part.stat().st_size if part.exists() else 0
            if offset and (
                offset > meta["size"] or (offset == meta["size"] and not digest(part, meta))
            ):
                part.unlink()
                offset = 0
            if offset < meta["size"]:
                headers = {"Range": f"bytes={offset}-"} if offset else {}
                with requests.get(url, headers=headers, stream=True, timeout=(15, 90)) as response:
                    response.raise_for_status()
                    if response.status_code == 206:
                        if not response.headers.get("Content-Range", "").startswith(
                            f"bytes {offset}-"
                        ):
                            raise ValueError("서버에서 잘못된 다운로드 범위를 반환했습니다.")
                    else:
                        offset = 0
                    total = offset
                    last = 0
                    with part.open("ab" if offset else "wb") as f:
                        for data in response.iter_content(chunk_size=2 * 1024 * 1024):
                            total += len(data)
                            if total > meta["size"]:
                                raise ValueError("파일 크기가 저장소 기록과 다릅니다.")
                            f.write(data)
                            if time.monotonic() - last > 4:
                                print(f"{dest.name}  {total / meta['size']:.0%}", flush=True)
                                last = time.monotonic()
            if not digest(part, meta):
                raise ValueError("다운로드 해시가 다릅니다.")
            part.replace(dest)
            return
        except (requests.RequestException, ValueError) as e:
            # Signed download URLs must not be persisted in logs.
            print(f"{dest.name}: {type(e).__name__} (시도 {attempt + 1}/3)", flush=True)
            if attempt == 2:
                raise RuntimeError(f"{dest.name} 다운로드 확인 실패. 재시도할 수 있습니다.") from None
            time.sleep(attempt + 1)


def patch_model(model):
    idx = read(model / "model.safetensors.index.json")
    if set(idx["weight_map"].values()) != {f.name for f in model.glob("*.safetensors")}:
        raise ValueError("체크포인트 가중치 조각과 인덱스가 일치하지 않습니다.")
    for name in ("config.json", "processor_config.json"):
        f = model / name
        data = read(f)
        cfg = data if name == "config.json" else data["processor_kwargs"]
        if (
            cfg.get("crop_fraction") != 0.95
            or cfg.get("shortest_image_edge") != 256
            or cfg.get("image_target_size") != [256, 256]
            or not cfg.get("use_albumentations")
        ):
            raise ValueError(f"{name}의 영상 전처리 규격이 예상과 다릅니다.")
        if name == "processor_config.json":
            modalities = cfg["modality_configs"]["new_embodiment"]
            if modalities["language"]["modality_keys"] != [LANGUAGE_KEY]:
                raise ValueError(f"이 저장소에는 {LANGUAGE_KEY} 지시문으로 학습한 체크포인트가 필요합니다.")
        cfg["letter_box_transform"] = True
        save(f, data)


def benchmark(job):
    path, report = job_paths(job)
    print(f"액션 헤드 및 전체 추론 시간 측정 · {job.get('execution_profile', 'baseline')}", flush=True)
    sp.run(
        gpu_cmd(HERE / "runtime.py", "benchmark", path / "model", path / "engines",
                job["dataset"], report / "timing.json"),
        cwd=GROOT, env=gpu_env(), check=True,
    )


def prepare(step, dataset, execution_profile=None):
    current = active()
    if current and not matches_model(current):
        raise ValueError("이전 저장소의 작업을 먼저 폐기하세요.")
    if current and current["step"] != step:
        raise ValueError(f"현재 작업 checkpoint-{current['step']}을 먼저 마무리하세요.")
    if current and current["stage"] not in ("download", "export", "build", "verify", "ready"):
        raise ValueError("기존 체크포인트의 정리를 완료하세요.")
    if current:
        saved_profile = current.get("execution_profile", "baseline")
        if execution_profile is not None and execution_profile != saved_profile:
            raise ValueError(f"진행 중인 변환의 실행 프로필은 {saved_profile}입니다.")
        execution_profile = saved_profile
    elif execution_profile is None:
        execution_profile = DEFAULT_EXECUTION_PROFILE
    if current and current["stage"] == "ready":
        print("실기 시험 준비 완료", flush=True)
        return
    dataset = Path(current["dataset"] if current else dataset)
    check_sample(dataset)
    check_runtime()
    job = current or new_job(step, dataset, execution_profile)
    path, report = job_paths(job)
    model = path / "model"
    model.mkdir(exist_ok=True)
    if job["stage"] == "download":
        label = f"checkpoint-{step}"
        files = MANIFEST["files"][label]
        remaining = sum(
            max(
                0,
                m["size"]
                - max(
                    (f.stat().st_size for f in (model / n, model / (n + ".part")) if f.is_file()),
                    default=0,
                ),
            )
            for n, m in files.items()
        )
        # Later stages hold ONNX (about 6.2 GB) and then engines (about 6.2 GB) next to the
        # weights; 16 GiB covers both with roughly 3 GiB to spare.
        space(remaining + 16 * GIB)
        print(f"{label} 다운로드 · 2개 가중치 조각과 추론 설정", flush=True)
        for n, m in files.items():
            fetch(f"https://huggingface.co/{HF_REPO}/resolve/{HF_REV}/{label}/{n}", model / n, m)
        patch_model(model)
        job["stage"] = "export"
        persist(job)
    pipeline = GROOT / "scripts/deployment/build_trt_pipeline.py"
    for stage, after, subdir, budget in [
        ("export", "build", "onnx", 15),
        ("build", "verify", "engines", 8),
    ]:
        if job["stage"] != stage:
            continue
        output = path / subdir
        if output.exists():
            shutil.rmtree(output)
        space(budget * GIB)
        print(f"{stage.upper()} 진행 중 · 상세 로그 {report / (stage + '.log')}", flush=True)
        sp.run(
            gpu_cmd(
                pipeline,
                "--model-path",
                model,
                "--dataset-path",
                dataset,
                "--embodiment-tag",
                "NEW_EMBODIMENT",
                "--output-dir",
                path,
                "--steps",
                stage,
                "--execution-profile",
                execution_profile,
                "--quantization",
                "none",
                "--log-file",
                report / (stage + ".log"),
            ),
            cwd=GROOT,
            env=gpu_env(),
            check=True,
        )
        if not any(output.glob("*.onnx" if stage == "export" else "*.engine")):
            raise RuntimeError(f"{stage} 결과물이 없습니다.")
        if execution_profile == "optimized":
            metadata = read(output / "export_metadata.json")
            if not metadata.get("optimized_action_head") or metadata.get("quantization") != "none":
                raise RuntimeError("K/V 재사용 엔진의 내보내기 설정을 확인하세요.")
            suffix = "onnx" if stage == "export" else "engine"
            for name in (f"dit_cross_kv_bf16.{suffix}", "action_head_constants.pt"):
                if not (output / name).is_file():
                    raise FileNotFoundError(output / name)
        job["stage"] = after
        persist(job)
    if job["stage"] == "verify":
        if (path / "onnx").exists():
            shutil.rmtree(path / "onnx")
        print("고정 입력으로 PyTorch와 TensorRT 액션 비교", flush=True)
        sp.run(
            gpu_cmd(
                HERE / "runtime.py",
                "verify",
                model,
                path / "engines",
                dataset,
                report / "numeric.json",
            ),
            cwd=GROOT,
            env=gpu_env(),
            check=True,
        )
        job["stage"] = "ready"
        persist(job)
        if (not SUBTASK and "execution_profile" in job) or execution_profile == "optimized":
            try:
                benchmark(job)
            except sp.CalledProcessError as exc:
                print(f"수치 검증 완료 · 지연 측정 실패 (코드 {exc.returncode}). "
                      f"workflow.py benchmark --id {job['id']} 로 재측정할 수 있습니다.", flush=True)
    print("실기 시험 준비 완료 · 현장에서 시험을 시작하세요.", flush=True)


def parse_experiment(text):
    """The --experiment tag of a control-scheme experiment run: a small JSON object."""
    try:
        tag = json.loads(text)
    except ValueError as exc:
        raise ValueError("실험 태그를 읽을 수 없습니다.") from exc
    if not isinstance(tag, dict) or len(text) > 4000 or tag.get("kind") not in ("main", "pilot", "noise", "replay"):
        raise ValueError("실험 태그 형식이 올바르지 않습니다.")
    return tag


def monitor_trial(stream, run):
    for line in stream:
        command = line.strip()
        if command == "done":
            (run / "done").touch()
        elif command == "stop":
            break
    # EOF also cancels a return, including after a previous done.
    (run / "stop").touch()


def run_trial(job, settings):
    if job["stage"] != "ready" or read(job_paths(job)[1] / "numeric.json")["status"] not in (
        "WARN",
        "PASS",
    ):
        raise ValueError("먼저 TensorRT 변환과 수치 비교를 완료하세요.")
    settings["task"] = settings["task"].strip()
    if not settings["task"] or settings["mode"] not in ("sync", "async"):
        raise ValueError("영어 task 지시문과 추론 방식을 확인하세요.")
    experiment = settings.get("experiment")
    if experiment is not None:
        if SUBTASK:
            raise ValueError("제어 방안 실험은 메인 작업 실험에서만 진행합니다.")
        if experiment.get("kind") == "replay":
            source = Path(str(experiment.get("source", "")))
            if settings["mode"] != "async" or not (source / "requests.jsonl").is_file():
                raise ValueError(f"재생 원본의 청크 기록을 찾을 수 없습니다 · {source}")
    if SUBTASK:
        from subtasks import instructions, monitor_selections, select

        groups = instructions(settings["main_task"])
        choices = {text for group in groups.values() for text in group}
        if settings["task"] not in choices:
            raise ValueError("메인 작업에 해당하는 하위 지시를 선택하세요.")
        settings.update(instructions=groups)
    settings.update(profile=PROFILE.name, language_key=LANGUAGE_KEY)
    validate_speed_percent(settings.setdefault("home_speed", DEFAULT_HOME_SPEED))
    validate_speed_percent(settings.setdefault("trial_speed", DEFAULT_TRIAL_SPEED))
    for k, lo, hi in (
        ("action_hz", 1, 60),
        ("control_hz", 1, 200),
        ("seconds", 1, 600),
        ("blend", 0, 15),
    ):
        if not math.isfinite(settings[k]) or not lo <= settings[k] <= hi:
            raise ValueError(f"{k} 설정 범위 {lo} ~ {hi}")
    if not math.isfinite(settings.setdefault("first_open_floor", 0.0)) or not 0 <= settings["first_open_floor"] <= 300:
        raise ValueError("first_open_floor 설정 범위 0 ~ 300 mm")
    y_max = settings.setdefault("first_open_y_max", None)
    if y_max is not None and not (math.isfinite(y_max) and -150 <= y_max <= 150):
        raise ValueError("first_open_y_max 설정 범위 -150 ~ 150 mm")
    if not ROBOT_PY.is_file():
        raise FileNotFoundError(str(ROBOT_PY))
    _, report = job_paths(job)
    run = report / ("trial-" + uuid.uuid4().hex)
    run.mkdir()
    settings.update(repo=job["repo"], revision=job["revision"], label=f"checkpoint-{job['step']}",
                    execution_profile=job.get("execution_profile", "baseline"), timestamp=time.time(), id=job["id"])
    save(run / "settings.json", settings)
    job["last_trial"] = run.name
    persist(job)

    if SUBTASK:
        select(run, 0, settings["task"])
        thread = threading.Thread(target=monitor_selections, args=(sys.stdin, run, choices), daemon=True)
    else:
        thread = threading.Thread(target=monitor_trial, args=(sys.stdin, run), daemon=True)
    thread.start()
    start_server(job)  # Direct CLI trials can still start a cold server.
    while not (run / "stop").exists():
        phase, endpoint = server_status(job)
        if phase == "ready":
            save(run / "endpoint.json", endpoint)
            print(f"준비된 TensorRT 서버 연결 · checkpoint-{job['step']} · 포트 {endpoint['port']}", flush=True)
            run_robot(run, endpoint["port"])
            return
        if phase != "starting":
            raise RuntimeError(f"TensorRT 서버 준비 실패 · 로그 {report / 'server.log'}")
        time.sleep(0.25)


def run_robot(run, port):
    """Hand the trial to the panel's camera/robot station, or run it in a process of its own."""
    if not station_running():
        sp.run([ROBOT_PY, "-u", HERE / "robot.py", run, str(port)], stdin=sp.DEVNULL, check=True)
        return
    result = None
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        try:
            conn.settimeout(10)
            conn.connect(str(STATION_SOCKET))
        except OSError as exc:
            raise RuntimeError(f"카메라·로봇 연결이 아직 준비되지 않았습니다 · {exc}") from None
        conn.settimeout(None)
        conn.sendall((json.dumps({"op": "trial", "run": str(run), "port": int(port)}) + "\n").encode("utf-8"))
        print("연결된 카메라·로봇으로 시험 · 카메라와 CAN 연결은 시험 후에도 유지됩니다", flush=True)
        with conn.makefile("r", encoding="utf-8", errors="replace") as lines:
            for line in lines:
                if line.startswith("STATION_RESULT "):
                    result = json.loads(line.removeprefix("STATION_RESULT "))
                    break
                sys.stdout.write(line)
                sys.stdout.flush()
    if result is None:
        raise RuntimeError("카메라·로봇 연결이 시험 중에 끊겼습니다.")
    if not result.get("ok"):
        raise RuntimeError(result.get("error") or "실기 시험이 중단되었습니다.")


def cameras_free():
    if station_running():
        raise RuntimeError("카메라·로봇이 연결되어 있어 카메라를 따로 열 수 없습니다. 연결 해제 후 다시 시도하세요.")


def preview():
    """Run the camera-only preview until the panel sends a line or closes its pipe."""
    if not ROBOT_PY.is_file():
        raise FileNotFoundError(str(ROBOT_PY))
    print("실시간 카메라 보기 준비 중 · 카메라를 여는 데 10초쯤 걸립니다", flush=True)
    child = sp.Popen([ROBOT_PY, "-u", HERE / "robot.py", "preview"], stdin=sp.DEVNULL)

    def monitor():
        sys.stdin.readline()
        child.terminate()

    threading.Thread(target=monitor, daemon=True).start()
    code = child.wait()
    if code not in (0, -signal.SIGTERM):
        raise RuntimeError(f"실시간 카메라 보기 중단 (코드 {code}). 다른 프로그램이 카메라를 쓰고 있는지 확인하세요.")


def score(job, outcome, note):
    _, report = job_paths(job)
    run = report / job.get("last_trial", "missing")
    row = read(run / "trial.json")
    if "experiment" in read(run / "settings.json"):
        raise RuntimeError("제어 방안 실험 시행은 실험 탭에서 기록합니다. 여기서 기록하면 체크포인트가 삭제됩니다.")
    if job["stage"] != "ready" or row["execute"] is not True or row["actions_executed"] < 1:
        raise RuntimeError("실제로 명령이 전송된 실기 시험 결과가 필요합니다.")
    if outcome == "success" and row.get("abort_reason") not in (
        "duration_complete",
        "manual_stop",
        "hold_stop:GUI",
        "quit_requested",
    ):
        raise RuntimeError("오류로 중단된 시험입니다. 실패로 기록하거나 재시험하세요.")
    result = {
        "checkpoint": job["step"],
        "repo": job["repo"],
        "revision": job["revision"],
        "trial": run.name,
        "outcome": outcome,
        "note": note,
        "time": time.time(),
        "numeric": read(report / "numeric.json"),
        "settings": read(run / "settings.json"),
        "actual_commands": row["actions_executed"],
        "abort_reason": row["abort_reason"],
    }
    save(report / "result.json", result)
    job["stage"] = "cleanup"
    persist(job)
    stop_server(job)
    clear_job(job)
    print("실기 결과 저장 및 해당 체크포인트 삭제 완료", flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument(
        "op", choices=("prepare", "probe", "preview", "check", "benchmark", "server-start", "server-stop", "trial", "score", "discard", "cleanup")
    )
    p.add_argument("--step", type=int, choices=STEPS, default=max(STEPS))
    p.add_argument("--id")
    p.add_argument("--dataset", type=Path, default=SAMPLE)
    p.add_argument("--execution-profile", choices=("baseline", "optimized"))
    p.add_argument("--task", default=TASKS[0])
    p.add_argument("--main-task", choices=TASKS)
    p.add_argument("--mode", choices=("async", "sync"), default="async")
    p.add_argument("--action-hz", type=float, default=DEFAULT_ACTION_HZ)
    p.add_argument("--control-hz", type=float, default=DEFAULT_CONTROL_HZ)
    p.add_argument("--blend", type=int, default=DEFAULT_BLEND_STEPS)
    p.add_argument("--seconds", type=float, default=30)
    p.add_argument("--home-speed", type=int, default=DEFAULT_HOME_SPEED)
    p.add_argument("--trial-speed", type=int, default=DEFAULT_TRIAL_SPEED)
    # The panel always passes this. Without it the arm stays at the zero pose, as before.
    p.add_argument("--start-pose", choices=("training", "zero"), default="zero")
    p.add_argument("--return-home", action=argparse.BooleanOptionalAction, default=False)
    # Async only: drop the idle head of chunks predicted from a resting arm (common.IDLE_SKIP_*).
    p.add_argument("--idle-skip", action=argparse.BooleanOptionalAction, default=False)
    p.add_argument("--smooth", action=argparse.BooleanOptionalAction, default=True)
    # Async only: policy steps of each 16-step chunk that may be executed.
    p.add_argument("--exec-steps", type=int, choices=(8, 16), default=16)
    # Tool-point floor [mm] from the first gripper opening until the first close. 0 = off.
    p.add_argument("--first-open-floor", type=float, default=0.0)
    # Same phase: the tool point stays right of this y [mm, robot base frame]. Not given = off.
    p.add_argument("--first-open-y-max", type=float, default=None)
    # JSON tag of a control-scheme experiment run (experiment_panel.py), stored in settings.json.
    p.add_argument("--experiment", default=None)
    p.add_argument("--outcome", choices=("success", "failure"), default="failure")
    p.add_argument("--note", default="")
    args = p.parse_args()
    with locked():
        if args.op == "check":
            check_sample(args.dataset)
            print(f"변환 표본 확인 · {args.dataset}", flush=True)
            check_runtime()
        elif args.op == "probe":
            cameras_free()
            sp.run([ROBOT_PY, "-u", HERE / "robot.py", "probe"], check=True)
        elif args.op == "preview":
            cameras_free()
            preview()
        elif args.op == "prepare":
            prepare(args.step, args.dataset, args.execution_profile)
        else:
            job = active()
            if not job or job["id"] != args.id:
                raise ValueError("활성 체크포인트가 달라졌습니다. 목록을 확인하세요.")
            if args.op not in {"discard", "cleanup", "server-stop"} and not matches_model(job):
                raise ValueError("이전 저장소의 작업입니다. 현재 저장소의 가중치를 먼저 준비하세요.")
            if args.op == "benchmark":
                if job["stage"] != "ready" or server_status(job)[0] not in ("off", "failed"):
                    raise ValueError("수치 검증을 완료하고 추론 서버를 종료한 후 측정하세요.")
                benchmark(job)
            elif args.op == "server-start":
                start_server(job)
            elif args.op == "server-stop":
                stop_server(job)
            elif args.op == "trial":
                fields = ("task", "mode", "action_hz", "control_hz", "blend", "seconds", "home_speed", "trial_speed",
                          "start_pose", "smooth", "return_home", "idle_skip", "exec_steps",
                          "first_open_floor", "first_open_y_max")
                settings = {key: getattr(args, key) for key in fields}
                if SUBTASK:
                    settings["main_task"] = args.main_task
                if args.experiment:
                    settings["experiment"] = parse_experiment(args.experiment)
                run_trial(job, settings)
            elif args.op == "score":
                score(job, args.outcome, args.note)
            elif args.op == "cleanup":
                if job["stage"] != "cleanup":
                    raise ValueError("정리 단계가 아닙니다.")
                stop_server(job)
                clear_job(job)
            else:
                job["stage"] = "cleanup"
                persist(job)
                stop_server(job)
                clear_job(job)
                print("작업을 폐기했습니다. 기존 시험 기록은 보존됩니다.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"작업 중단 · {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
