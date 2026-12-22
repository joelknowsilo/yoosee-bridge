"""Offline tests for talk-back framing, encoders, pacing and session handling.

Run: python -m pytest recorder/tests -q   (ffmpeg tests need $FFMPEG or ffmpeg on PATH)
"""

import asyncio
import math
import os
import shutil
import struct
import subprocess

import pytest

from yoosee_cloud.gwell import talk
from yoosee_cloud.gwell.av import AVParser, AVFrame
from yoosee_cloud.gwell.crypto import RC5
from yoosee_cloud.gwell.iot_media import RecordReader, MediaParser, StreamFormat, TLV_AV, TLV_USER
from yoosee_cloud.gwell.av import AudioUnit

FFMPEG = os.environ.get("FFMPEG") or shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not available")
KEY = RC5(bytes(range(1, 9)))


def sine(seconds, freq=440.0, rate=16000, amp=8000):
    n = int(seconds * rate)
    return struct.pack(f"<{n}h", *(int(amp * math.sin(2 * math.pi * freq * i / rate)) for i in range(n)))


def decode_records(records):
    """What the camera does: split records, decrypt, join the AV stream."""
    reader = RecordReader(KEY)
    av, user = bytearray(), []
    for kind, body in reader.feed(b"".join(records)):
        if kind == TLV_AV:
            av += body
        elif kind == TLV_USER:
            user.append(body)
    return bytes(av), user


# ------------------------------------------------------------------ framing

def test_info_header_layout():
    h = talk.build_info_header(talk.AAC)
    assert len(h) == 28
    assert h.hex() == ("ffffff88" "00" "01" "0000"      # magic, version, type 1, reserved
                       "04" "02" "00" "01"              # AAC, option 2 (LC), mono, 16 bit
                       "803e0000" "0004"                 # 16000 Hz, 1024 samples/frame
                       "00" "01"                         # no video, frame rate forced to 1
                       "00000000" "00000000")


def test_info_header_parses_as_v1_stream_format():
    items = MediaParser().feed(talk.build_info_header(talk.AAC))
    fmt = [x for x in items if isinstance(x, StreamFormat)]
    assert fmt and fmt[0].audio == "aac" and "audio 16000 Hz 1024" in fmt[0].detail


def test_audio_block_layout_and_av_parser_roundtrip():
    frames = [b"\xff\xf1" + bytes(30), b"\xff\xf1" + bytes(40)]
    blk = talk.build_audio_block(frames, 123456789)
    assert blk[:8] == bytes.fromhex("ffffff88" "00" "00" "0200")
    assert struct.unpack_from("<IQQ", blk, 8) == (0, 0, 123456789)
    assert struct.unpack_from("<2H", blk, 28) == (32, 42)
    out = AVParser().feed(blk)
    assert len(out) == 1 and isinstance(out[0], AVFrame)
    assert out[0].slices == tuple(frames) and out[0].pts2 == 123456789 and out[0].video == b""


def test_audio_block_parses_as_audio_unit():
    stream = talk.build_info_header(talk.AAC) + talk.build_audio_block([b"A" * 20], 5_000_000)
    units = [x for x in MediaParser().feed(stream) if isinstance(x, AudioUnit)]
    assert units == [AudioUnit(5_000_000, (b"A" * 20,))]


def test_audio_block_limits():
    with pytest.raises(ValueError):
        talk.build_audio_block([], 0)
    with pytest.raises(ValueError):
        talk.build_audio_block([b"x"] * 65, 0)
    with pytest.raises(ValueError):
        talk.build_audio_block([b""], 0)


def test_talk_command_bytes():
    on = talk.build_talk_command(True, 0x11223344)
    assert len(on) == 37
    assert on.hex() == ("ffffff88" "00" "03" "0900" + "00" * 20 +
                        "00" "32" "0000" "44332211" "01")
    assert talk.build_talk_command(False, 1)[-1] == 0


def test_parse_user_packets():
    # what the camera sends at connect (17 bytes, type 2): viewers = 1
    viewers = bytes.fromhex("ffffff88" "00" "02" "0900" "00" "30" "0000" "78563412" "01")
    p = talk.parse_user_packet(viewers)
    assert (p.type, p.domain, p.cmd, p.msg_id, p.payload) == (2, 0, 0x30, 0x12345678, b"\x01")
    seq = talk.build_user_packet(0, 0x32, struct.pack("<Q", 7), 99, sequence=True)
    p = talk.parse_user_packet(seq)
    assert (p.type, p.cmd, p.msg_id, talk.response_code(p.payload)) == (3, 0x32, 99, 7)
    assert talk.parse_user_packet(b"\x00" * 20) is None
    assert talk.response_code(b"\x00") == 0


def test_records_encrypt_and_reassemble():
    stream = bytes(range(256)) * 9   # 2304 bytes, spans records
    recs = talk.av_records(stream, KEY, max_body=860)
    assert [len(r) for r in recs] == [864, 864, 4 + 2304 - 1720]
    assert all(r[0] == TLV_AV and r[1] == 0 for r in recs)
    assert recs[0][4:12] != stream[:8]          # encrypted
    av, _ = decode_records(recs)
    assert av == stream
    _, user = decode_records([talk.user_record(talk.build_talk_command(True, 5), KEY)])
    assert user == [talk.build_talk_command(True, 5)]


# ------------------------------------------------------------------ G.711

def test_alaw_known_values():
    pcm = struct.pack("<5h", 0, -1, 32767, -32768, 1000)
    assert talk.alaw_encode(pcm) == bytes((0xD5, 0x55, 0xAA, 0x2A, 0xFA))


@needs_ffmpeg
def test_alaw_matches_ffmpeg():
    pcm = struct.pack("<4096h", *range(-32768, 32768, 16))
    ref = subprocess.run([FFMPEG, "-v", "error", "-f", "s16le", "-ar", "8000", "-ac", "1", "-i", "pipe:0",
                          "-c:a", "pcm_alaw", "-f", "alaw", "pipe:1"], input=pcm, capture_output=True,
                         check=True).stdout
    mine = talk.alaw_encode(pcm)
    # ITU reference truncates, ffmpeg rounds to the nearest level: codes may
    # differ by one quantisation step, never more
    assert len(mine) == len(ref)
    assert all(abs((a ^ 0x55) - (b ^ 0x55)) <= 1 for a, b in zip(mine, ref))


def test_g711_encoder_frames():
    frames = []

    async def go():
        enc = talk.G711AEncoder(frames.append)
        pcm = sine(1.0)
        for i in range(0, len(pcm), 3001):       # 1 s at 16 kHz in odd-sized pieces
            await enc.feed(pcm[i:i + 3001])
        await enc.close()
    asyncio.run(go())
    assert all(len(f) == 160 for f in frames)
    assert 49 <= len(frames) <= 51               # 8000 samples / 160


# ------------------------------------------------------------------ session (fake encoder, fake clock)

class FakeEncoder:
    """Turns every 2048-byte PCM piece into one 'frame'."""

    def __init__(self):
        self.on_frame = None
        self.closed = False

    async def start(self):
        return True

    async def feed(self, pcm):
        for i in range(0, len(pcm), 2048):
            self.on_frame(b"F" + pcm[i:i + 8])

    async def close(self):
        self.closed = True


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps = []

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.sleeps.append(s)
        self.t += s
        await asyncio.sleep(0)


def make_session(clock, **kw):
    av, user = [], []
    enc = FakeEncoder()
    s = talk.TalkSession(av.append, user.append, KEY, clock=clock, sleep=clock.sleep, encoder=enc, **kw)
    enc.on_frame = s._on_frame
    return s, av, user


def test_session_sequence_pacing_and_timestamps():
    clock = Clock()

    async def go():
        s, av, user = make_session(clock, lead_s=0.2)
        await s.start()
        await s.feed(bytes(2048 * 16))           # 16 frames = 1.024 s of AAC
        await s.stop()
        return s, av, user
    s, av, user = asyncio.run(go())
    stream, _ = decode_records(av)
    cmds = [talk.parse_user_packet(decode_records([u])[1][0]) for u in user]
    assert [c.payload for c in cmds] == [b"\x01", b"\x00"] and all(c.cmd == 0x32 for c in cmds)
    items = MediaParser().feed(stream)
    assert isinstance(items[0], StreamFormat)
    units = [x for x in items if isinstance(x, AudioUnit)]
    assert len(units) == 16 and s.stats.frames_sent == 16
    deltas = {b.pts - a.pts for a, b in zip(units, units[1:])}
    assert deltas == {64000}
    # pacing: the first ~0.2 s go at once, then one frame per 64 ms
    assert abs(sum(clock.sleeps) - (16 * 0.064 - 0.064 - 0.2)) < 1e-6


def test_session_underrun_resets_schedule():
    clock = Clock()

    async def go():
        s, av, _ = make_session(clock, lead_s=0.0)
        await s.start()
        await s.feed(bytes(2048 * 2))
        for _ in range(10):
            await asyncio.sleep(0)
        clock.t += 5.0                            # browser went quiet for 5 s
        await s.feed(bytes(2048))
        await s.stop()
        return s, av
    s, av = asyncio.run(go())
    units = [x for x in MediaParser().feed(decode_records(av)[0]) if isinstance(x, AudioUnit)]
    assert len(units) == 3 and s.stats.underruns == 1
    assert units[2].pts - units[1].pts > 4_900_000


def test_session_backlog_drops_oldest():
    clock = Clock()

    async def go():
        s, _, _ = make_session(clock, max_backlog_s=0.5)   # 7 frames of 64 ms
        await s.start()
        await s.feed(bytes(2048 * 20))
        dropped = s.stats.frames_dropped
        await s.stop()
        return dropped
    assert asyncio.run(go()) >= 12


def test_session_acks_and_talkers():
    clock = Clock()

    async def go():
        s, _, _ = make_session(clock)
        await s.start()
        ok = talk.build_user_packet(0, 0x32, bytes(8), s.msg_on, sequence=True)
        assert s.on_user_data(ok)
        assert s.on_user_data(bytes.fromhex("ffffff88000209000031000000000000" "01"))
        assert not s.on_user_data(talk.build_user_packet(0, 0x32, bytes(8), 12345, sequence=True))
        await s.stop()
        return s.stats
    st = asyncio.run(go())
    assert st.ack_on == 0 and st.talkers == 1


def test_session_rejects_odd_pcm_and_feed_after_stop():
    clock = Clock()

    async def go():
        s, _, _ = make_session(clock)
        await s.start()
        with pytest.raises(ValueError):
            await s.feed(b"\x00")
        await s.stop()
        with pytest.raises(RuntimeError):
            await s.feed(b"\x00\x00")
    asyncio.run(go())


# ------------------------------------------------------------------ real ffmpeg

def adts_info(frame):
    sr_index = (frame[2] >> 2) & 15
    channels = (frame[2] & 1) << 2 | frame[3] >> 6
    profile = frame[2] >> 6
    return sr_index, channels, profile


def decode_aac(frames):
    pcm = subprocess.run([FFMPEG, "-v", "error", "-f", "aac", "-i", "pipe:0", "-f", "s16le", "-ar", "16000",
                          "-ac", "1", "pipe:1"], input=b"".join(frames), capture_output=True, check=True).stdout
    return struct.unpack(f"<{len(pcm) // 2}h", pcm)


def zero_crossing_freq(samples, rate=16000):
    s = samples[len(samples) // 4: 3 * len(samples) // 4]
    crossings = sum(1 for a, b in zip(s, s[1:]) if a < 0 <= b)
    return crossings / (len(s) / rate)


@needs_ffmpeg
def test_ffmpeg_aac_encoder():
    frames = []

    async def go():
        enc = talk.FfmpegEncoder(talk.AAC, FFMPEG, frames.append)
        assert await enc.start()
        pcm = sine(2.0)
        for i in range(0, len(pcm), 8000):        # 0.25 s chunks
            await enc.feed(pcm[i:i + 8000])
        await enc.close()
    asyncio.run(go())
    assert 30 <= len(frames) <= 34                # 2 s / 64 ms = 31.25 (+ priming/flush)
    assert {adts_info(f) for f in frames} == {(8, 1, 1)}   # 16 kHz, mono, AAC-LC
    out = decode_aac(frames)
    assert abs(len(out) / 16000 - 2.0) < 0.15
    assert abs(zero_crossing_freq(out) - 440) < 15


@needs_ffmpeg
def test_ffmpeg_aac8_encoder():
    frames = []

    async def go():
        enc = talk.FfmpegEncoder(talk.AAC8, FFMPEG, frames.append)
        assert await enc.start()
        await enc.feed(sine(2.0))
        await enc.close()
    asyncio.run(go())
    assert 15 <= len(frames) <= 19                # 2 s / 128 ms = 15.6 (+ priming/flush)
    assert {adts_info(f) for f in frames} == {(11, 1, 1)}  # 8 kHz, mono, AAC-LC
    assert talk.build_info_header(talk.AAC8)[12:16] == struct.pack("<I", 8000)
    out = decode_aac(frames)
    assert abs(zero_crossing_freq(out) - 440) < 15


@needs_ffmpeg
def test_ffmpeg_gain_lowers_level():
    async def level(gain):
        frames = []
        enc = talk.FfmpegEncoder(talk.AAC, FFMPEG, frames.append, gain_db=gain)
        await enc.start()
        await enc.feed(sine(1.0))
        await enc.close()
        out = decode_aac(frames)
        return max(abs(x) for x in out[2000:-2000])
    loud, quiet = asyncio.run(level(0)), asyncio.run(level(-20))
    assert quiet < loud / 6


@needs_ffmpeg
def test_full_session_with_ffmpeg_end_to_end():
    av, user = [], []

    async def go():
        s = talk.TalkSession(av.append, user.append, KEY, ffmpeg=FFMPEG, lead_s=10.0)
        await s.start()
        pcm = sine(1.5)
        for i in range(0, len(pcm), 16000):       # 0.5 s chunks like the browser
            await s.feed(pcm[i:i + 16000])
        await s.stop()
        return s.stats
    st = asyncio.run(go())
    stream, _ = decode_records(av)
    items = MediaParser().feed(stream)
    assert items[0].audio == "aac"
    frames = [f for x in items if isinstance(x, AudioUnit) for f in x.frames]
    assert len(frames) == st.frames_sent >= 23
    assert all(len(r) <= 864 for r in av)
    out = decode_aac(frames)
    assert abs(len(out) / 16000 - 1.5) < 0.15 and abs(zero_crossing_freq(out) - 440) < 15
    assert len(user) == 2


@needs_ffmpeg
def test_missing_ffmpeg_reports_cleanly():
    async def go():
        s = talk.TalkSession(lambda r: None, lambda r: None, KEY, ffmpeg="/nonexistent/ffmpeg")
        with pytest.raises(RuntimeError):
            await s.start()
    asyncio.run(go())


# ------------------------------------------------------------------ manager

def test_manager_busy_gone_idle_and_call_change():
    clock = Clock()
    made = []

    def factory(call):
        s, av, user = make_session(clock)
        made.append((s, av, user))
        return s

    async def go():
        m = talk.TalkManager(idle_s=5.0, clock=clock)
        call_a, call_b = object(), object()
        sid = await m.start(1, call_a, factory)
        with pytest.raises(talk.TalkBusy):
            await m.start(1, call_a, factory)
        await m.chunk(1, sid, bytes(2048), call=call_a)
        with pytest.raises(talk.TalkGone):
            await m.chunk(1, "wrong", bytes(2048))
        # idle: a new talker may take over, the old one is stopped politely
        clock.t += 6
        sid2 = await m.start(1, call_a, factory)
        assert made[0][0].stopped and len(made[0][2]) == 2        # on + off
        with pytest.raises(talk.TalkGone):
            await m.chunk(1, sid, bytes(2048))
        # reconnect: the reaper aborts without sending (old call is gone)
        await m.reap(lambda cam: call_b)
        assert 1 not in m.active and made[1][0].stopped and len(made[1][2]) == 1
        # idle reaper
        sid3 = await m.start(2, call_b, factory)
        clock.t += 5.5
        await m.reap(lambda cam: call_b)
        assert 2 not in m.active and len(made[2][2]) == 2
        with pytest.raises(talk.TalkGone):
            await m.stop(2, sid3)
        # explicit stop
        sid4 = await m.start(2, call_b, factory)
        await m.stop(2, sid4)
        assert 2 not in m.active
        return sid2
    asyncio.run(go())
