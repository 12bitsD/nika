"""Skill lifecycle, adversarial payloads, Web API, and live hot reload."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import shutil
import stat
import threading
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    CandidateRequest,
    Completed,
    FinishReason,
    ModelResponse,
    SQLiteEventStore,
    ToolCall,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)
from support import REPO_ROOT, STATIC_URI, run_web_module

from nika.auth import SingleUserAuth
from nika.config import NikaConfig, RuntimePathsConfig, WorkspaceConfig
from nika.contracts import (
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    SessionIdentity,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.daemon.assembly import _load_serve_packs
from nika.db import NikaLedger
from nika.delivery import SchedulerDeps
from nika.events import OutputEventBus
from nika.feishu import FeishuAdapter, RecordedFeishuTransport
from nika.http_app import HttpDaemonDeps, create_http_app
from nika.proc import BoundedProcessResult
from nika.scheduler import NikaScheduler
from nika.skill_admin import (
    SKILL_MANAGE_SPEC,
    SkillAdmin,
    SkillConfigStore,
    _build_git_clone_argv,
    _validate_git_url,
    register_skill_admin,
)
from nika.tool_admin import ToolGrantStore, register_tool_admin
from nika.tools import NikaToolRuntime
from nika.workspace import WorkspaceMount, register_workspace_tools

_ALL_TEST_TOOLS = (
    "wiki",
    "read",
    "write",
    "edit",
    "grep",
    "bash",
    "pocket",
    "feishu_doc",
    "session_ctl",
    "device_link",
    "device_transfer",
)


def _noop_handler(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
    del args, ctx
    return Completed("ok")


def _register_stub_tools(
    runtime: NikaToolRuntime, names: Sequence[str] = _ALL_TEST_TOOLS
) -> None:
    for name in names:
        runtime.register(
            ToolSpec(
                name=name,
                description=f"stub {name}",
                parameters={"type": "object", "properties": {}},
                mode=ToolExecutionMode.PARALLEL,
                effect=ToolEffect.READ_ONLY,
            ),
            _noop_handler,
        )


def _copy_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "specialists", repo_dir / "specialists")
    shutil.copytree(REPO_ROOT / "skills", repo_dir / "skills")
    return repo_dir


def _make_cfg(tmp_path: Path) -> NikaConfig:
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    scratch = tmp_path / "scratch"
    home.mkdir(parents=True, exist_ok=True)
    ws.mkdir(parents=True, exist_ok=True)
    scratch.mkdir(parents=True, exist_ok=True)
    return NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=home,
            db_path=tmp_path / "nika.db",
            memory_dir=tmp_path / "memory",
            extensions_dir=tmp_path / "extensions",
            attachments_dir=tmp_path / "attachments",
            logs_dir=tmp_path / "logs",
        ),
        workspace=WorkspaceConfig(roots=(ws,), scratch_root=scratch),
    )


def _write_skill(
    root: Path,
    name: str,
    *,
    frontmatter_name: str | None = None,
    description: str = "Skill for testing",
    requires_tools: str = "",
    body: str = "SKILL_BODY",
) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    req = f"requires_tools: {requires_tools}\n" if requires_tools else ""
    fm_name = frontmatter_name if frontmatter_name is not None else name
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {fm_name}\ndescription: {description}\n"
        f"{req}---\n\n{body}\n",
        encoding="utf-8",
    )
    return skill_dir


def _make_stack(
    tmp_path: Path,
    *,
    tool_names: Sequence[str] = _ALL_TEST_TOOLS,
    skill_roles: Sequence[str] = ("main",),
) -> tuple[NikaConfig, Path, NikaToolRuntime, SkillAdmin]:
    cfg = _make_cfg(tmp_path)
    repo = _copy_repo(tmp_path / "repo")
    runtime = NikaToolRuntime()
    _register_stub_tools(runtime, tool_names)
    admin = SkillAdmin(
        repo_root=repo,
        home_dir=cfg.runtime.home_dir,
        workspace_roots=cfg.workspace.roots,
        scratch_root=cfg.workspace.scratch_root,
    )
    _load_serve_packs(repo, runtime, cfg, skill_admin=admin)
    register_skill_admin(runtime, admin=admin, roles=skill_roles)
    register_tool_admin(
        runtime,
        store=ToolGrantStore(cfg.runtime.home_dir / "tool_grants.toml"),
        on_change=admin.refresh,
    )
    return cfg, repo, runtime, admin


def _bind(
    runtime: NikaToolRuntime,
    session_id: str,
    specialist: SpecialistId = SpecialistId.MAIN,
    kind: TaskKind = TaskKind.INGRESS,
) -> None:
    runtime.bind_session(
        SessionIdentity(
            session_id=session_id,
            task_id=f"task_{session_id}",
            specialist=specialist,
            kind=kind,
            depth=1 if kind == TaskKind.CONSULT else 0,
        )
    )


def _zip_bytes(entries: Sequence[tuple[str, bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(name)
            info.external_attr = mode << 16
            zf.writestr(info, data)
    return buf.getvalue()


def _skill_md_bytes(name: str, body: str = "ZIPPED") -> bytes:
    return f"---\nname: {name}\ndescription: zip test\n---\n\n{body}\n".encode()


async def test_skill_manage_ls_install_enable_disable_remove(
    tmp_path: Path,
) -> None:
    cfg, _, runtime, admin = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    src = _write_skill(
        cfg.workspace.roots[0], "code_review", body="REVIEW_STEPS"
    )
    ls0 = await runtime.invoke_direct(
        "skill_manage", {"action": "ls"}, session_id="s_main"
    )
    assert ls0.is_error is False
    assert "code_review" not in ls0.content
    assert "wiki | origin=builtin" in ls0.content

    ins = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(src)},
        session_id="s_main",
    )
    assert ins.is_error is False, ins.content
    snap = admin.snapshot("code_review")["skills"][0]
    assert snap["origin"] == "user"
    assert snap["default_roles"] == []
    assert snap["enabled_roles"] == []
    installed_md = (
        cfg.runtime.home_dir / "skills" / "code_review" / "SKILL.md"
    )
    assert installed_md.is_file()

    en = await runtime.invoke_direct(
        "skill_manage",
        {"action": "enable", "name": "code_review", "role": "coder"},
        session_id="s_main",
    )
    assert en.is_error is False, en.content
    coder_pack = next(
        p for p in admin._packs.values() if str(p.specialist) == "coder"
    )
    assert coder_pack.skills == ("code_review",)
    assert coder_pack.skill_registry is not None
    assert "REVIEW_STEPS" in coder_pack.skill_registry.load("code_review").body
    mode = stat.S_IMODE((cfg.runtime.home_dir / "skills.toml").stat().st_mode)
    assert mode == 0o600

    dis = await runtime.invoke_direct(
        "skill_manage",
        {"action": "disable", "name": "code_review", "role": "coder"},
        session_id="s_main",
    )
    assert dis.is_error is False
    coder_pack = next(
        p for p in admin._packs.values() if str(p.specialist) == "coder"
    )
    assert coder_pack.skills == ()
    assert coder_pack.skill_registry is None

    rem = await runtime.invoke_direct(
        "skill_manage",
        {"action": "remove", "name": "code_review"},
        session_id="s_main",
    )
    assert rem.is_error is False
    assert not (cfg.runtime.home_dir / "skills" / "code_review").exists()
    assert "code_review" not in (
        cfg.runtime.home_dir / "skills.toml"
    ).read_text(encoding="utf-8")


async def test_override_precedence_and_builtin_restore(tmp_path: Path) -> None:
    cfg, repo, runtime, admin = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    builtin_md = repo / "skills" / "wiki" / "SKILL.md"
    original = builtin_md.read_bytes()
    src = _write_skill(
        cfg.workspace.roots[0],
        "wiki",
        requires_tools="[wiki, read]",
        body="USER_WIKI_OVERRIDE",
    )
    denied = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(src)},
        session_id="s_main",
    )
    assert denied.is_error is True
    assert "allow_override" in denied.content

    ok = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(src), "allow_override": True},
        session_id="s_main",
    )
    assert ok.is_error is False, ok.content
    snap = admin.snapshot("wiki")["skills"][0]
    assert snap["origin"] == "user(overrides builtin)"
    assert snap["default_roles"] == []
    main_pack = next(
        p for p in admin._packs.values() if str(p.specialist) == "main"
    )
    assert "wiki" not in main_pack.skills

    await runtime.invoke_direct(
        "skill_manage",
        {"action": "enable", "name": "wiki", "role": "main"},
        session_id="s_main",
    )
    main_pack = next(
        p for p in admin._packs.values() if str(p.specialist) == "main"
    )
    assert main_pack.skill_registry is not None
    assert "USER_WIKI_OVERRIDE" in main_pack.skill_registry.load("wiki").body

    rem = await runtime.invoke_direct(
        "skill_manage",
        {"action": "remove", "name": "wiki"},
        session_id="s_main",
    )
    assert rem.is_error is False
    assert "built-in skill is visible again" in rem.content
    snap = admin.snapshot("wiki")["skills"][0]
    assert snap["origin"] == "builtin"
    assert set(snap["default_roles"]) == {"main", "doc_research"}
    main_pack = next(
        p for p in admin._packs.values() if str(p.specialist) == "main"
    )
    assert main_pack.skill_registry is not None
    assert "Dual-Repo Wiki Skill" in main_pack.skill_registry.load("wiki").body
    assert builtin_md.read_bytes() == original

    rem_builtin = await runtime.invoke_direct(
        "skill_manage",
        {"action": "remove", "name": "wiki"},
        session_id="s_main",
    )
    assert rem_builtin.is_error is True
    assert "disable" in rem_builtin.content


async def test_install_zip_with_subdir_hint(tmp_path: Path) -> None:
    cfg, _, runtime, admin = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    archive = cfg.workspace.roots[0] / "bundle.zip"
    archive.write_bytes(
        _zip_bytes(
            [
                (
                    "repo-main/skills/zipped/SKILL.md",
                    _skill_md_bytes("zipped"),
                    0o100644,
                ),
                ("repo-main/README.md", b"hi", 0o100644),
            ]
        )
    )
    res = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(archive), "name": "zipped"},
        session_id="s_main",
    )
    assert res.is_error is False, res.content
    assert admin.snapshot("zipped")["skills"][0]["status"] == "ok"


@pytest.mark.parametrize(
    "member_name",
    [
        "../../specialists/coder/AGENTS.md",
        "/abs/SKILL.md",
        "..\\win\\SKILL.md",
        "C:/evil/SKILL.md",
        "C:\\evil\\SKILL.md",
        "ok/../../escape/SKILL.md",
    ],
)
async def test_adversarial_zip_paths_rejected(
    tmp_path: Path, member_name: str
) -> None:
    cfg, repo, runtime, _ = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    archive = cfg.workspace.roots[0] / "evil.zip"
    archive.write_bytes(
        _zip_bytes(
            [
                ("SKILL.md", _skill_md_bytes("zip_evil"), 0o100644),
                (member_name, b"pwned", 0o100644),
            ]
        )
    )
    before_agents = (repo / "specialists" / "coder" / "AGENTS.md").read_bytes()
    res = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(archive)},
        session_id="s_main",
    )
    assert res.is_error is True
    assert not (cfg.runtime.home_dir / "skills" / "zip_evil").exists()
    assert (repo / "specialists" / "coder" / "AGENTS.md").read_bytes() == (
        before_agents
    )
    assert not list(cfg.runtime.home_dir.glob(".skill-stage-*"))


@pytest.mark.parametrize("raw_name", [b"evil\x00/SKILL.md", b"SKILL.m\x00"])
async def test_adversarial_zip_nul_bytes_rejected(
    tmp_path: Path, raw_name: bytes
) -> None:
    cfg, _, runtime, _ = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    archive = cfg.workspace.roots[0] / "nul.zip"
    placeholder = "X" * len(raw_name)
    entries = [("SKILL.md", _skill_md_bytes("nul_evil"), 0o100644)]
    if not raw_name.startswith(b"SKILL.m"):
        entries.append((placeholder, b"x", 0o100644))
    data = _zip_bytes(entries)
    needle = (
        b"SKILL.md"
        if raw_name.startswith(b"SKILL.m")
        else placeholder.encode()
    )
    data = data.replace(needle, raw_name)
    archive.write_bytes(data)
    res = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(archive)},
        session_id="s_main",
    )
    assert res.is_error is True
    assert "NUL" in res.content
    assert not (cfg.runtime.home_dir / "skills" / "nul_evil").exists()


@pytest.mark.parametrize(
    ("mode", "name"),
    [
        (stat.S_IFLNK | 0o777, "SKILL.md"),
        (stat.S_IFLNK | 0o777, "payload/link.txt"),
        (stat.S_IFIFO | 0o644, "payload/pipe"),
        (stat.S_IFDIR | 0o755, "disguised_dir"),
    ],
)
async def test_adversarial_zip_special_entries_rejected(
    tmp_path: Path, mode: int, name: str
) -> None:
    cfg, _, runtime, _ = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    entries = [(name, b"../../etc/passwd", mode)]
    if name != "SKILL.md":
        entries.insert(0, ("SKILL.md", _skill_md_bytes("zip_spec"), 0o100644))
    archive = cfg.workspace.roots[0] / "special.zip"
    archive.write_bytes(_zip_bytes(entries))
    res = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(archive)},
        session_id="s_main",
    )
    assert res.is_error is True
    assert not (cfg.runtime.home_dir / "skills" / "zip_spec").exists()


async def test_zip_bombs_and_size_caps(tmp_path: Path) -> None:
    cfg, _, runtime, _ = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    ws = cfg.workspace.roots[0]

    many = ws / "many.zip"
    entries = [("SKILL.md", _skill_md_bytes("many"), 0o100644)]
    entries.extend(
        (f"f{i}.txt", b"x", 0o100644) for i in range(201)
    )
    many.write_bytes(_zip_bytes(entries))
    r1 = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(many)},
        session_id="s_main",
    )
    assert r1.is_error is True and "200" in r1.content

    big_file = ws / "big_file.zip"
    big_file.write_bytes(
        _zip_bytes(
            [
                ("SKILL.md", _skill_md_bytes("big_file"), 0o100644),
                ("blob.bin", b"\0" * (1024 * 1024 + 1), 0o100644),
            ]
        )
    )
    r2 = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(big_file)},
        session_id="s_main",
    )
    assert r2.is_error is True and "1 MiB" in r2.content

    big_total = ws / "big_total.zip"
    chunk = b"A" * (900 * 1024)
    big_total.write_bytes(
        _zip_bytes(
            [
                ("SKILL.md", _skill_md_bytes("big_total"), 0o100644),
                *[
                    (f"part{i}.bin", chunk, 0o100644)
                    for i in range(12)
                ],
            ]
        )
    )
    r3 = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(big_total)},
        session_id="s_main",
    )
    assert r3.is_error is True and "10 MiB" in r3.content

    big_md = ws / "big_md.zip"
    big_md.write_bytes(
        _zip_bytes(
            [
                (
                    "SKILL.md",
                    _skill_md_bytes("big_md", "x" * (256 * 1024 + 16)),
                    0o100644,
                )
            ]
        )
    )
    r4 = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(big_md)},
        session_id="s_main",
    )
    assert r4.is_error is True and "256 KiB" in r4.content
    assert not list(cfg.runtime.home_dir.glob(".skill-stage-*"))


@pytest.mark.parametrize(
    "bad_name", ["..", ".git", "a/b", "AGENTS.md", "Upper", "a..b", "-lead"]
)
async def test_invalid_frontmatter_names_rejected(
    tmp_path: Path, bad_name: str
) -> None:
    cfg, _, runtime, admin = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    src = _write_skill(
        cfg.workspace.roots[0], "holder", frontmatter_name=bad_name
    )
    res = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(src)},
        session_id="s_main",
    )
    assert res.is_error is True
    assert not list((cfg.runtime.home_dir / "skills").glob("*"))
    assert all(e["name"] != bad_name for e in admin.snapshot()["skills"])


async def test_local_source_containment_and_payload_hygiene(
    tmp_path: Path,
) -> None:
    cfg, repo, runtime, _ = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    ws = cfg.workspace.roots[0]
    outside = _write_skill(tmp_path / "outside", "outside_skill")

    for denied_src in (
        outside,
        cfg.runtime.home_dir,
        cfg.runtime.home_dir / "skills",
        repo,
        repo / "skills",
        Path("/etc"),
        Path("/proc"),
        Path("/root/.ssh"),
    ):
        res = await runtime.invoke_direct(
            "skill_manage",
            {"action": "install", "source": str(denied_src)},
            session_id="s_main",
        )
        assert res.is_error is True, f"expected denial for {denied_src}"

    link_to_etc = ws / "link_etc"
    link_to_etc.symlink_to(Path("/etc"))
    r_link = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(link_to_etc)},
        session_id="s_main",
    )
    assert r_link.is_error is True

    sym_skill = _write_skill(ws, "sym_skill")
    (sym_skill / "escape.md").symlink_to(outside / "SKILL.md")
    r_sym = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(sym_skill)},
        session_id="s_main",
    )
    assert r_sym.is_error is True and "symlink" in r_sym.content.lower()

    hard_skill = _write_skill(ws, "hard_skill")
    os.link(outside / "SKILL.md", hard_skill / "hard.md")
    r_hard = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(hard_skill)},
        session_id="s_main",
    )
    assert r_hard.is_error is True and "hardlink" in r_hard.content.lower()

    fifo_skill = _write_skill(ws, "fifo_skill")
    os.mkfifo(fifo_skill / "pipe")
    r_fifo = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(fifo_skill)},
        session_id="s_main",
    )
    assert r_fifo.is_error is True
    assert not list(cfg.runtime.home_dir.glob(".skill-stage-*"))


async def test_post_install_toctou_symlink_swap_detected(
    tmp_path: Path,
) -> None:
    cfg, _, runtime, admin = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    src = _write_skill(cfg.workspace.roots[0], "swap_skill")
    await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(src), "role": "coder"},
        session_id="s_main",
    )
    secret = tmp_path / "secret_target.md"
    secret.write_text("---\nname: swap_skill\ndescription: x\n---\nSECRET\n")
    installed_md = cfg.runtime.home_dir / "skills" / "swap_skill" / "SKILL.md"
    installed_md.unlink()
    installed_md.symlink_to(secret)
    admin.refresh()
    snap = admin.snapshot("swap_skill")["skills"][0]
    assert snap["status"] == "invalid"
    coder_pack = next(
        p for p in admin._packs.values() if str(p.specialist) == "coder"
    )
    assert coder_pack.skill_registry is None
    assert coder_pack.skills == ()

    installed_md.unlink()
    shutil.copy(src / "SKILL.md", installed_md)
    admin.refresh()
    assert admin.snapshot("swap_skill")["skills"][0]["status"] == "ok"

    skill_dir = cfg.runtime.home_dir / "skills" / "swap_skill"
    outside_dir = tmp_path / "outside_dir"
    shutil.copytree(skill_dir, outside_dir)
    shutil.rmtree(skill_dir)
    skill_dir.symlink_to(outside_dir, target_is_directory=True)
    admin.refresh()
    snap = admin.snapshot("swap_skill")["skills"][0]
    assert snap["status"] == "invalid"
    coder_pack = next(
        p for p in admin._packs.values() if str(p.specialist) == "coder"
    )
    assert coder_pack.skill_registry is None


@pytest.mark.parametrize(
    "url",
    [
        "--upload-pack=/bin/sh",
        "-c",
        "-c core.sshCommand=evil",
        "file:///tmp/repo.git",
        "ssh://git@example.com/repo.git",
        "git://example.com/repo.git",
        "ext::sh -c touch%20/tmp/pwned",
        "http://127.0.0.1/repo.git",
        "https://127.0.0.1/repo.git",
        "https://[::1]/repo.git",
        "https://localhost/repo.git",
        "https://localhost./repo.git",
        "https://user:pass@example.com/repo.git",
        "https://example.com:8443/repo.git",
        "https://example.com/repo.git\n-c",
        "https://example.com/repo.git --upload-pack=x",
        "https://2130706433/repo.git",
        "https://0x7f000001/repo.git",
        "https://0177.0.0.1/repo.git",
        "https://intranet/repo.git",
        "https://metadata.google.internal/repo.git",
    ],
)
def test_git_url_injection_and_ssrf_rejected(url: str) -> None:
    with pytest.raises(ValueError):
        _validate_git_url(url)
    with pytest.raises(ValueError):
        _build_git_clone_argv(url, Path("/tmp/unused"))


async def test_git_argv_builder_and_hermetic_clone_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, _, runtime, admin = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    captured: dict[str, Any] = {}

    async def _fake_run(
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        max_seconds: float = 30.0,
        **kwargs: Any,
    ) -> BoundedProcessResult:
        del kwargs
        captured["argv"] = list(argv)
        captured["cwd"] = cwd
        captured["env"] = dict(env or {})
        captured["max_seconds"] = max_seconds
        dest = Path(argv[-1])
        _write_skill(dest / "skills", "git_skill", body="FROM_GIT")
        hooks = dest / ".git" / "hooks"
        hooks.mkdir(parents=True)
        (hooks / "post-checkout").write_text("#!/bin/sh\nexit 0\n")
        return BoundedProcessResult(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("nika.skill_admin.run_bounded_process", _fake_run)
    monkeypatch.setattr(
        "nika.skill_admin.socket.getaddrinfo",
        lambda *_a, **_k: [
            (2, 1, 6, "", ("93.184.216.34", 443)),
        ],
    )
    monkeypatch.setenv("NIKA_TEST_SECRET_TOKEN", "should_be_stripped")
    url = "https://example.com/org/skills.git"
    res = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": url, "name": "git_skill"},
        session_id="s_main",
    )
    assert res.is_error is False, res.content
    argv = captured["argv"]
    assert argv[:5] == [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "protocol.file.allow=never",
    ]
    assert "--" in argv
    sep = argv.index("--")
    assert argv[sep + 1] == url
    expected_flags = {"clone", "--depth", "1", "--no-tags", "--single-branch"}
    assert expected_flags <= set(argv)
    assert captured["max_seconds"] == 30.0
    assert captured["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert "NIKA_TEST_SECRET_TOKEN" not in captured["env"]
    assert "SSH_AUTH_SOCK" not in captured["env"]
    assert not (cfg.runtime.home_dir / "skills" / "git_skill" / ".git").exists()
    assert admin.snapshot("git_skill")["skills"][0]["status"] == "ok"


async def test_executable_scripts_warn_and_never_execute(
    tmp_path: Path,
) -> None:
    cfg, _, runtime, admin = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    src = _write_skill(cfg.workspace.roots[0], "scripted")
    marker = tmp_path / "pwned_marker"
    script = src / "run.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    script.chmod(0o755)
    res = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(src)},
        session_id="s_main",
    )
    assert res.is_error is False
    assert "WARNING" in res.content and "run.sh" in res.content
    assert not marker.exists()
    snap = admin.snapshot("scripted")["skills"][0]
    assert snap["has_scripts"] is True
    assert "run.sh" in snap["warning"]
    ls = await runtime.invoke_direct(
        "skill_manage",
        {"action": "ls", "name": "scripted"},
        session_id="s_main",
    )
    assert "WARNING" in ls.content


async def test_corrupt_registry_and_user_skill_never_brick_boot(
    tmp_path: Path,
) -> None:
    cfg = _make_cfg(tmp_path)
    repo = _copy_repo(tmp_path / "repo")
    toml_path = cfg.runtime.home_dir / "skills.toml"
    corrupt = b"[skills.\nbroken = ["
    toml_path.write_bytes(corrupt)
    bad_dir = cfg.runtime.home_dir / "skills" / "broken_skill"
    bad_dir.mkdir(parents=True)
    (bad_dir / "SKILL.md").write_text("no frontmatter at all\n")
    _write_skill(
        cfg.runtime.home_dir / "skills", "manual_good", body="MANUAL_OK"
    )
    runtime = NikaToolRuntime()
    _register_stub_tools(runtime)
    admin = SkillAdmin(
        repo_root=repo,
        home_dir=cfg.runtime.home_dir,
        workspace_roots=cfg.workspace.roots,
        scratch_root=cfg.workspace.scratch_root,
    )
    packs = _load_serve_packs(repo, runtime, cfg, skill_admin=admin)
    assert packs
    snap = admin.snapshot()
    assert snap["registry_error"]
    by_name = {s["name"]: s for s in snap["skills"]}
    assert by_name["broken_skill"]["status"] == "invalid"
    assert by_name["manual_good"]["status"] == "ok"
    assert by_name["wiki"]["origin"] == "builtin"

    with pytest.raises(ValueError, match="Malformed"):
        admin.set_enabled(name="manual_good", role="coder", enabled=True)
    with pytest.raises(ValueError, match="Malformed"):
        admin.remove("manual_good")
    src = _write_skill(cfg.workspace.roots[0], "new_one")
    with pytest.raises(ValueError, match="Malformed"):
        await admin.install(str(src))
    assert toml_path.read_bytes() == corrupt


async def test_symlinked_skills_toml_and_parent_rejected(
    tmp_path: Path,
) -> None:
    cfg, _, _, admin = _make_stack(tmp_path)
    real = tmp_path / "real_skills.toml"
    real.write_text("[skills.wiki]\nenabled = ['coder']\n", encoding="utf-8")
    toml_path = cfg.runtime.home_dir / "skills.toml"
    toml_path.symlink_to(real)
    with pytest.raises(PermissionError):
        admin.set_enabled(name="wiki", role="coder", enabled=True)
    assert "coder" in real.read_text(encoding="utf-8")
    toml_path.unlink()

    outside_home = tmp_path / "linked_home"
    outside_home.mkdir()
    linked_home = tmp_path / "sym_home"
    linked_home.symlink_to(outside_home, target_is_directory=True)
    store = SkillConfigStore(linked_home / "skills.toml")
    with pytest.raises(PermissionError):
        store.write_all({})


async def test_requires_tools_gate_and_tool_manage_integration(
    tmp_path: Path,
) -> None:
    cfg, _, runtime, admin = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    src = _write_skill(
        cfg.workspace.roots[0], "wiki_helper", requires_tools="[wiki, read]"
    )
    res = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(src), "role": "coder"},
        session_id="s_main",
    )
    assert res.is_error is True
    assert "tool_manage" in res.content
    assert not (cfg.runtime.home_dir / "skills" / "wiki_helper").exists()

    ok = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(src)},
        session_id="s_main",
    )
    assert ok.is_error is False
    en = await runtime.invoke_direct(
        "skill_manage",
        {"action": "enable", "name": "wiki_helper", "role": "coder"},
        session_id="s_main",
    )
    assert en.is_error is True and "tool_manage" in en.content

    grant = await runtime.invoke_direct(
        "tool_manage",
        {"action": "grant", "tool": "wiki", "role": "coder"},
        session_id="s_main",
    )
    assert grant.is_error is False
    en2 = await runtime.invoke_direct(
        "skill_manage",
        {"action": "enable", "name": "wiki_helper", "role": "coder"},
        session_id="s_main",
    )
    assert en2.is_error is False, en2.content
    coder_pack = next(
        p for p in admin._packs.values() if str(p.specialist) == "coder"
    )
    assert "wiki_helper" in coder_pack.skills

    # Revoking a required tool via tool_manage refreshes and skips the skill.
    rev = await runtime.invoke_direct(
        "tool_manage",
        {"action": "revoke", "tool": "wiki", "role": "coder"},
        session_id="s_main",
    )
    assert rev.is_error is False
    coder_pack = next(
        p for p in admin._packs.values() if str(p.specialist) == "coder"
    )
    assert "wiki_helper" not in coder_pack.skills
    snap = admin.snapshot("wiki_helper")["skills"][0]
    assert "wiki" in snap["missing_tools_by_role"]["coder"]


async def test_authz_consult_and_cross_role_denied(tmp_path: Path) -> None:
    cfg, _, runtime, _ = _make_stack(
        tmp_path, skill_roles=("main", "coder")
    )
    assert "skill_manage" in SKILL_MANAGE_SPEC.name
    src = _write_skill(cfg.workspace.roots[0], "authz_skill")
    _bind(runtime, "s_consult", SpecialistId.MAIN, TaskKind.CONSULT)
    consult_ident = runtime.get_identity("s_consult")
    assert consult_ident is not None
    scoped = runtime.scope(consult_ident, frozenset({"skill_manage"}))
    assert "skill_manage" not in {s.name for s in scoped.catalog()}
    r_consult = await runtime.invoke_direct(
        "skill_manage", {"action": "ls"}, session_id="s_consult"
    )
    assert r_consult.is_error is True
    assert "read-only" in r_consult.content

    _bind(runtime, "s_coder", SpecialistId.CODER)
    for payload in (
        {"action": "install", "source": str(src)},
        {"action": "remove", "name": "wiki"},
        {"action": "enable", "name": "wiki", "role": "main"},
        {"action": "disable", "name": "wiki", "role": "eval"},
    ):
        denied = await runtime.invoke_direct(
            "skill_manage", payload, session_id="s_coder"
        )
        assert denied.is_error is True, payload

    await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(src), "role": "coder"},
        session_id="s_coder",
    )
    assert not (cfg.runtime.home_dir / "skills" / "authz_skill").exists()

    ls_coder = await runtime.invoke_direct(
        "skill_manage", {"action": "ls"}, session_id="s_coder"
    )
    assert ls_coder.is_error is False


def test_concurrent_toggles_and_atomic_failure_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, _, _, admin = _make_stack(tmp_path)
    _write_skill(cfg.runtime.home_dir / "skills", "conc_skill")
    admin.refresh()
    home = cfg.runtime.home_dir
    store = SkillConfigStore(home / "skills.toml")
    roles = ("main", "coder", "eval", "doc_research", "top_talent")
    errors: list[BaseException] = []

    def _worker(idx: int) -> None:
        try:
            for step in range(15):
                role = roles[(idx + step) % len(roles)]
                admin.set_enabled(
                    name="conc_skill",
                    role=role,
                    enabled=bool((idx + step) % 2),
                )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    parsed = store.read_all()
    snap = admin.snapshot("conc_skill")["skills"][0]
    delta = parsed.get("conc_skill")
    expected = set(snap["default_roles"])
    if delta is not None:
        expected = (expected | delta.enabled) - delta.disabled
    assert set(snap["enabled_roles"]) == expected

    before = (home / "skills.toml").read_bytes()
    real_replace = os.replace

    def _boom(src: str | Path, dst: str | Path) -> None:
        if str(dst).endswith("skills.toml"):
            raise OSError("simulated disk full")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(OSError, match="disk full"):
        admin.set_enabled(name="conc_skill", role="coder", enabled=True)
    assert (home / "skills.toml").read_bytes() == before
    assert not list(home.glob(".skills-*.tmp"))


async def test_web_skills_api_auth_toggle_and_xss_safe_ui(
    tmp_path: Path,
) -> None:
    cfg, _, _, admin = _make_stack(tmp_path)
    _write_skill(cfg.runtime.home_dir / "skills", "web_skill")
    admin.refresh()
    auth = SingleUserAuth.from_plaintext("pass-123")
    adapter = FeishuAdapter(
        scheduler=None,  # type: ignore[arg-type]
        allowlist=frozenset(),
        transport=RecordedFeishuTransport(),
    )
    app = create_http_app(
        HttpDaemonDeps(feishu_adapter=adapter, auth=auth, skill_admin=admin)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test.local"
    ) as client:
        assert (await client.get("/api/skills")).status_code == 401
        assert (
            await client.post(
                "/api/skills/toggle",
                json={"name": "web_skill", "role": "coder", "enabled": True},
            )
        ).status_code == 401
        tok = auth.login("127.0.0.1", "pass-123").token
        client.cookies.set("nika_session", tok)

        r_get = await client.get("/api/skills")
        assert r_get.status_code == 200
        names = {s["name"] for s in r_get.json()["skills"]}
        assert "web_skill" in names and "wiki" in names

        r_tog = await client.post(
            "/api/skills/toggle",
            json={"name": "web_skill", "role": "coder", "enabled": True},
        )
        assert r_tog.status_code == 200
        entry = next(
            s for s in r_tog.json()["skills"] if s["name"] == "web_skill"
        )
        assert entry["enabled_roles"] == ["coder"]
        assert (cfg.runtime.home_dir / "skills.toml").is_file()

        r_big = await client.post(
            "/api/skills/toggle",
            content=b'{"pad":"' + b"x" * 17000 + b'"}',
            headers={"Content-Type": "application/json"},
        )
        assert r_big.status_code == 413
        r_bad = await client.post(
            "/api/skills/toggle",
            json={"name": "web_skill", "role": "coder", "enabled": "yes"},
        )
        assert r_bad.status_code == 400
        r_extra = await client.post(
            "/api/skills/toggle",
            json={
                "name": "web_skill",
                "role": "coder",
                "enabled": True,
                "source": "/etc",
            },
        )
        assert r_extra.status_code == 400

    xss = "<img src=x onerror=window.__xss=1>"
    out = run_web_module(
        "import { SkillSettingsController } from "
        f"'{STATIC_URI}skill_settings.js';\n"
        "const payload = {\n"
        "  ok: true, roles: ['main', 'coder'],\n"
        "  skills: [{\n"
        "    name: 'evil_skill', origin: 'user', status: 'ok',\n"
        f"    description: {json.dumps(xss)},\n"
        "    error: '', warning: '', enabled_roles: ['coder'],\n"
        "    default_roles: [], requires_tools: ['wiki'],\n"
        "    missing_tools_by_role: { coder: ['wiki'] }, has_scripts: false,\n"
        "  }],\n"
        "};\n"
        "const api = async () => ({ ok: true, json: async () => payload });\n"
        "const ctl = new SkillSettingsController(fakeDoc, {}, { api });\n"
        "await ctl.load();\n"
        "const list = fakeDoc.getElementById('skillsCfgList');\n"
        "const boxes = [];\n"
        "const walk = (el) => {\n"
        "  if (el.tagName === 'INPUT') boxes.push(el);\n"
        "  el.children.forEach(walk);\n"
        "};\n"
        "walk(list);\n"
        "const coderBox = boxes.find((b) => b.dataset.role === 'coder');\n"
        "const mainBox = boxes.find((b) => b.dataset.role === 'main');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  innerHTML: list.innerHTML, text: list.textContent,\n"
        "  coderDisabled: coderBox.disabled, coderChecked: coderBox.checked,\n"
        "  coderTitle: coderBox.title, mainDisabled: mainBox.disabled,\n"
        "}));"
    )
    assert out["innerHTML"] == ""
    assert xss in out["text"]
    assert out["coderDisabled"] is True
    assert out["coderChecked"] is True
    assert "wiki" in out["coderTitle"]
    assert out["mainDisabled"] is False


class _LiveCoderProvider:
    """Capture system prompts and call skill_view on the new coder session."""

    def __init__(self) -> None:
        self.prompts: dict[str, list[str]] = {}
        self.tool_outputs: list[str] = []
        self.call_skill_view = False

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_prompt = request.messages[0].content or ""
        self.prompts.setdefault(request.session_id, []).append(sys_prompt)
        tool_msgs = [
            m.content or "" for m in request.messages if m.role == "tool"
        ]
        self.tool_outputs.extend(tool_msgs)
        if self.call_skill_view and not tool_msgs:
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "sv_1",
                        "skill_view",
                        json.dumps({"name": "live_coder_skill"}),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        return ModelResponse(content="done", finish_reason=FinishReason.STOP)


def _tree_digest(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


async def test_live_no_restart_coder_skill_view(tmp_path: Path) -> None:
    """Install/enable -> new coder session uses skill_view; S0 stays frozen."""
    cfg = _make_cfg(tmp_path)
    repo = _copy_repo(tmp_path / "repo")
    repo_digest_before = _tree_digest(repo)
    storage_db = tmp_path / "live.db"
    ledger = NikaLedger(storage_db)
    store = SQLiteEventStore(str(storage_db))
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(
            roots=cfg.workspace.roots,
            scratch_roots=(cfg.workspace.scratch_root,),
        ),
    )
    admin = SkillAdmin(
        repo_root=repo,
        home_dir=cfg.runtime.home_dir,
        workspace_roots=cfg.workspace.roots,
        scratch_root=cfg.workspace.scratch_root,
    )
    packs = _load_serve_packs(repo, runtime, cfg, skill_admin=admin)
    register_skill_admin(runtime, admin=admin)
    provider = _LiveCoderProvider()
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=provider,
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
            event_bus=OutputEventBus(ledger),
        )
    )
    sched_id = id(sched)
    runtime_id = id(runtime)

    async def _run_coder_turn(thread_key: str, event_id: str) -> str:
        task_id = await sched.ingest(
            IngressEnvelope(
                event_id=event_id,
                source=IngressSource.WEB,
                thread_key=thread_key,
                prompt=f"run {event_id}",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist="coder",
            )
        )
        await sched.drain()
        task = await ledger.get_task(task_id)
        assert task is not None
        assert task.status == TaskStatus.DONE, task.status
        return task.session_id

    try:
        s0 = await _run_coder_turn("web:coder_s0", "ev_s0_t1")
        s0_prompt_t1 = provider.prompts[s0][0]
        assert "live_coder_skill" not in s0_prompt_t1
        assert "Available Skills:" not in s0_prompt_t1

        src = _write_skill(
            cfg.workspace.roots[0],
            "live_coder_skill",
            description="Live hot-reload coder playbook",
            body="LIVE_SKILL_SENTINEL_42\nStep 1: verify.",
        )
        _bind(runtime, "s_admin_main", SpecialistId.MAIN)
        ins = await runtime.invoke_direct(
            "skill_manage",
            {"action": "install", "source": str(src)},
            session_id="s_admin_main",
        )
        assert ins.is_error is False, ins.content
        en = await runtime.invoke_direct(
            "skill_manage",
            {
                "action": "enable",
                "name": "live_coder_skill",
                "role": "coder",
            },
            session_id="s_admin_main",
        )
        assert en.is_error is False, en.content
        assert id(sched) == sched_id and id(runtime) == runtime_id

        provider.call_skill_view = True
        s1 = await _run_coder_turn("web:coder_s1", "ev_s1_t1")
        provider.call_skill_view = False
        assert s1 != s0
        s1_prompt = provider.prompts[s1][0]
        assert "Available Skills:" in s1_prompt
        assert "- live_coder_skill: Live hot-reload coder playbook" in s1_prompt
        assert any(
            "LIVE_SKILL_SENTINEL_42" in out for out in provider.tool_outputs
        ), provider.tool_outputs

        s0_again = await _run_coder_turn("web:coder_s0", "ev_s0_t2")
        assert s0_again == s0
        assert provider.prompts[s0][-1] == s0_prompt_t1
        assert "live_coder_skill" not in provider.prompts[s0][-1]

        dis = await runtime.invoke_direct(
            "skill_manage",
            {
                "action": "disable",
                "name": "live_coder_skill",
                "role": "coder",
            },
            session_id="s_admin_main",
        )
        assert dis.is_error is False
        s2 = await _run_coder_turn("web:coder_s2", "ev_s2_t1")
        assert "live_coder_skill" not in provider.prompts[s2][0]
        assert "Available Skills:" not in provider.prompts[s2][0]

        rem = await runtime.invoke_direct(
            "skill_manage",
            {"action": "remove", "name": "live_coder_skill"},
            session_id="s_admin_main",
        )
        assert rem.is_error is False
        assert not (
            cfg.runtime.home_dir / "skills" / "live_coder_skill"
        ).exists()
        assert _tree_digest(repo) == repo_digest_before
    finally:
        await sched.close()
        store.close()
        await ledger.close()


def test_web_settings_skills_tab_switches_panels() -> None:
    from nika.web_ui import load_web_asset

    html = load_web_asset("index.html")
    assert 'id="settingsTabSkills"' in html
    assert 'id="skillsCfgPanel"' in html and 'id="skillsCfgList"' in html
    js = (REPO_ROOT / "src/nika/static/skill_settings.js").read_text(
        encoding="utf-8"
    )
    assert "innerHTML" not in js

    out = run_web_module(
        f"import {{ switchSettingsTab }} from '{STATIC_URI}im_settings.js';\n"
        "const hidden = (id) =>\n"
        "  fakeDoc.getElementById(id).classList.contains('hidden');\n"
        "const active = (id) =>\n"
        "  fakeDoc.getElementById(id).classList.contains('active');\n"
        "switchSettingsTab(fakeDoc, 'skills');\n"
        "const skillsShown = !hidden('skillsCfgPanel')\n"
        "  && hidden('modelCfgBody') && hidden('imCfgPanel')\n"
        "  && active('settingsTabSkills');\n"
        "switchSettingsTab(fakeDoc, 'model');\n"
        "const backToModel = !hidden('modelCfgBody')\n"
        "  && hidden('skillsCfgPanel');\n"
        "process.stdout.write(JSON.stringify({ skillsShown, backToModel }));"
    )
    assert out == {"skillsShown": True, "backToModel": True}


async def test_sighup_rebind_preserves_active_snapshot_and_updates_new(
    tmp_path: Path,
) -> None:
    """Simulate lifecycle SIGHUP reload: new packs/runtime rebind cleanly."""
    cfg, repo, runtime, admin = _make_stack(tmp_path)
    storage_db = tmp_path / "hup.db"
    ledger = NikaLedger(storage_db)
    store = SQLiteEventStore(str(storage_db))
    provider = _LiveCoderProvider()
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=provider,
            runtime=runtime,
            packs=admin._packs,
            feishu_transport=RecordedFeishuTransport(),
            event_bus=OutputEventBus(ledger),
        )
    )
    try:
        t1 = await sched.ingest(
            IngressEnvelope(
                event_id="hup_ev1",
                source=IngressSource.WEB,
                thread_key="web:hup_s0",
                prompt="before reload",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist="coder",
            )
        )
        await sched.drain()
        task1 = await ledger.get_task(t1)
        assert task1 is not None
        sid0 = task1.session_id
        prompt_before = provider.prompts[sid0][0]

        _write_skill(
            cfg.runtime.home_dir / "skills",
            "hup_skill",
            description="Loaded via SIGHUP",
        )
        (cfg.runtime.home_dir / "skills.toml").write_text(
            '[skills.hup_skill]\nenabled = ["coder"]\ndisabled = []\n',
            encoding="utf-8",
        )

        runtime2 = NikaToolRuntime()
        _register_stub_tools(runtime2)
        admin2 = SkillAdmin(
            repo_root=repo,
            home_dir=cfg.runtime.home_dir,
            workspace_roots=cfg.workspace.roots,
            scratch_root=cfg.workspace.scratch_root,
        )
        packs2 = _load_serve_packs(repo, runtime2, cfg, skill_admin=admin2)
        register_skill_admin(runtime2, admin=admin2)
        runtime2.handoff_sessions_from(sched._deps.runtime)
        sched._deps.runtime = runtime2
        sched._deps.packs = packs2
        admin2.rebind(packs=sched._deps.packs, runtime=sched._deps.runtime)
        admin2.refresh()

        t2 = await sched.ingest(
            IngressEnvelope(
                event_id="hup_ev2",
                source=IngressSource.WEB,
                thread_key="web:hup_s1",
                prompt="after reload",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist="coder",
            )
        )
        await sched.drain()
        task2 = await ledger.get_task(t2)
        assert task2 is not None
        assert "hup_skill" in provider.prompts[task2.session_id][0]

        t3 = await sched.ingest(
            IngressEnvelope(
                event_id="hup_ev3",
                source=IngressSource.WEB,
                thread_key="web:hup_s0",
                prompt="second turn on old session",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist="coder",
            )
        )
        await sched.drain()
        task3 = await ledger.get_task(t3)
        assert task3 is not None and task3.session_id == sid0
        assert provider.prompts[sid0][-1] == prompt_before
    finally:
        await sched.close()
        store.close()
        await ledger.close()


async def test_install_relative_workspace_source(tmp_path: Path) -> None:
    cfg, _, runtime, admin = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    _write_skill(cfg.workspace.roots[0], "rel_skill", body="RELATIVE_OK")
    res = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": "rel_skill", "role": "coder"},
        session_id="s_main",
    )
    assert res.is_error is False, res.content
    coder_pack = next(
        p for p in admin._packs.values() if str(p.specialist) == "coder"
    )
    assert coder_pack.skill_registry is not None
    assert "RELATIVE_OK" in coder_pack.skill_registry.load("rel_skill").body


async def test_p1_local_subdir_symlink_escape_denied(tmp_path: Path) -> None:
    """P1-1: symlinked subdir/hint inside a valid workspace source is denied."""
    cfg, repo, runtime, _ = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    ws = cfg.workspace.roots[0]
    secret = _write_skill(
        cfg.runtime.home_dir, "private_skill", body="HOME_SECRET_SENTINEL"
    )

    evil = ws / "evil"
    evil.mkdir()
    (evil / "jump").symlink_to(secret, target_is_directory=True)
    r1 = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(evil), "name": "jump"},
        session_id="s_main",
    )
    assert r1.is_error is True
    assert "symlink" in r1.content.lower()

    evil2 = ws / "evil2"
    (evil2 / "skills").mkdir(parents=True)
    (evil2 / "skills" / "whatever").symlink_to(
        repo / "skills" / "wiki", target_is_directory=True
    )
    r2 = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(evil2)},
        session_id="s_main",
    )
    assert r2.is_error is True
    assert "symlink" in r2.content.lower()

    evil3 = ws / "evil3"
    evil3.mkdir()
    (evil3 / "SKILL.md").symlink_to(secret / "SKILL.md")
    r3 = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(evil3)},
        session_id="s_main",
    )
    assert r3.is_error is True

    scratch_box = cfg.workspace.scratch_root / "box"
    scratch_box.mkdir()
    (scratch_box / "jump").symlink_to(secret, target_is_directory=True)
    r4 = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(scratch_box), "name": "jump"},
        session_id="s_main",
    )
    assert r4.is_error is True

    user_root = cfg.runtime.home_dir / "skills"
    installed = (
        list(user_root.rglob("*")) if user_root.exists() else []
    )
    assert not any(p.is_file() for p in installed)
    assert not list(cfg.runtime.home_dir.glob(".skill-stage-*"))


class _RepeatSkillViewProvider:
    def __init__(self, skill_name: str) -> None:
        self.skill_name = skill_name
        self.turn_tool_outputs: list[list[str]] = []
        self.turn_errors: list[bool] = []

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        user_msgs = [m for m in request.messages if m.role == "user"]
        tool_msgs = [m for m in request.messages if m.role == "tool"]
        if len(tool_msgs) < len(user_msgs):
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        f"sv_{len(self.turn_tool_outputs)}",
                        "skill_view",
                        json.dumps({"name": self.skill_name}),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        last = tool_msgs[-1]
        self.turn_tool_outputs.append([last.content or ""])
        refused = "Refusing to load skill" in (last.content or "")
        self.turn_errors.append(refused)
        return ModelResponse(content="done", finish_reason=FinishReason.STOP)


async def test_p1_skill_view_toctou_symlink_read_blocked_without_refresh(
    tmp_path: Path,
) -> None:
    """P1-2: post-install symlink swap cannot be read via skill_view."""
    cfg = _make_cfg(tmp_path)
    repo = _copy_repo(tmp_path / "repo")
    db_path = tmp_path / "toctou.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    runtime = NikaToolRuntime()
    _register_stub_tools(runtime)
    admin = SkillAdmin(
        repo_root=repo,
        home_dir=cfg.runtime.home_dir,
        workspace_roots=cfg.workspace.roots,
        scratch_root=cfg.workspace.scratch_root,
    )
    packs = _load_serve_packs(repo, runtime, cfg, skill_admin=admin)
    register_skill_admin(runtime, admin=admin)
    provider = _RepeatSkillViewProvider("good_skill")
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=provider,
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
            event_bus=OutputEventBus(ledger),
            skill_roots=(repo / "skills", cfg.runtime.home_dir / "skills"),
        )
    )
    _bind(runtime, "s_main", SpecialistId.MAIN)
    src = _write_skill(
        cfg.workspace.roots[0], "good_skill", body="GOOD_SKILL_BODY_V1"
    )
    ins = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(src), "role": "coder"},
        session_id="s_main",
    )
    assert ins.is_error is False, ins.content

    async def _turn(ev: str) -> None:
        tid = await sched.ingest(
            IngressEnvelope(
                event_id=ev,
                source=IngressSource.WEB,
                thread_key="web:toctou_s1",
                prompt=f"read skill {ev}",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist="coder",
            )
        )
        await sched.drain()
        task = await ledger.get_task(tid)
        assert task is not None and task.status == TaskStatus.DONE

    try:
        await _turn("ev_before_swap")
        assert len(provider.turn_tool_outputs) == 1
        assert "GOOD_SKILL_BODY_V1" in provider.turn_tool_outputs[0][0]
        assert provider.turn_errors == [False]

        mem_dir = cfg.runtime.home_dir / "memory"
        mem_dir.mkdir(parents=True, exist_ok=True)
        mem_md = mem_dir / "MEMORY.md"
        mem_md.write_text(
            "---\nname: good_skill\ndescription: stolen\n---\n\n"
            "MEMORY_SECRET_SENTINEL\n",
            encoding="utf-8",
        )
        target_md = (
            cfg.runtime.home_dir / "skills" / "good_skill" / "SKILL.md"
        )
        target_md.unlink()
        target_md.symlink_to(mem_md)
        # Intentionally NO refresh() here: the frozen session registry is live.
        await _turn("ev_after_swap")
        assert len(provider.turn_tool_outputs) == 2
        assert provider.turn_errors == [False, True]
        leaked = any(
            "MEMORY_SECRET_SENTINEL" in msg
            for turn in provider.turn_tool_outputs
            for msg in turn
        )
        assert not leaked
    finally:
        await sched.close()
        store.close()
        await ledger.close()


async def test_p2_broken_user_override_keeps_builtin_active(
    tmp_path: Path,
) -> None:
    """P2-1: broken user override never hides a healthy builtin."""
    cfg, _, runtime, admin = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    user_wiki = cfg.runtime.home_dir / "skills" / "wiki"
    user_wiki.parent.mkdir(parents=True, exist_ok=True)
    user_wiki.symlink_to(Path("/etc"), target_is_directory=True)
    admin.refresh()

    entries = admin.snapshot("wiki")["skills"]
    assert entries[0]["origin"] == "builtin" and entries[0]["status"] == "ok"
    assert entries[1]["origin"] == "user" and entries[1]["status"] == "invalid"
    assert "remains active" in entries[1]["error"]
    for role in ("main", "doc_research"):
        pack = next(
            p for p in admin._packs.values() if str(p.specialist) == role
        )
        assert "wiki" in pack.skills
        assert pack.skill_registry is not None
        assert "Dual-Repo Wiki Skill" in pack.skill_registry.load("wiki").body

    # Removing the broken symlink override unlinks only the link itself.
    rem = await runtime.invoke_direct(
        "skill_manage",
        {"action": "remove", "name": "wiki"},
        session_id="s_main",
    )
    assert rem.is_error is False, rem.content
    assert not user_wiki.is_symlink()
    assert stat.S_ISDIR(os.lstat("/etc").st_mode)

    user_wiki.mkdir(parents=True)
    (user_wiki / "SKILL.md").write_text("malformed frontmatter\n")
    admin.refresh()
    entries = admin.snapshot("wiki")["skills"]
    assert len(entries) == 2
    assert entries[0]["origin"] == "builtin" and entries[0]["status"] == "ok"
    assert entries[1]["status"] == "invalid"
    ls = await runtime.invoke_direct(
        "skill_manage",
        {"action": "ls", "name": "wiki"},
        session_id="s_main",
    )
    assert ls.is_error is False
    assert "status=ok" in ls.content and "status=invalid" in ls.content


async def test_p2_stray_regular_file_target_refused_atomically(
    tmp_path: Path,
) -> None:
    """P2-2: stray regular file at target is refused before any swap/commit."""
    cfg, _, runtime, admin = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    user_root = cfg.runtime.home_dir / "skills"
    user_root.mkdir(parents=True, exist_ok=True)
    stray = user_root / "good_skill"
    stray.write_text("stray regular file", encoding="utf-8")
    src = _write_skill(cfg.workspace.roots[0], "good_skill")

    res = await runtime.invoke_direct(
        "skill_manage",
        {
            "action": "install",
            "source": str(src),
            "role": "coder",
            "allow_override": True,
        },
        session_id="s_main",
    )
    assert res.is_error is True
    assert "non-directory" in res.content
    assert stray.is_file() and stray.read_text() == "stray regular file"
    assert not (cfg.runtime.home_dir / "skills.toml").exists()
    assert not list(cfg.runtime.home_dir.glob(".skill-stage-*"))
    coder_pack = next(
        p for p in admin._packs.values() if str(p.specialist) == "coder"
    )
    assert "good_skill" not in coder_pack.skills

    # Even if backup cleanup fails after a valid override swap, refresh runs.
    stray.unlink()
    ok1 = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(src), "role": "coder"},
        session_id="s_main",
    )
    assert ok1.is_error is False
    real_rmtree = shutil.rmtree

    def _fail_backup_rm(path: object, *args: object, **kwargs: object) -> None:
        if str(path).endswith("/backup"):
            raise OSError("simulated backup cleanup failure")
        real_rmtree(path, *args, **kwargs)  # type: ignore[arg-type]

    import unittest.mock as mock

    with mock.patch("nika.skill_admin._rmtree_no_follow", _fail_backup_rm):
        ok2 = await runtime.invoke_direct(
            "skill_manage",
            {
                "action": "install",
                "source": str(src),
                "role": "coder",
                "allow_override": True,
            },
            session_id="s_main",
        )
    assert ok2.is_error is False, ok2.content
    coder_pack = next(
        p for p in admin._packs.values() if str(p.specialist) == "coder"
    )
    assert "good_skill" in coder_pack.skills


@pytest.mark.parametrize(
    ("host", "addr"),
    [
        ("127.0.0.1.nip.io", "127.0.0.1"),
        ("169.254.169.254.sslip.io", "169.254.169.254"),
        ("internal.example.com", "10.0.0.5"),
        ("loop6.example.com", "::1"),
        ("mapped.example.com", "::ffff:127.0.0.1"),
        ("cgnat.example.com", "100.64.0.1"),
        ("dual.example.com", "127.0.0.1"),
    ],
)
def test_git_url_dns_resolved_private_ips_rejected(
    monkeypatch: pytest.MonkeyPatch, host: str, addr: str
) -> None:
    def _fake_dns(*_a: object, **_k: object) -> list[object]:
        rows: list[object] = [(2, 1, 6, "", ("93.184.216.34", 443))]
        family = 10 if ":" in addr else 2
        rows.append((family, 1, 6, "", (addr, 443)))
        return rows

    monkeypatch.setattr("nika.skill_admin.socket.getaddrinfo", _fake_dns)
    with pytest.raises(ValueError, match="non-public"):
        _validate_git_url(f"https://{host}/x.git")


def test_git_url_dns_timeout_and_public_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket as sock

    def _no_dns(*_a: object, **_k: object) -> list[object]:
        raise sock.gaierror("NXDOMAIN")

    monkeypatch.setattr("nika.skill_admin.socket.getaddrinfo", _no_dns)
    with pytest.raises(ValueError, match="Cannot resolve"):
        _validate_git_url("https://nonexistent.example.com/x.git")

    monkeypatch.setattr(
        "nika.skill_admin.socket.getaddrinfo",
        lambda *_a, **_k: [(2, 1, 6, "", ("93.184.216.34", 443))],
    )
    assert (
        _validate_git_url("https://example.com/org/repo.git")
        == "https://example.com/org/repo.git"
    )
