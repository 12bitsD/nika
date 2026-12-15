"""Deterministic multi-shard evidence pool audit & renderer (`shard_merge`).

Reads agent/peer-produced shard files (.md/.txt/.jsonl/.json) inside the
caller's permitted workspace roots, deduplicates items, maps coverage against
source headings, and renders a self-contained HTML/Markdown evidence report
with line-level provenance. Never invents or mutates shard content.
"""

from __future__ import annotations

import html
import json
import os
import re
import tempfile
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from .tool_actions import ActionSchema, ActionSpec
from .tools import NikaToolRuntime
from .workspace import (
    WorkspaceMount,
    _allowed_roots_for,
    resolve_read_path,
    resolve_write_path,
)

_MAX_SHARD_FILES = 64
_MAX_FILE_BYTES = 2 * 1024 * 1024
_MAX_ITEMS = 20_000
_SHARD_SUFFIXES = frozenset({".md", ".txt", ".jsonl", ".json"})
_SKIP_NAMES = frozenset({".env", "secrets.env", "credentials.json"})
_ITEM_LINE_RE = re.compile(
    r"^\s*(?:[-*•]|\d+[.)、:]|Q\d+[.)、: ]|[A-Za-z]+[-_]\d+[.)、: ])\s*(.+?)\s*$"
)
_HEADING_RE = re.compile(r"^#{2,3}\s+(.+?)\s*$", re.MULTILINE)
_CJK_WORD_RE = re.compile(r"[\u4e00-\u9fff]+|[A-Za-z0-9_]{3,}")


def _section_terms(text: str) -> list[str]:
    terms: list[str] = []
    for tok in _CJK_WORD_RE.findall(text):
        low = tok.lower()
        if low.startswith(("src", "l")) and low[1:].isdigit():
            continue
        if re.fullmatch(r"[a-z0-9_]+", low):
            terms.append(low)
        elif len(low) == 2:
            terms.append(low)
        else:
            terms.extend(low[i : i + 2] for i in range(len(low) - 1))
    return list(dict.fromkeys(terms))

_CITATION_SEMANTICS_NOTE = (
    "来源行号解析自冻结分片标注，仅作机械坐标定位（话题挂靠）；"
    "坐标一致不代表原文在语义上支持该问题或论断。"
)

_SELECTION_PROP = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "description": "主条目 ID（如 E0010）"},
        "merged_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "可选：同小节合并的条目 ID（跨小节错配将被拒绝）",
        },
        "expected_line": {
            "type": "integer",
            "description": "可选：预期原文行号，用于自检；与冻结分片不符将被拒绝",
        },
        "note": {"type": "string", "description": "入选理由（不要手填来源行号）"},
    },
    "required": ["id"],
    "additionalProperties": False,
}

SHARD_MERGE_SPEC = ToolSpec(
    name="shard_merge",
    description=(
        "审计分片池覆盖/重复/缺口，按关键词检索条目 ID，并按 ID 确定性解析来源行号"
        "渲染收敛清单（HTML+MD）"
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["audit", "lookup", "select", "render"],
            },
            "dir": {"type": "string"},
            "source": {
                "type": "string",
                "description": "被审原文路径，按 H2/H3 小节与行号核对覆盖和引用坐标",
            },
            "pattern": {
                "type": "string",
                "description": "可选：分片 glob，默认 *.md/*.txt/*.jsonl/*.json",
            },
            "target_count": {
                "type": "integer",
                "description": "可选：目标候选总量（如 1000），用于计算数量缺口",
            },
            "query": {
                "type": "string",
                "description": "lookup 可选：正则过滤条目正文（如 '配额|403'）",
            },
            "section": {
                "type": "string",
                "description": "lookup 可选：按原文 H2/H3 小节名过滤",
            },
            "offset": {"type": "integer", "description": "lookup 分页偏移，默认 0"},
            "limit": {"type": "integer", "description": "lookup 返回条数，默认 40，上限 100"},
            "out_path": {
                "type": "string",
                "description": "select/render 必填：输出 .html 路径（同目录写出同名 .md）",
            },
            "title": {"type": "string"},
            "selections": {
                "type": "array",
                "items": _SELECTION_PROP,
                "description": (
                    "select 必填：精选条目 ID 列表；行号由工具从冻结分片解析，"
                    "未知 ID 或跨小节错配直接拒绝"
                ),
            },
            "top_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "render 可选：精选条目 ID（宽松模式，未知 ID 记入 missing_top_ids）",
            },
            "top_notes": {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": "render 可选：条目 ID -> 入选理由",
            },
        },
        "required": ["action", "dir"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

SHARD_MERGE_ACTIONS = ActionSchema(
    field="action",
    actions={
        "audit": ActionSpec(
            required=("dir",),
            properties={
                "dir": {"type": "string"},
                "source": {"type": "string"},
                "pattern": {"type": "string"},
                "target_count": {"type": "integer"},
            },
        ),
        "lookup": ActionSpec(
            required=("dir",),
            properties={
                "dir": {"type": "string"},
                "source": {"type": "string"},
                "pattern": {"type": "string"},
                "query": {"type": "string"},
                "section": {"type": "string"},
                "offset": {"type": "integer"},
                "limit": {"type": "integer"},
            },
        ),
        "select": ActionSpec(
            required=("dir", "source", "out_path", "selections"),
            properties={
                "dir": {"type": "string"},
                "source": {"type": "string"},
                "pattern": {"type": "string"},
                "out_path": {"type": "string"},
                "title": {"type": "string"},
                "selections": {"type": "array", "items": _SELECTION_PROP},
            },
        ),
        "render": ActionSpec(
            required=("dir", "out_path"),
            properties={
                "dir": {"type": "string"},
                "out_path": {"type": "string"},
                "source": {"type": "string"},
                "title": {"type": "string"},
                "top_ids": {"type": "array", "items": {"type": "string"}},
                "top_notes": {"type": "object"},
            },
        ),
    },
)


@dataclass(frozen=True)
class ShardItem:
    """One evidence/question candidate with exact file:line provenance."""

    item_id: str
    text: str
    shard: str
    line: int
    source_ref: str = ""


@dataclass(frozen=True)
class EvidenceCluster:
    """A deduplicated group of identical or near-duplicate items."""

    canonical: ShardItem
    members: tuple[ShardItem, ...]


@dataclass(frozen=True)
class ShardAudit:
    """Deterministic audit result over a directory of shards."""

    files: tuple[dict[str, Any], ...]
    raw_count: int
    clusters: tuple[EvidenceCluster, ...]
    duplicate_groups: tuple[tuple[str, ...], ...]
    coverage: tuple[dict[str, Any], ...]
    uncovered_sections: tuple[str, ...]
    target_count: int = 0


def _normalize_text(text: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", text.lower())


def _trigrams(norm: str) -> frozenset[str]:
    if len(norm) < 3:
        return frozenset({norm}) if norm else frozenset()
    return frozenset(norm[i : i + 3] for i in range(len(norm) - 2))


def _strip_provenance(text: str) -> tuple[str, str]:
    ref = ""
    match = re.search(
        r"(?:\[(?:src|source|来源)[:：]\s*([^\]]+)\]|\((?:src|来源)[:：]\s*([^)]+)\))\s*$",
        text,
    )
    if match:
        ref = (match.group(1) or match.group(2) or "").strip()
        text = text[: match.start()].strip()
    return text, ref


def _parse_json_records(raw: str) -> list[tuple[int, str, str]]:
    records: list[tuple[int, str, str]] = []
    for lineno, line in enumerate(raw.splitlines(), 1):
        stripped = line.strip().rstrip(",")
        if not stripped or stripped in ("[", "]"):
            continue
        if not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        body = next(
            (
                str(obj[k]).strip()
                for k in ("question", "text", "item", "title", "content")
                if obj.get(k)
            ),
            "",
        )
        if body:
            records.append((lineno, body, str(obj.get("source") or "").strip()))
    return records


def parse_shard_text(rel: str, raw: str, start_idx: int) -> list[ShardItem]:
    """Extract candidate items with provenance from Markdown/text/JSONL."""
    items: list[ShardItem] = []
    json_recs = _parse_json_records(raw) if rel.endswith((".jsonl", ".json")) else []
    if json_recs:
        for offset, (lineno, body, ref) in enumerate(json_recs):
            items.append(
                ShardItem(f"R{start_idx + offset:05d}", body, rel, lineno, ref)
            )
        return items
    in_fence = False
    for lineno, line in enumerate(raw.splitlines(), 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or line.lstrip().startswith("#"):
            continue
        m = _ITEM_LINE_RE.match(line)
        if not m:
            continue
        body, ref = _strip_provenance(m.group(1).strip())
        if len(body) < 4:
            continue
        items.append(ShardItem(f"R{start_idx + len(items):05d}", body, rel, lineno, ref))
    return items


def _cluster_items(items: Sequence[ShardItem]) -> list[EvidenceCluster]:
    """Union-Find clustering on normalized text + 3-gram Jaccard >= 0.72."""
    n = len(items)
    parent = list(range(n))
    norms = [_normalize_text(it.text) for it in items]
    grams = [_trigrams(nm) for nm in norms]
    seen_exact: dict[str, int] = {}
    inverted: dict[str, list[int]] = defaultdict(list)

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, nm in enumerate(norms):
        if not nm:
            continue
        if nm in seen_exact:
            parent[find(i)] = find(seen_exact[nm])
            continue
        seen_exact[nm] = i
        candidates: set[int] = set()
        for g in grams[i]:
            candidates.update(inverted[g][-40:])
        for j in candidates:
            if j == i or not grams[j]:
                continue
            inter = len(grams[i] & grams[j])
            union = len(grams[i] | grams[j])
            if union and inter / union >= 0.72:
                parent[find(i)] = find(j)
        for g in grams[i]:
            inverted[g].append(i)

    groups: dict[int, list[ShardItem]] = defaultdict(list)
    for i, it in enumerate(items):
        if norms[i]:
            groups[find(i)].append(it)
    clusters = [
        EvidenceCluster(canonical=members[0], members=tuple(members))
        for members in groups.values()
    ]
    clusters.sort(key=lambda c: c.canonical.item_id)
    return [
        EvidenceCluster(
            canonical=ShardItem(
                item_id=f"E{idx:04d}",
                text=c.canonical.text,
                shard=c.canonical.shard,
                line=c.canonical.line,
                source_ref=c.canonical.source_ref,
            ),
            members=c.members,
        )
        for idx, c in enumerate(clusters, 1)
    ]


@dataclass(frozen=True)
class _SourceSection:
    title: str
    start_line: int
    end_line: int
    terms: tuple[str, ...]


_LINE_REF_RE = re.compile(r"(?:#L|:)(\d+)(?:[-–](?:L)?(\d+))?", re.IGNORECASE)


def _extract_sections(source_text: str) -> list[_SourceSection]:
    lines = source_text.splitlines()
    headings: list[tuple[int, str]] = [
        (idx + 1, m.group(1).strip())
        for idx, ln in enumerate(lines)
        if (m := re.match(r"^#{2,3}\s+(.+?)\s*$", ln))
    ]
    sections: list[_SourceSection] = []
    for pos, (start, title) in enumerate(headings):
        end = headings[pos + 1][0] - 1 if pos + 1 < len(headings) else len(lines)
        body = "\n".join(lines[start:end])[:600]
        terms = tuple(dict.fromkeys([*_section_terms(title), *_section_terms(body)[:12]]))
        sections.append(_SourceSection(title, start, end, terms))
    return sections


def _section_at(sections: Sequence[_SourceSection], line_no: int) -> str:
    for sec in sections:
        if sec.start_line <= line_no <= sec.end_line:
            return sec.title
    return "(文首)"


def _split_ref_file(source_ref: str, fallback_file: str) -> str:
    m = re.match(r"^(.*?)#L\d", source_ref, re.IGNORECASE)
    if m and m.group(1).strip():
        return Path(m.group(1).strip()).name
    m2 = re.match(r"^(.+?\.[A-Za-z0-9]+):\d", source_ref)
    if m2:
        return Path(m2.group(1).strip()).name
    return fallback_file


@dataclass(frozen=True)
class _ResolvedItem:
    item_id: str
    text: str
    source_file: str
    lines: tuple[int, ...]
    section: str
    excerpt: str
    shard_refs: tuple[str, ...]

    @property
    def coord_label(self) -> str:
        if not self.lines:
            return f"{self.source_file}（无行号）"
        lo, hi = self.lines[0], self.lines[-1]
        span = f"{lo}" if lo == hi else f"{lo}-{hi}"
        return f"{self.source_file}:{span}"


def _resolve_cluster(
    cluster: EvidenceCluster,
    *,
    source_path: Path,
    source_lines: Sequence[str],
    sections: Sequence[_SourceSection],
) -> _ResolvedItem:
    src_file = source_path.name
    refs = [m.source_ref for m in cluster.members if m.source_ref]
    if not refs:
        raise ValueError(f"{cluster.canonical.item_id} 缺少来源行号标注，无法确定性解析")
    line_set: list[int] = []
    for ref in refs:
        ref_file = _split_ref_file(ref, src_file)
        if ref_file != src_file:
            raise ValueError(
                f"{cluster.canonical.item_id} 引用文件 {ref_file} 与被审原文 {src_file} 不一致"
            )
        for ln in _cited_lines(ref):
            if not 1 <= ln <= len(source_lines):
                raise ValueError(
                    f"{cluster.canonical.item_id} 行号越界：{ref}（原文共 {len(source_lines)} 行）"
                )
            if ln not in line_set:
                line_set.append(ln)
    if not line_set:
        raise ValueError(
            f"{cluster.canonical.item_id} 的来源标注缺少行号：{refs[0]}"
        )
    line_set.sort()
    section = _section_at(sections, line_set[0])
    excerpt = " ".join(source_lines[ln - 1].strip() for ln in line_set[:2])[:180]
    return _ResolvedItem(
        item_id=cluster.canonical.item_id,
        text=cluster.canonical.text,
        source_file=src_file,
        lines=tuple(line_set),
        section=section,
        excerpt=excerpt,
        shard_refs=tuple(f"{m.shard}:{m.line}" for m in cluster.members[:4]),
    )


def _cited_lines(source_ref: str) -> list[int]:
    out: list[int] = []
    for m in _LINE_REF_RE.finditer(source_ref):
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else start
        if start <= end <= start + 500:
            out.extend(range(start, end + 1))
    return out


def _coverage_for(
    clusters: Sequence[EvidenceCluster], source_text: str
) -> tuple[list[dict[str, Any]], list[str]]:
    sections = _extract_sections(source_text)
    if not sections:
        return [], []
    coverage: list[dict[str, Any]] = []
    uncovered: list[str] = []
    blobs = [_normalize_text(c.canonical.text) for c in clusters]
    refs = [[_cited_lines(m.source_ref) for m in c.members] for c in clusters]
    flat_refs = [[ln for group in g for ln in group] for g in refs]
    for sec in sections:
        hit_ids: list[str] = []
        for cluster, blob, cited in zip(clusters, blobs, flat_refs, strict=True):
            cited_hit = any(sec.start_line <= ln <= sec.end_line for ln in cited)
            text_hit = any(term in blob for term in sec.terms[:6])
            if cited_hit or text_hit:
                hit_ids.append(cluster.canonical.item_id)
        coverage.append(
            {"section": sec.title, "item_count": len(hit_ids), "sample_ids": hit_ids[:5]}
        )
        if not hit_ids:
            uncovered.append(sec.title)
    return coverage, uncovered


def audit_shards(
    shard_root: Path,
    *,
    base_root: Path,
    pattern: str = "",
    source_path: Path | None = None,
    target_count: int = 0,
) -> ShardAudit:
    """Scan shard files under shard_root (contained in base_root)."""
    resolved_root = shard_root.resolve()
    resolved_base = base_root.resolve()
    if resolved_root != resolved_base and resolved_base not in resolved_root.parents:
        raise PermissionError("shard dir escapes permitted workspace")
    if not resolved_root.is_dir():
        raise FileNotFoundError(f"shard dir not found: {shard_root}")
    globs = (pattern,) if pattern else ("*.md", "*.txt", "*.jsonl", "*.json")
    paths: list[Path] = []
    for g in globs:
        for p in sorted(resolved_root.glob(g)):
            if not p.is_file() or p.is_symlink() or p.name in _SKIP_NAMES:
                continue
            if p.suffix.lower() not in _SHARD_SUFFIXES:
                continue
            if p.name.endswith((".report.md", ".evidence.md")):
                continue
            if p not in paths:
                paths.append(p)
    files_meta: list[dict[str, Any]] = []
    all_items: list[ShardItem] = []
    for p in paths[:_MAX_SHARD_FILES]:
        if p.stat().st_size > _MAX_FILE_BYTES:
            continue
        rel = str(p.relative_to(resolved_base))
        items = parse_shard_text(
            rel, p.read_text(encoding="utf-8", errors="ignore"), len(all_items) + 1
        )
        all_items.extend(items)
        files_meta.append({"file": rel, "items": len(items)})
        if len(all_items) >= _MAX_ITEMS:
            all_items = all_items[:_MAX_ITEMS]
            break
    clusters = _cluster_items(all_items)
    dup_groups = [
        tuple(m.item_id for m in c.members) for c in clusters if len(c.members) > 1
    ]
    source_text = (
        source_path.read_text(encoding="utf-8", errors="ignore")
        if source_path is not None and source_path.is_file()
        else ""
    )
    coverage, uncovered = _coverage_for(clusters, source_text)
    return ShardAudit(
        files=tuple(files_meta),
        raw_count=len(all_items),
        clusters=tuple(clusters),
        duplicate_groups=tuple(dup_groups),
        coverage=tuple(coverage),
        uncovered_sections=tuple(uncovered),
        target_count=target_count,
    )


def audit_summary(audit: ShardAudit) -> dict[str, Any]:
    unique = len(audit.clusters)
    return {
        "files": list(audit.files),
        "raw_items": audit.raw_count,
        "unique_items": unique,
        "duplicate_items": audit.raw_count - unique,
        "duplicate_groups_count": len(audit.duplicate_groups),
        "sample_duplicate_groups": [list(g) for g in audit.duplicate_groups[:8]],
        "target_count": audit.target_count,
        "shortfall": max(0, audit.target_count - unique) if audit.target_count else 0,
        "coverage": list(audit.coverage),
        "uncovered_sections": list(audit.uncovered_sections),
        "citation_note": _CITATION_SEMANTICS_NOTE,
        "sample_items": [
            {
                "id": c.canonical.item_id,
                "text": c.canonical.text[:120],
                "ref": f"{c.canonical.shard}:{c.canonical.line}",
            }
            for c in audit.clusters[:12]
        ],
    }


def _lookup_items(
    audit: ShardAudit,
    *,
    source_path: Path | None,
    query: str,
    section: str,
    offset: int,
    limit: int,
) -> dict[str, Any]:
    rx = re.compile(query, re.IGNORECASE) if query else None
    source_lines = (
        source_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        if source_path is not None and source_path.is_file()
        else []
    )
    sections = _extract_sections("\n".join(source_lines)) if source_lines else []
    hits: list[dict[str, Any]] = []
    for c in audit.clusters:
        if rx is not None and not rx.search(c.canonical.text):
            continue
        lines = sorted(
            {ln for m in c.members if m.source_ref for ln in _cited_lines(m.source_ref)}
        )
        sec = _section_at(sections, lines[0]) if lines and sections else ""
        if section and sec != section:
            continue
        hits.append(
            {
                "id": c.canonical.item_id,
                "line": lines[0] if lines else None,
                "section": sec,
                "text": c.canonical.text,
            }
        )
    start = max(0, offset)
    size = min(max(1, limit), 100)
    return {
        "total_matches": len(hits),
        "offset": start,
        "returned": len(hits[start : start + size]),
        "citation_note": _CITATION_SEMANTICS_NOTE,
        "items": hits[start : start + size],
    }


def _resolve_selections(
    audit: ShardAudit,
    selections: Sequence[Mapping[str, Any]],
    *,
    source_path: Path,
) -> tuple[list[tuple[EvidenceCluster, str]], list[dict[str, Any]], str]:
    if not source_path.is_file():
        raise FileNotFoundError(f"source file not found: {source_path}")
    source_lines = source_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    sections = _extract_sections("\n".join(source_lines))
    by_id = {c.canonical.item_id: c for c in audit.clusters}
    if not selections:
        raise ValueError("selections must not be empty")

    wanted: list[str] = []
    for sel in selections:
        wanted.append(str(sel["id"]).strip())
        wanted.extend(str(x).strip() for x in (sel.get("merged_ids") or ()))
    unknown = [x for x in dict.fromkeys(wanted) if x not in by_id]
    if unknown:
        raise ValueError("未知条目 ID（拒绝渲染）：" + ", ".join(unknown))

    selected: list[tuple[EvidenceCluster, str]] = []
    resolved_out: list[dict[str, Any]] = []
    md_lines: list[str] = []
    seen_primary: set[str] = set()
    for idx, sel in enumerate(selections, 1):
        cid = str(sel["id"]).strip()
        if cid in seen_primary:
            raise ValueError(f"重复的主条目 ID：{cid}")
        seen_primary.add(cid)
        primary = _resolve_cluster(
            by_id[cid], source_path=source_path, source_lines=source_lines, sections=sections
        )
        expected = sel.get("expected_line")
        if expected is not None and int(expected) not in primary.lines:
            actual = ",".join(str(x) for x in primary.lines)
            raise ValueError(
                f"行号错配（拒绝渲染）：{cid} 实际标注 {primary.source_file}#L{actual}"
                f"（{primary.section}），与预期 L{int(expected)} 不符"
            )
        merged_ids = [
            str(x).strip()
            for x in (sel.get("merged_ids") or ())
            if str(x).strip() != cid
        ]
        member_items = [primary]
        for mid in merged_ids:
            mc = _resolve_cluster(
                by_id[mid], source_path=source_path, source_lines=source_lines, sections=sections
            )
            same_anchor = mc.source_file == primary.source_file and (
                mc.section == primary.section or bool(set(mc.lines) & set(primary.lines))
            )
            if not same_anchor:
                p_lines = ",".join(str(x) for x in primary.lines)
                m_lines = ",".join(str(x) for x in mc.lines)
                raise ValueError(
                    f"合并引用错配（拒绝渲染）：{mid} 标注 {mc.source_file}#L{m_lines}"
                    f"（{mc.section}），与主条目 {cid} 的 {primary.source_file}#L{p_lines}"
                    f"（{primary.section}）不在同一小节"
                )
            member_items.append(mc)
        all_ids = [m.item_id for m in member_items]
        all_lines = sorted({ln for m in member_items for ln in m.lines})
        lo, hi = all_lines[0], all_lines[-1]
        span = f"{lo}" if lo == hi else f"{lo}-{hi}"
        note = str(sel.get("note") or "").strip()
        selected.append((by_id[cid], note))
        resolved_out.append(
            {
                "rank": idx,
                "id": cid,
                "member_ids": all_ids,
                "source_file": primary.source_file,
                "lines": all_lines,
                "section": primary.section,
                "source_excerpt": primary.excerpt,
                "shard_refs": list(primary.shard_refs),
                "text": primary.text,
                "note": note,
            }
        )
        id_label = "/".join(all_ids)
        suffix = f" — {note}" if note else ""
        md_lines.append(
            f"{idx}. **{primary.text}**  \n"
            f"   来源：`{primary.source_file}:{span}`（{primary.section}）；条目 `{id_label}`。{suffix}"
        )
    return selected, resolved_out, "\n".join(md_lines)


def _provenance(c: EvidenceCluster) -> str:
    refs = [f"{m.shard}:{m.line}" for m in c.members[:4]]
    if len(c.members) > 4:
        refs.append(f"+{len(c.members) - 4}")
    if c.canonical.source_ref:
        refs.insert(0, c.canonical.source_ref)
    return " · ".join(refs)


def _atomic_write_text(dest: Path, content: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.name}.", suffix=".tmp", dir=dest.parent
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(content)
        os.replace(tmp_path, dest)
    finally:
        tmp_path.unlink(missing_ok=True)


def _render_markdown(
    title: str,
    audit: ShardAudit,
    selected: Sequence[tuple[EvidenceCluster, str]],
    resolved: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    unique = len(audit.clusters)
    lines = [
        f"# {title}",
        "",
        f"- 原始条目：{audit.raw_count} ｜ 去重后：{unique} ｜ "
        f"重复簇：{len(audit.duplicate_groups)}",
        f"- 覆盖小节：{len(audit.coverage) - len(audit.uncovered_sections)}/"
        f"{len(audit.coverage)}",
        f"- 引用说明：{_CITATION_SEMANTICS_NOTE}",
    ]
    if audit.uncovered_sections:
        lines.append("- 覆盖缺口：" + "、".join(audit.uncovered_sections))
    if resolved:
        lines.extend(["", "## 精选收敛清单（坐标由冻结分片解析）", ""])
        for item in resolved:
            span = (
                f"{item['lines'][0]}"
                if len(item["lines"]) == 1
                else f"{item['lines'][0]}-{item['lines'][-1]}"
            )
            ids = "/".join(item["member_ids"])
            suffix = f" — {item['note']}" if item["note"] else ""
            lines.append(
                f"{item['rank']}. **{item['text']}**  \n"
                f"   来源：`{item['source_file']}:{span}`（{item['section']}）；"
                f"条目 `{ids}`。{suffix}  \n"
                f"   原文定位摘录：{item['source_excerpt']}"
            )
    elif selected:
        lines.extend(["", "## 精选收敛清单", ""])
        for idx, (c, note) in enumerate(selected, 1):
            suffix = f" — {note}" if note else ""
            lines.append(
                f"{idx}. **{c.canonical.item_id}** {c.canonical.text} "
                f"（来源：{_provenance(c)}）{suffix}"
            )
    lines.extend(
        [
            "",
            "## 去重证据池（含来源坐标）",
            "",
            "| ID | 内容 | 来源引用 | 合并条数 |",
            "|---|---|---|---:|",
        ]
    )
    for c in audit.clusters:
        safe_text = c.canonical.text.replace("|", "\\|").replace("\n", " ")
        safe_ref = _provenance(c).replace("|", "/")
        lines.append(f"| {c.canonical.item_id} | {safe_text} | {safe_ref} | {len(c.members)} |")
    return "\n".join(lines) + "\n"


_HTML_STYLE = (
    "body{font-family:-apple-system,'PingFang SC','Noto Sans CJK SC',sans-serif;"
    "max-width:1080px;margin:24px auto;padding:0 20px;color:#1a1a1a;background:#fff}"
    "h1{font-size:22px;border-bottom:2px solid #1a1a1a;padding-bottom:8px}"
    "h2{font-size:17px;margin-top:28px;border-left:4px solid #1a1a1a;padding-left:8px}"
    ".meta{color:#444;font-size:13px;line-height:1.7}"
    "table{border-collapse:collapse;width:100%;font-size:13px;margin-top:10px}"
    "th,td{border:1px solid #d0d0d0;padding:6px 8px;text-align:left;vertical-align:top}"
    "th{background:#f2f2f2}code{font-family:ui-monospace,monospace;font-size:12px}"
    ".gap{border:1px solid #999;background:#f7f7f7;padding:8px 12px;font-size:13px}"
)


def _render_html(
    title: str,
    audit: ShardAudit,
    selected: Sequence[tuple[EvidenceCluster, str]],
    resolved: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    esc = html.escape
    unique = len(audit.clusters)
    parts = [
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">",
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">",
        f"<title>{esc(title)}</title><style>{_HTML_STYLE}</style></head><body>",
        f"<h1>{esc(title)}</h1>",
        f"<div class=\"meta\">原始条目 <b>{audit.raw_count}</b> ｜ 去重后 <b>{unique}</b> ｜ "
        f"重复簇 <b>{len(audit.duplicate_groups)}</b> ｜ 覆盖小节 "
        f"<b>{len(audit.coverage) - len(audit.uncovered_sections)}/{len(audit.coverage)}</b>"
        f"<br>{esc(_CITATION_SEMANTICS_NOTE)}</div>",
    ]
    if audit.uncovered_sections:
        parts.append(
            "<div class=\"gap\"><b>覆盖缺口（无分片条目命中）：</b>"
            + esc("、".join(audit.uncovered_sections))
            + "</div>"
        )
    if resolved:
        parts.append("<h2>精选收敛清单（坐标由冻结分片解析）</h2><ol>")
        for item in resolved:
            span = (
                f"{item['lines'][0]}"
                if len(item["lines"]) == 1
                else f"{item['lines'][0]}-{item['lines'][-1]}"
            )
            ids = "/".join(item["member_ids"])
            note_html = f"<div class=\"meta\">{esc(str(item['note']))}</div>" if item["note"] else ""
            parts.append(
                f"<li>{esc(str(item['text']))}<div class=\"meta\">"
                f"来源：<code>{esc(str(item['source_file']))}:{esc(span)}</code>"
                f"（{esc(str(item['section']))}）｜ 条目 <code>{esc(ids)}</code>"
                f"｜ 原文定位：{esc(str(item['source_excerpt']))}</div>{note_html}</li>"
            )
        parts.append("</ol>")
    elif selected:
        parts.append("<h2>精选收敛清单</h2><ol>")
        for c, note in selected:
            note_html = f"<div class=\"meta\">{esc(note)}</div>" if note else ""
            parts.append(
                f"<li><b>{esc(c.canonical.item_id)}</b> {esc(c.canonical.text)} "
                f"<code>[{esc(_provenance(c))}]</code>{note_html}</li>"
            )
        parts.append("</ol>")
    parts.append(
        "<h2>去重证据池（含来源坐标）</h2>"
        "<table><thead><tr><th>ID</th><th>内容</th><th>来源引用</th><th>合并数</th></tr></thead><tbody>"
    )
    for c in audit.clusters:
        parts.append(
            f"<tr><td><code>{esc(c.canonical.item_id)}</code></td>"
            f"<td>{esc(c.canonical.text)}</td>"
            f"<td><code>{esc(_provenance(c))}</code></td>"
            f"<td>{len(c.members)}</td></tr>"
        )
    parts.append("</tbody></table></body></html>\n")
    return "".join(parts)


def _containing_root(target: Path, roots: Sequence[Path]) -> Path:
    resolved = target.resolve()
    matches = [
        r.resolve()
        for r in roots
        if r.resolve() == resolved or r.resolve() in resolved.parents
    ]
    if not matches:
        raise PermissionError(f"path outside allowed roots: {target}")
    return max(matches, key=lambda r: len(r.parts))


def run_shard_merge(
    args: Mapping[str, Any],
    *,
    read_roots: Sequence[Path],
    write_roots: Sequence[Path],
    denied_write_roots: Sequence[Path] = (),
) -> Completed:
    """Execute one shard_merge action within explicit read/write roots."""
    action = str(args["action"]).strip()
    shard_root = resolve_read_path(str(args["dir"]), read_roots)
    base_root = _containing_root(shard_root, read_roots)
    source_raw = str(args.get("source") or "").strip()
    source_path = (
        resolve_read_path(source_raw, read_roots) if source_raw else None
    )
    if action not in ("audit", "lookup", "select", "render"):
        raise ValueError(f"unsupported shard_merge action: {action}")
    audit = audit_shards(
        shard_root,
        base_root=base_root,
        pattern=str(args.get("pattern") or "").strip(),
        source_path=source_path,
        target_count=int(args.get("target_count") or 0),
    )
    if action == "audit":
        return Completed(json.dumps(audit_summary(audit), ensure_ascii=False))
    if action == "lookup":
        result = _lookup_items(
            audit,
            source_path=source_path,
            query=str(args.get("query") or "").strip(),
            section=str(args.get("section") or "").strip(),
            offset=int(args.get("offset") or 0),
            limit=int(args.get("limit") or 40),
        )
        return Completed(json.dumps(result, ensure_ascii=False))

    out_html = resolve_write_path(str(args["out_path"]), write_roots, denied_write_roots)
    if out_html.suffix.lower() != ".html":
        out_html = out_html.with_suffix(".html")
    out_md = out_html.with_suffix(".md")
    resolve_write_path(str(out_md), write_roots, denied_write_roots)

    resolved: list[dict[str, Any]] | None = None
    top_markdown = ""
    missing_ids: list[str] = []
    selected: list[tuple[EvidenceCluster, str]] = []
    if action == "select":
        if source_path is None:
            raise ValueError("select requires source")
        raw_sels = args.get("selections") or ()
        selected, resolved, top_markdown = _resolve_selections(
            audit, raw_sels, source_path=source_path
        )
    else:
        by_id = {c.canonical.item_id: c for c in audit.clusters}
        notes = args.get("top_notes") or {}
        for raw_id in args.get("top_ids") or ():
            cid = str(raw_id).strip()
            cluster = by_id.get(cid)
            if cluster is None:
                missing_ids.append(cid)
                continue
            note = str(notes.get(cid) or "") if isinstance(notes, Mapping) else ""
            selected.append((cluster, note))

    title = str(args.get("title") or "分片证据池审计与收敛清单").strip()
    _atomic_write_text(out_html, _render_html(title, audit, selected, resolved))
    _atomic_write_text(out_md, _render_markdown(title, audit, selected, resolved))
    summary = audit_summary(audit)
    summary.pop("sample_items", None)
    summary.update(
        {
            "html_path": str(out_html),
            "md_path": str(out_md),
            "selected_count": len(selected),
            "missing_top_ids": missing_ids,
        }
    )
    if resolved is not None:
        summary.update(
            {
                "selections": resolved,
                "top_markdown": top_markdown,
                "citation_semantics": "mechanical_coordinate_only",
            }
        )
    return Completed(json.dumps(summary, ensure_ascii=False))


def register_shard_merge_tool(
    runtime: NikaToolRuntime, mount: WorkspaceMount
) -> None:
    """Register shard_merge with the same workspace containment as file tools."""

    def _handle(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        roots = _allowed_roots_for(runtime, ctx.session_id, mount)
        return run_shard_merge(
            args,
            read_roots=roots,
            write_roots=roots,
            denied_write_roots=mount.denied_write_roots,
        )

    runtime.register(
        SHARD_MERGE_SPEC,
        _handle,
        roles=["main", "coder", "doc_research", "eval"],
        actions=SHARD_MERGE_ACTIONS,
    )
