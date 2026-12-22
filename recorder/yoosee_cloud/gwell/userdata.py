"""User-data messages on a live IoTVideo call (the SDK's IVConnection channel).

Each TLV_USER record carries one or more blocks, all in the SDK's "v2" framing:

    ff ff ff 88 | 00 | type (2) | u16 n | domain | cmd | 00 00 | u32 word | n - 8 bytes payload

`n` counts everything after the u16 (the 8-byte sub-header plus payload). The
camera uses this channel for its own notices: at connect two domain-0 blocks
(cmd 0x30 = 1, cmd 0x31 = 0), and on a change of state a domain-1 block whose
payload is JSON such as {"type":12,"data":{"whiteLightStatus":1}} (word 1).
"""
from __future__ import annotations

import json
import struct
from dataclasses import dataclass

MAGIC = b"\xff\xff\xff\x88"
HEAD = 8
TYPE_USER = 2
DOMAIN_BUILTIN = 0
DOMAIN_USER = 1


@dataclass(frozen=True)
class Block:
    type: int
    domain: int
    cmd: int
    word: int
    payload: bytes

    def json(self) -> dict | None:
        """The payload as a JSON object, when it is one."""
        if self.domain != DOMAIN_USER or not self.payload.startswith(b"{"):
            return None
        try:
            value = json.loads(self.payload.rstrip(b"\0").decode("utf-8", "replace"))
        except ValueError:
            return None
        return value if isinstance(value, dict) else None


def build(domain: int, cmd: int, payload: bytes, word: int = 1) -> bytes:
    body = struct.pack("<BBHI", domain & 0xFF, cmd & 0xFF, 0, word & 0xFFFFFFFF) + payload
    return MAGIC + bytes((0, TYPE_USER)) + struct.pack("<H", len(body)) + body


def build_json(message: dict, domain: int = DOMAIN_USER, cmd: int = 0, word: int = 1) -> bytes:
    return build(domain, cmd, json.dumps(message, separators=(",", ":")).encode(), word)


def parse(body: bytes) -> list[Block]:
    """Every v2 block in a TLV_USER record body; raises on anything else."""
    out = []
    pos = 0
    while pos + HEAD <= len(body):
        if body[pos:pos + 4] != MAGIC:
            raise ValueError("not a user-data block")
        kind = body[pos + 5]
        n = struct.unpack_from("<H", body, pos + 6)[0]
        end = pos + HEAD + n
        if n < 8 or end > len(body):
            raise ValueError("user-data block length")
        domain, cmd, _, word = struct.unpack_from("<BBHI", body, pos + HEAD)
        out.append(Block(kind, domain, cmd, word, bytes(body[pos + HEAD + 8:end])))
        pos = end
    return out
