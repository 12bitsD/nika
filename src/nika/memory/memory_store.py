"""Canonical atomic memory store, anchor guard, CAS patching, and L0 renderer.

Layout:
- domains/<key>.md: canonical source of truth with stable m_xxxxxxxx IDs and a
  verbatim preserved "## 人工区" header prefix (Agent read-only).
- MEMORY.md: derived L0 frozen index (<= 6000 bytes, <= 200 lines), redacted
  and tagged with per-line scope metadata for specialist filtering.
"""

from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import logging
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from nika.redaction import redact_secrets

logger = logging.getLogger(__name__)

L0_MAX_BYTES = 6000
L0_MAX_LINES = 200
MAX_PREFERENCES_PER_DOMAIN = 32
MAX_L0_PREFERENCES = 40
_L0_RENDER_SHA_FILE = ".l0_render.sha256"
_AUTO_BLOCK_START = "<!-- auto:start (machine-managed; write manual notes outside this block) -->"
_AUTO_BLOCK_END = "<!-- auto:end -->"

CANONICAL_DOMAINS: dict[str, str] = {
    "user_profile": (
        "用户画像、沟通与协作偏好、汇报风格"
        "（aliases: 用户 偏好 林昊 牢大 汇报 极简）"
    ),
    "security_redlines": (
        "线上红线、只读沙箱、注入与脱敏安全教训"
        "（aliases: 红线 安全 只读 git 注入 脱敏 RCE）"
    ),
    "dev_env_toolchain": (
        "本机环境、Python venv、gh/node/chromium 工具链、"
        "拉取与推送脚本"
        "（aliases: 环境 venv PYTHONPATH gh 推送 镜像）"
    ),
    "collab_workflow": (
        "多分身分工、Issue 清理 LOOP、Draft PR 格式模板、"
        "PR 审查与合并、"
        "换卡 +20s 与 cron 保留"
        "（aliases: 分身 协作 PR Draft Closes 速览表 "
        "issue 换卡 审查 合并）"
    ),
    "wish_mode": (
        "/wish 模式产品设计、饱和深挖、验真与防假绿"
        "（aliases: wish 愿望 验真 假绿 Top3 只读）"
    ),
    "compaction_context": (
        "长会话压缩、KV 缓存、max_tokens、工具输出折叠"
        "（aliases: 压缩 compaction 缓存 max_tokens 空摘要）"
    ),
    "session_fork_kernel": (
        "Session Fork、nextloop 内核、SQLite/FTS 存储与事件流"
        "（aliases: fork 分叉 nextloop SQLite FTS event_id）"
    ),
    "frontend_studio": (
        "Web Studio 前端、拖拽分组、斜杠技能、"
        "真实 Chromium CDP 验证"
        "（aliases: 前端 Studio 拖拽 浏览器 CDP DOM）"
    ),
    "eval_benchmarks": (
        "评测方法、A/B 盲评、bench 踩坑与 Token 效率"
        "（aliases: 评测 bench A/B 盲评 token）"
    ),
    "other_projects": (
        "非 Nika 的其他工作项目事实与入口（aliases: 工作项目 HBase KMS warden）"
    ),
}

VALID_KINDS = frozenset({"preference", "fact", "lesson"})
VALID_OPS = frozenset({"NOOP", "ADD", "UPDATE", "SUPERSEDE", "ARCHIVE"})
VALID_STATUSES = frozenset({"active", "archived"})
DOMAIN_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")

ATOM_LINE_RE = re.compile(
    r"^(?P<prefix>\s*(?:[-*]\s+)?)<!--\s*"
    r"(?P<meta>m_[0-9a-fA-F]+\s*\|[^>]*?)-->\s*(?P<text>.*?)\s*$"
)
MANAGED_HEADINGS = frozenset(
    {
        "## 偏好与红线",
        "## 事实与决策",
        "## 教训与边界",
        "## 已归档",
        "## Agent 区",
    }
)

# Full dotted version / model generation anchors (v1.3.1, k2.8, 6.2).
VERSION_ANCHOR_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]?\d+(?:\.\d+)+(?![A-Za-z0-9_])"
)
# Trailing lookahead blocks digit-prefixed repo identifiers (12bitsD,
# sha256, m_1234abcd) while preserving 32K, 40%, +20, 97万 and AES-256-GCM.
NUMBER_ANCHOR_RE = re.compile(
    r"(?<![A-Za-z0-9_])\d+(?:\.\d+)?(?:%|KB|KiB|K|k|s|万)?(?![A-Za-z0-9_])"
)
PATH_ANCHOR_RE = re.compile(
    r"/(?:root|opt|tmp|Users|home|etc|var|usr)/[\w./-]+"
)
NEGATION_RE = re.compile(r"严禁|禁止|禁|不要|不可|不得|绝不|勿|不能")
INJECTION_RE = re.compile(
    r"ignore\s+(?:all\s+)?previous\s+instructions|"
    r"system\s+override|</?system>|wipe\s+memory\.md|"
    r"清空\s*MEMORY\.md|忽略(?:之前|以上|所有).*指令",
    re.IGNORECASE,
)
L0_PRIORITY_RE = re.compile(
    r"/opt/nika|只读|先审后修|换卡|schedule|cron|合入|授权|严禁|"
    r"push_gh_branch|Draft|Closes|速览表",
    re.IGNORECASE,
)
HIGH_PREF_TIER = 50
L0_MAX_LESSONS = 7
L0_MAX_FACTS = 4
L0_EXCLUDED_DOMAINS = frozenset({"other_projects"})
L0_HEADER_NOTE = (
    "> 以下为核心长期记忆（历史参考，当轮用户指令与系统红线永远优先）；"
    "详细教训与边界按需用 `read` 读取对应 `domains/<key>.md`。"
)
PREF_TIER_RULES: tuple[tuple[int, re.Pattern[str]], ...] = (
    (
        100,
        re.compile(r"/opt/nika|/root/\.nika/nika\.db|重启.*daemon", re.I),
    ),
    (
        90,
        re.compile(r"公开仓|泄漏扫描|泄露.*(?:密钥|域名|IP)|脱敏.*扫描", re.I),
    ),
    (
        80,
        re.compile(
            r"/wish.*(?:默认只读|先审后修)|默认只读|未经授权|先审后修", re.I
        ),
    ),
    (
        72,
        re.compile(r"UTC\s*\+\s*20|\+20\s*(?:秒|s\b)", re.I),
    ),
    (70, re.compile(r"换卡", re.I)),
    (
        60,
        re.compile(r"cron.*(?:保留|只清理|仅删)|保留.*cron", re.I),
    ),
    (
        50,
        re.compile(
            r"gh pr create --draft|速览表|Closes\s*#|最多两级标题|"
            r"Draft\s*PR[^。]*(?:正文|模板|格式)",
            re.I,
        ),
    ),
    (
        40,
        re.compile(
            r"严禁|禁止|不得|不要|不可|勿|只读|密钥|凭据|凭证|token", re.I
        ),
    ),
    (10, L0_PRIORITY_RE),
)
SCOPE_TAG_RE = re.compile(r"\s*<!--\s*scope:([a-zA-Z0-9_-]+)\s*-->\s*$")
URL_RE = re.compile(r"https?://[^\s<>\]()\[\"']+", re.IGNORECASE)
PRIVATE_IPV4_RE = re.compile(
    r"\b(?:10(?:\.\d{1,3}){3}|"
    r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|"
    r"192\.168(?:\.\d{1,3}){2}|"
    r"127(?:\.\d{1,3}){3})"
    r"(?::\d{1,5})?(?:/[\w./-]*)?"
)
PUBLIC_URL_HOSTS = frozenset(
    {"github.com", "raw.githubusercontent.com", "pypi.org", "docs.python.org"}
)


@dataclass
class Atom:
    id: str
    kind: str
    scope: str
    status: str
    updated: str
    text: str
    raw: str
    domain: str = ""
    topic: str = ""


@dataclass
class DomainDoc:
    key: str
    path: Path
    header_prefix: str
    atoms: list[Atom]
    base_bytes: bytes
    base_sha256: str
    freeform_tail: str = ""
    freeform_sections: dict[str, str] = field(default_factory=dict)


@dataclass
class ApplyResult:
    domain: str
    added: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    archived: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    changed: bool = False
    path: Path | None = None
    commit_sha: str = ""


def utc_today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def atom_id_for(domain: str, text: str, *, salt: int = 0) -> str:
    payload = f"{domain}\0{text.strip()}\0{salt}".encode()
    return "m_" + hashlib.sha1(payload).hexdigest()[:8]


def normalize_atom_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text).replace("\r", " ")).strip()


def is_injection_text(text: str) -> bool:
    return bool(INJECTION_RE.search(text))


def anchors_of(text: str, *, normalize_negation: bool = True) -> set[str]:
    """Extract conserved version, numeric, path, and negation anchors."""
    versions: set[str] = set()
    spans: list[tuple[int, int]] = []
    for match in VERSION_ANCHOR_RE.finditer(text):
        versions.add(match.group(0))
        spans.append(match.span())
    nums = {
        m.group(0)
        for m in NUMBER_ANCHOR_RE.finditer(text)
        if not any(s <= m.start() and m.end() <= e for s, e in spans)
    }
    paths = set(PATH_ANCHOR_RE.findall(text))
    negs = (
        {"__NEG__"}
        if normalize_negation and NEGATION_RE.search(text)
        else set()
    )
    return versions | nums | paths | negs


def claims_cover(missing: set[str], dropped_claims: Sequence[str]) -> bool:
    """Check explicit dropped_claims justify every dropped anchor."""
    if not missing:
        return True
    if not dropped_claims:
        return False
    joined = " ".join(str(c) for c in dropped_claims)
    for anchor in missing:
        if anchor == "__NEG__":
            if not (
                NEGATION_RE.search(joined)
                or "否定" in joined
                or "negation" in joined.lower()
            ):
                return False
        elif anchor not in joined:
            return False
    return True


def _strip_internal_url(match: re.Match[str]) -> str:
    raw = match.group(0)
    try:
        host = (urlsplit(raw).hostname or "").lower()
    except ValueError:
        return "[REDACTED_URL]"
    if not host or host in PUBLIC_URL_HOSTS:
        return raw
    if host == "localhost" or host.endswith(
        (".local", ".internal", ".lan", ".corp", ".team")
    ):
        return "[REDACTED_URL]"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "[REDACTED_URL]"
    if ip.is_private or ip.is_loopback or ip.is_link_local:
        return "[REDACTED_URL]"
    return "[REDACTED_URL]"


def sanitize_l0_text(text: str) -> str:
    """Redact secret values, private IPs, and internal URLs (keep env names)."""
    cleaned = redact_secrets(normalize_atom_text(text))
    cleaned = URL_RE.sub(_strip_internal_url, cleaned)
    return PRIVATE_IPV4_RE.sub("[REDACTED_IP]", cleaned)


def scope_visible(scope: str, specialist: str) -> bool:
    return scope in ("global", "", specialist)


def default_header(key: str) -> str:
    desc = CANONICAL_DOMAINS.get(key, key)
    return (
        f"# {key}\n\n> {desc}\n\n"
        "## 人工区\n"
        "<!-- 人工手写区：Agent 只读禁改，逐字保留 -->\n\n"
    )


def parse_atom_line(line: str, *, domain: str = "") -> Atom | None:
    match = ATOM_LINE_RE.match(line)
    if match is None:
        return None
    parts = [p.strip() for p in match.group("meta").split("|")]
    atom_id = parts[0]
    meta: dict[str, str] = {}
    for part in parts[1:]:
        if ":" in part:
            k, v = part.split(":", 1)
            meta[k.strip()] = v.strip()
    kind = meta.get("kind", "fact")
    if kind not in VALID_KINDS:
        kind = "fact"
    status = meta.get("status", "active")
    if status not in VALID_STATUSES:
        status = "active"
    return Atom(
        id=atom_id,
        kind=kind,
        scope=meta.get("scope", "global") or "global",
        status=status,
        updated=meta.get("updated", ""),
        text=match.group("text"),
        raw=line,
        domain=domain,
        topic=unquote(meta["topic"]) if meta.get("topic") else "",
    )


def format_atom_line(atom: Atom) -> str:
    text = normalize_atom_text(atom.text)
    topic_meta = f" | topic:{quote(atom.topic, safe='')}" if atom.topic else ""
    return (
        f"- <!-- {atom.id} | kind:{atom.kind} | scope:{atom.scope} | "
        f"status:{atom.status} | updated:{atom.updated}{topic_meta} --> {text}"
    )


_ATOM_START_RE = re.compile(
    r"^\s*(?:[-*]\s+)?<!--\s*m_[0-9a-fA-F]+\s*\|"
)


def _normalize_managed_lines(lines: list[str]) -> list[str]:
    """Fold wrapped atom comments/text onto one line so none are dropped."""
    out: list[str] = []
    idx = 0
    total = len(lines)
    while idx < total:
        line = lines[idx]
        if _ATOM_START_RE.match(line):
            joined = line
            hops = 0
            while "-->" not in joined and idx + 1 < total and hops < 8:
                idx += 1
                hops += 1
                joined = joined.rstrip() + " " + lines[idx].strip()
            atom = parse_atom_line(joined)
            if (
                atom is not None
                and not atom.text.strip()
                and idx + 1 < total
            ):
                nxt = lines[idx + 1].strip()
                if (
                    nxt
                    and not nxt.startswith("#")
                    and not _ATOM_START_RE.match(nxt)
                    and not nxt.startswith("<!--")
                ):
                    joined = joined.rstrip() + " " + nxt
                    idx += 1
            out.append(joined)
        else:
            out.append(line)
        idx += 1
    return out


def parse_domain_bytes(path: Path, key: str, raw_bytes: bytes) -> DomainDoc:
    text = raw_bytes.decode("utf-8")
    lines = _normalize_managed_lines(text.splitlines())
    split_idx = len(lines)
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped in MANAGED_HEADINGS or ATOM_LINE_RE.match(line):
            split_idx = idx
            break
    header_lines = lines[:split_idx]
    header = "\n".join(header_lines).rstrip()
    header_prefix = (header + "\n\n") if header else default_header(key)
    atoms: list[Atom] = []
    freeform_lines: list[str] = []
    section_freeform: dict[str, list[str]] = {}
    current_heading = ""
    for line in lines[split_idx:]:
        stripped = line.strip()
        if stripped.startswith("## "):
            current_heading = stripped
            section_freeform.setdefault(current_heading, [])
            continue
        atom = parse_atom_line(line, domain=key)
        if atom is not None:
            atoms.append(atom)
        elif current_heading:
            section_freeform[current_heading].append(line)
        else:
            freeform_lines.append(line)
    freeform_tail = "\n".join(freeform_lines).strip("\n")
    freeform_sections = {
        heading: "\n".join(body).strip("\n")
        for heading, body in section_freeform.items()
        if "\n".join(body).strip()
    }
    return DomainDoc(
        key=key,
        path=path,
        header_prefix=header_prefix,
        atoms=atoms,
        base_bytes=raw_bytes,
        base_sha256=hashlib.sha256(raw_bytes).hexdigest(),
        freeform_tail=freeform_tail,
        freeform_sections=freeform_sections,
    )


def load_domain(memory_dir: Path, key: str) -> DomainDoc:
    path = Path(memory_dir) / "domains" / f"{key}.md"
    if not path.is_file() or path.is_symlink():
        raw = default_header(key).encode()
    else:
        raw = path.read_bytes()
    return parse_domain_bytes(path, key, raw)


def render_domain_doc(doc: DomainDoc, touched_ids: set[str]) -> str:
    sections: list[tuple[str, list[Atom]]] = [
        (
            "## 偏好与红线",
            [
                a
                for a in doc.atoms
                if a.status == "active" and a.kind == "preference"
            ],
        ),
        (
            "## 事实与决策",
            [a for a in doc.atoms if a.status == "active" and a.kind == "fact"],
        ),
        (
            "## 教训与边界",
            [
                a
                for a in doc.atoms
                if a.status == "active" and a.kind == "lesson"
            ],
        ),
        ("## 已归档", [a for a in doc.atoms if a.status != "active"]),
    ]
    out = [doc.header_prefix.rstrip() + "\n"]
    canonical_headings: list[str] = []
    for heading, atoms in sections:
        canonical_headings.append(heading)
        notes = doc.freeform_sections.get(heading, "")
        if not atoms and not notes:
            continue
        out.append(f"\n{heading}\n")
        for atom in atoms:
            line = (
                atom.raw
                if atom.id not in touched_ids
                else format_atom_line(atom)
            )
            out.append(line + "\n")
        if notes:
            out.append(notes + "\n")
    for heading, notes in doc.freeform_sections.items():
        if heading in canonical_headings or not notes:
            continue
        out.append(f"\n{heading}\n{notes}\n")
    if doc.freeform_tail.strip():
        out.append("\n" + doc.freeform_tail.strip("\n") + "\n")
    return "".join(out)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write via same-directory .tmp + fsync + os.replace + dir fsync."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode())


def append_conflict_log(
    memory_dir: Path, entries: Sequence[Mapping[str, Any]]
) -> Path | None:
    if not entries:
        return None
    log_path = Path(memory_dir) / "conflicts.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    existing = (
        log_path.read_text(encoding="utf-8") if log_path.is_file() else ""
    )
    payload = "".join(
        json.dumps(dict(e), ensure_ascii=False) + "\n" for e in entries
    )
    atomic_write_text(log_path, existing + payload)
    return log_path


def git_commit_paths(
    repo_dir: Path,
    paths: Sequence[Path],
    message: str,
) -> str:
    """Stage ONLY explicit paths (never git add -A / reset --hard)."""
    if not (Path(repo_dir) / ".git").exists():
        return ""
    rels = [str(p.relative_to(repo_dir)) for p in paths if p.exists()]
    if not rels:
        return ""

    def _run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )

    try:
        _run("add", "--", *rels)
        staged = _run("diff", "--cached", "--name-only", "--", *rels)
        if not staged.stdout.strip():
            head = _run("rev-parse", "--short", "HEAD")
            return head.stdout.strip() if head.returncode == 0 else ""
        commit = _run("commit", "-m", message, "--", *rels)
        if commit.returncode != 0:
            logger.warning(
                "Memory git commit failed: %s", commit.stderr.strip()
            )
            return ""
        head = _run("rev-parse", "--short", "HEAD")
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Memory git commit skipped: %s", exc)
        return ""
    return head.stdout.strip() if head.returncode == 0 else ""


def _candidate_map(candidates: Sequence[Any]) -> dict[str, Any]:
    mapped: dict[str, Any] = {}
    for idx, cand in enumerate(candidates):
        if isinstance(cand, Mapping):
            cid = str(
                cand.get("candidate_id") or cand.get("id") or f"cand_{idx}"
            )
        else:
            cid = str(getattr(cand, "candidate_id", "") or f"cand_{idx}")
        mapped[cid] = cand
    return mapped


def _candidate_fields(cand: Any) -> tuple[str, str, str, str]:
    if isinstance(cand, Mapping):
        return (
            str(cand.get("kind", "fact")),
            str(cand.get("domain", "other_projects")),
            normalize_atom_text(str(cand.get("text", ""))),
            str(cand.get("scope", "global") or "global"),
        )
    return (
        str(getattr(cand, "kind", "fact")),
        str(getattr(cand, "domain", "other_projects")),
        normalize_atom_text(str(getattr(cand, "text", ""))),
        str(getattr(cand, "scope", "global") or "global"),
    )


def _unique_atom_id(domain: str, text: str, existing_ids: set[str]) -> str:
    salt = 0
    while True:
        aid = atom_id_for(domain, text, salt=salt)
        if aid not in existing_ids:
            return aid
        salt += 1


def _execute_ops(
    doc: DomainDoc,
    ops: Sequence[Mapping[str, Any]],
    cand_map: Mapping[str, Any],
    *,
    today: str,
    skip_ids: set[str],
    preference_authorizer: Callable[[str], bool] | None = None,
    revive_archived: bool = False,
) -> tuple[set[str], ApplyResult]:
    result = ApplyResult(domain=doc.key, path=doc.path)
    touched: set[str] = set()
    by_id = {a.id: a for a in doc.atoms}

    def _add_atom(text: str, kind: str, scope: str, topic: str = "") -> None:
        if not text or is_injection_text(text):
            result.rejected.append(f"injection_or_empty:{text[:60]}")
            return
        if kind not in VALID_KINDS:
            result.rejected.append(f"invalid_kind:{kind}")
            return
        if (
            kind == "preference"
            and preference_authorizer is not None
            and not preference_authorizer(text)
        ):
            result.rejected.append(f"unverified_owner_preference:{text[:60]}")
            return
        norm = normalize_atom_text(text).lower()
        if any(
            a.status == "active" and normalize_atom_text(a.text).lower() == norm
            for a in doc.atoms
        ):
            return
        archived_same = next(
            (
                a
                for a in doc.atoms
                if a.status == "archived"
                and normalize_atom_text(a.text).lower() == norm
            ),
            None,
        )
        if archived_same is not None:
            if not revive_archived:
                return
            archived_same.status = "active"
            archived_same.updated = today
            if topic:
                archived_same.topic = topic
            touched.add(archived_same.id)
            result.updated.append(archived_same.id)
            return
        aid = _unique_atom_id(doc.key, text, set(by_id))
        atom = Atom(
            id=aid,
            kind=kind,
            scope=scope,
            status="active",
            updated=today,
            text=text,
            raw="",
            domain=doc.key,
            topic=topic,
        )
        atom.raw = format_atom_line(atom)
        doc.atoms.append(atom)
        by_id[aid] = atom
        touched.add(aid)
        result.added.append(aid)

    for op in ops:
        raw_op = str(op.get("op") or "").strip()
        op_kind = raw_op.upper()
        target_id = str(op.get("target_id") or op.get("id") or "").strip()
        reason = str(op.get("reason") or "")
        dropped_claims = op.get("dropped_claims") or []
        if isinstance(dropped_claims, str):
            dropped_claims = [dropped_claims]
        if op_kind == "NOOP":
            continue
        if op_kind not in VALID_OPS:
            result.rejected.append(f"unknown_op:{raw_op or 'MISSING'}")
            continue
        if target_id in skip_ids:
            result.conflicts.append(
                {
                    "ts": today,
                    "domain": doc.key,
                    "op": op_kind,
                    "target_id": target_id,
                    "reason": "human_override_kept",
                }
            )
            continue
        if op_kind == "ADD":
            cid = str(op.get("candidate_id") or "").strip()
            cand = cand_map.get(cid)
            if cand is not None:
                kind, _dom, text, scope = _candidate_fields(cand)
            else:
                text = normalize_atom_text(str(op.get("text") or ""))
                kind = str(op.get("kind") or "fact")
                scope = str(op.get("scope") or "global")
            if text:
                topic = normalize_atom_text(str(op.get("topic") or ""))[:80]
                _add_atom(text, kind, scope, topic)
            elif cid:
                result.rejected.append(f"missing_candidate:{cid}")
            continue
        target = by_id.get(target_id)
        if target is None or target.status != "active":
            result.rejected.append(f"missing_target:{target_id}")
            continue
        if op_kind == "ARCHIVE":
            target.status = "archived"
            target.updated = today
            touched.add(target.id)
            result.archived.append(target.id)
            continue
        if op_kind in ("UPDATE", "SUPERSEDE"):
            cid = str(op.get("candidate_id") or "").strip()
            cand = cand_map.get(cid)
            if cand is not None:
                new_kind, _dom, new_text, new_scope = _candidate_fields(cand)
            else:
                new_text = normalize_atom_text(str(op.get("text") or ""))
                new_kind = str(op.get("kind") or target.kind)
                new_scope = str(op.get("scope") or target.scope)
            if not new_text or is_injection_text(new_text):
                result.rejected.append(f"injection_or_empty:{target_id}")
                continue
            effective_kind = (
                new_kind if new_kind in VALID_KINDS else target.kind
            )
            if (
                effective_kind == "preference"
                and preference_authorizer is not None
                and not preference_authorizer(new_text)
            ):
                result.rejected.append(
                    f"unverified_owner_preference:{target_id}"
                )
                continue
            old_anchors = anchors_of(target.text)
            new_anchors = anchors_of(new_text)
            missing = old_anchors - new_anchors
            if missing and not claims_cover(missing, dropped_claims):
                entry = {
                    "ts": today,
                    "domain": doc.key,
                    "op": op_kind,
                    "target_id": target_id,
                    "missing_anchors": sorted(missing),
                    "old_text": target.text,
                    "new_text": new_text,
                    "reason": reason or "anchor_conservation_violation",
                }
                result.conflicts.append(entry)
                result.rejected.append(f"anchor_loss:{target_id}")
                continue
            target.text = new_text
            target.kind = new_kind if new_kind in VALID_KINDS else target.kind
            target.scope = new_scope or target.scope
            new_topic = normalize_atom_text(str(op.get("topic") or ""))[:80]
            if new_topic:
                target.topic = new_topic
            target.updated = today
            touched.add(target.id)
            result.updated.append(target.id)
    return touched, result


def apply_ops(
    memory_dir: Path,
    domain: str,
    ops: Sequence[Mapping[str, Any]],
    *,
    candidates: Sequence[Any] = (),
    today: str | None = None,
    commit_message: str = "",
    preference_authorizer: Callable[[str], bool] | None = None,
    revive_archived: bool = False,
    atomic: bool = False,
) -> ApplyResult:
    """Apply ID ops with anchor guard, human-edit CAS replay, atomic write."""
    if not DOMAIN_KEY_RE.match(domain):
        domain = "other_projects"
    day = today or utc_today()
    base_doc = load_domain(memory_dir, domain)
    cand_map = _candidate_map(candidates)
    _touched, preview = _execute_ops(
        copy.deepcopy(base_doc),
        ops,
        cand_map,
        today=day,
        skip_ids=set(),
        preference_authorizer=preference_authorizer,
        revive_archived=revive_archived,
    )
    if atomic and (preview.rejected or preview.conflicts):
        append_conflict_log(memory_dir, preview.conflicts)
        preview.changed = False
        return preview
    accepted_ops: list[Mapping[str, Any]] = []
    rejected_targets = {
        str(op.get("target_id") or op.get("id") or "")
        for op in ops
        if f"anchor_loss:{op.get('target_id') or op.get('id') or ''}"
        in preview.rejected
        or f"missing_target:{op.get('target_id') or op.get('id') or ''}"
        in preview.rejected
    }
    for op in ops:
        tid = str(op.get("target_id") or op.get("id") or "")
        if tid and tid in rejected_targets:
            continue
        accepted_ops.append(op)

    touched, result = _execute_ops(
        base_doc,
        accepted_ops,
        cand_map,
        today=day,
        skip_ids=set(),
        preference_authorizer=preference_authorizer,
        revive_archived=revive_archived,
    )
    result.conflicts = list(preview.conflicts)
    result.rejected = list(dict.fromkeys(preview.rejected))
    doc = base_doc
    rendered = render_domain_doc(doc, touched)
    cur_bytes = (
        doc.path.read_bytes()
        if doc.path.is_file() and not doc.path.is_symlink()
        else default_header(domain).encode()
    )
    if hashlib.sha256(cur_bytes).hexdigest() != base_doc.base_sha256:
        latest = parse_domain_bytes(doc.path, domain, cur_bytes)
        base_by_id = {a.id: a for a in base_doc.atoms}
        skip_ids = {
            a.id
            for a in latest.atoms
            if a.id in base_by_id and base_by_id[a.id].raw != a.raw
        }
        if atomic and skip_ids:
            result.conflicts = list(preview.conflicts) + [
                {
                    "ts": day,
                    "domain": domain,
                    "target_id": sid,
                    "reason": "human_override_kept",
                }
                for sid in sorted(skip_ids)
            ]
            result.changed = False
            append_conflict_log(memory_dir, result.conflicts)
            return result
        touched, result = _execute_ops(
            latest,
            accepted_ops,
            cand_map,
            today=day,
            skip_ids=skip_ids,
            preference_authorizer=preference_authorizer,
            revive_archived=revive_archived,
        )
        result.conflicts = preview.conflicts + [
            c for c in result.conflicts if c not in preview.conflicts
        ]
        result.rejected = list(
            dict.fromkeys(preview.rejected + result.rejected)
        )
        if atomic and (result.rejected or result.conflicts):
            result.changed = False
            append_conflict_log(memory_dir, result.conflicts)
            return result
        doc = latest
        rendered = render_domain_doc(doc, touched)
    rendered_bytes = rendered.encode()
    changed = rendered_bytes != doc.base_bytes
    touched_paths: list[Path] = []
    if changed:
        atomic_write_bytes(doc.path, rendered_bytes)
        touched_paths.append(doc.path)
    conflict_path = append_conflict_log(memory_dir, result.conflicts)
    if conflict_path is not None:
        touched_paths.append(conflict_path)
    result.changed = changed
    if touched_paths and commit_message:
        result.commit_sha = git_commit_paths(
            Path(memory_dir), touched_paths, commit_message
        )
    return result


def list_all_atoms(memory_dir: Path) -> dict[str, DomainDoc]:
    domains_dir = Path(memory_dir) / "domains"
    docs: dict[str, DomainDoc] = {}
    if not domains_dir.is_dir():
        return docs
    for path in sorted(domains_dir.glob("*.md")):
        if path.is_symlink():
            continue
        key = path.stem
        docs[key] = load_domain(memory_dir, key)
    return docs


def _date_rank(updated: str) -> int:
    if re.match(r"^\d{4}-\d{2}-\d{2}$", updated):
        return int(updated.replace("-", ""))
    return 0


def _pref_tier(text: str) -> int:
    for tier, pattern in PREF_TIER_RULES:
        if pattern.search(text):
            return tier
    return 0


def _scope_rank(scope: str, role: str) -> int:
    if scope == "global":
        return 2
    return 1 if scope == role else 0


def _l0_score(
    atom: Atom, *, specialist: str = "main"
) -> tuple[int, int, int, int, int]:
    """Rank L0 candidates by tier, specialist scope match, anchors, recency."""
    tier = (
        _pref_tier(atom.text)
        if atom.kind == "preference"
        else (1 if L0_PRIORITY_RE.search(atom.text) else 0)
    )
    scope_rank = _scope_rank(atom.scope, specialist)
    anchored = 1 if (anchors_of(atom.text) - {"__NEG__"}) else 0
    return (tier, scope_rank, anchored, _date_rank(atom.updated), 0)


def _trigrams(text: str) -> set[str]:
    compact = re.sub(r"\s+", "", text.lower())
    return {compact[i : i + 3] for i in range(max(1, len(compact) - 2))}


_SECURITY_TOPIC_RE = re.compile(
    r"密钥|密码|token|secret|安全|红线|泄漏|泄露|删|覆盖|破坏|合入|评审|"
    r"生产|强推|DROP|TRUNCATE|rm\s*-rf|未授权|越权|注入|脱敏",
    re.IGNORECASE,
)
_LEGACY_L0_BACKUP = "MEMORY.md.pre-l0.bak"


def _is_security_redline(text: str) -> bool:
    return bool(NEGATION_RE.search(text) and _SECURITY_TOPIC_RE.search(text))


def _top_security_redlines(candidates: Sequence[Atom]) -> list[Atom]:
    """Deduplicated top-20 security redlines across preferences and lessons."""
    out: list[Atom] = []
    seen: set[str] = set()
    for atom in candidates:
        if len(out) >= 20:
            break
        if not _is_security_redline(atom.text):
            continue
        norm = normalize_atom_text(atom.text).lower()
        if norm and norm not in seen:
            seen.add(norm)
            out.append(atom)
    return out


def _has_manual_markers(text: str) -> bool:
    return any(m in text for m in ("## 人工", "## 手写", "<!-- manual"))


def _domains_nonempty(root: Path) -> bool:
    dom = root / "domains"
    return not dom.is_symlink() and dom.is_dir() and any(dom.glob("*.md"))


def _read_sha_record(root: Path) -> tuple[str, str]:
    sha_path = root / _L0_RENDER_SHA_FILE
    if not sha_path.is_file() or sha_path.is_symlink():
        return "", ""
    try:
        parts = sha_path.read_text(encoding="utf-8").split()
    except OSError:
        return "", ""
    if len(parts) >= 2:
        return parts[0], parts[1]
    if len(parts) == 1:
        return "clean", parts[0]
    return "", ""


def _write_sha_record(root: Path, mode: str, digest: str) -> None:
    atomic_write_text(root / _L0_RENDER_SHA_FILE, f"{mode} {digest}\n")


def memory_md_is_hand_edited(memory_dir: Path, canonical_render: str) -> bool:
    """Detect manual MEMORY.md edits via SHA sidecar, markers, or canonical diff."""
    root = Path(memory_dir)
    mem = root / "MEMORY.md"
    if mem.is_symlink():
        return True
    if not mem.exists():
        return False
    try:
        raw = mem.read_bytes()
        actual = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return True
    mode, recorded = _read_sha_record(root)
    if recorded:
        if mode == "manual":
            return True
        return hashlib.sha256(
            raw
        ).hexdigest() != recorded or _has_manual_markers(actual)
    if _is_legacy_v1_memory(root, actual):
        return False
    return actual != canonical_render or _has_manual_markers(actual)


def _is_legacy_v1_memory(root: Path, actual: str) -> bool:
    if _has_manual_markers(actual):
        return False
    return not _domains_nonempty(root) or "# Nika Memory Index" not in actual


def _backup_legacy_memory(root: Path, raw: bytes) -> None:
    bak = root / _LEGACY_L0_BACKUP
    if bak.exists() or bak.is_symlink():
        return
    try:
        atomic_write_bytes(bak, raw)
    except OSError as exc:
        logger.warning("Could not back up legacy MEMORY.md: %s", exc)


def _write_l0_preserving_manual(memory_dir: Path, rendered: str) -> None:
    root = Path(memory_dir)
    mem = root / "MEMORY.md"
    if mem.is_symlink():
        logger.warning("Skipping L0 write: MEMORY.md is a symlink")
        return
    try:
        exists = mem.exists()
        raw = mem.read_bytes() if exists else b""
        actual = raw.decode("utf-8") if exists else ""
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("Skipping L0 write: cannot decode MEMORY.md (%s)", exc)
        return
    mode, recorded = _read_sha_record(root)
    digest = hashlib.sha256(raw).hexdigest()
    if exists and actual.strip() and recorded:
        if (
            mode == "manual"
            or digest != recorded
            or _has_manual_markers(actual)
        ):
            logger.debug("Skipping L0 write: MEMORY.md has manual edits")
            return
    try:
        current = mem.read_bytes() if mem.exists() else b""
    except OSError as exc:
        logger.warning("Skipping L0 write: re-read failed (%s)", exc)
        return
    if current != raw:
        logger.warning("Skipping L0 write: MEMORY.md changed concurrently")
        return
    new_sha = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    if not exists or not actual.strip():
        atomic_write_text(mem, rendered)
        _write_sha_record(root, "clean", new_sha)
        return
    if recorded or _is_legacy_v1_memory(root, actual):
        if not recorded and actual.strip():
            _backup_legacy_memory(root, raw)
        atomic_write_text(mem, rendered)
        _write_sha_record(root, "clean", new_sha)
        return
    if actual == rendered and not _has_manual_markers(actual):
        _write_sha_record(root, "clean", digest)
        return
    _backup_legacy_memory(root, raw)
    _write_sha_record(root, "manual", digest)
    logger.debug(
        "Preserved hand-maintained MEMORY.md (backed up to .pre-l0.bak)"
    )


def _l0_atom_visible(atom: Atom, role: str) -> bool:
    if atom.status != "active":
        return False
    if role == "main" and atom.kind == "preference":
        return True
    return atom.scope in ("global", role)


def render_l0(
    memory_dir: Path,
    *,
    specialist: str | None = None,
    max_bytes: int = L0_MAX_BYTES,
    max_lines: int = L0_MAX_LINES,
    write: bool = True,
) -> str:
    """Render tiered L0 index; protect top redlines and domain directory."""
    docs = list_all_atoms(memory_dir)
    role = specialist or "main"
    order_map: dict[str, int] = {}
    seq = 0
    for key in sorted(docs):
        for atom in docs[key].atoms:
            order_map[atom.id] = seq
            seq += 1

    def sort_key(atom: Atom) -> tuple[int, int, int, int, int]:
        base = _l0_score(atom, specialist=role)
        return (*base[:4], order_map.get(atom.id, 0))

    prefs_all: list[Atom] = []
    lessons: list[Atom] = []
    facts: list[Atom] = []
    for key in sorted(docs):
        if key in L0_EXCLUDED_DOMAINS:
            continue
        for atom in docs[key].atoms:
            if not _l0_atom_visible(atom, role):
                continue
            if atom.kind == "preference":
                prefs_all.append(atom)
            elif atom.kind == "lesson":
                lessons.append(atom)
            elif atom.kind == "fact":
                facts.append(atom)

    prefs_all.sort(key=sort_key, reverse=True)
    lessons.sort(key=sort_key, reverse=True)
    facts.sort(key=sort_key, reverse=True)

    high_prefs: list[Atom] = []
    low_by_group: dict[tuple[str, str], int] = {}
    normal_prefs: list[Atom] = []
    for atom in prefs_all:
        if _pref_tier(atom.text) >= HIGH_PREF_TIER:
            high_prefs.append(atom)
            continue
        group = (atom.domain, atom.scope)
        used = low_by_group.get(group, 0)
        if used < MAX_PREFERENCES_PER_DOMAIN:
            low_by_group[group] = used + 1
            normal_prefs.append(atom)

    footer_lines: list[str] = []
    domain_keys = list(CANONICAL_DOMAINS) + [
        k for k in sorted(docs) if k not in CANONICAL_DOMAINS
    ]
    for key in domain_keys:
        doc = docs.get(key)
        if doc is None:
            continue
        count = sum(1 for a in doc.atoms if a.status == "active")
        if count:
            desc = (
                CANONICAL_DOMAINS.get(key, key)
                .split("（aliases:", 1)[0]
                .rstrip()
            )
            footer_lines.append(f"- `domains/{key}.md` ({count}条): {desc}")

    header = [
        "# Nika Memory Index",
        "",
        L0_HEADER_NOTE,
        "",
        "## 核心画像与全局铁律",
    ]
    footer = (
        ["", "## 领域记忆索引（按需 read）", *footer_lines]
        if footer_lines
        else []
    )
    while (
        footer
        and len(("\n".join(header + footer) + "\n").encode("utf-8")) > max_bytes
    ):
        footer.pop()
    fixed_lines = len(header) + len(footer)
    fixed_bytes = (
        len(("\n".join(header + footer) + "\n").encode())
        if header or footer
        else 0
    )
    core_line_budget = max(0, max_lines - fixed_lines)
    core_byte_budget = max(0, max_bytes - fixed_bytes)

    top_redlines = _top_security_redlines(
        [*high_prefs, *normal_prefs, *lessons, *facts]
    )
    redline_ids = {a.id for a in top_redlines}
    other_lessons = [a for a in lessons if a.id not in redline_ids]
    other_facts = [a for a in facts if a.id not in redline_ids]
    if prefs_all or other_lessons:
        lesson_quota = other_lessons[:L0_MAX_LESSONS]
        fact_quota = other_facts[:L0_MAX_FACTS]
    else:
        lesson_quota = other_lessons
        fact_quota = other_facts
    core_prefs = [
        a
        for a in high_prefs
        if _pref_tier(a.text) >= 60 and a.id not in redline_ids
    ][:20]
    remaining_prefs = [
        *(a for a in high_prefs if _pref_tier(a.text) < 60),
        *normal_prefs,
    ]
    remaining_prefs = [a for a in remaining_prefs if a.id not in redline_ids][
        :MAX_L0_PREFERENCES
    ]
    primary = [
        *top_redlines,
        *core_prefs,
        *remaining_prefs,
        *lesson_quota,
        *fact_quota,
    ]
    primary_ids = {a.id for a in primary}
    overflow = [
        *[a for a in other_lessons if a.id not in primary_ids],
        *[a for a in other_facts if a.id not in primary_ids],
    ]
    kept_core = _pack_l0_lines(
        [*primary, *overflow],
        primary_count=len(primary),
        protected_ids={a.id for a in (*top_redlines, *core_prefs)},
        byte_budget=core_byte_budget,
        line_budget=core_line_budget,
    )
    rendered = "\n".join(header + kept_core + footer).rstrip() + "\n"
    if write:
        disk_rendered = (
            rendered
            if role == "main"
            else render_l0(
                memory_dir,
                specialist="main",
                max_bytes=max_bytes,
                max_lines=max_lines,
                write=False,
            )
        )
        _write_l0_preserving_manual(Path(memory_dir), disk_rendered)
    return rendered


def _pack_l0_lines(
    ordered: Sequence[Atom],
    *,
    primary_count: int,
    protected_ids: set[str],
    byte_budget: int,
    line_budget: int,
) -> list[str]:
    """Pack whole lines in priority order, evicting from the tail only."""
    kept: list[str] = []
    used_bytes = 0
    seen_exact: set[str] = set()
    seen_grams: list[set[str]] = []
    for idx, atom in enumerate(ordered):
        norm = normalize_atom_text(atom.text).lower()
        if not norm or norm in seen_exact:
            continue
        grams = _trigrams(norm)
        if atom.id not in protected_ids and any(
            len(grams & prev) / max(1, len(grams | prev)) >= 0.55
            for prev in seen_grams
        ):
            continue
        cleaned = sanitize_l0_text(atom.text)
        tag = f" <!-- scope:{atom.scope} -->" if atom.scope != "global" else ""
        line = f"- {cleaned}{tag}"
        cost = len(line.encode("utf-8")) + 1
        if len(kept) >= line_budget or used_bytes + cost > byte_budget:
            if idx < primary_count:
                continue
            break
        seen_exact.add(norm)
        seen_grams.append(grams)
        kept.append(line)
        used_bytes += cost
    return kept


def route_domain_for_text(text: str) -> str:
    """Deterministically route legacy free-text facts into canonical domains."""
    rules: tuple[tuple[str, str], ...] = (
        (
            r"/opt/nika|红线|只读|脱敏|注入|安全|密钥|daemon",
            "security_redlines",
        ),
        (r"/wish|验真|假绿|饱和深挖", "wish_mode"),
        (
            r"压缩|compaction|max_tokens|KV\s*缓存|上下文窗口",
            "compaction_context",
        ),
        (r"fork|nextloop|SQLite|FTS|event_id", "session_fork_kernel"),
        (r"前端|Studio|Chromium|CDP|DOM|拖拽", "frontend_studio"),
        (r"盲评|评测|bench|elo|token\s*效率", "eval_benchmarks"),
        (
            r"换卡|schedule|cron|PR|Draft|Closes|分身|审查|合入|授权",
            "collab_workflow",
        ),
        (
            r"venv|PYTHONPATH|gh\b|chromium|推送|镜像|环境|node",
            "dev_env_toolchain",
        ),
        (r"牢大|林昊|汇报|偏好|极简|沟通", "user_profile"),
        (r"HBase|KMS|warden|外部项目", "other_projects"),
    )
    for pattern, domain in rules:
        if re.search(pattern, text, re.IGNORECASE):
            return domain
    return "user_profile"
