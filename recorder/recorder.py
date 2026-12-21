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
import os
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import web

from yoosee_cloud.gwell.av import AudioUnit
from yoosee_cloud.gwell.fmp4 import split_nals
from yoosee_cloud.gwell.iot_call import IotCall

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
SEGMENT_ATCLOCK = os.environ.get("SEGMENT_ATCLOCK", "1") == "1"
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
LIVE_LADDER = [int(w) for w in os.environ.get("LIVE_LADDER", "640,400").replace(" ", "").split(",") if w]
LIVE_BITRATE = {640: "800k", 400: "350k", 480: "450k", 360: "250k"}
# x264 preset for the live rungs. The box is an Atom N2800 shared with other
# work: per camera, veryfast at 640 px costs ~87% of a core, ultrafast ~35%.
# With veryfast two cameras need more CPU than the box has, ffmpeg falls
# behind, the input pipe fills and whole frames get dropped.
LIVE_PRESET = os.environ.get("LIVE_PRESET", "ultrafast")
# frames waiting for ffmpeg beyond the kernel pipe; past this the writer drops
# until the next keyframe rather than handing the decoder a broken reference
PIPE_BYTES = 1 << 20
BACKLOG_MAX = int(os.environ.get("BACKLOG_MAX", str(4 << 20)))
# a live viewer is considered present for this long after its last request
LIVE_IDLE_S = float(os.environ.get("LIVE_IDLE_S", "25"))

START_TIMEOUT_S = float(os.environ.get("START_TIMEOUT_S", "45"))
RETRY_S = float(os.environ.get("RETRY_S", "5"))
PRUNE_EVERY_S = float(os.environ.get("PRUNE_EVERY_S", "600"))
QUOTA_EVERY_S = float(os.environ.get("QUOTA_EVERY_S", "120"))
MOVE_EVERY_S = 1.0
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


@dataclass
class Camera:
    device_id: int
    name: str
    task: asyncio.Task | None = None
    proc: asyncio.subprocess.Process | None = None
    started_at: float = field(default_factory=time.monotonic)
    last_view: float = 0.0
    vfd: int | None = None
    afd: int | None = None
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
        self.mover_task: asyncio.Task | None = None

    # ---- capture --------------------------------------------------------
    async def start_camera(self, cam: Camera) -> asyncio.Task:
        cam.task = asyncio.create_task(self._run(cam), name=f"cam{ cam.device_id}")
        return cam.task

    async def _run(self, cam: Camera) -> None:
        stage = STAGE / str(cam.device_id)
        while not self.stopping:
            if self.paused:
                await asyncio.sleep(2)
                continue
            try:
                await self._capture(cam, stage)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                cam.error = f"{type(e).__name__}: {e}"
                log(f"{cam.device_id}: {cam.error}")
            finally:
                proc, cam.proc = cam.proc, None
                if proc and proc.returncode is None:
                    # the input pipes are closed by now: give ffmpeg a moment
                    # to finish the open segment instead of losing that minute
                    try:
                        await asyncio.wait_for(proc.wait(), 5)
                    except asyncio.TimeoutError:
                        proc.kill()
                        try:
                            await asyncio.wait_for(proc.wait(), 5)
                        except asyncio.TimeoutError:
                            pass
            if self.stopping:
                break
            await asyncio.sleep(RETRY_S)

    def _ffmpeg_args(self, out: Path, live: Path | None = None,
                     vfd: int | None = None, afd: int | None = None) -> list[str]:
        gop = int(float(FPS)) * SEGMENT_S
        args = [
            FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
            # timestamp by arrival: the camera's own pts is unreliable and the
            # mpegts muxer refuses packets without one
            "-use_wallclock_as_timestamps", "1",
        ]
        if vfd is not None:
            # two inputs: the video and audio arrive on separate fds
            args += ["-r", "15", "-f", "hevc", "-i", f"pipe:{vfd}"]
            if afd is not None:
                # the audio is already AAC; copy it rather than re-encode
                args += ["-f", "aac", "-i", f"pipe:{afd}"]
        else:
            args += ["-f", "hevc", "-i", "pipe:0"]
        if not LIVE:
            args += ["-vf", f"fps={FPS}"]
        archive_out = [
            "-c:v", "libx264", "-preset", PRESET, "-tune", "stillimage",
            "-crf", CRF, "-g", str(gop),
            *([] if afd is not None else ["-an"]),
            *(["-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ac", "1"] if afd is not None else []),
            # a cut can only happen on a keyframe, so nail one to every segment
            # boundary: a plain GOP leaves segments 1-2 min long and ragged
            "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_S})",
            "-f", "segment", "-segment_time", str(SEGMENT_S),
            *(["-segment_atclocktime", "1"] if SEGMENT_ATCLOCK else []),
            "-reset_timestamps", "1", "-strftime", "1",
            str(out / "%Y%m%d-%H%M%S.ts"),
        ]
        if not LIVE:
            return args + archive_out

        # One decode, split into the ladder plus the archive rendition. The
        # archive branch is last so it can still carry the simple -vf/-c:v
        # style above without fighting the per-stream options.
        chains = ["[0:v]split=%d%s" % (len(LIVE_LADDER) + 1,
                                       "".join("[s%d]" % i for i in range(len(LIVE_LADDER))) + "[sa]")]
        for i, width in enumerate(LIVE_LADDER):
            chains.append("[s%d]scale=%d:-2[v%d]" % (i, width, i))
        chains.append("[sa]fps=%s[va]" % FPS)
        args += ["-filter_complex", ";".join(chains)]

        # Maps belong to the output that follows them, so the ladder goes to
        # HLS and only the archive branch feeds the segmenter. Mapping every
        # branch to both leaves HLS with an unmapped variant stream.
        for i, width in enumerate(LIVE_LADDER):
            rate = LIVE_BITRATE.get(width, "400k")
            args += ["-map", "[v%d]" % i]
            # HLS refuses the same elementary stream in two variants, so each
            # rung gets its own audio mapping rather than sharing a:0
            if afd is not None:
                args += ["-map", "1:a"]
            args += ["-c:v:%d" % i, "libx264", "-preset:v:%d" % i,
                     LIVE_PRESET,
                     "-tune:v:%d" % i, "zerolatency", "-g:v:%d" % i, "15",
                     "-threads:v:%d" % i, "1", "-b:v:%d" % i, rate,
                     "-maxrate:v:%d" % i, rate, "-bufsize:v:%d" % i, rate]
        # one frame rate for every output, so segments stay a known length
        args += ["-fps_mode", "cfr", "-r", "15"]
        groups = " ".join("v:%d,a:%d" % (i, i) for i in range(len(LIVE_LADDER))) if afd is not None else None
        args += ["-f", "hls", "-hls_time", "1", "-hls_list_size", "4",
                 "-hls_delete_threshold", "2",
                 "-hls_flags", "delete_segments+omit_endlist+independent_segments",
                 "-master_pl_name", "index.m3u8",
                 *(["-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ac", "1"] if afd is not None else []),
                 *(["-var_stream_map", groups] if groups else
                   ["-var_stream_map", " ".join("v:%d" % i for i in range(len(LIVE_LADDER)))]),
                 "-hls_segment_filename", str((live or LIVE_ROOT) / "%v" / "%d.ts"),
                 str((live or LIVE_ROOT) / "%v" / "index.m3u8")]
        return args + ["-map", "[va]"] + (["-map", "1:a"] if afd is not None else []) + archive_out

    async def _capture(self, cam: Camera, stage: Path) -> None:
        session = await self.link.get()
        call = IotCall(session, cam.device_id)
        call._param = bytes([STREAM]) + bytes(0x16) + bytes.fromhex("db36") + bytes(7)
        await asyncio.wait_for(call.open(), START_TIMEOUT_S)
        log(f"{cam.device_id}: camera answered")
        cam.error = None
        try:
            stage.mkdir(parents=True, exist_ok=True)
            live = LIVE_ROOT / str(cam.device_id) if LIVE else None
            if live:
                if live.exists():
                    shutil.rmtree(live, ignore_errors=True)
                for i in range(len(LIVE_LADDER)):
                    (live / str(i)).mkdir(parents=True, exist_ok=True)
            # raw (not asyncio) pipes for the media: the transport objects add
            # buffering and pause the reader, and an audio track next to video
            # needs to be written without waiting on it
            vfd = os.pipe2(os.O_NONBLOCK)
            afd = os.pipe2(os.O_NONBLOCK) if AUDIO else None
            fds = (vfd[0],) + ((afd[0],) if afd else ())
            try:
                proc = cam.proc = await asyncio.create_subprocess_exec(
                    *self._ffmpeg_args(stage, live, vfd[0], afd[0] if afd else None),
                    pass_fds=fds, stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            finally:
                for fd in fds:
                    os.close(fd)
            cam.vfd, cam.afd = vfd[1], (afd[1] if afd else None)
            err = asyncio.create_task(self._drain(cam))
            try:
                await self._pump(cam, call)
            finally:
                err.cancel()
        finally:
            try:
                await call.close()
            except Exception:
                pass

    async def _drain(self, cam: Camera) -> None:
        assert cam.proc and cam.proc.stderr
        async for line in cam.proc.stderr:
            text = line.decode(errors="replace").strip()
            if text:
                log(f"{cam.device_id} ffmpeg: {text[:200]}")

    async def _pump(self, cam: Camera, call: IotCall) -> None:
        assert cam.proc and cam.vfd is not None
        vw = PipeWriter(cam.vfd, True)
        aw = PipeWriter(cam.afd, False) if cam.afd is not None else None
        last_check = time.monotonic()
        started = False
        try:
            async for unit in call.units(with_audio=AUDIO):
                if isinstance(unit, AudioUnit):
                    if started and aw:
                        for frame in unit.frames:
                            aw.write(frame)
                    continue
                if not hasattr(unit, "codec"):
                    continue
                nals = split_nals(unit.data)
                if not nals:
                    continue
                # start on a keyframe so the first segment decodes
                if not started:
                    if not unit.keyframe:
                        continue
                    started = True
                    log(f"{cam.device_id}: recording")
                cam.units += 1
                vw.write(b"".join(b"\0\0\0\1" + n for n in nals), bool(unit.keyframe))
                if aw:
                    aw.flush()
                now = time.monotonic()
                if now - last_check > 5:
                    last_check = now
                    if cam.proc.returncode is not None:
                        raise RuntimeError("ffmpeg exited")
                    lost = (vw.dropped, aw.dropped if aw else 0)
                    if any(lost):
                        log(f"{cam.device_id}: ffmpeg behind, dropped {lost[0]} video / {lost[1]} audio frames")
                        vw.dropped = 0
                        if aw:
                            aw.dropped = 0
                if self.paused:
                    raise RuntimeError("paused by quota guard")
        finally:
            for fd in (cam.vfd, cam.afd):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            cam.vfd = cam.afd = None

    # ---- staging -> archive --------------------------------------------
    async def move_loop(self) -> None:
        while not self.stopping:
            await asyncio.sleep(MOVE_EVERY_S)
            for cam in list(self.cameras):
                self._move(cam)
            if COMPOSITE:
                self._move(COMBINED)

    def _move(self, cam: int | str) -> None:
        stage = STAGE / str(cam)
        try:
            entries = list(os.scandir(stage))
        except (FileNotFoundError, NotADirectoryError):
            return
        cutoff = time.time() - SEGMENT_IDLE_S
        for entry in entries:
            try:
                if not entry.is_file() or not entry.name.endswith(".ts"):
                    continue
                st = entry.stat()
                if st.st_size == 0 or st.st_mtime > cutoff:
                    continue
                when = parse_segment_name(entry.name) or st.st_mtime
                # name the file after its own start time, timestamped by ffmpeg
                dest_dir = hour_dir(str(cam), when)
                dest_dir.mkdir(parents=True, exist_ok=True)
                os.replace(entry.path, dest_dir / entry.name)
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

    def _archived_minutes(self, limit: int = 30) -> list[tuple[str, list[list[Path]]]]:
        """Finished-minute buckets present for every camera, oldest first.

        The cameras are independent pipelines, so their files never share a
        start second. Bucket by the minute in the file name and take every
        file each camera produced inside that minute: that is the closest pair
        available and what a side-by-side view should line up.
        """
        ids = [cam.device_id for cam in self.cameras.values()]
        if len(ids) < 2:
            return []
        per_cam: list[dict[str, list[Path]]] = []
        for i in ids:
            buckets: dict[str, list[Path]] = {}
            for f in (ARCHIVE / str(i)).glob("*/*/*/*/*.ts"):
                buckets.setdefault(f.name[:8] + f.name[9:13], []).append(f)
            per_cam.append(buckets)
        common = set.intersection(*(set(b) for b in per_cam))
        out = []
        for minute in sorted(common):
            day, hour = minute[:8], minute[8:10]
            if (ARCHIVE / COMBINED / day[:4] / day[4:6] / day[6:8] / hour / (minute + "00.ts")).exists():
                continue
            out.append((minute, [sorted(b[minute]) for b in per_cam]))
        return out[-limit:]

    async def _composite_pass(self) -> None:
        # one at a time, oldest first: keep CPU well under a core
        for minute, srcs in self._archived_minutes():
            await self._composite(srcs, minute)

    async def _has_audio(self, path: Path) -> bool:
        proc = await asyncio.create_subprocess_exec(
            FFPROBE, "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0",
            str(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await proc.communicate()
        return bool(out.strip())

    async def _composite(self, srcs: list[list[Path]], minute: str) -> None:
        out = STAGE / COMBINED
        out.mkdir(parents=True, exist_ok=True)
        name = minute + "00.ts"
        # one tile per camera: if a camera restarted inside the minute, take
        # its longest piece rather than adding a third tile
        tiles = [max(files, key=lambda f: f.stat().st_size) for files in srcs]
        args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin"]
        for p in tiles:
            args += ["-i", str(p)]
        graph = "".join(f"[{i}:v]fps={FPS},scale=640:720,format=yuv420p[s{i}];" for i in range(len(tiles)))
        graph += "".join(f"[s{i}]" for i in range(len(tiles)))
        graph += f"hstack=inputs={len(tiles)},format=yuv420p[out]"
        # both cameras' sound, mixed: the composite is the "what happened" view
        voiced = [i for i, p in enumerate(tiles) if await self._has_audio(p)]
        if voiced:
            graph += ";" + "".join(f"[{i}:a]" for i in voiced)
            graph += (f"amix=inputs={len(voiced)}:duration=longest:normalize=0[aout]" if len(voiced) > 1
                      else "anull[aout]")
        audio = ["-map", "[aout]", "-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ac", "1"] if voiced else ["-an"]
        args += ["-filter_complex", graph, "-map", "[out]", *audio, "-c:v", "libx264", "-preset", "veryfast",
                 "-tune", "stillimage", "-crf", COMPOSITE_CRF, "-g", str(int(float(FPS)) * SEGMENT_S),
                 "-f", "segment", "-segment_time", str(SEGMENT_S), "-reset_timestamps", "1",
                 "-strftime", "1", str(out / name)]
        proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.PIPE)
        try:
            await asyncio.wait_for(proc.wait(), 240)
        except asyncio.TimeoutError:
            proc.kill()
            log(f"composite {name}: timed out")
            return
        if proc.returncode != 0:
            (out / name).unlink(missing_ok=True)
            log(f"composite {name}: ffmpeg rc {proc.returncode}")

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
            proc = cam.proc
            if proc and proc.returncode is None:
                proc.kill()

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
    def guarded(self, request: web.Request) -> None:
        if not TOKEN:
            return
        supplied = request.cookies.get("bt") or request.query.get("t") or ""
        bearer = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if not any(hmac.compare_digest(x, TOKEN) for x in (supplied, bearer) if x):
            raise web.HTTPUnauthorized(text="token required")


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
                FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(src),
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

    @routes.get("/cam/{device_id}/index.m3u8")
    async def live_master(request: web.Request) -> web.StreamResponse:
        rec.guarded(request)
        device_id = int(request.match_info["device_id"])
        touch_live(device_id)
        master = live_path(device_id, "index.m3u8")
        if not master.exists():
            if device_id not in rec.cameras:
                raise web.HTTPNotFound(text="unknown camera")
            # recording is starting up (or paused); report that as "not ready"
            raise web.HTTPServiceUnavailable(text="live rendition not ready")
        return web.FileResponse(master, headers={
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
                         "error": c.error, "uptime_s": round(time.monotonic() - c.started_at)}
                     for d, c in rec.cameras.items()},
        })

    app.add_routes(routes)
    return app


async def main() -> None:
    if not os.environ.get("YOSEE_EMAIL") or not os.environ.get("YOSEE_PASSWORD"):
        raise SystemExit("YOSEE_EMAIL / YOSEE_PASSWORD required")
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

    runner = web.AppRunner(make_app(rec))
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
