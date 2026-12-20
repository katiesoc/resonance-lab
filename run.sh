#!/usr/bin/env bash
# Launch Resonance Lab (desktop app).
cd "$(dirname "$0")" || exit 1
exec python3 resonance_lab.py "$@"
