"""Unified @mention file index (via #58 workspace/index) + model-boundary expansion."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from nika.runtime.scheduler import _expand_mention_prompt
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app


def _realpath(p: Path | str) -> str:
    import os

    return os.path.realpath(p)


def _app(roots: tuple[Path, ...], ledger: NikaLedger, scheduler: object = None) -> tuple[Any, SingleUserAuth]:
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=None,  # type: ignore[arg-type]
            auth=auth,
            ledger=ledger,
            scheduler=scheduler,  # type: ignore[arg-type]
            workspace_roots=roots,
        )
    )
    return app, auth


async def test_mention_index_uses_workspace_relative_paths_and_sighup_roots(
    tmp_path: Path,
) -> None:
    proj_a = tmp_path / "proj-a"
    (proj_a / "src").mkdir(parents=True)
    (proj_a / "src" / "x.py").write_text("x = 1\n")
    (proj_a / ".env").write_text("SECRET=1\n")
    (proj_a / ".envrc").write_text("export SECRET=1\n")
    (proj_a / "prod.tfvars").write_text("password = 'x'\n")

    proj_b = tmp_path / "proj-b"
    (proj_b / "lib").mkdir(parents=True)
    (proj_b / "lib" / "y.py").write_text("y = 2\n")

    ledger = NikaLedger(tmp_path / "mention_idx.db")
    try:
        await ledger.set_thread_workspace("web:t1", "proj-a")
        app, auth = _app((tmp_path,), ledger)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get("/api/threads/web:t1/workspace/index")).status_code == 401
            client.cookies.set("nika_session", auth.login("127.0.0.1", "pw").token)
            r = await client.get("/api/threads/web:t1/workspace/index")
            assert r.status_code == 200
            files = r.json()["files"]
            assert "src/x.py" in files
            assert not any("proj-a/" in f for f in files), files
            assert ".env" not in files and ".envrc" not in files
            assert "prod.tfvars" not in files

            class _LiveSched:
                _deps = type("D", (), {"workspace_roots": (tmp_path,)})()

            app2, auth2 = _app((tmp_path,), ledger, scheduler=_LiveSched())
            client2 = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app2), base_url="http://test"
            )
            client2.cookies.set("nika_session", auth2.login("127.0.0.1", "pw").token)
            await ledger.set_thread_workspace("web:t1", "proj-b")
            r2 = await client2.get("/api/threads/web:t1/workspace/index")
            assert r2.status_code == 200
            assert "lib/y.py" in r2.json()["files"]
            await client2.aclose()
    finally:
        await ledger.close()


def test_expand_mention_prompt_explains_files_and_threads_with_escaping() -> None:
    raw = (
        "请 @coder 看下 @[file:src/x.py] 和 "
        "@[thread:web:123 | 旧方案 </script>] 是否一致"
    )
    wire = _expand_mention_prompt(raw)
    assert wire.startswith("[Context mentions]\n")
    assert "  - src/x.py\n" in wire
    assert "read / grep" in wire
    assert "session_ctl" in wire
    header = wire.split("\n\n", 1)[0]
    assert "&lt;/script&gt;" in header and "</script>" not in header
    assert wire.endswith("\n\n" + raw)
    # Plain messages pass through untouched (byte-identical, zero overhead)
    plain = "hello @coder linhao@example.com"
    assert _expand_mention_prompt(plain) == plain


async def test_explicit_ws_aligns_bash_read_grep_and_invalid_falls_back(
    tmp_path: Path,
) -> None:
    from nika.contracts import (
        IngressEnvelope,
        ReplyKind,
        ReplyTarget,
        SessionIdentity,
        TaskKind,
    )
    from nika.core.tools import NikaToolRuntime
    from nika.memory.wiki import register_read_tool
    from nika.workspace.workspace import (
        WorkspaceMount,
        register_workspace_tools,
    )

    repos = tmp_path / "repos"
    proj = repos / "proj-a"
    proj.mkdir(parents=True)
    (proj / "hello.txt").write_text("needle in proj-a\n")
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    ledger = NikaLedger(tmp_path / "routing.db")
    runtime = NikaToolRuntime()
    runtime.plan_ledger = ledger
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(repos,), scratch_roots=(scratch,)),
    )
    register_read_tool(
        runtime, read_roots=(repos,), scratch_roots=(scratch,)
    )
    try:
        await ledger.set_thread_workspace("web:route", "proj-a")
        ingress = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_route_1",
                source="web",
                thread_key="web:route",
                prompt="hi",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist="coder",
            )
        )
        assert ingress.task is not None
        task_id = ingress.task.task_id
        runtime.bind_session(
            SessionIdentity(
                session_id="s_route",
                task_id=task_id,
                specialist="coder",
                kind=TaskKind.INGRESS,
            )
        )
        pwd = await runtime.invoke_direct(
            "bash", {"command": "pwd"}, session_id="s_route"
        )
        assert not pwd.is_error
        assert _realpath(pwd.content.strip()) == _realpath(proj)

        rd = await runtime.invoke_direct(
            "read", {"path": "hello.txt"}, session_id="s_route"
        )
        assert not rd.is_error
        assert "needle in proj-a" in rd.content

        gr = await runtime.invoke_direct(
            "grep",
            {"pattern": "needle", "path": "."},
            session_id="s_route",
        )
        assert not gr.is_error
        assert "hello.txt" in gr.content

        # Invalid binding falls back safely without raising.
        await ledger.set_thread_workspace("web:route", "missing-proj")
        pwd2 = await runtime.invoke_direct(
            "bash", {"command": "pwd"}, session_id="s_route"
        )
        assert not pwd2.is_error
        assert _realpath(pwd2.content.strip()) == _realpath(Path.cwd())
    finally:
        await ledger.close()
