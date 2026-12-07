#!/usr/bin/env bash
# Let the dashboard's red mic button press the Piper panel's own "말하기 / 말하기 끝" button.
#
# Adds a local Unix socket ($XDG_RUNTIME_DIR/armstrong-voice.sock, mode 0600: this user only) to
# /mnt/ssd/voice-gr00t/piper_bench/voice_panel.py. It accepts only "start", "stop", "cancel", "done" (작업 완료), "estop" (= panel Esc) and "bringup"
# (음성 인식 켜기 + 카메라·로봇 연결 + GR00T 서버 시작, whichever are still off; never moves the arm).
# Each command is handed to the Tk main loop and runs the panel's own toggle_recording() /
# cancel_recording(), so every existing check (voice ready, server ready, no trial running …) and the
# normal flow (recognise → start the matching trial) stay exactly as when the operator clicks.
# A backup is kept; takes effect the next time the panel starts.  Undo: uninstall_panel_remote.sh
set -euo pipefail
TARGET="${1:-/mnt/ssd/voice-gr00t/piper_bench/voice_panel.py}"
BACKUP="$TARGET.orig-armstrong"
if grep -q "ARMSTRONG-REMOTE" "$TARGET"; then
    echo "already installed in $TARGET"
    exit 0
fi
[[ -e "$BACKUP" ]] || cp -p -- "$TARGET" "$BACKUP"

python3 - "$TARGET" <<'EOF'
import sys
path = sys.argv[1]
src = open(path, encoding="utf-8").read()
call_anchor = '        ttk.Label(parent, textvariable=panel.station_text, foreground="#4d6572").pack(anchor="w")\n'
def_anchor = '    def toggle_worker(self):\n'
if src.count(call_anchor) != 1 or src.count(def_anchor) != 1:
    sys.exit(f"insertion points not found exactly once in {path}; nothing changed")
call = call_anchor + '        self._armstrong_remote(parent)  # ARMSTRONG-REMOTE (dashboard mic button)\n'
methods = '''    # ARMSTRONG-REMOTE: the exhibition dashboard (/mnt/ssd/sy) presses 말하기 / 말하기 끝 through a
    # local socket (this user only). Commands run the panel's own handlers on the Tk thread, so all
    # existing checks apply. Any failure here only disables the remote; the panel works as before.
    # Undo: /mnt/ssd/sy/bridge/uninstall_panel_remote.sh
    def _armstrong_remote(self, widget):
        import queue
        import socket
        self._remote_cmds = queue.Queue()
        try:
            runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
            path = os.path.join(runtime, "armstrong-voice.sock")
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            os.chmod(path, 0o600)
            server.listen(4)
        except OSError as exc:
            self.panel.append(f"대시보드 마이크 버튼 비활성 · {exc}")
            return

        def serve():
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                with conn:
                    try:
                        conn.settimeout(2)
                        command = conn.recv(64).decode("ascii", "replace").strip()
                        if command in ("start", "stop", "cancel", "done", "bringup", "estop"):
                            self._remote_cmds.put(command)
                            conn.sendall(b"ok\\n")
                        else:
                            conn.sendall(b"unknown\\n")
                    except OSError:
                        pass

        threading.Thread(target=serve, daemon=True, name="armstrong-remote").start()

        def poll():
            try:
                while True:
                    command = self._remote_cmds.get_nowait()
                    if command == "start" and self.phase == "ready":
                        self.toggle_recording()
                    elif command == "stop" and self.phase == "recording":
                        self.toggle_recording()
                    elif command == "cancel":
                        self.cancel_recording()
                    elif command == "done":
                        self.finish_task()  # same as the 작업 완료 button (it checks can_finish_task)
                    elif command == "estop":
                        # Same as the panel's own Esc key: stop the running/queued trial where it is.
                        if self.phase == "recording":
                            self.cancel_recording()
                        if self.panel.op == "trial" or self.panel.station_queue:
                            self.panel.stop()
                    elif command == "bringup":
                        # Turn on what is still off, with the panel's own buttons' handlers. None of these
                        # moves the arm: the station connects cameras + CAN feedback with arm commands blocked.
                        if self.process is None:
                            self.toggle_worker()                          # 음성 인식 켜기
                        if self.panel.station is None:
                            self.panel.station_connect(quiet=True)        # 카메라·로봇 연결
                        if self.panel.server_phase in ("off", "failed") and self.panel.proc is None:
                            self.panel.server_command("server-start")     # GR00T TensorRT 서버 시작
            except queue.Empty:
                pass
            except Exception as exc:  # never let the remote disturb the panel
                self.panel.append(f"대시보드 마이크 버튼 오류 · {exc}")
            if not self.panel.closing:
                widget.after(20, poll)

        widget.after(20, poll)

'''
src = src.replace(call_anchor, call).replace(def_anchor, methods + def_anchor)
open(path, "w", encoding="utf-8").write(src)
EOF
python3 -m py_compile "$TARGET" && rm -rf "$(dirname "$TARGET")/__pycache__/voice_panel."*
echo "installed: $TARGET (backup $BACKUP)"
echo "takes effect the next time the Piper panel starts (/mnt/ssd/voice-gr00t/start.sh)"
