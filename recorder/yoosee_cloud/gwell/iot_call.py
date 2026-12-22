from __future__ import annotations

import asyncio
import logging
import os
import struct
import time
from collections.abc import AsyncIterator

from . import iot, iot_media, iot_playback, kcp, talk, userdata
from .av import AudioUnit, VideoUnit
from .crypto import RC5
from .iot_session import IotError, IotSession

_LOGGER = logging.getLogger(__name__)

KCP_MTU = 888
KCP_WINDOW = 256
KCP_TICK_S = 0.01
ROUTES_TIMEOUT_S = 9.0
PATH_TIMEOUT_S = 8.0
ACCEPT_TIMEOUT_S = 12.0
ACCEPT_RESEND_S = 0.5
FAST_METERS = 4
METER_FAST_S = 0.1
METER_SLOW_S = 0.3
METER_LIVE_S = 2.0
KICK_AFTER_S = 2.0
IDLE_TIMEOUT_S = 15.0
QUEUE_RECORDS = 512
STATS_TICKS = 100
STREAMING_STATS_TICKS = 6000
LOGGED_RECORDS = 20
PENDING_CODES = (0, 8050)
CALL_ERRORS = {
    8000: "camera is offline",
    8001: "server does not know where the camera is connected",
    8002: "server does not know this camera",
    8060: "live view is disabled on the camera",
}


class IotCall:

    def __init__(self, session: IotSession, device_id: int, playback: bytes | None = None) -> None:
        self._session = session
        self.device_id = device_id
        self.link_id = int.from_bytes(os.urandom(3), "little") or 1
        self._stream_id = int.from_bytes(os.urandom(4), "little") or 1
        self._mtp_key = os.urandom(8)
        self._key = RC5(self._mtp_key)
        self._conn_type = iot.CALL_PLAYBACK if playback else iot.CALL_LIVE
        self._param = playback or iot_media.live_param()
        self._purpose = "playback" if playback else "live view"
        options = {"mtu": KCP_MTU, "snd_wnd": KCP_WINDOW, "rcv_wnd": KCP_WINDOW, "rcv_queue_limit": KCP_WINDOW}
        self._data = kcp.KCP(self.link_id, self._out, **options)
        self._control = kcp.KCP(self.link_id | 0x80000000, self._out, **options)
        self._data_reader = iot_media.RecordReader(self._key)
        self._control_reader = iot_media.RecordReader(self._key)
        loop = asyncio.get_running_loop()
        self._routes: asyncio.Future[iot.CallRoutes] = loop.create_future()
        self._path: asyncio.Future[tuple[tuple[str, int], bool]] = loop.create_future()
        self._accepted = loop.create_future()
        self._failed = loop.create_future()
        self._av: asyncio.Queue[bytes] = asyncio.Queue()
        self._candidates: list[tuple[tuple[str, int], bool]] = []
        self._round = 0
        self._step = "calling"
        self._seen: set[tuple] = set()
        self._packets = self._records = 0
        self._camera_started = False
        self._received = 0
        self._parser = iot_media.MediaParser()
        self._tasks: list[asyncio.Task] = []
        # the camera's JSON notices on the user-data channel, newest per "type"
        self.notices: dict[int, tuple[dict, float]] = {}
        self.notice_event = asyncio.Event()
        # sync callbacks for every decrypted TLV_USER body (talk-back answers)
        self.user_data_hooks: list = []

    async def open(self) -> None:
        self._session.calls[self.link_id] = self
        device = next((d for d in self._session.devices if d.device_id == self.device_id), None)
        _LOGGER.debug("calling for %s, type %d, param %s", self._purpose, self._conn_type, self._param.hex())
        _LOGGER.debug("calling: %s", f"online {device.online}, status {device.status}, same server "
                      f"{device.srv_id == self._session.srv_id}" if device else "camera is not in the server's list")
        request = asyncio.create_task(self._session.call(
            link_id=self.link_id, device_id=self.device_id, mtp_key=self._mtp_key, stream_id=self._stream_id,
            conn_type=self._conn_type, param=self._param))
        try:
            await asyncio.wait([request, self._failed], return_when=asyncio.FIRST_COMPLETED)
            self._check()
            await request
        finally:
            request.cancel()
        self._step = "waiting for routes"
        routes = await self._wait(self._routes, ROUTES_TIMEOUT_S, "server sent no route to the camera")
        _LOGGER.debug("routes: lan %s, relays %d udp %d tcp, flags 0x%02x", bool(routes.lan[1]), routes.udp, routes.tcp,
                      routes.flags)
        self._candidates = [(addr, True) for addr in routes.relays]
        if routes.lan[1] and routes.lan[0] != "0.0.0.0":
            self._candidates.insert(0, (routes.lan, False))
        if not self._candidates:
            raise IotError("server offered no route to the camera")
        self._step = "looking for a path"
        self._tasks = [asyncio.create_task(self._meter_loop()), asyncio.create_task(self._kcp_loop())]
        path = await self._wait(self._path, PATH_TIMEOUT_S, "no route to the camera answered")
        _LOGGER.debug("connected over %s in round %d", self._label(*path), self._round)
        self._step = f"requesting {self._purpose}"
        async with asyncio.timeout(ACCEPT_TIMEOUT_S) as limit:
            try:
                while not self._accepted.done():
                    self._control.send(iot_media.build_control(self._stream_id, iot_media.CMD_INIT, self._conn_type,
                                                               self._param))
                    await asyncio.wait([self._accepted, self._failed], timeout=ACCEPT_RESEND_S,
                                       return_when=asyncio.FIRST_COMPLETED)
                    self._check()
            except asyncio.CancelledError:
                if limit.expired():
                    raise IotError(f"camera did not answer the {self._purpose} request") from None
                raise
        self._data.send(iot_media.build_control(self._stream_id, iot_media.CMD_START, self._conn_type, self._param))
        self._step = "waiting for the picture"

    async def units(self, with_audio: bool = False) -> AsyncIterator[VideoUnit | AudioUnit]:
        """Video units, plus audio too when asked.

        Audio is skipped by default because most callers only want pictures;
        the codec is AAC at 16 kHz as delivered, so it needs no transcode.
        """
        parser = self._parser
        audio = None
        kicked = False
        last = time.monotonic()
        while True:
            self._check()
            idle = time.monotonic() - last
            if idle > IDLE_TIMEOUT_S:
                raise IotError("camera sent no picture" if self._step != "streaming" else "camera stopped sending the picture")
            if self._step != "streaming" and not kicked and idle > KICK_AFTER_S:
                kicked = True
                _LOGGER.debug("no picture yet, sending the extra start frame")
                self._data.send(iot_media.build_kick(self._key))
            try:
                data = await asyncio.wait_for(self._av.get(), 0.5)
            except TimeoutError:
                continue
            if not self._received:
                _LOGGER.debug("first data: %d bytes, %s", len(data), data[:16].hex())
            self._received += len(data)
            for item in parser.feed(data):
                if isinstance(item, iot_media.StreamFormat):
                    audio = item.audio
                    _LOGGER.debug("stream v%d: video %s, audio %s, %s", parser.version, item.video, audio, item.detail)
                elif isinstance(item, iot_playback.Message):
                    _LOGGER.debug("stream message %d %s, %s", item.cmd, iot_playback.CMD_NAMES.get(item.cmd, ""),
                                  item.payload.hex())
                    if item.cmd == iot_playback.CMD_END_OF_FILE and self._conn_type == iot.CALL_PLAYBACK:
                        code = int.from_bytes(item.payload[8:12], "little")
                        _LOGGER.debug("playback ended while %s, code %d, %d bytes", self._step, code, self._received)
                        if code:
                            raise IotError(f"camera could not play the recording (code {code})")
                        return
                elif (with_audio and isinstance(item, AudioUnit)) or not isinstance(item, AudioUnit) or audio == "amr":
                    if isinstance(item, VideoUnit):
                        last = time.monotonic()
                        self._step = "streaming"
                    paused = time.monotonic()
                    yield item
                    last += time.monotonic() - paused

    def ptz(self, direction: str) -> None:
        """Nudge the camera's pan/tilt one step.

        From the vendor SDK's fgSendUserData (disassembled): it lays out
        sUsrDataBlockHeaderType with bCommandType = USR_CMD_PTZ_CTL and calls
        fgP2PSendDataToCh(channel 0, &block, 28). That channel is the user-data
        channel, so here the block goes out as a TLV_USER record (PACKET_TYPE_
        USR_DATA = 2), body encrypted with the call key, like build_kick.
        Nothing is acknowledged; one option is one motor step.
        """
        option = iot_media.PTZ_OPTIONS[direction.lower()]
        self._data.send(iot_media.build_ptz_record(option, self._key, os.urandom(1)[0] & 0x0F))

    def talk_session(self, user_channel: str = "control", **kw) -> "talk.TalkSession":
        """Talk-back on this live call: AV records on the data KCP, the talk
        command on the control KCP (the SDK's choice; "data" is the fallback
        PTZ proved the camera reads), both encrypted with the call's key."""
        send_user = self._data.send if user_channel == "data" else self._control.send
        return talk.TalkSession(self._data.send, send_user, self._key, max_body=self._data.mss - 4, **kw)

    def send_user(self, block: bytes) -> None:
        """Send one user-data block (see userdata.build) to the camera."""
        body = self._key.encrypt_ecb(block)
        self._data.send(struct.pack("<BBH", iot_media.TLV_USER, iot_media.user_data_flag(os.urandom(1)[0] & 0x0F),
                                    4 + len(body)) + body)
        _LOGGER.info("user data sent, %d bytes, %s", len(block), block[8:].hex() if len(block) < 24 else
                     block[8:16].hex() + " " + block[16:].decode("utf-8", "replace"))

    async def close(self) -> None:
        _LOGGER.debug("call ended while %s: %d packets, control acked %d, camera start %s, %d bytes, stream v%d, %d skipped",
                      self._step, self._packets, self._control.snd_una, self._camera_started, self._received,
                      self._parser.version, self._parser.skipped)
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._session.calls.pop(self.link_id, None):
            self._session.hang_up(self.link_id, self.device_id)

    def fail(self, error: IotError) -> None:
        if not self._failed.done():
            self._failed.set_result(error)

    def on_routes(self, routes: iot.CallRoutes) -> None:
        if not self._routes.done():
            self._routes.set_result(routes)

    def on_error(self, code: int) -> None:
        if code not in PENDING_CODES:
            self.fail(IotError(f"{CALL_ERRORS.get(code, 'camera refused the call')} (code {code})"))

    def _check(self) -> None:
        if self._failed.done():
            raise self._failed.result()

    async def _wait(self, future: asyncio.Future, timeout: float, message: str):
        await asyncio.wait([future, self._failed], timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        self._check()
        if not future.done():
            raise IotError(message)
        return future.result()

    def _label(self, addr: tuple[str, int], relayed: bool) -> str:
        known = (addr, relayed) in self._candidates
        return f"{'relay' if relayed else 'lan'} {self._candidates.index((addr, relayed)) if known else 'from another address'}"

    def _log_stats(self) -> None:
        for name, k in (("data", self._data), ("control", self._control)):
            _LOGGER.debug("%s channel: %d packets in all, received to %d, %d out of order, %d waiting, sent %d, acked %d",
                          name, self._packets, k.rcv_nxt, len(k.rcv_buf), len(k.rcv_queue), k.snd_nxt, k.snd_una)

    def _send_mtp(self, payload: bytes, kind: int, addr: tuple[str, int], relayed: bool) -> None:
        kind |= iot_media.MTP_RELAY if relayed else iot_media.MTP_DIRECT
        self._session.sendto(iot_media.build_mtp(payload, kind, self.device_id if relayed else None), addr)

    def _out(self, data: bytes) -> None:
        if self._path.done():
            addr, relayed = self._path.result()
            self._send_mtp(data, 0, addr, relayed)

    async def _meter_loop(self) -> None:
        while True:
            self._round += 1
            live = self._path.done()
            for addr, relayed in [self._path.result()] if live else self._candidates:
                route = iot_media.ROUTE_RELAY if relayed else iot_media.ROUTE_LAN
                self._send_mtp(iot_media.build_meter(self.link_id, self._session.tid, self.device_id, self._round,
                                                     int(time.time() * 1000), route, self._stream_id, live),
                               iot_media.MTP_CONTROL, addr, relayed)
            if live:
                await asyncio.sleep(METER_LIVE_S)
            else:
                await asyncio.wait([self._path], timeout=METER_FAST_S if self._round < FAST_METERS else METER_SLOW_S)

    async def _kcp_loop(self) -> None:
        ticks = 0
        while True:
            ticks += 1
            if ticks % (STREAMING_STATS_TICKS if self._step == "streaming" else STATS_TICKS) == 0:
                self._log_stats()
            if self._path.done():
                now = int(time.monotonic() * 1000) & 0xFFFFFFFF
                self._data.update(now)
                self._control.update(now)
                self._drain()
                if self._data.dead or self._control.dead:
                    self.fail(IotError("connection to the camera was lost"))
                    return
            await asyncio.sleep(KCP_TICK_S)

    def on_mtp(self, data: bytes, addr: tuple[str, int]) -> None:
        kind, payload = iot_media.parse_mtp(data)
        relayed = bool(kind & 0x60)
        self._packets += 1
        seen = kind, payload[1] if kind & iot_media.MTP_CONTROL else None, addr
        if seen not in self._seen:
            self._seen.add(seen)
            _LOGGER.debug("first packet of kind 0x%02x/%s, %d bytes, %s", kind, seen[1], len(payload),
                          self._label(addr, relayed))
        if not kind & iot_media.MTP_CONTROL:
            self._control.input(payload)
            self._data.input(payload)
            self._drain()
        elif payload[1] == iot_media.METER_REQUEST:
            self._send_mtp(iot_media.meter_ack(payload), iot_media.MTP_CONTROL, addr, relayed)
        elif payload[1] == iot_media.METER_ACK and not self._path.done() and (
                not relayed or (addr, True) in self._candidates):
            self._path.set_result((addr, relayed))

    def _drain(self) -> None:
        try:
            while (message := self._control.recv()) is not None:
                self._on_records(self._control_reader.feed(message))
            while self._av.qsize() < QUEUE_RECORDS and (message := self._data.recv()) is not None:
                self._on_records(self._data_reader.feed(message))
        except (ValueError, struct.error) as e:
            self.fail(IotError(f"unreadable data from the camera ({e})"))

    @staticmethod
    def _show_user_data(body: bytes) -> str:
        if len(body) < 8 or body[:4] != iot_media.USER_DATA_MAGIC:
            return body[:48].hex()
        return f"type {body[5]}, channel {body[6]}, option {body[7]}, data {body[8:].hex()}"

    def _on_user_data(self, body: bytes) -> None:
        try:
            blocks = userdata.parse(body)
        except (ValueError, struct.error):
            _LOGGER.info("user data, %d bytes, unreadable: %s", len(body), self._show_user_data(body))
            return
        for block in blocks:
            message = block.json()
            _LOGGER.info("user data: domain %d cmd 0x%02x word %d: %s", block.domain, block.cmd, block.word,
                         block.payload.decode("utf-8", "replace") if message is not None else block.payload.hex())
            if message is not None and isinstance(message.get("type"), int):
                self.notices[message["type"]] = (message, time.time())
                self.notice_event.set()
                self.notice_event = asyncio.Event()

    def _on_records(self, records: list[tuple[int, bytes]]) -> None:
        for kind, body in records:
            self._records += 1
            if kind == iot_media.TLV_USER:
                self._on_user_data(body)
                for hook in self.user_data_hooks:
                    try:
                        hook(body)
                    except Exception:
                        _LOGGER.exception("user data hook")
            elif kind == iot_media.TLV_CONTROL:
                _LOGGER.debug("control record, %d bytes, %s", len(body), body[:32].hex())
            elif self._records <= LOGGED_RECORDS:
                _LOGGER.debug("record type %d, %d bytes, %s", kind, len(body), body[:32].hex())
            if kind == iot_media.TLV_AV:
                self._av.put_nowait(body)
            elif kind == iot_media.TLV_CONTROL:
                stream_id, command, reason = struct.unpack_from("<3I", body)
                if stream_id != self._stream_id:
                    continue
                if command == iot_media.CMD_START:
                    self._camera_started = True
                elif command == iot_media.CMD_ACCEPT and not self._accepted.done():
                    self._accepted.set_result(None)
                elif command == iot_media.CMD_REJECT:
                    self.fail(IotError(f"camera refused the {self._purpose} (reason {reason})"))
                elif command == iot_media.CMD_CLOSE:
                    self.fail(IotError(f"camera closed the {self._purpose}"))
