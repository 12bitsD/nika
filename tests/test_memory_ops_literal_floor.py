"""Regressions for Memory unknown-op rejection (P0-5) and literal floor (P0-6)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from nika.memory import kb_search as kb
from nika.memory import memory_store as ms


def _seed_domain(mem: Path) -> str:
    doc = (
        ms.default_header("user_profile")
        + "\n## 偏好与红线\n"
        + ms.format_atom_line(
            ms.Atom(
                id="m_aaaa1111",
                kind="preference",
                scope="global",
                status="active",
                updated="2026-12-16",
                text="保持原有偏好不变",
                raw="",
            )
        )
    )
    (mem / "domains").mkdir(parents=True)
    (mem / "domains" / "user_profile.md").write_text(doc, encoding="utf-8")
    return "m_aaaa1111"


def test_unknown_or_missing_memory_op_is_explicitly_rejected(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "memory"
    aid = _seed_domain(mem)
    res = ms.apply_ops(
        mem,
        "user_profile",
        [
            {"op": "DEPRECATE", "target_id": aid},
            {"op": "DELETE", "target_id": aid},
            {"target_id": aid},
        ],
    )
    assert res.archived == [] and res.updated == [] and res.added == []
    assert any("unknown_op:DEPRECATE" in r for r in res.rejected), res.rejected
    assert any("unknown_op:DELETE" in r for r in res.rejected), res.rejected
    assert any("unknown_op:MISSING" in r for r in res.rejected), res.rejected
    atoms = ms.load_domain(mem, "user_profile").atoms
    assert len(atoms) == 1 and atoms[0].status == "active"


def _write_mixed_corpus(root: Path) -> None:
    (root / "sub" / "node_modules" / "pkg").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "notes.md").write_text(
        "alpha evidence_token here\n", encoding="utf-8"
    )
    (root / "manifest.json").write_text(
        '{\n  "key": "evidence_token",\n  "n": 1\n}\n', encoding="utf-8"
    )
    (root / "trace.log").write_text(
        "line1\nevidence_token in log\n", encoding="utf-8"
    )
    (root / "config.toml").write_text(
        'name = "evidence_token"\n', encoding="utf-8"
    )
    (root / "binary.bin").write_bytes(b"\x00evidence_token\xff\x00")
    (root / ".git" / "config").write_text("evidence_token\n", encoding="utf-8")
    (root / "sub" / "node_modules" / "pkg" / "index.js").write_text(
        "const x = 'evidence_token';\n", encoding="utf-8"
    )


def test_literal_default_searches_non_markdown_text_matching_rg(
    tmp_path: Path,
) -> None:
    corpus = tmp_path.resolve()
    _write_mixed_corpus(corpus)
    src = kb.SearchSource(label="work", scope="wiki", root=corpus)
    opts = kb.LiteralOptions(context=0)

    rg_bin = kb.resolve_rg()
    assert rg_bin is not None
    gt = subprocess.run(
        [
            rg_bin,
            "--json",
            "--no-heading",
            "--no-ignore",
            "--hidden",
            "--glob",
            "!.git/**",
            "--glob",
            "!**/.git/**",
            "--glob",
            "!**/.git",
            "--glob",
            "!node_modules/**",
            "--glob",
            "!**/node_modules/**",
            "--glob",
            "!**/node_modules",
            "--fixed-strings",
            "--regexp",
            "evidence_token",
            "--",
            str(corpus),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    expected = kb._parse_rg_stream(gt.stdout, [(corpus, src)], 0)
    expected_pairs = sorted((h.relpath, h.line_number) for h in expected)
    assert ("manifest.json", 2) in expected_pairs

    for backend in ("rg", "python"):
        hits, _ = kb.literal_search(
            "evidence_token", [src], opts, backend=backend
        )
        got = sorted((h.relpath, h.line_number) for h in hits)
        assert got == expected_pairs, f"{backend}: {got} != {expected_pairs}"


def test_semantic_chunks_remain_markdown_only(tmp_path: Path) -> None:
    corpus = tmp_path.resolve()
    _write_mixed_corpus(corpus)
    src = kb.SearchSource(label="work", scope="wiki", root=corpus)
    chunks, _, _ = kb.collect_chunks(
        [src], cache_root=tmp_path / "cache", use_vectors=False
    )
    assert {c.relpath for c in chunks} == {"notes.md"}


def test_pruned_dirs_match_between_rg_and_python(tmp_path: Path) -> None:
    corpus = tmp_path.resolve()
    pruned = (
        ".pytest_cache/c.md",
        ".mypy_cache/m.txt",
        ".ruff_cache/r.log",
        ".svn/entries",
        ".hg/store",
        ".next/build.md",
        "pkg.egg-info/PKG-INFO",
        "sub/.git/config",
    )
    for rel in pruned:
        fp = corpus / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text("prune_probe_token\n", encoding="utf-8")
    (corpus / "src").mkdir()
    (corpus / "src" / "keep.txt").write_text(
        "prune_probe_token\n", encoding="utf-8"
    )

    src = kb.SearchSource(label="work", scope="wiki", root=corpus)
    hits_rg, _ = kb.literal_search(
        "prune_probe_token", [src], kb.LiteralOptions(context=0), backend="rg"
    )
    hits_py, _ = kb.literal_search(
        "prune_probe_token",
        [src],
        kb.LiteralOptions(context=0),
        backend="python",
    )
    assert [(h.relpath, h.line_number) for h in hits_rg] == [
        ("src/keep.txt", 1)
    ]
    assert [(h.relpath, h.line_number) for h in hits_py] == [
        ("src/keep.txt", 1)
    ]


def test_large_and_medium_files_stream_consistently_in_both_backends(
    tmp_path: Path,
) -> None:
    corpus = tmp_path.resolve()
    huge = corpus / "huge.log"
    huge.write_text(
        "size_probe_token header\n" + ("filler line\n" * 220_000),
        encoding="utf-8",
    )
    assert huge.stat().st_size > kb.MAX_LITERAL_FILE_BYTES
    medium_lines = [
        f"row {i}" + (" size_probe_token" if i in (2, 5) else "")
        for i in range(1, 2001)
    ]
    (corpus / "medium.txt").write_text(
        "\n".join(medium_lines) + "\n", encoding="utf-8"
    )

    src = kb.SearchSource(label="work", scope="wiki", root=corpus)
    opts = kb.LiteralOptions(context=2)
    hits_rg, _ = kb.literal_search(
        "size_probe_token", [src], opts, backend="rg"
    )
    hits_py, _ = kb.literal_search(
        "size_probe_token", [src], opts, backend="python"
    )

    assert [(h.relpath, h.line_number) for h in hits_rg] == [
        ("medium.txt", 2),
        ("medium.txt", 5),
    ]
    assert [(h.relpath, h.line_number) for h in hits_py] == [
        (h.relpath, h.line_number) for h in hits_rg
    ]
    for hr, hp in zip(hits_rg, hits_py, strict=True):
        assert hr.context_before == hp.context_before
        assert hr.context_after == hp.context_after


def test_late_nul_byte_skips_file_in_both_backends(tmp_path: Path) -> None:
    corpus = tmp_path.resolve()
    payload = (
        "edge_probe_token early line\n" + ("a" * 9000) + "\x00binary_tail\n"
    )
    (corpus / "late_nul.txt").write_bytes(payload.encode("utf-8"))
    (corpus / "clean.txt").write_text(
        "edge_probe_token clean\n", encoding="utf-8"
    )
    src = kb.SearchSource(label="work", scope="wiki", root=corpus)
    hits_rg, _ = kb.literal_search(
        "edge_probe_token", [src], kb.LiteralOptions(context=0), backend="rg"
    )
    hits_py, _ = kb.literal_search(
        "edge_probe_token",
        [src],
        kb.LiteralOptions(context=0),
        backend="python",
    )
    assert [(h.relpath, h.line_number) for h in hits_rg] == [("clean.txt", 1)]
    assert [(h.relpath, h.line_number) for h in hits_py] == [("clean.txt", 1)]


def test_utf16_bom_text_matches_line_numbers_in_both_backends(
    tmp_path: Path,
) -> None:
    corpus = tmp_path.resolve()
    text = "# 标题\n第二行包含 utf16_probe_token 关键字\n第三行结尾\n"
    (corpus / "le.txt").write_bytes(b"\xff\xfe" + text.encode("utf-16-le"))
    (corpus / "be.txt").write_bytes(b"\xfe\xff" + text.encode("utf-16-be"))
    src = kb.SearchSource(label="work", scope="wiki", root=corpus)
    hits_rg, _ = kb.literal_search(
        "utf16_probe_token", [src], kb.LiteralOptions(context=1), backend="rg"
    )
    hits_py, _ = kb.literal_search(
        "utf16_probe_token",
        [src],
        kb.LiteralOptions(context=1),
        backend="python",
    )
    assert sorted((h.relpath, h.line_number) for h in hits_rg) == [
        ("be.txt", 2),
        ("le.txt", 2),
    ]
    assert sorted((h.relpath, h.line_number) for h in hits_py) == [
        ("be.txt", 2),
        ("le.txt", 2),
    ]
