#!/bin/sh
set -e

echo "[ckk] Generating go2rtc config from add-on options..."
python3 /generate_config.py

echo "[ckk] Starting playback service..."
python3 /playback.py &

echo "[ckk] Starting go2rtc..."
exec go2rtc -config /data/go2rtc.yaml
