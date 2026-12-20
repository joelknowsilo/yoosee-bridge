#!/usr/bin/env bash
# Server-side bootstrap. Idempotent: re-running pulls the latest code and
# restarts the service.
set -euo pipefail

APP_DIR="${APP_DIR:-$HOME/yoosee-bridge}"
REPO="${REPO:-https://github.com/joelknowsilo/yoosee-bridge.git}"
SERVICE=yoosee-bridge
PORT="${PORT:-8080}"

say() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m!!\033[0m %s\n' "$*" >&2; exit 1; }

if [ -z "${YOSEE_EMAIL:-}" ] && [ -t 0 ]; then read -rp "Yoosee e-mail: " YOSEE_EMAIL; fi
if [ -z "${YOSEE_PASSWORD:-}" ] && [ -t 0 ]; then read -rsp "Yoosee password: " YOSEE_PASSWORD; echo; fi
[ -n "$YOSEE_EMAIL" ] || die "YOSEE_EMAIL not set (and no terminal to prompt)"
[ -n "$YOSEE_PASSWORD" ] || die "YOSEE_PASSWORD not set (and no terminal to prompt)"

say "checking prerequisites"
command -v git >/dev/null || die "git missing"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null || die "python3 >= 3.10 required"

# ---- ffmpeg -------------------------------------------------------------
if command -v ffmpeg >/dev/null; then
  :
elif sudo -n true 2>/dev/null; then
  say "installing ffmpeg via apt"
  sudo -n apt-get update -qq && sudo -n apt-get install -y -qq ffmpeg
else
  say "no passwordless sudo; fetching a static ffmpeg build"
  mkdir -p "$HOME/.local/bin"
  tmp="$(mktemp -d)"
  curl -fsSL https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz \
    | tar -xJ -C "$tmp" --strip-components=1
  install -m755 "$tmp/ffmpeg" "$HOME/.local/bin/ffmpeg"
  rm -rf "$tmp"
  export PATH="$HOME/.local/bin:$PATH"
fi
command -v ffmpeg >/dev/null || die "ffmpeg unavailable"

# ---- code ---------------------------------------------------------------
say "updating $APP_DIR"
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" fetch -q origin
  git -C "$APP_DIR" reset -q --hard origin/master
else
  mkdir -p "$APP_DIR"
  git clone -q "$REPO" "$APP_DIR"
fi
cd "$APP_DIR"
[ -f bridge.py ] || die "clone looks wrong, bridge.py missing"

say "installing python deps"
if [ ! -x .venv/bin/python ]; then python3 -m venv .venv; fi
.venv/bin/pip install --quiet --upgrade pip
.venv/bin/pip install --quiet -r requirements.txt

# ---- config -------------------------------------------------------------
if [ ! -f .env ]; then
  say "writing .env"
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
  cat > .env <<ENV
YOSEE_EMAIL=$YOSEE_EMAIL
YOSEE_PASSWORD=$YOSEE_PASSWORD
YOSEE_REGION=${YOSEE_REGION:-DE}
YOSEE_STREAM=${YOSEE_STREAM:-1}
IDLE_S=${IDLE_S:-25}
PORT=$PORT
BRIDGE_TOKEN=$TOKEN
ENV
  chmod 600 .env
else
  say "keeping existing .env (delete $APP_DIR/.env to reset credentials/token)"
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
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=HLS_ROOT=/var/lib/yoosee-bridge/hls
Environment=SNAP_ROOT=/var/lib/yoosee-bridge/snap
ExecStart=$APP_DIR/.venv/bin/python $APP_DIR/bridge.py
Restart=always
RestartSec=3
NoNewPrivileges=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
UNIT
)"

if sudo -n true 2>/dev/null; then
  say "installing system service"
  printf '%s\n' "$RUN" | sudo -n tee /etc/systemd/system/$SERVICE.service >/dev/null
  sudo -n systemctl daemon-reload
  sudo -n systemctl enable --now $SERVICE
  JOURNAL="journalctl -fu $SERVICE"
else
  say "installing user service"
  mkdir -p "$HOME/.config/systemd/user"
  printf '%s\n' "$RUN" | sed "s#/var/lib/yoosee-bridge#$HOME/.local/share/yoosee-bridge#g; /^WantedBy=/d" \
      > "$HOME/.config/systemd/user/$SERVICE.service"
  systemctl --user daemon-reload
  systemctl --user enable --now $SERVICE
  command -v loginctl >/dev/null && loginctl enable-linger "$USER" 2>/dev/null || true
  JOURNAL="journalctl --user -fu $SERVICE"
fi

say "waiting for health"
for _ in $(seq 1 40); do
  curl -fsS "http://127.0.0.1:$PORT/ping" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS "http://127.0.0.1:$PORT/ping" >/dev/null 2>&1 || die "did not come up; $JOURNAL"
say "up"

echo
echo "  token : $(grep '^BRIDGE_TOKEN=' .env | cut -d= -f2-)"
echo "  logs  : $JOURNAL"
echo "  open  : http://127.0.0.1:$PORT/?t=<token>"
