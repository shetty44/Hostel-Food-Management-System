#!/usr/bin/env bash
# Start the mess app on Linux / macOS / Raspberry Pi.
cd "$(dirname "$0")"
[ -d venv ] || { python3 -m venv venv && . venv/bin/activate && pip install -r requirements.txt; }
. venv/bin/activate
exec python app.py
