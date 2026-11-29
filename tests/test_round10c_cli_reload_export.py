from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import signal
import stat
from pathlib import Path
from typing import Any

import pytest

from nika import cli as nika_cli
from nika.config import (
    FeishuConfig,
    NikaConfig,
    RuntimePathsConfig,
    ensure_nika_home,
    load_nika_config,
)
from nika.feishu import RecordedFeishuTransport
from nika.http_app import NikaHttpServer
from nika.models import RoutingModelProvider
from nika.sandbox import SandboxManager
from nika.scheduler import NikaScheduler, SchedulerDeps

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_spike(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(
        name, REPO_ROOT / "scripts" / "spikes" / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def spike_a() -> Any:
    return _load_spike("spike_a_feishu_ws")


@pytest.fixture
def spike_b() -> Any:
    return _load_spike("spike_b_lark_cli_auth")


def _runtime_paths(home: Path) -> RuntimePathsConfig:
    return RuntimePathsConfig(
        home_dir=home,
        db_path=home / "nika.db",
        memory_dir=home / "memory",
        extensions_dir=home / "extensions",
        attachments_dir=home / "attachments",
        logs_dir=home / "logs",
    )


async def _wait_until(predicate: Any) -> None:
    for _ in range(300):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Timed out waiting for serve lifecycle state")


def test_feishu_transport_requires_explicit_recorded_or_disabled_mode(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing-lark.json"
    strict_cfg = NikaConfig(
        runtime=_runtime_paths(tmp_path),
        feishu=FeishuConfig(
            credentials_source="lark_cli", lark_cli_config=missing
        ),
    )
    with pytest.raises(FileNotFoundError, match="credentials are required"):
        nika_cli._select_feishu_transport(strict_cfg)

    recorded_cfg = NikaConfig(
        runtime=_runtime_paths(tmp_path),
        feishu=FeishuConfig(
            credentials_source="recorded", lark_cli_config=missing
        ),
    )
    recorded, credentials = nika_cli._select_feishu_transport(recorded_cfg)
    assert isinstance(recorded, RecordedFeishuTransport)
    assert credentials is None

    disabled_cfg = NikaConfig(
        runtime=_runtime_paths(tmp_path),
        feishu=FeishuConfig(
            credentials_source="none", lark_cli_config=missing
        ),
    )
    disabled, no_credentials = nika_cli._select_feishu_transport(disabled_cfg)
    assert not isinstance(disabled, RecordedFeishuTransport)
    assert no_credentials is None

    with pytest.raises(FileNotFoundError, match="credentials are required"):
        nika_cli._select_feishu_transport(
            disabled_cfg, {"NIKA_OWNER_DM_CHANNEL": "oc_owner"}
        )


async def test_pure_web_feishu_transport_fails_closed_on_send(
    tmp_path: Path,
) -> None:
    transport, credentials = nika_cli._select_feishu_transport(
        NikaConfig(runtime=_runtime_paths(tmp_path))
    )

    assert credentials is None
    with pytest.raises(RuntimeError, match="Feishu is disabled"):
        await transport.send_card("oc_room", "must not be recorded")


def test_config_file_absent_feishu_section_defaults_to_pure_web(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text("", encoding="utf-8")
    assert load_nika_config(config_path).feishu.credentials_source == "none"

    missing = tmp_path / "missing.json"
    config_path.write_text(
        f'[feishu]\nlark_cli_config = "{missing}"\n', encoding="utf-8"
    )
    assert load_nika_config(config_path).feishu.credentials_source == "lark_cli"


def test_redact_secrets_covers_shell_env_yaml_and_uppercase_json() -> None:
    secrets = {
        "FEISHU_APP_SECRET": "fs-secret",
        "NIKA_POCKET_TOKEN": "pocket-secret",
        "callback_token": "callback-secret",
        "OTHER_API_KEY": "api-secret",
        "YAML_PASSWORD": "yaml-secret",
        "SOME_TOKEN": "json-secret",
    }
    raw = "\n".join(
        (
            f"FEISHU_APP_SECRET={secrets['FEISHU_APP_SECRET']}",
            f'export NIKA_POCKET_TOKEN="{secrets["NIKA_POCKET_TOKEN"]}"',
            f"callback_token: {secrets['callback_token']}",
            f"OTHER_API_KEY = '{secrets['OTHER_API_KEY']}'",
            f"YAML_PASSWORD: {secrets['YAML_PASSWORD']}",
            "public_value=visible",
            json.dumps(
                {"SOME_TOKEN": secrets["SOME_TOKEN"], "safe": "visible"}
            ),
        )
    )

    redacted = nika_cli._redact_secrets(raw)

    for secret in secrets.values():
        assert secret not in redacted
    assert "public_value=visible" in redacted
    assert '"safe": "visible"' in redacted
    assert redacted.count("[REDACTED]") >= len(secrets)
    decoded = json.loads(redacted.splitlines()[-1])
    assert decoded == {"SOME_TOKEN": "[REDACTED]", "safe": "visible"}


def test_grouped_export_rejects_specialist_path_traversal(
    tmp_path: Path,
) -> None:
    out_dir = tmp_path / "exports"
    for specialist in ("/tmp/x", "../../x", "../x", "a/b", "", ".", ".."):
        with pytest.raises(ValueError, match="Unsafe specialist name"):
            nika_cli._write_grouped_jsonl(
                out_dir, [{"specialist": specialist, "task_id": "task"}]
            )
        assert list(out_dir.iterdir()) == []

    counts = nika_cli._write_grouped_jsonl(
        out_dir, [{"specialist": "main", "task_id": "task"}]
    )
    assert counts == {"main": 1}
    assert (out_dir / "main.jsonl").is_file()


def test_ensure_nika_home_enforces_private_permissions(tmp_path: Path) -> None:
    home = tmp_path / ".nika"
    (home / "extensions" / "hooks").mkdir(parents=True)
    home.chmod(0o755)
    (home / "extensions").chmod(0o755)
    (home / "extensions" / "hooks").chmod(0o755)

    ensured = ensure_nika_home(home)

    managed = (
        ensured,
        ensured / "attachments",
        ensured / "extensions",
        ensured / "extensions" / "hooks",
        ensured / "extensions" / "tools",
        ensured / "logs",
        ensured / "scratch",
    )
    for path in managed:
        assert stat.S_IMODE(path.stat().st_mode) == 0o700


def test_check_uses_production_runtime_and_reports_missing_backends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "check-home"
    home.mkdir()
    config_path = home / "config.toml"
    config_path.write_text(
        f"""
[runtime]
home_dir = "{home}"
db_path = "{home / "check.db"}"
memory_dir = "{home / "memory"}"
extensions_dir = "{home / "extensions"}"
attachments_dir = "{home / "attachments"}"
[providers.primary]
protocol = "openai"
base_url = "http://127.0.0.1:9/v1"
api_key_env = "ROUND10C_MODEL_KEY"
[models.fast]
provider = "primary"
model_id = "test-model"
[specialists.main]
model = "fast"
tools = ["session_ctl"]
[feishu]
credentials_source = "none"
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(nika_cli, "validate_colima_mount_paths", lambda _p: [])
    argv = [
        "check",
        "--repo-root",
        str(REPO_ROOT),
        "--db",
        str(home / "check.db"),
        "--config",
        str(config_path),
    ]

    assert (
        nika_cli.run_cli(argv, env_override={"ROUND10C_MODEL_KEY": "key"}) == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert "pocket" in payload["disabled_tools"]
    assert "bash" in payload["disabled_tools"]

    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            'tools = ["session_ctl"]', 'tools = ["session_ctl", "pocket"]'
        ),
        encoding="utf-8",
    )
    assert (
        nika_cli.run_cli(argv, env_override={"ROUND10C_MODEL_KEY": "key"}) == 1
    )
    failed = json.loads(capsys.readouterr().out)
    assert failed["status"] == "error"
    assert "NIKA_POCKET_BASE_URL" in failed["assembly_error"]
    assert "pocket" in failed["assembly_error"]


def _write_reload_config(
    path: Path,
    home: Path,
    *,
    alias: str,
    mcp_name: str,
    work: Path,
) -> None:
    personal = home / "personal"
    memory = home / "memory"
    work.mkdir(exist_ok=True)
    personal.mkdir(exist_ok=True)
    memory.mkdir(exist_ok=True)
    path.write_text(
        f"""
[runtime]
home_dir = "{home}"
db_path = "{home / "serve.db"}"
memory_dir = "{memory}"
extensions_dir = "{home / "extensions"}"
attachments_dir = "{home / "attachments"}"
[providers.primary]
protocol = "openai"
base_url = "http://127.0.0.1:9/v1"
api_key_env = "ROUND10C_RELOAD_KEY"
[models.fast]
provider = "primary"
model_id = "m-fast"
[models.reasoning]
provider = "primary"
model_id = "m-reasoning"
[specialists.main]
model = "{alias}"
sandbox_profile = "none"
tools = ["session_ctl"]
mcp = ["{mcp_name}"]
[wiki.work]
root_path = "{work}"
[wiki.personal]
root_path = "{personal}"
[sandbox]
workspace_roots = ["{home}"]
[feishu]
credentials_source = "recorded"
[mcp.{mcp_name}]
command = ["{mcp_name}-command"]
""",
        encoding="utf-8",
    )


async def test_sighup_reloads_full_runtime_and_drains_replaced_resources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "reload-home"
    home.mkdir()
    config_path = home / "config.toml"
    first_work = home / "work-first"
    second_work = home / "work-second"
    _write_reload_config(
        config_path, home, alias="fast", mcp_name="first", work=first_work
    )
    (home / "secrets.env").write_text(
        "ROUND10C_RELOAD_KEY=secret\n", encoding="utf-8"
    )
    monkeypatch.setattr(nika_cli, "_probe_cmd_ok", lambda _argv: True)
    monkeypatch.setattr(nika_cli, "_memory_git_head", lambda _path: "")
    monkeypatch.setattr(nika_cli, "_lark_cli_available", lambda: False)

    stop_event = asyncio.Event()

    async def _wait_for_test_stop() -> None:
        await stop_event.wait()

    monkeypatch.setattr(nika_cli, "_wait_stop_signal", _wait_for_test_stop)
    started_servers: list[NikaHttpServer] = []

    async def _fake_start(
        self: NikaHttpServer, host: str = "127.0.0.1", port: int = 8787
    ) -> int:
        del host
        started_servers.append(self)
        return port

    monkeypatch.setattr(NikaHttpServer, "start", _fake_start)

    schedulers: list[NikaScheduler] = []
    real_scheduler_init = NikaScheduler.__init__

    def _record_scheduler(self: NikaScheduler, deps: SchedulerDeps) -> None:
        real_scheduler_init(self, deps)
        schedulers.append(self)

    monkeypatch.setattr(NikaScheduler, "__init__", _record_scheduler)

    managers: list[SandboxManager] = []
    real_sandbox_init = SandboxManager.__init__

    def _record_sandbox(
        self: SandboxManager, config: Any, backends: Any = None
    ) -> None:
        real_sandbox_init(self, config, backends)
        managers.append(self)

    monkeypatch.setattr(SandboxManager, "__init__", _record_sandbox)
    closed_sandboxes: list[SandboxManager] = []
    real_close_all = SandboxManager.close_all

    async def _record_close_all(self: SandboxManager) -> None:
        closed_sandboxes.append(self)
        await real_close_all(self)

    monkeypatch.setattr(SandboxManager, "close_all", _record_close_all)

    closed_providers: list[RoutingModelProvider] = []
    real_provider_close = RoutingModelProvider.close

    async def _record_provider_close(self: RoutingModelProvider) -> None:
        closed_providers.append(self)
        await real_provider_close(self)

    monkeypatch.setattr(RoutingModelProvider, "close", _record_provider_close)

    reconfigured: list[tuple[Any, Any]] = []
    real_reconfigure = nika_cli._ServeMaintenance.reconfigure

    def _record_reconfigure(self: Any, cfg: Any, dreaming: Any) -> None:
        reconfigured.append((cfg, dreaming))
        real_reconfigure(self, cfg, dreaming)

    monkeypatch.setattr(
        nika_cli._ServeMaintenance, "reconfigure", _record_reconfigure
    )

    spec = nika_cli._ServeSpec(
        repo=REPO_ROOT,
        db_path=home / "serve.db",
        cfg_path=home / "legacy-provider.json",
        home_dir=home,
        extensions_dir=home / "extensions",
        host="127.0.0.1",
        port=0,
    )
    serve_task = asyncio.create_task(nika_cli._serve_async(spec, {}))
    blocker = asyncio.Event()
    blocked_task: asyncio.Task[None] | None = None
    try:
        await _wait_until(
            lambda: bool(schedulers) and bool(started_servers)
        )
        deps = schedulers[0]._deps
        first_provider = deps.provider
        first_runtime = deps.runtime
        first_packs = deps.packs
        assert isinstance(first_provider, RoutingModelProvider)
        assert len(managers) == 1
        first_sandbox = managers[0]

        async def _block() -> None:
            await blocker.wait()

        blocked_task = asyncio.create_task(_block())
        schedulers[0]._bg_tasks.add(blocked_task)
        _write_reload_config(
            config_path,
            home,
            alias="reasoning",
            mcp_name="second",
            work=second_work,
        )
        os.kill(os.getpid(), signal.SIGHUP)

        await _wait_until(
            lambda: deps.provider is not first_provider and bool(reconfigured)
        )
        assert first_provider not in closed_providers
        assert first_sandbox not in closed_sandboxes
        assert deps.runtime is not first_runtime
        assert deps.packs is not first_packs
        next_provider = deps.provider
        assert isinstance(next_provider, RoutingModelProvider)
        assert next_provider._model_alias == "reasoning"
        assert deps.specialist_mcp_configs is not None
        assert deps.specialist_mcp_configs["main"][0].namespace == "second"
        assert {"dispatch_task", "consult_peer", "report_task"} <= {
            tool.name for tool in deps.runtime.catalog()
        }
        assert len(managers) == 2
        engine = reconfigured[-1][1]
        assert engine is not None and engine._wiki is not None
        assert engine._wiki.get("work").root_path == second_work

        blocker.set()
        await blocked_task
        await _wait_until(
            lambda: first_provider in closed_providers
            and first_sandbox in closed_sandboxes
        )
    finally:
        blocker.set()
        if blocked_task is not None:
            await asyncio.gather(blocked_task, return_exceptions=True)
        stop_event.set()
        assert await asyncio.wait_for(serve_task, timeout=10.0) == 0

    assert managers[-1] in closed_sandboxes
    assert deps.provider in closed_providers


def test_spike_a_exit_status_reflects_failed_probe(
    monkeypatch: pytest.MonkeyPatch, spike_a: Any
) -> None:
    monkeypatch.setattr(spike_a, "_load_local_lark_app", lambda: ("app", "secret"))

    def _run(args: list[str], timeout: float = 10.0) -> dict[str, Any]:
        del timeout
        if args[:2] == ["event", "list"]:
            return {
                "returncode": 0,
                "stdout": json.dumps({"events": [{"key": "docs.comment"}]}),
                "stderr": "",
                "elapsed_ms": 1.0,
            }
        return {
            "returncode": 0,
            "stdout": "",
            "stderr": "[event] ready",
            "elapsed_ms": 1.0,
        }

    healthy = {
        "available": True,
        "has_cardkit_v1_api": True,
        "ws_connect_ok": True,
        "thread_to_asyncio_bridge_ok": True,
    }
    monkeypatch.setattr(spike_a, "_run_lark_cli", _run)
    monkeypatch.setattr(spike_a, "_probe_lark_oapi_ws", lambda _a, _s: healthy)
    monkeypatch.setattr(
        spike_a,
        "_probe_card_throttle_degradation",
        lambda: {"degraded_without_abort": True},
    )
    assert spike_a._main() == 0

    monkeypatch.setattr(
        spike_a,
        "_probe_lark_oapi_ws",
        lambda _a, _s: {**healthy, "ws_connect_ok": False},
    )
    assert spike_a._main() == 1


def test_spike_b_exit_status_reflects_auth_and_scope_failures(
    monkeypatch: pytest.MonkeyPatch, spike_b: Any
) -> None:
    scopes = (
        "im:message:readonly im:message.reactions:write_only "
        "docx:document:readonly docx:document:write_only "
        "docs:document.comment:read wiki:node:read base:app:read "
        "sheets:spreadsheet:read slides:presentation:read "
        "minutes:minutes.basic:read task:task:read "
        "mail:user_mailbox.message:modify offline_access"
    )

    def _run(
        args: list[str], env_override: dict[str, str] | None = None
    ) -> dict[str, Any]:
        if env_override and "HOME" in env_override:
            return {"returncode": 3, "stdout": "", "stderr": "auth required"}
        if args[:2] == ["auth", "status"]:
            return {
                "returncode": 0,
                "stdout": json.dumps(
                    {
                        "identities": {
                            "bot": {"available": True},
                            "user": {
                                "available": True,
                                "scope": scopes,
                                "tokenStatus": "valid",
                            },
                        }
                    }
                ),
                "stderr": "",
            }
        return {"returncode": 0, "stdout": '{"ok": true}', "stderr": ""}

    monkeypatch.setattr(spike_b, "_run", _run)
    assert spike_b._main() == 0

    original_run = _run

    def _missing_scope(
        args: list[str], env_override: dict[str, str] | None = None
    ) -> dict[str, Any]:
        result = original_run(args, env_override)
        if args[:2] == ["auth", "status"]:
            payload = json.loads(result["stdout"])
            payload["identities"]["user"]["scope"] = "offline_access"
            result["stdout"] = json.dumps(payload)
        return result

    monkeypatch.setattr(spike_b, "_run", _missing_scope)
    assert spike_b._main() == 1
