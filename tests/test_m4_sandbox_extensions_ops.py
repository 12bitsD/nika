"""M4 Verifier: Real Colima container red-team isolation + auto-recovery,
Yomi hooks (chmod ±x veto & fail-open) + dynamic tools, MCP allowlist, CLI/Ops.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
from nextloop import (
    Completed,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
    new_id,
)

from nika.auth import SingleUserAuth
from nika.cli import run_cli
from nika.config import SandboxConfig, load_nika_config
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
from nika.mcp_bridge import build_nextloop_mcp_configs
from nika.sandbox import (
    BindMountSpec,
    DockerEphemeralBackend,
    DockerPersistentBackend,
    SandboxManager,
    register_sandbox_tools,
    validate_bind_mounts,
)
from nika.tools import NikaToolRuntime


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
        if manager is not None:
            await manager.close_all()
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
