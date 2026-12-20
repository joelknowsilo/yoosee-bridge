#!/usr/bin/env bash
# Server-side bootstrap, run by the one-line deploy. Idempotent: re-running
# updates code and restarts the service.
set -euo pipefail

APP_DIR="${APP_DIR:-$HOME/yoosee-bridge}"
SERVICE=yoosee-bridge
PORT="${PORT:-8080}"

say() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m!!\033[0m %s\n' "$*" >&2; exit 1; }

say "checking prerequisites"
command -v python3 >/dev/null || die "python3 missing"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || die "python3 >= 3.10 required"
if ! command -v ffmpeg >/dev/null; then
  say "ffmpeg missing, installing"
  if sudo -n true 2>/dev/null; then
    sudo -n apt-get update -qq && sudo -n apt-get install -y -qq ffmpeg
  else
    die "ffmpeg missing and passwordless sudo unavailable; install it, then re-run"
  fi
fi

say "installing into $APP_DIR"
cd "$APP_DIR"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
fi
.venv/bin/pip install --quiet --upgrade pip
.venv/bin/pip install --quiet -r requirements.txt

if [ ! -f .env ]; then
  say "writing .env"
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
  cat > .env <<ENV
YOSEE_EMAIL=${YOSEE_EMAIL:?YOSEE_EMAIL not passed}
YOSEE_PASSWORD=${YOSEE_PASSWORD:?YOSEE_PASSWORD not passed}
YOSEE_REGION=${YOSEE_REGION:-DE}
YOSEE_STREAM=${YOSEE_STREAM:-1}
IDLE_S=${IDLE_S:-25}
PORT=${PORT}
BRIDGE_TOKEN=${TOKEN}
ENV
  chmod 600 .env
  say "bridge token: $TOKEN  (also in $APP_DIR/.env)"
else
  say "keeping existing .env (delete it to regenerate the token)"
fi

RUN="$(cat <<UNIT
[Unit]
Description=Yoosee camera bridge
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$APP_DIR
EnvironmentFile=$APP_DIR/.env
ExecStart=$APP_DIR/.venv/bin/python $APP_DIR/bridge.py
Restart=always
RestartSec=3
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=/tmp /var/lib/yoosee-bridge
StateDirectory=yoosee-bridge
Environment=HLS_ROOT=/var/lib/yoosee-bridge/hls
Environment=SNAP_ROOT=/var/lib/yoosee-bridge/snap

[Install]
WantedBy=multi-user.target
UNIT
)"

if sudo -n true 2>/dev/null; then
  say "installing system service (passwordless sudo available)"
  printf '%s\n' "$RUN" | sudo -n tee /etc/systemd/system/$SERVICE.service >/dev/null
  sudo -n systemctl daemon-reload
  sudo -n systemctl enable --now $SERVICE
else
  say "installing user service (no passwordless sudo)"
  mkdir -p "$HOME/.config/systemd/user"
  printf '%s\n' "$RUN" | sed "s/^ProtectHome=.*/ProtectHome=no/; /StateDirectory=/d" \
      > "$HOME/.config/systemd/user/$SERVICE.service"
  systemctl --user daemon-reload
  systemctl --user enable --now $SERVICE
  command -v loginctl >/dev/null && sudo -n loginctl enable-linger "$USER" 2>/dev/null || true
fi

say "waiting for health"
for _ in $(seq 1 40); do
  if curl -fsS "http://127.0.0.1:$PORT/ping" >/dev/null 2>&1; then
    say "up"
    break
  fi
  sleep 1
done
curl -fsS "http://127.0.0.1:$PORT/ping" >/dev/null 2>&1 || die "service did not come up; journalctl -u $SERVICE -n 50"

say "done"
echo
echo "  service : $SERVICE"
echo "  env     : $APP_DIR/.env"
echo "  token   : $(grep '^BRIDGE_TOKEN=' "$APP_DIR/.env" | cut -d= -f2-)"
echo "  logs    : journalctl -fu $SERVICE"
echo
echo "Camera list: http://127.0.0.1:$PORT/?t=<token>  (bind a proxy to expose it)"
