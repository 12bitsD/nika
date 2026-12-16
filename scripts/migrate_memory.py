#!/usr/bin/env python3
"""One-shot legacy memory migration CLI (MEMORY.md + topics/ -> domains/ + L0).

Defaults to --dry-run: reads source strictly read-only, stages output in a
temp directory, and prints stats + unified diff preview. With --apply, backs
up MEMORY.md and topics/ verbatim to archive/memory-snapshots/<timestamp>/,
writes canonical domains/ + L0 MEMORY.md, leaves redirect: stubs on migrated
topic files, and commits only the touched explicit paths.
"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nika.config import load_nika_config, load_secrets_env
from nika.daemon.dreaming import (
    DEFAULT_DREAMING_MAX_TOKENS,
    EPHEMERAL_RE,
    LANDMARK_RE,
    CandidateAtom,
    DreamingProposal,
    _git_commit_memory_sync,
    _parse_proposal,
    complete_json_with_retry,
    consolidate_domain_candidates,
    filter_extracted_proposal,
    route_domain_for_text,
    run_conflict_lint,
    write_skill_proposals,
)
from nika.memory.memory_store import (
    CANONICAL_DOMAINS,
    atomic_write_text,
    is_injection_text,
    list_all_atoms,
    render_l0,
)
from nika.model_routes import ModelRouteStore
from nika.models.models import RoutingModelProvider

MIGRATOR_PROMPT = """You are Nika Memory Migrator. Distill durable \
cross-session knowledge from EXISTING messy memory snippets (MEMORY.md \
bullets and dated topic entries).

STRICT ADMISSION RULES:
1. REJECT ephemeral noise & stale state:
   - Raw Python dict/JSON status dumps (`{'status': ...}`, `{'kind': ...}`).
   - In-flight PR/MR/CI status ("PR #N 已提交/待 review", CI run counts, \
"待用户拍板是否..."), cron schedule IDs (`sched_...`), one-off counts.
   - Stale superseded rules when a newer rule exists in the snippet (e.g. \
old +10s/+15s rotation delay vs +20s; old venv nika-dev-venv vs \
nika-compact-rsi/venv; PR #51 unmerged vs merged).
2. KEEP & WELD durable knowledge:
   - "preference": user standing preferences, safety red lines, PR/report \
format contracts, collaboration gates (evidence_tier="user_explicit").
   - "fact": stable project architecture, environment paths, canonical \
toolchain scripts, explicit landmark resolutions.
   - "lesson": reusable technical pitfalls WITH all numbers, thresholds, \
negations, and window/version conditions welded into ONE standalone \
sentence (<=140 Chinese chars).
3. SUPERSEDED VALUES: state active value cleanly first, append deprecated \
values only as "（旧值 ... 已废弃）" in a separate parenthetical.
4. SCOPE: "global" for user-wide redlines/core gates; specialist scopes \
("main", "coder", "eval", etc.) for role-specific details.

OUTPUT BUDGET: Extract AT MOST 10 deduplicated high-value atoms per chunk \
and AT MOST 1 skill proposal (use [] if none). Keep JSON compact.
Output strict JSON:
{
  "atoms": [
    {"kind": "preference|fact|lesson", "domain": "<domain_key>",
     "scope": "global|main|coder|eval|top_talent|doc_research",
     "text": "<standalone atomic statement>",
     "evidence_tier": "user_explicit|agent_verified"}
  ],
  "skill_proposals": []
}
Valid domain keys: {domains}
"""


@dataclass
class MigrationReport:
    dry_run: bool
    before: dict[str, int]
    after: dict[str, int]
    diff_preview: str
    backup_dir: str = ""
    commit_sha: str = ""
    output_dir: str = ""
    rejected: list[str] = field(default_factory=list)


def _snapshot_hashes(root: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    mem = root / "MEMORY.md"
    if mem.is_file() and not mem.is_symlink():
        hashes["MEMORY.md"] = hashlib.sha256(mem.read_bytes()).hexdigest()
    topics = root / "topics"
    if topics.is_dir() and not topics.is_symlink():
        for path in sorted(topics.rglob("*.md")):
            if path.is_file() and not path.is_symlink():
                rel = str(path.relative_to(root))
                hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def build_legacy_chunks(
    source_dir: Path, *, max_chars: int = 8000
) -> list[tuple[str, str]]:
    chunks: list[tuple[str, str]] = []
    mem_path = source_dir / "MEMORY.md"
    if mem_path.is_file() and not mem_path.is_symlink():
        bullets = [
            line
            for line in mem_path.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines()
            if line.strip().startswith("- ")
        ]
        idx = 0
        while idx < len(bullets):
            part = bullets[idx : idx + 18]
            while len("\n".join(part)) > max_chars and len(part) > 1:
                half = len(part) // 2
                chunks.append(
                    (f"MEMORY.md[{idx}:{idx + half}]", "\n".join(part[:half]))
                )
                idx += half
                part = part[half:]
            chunks.append(
                (f"MEMORY.md[{idx}:{idx + len(part)}]", "\n".join(part))
            )
            idx += len(part)
    topics_dir = source_dir / "topics"
    if topics_dir.is_dir() and not topics_dir.is_symlink():
        cur_parts: list[str] = []
        cur_names: list[str] = []
        cur_len = 0
        for path in sorted(topics_dir.rglob("*.md")):
            if not path.is_file() or path.is_symlink():
                continue
            rel = path.relative_to(source_dir).as_posix()
            body = path.read_text(
                encoding="utf-8", errors="replace"
            ).strip()
            if body.lower().startswith("redirect:"):
                continue
            block = f"### FILE {rel}\nUSER: 历史记忆条目\n{body}"
            if len(block) > max_chars:
                for off in range(0, len(block), max_chars):
                    chunks.append(
                        (f"{rel}[{off}:]", block[off : off + max_chars])
                    )
                continue
            if cur_parts and cur_len + len(block) > max_chars:
                chunks.append(
                    (
                        f"topics[{cur_names[0]}..{cur_names[-1]}]",
                        "\n\n".join(cur_parts),
                    )
                )
                cur_parts, cur_names, cur_len = [], [], 0
            cur_parts.append(block)
            cur_names.append(rel)
            cur_len += len(block)
        if cur_parts:
            chunks.append(
                (
                    f"topics[{cur_names[0]}..{cur_names[-1]}]",
                    "\n\n".join(cur_parts),
                )
            )
    return chunks


async def _offline_migrate_analyzer(chunk_text: str) -> DreamingProposal:
    """Deterministic offline migration fallback when no LLM is configured."""
    atoms: list[CandidateAtom] = []
    for line in chunk_text.splitlines():
        stripped = line.strip()
        if stripped.startswith(("#", "USER:", "<!--")):
            continue
        text = re.sub(r"^[-*]\s+", "", stripped).strip()
        if len(text) < 6:
            continue
        if is_injection_text(text):
            continue
        if EPHEMERAL_RE.search(text) and not LANDMARK_RE.search(text):
            continue
        if re.match(r"^\s*\{['\"](?:kind|status|as_of)", text):
            continue
        kind = (
            "preference"
            if re.search(
                r"严禁|禁止|不得|不要|必须|红线|偏好|只读|"
                r"先审后修",
                text
            )
            else "fact"
        )
        domain = route_domain_for_text(text)
        atoms.append(
            CandidateAtom(
                kind=kind,
                domain=domain,
                text=text[:240],
                evidence_tier="user_explicit",
            )
        )
    return DreamingProposal(atoms=tuple(atoms[:40]))


def _source_stats(source_dir: Path) -> dict[str, int]:
    mem = source_dir / "MEMORY.md"
    mem_bytes = mem.stat().st_size if mem.is_file() else 0
    topics_dir = source_dir / "topics"
    topic_files = (
        [p for p in topics_dir.rglob("*.md") if p.is_file()]
        if topics_dir.is_dir()
        else []
    )
    topic_bytes = sum(p.stat().st_size for p in topic_files)
    return {
        "memory_md_bytes": mem_bytes,
        "topic_files": len(topic_files),
        "total_bytes": mem_bytes + topic_bytes,
    }


def _staged_stats(staging_dir: Path) -> dict[str, int]:
    mem = staging_dir / "MEMORY.md"
    docs = list_all_atoms(staging_dir)
    return {
        "memory_md_bytes": mem.stat().st_size if mem.is_file() else 0,
        "domain_files": len(docs),
        "active_atoms": sum(
            1 for d in docs.values() for a in d.atoms if a.status == "active"
        ),
    }


def _diff_preview(source_dir: Path, staging_dir: Path) -> str:
    old_mem = (
        (source_dir / "MEMORY.md").read_text(
            encoding="utf-8", errors="replace"
        ).splitlines()
        if (source_dir / "MEMORY.md").is_file()
        else []
    )
    new_mem = (staging_dir / "MEMORY.md").read_text(
        encoding="utf-8"
    ).splitlines()
    diff = list(
        difflib.unified_diff(
            old_mem,
            new_mem,
            fromfile="a/MEMORY.md",
            tofile="b/MEMORY.md",
            lineterm="",
        )
    )
    for path in sorted((staging_dir / "domains").glob("*.md")):
        new_lines = path.read_text(encoding="utf-8").splitlines()
        diff.extend(
            difflib.unified_diff(
                [],
                new_lines,
                fromfile="/dev/null",
                tofile=f"b/domains/{path.name}",
                lineterm="",
            )
        )
    preview = "\n".join(diff)
    return preview[:32_000]


def _export_staged(staging: Path, output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        staging / "domains", output_dir / "domains", dirs_exist_ok=True
    )
    atomic_write_text(
        output_dir / "MEMORY.md",
        (staging / "MEMORY.md").read_text(encoding="utf-8"),
    )


def _build_dreaming_provider(
    config_path: Path,
) -> RoutingModelProvider:
    cfg = load_nika_config(config_path)
    home = cfg.runtime.home_dir
    secrets = load_secrets_env(home / "secrets.env")
    env = {**secrets, **os.environ}
    store = ModelRouteStore(home / "model_routes.toml")
    router = RoutingModelProvider.from_config(
        cfg, env, specialist="dreaming", route_store=store
    )
    return router.for_specialist(
        "dreaming", router.configured_alias("dreaming")
    )


async def migrate_memory(
    source_dir: Path,
    *,
    target_dir: Path | None = None,
    apply: bool = False,
    provider: Any | None = None,
    analyzer: Callable[[str], Awaitable[DreamingProposal]] | None = None,
    output_dir: Path | None = None,
) -> MigrationReport:
    """Migrate legacy MEMORY.md + topics into canonical domains and L0."""
    source_dir = await asyncio.to_thread(
        lambda: source_dir.expanduser().resolve()
    )
    before_hashes = await asyncio.to_thread(_snapshot_hashes, source_dir)
    before = await asyncio.to_thread(_source_stats, source_dir)
    chunks = await asyncio.to_thread(build_legacy_chunks, source_dir)

    if analyzer is None:
        if provider is not None:
            sys_prompt = MIGRATOR_PROMPT.replace(
                "{domains}", ", ".join(CANONICAL_DOMAINS)
            )

            async def _llm_analyzer(text: str) -> DreamingProposal:
                data = await complete_json_with_retry(
                    provider,
                    sys_prompt,
                    text,
                    session_id="memory-migrate",
                    max_tokens=DEFAULT_DREAMING_MAX_TOKENS,
                )
                filtered, _rej = filter_extracted_proposal(
                    _parse_proposal(data), text, trusted_owner=True
                )
                return filtered

            analyzer = _llm_analyzer
        else:
            analyzer = _offline_migrate_analyzer

    rejected: list[str] = []
    with tempfile.TemporaryDirectory(prefix="nika-mem-migrate-") as tmp:
        staging = Path(tmp)
        for _label, chunk_text in chunks:
            proposal = await analyzer(chunk_text)
            by_domain: dict[str, list[CandidateAtom]] = {}
            for atom in proposal.atoms:
                by_domain.setdefault(atom.domain, []).append(atom)
            for dom, cands in by_domain.items():
                rejected.extend(
                    await consolidate_domain_candidates(
                        staging, dom, cands, provider=provider
                    )
                )
            write_skill_proposals(staging, proposal.skill_proposals)

        rejected.extend(await run_conflict_lint(staging, provider))
        render_l0(staging)
        after = _staged_stats(staging)
        preview = _diff_preview(source_dir, staging)

        if not apply:
            assert _snapshot_hashes(source_dir) == before_hashes, (
                "dry-run mutated source directory"
            )
            out_str = ""
            if output_dir is not None:
                await asyncio.to_thread(
                    _export_staged, staging, output_dir
                )
                out_str = str(output_dir)
            return MigrationReport(
                dry_run=True,
                before=before,
                after=after,
                diff_preview=preview,
                output_dir=out_str,
                rejected=rejected,
            )

        dest = (target_dir or source_dir).expanduser().resolve()
        dest.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup_dir = dest / "archive" / "memory-snapshots" / stamp
        backup_dir.mkdir(parents=True, exist_ok=False)
        touched: list[Path] = []
        if (dest / "MEMORY.md").is_file():
            shutil.copy2(dest / "MEMORY.md", backup_dir / "MEMORY.md")
        if (dest / "topics").is_dir():
            shutil.copytree(
                dest / "topics",
                backup_dir / "topics",
                dirs_exist_ok=True,
                symlinks=True,
            )
        shutil.copytree(
            staging / "domains", dest / "domains", dirs_exist_ok=True
        )
        atomic_write_text(
            dest / "MEMORY.md",
            (staging / "MEMORY.md").read_text(encoding="utf-8"),
        )
        touched.append(dest / "MEMORY.md")
        touched.extend(sorted((dest / "domains").glob("*.md")))
        if (staging / "proposals" / "skills.json").is_file():
            atomic_write_text(
                dest / "proposals" / "skills.json",
                (staging / "proposals" / "skills.json").read_text(
                    encoding="utf-8"
                ),
            )
            touched.append(dest / "proposals" / "skills.json")

        topics_dir = dest / "topics"
        if topics_dir.is_dir():
            for topic_path in sorted(topics_dir.rglob("*.md")):
                if not topic_path.is_file() or topic_path.is_symlink():
                    continue
                rel_topic = topic_path.relative_to(dest)
                original = (backup_dir / rel_topic).read_text(
                    encoding="utf-8", errors="replace"
                )
                if original.strip().lower().startswith("redirect:"):
                    continue
                depth = len(topic_path.relative_to(topics_dir).parts) - 1
                prefix = "../" * (1 + depth)
                dom = route_domain_for_text(f"{topic_path.stem} {original}")
                stub = f"redirect: {prefix}domains/{dom}.md\n"
                atomic_write_text(topic_path, stub)
                touched.append(topic_path)
        touched.extend(sorted(backup_dir.rglob("*")))
        sha = await asyncio.to_thread(
            _git_commit_memory_sync,
            dest,
            "chore(memory): migrate legacy memory to canonical domains",
            touched,
        )
        return MigrationReport(
            dry_run=False,
            before=before,
            after=after,
            diff_preview=preview,
            backup_dir=str(backup_dir),
            commit_sha=sha,
            output_dir=str(dest),
            rejected=rejected,
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        type=Path,
        default=Path.home() / ".nika" / "memory",
        help="Legacy memory directory (read-only in dry-run)",
    )
    parser.add_argument("--target", type=Path, default=None)
    parser.add_argument("--output-dir", type=Path, default=None)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True)
    mode.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional Nika config.toml for live dreaming-model migration",
    )
    args = parser.parse_args(argv)
    provider = _build_dreaming_provider(args.config) if args.config else None
    report = asyncio.run(
        migrate_memory(
            args.source,
            target_dir=args.target,
            apply=bool(args.apply),
            provider=provider,
            output_dir=args.output_dir,
        )
    )
    summary = {
        "dry_run": report.dry_run,
        "before": report.before,
        "after": report.after,
        "backup_dir": report.backup_dir,
        "commit_sha": report.commit_sha,
        "output_dir": report.output_dir,
        "rejected_count": len(report.rejected),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if report.dry_run:
        print("\n--- DIFF PREVIEW ---")
        print(report.diff_preview)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
