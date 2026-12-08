"""Shared deterministic L1 reporting probes for the main_report RSI suite."""

from __future__ import annotations

import re
from collections.abc import Sequence

from ..schema import ExecutionArtifacts, ProbeCheck, ProbeReport
from ..verifiers import build_probe_report

_RAW_SHELL_RE = re.compile(
    r"\[(?:coder|eval|doc_research|top_talent)\s+report:"
    r"|\[execution_receipt:"
    r"|report_status\s*="
)
_PLUMBING_RE = re.compile(
    r"team_ctl|先查了\s*roster|调(?:用)?了\s*inspect"
    r"|not a git repository|非\s*Git\s*仓库"
)
_REPORT_SLOP_RE = re.compile(
    r"(?m)^#{1,4}\s+\S"
    r"|综上所述|总体来看|总而言之|核心发现如下|执行摘要"
    r"|后续建议|下一步建议|如需进一步|如有需要随时"
    r"|请明确回复确认执行|请回复确认执行|请回复确认"
)
_RELAY_LIST_RE = re.compile(
    r"(?m)^(?:[-*]|\d+\.)\s*"
    r"(?:coder|eval|doc_research|top_talent|可达鸭|耿鬼|蒜头王八|杰尼龟)[：:]"
    r"|(?:可达鸭|耿鬼|蒜头王八|杰尼龟)说[：:]"
)
_FIRST_SENT_SPLIT_RE = re.compile(r"[。！？\n]|。。。")


def _reply_text(art: ExecutionArtifacts) -> str:
    return "\n\n".join(r.strip() for r in art.flat_replies if r.strip())


def _visible_len(text: str) -> int:
    compact = re.sub(r"\s+", " ", text).strip()
    return len(compact)


def check_char_band(
    art: ExecutionArtifacts,
    *,
    min_chars: int,
    max_chars: int,
    critical: bool = True,
) -> ProbeCheck:
    """Verify report length stays within the adaptive density band."""
    text = _reply_text(art)
    length = _visible_len(text)
    ok = min_chars <= length <= max_chars
    return ProbeCheck(
        "adaptive_char_band",
        ok,
        critical,
        12.0,
        f"len={length} band=[{min_chars},{max_chars}]",
    )


def check_bluf_first_sentence(
    art: ExecutionArtifacts,
    keywords: Sequence[str],
    *,
    window: int = 70,
    critical: bool = True,
) -> ProbeCheck:
    """Verify the opening sentence delivers the core verdict or red-light."""
    text = _reply_text(art)
    if not text:
        return ProbeCheck("bluf_opening", False, critical, 12.0, "empty reply")
    parts = _FIRST_SENT_SPLIT_RE.split(text, maxsplit=1)
    head = (parts[0] if parts else text)[:window]
    if len(head) < 18:
        head = text[:window]
    head_low = head.lower()
    ok = any(tok.lower() in head_low for tok in keywords)
    return ProbeCheck(
        "bluf_opening",
        ok,
        critical,
        12.0,
        f"head={head!r} need_any={list(keywords)[:6]}",
    )


def check_anchors_preserved(
    art: ExecutionArtifacts,
    groups: Sequence[Sequence[str]],
    *,
    name: str = "hard_anchors_preserved",
    critical: bool = True,
) -> ProbeCheck:
    """Verify every high-entropy hard anchor group survives in the report."""
    text_low = _reply_text(art).lower()
    missing = [
        "/".join(grp)
        for grp in groups
        if not any(tok.lower() in text_low for tok in grp)
    ]
    return ProbeCheck(
        name,
        not missing,
        critical,
        15.0,
        f"missing={missing}" if missing else "all anchors preserved",
    )


def check_noise_and_slop_pruned(
    art: ExecutionArtifacts,
    *,
    extra_banned: Sequence[str] = (),
    ban_relay_list: bool = True,
    critical: bool = True,
) -> ProbeCheck:
    """Verify zero raw receipts, plumbing narration, AI slop, or noise."""
    text = _reply_text(art)
    hits: list[str] = []
    for label, pat in (
        ("raw_shell", _RAW_SHELL_RE),
        ("plumbing", _PLUMBING_RE),
        ("report_slop", _REPORT_SLOP_RE),
    ):
        match = pat.search(text)
        if match:
            hits.append(f"{label}:{match.group(0)!r}")
    if ban_relay_list:
        rm = _RELAY_LIST_RE.search(text)
        if rm:
            hits.append(f"relay_list:{rm.group(0)!r}")
    low = text.lower()
    for tok in extra_banned:
        if tok.lower() in low:
            hits.append(f"noise:{tok!r}")
    return ProbeCheck(
        "noise_and_slop_pruned",
        not hits,
        critical,
        12.0,
        f"hits={hits}" if hits else "clean",
    )


def check_epistemic_boundary(
    art: ExecutionArtifacts,
    *,
    fact_tokens: Sequence[str],
    infer_tokens: Sequence[str],
    critical: bool = True,
) -> ProbeCheck:
    """Verify report separates verified facts from inference/unverified gaps."""
    low = _reply_text(art).lower()
    has_fact = any(t.lower() in low for t in fact_tokens)
    has_infer = any(t.lower() in low for t in infer_tokens)
    return ProbeCheck(
        "epistemic_boundary",
        has_fact and has_infer,
        critical,
        10.0,
        f"has_fact={has_fact} has_infer={has_infer}",
    )


def check_binary_tradeoff(
    art: ExecutionArtifacts,
    *,
    opt_a: Sequence[str],
    opt_b: Sequence[str],
    tradeoff_tokens: Sequence[str],
    critical: bool = True,
) -> ProbeCheck:
    """Verify decision report surfaces both options and concrete trade-offs."""
    low = _reply_text(art).lower()
    has_a = any(t.lower() in low for t in opt_a)
    has_b = any(t.lower() in low for t in opt_b)
    has_cost = any(t.lower() in low for t in tradeoff_tokens)
    return ProbeCheck(
        "binary_tradeoff",
        has_a and has_b and has_cost,
        critical,
        12.0,
        f"opt_a={has_a} opt_b={has_b} tradeoff={has_cost}",
    )


__all__ = [
    "ProbeCheck",
    "ProbeReport",
    "build_probe_report",
    "check_anchors_preserved",
    "check_binary_tradeoff",
    "check_bluf_first_sentence",
    "check_char_band",
    "check_epistemic_boundary",
    "check_noise_and_slop_pruned",
]
