# HANDOVER — camera tilt/pan (PTZ) control panel

For the agent building the control panel in the website frontend and backend.
The hard part is done and working: the wire protocol is reverse-engineered, the
recorder exposes an endpoint, and it has been verified on both cameras.

## 1. What exists

`POST /cam/{id}/ptz?dir=left|right|up|down&steps=1..30` on the recorder
(`http://37.187.120.115:47184`, same token as everything else, contract in
`VIEWER_SPEC.md` §2b). It rides the live P2P call the recorder already holds, so:

- no live player needs to be open and the stream is undisturbed;
- it does **not** work for `combined`;
- one call = one or more fixed-size nudges. The camera has **no** stop, no
  speed, no absolute position and no presets — only the four directions;
- the recorder paces multi-step calls itself (`PTZ_STEP_S`, 0.35 s) and answers
  only after the last step.

Status codes: `200` ok · `400` bad `dir` · `401` token · `404` unknown camera or
`combined` · `503` camera not connected (retry).

## 2. Protocol (how it was found, if you need it)

The app calls `fgSendUserData(USR_CMD_PTZ_CTL, USR_CMD_OPTION_PTZ_TURN_*)`,
which lays out the SDK's `sUsrDataBlockHeaderType` in a buffer and calls
`fgP2PSendDataToCh(channel 0, &block, 28)`, retrying until the send buffer
accepts it (found by disassembling `fgSendUserData` in the vendor's arm64
`libAVCtrl.a`):

```
FFFF8888  00  02  <channel=0>  <option>  20 zero-filled bytes
│         │   │   │             └ 0 left, 1 right, 2 up, 3 down
│         │   │   └ PTZ = 0
│         │   └ PACKET_TYPE_USR_DATA (= 2)
│         └ version
└ magic (same as the AV user-data magic)
```

Channel 0 of that send is the connection's **user-data** channel, so on the
IoTVideo stream the block goes in a `TLV_USER` (= 2) record whose body is
encrypted with the call's MTP key — like the existing `build_kick`, **not**
the old Gwell `TYPE_AV` record with its own per-record key (the first attempt;
it silently did nothing). Implemented as `iot_media.build_ptz_record` /
`IotCall.ptz`, served by `recorder/recorder.py` `ptz`.

Verified on Terrace: 100–150 steps traverse the view, and panning to the end
stop makes consecutive frames collapse to the static PSNR (50.3 dB idle →
44–48 dB while moving → 52 dB pinned at the limit), i.e. the motor really runs
and clamps. Both cameras answer. The stream keeps running throughout.

Measured: 25 steps barely registers (≈28–31 dB between steps is within night
noise); **a press wants 100–150 steps** to be worth anything, or the UI should
hold-to-repeat as the app does. One API step = one tiny motor step.

Note the camera answers user data: right after connecting it sends two
`TLV_USER` blocks on channel 9, `...3000...01` / `...3100...00`
(`LOG_LEVEL=INFO` logs them). That is the hook to read camera state later; no
PTZ position is reported today.

## 3. Watch out

- **Direction is camera frame.** The app's up-swipe tilts down (inverted). A
  pad should follow the picture: ▲ → `up`.
- **No stop.** Hold-to-pan must repeat single-step requests, never one long
  call.
- The picture lags the command by live latency; show the video, do not animate
  a fake position.
- Motorised cameras sound: continuous presses are audible. Cap holds at ~10 s
  in the UI if you like.
- The camera's own app has no presets either — if presets are wanted they must
  be stored app-side as a direction/count recipe and replayed blindly, with a
  "go home = reverse what you did" caveat.
- Only one account session exists; do not add a second PTZ client that signs in
  itself. Go through the recorder.

## 4. Frontend

A worked D-pad is in `recorder/static/archive.html` (`#pad` and the script
below it) — reuse it. Points: show the pad only for a real camera id, hide it
for `combined`; on `pointerdown` send one step and repeat every ~380 ms while
held, clear on `pointerup`/`pointercancel`/`pointerleave`; one request at a
time; on failure show a short message and allow retry. On a phone add
`touch-action:none` to the buttons and `preventDefault` on pointerdown so the
page does not scroll.

## 5. Backend / website

If the browser is on HTTPS the page has to go through the site backend, like
the rest of the camera API: `POST /api/desk/cam/{id}/ptz` → recorder with
`Bearer $BRIDGE_TOKEN`, body/query passthrough (`dir`, `steps`), map `503` to a
retryable "camera offline" and `404`/`400` through. Do not cache it. Keep it
behind the same auth as the live view — tilting is a write.

## 6. Done when

Pad visible for Terrace and Reception only, hidden for `combined`; press holds
pan smoothly, release stops within one step; a picture change is visible in the
live view; errors surface without breaking the player; the endpoint still
answers `503` while a camera reconnects and recovers when it is back.
