#!/usr/bin/env python3
"""Yoosee -> HLS bridge, started on demand.

Holds a Yoosee/Gwell cloud P2P session to a camera and re-serves the video as
low-latency HLS, which any browser can play.

Nothing runs until a browser asks for a camera's playlist. A pipeline is torn
down again once no HLS request has arrived for IDLE_S seconds, so an idle
deployment costs nothing but the p2p keepalive.
"""
from __future__ import annotations

import asyncio
import hmac
import os
import shutil
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import web

from yoosee_cloud.cloud_devices import DeviceListError, devices, fetch_device_list
from yoosee_cloud.gwell.account import AppKeys
from yoosee_cloud.gwell.cloud import P2PAccount
from yoosee_cloud.gwell.fmp4 import split_nals
from yoosee_cloud.gwell.iot import is_iot_device
from yoosee_cloud.gwell.iot_call import IotCall
from yoosee_cloud.gwell.iot_session import IotAuthError, IotSession
from yoosee_cloud.login import LoginFailed, LoginUnavailable, account_login, load_app_keys

HERE = Path(__file__).parent
HLS_ROOT = Path(os.environ.get("HLS_ROOT", "/tmp/yoosee-hls"))
SNAP_ROOT = Path(os.environ.get("SNAP_ROOT", "/tmp/yoosee-snap"))
SNAPSHOT_TTL_S = float(os.environ.get("SNAPSHOT_TTL_S", "120"))

ACCOUNT = os.environ.get("YOSEE_EMAIL", "")
PASSWORD = os.environ.get("YOSEE_PASSWORD", "")
REGION = os.environ.get("YOSEE_REGION", "DE").upper()
FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
TOKEN = os.environ.get("BRIDGE_TOKEN", "")

# 1 = sub stream (640x720, cheap), 2 = main (1920x2160)
STREAM = int(os.environ.get("YOSEE_STREAM", "1"))
HLS_TIME = os.environ.get("HLS_TIME", "1")
HLS_LIST = os.environ.get("HLS_LIST", "4")
# tear a pipeline down after this many seconds without an HLS request
IDLE_S = float(os.environ.get("IDLE_S", "25"))
# Catch-up pacing. After a network stall the p2p backlog arrives far faster
# than real time; if it is written out unfiltered the player slips further
# behind on every hiccup. Video older than this many seconds behind the newest
# frame the camera has sent is dropped instead, so the picture re-syncs to now.
# 0 disables the drop entirely.
LIVE_LAG_S = float(os.environ.get("LIVE_LAG_S", "3"))
# once shedding, keep going until the backlog is down to this share of the
# budget, so the pacer cannot flip in and out of drop mode mid-burst
RESUME_FRACTION = 0.5
# Output frame rate. Forcing cfr against wall-clock timestamps keeps segment
# durations honest: gaps become real holes rather than slow motion.
LIVE_FPS = os.environ.get("LIVE_FPS", "15")
# keyframe interval in output frames; one second at the default rate
GOP = str(int(float(LIVE_FPS)))
# Bandwidth ladder, in output widths; the source is portrait so the height
# follows. Players pick a rung by measured throughput and step down when the
# link struggles, so a weak client gets a small picture instead of a stall.
# Empty disables the ladder (one native-size rendition).
LADDER = [int(w) for w in os.environ.get("LADDER", "640,480,360").replace(" ", "").split(",") if w]
# Video bitrate per rung width, kbps-ish; anything unlisted is scaled from these
RUNG_BITRATE = {640: "800k", 480: "450k", 360: "250k"}


def ffmpeg_args(pipe: "Pipeline") -> list[str]:
    rungs = LADDER or [0]
    indices = range(len(rungs))
    chains = ["[0:v]split=%d%s" % (len(rungs), "".join("[s%d]" % i for i in indices))]
    for i, width in enumerate(rungs):
        chains.append("[s%d]scale=%d:-2[v%d]" % (i, width, i) if width else "[s%d]null[v%d]" % (i, i))
    args = [
        FFMPEG, "-hide_banner", "-loglevel", "error",
        "-fflags", "nobuffer", "-flags", "low_delay",
        # timestamp by arrival so playback duration tracks wall time: a stall
        # then freezes the last frame instead of slipping the stream later
        "-use_wallclock_as_timestamps", "1",
        "-f", "hevc", "-i", "pipe:0",
        "-filter_complex", ";".join(chains),
    ]
    for i in indices:
        args += ["-map", "[v%d]" % i]
    args += ["-an", "-fps_mode", "cfr", "-r", LIVE_FPS]
    for i, width in enumerate(rungs):
        # one keyframe per second: short segments, quick post-stall re-sync
        args += ["-c:v:%d" % i, "libx264", "-preset:v:%d" % i, "veryfast",
                 "-tune:v:%d" % i, "zerolatency", "-profile:v:%d" % i, "main",
                 "-g:v:%d" % i, GOP, "-threads:v:%d" % i, "1"]
        rate = RUNG_BITRATE.get(width)
        if rate:
            # bound the rate so a busy scene cannot blow up a small rung
            args += ["-b:v:%d" % i, rate, "-maxrate:v:%d" % i, rate,
                     "-bufsize:v:%d" % i, rate]
    args += [
        "-f", "hls", "-hls_time", HLS_TIME,
        "-hls_list_size", HLS_LIST, "-hls_delete_threshold", "2",
        "-hls_flags", "delete_segments+omit_endlist+independent_segments",
        "-master_pl_name", "index.m3u8",
        "-var_stream_map", " ".join("v:%d" % i for i in indices),
        "-hls_segment_filename", str(pipe.dir / "%v" / "%d.ts"),
        str(pipe.dir / "%v" / "index.m3u8"),
    ]
    return args
# how long the player waits for the first playlist before giving up (seconds)
START_TIMEOUT_S = float(os.environ.get("START_TIMEOUT_S", "45"))
RETRY_S = float(os.environ.get("RETRY_S", "3"))
MAX_STREAMS = int(os.environ.get("MAX_STREAMS", "8"))
# distinguishes this service from another one on the same account, which
# otherwise takes the session over on every sign-in
CLIENT_TAG = os.environ.get("CLIENT_TAG", "bridge")
ACCOUNT_TTL_S = float(os.environ.get("ACCOUNT_TTL_S", "1800"))
DEVICE_LIST_TTL_S = float(os.environ.get("DEVICE_LIST_TTL_S", "300"))


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


@dataclass
class Pipeline:
    device_id: int
    name: str
    dir: Path
    task: asyncio.Task | None = None
    proc: asyncio.subprocess.Process | None = None
    call: IotCall | None = None
    last_seen: float = field(default_factory=time.monotonic)
    started_at: float = field(default_factory=time.monotonic)
    first_segment: float | None = None
    keyframe: bytes | None = None
    keyframe_codec: str | None = None
    error: str | None = None
    viewers: int = 0
    newest_pts: int | None = None
    dropped: int = 0
    resyncs: int = 0

    @property
    def playlist(self) -> Path:
        # master playlist; it only appears once ffmpeg has a rendition list,
        # so it is also the readiness signal
        return self.dir / "index.m3u8"

    @property
    def ready(self) -> bool:
        return self.playlist.exists()

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()


def rendition_dir(pipe: "Pipeline") -> Path:
    """Best rung for a still: the first rendition, which is the largest."""
    return pipe.dir / "0"


def out_dir_of(pipe: "Pipeline") -> Path | None:
    """Newest segment that is no longer being written."""
    segs = sorted(rendition_dir(pipe).glob("*.ts"), key=lambda f: f.stat().st_mtime, reverse=True)
    return segs[1] if len(segs) > 1 else None


class Bridge:
    def __init__(self) -> None:
        self.keys: AppKeys = load_app_keys(path=HERE / "yoosee_cloud" / "app_keys.json")
        self.session: IotSession | None = None
        self.session_lock = asyncio.Lock()
        self.account: P2PAccount | None = None
        self.account_lock = asyncio.Lock()
        self.account_deadline = 0.0
        self.list_lock = asyncio.Lock()
        self.list_deadline = 0.0
        self.names: dict[int, str] = {}
        self.pipelines: dict[int, Pipeline] = {}
        self.stopping = False

    # ---- cloud ---------------------------------------------------------
    async def _account(self) -> P2PAccount:
        """Signed-in account, reused until the session dies.

        Signing in afresh on every device-list fetch used to drop the live
        pipelines (the cloud invalidates the older sign-in), so the account and
        its device list are cached and only renewed when the session fails.
        """
        async with self.account_lock:
            if self.account and time.monotonic() < self.account_deadline:
                return self.account
            self.account = await account_login(self.keys, ACCOUNT, PASSWORD, REGION, tag=CLIENT_TAG)
            self.account_deadline = time.monotonic() + ACCOUNT_TTL_S
            return self.account

    async def _session(self) -> IotSession:
        session = self.session
        if session and session.alive:
            return session
        async with self.session_lock:
            session = self.session
            if session and session.alive:
                return session
            if session:
                session.close()
            account = await self._account()
            session = IotSession(account)
            await session.start()
            self.session = session
            log("cloud session up")
            return session

    async def session_invalid(self) -> None:
        """Tear the shared session down after a takeover.

        Every pipeline runs over the one session, so when the cloud kicks us
        they all fail at once; each one clears the cache and they would then
        race to build a fresh session. Doing it under the lock, once, means the
        next pipeline open sign-ins cleanly.
        """
        async with self.session_lock:
            session, self.session = self.session, None
            if session:
                session.close()

    async def refresh(self) -> dict[int, str]:
        """Device id -> name, fetched at most every DEVICE_LIST_TTL_S."""
        async with self.list_lock:
            if self.names and time.monotonic() < self.list_deadline:
                return dict(self.names)
            account = await self._account()
            try:
                listed = await fetch_device_list(account, self.keys, ACCOUNT, REGION, tag=CLIENT_TAG)
            except Exception:
                # the cached account may have been invalidated; drop it and let
                # the next attempt sign in again
                self.account = None
                raise
            self.list_deadline = time.monotonic() + DEVICE_LIST_TTL_S
            found = {}
            for item in devices(listed):
                device_id = int(item["devId"])
                if is_iot_device(device_id):
                    found[device_id] = str(item.get("remarkName") or item.get("devName") or device_id)
            self.names.update(found)
            return found

    # ---- pipelines -----------------------------------------------------
    async def ensure(self, device_id: int) -> Pipeline:
        pipe = self.pipelines.get(device_id)
        if pipe and pipe.running:
            pipe.last_seen = time.monotonic()
            return pipe
        active = sum(p.running for p in self.pipelines.values())
        if active >= MAX_STREAMS:
            oldest = min((p for p in self.pipelines.values() if p.running),
                         key=lambda p: (p.viewers, p.last_seen))
            log(f"{oldest.device_id}: evicting for {device_id}")
            await self.stop(oldest.device_id)
        out = HLS_ROOT / str(device_id)
        if out.exists():
            shutil.rmtree(out, ignore_errors=True)
        out.mkdir(parents=True, exist_ok=True)
        for i in range(len(LADDER or [0])):
            (out / str(i)).mkdir(exist_ok=True)
        pipe = Pipeline(device_id, self.names.get(device_id, str(device_id)), out)
        self.pipelines[device_id] = pipe
        pipe.task = asyncio.create_task(self._run(pipe))
        log(f"{device_id}: pipeline start")
        return pipe

    async def stop(self, device_id: int) -> None:
        pipe = self.pipelines.pop(device_id, None)
        if not pipe:
            return
        pipe.last_seen = 0
        if pipe.task:
            pipe.task.cancel()
            try:
                await pipe.task
            except BaseException:
                pass
        log(f"{device_id}: pipeline stop")

    async def _run(self, pipe: Pipeline) -> None:
        try:
            session = await self._session()
            call = pipe.call = IotCall(session, pipe.device_id)
            call._param = bytes([STREAM]) + bytes(0x16) + bytes.fromhex("db36") + bytes(7)
            await asyncio.wait_for(call.open(), START_TIMEOUT_S)
            log(f"{pipe.device_id}: camera answered")

            pipe.proc = await asyncio.create_subprocess_exec(
                *ffmpeg_args(pipe),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            err = asyncio.create_task(self._drain_err(pipe))
            try:
                await self._pump(pipe)
            finally:
                err.cancel()
        except asyncio.CancelledError:
            raise
        except LoginFailed as e:
            pipe.error = f"login rejected: {e}"
            log(f"{pipe.device_id}: {pipe.error}")
        except LoginUnavailable as e:
            pipe.error = f"cloud unavailable: {e}"
            log(f"{pipe.device_id}: {pipe.error}")
        except asyncio.TimeoutError:
            pipe.error = "camera did not answer"
            log(f"{pipe.device_id}: {pipe.error}")
        except Exception as e:
            pipe.error = f"{type(e).__name__}: {e}"
            log(f"{pipe.device_id}: {pipe.error}")
            if isinstance(e, IotAuthError) or "taken over" in str(e):
                # refused or evicted: the cached sign-in is spent, and
                # reconnecting with it only bounces. Nothing else on the box
                # keeps a session, so a fresh sign-in is available.
                self.account = None
                await self.session_invalid()
                log(f"{pipe.device_id}: signing in again")
        finally:
            proc, call = pipe.proc, pipe.call
            pipe.proc = pipe.call = None
            if proc and proc.returncode is None:
                proc.kill()
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                except asyncio.TimeoutError:
                    pass
            if call:
                try:
                    await call.close()
                except Exception:
                    pass

    async def _drain_err(self, pipe: Pipeline) -> None:
        assert pipe.proc and pipe.proc.stderr
        async for line in pipe.proc.stderr:
            text = line.decode(errors="replace").strip()
            if text:
                log(f"{pipe.device_id} ffmpeg: {text[:200]}")

    async def _pump(self, pipe: Pipeline) -> None:
        assert pipe.call and pipe.proc and pipe.proc.stdin
        stdin = pipe.proc.stdin
        last_drain = time.monotonic()
        seen = 0
        started = False
        dropping = False
        origin_wall: float | None = None
        origin_pts = 0
        try:
            async for unit in pipe.call.units():
                seen += 1
                if seen == 1:
                    log(f"{pipe.device_id}: first unit {type(unit).__name__}")
                elif seen % 100 == 0:
                    log(f"{pipe.device_id}: {seen} units")
                if pipe.first_segment is None and pipe.playlist.exists():
                    pipe.first_segment = time.monotonic()
                    log(f"{pipe.device_id}: playlist ready")
                if not hasattr(unit, "codec"):
                    continue
                # Pacing. The p2p backlog arrives far faster than real time after
                # a stall, so a unit's own pts says nothing about how far behind
                # live it is. Compare the media clock with the wall clock: an
                # anchor is (wall time, pts) at the last accepted frame, and a
                # frame whose projected wall time has already passed by more
                # than the budget is stale. Anchor slowly, to absorb jitter in
                # delivery without letting the clock creep.
                pts = unit.pts
                now = time.monotonic()
                if origin_wall is None:
                    origin_wall, origin_pts = now, pts
                # Media time handed to ffmpeg versus wall time elapsed. If we
                # have written more video than real time has passed, the player
                # is running behind live and the excess is the lag to shed.
                # Negative is a healthy buffer (nothing is being held back).
                lag = (pts - origin_pts) / 1_000_000 - (now - origin_wall)
                if LIVE_LAG_S > 0:
                    if not dropping and lag > LIVE_LAG_S:
                        dropping = True
                        pipe.resyncs += 1
                        log(f"{pipe.device_id}: {lag:.1f}s behind live, shedding frames")
                    elif dropping and lag <= LIVE_LAG_S * RESUME_FRACTION:
                        dropping = False
                        log(f"{pipe.device_id}: caught up ({lag:.1f}s)")
                # while shedding, only whole GOPs are passed, each starting on
                # its own keyframe, so the picture keeps moving at keyframe rate
                # and re-syncs as soon as the excess has been thrown away
                if dropping and not unit.keyframe:
                    pipe.dropped += 1
                    continue
                nals = split_nals(unit.data)
                if not started:
                    if not unit.keyframe:
                        continue
                    started = True
                    pipe.keyframe = b"".join(b"\0\0\0\1" + n for n in nals)
                    pipe.keyframe_codec = unit.codec
                    log(f"{pipe.device_id}: writing keyframe ({len(nals)} NALs)")
                else:
                    pipe.keyframe = b"".join(b"\0\0\0\1" + n for n in nals)
                stdin.write(b"".join(b"\0\0\0\1" + n for n in nals))
                if now - last_drain > 5:
                    await stdin.drain()
                    last_drain = now
                    if pipe.proc.returncode is not None:
                        raise RuntimeError("ffmpeg exited")
            await stdin.drain()
        finally:
            try:
                stdin.close()
            except Exception:
                pass

    # ---- housekeeping ---------------------------------------------------
    async def reap(self) -> None:
        while not self.stopping:
            await asyncio.sleep(2)
            now = time.monotonic()
            for device_id, pipe in list(self.pipelines.items()):
                if pipe.running and now - pipe.last_seen > IDLE_S:
                    log(f"{device_id}: idle {int(now - pipe.last_seen)}s")
                    await self.stop(device_id)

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


def make_app(bridge: Bridge) -> web.Application:
    app = web.Application(middlewares=[remember_token])
    routes = web.RouteTableDef()

    @routes.get("/")
    async def index(request: web.Request) -> web.StreamResponse:
        bridge.guarded(request)
        try:
            cameras = await bridge.refresh()
        except Exception as e:
            raise web.HTTPServiceUnavailable(text=f"device list failed: {e}")
        tiles = []
        for device_id, name in sorted(cameras.items(), key=lambda kv: kv[1].lower()):
            tiles.append(
                f'<figure class="tile" data-id="{device_id}">'
                f'<video muted autoplay playsinline></video>'
                f'<figcaption><b>{name}</b><i class="state">idle</i></figcaption>'
                f"</figure>"
            )
        if not tiles:
            tiles.append('<p class="empty">No cameras on this account.</p>')
        page = (HERE / "static" / "index.html").read_text(encoding="utf-8")
        return web.Response(text=page.replace("{{TILES}}", "\n".join(tiles))
                                .replace("{{TOKEN}}", TOKEN), content_type="text/html")

    @routes.get("/ping")
    async def ping(request: web.Request) -> web.Response:
        return web.json_response({
            "ok": True,
            "pipelines": {d: {"running": p.running, "ready": p.ready, "error": p.error,
                              "viewers": p.viewers, "idle_s": round(time.monotonic() - p.last_seen),
                              "dropped": p.dropped, "resyncs": p.resyncs}
                          for d, p in bridge.pipelines.items()},
        })

    @routes.get("/cam/{device_id}")
    async def player(request: web.Request) -> web.StreamResponse:
        bridge.guarded(request)
        device_id = int(request.match_info["device_id"])
        if device_id not in bridge.names:
            await bridge.refresh()
        page = (HERE / "static" / "player.html").read_text(encoding="utf-8")
        return web.Response(text=page.replace("{{ID}}", str(device_id))
                                .replace("{{NAME}}", bridge.names.get(device_id, str(device_id)))
                                .replace("{{TOKEN}}", TOKEN),
                            content_type="text/html")

    @routes.get("/cam/{device_id}/index.m3u8")
    async def playlist(request: web.Request) -> web.StreamResponse:
        bridge.guarded(request)
        device_id = int(request.match_info["device_id"])
        pipe = await bridge.ensure(device_id)
        pipe.last_seen = time.monotonic()
        if not pipe.ready:
            if pipe.error and not pipe.running:
                raise web.HTTPServiceUnavailable(text=pipe.error)
            token = request.query.get("t")
            raise web.HTTPTemporaryRedirect(
                location="/cam/%d/wait.m3u8%s" % (device_id, "?t=" + token if token else ""))
        return web.FileResponse(pipe.playlist, headers={
            "Content-Type": "application/vnd.apple.mpegurl", "Cache-Control": "no-store"})

    @routes.get("/cam/{device_id}/wait.m3u8")
    async def wait_playlist(request: web.Request) -> web.StreamResponse:
        """Block until the pipeline has produced a playlist, then answer."""
        bridge.guarded(request)
        device_id = int(request.match_info["device_id"])
        pipe = await bridge.ensure(device_id)
        deadline = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < deadline:
            pipe.last_seen = time.monotonic()
            if pipe.ready:
                return web.FileResponse(pipe.playlist, headers={
                    "Content-Type": "application/vnd.apple.mpegurl", "Cache-Control": "no-store"})
            if pipe.error and not pipe.running:
                raise web.HTTPServiceUnavailable(text=pipe.error)
            await asyncio.sleep(0.4)
        raise web.HTTPServiceUnavailable(text="camera did not answer in time")

    @routes.get("/cam/{device_id}/{rung:\\d+}/{segment}.ts")
    async def segment(request: web.Request) -> web.StreamResponse:
        bridge.guarded(request)
        device_id = int(request.match_info["device_id"])
        pipe = bridge.pipelines.get(device_id)
        if not pipe:
            raise web.HTTPNotFound(text="stream is not running")
        pipe.last_seen = time.monotonic()
        path = pipe.dir / request.match_info["rung"] / (request.match_info["segment"] + ".ts")
        if not path.exists():
            raise web.HTTPNotFound(text="segment gone")
        return web.FileResponse(path, headers={
            "Content-Type": "video/mp2t", "Cache-Control": "no-store"})

    @routes.get(r"/cam/{device_id}/{rung:\d+}/index.m3u8")
    async def rendition(request: web.Request) -> web.StreamResponse:
        bridge.guarded(request)
        device_id = int(request.match_info["device_id"])
        pipe = bridge.pipelines.get(device_id)
        if not pipe:
            raise web.HTTPNotFound(text="stream is not running")
        pipe.last_seen = time.monotonic()
        path = pipe.dir / request.match_info["rung"] / "index.m3u8"
        if not path.exists():
            raise web.HTTPNotFound(text="rendition gone")
        return web.FileResponse(path, headers={
            "Content-Type": "application/vnd.apple.mpegurl", "Cache-Control": "no-store"})

    @routes.get("/cam/{device_id}/snapshot.jpg")
    async def snapshot(request: web.Request) -> web.StreamResponse:
        bridge.guarded(request)
        device_id = int(request.match_info["device_id"])
        cached = SNAP_ROOT / f"{device_id}.jpg"
        fresh = cached.exists() and time.time() - cached.stat().st_mtime < SNAPSHOT_TTL_S
        pipe = bridge.pipelines.get(device_id)
        if fresh and (pipe is None or pipe.running):
            return web.FileResponse(cached, headers={"Content-Type": "image/jpeg"})

        pipe = await bridge.ensure(device_id)
        SNAP_ROOT.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            pipe.last_seen = time.monotonic()
            source = None
            if pipe.running:
                segment = out_dir_of(pipe)
                if segment is not None:
                    args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(segment)]
                    source = "segment"
                elif pipe.keyframe:
                    args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "hevc",
                            "-i", "pipe:0"]
                    source = "keyframe"
            elif pipe.keyframe:
                continue
            if source is None and not pipe.running and (pipe.error or pipe.task is None):
                break
            if source:
                staged = cached.with_suffix(".src.ts")
                if source == "segment":
                    await asyncio.to_thread(shutil.copyfile, args[-1], staged)
                    args = args[:-1] + [str(staged)]
                grab = await asyncio.create_subprocess_exec(
                    *args, "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "5",
                    "-f", "image2", "-y", str(cached),
                    stdin=asyncio.subprocess.PIPE if source == "keyframe" else asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                if source == "keyframe" and grab.stdin:
                    grab.stdin.write(pipe.keyframe)
                    grab.stdin.close()
                await grab.wait()
                staged.unlink(missing_ok=True)
                if cached.exists() and grab.returncode == 0 and cached.stat().st_size > 6000:
                    os.utime(cached)
                    return web.FileResponse(cached, headers={"Content-Type": "image/jpeg"})
            await asyncio.sleep(0.5)
        if cached.exists():
            return web.FileResponse(cached, headers={"Content-Type": "image/jpeg"})
        placeholder = (HERE / "static" / "placeholder.svg").read_bytes()
        return web.Response(body=placeholder, content_type="image/svg+xml")

    app.add_routes(routes)
    app.router.add_static("/static/", HERE / "static")
    return app


async def main() -> None:
    if not ACCOUNT or not PASSWORD:
        raise SystemExit("YOSEE_EMAIL / YOSEE_PASSWORD required")
    bridge = Bridge()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, lambda: setattr(bridge, "stopping", True))
    try:
        await bridge.refresh()
    except Exception as e:
        log(f"startup device list failed: {type(e).__name__} {e}")
    reaper = asyncio.create_task(bridge.reap())
    runner = web.AppRunner(make_app(bridge))
    await runner.setup()
    port = int(os.environ.get("PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log(f"listening on {port}, region {REGION}, stream {STREAM}, idle {IDLE_S}s")
    while not bridge.stopping:
        await asyncio.sleep(1)
    log("shutting down")
    for device_id in list(bridge.pipelines):
        await bridge.stop(device_id)
    reaper.cancel()
    await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
