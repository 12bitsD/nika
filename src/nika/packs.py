"""Declarative specialist pack loader (pack.toml + AGENTS.md + shared skills).

Spec / Ownership:
- Loads specialists/SYSTEM.md, specialists/_shared/COMPACTION.md, and each
  specialist's pack.toml + AGENTS.md, validating schema/version pins and
  tool allowlists. Static system prompt = SYSTEM.md + <name>/AGENTS.md.
- Fails closed with HarnessError on missing files, version drift, or unknown
  tool references before the scheduler accepts any traffic.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from nextloop import HarnessError, LoopConfig, SkillRegistry

from .contracts import (
    EXPECTED_EVENT_SCHEMA,
    EXPECTED_NEXTLOOP_API,
    SpecialistId,
    parse_specialist,
)
from .model_catalog import DEFAULT_CONTEXT_WINDOW

PACK_SCHEMA = "nika.specialist/v1"
DEFAULT_COMPACTION_PROMPT = (
    "Summarize the conversation so far, preserving durable facts, "
    "decisions, constraints, pending work, and exact identifiers "
    "needed to continue safely."
)


@dataclass(frozen=True)
class SpecialistPack:
    specialist: SpecialistId | str
    tools: frozenset[str]
    skills: tuple[str, ...]
    loop_config: LoopConfig
    skill_registry: SkillRegistry | None = None
    hidden: bool = False


def _load_shared_texts(root: Path) -> tuple[str, str]:
    system_path = root / "SYSTEM.md"
    if not system_path.is_file():
        raise HarnessError(f"Missing shared system prompt: {system_path}")
    compaction_path = root / "_shared" / "COMPACTION.md"
    compaction = (
        compaction_path.read_text(encoding="utf-8").strip()
        if compaction_path.is_file()
        else ""
    ) or DEFAULT_COMPACTION_PROMPT
    return system_path.read_text(encoding="utf-8").strip(), compaction


def _loop_int(value: Any, name: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise HarnessError(f"loop.{name} must be an integer")
    if value < minimum:
        raise HarnessError(f"loop.{name} must be at least {minimum}")
    return int(value)


def _build_loop_config(
    raw: Mapping[str, Any], full_prompt: str, compaction_prompt: str
) -> LoopConfig:
    raw_loop = raw.get("loop", {})
    if raw_loop is None:
        raw_loop = {}
    if not isinstance(raw_loop, Mapping):
        raise HarnessError("pack loop config must be a table")
    loop_raw = dict(raw_loop)
    context_window = _loop_int(
        loop_raw.get("context_window", DEFAULT_CONTEXT_WINDOW),
        "context_window",
        1,
    )
    output_reserve = _loop_int(
        loop_raw.get("output_reserve", 4_096), "output_reserve", 0
    )
    if output_reserve >= context_window:
        raise HarnessError("loop.output_reserve must be below context_window")
    return LoopConfig(
        system_prompt=full_prompt,
        compaction_prompt=compaction_prompt,
        context_window=context_window,
        output_reserve=output_reserve,
        max_steps=None,
    )


def _parse_single_pack(
    pack_dir: Path,
    system_prompt: str,
    compaction_prompt: str,
    available: frozenset[str],
) -> SpecialistPack:
    toml_path = pack_dir / "pack.toml"
    agents_path = pack_dir / "AGENTS.md"
    if not toml_path.is_file() or not agents_path.is_file():
        raise HarnessError(f"Incomplete specialist pack in {pack_dir}")
    with toml_path.open("rb") as fp:
        raw: dict[str, Any] = tomllib.load(fp)
    if raw.get("schema") != PACK_SCHEMA:
        raise HarnessError(f"{toml_path}: expected schema '{PACK_SCHEMA}'")
    if raw.get("min_nextloop") != EXPECTED_NEXTLOOP_API:
        raise HarnessError(f"{toml_path}: min_nextloop mismatch")
    if raw.get("event_schema") != EXPECTED_EVENT_SCHEMA:
        raise HarnessError(f"{toml_path}: event_schema mismatch")
    specialist = parse_specialist(str(raw["name"]))
    if str(specialist) != pack_dir.name:
        raise HarnessError(f"{toml_path}: name does not match directory")
    tools = frozenset(str(t) for t in raw.get("tools", []))
    missing = sorted(tools - available - {"skill_view", "read_tool_result"})
    if missing:
        raise HarnessError(
            f"{toml_path}: unknown tools in allowlist: {', '.join(missing)}"
        )
    raw_hidden = raw.get("hidden", False)
    if not isinstance(raw_hidden, bool):
        raise HarnessError(f"{toml_path}: hidden must be a boolean")
    agents_prompt = agents_path.read_text(encoding="utf-8").strip()
    return SpecialistPack(
        specialist=specialist,
        tools=tools,
        skills=tuple(str(s) for s in raw.get("skills", [])),
        loop_config=_build_loop_config(
            raw, f"{system_prompt}\n\n{agents_prompt}", compaction_prompt
        ),
        hidden=raw_hidden,
    )


def _build_pack_skills(
    shared_skills_dir: Path | None, pack: SpecialistPack
) -> SkillRegistry | None:
    if shared_skills_dir is None or not pack.skills:
        return None
    base = shared_skills_dir.expanduser().resolve()
    skill_dirs = [base / name for name in pack.skills]
    allowed = tuple(pack.tools | {"skill_view", "read_tool_result"})
    return SkillRegistry(skill_dirs, available_tools=allowed)


def load_specialist_packs(
    specialists_root: Path,
    *,
    available_tools: Sequence[str],
    shared_skills_dir: Path | None = None,
) -> dict[Any, SpecialistPack]:
    root = specialists_root.expanduser().resolve()
    system_prompt, compaction = _load_shared_texts(root)
    available = frozenset(available_tools)
    subdirs = [
        p
        for p in sorted(root.iterdir())
        if p.is_dir() and not p.name.startswith("_")
    ]
    packs: dict[Any, SpecialistPack] = {}
    for subdir in subdirs:
        parsed = _parse_single_pack(
            subdir, system_prompt, compaction, available
        )
        reg = _build_pack_skills(shared_skills_dir, parsed)
        packs[parsed.specialist] = replace(parsed, skill_registry=reg)
    if not packs:
        raise HarnessError(f"No specialist packs found in {root}")
    return packs
