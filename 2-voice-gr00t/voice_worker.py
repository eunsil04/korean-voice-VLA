#!/usr/bin/env python3
"""Serve Korean speech and text commands over a JSON-lines pipe."""

import argparse
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time


if __name__ == "__main__":
    # Keep the protocol pipe private, including from native code and subprocesses.
    sys.stdout.flush()
    protocol = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    sys.stdout = sys.stderr

QWEN_DIR = Path(os.environ.get("QWEN_CMD_DIR") or "/mnt/ssd/Qwen").resolve()
sys.path.insert(0, str(QWEN_DIR))

from command_match import COMMANDS, RETRY_MSG, CommandMatcher, log
from s2st import SR, Segmenter

import librosa
import numpy as np
import torch


class ScoringMatcher(CommandMatcher):
    def scores(self, ko: str) -> tuple[int | None, list[float], bool, str]:
        """(index or None if rejected, the seven command scores, keyword override, reason)."""
        # Let match build the prompt and apply the keyword/reject rules. Observe its single
        # model forward pass to recover the raw scores (digit 0 = "none of them", then 1..7).
        probs = None

        def capture_scores(_model, _args, output):
            nonlocal probs
            logits = output.logits[0, -1, self.digit_ids].float()
            probs = torch.softmax(logits, dim=-1)[1:]

        hook = self.llm.register_forward_hook(capture_scores)
        try:
            command, _, reason = super().match(ko)
        finally:
            hook.remove()

        scores = probs.tolist()
        if command is None:
            return None, scores, False, reason
        index = COMMANDS.index(command)
        return index, scores, index != int(probs.argmax()), reason


class Microphone:
    def __init__(self, device, requests):
        command = ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(SR), "-c", "1"]
        if device:
            command += ["-D", device]
        self._requests = requests
        self._lock = threading.Lock()
        self._first_frame = threading.Event()
        self.ended = threading.Event()
        self._frames = None
        self._process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self):
        try:
            frame_bytes = Segmenter.FRAME * 2
            while len(raw := self._process.stdout.read(frame_bytes)) == frame_bytes:
                with self._lock:
                    # Discard idle frames so a new recording always starts fresh.
                    if self._frames is not None:
                        self._frames.append(raw)
                self._first_frame.set()
        finally:
            self.ended.set()
            self._first_frame.set()
            self._requests.put(self)

    @property
    def recording(self):
        return self._frames is not None

    def begin(self):
        with self._lock:
            self._frames = []
        if not self._first_frame.wait(timeout=3) or self.ended.is_set() or self._process.poll() is not None:
            raise RuntimeError("Could not open microphone or read audio from arecord")

    def finish(self):
        with self._lock:
            if self._frames is None:
                raise RuntimeError("Not recording")
            frames, self._frames = self._frames, None
        if self.ended.is_set() or self._process.poll() is not None:
            raise RuntimeError("Microphone capture stopped unexpectedly")
        return frames

    def close(self):
        self._process.terminate()
        try:
            self._process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
        self._reader.join()
        self._process.stdout.close()


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, ensure_ascii=False, allow_nan=False),
          file=protocol, flush=True)


def result(matcher, *, ko=None, wav=None):
    asr_s = 0.0
    if wav is not None:
        start = time.perf_counter()
        ko = matcher.transcribe(wav)
        asr_s = time.perf_counter() - start
        if not ko:
            log(f"[asr] No speech recognised ({asr_s:.3f}s)")
            emit("empty", reason="No speech recognised")
            return

    start = time.perf_counter()
    index, probs, override, reason = matcher.scores(ko)
    match_s = time.perf_counter() - start
    log(f"[match] KO: {ko} (ASR {asr_s:.3f}s, match {match_s:.3f}s)"
        + ("" if index is not None else f" -> rejected: {reason}"))
    if index is None:
        emit("empty", reason=RETRY_MSG)
        return
    emit("result", ko=ko, command=COMMANDS[index], index=index, p=probs[index],
         probs=probs, override=override, asr_s=asr_s, match_s=match_s)


def read_requests(requests):
    try:
        for line in sys.stdin.buffer:
            requests.put(line)
    finally:
        requests.put(None)


def serve(matcher, device):
    requests = queue.Queue()
    threading.Thread(target=read_requests, args=(requests,), daemon=True).start()
    mic = None
    emit("ready")
    try:
        while (request := requests.get()) is not None:
            try:
                if isinstance(request, Microphone):
                    if mic is request:
                        mic.close()
                        mic = None
                        raise RuntimeError("Microphone capture stopped unexpectedly")
                    continue

                message = json.loads(request.decode("utf-8"))
                if not isinstance(message, dict):
                    raise ValueError("Expected a JSON object")
                op = message.get("op")
                if op == "start":
                    if mic is not None and mic.recording:
                        raise RuntimeError("Already recording")
                    if mic is None:
                        mic = Microphone(device, requests)
                    try:
                        mic.begin()
                    except Exception:
                        mic.close()
                        mic = None
                        raise
                    emit("recording")
                elif op in ("stop", "cancel"):
                    if mic is None:
                        raise RuntimeError("Not recording")
                    frames = mic.finish()
                    if op == "stop":
                        if len(frames) * Segmenter.FRAME / SR < 0.3:
                            emit("empty", reason="Recording shorter than 0.3 s")
                            continue
                        wav = np.frombuffer(b"".join(frames), dtype="<i2").astype(np.float32) / 32768.0
                        peak = float(np.abs(wav).max())
                        if 0 < peak < 0.5:
                            wav *= 0.5 / peak
                        result(matcher, wav=wav)
                elif op == "text":
                    if mic is not None and mic.recording:
                        raise RuntimeError("Stop or cancel recording before matching text")
                    ko = message.get("text")
                    if not isinstance(ko, str):
                        raise ValueError("Expected a string in 'text'")
                    result(matcher, ko=ko)
                elif op == "file":
                    if mic is not None and mic.recording:
                        raise RuntimeError("Stop or cancel recording before loading a file")
                    path = message.get("path")
                    if not isinstance(path, str):
                        raise ValueError("Expected a string in 'path'")
                    if not Path(path).is_file():
                        raise FileNotFoundError(path)
                    wav, _ = librosa.load(path, sr=SR, mono=True, dtype=np.float32)
                    result(matcher, wav=wav)
                else:
                    raise ValueError(f"Unknown op: {op!r}")
            except Exception as exc:
                emit("error", message=str(exc) or type(exc).__name__)
    finally:
        if mic is not None:
            mic.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mic-device", default="plughw:CARD=Webcam,DEV=0")
    args = parser.parse_args()
    try:
        matcher = ScoringMatcher()
    except Exception as exc:
        log(f"[load] {type(exc).__name__}: {exc}")
        emit("error", message=str(exc) or type(exc).__name__)
        return 1
    serve(matcher, args.mic_device)
    return 0


if __name__ == "__main__":
    sys.exit(main())
