# HANDOVER — Yoosee camera bridge, live + 30-day archive

Everything you need to take this over. Read it all before touching anything.

You are continuing work that is partly live, partly broken. There is one known
bug (below) that is the first thing to fix.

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
| `yoosee-bridge` | 47183 | the old live-only service. Currently stopped and must stay stopped (see §4). |

Paths on the server:

- `~/yoosee-recorder/app` — recorder deployment (own venv, `.env` chmod 600,
  `recorder.log`)
- `~/.local/share/yoosee-recorder/{archive,stage,live,cache}` — archive tree,
  in-progress segments, live HLS, transcode cache
- `~/yoosee-bridge/app` — old bridge deployment; `~/yoosee-bridge/.rt/` has a
  static **ffmpeg 7.0.2**, **ffprobe** and **python 3.12** used by both services
  (the system ffmpeg is 2.8 and too old — do not use it)

**Credentials** live only in the two `.env` files on the server. Do not commit
them. Account: `<account e-mail>`. Cameras: `6030238808` (Terrace),
`6483658715` (Reception), both IoTVideo-generation. Token for every HTTP
request: `<token>`.

---

## 2. What this is

The cameras speak a proprietary UDP P2P protocol that browsers cannot. A
server-side service holds that session, decodes, and re-serves the picture.

Originally that was `bridge.py`, live-only and lazy (start on request, stop
when idle). It now sits behind a **recorder** which runs 24/7, keeps a 30-day
rolling archive and also cuts the live stream from the same encode — one
session, one decode. `bridge.py` is legacy and should eventually be deleted.

`yoosee_cloud/` is vendored protocol code (MIT, from ha-yoosee) — Gwell/IoTVideo
framing, RC5, KCP, MTP, login, cloud device list. Each service has its own copy
(`recorder/yoosee_cloud/` is the one in use). Keep both copies in step if you
change one, or better: delete the bridge's copy with the bridge.

---

## 3. State — what works, what does not

Verified working:

- Cloud login, session, device list, both cameras streaming.
- Recorder: 24/7 capture of both cameras, 1 fps, H.264, 60 s segments into a
  dated tree, plus a `combined` side-by-side composite at 1280x720.
- Retention (whole hours past 30 days) and a disk-quota guard that pauses
  capture and prunes rather than filling the disk.
- Live HLS ladder, 2 rungs (640 px / 800k, 400 px / 350k), **with audio**.
- Archive HTTP API and media, MP4 with byte ranges, time lookup.
- Auth (`?t=`, `Bearer`, `bt` cookie), and `VIEWER_SPEC.md` is written for the
  viewer agent.

**The bug to fix first:**

Per-camera archive output writes **0-byte segments** and says nothing but HEVC
decoder noise. Live output and the `combined` composite are fine. Cause: with
several outputs, each output needs its own `-map`; the archive branch has
`-map [va]` and `-map 1:a` now, but ffmpeg still terminates that output
(`Nothing was written into output file...`). The working shape was reproduced
by hand on the server in `~/stalltest/C` — copy that invocation exactly. It is
in `recorder/recorder.py::Recorder._ffmpeg_args`; compare it against the
hand-test and find the difference (suspects: `-an`/`-c:a` scoping across
outputs, `-fps_mode`/`-r` placement, `-force_key_frames` with two outputs).
Per-camera archive audio **is** now mapped; the same fix that made `combined`
work has to be applied to the per-camera branch.

Also outstanding:

- Audio was just added and is only proven on the *live* side. Confirm it lands
  in archived per-camera and `combined` files once the above is fixed. Audio is
  AAC 16 kHz mono as delivered by the camera, copied to 32k mono — do not
  re-encode needlessly, and never transcode the source.
- `recorder/static/archive.html` still links live to the old bridge on 47183.
- The bridge should be retired (`systemctl --user disable --now yoosee-bridge`)
  once the viewer uses the recorder; then delete `bridge.py` and its unit.
- Reboot persistence needs `loginctl enable-linger` (needs sudo).

---

## 4. The one hard constraint: a single session

The vendor account permits **exactly one** P2P session. Whoever signs in last
wins and the other is kicked with `IoTVideo session was taken over by another
sign-in`. Distinct client ids (`CLIENT_TAG`) do **not** avoid this — that was
measured.

Therefore:

- The recorder owns the session. Do not run the bridge alongside it.
- `recorder/cloud.py` contains "yield" logic: before signing in it polls the
  bridge's `/ping` and waits while a live view is up. With the bridge retired
  this is vestigial but harmless — tidy it when you delete the bridge.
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
  pacer in the bridge sheds whole GOPs when >3 s behind. The recorder should
  get the same treatment if it does not already keep up.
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
- Retention/quota: `RETENTION_DAYS`/`MAX_GB` can be lowered temporarily to
  prove pruning, then restored.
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
  writer stalls one track behind the other.
- `ffprobe`/`ffmpeg` from `/usr/bin` are 2.8 — always the `.rt` ones.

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
