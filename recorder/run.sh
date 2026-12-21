#!/bin/bash
# systemd ExecStart target. .env is not inherited, so source it here.
set -a
. "$(dirname "$0")/.env"
set +a
exec "$(dirname "$0")/.venv/bin/python" "$(dirname "$0")/recorder.py" >> "$HOME/yoosee-recorder/recorder.log" 2>&1
