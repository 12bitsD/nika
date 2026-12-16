"""Wave 4 (#132): terminal open-tool clamping, stop-reason labels, timeline BFS, batching."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
from nextloop import Event, EventType, SurfaceOp, project_traces

from nika.contracts import (
    IngressEnvelope,
    OutputEvent,
    ReplyKind,
    ReplyTarget,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.im.feishu import FeishuAdapter
from nika.runtime.timeline import (
    build_task_timeline_with_parts,
    build_thread_timeline,
    parse_ts_ms,
)
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import (
    STOP_REASON_PARENT_CANCEL,
    STOP_REASON_REJECT,
    STOP_REASON_USER,
    TaskRecord,
)
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node

T0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC)


def _iso(sec: float) -> str:
    return (T0 + timedelta(seconds=sec)).isoformat()


def _ev(
    seq: int,
    etype: Any,
    sec: float,
    *,
    turn: int = 1,
    step: int = 1,
    payload: dict[str, Any] | None = None,
) -> Event:
    return Event(
        session_id="s1",
        seq=seq,
        turn=turn,
        step=step,
        attempt=1,
        writer_epoch=1,
        event_id=f"es1_{seq}",
        event_type=etype,
        surface_op=SurfaceOp.APPEND,
        payload=payload or {},
        occurred_at=_iso(sec),
        schema_version="1",
    )


def _task(
    status: TaskStatus,
    sec_end: float,
    stop_reason: str = "",
    *,
    task_id: str = "p1",
) -> TaskRecord:
    return TaskRecord(
        task_id=task_id,
        thread_key="web:p",
        session_id="s1",
        kind=TaskKind.INGRESS,
        specialist=SpecialistId.MAIN,
        status=status,
        prompt="go",
        created_at=_iso(0),
        updated_at=_iso(sec_end),
        stop_reason=stop_reason,
        parent_task_id=None,
        origin_event_id=f"ev_{task_id}",
        origin_call_id=None,
        depth=0,
        report_status=None,
        reply_target=None,
        summary="",
        final_message_id=None,
    )


def _oe(
    seq: int, kind: str, sec: float, payload: dict[str, Any]
) -> OutputEvent:
    return OutputEvent(
        seq=seq,
        thread_key="web:p",
        task_id="p1",
        kind=kind,  # type: ignore[arg-type]
        session_id="s1",
        specialist="main",
        payload=payload,
        created_at=_iso(sec),
    )


def test_terminal_unclosed_tool_clamps_to_last_event_not_call_time() -> None:
    evs = [
        _ev(1, EventType.TURN_START, 1.0),
        _ev(
            2,
            EventType.TOOL_CALL,
            3.0,
            payload={"call_id": "c1", "name": "bash", "arguments": "{}"},
        ),
        _ev(3, EventType.TURN_END, 9.0, payload={"status": "interrupted"}),
    ]
    oes = [_oe(10, "text_delta", 7.0, {"step": 1, "delta": "partial"})]
    task = _task(TaskStatus.INTERRUPTED, 60.0, STOP_REASON_PARENT_CANCEL)
    tl, _ = build_task_timeline_with_parts(
        task,
        traces=project_traces(evs),
        output_events=oes,
        raw_events=evs,
        now_ms=parse_ts_ms(_iso(60.0)),
    )
    tool_ms = float(tl["phases"].get("tool_exec", {}).get("wall_ms", 0.0))
    # Tool started at t=3s and the last event was at t=9s -> 6000ms, not 0ms
    # and never stretched to task.updated_at (60s).
    assert tool_ms == 6000.0, tl["phases"]


def test_stop_reasons_distinguish_parent_cancel_reject_and_user_stop() -> None:
    cases = {
        STOP_REASON_PARENT_CANCEL: "parent_cancelled",
        STOP_REASON_REJECT: "approval_rejected",
        STOP_REASON_USER: "user_stopped",
    }
    for reason, expected in cases.items():
        task = _task(TaskStatus.INTERRUPTED, 10.0, reason)
        tl, _ = build_task_timeline_with_parts(
            task, now_ms=parse_ts_ms(_iso(10.0))
        )
        assert tl["explanation"]["termination"] == expected, (reason, tl)
        notes = " ".join(tl["explanation"]["notes"]).lower()
        assert "stopped by user" not in notes or expected == "user_stopped", (
            notes
        )


def test_thread_timeline_fetch_failure_renders_error_instead_of_raising() -> (
    None
):
    out = _run_node(
        f"""
        import {{ TurnView }} from '{_STATIC}turn_view.js';
        (async () => {{
          const view = new TurnView(fakeDoc, 't1', 'main');
          view.onFetchThreadTimeline = async () => {{ throw new Error('boom'); }};
          const panel = fakeDoc.createElement('div');
          const host = fakeDoc.createElement('div');
          panel.appendChild(host);
          view.timelinePanel = panel;
          let caught = '';
          try {{
            await view._openThreadTimeline(host);
          }} catch (err) {{
            caught = String(err);
          }}
          process.stdout.write(JSON.stringify({{
            caught, panelText: panel.textContent,
          }}));
        }})();
        """
    )
    assert out["caught"] == "", out
    assert "时间线暂不可用" in out["panelText"], out


def _gen_traces() -> list[tuple[list[str], list[Event], list[OutputEvent]]]:
    out: list[tuple[list[str], list[Event], list[OutputEvent]]] = []
    for t_start in (False, True):
        for m_start in (False, True):
            for tool in ("none", "call_only", "call_and_result"):
                for tail in ("none", "delta", "turn_end"):
                    trace: list[str] = []
                    evs: list[Event] = []
                    oes: list[OutputEvent] = []
                    seq = 1
                    t = 1.0
                    if t_start:
                        trace.append("turn_start")
                        evs.append(_ev(seq, EventType.TURN_START, t))
                        seq += 1
                        t += 1
                    if m_start:
                        trace.append("model_start")
                        evs.append(
                            _ev(
                                seq,
                                EventType.ASSISTANT_ATTEMPT,
                                t,
                                payload={
                                    "status": "started",
                                    "started_at": _iso(t),
                                },
                            )
                        )
                        seq += 1
                        t += 1
                    if tool != "none":
                        trace.append("tool_call")
                        evs.append(
                            _ev(
                                seq,
                                EventType.TOOL_CALL,
                                t,
                                payload={
                                    "call_id": "c1",
                                    "name": "bash",
                                    "arguments": "{}",
                                },
                            )
                        )
                        seq += 1
                        t += 1
                        if tool == "call_and_result":
                            trace.append("tool_result")
                            evs.append(
                                _ev(
                                    seq,
                                    EventType.TOOL_RESULT,
                                    t + 3,
                                    payload={
                                        "call_id": "c1",
                                        "outcome": {
                                            "kind": "completed",
                                            "content": "ok",
                                            "is_error": False,
                                        },
                                    },
                                )
                            )
                            seq += 1
                            t += 4
                    if tail == "delta":
                        trace.append("delta")
                        oes.append(
                            _oe(10, "text_delta", t, {"step": 1, "delta": "hi"})
                        )
                        t += 1
                    elif tail == "turn_end":
                        trace.append("turn_end")
                        if m_start:
                            evs.append(
                                _ev(
                                    seq,
                                    EventType.ASSISTANT_ATTEMPT,
                                    t,
                                    payload={
                                        "status": "success",
                                        "started_at": _iso(2.0),
                                        "ended_at": _iso(t),
                                        "duration_ms": (t - 2) * 1000,
                                    },
                                )
                            )
                            seq += 1
                        evs.append(
                            _ev(
                                seq,
                                EventType.TURN_END,
                                t + 1,
                                payload={"status": "succeeded"},
                            )
                        )
                        seq += 1
                        t += 2
                    out.append((trace, evs, oes))
    return out


def _has_unclosed_tool_with_later_event(trace: list[str]) -> bool:
    return (
        "tool_call" in trace
        and "tool_result" not in trace
        and trace[-1] != "tool_call"
    )


def test_timeline_exhaustive_bfs_invariants() -> None:
    states = 0
    violations: dict[str, str] = {}
    for trace, evs, oes in _gen_traces():
        for status, end_sec, stop in (
            (TaskStatus.DONE, 20.0, ""),
            (TaskStatus.INTERRUPTED, 30.0, STOP_REASON_PARENT_CANCEL),
            (TaskStatus.FAILED, 28.0, STOP_REASON_REJECT),
            (TaskStatus.RUNNING, 25.0, ""),
        ):
            states += 1
            task = _task(status, end_sec, stop)
            proj = project_traces(evs)
            tl, _ = build_task_timeline_with_parts(
                task,
                traces=proj,
                output_events=oes,
                raw_events=evs,
                now_ms=parse_ts_ms(_iso(end_sec)),
            )
            phases = tl["phases"]
            wall = float(tl["span"]["wall_ms"])
            phase_sum = sum(
                float(v.get("wall_ms", 0.0)) for v in phases.values()
            )
            if wall > 0 and abs(phase_sum - wall) > 2.0:
                violations.setdefault(
                    "T1_PHASE_SUM_MISMATCH",
                    f"{trace} {status.value} sum={phase_sum} wall={wall}",
                )
            if _has_unclosed_tool_with_later_event(trace) and status in (
                TaskStatus.INTERRUPTED,
                TaskStatus.FAILED,
            ):
                tool_ms = float(phases.get("tool_exec", {}).get("wall_ms", 0.0))
                if tool_ms <= 0:
                    violations.setdefault(
                        "T2_TERMINAL_UNCLOSED_TOOL_ZERO_DURATION",
                        f"{' -> '.join(trace)} {status.value}: tool_exec={tool_ms}",
                    )
            term = tl["explanation"]["termination"]
            if stop == STOP_REASON_PARENT_CANCEL and term != "parent_cancelled":
                violations.setdefault(
                    "T3_PARENT_CANCEL_MISLABELED", f"got {term}"
                )
            if stop == STOP_REASON_REJECT and term != "approval_rejected":
                violations.setdefault("T3_REJECT_MISLABELED", f"got {term}")

    t1 = _task(TaskStatus.DONE, 20.0)
    t2 = replace(
        t1,
        task_id="p2",
        created_at=_iso(25),
        updated_at=_iso(40),
        stop_reason=STOP_REASON_PARENT_CANCEL,
        status=TaskStatus.INTERRUPTED,
    )
    tl1, pt1 = build_task_timeline_with_parts(t1, now_ms=parse_ts_ms(_iso(40)))
    tl2, pt2 = build_task_timeline_with_parts(t2, now_ms=parse_ts_ms(_iso(40)))
    th = build_thread_timeline([tl1, tl2], task_parts=[pt1, pt2])
    s = sum(float(v.get("wall_ms", 0.0)) for v in th["phases"].values())
    if abs(s - float(th["span"]["wall_ms"])) > 2.0:
        violations.setdefault(
            "T4_THREAD_PHASE_SUM_MISMATCH",
            f"sum={s} wall={th['span']['wall_ms']}",
        )

    assert violations == {}, violations
    assert states >= 100, states


async def test_thread_timeline_batches_reads_and_skips_queued_full_scan(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "batch.db")
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=cast(
                Any,
                FeishuAdapter(scheduler=cast(Any, None), allowlist=frozenset()),
            ),
            auth=auth,
            ledger=ledger,
        )
    )
    statements: list[str] = []
    orig_snap = ledger.read_snapshot_locked
    snap_calls = 0

    async def _spy_snap(fn: Any) -> Any:
        nonlocal snap_calls
        snap_calls += 1

        def _wrapped(conn: sqlite3.Connection, seq: int) -> Any:
            conn.set_trace_callback(statements.append)
            try:
                return fn(conn, seq)
            finally:
                conn.set_trace_callback(None)

        return await orig_snap(_wrapped)

    ledger.read_snapshot_locked = _spy_snap  # type: ignore[method-assign]
    try:
        tk = "web:batch"
        for i in range(4):
            dec = await ledger.accept_ingress(
                IngressEnvelope(
                    event_id=f"ev:{i}",
                    source="web",
                    thread_key=tk,
                    prompt=f"p{i}",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert dec.task is not None
            await ledger.append_output_event(
                thread_key=tk,
                task_id=dec.task.task_id,
                session_id=dec.task.session_id,
                specialist="main",
                kind="task_started",
                payload={"prompt": f"p{i}"},
            )
            if i < 3:
                await ledger.set_task_status(dec.task.task_id, TaskStatus.DONE)
        statements.clear()
        snap_calls = 0
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            r = await client.get(f"/api/threads/{tk}/timeline")
            assert r.status_code == 200
            assert len(r.json()["tasks"]) == 4
        assert snap_calls == 1, f"expected 1 snapshot, got {snap_calls}"
        oe_queries = [s for s in statements if "FROM output_events" in s]
        child_queries = [s for s in statements if "parent_task_id" in s]
        full_scans = [
            s
            for s in statements
            if "FROM session_events" in s and "occurred_at >=" not in s
        ]
        assert len(oe_queries) <= 2, oe_queries
        assert len(child_queries) <= 1, child_queries
        assert full_scans == [], full_scans
    finally:
        await ledger.close()
