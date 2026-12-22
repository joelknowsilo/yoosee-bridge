"""Talk-back: send microphone audio to the camera's speaker over the live call.

Reverse-engineered from the vendor IoTVideo SDK (offline; see TALK_HANDOVER.md
for the evidence). On the wire talk-back is three things on the call that is
already open for live view (conn type 1, "monitor": one-way video, two-way
audio):

1. A built-in *user-data* command, domain 0, cmd 0x32, payload one byte
   (1 = start talking, 0 = stop), sent as a "sequence" packet so the camera
   answers with the same message id and a u64 result code (0 = ok). The SDK
   (`-[IVPlayer setTalking:completionHandler:]`) unmutes the microphone right
   after queueing the command, without waiting for the answer; firmware that
   does not know the command answers an error and the SDK just keeps sending
   audio. The camera reports the number of talkers with built-in cmd 0x31
   (and viewers with 0x30), which is the easiest live confirmation.

2. Once per stream, an AV *info header* (packet type 1, 28 bytes) describing
   the audio we send (codec, sample rate, samples per frame).

3. Audio *blocks* (packet type 0, the same v1 block the SDK's `av_send_proc`
   writes): 28-byte header, a u16 length per frame, then the frames. Each
   frame is one encoded audio frame (AAC: one ADTS frame of 1024 samples).
   The audio timestamp is microseconds of a monotonic clock.

Transport: the AV byte stream goes in TLV_AV (4) records on the data KCP
(conv = link id), user data in TLV_USER (2) records on the control KCP
(conv = link id | 0x80000000). Both record kinds carry flag 0 and their body
is RC5-ECB encrypted with the call's MTP key (whole 8-byte blocks only, the
tail stays clear), exactly like the records the camera sends us.

This module has no dependency on the rest of the recorder except the RC5 key
object, so it can be wired into `IotCall` without touching its internals:
`TalkSession(send_av=call._data.send, send_user=call._control.send,
key=call._key, max_body=call._data.mss - 4)`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import struct
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

_LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------- wire format

MAGIC = b"\xff\xff\xff\x88"          # iv_*_head_s.bHeaderFlag
BLOCK_HEAD = 28                       # iv_av_block_head_s / iv_av_info_head_s
PT_DATA = 0                           # audio (and video) block
PT_INFO = 1                           # AV info header (sAVInfoType)
PT_USER = 2                           # user data, 8-byte head
PT_SEQ_USER = 3                       # "sequence" user data, 28-byte head, answered
PT_USER_RSP = 4                       # response without message header

TLV_USER = 2
TLV_AV = 4
RECORD_FLAG = 0                       # iv_send_av_ringbuf / iv_send_cmd_ringbuf write 0

DOMAIN_BUILTIN = 0
CMD_AUDIENCE = 0x30                   # camera -> app: number of viewers
CMD_TALKERS = 0x31                    # camera -> app: number of talkers
CMD_TALK = 0x32                       # app -> camera: talk on (1) / off (0)

MAX_FRAMES_PER_BLOCK = 64             # receive side (av.py) rejects more
BIT_WIDTH_16 = 1                      # AUDIO_BIT_WIDTH_16
SOUND_MONO = 0

# the SDK's KCP mss is mtu - 24 and it reads mss - 4 bytes per record; with the
# recorder's KCP_MTU of 888 that is 860
DEFAULT_MAX_BODY = 888 - 24 - 4

INPUT_RATE = 16000                    # what the HTTP endpoint accepts: s16le mono


@dataclass(frozen=True)
class TalkCodec:
    name: str
    audio_type: int          # IVAudioCodecType: 1 G711A, 4 AAC, 5 AMR
    codec_option: int        # +[IV*Encoder preferenceAudioCodecOption]
    sample_rate: int
    samples_per_frame: int   # +[IV*Encoder calculateSampleNumPerFrameFrom:...]

    @property
    def frame_us(self) -> int:
        return self.samples_per_frame * 1_000_000 // self.sample_rate


# SDK default encoder (IVAudioEncoder initWithAudioType:4 ...): faac, AAC-LC,
# ADTS output, 1024 samples per frame. The cameras themselves send AAC 16 kHz.
AAC = TalkCodec("aac", 4, 2, 16000, 1024)
# the same at 8 kHz (the guide's default capture rate)
AAC8 = TalkCodec("aac8", 4, 2, 8000, 1024)
# Fallbacks the SDK also ships: G.711 A-law (160 samples) and AMR-NB 12.2.
G711A = TalkCodec("g711a", 1, 0, 8000, 160)
AMR = TalkCodec("amr", 5, 7, 8000, 160)
CODECS = {c.name: c for c in (AAC, AAC8, G711A, AMR)}


def build_info_header(codec: TalkCodec, frame_rate: int = 1) -> bytes:
    """iv_av_info_head_s: magic, version 0, type 1, 2 reserved, sAVInfoType.

    sAVInfoType is AudioType, AudioCodecOption, AudioMode, AudioBitWidth (u8
    each), AudioSampleRate u32, SampleNumPerFrame u16, VideoType u8,
    videoFrameRate u8, VideoWidth u32, VideoHeight u32. Audio-only talk has no
    video; the SDK forces a zero frame rate to 1.
    """
    info = struct.pack("<BBBBIHBBII", codec.audio_type, codec.codec_option, SOUND_MONO, BIT_WIDTH_16,
                       codec.sample_rate, codec.samples_per_frame, 0, max(1, frame_rate), 0, 0)
    return MAGIC + bytes((0, PT_INFO, 0, 0)) + info


def build_audio_block(frames: list[bytes] | tuple[bytes, ...], apts_us: int) -> bytes:
    """iv_av_block_head_s with audio only, then the length table, then frames.

    Header: magic, version 0 (no second table), type 0, u16 frame count,
    u32 video length 0, u64 video pts 0, u64 audio pts (first frame, us).
    """
    n = len(frames)
    if not 1 <= n <= MAX_FRAMES_PER_BLOCK:
        raise ValueError("an audio block carries 1..64 frames")
    if any(not 0 < len(f) <= 0xFFFF for f in frames):
        raise ValueError("audio frame must be 1..65535 bytes")
    head = MAGIC + struct.pack("<BBHIQQ", 0, PT_DATA, n, 0, 0, apts_us & 0xFFFFFFFFFFFFFFFF)
    return head + struct.pack(f"<{n}H", *(len(f) for f in frames)) + b"".join(frames)


def new_msg_id() -> int:
    """The SDK uses the low 32 bits of the wall clock in microseconds."""
    return int(time.time() * 1_000_000) & 0xFFFFFFFF or 1


def build_user_packet(domain: int, cmd: int, payload: bytes, msg_id: int, sequence: bool = True) -> bytes:
    """`-[IVConnection _sendData:domain:cmd:sequence:callback:responseMode:]`.

    sequence: iv_sequence_data_head_s (magic, 0, type 3, u16 data_len, 20 zero
    bytes) else iv_usr_data_head_s (magic, 0, type 2, u16 data_len); then
    _IVMsgPacketHeader (u8 domain, u8 cmd, u16 0, u32 msg id) and the payload.
    data_len counts the message header and payload, not the leading head.
    """
    msg = struct.pack("<BBHI", domain & 0xFF, cmd & 0xFF, 0, msg_id & 0xFFFFFFFF) + bytes(payload)
    head = MAGIC + bytes((0, PT_SEQ_USER if sequence else PT_USER)) + struct.pack("<H", len(msg))
    if sequence:
        head += bytes(20)
    return head + msg


def build_talk_command(on: bool, msg_id: int) -> bytes:
    return build_user_packet(DOMAIN_BUILTIN, CMD_TALK, b"\x01" if on else b"\x00", msg_id, sequence=True)


@dataclass(frozen=True)
class UserPacket:
    type: int
    domain: int
    cmd: int
    msg_id: int
    payload: bytes


def parse_user_packet(body: bytes) -> UserPacket | None:
    """Mirror of `-[IVConnection _receiveUserData:ulen:]` (decrypted body)."""
    if len(body) < 8 or body[:4] != MAGIC:
        return None
    ptype = body[5]
    data_len = struct.unpack_from("<H", body, 6)[0]
    if ptype == PT_USER and len(body) >= 16:
        domain, cmd, _, msg_id = struct.unpack_from("<BBHI", body, 8)
        return UserPacket(ptype, domain, cmd, msg_id, bytes(body[16:16 + max(0, data_len - 8)]))
    if ptype == PT_SEQ_USER and len(body) >= 36:
        domain, cmd, _, msg_id = struct.unpack_from("<BBHI", body, 28)
        return UserPacket(ptype, domain, cmd, msg_id, bytes(body[36:36 + max(0, data_len - 8)]))
    if ptype == PT_USER_RSP and len(body) >= 28:
        return UserPacket(ptype, 0, 23, 0, bytes(body[28:28 + data_len]))
    return None


def response_code(payload: bytes) -> int:
    """setTalking's answer handler: >= 8 bytes means a u64 result, else ok."""
    return struct.unpack_from("<Q", payload)[0] if len(payload) >= 8 else 0


def build_record(tlv: int, body: bytes, key) -> bytes:
    """One IoTVideo record: u8 type, u8 flag, u16 length (incl. this head), body.

    The body is RC5-ECB encrypted with the call's MTP key; `key` is the
    recorder's crypto.RC5 (encrypt_ecb leaves a partial last block clear)."""
    n = 4 + len(body)
    if n > 0xFFFF:
        raise ValueError("record too long")
    return struct.pack("<BBH", tlv, RECORD_FLAG, n) + key.encrypt_ecb(bytes(body))


def av_records(stream: bytes, key, max_body: int = DEFAULT_MAX_BODY) -> list[bytes]:
    """Cut AV stream bytes into TLV_AV records of at most max_body bytes each.

    The camera reassembles the stream across records (the SDK cuts its ring
    buffer at arbitrary points), so a block may span records."""
    if max_body < 8:
        raise ValueError("max_body too small")
    return [build_record(TLV_AV, stream[i:i + max_body], key) for i in range(0, len(stream), max_body)]


def user_record(packet: bytes, key) -> bytes:
    return build_record(TLV_USER, packet, key)


# -------------------------------------------------------------------- encoders

def _alaw_table() -> bytes:
    """G.711 A-law for every 13-bit magnitude-signed input (index = s16 >> 3 + 4096)."""
    seg_end = (0x1F, 0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF)
    out = bytearray(8192)
    for i in range(8192):
        v = i - 4096
        if v >= 0:
            mask = 0xD5
        else:
            mask = 0x55
            v = -v - 1
        seg = next((s for s, end in enumerate(seg_end) if v <= end), 8)
        if seg >= 8:
            out[i] = 0x7F ^ mask
            continue
        a = seg << 4
        a |= (v >> 1) & 0x0F if seg < 2 else (v >> seg) & 0x0F
        out[i] = a ^ mask
    return bytes(out)


_ALAW = _alaw_table()


def alaw_encode(pcm: bytes) -> bytes:
    """s16le -> G.711 A-law, one byte per sample."""
    n = len(pcm) // 2
    t = _ALAW
    return bytes(t[(s >> 3) + 4096] for s in struct.unpack(f"<{n}h", pcm[:2 * n]))


def downsample_2(pcm: bytes, carry: list[int]) -> bytes:
    """16 kHz -> 8 kHz s16le by a 3-tap [1,2,1]/4 low-pass and decimation.

    `carry` keeps the previous odd sample across calls."""
    n = len(pcm) // 2
    s = struct.unpack(f"<{n}h", pcm[:2 * n])
    out = []
    prev = carry[0] if carry else 0
    for i in range(0, n - 1, 2):
        out.append((prev + 2 * s[i] + s[i + 1]) >> 2)
        prev = s[i + 1]
    if carry:
        carry[0] = prev
    else:
        carry.append(prev)
    return struct.pack(f"<{len(out)}h", *out)


def _gain(pcm: bytes, gain_db: float) -> bytes:
    if not gain_db:
        return pcm
    k = 10 ** (gain_db / 20)
    n = len(pcm) // 2
    return struct.pack(f"<{n}h", *(max(-32768, min(32767, int(x * k)))
                                   for x in struct.unpack(f"<{n}h", pcm[:2 * n])))


class G711AEncoder:
    """Pure-Python fallback: 16 kHz s16le in, 160-byte A-law frames out."""

    codec = G711A

    def __init__(self, on_frame: Callable[[bytes], None], gain_db: float = 0.0) -> None:
        self.on_frame = on_frame
        self.gain_db = gain_db
        self._carry: list[int] = []
        self._buf = bytearray()
        self._odd = b""

    async def start(self) -> bool:
        return True

    async def feed(self, pcm: bytes) -> None:
        pcm = self._odd + pcm
        cut = len(pcm) - len(pcm) % 4
        pcm, self._odd = pcm[:cut], pcm[cut:]
        self._buf += alaw_encode(downsample_2(_gain(pcm, self.gain_db), self._carry))
        size = G711A.samples_per_frame
        while len(self._buf) >= size:
            self.on_frame(bytes(self._buf[:size]))
            del self._buf[:size]

    async def close(self) -> None:
        if self._buf:
            self.on_frame(bytes(self._buf).ljust(G711A.samples_per_frame, b"\xd5"))
            self._buf.clear()


AMR_HEADER = b"#!AMR\n"
AMR_FRAME_BYTES = (13, 14, 16, 18, 20, 21, 27, 32, 6, 0, 0, 0, 0, 0, 0, 1)  # incl. the TOC byte


class FfmpegEncoder:
    """AAC (ADTS) or AMR-NB through a long-lived ffmpeg, one frame per callback.

    Input is s16le mono 16 kHz. The AAC encoder is ffmpeg's native one (the
    recorder's static 7.0.2 has it); AMR needs libopencore_amrnb, which the
    static build usually has but is checked at start (`await start()` returns
    False when ffmpeg cannot run)."""

    def __init__(self, codec: TalkCodec, ffmpeg: str, on_frame: Callable[[bytes], None], gain_db: float = 0.0,
                 bitrate: str | None = None) -> None:
        if codec.audio_type not in (AAC.audio_type, AMR.audio_type):
            raise ValueError("ffmpeg encoder does aac or amr")
        self.codec = codec
        self.ffmpeg = ffmpeg
        self.on_frame = on_frame
        self.gain_db = gain_db
        self.is_aac = codec.audio_type == AAC.audio_type
        self.bitrate = bitrate or ("32k" if self.is_aac else "12.2k")
        self.proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self.frames = 0
        self.error = ""

    def args(self) -> list[str]:
        a = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
             "-f", "s16le", "-ar", str(INPUT_RATE), "-ac", "1", "-i", "pipe:0"]
        if self.gain_db:
            a += ["-af", f"volume={self.gain_db}dB"]
        a += ["-ar", str(self.codec.sample_rate), "-ac", "1"]
        if self.is_aac:
            a += ["-c:a", "aac", "-profile:a", "aac_low", "-b:a", self.bitrate, "-f", "adts"]
        else:
            a += ["-c:a", "libopencore_amrnb", "-b:a", self.bitrate, "-f", "amr"]
        return a + ["-flush_packets", "1", "pipe:1"]

    async def start(self) -> bool:
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *self.args(), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
        except OSError as e:
            self.error = str(e)
            return False
        self._reader = asyncio.ensure_future(self._read())
        return True

    async def feed(self, pcm: bytes) -> None:
        p = self.proc
        if p is None or p.returncode is not None or p.stdin.is_closing():
            raise RuntimeError(f"talk encoder is not running {self.error}".strip())
        p.stdin.write(pcm)
        await p.stdin.drain()

    async def _read(self) -> None:
        out = self.proc.stdout
        try:
            if self.is_aac:
                while True:
                    head = await out.readexactly(7)
                    if head[0] != 0xFF or head[1] & 0xF6 != 0xF0:
                        raise ValueError("lost ADTS sync")
                    size = (head[3] & 3) << 11 | head[4] << 3 | head[5] >> 5
                    if size < 7:
                        raise ValueError("bad ADTS length")
                    self.frames += 1
                    self.on_frame(head + await out.readexactly(size - 7))
            else:
                if await out.readexactly(len(AMR_HEADER)) != AMR_HEADER:
                    raise ValueError("no AMR header")
                while True:
                    toc = await out.readexactly(1)
                    size = AMR_FRAME_BYTES[(toc[0] >> 3) & 15]
                    if not size:
                        raise ValueError("bad AMR frame type")
                    self.frames += 1
                    self.on_frame(toc + await out.readexactly(size - 1))
        except asyncio.IncompleteReadError:
            pass
        except (ValueError, ConnectionError) as e:
            self.error = str(e)
            _LOGGER.warning("talk encoder output unreadable: %s", e)
        finally:
            if self.proc and self.proc.stderr and not self.error:
                try:
                    err = await asyncio.wait_for(self.proc.stderr.read(400), 0.5)
                    self.error = err.decode(errors="replace").strip()
                except (asyncio.TimeoutError, ValueError):
                    pass

    async def close(self, timeout: float = 3.0) -> None:
        """Flush: close stdin so ffmpeg emits the tail, read it, then reap."""
        p = self.proc
        if p is None:
            return
        try:
            if p.stdin and not p.stdin.is_closing():
                p.stdin.close()
            if self._reader:
                await asyncio.wait_for(asyncio.shield(self._reader), timeout)
        except (asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            if self._reader and not self._reader.done():
                self._reader.cancel()
            if p.returncode is None:
                try:
                    p.kill()
                except ProcessLookupError:
                    pass
            await p.wait()


def make_encoder(codec: TalkCodec, on_frame: Callable[[bytes], None], ffmpeg: str | None = None,
                 gain_db: float = 0.0):
    if codec.audio_type == G711A.audio_type:
        return G711AEncoder(on_frame, gain_db)
    return FfmpegEncoder(codec, ffmpeg or os.environ.get("FFMPEG", "ffmpeg"), on_frame, gain_db)


# --------------------------------------------------------------------- session

@dataclass
class TalkStats:
    frames_in: int = 0
    frames_sent: int = 0
    frames_dropped: int = 0
    blocks: int = 0
    records: int = 0
    bytes_sent: int = 0
    pcm_bytes: int = 0
    underruns: int = 0
    ack_on: int | None = None      # result code of the start command, None = no answer yet
    ack_off: int | None = None
    talkers: int | None = None     # last built-in 0x31 the camera sent

    def as_dict(self) -> dict:
        return dict(self.__dict__)


class TalkSession:
    """Encode PCM and pace it out as talk-back records on one live call.

    `send_av(record)` and `send_user(record)` take finished records (the KCP
    channels' `send`). Feed raw s16le mono 16 kHz with `await feed(pcm)`; the
    pump sends one audio block per encoded frame in real time, at most `lead_s`
    ahead, so a 1-second chunk from the browser does not land as a burst.
    """

    def __init__(self, send_av: Callable[[bytes], None], send_user: Callable[[bytes], None], key, *,
                 codec: TalkCodec = AAC, ffmpeg: str | None = None, gain_db: float = 0.0,
                 max_body: int = DEFAULT_MAX_BODY, lead_s: float = 0.25, max_backlog_s: float = 4.0,
                 send_info: bool = True, send_command: bool = True,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 encoder=None) -> None:
        self.send_av = send_av
        self.send_user = send_user
        self.key = key
        self.codec = codec
        self.max_body = max_body
        self.lead_s = lead_s
        self.max_backlog = max(1, int(max_backlog_s * 1_000_000 / codec.frame_us))
        self.send_info = send_info
        self.send_command = send_command
        self.clock = clock
        self.sleep = sleep
        self.stats = TalkStats()
        self.encoder = encoder or make_encoder(codec, self._on_frame, ffmpeg, gain_db)
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._pump: asyncio.Task | None = None
        self._t0 = 0.0
        self._t_next: float | None = None
        self._base_us = 0
        self.msg_on = 0
        self.msg_off = 0
        self.started = self.stopped = False

    # -- lifecycle
    async def start(self) -> None:
        if self.started:
            raise RuntimeError("talk session already started")
        if not await self.encoder.start():
            raise RuntimeError(f"talk encoder failed to start: {getattr(self.encoder, 'error', '')}")
        self.started = True
        self._t0 = self.clock()
        self._base_us = int(self._t0 * 1_000_000)
        if self.send_command:
            self.msg_on = new_msg_id()
            self.send_user(user_record(build_talk_command(True, self.msg_on), self.key))
        if self.send_info:
            self._send_stream(build_info_header(self.codec))
        self._pump = asyncio.ensure_future(self._run())
        _LOGGER.info("talk started: %s %d Hz, %d samples/frame, msg id %d", self.codec.name,
                     self.codec.sample_rate, self.codec.samples_per_frame, self.msg_on)

    async def feed(self, pcm: bytes) -> None:
        if not self.started or self.stopped:
            raise RuntimeError("talk session is not running")
        if len(pcm) % 2:
            raise ValueError("PCM must be whole s16le samples")
        self.stats.pcm_bytes += len(pcm)
        await self.encoder.feed(pcm)

    async def stop(self, flush_timeout: float = 6.0) -> None:
        """Flush the encoder, let the pump play out what is queued, say stop."""
        if not self.started or self.stopped:
            return
        self.stopped = True
        try:
            await self.encoder.close()
        finally:
            self._queue.put_nowait(None)
            if self._pump:
                try:
                    await asyncio.wait_for(asyncio.shield(self._pump), flush_timeout)
                except asyncio.TimeoutError:
                    self._pump.cancel()
            if self.send_command:
                self.msg_off = new_msg_id()
                try:
                    self.send_user(user_record(build_talk_command(False, self.msg_off), self.key))
                except Exception as e:  # the call may be gone already
                    _LOGGER.debug("talk stop command not sent: %s", e)
            _LOGGER.info("talk stopped: %s", self.stats.as_dict())

    async def abort(self) -> None:
        """The call went away: drop everything, send nothing."""
        self.stopped = True
        if self._pump:
            self._pump.cancel()
        enc = self.encoder
        if isinstance(enc, FfmpegEncoder):
            await enc.close(timeout=0.2)

    # -- camera answers
    def on_user_data(self, body: bytes) -> bool:
        """Feed every decrypted TLV_USER body; True when it was about talk."""
        pkt = parse_user_packet(body)
        if pkt is None or pkt.domain != DOMAIN_BUILTIN:
            return False
        if pkt.cmd == CMD_TALKERS and pkt.payload:
            self.stats.talkers = pkt.payload[0]
            _LOGGER.info("camera reports %d talker(s)", pkt.payload[0])
            return True
        if pkt.msg_id and pkt.msg_id in (self.msg_on, self.msg_off):
            code = response_code(pkt.payload)
            if pkt.msg_id == self.msg_on:
                self.stats.ack_on = code
            else:
                self.stats.ack_off = code
            _LOGGER.info("camera answered talk %s: code %d (type %d cmd 0x%02x, %s)",
                         "on" if pkt.msg_id == self.msg_on else "off", code, pkt.type, pkt.cmd, pkt.payload.hex())
            return True
        return False

    # -- internals
    def _on_frame(self, frame: bytes) -> None:
        self.stats.frames_in += 1
        if self._queue.qsize() >= self.max_backlog:
            self._queue.get_nowait()
            self.stats.frames_dropped += 1
        self._queue.put_nowait(frame)

    def _send_stream(self, data: bytes) -> None:
        for rec in av_records(data, self.key, self.max_body):
            self.send_av(rec)
            self.stats.records += 1
            self.stats.bytes_sent += len(rec)

    async def _run(self) -> None:
        step = self.codec.frame_us / 1_000_000
        while True:
            frame = await self._queue.get()
            if frame is None:
                return
            now = self.clock()
            if self._t_next is None:
                self._t_next = now
            elif self._t_next < now - step:
                self.stats.underruns += 1
                self._t_next = now
            wait = self._t_next - self.lead_s - now
            if wait > 0:
                await self.sleep(wait)
            apts = self._base_us + round((self._t_next - self._t0) * 1_000_000)
            try:
                self._send_stream(build_audio_block([frame], apts))
            except Exception as e:
                _LOGGER.warning("talk send failed: %s", e)
                return
            self.stats.blocks += 1
            self.stats.frames_sent += 1
            self._t_next += step


# --------------------------------------------------------------------- manager

class TalkBusy(Exception):
    """Somebody else is talking on that camera (HTTP 409)."""


class TalkGone(Exception):
    """Unknown, finished or timed-out session (HTTP 404)."""


@dataclass
class _Entry:
    sid: str
    talk: TalkSession
    call: object
    last: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class TalkManager:
    """One talker per camera, auto-stop after `idle_s` without chunks.

    `factory(call)` builds an unstarted TalkSession for a live call; the
    recorder passes the call it currently holds for the camera, and a reaper
    loop (`await run()`) stops idle sessions and ones whose call changed."""

    def __init__(self, idle_s: float = 5.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.idle_s = idle_s
        self.clock = clock
        self.active: dict[int, _Entry] = {}

    def busy(self, cam: int) -> bool:
        e = self.active.get(cam)
        return bool(e and self.clock() - e.last <= self.idle_s)

    async def start(self, cam: int, call, factory: Callable[[object], TalkSession]) -> str:
        old = self.active.get(cam)
        if old:
            if self.clock() - old.last <= self.idle_s and old.call is call:
                raise TalkBusy(cam)
            await self._end(cam, old, abort=old.call is not call)
        talk = factory(call)
        await talk.start()
        sid = secrets.token_urlsafe(12)
        self.active[cam] = _Entry(sid, talk, call, self.clock())
        return sid

    def _get(self, cam: int, sid: str) -> _Entry:
        e = self.active.get(cam)
        if not e or not secrets.compare_digest(e.sid, sid or ""):
            raise TalkGone(cam)
        return e

    async def chunk(self, cam: int, sid: str, pcm: bytes, call=None) -> TalkStats:
        e = self._get(cam, sid)
        if call is not None and call is not e.call:
            await self._end(cam, e, abort=True)
            raise TalkGone(cam)
        async with e.lock:
            e.last = self.clock()
            await e.talk.feed(pcm)
        return e.talk.stats

    async def stop(self, cam: int, sid: str) -> TalkStats:
        e = self._get(cam, sid)
        await self._end(cam, e)
        return e.talk.stats

    async def _end(self, cam: int, e: _Entry, abort: bool = False) -> None:
        if self.active.get(cam) is e:
            del self.active[cam]
        if abort:
            await e.talk.abort()
        else:
            await e.talk.stop()

    def on_user_data(self, call, body: bytes) -> None:
        for e in list(self.active.values()):
            if e.call is call:
                e.talk.on_user_data(body)

    async def reap(self, current_call: Callable[[int], object]) -> None:
        for cam, e in list(self.active.items()):
            if current_call(cam) is not e.call:
                _LOGGER.info("talk on %s ended: camera call changed", cam)
                await self._end(cam, e, abort=True)
            elif self.clock() - e.last > self.idle_s:
                _LOGGER.info("talk on %s ended: no audio for %.0f s", cam, self.idle_s)
                await self._end(cam, e)

    async def run(self, current_call: Callable[[int], object], every_s: float = 1.0) -> None:
        while True:
            await asyncio.sleep(every_s)
            try:
                await self.reap(current_call)
            except Exception:
                _LOGGER.exception("talk reaper")

    async def close(self) -> None:
        for cam, e in list(self.active.items()):
            await self._end(cam, e)
