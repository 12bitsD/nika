"""Regression tests: startup recovery with active turns + dreaming status."""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from nextloop import (
    EventType,
    NewEvent,
    SQLiteEventStore,
    SurfaceOp,
)

from nika.contracts import (
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    TaskStatus,
)
from nika.core.tools import NikaToolRuntime
from nika.runtime.scheduler import NikaScheduler
from nika.web.http_app import HttpDaemonDeps
from nika.web.http_dashboard import _dreaming_model_status
from tests.support import (
    StaticModelProvider,
    build_ledger_store,
    make_scheduler_deps,
)


def _open_turns(db_path: Path, session_id: str) -> list[int]:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT summary_json FROM session_meta WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return []
        return list(json.loads(row[0]).get("open_turns") or [])
    finally:
        conn.close()


async def _seed_open_tool_turn(
    store: SQLiteEventStore, sid: str, *, input_id: str = "ev_open"
) -> None:
    epoch, last_seq, _ = await store.attach_writer(sid, force=True)
    await store.append(
        sid,
        epoch,
        last_seq + 1,
        [
            NewEvent(
                event_type=EventType.INPUT_ACCEPTED,
                turn=1,
                step=0,
                payload={"input_id": input_id, "content": "start"},
            ),
            NewEvent(
                event_type=EventType.TURN_START,
                turn=1,
                step=0,
                payload={},
            ),
            NewEvent(
                event_type=EventType.STEP_START,
                turn=1,
                step=1,
                payload={},
            ),
            NewEvent(
                event_type=EventType.USER_MESSAGE,
                turn=1,
                step=1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "input_id": input_id,
                    "message": {"role": "user", "content": "start"},
                },
            ),
            NewEvent(
                event_type=EventType.ASSISTANT_MESSAGE,
                turn=1,
                step=1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": "call_open_1",
                                "name": "consult_peer",
                                "arguments": "{}",
                                "operation_id": "op_open_1",
                            }
                        ],
                    },
                },
            ),
            NewEvent(
                event_type=EventType.TOOL_CALL,
                turn=1,
                step=1,
                payload={
                    "call_id": "call_open_1",
                    "name": "consult_peer",
                    "arguments": "{}",
                    "operation_id": "op_open_1",
                    "resources": [],
                },
            ),
        ],
    )


async def test_startup_recovery_skips_sessions_with_active_turn(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db_path = tmp_path / "active_turn.db"
    storage = build_ledger_store(db_path)
    try:
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_open_1",
                "web",
                "web:active-turn",
                "start",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        sid = dec.task.session_id
        await _seed_open_tool_turn(storage.store, sid, input_id="ev_open_1")
        await storage.ledger.set_task_status(dec.task.task_id, TaskStatus.FAILED)
        assert _open_turns(db_path, sid) == [1]

        sched = NikaScheduler(
            make_scheduler_deps(
                storage, StaticModelProvider(), NikaToolRuntime()
            )
        )
        try:
            # Simulate a live in-flight turn for this session.
            sched._loop._active[sid] = cast(Any, object())
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="nika.runtime.scheduler"):
                await sched.recover_offline()

            assert sid in sched._active_turn_skips
            errors = [
                rec
                for rec in caplog.records
                if rec.levelno >= logging.ERROR
                and "orphaned open turn" in rec.getMessage()
            ]
            assert not errors, [r.getMessage() for r in errors]
            # Skipped safely: the live turn's history was not mutated.
            assert _open_turns(db_path, sid) == [1]

            # Once the live turn is gone, the next recovery sweep repairs it.
            del sched._loop._active[sid]
            await sched.recover_offline()
            assert _open_turns(db_path, sid) == []
            assert sid not in sched._active_turn_skips
        finally:
            await sched.close()
    finally:
        await storage.close()


class _RoleRouter:
    def describe_models(self) -> dict[str, Any]:
        return {"active": {"model_id": "dream-model-1"}}

    def has_usable_backend(self) -> bool:
        return True


class _Router:
    _graph = SimpleNamespace(base_default="fast")

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def describe_models(self) -> dict[str, Any]:
        return {"active": {"model_id": "fast"}}

    def configured_alias(self, role: str) -> str:
        return "dreaming-alias" if role == "dreaming" else ""

    def for_specialist(self, role: str, alias: str) -> _RoleRouter:
        self.calls.append((role, alias))
        return _RoleRouter()


def test_dreaming_model_status_resolves_callable_router() -> None:
    router = _Router()
    deps = HttpDaemonDeps(
        feishu_adapter=cast(Any, None),
        model_router=lambda: router,
    )
    status = _dreaming_model_status(deps)
    assert status == {
        "configured_alias": "dreaming-alias",
        "active_alias": "dreaming-alias",
        "model_id": "dream-model-1",
        "usable": True,
    }
    assert router.calls == [("dreaming", "dreaming-alias")]


def test_dreaming_model_status_handles_missing_router() -> None:
    deps = HttpDaemonDeps(
        feishu_adapter=cast(Any, None),
        model_router=lambda: None,
    )
    assert _dreaming_model_status(deps) == {
        "configured_alias": "",
        "active_alias": "",
        "model_id": "",
        "usable": False,
    }
