"""Skill lifecycle, adversarial payloads, Web API, and live hot reload."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import http.server
import io
import json
import os
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import threading
import time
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
    SkillRegistry,
    SQLiteEventStore,
    ToolCall,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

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
from nika.core.tools import NikaToolRuntime
from nika.daemon.assembly import _load_serve_packs
from nika.im.feishu import FeishuAdapter, RecordedFeishuTransport
from nika.runtime.delivery import SchedulerDeps
from nika.runtime.events import OutputEventBus
from nika.runtime.scheduler import NikaScheduler
from nika.skills.skill_admin import (
    SKILL_MANAGE_SPEC,
    SkillAdmin,
    SkillConfigStore,
    _build_git_clone_argv,
    _validate_git_url,
    register_skill_admin,
)
from nika.skills.tool_admin import ToolGrantStore, register_tool_admin
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import REPO_ROOT, STATIC_URI, run_web_module
from tests.support.browser import chromium_bin, spawn_chromium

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
            db_path=tmp_path / "nika.storage.db",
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
    installed_md = cfg.runtime.home_dir / "skills" / "code_review" / "SKILL.md"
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
    assert set(snap["default_roles"]) == {"main", "doc_research"}
    main_pack = next(
        p for p in admin._packs.values() if str(p.specialist) == "main"
    )
    assert "wiki" in main_pack.skills
    assert main_pack.skill_registry is not None
    assert "USER_WIKI_OVERRIDE" in main_pack.skill_registry.load("wiki").body

    dis_doc = await runtime.invoke_direct(
        "skill_manage",
        {"action": "disable", "name": "wiki", "role": "doc_research"},
        session_id="s_main",
    )
    assert dis_doc.is_error is False
    assert admin.snapshot("wiki")["skills"][0]["enabled_roles"] == ["main"]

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
    assert snap["enabled_roles"] == ["main"]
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
        b"SKILL.md" if raw_name.startswith(b"SKILL.m") else placeholder.encode()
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
    entries.extend((f"f{i}.txt", b"x", 0o100644) for i in range(201))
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
                *[(f"part{i}.bin", chunk, 0o100644) for i in range(12)],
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


class _GitSmartHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    project_root = ""
    paths: list[str] = []

    def log_message(self, fmt: str, *args: object) -> None:
        del fmt, args

    def do_GET(self) -> None:
        type(self).paths.append(self.path)
        env = os.environ.copy()
        env.update(
            {
                "GIT_PROJECT_ROOT": self.project_root,
                "GIT_HTTP_EXPORT_ALL": "1",
                "PATH_INFO": self.path.split("?", 1)[0],
                "REQUEST_METHOD": self.command,
                "CONTENT_LENGTH": self.headers.get("Content-Length", "0"),
                "QUERY_STRING": self.path.partition("?")[2],
                "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            }
        )
        clen = int(self.headers.get("Content-Length", "0"))
        req_body = self.rfile.read(clen) if clen else b""
        proc = subprocess.run(
            ["git", "http-backend"],
            env=env,
            input=req_body,
            capture_output=True,
            timeout=10,
            check=True,
        )
        head, _, body = proc.stdout.partition(b"\r\n\r\n")
        status = 200
        headers: list[tuple[str, str]] = []
        for line in head.decode().splitlines():
            if ":" not in line:
                continue
            key, val = line.split(":", 1)
            if key.lower() == "status":
                status = int(val.strip().split()[0])
            elif key.lower() not in ("content-length", "connection"):
                headers.append((key, val.strip()))
        self.send_response(status)
        for key, val in headers:
            self.send_header(key, val)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(cwd),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            *args,
        ],
        check=True,
        capture_output=True,
    )


def _make_bare_skill_repo(
    root: Path, name: str, body: str, marker: Path | None = None
) -> None:
    work = root.with_suffix(".work")
    work.mkdir(parents=True)
    _git(work, "init", "-q")
    _write_skill(work / "skills", name, body=body)
    if marker is not None:
        hook = work / "hook_probe.sh"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
        hook.chmod(0o755)
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "init")
    _bare_clone(work, root)


def _bare_clone(work: Path, root: Path) -> None:
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(work), str(root)], check=True
    )


def _make_tls_certs(
    cert_dir: Path, cn: str, *, ca_cn: str = "TestSkillCA"
) -> tuple[Path, Path, Path]:
    cert_dir.mkdir(parents=True, exist_ok=True)
    ca_key, ca_crt = cert_dir / "ca.key", cert_dir / "ca.crt"
    srv_key, srv_csr, srv_crt = (
        cert_dir / "srv.key",
        cert_dir / "srv.csr",
        cert_dir / "srv.crt",
    )
    san = cert_dir / "san.ext"
    san.write_text(f"subjectAltName=DNS:{cn}\n", encoding="utf-8")
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(ca_key),
            "-out",
            str(ca_crt),
            "-days",
            "1",
            "-subj",
            f"/CN={ca_cn}",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(srv_key),
            "-out",
            str(srv_csr),
            "-subj",
            f"/CN={cn}",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            str(srv_csr),
            "-CA",
            str(ca_crt),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-out",
            str(srv_crt),
            "-days",
            "1",
            "-extfile",
            str(san),
        ],
        check=True,
        capture_output=True,
    )
    return ca_crt, srv_crt, srv_key


def _start_git_tls_server(
    serve_root: Path, srv_crt: Path, srv_key: Path, snis: list[str]
) -> tuple[http.server.ThreadingHTTPServer, int, type[_GitSmartHandler]]:
    handler = type(
        "BoundGitHandler",
        (_GitSmartHandler,),
        {"project_root": str(serve_root), "paths": []},
    )
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(srv_crt), str(srv_key))
    ctx.sni_callback = lambda _s, name, _c: snis.append(name or "")
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, int(httpd.server_address[1]), handler


async def test_real_git_clone_via_pinned_connect_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real git process clones Smart HTTP over TLS via pinned CONNECT proxy."""
    import nika.skills.skill_install as si

    cfg, _, runtime, admin = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    www = tmp_path / "www"
    www.mkdir()
    hook_marker = tmp_path / "hook_ran"
    _make_bare_skill_repo(www / "sub.git", "sub_skill", "SUB_SKILL_BODY")
    _make_bare_skill_repo(
        www / "org.git", "git_skill", "FROM_REAL_GIT_TLS", hook_marker
    )
    _git(
        www / "org.work",
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(www / "sub.git"),
        "skills/vendor_sub",
    )
    _git(www / "org.work", "commit", "-q", "-m", "add submodule")
    shutil.rmtree(www / "org.git")
    _bare_clone(www / "org.work", www / "org.git")

    ca_crt, srv_crt, srv_key = _make_tls_certs(
        tmp_path / "certs", "public.example.com"
    )
    snis: list[str] = []
    httpd, port, handler = _start_git_tls_server(www, srv_crt, srv_key, snis)
    port_override = [port]
    dns_calls: list[str] = []

    def _fake_dns(host: object, *_a: object, **_k: object) -> list[object]:
        dns_calls.append(str(host))
        if host == "public.example.com":
            return [(socket.AF_INET, 1, 6, "", ("127.0.0.1", 443))]
        return [(socket.AF_INET, 1, 6, "", ("127.0.0.2", 443))]

    orig_init = si._PinnedConnectProxy.__init__

    def _proxy_init(
        self: object, hostname: str, ip: str, port: int = 443
    ) -> None:
        orig_init(
            self,
            hostname,
            ip,
            port,
            dial_port=port_override[0],  # type: ignore[arg-type]
        )

    monkeypatch.setattr(socket, "getaddrinfo", _fake_dns)
    monkeypatch.setattr(si, "_is_non_global_ip", lambda _ip: False)
    monkeypatch.setattr(si._PinnedConnectProxy, "__init__", _proxy_init)
    monkeypatch.setenv("GIT_SSL_CAINFO", str(ca_crt))
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_crt))
    monkeypatch.setenv("HTTPS_PROXY", "http://169.254.169.254:9")
    monkeypatch.setenv("NIKA_TEST_SECRET_TOKEN", "should_be_stripped")
    try:
        res = await runtime.invoke_direct(
            "skill_manage",
            {
                "action": "install",
                "source": "https://public.example.com/org.git",
                "name": "git_skill",
                "role": "coder",
            },
            session_id="s_main",
        )
        assert res.is_error is False, res.content
        assert "public.example.com" in snis
        assert any(
            "info/refs?service=git-upload-pack" in p for p in handler.paths
        )
        assert "127.0.0.1" not in dns_calls
        sdir = cfg.runtime.home_dir / "skills" / "git_skill"
        assert "FROM_REAL_GIT_TLS" in (sdir / "SKILL.md").read_text()
        assert not (sdir / ".git").exists()
        assert not (sdir / "skills" / "vendor_sub" / "SKILL.md").exists()
        assert not hook_marker.exists()
        assert not list(cfg.runtime.home_dir.glob(".skill-stage-*"))

        # Untrusted CA + wrong hostname must fail TLS certificate verification
        # after SNI is presented, before any Smart HTTP request is sent.
        bad_ca, bad_crt, bad_key = _make_tls_certs(
            tmp_path / "bad_certs",
            "wrong.example.com",
            ca_cn="UntrustedSkillCA",
        )
        del bad_ca
        bad_snis: list[str] = []
        httpd2, port2, bad_handler = _start_git_tls_server(
            www, bad_crt, bad_key, bad_snis
        )
        port_override[0] = port2
        try:
            bad = await runtime.invoke_direct(
                "skill_manage",
                {
                    "action": "install",
                    "source": "https://public.example.com/org.git",
                    "name": "git_skill",
                    "allow_override": True,
                },
                session_id="s_main",
            )
            assert bad.is_error is True
            assert "public.example.com" in bad_snis
            assert "certificate" in bad.content.lower(), bad.content
            assert bad_handler.paths == []
            assert "FROM_REAL_GIT_TLS" in (sdir / "SKILL.md").read_text()
            assert ".skill-stage-" not in bad.content
        finally:
            httpd2.shutdown()
            httpd2.server_close()
    finally:
        httpd.shutdown()
        httpd.server_close()


async def test_git_dns_rebinding_never_dials_second_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Connector dials only the validated destination, never a later DNS answer."""
    import nika.skills.skill_install as si

    cfg, _, runtime, _ = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    www = tmp_path / "internal_www"
    www.mkdir()
    _make_bare_skill_repo(
        www / "internal.git", "internal_secret", "INTERNAL_SECRET_BODY"
    )
    ca_crt, srv_crt, srv_key = _make_tls_certs(
        tmp_path / "certs", "rebind.example.com"
    )
    snis: list[str] = []
    httpd, port, handler = _start_git_tls_server(www, srv_crt, srv_key, snis)

    # Reserve and close a loopback port so dialing the approved address fails closed.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = int(probe.getsockname()[1])

    # Controlled resolver using RFC 5737 documentation addresses: first answer is
    # the validated destination; any later answer maps to the decoy listener.
    approved_ip = "203.0.113.10"
    second_ip = "203.0.113.20"
    dns_hosts: list[str] = []

    def _controlled_dns(
        host: object, *_a: object, **_k: object
    ) -> list[object]:
        dns_hosts.append(str(host))
        ip = approved_ip if len(dns_hosts) == 1 else second_ip
        return [(socket.AF_INET, 1, 6, "", (ip, 443))]

    orig_init = si._PinnedConnectProxy.__init__
    proxy_targets: list[tuple[str, str, int]] = []

    def _recording_init(
        self: si._PinnedConnectProxy, h: str, ip: str, p: int = 443
    ) -> None:
        proxy_targets.append((h, ip, p))
        orig_init(
            self, h, ip, p, dial_port=port if ip != approved_ip else closed_port
        )

    monkeypatch.setattr(socket, "getaddrinfo", _controlled_dns)
    monkeypatch.setattr(si, "_is_non_global_ip", lambda _ip: False)
    monkeypatch.setattr(si._PinnedConnectProxy, "__init__", _recording_init)
    monkeypatch.setenv("GIT_SSL_CAINFO", str(ca_crt))
    try:
        res = await runtime.invoke_direct(
            "skill_manage",
            {
                "action": "install",
                "source": "https://rebind.example.com/internal.git",
            },
            session_id="s_main",
        )
        assert res.is_error is True
        assert handler.paths == []
        assert snis == []
        installed = cfg.runtime.home_dir / "skills" / "internal_secret"
        assert not installed.exists()
        assert dns_hosts == ["rebind.example.com"]
        assert proxy_targets == [("rebind.example.com", approved_ip, 443)]
        assert not list(cfg.runtime.home_dir.glob(".skill-stage-*"))
    finally:
        httpd.shutdown()
        httpd.server_close()


async def test_pinned_connect_proxy_rejects_unapproved_connect_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CONNECT requests for a non-target host are refused without dialing out."""
    import nika.skills.skill_install as si

    dialed: list[tuple[str, int]] = []

    real_connect = socket.socket.connect

    def _fake_connect(sock: socket.socket, address: tuple[str, int]) -> None:
        if address[0] != "127.0.0.1":
            dialed.append(address)
            raise OSError("unexpected upstream dial")
        real_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", _fake_connect)
    async with si._PinnedConnectProxy(
        "approved.example.com", "203.0.113.10"
    ) as proxy:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
        try:
            writer.write(
                b"CONNECT other.example.com:443 HTTP/1.1\r\n"
                b"Host: other.example.com:443\r\n\r\n"
            )
            with contextlib.suppress(ConnectionResetError, BrokenPipeError):
                await writer.drain()
            status = await asyncio.wait_for(reader.readline(), timeout=5)
            assert status.startswith(b"HTTP/1.1 403")
        finally:
            writer.close()
            with contextlib.suppress(ConnectionResetError, OSError):
                await writer.wait_closed()
    assert dialed == []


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
        cfg.workspace.roots[0],
        "wiki_helper",
        requires_tools="[feishu_doc, read]",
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
        {"action": "grant", "tool": "feishu_doc", "role": "coder"},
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
        {"action": "revoke", "tool": "feishu_doc", "role": "coder"},
        session_id="s_main",
    )
    assert rev.is_error is False
    coder_pack = next(
        p for p in admin._packs.values() if str(p.specialist) == "coder"
    )
    assert "wiki_helper" not in coder_pack.skills
    snap = admin.snapshot("wiki_helper")["skills"][0]
    assert "feishu_doc" in snap["missing_tools_by_role"]["coder"]


async def test_authz_consult_and_cross_role_denied(tmp_path: Path) -> None:
    cfg, _, runtime, _ = _make_stack(tmp_path, skill_roles=("main", "coder"))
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
        "    missing_tools_by_role: { coder: ['wiki'], main: ['wiki'] },\n"
        "    has_scripts: false,\n"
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
    assert out["coderDisabled"] is False
    assert out["coderChecked"] is True
    assert "wiki" in out["coderTitle"]
    assert out["mainDisabled"] is True


class _LiveCoderProvider:
    """Capture system/user prompts per session and optionally load skills."""

    def __init__(self, skill_name: str = "live_coder_skill") -> None:
        self.skill_name = skill_name
        self.prompts: dict[str, list[str]] = {}
        self.user_prompts: dict[str, list[str]] = {}
        self.tool_outputs: list[str] = []
        self.call_skill_view = False

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_prompt = request.messages[0].content or ""
        self.prompts.setdefault(request.session_id, []).append(sys_prompt)
        users = [m.content or "" for m in request.messages if m.role == "user"]
        last_user = users[-1] if users else ""
        seen = self.user_prompts.setdefault(request.session_id, [])
        if not seen or seen[-1] != last_user:
            seen.append(last_user)
        tool_msgs = [
            m.content or "" for m in request.messages if m.role == "tool"
        ]
        self.tool_outputs.extend(tool_msgs)
        if self.call_skill_view and len(tool_msgs) < len(users):
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "sv_1",
                        "skill_view",
                        json.dumps({"name": self.skill_name}),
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


async def test_live_resident_session_hot_reload_keeps_frozen_system_prompt(
    tmp_path: Path,
) -> None:
    """Same resident session sees install/override/remove on the next turn."""
    cfg = _make_cfg(tmp_path)
    repo = _copy_repo(tmp_path / "repo")
    repo_digest_before = _tree_digest(repo)
    storage_db = tmp_path / "live.db"
    ledger = NikaLedger(storage_db)
    store = SQLiteEventStore(str(storage_db))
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
            skill_roots=(repo / "skills", cfg.runtime.home_dir / "skills"),
        )
    )
    _bind(runtime, "s_admin_main", SpecialistId.MAIN)

    async def _turn(ev: str) -> str:
        tid = await sched.ingest(
            IngressEnvelope(
                event_id=ev,
                source=IngressSource.WEB,
                thread_key="web:coder_resident",
                prompt=f"run {ev}",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist="coder",
            )
        )
        await sched.drain()
        task = await ledger.get_task(tid)
        assert task is not None and task.status == TaskStatus.DONE
        return task.session_id

    try:
        s0 = await _turn("ev_t1")
        frozen_sys = provider.prompts[s0][0]
        assert "Available Skills:" not in frozen_sys
        assert "live_coder_skill" not in provider.user_prompts[s0][0]

        src = _write_skill(
            cfg.workspace.roots[0],
            "live_coder_skill",
            description="Live hot-reload coder playbook",
            body="LIVE_SKILL_SENTINEL_42\nStep 1: verify.",
        )
        ins = await runtime.invoke_direct(
            "skill_manage",
            {"action": "install", "source": str(src), "role": "coder"},
            session_id="s_admin_main",
        )
        assert ins.is_error is False, ins.content

        provider.call_skill_view = True
        s1 = await _turn("ev_t2")
        provider.call_skill_view = False
        assert s1 == s0
        assert provider.prompts[s0][1] == frozen_sys
        assert "Available Skills:" in provider.user_prompts[s0][1]
        assert (
            "- live_coder_skill: Live hot-reload coder playbook"
            in provider.user_prompts[s0][1]
        )
        assert any(
            "LIVE_SKILL_SENTINEL_42" in out for out in provider.tool_outputs
        ), provider.tool_outputs

        # Override updates next-turn description AND skill_view body together.
        src_v2 = _write_skill(
            cfg.workspace.roots[0] / "v2",
            "live_coder_skill",
            description="Updated V2 description",
            body="LIVE_SKILL_SENTINEL_V2",
        )
        provider.tool_outputs.clear()
        ov = await runtime.invoke_direct(
            "skill_manage",
            {
                "action": "install",
                "source": str(src_v2),
                "allow_override": True,
            },
            session_id="s_admin_main",
        )
        assert ov.is_error is False, ov.content
        provider.call_skill_view = True
        await _turn("ev_t3")
        provider.call_skill_view = False
        assert provider.prompts[s0][2] == frozen_sys
        assert (
            "- live_coder_skill: Updated V2 description"
            in (provider.user_prompts[s0][2])
        )
        assert any(
            "LIVE_SKILL_SENTINEL_V2" in out for out in provider.tool_outputs
        )

        # Removing hides it from the very next turn on the same session.
        rem = await runtime.invoke_direct(
            "skill_manage",
            {"action": "remove", "name": "live_coder_skill"},
            session_id="s_admin_main",
        )
        assert rem.is_error is False
        await _turn("ev_t4")
        assert provider.prompts[s0][3] == frozen_sys
        assert "live_coder_skill" not in provider.user_prompts[s0][3]
        assert all(p == frozen_sys for p in provider.prompts[s0])
        assert _tree_digest(repo) == repo_digest_before
    finally:
        await sched.close()
        store.close()
        await ledger.close()


def test_web_settings_skills_tab_switches_panels() -> None:
    from nika.web.web_ui import load_web_asset

    html = load_web_asset("index.html")
    assert 'id="settingsTabSkills"' in html
    assert 'id="skillsCfgPanel"' in html and 'id="skillsCfgList"' in html
    js = (REPO_ROOT / "src/nika/web/static/skill_settings.js").read_text(
        encoding="utf-8"
    )
    assert "innerHTML" not in js

    out = run_web_module(
        f"import {{ switchSettingsTab }} from '{STATIC_URI}model_settings.js';\n"
        "const hidden = (id) =>\n"
        "  fakeDoc.getElementById(id).classList.contains('hidden');\n"
        "const active = (id) =>\n"
        "  fakeDoc.getElementById(id).classList.contains('active');\n"
        "switchSettingsTab(fakeDoc, 'skills');\n"
        "const skillsShown = !hidden('skillsCfgPanel')\n"
        "  && hidden('modelCfgBody')\n"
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
        assert "hup_skill" in provider.user_prompts[task2.session_id][0]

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
        assert "hup_skill" in provider.user_prompts[sid0][-1]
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
    installed = list(user_root.rglob("*")) if user_root.exists() else []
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
        target_md = cfg.runtime.home_dir / "skills" / "good_skill" / "SKILL.md"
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
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    user_wiki.symlink_to(outside_dir, target_is_directory=True)
    admin.refresh()

    entries = admin.snapshot("wiki")["skills"]
    assert len(entries) == 1
    assert entries[0]["origin"] == "builtin" and entries[0]["status"] == "ok"
    assert "remains active" in entries[0]["shadow_error"]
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
    assert stat.S_ISDIR(os.lstat(outside_dir).st_mode)

    user_wiki.mkdir(parents=True)
    (user_wiki / "SKILL.md").write_text("malformed frontmatter\n")
    admin.refresh()
    entries = admin.snapshot("wiki")["skills"]
    assert len(entries) == 1
    assert entries[0]["origin"] == "builtin" and entries[0]["status"] == "ok"
    assert "invalid user override ignored" in entries[0]["shadow_error"]
    ls = await runtime.invoke_direct(
        "skill_manage",
        {"action": "ls", "name": "wiki"},
        session_id="s_main",
    )
    assert ls.is_error is False
    assert "status=ok" in ls.content and "shadow_error=" in ls.content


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

    with mock.patch(
        "nika.skills.skill_admin._rmtree_no_follow", _fail_backup_rm
    ):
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

    monkeypatch.setattr("nika.skills.skill_admin.socket.getaddrinfo", _fake_dns)
    with pytest.raises(ValueError, match="non-public"):
        _validate_git_url(f"https://{host}/x.git")


def test_git_url_dns_timeout_and_public_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket as sock

    def _no_dns(*_a: object, **_k: object) -> list[object]:
        raise sock.gaierror("NXDOMAIN")

    monkeypatch.setattr("nika.skills.skill_admin.socket.getaddrinfo", _no_dns)
    with pytest.raises(ValueError, match="Cannot resolve"):
        _validate_git_url("https://nonexistent.example.com/x.git")

    monkeypatch.setattr(
        "nika.skills.skill_admin.socket.getaddrinfo",
        lambda *_a, **_k: [(2, 1, 6, "", ("93.184.216.34", 443))],
    )
    assert (
        _validate_git_url("https://example.com/org/repo.git")
        == "https://example.com/org/repo.git"
    )


async def test_disable_invalid_user_skill_allowed(tmp_path: Path) -> None:
    cfg, _, runtime, admin = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    src = _write_skill(cfg.workspace.roots[0], "fragile")
    ins = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(src), "role": "coder"},
        session_id="s_main",
    )
    assert ins.is_error is False
    (cfg.runtime.home_dir / "skills" / "fragile" / "SKILL.md").write_text(
        "corrupted without frontmatter", encoding="utf-8"
    )
    admin.refresh()
    snap = admin.snapshot("fragile")["skills"][0]
    assert snap["status"] == "invalid"
    assert snap["enabled_roles"] == ["coder"]
    en_bad = await runtime.invoke_direct(
        "skill_manage",
        {"action": "enable", "name": "fragile", "role": "main"},
        session_id="s_main",
    )
    assert en_bad.is_error is True
    dis = await runtime.invoke_direct(
        "skill_manage",
        {"action": "disable", "name": "fragile", "role": "coder"},
        session_id="s_main",
    )
    assert dis.is_error is False, dis.content
    assert admin.snapshot("fragile")["skills"][0]["enabled_roles"] == []


async def test_event_loop_not_blocked_and_pin_skips_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_cfg(tmp_path)
    repo = _copy_repo(tmp_path / "repo")
    runtime = NikaToolRuntime()
    _register_stub_tools(runtime)
    admin = SkillAdmin(
        repo_root=repo,
        home_dir=cfg.runtime.home_dir,
        workspace_roots=cfg.workspace.roots,
    )
    _load_serve_packs(repo, runtime, cfg, skill_admin=admin)
    register_skill_admin(runtime, admin=admin)
    _bind(runtime, "s_main")
    src = _write_skill(cfg.workspace.roots[0], "loop_skill")
    await admin.install(str(src))
    refreshes = 0

    def _counting_refresh() -> None:
        nonlocal refreshes
        refreshes += 1
        admin.refresh()

    register_tool_admin(
        runtime,
        store=ToolGrantStore(cfg.runtime.home_dir / "tool_grants.toml"),
        on_change=_counting_refresh,
    )
    gaps: list[float] = []
    stop = asyncio.Event()

    async def _heartbeat() -> None:
        while not stop.is_set():
            t0 = time.perf_counter()
            await asyncio.sleep(0.02)
            gaps.append((time.perf_counter() - t0) * 1000)

    hb = asyncio.create_task(_heartbeat())
    await asyncio.sleep(0.03)
    try:
        r_pin = await runtime.invoke_direct(
            "tool_manage",
            {"action": "pin", "tool": "wiki", "role": "main"},
            session_id="s_main",
        )
        assert r_pin.is_error is False
        assert refreshes == 0
        r_en = await runtime.invoke_direct(
            "skill_manage",
            {"action": "enable", "name": "loop_skill", "role": "coder"},
            session_id="s_main",
        )
        assert r_en.is_error is False
        r_rm = await runtime.invoke_direct(
            "skill_manage",
            {"action": "remove", "name": "loop_skill"},
            session_id="s_main",
        )
        assert r_rm.is_error is False
        await asyncio.sleep(0.03)
    finally:
        stop.set()
        await hb
    assert max(gaps) < 150.0, f"event loop stalled: {max(gaps):.1f}ms"


async def test_symlinked_home_dir_and_attachments_zip_install(
    tmp_path: Path,
) -> None:
    cfg = _make_cfg(tmp_path)
    repo = _copy_repo(tmp_path / "repo")
    real_home = tmp_path / "data_disk" / "nika_home"
    real_home.mkdir(parents=True)
    linked_home = tmp_path / "linked_home"
    linked_home.symlink_to(real_home, target_is_directory=True)
    att = cfg.runtime.attachments_dir / "sess1"
    att.mkdir(parents=True)
    archive = att / "uploaded.zip"
    archive.write_bytes(
        _zip_bytes([("SKILL.md", _skill_md_bytes("uploaded_skill"), 0o100644)])
    )
    runtime = NikaToolRuntime()
    _register_stub_tools(runtime)
    admin = SkillAdmin(
        repo_root=repo,
        home_dir=linked_home,
        workspace_roots=cfg.workspace.roots,
        scratch_root=cfg.workspace.scratch_root,
        attachments_dir=cfg.runtime.attachments_dir,
    )
    packs = _load_serve_packs(repo, runtime, cfg, skill_admin=admin)
    register_skill_admin(runtime, admin=admin)
    _bind(runtime, "s_main")

    res = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(archive), "role": "coder"},
        session_id="s_main",
    )
    assert res.is_error is False, res.content
    installed = real_home / "skills" / "uploaded_skill" / "SKILL.md"
    assert installed.is_file()

    # Secrets elsewhere inside home_dir remain off-limits as install sources.
    secret = _write_skill(real_home / "private", "secret_skill")
    denied = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(secret)},
        session_id="s_main",
    )
    assert denied.is_error is True

    # skill_view works across the symlinked home_dir.
    coder_pack = next(p for p in packs.values() if str(p.specialist) == "coder")
    assert coder_pack.skill_registry is not None
    from nika.skills.skill_admin import safe_skill_view

    view = safe_skill_view(
        coder_pack.skill_registry,
        allowed_roots=(repo / "skills", linked_home / "skills"),
    )
    loaded = view({"name": "uploaded_skill"}, None)
    assert loaded.is_error is False
    assert "ZIPPED" in loaded.content


async def test_errors_redact_paths_and_stale_staging_cleaned(
    tmp_path: Path,
) -> None:
    cfg, repo, runtime, admin = _make_stack(tmp_path)
    home = cfg.runtime.home_dir
    orphan = home / ".skill-stage-orphan123" / "payload"
    orphan.mkdir(parents=True)
    (orphan / "junk.txt").write_text("junk", encoding="utf-8")
    admin2 = SkillAdmin(
        repo_root=repo,
        home_dir=home,
        workspace_roots=cfg.workspace.roots,
    )
    assert not (home / ".skill-stage-orphan123").exists()

    bad = home / "skills" / "broken_paths"
    bad.mkdir(parents=True)
    (bad / "SKILL.md").write_text("no frontmatter\n", encoding="utf-8")
    (home / "skills.toml").write_text("[skills.\nbroken", encoding="utf-8")
    admin2.refresh()
    snap = admin2.snapshot()
    assert str(home) not in snap["registry_error"]
    assert str(home) not in json.dumps(snap)
    assert str(repo) not in json.dumps(snap)

    auth = SingleUserAuth.from_plaintext("pass-123")
    adapter = FeishuAdapter(
        scheduler=None,  # type: ignore[arg-type]
        allowlist=frozenset(),
        transport=RecordedFeishuTransport(),
    )
    app = create_http_app(
        HttpDaemonDeps(feishu_adapter=adapter, auth=auth, skill_admin=admin2)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test.local"
    ) as client:
        client.cookies.set(
            "nika_session", auth.login("127.0.0.1", "pass-123").token
        )
        resp = await client.post(
            "/api/skills/toggle",
            json={"name": "wiki", "role": "coder", "enabled": True},
        )
        assert resp.status_code == 400
        assert str(home) not in resp.text
        listing = await client.get("/api/skills")
        assert str(home) not in listing.text
        assert str(repo) not in listing.text
    del runtime


async def test_skill_view_rejects_oversized_and_invalid_utf8(
    tmp_path: Path,
) -> None:
    from nika.skills.skill_admin import safe_skill_view

    cfg, repo, runtime, admin = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    src = _write_skill(cfg.workspace.roots[0], "mutable_skill")
    ins = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(src), "role": "coder"},
        session_id="s_main",
    )
    assert ins.is_error is False
    coder_pack = next(
        p for p in admin._packs.values() if str(p.specialist) == "coder"
    )
    assert coder_pack.skill_registry is not None
    view = safe_skill_view(
        coder_pack.skill_registry,
        allowed_roots=(repo / "skills", cfg.runtime.home_dir / "skills"),
    )
    md = cfg.runtime.home_dir / "skills" / "mutable_skill" / "SKILL.md"
    md.write_bytes(b"\xff\xfeinvalid-utf8")
    bad_utf8 = view({"name": "mutable_skill"}, None)
    assert bad_utf8.is_error is True and "UTF-8" in bad_utf8.content

    md.write_text(
        "---\nname: mutable_skill\ndescription: d\n---\n" + "x" * (300 * 1024),
        encoding="utf-8",
    )
    too_big = view({"name": "mutable_skill"}, None)
    assert too_big.is_error is True and "256 KiB" in too_big.content
    assert str(cfg.runtime.home_dir) not in too_big.content


def test_frontend_toggle_failure_keeps_error_after_rollback() -> None:
    snapshot = {
        "ok": True,
        "roles": ["main", "coder"],
        "skills": [
            {
                "name": "demo",
                "origin": "user",
                "status": "ok",
                "description": "d",
                "error": "",
                "warning": "",
                "enabled_roles": [],
                "default_roles": [],
                "requires_tools": [],
                "missing_tools_by_role": {},
                "has_scripts": False,
            }
        ],
    }
    out = run_web_module(
        "import { SkillSettingsController } from "
        f"'{STATIC_URI}skill_settings.js';\n"
        f"const snap = {json.dumps(snapshot)};\n"
        "let calls = 0;\n"
        "const api = async (url) => {\n"
        "  calls += 1;\n"
        "  if (url.endsWith('/toggle')) {\n"
        "    return { ok: false, status: 400, "
        "json: async () => ({ ok: false, error: '缺少工具 wiki' }) };\n"
        "  }\n"
        "  return { ok: true, status: 200, json: async () => snap };\n"
        "};\n"
        "const ctl = new SkillSettingsController(fakeDoc, {}, { api });\n"
        "await ctl.load();\n"
        "await ctl.toggle('demo', 'coder', true, null);\n"
        "const status = fakeDoc.getElementById('skillsCfgStatus');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  calls, text: status.textContent,\n"
        "  isErr: status.classList.contains('err-text'),\n"
        "}));"
    )
    assert out["calls"] == 3
    assert out["isErr"] is True
    assert "缺少工具 wiki" in out["text"]


def test_frontend_stale_toggle_response_discarded() -> None:
    old_snap = {
        "ok": True,
        "roles": ["coder"],
        "skills": [
            {
                "name": "demo",
                "origin": "user",
                "status": "ok",
                "description": "OLD",
                "enabled_roles": ["coder"],
            }
        ],
    }
    new_snap = {
        "ok": True,
        "roles": ["coder"],
        "skills": [
            {
                "name": "demo",
                "origin": "user",
                "status": "ok",
                "description": "NEW",
                "enabled_roles": [],
            }
        ],
    }
    out = run_web_module(
        "import { SkillSettingsController } from "
        f"'{STATIC_URI}skill_settings.js';\n"
        f"const oldSnap = {json.dumps(old_snap)};\n"
        f"const newSnap = {json.dumps(new_snap)};\n"
        "let releaseOld;\n"
        "const gate = new Promise((r) => { releaseOld = r; });\n"
        "const api = async (url) => {\n"
        "  if (url.endsWith('/toggle')) {\n"
        "    await gate;\n"
        "    return { ok: true, status: 200, json: async () => oldSnap };\n"
        "  }\n"
        "  return { ok: true, status: 200, json: async () => newSnap };\n"
        "};\n"
        "const ctl = new SkillSettingsController(fakeDoc, {}, { api });\n"
        "const pending = ctl.toggle('demo', 'coder', true, null);\n"
        "await ctl.load();\n"
        "releaseOld();\n"
        "await pending;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  text: fakeDoc.getElementById('skillsCfgList').textContent,\n"
        "}));"
    )
    assert "NEW" in out["text"]
    assert "OLD" not in out["text"]


def _open_fd_count() -> int:
    import os
    import subprocess

    proc_fd = Path("/proc/self/fd")
    if proc_fd.is_dir():
        return len(os.listdir(proc_fd))
    out = subprocess.check_output(["lsof", "-p", str(os.getpid())], text=True)
    return len(out.splitlines())


async def test_git_clone_cancel_with_silent_upstream_no_hang_or_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling clone against a keep-alive peer unwinds with no leaks."""
    import nika.skills.skill_install as si

    cfg = _make_cfg(tmp_path)
    repo = _copy_repo(tmp_path / "repo")
    runtime = NikaToolRuntime()
    _register_stub_tools(runtime)
    admin = SkillAdmin(
        repo_root=repo,
        home_dir=cfg.runtime.home_dir,
        workspace_roots=cfg.workspace.roots,
    )
    _load_serve_packs(repo, runtime, cfg, skill_admin=admin)
    upstream_tasks: set[asyncio.Task[None]] = set()

    async def _silent_upstream(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            upstream_tasks.add(task)
        try:
            await asyncio.Event().wait()
        finally:
            writer.close()

    usrv = await asyncio.start_server(_silent_upstream, "127.0.0.1", 0)
    port = int(usrv.sockets[0].getsockname()[1])
    orig_init = si._PinnedConnectProxy.__init__

    async def _fake_resolve(_host: str) -> str:
        return "127.0.0.1"

    monkeypatch.setattr(si, "_resolve_public_git_ip", _fake_resolve)
    monkeypatch.setattr(
        si._PinnedConnectProxy,
        "__init__",
        lambda self, h, ip, p=443: orig_init(self, h, ip, p, dial_port=port),
    )
    await asyncio.sleep(0.05)
    fds_before = _open_fd_count()
    try:
        cancel = asyncio.Event()
        install_task = asyncio.create_task(
            admin.install("https://example.com/x.git", cancel=cancel)
        )
        await asyncio.sleep(0.2)
        t0 = time.perf_counter()
        cancel.set()
        with pytest.raises(ValueError, match="cancelled"):
            await asyncio.wait_for(install_task, timeout=1.0)
        assert time.perf_counter() - t0 < 0.8
        await asyncio.sleep(0.1)
        leftover = [
            t
            for t in asyncio.all_tasks()
            if t is not asyncio.current_task() and t not in upstream_tasks
        ]
        assert leftover == []
        # Only the intentionally stuck upstream server's own accepted socket
        # remains open; the proxy must hold zero tasks and zero extra fds.
        extra_fds = _open_fd_count() - fds_before
        assert extra_fds <= len(upstream_tasks)
        assert not list(cfg.runtime.home_dir.glob(".skill-stage-*"))
    finally:
        for t in upstream_tasks:
            t.cancel()
        if upstream_tasks:
            await asyncio.gather(*upstream_tasks, return_exceptions=True)
        await asyncio.sleep(0.05)
        assert _open_fd_count() == fds_before
        usrv.close()
        await usrv.wait_closed()


async def test_refresh_race_degrades_per_item_and_install_checks_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nextloop import SkillError

    import nika.skills.skill_admin as sa

    cfg, _, runtime, admin = _make_stack(tmp_path)
    _bind(runtime, "s_main")

    # An on-disk directory not yet in _catalog must still require override.
    stray_dir = cfg.runtime.home_dir / "skills" / "disk_only"
    stray_dir.mkdir(parents=True)
    (stray_dir / "SKILL.md").write_text("stray", encoding="utf-8")
    src = _write_skill(cfg.workspace.roots[0], "disk_only")
    denied = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(src)},
        session_id="s_main",
    )
    assert denied.is_error is True
    assert "allow_override" in denied.content

    # Transient SkillRegistry failure after disk commit must not KeyError.
    src2 = _write_skill(cfg.workspace.roots[0], "race_skill")

    real_reg = SkillRegistry
    calls = 0

    def _flaky_reg(paths: Sequence[str], **kw: object) -> object:
        nonlocal calls
        if any("/skills/race_skill/" in str(p) for p in paths):
            calls += 1
            if calls == 1:
                raise SkillError("vanished mid-refresh")
        return real_reg(paths, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(sa, "SkillRegistry", _flaky_reg)
    ok = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(src2), "role": "coder"},
        session_id="s_main",
    )
    assert ok.is_error is False, ok.content
    assert admin.snapshot("race_skill")["skills"][0]["status"] == "ok"
    assert (
        cfg.runtime.home_dir / "skills" / "race_skill" / "SKILL.md"
    ).is_file()


async def test_check_config_pack_load_keeps_team_ops_without_false_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from nika.daemon.assembly import build_configured_serve_runtime
    from nika.workspace.extensions import FilesystemExtensionEngine

    cfg = _make_cfg(tmp_path)
    repo = _copy_repo(tmp_path / "repo")
    db = tmp_path / "check.db"
    ledger = NikaLedger(db)
    store = SQLiteEventStore(str(db))
    try:
        async with httpx.AsyncClient() as client:
            with caplog.at_level("WARNING", logger="nika.skills.skill_admin"):
                configured = build_configured_serve_runtime(
                    repo_root=repo,
                    cfg=cfg,
                    store=store,
                    ledger=ledger,
                    extension_engine=FilesystemExtensionEngine(
                        cfg.runtime.extensions_dir
                    ),
                    env={},
                    callback_http=client,
                    lark_cli_available=True,
                )
        main_pack = next(
            p for p in configured.packs.values() if str(p.specialist) == "main"
        )
        assert "team_ops" in main_pack.skills
        assert "Skipping skill team_ops" not in caplog.text
    finally:
        store.close()
        await ledger.close()


async def test_session_ctl_recent_and_inspect_strip_skills_block(
    tmp_path: Path,
) -> None:
    """session_ctl previews show user text, not the Available Skills block."""
    from nika.runtime.sessions import register_session_tools

    cfg = _make_cfg(tmp_path)
    repo = _copy_repo(tmp_path / "repo")
    db_path = tmp_path / "sess_preview.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    runtime = NikaToolRuntime()
    _register_stub_tools(
        runtime, [t for t in _ALL_TEST_TOOLS if t != "session_ctl"]
    )
    register_session_tools(runtime, store, ledger)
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
            skill_roots=(repo / "skills", cfg.runtime.home_dir / "skills"),
        )
    )
    try:
        tid = await sched.ingest(
            IngressEnvelope(
                event_id="ev_preview_1",
                source=IngressSource.WEB,
                thread_key="web:preview_skills",
                prompt="请帮我检查这个仓库的代码质量",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist="main",
            )
        )
        await sched.drain()
        task = await ledger.get_task(tid)
        assert task is not None and task.status == TaskStatus.DONE
        sid = task.session_id
        assert "Available Skills:" in provider.user_prompts[sid][0]

        _bind(runtime, "s_observer", SpecialistId.MAIN)
        recent = await runtime.invoke_direct(
            "session_ctl", {"action": "recent"}, session_id="s_observer"
        )
        assert recent.is_error is False, recent.content
        assert sid in recent.content
        assert "first_user: Available Skills:" not in recent.content
        assert "Available Skills:" not in recent.content
        assert "请帮我检查这个仓库的代码质量" in recent.content

        inspect = await runtime.invoke_direct(
            "session_ctl",
            {"action": "inspect", "session_id": sid},
            session_id="s_observer",
        )
        assert inspect.is_error is False, inspect.content
        assert "User: Available Skills:" not in inspect.content
        assert "请帮我检查这个仓库的代码质量" in inspect.content
    finally:
        await sched.close()
        store.close()
        await ledger.close()


def test_frontend_registry_error_locks_checkboxes() -> None:
    base_skill = {
        "name": "demo",
        "origin": "user",
        "status": "ok",
        "description": "d",
        "error": "",
        "warning": "",
        "enabled_roles": ["coder"],
        "default_roles": [],
        "requires_tools": [],
        "missing_tools_by_role": {},
        "has_scripts": False,
    }
    locked = {
        "ok": True,
        "roles": ["main", "coder"],
        "registry_error": "Malformed skills.toml",
        "scan_error": "",
        "skills": [base_skill],
    }
    scan_only = {
        "ok": True,
        "roles": ["main", "coder"],
        "registry_error": "",
        "scan_error": "User skills root is not a directory",
        "skills": [base_skill],
    }
    out = run_web_module(
        "import { SkillSettingsController } from "
        f"'{STATIC_URI}skill_settings.js';\n"
        f"const locked = {json.dumps(locked)};\n"
        f"const scanOnly = {json.dumps(scan_only)};\n"
        "const ctl = new SkillSettingsController(fakeDoc, {}, { api: null });\n"
        "const disabledStates = () => {\n"
        "  const boxes = [];\n"
        "  const walk = (el) => {\n"
        "    if (el.tagName === 'INPUT') boxes.push(el.disabled);\n"
        "    el.children.forEach(walk);\n"
        "  };\n"
        "  walk(fakeDoc.getElementById('skillsCfgList'));\n"
        "  return boxes;\n"
        "};\n"
        "ctl.render(locked);\n"
        "const lockedBoxes = disabledStates();\n"
        "ctl.render(scanOnly);\n"
        "const scanBoxes = disabledStates();\n"
        "process.stdout.write(JSON.stringify({ lockedBoxes, scanBoxes }));"
    )
    assert out["lockedBoxes"] == [True, True]
    assert out["scanBoxes"] == [False, False]


@pytest.mark.parametrize(
    ("member", "mode"),
    [
        (".git", 0o100644),
        ("sub/.git", 0o100644),
        (".git/", 0o040755),
        ("sub/.git", 0o120777),
    ],
)
async def test_dot_git_entries_rejected_in_zip_and_local(
    tmp_path: Path, member: str, mode: int
) -> None:
    cfg, _, runtime, _ = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    ws = cfg.workspace.roots[0]
    archive = ws / "dotgit.zip"
    payload = (
        b"gitdir: ./g"
        if stat.S_ISREG(mode)
        else (b"/tmp" if stat.S_ISLNK(mode) else b"")
    )
    archive.write_bytes(
        _zip_bytes(
            [
                ("SKILL.md", _skill_md_bytes("dotgit_zip"), 0o100644),
                (member, payload, mode),
            ]
        )
    )
    rz = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(archive)},
        session_id="s_main",
    )
    assert rz.is_error is True
    assert ".git" in rz.content

    local = _write_skill(ws, "dotgit_local")
    target = local / ".git"
    if stat.S_ISDIR(mode):
        target.mkdir()
    elif stat.S_ISLNK(mode):
        target.symlink_to(Path("/tmp"))
    else:
        target.write_text("gitdir: ./g\n", encoding="utf-8")
    rl = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(local)},
        session_id="s_main",
    )
    assert rl.is_error is True
    assert ".git" in rl.content
    assert not (cfg.runtime.home_dir / "skills" / "dotgit_local").exists()


async def test_stage_payload_directory_count_and_depth_caps(
    tmp_path: Path,
) -> None:
    cfg, _, runtime, _ = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    ws = cfg.workspace.roots[0]

    many_dirs = _write_skill(ws, "many_dirs")
    for idx in range(205):
        (many_dirs / f"d{idx}").mkdir()
    r_many = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(many_dirs)},
        session_id="s_main",
    )
    assert r_many.is_error is True and "200" in r_many.content

    deep = _write_skill(ws, "too_deep")
    cur = deep
    for _ in range(18):
        cur = cur / "nested"
    cur.mkdir(parents=True)
    (cur / "note.txt").write_text("deep", encoding="utf-8")
    r_deep = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(deep)},
        session_id="s_main",
    )
    assert r_deep.is_error is True and "16" in r_deep.content
    assert not list(cfg.runtime.home_dir.glob(".skill-stage-*"))


async def test_pinned_proxy_enforces_total_transfer_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import nika.skills.skill_install as si

    async def _flood_upstream(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            writer.write(b"x" * (256 * 1024))
            await asyncio.wait_for(writer.drain(), timeout=1.0)
            await asyncio.sleep(0.2)
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()

    srv = await asyncio.start_server(_flood_upstream, "127.0.0.1", 0)
    before_tasks = set(asyncio.all_tasks())
    port = int(srv.sockets[0].getsockname()[1])
    monkeypatch.setattr(si, "MAX_GIT_PROXY_BYTES", 64 * 1024)
    try:
        async with si._PinnedConnectProxy(
            "example.com", "127.0.0.1", dial_port=port
        ) as proxy:
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", proxy.port
            )
            writer.write(
                b"CONNECT example.com:443 HTTP/1.1\r\n"
                b"Host: example.com:443\r\n\r\n"
            )
            await writer.drain()
            received = 0
            while True:
                chunk = await asyncio.wait_for(reader.read(65_536), timeout=2.0)
                if not chunk:
                    break
                received += len(chunk)
            writer.close()
            assert received < 128 * 1024
        assert proxy.limit_exceeded is True
    finally:
        srv.close()
        await srv.wait_closed()
        lingering = [
            t
            for t in asyncio.all_tasks()
            if t not in before_tasks and t is not asyncio.current_task()
        ]
        for t in lingering:
            t.cancel()
        if lingering:
            await asyncio.gather(*lingering, return_exceptions=True)


async def test_zip_prefix_conflict_and_encrypted_or_unsupported_normalized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, _, runtime, _ = _make_stack(tmp_path)
    _bind(runtime, "s_main")
    ws = cfg.workspace.roots[0]

    # File 'a' alongside 'a/b' is a path-prefix conflict, not FileExistsError.
    conflict = ws / "conflict.zip"
    conflict.write_bytes(
        _zip_bytes(
            [
                ("SKILL.md", _skill_md_bytes("conflict_zip"), 0o100644),
                ("a", b"file", 0o100644),
                ("a/b", b"child", 0o100644),
            ]
        )
    )
    r_conflict = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(conflict)},
        session_id="s_main",
    )
    assert r_conflict.is_error is True
    assert "Conflicting zip member" in r_conflict.content

    rev_conflict = ws / "rev_conflict.zip"
    rev_conflict.write_bytes(
        _zip_bytes(
            [
                ("SKILL.md", _skill_md_bytes("rev_conflict_zip"), 0o100644),
                ("a/b", b"child", 0o100644),
                ("a", b"file", 0o100644),
            ]
        )
    )
    r_rev = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(rev_conflict)},
        session_id="s_main",
    )
    assert r_rev.is_error is True
    assert "Conflicting zip member" in r_rev.content

    # Encrypted flag bit 0 makes zipfile raise RuntimeError on open().
    encrypted = ws / "encrypted.zip"
    raw = bytearray(
        _zip_bytes([("SKILL.md", _skill_md_bytes("enc_zip"), 0o100644)])
    )
    raw[6] |= 1  # local header general-purpose flag: encrypted
    cd = raw.index(b"PK\x01\x02")
    raw[cd + 8] |= 1  # central directory flag: encrypted
    encrypted.write_bytes(bytes(raw))
    r_enc = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(encrypted)},
        session_id="s_main",
    )
    assert r_enc.is_error is True
    assert "Cannot extract zip archive" in r_enc.content

    # Unsupported compression / corrupt deflate stream -> ValueError.
    plain = ws / "plain.zip"
    plain.write_bytes(
        _zip_bytes([("SKILL.md", _skill_md_bytes("plain_zip"), 0o100644)])
    )
    real_open = zipfile.ZipFile.open

    def _unsupported(*a: object, **kw: object) -> object:
        raise NotImplementedError("compression type 99")

    monkeypatch.setattr(zipfile.ZipFile, "open", _unsupported)
    r_unsup = await runtime.invoke_direct(
        "skill_manage",
        {"action": "install", "source": str(plain)},
        session_id="s_main",
    )
    assert r_unsup.is_error is True
    assert "Cannot extract zip archive" in r_unsup.content
    monkeypatch.setattr(zipfile.ZipFile, "open", real_open)
    assert not list(cfg.runtime.home_dir.glob(".skill-stage-*"))


def test_validate_git_url_sync_dns_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nika.skills.skill_install as si

    def _slow_dns(*_a: object, **_k: object) -> list[object]:
        time.sleep(5.0)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", _slow_dns)
    monkeypatch.setattr(si, "DNS_TIMEOUT_SECONDS", 0.1)
    t0 = time.perf_counter()
    with pytest.raises(ValueError, match="Timed out resolving"):
        si._validate_git_url("https://example.com/repo.git")
    assert time.perf_counter() - t0 < 1.5


def test_web_skill_settings_uses_dedicated_layout_classes() -> None:
    from nika.web.web_ui import load_web_asset

    html = load_web_asset("index.html")
    assert 'id="skillsCfgList" class="skill-cfg-list"' in html
    out = run_web_module(
        "import { SkillSettingsController } from "
        f"'{STATIC_URI}skill_settings.js';\n"
        "const payload = {\n"
        "  ok: true, roles: ['coder', 'doc_research', 'eval', 'main', "
        "'top_talent'],\n"
        "  skills: [{\n"
        "    name: 'doc_craft', origin: 'builtin', status: 'ok',\n"
        "    description: 'Write crisp docs',\n"
        "    error: '', warning: '', enabled_roles: ['main'],\n"
        "    default_roles: [], requires_tools: [],\n"
        "    missing_tools_by_role: {}, has_scripts: false,\n"
        "  }],\n"
        "};\n"
        "const ctl = new SkillSettingsController(fakeDoc, {}, { api: null });\n"
        "ctl.render(payload);\n"
        "const list = fakeDoc.getElementById('skillsCfgList');\n"
        "const card = list.children[0];\n"
        "const roles = card.children.find(\n"
        "  (el) => el.className === 'skill-cfg-roles'\n"
        ");\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cardClass: card.className,\n"
        "  roleCount: roles ? roles.children.length : 0,\n"
        "}));"
    )
    assert out == {
        "cardClass": "skill-cfg-card ok",
        "roleCount": 5,
    }


_SKILLS_LAYOUT_AUDIT_JS = """(() => {
  const modal = document.querySelector('#modelCfgOverlay .model-cfg-card');
  const mb = modal.getBoundingClientRect();
  const cards = [...document.querySelectorAll('#skillsCfgList > *')];
  const spills = [];
  let longSkillWrapped = false;
  let longRoleWrapped = false;
  const longRoleId = 'role_' + 'r'.repeat(59);
  for (const el of document.querySelectorAll(
    '#skillsCfgPanel .model-cfg-status, #skillsCfgRefreshBtn'
  )) {
    const rb = el.getBoundingClientRect();
    if (rb.width === 0 && rb.height === 0) continue;
    if (el.scrollWidth > el.clientWidth + 1 ||
        rb.right > mb.right - 12 || rb.left < mb.left + 8) {
      spills.push({kind: el.id || 'status', right: Math.round(rb.right),
        modalRight: Math.round(mb.right)});
    }
  }
  for (const card of cards) {
    const cb = card.getBoundingClientRect();
    if (card.scrollWidth > card.clientWidth + 1) {
      spills.push({kind: 'card-overflow', w: card.clientWidth,
        sw: card.scrollWidth});
    }
    if (card.scrollWidth > card.clientWidth + 1) continue;
    const range = document.createRange();
    range.selectNodeContents(card);
    for (const rect of [...range.getClientRects()]) {
      if (rect.right > cb.right - 8) {
        spills.push({kind: 'text-or-control-rect',
          right: Math.round(rect.right), cardRight: Math.round(cb.right)});
      }
    }
    for (const el of card.querySelectorAll(
      '.skill-cfg-head, .skill-cfg-hint, .skill-cfg-error, ' +
      '.skill-cfg-roles label, .skill-cfg-roles input'
    )) {
      const rb = el.getBoundingClientRect();
      if (rb.width === 0 && rb.height === 0) continue;
      if (rb.right > cb.right - 8 || rb.left < cb.left ||
          rb.right > mb.right - 12) {
        spills.push({kind: el.className || el.tagName,
          text: el.textContent.trim().slice(0, 24),
          right: Math.round(rb.right), cardRight: Math.round(cb.right),
          modalRight: Math.round(mb.right)});
      }
      if (el.textContent.includes('abcdefghijklmnopqrstuvwxyz0123456789') &&
          rb.height > 24 && rb.width <= card.clientWidth - 20) {
        longSkillWrapped = true;
      }
      if (el.textContent.trim().endsWith(longRoleId) &&
          rb.height > 28 && rb.width <= card.clientWidth - 20) {
        longRoleWrapped = true;
      }
    }
  }
  return {
    modalOverflowX: modal.scrollWidth > modal.clientWidth + 1,
    pageOverflowX: document.documentElement.scrollWidth > window.innerWidth + 1,
    cardCount: cards.length,
    roleCount: cards[0]
      ? cards[0].querySelectorAll('input[data-role][type="checkbox"]').length
      : 0,
    longSkillWrapped,
    longRoleWrapped,
    spills,
  };
})()"""


@pytest.mark.skipif(chromium_bin() is None, reason="chromium missing")
async def test_web_settings_skills_tab_real_chromium_no_overflow(
    tmp_path: Path,
) -> None:
    import uvicorn
    import websockets

    from tests.test_dashboard import _CdpClient

    cfg, _, _, admin = _make_stack(
        tmp_path / "stack",
        skill_roles=("coder", "doc_research", "eval", "main", "top_talent"),
    )
    _write_skill(
        cfg.runtime.home_dir / "skills",
        "long_skill_name_without_any_breaks_at_all_1234567890",
        description=(
            "Long unbroken token abcdefghijklmnopqrstuvwxyz0123456789abcdef"
            " and normal prose wrapping across narrow mobile viewports."
        ),
    )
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
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    serve_task = asyncio.create_task(server.serve())
    chrome, browser_ws = await asyncio.to_thread(
        spawn_chromium, tmp_path / "chrome", window_size="1280,800"
    )
    dbg_http = "http://" + browser_ws.split("://", 1)[1].split("/", 1)[0]
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        ws_url = ""
        async with httpx.AsyncClient(trust_env=False) as client:
            targets = (await client.get(f"{dbg_http}/json/list")).json()
            page = next((t for t in targets if t.get("type") == "page"), None)
            if page:
                ws_url = page["webSocketDebuggerUrl"]
        assert ws_url, f"Chromium page target missing from {dbg_http}/json/list"
        async with websockets.connect(ws_url, max_size=16_000_000) as ws:
            cdp = _CdpClient(ws)
            await cdp.cmd("Page.enable")
            await cdp.cmd("Runtime.enable")
            base = f"http://127.0.0.1:{port}/"
            for width, height, mobile in (
                (1280, 800, False),
                (768, 800, False),
                (375, 812, True),
                (320, 720, True),
            ):
                await cdp.cmd(
                    "Emulation.setDeviceMetricsOverride",
                    {
                        "width": width,
                        "height": height,
                        "deviceScaleFactor": 1,
                        "mobile": mobile,
                    },
                )
                await cdp.cmd("Page.navigate", {"url": base})
                await cdp.wait_for("document.readyState === 'complete'")
                await cdp.eval(
                    "fetch('/auth/login', {method: 'POST', "
                    "headers: {'Content-Type': 'application/json'}, "
                    "body: JSON.stringify({password: 'pass-123'})})"
                    ".then((r) => r.json())"
                )
                await cdp.cmd("Page.reload")
                await cdp.wait_for(
                    "!document.getElementById('appView')"
                    ".classList.contains('hidden')"
                )
                await cdp.eval(
                    "document.getElementById('settingsTabSkills').click()"
                )
                await cdp.wait_for(
                    "document.querySelectorAll('#skillsCfgList > *')"
                    ".length >= 5"
                )
                layout = await cdp.eval(_SKILLS_LAYOUT_AUDIT_JS)
                assert layout["modalOverflowX"] is False, layout
                assert layout["pageOverflowX"] is False, layout
                assert layout["cardCount"] >= 5, layout
                assert layout["roleCount"] >= 5, layout
                assert layout["spills"] == [], (width, layout)
                assert layout["longSkillWrapped"] is True, (width, layout)
                stress_layout = await cdp.eval(
                    "(async () => {"
                    "const { SkillSettingsController } ="
                    " await import('/static/skill_settings.js');"
                    "const ctl = new SkillSettingsController(document,"
                    " {refreshBtn: document.createElement('button')},"
                    " { api: null });"
                    "const longPath = '/tmp/' + 'x'.repeat(160)"
                    " + '/skills.toml';"
                    "ctl.setStatus('加载失败: ' + longPath, true);"
                    "ctl.render({ok: true,"
                    " roles: ['main', 'coder', 'role_' + 'r'.repeat(59)],"
                    " skills: [{name: 'wiki', origin: 'builtin', status: 'ok',"
                    " description: 'd', enabled_roles: ['main'],"
                    " missing_tools_by_role: {}}]});"
                    "const out = " + _SKILLS_LAYOUT_AUDIT_JS + ";"
                    "out.statusRight = Math.round("
                    "document.getElementById('skillsCfgStatus')"
                    ".getBoundingClientRect().right);"
                    "out.modalRight = Math.round("
                    "document.querySelector('#modelCfgOverlay .model-cfg-card')"
                    ".getBoundingClientRect().right);"
                    "return out;"
                    "})()"
                )
                assert stress_layout["spills"] == [], (width, stress_layout)
                assert stress_layout["modalOverflowX"] is False, (
                    width,
                    stress_layout,
                )
                assert stress_layout["pageOverflowX"] is False, (
                    width,
                    stress_layout,
                )
                if width <= 375:
                    assert stress_layout["longRoleWrapped"] is True, (
                        width,
                        stress_layout,
                    )
                assert (
                    stress_layout["statusRight"]
                    <= stress_layout["modalRight"] - 12
                ), (width, stress_layout)
                err_layout = await cdp.eval(
                    "(async () => {"
                    "const { SkillSettingsController } ="
                    " await import('/static/skill_settings.js');"
                    "const ctl = new SkillSettingsController(document,"
                    " {refreshBtn: document.createElement('button')},"
                    " { api: null });"
                    "const longPath = '/tmp/' + 'x'.repeat(160)"
                    " + '/skills.toml';"
                    "ctl.setStatus('', false);"
                    "ctl.render({ok: true, roles: ['main', 'coder'],"
                    " registry_error: longPath, scan_error: longPath,"
                    " skills: []});"
                    "return " + _SKILLS_LAYOUT_AUDIT_JS + ";"
                    "})()"
                )
                assert err_layout["spills"] == [], (width, err_layout)
                assert err_layout["modalOverflowX"] is False, err_layout
                await cdp.eval(
                    "document.getElementById('skillsCfgRefreshBtn').click()"
                )
                await cdp.wait_for(
                    "document.querySelectorAll('#skillsCfgList > *')"
                    ".length >= 5 && document.getElementById("
                    "'skillsCfgStatus').textContent.includes('勾选后')"
                )
            cur = next(
                s for s in admin.snapshot()["skills"] if s["name"] == "wiki"
            )
            assert "doc_research" in cur["enabled_roles"]
            await cdp.wait_for(
                "Boolean(document.querySelector("
                '\'#skillsCfgList input[data-skill="wiki"]'
                '[data-role="doc_research"]\'))'
            )
            click_expr = (
                "(() => {"
                "const cb = document.querySelector("
                '\'#skillsCfgList input[data-skill="wiki"]'
                '[data-role="doc_research"]\');'
                "if (!cb || cb.disabled) return false;"
                "cb.click();"
                "return true;"
                "})()"
            )
            for want in (False, True):
                await cdp.wait_for(
                    "(() => { const cb = document.querySelector("
                    '\'#skillsCfgList input[data-skill="wiki"]'
                    '[data-role="doc_research"]\');'
                    "return Boolean(cb && !cb.disabled); })()"
                )
                assert await cdp.eval(click_expr) is True
                for _ in range(40):
                    cur = next(
                        s
                        for s in admin.snapshot()["skills"]
                        if s["name"] == "wiki"
                    )
                    if ("doc_research" in cur["enabled_roles"]) is want:
                        break
                    await asyncio.sleep(0.05)
                assert ("doc_research" in cur["enabled_roles"]) is want
            assert ("doc_research" in cur["enabled_roles"]) is True
            kb = await cdp.eval(
                "(async () => {"
                "const skillsTab = document.getElementById('settingsTabSkills');"
                "skillsTab.focus();"
                "skillsTab.dispatchEvent(new KeyboardEvent('keydown',"
                " {key: 'ArrowLeft', bubbles: true}));"
                "const leftOk = document.activeElement?.id === 'settingsTabModel'"
                " && document.getElementById('settingsTabModel')"
                ".getAttribute('aria-selected') === 'true';"
                "document.getElementById('settingsTabModel').dispatchEvent("
                "new KeyboardEvent('keydown', {key: 'ArrowRight', bubbles: true}));"
                "await new Promise((r) => setTimeout(r, 150));"
                "const rightOk = document.activeElement?.id === 'settingsTabSkills'"
                " && document.getElementById('settingsTabSkills')"
                ".getAttribute('aria-selected') === 'true';"
                "const cb = document.querySelector("
                '\'#skillsCfgList input[data-skill="wiki"][data-role="doc_research"]\');'
                "const before = cb.checked;"
                "cb.focus();"
                "cb.click();"
                "for (let i = 0; i < 40; i++) {"
                "  const now = document.querySelector("
                '\'#skillsCfgList input[data-skill="wiki"][data-role="doc_research"]\');'
                "  if (now && now.checked !== before && !now.disabled) break;"
                "  await new Promise((r) => setTimeout(r, 50));"
                "}"
                "const after = document.querySelector("
                '\'#skillsCfgList input[data-skill="wiki"][data-role="doc_research"]\');'
                "return { leftOk, rightOk, sameNode: cb === after,"
                " focusKept: document.activeElement === after,"
                " toggled: after.checked !== before };"
                "})()"
            )
            assert kb == {
                "leftOk": True,
                "rightOk": True,
                "sameNode": True,
                "focusKept": True,
                "toggled": True,
            }, kb
            # Real pointer click on the modal title while a toggle is in flight
            # must not steal focus back to the checkbox when it settles.
            await cdp.eval(
                "document.querySelector('#modelCfgOverlay .model-cfg-title')"
                ".scrollIntoView({block: 'center'})"
            )
            rect = await cdp.eval(
                "(() => {"
                "const r = document.querySelector("
                "'#modelCfgOverlay .model-cfg-title').getBoundingClientRect();"
                "const hit = document.elementFromPoint(r.left + 8, r.top + 6);"
                "return { x: r.left + 8, y: r.top + 6, hit: hit?.className };"
                "})()"
            )
            assert "model-cfg-title" in str(rect["hit"]), rect
            await cdp.eval(
                "(async () => {"
                "window.__releaseSkillToggle = null;"
                "const origFetch = window.fetch;"
                "window.fetch = (...args) => {"
                "  if (String(args[0]).includes('/api/skills/toggle')) {"
                "    return new Promise((res) => {"
                "      window.__releaseSkillToggle = () => {"
                "        window.fetch = origFetch;"
                "        res(origFetch(...args));"
                "      };"
                "    });"
                "  }"
                "  return origFetch(...args);"
                "};"
                "const cb = document.querySelector("
                '\'#skillsCfgList input[data-skill="wiki"]'
                '[data-role="doc_research"]\');'
                "cb.focus();"
                "cb.click();"
                "})()"
            )
            for _ in range(40):
                held = await cdp.eval("Boolean(window.__releaseSkillToggle)")
                if held:
                    break
                await asyncio.sleep(0.05)
            assert held, "toggle POST was not intercepted"
            for kind in ("mousePressed", "mouseReleased"):
                await cdp.cmd(
                    "Input.dispatchMouseEvent",
                    {
                        "type": kind,
                        "x": rect["x"],
                        "y": rect["y"],
                        "button": "left",
                        "clickCount": 1,
                    },
                )
            await cdp.eval("window.__releaseSkillToggle()")
            settled = await cdp.eval(
                "(async () => {"
                "for (let i = 0; i < 40; i++) {"
                "  const now = document.querySelector("
                '  \'#skillsCfgList input[data-skill="wiki"]'
                '  [data-role="doc_research"]\');'
                "  if (now && !now.disabled) break;"
                "  await new Promise((r) => setTimeout(r, 50));"
                "}"
                "return document.activeElement?.tagName;"
                "})()"
            )
            assert settled == "BODY", (settled, rect)
            assert cdp.exceptions == []
            assert cdp.console_errors == []
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=5)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(chrome.pid, signal.SIGKILL)
        await asyncio.to_thread(chrome.wait, 5)
