"""QuickLZ 1.5 decompression, as used for compressed IoTVideo frames.

The vendor SDK unzips a frame whose option word has bit 0 set with
qlz_decompress (gute_frm_unzip -> a QuickLZ level 2 build with a 1 KiB
streaming buffer that it resets for every frame, so every frame stands alone).
The original length is the option word's low 16 bits shifted right by one.

Only decompression is needed. Levels 1 and 3 are here too, in case a peer
uses another build; the header does not say which level made the data.
"""
from __future__ import annotations

import struct


def _sizes(src: bytes) -> tuple[int, int, int, bool]:
    flags = src[0]
    wide = bool(flags & 2)
    head = 9 if wide else 3
    if wide:
        comp, size = struct.unpack_from("<II", src, 1)
    else:
        comp, size = src[1], src[2]
    return head, comp, size, bool(flags & 1)


def decompress(src: bytes, level: int = 2) -> bytes:
    head, _, size, packed = _sizes(src)
    if not packed:
        return bytes(src[head:head + size])
    data = bytes(src) + bytes(8)       # reads of 4 bytes may run past the end
    out = bytearray()
    s = head
    cword = 1
    last = size - 1
    hashed = -1                        # last position put in the hash table
    nvals = 4096 if level == 1 else 2048
    table: list = [None] * nvals if level == 1 else [[0, 0, 0, 0] for _ in range(nvals)]
    counter = [0] * nvals

    def hashat(p: int) -> int:
        # QuickLZ 1.5 hash_func over 3 bytes (the SDK's build, disassembled)
        f = out[p] | out[p + 1] << 8 | out[p + 2] << 16
        return ((f >> 9) ^ (f >> 13) ^ f) & (nvals - 1)

    def upto(limit: int) -> None:
        nonlocal hashed
        while hashed < limit:
            hashed += 1
            h = hashat(hashed)
            if level == 1:
                table[h] = hashed
            else:
                table[h][counter[h] & 3] = hashed
                counter[h] = (counter[h] + 1) & 0xFF

    while len(out) < size:
        if cword == 1:
            cword = struct.unpack_from("<I", data, s)[0] | 1 << 31
            s += 4
        fetch = struct.unpack_from("<I", data, s)[0]
        dst = len(out)
        if cword & 1:
            cword >>= 1
            if level == 1:
                src_at = table[(fetch >> 4) & 0xFFF]
                if fetch & 0xF:
                    n, s = (fetch & 0xF) + 2, s + 2
                else:
                    n, s = data[s + 2], s + 3
            elif level == 2:
                src_at = table[(fetch >> 5) & 0x7FF][fetch & 3]
                if fetch & 28:
                    n, s = ((fetch >> 2) & 7) + 2, s + 2
                else:
                    n, s = data[s + 2], s + 3
            else:
                if not fetch & 3:
                    off, n, s = (fetch & 0xFF) >> 2, 3, s + 1
                elif not fetch & 2:
                    off, n, s = (fetch & 0xFFFF) >> 2, 3, s + 2
                elif not fetch & 1:
                    off, n, s = (fetch & 0xFFFF) >> 6, ((fetch >> 2) & 15) + 3, s + 2
                elif (fetch & 127) != 3:
                    off, n, s = (fetch >> 7) & 0x1FFFF, ((fetch >> 2) & 0x1F) + 2, s + 3
                else:
                    off, n, s = fetch >> 15, ((fetch >> 7) & 255) + 3, s + 4
                src_at = dst - off
            if src_at is None or not 0 <= src_at < dst or dst + n > size:
                raise ValueError("bad QuickLZ match")
            for i in range(n):          # may overlap: copy byte by byte
                out.append(out[src_at + i])
            if level <= 2:
                upto(len(out) - n)
                hashed = len(out) - 1
        elif dst < last - 10:
            out.append(data[s])
            s += 1
            cword >>= 1
            if level <= 2:
                upto(len(out) - 3)
        else:
            while len(out) <= last:
                if cword == 1:
                    s += 4
                    cword = 1 << 31
                out.append(data[s])
                s += 1
                cword >>= 1
    if len(out) != size:
        raise ValueError("QuickLZ length mismatch")
    return bytes(out)


def unzip(src: bytes, size: int) -> bytes:
    """Decompress a frame body that should come out `size` bytes long."""
    errors = []
    for level in (2, 1, 3):
        try:
            out = decompress(src, level)
        except (ValueError, IndexError, struct.error) as e:
            errors.append(f"level {level}: {e}")
            continue
        if len(out) == size:
            return out
        errors.append(f"level {level}: {len(out)} bytes, wanted {size}")
    raise ValueError("cannot unzip frame (" + "; ".join(errors) + ")")
