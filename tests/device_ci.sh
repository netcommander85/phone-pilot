#!/usr/bin/env bash
# Runs inside the emulator job: the same checks a user runs, then the device test suite.
set -euxo pipefail
export ARTIFACT_DIR="$PWD/device-artifacts"
mkdir -p "$ARTIFACT_DIR"
adb wait-for-device
until [ "$(adb shell getprop sys.boot_completed | tr -d '\r')" = "1" ]; do sleep 2; done
adb shell input keyevent KEYCODE_WAKEUP
adb shell wm dismiss-keyguard || true
sleep 5
phone-pilot doctor
phone-pilot screenshot "$ARTIFACT_DIR/doctor.jpg" --elements
PHONE_PILOT_DEVICE_TESTS=1 python -m pytest -v tests/test_device.py
