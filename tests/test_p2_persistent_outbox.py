"""P2 Slice 3: persistent outbox, crash recovery, and native approval."""

from __future__ import annotations

import asyncio
import json
import multiprocessing as mp
import os
import signal
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from nextloop import (
    ApprovalPolicy,
    Completed,
    EventType,
    FinishReason,
    LoopConfig,
    ModelResponse,
    NewEvent,
    SurfaceOp,
    ToolCall,
    ToolContext,
    ToolEffect,
    ToolSpec,
)
from nextloop.events.approval import pending_approval
from nextloop.events.repair import pending_final_messages

from nika.contracts import (
    ApprovalScope,
    ControlAction,
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SessionIdentity,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.progress import approval_brief_from_snapshot
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import (
    CardMeta,
    IdempotentCardTransport,
    LarkApiFeishuTransport,
    RecordedFeishuTransport,
)
from nika.runtime.delivery import TaskDeliveryOwner
from nika.runtime.scheduler import NikaScheduler
from nika.runtime.sessions import register_session_tools
from nika.storage.db import SCHEMA_VERSION, ChildTaskSpec, NikaLedger
from nika.storage.ledger_records import SettlePolicy
from nika.workspace.plan_mode import (
    _submit_plan_impl,
    invalidate_plan_cache,
    register_plan_tools,
)
from tests.support import (
    StaticModelProvider,
    build_ledger_store,
    make_minimal_packs,
    make_scheduler_deps,
)

RT_CARD = ReplyTarget(ReplyKind.FEISHU_CARD, "oc_p2_s3")


def _sigkill() -> None:
    os.kill(os.getpid(), signal.SIGKILL)


def _jsonl_append(path: Path, row: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _jsonl_read(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


class _FlakyTransport(RecordedFeishuTransport):
    def __init__(self, *, fail: bool = True) -> None:
        super().__init__()
        self.fail = fail
        self.hits = 0

    async def send_card(self, channel_id: str, text: str) -> str:
        self.hits += 1
        if self.fail:
            raise RuntimeError("429 transient Feishu error")
        return await super().send_card(channel_id, text)

    async def patch_card(self, card_id: str, text: str) -> None:
        self.hits += 1
        if self.fail:
            raise RuntimeError("429 transient Feishu error")
        await super().patch_card(card_id, text)

    async def send_action_card(
        self,
        channel_id: str,
        text: str,
        *,
        meta: CardMeta | None = None,
    ) -> str:
        self.hits += 1
        if self.fail:
            raise RuntimeError("429 transient Feishu error")
        return await super().send_action_card(channel_id, text, meta=meta)

    async def patch_action_card(
        self,
        card_id: str,
        text: str,
        *,
        meta: CardMeta | None = None,
    ) -> None:
        self.hits += 1
        if self.fail:
            raise RuntimeError("429 transient Feishu error")
        await super().patch_action_card(card_id, text, meta=meta)


def _make_deps(home: Path, provider: Any, transport: Any) -> tuple[Any, Any]:
    storage = build_ledger_store(home / "nika.storage.db")
    runtime = NikaToolRuntime()
    register_plan_tools(runtime, storage.ledger)
    register_session_tools(runtime, storage.store, storage.ledger)
    deps = make_scheduler_deps(storage, provider, runtime)
    deps.packs = make_minimal_packs(
        SpecialistId.MAIN, SpecialistId.CODER
    )
    for pack in deps.packs.values():
        object.__setattr__(
            pack,
            "tools",
            frozenset(
                {"submit_plan", "report_task", "message_peer", "consult_peer"}
            ),
        )
    deps.feishu_transport = transport
    return storage, deps


def _spawn_and_kill(target: Any, args: tuple[Any, ...]) -> int:
    ctx = mp.get_context("spawn")
    proc = ctx.Process(target=target, args=args)
    proc.start()
    proc.join(timeout=25)
    code = proc.exitcode
    if proc.is_alive():
        proc.kill()
        proc.join(timeout=5)
    proc.close()
    assert code == -signal.SIGKILL, f"expected SIGKILL, got {code}"
    return code


def _read_db(db_path: Path, thread_key: str) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        tasks = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM tasks WHERE thread_key = ? ORDER BY created_at",
                (thread_key,),
            )
        ]
        outbox = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM delivery_outbox ORDER BY created_at"
            )
        ]
        events = [
            dict(r)
            for r in conn.execute(
                "SELECT task_id, kind, payload_json FROM output_events "
                "WHERE thread_key = ? ORDER BY seq",
                (thread_key,),
            )
        ]
        sess = [
            str(r[0])
            for r in conn.execute(
                "SELECT event_type FROM session_events ORDER BY seq"
            )
        ]
        return {
            "tasks": tasks,
            "outbox": outbox,
            "events": events,
            "session_events": sess,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# SIGKILL child entrypoints (must stay module-level for spawn)
# ---------------------------------------------------------------------------


def _child_approval_window(home_str: str, mode: str) -> None:
    home = Path(home_str)

    async def _run() -> None:
        is_plan = mode in ("plan_before_final", "plan_after_final")
        after_final = mode in ("plan_after_final", "report_after_final")
        spec = SpecialistId.MAIN if is_plan else SpecialistId.CODER
        if is_plan:
            calls = (
                ToolCall(
                    "c_plan",
                    "submit_plan",
                    json.dumps(
                        {"goal": "Ship outbox", "steps": ["s1", "s2"]}
                    ),
                    operation_id="op_plan",
                ),
            )
        else:
            calls = (
                ToolCall(
                    "c_rep",
                    "report_task",
                    json.dumps(
                        {
                            "status": "need_decision",
                            "summary": "请批准推送 main",
                        }
                    ),
                    operation_id="op_rep",
                ),
            )
        responses: list[ModelResponse] = [
            ModelResponse(
                content="",
                tool_calls=calls,
                finish_reason=FinishReason.TOOL_CALLS,
            )
        ]
        if after_final:
            responses.append(
                ModelResponse(
                    content="计划已提交，等待拍板。"
                    if is_plan
                    else "请批准推送 main",
                    finish_reason=FinishReason.STOP,
                )
            )
        else:
            responses.append(
                ModelResponse(
                    content="",
                    tool_calls=(
                        ToolCall("c_never", "never_called", "{}"),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            )
        tx = RecordedFeishuTransport()
        storage, deps = _make_deps(
            home, StaticModelProvider(*responses), tx
        )

        async def _kill_before_deliver(self: Any, message: Any) -> None:
            del self, message
            _sigkill()

        orig_append = storage.store.append

        async def _kill_after_tool(*a: Any, **kw: Any) -> Any:
            res = await orig_append(*a, **kw)
            if any(
                getattr(e, "event_type", None) == EventType.TOOL_RESULT
                for e in a[3]
            ):
                _sigkill()
            return res

        if after_final:
            TaskDeliveryOwner.deliver = _kill_before_deliver  # type: ignore[method-assign]
        else:
            storage.store.append = _kill_after_tool
        sched = NikaScheduler(deps)
        tk = f"feishu_dm:{mode}"
        invalidate_plan_cache(tk)
        if is_plan:
            await storage.ledger.set_thread_execution_mode(tk, "plan")
        await sched.ingest(
            IngressEnvelope(
                f"ev_{mode}",
                "feishu_dm",
                tk,
                "执行任务",
                RT_CARD,
                requested_specialist=str(spec.value),
            )
        )
        await asyncio.sleep(30)

    asyncio.run(_run())


def _child_mid_send_uuid(home_str: str) -> None:
    home = Path(home_str)
    server_log = home / "feishu_server.jsonl"

    class _ServerDedupTransport:
        def __init__(self) -> None:
            self._killed = False

        async def send_card(self, channel_id: str, text: str) -> str:
            rows = _jsonl_read(server_log)
            cid = f"progress_{len(rows) + 1}"
            _jsonl_append(
                server_log,
                {"op": "progress", "card_id": cid, "text": text},
            )
            return cid

        async def patch_card(self, card_id: str, text: str) -> None:
            _jsonl_append(
                server_log, {"op": "patch", "card_id": card_id, "text": text}
            )

        async def reply_comment(
            self, doc_token: str, comment_id: str, text: str
        ) -> str:
            raise AssertionError("unexpected comment")

        async def patch_action_card(
            self,
            card_id: str,
            text: str,
            *,
            meta: CardMeta | None = None,
        ) -> None:
            _jsonl_append(
                server_log,
                {
                    "op": "patch_action",
                    "card_id": card_id,
                    "text": text,
                    "state": meta.state if meta else "",
                },
            )

        async def send_action_card(
            self,
            channel_id: str,
            text: str,
            *,
            meta: CardMeta | None = None,
        ) -> str:
            return await self.send_card(channel_id, text)

        async def send_card_idempotent(
            self,
            channel_id: str,
            text: str,
            *,
            idempotency_key: str,
            meta: CardMeta | None = None,
        ) -> str:
            rows = _jsonl_read(server_log)
            for row in rows:
                if row.get("uuid") == idempotency_key:
                    _jsonl_append(
                        server_log,
                        {
                            "op": "dedup_hit",
                            "uuid": idempotency_key,
                            "card_id": row["card_id"],
                        },
                    )
                    return str(row["card_id"])
            seq = sum(1 for r in rows if r.get("op") == "create") + 1
            cid = f"card_{seq}"
            _jsonl_append(
                server_log,
                {
                    "op": "create",
                    "uuid": idempotency_key,
                    "card_id": cid,
                    "channel_id": channel_id,
                    "text": text,
                    "state": meta.state if meta else "",
                },
            )
            if seq == 1:
                return cid
            if not self._killed:
                self._killed = True
                # Simulated crash after server committed new chunk card,
                # before client received response / wrote mark_outbox_sent.
                _sigkill()
            return cid

    async def _run() -> None:
        tx = _ServerDedupTransport()
        assert isinstance(tx, IdempotentCardTransport)
        long_text = "【分片测试】" + ("A" * 2600) + "B" * 2600
        storage, deps = _make_deps(
            home, StaticModelProvider(long_text), tx
        )
        sched = NikaScheduler(deps)
        await sched.ingest(
            IngressEnvelope(
                "ev_chunk",
                "feishu_dm",
                "feishu_dm:chunk_uuid",
                "写长报告",
                RT_CARD,
            )
        )
        await asyncio.sleep(30)

    asyncio.run(_run())


def _child_pending_final(home_str: str, mode: str) -> None:
    home = Path(home_str)

    async def _run() -> None:
        async def _kill_before(self: Any, message: Any) -> None:
            del self, message
            _sigkill()

        TaskDeliveryOwner.deliver = _kill_before  # type: ignore[method-assign]
        spec = SpecialistId.CODER if mode == "nd" else SpecialistId.MAIN
        responses: list[ModelResponse] = []
        if mode == "nd":
            responses.append(
                ModelResponse(
                    content="",
                    tool_calls=(
                        ToolCall(
                            "c_rep",
                            "report_task",
                            json.dumps(
                                {
                                    "status": "need_decision",
                                    "summary": "需要批准离线补投",
                                }
                            ),
                            operation_id="op_rep",
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            )
        responses.append(
            ModelResponse(
                content="需要批准离线补投"
                if mode == "nd"
                else "OFFLINE_FINAL_BODY",
                finish_reason=FinishReason.STOP,
            )
        )
        storage, deps = _make_deps(
            home, StaticModelProvider(*responses), RecordedFeishuTransport()
        )
        sched = NikaScheduler(deps)
        await sched.ingest(
            IngressEnvelope(
                f"ev_off_{mode}",
                "feishu_dm",
                f"feishu_dm:off_{mode}",
                "执行任务",
                RT_CARD,
                requested_specialist=str(spec.value),
            )
        )
        await asyncio.sleep(30)

    asyncio.run(_run())


def _child_ghost_turn1(home_str: str, mode: str) -> None:
    home = Path(home_str)

    async def _run() -> None:
        orig_deliver = TaskDeliveryOwner.deliver

        async def _kill_after_deliver(self: Any, message: Any) -> None:
            await orig_deliver(self, message)
            _sigkill()

        TaskDeliveryOwner.deliver = _kill_after_deliver  # type: ignore[method-assign]
        spec = SpecialistId.CODER if mode == "nd" else SpecialistId.MAIN
        responses: list[ModelResponse] = []
        if mode == "nd":
            responses.append(
                ModelResponse(
                    content="",
                    tool_calls=(
                        ToolCall(
                            "c_rep",
                            "report_task",
                            json.dumps(
                                {
                                    "status": "need_decision",
                                    "summary": "TURN1_OLD_APPROVAL",
                                }
                            ),
                            operation_id="op_rep",
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            )
        responses.append(
            ModelResponse(
                content="TURN1_OLD_APPROVAL"
                if mode == "nd"
                else "TURN1_OLD_FINAL",
                finish_reason=FinishReason.STOP,
            )
        )
        storage, deps = _make_deps(
            home, StaticModelProvider(*responses), RecordedFeishuTransport()
        )
        sched = NikaScheduler(deps)
        await sched.ingest(
            IngressEnvelope(
                f"ev_ghost1_{mode}",
                "feishu_dm",
                f"feishu_dm:ghost_{mode}",
                "第一轮",
                RT_CARD,
                requested_specialist=str(spec.value),
            )
        )
        await asyncio.sleep(30)

    asyncio.run(_run())


def _child_ghost_turn2(home_str: str, mode: str) -> None:
    home = Path(home_str)

    async def _run() -> None:
        async def _kill_before(self: Any, message: Any) -> None:
            del self, message
            _sigkill()

        TaskDeliveryOwner.deliver = _kill_before  # type: ignore[method-assign]
        storage, deps = _make_deps(
            home,
            StaticModelProvider("SECOND_TURN_REPLY"),
            RecordedFeishuTransport(),
        )
        sched = NikaScheduler(deps)
        tk = f"feishu_dm:ghost_{mode}"
        if mode == "nd":
            res = await sched.apply_control(
                ControlAction(
                    event_id=f"approve_ghost_{mode}",
                    thread_key=tk,
                    action="decide",  # type: ignore[arg-type]
                    decision="approve",
                    source="feishu_card",
                )
            )
            assert res.get("ok") is True
        else:
            await sched.ingest(
                IngressEnvelope(
                    f"ev_ghost2_{mode}",
                    "feishu_dm",
                    tk,
                    "第二轮",
                    RT_CARD,
                )
            )
        await asyncio.sleep(30)

    asyncio.run(_run())


class _AsyncChildProvider:
    async def complete(
        self, request: Any, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        user_texts = [
            m.content or "" for m in request.messages if m.role == "user"
        ]
        if any("（分身协作 ·" in t for t in user_texts):
            return ModelResponse(
                content="",
                tool_calls=(
                    ToolCall(
                        "rc1",
                        "report_task",
                        json.dumps(
                            {"status": "done", "summary": "ASYNC_CHILD_OK"}
                        ),
                        operation_id="op_rc1",
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        tool_texts = [
            m.content or "" for m in request.messages if m.role == "tool"
        ]
        if tool_texts:
            return ModelResponse(
                content="PARENT_DONE", finish_reason=FinishReason.STOP
            )
        return ModelResponse(
            content="",
            tool_calls=(
                ToolCall(
                    "mp1",
                    "message_peer",
                    json.dumps(
                        {
                            "specialist": "coder",
                            "message": "异步干活",
                            "wait": False,
                        }
                    ),
                    operation_id="op_mp1",
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


def _child_async_wake_created(home_str: str) -> None:
    home = Path(home_str)

    async def _run() -> None:
        storage, deps = _make_deps(
            home, _AsyncChildProvider(), RecordedFeishuTransport()
        )
        orig_wake = storage.ledger.create_async_reply_wake

        async def _kill_after_wake(spec: ChildTaskSpec) -> Any:
            task = await orig_wake(spec)
            _sigkill()
            return task

        storage.ledger.create_async_reply_wake = _kill_after_wake
        sched = NikaScheduler(deps)
        await sched.ingest(
            IngressEnvelope(
                "ev_async_c4",
                "feishu_dm",
                "feishu_dm:async_c4",
                "派单",
                RT_CARD,
                requested_specialist="main",
            )
        )
        await asyncio.sleep(30)

    asyncio.run(_run())


def _child_async_wake_mid_turn(home_str: str) -> None:
    home = Path(home_str)

    async def _run() -> None:
        storage, deps = _make_deps(
            home,
            StaticModelProvider("MAIN_WOKEN_REPLY"),
            RecordedFeishuTransport(),
        )
        orig_append = storage.store.append

        async def _kill_mid(
            session_id: str,
            epoch: int,
            seq: int,
            events: Any,
            *a: Any,
            **kw: Any,
        ) -> Any:
            res = await orig_append(session_id, epoch, seq, events, *a, **kw)
            if any(
                getattr(e, "event_type", None) == EventType.ASSISTANT_MESSAGE
                for e in events
            ):
                _sigkill()
            return res

        storage.store.append = _kill_mid
        sched = NikaScheduler(deps)
        await sched.recover()
        await asyncio.sleep(30)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 1. Schema v17 migration, outbox primitives, write-lock hygiene, Lark uuid
# ---------------------------------------------------------------------------


def test_v16_to_v17_migration_creates_outbox_and_peer_reply_idx(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "mig.db"
    ledger = NikaLedger(db_file)
    parent = ledger._run_write(
        lambda conn: ledger._insert_task_locked(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_mig",
                origin_call_id=None,
                thread_key="web:mig",
                kind=TaskKind.INGRESS,
                specialist=SpecialistId.MAIN,
                depth=0,
                prompt="p",
            ),
            "2026-01-01T00:00:00+00:00",
        )
    )
    parent_task = asyncio.run(parent)
    asyncio.run(ledger.close())

    raw = sqlite3.connect(str(db_file))
    raw.execute("DROP TABLE delivery_outbox")
    raw.execute("DROP INDEX tasks_peer_reply_call_idx")
    raw.execute("PRAGMA user_version = 16")
    raw.commit()
    raw.close()

    async def _verify() -> None:
        for _ in range(2):
            upgraded = NikaLedger(db_file)
            try:
                ver = upgraded._conn.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                assert SCHEMA_VERSION >= 19 and ver == SCHEMA_VERSION
                names = {
                    r[0]
                    for r in upgraded._conn.execute(
                        "SELECT name FROM sqlite_master"
                    )
                }
                assert "delivery_outbox" in names
                assert "tasks_peer_reply_call_idx" in names
            finally:
                await upgraded.close()

        upgraded = NikaLedger(db_file)
        try:
            spec = ChildTaskSpec(
                parent_task_id=parent_task.task_id,
                origin_event_id=None,
                origin_call_id=f"peer_reply_{parent_task.task_id}",
                thread_key="web:mig",
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.MAIN,
                depth=1,
                prompt="wake",
            )
            await upgraded.create_child_task(spec)
            with pytest.raises(sqlite3.IntegrityError):
                await upgraded._run_write(
                    lambda conn: upgraded._insert_task_locked(
                        spec, "2026-01-01T00:00:01+00:00"
                    )
                )
        finally:
            await upgraded.close()

    asyncio.run(_verify())


async def test_outbox_intent_lifecycle_and_atomic_settle_ack(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "outbox.db")
    ledger = storage.ledger
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope("ev_ob", "feishu_dm", "feishu_dm:ob", "hi", RT_CARD)
        )
        assert dec.task is not None
        task = dec.task
        await ledger.mark_task_running(task.task_id)
        key = f"feishu:{task.task_id}:fm_1:0"
        r1 = await ledger.ensure_outbox_intent(
            thread_key=task.thread_key,
            task_id=task.task_id,
            kind="final",
            idempotency_key=key,
            reply_target=RT_CARD,
            chunk_index=0,
            text="hello",
        )
        r2 = await ledger.ensure_outbox_intent(
            thread_key=task.thread_key,
            task_id=task.task_id,
            kind="final",
            idempotency_key=key,
            reply_target=RT_CARD,
            chunk_index=0,
            text="hello",
        )
        assert r1.outbox_id == r2.outbox_id
        assert r1.status == "pending"

        assert await ledger.mark_outbox_attempt_failed(
            r1.outbox_id, "timeout"
        )
        pending = await ledger.list_pending_outbox()
        assert len(pending) == 1
        assert pending[0].attempts == 1
        assert pending[0].last_error == "timeout"

        assert await ledger.mark_outbox_sent(
            r1.outbox_id, external_id="om_1"
        )
        assert await ledger.list_pending_outbox() == ()

        # Forbidden store/network access inside ledger write transactions.
        async def _forbidden(*a: Any, **kw: Any) -> Any:
            raise AssertionError("store IO inside ledger write tx")

        storage.store.load_recovery = _forbidden  # type: ignore[method-assign]
        settled = await ledger.settle_delivered(
            task.task_id,
            "fm_1",
            "hello",
            policy=SettlePolicy(),
        )
        assert settled.final_message_id == "fm_1"
        row = ledger._conn.execute(
            "SELECT status, external_id FROM delivery_outbox "
            "WHERE outbox_id = ?",
            (r1.outbox_id,),
        ).fetchone()
        assert tuple(row) == ("acked", "om_1")

        # Re-inserting an acked key must not revive it.
        again = await ledger.ensure_outbox_intent(
            thread_key=task.thread_key,
            task_id=task.task_id,
            kind="final",
            idempotency_key=key,
            reply_target=RT_CARD,
            text="hello",
        )
        assert again.status == "acked"
    finally:
        await storage.close()


def test_lark_send_card_idempotent_uses_native_uuid() -> None:
    calls: list[tuple[str, Any]] = []

    class _MsgApi:
        def create(self, request: Any) -> Any:
            calls.append(("create", request))
            return SimpleNamespace(
                success=lambda: True,
                code=0,
                msg="ok",
                data=SimpleNamespace(message_id="om_new_1"),
            )

        def reply(self, request: Any) -> Any:
            calls.append(("reply", request))
            return SimpleNamespace(
                success=lambda: True,
                code=0,
                msg="ok",
                data=SimpleNamespace(message_id="om_reply_1"),
            )

    client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_MsgApi()))
    )
    tx = LarkApiFeishuTransport("app", "secret", client=client)
    assert isinstance(tx, IdempotentCardTransport)
    assert not isinstance(RecordedFeishuTransport(), IdempotentCardTransport)

    async def _run() -> None:
        key = "feishu:" + "t" * 40 + ":" + "f" * 40 + ":0"
        cid1 = await tx.send_card_idempotent(
            "oc_chat", "hello", idempotency_key=key
        )
        cid2 = await tx.send_card_idempotent(
            "om_parent", "hello", idempotency_key=key
        )
        assert cid1 == "om_new_1"
        assert cid2 == "om_reply_1"

    asyncio.run(_run())
    assert [op for op, _ in calls] == ["create", "reply"]
    from lark_oapi.core import JSON

    bodies = [json.loads(JSON.marshal(req.body)) for _, req in calls]
    queries = [dict(req.queries) for _, req in calls]
    uuids = [body.get("uuid") for body in bodies]
    assert uuids[0] and uuids[0] == uuids[1]
    assert len(str(uuids[0])) <= 50
    assert "uuid" not in queries[0]
    assert "uuid" not in queries[1]
    assert queries[0] == {"receive_id_type": "chat_id"}
    assert queries[1] == {}


# ---------------------------------------------------------------------------
# 2. Delivery fault tolerance + submit_plan Web need_decision dedup
# ---------------------------------------------------------------------------


async def test_submit_plan_emits_web_need_decision_once(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "plan_ev.db")
    ledger = storage.ledger
    try:
        await ledger.set_thread_execution_mode("feishu_dm:plan_ev", "plan")
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_plan_ev", "feishu_dm", "feishu_dm:plan_ev", "plan", RT_CARD
            )
        )
        assert dec.task is not None
        task = dec.task
        await ledger.mark_task_running(task.task_id)
        runtime = NikaToolRuntime()
        register_plan_tools(runtime, ledger)
        runtime.bind_session(
            SessionIdentity(
                task.session_id, task.task_id, "main", TaskKind.INGRESS
            )
        )
        res = await _submit_plan_impl(
            runtime,
            ledger,
            {"goal": "Deploy", "steps": ["run tests", "deploy"]},
            SimpleNamespace(session_id=task.session_id),  # type: ignore[arg-type]
        )
        assert isinstance(res, Completed)
        assert not res.is_error
        tx = RecordedFeishuTransport()
        deps = make_scheduler_deps(storage, StaticModelProvider(), runtime)
        deps.feishu_transport = tx
        running = await ledger.get_task(task.task_id)
        assert running is not None
        owner = TaskDeliveryOwner(running, deps)
        from nextloop import FinalMessage

        msg = FinalMessage(
            final_message_id="fm_plan_ev",
            session_id=task.session_id,
            content="计划已提交，请审批。",
            turn=1,
            step=2,
        )
        await owner.deliver(msg)
        await owner.deliver(msg)
        row = await ledger.get_task(task.task_id)
        assert row is not None and row.status == TaskStatus.NEED_DECISION
        kinds = [
            r[0]
            for r in ledger._conn.execute(
                "SELECT kind FROM output_events WHERE task_id = ?",
                (task.task_id,),
            )
        ]
        assert kinds.count("need_decision") == 1
        assert "final" not in kinds
        assert len(tx.final_card_texts) == 1
    finally:
        await storage.close()


async def test_transient_feishu_failure_preserves_local_state_then_drains(
    tmp_path: Path,
) -> None:
    tx = _FlakyTransport(fail=True)
    storage, deps = _make_deps(tmp_path, StaticModelProvider(), tx)
    ledger = storage.ledger
    sched = NikaScheduler(deps)
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_flaky", "feishu_dm", "feishu_dm:flaky", "go", RT_CARD
            )
        )
        assert dec.task is not None
        task = dec.task
        await ledger.mark_task_running(task.task_id)
        await ledger.record_report(
            task.task_id,
            ReportStatus.NEED_DECISION,
            "请批准高危命令",
            approval_scope=ApprovalScope.GIT_HOST_PUSH.value,
        )
        running = await ledger.get_task(task.task_id)
        assert running is not None
        from nextloop import FinalMessage

        await TaskDeliveryOwner(running, deps).deliver(
            FinalMessage(
                final_message_id="fm_flaky",
                session_id=task.session_id,
                content="请批准高危命令",
                turn=1,
                step=1,
            )
        )
        row = await ledger.get_task(task.task_id)
        assert row is not None and row.status == TaskStatus.NEED_DECISION
        assert row.waiting_approval_json
        assert await ledger.has_output_event(task.task_id, "need_decision")
        pending = await ledger.list_pending_outbox()
        assert len(pending) == 1 and pending[0].attempts == 1
        assert tx.final_card_texts == []

        tx.fail = False
        await sched.recover()
        assert await ledger.list_pending_outbox() == ()
        assert len(tx.final_card_texts) == 1
        assert "请批准高危命令" in tx.final_card_texts[0]
        status = ledger._conn.execute(
            "SELECT status FROM delivery_outbox"
        ).fetchone()[0]
        assert status == "acked"
        # Idempotent on repeated online recovery.
        await sched.recover()
        assert len(tx.final_card_texts) == 1
    finally:
        await sched.close()
        await storage.close()


# ---------------------------------------------------------------------------
# 3. Real SIGKILL subprocess recovery tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mode",
    [
        "plan_before_final",
        "report_before_final",
        "plan_after_final",
        "report_after_final",
    ],
)
def test_sigkill_approval_windows(tmp_path: Path, mode: str) -> None:
    home = tmp_path / mode
    home.mkdir()
    _spawn_and_kill(_child_approval_window, (str(home), mode))

    async def _verify() -> None:
        storage, deps = _make_deps(
            home, StaticModelProvider(), RecordedFeishuTransport()
        )
        sched = NikaScheduler(deps)
        try:
            await sched.recover()
            await asyncio.sleep(0.1)
        finally:
            await sched.close()
            await storage.close()

    asyncio.run(_verify())
    snap = _read_db(home / "nika.storage.db", f"feishu_dm:{mode}")
    task = snap["tasks"][0]
    kinds = [e["kind"] for e in snap["events"]]
    if mode.endswith("before_final"):
        assert task["status"] == "interrupted"
        assert task["waiting_approval_json"] == ""
        assert task["pending_approval_scope"] == ""
        assert "error" in kinds
        assert "state_sync" in kinds
        assert not any(e["kind"] == "need_decision" for e in snap["events"])
    else:
        assert task["status"] == "need_decision"
        brief = approval_brief_from_snapshot(task["waiting_approval_json"])
        assert brief is not None
        assert kinds.count("need_decision") == 1
        assert "delivery/committed" in snap["session_events"]
        assert not snap["session_events"].count("final/message") > 1
    terminal_kinds = [
        e["kind"]
        for e in snap["events"]
        if e["kind"] in ("final", "need_decision", "error")
    ]

    async def _recover_again() -> RecordedFeishuTransport:
        tx2 = RecordedFeishuTransport()
        storage, deps = _make_deps(home, StaticModelProvider(), tx2)
        sched = NikaScheduler(deps)
        try:
            await sched.recover()
        finally:
            await sched.close()
            await storage.close()
        return tx2

    tx2 = asyncio.run(_recover_again())
    snap2 = _read_db(home / "nika.storage.db", f"feishu_dm:{mode}")
    terminal_kinds2 = [
        e["kind"]
        for e in snap2["events"]
        if e["kind"] in ("final", "need_decision", "error")
    ]
    assert terminal_kinds2 == terminal_kinds
    assert tx2.final_card_texts == []
    assert snap2["tasks"][0]["status"] == snap["tasks"][0]["status"]


def test_sigkill_mid_send_uses_stable_uuid_and_never_duplicates_chunks(
    tmp_path: Path,
) -> None:
    home = tmp_path / "uuid_mid"
    home.mkdir()
    _spawn_and_kill(_child_mid_send_uuid, (str(home),))
    server_log = home / "feishu_server.jsonl"
    before_creates = [
        r for r in _jsonl_read(server_log) if r.get("op") == "create"
    ]
    assert len(before_creates) == 2

    async def _recover() -> None:
        # Reuse the same server-dedup transport without the kill switch.
        rows_seen: dict[str, str] = {
            str(r["uuid"]): str(r["card_id"])
            for r in before_creates
        }

        class _HealthyDedupTransport:
            async def send_card(self, channel_id: str, text: str) -> str:
                raise AssertionError("expected send_card_idempotent")

            async def patch_card(self, card_id: str, text: str) -> None:
                _jsonl_append(
                    server_log,
                    {"op": "patch", "card_id": card_id, "text": text},
                )

            async def reply_comment(
                self, doc_token: str, comment_id: str, text: str
            ) -> str:
                raise AssertionError("unexpected comment")

            async def patch_action_card(
                self,
                card_id: str,
                text: str,
                *,
                meta: CardMeta | None = None,
            ) -> None:
                _jsonl_append(
                    server_log,
                    {"op": "patch_action", "card_id": card_id, "text": text},
                )

            async def send_action_card(
                self,
                channel_id: str,
                text: str,
                *,
                meta: CardMeta | None = None,
            ) -> str:
                raise AssertionError("expected send_card_idempotent")

            async def send_card_idempotent(
                self,
                channel_id: str,
                text: str,
                *,
                idempotency_key: str,
                meta: CardMeta | None = None,
            ) -> str:
                if idempotency_key in rows_seen:
                    _jsonl_append(
                        server_log,
                        {"op": "dedup_hit", "uuid": idempotency_key},
                    )
                    return rows_seen[idempotency_key]
                cid = f"card_{len(rows_seen) + 1}"
                rows_seen[idempotency_key] = cid
                _jsonl_append(
                    server_log,
                    {
                        "op": "create",
                        "uuid": idempotency_key,
                        "card_id": cid,
                        "text": text,
                    },
                )
                return cid

        storage, deps = _make_deps(
            home, StaticModelProvider(), _HealthyDedupTransport()
        )
        sched = NikaScheduler(deps)
        try:
            await sched.recover()
            await sched.recover()
        finally:
            await sched.close()
            await storage.close()

    asyncio.run(_recover())
    creates = [r for r in _jsonl_read(server_log) if r.get("op") == "create"]
    assert len(creates) == 2, "server uuid must dedupe retried chunk card"
    snap = _read_db(home / "nika.storage.db", "feishu_dm:chunk_uuid")
    assert snap["tasks"][0]["status"] == "done"
    kinds = [e["kind"] for e in snap["events"]]
    assert kinds.count("final") == 1
    assert "delivery/committed" in snap["session_events"]
    assert all(r["status"] == "acked" for r in snap["outbox"])


@pytest.mark.parametrize("mode", ["nd", "done"])
def test_sigkill_offline_recover_then_online_drains_outbox(
    tmp_path: Path, mode: str
) -> None:
    home = tmp_path / f"offline_{mode}"
    home.mkdir()
    _spawn_and_kill(_child_pending_final, (str(home), mode))

    async def _offline() -> int:
        tx = _FlakyTransport(fail=True)
        storage, deps = _make_deps(home, StaticModelProvider(), tx)
        sched = NikaScheduler(deps)
        try:
            summary = await sched.recover_offline()
            assert summary.redelivered == 0
            return tx.hits
        finally:
            await sched.close()
            await storage.close()

    hits = asyncio.run(_offline())
    assert hits == 0, "recover_offline must never call external transport"
    mid = _read_db(home / "nika.storage.db", f"feishu_dm:off_{mode}")
    assert "delivery/unknown" not in mid["session_events"]
    assert len(mid["outbox"]) >= 1
    assert all(r["status"] == "pending" for r in mid["outbox"])

    async def _online() -> RecordedFeishuTransport:
        tx = RecordedFeishuTransport()
        storage, deps = _make_deps(home, StaticModelProvider(), tx)
        sched = NikaScheduler(deps)
        try:
            await sched.recover()
            await sched.recover()
        finally:
            await sched.close()
            await storage.close()
        return tx

    tx = asyncio.run(_online())
    assert len(tx.final_card_texts) == 1
    final = _read_db(home / "nika.storage.db", f"feishu_dm:off_{mode}")
    expected_status = "need_decision" if mode == "nd" else "done"
    assert final["tasks"][0]["status"] == expected_status
    if mode == "nd":
        assert final["tasks"][0]["waiting_approval_json"]
    assert all(r["status"] == "acked" for r in final["outbox"])


@pytest.mark.parametrize("mode", ["done", "nd"])
def test_sigkill_cross_turn_ghost_redelivery_never_poisons_new_task(
    tmp_path: Path, mode: str
) -> None:
    home = tmp_path / f"ghost_{mode}"
    home.mkdir()
    _spawn_and_kill(_child_ghost_turn1, (str(home), mode))
    _spawn_and_kill(_child_ghost_turn2, (str(home), mode))

    async def _recover() -> RecordedFeishuTransport:
        tx = RecordedFeishuTransport()
        storage, deps = _make_deps(home, StaticModelProvider(), tx)
        sched = NikaScheduler(deps)
        try:
            await sched.recover()
            await sched.recover()
        finally:
            await sched.close()
            await storage.close()
        return tx

    tx = asyncio.run(_recover())
    tk = f"feishu_dm:ghost_{mode}"
    snap = _read_db(home / "nika.storage.db", tk)
    assert len(snap["tasks"]) == 2
    task1, task2 = snap["tasks"]
    assert task1["status"] == "done"
    assert task2["status"] == "done"
    assert task2["summary"] == "SECOND_TURN_REPLY"
    old_text = (
        "TURN1_OLD_APPROVAL" if mode == "nd" else "TURN1_OLD_FINAL"
    )
    assert old_text not in task2["summary"]
    task2_finals = [
        e
        for e in snap["events"]
        if e["task_id"] == task2["task_id"] and e["kind"] == "final"
    ]
    assert len(task2_finals) == 1
    assert "SECOND_TURN_REPLY" in task2_finals[0]["payload_json"]
    assert len(tx.final_card_texts) == 1
    assert "SECOND_TURN_REPLY" in tx.final_card_texts[0]
    assert snap["session_events"].count("delivery/committed") == 2


def test_sigkill_async_reply_wake_recovers_interrupted_wake_once(
    tmp_path: Path,
) -> None:
    home = tmp_path / "async_c4"
    home.mkdir()
    _spawn_and_kill(_child_async_wake_created, (str(home),))
    _spawn_and_kill(_child_async_wake_mid_turn, (str(home),))

    async def _recover() -> None:
        storage, deps = _make_deps(
            home,
            StaticModelProvider("MAIN_WOKEN_REPLY"),
            RecordedFeishuTransport(),
        )
        sched = NikaScheduler(deps)
        try:
            await sched.recover()
            await asyncio.wait_for(sched.drain(), timeout=8)
            await sched.recover()
            await asyncio.sleep(0.1)
            tasks = await storage.ledger.list_tasks_for_thread(
                "feishu_dm:async_c4"
            )
            wakes = [
                t
                for t in tasks
                if str(t.origin_call_id or "").startswith("peer_reply_")
            ]
            assert len(wakes) == 1
            assert wakes[0].status == TaskStatus.DONE
            assert "MAIN_WOKEN_REPLY" in wakes[0].summary
            coder = next(
                t for t in tasks if t.specialist == SpecialistId.CODER
            )
            assert coder.reply_delivered_at is not None
            assert await storage.ledger.list_unwoken_detached_children() == ()
        finally:
            await sched.close()
            await storage.close()

    asyncio.run(_recover())


class _SlowParentProvider:
    async def complete(
        self, request: Any, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt
        user_texts = [
            m.content or "" for m in request.messages if m.role == "user"
        ]
        if any("（分身协作 ·" in t for t in user_texts):
            return ModelResponse(
                content="",
                tool_calls=(
                    ToolCall(
                        "rc1",
                        "report_task",
                        json.dumps(
                            {"status": "done", "summary": "ASYNC_CHILD_OK"}
                        ),
                        operation_id="op_rc1",
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        tool_texts = [
            m.content or "" for m in request.messages if m.role == "tool"
        ]
        if tool_texts:
            await asyncio.sleep(15)
            if cancel.is_set():
                return ModelResponse(
                    finish_reason=FinishReason.CANCELLED
                )
            return ModelResponse(
                content="PARENT_DONE", finish_reason=FinishReason.STOP
            )
        return ModelResponse(
            content="",
            tool_calls=(
                ToolCall(
                    "mp1",
                    "message_peer",
                    json.dumps(
                        {
                            "specialist": "coder",
                            "message": "异步干活",
                            "wait": False,
                        }
                    ),
                    operation_id="op_mp1",
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


def _child_async_parent_running(home_str: str) -> None:
    home = Path(home_str)

    async def _run() -> None:
        storage, deps = _make_deps(
            home, _SlowParentProvider(), RecordedFeishuTransport()
        )
        orig_append = storage.store.append

        async def _kill_after_child_commit(
            session_id: str,
            epoch: int,
            seq: int,
            events: Any,
            *a: Any,
            **kw: Any,
        ) -> Any:
            res = await orig_append(
                session_id, epoch, seq, events, *a, **kw
            )
            if any(
                getattr(e, "event_type", None)
                == EventType.DELIVERY_COMMITTED
                for e in events
            ):
                _sigkill()
            return res

        storage.store.append = _kill_after_child_commit
        sched = NikaScheduler(deps)
        await sched.ingest(
            IngressEnvelope(
                "ev_async_c5",
                "feishu_dm",
                "feishu_dm:async_c5",
                "派单",
                RT_CARD,
                requested_specialist="main",
            )
        )
        await asyncio.sleep(30)

    asyncio.run(_run())


def test_sigkill_async_reply_wakes_interrupted_parent_once(
    tmp_path: Path,
) -> None:
    home = tmp_path / "async_c5"
    home.mkdir()
    _spawn_and_kill(_child_async_parent_running, (str(home),))
    before = _read_db(home / "nika.storage.db", "feishu_dm:async_c5")
    main_before = next(
        t for t in before["tasks"] if t["specialist"] == "main"
    )
    assert main_before["status"] == "running"

    async def _recover() -> None:
        storage, deps = _make_deps(
            home,
            StaticModelProvider("MAIN_WOKEN_FROM_INTERRUPTED"),
            RecordedFeishuTransport(),
        )
        sched = NikaScheduler(deps)
        try:
            await sched.recover()
            await asyncio.wait_for(sched.drain(), timeout=8)
            await sched.recover()
            await asyncio.sleep(0.1)
            tasks = await storage.ledger.list_tasks_for_thread(
                "feishu_dm:async_c5"
            )
            wakes = [
                t
                for t in tasks
                if str(t.origin_call_id or "").startswith("peer_reply_")
            ]
            assert len(wakes) == 1
            assert wakes[0].status == TaskStatus.DONE
            assert "MAIN_WOKEN_FROM_INTERRUPTED" in (wakes[0].summary or "")
            assert await storage.ledger.list_unwoken_detached_children() == ()
        finally:
            await sched.close()
            await storage.close()

    asyncio.run(_recover())


async def test_steer_accepted_input_dedup_prevents_duplicate_wake(
    tmp_path: Path,
) -> None:
    storage, deps = _make_deps(
        tmp_path, StaticModelProvider(), RecordedFeishuTransport()
    )
    ledger, store = storage.ledger, storage.store
    sched = NikaScheduler(deps)
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_dedup_p",
                "feishu_dm",
                "feishu_dm:steer_dedup",
                "parent",
                RT_CARD,
            )
        )
        assert dec.task is not None
        parent = dec.task
        await ledger.set_task_status(parent.task_id, TaskStatus.DONE)
        child = await ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id=parent.task_id,
                origin_call_id="mp_steer_1",
                thread_key=parent.thread_key,
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.CODER,
                depth=1,
                prompt="child",
                async_wait=True,
            )
        )
        await ledger.set_task_status(child.task_id, TaskStatus.DONE)
        reply_id = f"peer_reply_{child.task_id}"
        epoch, seq, _ = await store.attach_writer(
            parent.session_id, force=True
        )
        await store.append(
            parent.session_id,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    turn=1,
                    step=0,
                    payload={
                        "input_id": reply_id,
                        "content": "[异步回包] already accepted",
                    },
                )
            ],
        )
        assert await ledger.has_accepted_input(parent.session_id, reply_id)
        await sched._deliver_async_reply(parent, child, "reply")
        wake = await ledger.get_child_by_call_id(child.task_id, reply_id)
        assert wake is None
        fresh = await ledger.get_task(child.task_id)
        assert fresh is not None and fresh.reply_delivered_at is not None
    finally:
        await sched.close()
        await storage.close()


# ---------------------------------------------------------------------------
# 4. Native nextloop APPROVAL_REQUESTED bridging
# ---------------------------------------------------------------------------


def _register_native_tool(runtime: NikaToolRuntime) -> list[str]:
    executed: list[str] = []

    async def _handler(args: Any, ctx: ToolContext) -> Completed:
        del ctx
        executed.append(str(args["target"]))
        return Completed(f"deployed {args['target']}")

    runtime.register(
        ToolSpec(
            name="gated_deploy",
            description="Deploy to target",
            parameters={
                "type": "object",
                "properties": {"target": {"type": "string"}},
                "required": ["target"],
                "additionalProperties": False,
            },
            effect=ToolEffect.NON_IDEMPOTENT,
            approval=ApprovalPolicy(version="v1"),
        ),
        _handler,
    )
    return executed


@pytest.mark.parametrize("mode", ["approve", "reject", "user_text"])
async def test_native_approval_bridging_modes(
    tmp_path: Path, mode: str
) -> None:
    storage, deps = _make_deps(
        tmp_path,
        StaticModelProvider(
            ModelResponse(
                content="",
                tool_calls=(
                    ToolCall(
                        "c_dep",
                        "gated_deploy",
                        json.dumps({"target": "prod"}),
                        operation_id="op_dep",
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            "DEPLOY_FINISHED_OK",
        ),
        RecordedFeishuTransport(),
    )
    executed = _register_native_tool(deps.runtime)
    deps.packs = {
        SpecialistId.MAIN: type(deps.packs[SpecialistId.MAIN])(
            specialist=SpecialistId.MAIN,
            tools=frozenset({"gated_deploy"}),
            skills=(),
            loop_config=LoopConfig(system_prompt="main"),
        )
    }
    sched = NikaScheduler(deps)
    tk = f"feishu_dm:native_{mode}"
    try:
        await sched.ingest(
            IngressEnvelope(
                f"ev_nat1_{mode}", "feishu_dm", tk, "部署生产", RT_CARD
            )
        )
        await asyncio.wait_for(sched.drain(), timeout=8)
        t1 = await storage.ledger.get_latest_card_agent(tk, "main")
        assert t1 is not None and t1.status == TaskStatus.NEED_DECISION
        assert t1.waiting_approval_json
        assert executed == []
        hist = await storage.store.load_recovery(t1.session_id)
        req = pending_approval(hist)
        assert req is not None

        if mode == "approve":
            res = await sched.apply_control(
                ControlAction(
                    event_id="ev_nat_app",
                    thread_key=tk,
                    action="decide",  # type: ignore[arg-type]
                    decision="approve",
                    source="feishu_card",
                )
            )
            assert res.get("ok") is True
            await asyncio.wait_for(sched.drain(), timeout=8)
            assert executed == ["prod"]
            tasks = await storage.ledger.list_tasks_for_thread(tk)
            assert [t.status for t in tasks] == [
                TaskStatus.DONE,
                TaskStatus.DONE,
            ]
            assert tasks[1].summary == "DEPLOY_FINISHED_OK"
        elif mode == "reject":
            res = await sched.apply_control(
                ControlAction(
                    event_id="ev_nat_rej",
                    thread_key=tk,
                    action="decide",  # type: ignore[arg-type]
                    decision="reject",
                    source="feishu_card",
                )
            )
            assert res.get("ok") is True
            await asyncio.wait_for(sched.drain(), timeout=8)
            assert executed == []
            row = await storage.ledger.get_task(t1.task_id)
            assert row is not None
            assert row.status == TaskStatus.FAILED
            assert row.stop_reason == "approval_reject"
            hist_after = await storage.store.load_recovery(t1.session_id)
            assert pending_approval(hist_after) is None
        else:
            await sched.ingest(
                IngressEnvelope(
                    "ev_nat_txt",
                    "feishu_dm",
                    tk,
                    "先别部署旧目标，直接回复我",
                    RT_CARD,
                )
            )
            await asyncio.wait_for(sched.drain(), timeout=8)
            assert executed == []
            tasks = await storage.ledger.list_tasks_for_thread(tk)
            assert [t.status for t in tasks] == [
                TaskStatus.DONE,
                TaskStatus.DONE,
            ]
            assert tasks[1].summary == "DEPLOY_FINISHED_OK"
            hist_after = await storage.store.load_recovery(t1.session_id)
            assert pending_approval(hist_after) is None
    finally:
        await sched.close()
        await storage.close()


async def test_redeliver_running_with_native_approval_becomes_need_decision(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "nat_crash.db")
    ledger, store = storage.ledger, storage.store
    tx = RecordedFeishuTransport()
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_nat_crash",
                "feishu_dm",
                "feishu_dm:nat_crash",
                "go",
                RT_CARD,
            )
        )
        assert dec.task is not None
        task = dec.task
        await ledger.mark_task_running(task.task_id)
        epoch, seq, _ = await store.attach_writer(task.session_id, force=True)
        events = [
            NewEvent(
                EventType.INPUT_ACCEPTED,
                turn=1,
                step=0,
                payload={"input_id": "ev_nat_crash", "content": "go"},
            ),
            NewEvent(EventType.TURN_START, turn=1, step=0),
            NewEvent(
                EventType.APPROVAL_REQUESTED,
                turn=1,
                step=1,
                payload={
                    "approval_id": "apr_crash_1",
                    "origin_turn": 1,
                    "origin_step": 1,
                    "items": [
                        {
                            "operation_id": "op_1",
                            "call_id": "c_1",
                            "name": "gated_deploy",
                            "arguments": '{"target":"prod"}',
                            "policy_version": "v1",
                            "schema_version": "1.0",
                        }
                    ],
                },
            ),
            NewEvent(
                EventType.TURN_END,
                turn=1,
                step=1,
                payload={"status": "approval_pending"},
            ),
        ]
        await store.append(task.session_id, epoch, seq + 1, events)
        assert (
            pending_final_messages(
                await store.load_recovery(task.session_id)
            )
            == ()
        )

        deps = make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime()
        )
        deps.feishu_transport = tx
        sched = NikaScheduler(deps)
        try:
            await sched.recover()
        finally:
            await sched.close()
        row = await ledger.get_task(task.task_id)
        assert row is not None and row.status == TaskStatus.NEED_DECISION
        assert row.waiting_approval_json
        assert await ledger.has_output_event(task.task_id, "need_decision")
        assert any("待拍板" in t for t in tx.final_card_texts)
    finally:
        await storage.close()

# ---------------------------------------------------------------------------
# 5. eval R1 regressions (uuid wire format, pre-persisted chunks, reject)
# ---------------------------------------------------------------------------


def test_lark_uuid_serialized_in_json_body_over_real_transport() -> None:
    import lark_oapi.api.im.v1.resource.message as msg_res
    from lark_oapi.core import JSON
    from lark_oapi.core.const import UTF_8
    from lark_oapi.core.model import RawResponse

    captured: list[dict[str, Any]] = []

    def _fake_execute(config: Any, request: Any, option: Any = None) -> Any:
        del config, option
        if "tenant_access_token" in str(request.uri):
            resp = RawResponse()
            resp.status_code = 200
            resp.headers = {}
            resp.content = (
                b'{"code":0,"tenant_access_token":"t_fake","expire":7200}'
            )
            return resp
        raw = (
            JSON.marshal(request.body).encode(UTF_8) if request.body else b""
        )
        captured.append(
            {
                "uri": str(request.uri),
                "queries": dict(request.queries),
                "body": json.loads(raw.decode("utf-8")) if raw else None,
            }
        )
        resp = RawResponse()
        resp.status_code = 200
        resp.headers = {}
        resp.content = b'{"code":0,"msg":"ok","data":{"message_id":"om_1"}}'
        return resp

    tx = LarkApiFeishuTransport(app_id="cli_t", app_secret="sec_t")
    orig = msg_res.Transport.execute
    msg_res.Transport.execute = _fake_execute
    try:
        asyncio.run(
            tx.send_card_idempotent(
                "oc_1", '{"text":"hi"}', idempotency_key="feishu:t1:m1:0"
            )
        )
        asyncio.run(
            tx.send_card_idempotent(
                "om_p", '{"text":"re"}', idempotency_key="feishu:t1:m1:1"
            )
        )
    finally:
        msg_res.Transport.execute = orig

    assert len(captured) == 2
    assert captured[0]["body"]["uuid"] == "feishu:t1:m1:0"
    assert captured[0]["queries"] == {"receive_id_type": "chat_id"}
    assert captured[1]["body"]["uuid"] == "feishu:t1:m1:1"
    assert "uuid" not in captured[1]["queries"]


class _ChunkFlakyIdempotentTransport(IdempotentCardTransport):
    def __init__(self, *, fail_chunk: int) -> None:
        self.fail_chunk = fail_chunk
        self.failed = False
        self.sent_keys: list[str] = []
        self.sent_texts: list[str] = []

    async def send_action_card(
        self,
        channel_id: str,
        text: str,
        *,
        meta: CardMeta | None = None,
    ) -> str:
        return await self.send_card_idempotent(
            channel_id, text, idempotency_key="feishu:head:fm:0", meta=meta
        )

    async def patch_action_card(
        self,
        card_id: str,
        text: str,
        *,
        meta: CardMeta | None = None,
    ) -> None:
        await self.send_card_idempotent(
            card_id, text, idempotency_key="feishu:task:fm_mc_r1:0", meta=meta
        )

    async def send_card(self, channel_id: str, text: str) -> str:
        return await self.send_card_idempotent(
            channel_id, text, idempotency_key="feishu:head:fm:0"
        )

    async def patch_card(self, card_id: str, text: str) -> None:
        await self.patch_action_card(card_id, text)

    async def send_card_idempotent(
        self,
        channel_id: str,
        text: str,
        *,
        idempotency_key: str,
        meta: CardMeta | None = None,
    ) -> str:
        del channel_id, meta
        idx = int(idempotency_key.rsplit(":", 1)[1])
        if idx == self.fail_chunk and not self.failed:
            self.failed = True
            raise RuntimeError(f"transient chunk {idx} error")
        if idempotency_key not in self.sent_keys:
            self.sent_keys.append(idempotency_key)
            self.sent_texts.append(text)
        return f"om_{idx}"


@pytest.mark.parametrize("fail_chunk", [0, 1])
@pytest.mark.parametrize("with_bridge", [False, True])
async def test_multichunk_transient_error_persists_all_intents_and_recovers(
    tmp_path: Path, fail_chunk: int, with_bridge: bool
) -> None:
    from nextloop import FinalMessage

    from nika.im.feishu import LiveStatusCardSession, PreviewProgressBridge
    from nika.im.feishu_markdown import chunk_feishu_text

    long_text = "\n\n".join(
        f"Para {i:03d} " + ("alpha-beta-gamma-" * 18) for i in range(30)
    )
    expected_chunks = chunk_feishu_text(long_text, limit=2000)
    assert len(expected_chunks) >= 4

    tx = _ChunkFlakyIdempotentTransport(fail_chunk=fail_chunk)
    storage, deps = _make_deps(tmp_path, StaticModelProvider(), tx)
    ledger = storage.ledger
    sched = NikaScheduler(deps)
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                f"ev_mc_{fail_chunk}_{with_bridge}",
                "feishu_dm",
                "feishu_dm:mc_r1",
                "go",
                RT_CARD,
            )
        )
        assert dec.task is not None
        task = dec.task
        await ledger.mark_task_running(task.task_id)
        if with_bridge:
            await ledger.set_live_card_id(task.task_id, "card_live_mc")
        running = await ledger.get_task(task.task_id)
        assert running is not None
        bridge = None
        if with_bridge:
            card = LiveStatusCardSession(
                transport=tx,  # type: ignore[arg-type]
                channel_id="oc_p2_s3",
                thread_key=task.thread_key,
                card_id="card_live_mc",
            )
            bridge = PreviewProgressBridge(card)
        owner = TaskDeliveryOwner(running, deps, bridge)
        await owner.deliver(
            FinalMessage(
                final_message_id="fm_mc_r1",
                session_id=task.session_id,
                content=long_text,
                turn=1,
                step=1,
            )
        )
        if bridge is not None:
            await bridge.flush()

        all_rows = ledger._conn.execute(
            "SELECT chunk_index, status FROM delivery_outbox "
            "ORDER BY chunk_index"
        ).fetchall()
        assert len(all_rows) == len(expected_chunks)
        pending = await ledger.list_pending_outbox()
        # LiveStatusCardSession falls back to send when head patch fails.
        if with_bridge and fail_chunk == 0:
            assert pending == ()
        else:
            assert len(pending) == len(expected_chunks) - fail_chunk

        await sched.recover()
        assert await ledger.list_pending_outbox() == ()
        extra_texts = [
            t
            for t, k in zip(tx.sent_texts, tx.sent_keys, strict=True)
            if not k.endswith(":0")
        ]
        if not with_bridge:
            assert tx.sent_texts == expected_chunks
        else:
            assert extra_texts == expected_chunks[1:]
        assert len(tx.sent_keys) == len(set(tx.sent_keys))
    finally:
        await sched.close()
        await storage.close()


async def test_recovered_native_approval_reject_cancels_without_model_call(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "nat_reject.db")
    ledger, store = storage.ledger, storage.store
    model_calls = 0

    class _CountingProvider(StaticModelProvider):
        async def complete(
            self, request: Any, *, attempt: int, cancel: Any
        ) -> Any:
            nonlocal model_calls
            model_calls += 1
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_nat_rej_r1",
                "feishu_dm",
                "feishu_dm:nat_rej_r1",
                "deploy",
                RT_CARD,
            )
        )
        assert dec.task is not None
        task = dec.task
        await ledger.mark_task_running(task.task_id)
        epoch, seq, _ = await store.attach_writer(task.session_id, force=True)
        await store.append(
            task.session_id,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    turn=1,
                    step=0,
                    payload={"input_id": "ev_nat_rej_r1", "content": "deploy"},
                ),
                NewEvent(EventType.TURN_START, turn=1, step=0),
                NewEvent(
                    EventType.APPROVAL_REQUESTED,
                    turn=1,
                    step=1,
                    payload={
                        "approval_id": "apr_rej_r1",
                        "origin_turn": 1,
                        "origin_step": 1,
                        "items": [
                            {
                                "operation_id": "op_rej_1",
                                "call_id": "c_rej_1",
                                "name": "gated_deploy",
                                "arguments": '{"target":"prod"}',
                                "policy_version": "v1",
                                "schema_version": "1.0",
                            }
                        ],
                    },
                ),
                NewEvent(
                    EventType.TURN_END,
                    turn=1,
                    step=1,
                    payload={"status": "approval_pending"},
                ),
            ],
        )
        deps = make_scheduler_deps(
            storage, _CountingProvider("SHOULD_NOT_RUN"), NikaToolRuntime()
        )
        deps.feishu_transport = RecordedFeishuTransport()
        sched = NikaScheduler(deps)
        try:
            await sched.recover()
            # Simulate fresh loop with no prior run/resume registration.
            sched._loop._stores.clear()
            assert task.session_id not in sched._loop._stores
            assert await ledger.has_pending_native_approval(task.session_id)
            res = await sched.apply_control(
                ControlAction(
                    event_id="ev_rej_r1_ctl",
                    thread_key=task.thread_key,
                    action="decide",  # type: ignore[arg-type]
                    decision="reject",
                    source="feishu_card",
                    approval_id=task.task_id,
                )
            )
            assert res.get("ok") is True
            assert model_calls == 0
            hist = await store.load_recovery(task.session_id)
            assert pending_approval(hist) is None
            kinds = [str(e.event_type.value) for e in hist]
            assert "approval/cancelled" in kinds
            assert not await ledger.has_pending_native_approval(
                task.session_id
            )
        finally:
            await sched.close()
    finally:
        await storage.close()


@pytest.mark.parametrize(
    "terminal_type",
    [
        EventType.APPROVAL_GRANTED,
        EventType.APPROVAL_REJECTED,
        EventType.APPROVAL_CANCELLED,
    ],
)
async def test_has_pending_native_approval_tracks_terminal_events(
    tmp_path: Path, terminal_type: EventType
) -> None:
    storage = build_ledger_store(tmp_path / "nat_probe.db")
    ledger, store = storage.ledger, storage.store
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_probe", "feishu_dm", "feishu_dm:probe", "hi", RT_CARD
            )
        )
        assert dec.task is not None
        sid = dec.task.session_id
        epoch, seq, _ = await store.attach_writer(sid, force=True)
        req_event = NewEvent(
            EventType.APPROVAL_REQUESTED,
            turn=1,
            step=1,
            payload={
                "approval_id": "apr_p1",
                "origin_turn": 1,
                "origin_step": 1,
                "items": [
                    {
                        "operation_id": "op_p1",
                        "call_id": "c_p1",
                        "name": "gated",
                        "arguments": "{}",
                        "policy_version": "v1",
                        "schema_version": "1.0",
                    }
                ],
            },
        )
        committed = await store.append(sid, epoch, seq + 1, [req_event])
        assert await ledger.has_pending_native_approval(sid) is True
        close_event = NewEvent(
            terminal_type,
            turn=1,
            step=2,
            payload={
                "approval_id": "apr_p1",
                "origin_turn": 1,
                "origin_step": 1,
                "items": [],
                "decisions": {},
            },
        )
        await store.append(sid, epoch, committed[-1].seq + 1, [close_event])
        assert await ledger.has_pending_native_approval(sid) is False
    finally:
        await storage.close()


async def test_notify_failure_twice_creates_distinct_intents_and_retries_reuse(
    tmp_path: Path,
) -> None:
    tx = _FlakyTransport(fail=False)
    storage, deps = _make_deps(tmp_path, StaticModelProvider(), tx)
    ledger = storage.ledger
    sched = NikaScheduler(deps)
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_err_r1", "feishu_dm", "feishu_dm:err_r1", "go", RT_CARD
            )
        )
        assert dec.task is not None
        tid = dec.task.task_id
        await ledger.mark_task_running(tid)
        await ledger.set_task_status(tid, TaskStatus.FAILED, stop_reason="")
        t1 = await ledger.get_task(tid)
        assert t1 is not None
        await TaskDeliveryOwner(t1, deps).notify_failure("FIRST_ERROR")
        rows1 = await ledger.list_pending_outbox()
        assert rows1 == ()
        assert len(tx.final_card_texts) == 1

        t2 = await ledger.get_task(tid)
        assert t2 is not None
        tx.fail = True
        owner2 = TaskDeliveryOwner(t2, deps)
        with pytest.raises(RuntimeError, match="429"):
            await owner2.notify_failure("SECOND_ERROR")
        pending2 = await ledger.list_pending_outbox()
        assert len(pending2) == 1
        tx.fail = False
        await sched.recover()
        all_rows = ledger._conn.execute(
            "SELECT idempotency_key, status FROM delivery_outbox "
            "ORDER BY created_at"
        ).fetchall()
        assert len(all_rows) == 2
        assert all(r["status"] == "sent" for r in all_rows)
        assert (
            all_rows[0]["idempotency_key"] != all_rows[1]["idempotency_key"]
        )
        assert len(tx.final_card_texts) == 2
    finally:
        await sched.close()
        await storage.close()


# ---------------------------------------------------------------------------
# 6. Blind-review regressions (ghost cards, retry pump, migration, wake)
# ---------------------------------------------------------------------------


async def test_decided_or_interrupted_approval_never_sends_ghost_card(
    tmp_path: Path,
) -> None:
    from nextloop import FinalMessage

    for mode in ("approve", "interrupted"):
        tx = _FlakyTransport(fail=True)
        storage, deps = _make_deps(
            tmp_path / mode, StaticModelProvider(), tx
        )
        ledger = storage.ledger
        sched = NikaScheduler(deps)
        try:
            dec = await ledger.accept_ingress(
                IngressEnvelope(
                    f"ev_ghost_{mode}",
                    "feishu_dm",
                    f"feishu_dm:ghost_{mode}",
                    "plan",
                    RT_CARD,
                )
            )
            assert dec.task is not None
            task = dec.task
            await ledger.mark_task_running(task.task_id)
            await ledger.record_report(
                task.task_id,
                ReportStatus.NEED_DECISION,
                "Plan awaiting approval",
                approval_scope=ApprovalScope.PLAN_APPROVAL.value,
            )
            running = await ledger.get_task(task.task_id)
            assert running is not None
            await TaskDeliveryOwner(running, deps).deliver(
                FinalMessage(
                    final_message_id=f"fm_ghost_{mode}",
                    session_id=task.session_id,
                    content="Plan awaiting approval",
                    turn=1,
                    step=1,
                )
            )
            pending = await ledger.list_pending_outbox()
            assert len(pending) == 1
            assert pending[0].kind == "need_decision"
            tx.fail = False
            if mode == "approve":
                res = await sched.apply_control(
                    ControlAction(
                        event_id="ev_ghost_ctl",
                        thread_key=task.thread_key,
                        action="decide",  # type: ignore[arg-type]
                        decision="approve",
                        source="web",
                        approval_id=task.task_id,
                    )
                )
                assert res.get("ok") is True
                assert await ledger.list_pending_outbox() == ()
            else:
                await ledger.set_task_status(
                    task.task_id, TaskStatus.INTERRUPTED
                )
                before = len(tx.final_card_texts)
                await sched.recover()
                assert await ledger.list_pending_outbox() == ()
                assert len(tx.final_card_texts) == before
            rows = ledger._conn.execute(
                "SELECT status FROM delivery_outbox WHERE task_id = ?",
                (task.task_id,),
            ).fetchall()
            assert all(r["status"] == "superseded" for r in rows)
        finally:
            await sched.close()
            await storage.close()


async def test_runtime_outbox_retry_pump_drains_without_restart(
    tmp_path: Path,
) -> None:
    from nextloop import FinalMessage

    tx = _FlakyTransport(fail=True)
    storage, deps = _make_deps(tmp_path, StaticModelProvider(), tx)
    ledger = storage.ledger
    sched = NikaScheduler(deps)
    sched._outbox_retry_initial_delay = 0.02
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_pump", "feishu_dm", "feishu_dm:pump", "hi", RT_CARD
            )
        )
        assert dec.task is not None
        task = dec.task
        await ledger.mark_task_running(task.task_id)
        running = await ledger.get_task(task.task_id)
        assert running is not None
        await TaskDeliveryOwner(running, deps).deliver(
            FinalMessage(
                final_message_id="fm_pump",
                session_id=task.session_id,
                content="retry me",
                turn=1,
                step=1,
            )
        )
        pending = await ledger.list_pending_outbox()
        assert len(pending) == 1
        tx.fail = False
        for _ in range(50):
            if not await ledger.list_pending_outbox():
                break
            await asyncio.sleep(0.02)
        assert await ledger.list_pending_outbox() == ()
        assert "retry me" in tx.final_card_texts
        await asyncio.sleep(0.08)
        assert sched._outbox_retry_task is not None
        assert sched._outbox_retry_task.done()
    finally:
        await sched.close()
        await storage.close()


def test_v17_migration_deduplicates_existing_peer_reply_rows(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "mig_dup.db"

    async def _seed() -> None:
        storage = build_ledger_store(db_path)
        ledger = storage.ledger
        try:
            dec = await ledger.accept_ingress(
                IngressEnvelope(
                    "ev_mig_p", "feishu_dm", "feishu_dm:mig_dup", "hi", RT_CARD
                )
            )
            assert dec.task is not None
            parent = dec.task
            child = await ledger.create_card_agent_task_unstopped(
                ChildTaskSpec(
                    parent_task_id=parent.task_id,
                    origin_event_id="ev_mig_p",
                    origin_call_id="call_mig_1",
                    thread_key=parent.thread_key,
                    kind=TaskKind.DISPATCH,
                    specialist=SpecialistId.EVAL,
                    depth=1,
                    prompt="sub",
                    reply_target=RT_CARD,
                )
            )
            assert child is not None
            await ledger.promote_dispatch_async(child.task_id)
            conn = ledger._conn
            conn.execute("DROP INDEX tasks_peer_reply_call_idx")
            now = "2026-12-12T00:00:00Z"
            for tid in ("task_dup_old", "task_dup_new"):
                conn.execute(
                    "INSERT INTO tasks ("
                    "task_id, thread_key, session_id, parent_task_id, "
                    "origin_event_id, origin_call_id, kind, specialist, "
                    "depth, prompt, status, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, 'peer_reply_dup', 'dispatch', "
                    "'main', 0, 'wake', ?, ?, ?)",
                    (
                        tid,
                        parent.thread_key,
                        parent.session_id,
                        child.task_id,
                        "ev_mig_p",
                        "queued" if tid == "task_dup_new" else "interrupted",
                        now,
                        now,
                    ),
                )
            conn.execute("PRAGMA user_version = 16")
            conn.commit()
        finally:
            await storage.close()

    asyncio.run(_seed())

    async def _verify() -> None:
        storage = build_ledger_store(db_path)
        try:
            rows = storage.ledger._conn.execute(
                "SELECT task_id, origin_call_id FROM tasks "
                "WHERE task_id IN ('task_dup_old', 'task_dup_new')"
            ).fetchall()
            by_id = {r["task_id"]: r["origin_call_id"] for r in rows}
            assert by_id["task_dup_new"] == "peer_reply_dup"
            assert by_id["task_dup_old"] == ""
        finally:
            await storage.close()

    asyncio.run(_verify())


async def test_recover_native_approval_backfills_outbox_when_web_event_exists(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "nat_gap.db")
    ledger, store = storage.ledger, storage.store
    tx = RecordedFeishuTransport()
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_gap", "feishu_dm", "feishu_dm:gap", "deploy", RT_CARD
            )
        )
        assert dec.task is not None
        task = dec.task
        await ledger.mark_task_running(task.task_id)
        epoch, seq, _ = await store.attach_writer(task.session_id, force=True)
        await store.append(
            task.session_id,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    turn=1,
                    step=0,
                    payload={"input_id": "ev_gap", "content": "deploy"},
                ),
                NewEvent(EventType.TURN_START, turn=1, step=0),
                NewEvent(
                    EventType.APPROVAL_REQUESTED,
                    turn=1,
                    step=1,
                    payload={
                        "approval_id": "apr_gap",
                        "origin_turn": 1,
                        "origin_step": 1,
                        "items": [
                            {
                                "operation_id": "op_gap",
                                "call_id": "c_gap",
                                "name": "gated",
                                "arguments": "{}",
                                "policy_version": "v1",
                                "schema_version": "1.0",
                            }
                        ],
                    },
                ),
                NewEvent(
                    EventType.TURN_END,
                    turn=1,
                    step=1,
                    payload={"status": "approval_pending"},
                ),
            ],
        )
        await ledger.set_task_status(task.task_id, TaskStatus.NEED_DECISION)
        # Simulate SIGKILL after Web event commit, before outbox insert.
        from nika.runtime.events import OutputEventBus

        bus = OutputEventBus(ledger)
        await bus.emit(
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist="main",
            kind="need_decision",
            payload={"text": "approval pending", "final_message_id": ""},
        )
        assert await ledger.list_pending_outbox() == ()
        deps = make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime()
        )
        deps.feishu_transport = tx
        sched = NikaScheduler(deps)
        try:
            await sched.recover()
            assert await ledger.list_pending_outbox() == ()
            assert any("待拍板" in t or "批准" in t for t in tx.final_card_texts)
            evs = await ledger.list_output_events(task.thread_key)
            assert len([e for e in evs if e.kind == "need_decision"]) == 1
        finally:
            await sched.close()
    finally:
        await storage.close()


async def test_notify_failure_same_error_retry_reuses_deterministic_key(
    tmp_path: Path,
) -> None:
    tx = _FlakyTransport(fail=True)
    storage, deps = _make_deps(tmp_path, StaticModelProvider(), tx)
    ledger = storage.ledger
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_det_err", "feishu_dm", "feishu_dm:det_err", "go", RT_CARD
            )
        )
        assert dec.task is not None
        tid = dec.task.task_id
        await ledger.mark_task_running(tid)
        await ledger.set_task_status(tid, TaskStatus.INTERRUPTED)
        t1 = await ledger.get_task(tid)
        assert t1 is not None
        with pytest.raises(RuntimeError, match="429"):
            await TaskDeliveryOwner(t1, deps).notify_failure("SAME_ERROR")
        tx.fail = False
        await TaskDeliveryOwner(t1, deps).notify_failure("SAME_ERROR")
        assert await ledger.list_pending_outbox() == ()
        assert len(tx.final_card_texts) == 1
        await TaskDeliveryOwner(t1, deps).notify_failure("DIFFERENT_ERROR")
        assert len(tx.final_card_texts) == 2
        rows = ledger._conn.execute(
            "SELECT idempotency_key FROM delivery_outbox WHERE task_id = ?",
            (tid,),
        ).fetchall()
        assert len(rows) == 2
    finally:
        await storage.close()


async def test_reject_native_approval_does_not_leak_loop_store(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "nat_leak.db")
    ledger, store = storage.ledger, storage.store
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_leak", "feishu_dm", "feishu_dm:leak", "deploy", RT_CARD
            )
        )
        assert dec.task is not None
        task = dec.task
        await ledger.mark_task_running(task.task_id)
        epoch, seq, _ = await store.attach_writer(task.session_id, force=True)
        await store.append(
            task.session_id,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    turn=1,
                    step=0,
                    payload={"input_id": "ev_leak", "content": "deploy"},
                ),
                NewEvent(EventType.TURN_START, turn=1, step=0),
                NewEvent(
                    EventType.APPROVAL_REQUESTED,
                    turn=1,
                    step=1,
                    payload={
                        "approval_id": "apr_leak",
                        "origin_turn": 1,
                        "origin_step": 1,
                        "items": [
                            {
                                "operation_id": "op_leak",
                                "call_id": "c_leak",
                                "name": "gated",
                                "arguments": "{}",
                                "policy_version": "v1",
                                "schema_version": "1.0",
                            }
                        ],
                    },
                ),
                NewEvent(
                    EventType.TURN_END,
                    turn=1,
                    step=1,
                    payload={"status": "approval_pending"},
                ),
            ],
        )
        deps = make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime()
        )
        deps.feishu_transport = RecordedFeishuTransport()
        sched = NikaScheduler(deps)
        try:
            await sched.recover()
            sched._loop._stores.clear()
            res = await sched.apply_control(
                ControlAction(
                    event_id="ev_leak_ctl",
                    thread_key=task.thread_key,
                    action="decide",  # type: ignore[arg-type]
                    decision="reject",
                    source="feishu_card",
                    approval_id=task.task_id,
                )
            )
            assert res.get("ok") is True
            hist = await store.load_recovery(task.session_id)
            assert pending_approval(hist) is None
            assert task.session_id not in sched._loop._stores
        finally:
            await sched.close()
    finally:
        await storage.close()


async def test_async_reply_checks_accepted_input_without_latest_agent(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "wake_dedup.db")
    ledger, store = storage.ledger, storage.store
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_wake_p", "feishu_dm", "feishu_dm:wake_p", "hi", RT_CARD
            )
        )
        assert dec.task is not None
        parent = dec.task
        await ledger.mark_task_running(parent.task_id)
        await ledger.settle_delivered(parent.task_id, "fm_p", "ok")
        child = await ledger.create_card_agent_task_unstopped(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id="ev_wake_p",
                origin_call_id="call_w1",
                thread_key=parent.thread_key,
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.EVAL,
                depth=1,
                prompt="sub",
                reply_target=RT_CARD,
            )
        )
        assert child is not None
        await ledger.promote_dispatch_async(child.task_id)
        await ledger.set_task_status(child.task_id, TaskStatus.DONE)
        # input/accepted already persisted in main session before SIGKILL,
        # while reply_delivered_at is still NULL and get_latest_card_agent
        # cannot see an active resident agent.
        epoch, seq, _ = await store.attach_writer(parent.session_id, force=True)
        await store.append(
            parent.session_id,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    turn=2,
                    step=0,
                    payload={
                        "input_id": f"peer_reply_{child.task_id}",
                        "content": "steered reply",
                    },
                )
            ],
        )
        deps = make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime()
        )
        sched = NikaScheduler(deps)
        try:
            async def _none_agent(*_a: Any, **_kw: Any) -> None:
                return None

            any_ledger = cast(Any, sched._deps.ledger)
            any_ledger.get_latest_card_agent = _none_agent
            await sched._deliver_async_reply(parent, child, "reply body")
            wake = await ledger.get_child_by_call_id(
                child.task_id, f"peer_reply_{child.task_id}"
            )
            assert wake is None
            fresh = await ledger.get_task(child.task_id)
            assert fresh is not None and fresh.reply_delivered_at is not None
        finally:
            await sched.close()
    finally:
        await storage.close()


async def test_async_reply_claim_serializes_steer_vs_wake(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "wake_claim.db")
    ledger = storage.ledger
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_wc_p", "feishu_dm", "feishu_dm:wc_p", "hi", RT_CARD
            )
        )
        assert dec.task is not None
        parent = dec.task
        await ledger.mark_task_running(parent.task_id)
        child = await ledger.create_card_agent_task_unstopped(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id="ev_wc_p",
                origin_call_id="call_wc",
                thread_key=parent.thread_key,
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.EVAL,
                depth=1,
                prompt="sub",
                reply_target=RT_CARD,
            )
        )
        assert child is not None
        await ledger.promote_dispatch_async(child.task_id)
        await ledger.set_task_status(child.task_id, TaskStatus.DONE)
        deps = make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime()
        )
        sched = NikaScheduler(deps)
        steer_calls = 0

        async def _fake_steer(
            sid: str, text: str, *, input_id: str | None = None
        ) -> bool:
            nonlocal steer_calls
            steer_calls += 1
            return False

        try:
            sched._loop.steer = _fake_steer  # type: ignore[method-assign, assignment]
            orig_claim = ledger.claim_async_reply_delivery

            async def _concurrent_wake_wins(task_id: str) -> bool:
                assert task_id == child.task_id
                # Simulate recover() inserting the wake task first.
                await ledger.create_async_reply_wake(
                    ChildTaskSpec(
                        parent_task_id=child.task_id,
                        origin_event_id=parent.task_id,
                        origin_call_id=f"peer_reply_{child.task_id}",
                        thread_key=parent.thread_key,
                        kind=TaskKind.DISPATCH,
                        specialist=SpecialistId.MAIN,
                        depth=0,
                        prompt="concurrent wake",
                        reply_target=RT_CARD,
                    )
                )
                return await orig_claim(task_id)

            any_ledger = cast(Any, ledger)
            any_ledger.claim_async_reply_delivery = _concurrent_wake_wins
            await sched._deliver_async_reply(parent, child, "reply body")
            assert steer_calls == 0
            wake = await ledger.get_child_by_call_id(
                child.task_id, f"peer_reply_{child.task_id}"
            )
            assert wake is not None

            # Fresh child: steer returns False (turn closed), claim must be
            # released so create_async_reply_wake can queue the wake task.
            child2 = await ledger.create_card_agent_task_unstopped(
                ChildTaskSpec(
                    parent_task_id=parent.task_id,
                    origin_event_id="ev_wc_p",
                    origin_call_id="call_wc2",
                    thread_key=parent.thread_key,
                    kind=TaskKind.DISPATCH,
                    specialist=SpecialistId.EVAL,
                    depth=1,
                    prompt="sub2",
                    reply_target=RT_CARD,
                )
            )
            assert child2 is not None
            await ledger.promote_dispatch_async(child2.task_id)
            await ledger.set_task_status(child2.task_id, TaskStatus.DONE)
            any_ledger.claim_async_reply_delivery = orig_claim
            await sched._deliver_async_reply(parent, child2, "reply body 2")
            assert steer_calls == 1
            wake2 = await ledger.get_child_by_call_id(
                child2.task_id, f"peer_reply_{child2.task_id}"
            )
            assert wake2 is not None and wake2.status == TaskStatus.QUEUED
        finally:
            await sched.close()
    finally:
        await storage.close()


async def _make_async_pair(
    storage: Any, tag: str
) -> tuple[Any, Any]:
    ledger = storage.ledger
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            f"ev_{tag}", "feishu_dm", f"feishu_dm:{tag}", "hi", RT_CARD
        )
    )
    assert dec.task is not None
    parent = dec.task
    await ledger.mark_task_running(parent.task_id)
    child = await ledger.create_card_agent_task_unstopped(
        ChildTaskSpec(
            parent_task_id=parent.task_id,
            origin_event_id=f"ev_{tag}",
            origin_call_id=f"call_{tag}",
            thread_key=parent.thread_key,
            kind=TaskKind.DISPATCH,
            specialist=SpecialistId.EVAL,
            depth=1,
            prompt="sub",
            reply_target=RT_CARD,
        )
    )
    assert child is not None
    await ledger.promote_dispatch_async(child.task_id)
    await ledger.set_task_status(child.task_id, TaskStatus.DONE)
    return parent, child


async def test_async_reply_claim_survives_kill_and_cancel(
    tmp_path: Path,
) -> None:
    # Case A: SIGKILL after claim, before steer commits input/accepted.
    storage = build_ledger_store(tmp_path / "kill_claim.db")
    ledger = storage.ledger
    try:
        parent, child = await _make_async_pair(storage, "kc")
        await ledger.settle_delivered(parent.task_id, "fm_kc", "done")
        deps = make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime()
        )
        sched = NikaScheduler(deps)
        try:
            claimed = await ledger.claim_async_reply_delivery(child.task_id)
            assert claimed is True
            # Simulate daemon restart.
            await sched.recover()
            for _ in range(50):
                if await ledger.get_child_by_call_id(
                    child.task_id, f"peer_reply_{child.task_id}"
                ):
                    break
                await asyncio.sleep(0.02)
            wake = await ledger.get_child_by_call_id(
                child.task_id, f"peer_reply_{child.task_id}"
            )
            assert wake is not None and wake.status in (
                TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.DONE
            )
        finally:
            await sched.close()
    finally:
        await storage.close()

    # Case B: CancelledError raised inside steer while claim is held.
    storage2 = build_ledger_store(tmp_path / "cancel_claim.db")
    ledger2 = storage2.ledger
    try:
        parent2, child2 = await _make_async_pair(storage2, "cc")
        deps2 = make_scheduler_deps(
            storage2, StaticModelProvider(), NikaToolRuntime()
        )
        sched2 = NikaScheduler(deps2)

        async def _cancel_steer(
            sid: str, text: str, *, input_id: str | None = None
        ) -> bool:
            raise asyncio.CancelledError()

        try:
            sched2._loop.steer = _cancel_steer  # type: ignore[method-assign, assignment]
            with pytest.raises(asyncio.CancelledError):
                await sched2._deliver_async_reply(parent2, child2, "body")
            fresh = await ledger2.get_task(child2.task_id)
            assert fresh is not None and fresh.reply_delivered_at is None

            async def _closed_steer(
                sid: str, text: str, *, input_id: str | None = None
            ) -> bool:
                return False

            sched2._loop.steer = _closed_steer  # type: ignore[method-assign, assignment]
            await sched2._deliver_async_reply(parent2, child2, "body")
            wake2 = await ledger2.get_child_by_call_id(
                child2.task_id, f"peer_reply_{child2.task_id}"
            )
            assert wake2 is not None and wake2.status == TaskStatus.QUEUED
        finally:
            await sched2.close()
    finally:
        await storage2.close()


async def test_outbox_drain_lock_serializes_and_supersedes_orphans(
    tmp_path: Path,
) -> None:
    from nextloop import FinalMessage

    calls = 0
    in_flight = 0
    max_in_flight = 0

    class _SlowTransport(RecordedFeishuTransport):
        async def send_action_card(
            self,
            channel_id: str,
            text: str,
            *,
            meta: CardMeta | None = None,
        ) -> str:
            nonlocal calls, in_flight, max_in_flight
            calls += 1
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            await asyncio.sleep(0.05)
            in_flight -= 1
            return await super().send_action_card(
                channel_id, text, meta=meta
            )

    tx = _SlowTransport()
    storage, deps = _make_deps(tmp_path, StaticModelProvider(), tx)
    ledger = storage.ledger
    sched = NikaScheduler(deps)
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_lock", "feishu_dm", "feishu_dm:lock", "hi", RT_CARD
            )
        )
        assert dec.task is not None
        task = dec.task
        await ledger.mark_task_running(task.task_id)
        await TaskDeliveryOwner(task, deps, offline=True).deliver(
            FinalMessage(
                final_message_id="fm_lock",
                session_id=task.session_id,
                content="once only",
                turn=1,
                step=1,
            )
        )
        await ledger.ensure_outbox_intent(
            thread_key="feishu_dm:orphan",
            task_id=None,
            kind="final",
            idempotency_key="feishu:orphan:fm:0",
            reply_target=RT_CARD,
            chunk_index=0,
            text="orphan",
        )
        await asyncio.gather(
            sched._drain_pending_outbox(),
            sched._drain_pending_outbox(),
        )
        assert calls == 1
        assert max_in_flight == 1
        assert await ledger.list_pending_outbox() == ()
        rows = ledger._conn.execute(
            "SELECT status FROM delivery_outbox WHERE task_id IS NULL"
        ).fetchall()
        assert len(rows) == 1 and rows[0]["status"] == "superseded"
    finally:
        await sched.close()
        await storage.close()


async def test_fork_session_clears_copied_peer_reply_call_id(
    tmp_path: Path,
) -> None:
    from nika.runtime.fork_ops import fork_thread

    storage = build_ledger_store(tmp_path / "fork_wake.db")
    ledger = storage.ledger
    try:
        parent, child = await _make_async_pair(storage, "fw")
        await ledger.settle_delivered(parent.task_id, "fm_fw", "done")
        await ledger.settle_delivered(child.task_id, "fm_cw", "sub done")
        wake = await ledger.create_async_reply_wake(
            ChildTaskSpec(
                parent_task_id=child.task_id,
                origin_event_id=parent.task_id,
                origin_call_id=f"peer_reply_{child.task_id}",
                thread_key=parent.thread_key,
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.MAIN,
                depth=0,
                prompt="wake body",
                reply_target=RT_CARD,
            )
        )
        assert wake is not None
        await ledger.mark_task_running(wake.task_id)
        await ledger.settle_delivered(wake.task_id, "fm_wk", "ack")
        epoch, seq, _ = await storage.store.attach_writer(
            parent.session_id, force=True
        )
        await storage.store.append(
            parent.session_id,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    turn=1,
                    step=0,
                    payload={"input_id": "ev_fw", "content": "hi"},
                ),
                NewEvent(EventType.TURN_START, turn=1, step=0),
                NewEvent(EventType.STEP_START, turn=1, step=1),
                NewEvent(
                    EventType.USER_MESSAGE,
                    turn=1,
                    step=1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "input_id": "ev_fw",
                        "message": {"role": "user", "content": "hi"},
                    },
                ),
                NewEvent(
                    EventType.STEP_END, turn=1, step=1,
                    payload={"status": "next_step"},
                ),
                NewEvent(EventType.STEP_START, turn=1, step=2),
                NewEvent(
                    EventType.FINAL_MESSAGE,
                    turn=1,
                    step=2,
                    payload={"final_message_id": "fm_fw", "content": "done"},
                ),
                NewEvent(
                    EventType.STEP_END, turn=1, step=2,
                    payload={"status": "finalize"},
                ),
                NewEvent(
                    EventType.TURN_END,
                    turn=1,
                    step=2,
                    payload={
                        "status": "succeeded",
                        "final_message_id": "fm_fw",
                    },
                ),
            ],
        )
        res = await fork_thread(
            ledger,
            storage.store,
            None,
            thread_key=parent.thread_key,
            title="forked",
        )
        rows = ledger._conn.execute(
            "SELECT origin_call_id FROM tasks WHERE thread_key = ? "
            "AND prompt = 'wake body'",
            (res.thread_key,),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["origin_call_id"] == ""
    finally:
        await storage.close()


async def test_async_reply_steer_committed_before_kill_does_not_wake_again(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "steer_kill.db")
    ledger, store = storage.ledger, storage.store
    try:
        parent, child = await _make_async_pair(storage, "sk")
        reply_id = f"peer_reply_{child.task_id}"
        deps = make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime()
        )
        sched = NikaScheduler(deps)

        async def _commit_then_kill(
            sid: str, text: str, *, input_id: str | None = None
        ) -> bool:
            epoch, seq, _ = await store.attach_writer(sid, force=True)
            await store.append(
                sid,
                epoch,
                seq + 1,
                [
                    NewEvent(
                        EventType.INPUT_ACCEPTED,
                        turn=2,
                        step=0,
                        payload={"input_id": input_id, "content": text},
                    )
                ],
            )
            raise RuntimeError("simulated crash after steer commit")

        try:
            sched._loop.steer = _commit_then_kill  # type: ignore[method-assign, assignment]
            with pytest.raises(RuntimeError, match="simulated crash"):
                await sched._deliver_async_reply(parent, child, "reply")
            # Main turn finishes after consuming the steered input.
            await ledger.settle_delivered(parent.task_id, "fm_sk", "done")
        finally:
            await sched.close()

        # Fresh scheduler restart must reconcile via input/accepted and NOT
        # create a duplicate wake task.
        storage2 = build_ledger_store(tmp_path / "steer_kill.db")
        try:
            deps2 = make_scheduler_deps(
                storage2, StaticModelProvider(), NikaToolRuntime()
            )
            sched2 = NikaScheduler(deps2)
            try:
                await sched2._deps.ledger.clear_stale_async_reply_claims()
                pending = (
                    await sched2._deps.ledger.list_unwoken_detached_children()
                )
                assert any(c.task_id == child.task_id for c, _ in pending)
                p2, c2 = next(
                    (p, c) for c, p in pending if c.task_id == child.task_id
                )
                await sched2._deliver_async_reply(p2, c2, "reply")
                wake = await storage2.ledger.get_child_by_call_id(
                    child.task_id, reply_id
                )
                assert wake is None
                fresh = await storage2.ledger.get_task(child.task_id)
                assert fresh is not None and fresh.reply_delivered_at
            finally:
                await sched2.close()
        finally:
            await storage2.close()
    finally:
        await storage.close()


async def test_async_reply_stale_claim_expires_and_post_steer_error_cleans_up(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime, timedelta

    storage = build_ledger_store(tmp_path / "stale_claim.db")
    ledger = storage.ledger
    try:
        parent, child = await _make_async_pair(storage, "st")
        deps = make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime()
        )
        sched = NikaScheduler(deps)

        async def _closed_steer(
            sid: str, text: str, *, input_id: str | None = None
        ) -> bool:
            return False

        async def _accepted_steer(
            sid: str, text: str, *, input_id: str | None = None
        ) -> bool:
            return True

        try:
            sched._loop.steer = _closed_steer  # type: ignore[method-assign, assignment]
            # Pre-existing stale claim from a prior DB failure must not wedge.
            stale_ts = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
            ledger._conn.execute(
                "UPDATE tasks SET reply_claimed_at = ? WHERE task_id = ?",
                (stale_ts, child.task_id),
            )
            ledger._conn.commit()
            await sched._deliver_async_reply(parent, child, "body")
            wake = await ledger.get_child_by_call_id(
                child.task_id, f"peer_reply_{child.task_id}"
            )
            assert wake is not None

            # If mark_async_reply_delivered raises after steer succeeded,
            # claim must still be released so no permanent lock remains.
            _, child2 = await _make_async_pair(storage, "st2")
            sched._loop.steer = _accepted_steer  # type: ignore[method-assign, assignment]

            async def _fail_mark(task_id: str) -> bool:
                raise sqlite3.OperationalError("db busy")

            any_ledger = cast(Any, ledger)
            any_ledger.mark_async_reply_delivered = _fail_mark
            with pytest.raises(sqlite3.OperationalError, match="db busy"):
                await sched._deliver_async_reply(parent, child2, "body2")
            row = ledger._conn.execute(
                "SELECT reply_claimed_at FROM tasks WHERE task_id = ?",
                (child2.task_id,),
            ).fetchone()
            assert row["reply_claimed_at"] is None
        finally:
            await sched.close()
    finally:
        await storage.close()


@pytest.mark.parametrize("with_bridge", [False, True])
async def test_pre_settle_crash_redeliver_preserves_persisted_footer(
    tmp_path: Path, with_bridge: bool
) -> None:
    from nextloop import Message
    from nextloop.events.codec import message_to_data

    storage = build_ledger_store(tmp_path / f"pre_footer_{with_bridge}.db")
    ledger, store = storage.ledger, storage.store
    tx = RecordedFeishuTransport()
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "ev_pf", "feishu_dm", "feishu_dm:pf", "hi", RT_CARD
            )
        )
        assert dec.task is not None
        task = dec.task
        await ledger.mark_task_running(task.task_id)
        if with_bridge:
            await ledger.set_live_card_id(task.task_id, "card_pf_live")
        epoch, seq, _ = await store.attach_writer(task.session_id, force=True)
        await store.append(
            task.session_id,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    turn=1,
                    step=0,
                    payload={"input_id": "ev_pf", "content": "hi"},
                ),
                NewEvent(EventType.TURN_START, turn=1, step=0),
                NewEvent(
                    EventType.USER_MESSAGE,
                    turn=1,
                    step=1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "input_id": "ev_pf",
                        "message": message_to_data(
                            Message(role="user", content="hi")
                        ),
                    },
                ),
                NewEvent(
                    EventType.FINAL_MESSAGE,
                    turn=1,
                    step=1,
                    payload={
                        "final_message_id": "fm_pf",
                        "content": "done",
                    },
                ),
                NewEvent(
                    EventType.TURN_END,
                    turn=1,
                    step=1,
                    payload={
                        "status": "succeeded",
                        "final_message_id": "fm_pf",
                    },
                ),
            ],
        )
        # SIGKILL after intent insert, before network send / settle_delivered.
        await ledger.ensure_outbox_intent(
            thread_key=task.thread_key,
            task_id=task.task_id,
            kind="final",
            idempotency_key=f"feishu:{task.task_id}:fm_pf:0",
            reply_target=RT_CARD,
            chunk_index=0,
            text="done",
            footer="📝 Wiki: work:a.md · rev 1",
        )
        # Fresh runtime has zero in-memory wiki receipts after restart.
        deps = make_scheduler_deps(
            storage, StaticModelProvider(), NikaToolRuntime()
        )
        deps.feishu_transport = tx
        sched = NikaScheduler(deps)
        try:
            await sched.recover()
            assert await ledger.list_pending_outbox() == ()
            assert "rev 1" in tx.last_footer
        finally:
            await sched.close()
    finally:
        await storage.close()


async def test_pocket_callback_outbox_retry_settles_blocked_task(
    tmp_path: Path,
) -> None:
    """PR #99 R1 P1: deferred Pocket retry must close BLOCKED -> DONE."""
    from nika.im.pocket import PocketCallbackNotice

    storage = build_ledger_store(tmp_path / "pocket_retry.db")
    fail_first = True
    notices: list[PocketCallbackNotice] = []

    async def _sender(notice: PocketCallbackNotice) -> None:
        nonlocal fail_first
        if fail_first:
            fail_first = False
            raise ConnectionError("pocket 502")
        notices.append(notice)

    target = ReplyTarget(
        kind=ReplyKind.POCKET_CALLBACK,
        callback_url="https://pocket.example/cb",
        callback_token="tok",
        notify_channel_id="oc_1",
    )
    deps = make_scheduler_deps(
        storage,
        StaticModelProvider(),
        NikaToolRuntime(),
        pocket_callback_sender=_sender,
    )
    sched = NikaScheduler(deps)
    try:
        tk = "pocket:delivery:cb_retry"
        tid = await sched.ingest(
            IngressEnvelope("pk_r1", "pocket", tk, "do work", target)
        )
        from contextlib import suppress

        with suppress(ConnectionError):
            await sched.drain()
        t1 = await storage.ledger.get_task(tid)
        assert t1 is not None and t1.status == TaskStatus.BLOCKED
        assert not t1.final_message_id

        await sched._drain_pending_outbox()
        t2 = await storage.ledger.get_task(tid)
        assert len(notices) == 1
        assert t2 is not None and t2.status == TaskStatus.DONE
        assert t2.final_message_id
        rows = storage.ledger._conn.execute(
            "SELECT status FROM delivery_outbox WHERE task_id = ?", (tid,)
        ).fetchall()
        assert [r[0] for r in rows] == ["acked"]
    finally:
        await sched.close()
        await storage.close()


async def test_outbox_atomic_claim_prevents_concurrent_double_send(
    tmp_path: Path,
) -> None:
    """PR #99 R1 P1: claim_outbox_intent serializes online vs drain sends."""
    from nika.im.pocket import PocketCallbackNotice

    storage = build_ledger_store(tmp_path / "claim_race.db")
    sends: list[str] = []
    gate = asyncio.Event()

    async def _sender(notice: PocketCallbackNotice) -> None:
        sends.append(notice.text)
        await gate.wait()

    target = ReplyTarget(
        kind=ReplyKind.POCKET_CALLBACK,
        callback_url="https://pocket.example/cb",
        callback_token="tok",
        notify_channel_id="oc_1",
    )
    deps = make_scheduler_deps(
        storage,
        StaticModelProvider(),
        NikaToolRuntime(),
        pocket_callback_sender=_sender,
    )
    sched = NikaScheduler(deps)
    try:
        tk = "pocket:delivery:claim_race"
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope("cr_1", "pocket", tk, "work", target)
        )
        task = dec.task
        assert task is not None
        await storage.ledger.mark_task_running(task.task_id)
        key = f"pocket:{task.task_id}:fm_race"
        await storage.ledger.ensure_outbox_intent(
            thread_key=tk,
            task_id=task.task_id,
            kind="final",
            idempotency_key=key,
            reply_target=target,
            chunk_index=0,
            text="hello",
            alert_reason="done",
        )
        owner = TaskDeliveryOwner(task, deps)
        owner._final_message_id = "fm_race"
        owner._outbox_kind = "final"
        t_bg = asyncio.create_task(sched._drain_pending_outbox())
        await asyncio.sleep(0.01)
        t_live = asyncio.create_task(
            owner._send_external(task, "hello", "done")
        )
        await asyncio.sleep(0.02)
        gate.set()
        await asyncio.gather(t_bg, t_live)
        assert sends == ["hello"]

        # Crash reclaim resets stranded claimed_at back to pending.
        await storage.ledger.ensure_outbox_intent(
            thread_key=tk,
            task_id=task.task_id,
            kind="final",
            idempotency_key=f"{key}_2",
            reply_target=target,
            chunk_index=0,
            text="second",
            alert_reason="done",
        )
        rec2 = await storage.ledger.get_outbox_intent(f"{key}_2")
        assert rec2 is not None
        assert await storage.ledger.claim_outbox_intent(rec2.outbox_id)
        assert await storage.ledger.list_pending_outbox() == ()
        assert await storage.ledger.clear_stale_outbox_claims() == 1
        assert len(await storage.ledger.list_pending_outbox()) == 1
    finally:
        await sched.close()
        await storage.close()


async def test_approval_snapshot_redacts_secrets_before_truncation(
    tmp_path: Path,
) -> None:
    """PR #99 R1 P1: approval items/snapshots redact secrets before slicing."""
    from nika.core.progress import (
        ApprovalBrief,
        _format_approval_call,
        encode_waiting_approval,
        summarize_tool_args,
    )

    ghp = "ghp_" + "a1B2" * 6
    sk = "sk-" + "Xy9" * 10
    long_secret = "prefix " + ghp + (" " + sk) * 4
    bash_args = json.dumps(
        {"command": f"curl -H 'Authorization: Bearer {ghp}' https://x.test"}
    )
    out_bash = _format_approval_call("bash", bash_args)
    assert ghp not in out_bash and "[REDACTED]" in out_bash
    push_args = json.dumps(
        {"repo_path": f"https://u:{ghp}@github.com/o/r.git", "branch": sk}
    )
    out_push = _format_approval_call("git_host_push", push_args)
    assert ghp not in out_push and sk not in out_push
    out_raw = summarize_tool_args("bash", f"not-json {long_secret}", limit=80)
    assert ghp not in out_raw and sk not in out_raw
    assert len(out_raw) <= 84

    snap = encode_waiting_approval(
        ApprovalBrief(
            scope=sk,
            items=(out_bash, f"token={sk}"),
            detail=f"Authorization: Bearer {ghp}",
        ),
        requested_at="2026-12-12T00:00:00+00:00",
    )
    assert ghp not in snap and sk not in snap
    assert "[REDACTED]" in snap
    brief = approval_brief_from_snapshot(snap)
    assert brief is not None
    assert ghp not in json.dumps(brief.as_payload())
    assert ghp not in brief.render_markdown()
    del tmp_path


async def test_failed_task_final_outbox_superseded_not_sent_as_final(
    tmp_path: Path,
) -> None:
    """PR #99 R1 P2: FAILED/INTERRUPTED tasks never drain final cards."""
    tx = RecordedFeishuTransport()
    storage = build_ledger_store(tmp_path / "failed_drain.db")
    deps = make_scheduler_deps(
        storage, StaticModelProvider(), NikaToolRuntime(), feishu_transport=tx
    )
    sched = NikaScheduler(deps)
    try:
        tk = "feishu:dm:oc_failed_drain"
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "fd_1",
                "feishu_dm",
                tk,
                "work",
                ReplyTarget(ReplyKind.FEISHU_CARD, "oc_failed_drain"),
            )
        )
        task = dec.task
        assert task is not None
        await storage.ledger.mark_task_running(task.task_id)
        await storage.ledger.ensure_outbox_intent(
            thread_key=tk,
            task_id=task.task_id,
            kind="final",
            idempotency_key=f"feishu:{task.task_id}:fm_x:0",
            reply_target=task.reply_target,
            chunk_index=0,
            text="partial final",
        )
        await storage.ledger.set_task_status(task.task_id, TaskStatus.FAILED)
        await sched._drain_pending_outbox()
        assert tx.created_cards == [] and tx.action_card_states == []
        rec = await storage.ledger.get_outbox_intent(
            f"feishu:{task.task_id}:fm_x:0"
        )
        assert rec is not None and rec.status == "superseded"
    finally:
        await sched.close()
        await storage.close()


async def test_outbox_gc_retains_recent_and_prunes_old_acked_superseded(
    tmp_path: Path,
) -> None:
    """PR #99 R1 P2: bounded 7d GC via ledger and maintenance housekeeping."""
    from datetime import UTC, datetime, timedelta

    from nika.config import load_nika_config
    from nika.core.attachments import AttachmentStore
    from nika.daemon.maintenance import _ServeMaintenance

    storage = build_ledger_store(tmp_path / "gc.db")
    ledger = storage.ledger
    try:
        tk = "web:gc"
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                "gc_1", "web", tk, "work", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        task = dec.task
        assert task is not None
        for idx, st in enumerate(("acked", "superseded", "acked", "sent")):
            key = f"gc:{idx}"
            await ledger.ensure_outbox_intent(
                thread_key=tk,
                task_id=task.task_id,
                kind="final",
                idempotency_key=key,
                reply_target=RT_CARD,
                chunk_index=0,
                text=f"row {idx}",
            )
            ledger._conn.execute(
                "UPDATE delivery_outbox SET status = ? "
                "WHERE idempotency_key = ?",
                (st, key),
            )
        old = (datetime.now(UTC) - timedelta(days=8)).isoformat()
        ledger._conn.execute(
            "UPDATE delivery_outbox SET updated_at = ? "
            "WHERE idempotency_key IN ('gc:0', 'gc:1', 'gc:3')",
            (old,),
        )
        ledger._conn.commit()
        assert await ledger.cleanup_outbox_history(retention_days=7) == 2
        left = {
            r[0]
            for r in ledger._conn.execute(
                "SELECT idempotency_key FROM delivery_outbox"
            ).fetchall()
        }
        assert left == {"gc:2", "gc:3"}

        # Maintenance poll invokes GC during housekeeping.
        ledger._conn.execute(
            "UPDATE delivery_outbox SET updated_at = ? "
            "WHERE idempotency_key = 'gc:2'",
            (old,),
        )
        ledger._conn.commit()
        cfg_path = tmp_path / "cfg.toml"
        cfg_path.write_text(
            f'[runtime]\nhome_dir = "{tmp_path}"\n'
            "[providers.primary]\nprotocol = 'openai'\n"
            "base_url = 'http://127.0.0.1:9/v1'\napi_key = 'test'\n",
            encoding="utf-8",
        )
        cfg = load_nika_config(cfg_path)

        async def _noop_purge(*_a: Any, **_kw: Any) -> list[str]:
            return []

        maint = _ServeMaintenance(
            cfg=cfg,
            ledger=ledger,
            store=storage.store,
            attachments=AttachmentStore(tmp_path / "atts"),
            dreaming=None,
            purge_threads=_noop_purge,
        )
        await maint.poll()
        assert left - {"gc:2"} == {
            r[0]
            for r in ledger._conn.execute(
                "SELECT idempotency_key FROM delivery_outbox"
            ).fetchall()
        }
    finally:
        await storage.close()


async def test_outbound_feishu_media_outbox_skips_already_sent_on_redeliver(
    tmp_path: Path,
) -> None:
    """PR #99 R1 P2: media intents dedupe crash redelivery & drain retries."""
    from nextloop import FinalMessage

    from nika.core.attachments import AttachmentStore

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    png = out_dir / "chart.png"
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
        b"\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
        b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01"
        b"\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    png.write_bytes(png_bytes)
    storage = build_ledger_store(tmp_path / "media.db")
    tx = RecordedFeishuTransport()
    deps = make_scheduler_deps(
        storage, StaticModelProvider(), NikaToolRuntime(), feishu_transport=tx
    )
    deps.attachments = AttachmentStore(tmp_path / "atts")
    deps.outbound_roots = (out_dir,)
    sched = NikaScheduler(deps)
    try:
        tk = "feishu:dm:oc_media"
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "md_1",
                "feishu_dm",
                tk,
                "plot",
                ReplyTarget(ReplyKind.FEISHU_CARD, "oc_media"),
            )
        )
        task = dec.task
        assert task is not None
        await storage.ledger.mark_task_running(task.task_id)
        msg = FinalMessage(
            content=f"see ![chart]({png})",
            final_message_id="fm_media_1",
            session_id=task.session_id,
            turn=1,
            step=1,
        )
        # First publish sends the image once; simulate crash before settle.
        owner1 = TaskDeliveryOwner(task, deps)
        owner1._final_message_id = msg.final_message_id
        rewritten = await owner1._publish_outbound(task, msg.content)
        assert "/api/attachments/" in rewritten
        assert len(tx.sent_images) == 1

        # Redelivery must skip the already-sent media intent.
        owner2 = TaskDeliveryOwner(task, deps)
        owner2._final_message_id = msg.final_message_id
        await owner2._publish_outbound(task, msg.content)
        assert len(tx.sent_images) == 1

        # A second file deferred to outbox can be resent from AttachmentStore.
        report = out_dir / "report.txt"
        report.write_bytes(b"report-body")
        orig_send_file = tx.send_file
        calls = 0

        async def _fail_file(*a: Any, **kw: Any) -> str:
            nonlocal calls
            calls += 1
            raise ConnectionError("media upload timeout")

        tx.send_file = _fail_file  # type: ignore[method-assign]
        owner3 = TaskDeliveryOwner(task, deps)
        owner3._final_message_id = "fm_media_2"
        await owner3._publish_outbound(task, f"[report]({report})")
        assert calls == 1 and tx.sent_files == []
        tx.send_file = orig_send_file  # type: ignore[method-assign]
        await sched._drain_pending_outbox()
        assert len(tx.sent_files) == 1
        assert tx.sent_files[0][2] == b"report-body"
    finally:
        await sched.close()
        await storage.close()


async def test_stale_outbox_claim_token_cannot_clobber_new_holder(
    tmp_path: Path,
) -> None:
    from nika.contracts import ReplyKind, ReplyTarget
    from tests.support import build_ledger_store

    storage = build_ledger_store(tmp_path / "fence.db")
    ledger = storage.ledger
    try:
        rec = await ledger.ensure_outbox_intent(
            thread_key="web:fence",
            task_id="t_fence",
            kind="final",
            idempotency_key="fence:k1",
            reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_fence"),
            chunk_index=0,
            text="hello",
        )
        stale_claim = await ledger.claim_outbox_intent(
            rec.outbox_id, stale_seconds=0.0
        )
        assert stale_claim
        fresh_claim = await ledger.claim_outbox_intent(
            rec.outbox_id, stale_seconds=-1.0
        )
        assert fresh_claim and fresh_claim != stale_claim
        assert not await ledger.release_outbox_claim(
            rec.outbox_id, claim=stale_claim
        )
        assert not await ledger.mark_outbox_attempt_failed(
            rec.outbox_id, "late error", claim=stale_claim
        )
        assert not await ledger.mark_outbox_sent(
            rec.outbox_id, external_id="late", claim=stale_claim
        )
        cur = await ledger.get_outbox_intent("fence:k1")
        assert cur is not None and cur.claimed_at == fresh_claim
        assert await ledger.mark_outbox_sent(
            rec.outbox_id, external_id="ok", claim=fresh_claim
        )
    finally:
        await storage.close()
