#!/usr/bin/env bash
# Deploy the archive recorder as a user service. Idempotent.
#
#   bash recorder/deploy.sh                       # on the server, from a clone
#   BRIDGE_SRC=~/yoosee-bridge/app bash deploy.sh # copy .env from the bridge
#
# Needed once per host, before the service can start:
#   loginctl enable-linger "$USER"   # so the unit survives logout
set -euo pipefail

APP_DIR="${APP_DIR:-$HOME/yoosee-recorder/app}"
SRC="${SRC:-$(cd "$(dirname "$0")" && pwd)}"
RUNTIME="${RUNTIME:-$HOME/yoosee-bridge/.rt}"     # portable python + ffmpeg from the bridge box
BRIDGE_SRC="${BRIDGE_SRC:-$HOME/yoosee-bridge/app}"
SERVICE=yoosee-recorder
PORT="${PORT:-47184}"

say() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m!!\033[0m %s\n' "$*" >&2; exit 1; }

[ -f "$SRC/recorder.py" ] || die "run this from the recorder/ directory"
mkdir -p "$(dirname "$APP_DIR")"

say "syncing code to $APP_DIR"
mkdir -p "$APP_DIR"
rsync -a --delete --exclude .venv --exclude .env --exclude __pycache__ "$SRC/" "$APP_DIR/"

# ---- runtime ------------------------------------------------------------
PY="$RUNTIME/python/bin/python3"
FF="$RUNTIME/ffmpeg"
PROBE="$RUNTIME/ffprobe"
[ -x "$PY" ] || PY="$(command -v python3.12 || command -v python3)"
[ -x "$FF" ] || FF="$(command -v ffmpeg)"
[ -x "$PROBE" ] || PROBE="$(command -v ffprobe)"
[ -x "$FF" ] && [ -x "$PROBE" ] || die "ffmpeg/ffprobe not found (set RUNTIME to a dir with them)"

say "python venv"
[ -x "$APP_DIR/.venv/bin/python" ] || "$PY" -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip
"$APP_DIR/.venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"

# ---- config -------------------------------------------------------------
if [ ! -f "$APP_DIR/.env" ]; then
  [ -f "$BRIDGE_SRC/.env" ] || die "no .env here and none to copy from $BRIDGE_SRC/.env"
  say "copying credentials and token from the bridge"
  # only the shared bits; the recorder has its own port and roots
  grep -E '^(YOSEE_EMAIL|YOSEE_PASSWORD|YOSEE_REGION|BRIDGE_TOKEN)=' "$BRIDGE_SRC/.env" > "$APP_DIR/.env"
  cat >> "$APP_DIR/.env" <<ENV
PORT=$PORT
YOSEE_STREAM=1
ARCHIVE_ROOT=$HOME/.local/share/yoosee-recorder/archive
STAGE_ROOT=$HOME/.local/share/yoosee-recorder/stage
CACHE_ROOT=$HOME/.local/share/yoosee-recorder/cache
RETENTION_DAYS=30
MAX_GB=20
MIN_FREE_GB=5
RECORD_FPS=1
RECORD_CRF=55
ENV
fi
chmod 600 "$APP_DIR/.env"

cat > "$APP_DIR/run.sh" <<RUN
#!/bin/bash
set -a
. "$APP_DIR/.env"
set +a
export FFMPEG=$FF FFPROBE=$PROBE
exec "$APP_DIR/.venv/bin/python" "$APP_DIR/recorder.py" >> "$HOME/yoosee-recorder/recorder.log" 2>&1
RUN
chmod +x "$APP_DIR/run.sh"

# ---- WebRTC (MediaMTX) ----------------------------------------------------
# Live over WebRTC: ffmpeg publishes the 640 px rung to MediaMTX on loopback,
# browsers fetch it via WHEP (:47185, signalling) and media on :47186 (UDP,
# with ICE-TCP on the same port for networks that block UDP). Readers need
# user "viewer" with BRIDGE_TOKEN as password; publishing is loopback only.
MTX_DIR="$HOME/yoosee-recorder/mediamtx"
MTX_VERSION="${MTX_VERSION:-v1.22.1}"
PUBLIC_IP="${PUBLIC_IP:-$(curl -4fsS https://api.ipify.org || true)}"
if [ ! -x "$MTX_DIR/mediamtx" ]; then
  say "fetching MediaMTX $MTX_VERSION"
  mkdir -p "$MTX_DIR"
  f="mediamtx_${MTX_VERSION}_linux_amd64.tar.gz"
  curl -fsSL -o "$MTX_DIR/$f" "https://github.com/bluenviron/mediamtx/releases/download/$MTX_VERSION/$f"
  curl -fsSL -o "$MTX_DIR/sums" "https://github.com/bluenviron/mediamtx/releases/download/$MTX_VERSION/checksums.sha256"
  (cd "$MTX_DIR" && grep "[ *]$f\$" sums | sha256sum -c - && tar xzf "$f" mediamtx)
fi
sed -i '/^WEBRTC_RTSP=/d' "$APP_DIR/.env"
grep -q '^WEBRTC_UDP_BASE=' "$APP_DIR/.env" || echo "WEBRTC_UDP_BASE=47190" >> "$APP_DIR/.env"
# one MediaMTX path per camera, fed by the recorder as MPEG-TS on local UDP
MTX_PATHS="$(cd "$APP_DIR" && set -a && . ./.env && set +a && ./.venv/bin/python -c '
import recorder
for d, _ in recorder.CAMERAS:
    print(f"  \"{d}\":\n    source: udp+mpegts://127.0.0.1:{recorder.webrtc_port(d)}")')"
TOKEN_HASH="$(grep '^BRIDGE_TOKEN=' "$APP_DIR/.env" | cut -d= -f2- | tr -d '\n' | sha256sum | cut -d' ' -f1 | xxd -r -p | base64)"
LIVE_MODE="$(grep '^LIVE_MODE=' "$APP_DIR/.env" | cut -d= -f2- || true)"
umask 077
if [ "$LIVE_MODE" = "relay" ]; then
  # relay mode: no live encoding here. MediaMTX holds each camera's own HEVC +
  # AAC and hands it, over RTSPS (TLS) with user "relay", to the on-demand
  # transcoder (Railway service camlive). RELAY_PASS must be in .env.
  RELAY_HASH="$(grep '^RELAY_PASS=' "$APP_DIR/.env" | cut -d= -f2- | tr -d '\n' | sha256sum | cut -d' ' -f1 | xxd -r -p | base64)"
  grep -q '^RELAY_PASS=.' "$APP_DIR/.env" || die "LIVE_MODE=relay needs RELAY_PASS in $APP_DIR/.env"
  if [ ! -s "$MTX_DIR/relay.crt" ]; then
    say "self-signed TLS certificate for RTSPS"
    openssl req -x509 -newkey rsa:2048 -nodes -subj /CN=camrelay -days 3650 \
      -keyout "$MTX_DIR/relay.key" -out "$MTX_DIR/relay.crt" 2>/dev/null
  fi
  cat > "$MTX_DIR/mediamtx.yml" <<MTX
logLevel: info
logDestinations: [file]
logFile: $HOME/yoosee-recorder/mediamtx.log
readTimeout: 30s
authMethod: internal
authInternalUsers:
- user: relay
  pass: sha256:$RELAY_HASH
  permissions: [{action: read}]
api: false
metrics: false
pprof: false
playback: false
rtmp: false
hls: false
srt: false
webrtc: false
moq: false
rtsp: true
rtspTransports: [tcp]
rtspEncryption: "strict"
rtspsAddress: :47188
rtspServerKey: $MTX_DIR/relay.key
rtspServerCert: $MTX_DIR/relay.crt
paths:
$MTX_PATHS
MTX
else
cat > "$MTX_DIR/mediamtx.yml" <<MTX
logLevel: info
logDestinations: [file]
logFile: $HOME/yoosee-recorder/mediamtx.log
readTimeout: 30s
authMethod: internal
authInternalUsers:
- user: viewer
  pass: sha256:$TOKEN_HASH
  permissions: [{action: read}]
api: false
metrics: false
pprof: false
playback: false
rtmp: false
hls: false
srt: false
rtsp: false
webrtc: true
webrtcAddress: :47185
webrtcLocalUDPAddress: :47186
webrtcLocalTCPAddress: :47186
webrtcIPsFromInterfaces: false
webrtcAdditionalHosts: [$PUBLIC_IP]
paths:
$MTX_PATHS
MTX
fi
umask 022
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/yoosee-mediamtx.service" <<UNIT
[Unit]
Description=MediaMTX (WebRTC for the recorder's live view)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$MTX_DIR
ExecStart=$MTX_DIR/mediamtx $MTX_DIR/mediamtx.yml
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable yoosee-mediamtx
systemctl --user restart yoosee-mediamtx

# ---- unit ---------------------------------------------------------------
say "installing user unit"
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/$SERVICE.service" <<UNIT
[Unit]
Description=Yoosee 30-day archive recorder
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/run.sh
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable $SERVICE
systemctl --user restart $SERVICE
# MediaMTX's MPEG-TS sources lock their track list to the first PMT they see.
# Restart it once the recorder is back so it picks up the new stream (on a
# transcode->relay switch it otherwise keeps H264/Opus and drops HEVC/AAC).
sleep 5
systemctl --user restart yoosee-mediamtx

say "waiting for health"
for _ in $(seq 1 40); do
  curl -fsS "http://127.0.0.1:$PORT/ping" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS "http://127.0.0.1:$PORT/ping" >/dev/null 2>&1 || die "did not come up; journalctl --user -u $SERVICE -n 40"

echo
echo "  token  : in $APP_DIR/.env (BRIDGE_TOKEN)"
echo "  logs   : journalctl --user -fu $SERVICE; tail -f $HOME/yoosee-recorder/recorder.log"
echo "  open   : http://127.0.0.1:$PORT/archive?t=<token>"
