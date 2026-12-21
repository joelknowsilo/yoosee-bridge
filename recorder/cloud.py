"""The Gwell cloud session half of the recorder.

One session per service. The vendor account only supports a single live P2P
session, so this module also owns the shared-session handover: when the bridge
(another user service holding the same account) takes the session over, we wait
for it to let go and sign in again. Everything here is serialised through
`SessionLink.lock` so a reconnect never races a call.

The protocol implementation itself is reused from the bridge's yoosee_cloud
package, vendored under recorder/yoosee_cloud so the recorder deploys on its own.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
import urllib.request
from pathlib import Path

from yoosee_cloud.gwell.account import AppKeys
from yoosee_cloud.gwell.iot_session import IotError, IotSession
from yoosee_cloud.login import LoginFailed, LoginUnavailable, account_login, load_app_keys

HERE = Path(__file__).parent

# The vendor account allows one live P2P session, which the live bridge shares.
# Whoever signs in last wins, so the two would otherwise kick each other in a
# loop and neither would ever stream. The recorder therefore yields: before
# every sign-in it asks the bridge's open /ping whether a live view is up, and
# waits while one is, or was used within this many seconds. That is just past
# the bridge's own 25 s idle teardown, so recording resumes shortly after a
# viewer leaves. While someone is watching live, recording is paused.
BRIDGE_WAIT_S = 32.0
BRIDGE_POLL_S = 5.0
# After being kicked, how long before we attempt to sign in again at all.
KICK_BACKOFF_S = 8.0


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


# The old live bridge (47183) is retired; the recorder serves live itself.
# Set BRIDGE_PING only if some other live service shares the account again.
BRIDGE_PING = os.environ.get("BRIDGE_PING", "")
# own client id, so the two services are distinguishable in the vendor's
# session bookkeeping rather than looking like the same client twice
CLIENT_TAG = os.environ.get("CLIENT_TAG", "recorder")


class Kicked(IotError):
    """The server handed our session to another sign-in."""


def bridge_busy(timeout: float = 3.0) -> bool:
    """True while the live bridge holds a pipeline or used one just now."""
    if not BRIDGE_PING:
        return False
    try:
        with urllib.request.urlopen(BRIDGE_PING, timeout=timeout) as r:
            data = json.loads(r.read().decode())
    except (OSError, ValueError):
        return False  # bridge down or slow: take the session, nobody is watching
    for pipe in (data.get("pipelines") or {}).values():
        if pipe.get("running") or pipe.get("ready"):
            return True
        if float(pipe.get("idle_s") or 1e9) < BRIDGE_WAIT_S:
            return True
    return False


class SessionLink:
    """Owns the one IotSession, plus the account credentials to renew it."""

    def __init__(self, account: str, password: str, region: str) -> None:
        self._keys: AppKeys = load_app_keys(path=HERE / "yoosee_cloud" / "app_keys.json")
        self._account, self._password, self._region = account, password, region
        self.session: IotSession | None = None
        self.kicked = asyncio.Event()
        self.lock = asyncio.Lock()
        self.stopping = False
        self.last_kick = 0.0
        self.last_up: float | None = None
        self.kicks = 0

    async def _wait_for_bridge(self) -> None:
        """Hold off while the live bridge is streaming, so sign-ins don't collide."""
        announced = False
        while not self.stopping and await asyncio.to_thread(bridge_busy):
            if not announced:
                log("bridge is live, waiting for it to go idle before signing in")
                announced = True
            await asyncio.sleep(BRIDGE_POLL_S)
        if announced and not self.stopping:
            log("bridge is idle, taking the session")

    async def _login(self) -> IotSession:
        delay = 1.0
        while not self.stopping:
            try:
                account = await account_login(self._keys, self._account, self._password, self._region,
                                              tag=CLIENT_TAG)
                session = IotSession(account)
                await session.start()
                return session
            except (LoginFailed, LoginUnavailable, IotError, OSError) as e:
                log(f"cloud sign-in failed: {type(e).__name__}: {e}; retrying in {delay:.0f}s")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 120.0)
        raise asyncio.CancelledError

    async def get(self) -> IotSession:
        """Current live session, signing in if there is none. Caller holds nothing."""
        async with self.lock:
            if self.session and self.session.alive and not self.session.closed.done():
                return self.session
            if self.session:
                self.session.close()
                self.session = None
            await self._wait_for_bridge()
            session = await self._login()
            self.session = session
            self.last_up = time.monotonic()
            self.kicked.clear()
            session.closed.add_done_callback(self._on_closed)
            log(f"cloud session up (kicks so far: {self.kicks})")
            return session

    def _on_closed(self, fut: asyncio.Future) -> None:
        exc = None if fut.cancelled() else fut.exception()
        reason = str(exc) if exc else "closed"
        taken = "taken over" in reason
        if taken:
            self.kicks += 1
            self.last_kick = time.monotonic()
            log("cloud session taken over by another sign-in (bridge?)")
        else:
            log(f"cloud session closed: {reason}")
        self.session = None
        self.kicked.set()

    async def renew(self) -> None:
        """Drop the session and sign in again, waiting out any bridge use."""
        async with self.lock:
            if self.session:
                self.session.close()
                self.session = None
            if self.last_kick:
                # give the other holder room to finish before we sign in again
                wait = max(0.0, KICK_BACKOFF_S - (time.monotonic() - self.last_kick))
                if wait:
                    await asyncio.sleep(wait)
            await self._wait_for_bridge()
            session = await self._login()
            self.session = session
            self.last_up = time.monotonic()
            self.kicked.clear()
            session.closed.add_done_callback(self._on_closed)
            log("cloud session re-established")

    async def close(self) -> None:
        self.stopping = True
        async with self.lock:
            if self.session:
                self.session.close()
                self.session = None

    @property
    def healthy(self) -> bool:
        session = self.session
        return bool(session and session.alive and not session.closed.done())


@contextlib.asynccontextmanager
async def session_of(link: SessionLink):
    """Yield the live session, renewing it once if the camera refuses."""
    try:
        yield await link.get()
    except IotError:
        if not link.healthy:
            await link.renew()
            yield await link.get()
        else:
            raise
