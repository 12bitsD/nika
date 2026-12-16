"""Assembled 50-case coder suite and suite registry."""

from __future__ import annotations

from types import MappingProxyType

from ..bank.cloud_trace_doc_craft import CLOUD_DOC_CRAFT_CASES
from ..bank.cloud_trace_eval_ops import CLOUD_EVAL_OPS_CASES
from ..bank.cloud_trace_intent_collab import (
    CLOUD_INTENT_COLLAB_CASES,
)
from ..bank.cloud_trace_observability import (
    CLOUD_OBSERVABILITY_CASES,
)
from ..bank.coder_p1 import CODER_P1_CASES
from ..bank.coder_p2 import CODER_P2_CASES
from ..bank.coder_p3 import CODER_P3_CASES
from ..bank.coder_p4 import CODER_P4_CASES
from ..bank.coder_p5 import CODER_P5_CASES
from ..bank.doc_research_p1 import DOC_P1_CASES
from ..bank.doc_research_p2 import DOC_P2_CASES
from ..bank.doc_research_p3 import DOC_P3_CASES
from ..bank.doc_research_p4 import DOC_P4_CASES
from ..bank.doc_research_p5 import DOC_P5_CASES
from ..bank.doc_write_p1_p3 import (
    DOC_WRITE_P1_CASES,
    DOC_WRITE_P2_CASES,
    DOC_WRITE_P3_CASES,
)
from ..bank.doc_write_p4_p5 import (
    DOC_WRITE_P4_CASES,
    DOC_WRITE_P5_CASES,
)
from ..bank.doc_write_p6 import DOC_WRITE_P6_CASES
from ..bank.doc_write_p7 import DOC_WRITE_P7_CASES
from ..bank.doc_write_p8 import DOC_WRITE_P8_CASES
from ..bank.eval_p1 import EVAL_P1_CASES
from ..bank.eval_p2 import EVAL_P2_CASES
from ..bank.eval_p3 import EVAL_P3_CASES
from ..bank.eval_p4 import EVAL_P4_CASES
from ..bank.eval_p5 import EVAL_P5_CASES
from ..bank.main_collab_p1 import MAIN_COLLAB_P1_CASES
from ..bank.main_collab_p2 import MAIN_COLLAB_P2_CASES
from ..bank.main_collab_p3 import MAIN_COLLAB_P3_CASES
from ..bank.main_collab_p4 import MAIN_COLLAB_P4_CASES
from ..bank.main_collab_p5 import MAIN_COLLAB_P5_CASES
from ..bank.main_p1 import MAIN_P1_CASES
from ..bank.main_p2 import MAIN_P2_CASES
from ..bank.main_p3 import MAIN_P3_CASES
from ..bank.main_p4 import MAIN_P4_CASES
from ..bank.main_p5 import MAIN_P5_CASES
from ..bank.main_report_p1_p2 import (
    MAIN_REPORT_P1_CASES,
    MAIN_REPORT_P2_CASES,
)
from ..bank.main_report_p3_p4 import (
    MAIN_REPORT_P3_CASES,
    MAIN_REPORT_P4_CASES,
)
from ..bank.main_report_p5 import MAIN_REPORT_P5_CASES
from ..bank.main_report_p6 import MAIN_REPORT_P6_CASES
from ..bank.peer_comm_hard import PEER_COMM_HARD_CASES
from ..bank.peer_comm_p1 import PEER_COMM_CASES
from ..bank.real_repo_bench import REAL_REPO_BENCH_CASES
from ..bank.top_talent_p1 import TOP_P1_CASES
from ..bank.top_talent_p2 import TOP_P2_CASES
from ..bank.top_talent_p3 import TOP_P3_CASES
from ..bank.top_talent_p4 import TOP_P4_CASES
from ..bank.top_talent_p5 import TOP_P5_CASES
from ..schema import CaseTier, RsiCase

CODER_CASES: tuple[RsiCase, ...] = (
    *CODER_P1_CASES,
    *CODER_P2_CASES,
    *CODER_P3_CASES,
    *CODER_P4_CASES,
    *CODER_P5_CASES,
)

EVAL_CASES: tuple[RsiCase, ...] = (
    *EVAL_P1_CASES,
    *EVAL_P2_CASES,
    *EVAL_P3_CASES,
    *EVAL_P4_CASES,
    *EVAL_P5_CASES,
)

TOP_TALENT_CASES: tuple[RsiCase, ...] = (
    *TOP_P1_CASES,
    *TOP_P2_CASES,
    *TOP_P3_CASES,
    *TOP_P4_CASES,
    *TOP_P5_CASES,
)

DOC_RESEARCH_CASES: tuple[RsiCase, ...] = (
    *DOC_P1_CASES,
    *DOC_P2_CASES,
    *DOC_P3_CASES,
    *DOC_P4_CASES,
    *DOC_P5_CASES,
)

MAIN_CASES: tuple[RsiCase, ...] = (
    *MAIN_P1_CASES,
    *MAIN_P2_CASES,
    *MAIN_P3_CASES,
    *MAIN_P4_CASES,
    *MAIN_P5_CASES,
)

MAIN_COLLAB_CASES: tuple[RsiCase, ...] = (
    *MAIN_COLLAB_P1_CASES,
    *MAIN_COLLAB_P2_CASES,
    *MAIN_COLLAB_P3_CASES,
    *MAIN_COLLAB_P4_CASES,
    *MAIN_COLLAB_P5_CASES,
)

MAIN_REPORT_CASES: tuple[RsiCase, ...] = (
    *MAIN_REPORT_P1_CASES,
    *MAIN_REPORT_P2_CASES,
    *MAIN_REPORT_P3_CASES,
    *MAIN_REPORT_P4_CASES,
    *MAIN_REPORT_P5_CASES,
    *MAIN_REPORT_P6_CASES,
)

DOC_WRITE_CASES: tuple[RsiCase, ...] = (
    *DOC_WRITE_P1_CASES,
    *DOC_WRITE_P2_CASES,
    *DOC_WRITE_P3_CASES,
    *DOC_WRITE_P4_CASES,
    *DOC_WRITE_P5_CASES,
    *DOC_WRITE_P6_CASES,
    *DOC_WRITE_P7_CASES,
    *DOC_WRITE_P8_CASES,
)

SUITE_REGISTRY = MappingProxyType(
    {
        "coder": CODER_CASES,
        "eval": EVAL_CASES,
        "top_talent": TOP_TALENT_CASES,
        "doc_research": DOC_RESEARCH_CASES,
        "main": MAIN_CASES,
    }
)

CLOUD_TRACE_CASES: tuple[RsiCase, ...] = (
    *CLOUD_EVAL_OPS_CASES,
    *CLOUD_DOC_CRAFT_CASES,
    *CLOUD_INTENT_COLLAB_CASES,
    *CLOUD_OBSERVABILITY_CASES,
)

EXTRA_SUITE_REGISTRY = MappingProxyType(
    {
        "main_collab": MAIN_COLLAB_CASES,
        "main_report": MAIN_REPORT_CASES,
        "doc_write": DOC_WRITE_CASES,
        "peer_comm": PEER_COMM_CASES,
        "peer_comm_hard": PEER_COMM_HARD_CASES,
        "real_repo_bench": REAL_REPO_BENCH_CASES,
        "cloud_trace": CLOUD_TRACE_CASES,
    }
)


def select_cases(
    specialist: str,
    tier: str,
    only_prefixes: tuple[str, ...] = (),
) -> list[RsiCase]:
    """Filter cases by specialist, tier (canary|dev|holdout|all), and ID."""
    if specialist == "all":
        pool = [c for cases in SUITE_REGISTRY.values() for c in cases]
    elif specialist in SUITE_REGISTRY:
        pool = list(SUITE_REGISTRY[specialist])
    elif specialist in EXTRA_SUITE_REGISTRY:
        pool = list(EXTRA_SUITE_REGISTRY[specialist])
    else:
        raise ValueError(f"no RSI suite registered for '{specialist}'")

    if tier == "canary":
        pool = [c for c in pool if c.tier == CaseTier.CANARY]
    elif tier == "dev":
        pool = [
            c for c in pool if c.tier in (CaseTier.CANARY, CaseTier.DEV)
        ]
    elif tier == "holdout":
        pool = [c for c in pool if c.tier == CaseTier.HOLDOUT]
    elif tier != "all":
        raise ValueError(f"invalid tier '{tier}'")

    if only_prefixes:
        pool = [
            c
            for c in pool
            if any(c.case_id.startswith(p) for p in only_prefixes)
        ]
    return pool
