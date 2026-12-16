"""Inbound Feishu and Pocket webhook route handlers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from nika.im.webhook_ingress import (
    _parse_feishu_event,
    _parse_json_object,
    _parse_pocket_payload,
    _read_bounded_body,
    _str_field,
    _verify_feishu_auth,
)

from .http_errors import (
    ERR_INVALID_JSON,
    ERR_PAYLOAD_TOO_LARGE,
    ERR_UNAUTHORIZED,
    MAX_WEBHOOK_BYTES,
)

if TYPE_CHECKING:
    from .http_app import HttpDaemonDeps


async def _enrich_im_webhook(
    deps: HttpDaemonDeps, msg: Mapping[str, Any], actor_id: str, fallback: Any
) -> Any:
    from nika.im.feishu_hydrate import enrich_feishu_inbound_context
    from nika.im.feishu_live import parse_feishu_multimodal_message

    tx = deps.feishu_transport
    if tx is None:
        return fallback
    hydrated = await parse_feishu_multimodal_message(
        msg,
        actor_id=actor_id,
        attachments=deps.attachments,
        fetcher=getattr(tx, "fetch_resource", None),
    )
    if hydrated is None or (hydrated.doc_token and hydrated.comment_id):
        return fallback
    return await enrich_feishu_inbound_context(
        hydrated,
        msg,
        transport=tx,
        allowlist=deps.feishu_allowlist,
    )


async def _parse_and_enrich_webhook_event(
    deps: HttpDaemonDeps, payload: dict[str, Any]
) -> Any:
    parsed = _parse_feishu_event(payload)
    if parsed is None:
        return None
    ev = payload.get("event")
    ev_map = ev if isinstance(ev, Mapping) else {}
    msg = ev_map.get("message")
    if isinstance(msg, Mapping) and deps.feishu_transport is not None:
        return await _enrich_im_webhook(deps, msg, parsed.actor_id, parsed)
    is_comment = parsed.doc_token and parsed.comment_id
    if is_comment and deps.feishu_transport is not None:
        from nika.im.feishu_doc import LarkCliFeishuDocTransport
        from nika.im.feishu_hydrate import hydrate_comment_anchor

        return await hydrate_comment_anchor(
            parsed,
            doc_reader=LarkCliFeishuDocTransport().read_doc,
            raw_quote=str(ev_map.get("quote") or ""),
        )
    return parsed


def _feishu_dedupe_ids(payload: Mapping[str, Any]) -> tuple[str, str]:
    header = payload.get("header")
    event = payload.get("event")
    if not isinstance(event, Mapping):
        event = {}
    message = event.get("message")
    if not isinstance(message, Mapping):
        message = {}
    header_id = (
        str(header.get("event_id") or "").strip()
        if isinstance(header, Mapping)
        else ""
    )
    msg_id = str(
        message.get("message_id")
        or event.get("message_id")
        or event.get("comment_id")
        or ""
    ).strip()
    return header_id, msg_id


def _build_feishu_route(deps: HttpDaemonDeps) -> Any:
    async def handle_feishu(request: Request) -> Response:
        body, within_limit = await _read_bounded_body(
            request, MAX_WEBHOOK_BYTES
        )
        if not within_limit:
            return JSONResponse(
                {"error": ERR_PAYLOAD_TOO_LARGE}, status_code=413
            )
        payload, ok = _parse_json_object(body)
        if not ok:
            return JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
        hdrs = {k.lower(): v for k, v in request.headers.items()}
        if not _verify_feishu_auth(deps, hdrs, body, payload):
            return JSONResponse({"error": ERR_UNAUTHORIZED}, status_code=401)
        if payload.get("type") == "url_verification":
            return JSONResponse({"challenge": _str_field(payload, "challenge")})
        header_event_id, msg_id = _feishu_dedupe_ids(payload)
        mid_key = f"feishu:{msg_id}" if msg_id else ""
        evt_key = (
            f"feishu_event:{header_event_id}" if header_event_id else ""
        )
        claimed_mid = False
        if deps.ledger is not None:
            if evt_key and await deps.ledger.has_ingress_event(evt_key):
                return JSONResponse({"accepted": True, "duplicate": True})
            if mid_key:
                claimed_mid = await deps.ledger.try_claim_ingress_event(
                    mid_key, source="feishu", thread_key="feishu:pending"
                )
                if not claimed_mid:
                    return JSONResponse({"accepted": True, "duplicate": True})
        try:
            parsed = await _parse_and_enrich_webhook_event(deps, payload)
        except BaseException:
            if claimed_mid and deps.ledger is not None:
                await deps.ledger.release_ingress_claim(mid_key)
            raise
        if parsed is None:
            if claimed_mid and deps.ledger is not None:
                await deps.ledger.release_ingress_claim(mid_key)
            return JSONResponse({"accepted": False})
        canonical_key = f"feishu:{parsed.message_id.strip()}"
        preclaimed = claimed_mid and canonical_key == mid_key
        if (
            deps.ledger is not None
            and not preclaimed
            and parsed.message_id.strip()
            and await deps.ledger.has_ingress_event(canonical_key)
        ):
            if claimed_mid:
                await deps.ledger.release_ingress_claim(mid_key)
            return JSONResponse({"accepted": True, "duplicate": True})
        try:
            accepted = await deps.feishu_adapter.handle_event(
                parsed, preclaimed=preclaimed
            )
        except BaseException:
            if claimed_mid and deps.ledger is not None:
                await deps.ledger.release_ingress_claim(mid_key)
            raise
        if not accepted and claimed_mid and deps.ledger is not None:
            await deps.ledger.release_ingress_claim(mid_key)
        if accepted and deps.ledger is not None:
            if claimed_mid and mid_key != canonical_key:
                await deps.ledger.alias_ingress_event(mid_key, canonical_key)
            if header_event_id:
                await deps.ledger.alias_ingress_event(evt_key, canonical_key)
        return JSONResponse({"accepted": accepted})

    return handle_feishu


def _build_pocket_route(deps: HttpDaemonDeps) -> Any:
    async def handle_pocket(request: Request) -> Response:
        adapter = deps.pocket_adapter
        if adapter is None:
            return JSONResponse(
                {"error": "pocket_not_configured"}, status_code=404
            )
        body, within_limit = await _read_bounded_body(
            request, MAX_WEBHOOK_BYTES
        )
        if not within_limit:
            return JSONResponse(
                {"error": ERR_PAYLOAD_TOO_LARGE}, status_code=413
            )
        auth = request.headers.get("authorization", "")
        if not adapter.verify_bearer(auth):
            return JSONResponse({"error": ERR_UNAUTHORIZED}, status_code=401)
        payload, ok = _parse_json_object(body)
        parsed = _parse_pocket_payload(payload) if ok else None
        if parsed is None:
            return JSONResponse(
                {"error": "invalid_pocket_payload"}, status_code=400
            )
        accepted = await adapter.accept_verified_webhook(parsed)
        if not accepted:
            return JSONResponse(
                {"error": "rejected_callback_origin"}, status_code=400
            )
        return JSONResponse({"accepted": True}, status_code=202)

    return handle_pocket
