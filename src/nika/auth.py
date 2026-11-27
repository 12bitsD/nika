"""Single-user Web/PWA authentication with brute-force lockout and cookies.

Spec / Ownership:
- Stores PBKDF2-HMAC-SHA256 salted password hashes in ~/.nika/auth.json (0600).
- Enforces per-IP sliding-window brute-force lockout (429), HttpOnly session
  cookies with X-Forwarded-Proto HTTPS awareness, and explicit logout.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import tempfile
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from .config import AuthConfig

SESSION_COOKIE_NAME = "nika_session"
_PBKDF2_ITERS = 200_000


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
    except ValueError:
        return False
    actual = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iters
    )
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

    def login(self, client_ip: str, password: str) -> LoginOutcome:
        """Authenticate password with sliding-window per-IP rate limiting."""
        now = self._clock()
        ip_key = client_ip.strip() or "unknown"
        recent = self._recent_failures(ip_key, now)
        if len(recent) >= self._cfg.max_failed_attempts:
            return LoginOutcome(
                ok=False, status_code=429, error="too_many_attempts"
            )
        if not verify_password_hash(password, self._password_hash):
            recent.append(now)
            self._failures[ip_key] = recent
            return LoginOutcome(
                ok=False, status_code=401, error="invalid_credentials"
            )
        self._failures.pop(ip_key, None)
        token = secrets.token_urlsafe(32)
        ttl_s = float(self._cfg.session_ttl_hours) * 3600.0
        self._sessions[token] = now + ttl_s
        return LoginOutcome(ok=True, status_code=200, token=token)

    def verify_token(self, token: str) -> bool:
        """Validate session cookie token and evict expired sessions."""
        if not token:
            return False
        now = self._clock()
        matched_key = next(
            (k for k in tuple(self._sessions) if hmac.compare_digest(k, token)),
            None,
        )
        if matched_key is None:
            return False
        if self._sessions[matched_key] <= now:
            self._sessions.pop(matched_key, None)
            return False
        return True

    def logout(self, token: str) -> None:
        """Revoke an active session cookie token."""
        if not token:
            return
        for key in tuple(self._sessions):
            if hmac.compare_digest(key, token):
                self._sessions.pop(key, None)
                return
