import socket
import struct
import threading

import pytest

from operan.shared.errors import BadMessage, OutOfSync, SendTimeout
from operan.shared.procs import ConnInfo, Delta, ProcessKey, ProcInfo, Snapshot
from operan.shared.protocol import MAX_FRAME, FramedConnection, Message


# ---- Message ---------------------------------------------------------------------------------


def test_a_message_survives_a_round_trip_through_a_frame():
    msg = Message.make("CONTROL", {"request_id": "r1", "action": "KILL", "pid": 42, "create_time": 1.5})
    frame = msg.to_frame()
    (length,) = struct.unpack(">I", frame[:4])
    back = Message.parse(frame[4:4 + length])
    assert back.type == "CONTROL" and back.id == msg.id and back.body["pid"] == 42


def test_a_reply_points_at_the_request():
    req = Message.make("PING")
    assert req.reply("PONG").re == req.id


@pytest.mark.parametrize("payload", [
    b"not json",
    b'{"v":1,"id":"a","type":"NOPE","ts":1,"re":null,"body":{}}',                       # unknown type
    b'{"v":1,"id":"a","type":"LOGIN","ts":1,"re":null,"body":{"identifier":1}}',          # wrong field type
    b'{"v":1,"id":"a","type":"LOGIN","ts":1,"re":null,"body":{"admin":true}}',            # unknown field
    b'{"v":1,"id":"a","type":"PING","ts":1,"re":null,"body":{},"extra":1}',               # extra envelope key
    b'{"v":1,"id":"a","type":"VERIFY_EMAIL","ts":1,"re":null,"body":{"identifier":"x","code":"12ab56"}}',
])
def test_malformed_messages_are_rejected(payload):
    with pytest.raises(BadMessage):
        Message.parse(payload)


def test_an_sql_injection_string_is_only_text_to_the_protocol():
    msg = Message.parse(Message.make("LOGIN", {"identifier": "' OR '1'='1", "password": "x"}).to_frame()[4:])
    assert msg.body["identifier"] == "' OR '1'='1"


# ---- FramedConnection --------------------------------------------------------------------------


def test_framed_connection_sends_and_receives_whole_frames():
    a, b = socket.socketpair()
    ca, cb = FramedConnection(a), FramedConnection(b)
    ca.send(Message.make("PING"))
    assert cb.recv(timeout=2).type == "PING"
    ca.close()
    assert cb.recv(timeout=2) is None      # the other side disconnected
    cb.close()


def test_an_oversized_length_closes_the_connection_before_reading():
    a, b = socket.socketpair()
    cb = FramedConnection(b)
    a.sendall(struct.pack(">I", MAX_FRAME + 1))
    with pytest.raises(BadMessage):
        cb.recv(timeout=2)
    assert cb.closed
    a.close()


def test_a_reader_that_never_reads_makes_send_time_out():
    a, b = socket.socketpair()
    ca = FramedConnection(a, send_timeout=0.3)
    big = Message.make("SNAPSHOT", {"seq": 1, "processes": [], "pad": "x" * 2_000_000})
    with pytest.raises(SendTimeout):
        for _ in range(10):
            ca.send(big)
    ca.close(); b.close()


def test_two_threads_never_mix_their_frames():
    a, b = socket.socketpair()
    ca, cb = FramedConnection(a), FramedConnection(b)
    got = []
    reader = threading.Thread(target=lambda: got.extend(cb.recv(timeout=5) for _ in range(40)))
    reader.start()
    writers = [threading.Thread(target=lambda n=n: [ca.send(Message.make("DELTA", {"n": n, "pad": "y" * 50_000}))
                                                    for _ in range(20)]) for n in range(2)]
    for w in writers:
        w.start()
    for w in writers:
        w.join()
    reader.join()
    assert len(got) == 40 and all(m.type == "DELTA" for m in got)
    ca.close(); cb.close()


# ---- ProcessKey, Snapshot, Delta -----------------------------------------------------------------


def k(pid, created=100.0):
    return ProcessKey(pid, created)


def p(pid, created=100.0, **kw):
    return ProcInfo(key=k(pid, created), ppid=kw.pop("ppid", 1), name=kw.pop("name", "proc%d" % pid), **kw)


def test_process_key_round_trip_and_bad_input():
    assert ProcessKey.from_wire(k(42, 1234.5).to_wire()) == k(42, 1234.5)
    with pytest.raises(BadMessage):
        ProcessKey.from_wire("abc")


def test_a_recycled_pid_is_a_different_process():
    old = Snapshot(1, {k(500, 10.0): p(500, 10.0, name="bash")})
    new = Snapshot(2, {k(500, 99.0): p(500, 99.0, name="evil")})
    d = old.diff(new)
    assert d.removed == [k(500, 10.0)] and [x.key for x in d.added] == [k(500, 99.0)]


def test_small_cpu_and_memory_changes_are_not_sent():
    a = p(7, cpu_percent=10.0, memory_rss=1_000_000)
    assert a.changed_fields(p(7, cpu_percent=10.3, memory_rss=1_005_000)) == {}
    assert a.changed_fields(p(7, cpu_percent=12.0, memory_rss=1_000_000)) == {"cpu_percent": 10.0}


def test_diff_then_apply_gives_the_newer_snapshot():
    c1 = ConnInfo(k(1), "127.0.0.1:5000", "", "LISTEN")
    c2 = ConnInfo(k(2), "127.0.0.1:6000", "127.0.0.1:5000", "ESTABLISHED")
    old = Snapshot(1, {k(1): p(1), k(2): p(2, status="sleeping")}, [c1])
    new = Snapshot(2, {k(1): p(1), k(2): p(2, status="stopped"), k(3): p(3, ppid=2)}, [c1, c2])
    d = old.diff(new)
    assert not d.is_empty() and d.changed == {k(2): {"status": "stopped"}} and d.conns_added == [c2]
    again = Delta.from_dict(d.to_dict()).apply_to(Snapshot.from_dict(old.to_dict()))
    assert again.procs == new.procs and set(again.conns) == set(new.conns)


def test_an_identical_sample_is_an_empty_delta():
    s = Snapshot(1, {k(1): p(1)})
    assert Snapshot(1, dict(s.procs)).diff(Snapshot(2, dict(s.procs))).is_empty()


def test_a_delta_that_skips_a_sample_is_out_of_sync():
    with pytest.raises(OutOfSync):
        Delta(seq=5, base_seq=4).apply_to(Snapshot(3))
