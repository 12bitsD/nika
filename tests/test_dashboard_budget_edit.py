"""Dashboard daily-budget editing: persistence, hot reload, and API guards."""

from __future__ import annotations

import json
import os
import stat
import tomllib
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from nika.config import load_nika_config, write_daily_warn_usd
from nika.im.feishu import FeishuAdapter
from nika.model_catalog import ModelCatalogStore
from nika.models.models import RoutingModelProvider
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app

CONFIG_TEMPLATE = """# nika config — header comment must survive edits
[runtime]
home_dir = "{home}"
memory_dir = "{home}/memory"

[budget]
# keep this comment next to the budget line
daily_warn_usd = 1.5
note = "keep me"

[auth]
session_ttl_hours = 12
"""


class _NoopSched:
    async def emit_control(self, *a: Any, **kw: Any) -> None:
        return None


def _make_config(tmp_path: Path) -> Path:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        CONFIG_TEMPLATE.format(home=tmp_path), encoding="utf-8"
    )
    return cfg_path


def _make_router(tmp_path: Path, cfg_path: Path) -> RoutingModelProvider:
    cfg = load_nika_config(cfg_path)
    store = ModelCatalogStore(tmp_path / "model_catalog.toml")
    return RoutingModelProvider.from_config(cfg, {}, catalog_store=store)


def _make_app(
    ledger: NikaLedger,
    *,
    tmp_path: Path,
    router: Any = None,
    config_path: Path | None = None,
) -> Any:
    return create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=cast(Any, _NoopSched()),
                allowlist=frozenset({"ou_owner"}),
            ),
            auth=SingleUserAuth.from_plaintext("pw"),
            ledger=ledger,
            scheduler=None,
            memory_dir=tmp_path / "memory",
            model_router=router,
            config_path=config_path,
        )
    )


async def _login(client: httpx.AsyncClient) -> None:
    res = await client.post("/auth/login", json={"password": "pw"})
    client.cookies.set("nika_session", res.cookies["nika_session"])


async def test_put_budget_persists_and_hot_applies(tmp_path: Path) -> None:
    cfg_path = _make_config(tmp_path)
    os.chmod(cfg_path, 0o640)
    router = _make_router(tmp_path, cfg_path)
    clone = router.for_specialist("coder", "fast")
    ledger = NikaLedger(tmp_path / "dash.db")
    try:
        app = _make_app(ledger, tmp_path=tmp_path, router=router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _login(client)
            res = await client.put(
                "/api/dashboard/budget", json={"daily_warn_usd": 6.43}
            )
            assert res.status_code == 200
            assert res.json() == {"ok": True, "daily_warn_usd": 6.43}

            # Hot: graph state shared by every specialist clone.
            assert router._daily_warn_usd == 6.43
            assert clone._daily_warn_usd == 6.43
            assert router.with_parameters({})._daily_warn_usd == 6.43

            # Persisted, with comments, sibling keys, and mode intact.
            text = cfg_path.read_text(encoding="utf-8")
            assert "# nika config — header comment must survive edits" in text
            assert "# keep this comment next to the budget line" in text
            assert 'note = "keep me"' in text
            assert "session_ttl_hours = 12" in text
            assert tomllib.loads(text)["budget"]["daily_warn_usd"] == 6.43
            assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o640

            # Summary picks up the new line immediately.
            summary = (await client.get("/api/dashboard/summary")).json()
            assert summary["budget"]["daily_warn_usd"] == 6.43

            # Zero disables the alert line end to end.
            res = await client.put(
                "/api/dashboard/budget", json={"daily_warn_usd": 0}
            )
            assert res.status_code == 200
            assert res.json() == {"ok": True, "daily_warn_usd": 0.0}
            assert router._daily_warn_usd == 0.0
            assert clone._daily_warn_usd == 0.0
            assert (
                tomllib.loads(cfg_path.read_text(encoding="utf-8"))["budget"][
                    "daily_warn_usd"
                ]
                == 0.0
            )
            assert "# keep this comment next to the budget line" in (
                cfg_path.read_text(encoding="utf-8")
            )
            summary = (await client.get("/api/dashboard/summary")).json()
            assert summary["budget"]["daily_warn_usd"] == 0.0
            assert summary["budget"]["exceeded"] is False
    finally:
        await ledger.close()


@pytest.mark.parametrize(
    "payload",
    [
        {"daily_warn_usd": -1},
        {"daily_warn_usd": "5"},
        {"daily_warn_usd": True},
        {"daily_warn_usd": None},
        {"daily_warn_usd": 100001},
        {},
    ],
)
async def test_put_budget_rejects_invalid_values(
    tmp_path: Path, payload: dict[str, Any]
) -> None:
    cfg_path = _make_config(tmp_path)
    before = cfg_path.read_text(encoding="utf-8")
    router = _make_router(tmp_path, cfg_path)
    ledger = NikaLedger(tmp_path / "dash.db")
    try:
        app = _make_app(ledger, tmp_path=tmp_path, router=router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _login(client)
            res = await client.put("/api/dashboard/budget", json=payload)
            assert res.status_code == 400
            body = res.json()
            assert body["ok"] is False
            assert body["error"]
            assert cfg_path.read_text(encoding="utf-8") == before
            assert router._daily_warn_usd == 1.5
    finally:
        await ledger.close()


async def test_put_budget_rejects_nan_and_malformed_json(
    tmp_path: Path,
) -> None:
    cfg_path = _make_config(tmp_path)
    before = cfg_path.read_text(encoding="utf-8")
    router = _make_router(tmp_path, cfg_path)
    ledger = NikaLedger(tmp_path / "dash.db")
    try:
        app = _make_app(ledger, tmp_path=tmp_path, router=router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _login(client)
            for raw in (
                b'{"daily_warn_usd": NaN}',
                b'{"daily_warn_usd": Infinity}',
                b"not json",
                b"[1, 2]",
            ):
                res = await client.put(
                    "/api/dashboard/budget",
                    content=raw,
                    headers={"Content-Type": "application/json"},
                )
                assert res.status_code == 400, raw
                assert res.json()["ok"] is False
            assert cfg_path.read_text(encoding="utf-8") == before
            assert router._daily_warn_usd == 1.5
    finally:
        await ledger.close()


async def test_put_budget_requires_auth(tmp_path: Path) -> None:
    cfg_path = _make_config(tmp_path)
    router = _make_router(tmp_path, cfg_path)
    ledger = NikaLedger(tmp_path / "dash.db")
    try:
        app = _make_app(ledger, tmp_path=tmp_path, router=router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            res = await client.put(
                "/api/dashboard/budget", json={"daily_warn_usd": 2.0}
            )
            assert res.status_code in (401, 403)
            assert router._daily_warn_usd == 1.5
    finally:
        await ledger.close()


async def test_put_budget_without_config_path_is_503(tmp_path: Path) -> None:
    ledger = NikaLedger(tmp_path / "dash.db")
    try:
        app = _make_app(ledger, tmp_path=tmp_path, router=None)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _login(client)
            res = await client.put(
                "/api/dashboard/budget", json={"daily_warn_usd": 2.0}
            )
            assert res.status_code == 503
            assert res.json() == {
                "ok": False,
                "error": "budget_config_unavailable",
            }
    finally:
        await ledger.close()


async def test_put_budget_writes_daemon_config_not_home_dir(
    tmp_path: Path,
) -> None:
    """`serve --config /elsewhere.toml` writes that file, not home_dir."""
    cfg_dir = tmp_path / "cfgdir"
    cfg_dir.mkdir()
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    cfg_path = cfg_dir / "custom.toml"
    cfg_path.write_text(
        "[runtime]\n"
        f'home_dir = "{home_dir}"\n'
        "\n"
        "[budget]\n"
        "daily_warn_usd = 1.0  # daemon config\n",
        encoding="utf-8",
    )
    router = _make_router(tmp_path, cfg_path)
    assert router.home_dir == home_dir
    ledger = NikaLedger(tmp_path / "dash.db")
    try:
        app = _make_app(
            ledger, tmp_path=tmp_path, router=router, config_path=cfg_path
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _login(client)
            res = await client.put(
                "/api/dashboard/budget", json={"daily_warn_usd": 7.5}
            )
            assert res.status_code == 200
            assert res.json() == {"ok": True, "daily_warn_usd": 7.5}
            text = cfg_path.read_text(encoding="utf-8")
            assert "# daemon config" in text
            assert tomllib.loads(text)["budget"]["daily_warn_usd"] == 7.5
            assert not (home_dir / "config.toml").exists()
            assert router._daily_warn_usd == 7.5
    finally:
        await ledger.close()


def test_write_daily_warn_usd_appends_budget_table(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f'# head\n[runtime]\nhome_dir = "{tmp_path}"\n'.replace("\\", "/"),
        encoding="utf-8",
    )
    write_daily_warn_usd(cfg_path, 12.5)
    text = cfg_path.read_text(encoding="utf-8")
    assert "# head" in text
    parsed = tomllib.loads(text)
    assert parsed["budget"]["daily_warn_usd"] == 12.5
    assert parsed["runtime"]["home_dir"] == str(tmp_path)
    # Second write rewrites the same table instead of adding another one.
    write_daily_warn_usd(cfg_path, 0.0)
    again = cfg_path.read_text(encoding="utf-8")
    assert again.count("[budget]") == 1
    assert tomllib.loads(again)["budget"]["daily_warn_usd"] == 0.0


def test_write_daily_warn_usd_keeps_file_on_invalid_toml(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("[budget\n", encoding="utf-8")
    with pytest.raises(ValueError):
        write_daily_warn_usd(cfg_path, 3.0)
    assert cfg_path.read_text(encoding="utf-8") == "[budget\n"
    with pytest.raises(ValueError):
        write_daily_warn_usd(cfg_path, float("nan"))


def test_write_daily_warn_usd_keeps_header_and_inline_comments(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '[runtime]\nhome_dir = "/tmp/x"\n\n'
        "[budget]  # budget table comment\n"
        "# key comment\n"
        "daily_warn_usd = 10.0  # 超阈仅告警，不硬熔断进行中的任务\n",
        encoding="utf-8",
    )
    write_daily_warn_usd(cfg_path, 6.43)
    text = cfg_path.read_text(encoding="utf-8")
    assert "[budget]  # budget table comment" in text
    assert "# key comment" in text
    assert "daily_warn_usd = 6.43  # 超阈仅告警，不硬熔断进行中的任务" in text
    assert text.count("[budget]") == 1
    assert tomllib.loads(text)["budget"]["daily_warn_usd"] == 6.43


def test_write_daily_warn_usd_accepts_header_with_trailing_space(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '[runtime]\nhome_dir = "/tmp/x"\n'
        "[budget] \n"
        "daily_warn_usd = 2\n",
        encoding="utf-8",
    )
    write_daily_warn_usd(cfg_path, 8.0)
    text = cfg_path.read_text(encoding="utf-8")
    assert text.count("[budget]") == 1
    assert tomllib.loads(text)["budget"]["daily_warn_usd"] == 8.0


def test_write_daily_warn_usd_preserves_crlf(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_bytes(
        b'[runtime]\r\nhome_dir = "/tmp/x"\r\n\r\n'
        b"[budget]\r\ndaily_warn_usd = 1.5  # keep\r\n"
    )
    write_daily_warn_usd(cfg_path, 4.25)
    raw = cfg_path.read_bytes().decode("utf-8")
    assert "\r\n" in raw
    assert "\n" not in raw.replace("\r\n", "")
    assert "daily_warn_usd = 4.25  # keep" in raw
    assert tomllib.loads(raw)["budget"]["daily_warn_usd"] == 4.25


def test_write_daily_warn_usd_handles_budget_table_at_eof(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '[runtime]\nhome_dir = "/tmp/x"\n[budget]', encoding="utf-8"
    )
    write_daily_warn_usd(cfg_path, 3.0)
    text = cfg_path.read_text(encoding="utf-8")
    assert text.count("[budget]") == 1
    assert tomllib.loads(text)["budget"]["daily_warn_usd"] == 3.0

    key_only = tmp_path / "key.toml"
    key_only.write_text(
        '[runtime]\nhome_dir = "/tmp/x"\n[budget]\ndaily_warn_usd = 2',
        encoding="utf-8",
    )
    write_daily_warn_usd(key_only, 0.0)
    assert tomllib.loads(key_only.read_text(encoding="utf-8"))["budget"][
        "daily_warn_usd"
    ] == 0.0


def test_write_daily_warn_usd_rejects_inline_budget_definition(
    tmp_path: Path,
) -> None:
    inline = tmp_path / "inline.toml"
    src = "budget = { daily_warn_usd = 1.0 }\n"
    inline.write_text(src, encoding="utf-8")
    with pytest.raises(ValueError, match=r"\[budget\] table header"):
        write_daily_warn_usd(inline, 5.0)
    assert inline.read_text(encoding="utf-8") == src

    dotted = tmp_path / "dotted.toml"
    src2 = "budget.daily_warn_usd = 1.0\n"
    dotted.write_text(src2, encoding="utf-8")
    with pytest.raises(ValueError, match=r"\[budget\] table header"):
        write_daily_warn_usd(dotted, 5.0)
    assert dotted.read_text(encoding="utf-8") == src2


def test_dashboard_budget_ui_edit_flow() -> None:
    """Renders the edit entry point and PUTs the new limit on save."""
    from tests.support import STATIC_URI, run_web_module

    body = (
        f"import {{ DashboardController }} from '{STATIC_URI}dashboard.js';\n"
        "const calls = [];\n"
        "const notes = [];\n"
        "const summary = {\n"
        "  today: { input_tokens: 10000, output_tokens: 2000,\n"
        "    cached_tokens: 8000, est_cost_usd: 6.43, total_calls: 12,\n"
        "    error_calls: 0, cache_hit_rate: 0.8 },\n"
        "  budget: { daily_warn_usd: 10.0, ratio: 0.643, exceeded: false },\n"
        "  action_queue: { need_decision: [], recent_failures: [], active: [],\n"
        "    abnormal_watches: [] },\n"
        "};\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  onNavigateThread: () => {},\n"
        "  notify: (msg) => notes.push(msg),\n"
        "  api: async (url, opt = {}) => {\n"
        "    calls.push({ url, method: opt.method || 'GET', body: opt.body,\n"
        "      headers: opt.headers || {} });\n"
        "    if (url.startsWith('/api/dashboard/summary')) {\n"
        "      return { ok: true, status: 200, headers: { get: () => 'v1' },\n"
        "        json: async () => summary };\n"
        "    }\n"
        "    if (url === '/api/dashboard/budget') {\n"
        "      return { ok: true, status: 200, headers: { get: () => '' },\n"
        "        json: async () => ({ ok: true, daily_warn_usd: 6.43 }) };\n"
        "    }\n"
        "    if (url === '/api/watches') {\n"
        "      return { ok: true, json: async () => ({ watches: [] }) };\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/dreaming')) {\n"
        "      return { ok: true, json: async () => ({ status: {}, runs: [] }) };\n"
        "    }\n"
        "    return { ok: true, json: async () => ({\n"
        "      overview: {}, usage_daily: [], specialists: [] }) };\n"
        "  },\n"
        "});\n"
        "dash.opened = true;\n"
        "await dash.refresh();\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "const editBtn = body.querySelectorAll('.dash-budget-edit')[0];\n"
        "const editLabel = editBtn.textContent;\n"
        "editBtn.onclick();\n"
        "const input = fakeDoc.getElementById('dashboardBody')\n"
        "  .querySelectorAll('.dash-budget-input')[0];\n"
        "const prefilled = input.value;\n"
        "const ariaLabel = input.getAttribute('aria-label');\n"
        "const maxAttr = input.getAttribute('max');\n"
        "input.value = '6.43';\n"
        "const beforeSummary = calls.filter((c) =>\n"
        "  c.url.startsWith('/api/dashboard/summary')).length;\n"
        "const beforeCallCount = calls.length;\n"
        "const saveBtn = fakeDoc.getElementById('dashboardBody')\n"
        "  .querySelectorAll('.dash-budget-btn')\n"
        "  .find((b) => b.textContent === '保存');\n"
        "await saveBtn.onclick();\n"
        "const putCall = calls.find((c) => c.url === '/api/dashboard/budget');\n"
        "const afterCalls = calls.slice(beforeCallCount);\n"
        "const refetch = afterCalls.find((c) =>\n"
        "  c.url.startsWith('/api/dashboard/summary')) || null;\n"
        "clearInterval(dash.timer);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  editLabel, prefilled, ariaLabel, maxAttr,\n"
        "  putMethod: putCall?.method,\n"
        "  putBody: putCall?.body,\n"
        "  contentType: putCall?.headers?.['Content-Type'],\n"
        "  summaryAfterPut: calls.filter((c) =>\n"
        "    c.url.startsWith('/api/dashboard/summary')).length\n"
        "    > beforeSummary,\n"
        "  refetchHadEtag: Boolean(refetch?.headers?.['If-None-Match']),\n"
        "  notes,\n"
        "}));\n"
    )
    out = run_web_module(body)
    assert out["editLabel"] == "调整"
    assert float(out["prefilled"]) == 10.0
    assert out["ariaLabel"] == "每日预算上限（美元）"
    assert out["maxAttr"] == "100000"
    assert out["putMethod"] == "PUT"
    assert json.loads(out["putBody"]) == {"daily_warn_usd": 6.43}
    assert out["contentType"] == "application/json"
    assert out["summaryAfterPut"] is True
    assert out["refetchHadEtag"] is False
    assert out["notes"] == []


def test_dashboard_budget_ui_offers_setup_when_disabled() -> None:
    from tests.support import STATIC_URI, run_web_module

    body = (
        f"import {{ DashboardController }} from '{STATIC_URI}dashboard.js';\n"
        "const summary = {\n"
        "  today: { input_tokens: 0, output_tokens: 0, est_cost_usd: 0,\n"
        "    total_calls: 0, error_calls: 0 },\n"
        "  budget: { daily_warn_usd: 0.0, ratio: 0.0, exceeded: false },\n"
        "  action_queue: { need_decision: [], recent_failures: [], active: [],\n"
        "    abnormal_watches: [] },\n"
        "};\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  onNavigateThread: () => {},\n"
        "  api: async (url) => {\n"
        "    if (url.startsWith('/api/dashboard/summary')) {\n"
        "      return { ok: true, status: 200, headers: { get: () => 'v1' },\n"
        "        json: async () => summary };\n"
        "    }\n"
        "    if (url === '/api/watches') {\n"
        "      return { ok: true, json: async () => ({ watches: [] }) };\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/dreaming')) {\n"
        "      return { ok: true, json: async () => ({ status: {}, runs: [] }) };\n"
        "    }\n"
        "    return { ok: true, json: async () => ({\n"
        "      overview: {}, usage_daily: [], specialists: [] }) };\n"
        "  },\n"
        "});\n"
        "dash.opened = true;\n"
        "await dash.refresh();\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "const editBtn = body.querySelectorAll('.dash-budget-edit')[0];\n"
        "const label = editBtn.textContent;\n"
        "const text = body.textContent;\n"
        "editBtn.onclick();\n"
        "const hasInput = Boolean(fakeDoc.getElementById('dashboardBody')\n"
        "  .querySelectorAll('.dash-budget-input').length);\n"
        "clearInterval(dash.timer);\n"
        "process.stdout.write(JSON.stringify({ label, text, hasInput }));\n"
    )
    out = run_web_module(body)
    assert out["label"] == "设置每日预算"
    assert out["hasInput"] is True
    assert "在配置中" not in out["text"]


SUMMARY_JS = (
    "const summary = {\n"
    "  today: { input_tokens: 1, output_tokens: 1, est_cost_usd: 1.0,\n"
    "    total_calls: 1, error_calls: 0 },\n"
    "  budget: { daily_warn_usd: 10.0, ratio: 0.1, exceeded: false },\n"
    "  action_queue: { need_decision: [], recent_failures: [], active: [],\n"
    "    abnormal_watches: [] },\n"
    "};\n"
)


def test_dashboard_budget_ui_keeps_edit_state_across_refresh() -> None:
    """Auto refresh re-renders the card but must keep the in-progress input."""
    from tests.support import STATIC_URI, run_web_module

    body = (
        f"import {{ DashboardController }} from '{STATIC_URI}dashboard.js';\n"
        + SUMMARY_JS
        + "let summaryCalls = 0;\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  onNavigateThread: () => {},\n"
        "  api: async (url) => {\n"
        "    if (url.startsWith('/api/dashboard/summary')) {\n"
        "      summaryCalls++;\n"
        "      const payload = { ...summary, today: { ...summary.today,\n"
        "        est_cost_usd: 1.0 + summaryCalls } };\n"
        "      return { ok: true, status: 200,\n"
        "        headers: { get: () => `v${summaryCalls}` },\n"
        "        json: async () => payload };\n"
        "    }\n"
        "    if (url === '/api/watches') {\n"
        "      return { ok: true, json: async () => ({ watches: [] }) };\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/dreaming')) {\n"
        "      return { ok: true, json: async () => ({ status: {}, runs: [] }) };\n"
        "    }\n"
        "    return { ok: true, json: async () => ({\n"
        "      overview: {}, usage_daily: [], specialists: [] }) };\n"
        "  },\n"
        "});\n"
        "dash.opened = true;\n"
        "await dash.refresh();\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "body.querySelectorAll('.dash-budget-edit')[0].onclick();\n"
        "const input = body.querySelectorAll('.dash-budget-input')[0];\n"
        "const focusedOnOpen = fakeDoc.activeElement === input;\n"
        "input.value = '7.5';\n"
        "input.oninput();\n"
        "await dash.refresh(true);\n"
        "const after = fakeDoc.getElementById('dashboardBody')\n"
        "  .querySelectorAll('.dash-budget-input');\n"
        "const buttons = fakeDoc.getElementById('dashboardBody')\n"
        "  .querySelectorAll('.dash-budget-edit').length;\n"
        "clearInterval(dash.timer);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  focusedOnOpen,\n"
        "  hasInputAfter: after.length > 0,\n"
        "  valueAfter: after[0]?.value ?? null,\n"
        "  focusedAfter: fakeDoc.activeElement === after[0],\n"
        "  editButtons: buttons,\n"
        "}));\n"
    )
    out = run_web_module(body)
    assert out["focusedOnOpen"] is True
    assert out["hasInputAfter"] is True
    assert out["valueAfter"] == "7.5"
    assert out["focusedAfter"] is True
    assert out["editButtons"] == 0


def test_dashboard_budget_ui_repeated_enter_sends_single_put() -> None:
    from tests.support import STATIC_URI, run_web_module

    body = (
        f"import {{ DashboardController }} from '{STATIC_URI}dashboard.js';\n"
        + SUMMARY_JS
        + "let puts = 0;\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  onNavigateThread: () => {},\n"
        "  api: async (url) => {\n"
        "    if (url.startsWith('/api/dashboard/summary')) {\n"
        "      return { ok: true, status: 200, headers: { get: () => 'v1' },\n"
        "        json: async () => summary };\n"
        "    }\n"
        "    if (url === '/api/dashboard/budget') {\n"
        "      puts++;\n"
        "      await new Promise((r) => setTimeout(r, 10));\n"
        "      return { ok: true, status: 200, headers: { get: () => '' },\n"
        "        json: async () => ({ ok: true, daily_warn_usd: 6.43 }) };\n"
        "    }\n"
        "    if (url === '/api/watches') {\n"
        "      return { ok: true, json: async () => ({ watches: [] }) };\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/dreaming')) {\n"
        "      return { ok: true, json: async () => ({ status: {}, runs: [] }) };\n"
        "    }\n"
        "    return { ok: true, json: async () => ({\n"
        "      overview: {}, usage_daily: [], specialists: [] }) };\n"
        "  },\n"
        "});\n"
        "dash.opened = true;\n"
        "await dash.refresh();\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "body.querySelectorAll('.dash-budget-edit')[0].onclick();\n"
        "const input = fakeDoc.getElementById('dashboardBody')\n"
        "  .querySelectorAll('.dash-budget-input')[0];\n"
        "input.value = '6.43';\n"
        "const onKey = input.listeners.keydown;\n"
        "onKey({ key: 'Enter', preventDefault() {} });\n"
        "const disabledDuringSave = input.disabled;\n"
        "onKey({ key: 'Enter', preventDefault() {} });\n"
        "await new Promise((r) => setTimeout(r, 40));\n"
        "clearInterval(dash.timer);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  puts, disabledDuringSave,\n"
        "  closedAfterSave: fakeDoc.getElementById('dashboardBody')\n"
        "    .querySelectorAll('.dash-budget-input').length === 0,\n"
        "}));\n"
    )
    out = run_web_module(body)
    assert out["puts"] == 1
    assert out["disabledDuringSave"] is True
    assert out["closedAfterSave"] is True


def test_dashboard_budget_ui_maps_server_error_copy() -> None:
    from tests.support import STATIC_URI, run_web_module

    body = (
        f"import {{ DashboardController }} from '{STATIC_URI}dashboard.js';\n"
        + SUMMARY_JS
        + "const notes = [];\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  onNavigateThread: () => {},\n"
        "  notify: (msg) => notes.push(msg),\n"
        "  api: async (url) => {\n"
        "    if (url.startsWith('/api/dashboard/summary')) {\n"
        "      return { ok: true, status: 200, headers: { get: () => 'v1' },\n"
        "        json: async () => summary };\n"
        "    }\n"
        "    if (url === '/api/dashboard/budget') {\n"
        "      return { ok: false, status: 400, headers: { get: () => '' },\n"
        "        json: async () => ({ ok: false, error: 'RAW_SERVER_DETAIL' }) };\n"
        "    }\n"
        "    if (url === '/api/watches') {\n"
        "      return { ok: true, json: async () => ({ watches: [] }) };\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/dreaming')) {\n"
        "      return { ok: true, json: async () => ({ status: {}, runs: [] }) };\n"
        "    }\n"
        "    return { ok: true, json: async () => ({\n"
        "      overview: {}, usage_daily: [], specialists: [] }) };\n"
        "  },\n"
        "});\n"
        "dash.opened = true;\n"
        "await dash.refresh();\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "body.querySelectorAll('.dash-budget-edit')[0].onclick();\n"
        "const input = fakeDoc.getElementById('dashboardBody')\n"
        "  .querySelectorAll('.dash-budget-input')[0];\n"
        "input.value = '6.43';\n"
        "const saveBtn = fakeDoc.getElementById('dashboardBody')\n"
        "  .querySelectorAll('.dash-budget-btn')\n"
        "  .find((b) => b.textContent === '保存');\n"
        "await saveBtn.onclick();\n"
        "clearInterval(dash.timer);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  notes,\n"
        "  editorKept: fakeDoc.getElementById('dashboardBody')\n"
        "    .querySelectorAll('.dash-budget-input').length === 1,\n"
        "  saveEnabled: saveBtn.disabled === false,\n"
        "}));\n"
    )
    out = run_web_module(body)
    assert out["editorKept"] is True
    assert out["saveEnabled"] is True
    assert len(out["notes"]) == 1
    assert "预算金额不合法" in out["notes"][0]
    assert "RAW_SERVER_DETAIL" not in out["notes"][0]
