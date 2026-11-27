"""Spike E: nextloop 1.1.0rc1 streaming, multimodal, SQLiteEventStore & MCP probe."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from nextloop import (
    API_VERSION,
    EVENT_SCHEMA_VERSION,
    AgentLoop,
    AnthropicProvider,
    ApprovalPolicy,
    CandidateRequest,
    Completed,
    FinalMessage,
    FinishReason,
    LoopConfig,
    Message,
    ModelResponse,
    OpenAIProvider,
    PreviewEvent,
    PreviewKind,
    SessionDeletedError,
    SQLiteEventStore,
    ToolCall,
    ToolConfig,
    ToolRegistry,
    ToolSpec,
    TurnContext,
    TurnStatus,
)


class _StreamingStubProvider:
    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del request, attempt, cancel
        return ModelResponse(content="hello world", finish_reason=FinishReason.STOP)

    async def complete_with_preview(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None],
    ) -> ModelResponse:
        del request, attempt, cancel
        for tok in ("hello ", "world"):
            emit({"channel": "content", "delta": tok})
        return ModelResponse(content="hello world", finish_reason=FinishReason.STOP)


class _ApprovalStubProvider:
    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del request, attempt, cancel
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    call_id="c1",
                    name="danger_op",
                    arguments='{"target":"prod"}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


class _Sink:
    def __init__(self) -> None:
        self.events: list[PreviewEvent] = []

    def publish(self, event: PreviewEvent) -> None:
        self.events.append(event)


class _NoopDelivery:
    def __init__(self) -> None:
        self.messages: list[FinalMessage] = []

    async def deliver(self, message: FinalMessage) -> None:
        self.messages.append(message)


async def _run_probe() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="nika-spike-e-") as tmp:
        db_path = Path(tmp) / "probe.db"
        store = SQLiteEventStore(str(db_path))
        try:
            # 1. Verify token-level PreviewKind.DELTA streaming.
            sink = _Sink()
            delivery = _NoopDelivery()
            loop = AgentLoop()
            outcome = await loop.run(
                TurnContext(
                    session_id="sess_stream",
                    initial_input="hi",
                    config=LoopConfig(system_prompt="sys"),
                    store=store,
                    provider=_StreamingStubProvider(),
                    tools=ToolRegistry(),
                    delivery=delivery,
                    preview=sink,
                )
            )
            deltas = [
                str(ev.delta.get("delta", ""))
                for ev in sink.events
                if ev.kind == PreviewKind.DELTA
            ]

            # 2. Verify native ApprovalPolicy -> TurnStatus.APPROVAL_PENDING.
            reg = ToolRegistry()

            async def _danger(
                args: Mapping[str, Any], ctx: Any
            ) -> Completed:
                del args, ctx
                return Completed("done")

            reg.register(
                ToolSpec(
                    name="danger_op",
                    description="danger",
                    parameters={
                        "type": "object",
                        "properties": {"target": {"type": "string"}},
                        "required": ["target"],
                    },
                    approval=ApprovalPolicy(version="v1"),
                ),
                _danger,
            )
            app_outcome = await loop.run(
                TurnContext(
                    session_id="sess_approval",
                    initial_input="do danger",
                    config=LoopConfig(system_prompt="sys"),
                    store=store,
                    provider=_ApprovalStubProvider(),
                    tools=reg,
                    delivery=_NoopDelivery(),
                )
            )

            # 3. Inspect SQLiteEventStore tables & test independent FTS5 table + delete_session.
            conn = sqlite3.connect(str(db_path))
            tables_before = sorted(
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            )
            conn.execute(
                "CREATE VIRTUAL TABLE trace_search_fts USING fts5(session_id UNINDEXED, content)"
            )
            conn.execute(
                "INSERT INTO trace_search_fts(session_id, content) VALUES (?, ?)",
                ("sess_stream", "hello world searchable trace"),
            )
            conn.commit()
            fts_hit = conn.execute(
                "SELECT session_id FROM trace_search_fts WHERE trace_search_fts MATCH 'searchable'"
            ).fetchall()

            await store.delete_session("sess_stream")
            tombstone_enforced = False
            try:
                await store.attach_writer("sess_stream")
            except SessionDeletedError:
                tombstone_enforced = True
            conn.close()

            # 4. Verify Message serialization (str-only wire format in OpenAI/Anthropic).
            oai_wire = OpenAIProvider._message(Message(role="user", content="img test"))
            ant_supports_preview = hasattr(AnthropicProvider, "complete_with_preview")
            oai_supports_preview = hasattr(OpenAIProvider, "complete_with_preview")
            mcp_config = ToolConfig(driver="mcp", command=("echo", "ok"))

            return {
                "spike": "E_nextloop_probe",
                "api_version": API_VERSION,
                "event_schema_version": EVENT_SCHEMA_VERSION,
                "stream_turn_status": outcome.status.value,
                "token_deltas_received": deltas,
                "token_streaming_native": deltas == ["hello ", "world"]
                and oai_supports_preview
                and ant_supports_preview,
                "approval_policy_pauses_turn": app_outcome.status
                == TurnStatus.APPROVAL_PENDING,
                "message_content_is_str_only": isinstance(oai_wire["content"], str),
                "sqlite_store_tables": tables_before,
                "independent_fts5_coexists": [r[0] for r in fts_hit] == ["sess_stream"],
                "delete_session_tombstone_enforced": tombstone_enforced,
                "mcp_tool_config_supported": mcp_config.driver == "mcp",
            }
        finally:
            store.close()


def _main() -> int:
    report = asyncio.run(_run_probe())
    print(json.dumps(report, ensure_ascii=False, indent=2))
    ok = all(
        [
            report["token_streaming_native"],
            report["approval_policy_pauses_turn"],
            report["independent_fts5_coexists"],
            report["delete_session_tombstone_enforced"],
            report["mcp_tool_config_supported"],
        ]
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(_main())
