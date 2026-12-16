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
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
import jwt
from nextloop import (
    CandidateRequest,
    ModelResponse,
    OpenAIResponsesProvider,
    ProviderError,
)
from nextloop.adapters._http import AsyncClientOwner

from nika.error_view import redact_error_text

logger = logging.getLogger(__name__)

OPENAI_ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = f"{OPENAI_ISSUER}/api/accounts/authorize"
TOKEN_URL = f"{OPENAI_ISSUER}/api/accounts/oauth/token"
JWKS_URL = f"{OPENAI_ISSUER}/.well-known/jwks.json"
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
        self, message: str, *, code: str = "", status_code: int = 400
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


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


class _CrossProcessLock:
    """Blocking cross-process advisory lock compatible with POSIX and Windows."""

    def __init__(self, path: Path, timeout_seconds: float = 30.0) -> None:
        self._path = path
        self._timeout = timeout_seconds
        self._fd: int | None = None

    def acquire(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600)
        self._fd = fd
        if sys.platform == "win32":
            import msvcrt

            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            deadline = time.monotonic() + self._timeout
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    return
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        os.close(fd)
                        self._fd = None
                        raise TimeoutError(
                            "Timed out waiting for auth lock"
                        ) from exc
                    time.sleep(0.05)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)

    def release(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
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

    def load(self) -> ChatGPTCredentials | None:
        _guard_not_symlink(self.path)
        if not self.path.is_file():
            return None
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping) or not raw.get("access_token"):
            return None
        return ChatGPTCredentials.from_dict(raw)

    def save(self, creds: ChatGPTCredentials) -> None:
        _atomic_write(
            self.path,
            json.dumps(creds.to_dict(), ensure_ascii=False, indent=2) + "\n",
        )

    def clear(self) -> None:
        _guard_not_symlink(self.path)
        self.path.unlink(missing_ok=True)

    def has_credentials(self) -> bool:
        try:
            return self.load() is not None
        except (OSError, ValueError):
            return False

    def status(self) -> dict[str, Any]:
        creds = self.load() if self.has_credentials() else None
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

    async def get_valid_access_token(self) -> str:
        """Return a fresh access token, refreshing under a file lock if due."""
        creds = self.load()
        if creds is None:
            raise ChatGPTAuthError(
                "尚未登录 ChatGPT，请先在模型设置中登录。",
                code="not_connected",
                status_code=401,
            )
        if self._is_fresh(creds):
            return creds.access_token
        if not creds.refresh_token:
            raise ChatGPTAuthError(
                "ChatGPT 登录已过期，请重新登录。",
                code="refresh_missing",
                status_code=401,
            )
        async with self._refresh_lock:
            current = self.load() or creds
            if self._is_fresh(current):
                return current.access_token
            lock = _CrossProcessLock(self.path.with_suffix(".lock"))
            await asyncio.to_thread(lock.acquire)
            try:
                # Another process may have rotated the single-use refresh
                # token while we waited on the lock; never replay an old one.
                disk = self.load()
                if disk is not None and (
                    disk.refresh_token != current.refresh_token
                ):
                    if self._is_fresh(disk) or not disk.refresh_token:
                        return disk.access_token
                    current = disk
                refreshed = await self._request_refresh(current)
                self.save(refreshed)
                return refreshed.access_token
            finally:
                await asyncio.to_thread(lock.release)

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
        jwks_data = await self._get_jwks()
        key_set = jwt.PyJWKSet.from_dict(jwks_data)
        kid = str(header.get("kid") or "")
        signing_key = next(
            (k for k in key_set.keys if k.key_id == kid), None
        )
        if signing_key is None and len(key_set.keys) == 1 and not kid:
            signing_key = key_set.keys[0]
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
        if nonce is not None and not hmac.compare_digest(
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

    def __init__(self, store: ChatGPTAuthStore) -> None:
        self._store = store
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
        creds = self._store.load() if self._store.has_credentials() else None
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
        saved = self._store.load() if self._store.has_credentials() else None
        params: dict[str, str] = {
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": " ".join(OAUTH_SCOPES),
            "resource": OPENAI_RESOURCE,
            "state": state,
            "nonce": nonce,
            "code_challenge_method": "S256",
            "code_challenge": code_challenge,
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
            params["ext_agent_host_id"] = ensure_host_id(self._store.home_dir)
        if force_consent:
            params["prompt"] = "consent"
        return f"{AUTHORIZE_URL}?{urlencode(params)}"

    async def start(
        self,
        *,
        force_consent: bool = False,
        preferred_port: int = DEFAULT_CALLBACK_PORT,
    ) -> dict[str, str]:
        await self.cancel()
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

    async def cancel(self) -> None:
        waiter = self._waiter
        self._waiter = None
        if waiter is not None and not waiter.done():
            waiter.cancel()
            with suppress(asyncio.CancelledError):
                await waiter
        await self._close_server()
        if self._status == "waiting":
            self._status = "idle"
            self._error = ""

    async def complete_callback_url(self, callback_url: str) -> dict[str, Any]:
        """Finish a pending login from a pasted redirect URL (headless mode)."""
        if self._status != "waiting" or self._done_future is None:
            raise ChatGPTAuthError(
                "当前没有等待中的 ChatGPT 登录，请先点击登录。",
                code="no_pending_login",
            )
        raw = callback_url.strip()
        if not raw:
            raise ChatGPTAuthError("请粘贴完整的回调 URL。", code="empty_url")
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
        self._deliver_params(params)
        return await asyncio.shield(self._done_future)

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
        got_state = params.get("state", "")
        if not expected_state or not hmac.compare_digest(
            got_state, expected_state
        ):
            raise ChatGPTAuthError(
                "OAuth state 校验失败，请重新发起登录。",
                code="state_mismatch",
            )
        code = params.get("code", "").strip()
        if not code:
            raise ChatGPTAuthError(
                "授权回调中缺少 code 参数。", code="missing_code"
            )
        saved = (
            self._store.load() if self._store.has_credentials() else None
        )
        issued_client_id = (
            params.get("client_id", "").strip()
            or (saved.client_id if saved is not None else "")
            or DYNAMIC_CLIENT_ID
        )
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
        params = {"store": False, **(default_parameters or {})}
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

    async def prepare_auth(
        self, request: CandidateRequest
    ) -> tuple[str, dict[str, Any]]:
        """Resolve a fresh Bearer token and ChatGPT-required wire params."""
        token = await self.auth_store.get_valid_access_token()
        self.api_key = token
        params: dict[str, Any] = {"store": False}
        if request.session_id:
            params["prompt_cache_key"] = f"nika:{request.session_id}"
        return token, params

    async def _complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> ModelResponse:
        try:
            _, auth_params = await self.prepare_auth(request)
        except ChatGPTAuthError as exc:
            raise ProviderError(
                str(exc), retryable=False, code=str(exc.status_code)
            ) from exc
        merged_params = {**auth_params, **request.parameters, "store": False}
        adapted = replace(request, parameters=merged_params)
        try:
            return await super()._complete(
                adapted, attempt=attempt, cancel=cancel, emit=emit
            )
        except ProviderError as exc:
            raw_code = exc.code or ""
            status = int(raw_code) if raw_code.isdigit() else 0
            low = str(exc).lower()
            if status == 401 or any(
                marker in low for marker in _SUBSCRIPTION_ERRORS
            ):
                raise ProviderError(
                    translate_chatgpt_error(status, str(exc)),
                    retryable=exc.retryable,
                    code=exc.code,
                    partial_output=exc.partial_output,
                    retry_after_seconds=exc.retry_after_seconds,
                ) from exc
            raise
