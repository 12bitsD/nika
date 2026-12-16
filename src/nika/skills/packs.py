"""Declarative specialist pack loader (pack.toml + AGENTS.md + shared skills).

Spec / Ownership:
- Loads specialists/SYSTEM.md, specialists/_shared/COMPACTION.md, and each
  specialist's pack.toml + AGENTS.md, validating schema/version pins and
  tool allowlists. Static system prompt = SYSTEM.md + <name>/AGENTS.md.
- Fails closed with HarnessError on missing files, version drift, or unknown
  tool references before the scheduler accepts any traffic.
"""

from __future__ import annotations

import logging
import os
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from nextloop import HarnessError, LoopConfig, SkillRegistry

from nika.config import default_loop_output_reserve
from nika.contracts import (
    EXPECTED_EVENT_SCHEMA,
    EXPECTED_NEXTLOOP_API,
    SpecialistId,
    parse_specialist,
)
from nika.core.wish_mode import WISH_SPECIALIST
from nika.model_catalog import DEFAULT_CONTEXT_WINDOW

logger = logging.getLogger(__name__)

PACK_SCHEMA = "nika.specialist/v1"
_USER_PACK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_CUSTOM_FORBIDDEN_TOOLS = frozenset(
    {
        "message_peer",
        "consult_peer",
        "team_ctl",
        "tool_manage",
        "skill_manage",
        "session_ctl",
        "tool_admin",
        "skill_admin",
    }
)
DEFAULT_COMPACTION_PROMPT = (
    "Summarize the conversation so far, preserving durable facts, "
    "decisions, constraints, pending work, and exact identifiers "
    "needed to continue safely."
)
_LEGACY_COMPACTION_PROMPT = (
    "你负责将当前会话压缩为供下一轮模型直接接续的「任务状态快照」。\n"
    "只依据当前对话，不编造未发生的事实，不复制明文密钥。\n"
    "按中文短句输出：1. 目标与硬约束；2. 已验证进展与关键坐标；"
    "3. 待决事项与下一步；4. 按需恢复入口（空节省略）。"
)
_COMPACTION_PROFILE_ENV = "NIKA_COMPACTION_PROFILE"
_IMPROVED_COMPACTION_DEFAULTS: dict[str, Any] = {
    "compaction_soft_ratio": 0.60,
    "compaction_soft_min_tokens": 96_000,
    "compaction_keep_recent_turns": 2,
    "compaction_keep_recent_steps": 8,
    "compaction_ledger_enabled": True,
    "compaction_graceful_fallback": True,
    "compaction_max_retained_bytes": 131_072,
    "tool_result_fold_bytes": 4000,
    "tool_result_fold_keep_turns": 2,
    "tool_result_fold_interval_turns": 6,
    "tool_result_fold_keep_steps": 24,
    "tool_result_fold_min_savings_bytes": 24_576,
}
_LEGACY_COMPACTION_DEFAULTS: dict[str, Any] = {
    "compaction_soft_ratio": 0.0,
    "compaction_soft_min_tokens": 0,
    "compaction_keep_recent_turns": 0,
    "compaction_keep_recent_steps": 8,
    "compaction_ledger_enabled": False,
    "compaction_graceful_fallback": False,
    "compaction_max_retained_bytes": 0,
    "tool_result_fold_bytes": 0,
    "tool_result_fold_keep_turns": 2,
    "tool_result_fold_interval_turns": 4,
    "tool_result_fold_keep_steps": 16,
    "tool_result_fold_min_savings_bytes": 0,
}
_COMPACTION_INT_RANGES = (
    ("compaction_soft_min_tokens", 0),
    ("compaction_keep_recent_turns", 0),
    ("compaction_keep_recent_steps", 1),
    ("compaction_max_retained_bytes", 0),
    ("tool_result_fold_bytes", 0),
    ("tool_result_fold_keep_turns", 0),
    ("tool_result_fold_interval_turns", 1),
    ("tool_result_fold_keep_steps", 1),
    ("tool_result_fold_min_savings_bytes", 0),
)
_COMPACTION_BOOL_KEYS = (
    "compaction_ledger_enabled",
    "compaction_graceful_fallback",
)
_ALLOWED_LOOP_KEYS = frozenset(
    {
        "context_window",
        "output_reserve",
        "compaction_soft_ratio",
        *(name for name, _ in _COMPACTION_INT_RANGES),
        *_COMPACTION_BOOL_KEYS,
    }
)
_LEDGER_HEADING_MARK = "[Constraint ledger]"
_TASK_SUMMARY_MARK = "[Task summary]"
_LEDGER_PROMPT_BLOCK = (
    "严格按以下两个标题顺序输出（保留英文方括号标题，正文用简洁中文短句）：\n\n"
    "[Constraint ledger]\n"
    "「持久约束台账」：逐条列出用户硬约束、明确纠偏、安全红线与尚未失效的"
    "前置条件。仍生效的旧条目必须原样保留，不得改写、弱化或丢弃；"
    "仅在用户明确解除时移除。\n\n"
)
_SUMMARY_ONLY_HEADER = (
    "请只输出一个英文方括号标题 [Task summary]，不要输出其他标题，"
    "正文用简洁中文短句：\n\n"
)


def is_hidden_specialist(
    packs: Mapping[Any, SpecialistPack] | None, specialist: str
) -> bool:
    """Return True for built-in wish or any pack marked hidden = true."""
    if specialist == WISH_SPECIALIST:
        return True
    if packs:
        pack = packs.get(specialist)
        if pack is None:
            for key, val in packs.items():
                if str(key) == specialist:
                    pack = val
                    break
        return bool(pack is not None and pack.hidden)
    return False


@dataclass(frozen=True)
class SpecialistPack:
    specialist: SpecialistId | str
    tools: frozenset[str]
    skills: tuple[str, ...]
    loop_config: LoopConfig
    skill_registry: SkillRegistry | None = None
    hidden: bool = False


def _render_wiki_notes(text: str, wiki_repos: Sequence[str]) -> str:
    repos = tuple(dict.fromkeys(r.strip() for r in wiki_repos if r.strip()))
    if repos:
        mounted = "、".join(f"`{r}`" for r in repos)
        lookup = (
            f"项目文档和决策原文在本机挂载的 Git Wiki（当前挂载：{mounted}）；"
            "需要出处或细节时，用本轮可用的 Wiki 工具先定位页面，再读相关章节。"
        )
        receipt = "写 Wiki 有 `wiki_rev`、只读查 Wiki 有 `wiki/read`+出处行号"
    else:
        lookup = (
            "项目文档和决策原文请使用本轮实际可用的检索/读取工具"
            "（如 read/grep 等）查阅；当前未挂载 Git Wiki。"
        )
        receipt = "文档查证有 `read`/`grep` 工具回执与出处行号"
    return text.replace("{{WIKI_LOOKUP_NOTE}}", lookup).replace(
        "{{WIKI_RECEIPT_NOTE}}", receipt
    )


def _load_shared_texts(
    root: Path, *, wiki_repos: Sequence[str] = ()
) -> tuple[str, str]:
    system_path = root / "SYSTEM.md"
    if not system_path.is_file():
        raise HarnessError(f"Missing shared system prompt: {system_path}")
    if _compaction_profile() == "legacy":
        compaction = _LEGACY_COMPACTION_PROMPT
    else:
        compaction_path = root / "_shared" / "COMPACTION.md"
        compaction = (
            compaction_path.read_text(encoding="utf-8").strip()
            if compaction_path.is_file()
            else ""
        ) or DEFAULT_COMPACTION_PROMPT
    system_prompt = _render_wiki_notes(
        system_path.read_text(encoding="utf-8").strip(), wiki_repos
    )
    return system_prompt, compaction


def _loop_int(value: Any, name: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise HarnessError(f"loop.{name} must be an integer")
    if value < minimum:
        raise HarnessError(f"loop.{name} must be at least {minimum}")
    return int(value)


def _loop_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise HarnessError(f"loop.{name} must be a boolean")
    return value


def _loop_ratio(value: Any, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0.0 <= value <= 1.0
    ):
        raise HarnessError(f"loop.{name} must be a number between 0 and 1")
    return float(value)


def _compaction_profile() -> str:
    profile = (
        os.environ.get(_COMPACTION_PROFILE_ENV, "improved").strip().lower()
    )
    if profile in ("", "improved"):
        return "improved"
    if profile == "legacy":
        return "legacy"
    raise HarnessError(
        f"{_COMPACTION_PROFILE_ENV} must be 'improved' or 'legacy'"
    )


def _compaction_profile_defaults() -> dict[str, Any]:
    if _compaction_profile() == "legacy":
        return dict(_LEGACY_COMPACTION_DEFAULTS)
    return dict(_IMPROVED_COMPACTION_DEFAULTS)


def _align_compaction_prompt(prompt: str, *, ledger_enabled: bool) -> str:
    """Match [Constraint ledger] instructions to the effective ledger flag."""
    if _LEDGER_HEADING_MARK not in prompt:
        return prompt
    head, _, rest = prompt.partition(_LEDGER_HEADING_MARK)
    _, _, summary_body = rest.partition(_TASK_SUMMARY_MARK)
    summary_body = summary_body.strip()
    if ledger_enabled:
        return (
            head.rstrip()
            + "\n\n"
            + _LEDGER_PROMPT_BLOCK
            + (f"{_TASK_SUMMARY_MARK}\n{summary_body}")
        )
    return head.rstrip() + "\n\n" + _SUMMARY_ONLY_HEADER + summary_body


def _build_loop_config(
    raw: Mapping[str, Any], full_prompt: str, compaction_prompt: str
) -> LoopConfig:
    raw_loop = raw.get("loop", {})
    if raw_loop is None:
        raw_loop = {}
    if not isinstance(raw_loop, Mapping):
        raise HarnessError("pack loop config must be a table")
    loop_raw = dict(raw_loop)
    loop_raw.pop("max_steps", None)  # Legacy unbounded-loop key: ignored.
    unknown = sorted(set(loop_raw) - _ALLOWED_LOOP_KEYS)
    if unknown:
        raise HarnessError(f"Unknown [loop] config keys: {', '.join(unknown)}")
    context_window = _loop_int(
        loop_raw.get("context_window", DEFAULT_CONTEXT_WINDOW),
        "context_window",
        1,
    )
    if "output_reserve" in loop_raw:
        output_reserve = _loop_int(
            loop_raw.get("output_reserve"), "output_reserve", 0
        )
        if output_reserve >= context_window:
            raise HarnessError(
                "loop.output_reserve must be below context_window"
            )
    else:
        output_reserve = default_loop_output_reserve(context_window)
    defaults = _compaction_profile_defaults()
    compaction_values: dict[str, Any] = {
        "compaction_soft_ratio": _loop_ratio(
            loop_raw.get(
                "compaction_soft_ratio", defaults["compaction_soft_ratio"]
            ),
            "compaction_soft_ratio",
        ),
    }
    for name, minimum in _COMPACTION_INT_RANGES:
        compaction_values[name] = _loop_int(
            loop_raw.get(name, defaults[name]), name, minimum
        )
    for name in _COMPACTION_BOOL_KEYS:
        compaction_values[name] = _loop_bool(
            loop_raw.get(name, defaults[name]), name
        )
    effective_prompt = _align_compaction_prompt(
        compaction_prompt,
        ledger_enabled=compaction_values["compaction_ledger_enabled"],
    )
    return LoopConfig(
        system_prompt=full_prompt,
        compaction_prompt=effective_prompt,
        context_window=context_window,
        output_reserve=output_reserve,
        max_steps=None,
        # Keep compaction from spending the remaining output budget on hidden
        # reasoning instead of [Task summary]. `thinking.type=disabled` turns
        # thinking off on coding-model-pro / kimi-k3.1 (OpenAI-compatible);
        # `reasoning_effort=low` caps reasoning on models that ignore `thinking`.
        compaction_parameters={
            "thinking": {"type": "disabled"},
            "reasoning_effort": "low",
        },
        **compaction_values,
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
    role_sp = _role_system_prompt(system_prompt, tools)
    return SpecialistPack(
        specialist=specialist,
        tools=tools,
        skills=tuple(str(s) for s in raw.get("skills", [])),
        loop_config=_build_loop_config(
            raw, f"{role_sp}\n\n{agents_prompt}", compaction_prompt
        ),
        hidden=raw_hidden,
    )


_KB_SEARCH_GUIDANCE = (
    "- **先跨源检索再精读**：需要查证过往约定、用户偏好、项目事实、配置/排障记录"
    '或不确定该用哪个技能时，先用 `wiki(action="search", scope="all", query=...)` '
    "跨 Wiki/Memory/Skill 检索（字面行号保底 + 中文/语义匹配），再按返回的 `路径:行号` "
    "用 `read` 或 `skill_view` 精读，避免盲目用 `bash grep` 猜词。"
)


def _role_system_prompt(system_prompt: str, tools: frozenset[str]) -> str:
    has_wiki = "wiki" in tools
    if "{{WIKI_LOOKUP_NOTE}}" in system_prompt:
        lookup = (
            "项目文档和决策原文在本机挂载的 Git Wiki；需要出处或细节时，"
            "用 wiki 工具先定位页面，再读相关章节。"
            if has_wiki
            else "项目文档和决策原文请使用本轮实际可用的检索/读取工具查阅。"
        )
        system_prompt = system_prompt.replace("{{WIKI_LOOKUP_NOTE}}", lookup)
    if has_wiki and 'wiki(action="search"' not in system_prompt:
        return f"{system_prompt}\n{_KB_SEARCH_GUIDANCE}"
    return system_prompt


def _build_pack_skills(
    shared_skills_dir: Path | None, pack: SpecialistPack
) -> SkillRegistry | None:
    if shared_skills_dir is None or not pack.skills:
        return None
    base = shared_skills_dir.expanduser().resolve()
    skill_dirs = [base / name for name in pack.skills]
    allowed = tuple(pack.tools | {"skill_view", "read_tool_result"})
    return SkillRegistry(skill_dirs, available_tools=allowed)


def _is_plain_pack_dir(entry: Path) -> bool:
    return (
        not entry.is_symlink()
        and entry.is_dir()
        and not (entry / "pack.toml").is_symlink()
        and not (entry / "AGENTS.md").is_symlink()
    )


def strip_custom_specialist_tools(
    specialist: SpecialistId | str, tools: frozenset[str]
) -> frozenset[str]:
    """Remove orchestration/admin tools from non-main custom user roles."""
    if isinstance(specialist, SpecialistId) or (
        str(specialist) in {s.value for s in SpecialistId}
    ):
        return tools
    stripped = sorted(tools & _CUSTOM_FORBIDDEN_TOOLS)
    if not stripped:
        return tools
    logger.warning(
        "Stripping admin/orchestration tools from user specialist %s: %s",
        specialist,
        ", ".join(stripped),
    )
    return frozenset(tools - _CUSTOM_FORBIDDEN_TOOLS)


def _load_user_packs(
    home_dir: Path,
    system_prompt: str,
    compaction_prompt: str,
    available: frozenset[str],
    builtin_names: frozenset[str],
) -> dict[str, SpecialistPack]:
    """Load user packs from <home_dir>/specialists; skip malformed entries."""
    user_root = home_dir.expanduser() / "specialists"
    if user_root.is_symlink() or not user_root.is_dir():
        return {}
    found: dict[str, SpecialistPack] = {}
    for entry in sorted(user_root.iterdir()):
        name = entry.name
        if name.startswith(("_", ".")) or not _USER_PACK_NAME_RE.fullmatch(
            name
        ):
            continue
        if name in builtin_names or name == WISH_SPECIALIST:
            logger.warning(
                "Ignoring user specialist %s: built-in packs cannot be overridden",
                name,
            )
            continue
        if not _is_plain_pack_dir(entry):
            logger.warning("Skipping symlinked user specialist pack: %s", entry)
            continue
        if not (entry / "pack.toml").is_file():
            continue
        try:
            parsed = _parse_single_pack(
                entry, system_prompt, compaction_prompt, available
            )
        except (HarnessError, OSError, ValueError) as exc:
            logger.warning("Skipping invalid user specialist %s: %s", name, exc)
            continue
        cleaned = replace(
            parsed,
            tools=strip_custom_specialist_tools(
                parsed.specialist, parsed.tools
            ),
        )
        found[str(cleaned.specialist)] = cleaned
    return found


def load_specialist_packs(
    specialists_root: Path,
    *,
    available_tools: Sequence[str],
    shared_skills_dir: Path | None = None,
    home_dir: Path | None = None,
    wiki_repos: Sequence[str] = (),
) -> dict[Any, SpecialistPack]:
    root = specialists_root.expanduser().resolve()
    system_prompt, compaction = _load_shared_texts(root, wiki_repos=wiki_repos)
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
    if home_dir is not None:
        builtin_names = frozenset(str(p.specialist) for p in packs.values())
        for name, user_pack in _load_user_packs(
            home_dir, system_prompt, compaction, available, builtin_names
        ).items():
            reg = _build_pack_skills(shared_skills_dir, user_pack)
            packs[name] = replace(user_pack, skill_registry=reg)
    if not packs:
        raise HarnessError(f"No specialist packs found in {root}")
    return packs
