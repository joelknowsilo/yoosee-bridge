# HANDOVER — light, siren, night vision (and the PTZ verdict)

2026-12-22. Endpoints: `VIEWER_SPEC.md` §2c. Code: `recorder/recorder.py`
(`controls`, `light`, `siren`, `night`), `yoosee_cloud/gwell/iot.py` (thing-model
and fragment frames), `iot_session.py` (`model`, `set_model`), `qlz.py`,
`userdata.py`, `iot_call.py` (camera notices).

## 1. Wire protocol (from the vendor SDK, disassembled, and checked live)

The cameras' settings are an IoTVideo **thing model** (物模型): `Action`,
`ProWritable`, `ProReadonly`, `ProConst`, `ProUser`. It is read and written on the
**cloud session** (the UDP session to the IoTVideo server), not on the P2P call.
All frames are ordinary session frames (magic 0x7E, our session id, opt
`SESSION|NEED_ACK|NEED_RESP`); the server acks, then answers with type+1.

| frame | body |
|---|---|
| 0xB7 read | u64 device · u32 0 · u16 len · path NUL (`""` = whole model) |
| 0xB8 answer | u64 device · u32 flags (bit0 = data) · u16 error · u16 len · JSON |
| 0xAC Action / 0xAE ProWritable write | u64 our tid · u32 msg id · u16 1 · u8 target (3 action, 4 write) · u8 len(path) · u16 len(json) · u64 device · path NUL · json NUL |
| 0xAD / 0xAF answer | u64 0 · u64 our id · u64 device · u32 msg id · **u16 error** |
| 0xAA (camera → us) | report: u32 · u16 flags · u8 target · u8 len(path) · u16 len(json) · [u64 source] · path NUL · json NUL |

Two things the old code could not read and now does:

- **Fragments.** Frames above ~1 KB arrive as datagrams starting `0x70`
  (header: kind 1/2, length, u64 id, u32 seq, u16 total, u8 count, u8 index,
  words 4..0x13 XORed with a key at 0x14, check at 0x16). Each piece must be
  acked (kind 2, same header). The server cuts at 0x3F0 bytes, the SDK at 0x570.
- **Compression.** opt bit 0 = body is QuickLZ (level 2, the SDK's build); the
  low opt word >> 1 is the unpacked length. At sign-in the server pushes each
  camera's `ProReadonly` this way (0xAA) and retransmits until acked — before
  this fix it was silently dropped.

Values that work on this firmware (GW-IPC-AK-AV100.25, sw 38.0.36):

- **Light:** `Action.whiteLightCtrl` = `{"stVal":1}` / `{"stVal":0}`.
  `{"ctlVal":..}` (the SDK docs' form) is refused with error **8036**.
- **Siren:** `Action.expelCtrl` = `{"stVal":1|0}` (驱离 "expel" = deterrent).
  The server shows `stVal 1` at boot on both cameras, so the meaning of the
  values is not certain.
- **Night vision:** `ProWritable.nightViewModeV2` = `{"setVal":{"enable":N,"resv":0}}`;
  Terrace was 0, Reception 2. There is also a legacy `videoParm.nightViewMode`.
- Other writables seen: `autoWhiteLight`, `guardParm` (soundEn/lightEn on
  motion), `volume`, `videoParm` (flip!), `indicatorLight`. Don't touch
  `Action.ptzCheck` (motor calibration) or `Action.formatTF`.

**Camera notices on the P2P call.** The `TLV_USER` records on the live call are
SDK "v2" user-data blocks: `ff ff ff 88 | 00 | 02 | u16 n | domain | cmd | 00 00 | u32 | payload`.
At connect: domain 0 cmd 0x30 = 1, cmd 0x31 = 0. When the light changes the
camera sends domain 1 cmd 0 `{"type":12,"data":{"whiteLightStatus":1}}`. The
server's copy of an Action is **not** updated, so `/controls` uses that notice.

## 2. How it was verified (Terrace, at night, lit scene)

- Light: answer error 0, camera notice `whiteLightStatus` 1 then 0, and the
  snapshot shows the plants left of the terrace lit green while on, dark when
  off. Done again through `POST /light` after the final deploy. **Working.**
- ProWritable reaches the camera: `videoParm.flip=1` flipped the picture, `0`
  restored it (a few seconds).
- Night: all writes acked and stored (read back), but no change in mean
  saturation (~8) or in snapshots — the scene is lit, so the camera stays in
  colour. Mode names `ir/color/smart` for 0/1/2 are an assumption.
  **Unverified.** Restored: Terrace 0 (`ir`), Reception untouched at 2
  (`smart`; a write there answered 8516, cause unknown).
- Siren: only `on=0` sent (acked, error 0). Not sounded. **Unverified.**
  The server stops it after 30 s regardless.

## 3. PTZ verdict

Neither framing moves the camera. Measured on Terrace with consecutive-frame
differencing of the live relay plus snapshots: the deployed 28-byte block
(10 and 30 steps, left and right) and the previous session's JSON
`{"type":22,"lens":0,"press":"left","release":1/0}` in v2 user-data framing
(domain 1, cmd 0) both leave the picture unchanged. The thing model has no
move Action, so moves must go over the P2P user-data channel as JSON
(`{"type":N,...}` like the camera's own notices), but the PTZ `type` and its
fields are unknown — finding them needs the Yoosee app. The earlier "42 dB"
PSNR evidence was within noise. The previous session's uncommitted change is
in `git stash` ("prev session: unverified v2 user-data PTZ").

## 4. Talk-back

Now implemented: see `TALK_HANDOVER.md` (session accepted, audibility
unconfirmed). Original note: nothing found on the wire. The SDK error table has
`IVTermErr_msg_user_cmd_option_mismatch` ("talk already on") in the user-cmd
range, which suggests talk start/stop is also a user-data command.
