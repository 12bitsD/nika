"""User-level skill lifecycle, role bindings, and hot-reloadable catalogs.

Spec / Ownership:
- `skill_manage` lets `main` install/remove user skills under
  `<home_dir>/skills/<name>/SKILL.md` and toggle per-role bindings persisted in
  `<home_dir>/skills.toml`; non-main roles may only list or toggle themselves.
- Built-in repo skills remain read-only; a user skill with the same frontmatter
  `name` shadows the built-in in the merged catalog before per-role
  `nextloop.SkillRegistry` construction.
- Boot/reload skips malformed user entries (and malformed `skills.toml`) with
  warnings so the daemon never bricks, while all mutations fail closed when
  `skills.toml` cannot be parsed safely.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import stat
import tempfile
import threading
import tomllib
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from nextloop import (
    Completed,
    SkillError,
    SkillRegistry,
    SkillSpec,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from .contracts import (
    ORCHESTRATION_TOOLS,
    SessionIdentity,
    SpecialistId,
    TaskKind,
)
from .packs import SpecialistPack
from .proc import run_bounded_process
from .tool_actions import ActionSchema, ActionSpec
from .tools import NikaToolRuntime, read_only_refiner
from .workspace import _sanitize_env

SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_ROLE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")

MAX_ZIP_ENTRIES = 200
MAX_ZIP_FILE_BYTES = 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 10 * 1024 * 1024
MAX_SKILL_MD_BYTES = 256 * 1024
GIT_CLONE_TIMEOUT_SECONDS = 30.0

_SKILL_CORE_TOOLS = frozenset({"skill_view", "read_tool_result"})
_ORCHESTRATION_SET = frozenset(ORCHESTRATION_TOOLS)
_SCRIPT_SUFFIXES = frozenset(
    {".sh", ".py", ".js", ".ts", ".bash", ".ps1", ".rb", ".pl"}
)
_SYSTEM_DENIED_ROOTS = (
    Path("/etc"),
    Path("/proc"),
    Path("/dev"),
    Path("/sys"),
    Path("/run"),
    Path("/root/.ssh"),
)
_RESERVED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain"})
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".lan")

logger = logging.getLogger(__name__)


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
    requires_tools: tuple[str, ...] = ()
    missing_tools_by_role: Mapping[str, tuple[str, ...]] = field(
        default_factory=dict
    )
    has_scripts: bool = False
    warning: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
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


@dataclass(frozen=True)
class _ScannedSkill:
    key: str
    origin: str
    path: Path
    spec: SkillSpec | None = None
    has_scripts: bool = False
    scripts: tuple[str, ...] = ()
    error: str = ""


def _valid_skill_name(name: str) -> bool:
    return (
        bool(SKILL_NAME_RE.fullmatch(name))
        and ".." not in name
        and name != ".git"
        and "/" not in name
        and "\\" not in name
    )


def _assert_no_symlink_chain(path: Path) -> None:
    for candidate in (path, *path.parents):
        if candidate.is_symlink():
            raise PermissionError(
                f"Refusing symlink path component: {candidate}"
            )


def _is_within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _assert_no_symlink_below(source_root: Path, target: Path) -> None:
    """Reject any symlink component at or below source_root and escapes."""
    if source_root.is_symlink():
        raise PermissionError(f"Symlink source root denied: {source_root}")
    rel = target.relative_to(source_root)
    cur = source_root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise PermissionError(
                f"Symlink component denied in skill source: {cur}"
            )
    resolved_root = source_root.resolve()
    resolved_target = target.resolve()
    if not _is_within(resolved_target, resolved_root):
        raise PermissionError(
            f"Skill source escapes source root: {target}"
        )


def _existing_or_symlink(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _guarded_candidate(source_root: Path, candidate: Path) -> Path | None:
    """Return candidate when it is a real file with no symlink components."""
    probe = candidate
    while probe != source_root and not _existing_or_symlink(probe):
        probe = probe.parent
    _assert_no_symlink_below(source_root, probe)
    if candidate.is_file():
        _assert_no_symlink_below(source_root, candidate)
        return candidate
    return None


def _script_warning(scripts: Sequence[str]) -> str:
    if not scripts:
        return ""
    shown = ", ".join(scripts[:5])
    more = f" (+{len(scripts) - 5} more)" if len(scripts) > 5 else ""
    return (
        f"Skill contains executable script(s): {shown}{more}. "
        "Nika never auto-executes skill scripts; review them before running."
    )


def _looks_like_script(path: Path, mode: int) -> bool:
    if mode & 0o111 or path.suffix.lower() in _SCRIPT_SUFFIXES:
        return True
    try:
        with path.open("rb") as fp:
            return fp.read(2) == b"#!"
    except OSError:
        return False


def _check_payload_entry(
    path: Path, st: os.stat_result, *, is_dir: bool
) -> None:
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Skill payload contains a symlink: {path.name}")
    if is_dir:
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"Invalid skill directory entry: {path.name}")
        return
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(
            f"Skill payload contains a non-regular file: {path.name}"
        )
    if st.st_nlink > 1:
        raise ValueError(f"Skill payload contains a hardlink: {path.name}")


def _scan_payload_scripts(root: Path) -> tuple[bool, tuple[str, ...]]:
    scripts: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        if (base / ".git").is_symlink():
            raise ValueError("Skill payload contains a symlinked .git")
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        for d in dirnames:
            target = base / d
            _check_payload_entry(target, target.lstat(), is_dir=True)
        for fname in sorted(filenames):
            target = base / fname
            st = target.lstat()
            _check_payload_entry(target, st, is_dir=False)
            if fname != "SKILL.md" and _looks_like_script(target, st.st_mode):
                scripts.append(str(target.relative_to(root)))
    return bool(scripts), tuple(scripts)


def _stage_payload(
    src_dir: Path,
    dst_dir: Path,
    *,
    source_root: Path | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Copy a skill tree into staging while enforcing strict payload hygiene."""
    if src_dir.is_symlink() or not src_dir.is_dir():
        raise PermissionError(f"Skill directory is not a real dir: {src_dir}")
    if source_root is not None:
        _assert_no_symlink_below(source_root, src_dir)
        if not _is_within(src_dir.resolve(), source_root.resolve()):
            raise PermissionError("Skill directory escaped source root")
    entries = 0
    total_bytes = 0
    dst_dir.mkdir(parents=True, exist_ok=False)
    for dirpath, dirnames, filenames in os.walk(src_dir, followlinks=False):
        base = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        rel_base = base.relative_to(src_dir)
        for d in dirnames:
            src_sub = base / d
            _check_payload_entry(src_sub, src_sub.lstat(), is_dir=True)
            (dst_dir / rel_base / d).mkdir(mode=0o755)
        for fname in sorted(filenames):
            entries += 1
            if entries > MAX_ZIP_ENTRIES:
                raise ValueError(
                    f"Skill payload exceeds {MAX_ZIP_ENTRIES} files"
                )
            src_file = base / fname
            st = src_file.lstat()
            _check_payload_entry(src_file, st, is_dir=False)
            if st.st_size > MAX_ZIP_FILE_BYTES:
                raise ValueError(f"Skill file exceeds 1 MiB: {fname}")
            if fname == "SKILL.md" and st.st_size > MAX_SKILL_MD_BYTES:
                raise ValueError("SKILL.md exceeds 256 KiB")
            total_bytes += st.st_size
            if total_bytes > MAX_ZIP_TOTAL_BYTES:
                raise ValueError("Skill payload exceeds 10 MiB uncompressed")
            dst_file = dst_dir / rel_base / fname
            shutil.copyfile(src_file, dst_file)
            mode = 0o755 if st.st_mode & 0o111 else 0o644
            os.chmod(dst_file, mode)
    resolved_dst = dst_dir.resolve()
    for dirpath, dirnames, filenames in os.walk(dst_dir, followlinks=False):
        for item in (*dirnames, *filenames):
            cand = Path(dirpath) / item
            outside = not _is_within(cand.resolve(), resolved_dst)
            if cand.is_symlink() or outside:
                raise ValueError("Staged skill payload escaped staging root")
    return _scan_payload_scripts(dst_dir)


def _validate_skill_md(skill_md: Path) -> SkillSpec:
    if skill_md.is_symlink() or not skill_md.is_file():
        raise ValueError(f"Missing regular SKILL.md: {skill_md}")
    if skill_md.stat().st_size > MAX_SKILL_MD_BYTES:
        raise ValueError("SKILL.md exceeds 256 KiB")
    try:
        skill_md.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("SKILL.md is not valid UTF-8") from exc
    try:
        specs = SkillRegistry([skill_md]).list()
    except SkillError as exc:
        raise ValueError(str(exc)) from exc
    if len(specs) != 1:
        raise ValueError("Expected exactly one SKILL.md specification")
    spec = specs[0]
    if not _valid_skill_name(spec.name):
        raise ValueError(
            f"Invalid skill name {spec.name!r}: must match "
            "^[a-z0-9][a-z0-9_-]{0,62}$ (lowercase, no '..', slashes, or .git)"
        )
    return spec


def _locate_skill_dir(
    root: Path,
    hint: str,
    depth: int = 0,
    *,
    source_root: Path | None = None,
) -> Path:
    base = source_root if source_root is not None else root
    if depth > 4:
        raise ValueError("Skill source directory nesting is too deep")
    _assert_no_symlink_below(base, root)
    if hint and not _valid_skill_name(hint):
        raise ValueError(f"Invalid skill name hint: {hint!r}")
    candidates = [root / "SKILL.md"]
    if hint:
        candidates.extend(
            [root / hint / "SKILL.md", root / "skills" / hint / "SKILL.md"]
        )
    for cand in candidates:
        if _guarded_candidate(base, cand) is not None:
            return cand.parent
    subdirs = sorted(
        d
        for d in root.iterdir()
        if d.is_dir() and not d.is_symlink() and not d.name.startswith(".")
    )
    if len(subdirs) == 1:
        try:
            return _locate_skill_dir(
                subdirs[0], hint, depth + 1, source_root=base
            )
        except ValueError:
            if hint:
                raise
    if not hint:
        nested: list[Path] = []
        for d in subdirs:
            if _guarded_candidate(base, d / "SKILL.md") is not None:
                nested.append(d)
        skills_dir = root / "skills"
        if skills_dir.is_dir() and not skills_dir.is_symlink():
            for d in sorted(skills_dir.iterdir()):
                md = d / "SKILL.md"
                if d.is_symlink() and md.is_file():
                    raise PermissionError(
                        f"Symlinked skill directory denied: {d}"
                    )
                if (
                    d.is_dir()
                    and not d.is_symlink()
                    and _guarded_candidate(base, md) is not None
                ):
                    nested.append(d)
        if len(nested) == 1:
            return nested[0]
        if len(nested) > 1:
            names = ", ".join(sorted(d.name for d in nested))
            raise ValueError(
                f"Multiple skills found ({names}); pass 'name' to select one"
            )
    raise ValueError(
        "No SKILL.md found (expected <source>/SKILL.md, "
        "<source>/<name>/SKILL.md, or <source>/skills/<name>/SKILL.md)"
    )


def _validate_zip_member(info: zipfile.ZipInfo) -> tuple[str, ...]:
    orig = info.orig_filename
    if "\x00" in orig or orig != info.filename:
        raise ValueError(f"NUL byte in zip member path: {orig!r}")
    name = info.filename
    if (
        not name
        or "\x00" in name
        or "\\" in name
        or name.startswith("/")
        or _DRIVE_RE.match(name)
    ):
        raise ValueError(f"Unsafe zip member path: {name!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError(f"Control character in zip member path: {name!r}")
    raw_parts = name.split("/")
    parts = raw_parts[:-1] if name.endswith("/") else raw_parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Path traversal in zip member: {name!r}")
    if ":" in parts[0]:
        raise ValueError(f"Unsafe zip member stream/drive: {name!r}")
    mode = info.external_attr >> 16
    ftype = stat.S_IFMT(mode)
    if stat.S_ISLNK(mode):
        raise ValueError(f"Symlink zip member denied: {name!r}")
    if ftype == stat.S_IFDIR and not info.is_dir():
        raise ValueError(f"Directory/file type mismatch in zip: {name!r}")
    if ftype not in (0, stat.S_IFREG, stat.S_IFDIR):
        raise ValueError(f"Non-regular zip member denied: {name!r}")
    if info.is_dir() and ftype == stat.S_IFREG:
        raise ValueError(f"File/directory type mismatch in zip: {name!r}")
    return tuple(parts)


def _extract_zip_safely(zip_path: Path, dest_dir: Path) -> None:
    """Validate every ZipInfo before writing anything, then stream-extract."""
    try:
        archive = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid zip archive") from exc
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError(f"Zip archive exceeds {MAX_ZIP_ENTRIES} entries")
        total = 0
        seen: set[tuple[str, ...]] = set()
        for info in infos:
            parts = _validate_zip_member(info)
            if parts in seen and not info.is_dir():
                raise ValueError(f"Duplicate zip member: {info.filename!r}")
            seen.add(parts)
            if info.file_size > MAX_ZIP_FILE_BYTES:
                raise ValueError(
                    f"Zip member exceeds 1 MiB: {info.filename!r}"
                )
            if (
                parts[-1] == "SKILL.md"
                and info.file_size > MAX_SKILL_MD_BYTES
            ):
                raise ValueError("SKILL.md exceeds 256 KiB")
            total += info.file_size
            if total > MAX_ZIP_TOTAL_BYTES:
                raise ValueError("Zip archive exceeds 10 MiB uncompressed")
        dest_dir.mkdir(parents=True, exist_ok=True)
        resolved_dest = dest_dir.resolve()
        for info in infos:
            parts = _validate_zip_member(info)
            target = dest_dir.joinpath(*parts)
            if not _is_within(target.resolve(), resolved_dest):
                raise ValueError(f"Zip member escapes staging: {info.filename}")
            if target.resolve() == resolved_dest:
                continue
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            with archive.open(info, "r") as src, target.open("wb") as out:
                while True:
                    chunk = src.read(65_536)
                    if not chunk:
                        break
                    written += len(chunk)
                    cap = (
                        MAX_SKILL_MD_BYTES
                        if parts[-1] == "SKILL.md"
                        else MAX_ZIP_FILE_BYTES
                    )
                    if written > cap or written > info.file_size:
                        raise ValueError(
                            f"Zip member size mismatch: {info.filename!r}"
                        )
                    out.write(chunk)
            mode = info.external_attr >> 16
            os.chmod(target, 0o755 if mode & 0o111 else 0o644)
        for dirpath, dirnames, filenames in os.walk(
            dest_dir, followlinks=False
        ):
            for item in (*dirnames, *filenames):
                cand = Path(dirpath) / item
                if cand.is_symlink() or not _is_within(
                    cand.resolve(), resolved_dest
                ):
                    raise ValueError("Extracted archive escaped staging root")


def _is_ip_literal_host(hostname: str) -> bool:
    cleaned = hostname.strip("[]").rstrip(".")
    if not cleaned:
        return True
    try:
        ipaddress.ip_address(cleaned.split("%", 1)[0])
        return True
    except ValueError:
        pass
    lowered = cleaned.lower()
    if lowered.isdigit() or lowered.startswith("0x"):
        return True
    labels = lowered.split(".")
    numeric_labels = all(
        label.isdigit() or label.startswith("0") for label in labels
    )
    return numeric_labels and all(
        any(ch.isdigit() for ch in label) for label in labels
    )


def _validate_git_url(url: str) -> str:
    """Allow only public https:// Git URLs without credentials or SSRF hosts."""
    if (
        not url
        or url != url.strip()
        or url.startswith("-")
        or url.startswith("ext::")
    ):
        raise ValueError("Unsafe Git URL")
    if "\\" in url or any(
        ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url
    ):
        raise ValueError("Whitespace or control characters denied in Git URL")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"Malformed Git URL: {exc}") from exc
    if parts.scheme.lower() != "https":
        raise ValueError("Only https:// Git URLs are allowed")
    if (
        parts.username is not None
        or parts.password is not None
        or "@" in parts.netloc
    ):
        raise ValueError("Embedded credentials are not allowed in Git URLs")
    if port not in (None, 443):
        raise ValueError("Only default HTTPS port 443 is allowed for Git URLs")
    hostname = (parts.hostname or "").rstrip(".").lower()
    if (
        not hostname
        or "." not in hostname
        or hostname in _RESERVED_HOSTNAMES
        or hostname.endswith(_BLOCKED_HOST_SUFFIXES)
        or _is_ip_literal_host(hostname)
    ):
        raise ValueError(f"Blocked Git host: {hostname or '(empty)'}")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", hostname):
        raise ValueError(f"Invalid Git hostname: {hostname}")
    _assert_public_dns(hostname)
    return url


def _is_non_global_ip(raw_addr: str) -> bool:
    ip = ipaddress.ip_address(raw_addr.split("%", 1)[0])
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None and not mapped.is_global:
        return True
    return (
        not ip.is_global
        or ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def _assert_public_dns(hostname: str) -> None:
    """Resolve hostname and reject loopback/private/link-local/non-global IPs.

    Bounds the wait on DNS; note git performs its own connection-time lookup,
    so this blocks known internal/wildcard-DNS hosts rather than claiming
    complete immunity to time-of-check DNS rebinding.
    """
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = pool.submit(
        socket.getaddrinfo, hostname, 443, 0, socket.SOCK_STREAM
    )
    try:
        infos = future.result(timeout=5.0)
    except concurrent.futures.TimeoutError as exc:
        raise ValueError(f"Timed out resolving Git host: {hostname}") from exc
    except OSError as exc:
        raise ValueError(
            f"Cannot resolve Git host {hostname}: {exc}"
        ) from exc
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if not infos:
        raise ValueError(f"No addresses resolved for Git host: {hostname}")
    for info in infos:
        addr = str(info[4][0])
        if _is_non_global_ip(addr):
            raise ValueError(
                f"Git host {hostname} resolves to a non-public address"
            )


def _build_git_clone_argv(url: str, dest: Path) -> list[str]:
    checked = _validate_git_url(url)
    return [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "protocol.file.allow=never",
        "-c",
        "protocol.ext.allow=never",
        "-c",
        "protocol.ssh.allow=never",
        "-c",
        "protocol.git.allow=never",
        "-c",
        "http.followRedirects=false",
        "-c",
        "submodule.recurse=false",
        "clone",
        "--depth",
        "1",
        "--no-tags",
        "--single-branch",
        "--",
        checked,
        str(dest),
    ]


def _git_clone_env(stage_root: Path) -> dict[str, str]:
    env = _sanitize_env(os.environ)
    for key in ("SSH_AUTH_SOCK", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "/bin/false",
            "SSH_ASKPASS": "/bin/false",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "HOME": str(stage_root),
        }
    )
    return env


def _rmtree_no_follow(root: Path) -> None:
    """Recursively remove a verified directory without following symlinks."""
    if root.is_symlink():
        raise PermissionError(f"Refusing to remove symlink directory: {root}")
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        base = Path(dirpath)
        for fname in filenames:
            (base / fname).unlink(missing_ok=True)
        for d in dirnames:
            sub = base / d
            if sub.is_symlink():
                sub.unlink(missing_ok=True)
            else:
                sub.rmdir()
    root.rmdir()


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
    lines = ["# Managed by Nika skill_manage; applies to new sessions."]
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
                f"skills registry is not a regular file: {self._path}"
            )
        try:
            text = self._path.read_text(encoding="utf-8")
            raw = tomllib.loads(text)
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            raise ValueError(f"Malformed {self._path}: {exc}") from exc
        return _parse_skill_deltas(raw)

    def read_lenient(self) -> tuple[dict[str, SkillRoleDelta], str]:
        try:
            return self.read_all(), ""
        except (ValueError, OSError) as exc:
            logger.warning("Skipping skill role overrides: %s", exc)
            return {}, str(exc)

    def write_all(self, configs: Mapping[str, SkillRoleDelta]) -> None:
        _assert_no_symlink_chain(self._path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        _assert_no_symlink_chain(self._path)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".skills-", suffix=".tmp", dir=self._path.parent
        )
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write(_render_skill_deltas(configs))
                fp.flush()
                os.fsync(fp.fileno())
            _assert_no_symlink_chain(self._path)
            os.replace(tmp_path, self._path)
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
    ) -> None:
        self._repo_root = repo_root.expanduser()
        self._home_dir = home_dir.expanduser() if home_dir is not None else None
        self._store = (
            SkillConfigStore(self._home_dir / "skills.toml")
            if self._home_dir is not None
            else None
        )
        self._workspace_roots = tuple(workspace_roots)
        self._scratch_root = scratch_root
        self._lock = threading.Lock()
        self._packs: dict[Any, SpecialistPack] = {}
        self._runtime = runtime
        self._default_roles: dict[str, frozenset[str]] = {}
        self._catalog: dict[str, SkillEntry] = {}
        self._invalid_shadows: list[SkillEntry] = []
        self._registry_error = ""
        if packs is not None:
            self.bind(packs, runtime=runtime)
            self.refresh()

    @property
    def lock(self) -> threading.Lock:
        return self._lock

    @property
    def home_dir(self) -> Path | None:
        return self._home_dir

    @property
    def user_skills_root(self) -> Path | None:
        return self._home_dir / "skills" if self._home_dir is not None else None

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
        self, *, packs: dict[Any, SpecialistPack], runtime: NikaToolRuntime
    ) -> None:
        """Rebind to post-reload packs and runtime, keeping role defaults."""
        with self._lock:
            self._packs = packs
            self._runtime = runtime

    def _role_names(self) -> tuple[str, ...]:
        return tuple(
            sorted(str(pack.specialist) for pack in self._packs.values())
        )

    def _role_tools(self, role: str, pack: SpecialistPack) -> frozenset[str]:
        allowed = pack.tools
        runtime = self._runtime
        if runtime is None or not runtime.catalog():
            return allowed | _SKILL_CORE_TOOLS
        catalog_names = {spec.name for spec in runtime.catalog()}
        ident = SessionIdentity(
            session_id="skill_admin",
            task_id="skill_admin",
            specialist=role,
            kind=TaskKind.INGRESS,
        )
        effective = runtime.effective_tools(ident, allowed)
        pending_orch = {
            name
            for name in allowed & _ORCHESTRATION_SET
            if name not in catalog_names
        }
        return effective | pending_orch | _SKILL_CORE_TOOLS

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
            _assert_no_symlink_chain(child / "SKILL.md")
            if not _is_within(child.resolve(), user_root.resolve()):
                raise PermissionError("Skill path escapes user skills root")
            if child.resolve() != user_root.resolve() / child.name:
                raise PermissionError(
                    "Skill directory failed containment check"
                )
            spec = _validate_skill_md(child / "SKILL.md")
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
            logger.warning("Skipping invalid user skill %s: %s", child, exc)
            return _ScannedSkill(
                key=child.name, origin="user", path=child, error=str(exc)
            )

    def _scan_user_skills(self) -> tuple[dict[str, _ScannedSkill], str]:
        user_root = self.user_skills_root
        if user_root is None or self._home_dir is None:
            return {}, ""
        if not user_root.exists() and not user_root.is_symlink():
            return {}, ""
        try:
            _assert_no_symlink_chain(user_root)
            if not user_root.is_dir():
                raise ValueError(
                    f"User skills root is not a directory: {user_root}"
                )
        except (ValueError, OSError) as exc:
            logger.warning(
                "Cannot scan user skills root %s: %s", user_root, exc
            )
            return {}, str(exc)
        out: dict[str, _ScannedSkill] = {}
        for child in sorted(user_root.iterdir()):
            if child.name.startswith(".") or child.name.endswith(".tmp"):
                continue
            if child.is_symlink():
                logger.warning("Skipping symlinked user skill: %s", child)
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
    ) -> SkillEntry:
        delta = deltas.get(scanned.key, SkillRoleDelta())
        is_builtin = scanned.origin == "builtin"
        defaults = (
            frozenset(self._default_roles.get(scanned.key, ()))
            if is_builtin
            else frozenset()
        )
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
            requires_tools=required,
            missing_tools_by_role=missing,
            has_scripts=scanned.has_scripts,
            warning=warning,
        )

    def _refresh_locked(self) -> None:
        deltas, registry_error = (
            self._store.read_lenient() if self._store is not None else ({}, "")
        )
        builtins = self._scan_builtins()
        users, scan_error = self._scan_user_skills()
        merged: dict[str, _ScannedSkill] = dict(builtins)
        broken_shadows: list[_ScannedSkill] = []
        for key, scanned in users.items():
            valid = not scanned.error and scanned.spec is not None
            if key in builtins and not valid:
                reason = scanned.error or "Invalid SKILL.md"
                logger.warning(
                    "Ignoring broken user override for %s: %s",
                    key,
                    reason,
                )
                broken_shadows.append(
                    replace(
                        scanned,
                        error=(
                            f"{reason} (invalid user override ignored; "
                            f"built-in '{key}' remains active)"
                        ),
                    )
                )
                continue
            origin = (
                "user(overrides builtin)" if key in builtins else "user"
            )
            merged[key] = replace(scanned, origin=origin)
        role_tools = {
            str(pack.specialist): self._role_tools(str(pack.specialist), pack)
            for pack in self._packs.values()
        }
        self._catalog = {
            key: self._build_entry(scanned, deltas, role_tools)
            for key, scanned in sorted(merged.items())
        }
        self._invalid_shadows = [
            self._build_entry(scanned, deltas, role_tools)
            for scanned in broken_shadows
        ]
        self._registry_error = registry_error or scan_error
        for key, pack in self._packs.items():
            role = str(pack.specialist)
            active_names = tuple(
                name
                for name, entry in self._catalog.items()
                if role in entry.active_roles
            )
            paths = [
                str(self._catalog[name].path / "SKILL.md")
                for name in active_names
            ]
            try:
                registry = (
                    SkillRegistry(
                        paths,
                        available_tools=tuple(sorted(role_tools[role])),
                    )
                    if paths
                    else None
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "Failed to rebuild skill registry for %s; keeping previous",
                    role,
                )
                continue
            self._packs[key] = replace(
                pack, skills=active_names, skill_registry=registry
            )

    def refresh(self) -> None:
        """Rebuild catalog and swap per-role skill registries in place."""
        with self._lock:
            self._refresh_locked()

    def snapshot(self, name: str = "") -> dict[str, Any]:
        with self._lock:
            entries = [*self._catalog.values(), *self._invalid_shadows]
            skills = [entry.to_dict() for entry in entries]
            if name:
                skills = [
                    entry.to_dict() for entry in entries if entry.name == name
                ]
                if not skills:
                    raise KeyError(f"Unknown skill: {name}")
            return {
                "ok": True,
                "registry_error": self._registry_error,
                "roles": list(self._role_names()),
                "skills": skills,
            }

    def _require_store(self) -> SkillConfigStore:
        if self._store is None:
            raise ValueError("User skill home_dir is not configured")
        return self._store

    def _require_role(self, role: str) -> SpecialistPack:
        if not _ROLE_RE.fullmatch(role):
            raise ValueError(f"Invalid role name: {role!r}")
        for pack in self._packs.values():
            if str(pack.specialist) == role:
                return pack
        raise ValueError(f"Unknown role: {role}")

    def set_enabled(
        self, *, name: str, role: str, enabled: bool
    ) -> dict[str, Any]:
        with self._lock:
            store = self._require_store()
            configs = store.read_all()
            self._require_role(role)
            entry = self._catalog.get(name)
            if entry is None:
                raise ValueError(f"Unknown skill: {name}")
            if entry.status != "ok":
                raise ValueError(
                    f"Skill '{name}' is invalid: {entry.error}"
                )
            missing = entry.missing_tools_by_role.get(role, ())
            if enabled and missing:
                raise ValueError(
                    f"Role '{role}' lacks required tool(s) for '{name}': "
                    f"{', '.join(missing)}. Grant them via tool_manage first."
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
            _assert_no_symlink_chain(user_root)
            if target.is_symlink():
                target.unlink()
            elif target.is_dir():
                _assert_no_symlink_chain(target)
                if not _is_within(target.resolve(), user_root.resolve()):
                    raise PermissionError(
                        "Skill path escapes user skills root"
                    )
                _rmtree_no_follow(target)
            else:
                raise ValueError(
                    f"Refusing to remove non-directory at {target}"
                )
            configs.pop(name, None)
            if configs or store.path.exists():
                store.write_all(configs)
            self._refresh_locked()
            restored = (
                name in self._catalog
                and self._catalog[name].origin == "builtin"
            )
            return {"removed": name, "restored_builtin": restored}

    def _resolve_local_source(self, raw: str) -> Path:
        if not raw.strip() or "\x00" in raw:
            raise ValueError("Skill source must be a non-empty path or URL")
        roots = [r.expanduser().resolve() for r in self._workspace_roots]
        if self._scratch_root is not None:
            roots.append(self._scratch_root.expanduser().resolve())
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
        roots = [r.expanduser().resolve() for r in self._workspace_roots]
        if self._scratch_root is not None:
            roots.append(self._scratch_root.expanduser().resolve())
        if not roots or not any(_is_within(resolved, r) for r in roots):
            raise PermissionError(
                "Local skill source must resolve inside workspace.roots "
                "or scratch_root"
            )
        denied = [self._repo_root.resolve(), *_SYSTEM_DENIED_ROOTS]
        if self._home_dir is not None:
            home = self._home_dir.resolve()
            denied.append(home / "skills")
            scratch = (
                self._scratch_root.expanduser().resolve()
                if self._scratch_root is not None
                else None
            )
            in_scratch = (
                scratch is not None
                and scratch != home
                and _is_within(resolved, scratch)
            )
            if _is_within(resolved, home) and not in_scratch:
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
        existing = self._catalog.get(spec.name)
        if existing is not None and not allow_override:
            raise ValueError(
                f"Skill '{spec.name}' already exists ({existing.origin}); "
                "pass allow_override=true to replace it."
            )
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
        _assert_no_symlink_chain(home)
        home.mkdir(parents=True, exist_ok=True)
        if not user_root.exists():
            user_root.mkdir(mode=0o700)
        _assert_no_symlink_chain(user_root)
        if not _is_within(user_root.resolve(), home.resolve()):
            raise PermissionError("User skills root escapes home_dir")
        target = user_root / spec.name
        if target.is_symlink():
            raise PermissionError(f"Refusing to overwrite symlink: {target}")
        if target.exists() and not target.is_dir():
            raise ValueError(
                f"Refusing to overwrite non-directory skill target: {target}"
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
            if target.is_dir() and not target.is_symlink():
                _rmtree_no_follow(target)
            elif target.exists() or target.is_symlink():
                target.unlink(missing_ok=True)
            if had_previous and backup.exists():
                os.replace(backup, target)
            raise
        try:
            if backup.is_dir() and not backup.is_symlink():
                _rmtree_no_follow(backup)
            elif backup.exists() or backup.is_symlink():
                backup.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove skill backup %s", backup)
        self._refresh_locked()
        warning = _script_warning(scripts)
        result = self._catalog[spec.name].to_dict()
        result["installed"] = True
        if warning:
            result["risk_warning"] = warning
        return result

    def _require_home_for_write(self) -> Path:
        store = self._require_store()
        store.read_all()
        assert self._home_dir is not None
        _assert_no_symlink_chain(self._home_dir)
        self._home_dir.mkdir(parents=True, exist_ok=True)
        _assert_no_symlink_chain(self._home_dir)
        return self._home_dir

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
        if role:
            self._require_role(role)
        if name and not _valid_skill_name(name):
            raise ValueError(f"Invalid skill name hint: {name!r}")
        home = self._require_home_for_write()
        cleaned = source.strip()
        if not cleaned or cleaned.startswith("-") or "\x00" in cleaned:
            raise ValueError("Invalid skill source")
        is_url = "://" in cleaned or cleaned.startswith(("git@", "ext::"))
        if not is_url:
            self._resolve_local_source(cleaned)
        stage_root = Path(tempfile.mkdtemp(prefix=".skill-stage-", dir=home))
        os.chmod(stage_root, 0o700)
        try:
            if is_url:
                repo_dest = stage_root / "repo"
                argv = _build_git_clone_argv(cleaned, repo_dest)
                proc = await run_bounded_process(
                    argv,
                    cwd=stage_root,
                    env=_git_clone_env(stage_root),
                    max_seconds=GIT_CLONE_TIMEOUT_SECONDS,
                    cancel=cancel,
                )
                if proc.cancelled:
                    raise ValueError("Git clone cancelled")
                if proc.timed_out:
                    raise ValueError("Git clone timed out after 30s")
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout).strip()[:400]
                    raise ValueError(f"Git clone failed: {detail}")
                shutil.rmtree(repo_dest / ".git", ignore_errors=True)
                scan_root = repo_dest
                src_dir = await asyncio.to_thread(
                    _locate_skill_dir, scan_root, name
                )
            else:
                local = self._resolve_local_source(cleaned)
                if local.is_file():
                    unpacked = stage_root / "unpacked"
                    await asyncio.to_thread(
                        _extract_zip_safely, local, unpacked
                    )
                    scan_root = unpacked
                    src_dir = await asyncio.to_thread(
                        _locate_skill_dir, scan_root, name
                    )
                elif local.is_dir():
                    scan_root = local
                    src_dir = await asyncio.to_thread(
                        _locate_skill_dir, scan_root, name
                    )
                    self._check_local_containment(
                        src_dir.resolve(strict=True), cleaned
                    )
                else:
                    raise ValueError(f"Unsupported skill source: {cleaned}")
            payload_dir = stage_root / "payload"
            _, scripts = await asyncio.to_thread(
                _stage_payload, src_dir, payload_dir, source_root=scan_root
            )
            spec = await asyncio.to_thread(
                _validate_skill_md, payload_dir / "SKILL.md"
            )
            with self._lock:
                return self._install_locked(
                    payload_dir=payload_dir,
                    spec=spec,
                    scripts=scripts,
                    role=role,
                    allow_override=allow_override,
                )
        finally:
            shutil.rmtree(stage_root, ignore_errors=True)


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
                        "工作区目录、zip 文件或 https:// Git 仓库地址"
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
    description="查看、安装、启停或移除技能（用户级目录，立即对新会话生效）",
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
                snap = admin.snapshot(name)
                lines = [
                    _format_skill_entry(item) for item in snap["skills"]
                ]
                if snap["registry_error"]:
                    lines.insert(
                        0,
                        f"WARNING: skills.toml error: {snap['registry_error']}",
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
                    "applies to new sessions."
                )
                if result.get("risk_warning"):
                    msg += f"\nWARNING: {result['risk_warning']}"
                return Completed(msg)
            if action in ("enable", "disable"):
                updated = admin.set_enabled(
                    name=name, role=role, enabled=(action == "enable")
                )
                return Completed(
                    f"{action} '{name}' for '{role}' ok "
                    f"(roles={updated['enabled_roles']}); "
                    "applies to new sessions"
                )
            if action == "remove":
                removed = admin.remove(name)
                suffix = (
                    "; built-in skill is visible again"
                    if removed["restored_builtin"]
                    else ""
                )
                return Completed(
                    f"Removed user skill '{name}'{suffix}; "
                    "applies to new sessions"
                )
            return Completed(f"Unsupported action: {action}", is_error=True)
        except (ValueError, KeyError, PermissionError, OSError) as exc:
            return Completed(str(exc), is_error=True)

    runtime.register(
        SKILL_MANAGE_SPEC,
        _handle,
        refiner=read_only_refiner(("ls",)),
        roles=roles,
        actions=SKILL_MANAGE_ACTION_SCHEMA,
    )


def safe_skill_view(
    registry: SkillRegistry,
    *,
    allowed_roots: Sequence[Path] = (),
) -> Callable[[Mapping[str, Any], Any], Completed]:
    """Build a skill_view handler that re-verifies path safety on every load."""
    specs = {spec.name: spec for spec in registry.list()}
    if allowed_roots:
        roots = tuple(r.expanduser().resolve() for r in allowed_roots)
    else:
        roots = tuple(
            sorted(
                {Path(spec.path).parent.parent for spec in specs.values()}
            )
        )

    def _handler(arguments: Mapping[str, Any], context: Any) -> Completed:
        del context
        name = arguments.get("name")
        if not isinstance(name, str) or not name.strip():
            return Completed(
                "Skill name must be a nonempty string", is_error=True
            )
        cleaned = name.strip()
        spec = specs.get(cleaned)
        if spec is None:
            return Completed(
                f"Skill '{cleaned}' was not found", is_error=True
            )
        expected = Path(spec.path)
        try:
            _assert_no_symlink_chain(expected)
            resolved = expected.resolve(strict=True)
            st = expected.lstat()
        except (PermissionError, OSError, RuntimeError) as exc:
            return Completed(
                f"Refusing to load skill '{cleaned}': {exc}", is_error=True
            )
        inside = any(
            resolved != root and _is_within(resolved, root) for root in roots
        )
        if (
            resolved != expected
            or not inside
            or not stat.S_ISREG(st.st_mode)
            or st.st_nlink != 1
        ):
            return Completed(
                f"Refusing to load skill '{cleaned}': "
                "skill path failed containment check",
                is_error=True,
            )
        try:
            document = registry.load(cleaned)
        except SkillError as exc:
            return Completed(str(exc), is_error=True)
        return Completed(
            document.body,
            structured={
                "skill": {
                    "name": document.spec.name,
                    "description": document.spec.description,
                    "path": document.spec.path,
                    "requires_tools": list(document.spec.requires_tools),
                }
            },
        )

    return _handler
