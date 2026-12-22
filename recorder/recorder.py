#!/usr/bin/env python3
"""Continuous 30-day archive recorder for two Yoosee cameras.

One long-lived pipeline per camera, wall-clock timestamped, honoured down to
1 fps / 640x720 / H.264 and segmented into a dated tree. A composite of both
views is built from the finished per-camera minutes. A pruner deletes whole
hours older than RETENTION_DAYS and a quota guard stops the writers when the
tree outgrows MAX_GB.

The vendor account allows exactly one live P2P session, shared with the live
bridge, so the session layer (cloud.py) reconnects whenever the bridge takes it
over and recording resumes on its own.

Playback is an /archive page behind the bridge token. Recorded segments are
H.264 in MPEG-TS; they are remuxed to faststart MP4 on first request (copy,
never re-encode) and the result cached next to the archive.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import web
from aiohttp.abc import AbstractAccessLogger

from yoosee_cloud.gwell.av import AudioUnit
from yoosee_cloud.gwell.fmp4 import split_nals
from yoosee_cloud.gwell import iot_call as _iot_call
from yoosee_cloud.gwell import iot, iot_media
from yoosee_cloud.gwell import talk as _talk
from yoosee_cloud.gwell.iot_call import IotCall
from yoosee_cloud.gwell.iot_session import IotError

from cloud import SessionLink, log

HERE = Path(__file__).parent

ARCHIVE = Path(os.environ.get("ARCHIVE_ROOT", "/tmp/yoosee-archive"))
STAGE = Path(os.environ.get("STAGE_ROOT", "/tmp/yoosee-stage"))
CACHE = Path(os.environ.get("CACHE_ROOT", "/tmp/yoosee-cache"))
LIVE_ROOT = Path(os.environ.get("LIVE_ROOT", "/tmp/yoosee-live"))

CAMERAS = [(int(x.split(":")[0]), x.split(":", 1)[1]) for x in
           os.environ.get("CAMERAS", "6030238808:Terrace,6483658715:Reception").split(",") if ":" in x]
COMBINED = "combined"
STREAM = int(os.environ.get("YOSEE_STREAM", "1"))
FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE", "ffprobe")

SEGMENT_S = int(os.environ.get("SEGMENT_S", "60"))
RETENTION_DAYS = float(os.environ.get("RETENTION_DAYS", "30"))
MAX_GB = float(os.environ.get("MAX_GB", "20"))
MIN_FREE_GB = float(os.environ.get("MIN_FREE_GB", "5"))
QUOTA_RESUME = float(os.environ.get("QUOTA_RESUME", "0.9"))  # resume below MAX_GB * this

FPS = os.environ.get("RECORD_FPS", "1")
CRF = os.environ.get("RECORD_CRF", "55")
PRESET = os.environ.get("RECORD_PRESET", "veryfast")
COMPOSITE = os.environ.get("COMPOSITE", "1") == "1"
COMPOSITE_CRF = os.environ.get("COMPOSITE_CRF", "56")

# Live rendition, cut from the same encode as the archive, so a live viewer
# costs one extra output rather than a second camera session and a second
# decode. Widths are a bandwidth ladder; the players pick.
LIVE = os.environ.get("LIVE", "1") == "1"
# Record the camera's audio track (AAC 16 kHz mono, as delivered).
AUDIO = os.environ.get("AUDIO", "1") == "1"
AUDIO_BITRATE = os.environ.get("AUDIO_BITRATE", "32k")
AUDIO_GAIN_DB = float(os.environ.get("AUDIO_GAIN_DB", "18"))
LIVE_LADDER = [int(w) for w in os.environ.get("LIVE_LADDER", "640,400").replace(" ", "").split(",") if w]
LIVE_BITRATE = {640: "800k", 400: "350k", 480: "450k", 360: "250k"}
# x264 preset for the live rungs. The box is an Atom N2800 shared with other
# work: per camera, veryfast at 640 px costs ~87% of a core, ultrafast ~35%.
# With veryfast two cameras need more CPU than the box has, ffmpeg falls
# behind, the input pipe fills and whole frames get dropped.
LIVE_PRESET = os.environ.get("LIVE_PRESET", "ultrafast")
LOW_FPS = int(os.environ.get("LIVE_LOW_FPS", "10"))      # frame rate of the lower live rungs
# WebRTC: the 640 px live rung is also published (same encode, via the tee
# muxer) to a local MediaMTX, which serves it over WebRTC (WHEP). Empty = off.
WEBRTC_UDP_BASE = int(os.environ.get("WEBRTC_UDP_BASE", "0") or 0)   # 0 = WebRTC off
# "transcode": live H.264 made here (HLS ladder + WebRTC feed).
# "relay": the camera's own HEVC is copied (no live encode here) to MediaMTX on
# WEBRTC_UDP_BASE+i, from where an on-demand transcoder elsewhere pulls it.
LIVE_MODE = os.environ.get("LIVE_MODE", "transcode")


def webrtc_port(device_id: int) -> int | None:
    """Local UDP port where camera N's MPEG-TS for MediaMTX goes (base + index)."""
    ids = [d for d, _ in CAMERAS]
    return WEBRTC_UDP_BASE + ids.index(device_id) if WEBRTC_UDP_BASE and device_id in ids else None


# camera silent this long: replay its last keyframe (frozen picture, no hole)
HOLD_AFTER_S = float(os.environ.get("HOLD_AFTER_S", "1.5"))
# ffmpeg fed but writing nothing for this long: restart it
STALL_S = float(os.environ.get("STALL_S", "60"))
# no picture from the camera for this long: hang up and call again
CAMERA_IDLE_S = float(os.environ.get("CAMERA_IDLE_S", "8"))
_iot_call.IDLE_TIMEOUT_S = CAMERA_IDLE_S
NOISE = ("Could not find ref with POC", "Duplicate POC", "Error submitting packet to decoder",
         "Last message repeated", "PPS id out of range", "Error constructing the frame RPS",
         "Skipping invalid undecodable NALU")
# frames waiting for ffmpeg beyond the kernel pipe; past this the writer drops
# until the next keyframe rather than handing the decoder a broken reference
PIPE_BYTES = 1 << 20
BACKLOG_MAX = int(os.environ.get("BACKLOG_MAX", str(16 << 20)))
# a live viewer is considered present for this long after its last request
LIVE_IDLE_S = float(os.environ.get("LIVE_IDLE_S", "25"))

START_TIMEOUT_S = float(os.environ.get("START_TIMEOUT_S", "45"))
RETRY_S = float(os.environ.get("RETRY_S", "5"))
PRUNE_EVERY_S = float(os.environ.get("PRUNE_EVERY_S", "600"))
QUOTA_EVERY_S = float(os.environ.get("QUOTA_EVERY_S", "120"))
MOVE_EVERY_S = 1.0
# gap between queued PTZ steps (the motor MCU and the app both pace themselves)
PTZ_STEP_S = float(os.environ.get("PTZ_STEP_S", "0.35"))
# the siren endpoint always stops the siren after this long
SIREN_MAX_S = min(float(os.environ.get("SIREN_MAX_S", "30")), 30.0)
# ProWritable.nightViewModeV2.enable values. The names are a best reading of
# the Yoosee app's three night modes; the camera accepts all three (and stores
# them) but switching was not visible in a lit scene, see CONTROLS_HANDOVER.md.
NIGHT_MODES = {"ir": 0, "color": 1, "smart": 2}
NIGHT_BY_VALUE = {v: k for k, v in NIGHT_MODES.items()}
NOTICE_LIGHT = 12   # camera notice {"type":12,"data":{"whiteLightStatus":0|1}}
# talk-back (TALK_HANDOVER.md): browser PCM s16le mono 16 kHz -> camera speaker
TALK_IDLE_S = float(os.environ.get("TALK_IDLE_S", "5"))
TALK_CODEC = os.environ.get("TALK_CODEC", "aac")            # aac | aac8 | g711a | amr
TALK_USER_CHANNEL = os.environ.get("TALK_USER_CHANNEL", "control")  # control | data (talk on/off command)
TALK_GAIN_DB = min(float(os.environ.get("TALK_GAIN_DB", "0")), 6.0)
TALK_MAX_CHUNK = 2 * 2 * _talk.INPUT_RATE                    # 2 s of s16le mono 16 kHz
TALK_READY = os.environ.get("TALK_READY", "0") == "1"       # /controls "talk": verified on these cameras
SEGMENT_IDLE_S = 3.0  # a staging file this old is complete
TOKEN = os.environ.get("BRIDGE_TOKEN", "")
PORT = int(os.environ.get("PORT", "47184"))
BRIDGE_URL = os.environ.get("BRIDGE_URL", "")


def now_parts(t: float | None = None) -> tuple[int, int, int, int]:
    lt = time.localtime(t)
    return lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour


def hour_dir(cam: str, t: float) -> Path:
    y, mo, d, h = now_parts(t)
    return ARCHIVE / cam / f"{y:04d}" / f"{mo:02d}" / f"{d:02d}" / f"{h:02d}"


def parse_segment_name(name: str) -> float | None:
    """Timestamped segment name -> epoch, or None.

    Live captures are named YYYYmmdd-HHMMSS.ts by ffmpeg's -strftime; the
    composite is written from a playlist and comes out as YYYYmmddHHMMSS.ts.
    Both have to parse or the composite is invisible to search and listing.
    """
    stem = name.rsplit(".", 1)[0]
    for fmt in ("%Y%m%d-%H%M%S", "%Y%m%d%H%M%S"):
        try:
            return time.mktime(time.strptime(stem, fmt))
        except ValueError:
            continue
    return None


def piece_ends(stage: Path) -> dict[str, float]:
    """Finished pipeline pieces in a stage dir -> wall-clock end (epoch).

    ffmpeg writes p<t0>.csv next to the pieces (name,start,end in seconds
    from t0) once each piece is complete. The end is exact; the listed start
    of a pipeline's first piece is not (it says 0), so a piece's start is
    its end minus its own length (see piece_start). Lists of old pipelines
    are dropped once their pieces are gone."""
    out: dict[str, float] = {}
    for lst in stage.glob("p*.csv"):
        try:
            t0 = float(lst.stem[1:])
            lines = lst.read_text().splitlines()
        except (OSError, ValueError):
            continue
        for line in lines:
            parts = line.split(",")
            if len(parts) >= 3:
                try:
                    out[parts[0]] = t0 + float(parts[2])
                except ValueError:
                    pass
        try:
            if not any(stage.glob(lst.stem + "-*.ts")) and lst.stat().st_mtime < time.time() - 3600:
                lst.unlink(missing_ok=True)
        except OSError:
            pass
    return out


def media_seconds(path: Path) -> float | None:
    try:
        out = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        return float(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def disk_free_gb(path: Path) -> float:
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize / 1e9


def tree_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += (Path(root) / f).stat().st_size
            except OSError:
                pass
    return total


class PipeWriter:
    """Non-blocking writer for one media pipe that never splits a frame.

    os.write on a full non-blocking pipe writes only part of a large frame;
    discarding the rest corrupts the stream from that point on. Keep the
    remainder queued and finish it first. If ffmpeg falls so far behind that
    the queue passes BACKLOG_MAX, drop the queue and (for video) everything
    up to the next keyframe, so the decoder restarts cleanly.
    """

    def __init__(self, fd: int, video: bool) -> None:
        self.fd, self.video = fd, video
        self.queue = bytearray()
        self.resync = False
        self.dropped = 0
        try:
            import fcntl
            fcntl.fcntl(fd, getattr(fcntl, "F_SETPIPE_SZ", 1031), PIPE_BYTES)
        except OSError:
            pass

    def flush(self) -> None:
        while self.queue:
            try:
                n = os.write(self.fd, self.queue)
            except BlockingIOError:
                return
            del self.queue[:n]

    def write(self, data: bytes, keyframe: bool = True) -> None:
        self.flush()
        if self.resync:
            if not keyframe:
                self.dropped += 1
                return
            self.resync = False
        if len(self.queue) + len(data) > BACKLOG_MAX:
            self.queue.clear()
            self.dropped += 1
            self.resync = self.video and not keyframe
            if self.resync:
                return
        self.queue += data
        self.flush()


_SILENCE: bytes | None = None


def silence_frame() -> bytes:
    """One silent AAC-LC frame (ADTS, 16 kHz mono, as the cameras send), made once with ffmpeg."""
    global _SILENCE
    if _SILENCE is None:
        import subprocess
        out = subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-t", "1",
                              "-c:a", "aac", "-b:a", "16k", "-f", "adts", "-"], capture_output=True, timeout=30).stdout
        frames, i = [], 0
        while i + 7 <= len(out) and out[i] == 0xFF:
            n = ((out[i + 3] & 3) << 11) | (out[i + 4] << 3) | (out[i + 5] >> 5)
            if n < 7:
                break
            frames.append(out[i:i + n])
            i += n
        _SILENCE = frames[len(frames) // 2] if frames else b""
    return _SILENCE


class Pipeline:
    """One camera's ffmpeg: started once, fed across camera reconnects."""

    def __init__(self, cam: "Camera", build, relay_build=None) -> None:
        self.cam, self.build, self.relay_build = cam, build, relay_build
        self.proc: asyncio.subprocess.Process | None = None
        self.relay: asyncio.subprocess.Process | None = None   # LIVE_MODE=relay: copy-only live feed
        self.rvw: PipeWriter | None = None
        self.raw: PipeWriter | None = None
        self.vw: PipeWriter | None = None
        self.aw: PipeWriter | None = None
        self.key: bytes | None = None          # last keyframe, replayed while the camera is silent
        self.fed = time.monotonic()            # last real video unit
        self.heard = 0.0                       # last real audio frame
        self.key_at = 0.0                      # last keyframe from the camera
        self.gaps: list[float] = []            # recent keyframe intervals (s)
        self.refed = 0.0
        self.refed_relay = 0.0
        self.tasks: list[asyncio.Task] = []
        self.dead_reason = ""

    async def start(self) -> None:
        cid = self.cam.device_id
        stage = STAGE / str(cid)
        stage.mkdir(parents=True, exist_ok=True)
        live = LIVE_ROOT / str(cid) if LIVE and LIVE_MODE != "relay" else None
        if live:
            shutil.rmtree(live, ignore_errors=True)
            for i in range(len(LIVE_LADDER)):
                (live / str(i)).mkdir(parents=True, exist_ok=True)
        # raw (not asyncio) pipes: the transport objects add buffering and
        # pause the reader. Our ends are non-blocking (a stuck ffmpeg must not
        # stall the camera call); ffmpeg's ends stay blocking, otherwise it
        # spins on EAGAIN.
        vfd = os.pipe()
        afd = os.pipe() if AUDIO else None
        ours = [vfd[1]] + ([afd[1]] if afd else [])
        theirs = (vfd[0],) + ((afd[0],) if afd else ())
        for fd in ours:
            os.set_blocking(fd, False)
        # stamp zero = now (whole seconds). Not rounded back to a minute: the
        # constant-rate live outputs would first encode that much filler
        t0_us = int(time.time()) * 1_000_000
        self.t0 = t0_us // 1_000_000
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *self.build(stage, live, vfd[0], afd[0] if afd else None, t0_us, webrtc_port(cid)),
                pass_fds=theirs, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except Exception:
            for fd in ours:
                os.close(fd)
            raise
        finally:
            for fd in theirs:
                os.close(fd)
        self.vw = PipeWriter(vfd[1], True)
        self.aw = PipeWriter(afd[1], False) if afd else None
        self.fed = time.monotonic()
        self.progress_at = time.monotonic()
        self.tasks = [asyncio.create_task(self._drain()), asyncio.create_task(self._keepalive()),
                      asyncio.create_task(self._progress())]
        if self.aw:
            self.tasks.append(asyncio.create_task(self._fill_audio()))
        log(f"{cid}: ffmpeg started")
        await self._start_relay()

    async def _start_relay(self) -> None:
        """LIVE_MODE=relay: (re)start the copy-only live feed next to the archive ffmpeg."""
        port = webrtc_port(self.cam.device_id)
        if LIVE_MODE != "relay" or not port or not self.relay_build:
            return
        for w in (self.rvw, self.raw):
            if w:
                try:
                    os.close(w.fd)
                except OSError:
                    pass
        self.rvw = self.raw = None
        vfd = os.pipe()
        afd = os.pipe() if AUDIO else None
        ours = [vfd[1]] + ([afd[1]] if afd else [])
        theirs = (vfd[0],) + ((afd[0],) if afd else ())
        for fd in ours:
            os.set_blocking(fd, False)
        try:
            self.relay = await asyncio.create_subprocess_exec(
                *self.relay_build(vfd[0], afd[0] if afd else None, int(time.time()), port),
                pass_fds=theirs, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        except Exception as e:
            for fd in ours:
                os.close(fd)
            log(f"{self.cam.device_id}: relay not started: {e}")
            self.relay = None
            return
        finally:
            for fd in theirs:
                os.close(fd)
        self.rvw = PipeWriter(vfd[1], True)
        self.rvw.resync = True                 # a fresh relay starts on a keyframe
        self.raw = PipeWriter(afd[1], False) if afd else None
        self.tasks.append(asyncio.create_task(self._drain(self.relay, "relay")))
        log(f"{self.cam.device_id}: relay started (udp {port})")

    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None and not self.dead_reason

    def why_dead(self) -> str:
        if self.dead_reason:
            return self.dead_reason
        return f"exited ({self.proc.returncode})" if self.proc else "not started"

    def video(self, data: bytes, keyframe: bool) -> None:
        if keyframe:
            now = time.monotonic()
            if self.key_at:
                self.gaps.append(now - self.key_at)
                del self.gaps[:-20]
            self.key_at = now
            self.key = data
        self.fed = time.monotonic()
        for w in (self.vw, self.rvw):
            if w:
                w.write(data, keyframe)
        for w in (self.aw, self.raw):
            if w:
                w.flush()

    def audio(self, frame: bytes) -> None:
        self.heard = time.monotonic()
        for w in (self.aw, self.raw):
            if w:
                w.write(frame)

    async def _fill_audio(self) -> None:
        """Feed silence in real time whenever the camera sends no sound.

        ffmpeg runs picture and sound through one graph: with the audio input
        dry it waits for it, and the picture stops too (and at start-up it
        would not even get past probing the audio input)."""
        frame = await asyncio.to_thread(silence_frame)
        if not frame:
            return
        step = 1024 / 16000
        due = time.monotonic()
        while self.alive() and self.aw:
            due += step
            await asyncio.sleep(max(0.0, due - time.monotonic()))
            now = time.monotonic()
            if now - due > 1:            # fell behind (event loop busy): don't burst
                due = now
            if now - self.heard > 0.3:
                for w in (self.aw, self.raw):
                    if w:
                        w.write(frame)

    def report(self) -> None:
        lost = (self.vw.dropped if self.vw else 0, self.aw.dropped if self.aw else 0)
        if any(lost):
            log(f"{self.cam.device_id}: ffmpeg behind, dropped {lost[0]} video / {lost[1]} audio frames")
            if self.vw:
                self.vw.dropped = 0
            if self.aw:
                self.aw.dropped = 0

    async def _keepalive(self) -> None:
        """Camera silent (reconnecting): replay the last keyframe once a second,
        and check that ffmpeg is still writing at all."""
        while self.alive():
            await asyncio.sleep(0.5)
            now = time.monotonic()
            if now - self.fed > HOLD_AFTER_S and self.key and now - self.refed >= 1.0 and self.vw:
                self.refed = now
                for w in (self.vw, self.rvw):
                    if w:
                        w.flush()
                        if not w.queue:
                            w.write(self.key, True)
            # the relay died (it is only the live feed): start a new one
            if self.relay and self.relay.returncode is not None and now - self.refed_relay > 5:
                self.refed_relay = now
                log(f"{self.cam.device_id}: relay exited ({self.relay.returncode}), restarting it")
                await self._start_relay()
            # ffmpeg alive but its output clock stands still: restart it
            if now - self.progress_at > STALL_S and now - self.fed < STALL_S:
                self.dead_reason = f"made no progress for {STALL_S:g} s"
                log(f"{self.cam.device_id}: ffmpeg {self.dead_reason}")
                return

    async def _progress(self) -> None:
        """ffmpeg's -progress report: note when its output time moves on."""
        assert self.proc and self.proc.stdout
        last = None
        async for line in self.proc.stdout:
            if line.startswith(b"out_time_us="):
                if line != last:
                    last = line
                    self.progress_at = time.monotonic()

    async def _drain(self, proc=None, what: str = "ffmpeg") -> None:
        proc = proc or self.proc
        assert proc and proc.stderr
        async for line in proc.stderr:
            text = line.decode(errors="replace").strip()
            # decoder chatter after a reconnect is expected; keep the log readable
            if text and not any(x in text for x in NOISE):
                log(f"{self.cam.device_id} {what}: {text[:200]}")

    async def stop(self) -> None:
        for t in self.tasks:
            t.cancel()
        for w in (self.vw, self.aw, self.rvw, self.raw):
            if w:
                try:
                    os.close(w.fd)
                except OSError:
                    pass
        self.vw = self.aw = self.rvw = self.raw = None
        relay, self.relay = self.relay, None
        if relay and relay.returncode is None:
            try:
                await asyncio.wait_for(relay.wait(), 3)
            except asyncio.TimeoutError:
                relay.kill()
        proc = self.proc
        if proc and proc.returncode is None:
            # inputs closed: ffmpeg works through what it still has queued,
            # finishes the open segments and exits (systemd allows 90 s)
            try:
                await asyncio.wait_for(proc.wait(), 30)
            except asyncio.TimeoutError:
                proc.kill()
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                except asyncio.TimeoutError:
                    pass


@dataclass
class Camera:
    device_id: int
    name: str
    task: asyncio.Task | None = None
    pipe: Pipeline | None = None
    call: IotCall | None = None       # the live call, while the camera is connected
    started_at: float = field(default_factory=time.monotonic)
    last_view: float = 0.0
    units: int = 0
    segments: int = 0
    error: str | None = None

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()


class Recorder:
    def __init__(self) -> None:
        self.link = SessionLink(os.environ.get("YOSEE_EMAIL", ""), os.environ.get("YOSEE_PASSWORD", ""),
                                os.environ.get("YOSEE_REGION", "DE"))
        self.cameras = {d: Camera(d, n) for d, n in CAMERAS}
        self.names = {d: n for d, n in CAMERAS}
        self.stopping = False
        self.paused = False            # quota guard
        self.pause_reason = ""
        self.pruned_up_to = 0.0
        self.composite_task: asyncio.Task | None = None
        self.piece_secs: dict[Path, float] = {}
        self.composite_failed: set[str] = set()
        self.mover_task: asyncio.Task | None = None
        self.controls: dict[int, dict[str, tuple[bool, float]]] = {}   # last known light/siren
        self.siren_stops: dict[int, asyncio.Task] = {}

    # ---- capture --------------------------------------------------------
    #
    # One long-lived ffmpeg per camera (a Pipeline) and, separately, the camera
    # call that feeds it. The call drops now and then (the camera or its relay
    # goes quiet; then we reconnect); the pipeline keeps running through that,
    # so the archive and live outputs carry on instead of breaking into
    # pieces. While the camera is silent the last keyframe is fed again once a
    # second, so the outputs keep their clock (a frozen picture, no hole).
    # Every frame is stamped with the wall clock inside ffmpeg (setpts on
    # RTCTIME): the raw HEVC input has no timestamps of its own, and frame
    # counting made a camera that sends 7 fps run at half speed.

    async def start_camera(self, cam: Camera) -> asyncio.Task:
        cam.task = asyncio.create_task(self._run(cam), name=f"cam{cam.device_id}")
        return cam.task

    async def _run(self, cam: Camera) -> None:
        try:
            while not self.stopping:
                if self.paused:
                    if cam.pipe:
                        await cam.pipe.stop()
                        cam.pipe = None
                    await asyncio.sleep(2)
                    continue
                try:
                    await self._ensure_pipe(cam)
                    await self._capture(cam)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    cam.error = f"{type(e).__name__}: {e}"
                    log(f"{cam.device_id}: {cam.error}")
                if self.stopping:
                    break
                await asyncio.sleep(RETRY_S)
        finally:
            if cam.pipe:
                pipe, cam.pipe = cam.pipe, None
                await asyncio.shield(pipe.stop())

    async def _ensure_pipe(self, cam: Camera) -> None:
        if cam.pipe and cam.pipe.alive():
            return
        if cam.pipe:
            log(f"{cam.device_id}: ffmpeg {cam.pipe.why_dead()}, starting a new one")
            await cam.pipe.stop()
        cam.pipe = Pipeline(cam, self._ffmpeg_args, self._relay_args)
        await cam.pipe.start()

    def _ffmpeg_args(self, out: Path, live: Path | None, vfd: int, afd: int | None, t0_us: int,
                     rtc_port: int | None) -> list[str]:
        gop = int(float(FPS)) * SEGMENT_S
        relay = LIVE_MODE == "relay"          # live leaves via the separate relay process
        clock = f"(RTCTIME-{t0_us})/(TB*1000000)"
        args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
                # keep our wall-clock stamps as they are (ffmpeg would shift the
                # output to start at zero, and the cuts would drift with it)
                "-copyts",
                # one decoder thread: frame threads hold frames back, and the
                # wall-clock stamp below must be taken as soon as one decodes
                "-threads", "1",
                # start as soon as the first keyframe is in: the default probe
                # reads ~5 s of "25 fps" (18 s at 7 fps) before even opening
                # the audio input, while the audio pipe overflows
                "-probesize", "512k", "-analyzeduration", "0", "-fpsprobesize", "0",
                # no deblocking while decoding: invisible after the re-encode, ~8% less CPU
                "-skip_loop_filter", "all",
                "-f", "hevc", "-i", f"pipe:{vfd}"]
        if afd is not None:
            args += ["-probesize", "4096", "-analyzeduration", "0", "-f", "aac", "-i", f"pipe:{afd}"]
        # ffmpeg reports progress every few seconds: the watchdog's signal
        args[1:1] = ["-progress", "pipe:1", "-stats_period", "5"]
        rungs = LIVE_LADDER if LIVE and live is not None and not relay else []
        rtc = bool(rungs) and rtc_port is not None
        vouts = [f"[v{i}]" for i in range(len(rungs))] + ["[va]"]
        chains = [f"[0:v]setpts={clock},split={len(vouts)}" + "".join(f"[s{i}]" for i in range(len(vouts)))]
        for i, width in enumerate(rungs):
            # fast_bilinear: bicubic scaling cost the 400 px rung a third more
            # CPU; the lower rungs (weak connections) also run at 10 fps
            chains.append(f"[s{i}]" + (f"fps={LOW_FPS}," if i else "") + f"scale={width}:-2:flags=fast_bilinear[v{i}]")
        chains.append(f"[s{len(rungs)}]fps={FPS}[va]")
        if afd is not None:
            aouts = [f"[a{i}]" for i in range(len(rungs))] + ["[aa]"] + (["[ao]"] if rtc else [])
            # aresample fills holes (camera silent, reconnects) with silence so
            # sound stays in step with the picture
            # the camera microphones are quiet (mean around -57 dB): a fixed
            # boost with a limiter. Not dynaudnorm: its ~1 s look-ahead would
            # put live sound behind the picture.
            gain = f"volume={AUDIO_GAIN_DB}dB,alimiter=limit=0.9:attack=5:release=80:level=disabled," if AUDIO_GAIN_DB else ""
            chains.append(f"[1:a]asetpts={clock},aresample=async=1:min_hard_comp=0.1,{gain}"
                          f"asplit={len(aouts)}" + "".join(aouts))
        args += ["-filter_complex", ";".join(chains)]
        # every output writes packets as they come: the default interleaving
        # holds one track back for up to 10 s waiting for the other
        now = ["-max_interleave_delta", "0", "-flush_packets", "1"]
        aac = ["-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ac", "1"]
        for i, width in enumerate(rungs):
            rate = LIVE_BITRATE.get(width, "400k")
            seg, pl = live / str(i) / "%d.ts", live / str(i) / "index.m3u8"
            args += ["-map", f"[v{i}]"] + (["-map", f"[a{i}]"] if afd is not None else [])
            if rtc and i == 0:
                args += ["-map", "[ao]"] if afd is not None else []
            args += ["-c:v", "libx264", "-preset", LIVE_PRESET, "-tune", "zerolatency", "-g", "15" if i == 0 else str(LOW_FPS),
                     "-threads", "1", "-b:v", rate, "-maxrate", rate, "-bufsize", rate,
                     # constant rate out (a silent camera repeats its last
                     # picture), so 1 s segments stay 1 s
                     "-fps_mode", "cfr", "-r", "15" if i == 0 else str(LOW_FPS)]
            if afd is not None:
                args += ["-c:a:0", "aac", "-b:a:0", AUDIO_BITRATE, "-ac:a:0", "1"]
                if rtc and i == 0:
                    # browsers only take Opus over WebRTC
                    args += ["-c:a:1", "libopus", "-b:a:1", "24k", "-ar:a:1", "48000", "-ac:a:1", "1"]
            hls = ["-f", "hls", "-hls_time", "1", "-hls_list_size", "4", "-hls_delete_threshold", "2",
                   "-hls_flags", "delete_segments+omit_endlist+independent_segments"]
            if not (rtc and i == 0):
                args += now + hls + ["-hls_segment_filename", str(seg), str(pl)]
                continue
            # rung 0 also goes to MediaMTX for WebRTC, as MPEG-TS over local
            # UDP: fire and forget, so MediaMTX restarting or lagging can never
            # stall or end this ffmpeg (an RTSP connection could)
            sel_hls, sel_rtc = ("v:0,a:0", "v:0,a:1") if afd is not None else ("v:0", "v:0")
            args += now + ["-f", "tee",
                           f"[select=\\'{sel_hls}\\':f=hls:hls_time=1:hls_list_size=4:hls_delete_threshold=2"
                           f":hls_flags=delete_segments+omit_endlist+independent_segments"
                           f":hls_segment_filename={seg}]{pl}"
                           f"|[select=\\'{sel_rtc}\\':f=mpegts:onfail=ignore]"
                           f"udp://127.0.0.1:{rtc_port}?pkt_size=1316"]
        args += ["-map", "[va]"] + (["-map", "[aa]"] + aac if afd is not None else ["-an"])
        # zerolatency: no look-ahead or B-frames. At 1 fps x264's look-ahead
        # held pictures back 20-40 s, so each file was opened (and named, which
        # is what time search goes by) that much too late.
        # passthrough: fps=1 already makes the rate constant; the default (cfr
        # for this muxer) padded a fresh pipeline back to its zero stamp
        args += now + ["-fps_mode", "passthrough",
                       "-c:v", "libx264", "-preset", PRESET, "-tune", "stillimage,zerolatency", "-crf", CRF,
                       "-g", str(gop), "-threads", "1",
                 # a cut can only happen on a keyframe, so nail one to every
                 # segment boundary: a plain GOP leaves segments ragged
                 "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_S})",
                 # the list gives each piece's end; end - length names it
                 # pieces of SEGMENT_S from this pipeline's first picture; the
                 # composite cuts exact wall-clock minutes out of them
                 "-f", "segment", "-segment_time", str(SEGMENT_S),
                 "-segment_list", str(out / f"p{t0_us // 1_000_000}.csv"), "-segment_list_type", "csv",
                 "-segment_list_size", "30",
                 "-reset_timestamps", "1", str(out / f"p{t0_us // 1_000_000}-%06d.ts")]
        return args

    @staticmethod
    def _relay_args(vfd: int, afd: int | None, t0: int, port: int) -> list[str]:
        """The camera's own HEVC and AAC, copied (no decode, no encode), MPEG-TS
        over local UDP to MediaMTX, from where the on-demand live transcoder
        pulls it. Its own process: sharing the archive ffmpeg, the decode
        path held the copy output back. Packets are stamped on arrival."""
        stamp = ["-use_wallclock_as_timestamps", "1", "-analyzeduration", "0"]
        args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-copyts",
                *stamp, "-probesize", "512k", "-fpsprobesize", "0", "-f", "hevc", "-i", f"pipe:{vfd}"]
        if afd is not None:
            args += [*stamp, "-probesize", "4096", "-f", "aac", "-i", f"pipe:{afd}"]
        args += ["-map", "0:v"] + (["-map", "1:a"] if afd is not None else []) + ["-c", "copy",
                 "-bsf:v", f"setts=ts=TS-{t0}/TB"] + (["-bsf:a", f"setts=ts=TS-{t0}/TB"] if afd is not None else [])
        return args + ["-max_interleave_delta", "0", "-flush_packets", "1", "-f", "mpegts",
                       f"udp://127.0.0.1:{port}?pkt_size=1316"]

    async def _capture(self, cam: Camera) -> None:
        session = await self.link.get()
        call = IotCall(session, cam.device_id)
        call._param = bytes([STREAM]) + bytes(0x16) + bytes.fromhex("db36") + bytes(7)
        await asyncio.wait_for(call.open(), START_TIMEOUT_S)
        try:
            (host, port), relayed = call._path.result()
            via = f" via {'relay' if relayed else 'direct'} {host}:{port}"
        except Exception:
            via = ""
        log(f"{cam.device_id}: camera answered{via}")
        cam.error = None
        cam.call = call           # PTZ may use it until the call ends
        try:
            await self._pump(cam, call)
        finally:
            try:
                await call.close()
            except Exception:
                pass
            if cam.call is call:
                cam.call = None

    async def _pump(self, cam: Camera, call: IotCall) -> None:
        pipe = cam.pipe
        assert pipe
        started = False
        last_check = time.monotonic()
        async for unit in call.units(with_audio=AUDIO):
            if isinstance(unit, AudioUnit):
                if started:
                    for frame in unit.frames:
                        pipe.audio(frame)
                continue
            if not hasattr(unit, "codec"):
                continue
            nals = split_nals(unit.data)
            if not nals:
                continue
            # after (re)connecting, start on a keyframe so the decoder resyncs
            if not started:
                if not unit.keyframe:
                    continue
                started = True
                log(f"{cam.device_id}: recording")
            cam.units += 1
            pipe.video(b"".join(b"\0\0\0\1" + n for n in nals), bool(unit.keyframe))
            now = time.monotonic()
            if now - last_check > 5:
                last_check = now
                if not pipe.alive():
                    raise RuntimeError(f"ffmpeg {pipe.why_dead()}")
                pipe.report()
            if self.paused:
                raise RuntimeError("paused by quota guard")

    # ---- staging -> archive --------------------------------------------
    async def move_loop(self) -> None:
        while not self.stopping:
            await asyncio.sleep(MOVE_EVERY_S)
            # in a thread: naming a piece probes its length
            for cam in list(self.cameras):
                await asyncio.to_thread(self._move, cam)
            if COMPOSITE:
                await asyncio.to_thread(self._move, COMBINED)

    def _move(self, cam: int | str) -> None:
        stage = STAGE / str(cam)
        try:
            entries = list(os.scandir(stage))
        except (FileNotFoundError, NotADirectoryError):
            return
        cutoff = time.time() - SEGMENT_IDLE_S
        ends = piece_ends(stage)
        for entry in entries:
            try:
                if not entry.is_file() or not entry.name.endswith(".ts"):
                    continue
                st = entry.stat()
                if st.st_size == 0 or st.st_mtime > cutoff:
                    continue
                name = entry.name
                if name.startswith("p"):
                    # a pipeline piece: finished once it is in its list, and
                    # named after its first stamp (= wall-clock time)
                    end = ends.get(name)
                    if end is None and st.st_mtime > time.time() - 6 * SEGMENT_S:
                        continue               # still being written
                    secs = media_seconds(Path(entry.path)) or SEGMENT_S
                    # orphan of a crash (not in a list): its last write ~ its end
                    when = (end if end is not None else st.st_mtime) - secs
                    name = time.strftime("%Y%m%d-%H%M%S", time.localtime(when)) + ".ts"
                else:
                    when = parse_segment_name(name) or st.st_mtime
                dest_dir = hour_dir(str(cam), when)
                dest_dir.mkdir(parents=True, exist_ok=True)
                os.replace(entry.path, dest_dir / name)
                if isinstance(cam, int) and cam in self.cameras:
                    self.cameras[cam].segments += 1
            except FileNotFoundError:
                continue
            except OSError as e:
                log(f"move {entry.name}: {e}")

    # ---- composite ------------------------------------------------------
    async def composite_loop(self) -> None:
        """Build the side-by-side minute from the two archived per-camera minutes."""
        while not self.stopping:
            await asyncio.sleep(6)
            if not COMPOSITE or self.paused:
                continue
            try:
                await self._composite_pass()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log(f"composite: {type(e).__name__}: {e}")

    def _pieces(self, cam: int, since: float) -> list[tuple[float, float, Path]]:
        """(start, end, path) of a camera's archived pieces from `since` on, by start."""
        out = []
        t = since - 3600
        dirs = set()
        while t <= time.time() + 3600:
            dirs.add(hour_dir(str(cam), t))
            t += 3600
        for d in dirs:
            for f in d.glob("*.ts"):
                start = parse_segment_name(f.name)
                if start is None or start < since - 2 * SEGMENT_S:
                    continue
                secs = self.piece_secs.get(f)
                if secs is None:
                    secs = self.piece_secs[f] = media_seconds(f) or 0.0
                if secs > 0:
                    out.append((start, start + secs, f))
        return sorted(out)

    def _composite_jobs(self, limit: int = 30) -> list[tuple[float, list[list[tuple[Path, float, float]]]]]:
        """Wall-clock minutes not built yet, each camera's (piece, from, to) windows covering it.

        Every camera pipeline cuts its own pieces at its own seconds, so a
        minute is cut out of whichever pieces cover it: the tiles then line up
        to the second. Only minutes every camera has fully passed are built."""
        ids = [cam.device_id for cam in self.cameras.values()]
        if len(ids) < 2:
            return []
        since = (time.time() - 2 * 3600) // 60 * 60
        pieces = {i: self._pieces(i, since) for i in ids}
        if any(not p for p in pieces.values()):
            return []
        done_until = min(p[-1][1] for p in pieces.values())      # every camera has passed this
        jobs = []
        m = since
        while m + 60 <= done_until and len(jobs) < limit:
            name = time.strftime("%Y%m%d%H%M00.ts", time.localtime(m))
            if not (hour_dir(COMBINED, m) / name).exists() and name not in self.composite_failed:
                tiles = [[(f, max(0.0, m - st), min(en, m + 60) - st) for st, en, f in pieces[i]
                          if st < m + 60 and en > m and min(en, m + 60) - max(st, m) >= 0.5] for i in ids]
                if any(tiles):
                    jobs.append((m, tiles))
            m += 60
        # forget lengths of pieces that left the window
        for f in [f for f in self.piece_secs if not f.exists()]:
            self.piece_secs.pop(f, None)
        return jobs

    async def _composite_pass(self) -> None:
        # one at a time, oldest first: keep CPU well under a core
        jobs = await asyncio.to_thread(self._composite_jobs)
        for minute, tiles in jobs:
            await self._composite(minute, tiles)

    async def _has_audio(self, path: Path) -> bool:
        proc = await asyncio.create_subprocess_exec(
            FFPROBE, "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0",
            str(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await proc.communicate()
        return bool(out.strip())

    async def _composite(self, minute: float, tiles: list[list[tuple[Path, float, float]]]) -> None:
        out = STAGE / COMBINED
        out.mkdir(parents=True, exist_ok=True)
        name = time.strftime("%Y%m%d%H%M00.ts", time.localtime(minute))
        work = out / ".work" / name
        work.parent.mkdir(exist_ok=True)
        # lowest CPU priority: it can wait, the live pipelines can't
        args = ["nice", "-n", "19", FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin"]
        files = [f for tile in tiles for f, _, _ in tile]
        voiced = all([await self._has_audio(f) for f in files])
        graph, n = [], 0
        for c, tile in enumerate(tiles):
            ins = []
            for f, frm, to in tile:
                # no input seek: a piece has one keyframe, at its start, so a
                # seek lands where nothing decodes. Decode it and trim instead.
                args += ["-i", str(f)]
                ins.append((n, frm, to))
                n += 1
            # where this camera's footage starts inside the minute (black/silence before)
            lead = 0.0
            if tile:
                lead = max(0.0, parse_segment_name(tile[0][0].name) + tile[0][1] - minute)
            if not ins:
                graph.append(f"color=black:s=640x720:r={FPS}:d=60[v{c}]")
                if voiced:
                    graph.append(f"anullsrc=r=16000:cl=mono,atrim=duration=60[a{c}]")
                continue
            # each window from zero (a pipeline's first piece keeps its
            # pipeline-relative stamps), then joined
            for i, frm, to in ins:
                graph.append(f"[{i}:v]setpts=PTS-STARTPTS,trim=start={frm:.3f}:end={to:.3f},"
                             f"setpts=PTS-STARTPTS[iv{i}]")
                if voiced:
                    graph.append(f"[{i}:a]asetpts=PTS-STARTPTS,atrim=start={frm:.3f}:end={to:.3f},"
                                 f"asetpts=PTS-STARTPTS[ia{i}]")
            src = "".join(f"[iv{i}]" + (f"[ia{i}]" if voiced else "") for i, _, _ in ins)
            graph.append(f"{src}concat=n={len(ins)}:v=1:a={1 if voiced else 0}[cv{c}]" + (f"[ca{c}]" if voiced else ""))
            graph.append(f"[cv{c}]fps={FPS},scale=640:720,format=yuv420p,"
                         f"tpad=start_duration={lead:.3f}:stop_mode=clone:stop_duration=60,"
                         f"trim=duration=60,setpts=PTS-STARTPTS[v{c}]")
            if voiced:
                graph.append(f"[ca{c}]adelay={int(lead * 1000)}:all=1,apad,atrim=duration=60,"
                             f"asetpts=PTS-STARTPTS[a{c}]")
        graph.append("".join(f"[v{c}]" for c in range(len(tiles))) + f"hstack=inputs={len(tiles)}[out]")
        if voiced:
            # both cameras' sound, mixed: the composite is the "what happened" view
            graph.append("".join(f"[a{c}]" for c in range(len(tiles))) +
                         f"amix=inputs={len(tiles)}:duration=longest:normalize=0[aout]")
        audio = ["-map", "[aout]", "-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ac", "1"] if voiced else ["-an"]
        args += ["-filter_complex", ";".join(graph), "-map", "[out]", *audio,
                 "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage,zerolatency", "-crf", COMPOSITE_CRF, "-threads", "1",
                 "-g", str(int(float(FPS)) * SEGMENT_S), "-t", "60", "-f", "mpegts", str(work)]
        proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await asyncio.wait_for(proc.communicate(), 240)
            if proc.returncode == 0:
                # the picture chain starts later than the sound, and ffmpeg
                # then writes ~40 s of sound first: a plain probe finds no
                # picture. A copy-only pass interleaves the two properly.
                proc = await asyncio.create_subprocess_exec(
                    "nice", "-n", "19", FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
                    "-analyzeduration", "70M", "-probesize", "20M", "-i", str(work),
                    "-map", "0", "-c", "copy", "-max_interleave_delta", "120000000", "-f", "mpegts",
                    str(work.with_suffix(".mux.ts")),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
                _, err = await asyncio.wait_for(proc.communicate(), 120)
                if proc.returncode == 0:
                    os.replace(work.with_suffix(".mux.ts"), out / name)
        except asyncio.TimeoutError:
            proc.kill()
            log(f"composite {name}: timed out")
        finally:
            work.unlink(missing_ok=True)
            work.with_suffix(".mux.ts").unlink(missing_ok=True)
        if proc.returncode != 0:
            log(f"composite {name}: ffmpeg rc {proc.returncode}: {err.decode(errors='replace').strip()[-200:]}")
            self.composite_failed.add(name)

    def prune_once(self, now: float | None = None, force_until_bytes: int | None = None) -> int:
        """Delete whole hour dirs older than RETENTION_DAYS. Returns dirs removed."""
        now = time.time() if now is None else now
        cutoff = now - RETENTION_DAYS * 86400
        removed = 0
        if not ARCHIVE.exists():
            return 0
        hours: list[tuple[float, Path]] = []
        for cam_dir in ARCHIVE.iterdir():
            if not cam_dir.is_dir():
                continue
            for hour in sorted(cam_dir.glob("*/*/*/*")):
                if not hour.is_dir():
                    continue
                try:
                    stamp = time.mktime(time.strptime(
                        "%s%s%s%s" % (hour.parent.parent.parent.name, hour.parent.parent.name,
                                      hour.parent.name, hour.name), "%Y%m%d%H"))
                except ValueError:
                    continue
                hours.append((stamp, hour))
        # retention
        for stamp, hour in sorted(hours):
            if stamp >= cutoff:
                break
            shutil.rmtree(hour, ignore_errors=True)
            removed += 1
        # quota: keep pruning hardest, oldest first, until under the limit
        if force_until_bytes is not None:
            total = tree_bytes(ARCHIVE)
            for _stamp, hour in sorted(hours):
                if total <= force_until_bytes:
                    break
                if not hour.exists():
                    continue
                size = tree_bytes(hour)
                shutil.rmtree(hour, ignore_errors=True)
                total -= size
                removed += 1
        # drop now-empty date/month/year dirs
        for dirpath, dirnames, filenames in os.walk(ARCHIVE, topdown=False):
            p = Path(dirpath)
            if p != ARCHIVE and p.is_dir() and not filenames and not dirnames:
                try:
                    if not any(p.iterdir()):
                        p.rmdir()
                except OSError:
                    pass
        self.pruned_up_to = cutoff
        return removed

    def usage_gb(self) -> float:
        return tree_bytes(ARCHIVE) / 1e9

    async def prune_loop(self) -> None:
        while not self.stopping:
            try:
                removed = await asyncio.to_thread(self.prune_once)
                if removed:
                    log(f"retention: removed {removed} hour dirs older than {RETENTION_DAYS:g}d")
            except Exception as e:
                log(f"prune: {type(e).__name__}: {e}")
            await asyncio.sleep(PRUNE_EVERY_S)

    async def quota_loop(self) -> None:
        while not self.stopping:
            await asyncio.sleep(QUOTA_EVERY_S)
            try:
                used = await asyncio.to_thread(self.usage_gb)
                free = await asyncio.to_thread(lambda: disk_free_gb(ARCHIVE))
            except OSError as e:
                log(f"quota: {type(e).__name__}: {e}")
                continue
            over = used > MAX_GB or free < MIN_FREE_GB
            if over and not self.paused:
                self.paused = True
                self.pause_reason = f"used {used:.1f}G > {MAX_GB:g}G" if used > MAX_GB else f"only {free:.1f}G free"
                log(f"quota guard: pausing capture ({self.pause_reason})")
                await self._drop_writers()
                target = int(min(MAX_GB * QUOTA_RESUME, used) * 1e9)
                removed = await asyncio.to_thread(self.prune_once, None, target)
                log(f"quota guard: pruned {removed} hour dirs, now {await asyncio.to_thread(self.usage_gb):.1f}G")
            elif self.paused and not over:
                self.paused = False
                self.pause_reason = ""
                log("quota guard: resumed")

    async def _drop_writers(self) -> None:
        for cam in self.cameras.values():
            if cam.pipe:
                pipe, cam.pipe = cam.pipe, None
                await pipe.stop()

    def clean_startup(self) -> None:
        """Remove zero-byte and stale partial segments left by a previous run."""
        for root in (STAGE, ARCHIVE):
            if not root.exists():
                continue
            for dirpath, _dirs, files in os.walk(root):
                for f in files:
                    if not f.endswith(".ts"):
                        continue
                    p = Path(dirpath) / f
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    if st.st_size == 0:
                        p.unlink(missing_ok=True)

    # ---- http -----------------------------------------------------------
    def call_for(self, device_id: int) -> IotCall | None:
        """The live call currently feeding a camera, if it is up."""
        cam = self.cameras.get(device_id)
        return cam.call if cam and cam.call and not cam.call._failed.done() else None

    def guarded(self, request: web.Request) -> None:
        if not TOKEN:
            return
        supplied = request.cookies.get("bt") or request.query.get("t") or ""
        bearer = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if not any(hmac.compare_digest(x, TOKEN) for x in (supplied, bearer) if x):
            raise web.HTTPUnauthorized(text="token required")


def redact(text: str) -> str:
    """The token rides in ?t= on many URLs; never let it reach a log."""
    return re.sub(r"([?&]t=)[^&\s\"]*", r"\1***", text)


class AccessLogger(AbstractAccessLogger):
    """aiohttp's access log, without the token and without the media firehose."""

    def log(self, request: web.BaseRequest, response: web.StreamResponse, time: float) -> None:
        path = request.path
        if request.method == "GET" and (path.startswith("/media/") or path.endswith(".ts") or path == "/ping"):
            return
        self.logger.info('%s "%s %s" %s %s %.2fs', request.remote, request.method, redact(request.path_qs),
                         response.status, response.body_length, time)


@web.middleware
async def remember_token(request: web.Request, handler):
    response = await handler(request)
    if TOKEN and request.query.get("t") == TOKEN:
        response.set_cookie("bt", TOKEN, path="/", httponly=True, samesite="Lax", max_age=86400)
    return response


def hour_manifest(cam: str, y: int, mo: int, d: int, h: int) -> dict:
    directory = ARCHIVE / cam / f"{y:04d}" / f"{mo:02d}" / f"{d:02d}" / f"{h:02d}"
    items = []
    if directory.is_dir():
        for f in sorted(directory.glob("*.ts")):
            when = parse_segment_name(f.name)
            if when is None:
                continue
            items.append({"name": f.name, "at": when, "size": f.stat().st_size,
                          "secs": SEGMENT_S, "url": f"/media/{cam}/{y:04d}/{mo:02d}/{d:02d}/{h:02d}/{f.name}"})
    total = sum(i["secs"] for i in items)
    return {"cam": cam, "day": f"{y:04d}-{mo:02d}-{d:02d}", "hour": h, "items": items, "secs": total}


def list_days() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    if not ARCHIVE.exists():
        return out
    for cam_dir in sorted(ARCHIVE.iterdir()):
        if not cam_dir.is_dir():
            continue
        days = set()
        for f in cam_dir.glob("*/*/*"):
            if f.is_dir():
                days.add(f"{f.parent.parent.name}-{f.parent.name}-{f.name}")
        out[cam_dir.name] = sorted(days, reverse=True)
    return out


def list_hours(cam: str, day: str) -> list[dict]:
    try:
        y, mo, d = (int(x) for x in day.split("-"))
    except ValueError:
        return []
    base = ARCHIVE / cam / f"{y:04d}" / f"{mo:02d}" / f"{d:02d}"
    out = []
    if not base.is_dir():
        return out
    for hour in sorted(base.iterdir()):
        if not hour.is_dir() or not hour.name.isdigit():
            continue
        files = list(hour.glob("*.ts"))
        out.append({"hour": int(hour.name), "segments": len(files),
                    "bytes": sum(f.stat().st_size for f in files)})
    return out


def find_at(cam: str, when: float) -> dict | None:
    """The segment covering a moment, and where the moment sits inside it.

    Searches the hour the timestamp falls in, then its neighbours, so a seek a
    second either side of a boundary still resolves.
    """
    for offset in (0, -3600, 3600):
        y, mo, d, h = now_parts(when + offset)
        directory = ARCHIVE / cam / f"{y:04d}" / f"{mo:02d}" / f"{d:02d}" / f"{h:02d}"
        if not directory.is_dir():
            continue
        for f in sorted(directory.glob("*.ts")):
            start = parse_segment_name(f.name)
            if start is None:
                continue
            # segments run SEGMENT_S from their name; allow slack for jitter
            if start - 1 <= when < start + SEGMENT_S + 1:
                return {"cam": cam, "name": f.name, "at": start,
                        "offset": max(0.0, when - start), "secs": SEGMENT_S,
                        "url": f"/media/{cam}/{y:04d}/{mo:02d}/{d:02d}/{h:02d}/{f.name}"}
    return None


PROFILES = {"Constrained Baseline": "42c0", "Baseline": "4200", "Main": "4d40", "High": "6400"}


async def probe_rung(seg: Path) -> tuple[int, int, str] | None:
    """(width, height, RFC 6381 codecs) of one live segment."""
    proc = await asyncio.create_subprocess_exec(
        FFPROBE, "-v", "error", "-show_entries", "stream=codec_type,width,height,profile,level",
        "-of", "json", str(seg), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await proc.communicate()
    try:
        streams = json.loads(out or b"{}").get("streams", [])
    except ValueError:
        return None
    video = next((x for x in streams if x.get("codec_type") == "video"), None)
    if not video or not video.get("width"):
        return None
    codecs = "avc1.%s%02x" % (PROFILES.get(video.get("profile"), "42c0"), int(video.get("level") or 31))
    if any(x.get("codec_type") == "audio" for x in streams):
        codecs += ",mp4a.40.2"
    return int(video["width"]), int(video["height"]), codecs


def make_app(rec: Recorder) -> web.Application:
    app = web.Application(middlewares=[remember_token])
    routes = web.RouteTableDef()

    @routes.get("/")
    async def index(request: web.Request) -> web.StreamResponse:
        rec.guarded(request)
        raise web.HTTPFound("/archive" + ("?t=" + TOKEN if TOKEN else ""))

    @routes.get("/archive")
    async def archive_page(request: web.Request) -> web.StreamResponse:
        rec.guarded(request)
        page = (HERE / "static" / "archive.html").read_text(encoding="utf-8")
        return web.Response(text=page.replace("{{TOKEN}}", TOKEN).replace("{{BRIDGE}}", BRIDGE_URL),
                            content_type="text/html")

    @routes.get("/archive/api/days")
    async def api_days(request: web.Request) -> web.Response:
        rec.guarded(request)
        return web.json_response({"cams": {d: n for d, n in rec.names.items() if True} | (
            {COMBINED: "Both"} if COMPOSITE else {}), "days": await asyncio.to_thread(list_days)})

    @routes.get("/archive/api/hours")
    async def api_hours(request: web.Request) -> web.Response:
        rec.guarded(request)
        cam, day = request.query.get("cam", ""), request.query.get("day", "")
        if cam not in {str(d) for d in rec.names} and cam != COMBINED:
            raise web.HTTPNotFound(text="unknown camera")
        return web.json_response({"hours": await asyncio.to_thread(list_hours, cam, day)})

    @routes.get("/archive/api/hour")
    async def api_hour(request: web.Request) -> web.Response:
        rec.guarded(request)
        cam = request.query.get("cam", "")
        try:
            y, mo, d, h = (int(x) for x in (request.query["date"] + "-" + request.query["hour"]).split("-"))
        except (KeyError, ValueError):
            raise web.HTTPBadRequest(text="date and hour required")
        return web.json_response(await asyncio.to_thread(hour_manifest, cam, y, mo, d, h))

    @routes.get("/media/{cam}/{y}/{mo}/{d}/{h}/{name}")
    async def media(request: web.Request) -> web.StreamResponse:
        rec.guarded(request)
        m = request.match_info
        if not m["name"].endswith(".ts") or "/" in m["name"]:
            raise web.HTTPNotFound()
        rel = Path(m["cam"]) / m["y"] / m["mo"] / m["d"] / m["h"] / m["name"]
        src = ARCHIVE / rel
        if not src.exists():
            raise web.HTTPNotFound(text="segment gone")
        cached = CACHE / rel.with_suffix(".mp4")
        if not cached.exists():
            cached.parent.mkdir(parents=True, exist_ok=True)
            tmp = cached.with_suffix(".part.mp4")
            proc = await asyncio.create_subprocess_exec(
                # 1 fps video: the default 5 s probe can miss the picture size
                "nice", "-n", "10", FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
                "-analyzeduration", "70M", "-probesize", "20M", "-i", str(src),
                "-c", "copy", "-movflags", "+faststart", "-f", "mp4", "-y", str(tmp),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            await proc.wait()
            if proc.returncode != 0:
                tmp.unlink(missing_ok=True)
                # fall back to the raw transport stream
                return web.FileResponse(src, headers={"Content-Type": "video/mp2t"})
            os.replace(tmp, cached)
        return web.FileResponse(cached, headers={
            "Content-Type": "video/mp4", "Cache-Control": "private, max-age=86400",
            "Accept-Ranges": "bytes"})

    # ---- live -----------------------------------------------------------
    # The live renditions are cut by the same ffmpeg that writes the archive,
    # so these are plain file reads; there is no separate pipeline to start.

    def touch_live(device_id: int) -> None:
        cam = rec.cameras.get(device_id)
        if cam:
            cam.last_view = time.monotonic()

    def live_path(device_id: int, *parts: str) -> Path:
        return LIVE_ROOT.joinpath(str(device_id), *parts)

    masters: dict[int, tuple[float, str]] = {}

    async def live_master_text(device_id: int) -> str | None:
        """Master playlist for the rungs, built from what ffmpeg actually wrote.

        Each rung is its own HLS output, so there is no muxer-made master.
        Resolution and codec come from one probed segment per rung, cached
        until the camera's pipeline restarts (its live dir is recreated)."""
        root = live_path(device_id)
        try:
            born = root.stat().st_mtime
        except FileNotFoundError:
            return None
        hit = masters.get(device_id)
        if hit and hit[0] == born:
            return hit[1]
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-INDEPENDENT-SEGMENTS"]
        for i, width in enumerate(LIVE_LADDER):
            segs = sorted(root.joinpath(str(i)).glob("*.ts"), key=lambda p: p.stat().st_mtime)
            if not root.joinpath(str(i), "index.m3u8").exists() or len(segs) < 2:
                return None
            info = await probe_rung(segs[-2])
            if not info:
                return None
            w, h, codecs = info
            rate = int(LIVE_BITRATE.get(width, "400k").rstrip("k")) * 1000 + (40000 if AUDIO else 0)
            lines += [f'#EXT-X-STREAM-INF:BANDWIDTH={int(rate * 1.1)},RESOLUTION={w}x{h},CODECS="{codecs}"',
                      f"{i}/index.m3u8"]
        text = "\n".join(lines) + "\n"
        masters[device_id] = (born, text)
        return text

    @routes.get("/cam/{device_id}/index.m3u8")
    async def live_master(request: web.Request) -> web.StreamResponse:
        rec.guarded(request)
        device_id = int(request.match_info["device_id"])
        touch_live(device_id)
        if device_id not in rec.cameras:
            raise web.HTTPNotFound(text="unknown camera")
        text = await live_master_text(device_id)
        if not text:
            # recording is starting up (or paused); report that as "not ready"
            raise web.HTTPServiceUnavailable(text="live rendition not ready")
        return web.Response(text=text, headers={
            "Content-Type": "application/vnd.apple.mpegurl", "Cache-Control": "no-store"})

    @routes.get(r"/cam/{device_id}/{rung:\d+}/index.m3u8")
    async def live_playlist(request: web.Request) -> web.StreamResponse:
        rec.guarded(request)
        device_id = int(request.match_info["device_id"])
        touch_live(device_id)
        path = live_path(device_id, request.match_info["rung"], "index.m3u8")
        if not path.exists():
            raise web.HTTPServiceUnavailable(text="live rendition not ready")
        return web.FileResponse(path, headers={
            "Content-Type": "application/vnd.apple.mpegurl", "Cache-Control": "no-store"})

    @routes.get(r"/cam/{device_id}/{rung:\d+}/{segment:\d+}.ts")
    async def live_segment(request: web.Request) -> web.StreamResponse:
        rec.guarded(request)
        device_id = int(request.match_info["device_id"])
        touch_live(device_id)
        # HLS names its segments relative to the playlist, but the route puts
        # the rung in the path, so the client requests e.g. /cam/1/0/5.ts
        path = live_path(device_id, request.match_info["rung"], request.match_info["segment"] + ".ts")
        if not path.exists():
            raise web.HTTPNotFound(text="segment gone")
        return web.FileResponse(path, headers={
            "Content-Type": "video/mp2t", "Cache-Control": "no-store"})

    # ---- ptz ------------------------------------------------------------
    @routes.post("/cam/{device_id}/ptz")
    async def ptz(request: web.Request) -> web.Response:
        """Turn the camera one step: ?dir=left|right|up|down, ?steps=<1..30>.

        The camera's app swipes one step at a time and the motor MCU needs a
        gap between them; steps are queued through the live call's KCP channel
        with PTZ_STEP_S between them, so a held button pans smoothly instead of
        firing a burst the camera collapses. Only the direction options exist:
        no speed, no stop, no absolute position, no presets."""
        rec.guarded(request)
        device_id = request.match_info["device_id"]
        if device_id == COMBINED:
            raise web.HTTPNotFound(text="combined has no motor")
        try:
            device_id = int(device_id)
        except ValueError:
            raise web.HTTPNotFound(text="unknown camera")
        if device_id not in rec.cameras:
            raise web.HTTPNotFound(text="unknown camera")
        direction = request.query.get("dir", "").lower()
        if direction not in iot_media.PTZ_OPTIONS:
            raise web.HTTPBadRequest(text="dir must be left, right, up or down")
        try:
            steps = max(1, min(int(request.query.get("steps", "1")), 30))
        except ValueError:
            raise web.HTTPBadRequest(text="steps must be a number")
        call = rec.call_for(device_id)
        if not call:
            raise web.HTTPServiceUnavailable(text="camera not connected")
        for i in range(steps):
            if call is not rec.call_for(device_id):
                break
            call.ptz(direction)
            if i + 1 < steps:
                await asyncio.sleep(PTZ_STEP_S)
        return web.json_response({"dir": direction, "steps": steps})

    def camera_of(request: web.Request) -> int:
        """The numeric camera id of /cam/{device_id}/..., or 404."""
        device_id = request.match_info["device_id"]
        if device_id == COMBINED:
            raise web.HTTPNotFound(text="combined is not a camera")
        try:
            device_id = int(device_id)
        except ValueError:
            raise web.HTTPNotFound(text="unknown camera")
        if device_id not in rec.cameras:
            raise web.HTTPNotFound(text="unknown camera")
        return device_id

    def session_now():
        session = rec.link.session
        if not rec.link.healthy or session is None:
            raise web.HTTPServiceUnavailable(text="cloud session not up")
        return session

    # ---- thing model (raw) ------------------------------------------------
    @routes.get("/cam/{device_id}/model")
    async def model_read(request: web.Request) -> web.Response:
        """The camera's thing model as the IoTVideo server holds it
        (?path= a leaf, empty for all), plus the reports the camera pushed."""
        rec.guarded(request)
        device_id = camera_of(request)
        session = session_now()
        path = request.query.get("path", "")
        try:
            text = await session.model(device_id, path)
        except IotError as e:
            raise web.HTTPServiceUnavailable(text=str(e))
        try:
            model = json.loads(text) if text else None
        except ValueError:
            model = text
        reports = {k: {"json": v, "at": t} for k, (v, t) in session.model_reports.get(device_id, {}).items()}
        return web.json_response({"path": path, "model": model, "reports": reports})

    # ---- light / siren / night vision ------------------------------------
    @routes.get("/cam/{device_id}/controls")
    async def controls(request: web.Request) -> web.Response:
        """Current light / siren / night-vision state (null = unknown)."""
        rec.guarded(request)
        device_id = camera_of(request)
        session = session_now()
        state = await read_controls(session, device_id)
        return web.json_response(state)

    async def read_controls(session, device_id: int) -> dict:
        out = {"light": None, "siren": None, "night": None, "night_modes": list(NIGHT_MODES),
               # PTZ moves nothing on these cameras (CONTROLS_HANDOVER.md §3); talk see TALK_HANDOVER.md
               "ptz": False, "talk": TALK_READY}
        try:
            model = json.loads(await session.model(device_id, "") or "{}")
        except (IotError, ValueError):
            model = {}
        action, writable = model.get("Action", {}), model.get("ProWritable", {})
        light = action.get("whiteLightCtrl", {}).get("stVal")
        if light is not None:
            out["light"] = bool(light)
        mode = writable.get("nightViewModeV2", {}).get("setVal", {}).get("enable")
        out["night"] = NIGHT_BY_VALUE.get(mode)
        # the server's copy of an Action is not updated when the camera acts;
        # the camera's own notice on the live call (or our last command) is newer
        known = rec.controls.setdefault(device_id, {})
        call = rec.call_for(device_id)
        notice = call.notices.get(NOTICE_LIGHT) if call else None
        if notice and "whiteLightStatus" in notice[0].get("data", {}):
            known["light"] = (bool(notice[0]["data"]["whiteLightStatus"]), notice[1])
        for key in ("light", "siren"):
            if key in known:
                out[key] = known[key][0]
        if out["siren"] is None:
            out["siren"] = False if device_id not in rec.siren_stops else True
        return out

    async def act(device_id: int, path: str, value: str) -> None:
        session = session_now()
        try:
            body = await session.set_model(device_id, path, value)
        except IotError as e:
            raise web.HTTPServiceUnavailable(text=str(e))
        code = iot.model_set_error(body)
        if code:
            raise web.HTTPServiceUnavailable(text=f"camera refused (code {code})")

    def flag(request: web.Request) -> bool:
        on = request.query.get("on", "")
        if on not in ("0", "1"):
            raise web.HTTPBadRequest(text="on must be 1 or 0")
        return on == "1"

    @routes.post("/cam/{device_id}/light")
    async def light(request: web.Request) -> web.Response:
        """?on=1|0: the camera's white light (thing-model Action.whiteLightCtrl)."""
        rec.guarded(request)
        device_id = camera_of(request)
        on = flag(request)
        await act(device_id, "Action.whiteLightCtrl", json.dumps({"stVal": int(on)}))
        rec.controls.setdefault(device_id, {})["light"] = (on, time.time())
        return web.json_response({"light": on})

    @routes.post("/cam/{device_id}/siren")
    async def siren(request: web.Request) -> web.Response:
        """?on=1|0: the deterrent siren (Action.expelCtrl). On stops by itself
        after SIREN_MAX_S as a safety net."""
        rec.guarded(request)
        device_id = camera_of(request)
        on = flag(request)
        old = rec.siren_stops.pop(device_id, None)
        if old:
            old.cancel()
        await act(device_id, "Action.expelCtrl", json.dumps({"stVal": int(on)}))
        rec.controls.setdefault(device_id, {})["siren"] = (on, time.time())
        if on:
            async def stop_later() -> None:
                await asyncio.sleep(SIREN_MAX_S)
                try:
                    await rec.link.session.set_model(device_id, "Action.expelCtrl", '{"stVal":0}')
                    log(f"{device_id}: siren stopped after {SIREN_MAX_S:g}s")
                except Exception as e:
                    log(f"{device_id}: siren auto-stop failed: {e}")
                rec.controls.setdefault(device_id, {})["siren"] = (False, time.time())
                rec.siren_stops.pop(device_id, None)
            rec.siren_stops[device_id] = asyncio.create_task(stop_later())
        return web.json_response({"siren": on, "auto_off_s": SIREN_MAX_S if on else None})

    @routes.post("/cam/{device_id}/night")
    async def night(request: web.Request) -> web.Response:
        """?mode=<one of NIGHT_MODES>: ProWritable.nightViewModeV2."""
        rec.guarded(request)
        device_id = camera_of(request)
        mode = request.query.get("mode", "")
        if mode not in NIGHT_MODES:
            raise web.HTTPBadRequest(text="mode must be one of " + ", ".join(NIGHT_MODES))
        await act(device_id, "ProWritable.nightViewModeV2",
                  json.dumps({"setVal": {"enable": NIGHT_MODES[mode], "resv": 0}}, separators=(",", ":")))
        return web.json_response({"night": mode})

    # ---- talk-back --------------------------------------------------------
    talks = _talk.TalkManager(idle_s=TALK_IDLE_S)

    async def talk_ctx(app):
        reaper = asyncio.create_task(talks.run(rec.call_for))
        yield
        reaper.cancel()
        await talks.close()
    app.cleanup_ctx.append(talk_ctx)

    def talk_factory(codec, user_channel):
        def make(call):
            if not getattr(call, "_talk_hooked", False):
                call.user_data_hooks.append(lambda body, c=call: talks.on_user_data(c, body))
                call._talk_hooked = True
            return call.talk_session(user_channel=user_channel, codec=codec, ffmpeg=FFMPEG, gain_db=TALK_GAIN_DB)
        return make

    @routes.post("/cam/{device_id}/talk/start")
    async def talk_start(request: web.Request) -> web.Response:
        """Open a talk session: one talker per camera (409 while another is
        active), auto-stopped after TALK_IDLE_S without a chunk.
        ?codec= / ?user= override TALK_CODEC / TALK_USER_CHANNEL (testing)."""
        rec.guarded(request)
        cam = camera_of(request)
        codec_name = request.query.get("codec", TALK_CODEC)
        user_channel = request.query.get("user", TALK_USER_CHANNEL)
        if codec_name not in _talk.CODECS or user_channel not in ("control", "data"):
            raise web.HTTPBadRequest(text="codec must be one of " + ", ".join(_talk.CODECS) + "; user control|data")
        codec = _talk.CODECS[codec_name]
        call = rec.call_for(cam)
        if not call:
            raise web.HTTPServiceUnavailable(text="camera not connected")
        try:
            sid = await talks.start(cam, call, talk_factory(codec, user_channel))
        except _talk.TalkBusy:
            raise web.HTTPConflict(text="someone else is talking")
        except RuntimeError as e:
            raise web.HTTPInternalServerError(text=str(e))
        log(f"{cam}: talk start ({codec.name} {codec.sample_rate} Hz, command on {user_channel}, "
            f"gain {TALK_GAIN_DB:g} dB)")
        return web.json_response({"session": sid, "codec": codec.name, "rate": _talk.INPUT_RATE,
                                  "idle_s": TALK_IDLE_S, "max_chunk": TALK_MAX_CHUNK},
                                 headers={"Cache-Control": "no-store"})

    @routes.post("/cam/{device_id}/talk/chunk")
    async def talk_chunk(request: web.Request) -> web.Response:
        """?s=<session>, body: raw PCM s16le mono 16 kHz, even length, <= 2 s."""
        rec.guarded(request)
        cam = camera_of(request)
        if (request.content_length or 0) > TALK_MAX_CHUNK:
            raise web.HTTPRequestEntityTooLarge(max_size=TALK_MAX_CHUNK, actual_size=request.content_length)
        pcm = await request.read()
        if len(pcm) > TALK_MAX_CHUNK:
            raise web.HTTPRequestEntityTooLarge(max_size=TALK_MAX_CHUNK, actual_size=len(pcm))
        if len(pcm) % 2:
            raise web.HTTPBadRequest(text="PCM must be s16le (even length)")
        call = rec.call_for(cam)
        try:
            stats = await talks.chunk(cam, request.query.get("s", ""), pcm, call=call)
        except _talk.TalkGone:
            if not call:
                raise web.HTTPServiceUnavailable(text="camera not connected")
            raise web.HTTPNotFound(text="talk session ended")
        except RuntimeError as e:          # the encoder died
            raise web.HTTPInternalServerError(text=str(e))
        return web.json_response(stats.as_dict(), headers={"Cache-Control": "no-store"})

    @routes.post("/cam/{device_id}/talk/stop")
    async def talk_stop(request: web.Request) -> web.Response:
        """?s=<session>: flush what is queued, then tell the camera to stop."""
        rec.guarded(request)
        cam = camera_of(request)
        try:
            stats = await talks.stop(cam, request.query.get("s", ""))
        except _talk.TalkGone:
            raise web.HTTPNotFound(text="talk session ended")
        log(f"{cam}: talk stop {stats.as_dict()}")
        return web.json_response(stats.as_dict(), headers={"Cache-Control": "no-store"})

    @routes.get("/archive/api/at")
    async def api_at(request: web.Request) -> web.Response:
        """Resolve a moment to the segment that contains it.

        ?at=<epoch seconds, float ok>  or  ?day=YYYY-MM-DD&time=HH:MM:SS
        ?cam=<id | combined>. Answers 404 when nothing covers that moment.
        """
        rec.guarded(request)
        cam = request.query.get("cam", "")
        if cam not in {str(d) for d in rec.names} and cam != COMBINED:
            raise web.HTTPNotFound(text="unknown camera")
        raw = request.query.get("at", "")
        if raw:
            try:
                when = float(raw)
            except ValueError:
                raise web.HTTPBadRequest(text="at must be epoch seconds")
        else:
            day, clock = request.query.get("day", ""), request.query.get("time", "")
            try:
                when = time.mktime(time.strptime(f"{day} {clock}", "%Y-%m-%d %H:%M:%S"))
            except ValueError:
                raise web.HTTPBadRequest(text="at, or day and time required")
        found = await asyncio.to_thread(find_at, cam, when)
        if not found:
            raise web.HTTPNotFound(text="nothing recorded at that moment")
        return web.json_response(found)

    @routes.get("/ping")
    async def ping(request: web.Request) -> web.Response:
        return web.json_response({
            "ok": True,
            "paused": rec.paused, "reason": rec.pause_reason,
            "session": {"up": rec.link.healthy, "kicks": rec.link.kicks},
            "cams": {d: {"running": c.running, "units": c.units, "segments": c.segments,
                         "error": c.error, "uptime_s": round(time.monotonic() - c.started_at),
                         "ffmpeg": bool(c.pipe and c.pipe.alive()),
                         # seconds since the camera last sent a picture (live shows a frozen frame meanwhile)
                         "picture_age_s": round(time.monotonic() - c.pipe.fed, 1) if c.pipe else None,
                         # the camera's own keyframe interval (median of the last 20)
                         "keyframe_every_s": round(sorted(c.pipe.gaps)[len(c.pipe.gaps) // 2], 1)
                         if c.pipe and c.pipe.gaps else None}
                     for d, c in rec.cameras.items()},
        })

    app.add_routes(routes)
    return app


async def main() -> None:
    if not os.environ.get("YOSEE_EMAIL") or not os.environ.get("YOSEE_PASSWORD"):
        raise SystemExit("YOSEE_EMAIL / YOSEE_PASSWORD required")
    # the protocol layer logs through logging; LOG_LEVEL=INFO surfaces its
    # talk about records (control, user data) next to our own prints
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "WARNING"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("aiohttp.access").setLevel(logging.INFO)  # redacted, see AccessLogger
    for root in (ARCHIVE, STAGE, CACHE, LIVE_ROOT):
        root.mkdir(parents=True, exist_ok=True)
    rec = Recorder()
    rec.clean_startup()
    log(f"start: {len(rec.cameras)} cameras, {FPS} fps, crf {CRF}, retention {RETENTION_DAYS:g}d, "
        f"cap {MAX_GB:g}G, free {disk_free_gb(ARCHIVE):.1f}G")

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, lambda: setattr(rec, "stopping", True))

    tasks = [asyncio.create_task(rec.prune_loop()), asyncio.create_task(rec.quota_loop()),
             asyncio.create_task(rec.move_loop())]
    if COMPOSITE:
        tasks.append(asyncio.create_task(rec.composite_loop()))
    for cam in rec.cameras.values():
        await rec.start_camera(cam)

    runner = web.AppRunner(make_app(rec), access_log_class=AccessLogger)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log(f"listening on {PORT}")

    while not rec.stopping:
        await asyncio.sleep(1)
    log("shutting down")
    for cam in rec.cameras.values():
        if cam.task:
            cam.task.cancel()
    for t in tasks:
        t.cancel()
    await asyncio.gather(*[c.task for c in rec.cameras.values() if c.task], *tasks, return_exceptions=True)
    await rec.link.close()
    await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
