"""Operan Core: settings, the pinned connection to the server, the local bridge to the UI, and CoreApp."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import platform
import secrets
import ssl
import tomllib
from pathlib import Path
from typing import Awaitable, Callable, Dict, Optional, Set, Tuple

import tomli_w
import websockets
from websockets.asyncio.server import serve

from ..shared.errors import TIMEOUT, CertificateMismatch, OperanError
from ..shared.procs import ProcessKey
from ..shared.protocol import (AGENT_AUTH, CONTROL, CONTROL_RESULT, CREATE_JOIN_CODE, DELTA, DETAILS, DETAILS_REQ,
                               ERROR, HELLO, LOGOUT, MACHINE_LIST, MACHINE_STATUS, MEMBERS, PING, PROTOCOL_VERSION,
                               REMOVE_MEMBER, RESYNC, REVOKE_JOIN_CODE, SET_ROLE, SHARING_UPDATE, SNAPSHOT,
                               STREAM_START, STREAM_STOP, SUBSCRIBE, UNSUBSCRIBE, VIEWER_NOTICE, AsyncFramedConnection,
                               Message)
from .agent import ControlExecutor, LocalHistory, ProcessSampler, StreamPublisher

log = logging.getLogger("operan.core")
AGENT, CLIENT = "AGENT", "CLIENT"


def _write_private(path: Path, data: str) -> None:
    """Write a file only its owner can read (0600 from the first byte)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(data)


class ConfigStore:
    """Local settings (config.toml, no secrets) and the computer's token (a private file)."""

    def __init__(self, app_dir: str, token_dir: Optional[str] = None):
        self.config_path = Path(app_dir) / "config.toml"
        self.token_path = Path(token_dir or app_dir) / "machine.token"
        self.server_address: Optional[str] = None
        self.fingerprint: Optional[str] = None
        self.sample_interval = 2.0

    def load(self) -> None:
        if self.config_path.exists():
            data = tomllib.loads(self.config_path.read_text())
            self.server_address = data.get("server_address")
            self.fingerprint = data.get("fingerprint")
            self.sample_interval = float(data.get("sample_interval", 2.0))

    def save_server(self, address: str, fingerprint: str) -> None:
        self.server_address, self.fingerprint = address, fingerprint
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(tomli_w.dumps({"server_address": address, "fingerprint": fingerprint,
                                                   "sample_interval": self.sample_interval}))

    def read_token(self) -> Optional[Tuple[str, str]]:
        if not self.token_path.exists():
            return None
        data = json.loads(self.token_path.read_text())
        return data["machine_id"], data["machine_token"]

    def write_token(self, machine_id: str, token: str) -> None:
        _write_private(self.token_path, json.dumps({"machine_id": machine_id, "machine_token": token}))


def machine_info() -> Dict:
    """This computer's name and operating system: the body of ENROLL."""
    family = {"Darwin": "macOS"}.get(platform.system(), platform.system()) or "unknown"
    version = platform.mac_ver()[0] if family == "macOS" else platform.release()
    return {"hostname": (platform.node() or "unknown")[:255],
            "os": {"family": family[:32], "version": version[:64], "arch": platform.machine()[:32]}}


def peer_fingerprint(writer: asyncio.StreamWriter) -> str:
    der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    return hashlib.sha256(der).hexdigest()


class ServerLink:
    """The encrypted connection to the server, pinned to the certificate's fingerprint, with reconnect."""

    def __init__(self):
        self.conn: Optional[AsyncFramedConnection] = None
        self.expected_fingerprint: Optional[str] = None
        self.backoff = 1.0
        self.handlers: Dict[str, Callable[[Message], Awaitable[None]]] = {}
        self._waiting: Dict[str, asyncio.Future] = {}
        self._address: Optional[str] = None

    @staticmethod
    def _client_context() -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_3
        # The certificate is self-signed: trust comes from the pinned fingerprint, checked below.
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        return ctx

    async def _open(self, address: str):
        host, _, port = address.rpartition(":")
        return await asyncio.wait_for(asyncio.open_connection(host, int(port), ssl=self._client_context()), 10)

    async def connect(self, address: str, fingerprint: str) -> None:
        """Connect with TLS 1.3 and accept only the certificate whose SHA-256 is ``fingerprint``."""
        reader, writer = await self._open(address)
        if not hmac.compare_digest(peer_fingerprint(writer), fingerprint.lower()):
            writer.close()
            raise CertificateMismatch("the server's certificate does not match the pinned fingerprint")
        self.conn, self.expected_fingerprint, self._address = AsyncFramedConnection(reader, writer), fingerprint, address

    async def connect_first_time(self, address: str) -> str:
        """The founder's first connection (no join code): trust on first use, return the fingerprint."""
        reader, writer = await self._open(address)
        fp = peer_fingerprint(writer)
        self.conn, self.expected_fingerprint, self._address = AsyncFramedConnection(reader, writer), fp, address
        return fp

    async def send(self, msg: Message) -> None:
        await self.conn.send(msg)

    async def request(self, type_: str, body: Optional[Dict] = None, timeout: float = 10.0) -> Message:
        """Send a request and wait for the answer whose ``re`` matches it."""
        msg = Message.make(type_, body)
        fut = asyncio.get_running_loop().create_future()
        self._waiting[msg.id] = fut
        try:
            await self.send(msg)
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise OperanError(TIMEOUT, "no answer to %s" % type_)
        finally:
            self._waiting.pop(msg.id, None)

    async def read_loop(self) -> None:
        """Read messages until the connection drops: answers wake their request, the rest go to handlers."""
        while True:
            msg = await self.conn.recv()
            if msg is None:
                return
            fut = self._waiting.get(msg.re) if msg.re else None
            if fut is not None and not fut.done():
                fut.set_result(msg)
                continue
            handler = self.handlers.get(msg.type)
            if handler is not None:
                try:
                    await handler(msg)
                except Exception:
                    log.exception("handler for %s failed", msg.type)

    async def run_forever(self, on_connected: Callable[[], Awaitable[None]]) -> None:
        """Keep the link up: after a drop wait ``backoff``, double it up to a minute, reconnect,
        and reset it after a successful connection."""
        while True:
            try:
                if self.conn is None:
                    await self.connect(self._address, self.expected_fingerprint)
                self.backoff = 1.0
                await on_connected()
                await self.read_loop()
            except CertificateMismatch:
                raise                      # never retry against a different certificate
            except (OSError, asyncio.TimeoutError, OperanError) as e:
                log.info("server link down (%s), retrying in %.0f s", e.__class__.__name__, self.backoff)
            self.conn = None
            await asyncio.sleep(self.backoff)
            self.backoff = min(self.backoff * 2, 60.0)

    async def close(self) -> None:
        if self.conn is not None:
            await self.conn.close()
            self.conn = None


class UiBridge:
    """The local WebSocket the UI talks to (JSON-RPC 2.0), reachable only from this computer and
    only with the random token written to a private bridge file."""

    def __init__(self, bridge_file: str, role: str, allowed_origin: str = "app://operan"):
        self.port = 0
        self.token = secrets.token_urlsafe(32)
        self.bridge_file = Path(bridge_file)
        self.allowed_origin = allowed_origin
        self.role = role                      # MONITORED or MONITOR: what this computer's user may do
        self.methods: Dict[str, Tuple[Callable[[Dict], Awaitable], Set[str]]] = {}
        self.clients: Set = set()
        self._server = None

    def register(self, name: str, fn: Callable[[Dict], Awaitable], roles: Set[str]) -> None:
        self.methods[name] = (fn, roles)

    async def start(self) -> None:
        self._server = await serve(self.handle_connection, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        _write_private(self.bridge_file, json.dumps({"port": self.port, "token": self.token}))

    async def handle_connection(self, ws) -> None:
        origin = ws.request.headers.get("Origin")
        if origin is not None and origin != self.allowed_origin:
            await ws.close(4403, "origin")         # a web page in a browser is not the app
            return
        try:
            first = json.loads(await asyncio.wait_for(ws.recv(), 5))
            ok = hmac.compare_digest(str(first.get("token", "")), self.token)
        except (asyncio.TimeoutError, ValueError, AttributeError, websockets.ConnectionClosed):
            ok = False
        if not ok:
            await ws.close(4401, "token")
            return
        self.clients.add(ws)
        try:
            async for raw in ws:
                await ws.send(json.dumps(await self._answer(raw)))
        except websockets.ConnectionClosed:
            pass
        finally:
            self.clients.discard(ws)

    async def _answer(self, raw) -> Dict:
        try:
            req = json.loads(raw)
            rid, method, params = req.get("id"), req.get("method"), req.get("params") or {}
        except (ValueError, AttributeError):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        return await self.call(rid, method, params)

    async def call(self, rid, method: str, params: Dict) -> Dict:
        entry = self.methods.get(method)
        if entry is None or self.role not in entry[1]:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not allowed"}}
        try:
            return {"jsonrpc": "2.0", "id": rid, "result": await entry[0](params)}
        except OperanError as e:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": 1, "message": e.message, "data": e.code}}

    async def notify(self, event: str, data: Dict) -> None:
        payload = json.dumps({"jsonrpc": "2.0", "method": event, "params": data})
        for ws in list(self.clients):
            try:
                await ws.send(payload)
            except websockets.ConnectionClosed:
                self.clients.discard(ws)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        try:
            self.bridge_file.unlink()
        except FileNotFoundError:
            pass


# Server messages a monitor's UI may send through the bridge.
MONITOR_REQUESTS = {MACHINE_LIST, SUBSCRIBE, UNSUBSCRIBE, CONTROL, DETAILS_REQ, RESYNC,
                    CREATE_JOIN_CODE, REVOKE_JOIN_CODE, MEMBERS, SET_ROLE, REMOVE_MEMBER, LOGOUT}
# The name of the bridge event the UI gets for each server message passed on to it.
UI_EVENTS = {SNAPSHOT: "snapshot", DELTA: "delta", MACHINE_STATUS: "machine_status", CONTROL_RESULT: "control_result",
             DETAILS: "details", ERROR: "error", VIEWER_NOTICE: "viewer_notice"}


class CoreApp:
    """Entry point of Operan Core: starts the parts that fit this computer."""

    def __init__(self, app_dir: str, mode: str, token_dir: Optional[str] = None):
        self.config = ConfigStore(app_dir, token_dir)
        self.link = ServerLink()
        self.mode = mode
        self.bridge = UiBridge(str(Path(app_dir) / "bridge.json"), "MONITORED" if mode == AGENT else "MONITOR")
        self.publisher: Optional[StreamPublisher] = None
        self.executor: Optional[ControlExecutor] = None
        self.history: Optional[LocalHistory] = None
        self.sharing = "ACTIVE"
        if mode == AGENT:
            self.history = LocalHistory(str(Path(app_dir) / "history.db"))
            self.sampler = ProcessSampler()
            self.publisher = StreamPublisher(self.sampler, self.link.send)
            self.executor = ControlExecutor(self.history)

    async def run(self, until: Optional[asyncio.Event] = None) -> None:
        """Read the settings, open the bridge and the server link, and keep going until told to stop."""
        self.config.load()
        if self.executor is not None:
            # Commands run in a worker thread; the UI notice is handed back to the event loop.
            loop = asyncio.get_running_loop()
            self.executor.notify = lambda e, d: asyncio.run_coroutine_threadsafe(self.bridge.notify(e, d), loop)
        await self.bridge.start()
        self._register_bridge_methods()
        for t in (STREAM_START, STREAM_STOP, RESYNC, CONTROL, DETAILS_REQ, *UI_EVENTS):
            self.link.handlers[t] = self.handle_server_message
        await self.link.connect(self.config.server_address, self.config.fingerprint)
        task = asyncio.create_task(self.link.run_forever(self._on_connected))
        heartbeat = asyncio.create_task(self._heartbeat())
        try:
            await (until.wait() if until else asyncio.Event().wait())
        finally:
            task.cancel()
            heartbeat.cancel()
            await self.shutdown()

    async def _on_connected(self) -> None:
        await self.link.send(Message.make(HELLO, {"protocol_version": PROTOCOL_VERSION,
                                                  "platform": platform.system()}))
        if self.mode == AGENT:
            creds = self.config.read_token()
            if creds is not None:
                await self.link.send(Message.make(AGENT_AUTH, {"machine_id": creds[0], "machine_token": creds[1]}))

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(10)
            if self.link.conn is not None:
                try:
                    await self.link.send(Message.make(PING))
                except (OSError, OperanError):
                    pass

    async def handle_server_message(self, msg: Message) -> None:
        """Stream and control messages go to the agent's parts; everything else to the UI."""
        if self.mode == AGENT:
            if msg.type == STREAM_START and self.sharing == "ACTIVE":
                await self.publisher.start(int(msg.body.get("interval_ms", 2000)))
            elif msg.type == STREAM_STOP:
                await self.publisher.stop()
            elif msg.type == RESYNC and self.publisher.task is not None:
                await self.publisher.resync()
            elif msg.type == CONTROL:
                b = msg.body
                result = await asyncio.to_thread(self.executor.execute, b["request_id"], b["action"],
                                                 ProcessKey(b["pid"], b["create_time"]), b.get("monitor_name", "?"))
                await self.link.send(Message.make(CONTROL_RESULT, result))
            elif msg.type == DETAILS_REQ:
                b = msg.body
                try:
                    details = await asyncio.to_thread(self.sampler.details, ProcessKey(b["pid"], b["create_time"]))
                except OperanError as e:
                    details = {"error": e.code}
                await self.link.send(Message.make(DETAILS, {"request_id": b.get("request_id"), **details}))
            elif msg.type == VIEWER_NOTICE:
                self.history.log_view(msg.body.get("viewer_name", "?"), bool(msg.body.get("watching")))
                await self.bridge.notify(UI_EVENTS[VIEWER_NOTICE], msg.body)
            return
        await self.bridge.notify(UI_EVENTS.get(msg.type, msg.type), msg.body)

    def _register_bridge_methods(self) -> None:
        async def status(_p):
            return {"mode": self.mode, "connected": self.link.conn is not None, "sharing": self.sharing}

        async def history(p):
            return self.history.recent(int(p.get("limit", 50))) if self.history else []

        async def set_sharing(p):
            self.sharing = "PAUSED" if p.get("paused") else "ACTIVE"
            if self.sharing == "PAUSED":
                await self.publisher.stop()
            await self.link.send(Message.make(SHARING_UPDATE, {"state": self.sharing}))
            return {"sharing": self.sharing}

        async def request(p):
            if p.get("type") not in MONITOR_REQUESTS:
                raise OperanError("FORBIDDEN", "not a monitor request")
            answer = await self.link.request(p["type"], p.get("body") or {})
            return {"type": answer.type, "body": answer.body}

        self.bridge.register("status", status, {"MONITORED", "MONITOR"})
        self.bridge.register("history", history, {"MONITORED"})
        self.bridge.register("set_sharing", set_sharing, {"MONITORED"})
        self.bridge.register("request", request, {"MONITOR"})

    async def shutdown(self) -> None:
        """Stop sampling, close the connections and delete the bridge file (also on a crash)."""
        if self.publisher is not None:
            await self.publisher.stop()
        await self.link.close()
        await self.bridge.close()
