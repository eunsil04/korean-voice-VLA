#!/usr/bin/env python3
"""Teleop monitor against a FAKE LeLab (status API + joint WebSocket). No robot, no LeLab.

    python3 tests/test_teleop.py
"""
import asyncio
import json
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))
import websockets  # noqa: E402

from teleop import TeleopMonitor  # noqa: E402

ACTIVE = {"v": False}
HTTP_PORT, WS_PORT = 18980, 18981


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = json.dumps({"teleoperation_active": ACTIVE["v"], "follower_type": "piper"}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


async def joints(ws, path=None):
    t = 0.0
    while True:
        t += 1 / 30
        await ws.send(json.dumps({"type": "joint_update", "timestamp": time.time(),
                                  "joints": {"joint_1.pos": 30 * t, "joint_2.pos": 0.0, "gripper.pos": 40.0}}))
        await asyncio.sleep(1 / 30)


def ws_server():
    async def main():
        async with websockets.serve(joints, "127.0.0.1", WS_PORT):
            await asyncio.Future()
    asyncio.run(main())


def main():
    threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", HTTP_PORT), Fake).serve_forever, daemon=True).start()
    threading.Thread(target=ws_server, daemon=True).start()
    time.sleep(0.5)
    with tempfile.TemporaryDirectory() as d:
        mon = TeleopMonitor(f"http://127.0.0.1:{HTTP_PORT}", __file__, "lo", Path(d) / "h.json", lambda **k: None)
        # The fake serves HTTP and WS on different ports; point the WS URL at the WS port.
        mon._ws_url = f"ws://127.0.0.1:{WS_PORT}/ws/joint-data"
        mon.start()
        time.sleep(1.5)
        s = mon.snapshot()
        ok = s["lelab"] == "on" and not s["active"] and s["ready"]
        print("idle:", s["lelab"], s["active"], s["ready"], "PASS" if ok else "FAIL")
        ACTIVE["v"] = True
        time.sleep(2.5)
        s, lv = mon.snapshot(), mon.level()
        ok2 = s["active"] and s["streaming"] and s["joint_count"] == 3 and s["gripper"] == 40.0 and lv["motion"] > 0.1
        print("active:", s["active"], s["streaming"], s["joint_count"], s["gripper"], lv, "PASS" if ok2 else "FAIL")
        ACTIVE["v"] = False
        time.sleep(1.5)
        s = mon.snapshot()
        ok3 = not s["active"] and s["history"][0]["status"] == "completed" and s["history"][0]["duration"] > 1
        print("ended:", s["history"][0], "PASS" if ok3 else "FAIL")
        saved = json.loads((Path(d) / "h.json").read_text())
        ok4 = saved[-1]["status"] == "completed"
        print("history saved:", "PASS" if ok4 else "FAIL")
        mon.close()
    print("ALL PASS" if ok and ok2 and ok3 and ok4 else "SOME CHECKS FAILED")
    return 0 if ok and ok2 and ok3 and ok4 else 1


if __name__ == "__main__":
    sys.exit(main())
