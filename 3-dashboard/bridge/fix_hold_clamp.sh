#!/usr/bin/env bash
# Fix: 작업 완료(Enter) after which the arm neither returns home nor finishes the trial.
#
# Cause (trial-f6bea1e4…, 2026-12-01 21:21:21): at 작업 완료 the control loop ends, then
# execute_trial() calls suite.hold_position_now(), which re-sends the *measured* joint angles.
# Joint 5 was resting on its limit and read 70.006 deg (normalized 100.017) on a 70 deg joint;
# strict control rejected that as an out-of-range command, the exception skipped finish_trial()
# (no return home, no trial.json) and the trial ended with an error. The same function is the
# hold stop used by 시험 정지 Esc, which would also fail ("HOLD STOP FAILED") at a limit.
#
# Change: clamp the measured angles into the joint limits before sending (difference ~0.01 deg).
# File:   /mnt/ssd/piper-vla/scripts/inference/gr00t_n17_piper_task_suite.py  (backup *.orig-armstrong)
# Effect: from the next 카메라·로봇 연결 (station) start. Undo: cp the backup back.
set -euo pipefail
F=${HOLD_FILE:-/mnt/ssd/piper-vla/scripts/inference/gr00t_n17_piper_task_suite.py}
if grep -q "Clamp into the joint limits" "$F"; then echo "already applied"; exit 0; fi
[[ -e $F.orig-armstrong ]] || cp -p -- "$F" "$F.orig-armstrong"
python3 - "$F" <<'EOF'
import sys
p = sys.argv[1]; s = open(p, encoding="utf-8").read()
a = '''    status = iface.get_status_deg()
    joints = [float(status[f"joint_{index}.pos"]) for index in range(1, 7)]
    if execute:
        iface.set_joint_positions_deg(joints, None)
    return {"joints_deg": joints, "sent": execute}'''
if s.count(a) != 1:
    sys.exit("hold_position_now() not found as expected; nothing changed")
b = '''    status = iface.get_status_deg()
    joints = [float(status[f"joint_{index}.pos"]) for index in range(1, 7)]
    # Feedback at a joint limit can read a hair past it (e.g. 70.006 deg on a 70 deg joint). Strict
    # control rejects that as an out-of-range command, which aborted trials after 작업 완료 before
    # their return home (2026-12-01) and would make a hold stop fail. Clamp into the joint limits.
    lo, hi = getattr(iface, "min_pos", None), getattr(iface, "max_pos", None)
    if lo is not None and hi is not None and len(lo) >= 6 and len(hi) >= 6:
        joints = [min(max(value, float(lo[i])), float(hi[i])) for i, value in enumerate(joints)]
    if execute:
        iface.set_joint_positions_deg(joints, None)
    return {"joints_deg": joints, "sent": execute}'''
open(p, "w", encoding="utf-8").write(s.replace(a, b))
EOF
rm -f /mnt/ssd/piper-vla/scripts/inference/__pycache__/gr00t_n17_piper_task_suite.*
diff "$F.orig-armstrong" "$F" || true
echo "applied. 패널에서 카메라·로봇 연결을 끄고 다시 켜면(또는 패널 재시작) 적용됩니다."
