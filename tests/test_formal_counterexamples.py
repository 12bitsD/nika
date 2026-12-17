"""Regression invariants for the four formal-verification counterexamples."""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
from nextloop import Completed, ToolCall

from nika.config import (
    WikiRepoConfig,
    WorkspaceConfig,
    load_nika_config,
)
from nika.contracts import SessionIdentity, SpecialistId, TaskKind
from nika.core.tools import NikaToolRuntime
from nika.daemon.assembly import _assemble_serve_tool_runtime
from nika.eval.fixtures import InMemoryFeishuDocStore
from nika.memory import memory_store as ms
from nika.runtime.team_ops import register_team_ops
from nika.tool_compact import CompactToolRuntime
from nika.workspace.extensions import FilesystemExtensionEngine
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools
from tests.support import build_ledger_store

REPO_ROOT = Path(__file__).resolve().parents[1]
LEGACY_BAK = "MEMORY.md.pre-l0.bak"


def test_b9_legacy_memory_backed_up_before_overwrite(tmp_path: Path) -> None:
    mem = tmp_path / "memory"
    ms.apply_ops(
        mem,
        "user_profile",
        [
            {
                "op": "ADD",
                "kind": "preference",
                "scope": "global",
                "text": "TOK_LEGACY_ATOM 全局偏好",
            }
        ],
    )
    legacy_bytes = "旧版自由手写记忆 LEGACY_BYTES_中文\n- 手写项一\n".encode()
    mem_md = mem / "MEMORY.md"
    mem_md.write_bytes(legacy_bytes)
    ms.render_l0(mem, specialist="main", write=True)
    bak = mem / LEGACY_BAK
    assert bak.is_file(), "legacy MEMORY.md must be backed up before overwrite"
    assert bak.read_bytes() == legacy_bytes
    assert "TOK_LEGACY_ATOM" in mem_md.read_text(encoding="utf-8")


def test_b9_existing_legacy_backup_is_not_overwritten(tmp_path: Path) -> None:
    mem = tmp_path / "memory"
    ms.apply_ops(
        mem,
        "user_profile",
        [
            {
                "op": "ADD",
                "kind": "preference",
                "scope": "global",
                "text": "TOK_LEGACY_ATOM_TWO",
            }
        ],
    )
    bak = mem / LEGACY_BAK
    original_bak = "最早备份_BACKUP_KEEP\n".encode()
    bak.write_bytes(original_bak)
    (mem / "MEMORY.md").write_bytes(
        "后续 legacy 手写 LEGACY_SECOND\n".encode()
    )
    ms.render_l0(mem, specialist="main", write=True)
    assert bak.read_bytes() == original_bak


def test_b10_fact_kind_redlines_survive_tight_budget(tmp_path: Path) -> None:
    red_len = 350
    red_base = (
        "严禁将生产密钥或 token 写入日志与外部群聊，禁止未授权删除数据。"
        + ("红线补充条款说明。" * (red_len // 9))
    )
    assert ms._is_security_redline(red_base)
    for bgt in (2200, 2400, 2600, 3000):
        for kind in ("lesson", "fact"):
            mem = tmp_path / f"m_{kind}_{bgt}"
            wfs = [
                {
                    "op": "ADD",
                    "kind": "preference",
                    "scope": "global",
                    "text": (
                        f"工作流W{k}：换卡时 cron 保留，Draft PR 正文需附速览表与"
                        "Closes #123。" + "补充格式约束与说明文字。" * 4
                    ),
                }
                for k in range(20)
            ]
            ms.apply_ops(mem, "collab_workflow", wfs)
            ms.apply_ops(
                mem,
                "security_redlines",
                [
                    {
                        "op": "ADD",
                        "kind": kind,
                        "scope": "global",
                        "text": red_base,
                    }
                ],
            )
            out = ms.render_l0(
                mem, specialist="main", max_bytes=bgt, write=False
            )
            assert red_base in out, (bgt, kind)


def _serve_runtime(tmp_path: Path) -> tuple[NikaToolRuntime, Any, Any]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    work = tmp_path / "wiki_work"
    personal = tmp_path / "wiki_personal"
    work.mkdir(exist_ok=True)
    personal.mkdir(exist_ok=True)
    (work / "notes.md").write_text("needle\n", encoding="utf-8")
    base = load_nika_config(tmp_path / "missing.toml")
    cfg = replace(
        base,
        runtime=replace(
            base.runtime,
            home_dir=tmp_path / "home",
            db_path=tmp_path / "serve.db",
            memory_dir=tmp_path / "memory",
            extensions_dir=tmp_path / "ext",
        ),
        workspace=WorkspaceConfig(
            roots=(ws,), scratch_root=tmp_path / "scratch"
        ),
        wikis={
            "work": WikiRepoConfig(name="work", root_path=work),
            "personal": WikiRepoConfig(name="personal", root_path=personal),
        },
    )
    storage = build_ledger_store(tmp_path / "serve.db")
    client = httpx.AsyncClient()
    runtime = _assemble_serve_tool_runtime(
        cfg=cfg,
        store=storage.store,
        ledger=storage.ledger,
        wiki_registry=None,
        extension_engine=FilesystemExtensionEngine(cfg.runtime.extensions_dir),
        env={
            "NIKA_POCKET_BASE_URL": "http://pocket.local",
            "NIKA_POCKET_TOKEN": "tok",
        },
        callback_http=client,
        lark_cli_available=False,
        feishu_doc_transport=InMemoryFeishuDocStore(),
    )
    register_team_ops(
        runtime, storage.ledger, storage.store, specialists=("coder", "eval")
    )
    return runtime, storage, client


async def test_e6_missing_required_consistent_across_disclosure_modes(
    tmp_path: Path,
) -> None:
    runtime, storage, client = _serve_runtime(tmp_path)
    try:
        all_names = frozenset(s.name for s in runtime.catalog())
        invalid_cases: list[tuple[str, dict[str, Any]]] = [
            ("wiki", {"action": "search", "query": "q", "rev": "abc"}),
            ("wiki", {"action": "upsert", "repo": "work"}),
            ("team_ctl", {"action": "roster", "specialist": "coder"}),
            ("team_ctl", {"action": "inspect"}),
            ("pocket", {"method": "todo.set", "params": {"text": 3}}),
            ("watch_ctl", {"action": "pause"}),
            ("session_ctl", {"action": "bogus"}),
        ]
        mode_details: dict[str, dict[str, dict[str, Any]]] = {}
        for mode in ("off", "compact", "on"):
            ident = SessionIdentity(
                session_id=f"s_e6_{mode}",
                task_id=f"t_e6_{mode}",
                specialist=SpecialistId.MAIN,
                kind=TaskKind.INGRESS,
            )
            scoped = runtime.scope(ident, all_names)
            if mode == "compact":
                presented: Any = CompactToolRuntime(
                    scoped, refine=runtime.refine_calls
                )
            else:
                presented = runtime.present_for_session(scoped, ident, mode)
            for tool_name, args in invalid_cases:
                call = ToolCall(
                    call_id=f"c_{mode}_{tool_name}_{len(args)}",
                    name=tool_name,
                    arguments=json.dumps(args, ensure_ascii=False),
                )
                _, issues = presented.validate([call])
                out = await presented.execute(
                    call,
                    args,
                    session_id=ident.session_id,
                    turn=1,
                    step=1,
                    cancel=asyncio.Event(),
                )
                assert isinstance(out, Completed), (mode, tool_name, out)
                content = out.content
                key = f"{tool_name}:{sorted(args)}"
                mode_details.setdefault(key, {})[mode] = {
                    "validate_issues": [issue.message for issue in issues],
                    "is_error": out.is_error,
                    "content_head": content[:220],
                }
                assert out.is_error is True, (mode, tool_name, args, content)
                assert "TOOL_ERROR code=" in content or "参数校验失败" in content
        for key, per_mode in mode_details.items():
            assert per_mode["off"] == per_mode["compact"], (key, per_mode)
            assert per_mode["off"] == per_mode["on"], (key, per_mode)
            for mode_name, detail in per_mode.items():
                assert detail["validate_issues"], (key, mode_name)
                assert any(
                    "TOOL_ERROR code=" in msg
                    for msg in detail["validate_issues"]
                ), (key, mode_name)
    finally:
        await client.aclose()
        await storage.close()


async def test_f3b_split_utf8_boundary_reports_exact_bytes(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    split_payload = ("中" * 400_000).encode("utf-8") + b"\nSPILL_TAIL\n"
    spf = tmp_path / "spill_split.bin"
    spf.write_bytes(split_payload)
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(ws,), scratch_roots=(ws,)),
        base_env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
    )
    cmd = (
        f"python3 -c \"import sys; "
        f"sys.stdout.buffer.write(open({str(spf)!r}, 'rb').read())\""
    )
    out = await runtime.invoke_direct(
        "bash", {"command": cmd, "cwd": str(ws)}
    )
    assert out.is_error is False, out.content[:300]
    assert "\ufffd" not in out.content
    cap_m = re.search(r"\[stdout truncated at (\d+) bytes;", out.content)
    assert cap_m is not None, out.content[:300]
    assert int(cap_m.group(1)) == 1_048_576
    ms = re.search(r"full log \((\d+) bytes\): (\S+)\]", out.content)
    assert ms is not None, out.content[:400]
    assert int(ms.group(1)) == len(split_payload)
    spill_path = Path(ms.group(2))
    try:
        spill_bytes = await asyncio.to_thread(spill_path.read_bytes)
        assert spill_bytes == split_payload
    finally:
        if await asyncio.to_thread(spill_path.exists):
            await asyncio.to_thread(spill_path.unlink)
