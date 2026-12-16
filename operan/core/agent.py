"""The agent's work on a monitored computer: sampling, streaming, executing commands, local history."""
from __future__ import annotations

import asyncio
import getpass
import logging
import os
import re
import sqlite3
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

import psutil

from ..shared.errors import ACCESS_DENIED, STALE_TARGET, OperanError
from ..shared.procs import ConnInfo, ProcessKey, ProcInfo, Snapshot
from ..shared.protocol import DELTA, SNAPSHOT, Message

log = logging.getLogger("operan.core")
IS_WINDOWS = psutil.WINDOWS
_ATTRS = ["pid", "ppid", "name", "exe", "username", "status", "memory_info", "num_threads", "create_time"]
_SECRET_FLAG = re.compile(r"^-{1,2}(pass(word)?|pwd|token|secret|key|api[-_]?key)$", re.I)
_SECRET_INLINE = re.compile(r"(?i)((?:pass(?:word)?|pwd|token|secret|api[-_]?key)=)\S+")


def _addr(a) -> str:
    return "%s:%d" % (a.ip, a.port) if a else ""


def mask_cmdline(args: List[str]) -> List[str]:
    """Hide values that look like passwords or tokens before they leave the computer."""
    out, hide_next = [], False
    for a in args:
        if hide_next:
            out.append("****")
            hide_next = False
            continue
        if _SECRET_FLAG.match(a):
            hide_next = True
        out.append(_SECRET_INLINE.sub(r"\1****", a))
    return out


class ProcessSampler:
    """Samples processes and network connections with psutil."""

    def __init__(self):
        self.handles: Dict[ProcessKey, psutil.Process] = {}    # the ProcHandleCache: keeps CPU measurement continuous
        self.seq = 0

    def sample(self) -> Snapshot:
        """Every process and connection now. A process that exits mid-sample is skipped; blocked
        information is marked ``access_limited`` instead of failing the whole sample."""
        self.seq += 1
        procs: Dict[ProcessKey, ProcInfo] = {}
        by_pid: Dict[int, ProcessKey] = {}
        services = self._service_pids()         # once per sample, not once per process
        for proc in psutil.process_iter(_ATTRS):
            try:
                info = proc.info
                key = ProcessKey(info["pid"], round(info["create_time"] or 0.0, 3))
                handle = self.handles.setdefault(key, proc)
                limited = any(info.get(f) is None for f in ("exe", "username", "memory_info"))
                try:
                    cpu = handle.cpu_percent(None)
                except psutil.AccessDenied:
                    cpu, limited = 0.0, True
                procs[key] = ProcInfo(
                    key=key, ppid=info["ppid"] or 0, name=info["name"] or "", exe=info["exe"] or "",
                    user=info["username"] or "", status=info["status"] or "", cpu_percent=round(cpu, 1),
                    memory_rss=info["memory_info"].rss if info.get("memory_info") else 0,
                    num_threads=info["num_threads"] or 0,
                    # Windows: a process the service manager runs. Elsewhere an estimate: started by PID 0 or 1.
                    is_service=key.pid in services if services is not None else (info["ppid"] or 0) <= 1,
                    access_limited=limited)
                by_pid[key.pid] = key
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                continue
        self.prune_handles(set(procs))
        return Snapshot(self.seq, procs, self._connections(by_pid))

    @staticmethod
    def _service_pids() -> Optional[Set[int]]:
        """On Windows, the PIDs of the running services, from the service manager's list. A service
        the agent may not query, or one that stopped while the list was read, is skipped; if the
        list itself is refused, no process counts as a service. None on macOS and Linux."""
        if not IS_WINDOWS:
            return None
        pids: Set[int] = set()
        try:
            for service in psutil.win_service_iter():
                try:
                    pid = service.pid()
                except (psutil.Error, OSError):
                    continue
                if pid:
                    pids.add(pid)
        except (psutil.Error, OSError) as e:
            log.info("could not read the service list (%s)", e.__class__.__name__)
        return pids

    def _connections(self, by_pid: Dict[int, ProcessKey]) -> List[ConnInfo]:
        try:
            pairs = [(c.pid, c) for c in psutil.net_connections(kind="inet")]
        except psutil.AccessDenied:
            # Without administrator rights (e.g. macOS), ask each process we can see instead.
            # A process's own list has no pid field, so the pid is kept next to each connection.
            pairs = []
            for pid in by_pid:
                try:
                    pairs += [(pid, c) for c in psutil.Process(pid).net_connections(kind="inet")]
                except (psutil.Error, OSError):
                    continue
        out = set()
        for pid, c in pairs:
            if pid in by_pid:
                out.add(ConnInfo(by_pid[pid], _addr(c.laddr), _addr(c.raddr), c.status))
        return sorted(out, key=lambda c: (c.owner, c.laddr, c.raddr))

    def details(self, key: ProcessKey) -> Dict:
        """Full details for the process panel. Raises STALE_TARGET if the process is gone."""
        proc = resolve(key)
        try:
            with proc.oneshot():
                out = {"pid": key.pid, "create_time": key.create_time, "exe": proc.exe(), "user": proc.username(),
                       "cmdline": mask_cmdline(proc.cmdline()), "threads": proc.num_threads()}
        except psutil.AccessDenied:
            out = {"pid": key.pid, "create_time": key.create_time, "access_limited": True}
        except psutil.NoSuchProcess:
            raise OperanError(STALE_TARGET, "the process no longer exists")
        try:
            out["connections"] = [{"laddr": _addr(c.laddr), "raddr": _addr(c.raddr), "status": c.status}
                                  for c in proc.net_connections(kind="inet")]
        except (psutil.Error, OSError):
            out["connections"] = []
        return out

    def prune_handles(self, alive: Set[ProcessKey]) -> None:
        for key in [k for k in self.handles if k not in alive]:
            del self.handles[key]


def resolve(key: ProcessKey) -> psutil.Process:
    """The process with this PID *and* this creation time, or STALE_TARGET: a recycled PID never
    receives a command meant for the process that used to have it."""
    try:
        proc = psutil.Process(key.pid)
        if round(proc.create_time(), 3) != round(key.create_time, 3):
            raise OperanError(STALE_TARGET, "PID %d now belongs to another process" % key.pid)
        return proc
    except psutil.NoSuchProcess:
        raise OperanError(STALE_TARGET, "the process no longer exists")


class LocalHistory:
    """The monitored employee's own record of who watched and what was done on this computer."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.executescript(
            "CREATE TABLE IF NOT EXISTS events (t REAL NOT NULL, kind TEXT NOT NULL, monitor TEXT NOT NULL, "
            "action TEXT, process TEXT, result TEXT)")

    def log_view(self, monitor: str, started: bool) -> None:
        self.conn.execute("INSERT INTO events (t, kind, monitor, action) VALUES (?, 'view', ?, ?)",
                          (time.time(), monitor, "started" if started else "ended"))
        self.conn.commit()

    def log_action(self, monitor: str, action: str, process: str, result: str) -> None:
        self.conn.execute("INSERT INTO events (t, kind, monitor, action, process, result) VALUES (?, 'action', ?, ?, ?, ?)",
                          (time.time(), monitor, action, process, result))
        self.conn.commit()

    def recent(self, n: int = 50) -> List[Dict]:
        rows = self.conn.execute("SELECT t, kind, monitor, action, process, result FROM events "
                                 "ORDER BY t DESC LIMIT ?", (n,)).fetchall()
        return [dict(zip(("t", "kind", "monitor", "action", "process", "result"), r)) for r in rows]


class ControlExecutor:
    """Runs control commands on the right process, through psutil only (never a shell)."""

    def __init__(self, history: LocalHistory, notify: Callable[[str, Dict], None] = lambda e, d: None):
        self.history = history
        self.notify = notify

    def execute(self, request_id: str, action: str, key: ProcessKey, monitor_name: str) -> Dict:
        """Find the process, run the action, record it and tell the employee. Returns the
        CONTROL_RESULT body: status, how many processes were affected, and failures."""
        name = "?"
        try:
            proc = resolve(key)
            name = proc.name()
            if action == "KILL_TREE":
                result = self.kill_tree(key)
            elif action == "KILL_PARENT":
                result = self.kill_parent(key)
            else:
                getattr(self, action.lower())(proc)
                result = {"affected": 1, "failed": []}
            status = "OK" if not result["failed"] else "PARTIAL"
        except OperanError as e:
            result, status = {"affected": 0, "failed": [], "message": e.message}, e.code
        body = {"request_id": request_id, "status": status, "action": action, "pid": key.pid,
                "create_time": key.create_time, **result}
        self.history.log_action(monitor_name, action, "%s (%d)" % (name, key.pid), status)
        self.notify("action", {"monitor": monitor_name, "action": action, "process": name, "status": status})
        return body

    @staticmethod
    def _do(fn, proc: psutil.Process) -> bool:
        try:
            fn()
            return True
        except psutil.NoSuchProcess:
            raise OperanError(STALE_TARGET, "the process exited")
        except psutil.AccessDenied:
            raise OperanError(ACCESS_DENIED, "the operating system refused (%s)" % proc.pid)

    def suspend(self, proc: psutil.Process) -> bool:
        return self._do(proc.suspend, proc)

    def resume(self, proc: psutil.Process) -> bool:
        return self._do(proc.resume, proc)

    def terminate(self, proc: psutil.Process) -> bool:
        return self._do(proc.terminate, proc)

    def kill(self, proc: psutil.Process) -> bool:
        return self._do(proc.kill, proc)

    def kill_parent(self, key: ProcessKey) -> Dict:
        parent = resolve(key).parent()
        if parent is None:
            raise OperanError(STALE_TARGET, "the process has no parent")
        resolve(ProcessKey(parent.pid, round(parent.create_time(), 3)))   # verified the same way
        self.kill(parent)
        return {"affected": 1, "failed": []}

    def kill_tree(self, key: ProcessKey, wait_s: float = 3.0) -> Dict:
        """Freeze, then close a whole tree, so no process can start a new child during the kill.
        First verify the root by (PID, creation time) and collect every descendant (depth first), then:
        1. suspend them all from the root down: a frozen process cannot fork;
        2. scan again for children created in between and freeze those too;
        3. kill from the leaves up to the root, and wait until they are really gone."""
        root = resolve(key)
        order: List[psutil.Process] = [root]
        seen: Set[int] = {root.pid}

        def collect() -> List[psutil.Process]:
            new = []
            for parent in list(order):
                try:
                    kids = parent.children(recursive=True)
                except psutil.NoSuchProcess:
                    continue
                for kid in kids:
                    if kid.pid not in seen:
                        seen.add(kid.pid)
                        order.append(kid)
                        new.append(kid)
            return new

        collect()
        failed: List[Dict] = []
        for p in list(order):              # 1. freeze top-down
            self._try(p.suspend, p, failed)
        for p in collect():                # 2. anything born before the freeze took hold
            self._try(p.suspend, p, failed)
        for p in reversed(order):          # 3. leaves first, root last
            self._try(p.kill, p, failed)
        gone, alive = psutil.wait_procs(order, timeout=wait_s)
        for p in alive:
            failed.append({"pid": p.pid, "reason": "still running"})
        return {"affected": len(gone), "failed": failed}

    @staticmethod
    def _try(fn, proc: psutil.Process, failed: List[Dict]) -> None:
        try:
            fn()
        except psutil.NoSuchProcess:
            pass                            # already gone: that is the goal
        except psutil.AccessDenied:
            failed.append({"pid": proc.pid, "reason": "access denied"})


class StreamPublisher:
    """Streams this computer's state to the server, only while someone is watching."""

    def __init__(self, sampler: ProcessSampler, send: Callable[[Message], "asyncio.Future"]):
        self.sampler = sampler
        self.link_send = send
        self.last: Optional[Snapshot] = None
        self.task: Optional[asyncio.Task] = None
        self.interval = 2.0

    async def start(self, interval_ms: int = 2000) -> None:
        """On STREAM_START: one full SNAPSHOT, then deltas every ``interval``."""
        self.interval = interval_ms / 1000.0
        if self.task is not None:
            await self.resync()
            return
        await self.resync()
        self.task = asyncio.create_task(self.loop())

    async def resync(self) -> None:
        self.last = await asyncio.to_thread(self.sampler.sample)
        await self.link_send(Message.make(SNAPSHOT, self.last.to_dict()))

    async def loop(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            snap = await asyncio.to_thread(self.sampler.sample)
            delta = self.last.diff(snap)
            self.last = snap
            if not delta.is_empty():
                await self.link_send(Message.make(DELTA, delta.to_dict()))

    async def stop(self) -> None:
        """On STREAM_STOP or when sharing is paused: stop sampling and forget the last picture."""
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        self.task, self.last = None, None
