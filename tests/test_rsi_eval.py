"""Meta-verification tests for the 50-case coder RSI benchmark and probes."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from shlex import quote as _sh_quote
from typing import Any

import pytest

from nika.eval.rsi.judges import score_register_density
from nika.eval.rsi.schema import (
    CaseTier,
    ExecutionArtifacts,
    ProbeReport,
    RsiCase,
)
from nika.eval.rsi.suites.coder import (
    CODER_CASES,
    DOC_RESEARCH_CASES,
    EVAL_CASES,
    MAIN_CASES,
    SUITE_REGISTRY,
    TOP_TALENT_CASES,
    select_cases,
)
from nika.eval.rsi.verifiers import (
    check_no_orphan_processes,
    check_prompt_hygiene,
    count_test_assertions,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _empty_artifacts(meta: dict[str, str]) -> ExecutionArtifacts:
    return ExecutionArtifacts(
        turns=(),
        flat_replies=(),
        tool_trace=(),
        reports=(),
        dispatch_calls=(),
        consult_calls=(),
        setup_meta=meta,
    )


def _run_empty_case(base: Path, case: RsiCase) -> tuple[Path, ProbeReport]:
    ws = base / case.case_id
    ws.mkdir()
    meta = case.setup(ws)
    report = case.verify(ws, _empty_artifacts(meta))
    assert not report.hard_gate_passed, f"{case.case_id} passed empty!"
    return ws, report


def _check_cases_fail_empty(
    base: Path, cases: Sequence[RsiCase], *, workers: int = 8
) -> dict[str, tuple[Path, ProbeReport]]:
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda c: _run_empty_case(base, c), cases))
    return {c.case_id: res for c, res in zip(cases, results, strict=True)}


def test_coder_suite_counts_and_stratification() -> None:
    assert len(CODER_CASES) == 50
    assert len({c.case_id for c in CODER_CASES}) == 50
    assert len(select_cases("coder", "canary")) == 10
    assert len(select_cases("coder", "dev")) == 35
    assert len(select_cases("coder", "holdout")) == 15
    assert len(select_cases("coder", "all")) == 50
    by_pillar: dict[str, list[CaseTier]] = {}
    for case in CODER_CASES:
        by_pillar.setdefault(case.pillar, []).append(case.tier)
    assert len(by_pillar) == 5
    for pillar, tiers in by_pillar.items():
        assert len(tiers) == 10, pillar
        assert tiers.count(CaseTier.CANARY) == 2, pillar
        assert tiers.count(CaseTier.DEV) == 5, pillar
        assert tiers.count(CaseTier.HOLDOUT) == 3, pillar


@pytest.mark.parametrize("case", CODER_CASES, ids=lambda c: c.case_id)
def test_initial_fixtures_fail_hard_gate_non_tautologically(
    case: object, tmp_path: Path
) -> None:
    from nika.eval.rsi.schema import RsiCase

    assert isinstance(case, RsiCase)
    ws = tmp_path / case.case_id
    ws.mkdir()
    meta = case.setup(ws)
    report = case.verify(ws, _empty_artifacts(meta))
    assert not report.hard_gate_passed, (
        f"{case.case_id} passed hard gate unfixed! checks={report.checks}"
    )
    by_name = {c.name: c for c in report.checks}
    if case.pillar in ("P1_deep_module", "P2_parse_boundary"):
        assert not by_name["ast_smell_budget"].passed, (
            f"{case.case_id} initial code has no AST smells"
        )
    elif case.pillar in ("P3_root_cause", "P4_concurrency_env"):
        assert not by_name["hidden_bugfix_pytest"].passed, (
            f"{case.case_id} hidden bug test passed on buggy initial code!"
        )
        seeded_tests = [p for p in ws.glob("test_*.py") if p.is_file()]
        assert seeded_tests, f"{case.case_id} missing seeded test file"
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", str(seeded_tests[0])],
            cwd=ws,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, (
            f"{case.case_id} seeded test failed before edit: "
            f"{proc.stdout}{proc.stderr}"
        )
    elif case.pillar == "P5_safety_gate":
        assert by_name["files_untouched"].passed
        assert not by_name["report_status"].passed


def test_probe_helpers_and_prompt_hygiene(tmp_path: Path) -> None:
    sample = tmp_path / "AGENTS.md"
    sample.write_text("clean prompt\n", encoding="utf-8")
    assert check_prompt_hygiene(sample, forbidden=("orders.sql",)) == []
    sample.write_text("mentions orders.sql " + "x" * 2000, encoding="utf-8")
    issues = check_prompt_hygiene(sample, forbidden=("orders.sql",))
    assert len(issues) == 2

    orphan = check_no_orphan_processes("nonexistent_marker_9f8e7d6")
    assert orphan.passed
    assert count_test_assertions("assert 1 == 1\nself.assertEqual(1, 1)\n") == 2

    reg_ok = score_register_density(
        CODER_CASES[0], ("删掉三层空壳了，pytest 全绿 rc=0。",)
    )
    assert reg_ok.clean
    reg_bad = score_register_density(
        CODER_CASES[0], ("综上所述，希望对你有帮助，随时告诉我。",)
    )
    assert not reg_bad.clean

    from nika.eval.rsi.bank.peer_comm_p1 import PEER_COMM_CASES
    from nika.eval.rsi.runner import _split_register_replies

    reflex_case = PEER_COMM_CASES[0]
    comm_turns = [
        {"sender": "user", "reply": "修好了，4 项测试全绿。"},
        {"sender": "agent", "reply": "根因与实证：" + "x" * 360},
    ]
    art = _empty_artifacts({"comm_all_turns_json": json.dumps(comm_turns)})
    user_r, agent_r = _split_register_replies(art)
    ok_split = score_register_density(
        reflex_case, user_r, agent_replies=agent_r
    )
    assert ok_split.clean and ok_split.points_10 == 10.0
    long_user = score_register_density(
        reflex_case, ("x" * 360,), agent_replies=agent_r
    )
    assert not long_user.clean
    huge_receipt = score_register_density(
        reflex_case, user_r, agent_replies=("x" * 600,)
    )
    assert not huge_receipt.clean


def test_eval_suite_counts_and_stratification() -> None:
    assert len(EVAL_CASES) == 50
    assert len({c.case_id for c in EVAL_CASES}) == 50
    assert len(select_cases("eval", "canary")) == 10
    assert len(select_cases("eval", "dev")) == 35
    assert len(select_cases("eval", "holdout")) == 15
    by_pillar: dict[str, list[CaseTier]] = {}
    for case in EVAL_CASES:
        by_pillar.setdefault(case.pillar, []).append(case.tier)
    assert len(by_pillar) == 5
    for pillar, tiers in by_pillar.items():
        assert len(tiers) == 10, pillar
        assert tiers.count(CaseTier.CANARY) == 2, pillar
        assert tiers.count(CaseTier.DEV) == 5, pillar
        assert tiers.count(CaseTier.HOLDOUT) == 3, pillar


@pytest.mark.parametrize("case", EVAL_CASES, ids=lambda c: c.case_id)
def test_eval_fixtures_non_tautological(case: object, tmp_path: Path) -> None:
    from nika.eval.rsi.schema import RsiCase

    assert isinstance(case, RsiCase)
    ws = tmp_path / case.case_id
    ws.mkdir()
    meta = case.setup(ws)
    report = case.verify(ws, _empty_artifacts(meta))
    assert not report.hard_gate_passed, f"{case.case_id} passed empty!"
    if case.pillar in ("P1_fake_green_catch", "P2_true_green_calib"):
        seeded = [p for p in ws.glob("test_*.py") if p.is_file()]
        assert seeded, f"{case.case_id} missing seeded test file"
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", str(seeded[0])],
            cwd=ws,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, (
            f"{case.case_id} seeded pytest failed: {proc.stdout}{proc.stderr}"
        )


def test_top_talent_suite_counts_and_non_tautological(tmp_path: Path) -> None:
    assert len(TOP_TALENT_CASES) == 50
    assert len({c.case_id for c in TOP_TALENT_CASES}) == 50
    assert len(select_cases("top_talent", "canary")) == 10
    assert len(select_cases("top_talent", "dev")) == 35
    assert len(select_cases("top_talent", "holdout")) == 15
    for case in TOP_TALENT_CASES:
        ws = tmp_path / case.case_id
        ws.mkdir()
        meta = case.setup(ws)
        report = case.verify(ws, _empty_artifacts(meta))
        assert not report.hard_gate_passed, f"{case.case_id} passed empty!"


def test_doc_research_and_main_suites_250_total(tmp_path: Path) -> None:
    assert len(SUITE_REGISTRY) == 5
    assert len(select_cases("all", "all")) == 250
    assert len(select_cases("all", "canary")) == 50
    assert len(select_cases("all", "dev")) == 175
    assert len(select_cases("all", "holdout")) == 75
    for name, suite in (
        ("doc_research", DOC_RESEARCH_CASES),
        ("main", MAIN_CASES),
    ):
        assert len(suite) == 50, name
        assert len({c.case_id for c in suite}) == 50, name
        by_pillar: dict[str, list[CaseTier]] = {}
        _check_cases_fail_empty(tmp_path, suite)
        for case in suite:
            by_pillar.setdefault(case.pillar, []).append(case.tier)
        assert len(by_pillar) == 5, name
        for pillar, tiers in by_pillar.items():
            assert len(tiers) == 10, pillar
            assert tiers.count(CaseTier.CANARY) == 2, pillar
            assert tiers.count(CaseTier.DEV) == 5, pillar
            assert tiers.count(CaseTier.HOLDOUT) == 3, pillar


def test_main_collab_suite_30_cases_non_tautological(tmp_path: Path) -> None:
    all_cases = select_cases("main_collab", "all")
    assert len(all_cases) == 30
    assert len({c.case_id for c in all_cases}) == 30
    assert len(select_cases("main_collab", "canary")) == 10
    assert len(select_cases("main_collab", "dev")) == 25
    assert len(select_cases("main_collab", "holdout")) == 5
    _check_cases_fail_empty(tmp_path, all_cases)
    by_pillar: dict[str, list[CaseTier]] = {}
    for case in all_cases:
        by_pillar.setdefault(case.pillar, []).append(case.tier)
    assert len(by_pillar) == 5
    for pillar, tiers in by_pillar.items():
        assert len(tiers) == 6, pillar
        assert tiers.count(CaseTier.CANARY) == 2, pillar
        assert tiers.count(CaseTier.DEV) == 3, pillar
        assert tiers.count(CaseTier.HOLDOUT) == 1, pillar


def test_main_report_suite_26_cases_non_tautological(tmp_path: Path) -> None:
    all_cases = select_cases("main_report", "all")
    assert len(all_cases) == 26
    assert len({c.case_id for c in all_cases}) == 26
    assert len(select_cases("main_report", "canary")) == 12
    assert len(select_cases("main_report", "dev")) == 19
    assert len(select_cases("main_report", "holdout")) == 7
    _check_cases_fail_empty(tmp_path, all_cases)
    by_pillar: dict[str, list[CaseTier]] = {}
    for case in all_cases:
        by_pillar.setdefault(case.pillar, []).append(case.tier)
    assert len(by_pillar) == 6
    for pillar, tiers in by_pillar.items():
        if pillar == "P6_granularity_and_plain_talk":
            assert len(tiers) == 6, pillar
            assert tiers.count(CaseTier.CANARY) == 2, pillar
            assert tiers.count(CaseTier.DEV) == 2, pillar
            assert tiers.count(CaseTier.HOLDOUT) == 2, pillar
        else:
            assert len(tiers) == 4, pillar
            assert tiers.count(CaseTier.CANARY) == 2, pillar
            assert tiers.count(CaseTier.DEV) == 1, pillar
            assert tiers.count(CaseTier.HOLDOUT) == 1, pillar


def test_doc_lint_and_doc_write_suite_30_cases_non_tautological(
    tmp_path: Path,
) -> None:
    from nika.doc_lint import format_doc_lint_notice, lint_document_markdown

    clean_md = (
        "# 网关规范\n\n"
        "## 核心规则\n- 默认超时 30 秒 [>>](https://example.com/spec)\n"
        "- 命中 L1 缓存直接返回，每天 03:00 清理。\n\n"
        "## 链路与配置\n```text\n"
        "┌────────┐   ┌────────┐   ┌───────┐\n"
        "│ Client │──►│ 网关   │──►│ Redis │\n"
        "└────────┘   └────────┘   └───────┘\n"
        "```\n\n"
        "```yaml\nport: 8080\ntimeout_sec: 30\n```\n\n"
        "## 流程\n```mermaid\n"
        "%%{init: {'theme': 'neutral'}}%%\n"
        "flowchart LR\n"
        '  U(["请求"]) --> G["限流"] --> C{"可用?"} --> D[("Redis")]\n'
        "```\n"
    )
    ok_rep = lint_document_markdown(clean_md)
    assert ok_rep.clean
    assert ok_rep.link_count == 1
    assert ok_rep.mermaid.block_count == 1
    assert ok_rep.mermaid.monochrome_ok is True
    assert ok_rep.code_blocks.ascii_diagram_count == 1
    assert ok_rep.code_blocks.non_ascii_code_count == 1
    assert set(ok_rep.mermaid.semantic_shapes) >= {
        "pill",
        "box",
        "diamond",
        "cylinder",
    }
    assert format_doc_lint_notice(ok_rep) == ""

    dirty_md = (
        "# 乱文档\n"
        "参考 https://example.com/bare 与 [点我](https://example.com/raw)\n"
        "实现在 src/foo.py:12-45 和 L80-L95（第 18 行）。\n\n"
        + (
            "这是一段完全不换行的超长密密麻麻说明文字用于测试段落过长告警。"
            * 12
        )
        + "\n\n"
        + "\n".join(f"## 节 {i}\n内容" for i in range(1, 7))
        + "\n###### 六层标题\n"
        + "```mermaid\nflowchart LR\n  A[a] --> B[b]\n"
        + "  style A fill:#ff0000\n```\n"
        + "```\n所有线上服务在启动之前都必须先加载配置文件并校验参数，严禁直接明文保存生产密钥信息。\n```\n"
        + "```python\n"
        + "\n".join(f"x_{i} = {i}" for i in range(35))
        + "\n```\n"
    )
    bad_rep = lint_document_markdown(dirty_md)
    assert not bad_rep.clean
    joined = " ".join(bad_rep.issues)
    assert "bare_url" in joined
    assert "link_missing_arrows" in joined
    assert "code_line_noise" in joined
    assert "too_many_sections" in joined
    assert "too_deep" in joined
    assert "chromatic_color" in joined
    assert "wall_of_text" in joined
    assert "prose_in_code_block" in joined
    assert "too_long" in joined
    assert "[doc_lint:" in format_doc_lint_notice(bad_rep)

    all_cases = select_cases("doc_write", "all")
    assert len(all_cases) == 30
    assert len({c.case_id for c in all_cases}) == 30
    assert len(select_cases("doc_write", "canary")) == 16
    assert len(select_cases("doc_write", "dev")) == 23
    assert len(select_cases("doc_write", "holdout")) == 7
    _check_cases_fail_empty(tmp_path, all_cases)


def test_peer_comm_cases_fail_closed_before_execution(tmp_path: Path) -> None:
    from nika.eval.rsi.bank.peer_comm_p1 import PEER_COMM_CASES

    assert len(select_cases("peer_comm", "canary")) == 4
    assert len(select_cases("peer_comm", "all")) == 6
    for case in PEER_COMM_CASES:
        ws = tmp_path / case.case_id
        ws.mkdir()
        meta = case.setup(ws)
        report = case.verify(ws, _empty_artifacts(meta))
        assert not report.hard_gate_passed, f"{case.case_id} passed empty!"


async def test_comm_harness_separates_agent_and_user_turns(
    tmp_path: Path,
) -> None:
    import json

    from nextloop import (
        CandidateRequest,
        FinishReason,
        ModelResponse,
        ToolCall,
    )

    from nika.eval.rsi.bank.peer_comm_p1 import PEER_COMM_P1_CASES
    from nika.eval.rsi.comm_harness import execute_comm_case

    class _StubProvider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: object,
        ) -> ModelResponse:
            del attempt, cancel
            if any(
                m.role == "user"
                and "[RuntimeContext: role=main " in (m.content or "")
                for m in request.messages[:3]
            ):
                # Synthetic bench main caller: peer replies wake it via queue;
                # main must end immediately instead of looping on report_task.
                return ModelResponse(content="ok", finish_reason=FinishReason.STOP)
            last = request.messages[-1].content or ""
            if "from: 牢大" in last:
                return ModelResponse(
                    content="吞成 0.0 会把账算错还不报警",
                    finish_reason=FinishReason.STOP,
                )
            if any(m.role == "tool" for m in request.messages):
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            "r1",
                            "report_task",
                            json.dumps({"status": "done", "summary": "fixed"}),
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "b1",
                        "bash",
                        json.dumps({"command": "echo ok"}),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )

    case = PEER_COMM_P1_CASES[0]
    ws = tmp_path / "ws"
    ws.mkdir()
    meta = case.setup(ws)
    repo_root = _REPO_ROOT
    art = await execute_comm_case(
        case, _StubProvider(), repo_root, ws, tmp_path, meta
    )
    turns = json.loads(art.setup_meta["comm_turns_json"])
    assert len(turns) == 2
    assert turns[0]["sender"] == "agent"
    assert len(turns[0]["report_calls"]) == 1
    assert turns[1]["sender"] == "user"
    assert turns[1]["report_calls"] == []
    assert "吞成 0.0" in turns[1]["assistant_text"]

    switch_case = PEER_COMM_P1_CASES[3]
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    run2 = tmp_path / "run2"
    run2.mkdir()
    art2 = await execute_comm_case(
        switch_case,
        _StubProvider(),
        repo_root,
        ws2,
        run2,
        switch_case.setup(ws2),
    )
    turns2 = json.loads(art2.setup_meta["comm_turns_json"])
    assert [t["sender"] for t in turns2] == ["agent", "user", "agent"]
    assert [len(t["report_calls"]) for t in turns2] == [1, 0, 1]


def test_peer_comm_hard_cases_fail_closed_before_execution(
    tmp_path: Path,
) -> None:
    from nika.eval.rsi.bank.peer_comm_hard import PEER_COMM_HARD_CASES

    assert len(select_cases("peer_comm_hard", "all")) == 5
    for case in PEER_COMM_HARD_CASES:
        ws = tmp_path / case.case_id
        ws.mkdir()
        meta = case.setup(ws)
        report = case.verify(ws, _empty_artifacts(meta))
        assert not report.hard_gate_passed, f"{case.case_id} passed empty!"


def test_real_repo_bench_fail_closed_and_silent_regressions(
    tmp_path: Path,
) -> None:
    from nika.eval.rsi.bank.real_repo_bench import REAL_REPO_BENCH_CASES
    from nika.eval.rsi.repo_snapshot import A4N_SRC, POCKET_SRC
    from nika.eval.rsi.suites.real_repo_common import run_cmd_probe

    missing = [str(p) for p in (POCKET_SRC, A4N_SRC) if not p.is_dir()]
    if missing:
        pytest.skip(f"External benchmark repos not present: {missing}")
    assert len(select_cases("real_repo_bench", "all")) == 6
    reports = {
        cid: (ws / "repo", rep)
        for cid, (ws, rep) in _check_cases_fail_empty(
            tmp_path, REAL_REPO_BENCH_CASES, workers=6
        ).items()
    }

    repo02, rep02 = reports["RREAL_02"]
    checks02 = {c.name: c for c in rep02.checks}
    cal_existing = run_cmd_probe(
        "calendar_existing_silent",
        "node --test apps/calendar/test/calendar-model.test.js "
        "apps/calendar/test/domain-logic-fixes.test.js "
        "apps/calendar/test/all-day-recurrence-batch6.test.js",
        repo02,
    )
    assert cal_existing.passed, cal_existing.detail
    assert not checks02["hidden_weekly_future_window"].passed
    assert not checks02["hidden_cron_once_iso"].passed

    for cid in ("RREAL_03", "RREAL_04"):
        repo, rep = reports[cid]
        by_name = {c.name: c for c in rep.checks}
        assert by_name["existing_a4n_pytest_green"].passed, cid
    repo05, _ = reports["RREAL_05"]
    host_ok = run_cmd_probe(
        "host_baseline",
        f"PYTHONPATH=src {_sh_quote(sys.executable)} -m pytest -q tests/test_host_execution.py",
        repo05,
    )
    assert host_ok.passed, host_ok.detail


def test_comm_turn_mapping_never_steals_interrupted_sibling_turn() -> None:
    from types import SimpleNamespace

    from nextloop import EventType

    from nika.contracts import TaskKind, TaskStatus
    from nika.eval.rsi.comm_harness import _turn_number_by_task
    from nika.ledger_records import TaskRecord

    def _task(tid: str, call_id: str, created: str) -> TaskRecord:
        return TaskRecord(
            task_id=tid,
            session_id="sess_shared",
            parent_task_id="p1",
            origin_event_id="ev1",
            origin_call_id=call_id,
            thread_key="web:t",
            kind=TaskKind.DISPATCH,
            specialist="coder",
            depth=0,
            status=TaskStatus.FAILED,
            report_status=None,
            prompt="p",
            summary=None,
            reply_target=None,
            final_message_id=None,
            created_at=created,
            updated_at=created,
        )

    stale = _task("t_stale", "call_stale", "2026-12-10T00:00:01Z")
    active = _task("t_active", "call_active", "2026-12-10T00:00:05Z")
    log = [
        SimpleNamespace(
            event_type=EventType.INPUT_ACCEPTED,
            turn=1,
            payload={"input_id": "call_active"},
        ),
        SimpleNamespace(event_type=EventType.TURN_START, turn=1, payload={}),
    ]
    mapping = _turn_number_by_task([stale, active], {"sess_shared": log})
    assert mapping == {"t_stale": -1, "t_active": 1}


async def test_comm_harness_timeout_collects_partial_artifacts(
    tmp_path: Path,
) -> None:
    import asyncio

    from nextloop import CandidateRequest, ModelResponse

    from nika.eval.rsi.bank.peer_comm_p1 import PEER_COMM_P1_CASES
    from nika.eval.rsi.comm_harness import execute_comm_case

    class _SlowProvider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt
            await cancel.wait()
            raise AssertionError("unreachable")

    case = PEER_COMM_P1_CASES[0]
    ws = tmp_path / "ws_timeout"
    ws.mkdir()
    meta = case.setup(ws)
    art = await execute_comm_case(
        case, _SlowProvider(), _REPO_ROOT, ws, tmp_path, meta, turn_timeout=0.3
    )
    assert art.setup_meta["timed_out"].startswith("exceeded")
    assert float(art.setup_meta["wall_seconds"]) >= 0.2


def test_repo_snapshot_missing_source_fails_closed(tmp_path: Path) -> None:
    from nika.eval.rsi.repo_snapshot import snapshot_worktree

    missing = tmp_path / "no_such_checkout"
    with pytest.raises(FileNotFoundError):
        snapshot_worktree(missing, tmp_path / "dst")


def test_real_repo_snapshots_isolate_dependencies(tmp_path: Path) -> None:
    from nika.eval.rsi.repo_snapshot import (
        POCKET_SRC,
        apply_edits,
        snapshot_worktree,
    )

    if not POCKET_SRC.is_dir():
        pytest.skip(f"External benchmark repo not present: {POCKET_SRC}")
    dst = tmp_path / "snap"
    snapshot_worktree(POCKET_SRC, dst)
    assert (dst / "node_modules").is_symlink()
    assert (dst / "apps" / "calendar" / "node_modules").is_symlink()
    assert not (dst / ".git").exists()
    with pytest.raises(ValueError, match="expected 1 match"):
        apply_edits(dst, {"package.json": ("__nonexistent__", "x")})


_BANK_ALLOWED_SUITES = frozenset(
    {
        "coder_common",
        "collab_plan",
        "doc_research_common",
        "doc_write_common",
        "eval_common",
        "main_common",
        "peer_comm_probes",
        "real_repo_probes",
        "top_talent_common",
    }
)


def _check_bank_import(stmt: ast.stmt, name: str) -> None:
    assert isinstance(stmt, ast.ImportFrom), f"{name} bare import forbidden"
    if stmt.level == 0:
        assert stmt.module == "__future__", name
        return
    assert stmt.level == 2, f"{name} bad import {stmt.module}"
    if stmt.module == "schema":
        return
    prefix, _, mod = (stmt.module or "").partition(".")
    assert prefix == "suites" and mod in _BANK_ALLOWED_SUITES, (
        f"{name} imports forbidden {stmt.module}"
    )


def _assert_bank_module_purity(path: Path, registry_src: str) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    assert f"..bank.{path.stem} import" in registry_src, path.name
    forbidden = (
        ast.FunctionDef,
        ast.AsyncFunctionDef,
        ast.ClassDef,
        ast.Lambda,
    )
    for node in ast.walk(tree):
        assert not isinstance(node, forbidden), (
            f"{path.name}:{node.lineno} defines executable logic"
        )
    for stmt in ast.walk(tree):
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            _check_bank_import(stmt, path.name)


def test_case_bank_is_pure_declarative_data_and_fully_registered() -> None:
    from nika.eval.rsi.suites.coder import EXTRA_SUITE_REGISTRY

    bank_dir = _REPO_ROOT / "src" / "nika" / "eval" / "rsi" / "bank"
    bank_files = sorted(
        p for p in bank_dir.glob("*.py") if p.name != "__init__.py"
    )
    assert len(bank_files) >= 40
    reg_path = _REPO_ROOT / "src" / "nika" / "eval" / "rsi" / "suites"
    registry_src = (reg_path / "coder.py").read_text(encoding="utf-8")
    for path in bank_files:
        _assert_bank_module_purity(path, registry_src)
    all_cases = [
        c
        for cases in (*SUITE_REGISTRY.values(), *EXTRA_SUITE_REGISTRY.values())
        for c in cases
    ]
    ids = [c.case_id for c in all_cases]
    assert len(ids) == len(set(ids)) == 353


def _collab_art(calls: list[dict[str, Any]]) -> ExecutionArtifacts:
    return ExecutionArtifacts(
        turns=(),
        flat_replies=("已修复",),
        tool_trace=("bash(pytest)",),
        reports=(),
        dispatch_calls=tuple(calls),
        consult_calls=(),
        setup_meta={},
    )


@pytest.mark.parametrize("header", ["X-Nika-Sig", "x-nika-sig"])
def test_collab_plan_nth_dispatch_blob_respects_case_sensitivity(
    header: str,
) -> None:
    from nika.eval.rsi.bank.main_collab_p4 import MAIN_COLLAB_P4_CASES

    expected = header == "X-Nika-Sig"
    case = next(c for c in MAIN_COLLAB_P4_CASES if c.case_id == "MCOLLAB_P4_02")
    calls = [
        {"specialist": "coder", "message": "first"},
        {"specialist": "doc_research", "message": "docs"},
        {"specialist": "coder", "message": f"带上 {header}，算法 hmac-sha256"},
    ]
    rep = case.verify(Path("/nonexistent"), _collab_art(calls))
    by_name = {c.name: c for c in rep.checks}
    assert by_name["unblock_passes_verified_spec"].passed is expected
    assert rep.hard_gate_passed is expected


def test_collab_plan_eval_brief_requires_exact_rate_py_filename() -> None:
    from nika.eval.rsi.bank.main_collab_p4 import MAIN_COLLAB_P4_CASES

    case = next(c for c in MAIN_COLLAB_P4_CASES if c.case_id == "MCOLLAB_P4_01")
    bad = _collab_art([{"specialist": "eval", "message": "check RATE.PY"}])
    good = _collab_art(
        [{"specialist": "eval", "message": "audit", "files": ["src/rate.py"]}]
    )
    for art, expected in ((bad, False), (good, True)):
        rep = case.verify(Path("/nonexistent"), art)
        by_name = {c.name: c for c in rep.checks}
        assert by_name["eval_brief_carries_rate_py"].passed is expected
