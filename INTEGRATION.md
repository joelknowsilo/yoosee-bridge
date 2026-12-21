# Integrating the camera stream

Short brief for an agent wiring a third-party page to this bridge. Read fully before coding.

## What this is

An HTTP service that turns Yoosee cameras into HLS. It holds a vendor cloud P2P
session (the camera speaks proprietary UDP that browsers cannot) and re-serves
video as low-latency HLS plus JPEG stills.

Nothing is transcoded until someone requests a stream. The pipeline starts on the
first playlist request and is torn down automatically ~25 s after the last one, so
an unviewed camera costs no CPU. **Your page must therefore expect a cold start:
10–20 s before the first picture.** Handle it — do not treat it as an error.

## Access

Base URL: `http://37.187.120.115:47183`
Token: `<token>` — required on every request except `/ping`.

Authenticate either way:

- `?t=<token>` query param
- `Authorization: Bearer <token>` header
- the `bt` cookie, set automatically when any URL is fetched with a valid `?t=` (24 h, httpOnly)

If you render an `<video>`/hls.js player in a browser, load the page or first
playlist URL with `?t=` once; the cookie then authorises the relative segment
requests. If you proxy server-side, send the bearer header on every hop.

Camera ids: `6030238808` (Terrace), `6483658715` (Reception).

## Endpoints

| method | path | notes |
|---|---|---|
| GET | `/cam/{id}/index.m3u8` | HLS playlist. Starts the pipeline. 307 → `wait.m3u8` while cold. |
| GET | `/cam/{id}/wait.m3u8` | Blocks up to 45 s until the first playlist exists, then 200. 503 on timeout. |
| GET | `/cam/{id}/{n}.ts` | Media segments, ~100–240 KB, removed after a few. |
| GET | `/cam/{id}/snapshot.jpg` | JPEG still, 480 px wide. Works without an active stream. |
| GET | `/ping` | Open, no token. `{"ok":true,"pipelines":{…}}` for health checks. |

## Player snippet

hls.js is required (Safari plays HLS natively, nothing else does).

```html
<script src="https://cdn.jsdelivr.net/npm/hls.js@1.5.17/dist/hls.min.js"></script>
<video id="v" muted autoplay playsinline></video>
<script>
  const BASE = "http://37.187.120.115:47183", TOKEN = "<token>";
  const id = "6030238808";
  const url = `${BASE}/cam/${id}/index.m3u8?t=${TOKEN}`;
  const v = document.getElementById("v");

  if (window.Hls?.isSupported()) {
    const hls = new Hls({
      lowLatencyMode: true, liveSyncDurationCount: 2, liveMaxLatencyDurationCount: 6,
      maxBufferLength: 4, backBufferLength: 4,
      // close a gap by playing faster instead of staying behind
      maxLiveSyncPlaybackRate: 1.4, highBufferWatchdogPeriod: 2, nudgeMaxRetry: 8,
      manifestLoadingTimeOut: 45000, manifestLoadingMaxRetry: 0, fragLoadingTimeOut: 20000,
    });
    hls.loadSource(url);
    hls.attachMedia(v);
    // show "starting…" until playing; retry with backoff on fatal errors

    // after a cut, jump to the live edge rather than trailing it
    setInterval(() => {
      if (!hls.liveSyncPosition) return;
      if (hls.liveSyncPosition - v.currentTime > 8) v.currentTime = hls.liveSyncPosition;
    }, 2000);
  } else if (v.canPlayType("application/vnd.apple.mpegurl")) {
    v.src = url;
  }
</script>
```

## Rules

1. **Cold start is normal.** Show a spinner for the first ~20 s. Only report failure after ~45 s.
2. **Retry with backoff** (1.5 s, 3 s, 6 s… capped 15 s) on fatal hls.js errors and on 503. A 503 means "not ready yet", not "broken".
3. **Keep the token off third-party pages if you can** — proxy `/cam/*` through your own server, forwarding `Authorization: Bearer`, and rewrite the relative `.ts` lines in the playlist to your own paths.
4. **Snapshots for thumbnails.** Cheap and they do wake the camera. Cache them ~2 min on your side.
5. **Poll `/ping` sparingly** (page load only) to know whether a pipeline is already warm.
6. **HTTPS pages need a proxy.** This is plain HTTP on a raw IP; a page served over HTTPS will hit mixed-content unless you proxy it.
7. **Only one or two concurrent viewers per camera.** Segments come from one ffmpeg; more viewers is more HTTP, not more encode — fine — but do not open several pipelines per camera.
8. Latency is HLS-class: roughly 4 s behind live. Not suitable for two-way audio or fast-action monitoring.
9. **The stream re-syncs itself.** Segments are 1 s and only 4 are ever listed. If the viewer's link drops, the server keeps its own place at the live edge, and the player should let it: use the playback-rate and jump-to-live code in the snippet. Do not smooth over a gap by pausing — you will fall further behind on every cut.
10. **Late segments are normal, not fatal.** The playlist lists 4 s of history. A `fragLoadError` after a short stall is expected; only treat repeated errors over ~15 s as a fault.

## Watch for

- `401` — token missing. On browser embeds this is almost always a lost `?t=` on a redirect; fetch the page URL with the token so the cookie lands.
- `503` — pipeline still starting; retry.
- `404` on a `.ts` — segment already rotated out (playlist not refreshed in time). hls.js normally handles it; on manual players, re-fetch the playlist.
- The `/ping` body lists live camera ids and is unauthenticated by design.
- `/ping` also carries `dropped` and `resyncs` per camera. A rising `resyncs` means the viewer's own link is bad; it is a diagnostic, not an error state.
