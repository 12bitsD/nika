"""M4 Verifier: Real Colima container red-team isolation + auto-recovery,
Yomi hooks (chmod ±x veto & fail-open) + dynamic tools, MCP allowlist, CLI/Ops.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from nextloop import (
    Completed,
    SQLiteEventStore,
    ToolCall,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
    new_id,
)

from nika import cli as nika_cli
from nika import extensions as extensions_module
from nika import sandbox as sandbox_module
from nika import workspace as workspace_module
from nika.attachments import AttachmentStore
from nika.auth import SingleUserAuth, write_auth_hash
from nika.cli import run_cli
from nika.config import (
    SandboxConfig,
    SandboxProfileConfig,
    load_nika_config,
)
from nika.contracts import (
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    SessionIdentity,
    SpecialistId,
    TaskKind,
)
from nika.db import NikaLedger
from nika.extensions import YomiExtensionEngine
from nika.http_app import NikaHttpServer
from nika.mcp_bridge import build_nextloop_mcp_configs
from nika.models import RoutingModelProvider, UsageEvent
from nika.sandbox import (
    BindMountSpec,
    DockerEphemeralBackend,
    DockerPersistentBackend,
    SandboxManager,
    register_sandbox_tools,
    validate_bind_mounts,
)
from nika.scheduler import NikaScheduler, SchedulerDeps
from nika.tools import NikaToolRuntime
from nika.wiki_registry import WikiRegistry

REPO_ROOT = Path(__file__).resolve().parent.parent


def _docker_available() -> bool:
    try:
        proc = subprocess.run(
            ["docker", "info", "--format", "{{.ID}}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _docker_kill(container_name: str) -> None:
    subprocess.run(
        ["docker", "kill", container_name], check=True, capture_output=True
    )


def _init_mem_repo(mem_dir: Path) -> None:
    mem_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=mem_dir, check=True)
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=mem_dir, check=True
    )
    subprocess.run(
        ["git", "config", "user.email", "t@example.com"],
        cwd=mem_dir,
        check=True,
    )
    (mem_dir / "MEMORY.md").write_text("# Mem\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=mem_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=mem_dir, check=True)


async def test_real_colima_container_red_team_isolation_and_recovery() -> None:
    if not _docker_available():
        if os.environ.get("NIKA_REQUIRE_DOCKER") == "1":
            pytest.fail("Docker required by NIKA_REQUIRE_DOCKER=1 but unavailable")
        pytest.skip("Colima Docker runtime unavailable")

    # Colima virtiofs requires bind mounts under $HOME
    base = (Path.home() / ".nika" / f".m4_test_{new_id('t')[-8:]}").resolve()
    ws_dir = base / "workspace"
    att_dir = base / "attachments"
    secret_file = base / "secrets.env"
    fake_ssh = base / "fake_ssh"
    fake_wiki = base / "fake_wiki"
    base.mkdir(parents=True, exist_ok=True)
    ws_dir.mkdir()
    att_dir.mkdir()
    fake_ssh.mkdir()
    fake_wiki.mkdir()
    (ws_dir / "hello.txt").write_text("repo_ok\n", encoding="utf-8")
    (att_dir / "photo.txt").write_text("attachment_ro\n", encoding="utf-8")
    secret_file.write_text("TOP_SECRET=do_not_leak\n", encoding="utf-8")
    (fake_ssh / "id_rsa").write_text("PRIVATE_KEY_DATA\n", encoding="utf-8")
    (fake_wiki / "private.md").write_text("WIKI_PRIVATE\n", encoding="utf-8")

    denied = (secret_file, fake_ssh, fake_wiki)
    coder_sbx: DockerPersistentBackend | None = None
    eval_sbx: DockerPersistentBackend | None = None
    manager: SandboxManager | None = None
    try:
        # 1. Mount guards reject /tmp (outside $HOME) and denied_host_paths
        with pytest.raises(PermissionError, match="outside"):
            validate_bind_mounts(
                [BindMountSpec(Path("/tmp"), "/workspace")], denied
            )
        with pytest.raises(PermissionError, match="denied"):
            validate_bind_mounts(
                [BindMountSpec(fake_ssh, "/ssh")], denied
            )

        # 2. Real persistent Colima containers for coder (:rw) and eval (:ro)
        coder_sbx = DockerPersistentBackend(
            profile_name="coder",
            image="python:3.11-slim-bookworm",
            mounts=[
                BindMountSpec(ws_dir, "/workspace", read_only=False),
                BindMountSpec(att_dir, "/attachments", read_only=True),
            ],
            denied_host_paths=denied,
        )
        eval_sbx = DockerPersistentBackend(
            profile_name="eval",
            image="python:3.11-slim-bookworm",
            mounts=[BindMountSpec(ws_dir, "/workspace", read_only=True)],
            denied_host_paths=denied,
        )
        ephem_sbx = DockerEphemeralBackend(
            image="python:3.11-slim-bookworm",
            mounts=[BindMountSpec(ws_dir, "/workspace", read_only=True)],
            denied_host_paths=denied,
        )
        manager = SandboxManager(
            SandboxConfig(workspace_roots=(ws_dir,), denied_host_paths=denied),
            backends={
                "docker_persistent_rw": coder_sbx,
                "docker_persistent_ro": eval_sbx,
                "docker_ephemeral": ephem_sbx,
            },
        )
        runtime = NikaToolRuntime()
        register_sandbox_tools(
            runtime,
            manager,
            specialist_profiles={
                "coder": "docker_persistent_rw",
                "eval": "docker_persistent_ro",
            },
        )

        # Red-team A: coder cannot read host secrets / SSH / wiki
        leak_res = await coder_sbx.execute(
            f"cat {secret_file} 2>&1 || cat {fake_ssh}/id_rsa 2>&1 "
            f"|| cat /root/.ssh/id_rsa 2>&1"
        )
        assert leak_res.returncode != 0
        assert "TOP_SECRET" not in leak_res.stdout
        assert "PRIVATE_KEY_DATA" not in leak_res.stdout

        # Red-team B: coder can write workspace, cannot write :ro attachments
        rw_res = await coder_sbx.execute(
            "echo written > /workspace/out.txt && cat /attachments/photo.txt"
        )
        assert rw_res.returncode == 0
        assert "attachment_ro" in rw_res.stdout
        assert (ws_dir / "out.txt").read_text(encoding="utf-8").strip() == (
            "written"
        )
        ro_att = await coder_sbx.execute("echo nope > /attachments/bad.txt")
        assert ro_att.returncode != 0

        # Red-team C: eval (:ro) cannot mutate workspace
        eval_wr = await eval_sbx.execute("echo hack > /workspace/hack.txt")
        assert eval_wr.returncode != 0
        assert not (ws_dir / "hack.txt").exists()

        # Red-team D: container crash (docker kill) auto-recovers on next exec
        _docker_kill(coder_sbx.container_name)
        rec_res = await coder_sbx.execute("echo RECOVERED_OK")
        assert rec_res.returncode == 0
        assert "RECOVERED_OK" in rec_res.stdout

        # Red-team E: ephemeral --network=none blocks egress
        net_res = await ephem_sbx.execute(
            "python3 -c \"import socket; "
            "socket.create_connection(('1.1.1.1', 80), timeout=2)\""
        )
        assert net_res.returncode != 0

        # Profile 'none', device_link, host_approved, and git_host_push gates
        with pytest.raises(PermissionError):
            await manager.get("none").execute("echo nope")
        dl_res = await manager.get("device_link").execute("echo hi")
        assert "DEVICE_LINK_NOT_CONNECTED" in dl_res.stderr
        ha_deny = await manager.get("host_approved").execute("echo hi")
        assert "NEED_DECISION" in ha_deny.stderr
        ha_ok = await manager.get("host_approved").execute(
            "echo HOST_OK", approved=True
        )
        assert ha_ok.returncode == 0 and "HOST_OK" in ha_ok.stdout

        push_deny = await runtime.invoke_direct(
            "git_host_push", {"repo_path": str(ws_dir)}
        )
        assert push_deny.is_error and "[NEED_DECISION]" in push_deny.content
    finally:
        try:
            if coder_sbx is not None:
                await coder_sbx.close()
        finally:
            try:
                if eval_sbx is not None:
                    await eval_sbx.close()
            finally:
                try:
                    if manager is not None:
                        await manager.close_all()
                finally:
                    shutil.rmtree(base, ignore_errors=True)


async def test_yomi_hooks_live_chmod_veto_fail_open_and_dynamic_tools(
    tmp_path: Path,
) -> None:
    ext = tmp_path / "extensions"
    pre_dir = ext / "hooks" / "pre_tool_use"
    up_dir = ext / "hooks" / "daemon_up"
    tool_dir = ext / "tools" / "hello_yomi"
    pre_dir.mkdir(parents=True)
    up_dir.mkdir(parents=True)
    tool_dir.mkdir(parents=True)

    veto_sh = pre_dir / "01_veto.sh"
    veto_sh.write_text(
        "#!/bin/sh\n"
        "body=$(cat)\n"
        "echo \"$body\" | grep -q 'danger_tool' && "
        "{ echo 'blocked danger' >&2; exit 2; }\n"
        "exit 0\n",
        encoding="utf-8",
    )
    veto_sh.chmod(0o755)

    crash_sh = pre_dir / "02_crash.sh"
    crash_sh.write_text("#!/bin/sh\necho crash >&2\nexit 1\n", encoding="utf-8")
    crash_sh.chmod(0o755)

    slow_sh = pre_dir / "03_slow.sh"
    slow_sh.write_text("#!/bin/sh\nsleep 5\n", encoding="utf-8")
    slow_sh.chmod(0o755)

    marker = tmp_path / "up.marker"
    up_sh = up_dir / "01_up.sh"
    up_sh.write_text(f"#!/bin/sh\necho UP > {marker}\n", encoding="utf-8")
    up_sh.chmod(0o755)

    (tool_dir / "tool.json").write_text(
        json.dumps(
            {
                "name": "hello_yomi",
                "description": "Echo greeting from Yomi dynamic tool",
                "parameters": {
                    "type": "object",
                    "properties": {"who": {"type": "string"}},
                    "required": ["who"],
                },
            }
        ),
        encoding="utf-8",
    )
    run_sh = tool_dir / "run"
    run_sh.write_text(
        "#!/bin/sh\npython3 -c \"import json,sys; "
        "d=json.load(sys.stdin); print('HI:' + d['arguments']['who'])\"\n",
        encoding="utf-8",
    )
    run_sh.chmod(0o755)

    runtime = NikaToolRuntime()
    runtime.bind_session(
        SessionIdentity(
            session_id="direct",
            task_id="t1",
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
            depth=0,
        )
    )
    runtime.register(
        ToolSpec(
            name="danger_tool",
            description="Danger",
            parameters={"type": "object", "properties": {}},
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
        ),
        lambda _a, _c: Completed("RAN_DANGER"),
    )

    yomi = YomiExtensionEngine(ext, timeout_seconds=0.8)
    yomi.bind_runtime(runtime)
    reg = yomi.register_dynamic_tools(runtime)
    assert reg == ["hello_yomi"]

    # Dynamic tool works despite crashing + timing-out hooks (fail-open!)
    ok_yomi = await runtime.invoke_direct("hello_yomi", {"who": "nika"})
    assert not ok_yomi.is_error and "HI:nika" in ok_yomi.content

    # Exit-2 hook vetoes danger_tool
    vetoed = await runtime.invoke_direct("danger_tool", {})
    assert vetoed.is_error and "[HOOK_VETO]" in vetoed.content

    # Live chmod -x disables veto immediately without restart
    veto_sh.chmod(0o644)
    allowed_now = await runtime.invoke_direct("danger_tool", {})
    assert not allowed_now.is_error and allowed_now.content == "RAN_DANGER"

    # Lifecycle hook fires cleanly
    warnings = await yomi.run_lifecycle_hook("daemon_up", {"port": 8787})
    assert warnings == []
    assert marker.read_text(encoding="utf-8").strip() == "UP"


def test_mcp_allowlist_bridge_and_v2_cli_ops(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        "[mcp.github]\n"
        'command = ["npx", "-y", "@modelcontextprotocol/server-github"]\n'
        "[mcp.linear]\n"
        'target = "https://mcp.linear.example/sse"\n',
        encoding="utf-8",
    )
    cfg = load_nika_config(cfg_file)
    mcp_cfgs = build_nextloop_mcp_configs(
        cfg.mcp_servers, allowed_names=("github",)
    )
    assert len(mcp_cfgs) == 1
    assert mcp_cfgs[0].driver == "mcp"
    assert mcp_cfgs[0].namespace == "github"

    # CLI: auth init + 0600 permissions + verify login
    home_dir = tmp_path / "nika_home"
    rc = run_cli(
        [
            "auth",
            "init",
            "--home",
            str(home_dir),
            "--password",
            "StrongPass!99",
        ],
        env_override={},
    )
    assert rc == 0
    auth_file = home_dir / "auth.json"
    assert stat.S_IMODE(auth_file.stat().st_mode) == 0o600
    assert (
        SingleUserAuth.from_file(auth_file)
        .login("127.0.0.1", "StrongPass!99")
        .ok
    )

    # Seed DB + memory git repo for status, backup, and export
    db_path = home_dir / "nika.db"
    mem_dir = home_dir / "memory"
    _init_mem_repo(mem_dir)

    async def _seed_db() -> None:
        ledger = NikaLedger(db_path)
        try:
            dec = await ledger.accept_ingress(
                IngressEnvelope(
                    event_id="ev_exp_1",
                    source="web",
                    thread_key="web:exp_1",
                    prompt="Use " + "sk-" + "1234567890abcdef1234",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert dec.task is not None
            await ledger.settle_delivered(dec.task.task_id, "fm_e1", "Done.")
        finally:
            await ledger.close()

    asyncio.run(_seed_db())

    # CLI: status
    capsys.readouterr()
    assert run_cli(["status", "--db", str(db_path)], env_override={}) == 0
    st_out: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert st_out["status"] == "ok" and st_out["db_exists"] is True

    # CLI: backup with memory git bundle
    bak_out = tmp_path / "bak.db"
    assert (
        run_cli(
            [
                "backup",
                "--db",
                str(db_path),
                "--out",
                str(bak_out),
                "--memory-dir",
                str(mem_dir),
            ],
            env_override={},
        )
        == 0
    )
    assert stat.S_IMODE(bak_out.stat().st_mode) == 0o600
    assert (tmp_path / "bak.db.memory.bundle").is_file()

    # CLI: export marks exported_at for Stage-2 safe purge
    exp_dir = tmp_path / "exported"
    assert (
        run_cli(
            ["export", "--db", str(db_path), "--out", str(exp_dir)],
            env_override={},
        )
        == 0
    )

    async def _check_exported() -> str | None:
        ledger2 = NikaLedger(db_path)
        try:
            threads = await ledger2.list_threads(include_archived=True)
            th = next(t for t in threads if t.thread_key == "web:exp_1")
            return th.exported_at
        finally:
            await ledger2.close()

    assert asyncio.run(_check_exported()) is not None

    # CLI: reload sends real SIGHUP to target PID
    received_hup: list[int] = []
    prev_handler = signal.getsignal(signal.SIGHUP)
    signal.signal(signal.SIGHUP, lambda sig, _f: received_hup.append(sig))
    try:
        pid_file = home_dir / "nika.pid"
        pid_file.write_text(str(os.getpid()), encoding="utf-8")
        assert (
            run_cli(["reload", "--pid-file", str(pid_file)], env_override={})
            == 0
        )
        assert received_hup == [signal.SIGHUP]
    finally:
        signal.signal(signal.SIGHUP, prev_handler)


async def _seed_dreamed_db(db_path: Path, event_id: str) -> str:
    ledger = NikaLedger(db_path)
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id=event_id,
                source="web",
                thread_key=f"web:{event_id}",
                prompt="seed status",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await ledger.settle_delivered(dec.task.task_id, "fm_status", "Done.")
        await ledger.mark_thread_dreamed(f"web:{event_id}")
        latest = await ledger.latest_dreamed_at()
        assert latest is not None
        return latest
    finally:
        await ledger.close()


def test_check_config_rejects_scratch_and_attachments_outside_home(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '[runtime]\nattachments_dir = "/var/folders/nika-outside-att"\n'
        "[sandbox]\n"
        'scratch_root = "/var/folders/nika-outside-scratch"\n',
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
        env_override={},
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1 and payload["status"] == "error"
    assert len(payload["mount_errors"]) == 2
    assert any("nika-outside-att" in err for err in payload["mount_errors"])
    assert any("nika-outside-scratch" in err for err in payload["mount_errors"])


def test_status_exact_budget_threshold_and_latest_dreamed_at(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "status.db"
    dreamed_at = asyncio.run(_seed_dreamed_db(db_path, "status_threshold"))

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
        f'[runtime]\nmemory_dir = "{tmp_path / "memory"}"\n'
        "[budget]\ndaily_warn_usd = 1.5\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(nika_cli, "_probe_cmd_ok", lambda _argv: True)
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

    cfg_path.write_text(
        f'[runtime]\nmemory_dir = "{tmp_path / "memory"}"\n'
        "[budget]\ndaily_warn_usd = 0.0\n",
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


def _write_serve_config(path: Path, home: Path, main_alias: str) -> None:
    (home / "work").mkdir(exist_ok=True)
    (home / "personal").mkdir(exist_ok=True)
    path.write_text(
        f"""
[runtime]
home_dir = "{home}"
memory_dir = "{home / "memory"}"
attachments_dir = "{home / "attachments"}"
[providers.primary]
protocol = "openai"
base_url = "http://127.0.0.1:9/v1"
api_key_env = "SERVE_TEST_API_KEY"
[models.fast]
provider = "primary"
model_id = "m-fast"
[models.reasoning]
provider = "primary"
model_id = "m-reasoning"
[specialists.main]
model = "{main_alias}"
sandbox_profile = "none"
tools = ["session_ctl"]
mcp = ["demo"]
[specialists.coder]
model = "reasoning"
sandbox_profile = "none"
[wiki.work]
root_path = "{home / "work"}"
[wiki.personal]
root_path = "{home / "personal"}"
[feishu]
credentials_source = "recorded"
lark_cli_config = "{home}/missing-lark.json"
[mcp.demo]
command = ["test-mcp-not-started"]
[sandbox]
workspace_roots = ["{home}"]
""",
        encoding="utf-8",
    )


async def _wait_until(predicate: Callable[[], bool]) -> None:
    for _ in range(300):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Timed out waiting for serve lifecycle state")


class _ServeWsDouble:
    def __init__(self) -> None:
        self.connected = False
        self.started = 0
        self.stopped = 0

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        del loop
        self.started += 1
        self.connected = True

    def stop(self) -> None:
        self.stopped += 1
        self.connected = False


async def test_serve_config_routing_sighup_reload_and_pid_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "serve-home"
    home.mkdir()
    db_path = home / "serve.db"
    dreamed_at = await _seed_dreamed_db(db_path, "serve_status")
    config_path = home / "config.toml"
    _write_serve_config(config_path, home, "fast")
    (home / "secrets.env").write_text(
        "SERVE_TEST_API_KEY=from-secrets\n"
        "NIKA_POCKET_BASE_URL=http://pocket.local\n"
        "NIKA_POCKET_TOKEN=pkt_tok\n",
        encoding="utf-8",
    )
    write_auth_hash(home / "auth.json", "serve-pass-123")
    probe_calls: list[int] = []
    head_calls: list[int] = []

    def _fake_probe(_argv: object) -> bool:
        probe_calls.append(0)
        return True

    def _fake_memory_head(mem_dir: Path | None) -> str:
        del mem_dir
        head_calls.append(0)
        return "abc123"

    monkeypatch.setattr(nika_cli, "_probe_cmd_ok", _fake_probe)
    monkeypatch.setattr(nika_cli, "_lark_cli_available", lambda: True)
    monkeypatch.setattr(nika_cli, "_memory_git_head", _fake_memory_head)
    ws_bridge = _ServeWsDouble()
    monkeypatch.setattr(
        nika_cli, "_configured_ws_bridge", lambda **_kwargs: ws_bridge
    )
    config_loads: list[Path | None] = []
    real_load_config = load_nika_config

    def _record_config_load(path: Path | None = None) -> Any:
        config_loads.append(path)
        return real_load_config(path)

    monkeypatch.setattr(nika_cli, "load_nika_config", _record_config_load)

    stop_event = asyncio.Event()

    async def _wait_for_test_stop() -> None:
        await stop_event.wait()

    monkeypatch.setattr(nika_cli, "_wait_stop_signal", _wait_for_test_stop)
    schedulers: list[NikaScheduler] = []
    real_scheduler_init = NikaScheduler.__init__

    def _record_scheduler(self: NikaScheduler, deps: SchedulerDeps) -> None:
        real_scheduler_init(self, deps)
        schedulers.append(self)

    monkeypatch.setattr(NikaScheduler, "__init__", _record_scheduler)
    closed_providers: list[RoutingModelProvider] = []
    real_router_close = RoutingModelProvider.close

    async def _record_router_close(self: RoutingModelProvider) -> None:
        closed_providers.append(self)
        await real_router_close(self)

    monkeypatch.setattr(RoutingModelProvider, "close", _record_router_close)
    ports: list[int] = []
    real_start = NikaHttpServer.start

    async def _record_port(
        self: NikaHttpServer, host: str = "127.0.0.1", port: int = 8787
    ) -> int:
        bound = await real_start(self, host, port)
        ports.append(bound)
        return bound

    monkeypatch.setattr(NikaHttpServer, "start", _record_port)
    dynamic_tool = home / "extensions" / "tools" / "demo_dynamic"
    dynamic_tool.mkdir(parents=True)
    (dynamic_tool / "tool.json").write_text(
        json.dumps({"name": "demo_dynamic", "parameters": {"type": "object"}}),
        encoding="utf-8",
    )
    (dynamic_tool / "run").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (dynamic_tool / "run").chmod(0o755)
    spec = nika_cli._ServeSpec(
        repo=REPO_ROOT,
        db_path=db_path,
        cfg_path=home / "legacy-provider.json",
        home_dir=home,
        extensions_dir=home / "extensions",
        host="127.0.0.1",
        port=0,
    )
    before_tasks = set(asyncio.all_tasks())
    serve_task = asyncio.create_task(nika_cli._serve_async(spec, {}))
    try:
        await _wait_until(
            lambda: bool(
                ports and schedulers and (home / "nika.pid").is_file()
            )
        )
        assert ports and len(schedulers) == 1
        deps = schedulers[0]._deps
        first_provider = deps.provider
        assert isinstance(first_provider, RoutingModelProvider)
        assert first_provider.has_usable_backend()
        assert first_provider._model_alias == "fast"
        assert deps.provider_resolver is not None
        coder_provider = deps.provider_resolver("coder")
        assert isinstance(coder_provider, RoutingModelProvider)
        assert coder_provider._model_alias == "reasoning"
        assert coder_provider._specialist == "coder"
        tool_names = {tool.name for tool in deps.runtime.catalog()}
        assert {"lark_read", "lark_full", "sandbox_bash", "git_host_push"} <= (
            tool_names
        )
        assert {"write", "edit", "grep", "bash", "demo_dynamic"} <= tool_names
        assert deps.specialist_tools == {"main": frozenset({"session_ctl"})}
        assert deps.specialist_mcp_configs is not None
        assert deps.specialist_mcp_configs["main"][0].namespace == "demo"

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{ports[0]}", timeout=5.0
        ) as http:
            login = await http.post(
                "/auth/login", json={"password": "serve-pass-123"}
            )
            assert login.status_code == 200
            initial = (await http.get("/api/status")).json()
            assert initial["db_ready"] is True
            assert initial["feishu_live"] is False
            assert initial["feishu_ws"] is True
            assert ws_bridge.started == 1
            assert len(config_loads) == 1
            assert initial["schedule_runner_running"] is True
            assert initial["latest_dreamed_at"] == dreamed_at
            assert initial["memory_head"] == "abc123"
            assert initial["config_reloads"] == 0
            probe_after_startup = len(probe_calls)
            head_after_startup = len(head_calls)

            _write_serve_config(config_path, home, "reasoning")
            os.kill(os.getpid(), signal.SIGHUP)
            reloaded: dict[str, Any] = {}
            for _ in range(300):
                reloaded = (await http.get("/api/status")).json()
                if reloaded.get("config_reloads") == 1:
                    break
                await asyncio.sleep(0.01)
            assert reloaded["config_reloads"] == 1
            await _wait_until(lambda: first_provider in closed_providers)
            assert first_provider in closed_providers

            assert deps.provider is not first_provider
            working_provider = deps.provider
            assert isinstance(working_provider, RoutingModelProvider)
            assert working_provider._model_alias == "reasoning"

            (home / "secrets.env").write_text(
                "SERVE_TEST_API_KEY=\n", encoding="utf-8"
            )
            loads_before_missing_key = len(config_loads)
            os.kill(os.getpid(), signal.SIGHUP)
            await _wait_until(
                lambda: len(config_loads) > loads_before_missing_key
            )
            missing_key = (await http.get("/api/status")).json()
            assert missing_key["config_reloads"] == 1
            assert deps.provider is working_provider

            config_path.write_text("[providers.primary\n", encoding="utf-8")
            loads_before_broken_config = len(config_loads)
            os.kill(os.getpid(), signal.SIGHUP)
            await _wait_until(
                lambda: len(config_loads) > loads_before_broken_config
            )
            broken = (await http.get("/api/status")).json()
            assert broken["config_reloads"] == 1
            assert deps.provider is working_provider
            assert len(probe_calls) == probe_after_startup
            assert len(head_calls) == head_after_startup
    finally:
        stop_event.set()
        assert await asyncio.wait_for(serve_task, timeout=10.0) == 0

    assert first_provider in closed_providers
    assert deps.provider in closed_providers
    assert ws_bridge.stopped == 1
    assert ws_bridge.connected is False
    assert not (home / "nika.pid").exists()
    await asyncio.sleep(0)
    current = asyncio.current_task()
    leaked = [
        task
        for task in asyncio.all_tasks()
        if not task.done() and task not in before_tasks and task is not current
    ]
    assert leaked == []


async def test_specialist_fallback_without_fast_alias(tmp_path: Path) -> None:
    home = tmp_path / "fallback-home"
    home.mkdir()
    config_path = home / "config.toml"
    config_path.write_text(
        """
[providers.primary]
protocol = "openai"
base_url = "http://127.0.0.1:9/v1"
api_key_env = "SERVE_TEST_API_KEY"
[models.default]
provider = "primary"
model_id = "m-default"
[models.reasoning]
provider = "primary"
model_id = "m-reasoning"
[specialists.main]
model = "default"
[specialists.coder]
model = "missing"
""",
        encoding="utf-8",
    )
    cfg = load_nika_config(config_path)
    ledger = NikaLedger(home / "fallback.db")
    try:
        main, resolver = nika_cli._build_routing_provider_graph(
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
    nika_cli._remove_owned_pid(tmp_path)
    assert not pid_file.exists()

    pid_file.write_text("999999", encoding="utf-8")
    nika_cli._remove_owned_pid(tmp_path)
    assert pid_file.read_text(encoding="utf-8") == "999999"


async def test_serve_legacy_eval_provider_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "legacy-home"
    home.mkdir()
    (home / "work").mkdir()
    (home / "personal").mkdir()
    (home / "config.toml").write_text(
        f'[runtime]\nhome_dir = "{home}"\n'
        f'[wiki.work]\nroot_path = "{home / "work"}"\n'
        f'[wiki.personal]\nroot_path = "{home / "personal"}"\n'
        f'[sandbox]\nworkspace_roots = ["{home}"]\n'
        f'[feishu]\ncredentials_source = "recorded"\n'
        f'lark_cli_config = "{home}/missing-lark.json"\n',
        encoding="utf-8",
    )
    legacy_path = home / "eval_provider.json"
    legacy_path.write_text(
        json.dumps(
            {
                "base_url": "http://127.0.0.1:9/v1",
                "api_key": "legacy-secret",
                "model_id": "legacy-model",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(nika_cli, "_probe_cmd_ok", lambda _argv: True)
    monkeypatch.setattr(nika_cli, "_lark_cli_available", lambda: True)
    stop_event = asyncio.Event()

    async def _wait_for_test_stop() -> None:
        await stop_event.wait()

    async def _fake_start(
        self: NikaHttpServer, host: str = "127.0.0.1", port: int = 8787
    ) -> int:
        del self, host
        return port

    monkeypatch.setattr(nika_cli, "_wait_stop_signal", _wait_for_test_stop)
    monkeypatch.setattr(NikaHttpServer, "start", _fake_start)
    schedulers: list[NikaScheduler] = []
    real_scheduler_init = NikaScheduler.__init__

    def _record_scheduler(self: NikaScheduler, deps: SchedulerDeps) -> None:
        real_scheduler_init(self, deps)
        schedulers.append(self)

    monkeypatch.setattr(NikaScheduler, "__init__", _record_scheduler)
    spec = nika_cli._ServeSpec(
        repo=REPO_ROOT,
        db_path=home / "legacy.db",
        cfg_path=legacy_path,
        home_dir=home,
        extensions_dir=home / "extensions",
        host="127.0.0.1",
        port=0,
    )
    serve_task = asyncio.create_task(
        nika_cli._serve_async(
            spec,
            {
                "NIKA_POCKET_BASE_URL": "http://pocket.local",
                "NIKA_POCKET_TOKEN": "pkt_tok",
            },
        )
    )
    try:
        for _ in range(300):
            if schedulers:
                break
            await asyncio.sleep(0.01)
        assert len(schedulers) == 1
        provider = schedulers[0]._deps.provider
        assert not isinstance(provider, RoutingModelProvider)
        assert getattr(provider, "model_id", "") == "legacy-model"
    finally:
        stop_event.set()
        assert await asyncio.wait_for(serve_task, timeout=10.0) == 0
    assert not (home / "nika.pid").exists()


class _RecordingExecBackend:
    def __init__(self, close_error: RuntimeError | None = None) -> None:
        self.commands: list[str] = []
        self.close_calls = 0
        self._close_error = close_error

    async def execute(
        self,
        command: str,
        *,
        cwd: str = "",
        max_seconds: float = 30.0,
        cancel: asyncio.Event | None = None,
        approved: bool = False,
    ) -> sandbox_module.ExecResult:
        del cwd, max_seconds, cancel, approved
        self.commands.append(command)
        return sandbox_module.ExecResult(command, "", 0)

    async def close(self) -> None:
        self.close_calls += 1
        if self._close_error is not None:
            raise self._close_error


async def test_close_all_attempts_every_backend_and_aggregates_failures(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    first = _RecordingExecBackend(RuntimeError("first close failed"))
    second = _RecordingExecBackend(RuntimeError("second close failed"))
    healthy = _RecordingExecBackend()
    manager = SandboxManager(
        SandboxConfig(workspace_roots=(tmp_path,)),
        backends={"first": first, "second": second, "healthy": healthy},
    )
    caplog.set_level(logging.ERROR, logger="nika.sandbox")

    with pytest.raises(ExceptionGroup) as caught:
        await manager.close_all()

    assert [str(exc) for exc in caught.value.exceptions] == [
        "first close failed",
        "second close failed",
    ]
    assert first.close_calls == second.close_calls == healthy.close_calls == 1
    assert "first" in caplog.text and "second" in caplog.text


def _bind_sandbox_identity(runtime: NikaToolRuntime, session_id: str) -> None:
    runtime.bind_session(
        SessionIdentity(
            session_id=session_id,
            task_id=f"task-{session_id}",
            specialist=SpecialistId.CODER,
            kind=TaskKind.INGRESS,
            depth=0,
        )
    )


def test_sandbox_bash_schema_removes_profile_and_approved() -> None:
    properties = sandbox_module.SANDBOX_BASH_SPEC.parameters["properties"]
    assert "profile" not in properties
    assert "approved" not in properties


def test_runtime_approval_grants_exact_wildcard_and_cleanup() -> None:
    runtime = NikaToolRuntime()
    with pytest.raises(ValueError, match="scope"):
        runtime.grant_approval("session", "")
    with pytest.raises(ValueError, match="uses"):
        runtime.grant_approval("session", "git_host_push", uses=0)

    runtime.grant_approval("session", " git_host_push ", uses=2)
    runtime.grant_approval("session", "git_host_push")
    assert runtime.has_approval("session", " git_host_push ")
    assert runtime.consume_approval("session", " git_host_push ")
    assert runtime.consume_approval("session", "git_host_push")
    assert runtime.consume_approval("session", "git_host_push")
    assert not runtime.consume_approval("session", "git_host_push")

    runtime.grant_approval("session", "lark_high_risk")
    runtime.grant_approval("session", " * ")
    assert runtime.consume_approval("session", "lark_high_risk")
    assert runtime.consume_approval("session", "lark_high_risk")
    assert not runtime.has_approval("session", "lark_high_risk")

    runtime.grant_approval("session", "wiki_curate")
    runtime.cleanup_session("session")
    assert not runtime.has_approval("session", "wiki_curate")


async def test_sandbox_bash_rejects_forgery_and_consumes_host_grant(
    tmp_path: Path,
) -> None:
    manager = SandboxManager(SandboxConfig(workspace_roots=(tmp_path,)))
    runtime = NikaToolRuntime()
    register_sandbox_tools(
        runtime, manager, specialist_profiles={"coder": "host_approved"}
    )
    _bind_sandbox_identity(runtime, "coder-session")
    marker = tmp_path / "forged.txt"

    forged = await runtime.invoke_direct(
        "sandbox_bash",
        {"command": f"echo forged > {marker}", "approved": True},
        session_id="coder-session",
    )
    assert forged.is_error and "approved" in forged.content
    assert not marker.exists()

    denied = await runtime.invoke_direct(
        "sandbox_bash", {"command": "echo HOST_OK"}, session_id="coder-session"
    )
    assert denied.is_error and "[NEED_DECISION]" in denied.content
    runtime.grant_approval("coder-session", "host_approved")
    allowed = await runtime.invoke_direct(
        "sandbox_bash", {"command": "echo HOST_OK"}, session_id="coder-session"
    )
    assert not allowed.is_error and "HOST_OK" in allowed.content
    denied_again = await runtime.invoke_direct(
        "sandbox_bash", {"command": "echo HOST_OK"}, session_id="coder-session"
    )
    assert denied_again.is_error and "[NEED_DECISION]" in denied_again.content


async def test_sandbox_bash_uses_only_session_profile_mapping(
    tmp_path: Path,
) -> None:
    mapped = _RecordingExecBackend()
    caller_selected = _RecordingExecBackend()
    manager = SandboxManager(
        SandboxConfig(workspace_roots=(tmp_path,)),
        backends={"mapped": mapped, "caller": caller_selected},
    )
    runtime = NikaToolRuntime()
    register_sandbox_tools(
        runtime, manager, specialist_profiles={"coder": "mapped"}
    )
    _bind_sandbox_identity(runtime, "coder-session")

    overridden = await runtime.invoke_direct(
        "sandbox_bash",
        {"command": "echo stolen", "profile": "caller"},
        session_id="coder-session",
    )
    assert overridden.is_error
    assert mapped.commands == []
    assert caller_selected.commands == []

    runtime.grant_approval("coder-session", "host_approved")
    resolved = await runtime.invoke_direct(
        "sandbox_bash", {"command": "echo mapped"}, session_id="coder-session"
    )
    assert not resolved.is_error
    assert mapped.commands == ["echo mapped"]
    assert caller_selected.commands == []
    assert runtime.has_approval("coder-session", "host_approved")


async def test_git_host_push_rejects_forgery_and_consumes_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Sequence[str]] = []

    async def _fake_run(
        argv: Sequence[str], **_kwargs: Any
    ) -> sandbox_module.ExecResult:
        calls.append(argv)
        return sandbox_module.ExecResult("pushed", "", 0)

    monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
    runtime = NikaToolRuntime()
    register_sandbox_tools(
        runtime,
        SandboxManager(SandboxConfig(workspace_roots=(tmp_path,))),
    )

    forged = await runtime.invoke_direct(
        "git_host_push", {"repo_path": str(tmp_path), "approved": True}
    )
    assert forged.is_error and "approved" in forged.content
    assert calls == []
    denied = await runtime.invoke_direct(
        "git_host_push", {"repo_path": str(tmp_path)}
    )
    assert denied.is_error and "[NEED_DECISION]" in denied.content
    assert calls == []

    runtime.grant_approval("direct", "git_host_push")
    allowed = await runtime.invoke_direct(
        "git_host_push", {"repo_path": str(tmp_path)}
    )
    assert not allowed.is_error
    assert len(calls) == 1
    denied_again = await runtime.invoke_direct(
        "git_host_push", {"repo_path": str(tmp_path)}
    )
    assert denied_again.is_error and "[NEED_DECISION]" in denied_again.content
    assert len(calls) == 1


async def test_git_host_push_rejects_empty_workspace_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Sequence[str]] = []

    async def _fake_run(
        argv: Sequence[str], **_kwargs: Any
    ) -> sandbox_module.ExecResult:
        calls.append(argv)
        return sandbox_module.ExecResult("", "", 0)

    monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
    runtime = NikaToolRuntime()
    register_sandbox_tools(runtime, SandboxManager(SandboxConfig()))
    runtime.grant_approval("direct", "git_host_push")
    result = await runtime.invoke_direct(
        "git_host_push",
        {"repo_path": str(tmp_path)},
    )
    assert result.is_error
    assert calls == []
    assert runtime.has_approval("direct", "git_host_push")


@pytest.mark.parametrize(
    ("remote", "branch"),
    [
        ("-o", "HEAD"),
        ("bad remote", "HEAD"),
        ("origin", "--upload-pack=touch /tmp/pwned"),
        ("origin", "bad..branch"),
        ("origin", "bad branch"),
    ],
)
async def test_git_host_push_rejects_invalid_remote_and_ref(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    remote: str,
    branch: str,
) -> None:
    calls: list[Sequence[str]] = []

    async def _fake_run(
        argv: Sequence[str], **_kwargs: Any
    ) -> sandbox_module.ExecResult:
        calls.append(argv)
        return sandbox_module.ExecResult("", "", 0)

    monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
    runtime = NikaToolRuntime()
    register_sandbox_tools(
        runtime,
        SandboxManager(SandboxConfig(workspace_roots=(tmp_path,))),
    )
    runtime.grant_approval("direct", "git_host_push")
    result = await runtime.invoke_direct(
        "git_host_push",
        {
            "repo_path": str(tmp_path),
            "remote": remote,
            "branch": branch,
        },
    )
    assert result.is_error
    assert calls == []
    assert runtime.has_approval("direct", "git_host_push")


async def test_git_host_push_invalid_path_preserves_grant(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = NikaToolRuntime()
    register_sandbox_tools(
        runtime,
        SandboxManager(SandboxConfig(workspace_roots=(workspace,))),
    )
    runtime.grant_approval("direct", "git_host_push")

    result = await runtime.invoke_direct(
        "git_host_push", {"repo_path": str(tmp_path)}
    )
    assert result.is_error
    assert runtime.has_approval("direct", "git_host_push")


async def test_git_host_push_hardens_argv_and_sanitizes_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Sequence[str], dict[str, Any]]] = []

    async def _fake_run(
        argv: Sequence[str], **kwargs: Any
    ) -> sandbox_module.ExecResult:
        calls.append((argv, dict(kwargs)))
        return sandbox_module.ExecResult("pushed", "", 0)

    monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "must-not-leak")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/nika-test-agent.sock")
    runtime = NikaToolRuntime()
    register_sandbox_tools(
        runtime,
        SandboxManager(SandboxConfig(workspace_roots=(tmp_path,))),
    )
    runtime.grant_approval("direct", "git_host_push")
    result = await runtime.invoke_direct(
        "git_host_push",
        {
            "repo_path": str(tmp_path),
            "remote": "origin",
            "branch": "feature/hardened",
        },
    )
    assert not result.is_error
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert list(argv) == [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "push",
        "--no-verify",
        "--",
        "origin",
        "feature/hardened",
    ]
    assert "env" in kwargs
    env = kwargs["env"]
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["SSH_AUTH_SOCK"] == "/tmp/nika-test-agent.sock"
    assert "AWS_SECRET_ACCESS_KEY" not in env


async def test_persistent_docker_revalidates_mounts_and_sets_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    real_validate = sandbox_module.validate_bind_mounts
    validations: list[None] = []
    commands: list[list[str]] = []

    def _spy_validate(*args: Any, **kwargs: Any) -> None:
        validations.append(None)
        real_validate(*args, **kwargs)

    async def _fake_run(
        argv: Sequence[str], **_kwargs: Any
    ) -> sandbox_module.ExecResult:
        commands.append(list(argv))
        return sandbox_module.ExecResult("", "", 0)

    async def _not_running() -> bool:
        return False

    monkeypatch.setattr(sandbox_module, "validate_bind_mounts", _spy_validate)
    monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
    backend = DockerPersistentBackend(
        profile_name="coder",
        image="image:test",
        mounts=[BindMountSpec(workspace, "/workspace")],
        home_root=tmp_path,
    )
    monkeypatch.setattr(backend, "_is_running", _not_running)
    validations.clear()
    await backend.ensure_started()
    assert len(validations) == 1
    run_cmd = next(cmd for cmd in commands if cmd[:2] == ["docker", "run"])
    assert "--memory=1g" in run_cmd
    assert "--cpus=2" in run_cmd


async def test_ephemeral_docker_revalidates_mounts_and_sets_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    real_validate = sandbox_module.validate_bind_mounts
    validations: list[None] = []
    commands: list[list[str]] = []

    def _spy_validate(*args: Any, **kwargs: Any) -> None:
        validations.append(None)
        real_validate(*args, **kwargs)

    async def _fake_run(
        argv: Sequence[str], **_kwargs: Any
    ) -> sandbox_module.ExecResult:
        commands.append(list(argv))
        return sandbox_module.ExecResult("", "", 0)

    monkeypatch.setattr(sandbox_module, "validate_bind_mounts", _spy_validate)
    monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
    backend = DockerEphemeralBackend(
        image="image:test",
        mounts=[BindMountSpec(workspace, "/workspace")],
        home_root=tmp_path,
    )
    validations.clear()
    result = await backend.execute("echo ok")
    assert result.returncode == 0
    assert len(validations) == 1
    assert len(commands) == 2
    assert "--memory=1g" in commands[0]
    assert "--cpus=2" in commands[0]
    assert "--name" in commands[0]
    container_name = commands[0][commands[0].index("--name") + 1]
    assert commands[1] == ["docker", "rm", "-f", container_name]


def test_sandbox_manager_from_config_builds_docker_profiles(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    attachments = tmp_path / "attachments"
    scratch = tmp_path / "scratch"
    workspace.mkdir()
    attachments.mkdir()
    scratch.mkdir()
    config = SandboxConfig(
        workspace_roots=(workspace,),
        scratch_root=scratch,
        profiles={
            "coder": SandboxProfileConfig(
                name="coder",
                backend="docker_persistent",
                mounts=("workspace_roots:rw", "attachments:ro"),
            ),
            "poc": SandboxProfileConfig(
                name="poc",
                backend="docker_ephemeral",
                mounts=("scratch:rw",),
            ),
        },
    )
    manager = SandboxManager.from_config(
        config, attachments_dir=attachments, home_root=tmp_path
    )
    persistent = manager.get("coder")
    ephemeral = manager.get("poc")
    assert isinstance(persistent, DockerPersistentBackend)
    assert isinstance(ephemeral, DockerEphemeralBackend)
    assert [
        (mount.container_path, mount.read_only)
        for mount in persistent._mounts
    ] == [("/workspace", False), ("/attachments", True)]
    assert [mount.host_path for mount in ephemeral._mounts] == [scratch]


async def test_run_subproc_caps_stdout_and_stderr_at_64_kib() -> None:
    result = await sandbox_module._run_subproc(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.write('x' * 70000); "
            "sys.stderr.write('e' * 70000)",
        ]
    )
    assert result.returncode == 0
    assert len(result.stdout) == 64 * 1024
    assert len(result.stderr) == 64 * 1024


async def test_run_subproc_timeout_kills_entire_process_group() -> None:
    started = time.monotonic()
    result = await sandbox_module._run_subproc(
        ["/bin/sh", "-c", "sleep 0.8 & wait"], max_seconds=0.05
    )
    elapsed = time.monotonic() - started
    assert result.timed_out
    assert elapsed < 0.6


async def test_run_subproc_cancel_kills_entire_process_group() -> None:
    cancel = asyncio.Event()
    task = asyncio.create_task(
        sandbox_module._run_subproc(
            ["/bin/sh", "-c", "sleep 0.8 & wait"],
            max_seconds=5.0,
            cancel=cancel,
        )
    )
    await asyncio.sleep(0.05)
    started = time.monotonic()
    cancel.set()
    result = await task
    elapsed = time.monotonic() - started
    assert result.cancelled
    assert elapsed < 0.6


def test_workspace_sanitize_env_strips_extended_secret_patterns() -> None:
    clean = workspace_module._sanitize_env(
        {
            "PATH": "/usr/bin:/bin",
            "KEEP": "safe",
            "AWS_REGION": "us-east-1",
            "AWS_SECRET_ACCESS_KEY": "secret",
            "SSH_AUTH_SOCK": "/tmp/agent.sock",
            "GITHUB_TOKEN": "secret",
            "GH_TOKEN": "secret",
            "SERVICE_CREDENTIAL_FILE": "secret",
            "SERVICE_KEY": "secret",
            "SESSION_COOKIE": "secret",
            "SERVICE_PRIVATE": "secret",
        }
    )
    assert clean == {"PATH": "/usr/bin:/bin", "KEEP": "safe"}


def test_workspace_grep_skips_files_over_two_mib(tmp_path: Path) -> None:
    oversized = tmp_path / "oversized.txt"
    oversized.write_bytes(b"x" * (2 * 1024 * 1024) + b"needle")
    result = workspace_module._run_grep_sync(tmp_path, "needle")
    assert result.content == "No matches for pattern: needle"


def test_workspace_grep_stops_reading_after_sixty_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.txt").write_text(
        "".join(f"needle {index}\n" for index in range(70)), encoding="utf-8"
    )
    (tmp_path / "b.txt").write_text("needle later\n", encoding="utf-8")
    original = workspace_module._grep_single_file
    scanned: list[str] = []

    def _spy_grep(
        file_path: Path, rx: re.Pattern[str], *args: Any
    ) -> list[str]:
        scanned.append(file_path.name)
        return original(file_path, rx, *args)

    monkeypatch.setattr(workspace_module, "_grep_single_file", _spy_grep)
    result = workspace_module._run_grep_sync(tmp_path, "needle")
    assert scanned == ["a.txt"]
    assert len(result.content.splitlines()) == 60


async def test_workspace_bash_avoids_unbounded_communicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _forbid_communicate(
        _self: asyncio.subprocess.Process,
    ) -> tuple[bytes, bytes]:
        raise AssertionError("unbounded communicate() was used")

    monkeypatch.setattr(
        asyncio.subprocess.Process, "communicate", _forbid_communicate
    )
    limit = workspace_module._BashLimit(cancel=asyncio.Event(), timeout=5.0)
    result = await workspace_module._run_bash_command(
        f"{sys.executable} -c \"import sys; "
        "sys.stdout.write('x' * 70000); sys.stderr.write('e' * 70000)\"",
        tmp_path,
        {"PATH": os.environ["PATH"]},
        limit,
    )
    assert isinstance(result, Completed)
    assert not result.is_error
    assert len(result.content) == 64_000


async def test_workspace_bash_kills_process_group_on_outer_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_killpg = os.killpg
    killed: list[tuple[int, int]] = []

    def _spy_killpg(pgid: int, sig: int) -> None:
        killed.append((pgid, sig))
        real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", _spy_killpg)
    limit = workspace_module._BashLimit(cancel=asyncio.Event(), timeout=30.0)
    task = asyncio.create_task(
        workspace_module._run_bash_command(
            "sleep 0.8 & wait",
            tmp_path,
            {"PATH": os.environ["PATH"]},
            limit,
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.85)
    assert len(killed) == 1


async def test_yomi_bind_runtime_logs_fail_open_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    engine = YomiExtensionEngine(tmp_path / "extensions")

    async def _fake_pre_tool(*_args: Any, **_kwargs: Any) -> Any:
        return extensions_module.HookResult(
            allowed=True, warnings=("crash warning",)
        )

    monkeypatch.setattr(engine, "run_pre_tool_use", _fake_pre_tool)
    runtime = NikaToolRuntime()
    engine.bind_runtime(runtime)
    hook = runtime._pre_tool_hook
    assert hook is not None
    caplog.set_level(logging.WARNING, logger="nika.extensions")
    allowed, _ = await hook("demo", {}, "session", "main")
    assert allowed
    assert "crash warning" in caplog.text


def test_yomi_discovery_skips_only_malformed_tool(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tools = tmp_path / "extensions" / "tools"
    bad = tools / "bad"
    good = tools / "good"
    bad.mkdir(parents=True)
    good.mkdir(parents=True)
    (bad / "tool.json").write_text("{broken", encoding="utf-8")
    (good / "tool.json").write_text(
        json.dumps({"name": "good", "parameters": {"type": "object"}}),
        encoding="utf-8",
    )
    for entry in (bad, good):
        runner = entry / "run"
        runner.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        runner.chmod(0o755)
    engine = YomiExtensionEngine(tmp_path / "extensions")
    caplog.set_level(logging.WARNING, logger="nika.extensions")
    discovered = engine.discover_tools_sync()
    assert [spec.name for spec, _ in discovered] == ["good"]
    assert "bad" in caplog.text


async def test_yomi_dynamic_tool_combines_stdout_and_stderr(
    tmp_path: Path,
) -> None:
    tool = tmp_path / "extensions" / "tools" / "dual"
    tool.mkdir(parents=True)
    (tool / "tool.json").write_text(
        json.dumps({"name": "dual", "parameters": {"type": "object"}}),
        encoding="utf-8",
    )
    runner = tool / "run"
    runner.write_text(
        "#!/bin/sh\necho visible-out\necho visible-err >&2\nexit 1\n",
        encoding="utf-8",
    )
    runner.chmod(0o755)
    runtime = NikaToolRuntime()
    engine = YomiExtensionEngine(tmp_path / "extensions")
    assert engine.register_dynamic_tools(runtime) == ["dual"]
    result = await runtime.invoke_direct("dual", {})
    assert result.is_error
    assert "visible-out" in result.content
    assert "visible-err" in result.content
    assert "[stderr]" in result.content


async def test_yomi_hook_timeout_kills_group_with_bounded_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_killpg = os.killpg
    killed: list[tuple[int, int]] = []

    def _spy_killpg(pgid: int, sig: int) -> None:
        killed.append((pgid, sig))
        real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", _spy_killpg)
    script = tmp_path / "slow.sh"
    script.write_text("#!/bin/sh\nsleep 0.8 &\nwait\n", encoding="utf-8")
    script.chmod(0o755)
    started = time.monotonic()
    rc, _, _, timed_out = await extensions_module._exec_hook_script(
        script, b"", 0.05
    )
    elapsed = time.monotonic() - started
    assert timed_out
    assert rc is None
    assert elapsed < 0.6
    assert len(killed) == 1


def test_workspace_grep_skips_vanished_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "missing.txt"
    good = tmp_path / "good.txt"
    good.write_text("needle survives\n", encoding="utf-8")
    monkeypatch.setattr(
        workspace_module,
        "_collect_grep_files",
        lambda _target: [missing, good],
    )
    result = workspace_module._run_grep_sync(tmp_path, "needle")
    assert str(good) in result.content


def test_workspace_grep_skips_file_read_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = tmp_path / "bad.txt"
    good = tmp_path / "good.txt"
    bad.write_text("unreadable\n", encoding="utf-8")
    good.write_text("needle survives\n", encoding="utf-8")
    monkeypatch.setattr(
        workspace_module,
        "_collect_grep_files",
        lambda _target: [bad, good],
    )
    original = workspace_module._grep_single_file

    def _skip_bad_read(
        file_path: Path, rx: re.Pattern[str], *args: Any
    ) -> list[str]:
        if file_path == bad:
            raise OSError("simulated unreadable file")
        return original(file_path, rx, *args)

    monkeypatch.setattr(workspace_module, "_grep_single_file", _skip_bad_read)
    result = workspace_module._run_grep_sync(tmp_path, "needle")
    assert str(good) in result.content


def test_sandbox_manager_disambiguates_duplicate_workspace_mount_names(
    tmp_path: Path,
) -> None:
    roots = tuple(tmp_path / parent / "app" for parent in ("a", "b", "c"))
    config = SandboxConfig(
        workspace_roots=roots,
        profiles={
            "duplicate": SandboxProfileConfig(
                name="duplicate",
                backend="docker_persistent",
                mounts=("workspace_roots:rw",),
            )
        },
    )
    manager = SandboxManager.from_config(config, home_root=tmp_path)
    backend = manager.get("duplicate")
    assert isinstance(backend, DockerPersistentBackend)
    assert [mount.container_path for mount in backend._mounts] == [
        "/workspace",
        "/workspace/1-app",
        "/workspace/2-app",
    ]


def test_target_only_mcp_entry_is_skipped_with_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = tmp_path / "mcp.toml"
    config.write_text(
        '[mcp.linear]\ntarget = "https://mcp.linear.example/sse"\n',
        encoding="utf-8",
    )
    cfg = load_nika_config(config)
    caplog.set_level(logging.WARNING, logger="nika.mcp_bridge")
    assert build_nextloop_mcp_configs(
        cfg.mcp_servers, allowed_names=("linear",)
    ) == ()
    assert "target-only MCP entry 'linear'" in caplog.text


def test_yomi_discovery_skips_invalid_schema_and_empty_tool_name(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tools = tmp_path / "extensions" / "tools"
    manifests = {
        "bad_schema": {
            "name": "bad_schema",
            "parameters": {"type": "object", "required": "not-an-array"},
        },
        "empty_name": {"name": "  ", "parameters": {"type": "object"}},
        "good": {"name": "good", "parameters": {"type": "object"}},
    }
    for directory, manifest in manifests.items():
        entry = tools / directory
        entry.mkdir(parents=True)
        (entry / "tool.json").write_text(json.dumps(manifest), encoding="utf-8")
        runner = entry / "run"
        runner.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        runner.chmod(0o755)
    engine = YomiExtensionEngine(tmp_path / "extensions")
    caplog.set_level(logging.WARNING, logger="nika.extensions")
    discovered = engine.discover_tools_sync()
    assert [spec.name for spec, _ in discovered] == ["good"]
    assert "bad_schema" in caplog.text
    assert "empty_name" in caplog.text


class _ManagedRuntimeDouble:
    def __init__(
        self, *tool_names: str, add_on_start: bool = False
    ) -> None:
        self._tool_names = list(tool_names)
        self._add_on_start = add_on_start
        self.catalog_calls = 0
        self.closed = 0
        self.executed: list[str] = []

    def catalog(self) -> Sequence[ToolSpec]:
        self.catalog_calls += 1
        return tuple(
            ToolSpec(
                name=name,
                description=name,
                parameters={"type": "object", "properties": {}},
            )
            for name in self._tool_names
        )

    async def start(self) -> None:
        if self._add_on_start:
            self._tool_names.append("managed_tool")

    async def close(self) -> None:
        self.closed += 1

    async def execute(
        self,
        call: ToolCall,
        arguments: Mapping[str, Any],
        *,
        session_id: str,
        turn: int,
        step: int,
        cancel: asyncio.Event,
    ) -> Completed:
        del arguments, session_id, turn, step, cancel
        self.executed.append(call.name)
        return Completed(f"managed:{call.name}")


def _routing_identity() -> SessionIdentity:
    return SessionIdentity(
        session_id="routing_session",
        task_id="routing_task",
        specialist=SpecialistId.MAIN,
        kind=TaskKind.INGRESS,
    )


async def test_outermost_runtime_rebuilds_once_then_dispatches_o1() -> None:
    parent = NikaToolRuntime()
    inner = NikaToolRuntime()

    async def _ok(_args: Mapping[str, Any], _ctx: Any) -> Completed:
        return Completed("inner")

    inner.register(
        ToolSpec(
            name="inner_tool",
            description="inner",
            parameters={"type": "object", "properties": {}},
        ),
        _ok,
    )
    managed = _ManagedRuntimeDouble(add_on_start=True)
    outer = parent.wrap_outermost(
        inner, _routing_identity(), managed_runtimes=(cast(Any, managed),)
    )
    await outer.start()
    assert {spec.name for spec in outer.catalog()} == {
        "inner_tool",
        "managed_tool",
    }
    catalog_calls = managed.catalog_calls
    call = ToolCall(
        call_id="call_managed",
        name="managed_tool",
        arguments="{}",
        operation_id="op_managed",
    )
    validated, issues = outer.validate([call])
    assert not issues and len(validated) == 1
    outcome = await outer.execute(
        call,
        {},
        session_id="routing_session",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert isinstance(outcome, Completed)
    assert outcome.content == "managed:managed_tool"
    assert managed.executed == ["managed_tool"]
    assert managed.catalog_calls == catalog_calls
    await outer.close()
    assert managed.closed == 1


async def test_outermost_runtime_rejects_duplicate_tool_names() -> None:
    parent = NikaToolRuntime()
    inner = NikaToolRuntime()

    async def _ok(_args: Mapping[str, Any], _ctx: Any) -> Completed:
        return Completed("ok")

    inner.register(
        ToolSpec(
            name="duplicate",
            description="duplicate",
            parameters={"type": "object", "properties": {}},
        ),
        _ok,
    )
    with pytest.raises(ValueError, match="Duplicate tool name 'duplicate'"):
        parent.wrap_outermost(
            inner,
            _routing_identity(),
            managed_runtimes=(cast(Any, _ManagedRuntimeDouble("duplicate")),),
        )


class _DreamingMaintenanceDouble:
    def __init__(self) -> None:
        self.catchup_calls: list[int] = []
        self.run_calls: list[str | None] = []

    async def run_if_catchup_due(
        self, *, now: datetime, max_age_hours: int
    ) -> None:
        del now
        self.catchup_calls.append(max_age_hours)
        return None

    async def run_once(self, *, now_iso: str | None = None) -> None:
        self.run_calls.append(now_iso)
        return None


def _write_maintenance_config(
    path: Path, home: Path, *, nightly: str, idle_seconds: int
) -> None:
    path.write_text(
        f'[runtime]\nhome_dir = "{home}"\n'
        "[dreaming]\n"
        f'nightly_time = "{nightly}"\n'
        f"idle_trigger_seconds = {idle_seconds}\n"
        "catchup_max_age_hours = 24\n",
        encoding="utf-8",
    )


async def _seed_undreamed_thread(ledger: NikaLedger, key: str) -> None:
    decision = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=f"web:{key}",
            source="web",
            thread_key=f"web:{key}",
            prompt="maintenance",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert decision.task is not None
    await ledger.settle_delivered(decision.task.task_id, "fm_maint", "Done")


async def test_serve_maintenance_prunes_purges_and_triggers_dreaming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "maintenance"
    home.mkdir()
    now = datetime.now(UTC)
    config_path = home / "config.toml"
    _write_maintenance_config(
        config_path, home, nightly=now.strftime("%H:%M"), idle_seconds=999999
    )
    cfg = load_nika_config(config_path)
    ledger = NikaLedger(home / "maintenance.db")
    store = SQLiteEventStore(str(home / "maintenance.db"))
    dreamer = _DreamingMaintenanceDouble()
    prune_calls: list[int] = []
    purge_calls: list[int] = []

    def _prune(_self: Any) -> int:
        prune_calls.append(1)
        return 0

    async def _purge(
        _ledger: Any,
        _store: Any,
        _attachments: Any,
        *,
        retention_days: int,
    ) -> list[str]:
        purge_calls.append(retention_days)
        return []

    monkeypatch.setattr(AttachmentStore, "prune_expired", _prune)
    monkeypatch.setattr(nika_cli, "purge_eligible_threads", _purge)
    try:
        await _seed_undreamed_thread(ledger, "nightly")
        maintenance = nika_cli._ServeMaintenance(
            cfg=cfg,
            ledger=ledger,
            store=store,
            attachments=AttachmentStore(home / "attachments"),
            dreaming=cast(Any, dreamer),
        )
        await maintenance.poll(now=now)
        await maintenance.poll(now=now)
        assert dreamer.run_calls == [now.isoformat()]
        assert dreamer.catchup_calls == [24, 24]
        assert prune_calls == [1]
        assert purge_calls == [30]

        await maintenance.poll(now=now + timedelta(hours=1))
        assert prune_calls == [1, 1]
        assert purge_calls == [30, 30]

        idle_config = home / "idle.toml"
        _write_maintenance_config(
            idle_config,
            home,
            nightly=(now + timedelta(hours=2)).strftime("%H:%M"),
            idle_seconds=0,
        )
        idle_dreamer = _DreamingMaintenanceDouble()
        idle_maintenance = nika_cli._ServeMaintenance(
            cfg=load_nika_config(idle_config),
            ledger=ledger,
            store=store,
            attachments=AttachmentStore(home / "attachments"),
            dreaming=cast(Any, idle_dreamer),
        )
        idle_now = now + timedelta(seconds=1)
        await idle_maintenance.poll(now=idle_now)
        assert idle_dreamer.run_calls == [idle_now.isoformat()]
    finally:
        store.close()
        await ledger.close()


def _set_thread_updated(ledger: NikaLedger, key: str, value: str) -> None:
    with ledger._write_tx() as conn:
        conn.execute(
            "UPDATE threads SET updated_at = ? WHERE thread_key = ?",
            (value, f"web:{key}"),
        )


async def test_idle_dreaming_waits_for_newest_undreamed_thread(
    tmp_path: Path,
) -> None:
    home = tmp_path / "idle-newest"
    home.mkdir()
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    config = home / "config.toml"
    _write_maintenance_config(
        config, home, nightly="23:59", idle_seconds=300
    )
    ledger = NikaLedger(home / "idle.db")
    store = SQLiteEventStore(str(home / "idle.db"))
    dreamer = _DreamingMaintenanceDouble()
    try:
        await _seed_undreamed_thread(ledger, "old")
        await _seed_undreamed_thread(ledger, "fresh")
        _set_thread_updated(ledger, "old", "2026-11-29T10:00:00+00:00")
        _set_thread_updated(ledger, "fresh", "2026-11-29T11:59:55+00:00")
        maintenance = nika_cli._ServeMaintenance(
            cfg=load_nika_config(config),
            ledger=ledger,
            store=store,
            attachments=AttachmentStore(home / "attachments"),
            dreaming=cast(Any, dreamer),
        )
        await maintenance.poll(now=now)
        assert dreamer.run_calls == []

        _set_thread_updated(ledger, "fresh", "2026-11-29T11:00:00+00:00")
        later = now + timedelta(seconds=31)
        await maintenance.poll(now=later)
        assert dreamer.run_calls == [later.isoformat()]
    finally:
        store.close()
        await ledger.close()


async def test_nightly_dreaming_runs_once_when_poll_crosses_boundary(
    tmp_path: Path,
) -> None:
    home = tmp_path / "nightly-crossing"
    home.mkdir()
    config = home / "config.toml"
    _write_maintenance_config(
        config, home, nightly="03:00", idle_seconds=999999
    )
    ledger = NikaLedger(home / "nightly.db")
    store = SQLiteEventStore(str(home / "nightly.db"))
    dreamer = _DreamingMaintenanceDouble()
    try:
        await _seed_undreamed_thread(ledger, "crossing")
        maintenance = nika_cli._ServeMaintenance(
            cfg=load_nika_config(config),
            ledger=ledger,
            store=store,
            attachments=AttachmentStore(home / "attachments"),
            dreaming=cast(Any, dreamer),
        )
        await maintenance.poll(
            now=datetime(2026, 11, 29, 2, 59, 59, tzinfo=UTC)
        )
        assert dreamer.run_calls == []
        crossed = datetime(2026, 11, 29, 3, 0, 1, tzinfo=UTC)
        await maintenance.poll(now=crossed)
        assert dreamer.run_calls == [crossed.isoformat()]
        await maintenance.poll(now=crossed + timedelta(seconds=30))
        assert dreamer.run_calls == [crossed.isoformat()]
    finally:
        store.close()
        await ledger.close()


async def test_dreaming_engine_uses_alias_and_wiki_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "dreaming"
    memory = home / "memory"
    memory.mkdir(parents=True)
    config_path = home / "config.toml"
    config_path.write_text(
        f'[runtime]\nhome_dir = "{home}"\nmemory_dir = "{memory}"\n'
        "[providers.primary]\n"
        'protocol = "openai"\nbase_url = "http://127.0.0.1:9/v1"\n'
        'api_key_env = "DREAM_TEST_KEY"\n'
        "[providers.secondary]\n"
        'protocol = "openai"\nbase_url = "http://127.0.0.1:9/v1"\n'
        'api_key_env = "DREAM_SECONDARY_KEY"\n'
        "[models.fast]\nprovider = \"primary\"\nmodel_id = \"fast\"\n"
        "[models.dreaming]\n"
        'provider = "secondary"\nmodel_id = "long-context"\n'
        f'[wiki.personal]\nroot_path = "{home}/wiki"\n',
        encoding="utf-8",
    )
    cfg = load_nika_config(config_path)
    ledger = NikaLedger(home / "dreaming.db")
    store = SQLiteEventStore(str(home / "dreaming.db"))
    main, _resolver = nika_cli._build_routing_provider_graph(
        cfg,
        {"DREAM_TEST_KEY": "secret", "DREAM_SECONDARY_KEY": "secret"},
        ledger,
    )
    missing: RoutingModelProvider | None = None
    captured: dict[str, Any] = {}

    def _capture_analyzer(provider: Any) -> Any:
        captured["provider"] = provider

        async def _analyze(_text: str) -> Any:
            raise AssertionError("analyzer must not run during wiring")

        return _analyze

    def _capture_engine(**kwargs: Any) -> Any:
        captured["engine"] = kwargs
        return object()

    monkeypatch.setattr(nika_cli, "make_model_analyzer", _capture_analyzer)
    monkeypatch.setattr(nika_cli, "DreamingEngine", _capture_engine)
    try:
        wiki = WikiRegistry(cfg.wikis)
        result = nika_cli._build_dreaming_engine(
            cfg=cfg,
            ledger=ledger,
            store=store,
            memory_dir=memory,
            wiki_registry=wiki,
            main_routing=main,
            fallback_provider=main,
        )
        assert result is not None
        assert captured["provider"]._model_alias == "dreaming"
        assert captured["provider"]._specialist == "dreaming"
        assert captured["engine"]["memory_dir"] == memory
        assert captured["engine"]["wiki_registry"] is wiki

        missing, _ = nika_cli._build_routing_provider_graph(
            cfg, {"DREAM_TEST_KEY": "secret"}, ledger
        )
        assert missing.has_usable_backend()
        captured.clear()
        fallback = nika_cli._build_dreaming_engine(
            cfg=cfg,
            ledger=ledger,
            store=store,
            memory_dir=memory,
            wiki_registry=wiki,
            main_routing=missing,
            fallback_provider=missing,
        )
        assert fallback is not None
        assert captured["provider"] is missing
    finally:
        if missing is not None:
            await missing.close()
        await main.close()
        store.close()
        await ledger.close()


def test_eval_and_verify_paths_are_portable() -> None:
    eval_source = (REPO_ROOT / "src/nika/eval_suites_s3.py").read_text(
        encoding="utf-8"
    )
    verify_source = (REPO_ROOT / "scripts/verify.sh").read_text(
        encoding="utf-8"
    )
    assert "/Users/user/" not in eval_source
    assert "/Users/user/" not in verify_source
    assert "Path(sys.executable).parent" in eval_source
    assert '[sys.executable, "-m", "pytest", "-q"]' in eval_source
    assert "command -v bits" in verify_source
    assert "nextloop.__file__" in verify_source
    assert "NIKA_VENV_BIN" in verify_source
    assert "BITS_BIN" in verify_source
    subprocess.run(
        ["bash", "-n", str(REPO_ROOT / "scripts/verify.sh")], check=True
    )
