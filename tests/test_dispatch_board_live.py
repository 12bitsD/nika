"""Live dispatch progress SSE, global queue ranks, and Studio Task List UI."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from nika.contracts import ReportStatus, SpecialistId, TaskKind, TaskStatus
from nika.runtime.dispatch_view import build_dispatch_board
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import ChildTaskSpec
from tests.support import REPO_ROOT
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


async def _mk_dispatch(
    ledger: NikaLedger,
    task_id: str,
    *,
    thread: str,
    spec: str = "coder",
    parent: str = "task_p",
) -> Any:
    return await ledger.create_card_agent_task(
        ChildTaskSpec(
            parent_task_id=parent,
            origin_event_id=f"ev_{task_id}",
            origin_call_id=f"call_{task_id}",
            thread_key=thread,
            kind=TaskKind.DISPATCH,
            specialist=spec,
            depth=1,
            prompt=(
                "修掉派单卡一直卡在排队中的问题\n\n"
                "[Files]\n- src/nika/web/static/dispatch_card.js\n\n"
                "[Constraints]\n单 PR 范围\n\n"
                "[Acceptance]\npytest 全绿"
            ),
            async_wait=True,
        )
    )


async def test_dispatch_board_computes_global_queue_ahead_and_busy_elsewhere(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "board.db")
    try:
        t_run = await _mk_dispatch(
            ledger, "task_run", thread="web:other", spec="coder"
        )
        assert await ledger.mark_task_running(t_run.task_id)
        t_q1 = await _mk_dispatch(
            ledger, "task_q1", thread="web:home", spec="coder"
        )
        t_q2 = await _mk_dispatch(
            ledger, "task_q2", thread="web:home", spec="coder"
        )
        t_ev = await _mk_dispatch(
            ledger, "task_eval", thread="web:home", spec="eval"
        )

        board = await build_dispatch_board(ledger, "web:home")
        by_id = {it["task_id"]: it for it in board["dispatch_tasks"]}
        assert set(by_id) == {t_q1.task_id, t_q2.task_id, t_ev.task_id}

        q1 = by_id[t_q1.task_id]
        assert q1["status"] == "queued"
        assert q1["queue_position"] == 1
        assert q1["ahead_count"] == 0
        assert q1["busy_elsewhere"] is False
        assert q1["running_preview"] == ""
        assert q1["files"] == ["src/nika/web/static/dispatch_card.js"]

        q2 = by_id[t_q2.task_id]
        assert q2["queue_position"] == 2
        assert q2["ahead_count"] == 1
        assert q2["busy_elsewhere"] is False

        ev = by_id[t_ev.task_id]
        assert ev["ahead_count"] == 0
        assert ev["queue_position"] == 1

        assert board["thread_activity"]["queued"] == 3
        assert board["thread_activity"]["running"] == 0

        # Once task_run settles and task_q1 starts, ranks shift immediately.
        await ledger.settle_delivered(t_run.task_id, "msg_1", "ok")
        assert await ledger.mark_task_running(t_q1.task_id)
        board2 = await build_dispatch_board(ledger, "web:home")
        by_id2 = {it["task_id"]: it for it in board2["dispatch_tasks"]}
        assert by_id2[t_q1.task_id]["status"] == TaskStatus.RUNNING.value
        assert by_id2[t_q1.task_id]["started_at"]
        assert by_id2[t_q2.task_id]["queue_position"] == 2
        assert by_id2[t_q2.task_id]["ahead_count"] == 1
        assert by_id2[t_q2.task_id]["busy_elsewhere"] is False
        assert board2["thread_activity"]["running"] == 1
        assert board2["thread_activity"]["queued"] == 2
        assert board2["thread_activity"]["specs"] == ["coder"]
    finally:
        await ledger.close()


def test_dispatch_card_duration_states_and_empty_sections() -> None:
    out = _run_node(
        f"import {{ DispatchCard }} from '{_STATIC}dispatch_card.js';\n"
        "const card = new DispatchCard(fakeDoc, {});\n"
        "card.update({ specialist: 'coder', sender: 'main', mode: 'async', "
        "status: 'queued', createdAt: '2026-12-11T00:00:00Z', "
        "updatedAt: '2026-12-11T00:00:00Z' });\n"
        "const queuedDur = card.durationEl.textContent;\n"
        "const emptyBodyHidden = card.body.classList.contains('hidden');\n"
        "const emptyFootHidden = card.foot.classList.contains('hidden');\n"
        "card.setQueueInfo({ aheadCount: 2, runningPreview: '跑第一个任务' });\n"
        "const queuedSub = card.subText.textContent;\n"
        "card.update({ status: 'running', startedAt: '2026-12-11T00:00:10Z' });\n"
        "card.setActivity('Step 1 · bash rg -n foo');\n"
        "card.renderDuration(Date.parse('2026-12-11T00:00:22Z'));\n"
        "const runningDur = card.durationEl.textContent;\n"
        "const runningSub = card.subText.textContent;\n"
        "card.update({ status: 'done', reportStatus: 'done', "
        "updatedAt: '2026-12-11T00:00:25Z', summary: '修好了' });\n"
        "const doneDur = card.durationEl.textContent;\n"
        "const collapsedFootHidden = card.foot.classList.contains('hidden');\n"
        "const doneGoalHidden = card.body.classList.contains('hidden');\n"
        "const doneSummary = card._mdSource.summary;\n"
        "card.headToggle.onclick();\n"
        "const footHidden = card.foot.classList.contains('hidden');\n"
        "const collapsedPreview = card.previewEl.textContent;\n"
        "// Late queued sync must not clobber terminal done.\n"
        "card.update({ status: 'queued' });\n"
        "const finalStatus = card.state.status;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  queuedDur, emptyBodyHidden, emptyFootHidden, queuedSub,\n"
        "  runningDur, runningSub, doneDur, collapsedFootHidden,\n"
        "  doneGoalHidden, doneSummary, collapsedPreview, footHidden, finalStatus,\n"
        "}));"
    )
    assert out["queuedDur"] == "—"
    assert out["emptyBodyHidden"] is True
    assert out["emptyFootHidden"] is True
    assert "前面还有 2 个任务" in out["queuedSub"]
    assert out["runningDur"] == "12.0s"
    assert "Step 1" in out["runningSub"]
    assert out["doneDur"] == "15.0s"
    assert out["collapsedFootHidden"] is False
    assert out["doneGoalHidden"] is True
    assert out["doneSummary"] == "修好了"
    assert out["footHidden"] is True
    assert out["collapsedPreview"] == "修好了"
    assert out["finalStatus"] == "done"


def test_dispatch_visible_in_main_feed_with_live_task_list_and_no_crosstalk() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "let active = 'main';\n"
        "const runningCalls = [];\n"
        "let switched = '';\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  activeAgent: () => active,\n"
        "  onRunning: (ids, spec) => runningCalls.push([ids, spec]),\n"
        "  onSwitchSpecialist: (s) => { switched = s; },\n"
        "});\n"
        "feed.applyEvent({ kind: 'task_started', task_id: 'd1', specialist: 'coder',\n"
        "  seq: 1, created_at: '2026-12-11T00:00:00Z', payload: {\n"
        "    kind: 'dispatch', status: 'queued', sender_specialist: 'main',\n"
        "    dispatch: { goal: '修 UI 卡片', files: [], mode: 'async' } } });\n"
        "feed.applyEvent({ kind: 'task_started', task_id: 'd2', specialist: 'coder',\n"
        "  seq: 2, created_at: '2026-12-11T00:00:01Z', payload: {\n"
        "    kind: 'dispatch', status: 'queued', sender_specialist: 'main',\n"
        "    dispatch: { goal: '修第二个任务', files: [], mode: 'async' } } });\n"
        "const v1 = feed.turns.get('d1');\n"
        "const visibleInMain = !v1.root.classList.contains('hidden');\n"
        "const projected = v1.root.classList.contains('is-dispatch-projection');\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'd1', specialist: 'coder',\n"
        "  seq: 3, created_at: '2026-12-11T00:00:05Z', payload: {\n"
        "    state: 'running', started_at: '2026-12-11T00:00:05Z' } });\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: '', specialist: 'coder',\n"
        "  seq: 4, payload: { state: 'queue_updated', op: 'dispatch_board',\n"
        "    dispatch_tasks: [\n"
        "      { task_id: 'd1', specialist: 'coder', sender_specialist: 'main',\n"
        "        status: 'running', started_at: '2026-12-11T00:00:05Z',\n"
        "        title: '修 UI 卡片' },\n"
        "      { task_id: 'd2', specialist: 'coder', sender_specialist: 'main',\n"
        "        status: 'queued', queue_position: 2, ahead_count: 1,\n"
        "        title: '修第二个任务' }\n"
        "    ] } });\n"
        "feed.applyEvent({ kind: 'step', task_id: 'd1', specialist: 'coder',\n"
        "  seq: 5, payload: { step: 2, status: 'running', tools: [\n"
        "    { index: 0, name: 'bash', args_summary: 'pytest -q' } ] } });\n"
        "const boardHidden = feed.board.root.classList.contains('hidden');\n"
        "const row1 = feed.board.rows.get('d1');\n"
        "const row2 = feed.board.rows.get('d2');\n"
        "const stats = feed.board.headStats.textContent;\n"
        "const sysNoise = feed.sysLines.length;\n"
        "const noMarkdownFrames = feed.frames.pending?.size === 0 || !feed.frames.pending;\n"
        "feed.applyEvent({ kind: 'text_delta', task_id: 'd1', specialist: 'coder',\n"
        "  seq: 6, payload: { text: '<b>chunk</b>' } });\n"
        "const mdPending = feed.frames.queue?.length || 0;\n"
        "feed.applyFilter();\n"
        "const lastRunning = runningCalls[runningCalls.length - 1];\n"
        "row2.spec.onclick();\n"
        "active = 'coder';\n"
        "feed.applyFilter();\n"
        "const unprojectedInCoder = !v1.root.classList.contains('is-dispatch-projection');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  visibleInMain, projected, boardHidden, stats, sysNoise,\n"
        "  cardStatus: v1.dispatchCard.state.status,\n"
        "  cardActivity: v1.dispatchCard.subText.textContent,\n"
        "  row1Meta: row1.meta.textContent, row2Meta: row2.meta.textContent,\n"
        "  lastRunning, switched, mdPending, unprojectedInCoder,\n"
        "}));"
    )
    assert out["visibleInMain"] is True
    assert out["projected"] is True
    assert out["boardHidden"] is False
    assert "1 执行中" in out["stats"]
    assert "1 排队" in out["stats"]
    assert out["sysNoise"] == 0
    assert out["cardStatus"] == "running"
    assert "Step 2" in out["cardActivity"]
    assert "bash pytest -q" in out["cardActivity"]
    assert "bash pytest -q" in out["row1Meta"]
    assert "排队第 1 位" in out["row2Meta"]
    # main's top-bar running state must not adopt coder's task
    assert out["lastRunning"][0] is False
    assert out["switched"] == "coder"
    assert out["mdPending"] == 0
    assert out["unprojectedInCoder"] is True


class _BlockingWorkerProvider:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def complete(
        self, request: Any, *, attempt: int, cancel: asyncio.Event
    ) -> Any:
        from nextloop import FinishReason, ModelResponse, ToolCall

        del attempt, cancel
        if any(t.name == "message_peer" for t in request.tools):
            return ModelResponse(
                content="收到回执", finish_reason=FinishReason.STOP
            )
        self.calls += 1
        idx = self.calls
        if idx == 1:
            self.started.set()
            await self.release.wait()
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    f"rep_{idx}",
                    "report_task",
                    f'{{"status":"done","summary":"done {idx}"}}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_scheduler_emits_running_and_dispatch_board_sse_and_http(
    tmp_path: Path,
) -> None:
    import httpx

    from nika.contracts import (
        PeerMessageRequest,
        ReplyKind,
        ReplyTarget,
    )
    from nika.core.tools import NikaToolRuntime
    from nika.im.feishu import FeishuAdapter
    from nika.runtime.events import OutputEventBus
    from nika.runtime.orchestration import register_specialist_orchestration
    from nika.runtime.scheduler import NikaScheduler, SchedulerDeps
    from nika.web.auth import SingleUserAuth
    from nika.web.http_app import HttpDaemonDeps, create_http_app
    from tests.support import build_ledger_store, load_integration_packs

    storage = build_ledger_store(tmp_path / "e2e.db")
    ledger = storage.ledger
    runtime = NikaToolRuntime()
    packs = load_integration_packs(runtime)
    register_specialist_orchestration(runtime, ledger, packs, lambda _t: None)  # type: ignore[arg-type, return-value]
    provider = _BlockingWorkerProvider()
    feishu = FeishuAdapter(scheduler=None, allowlist=frozenset())  # type: ignore[arg-type]
    bus = OutputEventBus(ledger)
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=storage.store,
            provider=provider,
            runtime=runtime,
            packs=packs,
            feishu_transport=None,  # type: ignore[arg-type]
            event_bus=bus,
        )
    )
    feishu._scheduler = sched
    tk = "web:board_e2e"
    try:
        parent = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="web:b1",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="派单",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        for i in (1, 2):
            await sched._execute_peer_message_child(
                parent,
                PeerMessageRequest(
                    specialist=SpecialistId.CODER,
                    message=f"任务 {i}",
                    wait=False,
                ),
                call_key=f"call_{i}",
            )
        await asyncio.wait_for(provider.started.wait(), timeout=5)

        board_events = [
            e
            for e in await ledger.list_output_events(tk)
            if e.kind == "state_sync"
            and e.payload.get("op") == "dispatch_board"
        ]
        assert board_events
        latest = board_events[-1].payload["dispatch_tasks"]
        assert len(latest) == 2
        statuses = {it["status"]: it for it in latest}
        assert "running" in statuses and "queued" in statuses
        assert statuses["queued"]["ahead_count"] == 1

        auth = SingleUserAuth.from_plaintext("pw")
        app = create_http_app(
            HttpDaemonDeps(
                feishu_adapter=feishu,
                event_bus=bus,
                auth=auth,
                scheduler=sched,
                ledger=ledger,
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            r = await client.get(f"/api/threads/{tk}/dispatch-board")
            assert r.status_code == 200
            data = r.json()
            assert len(data["dispatch_tasks"]) == 2
            assert data["thread_activity"]["running"] == 1
            rh = await client.get(f"/api/threads/{tk}/history?include_panels=1")
            assert rh.status_code == 200
            hd = rh.json()
            assert len(hd["dispatch_tasks"]) == 2
            assert hd["thread_activity"]["running"] == 1

        provider.release.set()
        for _ in range(50):
            await asyncio.wait_for(sched.drain(), timeout=10)
            if not await ledger.list_open_card_tasks(tk):
                break
            await asyncio.sleep(0.05)
        remaining = await ledger.list_open_card_tasks(tk)
        assert [(t.task_id, t.kind, str(t.specialist), t.status) for t in remaining] == []

        all_evs = await ledger.list_output_events(tk)
        running_syncs = [
            e
            for e in all_evs
            if e.kind == "state_sync" and e.payload.get("state") == "running"
        ]
        assert len(running_syncs) >= 2
        final_boards = [
            e
            for e in all_evs
            if e.kind == "state_sync"
            and e.payload.get("op") == "dispatch_board"
        ]
        assert final_boards[-1].payload["dispatch_tasks"] == []
        settled_boards = [
            e
            for e in final_boards
            if e.payload["dispatch_tasks"] == []
        ]
        assert settled_boards
    finally:
        await sched.close()
        await storage.close()


def test_stylesheet_css_braces_are_balanced() -> None:
    """An unclosed rule block silently swallows all subsequent card styles."""
    css = (REPO_ROOT / "src/nika/web/static/styles.css").read_text(encoding="utf-8")
    depth = 0
    in_comment = False
    i = 0
    while i < len(css):
        if in_comment:
            end = css.find("*/", i)
            if end < 0:
                break
            in_comment = False
            i = end + 2
            continue
        if css[i : i + 2] == "/*":
            in_comment = True
            i += 2
            continue
        if css[i] == "{":
            depth += 1
        elif css[i] == "}":
            depth -= 1
            assert depth >= 0
        i += 1
    assert depth == 0


def test_late_running_cannot_clobber_done_or_need_decision_and_epoch_guard() -> None:
    out = _run_node(
        f"import {{ DispatchCard }} from '{_STATIC}dispatch_card.js';\n"
        f"import {{ DispatchBoard }} from '{_STATIC}dispatch_board.js';\n"
        "const c = new DispatchCard(fakeDoc, {});\n"
        "c.update({ specialist: 'coder', status: 'running', startedAt: '2026-12-11T00:00:00Z' });\n"
        "c.update({ status: 'done', reportStatus: 'done', updatedAt: '2026-12-11T00:00:05Z', summary: 'ok' });\n"
        "c.update({ status: 'running' });\n"
        "const afterLateRunOnDone = c.state.status;\n"
        "const c2 = new DispatchCard(fakeDoc, {});\n"
        "c2.update({ specialist: 'coder', status: 'running', startedAt: '2026-12-11T00:00:00Z' });\n"
        "c2.update({ status: 'need_decision', reportStatus: 'need_decision' });\n"
        "c2.update({ status: 'running' });\n"
        "const afterLateRunOnDecision = c2.state.status;\n"
        "c2.update({ allowResume: true, status: 'running', reportStatus: '' });\n"
        "const afterExplicitResume = c2.state.status;\n"
        "let resolveFetch;\n"
        "const board = new DispatchBoard(fakeDoc, {\n"
        "  fetchBoard: () => new Promise((res) => { resolveFetch = res; }),\n"
        "});\n"
        "board.items.set('t_old', { task_id: 't_old', specialist: 'coder', sender_specialist: 'main', status: 'queued', title: 'old' });\n"
        "board.scheduleBoardFetch();\n"
        "await new Promise((r) => setTimeout(r, 90));\n"
        "// Newer SSE arrives before the stale HTTP snapshot resolves.\n"
        "board.applyTasks([{ task_id: 't_new', specialist: 'coder', status: 'running', title: 'new' }]);\n"
        "resolveFetch({ dispatch_tasks: [{ task_id: 't_old', specialist: 'coder', status: 'queued', title: 'stale' }] });\n"
        "await Promise.resolve();\n"
        "const keysAfterStale = [...board.items.keys()];\n"
        "board.dispose();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterLateRunOnDone, afterLateRunOnDecision, afterExplicitResume, keysAfterStale,\n"
        "}));"
    )
    assert out["afterLateRunOnDone"] == "done"
    assert out["afterLateRunOnDecision"] == "need_decision"
    assert out["afterExplicitResume"] == "running"
    assert out["keysAfterStale"] == ["t_new"]


async def test_board_redacts_running_preview_and_uses_exact_started_at(
    tmp_path: Path,
) -> None:
    from nika.runtime.events import OutputEventBus

    ledger = NikaLedger(tmp_path / "redact.db")
    try:
        bus = OutputEventBus(ledger)
        t_run = await _mk_dispatch(
            ledger, "run_secret", thread="web:other", spec="coder"
        )
        assert await ledger.mark_task_running(t_run.task_id)
        running_row = await ledger.get_task(t_run.task_id)
        assert running_row is not None
        await bus.emit(
            thread_key="web:other",
            task_id=t_run.task_id,
            session_id=t_run.session_id,
            specialist="coder",
            kind="state_sync",
            payload={
                "state": "running",
                "started_at": running_row.updated_at,
                "note": "Authorization: Bearer super-secret-token-abc",
            },
        )
        # Inject a secret into the running prompt via a fresh dispatch prompt.
        t_sec = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id="task_p",
                origin_event_id="ev_sec",
                origin_call_id="call_sec",
                thread_key="web:other2",
                kind=TaskKind.DISPATCH,
                specialist="eval",
                depth=1,
                prompt="deploy with Authorization: Bearer super-secret-token-abc",
            )
        )
        assert await ledger.mark_task_running(t_sec.task_id)
        await _mk_dispatch(ledger, "wait_eval", thread="web:home", spec="eval")

        board = await build_dispatch_board(ledger, "web:home")
        item = board["dispatch_tasks"][0]
        assert "super-secret-token-abc" not in item["running_preview"]
        assert "Bearer" not in item["running_preview"] or "***" in item["running_preview"]

        board_other = await build_dispatch_board(ledger, "web:other")
        assert (
            board_other["dispatch_tasks"][0]["started_at"]
            == running_row.updated_at
        )
    finally:
        await ledger.close()


async def test_partial_prefetched_queue_does_not_wipe_other_specialist_ranks(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "partial.db")
    try:
        t_run = await _mk_dispatch(
            ledger, "c_run", thread="web:other", spec="coder"
        )
        assert await ledger.mark_task_running(t_run.task_id)
        await _mk_dispatch(ledger, "c_wait", thread="web:home", spec="coder")
        t_ev = await _mk_dispatch(
            ledger, "e_run", thread="web:home", spec="eval"
        )
        assert await ledger.mark_task_running(t_ev.task_id)

        partial = await ledger.list_team_queue_snapshots(["eval"], limit=50)
        board = await build_dispatch_board(
            ledger, "web:home", prefetched_queues=partial
        )
        by_id = {it["specialist"]: it for it in board["dispatch_tasks"]}
        assert by_id["coder"]["ahead_count"] == 0
        assert by_id["coder"]["queue_position"] == 1
        assert by_id["coder"]["busy_elsewhere"] is False
    finally:
        await ledger.close()


def test_inflight_http_snapshot_cannot_revive_done_and_syncs_queue() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const pending = [];\n"
        "const api = () => new Promise((res) => {\n"
        "  pending.push((data) => res({ ok: true, json: async () => data }));\n"
        "});\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  currentThread: () => 'web:t',\n"
        "  api,\n"
        "});\n"
        "feed.applyHistory([\n"
        "  { task_id: 'd1', session_id: 's1', kind: 'dispatch', specialist: 'coder', prompt: 'job', status: 'running' },\n"
        "], []);\n"
        "const view = feed.turns.get('d1');\n"
        "view.updateDispatch({\n"
        "  taskId: 'd1', sender: 'main', specialist: 'coder', status: 'running',\n"
        "  mode: 'async', startedAt: '2026-12-11T00:00:00Z',\n"
        "});\n"
        "feed.board.upsertFromCard(view.dispatchCard);\n"
        "feed.board.scheduleBoardFetch();\n"
        "await new Promise((r) => setTimeout(r, 90));\n"
        "// Task settles via SSE while HTTP snapshot is still in flight.\n"
        "feed.applyEvent({\n"
        "  kind: 'agent_report', task_id: 'd1', session_id: 's1', specialist: 'coder',\n"
        "  payload: { text: 'done', report_status: 'done' },\n"
        "  created_at: '2026-12-11T00:00:10Z',\n"
        "});\n"
        "const afterDone = feed.board.items.has('d1');\n"
        "pending[0]({\n"
        "  dispatch_tasks: [{ task_id: 'd1', specialist: 'coder', sender_specialist: 'main', status: 'running', title: 'stale' }],\n"
        "});\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const afterStaleHttp = feed.board.items.has('d1');\n"
        "// Fallback HTTP board fetch must also sync queue ranks onto cards.\n"
        "const q = feed.ensureTurn('q1', 'coder', 's2');\n"
        "q.updateDispatch({\n"
        "  taskId: 'q1', sender: 'main', specialist: 'coder', status: 'queued',\n"
        "  mode: 'async', createdAt: '2026-12-11T00:01:00Z',\n"
        "});\n"
        "feed.board.upsertFromCard(q.dispatchCard);\n"
        "feed.board.scheduleBoardFetch();\n"
        "await new Promise((r) => setTimeout(r, 90));\n"
        "pending[1]({\n"
        "  dispatch_tasks: [{\n"
        "    task_id: 'q1', specialist: 'coder', sender_specialist: 'main',\n"
        "    status: 'queued', title: 'q', queue_position: 3, ahead_count: 2,\n"
        "    busy_elsewhere: true, running_preview: 'other card job',\n"
        "  }],\n"
        "});\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const qState = {\n"
        "  pos: q.dispatchCard.state.queuePosition,\n"
        "  ahead: q.dispatchCard.state.aheadCount,\n"
        "  busy: q.dispatchCard.state.busyElsewhere,\n"
        "};\n"
        "feed.board.dispose();\n"
        "process.stdout.write(JSON.stringify({ afterDone, afterStaleHttp, qState }));"
    )
    assert out["afterDone"] is True
    assert out["afterStaleHttp"] is True
    assert out["qState"] == {"pos": 3, "ahead": 2, "busy": True}


def test_approval_pause_excluded_from_card_and_board_duration() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const view = feed.ensureTurn('d_ap', 'coder', 's1');\n"
        "view.updateDispatch({\n"
        "  taskId: 'd_ap', sender: 'main', specialist: 'coder', status: 'running',\n"
        "  mode: 'async', startedAt: '2026-12-11T00:00:10Z',\n"
        "  createdAt: '2026-12-11T00:00:00Z',\n"
        "});\n"
        "feed.board.upsertFromCard(view.dispatchCard);\n"
        "// Enter need_decision after 5s of execution.\n"
        "feed.applyEvent({\n"
        "  kind: 'need_decision', task_id: 'd_ap', session_id: 's1', specialist: 'coder',\n"
        "  payload: { approval_id: 'ap_1', text: 'ok?' },\n"
        "  created_at: '2026-12-11T00:00:15Z',\n"
        "});\n"
        "const frozenDur = view.dispatchCard.durationEl.textContent;\n"
        "// Wait 120s for human approval, then resume via state_sync(resumed).\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 'd_ap', session_id: 's1', specialist: 'coder',\n"
        "  payload: { state: 'resumed' },\n"
        "  created_at: '2026-12-11T00:02:15Z',\n"
        "});\n"
        "// 5s after resume: total active execution = 5s + 5s = 10.0s.\n"
        "const nowAfterResume = Date.parse('2026-12-11T00:02:20Z');\n"
        "view.dispatchCard.renderDuration(nowAfterResume);\n"
        "feed.board.renderTimers(nowAfterResume);\n"
        "const cardAfterResume = view.dispatchCard.durationEl.textContent;\n"
        "const boardAfterResume = feed.board.rows.get('d_ap').dur.textContent;\n"
        "// Settle 10s after resume: total active execution = 15.0s.\n"
        "feed.applyEvent({\n"
        "  kind: 'agent_report', task_id: 'd_ap', session_id: 's1', specialist: 'coder',\n"
        "  payload: { text: 'done', report_status: 'done' },\n"
        "  created_at: '2026-12-11T00:02:25Z',\n"
        "});\n"
        "const finalDur = view.dispatchCard.durationEl.textContent;\n"
        "feed.board.dispose();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  frozenDur, cardAfterResume, boardAfterResume, finalDur,\n"
        "}));"
    )
    assert out["frozenDur"] == "5.0s"
    assert out["cardAfterResume"] == "10.0s"
    assert out["boardAfterResume"] == "10.0s"
    assert out["finalDur"] == "15.0s"


async def test_legacy_started_at_fallback_and_blocked_not_waiting(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "waiting.db")
    try:
        t_legacy = await _mk_dispatch(
            ledger, "legacy_run", thread="web:w", spec="coder"
        )
        await ledger._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET status = ?, created_at = ?, updated_at = ? "
                "WHERE task_id = ?",
                (
                    TaskStatus.RUNNING.value,
                    "2026-12-11T00:00:00+00:00",
                    "2026-12-11T00:05:00+00:00",
                    t_legacy.task_id,
                ),
            )
        )
        t_wait = await _mk_dispatch(
            ledger, "need_ap", thread="web:w", spec="eval"
        )
        await ledger.set_task_status(t_wait.task_id, TaskStatus.NEED_DECISION)
        await ledger.record_report(
            t_wait.task_id,
            ReportStatus.NEED_DECISION,
            "是否允许执行？ [scope: session]",
        )
        t_blocked = await _mk_dispatch(
            ledger, "blocked_old", thread="web:w", spec="coder"
        )
        await ledger.record_report(
            t_blocked.task_id, ReportStatus.BLOCKED, "等待外部依赖"
        )
        await ledger.set_task_status(t_blocked.task_id, TaskStatus.BLOCKED)

        board = await build_dispatch_board(ledger, "web:w")
        by_id = {it["task_id"]: it for it in board["dispatch_tasks"]}
        assert (
            by_id[t_legacy.task_id]["started_at"]
            == "2026-12-11T00:00:00+00:00"
        )
        assert board["thread_activity"]["waiting"] == 1
        assert t_blocked.task_id not in by_id
    finally:
        await ledger.close()

    out = _run_node(
        f"import {{ DispatchBoard }} from '{_STATIC}dispatch_board.js';\n"
        "const board = new DispatchBoard(fakeDoc, {});\n"
        "board.applyTasks([\n"
        "  { task_id: 'b1', specialist: 'coder', status: 'blocked', report_status: 'blocked', title: 'old blocked' },\n"
        "  { task_id: 'n1', specialist: 'coder', status: 'need_decision', report_status: 'need_decision', title: 'pending' },\n"
        "]);\n"
        "const stats = board.headStats.textContent;\n"
        "const size = board.items.size;\n"
        "board.dispose();\n"
        "process.stdout.write(JSON.stringify({ stats, size }));"
    )
    assert out["stats"] == "? 1 待拍板 · ■ 1 受阻"
    assert out["size"] == 2


async def test_sse_board_push_skips_started_at_sql_and_caches_queues(
    tmp_path: Path,
) -> None:
    from nika.core.tools import NikaToolRuntime
    from nika.runtime.events import OutputEventBus
    from nika.runtime.scheduler import NikaScheduler
    from tests.support import build_ledger_store, make_scheduler_deps

    storage = build_ledger_store(tmp_path / "sse_sql.db")
    ledger = storage.ledger
    bus = OutputEventBus(ledger)
    deps = make_scheduler_deps(storage, None, NikaToolRuntime())
    deps.event_bus = bus
    sched = NikaScheduler(deps)
    output_queries = 0
    snapshot_calls: list[list[str]] = []
    orig_output = ledger.list_output_events_for_tasks
    orig_snapshots = ledger.list_team_queue_snapshots

    async def _spy_output(*a: Any, **k: Any) -> Any:
        nonlocal output_queries
        output_queries += 1
        return await orig_output(*a, **k)

    async def _spy_snapshots(specs: list[str], **k: Any) -> Any:
        snapshot_calls.append(sorted(specs))
        return await orig_snapshots(specs, **k)

    spied: Any = ledger
    spied.list_output_events_for_tasks = _spy_output
    spied.list_team_queue_snapshots = _spy_snapshots
    try:
        first_id = ""
        for idx in (1, 2, 3):
            tk = f"web:card{idx}"
            tc = await _mk_dispatch(ledger, f"c_{idx}", thread=tk, spec="coder")
            await ledger.mark_task_running(tc.task_id)
            running_row = await ledger.get_task(tc.task_id)
            assert running_row is not None
            await bus.emit(
                thread_key=tk,
                task_id=tc.task_id,
                session_id=tc.session_id,
                specialist="coder",
                kind="state_sync",
                payload={
                    "state": "running",
                    "started_at": running_row.updated_at,
                },
            )
            await _mk_dispatch(ledger, f"e_{idx}", thread=tk, spec="eval")
            if idx == 1:
                first_id = tc.task_id

        snapshot_calls.clear()
        output_queries = 0
        await sched._emit_dispatch_boards_for_specialist(
            "coder", extra_thread="web:card1"
        )
        assert output_queries == 0
        assert snapshot_calls == [["coder"], ["eval"]]

        # HTTP / initial load still backfills exact started_at once.
        board = await build_dispatch_board(ledger, "web:card1")
        assert output_queries == 1
        by_id = {it["task_id"]: it for it in board["dispatch_tasks"]}
        assert by_id[first_id]["started_at"]
    finally:
        await sched.close()
        await storage.close()


def test_board_upsert_skips_unchanged_render_while_bumping_epoch() -> None:
    out = _run_node(
        f"import {{ DispatchCard }} from '{_STATIC}dispatch_card.js';\n"
        f"import {{ DispatchBoard }} from '{_STATIC}dispatch_board.js';\n"
        "const card = new DispatchCard(fakeDoc, {});\n"
        "card.update({\n"
        "  taskId: 'd1', sender: 'main', specialist: 'coder', status: 'running',\n"
        "  mode: 'async', goal: 'fix tests', startedAt: '2026-12-11T00:00:00Z',\n"
        "});\n"
        "card.setActivity('Step 1 · bash pytest');\n"
        "const board = new DispatchBoard(fakeDoc, {});\n"
        "board.upsertFromCard(card);\n"
        "let renders = 0;\n"
        "const origRender = board.render.bind(board);\n"
        "board.render = () => { renders += 1; return origRender(); };\n"
        "const epochBefore = board.epoch;\n"
        "for (let i = 0; i < 20; i++) {\n"
        "  board.upsertFromCard(card);\n"
        "  board.setActivity('d1', 'Step 1 · bash pytest');\n"
        "}\n"
        "const unchangedRenders = renders;\n"
        "const epochDelta = board.epoch - epochBefore;\n"
        "card.setActivity('Step 2 · read file');\n"
        "board.upsertFromCard(card);\n"
        "const changedRenders = renders - unchangedRenders;\n"
        "board.dispose();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  unchangedRenders, epochDelta, changedRenders,\n"
        "}));"
    )
    assert out["unchangedRenders"] == 0
    assert out["epochDelta"] >= 20
    assert out["changedRenders"] == 1


def test_board_popover_capsule_sections_and_close_triggers() -> None:
    """Board capsule docks outside #feed, opens a non-modal popover with active
    rows pinned on top and settled rows collapsed behind a summary toggle."""
    out = _run_node(
        f"import {{ DispatchBoard }} from '{_STATIC}dispatch_board.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const docListeners = {};\n"
        "fakeDoc.addEventListener = (t, fn) => { (docListeners[t] ||= []).push(fn); };\n"
        "fakeDoc.removeEventListener = (t, fn) => {\n"
        "  docListeners[t] = (docListeners[t] || []).filter((f) => f !== fn);\n"
        "};\n"
        "const strip = new FakeEl('div');\n"
        "strip.className = 'agent-strip';\n"
        "const agentBar = new FakeEl('div');\n"
        "agentBar.id = 'agentBar';\n"
        "agentBar.className = 'agent-bar hidden';\n"
        "const dock = fakeDoc.getElementById('dispatchBoardDock');\n"
        "dock.className = 'dispatch-board-dock hidden';\n"
        "strip.append(agentBar, dock);\n"
        "const events = [];\n"
        "const feedEl = new FakeEl('main');\n"
        "feedEl.id = 'feed';\n"
        "const feed = makeFeedView(FeedView, {}, feedEl);\n"
        "feed.locateTurn = (id) => events.push('locate:' + id);\n"
        "const keydownBeforeBoard = (docListeners.keydown || []).length;\n"
        "feed.reset();\n"
        "const board = feed.board;\n"
        "const mountedInDock = board.root.parentNode === dock;\n"
        "const boardInsideFeed = feedEl.querySelectorAll('.dispatch-board').length > 0;\n"
        "const feedChildren = feedEl.children.map((c) => c.className);\n"
        "const hiddenWhenEmpty = board.root.classList.contains('hidden') && dock.classList.contains('hidden');\n"
        "const expandedOnInit = board.head.getAttribute('aria-expanded');\n"
        "const panelHiddenOnInit = board.popoverEl.classList.contains('hidden');\n"
        "board.applyTasks([\n"
        "  { task_id: 't_done1', specialist: 'coder', status: 'done', title: 'done 1', created_at: '2026-01-01T00:00:01Z' },\n"
        "  { task_id: 't_q1', specialist: 'eval', status: 'queued', title: 'queued 1', created_at: '2026-01-01T00:00:02Z' },\n"
        "  { task_id: 't_fail', specialist: 'coder', status: 'failed', title: 'failed 1', created_at: '2026-01-01T00:00:03Z' },\n"
        "  { task_id: 't_run', specialist: 'coder', status: 'running', title: 'run 1', created_at: '2026-01-01T00:00:04Z' },\n"
        "  { task_id: 't_done2', specialist: 'eval', status: 'done', title: 'done 2', created_at: '2026-01-01T00:00:05Z' },\n"
        "]);\n"
        "const visibleWithTasks = !board.root.classList.contains('hidden') && !dock.classList.contains('hidden');\n"
        "const statsText = board.headStats.textContent;\n"
        "const ariaControls = board.head.getAttribute('aria-controls');\n"
        "const panelId = board.popoverEl.id;\n"
        "const stillCollapsedBeforeClick = board.popoverEl.classList.contains('hidden');\n"
        "board.head.onclick();\n"
        "const expandedAfterClick = board.head.getAttribute('aria-expanded');\n"
        "const panelVisibleAfterClick = !board.popoverEl.classList.contains('hidden');\n"
        "const activeIds = board.activeListEl.children.map((r) => r.dataset.taskId);\n"
        "const settledHiddenByDefault = board.settledListEl.classList.contains('hidden');\n"
        "const settledAriaBefore = board.settledToggleEl.getAttribute('aria-expanded');\n"
        "const settledLabel = board.settledToggleEl.textContent;\n"
        "board.settledToggleEl.onclick();\n"
        "const settledVisibleAfterToggle = !board.settledListEl.classList.contains('hidden');\n"
        "const settledIds = board.settledListEl.children.map((r) => r.dataset.taskId);\n"
        "// Board does not register its own document keydown listener (single Escape entry in NikaApp).\n"
        "const boardDocKeydownListeners = (docListeners.keydown || []).length - keydownBeforeBoard;\n"
        "board.closePopover({ restoreFocus: true });\n"
        "const closedByEscape = board.popoverEl.classList.contains('hidden') && board.head.getAttribute('aria-expanded') === 'false';\n"
        "const focusReturned = fakeDoc.activeElement === board.head;\n"
        "// Outside pointerdown closes; inside pointerdown keeps it open.\n"
        "board.head.onclick();\n"
        "for (const fn of docListeners.pointerdown || []) fn({ target: board.activeListEl.children[0] });\n"
        "const insideClickKeptOpen = !board.popoverEl.classList.contains('hidden');\n"
        "const outside = new FakeEl('div');\n"
        "for (const fn of docListeners.pointerdown || []) fn({ target: outside });\n"
        "const closedByOutside = board.popoverEl.classList.contains('hidden');\n"
        "// Switching agent perspective closes the popover.\n"
        "board.head.onclick();\n"
        "board.setAgent('coder');\n"
        "const closedByAgentSwitch = board.popoverEl.classList.contains('hidden');\n"
        "// Clicking a row closes the popover first, then locates the card.\n"
        "board.head.onclick();\n"
        "const origClose = board.closePopover.bind(board);\n"
        "board.closePopover = (opts) => { events.push('close'); return origClose(opts); };\n"
        "board.activeListEl.children[0].onclick();\n"
        "const closedByRowClick = board.popoverEl.classList.contains('hidden');\n"
        "// Feed reset disposes the old board and mounts a fresh collapsed one.\n"
        "board.head.onclick();\n"
        "feed.reset();\n"
        "const closedByReset = feed.board !== board && feed.board.popoverEl.classList.contains('hidden');\n"
        "const oldBoardDetached = board.root.parentNode === null;\n"
        "feed.board.dispose();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  boardDocKeydownListeners,\n"
        "  mountedInDock, boardInsideFeed, feedChildren, hiddenWhenEmpty, expandedOnInit,\n"
        "  panelHiddenOnInit, visibleWithTasks, statsText, ariaControls, panelId,\n"
        "  stillCollapsedBeforeClick, expandedAfterClick, panelVisibleAfterClick,\n"
        "  activeIds, settledHiddenByDefault, settledAriaBefore, settledLabel,\n"
        "  settledVisibleAfterToggle, settledIds, closedByEscape, focusReturned,\n"
        "  insideClickKeptOpen, closedByOutside, closedByAgentSwitch, closedByRowClick,\n"
        "  events, closedByReset, oldBoardDetached,\n"
        "}));"
    )
    assert out["mountedInDock"] is True
    assert out["boardInsideFeed"] is False
    assert out["feedChildren"] == ["feed-inner"]
    assert out["hiddenWhenEmpty"] is True
    assert out["expandedOnInit"] == "false"
    assert out["panelHiddenOnInit"] is True
    assert out["visibleWithTasks"] is True
    assert (
        out["statsText"]
        == "✗ 1 失败 · ▶ 1 执行中 · ◷ 1 排队 · ✓ 2 完成"
    )
    assert out["ariaControls"] and out["ariaControls"] == out["panelId"]
    assert out["stillCollapsedBeforeClick"] is True
    assert out["expandedAfterClick"] == "true"
    assert out["panelVisibleAfterClick"] is True
    assert out["activeIds"] == ["t_run", "t_q1"]
    assert out["settledHiddenByDefault"] is True
    assert out["settledAriaBefore"] == "false"
    assert "已结束 · 3 条" in out["settledLabel"]
    assert "1 条失败" in out["settledLabel"]
    assert out["settledVisibleAfterToggle"] is True
    assert set(out["settledIds"]) == {"t_done1", "t_fail", "t_done2"}
    assert out["boardDocKeydownListeners"] == 0
    assert out["closedByEscape"] is True
    assert out["focusReturned"] is True
    assert out["insideClickKeptOpen"] is True
    assert out["closedByOutside"] is True
    assert out["closedByAgentSwitch"] is True
    assert out["closedByRowClick"] is True
    assert out["events"] == ["close", "locate:t_run"]
    assert out["closedByReset"] is True
    assert out["oldBoardDetached"] is True


def test_board_popover_focus_buttons_aria_and_reset() -> None:
    out = _run_node(
        f"import {{ DispatchBoard }} from '{_STATIC}dispatch_board.js';\n"
        "const stopped = [];\n"
        "const located = [];\n"
        "const dock = fakeDoc.getElementById('dispatchBoardDock');\n"
        "const board = new DispatchBoard(fakeDoc, {\n"
        "  dock,\n"
        "  onStopTask: (id) => stopped.push(id),\n"
        "  onLocate: (id) => located.push(id),\n"
        "});\n"
        "dock.appendChild(board.root);\n"
        "board.applyTasks([\n"
        "  { task_id: 't_run', specialist: 'coder', status: 'running', title: 'run' },\n"
        "  { task_id: 't_q', specialist: 'eval', status: 'queued', title: 'q' },\n"
        "  { task_id: 't_done', specialist: 'coder', status: 'done', title: 'done' },\n"
        "]);\n"
        "const ariaLabel = board.head.getAttribute('aria-label');\n"
        "const iconHidden = board.headIcon.getAttribute('aria-hidden');\n"
        "const shortWithActive = board.headStats.dataset.short || '';\n"
        "board.togglePopover();\n"
        "const runRow = board.rows.get('t_run');\n"
        "const stopBtn = runRow.stopBtn;\n"
        "stopBtn.focus();\n"
        "let prevented = false;\n"
        "runRow.root.onkeydown({\n"
        "  key: 'Enter', target: stopBtn, preventDefault() { prevented = true; },\n"
        "});\n"
        "stopBtn.onclick({ stopPropagation() {} });\n"
        "runRow.root.onclick({ target: stopBtn });\n"
        "const keyPreventedOnButton = prevented;\n"
        "const openAfterStop = board.open;\n"
        "// Row Enter when the row itself is focused locates and closes.\n"
        "runRow.root.focus();\n"
        "runRow.root.onkeydown({\n"
        "  key: 'Enter', target: runRow.root, preventDefault() {},\n"
        "});\n"
        "const focusAfterRowLocate = fakeDoc.activeElement === board.head;\n"
        "// Dynamic reorder into collapsed settled list moves focus to the toggle.\n"
        "board.togglePopover();\n"
        "board.rows.get('t_run').root.focus();\n"
        "board.upsert({\n"
        "  task_id: 't_run', specialist: 'coder', status: 'done',\n"
        "  updated_at: '2026-01-01T00:10:00Z',\n"
        "});\n"
        "const focusAfterSettle = fakeDoc.activeElement === board.settledToggleEl;\n"
        "// Switching perspective while focus is inside the panel returns focus to capsule.\n"
        "board.togglePopover();\n"
        "if (!board.open) board.togglePopover();\n"
        "board.rows.get('t_q').root.focus();\n"
        "board.setAgent('coder');\n"
        "const focusAfterSwitch = fakeDoc.activeElement === board.head;\n"
        "// Only-done summary shows compact done count.\n"
        "board.applyTasks([\n"
        "  { task_id: 't_done', specialist: 'coder', status: 'done', title: 'done' },\n"
        "]);\n"
        "const shortOnlyDone = board.headStats.dataset.short || '';\n"
        "// reset() synchronously hides popover, capsule, and dock.\n"
        "board.setAgent('main');\n"
        "board.togglePopover();\n"
        "board.reset();\n"
        "const syncAfterReset = {\n"
        "  popHidden: board.popoverEl.classList.contains('hidden'),\n"
        "  expanded: board.head.getAttribute('aria-expanded'),\n"
        "  rootHidden: board.root.classList.contains('hidden'),\n"
        "  dockHidden: dock.classList.contains('hidden'),\n"
        "};\n"
        "board.dispose();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  ariaLabel, iconHidden, shortWithActive, shortOnlyDone,\n"
        "  keyPreventedOnButton, stopped, located, openAfterStop,\n"
        "  focusAfterRowLocate, focusAfterSettle, focusAfterSwitch, syncAfterReset,\n"
        "}));"
    )
    assert "任务列表" in out["ariaLabel"]
    assert "▶ 1 执行中" in out["ariaLabel"]
    assert out["iconHidden"] == "true"
    assert "▶1" in out["shortWithActive"]
    assert "◷1" in out["shortWithActive"]
    assert "✓" not in out["shortWithActive"]
    assert "✓" in out["shortOnlyDone"]
    assert out["keyPreventedOnButton"] is False
    assert out["stopped"] == ["t_run"]
    assert out["located"] == ["t_run"]
    assert out["openAfterStop"] is True
    assert out["focusAfterRowLocate"] is True
    assert out["focusAfterSettle"] is True
    assert out["focusAfterSwitch"] is True
    assert out["syncAfterReset"] == {
        "popHidden": True,
        "expanded": "false",
        "rootHidden": True,
        "dockHidden": True,
    }


def test_feed_locate_turn_pages_history_or_shows_hint() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const loaded = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  loadEarlier: async (beforeId) => {\n"
        "    loaded.push(beforeId);\n"
        "    const v = feed.ensureTurn('task_old', 'coder', 's_old');\n"
        "    v.updateDispatch({\n"
        "      taskId: 'task_old', sender: 'main', specialist: 'coder', status: 'done',\n"
        "    }, feed.dispatchHooks());\n"
        "    v.root.scrollIntoView = () => { loaded.push('scrolled'); };\n"
        "    feed.loadMoreBtn = null;\n"
        "  },\n"
        "});\n"
        "const recent = feed.ensureTurn('task_recent', 'main', 's_recent');\n"
        "recent.firstSeq = 99;\n"
        "feed.loadMoreBtn = new FakeEl('button');\n"
        "await feed.locateTurn('task_old');\n"
        "const oldCard = feed.turns.get('task_old').dispatchCard.root;\n"
        "const highlighted = oldCard.classList.contains('is-located');\n"
        "// Missing turn with no more history shows a lightweight hint + SR status.\n"
        "await feed.locateTurn('task_never');\n"
        "const hintText = feed._locateHint ? feed._locateHint.textContent : '';\n"
        "const srText = fakeDoc.getElementById('srStatus').textContent;\n"
        "feed.board.dispose();\n"
        "process.stdout.write(JSON.stringify({ loaded, highlighted, hintText, srText }));"
    )
    assert out["loaded"][0] == "task_recent"
    assert "scrolled" in out["loaded"]
    assert out["highlighted"] is True
    assert "更早的历史记录" in out["hintText"]
    assert "更早的历史记录" in out["srText"]
