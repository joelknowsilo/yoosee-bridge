# HANDOVER — Yoosee camera bridge, live + 30-day archive

Everything you need to take this over. Read it all before touching anything.

Last updated 2026-12-21 after the takeover. Section 3 has the current state.

---

## 1. Access

**Repo (the only source of truth):** `/home/tuxx/.t3/projects/venice-ai/bridge`
It is a git repo (remote `git@github.com:joelknowsilo/yoosee-bridge.git`,
branch `master`) and it is registered as a *submodule* of the parent repo
`/home/tuxx/.t3/projects/venice-ai`. Commit inside `bridge/`, then bump the
submodule in the parent. Do not flatten the submodule.

**Server:** `ssh -i ~/.ssh/id_rsa_bridge tuxx@ns330926.ip-37-187-120.eu`
No sudo, no password. OpenSSH 7.2, so the RSA key is required — an ed25519 key
is rejected. `scp` with the same key works.

The server runs two user units. `systemctl --user` works; `loginctl
enable-linger` could NOT be applied (no sudo), so a reboot needs a manual
`systemctl --user start`. `sudo -n` fails on every command.

| unit | port | what |
|---|---|---|
| `yoosee-recorder` | 47184 | recording + live + archive. **Current.** |
| `yoosee-bridge` | 47183 | the old live-only service. **Retired 2026-12-21**: unit disabled, code deleted from the repo. |

Paths on the server:

- `~/yoosee-recorder/app` — recorder deployment (own venv, `.env` chmod 600,
  `recorder.log`)
- `~/.local/share/yoosee-recorder/{archive,stage,live,cache}` — archive tree,
  in-progress segments, live HLS, transcode cache
- `~/yoosee-bridge/app` — old bridge deployment (unused); `~/yoosee-bridge/.rt/` has a
  static **ffmpeg 7.0.2**, **ffprobe** and **python 3.12** used by the recorder — keep it
  (the system ffmpeg is 2.8 and too old — do not use it)

**Credentials** (vendor account, `BRIDGE_TOKEN`) live only in the recorder's
`.env` on the server. Never commit them or paste them into docs: this repo is
**public**. Cameras: `6030238808` (Terrace), `6483658715` (Reception), both
IoTVideo-generation.

---

## 2. What this is

The cameras speak a proprietary UDP P2P protocol that browsers cannot. A
server-side service holds that session, decodes, and re-serves the picture.

Originally that was `bridge.py`, live-only and lazy. It was replaced by the
**recorder**, which runs 24/7, keeps a 30-day rolling archive and cuts the live
stream from the same decode — one session, one decode. `bridge.py` and its copy
of `yoosee_cloud/` were deleted on 2026-12-21; `recorder/yoosee_cloud/` is the
only copy of the vendored protocol code (MIT, from ha-yoosee).

---

## 3. State (2026-12-21, live moved to Railway `camlive`)

How it works now:

- **One long-lived ffmpeg per camera** (`Pipeline`), fed across camera
  reconnects. While a camera is silent, its last keyframe is replayed once a
  second and silent AAC is fed, so archive and live run on (frozen picture,
  no hole). `/ping` shows `picture_age_s` and `ffmpeg` health. A watchdog
  restarts an ffmpeg that writes nothing for `STALL_S` (60 s).
- **Wall-clock stamps** inside ffmpeg (`setpts=(RTCTIME-t0)/...`). The raw
  HEVC pipe has no timestamps; the old `-r 15` counted frames, so a 7 fps
  camera ran at half speed (live fell behind, "1-minute" files held ~25 s).
- **Archive naming:** ffmpeg writes `p<t0>-NNNNNN.ts` plus `p<t0>.csv`
  (segment list); the mover names each piece `end - length` (exact, whatever
  ffmpeg's lag). Pieces are 60 s from the pipeline's first picture, not
  clock-aligned. No x264 look-ahead (at 1 fps it delayed files 20-40 s).
- **Composite** is built per wall-clock minute by decoding each camera's
  covering pieces and trimming the exact window (never `-ss`: a piece has a
  single keyframe), then a copy pass to interleave. Runs at nice 19.
- **Live (since 2026-12-21, `LIVE_MODE=relay` in `.env`):** the recorder no
  longer encodes live. Per camera a separate copy-only ffmpeg (the relay
  process, restarted on its own if it dies) sends the camera's own HEVC + AAC
  as MPEG-TS over local UDP (47190, 47191) to MediaMTX (`~/yoosee-recorder/mediamtx`,
  unit `yoosee-mediamtx`), which serves it over RTSPS (TLS, self-signed) on
  public :47188, user `relay` / `RELAY_PASS` (in `.env`). The old WHEP on
  :47185/:47186 and the recorder's live HLS are off in this mode.
  The browser-facing transcode runs **on demand** in the Railway service
  `camlive` (Singapore, code in the website repo `camlive/`): when someone
  watches, it pulls RTSPS from here and publishes H.264 (1 s GOP) + Opus + AAC,
  WHEP on :8889 (ICE-TCP only, via a Railway TCP proxy) and HLS on :8888;
  it stops ~3 min after the last viewer. The website (`cams.py`, env
  `CAM_LIVE_URL`, `CAM_LIVE_ICE`, `LIVE_PASS`) relays WHEP and HLS.
  `LIVE_MODE=transcode` (re-run `deploy.sh`) brings back the old local live
  encode + WHEP on :47185 as the fallback; unset `CAM_LIVE_URL` on the website
  with it.
  MediaMTX's MPEG-TS sources lock their tracks to the first stream they see,
  so `deploy.sh` restarts MediaMTX after the recorder.
- The ffmpeg watchdog is progress-based (restarts an ffmpeg whose
  `-progress` output stops advancing).
- **CPU:** RC5 decrypt vectorised with numpy (pinned <2.3: newer wheels need
  glibc 2.28, the box has 2.23); 400 px rung at 10 fps with fast_bilinear;
  minimal input probing (`-analyzeduration 0` still means 5 s for raw
  HEVC, hence `-probesize 512k`).

Verified: per-camera archive back to back (0 s gaps) with audio; live 640 +
400 with audio; WebRTC connects through the website, first picture ~1-1.7 s;
retention and quota guard (on a throwaway tree).

Tuning on this box (in `.env`): `LIVE_LADDER=640` (the 400 px rung made the
busier camera fall behind, so one of the two live views always stalled).
Audio is boosted `AUDIO_GAIN_DB=18` with a limiter (the camera microphones
average about -57 dB).

Open:

- **CPU is still the limit** (Atom N2800 + another user's torrent client):
  Reception still drops frames in bursts at times. A faster box (a 4-core
  VPS in Singapore is ~30 ms from the Bangkok relay the cameras use) removes it.
- Terrace drops out now and then (camera/relay side); reconnects in ~10 s,
  now without a hole.
- Reboot persistence needs `loginctl enable-linger` (sudo).
- The camera token leaked in this public repo's history and must be rotated.

## 4. The one hard constraint: a single session

The vendor account permits **exactly one** P2P session. Whoever signs in last
wins and the other is kicked with `IoTVideo session was taken over by another
sign-in`. Distinct client ids (`CLIENT_TAG`) do **not** avoid this — that was
measured.

Therefore:

- The recorder owns the session. Nothing else may sign in to the account.
- `recorder/cloud.py` still has the old "yield to the bridge" logic, now off
  by default (`BRIDGE_PING` unset).
- Never start two recorders, and never point a second process at the account
  while recording is up.
- Do not restart the recorder casually while someone is watching; expect a few
  seconds of gap.

---

## 5. Requirements

Live:

- Must survive bad client internet. That is why there is an ABR ladder — a weak
  client steps down instead of stalling. Keep `capLevelToPlayerSize` and
  `startLevel: -1` in players.
- Must stay at the live edge. The encoder timestamps by *arrival*
  (`-use_wallclock_as_timestamps`) so a gap is a real hole, not slow motion; a
  the recorder's `PipeWriter` drops to the next keyframe when ffmpeg falls
  behind by more than `BACKLOG_MAX`.
- Audio must be present and in sync. Echo cancellation and two-way audio are
  **not** required.
- ~4 s latency is accepted. WebRTC was raised by the user as a possible
  improvement *for live* — if you attempt it, keep HLS working as the fallback
  and do not break the archive. Do not add a dependency that cannot be built on
  this box.

Archive:

- 30-day rolling window, gaps are acceptable around restarts.
- Deletion must be by whole hour directories; never delete a file a reader has
  open mid-serve if avoidable.
- Retention must never be able to fill the disk: `MAX_GB=20`, `MIN_FREE_GB=5`,
  measured growth is ~290 MB/day (~8 GB per 30 days).
- Disk is nearly full: `/home` is 1.8 T with only ~29 G free. Do not add large
  caches.

Privacy/security: token required on everything except `/ping`; keep it out of
third-party pages by proxying.

---

## 6. Interfaces (do not change without updating `VIEWER_SPEC.md`)

Live: `GET /cam/{id}/index.m3u8`, `/cam/{id}/{rung}/index.m3u8`,
`/cam/{id}/{rung}/{n}.ts`.

Archive: `GET /archive`, `/archive/api/{days,hours,hour,at}`, `/media/{cam}/{Y}/{M}/{D}/{H}/{name}`,
`GET /ping`.

`/archive/api/at?cam=&day=&time=` (or `at=<epoch>`) resolves a moment to the
segment covering it plus an `offset`. 404 means "nothing recorded", not an
error. `combined` is a valid `cam` for archive endpoints.

`VIEWER_SPEC.md` is the contract another agent builds the viewer against. If
you change a shape, change the spec in the same commit.

---

## 7. Verification

There is no test suite. Verify by hand, on the server, with the token:

- `curl -s http://127.0.0.1:47184/ping` — `paused:false`, both cams `running`,
  `kicks` not climbing.
- `ls -l ~/.local/share/yoosee-recorder/stage/*/` — segments non-zero and
  growing; `ffprobe` shows a `video` **and** an `audio` stream.
- Live: fetch the master, then a segment named by the rendition playlist
  (names rotate, so read both in the same breath), expect `200` and audio.
- `ffprobe` every rung: 640 and 400 wide, both with audio.
- Archive: `api/at` returns a segment, `/media` returns `200` and `206` on a
  range request.
- Retention/quota: do NOT lower `RETENTION_DAYS` on the live service (it deletes
  real footage). Import `recorder.py` with `ARCHIVE_ROOT` etc. pointing at a
  temp tree and call `prune_once()` / run `quota_loop()` with a tiny `MAX_GB`.
- Always finish by confirming both services and the archive are still healthy —
  a lot of this breaks silently.

---

## 8. Traps that have already bitten

- `-fps_mode:v:0` is not a valid option form; use a single global `-fps_mode`.
- `-var_stream_map "v:0,a:0 v:1,a:0"` fails ("same elementary stream in two
  variants") — each variant needs its own audio map (`a:0`, `a:1`).
- With multiple outputs every output needs its own `-map`.
- `STAGE`/`LIVE_ROOT` are absolute; the per-camera directory must be in the
  ffmpeg output path or both cameras write into `live/0` and `live/1` and
  overwrite each other.
- Composite segments are named `YYYYmmddHHMMSS.ts`, per-camera ones
  `YYYYmmdd-HHMMSS.ts`. `parse_segment_name` accepts both — keep that.
- `rec.names` is keyed by **int**; query strings are strings, so compare with
  `{str(d) for d in rec.names}`.
- systemd 229: no `%h`; `EnvironmentFile` is not inherited, hence `run.sh` with
  `set -a; . .env`. `run.sh` must also export `FFMPEG`/`FFPROBE` to the
  bundled 7.0.2 binaries.
- Use raw non-blocking pipe fds for media when audio is on; asyncio's stream
  writer stalls one track behind the other. A non-blocking `os.write` can be
  partial: never ignore its return value (that corrupted the stream before).
- `ffprobe`/`ffmpeg` from `/usr/bin` are 2.8 — always the `.rt` ones.
- The server's python3 is 3.5: use the venv / `.rt` python for anything modern.
- `deploy.sh` rsyncs with `--delete` into `~/yoosee-recorder/app` and restarts
  the unit; `.env` and `.venv` are kept.
- This repo is public. No tokens, passwords or account e-mails in it.

---

## 9. Definition of done

1. Per-camera archive segments are non-zero, contain video **and** audio, play
   back through `/media`, and the composite still works.
2. `api/at` + `api/hour` + `/media` round-trip cleanly for a timestamp from an
   hour ago; 404 only for genuinely empty moments.
3. Pruning and the quota guard demonstrably fire, then are restored.
4. Recorder survives `systemctl --user restart` and keeps recording.
5. Live ladder serves both rungs with audio and steps down under throttling.
6. `yoosee-bridge` is disabled and, if the viewer has moved, deleted.
7. `VIEWER_SPEC.md` matches reality; repo committed and pushed.
