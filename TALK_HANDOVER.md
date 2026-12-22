# HANDOVER: talk-back (speak through the camera speaker)

Status 2026-12-22: **integrated, deployed and live-tested on Terrace; audible
output NOT confirmed.** The camera accepts talk sessions (it reports one
talker every time) and takes every audio frame without loss or disturbance
to the stream, but a quiet 1 kHz tone was not measurable through the
camera's own microphone with any codec. Section 7 has the evidence and what
to try next. `/controls` reports `"talk": false` until someone confirms it on
site (then set `TALK_READY=1` in `.env`).

Code: `recorder/yoosee_cloud/gwell/talk.py` (protocol, encoders, sessions),
hooks in `iot_call.py` (`talk_session`, `user_data_hooks`), endpoints in
`recorder.py` (`/cam/{id}/talk/start|chunk|stop`, contract in
`VIEWER_SPEC.md` §2d). Offline tests: `recorder/tests/test_talk.py`.

## 1. Wire protocol

Talk-back rides the live call the recorder already holds. That call has conn
type 1, "monitor", which the vendor doc describes as "单向视频，双向音频（对讲）":
one-way video, two-way audio. No new call and no new sign-in are needed. The
app sends three things.

### 1a. Talk on/off command (user data, built-in domain)

```
ff ff ff 88 | 00 | 03 | 09 00 | 20 x 00          iv_sequence_data_head_s (28 B), type 3 = "sequence" (answered)
00 | 32 | 00 00 | <u32 msg id LE>                _IVMsgPacketHeader: domain 0 (built-in), cmd 0x32, msg id
01                                               payload: 1 = start talking, 0 = stop
```

- Evidence: `-[IVPlayer setTalking:completionHandler:]` in IVPlayer.o (embedded
  bitcode, read with llvm-dis) builds `NSData` with 1 byte (the BOOL) and calls
  `_sendData:domain:cmd:sequence:callback:` with `domain 0, cmd 50, sequence YES`.
  `-[IVConnection _sendData:domain:cmd:sequence:callback:responseMode:]`
  lays out the header: magic `ff ff ff 88`, version 0, type `sequence ? 3 : 2`,
  u16 `data_len = 8 + payload`, 20 zero bytes, then `{u8 domain, u8 cmd, u16 0,
  u32 msg_id}`. The msg id is `(u32)(timeIntervalSince1970 * 1e6)`.
  **Confidence: high.**
- Answer: same msg id, type 3 (or 4), payload of at least 8 bytes = u64
  result code, 0 = ok (setTalking's `block_invoke_2`; parsing as in
  `_receiveUserData:ulen:`). The device-side codes in the iOS guide include
  `20145 IVTermErr_msg_user_cmd_option_mismatch`: "talk already on, turned on
  again". **Confidence: high for the format, medium that our firmware
  answers at all.**
- The SDK unmutes the mic **right after queueing** the command and does not
  wait for the answer. If the device ever answers with an error it sets
  `_devTalkingErr` and never sends the command again, but it keeps sending
  audio. The older Android SDK in /tmp/aar never sends the command:
  `MonitorPlayer.startTalk()` only starts `AudioCapture`, and native
  `IoTVideoPlayerImpl::startTalk` is an empty stub. So audio alone works on
  older firmware, and the command is an extra. **Confidence: high.**
- The camera reports counts with built-in cmds: **0x30 = viewers**
  (`setAudience:`) and **0x31 = talkers** (`_talkerNum`), both 1-byte payloads,
  from `-[IVPlayer _parseBuiltInData:packetHeader:]`. These are the
  `...3000...01` / `...3100...00` blocks the recorder already logs at
  connect. If 0x31 changes to 1 after talk-on, that confirms it.
  **Confidence: high.**

### 1b. AV info header (once per stream)

```
ff ff ff 88 | 00 | 01 | 00 00 |                         iv_av_info_head_s, type 1
04 | 02 | 00 | 01 | 80 3e 00 00 | 00 04 | 00 | 01 | 00000000 | 00000000
AAC  LC  mono 16b   16000 Hz      1024    no   fps=1  width     height
                                  smp/frm video
```

- Evidence: DWARF in the iOS P2P lib (`libiot_video_p2p.a`, `giot_avctl.o`) gives
  `iv_av_info_head_s`, `sAVInfoType` (AudioType, AudioCodecOption, AudioMode,
  AudioBitWidth, AudioSampleRate u32, SampleNumPerFrame u16, VideoType,
  videoFrameRate, VideoWidth u32, VideoHeight u32). `av_send_proc` sends it
  once (`"%s send head success"`) before any audio. In the Android build the
  helper at libiotp2pav.so 0x5c07c fills it and forces fps 0 to 1.
  `-[IVPlayer setupLinkReqParam:]` fills sAVInfoType from `encHeader`.
  **Confidence: high.**
- The SDK sends it once per link, at link start. The recorder never sent one
  (we never sent AV before). `TalkSession` sends it at every talk start
  (`send_info=True`). Re-sending should only re-initialise the camera's
  decoder. **Confidence: medium that a repeat is harmless.** Set
  `send_info=False` after the first session if it misbehaves.

### 1c. Audio blocks

```
ff ff ff 88 | 00 | 00 | <u16 n frames> | <u32 video len = 0> | <u64 vpts = 0> | <u64 apts us>   (28 B)
<n x u16 frame length> <frames...>
```

- This is exactly the v1 block that `av.py`'s `AVParser` and `MediaParser._v1`
  already parse on receive. Struct `iv_av_block_head_s` from DWARF. iOS and
  Android `av_send_proc` both write the header, a u16 length per frame, and
  the frames. Version 0 means there is no second pts table.
  **Confidence: high.**
- apts is the capture time in microseconds from a monotonic tick:
  `avctl_fill_audio_raw_data` stamps raw frames with `u64TimeGetTime_uS`
  (`getTickCount64`). `TalkSession` uses monotonic µs + 64 000 per AAC frame.
- The SDK sends whatever frames are ready, about one per block when capture
  is real time. `TalkSession` sends one frame per block, paced in real time
  with a 0.25 s lead. **Confidence: medium.** Camera-side buffering is
  unknown.

### 1d. Codec

- **AAC-LC, ADTS, 16 kHz mono, 1024 samples per frame, about 32 kbit/s.**
  This is the SDK default (`[[IVAudioEncoder alloc] initWithAudioType:4 ...]`
  in `-[IVPlayer initWithDeviceId:sourceId:connType:]`, and the guide says
  "默认AAC"). `IVAACEncoder` is faac with `outputFormat=1` (ADTS),
  objectType LC (`preferenceAudioCodecOption = 2`) and
  `calculateSampleNumPerFrame = 1024`. The Android encoder also writes ADTS
  heads (`AudioEncoderAac::aac_set_adts_head`). The cameras send AAC 16 kHz
  themselves. Encoding uses ffmpeg's native `aac`, which the server's static
  7.0.2 has. **Confidence: medium-high.** The capture rate is the one open
  point: the guide's default is 8000 and its example sets 16000. The header
  announces whatever we send.
- Fallbacks, both shipped by the SDK: **G.711A** (type 1, 8 kHz, 160 samples,
  option 0, pure Python in talk.py) and **AMR-NB 12.2** (type 5, 8 kHz, 160
  samples, option 7, needs ffmpeg with `libopencore_amrnb`; check on the
  server with `$FFMPEG -encoders | grep amr`). Select one with `TALK_CODEC`.

### 1e. Transport

- The AV byte stream goes in **TLV_AV (4)** records on the **data KCP**
  (conv = link id, `IotCall._data`). User data goes in **TLV_USER (2)** records
  on the **control KCP** (conv = link id | 0x80000000, `IotCall._control`).
  The record flag is **0** and the body is **RC5-ECB with the call's MTP key**
  (whole 8-byte blocks only, the tail stays clear; same as `crypto.RC5.encrypt_ecb`).
  Evidence: `iv_send_av_ringbuf` and `iv_send_cmd_ringbuf` in both
  libiotp2pav.so (0x351a4 / 0x353b4) and iOS `p2pc_mtpcomm.o`. Types are 4 and
  2, flag byte `strb wzr`, `rc5_ctx_enc` on `(len-4)>>3` blocks, `ivkcp_send`
  on the kcp at session+0x5d0 / +0x5d8 (iOS +0x5e8 / +0x5f0). Those are created
  in `iv_mtp_session_new` with conv `id & 0x7fffffff` / `id | 0x80000000`.
  **Confidence: high.**
- Records are cut at `mss - 4` bytes (860 with the recorder's KCP_MTU 888).
  The camera reassembles the stream across records. One AAC block is about
  300 B, so it fits in one record.
- Note: the existing PTZ (committed version) sends TLV_USER on the *data*
  KCP with a nonce flag, and that works. So the camera seems to accept user
  data on either channel. Talk follows the SDK (control KCP, flag 0). If the
  command gets no answer, try `send_user=call._data.send`.

## 2. Files

- `recorder/yoosee_cloud/gwell/talk.py`: frame builders
  (`build_info_header`, `build_audio_block`, `build_talk_command`,
  `parse_user_packet`, `av_records`, `user_record`), encoders
  (`FfmpegEncoder` for AAC/AMR, pure-Python `G711AEncoder`), `TalkSession`
  (feed PCM s16le mono 16 kHz, get paced records out, logs acks and talker
  count), and `TalkManager` (one talker per camera, 409/404 semantics,
  idle auto-stop, aborts when the camera's call changes).
- `recorder/tests/test_talk.py`, `recorder/tests/conftest.py`: 21 offline
  tests. They round-trip through the recorder's own `RecordReader`,
  `MediaParser` and `AVParser`, and run a real ffmpeg encode followed by a
  decode (2 s of 440 Hz comes back at 440 Hz with the right length). Run:

  ```
  python -m venv /tmp/talkvenv && /tmp/talkvenv/bin/pip install pytest
  FFMPEG=/path/to/ffmpeg /tmp/talkvenv/bin/python -m pytest recorder/tests -q
  ```

  21 pass with ffmpeg. Without ffmpeg the 5 ffmpeg tests are skipped.
  `deploy.sh` rsyncs `recorder/` including `tests/`, which is harmless.

## 3. HTTP contract (as requested, unchanged by the protocol)

Every endpoint needs the same token as the others (cookie `bt`, `?t=` or
`Authorization: Bearer`). `{id}` must be a real camera; `combined` gets 404.

| call | body | answer |
|---|---|---|
| `POST /cam/{id}/talk/start` | none | `200 {"session": "<id>", "codec": "aac", "rate": 16000, "idle_s": 5}` · `409` someone else is talking · `503` camera not connected · `500` encoder failed |
| `POST /cam/{id}/talk/chunk?s=<session>` | raw PCM s16le mono 16 kHz, even length, ≤ 64000 B (2 s) | `200 {stats}` · `404` session unknown, ended or timed out · `413` too big · `400` odd length · `503` camera gone |
| `POST /cam/{id}/talk/stop?s=<session>` | none | `200 {stats}` · `404` |

Auto-stop happens after `TALK_IDLE_S` (5 s) without a chunk, and also
(as an abort, nothing sent) when the camera reconnects. A new `start` after
the old talker went idle takes over. The proxy should not buffer: send the
chunks in order, one at a time.

## 4. Integration patch (applied 2026-12-22, kept for reference)

As applied, with three additions: `talk_session(user_channel="control"|"data")`,
`TALK_USER_CHANNEL`, a codec `aac8` (AAC at 8 kHz), and testing overrides
`?codec=` / `?user=` on `talk/start`. `TALK_GAIN_DB` is capped at +6.

### 4a. `recorder/yoosee_cloud/gwell/iot_call.py`

```diff
@@ imports
-from . import iot, iot_media, iot_playback, kcp
+from . import iot, iot_media, iot_playback, kcp, talk
@@ class IotCall.__init__ (end)
         self._parser = iot_media.MediaParser()
         self._tasks: list[asyncio.Task] = []
+        # sync callbacks for every decrypted TLV_USER body (talk-back acks)
+        self.user_data_hooks: list = []
@@ after def ptz(...)
+    def talk_session(self, **kw) -> "talk.TalkSession":
+        """Talk-back on this live call: AV records on the data KCP, the talk
+        command on the control KCP, both encrypted with the call's key."""
+        return talk.TalkSession(self._data.send, self._control.send, self._key,
+                                max_body=self._data.mss - 4, **kw)
@@ def _on_records, TLV_USER branch
             if kind == iot_media.TLV_USER:
                 _LOGGER.info("user data, %d bytes, %s", len(body), self._show_user_data(body))
+                for hook in self.user_data_hooks:
+                    try:
+                        hook(body)
+                    except Exception:
+                        _LOGGER.exception("user data hook")
```

### 4b. `recorder/recorder.py`

```diff
@@ imports
 from yoosee_cloud.gwell import iot_media
+from yoosee_cloud.gwell import talk as _talk
@@ config (next to the other env settings, e.g. after TOKEN = ...)
+TALK_IDLE_S = float(os.environ.get("TALK_IDLE_S", "5"))
+TALK_CODEC = os.environ.get("TALK_CODEC", "aac")          # aac | g711a | amr
+TALK_GAIN_DB = float(os.environ.get("TALK_GAIN_DB", "0"))  # e.g. -12 for the first live test
+TALK_MAX_CHUNK = 2 * 2 * 16000                             # 2 s of s16le mono 16 kHz
@@ def make_app(rec), after `routes = web.RouteTableDef()`
+    talks = _talk.TalkManager(idle_s=TALK_IDLE_S)
+
+    async def talk_ctx(app):
+        reaper = asyncio.create_task(talks.run(rec.call_for))
+        yield
+        reaper.cancel()
+        await talks.close()
+    app.cleanup_ctx.append(talk_ctx)
+
+    def talk_cam(request: web.Request) -> int:
+        rec.guarded(request)
+        raw = request.match_info["device_id"]
+        try:
+            cam = int(raw)
+        except ValueError:
+            raise web.HTTPNotFound(text="unknown camera")
+        if cam not in rec.cameras:
+            raise web.HTTPNotFound(text="unknown camera")
+        return cam
+
+    def talk_factory(call):
+        if not getattr(call, "_talk_hooked", False):
+            call.user_data_hooks.append(lambda body, c=call: talks.on_user_data(c, body))
+            call._talk_hooked = True
+        return call.talk_session(codec=_talk.CODECS[TALK_CODEC], ffmpeg=FFMPEG, gain_db=TALK_GAIN_DB)
+
+    # ---- talk-back ------------------------------------------------------
+    @routes.post("/cam/{device_id}/talk/start")
+    async def talk_start(request: web.Request) -> web.Response:
+        cam = talk_cam(request)
+        call = rec.call_for(cam)
+        if not call:
+            raise web.HTTPServiceUnavailable(text="camera not connected")
+        try:
+            sid = await talks.start(cam, call, talk_factory)
+        except _talk.TalkBusy:
+            raise web.HTTPConflict(text="someone else is talking")
+        except RuntimeError as e:
+            raise web.HTTPInternalServerError(text=str(e))
+        log(f"{cam}: talk start ({TALK_CODEC}, gain {TALK_GAIN_DB:g} dB)")
+        codec = _talk.CODECS[TALK_CODEC]
+        return web.json_response({"session": sid, "codec": codec.name, "rate": _talk.INPUT_RATE,
+                                  "idle_s": TALK_IDLE_S}, headers={"Cache-Control": "no-store"})
+
+    @routes.post("/cam/{device_id}/talk/chunk")
+    async def talk_chunk(request: web.Request) -> web.Response:
+        cam = talk_cam(request)
+        if (request.content_length or 0) > TALK_MAX_CHUNK:
+            raise web.HTTPRequestEntityTooLarge(max_size=TALK_MAX_CHUNK, actual_size=request.content_length)
+        pcm = await request.read()
+        if len(pcm) > TALK_MAX_CHUNK:
+            raise web.HTTPRequestEntityTooLarge(max_size=TALK_MAX_CHUNK, actual_size=len(pcm))
+        if len(pcm) % 2:
+            raise web.HTTPBadRequest(text="PCM must be s16le (even length)")
+        call = rec.call_for(cam)
+        try:
+            stats = await talks.chunk(cam, request.query.get("s", ""), pcm, call=call)
+        except _talk.TalkGone:
+            if not call:
+                raise web.HTTPServiceUnavailable(text="camera not connected")
+            raise web.HTTPNotFound(text="talk session ended")
+        except RuntimeError as e:          # encoder died
+            raise web.HTTPInternalServerError(text=str(e))
+        return web.json_response(stats.as_dict(), headers={"Cache-Control": "no-store"})
+
+    @routes.post("/cam/{device_id}/talk/stop")
+    async def talk_stop(request: web.Request) -> web.Response:
+        cam = talk_cam(request)
+        try:
+            stats = await talks.stop(cam, request.query.get("s", ""))
+        except _talk.TalkGone:
+            raise web.HTTPNotFound(text="talk session ended")
+        log(f"{cam}: talk stop {stats.as_dict()}")
+        return web.json_response(stats.as_dict(), headers={"Cache-Control": "no-store"})
```

`int("combined")` raises ValueError, so `combined` gets 404 without a special
case. The aiohttp default `client_max_size` (1 MiB) is far above 64 KB.
`talk.py` logs through `logging` (INFO), and `LOG_LEVEL=INFO` already
surfaces the camera's user-data blocks. Add a line to `VIEWER_SPEC.md` (§3
contract) when this goes live.

## 5. First live test (safe, low volume)

Do it while nobody needs the live view, with one camera (Terrace).

1. Apply 4a and 4b. Set `LOG_LEVEL=INFO` and **`TALK_GAIN_DB=-12`** in `.env`,
   deploy, then confirm `/ping` shows both cameras running.
2. Make a quiet test tone on the server:
   `$FFMPEG -f lavfi -i "sine=f=1000:d=3" -af volume=0.2 -f s16le -ar 16000 -ac 1 /tmp/tone.pcm`
   (96 000 B). Split it into 0.5 s pieces:
   `split -b 16000 /tmp/tone.pcm /tmp/tone.`
3. Run, with the token in a header:
   ```
   S=$(curl -s -XPOST -H "Authorization: Bearer $T" :47184/cam/6030238808/talk/start | jq -r .session)
   for f in /tmp/tone.a?; do curl -s -XPOST -H "Authorization: Bearer $T" --data-binary @$f ":47184/cam/6030238808/talk/chunk?s=$S"; sleep 0.45; done
   curl -s -XPOST -H "Authorization: Bearer $T" ":47184/cam/6030238808/talk/stop?s=$S"
   ```
4. What to look for in `recorder.log`:
   - `talk started: aac 16000 Hz, 1024 samples/frame, msg id N`
   - An answer to the talk command:
     `user data, ... bytes, type 3 ...` followed by
     `camera answered talk on: code 0`. A non-zero code is still
     informative: 20141/20142 means the firmware does not know cmd 0x32,
     which is fine because audio should still play; 20145 means talk was
     already on.
   - `camera reports 1 talker(s)` (built-in 0x31). This is the strongest
     confirmation that the camera opened its speaker path.
   - The `stop` reply shows `frames_sent` ≈ 47 for 3 s, `frames_dropped 0`,
     `underruns` small. The final log shows `ack_off`.
   - No `connection to the camera was lost`, `kicks` not climbing,
     `picture_age_s` normal: the stream must be unaffected.
5. Objective audio check: the camera's own microphone hears its speaker.
   Pull the archive segment that covers the test minute and look for 1 kHz:
   `$FFMPEG -i seg.ts -af "bandpass=f=1000:w=100,astats=metadata=1:reset=1" -f null -`
   (RMS level jumps during the 3 s), or just listen to it.
6. If the camera acks but there is no sound, in this order: `TALK_CODEC=g711a`;
   `TALK_CODEC=amr` (if the encoder exists); then 8 kHz AAC (change
   `AAC` to `TalkCodec("aac", 4, 2, 8000, 1024)` and add `-ar 8000`, which
   `FfmpegEncoder` already does from `codec.sample_rate`); then the
   user-data channel swap from §1e. If there is no ack and no 0x31, try the
   swap first.
7. Raise the gain (`TALK_GAIN_DB=0`) only after it works.

## 6. Open uncertainties

- Whether our firmware answers cmd 0x32 at all, and on which KCP it prefers
  user data (SDK: control; PTZ proved data also works).
- Which audio codecs and rates the firmware decodes for talk. AAC 16 kHz is
  the SDK default and matches what the cameras send. G.711A and AMR are the
  fallbacks.
- Whether re-sending the info header at each talk start is harmless (SDK:
  once per link).
- Camera-side jitter buffer depth: real-time pacing with a 0.25 s lead is a
  guess. Browser chunks of 0.25–1 s add that much latency. Expect about
  0.5–1.5 s mouth-to-speaker.
- Echo: no echo cancellation. The camera mic will pick up its own speaker
  and the live/archive stream will contain the talk audio. This is expected.
- AMR availability in the server's static ffmpeg is unchecked.

## 7. Live test results (2026-12-22, Terrace 6030238808, daytime)

Setup: deployed at 14:02 CET (one restart), `LOG_LEVEL=INFO`,
`TALK_GAIN_DB=-12`. Signal: 3 s of 1 kHz at amplitude 0.2 (-14 dBFS), so
-26 dBFS after the gain, sent as six 0.5 s chunks through the deployed
recorder (`~/talktest/run.sh` on the server). Five tries, about 3 s each:

| # | codec | talk command on | camera answer to cmd 0x32 | 0x31 talkers | frames sent / dropped / underruns | 1 kHz in camera mic |
|---|---|---|---|---|---|---|
| 1 | aac 16 kHz | control KCP | none | **1** (~0.5 s after start) | 48 / 0 / 0 | no (archive) |
| 2 | g711a 8 kHz | control KCP | none | **1** | 150 / 0 / 4 | no (archive) |
| 3 | aac8 (AAC 8 kHz) | control KCP | none | **1** | 25 / 0 / 0 | no (relay) |
| 4 | amr 12.2 | control KCP | none | **1** | 151 / 0 / 0 | no (relay) |
| 5 | aac 16 kHz | data KCP | none | **1** | 48 / 0 / 0 | no (relay) |

- **Talk command:** reaches the camera on either KCP. Each start is followed
  within ~0.5 s by built-in cmd 0x31 = 1 (talkers), never seen otherwise
  (connect shows 0x31 = 0). No sequence answer (type 3/4 with our msg id)
  ever came, and no 0x31 = 0 after stop: the camera reports the increase
  only.
- **Stream:** no reconnect, `kicks` 0, `picture_age_s` 0.0-0.5 during and
  after every try, both cameras recording.
- **Microphone check:** per 0.25 s window, narrowband 1 kHz (±6 Hz) power
  vs the 700-950 / 1050-1300 Hz bands. Tries 1-2 used the archive segment,
  tries 3-5 the camera's own AAC pulled from the local MediaMTX relay (no
  extra P2P session) while talking (`cap.sh`, `wavspec.py`, `spec.py` in
  `~/talktest` on the server). Ambient
  scatter of the ratio is -12..+5 dB; every talk window stays inside it
  (max +4.5 dB). A pure tone at the mic would read +15 dB or more.
- **Verdict: unclear.** Transport and session work; acoustics unproven.
  Possible reasons, most likely first: (a) the firmware runs echo
  cancellation / noise suppression on the mic while talking (a steady tone
  is the easiest thing for it to cancel), (b) the speaker volume
  (`ProWritable.volume` = 6, scale unknown) with a -26 dBFS signal is too
  quiet to reach the mic over ambient (-50 to -70 dBFS), (c) the camera
  ignores our audio. (a) and (b) mean a mic check cannot settle it.
- Side finding (not talk): the **archive** audio of Terrace is digital
  silence about half the time in alternating 0.5 s stretches (also in
  segments from before this deploy, e.g. 11:09 and 13:38), while the relay
  copy of the same camera audio has no such gaps. Worth a look in the
  pipeline's audio feed / silence filler.

Next step: someone on site listens next to Terrace while a short test runs
(or a guest-free moment allows `TALK_GAIN_DB=0`). If it is heard, set
`TALK_READY=1` (and the codec that played) in `.env` and restart. If it is
not heard with aac at 0 dB, try `g711a` and `amr` the same way; then raw AAC
without ADTS headers, and sending the info header only once per call
(`send_info=False` after the first session).

Default left in place: `TALK_CODEC=aac` (the SDK default, and the camera's
own `devInfo.audio` is enc 4 = AAC at 16000), `TALK_USER_CHANNEL=control`
(the SDK's choice; data works too), `TALK_GAIN_DB=-12` in the server's `.env`.
`ffmpeg` on the server (static 7.0.2) has `aac`, `libopencore_amrnb`,
`pcm_alaw`.
