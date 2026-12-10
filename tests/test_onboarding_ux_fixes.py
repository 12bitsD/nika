"""Regression tests for onboarding and CLI UX gaps."""

from __future__ import annotations

import asyncio
import io
import json
import os
import signal
import sys
import tomllib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from nextloop import SQLiteEventStore

import nika.cli as nika_cli
from nika.attachments import AttachmentStore
from nika.auth import write_auth_hash
from nika.config import (
    FeishuConfig,
    ModelEntry,
    NikaConfig,
    ProviderEntry,
    RuntimePathsConfig,
    SpecialistRouteConfig,
    WikiRepoConfig,
    WorkspaceConfig,
    load_nika_config,
)
from nika.contracts import SessionIdentity, SpecialistId, TaskKind
from nika.daemon.assembly import (
    _assemble_serve_tool_runtime,
    _build_routing_provider_graph,
    _select_feishu_transport,
    _serve_available_tool_names,
)
from nika.daemon.lifecycle import ServeSpec
from nika.db import NikaLedger
from nika.extensions import FilesystemExtensionEngine
from nika.feishu import LarkApiFeishuTransport
from nika.http_app import NikaHttpServer
from nika.im_runtime import FeishuBridgeSupervisor
from nika.tools import NikaToolRuntime
from nika.wiki_registry import WikiRegistry

REPO_ROOT = Path(__file__).resolve().parents[1]


def _cfg(tmp_path: Path, **overrides: Any) -> NikaConfig:
    base = NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=tmp_path / "home",
            db_path=tmp_path / "home" / "nika.db",
            memory_dir=tmp_path / "home" / "memory",
            extensions_dir=tmp_path / "home" / "extensions",
            attachments_dir=tmp_path / "home" / "attachments",
            logs_dir=tmp_path / "home" / "logs",
        ),
        workspace=WorkspaceConfig(
            roots=(tmp_path / "project",),
            scratch_root=tmp_path / "scratch",
        ),
    )
    return replace(base, **overrides)


def _bind(runtime: NikaToolRuntime, specialist: SpecialistId) -> str:
    sid = f"sid-{specialist}"
    runtime.bind_session(
        SessionIdentity(
            session_id=sid,
            task_id=f"task-{specialist}",
            specialist=specialist,
            kind=TaskKind.INGRESS,
            depth=0,
        )
    )
    return sid


async def test_read_tool_available_without_wikis_and_scoped_to_workspace(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "hello.py").write_text("print('hi')\n", encoding="utf-8")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "note.txt").write_text("scratch line\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")

    cfg = _cfg(tmp_path)
    ledger = NikaLedger(tmp_path / "test.db")
    store = SQLiteEventStore(str(tmp_path / "test.db"))
    async with httpx.AsyncClient() as client:
        try:
            runtime = _assemble_serve_tool_runtime(
                cfg=cfg,
                store=store,
                ledger=ledger,
                wiki_registry=None,
                extension_engine=FilesystemExtensionEngine(
                    tmp_path / "ext"
                ),
                env={},
                callback_http=client,
                lark_cli_available=False,
            )
            names = [spec.name for spec in runtime.catalog()]
            assert names.count("read") == 1
            assert "wiki" not in names
            assert "read" in _serve_available_tool_names(runtime)

            main_sid = _bind(runtime, SpecialistId.MAIN)
            res = await runtime.invoke_direct(
                "read", {"path": str(project / "hello.py")}, session_id=main_sid
            )
            assert not res.is_error
            assert "print('hi')" in res.content

            denied = await runtime.invoke_direct(
                "read", {"path": str(outside)}, session_id=main_sid
            )
            assert denied.is_error

            tt_sid = _bind(runtime, SpecialistId.TOP_TALENT)
            tt_ok = await runtime.invoke_direct(
                "read", {"path": str(scratch / "note.txt")}, session_id=tt_sid
            )
            assert not tt_ok.is_error
            tt_denied = await runtime.invoke_direct(
                "read", {"path": str(project / "hello.py")}, session_id=tt_sid
            )
            assert tt_denied.is_error
        finally:
            store.close()
            await ledger.close()


async def test_read_tool_includes_single_wiki_and_dual_wiki_registers_once(
    tmp_path: Path,
) -> None:
    work = tmp_path / "work-wiki"
    work.mkdir()
    (work / "guide.md").write_text("# Guide\n", encoding="utf-8")
    personal = tmp_path / "personal-wiki"
    personal.mkdir()
    cfg = _cfg(
        tmp_path,
        wikis={"work": WikiRepoConfig(name="work", root_path=work)},
    )
    ledger = NikaLedger(tmp_path / "single.db")
    store = SQLiteEventStore(str(tmp_path / "single.db"))
    async with httpx.AsyncClient() as client:
        try:
            runtime = _assemble_serve_tool_runtime(
                cfg=cfg,
                store=store,
                ledger=ledger,
                wiki_registry=WikiRegistry(cfg.wikis),
                extension_engine=FilesystemExtensionEngine(
                    tmp_path / "ext"
                ),
                env={},
                callback_http=client,
                lark_cli_available=False,
            )
            main_sid = _bind(runtime, SpecialistId.MAIN)
            res = await runtime.invoke_direct(
                "read", {"path": "work:guide.md"}, session_id=main_sid
            )
            assert not res.is_error
            assert "# Guide" in res.content

            cfg_both = _cfg(
                tmp_path,
                wikis={
                    "work": WikiRepoConfig(name="work", root_path=work),
                    "personal": WikiRepoConfig(
                        name="personal", root_path=personal
                    ),
                },
            )
            both_runtime = _assemble_serve_tool_runtime(
                cfg=cfg_both,
                store=store,
                ledger=ledger,
                wiki_registry=WikiRegistry(cfg_both.wikis),
                extension_engine=FilesystemExtensionEngine(
                    tmp_path / "ext"
                ),
                env={},
                callback_http=client,
                lark_cli_available=False,
            )
            both_names = [spec.name for spec in both_runtime.catalog()]
            assert both_names.count("read") == 1
            assert both_names.count("wiki") == 1
        finally:
            store.close()
            await ledger.close()


def test_env_feishu_credentials_activate_unless_hard_disabled(
    tmp_path: Path,
) -> None:
    env = {
        "NIKA_FEISHU_APP_ID": "cli_onboarding_test",
        "NIKA_FEISHU_APP_SECRET": "test-app-secret",
        "NIKA_FEISHU_OWNER_OPEN_ID": "ou_owner",
    }
    none_cfg = _cfg(
        tmp_path, feishu=FeishuConfig(credentials_source="none")
    )
    tx, creds = _select_feishu_transport(none_cfg, env)
    assert isinstance(tx, LarkApiFeishuTransport)
    assert creds is not None
    assert creds.app_id == "cli_onboarding_test"

    partial_tx, partial_creds = _select_feishu_transport(
        none_cfg, {"NIKA_FEISHU_APP_ID": "cli_onboarding_test"}
    )
    assert not isinstance(partial_tx, LarkApiFeishuTransport)
    assert partial_creds is None

    disabled_cfg = _cfg(
        tmp_path, feishu=FeishuConfig(credentials_source="disabled")
    )
    off_tx, off_creds = _select_feishu_transport(disabled_cfg, env)
    assert not isinstance(off_tx, LarkApiFeishuTransport)
    assert off_creds is None


class _BridgeStub:
    def __init__(self) -> None:
        self.connected = False
        self.starts = 0
        self.stops = 0

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        del loop
        self.starts += 1
        self.connected = True

    def stop(self) -> None:
        self.stops += 1
        self.connected = False


async def test_im_supervisor_reload_refreshes_env_and_keeps_bridge_on_error(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    config_path = home / "config.toml"
    config_path.write_text(
        '[feishu]\ncredentials_source = "none"\n', encoding="utf-8"
    )
    sched = SimpleNamespace(
        _deps=SimpleNamespace(feishu_transport="old-tx")
    )
    listener = SimpleNamespace(_transport="old-tx")
    old_bridge = _BridgeStub()
    new_bridge = _BridgeStub()
    fail = False

    def _configure_ws(**_kwargs: Any) -> Any:
        if fail:
            raise RuntimeError("ws dial failed")
        return new_bridge

    sup = FeishuBridgeSupervisor(
        home_dir=home,
        env={},
        scheduler=sched,
        listener=listener,
        attachments=AttachmentStore(tmp_path / "attachments"),
        bridge=old_bridge,
        mode="lark_oapi",
        configure_ws=_configure_ws,
    )
    status = await sup.reload(
        {
            "NIKA_FEISHU_APP_ID": "cli_reload_test",
            "NIKA_FEISHU_APP_SECRET": "reload-secret",
        }
    )
    assert status["connected"] is True
    assert isinstance(sup.tx, LarkApiFeishuTransport)
    assert sched._deps.feishu_transport is sup.tx
    assert listener._transport is sup.tx
    assert new_bridge.starts == 1
    assert old_bridge.stops == 1

    fail = True
    previous_tx = sup.tx
    with pytest.raises(RuntimeError, match="ws dial failed"):
        await sup.reload({"NIKA_FEISHU_APP_ID": "changed"})
    assert sup._bridge is new_bridge
    assert sup.tx is previous_tx
    assert new_bridge.stops == 0
    probe_id, has_secret, _ = sup.credential_probe()
    assert probe_id == "cli_reload_test"
    assert has_secret is True


async def test_sighup_reload_reconnects_feishu_and_isolates_im_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    db_path = home / "serve.db"
    config_path = home / "config.toml"
    config_path.write_text(
        f"""[runtime]
home_dir = "{home}"
db_path = "{db_path}"
[providers.primary]
protocol = "openai"
base_url = "http://127.0.0.1:9/v1"
api_key_env = "ONBOARD_SERVE_KEY"
[models.fast]
provider = "primary"
model_id = "test-model"
[specialists.main]
model = "fast"
[feishu]
credentials_source = "none"
""",
        encoding="utf-8",
    )
    (home / "secrets.env").write_text(
        "ONBOARD_SERVE_KEY=test-key\n", encoding="utf-8"
    )
    write_auth_hash(home / "auth.json", "serve-pass-123")
    monkeypatch.setattr(nika_cli, "_lark_cli_available", lambda: False)
    monkeypatch.setattr(nika_cli, "_memory_git_head", lambda _p: "")
    bridges: list[_BridgeStub] = []

    def _make_bridge(**kwargs: Any) -> Any:
        if kwargs.get("credentials") is None:
            return None
        bridge = _BridgeStub()
        bridges.append(bridge)
        return bridge

    monkeypatch.setattr(nika_cli, "_configured_ws_bridge", _make_bridge)
    stop_event = asyncio.Event()

    async def _wait_stop() -> None:
        await stop_event.wait()

    monkeypatch.setattr(nika_cli, "_wait_stop_signal", _wait_stop)
    ports: list[int] = []
    real_start = NikaHttpServer.start

    async def _record_port(
        self: NikaHttpServer,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> int:
        bound = await real_start(self, host, port)
        ports.append(bound)
        return bound

    monkeypatch.setattr(NikaHttpServer, "start", _record_port)
    spec = ServeSpec(
        repo=REPO_ROOT,
        db_path=db_path,
        cfg_path=home / "legacy.json",
        home_dir=home,
        extensions_dir=home / "extensions",
        host="127.0.0.1",
        port=0,
        config_path=config_path,
    )
    task = asyncio.create_task(nika_cli._serve_async(spec, {}))
    try:
        for _ in range(200):
            if ports:
                break
            await asyncio.sleep(0.02)
        assert ports
        (home / "secrets.env").write_text(
            "ONBOARD_SERVE_KEY=test-key\n"
            "NIKA_FEISHU_APP_ID=cli_sighup_test\n"
            "NIKA_FEISHU_APP_SECRET=sighup-secret\n",
            encoding="utf-8",
        )
        os.kill(os.getpid(), signal.SIGHUP)
        for _ in range(200):
            if bridges and bridges[0].starts == 1:
                break
            await asyncio.sleep(0.02)
        assert len(bridges) == 1
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{ports[0]}", timeout=5.0
        ) as http:
            login = await http.post(
                "/auth/login", json={"password": "serve-pass-123"}
            )
            assert login.status_code == 200
            st = (await http.get("/api/status")).json()
            assert st["config_reloads"] == 1
            assert st["feishu_ws"] is True

        (home / "secrets.env").write_text(
            "ONBOARD_SERVE_KEY=test-key\n", encoding="utf-8"
        )
        config_path.write_text(
            config_path.read_text(encoding="utf-8").replace(
                'credentials_source = "none"',
                'credentials_source = "lark_cli"\n'
                'lark_cli_config = "/nonexistent/lark.json"',
            ),
            encoding="utf-8",
        )
        os.kill(os.getpid(), signal.SIGHUP)
        for _ in range(200):
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{ports[0]}", timeout=5.0
            ) as http:
                login = await http.post(
                    "/auth/login", json={"password": "serve-pass-123"}
                )
                assert login.status_code == 200
                st2 = (await http.get("/api/status")).json()
                if st2.get("config_reloads", 0) >= 2:
                    break
            await asyncio.sleep(0.02)
        assert st2["config_reloads"] == 2
        assert st2["feishu_ws"] is True
        assert len(bridges) == 1
        assert bridges[0].stops == 0
    finally:
        stop_event.set()
        assert await asyncio.wait_for(task, timeout=10.0) == 0


def test_unusable_backend_error_names_missing_key_and_model(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "err.db")
    providers = {
        "primary": ProviderEntry(
            name="primary",
            protocol="openai",
            base_url="https://api.openai.com/v1",
            api_key_env="ONBOARD_MISSING_KEY",
        )
    }
    models = {
        "fast": ModelEntry(
            alias="fast", provider="primary", model_id="gpt-test"
        )
    }
    cfg = _cfg(
        tmp_path,
        providers=providers,
        models=models,
        specialists={"main": SpecialistRouteConfig(name="main", model="fast")},
    )
    with pytest.raises(ValueError) as missing_key:
        _build_routing_provider_graph(cfg, {}, ledger)
    msg = str(missing_key.value)
    assert "No usable model backend for specialist 'main'" in msg
    assert "provider 'primary'" in msg
    assert "ONBOARD_MISSING_KEY" in msg
    assert "secrets.env" in msg

    bad_alias = _cfg(
        tmp_path,
        providers=providers,
        models={},
        specialists={
            "main": SpecialistRouteConfig(name="main", model="missing-alias")
        },
    )
    with pytest.raises(ValueError, match="missing-alias"):
        _build_routing_provider_graph(
            bad_alias, {"ONBOARD_MISSING_KEY": "x"}, ledger
        )


def test_auth_init_non_tty_and_short_password_fail_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "auth-home"
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    rc = nika_cli.run_cli(
        ["auth", "init", "--home", str(home)], env_override={}
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "NIKA_AUTH_PASSWORD" in captured.err
    assert "--password" in captured.err
    assert "Traceback" not in captured.err
    assert not (home / "auth.json").exists()

    rc_short = nika_cli.run_cli(
        ["auth", "init", "--home", str(home), "--password", "123"],
        env_override={},
    )
    captured_short = capsys.readouterr()
    assert rc_short == 1
    assert "at least 6 characters" in captured_short.err
    assert "Traceback" not in captured_short.err
    assert "123" not in captured_short.err

    rc_env = nika_cli.run_cli(
        ["auth", "init", "--home", str(home)],
        env_override={"NIKA_AUTH_PASSWORD": "valid-secret-password"},
    )
    captured_env = capsys.readouterr()
    assert rc_env == 0
    assert "valid-secret-password" not in captured_env.out
    assert "valid-secret-password" not in captured_env.err
    assert (home / "auth.json").is_file()


def test_status_honors_nika_home_and_serve_accepts_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    default_home = tmp_path / "default-home"
    default_home.mkdir()
    (default_home / "default.db").write_bytes(b"")
    alt_home = tmp_path / "alt-home"
    alt_home.mkdir()
    (alt_home / "config.toml").write_text(
        f'[runtime]\ndb_path = "{alt_home / "missing.db"}"\n',
        encoding="utf-8",
    )
    rc = nika_cli.run_cli(
        ["status"], env_override={"NIKA_HOME": str(alt_home)}
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["db_exists"] is False

    custom_cfg = tmp_path / "custom" / "config.toml"
    custom_cfg.parent.mkdir()
    custom_db = custom_cfg.parent / "custom.db"
    custom_cfg.write_text(
        f'[runtime]\ndb_path = "{custom_db}"\n', encoding="utf-8"
    )
    specs: list[ServeSpec] = []

    async def _fake_serve(spec: ServeSpec, _env: Any) -> int:
        specs.append(spec)
        return 0

    monkeypatch.setattr(nika_cli, "_serve_async", _fake_serve)
    rc_serve = nika_cli.run_cli(
        ["serve", "--config", str(custom_cfg)],
        env_override={"NIKA_HOME": str(alt_home)},
    )
    assert rc_serve == 0
    assert len(specs) == 1
    assert specs[0].config_path == custom_cfg
    assert specs[0].db_path == custom_db.resolve()
    assert load_nika_config(specs[0].config_path).runtime.db_path == custom_db


def test_pyproject_exposes_project_urls() -> None:
    data = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    urls = data["project"]["urls"]
    assert urls["Homepage"] == "https://github.com/12bitsD/nika"
    assert urls["Repository"] == "https://github.com/12bitsD/nika"
    assert urls["Issues"] == "https://github.com/12bitsD/nika/issues"
