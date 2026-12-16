"""Single-user Web/PWA authentication with brute-force lockout and cookies.

Spec / Ownership:
- Stores PBKDF2-HMAC-SHA256 salted password hashes in ~/.nika/auth.json (0600).
- Enforces per-IP sliding-window brute-force lockout (429), HttpOnly session
  cookies with X-Forwarded-Proto HTTPS awareness, and explicit logout.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from nika.config import AuthConfig

SESSION_COOKIE_NAME = "nika_session"
_PBKDF2_ITERS = 200_000
_MAX_TRACKED_IPS = 1024
_MAX_ACTIVE_SESSIONS = 128


@dataclass(frozen=True)
class LoginOutcome:
    """Result of one single-user password login attempt."""

    ok: bool
    status_code: int
    token: str = ""
    error: str = ""


def hash_password(password: str, *, salt_hex: str | None = None) -> str:
    """Derive a salted PBKDF2-HMAC-SHA256 password digest string."""
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, _PBKDF2_ITERS
    )
    return f"pbkdf2_sha256${_PBKDF2_ITERS}${salt.hex()}${dk.hex()}"


def verify_password_hash(password: str, encoded: str) -> bool:
    """Verify plaintext password against stored PBKDF2 digest in constant time."""
    parts = encoded.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iters = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
        password_bytes = password.encode("utf-8")
    except (UnicodeEncodeError, ValueError):
        return False
    if iters <= 0:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password_bytes, salt, iters)
    return hmac.compare_digest(actual, expected)


def write_auth_hash(auth_path: Path, password: str) -> Path:
    """Atomically write salted password hash to auth.json with 0600 mode."""
    target = auth_path.expanduser()
    if target.is_symlink():
        raise PermissionError(f"Refusing symlink auth target: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"password_hash": hash_password(password)}, ensure_ascii=False
    )
    fd, tmp_str = tempfile.mkstemp(
        prefix=".nika-auth-", suffix=".tmp", dir=target.parent
    )
    os.close(fd)
    os.chmod(tmp_str, 0o600)
    tmp_path = Path(tmp_str)
    try:
        tmp_path.write_text(payload + "\n", encoding="utf-8")
        os.replace(tmp_path, target)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise
    return target


def is_https_request(headers: Mapping[str, str], scheme: str) -> bool:
    """Detect HTTPS behind reverse proxies via X-Forwarded-Proto or scheme."""
    fwd = headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    return fwd == "https" or scheme.lower() == "https"


class SingleUserAuth:
    """In-memory session store + brute-force lockout backed by auth.json hash."""

    def __init__(
        self,
        *,
        password_hash: str,
        config: AuthConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._password_hash = password_hash
        self._cfg = config or AuthConfig()
        self._clock = clock
        self._sessions: dict[str, float] = {}
        self._failures: dict[str, list[float]] = {}
        self._next_session_expiry: float = float("inf")
        self._state_lock = threading.RLock()

    @classmethod
    def from_file(
        cls,
        auth_path: Path,
        *,
        config: AuthConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> SingleUserAuth:
        raw = json.loads(auth_path.expanduser().read_text(encoding="utf-8"))
        return cls(
            password_hash=str(raw["password_hash"]),
            config=config,
            clock=clock,
        )

    @classmethod
    def from_plaintext(
        cls,
        password: str,
        *,
        config: AuthConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> SingleUserAuth:
        return cls(
            password_hash=hash_password(password),
            config=config,
            clock=clock,
        )

    def _recent_failures(self, client_ip: str, now: float) -> list[float]:
        window = float(self._cfg.lockout_seconds)
        kept = [
            t for t in self._failures.get(client_ip, []) if now - t < window
        ]
        if kept:
            self._failures[client_ip] = kept
        else:
            self._failures.pop(client_ip, None)
        return kept

    def _prune_expired_locked(self, now: float) -> None:
        for client_ip in tuple(self._failures):
            self._recent_failures(client_ip, now)
        for token, expires_at in tuple(self._sessions.items()):
            if expires_at <= now:
                self._sessions.pop(token, None)
        self._next_session_expiry = min(
            self._sessions.values(), default=float("inf")
        )

    def _enforce_failure_cap_locked(self) -> None:
        while len(self._failures) > _MAX_TRACKED_IPS:
            oldest = min(
                self._failures,
                key=lambda ip: max(self._failures[ip], default=-1.0),
            )
            self._failures.pop(oldest, None)

    def _enforce_session_cap_locked(self) -> None:
        while len(self._sessions) > _MAX_ACTIVE_SESSIONS:
            oldest = min(
                self._sessions, key=lambda token: self._sessions[token]
            )
            self._sessions.pop(oldest, None)

    @staticmethod
    def _token_digest(token: str) -> str:
        return hashlib.sha256(token.encode("ascii")).hexdigest()

    def _issue_session_locked(self, now: float) -> LoginOutcome:
        token = secrets.token_urlsafe(32)
        ttl_s = float(self._cfg.session_ttl_hours) * 3600.0
        exp = now + ttl_s
        self._sessions[self._token_digest(token)] = exp
        self._enforce_session_cap_locked()
        self._next_session_expiry = min(
            self._sessions.values(), default=float("inf")
        )
        return LoginOutcome(ok=True, status_code=200, token=token)

    def login(self, client_ip: str, password: str) -> LoginOutcome:
        """Authenticate password with sliding-window per-IP rate limiting."""
        ip_key = client_ip.strip() or "unknown"
        with self._state_lock:
            now = self._clock()
            self._prune_expired_locked(now)
            recent = self._recent_failures(ip_key, now)
            if len(recent) >= self._cfg.max_failed_attempts:
                return LoginOutcome(
                    ok=False, status_code=429, error="too_many_attempts"
                )
            if not verify_password_hash(password, self._password_hash):
                recent.append(now)
                self._failures[ip_key] = recent
                self._enforce_failure_cap_locked()
                return LoginOutcome(
                    ok=False, status_code=401, error="invalid_credentials"
                )
            self._failures.pop(ip_key, None)
            return self._issue_session_locked(now)

    async def login_async(self, client_ip: str, password: str) -> LoginOutcome:
        """Authenticate without blocking the event loop on PBKDF2 hashing."""
        ip_key = client_ip.strip() or "unknown"
        with self._state_lock:
            now = self._clock()
            self._prune_expired_locked(now)
            recent = self._recent_failures(ip_key, now)
            if len(recent) >= self._cfg.max_failed_attempts:
                return LoginOutcome(
                    ok=False, status_code=429, error="too_many_attempts"
                )
        password_ok = await asyncio.to_thread(
            verify_password_hash, password, self._password_hash
        )
        with self._state_lock:
            now = self._clock()
            self._prune_expired_locked(now)
            recent = self._recent_failures(ip_key, now)
            if len(recent) >= self._cfg.max_failed_attempts:
                return LoginOutcome(
                    ok=False, status_code=429, error="too_many_attempts"
                )
            if not password_ok:
                recent.append(now)
                self._failures[ip_key] = recent
                self._enforce_failure_cap_locked()
                return LoginOutcome(
                    ok=False, status_code=401, error="invalid_credentials"
                )
            self._failures.pop(ip_key, None)
            return self._issue_session_locked(now)

    def verify_token(self, token: str) -> bool:
        """Validate session cookie token and evict expired sessions."""
        if not token or not token.isascii():
            return False
        digest = self._token_digest(token)
        with self._state_lock:
            now = self._clock()
            if now >= self._next_session_expiry:
                self._prune_expired_locked(now)
            expires = self._sessions.get(digest)
            return expires is not None and expires > now

    def logout(self, token: str) -> None:
        """Revoke an active session cookie token."""
        if not token or not token.isascii():
            return
        digest = self._token_digest(token)
        with self._state_lock:
            now = self._clock()
            if now >= self._next_session_expiry:
                self._prune_expired_locked(now)
            if self._sessions.pop(digest, None) is not None:
                self._next_session_expiry = min(
                    self._sessions.values(), default=float("inf")
                )
