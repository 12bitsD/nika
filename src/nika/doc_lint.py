"""Deterministic document quality linter for Wiki and Feishu Markdown docs.

Enforces core human-first document craft invariants:
1. All HTTP(S) links embedded with '>>' anchor; zero bare/exposed URLs.
2. Zero code line-number noise (e.g. ':12-45', 'L12-L45', '第12-45行').
3. At most 5 top-level sections and at most 5 hierarchy/nesting layers.
4. Any Mermaid diagram must be strict B&W minimalist (neutral/grayscale,
   zero chromatic colors) with explicit semantic shape combinations.
5. Restrained, useful code blocks & ASCII diagrams (no raw multi-ten-line
   code dumps, no wrapping ordinary prose in fences, bounded ASCII width).
6. Zero dense wall-of-text prose paragraphs (>280 chars without breaks).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_FENCE_START_RE = re.compile(r"^\s*(?P<marker>`{3,}|~{3,})(?P<lang>[^\s`~]*)")
_INLINE_CODE_RE = re.compile(r"(`+)([^`\n]+?)\1")
_MD_LINK_RE = re.compile(
    r"\[(?P<label>[^\]]*)\]\(\s*"
    r"(?P<url>https?://(?:[^()\s]|\([^()\s]*\))+?)"
    r"(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?\s*\)"
)
_BARE_URL_RE = re.compile(r"https?://[^\s<>)\]]+")
_FILE_LINE_RE = re.compile(
    r"(?:\.(?:py|ts|tsx|js|jsx|go|rs|java|cpp|c|h|md|yaml|yml|toml|json|sql))"
    r"[：:]\d+(?:\s*(?:[-–—~～…]|至|到)\s*\d+)?\b",
    re.IGNORECASE,
)
_LINE_RANGE_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])L\d+\s*(?:[-–—~～…]|至|到)\s*L?\d+\b"
    r"|(?:^|[\s(（\[`])L\d{2,}\b"
    r"|第\s*\d+(?:\s*(?:[-–—~～…]|至|到)\s*\d+)?\s*行"
    r"|\blines?\s+\d+(?:\s*(?:[-–—~～…]|至|到)\s*\d+)?\b)",
    re.IGNORECASE,
)
_HEADING_RE = re.compile(r"^(#{1,6})\s+\S")
_LIST_ITEM_RE = re.compile(r"^([ ]*)(?:[-*+]|\d+\.)\s+\S")
_HEX_COLOR_RE = re.compile(
    r"#([0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{4}|[0-9a-fA-F]{3})\b"
)
_FUNC_COLOR_RE = re.compile(
    r"\b(?P<name>rgba?|hsla?)\(\s*(?P<args>[^)]*)\)", re.IGNORECASE
)
_CHROMATIC_NAME_RE = re.compile(
    r"(?:fill|stroke|color|background)\s*:\s*"
    r"(red|blue|green|yellow|orange|purple|pink|cyan|teal|violet"
    r"|lime|gold|navy|coral|indigo|magenta|crimson|skyblue|lightgreen"
    r"|darkred|darkblue|darkgreen|salmon|tomato|rebeccapurple|maroon"
    r"|olive|aqua|fuchsia|turquoise|khaki|orchid|plum|peru|sienna)\b",
    re.IGNORECASE,
)
_MERMAID_COMMENT_RE = re.compile(r"(?m)^\s*%%(?!\{).*$")
_MONOCHROME_THEME_RE = re.compile(
    r"""['"]theme['"]\s*:\s*['"](?:neutral|base)['"]""",
    re.IGNORECASE,
)
_BAD_THEME_RE = re.compile(
    r"""['"]theme['"]\s*:\s*['"](forest|default|dark)['"]""",
    re.IGNORECASE,
)
_CYLINDER_RE = re.compile(r"\b[A-Za-z0-9_]+\[\([^)]+\)\]")
_PILL_RE = re.compile(r"\b[A-Za-z0-9_]+\(\[[^\]]+\]\)")
_DIAMOND_RE = re.compile(r"\b[A-Za-z0-9_]+\{[^{}]+\}")
_BOX_RE = re.compile(r"\b[A-Za-z0-9_]+\[(?![(\[])[^\]]+\]")

_BOX_DRAWING_RE = re.compile(r"[┌┐└┘├┤┬┴┼│─═║╔╗╚╝►▼▲◄→←↓↑]")
_ASCII_STRUCT_RE = re.compile(
    r"(?:\+[-=]{2,}\+|[-=]{2,}>|<[-=]{2,}|\|[^|\n]+\||\+--|`--|\|--)"
)
_ASCII_ARROW_RE = re.compile(r"(?:──+►|─+>|==+>|--+>|->|──►|→)")
_CODE_SYNTAX_RE = re.compile(
    r"(?:[{}\[\]=;$]|^\s*[\w.-]+\s*:\s*\S|^\s*(?:curl|git|nika|python|pytest|"
    r"docker|kubectl|export|GET|POST|PUT|DELETE|SELECT|INSERT|CREATE|def |class )\b"
    r"|--[a-z0-9-]+|/[a-z0-9_.-]+/[a-z0-9_.-]+)",
    re.MULTILINE,
)
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_PROSE_PUNCT_RE = re.compile(r"[。！？；]")

MAX_DOC_SECTIONS = 5
MAX_DOC_DEPTH = 5
MAX_CODE_BLOCK_LINES = 30
MAX_CODE_BLOCKS = 5
MAX_ASCII_DISPLAY_COLS = 84
MAX_PROSE_PARAGRAPH_CHARS = 280


@dataclass(frozen=True)
class MermaidAudit:
    """Audit summary for all Mermaid diagram blocks inside a document."""

    block_count: int
    monochrome_ok: bool
    semantic_shapes: tuple[str, ...]
    issues: tuple[str, ...]


@dataclass(frozen=True)
class CodeBlockAudit:
    """Audit summary for non-Mermaid fenced code blocks and ASCII diagrams."""

    total_blocks: int
    ascii_diagram_count: int
    non_ascii_code_count: int
    max_lines: int
    max_ascii_width: int
    issues: tuple[str, ...]


@dataclass(frozen=True)
class DocLintReport:
    """Structured deterministic lint result for one Markdown document."""

    issues: tuple[str, ...]
    link_count: int
    h2_count: int
    max_depth: int
    mermaid: MermaidAudit
    code_blocks: CodeBlockAudit
    max_paragraph_chars: int = 0

    @property
    def clean(self) -> bool:
        return not self.issues


@dataclass(frozen=True)
class _ParsedFence:
    lang: str
    lines: tuple[str, ...]


def _is_fence_close(line: str, marker: str) -> bool:
    stripped = line.strip()
    return (
        len(stripped) >= len(marker)
        and stripped[0] == marker[0]
        and all(ch == marker[0] for ch in stripped)
    )


def _split_document_blocks(
    markdown: str,
) -> tuple[list[str], list[str], list[_ParsedFence], bool]:
    cur_marker = ""
    cur_lang = ""
    cur_lines: list[str] = []
    prose: list[str] = []
    fences: list[_ParsedFence] = []
    for line in markdown.splitlines():
        if not cur_marker:
            fm = _FENCE_START_RE.match(line)
            if fm:
                cur_marker = fm.group("marker")
                cur_lang = fm.group("lang").lower()
                cur_lines = []
            else:
                prose.append(line)
            continue
        if _is_fence_close(line, cur_marker):
            fences.append(_ParsedFence(cur_lang, tuple(cur_lines)))
            cur_marker = ""
            continue
        cur_lines.append(line)
    unclosed = bool(cur_marker)
    if unclosed:
        fences.append(_ParsedFence(cur_lang, tuple(cur_lines)))
        prose.extend(cur_lines)
    mermaids = ["\n".join(b.lines) for b in fences if b.lang == "mermaid"]
    code_blocks = [b for b in fences if b.lang != "mermaid"]
    return prose, mermaids, code_blocks, unclosed


def _display_width(line: str) -> int:
    total = 0
    for ch in line:
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def _is_ascii_diagram(block: _ParsedFence) -> bool:
    if block.lang in {
        "python",
        "py",
        "json",
        "yaml",
        "yml",
        "toml",
        "sql",
        "bash",
        "sh",
        "shell",
        "zsh",
        "javascript",
        "js",
        "typescript",
        "ts",
        "go",
        "rust",
        "http",
    }:
        return False
    non_empty = [ln for ln in block.lines if ln.strip()]
    if not non_empty:
        return False
    box_lines = sum(1 for ln in non_empty if _BOX_DRAWING_RE.search(ln))
    if box_lines >= 2:
        return True
    struct_lines = sum(1 for ln in non_empty if _ASCII_STRUCT_RE.search(ln))
    if struct_lines >= 2:
        return True
    arrows = sum(len(_ASCII_ARROW_RE.findall(ln)) for ln in non_empty)
    return arrows >= 2


def _looks_like_prose_abuse(block: _ParsedFence) -> bool:
    if block.lang not in ("", "text", "txt", "markdown", "md"):
        return False
    body = "\n".join(block.lines).strip()
    if not body or _CODE_SYNTAX_RE.search(body):
        return False
    cjk_count = len(_CJK_CHAR_RE.findall(body))
    return cjk_count >= 25 and bool(_PROSE_PUNCT_RE.search(body))


def _audit_code_blocks(blocks: list[_ParsedFence]) -> CodeBlockAudit:
    if not blocks:
        return CodeBlockAudit(0, 0, 0, 0, 0, ())
    issues: list[str] = []
    ascii_cnt = 0
    max_lines = 0
    max_ascii_w = 0
    for idx, blk in enumerate(blocks, 1):
        n_lines = len(blk.lines)
        max_lines = max(max_lines, n_lines)
        if n_lines > MAX_CODE_BLOCK_LINES:
            issues.append(
                f"code_block_{idx}_too_long({n_lines}>{MAX_CODE_BLOCK_LINES})"
            )
        if _is_ascii_diagram(blk):
            ascii_cnt += 1
            width = max((_display_width(ln) for ln in blk.lines), default=0)
            max_ascii_w = max(max_ascii_w, width)
            if width > MAX_ASCII_DISPLAY_COLS:
                issues.append(
                    f"ascii_diagram_{idx}_too_wide({width}>{MAX_ASCII_DISPLAY_COLS})"
                )
        elif _looks_like_prose_abuse(blk):
            issues.append(f"prose_in_code_block_{idx}")
    if len(blocks) > MAX_CODE_BLOCKS:
        issues.append(f"too_many_code_blocks({len(blocks)}>{MAX_CODE_BLOCKS})")
    return CodeBlockAudit(
        total_blocks=len(blocks),
        ascii_diagram_count=ascii_cnt,
        non_ascii_code_count=len(blocks) - ascii_cnt,
        max_lines=max_lines,
        max_ascii_width=max_ascii_w,
        issues=tuple(issues[:4]),
    )


def _is_grayscale_hex(hex_digits: str) -> bool:
    low = hex_digits.lower()
    if len(low) in (3, 4):
        return low[0] == low[1] == low[2]
    return low[0:2] == low[2:4] == low[4:6]


_NUM_TOKEN_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)%?$")


def _is_grayscale_color_func(*, name: str, args: str) -> bool:
    parts = [p for p in re.split(r"[\s,/]+", args.strip()) if p]
    if len(parts) < 3 or not all(_NUM_TOKEN_RE.match(p) for p in parts[:3]):
        return True
    if name.lower().startswith("hsl"):
        return float(parts[1].rstrip("%")) == 0.0
    channels = [float(p.rstrip("%")) for p in parts[:3]]
    return channels[0] == channels[1] == channels[2]


def _find_chromatic_color(cleaned: str) -> str | None:
    for hm in _HEX_COLOR_RE.finditer(cleaned):
        if not _is_grayscale_hex(hm.group(1)):
            return f"#{hm.group(1)}"
    for fm in _FUNC_COLOR_RE.finditer(cleaned):
        if not _is_grayscale_color_func(
            name=fm.group("name"), args=fm.group("args")
        ):
            return fm.group(0)
    cm = _CHROMATIC_NAME_RE.search(cleaned)
    return cm.group(1) if cm else None


def _collect_semantic_shapes(block: str) -> set[str]:
    shapes: set[str] = set()
    low = block.lower()
    if "sequencediagram" in low:
        shapes.add("sequence")
    if "statediagram" in low:
        shapes.add("state")
    if _CYLINDER_RE.search(block):
        shapes.add("cylinder")
    if _PILL_RE.search(block):
        shapes.add("pill")
    if _DIAMOND_RE.search(block):
        shapes.add("diamond")
    if _BOX_RE.search(block):
        shapes.add("box")
    return shapes


def audit_mermaid_blocks(blocks: list[str]) -> MermaidAudit:
    """Audit Mermaid blocks for B&W monochrome compliance and semantic shapes."""
    if not blocks:
        return MermaidAudit(0, True, (), ())
    issues: list[str] = []
    all_shapes: set[str] = set()
    mono_ok = True
    for idx, block in enumerate(blocks, 1):
        cleaned = _MERMAID_COMMENT_RE.sub("", block)
        bad_theme = _BAD_THEME_RE.search(cleaned)
        if bad_theme:
            mono_ok = False
            issues.append(f"diagram_{idx}_non_bw_theme({bad_theme.group(1)})")
        if not _MONOCHROME_THEME_RE.search(cleaned):
            mono_ok = False
            issues.append(f"diagram_{idx}_missing_bw_init_theme")
        chromatic = _find_chromatic_color(cleaned)
        if chromatic is not None:
            mono_ok = False
            issues.append(f"diagram_{idx}_chromatic_color({chromatic})")
        all_shapes |= _collect_semantic_shapes(cleaned)
    return MermaidAudit(
        block_count=len(blocks),
        monochrome_ok=mono_ok,
        semantic_shapes=tuple(sorted(all_shapes)),
        issues=tuple(issues[:4]),
    )


def _strip_inline_code(prose: str) -> str:
    return _INLINE_CODE_RE.sub(" ", prose)


def _check_links(prose: str) -> tuple[int, list[str]]:
    issues: list[str] = []
    link_count = 0
    for match in _MD_LINK_RE.finditer(prose):
        link_count += 1
        label = match.group("label").strip()
        if "http://" in label.lower() or "https://" in label.lower():
            issues.append(f"exposed_url_label({label[:32]})")
        elif ">>" not in label:
            issues.append(f"link_missing_arrows({label[:24]})")
    without_md_links = _MD_LINK_RE.sub("", prose)
    for bare in _BARE_URL_RE.finditer(_strip_inline_code(without_md_links)):
        issues.append(f"bare_url({bare.group(0)[:40]})")
    return link_count, issues


def _check_code_lines(prose: str) -> list[str]:
    hits: list[str] = []
    for pat in (_FILE_LINE_RE, _LINE_RANGE_RE):
        for match in pat.finditer(prose):
            hits.append(match.group(0).strip())
            if len(hits) >= 4:
                return [f"code_line_noise({', '.join(hits)})"]
    return [f"code_line_noise({', '.join(hits)})"] if hits else []


def _measure_structure(lines: list[str]) -> tuple[int, int, list[str]]:
    h2_count = 0
    h3_count = 0
    active_heading = 0
    max_depth = 0
    for line in lines:
        hm = _HEADING_RE.match(line)
        if hm:
            lvl = len(hm.group(1))
            active_heading = lvl
            max_depth = max(max_depth, lvl)
            h2_count += 1 if lvl == 2 else 0
            h3_count += 1 if lvl == 3 else 0
            continue
        lm = _LIST_ITEM_RE.match(line)
        if lm:
            indent_lvl = len(lm.group(1)) // 2 + 1
            max_depth = max(max_depth, active_heading + indent_lvl)
    issues: list[str] = []
    top_sections = h2_count if h2_count > 0 else h3_count
    if top_sections > MAX_DOC_SECTIONS:
        issues.append(f"too_many_sections({top_sections}>{MAX_DOC_SECTIONS})")
    if max_depth > MAX_DOC_DEPTH:
        issues.append(f"too_deep({max_depth}>{MAX_DOC_DEPTH})")
    return h2_count, max_depth, issues


def _check_wall_of_text(lines: list[str]) -> tuple[int, list[str]]:
    max_para = 0
    buf: list[str] = []
    for raw in (*lines, ""):
        stripped = raw.strip()
        is_break = (
            not stripped
            or stripped.startswith(("#", ">", "|", "---", "***"))
            or bool(_LIST_ITEM_RE.match(raw))
        )
        if is_break:
            if buf:
                visible = _MD_LINK_RE.sub(r"\1", "".join(buf))
                max_para = max(max_para, len(visible))
                buf = []
            continue
        buf.append(stripped)
    issues = (
        [f"wall_of_text({max_para}>{MAX_PROSE_PARAGRAPH_CHARS})"]
        if max_para > MAX_PROSE_PARAGRAPH_CHARS
        else []
    )
    return max_para, issues


def lint_document_markdown(
    markdown: str, *, check_section_count: bool = True
) -> DocLintReport:
    """Lint Markdown prose, code blocks, and Mermaid blocks against doc rules."""
    lines, mermaids, raw_blocks, unclosed = _split_document_blocks(markdown)
    prose = "\n".join(lines)
    link_count, link_issues = _check_links(prose)
    h2_count, max_depth, struct_issues = _measure_structure(lines)
    if not check_section_count:
        struct_issues = [
            i for i in struct_issues if not i.startswith("too_many_sections(")
        ]
    max_para, wall_issues = _check_wall_of_text(lines)
    mermaid_audit = audit_mermaid_blocks(mermaids)
    cb_audit = _audit_code_blocks(raw_blocks)
    all_issues = (
        *link_issues[:3],
        *_check_code_lines(prose),
        *(("unclosed_fence",) if unclosed else ()),
        *struct_issues,
        *wall_issues,
        *mermaid_audit.issues,
        *cb_audit.issues,
    )
    return DocLintReport(
        issues=all_issues,
        link_count=link_count,
        h2_count=h2_count,
        max_depth=max_depth,
        mermaid=mermaid_audit,
        code_blocks=cb_audit,
        max_paragraph_chars=max_para,
    )


def format_doc_lint_notice(report: DocLintReport) -> str:
    """Format compact harness warning footer when lint issues exist."""
    if report.clean:
        return ""
    joined = "; ".join(report.issues)
    return (
        f"\n[doc_lint: {joined} — 链接嵌成 [>>](url)、去代码行号、≤5 层、"
        "图表用 %%{init: {'theme': 'neutral'}}%% 黑白语义图、代码块克制不包正文且 "
        "ASCII 控宽、长段拆短易读]"
    )
