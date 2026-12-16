"""Arm A contract tests: formal-verify skill, /prove beat injection, no new tools."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from nika.contracts import (
    ALL_DECLARED_TOOLS,
    RESERVED_SLASH_NAMES,
    extract_prove_body,
    is_prove_prompt,
)
from nika.core.prove_mode import expand_prove_prompt, load_prove_fragment
from nika.runtime.feishu_commands import handle_feishu_slash_command
from nika.skills.packs import load_specialist_packs
from tests.support import REPO_ROOT

BENCH_ROOT = Path("/Users/user/.nika/scratch/2026-12-17-formal-bench")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_formal_verify_skill_visible_in_four_packs_and_matches_bench() -> None:
    skill_md = REPO_ROOT / "skills" / "formal-verify" / "SKILL.md"
    assert skill_md.is_file()
    bench_skill = BENCH_ROOT / "skills_overlay" / "formal-verify" / "SKILL.md"
    if bench_skill.is_file():
        assert _sha256(skill_md) == _sha256(bench_skill)
    head = skill_md.read_text(encoding="utf-8")
    desc = head.split("description:", 1)[1].splitlines()[0].strip()
    assert 0 < len(desc) <= 200

    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=list(ALL_DECLARED_TOOLS),
        shared_skills_dir=REPO_ROOT / "skills",
    )
    for role in ("main", "coder", "top_talent", "eval"):
        pack = packs[role]
        assert "formal-verify" in pack.skills, role
        assert pack.skill_registry is not None
        loaded = pack.skill_registry.load("formal-verify")
        assert loaded.spec.name == "formal-verify"
        assert "Tier" in loaded.body or "档" in loaded.body


def test_prove_md_matches_bench_and_slash_prove_expands() -> None:
    prove_md = REPO_ROOT / "specialists" / "_shared" / "PROVE.md"
    assert prove_md.is_file()
    bench_prove = BENCH_ROOT / "prompts" / "prove_beat_fragment.md"
    if bench_prove.is_file():
        assert _sha256(prove_md) == _sha256(bench_prove)
    fragment = load_prove_fragment(REPO_ROOT / "specialists")
    assert fragment == prove_md.read_text(encoding="utf-8")

    raw = "/prove 证明 Watch 终态不复活"
    assert is_prove_prompt(raw)
    assert extract_prove_body(raw) == "证明 Watch 终态不复活"
    expanded = expand_prove_prompt(raw, specialists_root=REPO_ROOT / "specialists")
    assert expanded.startswith("[prove_mode] 请按 /prove 验证节拍执行（见下）\n")
    assert fragment in expanded
    assert expanded.endswith("证明 Watch 终态不复活")
    # Non-/prove prompts stay untouched.
    plain = "修复一个按钮样式"
    assert not is_prove_prompt(plain)
    assert expand_prove_prompt(plain) == plain


async def test_feishu_slash_prove_passthrough_with_body() -> None:
    class _Target:
        async def apply_control(self, action: object) -> dict[str, object]:
            return {"ok": True}

    passthrough = await handle_feishu_slash_command(
        "/prove 核验配对不变式",
        thread_key="tk_arm_a",
        actor_id="u1",
        scheduler=_Target(),
    )
    assert passthrough is None
    usage = await handle_feishu_slash_command(
        "/prove",
        thread_key="tk_arm_a",
        actor_id="u1",
        scheduler=_Target(),
    )
    assert usage is not None and "/prove" in usage


def test_code_review_third_axis_and_accretion_hint_present() -> None:
    review_md = REPO_ROOT / "skills" / "formal-review" / "SKILL.md"
    assert review_md.is_file()
    text = review_md.read_text(encoding="utf-8")
    assert "## 第三轴：Model & Minimality（模型与最简性，按风险档适用）" in text
    assert "[PROVED-DET]" in text and "[TRACE-VERIFIED]" in text
    main_agents = (REPO_ROOT / "specialists" / "main" / "AGENTS.md").read_text(
        encoding="utf-8"
    )
    assert "信息有损层" in main_agents


def test_arm_a_adds_no_formal_tools_or_engine() -> None:
    assert not (REPO_ROOT / "src" / "nika" / "formal").exists()
    for forbidden in ("state_check", "spec_card", "prove_audit"):
        assert forbidden not in ALL_DECLARED_TOOLS
    assert "prove" in RESERVED_SLASH_NAMES


def test_prove_fragment_embedded_survives_wheel_without_repo_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import nika.core.prove_mode as pm

    monkeypatch.setattr(
        pm, "_default_specialists_root", lambda: tmp_path / "missing_specialists"
    )
    fragment = load_prove_fragment()
    expected = (REPO_ROOT / "specialists" / "_shared" / "PROVE.md").read_text(
        encoding="utf-8"
    )
    assert fragment == expected
    assert hashlib.sha256(fragment.encode("utf-8")).hexdigest() == _sha256(
        REPO_ROOT / "specialists" / "_shared" / "PROVE.md"
    )
    assert expected.strip() in expand_prove_prompt("/prove check")
