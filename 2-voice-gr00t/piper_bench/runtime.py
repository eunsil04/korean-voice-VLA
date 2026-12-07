"""Executed with the pinned NVIDIA GR00T environment, on the Jetson GPU."""

import os
import socket
import sys
from pathlib import Path

from adapter import PiperPolicy
from common import INITIAL_NOISE, LANGUAGE_KEY, read, save


def fix_initial_noise(policy, mode):
    """Use one fixed starting point for the TensorRT action head instead of fresh noise.

    The TensorRT forward (scripts/deployment/trt/trt_model_forward.py) reads the
    action head's init_actions, when present, in both its eager and CUDA graph paths.
    Baseline bundles attach the engines to the action head itself; optimized (K/V reuse)
    bundles keep them in the head's _trt_optimization_runner.
    """
    import torch

    if mode == "random":
        return "random"
    if mode != "zero":
        raise ValueError(f"INITIAL_NOISE must be 'zero' or 'random', not {mode!r}")
    head = policy.model.action_head
    runner = getattr(head, "_trt_optimization_runner", None)
    engine = getattr(runner if runner is not None else head, "state_encoder_engine", None)
    if engine is None:
        raise RuntimeError("TensorRT action head not loaded; cannot fix the initial noise")
    shape = (1, head.config.action_horizon, head.action_dim)
    dtype = next(dtype for name, _shape, dtype in engine.in_meta if name == "state")
    head.init_actions = torch.zeros(shape, device="cuda", dtype=dtype)
    # The optimized runner copies init_actions when it captures its CUDA graph; refresh a
    # graph captured earlier so it does not keep the random start it was captured with.
    graph = getattr(runner, "_graph_state", None)
    if graph is not None:
        graph.initial_actions.copy_(head.init_actions.expand_as(graph.initial_actions))
    return "zero"


def main():
    import tensorrt as trt
    import torch
    from gr00t.data.embodiment_tags import EmbodimentTag
    from gr00t.deployment.modes import InferenceMode, VerifyMode
    from gr00t.policy.gr00t_policy import Gr00tPolicy
    from trt.trt_model_forward import close_tensorrt_engines, setup_tensorrt_engines

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA GPU를 사용할 수 없습니다.")
    print(
        f"{torch.cuda.get_device_name(0)} · PyTorch {torch.__version__} · TensorRT {trt.__version__}",
        flush=True,
    )
    mode = sys.argv[1]
    if mode == "check":
        from huggingface_hub import hf_hub_download

        # Exercise gated access (or the existing shared cache) before a large download.
        hf_hub_download("nvidia/Cosmos-Reason2-2B", "config.json")
        return
    model, engines, dataset, result = map(Path, sys.argv[2:])
    tag = EmbodimentTag.NEW_EMBODIMENT
    if mode == "verify":
        import math

        from trt.verify_n1d7_trt import VerifyConfig
        from trt.verify_n1d7_trt import main as verify

        score = float(
            verify(
                VerifyConfig(
                    str(model),
                    str(dataset),
                    str(engines),
                    mode=VerifyMode.n17_full_pipeline,
                    embodiment_tag=tag,
                )
            )
        )
        job = read(result.parent / "job.json")
        save(
            result,
            {
                "repo": job["repo"],
                "revision": job["revision"],
                "checkpoint": job["step"],
                "execution_profile": job.get("execution_profile", "baseline"),
                "device": torch.cuda.get_device_name(0),
                "pytorch": str(torch.__version__),
                "tensorrt": str(trt.__version__),
                "cosine": score if math.isfinite(score) else None,
                "passed": score > 0.999 and math.isfinite(score),
                "status": "PASS" if score > 0.999 else "WARN" if score > 0.99 else "FAIL",
                "dataset": str(dataset),
                "sample": "episode 0, frame 0",
                "threshold": 0.999,
            },
        )
        if not math.isfinite(score) or score <= 0.99:
            raise RuntimeError(f"최종 액션 cosine {score} (NVIDIA 검증기의 FAIL 범위)")
        return
    import zmq
    from gr00t.policy.server_client import PolicyServer

    policy = Gr00tPolicy(embodiment_tag=tag, model_path=str(model), device="cuda")
    setup_tensorrt_engines(policy, str(engines), mode=InferenceMode.n17_full_pipeline)
    try:
        if mode == "benchmark":
            import numpy as np
            from benchmark_inference import benchmark_components, benchmark_policy_e2e, set_seed
            from gr00t.data.dataset.lerobot_episode_loader import LeRobotEpisodeLoader
            from trt.export_onnx_n1d7 import prepare_observation

            loader = LeRobotEpisodeLoader(dataset_path=str(dataset), modality_configs=policy.get_modality_config())
            obs = prepare_observation(policy, loader, traj_idx=0)
            warmup, calls = 10, 30
            set_seed(42)
            samples = benchmark_components(policy, obs, num_iterations=calls, warmup=warmup)
            set_seed(42)
            samples.update(benchmark_policy_e2e(policy, obs, num_iterations=calls, warmup=warmup))
            stats = {
                stage: {"mean_ms": float(np.mean(ms)), "p50_ms": float(np.median(ms)),
                        "p95_ms": float(np.percentile(ms, 95))}
                for stage, ms in samples.items()
            }
            meta = read(engines / "export_metadata.json")
            save(result, {
                "execution_profile": meta["execution_profile"], "quantization": meta["quantization"],
                "denoising_steps": meta["num_inference_timesteps"], "dataset": str(dataset),
                "sample": "episode 0, frame 0", "seed": 42, "warmup": warmup, "calls_per_stage": calls,
                "device": torch.cuda.get_device_name(0), **stats,
            })
            print(f"액션 헤드 {stats['action_head']['mean_ms']:.1f} ms · "
                  f"전체 추론 {stats['e2e']['mean_ms']:.1f} ms (평균, 로컬 호출)", flush=True)
            return
        noise = fix_initial_noise(policy, INITIAL_NOISE)
        print(f"초기 노이즈 · {noise}", flush=True)
        with PolicyServer(PiperPolicy(policy, LANGUAGE_KEY), host="127.0.0.1", port="*") as server:
            endpoint = server.socket.getsockopt_string(zmq.LAST_ENDPOINT)
            identity = {"job_id": model.parent.name, "instance": os.environ.get("INVOCATION_ID"), "pid": os.getpid(),
                        "initial_noise": noise}
            server.register_endpoint("server_info", lambda: identity, requires_input=False)
            save(result, {**identity, "port": int(endpoint.rsplit(":", 1)[1])})
            notify = os.environ.get("NOTIFY_SOCKET")
            if notify:
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                    sock.sendto(b"READY=1", "\0" + notify[1:] if notify.startswith("@") else notify)
            server.run()
    finally:
        close_tensorrt_engines(policy)


if __name__ == "__main__":
    main()
