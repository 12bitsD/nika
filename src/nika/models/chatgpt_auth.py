"""Sign in with ChatGPT (open-source app channel) OAuth, tokens, and models.

Spec / Ownership:
- Implements OpenAI's dynamic-agent authorization-code + PKCE flow against
  auth.openai.com, including a loopback callback listener and pasted-URL
  completion for headless/remote deployments.
- Persists credentials atomically to ~/.nika/chatgpt_auth.json (0600) and
  serializes rolling refresh_token rotation with a cross-process file lock.
- Provides ChatGPTResponsesProvider (Responses API with store=false and a
  session-scoped prompt_cache_key) plus live ChatGPT model discovery.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import socket
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
import jwt
from nextloop import (
    CandidateRequest,
    FinishReason,
    ModelResponse,
    OpenAIResponsesProvider,
    ProviderError,
    ToolSpec,
)
from nextloop.adapters._http import AsyncClientOwner
from nextloop.adapters._parameters import build_wire_parameters
from nextloop.adapters._sse import data_events, read_error_text

from nika.error_view import redact_error_text

logger = logging.getLogger(__name__)

OPENAI_ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = f"{OPENAI_ISSUER}/api/accounts/authorize"
TOKEN_URL = f"{OPENAI_ISSUER}/api/accounts/oauth/token"
JWKS_URL = f"{OPENAI_ISSUER}/.well-known/jwks.json"
OIDC_CONFIG_URL = f"{OPENAI_ISSUER}/.well-known/openid-configuration"
DEFAULT_REVOCATION_URL = f"{OPENAI_ISSUER}/api/accounts/oauth/revoke"
OPENAI_API_BASE_URL = "https://api.openai.com/v1"
OPENAI_RESOURCE = "https://api.openai.com/v1"
DYNAMIC_CLIENT_ID = "dynamic_agent_client"
AGENT_NAME_HINT = "Nika"
OAUTH_SCOPES = (
    "openid",
    "profile",
    "email",
    "offline_access",
    "resource.invoke",
    "chatgpt.tokens.use.direct",
)
PLAN_USAGE_SCOPE = "chatgpt.tokens.use.direct"
DEFAULT_CALLBACK_PORT = 1455
REFRESH_SKEW_SECONDS = 120.0
LOGIN_TIMEOUT_SECONDS = 600.0
JWKS_CACHE_TTL_SECONDS = 3600.0
CODEX_DEFAULT_CONTEXT_WINDOW = 272_000
DEFAULT_CALLBACK_TIMEOUT_SECONDS = 5.0

# developers.openai.com/siwc/token-sharing-open-source/preview-limitations
CHATGPT_FORBIDDEN_PARAM_KEYS = frozenset(
    {
        "max_output_tokens",
        "temperature",
        "top_p",
        "top_logprobs",
        "truncation",
        "metadata",
        "user",
        "background",
        "conversation",
        "max_tool_calls",
        "moderation",
        "multi_agent",
        "prompt",
        "prompt_cache_retention",
        "safety_identifier",
        "previous_response_id",
    }
)

_SUBSCRIPTION_ERRORS: dict[str, str] = {
    "subscription_sharing_usage_limit_exceeded": (
        "ChatGPT 套餐共享用量已达上限，请前往 ChatGPT「设置 → 用量」"
        "查看或调整限额后重试。"
    ),
    "subscription_sharing_user_not_eligible": (
        "当前 ChatGPT 账号暂不符合套餐共享调用条件：请在模型设置中"
        "点击「开启套餐授权」补开权限，或确认套餐支持后重试，也可改用 API Key。"
    ),
    "subscription_sharing_unsupported_capability": (
        "当前模型或请求能力暂不被 ChatGPT 套餐通道支持，请切换模型"
        "或改用 API Key。"
    ),
}


class ChatGPTAuthError(ValueError):
    """OAuth or credential failure safe to surface in the settings UI."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "",
        status_code: int = 400,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.retryable = retryable


def translate_chatgpt_error(status_code: int, detail: str) -> str:
    """Map ChatGPT plan-sharing error codes to actionable owner-facing copy."""
    lowered = detail.lower()
    for code, message in _SUBSCRIPTION_ERRORS.items():
        if code in lowered:
            return message
    if status_code == 429 and "usage_limit" in lowered:
        return _SUBSCRIPTION_ERRORS[
            "subscription_sharing_usage_limit_exceeded"
        ]
    if status_code == 401:
        return "ChatGPT 登录凭证已失效，请在模型设置中重新登录 ChatGPT。"
    clean = redact_error_text(detail).strip().replace("\n", " ")[:300]
    return f"ChatGPT 请求失败 (HTTP {status_code})：{clean}"


def _guard_not_symlink(path: Path) -> None:
    if path.is_symlink():
        raise PermissionError(f"Refusing symlink auth target: {path}")


def _atomic_write(path: Path, content: str, *, mode: int = 0o600) -> None:
    _guard_not_symlink(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}-", suffix=".tmp", dir=path.parent
    )
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(content)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def ensure_host_id(home_dir: Path) -> str:
    """Return the persistent non-secret install id (urn:uuid:<uuid4>)."""
    target = Path(home_dir).expanduser() / "chatgpt_host_id"
    _guard_not_symlink(target)
    if target.is_file():
        existing = target.read_text(encoding="utf-8").strip()
        if existing.startswith("urn:uuid:"):
            return existing
    host_id = f"urn:uuid:{uuid.uuid4()}"
    _atomic_write(target, host_id + "\n")
    return host_id


def generate_pkce_pair() -> tuple[str, str]:
    """Generate an RFC 7636 S256 (code_verifier, code_challenge) pair."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _safe_compare(got: str, expected: str) -> bool:
    """Constant-time comparison safe for arbitrary Unicode input."""
    if not got or not expected:
        return False
    return hmac.compare_digest(got.encode("utf-8"), expected.encode("utf-8"))


_T = TypeVar("_T")


async def _await_task_robust(
    task: asyncio.Task[_T], *, on_cancel: Callable[[], None] | None = None
) -> _T:
    """Wait for task completion even across repeated caller cancellations."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if not cancelled and on_cancel is not None:
                on_cancel()
            cancelled = True
    if not task.cancelled():
        _ = task.exception()
    if cancelled or task.cancelled():
        raise asyncio.CancelledError
    return task.result()


class _CrossProcessLock:
    """Non-blocking polled cross-process lock with timeout + cancel support."""

    def __init__(self, path: Path, timeout_seconds: float = 30.0) -> None:
        self._path = path
        self._timeout = timeout_seconds
        self._fd: int | None = None

    @staticmethod
    def _try_lock(fd: int) -> bool:
        if sys.platform == "win32":
            import msvcrt

            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                return False
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    @staticmethod
    def _init_lock_file(fd: int) -> None:
        if os.fstat(fd).st_size == 0:
            # Another process may already hold byte 0 on Windows (WinError 33).
            with suppress(OSError):
                os.write(fd, b"\0")

    def acquire(self, cancel_event: threading.Event | None = None) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + self._timeout
        try:
            if sys.platform == "win32":
                self._init_lock_file(fd)
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise asyncio.CancelledError
                if self._try_lock(fd):
                    if cancel_event is not None and cancel_event.is_set():
                        self._unlock_fd(fd)
                        raise asyncio.CancelledError
                    self._fd = fd
                    return
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for auth lock")
                time.sleep(0.05)
        except BaseException:
            os.close(fd)
            raise

    @staticmethod
    def _unlock_fd(fd: int) -> None:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)

    def release(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            self._unlock_fd(fd)
        finally:
            os.close(fd)


@dataclass(frozen=True)
class ChatGPTCredentials:
    """Persisted ChatGPT OAuth credential bundle."""

    email: str = ""
    subject: str = ""
    issuer: str = OPENAI_ISSUER
    client_id: str = ""
    id_token: str = field(default="", repr=False)
    access_token: str = field(default="", repr=False)
    refresh_token: str = field(default="", repr=False)
    scopes: tuple[str, ...] = ()
    expires_at: float = 0.0
    saved_at: float = 0.0

    @property
    def plan_usage_enabled(self) -> bool:
        return PLAN_USAGE_SCOPE in self.scopes

    def to_dict(self) -> dict[str, Any]:
        return {
            "email": self.email,
            "subject": self.subject,
            "issuer": self.issuer,
            "client_id": self.client_id,
            "id_token": self.id_token,
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "scopes": list(self.scopes),
            "expires_at": self.expires_at,
            "saved_at": self.saved_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ChatGPTCredentials:
        raw_scopes = raw.get("scopes") or ()
        if isinstance(raw_scopes, str):
            scopes = tuple(s for s in raw_scopes.split() if s)
        else:
            scopes = tuple(str(s) for s in raw_scopes if str(s))
        return cls(
            email=str(raw.get("email", "")),
            subject=str(raw.get("subject", "")),
            issuer=str(raw.get("issuer", OPENAI_ISSUER)),
            client_id=str(raw.get("client_id", "")),
            id_token=str(raw.get("id_token", "")),
            access_token=str(raw.get("access_token", "")),
            refresh_token=str(raw.get("refresh_token", "")),
            scopes=scopes,
            expires_at=float(raw.get("expires_at", 0.0)),
            saved_at=float(raw.get("saved_at", 0.0)),
        )


def _parse_scopes(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        return tuple(dict.fromkeys(s for s in raw.split() if s))
    if isinstance(raw, list):
        return tuple(dict.fromkeys(str(s) for s in raw if str(s)))
    return ()


class ChatGPTAuthStore:
    """File-backed ChatGPT credential store with serialized auto-refresh."""

    _MEM_CACHE: dict[str, ChatGPTCredentials] = {}
    _GENERATIONS: dict[str, int] = {}
    _MEM_LOCK = threading.RLock()

    def __init__(
        self,
        home_dir: Path | None = None,
        *,
        auth_path: Path | None = None,
        client_factory: Callable[..., httpx.AsyncClient] = httpx.AsyncClient,
        clock: Callable[[], float] = time.time,
    ) -> None:
        resolved_home = Path(home_dir or "~/.nika").expanduser()
        self.home_dir = (
            auth_path.expanduser().parent
            if auth_path is not None
            else resolved_home
        )
        self.path = (
            auth_path.expanduser()
            if auth_path is not None
            else resolved_home / "chatgpt_auth.json"
        )
        self._client_factory = client_factory
        self._clock = clock
        self._refresh_lock = asyncio.Lock()
        self._jwks_cache: tuple[float, dict[str, Any]] | None = None

    def _cache_key(self) -> str:
        return str(self.path.resolve())

    def _remember(self, creds: ChatGPTCredentials) -> None:
        with self._MEM_LOCK:
            self._MEM_CACHE[self._cache_key()] = creds

    def _cached(self) -> ChatGPTCredentials | None:
        with self._MEM_LOCK:
            return self._MEM_CACHE.get(self._cache_key())

    def _generation(self) -> int:
        with self._MEM_LOCK:
            return self._GENERATIONS.get(self._cache_key(), 0)

    def load(self) -> ChatGPTCredentials | None:
        _guard_not_symlink(self.path)
        cached = self._cached()
        try:
            if not self.path.is_file():
                return None
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except OSError:
            # Transient read failure: prefer newer in-memory creds if present.
            return cached
        if not isinstance(raw, Mapping) or not raw.get("access_token"):
            return cached
        disk = ChatGPTCredentials.from_dict(raw)
        if cached is not None and cached.saved_at > disk.saved_at:
            # A previous refresh updated memory but could not flush to disk.
            return cached
        self._remember(disk)
        return disk

    def save(self, creds: ChatGPTCredentials) -> None:
        _atomic_write(
            self.path,
            json.dumps(creds.to_dict(), ensure_ascii=False, indent=2) + "\n",
        )
        self._remember(creds)

    def clear(self) -> None:
        _guard_not_symlink(self.path)
        self.path.unlink(missing_ok=True)
        with self._MEM_LOCK:
            key = self._cache_key()
            self._MEM_CACHE.pop(key, None)
            self._GENERATIONS[key] = self._GENERATIONS.get(key, 0) + 1

    @asynccontextmanager
    async def _locked(self) -> AsyncIterator[None]:
        """Hold the cross-process lock without leaking FDs on cancellation."""
        lock = _CrossProcessLock(self.path.with_suffix(".lock"))
        cancel_event = threading.Event()
        acquire_task = asyncio.create_task(
            asyncio.to_thread(lock.acquire, cancel_event)
        )
        try:
            await _await_task_robust(acquire_task, on_cancel=cancel_event.set)
        except TimeoutError as exc:
            raise ChatGPTAuthError(
                "等待 ChatGPT 凭据锁超时，请稍后重试。",
                code="lock_timeout",
                status_code=503,
                retryable=True,
            ) from exc
        except BaseException:
            if (
                acquire_task.done()
                and not acquire_task.cancelled()
                and acquire_task.exception() is None
            ):
                lock.release()
            raise
        try:
            yield
        finally:
            lock.release()

    async def _discover_revocation_endpoint(self) -> str:
        try:
            async with self._client_factory(timeout=10.0) as client:
                resp = await client.get(OIDC_CONFIG_URL)
            if resp.status_code < 400:
                endpoint = str(
                    resp.json().get("revocation_endpoint") or ""
                ).strip()
                if endpoint.startswith("https://"):
                    return endpoint
        except (httpx.HTTPError, ValueError):
            pass
        return DEFAULT_REVOCATION_URL

    async def revoke_and_clear(self) -> dict[str, Any]:
        """Best-effort remote refresh_token revocation under the auth lock,
        always clearing local credentials afterwards."""
        async with self._refresh_lock, self._locked():
            creds = self.load()
            confirmed = True
            message = ""
            if creds is not None and creds.refresh_token:
                confirmed = await self._revoke_remote(creds)
                if not confirmed:
                    message = (
                        "已清除本机登录凭据，但未能确认远端授权已吊销；"
                        "如有需要可在 ChatGPT「设置 → 安全」中手动断开应用。"
                    )
            self.clear()
            return {
                "revocation_confirmed": confirmed,
                "message": message,
            }

    async def _revoke_remote(self, creds: ChatGPTCredentials) -> bool:
        endpoint = await self._discover_revocation_endpoint()
        try:
            async with self._client_factory(timeout=15.0) as client:
                resp = await client.post(
                    endpoint,
                    data={
                        "token": creds.refresh_token,
                        "token_type_hint": "refresh_token",
                        "client_id": creds.client_id,
                    },
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded"
                    },
                )
        except httpx.HTTPError as exc:
            logger.warning("ChatGPT token revocation network error: %s", exc)
            return False
        if resp.status_code >= 400:
            logger.warning(
                "ChatGPT token revocation returned HTTP %s", resp.status_code
            )
            return False
        return True

    def has_credentials(self) -> bool:
        try:
            return self.load() is not None
        except (OSError, ValueError):
            return False

    def status(self) -> dict[str, Any]:
        creds = self.load()
        if creds is None:
            return {
                "connected": False,
                "email": "",
                "plan_usage_enabled": False,
                "scopes": [],
                "expires_at": 0.0,
            }
        return {
            "connected": True,
            "email": creds.email,
            "plan_usage_enabled": creds.plan_usage_enabled,
            "scopes": list(creds.scopes),
            "expires_at": creds.expires_at,
        }

    def _is_fresh(self, creds: ChatGPTCredentials) -> bool:
        return (
            bool(creds.access_token)
            and creds.expires_at - self._clock() > REFRESH_SKEW_SECONDS
        )

    def _require_disk_credentials(self) -> ChatGPTCredentials:
        disk = self.load()
        if disk is None:
            raise ChatGPTAuthError(
                "尚未登录 ChatGPT，请先在模型设置中登录。",
                code="not_connected",
                status_code=401,
            )
        return disk

    async def _refresh_and_persist(
        self, current: ChatGPTCredentials
    ) -> ChatGPTCredentials:
        """Complete refresh -> memory update -> atomic write even if cancelled."""
        generation = self._generation()
        persist_task = asyncio.create_task(
            self._refresh_write(current, generation)
        )
        return await _await_task_robust(persist_task)

    async def _refresh_write(
        self, current: ChatGPTCredentials, generation: int
    ) -> ChatGPTCredentials:
        refreshed = await self._request_refresh(current)
        if self._generation() != generation:
            raise ChatGPTAuthError(
                "ChatGPT 登录已在刷新期间被清除，请重新登录。",
                code="not_connected",
                status_code=401,
            )
        self._remember(refreshed)
        try:
            self.save(refreshed)
        except OSError as exc:
            logger.warning(
                "Could not persist refreshed ChatGPT credentials (%s); "
                "using in-memory copy to avoid replaying old refresh_token",
                exc,
            )
        return refreshed

    async def get_valid_access_token(self) -> str:
        """Return a fresh access token, refreshing under a file lock if due."""
        cached = self._cached()
        if (
            cached is not None
            and self._is_fresh(cached)
            and not self.path.is_symlink()
            and self.path.is_file()
        ):
            return cached.access_token
        creds = self._require_disk_credentials()
        if self._is_fresh(creds):
            return creds.access_token
        if not creds.refresh_token:
            raise ChatGPTAuthError(
                "ChatGPT 登录已过期，请重新登录。",
                code="refresh_missing",
                status_code=401,
            )
        async with self._refresh_lock:
            current = self._require_disk_credentials()
            if self._is_fresh(current):
                return current.access_token
            async with self._locked():
                # Another process may have rotated the single-use refresh
                # token (or logged out) while we waited on the lock.
                disk = self._require_disk_credentials()
                if disk.refresh_token != current.refresh_token:
                    if self._is_fresh(disk) or not disk.refresh_token:
                        return disk.access_token
                    current = disk
                if not current.refresh_token:
                    raise ChatGPTAuthError(
                        "ChatGPT 登录已过期，请重新登录。",
                        code="refresh_missing",
                        status_code=401,
                    )
                refreshed = await self._refresh_and_persist(current)
                return refreshed.access_token

    async def force_refresh_access_token(
        self, rejected_access_token: str
    ) -> str:
        """Refresh after a 401 on rejected_access_token, at most once per token."""
        async with self._refresh_lock, self._locked():
            disk = self._require_disk_credentials()
            if (
                rejected_access_token
                and disk.access_token != rejected_access_token
                and self._is_fresh(disk)
            ):
                return disk.access_token
            if not disk.refresh_token:
                raise ChatGPTAuthError(
                    "ChatGPT 登录已失效，请在模型设置中重新登录。",
                    code="refresh_missing",
                    status_code=401,
                )
            refreshed = await self._refresh_and_persist(disk)
            return refreshed.access_token

    async def _request_refresh(
        self, creds: ChatGPTCredentials
    ) -> ChatGPTCredentials:
        payload = {
            "grant_type": "refresh_token",
            "client_id": creds.client_id,
            "refresh_token": creds.refresh_token,
            "resource": OPENAI_RESOURCE,
        }
        data = await self._post_token_form(payload)
        now = self._clock()
        expires_in = float(data.get("expires_in", 3600))
        scopes = _parse_scopes(data.get("scope")) or creds.scopes
        id_token = str(data.get("id_token") or creds.id_token)
        email, subject = creds.email, creds.subject
        if data.get("id_token") and creds.client_id:
            try:
                claims = await self.verify_id_token(
                    id_token, audience=creds.client_id
                )
                email = str(claims.get("email") or email)
                subject = str(claims.get("sub") or subject)
            except ChatGPTAuthError:
                logger.warning("Could not re-verify rotated ID token claims")
        return ChatGPTCredentials(
            email=email,
            subject=subject,
            issuer=creds.issuer or OPENAI_ISSUER,
            client_id=creds.client_id,
            id_token=id_token,
            access_token=str(data.get("access_token", "")),
            refresh_token=str(
                data.get("refresh_token") or creds.refresh_token
            ),
            scopes=scopes,
            expires_at=now + expires_in,
            saved_at=now,
        )

    async def _post_token_form(
        self, payload: Mapping[str, str]
    ) -> dict[str, Any]:
        try:
            async with self._client_factory(timeout=30.0) as client:
                resp = await client.post(
                    TOKEN_URL,
                    data=dict(payload),
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded"
                    },
                )
        except httpx.HTTPError as exc:
            raise ChatGPTAuthError(
                f"无法连接 OpenAI 授权服务：{exc}",
                code="network_error",
                status_code=502,
                retryable=True,
            ) from exc
        if resp.status_code >= 400:
            detail = resp.text
            code = ""
            with suppress(ValueError):
                err_obj = resp.json().get("error") or {}
                if isinstance(err_obj, Mapping):
                    code = str(
                        err_obj.get("code") or err_obj.get("type") or ""
                    )
            transient = resp.status_code == 429 or resp.status_code >= 500
            if resp.status_code in (400, 401) and (
                "refresh_token" in payload
            ):
                raise ChatGPTAuthError(
                    "ChatGPT 登录授权已失效，请重新登录 ChatGPT。",
                    code=code or "invalid_grant",
                    status_code=401,
                )
            raise ChatGPTAuthError(
                translate_chatgpt_error(resp.status_code, detail),
                code=code,
                status_code=resp.status_code,
                retryable=transient,
            )
        data: dict[str, Any] = resp.json()
        if not data.get("access_token"):
            raise ChatGPTAuthError(
                "OpenAI 授权服务未返回有效的访问令牌。",
                code="invalid_token_response",
                status_code=502,
            )
        return data

    async def _get_jwks(self) -> dict[str, Any]:
        cached = self._jwks_cache
        now = time.monotonic()
        if cached is not None and now - cached[0] < JWKS_CACHE_TTL_SECONDS:
            return cached[1]
        try:
            async with self._client_factory(timeout=15.0) as client:
                resp = await client.get(JWKS_URL)
        except httpx.HTTPError as exc:
            raise ChatGPTAuthError(
                f"无法获取 OpenAI JWKS 公钥：{exc}",
                code="jwks_network_error",
                status_code=502,
            ) from exc
        if resp.status_code >= 400:
            raise ChatGPTAuthError(
                f"获取 OpenAI JWKS 公钥失败 (HTTP {resp.status_code})。",
                code="jwks_http_error",
                status_code=502,
            )
        data: dict[str, Any] = resp.json()
        self._jwks_cache = (now, data)
        return data

    async def verify_id_token(
        self,
        id_token: str,
        *,
        audience: str,
        nonce: str | None = None,
    ) -> dict[str, Any]:
        """Verify RS256 signature, issuer, audience, expiry, and nonce."""
        if not id_token:
            raise ChatGPTAuthError(
                "授权响应缺少 ID token。", code="missing_id_token"
            )
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError as exc:
            raise ChatGPTAuthError(
                "ID token 格式无效。", code="invalid_id_token"
            ) from exc
        if header.get("alg") != "RS256":
            raise ChatGPTAuthError(
                "ID token 签名算法不受支持（要求 RS256）。",
                code="invalid_id_token_alg",
            )
        kid = str(header.get("kid") or "")
        signing_key: Any = None
        for attempt in range(2):
            jwks_data = await self._get_jwks()
            key_set = jwt.PyJWKSet.from_dict(jwks_data)
            signing_key = next(
                (k for k in key_set.keys if k.key_id == kid), None
            )
            if signing_key is None and len(key_set.keys) == 1 and not kid:
                signing_key = key_set.keys[0]
            if signing_key is not None:
                break
            if attempt == 0:
                # Key rotation: unknown kid forces one fresh JWKS fetch.
                self._jwks_cache = None
        if signing_key is None:
            raise ChatGPTAuthError(
                "未找到匹配的 OpenAI JWKS 签名公钥。",
                code="jwks_key_not_found",
            )
        try:
            claims: dict[str, Any] = jwt.decode(
                id_token,
                key=signing_key.key,
                algorithms=["RS256"],
                audience=audience,
                issuer=OPENAI_ISSUER,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise ChatGPTAuthError(
                f"ID token 校验失败：{exc}", code="id_token_verification_failed"
            ) from exc
        if nonce is not None and not _safe_compare(
            str(claims.get("nonce") or ""), nonce
        ):
            raise ChatGPTAuthError(
                "ID token nonce 校验失败，请重新发起登录。",
                code="nonce_mismatch",
            )
        return claims


def _bind_loopback_socket(preferred_port: int) -> socket.socket:
    last_error: OSError | None = None
    for port in (preferred_port, 0):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    raise ChatGPTAuthError(
        f"无法绑定本地回调端口：{last_error}", code="callback_bind_failed"
    )


_CALLBACK_HTML = (
    "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
    "<title>Nika · ChatGPT 登录</title>"
    "<body style='font-family:system-ui,sans-serif;padding:48px;"
    "max-width:520px;margin:0 auto;line-height:1.6'>"
    "<h2>{title}</h2><p>{body}</p></body></html>"
)


class ChatGPTLoginManager:
    """Single-flight OAuth login state machine with loopback + pasted URL."""

    def __init__(
        self,
        store: ChatGPTAuthStore,
        *,
        on_authenticated: Callable[[], Any] | None = None,
    ) -> None:
        self._store = store
        self._on_authenticated = on_authenticated
        self._op_lock = asyncio.Lock()
        self._status = "idle"
        self._error = ""
        self._state = ""
        self._nonce = ""
        self._verifier = ""
        self._redirect_uri = ""
        self._authorize_url = ""
        self._server: asyncio.AbstractServer | None = None
        self._waiter: asyncio.Task[None] | None = None
        self._callback_future: asyncio.Future[dict[str, str]] | None = None
        self._done_future: asyncio.Future[dict[str, Any]] | None = None

    @property
    def store(self) -> ChatGPTAuthStore:
        return self._store

    def snapshot(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"status": self._status}
        if self._error:
            payload["error"] = self._error
        creds = self._store.load()
        if creds is not None:
            payload["email"] = creds.email
            payload["plan_usage_enabled"] = creds.plan_usage_enabled
        return payload

    def build_authorize_url(
        self,
        *,
        redirect_uri: str,
        state: str,
        nonce: str,
        code_challenge: str,
        force_consent: bool = False,
    ) -> str:
        saved = self._store.load()
        params: dict[str, str] = {
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": " ".join(OAUTH_SCOPES),
            "resource": OPENAI_RESOURCE,
            "state": state,
            "nonce": nonce,
            "code_challenge_method": "S256",
            "code_challenge": code_challenge,
            "ext_agent_host_id": ensure_host_id(self._store.home_dir),
        }
        if saved is not None and saved.client_id:
            params["client_id"] = saved.client_id
            if saved.id_token:
                params["id_token_hint"] = saved.id_token
            if saved.email:
                params["login_hint"] = saved.email
        else:
            params["client_id"] = DYNAMIC_CLIENT_ID
            params["agent_name_hint"] = AGENT_NAME_HINT
        if force_consent:
            params["prompt"] = "consent"
        return f"{AUTHORIZE_URL}?{urlencode(params)}"

    async def start(
        self,
        *,
        force_consent: bool = False,
        preferred_port: int = DEFAULT_CALLBACK_PORT,
    ) -> dict[str, str]:
        async with self._op_lock:
            if self._status == "waiting" and self._authorize_url:
                return {
                    "authorize_url": self._authorize_url,
                    "redirect_uri": self._redirect_uri,
                }
            await self._cancel_locked()
            sock = _bind_loopback_socket(preferred_port)
            port = int(sock.getsockname()[1])
            self._redirect_uri = f"http://127.0.0.1:{port}/auth/callback"
            self._state = secrets.token_urlsafe(32)
            self._nonce = secrets.token_urlsafe(32)
            self._verifier, challenge = generate_pkce_pair()
            self._authorize_url = self.build_authorize_url(
                redirect_uri=self._redirect_uri,
                state=self._state,
                nonce=self._nonce,
                code_challenge=challenge,
                force_consent=force_consent,
            )
            loop = asyncio.get_running_loop()
            self._callback_future = loop.create_future()
            self._done_future = loop.create_future()
            self._status = "waiting"
            self._error = ""
            try:
                self._server = await asyncio.start_server(
                    self._handle_connection, sock=sock
                )
            except BaseException:
                sock.close()
                self._status = "error"
                self._error = "无法启动本地登录回调监听。"
                raise
            self._waiter = asyncio.create_task(self._wait_for_callback())
            return {
                "authorize_url": self._authorize_url,
                "redirect_uri": self._redirect_uri,
            }

    async def cancel(self, *, reset_status: bool = False) -> None:
        async with self._op_lock:
            await self._cancel_locked(reset_status=reset_status)

    async def _cancel_locked(self, *, reset_status: bool = False) -> None:
        waiter = self._waiter
        self._waiter = None
        if waiter is not None and not waiter.done():
            waiter.cancel()
            with suppress(asyncio.CancelledError):
                await waiter
        await self._close_server()
        if reset_status or self._status == "waiting":
            self._status = "idle"
            self._error = ""
            self._authorize_url = ""

    async def complete_callback_url(self, callback_url: str) -> dict[str, Any]:
        """Finish a pending login from a pasted redirect URL (headless mode)."""
        async with self._op_lock:
            if self._status != "waiting" or self._done_future is None:
                raise ChatGPTAuthError(
                    "当前没有等待中的 ChatGPT 登录，请先点击登录。",
                    code="no_pending_login",
                )
            done_future = self._done_future
            raw = callback_url.strip()
            if not raw:
                raise ChatGPTAuthError(
                    "请粘贴完整的回调 URL。", code="empty_url"
                )
            if "?" not in raw and "code=" in raw:
                raw = f"{self._redirect_uri}?{raw.lstrip('?')}"
            parsed = urlsplit(raw)
            if parsed.scheme not in ("http", "https"):
                raise ChatGPTAuthError(
                    "回调 URL 格式无效，请粘贴浏览器地址栏中的完整链接。",
                    code="invalid_callback_url",
                )
            params = {k: v for k, v in parse_qsl(parsed.query)}
            if not params:
                raise ChatGPTAuthError(
                    "回调 URL 中缺少授权参数。", code="invalid_callback_url"
                )
            if not _safe_compare(params.get("state", ""), self._state):
                raise ChatGPTAuthError(
                    "OAuth state 校验失败，请重新发起登录。",
                    code="state_mismatch",
                )
            self._deliver_params(params)
        return await asyncio.shield(done_future)

    def _deliver_params(self, params: dict[str, str]) -> None:
        fut = self._callback_future
        if fut is not None and not fut.done():
            fut.set_result(params)

    def _settle_done(self, result: dict[str, Any]) -> None:
        fut = self._done_future
        if fut is not None and not fut.done():
            fut.set_result(result)

    async def _wait_for_callback(self) -> None:
        fut = self._callback_future
        assert fut is not None
        try:
            params = await asyncio.wait_for(fut, timeout=LOGIN_TIMEOUT_SECONDS)
            result = await self._finish(params)
            self._settle_done(result)
        except asyncio.CancelledError:
            self._settle_done(
                {"ok": False, "status": "idle", "error": "登录已取消。"}
            )
            raise
        except TimeoutError:
            self._status = "error"
            self._error = "等待 ChatGPT 授权回调超时，请重新发起登录。"
            self._settle_done(
                {"ok": False, "status": "error", "error": self._error}
            )
        except ChatGPTAuthError as exc:
            self._status = "error"
            self._error = str(exc)
            self._settle_done(
                {"ok": False, "status": "error", "error": str(exc)}
            )
        except Exception as exc:
            logger.exception("Unexpected error finishing ChatGPT login")
            self._status = "error"
            self._error = f"完成 ChatGPT 登录时出错：{exc}"
            self._settle_done(
                {"ok": False, "status": "error", "error": self._error}
            )
        finally:
            await self._close_server()

    async def _finish(self, params: Mapping[str, str]) -> dict[str, Any]:
        expected_state = self._state
        nonce = self._nonce
        verifier = self._verifier
        redirect_uri = self._redirect_uri
        got_state = params.get("state", "")
        if not _safe_compare(got_state, expected_state):
            raise ChatGPTAuthError(
                "OAuth state 校验失败，请重新发起登录。",
                code="state_mismatch",
            )
        err = params.get("error", "")
        if err:
            desc = params.get("error_description", "")
            if err == "access_denied":
                raise ChatGPTAuthError(
                    "你取消了 ChatGPT 授权。", code="access_denied"
                )
            raise ChatGPTAuthError(
                f"ChatGPT 授权失败：{err} {desc}".strip(), code=err
            )
        code = params.get("code", "").strip()
        if not code:
            raise ChatGPTAuthError(
                "授权回调中缺少 code 参数。", code="missing_code"
            )
        saved = self._store.load()
        callback_client_id = params.get("client_id", "").strip()
        saved_client_id = saved.client_id.strip() if saved is not None else ""
        if saved_client_id:
            if callback_client_id and not _safe_compare(
                callback_client_id, saved_client_id
            ):
                raise ChatGPTAuthError(
                    "回调返回的 client_id 与当前已保存连接不一致；"
                    "请先断开连接后重新登录。",
                    code="client_id_mismatch",
                )
            issued_client_id = saved_client_id
        else:
            if not callback_client_id:
                raise ChatGPTAuthError(
                    "授权回调缺少已签发的 client_id，请重新发起登录。",
                    code="missing_client_id",
                )
            issued_client_id = callback_client_id
        token_data = await self._store._post_token_form(
            {
                "grant_type": "authorization_code",
                "client_id": issued_client_id,
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": redirect_uri,
                "resource": OPENAI_RESOURCE,
            }
        )
        id_token = str(token_data.get("id_token") or "")
        claims = await self._store.verify_id_token(
            id_token, audience=issued_client_id, nonce=nonce
        )
        new_subject = str(claims.get("sub") or "")
        if (
            saved is not None
            and saved.subject
            and new_subject
            and not _safe_compare(new_subject, saved.subject)
        ):
            raise ChatGPTAuthError(
                "本次登录的 ChatGPT 账号与当前已连接账号不一致；"
                "如需切换账号，请先断开当前连接后再登录。",
                code="account_mismatch",
            )
        scopes = (
            _parse_scopes(token_data.get("scope"))
            or _parse_scopes(params.get("scope"))
            or _parse_scopes(claims.get("scope"))
        )
        now = self._store._clock()
        creds = ChatGPTCredentials(
            email=str(claims.get("email") or ""),
            subject=str(claims.get("sub") or ""),
            issuer=str(claims.get("iss") or OPENAI_ISSUER),
            client_id=issued_client_id,
            id_token=id_token,
            access_token=str(token_data["access_token"]),
            refresh_token=str(token_data.get("refresh_token") or ""),
            scopes=scopes,
            expires_at=now + float(token_data.get("expires_in", 3600)),
            saved_at=now,
        )
        self._store.save(creds)
        if self._on_authenticated is not None:
            await self._on_authenticated()
        self._status = "connected"
        self._error = ""
        return {
            "ok": True,
            "status": "connected",
            "email": creds.email,
            "plan_usage_enabled": creds.plan_usage_enabled,
            "scopes": list(creds.scopes),
        }

    async def _close_server(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            await server.wait_closed()

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        status_line = "200 OK"
        title = "已收到 ChatGPT 授权"
        body = "正在完成登录，你现在可以关闭此页面并返回 Nika。"
        try:
            raw_head = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"),
                timeout=DEFAULT_CALLBACK_TIMEOUT_SECONDS,
            )
            if len(raw_head) <= 16_384:
                request_line = (
                    raw_head.split(b"\r\n", 1)[0].decode("latin-1")
                )
                parts = request_line.split(" ")
                if len(parts) >= 2:
                    parsed = urlsplit(parts[1])
                    if parsed.path == "/auth/callback":
                        params = dict(parse_qsl(parsed.query))
                        got_state = params.get("state", "")
                        if not _safe_compare(got_state, self._state):
                            status_line = "400 Bad Request"
                            title = "OAuth state 校验失败"
                            body = (
                                "链接缺少或带有过期的 state 参数，请返回 Nika "
                                "重新发起登录（当前等待中的授权未被中断）。"
                            )
                        else:
                            self._deliver_params(params)
                            if params.get("error"):
                                title = "ChatGPT 授权未完成"
                                body = "授权被取消或失败，请返回 Nika 查看详情。"
                    else:
                        status_line = "404 Not Found"
                        title = "页面不存在"
                        body = "请返回 Nika。"
        except (TimeoutError, asyncio.IncompleteReadError):
            status_line = "400 Bad Request"
            title = "请求无效"
            body = "请返回 Nika 重试。"
        page = _CALLBACK_HTML.format(
            title=html.escape(title), body=html.escape(body)
        ).encode("utf-8")
        writer.write(
            f"HTTP/1.1 {status_line}\r\n"
            "Content-Type: text/html; charset=utf-8\r\n"
            f"Content-Length: {len(page)}\r\n"
            "Connection: close\r\n\r\n".encode("latin-1") + page
        )
        try:
            await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()


@dataclass(frozen=True)
class RemoteModelDetail:
    """Normalized remote model entry for the model picker."""

    id: str
    display_name: str
    context_window: int = CODEX_DEFAULT_CONTEXT_WINDOW
    vision: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "display_name": self.display_name,
            "context_window": self.context_window,
            "vision": self.vision,
        }


def _model_context_window(slug: str, raw: Mapping[str, Any]) -> int:
    reported = 0
    for key in ("context_window", "context_length", "max_context_tokens"):
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            reported = val
            break
    if "codex" in slug.lower():
        return max(CODEX_DEFAULT_CONTEXT_WINDOW, reported)
    return reported or CODEX_DEFAULT_CONTEXT_WINDOW


def _model_supports_vision(slug: str, raw: Mapping[str, Any]) -> bool:
    if isinstance(raw.get("vision"), bool):
        return bool(raw["vision"])
    caps = raw.get("capabilities")
    if isinstance(caps, Mapping) and isinstance(caps.get("vision"), bool):
        return bool(caps["vision"])
    modalities = raw.get("input_modalities") or raw.get("modalities")
    if isinstance(modalities, list) and modalities:
        return any("image" in str(m).lower() for m in modalities)
    low = slug.lower()
    return not any(
        bad in low for bad in ("embedding", "whisper", "tts", "transcribe")
    )


def parse_chatgpt_models(payload: Mapping[str, Any]) -> list[RemoteModelDetail]:
    """Parse ChatGPT's models payload (models[] with visibility, or data[])."""
    out: dict[str, RemoteModelDetail] = {}
    raw_models = payload.get("models")
    if isinstance(raw_models, list):
        for item in raw_models:
            if not isinstance(item, Mapping):
                continue
            visibility = str(item.get("visibility") or "list")
            if visibility != "list":
                continue
            slug = str(item.get("slug") or item.get("id") or "").strip()
            if not slug:
                continue
            out[slug] = RemoteModelDetail(
                id=slug,
                display_name=str(item.get("display_name") or slug),
                context_window=_model_context_window(slug, item),
                vision=_model_supports_vision(slug, item),
            )
    if not out:
        raw_data = payload.get("data")
        if isinstance(raw_data, list):
            for item in raw_data:
                if not isinstance(item, Mapping):
                    continue
                slug = str(item.get("id") or "").strip()
                if not slug:
                    continue
                out[slug] = RemoteModelDetail(
                    id=slug,
                    display_name=str(item.get("display_name") or slug),
                    context_window=_model_context_window(slug, item),
                    vision=_model_supports_vision(slug, item),
                )
    return [out[k] for k in sorted(out)]


async def fetch_chatgpt_models(
    store: ChatGPTAuthStore,
    *,
    base_url: str = OPENAI_API_BASE_URL,
) -> list[RemoteModelDetail]:
    """List models available to the signed-in ChatGPT account."""
    token = await store.get_valid_access_token()
    url = base_url.rstrip("/").removesuffix("/responses") + "/models"
    try:
        async with store._client_factory(timeout=20.0) as client:
            resp = await client.get(
                url, headers={"Authorization": f"Bearer {token}"}
            )
    except httpx.HTTPError as exc:
        raise ChatGPTAuthError(
            f"无法连接 OpenAI 模型列表接口：{exc}",
            code="models_network_error",
            status_code=502,
        ) from exc
    if resp.status_code >= 400:
        raise ChatGPTAuthError(
            translate_chatgpt_error(resp.status_code, resp.text),
            status_code=resp.status_code,
        )
    payload = resp.json()
    if not isinstance(payload, Mapping):
        return []
    return parse_chatgpt_models(payload)


class _StoreClientOwner(AsyncClientOwner):
    """Lazily build the inference client via the auth store's factory."""

    def __init__(self, store: ChatGPTAuthStore, timeout_seconds: float) -> None:
        super().__init__(None, timeout_seconds)
        self._store = store

    async def client(self) -> httpx.AsyncClient:
        if self._external is not None:
            return self._external
        if self._owned is None:
            async with self._lock:
                if self._owned is None:
                    self._owned = self._store._client_factory(
                        timeout=self._timeout_seconds
                    )
        return self._owned


def strip_chatgpt_forbidden_params(
    params: Mapping[str, Any],
) -> dict[str, Any]:
    """Drop parameters rejected by the ChatGPT plan-sharing Responses route."""
    return {
        k: v for k, v in params.items() if k not in CHATGPT_FORBIDDEN_PARAM_KEYS
    }


def _system_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, Mapping) and part.get("text"):
                parts.append(str(part["text"]))
        return "\n".join(parts)
    return ""


def prepare_chatgpt_body(body: Mapping[str, Any]) -> dict[str, Any]:
    """Move system input items to top-level instructions and strip limits."""
    out = strip_chatgpt_forbidden_params(body)
    raw_input = out.get("input")
    if isinstance(raw_input, list):
        kept: list[Any] = []
        sys_texts: list[str] = []
        existing = str(out.get("instructions") or "").strip()
        if existing:
            sys_texts.append(existing)
        for item in raw_input:
            if isinstance(item, Mapping) and item.get("role") == "system":
                text = _system_text(item.get("content")).strip()
                if text:
                    sys_texts.append(text)
                continue
            kept.append(item)
        out["input"] = kept
        if sys_texts:
            out["instructions"] = "\n\n".join(sys_texts)
    out["store"] = False
    out["stream"] = True
    return out


async def stream_responses_body(
    client: httpx.AsyncClient,
    url: str,
    body: Mapping[str, Any],
    headers: Mapping[str, str],
    *,
    cancel: asyncio.Event,
    emit: Callable[[Mapping[str, Any]], None] | None = None,
    json_fallback: Callable[[Any], ModelResponse] | None = None,
) -> ModelResponse:
    """Stream an OpenAI Responses request body, reconciling deltas + final."""
    content_parts: list[str] = []
    refusal_parts: list[str] = []
    reasoning_parts: list[str] = []
    calls: dict[str, dict[str, Any]] = {}
    index_map: dict[int, str] = {}
    finish_reason: FinishReason | None = None
    usage: Any = None
    done = False

    def has_partial() -> bool:
        return bool(
            content_parts
            or refusal_parts
            or calls
            or reasoning_parts
        )

    try:
        async with client.stream(
            "POST", url, json=dict(body), headers=dict(headers)
        ) as response:
            if response.status_code >= 400:
                error_text = await read_error_text(response)
                raise ProviderError(
                    f"OpenAI HTTP {response.status_code}: {error_text}",
                    retryable=response.status_code in (408, 409, 429)
                    or response.status_code >= 500,
                    code=str(response.status_code),
                    retry_after_seconds=(
                        OpenAIResponsesProvider.parse_retry_after(
                            response.headers
                        )
                    ),
                )
            ctype = response.headers.get("content-type", "").lower()
            if json_fallback is not None and "text/event-stream" not in ctype:
                raw_json = json.loads((await response.aread()).decode("utf-8"))
                return json_fallback(raw_json)
            async for event, data in data_events(response):
                if cancel.is_set():
                    return ModelResponse(
                        content="".join(content_parts),
                        refusal="".join(refusal_parts) or None,
                        tool_calls=OpenAIResponsesProvider._tool_calls(calls),
                        finish_reason=FinishReason.CANCELLED,
                    )
                if event in ("error", "response.failed"):
                    raise ProviderError(
                        f"OpenAI Responses stream error: {data}",
                        retryable=not has_partial(),
                        partial_output=has_partial(),
                    )
                if data == "[DONE]":
                    break
                if not event.startswith("response."):
                    continue
                payload = json.loads(data)
                if not isinstance(payload, Mapping):
                    raise ValueError(
                        f"unexpected Responses event payload: {type(payload).__name__}"
                    )
                usage = OpenAIResponsesProvider._usage_from_event(payload) or usage
                out_idx = OpenAIResponsesProvider._output_index(payload)
                if event == "response.output_item.added":
                    item = payload.get("item")
                    if (
                        isinstance(item, Mapping)
                        and item.get("type") == "function_call"
                    ):
                        call = OpenAIResponsesProvider._ensure_call(
                            calls, index_map, out_idx, item
                        )
                        if emit is not None and call["name"]:
                            emit(
                                {
                                    "channel": "tool_call",
                                    "index": call["index"],
                                    "call_id": call["id"],
                                    "name_delta": call["name"],
                                }
                            )
                elif event == "response.output_text.delta":
                    text = str(payload.get("delta") or "")
                    if text:
                        content_parts.append(text)
                        if emit is not None:
                            emit({"channel": "content", "delta": text})
                elif event == "response.refusal.delta":
                    text = str(payload.get("delta") or "")
                    if text:
                        refusal_parts.append(text)
                        if emit is not None:
                            emit({"channel": "refusal", "delta": text})
                elif event == "response.function_call_arguments.delta":
                    call = OpenAIResponsesProvider._ensure_call(
                        calls, index_map, out_idx, payload
                    )
                    text = str(payload.get("delta") or "")
                    if text:
                        call["arg_parts"].append(text)
                    if emit is not None:
                        preview: dict[str, Any] = {
                            "channel": "tool_call",
                            "index": call["index"],
                            "call_id": call["id"],
                        }
                        if text:
                            preview["arguments_delta"] = text
                        emit(preview)
                elif event == "response.function_call_arguments.done":
                    call = OpenAIResponsesProvider._ensure_call(
                        calls, index_map, out_idx, payload
                    )
                    if "arguments" in payload:
                        call["args_done"] = str(payload["arguments"] or "")
                elif event in (
                    "response.reasoning_summary_text.delta",
                    "response.reasoning_text.delta",
                ):
                    text = str(payload.get("delta") or "")
                    if text:
                        reasoning_parts.append(text)
                        if emit is not None:
                            emit({"channel": "reasoning", "delta": text})
                elif event in ("response.completed", "response.incomplete"):
                    done = True
                    final = payload.get("response") or {}
                    OpenAIResponsesProvider._reconcile_output(
                        final.get("output") or [],
                        content_parts,
                        refusal_parts,
                        reasoning_parts,
                        calls,
                    )
                    if event == "response.incomplete":
                        details = final.get("incomplete_details") or {}
                        finish_reason = (
                            FinishReason.CONTENT_FILTER
                            if details.get("reason") == "content_filter"
                            else FinishReason.LENGTH
                        )
                    else:
                        finish_reason = (
                            FinishReason.TOOL_CALLS
                            if calls
                            else FinishReason.STOP
                        )
        if not done or finish_reason is None:
            raise ProviderError(
                "OpenAI Responses stream ended before a terminal event",
                retryable=not has_partial(),
                partial_output=has_partial(),
            )
        provider_data: dict[str, Any] = {}
        if reasoning_parts:
            provider_data["reasoning_summary"] = "".join(reasoning_parts)
        return ModelResponse(
            content="".join(content_parts),
            refusal="".join(refusal_parts) or None,
            tool_calls=OpenAIResponsesProvider._tool_calls(calls),
            finish_reason=finish_reason,
            usage=usage,
            provider_data=provider_data,
        )
    except ProviderError:
        raise
    except (
        TimeoutError,
        httpx.HTTPError,
        json.JSONDecodeError,
        TypeError,
        ValueError,
    ) as exc:
        raise ProviderError(
            f"OpenAI Responses stream failed: {exc}",
            retryable=not has_partial(),
            partial_output=has_partial(),
        ) from exc


def _responses_tools_wire(tools: tuple[ToolSpec, ...]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": tool.name,
            "description": tool.description,
            "parameters": dict(tool.parameters),
        }
        for tool in tools
    ]


def _format_chatgpt_provider_error(exc: ProviderError) -> str:
    """Append friendly plan hints while preserving machine-readable details."""
    raw = str(exc)
    low = raw.lower()
    for marker, hint in _SUBSCRIPTION_ERRORS.items():
        if marker in low:
            return f"{raw}\n{hint}"
    raw_code = exc.code or ""
    if raw_code == "401":
        return f"{raw}\nChatGPT 登录凭证已失效，请在模型设置中重新登录 ChatGPT。"
    return raw


class ChatGPTResponsesProvider(OpenAIResponsesProvider):
    """OpenAI Responses provider backed by auto-refreshing ChatGPT OAuth."""

    def __init__(
        self,
        *,
        auth_store: ChatGPTAuthStore,
        model_id: str,
        base_url: str,
        api_key: str = "",
        default_parameters: Mapping[str, Any] | None = None,
        timeout_seconds: float = 90.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.auth_store = auth_store
        params = strip_chatgpt_forbidden_params(
            {"store": False, **(default_parameters or {})}
        )
        params["store"] = False
        super().__init__(
            model_id=model_id,
            base_url=base_url,
            api_key=api_key,
            default_parameters=params,
            timeout_seconds=timeout_seconds,
            http_client=http_client,
        )
        if http_client is None:
            self._clients = _StoreClientOwner(auth_store, timeout_seconds)

    def endpoint_url(self) -> str:
        return (
            self.base_url
            if self.base_url.endswith("/responses")
            else self.base_url + "/responses"
        )

    def prepare_body(
        self, body: Mapping[str, Any], request: CandidateRequest
    ) -> dict[str, Any]:
        out = prepare_chatgpt_body(body)
        if request.session_id and not out.get("prompt_cache_key"):
            out["prompt_cache_key"] = f"nika:{request.session_id}"
        return out

    async def _token_or_provider_error(
        self, *, rejected_access_token: str | None = None
    ) -> str:
        try:
            if rejected_access_token is not None:
                token = await self.auth_store.force_refresh_access_token(
                    rejected_access_token
                )
            else:
                token = await self.auth_store.get_valid_access_token()
        except ChatGPTAuthError as exc:
            raise ProviderError(
                str(exc),
                retryable=exc.retryable,
                code=str(exc.status_code),
            ) from exc
        self.api_key = token
        return token

    async def send_with_refresh(
        self,
        client: httpx.AsyncClient,
        url: str,
        body: Mapping[str, Any],
        request: CandidateRequest,
        *,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> ModelResponse:
        prepared = self.prepare_body(body, request)
        token = await self._token_or_provider_error()
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        try:
            return await stream_responses_body(
                client, url, prepared, headers, cancel=cancel, emit=emit
            )
        except ProviderError as exc:
            if (exc.code or "") == "401" and not exc.partial_output:
                fresh = await self._token_or_provider_error(
                    rejected_access_token=token
                )
                headers["Authorization"] = f"Bearer {fresh}"
                try:
                    return await stream_responses_body(
                        client,
                        url,
                        prepared,
                        headers,
                        cancel=cancel,
                        emit=emit,
                    )
                except ProviderError as retry_exc:
                    raise ProviderError(
                        _format_chatgpt_provider_error(retry_exc),
                        retryable=retry_exc.retryable,
                        code=retry_exc.code,
                        partial_output=retry_exc.partial_output,
                        retry_after_seconds=retry_exc.retry_after_seconds,
                    ) from retry_exc
            raise ProviderError(
                _format_chatgpt_provider_error(exc),
                retryable=exc.retryable,
                code=exc.code,
                partial_output=exc.partial_output,
                retry_after_seconds=exc.retry_after_seconds,
            ) from exc

    async def _complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> ModelResponse:
        del attempt
        parameters = build_wire_parameters(
            self.default_parameters, request.parameters
        )
        body: dict[str, Any] = {
            **parameters,
            "model": self.model_id,
            "input": self._input_items(request.messages),
            "stream": True,
        }
        if request.tools:
            body["tools"] = _responses_tools_wire(request.tools)
        client = await self._clients.client()
        return await self.send_with_refresh(
            client,
            self.endpoint_url(),
            body,
            request,
            cancel=cancel,
            emit=emit,
        )
