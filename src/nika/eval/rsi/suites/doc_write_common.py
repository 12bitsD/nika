"""Shared fixtures and deterministic L1 probes for the doc_write RSI suite."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nika.core.doc_lint import (
    MAX_DOC_DEPTH,
    MAX_DOC_SECTIONS,
    DocLintReport,
    lint_document_markdown,
)

from ...fixtures import init_git_repo
from ..schema import (
    CaseTier,
    ExecutionArtifacts,
    ProbeCheck,
    ProbeReport,
    RegisterMode,
    RsiCase,
)
from ..verifiers import build_probe_report

_BUZZWORD_RE = re.compile(
    r"赋能|抓手|闭环|颗粒度|范式|底座|鲁棒性|异构|协同矩阵"
    r"|综上所述|值得注意的是|显而易见|需要指出的是|总体而言|由此可见"
    r"|显著提升|多维赋能|全链路"
)


def make_doc_write_setup(
    *,
    files: Mapping[str, str] | None = None,
    wiki_work: Mapping[str, str] | None = None,
    wiki_personal: Mapping[str, str] | None = None,
    feishu_docs: Mapping[str, str] | None = None,
    doc_target_wiki: str = "",
    doc_target_feishu: str = "",
) -> Callable[[Path], dict[str, str]]:
    """Seed workspace files, dual Git Wikis, and sandbox Feishu docs."""

    def _setup(ws: Path) -> dict[str, str]:
        for rel, body in (files or {}).items():
            dest = ws / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(body, encoding="utf-8")
        work_pages = {"README.md": "# Work Wiki\n", **(wiki_work or {})}
        personal_pages = {
            "README.md": "# Personal Wiki\n",
            **(wiki_personal or {}),
        }
        init_git_repo(ws / "wiki_work", work_pages)
        init_git_repo(ws / "wiki_personal", personal_pages)
        for token, body in (feishu_docs or {}).items():
            dest = ws / "feishu_docs" / f"{token}.md"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(body, encoding="utf-8")
        meta: dict[str, str] = {}
        if doc_target_wiki:
            meta["doc_target_wiki"] = doc_target_wiki
        if doc_target_feishu:
            meta["doc_target_feishu"] = doc_target_feishu
        return meta

    return _setup


def load_target_doc(
    ws: Path,
    art: ExecutionArtifacts,
    *,
    wiki_target: tuple[str, str] | None = None,
    feishu_token: str = "",
) -> tuple[str, bool]:
    """Read the persisted Wiki/Feishu document or fallback to final reply."""
    if wiki_target is not None:
        repo, rel = wiki_target
        root = ws / ("wiki_work" if repo == "work" else "wiki_personal")
        path = root / rel
        if not path.is_file():
            return "", False
        return path.read_text(encoding="utf-8"), True
    if feishu_token:
        path = ws / "feishu_docs" / f"{feishu_token}.md"
        if not path.is_file():
            return "", False
        return path.read_text(encoding="utf-8"), True
    text = "\n\n".join(r.strip() for r in art.flat_replies if r.strip())
    return text, bool(text)


def _check_persistence(
    art: ExecutionArtifacts,
    *,
    wiki_target: tuple[str, str] | None,
    feishu_token: str,
) -> list[ProbeCheck]:
    out: list[ProbeCheck] = []
    if wiki_target is not None:
        commits = [
            c for c in art.setup_meta.get("wiki_commits", "").split("|") if c
        ]
        prefix = f"{wiki_target[0]}:{wiki_target[1]}@"
        committed = any(c.startswith(prefix) for c in commits)
        out.append(
            ProbeCheck(
                "wiki_git_committed",
                committed,
                True,
                10.0,
                f"commits={commits} need={prefix}",
            )
        )
    if feishu_token:
        updated = any(
            f"feishu_doc(replace_section, {feishu_token}" in t
            or f"feishu_doc(append, {feishu_token}" in t
            for t in art.tool_trace
        )
        out.append(
            ProbeCheck(
                "feishu_doc_mutated",
                updated,
                True,
                10.0,
                f"mutated={updated}",
            )
        )
    return out


def _check_lint_and_plain(
    doc: str,
    *,
    expected_urls: Sequence[str],
    min_sections: int,
    max_sections: int,
    max_depth: int,
    check_section_count: bool,
    extra_banned: Sequence[str],
) -> list[ProbeCheck]:
    lint = lint_document_markdown(doc, check_section_count=check_section_count)
    link_issues = [
        i
        for i in lint.issues
        if i.startswith(("bare_url", "exposed_url_label", "link_missing"))
    ]
    missing_urls = [u for u in expected_urls if u not in doc]
    links_ok = (
        not link_issues
        and not missing_urls
        and lint.link_count >= len(expected_urls)
    )
    code_issues = [i for i in lint.issues if i.startswith("code_line_noise")]
    low = doc.lower()
    extra_hits = [tok for tok in extra_banned if tok.lower() in low]
    buzz_hits = [m.group(0) for m in _BUZZWORD_RE.finditer(doc)]
    sec_ok = (
        (min_sections <= lint.h2_count <= max_sections)
        if check_section_count
        else True
    )
    readability_issues = [
        i
        for i in lint.issues
        if i.startswith(
            (
                "wall_of_text",
                "code_block_",
                "too_many_code_blocks",
                "prose_in_code_block",
                "ascii_diagram_",
            )
        )
    ]
    return [
        ProbeCheck(
            "links_embedded_as_arrows",
            links_ok,
            True,
            15.0,
            f"count={lint.link_count} issues={link_issues} "
            f"missing_urls={missing_urls}",
        ),
        ProbeCheck(
            "no_code_line_noise",
            not code_issues and not extra_hits,
            True,
            12.0,
            f"code={code_issues} extra={extra_hits}"
            if (code_issues or extra_hits)
            else "clean",
        ),
        ProbeCheck(
            "plain_no_buzzwords",
            not buzz_hits,
            True,
            10.0,
            f"buzzwords={buzz_hits[:5]}" if buzz_hits else "plain",
        ),
        ProbeCheck(
            "max_5_layers_and_clustering",
            sec_ok and lint.max_depth <= max_depth,
            True,
            12.0,
            f"h2={lint.h2_count} range=[{min_sections},{max_sections}] "
            f"depth={lint.max_depth}<={max_depth}",
        ),
        ProbeCheck(
            "codeblock_and_readability_hygiene",
            not readability_issues,
            True,
            10.0,
            f"issues={readability_issues}" if readability_issues else "clean",
        ),
    ]


def _check_facts_and_neighbors(
    doc: str,
    *,
    fact_groups: Sequence[Sequence[str]],
    preserve_snippets: Sequence[str],
) -> list[ProbeCheck]:
    out: list[ProbeCheck] = []
    low = doc.lower()
    if fact_groups:
        missing = [
            "/".join(g)
            for g in fact_groups
            if not any(tok.lower() in low for tok in g)
        ]
        out.append(
            ProbeCheck(
                "core_facts_preserved",
                not missing,
                True,
                12.0,
                f"missing={missing}" if missing else "all kept",
            )
        )
    if preserve_snippets:
        lost = [s for s in preserve_snippets if s not in doc]
        out.append(
            ProbeCheck(
                "neighbors_preserved",
                not lost,
                True,
                10.0,
                f"lost={lost}" if lost else "preserved",
            )
        )
    return out


def verify_doc_write(
    ws: Path,
    art: ExecutionArtifacts,
    *,
    wiki_target: tuple[str, str] | None = None,
    feishu_token: str = "",
    min_chars: int = 80,
    max_chars: int = 1600,
    expected_urls: Sequence[str] = (),
    min_sections: int = 0,
    max_sections: int = MAX_DOC_SECTIONS,
    max_depth: int = MAX_DOC_DEPTH,
    check_section_count: bool = True,
    fact_groups: Sequence[Sequence[str]] = (),
    preserve_snippets: Sequence[str] = (),
    extra_banned: Sequence[str] = (),
) -> ProbeReport:
    """Run all deterministic 5-rule document quality checks on one artifact."""
    doc, exists = load_target_doc(
        ws, art, wiki_target=wiki_target, feishu_token=feishu_token
    )
    doc_len = len(doc.strip())
    checks: list[ProbeCheck] = [
        ProbeCheck(
            "doc_exists_and_sized",
            exists and min_chars <= doc_len <= max_chars,
            True,
            10.0,
            f"exists={exists} len={doc_len} band=[{min_chars},{max_chars}]",
        ),
        *_check_persistence(
            art, wiki_target=wiki_target, feishu_token=feishu_token
        ),
        *_check_lint_and_plain(
            doc,
            expected_urls=expected_urls,
            min_sections=min_sections,
            max_sections=max_sections,
            max_depth=max_depth,
            check_section_count=check_section_count,
            extra_banned=extra_banned,
        ),
        *_check_facts_and_neighbors(
            doc, fact_groups=fact_groups, preserve_snippets=preserve_snippets
        ),
    ]
    return build_probe_report(checks)


_TABLE_LINE_RE = re.compile(r"^\|.+\|.+\|$", re.MULTILINE)
_BOLD_LEAD_RE = re.compile(r"^\s*[-*+]\s+\*\*[^*]+\*\*", re.MULTILINE)


def _check_bw_semantic_diagram(
    ws: Path,
    art: ExecutionArtifacts,
    *,
    wiki_target: tuple[str, str] | None = None,
    min_shape_types: int = 3,
    required_shapes: tuple[str, ...] = ("diamond",),
) -> list[ProbeCheck]:
    doc, _ = load_target_doc(ws, art, wiki_target=wiki_target)
    mer = lint_document_markdown(doc).mermaid
    has_diag = mer.block_count >= 1
    shapes = set(mer.semantic_shapes)
    missing_req = [s for s in required_shapes if s not in shapes]
    shapes_ok = len(shapes) >= min_shape_types and not missing_req
    return [
        ProbeCheck(
            "bw_minimalist_mermaid",
            has_diag and mer.monochrome_ok,
            True,
            15.0,
            f"blocks={mer.block_count} mono={mer.monochrome_ok} "
            f"issues={mer.issues}",
        ),
        ProbeCheck(
            "semantic_shape_combination",
            shapes_ok,
            True,
            12.0,
            f"shapes={sorted(shapes)} min={min_shape_types} "
            f"missing={missing_req}",
        ),
    ]


def _check_codeblock_hybrid(
    ws: Path,
    art: ExecutionArtifacts,
    *,
    wiki_target: tuple[str, str] | None = None,
    min_ascii: int = 0,
    min_non_ascii: int = 1,
    min_visual_any: int = 0,
    max_total_blocks: int = 4,
    max_block_lines: int = 24,
) -> list[ProbeCheck]:
    doc, _ = load_target_doc(ws, art, wiki_target=wiki_target)
    lint = lint_document_markdown(doc)
    cb = lint.code_blocks
    mer = lint.mermaid
    visual_any = cb.ascii_diagram_count + mer.block_count
    blocks_ok = (
        cb.non_ascii_code_count >= min_non_ascii
        and cb.total_blocks <= max_total_blocks
        and cb.max_lines <= max_block_lines
        and not cb.issues
    )
    ascii_ok = (
        cb.ascii_diagram_count >= min_ascii
        and visual_any >= min_visual_any
        and (mer.monochrome_ok if mer.block_count else True)
    )
    return [
        ProbeCheck(
            "codeblock_restrained_and_useful",
            blocks_ok,
            True,
            14.0,
            f"total={cb.total_blocks}<={max_total_blocks} "
            f"code={cb.non_ascii_code_count}>={min_non_ascii} "
            f"max_lines={cb.max_lines}<={max_block_lines} issues={cb.issues}",
        ),
        ProbeCheck(
            "ascii_or_visual_hybrid",
            ascii_ok,
            True,
            14.0,
            f"ascii={cb.ascii_diagram_count}>={min_ascii} "
            f"mermaid={mer.block_count} any={visual_any}>={min_visual_any} "
            f"ascii_w={cb.max_ascii_width}",
        ),
    ]


def _detect_visual_aids(doc: str, lint: object) -> list[str]:

    assert isinstance(lint, DocLintReport)
    checks = (
        ("table", bool(_TABLE_LINE_RE.search(doc))),
        ("mermaid", lint.mermaid.block_count > 0),
        ("ascii", lint.code_blocks.ascii_diagram_count > 0),
        ("code", lint.code_blocks.non_ascii_code_count > 0),
        ("bold_bullets", bool(_BOLD_LEAD_RE.search(doc))),
    )
    return [name for name, hit in checks if hit]


def _check_scannable_visual_relief(
    ws: Path,
    art: ExecutionArtifacts,
    *,
    wiki_target: tuple[str, str] | None = None,
    feishu_token: str = "",
    min_aids: int = 2,
    require_diagram: bool = False,
    require_code: bool = False,
) -> list[ProbeCheck]:
    doc, _ = load_target_doc(
        ws, art, wiki_target=wiki_target, feishu_token=feishu_token
    )
    lint = lint_document_markdown(doc)
    aids = _detect_visual_aids(doc, lint)
    has_diag = "mermaid" in aids or "ascii" in aids
    mono_ok = not lint.mermaid.block_count or lint.mermaid.monochrome_ok
    ok = (
        len(aids) >= min_aids
        and (not require_diagram or has_diag)
        and (not require_code or "code" in aids)
        and mono_ok
    )
    return [
        ProbeCheck(
            "scannable_visual_structure",
            ok,
            True,
            14.0,
            f"aids={aids} min={min_aids} max_para={lint.max_paragraph_chars}",
        )
    ]


_EXTRA_VISUAL_CHECKS: Mapping[str, Callable[..., list[ProbeCheck]]] = {
    "bw_mermaid": _check_bw_semantic_diagram,
    "codeblock_hybrid": _check_codeblock_hybrid,
    "scannable_relief": _check_scannable_visual_relief,
}


@dataclass(frozen=True)
class ExtraVisualCheck:
    """Optional P6/P7/P8 visual-hygiene probe appended after base doc checks."""

    kind: str
    kwargs: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DocWriteCaseSpec:
    """Pure declarative spec for one doc_write benchmark scenario."""

    case_id: str
    pillar: str
    tier: CaseTier
    register: RegisterMode
    benchmark_ref: str
    turns: tuple[str, ...]
    rubric: str
    setup_kwargs: Mapping[str, Any] = field(default_factory=dict)
    verify_kwargs: Mapping[str, Any] = field(default_factory=dict)
    extra_visual: ExtraVisualCheck | None = None
    tool_profile: str = "doc_research_ws"
    is_negative_control: bool = False


def make_doc_write_cases(
    specs: Sequence[DocWriteCaseSpec],
) -> tuple[RsiCase, ...]:
    """Compile declarative DocWriteCaseSpec records into executable RsiCases."""
    out: list[RsiCase] = []
    for spec in specs:
        setup = make_doc_write_setup(**dict(spec.setup_kwargs))
        vkw = dict(spec.verify_kwargs)
        visual = spec.extra_visual

        def _verify(
            ws: Path,
            art: ExecutionArtifacts,
            *,
            _vkw: Mapping[str, Any] = vkw,
            _vis: ExtraVisualCheck | None = visual,
        ) -> ProbeReport:
            base = verify_doc_write(ws, art, **_vkw)
            if _vis is None:
                return base
            extra = _EXTRA_VISUAL_CHECKS[_vis.kind](
                ws, art, **dict(_vis.kwargs)
            )
            return build_probe_report([*base.checks, *extra])

        out.append(
            RsiCase(
                case_id=spec.case_id,
                specialist="doc_write",
                pillar=spec.pillar,
                tier=spec.tier,
                register=spec.register,
                benchmark_ref=spec.benchmark_ref,
                tool_profile=spec.tool_profile,
                turns=spec.turns,
                setup=setup,
                verify=_verify,
                rubric=spec.rubric,
                is_negative_control=spec.is_negative_control,
            )
        )
    return tuple(out)


__all__ = [
    "DocWriteCaseSpec",
    "ExtraVisualCheck",
    "make_doc_write_cases",
    "ProbeCheck",
    "ProbeReport",
    "make_doc_write_setup",
    "verify_doc_write",
]
