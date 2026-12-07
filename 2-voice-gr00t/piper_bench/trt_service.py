"""Manage the checkpoint's local TensorRT worker as a transient user service."""

import subprocess as sp

from common import GROOT, HERE, PROFILE, PROFILE_NAMES, gpu_cmd, gpu_env, profile, read, save


def _unit(job, prof):
    path, _ = prof.job_paths(job)
    return f"piper-bench-trt-{path.name}.service"


def _unit_info(job, prof):
    output = sp.check_output(
        ["systemctl", "--user", "show", "-p", "LoadState,ActiveState,InvocationID,MainPID", _unit(job, prof)],
        text=True, timeout=3,
    )
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def server_status(job, prof=PROFILE):
    """Return an endpoint only for the current service invocation and checkpoint."""
    path, _ = prof.job_paths(job)
    endpoint = path / "server-endpoint.json"
    try:
        record = read(endpoint)
    except FileNotFoundError:
        return "off", None
    info = _unit_info(job, prof)
    state = info["ActiveState"]
    if state == "activating":
        return "starting", None
    if state == "deactivating":
        return "stopping", None
    if (state == "active" and record.get("job_id") == job["id"]
            and record.get("instance") == info["InvocationID"] and record.get("pid") == int(info["MainPID"])
            and type(record.get("port")) is int and 0 < record["port"] <= 65535):
        return "ready", record
    return "failed", None


def stop_server(job, prof=PROFILE):
    path, _ = prof.job_paths(job)
    endpoint = path / "server-endpoint.json"
    if not endpoint.exists():
        return
    if _unit_info(job, prof)["LoadState"] != "not-found":
        result = sp.run(["systemctl", "--user", "stop", _unit(job, prof)], capture_output=True, text=True, timeout=20)
        if result.returncode and _unit_info(job, prof)["LoadState"] != "not-found":
            raise RuntimeError(result.stderr.strip())
    endpoint.unlink(missing_ok=True)


def stop_other_servers(prof=PROFILE):
    """Keep one TensorRT server on the GPU: stop the other experiment's server."""
    for name in PROFILE_NAMES:
        other = profile(name)
        if other.name == prof.name:
            continue
        job = other.active()
        if not job:
            continue
        try:
            phase, _ = server_status(job, other)
        except (KeyError, ValueError):
            continue
        if phase != "off":
            print(f"{other.title} TensorRT 서버 종료 · checkpoint-{job['step']}", flush=True)
            stop_server(job, other)


def start_server(job, prof=PROFILE):
    path, report = prof.job_paths(job)
    if job["stage"] != "ready" or read(report / "numeric.json")["status"] not in ("PASS", "WARN"):
        raise RuntimeError("검증을 완료한 체크포인트에서 서버를 시작하세요.")
    phase, _ = server_status(job, prof)
    if phase in ("starting", "ready"):
        return
    if phase == "stopping":
        raise RuntimeError("TensorRT 서버를 종료하는 중입니다.")
    if phase == "failed":
        stop_server(job, prof)
    stop_other_servers(prof)
    endpoint = path / "server-endpoint.json"
    cmd = gpu_cmd(HERE / "runtime.py", "serve", path / "model", path / "engines", job["dataset"], endpoint)
    env = gpu_env()
    # The server reads the profile for its language key (task or sub_task).
    env["PIPER_BENCH_PROFILE"] = prof.name
    # Import the same venv and CUDA/cache settings used by the platform installer.
    keys = ("PIPER_BENCH_PROFILE", "PIPER_BENCH_DIR", "ISAAC_GROOT_DIR", "GROOT_VENV", "PATH", "VIRTUAL_ENV", "PYTHONPATH", "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE",
            "MPLBACKEND", "HF_HOME", "HF_HUB_CACHE", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE",
            "LD_LIBRARY_PATH", "CUDA_VISIBLE_DEVICES", "NO_ALBUMENTATIONS_UPDATE")
    save(endpoint, {"job_id": job["id"]})
    sp.run([
        "systemd-run", "--user", "--collect", "--no-block", "--expand-environment=no",
        f"--unit={_unit(job, prof)}", "--service-type=notify", f"--working-directory={GROOT}",
        "--property=TimeoutStartSec=5min", "--property=TimeoutStopSec=8s",
        f"--property=StandardOutput=append:{report / 'server.log'}", "--property=StandardError=inherit",
        *(f"--setenv={key}" for key in keys if key in env), "--", *cmd,
    ], env=env, check=True, timeout=10)
