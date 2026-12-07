#!/usr/bin/env bash
# Give the Piper USB-CAN adapter its usual name "can2" again, without unplugging anything.
#
# At boot the adapter can come up first as can0, so the onboard Jetson CAN takes can2 and the
# udev rule (/etc/udev/rules.d/70-piper-can.rules) cannot rename the adapter ("File exists").
# This script: renames an onboard CAN that holds can2 to can9, renames the Piper adapter
# (gs_usb, serial in the udev rule) to can2, and brings it up at 1 Mbit/s.
# It sends no CAN frames; nothing is commanded to the robot.
#
#   sudo /mnt/ssd/sy/scripts/fix_piper_can.sh
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "sudo로 실행하세요: sudo $0"; exit 1; }

drv() { basename "$(readlink -f "/sys/class/net/$1/device/driver" 2>/dev/null)" 2>/dev/null || true; }

# 1) find the Piper adapter (gs_usb)
piper=""
for path in /sys/class/net/can*; do
    [[ -e $path ]] || continue
    name=${path##*/}
    [[ $(drv "$name") == gs_usb ]] && piper=$name
done
[[ -n $piper ]] || { echo "Piper USB-CAN 어댑터(gs_usb)를 찾지 못했습니다. USB 연결을 확인하세요."; exit 1; }
echo "Piper 어댑터: $piper"

if [[ $piper != can2 ]]; then
    # 2) free the name can2 if an onboard CAN (mttcan) holds it
    if [[ -e /sys/class/net/can2 ]]; then
        [[ $(drv can2) == mttcan ]] || { echo "can2를 알 수 없는 장치($(drv can2))가 쓰고 있어 중단합니다."; exit 1; }
        ip link set can2 down
        ip link set can2 name can9
        echo "내장 CAN: can2 → can9"
    fi
    # 3) rename the adapter
    ip link set "$piper" down
    ip link set "$piper" name can2
    echo "Piper 어댑터: $piper → can2"
fi

# 4) bring it up at 1 Mbit/s
ip link set can2 down 2>/dev/null || true
ip link set can2 up type can bitrate 1000000
ip -details link show can2 | grep -E "can2|bitrate|state"

# 5) listen briefly (receive only)
before=$(cat /sys/class/net/can2/statistics/rx_packets)
sleep 1
after=$(cat /sys/class/net/can2/statistics/rx_packets)
if (( after > before )); then
    echo "완료: Piper 신호 수신 중 ($((after - before)) 프레임/초)"
else
    echo "can2는 켜졌지만 Piper 신호가 없습니다. Piper 전원과 CAN 케이블을 확인하세요."
fi
