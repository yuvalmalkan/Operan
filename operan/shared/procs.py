"""The process model shared by the agent and the monitor's side: stable keys, snapshots and deltas.

A process is identified by (PID, creation time) together: an operating system reuses PIDs, so a
PID alone can point at a different process a second later. Snapshots are dictionaries keyed by
that pair, and the change between two snapshots is found in one pass over both (``Snapshot.diff``).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .errors import BadMessage, OutOfSync

CPU_EPSILON = 0.5        # percent points of CPU that do not count as a change
MEMORY_EPSILON = 0.01    # a 1% change of resident memory does not count as a change


@dataclass(frozen=True, order=True)
class ProcessKey:
    """A stable identity of one process: frozen, so it can be a dictionary key."""

    pid: int
    create_time: float

    @classmethod
    def from_process(cls, proc) -> "ProcessKey":
        """From a ``psutil.Process``."""
        return cls(proc.pid, round(proc.create_time(), 3))

    def to_wire(self) -> str:
        return "%d:%.3f" % (self.pid, self.create_time)

    @classmethod
    def from_wire(cls, text: str) -> "ProcessKey":
        try:
            pid, _, created = text.partition(":")
            key = cls(int(pid), round(float(created), 3))
        except (ValueError, TypeError):
            raise BadMessage("bad process key")
        if key.pid < 0:
            raise BadMessage("bad process key")
        return key


@dataclass
class ProcInfo:
    """One process in a sample: a node of the graph on the monitor's screen."""

    key: ProcessKey
    ppid: int
    name: str
    exe: str = ""
    user: str = ""
    status: str = ""
    cpu_percent: float = 0.0
    memory_rss: int = 0
    num_threads: int = 0
    is_service: bool = False
    access_limited: bool = False

    _COMPARED = ("ppid", "name", "exe", "user", "status", "num_threads", "is_service", "access_limited")

    def changed_fields(self, prev: "ProcInfo") -> Dict[str, Any]:
        """Only the fields that changed since ``prev`` (the same process in the previous sample).
        Small CPU and memory moves are noise and are not sent."""
        out = {f: getattr(self, f) for f in self._COMPARED if getattr(self, f) != getattr(prev, f)}
        if abs(self.cpu_percent - prev.cpu_percent) >= CPU_EPSILON:
            out["cpu_percent"] = self.cpu_percent
        base = max(prev.memory_rss, 1)
        if abs(self.memory_rss - prev.memory_rss) / base >= MEMORY_EPSILON:
            out["memory_rss"] = self.memory_rss
        return out

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["key"] = self.key.to_wire()
        return d

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "ProcInfo":
        d = dict(d)
        d["key"] = ProcessKey.from_wire(d["key"])
        return cls(**d)


@dataclass(frozen=True)
class ConnInfo:
    """One network connection and the process that owns it."""

    owner: ProcessKey
    laddr: str
    raddr: str
    status: str

    def to_dict(self) -> Dict[str, Any]:
        return {"owner": self.owner.to_wire(), "laddr": self.laddr, "raddr": self.raddr, "status": self.status}

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "ConnInfo":
        return cls(ProcessKey.from_wire(d["owner"]), d.get("laddr", ""), d.get("raddr", ""), d.get("status", ""))


@dataclass
class Delta:
    """The changes between two consecutive samples."""

    seq: int
    base_seq: int
    added: List[ProcInfo] = field(default_factory=list)
    removed: List[ProcessKey] = field(default_factory=list)
    changed: Dict[ProcessKey, Dict[str, Any]] = field(default_factory=dict)
    conns_added: List[ConnInfo] = field(default_factory=list)
    conns_removed: List[ConnInfo] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not (self.added or self.removed or self.changed or self.conns_added or self.conns_removed)

    def apply_to(self, snap: "Snapshot") -> "Snapshot":
        """The snapshot after these changes. A delta that does not continue ``snap`` raises
        OutOfSync, and the receiving side asks for a full snapshot (RESYNC)."""
        if snap.seq != self.base_seq:
            raise OutOfSync("delta %d continues %d, have %d" % (self.seq, self.base_seq, snap.seq))
        procs = dict(snap.procs)
        for key in self.removed:
            procs.pop(key, None)
        for info in self.added:
            procs[info.key] = info
        for key, fields_ in self.changed.items():
            if key in procs:
                procs[key] = replace(procs[key], **fields_)
        gone = set(self.conns_removed)
        conns = [c for c in snap.conns if c not in gone] + list(self.conns_added)
        return Snapshot(self.seq, procs, conns)

    def to_dict(self) -> Dict[str, Any]:
        return {"seq": self.seq, "base_seq": self.base_seq,
                "added": [p.to_dict() for p in self.added],
                "removed": [k.to_wire() for k in self.removed],
                "changed": {k.to_wire(): v for k, v in self.changed.items()},
                "conns_added": [c.to_dict() for c in self.conns_added],
                "conns_removed": [c.to_dict() for c in self.conns_removed]}

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Delta":
        return cls(int(d["seq"]), int(d["base_seq"]),
                   [ProcInfo.from_dict(p) for p in d.get("added", [])],
                   [ProcessKey.from_wire(k) for k in d.get("removed", [])],
                   {ProcessKey.from_wire(k): v for k, v in d.get("changed", {}).items()},
                   [ConnInfo.from_dict(c) for c in d.get("conns_added", [])],
                   [ConnInfo.from_dict(c) for c in d.get("conns_removed", [])])


@dataclass
class Snapshot:
    """A full picture of the computer in one sample."""

    seq: int
    procs: Dict[ProcessKey, ProcInfo] = field(default_factory=dict)
    conns: List[ConnInfo] = field(default_factory=list)

    def diff(self, newer: "Snapshot") -> Delta:
        """Added, removed and changed processes between this sample and ``newer``, in one pass
        over both dictionaries: O(n) in the number of processes."""
        delta = Delta(seq=newer.seq, base_seq=self.seq)
        for key, info in newer.procs.items():
            old = self.procs.get(key)
            if old is None:
                delta.added.append(info)
            else:
                changes = info.changed_fields(old)
                if changes:
                    delta.changed[key] = changes
        delta.removed = [key for key in self.procs if key not in newer.procs]
        before, after = set(self.conns), set(newer.conns)
        delta.conns_added = [c for c in newer.conns if c not in before]
        delta.conns_removed = [c for c in self.conns if c not in after]
        return delta

    def to_dict(self) -> Dict[str, Any]:
        return {"seq": self.seq, "processes": [p.to_dict() for p in self.procs.values()],
                "connections": [c.to_dict() for c in self.conns]}

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Snapshot":
        procs = [ProcInfo.from_dict(p) for p in d.get("processes", [])]
        return cls(int(d["seq"]), {p.key: p for p in procs}, [ConnInfo.from_dict(c) for c in d.get("connections", [])])
