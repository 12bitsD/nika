"""M0 Verifier suite: legacy DB migration, concurrency, routing fallback, SSE, config."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx
import jsonschema  # type: ignore[import-untyped]
import pytest
from nextloop import (
    CandidateRequest,
    Completed,
    FinishReason,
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
from nika.config import (
    ModelEntry,
    ensure_nika_home,
    load_nika_config,
    load_secrets_env,
    validate_colima_mount_paths,
)
from nika.contracts import (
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
)
from nika.db import SCHEMA_VERSION, IngressAction, NikaLedger
from nika.events import OutputEventBus, UnifiedPreviewBridge
from nika.feishu import FeishuAdapter, RecordedFeishuTransport
from nika.http_app import HttpDaemonDeps, NikaHttpServer
from nika.models import RoutingModelProvider
from nika.packs import SpecialistPack, load_specialist_packs
from nika.scheduler import ORCHESTRATION_TOOLS, NikaScheduler, SchedulerDeps
from nika.tools import NikaToolRuntime

REPO_ROOT = Path(__file__).resolve().parent.parent

_STAGE4_LEGACY_DDL = """
CREATE TABLE ingress_events (
    event_id    TEXT PRIMARY KEY,
    source      TEXT NOT NULL CHECK (source IN ('feishu', 'pocket')),
    thread_key  TEXT NOT NULL,
    task_id     TEXT NOT NULL,
    received_at TEXT NOT NULL
);
CREATE TABLE tasks (
    task_id           TEXT PRIMARY KEY,
    session_id        TEXT NOT NULL UNIQUE,
    parent_task_id    TEXT,
    origin_event_id   TEXT,
    origin_call_id    TEXT,
    thread_key        TEXT NOT NULL,
    kind              TEXT NOT NULL
                      CHECK (kind IN ('ingress', 'dispatch', 'consult')),
    specialist        TEXT NOT NULL CHECK (
                      specialist IN (
                          'main', 'top_talent', 'coder', 'doc_research', 'eval'
                      )),
    depth             INTEGER NOT NULL CHECK (depth IN (0, 1)),
    status            TEXT NOT NULL CHECK (
                      status IN (
                          'queued', 'running', 'need_decision',
                          'blocked', 'done', 'failed'
                      )),
    report_status     TEXT CHECK (
                      report_status IS NULL OR report_status IN (
                          'done', 'need_decision', 'blocked',
                          'handoff', 'dispatched'
                      )),
    prompt            TEXT NOT NULL,
    reply_target_json TEXT,
    summary           TEXT,
    final_message_id  TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE TABLE threads (
    thread_key      TEXT PRIMARY KEY,
    active_task_id  TEXT UNIQUE,
    last_session_id TEXT,
    last_specialist TEXT,
    last_task_id    TEXT,
    updated_at      TEXT NOT NULL
);
"""


async def test_legacy_stage4_db_migration_preserves_rows_and_lifts_checks(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy_stage4.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(_STAGE4_LEGACY_DDL)
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, NULL, ?, NULL, ?, 'ingress', 'main', 0, "
        "'done', 'done', 'old prompt', NULL, 'old summary', 'fm_old', "
        "'2026-11-24T00:00:00Z', '2026-11-24T00:01:00Z')",
        ("task_old", "sess_old", "feishu:om_old", "feishu:dm:oc_old"),
    )
    conn.execute(
        "INSERT INTO ingress_events VALUES (?, 'feishu', ?, ?, '2026-11-24T00:00:00Z')",
        ("feishu:om_old", "feishu:dm:oc_old", "task_old"),
    )
    conn.execute(
        "INSERT INTO threads VALUES (?, NULL, 'sess_old', NULL, 'task_old', '2026-11-24T00:01:00Z')",
        ("feishu:dm:oc_old",),
    )
    for thread_key in (
        "pocket:delivery:old",
        "feishu:comment:doc:old",
        "feishu:thread:old",
        "feishu:other:old",
    ):
        conn.execute(
            "INSERT INTO threads VALUES (?, NULL, NULL, NULL, NULL, "
            "'2026-11-24T00:01:00Z')",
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

        # Extensible source="web", custom specialist, and interrupted status.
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
            f"upstream {self._code}",
            retryable=self._retryable,
            code=self._code,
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
                input_tokens=100_000, output_tokens=50_000, cached_tokens=20_000
            )
            if False
            else ModelUsage(
                input_tokens=100_000,
                output_tokens=50_000,
                cached_input_tokens=20_000,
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
            fallback="fast",  # intentional cycle to test cycle-safe chain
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
        assert summary["input_tokens"] == 100_000
        assert summary["output_tokens"] == 50_000
        assert summary["cached_tokens"] == 20_000

        events = await bus.replay("web:th_stream", after_seq=0)
        deltas = [
            ev.payload["delta"] for ev in events if ev.kind == "text_delta"
        ]
        finals = [ev.payload["text"] for ev in events if ev.kind == "final"]
        assert deltas == ["hello ", "fallback"]
        assert finals == ["hello fallback"]

        # Non-retryable error must propagate without calling fallback.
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
        # Seed a task paused in NEED_DECISION, then decide via ControlAction.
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

        # Stream persisted events over Starlette SSE with Last-Event-ID resume.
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

        # Two-stage cleanup guard: archived+dreamed waits for export.
        await ledger.mark_thread_dreamed("feishu:dm:oc_sync")
        assert await ledger.list_purgeable_threads(retention_days=30) == ()
        await ledger.mark_thread_exported("feishu:dm:oc_sync")
        purgeable = await ledger.list_purgeable_threads(retention_days=30)
        assert [t.thread_key for t in purgeable] == ["feishu:dm:oc_sync"]

        # Independent FTS5 search & local schedules catch-up query.
        await ledger.upsert_trace_fts(
            session_id="sess_fts_1",
            thread_key="feishu:dm:oc_sync",
            source="feishu_dm",
            specialist="main",
            content="colima virtiofs mount verification passed",
        )
        hits = await ledger.search_trace_fts("virtiofs", source="feishu_dm")
        assert len(hits) == 1 and hits[0].session_id == "sess_fts_1"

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
        'export NIKA_EXPORT="exported value"\n'
        "NIKA_SINGLE='a\"b'\n"
        'NIKA_DOUBLE="it\'s"\n'
        'NIKA_MISMATCH="mixed\'\n'
        'NIKA_TRAILING="value" trailing\n'
        "export NIKA_PLAIN = unquoted\n",
        encoding="utf-8",
    )
    assert load_secrets_env(sec) == {
        "NIKA_EXPORT": "exported value",
        "NIKA_SINGLE": 'a"b',
        "NIKA_DOUBLE": "it's",
        "NIKA_MISMATCH": '"mixed\'',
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


def test_config_loader_secrets_and_colima_home_mount_guard(
    tmp_path: Path,
) -> None:
    home = ensure_nika_home(tmp_path / "fake_home" / ".nika")
    assert (home / "extensions" / "hooks").is_dir()
    sec = home / "secrets.env"
    sec.write_text('# comment\nNIKA_KEY="s3cr3t"\n', encoding="utf-8")
    assert load_secrets_env(sec) == {"NIKA_KEY": "s3cr3t"}

    cfg_path = home / "config.toml"
    cfg_path.write_text(
        """
[runtime]
port = 9001
[providers.primary]
protocol = "openai"
base_url = "https://api.example.com/v1"
api_key_env = "NIKA_KEY"
[models.fast]
provider = "primary"
model_id = "m1"
[sandbox]
workspace_roots = ["~/Projects"]
[sandbox.profiles.coder]
backend = "docker_persistent"
mounts = ["workspace_roots:rw", "attachments:ro"]
[wiki.personal]
root_path = "~/Desktop/0h"
default_state = "draft"
[specialists.main]
model = "fast"
sandbox_profile = "none"
""",
        encoding="utf-8",
    )
    cfg = load_nika_config(cfg_path)
    assert cfg.runtime.port == 9001
    assert cfg.models["fast"].model_id == "m1"
    assert cfg.sandbox.profiles["coder"].backend == "docker_persistent"
    assert cfg.wikis["personal"].default_state == "draft"
    built = RoutingModelProvider.from_config(cfg, {"NIKA_KEY": "s3cr3t"})
    assert built is not None

    fake_home = tmp_path / "fake_home"
    ok_errs = validate_colima_mount_paths(
        (fake_home / "Projects",), home_root=fake_home
    )
    assert ok_errs == []
    bad_errs = validate_colima_mount_paths(
        (Path("/var/folders/outside"),), home_root=fake_home
    )
    assert len(bad_errs) == 1 and "Colima virtiofs" in bad_errs[0]


class _ClosableDeltaProvider(_DeltaFallbackProvider):
    def __init__(self) -> None:
        super().__init__(("ok",))
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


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


class _NoRowConnection:
    def execute(self, _sql: str, _params: object = ()) -> _NoRowConnection:
        return self

    def fetchone(self) -> None:
        return None


async def test_search_trace_fts_escapes_user_tokens_and_usage_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = NikaLedger(tmp_path / "fts-literals.db")
    await ledger.upsert_trace_fts(
        session_id="sess_literals",
        thread_key="web:literals",
        source="web",
        specialist="main",
        content='alpha OR beta "quoted" colon: dash - star * (paren)',
    )
    for query in ("OR", '"', ":", "-", "*", "(", ")"):
        await ledger.search_trace_fts(query)

    hits = await ledger.search_trace_fts('alpha OR "quoted"')
    assert len(hits) == 1
    assert hits[0].session_id == "sess_literals"
    assert await ledger.search_trace_fts("  \t\n ") == ()
    await ledger.close()

    monkeypatch.setattr(ledger, "_conn", _NoRowConnection())
    assert await ledger.daily_usage_summary("2026-11-28") == {
        "day_utc": "2026-11-28",
        "calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_tokens": 0,
        "est_cost_usd": 0.0,
    }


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
            dec.task.task_id, ReportStatus.NEED_DECISION, "confirmation required"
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
        return False, "blocked by regression test"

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
