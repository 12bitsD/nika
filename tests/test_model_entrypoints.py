"""End-to-end model routing checks across Web, Feishu, and scheduler entrypoints."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from nika.config import load_nika_config
from nika.contracts import (
    ControlAction,
    ControlActionKind,
    TaskKind,
    TaskStatus,
)
from nika.core.tools import NikaToolRuntime
from nika.daemon.maintenance import _build_dreaming_engine
from nika.im.feishu import FeishuAdapter, RecordedFeishuTransport
from nika.model_catalog import ModelCatalogStore
from nika.model_routes import ModelRouteStore
from nika.models.models import RoutingModelProvider
from nika.runtime.feishu_commands import _cmd_model
from nika.runtime.scheduler import NikaScheduler, SchedulerDeps
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import TaskRecord
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app

NO_FAST_CONFIG = (
    '[providers.p]\nprotocol = "openai"\n'
    'base_url = "https://example.invalid/v1"\napi_key_env = "DEMO_KEY"\n'
    '[models.pro]\nprovider = "p"\nmodel_id = "m-pro"\n'
    '[models.kimi]\nprovider = "p"\nmodel_id = "m-kimi"\n'
    "context_window = 256000\n"
    '[specialists.main]\nmodel = "pro"\n'
)


def _router(home: Path) -> RoutingModelProvider:
    (home / "config.toml").write_text(NO_FAST_CONFIG, encoding="utf-8")
    return RoutingModelProvider.from_config(
        load_nika_config(home / "config.toml"),
        {"DEMO_KEY": "k"},
        route_store=ModelRouteStore(home / "model_routes.toml"),
        catalog_store=ModelCatalogStore(home / "model_catalog.toml"),
    )


def _sched(router: RoutingModelProvider, ledger: NikaLedger, store: Any) -> Any:
    from nextloop import SQLiteEventStore

    event_store = store if store is not None else SQLiteEventStore(":memory:")
    return NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=event_store,
            provider=router,
            runtime=NikaToolRuntime(),
            packs={},
            feishu_transport=RecordedFeishuTransport(),
        )
    )


def _task(tid: str, role: str) -> TaskRecord:
    return TaskRecord(
        task_id=tid,
        session_id=f"sess_{tid}",
        parent_task_id=None,
        origin_event_id="ev_1",
        origin_call_id=None,
        thread_key="web:entry",
        kind=TaskKind.INGRESS,
        specialist=role,
        depth=0,
        status=TaskStatus.RUNNING,
        report_status=None,
        prompt="hi",
        reply_target=None,
        summary="",
        final_message_id=None,
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )


async def test_all_entrypoints_resolve_without_phantom_fast(
    tmp_path: Path,
) -> None:
    router = _router(tmp_path)
    auth = SingleUserAuth.from_plaintext("pw-route")
    ledger = NikaLedger(tmp_path / "http.db")
    sched = _sched(router, ledger, None)
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=sched, allowlist=frozenset()
            ),
            pocket_adapter=None,
            feishu_verification_token="",
            auth=auth,
            ledger=ledger,
            scheduler=sched,
            model_router=router,
        )
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw-route"})
            await _check_web_entrypoints(client)
        await _check_feishu_and_scheduler_entrypoints(sched, router, tmp_path)
    finally:
        await sched.close()
        await ledger.close()


async def _check_web_entrypoints(client: httpx.AsyncClient) -> None:
    m1 = (await client.get("/api/models?specialist=main")).json()
    assert m1["current"]["model"] == "pro"
    assert m1["current"]["configured_alias"] == "pro"
    tk = "web:route_ssot"
    g1 = (await client.get(f"/api/threads/{tk}/model?specialist=coder")).json()
    assert g1["model"] == "pro"
    sw = await client.post(
        f"/api/threads/{tk}/model",
        json={"specialist": "coder", "model": "kimi"},
    )
    assert sw.json()["model"] == "kimi"
    ctx_resp = await client.get(
        f"/api/threads/{tk}/context?specialist=coder"
    )
    ctx = ctx_resp.json()
    assert ctx["model"] == "kimi"
    assert ctx["context_window"] == 256000
    # Global default changes coder? coder now has a persisted route; main has
    # an explicit binding, so both keep their aliases.
    d = await client.post("/api/models/default", json={"alias": "kimi"})
    assert d.status_code == 200
    m_main = (await client.get("/api/models?specialist=main")).json()
    assert m_main["current"]["model"] == "pro"
    dr = (await client.get("/api/models/dreaming")).json()
    assert dr["alias"] == "kimi"


async def _check_feishu_and_scheduler_entrypoints(
    sched: Any, router: RoutingModelProvider, home: Path
) -> None:
    tk = "web:route_ssot"
    msg = await _cmd_model("", tk, sched, None)
    assert "`pro`" in msg and "m-pro" in msg
    default_msg = await _cmd_model("default kimi", tk, sched, None)
    assert "显式指定模型的角色保持不变" in default_msg
    # Card button switch on main -> persisted route wins over explicit pro.
    ctl = await sched.apply_control(
        ControlAction(
            action=ControlActionKind.SWITCH_MODEL,
            thread_key=tk,
            target="kimi",
            text="main",
            source="feishu",
        )
    )
    assert ctl["ok"] is True and ctl["model"] == "kimi"
    reloaded = _router(home)
    assert reloaded.for_specialist("main").current_alias() == "kimi"
    # Scheduler turn resolution: persisted route > explicit; turn pin > route.
    t_main = _task("t_main", "main")
    assert sched._provider_for(t_main).current_alias() == "kimi"
    sched._turn_model_overrides["t_main"] = "pro"
    assert sched._provider_for(t_main).current_alias() == "pro"
    adapter = FeishuAdapter(scheduler=sched, allowlist=frozenset())
    meta = adapter._model_picker_meta(sched._deps, tk, "main")
    assert meta is not None
    picked = [c[0] for c in meta.model_choices if c[2]]
    assert picked == ["kimi"]


def test_dreaming_maintenance_uses_unified_router(tmp_path: Path) -> None:
    router = _router(tmp_path)
    ledger = NikaLedger(tmp_path / "dream.db")
    from nextloop import SQLiteEventStore

    store = SQLiteEventStore(str(tmp_path / "dream.db"))
    captured: dict[str, Any] = {}

    class _Analyzer:
        def __init__(self, provider: Any) -> None:
            captured["alias"] = provider.current_alias()

        def __call__(self, _prompt: str) -> Any:
            return None

    import asyncio

    async def _run() -> None:
        try:
            engine = _build_dreaming_engine(
                cfg=load_nika_config(tmp_path / "config.toml"),
                ledger=ledger,
                store=store,
                memory_dir=tmp_path / "mem",
                wiki_registry=None,
                main_routing=router,
                fallback_provider=router,
                analyzer_factory=_Analyzer,
            )
            assert engine is not None
            assert captured["alias"] == "pro"
        finally:
            await ledger.close()

    asyncio.run(_run())
