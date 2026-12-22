# Brief — PTZ "doesn't work in the web UI"

Server-side transport is fixed and proven on Terrace; the desk page still
fails. Below is what changed, and what is left — most likely on the desk side.

## What was already broken and is now fixed (recorder, deployed)

The first endpoint sent the PTZ block the old-Gwell way (`TYPE_AV` with its own
key); the camera ignored it. Corrected by disassembling the vendor SDK: the
block goes through the connection's **user-data channel** — a `TLV_USER`
record, body encrypted with the call key. Verified on Terrace: 30 steps move
the picture (similarity drops from the ~50 dB idle floor to 42.5 dB), and
panning to the end stop clamps exactly there. Committed `0950f62`.

## What the desk page still needs to get right

Probed against the live server just now:

- `POST /cam/{id}/ptz?dir=&steps=` only. **`GET` answers `405`** — if the desk
  page or its proxy uses `GET`, nothing moves. Method must be POST.
- Token is required (`401` without). `?t=` and `Authorization: Bearer` both
  work. If the desk proxy drops the header, the call 401s silently in a
  background fetch — check the proxy passes it and that the page surfaces
  non-200.
- The id must be the numeric one (`6030238808`, `6483658715`). The name
  `Terrace` answers `404`; `combined` answers `404` by design.
- No CORS headers at all (`Access-Control-Allow-Origin` absent, no preflight
  handling). A browser page on another origin calling this directly will be
  blocked in a way that looks exactly like "moving does nothing". Either
  same-origin proxy it, or ask for CORS to be added.
- `steps` default is 1 and one step is nearly invisible. The page must send
  `steps=30` (cap) per press and repeat while held — a single tap of 1 looks
  like nothing happening. Expect ~10 s per 30-step request; keep the button
  disabled, do not fire requests in parallel.
- Direction is camera frame and the app is inverted; if the arrows seem to do
  the opposite, swap `up`/`down` at the page.

## Known gap on Reception (recorder side, open)

Terrace responds strongly (42.5 dB delta). Reception barely responds: 30 steps
give 1 (right), 3 (up) or 0.5 dB (left), where Terrace gives ~8. Either
Reception sits at a mechanical limit in that direction, its motor is weaker, or
its 30 steps are much smaller. Before blaming the page, test Reception with
several presses and/or `steps=30` several times in a row, and from a different
starting direction — if the picture still barely moves, treat it as a camera
issue, not a UI one.

## Test that isolates UI from server

```
curl -X POST "http://37.187.120.115:47184/cam/6030238808/ptz?dir=left&steps=30&t=<token>"
```

If that moves Terrace (watch the live view), the server and camera are fine and
the fault is entirely in the desk page/proxy (method, token, CORS, steps,
direction). If it does not, report back with the response code and body.
