#!/usr/bin/env python3
"""End-to-end check of bridge/voice_tap.py around the REAL voice_worker.py, with stubbed models.

Runs the worker through the tap exactly as run_worker.sh would (Qwen venv python), drives the
same JSON-lines protocol the Piper panel uses, and checks that
  1. the panel-side protocol output is unchanged (ready / result / empty lines), and
  2. the tap mirrors ops, events, the ASR transcript and mic levels over UDP.
No GPU, no model, no robot. The microphone part uses --mic (an otherwise unused ALSA device).

    python3 tests/test_voice_tap.py [--mic plughw:CARD=Device,DEV=0]
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = "/mnt/ssd/Qwen/.venv/bin/python"
PORT = 47999


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mic", default=None, help="ALSA device for the recording test (skipped if omitted)")
    args = ap.parse_args()

    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", PORT))
    udp.settimeout(0.2)
    env = dict(os.environ, QWEN_CMD_DIR=str(ROOT / "tests/stub_qwen"), ARMSTRONG_TAP_PORT=str(PORT),
               VOICE_WORKER_DIR="/mnt/ssd/voice-gr00t", PYTHONDONTWRITEBYTECODE="1")
    cmd = [PY, "-u", str(ROOT / "bridge/voice_tap.py"), "--mic-device", args.mic or "null"]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=env, cwd="/mnt/ssd/voice-gr00t")
    packets = []

    def drain(seconds):
        end = time.time() + seconds
        while time.time() < end:
            try:
                packets.append(json.loads(udp.recv(65536)))
            except socket.timeout:
                pass

    def send(op, **kw):
        proc.stdin.write(json.dumps({"op": op, **kw}, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def reply():
        return json.loads(proc.stdout.readline())

    ok = True

    def check(cond, label):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + label)
        ok &= bool(cond)

    try:
        check(reply() == {"event": "ready"}, "protocol: ready line unchanged")
        send("text", text="콜라 좀 상자에 넣어줘")
        r = reply()
        check(r["event"] == "result" and r["command"] == "Put the cola can in the box" and len(r["probs"]) == 7,
              "protocol: text → result line unchanged")
        send("text", text="오늘 날씨 어때")
        check(reply() == {"event": "empty", "reason": "다시 한 번 말씀해주세요"}, "protocol: rejection line unchanged")
        if args.mic:
            send("start")
            check(reply() == {"event": "recording"}, "protocol: recording")
            drain(1.0)
            send("stop")
            r = reply()
            check(r["event"] == "result" and r["ko"] == "보리차를 상자에 넣어줘", "protocol: mic → result")
        drain(1.5)
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)
        err = proc.stderr.read()

    kinds = [p["k"] for p in packets]
    ops = [p["op"] for p in packets if p["k"] == "op"]
    events = [p["event"] for p in packets if p["k"] == "ev"]
    check("[armstrong-tap] mirroring" in err, "tap installed (stderr notice)")
    check("hb" in kinds and any(p.get("ready") for p in packets if p["k"] == "hb"), "tap: heartbeat with ready flag")
    check(ops[:2] == ["text", "text"], f"tap: ops mirrored {ops}")
    check("result" in events and "empty" in events, f"tap: events mirrored {events}")
    if args.mic:
        levels = [p for p in packets if p["k"] == "lvl"]
        check(len(levels) > 10 and any(p["rec"] for p in levels), f"tap: {len(levels)} mic level packets")
        check(any(p["k"] == "asr" and p["ko"] == "보리차를 상자에 넣어줘" for p in packets), "tap: ASR transcript mirrored")
    check(proc.returncode == 0, f"worker exit code {proc.returncode}")
    print("ALL PASS" if ok else "SOME CHECKS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
