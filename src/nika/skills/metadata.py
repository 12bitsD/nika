"""Lightweight SKILL.md frontmatter parsing and draft metadata enrichment.

Pure functions only (no routing, retrieval, or dispatch logic). Used by Skill
proposal drafting so newly distilled skills carry explicit ``triggers`` /
``scenes`` / ``when_not`` hints in their frontmatter.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

_META_LIST_FIELDS = (
    "triggers",
    "when_not",
    "overrides",
    "aliases",
    "workspaces",
    "scenes",
)
_ZH_STOPWORDS = frozenset(
    {
        "一个",
        "这个",
        "那个",
        "怎么",
        "怎样",
        "如何",
        "什么",
        "一下",
        "里的",
        "进行",
        "相关",
        "所有",
        "需要",
        "可以",
        "应该",
        "不要",
        "没有",
        "如果",
        "以及",
        "根据",
        "通过",
        "用于",
        "用来",
        "支持",
        "使用",
        "提供",
    }
)
_COURSE_TERMS = (
    "复习",
    "讲义",
    "课程",
    "期末",
    "期中",
    "考点",
    "考纲",
    "备考",
    "例题",
    "教学",
    "课件",
    "slides",
    "lecture",
    "exam",
    "cheatsheet",
    "study",
    "公式拆解",
)
_SCENE_CUES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("course", _COURSE_TERMS),
    (
        "coding",
        (
            "修复",
            "重构",
            "代码",
            "报错",
            "bug",
            "pytest",
            "commit",
            "单测",
            "仓库",
        ),
    ),
    (
        "frontend",
        (
            "前端",
            "界面",
            "页面",
            "看板",
            "排版",
            "视觉",
            "交互",
            "css",
            "dashboard",
        ),
    ),
    ("feishu", ("飞书", "云文档", "多维表格", "在线表格", "lark")),
    ("wiki", ("wiki", "知识库", "百科")),
    ("media", ("动图", "gif", "表情包", "动画", "录屏")),
)


@dataclass(frozen=True)
class SkillMetadata:
    """Parsed SKILL.md frontmatter fields."""

    name: str
    description: str = ""
    triggers: tuple[str, ...] = ()
    when_not: tuple[str, ...] = ()
    overrides: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    workspaces: tuple[str, ...] = ()
    scenes: tuple[str, ...] = ()
    core: bool = False
    origin: str = "user"
    visibility: str = "shareable"


def _clean_scalar(raw: str) -> str:
    return raw.strip().strip("'").strip('"').strip()


def _split_inline_list(raw: str) -> list[str]:
    body = raw.strip()
    if body.startswith("[") and body.endswith("]"):
        body = body[1:-1]
    return [_clean_scalar(x) for x in body.split(",") if _clean_scalar(x)]


def _parse_meta_entry(stripped: str, meta: dict[str, Any]) -> str:
    key, _, raw_val = stripped.partition(":")
    key = key.strip()
    val = raw_val.strip()
    if not val and key in _META_LIST_FIELDS:
        meta[key] = []
        return key
    if key in _META_LIST_FIELDS:
        meta[key] = _split_inline_list(val)
    elif key in ("core", "private"):
        meta[key] = val.lower() in ("true", "yes", "1")
    else:
        meta[key] = _clean_scalar(val)
    return ""


def parse_frontmatter(markdown_text: str) -> dict[str, Any]:
    """Minimal YAML-frontmatter reader supporting scalars and string lists."""
    lines = markdown_text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    meta: dict[str, Any] = {}
    current_list_key = ""
    for line in lines[1:101]:
        stripped = line.strip()
        if stripped == "---":
            break
        if stripped.startswith("- ") and current_list_key:
            meta[current_list_key].append(_clean_scalar(stripped[2:]))
        elif ":" in stripped:
            current_list_key = _parse_meta_entry(stripped, meta)
    return meta


def _extract_visibility(meta: Mapping[str, Any]) -> str:
    if meta.get("private"):
        return "private"
    return str(meta.get("visibility") or "shareable").lower()


def parse_skill_metadata(
    markdown_text: str,
    *,
    fallback_name: str = "",
    origin: str = "user",
    core: bool = False,
) -> SkillMetadata:
    """Parse SKILL.md frontmatter into ``SkillMetadata``."""
    meta = parse_frontmatter(markdown_text)
    return SkillMetadata(
        name=str(meta.get("name") or fallback_name),
        description=str(meta.get("description") or ""),
        triggers=tuple(meta.get("triggers") or ()),
        when_not=tuple(meta.get("when_not") or ()),
        overrides=tuple(meta.get("overrides") or ()),
        aliases=tuple(meta.get("aliases") or ()),
        workspaces=tuple(meta.get("workspaces") or ()),
        scenes=tuple(str(s).lower() for s in (meta.get("scenes") or ())),
        core=bool(meta.get("core", core)),
        origin=origin,
        visibility=_extract_visibility(meta),
    )


def infer_metadata_scenes(text: str) -> tuple[str, ...]:
    """Infer up to two coarse scene tags from draft text."""
    low = text.lower()
    found = [s for s, cues in _SCENE_CUES if any(c in low for c in cues)]
    return tuple(found[:2])


def _extract_trigger_phrases(text: str) -> tuple[str, ...]:
    phrases: list[str] = []
    for seg in re.split(r"[,，、;；/|。\n]+", text):
        cleaned = seg.strip()
        if 2 <= len(cleaned) <= 16 and cleaned not in _ZH_STOPWORDS:
            phrases.append(cleaned)
    for m in re.finditer(r"[一-鿿]{2,4}", text):
        w = m.group(0)
        if w not in _ZH_STOPWORDS and w not in phrases:
            phrases.append(w)
    return tuple(phrases[:6])


def _contrasting_when_not(scenes: Sequence[str]) -> tuple[str, ...]:
    if "course" in scenes:
        return ("工程文档", "后端接口设计")
    if "feishu" in scenes:
        return ("本地命令行", "离线脚本")
    return ()


def _yaml_list(values: Sequence[str]) -> str:
    return "[" + ", ".join(f"'{v}'" for v in values) + "]"


def _frontmatter_end(lines: Sequence[str]) -> int | None:
    if not lines or lines[0].strip() != "---":
        return None
    for i in range(1, min(len(lines), 100)):
        if lines[i].strip() == "---":
            return i
    return None


def _draft_additions(
    meta: dict[str, Any],
    combined: str,
    *,
    trigger_title: str,
    existing_skills: Sequence[str],
) -> list[str]:
    additions: list[str] = []
    if not meta.get("triggers"):
        trig = _extract_trigger_phrases(trigger_title)
        if trig:
            additions.append(f"triggers: {_yaml_list(trig)}")
    scenes = meta.get("scenes")
    if not scenes:
        scenes = list(infer_metadata_scenes(combined))
        meta["scenes"] = scenes
        if scenes:
            additions.append(f"scenes: {_yaml_list(scenes)}")
    if not meta.get("when_not"):
        neg = _contrasting_when_not(scenes or ())
        if neg:
            additions.append(f"when_not: {_yaml_list(neg)}")
    if _needs_doc_craft_override(meta, existing_skills):
        additions.append(
            "overrides: ['doc_craft: 课程讲义场景优先遵循本技能的术语与版式约定']"
        )
    return additions


def _needs_doc_craft_override(
    meta: Mapping[str, Any], existing_skills: Sequence[str]
) -> bool:
    if meta.get("overrides") or "course" not in (meta.get("scenes") or ()):
        return False
    return not existing_skills or "doc_craft" in existing_skills


def enrich_skill_draft_metadata(
    markdown_text: str,
    *,
    title: str = "",
    trigger: str = "",
    do_instead: str = "",
    existing_skills: Sequence[str] = (),
) -> str:
    """Fill missing draft frontmatter (triggers/scenes/when_not/overrides)."""
    lines = markdown_text.splitlines()
    end = _frontmatter_end(lines)
    if end is None:
        return markdown_text
    meta = parse_frontmatter(markdown_text)
    combined = f"{title} {trigger} {do_instead} {meta.get('description', '')}"
    additions = _draft_additions(
        meta,
        combined,
        trigger_title=f"{trigger} {title}",
        existing_skills=existing_skills,
    )
    if not additions:
        return markdown_text
    trailing = "\n" if markdown_text.endswith("\n") else ""
    return "\n".join([*lines[:end], *additions, *lines[end:]]) + trailing
