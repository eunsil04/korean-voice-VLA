#!/usr/bin/env python3
"""Run /mnt/ssd/voice-gr00t/voice_worker.py unchanged and mirror its activity to the dashboard.

run_worker.sh starts this file instead of voice_worker.py once
/mnt/ssd/sy/bridge/install_voice_tap.sh has been applied. The worker's own code, models and
JSON-lines protocol to the Piper panel stay exactly the same; this wrapper only observes:

  * ops the panel sends   (start / stop / cancel / text / file)
  * events the worker emits (ready / recording / result / empty / error)
  * the Korean transcript as soon as ASR finishes (before command matching)
  * the microphone RMS level of every 32 ms audio frame (numbers only, never audio)

Everything is sent as fire-and-forget UDP datagrams to 127.0.0.1 (default port 47811).
No reply is ever awaited, a send error is ignored, and if the dashboard is not running the
datagrams are simply dropped. If patching fails for any reason the worker runs unpatched.
"""

import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

if __name__ == "__main__":
    # Same protocol-pipe setup as voice_worker.py's own __main__ block: keep the real stdout
    # private for the JSON protocol and send everything else (native libs, prints) to stderr.
    sys.stdout.flush()
    _protocol = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    sys.stdout = sys.stderr

TAP_ADDR = ("127.0.0.1", int(os.environ.get("ARMSTRONG_TAP_PORT", "47811")))


def _worker_dir():
    env = os.environ.get("VOICE_WORKER_DIR")
    if env:
        return Path(env)
    if (Path.cwd() / "voice_worker.py").is_file():  # run_worker.sh cds into its own folder
        return Path.cwd()
    return Path("/mnt/ssd/voice-gr00t")


class Tap:
    def __init__(self, addr):
        self.addr = addr
        self.pid = os.getpid()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        # Mirrors of the worker's own state, so a dashboard started later can catch up.
        self.ready = False
        self.busy = False
        self.mic = None

    def send(self, kind, **fields):
        try:
            payload = json.dumps({"k": kind, "t": time.time(), "pid": self.pid, **fields},
                                 ensure_ascii=False, allow_nan=False, default=str)
            self.sock.sendto(payload.encode("utf-8"), self.addr)
        except Exception:  # never let monitoring disturb the worker
            pass

    def heartbeat(self):
        while True:
            mic = self.mic
            self.send("hb", ready=self.ready, busy=self.busy,
                      rec=bool(mic is not None and getattr(mic, "recording", False)))
            time.sleep(1.0)


class _QueueTap:
    """Forward the panel's request lines unchanged and report which op each one is."""

    def __init__(self, queue, tap):
        self._queue, self._tap = queue, tap

    def put(self, item, *args, **kwargs):
        if isinstance(item, (bytes, bytearray)):
            try:
                message = json.loads(item.decode("utf-8"))
                if isinstance(message, dict) and isinstance(message.get("op"), str):
                    if message["op"] in ("stop", "text", "file"):
                        self._tap.busy = True
                    self._tap.send("op", op=message["op"])
            except Exception:
                pass
        return self._queue.put(item, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._queue, name)


class _LevelReader:
    """Wrap arecord's stdout: pass every byte through, report each frame's RMS level."""

    def __init__(self, raw, mic, tap, np):
        self._raw, self._mic, self._tap, self._np = raw, mic, tap, np

    def read(self, n=-1):
        data = self._raw.read(n)
        try:
            if data and len(data) >= 2:
                samples = self._np.frombuffer(data[: len(data) // 2 * 2], dtype="<i2").astype(self._np.float32)
                rms = float(self._np.sqrt(self._np.mean(samples * samples)) / 32768.0)
                self._tap.send("lvl", rms=round(rms, 5), rec=bool(self._mic.recording))
        except Exception:
            pass
        return data

    def __getattr__(self, name):
        return getattr(self._raw, name)


def install(vw, tap):
    """Patch the imported voice_worker module in place. Raises if its layout changed."""
    original_emit = vw.emit

    def emit(event, **fields):
        original_emit(event, **fields)  # the panel always gets its line first
        if event == "ready":
            tap.ready = True
        elif event in ("result", "empty", "error"):
            tap.busy = False
        tap.send("ev", event=event, **fields)

    original_read_requests = vw.read_requests

    def read_requests(requests):
        return original_read_requests(_QueueTap(requests, tap))

    original_mic_read = vw.Microphone._read

    def mic_read(self):
        tap.mic = self
        self._process.stdout = _LevelReader(self._process.stdout, self, tap, vw.np)
        return original_mic_read(self)

    original_transcribe = vw.ScoringMatcher.transcribe

    def transcribe(self, wav):
        start = time.perf_counter()
        text = original_transcribe(self, wav)
        tap.send("asr", ko=text, asr_s=round(time.perf_counter() - start, 3))
        return text

    # Check every hook point exists before changing anything.
    for name in ("protocol", "result", "serve", "main"):
        if not hasattr(vw, name):
            raise AttributeError(f"voice_worker.{name} not found")
    vw.emit = emit
    vw.read_requests = read_requests
    vw.Microphone._read = mic_read
    vw.ScoringMatcher.transcribe = transcribe


def main():
    sys.path.insert(0, str(_worker_dir()))
    import voice_worker as vw  # noqa: E402  (heavy: torch, transformers, librosa)

    vw.protocol = _protocol
    try:
        tap = Tap(TAP_ADDR)
        install(vw, tap)
        threading.Thread(target=tap.heartbeat, daemon=True, name="armstrong-tap-hb").start()
        print(f"[armstrong-tap] mirroring voice events to udp://{TAP_ADDR[0]}:{TAP_ADDR[1]}", file=sys.stderr, flush=True)
    except Exception as exc:
        print(f"[armstrong-tap] disabled, running the worker unpatched · {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
    return vw.main()


if __name__ == "__main__":
    sys.exit(main())
