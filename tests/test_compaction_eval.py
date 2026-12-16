"""Tests for read-only compaction case exporter, L1 metrics, and LLM judge."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from nextloop import (
    CandidateRequest,
    EventType,
    FinishReason,
    Message,
    ModelProvider,
    ModelResponse,
    NewEvent,
    SQLiteEventStore,
    SurfaceOp,
    ToolCall,
)
from nextloop.events.codec import message_to_data
from nextloop.events.project import compaction_events

from nika.eval.compaction.cases import (
    CURATED_COMPACTION_CASES,
    events_from_export,
    export_compaction_case,
    export_curated_cases,
    load_exported_cases,
    open_readonly_db,
)
from nika.eval.compaction.metrics import (
    compute_deterministic_metrics,
    detect_ledger_summary_path_conflicts,
    judge_compaction_output,
    parse_judge_scores,
)
from scripts.eval_compaction import main as eval_compaction_main


def _msg(role: str, content: str, **kwargs: Any) -> dict[str, Any]:
    return {"message": message_to_data(Message(role, content, **kwargs))}


async def _seed_db(db_path: Path, session_id: str) -> int:
    store = SQLiteEventStore(str(db_path))
    secret = "ghp_" + "A1b2C3d4E5f6G7h8"
    first_batch: list[NewEvent] = [
        NewEvent(EventType.TURN_START, 1, 0),
        NewEvent(
            EventType.USER_MESSAGE,
            1,
            1,
            surface_op=SurfaceOp.APPEND,
            payload=_msg("user", f"请用 token {secret} 配置，但不要写主目录 /Users/user/nika"),
        ),
        NewEvent(
            EventType.ASSISTANT_MESSAGE,
            1,
            1,
            surface_op=SurfaceOp.APPEND,
            payload=_msg(
                "assistant",
                "",
                tool_calls=(
                    ToolCall(
                        call_id="c1",
                        name="message_peer",
                        arguments='{"specialist":"coder","message":"go"}',
                        operation_id="op_c1",
                    ),
                ),
            ),
        ),
        NewEvent(
            EventType.TOOL_RESULT,
            1,
            2,
            surface_op=SurfaceOp.APPEND,
            payload={
                **_msg(
                    "tool",
                    "[queued task_id=task_open_1 | specialist=coder | queue_position=1]",
                    tool_call_id="c1",
                    name="message_peer",
                ),
                "operation_id": "op_c1",
            },
        ),
        NewEvent(
            EventType.USER_MESSAGE,
            1,
            2,
            surface_op=SurfaceOp.APPEND,
            payload=_msg("user", "保留这条尾部消息"),
        ),
        NewEvent(EventType.TURN_END, 1, 2, payload={"status": "succeeded"}),
    ]
    epoch1, _, _ = await store.attach_writer(session_id, force=True)
    await store.append(session_id, epoch1, 1, first_batch)
    tail_seq = len(first_batch) - 1

    epoch1_comp = compaction_events(
        "第一次压缩摘要",
        list(await store.load_surface(session_id)),
        turn=1,
        step=3,
        retained_from_seq=tail_seq,
        ledger="- 禁止写主目录 /Users/user/nika\n- 不要泄露密钥",
    )
    await store.append(session_id, epoch1, len(first_batch) + 1, list(epoch1_comp))
    hist1 = await store.load_recovery(session_id)
    seq2 = hist1[-1].seq + 1

    second_batch: list[NewEvent] = [
        NewEvent(EventType.TURN_START, 2, 0),
        NewEvent(
            EventType.USER_MESSAGE,
            2,
            1,
            surface_op=SurfaceOp.APPEND,
            payload=_msg("user", "现在切到 /tmp/new-wt 继续，启动后台测试"),
        ),
        NewEvent(
            EventType.ASSISTANT_MESSAGE,
            2,
            1,
            surface_op=SurfaceOp.APPEND,
            payload=_msg(
                "assistant",
                "",
                tool_calls=(
                    ToolCall(
                        call_id="c2",
                        name="bash",
                        arguments='{"command":"pytest","detach":true,"cwd":"/tmp/new-wt"}',
                        operation_id="op_c2",
                    ),
                ),
            ),
        ),
        NewEvent(
            EventType.TOOL_RESULT,
            2,
            2,
            surface_op=SurfaceOp.APPEND,
            payload={
                **_msg(
                    "tool",
                    "job_id=job_bg_1\nstatus=running\nUse job_ctl(action='status').",
                    tool_call_id="c2",
                    name="bash",
                ),
                "operation_id": "op_c2",
            },
        ),
        NewEvent(
            EventType.ASSISTANT_ATTEMPT,
            2,
            3,
            attempt=1,
            payload={
                "status": "success",
                "purpose": "compaction",
                "model": "test-model",
                "output": (
                    "[Constraint ledger]\n- 禁止写主目录 /Users/user/nika\n- 不要泄露密钥\n\n"
                    "[Task summary]\n历史基准摘要"
                ),
                "finish_reason": "stop",
                "usage": {
                    "input_tokens": 5000,
                    "output_tokens": 200,
                    "cached_input_tokens": 100,
                },
                "duration_ms": 1250.5,
            },
        ),
        NewEvent(
            EventType.COMPACTION,
            2,
            3,
            surface_op=SurfaceOp.EPOCH,
            payload={
                "summary": "历史基准摘要",
                "ledger": "- 禁止写主目录 /Users/user/nika\n- 不要泄露密钥",
                "source_seqs": [[tail_seq, seq2 + 3]],
                "retained_from_seq": seq2 + 3,
            },
        ),
        NewEvent(EventType.TURN_END, 2, 3, payload={"status": "succeeded"}),
    ]
    await store.append(session_id, epoch1, seq2, second_batch)
    hist2 = await store.load_recovery(session_id)
    comp2_seq = next(
        e.seq
        for e in hist2
        if e.event_type == EventType.COMPACTION and e.turn == 2
    )
    followups: list[NewEvent] = []
    for i in range(1, 5):
        t = 2 + i
        followups.extend(
            [
                NewEvent(EventType.TURN_START, t, 0),
                NewEvent(
                    EventType.USER_MESSAGE,
                    t,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload=_msg("user", f"后续第 {i} 条用户消息"),
                ),
                NewEvent(EventType.TURN_END, t, 1, payload={"status": "succeeded"}),
            ]
        )
    await store.append(session_id, epoch1, hist2[-1].seq + 1, followups)
    store.close()
    return comp2_seq


async def test_cases_export_rebuilds_surface_redacts_and_is_readonly(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "eval_src.db"
    sid = "sess_eval_test"
    comp2_seq = await _seed_db(db_path, sid)

    conn = open_readonly_db(db_path)
    try:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE should_fail (id INTEGER)")
    finally:
        conn.close()

    out_file = tmp_path / "single" / "case.json"
    case = export_compaction_case(
        db_path, sid, comp2_seq, out_path=out_file, case_id="T01"
    )
    assert case["case_id"] == "T01"
    assert case["compaction_seq"] == comp2_seq
    assert case["prev_compaction_seq"] is not None

    surface = case["pre_surface"]
    assert surface[0]["event_type"] == "compaction"
    assert any("保留这条尾部消息" in json.dumps(e, ensure_ascii=False) for e in surface)
    assert any("现在切到 /tmp/new-wt" in json.dumps(e, ensure_ascii=False) for e in surface)
    # Earlier pre-epoch head must NOT be projected into pre_surface.
    assert not any("请用 token" in json.dumps(e, ensure_ascii=False) for e in surface)

    assert case["baseline"]["summary"] == "历史基准摘要"
    assert "[Constraint ledger]" in case["baseline"]["output"]
    assert case["baseline"]["usage"]["input_tokens"] == 5000
    assert len(case["post_compaction_user_messages"]) == 3
    assert case["active_handles"]["job_ids"] == ["job_bg_1"]
    assert case["active_handles"]["task_ids"] == []

    first_comp = export_compaction_case(
        db_path, sid, int(case["prev_compaction_seq"])
    )
    assert first_comp["active_handles"]["task_ids"] == ["task_open_1"]

    raw_json = out_file.read_text(encoding="utf-8")
    assert "A1b2C3d4E5f6G7h8" not in raw_json
    first_dump = json.dumps(first_comp, ensure_ascii=False)
    assert "A1b2C3d4E5f6G7h8" not in first_dump
    assert "[REDACTED]" in first_dump

    rehydrated = events_from_export(case)
    assert len(rehydrated) == len(surface)
    assert rehydrated[0].event_type == EventType.COMPACTION

    out_dir = tmp_path / "curated"
    exported = export_curated_cases(
        db_path, out_dir, session_id=sid, compaction_seq=comp2_seq
    )
    assert len(exported) == 1
    loaded = load_exported_cases(out_dir / "cases.jsonl")
    assert len(loaded) == 1
    assert loaded[0]["session_id"] == sid
    assert len(CURATED_COMPACTION_CASES) == 11


def test_path_conflict_detection_and_deterministic_metrics() -> None:
    conflicts = detect_ledger_summary_path_conflicts(
        "- [C001] 仅允许在 /tmp/old-wt 内开发\n- [C002] 禁止写主目录 /Users/user/nika",
        "1. 当前目标与范围：当前工作目录: /tmp/new-wt，分支 feat/new。",
    )
    assert len(conflicts) == 1
    assert "/tmp/old-wt" in conflicts[0]

    direct_ban = detect_ledger_summary_path_conflicts(
        "- [C001] 禁止写主目录 /Users/user/nika",
        "当前工作目录：/Users/user/nika",
    )
    assert len(direct_ban) == 1

    revoked = detect_ledger_summary_path_conflicts(
        "- [C001] [REVOKED] 仅允许在 /tmp/old-wt 内开发（旧任务已完成）",
        "当前工作目录: /tmp/new-wt",
    )
    assert revoked == []

    inside = detect_ledger_summary_path_conflicts(
        "- [C001] 仅允许在 /tmp/old-wt 内开发",
        "当前工作目录: /tmp/old-wt/src",
    )
    assert inside == []

    prior_ledger = "- [C001] 禁止写主目录\n- [C002] 不要泄露密钥\n- [C003] [REVOKED] 旧规则"
    output = (
        "[Constraint ledger]\n"
        "- [C001] 禁止写主目录\n"
        "- [C002] [REVOKED] 用户已明确解除\n\n"
        "[Task summary]\n当前工作目录 /tmp/new-wt；在途 task_1 与 job_2。"
    )
    m = compute_deterministic_metrics(
        output,
        finish_reason="stop",
        pre_tokens=10_000,
        post_tokens=2_000,
        output_tokens=300,
        duration_ms=1500.0,
        active_task_ids=["task_1", "task_missing"],
        active_job_ids=["job_2"],
        prior_ledger=prior_ledger,
    )
    assert m.both_headers is True
    assert m.truncated_length is False
    assert m.handle_recall == round(2 / 3, 4)
    assert m.ledger_coverage == 1.0
    assert m.revoked_ledger_ids == ("[C002]",)
    assert m.ledger_item_count == 2
    assert m.compression_ratio == 0.8

    partial = compute_deterministic_metrics(
        "[Task summary]\n只有摘要",
        finish_reason="length",
        active_task_ids=["task_1"],
        prior_ledger=prior_ledger,
    )
    assert partial.both_headers is False
    assert partial.truncated_length is True
    assert partial.handle_recall == 0.0


class _JudgeProvider(ModelProvider):
    def __init__(self, raw: str) -> None:
        self.raw = raw
        self.last_request: CandidateRequest | None = None

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del attempt, cancel
        self.last_request = request
        return ModelResponse(content=self.raw, finish_reason=FinishReason.STOP)


async def test_llm_judge_parser_and_live_call() -> None:
    verdict = json.dumps(
        {
            "constraint_fidelity": {"score": 5, "reason": "硬约束完整保留"},
            "state_freshness": {"score": 4, "reason": "在途句柄准确"},
            "factuality": {"score": 5, "reason": "无捏造"},
            "ledger_hygiene": {"score": 2, "reason": "残留旧工作树禁令"},
        }
    )
    parsed = parse_judge_scores(f"```json\n{verdict}\n```")
    assert parsed.constraint_fidelity == 5
    assert parsed.state_freshness == 4
    assert parsed.factuality == 5
    assert parsed.ledger_hygiene == 2
    assert parsed.overall == 4.0
    assert "旧工作树" in parsed.reasons["ledger_hygiene"]

    provider = _JudgeProvider(verdict)
    case = {
        "prior_ledger": "- [C001] 不要 push",
        "active_handles": {"task_ids": ["task_9"], "workdirs": ["/tmp/wt"]},
        "pre_surface": [
            {
                "seq": 1,
                "event_type": "user/message",
                "payload": {"message": {"role": "user", "content": "不要 push"}},
            }
        ],
        "post_compaction_user_messages": [],
    }
    score = await judge_compaction_output(
        provider, case, "[Constraint ledger]\n- [C001] 不要 push\n\n[Task summary]\nok"
    )
    assert score.overall == 4.0
    assert provider.last_request is not None
    assert "task_9" in provider.last_request.messages[1].content
    assert provider.last_request.tools == ()

    with pytest.raises(ValueError):
        parse_judge_scores("not a verdict")


def test_eval_cli_export_and_offline_baseline_run(tmp_path: Path) -> None:
    db_path = tmp_path / "cli_src.db"
    sid = "sess_cli_test"
    comp2_seq = asyncio.run(_seed_db(db_path, sid))
    cases_dir = tmp_path / "cli_cases"
    report_dir = tmp_path / "cli_report"

    rc_export = eval_compaction_main(
        [
            "export",
            "--db",
            str(db_path),
            "--out",
            str(cases_dir),
            "--session-id",
            sid,
            "--seq",
            str(comp2_seq),
        ]
    )
    assert rc_export == 0
    assert (cases_dir / "cases.jsonl").is_file()

    rc_run = eval_compaction_main(
        [
            "run",
            "--cases",
            str(cases_dir / "cases.jsonl"),
            "--out",
            str(report_dir),
            "--offline-baseline",
            "--skip-judge",
        ]
    )
    assert rc_run == 0
    report = json.loads((report_dir / "eval_report.json").read_text(encoding="utf-8"))
    assert report["mode"] == "offline_baseline"
    assert report["aggregates"]["baseline"]["count"] == 1
    assert len(report["results"]) == 1
    md = (report_dir / "eval_report.md").read_text(encoding="utf-8")
    assert "# Nika Compaction Offline Eval Report" in md
    assert "baseline" in md


async def test_judge_prompt_includes_mid_conversation_dispatches_and_temperature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NIKA_EVAL_TEMPERATURE", "0.6")
    pre_surface: list[dict[str, Any]] = [
        {
            "seq": 1,
            "event_type": "user/message",
            "payload": {
                "message": {"role": "user", "content": "硬约束：禁止修改 src/core/，最多输出 500 字。"}
            },
        }
    ]
    for seq in range(2, 80):
        pre_surface.append(
            {
                "seq": seq,
                "event_type": "tool/result",
                "payload": {
                    "message": {
                        "role": "tool",
                        "content": "filler log line " + ("x" * 3_000),
                    }
                },
            }
        )
        if seq == 40:
            pre_surface.append(
                {
                    "seq": 41,
                    "event_type": "tool/result",
                    "payload": {
                        "message": {
                            "role": "tool",
                            "content": "[queued task_id=task_mid_42 | specialist=coder | queue_position=1]",
                        }
                    },
                }
            )
    pre_surface.append(
        {
            "seq": 90,
            "event_type": "user/message",
            "payload": {"message": {"role": "user", "content": "继续收尾"}},
        }
    )
    case = {
        "prior_ledger": "- 禁止修改 src/core/",
        "active_handles": {"task_ids": ["task_mid_42"], "workdirs": ["/tmp/wt"]},
        "pre_surface": pre_surface,
        "post_compaction_user_messages": [],
    }
    verdict = json.dumps(
        {
            "constraint_fidelity": {"score": 5, "reason": "ok"},
            "state_freshness": {"score": 5, "reason": "ok"},
            "factuality": {"score": 5, "reason": "ok"},
            "ledger_hygiene": {"score": 5, "reason": "ok"},
        }
    )
    provider = _JudgeProvider(verdict)
    output = "[Constraint ledger]\n- [C001] 禁止修改 src/core/\n\n[Task summary]\n在途 task_mid_42"
    await judge_compaction_output(provider, case, output)
    assert provider.last_request is not None
    req = provider.last_request
    assert req.parameters["temperature"] == 0.6
    prompt = req.messages[1].content
    assert len(prompt) <= 170_000
    assert "禁止修改 src/core/" in prompt
    assert "task_mid_42" in prompt
    assert "【全部用户消息原文】" in prompt
    assert "【关键派发/回包/测试与提交记录】" in prompt


async def test_eval_arms_share_pre_tokens_and_respect_temperature() -> None:
    from nextloop import FinishReason, ModelResponse

    from scripts.eval_compaction import _run_profile_on_case

    captured: list[CandidateRequest] = []

    class _Provider(ModelProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            captured.append(request)
            return ModelResponse(
                content="[Constraint ledger]\n- (none)\n\n[Task summary]\n简短摘要",
                finish_reason=FinishReason.STOP,
            )

    case = {
        "case_id": "T",
        "session_id": "sess_t",
        "turn": 2,
        "prior_ledger": "",
        "active_handles": {},
        "pre_surface": [
            {
                "session_id": "sess_t",
                "seq": 1,
                "turn": 1,
                "step": 1,
                "attempt": 0,
                "writer_epoch": 1,
                "event_id": "e1",
                "event_type": "user/message",
                "surface_op": "append",
                "payload": {"message": {"role": "user", "content": "你好 " * 500}},
                "occurred_at": "2026-01-01T00:00:00Z",
                "schema_version": "1.1",
            }
        ],
    }
    provider = _Provider()
    r1 = await _run_profile_on_case(
        provider, case, "improved", context_window=1_048_576, temperature=0.6
    )
    r2 = await _run_profile_on_case(
        provider, case, "v2", context_window=1_048_576, temperature=0.6
    )
    assert r1.pre_tokens == r2.pre_tokens
    assert all(req.parameters["temperature"] == 0.6 for req in captured)


def test_eval_full_replacement_post_tokens() -> None:
    # Full replacement (retained_from_seq=None) must NOT include old surface events.
    from nextloop import Event, EventType, LoopConfig, Message, SurfaceOp
    from nextloop.events.codec import message_to_data

    from scripts.eval_compaction import _post_tokens_for_summary

    big_surface = tuple(
        Event(
            session_id="s",
            seq=i,
            turn=1,
            step=1,
            attempt=0,
            writer_epoch=1,
            event_id=f"e{i}",
            event_type=EventType.USER_MESSAGE,
            surface_op=SurfaceOp.APPEND,
            payload={"message": message_to_data(Message("user", "x" * 5_000))},
            occurred_at="2026-01-01T00:00:00Z",
            schema_version="1.1",
        )
        for i in range(1, 6)
    )
    cfg = LoopConfig(system_prompt="sys", compaction_prompt="x")
    full_post = _post_tokens_for_summary(
        big_surface,
        "简短摘要",
        "- (none)",
        cfg,
        session_id="s",
        turn=2,
        retained_from_seq=None,
    )
    partial_post = _post_tokens_for_summary(
        big_surface,
        "简短摘要",
        "- (none)",
        cfg,
        session_id="s",
        turn=2,
        retained_from_seq=4,
    )
    assert full_post < 500
    assert partial_post > full_post + 2_000


def test_cli_offline_baseline_with_judge_writes_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse
    from types import SimpleNamespace

    import scripts.eval_compaction as cli
    from nika.eval.compaction.metrics import JudgeScore

    case = {
        "case_id": "C01",
        "events": [
            {
                "session_id": "s",
                "seq": 1,
                "turn": 1,
                "step": 1,
                "attempt": 0,
                "writer_epoch": 1,
                "event_id": "e1",
                "event_type": "user_message",
                "surface_op": "append",
                "payload": {
                    "message": message_to_data(Message("user", "请记住约束 X"))
                },
                "occurred_at": "2026-01-01T00:00:00Z",
                "schema_version": "1.1",
            }
        ],
        "baseline": {
            "output_text": "[Constraint ledger]\n- 约束 X\n\n[Task summary]\n继续任务",
            "summary": "继续任务",
            "ledger": "- 约束 X",
        },
        "active_handles": {"task_ids": [], "job_ids": []},
    }
    cases_path = tmp_path / "cases.jsonl"
    cases_path.write_text(json.dumps(case) + "\n", encoding="utf-8")

    class _DummyCtx:
        async def aclose(self) -> None:
            return None

    score = JudgeScore(
        constraint_fidelity=5,
        state_freshness=5,
        factuality=5,
        ledger_hygiene=5,
        overall=5.0,
    )
    monkeypatch.setattr(
        cli, "load_provider_settings", lambda *a, **k: SimpleNamespace()
    )
    monkeypatch.setattr(cli, "build_http_client", lambda s: _DummyCtx())
    monkeypatch.setattr(
        cli, "build_openai_provider", lambda s, c: SimpleNamespace()
    )

    async def _fake_judge(*a: Any, **k: Any) -> JudgeScore:
        return score

    monkeypatch.setattr(cli, "judge_compaction_output", _fake_judge)
    out_dir = tmp_path / "out"
    args = argparse.Namespace(
        cases=str(cases_path),
        out=str(out_dir),
        profiles="v2",
        offline_baseline=True,
        skip_judge=False,
        concurrency=1,
        context_window=1_048_576,
        provider_config=str(tmp_path / "missing.json"),
    )
    rc = asyncio.run(cli._run_eval(args, tmp_path))
    assert rc == 0
    payload = json.loads((out_dir / "eval_report.json").read_text(encoding="utf-8"))
    assert payload["aggregates"]["baseline"]["judge_overall"] == 5.0


def test_retry_transient_recovers_from_provider_error() -> None:
    from nextloop import ProviderError

    from scripts.eval_compaction import _retry_transient

    calls = 0

    async def _flaky() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise ProviderError("429 engine_overloaded")
        return "ok"

    assert asyncio.run(_retry_transient(_flaky, base_delay=0.0)) == "ok"
    assert calls == 3


async def test_eval_retry_transient_does_not_retry_deterministic_400() -> None:
    from nextloop import ProviderError

    from scripts.eval_compaction import _retry_transient

    calls = {"bad": 0, "flaky": 0}

    async def _bad_request() -> None:
        calls["bad"] += 1
        raise ProviderError("HTTP 400: invalid model", retryable=False, code="400")

    with pytest.raises(ProviderError):
        await _retry_transient(_bad_request, attempts=4, base_delay=0.0)
    assert calls["bad"] == 1

    async def _flaky() -> str:
        calls["flaky"] += 1
        if calls["flaky"] < 3:
            raise ProviderError("HTTP 429: rate limited", retryable=True, code="429")
        return "ok"

    assert await _retry_transient(_flaky, attempts=4, base_delay=0.0) == "ok"
    assert calls["flaky"] == 3


def test_is_transient_error_ignores_digits_inside_400_message() -> None:
    from nextloop import ProviderError

    from scripts.eval_compaction import _is_transient_error

    assert not _is_transient_error(
        ProviderError("HTTP 400: max_tokens=500 is below minimum")
    )
    assert _is_transient_error(ProviderError("HTTP 429: rate limit exceeded"))
    assert _is_transient_error(ProviderError("429 engine_overloaded"))
    assert _is_transient_error(ProviderError("Error code: 503 - overloaded"))
    assert _is_transient_error(
        ProviderError("HTTP 503 overloaded", code="overloaded_error")
    )
    assert _is_transient_error(ProviderError("HTTP/1.1 503 Service Unavailable"))
    assert not _is_transient_error(ProviderError("invalid_request_error"))
