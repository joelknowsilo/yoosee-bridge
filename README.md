# yoosee-bridge

Records two Yoosee / Gwell (IoTVideo) cameras around the clock and serves them
to browsers: live HLS with audio, plus a 30-day rolling archive.

The cameras speak a proprietary UDP P2P protocol that browsers cannot, and the
vendor account allows exactly **one** P2P session. `recorder/recorder.py` holds
that session, decodes once per camera, and cuts the live ladder and the archive
from the same decode.

- Code: `recorder/` (protocol code vendored in `recorder/yoosee_cloud/`, MIT, from
  [bukta-attila/ha-yoosee](https://github.com/bukta-attila/ha-yoosee)).
- Deploy on the server: `bash recorder/deploy.sh` (user unit `yoosee-recorder`, port 47184).
- Interface for viewers: [VIEWER_SPEC.md](VIEWER_SPEC.md).
- Tilt/pan (PTZ) for the website agent: [PTZ_HANDOVER.md](PTZ_HANDOVER.md) (PTZ is not working, see below).
- Light / siren / night vision, and the thing-model protocol: [CONTROLS_HANDOVER.md](CONTROLS_HANDOVER.md).
- Operations notes and history: [HANDOVER.md](HANDOVER.md).

The token is required on everything except `/ping`. It lives only in the
server's `.env` (`BRIDGE_TOKEN`) and must never be committed.

The old live-only `bridge.py` (port 47183) was retired on 2026-12-21: running it
next to the recorder steals the single session.
