from __future__ import annotations

import struct
from dataclasses import dataclass

from .av import MAGIC as V1_MAGIC
from .av import AudioUnit, VideoUnit, is_keyframe
from .crypto import RC5
from .iot_playback import MSG, Message, parse_msg
from .mtp import (  # re-exported: the PTZ constants belong with this module
    CHANNEL_PTZ, PTZ_DOWN, PTZ_LEFT, PTZ_OPTIONS, PTZ_RIGHT, PTZ_UP,
    build_ptz, build_user_data, build_user_data_record, build_record,
    parse_user_data, user_data_flag, USER_DATA_MAGIC,
)


MTP_MAGIC = b"\xc0"
MTP_CONTROL = 0x80
MTP_DIRECT = 0x10
MTP_RELAY = 0x20
METER = struct.Struct("<BBHIIQQIQQIIQBBHI")
METER_LEN = 0x44
METER_REQUEST = 1
METER_ACK = 2
METER_HAS_STREAM = 8
ROUTE_RELAY = 0
ROUTE_LAN = 4

TLV_USER = 2
TLV_CONTROL = 3
TLV_AV = 4
CMD_INIT = 1
CMD_ACCEPT = 2
CMD_REJECT = 3
CMD_CLOSE = 4
CMD_START = 6
CONTROL = struct.Struct("<5I32s6xHHH8x")
CONTROL_FLAGS = 1

VIDEO_CODECS = {1: "h264", 5: "hevc"}
AUDIO_CODECS = {0: "pcm", 1: "alaw", 2: "mulaw", 3: "g726", 4: "aac", 5: "amr", 6: "adpcm", 7: "opus"}
MAX_FRAME = 4 << 20
MAX_FRAGMENTS = 8


def live_param() -> bytes:
    return b"\x02" + bytes(0x16) + struct.pack("<H", 0x36DB) + bytes(7)


def _mtp_check(payload: bytes) -> int:
    value = 0
    for i, (word,) in enumerate(struct.iter_unpack("<H", payload[:24])):
        value ^= (word << i | word >> (16 - i)) & 0xFFFF
    return value


def build_mtp(payload: bytes, kind: int, dest: int | None = None) -> bytes:
    inner = (b"" if dest is None else struct.pack("<Q", dest)) + payload
    size = 6 + len(inner)
    length = size & 7 | size >> 3 << 8
    return struct.pack("<cBHH", MTP_MAGIC, kind, length, _mtp_check(inner) ^ length) + inner


def parse_mtp(data: bytes) -> tuple[int, bytes]:
    if len(data) < 6 or data[:1] != MTP_MAGIC:
        raise ValueError("not an MTP frame")
    size, start = data[2] & 7 | data[3] << 3, 14 if data[1] & 0x60 else 6
    if not start + 24 <= size <= len(data):
        raise ValueError("bad MTP length")
    return data[1], data[start:size]


def mtp_link(data: bytes) -> int | None:
    try:
        kind, payload = parse_mtp(data)
    except ValueError:
        return None
    return struct.unpack_from("<I", payload, 4 if kind & MTP_CONTROL else 0)[0] & 0x7FFFFFFF


def build_meter(link_id: int, src: int, dst: int, round_: int, clock_ms: int, route: int, stream_id: int, live: bool) -> bytes:
    return METER.pack(0, METER_REQUEST, METER_LEN, link_id, METER_HAS_STREAM, src, dst, round_, clock_ms, 0, route,
                      METER.size, 0, 2, 2 if live else 1, 0, stream_id)


def meter_ack(request: bytes) -> bytes:
    _, _, _, link, _, src, dst, round_, clock, _, route, size, *_ = METER.unpack(request[:METER.size].ljust(METER.size, b"\0"))
    size = min(max(size, METER_LEN), len(request))
    return METER.pack(0, METER_ACK, METER_LEN, link, 0, dst, src, round_, clock, 0, route, size, 0, 2, 0, 0,
                      0)[:size].ljust(size, b"\0")


def build_control(stream_id: int, command: int, conn_type: int, param: bytes) -> bytes:
    return struct.pack("<BBH", TLV_CONTROL, 2 if command == CMD_INIT else 0, 4 + CONTROL.size) + CONTROL.pack(
        stream_id, command, 0, conn_type, 1, param, 0, CONTROL_FLAGS, 0)


def build_kick(key: RC5) -> bytes:
    return struct.pack("<BBH", TLV_AV, 2, 32) + key.encrypt_ecb(bytes(28))


def build_ptz_record(option: int, key: RC5, nonce: int) -> bytes:
    """A user-data block as this protocol frames it: a TLV_USER record whose
    body is encrypted with the call's MTP key, the same way build_kick does."""
    body = key.encrypt_ecb(build_ptz(option))
    return struct.pack("<BBH", TLV_USER, user_data_flag(nonce), 4 + len(body)) + body


class RecordReader:

    def __init__(self, key: RC5) -> None:
        self._key = key
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        self._buf += data
        out = []
        while len(self._buf) >= 4:
            kind, _, size = struct.unpack_from("<BBH", self._buf)
            if size < 4:
                raise ValueError("bad IoTVideo record length")
            if len(self._buf) < size:
                break
            body = bytes(self._buf[4:size])
            del self._buf[:size]
            out.append((kind, self._key.decrypt_ecb(body) if kind in (TLV_USER, TLV_AV) else body))
        return out


@dataclass(frozen=True)
class StreamFormat:
    video: str | None
    audio: str | None
    detail: str


def _codec(table: dict[int, str], value: int) -> str:
    return table.get(value, f"codec {value}")


class MediaParser:

    def __init__(self) -> None:
        self._buf = bytearray()
        self._version = 0
        self._video = "h264"
        self._fragments: dict[int, bytearray] = {}
        self.skipped = 0

    @property
    def version(self) -> int:
        return self._version

    def feed(self, data: bytes) -> list[VideoUnit | AudioUnit | StreamFormat | Message]:
        self._buf += data
        if not self._version and len(self._buf) >= 4:
            self._version = 1 if self._buf[:4] == V1_MAGIC else 2
        out: list = []
        pos = 0
        step = self._v1 if self._version == 1 else self._v2
        while len(self._buf) - pos >= 8:
            size = step(pos, out)
            if size is None:
                break
            if not size:
                self.skipped += 1
            pos += size or 1
        del self._buf[:pos]
        return out

    def _format(self, video: int | None, audio: int | None, detail: str) -> StreamFormat:
        fmt = StreamFormat(None if video is None else _codec(VIDEO_CODECS, video),
                           None if audio is None else _codec(AUDIO_CODECS, audio), detail)
        self._video = fmt.video or self._video
        return fmt

    def _picture(self, pts: int, data: bytes) -> VideoUnit:
        return VideoUnit(pts, data, is_keyframe(data, self._video), self._video)

    def _message(self, data: bytes, out: list) -> None:
        if len(data) >= MSG.size:
            out.append(parse_msg(data))

    def _v1(self, p: int, out: list) -> int | None:
        b, left = self._buf, len(self._buf) - p
        kind = b[p + 5]
        if b[p:p + 4] != V1_MAGIC or b[p + 4] > 15 or kind > 5:
            return 0
        head = 8 if kind == 2 else 28
        if left < head:
            return None
        count = struct.unpack_from("<H", b, p + 6)[0]
        if kind in (1, 5):
            if kind == 1:
                rate, samples, video, fps, width, height = struct.unpack_from("<IHBBH2xI", b, p + 12)
                out.append(self._format(video, b[p + 8], f"{width}x{height} {fps} fps, audio {rate} Hz {samples}"))
            return head
        if kind in (2, 3, 4):
            if left < head + count:
                return None
            if kind != 4:
                self._message(bytes(b[p + head:p + head + count]), out)
            return head + count
        size, pts, audio_pts = struct.unpack_from("<IQQ", b, p + 8)
        if size > MAX_FRAME:
            return 0
        if left < head + 2 * count:
            return None
        lengths = struct.unpack_from(f"<{count}H", b, p + head)
        total = head + 2 * count + sum(lengths) + size
        if left < total:
            return None
        o, frames = p + head + 2 * count, []
        for length in lengths:
            frames.append(bytes(b[o:o + length]))
            o += length
        if frames:
            out.append(AudioUnit(audio_pts, tuple(frames)))
        if size:
            out.append(self._picture(pts, bytes(b[o:o + size])))
        return total

    def _v2(self, p: int, out: list) -> int | None:
        kind, size = struct.unpack_from("<H2xI", self._buf, p)
        if kind & 0xFF80 != 0x80 or not 0 < size <= MAX_FRAME or kind not in (0x80, 0x81, 0x82, 0x83, 0xF0, 0xF1, 0xF2, 0xF3):
            return 0
        if len(self._buf) - p < 8 + size:
            return None
        self._v2_frame(bytes(self._buf[p:p + 8 + size]), out)
        return 8 + size

    def _v2_frame(self, b: bytes, out: list) -> None:
        kind = b[0]
        if kind >= 0xF0:
            self._fragment(kind, b, out)
        elif kind == 0x81:
            self._v2_format(b, out)
        elif kind == 0x82:
            self._message(b[8:], out)
        elif kind == 0x80 and len(b) >= 24 and b[10] <= 1:
            pts = struct.unpack_from("<Q", b, 16)[0]
            if b[8] & 1:
                o = 24
                for _ in range(b[11] & 15):
                    if o + 8 > len(b):
                        return
                    length, delta = struct.unpack_from("<HI", b, o)
                    out.append(AudioUnit(pts + delta, (b[o + 8:o + 8 + length],)))
                    o += 8 + length
            elif b[8] & 2:
                out.append(self._picture(pts, b[24:]))

    def _v2_format(self, b: bytes, out: list) -> None:
        video = audio = None
        detail = []
        for o in range(10, min(len(b) - 19, 10 + 20 * b[9]), 20):
            if b[o + 2] > 1:
                continue
            if b[o + 1] == 1:
                video = b[o + 12]
                detail.append("%dx%d %.0f fps" % struct.unpack_from("<HHf", b, o + 4))
            elif b[o + 1] == 2:
                audio = b[o + 12]
                detail.append("audio %d Hz %d" % struct.unpack_from("<IH", b, o + 4))
        out.append(self._format(video, audio, ", ".join(detail)))

    def _fragment(self, kind: int, b: bytes, out: list) -> None:
        if len(b) < 20:
            return
        fid = struct.unpack_from("<I", b, 8)[0]
        if kind == 0xF0:
            if len(self._fragments) >= MAX_FRAGMENTS:
                self._fragments.clear()
            self._fragments[fid] = bytearray(b[20:])
        elif kind == 0xF3:
            self._fragments.pop(fid, None)
        elif (whole := self._fragments.get(fid)) is not None:
            whole += b[20:]
            if len(whole) > MAX_FRAME:
                del self._fragments[fid]
            elif kind == 0xF2:
                del self._fragments[fid]
                if len(whole) > 8 and whole[0] < 0xF0 and struct.unpack_from("<I", whole, 4)[0] == len(whole) - 8:
                    self._v2_frame(bytes(whole), out)
