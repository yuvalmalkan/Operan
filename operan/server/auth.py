"""Registration, email verification and login, on top of the stores; plus the mailer and the
server's certificate."""
from __future__ import annotations

import logging
import os
import re
import secrets
import smtplib
import ssl
import hashlib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import List, Optional, Tuple

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from ..shared.errors import (AUTH_FAILED, EMAIL_NOT_VERIFIED, INVALID_CODE, LOGIN_DELAYED, TOO_SOON, WEAK_PASSWORD,
                             OperanError)
from .db import SessionStore, UserStore, now, parse_iso, sha256_hex

log = logging.getLogger("operan.server")

CODE_TTL = timedelta(minutes=10)
RESEND_AFTER = timedelta(minutes=1)


class Mailer:
    """Sends verification codes through the server's Gmail account. In dev mode the code goes to
    the server log (and to ``outbox``, for tests) instead of being sent."""

    def __init__(self, address: str = "", app_password: str = "", dev_mode: bool = True):
        self.address = address
        self.app_password = app_password
        self.dev_mode = dev_mode
        self.outbox: List[Tuple[str, str]] = []

    @classmethod
    def from_env(cls) -> "Mailer":
        """Settings come from the environment (loaded from a 0600 .env file), never from the code."""
        address, password = os.environ.get("OPERAN_GMAIL", ""), os.environ.get("OPERAN_GMAIL_APP_PASSWORD", "")
        return cls(address, password, dev_mode=not (address and password))

    def send_code(self, email: str, code: str) -> bool:
        if self.dev_mode:
            self.outbox.append((email, code))
            log.info("dev mode: verification code for %s is %s", email, code)
            return True
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.address, email, "Operan verification code"
        msg.set_content("Your Operan verification code is %s. It is valid for 10 minutes." % code)
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=10) as smtp:
                smtp.login(self.address, self.app_password)
                smtp.send_message(msg)
            return True
        except (smtplib.SMTPException, OSError) as e:
            log.warning("could not send a verification email: %s", e.__class__.__name__)
            return False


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


class CertificateManager:
    """Creates and keeps the server's private key and self-signed certificate."""

    def __init__(self, key_dir: str):
        self.key_path = Path(key_dir) / "server.key"
        self.cert_path = Path(key_dir) / "server.crt"

    def ensure(self) -> None:
        if self.key_path.exists() and self.cert_path.exists():
            return
        self.key_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Operan Server")])
        start = datetime.now(timezone.utc) - timedelta(minutes=5)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(start)
                .not_valid_after(start + timedelta(days=3650)).sign(key, hashes.SHA256()))
        fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # 0600 from the first byte
        with os.fdopen(fd, "wb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
        self.cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))

    def fingerprint(self) -> str:
        cert = x509.load_pem_x509_certificate(self.cert_path.read_bytes())
        return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()

    def build_ssl_context(self) -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.maximum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(str(self.cert_path), str(self.key_path))
        return ctx
