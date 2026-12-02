from __future__ import annotations

import asyncio
import inspect
import io
import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from nextloop import Completed, SQLiteEventStore, ToolCall
from support import wait_for_condition

from nika import cli as nika_cli
from nika import ops
from nika.attachments import (
    DEFAULT_ATTACHMENT_MIME_TYPE,
    DEFAULT_UPLOAD_FILENAME,
    AttachmentStore,
    OpenAiWhisperTranscriber,
)
from nika.auth import write_auth_hash
from nika.config import (
    DEFAULT_ARCHIVE_PURGE_RETENTION_DAYS,
    DEFAULT_ASR_MODEL_ID,
    DEFAULT_ATTACHMENT_TTL_DAYS,
    DEFAULT_DEVICE_LINK_BINARY,
    DEFAULT_DEVICE_LINK_TOKEN_ENV,
    DEFAULT_DREAMING_CATCHUP_MAX_AGE_HOURS,
    DEFAULT_LARK_CLI_CONFIG,
    DEFAULT_MODEL_ALIAS,
    RESERVED_CONFIG_FIELDS,
    AuthConfig,
    DeviceLinkConfig,
    FeishuConfig,
    NikaConfig,
    RuntimePathsConfig,
    home_layout,
    load_nika_config,
)
from nika.contracts import (
    ApprovalScope,
    IngressSource,
    SessionIdentity,
    SpecialistId,
    StateSyncState,
    TaskKind,
)
from nika.daemon.assembly import (
    _DECLARED_TOOL_SPECS,
    ALL_DECLARED_TOOLS,
    _configured_ws_bridge,
    _tool_backend_hint,
    build_configured_serve_runtime,
)
from nika.daemon.lifecycle import (
    ServeSpec,
    _load_serve_assets,
    _resolve_serve_spec,
)
from nika.db import NikaLedger
from nika.dreaming import DreamingEngine, should_run_catchup
from nika.extensions import FilesystemExtensionEngine
from nika.feishu import (
    CardState,
    LarkApiFeishuTransport,
)
from nika.feishu_live import (
    CliEventProcessFactory,
    FeishuAppCredentials,
    FeishuCliEventBridge,
    FeishuWsBridge,
    load_feishu_credentials,
)
from nika.ledger_records import APPROVAL_SCOPES
from nika.models import RoutingModelProvider
from nika.orchestration import CONSULT_FORBIDDEN_TOOLS
from nika.scheduler import NikaScheduler
from nika.tools import WIKI_GIT_LOCK
from nika.trace_tools import purge_eligible_threads
from nika.wiki import WIKI_TOOL_SPEC
from nika.wiki_registry import WIKI_PROPOSE_SPEC

REPO_ROOT = Path(__file__).resolve().parents[1]


def _runtime(
    home: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
) -> RuntimePathsConfig:
    return RuntimePathsConfig(
        home_dir=home,
        db_path=home / "nika.db",
        memory_dir=home / "memory",
        extensions_dir=home / "extensions",
        attachments_dir=home / "attachments",
        logs_dir=home / "logs",
        host=host,
        port=port,
    )


def _serve_spec(home: Path, *, host: str = "", port: int = -1) -> ServeSpec:
    return ServeSpec(
        repo=home,
        db_path=home / "serve.db",
        cfg_path=home / "provider.json",
        home_dir=home,
        extensions_dir=home / "extensions",
        host=host,
        port=port,
    )


def test_fresh_interpreter_imports_have_no_order_dependency() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(repo_root / "src")
    modules = (
        "nika.ops",
        "nika.export",
        "nika.daemon",
        "nika.host_git",
        "nika.delivery",
        "nika.ledger_records",
        "nika.webhook_ingress",
    )
    failures: list[str] = []
    for module in modules:
        result = subprocess.run(
            [sys.executable, "-c", f"import {module}"],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            failures.append(
                f"{module} exited {result.returncode}:\n{result.stderr}"
            )
    assert not failures, "\n".join(failures)


def test_config_defaults_and_reserved_fields(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text("", encoding="utf-8")
    cfg = load_nika_config(config_path)
    assert cfg.auth == AuthConfig()
    assert cfg.asr.model_id == DEFAULT_ASR_MODEL_ID
    assert cfg.dreaming.catchup_max_age_hours == (
        DEFAULT_DREAMING_CATCHUP_MAX_AGE_HOURS
    )
    assert cfg.feishu.credentials_source == "none"
    assert cfg.feishu.lark_cli_config == DEFAULT_LARK_CLI_CONFIG

    config_path.write_text("[feishu]\n", encoding="utf-8")
    configured = load_nika_config(config_path)
    assert configured.feishu.credentials_source == "lark_cli"
    assert configured.feishu.ws_transport == "lark_oapi"
    assert set(RESERVED_CONFIG_FIELDS) == {
        "runtime.logs_dir",
        "models.*.vision",
        "wiki.*.scope",
        "wiki.*.protocol_file",
    }


def test_home_layout_owns_standard_file_paths(tmp_path: Path) -> None:
    home = home_layout(tmp_path)
    assert home.config_path == tmp_path / "config.toml"
    assert home.secrets_path == tmp_path / "secrets.env"
    assert home.auth_path == tmp_path / "auth.json"
    assert home.pid_path == tmp_path / "nika.pid"


def test_db_path_precedence_is_shared(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    configured = tmp_path / "configured.db"
    (home / "config.toml").write_text(
        f'[runtime]\ndb_path = "{configured}"\n', encoding="utf-8"
    )
    env_db = tmp_path / "environment.db"
    explicit = tmp_path / "explicit.db"
    env = {"NIKA_DB_PATH": str(env_db)}
    assert ops._resolve_db_path(str(explicit), home, env) == explicit.resolve()
    assert ops._resolve_db_path("", home, env) == env_db.resolve()
    assert ops._resolve_db_path("", home, {}) == configured.resolve()


def test_check_and_serve_use_db_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    configured = tmp_path / "configured.db"
    (home / "config.toml").write_text(
        f'[runtime]\ndb_path = "{configured}"\n', encoding="utf-8"
    )
    checked: list[Path] = []

    async def _fake_check(
        repo_root: Path,
        cfg_path: Path,
        db_path: Path,
        env: Mapping[str, str],
    ) -> dict[str, Any]:
        del repo_root, cfg_path, env
        checked.append(db_path)
        return {"specialists": []}

    monkeypatch.setattr(ops, "_check_serve_assembly", _fake_check)
    served: list[Path] = []

    async def _fake_serve(spec: ServeSpec, env: Mapping[str, str]) -> int:
        del env
        served.append(spec.db_path)
        return 0

    monkeypatch.setattr(nika_cli, "_serve_async", _fake_serve)
    assert (
        nika_cli.run_cli(["check"], env_override={"NIKA_HOME": str(home)}) == 0
    )
    assert (
        nika_cli.run_cli(["serve"], env_override={"NIKA_HOME": str(home)}) == 0
    )

    env_db = tmp_path / "environment.db"
    env = {"NIKA_HOME": str(home), "NIKA_DB_PATH": str(env_db)}
    assert nika_cli.run_cli(["check"], env_override=env) == 0
    assert nika_cli.run_cli(["serve"], env_override=env) == 0

    explicit = tmp_path / "explicit.db"
    assert (
        nika_cli.run_cli(["check", "--db", str(explicit)], env_override=env)
        == 0
    )
    assert (
        nika_cli.run_cli(["serve", "--db", str(explicit)], env_override=env)
        == 0
    )
    expected = [configured.resolve(), env_db.resolve(), explicit.resolve()]
    assert checked == expected
    assert served == expected


def test_serve_binding_precedence(tmp_path: Path) -> None:
    cfg = NikaConfig(runtime=_runtime(tmp_path, host="10.2.3.4", port=9123))
    resolved = _resolve_serve_spec(_serve_spec(tmp_path), cfg)
    assert (resolved.host, resolved.port) == ("10.2.3.4", 9123)

    explicit = _resolve_serve_spec(
        _serve_spec(tmp_path, host="0.0.0.0", port=9999), cfg
    )
    assert (explicit.host, explicit.port) == ("0.0.0.0", 9999)
    ephemeral = _resolve_serve_spec(_serve_spec(tmp_path, port=0), cfg)
    assert ephemeral.port == 0

    defaults = NikaConfig(runtime=_runtime(tmp_path))
    fallback = _resolve_serve_spec(_serve_spec(tmp_path), defaults)
    assert (fallback.host, fallback.port) == ("127.0.0.1", 8787)


def test_daemon_auth_uses_configured_lockout(tmp_path: Path) -> None:
    home = tmp_path / "home"
    auth_path = home_layout(home).auth_path
    auth_path.parent.mkdir(parents=True)
    write_auth_hash(auth_path, "correct-password")
    cfg = NikaConfig(
        runtime=_runtime(home),
        auth=AuthConfig(max_failed_attempts=1, lockout_seconds=60),
    )
    auth, _, _, _ = _load_serve_assets(_serve_spec(home), cfg)
    assert auth is not None
    assert auth.login("127.0.0.1", "wrong").status_code == 401
    locked = auth.login("127.0.0.1", "wrong")
    assert locked.status_code == 429
    assert locked.error == "too_many_attempts"


def test_feishu_ws_transport_selection(tmp_path: Path) -> None:
    attachments = AttachmentStore(tmp_path / "attachments")
    scheduler = cast(NikaScheduler, object())
    transport = LarkApiFeishuTransport("app", "secret", client=object())
    credentials = FeishuAppCredentials("app", "secret")

    def _build(kind: str) -> FeishuCliEventBridge | FeishuWsBridge | None:
        cfg = NikaConfig(
            runtime=_runtime(tmp_path),
            feishu=FeishuConfig(
                credentials_source="lark_cli", ws_transport=kind
            ),
        )
        return _configured_ws_bridge(
            cfg=cfg,
            credentials=credentials,
            scheduler=scheduler,
            transport=transport,
            attachments=attachments,
            allowlist=frozenset(),
            env={},
        )

    assert isinstance(_build("lark_oapi"), FeishuWsBridge)
    assert isinstance(_build("lark_cli_event"), FeishuCliEventBridge)
    with pytest.raises(ValueError, match="ws_transport"):
        _build("unknown")


class _FakeCliProcess:
    def __init__(self, event_key: str, event: Mapping[str, Any]) -> None:
        self.stdin = io.StringIO()
        self.stdout = io.StringIO(json.dumps(event) + "\n")
        self.stderr = io.StringIO(f"[event] ready event_key={event_key}\n")
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        self.returncode = 0
        return 0

    def terminate(self) -> None:
        self.returncode = -15


async def test_cli_event_bridge_consumes_and_stops() -> None:
    message_key = "im.message.receive_v1"
    card_key = "card.action.trigger"
    processes = {
        message_key: _FakeCliProcess(
            message_key,
            {
                "message_id": "om_1",
                "chat_id": "oc_1",
                "sender_id": "ou_1",
                "chat_type": "p2p",
                "content": "hello",
            },
        ),
        card_key: _FakeCliProcess(
            card_key,
            {
                "operator_id": "ou_1",
                "action_value": json.dumps(
                    {
                        "action": "decide",
                        "decision": "approve",
                        "thread_key": "feishu:dm:oc_1",
                    }
                ),
            },
        ),
    }
    messages: list[Mapping[str, Any]] = []
    cards: list[Mapping[str, Any]] = []

    async def _on_message(payload: Mapping[str, Any]) -> None:
        messages.append(payload)

    async def _on_card(payload: Mapping[str, Any]) -> None:
        cards.append(payload)

    factory = cast(CliEventProcessFactory, lambda key: processes[key])
    bridge = FeishuCliEventBridge(
        on_message=_on_message,
        on_card_action=_on_card,
        process_factory=factory,
    )
    bridge.start(asyncio.get_running_loop())
    try:
        await wait_for_condition(
            lambda: bridge.connected and len(messages) == 1
        )
        await wait_for_condition(lambda: len(cards) == 1)
    finally:
        bridge.stop()
    content = messages[0]["event"]["message"]["content"]
    assert json.loads(content) == {"text": "hello"}
    assert cards[0]["event"]["action"]["value"]["decision"] == "approve"
    assert bridge.connected is False


@pytest.mark.parametrize("ownership", ["owned", "replaced"])
async def test_ws_loop_restores_only_when_owned(
    monkeypatch: pytest.MonkeyPatch, ownership: str
) -> None:
    captured: dict[str, Any] = {}

    class _Builder:
        def register_p2_im_message_receive_v1(self, handler: Any) -> _Builder:
            del handler
            return self

        def register_p2_card_action_trigger(self, handler: Any) -> _Builder:
            del handler
            return self

        def build(self) -> Any:
            return object()

    class _Dispatcher:
        @staticmethod
        def builder(app_id: str, app_secret: str) -> _Builder:
            del app_id, app_secret
            return _Builder()

    ws_module = cast(Any, ModuleType("lark_oapi.ws.client"))

    class _Client:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs

        def start(self) -> None:
            captured["started"] = True
            ws_module.loop.run_forever()

    previous_loop = asyncio.new_event_loop()
    foreign_loop = asyncio.new_event_loop()
    ws_module.loop = previous_loop
    fake_lark = cast(Any, ModuleType("lark_oapi"))
    fake_lark.__path__ = []
    fake_lark.JSON = SimpleNamespace(marshal=json.dumps)
    fake_lark.EventDispatcherHandler = _Dispatcher
    fake_lark.LogLevel = SimpleNamespace(WARNING=1)
    fake_ws_package = cast(Any, ModuleType("lark_oapi.ws"))
    fake_ws_package.__path__ = []
    fake_ws_package.Client = _Client
    fake_ws_package.client = ws_module
    fake_lark.ws = fake_ws_package
    monkeypatch.setitem(sys.modules, "lark_oapi", fake_lark)
    monkeypatch.setitem(sys.modules, "lark_oapi.ws", fake_ws_package)
    monkeypatch.setitem(sys.modules, "lark_oapi.ws.client", ws_module)

    async def _noop(payload: Mapping[str, Any]) -> None:
        del payload

    bridge = FeishuWsBridge(
        credentials=FeishuAppCredentials("app", "secret"),
        on_message=_noop,
        on_card_action=_noop,
    )
    try:
        bridge.start(asyncio.get_running_loop())
        await wait_for_condition(
            lambda: bridge.connected and "started" in captured
        )
        if ownership == "replaced":
            ws_module.loop = foreign_loop
        bridge.stop()
        expected = foreign_loop if ownership == "replaced" else previous_loop
        assert ws_module.loop is expected
    finally:
        bridge.stop()
        previous_loop.close()
        foreign_loop.close()


def test_shared_vocabulary_defaults_and_tool_specs(tmp_path: Path) -> None:
    assert frozenset(ApprovalScope) == APPROVAL_SCOPES
    assert CardState.RUNNING.value == "running"
    assert StateSyncState.ARCHIVED.value == "archived"
    assert (
        tuple(spec.name for spec in _DECLARED_TOOL_SPECS) == ALL_DECLARED_TOOLS
    )
    assert len(ALL_DECLARED_TOOLS) == len(set(ALL_DECLARED_TOOLS))
    assert WIKI_TOOL_SPEC.resources == (WIKI_GIT_LOCK,)
    assert WIKI_PROPOSE_SPEC.resources == (WIKI_GIT_LOCK,)

    store = AttachmentStore(tmp_path / "attachments")
    ref = store.save_bytes("session", "", "", b"payload")
    assert ref.filename == DEFAULT_UPLOAD_FILENAME
    assert ref.mime_type == DEFAULT_ATTACHMENT_MIME_TYPE
    assert (
        inspect.signature(AttachmentStore).parameters["ttl_days"].default
        == DEFAULT_ATTACHMENT_TTL_DAYS
    )
    assert (
        inspect.signature(OpenAiWhisperTranscriber)
        .parameters["model_id"]
        .default
        == DEFAULT_ASR_MODEL_ID
    )
    assert (
        inspect.signature(purge_eligible_threads)
        .parameters["retention_days"]
        .default
        == DEFAULT_ARCHIVE_PURGE_RETENTION_DAYS
    )
    assert (
        inspect.signature(should_run_catchup)
        .parameters["max_age_hours"]
        .default
        == DEFAULT_DREAMING_CATCHUP_MAX_AGE_HOURS
    )
    assert (
        inspect.signature(DreamingEngine.run_if_catchup_due)
        .parameters["max_age_hours"]
        .default
        == DEFAULT_DREAMING_CATCHUP_MAX_AGE_HOURS
    )
    assert (
        inspect.signature(RoutingModelProvider)
        .parameters["model_alias"]
        .default
        == DEFAULT_MODEL_ALIAS
    )
    assert (
        inspect.signature(load_feishu_credentials)
        .parameters["config_path"]
        .default
        == DEFAULT_LARK_CLI_CONFIG
    )
    assert IngressSource.FEISHU_DM.value == "feishu_dm"


def test_device_link_config_parsing_and_validation(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text("", encoding="utf-8")
    assert load_nika_config(config_path).device_link is None

    config_path.write_text(
        '[device_link]\nhub_url = "https://hub.example:8443"\n',
        encoding="utf-8",
    )
    parsed = load_nika_config(config_path).device_link
    assert parsed is not None
    assert parsed.hub_url == "https://hub.example:8443"
    assert parsed.binary == DEFAULT_DEVICE_LINK_BINARY
    assert parsed.token_env == DEFAULT_DEVICE_LINK_TOKEN_ENV
    assert parsed.ca_path is None

    config_path.write_text("[device_link]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="hub_url"):
        load_nika_config(config_path)


@pytest.fixture
def _fake_dl_binary(tmp_path: Path) -> Path:
    fake_dl = tmp_path / "dl"
    fake_dl.write_text(
        "#!/bin/sh\n"
        'echo \'[{"name":"mac","status":"alive","os":"darwin","arch":"arm64",'
        '"shell":"/bin/zsh","expires_at":null,'
        '"last_seen":"2026-12-01T00:00:00Z"}]\'\n',
        encoding="utf-8",
    )
    fake_dl.chmod(0o755)
    return fake_dl


async def test_device_link_production_assembly_and_consult_guard(
    tmp_path: Path, _fake_dl_binary: Path
) -> None:
    assert {"device_link", "device_transfer"} <= set(ALL_DECLARED_TOOLS)
    assert "device_link" in _tool_backend_hint("device_link")

    store = SQLiteEventStore(str(tmp_path / "dl.db"))
    ledger = NikaLedger(tmp_path / "dl.db")
    async with httpx.AsyncClient() as http:
        enabled = build_configured_serve_runtime(
            repo_root=REPO_ROOT,
            cfg=NikaConfig(
                runtime=_runtime(tmp_path),
                device_link=DeviceLinkConfig(
                    hub_url="https://hub.example:8443",
                    binary=str(_fake_dl_binary),
                ),
            ),
            store=store,
            ledger=ledger,
            extension_engine=FilesystemExtensionEngine(
                tmp_path / "extensions"
            ),
            env={"NIKA_DL_TOKEN": "tok"},
            callback_http=http,
        )
        names = {s.name for s in enabled.runtime.catalog()}
        assert {"device_link", "device_transfer"} <= names
        listed = await enabled.runtime.invoke_direct(
            "device_link", {"action": "ls"}
        )
        assert not listed.is_error
        assert json.loads(listed.content)[0]["name"] == "mac"
        for specialist in (
            SpecialistId.MAIN,
            SpecialistId.TOP_TALENT,
            SpecialistId.CODER,
            SpecialistId.DOC_RESEARCH,
            SpecialistId.EVAL,
        ):
            assert {"device_link", "device_transfer"} <= enabled.packs[
                specialist
            ].tools

        assert {"device_link", "device_transfer"} <= set(
            CONSULT_FORBIDDEN_TOOLS
        )
        consult_id = SessionIdentity(
            session_id="s_consult",
            task_id="t_consult",
            specialist=SpecialistId.CODER,
            kind=TaskKind.CONSULT,
            depth=1,
        )
        allowed = enabled.packs[SpecialistId.CODER].tools - frozenset(
            CONSULT_FORBIDDEN_TOOLS
        )
        scoped = enabled.runtime.scope(consult_id, allowed)
        vetoed = await scoped.execute(
            ToolCall(
                call_id="c1",
                name="device_link",
                arguments='{"action":"ls"}',
            ),
            {"action": "ls"},
            session_id="s_consult",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(vetoed, Completed)
        assert vetoed.is_error

        disabled = build_configured_serve_runtime(
            repo_root=REPO_ROOT,
            cfg=NikaConfig(runtime=_runtime(tmp_path)),
            store=store,
            ledger=ledger,
            extension_engine=FilesystemExtensionEngine(
                tmp_path / "extensions"
            ),
            env={},
            callback_http=http,
        )
        disabled_names = {s.name for s in disabled.runtime.catalog()}
        assert "device_link" not in disabled_names
        assert "device_transfer" not in disabled_names
        assert "device_link" not in disabled.packs[SpecialistId.CODER].tools
        local = await disabled.runtime.invoke_direct(
            "bash", {"command": "echo ok"}
        )
        assert not local.is_error and "ok" in local.content

    store.close()
    await ledger.close()


def test_webhook_ingress_stays_transport_neutral() -> None:
    from nika import webhook_ingress

    src = inspect.getsource(webhook_ingress)
    assert "http_io" not in src
    assert "starlette" not in src
