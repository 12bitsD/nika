"""Startup recovery kicks the outbox backoff pump when sends are deferred."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from nextloop import (
    CandidateRequest,
    FinishReason,
    LoopConfig,
    ModelProvider,
    ModelResponse,
    SQLiteEventStore,
)

from nika.contracts import ReplyKind, ReplyTarget, TaskKind
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import FeishuTransport
from nika.runtime.events import OutputEventBus
from nika.runtime.scheduler import NikaScheduler, SchedulerDeps
from nika.skills.packs import SpecialistPack
from nika.storage.db import NikaLedger, OutboxRecord
from nika.storage.ledger_records import ChildTaskSpec


class _RateLimitedTransport(FeishuTransport):
    def __init__(self, *, rate_limited: bool) -> None:
        self.rate_limited = rate_limited
        self.attempts = 0
        self.sent: list[tuple[str, str]] = []
        self.retried = asyncio.Event()

    async def send_card(self, channel_id: str, text: str) -> str:
        self.attempts += 1
        if self.attempts >= 2:
            self.retried.set()
        if self.rate_limited:
            raise RuntimeError("429 Too Many Requests")
        self.sent.append((channel_id, text))
        return f"om_{len(self.sent)}"

    async def patch_card(self, card_id: str, text: str) -> None:
        del card_id, text

    async def reply_comment(
        self, doc_token: str, comment_id: str, text: str
    ) -> str:
        del doc_token, comment_id, text
        return ""


class _NoopProvider(ModelProvider):
    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del request, attempt, cancel
        return ModelResponse(content="ok", finish_reason=FinishReason.STOP)


def _make_scheduler(
    store: SQLiteEventStore, ledger: NikaLedger, tx: FeishuTransport
) -> NikaScheduler:
    pack = SpecialistPack(
        specialist="main",
        tools=frozenset(),
        skills=(),
        loop_config=LoopConfig(system_prompt="test"),
    )
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=_NoopProvider(),
            runtime=NikaToolRuntime(),
            packs={"main": pack},
            feishu_transport=tx,
            event_bus=OutputEventBus(ledger),
        )
    )
    sched._outbox_retry_initial_delay = 0.02
    return sched


async def _seed_pending_outbox(ledger: NikaLedger, tk: str) -> str:
    task = await ledger.create_card_agent_task(
        ChildTaskSpec(
            parent_task_id=None,
            origin_event_id="ev_outbox",
            origin_call_id=None,
            thread_key=tk,
            kind=TaskKind.INGRESS,
            specialist="main",
            depth=0,
            prompt="hi",
            reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_chat"),
        )
    )
    await ledger.mark_task_running(task.task_id)
    await ledger.settle_delivered(task.task_id, "om_seed", "hello boss")
    row = await ledger.ensure_outbox_intent(
        thread_key=tk,
        task_id=task.task_id,
        kind="final",
        idempotency_key=f"{task.task_id}:final:0",
        reply_target=task.reply_target,
        text="hello boss",
    )
    return row.idempotency_key


async def test_startup_429_kicks_backoff_pump_and_delivers_once_on_heal(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "startup_429.db"
    store = SQLiteEventStore(str(db_path))
    ledger = NikaLedger(db_path)
    tx = _RateLimitedTransport(rate_limited=True)
    sched = _make_scheduler(store, ledger, tx)
    try:
        tk = "feishu:oc_chat"
        outbox_id = await _seed_pending_outbox(ledger, tk)
        await sched.recover()
        assert tx.attempts >= 1
        assert tx.sent == []
        pump = sched._outbox_retry_task
        assert pump is not None and not pump.done(), (
            "startup recovery must kick _kick_outbox_retry() when rows "
            "remain pending after a failed drain"
        )
        await asyncio.wait_for(tx.retried.wait(), timeout=2.0)
        tx.rate_limited = False
        await asyncio.wait_for(pump, timeout=2.0)
        assert tx.sent == [("oc_chat", "hello boss")]
        row = await ledger.get_outbox_intent(outbox_id)
        assert row is not None and row.status in ("sent", "acked")
        await sched._drain_pending_outbox()
        assert len(tx.sent) == 1
    finally:
        await sched.close()
        await ledger.close()


async def test_startup_successful_drain_does_not_spawn_retry_pump(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "startup_ok.db"
    store = SQLiteEventStore(str(db_path))
    ledger = NikaLedger(db_path)
    tx = _RateLimitedTransport(rate_limited=False)
    sched = _make_scheduler(store, ledger, tx)
    try:
        await _seed_pending_outbox(ledger, "feishu:oc_ok")
        await sched.recover()
        assert tx.sent == [("oc_chat", "hello boss")]
        pump = sched._outbox_retry_task
        assert pump is None or pump.done()
    finally:
        await sched.close()
        await ledger.close()


class _ScriptedOutboxTransport(FeishuTransport):
    def __init__(self, script: list[BaseException | str]) -> None:
        self.script = list(script)
        self.calls = 0
        self.remote: list[str] = []
        self.seen_keys: dict[str, str] = {}
        self.keys: list[str] = []

    async def send_card(self, channel_id: str, text: str) -> str:
        return await self._do_send(text, idempotency_key="")

    async def _do_send(self, text: str, *, idempotency_key: str = "") -> str:
        self.calls += 1
        self.keys.append(idempotency_key)
        if idempotency_key and idempotency_key in self.seen_keys:
            return self.seen_keys[idempotency_key]
        outcome = self.script.pop(0) if self.script else "ok"
        if isinstance(outcome, str) and outcome.startswith("accept_lose_ack"):
            ext = f"om_{len(self.remote) + 1}"
            self.remote.append(text)
            if idempotency_key:
                self.seen_keys[idempotency_key] = ext
            raise TimeoutError("ack lost after remote accept")
        if isinstance(outcome, BaseException):
            raise outcome
        ext = f"om_{len(self.remote) + 1}"
        self.remote.append(text)
        if idempotency_key:
            self.seen_keys[idempotency_key] = ext
        return ext

    async def patch_card(self, card_id: str, text: str) -> None:
        del card_id, text

    async def reply_comment(
        self, doc_token: str, comment_id: str, text: str
    ) -> str:
        del doc_token, comment_id, text
        return ""


class _IdempotentScriptedTransport(_ScriptedOutboxTransport):
    async def send_card_idempotent(
        self,
        channel_id: str,
        text: str,
        *,
        idempotency_key: str,
        meta: object = None,
    ) -> str:
        del meta
        return await self._do_send(text, idempotency_key=idempotency_key)


async def _drain_outbox_until_terminal(
    sched: NikaScheduler, ledger: NikaLedger, key: str
) -> OutboxRecord:
    sched._outbox_retry_initial_delay = 0.005
    await sched._drain_pending_outbox()
    if await ledger.list_pending_outbox(limit=1):
        sched._kick_outbox_retry()
    if sched._outbox_retry_task is not None:
        await asyncio.wait_for(sched._outbox_retry_task, timeout=5.0)
    for _ in range(200):
        row = await ledger.get_outbox_intent(key)
        assert row is not None
        if row.status != "pending":
            return row
        await asyncio.sleep(0.01)
    row = await ledger.get_outbox_intent(key)
    assert row is not None
    return row


async def test_permanent_4xx_moves_outbox_to_diagnosable_failed_terminal(
    tmp_path: Path,
) -> None:
    db = tmp_path / "perm.db"
    store = SQLiteEventStore(str(db))
    ledger = NikaLedger(db)
    tx = _ScriptedOutboxTransport(
        [RuntimeError("400 Bad Request: invalid chat_id")]
    )
    sched = _make_scheduler(store, ledger, tx)
    try:
        tk = "web:perm"
        key = await _seed_pending_outbox(ledger, tk)
        row = await _drain_outbox_until_terminal(sched, ledger, key)
        assert row.status == "failed"
        assert tx.calls == 1
        assert row.attempts == 1
        assert "permanent" in row.last_error.lower()
        assert "400" in row.last_error
        assert "hello boss" in row.text
        assert row.idempotency_key == key
        assert await ledger.list_pending_outbox() == ()
    finally:
        await sched.close()
        await ledger.close()


async def test_persistent_429_exhausts_bounded_retries_to_terminal_failed(
    tmp_path: Path,
) -> None:
    db = tmp_path / "exh.db"
    store = SQLiteEventStore(str(db))
    ledger = NikaLedger(db)
    tx = _IdempotentScriptedTransport(
        [RuntimeError("429 Too Many Requests")] * 50
    )
    sched = _make_scheduler(store, ledger, tx)
    try:
        tk = "web:exh"
        key = await _seed_pending_outbox(ledger, tk)
        row = await _drain_outbox_until_terminal(sched, ledger, key)
        assert row.status == "failed"
        assert 1 < tx.calls <= 8
        assert row.attempts == tx.calls
        assert "exhausted" in row.last_error.lower()
        assert len(set(tx.keys)) == 1 and tx.keys[0] == key
    finally:
        await sched.close()
        await ledger.close()


async def test_lost_ack_with_remote_dedup_is_external_exactly_once(
    tmp_path: Path,
) -> None:
    db = tmp_path / "dedup.db"
    store = SQLiteEventStore(str(db))
    ledger = NikaLedger(db)
    tx = _IdempotentScriptedTransport(["accept_lose_ack", "ok"])
    sched = _make_scheduler(store, ledger, tx)
    try:
        tk = "web:dedup"
        key = await _seed_pending_outbox(ledger, tk)
        row = await _drain_outbox_until_terminal(sched, ledger, key)
        assert row.status in ("sent", "acked")
        assert tx.calls == 2
        assert tx.keys == [key, key]
        assert tx.remote == ["hello boss"]
    finally:
        await sched.close()
        await ledger.close()


async def test_lost_ack_without_remote_dedup_is_bounded_not_exactly_once(
    tmp_path: Path,
) -> None:
    db = tmp_path / "nodedup.db"
    store = SQLiteEventStore(str(db))
    ledger = NikaLedger(db)
    tx = _ScriptedOutboxTransport(["accept_lose_ack", "ok"])
    sched = _make_scheduler(store, ledger, tx)
    try:
        tk = "web:nodedup"
        key = await _seed_pending_outbox(ledger, tk)
        row = await _drain_outbox_until_terminal(sched, ledger, key)
        assert row.status in ("sent", "acked")
        assert tx.calls == 2
        assert tx.remote == ["hello boss", "hello boss"]
    finally:
        await sched.close()
        await ledger.close()


async def test_v19_outbox_schema_migrates_to_allow_terminal_failed(
    tmp_path: Path,
) -> None:
    import sqlite3

    db = tmp_path / "v19.db"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version = 19")
    conn.execute(
        "CREATE TABLE delivery_outbox ("
        "outbox_id TEXT PRIMARY KEY, thread_key TEXT NOT NULL, task_id TEXT, "
        "kind TEXT NOT NULL CHECK (kind IN ('final','need_decision','error')), "
        "idempotency_key TEXT NOT NULL UNIQUE, reply_target_json TEXT, "
        "chunk_index INTEGER NOT NULL DEFAULT 0, text TEXT NOT NULL, "
        "footer TEXT NOT NULL DEFAULT '', approval_brief_json TEXT NOT NULL DEFAULT '', "
        "alert_reason TEXT NOT NULL DEFAULT '', "
        "status TEXT NOT NULL DEFAULT 'pending' CHECK ("
        "status IN ('pending','sent','acked','superseded')), "
        "claimed_at TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0, "
        "last_error TEXT NOT NULL DEFAULT '', external_id TEXT NOT NULL DEFAULT '', "
        "sent_at TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO delivery_outbox (outbox_id, thread_key, task_id, kind, "
        "idempotency_key, text, status, created_at, updated_at) "
        "VALUES ('ob1', 'web:t', 't1', 'final', 'k1', 'kept', 'pending', '2026-05-06', '2026-05-06')"
    )
    conn.commit()
    conn.close()
    ledger = NikaLedger(db)
    try:
        row = await ledger.get_outbox_intent("k1")
        assert row is not None and row.text == "kept"
        await ledger.mark_outbox_attempt_failed(
            row.outbox_id, "[permanent] 400 invalid", terminal=True
        )
        after = await ledger.get_outbox_intent("k1")
        assert after is not None
        assert after.status == "failed"
        assert after.attempts == 1
        assert after.text == "kept"
    finally:
        await ledger.close()


async def test_v20_migration_recovers_orphan_outbox_v19_after_crash(
    tmp_path: Path,
) -> None:
    """Crash after RENAME + CREATE v20 table but before COPY must not strand
    pending rows in delivery_outbox_v19 on reopen."""
    import sqlite3

    from nika.storage.db_migrations import _OUTBOX_TABLE_SQL

    db = tmp_path / "v20_orphan.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute("PRAGMA user_version = 19")
        v19_ddl = (
            "CREATE TABLE delivery_outbox_v19 ("
            "outbox_id TEXT PRIMARY KEY, thread_key TEXT NOT NULL, "
            "task_id TEXT, kind TEXT NOT NULL CHECK ("
            "kind IN ('final','need_decision','error')), "
            "idempotency_key TEXT NOT NULL UNIQUE, reply_target_json TEXT, "
            "chunk_index INTEGER NOT NULL DEFAULT 0, text TEXT NOT NULL, "
            "footer TEXT NOT NULL DEFAULT '', "
            "approval_brief_json TEXT NOT NULL DEFAULT '', "
            "alert_reason TEXT NOT NULL DEFAULT '', "
            "status TEXT NOT NULL DEFAULT 'pending' CHECK ("
            "status IN ('pending','sent','acked','superseded')), "
            "claimed_at TEXT NOT NULL DEFAULT '', "
            "attempts INTEGER NOT NULL DEFAULT 0, "
            "last_error TEXT NOT NULL DEFAULT '', "
            "external_id TEXT NOT NULL DEFAULT '', "
            "sent_at TEXT NOT NULL DEFAULT '', "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        conn.execute(v19_ddl)
        conn.execute(
            "INSERT INTO delivery_outbox_v19 (outbox_id, thread_key, task_id, "
            "kind, idempotency_key, text, status, created_at, updated_at) "
            "VALUES ('ob_orphan', 'web:t', 't1', 'final', 'k_orphan', "
            "'do not lose me', 'pending', '2026-05-06', '2026-05-06')"
        )
        for stmt in _OUTBOX_TABLE_SQL.split(";"):
            if stmt.strip():
                conn.execute(stmt)
        conn.commit()
    finally:
        conn.close()

    ledger = NikaLedger(db)
    try:
        row = await ledger.get_outbox_intent("k_orphan")
        assert row is not None, "pending outbox row stranded in v19 table!"
        assert row.text == "do not lose me"
        pending = await ledger.list_pending_outbox()
        assert any(r.outbox_id == "ob_orphan" for r in pending)
        names = {
            r[0]
            for r in ledger._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "delivery_outbox_v19" not in names
    finally:
        await ledger.close()


def test_v20_migration_runs_ddl_and_copy_in_single_transaction(
    tmp_path: Path,
) -> None:
    """Crash during v19->v20 copy rolls back RENAME+CREATE atomically."""
    import sqlite3

    db = tmp_path / "v20_tx.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute("PRAGMA user_version = 19")
        conn.execute(
            "CREATE TABLE delivery_outbox ("
            "outbox_id TEXT PRIMARY KEY, thread_key TEXT NOT NULL, "
            "task_id TEXT, kind TEXT NOT NULL CHECK ("
            "kind IN ('final','need_decision','error')), "
            "idempotency_key TEXT NOT NULL UNIQUE, reply_target_json TEXT, "
            "chunk_index INTEGER NOT NULL DEFAULT 0, text TEXT NOT NULL, "
            "footer TEXT NOT NULL DEFAULT '', "
            "approval_brief_json TEXT NOT NULL DEFAULT '', "
            "alert_reason TEXT NOT NULL DEFAULT '', "
            "status TEXT NOT NULL DEFAULT 'pending' CHECK ("
            "status IN ('pending','sent','acked','superseded')), "
            "claimed_at TEXT NOT NULL DEFAULT '', "
            "attempts INTEGER NOT NULL DEFAULT 0, "
            "last_error TEXT NOT NULL DEFAULT '', "
            "external_id TEXT NOT NULL DEFAULT '', "
            "sent_at TEXT NOT NULL DEFAULT '', "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO delivery_outbox (outbox_id, thread_key, task_id, "
            "kind, idempotency_key, text, status, created_at, updated_at) "
            "VALUES ('ob_tx', 'web:t', 't1', 'final', 'k_tx', "
            "'atomic', 'pending', '2026-05-06', '2026-05-06')"
        )
        conn.commit()
    finally:
        conn.close()

    rename_in_tx: list[bool] = []

    class _CrashOnCopyConn(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            if "RENAME TO delivery_outbox_v19" in sql:
                rename_in_tx.append(self.in_transaction)
            if "FROM delivery_outbox_v19" in sql and "INSERT" in sql:
                raise sqlite3.OperationalError("injected_copy_crash")
            return super().execute(sql, parameters)

    import pytest

    probe = sqlite3.connect(db, isolation_level=None, factory=_CrashOnCopyConn)
    try:
        probe.row_factory = sqlite3.Row
        ledger = object.__new__(NikaLedger)
        ledger._conn = probe
        with pytest.raises(
            sqlite3.OperationalError, match="injected_copy_crash"
        ):
            ledger._init_or_migrate_locked()
    finally:
        probe.close()

    assert rename_in_tx and all(rename_in_tx), (
        "RENAME executed outside an explicit transaction!"
    )
    after = sqlite3.connect(db)
    try:
        ddl = after.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'delivery_outbox'"
        ).fetchone()[0]
        assert "'failed'" not in ddl, "partial v20 DDL was committed!"
        names = {
            r[0]
            for r in after.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "delivery_outbox_v19" not in names
        row = after.execute(
            "SELECT text FROM delivery_outbox WHERE idempotency_key = 'k_tx'"
        ).fetchone()
        assert row == ("atomic",)
    finally:
        after.close()
