"""Skill proposal board store, legacy skills.json compatibility, and gates.

Lifecycle:
    Dreaming / explicit user request -> pending (or suggestion for non-procedure)
    -> review / edit SKILL.md draft (invalidates prior eval match)
    -> isolated real RSI A/B (skill_rsi.run_proposal_rsi_ab)
    -> explicit per-item owner confirmation -> SkillAdmin install + enable
    -> revoke (restores prior skill state via SkillAdmin).

Non-procedure routes (preference / knowledge / harness) stay advisory only:
they never auto-write Memory, Wiki, or AGENTS.md.
"""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nika.memory.memory_store import atomic_write_text

from .skill_install import _scan_payload_scripts, _validate_skill_md

PROPOSAL_ROUTES = ("procedure", "preference", "knowledge", "harness")
VALID_STATUSES = ("pending", "suggestion", "rejected", "enabled", "revoked")
_TRANSIENT_FIELDS = frozenset(
    {
        "can_enable",
        "enable_block_reason",
        "evaluation_matches_draft",
        "evaluation_stale",
        "similar_skills",
        "route_label",
    }
)
_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_WORD_RE = re.compile(r"[A-Za-z0-9_]{2,}|[一-鿿]{2,}")


def route_label(route: str) -> str:
    if route == "preference":
        return "偏好建议"
    if route == "knowledge":
        return "知识建议"
    if route == "harness":
        return "运行框架建议"
    return "可复用步骤"


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def slugify_skill(text: str) -> str:
    ascii_slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if ascii_slug and _SKILL_NAME_RE.fullmatch(ascii_slug):
        return ascii_slug[:63]
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]
    return f"skill-{digest}"


def proposal_id_for(title: str, trigger: str, skill_name: str = "") -> str:
    raw = f"{title.strip()}\0{trigger.strip()}\0{skill_name.strip()}"
    return "sp_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def proposals_path(memory_dir: Path) -> Path:
    return Path(memory_dir) / "proposals" / "skills.json"


def _read_raw_items(memory_dir: Path) -> list[dict[str, Any]]:
    path = proposals_path(memory_dir)
    if path.is_symlink() or not path.is_file():
        return []
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(loaded, list):
        return []
    return [dict(x) for x in loaded if isinstance(x, dict)]


def _write_raw_items(
    memory_dir: Path, items: Sequence[Mapping[str, Any]]
) -> None:
    atomic_write_text(
        proposals_path(memory_dir),
        json.dumps(list(items), ensure_ascii=False, indent=2) + "\n",
    )


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _token_set(text: str) -> set[str]:
    return {m.group(0).lower() for m in _WORD_RE.finditer(text)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return round(len(a & b) / len(a | b), 3)


def _skill_dir_info(child: Path, origin: str) -> dict[str, str] | None:
    md = child / "SKILL.md"
    if child.name.startswith(".") or child.is_symlink() or not md.is_file():
        return None
    try:
        text = md.read_text(encoding="utf-8")
    except OSError:
        return None
    desc = next(
        (
            ln.split(":", 1)[1].strip()
            for ln in text.splitlines()[:20]
            if ln.startswith("description:")
        ),
        "",
    )
    return {
        "name": child.name,
        "origin": origin,
        "description": desc[:200],
        "sha256": sha256_text(text),
        "body": text[:4000],
    }


def scan_existing_skills(
    repo_root: Path | None = None, home_dir: Path | None = None
) -> dict[str, dict[str, str]]:
    """Read-only catalog of builtin and user skills for comparison."""
    roots: list[tuple[str, Path]] = []
    if repo_root is not None:
        roots.append(("builtin", Path(repo_root) / "skills"))
    if home_dir is not None:
        roots.append(("user", Path(home_dir) / "skills"))
    out: dict[str, dict[str, str]] = {}
    for origin, root in roots:
        if root.is_symlink() or not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            info = _skill_dir_info(child, origin)
            if info is not None:
                out[child.name] = info
    return out


def build_default_draft(
    *, skill_name: str, title: str, trigger: str, do_instead: str
) -> str:
    from .scene_routing import enrich_skill_draft_metadata

    steps = do_instead.strip() or title.strip()
    desc = (trigger.strip() or title.strip()).replace("\n", " ")[:160]
    raw = (
        "---\n"
        f"name: {skill_name}\n"
        f"description: {desc}\n"
        "requires_tools: [read]\n"
        "---\n\n"
        f"# {title.strip() or skill_name}\n\n"
        f"## 触发条件\n{trigger.strip() or desc}\n\n"
        f"## 执行步骤\n1. {steps}\n"
    )
    return enrich_skill_draft_metadata(
        raw, title=title, trigger=trigger, do_instead=do_instead
    )


def validate_draft_text(draft_skill_md: str) -> str:
    """Validate SKILL.md in an isolated temp dir; return canonical skill name."""
    with tempfile.TemporaryDirectory(prefix="skill-draft-check-") as td:
        payload = Path(td) / "candidate"
        payload.mkdir()
        (payload / "SKILL.md").write_text(draft_skill_md, encoding="utf-8")
        spec = _validate_skill_md(payload / "SKILL.md")
    return spec.name


def _normalize_route(item: Mapping[str, Any]) -> str:
    route = str(item.get("route") or "").strip()
    if route in PROPOSAL_ROUTES:
        return route
    return (
        "harness"
        if "AGENTS.md" in str(item.get("target") or "")
        else "procedure"
    )


def _normalize_draft(
    item: Mapping[str, Any],
    *,
    route: str,
    skill_name: str,
    title: str,
    trigger: str,
) -> str:
    draft = str(item.get("draft_skill_md") or "")
    if route != "procedure" or draft or not (title or trigger):
        return draft if route == "procedure" else ""
    return build_default_draft(
        skill_name=skill_name,
        title=title,
        trigger=trigger,
        do_instead=str(item.get("do_instead") or ""),
    )


def _normalize_sources(item: Mapping[str, Any]) -> list[str]:
    raw = item.get("sources")
    seq = raw if isinstance(raw, (list, tuple)) else []
    sources = [str(s) for s in seq if str(s).strip()]
    legacy = str(item.get("source") or "").strip()
    if legacy and legacy not in sources:
        sources.append(legacy)
    return sources[:12]


def _stored_record(rec: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in rec.items() if k not in _TRANSIENT_FIELDS}


def _text_field(item: Mapping[str, Any], key: str, default: str = "") -> str:
    value = item.get(key)
    return str(value).strip() if value else default


def _default_status(raw_status: str, route: str) -> str:
    if raw_status in VALID_STATUSES:
        return raw_status
    return "suggestion" if route != "procedure" else "pending"


def _eval_matches_draft(ev: Mapping[str, Any], draft_sha: str) -> bool:
    if not draft_sha or ev.get("status") != "completed":
        return False
    return ev.get("draft_sha256") == draft_sha


def normalize_record(
    raw: Mapping[str, Any], existing: Mapping[str, dict[str, str]] | None = None
) -> dict[str, Any]:
    """Normalize a stored or legacy proposal dict without mutating disk."""
    item = dict(raw)
    title = _text_field(item, "title")[:200]
    trigger = _text_field(item, "trigger")[:400]
    route = _normalize_route(item)
    fallback_slug = slugify_skill(title or trigger or "proposal")
    skill_name = _text_field(item, "skill_name") or fallback_slug
    id_key = skill_name if route == "procedure" else ""
    pid = _text_field(item, "id") or proposal_id_for(title, trigger, id_key)
    draft = _normalize_draft(
        item, route=route, skill_name=skill_name, title=title, trigger=trigger
    )
    status = _default_status(_text_field(item, "status"), route)
    draft_sha = sha256_text(draft) if draft else ""
    ev = _as_dict(item.get("evaluation"))
    ev_match = _eval_matches_draft(ev, draft_sha)
    normalized = {
        **item,
        "id": pid,
        "title": title,
        "trigger": trigger,
        "do_instead": _text_field(item, "do_instead"),
        "evidence": _text_field(item, "evidence"),
        "target": _text_field(item, "target") or route_label(route),
        "route": route,
        "route_label": route_label(route),
        "status": status,
        "skill_name": skill_name,
        "role": _text_field(item, "role", "main"),
        "proposal_action": _text_field(item, "proposal_action", "create"),
        "draft_skill_md": draft,
        "draft_sha256": draft_sha,
        "sources": _normalize_sources(item),
        "evaluation": ev,
        "evaluation_matches_draft": ev_match,
        "evaluation_stale": bool(ev and not ev_match),
    }
    can_enable, reason = evaluate_eligibility(normalized)
    normalized["can_enable"] = can_enable
    normalized["enable_block_reason"] = reason
    if existing:
        _attach_existing_comparison(normalized, existing)
    return normalized


def _attach_existing_comparison(
    item: dict[str, Any], existing: Mapping[str, dict[str, str]]
) -> None:
    if item["route"] != "procedure":
        return
    name = item["skill_name"]
    hit = existing.get(name)
    if "base_skill_sha256" not in item:
        item["base_skill_sha256"] = hit["sha256"] if hit is not None else ""
        item["base_skill_origin"] = hit["origin"] if hit is not None else ""
    if hit is not None:
        item["proposal_action"] = "improve"
        item["existing_skill"] = {k: v for k, v in hit.items() if k != "body"}
    draft_tokens = _token_set(
        f"{item['title']} {item['trigger']} {item['do_instead']} {item['draft_skill_md']}"
    )
    similar: list[dict[str, Any]] = [
        {"name": k, "overlap": _jaccard(draft_tokens, _token_set(v["body"]))}
        for k, v in existing.items()
        if k != name
    ]
    similar.sort(key=lambda x: float(x["overlap"]), reverse=True)
    item["similar_skills"] = [s for s in similar[:3] if float(s["overlap"]) > 0]


def evaluate_eligibility(item: Mapping[str, Any]) -> tuple[bool, str]:
    if item.get("route") != "procedure":
        return (
            False,
            "非步骤类分流仅作建议，不会写入 Memory/Wiki/AGENTS.md 或启用技能",
        )
    status = item.get("status")
    if status == "enabled":
        return False, "该技能已启用"
    if status == "rejected":
        return False, "该提案已拒绝"
    if not item.get("draft_skill_md"):
        return False, "缺少有效 SKILL.md 草稿"
    ev = item.get("evaluation")
    if not isinstance(ev, Mapping) or ev.get("status") != "completed":
        return False, "尚无有效 RSI A/B 评测结果"
    if ev.get("draft_sha256") != item.get("draft_sha256"):
        return False, "草稿已修改，旧评测结果已失效，请重新评测"
    if not ev.get("hard_gate_all"):
        return False, "RSI 候选组存在未通过确定性硬门禁的用例"
    if float(ev.get("delta", 0.0)) < 0:
        return False, "RSI 候选组总分低于基线（存在回退）"
    return True, ""


def list_proposals(
    memory_dir: Path,
    *,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> list[dict[str, Any]]:
    existing = scan_existing_skills(repo_root, home_dir)
    items = [normalize_record(x, existing) for x in _read_raw_items(memory_dir)]
    items.sort(key=lambda x: str(x.get("created_at") or x["id"]), reverse=True)
    return items[:100]


def get_proposal(
    memory_dir: Path,
    proposal_id: str,
    *,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    for item in list_proposals(
        memory_dir, repo_root=repo_root, home_dir=home_dir
    ):
        if item["id"] == proposal_id:
            return item
    raise KeyError(f"proposal not found: {proposal_id}")


def _mutate_raw(
    memory_dir: Path,
    proposal_id: str,
    existing: Mapping[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    items = _read_raw_items(memory_dir)
    for idx, raw in enumerate(items):
        norm = normalize_record(raw, existing)
        if norm["id"] == proposal_id:
            merged = {
                k: v
                for k, v in norm.items()
                if k
                not in (
                    "can_enable",
                    "enable_block_reason",
                    "evaluation_matches_draft",
                    "evaluation_stale",
                    "similar_skills",
                    "route_label",
                )
            }
            items[idx] = merged
            return items, idx
    raise KeyError(f"proposal not found: {proposal_id}")


def update_proposal_draft(
    memory_dir: Path, proposal_id: str, draft_skill_md: str
) -> dict[str, Any]:
    canonical_name = validate_draft_text(draft_skill_md)
    items, idx = _mutate_raw(memory_dir, proposal_id)
    rec = items[idx]
    if rec["route"] != "procedure":
        raise ValueError("仅可复用步骤类提案支持编辑 SKILL.md 草稿")
    rec["draft_skill_md"] = draft_skill_md
    rec["draft_sha256"] = sha256_text(draft_skill_md)
    rec["skill_name"] = canonical_name
    rec["updated_at"] = utc_now_iso()
    _write_raw_items(memory_dir, items)
    return normalize_record(rec)


def reject_proposal(memory_dir: Path, proposal_id: str) -> dict[str, Any]:
    items, idx = _mutate_raw(memory_dir, proposal_id)
    rec = items[idx]
    if rec["status"] == "enabled":
        raise ValueError("已启用的提案请先撤回再拒绝")
    rec["status"] = "rejected"
    rec["rejected_at"] = utc_now_iso()
    _write_raw_items(memory_dir, items)
    return normalize_record(rec)


def _user_skill_file(admin: Any, skill_name: str) -> Path | None:
    root = getattr(admin, "user_skills_root", None)
    if root is None:
        return None
    return Path(root) / skill_name / "SKILL.md"


def _current_user_skill_sha(user_md: Path | None) -> str:
    if user_md is None or not (user_md.exists() or user_md.is_symlink()):
        return ""
    if user_md.is_symlink() or not user_md.is_file():
        raise ValueError("目标技能路径为符号链接或非普通文件，拒绝操作")
    return sha256_text(user_md.read_text(encoding="utf-8"))


def _check_no_silent_overwrite(rec: Mapping[str, Any], admin: Any) -> str:
    skill_name = str(rec["skill_name"])
    repo_root = getattr(admin, "_repo_root", None)
    if (
        repo_root is not None
        and (Path(repo_root) / "skills" / skill_name / "SKILL.md").is_file()
    ):
        raise ValueError(
            f"技能 '{skill_name}' 与内置技能同名冲突，"
            "安装用户副本会遮蔽内置技能，已拒绝覆盖；请改稿重命名后再评测启用"
        )
    user_md = _user_skill_file(admin, skill_name)
    current_sha = _current_user_skill_sha(user_md)
    base_sha = str(rec.get("base_skill_sha256") or "")
    if current_sha == base_sha:
        return current_sha
    prior = _as_dict(rec.get("installed"))
    if (
        rec.get("status") == "enabled"
        and current_sha
        and prior.get("enabled_sha256") == current_sha
    ):
        return current_sha
    raise ValueError(
        f"技能 '{skill_name}' 当前磁盘内容与提案固定的 base_skill_sha256 不一致"
        "（存在外部新增或手工修改冲突），已拒绝覆盖"
    )


def enable_proposal(
    memory_dir: Path,
    proposal_id: str,
    *,
    admin: Any,
    confirm: bool,
    role: str | None = None,
) -> dict[str, Any]:
    if not confirm:
        raise ValueError("需要用户本人逐条明确确认（confirm=true）后才能启用")
    items, idx = _mutate_raw(memory_dir, proposal_id)
    rec = normalize_record(items[idx])
    ok, reason = evaluate_eligibility(rec)
    if not ok:
        raise ValueError(reason)
    skill_name = rec["skill_name"]
    draft = rec["draft_skill_md"]
    prior_sha = _check_no_silent_overwrite(rec, admin)
    prior_md = ""
    user_md = _user_skill_file(admin, skill_name)
    if prior_sha and user_md is not None:
        prior_md = user_md.read_text(encoding="utf-8")
    target_role = str(role or rec["role"] or "main")
    with tempfile.TemporaryDirectory(prefix="skill-proposal-stage-") as td:
        payload = Path(td) / skill_name
        payload.mkdir()
        (payload / "SKILL.md").write_text(draft, encoding="utf-8")
        spec = _validate_skill_md(payload / "SKILL.md")
        has_scripts, scripts = _scan_payload_scripts(payload)
        del has_scripts
        admin._install_locked(
            payload_dir=payload,
            spec=spec,
            scripts=scripts,
            role=target_role,
            allow_override=True,
        )
    admin.set_enabled(name=skill_name, role=target_role, enabled=True)
    items[idx]["status"] = "enabled"
    items[idx]["skill_name"] = skill_name
    items[idx]["installed"] = {
        "name": skill_name,
        "role": target_role,
        "enabled_sha256": rec["draft_sha256"],
        "prior_user_sha256": prior_sha,
        "prior_skill_md": prior_md,
        "confirmed_at": utc_now_iso(),
    }
    _write_raw_items(memory_dir, items)
    return normalize_record(items[idx])


def _preserve_modified_skill(
    memory_dir: Path, proposal_id: str, skill_name: str, content: str
) -> Path:
    backup = (
        Path(memory_dir)
        / "proposals"
        / "backups"
        / f"{proposal_id}_{skill_name}.md"
    )
    atomic_write_text(backup, content)
    return backup


def _apply_revoke_disk(
    memory_dir: Path,
    proposal_id: str,
    rec: dict[str, Any],
    admin: Any,
    installed: Mapping[str, Any],
) -> None:
    skill_name = str(installed.get("name") or rec["skill_name"])
    user_md = _user_skill_file(admin, skill_name)
    current_sha = _current_user_skill_sha(user_md)
    if current_sha and current_sha != installed.get("enabled_sha256"):
        assert user_md is not None
        backup = _preserve_modified_skill(
            memory_dir,
            proposal_id,
            skill_name,
            user_md.read_text(encoding="utf-8"),
        )
        rec["revoke_conflict"] = (
            f"技能 '{skill_name}' 启用后存在手工修改（SHA 与启用版本不一致），"
            "已保留磁盘原文件并备份至 proposals/backups/，仅更新提案撤回状态"
        )
        rec["revoke_backup_path"] = str(backup)
    elif str(installed.get("prior_user_sha256") or ""):
        if user_md is not None and user_md.is_file():
            atomic_write_text(
                user_md, str(installed.get("prior_skill_md") or "")
            )
            admin.refresh()
    elif current_sha:
        admin.remove(name=skill_name)


def revoke_proposal(
    memory_dir: Path, proposal_id: str, *, admin: Any
) -> dict[str, Any]:
    items, idx = _mutate_raw(memory_dir, proposal_id)
    rec = items[idx]
    if rec["status"] != "enabled":
        raise ValueError("仅已启用的提案可以撤回")
    installed = _as_dict(rec.get("installed"))
    rec["status"] = "revoked"
    rec["revoked_at"] = utc_now_iso()
    _apply_revoke_disk(memory_dir, proposal_id, rec, admin, installed)
    _write_raw_items(memory_dir, items)
    return normalize_record(rec)


def merge_skill_proposals(
    memory_dir: Path,
    proposals: Sequence[Any],
    *,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
) -> Path | None:
    """Merge Dreaming SkillProposals into skills.json with dedup and comparison."""
    if not proposals:
        return None
    existing_skills = scan_existing_skills(repo_root, home_dir)
    items = _read_raw_items(memory_dir)
    by_id = {
        normalize_record(x)["id"]: normalize_record(x, existing_skills)
        for x in items
    }
    changed = False
    for prop in proposals:
        rec = _proposal_to_record(prop, existing_skills)
        pid = rec["id"]
        if pid in by_id:
            changed = (
                _merge_sources_into(items, pid, by_id[pid], rec) or changed
            )
            continue
        items.append(_stored_record(rec))
        by_id[pid] = rec
        changed = True
    if changed:
        _write_raw_items(memory_dir, items)
    return (
        proposals_path(memory_dir)
        if proposals_path(memory_dir).is_file()
        else None
    )


def _merge_sources_into(
    items: list[dict[str, Any]],
    pid: str,
    old: Mapping[str, Any],
    rec: Mapping[str, Any],
) -> bool:
    merged_sources = list(dict.fromkeys([*old["sources"], *rec["sources"]]))
    if merged_sources == old["sources"]:
        return False
    for idx, raw in enumerate(items):
        if normalize_record(raw)["id"] == pid:
            items[idx]["sources"] = merged_sources[:12]
            return True
    return False


def _validated_prop_draft(
    prop: Any, *, route: str, fallback_name: str
) -> tuple[str, str]:
    from .scene_routing import enrich_skill_draft_metadata

    draft = str(getattr(prop, "draft_skill_md", "") or "").strip()
    if route != "procedure" or not draft:
        return fallback_name, ""
    try:
        canonical = validate_draft_text(draft)
    except ValueError:
        return fallback_name, ""
    enriched = enrich_skill_draft_metadata(
        draft,
        title=str(getattr(prop, "title", "") or ""),
        trigger=str(getattr(prop, "trigger", "") or ""),
        do_instead=str(getattr(prop, "do_instead", "") or ""),
    )
    return canonical, enriched


def _proposal_to_record(
    prop: Any, existing_skills: Mapping[str, dict[str, str]]
) -> dict[str, Any]:
    route = _normalize_route({"route": getattr(prop, "route", "procedure")})
    title = str(getattr(prop, "title", "")).strip()
    trigger = str(getattr(prop, "trigger", "")).strip()
    raw_name = str(getattr(prop, "skill_name", "") or "").strip()
    base_name = (
        raw_name
        if _SKILL_NAME_RE.fullmatch(raw_name)
        else slugify_skill(raw_name or title or trigger)
    )
    skill_name, draft = _validated_prop_draft(
        prop, route=route, fallback_name=base_name
    )
    raw = {
        "id": proposal_id_for(
            title, trigger, skill_name if route == "procedure" else ""
        ),
        "title": title,
        "trigger": trigger,
        "do_instead": str(getattr(prop, "do_instead", "")).strip(),
        "evidence": str(getattr(prop, "evidence", "")).strip(),
        "target": "SKILL.md" if route == "procedure" else route,
        "route": route,
        "skill_name": skill_name,
        "role": str(getattr(prop, "role", "") or "main"),
        "sources": [
            str(s)
            for s in (
                getattr(prop, "sources", ()) or (getattr(prop, "source", ""),)
            )
            if str(s).strip()
        ],
        "draft_skill_md": draft,
        "created_at": utc_now_iso(),
    }
    return normalize_record(raw, existing_skills)
