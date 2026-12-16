"""Operan Core: sampling, control on real (spawned) processes, the local bridge, and the whole
system end to end on localhost."""
import asyncio
import inspect
import json
import os
import platform
import re
import subprocess
import sys
import time

import psutil
import pytest
import websockets

from operan.core import agent
from operan.core.agent import ControlExecutor, LocalHistory, ProcessSampler, mask_cmdline, resolve
from operan.core.app import AGENT, ConfigStore, CoreApp, ServerLink, UiBridge, machine_info
from operan.server.mailer import Mailer
from operan.server.server import OperanServer
from operan.shared.errors import CertificateMismatch, OperanError
from operan.shared.procs import ProcessKey, Snapshot
from operan.shared.protocol import (CONTROL, CONTROL_RESULT, CREATE_JOIN_CODE, CREATE_ORG, DELTA, ENROLL, JOIN,
                                    JOIN_CONFIRM, LOGIN, LOGIN_OK, MACHINE_STATUS, OK, REGISTER, SNAPSHOT, SUBSCRIBE,
                                    VERIFY_EMAIL, Message)

PY = sys.executable
TREE = ("import subprocess,sys,time;"
        "kids=[subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']) for _ in range(3)];"
        "time.sleep(60)")


def key_of(pid):
    p = psutil.Process(pid)
    return ProcessKey(pid, round(p.create_time(), 3))


def wait_children(pid, n, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        kids = psutil.Process(pid).children(recursive=True)
        if len(kids) >= n:
            return kids
        time.sleep(0.05)
    raise AssertionError("children did not start")


# ---- sampling ---------------------------------------------------------------------------------


def test_secrets_in_command_lines_are_masked():
    assert mask_cmdline(["app", "--password", "hunter2", "token=abc", "-v"]) == ["app", "--password", "****",
                                                                                 "token=****", "-v"]


def test_a_new_process_shows_up_in_the_next_sample_with_its_parent():
    sampler = ProcessSampler()
    first = sampler.sample()
    assert key_of(os.getpid()) in first.procs
    child = subprocess.Popen([PY, "-c", "import time; time.sleep(30)"])
    try:
        time.sleep(0.2)
        delta = first.diff(sampler.sample())
        added = {p.key.pid: p for p in delta.added}
        assert child.pid in added and added[child.pid].ppid == os.getpid()
    finally:
        child.kill(); child.wait()


def test_machine_info_is_the_enroll_body_the_server_accepts():
    info = machine_info()
    assert set(info) == {"hostname", "os"} and set(info["os"]) == {"family", "version", "arch"}
    assert info["hostname"] and info["os"]["family"] and info["os"]["arch"]
    if sys.platform == "darwin":
        assert info["os"]["family"] == "macOS" and info["os"]["version"] == platform.mac_ver()[0]
    assert Message.parse(Message.make(ENROLL, info).to_frame()[4:]).body == info


class FakeService:
    """Stands in for psutil's WindowsService: ``pid()`` returns a PID, None, or raises."""

    def __init__(self, pid=None, error=None):
        self._pid, self.error = pid, error

    def pid(self):
        if self.error is not None:
            raise self.error
        return self._pid


def on_windows(monkeypatch, services):
    """Pretend to be Windows, with ``services`` as the service manager's list; count the reads."""
    reads = []

    def win_service_iter():
        reads.append(1)
        yield from services()

    monkeypatch.setattr(agent, "IS_WINDOWS", True)
    monkeypatch.setattr(psutil, "win_service_iter", win_service_iter, raising=False)
    return reads


def test_on_windows_is_service_comes_from_the_service_list_read_once_per_sample(monkeypatch):
    me = os.getpid()                    # this test's process: not started by PID 0 or 1, so not an estimated service
    reads = on_windows(monkeypatch, lambda: [FakeService(me), FakeService(None), FakeService(error=psutil.AccessDenied(4)),
                                             FakeService(error=psutil.NoSuchProcess(5))])
    snap = ProcessSampler().sample()
    assert len(reads) == 1 and len(snap.procs) > 1
    assert [p.key.pid for p in snap.procs.values() if p.is_service] == [me]


def test_on_windows_a_refused_service_list_does_not_stop_the_sample(monkeypatch):
    def refused():
        raise psutil.AccessDenied()

    on_windows(monkeypatch, refused)
    snap = ProcessSampler().sample()
    assert snap.procs and not any(p.is_service for p in snap.procs.values())

    def cut_short():                    # the list breaks halfway: the services read so far still count
        yield FakeService(os.getpid())
        raise OSError("RPC server unavailable")

    on_windows(monkeypatch, cut_short)
    assert [p.key.pid for p in ProcessSampler().sample().procs.values() if p.is_service] == [os.getpid()]


def test_on_macos_and_linux_is_service_is_the_parent_pid_estimate(monkeypatch):
    monkeypatch.setattr(agent, "IS_WINDOWS", False)
    monkeypatch.setattr(psutil, "win_service_iter", lambda: pytest.fail("no service list here"), raising=False)
    snap = ProcessSampler().sample()
    assert all(p.is_service == (p.ppid <= 1) for p in snap.procs.values())
    assert any(p.is_service for p in snap.procs.values()) and not snap.procs[key_of(os.getpid())].is_service


def test_details_of_a_gone_process_is_a_stale_target():
    with pytest.raises(OperanError) as e:
        ProcessSampler().details(ProcessKey(999999, 1.0))
    assert e.value.code == "STALE_TARGET"


# ---- control (tests 14, 15, 16) ---------------------------------------------------------------------


@pytest.fixture
def executor(tmp_path):
    return ControlExecutor(LocalHistory(str(tmp_path / "h.db")))


def test_suspend_and_resume_stop_and_restart_a_process(executor):
    p = subprocess.Popen([PY, "-c", "import time\nwhile True: time.sleep(0.05)"])
    try:
        time.sleep(0.3)
        key = key_of(p.pid)
        assert executor.execute("r1", "SUSPEND", key, "noa")["status"] == "OK"
        assert psutil.Process(p.pid).status() == psutil.STATUS_STOPPED
        assert executor.execute("r2", "RESUME", key, "noa")["status"] == "OK"
        assert psutil.Process(p.pid).status() != psutil.STATUS_STOPPED
    finally:
        p.kill(); p.wait()


def test_kill_tree_closes_the_root_and_all_descendants(executor):
    root = subprocess.Popen([PY, "-c", TREE])
    kids = wait_children(root.pid, 3)
    result = executor.execute("r3", "KILL_TREE", key_of(root.pid), "noa")
    root.wait(timeout=5)
    assert result["status"] == "OK" and result["affected"] == 4 and result["failed"] == []
    assert not any(k.is_running() and k.status() != psutil.STATUS_ZOMBIE for k in kids)
    (entry,) = executor.history.recent()
    assert entry["monitor"] == "noa" and entry["action"] == "KILL_TREE" and entry["result"] == "OK"


def test_kill_tree_numbers_its_steps_the_same_in_the_comments_and_the_docstring():
    code = inspect.getsource(ControlExecutor.kill_tree).split('"""')[2]     # the body after the docstring
    steps_in_comments = re.findall(r"#\s*(\d+)\.", code)
    steps_in_docstring = re.findall(r"^\s*(\d+)\. ", ControlExecutor.kill_tree.__doc__, re.M)
    assert steps_in_comments == steps_in_docstring == ["1", "2", "3"]


def test_a_recycled_pid_is_never_the_target(executor):
    p = subprocess.Popen([PY, "-c", "import time; time.sleep(30)"])
    try:
        stale = ProcessKey(p.pid, key_of(p.pid).create_time - 100)   # same PID, another creation time
        assert executor.execute("r4", "KILL", stale, "noa")["status"] == "STALE_TARGET"
        assert psutil.pid_exists(p.pid)
    finally:
        p.kill(); p.wait()


# ---- the local bridge (test 20) -------------------------------------------------------------------------


async def test_the_bridge_refuses_a_client_without_the_token(tmp_path):
    bridge = UiBridge(str(tmp_path / "bridge.json"), "MONITORED")

    async def status(_p):
        return {"ok": True}

    bridge.register("status", status, {"MONITORED"})
    bridge.register("request", status, {"MONITOR"})
    await bridge.start()
    info = json.loads((tmp_path / "bridge.json").read_text())
    assert oct((tmp_path / "bridge.json").stat().st_mode & 0o777) == "0o600"
    url = "ws://127.0.0.1:%d" % info["port"]
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"token": "wrong"}))
        with pytest.raises(websockets.ConnectionClosed):
            await ws.recv()
    async with websockets.connect(url, origin="https://evil.example") as ws:
        with pytest.raises(websockets.ConnectionClosed):
            await ws.recv()
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"token": info["token"]}))
        await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "status"}))
        assert json.loads(await ws.recv())["result"] == {"ok": True}
        await ws.send(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "request", "params": {}}))
        assert json.loads(await ws.recv())["error"]["message"] == "method not allowed"
    await bridge.close()
    assert not (tmp_path / "bridge.json").exists()


# ---- end to end (tests 1-3, 10, 11, 13, 15, 19) --------------------------------------------------------------


async def wait_for(pred, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        value = pred()
        if value:
            return value
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met in time")


async def account(link, server, name, password="correct horse 42 battery"):
    await link.request(REGISTER, {"username": name, "email": "%s@example.com" % name, "password": password})
    code = server.mailer.outbox[-1][1]
    assert (await link.request(VERIFY_EMAIL, {"identifier": name, "code": code})).type == OK
    ok = await link.request(LOGIN, {"identifier": name, "password": password})
    assert ok.type == LOGIN_OK, ok.body
    return ok


async def test_the_whole_system_on_localhost(tmp_path):
    server = OperanServer(str(tmp_path / "server"), host="127.0.0.1", port=0, mailer=Mailer(dev_mode=True),
                          public_host="127.0.0.1")
    server.start(background=True)
    address = "127.0.0.1:%d" % server.port
    founder, worker = ServerLink(), ServerLink()
    agent_done = asyncio.Event()
    agent_task = None
    try:
        # The founder connects with only the address and pins what it gets (TOFU).
        assert await founder.connect_first_time(address) == server.fingerprint
        readers = [asyncio.create_task(founder.read_loop())]
        seen = []
        for t in (SNAPSHOT, DELTA, MACHINE_STATUS):
            founder.handlers[t] = lambda m: asyncio.sleep(0, seen.append(m))
        await account(founder, server, "noa")
        assert (await founder.request(CREATE_ORG, {"org_name": "Acme"})).type == OK
        code = (await founder.request(CREATE_JOIN_CODE, {"expires_in_days": 7})).body["code"]

        # An employee connects with the join code: address and fingerprint come from it.
        join_address, fingerprint, _secret = code.split("/")
        with pytest.raises(CertificateMismatch):
            await ServerLink().connect(join_address, "0" * 64)       # a man in the middle's certificate
        await worker.connect(join_address, fingerprint)
        readers.append(asyncio.create_task(worker.read_loop()))
        assert (await worker.request(JOIN, {"code": code})).body["org_name"] == "Acme"
        assert (await worker.request(JOIN_CONFIRM, {"code": code})).type == OK
        await account(worker, server, "dan")
        creds = (await worker.request(ENROLL, machine_info())).body
        app_dir = tmp_path / "agent"
        config = ConfigStore(str(app_dir))
        config.save_server(join_address, fingerprint)
        config.write_token(creds["machine_id"], creds["machine_token"])

        # The agent starts; the monitor sees the computer come online and watches it.
        agent = CoreApp(str(app_dir), AGENT)
        agent_task = asyncio.create_task(agent.run(agent_done))
        await wait_for(lambda: any(m.type == MACHINE_STATUS and m.body["status"] == "ONLINE" for m in seen))
        assert (await founder.request(SUBSCRIBE, {"machine_id": creds["machine_id"], "interval_ms": 500})).type == OK
        snap_msg = await wait_for(lambda: next((m for m in seen if m.type == SNAPSHOT), None))
        snap = Snapshot.from_dict(snap_msg.body)
        assert key_of(os.getpid()) in snap.procs

        # A new process tree shows up in a DELTA, then the monitor closes the whole tree.
        root = subprocess.Popen([PY, "-c", TREE])
        wait_children(root.pid, 3)
        await wait_for(lambda: any(m.type == DELTA and any(p["key"].startswith("%d:" % root.pid)
                                                              for p in m.body.get("added", [])) for m in seen))
        key = key_of(root.pid)
        result = await founder.request(CONTROL, {"machine_id": creds["machine_id"], "request_id": "e2e",
                                                   "action": "KILL_TREE", "pid": key.pid,
                                                   "create_time": key.create_time})
        assert result.type == CONTROL_RESULT and result.body["affected"] == 4, result.body
        root.wait(timeout=5)
        actions = [e for e in agent.history.recent() if e["kind"] == "action"]
        assert actions[0]["monitor"] == "noa" and actions[0]["action"] == "KILL_TREE"
        assert any(e["kind"] == "view" for e in agent.history.recent())
    finally:
        agent_done.set()
        if agent_task is not None:
            await asyncio.wait_for(agent_task, 10)
        for link in (founder, worker):
            await link.close()
        server.stop()
