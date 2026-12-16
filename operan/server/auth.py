"""Registration, email verification and login, on top of the stores."""
from __future__ import annotations

import re
import secrets
from datetime import timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from ..shared.errors import (AUTH_FAILED, EMAIL_NOT_VERIFIED, INVALID_CODE, LOGIN_DELAYED, TOO_SOON, WEAK_PASSWORD,
                             OperanError)
from .db import SessionStore, UserStore, now, parse_iso, sha256_hex
from .mailer import Mailer

CODE_TTL = timedelta(minutes=10)
RESEND_AFTER = timedelta(minutes=1)


class AuthService:
    """The logic of registration, email verification and login."""

    def __init__(self, users: UserStore, sessions: SessionStore, mailer: Mailer):
        self.users = users
        self.sessions = sessions
        self.mailer = mailer
        # OWASP's recommended Argon2id settings: 19 MiB of memory, 2 iterations, 1 lane.
        self.hasher = PasswordHasher(time_cost=2, memory_cost=19 * 1024, parallelism=1)
        # Checked when the account does not exist, so the answer takes the same time either way.
        self.dummy_hash = self.hasher.hash(secrets.token_hex(16))

    @staticmethod
    def check_password_strength(password: str, email: str) -> bool:
        local = email.split("@", 1)[0].lower()
        return (len(password) >= 10 and re.search(r"[A-Za-z]", password) is not None
                and re.search(r"\d", password) is not None
                and email.lower() not in password.lower() and (len(local) < 3 or local not in password.lower()))

    def register(self, username: str, email: str, password: str) -> str:
        if not self.check_password_strength(password, email):
            raise OperanError(WEAK_PASSWORD, "at least 10 characters, with letters and digits, without the email")
        uid = self.users.create(username, email, self.hasher.hash(password))
        self.send_code(uid)
        return uid

    def send_code(self, user_id: str) -> None:
        last = self.users.last_code_time(user_id)
        if last is not None and now() - last < RESEND_AFTER:
            raise OperanError(TOO_SOON, "a code was sent less than a minute ago")
        code = "%06d" % secrets.randbelow(1_000_000)
        self.users.save_code(user_id, sha256_hex(code), now() + CODE_TTL)
        user = self.users.get(user_id)
        self.mailer.send_code(user["email"], code)

    def verify_email(self, user_id: str, code: str) -> bool:
        if not self.users.check_code(user_id, code):
            return False
        self.users.mark_verified(user_id)
        return True

    def login(self, identifier: str, password: str, client_ip: str = ""):
        """Return (user row, session token). Every failure looks the same to the client."""
        user = self.users.find_by_identifier(identifier)
        if user is not None and user["delay_until"]:
            until = parse_iso(user["delay_until"])
            if until > now():
                raise OperanError(LOGIN_DELAYED, "too many failed logins",
                                  retry_after_s=round((until - now()).total_seconds(), 1))
        try:
            self.hasher.verify(user["password_hash"] if user is not None else self.dummy_hash, password)
            ok = user is not None
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            ok = False
        if not ok or user["removed_at"] is not None:
            if user is not None and user["removed_at"] is None:
                self.users.record_failure(user["id"])
            raise OperanError(AUTH_FAILED, "wrong username or password")
        if not user["email_verified"]:
            raise OperanError(EMAIL_NOT_VERIFIED, "verify your email first")
        self.users.reset_failures(user["id"])
        return self.users.get(user["id"]), self.sessions.create(user["id"], client_ip)
