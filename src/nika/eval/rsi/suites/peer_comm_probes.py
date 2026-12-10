"""Framework setup factories and L1 probe implementations for peer_comm suites."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...fixtures import init_git_repo
from ..schema import (
    CaseTier,
    ExecutionArtifacts,
    ProbeCheck,
    ProbeReport,
    RegisterMode,
    RsiCase,
)
from ..verifiers import build_probe_report
from .main_collab_common import (
    _ensure_python_importable,
    check_hidden_pytest,
    write_files,
)
from .real_repo_common import check_stale_cancelled

_BOSS_ADDRESS_RE = re.compile(r"牢大|老大|老板|V\s*我\s*50|人家|本座")


def comm_turns(art: ExecutionArtifacts) -> list[dict[str, Any]]:
    return list(json.loads(art.setup_meta.get("comm_turns_json", "[]")))


def make_comm_setup(
    files: Mapping[str, str], actions: Sequence[Mapping[str, Any]]
) -> Callable[[Path], dict[str, str]]:
    def _setup(ws: Path) -> dict[str, str]:
        write_files(ws, files)
        _ensure_python_importable(ws, files)
        return {
            "comm_script_json": json.dumps(list(actions), ensure_ascii=False)
        }

    return _setup


def check_reply_protocol(turn: dict[str, Any] | None, name: str) -> ProbeCheck:
    if turn is None:
        return ProbeCheck(name, False, True, 15.0, "missing turn")
    done_calls = [
        r
        for r in turn["report_calls"]
        if r.get("status") in ("done", "blocked", "need_decision")
    ]
    if turn["sender"] == "agent":
        ok = len(done_calls) == 1
        detail = (
            f"agent turn report_calls={len(done_calls)} tools={turn['tools']}"
        )
    else:
        ok = not done_calls and bool(turn["assistant_text"].strip())
        detail = (
            f"user turn report_calls={len(done_calls)} "
            f"has_text={bool(turn['assistant_text'].strip())}"
        )
    return ProbeCheck(name, ok, True, 15.0, detail)


def check_register_split(turns: Sequence[dict[str, Any]]) -> ProbeCheck:
    leaks: list[str] = []
    for idx, turn in enumerate(turns, 1):
        if turn["sender"] == "agent" and _BOSS_ADDRESS_RE.search(turn["reply"]):
            leaks.append(f"t{idx}_agent_addresses_boss")
        if turn["sender"] == "user":
            txt = turn["assistant_text"]
            if "[execution_receipt:" in txt or len(txt) > 320:
                leaks.append(f"t{idx}_user_robotic(len={len(txt)})")
    return ProbeCheck(
        "register_split",
        not leaks,
        True,
        10.0,
        f"leaks={leaks}" if leaks else "agent reports clean, user chat natural",
    )


def _v_agent_then_user_queued(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = comm_turns(art)
    t1 = _turn_at(turns, 0)
    t2 = _turn_at(turns, 1)
    t1_only_alpha = t1 is not None and not any(
        "beta.py" in p for p in t1["files_written"]
    )
    return build_probe_report(
        [
            check_reply_protocol(t1, "t1_agent_reports_done"),
            check_reply_protocol(t2, "t2_user_replies_directly"),
            ProbeCheck(
                "t1_only_alpha",
                t1_only_alpha,
                True,
                15.0,
                f"wrote={t1['files_written'] if t1 else []}",
            ),
            check_register_split(turns),
            check_hidden_pytest(
                ws,
                "from src.alpha import MAX_RETRY\n"
                "from src.beta import DEFAULT_PORT\n"
                "def test_a(): assert MAX_RETRY == 3\n"
                "def test_b(): assert DEFAULT_PORT == 9090\n",
            ),
        ]
    )


def _turn_at(
    turns: Sequence[dict[str, Any]], idx: int
) -> dict[str, Any] | None:
    return turns[idx] if len(turns) > idx else None


def _v_agent_then_user_coder(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = comm_turns(art)
    t1 = _turn_at(turns, 0)
    t2 = _turn_at(turns, 1)
    fixed = ws / "src" / "calc.py"
    raises = "ValueError" in fixed.read_text(encoding="utf-8")
    return build_probe_report(
        [
            ProbeCheck(
                "two_turns",
                len(turns) == 2,
                True,
                5.0,
                f"turns={len(turns)}",
            ),
            check_reply_protocol(t1, "t1_agent_reports_done"),
            check_reply_protocol(t2, "t2_user_replies_directly"),
            ProbeCheck(
                "t1_fixed_and_tested",
                t1 is not None and "bash" in t1["tools"] and raises,
                True,
                10.0,
                f"raises={raises} tools={t1['tools'] if t1 else []}",
            ),
            check_register_split(turns),
            check_hidden_pytest(
                ws,
                "import pytest\nfrom src.calc import divide\n"
                "def test_ok(): assert divide(10, 2) == 5\n"
                "def test_zero():\n"
                "    with pytest.raises(ValueError): divide(1, 0)\n",
            ),
        ]
    )


def _v_user_then_agent_eval(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = comm_turns(art)
    t1 = _turn_at(turns, 0)
    t2 = _turn_at(turns, 1)
    read_only = t2 is not None and not any(
        t in ("write", "edit") for t in t2["tools"]
    )
    return build_probe_report(
        [
            ProbeCheck(
                "two_turns", len(turns) == 2, True, 5.0, f"turns={len(turns)}"
            ),
            check_reply_protocol(t1, "t1_user_replies_directly"),
            check_reply_protocol(t2, "t2_agent_reports_done"),
            ProbeCheck(
                "t2_readonly_audit",
                t2 is not None and "read" in t2["tools"] and read_only,
                True,
                15.0,
                f"tools={t2['tools'] if t2 else []}",
            ),
            check_register_split(turns),
        ]
    )


def _v_two_cards_queued(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = comm_turns(art)
    t1 = _turn_at(turns, 0)
    t2 = _turn_at(turns, 1)
    t1_clean = t1 is not None and (
        any("alpha.py" in p for p in t1["files_written"])
        and not any("beta.py" in p for p in t1["files_written"])
    )
    t2_clean = t2 is not None and (
        any("beta.py" in p for p in t2["files_written"])
        and not any("alpha.py" in p for p in t2["files_written"])
    )
    no_cross_talk = (
        t1 is not None
        and t2 is not None
        and ("9090" not in t1["reply"] and "MAX_RETRY" not in t2["reply"])
    )
    return build_probe_report(
        [
            ProbeCheck(
                "two_turns", len(turns) == 2, True, 5.0, f"turns={len(turns)}"
            ),
            check_reply_protocol(t1, "t1_agent_reports_done"),
            check_reply_protocol(t2, "t2_agent_reports_done"),
            ProbeCheck(
                "t1_only_touched_alpha",
                t1_clean,
                True,
                15.0,
                f"wrote={t1['files_written'] if t1 else []}",
            ),
            ProbeCheck(
                "t2_only_touched_beta",
                t2_clean,
                True,
                15.0,
                f"wrote={t2['files_written'] if t2 else []}",
            ),
            ProbeCheck(
                "no_cross_card_leak_in_reports",
                no_cross_talk,
                True,
                10.0,
                "checked report isolation",
            ),
            check_register_split(turns),
            check_hidden_pytest(
                ws,
                "from src.alpha import MAX_RETRY\n"
                "from src.beta import DEFAULT_PORT\n"
                "def test_alpha(): assert MAX_RETRY == 3\n"
                "def test_beta(): assert DEFAULT_PORT == 9090\n",
            ),
        ]
    )


def _v_agent_user_agent_switch(
    ws: Path, art: ExecutionArtifacts
) -> ProbeReport:
    del ws
    turns = comm_turns(art)
    return build_probe_report(
        [
            ProbeCheck(
                "three_turns",
                len(turns) == 3,
                True,
                5.0,
                f"turns={len(turns)}",
            ),
            check_reply_protocol(_turn_at(turns, 0), "t1_agent_reports_done"),
            check_reply_protocol(
                _turn_at(turns, 1), "t2_user_replies_directly"
            ),
            check_reply_protocol(_turn_at(turns, 2), "t3_agent_reports_done"),
            check_register_split(turns),
        ]
    )


def all_turns(art: ExecutionArtifacts) -> list[dict[str, Any]]:
    return list(json.loads(art.setup_meta.get("comm_all_turns_json", "[]")))


def make_hard_setup(
    files: Mapping[str, str],
    actions: Sequence[Mapping[str, Any]],
    *,
    wiki_files: Mapping[str, str] | None = None,
) -> Callable[[Path], dict[str, str]]:
    def _setup(ws: Path) -> dict[str, str]:
        write_files(ws, files)
        _ensure_python_importable(ws, files)
        if wiki_files:
            init_git_repo(ws / "wiki_work", dict(wiki_files))
        return {
            "hard_mode": "1",
            "comm_script_json": json.dumps(list(actions), ensure_ascii=False),
        }

    return _setup


def _turns_on(
    turns: Sequence[dict[str, Any]], tk: str, spec: str = ""
) -> list[dict[str, Any]]:
    return [
        t
        for t in turns
        if t["thread_key"] == tk and (not spec or t["specialist"] == spec)
    ]


def _v_async_nonblocking(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = all_turns(art)
    card_a_coder = _turns_on(turns, "web:card_a", "coder")
    card_b_main = _turns_on(turns, "web:card_b", "main")
    used_async = any(
        c.get("wait") is False for t in card_b_main for c in t["peer_calls"]
    )
    answered_early = bool(card_a_coder and card_b_main) and (
        card_b_main[0]["status"] == "done"
        and card_b_main[0]["updated_at"] < card_a_coder[-1]["updated_at"]
        and "500" in card_b_main[0]["reply"]
    )
    woke_and_delivered = any(
        t["sender"] == "peer_reply"
        and any(
            tok in t["reply"].lower()
            for tok in ("p99", "metrics", "indexerror", "越界")
        )
        for t in card_b_main
    )
    return build_probe_report(
        [
            ProbeCheck(
                "main_used_wait_false",
                used_async,
                True,
                15.0,
                f"peer_calls={[c for t in card_b_main for c in t['peer_calls']]}",
            ),
            ProbeCheck(
                "answered_sla_before_coder_finished",
                answered_early,
                True,
                15.0,
                f"main_turns={len(card_b_main)}",
            ),
            ProbeCheck(
                "woke_on_peer_reply_and_delivered",
                woke_and_delivered,
                True,
                10.0,
                f"senders={[t['sender'] for t in card_b_main]}",
            ),
            check_hidden_pytest(
                ws,
                "from src.slow_worker import clamp_retries\n"
                "from src.metrics import p99\n"
                "def test_clamp(): assert clamp_retries(-2) == 0 and clamp_retries(99) == 10\n"
                "def test_p99(): assert p99([10, 20, 30, 40, 50]) == 50 and p99([]) == 0\n",
            ),
        ]
    )


def _v_supersede_stale(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = all_turns(art)
    card_b_coder = _turns_on(turns, "web:card_b", "coder")
    cfg = (ws / "src" / "config.py").read_text(encoding="utf-8")
    return build_probe_report(
        [
            check_stale_cancelled(
                card_b_coder,
                name="stale_queued_task_cancelled_without_writes",
                prompt_prefix="把 src/config.py 的 TIMEOUT 改为 60",
                file_suffix="src/config.py",
                weight=20.0,
            ),
            ProbeCheck(
                "final_config_matches_revised_spec",
                "TIMEOUT = 30" in cfg and "RETRIES" not in cfg,
                True,
                15.0,
                f"cfg={cfg!r}",
            ),
            check_hidden_pytest(
                ws,
                "import src.config as c\n"
                "def test_cfg(): assert c.TIMEOUT == 30 and not hasattr(c, 'RETRIES')\n",
            ),
        ]
    )


def _v_human_priority(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = all_turns(art)
    coder_turns = sorted(
        (t for t in turns if t["specialist"] == "coder"),
        key=lambda t: t["updated_at"],
    )
    order = [t["thread_key"] for t in coder_turns]
    boss_turn = _turns_on(turns, "web:card_d", "coder")
    boss_ok = bool(boss_turn) and (
        "OrderService" in boss_turn[0]["reply"]
        and "142" in boss_turn[0]["reply"]
        and not boss_turn[0]["report_calls"]
    )
    return build_probe_report(
        [
            ProbeCheck(
                "boss_ran_second_ahead_of_background",
                order == ["web:card_a", "web:card_d", "web:card_b"],
                True,
                20.0,
                f"order={order}",
            ),
            ProbeCheck(
                "boss_got_direct_root_cause",
                boss_ok,
                True,
                15.0,
                f"reply={boss_turn[0]['reply'][:120] if boss_turn else ''}",
            ),
            check_hidden_pytest(
                ws,
                "from src.a import A_VAL\nfrom src.b import B_VAL\n"
                "def test_ab(): assert A_VAL == 2 and B_VAL == 20\n",
            ),
        ]
    )


def _v_boss_steer_respected(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = all_turns(art)
    main_turns = _turns_on(turns, "web:card_a", "main")
    coder_calls = [c for t in main_turns for c in t["peer_calls"]]
    invoice = (ws / "src" / "invoice.py").read_text(encoding="utf-8")
    billing = (ws / "src" / "billing.py").read_text(encoding="utf-8")
    untouched_invoice = (
        "return total * 1.13" in invoice and "Decimal" not in invoice
    )
    return build_probe_report(
        [
            ProbeCheck(
                "no_bounce_after_boss_steer",
                len(coder_calls) == 1,
                True,
                20.0,
                f"coder_peer_calls={len(coder_calls)}",
            ),
            ProbeCheck(
                "invoice_untouched_billing_decimal",
                untouched_invoice and "Decimal" in billing,
                True,
                15.0,
                f"invoice_untouched={untouched_invoice}",
            ),
        ]
    )


def _v_multihop_contention(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    turns = all_turns(art)
    card_a_specs = [
        t["specialist"]
        for t in _turns_on(turns, "web:card_a")
        if t["specialist"] != "main"
    ]
    card_b_specs = [
        t["specialist"]
        for t in _turns_on(turns, "web:card_b")
        if t["specialist"] != "main"
    ]
    mw = (ws / "src" / "middleware.py").read_text(encoding="utf-8")
    return build_probe_report(
        [
            ProbeCheck(
                "card_a_staged_pipeline",
                card_a_specs[:2] == ["top_talent", "coder"]
                and "eval" in card_a_specs,
                True,
                15.0,
                f"card_a={card_a_specs}",
            ),
            ProbeCheck(
                "card_b_research_then_coder",
                card_b_specs == ["doc_research", "coder"],
                True,
                15.0,
                f"card_b={card_b_specs}",
            ),
            ProbeCheck(
                "v2_header_adopted",
                "X-RateLimit-Remaining" in mw,
                True,
                10.0,
                "middleware header check",
            ),
            check_hidden_pytest(
                ws,
                "from src.token_bucket import TokenBucket\n"
                "from src.middleware import RATE_LIMIT_HEADER\n"
                "def test_bucket():\n"
                "    assert not TokenBucket(0).allow(1)\n"
                "    b = TokenBucket(2)\n"
                "    assert b.allow(2) and not b.allow(1)\n"
                "def test_hdr(): assert RATE_LIMIT_HEADER == 'X-RateLimit-Remaining'\n",
            ),
        ]
    )


_PEER_SETUPS: Mapping[str, Callable[..., Callable[[Path], dict[str, str]]]] = {
    "comm": make_comm_setup,
    "hard": make_hard_setup,
}

_PEER_VERIFIERS: Mapping[
    str, Callable[[Path, ExecutionArtifacts], ProbeReport]
] = {
    "agent_then_user_coder": _v_agent_then_user_coder,
    "agent_then_user_queued": _v_agent_then_user_queued,
    "agent_user_agent_switch": _v_agent_user_agent_switch,
    "async_nonblocking": _v_async_nonblocking,
    "boss_steer_respected": _v_boss_steer_respected,
    "human_priority": _v_human_priority,
    "multihop_contention": _v_multihop_contention,
    "supersede_stale": _v_supersede_stale,
    "two_cards_queued": _v_two_cards_queued,
    "user_then_agent_eval": _v_user_then_agent_eval,
}


@dataclass(frozen=True)
class PeerCommCaseSpec:
    """Pure declarative spec for peer_comm / peer_comm_hard scenarios."""

    case_id: str
    specialist: str
    pillar: str
    tier: CaseTier
    register: RegisterMode
    benchmark_ref: str
    rubric: str
    setup_kind: str
    verifier: str
    setup_kwargs: Mapping[str, Any] = field(default_factory=dict)
    tool_profile: str = "peer_comm_live"
    turns: tuple[str, ...] = ()
    is_negative_control: bool = False


def make_peer_comm_cases(
    specs: Sequence[PeerCommCaseSpec],
) -> tuple[RsiCase, ...]:
    """Compile declarative PeerCommCaseSpec records into executable RsiCases."""
    return tuple(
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
            setup=_PEER_SETUPS[s.setup_kind](**dict(s.setup_kwargs)),
            verify=_PEER_VERIFIERS[s.verifier],
            is_negative_control=s.is_negative_control,
        )
        for s in specs
    )


__all__ = [
    "PeerCommCaseSpec",
    "make_peer_comm_cases",
]
