"""The server's SQLite database and the classes that own each table.

Every query goes through ``Database`` with placeholders, never with text pasted into SQL.
Primary keys are random UUIDs and all times are UTC (ISO 8601 text).
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional, Sequence

from ..shared.errors import ORG_EXISTS, TAKEN, OperanError

SCHEMA = """
CREATE TABLE IF NOT EXISTS organization (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, cert_fingerprint TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
    email_verified INTEGER NOT NULL DEFAULT 0, is_founder INTEGER NOT NULL DEFAULT 0,
    is_monitor INTEGER NOT NULL DEFAULT 0, failed_logins INTEGER NOT NULL DEFAULT 0, delay_until TEXT,
    created_at TEXT NOT NULL, last_login_at TEXT);
CREATE TABLE IF NOT EXISTS email_codes (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), code_hash TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, used_at TEXT);
CREATE TABLE IF NOT EXISTS join_codes (
    id TEXT PRIMARY KEY, code_hash TEXT NOT NULL UNIQUE, created_by TEXT NOT NULL REFERENCES users(id),
    uses INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, revoked_at TEXT);
CREATE TABLE IF NOT EXISTS machines (
    id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES users(id), hostname TEXT NOT NULL,
    os_family TEXT, os_version TEXT, arch TEXT, token_hash TEXT NOT NULL UNIQUE, revoked_at TEXT,
    sharing TEXT NOT NULL DEFAULT 'ACTIVE', consented_at TEXT, enrolled_at TEXT NOT NULL, last_seen_at TEXT);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), token_hash TEXT NOT NULL UNIQUE,
    client_ip TEXT, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, revoked_at TEXT);
"""


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(t: datetime) -> str:
    return t.isoformat()


def parse_iso(text: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(text) if text else None


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def same_hash(stored: str, candidate: str) -> bool:
    """Compare two hashes in constant time, so the answer time does not leak how much matched."""
    return hmac.compare_digest(stored.encode(), sha256_hex(candidate).encode())


def new_id() -> str:
    return str(uuid.uuid4())


class Database:
    """The connection to the server's SQLite file. Several threads use it, so a Lock guards it."""

    def __init__(self, path: str):
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()

    def init_schema(self) -> None:
        with self.lock:
            self.conn.execute("PRAGMA foreign_keys = ON")
            self.conn.executescript(SCHEMA)

    def query(self, sql: str, params: Sequence[Any] = ()) -> List[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, params).fetchall()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self.lock:
            return self.conn.execute(sql, params).rowcount

    @contextmanager
    def transaction(self) -> Iterator["Database"]:
        """Run several changes as one: all of them, or none if one fails."""
        with self.lock:
            self.conn.execute("BEGIN")
            try:
                yield self
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self.conn.execute("COMMIT")

    def close(self) -> None:
        with self.lock:
            self.conn.close()


class UserStore:
    """The accounts table and the email verification codes."""

    def __init__(self, db: Database):
        self.db = db

    def create(self, username: str, email: str, password_hash: str) -> str:
        username, email = username.lower(), email.lower()
        if self.db.query("SELECT 1 FROM users WHERE username = ? OR email = ?", (username, email)):
            raise OperanError(TAKEN, "username or email already registered")
        uid = new_id()
        self.db.execute("INSERT INTO users (id, username, email, password_hash, created_at) VALUES (?, ?, ?, ?, ?)",
                        (uid, username, email, password_hash, iso(now())))
        return uid

    def find_by_identifier(self, identifier: str) -> Optional[sqlite3.Row]:
        ident = identifier.lower()
        rows = self.db.query("SELECT * FROM users WHERE username = ? OR email = ?", (ident, ident))
        return rows[0] if rows else None

    def get(self, user_id: str) -> Optional[sqlite3.Row]:
        rows = self.db.query("SELECT * FROM users WHERE id = ?", (user_id,))
        return rows[0] if rows else None

    def save_code(self, user_id: str, code_hash: str, expires_at: datetime) -> None:
        """Store a new verification code and invalidate the earlier ones of the same account."""
        with self.db.transaction():
            self.db.execute("UPDATE email_codes SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
                            (iso(now()), user_id))
            self.db.execute("INSERT INTO email_codes (id, user_id, code_hash, created_at, expires_at) "
                            "VALUES (?, ?, ?, ?, ?)", (new_id(), user_id, code_hash, iso(now()), iso(expires_at)))

    def last_code_time(self, user_id: str) -> Optional[datetime]:
        rows = self.db.query("SELECT created_at FROM email_codes WHERE user_id = ? ORDER BY created_at DESC LIMIT 1",
                             (user_id,))
        return parse_iso(rows[0]["created_at"]) if rows else None

    def check_code(self, user_id: str, code: str, max_attempts: int = 5) -> bool:
        """Compare in constant time; check expiry and attempts. A wrong code counts an attempt."""
        rows = self.db.query("SELECT * FROM email_codes WHERE user_id = ? AND used_at IS NULL "
                             "ORDER BY created_at DESC LIMIT 1", (user_id,))
        if not rows:
            return False
        row = rows[0]
        if row["attempts"] >= max_attempts or parse_iso(row["expires_at"]) < now():
            return False
        if same_hash(row["code_hash"], code):
            self.db.execute("UPDATE email_codes SET used_at = ? WHERE id = ?", (iso(now()), row["id"]))
            return True
        self.db.execute("UPDATE email_codes SET attempts = attempts + 1 WHERE id = ?", (row["id"],))
        return False

    def mark_verified(self, user_id: str) -> None:
        self.db.execute("UPDATE users SET email_verified = 1 WHERE id = ?", (user_id,))

    def record_failure(self, user_id: str, delay_after: int = 3, delay: timedelta = timedelta(minutes=1)) -> None:
        """One more failed login in a row; the third one delays logins to this account for a minute."""
        with self.db.transaction():
            self.db.execute("UPDATE users SET failed_logins = failed_logins + 1 WHERE id = ?", (user_id,))
            row = self.get(user_id)
            if row is not None and row["failed_logins"] >= delay_after:
                self.db.execute("UPDATE users SET delay_until = ?, failed_logins = 0 WHERE id = ?",
                                (iso(now() + delay), user_id))

    def reset_failures(self, user_id: str) -> None:
        self.db.execute("UPDATE users SET failed_logins = 0, delay_until = NULL, last_login_at = ? WHERE id = ?",
                        (iso(now()), user_id))

    def set_role(self, user_id: str, is_monitor: bool) -> bool:
        """Change a member's role. The founder's role cannot change."""
        return self.db.execute("UPDATE users SET is_monitor = ? WHERE id = ? AND is_founder = 0",
                               (int(is_monitor), user_id)) == 1

    def make_founder(self, user_id: str) -> None:
        self.db.execute("UPDATE users SET is_founder = 1, is_monitor = 1 WHERE id = ?", (user_id,))

    def list_members(self) -> List[Dict[str, Any]]:
        out = []
        for u in self.db.query("SELECT * FROM users WHERE email_verified = 1 ORDER BY username"):
            machines = [m["hostname"] for m in self.db.query(
                "SELECT hostname FROM machines WHERE owner_id = ? AND revoked_at IS NULL", (u["id"],))]
            out.append({"user_id": u["id"], "username": u["username"], "is_founder": bool(u["is_founder"]),
                        "is_monitor": bool(u["is_monitor"]), "machines": machines})
        return out

    def remove(self, user_id: str) -> Optional[List[str]]:
        """Delete a member's account and every row that points at it, all in one transaction: their
        computers (so the computers' tokens stop working), sessions, email codes and the join codes
        they created. Returns the ids of the deleted computers, or None if there is no such account
        or it is the founder's, which can never be removed."""
        with self.db.transaction():
            rows = self.db.query("SELECT is_founder FROM users WHERE id = ?", (user_id,))
            if not rows or rows[0]["is_founder"]:
                return None
            machines = [r["id"] for r in self.db.query("SELECT id FROM machines WHERE owner_id = ?", (user_id,))]
            self.db.execute("DELETE FROM machines WHERE owner_id = ?", (user_id,))
            self.db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            self.db.execute("DELETE FROM email_codes WHERE user_id = ?", (user_id,))
            self.db.execute("DELETE FROM join_codes WHERE created_by = ?", (user_id,))
            self.db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        return machines


class OrgStore:
    """The organization (one per server) and its join codes."""

    def __init__(self, db: Database, public_address: str = ""):
        self.db = db
        self.public_address = public_address   # host:port written into join codes

    def create_org(self, name: str, fingerprint: str) -> str:
        with self.db.transaction():
            if self.db.query("SELECT 1 FROM organization"):
                raise OperanError(ORG_EXISTS, "this server already has an organization")
            oid = new_id()
            self.db.execute("INSERT INTO organization (id, name, cert_fingerprint, created_at) VALUES (?, ?, ?, ?)",
                            (oid, name, fingerprint, iso(now())))
        return oid

    def get_org(self) -> Optional[sqlite3.Row]:
        rows = self.db.query("SELECT * FROM organization")
        return rows[0] if rows else None

    def create_join_code(self, user_id: str, days: int = 7) -> Dict[str, str]:
        """A random code; only its hash is stored. The full code also carries the server address
        and the certificate fingerprint, so a new employee needs nothing else to connect safely."""
        org = self.get_org()
        secret = secrets.token_urlsafe(18)
        cid = new_id()
        self.db.execute("INSERT INTO join_codes (id, code_hash, created_by, created_at, expires_at) "
                        "VALUES (?, ?, ?, ?, ?)", (cid, sha256_hex(secret), user_id, iso(now()),
                                                   iso(now() + timedelta(days=days))))
        full = "%s/%s/%s" % (self.public_address, org["cert_fingerprint"] if org else "", secret)
        return {"code_id": cid, "code": full}

    @staticmethod
    def secret_of(code: str) -> str:
        return code.rsplit("/", 1)[-1]

    def _row(self, code: str) -> Optional[sqlite3.Row]:
        rows = self.db.query("SELECT * FROM join_codes WHERE code_hash = ?", (sha256_hex(self.secret_of(code)),))
        return rows[0] if rows else None

    def check_join_code(self, code: str) -> bool:
        row = self._row(code)
        return bool(row) and row["revoked_at"] is None and parse_iso(row["expires_at"]) > now()

    def use_join_code(self, code: str) -> None:
        self.db.execute("UPDATE join_codes SET uses = uses + 1 WHERE code_hash = ?",
                        (sha256_hex(self.secret_of(code)),))

    def revoke_join_code(self, code_id: str) -> bool:
        return self.db.execute("UPDATE join_codes SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                               (iso(now()), code_id)) == 1


class MachineStore:
    """Enrolled computers and their tokens (only the token's hash is stored)."""

    def __init__(self, db: Database):
        self.db = db

    def enroll(self, owner_id: str, hostname: str, os_family: str, os_version: str, arch: str) -> Dict[str, str]:
        mid, token = new_id(), secrets.token_urlsafe(32)
        t = iso(now())
        self.db.execute("INSERT INTO machines (id, owner_id, hostname, os_family, os_version, arch, token_hash, "
                        "consented_at, enrolled_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (mid, owner_id, hostname, os_family, os_version, arch, sha256_hex(token), t, t))
        return {"machine_id": mid, "machine_token": token}

    def authenticate(self, machine_id: str, token: str) -> Optional[sqlite3.Row]:
        rows = self.db.query("SELECT * FROM machines WHERE id = ?", (machine_id,))
        # Hash the token even for an unknown machine, so both cases take the same time.
        stored = rows[0]["token_hash"] if rows else sha256_hex("no such machine")
        if not same_hash(stored, token) or not rows or rows[0]["revoked_at"] is not None:
            return None
        return rows[0]

    def get(self, machine_id: str) -> Optional[sqlite3.Row]:
        rows = self.db.query("SELECT * FROM machines WHERE id = ?", (machine_id,))
        return rows[0] if rows else None

    def set_sharing(self, machine_id: str, state: str) -> None:
        self.db.execute("UPDATE machines SET sharing = ? WHERE id = ?", (state, machine_id))

    def touch(self, machine_id: str) -> None:
        self.db.execute("UPDATE machines SET last_seen_at = ? WHERE id = ?", (iso(now()), machine_id))

    def list_all(self) -> List[sqlite3.Row]:
        return self.db.query("SELECT m.*, u.username FROM machines m JOIN users u ON u.id = m.owner_id "
                             "WHERE m.revoked_at IS NULL ORDER BY m.hostname")


class SessionStore:
    """Session tokens of logged-in users (only the hash is stored)."""

    def __init__(self, db: Database, ttl: timedelta = timedelta(hours=12)):
        self.db = db
        self.ttl = ttl

    def create(self, user_id: str, client_ip: str = "") -> str:
        token = secrets.token_urlsafe(32)
        self.db.execute("INSERT INTO sessions (id, user_id, token_hash, client_ip, created_at, expires_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)", (new_id(), user_id, sha256_hex(token), client_ip,
                                                      iso(now()), iso(now() + self.ttl)))
        return token

    def resume(self, token: str) -> Optional[str]:
        rows = self.db.query("SELECT * FROM sessions WHERE token_hash = ?", (sha256_hex(token),))
        if not rows or rows[0]["revoked_at"] is not None or parse_iso(rows[0]["expires_at"]) < now():
            return None
        return rows[0]["user_id"]

    def revoke(self, token: str) -> None:
        self.db.execute("UPDATE sessions SET revoked_at = ? WHERE token_hash = ?", (iso(now()), sha256_hex(token)))
