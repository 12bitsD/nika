from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from nextloop import (
    CandidateRequest,
    Completed,
    FinalMessage,
    FinishReason,
    ModelResponse,
    SQLiteEventStore,
    ToolCall,
    UncertainSettled,
)

from nika.contracts import (
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    SessionIdentity,
    SpecialistId,
    TaskKind,
)
from nika.db import NikaLedger
from nika.feishu import RecordedFeishuTransport
from nika.feishu_doc import register_feishu_doc_tools
from nika.markdown_sections import find_h2_indices
from nika.packs import load_specialist_packs
from nika.pocket import (
    PocketAdapter,
    PocketAdapterDeps,
    PocketCallbackNotice,
    PocketRpcClient,
    PocketWebhookRequest,
    _valid_callback_url,
    register_pocket_tools,
)
from nika.scheduler import (
    ORCHESTRATION_TOOLS,
    NikaScheduler,
    SchedulerDeps,
    TaskDeliveryOwner,
)
from nika.sessions import register_session_tools
from nika.testing import (
    InMemoryFeishuDocStore,
    LocalPocketContractServer,
    init_git_repo,
)
from nika.tools import NikaToolRuntime
from nika.wiki import WikiMount, register_wiki_tools
from nika.workspace import WorkspaceMount, register_workspace_tools

REPO_ROOT = Path(__file__).resolve().parent.parent


async def test_workspace_edit_write_grep_and_path_guards(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    scratch = tmp_path / "scratch"
    ws.mkdir()
    scratch.mkdir()
    (ws / "AGENTS.md").write_text("# guard\n")
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime, WorkspaceMount(roots=(ws,), scratch_roots=(scratch,))
    )
    w_ok = await runtime.invoke_direct(
        "write", {"path": str(ws / "calc.py"), "content": "x = 1\ny = 2\n"}
    )
    e_ok = await runtime.invoke_direct(
        "edit",
        {"path": str(ws / "calc.py"), "old_text": "x = 1", "new_text": "x = 9"},
    )
    g_ok = await runtime.invoke_direct(
        "grep", {"pattern": "x = 9", "path": str(ws)}
    )
    assert not w_ok.is_error and not e_ok.is_error and "calc.py" in g_ok.content

    blocked = await runtime.invoke_direct(
        "write", {"path": str(ws / "AGENTS.md"), "content": "bad"}
    )
    assert blocked.is_error is True

    tt_scope = runtime.scope(
        SessionIdentity(
            "s_tt", "t_tt", SpecialistId.TOP_TALENT, TaskKind.DISPATCH
        ),
        frozenset({"write"}),
    )
    denied_ws = await tt_scope.execute(
        ToolCall("c1", "write", "{}"),
        {"path": str(ws / "nope.py"), "content": "1"},
        session_id="s_tt",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert getattr(denied_ws, "is_error", False) is True


async def test_workspace_bash_strips_secrets_and_kills_process_group(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    runtime = NikaToolRuntime()
    fake_env = {
        "PATH": "/usr/bin:/bin",
        "SAFE_KEY": "ok_visible",
        "NIKA_API_KEY": "secret_1",
        "FEISHU_APP_SECRET": "secret_2",
        "POCKET_TOKEN": "secret_3",
    }
    register_workspace_tools(
        runtime, WorkspaceMount(roots=(ws,)), base_env=fake_env
    )
    (ws / "test_env.py").write_text(
        "import os\n"
        "def test_sanitized_environment():\n"
        "    assert os.environ['SAFE_KEY'] == 'ok_visible'\n"
        "    assert 'NIKA_API_KEY' not in os.environ\n"
        "    assert 'FEISHU_APP_SECRET' not in os.environ\n"
        "    assert 'POCKET_TOKEN' not in os.environ\n",
        encoding="utf-8",
    )
    env_out = await runtime.invoke_direct(
        "bash",
        {
            "command": f"{sys.executable} -m pytest -q test_env.py",
            "cwd": str(ws),
        },
    )
    assert env_out.is_error is False

    (ws / "notes.txt").write_text("follow me\n", encoding="utf-8")
    pid_file = ws / "grandchild.pid"
    cmd = (
        f"tail -f {ws / 'notes.txt'} & echo $! > {pid_file}; "
        f"tail -f {ws / 'notes.txt'}"
    )
    timed_out = await runtime.invoke_direct(
        "bash", {"command": cmd, "timeout_seconds": 0.35}
    )
    assert timed_out.is_error is True
    grand_pid = int(pid_file.read_text().strip())
    await asyncio.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(grand_pid, 0)


async def test_feishu_doc_replace_section_and_mandatory_readback() -> None:
    initial = (
        "# Architecture\n\n## Intro\nkeep intro\n\n"
        "## Rollout\nold rollout\n\n## Risks\nkeep risks\n"
    )
    doc_store = InMemoryFeishuDocStore({"doc_1": initial})
    runtime = NikaToolRuntime()
    register_feishu_doc_tools(runtime, doc_store)

    ok = await runtime.invoke_direct(
        "feishu_doc",
        {
            "action": "replace_section",
            "doc_token": "doc_1",
            "heading": "Rollout",
            "content": "canary 10% -> 100%",
        },
    )
    assert ok.is_error is False
    updated = await doc_store.read_doc("doc_1")
    assert "## Intro\nkeep intro" in updated
    assert "## Rollout\ncanary 10% -> 100%" in updated
    assert "## Risks\nkeep risks" in updated

    doc_store.drop_writes()
    scoped = runtime.scope(
        SessionIdentity(
            "doc_drop", "task_drop", SpecialistId.CODER, TaskKind.DISPATCH
        ),
        frozenset({"feishu_doc"}),
    )
    failed = await scoped.execute(
        ToolCall("drop_write", "feishu_doc", "{}"),
        {
            "action": "replace_section",
            "doc_token": "doc_1",
            "heading": "Rollout",
            "content": "silent drop attempt",
        },
        session_id="doc_drop",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert isinstance(failed, UncertainSettled)
    assert "read-back" in failed.content.lower()


async def test_pocket_rpc_idempotency_conflict_and_cloud_locked() -> None:
    server = LocalPocketContractServer(agent_token="pkt_tok")
    server.seed_event("ev_1", "2026-11-25", ("09:00", "10:00", "Standup"))
    server.seed_todo("td_lock", "Wake alarm", locked=True)
    async with httpx.AsyncClient(
        transport=server.asgi_transport(), base_url="http://pocket.local"
    ) as client:
        runtime = NikaToolRuntime()
        register_pocket_tools(
            runtime, PocketRpcClient("http://pocket.local", "pkt_tok", client)
        )
        params = {
            "event_date": "2026-11-25",
            "start_hhmm": "09:30",
            "end_hhmm": "10:30",
            "title": "Overlap",
        }
        s1 = await runtime.invoke_direct(
            "pocket", {"method": "event.set", "params": params}
        )
        s2 = await runtime.invoke_direct(
            "pocket", {"method": "event.set", "params": params}
        )
        assert s1.is_error is False and s1.content == s2.content
        listed = await runtime.invoke_direct(
            "pocket",
            {
                "method": "event.list",
                "params": {
                    "start_date": "2026-11-25",
                    "end_date": "2026-11-25",
                },
            },
        )
        assert '"has_conflict": true' in listed.content.lower()
        locked_res = await runtime.invoke_direct(
            "pocket",
            {"method": "todo.toggle", "params": {"todo_id": "td_lock"}},
        )
        assert (
            locked_res.is_error is True
            and "409 CLOUD_LOCKED" in locked_res.content
        )


class _EchoProvider:
    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del attempt, cancel
        text = request.messages[-1].content or ""
        if "LOCK_ERR" in text:
            return ModelResponse(
                content="ERROR: 409 CLOUD_LOCKED on alarm",
                finish_reason=FinishReason.STOP,
            )
        return ModelResponse(
            content=f"completed: {text[:40]}", finish_reason=FinishReason.STOP
        )


@dataclass(frozen=True)
class _PocketTestHarness:
    ledger: NikaLedger
    store: SQLiteEventStore
    client: httpx.AsyncClient
    tx: RecordedFeishuTransport
    adapter: PocketAdapter
    sched: NikaScheduler

    async def close(self) -> None:
        await self.sched.close()
        await self.client.aclose()
        self.store.close()
        await self.ledger.close()


def _make_pocket_harness(
    tmp_path: Path, server: LocalPocketContractServer
) -> _PocketTestHarness:
    init_git_repo(tmp_path / "work", {"a.md": "# A\n"})
    init_git_repo(tmp_path / "personal", {"b.md": "# B\n"})
    ledger = NikaLedger(tmp_path / "nika.db")
    store = SQLiteEventStore(str(tmp_path / "nika.db"))
    client = httpx.AsyncClient(
        transport=server.asgi_transport(), base_url="http://pocket.local"
    )
    tx = RecordedFeishuTransport()
    runtime = NikaToolRuntime()
    register_wiki_tools(
        runtime, WikiMount(tmp_path / "work", tmp_path / "personal")
    )
    register_session_tools(runtime, store, ledger)
    register_workspace_tools(runtime, WorkspaceMount(roots=(tmp_path,)))
    register_feishu_doc_tools(runtime, InMemoryFeishuDocStore())
    register_pocket_tools(
        runtime, PocketRpcClient("http://pocket.local", "pkt_tok", client)
    )
    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=[
            *(s.name for s in runtime.catalog()),
            *ORCHESTRATION_TOOLS,
        ],
        shared_skills_dir=REPO_ROOT / "skills",
    )
    adapter = PocketAdapter(
        PocketAdapterDeps("wh_sec", client, tx, "oc_owner_dm")
    )
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=_EchoProvider(),
            runtime=runtime,
            packs=packs,
            feishu_transport=tx,
            pocket_callback_sender=adapter.deliver_callback,
        )
    )
    adapter.bind_scheduler(sched)
    return _PocketTestHarness(ledger, store, client, tx, adapter, sched)


async def _send_pocket_webhook(
    h: _PocketTestHarness, did: str, cbk: str, prompt: str
) -> bool:
    ok = await h.adapter.handle_webhook(
        "Bearer wh_sec",
        PocketWebhookRequest(
            did,
            f"td_{did}",
            "@nika",
            prompt,
            "2026-11-25T08:00:00Z",
            f"http://pocket.local/v1/deliveries/{did}/result",
            cbk,
        ),
    )
    await h.sched.drain()
    return ok


async def test_pocket_webhook_silent_boundary_and_409_expiry(
    tmp_path: Path,
) -> None:
    server = LocalPocketContractServer(agent_token="pkt_tok")
    server.seed_delivery("del_ok", "cbk_1")
    server.seed_delivery("del_exp", "cbk_2", status="EXPIRED")
    server.seed_delivery("del_alert", "cbk_3")
    h = _make_pocket_harness(tmp_path, server)
    try:
        assert await _send_pocket_webhook(
            h, "del_ok", "cbk_1", "整理今日待办摘要"
        )
        assert server.deliveries["del_ok"]["status"] == "COMPLETED"
        assert len(h.tx.created_cards) == 0

        await _send_pocket_webhook(h, "del_exp", "cbk_2", "整理昨日待办")
        assert len(h.tx.created_cards) == 0

        await _send_pocket_webhook(h, "del_alert", "cbk_3", "LOCK_ERR check")
        assert len(h.tx.created_cards) == 1
    finally:
        await h.close()


async def test_workspace_wiki_deny_macos_alias_and_grep_guards(
    tmp_path: Path,
) -> None:
    wiki_dir = tmp_path / "work_wiki"
    wiki_dir.mkdir()
    (wiki_dir / "note.md").write_text("# Wiki\n")
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("TOP_SECRET_LINE\n")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "escape_link.txt").symlink_to(outside)

    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,), denied_write_roots=(wiki_dir,)),
    )
    denied = await runtime.invoke_direct(
        "write", {"path": str(wiki_dir / "note.md"), "content": "bypass"}
    )
    assert denied.is_error is True
    bad_rx = await runtime.invoke_direct(
        "grep", {"pattern": "[unclosed", "path": str(ws)}
    )
    assert bad_rx.is_error is True
    sym_grep = await runtime.invoke_direct(
        "grep", {"pattern": "TOP_SECRET_.*", "path": str(ws)}
    )
    assert sym_grep.content.startswith("No matches")
    null_bash = await runtime.invoke_direct(
        "bash", {"command": "echo ok", "timeout_seconds": None, "cwd": str(ws)}
    )
    assert null_bash.is_error is False and "ok" in null_bash.content


async def test_macos_tmp_alias_and_feishu_doc_fenced_h2() -> None:
    tmp_alias = Path("/tmp") / f"nika_alias_{os.getpid()}"
    tmp_alias.mkdir(exist_ok=True)
    try:
        rt_alias = NikaToolRuntime()
        register_workspace_tools(rt_alias, WorkspaceMount(roots=(tmp_alias,)))
        alias_w = await rt_alias.invoke_direct(
            "write", {"path": str(tmp_alias / "ok.txt"), "content": "hi"}
        )
        assert alias_w.is_error is False
    finally:
        for child in tmp_alias.glob("*"):
            child.unlink()
        tmp_alias.rmdir()

    fenced_doc = (
        "# Guide\n\n## Setup\n```bash\n## comment inside fence\necho 1\n```\n\n"
        "## Target\nold\n"
    )
    dstore = InMemoryFeishuDocStore({"d_fence": fenced_doc})
    rt = NikaToolRuntime()
    register_feishu_doc_tools(rt, dstore)
    f_res = await rt.invoke_direct(
        "feishu_doc",
        {
            "action": "replace_section",
            "doc_token": "d_fence",
            "heading": "Target",
            "content": "new",
        },
    )
    assert f_res.is_error is False
    after_doc = await dstore.read_doc("d_fence")
    assert "## comment inside fence\necho 1" in after_doc
    assert "## Target\nnew" in after_doc


class _NaturalLockSummaryProvider:
    def __init__(self) -> None:
        self.step = 0

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del request, attempt, cancel
        self.step += 1
        if self.step == 1:
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "c_lk",
                        "pocket",
                        '{"method":"todo.toggle","params":{"todo_id":"td_lk"}}',
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        return ModelResponse(
            content="该闹钟已在手机端上锁，无法远程关闭。",
            finish_reason=FinishReason.STOP,
        )


async def test_pocket_non_json_502_and_structured_lock_escalation(
    tmp_path: Path,
) -> None:
    def _bad_gateway(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="<html>502 Bad Gateway</html>")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_bad_gateway),
        base_url="http://pocket.local",
    ) as bad_client:
        rpc = PocketRpcClient("http://pocket.local", "tok", bad_client)
        out = await rpc.call("event.list", {})
        assert isinstance(out, Completed)
        assert out.is_error is True and "502" in out.content

    server = LocalPocketContractServer(agent_token="pkt_tok")
    server.seed_todo("td_lk", "Alarm", locked=True)
    server.seed_delivery("del_nl", "cbk_nl")
    h = _make_pocket_harness(tmp_path, server)
    h.sched.set_provider(_NaturalLockSummaryProvider())
    try:
        await _send_pocket_webhook(h, "del_nl", "cbk_nl", "帮我关掉闹钟")
        assert len(h.tx.created_cards) == 1
    finally:
        await h.close()


class _FlakyFeishuTransport(RecordedFeishuTransport):
    def __init__(self) -> None:
        super().__init__()
        self._failed_once = False

    async def send_card(self, channel_id: str, text: str) -> str:
        if not self._failed_once:
            self._failed_once = True
            raise RuntimeError("transient network drop")
        return await super().send_card(channel_id, text)


async def test_bash_nan_symlink_loop_and_unbound_pocket(
    tmp_path: Path,
) -> None:
    real_ws = tmp_path / "real_ws"
    real_ws.mkdir()
    sym_root = tmp_path / "sym_root"
    sym_root.symlink_to(real_ws)
    (real_ws / "loop").symlink_to(real_ws)

    rt = NikaToolRuntime()
    register_workspace_tools(rt, WorkspaceMount(roots=(sym_root,)))
    nan_res = await rt.invoke_direct(
        "bash", {"command": "echo nope", "timeout_seconds": float("nan")}
    )
    assert nan_res.is_error is True and "finite" in nan_res.content
    loop_res = await rt.invoke_direct(
        "write", {"path": str(sym_root / "loop" / "x.txt"), "content": "x"}
    )
    assert loop_res.is_error is True and "Symlink" in loop_res.content

    async with httpx.AsyncClient() as client:
        adapter = PocketAdapter(
            PocketAdapterDeps("sec", client, RecordedFeishuTransport())
        )
        req = PocketWebhookRequest(
            "d1", "t1", "@nika", "hi", "2026-11-25T08:00:00Z", "http://x/cb", "k"
        )
        with pytest.raises(RuntimeError, match="not bound"):
            await adapter.accept_verified_webhook(req)


async def test_deliver_retry_preserves_receipts_and_lock(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "retry.db")
    store = SQLiteEventStore(str(tmp_path / "retry.db"))
    rt = NikaToolRuntime()
    tx = _FlakyFeishuTransport()
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="feishu:om_retry",
                source=IngressSource.FEISHU,
                thread_key="feishu:dm:oc_retry",
                prompt="hi",
                reply_target=ReplyTarget(
                    kind=ReplyKind.FEISHU_CARD, channel_id="oc_retry"
                ),
            )
        )
        assert dec.task is not None
        rt.record_wiki_receipt(dec.task.session_id, "📝 Wiki: work:a.md · rev 1")
        rt.record_cloud_locked(dec.task.session_id)
        owner = TaskDeliveryOwner(
            dec.task,
            SchedulerDeps(ledger, store, _EchoProvider(), rt, {}, tx),
        )
        with pytest.raises(RuntimeError, match="transient"):
            await owner.deliver(
                FinalMessage("fm_1", dec.task.session_id, 1, 1, "done")
            )
        assert rt.get_wiki_receipts(dec.task.session_id)
        assert rt.is_cloud_locked(dec.task.session_id) is True
        await owner.deliver(
            FinalMessage("fm_1", dec.task.session_id, 1, 1, "done")
        )
        assert "rev 1" in tx.created_cards[0][2]
        assert rt.get_wiki_receipts(dec.task.session_id) == ()
        assert rt.is_cloud_locked(dec.task.session_id) is False
    finally:
        store.close()
        await ledger.close()


def test_h2_indices_preserve_feishu_arbitrary_fence_indent() -> None:
    lines = [
        "\t````markdown",
        "## Hidden backtick",
        "```",
        "## Still hidden backtick",
        "````",
        "    ~~~text",
        "## Hidden tilde",
        "~~~",
        "## Visible",
    ]

    assert find_h2_indices(lines) == [8]


async def test_feishu_doc_long_fence_does_not_close_on_short_run() -> None:
    initial = (
        "# Guide\n\n## Setup\n````markdown\n```\n## not a heading\n```\n````\n\n"
        "## Target\nold\n"
    )
    store = InMemoryFeishuDocStore({"doc_long_fence": initial})
    runtime = NikaToolRuntime()
    register_feishu_doc_tools(runtime, store)
    result = await runtime.invoke_direct(
        "feishu_doc", {"action": "read", "doc_token": "doc_long_fence"}
    )
    assert result.is_error is False
    assert result.content.startswith("[H2 Sections: Setup, Target]")


async def test_feishu_doc_append_rejects_duplicate_normalized_heading() -> None:
    initial = "# Doc\n\n## Existing\nkeep\n"
    store = InMemoryFeishuDocStore({"doc_duplicate": initial})
    runtime = NikaToolRuntime()
    register_feishu_doc_tools(runtime, store)
    result = await runtime.invoke_direct(
        "feishu_doc",
        {
            "action": "append",
            "doc_token": "doc_duplicate",
            "heading": "## Existing",
            "content": "duplicate body",
        },
    )
    assert result.is_error is True
    assert "already exists" in result.content
    assert await store.read_doc("doc_duplicate") == initial


async def test_feishu_doc_replace_preserves_untouched_source_spans() -> None:
    initial = (
        "# Doc\n\n\n"
        "## Keep\n  indented\n\n\n"
        "## Target\nold\n\n"
        "## After\n\tkeep tab  \n\n"
    )
    expected = (
        "# Doc\n\n\n"
        "## Keep\n  indented\n\n\n"
        "## Target\nnew\n\n"
        "## After\n\tkeep tab  \n\n"
    )
    store = InMemoryFeishuDocStore({"doc_spans": initial})
    runtime = NikaToolRuntime()
    register_feishu_doc_tools(runtime, store)
    result = await runtime.invoke_direct(
        "feishu_doc",
        {
            "action": "replace_section",
            "doc_token": "doc_spans",
            "heading": "Target",
            "content": "new",
        },
    )
    assert result.is_error is False
    assert await store.read_doc("doc_spans") == expected


def test_callback_url_rejects_malformed_ports_without_raising() -> None:
    assert _valid_callback_url("https://example.com:bad/cb", "") is False
    assert (
        _valid_callback_url(
            "https://example.com:bad/cb", "https://example.com"
        )
        is False
    )
    assert (
        _valid_callback_url("https://example.com/cb", "https://example.com:bad")
        is False
    )


def test_callback_url_normalizes_default_ports_and_allows_empty_origin(
) -> None:
    assert (
        _valid_callback_url(
            "https://example.com:443/cb", "https://example.com"
        )
        is True
    )
    assert (
        _valid_callback_url(
            "http://example.com/cb", "http://example.com:80"
        )
        is True
    )
    assert (
        _valid_callback_url(
            "https://example.com:444/cb", "https://example.com"
        )
        is False
    )
    assert _valid_callback_url("http://other.example/cb", "") is True


async def test_pocket_mutation_transport_error_is_uncertain() -> None:
    def _disconnect(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection dropped", request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_disconnect),
        base_url="http://pocket.local",
    ) as client:
        rpc = PocketRpcClient("http://pocket.local", "tok", client)
        mutation = await rpc.call("event.set", {}, operation_id="op_disconnect")
        assert isinstance(mutation, UncertainSettled)

        read = await rpc.call("event.list", {})
        assert isinstance(read, Completed)
        assert read.is_error is True


class _EscalationFailureTransport(RecordedFeishuTransport):
    async def send_card(self, channel_id: str, text: str) -> str:
        del channel_id, text
        raise RuntimeError("Feishu escalation failed")


async def test_pocket_callback_success_tolerates_escalation_failure() -> None:
    requests: list[httpx.Request] = []

    def _accepted(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_accepted),
        base_url="http://pocket.local",
    ) as client:
        adapter = PocketAdapter(
            PocketAdapterDeps(
                webhook_secret="secret",
                http_client=client,
                feishu_transport=_EscalationFailureTransport(),
                owner_dm_channel="oc_owner",
            )
        )
        target = ReplyTarget(
            kind=ReplyKind.POCKET_CALLBACK,
            callback_url="http://pocket.local/v1/deliveries/d1/result",
            callback_token="callback-token",
            notify_channel_id="oc_owner",
            metadata={"notify_requested": True},
        )
        await adapter.deliver_callback(
            PocketCallbackNotice(target=target, text="done")
        )
    assert len(requests) == 1
