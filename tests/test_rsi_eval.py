"""Meta-verification tests for the 50-case coder RSI benchmark and probes."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from nika.eval.rsi.judges import score_register_density
from nika.eval.rsi.schema import CaseTier, ExecutionArtifacts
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
        for case in suite:
            by_pillar.setdefault(case.pillar, []).append(case.tier)
            ws = tmp_path / case.case_id
            ws.mkdir()
            meta = case.setup(ws)
            report = case.verify(ws, _empty_artifacts(meta))
            assert not report.hard_gate_passed, f"{case.case_id} passed empty!"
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
    by_pillar: dict[str, list[CaseTier]] = {}
    for case in all_cases:
        by_pillar.setdefault(case.pillar, []).append(case.tier)
        ws = tmp_path / case.case_id
        ws.mkdir()
        meta = case.setup(ws)
        report = case.verify(ws, _empty_artifacts(meta))
        assert not report.hard_gate_passed, f"{case.case_id} passed empty!"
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
    by_pillar: dict[str, list[CaseTier]] = {}
    for case in all_cases:
        by_pillar.setdefault(case.pillar, []).append(case.tier)
        ws = tmp_path / case.case_id
        ws.mkdir()
        meta = case.setup(ws)
        report = case.verify(ws, _empty_artifacts(meta))
        assert not report.hard_gate_passed, f"{case.case_id} passed empty!"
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
