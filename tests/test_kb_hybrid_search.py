"""Tests for hybrid Wiki / Memory / Skill retrieval (wiki action=search)."""

from __future__ import annotations

import os
import re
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
        "- 共享偏好 secret_global_pref <!-- scope:global -->\n"
        "- 主线私有 secret_main_private <!-- scope:main -->\n"
        "- 研发私有 secret_coder_private <!-- scope:coder -->\n",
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


async def test_memory_atom_block_scope_inheritance_blocks_continuation_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NIKA_KB_DISABLE_SEMANTIC", "1")
    monkeypatch.setattr(kb.LazyEmbedder, "_instance", None)
    wiki = _make_corpus(tmp_path)
    mem = tmp_path / "memory"
    (mem / "domains").mkdir(parents=True)
    (mem / "domains" / "prefs.md").write_text(
        "# prefs\n\n## 偏好与红线\n"
        "- <!-- m_c1 | kind:lesson | scope:coder | status:active | updated:2026-04-01 --> coder_secret_head\n"
        "  coder_private_continuation_alpha\n"
        "  - coder_private_subbullet_beta\n"
        "- <!-- m_g1 | kind:preference | scope:global | status:active | updated:2026-04-01 --> global_public_neighbor\n",
        encoding="utf-8",
    )
    cache = tmp_path / "cache"
    runtime = NikaToolRuntime()
    register_wiki_tool(
        runtime, WikiMount(work=wiki, memory_dir=mem, cache_dir=cache)
    )
    eval_ident = SessionIdentity(
        session_id="s_eval",
        task_id="t_eval",
        specialist=SpecialistId.EVAL,
        kind=TaskKind.INGRESS,
    )
    runtime.bind_session(eval_ident)
    out = await runtime.invoke_direct(
        "wiki",
        {
            "action": "search",
            "scope": "memory",
            "mode": "hybrid",
            "query": "global_public_neighbor",
            "context": 5,
        },
        session_id="s_eval",
    )
    assert out.is_error is False
    assert "global_public_neighbor" in out.content
    for secret in (
        "coder_secret_head",
        "coder_private_continuation_alpha",
        "coder_private_subbullet_beta",
    ):
        assert secret not in out.content, f"leaked {secret} to eval"

    probe = await runtime.invoke_direct(
        "wiki",
        {"action": "search", "scope": "memory", "query": "coder_private_"},
        session_id="s_eval",
    )
    assert "No matches for query" in probe.content

    for idx_file in cache.rglob("index.json"):
        raw = idx_file.read_text(encoding="utf-8")
        assert "coder_private_continuation_alpha" not in raw
        assert "coder_private_subbullet_beta" not in raw

    coder_ident = SessionIdentity(
        session_id="s_coder2",
        task_id="t_coder2",
        specialist=SpecialistId.CODER,
        kind=TaskKind.INGRESS,
    )
    runtime.bind_session(coder_ident)
    own = await runtime.invoke_direct(
        "wiki",
        {
            "action": "search",
            "scope": "memory",
            "query": "coder_private_continuation",
        },
        session_id="s_coder2",
    )
    assert "coder_private_continuation_alpha" in own.content


def test_paging_strictly_advances_on_huge_line_and_huge_semantic(
    tmp_path: Path,
) -> None:
    wiki = tmp_path / "work"
    wiki.mkdir()
    big_line = "needle " + ("X" * 45_000)
    (wiki / "huge.md").write_text(
        "\n".join(
            [
                "needle line_one",
                "needle line_two",
                big_line,
                "needle line_four",
                "needle line_five",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    sem_hits = [
        kb.SemanticHit(
            label="work",
            scope="wiki",
            relpath=f"doc_{i}.md",
            section_title="Huge Section",
            start_line=1,
            end_line=50,
            score=0.8,
            summary=("长摘要内容" * 400),
            state="active",
            updated="",
            flags=(),
        )
        for i in range(8)
    ]
    mount = WikiMount(work=wiki, cache_dir=tmp_path / "cache")
    seen_lines: set[int] = set()
    offsets: list[int] = [0]
    for _ in range(20):
        offset = offsets[-1]
        hits, eng = kb.literal_search(
            "needle",
            [kb.SearchSource(label="work", scope="wiki", root=wiki)],
            kb.LiteralOptions(context=1),
        )
        page = kb.format_kb_report(
            "needle",
            hits,
            sem_hits,
            mode="hybrid",
            literal_engine=eng,
            semantic_available=False,
            semantic_note="disabled_by_env",
            offset=offset,
        )
        assert len(page.encode("utf-8")) <= 40_500
        for m in re.finditer(r"work:huge\.md:(\d+): ", page):
            seen_lines.add(int(m.group(1)))
        m_next = re.search(r"offset=(\d+)", page)
        if not m_next:
            break
        nxt = int(m_next.group(1))
        assert nxt > offset, f"pagination stalled at {offset}"
        offsets.append(nxt)
    assert seen_lines == {1, 2, 3, 4, 5}
    assert len(offsets) >= 2
    assert mount.work is not None

    out3 = kb.format_kb_report(
        "needle",
        hits,
        sem_hits,
        mode="hybrid",
        literal_engine=eng,
        semantic_available=False,
        semantic_note="disabled_by_env",
        offset=2,
    )
    assert "单行过长已截断" in out3


def test_memory_course_scope_aligned_with_task_context(tmp_path: Path) -> None:
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "MEMORY.md").write_text(
        "# Memory\n\n"
        "- 编译原理重点 course_compiler_note <!-- scope:course:compiler -->\n"
        "- 私有课程 course_user_secret <!-- scope:course:user -->\n"
        "- 私有课程 course_os_secret <!-- scope:course:os -->\n",
        encoding="utf-8",
    )
    mount = WikiMount(memory_dir=mem, cache_dir=tmp_path / "cache")
    hit = search_knowledge(
        mount,
        query="course_compiler_note",
        scope="memory",
        mode="literal",
        role="coder",
        workspace="/Users/dev/compiler",
    )
    assert "course_compiler_note" in hit.content
    miss = search_knowledge(
        mount,
        query="course_compiler_note",
        scope="memory",
        mode="literal",
        role="coder",
        workspace="/Users/dev/webapp",
    )
    assert "No matches for query" in miss.content
    user_ws = search_knowledge(
        mount,
        query="course_",
        scope="memory",
        mode="literal",
        role="coder",
        workspace="/Users/user/nika",
    )
    assert "course_user_secret" not in user_ws.content
    assert "course_os_secret" not in user_ws.content


def test_memory_lookup_fail_closed_on_symlinked_tmp_and_unknown_lines(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "memory"
    mem.mkdir()
    md = mem / "MEMORY.md"
    md.write_text(
        "# Memory\n\n"
        "- coder_secret_symlink_probe <!-- scope:coder -->\n"
        "- global_public_symlink_probe <!-- scope:global -->\n",
        encoding="utf-8",
    )
    src = _memory_source_under_tmp_alias(tmp_path)
    assert src is not None
    out = search_knowledge(
        WikiMount(memory_dir=tmp_path / "memory", cache_dir=tmp_path / "cache"),
        query="symlink_probe",
        scope="memory",
        mode="literal",
        role="eval",
    )
    assert "global_public_symlink_probe" in out.content
    assert "coder_secret_symlink_probe" not in out.content
    assert src.line_allowed is not None
    assert src.line_allowed(Path("/nonexistent/unknown.md"), 1, "") is False
    assert src.line_allowed(md.resolve(), 999, "") is False


def _memory_source_under_tmp_alias(tmp_path: Path) -> kb.SearchSource | None:
    from nika.memory.wiki import _memory_source

    raw = os.path.join("/tmp", tmp_path.name, "memory")
    alias = Path(raw) if Path(raw).exists() else tmp_path / "memory"
    return _memory_source(alias, "eval", "")


def test_unicode_line_separators_do_not_shift_memory_scope_lines(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "MEMORY.md").write_text(
        "# Memory\n"
        "- first_global_line <!-- scope:global -->\n"
        "- coder_line_with_sep\u2028inside_same_lf_line\x85more\vend <!-- scope:coder -->\n"
        "- second_global_line <!-- scope:global -->\n"
        "- trailing_coder_secret <!-- scope:coder -->\n",
        encoding="utf-8",
    )
    mount = WikiMount(memory_dir=mem, cache_dir=tmp_path / "cache")
    mem_src = _memory_source_under_tmp_alias(tmp_path)
    assert mem_src is not None
    for backend in ("rg", "python"):
        src = kb.SearchSource(
            label="memory",
            scope="memory",
            root=mem.resolve(),
            files=((mem / "MEMORY.md").resolve(),),
            line_allowed=mem_src.line_allowed,
        )
        hits, _ = kb.literal_search(
            "line", [src], kb.LiteralOptions(context=2), backend=backend
        )
        texts = "\n".join(h.line_text for h in hits)
        assert "second_global_line" in texts
        assert "coder_line_with_sep" not in texts
        assert "trailing_coder_secret" not in texts
    out = search_knowledge(
        mount, query="trailing_coder_secret", scope="memory", role="eval"
    )
    assert "No matches for query" in out.content


def test_memory_scope_matches_real_nika_memory_format(tmp_path: Path) -> None:
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "MEMORY.md").write_text(
        "# Shared Doc\n\n"
        "- <!-- m_c1 | kind:preference | Scope : coder | status:active | updated:2026-04-01 --> coder_atom_line\n"
        "  coder_continuation_line\n"
        "  - coder_sub_line\n"
        "\n"
        "global_top_level_line\n\n"
        "- handwritten coder note <!-- Scope:coder -->\n"
        "- global_handwritten_line\n"
        "- inline example `<!-- scope:coder -->` stays global_inline_code_line\n",
        encoding="utf-8",
    )
    mount = WikiMount(memory_dir=mem, cache_dir=tmp_path / "cache")
    out = search_knowledge(
        mount,
        query="line",
        scope="memory",
        mode="hybrid",
        role="eval",
        context=10,
    )
    assert "global_top_level_line" in out.content
    assert "global_handwritten_line" in out.content
    assert "global_inline_code_line" in out.content
    for secret in (
        "coder_atom_line",
        "coder_continuation_line",
        "coder_sub_line",
        "handwritten coder note",
    ):
        assert secret not in out.content, f"leaked {secret}"

    own = search_knowledge(
        mount,
        query="coder_continuation_line",
        scope="memory",
        mode="literal",
        role="coder",
    )
    assert "coder_continuation_line" in own.content


def test_memory_cache_tag_separates_same_basename_workspaces(
    tmp_path: Path,
) -> None:
    from nika.memory.wiki import _memory_source

    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "MEMORY.md").write_text("# M\n", encoding="utf-8")
    ws_a = tmp_path / "a" / "app"
    ws_b = tmp_path / "b" / "app"
    ws_a.mkdir(parents=True)
    ws_b.mkdir(parents=True)
    src_a = _memory_source(mem, "coder", str(ws_a))
    src_b = _memory_source(mem, "coder", str(ws_b))
    assert src_a is not None and src_b is not None
    assert src_a.cache_tag != src_b.cache_tag
    assert src_a.cache_tag.startswith("v2;")
    ba = kb._index_bucket(tmp_path / "cache", [src_a], "coder")
    bb = kb._index_bucket(tmp_path / "cache", [src_b], "coder")
    assert ba != bb


def test_rg_excludes_nested_git_and_node_modules(tmp_path: Path) -> None:
    wiki = tmp_path / "work"
    (wiki / "sub" / ".git").mkdir(parents=True)
    (wiki / "sub" / "node_modules" / "pkg").mkdir(parents=True)
    (wiki / "sub" / ".git" / "hook.md").write_text(
        "nested_secret_token\n", encoding="utf-8"
    )
    (wiki / "sub" / "node_modules" / "pkg" / "README.md").write_text(
        "nested_secret_token\n", encoding="utf-8"
    )
    (wiki / "ok.md").write_text("public_visible_token\n", encoding="utf-8")
    src = kb.SearchSource(label="work", scope="wiki", root=wiki)
    secret_hits, _ = kb.literal_search(
        "nested_secret_token", [src], kb.LiteralOptions()
    )
    assert secret_hits == []
    pub_hits, _ = kb.literal_search(
        "public_visible_token", [src], kb.LiteralOptions()
    )
    assert len(pub_hits) == 1 and pub_hits[0].relpath == "ok.md"


def test_memory_unicode_workspace_scope_isolation(tmp_path: Path) -> None:
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "MEMORY.md").write_text(
        "# Memory\n\n"
        "- <!-- m_w1 | kind:fact | scope:workspace:毕业设计 | status:active | updated:2026-04-01 --> thesis_atom_secret\n"
        "- 毕业设计手写笔记 thesis_handwritten_secret <!-- scope:workspace:毕业设计 -->\n"
        "- 公共说明 public_thesis_note\n",
        encoding="utf-8",
    )
    mount = WikiMount(memory_dir=mem, cache_dir=tmp_path / "cache")
    own = search_knowledge(
        mount,
        query="thesis_",
        scope="memory",
        mode="literal",
        role="coder",
        workspace="/Users/user/Desktop/毕业设计",
    )
    assert "thesis_atom_secret" in own.content
    assert "thesis_handwritten_secret" in own.content

    for role in ("coder", "eval"):
        other = search_knowledge(
            mount,
            query="thesis_",
            scope="memory",
            mode="hybrid",
            role=role,
            workspace="/Users/user/Projects/other",
            context=3,
        )
        assert "public_thesis_note" in other.content
        assert "thesis_atom_secret" not in other.content
        assert "thesis_handwritten_secret" not in other.content
