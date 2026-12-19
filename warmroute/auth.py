"""Accounts, passwords, sessions and invites.

Passwords: PBKDF2-HMAC-SHA256 with a random salt (Python standard library).
Sessions and invites: random tokens; only their SHA-256 hash is stored.
Roles: volunteer (= helper account), operator (bound to exactly one shelter), admin.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from datetime import timedelta

from . import util
from .errors import ApiError

PHONE_RE = re.compile(r"^[6-9]\d{9}$")


def normalize_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if not PHONE_RE.match(digits):
        raise ApiError(400, "bad_phone", "Enter a 10-digit Indian mobile number.")
    return digits


def check_password_strength(pw: str) -> None:
    if not isinstance(pw, str) or len(pw) < 8:
        raise ApiError(400, "weak_password", "Use a password of at least 8 characters.")
    if len(pw) > 200:
        raise ApiError(400, "weak_password", "That password is too long.")


def hash_password(pw: str, iterations: int) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"


def verify_password(pw: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        algo, iters, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(iters))
        return hmac.compare_digest(dk.hex(), digest)
    except (ValueError, TypeError):
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class LoginLimiter:
    """At most `limit` failed logins per key in `window` seconds."""

    def __init__(self, limit: int = 8, window: int = 900):
        self.limit, self.window = limit, window
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def check(self, *keys: str) -> None:
        now = time.monotonic()
        with self._lock:
            for k in keys:
                recent = [t for t in self._fails.get(k, []) if now - t < self.window]
                self._fails[k] = recent
                if len(recent) >= self.limit:
                    raise ApiError(429, "too_many_attempts", "Too many failed sign-ins. Try again in 15 minutes.")

    def fail(self, *keys: str) -> None:
        now = time.monotonic()
        with self._lock:
            for k in keys:
                self._fails.setdefault(k, []).append(now)

    def clear(self, *keys: str) -> None:
        with self._lock:
            for k in keys:
                self._fails.pop(k, None)


def create_session(tx, user_id: str, days: int) -> str:
    token = secrets.token_urlsafe(32)
    now = util.now()
    tx.q("INSERT INTO sessions(token_hash, user_id, created_at, expires_at, last_seen) VALUES (?,?,?,?,?)",
         (token_hash(token), user_id, util.iso(now), util.iso(now + timedelta(days=days)), util.iso(now)))
    return token


def session_user(tx, token: str | None):
    if not token:
        return None
    row = tx.one("""SELECT u.*, s.expires_at AS session_expires FROM sessions s JOIN users u ON u.id = s.user_id
                    WHERE s.token_hash = ?""", (token_hash(token),))
    if row is None or util.parse_iso(row["session_expires"]) < util.now():
        return None
    if row["status"] != "active":
        return None
    return row


def end_session(tx, token: str | None) -> None:
    if token:
        tx.q("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))


def end_all_sessions(tx, user_id: str) -> None:
    tx.q("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def create_invite(tx, user_id: str | None, purpose: str, created_by: str | None, hours: int) -> str:
    token = secrets.token_urlsafe(24)
    now = util.now()
    if user_id:  # one live invite per account
        tx.q("UPDATE invites SET used_at = ? WHERE user_id = ? AND used_at IS NULL", (util.iso(now), user_id))
    tx.q("""INSERT INTO invites(token_hash, user_id, purpose, created_by, created_at, expires_at)
            VALUES (?,?,?,?,?,?)""",
         (token_hash(token), user_id, purpose, created_by, util.iso(now), util.iso(now + timedelta(hours=hours))))
    return token


def find_invite(tx, token: str):
    row = tx.one("SELECT * FROM invites WHERE token_hash = ?", (token_hash(token or ""),))
    if row is None or row["used_at"] or util.parse_iso(row["expires_at"]) < util.now():
        raise ApiError(404, "invite_invalid", "This link has expired or was already used. Ask an administrator for a new one.")
    return row
