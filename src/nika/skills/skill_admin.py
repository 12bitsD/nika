"""User-level skill lifecycle, role bindings, and hot-reloadable catalogs.

Spec / Ownership:
- `skill_manage` lets `main` install/remove user skills under
  `<home_dir>/skills/<name>/SKILL.md` and toggle per-role bindings persisted in
  `<home_dir>/skills.toml`; non-main roles may only list or toggle themselves.
- Built-in repo skills remain read-only; a user skill with the same frontmatter
  `name` shadows the built-in content (keeping built-in default role bindings)
  before per-role `nextloop.SkillRegistry` construction.
- Boot/reload skips malformed user entries (and malformed `skills.toml`) with
  warnings so the daemon never bricks, while all mutations fail closed when
  `skills.toml` cannot be parsed safely.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import socket  # noqa: F401  (re-exported for DNS monkeypatching in probes)
import stat
import tempfile
import threading
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from nextloop import (
    Completed,
    SkillRegistry,
    SkillSpec,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from nika.contracts import (
    ORCHESTRATION_TOOLS,
    SessionIdentity,
    SpecialistId,
    TaskKind,
)
from nika.core.tool_actions import ActionSchema, ActionSpec
from nika.core.tools import NikaToolRuntime, read_only_refiner

from .packs import SpecialistPack
from .skill_install import (
    MAX_SKILL_MD_BYTES,
    SKILL_NAME_RE,
    _assert_public_dns,
    _build_git_clone_argv,
    _clone_git_repo,
    _extract_zip_safely,
    _fsync_dir,
    _git_clone_env,
    _is_within,
    _locate_skill_dir,
    _redact_text,
    _rmtree_no_follow,
    _scan_payload_scripts,
    _script_warning,
    _split_skill_body,
    _stage_payload,
    _valid_skill_name,
    _validate_git_url,
    _validate_skill_md,
)

_ROLE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SKILL_CORE_TOOLS = frozenset({"skill_view", "read_tool_result"})
_ORCHESTRATION_SET = frozenset(ORCHESTRATION_TOOLS)
_SYSTEM_DENIED_ROOTS = (
    Path("/etc"),
    Path("/proc"),
    Path("/dev"),
    Path("/sys"),
    Path("/run"),
    Path("/root/.ssh"),
)

logger = logging.getLogger(__name__)

__all__ = [
    "SKILL_MANAGE_SPEC",
    "SkillAdmin",
    "SkillConfigStore",
    "SkillEntry",
    "SkillRoleDelta",
    "SKILL_NAME_RE",
    "_extract_zip_safely",
    "_valid_skill_name",
    "_assert_public_dns",
    "_build_git_clone_argv",
    "_git_clone_env",
    "_validate_git_url",
    "register_skill_admin",
    "safe_skill_view",
]


@dataclass(frozen=True)
class SkillRoleDelta:
    """Persisted per-skill role enable/disable overrides."""

    enabled: frozenset[str] = frozenset()
    disabled: frozenset[str] = frozenset()


@dataclass(frozen=True)
class SkillEntry:
    """Merged catalog view of one built-in or user-installed skill."""

    name: str
    origin: str
    status: str
    path: Path
    description: str = ""
    default_roles: tuple[str, ...] = ()
    enabled_roles: tuple[str, ...] = ()
    active_roles: tuple[str, ...] = ()
    disabled_roles: tuple[str, ...] = ()
    requires_tools: tuple[str, ...] = ()
    missing_tools_by_role: Mapping[str, tuple[str, ...]] = field(
        default_factory=dict
    )
    has_scripts: bool = False
    warning: str = ""
    error: str = ""
    shadow_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "origin": self.origin,
            "status": self.status,
            "error": self.error,
            "description": self.description,
            "default_roles": list(self.default_roles),
            "enabled_roles": list(self.enabled_roles),
            "active_roles": list(self.active_roles),
            "requires_tools": list(self.requires_tools),
            "missing_tools_by_role": {
                role: list(tools)
                for role, tools in self.missing_tools_by_role.items()
                if tools
            },
            "has_scripts": self.has_scripts,
            "warning": self.warning,
        }
        if self.shadow_error:
            out["shadow_error"] = self.shadow_error
        return out


@dataclass(frozen=True)
class _ScannedSkill:
    key: str
    origin: str
    path: Path
    spec: SkillSpec | None = None
    has_scripts: bool = False
    scripts: tuple[str, ...] = ()
    error: str = ""


def _make_registry(
    paths: list[str], tools: tuple[str, ...]
) -> SkillRegistry | None:
    if not paths:
        return None
    return SkillRegistry(paths, available_tools=tools)


def _assert_no_symlink_chain(path: Path) -> None:
    for candidate in (path, *path.parents):
        if candidate.is_symlink():
            raise PermissionError(
                f"Refusing symlink path component: {candidate.name}"
            )


def _parse_role_list(raw: Any, *, field_name: str) -> frozenset[str]:
    if not isinstance(raw, list) or not all(
        isinstance(item, str) for item in raw
    ):
        raise ValueError(
            f"skills.toml: {field_name} must be an array of role strings"
        )
    for item in raw:
        if not _ROLE_RE.fullmatch(item):
            raise ValueError(f"skills.toml: invalid role name {item!r}")
    return frozenset(raw)


def _parse_skill_deltas(raw: Mapping[str, Any]) -> dict[str, SkillRoleDelta]:
    section = raw.get("skills")
    if section is None:
        return {}
    if not isinstance(section, Mapping):
        raise ValueError("skills.toml: [skills] must be a table")
    out: dict[str, SkillRoleDelta] = {}
    for key, entry in section.items():
        name = str(key)
        if not _valid_skill_name(name):
            raise ValueError(f"skills.toml: invalid skill name {name!r}")
        if not isinstance(entry, Mapping):
            raise ValueError(f"skills.toml: [skills.{name}] must be a table")
        extra = set(entry) - {"enabled", "disabled"}
        if extra:
            raise ValueError(
                f"skills.toml: unknown fields in [skills.{name}]: "
                f"{sorted(extra)}"
            )
        out[name] = SkillRoleDelta(
            enabled=_parse_role_list(
                entry.get("enabled", []), field_name=f"{name}.enabled"
            ),
            disabled=_parse_role_list(
                entry.get("disabled", []), field_name=f"{name}.disabled"
            ),
        )
    return out


def _render_skill_deltas(configs: Mapping[str, SkillRoleDelta]) -> str:
    lines = ["# Managed by Nika skill_manage; applies from the next turn."]
    for name in sorted(configs):
        delta = configs[name]
        if not delta.enabled and not delta.disabled:
            continue
        lines.append(f"[skills.{name}]")
        lines.append(f"enabled = {json.dumps(sorted(delta.enabled))}")
        lines.append(f"disabled = {json.dumps(sorted(delta.disabled))}")
        lines.append("")
    return "\n".join(lines)


class SkillConfigStore:
    """Atomic 0o600 TOML store for per-skill role enable/disable deltas."""

    def __init__(self, path: Path) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path

    def read_all(self) -> dict[str, SkillRoleDelta]:
        _assert_no_symlink_chain(self._path)
        if not self._path.exists():
            return {}
        if not self._path.is_file():
            raise ValueError(
                "skills registry is not a regular file: skills.toml"
            )
        try:
            text = self._path.read_text(encoding="utf-8")
            raw = tomllib.loads(text)
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            raise ValueError(f"Malformed skills.toml: {exc}") from exc
        return _parse_skill_deltas(raw)

    def read_lenient(self) -> tuple[dict[str, SkillRoleDelta], str]:
        try:
            return self.read_all(), ""
        except (ValueError, OSError) as exc:
            logger.warning("Skipping skill role overrides: %s", exc)
            return {}, _redact_text(str(exc), self._path.parent)

    def write_all(self, configs: Mapping[str, SkillRoleDelta]) -> None:
        _assert_no_symlink_chain(self._path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        _assert_no_symlink_chain(self._path)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".skills-", suffix=".tmp", dir=self._path.parent
        )
        tmp_path = Path(tmp_name)
        try:
            try:
                os.fchmod(fd, 0o600)
            except BaseException:
                os.close(fd)
                raise
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write(_render_skill_deltas(configs))
                fp.flush()
                os.fsync(fp.fileno())
            _assert_no_symlink_chain(self._path)
            os.replace(tmp_path, self._path)
            _fsync_dir(self._path.parent)
        finally:
            tmp_path.unlink(missing_ok=True)


class SkillAdmin:
    """Shared skill catalog, lifecycle mutations, and per-role hot reload."""

    def __init__(
        self,
        *,
        repo_root: Path,
        home_dir: Path | None,
        packs: dict[Any, SpecialistPack] | None = None,
        runtime: NikaToolRuntime | None = None,
        workspace_roots: Sequence[Path] = (),
        scratch_root: Path | None = None,
        attachments_dir: Path | None = None,
    ) -> None:
        self._repo_root = repo_root.expanduser().resolve()
        self._home_dir = (
            home_dir.expanduser().resolve() if home_dir is not None else None
        )
        self._lock = threading.Lock()
        self._packs: dict[Any, SpecialistPack] = {}
        self._runtime = runtime
        self._default_roles: dict[str, frozenset[str]] = {}
        self._catalog: dict[str, SkillEntry] = {}
        self._registry_error = ""
        self._scan_error = ""
        self._store: SkillConfigStore | None = None
        self._skill_doc_cache: dict[str, tuple[tuple[int, int], Any]] = {}
        self._configure_paths(
            repo_root=repo_root,
            home_dir=home_dir,
            workspace_roots=workspace_roots,
            scratch_root=scratch_root,
            attachments_dir=attachments_dir,
        )
        self._cleanup_stale_staging()
        if packs is not None:
            self.bind(packs, runtime=runtime)
            self.refresh()

    def _configure_paths(
        self,
        *,
        repo_root: Path,
        home_dir: Path | None,
        workspace_roots: Sequence[Path],
        scratch_root: Path | None,
        attachments_dir: Path | None,
    ) -> None:
        self._repo_root = repo_root.expanduser().resolve()
        self._home_dir = (
            home_dir.expanduser().resolve() if home_dir is not None else None
        )
        self._store = (
            SkillConfigStore(self._home_dir / "skills.toml")
            if self._home_dir is not None
            else None
        )
        self._workspace_roots = tuple(workspace_roots)
        self._scratch_root = scratch_root
        self._attachments_dir = attachments_dir

    def _cleanup_stale_staging(self) -> None:
        home = self._home_dir
        if home is None or not home.is_dir():
            return
        try:
            for child in home.iterdir():
                if not child.name.startswith(".skill-stage-"):
                    continue
                if child.is_symlink() or not child.is_dir():
                    continue
                shutil.rmtree(child, ignore_errors=True)
        except OSError as exc:
            logger.warning("Could not clean stale skill staging dirs: %s", exc)

    @property
    def lock(self) -> threading.Lock:
        return self._lock

    @property
    def home_dir(self) -> Path | None:
        return self._home_dir

    @property
    def user_skills_root(self) -> Path | None:
        return self._home_dir / "skills" if self._home_dir is not None else None

    @property
    def default_roles(self) -> dict[str, frozenset[str]]:
        return dict(self._default_roles)

    def bind(
        self,
        packs: dict[Any, SpecialistPack],
        *,
        runtime: NikaToolRuntime | None = None,
        default_roles: Mapping[str, frozenset[str]] | None = None,
    ) -> None:
        with self._lock:
            self._packs = packs
            if runtime is not None:
                self._runtime = runtime
            if default_roles is not None:
                self._default_roles = dict(default_roles)
            else:
                derived: dict[str, set[str]] = {}
                for pack in packs.values():
                    for skill_name in pack.skills:
                        derived.setdefault(skill_name, set()).add(
                            str(pack.specialist)
                        )
                self._default_roles = {
                    name: frozenset(roles) for name, roles in derived.items()
                }

    def rebind(
        self,
        *,
        packs: dict[Any, SpecialistPack],
        runtime: NikaToolRuntime,
        repo_root: Path | None = None,
        home_dir: Path | None = None,
        workspace_roots: Sequence[Path] | None = None,
        scratch_root: Path | None = None,
        attachments_dir: Path | None = None,
        default_roles: Mapping[str, frozenset[str]] | None = None,
    ) -> None:
        """Rebind to post-reload packs/runtime/paths atomically at commit."""
        with self._lock:
            self._packs = packs
            self._runtime = runtime
            if default_roles is not None:
                self._default_roles = dict(default_roles)
            if repo_root is not None and home_dir is not None:
                self._configure_paths(
                    repo_root=repo_root,
                    home_dir=home_dir,
                    workspace_roots=(
                        workspace_roots
                        if workspace_roots is not None
                        else self._workspace_roots
                    ),
                    scratch_root=scratch_root,
                    attachments_dir=attachments_dir,
                )

    def _role_names(self) -> tuple[str, ...]:
        return tuple(
            sorted(str(pack.specialist) for pack in self._packs.values())
        )

    def _role_tools(self, role: str, pack: SpecialistPack) -> frozenset[str]:
        allowed = pack.tools
        runtime = self._runtime
        if runtime is None or not runtime.catalog():
            return allowed | _SKILL_CORE_TOOLS
        ident = SessionIdentity(
            session_id="skill_admin",
            task_id="skill_admin",
            specialist=role,
            kind=TaskKind.INGRESS,
        )
        effective = runtime.effective_tools(ident, allowed)
        catalog_names = {spec.name for spec in runtime.catalog()}
        if not (catalog_names & _ORCHESTRATION_SET):
            # Before NikaScheduler attaches orchestration handlers (e.g.
            # check-config), honor pack-declared orchestration tools.
            effective |= allowed & _ORCHESTRATION_SET
        return effective | _SKILL_CORE_TOOLS

    def _scan_builtins(self) -> dict[str, _ScannedSkill]:
        root = self._repo_root / "skills"
        names = set(self._default_roles)
        if root.is_dir():
            for child in sorted(root.iterdir()):
                if (
                    child.is_dir()
                    and not child.name.startswith(".")
                    and (child / "SKILL.md").is_file()
                ):
                    names.add(child.name)
        out: dict[str, _ScannedSkill] = {}
        for name in sorted(names):
            skill_dir = root / name
            spec = _validate_skill_md(skill_dir / "SKILL.md")
            if spec.name in out:
                raise ValueError(
                    f"Duplicate built-in skill name: {spec.name}"
                )
            has_scripts, scripts = _scan_payload_scripts(skill_dir)
            out[spec.name] = _ScannedSkill(
                key=spec.name,
                origin="builtin",
                path=skill_dir,
                spec=spec,
                has_scripts=has_scripts,
                scripts=scripts,
            )
        return out

    def _scan_user_dir(self, child: Path, user_root: Path) -> _ScannedSkill:
        try:
            if not _valid_skill_name(child.name):
                raise ValueError(
                    f"Invalid skill directory name {child.name!r}: must match "
                    "^[a-z0-9][a-z0-9_-]{0,62}$"
                )
            if child.is_symlink() or not _is_within(
                child.resolve(), user_root.resolve()
            ):
                raise PermissionError("Skill path escapes user skills root")
            skill_md = child / "SKILL.md"
            if skill_md.is_symlink():
                raise PermissionError("Symlinked SKILL.md is not allowed")
            spec = _validate_skill_md(skill_md)
            if spec.name != child.name:
                raise ValueError(
                    f"Frontmatter name {spec.name!r} does not match "
                    f"directory name {child.name!r}"
                )
            has_scripts, scripts = _scan_payload_scripts(child)
            return _ScannedSkill(
                key=spec.name,
                origin="user",
                path=child,
                spec=spec,
                has_scripts=has_scripts,
                scripts=scripts,
            )
        except (ValueError, OSError) as exc:
            reason = _redact_text(str(exc), self._home_dir, self._repo_root)
            logger.warning("Skipping invalid user skill %s: %s", child, reason)
            return _ScannedSkill(
                key=child.name, origin="user", path=child, error=reason
            )

    def _scan_user_skills(self) -> tuple[dict[str, _ScannedSkill], str]:
        user_root = self.user_skills_root
        if user_root is None:
            return {}, ""
        if not user_root.exists() and not user_root.is_symlink():
            return {}, ""
        try:
            if user_root.is_symlink():
                raise PermissionError("User skills root is a symlink")
            if not user_root.is_dir():
                raise ValueError("User skills root is not a directory")
        except (ValueError, OSError) as exc:
            logger.warning("Cannot scan user skills root: %s", exc)
            return {}, _redact_text(str(exc), self._home_dir)
        out: dict[str, _ScannedSkill] = {}
        for child in sorted(user_root.iterdir()):
            if child.name.startswith(".") or child.name.endswith(".tmp"):
                continue
            if child.is_symlink():
                logger.warning("Skipping symlinked user skill: %s", child.name)
                out[child.name] = _ScannedSkill(
                    key=child.name,
                    origin="user",
                    path=child,
                    error="Symlinked skill directories are not allowed",
                )
                continue
            if not child.is_dir():
                continue
            scanned = self._scan_user_dir(child, user_root)
            out[scanned.key] = scanned
        return out, ""

    def _build_entry(
        self,
        scanned: _ScannedSkill,
        deltas: Mapping[str, SkillRoleDelta],
        role_tools: Mapping[str, frozenset[str]],
        *,
        shadow_error: str = "",
    ) -> SkillEntry:
        delta = deltas.get(scanned.key, SkillRoleDelta())
        defaults = frozenset(self._default_roles.get(scanned.key, ()))
        effective = (defaults | delta.enabled) - delta.disabled
        warning = _script_warning(scanned.scripts)
        if scanned.error or scanned.spec is None:
            return SkillEntry(
                name=scanned.key,
                origin=scanned.origin,
                status="invalid",
                path=scanned.path,
                default_roles=tuple(sorted(defaults)),
                enabled_roles=tuple(sorted(effective)),
                error=scanned.error or "Invalid SKILL.md",
                has_scripts=scanned.has_scripts,
                warning=warning,
                shadow_error=shadow_error,
            )
        required = tuple(sorted(scanned.spec.requires_tools))
        missing: dict[str, tuple[str, ...]] = {}
        active: list[str] = []
        for role in self._role_names():
            lack = tuple(
                t for t in required if t not in role_tools.get(role, ())
            )
            if lack:
                missing[role] = lack
        for role in sorted(effective):
            if role in missing:
                logger.warning(
                    "Skipping skill %s for role %s: missing tools %s",
                    scanned.key,
                    role,
                    ", ".join(missing[role]),
                )
            else:
                active.append(role)
        return SkillEntry(
            name=scanned.key,
            origin=scanned.origin,
            status="ok",
            path=scanned.path,
            description=scanned.spec.description,
            default_roles=tuple(sorted(defaults)),
            enabled_roles=tuple(sorted(effective)),
            active_roles=tuple(active),
            disabled_roles=tuple(sorted(delta.disabled)),
            requires_tools=required,
            missing_tools_by_role=missing,
            has_scripts=scanned.has_scripts,
            warning=warning,
            shadow_error=shadow_error,
        )

    def _refresh_locked(self) -> None:
        deltas, registry_error = (
            self._store.read_lenient() if self._store is not None else ({}, "")
        )
        builtins = self._scan_builtins()
        users, scan_error = self._scan_user_skills()
        merged: dict[str, _ScannedSkill] = dict(builtins)
        shadow_errors: dict[str, str] = {}
        for key, scanned in users.items():
            valid = not scanned.error and scanned.spec is not None
            if key in builtins and not valid:
                reason = scanned.error or "Invalid SKILL.md"
                logger.warning(
                    "Ignoring broken user override for %s: %s", key, reason
                )
                shadow_errors[key] = (
                    f"{reason} (invalid user override ignored; "
                    f"built-in '{key}' remains active)"
                )
                continue
            origin = (
                "user(overrides builtin)" if key in builtins else "user"
            )
            merged[key] = _ScannedSkill(
                key=key,
                origin=origin,
                path=scanned.path,
                spec=scanned.spec,
                has_scripts=scanned.has_scripts,
                scripts=scanned.scripts,
            )
        role_tools = {
            str(pack.specialist): self._role_tools(str(pack.specialist), pack)
            for pack in self._packs.values()
        }
        catalog = {
            key: self._build_entry(
                scanned,
                deltas,
                role_tools,
                shadow_error=shadow_errors.get(key, ""),
            )
            for key, scanned in sorted(merged.items())
        }
        rebuilt: dict[Any, tuple[tuple[str, ...], SkillRegistry | None]] = {}
        for key in self._packs:
            role = str(self._packs[key].specialist)
            tools = tuple(sorted(role_tools[role]))
            active_names = tuple(
                name
                for name, entry in catalog.items()
                if role in entry.active_roles
            )
            paths = [
                str(catalog[name].path / "SKILL.md") for name in active_names
            ]
            try:
                registry = _make_registry(paths, tools)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Skill registry for %s hit a concurrent change: %s; "
                    "degrading unreadable entries",
                    role,
                    exc,
                )
                good_names: list[str] = []
                for name, path in zip(active_names, paths, strict=True):
                    try:
                        SkillRegistry([path], available_tools=tools)
                    except Exception as item_exc:  # noqa: BLE001
                        logger.warning(
                            "Skipping unreadable skill %s for %s: %s",
                            name,
                            role,
                            item_exc,
                        )
                        entry = catalog[name]
                        if not entry.error:
                            catalog[name] = replace(
                                entry,
                                status="invalid",
                                error=(
                                    "SKILL.md changed or became unreadable "
                                    "during refresh"
                                ),
                            )
                        continue
                    good_names.append(name)
                active_names = tuple(good_names)
                paths = [
                    str(catalog[n].path / "SKILL.md") for n in active_names
                ]
                registry = _make_registry(paths, tools)
            rebuilt[key] = (active_names, registry)
        self._catalog = catalog
        self._registry_error = registry_error
        self._scan_error = scan_error
        for key, (active_names, registry) in rebuilt.items():
            self._packs[key] = replace(
                self._packs[key], skills=active_names, skill_registry=registry
            )

    def refresh(self) -> None:
        """Rebuild catalog and swap per-role skill registries atomically."""
        with self._lock:
            self._refresh_locked()

    def snapshot(self, name: str = "") -> dict[str, Any]:
        with self._lock:
            entries = list(self._catalog.values())
            if name:
                skills = [
                    entry.to_dict() for entry in entries if entry.name == name
                ]
                if not skills:
                    raise KeyError(f"Unknown skill: {name}")
            else:
                skills = [entry.to_dict() for entry in entries]
            return {
                "ok": True,
                "registry_error": self._registry_error,
                "scan_error": self._scan_error,
                "roles": list(self._role_names()),
                "skills": skills,
            }

    def available_for_role(self, role: str) -> dict[str, Any]:
        """Return the active skill summaries visible to ``role``."""
        with self._lock:
            pack = self._require_role(role)
            registry = pack.skill_registry
            specs = registry.list() if registry is not None else ()
            return {
                "ok": True,
                "role": role,
                "skills": [
                    {"name": s.name, "description": s.description}
                    for s in specs
                ],
            }

    def skill_docs(self) -> tuple[Any, ...]:
        """Return SkillDoc metadata for all active skills (mtime-cached)."""
        from .scene_routing import SkillDoc, parse_skill_metadata

        with self._lock:
            out: list[SkillDoc] = []
            for name, entry in sorted(self._catalog.items()):
                if entry.status != "ok":
                    continue
                md = entry.path / "SKILL.md"
                try:
                    st = md.stat()
                except OSError:
                    continue
                sig = (st.st_mtime_ns, st.st_size)
                cached = self._skill_doc_cache.get(name)
                if cached is not None and cached[0] == sig:
                    parsed = cached[1]
                else:
                    try:
                        text = md.read_text(encoding="utf-8")
                    except OSError:
                        continue
                    parsed = parse_skill_metadata(text, fallback_name=name)
                    if len(self._skill_doc_cache) >= 512:
                        self._skill_doc_cache.clear()
                    self._skill_doc_cache[name] = (sig, parsed)
                is_core = entry.origin == "builtin" and bool(entry.default_roles)
                out.append(
                    replace(
                        parsed,
                        name=name,
                        description=entry.description or parsed.description,
                        core=parsed.core or is_core,
                        roles=tuple(entry.active_roles),
                        origin=entry.origin,
                        disabled_roles=entry.disabled_roles,
                    )
                )
            return tuple(out)

    def skill_paths(
        self, names: Sequence[str], *, role: str = ""
    ) -> list[str]:
        """Resolve SKILL.md paths for enabled catalog skills (read-only view)."""
        with self._lock:
            out: list[str] = []
            for name in names:
                entry = self._catalog.get(name)
                if (
                    entry is None
                    or entry.status != "ok"
                    or not entry.active_roles
                    or (role and role in entry.disabled_roles)
                ):
                    continue
                path = str(entry.path / "SKILL.md")
                if path not in out:
                    out.append(path)
            return out

    def _require_store(self) -> SkillConfigStore:
        if self._store is None:
            raise ValueError("User skill home_dir is not configured")
        return self._store

    def _require_role(self, role: str) -> SpecialistPack:
        if not _ROLE_RE.fullmatch(role):
            raise ValueError(f"Invalid role name: {role!r}")
        for pack in self._packs.values():
            if str(pack.specialist) == role and not pack.hidden:
                return pack
        raise ValueError(f"Unknown role: {role}")

    def set_enabled(
        self, *, name: str, role: str, enabled: bool
    ) -> dict[str, Any]:
        with self._lock:
            store = self._require_store()
            configs = store.read_all()
            pack = self._require_role(role)
            entry = self._catalog.get(name)
            if entry is None:
                raise ValueError(f"Unknown skill: {name}")
            if enabled:
                if entry.status != "ok":
                    raise ValueError(
                        f"Skill '{name}' is invalid: {entry.error}"
                    )
                tools = self._role_tools(role, pack)
                missing = sorted(set(entry.requires_tools) - tools)
                if missing:
                    raise ValueError(
                        f"Role '{role}' lacks required tool(s) for '{name}': "
                        f"{', '.join(missing)}. "
                        "Grant them via tool_manage first."
                    )
            current = configs.get(name, SkillRoleDelta())
            updated = (
                SkillRoleDelta(
                    enabled=current.enabled | {role},
                    disabled=current.disabled - {role},
                )
                if enabled
                else SkillRoleDelta(
                    enabled=current.enabled - {role},
                    disabled=current.disabled | {role},
                )
            )
            configs[name] = updated
            store.write_all(configs)
            self._refresh_locked()
            return self._catalog[name].to_dict()

    def remove(self, name: str) -> dict[str, Any]:
        with self._lock:
            store = self._require_store()
            configs = store.read_all()
            if not _valid_skill_name(name):
                raise ValueError(f"Invalid skill name: {name!r}")
            user_root = self.user_skills_root
            assert user_root is not None
            target = user_root / name
            entry = self._catalog.get(name)
            if not target.exists() and not target.is_symlink():
                if entry is not None and entry.origin == "builtin":
                    raise ValueError(
                        f"Skill '{name}' is built-in and cannot be removed; "
                        "use action='disable' instead."
                    )
                raise ValueError(f"Unknown user skill: {name}")
            if user_root.is_symlink():
                raise PermissionError("Refusing symlink skills root")
            builtin_md = self._repo_root / "skills" / name / "SKILL.md"
            has_builtin = builtin_md.is_file()
            if target.is_symlink():
                target.unlink()
            elif target.is_dir():
                if not _is_within(target.resolve(), user_root.resolve()):
                    raise PermissionError("Skill path escapes user skills root")
                _rmtree_no_follow(target)
            else:
                raise ValueError(
                    "Refusing to remove non-directory skill target"
                )
            _fsync_dir(user_root)
            if has_builtin and name in configs:
                configs[name] = SkillRoleDelta(
                    disabled=configs[name].disabled
                )
            else:
                configs.pop(name, None)
            if configs or store.path.exists():
                store.write_all(configs)
            self._refresh_locked()
            return {"removed": name, "restored_builtin": has_builtin}

    def _local_source_roots(self) -> list[Path]:
        roots = [r.expanduser().resolve() for r in self._workspace_roots]
        if self._scratch_root is not None:
            roots.append(self._scratch_root.expanduser().resolve())
        if self._attachments_dir is not None:
            att = self._attachments_dir.expanduser().resolve()
            if att not in roots:
                roots.append(att)
        return roots

    def _resolve_local_source(self, raw: str) -> Path:
        if not raw.strip() or "\x00" in raw:
            raise ValueError("Skill source must be a non-empty path or URL")
        roots = self._local_source_roots()
        raw_path = Path(raw).expanduser()
        candidates = (
            [raw_path]
            if raw_path.is_absolute()
            else [*(r / raw_path for r in roots), raw_path]
        )
        resolved: Path | None = None
        for cand in candidates:
            try:
                resolved = cand.resolve(strict=True)
                break
            except (OSError, RuntimeError):
                continue
        if resolved is None:
            raise ValueError(f"Skill source does not exist: {raw}")
        self._check_local_containment(resolved, raw)
        return resolved

    def _check_local_containment(self, resolved: Path, raw: str) -> None:
        roots = self._local_source_roots()
        if not roots or not any(_is_within(resolved, r) for r in roots):
            raise PermissionError(
                "Local skill source must resolve inside workspace.roots, "
                "scratch_root, or attachments_dir"
            )
        denied = [self._repo_root, *_SYSTEM_DENIED_ROOTS]
        if self._home_dir is not None:
            home = self._home_dir
            denied.append(home / "skills")
            exempt = [
                p.expanduser().resolve()
                for p in (self._scratch_root, self._attachments_dir)
                if p is not None
            ]
            in_exempt = any(
                r != home and _is_within(resolved, r) for r in exempt
            )
            if _is_within(resolved, home) and not in_exempt:
                raise PermissionError(
                    "Refusing skill source inside Nika home_dir"
                )
        for forbidden in denied:
            if _is_within(resolved, forbidden):
                raise PermissionError(
                    f"Refusing sensitive local skill source: {raw}"
                )

    def _install_locked(
        self,
        *,
        payload_dir: Path,
        spec: SkillSpec,
        scripts: tuple[str, ...],
        role: str,
        allow_override: bool,
    ) -> dict[str, Any]:
        store = self._require_store()
        configs = store.read_all()
        if role:
            pack = self._require_role(role)
            tools = self._role_tools(role, pack)
            missing = sorted(set(spec.requires_tools) - tools)
            if missing:
                raise ValueError(
                    f"Role '{role}' lacks required tool(s) for '{spec.name}': "
                    f"{', '.join(missing)}. Grant them via tool_manage first."
                )
        user_root = self.user_skills_root
        home = self._home_dir
        assert user_root is not None and home is not None
        home.mkdir(parents=True, exist_ok=True)
        if not user_root.exists():
            user_root.mkdir(mode=0o700)
        if user_root.is_symlink() or not _is_within(
            user_root.resolve(), home.resolve()
        ):
            raise PermissionError("User skills root escapes home_dir")
        target = user_root / spec.name
        existing = self._catalog.get(spec.name)
        if not allow_override and (
            existing is not None or target.exists() or target.is_symlink()
        ):
            origin = existing.origin if existing is not None else "on-disk"
            raise ValueError(
                f"Skill '{spec.name}' already exists ({origin}); "
                "pass allow_override=true to replace it."
            )
        if target.is_symlink():
            raise PermissionError(
                f"Refusing to overwrite symlink skill target: {spec.name}"
            )
        if target.exists() and not target.is_dir():
            raise ValueError(
                f"Refusing to overwrite non-directory skill target: {spec.name}"
            )
        backup = payload_dir.parent / "backup"
        had_previous = target.exists()
        if had_previous:
            os.replace(target, backup)
        try:
            os.replace(payload_dir, target)
            if role:
                current = configs.get(spec.name, SkillRoleDelta())
                configs[spec.name] = SkillRoleDelta(
                    enabled=current.enabled | {role},
                    disabled=current.disabled - {role},
                )
                store.write_all(configs)
        except BaseException:
            try:
                if target.is_dir() and not target.is_symlink():
                    _rmtree_no_follow(target)
                elif target.exists() or target.is_symlink():
                    target.unlink(missing_ok=True)
            finally:
                if had_previous and backup.exists():
                    os.replace(backup, target)
            raise
        _fsync_dir(user_root)
        try:
            if backup.is_dir() and not backup.is_symlink():
                _rmtree_no_follow(backup)
            elif backup.exists() or backup.is_symlink():
                backup.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove skill backup for %s", spec.name)
        self._refresh_locked()
        warning = _script_warning(scripts)
        entry = self._catalog.get(spec.name)
        result = (
            entry.to_dict()
            if entry is not None
            else SkillEntry(
                name=spec.name,
                origin="user",
                status="ok",
                path=target,
                description=spec.description,
                enabled_roles=(role,) if role else (),
            ).to_dict()
        )
        result["installed"] = True
        if warning:
            result["risk_warning"] = warning
        return result

    def _prepare_install(
        self, source: str, *, role: str, name: str
    ) -> tuple[Path, bool]:
        if role:
            self._require_role(role)
        if name and not _valid_skill_name(name):
            raise ValueError(f"Invalid skill name hint: {name!r}")
        store = self._require_store()
        store.read_all()
        assert self._home_dir is not None
        self._home_dir.mkdir(parents=True, exist_ok=True)
        cleaned = source.strip()
        if not cleaned or cleaned.startswith("-") or "\x00" in cleaned:
            raise ValueError("Invalid skill source")
        is_url = "://" in cleaned or cleaned.startswith(("git@", "ext::"))
        if not is_url:
            self._resolve_local_source(cleaned)
        stage_root = Path(
            tempfile.mkdtemp(prefix=".skill-stage-", dir=self._home_dir)
        )
        os.chmod(stage_root, 0o700)
        return stage_root, is_url

    def _check_local_dir(self, src_dir: Path, raw: str) -> None:
        resolved_src = src_dir.resolve(strict=True)
        self._check_local_containment(resolved_src, raw)

    def _install_with_lock(
        self,
        *,
        payload_dir: Path,
        spec: SkillSpec,
        scripts: tuple[str, ...],
        role: str,
        allow_override: bool,
    ) -> dict[str, Any]:
        with self._lock:
            return self._install_locked(
                payload_dir=payload_dir,
                spec=spec,
                scripts=scripts,
                role=role,
                allow_override=allow_override,
            )

    async def _stage_source(
        self,
        source: str,
        stage_root: Path,
        is_url: bool,
        name: str,
        cancel: asyncio.Event | None,
    ) -> tuple[Path, SkillSpec, tuple[str, ...]]:
        cleaned = source.strip()
        local_dir = False
        if is_url:
            scan_root = stage_root / "repo"
            await _clone_git_repo(
                cleaned, scan_root, stage_root, cancel=cancel
            )
        else:
            local = await asyncio.to_thread(self._resolve_local_source, cleaned)
            if local.is_file():
                scan_root = stage_root / "unpacked"
                await asyncio.to_thread(_extract_zip_safely, local, scan_root)
            elif local.is_dir():
                scan_root = local
                local_dir = True
            else:
                raise ValueError(f"Unsupported skill source: {cleaned}")
        src_dir = await asyncio.to_thread(_locate_skill_dir, scan_root, name)
        if local_dir:
            await asyncio.to_thread(self._check_local_dir, src_dir, cleaned)
        payload_dir = stage_root / "payload"
        _, scripts = await asyncio.to_thread(
            _stage_payload, src_dir, payload_dir, source_root=scan_root
        )
        spec = await asyncio.to_thread(
            _validate_skill_md, payload_dir / "SKILL.md"
        )
        return payload_dir, spec, scripts

    async def install(
        self,
        source: str,
        *,
        name: str = "",
        role: str = "",
        allow_override: bool = False,
        cancel: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        """Stage, validate, and atomically install a dir, zip, or Git skill."""
        stage_root, is_url = await asyncio.to_thread(
            self._prepare_install, source, role=role, name=name
        )
        try:
            payload_dir, spec, scripts = await self._stage_source(
                source, stage_root, is_url, name, cancel
            )
            return await asyncio.to_thread(
                self._install_with_lock,
                payload_dir=payload_dir,
                spec=spec,
                scripts=scripts,
                role=role,
                allow_override=allow_override,
            )
        finally:
            await asyncio.shield(
                asyncio.to_thread(shutil.rmtree, stage_root, ignore_errors=True)
            )


SKILL_MANAGE_ACTION_SCHEMA = ActionSchema(
    field="action",
    actions={
        "ls": ActionSpec(
            properties={
                "name": {"type": "string", "description": "可选：按技能名过滤"}
            }
        ),
        "install": ActionSpec(
            required=("source",),
            properties={
                "source": {
                    "type": "string",
                    "description": (
                        "工作区目录、附件 zip 文件或 https:// Git 仓库地址"
                    ),
                },
                "name": {
                    "type": "string",
                    "description": "可选：仓库/压缩包内的技能子目录名",
                },
                "role": {
                    "type": "string",
                    "description": "可选：安装后立即为该角色启用",
                },
                "allow_override": {
                    "type": "boolean",
                    "description": "允许覆盖同名内置或用户技能（默认 false）",
                },
            },
        ),
        "enable": ActionSpec(
            required=("name",),
            properties={
                "name": {"type": "string", "description": "要启用的技能名"},
                "role": {
                    "type": "string",
                    "description": "目标角色，默认当前角色",
                },
            },
        ),
        "disable": ActionSpec(
            required=("name",),
            properties={
                "name": {"type": "string", "description": "要禁用的技能名"},
                "role": {
                    "type": "string",
                    "description": "目标角色，默认当前角色",
                },
            },
        ),
        "remove": ActionSpec(
            required=("name",),
            properties={
                "name": {
                    "type": "string",
                    "description": "要删除的用户技能名（内置技能请用 disable）",
                }
            },
        ),
    },
)

SKILL_MANAGE_SPEC = ToolSpec(
    name="skill_manage",
    description="查看、安装、启停或移除技能（用户级目录，下一轮对话生效）",
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["ls", "install", "enable", "disable", "remove"],
                "description": (
                    "ls 查看，install 安装，enable/disable 开关，remove 删除"
                ),
            },
            "name": {"type": "string", "description": "技能名"},
            "role": {"type": "string", "description": "目标角色，默认当前角色"},
            "source": {
                "type": "string",
                "description": "install 来源：目录、zip 或 https:// Git 地址",
            },
            "allow_override": {
                "type": "boolean",
                "description": "install 时允许覆盖同名技能（默认 false）",
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)


def _format_skill_entry(item: Mapping[str, Any]) -> str:
    name = item["name"]
    origin = item["origin"]
    status = item["status"]
    enabled = ",".join(item["enabled_roles"]) or "-"
    defaults = ",".join(item["default_roles"]) or "-"
    requires = ",".join(item["requires_tools"]) or "-"
    desc = item["description"] or "(no description)"
    parts = [
        f"- {name} | origin={origin} | status={status} | roles={enabled} "
        f"| default={defaults} | requires={requires}"
    ]
    if item["error"]:
        parts.append(f"error={item['error']}")
    if item.get("shadow_error"):
        parts.append(f"shadow_error={item['shadow_error']}")
    missing = item.get("missing_tools_by_role") or {}
    if missing:
        rendered = ", ".join(
            f"{role}: [{', '.join(tools)}]" for role, tools in missing.items()
        )
        parts.append(f"missing_tools={rendered}")
    if item["warning"]:
        parts.append(f"WARNING: {item['warning']}")
    parts.append(desc)
    return " | ".join(parts)


def _authorize_skill_action(
    runtime: NikaToolRuntime,
    ctx: ToolContext,
    action: str,
    args: Mapping[str, Any],
) -> tuple[str, Completed | None]:
    ident = runtime.get_identity(ctx.session_id)
    if ident is not None and ident.kind == TaskKind.CONSULT:
        return "", Completed("Consult peer review is read-only", is_error=True)
    caller = str(ident.specialist) if ident is not None else ""
    role = str(args.get("role") or caller).strip()
    if (
        caller
        and caller != SpecialistId.MAIN
        and caller not in runtime._roles.get("skill_manage", frozenset())
    ):
        return "", Completed(
            "Only 'main' may manage specialist skills", is_error=True
        )
    if action in ("install", "remove") and caller != SpecialistId.MAIN:
        return "", Completed(
            f"Only 'main' may {action} skills", is_error=True
        )
    if caller != SpecialistId.MAIN and role != caller:
        return "", Completed(
            "Only 'main' may manage skills for other roles", is_error=True
        )
    return role, None


def register_skill_admin(
    runtime: NikaToolRuntime,
    *,
    admin: SkillAdmin,
    roles: Sequence[str] = ("main",),
) -> None:
    """Register the `skill_manage` tool backed by a shared SkillAdmin."""

    async def _handle(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        action = str(args["action"])
        role, denied = _authorize_skill_action(runtime, ctx, action, args)
        if denied is not None:
            return denied
        name = str(args.get("name") or "").strip()
        try:
            if action == "ls":
                snap = await asyncio.to_thread(admin.snapshot, name)
                lines = [
                    _format_skill_entry(item) for item in snap["skills"]
                ]
                if snap["registry_error"]:
                    lines.insert(
                        0,
                        f"WARNING: skills.toml error: {snap['registry_error']}",
                    )
                if snap["scan_error"]:
                    lines.insert(
                        0, f"WARNING: skills scan error: {snap['scan_error']}"
                    )
                return Completed("\n".join(lines) or "(no skills)")
            if action == "install":
                result = await admin.install(
                    str(args["source"]),
                    name=name,
                    role=role if args.get("role") else "",
                    allow_override=bool(args.get("allow_override", False)),
                    cancel=ctx.cancel,
                )
                msg = (
                    f"Installed skill '{result['name']}' "
                    f"(origin={result['origin']}, "
                    f"roles={result['enabled_roles']}); "
                    "applies from the next turn."
                )
                if result.get("risk_warning"):
                    msg += f"\nWARNING: {result['risk_warning']}"
                return Completed(msg)
            if action in ("enable", "disable"):
                updated = await asyncio.to_thread(
                    admin.set_enabled,
                    name=name,
                    role=role,
                    enabled=(action == "enable"),
                )
                return Completed(
                    f"{action} '{name}' for '{role}' ok "
                    f"(roles={updated['enabled_roles']}); "
                    "applies from the next turn"
                )
            if action == "remove":
                removed = await asyncio.to_thread(admin.remove, name)
                suffix = (
                    "; built-in skill is visible again"
                    if removed["restored_builtin"]
                    else ""
                )
                return Completed(
                    f"Removed user skill '{name}'{suffix}; "
                    "applies from the next turn"
                )
            return Completed(f"Unsupported action: {action}", is_error=True)
        except (ValueError, KeyError, PermissionError) as exc:
            msg = _redact_text(str(exc), admin.home_dir)
            return Completed(msg, is_error=True)
        except OSError as exc:
            logger.warning("skill_manage %s OS error: %s", action, exc)
            detail = exc.strerror or "I/O failure"
            return Completed(f"Skill operation failed: {detail}", is_error=True)

    runtime.register(
        SKILL_MANAGE_SPEC,
        _handle,
        refiner=read_only_refiner(("ls",)),
        roles=roles,
        actions=SKILL_MANAGE_ACTION_SCHEMA,
    )


@dataclass(frozen=True)
class _SkillFileTarget:
    spec: SkillSpec
    directory: Path
    dir_dev: int
    dir_ino: int


def _resolve_skill_target(
    spec: SkillSpec, roots: Sequence[Path]
) -> _SkillFileTarget | None:
    expected_dir = Path(spec.path).parent.resolve()
    inside = any(
        expected_dir != root and _is_within(expected_dir, root)
        for root in roots
    )
    if not inside:
        return None
    cur = expected_dir
    while cur != cur.parent:
        if cur in roots:
            break
        if cur.is_symlink():
            return None
        cur = cur.parent
    try:
        st = expected_dir.stat()
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode):
        return None
    return _SkillFileTarget(
        spec=spec,
        directory=expected_dir,
        dir_dev=st.st_dev,
        dir_ino=st.st_ino,
    )


def _read_skill_fd(directory: Path, dir_dev: int, dir_ino: int) -> str:
    dir_fd = os.open(
        directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    )
    try:
        dst = os.fstat(dir_fd)
        if not stat.S_ISDIR(dst.st_mode):
            raise PermissionError("skill directory is not a directory")
        if (dst.st_dev, dst.st_ino) != (dir_dev, dir_ino):
            raise PermissionError("skill directory changed on disk")
        file_fd = os.open(
            "SKILL.md",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=dir_fd,
        )
    finally:
        os.close(dir_fd)
    try:
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise PermissionError("SKILL.md is not a single-link regular file")
        if st.st_size > MAX_SKILL_MD_BYTES:
            raise ValueError("SKILL.md exceeds 256 KiB")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(file_fd, 65_536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_SKILL_MD_BYTES:
                raise ValueError("SKILL.md exceeds 256 KiB")
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8")
    finally:
        os.close(file_fd)


def safe_skill_view(
    registry: SkillRegistry,
    *,
    allowed_roots: Sequence[Path] = (),
) -> Callable[[Mapping[str, Any], Any], Completed]:
    """Build a skill_view handler that reads via a verified fd on every load."""
    specs = {spec.name: spec for spec in registry.list()}
    if allowed_roots:
        roots = tuple(r.expanduser().resolve() for r in allowed_roots)
    else:
        roots = tuple(
            sorted(
                {
                    Path(spec.path).parent.parent.resolve()
                    for spec in specs.values()
                }
            )
        )
    targets = {
        name: target
        for name, spec in specs.items()
        if (target := _resolve_skill_target(spec, roots)) is not None
    }

    def _handler(arguments: Mapping[str, Any], context: Any) -> Completed:
        del context
        name = arguments.get("name")
        if not isinstance(name, str) or not name.strip():
            return Completed(
                "Skill name must be a nonempty string", is_error=True
            )
        cleaned = name.strip()
        target = targets.get(cleaned)
        if target is None:
            return Completed(
                f"Skill '{cleaned}' was not found or failed containment",
                is_error=True,
            )
        try:
            text = _read_skill_fd(
                target.directory, target.dir_dev, target.dir_ino
            )
            body = _split_skill_body(text)
        except UnicodeDecodeError:
            return Completed(
                f"Refusing to load skill '{cleaned}': invalid UTF-8",
                is_error=True,
            )
        except (PermissionError, ValueError) as exc:
            return Completed(
                f"Refusing to load skill '{cleaned}': {exc}",
                is_error=True,
            )
        except OSError as exc:
            detail = exc.strerror or "I/O error"
            return Completed(
                f"Refusing to load skill '{cleaned}': {detail}",
                is_error=True,
            )
        return Completed(
            body,
            structured={
                "skill": {
                    "name": target.spec.name,
                    "description": target.spec.description,
                    "path": f"{target.directory.name}/SKILL.md",
                    "requires_tools": list(target.spec.requires_tools),
                }
            },
        )

    return _handler
