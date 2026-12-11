from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from nika import wiki as wiki_module
from nika.proc import run_bounded_process
from nika.tools import NikaToolRuntime
from nika.wiki import WikiUpsertSpec, _upsert_sync, register_read_tool
from nika.workspace import WorkspaceMount, register_workspace_tools


@pytest.mark.skipif(os.name != "nt", reason="Windows compatibility regression")
async def test_windows_read_and_bash_tools(tmp_path: Path) -> None:
    (tmp_path / "sample.md").write_text("hello windows\n", encoding="utf-8")
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(tmp_path,)))
    register_read_tool(
        runtime, read_roots=(tmp_path,), scratch_roots=(tmp_path,)
    )

    file_result = await runtime.invoke_direct("read", {"path": "sample.md"})
    dir_result = await runtime.invoke_direct("read", {"path": "."})
    bash_result = await runtime.invoke_direct(
        "bash", {"command": "printf windows-bash-ok"}
    )

    assert not file_result.is_error
    assert "L1: hello windows" in file_result.content
    assert not dir_result.is_error
    assert "sample.md" in dir_result.content
    assert not bash_result.is_error
    assert "windows-bash-ok" in bash_result.content


def test_read_without_dir_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wiki_module, "_HAS_NOFOLLOW_DIR_FD", False)
    (tmp_path / "sample.md").write_text("hello portable\n", encoding="utf-8")

    assert "L1: hello portable" in wiki_module.format_read_slice(
        tmp_path / "sample.md", None, None
    )
    listing = str(wiki_module.format_read_slice(tmp_path, None, None))
    assert "sample.md" in listing


def test_wiki_upsert_without_dir_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wiki_module, "_HAS_NOFOLLOW_DIR_FD", False)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "config", "user.email", "nika@example.local"],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Nika Test"], cwd=tmp_path, check=True
    )

    receipt = _upsert_sync(
        tmp_path,
        WikiUpsertSpec("work", "page.md", "# Windows\n", "test windows write"),
    )

    assert "work:page.md" in receipt
    assert (tmp_path / "page.md").read_text(encoding="utf-8") == "# Windows\n"


async def test_bounded_process_timeout_works_on_current_platform() -> None:
    result = await run_bounded_process(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        max_seconds=0.05,
    )

    assert result.timed_out
    assert result.returncode is None
