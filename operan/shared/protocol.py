"""The Operan protocol: messages and length-prefixed frames over TLS.

Every message is one frame: a 4-byte big-endian length, then UTF-8 JSON with the same
fields in every message (v, id, type, ts, re, body). The type is a fixed code of exactly six
capital letters, all defined below. The body is checked with a pydantic model chosen by the
message type, so malformed input is rejected before any handler sees it.
"""
from __future__ import annotations

import asyncio
import json
import re
import socket
import struct
import threading
import time
import uuid
from typing import Any, Dict, Literal, Optional, Type

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .errors import BadMessage, SendTimeout

PROTOCOL_VERSION = 1
MAX_FRAME = 4 * 1024 * 1024          # 4 MiB
SEND_TIMEOUT_S = 5.0
_LEN = struct.Struct(">I")

CONTROL_ACTIONS = ("SUSPEND", "RESUME", "TERMINATE", "KILL", "KILL_PARENT", "KILL_TREE")


# --------------------------------------------------------------------------
# Message types: every type is a fixed code of exactly 6 capital letters
# --------------------------------------------------------------------------

TYPE_CODE = re.compile(r"[A-Z]{6}")

HELLO = "HELLOC"
HELLO_ACK = "HELACK"
REGISTER = "REGSTR"
VERIFY_EMAIL = "VRFYEM"
RESEND_CODE = "RSNDCD"
LOGIN = "LOGINR"
LOGIN_OK = "LOGNOK"
LOGOUT = "LOGOUT"
CREATE_ORG = "CRTORG"
CREATE_JOIN_CODE = "CRTJCD"
REVOKE_JOIN_CODE = "RVKJCD"
JOIN = "JOINRQ"
JOIN_INFO = "JNINFO"
JOIN_CONFIRM = "JNCONF"
ENROLL = "ENROLL"
ENROLL_OK = "ENRLOK"
AGENT_AUTH = "AGAUTH"
MEMBERS = "MEMBRS"
SET_ROLE = "SETROL"
REMOVE_MEMBER = "RMVMEM"
SHARING_UPDATE = "SHRUPD"
MACHINE_LIST = "MCHLST"
MACHINE_STATUS = "MCHSTS"
SUBSCRIBE = "SUBSCR"
UNSUBSCRIBE = "UNSUBS"
STREAM_START = "STRMON"
STREAM_STOP = "STRMOF"
VIEWER_NOTICE = "VWRNTC"
SNAPSHOT = "SNAPSH"
DELTA = "DLTUPD"
RESYNC = "RESYNC"
DETAILS_REQ = "DTLREQ"
DETAILS = "DTLRES"
CONTROL = "CTLREQ"
CONTROL_RESULT = "CTLRES"
PING = "PINGRQ"
PONG = "PONGRS"
OK = "OKRESP"
ERROR = "ERRMSG"

# Code -> what the message means. The one list of every message type in the protocol.
MESSAGE_TYPES: Dict[str, str] = {
    HELLO: "HELLO: the first message on a connection (protocol version, platform)",
    HELLO_ACK: "HELLO_ACK: the server's answer to HELLO (version, heartbeat interval, organization name)",
    REGISTER: "REGISTER: create an account",
    VERIFY_EMAIL: "VERIFY_EMAIL: confirm the email address with the 6-digit code",
    RESEND_CODE: "RESEND_CODE: send a new verification code",
    LOGIN: "LOGIN: log in with a password, or resume a session",
    LOGIN_OK: "LOGIN_OK: the login worked (account, role, session token)",
    LOGOUT: "LOGOUT: end the session",
    CREATE_ORG: "CREATE_ORG: open the server's organization; the sender becomes its founder",
    CREATE_JOIN_CODE: "CREATE_JOIN_CODE: make a join code",
    REVOKE_JOIN_CODE: "REVOKE_JOIN_CODE: cancel a join code",
    JOIN: "JOIN: check a join code",
    JOIN_INFO: "JOIN_INFO: the organization's name and the consent text",
    JOIN_CONFIRM: "JOIN_CONFIRM: the employee agrees and joins",
    ENROLL: "ENROLL: register this computer",
    ENROLL_OK: "ENROLL_OK: the new computer's id and token",
    AGENT_AUTH: "AGENT_AUTH: an agent identifies its computer with the token",
    MEMBERS: "MEMBERS: the list of members (request and answer)",
    SET_ROLE: "SET_ROLE: make a member a monitor, or not",
    REMOVE_MEMBER: "REMOVE_MEMBER: delete a member's account",
    SHARING_UPDATE: "SHARING_UPDATE: the employee paused or resumed sharing",
    MACHINE_LIST: "MACHINE_LIST: the list of computers (request and answer)",
    MACHINE_STATUS: "MACHINE_STATUS: a computer went online, offline or paused",
    SUBSCRIBE: "SUBSCRIBE: start watching a computer",
    UNSUBSCRIBE: "UNSUBSCRIBE: stop watching a computer",
    STREAM_START: "STREAM_START: start sampling and streaming",
    STREAM_STOP: "STREAM_STOP: stop sampling and streaming",
    VIEWER_NOTICE: "VIEWER_NOTICE: tell the employee who started or stopped watching",
    SNAPSHOT: "SNAPSHOT: a full picture of the computer",
    DELTA: "DELTA: the changes since the previous sample",
    RESYNC: "RESYNC: ask for a new full SNAPSHOT",
    DETAILS_REQ: "DETAILS_REQ: ask for one process's details",
    DETAILS: "DETAILS: one process's details",
    CONTROL: "CONTROL: a control action on a process",
    CONTROL_RESULT: "CONTROL_RESULT: what a control action did",
    PING: "PING: heartbeat",
    PONG: "PONG: the answer to PING",
    OK: "OK: the request worked",
    ERROR: "ERROR: the request failed (error code and message)",
}


# --------------------------------------------------------------------------
# Bodies: one model per message type that the receiver must trust
# --------------------------------------------------------------------------


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OpenBody(BaseModel):
    """Bodies the server only forwards (stream data) or that it sends itself."""
    model_config = ConfigDict(extra="allow")


class HelloBody(Body):
    protocol_version: int
    platform: str = Field(max_length=64)


class RegisterBody(Body):
    username: str = Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9_.-]+$")
    email: str = Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    password: str = Field(min_length=1, max_length=256)


class VerifyEmailBody(Body):
    identifier: str = Field(max_length=254)
    code: str = Field(pattern=r"^\d{6}$")


class ResendCodeBody(Body):
    identifier: str = Field(max_length=254)


class LoginBody(Body):
    identifier: Optional[str] = Field(default=None, max_length=254)
    password: Optional[str] = Field(default=None, max_length=256)
    resume_token: Optional[str] = Field(default=None, max_length=128)


class CreateOrgBody(Body):
    org_name: str = Field(min_length=1, max_length=80)


class CreateJoinCodeBody(Body):
    expires_in_days: int = Field(default=7, ge=1, le=30)


class RevokeJoinCodeBody(Body):
    code_id: str = Field(max_length=64)


class JoinBody(Body):
    code: str = Field(max_length=512)


class OsInfo(Body):
    family: str = Field(min_length=1, max_length=32)    # macOS, Windows or Linux
    version: str = Field(max_length=64)
    arch: str = Field(max_length=32)                    # e.g. arm64, x86_64


class EnrollBody(Body):
    hostname: str = Field(min_length=1, max_length=255)
    os: OsInfo


class AgentAuthBody(Body):
    machine_id: str = Field(max_length=64)
    machine_token: str = Field(max_length=128)


class SetRoleBody(Body):
    user_id: str = Field(max_length=64)
    is_monitor: bool


class RemoveMemberBody(Body):
    user_id: str = Field(max_length=64)


class SharingBody(Body):
    state: Literal["ACTIVE", "PAUSED"]


class SubscribeBody(Body):
    machine_id: str = Field(max_length=64)
    interval_ms: int = Field(default=2000, ge=500, le=60000)


class UnsubscribeBody(Body):
    machine_id: str = Field(max_length=64)


class ControlBody(Body):
    machine_id: Optional[str] = Field(default=None, max_length=64)   # set by the monitor, removed by the server
    request_id: str = Field(max_length=64)
    action: str
    pid: int = Field(ge=0)
    create_time: float
    monitor_name: Optional[str] = Field(default=None, max_length=64)  # set by the server only


class DetailsReqBody(Body):
    machine_id: Optional[str] = Field(default=None, max_length=64)
    request_id: Optional[str] = Field(default=None, max_length=64)
    pid: int = Field(ge=0)
    create_time: float


class ErrorBody(Body):
    code: str
    message: str = ""
    retry_after_s: Optional[float] = None


class EmptyBody(Body):
    pass


BODIES: Dict[str, Type[BaseModel]] = {
    HELLO: HelloBody, HELLO_ACK: OpenBody,
    REGISTER: RegisterBody, VERIFY_EMAIL: VerifyEmailBody, RESEND_CODE: ResendCodeBody,
    LOGIN: LoginBody, LOGIN_OK: OpenBody, LOGOUT: EmptyBody,
    CREATE_ORG: CreateOrgBody, CREATE_JOIN_CODE: CreateJoinCodeBody, REVOKE_JOIN_CODE: RevokeJoinCodeBody,
    JOIN: JoinBody, JOIN_INFO: OpenBody, JOIN_CONFIRM: JoinBody,
    ENROLL: EnrollBody, ENROLL_OK: OpenBody, AGENT_AUTH: AgentAuthBody,
    MEMBERS: OpenBody, SET_ROLE: SetRoleBody, REMOVE_MEMBER: RemoveMemberBody,
    SHARING_UPDATE: SharingBody, MACHINE_LIST: OpenBody, MACHINE_STATUS: OpenBody,
    SUBSCRIBE: SubscribeBody, UNSUBSCRIBE: UnsubscribeBody,
    STREAM_START: OpenBody, STREAM_STOP: OpenBody, VIEWER_NOTICE: OpenBody,
    SNAPSHOT: OpenBody, DELTA: OpenBody, RESYNC: OpenBody,
    DETAILS_REQ: DetailsReqBody, DETAILS: OpenBody,
    CONTROL: ControlBody, CONTROL_RESULT: OpenBody,
    PING: EmptyBody, PONG: EmptyBody, OK: OpenBody, ERROR: ErrorBody,
}


# --------------------------------------------------------------------------
# Message
# --------------------------------------------------------------------------


class Message:
    """One message of the Operan protocol."""

    __slots__ = ("v", "id", "type", "ts", "re", "body")

    def __init__(self, type: str, body: Dict[str, Any], id: str, ts: int, re: Optional[str] = None,
                 v: int = PROTOCOL_VERSION):
        self.v, self.id, self.type, self.ts, self.re, self.body = v, id, type, ts, re, body

    @classmethod
    def make(cls, type: str, body: Optional[Dict[str, Any]] = None, re: Optional[str] = None) -> "Message":
        """A new message with a random id and the current time in milliseconds."""
        return cls(type, dict(body or {}), id=uuid.uuid4().hex, ts=int(time.time() * 1000), re=re)

    def reply(self, type: str, body: Optional[Dict[str, Any]] = None) -> "Message":
        """An answer to this message: its ``re`` is this message's id."""
        return Message.make(type, body, re=self.id)

    def to_frame(self) -> bytes:
        data = json.dumps({"v": self.v, "id": self.id, "type": self.type, "ts": self.ts, "re": self.re,
                           "body": self.body}, separators=(",", ":")).encode("utf-8")
        if len(data) > MAX_FRAME:
            raise BadMessage("message too large")
        return _LEN.pack(len(data)) + data

    @classmethod
    def parse(cls, payload: bytes) -> "Message":
        """Decode a frame's content and check the envelope and the body for its type."""
        try:
            raw = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise BadMessage("not JSON")
        if not isinstance(raw, dict) or set(raw) - {"v", "id", "type", "ts", "re", "body"}:
            raise BadMessage("bad envelope")
        v, mid, mtype, ts, re, body = (raw.get(k) for k in ("v", "id", "type", "ts", "re", "body"))
        if not (isinstance(v, int) and isinstance(mid, str) and 0 < len(mid) <= 64 and isinstance(ts, int)
                and (re is None or (isinstance(re, str) and len(re) <= 64)) and isinstance(body, dict)):
            raise BadMessage("bad envelope fields")
        if not (isinstance(mtype, str) and TYPE_CODE.fullmatch(mtype)):
            raise BadMessage("the message type must be exactly 6 capital letters")
        model = BODIES.get(mtype)
        if model is None:
            raise BadMessage("unknown message type")
        try:
            checked = model.model_validate(body).model_dump(exclude_none=True)
        except ValidationError as e:
            raise BadMessage("bad body for %s: %s" % (mtype, e.errors()[0].get("msg", "invalid")))
        return cls(mtype, checked, id=mid, ts=ts, re=re, v=v)

    def __repr__(self) -> str:
        return "Message(%s, re=%s)" % (self.type, self.re)


# --------------------------------------------------------------------------
# Framing over a socket
# --------------------------------------------------------------------------


class FramedConnection:
    """A TLS socket that sends and receives whole frames (the server's side, one thread each)."""

    def __init__(self, sock: socket.socket, max_frame: int = MAX_FRAME, send_timeout: float = SEND_TIMEOUT_S):
        self.sock = sock
        self.send_lock = threading.Lock()
        self.max_frame = max_frame
        self.send_timeout = send_timeout
        try:
            self.peer = sock.getpeername()
        except OSError:
            self.peer = None
        self._closed = False

    def send(self, msg: Message) -> None:
        """Send one frame whole. Two threads never interleave their frames: the lock is held for
        the whole frame. A reader too slow to take it within ``send_timeout`` raises SendTimeout."""
        frame = msg.to_frame()
        with self.send_lock:
            if self._closed:
                raise OSError("connection closed")
            deadline = time.monotonic() + self.send_timeout
            view = memoryview(frame)
            try:
                while view:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise SendTimeout()
                    self.sock.settimeout(left)
                    sent = self.sock.send(view)
                    view = view[sent:]
            except socket.timeout:
                raise SendTimeout()
            finally:
                if not self._closed:
                    try:
                        self.sock.settimeout(None)
                    except OSError:
                        pass

    def recv(self, timeout: Optional[float] = None) -> Optional[Message]:
        """The next message, or None when the other side disconnected. A frame longer than
        ``max_frame`` closes the connection before its content is read."""
        self.sock.settimeout(timeout)
        header = self._read(4)
        if header is None:
            return None
        (length,) = _LEN.unpack(header)
        if length == 0 or length > self.max_frame:
            self.close()
            raise BadMessage("frame length %d out of range" % length)
        payload = self._read(length)
        if payload is None:
            return None
        return Message.parse(payload)

    def _read(self, n: int) -> Optional[bytes]:
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = self.sock.recv(n - len(buf))
            except (ConnectionResetError, OSError) as e:
                if isinstance(e, socket.timeout):
                    raise
                return None
            if not chunk:
                return None
            buf += chunk
        return bytes(buf)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()

    @property
    def closed(self) -> bool:
        return self._closed


class AsyncFramedConnection:
    """The same framing for Operan Core, over asyncio streams."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, max_frame: int = MAX_FRAME,
                 send_timeout: float = SEND_TIMEOUT_S):
        self.reader, self.writer = reader, writer
        self.send_lock = asyncio.Lock()
        self.max_frame = max_frame
        self.send_timeout = send_timeout
        self.peer = writer.get_extra_info("peername")

    async def send(self, msg: Message) -> None:
        frame = msg.to_frame()
        async with self.send_lock:
            self.writer.write(frame)
            try:
                await asyncio.wait_for(self.writer.drain(), self.send_timeout)
            except asyncio.TimeoutError:
                raise SendTimeout()

    async def recv(self) -> Optional[Message]:
        try:
            header = await self.reader.readexactly(4)
            (length,) = _LEN.unpack(header)
            if length == 0 or length > self.max_frame:
                await self.close()
                raise BadMessage("frame length %d out of range" % length)
            payload = await self.reader.readexactly(length)
        except (asyncio.IncompleteReadError, ConnectionError):
            return None
        return Message.parse(payload)

    async def close(self) -> None:
        if not self.writer.is_closing():
            self.writer.close()
        try:
            await self.writer.wait_closed()
        except (ConnectionError, OSError):
            pass
