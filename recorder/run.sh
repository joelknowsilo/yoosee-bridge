#!/bin/bash
# systemd ExecStart target (deploy.sh writes the deployed copy). systemd 229 does
# not pass EnvironmentFile on here, so source .env; the system ffmpeg is 2.8 and
# too old, so point at the bundled 7.x runtime.
cd "$(dirname "$0")"
set -a
. ./.env
set +a
RUNTIME="${RUNTIME:-$HOME/yoosee-bridge/.rt}"
export FFMPEG="${FFMPEG:-$RUNTIME/ffmpeg}" FFPROBE="${FFPROBE:-$RUNTIME/ffprobe}"
exec ./.venv/bin/python ./recorder.py >> "$HOME/yoosee-recorder/recorder.log" 2>&1
