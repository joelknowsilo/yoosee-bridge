# Viewer spec — live and archive

For the agent building the browser viewer. Read whole before coding.

Service base URL: `http://37.187.120.115:47184` (note the port — this is the
recorder; the old live bridge on 47183 is retired).

Token: ask the owner (it is `BRIDGE_TOKEN` in the recorder's `.env`; never commit it). Send it as `?t=<token>` or
`Authorization: Bearer <token>`. Any request with a valid `?t=` also sets a
`bt` cookie (24 h, httpOnly) that authorises the rest of the page's requests,
so load the page once with `?t=` and relative URLs then just work.

Camera ids: `6030238808` (Terrace), `6483658715` (Reception), and the pseudo
camera `combined` (both side by side) — `combined` exists for *archive only*.

Audio: every live rung and every archived file carries one AAC mono track
(the camera's microphone). `combined` carries both cameras' sound mixed.
Files recorded before 2026-12-21 ~08:00 CET may have no audio track. Browsers
block sound until the user interacts, so start players muted and offer an
unmute control.

> **2026-12-21: live has moved.** The recorder now runs `LIVE_MODE=relay`:
> the HLS ladder in §1 and the WHEP endpoint on :47185 in §1b are **off**.
> Live is served by the Railway service `camlive`, which transcodes on demand
> from the recorder's RTSPS relay (:47188, user `relay`). Browsers reach it only
> through the website: `/api/desk/cam/{id}/whep` (WHEP, H.264 + Opus, media over
> ICE-TCP) and `/api/desk/cam/{id}/index.m3u8` (HLS, H.264 640x720 + AAC,
> 1 s segments). The first request starts the transcoder (a few seconds);
> it stops ~3 min after the last viewer. §1/§1b below describe
> `LIVE_MODE=transcode`, the fallback. Archive (§2 onwards) is unchanged.

---

## 1. Live

Live is HLS with an adaptive ladder, set by `LIVE_LADDER` on the recorder.
The code default is rung `0` (640 px, 800k) and rung `1` (400 px, 350k, 10 fps);
on the current Atom box it is set to `640` only (CPU), so the master lists one
rung. hls.js picks the rung and steps down when throughput falls. WebRTC
(below) is the preferred live path.

```
GET /cam/{id}/index.m3u8                  master playlist, lists the rungs
GET /cam/{id}/{rung}/index.m3u8           one rendition's playlist, 1 s segments
GET /cam/{id}/{rung}/{n}.ts               media segment
```

The `{rung}` path component is required — the rendition playlists are relative
to their own directory, so hls.js resolves segments correctly without rewriting.

Nothing needs to be started. Live is always warm because the same encode is
being written to the archive; there is no cold-start spinner and no second
session. If recording is restarting, the master answers `503` with
`live rendition not ready` — retry with backoff.

Player settings that matter (they are not optional, they are what keeps the
picture at the live edge):

```js
const hls = new Hls({
  lowLatencyMode: true, liveSyncDurationCount: 2, liveMaxLatencyDurationCount: 6,
  maxBufferLength: 4, backBufferLength: 4,
  maxLiveSyncPlaybackRate: 1.4,      // close small gaps by playing faster
  highBufferWatchdogPeriod: 2, nudgeMaxRetry: 8,
  capLevelToPlayerSize: true,        // never fetch a rung bigger than the tile
  startLevel: -1,                    // begin at a measured-safe rung
  manifestLoadingTimeOut: 45000, manifestLoadingMaxRetry: 0, fragLoadingTimeOut: 20000,
});
```

Rules:

1. **The stream re-syncs itself.** The server timestamps by arrival, so a gap
   is a real hole; it does not slow-motion through a backlog. Let the player
   jump forward — do not pause to smooth over a gap, and never seek backwards.
2. **Treat one `fragLoadError` as normal.** Only 4 s are ever listed, so a short
   stall outruns them. Re-fetch and retry; escalate only after ~15 s of
   repeated errors. Destroying and recreating the player costs you a reload of
   a stream that was already healthy.
3. A jump-forward watchdog is worth having: if `hls.liveSyncPosition` is more
   than ~8 s ahead of `currentTime`, set `currentTime` to it.
4. Alternately, poll `/ping` (open) and read `cams[id].last_view`-driven state
   rather than inventing your own liveness check.

---

### 1b. Live over WebRTC (preferred)

The 640 px rung is also served over WebRTC by MediaMTX next to the recorder
(same encode, no extra transcode): about 1 s behind live instead of ~4 s, and
it recovers within a second after a hiccup.

```
POST http://<host>:47185/{id}/whep      WHEP: body = SDP offer (application/sdp)
     Authorization: Basic base64("viewer:" + token)     -> 201, body = SDP answer
```

- Send a complete (non-trickle) offer: create a recvonly video + audio
  transceiver, `setLocalDescription`, wait for ICE gathering to finish
  (cap ~2.5 s), then POST `localDescription.sdp`.
- Media comes from the recorder's public IP on port 47186, UDP, with ICE-TCP
  on the same port for networks that block UDP. No TURN server is needed.
- Audio is Opus mono, video H.264 constrained baseline, 15 fps.
- 404 = that camera's stream is not up right now (recorder restarting); retry.
- Keep the token server-side: proxy the POST (the page's own backend adds the
  Basic header). Only the SDP passes through the proxy, the media does not.
- There is one rung only: on a weak connection fall back to the HLS ladder
  (e.g. no picture within ~9 s, or two failed attempts).
- `video.currentTime` keeps running on a MediaStream even without pictures:
  detect a frozen camera with `requestVideoFrameCallback`, or `/ping`
  `picture_age_s`.

## 2. Archive

Recorded as 60 s MPEG-TS segments in a dated tree, kept 30 days. Served as
MP4 (remuxed from the TS on first request, cached), with byte ranges.

```
GET /archive/api/days                          cams and the days each has
GET /archive/api/hours?cam=&day=YYYY-MM-DD     hours present, with counts
GET /archive/api/hour?cam=&date=YYYY-MM-DD&hour=H
                                               manifest: segments + offsets
GET /archive/api/at?cam=&day=&time=HH:MM:SS    resolve a moment to a segment
GET /media/{cam}/{Y}/{M}/{D}/{H}/{name}        the media itself
```

`api/at` accepts `at=<epoch seconds>` instead of `day`+`time`. It answers:

```json
{"cam":"6030238808","name":"20261221-071130.ts","at":1797833490.0,
 "offset":60.0,"secs":60,"url":"/media/6030238808/2026/12/21/07/20261221-071130.ts"}
```

`offset` is where the requested moment sits inside that segment — seek the
player to it, then play through the following `api/hour` manifest items.
`404` means nothing covers that moment (gap, retention, or before recording
started). Show that as "no recording", not as an error.

Time search: the user gives a date and clock time, you call `api/at`, and on
success you build a queue of that segment plus the rest of its hour. On `404`,
step to the next available hour from `api/hours` and say so.

Playback details:

- `Accept-Ranges: bytes` and `206` work; use them for scrubbing.
- `Cache-Control: private, max-age=86400` on media — safe to let the browser
  cache a segment it already has.
- `combined` is a valid `cam` for every archive endpoint and is the natural
  default for a wall display.
- Days/hours APIs are cheap; poll them no more than once a minute.

---

## 2b. Tilt / pan

Both cameras are motorised. One endpoint, on the live connection the recorder
already holds for the camera (it does **not** work on `combined` and does not
depend on a live player being open):

```
POST /cam/{id}/ptz?dir=left|right|up|down&steps=1..30
     -> {"dir":"left","steps":1}
```

> **Status 2026-12-22: not working.** Re-measured on Terrace with frame
> differencing and snapshots: 10 and 30 steps in either direction leave the
> picture unchanged (the earlier PSNR result was within noise), and the
> alternative JSON framing (`{"type":22,...}` on the user-data channel) did not
> move it either. The endpoint still answers 200. Keep the pad hidden until
> `CONTROLS_HANDOVER.md` says otherwise.

One step is one tiny motor step — a single step is barely visible. `steps` is
capped at 30 per request and the recorder paces them itself at `PTZ_STEP_S`
(0.35 s), answering only after the last one, so a request already covers a
short hold. There is no stop, no speed and no absolute position (the firmware
only offers four directions); let go and it simply stops at the last step.

- **One request per press, repeat while held:** on pointerdown POST
  `steps=30`, then, when it returns (~10 s for 30), POST it again if still
  held; stop on pointerup/cancel. Keep the button disabled while a request is
  open. A single click should still be worth something visible, which is why
  30 not 1 — measured, ~100–150 steps traverse the whole view.
  Shorter seeks (a nudge of 8–10) are fine too, but then expect many presses.
- Direction is in **camera** frame after the mount: the app's swipe up tilts
  down (it inverts); test on the real view and label accordingly. Our page uses
  arrows, so `up`/`down` follow the picture, i.e. pressing ▲ tilts the view up.
- Writes do not disturb the stream, but the picture lags the command by the
  live latency — don't echo the move, show the video.
- `503` = camera not connected right now (recorder reconnecting); allow retry.
  `400` = bad `dir`, `404` = unknown camera.
- Show the pad only for a real camera id; hide it for `combined`.

## 2c. Light, siren, night vision

Same token, numeric camera id only (`combined` -> 404). They go through the
IoTVideo cloud session the recorder holds, so they work without a live player.

```
GET  /cam/{id}/controls
     -> {"light":false,"siren":false,"night":"ir","night_modes":["ir","color","smart"],"ptz":false,"talk":false}
POST /cam/{id}/light?on=1|0      -> {"light":true}
POST /cam/{id}/siren?on=1|0      -> {"siren":true,"auto_off_s":30}
POST /cam/{id}/night?mode=ir|color|smart -> {"night":"ir"}
GET  /cam/{id}/model[?path=Action.whiteLightCtrl]   (raw thing model, for debugging)
```

- Any value may be `null` (unknown). `light` follows the camera's own notice
  on the live call, so it is right even if someone uses the Yoosee app.
- `siren` on always stops by itself after 30 s (server-side). Status: the
  camera accepts the command, but sounding it was **not** tested (live hostel)
  — treat it as unverified until someone tries it on site.
- `night`: the camera accepts and stores the three modes; the names are our
  reading of the Yoosee app's options and switching was not visible in a lit
  scene. Treat as unverified.
- Errors: `400` bad `on`/`mode`, `401` token, `404` unknown camera,
  `503` cloud session down or the camera refused (body says the code).
- `ptz` and `talk` say whether to show the arrow pad and the mic button.
  `ptz` is `false`: moving the camera is verified **not** working, see §2b.
  `talk` is `false` until talk-back is confirmed audible (§2d). Read both
  from `/controls`; do not hard-code them.

## 2d. Talk-back (speak through the camera speaker)

Same token, numeric camera id only (`combined` -> 404). Rides the live call
the recorder already holds; one talker per camera.

```
POST /cam/{id}/talk/start
     -> {"session":"<id>","codec":"aac","rate":16000,"idle_s":5,"max_chunk":64000}
POST /cam/{id}/talk/chunk?s=<session>     body: raw PCM s16le, mono, 16000 Hz
     -> {"frames_in":..,"frames_sent":..,"frames_dropped":0,"underruns":0,"talkers":1,...}
POST /cam/{id}/talk/stop?s=<session>
     -> same stats
```

> **Status 2026-12-22: unverified.** The camera accepts the talk session (it
> reports one talker) and takes every audio frame without loss, but no tone
> was measurable through the camera's own microphone in a quiet test, so
> nobody knows yet whether the speaker plays. `/controls` says `"talk":false`
> until it is confirmed on site; hide the mic button while it is false.

- Capture with Web Audio, downmix to mono, resample to **16 kHz**, convert
  to **s16le** (little-endian int16). Send chunks of **0.25–0.5 s** (8000–
  16000 bytes): smaller adds request overhead, larger adds latency. Each
  chunk must be an even number of bytes and at most `max_chunk` (2 s).
- Send chunks **in order, one at a time** (wait for the answer before the
  next POST); the recorder paces audio out in real time with a 0.25 s lead
  and drops the oldest audio if more than 4 s piles up. Expect about
  0.5–1.5 s from mouth to speaker.
- Push-to-talk: `start` on press, `stop` on release. Without a chunk for
  `idle_s` (5 s) the session stops by itself, so a closed tab cannot leave
  the speaker open. `stop` flushes what is queued (it can take up to ~3 s).
- Errors: `409` someone else is talking on that camera (show "busy"),
  `404` session unknown/ended/timed out (start a new one if still pressed),
  `503` camera not connected, `413` chunk too big, `400` odd length,
  `500` encoder failed.
- There is no echo cancellation on our side: the camera microphone will
  pick up the speaker, so mute the live player's audio while talking.

---

## 3. Errors

| code | meaning | do |
|---|---|---|
| `401` | token missing | load the page with `?t=`, keep the cookie |
| `503` | live rendition restarting | retry with backoff, show "starting" |
| `404` on `api/at` | nothing recorded then | step to the next hour |
| `404` on a `.ts` | segment already rotated out | re-fetch the playlist |
| `503` on `ptz` | camera not connected | retry with backoff, say so on the pad |
| `400` on `ptz` | bad `dir` | send one of the four exact names |
| `409` on `talk/start` | another talker on that camera | show "busy", retry later |
| `404` on `talk/chunk` | session ended (idle 5 s, stop, reconnect) | `talk/start` again if still pressed |

## 4. Layout notes

Live tiles and the archive viewer can share one page, but keep them separate
components: live wants an always-connected hls.js instance per camera, archive
wants a seek-able `<video>` with a manifest queue. Do not reuse one `<video>`
for both.

A silent camera does not leave a hole any more: while it reconnects, its last
picture is repeated (live and archive), so recordings run on without gaps and
`/ping` shows `picture_age_s` growing.

For a multi-camera wall use `combined` from the archive and the individual
`/cam/{id}` live streams — do not stack two live players of the same camera.

## 5. Watch out for

- Port `47183` was the old bridge; it is retired (unit disabled, code deleted).
  Port `47184` is this service. Point everything at `47184`.
- The account allows one P2P session. Never run a second client against it:
  whoever signs in last takes the session and the recorder gets holes.
- HTTPS pages need a proxy for this plain-HTTP service, and the token should
  stay server-side if the page is third-party. Proxy `/cam/*`, `/media/*`
  and `/archive/*`, forwarding `Bearer`, and rewrite nothing else.
- Timestamps are server-local (CET/CEST). Do your own formatting but send
  `day`+`time` in server-local terms.
