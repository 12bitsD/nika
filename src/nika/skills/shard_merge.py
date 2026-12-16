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
import stat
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

from nika.core.tool_actions import ActionSchema, ActionSpec
from nika.core.tools import NikaToolRuntime
from nika.workspace.workspace import (
    WorkspaceMount,
    _allowed_roots_for,
    resolve_read_path,
    resolve_write_path,
)

_MAX_SHARD_FILES = 64
_MAX_GLOB_SCAN = 4096
_MAX_FILE_BYTES = 2 * 1024 * 1024
_MAX_ITEMS = 20_000
_MAX_QUERY_CHARS = 200
_MAX_LINE_SPAN = 128
_MAX_CITED_LINES = 256
_MAX_POSTINGS = 256
_MAX_ERRORS = 20
_MAX_ERRORS_PER_FILE = 5
_MAX_ERROR_CHARS = 160
_MAX_SEEN_ERRORS = 50_000
_GENERATOR_MARKER = "nika-shard-merge"
_SHARD_SUFFIXES = frozenset({".md", ".txt", ".jsonl", ".json"})
_SKIP_NAMES = frozenset({".env", "secrets.env", "credentials.json"})
_JSON_RECORD_KEYS = ("question", "text", "item", "title", "content")
_JSON_WRAPPER_KEYS = ("items", "questions", "shards", "entries", "records", "pool")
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
                "description": "lookup 可选：按 '|' 分隔的多个字面子串过滤（任一命中即返回，如 '配额|403'）",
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


class _ErrorCollector:
    """Deduplicated error sink bounded per file and overall."""

    def __init__(self) -> None:
        self._items: list[dict[str, str]] = []
        self._seen: set[tuple[str, str]] = set()
        self._per_file: dict[str, int] = defaultdict(int)
        self.total = 0

    def append(self, entry: dict[str, str]) -> None:
        file = str(entry.get("file", ""))[:200]
        msg = str(entry.get("error", ""))[:_MAX_ERROR_CHARS]
        key = (file, msg)
        if key in self._seen:
            return
        if len(self._seen) < _MAX_SEEN_ERRORS:
            self._seen.add(key)
        self.total += 1
        if len(self._items) >= _MAX_ERRORS or self._per_file[file] >= _MAX_ERRORS_PER_FILE:
            return
        self._per_file[file] += 1
        self._items.append({"file": file, "error": msg})

    @property
    def items(self) -> tuple[dict[str, str], ...]:
        return tuple(self._items)

    @property
    def truncated(self) -> bool:
        return self.total > len(self._items)


_ErrorSink = _ErrorCollector | list[dict[str, str]]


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
    errors: tuple[dict[str, str], ...] = ()
    errors_total: int = 0
    errors_truncated: bool = False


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


def _extract_json_record(obj: Any) -> tuple[str, str] | None:
    if isinstance(obj, str):
        body = obj.strip()
        return (body, "") if len(body) >= 4 else None
    if not isinstance(obj, dict):
        return None
    body = next(
        (str(obj[k]).strip() for k in _JSON_RECORD_KEYS if obj.get(k)),
        "",
    )
    if not body:
        return None
    ref = str(obj.get("source") or obj.get("src") or obj.get("ref") or "").strip()
    return body, ref


def _parse_json_document(raw: str) -> list[tuple[int, str, str]]:
    """Parse a full .json document (array, wrapper object, or single record)."""
    stripped = raw.strip()
    if not stripped:
        return []
    doc = json.loads(stripped)
    entries: list[Any]
    if isinstance(doc, list):
        entries = doc
    elif isinstance(doc, dict):
        if _extract_json_record(doc) is not None:
            entries = [doc]
        else:
            wrapped = next(
                (doc[k] for k in _JSON_WRAPPER_KEYS if isinstance(doc.get(k), list)),
                None,
            )
            entries = wrapped if wrapped is not None else []
    else:
        raise ValueError("JSON 分片须为数组或对象")
    records: list[tuple[int, str, str]] = []
    for idx, entry in enumerate(entries, 1):
        rec = _extract_json_record(entry)
        if rec is not None:
            records.append((idx, rec[0], rec[1]))
    return records


def _parse_jsonl_records(raw: str, errors: _ErrorSink, rel: str) -> list[tuple[int, str, str]]:
    records: list[tuple[int, str, str]] = []
    for lineno, line in enumerate(raw.splitlines(), 1):
        stripped = line.strip().rstrip(",")
        if not stripped or stripped in ("[", "]"):
            continue
        try:
            obj = json.loads(stripped)
        except ValueError as exc:
            errors.append({"file": rel, "error": f"JSONL 第 {lineno} 行解析失败：{exc}"})
            continue
        rec = _extract_json_record(obj)
        if rec is not None:
            records.append((lineno, rec[0], rec[1]))
    return records


def parse_shard_text(
    rel: str, raw: str, start_idx: int, errors: _ErrorSink | None = None
) -> list[ShardItem]:
    """Extract candidate items with provenance from Markdown/text/JSON/JSONL."""
    items: list[ShardItem] = []
    lower_rel = rel.lower()
    json_recs: list[tuple[int, str, str]] | None = None
    if lower_rel.endswith(".json"):
        json_recs = _parse_json_document(raw)
    elif lower_rel.endswith(".jsonl"):
        json_recs = _parse_jsonl_records(raw, errors if errors is not None else [], rel)
    if json_recs is not None:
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
    df: dict[str, int] = {}
    for gset in grams:
        for g in gset:
            df[g] = df.get(g, 0) + 1
    df_cap = max(32, int(n * 0.08))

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
            postings = inverted.get(g)
            if postings:
                candidates.update(postings)
        for j in candidates:
            if j == i or not grams[j]:
                continue
            inter = len(grams[i] & grams[j])
            union = len(grams[i] | grams[j])
            if union and inter / union >= 0.72:
                parent[find(i)] = find(j)
        for g in grams[i]:
            if df[g] > df_cap:
                continue
            postings = inverted[g]
            if len(postings) >= _MAX_POSTINGS:
                df[g] = df_cap + 1
                inverted.pop(g, None)
                continue
            postings.append(i)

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


def _format_line_ranges(lines: Sequence[int]) -> str:
    """Format sorted unique line numbers, collapsing only contiguous runs."""
    nums = sorted(set(lines))
    if not nums:
        return ""
    parts: list[str] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
            continue
        parts.append(f"{start}" if start == prev else f"{start}-{prev}")
        start = prev = n
    parts.append(f"{start}" if start == prev else f"{start}-{prev}")
    return ",".join(parts)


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
        return f"{self.source_file}:{_format_line_ranges(self.lines)}"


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
    out: set[int] = set()
    for m in _LINE_REF_RE.finditer(source_ref):
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else start
        if end < start or end - start + 1 > _MAX_LINE_SPAN:
            raise ValueError(f"引用行号区间过大或倒置：{source_ref[:80]}")
        out.update(range(start, end + 1))
        if len(out) > _MAX_CITED_LINES:
            raise ValueError(f"单条引用行数超过上限（{_MAX_CITED_LINES}）：{source_ref[:80]}")
    return sorted(out)


def _try_cited_lines(source_ref: str) -> list[int]:
    """Parse cited lines without recording errors (already captured at audit)."""
    try:
        return _cited_lines(source_ref)
    except ValueError:
        return []


def _safe_cited_lines(
    source_ref: str, rel: str, line: int, errors: _ErrorSink
) -> list[int]:
    try:
        return _cited_lines(source_ref)
    except ValueError as exc:
        errors.append({"file": rel, "error": f"第 {line} 行引用已跳过：{exc}"})
        return []


def _coverage_for(
    clusters: Sequence[EvidenceCluster],
    source_text: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    sections = _extract_sections(source_text)
    if not sections:
        return [], []
    coverage: list[dict[str, Any]] = []
    uncovered: list[str] = []
    blobs = [_normalize_text(c.canonical.text) for c in clusters]
    refs = [
        [_try_cited_lines(m.source_ref) for m in c.members if m.source_ref]
        for c in clusters
    ]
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


def _validate_pattern(pattern: str) -> None:
    norm = pattern.replace("\\", "/")
    if norm.startswith(("/", "~")) or ".." in norm.split("/"):
        raise ValueError("pattern 必须是分片目录内的相对 glob，禁止 '..' 或绝对路径")


def _find_symlink_component(root: Path, target: Path) -> Path | None:
    """Return the first symlink component between root and target, if any."""
    try:
        parts = target.relative_to(root).parts
    except ValueError:
        return target
    cur = root
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            return cur
    return None


def _decode_text(raw: bytes) -> str | None:
    """Decode UTF-8 (with optional BOM) or BOM-marked UTF-16 consistently."""
    for enc in ("utf-8-sig", "utf-16"):
        if enc == "utf-16" and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            continue
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return None


def _decode_shard_bytes(raw: bytes, rel: str, errors: _ErrorSink) -> str | None:
    text = _decode_text(raw)
    if text is None:
        errors.append({"file": rel, "error": "解码失败：文件不是有效的 UTF-8 文本，已跳过"})
    return text


def _read_source_text(source_path: Path) -> str:
    if source_path.stat().st_size > _MAX_FILE_BYTES:
        raise ValueError(f"原文超过大小上限（{_MAX_FILE_BYTES} bytes）：{source_path.name}")
    text = _decode_text(source_path.read_bytes())
    if text is None:
        raise ValueError(f"原文不是有效的 UTF-8/UTF-16 文本：{source_path.name}")
    return text


def _is_generated_report(path: Path) -> bool:
    if path.suffix.lower() not in (".md", ".html"):
        return False
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_FILE_BYTES:
            return False
        with path.open("rb") as fp:
            head = fp.read(4096)
    except OSError:
        return False
    return _GENERATOR_MARKER.encode("ascii") in head


def _assert_safe_output_target(path: Path) -> None:
    if path.is_symlink():
        raise PermissionError(f"拒绝覆盖符号链接：{path}，请换一个输出路径")
    if path.exists() and not _is_generated_report(path):
        raise FileExistsError(
            f"拒绝覆盖已有文件（非 shard_merge 生成）：{path}；请改用 reports/ 下的新输出路径"
        )


def audit_shards(
    shard_root: Path,
    *,
    base_root: Path,
    pattern: str = "",
    source_path: Path | None = None,
    target_count: int = 0,
    exclude_paths: Sequence[Path] = (),
) -> ShardAudit:
    """Scan shard files under shard_root (contained in base_root)."""
    resolved_root = shard_root.resolve()
    resolved_base = base_root.resolve()
    if resolved_root != resolved_base and resolved_base not in resolved_root.parents:
        raise PermissionError("shard dir escapes permitted workspace")
    if not resolved_root.is_dir():
        raise FileNotFoundError(f"shard dir not found: {shard_root}")
    if pattern:
        _validate_pattern(pattern)
    excluded = {p.resolve() for p in exclude_paths}
    globs = (pattern,) if pattern else ("*.md", "*.txt", "*.jsonl", "*.json")
    paths: list[Path] = []
    errors = _ErrorCollector()
    scanned = 0
    for g in globs:
        for p in resolved_root.glob(g):
            scanned += 1
            if scanned > _MAX_GLOB_SCAN:
                raise ValueError(f"glob 扫描条目数超过上限（{_MAX_GLOB_SCAN}），请缩小 pattern 范围")
            link = _find_symlink_component(resolved_root, p)
            if link is not None:
                errors.append({"file": str(link), "error": "跳过符号链接路径（不读取链接目标）"})
                continue
            rp = p.resolve()
            if (rp != resolved_root and resolved_root not in rp.parents) or (
                rp != resolved_base and resolved_base not in rp.parents
            ):
                errors.append({"file": str(p), "error": "跳过越出分片目录的路径"})
                continue
            if rp in excluded or p.name in _SKIP_NAMES:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or p.suffix.lower() not in _SHARD_SUFFIXES:
                continue
            rel = str(p.relative_to(resolved_base))
            if st.st_size > _MAX_FILE_BYTES:
                raise ValueError(f"分片文件超过大小上限（{_MAX_FILE_BYTES} bytes）：{rel}")
            if p.name.endswith((".report.md", ".evidence.md")) or _is_generated_report(p):
                continue
            if p not in paths:
                paths.append(p)
                if len(paths) > _MAX_SHARD_FILES:
                    raise ValueError(f"分片文件数超过上限（{_MAX_SHARD_FILES}）")
    paths.sort()
    files_meta: list[dict[str, Any]] = []
    all_items: list[ShardItem] = []
    for p in paths:
        rel = str(p.relative_to(resolved_base))
        text = _decode_shard_bytes(p.read_bytes(), rel, errors)
        if text is None:
            continue
        try:
            items = parse_shard_text(rel, text, len(all_items) + 1, errors)
        except ValueError as exc:
            errors.append({"file": rel, "error": f"解析失败：{exc}"})
            continue
        for it in items:
            if it.source_ref:
                _safe_cited_lines(it.source_ref, rel, it.line, errors)
        if len(all_items) + len(items) > _MAX_ITEMS:
            raise ValueError(f"分片条目总数超过上限（{_MAX_ITEMS}）")
        all_items.extend(items)
        files_meta.append({"file": rel, "items": len(items)})
    clusters = _cluster_items(all_items)
    dup_groups = [
        tuple(m.item_id for m in c.members) for c in clusters if len(c.members) > 1
    ]
    source_text = ""
    if source_path is not None and source_path.is_file():
        if source_path.stat().st_size > _MAX_FILE_BYTES:
            raise ValueError(f"原文超过大小上限（{_MAX_FILE_BYTES} bytes）：{source_path.name}")
        source_text = (
            _decode_shard_bytes(source_path.read_bytes(), source_path.name, errors) or ""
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
        errors=errors.items,
        errors_total=errors.total,
        errors_truncated=errors.truncated,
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
        "errors": list(audit.errors),
        "errors_total": audit.errors_total,
        "errors_truncated": audit.errors_truncated,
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
    if len(query) > _MAX_QUERY_CHARS:
        raise ValueError(f"query 长度超过上限（{_MAX_QUERY_CHARS}）")
    tokens = [t.strip().casefold() for t in query.split("|") if t.strip()] if query else []
    source_lines: list[str] = []
    if source_path is not None and source_path.is_file():
        source_lines = _read_source_text(source_path).splitlines()
    sections = _extract_sections("\n".join(source_lines)) if source_lines else []
    hits: list[dict[str, Any]] = []
    for c in audit.clusters:
        text = c.canonical.text
        if tokens and not any(tok in text.casefold() for tok in tokens):
            continue
        lines = sorted(
            {
                ln
                for m in c.members
                if m.source_ref
                for ln in _try_cited_lines(m.source_ref)
            }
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
        "errors": list(audit.errors),
        "errors_total": audit.errors_total,
        "errors_truncated": audit.errors_truncated,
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
    source_lines = _read_source_text(source_path).splitlines()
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
        span = _format_line_ranges(all_lines)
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
        f"<!-- generator: {_GENERATOR_MARKER} -->",
        f"# {title}",
        "",
        f"- 原始条目：{audit.raw_count} ｜ 去重后：{unique} ｜ "
        f"重复簇：{len(audit.duplicate_groups)}",
        f"- 覆盖小节：{len(audit.coverage) - len(audit.uncovered_sections)}/"
        f"{len(audit.coverage)}",
        f"- 引用说明：{_CITATION_SEMANTICS_NOTE}",
    ]
    if audit.errors:
        head = f"- 读取告警：共 {audit.errors_total} 条"
        if audit.errors_truncated:
            head += f"（已截断，仅展示前 {len(audit.errors)} 条）"
        lines.append(head + "：")
        lines.extend(f"  - {e['file']}: {e['error']}" for e in audit.errors)
    if audit.uncovered_sections:
        lines.append("- 覆盖缺口：" + "、".join(audit.uncovered_sections))
    if resolved:
        lines.extend(["", "## 精选收敛清单（坐标由冻结分片解析）", ""])
        for item in resolved:
            span = _format_line_ranges(item["lines"])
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
        f"<meta name=\"generator\" content=\"{_GENERATOR_MARKER}\">",
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">",
        f"<title>{esc(title)}</title><style>{_HTML_STYLE}</style></head><body>",
        f"<h1>{esc(title)}</h1>",
        f"<div class=\"meta\">原始条目 <b>{audit.raw_count}</b> ｜ 去重后 <b>{unique}</b> ｜ "
        f"重复簇 <b>{len(audit.duplicate_groups)}</b> ｜ 覆盖小节 "
        f"<b>{len(audit.coverage) - len(audit.uncovered_sections)}/{len(audit.coverage)}</b>"
        f"<br>{esc(_CITATION_SEMANTICS_NOTE)}</div>",
    ]
    if audit.errors:
        head = f"读取告警：共 {audit.errors_total} 条"
        if audit.errors_truncated:
            head += f"（已截断，仅展示前 {len(audit.errors)} 条）"
        parts.append(
            f"<div class=\"gap\"><b>{esc(head)}</b><ul>"
            + "".join(f"<li>{esc(e['file'])}: {esc(e['error'])}</li>" for e in audit.errors)
            + "</ul></div>"
        )
    if audit.uncovered_sections:
        parts.append(
            "<div class=\"gap\"><b>覆盖缺口（无分片条目命中）：</b>"
            + esc("、".join(audit.uncovered_sections))
            + "</div>"
        )
    if resolved:
        parts.append("<h2>精选收敛清单（坐标由冻结分片解析）</h2><ol>")
        for item in resolved:
            span = _format_line_ranges(item["lines"])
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
    query_mode = str(args.get("query_mode") or "literal").strip()
    if query_mode != "literal":
        raise ValueError("不支持正则查询模式（已移除以避免 ReDoS），请使用以 | 分隔的字面关键词")
    exclude: list[Path] = []
    out_html: Path | None = None
    out_md: Path | None = None
    if action in ("select", "render"):
        out_html = resolve_write_path(str(args["out_path"]), write_roots, denied_write_roots)
        if out_html.suffix.lower() != ".html":
            out_html = out_html.with_suffix(".html")
        out_md = out_html.with_suffix(".md")
        resolve_write_path(str(out_md), write_roots, denied_write_roots)
        if out_html.resolve() == out_md.resolve():
            raise ValueError("输出 HTML 与 Markdown 路径不能相同")
        _assert_safe_output_target(out_html)
        _assert_safe_output_target(out_md)
        exclude = [out_html, out_md]
    audit = audit_shards(
        shard_root,
        base_root=base_root,
        pattern=str(args.get("pattern") or "").strip(),
        source_path=source_path,
        target_count=int(args.get("target_count") or 0),
        exclude_paths=exclude,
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

    assert out_html is not None and out_md is not None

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
    html_body = _render_html(title, audit, selected, resolved)
    md_body = _render_markdown(title, audit, selected, resolved)
    _assert_safe_output_target(out_html)
    _assert_safe_output_target(out_md)
    _atomic_write_text(out_html, html_body)
    _atomic_write_text(out_md, md_body)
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
