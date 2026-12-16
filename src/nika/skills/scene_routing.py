"""Deterministic workspace/scene Skill routing with zero-LLM local retrieval.

v2 changes over v1:
- Length-normalized BM25 (k1=1.2, b=0.75) with IDF, CJK/English stopword and
  boilerplate filtering, down-weighted CJK unigrams, and a minimum relevance
  floor so off-domain negative controls can yield zero recommendations.
- Read-only workflow inheritance on dispatch: ``skill_view`` loads Markdown
  instructions without granting new tools, so parent-matched enabled workflow
  skills can be inherited by child specialists unless marked ``visibility:
  private`` / ``admin``. Child tool allowlists remain unchanged.
- Workspace path/name scene priors plus automatic scene-prior extraction from
  existing skill descriptions that lack ``scenes:`` metadata.
- ``enrich_skill_draft_metadata``: fills ``triggers`` / ``when_not`` /
  ``scenes`` / ``overrides`` into newly generated Skill drafts.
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

_EN_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "how",
        "use",
        "using",
        "used",
        "this",
        "that",
        "from",
        "into",
        "your",
        "you",
        "are",
        "can",
        "all",
        "file",
        "files",
        "tool",
        "tools",
        "skill",
        "skills",
        "workflow",
        "workflows",
        "support",
        "supports",
        "when",
        "user",
        "users",
    }
)
_ZH_STOPWORDS = frozenset(
    {
        "的",
        "了",
        "是",
        "在",
        "和",
        "与",
        "或",
        "及",
        "并",
        "把",
        "被",
        "让",
        "对",
        "从",
        "到",
        "为",
        "给",
        "按",
        "时",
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
        "不要",
        "没有",
        "如果",
        "以及",
        "根据",
        "通过",
        "用于",
        "用来",
        "支持",
        "使用",
        "提供",
        "包括",
        "包含",
        "生成",
        "创建",
        "处理",
        "管理",
        "执行",
        "操作",
        "文件",
        "内容",
        "数据",
        "工作",
        "任务",
        "批量",
        "给出",
        "自动",
        "帮助",
        "用户",
        "返回",
        "结果",
        "信息",
        "查看",
        "检查",
        "获取",
        "设置",
        "方式",
        "流程",
        "步骤",
        "说明",
        "实现",
        "完成",
    }
)

_COURSE_TERMS = (
    "复习",
    "讲义",
    "课程",
    "期末",
    "期中",
    "考点",
    "考纲",
    "备考",
    "例题",
    "教学",
    "课件",
    "slides",
    "lecture",
    "exam",
    "cheatsheet",
    "midterm",
    "final",
    "study",
)
_SCENE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("course", (*_COURSE_TERMS, "公式拆解", "手算")),
    (
        "coding",
        (
            "修复",
            "重构",
            "代码",
            "报错",
            "bug",
            "pytest",
            "commit",
            "diff",
            "worktree",
            "函数",
            "单测",
            "仓库",
            "分支",
        ),
    ),
    (
        "frontend",
        (
            "前端",
            "界面",
            "页面",
            "看板",
            "排版",
            "视觉",
            "交互",
            "网页",
            "css",
            "ui",
            "ux",
            "dashboard",
            "组件",
            "frontend",
        ),
    ),
    (
        "ci",
        (
            "流水线",
            "部署",
            "发布",
            "构建",
            "gitlab",
            "pipeline",
            "ci/cd",
            "ci",
            "jenkins",
            "持续集成",
            "合并请求",
        ),
    ),
    ("wiki", ("wiki", "知识库", "doc_lint", "百科")),
    (
        "feishu",
        (
            "飞书",
            "云文档",
            "多维表格",
            "在线表格",
            "电子表格",
            "在线文档",
            "lark",
        ),
    ),
    ("media", ("动图", "gif", "表情包", "动画", "录屏", "视频剪辑")),
    ("eval", ("评测", "盲审", "bench", "回归集", "对抗验证")),
)
_WORKSPACE_SCENE_CUES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "course",
        (
            "school",
            "course",
            "study",
            "learn",
            "exam",
            "lecture",
            "课程",
            "学习",
            "复习",
        ),
    ),
    ("frontend", ("frontend", "studio", "web-ui", "design")),
    ("feishu", ("feishu", "lark")),
    ("wiki", ("wiki", "docs")),
    (
        "coding",
        ("src", "service", "server", "engine", "cli", "agent", "bot", "api"),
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
_BM25_K1 = 1.2
_BM25_B = 0.75
MIN_RECOMMENDATION_SCORE = 4.5


@dataclass(frozen=True)
class SkillDoc:
    """Role-scoped skill metadata used by the router.

    ``roles`` lists roles where the skill is enabled and active; an empty
    tuple means the skill is not enabled for any role (deny by default).
    """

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
    visibility: str = "shareable"
    disabled_roles: tuple[str, ...] = ()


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


def _is_stop(token: str) -> bool:
    if re.fullmatch(r"[a-z0-9_+#.-]+", token):
        return token in _EN_STOPWORDS
    return token in _ZH_STOPWORDS or token in (
        "的",
        "了",
        "是",
        "在",
        "和",
        "与",
    )


def _token_weight(token: str) -> float:
    if len(token) == 1 and "一" <= token <= "鿿":
        return 0.15
    if len(token) >= 3 and all("一" <= c <= "鿿" for c in token):
        return 1.25
    return 1.0


def content_tokens(text: str) -> list[str]:
    """Stopword-filtered ASCII + CJK unigram/bigram/trigram tokens for BM25."""
    out = [
        m.group(0).lower()
        for m in _ASCII_TOKEN_RE.finditer(text)
        if not _is_stop(m.group(0).lower())
    ]
    for match in _CJK_RUN_RE.finditer(text):
        run = match.group(0)
        for n in (1, 2, 3):
            out.extend(
                run[i : i + n]
                for i in range(len(run) - n + 1)
                if not _is_stop(run[i : i + n])
            )
    return out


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
    elif key in ("core", "private"):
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


def _extract_visibility(meta: Mapping[str, Any]) -> str:
    if meta.get("private"):
        return "private"
    return str(meta.get("visibility") or "shareable").lower()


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
    vis = _extract_visibility(meta)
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
        visibility=vis,
    )


def infer_workspace_scene(workspace: str) -> str:
    """Infer a coarse scene prior from workspace path segments."""
    ws = workspace.strip().lower()
    if not ws:
        return ""
    for scene, cues in _WORKSPACE_SCENE_CUES:
        if any(cue in ws for cue in cues):
            return scene
    return ""


def _keyword_in(kw: str, text: str) -> bool:
    if kw.isascii():
        return (
            re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", text)
            is not None
        )
    return kw in text


def infer_scene(
    prompt: str,
    *,
    workspace: str = "",
    thread_title: str = "",
    explicit_scene: str = "",
) -> str:
    """Classify the turn into a coarse scene tag using prompt + workspace cues."""
    if explicit_scene.strip():
        return explicit_scene.strip().lower()
    text = f"{prompt} {thread_title}".lower()
    best_scene = ""
    best_score = 0
    for scene, keywords in _SCENE_KEYWORDS:
        hits = sum(1 for kw in keywords if _keyword_in(kw, text))
        if hits > best_score:
            best_scene = scene
            best_score = hits
    if best_scene:
        return best_scene
    return infer_workspace_scene(workspace) or "general"


def extract_explicit_skills(prompt: str) -> tuple[str, ...]:
    """Extract explicit ``/<skill>`` invocations from the start of a prompt."""
    match = re.match(r"^\s*/([a-z0-9][a-z0-9_-]{0,62})(?:\s|$)", prompt)
    return (match.group(1),) if match else ()


_NEGATION_RE = re.compile(
    r"do\s+not\s+use|don't\s+use|do\s+not|don't|not\s+for\b|"
    r"not\s+intended|not\s+suitable|avoid\s+using|never\s+use|"
    r"不用于|不要用于|不适用于|不适用|不适合|避免用于|切勿|非用于",
    re.IGNORECASE,
)


def strip_negation_clauses(text: str) -> str:
    """Drop exclusion clauses ('do NOT use for ...', '不用于...') per sentence."""
    kept: list[str] = []
    for sentence in re.split(r"[.!?;。！？；\n]+", text):
        m = _NEGATION_RE.search(sentence)
        kept.append(sentence[: m.start()] if m else sentence)
    return " ".join(kept)


def _scene_evidence(scene: str, keywords: Sequence[str], text: str) -> int:
    terms = _COURSE_TERMS + ("公式拆解",) if scene == "course" else keywords
    return sum(1 for kw in terms if _keyword_in(kw, text))


def _top_inferred_scenes(
    primary_text: str, secondary_text: str
) -> tuple[str, ...]:
    scored: list[tuple[float, str]] = []
    for scene, keywords in _SCENE_KEYWORDS:
        hits = 3 * _scene_evidence(scene, keywords, primary_text)
        hits += _scene_evidence(scene, keywords, secondary_text)
        if hits > 0:
            scored.append((-float(hits), scene))
    scored.sort()
    if not scored:
        return ()
    best = -scored[0][0]
    top = [s for neg, s in scored[:2] if -neg >= best * 0.5]
    return tuple(top)


def infer_skill_scenes(doc: SkillDoc) -> tuple[str, ...]:
    """Extract <=2 high-confidence scene priors, ignoring negated clauses."""
    if doc.scenes:
        return tuple(s.lower() for s in doc.scenes)
    primary = strip_negation_clauses(
        f"{doc.name.replace('-', ' ')} {' '.join(doc.triggers)}"
    ).lower()
    secondary = strip_negation_clauses(doc.description).lower()
    return _top_inferred_scenes(primary, secondary)


def _workspace_match(doc: SkillDoc, workspace: str) -> bool:
    if not workspace.strip():
        return False
    ws = workspace.strip().rstrip("/").lower()
    ws_base = ws.rsplit("/", 1)[-1]
    if any(
        w.strip() and w.strip().lower().rstrip("/") in (ws, ws_base)
        for w in doc.workspaces
    ):
        return True
    ws_scene = infer_workspace_scene(workspace)
    return bool(ws_scene and ws_scene in infer_skill_scenes(doc))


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
    if scene != "general" and scene in infer_skill_scenes(doc):
        return 2
    if doc.name in inherited:
        return 3
    return None


def _doc_search_text(doc: SkillDoc) -> str:
    return (
        f"{doc.name} {' '.join(doc.aliases)} "
        f"{' '.join(doc.triggers)} {doc.description}"
    )


def _corpus_stats(
    docs: Sequence[SkillDoc],
) -> tuple[dict[str, float], dict[str, Counter[str]], float]:
    n = max(1, len(docs))
    df: Counter[str] = Counter()
    counts: dict[str, Counter[str]] = {}
    lengths: list[int] = []
    for d in docs:
        c = Counter(content_tokens(_doc_search_text(d)))
        counts[d.name] = c
        lengths.append(max(1, sum(c.values())))
        df.update(c.keys())
    idf = {
        tok: math.log(1.0 + (n - freq + 0.5) / (freq + 0.5))
        for tok, freq in df.items()
    }
    avgdl = sum(lengths) / max(1, len(lengths))
    return idf, counts, avgdl


def _phrase_hits(doc: SkillDoc, q_low: str) -> tuple[float, list[str]]:
    score = 0.0
    reasons: list[str] = []
    for phrase in (*doc.triggers, *doc.aliases):
        cleaned = phrase.strip()
        if (
            len(cleaned) >= 2
            and cleaned.lower() in q_low
            and not _is_stop(cleaned)
        ):
            score += 8.0
            reasons.append(f"命中「{cleaned}」")
    if len(doc.name) >= 3 and doc.name.lower() in q_low:
        score += 6.0
        reasons.append(f"点名技能 {doc.name}")
    return score, reasons


def _bm25_hits(
    doc: SkillDoc,
    query: str,
    idf: Mapping[str, float],
    doc_counts: Counter[str],
    avgdl: float,
) -> tuple[float, list[str]]:
    q_tokens = Counter(content_tokens(query))
    dl = max(1, sum(doc_counts.values()))
    norm = _BM25_K1 * (1.0 - _BM25_B + _BM25_B * dl / max(1.0, avgdl))
    score = 0.0
    kw_hits: list[str] = []
    for tok, qf in q_tokens.items():
        tf = doc_counts.get(tok, 0)
        if tf <= 0:
            continue
        weight = idf.get(tok, 0.5) * _token_weight(tok)
        score += min(qf, 2) * weight * (tf * (_BM25_K1 + 1.0)) / (tf + norm)
        if len(tok) >= 2 and weight > 1.2 and len(kw_hits) < 3:
            kw_hits.append(tok)
    return score, kw_hits


@dataclass(frozen=True)
class _RoutingContext:
    scene: str
    workspace: str
    idf: Mapping[str, float]
    counts: Mapping[str, Counter[str]]
    avgdl: float


def _affinity_bonus(
    doc: SkillDoc, ctx: _RoutingContext
) -> tuple[float, list[str]]:
    reasons: list[str] = []
    score = 0.0
    if ctx.scene != "general" and ctx.scene in infer_skill_scenes(doc):
        score += 2.0
        reasons.append(f"场景 {ctx.scene}")
    if _workspace_match(doc, ctx.workspace):
        score += 2.5
        reasons.append("工作区匹配")
    return score, reasons


def _score_candidate(
    doc: SkillDoc, query: str, ctx: _RoutingContext
) -> tuple[float, bool, list[str]]:
    q_low = query.lower()
    if any(p.strip() and p.lower() in q_low for p in doc.when_not):
        return -10.0, False, []
    p_score, reasons = _phrase_hits(doc, q_low)
    b_score, kw_hits = _bm25_hits(
        doc, query, ctx.idf, ctx.counts[doc.name], ctx.avgdl
    )
    a_score, aff_reasons = _affinity_bonus(doc, ctx)
    if kw_hits:
        reasons.append("相关词: " + ", ".join(kw_hits))
    reasons.extend(aff_reasons)
    has_lexical = bool(p_score > 0 or kw_hits)
    return p_score + b_score + a_score, has_lexical, reasons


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


@dataclass(frozen=True)
class _CandidateScore:
    score: float
    has_lexical: bool
    reasons: tuple[str, ...]


def _select_stable(
    visible: Sequence[SkillDoc],
    request: SceneRequest,
    *,
    scene: str,
    explicit: frozenset[str],
    inherited: frozenset[str],
    scores: Mapping[str, _CandidateScore],
) -> tuple[tuple[SkillDoc, ...], int]:
    budget = max(1, int(request.max_stable))
    ranked: list[tuple[int, float, str, SkillDoc]] = []
    for doc in visible:
        tier = _stable_tier(
            doc,
            workspace=request.workspace,
            scene=scene,
            inherited=inherited,
            explicit=explicit,
        )
        if tier is not None:
            rel = max(0.0, scores[doc.name].score)
            ranked.append((tier, -rel, doc.name, doc))
    ranked.sort(key=lambda x: (x[0], x[1], x[2]))
    return tuple(x[3] for x in ranked[:budget]), max(0, len(ranked) - budget)


def _recommend_skills(
    visible: Sequence[SkillDoc],
    scores: Mapping[str, _CandidateScore],
    *,
    max_recommendations: int,
    exclude: frozenset[str],
) -> tuple[SkillRecommendation, ...]:
    if max_recommendations <= 0:
        return ()
    scored: list[tuple[float, str, SkillRecommendation]] = []
    for doc in visible:
        if doc.name in exclude:
            continue
        cand = scores[doc.name]
        if cand.score < MIN_RECOMMENDATION_SCORE or not cand.has_lexical:
            continue
        rec = SkillRecommendation(
            name=doc.name,
            description=doc.description,
            score=round(cand.score, 2),
            reason="；".join(dict.fromkeys(cand.reasons)) or "描述语义相关",
            overrides=doc.overrides,
        )
        scored.append((-cand.score, doc.name, rec))
    scored.sort(key=lambda x: (x[0], x[1]))
    return tuple(x[2] for x in scored[: int(max_recommendations)])


def _score_visible(
    visible: Sequence[SkillDoc], request: SceneRequest, *, scene: str
) -> dict[str, _CandidateScore]:
    query = f"{request.prompt}\n{request.thread_title}".strip()
    if not query:
        return {d.name: _CandidateScore(0.0, False, ()) for d in visible}
    idf, counts, avgdl = _corpus_stats(visible)
    ctx = _RoutingContext(
        scene=scene,
        workspace=request.workspace,
        idf=idf,
        counts=counts,
        avgdl=avgdl,
    )
    out: dict[str, _CandidateScore] = {}
    for doc in visible:
        score, has_lexical, reasons = _score_candidate(doc, query, ctx)
        out[doc.name] = _CandidateScore(score, has_lexical, tuple(reasons))
    return out


def _role_visible(doc: SkillDoc, role: str) -> bool:
    return (
        bool(doc.roles) and role in doc.roles and role not in doc.disabled_roles
    )


def _can_inherit(doc: SkillDoc, role: str) -> bool:
    if doc.core or not doc.roles:
        return False
    return (
        doc.visibility not in ("private", "admin")
        and role not in doc.disabled_roles
    )


def route_scene_skills(
    skills: Sequence[SkillDoc], request: SceneRequest
) -> SceneSkillPlan:
    """Route enabled skills into stable prefix + dynamic Top-K recommendations."""
    inherited = frozenset(request.inherited_skills)
    visible = sorted(
        (
            s
            for s in skills
            if _role_visible(s, request.role)
            or (s.name in inherited and _can_inherit(s, request.role))
        ),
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
    inherited = inherited & names
    scores = _score_visible(visible, request, scene=scene)
    stable, dropped = _select_stable(
        visible,
        request,
        scene=scene,
        explicit=explicit,
        inherited=inherited,
        scores=scores,
    )
    stable_names = frozenset(s.name for s in stable)
    recs = _recommend_skills(
        visible,
        scores,
        max_recommendations=int(request.max_recommendations),
        exclude=stable_names,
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
    from .catalog import render_compact_skills_block

    return render_compact_skills_block(plan.stable_skills, budget_chars=0)


def format_dynamic_skills_block(plan: SceneSkillPlan) -> str:
    """Render per-turn dynamic recommendations and scoped skill overrides."""
    parts: list[str] = []
    if plan.recommended_skills:
        from .catalog import compact_skill_description

        lines = [
            f"- {r.name}: {compact_skill_description(r.description, 140)}"
            f"（{r.reason}）"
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
    """Inherit parent scene workflow skills read-only, excluding private ones.

    ``skill_view`` only loads Markdown instructions and grants no tools; the
    child specialist keeps its own tool allowlist unchanged.
    """
    by_name = {s.name: s for s in all_skills}
    candidates = [
        *(r.name for r in plan.recommended_skills),
        *(s.name for s in plan.stable_skills if not s.core),
    ]
    out: list[str] = []
    for name in candidates:
        doc = by_name.get(name)
        if (
            doc is not None
            and _can_inherit(doc, target_role)
            and name not in out
        ):
            out.append(name)
        if len(out) >= max(0, limit):
            break
    return tuple(out)


def _extract_trigger_phrases(text: str) -> tuple[str, ...]:
    phrases: list[str] = []
    for seg in re.split(r"[,，、;；/|。\n]+", text):
        cleaned = seg.strip()
        if 2 <= len(cleaned) <= 16 and cleaned not in _ZH_STOPWORDS:
            phrases.append(cleaned)
    for m in re.finditer(r"[一-鿿]{2,4}", text):
        w = m.group(0)
        if w not in _ZH_STOPWORDS and w not in phrases:
            phrases.append(w)
    return tuple(phrases[:6])


def _contrasting_when_not(scenes: Sequence[str]) -> tuple[str, ...]:
    if "course" in scenes:
        return ("工程文档", "后端接口设计")
    if "feishu" in scenes:
        return ("本地命令行", "离线脚本")
    return ()


def _yaml_list(values: Sequence[str]) -> str:
    return "[" + ", ".join(f"'{v}'" for v in values) + "]"


def _frontmatter_end(lines: Sequence[str]) -> int | None:
    if not lines or lines[0].strip() != "---":
        return None
    for i in range(1, min(len(lines), 100)):
        if lines[i].strip() == "---":
            return i
    return None


def _draft_routing_additions(
    meta: dict[str, Any],
    combined: str,
    *,
    trigger_title: str,
    existing_skills: Sequence[str],
) -> list[str]:
    additions: list[str] = []
    if not meta.get("triggers"):
        trig = _extract_trigger_phrases(trigger_title)
        if trig:
            additions.append(f"triggers: {_yaml_list(trig)}")
    scenes = meta.get("scenes")
    if not scenes:
        probe = SkillDoc(name=str(meta.get("name") or ""), description=combined)
        scenes = list(infer_skill_scenes(probe))
        meta["scenes"] = scenes
        if scenes:
            additions.append(f"scenes: {_yaml_list(scenes)}")
    if not meta.get("when_not"):
        neg = _contrasting_when_not(scenes or ())
        if neg:
            additions.append(f"when_not: {_yaml_list(neg)}")
    if _needs_doc_craft_override(meta, existing_skills):
        additions.append(
            "overrides: ['doc_craft: 课程讲义场景优先遵循本技能的术语与版式约定']"
        )
    return additions


def _needs_doc_craft_override(
    meta: Mapping[str, Any], existing_skills: Sequence[str]
) -> bool:
    if meta.get("overrides") or "course" not in (meta.get("scenes") or ()):
        return False
    return not existing_skills or "doc_craft" in existing_skills


def enrich_skill_draft_metadata(
    markdown_text: str,
    *,
    title: str = "",
    trigger: str = "",
    do_instead: str = "",
    existing_skills: Sequence[str] = (),
) -> str:
    """Fill missing routing frontmatter (triggers/scenes/when_not/overrides)."""
    lines = markdown_text.splitlines()
    end = _frontmatter_end(lines)
    if end is None:
        return markdown_text
    meta = parse_frontmatter(markdown_text)
    combined = f"{title} {trigger} {do_instead} {meta.get('description', '')}"
    additions = _draft_routing_additions(
        meta,
        combined,
        trigger_title=f"{trigger} {title}",
        existing_skills=existing_skills,
    )
    if not additions:
        return markdown_text
    trailing = "\n" if markdown_text.endswith("\n") else ""
    return "\n".join([*lines[:end], *additions, *lines[end:]]) + trailing
