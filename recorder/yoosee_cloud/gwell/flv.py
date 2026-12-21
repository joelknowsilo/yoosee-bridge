from __future__ import annotations

import struct
from collections.abc import Iterator

from .audio import AAC_CONFIG
from .av import VideoUnit
from .fmp4 import PARAMETER_SETS, TIMESCALE, VideoMuxer, avc_config, hevc_config, video_dimensions

FILE_HEADER = b"FLV\x01\x01\x00\x00\x00\x09" + bytes(4)
FILE_HEADER_AV = b"FLV\x01\x05\x00\x00\x00\x09" + bytes(4)
TAG_AUDIO = 8
TAG_VIDEO = 9
TAG_SCRIPT = 18
CODEC_H264 = 7
CODEC_HEVC = b"hvc1"
EX_HEADER = 0x80
EX_SEQUENCE_START = 0
EX_CODED_FRAMES_X = 3
CODEC_AAC = 10
AAC_HEAD = 0xAF


def tag(kind: int, ts_ms: int, body: bytes) -> bytes:
    ts = ts_ms & 0xFFFFFFFF
    return (bytes((kind,)) + len(body).to_bytes(3, "big") + (ts & 0xFFFFFF).to_bytes(3, "big") + bytes((ts >> 24,))
            + bytes(3) + body + struct.pack(">I", 11 + len(body)))


def _amf_str(s: str) -> bytes:
    b = s.encode()
    return struct.pack(">H", len(b)) + b


def metadata(width: int, height: int, codec: int, audio: bool = False) -> bytes:
    props = {"videocodecid": float(codec), "width": float(width), "height": float(height)}
    if audio:
        props["audiocodecid"] = float(CODEC_AAC)
    body = (b"\x02" + _amf_str("onMetaData") + b"\x08" + struct.pack(">I", len(props))
            + b"".join(_amf_str(k) + b"\x00" + struct.pack(">d", v) for k, v in props.items()) + b"\x00\x00\x09")
    return tag(TAG_SCRIPT, 0, body)


class FlvMuxer(VideoMuxer):

    def __init__(self) -> None:
        super().__init__()
        self.audio = False
        self.head: bytes | None = None

    def feed(self, unit: VideoUnit) -> Iterator[tuple[bytes, bool | None]]:
        if unit.codec not in PARAMETER_SETS:
            self.unsupported = unit.codec
            return
        params, body = self._split(unit)
        if self.params is None and not (unit.keyframe and params):
            return
        hevc = unit.codec == "hevc"
        if hevc and not body:
            return
        ts = self._dts(unit.pts) * 1000 // TIMESCALE
        if params and params != self.params:
            self.params = params
            if hevc:
                codec = int.from_bytes(CODEC_HEVC, "big")
                config = bytes((EX_HEADER | 0x10 | EX_SEQUENCE_START,)) + CODEC_HEVC + hevc_config(params)
            else:
                codec = CODEC_H264
                config = bytes((0x10 | CODEC_H264, 0, 0, 0, 0)) + avc_config(*params)
            seq = tag(TAG_VIDEO, ts, config)
            first = self.head is None
            self.head = ((FILE_HEADER_AV if self.audio else FILE_HEADER) + metadata(*video_dimensions(params), codec, self.audio)
                         + seq + (tag(TAG_AUDIO, ts, bytes((AAC_HEAD, 0)) + AAC_CONFIG) if self.audio else b""))
            yield (self.head if first else seq), None
        if body:
            frame = 0x10 if unit.keyframe else 0x20
            head = bytes((EX_HEADER | frame | EX_CODED_FRAMES_X,)) + CODEC_HEVC if hevc else bytes((frame | CODEC_H264, 1, 0, 0, 0))
            yield tag(TAG_VIDEO, ts, head + body), unit.keyframe

    def feed_audio(self, pts_us: int, aac: bytes) -> bytes | None:
        if not self.audio or self.head is None or pts_us < self._origin_us:
            return None
        return tag(TAG_AUDIO, (pts_us - self._origin_us + self._shift_us) // 1000, bytes((AAC_HEAD, 1)) + aac)
