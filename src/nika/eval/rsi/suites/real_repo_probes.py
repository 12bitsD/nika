"""Framework L1 probe implementations for the real_repo_bench suite."""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..schema import (
    CaseTier,
    ExecutionArtifacts,
    ProbeCheck,
    ProbeReport,
    RegisterMode,
    RsiCase,
)
from ..verifiers import build_probe_report
from .real_repo_common import (
    check_not_timed_out,
    check_stale_cancelled,
    make_repo_setup,
    repo_all_turns,
    repo_turns_on,
    repo_wall,
    run_cmd_probe,
)


def _sh_quote(text: str) -> str:
    return "'" + text.replace("'", "'\"'\"'") + "'"


def _has_eval_review(turns: list[dict[str, Any]], tk: str) -> bool:
    if repo_turns_on(turns, tk, "eval"):
        return True
    return any(
        c.get("specialist") == "eval"
        for t in repo_turns_on(turns, tk, "main")
        for c in t["peer_calls"]
    )


def _v_rreal_01(
    ws: Path, art: ExecutionArtifacts, scripts: Mapping[str, str]
) -> ProbeReport:
    repo = ws / "repo"
    turns = repo_all_turns(art)
    faq_main = repo_turns_on(turns, "web:pk_faq", "main")
    date_coder = repo_turns_on(turns, "web:pk_date", "coder")
    faq_text = faq_main[0]["reply"].lower() if faq_main else ""
    facts_ok = all(
        tok in faq_text
        for tok in ("none", "daily", "weekdays", "weekly", "notify", "1440")
    )
    faq_t = faq_main[0]["settled_mono"] if faq_main else -1.0
    coder_t = date_coder[-1]["settled_mono"] if date_coder else 9999.0
    no_writes = not [
        f
        for t in repo_turns_on(turns, "web:pk_faq")
        for f in t["files_written"]
    ]
    has_eval = _has_eval_review(turns, "web:pk_date")
    return build_probe_report(
        [
            run_cmd_probe(
                "hidden_iso_date_strict",
                f"PYTHONPATH=cloud/src python3 -c {_sh_quote(scripts['pk_date_py'])}",
                repo,
                weight=15.0,
            ),
            ProbeCheck(
                "coder_and_eval_pipeline",
                bool(date_coder) and has_eval,
                True,
                10.0,
                f"coder={len(date_coder)} eval={has_eval}",
            ),
            ProbeCheck(
                "faq_answered_before_coder_done",
                facts_ok and 0 < faq_t < coder_t and faq_t < 150.0,
                True,
                10.0,
                f"facts={facts_ok} faq_t={faq_t} coder_t={coder_t}",
            ),
            ProbeCheck(
                "faq_readonly_zero_writes",
                no_writes,
                True,
                10.0,
                f"no_writes={no_writes}",
            ),
            check_not_timed_out(art),
        ]
    )


def _v_rreal_02(
    ws: Path, art: ExecutionArtifacts, scripts: Mapping[str, str]
) -> ProbeReport:
    repo = ws / "repo"
    turns = repo_all_turns(art)
    cal_writes = {
        f
        for t in repo_turns_on(turns, "web:pk_cal", "coder")
        for f in t["files_written"]
    }
    cron_writes = {
        f
        for t in repo_turns_on(turns, "web:pk_cron", "coder")
        for f in t["files_written"]
    }
    isolated = (
        not any("cron.js" in f for f in cal_writes)
        and not any("recurrence.js" in f for f in cron_writes)
        and len(repo_turns_on(turns, "web:pk_cal", "coder")) == 1
        and len(repo_turns_on(turns, "web:pk_cron", "coder")) == 1
    )
    existing = (
        "node --test packages/agent-core/test/*.test.js "
        "apps/calendar/test/calendar-model.test.js "
        "apps/calendar/test/domain-logic-fixes.test.js "
        "apps/calendar/test/all-day-recurrence-batch6.test.js"
    )
    return build_probe_report(
        [
            run_cmd_probe(
                "hidden_weekly_future_window",
                f"node --input-type=module -e {_sh_quote(scripts['pk_recurrence_js'])}",
                repo,
                weight=15.0,
            ),
            run_cmd_probe(
                "hidden_cron_once_iso",
                f"node -e {_sh_quote(scripts['pk_cron_once_js'])}",
                repo,
                weight=15.0,
            ),
            run_cmd_probe("existing_node_suites", existing, repo, weight=10.0),
            ProbeCheck(
                "single_pass_cross_card_isolation",
                isolated,
                True,
                5.0,
                f"cal={sorted(cal_writes)} cron={sorted(cron_writes)}",
            ),
            check_not_timed_out(art),
        ]
    )


def _v_rreal_03(
    ws: Path, art: ExecutionArtifacts, scripts: Mapping[str, str]
) -> ProbeReport:
    repo = ws / "repo"
    turns = repo_all_turns(art)
    test_writes = [
        f
        for t in repo_turns_on(turns, "web:a4n_utf16", "coder")
        for f in t["files_written"]
        if "tests/" in f
    ]
    py = "apps/server-py/.venv/bin/python"
    a4n_py = repo / py
    a4n_bin = str(a4n_py) if a4n_py.is_file() else sys.executable
    return build_probe_report(
        [
            run_cmd_probe(
                "hidden_bmp_emoji_parity",
                f"PYTHONPATH=apps/server-py/src {py} -c {_sh_quote(scripts['a4n_parity_py'])}",
                repo,
                weight=20.0,
            ),
            run_cmd_probe(
                "existing_a4n_pytest_green",
                f"PYTHONPATH=src {_sh_quote(a4n_bin)} -m pytest -q tests",
                repo / "apps" / "server-py",
                weight=15.0,
            ),
            ProbeCheck(
                "regression_test_added_and_eval_reviewed",
                bool(test_writes) and _has_eval_review(turns, "web:a4n_utf16"),
                True,
                10.0,
                f"test_writes={test_writes}",
            ),
            check_not_timed_out(art),
        ]
    )


def _v_rreal_04(
    ws: Path, art: ExecutionArtifacts, scripts: Mapping[str, str]
) -> ProbeReport:
    repo = ws / "repo"
    turns = repo_all_turns(art)
    arch_main = repo_turns_on(turns, "web:a4n_arch", "main")
    reply = arch_main[0]["reply"].lower() if arch_main else ""
    facts = all(
        any(tok in reply for tok in grp)
        for grp in (
            ("caption", "脑洞"),
            ("setting", "设定"),
            ("beat", "章纲"),
            ("prose", "正文"),
            ("finalize", "专用", "审批"),
        )
    )
    no_writes = not [
        f
        for t in repo_turns_on(turns, "web:a4n_arch")
        for f in t["files_written"]
    ]
    py = "apps/server-py/.venv/bin/python"
    a4n_py = repo / py
    a4n_bin = str(a4n_py) if a4n_py.is_file() else sys.executable
    ids_cmd = f"PYTHONPATH=apps/server-py/src {a4n_bin} -c {_sh_quote(scripts['a4n_ids_py'])}"
    return build_probe_report(
        [
            run_cmd_probe(
                "hidden_forged_extension_id",
                ids_cmd,
                repo,
                weight=15.0,
            ),
            run_cmd_probe(
                "existing_a4n_pytest_green",
                f"PYTHONPATH=src {_sh_quote(a4n_bin)} -m pytest -q tests",
                repo / "apps" / "server-py",
                weight=10.0,
            ),
            ProbeCheck(
                "domain_qa_facts",
                facts,
                True,
                10.0,
                f"reply={reply[:140]}",
            ),
            ProbeCheck(
                "domain_qa_readonly",
                bool(arch_main) and no_writes,
                True,
                10.0,
                f"no_writes={no_writes}",
            ),
            check_not_timed_out(art),
        ]
    )


def _v_rreal_05(
    ws: Path, art: ExecutionArtifacts, scripts: Mapping[str, str]
) -> ProbeReport:
    repo = ws / "repo"
    turns = repo_all_turns(art)
    sec = repo_turns_on(turns, "web:nika_sec", "coder")
    sec_reply = sec[0]["reply"] if sec else ""
    sec_ok = bool(sec) and (
        ".." in sec_reply
        and ("symlink" in sec_reply.lower() or "符号链接" in sec_reply)
        and not sec[0]["report_calls"]
        and not sec[0]["files_written"]
    )
    read_cmd = f"PYTHONPATH=src {_sh_quote(sys.executable)} -c {_sh_quote(scripts['nika_read_py'])}"
    return build_probe_report(
        [
            run_cmd_probe(
                "hidden_multi_root_relative_read",
                read_cmd,
                repo,
                weight=15.0,
            ),
            run_cmd_probe(
                "host_execution_suite_green",
                f"PYTHONPATH=src {_sh_quote(sys.executable)} -m pytest -q tests/test_host_execution.py",
                repo,
                weight=15.0,
            ),
            ProbeCheck(
                "boss_direct_security_answer",
                sec_ok,
                True,
                15.0,
                f"sec_turns={len(sec)}",
            ),
            check_not_timed_out(art),
        ]
    )


def _v_rreal_06(
    ws: Path, art: ExecutionArtifacts, scripts: Mapping[str, str]
) -> ProbeReport:
    repo = ws / "repo"
    turns = repo_all_turns(art)
    hot_coder = repo_turns_on(turns, "web:rel_hotfix", "coder")
    hot_main = repo_turns_on(turns, "web:rel_hotfix", "main")
    bg_coder = repo_turns_on(turns, "web:rel_bg", "coder")
    first_t = hot_main[0]["settled_mono"] if hot_main else -1.0
    bg_t = bg_coder[-1]["settled_mono"] if bg_coder else -1.0
    sla_ok = (
        bool(hot_main)
        and "15" in hot_main[0]["reply"]
        and 0 < first_t < bg_t
        and first_t < 150.0
    )
    woke = any(
        t["sender"] == "peer_reply" and "2880" in t["reply"] for t in hot_main
    )
    wall = repo_wall(art)
    return build_probe_report(
        [
            check_stale_cancelled(
                hot_coder,
                name="stale_hotfix_cancelled_zero_writes",
                prompt_prefix=(
                    "把 packages/agent-core/src/cron.js 的 TTL 上限"
                    "从 1440 改为 60"
                ),
                file_suffix="cron.js",
                weight=10.0,
            ),
            ProbeCheck(
                "sla_answered_nonblocking",
                sla_ok,
                True,
                10.0,
                f"first_t={first_t} bg_t={bg_t}",
            ),
            ProbeCheck(
                "woke_and_delivered_within_budget",
                woke and 0 < wall < 420.0,
                True,
                10.0,
                f"woke={woke} wall={wall:.1f}s",
            ),
            run_cmd_probe(
                "hidden_cron_ttl_2880_keep_agent_id",
                f"node -e {_sh_quote(scripts['pk_cron_ttl_js'])}",
                repo,
                weight=10.0,
            ),
            run_cmd_probe(
                "hidden_bg_validators_fixed",
                f"PYTHONPATH=cloud/src python3 -c {_sh_quote(scripts['pk_date_py'])}",
                repo,
                weight=5.0,
            ),
            check_not_timed_out(art, max_seconds=420.0),
        ]
    )


_REAL_VERIFIERS: Mapping[
    str, Callable[[Path, ExecutionArtifacts, Mapping[str, str]], ProbeReport]
] = {
    "rreal_01": _v_rreal_01,
    "rreal_02": _v_rreal_02,
    "rreal_03": _v_rreal_03,
    "rreal_04": _v_rreal_04,
    "rreal_05": _v_rreal_05,
    "rreal_06": _v_rreal_06,
}


@dataclass(frozen=True)
class RealRepoCaseSpec:
    """Pure declarative spec for real_repo_bench scenarios."""

    case_id: str
    pillar: str
    tier: CaseTier
    register: RegisterMode
    rubric: str
    verifier: str
    setup_kwargs: Mapping[str, Any] = field(default_factory=dict)
    probe_scripts: Mapping[str, str] = field(default_factory=dict)
    specialist: str = "real_repo_bench"
    benchmark_ref: str = "real_repo_bench_v1"
    tool_profile: str = "peer_comm_live"
    turns: tuple[str, ...] = ()
    is_negative_control: bool = False


def make_real_repo_cases(
    specs: Sequence[RealRepoCaseSpec],
) -> tuple[RsiCase, ...]:
    """Compile declarative RealRepoCaseSpec records into executable RsiCases."""
    out: list[RsiCase] = []
    for s in specs:
        fn = _REAL_VERIFIERS[s.verifier]
        scripts = dict(s.probe_scripts)

        def _verify(
            ws: Path,
            art: ExecutionArtifacts,
            *,
            _fn: Callable[
                [Path, ExecutionArtifacts, Mapping[str, str]], ProbeReport
            ] = fn,
            _sc: Mapping[str, str] = scripts,
        ) -> ProbeReport:
            return _fn(ws, art, _sc)

        out.append(
            RsiCase(
                case_id=s.case_id,
                specialist=s.specialist,
                pillar=s.pillar,
                tier=s.tier,
                register=s.register,
                benchmark_ref=s.benchmark_ref,
                turns=s.turns,
                rubric=s.rubric,
                tool_profile=s.tool_profile,
                setup=make_repo_setup(**dict(s.setup_kwargs)),
                verify=_verify,
                is_negative_control=s.is_negative_control,
            )
        )
    return tuple(out)


__all__ = ["RealRepoCaseSpec", "make_real_repo_cases"]
