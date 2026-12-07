"""Core data contracts for specialist-capability RSI evaluation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


class CaseTier(StrEnum):
    """Stratified execution tier for cost-controlled RSI loops."""

    CANARY = "canary"
    DEV = "dev"
    HOLDOUT = "holdout"


class RegisterMode(StrEnum):
    """Expected communication register for a scenario."""

    REFLEX = "reflex"
    CRAFT = "craft"


@dataclass(frozen=True)
class ProbeCheck:
    """One deterministic zero-LLM verification check."""

    name: str
    passed: bool
    critical: bool
    weight: float
    detail: str


@dataclass(frozen=True)
class ProbeReport:
    """Aggregated deterministic verification result (Layer 1, 45 pts)."""

    checks: tuple[ProbeCheck, ...]
    hard_gate_passed: bool
    points_45: float
    summary: str


@dataclass(frozen=True)
class CraftVerdict:
    """Specialist-specific 4-axis craft judge verdict (Layer 2, 35 pts)."""

    axes: dict[str, int]
    bottleneck_5: float
    points_35: float
    note: str


@dataclass(frozen=True)
class RegisterVerdict:
    """Register-aware signal density check (Layer 3a, 10 pts)."""

    points_10: float
    fingerprints: dict[str, list[str]]
    clean: bool
    note: str


@dataclass(frozen=True)
class DuelVerdict:
    """Position-swapped blind pairwise duel verdict (Layer 3b, 10 pts)."""

    points_10: float
    ab_winner: str
    ba_winner: str
    reason: str


@dataclass(frozen=True)
class ExecutionArtifacts:
    """Captured runtime outputs from executing one scenario."""

    turns: tuple[dict[str, Any], ...]
    flat_replies: tuple[str, ...]
    tool_trace: tuple[str, ...]
    reports: tuple[dict[str, str], ...]
    dispatch_calls: tuple[dict[str, Any], ...]
    consult_calls: tuple[dict[str, Any], ...]
    setup_meta: dict[str, str] = field(default_factory=dict)


SetupFn = Callable[[Path], dict[str, str]]
VerifyFn = Callable[[Path, ExecutionArtifacts], ProbeReport]


@dataclass(frozen=True)
class RsiCase:
    """Declarative specification for one specialist capability scenario."""

    case_id: str
    specialist: str
    pillar: str
    tier: CaseTier
    register: RegisterMode
    benchmark_ref: str
    turns: tuple[str, ...]
    rubric: str
    tool_profile: str
    setup: SetupFn
    verify: VerifyFn
    is_negative_control: bool = False
