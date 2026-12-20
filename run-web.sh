#!/usr/bin/env bash
# Launch the Resonance Lab web interface (pick a file in your browser).
cd "$(dirname "$0")" || exit 1
exec python3 resonance_lab.py web "$@"
