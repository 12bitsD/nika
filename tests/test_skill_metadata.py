"""Metadata frontmatter parsing and MEMORY.md dry-run advisor tests."""

from __future__ import annotations

from pathlib import Path

from nika.memory.memory_index_advisor import advise_memory_index
from nika.skills.metadata import parse_skill_metadata
from nika.skills.skill_proposals import build_default_draft


def test_parse_skill_metadata_optional_fields_and_fallback() -> None:
    rich = (
        "---\nname: exam-notes\ndescription: Course notes\n"
        "triggers: [复习讲义, 考纲]\nwhen_not:\n  - 工程文档\n"
        "overrides: ['doc_craft: 课程讲义优先本技能术语约定']\n"
        "scenes: [course]\n---\n# Exam\n"
    )
    doc = parse_skill_metadata(rich)
    assert doc.name == "exam-notes"
    assert doc.triggers == ("复习讲义", "考纲")
    assert doc.when_not == ("工程文档",)
    assert doc.scenes == ("course",)

    minimal = parse_skill_metadata("# No frontmatter\n", fallback_name="fb")
    assert minimal.name == "fb" and minimal.triggers == ()


def test_draft_generation_enriches_routing_frontmatter() -> None:
    draft = build_default_draft(
        skill_name="lecture-review-pack",
        title="课程期末冲刺讲义整理",
        trigger="期末复习、整理课程讲义、拆解公式考点",
        do_instead="按考频排序考点并配手算例题，输出黑白极简 HTML 讲义。",
    )
    doc = parse_skill_metadata(draft)
    assert doc.triggers
    assert "course" in doc.scenes
    assert doc.when_not
    assert any(o.startswith("doc_craft") for o in doc.overrides)


def test_memory_index_dryrun_is_readonly(tmp_path: Path) -> None:
    mem = tmp_path / "memory"
    mem.mkdir()
    md = (
        "# Memory\n\n"
        "## 核心画像与全局铁律\n- 合入须过独立评审与盲审\n\n"
        "## 近期动态\n- 本机 pytest 路径为 /Users/x/.venv/bin/pytest，需 PYTHONPATH=src\n"
        "- 1. 先跑单测 2. 再开 Draft PR\n"
        "- PR #137 正在推进等待 CI\n"
    )
    (mem / "MEMORY.md").write_text(md, encoding="utf-8")
    advice = advise_memory_index(md)
    assert advice.stats["saved_bytes"] > 0
    assert "--- MEMORY.md (current)" in advice.unified_diff
    assert (mem / "MEMORY.md").read_text(encoding="utf-8") == md
