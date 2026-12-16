"""The Operan server: accepts TLS connections and runs one ClientHandler thread per client.

Run it with ``python -m operan.server.server --data ./server-data``.
"""
from __future__ import annotations

import argparse
import logging
import socket
import ssl
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Optional

from ..shared.errors import (AUTH_FAILED, BAD_MESSAGE, FORBIDDEN, INVALID_CODE, NOT_FOUND, UNSUPPORTED_VERSION,
                             BadMessage, OperanError)
from ..shared.protocol import (AGENT_AUTH, CONTROL, CONTROL_RESULT, CREATE_JOIN_CODE, CREATE_ORG, DELTA, DETAILS,
                               DETAILS_REQ, ENROLL, ENROLL_OK, ERROR, HELLO, HELLO_ACK, JOIN, JOIN_CONFIRM, JOIN_INFO,
                               LOGIN, LOGIN_OK, LOGOUT, MACHINE_LIST, MACHINE_STATUS, MEMBERS, OK, PING, PONG,
                               PROTOCOL_VERSION, REGISTER, REMOVE_MEMBER, RESEND_CODE, RESYNC, REVOKE_JOIN_CODE,
                               SET_ROLE, SHARING_UPDATE, SNAPSHOT, STREAM_STOP, SUBSCRIBE, UNSUBSCRIBE, VERIFY_EMAIL,
                               FramedConnection, Message)
from .auth import AuthService
from .certs import CertificateManager
from .db import Database, MachineStore, OrgStore, SessionStore, UserStore
from .mailer import Mailer
from .routing import ConnectionRegistry, ControlRouter, SubscriptionManager

log = logging.getLogger("operan.server")

GUEST, MONITORED, MONITOR, FOUNDER, AGENT = "GUEST", "MONITORED", "MONITOR", "FOUNDER", "AGENT"
LOGGED_IN = {MONITORED, MONITOR, FOUNDER}
WATCHERS = {MONITOR, FOUNDER}
HEARTBEAT_S = 10
CONSENT_TEXT = ("Operan will let the organization's IT team see the processes and network connections on this "
                "computer while the app is open, and pause, resume or close them. You will see when someone "
                "watches and every action taken. You can pause sharing at any time.")

# Which roles may send each message type. Anything else gets ERROR FORBIDDEN.
PERMISSIONS: Dict[str, set] = {
    HELLO: {GUEST, MONITORED, MONITOR, FOUNDER, AGENT}, PING: {GUEST, MONITORED, MONITOR, FOUNDER, AGENT},
    REGISTER: {GUEST}, VERIFY_EMAIL: {GUEST}, RESEND_CODE: {GUEST}, LOGIN: {GUEST},
    JOIN: {GUEST, MONITORED, MONITOR, FOUNDER}, JOIN_CONFIRM: {GUEST, MONITORED, MONITOR, FOUNDER},
    AGENT_AUTH: {GUEST}, LOGOUT: LOGGED_IN, CREATE_ORG: LOGGED_IN, ENROLL: LOGGED_IN,
    CREATE_JOIN_CODE: WATCHERS, REVOKE_JOIN_CODE: WATCHERS,
    MEMBERS: {FOUNDER}, SET_ROLE: {FOUNDER}, REMOVE_MEMBER: {FOUNDER},
    MACHINE_LIST: WATCHERS, SUBSCRIBE: WATCHERS, UNSUBSCRIBE: WATCHERS, CONTROL: WATCHERS,
    DETAILS_REQ: WATCHERS, RESYNC: WATCHERS,
    SHARING_UPDATE: {AGENT}, SNAPSHOT: {AGENT}, DELTA: {AGENT}, DETAILS: {AGENT}, CONTROL_RESULT: {AGENT},
}


class ClientHandler:
    """One client from connect to disconnect, in its own thread."""

    def __init__(self, conn: FramedConnection, server: "OperanServer", hello_timeout: float = 30.0):
        self.conn = conn
        self.server = server
        self.user = None                    # the account row after login
        self.machine_id: Optional[str] = None
        self.role = GUEST
        self.hello_deadline = time.monotonic() + hello_timeout
        self.session_token: Optional[str] = None
        self._handlers: Dict[str, Callable[[Message], None]] = {
            HELLO: self.handle_hello, PING: self.handle_ping, REGISTER: self.handle_register,
            VERIFY_EMAIL: self.handle_verify_email, RESEND_CODE: self.handle_resend_code,
            LOGIN: self.handle_login, LOGOUT: self.handle_logout, CREATE_ORG: self.handle_create_org,
            JOIN: self.handle_join, JOIN_CONFIRM: self.handle_join, ENROLL: self.handle_enroll,
            AGENT_AUTH: self.handle_agent_auth, CREATE_JOIN_CODE: self.handle_join_code,
            REVOKE_JOIN_CODE: self.handle_join_code, MEMBERS: self.handle_members,
            SET_ROLE: self.handle_set_role, REMOVE_MEMBER: self.handle_remove_member,
            MACHINE_LIST: self.handle_machine_list, SUBSCRIBE: self.handle_subscribe,
            UNSUBSCRIBE: self.handle_subscribe, CONTROL: self.handle_control, DETAILS_REQ: self.handle_control,
            RESYNC: self.handle_resync, SHARING_UPDATE: self.handle_sharing,
            SNAPSHOT: self.handle_stream, DELTA: self.handle_stream, DETAILS: self.handle_result,
            CONTROL_RESULT: self.handle_result,
        }

    @property
    def username(self) -> str:
        return self.user["username"] if self.user is not None else ""

    # ---- main loop ----------------------------------------------------------------------------

    def run(self) -> None:
        try:
            while True:
                timeout = None
                if self.role == GUEST:
                    timeout = self.hello_deadline - time.monotonic()
                    if timeout <= 0:
                        break                       # did not identify in time
                try:
                    msg = self.conn.recv(timeout=timeout)
                except socket.timeout:
                    if self.role == GUEST:
                        break
                    continue
                except BadMessage as e:
                    self.try_send(Message.make(ERROR, e.to_body()))
                    if self.conn.closed:
                        break
                    continue
                if msg is None:
                    break
                self.server.registry.seen(self)
                self.dispatch(msg)
        except OSError:
            pass
        finally:
            self.cleanup()

    def dispatch(self, msg: Message) -> None:
        if self.role not in PERMISSIONS.get(msg.type, set()):
            self.try_send(msg.reply(ERROR, {"code": FORBIDDEN, "message": "not allowed for %s" % self.role}))
            return
        handler = self._handlers.get(msg.type)
        try:
            if handler is None:
                raise OperanError(BAD_MESSAGE, "the server does not take %s" % msg.type)
            handler(msg)
        except OperanError as e:
            self.try_send(msg.reply(ERROR, e.to_body()))
        except Exception:        # a bug must not kill the connection silently
            log.exception("handler for %s failed", msg.type)
            self.try_send(msg.reply(ERROR, {"code": BAD_MESSAGE, "message": "internal error"}))

    def try_send(self, msg: Message) -> bool:
        try:
            self.conn.send(msg)
            return True
        except Exception:
            self.close()
            return False

    def close(self) -> None:
        self.conn.close()

    def cleanup(self) -> None:
        srv = self.server
        srv.registry.remove(self)
        srv.subscriptions.unsubscribe_everywhere(self)
        if self.role == AGENT and self.machine_id and srv.registry.get_agent(self.machine_id) is None:
            srv.subscriptions.drop_machine(self.machine_id, "OFFLINE")
            srv.registry.broadcast_to_monitors(Message.make(MACHINE_STATUS, {"machine_id": self.machine_id,
                                                                              "status": "OFFLINE"}))
        self.conn.close()

    # ---- handlers -----------------------------------------------------------------------------

    def handle_hello(self, msg: Message) -> None:
        if msg.body["protocol_version"] != PROTOCOL_VERSION:
            raise OperanError(UNSUPPORTED_VERSION, "server speaks version %d" % PROTOCOL_VERSION)
        org = self.server.orgs.get_org()
        self.try_send(msg.reply(HELLO_ACK, {"protocol_version": PROTOCOL_VERSION, "heartbeat_sec": HEARTBEAT_S,
                                            "org_name": org["name"] if org else None}))

    def handle_ping(self, msg: Message) -> None:
        if self.machine_id:
            self.server.machines.touch(self.machine_id)
        self.try_send(msg.reply(PONG, {}))

    def handle_register(self, msg: Message) -> None:
        b = msg.body
        self.server.auth.register(b["username"], b["email"], b["password"])
        self.try_send(msg.reply(OK, {"message": "a verification code was sent to your email"}))

    def _guest_user(self, identifier: str):
        user = self.server.users.find_by_identifier(identifier)
        if user is None:
            raise OperanError(INVALID_CODE, "wrong or expired code")
        return user

    def handle_verify_email(self, msg: Message) -> None:
        user = self._guest_user(msg.body["identifier"])
        if not self.server.auth.verify_email(user["id"], msg.body["code"]):
            raise OperanError(INVALID_CODE, "wrong or expired code")
        self.try_send(msg.reply(OK, {"verified": True}))

    def handle_resend_code(self, msg: Message) -> None:
        user = self.server.users.find_by_identifier(msg.body["identifier"])
        if user is not None and not user["email_verified"]:
            self.server.auth.send_code(user["id"])
        self.try_send(msg.reply(OK, {}))        # the same answer whether or not the account exists

    def _set_user(self, user) -> None:
        self.user = user
        self.role = FOUNDER if user["is_founder"] else MONITOR if user["is_monitor"] else MONITORED
        self.server.registry.add_user(user["id"], self)
        if self.role in WATCHERS:
            self.server.registry.add_monitor(user["id"], self)

    def handle_login(self, msg: Message) -> None:
        b = msg.body
        if b.get("resume_token"):
            uid = self.server.sessions.resume(b["resume_token"])
            user = self.server.users.get(uid) if uid else None
            if user is None:
                raise OperanError(AUTH_FAILED, "session expired")
            token = b["resume_token"]
        else:
            if not b.get("identifier") or not b.get("password"):
                raise OperanError(AUTH_FAILED, "wrong username or password")
            user, token = self.server.auth.login(b["identifier"], b["password"],
                                                 self.conn.peer[0] if self.conn.peer else "")
        self.session_token = token
        self._set_user(user)
        self.try_send(msg.reply(LOGIN_OK, {"user_id": user["id"], "username": user["username"],
                                           "is_founder": bool(user["is_founder"]),
                                           "is_monitor": bool(user["is_monitor"]), "session_token": token}))

    def handle_logout(self, msg: Message) -> None:
        if self.session_token:
            self.server.sessions.revoke(self.session_token)
        self.try_send(msg.reply(OK, {}))
        self.close()

    def handle_create_org(self, msg: Message) -> None:
        self.server.orgs.create_org(msg.body["org_name"], self.server.fingerprint)
        self.server.users.make_founder(self.user["id"])
        self._set_user(self.server.users.get(self.user["id"]))
        self.try_send(msg.reply(OK, {"org_name": msg.body["org_name"], "is_founder": True}))

    def handle_join(self, msg: Message) -> None:
        """JOIN shows the organization and the consent text; JOIN_CONFIRM records the consent."""
        if not self.server.orgs.check_join_code(msg.body["code"]):
            raise OperanError(INVALID_CODE, "the join code is wrong, expired or revoked")
        org = self.server.orgs.get_org()
        if msg.type == JOIN:
            self.try_send(msg.reply(JOIN_INFO, {"org_name": org["name"], "consent": CONSENT_TEXT}))
        else:
            self.server.orgs.use_join_code(msg.body["code"])
            self.try_send(msg.reply(OK, {"consented": True}))

    def handle_enroll(self, msg: Message) -> None:
        """Register the computer of a member who already joined. The logged-in session is the
        authorization: the server has one organization, and every account on it is a member."""
        if self.server.orgs.get_org() is None:
            raise OperanError(FORBIDDEN, "there is no organization to join yet")
        b, os_ = msg.body, msg.body["os"]
        out = self.server.machines.enroll(self.user["id"], b["hostname"], os_["family"], os_["version"], os_["arch"])
        self.try_send(msg.reply(ENROLL_OK, out))

    def handle_agent_auth(self, msg: Message) -> None:
        row = self.server.machines.authenticate(msg.body["machine_id"], msg.body["machine_token"])
        owner = self.server.users.get(row["owner_id"]) if row is not None else None
        if row is None or owner is None:
            raise OperanError(AUTH_FAILED, "unknown or revoked computer")
        self.role, self.machine_id, self.user = AGENT, row["id"], owner
        self.server.registry.add_agent(row["id"], self)
        self.server.machines.touch(row["id"])
        self.try_send(msg.reply(OK, {"machine_id": row["id"], "sharing": row["sharing"]}))
        self.server.registry.broadcast_to_monitors(Message.make(MACHINE_STATUS, {
            "machine_id": row["id"], "status": "ONLINE" if row["sharing"] == "ACTIVE" else "PAUSED"}))

    def handle_join_code(self, msg: Message) -> None:
        if msg.type == CREATE_JOIN_CODE:
            self.try_send(msg.reply(OK, self.server.orgs.create_join_code(self.user["id"],
                                                                          msg.body["expires_in_days"])))
        else:
            if not self.server.orgs.revoke_join_code(msg.body["code_id"]):
                raise OperanError(NOT_FOUND, "no such active code")
            self.try_send(msg.reply(OK, {}))

    def handle_members(self, msg: Message) -> None:
        self.try_send(msg.reply(MEMBERS, {"members": self.server.users.list_members()}))

    def handle_set_role(self, msg: Message) -> None:
        if not self.server.users.set_role(msg.body["user_id"], msg.body["is_monitor"]):
            raise OperanError(NOT_FOUND, "no such member, or the founder")
        self.try_send(msg.reply(OK, {}))

    def handle_remove_member(self, msg: Message) -> None:
        """Delete the member's account and everything tied to it, then close their open connections."""
        uid = msg.body["user_id"]
        machines = self.server.users.remove(uid)
        if machines is None:
            raise OperanError(NOT_FOUND, "no such member, or the founder")
        self.server.registry.disconnect_user(uid, machines)
        self.try_send(msg.reply(OK, {"machines_removed": len(machines)}))

    def handle_machine_list(self, msg: Message) -> None:
        reg = self.server.registry
        machines = [{"machine_id": m["id"], "hostname": m["hostname"], "user": m["username"],
                     "os": "%s %s" % (m["os_family"], m["os_version"]),
                     "status": ("PAUSED" if m["sharing"] != "ACTIVE" else "ONLINE") if reg.get_agent(m["id"])
                     else "OFFLINE", "last_seen_at": m["last_seen_at"]} for m in self.server.machines.list_all()]
        self.try_send(msg.reply(MACHINE_LIST, {"machines": machines}))

    def handle_subscribe(self, msg: Message) -> None:
        subs = self.server.subscriptions
        if msg.type == SUBSCRIBE:
            subs.subscribe(msg.body["machine_id"], self, msg.body["interval_ms"])
        else:
            subs.unsubscribe(msg.body["machine_id"], self)
        self.try_send(msg.reply(OK, {}))

    def handle_control(self, msg: Message) -> None:
        self.server.controls.forward(msg, self)

    def handle_resync(self, msg: Message) -> None:
        agent = self.server.registry.get_agent(msg.body.get("machine_id", ""))
        if agent is None:
            raise OperanError("MACHINE_OFFLINE", "the computer is not connected")
        agent.try_send(Message.make(RESYNC, {}))

    def handle_sharing(self, msg: Message) -> None:
        state = msg.body["state"]
        self.server.machines.set_sharing(self.machine_id, state)
        if state == "PAUSED":
            self.server.subscriptions.drop_machine(self.machine_id, "PAUSED")
            self.try_send(Message.make(STREAM_STOP, {}))
        self.server.registry.broadcast_to_monitors(Message.make(MACHINE_STATUS, {
            "machine_id": self.machine_id, "status": "ONLINE" if state == "ACTIVE" else "PAUSED"}))

    def handle_stream(self, msg: Message) -> None:
        """SNAPSHOT and DELTA go to every viewer as they are: the server does not open them."""
        self.server.subscriptions.fan_out(self.machine_id, msg)

    def handle_result(self, msg: Message) -> None:
        self.server.controls.on_result(msg)


class OperanServer:
    """Entry point of the server: prepares it on first run, accepts connections, holds the shared objects."""

    def __init__(self, data_dir: str, host: str = "0.0.0.0", port: int = 7443, mailer: Optional[Mailer] = None,
                 public_host: Optional[str] = None, hello_timeout: float = 30.0):
        self.host, self.port = host, port
        self.data_dir = Path(data_dir)
        self.mailer = mailer or Mailer.from_env()
        self.public_host = public_host
        self.hello_timeout = hello_timeout
        self.running = False
        self._listener: Optional[socket.socket] = None
        self.ssl_context: Optional[ssl.SSLContext] = None

    def start(self, background: bool = False) -> None:
        """On first run creates the database, the key and the certificate; then listens and hands
        every new connection to ``accept_client``."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        certs = CertificateManager(str(self.data_dir / "keys"))
        certs.ensure()
        self.fingerprint = certs.fingerprint()
        self.ssl_context = certs.build_ssl_context()
        self.db = Database(str(self.data_dir / "operan.db"))
        self.db.init_schema()
        self.users, self.sessions = UserStore(self.db), SessionStore(self.db)
        self.machines = MachineStore(self.db)
        self.auth = AuthService(self.users, self.sessions, self.mailer)
        self.registry = ConnectionRegistry()
        sharing_of = lambda mid: (self.machines.get(mid) or {"sharing": "PAUSED"})["sharing"]
        self.subscriptions = SubscriptionManager(self.registry, sharing_of)
        self.controls = ControlRouter(self.registry, sharing_of)
        self._listener = socket.create_server((self.host, self.port), reuse_port=False)
        self.port = self._listener.getsockname()[1]
        self.orgs = OrgStore(self.db, "%s:%d" % (self.public_host or socket.gethostname(), self.port))
        self.running = True
        log.info("Operan server listening on %s:%d (certificate %s)", self.host, self.port, self.fingerprint)
        print("Operan server: connect the app to %s:%d" % (self.public_host or socket.gethostname(), self.port))
        threading.Thread(target=self._sweeper, daemon=True).start()
        if background:
            threading.Thread(target=self._accept_loop, daemon=True).start()
        else:
            self._accept_loop()

    def _accept_loop(self) -> None:
        while self.running:
            try:
                sock, addr = self._listener.accept()
            except OSError:
                break
            threading.Thread(target=self.accept_client, args=(sock, addr), daemon=True).start()

    def _sweeper(self) -> None:
        while self.running:
            time.sleep(5)
            self.registry.sweep()

    def accept_client(self, sock: socket.socket, addr) -> None:
        """TLS handshake (bounded in time), then one ClientHandler in this thread."""
        sock.settimeout(10)
        try:
            tls = self.ssl_context.wrap_socket(sock, server_side=True)
        except (ssl.SSLError, OSError):
            sock.close()
            return
        tls.settimeout(None)
        ClientHandler(FramedConnection(tls), self, self.hello_timeout).run()

    def stop(self) -> None:
        self.running = False
        if self._listener is not None:
            self._listener.close()
        with self.registry.lock:
            handlers = list(self.registry.last_seen)
        for h in handlers:
            h.close()
        self.db.close()


def main() -> None:   # pragma: no cover
    ap = argparse.ArgumentParser(description="Run the Operan server")
    ap.add_argument("--data", default="server-data")
    ap.add_argument("--port", type=int, default=7443)
    ap.add_argument("--public-host", default=None)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    OperanServer(args.data, port=args.port, public_host=args.public_host).start()


if __name__ == "__main__":   # pragma: no cover
    main()
