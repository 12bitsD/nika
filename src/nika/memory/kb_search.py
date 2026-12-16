"""Hybrid knowledge retrieval: rg-grade literal floor + optional local semantics.

Guarantees:
- Literal floor never regresses below ripgrep: uses live ``rg --json`` (or a
  pure-Python line scanner when rg is absent), never truncates silently, and
  never loads ONNX/vector models in ``literal`` mode.
- Local index is an acceleration cache only: bucketed by canonical roots and
  caller role, invalidated per file by ``(mtime_ns, size, sha256)``.
- ``fastembed`` is optional and lazy; any import/load failure degrades cleanly
  to literal + CJK/English lexical ranking with ``semantic_available=false``.
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import importlib
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from nika.core.markdown_sections import find_h2_indices
from nika.workspace.workspace import (
    _MAX_GREP_FILE_BYTES,
    _PRUNED_WALK_DIRS,
    _iter_safe_files,
)

logger = logging.getLogger(__name__)

EMBED_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DEFAULT_MAX_OUTPUT_BYTES = 40_000
MAX_LITERAL_FILE_BYTES = _MAX_GREP_FILE_BYTES
_EXTRA_SKIP_DIRS = frozenset({".hg", ".svn"})
SKIP_DIRS = _PRUNED_WALK_DIRS | _EXTRA_SKIP_DIRS
_CJK_RE = re.compile(r"[一-鿿]+")
_ASCII_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_+#.-]*")
_SCOPE_ATOM_RE = re.compile(
    r"<!--[^>]*?\bscope\s*:\s*([\w.:+-]+)[^>]*?-->", re.IGNORECASE
)
_STATUS_ATOM_RE = re.compile(r"\bstatus:(active|archived|superseded|draft)\b")

_STOP_ZH = frozenset("的了是在和与或及并把被让对从到为给按时呢吗啊吧")
_STOP_ZH2 = frozenset(
    {
        "一个",
        "这个",
        "那个",
        "怎么",
        "怎样",
        "如何",
        "什么",
        "一下",
        "里的",
        "里面",
        "进行",
        "相关",
        "所有",
        "需要",
        "可以",
        "应该",
        "如果",
        "以及",
        "根据",
        "通过",
        "我们",
        "你们",
        "他们",
        "请问",
        "帮我",
        "告诉",
    }
)
_STOP_EN = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "how",
        "what",
        "why",
        "when",
        "where",
        "this",
        "that",
        "from",
        "into",
        "your",
        "you",
        "are",
        "can",
        "all",
        "is",
        "of",
        "to",
        "in",
        "on",
        "a",
        "an",
    }
)


@dataclass(frozen=True)
class SearchSource:
    """One authorized root (or explicit authorized file list) to search."""

    label: str
    scope: str
    root: Path
    files: tuple[Path, ...] | None = None
    line_allowed: Callable[[Path, int, str], bool] | None = None
    cache_tag: str = ""


@dataclass(frozen=True)
class LiteralOptions:
    regex: bool = False
    ignore_case: bool = False
    context: int = 2
    glob: str = ""


@dataclass
class LiteralHit:
    label: str
    scope: str
    relpath: str
    path: str
    line_number: int
    line_text: str
    context_before: list[tuple[int, str]] = field(default_factory=list)
    context_after: list[tuple[int, str]] = field(default_factory=list)

    @property
    def locator(self) -> str:
        return f"{self.label}:{self.relpath}:{self.line_number}"


@dataclass(frozen=True)
class SectionChunk:
    chunk_id: str
    label: str
    scope: str
    relpath: str
    path: str
    doc_title: str
    section_title: str
    start_line: int
    end_line: int
    state: str
    updated: str
    flags: tuple[str, ...]
    summary: str
    embed_text: str


@dataclass(frozen=True)
class SemanticHit:
    label: str
    scope: str
    relpath: str
    section_title: str
    start_line: int
    end_line: int
    score: float
    summary: str
    state: str
    updated: str
    flags: tuple[str, ...]


def resolve_rg() -> str | None:
    """Locate ripgrep without requiring it on PATH."""
    for cand in (
        shutil.which("rg"),
        "/opt/homebrew/bin/rg",
        "/usr/local/bin/rg",
        str(Path.home() / ".local" / "bin" / "rg"),
        str(Path.home() / ".cargo" / "bin" / "rg"),
    ):
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return cand
    return None


def query_terms(text: str) -> tuple[set[str], set[str]]:
    """Extract meaningful ASCII words and CJK unigrams/bigrams."""
    words = {
        m.group(0).lower()
        for m in _ASCII_RE.finditer(text)
        if m.group(0).lower() not in _STOP_EN
    }
    grams: set[str] = set()
    for m in _CJK_RE.finditer(text):
        run = m.group(0)
        grams.update(c for c in run if c not in _STOP_ZH)
        for i in range(len(run) - 1):
            bg = run[i : i + 2]
            if bg not in _STOP_ZH2 and not (set(bg) & _STOP_ZH):
                grams.add(bg)
    return words, grams


def lexical_similarity(query: str, doc_text: str) -> float:
    """Mixed CJK bigram/unigram + ASCII word coverage in ``[0, 1]``."""
    qw, qg = query_terms(query)
    if not qw and not qg:
        return 0.0
    cw, cg = query_terms(doc_text)
    w_hit = len(qw & cw) / len(qw) if qw else 0.0
    q_bi = {g for g in qg if len(g) == 2}
    c_bi = {g for g in cg if len(g) == 2}
    q_uni = {g for g in qg if len(g) == 1}
    c_uni = {g for g in cg if len(g) == 1}
    bi_hit = len(q_bi & c_bi) / len(q_bi) if q_bi else 0.0
    uni_hit = len(q_uni & c_uni) / len(q_uni) if q_uni else 0.0
    g_hit = 0.8 * bi_hit + 0.2 * uni_hit
    if qw and qg:
        return 0.5 * w_hit + 0.5 * g_hit
    return w_hit if qw else g_hit


def _decode_rg_field(raw: Mapping[str, Any] | None) -> str:
    if not raw:
        return ""
    if "text" in raw:
        return str(raw["text"]).rstrip("\r\n")
    return (
        base64.b64decode(str(raw.get("bytes", "")))
        .decode("utf-8", errors="replace")
        .rstrip("\r\n")
    )


def _source_for_path(
    fpath: Path, by_root: Sequence[tuple[Path, SearchSource]]
) -> SearchSource | None:
    best: SearchSource | None = None
    best_len = -1
    for root, src in by_root:
        try:
            fpath.relative_to(root)
        except ValueError:
            continue
        if len(root.parts) > best_len:
            best = src
            best_len = len(root.parts)
    return best


def _relpath(fpath: Path, root: Path) -> str:
    try:
        return fpath.relative_to(root).as_posix()
    except ValueError:
        return fpath.as_posix()


def _attach_context(
    matches: list[LiteralHit],
    contexts: list[tuple[int, str]],
    context: int,
) -> None:
    if context <= 0:
        return
    for h in matches:
        h.context_before = [
            (n, t)
            for n, t in contexts
            if h.line_number - context <= n < h.line_number
        ]
        h.context_after = [
            (n, t)
            for n, t in contexts
            if h.line_number < n <= h.line_number + context
        ]


def _parse_rg_stream(
    stdout: str,
    by_root: Sequence[tuple[Path, SearchSource]],
    context: int,
) -> list[LiteralHit]:
    hits: list[LiteralHit] = []
    matches: list[LiteralHit] = []
    contexts: list[tuple[int, str]] = []

    def flush() -> None:
        _attach_context(matches, contexts, context)
        hits.extend(matches)
        matches.clear()
        contexts.clear()

    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = ev.get("type")
        if etype in ("begin", "summary"):
            continue
        if etype == "end":
            flush()
            continue
        if etype not in ("match", "context"):
            continue
        record = _rg_record(ev.get("data") or {}, etype, by_root)
        if record is None:
            continue
        hit, ctx = record
        if hit is not None:
            matches.append(hit)
        if ctx is not None:
            contexts.append(ctx)
    flush()
    return hits


def _rg_record(
    data: Mapping[str, Any],
    etype: str,
    by_root: Sequence[tuple[Path, SearchSource]],
) -> tuple[LiteralHit | None, tuple[int, str] | None] | None:
    fpath = Path(_decode_rg_field(data.get("path")))
    src = _source_for_path(fpath, by_root)
    if src is None:
        return None
    lno = int(data.get("line_number") or 0)
    text = _decode_rg_field(data.get("lines"))
    if src.line_allowed is not None and not src.line_allowed(fpath, lno, text):
        return None
    if etype == "context":
        return None, (lno, text)
    return (
        LiteralHit(
            label=src.label,
            scope=src.scope,
            relpath=_relpath(fpath, src.root),
            path=str(fpath),
            line_number=lno,
            line_text=text,
        ),
        None,
    )


def _rg_argv(
    query: str, targets: Sequence[str], opts: LiteralOptions, rg_bin: str
) -> list[str]:
    cmd = [
        rg_bin,
        "--json",
        "--line-number",
        "--no-heading",
        "--color",
        "never",
        "--with-filename",
        "--no-messages",
        "--no-ignore",
        "--hidden",
        "--max-filesize",
        str(MAX_LITERAL_FILE_BYTES),
    ]
    if not opts.regex:
        cmd.append("--fixed-strings")
    if opts.ignore_case:
        cmd.append("--ignore-case")
    if opts.context > 0:
        cmd.extend(["--context", str(opts.context)])
    for g in (opts.glob or "").split(","):
        if g.strip():
            cmd.extend(["--glob", g.strip()])
    for skip in (*sorted(SKIP_DIRS), "*.egg-info"):
        cmd.extend(
            [
                "--glob",
                f"!{skip}/**",
                "--glob",
                f"!**/{skip}/**",
                "--glob",
                f"!**/{skip}",
            ]
        )
    cmd.extend(["--regexp", query, "--", *targets])
    return cmd


def _rg_batch(
    query: str,
    targets: Sequence[str],
    by_root: Sequence[tuple[Path, SearchSource]],
    opts: LiteralOptions,
    rg_bin: str,
) -> list[LiteralHit] | None:
    if not targets:
        return []
    try:
        proc = subprocess.run(
            _rg_argv(query, targets, opts, rg_bin),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("rg invocation failed, falling back to Python: %s", exc)
        return None
    if proc.returncode == 2:
        raise ValueError(proc.stderr.strip() or "invalid search pattern")
    return _parse_rg_stream(proc.stdout, by_root, opts.context)


def _run_rg(
    query: str,
    sources: Sequence[SearchSource],
    opts: LiteralOptions,
    rg_bin: str,
) -> list[LiteralHit] | None:
    by_root = [(s.root.resolve(), s) for s in sources]
    plain = [str(s.root) for s in sources if s.files is None]
    hits = _rg_batch(query, plain, by_root, opts, rg_bin)
    if hits is None:
        return None
    explicit = [str(f) for s in sources if s.files is not None for f in s.files]
    for i in range(0, len(explicit), 200):
        batch = _rg_batch(query, explicit[i : i + 200], by_root, opts, rg_bin)
        if batch is None:
            return None
        hits.extend(batch)
    return hits


def _build_matcher(query: str, opts: LiteralOptions) -> Callable[[str], bool]:
    flags = re.IGNORECASE if opts.ignore_case else 0
    if opts.regex:
        pat = re.compile(query, flags)

        def _regex_match(s: str) -> bool:
            return pat.search(s) is not None

        return _regex_match
    needle = query.lower() if opts.ignore_case else query

    def _fixed_match(s: str) -> bool:
        return needle in (s.lower() if opts.ignore_case else s)

    return _fixed_match


def _split_lf_lines(text: str) -> list[str]:
    """Split strictly on LF (matching rg line numbers), stripping trailing CR."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [ln.rstrip("\r") for ln in lines]


def _scan_python_file(
    src: SearchSource,
    fp: Path,
    globs: Sequence[str],
    matcher: Callable[[str], bool],
    context: int,
) -> list[LiteralHit]:
    rel = _relpath(fp, src.root)
    if globs and not any(
        fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(fp.name, g) for g in globs
    ):
        return []
    try:
        if fp.stat().st_size > MAX_LITERAL_FILE_BYTES:
            return []
        with fp.open("rb") as fh:
            return _stream_scan_lines(src, fp, rel, fh, matcher, context)
    except (_BinaryFileDetected, OSError) as exc:
        logger.debug("Skipping unreadable/binary file %s: %s", fp, exc)
        return []


class _BinaryFileDetected(Exception):
    """Raised when a NUL byte appears anywhere in a scanned file."""


def _decoded_lines(fh: Any) -> Iterator[tuple[int, str]]:
    """Yield 1-based LF-delimited lines, matching rg auto-encoding & binary rules."""
    bom = fh.read(2)
    fh.seek(0)
    if bom in (b"\xff\xfe", b"\xfe\xff"):
        wrapper = io.TextIOWrapper(
            fh, encoding="utf-16", errors="replace", newline="\n"
        )
        for lno, line in enumerate(wrapper, start=1):
            if "\x00" in line:
                raise _BinaryFileDetected
            yield lno, line.rstrip("\r\n")
        wrapper.detach()
        return
    if b"\x00" in fh.read(8192):
        raise _BinaryFileDetected
    fh.seek(0)
    for lno, raw_line in enumerate(fh, start=1):
        if b"\x00" in raw_line:
            raise _BinaryFileDetected
        yield lno, raw_line.decode("utf-8", errors="replace").rstrip("\r\n")


def _stream_scan_lines(
    src: SearchSource,
    fp: Path,
    rel: str,
    fh: Any,
    matcher: Callable[[str], bool],
    context: int,
) -> list[LiteralHit]:
    out: list[LiteralHit] = []
    before: deque[tuple[int, str]] = deque(maxlen=max(1, context))
    pending: deque[tuple[LiteralHit, int]] = deque()
    for lno, text in _decoded_lines(fh):
        allowed = src.line_allowed is None or src.line_allowed(fp, lno, text)
        if not allowed:
            continue
        is_match = matcher(text)
        if is_match:
            ctx_before = (
                [(n, t) for n, t in before if n >= lno - context]
                if context > 0
                else []
            )
            hit = LiteralHit(
                label=src.label,
                scope=src.scope,
                relpath=rel,
                path=str(fp),
                line_number=lno,
                line_text=text,
                context_before=ctx_before,
            )
            out.append(hit)
            if context > 0:
                pending.append((hit, lno))
        elif context > 0:
            _feed_context_line(before, pending, lno, text, context)
    return out


def _feed_context_line(
    before: deque[tuple[int, str]],
    pending: deque[tuple[LiteralHit, int]],
    lno: int,
    text: str,
    context: int,
) -> None:
    while pending and lno - pending[0][1] > context:
        pending.popleft()
    for hit, _hlno in pending:
        hit.context_after.append((lno, text))
    before.append((lno, text))


def _run_python(
    query: str, sources: Sequence[SearchSource], opts: LiteralOptions
) -> list[LiteralHit]:
    matcher = _build_matcher(query, opts)
    globs = [g.strip() for g in (opts.glob or "").split(",") if g.strip()]
    hits: list[LiteralHit] = []
    for src in sources:
        files = (
            src.files
            if src.files is not None
            else tuple(_walk_text_files(src.root))
        )
        for fp in files:
            hits.extend(
                _scan_python_file(src, fp, globs, matcher, opts.context)
            )
    return hits


def literal_search(
    query: str,
    sources: Sequence[SearchSource],
    opts: LiteralOptions,
    *,
    backend: str = "auto",
) -> tuple[list[LiteralHit], str]:
    """Run literal search with 100% rg line parity; fallback to Python."""
    if not query:
        raise ValueError("query must be non-empty")
    if opts.regex:
        try:
            re.compile(query)
        except re.error as exc:
            raise ValueError(f"Invalid regular expression: {exc}") from exc
    binary = resolve_rg() if backend in ("auto", "rg") else None
    if binary:
        result = _run_rg(query, sources, opts, binary)
        if result is not None:
            return result, "rg"
    return _run_python(query, sources, opts), "python"


def _walk_text_files(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return list(_iter_safe_files(root.resolve(), extra_prune=_EXTRA_SKIP_DIRS))


def _walk_md(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return list(
        _iter_safe_files(
            root.resolve(), suffix=".md", extra_prune=_EXTRA_SKIP_DIRS
        )
    )


def _parse_frontmatter(lines: Sequence[str]) -> tuple[dict[str, str], int]:
    meta: dict[str, str] = {}
    if not lines or lines[0].strip() != "---":
        return meta, 0
    for i in range(1, min(len(lines), 80)):
        if lines[i].strip() == "---":
            return meta, i + 1
        if ":" in lines[i]:
            k, _, v = lines[i].partition(":")
            meta[k.strip().lower()] = v.strip().strip("'\"")
    return meta, 0


def _doc_state_flags(
    meta: Mapping[str, str], text: str
) -> tuple[str, str, tuple[str, ...]]:
    state = (meta.get("state") or meta.get("status") or "").lower()
    updated = meta.get("updated") or meta.get("date") or ""
    head = text[:600].lower()
    flags: list[str] = []
    for marker in ("superseded", "archived", "deprecated", "draft"):
        in_body = re.search(rf"\b(?:state|status)\s*[:：]\s*{marker}\b", head)
        if marker in state or in_body:
            flags.append(marker)
    return state or "active", updated, tuple(flags)


def _summarize(body: Sequence[str], max_lines: int = 3) -> str:
    picked: list[str] = []
    in_fence = False
    for raw in body:
        s = raw.strip()
        if s.startswith("```"):
            in_fence = not in_fence
            continue
        if (
            not s
            or in_fence
            or s.startswith("---")
            or set(s) <= {"-", "=", "|", ":"}
        ):
            continue
        picked.append(s)
        if len(picked) >= max_lines:
            break
    return " / ".join(picked)[:280]


def _sub_h3_bounds(
    lines: Sequence[str], start: int, end: int, title: str
) -> list[tuple[int, int, str]]:
    sub = [
        i
        for i in range(start + 1, end)
        if lines[i].startswith("### ") and not lines[i].startswith("####")
    ]
    if not sub:
        return [(start, end, title)]
    out = [(start, sub[0], title)]
    for pos, ss in enumerate(sub):
        se = sub[pos + 1] if pos + 1 < len(sub) else end
        out.append((ss, se, f"{title} / {lines[ss][4:].strip()}"))
    return out


def _section_bounds(
    lines: Sequence[str], body_start: int
) -> list[tuple[int, int, str]]:
    h2s = [i for i in find_h2_indices(lines) if i >= body_start]
    bounds: list[tuple[int, int, str]] = []
    first = h2s[0] if h2s else len(lines)
    preamble = [ln.strip() for ln in lines[body_start:first] if ln.strip()]
    if any(not ln.startswith("# ") for ln in preamble) or not h2s:
        bounds.append((body_start, first, "(intro)"))
    for pos, start in enumerate(h2s):
        end = h2s[pos + 1] if pos + 1 < len(h2s) else len(lines)
        title = lines[start].lstrip("#").strip()
        if end - start > 80:
            bounds.extend(_sub_h3_bounds(lines, start, end, title))
        else:
            bounds.append((start, end, title))
    return bounds


def _merged_flags(
    clean: Sequence[str], doc_flags: tuple[str, ...]
) -> tuple[str, ...]:
    sec_flags = list(doc_flags)
    for m in _STATUS_ATOM_RE.finditer("\n".join(clean)):
        val = m.group(1)
        if val in ("superseded", "archived") and val not in sec_flags:
            sec_flags.append(val)
    return tuple(sec_flags)


def _make_chunk(
    src: SearchSource,
    fp: Path,
    rel: str,
    header: str,
    lines: Sequence[str],
    span: tuple[int, int, str],
    doc_flags: tuple[str, ...],
    state: str,
    updated: str,
) -> SectionChunk | None:
    start, end, sec_title = span
    visible = [
        (idx + 1, ln)
        for idx, ln in enumerate(lines[start:end], start=start)
        if src.line_allowed is None or src.line_allowed(fp, idx + 1, ln)
    ]
    if not visible:
        return None
    clean = [_SCOPE_ATOM_RE.sub("", ln).strip() for _, ln in visible]
    while clean and not clean[-1]:
        clean.pop()
    if not clean:
        return None
    sec_flags = _merged_flags(clean, doc_flags)
    s_line, e_line = visible[0][0], visible[-1][0]
    body = clean[1:] if sec_title != "(intro)" else clean
    cid = hashlib.sha1(
        f"{src.scope}:{src.label}:{rel}:{s_line}:{sec_title}".encode()
    ).hexdigest()[:16]
    return SectionChunk(
        chunk_id=cid,
        label=src.label,
        scope=src.scope,
        relpath=rel,
        path=str(fp),
        doc_title=header.splitlines()[0] if header else fp.stem,
        section_title=sec_title,
        start_line=s_line,
        end_line=e_line,
        state=state,
        updated=updated,
        flags=sec_flags,
        summary=_summarize(body) or sec_title,
        embed_text=(f"{header}\n{sec_title}\n" + "\n".join(clean))[:2400],
    )


def chunk_markdown(
    src: SearchSource, fp: Path, text: str
) -> list[SectionChunk]:
    """Split one Markdown file into H2/H3 chunks with line ranges and state."""
    lines = _split_lf_lines(text)
    meta, body_start = _parse_frontmatter(lines)
    rel = _relpath(fp, src.root)
    h1 = next(
        (
            ln[2:].strip()
            for ln in lines[body_start : body_start + 10]
            if ln.startswith("# ")
        ),
        "",
    )
    title = meta.get("title") or meta.get("name") or h1 or fp.stem
    state, updated, flags = _doc_state_flags(meta, text)
    fm_desc = meta.get("description") or meta.get("aliases") or ""
    header = f"{title}\n{fm_desc}".strip()
    chunks: list[SectionChunk] = []
    for span in _section_bounds(lines, body_start):
        chunk = _make_chunk(
            src, fp, rel, header, lines, span, flags, state, updated
        )
        if chunk is not None:
            chunks.append(chunk)
    return chunks


class LazyEmbedder:
    """Process-wide lazy optional fastembed wrapper (never raises)."""

    _instance: LazyEmbedder | None = None

    def __init__(self) -> None:
        self._model: Any = None
        self._tried = False
        self.available = False
        self.note = "not_loaded"

    @classmethod
    def shared(cls) -> LazyEmbedder:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def _load(self) -> None:
        if self._tried:
            return
        self._tried = True
        if os.environ.get("NIKA_KB_DISABLE_SEMANTIC") == "1":
            self.note = "disabled_by_env"
            return
        try:
            mod = importlib.import_module("fastembed")
        except ImportError:
            self.note = "fastembed_not_installed"
            return
        kwargs: dict[str, Any] = {
            "model_name": EMBED_MODEL,
            "providers": ["CPUExecutionProvider"],
        }
        cache = os.environ.get("NIKA_KB_HF_CACHE")
        if cache:
            kwargs["cache_dir"] = cache
            kwargs["local_files_only"] = True
        try:
            self._model = mod.TextEmbedding(**kwargs)
            self.available = True
            self.note = "ok"
        except Exception as exc:  # noqa: BLE001 - optional dependency fallback
            self._model = None
            self.note = f"unavailable:{type(exc).__name__}"
            logger.info("Optional semantic model unavailable: %s", self.note)

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        self._load()
        if not self.available or self._model is None:
            return []
        try:
            return [list(map(float, v)) for v in self._model.embed(list(texts))]
        except Exception as exc:  # noqa: BLE001 - degrade on runtime failure
            self.available = False
            self.note = f"error:{type(exc).__name__}"
            logger.warning("Semantic embedding failed, degrading: %s", exc)
            return []


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _file_sig(fp: Path) -> dict[str, Any] | None:
    try:
        st = fp.stat()
        raw = fp.read_bytes()
    except OSError:
        return None
    return {
        "mtime_ns": st.st_mtime_ns,
        "size": st.st_size,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def _index_bucket(
    cache_root: Path, sources: Sequence[SearchSource], role: str
) -> Path:
    canonical = "|".join(
        sorted(
            f"{s.scope}:{s.label}:{s.root.resolve()}#{s.cache_tag}"
            for s in sources
        )
    )
    digest = hashlib.sha256(f"{role}\n{canonical}".encode()).hexdigest()[:16]
    return cache_root.expanduser() / digest


def _read_index(bucket: Path) -> dict[str, Any]:
    try:
        data = json.loads((bucket / "index.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "files": {}}
    except (OSError, ValueError) as exc:
        logger.warning("Rebuilding corrupt kb_search index %s: %s", bucket, exc)
        return {"version": 1, "files": {}}
    if (
        isinstance(data, dict)
        and data.get("version") == 1
        and isinstance(data.get("files"), dict)
    ):
        return data
    return {"version": 1, "files": {}}


def _write_index(bucket: Path, data: Mapping[str, Any]) -> None:
    try:
        bucket.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            prefix="idx-", suffix=".json", dir=str(bucket)
        )
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, bucket / "index.json")
    except OSError as exc:
        logger.warning("Could not persist kb_search index %s: %s", bucket, exc)


def _load_source_entries(
    src: SearchSource,
    old_files: Mapping[str, Any],
    new_files: dict[str, Any],
    *,
    need_vectors: bool,
) -> tuple[list[SectionChunk], list[SectionChunk]]:
    chunks: list[SectionChunk] = []
    to_embed: list[SectionChunk] = []
    files = src.files if src.files is not None else tuple(_walk_md(src.root))
    for fp in files:
        if fp.suffix.lower() not in (".md", ".markdown"):
            continue
        sig = _file_sig(fp)
        if sig is None:
            continue
        key = (
            f"{src.scope}:{src.label}:{_relpath(fp, src.root)}#{src.cache_tag}"
        )
        cached_chunks = _cached_file_chunks(old_files.get(key), sig)
        if cached_chunks is not None:
            chunks.extend(cached_chunks)
            new_files[key] = old_files[key]
            if need_vectors and not old_files[key].get("vectors"):
                to_embed.extend(cached_chunks)
            continue
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            logger.debug("Cannot read %s: %s", fp, exc)
            continue
        file_chunks = chunk_markdown(src, fp, text)
        chunks.extend(file_chunks)
        new_files[key] = {
            "sig": sig,
            "chunks": [asdict(c) for c in file_chunks],
            "vectors": [],
        }
        if need_vectors:
            to_embed.extend(file_chunks)
    return chunks, to_embed


def _cached_file_chunks(
    entry: Any, sig: Mapping[str, Any]
) -> list[SectionChunk] | None:
    if not isinstance(entry, dict) or entry.get("sig") != sig:
        return None
    raw_chunks = entry.get("chunks")
    if not isinstance(raw_chunks, list):
        return None
    try:
        return [SectionChunk(**c) for c in raw_chunks]
    except TypeError:
        return None


def collect_chunks(
    sources: Sequence[SearchSource],
    *,
    cache_root: Path,
    role: str = "main",
    embedder: LazyEmbedder | None = None,
    use_vectors: bool = True,
) -> tuple[list[SectionChunk], dict[str, list[float]], str]:
    """Load cached chunks, re-chunking any file whose mtime/size/hash changed."""
    bucket = _index_bucket(cache_root, sources, role)
    old_files: dict[str, Any] = _read_index(bucket).get("files", {})
    new_files: dict[str, Any] = {}
    chunks: list[SectionChunk] = []
    to_embed: list[SectionChunk] = []
    emb = embedder or LazyEmbedder.shared()
    need_vectors = use_vectors

    for src in sources:
        s_chunks, s_todo = _load_source_entries(
            src, old_files, new_files, need_vectors=need_vectors
        )
        chunks.extend(s_chunks)
        to_embed.extend(s_todo)

    if need_vectors and not _fill_embeddings(new_files, to_embed, emb):
        need_vectors = False
    vectors = _gather_vectors(new_files) if need_vectors else {}
    _write_index(bucket, {"version": 1, "files": new_files})
    return chunks, vectors, str(bucket)


def _fill_embeddings(
    new_files: dict[str, Any],
    to_embed: Sequence[SectionChunk],
    emb: LazyEmbedder,
) -> bool:
    if not to_embed:
        return True
    embedded = emb.embed([c.embed_text for c in to_embed])
    if len(embedded) != len(to_embed):
        return False
    by_id = {c.chunk_id: v for c, v in zip(to_embed, embedded, strict=True)}
    for entry in new_files.values():
        cids = [c["chunk_id"] for c in entry["chunks"]]
        entry["vectors"] = [by_id.get(cid, []) for cid in cids]
    return True


def _gather_vectors(new_files: Mapping[str, Any]) -> dict[str, list[float]]:
    vectors: dict[str, list[float]] = {}
    for entry in new_files.values():
        pairs = zip(entry["chunks"], entry.get("vectors") or [], strict=False)
        vectors.update({c["chunk_id"]: v for c, v in pairs if v})
    return vectors


@dataclass(frozen=True)
class _ScoreSignals:
    vector: float
    lexical: float
    vector_active: bool
    terms_active: bool


def _is_relevant(sig: _ScoreSignals) -> bool:
    if not sig.vector_active:
        return sig.lexical >= 0.30
    if not sig.terms_active:
        return sig.vector >= 0.55
    return (
        sig.vector >= 0.48
        or (sig.vector >= 0.36 and sig.lexical >= 0.15)
        or sig.lexical >= 0.30
    )


def rank_chunks(
    query: str,
    chunks: Sequence[SectionChunk],
    vectors: Mapping[str, Sequence[float]],
    *,
    embedder: LazyEmbedder | None = None,
    limit: int = 8,
) -> tuple[list[SemanticHit], bool, str]:
    """Rank chunks by calibrated vector + CJK/English lexical score."""
    emb = embedder or LazyEmbedder.shared()
    q_vecs = emb.embed([query]) if chunks else []
    q_vec = q_vecs[0] if q_vecs else []
    qw, qg = query_terms(query)
    has_terms = bool(
        any(len(w) >= 3 for w in qw) or any(len(g) == 2 for g in qg)
    )
    scored = [
        hit
        for c in chunks
        if (hit := _score_chunk(query, c, q_vec, vectors, has_terms=has_terms))
        is not None
    ]
    scored.sort(key=lambda h: (-h.score, h.label, h.relpath, h.start_line))
    top = scored[:limit] if limit > 0 else scored
    return top, bool(q_vec), emb.note


def _score_chunk(
    query: str,
    c: SectionChunk,
    q_vec: Sequence[float],
    vectors: Mapping[str, Sequence[float]],
    *,
    has_terms: bool,
) -> SemanticHit | None:
    v_score = (
        max(0.0, _cosine(q_vec, vectors.get(c.chunk_id, ()))) if q_vec else 0.0
    )
    l_score = lexical_similarity(query, c.embed_text)
    sig = _ScoreSignals(v_score, l_score, bool(q_vec), has_terms)
    if not _is_relevant(sig):
        return None
    score = (0.72 * v_score + 0.28 * l_score) if q_vec else l_score
    if "superseded" in c.flags or "archived" in c.flags:
        score *= 0.85
    return SemanticHit(
        label=c.label,
        scope=c.scope,
        relpath=c.relpath,
        section_title=c.section_title,
        start_line=c.start_line,
        end_line=c.end_line,
        score=round(score, 4),
        summary=c.summary,
        state=c.state,
        updated=c.updated,
        flags=c.flags,
    )


def _truncate_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    marker = "… [单行过长已截断，请用 read 查看完整行]"
    keep = max(32, max_bytes - len(marker.encode("utf-8")))
    return raw[:keep].decode("utf-8", errors="ignore") + marker


def _hit_lines(
    h: LiteralHit, *, max_line_bytes: int | None = None
) -> list[str]:
    prefix = f"{h.label}:{h.relpath}"
    fmt = (
        (lambda s: _truncate_utf8(s, max_line_bytes))
        if max_line_bytes is not None
        else (lambda s: s)
    )
    lines = [f"  {prefix}:{cno}- {fmt(ct)}" for cno, ct in h.context_before]
    lines.append(f"  {h.locator}: {fmt(h.line_text)}")
    lines.extend(f"  {prefix}:{cno}- {fmt(ct)}" for cno, ct in h.context_after)
    return lines


def _render_report_body(
    lit_lines: Sequence[str],
    total: int,
    header: str,
    semantic_block: str,
) -> str:
    parts = [header, f"[字面命中] 共 {total} 条"]
    parts.extend(lit_lines or ["  (无字面命中)"])
    parts.append("")
    parts.append(semantic_block)
    return "\n".join(parts)


def _bounded_semantic_block(
    semantic_hits: Sequence[SemanticHit], mode: str, budget_bytes: int
) -> str:
    lines = _semantic_report_lines(semantic_hits, mode)
    text = "\n".join(lines)
    if len(text.encode("utf-8")) <= budget_bytes:
        return text
    kept = [lines[0]]
    used = len(lines[0].encode("utf-8"))
    for ln in lines[1:]:
        cost = len(ln.encode("utf-8")) + 1
        if used + cost > budget_bytes:
            kept.append(
                "  (语义段超出单页预算已截断，剩余小节请用字面命中定位)"
            )
            break
        kept.append(ln)
        used += cost
    if len("\n".join(kept).encode("utf-8")) > budget_bytes:
        return "[语义相关] (语义段超出单页预算已省略，请用 mode=literal 检索)"
    return "\n".join(kept)


def _select_literal_page(
    candidates: Sequence[LiteralHit], lit_budget: int
) -> tuple[list[str], int]:
    if not candidates:
        return [], 0
    selected: list[str] = []
    used = 0
    count = 0
    for idx, hit in enumerate(candidates):
        lines = _hit_lines(hit)
        block = "\n".join(lines)
        cost = len(block.encode("utf-8")) + 1
        if idx == 0 and cost > lit_budget:
            single = _hit_lines(
                LiteralHit(
                    label=hit.label,
                    scope=hit.scope,
                    relpath=hit.relpath,
                    path=hit.path,
                    line_number=hit.line_number,
                    line_text=hit.line_text,
                ),
                max_line_bytes=max(256, lit_budget - 200),
            )
            return single, 1
        if used + cost > lit_budget:
            break
        selected.extend(lines)
        used += cost
        count += 1
    return selected, count


def _semantic_report_lines(
    semantic_hits: Sequence[SemanticHit], mode: str
) -> list[str]:
    head = f"[语义相关] 共 {len(semantic_hits)} 条"
    if mode == "literal":
        return [head + " (mode=literal 未执行语义检索)"]
    if not semantic_hits:
        return [head, "  (无达标语义相关小节)"]
    lines = [head]
    for idx, s in enumerate(semantic_hits, 1):
        flag = f" [{'|'.join(f.upper() for f in s.flags)}]" if s.flags else ""
        meta = f"state={s.state}" + (
            f" updated={s.updated}" if s.updated else ""
        )
        lines.append(
            f"  {idx}. [{s.label}:{s.relpath}] § {s.section_title} "
            f"(L{s.start_line}-L{s.end_line}) score={s.score:.3f} {meta}{flag}"
        )
        if s.summary:
            lines.append(f"     摘要: {s.summary}")
    return lines


def format_kb_report(
    query: str,
    literal_hits: Sequence[LiteralHit],
    semantic_hits: Sequence[SemanticHit],
    *,
    mode: str,
    literal_engine: str,
    semantic_available: bool,
    semantic_note: str,
    limit: int = 0,
    offset: int = 0,
    max_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> str:
    """Render ``[字面命中]`` + ``[语义相关]`` with explicit byte-safe paging."""
    total = len(literal_hits)
    start = min(max(0, offset), total)
    candidates = literal_hits[start:]
    if limit > 0:
        candidates = candidates[:limit]
    header = _report_header(
        mode,
        literal_engine,
        semantic_available=semantic_available,
        semantic_note=semantic_note,
    )
    sem_budget = max(512, min(8000, max_bytes // 4))
    sem_block = _bounded_semantic_block(semantic_hits, mode, sem_budget)
    reserved = (
        len(header.encode("utf-8")) + len(sem_block.encode("utf-8")) + 360
    )
    lit_budget = max(1024, max_bytes - reserved)
    lit_lines, shown_count = _select_literal_page(candidates, lit_budget)
    text = _render_report_body(lit_lines, total, header, sem_block)
    notice = _paging_notice(
        query,
        total,
        start,
        start + shown_count,
        limit,
        has_sem=bool(semantic_hits),
    )
    return text + ("\n" + notice if notice else "")


def _report_header(
    mode: str,
    literal_engine: str,
    *,
    semantic_available: bool,
    semantic_note: str,
) -> str:
    note = (
        f" ({semantic_note})"
        if mode == "hybrid" and not semantic_available
        else ""
    )
    return (
        f"[检索元信息] mode={mode} literal_engine={literal_engine} "
        f"semantic_available={str(semantic_available).lower()}{note}"
    )


def _paging_notice(
    query: str,
    total: int,
    start: int,
    shown_end: int,
    limit: int,
    *,
    has_sem: bool,
) -> str:
    if shown_end < total:
        lim_note = f", limit={limit}" if limit > 0 else ""
        return (
            f"[分页提示] 字面命中共 {total} 条，本次返回第 {start + 1}-{shown_end} 条"
            f"（剩余 {total - shown_end} 条）；继续查看请再次调用并传 "
            f"offset={shown_end}{lim_note}"
        )
    if total == 0 and not has_sem:
        return f"No matches for query: {query}"
    return ""
