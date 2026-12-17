from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

from nika import proc as proc_module
from nika.core.tools import NikaToolRuntime
from nika.daemon import lifecycle as lifecycle_module
from nika.memory import wiki as wiki_module
from nika.memory.wiki import (
    WikiUpsertSpec,
    _atomic_write_nofollow,
    _read_file_nofollow,
    _upsert_sync,
    format_read_slice,
    register_read_tool,
)
from nika.proc import BoundedProcessResult, run_bounded_process
from nika.storage.ledger_records import WatchRecord
from nika.watch import watches as watches_module
from nika.web.web_ui import _STATIC_DIR
from nika.workspace import workspace_browser as wb_module
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools
from nika.workspace.workspace_browser import (
    EffectiveRoot,
    WorkspaceFsError,
    read_raw_file,
)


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
    assert "sample.md" in str(
        wiki_module.format_read_slice(tmp_path, None, None)
    )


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


def _init_git_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(
        ["git", "config", "user.email", "nika@example.local"],
        cwd=root,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Nika Test"], cwd=root, check=True
    )


def test_no_dir_fd_wiki_rejects_symlink_dirs_and_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wiki_module, "_HAS_NOFOLLOW_DIR_FD", False)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")
    (repo / "escape").symlink_to(outside, target_is_directory=True)
    (repo / "link.md").symlink_to(outside / "secret.txt")

    with pytest.raises(PermissionError):
        _upsert_sync(
            repo,
            WikiUpsertSpec("work", "escape/pwn.md", "pwn", "attempt"),
        )
    assert not (outside / "pwn.md").exists()

    for kw in ({"root": repo}, {}):
        with pytest.raises(PermissionError):
            format_read_slice(repo / "escape" / "secret.txt", None, None, **kw)
        with pytest.raises(PermissionError):
            format_read_slice(repo / "escape", None, None, **kw)
        with pytest.raises(PermissionError):
            format_read_slice(repo / "link.md", None, None, **kw)

    with pytest.raises(PermissionError):
        _read_file_nofollow(repo / "link.md", root=repo)
    _atomic_write_nofollow(repo / "link.md", b"overwrite", root=repo)
    assert (outside / "secret.txt").read_text(encoding="utf-8") == (
        "TOP_SECRET_OUTSIDE"
    )


def test_no_dir_fd_wiki_blocks_toctou_parent_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wiki_module, "_HAS_NOFOLLOW_DIR_FD", False)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("SWAP_SECRET", encoding="utf-8")
    race_dir = repo / "race"
    race_dir.mkdir()

    real_resolve = wiki_module._resolve_wiki_write

    def _swap_after_validate(root: Path, rel_path: str) -> Path:
        target = real_resolve(root, rel_path)
        race_dir.rmdir()
        race_dir.symlink_to(outside, target_is_directory=True)
        return target

    monkeypatch.setattr(
        wiki_module, "_resolve_wiki_write", _swap_after_validate
    )
    with pytest.raises(PermissionError):
        _upsert_sync(
            repo,
            WikiUpsertSpec("work", "race/pwn.md", "pwn", "race"),
        )
    assert list(outside.iterdir()) == [outside / "secret.txt"]

    with pytest.raises(PermissionError):
        _read_file_nofollow(repo / "race" / "secret.txt", root=repo)
    with pytest.raises(PermissionError):
        _atomic_write_nofollow(repo / "race" / "pwn2.md", b"x", root=repo)
    assert not (outside / "pwn2.md").exists()


def test_no_dir_fd_wiki_allows_plain_nested_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wiki_module, "_HAS_NOFOLLOW_DIR_FD", False)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    receipt = _upsert_sync(
        repo,
        WikiUpsertSpec("work", "nested/dir/ok.md", "# OK\n", "nested"),
    )
    assert "work:nested/dir/ok.md" in receipt
    assert "L1: # OK" in format_read_slice(
        repo / "nested" / "dir" / "ok.md", None, None
    )
    assert format_read_slice(repo / "nested", None, None) == "dir/"


def test_no_dir_fd_workspace_browser_maps_symlink_to_403(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wb_module, "_HAS_NOFOLLOW_DIR_FD", False)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("secret", encoding="utf-8")
    root = tmp_path / "ws"
    root.mkdir()
    (root / "escape").symlink_to(outside, target_is_directory=True)
    eff = EffectiveRoot(
        anchor_root=root,
        root_rel_parts=(),
        root_path=root,
        display_name="ws",
    )
    with pytest.raises(WorkspaceFsError) as exc_info:
        read_raw_file(eff, "escape/secret.md")
    assert exc_info.value.status == 403

    # Simulate a Windows junction whose lstat looks like a plain directory
    # while Win32 handle resolution (Path.resolve) lands outside the root.
    real_stat = os.stat
    real_resolve = Path.resolve
    junction = root / "escape"

    def _junction_dir_stat(path: Any, *a: Any, **k: Any) -> os.stat_result:
        if Path(path) == junction and k.get("follow_symlinks") is False:
            return real_stat(root)
        return real_stat(path, *a, **k)

    def _junction_resolve(self: Path, *a: Any, **k: Any) -> Path:
        if self == junction:
            return outside.resolve()
        return real_resolve(self, *a, **k)

    monkeypatch.setattr(Path, "lstat", _junction_dir_stat)
    monkeypatch.setattr(os, "lstat", _junction_dir_stat)
    monkeypatch.setattr(Path, "resolve", _junction_resolve)
    monkeypatch.setattr(os.path, "isjunction", lambda *_a: False, raising=False)
    with pytest.raises(WorkspaceFsError) as junction_exc:
        read_raw_file(eff, "escape/secret.md")
    assert junction_exc.value.status == 403


@pytest.mark.parametrize("mode", ["nonzero", "timeout"])
async def test_windows_taskkill_failure_falls_back_to_proc_kill(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mode: str,
) -> None:
    monkeypatch.setattr(os, "name", "nt")
    calls: dict[str, Any] = {}
    killed: list[int] = []

    def _fake_run(
        cmd: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        calls["cmd"] = cmd
        calls["kwargs"] = kwargs
        if mode == "timeout":
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)
        return subprocess.CompletedProcess(cmd, returncode=128)

    class _FakeProc:
        pid = 4321

        def kill(self) -> None:
            killed.append(self.pid)

        async def wait(self) -> int:
            return 0

    async def _done_comm() -> (
        tuple[proc_module._CapturedPipe, proc_module._CapturedPipe, int]
    ):
        return proc_module._CapturedPipe(b"", 0), proc_module._CapturedPipe(b"", 0), 0

    monkeypatch.setattr(subprocess, "run", _fake_run)
    comm = asyncio.create_task(_done_comm())
    with caplog.at_level(logging.WARNING):
        fake_proc: Any = _FakeProc()
        await proc_module._kill_and_reap(fake_proc, comm)
    assert calls["kwargs"].get("timeout") == 5
    assert killed == [4321]
    assert "taskkill" in caplog.text


def test_desktop_will_navigate_restricts_file_urls_to_loading_html() -> None:
    desktop_dir = Path(__file__).resolve().parents[1] / "desktop"
    script = r"""
const Module = require('node:module');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const desktopDir = process.argv[1];
let readyCb = null;
let navHandler = null;
const opened = [];
const fakeWebContents = {
  setWindowOpenHandler() {},
  on(ev, fn) { if (ev === 'will-navigate') navHandler = fn; },
  getURL() { return 'http://127.0.0.1:8787/'; },
};
class FakeWindow {
  constructor() {
    this.webContents = fakeWebContents;
  }
  once() {}
  on() {}
  loadFile() {}
  async loadURL() {}
  show() {}
}
const electronMock = {
  app: {
    disableHardwareAcceleration() {},
    requestSingleInstanceLock() { return true; },
    whenReady() { return { then(cb) { readyCb = cb; } }; },
    on() {},
    quit() {},
    isPackaged: false,
  },
  BrowserWindow: FakeWindow,
  Menu: { setApplicationMenu() {}, buildFromTemplate(t) { return t; } },
  ipcMain: { handle() {} },
  session: { defaultSession: { setPermissionRequestHandler() {} } },
  shell: { openExternal(u) { opened.push(u); } },
};
const origLoad = Module._load;
Module._load = function (req, parent, isMain) {
  if (req === 'electron') return electronMock;
  if (req === 'node:child_process') {
    return {
      spawn() {
        return {
          stdout: { on() {} }, stderr: { on() {} }, on() {}, kill() {},
        };
      },
    };
  }
  return origLoad.call(this, req, parent, isMain);
};
require(path.join(desktopDir, 'main.js'));
readyCb();
const loadingUrl = pathToFileURL(path.join(desktopDir, 'loading.html')).href;
const evilUrl = pathToFileURL(path.join(desktopDir, 'evil.html')).href;
const check = (u) => {
  let prevented = false;
  navHandler({ preventDefault() { prevented = true; } }, u);
  return prevented;
};
process.stdout.write(JSON.stringify({
  loadingPrevented: check(loadingUrl),
  etcPasswdPrevented: check('file:///etc/passwd'),
  winKeyPrevented: check('file:///C:/Users/victim/.ssh/id_rsa'),
  siblingHtmlPrevented: check(evilUrl),
  nikaOriginPrevented: check('http://127.0.0.1:8787/chat'),
  externalPrevented: check('https://evil.example.com/x'),
  opened,
}));
process.exit(0);
"""
    proc = subprocess.run(
        ["node", "-e", script, str(desktop_dir)],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    out = json.loads(proc.stdout)
    assert out["loadingPrevented"] is False
    assert out["nikaOriginPrevented"] is False
    assert out["etcPasswdPrevented"] is True
    assert out["winKeyPrevented"] is True
    assert out["siblingHtmlPrevented"] is True
    assert out["externalPrevented"] is True
    assert out["opened"] == ["https://evil.example.com/x"]


async def test_windows_watch_check_prefers_sys_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "name", "nt")
    stub = "C:/Users/u/AppData/Local/Microsoft/WindowsApps/python.exe"
    monkeypatch.setattr(shutil, "which", lambda *a, **k: stub)
    seen_argv: list[list[str]] = []

    async def _fake_run(argv: list[str], **kwargs: Any) -> BoundedProcessResult:
        seen_argv.append(list(argv))
        return BoundedProcessResult(0, '{"ok": true}', "")

    monkeypatch.setattr(watches_module, "run_bounded_process", _fake_run)
    watch = WatchRecord(
        watch_id="w1",
        owner_thread_key="web:t",
        name="w",
        goal="g",
        step_prompt="s",
        wake_spec={"kind": "interval"},
        match_expr="true",
        until_expr="false",
        check_spec={"argv": ["python", "-c", "print(1)"]},
        autonomy="auto",
        cursor={},
        work_keys={},
        standing_notes=[],
        state="active",
        next_check_at=None,
        lease_task_id=None,
        lease_until=None,
        dirty=False,
        wake_reasons=[],
        last_receipt={},
        wake_count=0,
        max_wakes=0,
        tokens_used=0,
        token_budget=0,
        consecutive_failures=0,
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )
    await watches_module.collect_watch_facts(watch)
    assert seen_argv[-1][0] == sys.executable
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    await watches_module.collect_watch_facts(watch)
    assert seen_argv[-1][0] == stub


async def test_wait_stop_signal_falls_back_to_signal_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(
        loop,
        "add_signal_handler",
        lambda *_a, **_k: (_ for _ in ()).throw(NotImplementedError()),
    )
    prior = signal.getsignal(signal.SIGINT)
    captured: dict[str, Any] = {}

    def _fake_signal(sig: int, handler: Any) -> Any:
        captured["sig"] = sig
        captured["handler"] = handler
        return prior

    monkeypatch.setattr(signal, "signal", _fake_signal)
    task = asyncio.create_task(lifecycle_module._wait_stop_signal())
    try:
        await asyncio.sleep(0)
        assert captured["sig"] == signal.SIGINT
        captured["handler"](signal.SIGINT, None)
        await asyncio.wait_for(task, timeout=1)
        assert captured["handler"] is prior
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_runtime_spec_and_package_data_cover_static_assets() -> None:
    repo = Path(__file__).resolve().parents[1]
    spec = (repo / "desktop" / "nika-runtime.spec").read_text(encoding="utf-8")
    assert 'collect_data_files("nika")' in spec
    pyproject = tomllib.loads(
        (repo / "pyproject.toml").read_text(encoding="utf-8")
    )
    patterns = pyproject["tool"]["setuptools"]["package-data"]["nika"]
    assert "web/static/*" in patterns
    assert "web/static/vendor/*" in patterns
    assert "web/static/vendor/fonts/*" in patterns
    for rel in (
        "index.html",
        "app.js",
        "styles.css",
        "vendor/marked.esm.js",
        "vendor/purify.es.js",
        "vendor/hljs-core.js",
        "vendor/katex.min.css",
        "vendor/LICENSE-katex.txt",
        "vendor/LICENSE-mermaid.txt",
        "vendor/fonts/KaTeX_Main-Regular.woff2",
    ):
        asset = _STATIC_DIR / rel
        assert asset.is_file()
        # PyInstaller collect_data_files("nika") bundles all non-Python files.
        assert asset.suffix not in {".py", ".pyc", ".pyo", ".pyd", ".so"}
    import re

    css = (_STATIC_DIR / "vendor/katex.min.css").read_text(encoding="utf-8")
    font_refs = sorted(set(re.findall(r"url\((fonts/[A-Za-z0-9_.-]+)\)", css)))
    assert len(font_refs) >= 20
    for rel in font_refs:
        assert (_STATIC_DIR / "vendor" / rel).is_file(), rel


def test_resolve_dir_nofollow_rejects_ads_and_trailing_dot_segments(
    tmp_path: Path,
) -> None:
    import pytest

    from nika.workspace.workspace import resolve_dir_nofollow

    for bad in ("a:b", "a/b", "a\\b", "dir.", "dir ", ".. "):
        with pytest.raises(PermissionError):
            resolve_dir_nofollow(tmp_path, (bad,), create=True)
