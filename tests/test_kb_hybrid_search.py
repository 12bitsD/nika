"""Tests for hybrid Wiki / Memory / Skill retrieval (wiki action=search)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from nika.config import WikiRepoConfig
from nika.contracts import SessionIdentity, SpecialistId, TaskKind
from nika.core.tools import NikaToolRuntime
from nika.memory import kb_search as kb
from nika.memory.wiki import WikiMount, register_wiki_tool, search_knowledge
from nika.memory.wiki_registry import WikiRegistry

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_corpus(tmp_path: Path) -> Path:
    wiki = tmp_path / "work"
    (wiki / "guides").mkdir(parents=True)
    (wiki / "guides" / "deploy.md").write_text(
        "---\ntitle: Deploy\nstate: active\nupdated: 2026-04-01\n---\n"
        "# Deploy Guide\n\n"
        "## Safe Rollout\n"
        "Use start_new_session=True and killpg to clean up child processes.\n"
        "Never commit directly to local main.\n\n"
        "## Legacy FTP\n"
        "Old manual upload flow.\n",
        encoding="utf-8",
    )
    (wiki / "notes.md").write_text(
        "---\nstate: superseded\nupdated: 2025-11-01\n---\n"
        "# Old Notes\n\n"
        "## 备考讲义整理\n"
        "期末复习讲义应按考频与分值排序，公式推导步骤对齐官方解答，术语用英文 weights。\n",
        encoding="utf-8",
    )
    return wiki


def test_literal_parity_rg_and_python_fallback(tmp_path: Path) -> None:
    wiki = _make_corpus(tmp_path)
    src = kb.SearchSource(label="work", scope="wiki", root=wiki)
    rg_bin = kb.resolve_rg()
    assert rg_bin is not None
    for opts in (
        kb.LiteralOptions(regex=False, ignore_case=False, context=1),
        kb.LiteralOptions(regex=True, ignore_case=True, context=2),
    ):
        q = "killpg" if not opts.regex else r"START_NEW_SESSION=\w+"
        hits_rg, eng = kb.literal_search(q, [src], opts, backend="rg")
        hits_py, eng_py = kb.literal_search(q, [src], opts, backend="python")
        assert eng == "rg" and eng_py == "python"
        assert [(h.relpath, h.line_number) for h in hits_rg] == [
            (h.relpath, h.line_number) for h in hits_py
        ]
        cmd = [rg_bin, "-n", "--no-heading", "--with-filename"]
        if not opts.regex:
            cmd.append("--fixed-strings")
        if opts.ignore_case:
            cmd.append("-i")
        cmd.extend(["--", q, str(wiki)])
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        expected = [
            (
                Path(ln.split(":", 2)[0]).relative_to(wiki).as_posix(),
                int(ln.split(":", 2)[1]),
            )
            for ln in proc.stdout.splitlines()
        ]
        assert [(h.relpath, h.line_number) for h in hits_rg] == expected


def test_many_hits_not_silently_truncated_and_byte_paging(
    tmp_path: Path,
) -> None:
    wiki = tmp_path / "work"
    wiki.mkdir()
    lines = [f"line {i} contains needle_token_77 here" for i in range(1, 81)]
    (wiki / "big.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    mount = WikiMount(work=wiki, cache_dir=tmp_path / "cache")
    out = search_knowledge(
        mount, query="needle_token_77", mode="literal", context=0
    )
    assert out.is_error is False
    assert "[字面命中] 共 80 条" in out.content
    assert "work:big.md:80:" in out.content
    assert "[分页提示]" not in out.content

    paged = kb.format_kb_report(
        "needle_token_77",
        kb.literal_search(
            "needle_token_77",
            [kb.SearchSource(label="work", scope="wiki", root=wiki)],
            kb.LiteralOptions(context=2),
        )[0],
        [],
        mode="literal",
        literal_engine="rg",
        semantic_available=False,
        semantic_note="disabled",
        max_bytes=4000,
    )
    assert "[分页提示]" in paged
    assert "offset=" in paged and "剩余" in paged


def test_literal_mode_never_touches_embedder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki = _make_corpus(tmp_path)

    def _boom(self: object) -> None:
        raise AssertionError("embedder must not load in literal mode")

    monkeypatch.setattr(kb.LazyEmbedder, "_load", _boom)
    mount = WikiMount(work=wiki, cache_dir=tmp_path / "cache")
    out = search_knowledge(mount, query="killpg", mode="literal")
    assert out.is_error is False
    assert "work:guides/deploy.md:9:" in out.content
    assert "semantic_available=false" in out.content


def test_semantic_optional_degrades_cleanly_and_marks_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki = _make_corpus(tmp_path)
    monkeypatch.setenv("NIKA_KB_DISABLE_SEMANTIC", "1")
    monkeypatch.setattr(kb.LazyEmbedder, "_instance", None)
    mount = WikiMount(work=wiki, cache_dir=tmp_path / "cache")
    out = search_knowledge(
        mount, query="期末复习讲义怎么按考频整理公式推导", mode="hybrid"
    )
    assert out.is_error is False
    assert "semantic_available=false" in out.content
    assert "[SUPERSEDED]" in out.content
    assert "state=superseded" in out.content

    gibberish = search_knowledge(
        mount, query="NO_SUCH_TOKEN_ZZZ_999_###", mode="hybrid"
    )
    assert gibberish.is_error is False
    assert "No matches for query" in gibberish.content


def test_index_invalidation_and_root_isolation(tmp_path: Path) -> None:
    w1 = tmp_path / "r1"
    w2 = tmp_path / "r2"
    w1.mkdir()
    w2.mkdir()
    f1 = w1 / "a.md"
    f1.write_text("# Doc\n\n## Sec\noriginal_term_alpha\n", encoding="utf-8")
    (w2 / "b.md").write_text(
        "# Other\n\n## Sec\nother_term_beta\n", encoding="utf-8"
    )
    s1 = kb.SearchSource(label="w1", scope="wiki", root=w1)
    s2 = kb.SearchSource(label="w2", scope="wiki", root=w2)
    cache = tmp_path / "cache"
    chunks1, _, b1 = kb.collect_chunks(
        [s1], cache_root=cache, use_vectors=False
    )
    _, _, b2 = kb.collect_chunks([s2], cache_root=cache, use_vectors=False)
    _, _, b3 = kb.collect_chunks(
        [s1], cache_root=cache, role="coder", use_vectors=False
    )
    assert b1 != b2 and b1 != b3
    assert any("original_term_alpha" in c.embed_text for c in chunks1)

    updated = "# Doc\n\n## Sec\nupdated_term_omega1\n"
    assert len(updated) == len(f1.read_text(encoding="utf-8"))
    f1.write_text(updated, encoding="utf-8")
    st = f1.stat()
    os.utime(f1, ns=(st.st_atime_ns, st.st_mtime_ns))
    chunks2, _, _ = kb.collect_chunks([s1], cache_root=cache, use_vectors=False)
    assert any("updated_term_omega" in c.embed_text for c in chunks2)
    assert not any("original_term_alpha" in c.embed_text for c in chunks2)


async def test_scope_permissions_memory_skills_and_consult_readonly(
    tmp_path: Path,
) -> None:
    from nika.daemon.assembly import ALL_DECLARED_TOOLS
    from nika.skills.packs import load_specialist_packs
    from nika.skills.skill_admin import SkillAdmin

    repo_root = REPO_ROOT
    wiki = _make_corpus(tmp_path)
    mem = tmp_path / "memory"
    (mem / "domains").mkdir(parents=True)
    (mem / "roles").mkdir(parents=True)
    (mem / "MEMORY.md").write_text(
        "# Memory\n\n"
        "- <!-- scope:global --> 共享偏好 secret_global_pref\n"
        "- <!-- scope:main --> 主线私有 secret_main_private\n"
        "- <!-- scope:coder --> 研发私有 secret_coder_private\n",
        encoding="utf-8",
    )
    (mem / "domains" / "prefs.md").write_text(
        "# prefs\n\n## 偏好与红线\n"
        "- <!-- m_1 | kind:preference | scope:main | status:active | updated:2026-01-01 --> main_only_atom_xyz\n"
        "- <!-- m_2 | kind:preference | scope:global | status:active | updated:2026-01-01 --> shared_atom_xyz\n",
        encoding="utf-8",
    )
    (mem / "roles" / "main.md").write_text(
        "# Main Persona\nmain_persona_secret\n", encoding="utf-8"
    )
    (mem / "roles" / "coder.md").write_text(
        "# Coder Persona\ncoder_persona_note\n", encoding="utf-8"
    )

    home = tmp_path / "home"
    for name in ("main-only-skill", "coder-shared-skill"):
        d = home / "skills" / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {name}\n---\n# {name}\nskill_marker_{name}\n",
            encoding="utf-8",
        )
    (home / "skills.toml").write_text(
        '[skills.main-only-skill]\nenabled = ["main"]\n'
        '[skills.coder-shared-skill]\nenabled = ["main", "coder"]\n',
        encoding="utf-8",
    )
    packs = load_specialist_packs(
        repo_root / "specialists", available_tools=ALL_DECLARED_TOOLS
    )
    admin = SkillAdmin(
        repo_root=repo_root,
        home_dir=home,
        packs=packs,
        runtime=NikaToolRuntime(),
    )
    runtime = NikaToolRuntime()
    mount = WikiMount(
        work=wiki,
        memory_dir=mem,
        skill_admin=admin,
        cache_dir=tmp_path / "cache",
    )
    register_wiki_tool(runtime, mount)

    ident = SessionIdentity(
        session_id="s_coder",
        task_id="t_coder",
        specialist=SpecialistId.CODER,
        kind=TaskKind.CONSULT,
    )
    runtime.bind_session(ident)
    out = await runtime.invoke_direct(
        "wiki",
        {
            "action": "search",
            "scope": "all",
            "mode": "hybrid",
            "query": "secret",
        },
        session_id="s_coder",
    )
    assert out.is_error is False
    assert "secret_global_pref" in out.content
    assert "secret_coder_private" in out.content
    assert "secret_main_private" not in out.content
    assert "main_only_atom_xyz" not in out.content

    atoms = await runtime.invoke_direct(
        "wiki",
        {"action": "search", "scope": "memory", "query": "atom_xyz"},
        session_id="s_coder",
    )
    assert "shared_atom_xyz" in atoms.content
    assert "main_only_atom_xyz" not in atoms.content

    persona = await runtime.invoke_direct(
        "wiki",
        {
            "action": "search",
            "scope": "memory",
            "query": "persona",
            "ignore_case": True,
        },
        session_id="s_coder",
    )
    assert "coder_persona_note" in persona.content
    assert "main_persona_secret" not in persona.content

    skills_out = await runtime.invoke_direct(
        "wiki",
        {"action": "search", "scope": "skill", "query": "skill_marker_"},
        session_id="s_coder",
    )
    assert "skill_marker_coder-shared-skill" in skills_out.content
    assert "skill_marker_main-only-skill" not in skills_out.content

    wiki_only = await runtime.invoke_direct(
        "wiki",
        {"action": "search", "scope": "wiki", "query": "secret"},
        session_id="s_coder",
    )
    assert "No matches for query" in wiki_only.content


def test_locate_sync_chinese_unspaced_bigram(tmp_path: Path) -> None:
    wiki = tmp_path / "personal"
    wiki.mkdir()
    (wiki / "guide.md").write_text(
        "---\nstate: active\nupdated: 2026-04-01\n---\n"
        "# 编译原理复习\n\n## 寄存器分配\n图着色算法与活跃变量分析步骤。\n",
        encoding="utf-8",
    )
    reg = WikiRegistry(
        {"personal": WikiRepoConfig(name="personal", root_path=wiki)}
    )
    card = reg.locate_sync("all", "期末寄存器分配步骤")
    assert "[personal:guide.md]" in card
    assert "## 寄存器分配" in card
    assert "No Wiki matches" in reg.locate_sync("all", "zzzz_unmatched_token")
