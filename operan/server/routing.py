"""Who is connected, who watches which computer, and where control commands go."""
from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING, Callable, Dict, Optional, Set, Tuple

from ..shared.errors import MACHINE_OFFLINE, SHARING_PAUSED, TIMEOUT, OperanError, SendTimeout
from ..shared.protocol import (CONTROL, CONTROL_ACTIONS, ERROR, MACHINE_STATUS, RESYNC, STREAM_START, STREAM_STOP,
                               VIEWER_NOTICE, Message)

if TYPE_CHECKING:   # pragma: no cover
    from .server import ClientHandler

log = logging.getLogger("operan.server")
SILENT_AFTER_S = 30.0


class ConnectionRegistry:
    """The open connections: agents by machine id, monitors by user id, and every logged-in
    connection by user id (so a removed member can be disconnected everywhere)."""

    def __init__(self):
        self.agents: Dict[str, "ClientHandler"] = {}
        self.monitors: Dict[str, Set["ClientHandler"]] = {}
        self.users: Dict[str, Set["ClientHandler"]] = {}
        self.last_seen: Dict["ClientHandler", float] = {}
        self.lock = threading.Lock()

    def add_agent(self, machine_id: str, handler: "ClientHandler") -> None:
        """Register an agent. An agent that connects again replaces its old connection."""
        with self.lock:
            old = self.agents.get(machine_id)
            self.agents[machine_id] = handler
            self.last_seen[handler] = time.monotonic()
        if old is not None and old is not handler:
            old.close()

    def add_user(self, user_id: str, handler: "ClientHandler") -> None:
        """Remember a connection that logged in, whatever its role."""
        with self.lock:
            self.users.setdefault(user_id, set()).add(handler)

    def add_monitor(self, user_id: str, handler: "ClientHandler") -> None:
        with self.lock:
            self.monitors.setdefault(user_id, set()).add(handler)
            self.last_seen[handler] = time.monotonic()

    def seen(self, handler: "ClientHandler") -> None:
        with self.lock:
            if handler in self.last_seen:
                self.last_seen[handler] = time.monotonic()

    def remove(self, handler: "ClientHandler") -> None:
        with self.lock:
            self.last_seen.pop(handler, None)
            for mid, h in list(self.agents.items()):
                if h is handler:
                    del self.agents[mid]
            for by_user in (self.monitors, self.users):
                for uid, hs in list(by_user.items()):
                    hs.discard(handler)
                    if not hs:
                        del by_user[uid]

    def get_agent(self, machine_id: str) -> Optional["ClientHandler"]:
        with self.lock:
            return self.agents.get(machine_id)

    def broadcast_to_monitors(self, msg: Message) -> None:
        with self.lock:
            targets = [h for hs in self.monitors.values() for h in hs]
        for h in targets:
            h.try_send(msg)

    def sweep(self, silent_after_s: float = SILENT_AFTER_S) -> None:
        """Close connections that sent nothing for ``silent_after_s`` (heartbeats come every 10 s)."""
        limit = time.monotonic() - silent_after_s
        with self.lock:
            silent = [h for h, t in self.last_seen.items() if t < limit]
        for h in silent:
            log.info("closing a connection silent for over %.0f s", silent_after_s)
            h.close()

    def disconnect_user(self, user_id: str, machine_ids=()) -> None:
        """Close every connection of a removed member: their logged-in apps and their computers' agents."""
        with self.lock:
            targets = set(self.users.get(user_id, ())) | {self.agents[m] for m in machine_ids if m in self.agents}
        for h in targets:
            h.close()


class SubscriptionManager:
    """Which monitors watch which computer, and the fan-out of updates to them."""

    def __init__(self, registry: ConnectionRegistry, sharing_of: Callable[[str], str]):
        self.viewers: Dict[str, Set["ClientHandler"]] = {}
        self.registry = registry
        self.sharing_of = sharing_of       # machine id -> "ACTIVE" / "PAUSED" (from MachineStore)
        self.lock = threading.Lock()

    def subscribe(self, machine_id: str, handler: "ClientHandler", interval_ms: int = 2000) -> None:
        agent = self.registry.get_agent(machine_id)
        if agent is None:
            raise OperanError(MACHINE_OFFLINE, "the computer is not connected")
        if self.sharing_of(machine_id) != "ACTIVE":
            raise OperanError(SHARING_PAUSED, "the employee paused sharing")
        with self.lock:
            viewers = self.viewers.setdefault(machine_id, set())
            first = not viewers
            viewers.add(handler)
        if first:
            agent.try_send(Message.make(STREAM_START, {"interval_ms": interval_ms}))
        else:
            # A late viewer needs a full picture to start from.
            agent.try_send(Message.make(RESYNC, {}))
        agent.try_send(Message.make(VIEWER_NOTICE, {"watching": True, "viewer_name": handler.username}))

    def unsubscribe(self, machine_id: str, handler: "ClientHandler") -> None:
        with self.lock:
            viewers = self.viewers.get(machine_id)
            if not viewers or handler not in viewers:
                return
            viewers.discard(handler)
            last = not viewers
            if last:
                del self.viewers[machine_id]
        agent = self.registry.get_agent(machine_id)
        if agent is not None:
            agent.try_send(Message.make(VIEWER_NOTICE, {"watching": False, "viewer_name": handler.username}))
            if last:
                agent.try_send(Message.make(STREAM_STOP, {}))

    def unsubscribe_everywhere(self, handler: "ClientHandler") -> None:
        with self.lock:
            machines = [m for m, vs in self.viewers.items() if handler in vs]
        for m in machines:
            self.unsubscribe(m, handler)

    def fan_out(self, machine_id: str, msg: Message) -> None:
        """Send ``msg`` to every viewer, each with its own send timeout. A viewer that cannot take
        it in time is disconnected (it reconnects and gets a full snapshot), and the others keep
        getting updates: one slow monitor never holds the agent's thread for the rest."""
        with self.lock:
            viewers = list(self.viewers.get(machine_id, ()))
        for v in viewers:
            try:
                v.conn.send(msg)
            except (SendTimeout, OSError):
                log.info("dropping a slow or closed viewer of %s", machine_id)
                with self.lock:
                    self.viewers.get(machine_id, set()).discard(v)
                v.close()

    def drop_machine(self, machine_id: str, reason: str) -> None:
        """The agent left or sharing was paused: tell every viewer and forget them."""
        with self.lock:
            viewers = self.viewers.pop(machine_id, set())
        for v in viewers:
            v.try_send(Message.make(MACHINE_STATUS, {"machine_id": machine_id, "status": reason}))


class ControlRouter:
    """Control commands from a monitor to an agent, and the result back. Also used for
    DETAILS_REQ, which follows the same request/answer path."""

    allowed_actions = CONTROL_ACTIONS

    def __init__(self, registry: ConnectionRegistry, sharing_of: Callable[[str], str], timeout: float = 10.0):
        self.pending: Dict[str, Tuple["ClientHandler", threading.Timer, str]] = {}
        self.registry = registry
        self.sharing_of = sharing_of
        self.timeout = timeout
        self.lock = threading.Lock()

    def forward(self, msg: Message, monitor: "ClientHandler") -> None:
        body = dict(msg.body)
        machine_id = body.pop("machine_id", None)
        if msg.type == CONTROL and body.get("action") not in self.allowed_actions:
            raise OperanError("BAD_MESSAGE", "unknown action")
        agent = self.registry.get_agent(machine_id or "")
        if agent is None:
            raise OperanError(MACHINE_OFFLINE, "the computer is not connected")
        if self.sharing_of(machine_id) != "ACTIVE":
            raise OperanError(SHARING_PAUSED, "the employee paused sharing")
        request_id = body.get("request_id") or msg.id
        body["request_id"] = request_id
        if msg.type == CONTROL:
            body["monitor_name"] = monitor.username     # the agent shows who acted; the monitor cannot fake it
        timer = threading.Timer(self.timeout, self.on_timeout, args=(request_id,))
        timer.daemon = True
        with self.lock:
            self.pending[request_id] = (monitor, timer, msg.id)
        timer.start()
        agent.try_send(Message.make(msg.type, body))

    def on_result(self, msg: Message) -> None:
        request_id = msg.body.get("request_id")
        with self.lock:
            entry = self.pending.pop(request_id, None)
        if entry is None:
            return          # late answer after a timeout, or an answer nobody asked for
        monitor, timer, original_id = entry
        timer.cancel()
        monitor.try_send(Message.make(msg.type, msg.body, re=original_id))

    def on_timeout(self, request_id: str) -> None:
        with self.lock:
            entry = self.pending.pop(request_id, None)
        if entry is not None:
            monitor, _timer, original_id = entry
            monitor.try_send(Message.make(ERROR, {"code": TIMEOUT, "message": "the agent did not answer in time"},
                                        re=original_id))
