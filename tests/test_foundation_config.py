"""Foundation Config regression scenarios consolidated from Rounds 1-10."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import sqlite3
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import jsonschema  # type: ignore[import-untyped]
import pytest
from nextloop import (
    CandidateRequest,
    Completed,
    EventType,
    FinishReason,
    HarnessError,
    LoopConfig,
    ModelResponse,
    ModelUsage,
    PreviewEvent,
    PreviewKind,
    ProviderError,
    SQLiteEventStore,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from nika.auth import SingleUserAuth
from nika.cli import run_cli
from nika.config import (
    ModelEntry,
    ensure_nika_home,
    load_nika_config,
    load_secrets_env,
)
from nika.contracts import (
    EXPECTED_EVENT_SCHEMA,
    EXPECTED_NEXTLOOP_API,
    AttachmentRef,
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    IngressSource,
    OutputEvent,
    OutputEventKind,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SessionIdentity,
    SpeakerContext,
    SpecialistId,
    TaskKind,
    TaskStatus,
    verify_nextloop_version,
)
from nika.daemon.assembly import _build_routing_provider_graph
from nika.daemon.lifecycle import _remove_owned_pid
from nika.db import NikaLedger
from nika.delivery import SchedulerDeps
from nika.eval.runner import (
    EvalOutcomeKind,
    LiveProviderSettings,
    build_http_client,
    classify_provider_exception,
    load_provider_settings,
    parse_judge_verdict,
)
from nika.events import OutputEventBus, UnifiedPreviewBridge
from nika.feishu import FeishuAdapter, RecordedFeishuTransport
from nika.http_app import HttpDaemonDeps, NikaHttpServer
from nika.ledger_records import SCHEMA_VERSION, IngressAction
from nika.models import RoutingModelProvider, UsageEvent
from nika.packs import SpecialistPack, load_specialist_packs
from nika.scheduler import ORCHESTRATION_TOOLS, NikaScheduler
from nika.tools import NikaToolRuntime
from tests.support import (
    REPO_ROOT,
    chat_message_payload,
    record_session_turn,
    seed_dreamed_db,
)


class _FailingProvider:
    def __init__(self, *, retryable: bool, code: str) -> None:
        self._retryable = retryable
        self._code = code
        self.calls = 0

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del request, attempt, cancel
        self.calls += 1
        raise ProviderError(
            f"upstream {self._code}", retryable=self._retryable, code=self._code
        )


class _DeltaFallbackProvider:
    def __init__(self, tokens: tuple[str, ...]) -> None:
        self._tokens = tokens
        self.calls = 0

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del request, attempt, cancel
        self.calls += 1
        return ModelResponse(
            content="".join(self._tokens),
            finish_reason=FinishReason.STOP,
            usage=ModelUsage(
                input_tokens=100000, output_tokens=50000, cached_tokens=20000
            )
            if False
            else ModelUsage(
                input_tokens=100000,
                output_tokens=50000,
                cached_input_tokens=20000,
            ),
        )

    async def complete_with_preview(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
        emit: Callable[[Mapping[str, Any]], None],
    ) -> ModelResponse:
        for tok in self._tokens:
            emit({"channel": "content", "delta": tok})
        return await self.complete(request, attempt=attempt, cancel=cancel)


class _ClosableDeltaProvider(_DeltaFallbackProvider):
    def __init__(self) -> None:
        super().__init__(("ok",))
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


class _NoRowConnection:
    def execute(self, _sql: str, _params: object = ()) -> _NoRowConnection:
        return self

    def fetchone(self) -> None:
        return None

    def close(self) -> None:
        return None


class _SerialCheckingBus(OutputEventBus):
    def __init__(self, ledger: NikaLedger) -> None:
        super().__init__(ledger)
        self.active_emits = 0
        self.max_active_emits = 0

    async def emit(
        self,
        *,
        thread_key: str,
        task_id: str,
        session_id: str,
        specialist: str,
        kind: OutputEventKind,
        payload: Mapping[str, Any],
    ) -> OutputEvent:
        self.active_emits += 1
        self.max_active_emits = max(self.max_active_emits, self.active_emits)
        await asyncio.sleep(0.001)
        try:
            return await super().emit(
                thread_key=thread_key,
                task_id=task_id,
                session_id=session_id,
                specialist=specialist,
                kind=kind,
                payload=payload,
            )
        finally:
            self.active_emits -= 1


def _delta_preview(index: int) -> PreviewEvent:
    return PreviewEvent(
        stream_id="stream_fifo",
        seq=index,
        session_id="sess_fifo",
        turn=1,
        step=1,
        attempt=1,
        kind=PreviewKind.DELTA,
        delta={"channel": "content", "delta": f"{index:03d}"},
    )


_STAGE4_LEGACY_DDL = "\nCREATE TABLE ingress_events (\n    event_id    TEXT PRIMARY KEY,\n    source      TEXT NOT NULL CHECK (source IN ('feishu', 'pocket')),\n    thread_key  TEXT NOT NULL,\n    task_id     TEXT NOT NULL,\n    received_at TEXT NOT NULL\n);\nCREATE TABLE tasks (\n    task_id           TEXT PRIMARY KEY,\n    session_id        TEXT NOT NULL UNIQUE,\n    parent_task_id    TEXT,\n    origin_event_id   TEXT,\n    origin_call_id    TEXT,\n    thread_key        TEXT NOT NULL,\n    kind              TEXT NOT NULL\n                      CHECK (kind IN ('ingress', 'dispatch', 'consult')),\n    specialist        TEXT NOT NULL CHECK (\n                      specialist IN (\n                          'main', 'top_talent', 'coder', 'doc_research', 'eval'\n                      )),\n    depth             INTEGER NOT NULL CHECK (depth IN (0, 1)),\n    status            TEXT NOT NULL CHECK (\n                      status IN (\n                          'queued', 'running', 'need_decision',\n                          'blocked', 'done', 'failed'\n                      )),\n    report_status     TEXT CHECK (\n                      report_status IS NULL OR report_status IN (\n                          'done', 'need_decision', 'blocked',\n                          'handoff', 'dispatched'\n                      )),\n    prompt            TEXT NOT NULL,\n    reply_target_json TEXT,\n    summary           TEXT,\n    final_message_id  TEXT,\n    created_at        TEXT NOT NULL,\n    updated_at        TEXT NOT NULL\n);\nCREATE TABLE threads (\n    thread_key      TEXT PRIMARY KEY,\n    active_task_id  TEXT UNIQUE,\n    last_session_id TEXT,\n    last_specialist TEXT,\n    last_task_id    TEXT,\n    updated_at      TEXT NOT NULL\n);\n"


async def test_legacy_stage4_db_migration_preserves_rows_and_lifts_checks(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy_stage4.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(_STAGE4_LEGACY_DDL)
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, NULL, ?, NULL, ?, 'ingress', 'main', 0, 'done', 'done', 'old prompt', NULL, 'old summary', 'fm_old', '2026-11-24T00:00:00Z', '2026-11-24T00:01:00Z')",
        ("task_old", "sess_old", "feishu:om_old", "feishu:dm:oc_old"),
    )
    conn.execute(
        "INSERT INTO ingress_events VALUES (?, 'feishu', ?, ?, '2026-11-24T00:00:00Z')",
        ("feishu:om_old", "feishu:dm:oc_old", "task_old"),
    )
    conn.execute(
        "INSERT INTO threads (thread_key, active_task_id, last_session_id, "
            "last_specialist, last_task_id, updated_at) "
            "VALUES (?, NULL, 'sess_old', NULL, 'task_old', '2026-11-24T00:01:00Z')",
        ("feishu:dm:oc_old",),
    )
    for thread_key in (
        "pocket:delivery:old",
        "feishu:comment:doc:old",
        "feishu:thread:old",
        "feishu:other:old",
    ):
        conn.execute(
            "INSERT INTO threads (thread_key, active_task_id, last_session_id, "
                "last_specialist, last_task_id, updated_at) "
                "VALUES (?, NULL, NULL, NULL, NULL, '2026-11-24T00:01:00Z')",
            (thread_key,),
        )
    conn.commit()
    conn.close()
    ledger = NikaLedger(db_path)
    try:
        with sqlite3.connect(str(db_path)) as chk:
            ver = chk.execute("PRAGMA user_version").fetchone()[0]
        assert ver == SCHEMA_VERSION
        old = await ledger.get_task("task_old")
        assert old is not None
        assert old.summary == "old summary"
        assert old.specialist == SpecialistId.MAIN
        expected_sources = {
            "feishu:dm:oc_old": "feishu_dm",
            "pocket:delivery:old": "pocket",
            "feishu:comment:doc:old": "feishu_comment",
            "feishu:thread:old": "feishu_thread",
            "feishu:other:old": "feishu",
        }
        for thread_key, source in expected_sources.items():
            thread = await ledger.get_thread(thread_key)
            assert thread is not None
            assert thread.source == source
            assert thread.workspace is None
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="web:msg_1",
                source=IngressSource.WEB,
                thread_key="web:th_custom",
                prompt="analyze custom",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                speaker=SpeakerContext(actor_id="owner", is_owner=True),
                attachments=(
                    AttachmentRef(
                        attachment_id="att_1",
                        kind="image",
                        filename="snap.png",
                        mime_type="image/png",
                        size_bytes=512,
                        local_path="sess_1/snap.png",
                    ),
                ),
                requested_specialist="custom_analyst",
                requested_workspace="nika-bot",
            )
        )
        assert dec.action == IngressAction.START_NEW and dec.task is not None
        assert dec.task.specialist == "custom_analyst"
        await ledger.set_task_status(dec.task.task_id, TaskStatus.INTERRUPTED)
        interrupted = await ledger.get_task(dec.task.task_id)
        assert (
            interrupted is not None
            and interrupted.status == TaskStatus.INTERRUPTED
        )
        assert await ledger.get_active_task("web:th_custom") is None
    finally:
        await ledger.close()


async def test_concurrent_duplicate_event_id_executes_once(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "conc.db")
    try:
        env = IngressEnvelope(
            event_id="web:dup_race_1",
            source="web",
            thread_key="web:race",
            prompt="hello race",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
        decisions = await asyncio.gather(
            *(ledger.accept_ingress(env) for _ in range(10))
        )
        starts = [d for d in decisions if d.action == IngressAction.START_NEW]
        dups = [d for d in decisions if d.action == IngressAction.DUPLICATE]
        assert len(starts) == 1 and len(dups) == 9
    finally:
        await ledger.close()


async def test_routing_provider_fallback_streaming_usage_and_budget_alert(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "route.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    bus = OutputEventBus(ledger)
    alerts: list[tuple[float, float]] = []

    async def _on_budget(total: float, warn: float) -> None:
        alerts.append((total, warn))

    primary = _FailingProvider(retryable=True, code="429")
    backup = _DeltaFallbackProvider(("hello ", "fallback"))
    models = {
        "fast": ModelEntry(
            alias="fast",
            provider="p1",
            model_id="m_fast",
            fallback="safe",
            input_cost_per_1m=1.0,
            output_cost_per_1m=2.0,
        ),
        "safe": ModelEntry(
            alias="safe",
            provider="p2",
            model_id="m_safe",
            fallback="fast",
            input_cost_per_1m=10.0,
            output_cost_per_1m=20.0,
        ),
    }
    router = RoutingModelProvider(
        models=models,
        backends={"fast": primary, "safe": backup},
        specialist="main",
        model_alias="fast",
        usage_recorder=ledger.record_usage,
        daily_warn_usd=1.0,
        budget_alert=_on_budget,
    )
    runtime = NikaToolRuntime()
    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=[
            "wiki",
            "read",
            "write",
            "edit",
            "grep",
            "bash",
            "device_link",
            "device_transfer",
            "feishu_doc",
            "pocket",
            "session_ctl",
            *ORCHESTRATION_TOOLS,
        ],
    )
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=router,
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
            event_bus=bus,
        )
    )
    try:
        await sched.ingest(
            IngressEnvelope(
                event_id="web:stream_1",
                source="web",
                thread_key="web:th_stream",
                prompt="hi",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        assert primary.calls == 1 and backup.calls == 1
        assert len(alerts) == 1 and alerts[0][0] >= 1.0
        summary = await ledger.daily_usage_summary(
            (await bus.replay("web:th_stream"))[0].created_at[:10]
        )
        assert summary["calls"] == 1
        assert summary["input_tokens"] == 100000
        assert summary["output_tokens"] == 50000
        assert summary["cached_tokens"] == 20000
        events = await bus.replay("web:th_stream", after_seq=0)
        deltas = [
            ev.payload["delta"] for ev in events if ev.kind == "text_delta"
        ]
        finals = [ev.payload["text"] for ev in events if ev.kind == "final"]
        assert deltas == ["hello ", "fallback"]
        assert finals == ["hello fallback"]
        hard_fail = _FailingProvider(retryable=False, code="400")
        router2 = RoutingModelProvider(
            models=models,
            backends={"fast": hard_fail, "safe": backup},
            model_alias="fast",
        )
        with pytest.raises(ProviderError):
            await router2.complete(
                CandidateRequest("s", 1, 1, (), ()),
                attempt=1,
                cancel=asyncio.Event(),
            )
        assert hard_fail.calls == 1 and backup.calls == 1
    finally:
        await sched.close()
        store.close()
        await ledger.close()


async def test_control_action_state_sync_sse_resume_and_two_stage_cleanup(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "ctl.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    bus = OutputEventBus(ledger)
    tx = RecordedFeishuTransport()
    runtime = NikaToolRuntime()
    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=[
            "wiki",
            "read",
            "write",
            "edit",
            "grep",
            "bash",
            "device_link",
            "device_transfer",
            "feishu_doc",
            "pocket",
            "session_ctl",
            *ORCHESTRATION_TOOLS,
        ],
    )
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=_DeltaFallbackProvider(("resumed ok",)),
            runtime=runtime,
            packs=packs,
            feishu_transport=tx,
            event_bus=bus,
        )
    )
    feishu = FeishuAdapter(scheduler=sched, allowlist=frozenset({"ou_owner"}))
    unauth_srv = NikaHttpServer(
        HttpDaemonDeps(feishu_adapter=feishu, event_bus=bus)
    )
    unauth_port = await unauth_srv.start("127.0.0.1", 0)
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{unauth_port}", timeout=5.0
        ) as http:
            denied = await http.get(
                "/api/threads/feishu:dm:oc_sync/events?limit=1"
            )
            assert denied.status_code == 503
    finally:
        await unauth_srv.close()
    srv = NikaHttpServer(
        HttpDaemonDeps(
            feishu_adapter=feishu,
            event_bus=bus,
            auth=SingleUserAuth.from_plaintext("test-pass-123"),
        )
    )
    port = await srv.start("127.0.0.1", 0)
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="feishu:om_dec",
                source="feishu_dm",
                thread_key="feishu:dm:oc_sync",
                prompt="delete doc?",
                reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_sync"),
            )
        )
        assert dec.task is not None
        await ledger.record_report(
            dec.task.task_id, ReportStatus.NEED_DECISION, "confirm delete?"
        )
        await ledger.set_task_status(dec.task.task_id, TaskStatus.NEED_DECISION)
        res = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key="feishu:dm:oc_sync",
                source="web",
                approval_id=dec.task.task_id,
                decision="approve",
                text="proceed",
            )
        )
        await sched.drain()
        assert res["ok"] is True
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=5.0
        ) as http:
            unauthorized = await http.get(
                "/api/threads/feishu:dm:oc_sync/events?limit=1"
            )
            assert unauthorized.status_code == 401
            login = await http.post(
                "/auth/login", json={"password": "test-pass-123"}
            )
            assert login.status_code == 200
            seqs_a: list[int] = []
            async with http.stream(
                "GET", "/api/threads/feishu:dm:oc_sync/events?limit=2"
            ) as r1:
                assert r1.status_code == 200
                async for line in r1.aiter_lines():
                    if line.startswith("id: "):
                        seqs_a.append(int(line[4:]))
            assert len(seqs_a) == 2
            res_arch = await sched.apply_control(
                ControlAction(
                    action=ControlActionKind.ARCHIVE,
                    thread_key="feishu:dm:oc_sync",
                    source="web",
                )
            )
            assert res_arch["ok"] is True
            kinds_b: list[str] = []
            async with http.stream(
                "GET",
                "/api/threads/feishu:dm:oc_sync/events?limit=3",
                headers={"Last-Event-ID": str(seqs_a[-1])},
            ) as r2:
                async for line in r2.aiter_lines():
                    if line.startswith("data: "):
                        kinds_b.append(str(json.loads(line[6:])["kind"]))
            assert kinds_b == ["text_delta", "final", "state_sync"]
        await ledger.mark_thread_dreamed("feishu:dm:oc_sync")
        assert await ledger.list_purgeable_threads(retention_days=30) == ()
        await ledger.mark_thread_exported("feishu:dm:oc_sync")
        purgeable = await ledger.list_purgeable_threads(retention_days=30)
        assert [t.thread_key for t in purgeable] == ["feishu:dm:oc_sync"]
        assert dec.task is not None
        await record_session_turn(
            store,
            dec.task.session_id,
            2,
            [
                (
                    EventType.ASSISTANT_MESSAGE,
                    1,
                    chat_message_payload(
                        "assistant",
                        "colima virtiofs mount verification passed",
                    ),
                )
            ],
        )
        await ledger.index_search_backlog()
        hits, _ = await ledger.search_messages("virtiofs", source="feishu_dm")
        assert len(hits) == 1 and hits[0].session_id == dec.task.session_id
        await ledger.create_schedule(
            kind="once",
            expr="2026-11-26T00:00:00Z",
            prompt="catchup check",
            next_run_at="2026-11-26T00:00:00Z",
        )
        due = await ledger.list_due_schedules("2026-11-27T00:00:00Z")
        assert len(due) == 1 and due[0].prompt == "catchup check"
    finally:
        await srv.close()
        await sched.close()
        store.close()
        await ledger.close()


def test_load_secrets_env_matching_quotes_and_export_prefix(
    tmp_path: Path,
) -> None:
    sec = tmp_path / "secrets.env"
    sec.write_text(
        'export NIKA_EXPORT="exported value"\nNIKA_SINGLE=\'a"b\'\nNIKA_DOUBLE="it\'s"\nNIKA_MISMATCH="mixed\'\nNIKA_TRAILING="value" trailing\nexport NIKA_PLAIN = unquoted\n',
        encoding="utf-8",
    )
    assert load_secrets_env(sec) == {
        "NIKA_EXPORT": "exported value",
        "NIKA_SINGLE": 'a"b',
        "NIKA_DOUBLE": "it's",
        "NIKA_MISMATCH": "\"mixed'",
        "NIKA_TRAILING": '"value" trailing',
        "NIKA_PLAIN": "unquoted",
    }


async def test_specialist_provider_resolver_uses_alias_and_usage_identity(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "specialist-route.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    models = {
        "fast": ModelEntry(alias="fast", provider="p1", model_id="m_fast"),
        "reasoning": ModelEntry(
            alias="reasoning", provider="p1", model_id="m_reasoning"
        ),
    }
    fast = _DeltaFallbackProvider(("main answer",))
    reasoning = _DeltaFallbackProvider(("coder answer",))
    main_router = RoutingModelProvider(
        models=models,
        backends={"fast": fast, "reasoning": reasoning},
        specialist="main",
        model_alias="fast",
        usage_recorder=ledger.record_usage,
    )
    coder_router = main_router.for_specialist("coder", "reasoning")
    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=[
            "wiki",
            "read",
            "write",
            "edit",
            "grep",
            "bash",
            "device_link",
            "device_transfer",
            "feishu_doc",
            "pocket",
            "session_ctl",
            *ORCHESTRATION_TOOLS,
        ],
    )
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=main_router,
            provider_resolver=lambda specialist: (
                coder_router if specialist == "coder" else main_router
            ),
            runtime=NikaToolRuntime(),
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    try:
        await sched.ingest(
            IngressEnvelope(
                event_id="web:specialist_route_1",
                source="web",
                thread_key="web:specialist_route",
                prompt="use the coder route",
                requested_specialist="coder",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        assert fast.calls == 0 and reasoning.calls == 1
        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT specialist, model_id FROM usage_stats"
            ).fetchone()
        assert row == ("coder", "m_reasoning")
    finally:
        await sched.close()
        store.close()
        await ledger.close()


def test_config_loader_secrets_and_workspace_roots(
    tmp_path: Path,
) -> None:
    home = ensure_nika_home(tmp_path / "fake_home" / ".nika")
    assert (home / "extensions" / "hooks").is_dir()
    sec = home / "secrets.env"
    sec.write_text('# comment\nNIKA_KEY="s3cr3t"\n', encoding="utf-8")
    assert load_secrets_env(sec) == {"NIKA_KEY": "s3cr3t"}
    cfg_path = home / "config.toml"
    cfg_path.write_text(
        '\n[runtime]\nport = 9001\n[providers.primary]\nprotocol = "openai"\nbase_url = "https://api.example.com/v1"\napi_key_env = "NIKA_KEY"\n[models.fast]\nprovider = "primary"\nmodel_id = "m1"\n[workspace]\nroots = ["~/Projects"]\n[wiki.personal]\nroot_path = "~/Desktop/0h"\ndefault_state = "draft"\n[specialists.main]\nmodel = "fast"\n',
        encoding="utf-8",
    )
    cfg = load_nika_config(cfg_path)
    assert cfg.runtime.port == 9001
    assert cfg.models["fast"].model_id == "m1"
    assert cfg.workspace.roots == (Path("~/Projects").expanduser(),)
    assert cfg.wikis["personal"].default_state == "draft"
    built = RoutingModelProvider.from_config(cfg, {"NIKA_KEY": "s3cr3t"})
    assert built is not None


def test_legacy_sandbox_config_fails_with_migration_hint(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '[sandbox]\nworkspace_roots = ["~/Projects"]\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match=r"\[workspace\]"):
        load_nika_config(cfg_path)
    cfg_path.write_text(
        '[specialists.coder]\nsandbox_profile = "none"\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="sandbox_profile"):
        load_nika_config(cfg_path)


async def test_provider_graph_shares_alert_dedupe_and_closes_backends_once(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "provider-close.db")
    backend = _ClosableDeltaProvider()
    models = {
        alias: ModelEntry(
            alias=alias,
            provider="p1",
            model_id=f"m_{alias}",
            input_cost_per_1m=10.0,
            output_cost_per_1m=20.0,
        )
        for alias in ("fast", "reasoning")
    }
    alerts: list[tuple[float, float]] = []

    async def _alert(total: float, warn: float) -> None:
        alerts.append((total, warn))

    router = RoutingModelProvider(
        models=models,
        backends={"fast": backend, "reasoning": backend},
        specialist="main",
        model_alias="fast",
        usage_recorder=ledger.record_usage,
        daily_warn_usd=1.0,
        budget_alert=_alert,
    )
    try:
        await router.complete(
            CandidateRequest("s-main", 1, 1, (), ()),
            attempt=1,
            cancel=asyncio.Event(),
        )
        coder = router.for_specialist("coder", "reasoning")
        await coder.complete(
            CandidateRequest("s-coder", 1, 1, (), ()),
            attempt=1,
            cancel=asyncio.Event(),
        )
        assert alerts == [(2.0, 1.0)]
        await router.close()
        assert backend.close_calls == 1
    finally:
        await ledger.close()


async def test_search_trace_fts_escapes_user_tokens_and_usage_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "fts-literals.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id="web:lit_1",
            source="web",
            thread_key="web:literals",
            prompt='alpha OR beta "quoted" colon: dash - star * (paren)',
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec.task is not None
    await record_session_turn(
        store,
        dec.task.session_id,
        1,
        [
            (
                EventType.USER_MESSAGE,
                0,
                chat_message_payload(
                    "user", 'alpha OR beta "quoted" colon: dash - star * (paren)'
                ),
            )
        ],
        input_id="web:lit_1",
        input_content="literal",
    )
    await ledger.index_search_backlog()
    for query in ("OR", '"', ":", "-", "*", "(", ")"):
        await ledger.search_messages(query)
    hits, _ = await ledger.search_messages('alpha OR beta "quoted"')
    assert len(hits) == 1
    assert hits[0].session_id == dec.task.session_id
    assert await ledger.search_messages("  \t\n ") == ([], False)
    try:
        monkeypatch.setattr(ledger, "_conn", _NoRowConnection())
        assert await ledger.daily_usage_summary("2026-11-28") == {
            "day_utc": "2026-11-28",
            "calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": 0,
            "est_cost_usd": 0.0,
        }
    finally:
        store.close()
        await ledger.close()


async def test_control_reject_fails_paused_task_without_resuming(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "reject.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    bus = OutputEventBus(ledger)
    provider = _DeltaFallbackProvider(("must not run",))
    packs = {
        SpecialistId.MAIN: SpecialistPack(
            specialist=SpecialistId.MAIN,
            loop_config=LoopConfig(system_prompt="main"),
            tools=frozenset(),
            skills=(),
        )
    }
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=provider,
            runtime=NikaToolRuntime(),
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
            event_bus=bus,
        )
    )
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="web:reject_1",
                source="web",
                thread_key="web:reject",
                prompt="delete this?",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await ledger.record_report(
            dec.task.task_id,
            ReportStatus.NEED_DECISION,
            "confirmation required",
        )
        await ledger.set_task_status(dec.task.task_id, TaskStatus.NEED_DECISION)
        result = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key="web:reject",
                source="web",
                decision="ReJeCt",
                text="do not delete",
                approval_id=dec.task.task_id,
            )
        )
        await sched.drain()
        assert result == {
            "ok": True,
            "action": "decide",
            "decision": "reject",
            "task_id": dec.task.task_id,
        }
        assert provider.calls == 0
        task = await ledger.get_task(dec.task.task_id)
        assert task is not None and task.status == TaskStatus.FAILED
        assert await ledger.get_active_task("web:reject") is None
        events = await bus.replay("web:reject")
        assert len(events) == 1
        assert events[0].kind == "state_sync"
        assert events[0].payload["state"] == "decided"
        assert events[0].payload["decision"] == "reject"
        assert events[0].payload["approval_id"] == dec.task.task_id
    finally:
        await sched.close()
        store.close()
        await ledger.close()


async def test_unified_preview_bridge_preserves_fifo_under_burst(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "fifo.db")
    bus = _SerialCheckingBus(ledger)
    bridge = UnifiedPreviewBridge(
        bus=bus,
        thread_key="web:fifo",
        task_id="task_fifo",
        session_id="sess_fifo",
        specialist="main",
    )

    def _publish_burst() -> None:
        for index in range(40):
            bridge.publish(_delta_preview(index))

    await asyncio.to_thread(_publish_burst)
    await bridge.flush()
    await bridge.flush()
    events = await ledger.list_output_events("web:fifo", limit=100)
    assert [event.payload["delta"] for event in events] == [
        f"{index:03d}" for index in range(40)
    ]
    assert [event.seq for event in events] == list(range(1, 41))
    assert bus.max_active_emits == 1
    await ledger.close()


def test_output_event_bus_logs_when_full_queue_drops_event(
    caplog: pytest.LogCaptureFixture,
) -> None:

    def _event(seq: int) -> OutputEvent:
        return OutputEvent(
            seq=seq,
            thread_key="web:full",
            task_id="task_full",
            session_id="sess_full",
            specialist="main",
            kind="text_delta",
            payload={"delta": str(seq)},
            created_at="2026-11-28T00:00:00Z",
        )

    queue: asyncio.Queue[OutputEvent] = asyncio.Queue(maxsize=1)
    with caplog.at_level(logging.WARNING, logger="nika.events"):
        OutputEventBus._offer(queue, _event(1))
        OutputEventBus._offer(queue, _event(2))
    assert queue.get_nowait().seq == 2
    assert "Dropping OutputEvent seq=1" in caplog.text


async def test_unified_preview_bridge_same_loop_flush_keeps_accepted_events(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "same-loop-fifo.db")
    bridge = UnifiedPreviewBridge(
        bus=OutputEventBus(ledger),
        thread_key="web:same_loop_fifo",
        task_id="task_same_loop_fifo",
        session_id="sess_same_loop_fifo",
        specialist="main",
    )
    for index in range(6):
        bridge.publish(_delta_preview(index))
    await bridge.flush()
    bridge.publish(_delta_preview(99))
    await asyncio.gather(bridge.flush(), bridge.flush())
    events = await ledger.list_output_events("web:same_loop_fifo", limit=20)
    assert [event.payload["delta"] for event in events] == [
        f"{index:03d}" for index in range(6)
    ]
    assert [event.seq for event in events] == list(range(1, 7))
    await ledger.close()


async def test_tool_schema_hook_and_execution_cleanup_split() -> None:
    runtime = NikaToolRuntime()
    invalid = ToolSpec(
        name="invalid_schema",
        description="invalid",
        parameters={"type": "object", "required": "not-an-array"},
        mode=ToolExecutionMode.EXCLUSIVE,
        effect=ToolEffect.NON_IDEMPOTENT,
    )

    async def _handler(_args: Mapping[str, Any], _ctx: Any) -> Completed:
        return Completed("ran")

    with pytest.raises(jsonschema.SchemaError):
        runtime.register(invalid, _handler)
    assert runtime.catalog() == ()
    runtime.register(
        ToolSpec(
            name="demo",
            description="demo",
            parameters={"type": "object", "properties": {}},
        ),
        _handler,
    )
    hook_calls: list[str] = []

    async def _veto(
        name: str,
        _arguments: Mapping[str, Any],
        _session_id: str,
        _specialist: str,
    ) -> tuple[bool, str]:
        hook_calls.append(name)
        return (False, "blocked by regression test")

    runtime.set_pre_tool_hook(_veto)
    outcome = await runtime.invoke_direct("demo", {})
    assert outcome.is_error and "[HOOK_VETO]" in outcome.content
    assert hook_calls == ["demo"]
    runtime.bind_session(
        SessionIdentity(
            session_id="direct",
            task_id="task-cleanup",
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
            depth=0,
        )
    )
    runtime.grant_approval("direct", "demo")
    runtime.record_wiki_receipt("direct", "wiki-receipt")
    runtime.record_cloud_locked("direct")
    runtime.cleanup_execution("direct")
    assert runtime.get_identity("direct") is None
    assert not runtime.has_approval("direct", "demo")
    assert runtime.get_wiki_receipts("direct") == ("wiki-receipt",)
    assert runtime.is_cloud_locked("direct")
    runtime.cleanup_session("direct")
    assert runtime.get_wiki_receipts("direct") == ()
    assert not runtime.is_cloud_locked("direct")


def test_check_config_allows_workspace_paths_outside_home(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f'[runtime]\nattachments_dir = "{tmp_path / "outside-att"}"\n'
        f'[workspace]\nscratch_root = "{tmp_path / "outside-scratch"}"\n'
        '[providers.primary]\nprotocol = "openai"\n'
        'base_url = "http://127.0.0.1:9/v1"\napi_key_env = "CHECK_CFG_KEY"\n'
        '[models.default]\nprovider = "primary"\nmodel_id = "m-default"\n'
        '[specialists.main]\nmodel = "default"\n',
        encoding="utf-8",
    )
    rc = run_cli(
        [
            "check",
            "--repo-root",
            str(REPO_ROOT),
            "--db",
            str(tmp_path / "check.db"),
            "--config",
            str(cfg_path),
        ],
        env_override={"CHECK_CFG_KEY": "test_key"},
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0, payload
    assert payload["status"] == "ok"
    assert "mount_errors" not in payload


def test_status_exact_budget_threshold_and_latest_dreamed_at(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "status.db"
    dreamed_at = asyncio.run(seed_dreamed_db(db_path, "status_threshold"))

    async def _record_exact_budget() -> None:
        ledger = NikaLedger(db_path)
        try:
            await ledger.record_usage(
                UsageEvent(
                    specialist="main",
                    provider_name="test",
                    model_id="m-test",
                    input_tokens=1,
                    output_tokens=1,
                    cached_tokens=0,
                    est_cost_usd=1.5,
                )
            )
        finally:
            await ledger.close()

    asyncio.run(_record_exact_budget())
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f'''[runtime]\nmemory_dir = "{tmp_path / "memory"}"\n[budget]\ndaily_warn_usd = 1.5\n''',
        encoding="utf-8",
    )
    assert (
        run_cli(
            ["status", "--config", str(cfg_path), "--db", str(db_path)],
            env_override={},
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["daily_usage"]["est_cost_usd"] == 1.5
    assert payload["latest_dreamed_at"] == dreamed_at
    assert payload["alerts"] == ["daily_budget_exceeded"]
    assert "docker_ready" not in payload
    cfg_path.write_text(
        f'''[runtime]\nmemory_dir = "{tmp_path / "memory"}"\n[budget]\ndaily_warn_usd = 0.0\n''',
        encoding="utf-8",
    )
    assert (
        run_cli(
            ["status", "--config", str(cfg_path), "--db", str(db_path)],
            env_override={},
        )
        == 0
    )
    disabled = json.loads(capsys.readouterr().out)
    assert disabled["alerts"] == []


async def test_specialist_fallback_without_fast_alias(tmp_path: Path) -> None:
    home = tmp_path / "fallback-home"
    home.mkdir()
    config_path = home / "config.toml"
    config_path.write_text(
        '\n[providers.primary]\nprotocol = "openai"\nbase_url = "http://127.0.0.1:9/v1"\napi_key_env = "SERVE_TEST_API_KEY"\n[models.default]\nprovider = "primary"\nmodel_id = "m-default"\n[models.reasoning]\nprovider = "primary"\nmodel_id = "m-reasoning"\n[specialists.main]\nmodel = "default"\n[specialists.coder]\nmodel = "missing"\n',
        encoding="utf-8",
    )
    cfg = load_nika_config(config_path)
    ledger = NikaLedger(home / "fallback.db")
    try:
        main, resolver = _build_routing_provider_graph(
            cfg, {"SERVE_TEST_API_KEY": "secret"}, ledger
        )
        assert main.has_usable_backend()
        missing = resolver("eval")
        invalid = resolver("coder")
        assert isinstance(missing, RoutingModelProvider)
        assert isinstance(invalid, RoutingModelProvider)
        assert missing._model_alias == "default"
        assert invalid._model_alias == "default"
        await main.close()
    finally:
        await ledger.close()


def test_pid_cleanup_only_removes_current_process_file(tmp_path: Path) -> None:
    pid_file = tmp_path / "nika.pid"
    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    _remove_owned_pid(tmp_path)
    assert not pid_file.exists()
    pid_file.write_text("999999", encoding="utf-8")
    _remove_owned_pid(tmp_path)
    assert pid_file.read_text(encoding="utf-8") == "999999"


def test_eval_and_verify_paths_are_portable() -> None:
    eval_source = (REPO_ROOT / "src/nika/eval/stage3.py").read_text(
        encoding="utf-8"
    )
    verify_source = (REPO_ROOT / "scripts/verify.sh").read_text(
        encoding="utf-8"
    )
    snapshot_source = (
        REPO_ROOT / "src/nika/eval/rsi/repo_snapshot.py"
    ).read_text(encoding="utf-8")
    assert "/Users/user/" not in eval_source
    assert "/Users/user/" not in verify_source
    assert "/Users/user/" not in snapshot_source
    assert "Path(sys.executable).parent" in eval_source
    assert '[sys.executable, "-m", "pytest", "-q"]' in eval_source
    assert "command -v bits" in verify_source
    assert "nextloop.__file__" in verify_source
    assert "NIKA_VENV_BIN" in verify_source
    assert "BITS_BIN" in verify_source
    subprocess.run(
        ["bash", "-n", str(REPO_ROOT / "scripts/verify.sh")], check=True
    )


def _load_check_hygiene() -> ModuleType:
    script = (
        Path(__file__).resolve().parents[1] / "scripts" / "check_hygiene.py"
    )
    spec = importlib.util.spec_from_file_location("check_hygiene", script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load hygiene checker at {script}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def hygiene() -> ModuleType:
    return _load_check_hygiene()


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    )


def test_version_pin_matches_installed_nextloop() -> None:
    verify_nextloop_version()
    with pytest.raises(HarnessError, match="nextloop API mismatch"):
        verify_nextloop_version(
            api_version="0.9.0", event_schema=EXPECTED_EVENT_SCHEMA
        )
    with pytest.raises(HarnessError, match="event schema mismatch"):
        verify_nextloop_version(
            api_version=EXPECTED_NEXTLOOP_API, event_schema="9.9"
        )


def test_core_contracts_validate_and_redact_secrets() -> None:
    target = ReplyTarget(
        kind=ReplyKind.POCKET_CALLBACK,
        callback_url=" https://pocket.example.com/cb ",
        callback_token="cbk_super_secret",
        metadata={"todo_id": "t1"},
    )
    assert target.callback_url == "https://pocket.example.com/cb"
    assert "cbk_super_secret" not in repr(target)
    with pytest.raises(TypeError):
        target.metadata["x"] = "mutated"  # type: ignore[index]
    envelope = IngressEnvelope(
        event_id=" feishu:om_1 ",
        source=IngressSource.FEISHU,
        thread_key=" feishu:dm:oc_test ",
        prompt=" hello ",
        reply_target=ReplyTarget(
            kind=ReplyKind.FEISHU_CARD, channel_id="oc_test"
        ),
    )
    assert envelope.event_id == "feishu:om_1"
    assert envelope.thread_key == "feishu:dm:oc_test"
    identity = SessionIdentity(
        session_id="sess_1",
        task_id="task_1",
        specialist=SpecialistId.MAIN,
        kind=TaskKind.INGRESS,
        depth=0,
    )
    assert identity.depth == 0
    assert TaskStatus.RUNNING.value == "running"
    assert ReportStatus.DONE.value == "done"
    with pytest.raises(ValueError, match="depth"):
        SessionIdentity(
            session_id="sess_2",
            task_id="task_2",
            specialist=SpecialistId.TOP_TALENT,
            kind=TaskKind.CONSULT,
            depth=2,
        )


def test_eval_infra_vs_behavior_classification() -> None:
    err_500 = ProviderError(
        "OpenAI HTTP 500: internal", retryable=False, code="500"
    )
    assert classify_provider_exception(err_500) == EvalOutcomeKind.INFRA_ERROR
    err_409 = ProviderError("Conflict 409", retryable=False, code="409")
    assert classify_provider_exception(err_409) == EvalOutcomeKind.FAILED
    req = httpx.Request("POST", "https://api.example.com/v1")
    resp_503 = httpx.Response(503, request=req)
    status_err = httpx.HTTPStatusError("503", request=req, response=resp_503)
    assert (
        classify_provider_exception(status_err) == EvalOutcomeKind.INFRA_ERROR
    )


def test_provider_settings_and_tls_fail_closed(tmp_path: Path) -> None:
    settings = LiveProviderSettings(
        base_url="https://api.example.com/v1",
        api_key="my_secret_token",
        ca_bundle=str(tmp_path / "missing.pem"),
    )
    assert "my_secret_token" not in repr(settings)
    with pytest.raises(FileNotFoundError, match="ca_bundle"):
        build_http_client(settings)
    with pytest.raises(ValueError, match="partial"):
        load_provider_settings(
            {"NIKA_EVAL_BASE_URL": "https://api.example.com/v1"},
            tmp_path / "none.json",
        )


def test_judge_verdict_parser_strict_rubric_and_prose_braces() -> None:
    prose = 'Note {ref}\n{"grounded": true, "concise": true, "rubric_ok": true, "reason": "ok"}'
    parsed = parse_judge_verdict(prose, rubric="must cite rev")
    assert parsed.passed is True
    missing_rubric = parse_judge_verdict(
        '{"grounded": true, "concise": true, "reason": "omitted rubric"}',
        rubric="must cite rev",
    )
    assert missing_rubric.passed is False
    unfaithful = parse_judge_verdict(
        '{"grounded": false, "concise": true, "reason": "invented sha"}'
    )
    assert unfaithful.passed is False
    assert parse_judge_verdict("not json at all").passed is False


@pytest.mark.parametrize(
    "raw",
    [
        'Note {ref}\n{"grounded": false, "concise": true, "reason": "no"}\n{"grounded": true, "concise": true, "reason": "yes"}',
        '{"grounded": true, "concise": true, "reason": "same"}\n{"grounded": true, "concise": true, "reason": "same"}',
    ],
)
def test_judge_verdict_rejects_multiple_verdict_objects(raw: str) -> None:
    parsed = parse_judge_verdict(raw)
    assert parsed.passed is False
    assert parsed.reason == "multiple verdict objects"


def test_hygiene_scans_staged_blob_after_worktree_edit(
    tmp_path: Path, hygiene: ModuleType
) -> None:
    _git(tmp_path, "init")
    secret = "ghp_" + "A" * 20
    target = tmp_path / "staged.txt"
    target.write_text(secret, encoding="utf-8")
    _git(tmp_path, "add", "staged.txt")
    target.write_text("benign working-tree contents\n", encoding="utf-8")
    assert hygiene._check_workspace_secrets(tmp_path) == [
        f"staged.txt:{secret}"
    ]


def test_hygiene_scans_untracked_worktree_file(
    tmp_path: Path, hygiene: ModuleType
) -> None:
    _git(tmp_path, "init")
    secret = "xoxb-" + "ab-" * 5
    (tmp_path / "untracked.txt").write_text(secret, encoding="utf-8")
    assert hygiene._check_workspace_secrets(tmp_path) == [
        f"untracked.txt:{secret}"
    ]


@pytest.mark.parametrize(
    "sample",
    [
        "-----BEGIN " + "RSA PRIVATE KEY-----",
        "ghp_" + "A" * 20,
        "github_pat_" + "Ab_" * 7,
        "xoxb-" + "ab-" * 5,
        "AKIA" + "ABCDEFGHIJKLMNOP",
        "SOME_API_KEY=" + "a1+" * 8,
        "SOME_SECRET=" + "Z9_" * 8,
    ],
)
def test_hygiene_detects_extended_secret_patterns(
    sample: str, hygiene: ModuleType
) -> None:
    assert hygiene.FORBIDDEN_TRACKED.search(sample) is not None


@pytest.mark.parametrize(
    "sample",
    [
        "API_KEY=your_pocket_webhook_secret_123",
        'APP_SECRET="test_fake_secret_1234567890"',
        "ACCESS_TOKEN=pkt_tok",
        "ACCESS_TOKEN=wh_sec",
        "ACCESS_TOKEN=cbk_super_secret_1234567890",
        "API_KEY=1234567890abcdef",
        "PRIVATE_KEY_DATA",
        "TOP_SECRET=do_not_leak",
    ],
)
def test_hygiene_allows_existing_test_placeholders(
    sample: str, hygiene: ModuleType
) -> None:
    assert hygiene.FORBIDDEN_TRACKED.search(sample) is None


def test_runtime_rejects_removed_dispatch_mode_key(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '[runtime]\ndispatch_mode = "orchestrate"\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="dispatch_mode"):
        load_nika_config(cfg_path)
