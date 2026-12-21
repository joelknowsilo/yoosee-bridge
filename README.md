# yoosee-bridge

Turns a Yoosee / Gwell camera into HLS that a browser can play.

The camera speaks a proprietary UDP P2P protocol; browsers can't. This service
holds that session and re-serves the video as low-latency HLS. Nothing is
transcoded until someone opens a camera, and pipelines are torn down again
after `IDLE_S` seconds of silence.

Protocol work (gute framing, RC5, KCP, MTP, IoTVideo) is vendored under
`yoosee_cloud/` from [bukta-attila/ha-yoosee](https://github.com/bukta-attila/ha-yoosee) (MIT).

## Run

    YOSEE_EMAIL=… YOSEE_PASSWORD=… python bridge.py

Then open `http://localhost:8080/?t=$BRIDGE_TOKEN`.

| var | default | |
|---|---|---|
| `YOSEE_REGION` | `DE` | account region |
| `YOSEE_STREAM` | `1` | `1` sub, `2` main |
| `IDLE_S` | `25` | teardown delay |
| `LIVE_LAG_S` | `3` | behind live before frames are dropped to re-sync; `0` off |
| `LIVE_FPS` | `15` | output frame rate |
| `BRIDGE_TOKEN` | — | required on every request when set |
| `MAX_STREAMS` | `4` | concurrent pipelines |

`GET /ping` is unauthenticated.

## Deploy

    bash deploy.sh

Installs a venv, ffmpeg, a systemd unit, and a `.env` with a generated token.
Idempotent.

## Notes

Unofficial; it rides the vendor cloud and can break if app tokens are revoked.
HTTPS is required in front of it for remote use — set `BRIDGE_TOKEN` and proxy.
