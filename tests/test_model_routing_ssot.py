"""Single-source-of-truth model routing precedence and live transitions."""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import httpx
from nextloop import CandidateRequest

from nika.config import load_nika_config
from nika.im.feishu import FeishuAdapter
from nika.model_catalog import CatalogEntry, ModelCatalogStore
from nika.model_routes import ModelRouteStore
from nika.models.models import RoutingModelProvider
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app

BARE_MODELS = """[providers.p]
protocol = "openai"
base_url = "https://example.invalid/v1"
api_key_env = "DEMO_KEY"

[models.fast]
provider = "p"
model_id = "m-fast"

[models.pro]
provider = "p"
model_id = "m-pro"
max_output_tokens = 8192

[models.deep]
provider = "p"
model_id = "m-deep"
"""

BASE_CONFIG = (
    BARE_MODELS
    + '[specialists.main]\nmodel = "pro"\n'
    + '[specialists.coder]\nmodel = "fast"\n'
    + '[specialists.eval]\nmodel = "deep"\n'
)


def _write_config(home: Path, text: str = BASE_CONFIG) -> Path:
    cfg_path = home / "config.toml"
    cfg_path.write_text(text, encoding="utf-8")
    return cfg_path


def _build_router(home: Path) -> RoutingModelProvider:
    cfg = load_nika_config(home / "config.toml")
    return RoutingModelProvider.from_config(
        cfg,
        {"DEMO_KEY": "sk-test"},
        route_store=ModelRouteStore(home / "model_routes.toml"),
        catalog_store=ModelCatalogStore(home / "model_catalog.toml"),
    )


def _first_usable(candidates: tuple[str, ...], usable: frozenset[str]) -> str:
    for alias in candidates:
        if alias and alias in usable:
            return alias
    return sorted(usable)[0]


def _expected_winner(
    *,
    pin: str,
    route: str,
    explicit: str,
    cat_default: str,
    main_cfg: str,
    usable: frozenset[str],
) -> str:
    """Reference precedence: pin > route > explicit role > catalog default."""
    if pin:
        return pin
    explicit_pin = explicit
    return _first_usable(
        (
            route,
            explicit_pin,
            cat_default,
            main_cfg,
            "fast",
        ),
        usable,
    )


@dataclass(frozen=True)
class _Case:
    pin: str
    route: str
    explicit: str
    cat_default: str
    main_cfg: str


def _seed_truth_case(home: Path, c: _Case) -> ModelRouteStore:
    spec_toml = "".join(
        f"[specialists.{role}]\nmodel = '{alias}'\n"
        for role, alias in (("worker", c.explicit), ("main", c.main_cfg))
        if alias
    )
    # Emit the worker table even when model is omitted so field omission is
    # exercised through real TOML parsing rather than an absent table.
    if not c.explicit:
        spec_toml = "[specialists.worker]\ntools = ['read']\n" + spec_toml
    _write_config(home, BARE_MODELS + spec_toml)
    cat = ModelCatalogStore(home / "model_catalog.toml")
    cat.upsert(CatalogEntry(alias="gone", provider="p", model_id="m-gone"))
    cat.remove("gone")
    if c.cat_default:
        cat.set_default(c.cat_default)
    routes = ModelRouteStore(home / "model_routes.toml")
    if c.route:
        routes.set("worker", c.route)
    return routes


def test_routing_precedence_truth_table(tmp_path: Path) -> None:
    """Exhaustive 144-case truth table over all five routing layers."""
    usable = frozenset(("deep", "fast", "pro"))
    combos = itertools.product(
        ("", "deep"),
        ("", "deep", "gone"),
        ("", "fast", "pro", "gone"),
        ("", "deep", "gone"),
        ("", "pro"),
    )
    cases = [_Case(*values) for values in combos]
    for idx, case in enumerate(cases):
        home = tmp_path / f"case_{idx}"
        home.mkdir()
        routes = _seed_truth_case(home, case)
        raw_cfg = load_nika_config(home / "config.toml")
        assert set(raw_cfg.models) == usable
        router = RoutingModelProvider.from_config(
            raw_cfg,
            {"DEMO_KEY": "k"},
            route_store=routes,
            catalog_store=ModelCatalogStore(home / "model_catalog.toml"),
        )
        view = router.for_specialist("worker")
        if case.pin:
            view = view.with_model(case.pin)
        want = _expected_winner(
            pin=case.pin,
            route=case.route,
            explicit=case.explicit,
            cat_default=case.cat_default,
            main_cfg=case.main_cfg,
            usable=usable,
        )
        assert view.current_alias() == want, case
    assert len(cases) == 144


async def test_live_transitions_and_reload_preserve_explicit_bindings(
    tmp_path: Path,
) -> None:
    """Changing catalog default must not override explicit config bindings,
    and live resolution must match post-restart resolution."""
    _write_config(tmp_path)
    cat = ModelCatalogStore(tmp_path / "model_catalog.toml")
    cat.upsert(CatalogEntry(alias="kimi", provider="p", model_id="m-kimi"))
    router = _build_router(tmp_path)
    router.set_default_model("kimi")
    for _ in range(2):
        assert router.for_specialist("main").current_alias() == "pro"
        # coder.model = "fast" is explicit in TOML, so it stays pinned.
        assert router.for_specialist("coder").current_alias() == "fast"
        assert router.for_specialist("eval").current_alias() == "deep"
        # Unbound roles follow the live catalog default.
        assert router.for_specialist("doc_research").current_alias() == "kimi"
        router = _build_router(tmp_path)
    main_view = router.for_specialist("main")
    main_view.switch_model("kimi")
    reloaded = _build_router(tmp_path).for_specialist("main")
    assert reloaded.current_alias() == "kimi"
    assert reloaded.with_model("deep").current_alias() == "deep"
    main_view.switch_model("default")
    after_reset = _build_router(tmp_path).for_specialist("main")
    assert after_reset.current_alias() == "pro"
    router2 = _build_router(tmp_path)
    router2.set_default_model("kimi")
    await router2.remove_model("kimi")
    assert router2.for_specialist("coder").current_alias() == "fast"
    assert router2.for_specialist("doc_research").current_alias() == "pro"
    coder_reloaded = _build_router(tmp_path).for_specialist("coder")
    assert coder_reloaded.current_alias() == "fast"


async def test_remove_explicit_role_model_falls_back_live(
    tmp_path: Path,
) -> None:
    _write_config(tmp_path)
    router = _build_router(tmp_path)
    eval_view = router.for_specialist("eval")
    assert eval_view.current_alias() == "deep"
    await router.remove_model("deep")
    assert eval_view.current_alias() == "pro"
    assert eval_view.has_usable_backend() is True
    reloaded = _build_router(tmp_path)
    assert reloaded.for_specialist("eval").has_usable_backend() is True


def test_unknown_explicit_alias_falls_back_and_unkeyed_reports_unusable(
    tmp_path: Path,
) -> None:
    cfg_text = (
        '[providers.p]\nprotocol = "openai"\n'
        'base_url = "https://example.invalid/v1"\napi_key_env = "KEY_A"\n'
        '[providers.nokey]\nprotocol = "openai"\n'
        'base_url = "https://example.invalid/v1"\napi_key_env = "KEY_B"\n'
        '[models.default]\nprovider = "p"\nmodel_id = "m-def"\n'
        '[models.unkeyed]\nprovider = "nokey"\nmodel_id = "m-unkeyed"\n'
        '[specialists.main]\nmodel = "default"\n'
        '[specialists.coder]\nmodel = "missing"\n'
        '[specialists.eval]\nmodel = "unkeyed"\n'
    )
    _write_config(tmp_path, cfg_text)
    cfg = load_nika_config(tmp_path / "config.toml")
    router = RoutingModelProvider.from_config(cfg, {"KEY_A": "k"})
    coder = router.for_specialist("coder")
    assert coder._model_alias == "default"
    assert coder.current_alias() == "default"
    assert coder.has_usable_backend() is True
    eval_view = router.for_specialist("eval")
    assert eval_view.current_alias() == "unkeyed"
    assert eval_view.has_usable_backend() is False


async def _put_pro(
    client: httpx.AsyncClient, extra: dict[str, object]
) -> httpx.Response:
    payload: dict[str, object] = {
        "model_id": "m-pro",
        "provider": "p",
        **extra,
    }
    return await client.put("/api/models/pro", json=payload)


async def test_web_model_edit_preserves_max_output_tokens(
    tmp_path: Path,
) -> None:
    _write_config(tmp_path)
    router = _build_router(tmp_path)
    auth = SingleUserAuth.from_plaintext("pw-edit")
    sched = type("_S", (), {"_deps": type("_D", (), {"packs": {}})()})()
    sched_any = cast(Any, sched)
    adapter = FeishuAdapter(scheduler=sched_any, allowlist=frozenset())
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=adapter,
            pocket_adapter=None,
            feishu_verification_token="",
            auth=auth,
            model_router=router,
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.post("/auth/login", json={"password": "pw-edit"})
        listed = (await client.get("/api/models")).json()
        pro = next(m for m in listed["models"] if m["alias"] == "pro")
        assert pro["max_output_tokens"] == 8192
        # Exact payload shape sent by static/model_settings.js save().
        resp = await _put_pro(
            client,
            {"vision": True, "fallback": "fast", "context_window": 970000},
        )
        assert resp.status_code == 200, resp.text
        await _assert_cap_lifecycle(client, router, tmp_path, resp.json())


async def _assert_cap_lifecycle(
    client: httpx.AsyncClient,
    router: RoutingModelProvider,
    home: Path,
    body: dict[str, Any],
) -> None:
    models = {m["alias"]: m for m in body["models"]}
    assert models["pro"]["max_output_tokens"] == 8192
    assert router._models["pro"].max_output_tokens == 8192
    cfg_kept = load_nika_config(home / "config.toml")
    assert cfg_kept.models["pro"].max_output_tokens == 8192
    req = CandidateRequest(
        session_id="s", turn=1, step=1, messages=(), tools=()
    )
    params = router._output_budget_params(
        router._models["pro"], router._backends["pro"], req
    )
    assert 8192 in params.values()
    upd = await _put_pro(client, {"max_output_tokens": 16384})
    assert upd.status_code == 200
    assert router._models["pro"].max_output_tokens == 16384
    cleared = await _put_pro(client, {"max_output_tokens": None})
    assert cleared.status_code == 200
    assert router._models["pro"].max_output_tokens is None
    cfg = load_nika_config(home / "config.toml")
    assert cfg.models["pro"].max_output_tokens is None
