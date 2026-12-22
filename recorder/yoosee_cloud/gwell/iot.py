from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import struct
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .cloud import material_hash
from . import qlz
from .crypto import GUTE_BASE_KEY, RC5

MAGIC = 0x7F
MAGIC_SESSION = 0x7E
HEADER_LEN = 0x18
FT_DETECT = 0x01
FT_KICKOFF = 0x0A
FT_CERTIFY = 0x0C
FT_LIST = 0x15
FT_HEARTBEAT = 0xA0
FT_CALL_ROUTES = 0xA3
FT_CALLING = 0xA4
FT_CALL_ERROR = 0xA5
FT_INIT_INFO = 0xA6
FT_INNER = 0xB9
FT_RECEIPT = 0xBA
# thing model ("GDM" in the SDK): read a leaf, run an Action, write a
# ProWritable, and the camera's own reports of changed state
FT_MODEL_REPORT = 0xAA
FT_MODEL_ACTION = 0xAC
FT_MODEL_WRITE = 0xAE
FT_MODEL_GET = 0xB7

OPT_COMPRESSED = 1
OPT_STATIC = 1 << 16
OPT_SESSION = 2 << 16
OPT_NEED_ACK = 1 << 18
OPT_NEED_RESP = 2 << 18
OPT_ACK = 1 << 20
OPT_RESP = 1 << 21
OPT_AUTH = 1 << 22
OPT_TIME = 1 << 24
AUTH_LEN = 0x50
TIME_LEN = 0x10

LIST_HOST = "list.iotvideo.cloudlinks.cn"
LIST_PORT = 51701
LIST_ENTRY_LEN = 0x24
DEVICE_ENTRY_LEN = 0x1C
MAX_DEVICE_ID_G = 1 << 32
MTU = 0x408
APP_VERSION = 0x002E062F
INIT_CAPS = 0x28100000
INIT_TAIL = bytes.fromhex("010000008008")
NAT_UNKNOWN = 4
CALL_FLAGS = 0x0581
CALL_LIVE = 1
CALL_PLAYBACK = 2
PLAYBACK_DEFINITION = 0x40
INNER_HANGUP = 0
INNER_ENDINGS = (0, 2, 3, 4, 9)
HANGUP_CODE = 0x4E22
RELAY_TCP = 4
RELAY_MAX = 16

_M = 0xFFFFFFFF
_M64 = 0xFFFFFFFFFFFFFFFF
_BASE = RC5(GUTE_BASE_KEY)


@dataclass(frozen=True)
class Frame:
    magic: int
    type: int
    peer_id: int
    seq: int
    ref: int
    opt: int
    body: bytes

    @property
    def needs_ack(self) -> bool:
        return not self.opt & OPT_ACK and bool(self.opt & OPT_NEED_ACK)


@dataclass(frozen=True)
class Server:
    ip: str
    srv_id: int
    ports: tuple[int, ...]


@dataclass(frozen=True)
class Device:
    device_id: int
    online: bool
    status: int
    srv_id: int
    tid: bytes


@dataclass(frozen=True)
class CallRoutes:
    link_id: int
    lan: tuple[str, int]
    relays: tuple[tuple[str, int], ...]
    flags: int
    udp: int
    tcp: int


def is_iot_device(device_id: int) -> bool:
    return device_id < 0 or device_id > MAX_DEVICE_ID_G


def term_id(access_id: str) -> int:
    return int(access_id) & _M64


def _sealed_len(frame: bytes) -> int:
    length, opt = struct.unpack_from("<H", frame, 2)[0], struct.unpack_from("<I", frame, 0x14)[0]
    return length - HEADER_LEN - (AUTH_LEN if opt & OPT_AUTH else 0) - (TIME_LEN if opt & OPT_TIME else 0)


def _checksum(plain: bytes) -> int:
    w = struct.unpack_from("<6I", plain, 0)
    value = (w[5] & 0xFFFFFF) ^ w[0] ^ w[1] ^ w[2] ^ w[3]
    for (word,) in struct.iter_unpack("<I", plain[HEADER_LEN:HEADER_LEN + _sealed_len(plain) // 4 * 4]):
        value ^= word
    return value


def _xor_id(f: bytearray) -> None:
    for i in range(8):
        f[4 + i] ^= f[0x0C + i]


def _frame_key(f: bytes, session_key: RC5 | None) -> RC5:
    if f[0x16] & 3 == 1:
        return RC5(bytes(f[:4]) + bytes(f[0x14:0x17]) + b"\0")
    if session_key is None:
        raise ValueError("IoTVideo frame needs a session key")
    return session_key


def _plain(magic: int, ftype: int, peer_id: int, seq: int, opt: int, body: bytes) -> bytearray:
    f = bytearray(struct.pack("<BBHQIII", magic, ftype, HEADER_LEN + len(body), peer_id, seq, 0, opt) + body)
    struct.pack_into("<I", f, 0x10, _checksum(f))
    return f


def _seal(f: bytearray, session_key: RC5 | None = None) -> bytes:
    key, end = _frame_key(f, session_key), HEADER_LEN + _sealed_len(f) // 8 * 8
    f[0x0C:0x14] = key.encrypt_block(bytes(f[0x0C:0x14]))
    f[HEADER_LEN:end] = key.encrypt_ecb(bytes(f[HEADER_LEN:end]))
    f[4:12] = _BASE.encrypt_block(bytes(f[4:12]))
    _xor_id(f)
    return bytes(f)


def decode(wire: bytes, session_key: RC5 | None = None) -> Frame:
    if (len(wire) < HEADER_LEN or wire[0] not in (MAGIC, MAGIC_SESSION)
            or struct.unpack_from("<H", wire, 2)[0] != len(wire) or _sealed_len(wire) < 0):
        raise ValueError("not an IoTVideo frame")
    f = bytearray(wire)
    if f[0x16] & 3:
        key, end = _frame_key(f, session_key), HEADER_LEN + _sealed_len(f) // 8 * 8
        _xor_id(f)
        f[4:12] = _BASE.decrypt_block(bytes(f[4:12]))
        f[0x0C:0x14] = key.decrypt_block(bytes(f[0x0C:0x14]))
        f[HEADER_LEN:end] = key.decrypt_ecb(bytes(f[HEADER_LEN:end]))
    peer_id, seq, ref, opt = struct.unpack_from("<QIII", f, 4)
    if not opt & OPT_RESP and ref != _checksum(f):
        raise ValueError("IoTVideo frame checksum mismatch")
    body = bytes(f[HEADER_LEN:])
    if opt & OPT_COMPRESSED:
        # QuickLZ; the low option word carries the unpacked length (x2)
        try:
            body = qlz.unzip(body[:_sealed_len(f)], (opt & 0xFFFF) >> 1)
        except (ValueError, IndexError) as e:
            raise CompressedError(str(e), f[1], body) from None
    return Frame(f[0], f[1], peer_id, seq, ref, opt, body)


class CompressedError(ValueError):
    """A compressed frame we could not unpack; keeps the body for diagnosis."""

    def __init__(self, message: str, ftype: int, body: bytes) -> None:
        super().__init__(f"compressed frame 0x{ftype:02x}: {message}")
        self.body = body


def _salt(rand) -> int:
    return int.from_bytes(rand(2), "little") & 0xFFFE


def _rotl64(x: int, n: int) -> int:
    n &= 63
    return ((x << n) | (x >> (64 - n))) & _M64


def rc5_64_encrypt(key: bytes, data: bytes, rounds: int = 6) -> bytes:
    t = 2 * (rounds + 1)
    words = list(struct.unpack(f"<{len(key) // 8}Q", key))
    s = [(0xB7E151628AED2A6B + i * 0x9E3779B97F4A7C15) & _M64 for i in range(t)]
    i = j = a = b = 0
    for _ in range(3 * max(t, len(words))):
        a = s[i] = _rotl64((s[i] + a + b) & _M64, 3)
        b = words[j] = _rotl64((words[j] + a + b) & _M64, a + b)
        i, j = (i + 1) % t, (j + 1) % len(words)
    out = b""
    for a, b in struct.iter_unpack("<2Q", data):
        a, b = (a + s[0]) & _M64, (b + s[1]) & _M64
        for i in range(1, rounds + 1):
            a = (_rotl64(a ^ b, b) + s[2 * i]) & _M64
            b = (_rotl64(b ^ a, a) + s[2 * i + 1]) & _M64
        out += struct.pack("<2Q", a, b)
    return out


def _nonce_key(nonce: bytes) -> bytes:
    h1, h3, h4 = 0, 0x1505, 0
    for b in nonce:
        h1, h3, h4 = (h1 * 0x83 + b) & _M, (h3 * 0x21 + b) & _M, (h4 * 0x1003F + b) & _M
    return struct.pack("<4I", h1, material_hash(nonce), h3, h4)


def _auth(plain: bytes, token: bytes, nonce: bytes) -> bytes:
    public = token[:48]
    total = sum(struct.unpack("<30H", nonce + public)) & 0xFFFF
    head = struct.pack("<BBH", 1, 1, total) + nonce
    mac = hmac.new(token[48:64], plain[0x0C:0x14] + head + public, hashlib.md5).digest()
    aes = Cipher(algorithms.AES(_nonce_key(nonce)), modes.CBC(b"iotVideo" + bytes(8))).encryptor()
    return head + aes.update(public) + aes.finalize() + mac


def build_list(tid: int, seq: int = 0) -> bytes:
    return _seal(_plain(MAGIC, FT_LIST, tid, seq, OPT_STATIC, b"\x01" + bytes(15)))


def parse_list_resp(body: bytes) -> list[Server]:
    if len(body) < 8 or len(body) < 8 + body[6] * LIST_ENTRY_LEN:
        raise ValueError("invalid IoTVideo server list")
    return [Server(str(ipaddress.IPv4Address(body[o:o + 4])), *struct.unpack_from("<H", body, o + 22),
                   struct.unpack_from(">5H", body, o + 24))
            for o in range(8, 8 + body[6] * LIST_ENTRY_LEN, LIST_ENTRY_LEN)]


def build_detect(tid: int, seq: int, now_ms: int) -> bytes:
    return _seal(_plain(MAGIC, FT_DETECT, tid, seq, OPT_STATIC, struct.pack("<HHQ", 2, 0, now_ms) + bytes(32)))


def build_certify(tid: int, token: bytes, seq: int, now_ms: int, material: bytes, rand=os.urandom) -> bytes:
    body = (struct.pack("<HHI", 1, 0, material_hash(material)) + rc5_64_encrypt(token[48:64], material)
            + struct.pack("<IQQ", MTU, now_ms, 0) + bytes(AUTH_LEN))
    f = _plain(MAGIC, FT_CERTIFY, tid, seq,
               OPT_STATIC | OPT_NEED_ACK | OPT_NEED_RESP | OPT_AUTH | OPT_TIME | _salt(rand), body)
    f[-AUTH_LEN:] = _auth(bytes(f), token, rand(12))
    return _seal(f)


def parse_certify_resp(body: bytes) -> tuple[int, int]:
    _, error, session_id = struct.unpack_from("<HHQ", body, 0)
    return error, session_id


def build_init_info(session_id: int, key: RC5, seq: int, rand=os.urandom) -> bytes:
    body = struct.pack("<HBBII", 0x3E, 0, 2, APP_VERSION, INIT_CAPS) + bytes(20) + INIT_TAIL
    return _seal(_plain(MAGIC_SESSION, FT_INIT_INFO, session_id, seq,
                        OPT_SESSION | OPT_NEED_ACK | OPT_NEED_RESP | _salt(rand), body), key)


def parse_init_info_resp(body: bytes) -> tuple[int, list[Device]]:
    flags, error = struct.unpack_from("<HH", body, 0)
    if error or not flags & 1:
        return error, []
    online, offline = struct.unpack_from("<HH", body, 4)
    devices = []
    for i in range(online + offline):
        did, status, _, srv_id, tid = struct.unpack_from("<QBBH16s", body, 8 + i * DEVICE_ENTRY_LEN)
        devices.append(Device(did, i < online, status, srv_id, tid))
    return error, devices


def build_heartbeat(session_id: int, key: RC5, seq: int, counter: int, ip: str, port: int, rand=os.urandom) -> bytes:
    body = (struct.pack("<H", 2) + struct.pack(">H", port) + ipaddress.IPv4Address(ip).packed
            + bytes((0, NAT_UNKNOWN)) + bytes(10) + struct.pack("<I", counter))
    return _seal(_plain(MAGIC_SESSION, FT_HEARTBEAT, session_id, seq, OPT_SESSION | OPT_NEED_RESP | _salt(rand), body), key)


def build_ack(frame: Frame, key: RC5 | None = None) -> bytes:
    mode = OPT_STATIC if frame.opt >> 16 & 3 == 1 else OPT_SESSION
    return _seal(_plain(frame.magic, frame.type, frame.peer_id, frame.seq, OPT_ACK | mode,
                        struct.pack("<HHI", 4, 0, 0)), key)


def _ip(b: bytes, offset: int) -> str:
    return str(ipaddress.IPv4Address(b[offset:offset + 4]))


def build_calling(session_id: int, key: RC5, seq: int, *, link_id: int, tid: int, device_id: int, ip: str, port: int,
                  mtp_key: bytes, stream_id: int, conn_type: int, param: bytes, rand=os.urandom) -> bytes:
    definition = param[0] | (PLAYBACK_DEFINITION if conn_type == CALL_PLAYBACK else 0)
    body = (struct.pack("<HHIQQ", CALL_FLAGS, 0, link_id, tid, device_id & _M64)
            + struct.pack("<6H4x4s16x", 0, 1, 0, port, 0, 0, ipaddress.IPv4Address(ip).packed) + bytes(0x24)
            + mtp_key + struct.pack("<4I", 0, stream_id, conn_type, 1) + param + bytes((definition,)))
    return _seal(_plain(MAGIC_SESSION, FT_CALLING, session_id, seq, OPT_SESSION | OPT_NEED_ACK | _salt(rand), body), key)


def parse_call_routes(body: bytes) -> CallRoutes:
    count = min(body[0x60], RELAY_MAX)
    if len(body) < 0x62 + 16 * count:
        raise ValueError("unsupported IoTVideo route list")
    relays, tcp = [], 0
    for o in range(0x62, 0x62 + 16 * count, 16):
        flags, little = struct.unpack_from("<HH", body, o + 8)
        tcp += bool(flags & RELAY_TCP)
        ports = (little,) if flags & RELAY_TCP else (struct.unpack_from(">H", body, o + 10)[0], little)
        relays += [(_ip(body, o + 12), port) for port in ports if port]
    return CallRoutes(struct.unpack_from("<I", body, 4)[0], (_ip(body, 0x4C), struct.unpack_from("<H", body, 0x42)[0]),
                      tuple(dict.fromkeys(relays)), body[0], count - tcp, tcp)


def parse_call_error(body: bytes) -> tuple[int, int]:
    return struct.unpack_from("<Q", body, 0x10)[0], struct.unpack_from("<H", body, 0x1C)[0]


def build_message(session_id: int, key: RC5, seq: int, body: bytes, ftype: int = FT_INNER, rand=os.urandom) -> bytes:
    return _seal(_plain(MAGIC_SESSION, ftype, session_id, seq, OPT_SESSION | OPT_NEED_ACK | _salt(rand), body), key)


def build_hangup(session_id: int, key: RC5, seq: int, *, link_id: int, tid: int, device_id: int, rand=os.urandom) -> bytes:
    body = (struct.pack("<IQQ", 1, device_id & _M64, tid) + rand(4) + bytes(4)
            + struct.pack("<4I", INNER_HANGUP, link_id, link_id, HANGUP_CODE) + bytes(8))
    return build_message(session_id, key, seq, body, rand=rand)


def parse_inner(body: bytes) -> tuple[int, int, int] | None:
    if not body[0] & 1:
        return None
    link_id, _, code = struct.unpack_from("<3I", body, 0x20)
    return body[0x1C], link_id, code


# ---- thing model ---------------------------------------------------------
#
# Disassembled from the vendor SDK (IotVideoSDK.dll: giot_eif_get_gdm_data_object,
# giot_eif_send_data_object_mesg and their response handlers; the Android
# MessageMgr.nativeSetData picks the frame). All go to the IoTVideo server like
# the other session frames, need an ack and a response (opt mode 3).
#
# read  0xB7: u64 device | u32 0 | u16 len(path) | path NUL
#       answer: u64 device | u32 flags (bit 0: data follows) | u16 error | u16 len | JSON
# write 0xAC ("Action..." paths) / 0xAE (anything else, i.e. "ProWritable..."):
#       u64 our tid | u32 msg id | u16 flags (1: device id follows) | u8 target
#       (3 action, 4 write) | u8 len(path) | u16 len(json) | u64 device | path NUL | json NUL
# report 0xAA (camera -> us): u32 id | u16 flags | u8 target | u8 len(path) |
#       u16 len(json) | [u64 source if flags & 1] | path NUL | json NUL
MODEL_ACTION = 3
MODEL_WRITE = 4
MODEL_HAS_ID = 1


def build_model_get(session_id: int, key: RC5, seq: int, device_id: int, path: str, rand=os.urandom) -> bytes:
    leaf = path.encode()
    body = struct.pack("<QIH", device_id & _M64, 0, len(leaf)) + leaf + b"\0"
    return _seal(_plain(MAGIC_SESSION, FT_MODEL_GET, session_id, seq,
                        OPT_SESSION | OPT_NEED_ACK | OPT_NEED_RESP | _salt(rand), body), key)


def parse_model_get_resp(body: bytes) -> tuple[int, str | None]:
    """(error, JSON text or None)."""
    _, flags, error, n = struct.unpack_from("<QIHH", body)
    if not flags & 1:
        return error, None
    return error, body[16:16 + n].split(b"\0", 1)[0].decode("utf-8", "replace")


def model_target(path: str) -> tuple[int, int]:
    """(frame type, target) for a write: the SDK sends anything naming Action
    as an action and everything else as a property write."""
    return (FT_MODEL_ACTION, MODEL_ACTION) if "Action" in path else (FT_MODEL_WRITE, MODEL_WRITE)


def build_model_set(session_id: int, key: RC5, seq: int, tid: int, msg_id: int, device_id: int, path: str,
                    value: str, rand=os.urandom) -> bytes:
    leaf, data = path.encode(), value.encode()
    if len(leaf) > 0xFF or len(data) > 0xFFFF:
        raise ValueError("thing-model path or value too long")
    ftype, target = model_target(path)
    body = (struct.pack("<QIHBBHQ", tid & _M64, msg_id & _M, MODEL_HAS_ID, target, len(leaf), len(data),
                        device_id & _M64) + leaf + b"\0" + data + b"\0")
    return _seal(_plain(MAGIC_SESSION, ftype, session_id, seq,
                        OPT_SESSION | OPT_NEED_ACK | OPT_NEED_RESP | _salt(rand), body), key)


def parse_model_report(body: bytes) -> tuple[int, int | None, str, str]:
    """(target, source device or None, path, JSON) of a camera's report."""
    _, flags, target, n_leaf, n_json = struct.unpack_from("<IHBBH", body)
    o = 10
    source = None
    if flags & MODEL_HAS_ID:
        source = struct.unpack_from("<Q", body, o)[0]
        o += 8
    leaf = body[o:o + n_leaf].decode("utf-8", "replace")
    o += n_leaf + 1
    return target, source, leaf, body[o:o + n_json].decode("utf-8", "replace")


# ---- fragments -----------------------------------------------------------
#
# A frame longer than 0x588 bytes (a whole thing model, say) is cut into
# 0x570-byte pieces, each sent as its own datagram with a 24-byte header
# (gute_session.c in the SDK: gute_send_fragment_init / recv_fragment_dat):
#
#   70 | kind (1 piece, 2 ack) | u16 datagram length | u64 frame id | u32 frame
#   seq | u16 whole length | u8 piece count | u8 piece index | u16 key | u16 check | piece
#
# The SDK cuts at 0x570 bytes, the server at 0x3F0: join the pieces in index
# order rather than trusting a fixed size.
#
# Bytes 4..0x14 are XORed word-wise with the key; check = key | OR of those
# words in the clear. The receiver acks every piece with a bare 24-byte header
# (kind 2) carrying the same bytes 4..0x14. Joined, the pieces are an ordinary
# sealed frame.
FRAG_MAGIC = 0x70
FRAG_PIECE = 1
FRAG_ACK = 2
FRAG_HEAD = 0x18
FRAG_CHUNK = 0x570


@dataclass(frozen=True)
class Fragment:
    kind: int
    ident: bytes        # bytes 4..0x14 in the clear: id, seq, length, index
    total: int
    count: int
    index: int
    data: bytes

    @property
    def key(self) -> bytes:
        return self.ident[:12]


def parse_fragment(wire: bytes) -> Fragment:
    if len(wire) < FRAG_HEAD or wire[0] != FRAG_MAGIC:
        raise ValueError("not a fragment")
    size, key, check = struct.unpack_from("<H", wire, 2)[0], *struct.unpack_from("<HH", wire, 0x14)
    words = [w ^ key for (w,) in struct.iter_unpack("<H", wire[4:0x14])]
    seen = key
    for w in words:
        seen |= w
    if seen != check:
        raise ValueError("fragment check mismatch")
    ident = struct.pack("<8H", *words)
    total, count, index = struct.unpack_from("<HBB", ident, 0x0C)
    count = count or (total + FRAG_CHUNK - 1) // FRAG_CHUNK
    return Fragment(wire[1], ident, total, count, index, bytes(wire[FRAG_HEAD:min(size, len(wire))]))


def build_fragment_ack(piece: Fragment, rand=os.urandom) -> bytes:
    key = int.from_bytes(rand(2), "little")
    words = struct.unpack("<8H", piece.ident)
    check = key
    for w in words:
        check |= w
    return (struct.pack("<BBH", FRAG_MAGIC, FRAG_ACK, FRAG_HEAD) + struct.pack("<8H", *(w ^ key for w in words))
            + struct.pack("<HH", key, check))


class Reassembler:
    """Collects the pieces of fragmented frames; feed() returns a whole frame."""

    def __init__(self, keep: int = 8) -> None:
        self._parts: dict[bytes, dict[int, bytes]] = {}
        self._totals: dict[bytes, int] = {}
        self._done: list[bytes] = []
        self._keep = keep

    def feed(self, piece: Fragment) -> bytes | None:
        if piece.key in self._done:
            return None
        parts = self._parts.setdefault(piece.key, {})
        self._totals[piece.key] = piece.total
        parts[piece.index] = piece.data
        count = piece.count
        if len(parts) < count:
            if len(self._parts) > self._keep:
                oldest = next(iter(self._parts))
                self._parts.pop(oldest, None)
                self._totals.pop(oldest, None)
            return None
        del self._parts[piece.key]
        total = self._totals.pop(piece.key)
        self._done = (self._done + [piece.key])[-self._keep:]
        return b"".join(parts[i] for i in range(count))[:total]


def model_set_error(answer: bytes) -> int:
    """Error code in the answer to a thing-model write (0 = done). The answer is
    u64 0 | u64 our id | u64 device | u32 msg id | u16 error. Seen: 8036 for an
    Action written as {"ctlVal":..} (this firmware wants {"stVal":..})."""
    return struct.unpack_from("<H", answer, 28)[0] if len(answer) >= 30 else 0
