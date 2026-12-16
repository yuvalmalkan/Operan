"""The server through its real TLS socket, with a small synchronous test client."""
import socket
import ssl
import time

import pytest

from operan.server import auth
from operan.server.certs import CertificateManager
from operan.server.mailer import Mailer
from operan.server.server import OperanServer
from operan.shared.protocol import (AGENT_AUTH, CONTROL, CONTROL_RESULT, CREATE_JOIN_CODE, CREATE_ORG, ENROLL,
                                    ENROLL_OK, ERROR, HELLO, JOIN, JOIN_CONFIRM, JOIN_INFO, LOGIN, LOGIN_OK,
                                    MACHINE_LIST, MACHINE_STATUS, MEMBERS, OK, PING, REGISTER, REMOVE_MEMBER,
                                    REVOKE_JOIN_CODE, SET_ROLE, SHARING_UPDATE, SNAPSHOT, STREAM_START, STREAM_STOP,
                                    SUBSCRIBE, UNSUBSCRIBE, VERIFY_EMAIL, VIEWER_NOTICE, FramedConnection, Message)

STRONG = "correct horse 42 battery"
DAN_PC = {"hostname": "dan-pc", "os": {"family": "macOS", "version": "15.1", "arch": "arm64"}}


class Client:
    def __init__(self, port, tls=ssl.TLSVersion.TLSv1_3):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE   # tests pin nothing; ServerLink does
        ctx.minimum_version = ctx.maximum_version = tls
        self.conn = FramedConnection(ctx.wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=5)))
        self.pushed = []

    def call(self, type_, body=None):
        req = Message.make(type_, body or {})
        self.conn.send(req)
        while True:
            msg = self.conn.recv(timeout=5)
            assert msg is not None, "server closed the connection"
            if msg.re == req.id:
                return msg
            self.pushed.append(msg)

    def refused(self, msg):
        """Send a message the server cannot parse; it answers with an ERROR that has no ``re``."""
        self.conn.send(msg)
        return self.wait_for(ERROR).body["code"]

    def wait_for(self, type_, timeout=5):
        for m in self.pushed:
            if m.type == type_:
                self.pushed.remove(m)
                return m
        end = time.time() + timeout
        while time.time() < end:
            msg = self.conn.recv(timeout=end - time.time())
            if msg is not None and msg.type == type_:
                return msg
            if msg is not None:
                self.pushed.append(msg)
        raise AssertionError("no %s" % type_)

    def close(self):
        self.conn.close()


@pytest.fixture
def server(tmp_path):
    srv = OperanServer(str(tmp_path), host="127.0.0.1", port=0, mailer=Mailer(dev_mode=True),
                       public_host="127.0.0.1", hello_timeout=2.0)
    srv.start(background=True)
    srv.controls.timeout = 1.0
    yield srv
    srv.stop()


def signup(server, name, verify=True):
    c = Client(server.port)
    assert c.call(REGISTER, {"username": name, "email": "%s@example.com" % name, "password": STRONG}).type == OK
    if verify:
        code = server.mailer.outbox[-1][1]
        assert c.call(VERIFY_EMAIL, {"identifier": name, "code": code}).type == OK
    return c


def login(server, name):
    c = Client(server.port)
    ok = c.call(LOGIN, {"identifier": name, "password": STRONG})
    assert ok.type == LOGIN_OK, ok.body
    return c


def founder_and_org(server):
    signup(server, "noa").close()
    f = login(server, "noa")
    assert f.call(CREATE_ORG, {"org_name": "Acme"}).body["is_founder"]
    return f


def enroll_agent(server, monitor, owner="dan"):
    code = monitor.call(CREATE_JOIN_CODE, {"expires_in_days": 7}).body["code"]
    signup(server, owner).close()
    worker = login(server, owner)
    assert worker.call(JOIN, {"code": code}).body["org_name"] == "Acme"
    assert worker.call(JOIN_CONFIRM, {"code": code}).body["consented"] is True
    creds = worker.call(ENROLL, DAN_PC).body
    agent = Client(server.port)
    assert agent.call(AGENT_AUTH, creds).type == OK
    return worker, agent, creds


# ---- the server's modules ---------------------------------------------------------------------


def test_certificates_and_mail_have_their_own_modules():
    assert CertificateManager.__module__ == "operan.server.certs" and Mailer.__module__ == "operan.server.mailer"
    assert not hasattr(auth, "CertificateManager") and auth.Mailer is Mailer      # AuthService only uses it


def test_the_certificate_manager_keeps_one_private_key(tmp_path):
    certs = CertificateManager(str(tmp_path / "keys"))
    certs.ensure()
    assert oct(certs.key_path.stat().st_mode & 0o777) == "0o600"
    fp = certs.fingerprint()
    certs.ensure()                                   # a second start keeps the same key and certificate
    assert certs.fingerprint() == fp and len(fp) == 64
    assert certs.build_ssl_context().minimum_version == ssl.TLSVersion.TLSv1_3


def test_the_mailer_without_settings_keeps_the_code_in_dev_mode(monkeypatch):
    monkeypatch.delenv("OPERAN_GMAIL", raising=False)
    monkeypatch.delenv("OPERAN_GMAIL_APP_PASSWORD", raising=False)
    mailer = Mailer.from_env()
    assert mailer.dev_mode and mailer.send_code("dan@example.com", "123456")
    assert mailer.outbox == [("dan@example.com", "123456")]


def test_the_server_speaks_six_letter_codes_and_refuses_anything_else(server):
    c = Client(server.port)
    hello = {"protocol_version": 1, "platform": "test"}
    assert c.refused(Message.make("HELLO", hello)) == "BAD_MESSAGE"          # the old 5-letter name
    assert c.refused(Message.make("helloc", hello)) == "BAD_MESSAGE"
    assert c.refused(Message.make("ABCDEF", {})) == "BAD_MESSAGE"            # the right shape, but unknown
    ack = c.call(HELLO, hello)
    assert ack.type == "HELACK" and ack.body["heartbeat_sec"] == 10      # the connection still works
    assert c.call(PING).type == "PONGRS"


# ---- tests 2, 5, 6, 21: accounts --------------------------------------------------------------


def test_registration_rejects_a_weak_password(server):
    c = Client(server.port)
    r = c.call(REGISTER, {"username": "weak", "email": "weak@example.com", "password": "short1"})
    assert r.type == ERROR and r.body["code"] == "WEAK_PASSWORD"


def test_email_verification_takes_only_the_right_code(server):
    c = signup(server, "ron", verify=False)
    assert c.call(VERIFY_EMAIL, {"identifier": "ron", "code": "000000"}).body["code"] == "INVALID_CODE"
    assert c.call(LOGIN, {"identifier": "ron", "password": STRONG}).body["code"] == "EMAIL_NOT_VERIFIED"
    code = server.mailer.outbox[-1][1]
    assert c.call(VERIFY_EMAIL, {"identifier": "ron", "code": code}).type == OK
    assert login(server, "ron")


def test_three_failed_logins_delay_the_fourth(server):
    signup(server, "eve").close()
    c = Client(server.port)
    for _ in range(3):
        assert c.call(LOGIN, {"identifier": "eve", "password": "wrong password 1"}).body["code"] == "AUTH_FAILED"
    r = c.call(LOGIN, {"identifier": "eve", "password": STRONG})
    assert r.body["code"] == "LOGIN_DELAYED" and 0 < r.body["retry_after_s"] <= 60


def test_sql_injection_fails_like_a_wrong_password(server):
    signup(server, "amy").close()
    r = Client(server.port).call(LOGIN, {"identifier": "' OR '1'='1", "password": "' OR '1'='1"})
    assert r.body["code"] == "AUTH_FAILED"


def test_an_unknown_user_and_a_wrong_password_get_the_same_answer(server):
    signup(server, "ben").close()
    a = Client(server.port).call(LOGIN, {"identifier": "nobody", "password": STRONG}).body
    b = Client(server.port).call(LOGIN, {"identifier": "ben", "password": "wrong password 9"}).body
    assert a == b


# ---- tests 1, 7, 8: organization and permissions ------------------------------------------------------


def test_the_organization_opens_once(server):
    founder_and_org(server)
    signup(server, "kim").close()
    r = login(server, "kim").call(CREATE_ORG, {"org_name": "Other"})
    assert r.body["code"] == "ORG_EXISTS"


def test_a_monitored_user_cannot_watch_or_promote(server):
    f = founder_and_org(server)
    worker, agent, creds = enroll_agent(server, f)
    assert worker.call(SUBSCRIBE, {"machine_id": creds["machine_id"]}).body["code"] == "FORBIDDEN"
    assert worker.call(SET_ROLE, {"user_id": "x", "is_monitor": True}).body["code"] == "FORBIDDEN"


def test_only_the_founder_promotes_and_a_monitor_cannot(server):
    f = founder_and_org(server)
    signup(server, "mia").close()
    mia_id = [m for m in f.call(MEMBERS).body["members"] if m["username"] == "mia"][0]["user_id"]
    assert f.call(SET_ROLE, {"user_id": mia_id, "is_monitor": True}).type == OK
    mia = login(server, "mia")
    assert mia.call(SET_ROLE, {"user_id": mia_id, "is_monitor": False}).body["code"] == "FORBIDDEN"
    assert mia.call(MACHINE_LIST).type == MACHINE_LIST     # now a monitor


# ---- tests 3, 4, 23: join codes and machine tokens ------------------------------------------------


def test_a_revoked_join_code_is_refused(server):
    f = founder_and_org(server)
    out = f.call(CREATE_JOIN_CODE, {"expires_in_days": 1}).body
    assert f.call(REVOKE_JOIN_CODE, {"code_id": out["code_id"]}).type == OK
    assert Client(server.port).call(JOIN, {"code": out["code"]}).body["code"] == "INVALID_CODE"


def test_a_join_code_carries_the_server_address_and_fingerprint(server):
    code = founder_and_org(server).call(CREATE_JOIN_CODE, {"expires_in_days": 7}).body["code"]
    address, fingerprint, secret = code.split("/")
    assert address == "127.0.0.1:%d" % server.port and fingerprint == server.fingerprint and len(secret) >= 20


def test_the_new_computer_appears_to_monitors(server):
    f = founder_and_org(server)
    worker, agent, creds = enroll_agent(server, f)      # keep the agent's socket open
    assert f.wait_for(MACHINE_STATUS).body["status"] == "ONLINE"
    (m,) = f.call(MACHINE_LIST).body["machines"]
    assert m["hostname"] == "dan-pc" and m["user"] == "dan" and m["status"] == "ONLINE"


def member_id(founder, name):
    return [m for m in founder.call(MEMBERS).body["members"] if m["username"] == name][0]["user_id"]


def rows_of(server, user_id):
    """How many rows of each table point at the account."""
    return {table: server.db.query("SELECT COUNT(*) AS n FROM %s WHERE %s = ?" % (table, column), (user_id,))[0]["n"]
            for table, column in (("users", "id"), ("machines", "owner_id"), ("sessions", "user_id"),
                                  ("email_codes", "user_id"), ("join_codes", "created_by"))}


NOTHING_LEFT = {"users": 0, "machines": 0, "sessions": 0, "email_codes": 0, "join_codes": 0}


def closed_by_server(client, timeout=3):
    end = time.time() + timeout
    while time.time() < end:
        if client.conn.recv(timeout=end - time.time()) is None:
            return True
    return False


def test_removing_a_member_deletes_the_account_and_everything_tied_to_it(server):
    f = founder_and_org(server)
    worker, agent, creds = enroll_agent(server, f)
    session = Client(server.port).call(LOGIN, {"identifier": "dan", "password": STRONG}).body["session_token"]
    dan_id = member_id(f, "dan")
    before = rows_of(server, dan_id)
    assert before["users"] == before["machines"] == 1 and before["sessions"] == 2 and before["email_codes"] == 1
    assert server.db.query("PRAGMA foreign_keys")[0][0] == 1
    assert "removed_at" not in {r["name"] for r in server.db.query("PRAGMA table_info(users)")}

    r = f.call(REMOVE_MEMBER, {"user_id": dan_id})
    assert r.type == OK and r.body["machines_removed"] == 1
    assert rows_of(server, dan_id) == NOTHING_LEFT                    # the row is really gone, and nothing dangles
    assert closed_by_server(worker) and closed_by_server(agent)        # the app and the computer are disconnected
    assert "dan" not in [m["username"] for m in f.call(MEMBERS).body["members"]]
    assert f.call(MACHINE_LIST).body["machines"] == []

    # The computer's token and the old session stop working, and logging in looks like a wrong password.
    assert Client(server.port).call(AGENT_AUTH, creds).body["code"] == "AUTH_FAILED"
    assert Client(server.port).call(LOGIN, {"resume_token": session}).body["code"] == "AUTH_FAILED"
    removed = Client(server.port).call(LOGIN, {"identifier": "dan", "password": STRONG}).body
    wrong = Client(server.port).call(LOGIN, {"identifier": "noa", "password": "wrong password 9"}).body
    assert removed == wrong == {"code": "AUTH_FAILED", "message": "wrong username or password"}


def test_the_founder_is_never_removed_and_a_removed_monitors_join_codes_stop_working(server):
    f = founder_and_org(server)
    assert f.call(REMOVE_MEMBER, {"user_id": member_id(f, "noa")}).body["code"] == "NOT_FOUND"
    assert f.call(REMOVE_MEMBER, {"user_id": "no-such-user"}).body["code"] == "NOT_FOUND"
    assert login(server, "noa")                                       # the founder's account is untouched
    signup(server, "mia").close()
    mia_id = member_id(f, "mia")
    assert f.call(SET_ROLE, {"user_id": mia_id, "is_monitor": True}).type == OK
    mia = login(server, "mia")
    code = mia.call(CREATE_JOIN_CODE, {"expires_in_days": 7}).body["code"]
    assert f.call(REMOVE_MEMBER, {"user_id": mia_id}).body["machines_removed"] == 0
    assert rows_of(server, mia_id) == NOTHING_LEFT and closed_by_server(mia)
    assert Client(server.port).call(JOIN, {"code": code}).body["code"] == "INVALID_CODE"


def test_enroll_takes_only_the_hostname_and_the_os_and_stores_them(server):
    f = founder_and_org(server)
    worker, agent, creds = enroll_agent(server, f)
    row = server.db.query("SELECT * FROM machines WHERE id = ?", (creds["machine_id"],))[0]
    assert (row["hostname"], row["os_family"], row["os_version"], row["arch"]) == ("dan-pc", "macOS", "15.1", "arm64")
    assert set(creds) == {"machine_id", "machine_token"}
    (m,) = f.call(MACHINE_LIST).body["machines"]
    assert m["os"] == "macOS 15.1"
    # The old fields are refused: the join code no longer travels in ENROLL, and the OS is one object.
    old = {"code": "x", "hostname": "dan-pc", "os_family": "macOS", "os_version": "15", "arch": "arm64"}
    for body in (old, {**DAN_PC, "code": "x"}, {"hostname": "dan-pc", "os": {"family": "macOS"}}):
        assert worker.refused(Message.make(ENROLL, body)) == "BAD_MESSAGE"
    assert server.db.query("SELECT COUNT(*) FROM machines")[0][0] == 1


def test_enroll_is_authorized_by_the_logged_in_session(server):
    guest = Client(server.port)
    assert guest.call(ENROLL, DAN_PC).body["code"] == "FORBIDDEN"            # no session
    signup(server, "early").close()
    early = login(server, "early")
    assert early.call(ENROLL, DAN_PC).body["code"] == "FORBIDDEN"            # no organization to belong to yet
    f = founder_and_org(server)
    out = early.call(ENROLL, DAN_PC)                                        # a member now, without any code
    assert out.type == ENROLL_OK and Client(server.port).call(AGENT_AUTH, out.body).type == OK
    assert f.call(MEMBERS).body["members"][0]["machines"] == ["dan-pc"]


def test_confirming_the_join_counts_a_use_of_the_code(server):
    f = founder_and_org(server)
    out = f.call(CREATE_JOIN_CODE, {"expires_in_days": 7}).body
    c = Client(server.port)
    assert c.call(JOIN, {"code": out["code"]}).type == JOIN_INFO
    uses = lambda: server.db.query("SELECT uses FROM join_codes WHERE id = ?", (out["code_id"],))[0]["uses"]
    assert uses() == 0
    assert c.call(JOIN_CONFIRM, {"code": out["code"]}).type == OK and uses() == 1


# ---- tests 9, 13, 17: streaming ----------------------------------------------------------------------


def test_watching_starts_the_stream_and_the_server_forwards_it(server):
    f = founder_and_org(server)
    worker, agent, creds = enroll_agent(server, f)
    assert f.call(SUBSCRIBE, {"machine_id": creds["machine_id"], "interval_ms": 2000}).type == OK
    assert agent.wait_for(STREAM_START).body["interval_ms"] == 2000
    assert agent.wait_for(VIEWER_NOTICE).body["viewer_name"] == "noa"
    agent.conn.send(Message.make(SNAPSHOT, {"seq": 1, "processes": [], "connections": []}))
    assert f.wait_for(SNAPSHOT).body["seq"] == 1
    assert f.call(UNSUBSCRIBE, {"machine_id": creds["machine_id"]}).type == OK
    assert agent.wait_for(STREAM_STOP)


def test_pausing_sharing_stops_the_stream_and_refuses_new_viewers(server):
    f = founder_and_org(server)
    worker, agent, creds = enroll_agent(server, f)
    f.call(SUBSCRIBE, {"machine_id": creds["machine_id"]})
    agent.conn.send(Message.make(SHARING_UPDATE, {"state": "PAUSED"}))
    assert agent.wait_for(STREAM_STOP)
    assert f.wait_for(MACHINE_STATUS).body["status"] in ("PAUSED", "ONLINE")
    r = f.call(SUBSCRIBE, {"machine_id": creds["machine_id"]})
    assert r.body["code"] == "SHARING_PAUSED"


# ---- control routing -------------------------------------------------------------------------------


def test_a_control_command_reaches_the_agent_and_the_result_returns(server):
    f = founder_and_org(server)
    worker, agent, creds = enroll_agent(server, f)
    req = Message.make(CONTROL, {"machine_id": creds["machine_id"], "request_id": "r1", "action": "SUSPEND",
                                   "pid": 123, "create_time": 1.0})
    f.conn.send(req)
    got = agent.wait_for(CONTROL)
    assert got.body["monitor_name"] == "noa" and "machine_id" not in got.body
    agent.conn.send(Message.make(CONTROL_RESULT, {"request_id": "r1", "status": "OK", "affected": 1}))
    res = f.wait_for(CONTROL_RESULT)
    assert res.re == req.id and res.body["status"] == "OK"


def test_an_unknown_action_is_refused_and_a_silent_agent_times_out(server):
    f = founder_and_org(server)
    worker, agent, creds = enroll_agent(server, f)
    bad = f.call(CONTROL, {"machine_id": creds["machine_id"], "request_id": "r2", "action": "FORMAT_DISK",
                             "pid": 1, "create_time": 1.0})
    assert bad.body["code"] == "BAD_MESSAGE"
    late = f.call(CONTROL, {"machine_id": creds["machine_id"], "request_id": "r3", "action": "KILL",
                              "pid": 1, "create_time": 1.0})
    assert late.body["code"] == "TIMEOUT"


# ---- transport ----------------------------------------------------------------------------------------


def test_a_tls_1_2_client_is_refused(server):
    with pytest.raises((ssl.SSLError, OSError)):
        Client(server.port, tls=ssl.TLSVersion.TLSv1_2).call(PING)


def test_a_connection_that_never_identifies_is_closed(server):
    c = Client(server.port)
    c.call(HELLO, {"protocol_version": 1, "platform": "test"})
    time.sleep(2.3)
    assert c.conn.recv(timeout=2) is None
