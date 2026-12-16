"""Deterministic workspace/scene Skill routing with zero-LLM local retrieval.

Pure-function contract (no I/O, no model calls):
- ``parse_skill_metadata``: parse SKILL.md frontmatter (optional ``triggers``,
  ``when_not``, ``overrides``, ``aliases``, ``workspaces``, ``scenes``, ``core``),
  falling back to ``description`` when metadata is absent.
- ``route_scene_skills``: split role-enabled skills into a small deterministic
  stable prefix bucket (core + workspace/scene-bound, <= ``max_stable``) and a
  per-turn Top-K dynamic recommendation list with human-readable reasons, while
  enforcing role permissions and scoped ``overrides``.
- ``select_dispatch_skills``: project a parent's scene plan onto a child
  specialist's allowed skills so dispatch inherits scene context without
  widening tool/skill permissions.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_+#.-]{1,}", re.IGNORECASE)
_CJK_RUN_RE = re.compile(r"[一-鿿]+")

_SCENE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "course",
        (
            "复习",
            "讲义",
            "课程",
            "期末",
            "期中",
            "考点",
            "公式",
            "考纲",
            "slides",
            "lecture",
            "exam",
            "cheatsheet",
            "midterm",
            "final",
        ),
    ),
    (
        "coding",
        (
            "修复",
            "重构",
            "代码",
            "报错",
            "bug",
            "pytest",
            "pr ",
            "commit",
            "diff",
            "worktree",
            "函数",
            "单测",
        ),
    ),
    (
        "wiki",
        ("wiki", "飞书文档", "知识库", "文档", "doc_lint"),
    ),
    (
        "eval",
        ("评测", "盲审", "bench", "回归集", "对抗探针"),
    ),
)

_META_LIST_FIELDS = (
    "triggers",
    "when_not",
    "overrides",
    "aliases",
    "workspaces",
    "scenes",
)


@dataclass(frozen=True)
class SkillDoc:
    """Role-scoped skill metadata used by the router."""

    name: str
    description: str = ""
    triggers: tuple[str, ...] = ()
    when_not: tuple[str, ...] = ()
    overrides: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    workspaces: tuple[str, ...] = ()
    scenes: tuple[str, ...] = ()
    core: bool = False
    roles: tuple[str, ...] = ()
    origin: str = "user"


@dataclass(frozen=True)
class SceneRequest:
    """Pure input for routing one turn or one child dispatch."""

    role: str
    prompt: str = ""
    workspace: str = ""
    scene: str = ""
    thread_title: str = ""
    explicit_skills: tuple[str, ...] = ()
    inherited_skills: tuple[str, ...] = ()
    max_stable: int = 10
    max_recommendations: int = 3


@dataclass(frozen=True)
class SkillRecommendation:
    """One dynamically retrieved skill candidate with its trigger reason."""

    name: str
    description: str
    score: float
    reason: str
    overrides: tuple[str, ...] = ()


@dataclass(frozen=True)
class SceneSkillPlan:
    """Deterministic routing output for a single turn."""

    scene: str
    stable_skills: tuple[SkillDoc, ...]
    recommended_skills: tuple[SkillRecommendation, ...]
    allowed_skills: tuple[str, ...]
    overrides: tuple[tuple[str, str], ...] = ()
    dropped_stable_count: int = 0
    stats: Mapping[str, int] = field(default_factory=dict)


def tokenize(text: str) -> list[str]:
    """Mixed ASCII word + CJK unigram/bigram tokenizer (zero dependencies)."""
    tokens = [m.group(0).lower() for m in _ASCII_TOKEN_RE.finditer(text)]
    for match in _CJK_RUN_RE.finditer(text):
        run = match.group(0)
        tokens.extend(run)
        tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


def _clean_scalar(raw: str) -> str:
    return raw.strip().strip("'").strip('"').strip()


def _split_inline_list(raw: str) -> list[str]:
    body = raw.strip()
    if body.startswith("[") and body.endswith("]"):
        body = body[1:-1]
    return [_clean_scalar(x) for x in body.split(",") if _clean_scalar(x)]


def _parse_meta_entry(stripped: str, meta: dict[str, Any]) -> str:
    key, _, raw_val = stripped.partition(":")
    key = key.strip()
    val = raw_val.strip()
    if not val and key in _META_LIST_FIELDS:
        meta[key] = []
        return key
    if key in _META_LIST_FIELDS:
        meta[key] = _split_inline_list(val)
    elif key == "core":
        meta[key] = val.lower() in ("true", "yes", "1")
    else:
        meta[key] = _clean_scalar(val)
    return ""


def parse_frontmatter(markdown_text: str) -> dict[str, Any]:
    """Minimal YAML-frontmatter reader supporting scalars and string lists."""
    lines = markdown_text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    meta: dict[str, Any] = {}
    current_list_key = ""
    for line in lines[1:101]:
        stripped = line.strip()
        if stripped == "---":
            break
        if stripped.startswith("- ") and current_list_key:
            meta[current_list_key].append(_clean_scalar(stripped[2:]))
        elif ":" in stripped:
            current_list_key = _parse_meta_entry(stripped, meta)
    return meta


def parse_skill_metadata(
    markdown_text: str,
    *,
    fallback_name: str = "",
    origin: str = "user",
    roles: Sequence[str] = (),
    core: bool = False,
) -> SkillDoc:
    """Parse SKILL.md into a ``SkillDoc``; optional fields default to empty."""
    meta = parse_frontmatter(markdown_text)
    return SkillDoc(
        name=str(meta.get("name") or fallback_name),
        description=str(meta.get("description") or ""),
        triggers=tuple(meta.get("triggers") or ()),
        when_not=tuple(meta.get("when_not") or ()),
        overrides=tuple(meta.get("overrides") or ()),
        aliases=tuple(meta.get("aliases") or ()),
        workspaces=tuple(meta.get("workspaces") or ()),
        scenes=tuple(str(s).lower() for s in (meta.get("scenes") or ())),
        core=bool(meta.get("core", core)),
        roles=tuple(roles),
        origin=origin,
    )


def infer_scene(
    prompt: str,
    *,
    workspace: str = "",
    thread_title: str = "",
    explicit_scene: str = "",
) -> str:
    """Classify the turn into a coarse scene tag using local keywords."""
    if explicit_scene.strip():
        return explicit_scene.strip().lower()
    haystack = f"{prompt} {thread_title} {workspace}".lower()
    best_scene = "general"
    best_score = 0
    for scene, keywords in _SCENE_KEYWORDS:
        hits = sum(1 for kw in keywords if kw in haystack)
        if hits > best_score:
            best_scene = scene
            best_score = hits
    return best_scene


def extract_explicit_skills(prompt: str) -> tuple[str, ...]:
    """Extract explicit ``/<skill>`` invocations from the start of a prompt."""
    match = re.match(r"^\s*/([a-z0-9][a-z0-9_-]{0,62})(?:\s|$)", prompt)
    return (match.group(1),) if match else ()


def _workspace_match(doc: SkillDoc, workspace: str) -> bool:
    if not doc.workspaces or not workspace.strip():
        return False
    ws = workspace.strip().rstrip("/").lower()
    ws_base = ws.rsplit("/", 1)[-1]
    return any(
        w.strip().lower().rstrip("/") in (ws, ws_base)
        or (w.strip() and w.strip().lower() in ws)
        for w in doc.workspaces
    )


def _stable_tier(
    doc: SkillDoc,
    *,
    workspace: str,
    scene: str,
    inherited: frozenset[str],
    explicit: frozenset[str],
) -> int | None:
    if doc.name in explicit or doc.core:
        return 0
    if _workspace_match(doc, workspace):
        return 1
    if scene != "general" and scene in doc.scenes:
        return 2
    if doc.name in inherited:
        return 3
    return None


def _idf_map(docs: Sequence[SkillDoc]) -> dict[str, float]:
    n = max(1, len(docs))
    df: Counter[str] = Counter()
    for d in docs:
        text = f"{d.name} {' '.join(d.aliases)} {' '.join(d.triggers)} {d.description}"
        df.update(set(tokenize(text)))
    return {
        tok: math.log(1.0 + (n - freq + 0.5) / (freq + 0.5))
        for tok, freq in df.items()
    }


def _phrase_hits(doc: SkillDoc, q_low: str) -> tuple[float, list[str]]:
    score = 0.0
    reasons: list[str] = []
    for phrase in (*doc.triggers, *doc.aliases):
        cleaned = phrase.strip()
        if len(cleaned) >= 2 and cleaned.lower() in q_low:
            score += 8.0
            reasons.append(f"命中「{cleaned}」")
    if doc.name.lower() in q_low:
        score += 6.0
        reasons.append(f"点名技能 {doc.name}")
    return score, reasons


def _bm25_hits(
    doc: SkillDoc, query: str, idf: Mapping[str, float]
) -> tuple[float, list[str]]:
    q_tokens = Counter(tokenize(query))
    d_text = (
        f"{doc.name} {' '.join(doc.aliases)} "
        f"{' '.join(doc.triggers)} {doc.description}"
    )
    d_counts = Counter(tokenize(d_text.lower()))
    score = 0.0
    kw_hits: list[str] = []
    for tok, qf in q_tokens.items():
        tf = d_counts.get(tok, 0)
        if tf <= 0:
            continue
        weight = idf.get(tok, 1.0)
        score += min(qf, 2) * weight * (tf / (tf + 1.2))
        if len(tok) >= 2 and weight > 1.5 and len(kw_hits) < 3:
            kw_hits.append(tok)
    return score, kw_hits


def _affinity_bonus(
    doc: SkillDoc, *, scene: str, workspace: str
) -> tuple[float, list[str]]:
    reasons: list[str] = []
    score = 0.0
    if scene != "general" and scene in doc.scenes:
        score += 2.5
        reasons.append(f"场景 {scene}")
    if _workspace_match(doc, workspace):
        score += 3.0
        reasons.append("工作区绑定")
    return score, reasons


def _score_candidate(
    doc: SkillDoc,
    query: str,
    idf: Mapping[str, float],
    *,
    scene: str,
    workspace: str,
) -> tuple[float, list[str]]:
    q_low = query.lower()
    if any(p.strip() and p.lower() in q_low for p in doc.when_not):
        return -10.0, []
    p_score, reasons = _phrase_hits(doc, q_low)
    b_score, kw_hits = _bm25_hits(doc, query, idf)
    a_score, aff_reasons = _affinity_bonus(
        doc, scene=scene, workspace=workspace
    )
    if kw_hits:
        reasons.append("相关词: " + ", ".join(kw_hits))
    reasons.extend(aff_reasons)
    return p_score + b_score + a_score, reasons


def _override_pair(
    doc: SkillDoc, raw: str, active_names: set[str]
) -> tuple[str, str] | None:
    target, sep, note = raw.partition(":")
    target = target.strip()
    if target not in active_names:
        return None
    detail = note.strip() if sep else f"{doc.name} 在本场景优先"
    return (target, detail)


def _resolve_overrides(
    active: Sequence[SkillDoc],
) -> tuple[tuple[str, str], ...]:
    active_names = {d.name for d in active}
    pairs = (
        _override_pair(doc, raw, active_names)
        for doc in active
        for raw in doc.overrides
    )
    return tuple(dict.fromkeys(p for p in pairs if p is not None))


def _select_stable(
    visible: Sequence[SkillDoc],
    request: SceneRequest,
    *,
    scene: str,
    explicit: frozenset[str],
    inherited: frozenset[str],
) -> tuple[tuple[SkillDoc, ...], int]:
    budget = max(1, int(request.max_stable))
    ranked: list[tuple[int, str, SkillDoc]] = []
    for doc in visible:
        tier = _stable_tier(
            doc,
            workspace=request.workspace,
            scene=scene,
            inherited=inherited,
            explicit=explicit,
        )
        if tier is not None:
            ranked.append((tier, doc.name, doc))
    ranked.sort(key=lambda x: (x[0], x[1]))
    return tuple(x[2] for x in ranked[:budget]), max(0, len(ranked) - budget)


def _recommend_skills(
    visible: Sequence[SkillDoc],
    request: SceneRequest,
    *,
    scene: str,
    exclude: frozenset[str],
) -> tuple[SkillRecommendation, ...]:
    query = f"{request.prompt}\n{request.thread_title}".strip()
    if not query or request.max_recommendations <= 0:
        return ()
    idf = _idf_map(visible)
    scored: list[tuple[float, str, SkillRecommendation]] = []
    for doc in visible:
        if doc.name in exclude:
            continue
        score, reasons = _score_candidate(
            doc, query, idf, scene=scene, workspace=request.workspace
        )
        if score <= 0.5:
            continue
        rec = SkillRecommendation(
            name=doc.name,
            description=doc.description,
            score=round(score, 2),
            reason="；".join(dict.fromkeys(reasons)) or "描述语义相关",
            overrides=doc.overrides,
        )
        scored.append((-score, doc.name, rec))
    scored.sort(key=lambda x: (x[0], x[1]))
    return tuple(x[2] for x in scored[: int(request.max_recommendations)])


def route_scene_skills(
    skills: Sequence[SkillDoc], request: SceneRequest
) -> SceneSkillPlan:
    """Route enabled skills into stable prefix + dynamic Top-K recommendations."""
    visible = sorted(
        (s for s in skills if not s.roles or request.role in s.roles),
        key=lambda s: s.name,
    )
    names = {s.name for s in visible}
    by_name = {s.name: s for s in visible}
    scene = infer_scene(
        request.prompt,
        workspace=request.workspace,
        thread_title=request.thread_title,
        explicit_scene=request.scene,
    )
    explicit = (
        frozenset(
            (*request.explicit_skills, *extract_explicit_skills(request.prompt))
        )
        & names
    )
    inherited = frozenset(request.inherited_skills) & names
    stable, dropped = _select_stable(
        visible, request, scene=scene, explicit=explicit, inherited=inherited
    )
    stable_names = frozenset(s.name for s in stable)
    recs = _recommend_skills(
        visible, request, scene=scene, exclude=stable_names
    )
    extra = (
        explicit | inherited | frozenset(r.name for r in recs)
    ) - stable_names
    active_docs = [*stable, *(by_name[n] for n in sorted(extra))]
    stable_bytes = sum(
        len(f"- {s.name}: {s.description}\n".encode()) for s in stable
    )
    all_bytes = sum(
        len(f"- {s.name}: {s.description}\n".encode()) for s in visible
    )
    return SceneSkillPlan(
        scene=scene,
        stable_skills=stable,
        recommended_skills=recs,
        allowed_skills=tuple(sorted(stable_names | extra)),
        overrides=_resolve_overrides(active_docs),
        dropped_stable_count=dropped,
        stats={
            "visible_skills": len(visible),
            "stable_skills": len(stable),
            "recommended_skills": len(recs),
            "all_catalog_bytes": all_bytes,
            "stable_catalog_bytes": stable_bytes,
        },
    )


def format_stable_skills_block(plan: SceneSkillPlan) -> str:
    """Render the deterministic per-scene Available Skills catalog."""
    if not plan.stable_skills:
        return ""
    meta = "\n".join(f"- {s.name}: {s.description}" for s in plan.stable_skills)
    return f"Available Skills:\n{meta}\n\n"


def format_dynamic_skills_block(plan: SceneSkillPlan) -> str:
    """Render per-turn dynamic recommendations and scoped skill overrides."""
    parts: list[str] = []
    if plan.recommended_skills:
        lines = [
            f"- {r.name}: {r.description}（{r.reason}）"
            for r in plan.recommended_skills
        ]
        parts.append(
            "[Scene Skill Recommendations: 可按需用 skill_view(name=...) 加载]\n"
            + "\n".join(lines)
        )
    if plan.overrides:
        ov = [
            f"- 本场景优先于 `{target}` 的冲突规则：{note}"
            for target, note in plan.overrides
        ]
        parts.append("[Skill Overrides]\n" + "\n".join(ov))
    if not parts:
        return ""
    return "\n\n".join(parts) + "\n\n"


def select_dispatch_skills(
    plan: SceneSkillPlan,
    *,
    target_role: str,
    all_skills: Sequence[SkillDoc],
    limit: int = 6,
) -> tuple[str, ...]:
    """Filter scene-matched skills to those enabled and allowed for the child."""
    child_allowed = {
        s.name for s in all_skills if not s.roles or target_role in s.roles
    }
    candidates = [
        *(s.name for s in plan.stable_skills),
        *(r.name for r in plan.recommended_skills),
    ]
    out: list[str] = []
    for name in candidates:
        if name in child_allowed and name not in out:
            out.append(name)
        if len(out) >= max(0, limit):
            break
    return tuple(out)
