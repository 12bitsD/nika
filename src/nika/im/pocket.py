"""Pocket RPC client, inbound webhook receiver, and outbound callback sender.

Spec / Ownership:
- RPC chain: method enum validated upstream by POCKET_TOOL_SPEC ->
  PocketRpcClient attaches request_id on mutations, converts mutation transport
  failures to UncertainSettled, and forwards server error payloads verbatim.
- Webhook chain: single-pass bearer auth + callback URL origin SSRF guard ->
  IngressEnvelope.
- Callback chain: POST result_summary, stay silent on 409 CANCELLED/EXPIRED,
  escalate to Feishu DM only when user requested or error/lock occurred.
"""

from __future__ import annotations

import hmac
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx
from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolOutcome,
    ToolSpec,
    UncertainSettled,
    new_id,
)

from nika.contracts import (
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
)
from nika.core.tool_actions import ActionSchema, ActionSpec
from nika.core.tools import NikaToolRuntime, read_only_refiner

from .feishu import FeishuTransport, StopAndIngestTarget

POCKET_READ_METHODS = ("event.list", "todo.list")
POCKET_METHODS = (
    "event.list",
    "event.set",
    "event.delete",
    "todo.list",
    "todo.set",
    "todo.toggle",
    "todo.delete",
)
FEISHU_NOTIFY_KEYWORDS = (
    "飞书提醒",
    "飞书私聊",
    "发飞书",
    "feishu alert",
    "ping me",
)
SILENT_409_CODES = frozenset({"DELIVERY_CANCELLED", "DELIVERY_EXPIRED"})

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PocketWebhookRequest:
    """Parsed Pocket scheduled-delivery webhook payload."""

    delivery_id: str
    todo_id: str
    agent_id: str
    prompt: str
    scheduled_for: str
    result_callback_url: str
    callback_token: str = field(repr=False)


@dataclass(frozen=True)
class PocketAdapterDeps:
    """Dependencies for PocketAdapter inbound auth and outbound callbacks."""

    webhook_secret: str
    http_client: httpx.AsyncClient
    feishu_transport: FeishuTransport
    owner_dm_channel: str = ""
    allowed_callback_origin: str = ""


@dataclass(frozen=True)
class PocketCallbackNotice:
    """Outbound Pocket callback payload with optional escalation reason."""

    target: ReplyTarget
    text: str
    alert_reason: str = ""


def _parse_json_dict(resp: httpx.Response) -> tuple[dict[str, Any], bool]:
    try:
        parsed = resp.json()
    except ValueError:
        return {}, False
    if isinstance(parsed, dict):
        return parsed, True
    return {}, False


def _extract_rpc_error(resp: httpx.Response) -> tuple[str, str]:
    """Extract (code, message) from a Pocket JSON error response."""
    payload, ok = _parse_json_dict(resp)
    err = payload.get("error") if ok else None
    if isinstance(err, Mapping):
        return (
            str(err.get("code", "RPC_ERROR")),
            str(err.get("message", resp.text[:200])),
        )
    return "HTTP_ERROR", str(err) if err is not None else resp.text[:200]


class PocketRpcClient:
    """Thin HTTP client for Pocket /v1/rpc/<method> with mutation idempotency."""

    def __init__(
        self, base_url: str, token: str, client: httpx.AsyncClient
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._client = client

    async def call(
        self,
        method: str,
        params: Mapping[str, Any],
        operation_id: str | None = None,
    ) -> ToolOutcome:
        """Forward RPC call; mutation transport failures are uncertain."""
        body: dict[str, Any] = {"source": "agent", "params": dict(params)}
        req_key = operation_id or new_id("op")
        if method not in POCKET_READ_METHODS:
            body["request_id"] = f"nika_{req_key}"
        try:
            resp = await self._client.post(
                f"{self._base_url}/v1/rpc/{method}",
                headers={"Authorization": f"Bearer {self._token}"},
                json=body,
                follow_redirects=False,
            )
        except httpx.TimeoutException as exc:
            if method in POCKET_READ_METHODS:
                return Completed(f"Pocket read timeout: {exc}", is_error=True)
            return UncertainSettled(
                f"Pocket mutation '{method}' timed out (request_id=nika_{req_key}); "
                "query current state before retrying."
            )
        except httpx.HTTPError as exc:
            if method in POCKET_READ_METHODS:
                return Completed(
                    f"Pocket transport error: {exc}", is_error=True
                )
            return UncertainSettled(
                f"Pocket mutation '{method}' had a transport error "
                f"(request_id=nika_{req_key}): {exc}; "
                "query current state before retrying."
            )
        if resp.status_code >= 400:
            code, msg = _extract_rpc_error(resp)
            return Completed(f"{resp.status_code} {code}: {msg}", is_error=True)
        payload, ok = _parse_json_dict(resp)
        if not ok:
            return Completed(
                "Pocket RPC returned invalid JSON object", is_error=True
            )
        return Completed(
            json.dumps(payload.get("data", payload), ensure_ascii=False)
        )


POCKET_ACTION_SCHEMA = ActionSchema(
    field="method",
    nested_field="params",
    actions={
        "event.list": ActionSpec(
            required=("start_date", "end_date"),
            properties={
                "start_date": {
                    "type": "string",
                    "description": "开始日期 YYYY-MM-DD",
                },
                "end_date": {
                    "type": "string",
                    "description": "结束日期 YYYY-MM-DD",
                },
            },
        ),
        "event.set": ActionSpec(
            required=("event_date", "start_hhmm", "end_hhmm", "title"),
            properties={
                "event_date": {
                    "type": "string",
                    "description": "日期 YYYY-MM-DD",
                },
                "start_hhmm": {
                    "type": "string",
                    "description": "开始时间 HH:MM",
                },
                "end_hhmm": {"type": "string", "description": "结束时间 HH:MM"},
                "title": {"type": "string", "description": "日程标题"},
                "event_id": {
                    "type": "string",
                    "description": "已有日程 ID（传入则更新）",
                },
            },
        ),
        "event.delete": ActionSpec(
            required=("event_id",),
            properties={
                "event_id": {"type": "string", "description": "日程 ID"}
            },
        ),
        "todo.list": ActionSpec(),
        "todo.set": ActionSpec(
            required=("text",),
            properties={
                "text": {"type": "string", "description": "待办内容"},
                "todo_id": {
                    "type": "string",
                    "description": "已有待办 ID（传入则更新）",
                },
                "done": {"type": "boolean", "description": "是否已完成"},
            },
        ),
        "todo.toggle": ActionSpec(
            required=("todo_id",),
            properties={
                "todo_id": {"type": "string", "description": "待办 ID"}
            },
        ),
        "todo.delete": ActionSpec(
            required=("todo_id",),
            properties={
                "todo_id": {"type": "string", "description": "待办 ID"}
            },
        ),
    },
)

POCKET_TOOL_SPEC = ToolSpec(
    name="pocket",
    description="查询或修改 Pocket 日程与待办事项",
    parameters={
        "type": "object",
        "properties": {
            "method": {
                "type": "string",
                "enum": list(POCKET_METHODS),
                "description": "要调用的子命令",
            },
            "params": {
                "type": "object",
                "description": "子命令参数；写日程前先查冲突，409 CLOUD_LOCKED 时停止重试",
            },
        },
        "required": ["method"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)


_refine_pocket_spec = read_only_refiner(POCKET_READ_METHODS, field="method")


def register_pocket_tools(
    runtime: NikaToolRuntime, rpc: PocketRpcClient
) -> None:
    """Register 'pocket' RPC tool and record 409 CLOUD_LOCKED session signals."""

    async def _handle_pocket(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> ToolOutcome:
        method = str(args["method"])
        raw_params = args.get("params")
        params = raw_params if isinstance(raw_params, Mapping) else {}
        outcome = await rpc.call(method, params, operation_id=ctx.operation_id)
        if (
            isinstance(outcome, Completed)
            and outcome.is_error
            and "409 CLOUD_LOCKED" in outcome.content
        ):
            runtime.record_cloud_locked(ctx.session_id)
        return outcome

    runtime.register(
        POCKET_TOOL_SPEC,
        _handle_pocket,
        refiner=_refine_pocket_spec,
        roles=["main"],
        actions=POCKET_ACTION_SCHEMA,
    )


def _wants_feishu_notify(prompt: str) -> bool:
    low = prompt.lower()
    if "不要发飞书" in prompt or "不发飞书" in prompt:
        return False
    return any(kw in low for kw in FEISHU_NOTIFY_KEYWORDS)


def _valid_callback_url(raw_url: str, allowed_origin: str) -> bool:
    """Enforce http(s) scheme, hostname, and optional exact origin allowlist."""
    parts = urlsplit(raw_url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    if not allowed_origin.strip():
        return True
    base = urlsplit(allowed_origin.strip())
    try:
        base_port = base.port
    except ValueError:
        return False
    default_ports = {"http": 80, "https": 443}
    effective_port = port if port is not None else default_ports[parts.scheme]
    effective_base_port = (
        base_port if base_port is not None else default_ports.get(base.scheme)
    )
    return (parts.scheme, parts.hostname, effective_port) == (
        base.scheme,
        base.hostname,
        effective_base_port,
    )


def format_pocket_escalation(notice: PocketCallbackNotice) -> str:
    """Render a Feishu escalation card with explicit Pocket/todo provenance."""
    todo = str(notice.target.metadata.get("todo_id", "")).strip()
    reason = notice.alert_reason or "提醒"
    todo_part = f" · todo `{todo}`" if todo else ""
    return f"**⏰ Pocket 通知**（{reason}{todo_part}）\n\n{notice.text}"


def _should_escalate(notice: PocketCallbackNotice) -> bool:
    if notice.alert_reason or notice.target.metadata.get("notify_requested"):
        return True
    upper = notice.text.upper()
    return "CLOUD_LOCKED" in upper or upper.startswith("ERROR")


class PocketAdapter:
    """Inbound Pocket webhook receiver and outbound callback/escalation sender."""

    def __init__(self, deps: PocketAdapterDeps) -> None:
        self._secret = deps.webhook_secret.strip()
        self._client = deps.http_client
        self._feishu = deps.feishu_transport
        self._owner_dm = deps.owner_dm_channel.strip()
        self._allowed_origin = deps.allowed_callback_origin.strip()
        self._scheduler: StopAndIngestTarget | None = None

    def bind_scheduler(self, scheduler: StopAndIngestTarget) -> None:
        """Attach the scheduler target receiving ingested Pocket webhooks."""
        self._scheduler = scheduler

    def verify_bearer(self, auth_header: str) -> bool:
        """Constant-time check of the inbound Pocket Bearer webhook secret."""
        if not self._secret or not auth_header.startswith("Bearer "):
            return False
        provided = auth_header[7:].strip()
        return hmac.compare_digest(
            provided.encode("utf-8"), self._secret.encode("utf-8")
        )

    async def accept_verified_webhook(self, req: PocketWebhookRequest) -> bool:
        """Validate callback origin and ingest an already-authenticated webhook."""
        if self._scheduler is None:
            raise RuntimeError("PocketAdapter scheduler is not bound")
        if not _valid_callback_url(
            req.result_callback_url, self._allowed_origin
        ):
            return False
        did = req.delivery_id.strip()
        target = ReplyTarget(
            kind=ReplyKind.POCKET_CALLBACK,
            callback_url=req.result_callback_url,
            callback_token=req.callback_token,
            notify_channel_id=self._owner_dm,
            metadata={
                "delivery_id": did,
                "todo_id": req.todo_id,
                "notify_requested": _wants_feishu_notify(req.prompt),
            },
        )
        envelope = IngressEnvelope(
            event_id=f"pocket:{did}",
            source=IngressSource.POCKET,
            thread_key=f"pocket:delivery:{did}",
            prompt=req.prompt,
            reply_target=target,
            actor_id=req.agent_id,
        )
        await self._scheduler.ingest(envelope)
        return True

    async def handle_webhook(
        self, auth_header: str, req: PocketWebhookRequest
    ) -> bool:
        """Verify Bearer auth once then delegate to accept_verified_webhook."""
        if not self.verify_bearer(auth_header):
            return False
        return await self.accept_verified_webhook(req)

    async def deliver_callback(self, notice: PocketCallbackNotice) -> None:
        """POST callback result; stay silent on stale 409, escalate on alert/error."""
        target = notice.target
        if not _valid_callback_url(target.callback_url, self._allowed_origin):
            raise ValueError(f"Rejected callback URL: {target.callback_url}")
        resp = await self._client.post(
            target.callback_url,
            headers={"Authorization": f"Bearer {target.callback_token}"},
            json={"result_summary": notice.text},
            follow_redirects=False,
        )
        if resp.status_code == 409:
            code, _ = _extract_rpc_error(resp)
            if code in SILENT_409_CODES:
                return
        should_ping = bool(target.notify_channel_id) and (
            _should_escalate(notice) or resp.status_code >= 400
        )
        if should_ping:
            card_text = format_pocket_escalation(notice)
            if 200 <= resp.status_code < 300:
                try:
                    await self._feishu.send_card(
                        target.notify_channel_id, card_text
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Pocket callback delivered; Feishu escalation "
                        "failed: %s",
                        exc,
                    )
            else:
                await self._feishu.send_card(
                    target.notify_channel_id, card_text
                )
        resp.raise_for_status()
