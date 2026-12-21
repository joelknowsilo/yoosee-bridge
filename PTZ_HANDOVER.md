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

The official app is a decompiled iOS SDK (`P2PCore`, Gwell/GW IPC). A swipe calls
`fgSendUserData(USR_CMD_PTZ_CTL, USR_CMD_OPTION_PTZ_TURN_*)`. That builds the
SDK's `sUsrDataBlockHeaderType` and ships it as an MTP `TYPE_AV` record on the
media channel:

```
FFFF8888  00  02  <channel=0>  <option>  20 zero-filled bytes
│         │   │   │             └ 0 left, 1 right, 2 up, 3 down
│         │   │   └ PTZ = 0
│         │   └ PACKET_TYPE_USR_DATA
│         └ version
└ magic (same as the AV user-data magic)
```

Record header: type 4, encrypted flag with a 4-bit nonce, RC5 over the body.
Implemented in `recorder/yoosee_cloud/gwell/mtp.py` (constants, `build_ptz`)
and `iot_call.py` (`IotCall.ptz`), served by `recorder/recorder.py` `ptz`.

Verified: 60 steps moved the Terrace view and returning the same count brought
it back; 30–40 steps moved Reception; the stream kept running.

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
