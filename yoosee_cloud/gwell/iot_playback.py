from __future__ import annotations

import struct
from dataclasses import dataclass

CMD_STREAM_BEGIN = 4
CMD_LIST = 16
CMD_END_OF_FILE = 17
CMD_DATE_LIST = 18
CMD_ERROR = 0xFF
CMD_NAMES = {CMD_STREAM_BEGIN: "file begins", CMD_LIST: "recording list", CMD_END_OF_FILE: "end of file",
             CMD_DATE_LIST: "day list", CMD_ERROR: "error"}

LIST_VERSION = 3
PER_PAGE = {CMD_LIST: 80, CMD_DATE_LIST: 1000}
LAST_PACKAGE = 0xFFFFFFFF
PASSTHROUGH_FLAGS = 2
NORMAL_SPEED = 1000

MSG = struct.Struct("<BBHI")
PLAYBACK_PARAM = struct.Struct("<BQQHI9x")
LIST_REQ = struct.Struct("<BQQII17xB")
LIST_HEAD = struct.Struct("<BIIIIQB")
LIST_ITEMS = {2: struct.Struct("<IIB"), 3: struct.Struct("<QIB")}
TYPE_LEN = 17
PASSTHROUGH = struct.Struct("<IQQIH2x")
_M64 = 0xFFFFFFFFFFFFFFFF


@dataclass(frozen=True)
class Message:
    cmd: int
    msg_id: int
    payload: bytes


@dataclass(frozen=True)
class Record:
    start_ms: int
    duration_ms: int
    rec_type: str


@dataclass(frozen=True)
class RecordPage:
    page: int
    total_pages: int
    pkg_index: int
    records: list[Record]


@dataclass(frozen=True)
class Passthrough:
    dst: int
    src: int
    msg_id: int
    message: bytes


def _need(data: bytes, size: int, what: str) -> None:
    if len(data) < size:
        raise ValueError(f"truncated {what}")


def build_msg(cmd: int, msg_id: int, payload: bytes) -> bytes:
    return MSG.pack(0, cmd, 0, msg_id) + payload


def parse_msg(data: bytes) -> Message:
    _need(data, MSG.size, "builtin message")
    _, cmd, _, msg_id = MSG.unpack_from(data)
    return Message(cmd, msg_id, bytes(data[MSG.size:]))


def build_playback_param(file_ms: int, play_ms: int) -> bytes:
    return PLAYBACK_PARAM.pack(0, play_ms, file_ms, 0, NORMAL_SPEED)


def build_list_request(cmd: int, start_ms: int, end_ms: int, page: int) -> bytes:
    return LIST_REQ.pack(LIST_VERSION, start_ms, end_ms, PER_PAGE[cmd], page, 1)


def parse_list(payload: bytes) -> RecordPage:
    _need(payload, LIST_HEAD.size, "record list")
    version, pkg, page, total, count, base, ntypes = LIST_HEAD.unpack_from(payload)
    item = LIST_ITEMS.get(version)
    if item is None:
        raise ValueError(f"record list version {version}")
    o = LIST_HEAD.size + TYPE_LEN * ntypes
    _need(payload, o + count * item.size, "record list")
    types = [payload[i:i + TYPE_LEN].split(b"\0", 1)[0].decode("utf-8", "replace")
             for i in range(LIST_HEAD.size, o, TYPE_LEN)]
    records = [Record(base + offset, duration, types[t] if t < ntypes else "")
               for offset, duration, t in item.iter_unpack(payload[o:o + count * item.size])]
    return RecordPage(page, total, pkg, records)


def build_passthrough_body(device_id: int, tid: int, msg_id: int, message: bytes) -> bytes:
    return PASSTHROUGH.pack(PASSTHROUGH_FLAGS, device_id & _M64, tid & _M64, msg_id, len(message)) + message


def parse_passthrough(body: bytes) -> Passthrough | None:
    _need(body, PASSTHROUGH.size, "passthrough")
    flags, dst, src, msg_id, length = PASSTHROUGH.unpack_from(body)
    if flags & 1:
        return None
    _need(body, PASSTHROUGH.size + length, "passthrough")
    return Passthrough(dst, src, msg_id, bytes(body[PASSTHROUGH.size:PASSTHROUGH.size + length]))


def build_receipt_body(msg: Passthrough) -> bytes:
    return PASSTHROUGH.pack(0, msg.src, msg.dst, msg.msg_id, 0)
