"""Error codes of the Operan protocol and the exceptions that carry them."""
from __future__ import annotations

# The codes a client can receive in an ERROR message (see the protocol chapter of the document).
BAD_MESSAGE = "BAD_MESSAGE"
UNSUPPORTED_VERSION = "UNSUPPORTED_VERSION"
AUTH_FAILED = "AUTH_FAILED"
LOGIN_DELAYED = "LOGIN_DELAYED"
EMAIL_NOT_VERIFIED = "EMAIL_NOT_VERIFIED"
INVALID_CODE = "INVALID_CODE"
WEAK_PASSWORD = "WEAK_PASSWORD"
ORG_EXISTS = "ORG_EXISTS"
FORBIDDEN = "FORBIDDEN"
NOT_FOUND = "NOT_FOUND"
MACHINE_OFFLINE = "MACHINE_OFFLINE"
SHARING_PAUSED = "SHARING_PAUSED"
STALE_TARGET = "STALE_TARGET"
ACCESS_DENIED = "ACCESS_DENIED"
TIMEOUT = "TIMEOUT"
# Two cases the document's list does not name yet (see docs/doc-notes.md).
TAKEN = "TAKEN"            # username or email already registered
TOO_SOON = "TOO_SOON"      # a verification code was already sent in the last minute


class OperanError(Exception):
    """An error that is reported to the other side as an ERROR message with ``code``."""

    def __init__(self, code: str, message: str = "", **extra):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.extra = extra

    def to_body(self) -> dict:
        body = {"code": self.code, "message": self.message}
        body.update(self.extra)
        return body


class BadMessage(OperanError):
    """A frame or message that does not match the protocol."""

    def __init__(self, message: str = "bad message"):
        super().__init__(BAD_MESSAGE, message)


class SendTimeout(Exception):
    """A frame could not be sent in time (the other side reads too slowly)."""


class OutOfSync(Exception):
    """A Delta does not continue the Snapshot it is applied to; the receiver asks for RESYNC."""


class CertificateMismatch(Exception):
    """The server's certificate does not match the pinned fingerprint."""
