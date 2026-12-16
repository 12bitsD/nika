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
