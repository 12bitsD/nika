"""Regression tests for Wiki, Feishu Doc, and doc_lint hardening fixes."""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from nextloop import Cancelled, Completed, ToolCall, UncertainSettled

from nika.contracts import SessionIdentity, SpecialistId, TaskKind
from nika.core.doc_lint import lint_document_markdown
from nika.core.tools import NikaToolRuntime
from nika.im.feishu_doc import (
    LarkCliFeishuDocTransport,
    _DocEdit,
    _mutate_doc_locked,
    register_feishu_doc_tools,
)
from nika.im.lark_tools import CliResult
from nika.memory.wiki import (
    WikiMount,
    WikiUpsertSpec,
    _revert_sync,
    _score_and_format_file,
    _upsert_sync,
    format_read_slice,
    register_wiki_tools,
)


def _init_git_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@nika.local"], cwd=root, check=True
    )
    subprocess.run(
        ["git", "config", "user.name", "Nika Test"], cwd=root, check=True
    )
    (root / "INDEX.md").write_text("# Index\n", encoding="utf-8")
    subprocess.run(["git", "add", "INDEX.md"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)


# ---------------------------------------------------------------------------
# Wiki hardening tests
# ---------------------------------------------------------------------------


def test_wiki_read_and_upsert_reject_swapped_symlink(tmp_path: Path) -> None:
    repo = tmp_path / "work"
    _init_git_repo(repo)
    outside = tmp_path / "outside.md"
    outside.write_text("secret\n", encoding="utf-8")
    link = repo / "leak.md"
    link.symlink_to(outside)

    with pytest.raises(OSError):
        format_read_slice(link, 1, 10)
    with pytest.raises((PermissionError, ValueError, OSError)):
        _upsert_sync(
            repo, WikiUpsertSpec("work", "leak.md", "overwrite\n", "msg")
        )
    assert outside.read_text(encoding="utf-8") == "secret\n"


def test_wiki_upsert_post_commit_error_never_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "work"
    _init_git_repo(repo)
    page = repo / "note.md"
    page.write_text("# Old\n", encoding="utf-8")
    subprocess.run(["git", "add", "note.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add note"], cwd=repo, check=True)

    def _boom(_md: str) -> Any:
        raise RuntimeError("lint exploded after commit")

    monkeypatch.setattr("nika.memory.wiki.lint_document_markdown", _boom)
    with pytest.raises(RuntimeError, match="lint exploded"):
        _upsert_sync(repo, WikiUpsertSpec("work", "note.md", "# New\n", "update"))

    assert page.read_text(encoding="utf-8") == "# New\n"
    head_body = subprocess.check_output(
        ["git", "show", "HEAD:note.md"], cwd=repo, text=True
    )
    assert head_body == "# New\n"
    status = subprocess.check_output(
        ["git", "status", "--porcelain"], cwd=repo, text=True
    )
    assert status.strip() == ""


def test_wiki_upsert_pre_commit_failure_restores_preexisting_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "work"
    _init_git_repo(repo)
    page = repo / "staged.md"
    page.write_text("v1 staged\n", encoding="utf-8")
    subprocess.run(["git", "add", "staged.md"], cwd=repo, check=True)

    orig_git_run = __import__("nika.memory.wiki", fromlist=["_git_run"])._git_run

    def _fail_commit(cwd: Path, args: Sequence[str]) -> str:
        if args and args[0] == "commit":
            raise RuntimeError("commit hook rejected")
        return str(orig_git_run(cwd, args))

    monkeypatch.setattr("nika.memory.wiki._git_run", _fail_commit)
    with pytest.raises(RuntimeError, match="commit hook rejected"):
        _upsert_sync(
            repo, WikiUpsertSpec("work", "staged.md", "v2 draft\n", "upd")
        )

    assert page.read_text(encoding="utf-8") == "v1 staged\n"
    cached = subprocess.check_output(
        ["git", "show", ":staged.md"], cwd=repo, text=True
    )
    assert cached == "v1 staged\n"


def test_wiki_revert_blocks_symlink_and_preserves_active_revert(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "work"
    _init_git_repo(repo)

    # Commit adding a git symlink (mode 120000)
    outside = tmp_path / "outside_hosts.txt"
    outside.write_text("outside\n", encoding="utf-8")
    (repo / "link.md").symlink_to(outside)
    subprocess.run(["git", "add", "link.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add link"], cwd=repo, check=True)
    link_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    subprocess.run(["git", "rm", "-q", "link.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "rm link"], cwd=repo, check=True)
    rm_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()

    with pytest.raises(ValueError, match="symlink"):
        _revert_sync(repo, "work", rm_sha)
    with pytest.raises(ValueError, match="symlink"):
        _revert_sync(repo, "work", link_sha)

    # Active REVERT_HEAD must not be blindly aborted by a new revert call
    (repo / "page.md").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "page.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "v1"], cwd=repo, check=True)
    v1_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    revert_head = repo / ".git" / "REVERT_HEAD"
    revert_head.write_text(f"{v1_sha}\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="already in progress"):
        _revert_sync(repo, "work", v1_sha)
    assert revert_head.exists()


async def test_wiki_cancel_holds_lock_until_write_and_receipt_settle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    personal = tmp_path / "personal"
    _init_git_repo(work)
    _init_git_repo(personal)

    runtime = NikaToolRuntime()
    register_wiki_tools(runtime, WikiMount(work=work, personal=personal))
    runtime.bind_session(
        SessionIdentity(
            session_id="s-cancel",
            task_id="t-cancel",
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
        )
    )

    started = asyncio.Event()
    release = asyncio.Event()
    active = 0
    max_active = 0

    async def _slow_write(
        action: str, repo_name: str, root: Path, args: Any
    ) -> str:
        nonlocal active, max_active
        del action, root
        active += 1
        max_active = max(max_active, active)
        try:
            if args.get("path") == "first.md":
                started.set()
                await release.wait()
            return f"📝 Wiki: {repo_name}:{args['path']} · rev abc1234"
        finally:
            active -= 1

    monkeypatch.setattr("nika.memory.wiki._run_wiki_write", _slow_write)

    args1 = {
        "action": "upsert",
        "repo": "work",
        "path": "first.md",
        "content": "# First\n",
    }
    args2 = {
        "action": "upsert",
        "repo": "work",
        "path": "second.md",
        "content": "# Second\n",
    }
    call1 = ToolCall("c1", "wiki", json.dumps(args1), operation_id="op1")
    call2 = ToolCall("c2", "wiki", json.dumps(args2), operation_id="op2")

    t1 = asyncio.create_task(
        runtime.execute(
            call1,
            args1,
            session_id="s-cancel",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
    )
    await asyncio.wait_for(started.wait(), timeout=5.0)
    t1.cancel()
    await asyncio.sleep(0.01)

    t2 = asyncio.create_task(
        runtime.execute(
            call2,
            args2,
            session_id="s-cancel",
            turn=1,
            step=2,
            cancel=asyncio.Event(),
        )
    )
    await asyncio.sleep(0.02)
    assert not t2.done()
    release.set()

    try:
        res1 = await t1
        assert isinstance(res1, Cancelled)
    except asyncio.CancelledError:
        pass
    res2 = await t2
    assert isinstance(res2, Completed)
    assert not res2.is_error
    assert max_active == 1
    receipts = runtime.pop_wiki_receipts("s-cancel")
    assert any("first.md" in r for r in receipts)
    assert any("second.md" in r for r in receipts)


def test_wiki_search_skips_vanished_file(tmp_path: Path) -> None:
    missing = tmp_path / "deleted.md"
    assert _score_and_format_file("work", tmp_path, missing, ["topic"]) is None


# ---------------------------------------------------------------------------
# Feishu Doc hardening tests
# ---------------------------------------------------------------------------


async def test_feishu_slice_rejects_truncated_and_paginates_cleanly() -> None:
    async def _trunc_runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        del args, stdin_bytes
        payload = {
            "ok": True,
            "data": {
                "document": {
                    "revision_id": 3,
                    "truncated": True,
                    "content": '<h2 block-id="b1">Intro</h2>',
                }
            },
        }
        return CliResult(0, json.dumps(payload), "")

    trunc_transport = LarkCliFeishuDocTransport(runner=_trunc_runner)
    with pytest.raises(RuntimeError, match="incomplete"):
        await trunc_transport._fetch_xml_slice("doc_1", ("--scope", "outline"))

    async def _paged_runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        del stdin_bytes
        if "--page-token" not in args:
            payload = {
                "ok": True,
                "data": {
                    "document": {
                        "revision_id": 7,
                        "has_more": True,
                        "next_page_token": "tok_2",
                        "content": '<h2 block-id="b1">Intro</h2>',
                    }
                },
            }
        else:
            assert args[args.index("--page-token") + 1] == "tok_2"
            payload = {
                "ok": True,
                "data": {
                    "document": {
                        "revision_id": 7,
                        "has_more": False,
                        "content": '<p block-id="b2">Tail</p>',
                    }
                },
            }
        return CliResult(0, json.dumps(payload), "")

    paged_transport = LarkCliFeishuDocTransport(runner=_paged_runner)
    blocks, rev = await paged_transport._fetch_xml_slice(
        "doc_1", ("--scope", "section")
    )
    assert rev == 7
    assert [b.attrib.get("block-id") for b in blocks] == ["b1", "b2"]


async def test_feishu_resolve_section_span_rejects_revision_drift() -> None:
    async def _drift_runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        del stdin_bytes
        if "outline" in args:
            payload = {
                "ok": True,
                "data": {
                    "document": {
                        "revision_id": 4,
                        "content": '<h2 block-id="b1">Target</h2>',
                    }
                },
            }
        else:
            payload = {
                "ok": True,
                "data": {
                    "document": {
                        "revision_id": 5,
                        "content": '<h2 block-id="b1">Target</h2>',
                    }
                },
            }
        return CliResult(0, json.dumps(payload), "")

    transport = LarkCliFeishuDocTransport(runner=_drift_runner)
    with pytest.raises(RuntimeError, match="changed while resolving"):
        await transport._resolve_section_span("doc_1", "Target")


@pytest.mark.parametrize("persisted", [True, False])
async def test_feishu_write_error_reconciles_via_readback(
    persisted: bool,
) -> None:
    class _FlakyStore:
        def __init__(self) -> None:
            self.md = "## Rollout\nold\n"

        async def read_doc(self, doc_token: str) -> str:
            del doc_token
            return self.md

        async def write_doc(self, doc_token: str, markdown: str) -> None:
            del doc_token
            if persisted:
                self.md = markdown
            raise RuntimeError("transient transport timeout")

    outcome = await _mutate_doc_locked(
        _FlakyStore(),
        asyncio.Lock(),
        "doc_1",
        _DocEdit(action="replace_section", heading="Rollout", content="new"),
    )
    if persisted:
        assert isinstance(outcome, Completed)
        assert "reconciled" in outcome.content
    else:
        assert isinstance(outcome, UncertainSettled)
        assert "transient transport timeout" in outcome.content


async def test_feishu_receipt_failure_returns_uncertain_settled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _OkStore:
        def __init__(self) -> None:
            self.md = "## Plan\nold\n"

        async def read_doc(self, doc_token: str) -> str:
            del doc_token
            return self.md

        async def write_doc(self, doc_token: str, markdown: str) -> None:
            del doc_token
            self.md = markdown

    runtime = NikaToolRuntime()
    register_feishu_doc_tools(runtime, _OkStore())

    def _fail_receipt(session_id: str, line: str) -> None:
        del session_id, line
        raise RuntimeError("receipt store unavailable")

    monkeypatch.setattr(runtime, "record_wiki_receipt", _fail_receipt)
    doc_args = {
        "action": "replace_section",
        "doc_token": "doc_1",
        "heading": "Plan",
        "content": "new",
    }
    outcome = await runtime.execute(
        ToolCall("c1", "feishu_doc", json.dumps(doc_args), operation_id="op1"),
        doc_args,
        session_id="s-1",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert isinstance(outcome, UncertainSettled)
    assert "already persisted" in outcome.content


# ---------------------------------------------------------------------------
# doc_lint hardening tests
# ---------------------------------------------------------------------------


def test_doc_lint_tilde_long_fences_and_unclosed_eof() -> None:
    tilde_doc = (
        "# Title\n\n"
        "~~~python\n"
        + "\n".join(f"x_{i} = {i}" for i in range(32))
        + "\n~~~\n"
    )
    rep_tilde = lint_document_markdown(tilde_doc)
    assert not rep_tilde.clean
    assert any("too_long" in i for i in rep_tilde.issues)

    unclosed_doc = (
        "# Title\n\n"
        "````text\n"
        "```\n"
        "https://bare-hidden.example.com/leak\n"
        + "line\n" * 31
    )
    rep_unclosed = lint_document_markdown(unclosed_doc)
    assert not rep_unclosed.clean
    assert "unclosed_fence" in rep_unclosed.issues
    assert any("bare_url" in i for i in rep_unclosed.issues)


def test_doc_lint_links_titles_parens_inline_code_and_fullwidth_lines() -> None:
    clean_doc = (
        "# Architecture\n\n"
        "## Overview\n"
        '- Reference [>>](https://en.wikipedia.org/wiki/Foo_(bar) "Spec")\n'
        "- Local command: `curl https://api.example.com/v1/health`\n"
    )
    rep_clean = lint_document_markdown(clean_doc)
    assert rep_clean.clean
    assert rep_clean.link_count == 1

    noisy_doc = "# Notes\n\nSee `src/app.py:12` and src/app.py：12至40。\n"
    rep_noisy = lint_document_markdown(noisy_doc)
    assert any("code_line_noise" in i for i in rep_noisy.issues)


def test_doc_lint_mermaid_strips_comments_and_catches_extended_colors() -> None:
    spoofed = (
        "# Flow\n\n```mermaid\n"
        "%% 'theme': 'neutral'\n"
        "flowchart LR\n  A([Start]) --> B[End]\n```\n"
    )
    rep_spoof = lint_document_markdown(spoofed)
    assert not rep_spoof.mermaid.monochrome_ok
    assert any("missing_bw_init_theme" in i for i in rep_spoof.mermaid.issues)

    clean_with_comment = (
        "# Flow\n\n```mermaid\n"
        "%%{init: {'theme': 'neutral'}}%%\n"
        "%% note: do not use #ff0000 or red here\n"
        "flowchart LR\n"
        "  A([Start]) --> B[End]\n"
        "  style A fill:rgb(64,64,64),stroke:hsl(0,0%,30%)\n"
        "```\n"
    )
    rep_ok = lint_document_markdown(clean_with_comment)
    assert rep_ok.mermaid.monochrome_ok

    for bad_style in (
        "style A fill:#ff000080",
        "style A fill:rgb(255, 0, 0)",
        "style A fill:hsl(120, 80%, 50%)",
        "style A fill:rebeccapurple",
    ):
        bad_doc = (
            "# Flow\n\n```mermaid\n"
            "%%{init: {'theme': 'neutral'}}%%\n"
            f"flowchart LR\n  A([Start]) --> B[End]\n  {bad_style}\n```\n"
        )
        rep_bad = lint_document_markdown(bad_doc)
        assert not rep_bad.mermaid.monochrome_ok, bad_style
