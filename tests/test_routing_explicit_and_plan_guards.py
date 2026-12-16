"""Regression tests for PR2 review: explicit role pins, Dreaming routing,
boolean max_output_tokens rejection, and plan-only submit_plan exposure."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import httpx
from nextloop import Completed, SQLiteEventStore, ToolCall

from nika.config import NikaConfig, _parse_runtime, load_nika_config
from nika.contracts import (
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    SessionIdentity,
    TaskKind,
)
from nika.daemon.assembly import build_configured_serve_runtime
from nika.daemon.maintenance import _build_dreaming_engine
from nika.im.feishu import FeishuAdapter, RecordedFeishuTransport
from nika.model_catalog import CatalogEntry, ModelCatalogStore
from nika.model_routes import ModelRouteStore
from nika.models.models import RoutingModelProvider
from nika.runtime.scheduler import NikaScheduler, SchedulerDeps
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.workspace.extensions import FilesystemExtensionEngine
from tests.support import StaticModelProvider

_REPO_ROOT = Path(__file__).resolve().parents[1]

_CONFIG_WITH_PRO_EXPLICIT = """\
[providers.local]
protocol = "openai"
base_url = "https://local.example.com/v1"
api_key_env = "TEST_ROUTING_KEY"

[models.pro]
provider = "local"
model_id = "m-pro"

[models.deep]
provider = "local"
model_id = "m-deep"

[specialists.main]
model = "pro"

[specialists.eval]
model = "pro"
"""

_CONFIG_EXPLICIT_FAST_VS_OMITTED = """\
[providers.local]
protocol = "openai"
base_url = "https://local.example.com/v1"
api_key_env = "TEST_ROUTING_KEY"

[models.fast]
provider = "local"
model_id = "m-fast"

[models.pro]
provider = "local"
model_id = "m-pro"

[specialists.main]
model = "fast"

[specialists.coder]
model = "fast"

[specialists.eval]
tools = ["read"]
"""


def _seed_home(tmp_path: Path, toml_text: str) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(toml_text, encoding="utf-8")
    return home


def _build_router(home: Path) -> RoutingModelProvider:
    cfg = load_nika_config(home / "config.toml")
    return RoutingModelProvider.from_config(
        cfg,
        {"TEST_ROUTING_KEY": "k"},
        factory=lambda _p, m, _k: StaticModelProvider(m.model_id),
        route_store=ModelRouteStore(home / "model_routes.toml"),
        catalog_store=ModelCatalogStore(home / "model_catalog.toml"),
    )


def _http_app(router: RoutingModelProvider) -> Any:
    auth = SingleUserAuth.from_plaintext("pw")
    sched = type("_S", (), {"_deps": type("_D", (), {"packs": {}})()})()
    adapter = FeishuAdapter(scheduler=cast(Any, sched), allowlist=frozenset())
    return create_http_app(
        HttpDaemonDeps(
            feishu_adapter=adapter,
            pocket_adapter=None,
            feishu_verification_token="",
            auth=auth,
            model_router=router,
        )
    )


def test_explicit_pro_equal_to_default_survives_live_reload_and_restart(
    tmp_path: Path,
) -> None:
    """Role explicitly bound to pro (== initial catalog default) keeps pro
    when the default flips to deep: live, after config reload, after restart.
    Meanwhile an unbound role follows the new default."""
    home = _seed_home(tmp_path, _CONFIG_WITH_PRO_EXPLICIT)
    ModelCatalogStore(home / "model_catalog.toml").set_default("pro")

    router = _build_router(home)
    assert router.for_specialist("eval").current_alias() == "pro"
    assert router.for_specialist("coder").current_alias() == "pro"

    router.set_default_model("deep")
    assert router.for_specialist("eval").current_alias() == "pro"
    assert router.for_specialist("coder").current_alias() == "deep"

    # Hot reload (re-read TOML + rebuild provider graph as SIGHUP does).
    reloaded = _build_router(home)
    assert reloaded.for_specialist("eval").current_alias() == "pro"
    assert reloaded.for_specialist("coder").current_alias() == "deep"

    # Process restart: fresh stores, config untouched on disk.
    cfg_text = (home / "config.toml").read_text(encoding="utf-8")
    restarted = _build_router(home)
    assert (home / "config.toml").read_text(encoding="utf-8") == cfg_text
    assert restarted.for_specialist("eval").current_alias() == "pro"
    assert restarted.for_specialist("coder").current_alias() == "deep"


def test_explicit_coder_fast_is_distinct_from_omitted_across_reload(
    tmp_path: Path,
) -> None:
    """Explicit coder.model = 'fast' is a hard pin even though 'fast' is the
    fallback alias name; an omitted model field follows the catalog default."""
    home = _seed_home(tmp_path, _CONFIG_EXPLICIT_FAST_VS_OMITTED)
    router = _build_router(home)
    cfg = load_nika_config(home / "config.toml")
    assert cfg.specialists["coder"].has_explicit_model is True
    assert cfg.specialists["eval"].has_explicit_model is False

    router.set_default_model("pro")
    assert router.for_specialist("coder").current_alias() == "fast"
    assert router.for_specialist("eval").current_alias() == "pro"
    assert router.for_specialist("main").current_alias() == "fast"

    # Hot reload & restart keep explicit coder=fast while eval follows pro.
    for _ in range(2):
        fresh = _build_router(home)
        assert fresh.for_specialist("coder").current_alias() == "fast"
        assert fresh.for_specialist("eval").current_alias() == "pro"
        assert fresh.for_specialist("main").current_alias() == "fast"


def _capture_dreaming_provider(
    home: Path,
    tmp_path: Path,
    router: RoutingModelProvider,
    ctx: tuple[NikaLedger, list[Any]],
) -> None:
    ledger, seen = ctx
    class _CaptureAnalyzer:
        def __init__(self, provider: Any) -> None:
            seen.append(provider)

        def __call__(self, _prompt: str) -> Any:
            return None

    store = SQLiteEventStore(str(tmp_path / "dream.db"))
    engine = _build_dreaming_engine(
        cfg=load_nika_config(home / "config.toml"),
        ledger=ledger,
        store=store,
        memory_dir=tmp_path / "mem",
        wiki_registry=None,
        main_routing=router,
        fallback_provider=router,
        analyzer_factory=_CaptureAnalyzer,
    )
    assert engine is not None and seen


async def test_dreaming_background_provider_matches_web_api_not_main(
    tmp_path: Path,
) -> None:
    """Background Dreaming must use the same provider alias as the Web
    /api/models/dreaming page (persisted dreaming route or catalog default),
    never main's explicit binding."""
    home = _seed_home(tmp_path, _CONFIG_WITH_PRO_EXPLICIT)
    ModelCatalogStore(home / "model_catalog.toml").set_default("deep")
    router = _build_router(home)
    assert router.for_specialist("main").current_alias() == "pro"
    ledger = NikaLedger(tmp_path / "dream.db")
    seen: list[Any] = []
    transport = httpx.ASGITransport(app=_http_app(router))
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            page = (await client.get("/api/models/dreaming")).json()
            assert page["alias"] == "deep"
            _capture_dreaming_provider(home, tmp_path, router, (ledger, seen))
            assert seen[-1].current_alias() == page["alias"]
            # dreaming._call_llm wraps with_parameters(max_tokens) per call.
            assert (
                seen[-1].with_parameters({"max_tokens": 256}).current_alias()
                == page["alias"]
            )

            # Switch Dreaming via Web API -> background provider follows live.
            sw = await client.post(
                "/api/models/dreaming", json={"alias": "pro"}
            )
            assert sw.status_code == 200
            after = (await client.get("/api/models/dreaming")).json()
            assert after["alias"] == "pro"
            assert seen[-1].current_alias() == after["alias"]
    finally:
        await ledger.close()


def _saved_cap(home: Path) -> int | None:
    cfg = load_nika_config(home / "config.toml")
    return cfg.models["pro"].max_output_tokens


async def test_http_max_output_tokens_rejects_booleans_and_preserves_cap(
    tmp_path: Path,
) -> None:
    """PUT /api/models/<alias> with JSON false/true must return 400 and keep
    the previously saved cap intact across config reload; omitted/set/null
    retain their three-state semantics."""
    home = _seed_home(tmp_path, _CONFIG_WITH_PRO_EXPLICIT)
    ModelCatalogStore(home / "model_catalog.toml").upsert(
        CatalogEntry(
            alias="pro",
            provider="local",
            model_id="m-pro",
            max_output_tokens=8192,
        )
    )
    router = _build_router(home)
    transport = httpx.ASGITransport(app=_http_app(router))
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as client:
        await client.post("/auth/login", json={"password": "pw"})
        for bad in (False, True):
            resp = await client.put(
                "/api/models/pro",
                json={"model_id": "m-pro", "max_output_tokens": bad},
            )
            assert resp.status_code == 400, f"{bad!r} must be rejected"
            assert _saved_cap(home) == 8192
            assert router._models["pro"].max_output_tokens == 8192

        omitted = await client.put(
            "/api/models/pro", json={"model_id": "m-pro-v2"}
        )
        assert omitted.status_code == 200
        assert _saved_cap(home) == 8192

        updated = await client.put(
            "/api/models/pro",
            json={"model_id": "m-pro-v2", "max_output_tokens": 4096},
        )
        assert updated.status_code == 200
        assert _saved_cap(home) == 4096

        cleared = await client.put(
            "/api/models/pro",
            json={"model_id": "m-pro-v2", "max_output_tokens": None},
        )
        assert cleared.status_code == 200
        assert _saved_cap(home) is None


def _make_plan_scheduler(
    home: Path, store: SQLiteEventStore, ledger: NikaLedger
) -> NikaScheduler:
    pack_dir = home / "specialists" / "reviewer"
    pack_dir.mkdir(parents=True)
    (pack_dir / "AGENTS.md").write_text("reviewer", encoding="utf-8")
    (pack_dir / "pack.toml").write_text(
        'schema = "nika.specialist/v1"\nname = "reviewer"\n'
        'min_nextloop = "1.3.2"\nevent_schema = "1.1"\n'
        'tools = ["read", "write", "submit_plan"]\n',
        encoding="utf-8",
    )
    cfg = NikaConfig(runtime=_parse_runtime({"home_dir": str(home)}))
    rt = build_configured_serve_runtime(
        repo_root=_REPO_ROOT,
        cfg=cfg,
        store=store,
        ledger=ledger,
        extension_engine=FilesystemExtensionEngine(home / "extensions"),
        env={},
        callback_http=cast(Any, None),
    )
    base = rt.packs["reviewer"]
    pack = replace(base, tools=base.tools | {"submit_plan"})
    return NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            runtime=rt.runtime,
            feishu_transport=RecordedFeishuTransport(),
            provider=StaticModelProvider("m"),
            packs={"reviewer": pack},
            skill_admin=rt.skill_admin,
        )
    )


async def _exercise_submit_plan(
    sched: NikaScheduler, ledger: NikaLedger, mode: str
) -> tuple[set[str], Any, bool]:
    tk = f"web:plan_guard_{mode}"
    await ledger.set_thread_execution_mode(tk, mode)
    await ledger.accept_ingress(
        IngressEnvelope(
            f"ev_{mode}", "web", tk, "build", ReplyTarget(ReplyKind.WEB_ONLY)
        )
    )
    task = await ledger.get_active_task(tk)
    assert task is not None
    task = replace(task, specialist="reviewer")
    pack = sched._deps.packs["reviewer"]
    scoped, _ = sched._assemble_runtime_and_config(task, pack)
    ident = SessionIdentity(
        task.session_id, task.task_id, "reviewer", TaskKind.INGRESS, 0
    )
    outer = sched._deps.runtime.wrap_outermost(scoped, ident)
    plan_args = {"goal": "ship", "steps": ["step 1"]}
    out = await outer.execute(
        ToolCall(f"c_{mode}", "submit_plan", json.dumps(plan_args)),
        plan_args,
        session_id=task.session_id,
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    refreshed = await ledger.get_task(task.task_id)
    approved = bool(refreshed and refreshed.pending_approval_scope)
    return {s.name for s in outer.catalog()}, out, approved


async def test_submit_plan_only_visible_and_executable_in_plan_mode(
    tmp_path: Path,
) -> None:
    """Normal tasks must neither see nor execute submit_plan (even if granted
    in pack.tools); plan tasks expose it and transition to plan_approval."""
    db = tmp_path / "plan_guard.db"
    store = SQLiteEventStore(str(db))
    ledger = NikaLedger(db)
    sched = _make_plan_scheduler(tmp_path / "home", store, ledger)
    try:
        norm_names, norm_out, norm_ok = await _exercise_submit_plan(
            sched, ledger, "normal"
        )
        assert "submit_plan" not in norm_names
        assert "write" in norm_names
        assert isinstance(norm_out, Completed) and norm_out.is_error
        assert not norm_ok

        plan_names, plan_out, plan_ok = await _exercise_submit_plan(
            sched, ledger, "plan"
        )
        assert "submit_plan" in plan_names
        assert "write" not in plan_names
        assert isinstance(plan_out, Completed) and not plan_out.is_error
        assert plan_ok
    finally:
        await sched.close()
        await ledger.close()
