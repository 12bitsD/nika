"""Unit and integration tests for compact full-catalog skill rendering."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest

from nika.config import SkillsConfig, load_nika_config
from nika.eval.rsi.harness import _advertised_skills
from nika.skills.catalog import (
    clean_skill_description,
    compact_catalog_stats,
    compact_skill_description,
    render_compact_skills_block,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class _Spec:
    name: str
    description: str


def _synthetic_specs(count: int = 94) -> list[_Spec]:
    out: list[_Spec] = []
    for i in range(count):
        if i % 2 == 0:
            desc = (
                f">-\n  Skill {i} orchestrates a multi-step workflow for repository "
                "maintenance, context compaction, and release verification.\n"
                "  Use when the user asks to refactor modules, inspect diffs, or "
                'prepare release notes. Triggers: "alpha", "beta", "gamma", '
                '"delta", "epsilon", "zeta", "eta", "theta".\n'
            )
        else:
            desc = (
                f"用于处理第 {i} 类知识库与课程讲义整理工作流。"
                "当用户要求整理考纲、提炼公式推导步骤、生成黑白极简 HTML 课件时使用；"
                "支持按考频与分值排序考点，并对齐官方解答中的英文术语与符号定义。"
                "不用于后端接口工程文档或通用闲聊。"
            )
        out.append(_Spec(name=f"skill-{i:03d}-workflow", description=desc))
    return out


def test_clean_yaml_block_scalars_and_quoted_trigger_runs() -> None:
    raw = (
        ">-\n"
        "  Read and maintain the [AgentWiki](https://example.invalid/wiki) with `skill_view`.\n"
        '  Use when asked to distill notes. Triggers: "wiki", "notes", "distill", '
        '"source", "trace", "audit", "backlink", "curate", "archive".\n'
    )
    cleaned = clean_skill_description(raw)
    assert "\n" not in cleaned
    assert not cleaned.startswith(">")
    assert "https://example.invalid" not in cleaned
    assert "[AgentWiki]" not in cleaned and "AgentWiki" in cleaned
    assert "`" not in cleaned
    assert cleaned.count('"') <= 6
    assert "…" in cleaned

    pipe = clean_skill_description("|\n  第一行说明\n  第二行补充\n")
    assert pipe == "第一行说明 第二行补充"


def test_compact_mixed_description_preserves_head_and_respects_cap() -> None:
    raw = (
        "整理期末复习讲义与公式卡片，按考频排序并对齐官方解答。"
        "支持输出黑白极简自包含 HTML 与 SVG 几何示意图，覆盖编译原理、操作系统与分布式系统考点，"
        "并按章节配套典型例题与常见易错点提示，方便考前快速回顾。"
        "触发词：复习讲义、期末冲刺、公式拆解、考纲整理。"
    )
    out = compact_skill_description(raw, 120)
    assert len(out) <= 120
    assert "\n" not in out
    assert out.startswith("整理期末复习讲义与公式卡片")
    assert " … " in out or out.endswith("…")

    short = "Build HTML slides"
    assert compact_skill_description(short, 160) == short


def test_budget_tiers_keep_every_skill_name_and_fit_budget() -> None:
    specs = _synthetic_specs(94)
    names = [s.name for s in specs]
    lengths: list[int] = []
    for budget in (16000, 8000, 2000):
        block = render_compact_skills_block(specs, budget_chars=budget)
        assert block.startswith("Available Skills:\n- ")
        assert block.endswith("\n\n")
        assert _advertised_skills(block) == names
        for name in names:
            assert f"- {name}:" in block
        skeleton_len = len("Available Skills:\n") + sum(
            len(f"- {n}:\n") for n in names
        )
        if skeleton_len <= budget:
            assert len(block) <= budget
        lengths.append(len(block))
    assert lengths[0] >= lengths[1] >= lengths[2]

    unlimited = render_compact_skills_block(specs, budget_chars=0)
    assert _advertised_skills(unlimited) == names
    for line in unlimited.splitlines()[1:]:
        assert len(line) <= 180
    negative = render_compact_skills_block(specs, budget_chars=-1)
    assert negative == unlimited


async def test_scheduler_main_and_specialist_share_compact_catalog(
    tmp_path: Path,
) -> None:
    from nika.contracts import (
        IngressEnvelope,
        ReplyKind,
        ReplyTarget,
        SpeakerContext,
    )
    from nika.core.tools import NikaToolRuntime
    from nika.daemon.assembly import ALL_DECLARED_TOOLS
    from nika.im.feishu import RecordedFeishuTransport
    from nika.runtime.delivery import SchedulerDeps
    from nika.runtime.scheduler import NikaScheduler
    from nika.skills.packs import load_specialist_packs
    from nika.skills.skill_admin import SkillAdmin
    from tests.support import AckModelProvider, build_ledger_store

    home = tmp_path / "home"
    skills = {
        "main-only-long": (
            ">- "
            + "Main-only administrative runbook with verbose explanation. " * 8
            + 'Triggers: "deploy", "rollback", "rotate", "audit", "secret".',
            'enabled = ["main"]\n',
        ),
        "shared-courseware": (
            "> 制作黑白极简自包含 HTML 课件与 SVG 示意图。"
            "当用户要求整理复习讲义或期末冲刺笔记时使用。",
            'enabled = ["main", "coder"]\n',
        ),
    }
    for name, (desc, _cfg_line) in skills.items():
        d = home / "skills" / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {desc}\n---\n# {name}\n",
            encoding="utf-8",
        )
    (home / "skills.toml").write_text(
        "".join(f"[skills.{n}]\n{c}\n" for n, (_, c) in skills.items()),
        encoding="utf-8",
    )
    packs = load_specialist_packs(
        REPO_ROOT / "specialists", available_tools=ALL_DECLARED_TOOLS
    )
    admin = SkillAdmin(
        repo_root=REPO_ROOT,
        home_dir=home,
        packs=packs,
        runtime=NikaToolRuntime(),
    )
    storage = build_ledger_store(tmp_path / "catalog.db")
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=AckModelProvider(),
            runtime=NikaToolRuntime(),
            packs=admin._packs,
            feishu_transport=RecordedFeishuTransport(),
            skill_admin=admin,
            skills_config=SkillsConfig(catalog_budget_chars=16000),
        )
    )
    try:
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_cat",
                "web",
                "web:cat",
                "整理课件",
                ReplyTarget(ReplyKind.WEB_ONLY),
                speaker=SpeakerContext(actor_id="owner", is_owner=True),
            )
        )
        task = dec.task
        assert task is not None
        thread = await storage.ledger.get_thread("web:cat")
        main_pack = next(
            p for p in admin._packs.values() if str(p.specialist) == "main"
        )
        coder_pack = next(
            p for p in admin._packs.values() if str(p.specialist) == "coder"
        )
        main_block = sched._turn_skills_prefix(task, main_pack, thread)
        coder_block = sched._turn_skills_prefix(task, coder_pack, thread)

        for block in (main_block, coder_block):
            assert block.startswith("Available Skills:\n- ")
            lines = block.strip().splitlines()[1:]
            assert all(re.match(r"^- [a-z0-9_-]+: \S", ln) for ln in lines)
            assert all(len(ln) <= 200 for ln in lines)

        main_names = _advertised_skills(main_block)
        coder_names = _advertised_skills(coder_block)
        assert "main-only-long" in main_names
        assert "shared-courseware" in main_names
        assert "shared-courseware" in coder_names
        assert "main-only-long" not in coder_names
        assert len(main_block) < 3000

        tight = NikaScheduler(
            SchedulerDeps(
                ledger=storage.ledger,
                store=storage.store,
                provider=AckModelProvider(),
                runtime=NikaToolRuntime(),
                packs=admin._packs,
                feishu_transport=RecordedFeishuTransport(),
                skill_admin=admin,
                skills_config=SkillsConfig(catalog_budget_chars=500),
            )
        )
        try:
            tight_block = tight._skills_prompt_block(main_pack)
            assert len(tight_block) <= 500
            assert set(_advertised_skills(tight_block)) == set(main_names)
        finally:
            await tight.close()
    finally:
        await sched.close()
        await storage.close()


def test_config_defaults_and_overrides(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("", encoding="utf-8")
    default_cfg = load_nika_config(cfg_path).skills
    assert default_cfg.catalog_budget_chars == 16000
    assert default_cfg.catalog_entry_chars == 160

    cfg_path.write_text(
        "[skills]\ncatalog_budget_chars = 8000\ncatalog_entry_chars = 120\n",
        encoding="utf-8",
    )
    parsed = load_nika_config(cfg_path).skills
    assert parsed.catalog_budget_chars == 8000
    assert parsed.catalog_entry_chars == 120


def test_real_catalog_readonly_size_comparison() -> None:
    from nextloop import SkillRegistry

    user_root = Path.home() / ".nika" / "skills"
    if not user_root.is_dir():
        import pytest

        pytest.skip("real user skills directory absent")
    dirs = [
        p
        for p in sorted(user_root.iterdir())
        if p.is_dir() and (p / "SKILL.md").is_file()
    ] + [
        p
        for p in sorted((REPO_ROOT / "skills").iterdir())
        if p.is_dir() and (p / "SKILL.md").is_file()
    ]
    specs = list(SkillRegistry(dirs).list())
    stats = compact_catalog_stats(specs)
    block = render_compact_skills_block(specs)
    assert len(_advertised_skills(block)) == len(specs)
    print(
        f"\nREAL_CATALOG_STATS: skills={stats['skills']} "
        f"raw_chars={stats['raw_chars']} compact_chars={stats['compact_chars']} "
        f"raw_bytes={stats['raw_bytes']} compact_bytes={stats['compact_bytes']}"
    )


def test_comparison_and_pipe_prefixes_are_preserved() -> None:
    assert clean_skill_description("> 5ms p95 latency budget") == (
        "> 5ms p95 latency budget"
    )
    assert (
        clean_skill_description("| foo or bar pipeline")
        == "| foo or bar pipeline"
    )
    assert (
        clean_skill_description("-> bar migration step")
        == "-> bar migration step"
    )
    assert clean_skill_description(">\n  Keep p99 > 5ms under load.\n") == (
        "Keep p99 > 5ms under load."
    )
    assert (
        clean_skill_description("|-\n  Literal block line\n")
        == "Literal block line"
    )


def test_multi_sentence_truncation_marks_elided_middle() -> None:
    raw = (
        "Analyze convtrace trace records for a conversation. "
        "It pages through message history and resolves trace identifiers. "
        "It also supports exporting structured debug bundles for offline inspection. "
        "Use when the user asks to fetch or analyze ConvTrace V2 chat/message data."
    )
    out = compact_skill_description(raw, 140)
    assert len(out) <= 140
    assert out.startswith("Analyze convtrace trace records for a conversation.")
    assert " … " in out
    assert "Use when the user asks to fetch or analyze ConvTrace" in out


def test_tiny_budget_below_skeleton_still_keeps_every_skill_name() -> None:
    specs = _synthetic_specs(94)
    names = [s.name for s in specs]
    block = render_compact_skills_block(specs, budget_chars=200)
    assert len(block) > 200
    assert _advertised_skills(block) == names
    for name in names:
        assert f"- {name}:" in block


def test_first_sentence_with_when_or_trigger_word_is_not_duplicated() -> None:
    raw_en = (
        "Use when designing frontend interfaces, dashboards, and visual layouts "
        "with clear hierarchy and typography. Also supports accessibility checks "
        "and responsive breakpoints across mobile and desktop viewports."
    )
    out_en = compact_skill_description(raw_en, 120)
    assert len(out_en) <= 120
    assert out_en.count("Use when designing") == 1

    raw_zh = (
        "触发词包含讲义整理与公式拆解的核心流程说明，适用于期末复习与考点归纳，"
        "并输出结构化 HTML 文档供打印与分享，支持黑白极简样式与矢量示意图。"
    )
    out_zh = compact_skill_description(raw_zh, 70)
    assert len(out_zh) <= 70
    assert out_zh.count("触发词包含") == 1


def test_leading_semicolon_and_abbreviation_heads_use_boundary_cut() -> None:
    semi = (
        "; foo bar baz with plenty of descriptive text after a leading "
        "semicolon delimiter that should never collapse into a lone ellipsis"
    )
    out_semi = compact_skill_description(semi, 80)
    assert out_semi != "…"
    assert out_semi.startswith("foo bar baz")
    assert len(out_semi) > 30

    abbr = (
        "e.g. fetch and analyze production deployment logs across multiple "
        "services when investigating elevated error rates and slow rollouts"
    )
    out_abbr = compact_skill_description(abbr, 70)
    assert not out_abbr.startswith("e.g.…")
    assert out_abbr.startswith("e.g. fetch and analyze")
    assert len(out_abbr) > 30

    ie = (
        "i.e. compact the conversation history into structured handoff notes "
        "preserving exact decisions and unresolved blockers for the next agent"
    )
    out_ie = compact_skill_description(ie, 70)
    assert not out_ie.startswith("i.e.…")
    assert len(out_ie) > 30


def test_scheduler_magicmock_skills_config_uses_safe_defaults() -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from nika.runtime.scheduler import NikaScheduler

    specs = [
        _Spec(
            name=f"skill-{i}",
            description=(
                f"Workflow {i} performs detailed repository maintenance and "
                "release verification with rich multi-clause descriptions."
            ),
        )
        for i in range(5)
    ]
    pack = SimpleNamespace(
        skill_registry=SimpleNamespace(list=lambda: tuple(specs))
    )
    deps = MagicMock()
    deps.skills_config = MagicMock()
    from nika.runtime.scheduler import NikaScheduler as _Sched
    from nika.skills.packs import SpecialistPack as _Pack

    sched = cast(_Sched, SimpleNamespace(_deps=deps))
    typed_pack = cast(_Pack, pack)
    block = NikaScheduler._skills_prompt_block(sched, typed_pack)
    assert "detailed repository maintenance" in block
    assert len(block) > 400
    assert _advertised_skills(block) == [s.name for s in specs]


def test_render_cleans_each_description_once_across_budget_tiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import patch

    from nika.skills import catalog as catalog_mod

    specs = _synthetic_specs(94)
    with patch.object(
        catalog_mod,
        "clean_skill_description",
        wraps=catalog_mod.clean_skill_description,
    ) as spy:
        block = render_compact_skills_block(specs, budget_chars=2000)
    assert len(_advertised_skills(block)) == 94
    assert spy.call_count == len(specs)
