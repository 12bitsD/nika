"""Verify wiki(search) is registered without Git Wiki and visible to specialists."""

from __future__ import annotations

from pathlib import Path

from nika.config import load_nika_config
from nika.contracts import SessionIdentity, SpecialistId, TaskKind
from nika.core.tools import NikaToolRuntime
from nika.daemon.assembly import (
    ALL_DECLARED_TOOLS,
    _register_configured_wiki_tools,
    _tool_backend_hint,
)
from nika.skills.packs import load_specialist_packs
from nika.skills.skill_admin import SkillAdmin

REPO_ROOT = Path(__file__).resolve().parents[1]


async def test_wiki_search_registered_without_git_wiki_defaults_to_all(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    mem = home / "memory"
    mem.mkdir(parents=True)
    (mem / "MEMORY.md").write_text(
        "# Memory\n\n- 用户偏好 needle_pref_token：先讲结论\n", encoding="utf-8"
    )
    skill_dir = home / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo\n---\n# Demo\nneedle_skill_doc_token\n",
        encoding="utf-8",
    )
    (home / "skills.toml").write_text(
        '[skills.demo-skill]\nenabled = ["main", "coder", "eval"]\n',
        encoding="utf-8",
    )
    cfg_path = home / "config.toml"
    cfg_path.write_text(
        f'[runtime]\nhome_dir = "{home}"\nmemory_dir = "{mem}"\n',
        encoding="utf-8",
    )
    cfg = load_nika_config(cfg_path)
    assert not cfg.wikis

    packs = load_specialist_packs(
        REPO_ROOT / "specialists", available_tools=ALL_DECLARED_TOOLS
    )
    runtime = NikaToolRuntime()
    admin = SkillAdmin(
        repo_root=REPO_ROOT, home_dir=home, packs=packs, runtime=runtime
    )
    _register_configured_wiki_tools(runtime, cfg, None, skill_admin=admin)

    ident = SessionIdentity(
        session_id="s_coder",
        task_id="t_coder",
        specialist=SpecialistId.CODER,
        kind=TaskKind.INGRESS,
    )
    runtime.bind_session(ident)
    res_mem = await runtime.invoke_direct(
        "wiki",
        {"action": "search", "query": "needle_pref_token", "mode": "literal"},
        session_id="s_coder",
    )
    assert res_mem.is_error is False
    assert "needle_pref_token" in res_mem.content

    res_skill = await runtime.invoke_direct(
        "wiki",
        {
            "action": "search",
            "query": "needle_skill_doc_token",
            "mode": "literal",
        },
        session_id="s_coder",
    )
    assert res_skill.is_error is False
    assert "needle_skill_doc_token" in res_skill.content

    write_out = await runtime.invoke_direct(
        "wiki",
        {"action": "upsert", "path": "a.md", "content": "x"},
        session_id="s_coder",
    )
    assert write_out.is_error is True
    assert "Git Wiki" in write_out.content or "search" in write_out.content
    assert "Memory" in _tool_backend_hint("wiki")


def test_specialists_expose_wiki_and_sp_retrieval_guidance() -> None:
    packs = load_specialist_packs(
        REPO_ROOT / "specialists", available_tools=ALL_DECLARED_TOOLS
    )
    for role in ("coder", "eval", "top_talent", "main"):
        assert "wiki" in packs[role].tools, role
    sp = packs["main"].loop_config.system_prompt
    assert 'wiki(action="search"' in sp
