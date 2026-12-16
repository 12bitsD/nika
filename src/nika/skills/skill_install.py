"""Skill source validation, safe archive staging, and DNS-pinned Git clones."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import errno
import ipaddress
import lzma
import os
import re
import shutil
import socket
import stat
import zipfile
import zlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from nextloop import SkillError, SkillRegistry, SkillSpec

from nika.proc import run_bounded_process
from nika.workspace.workspace import _sanitize_env

SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
MAX_ZIP_ENTRIES = 200
MAX_ZIP_FILE_BYTES = 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 10 * 1024 * 1024
MAX_SKILL_MD_BYTES = 256 * 1024
GIT_CLONE_TIMEOUT_SECONDS = 30.0
DNS_TIMEOUT_SECONDS = 5.0
MAX_SKILL_DEPTH = 16
MAX_GIT_PROXY_BYTES = 64 * 1024 * 1024

_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_STAGE_PATH_RE = re.compile(r"[^\s:'\"]*\.skill-stage-[^\s:'\"/]*")
_SCRIPT_SUFFIXES = frozenset(
    {".sh", ".py", ".js", ".ts", ".bash", ".ps1", ".rb", ".pl"}
)
_RESERVED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain"})
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".lan")
_GIT_ENV_DENYLIST = (
    "SSH_AUTH_SOCK",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_PROXY_COMMAND",
    "GIT_SSH_COMMAND",
    "GIT_SSH",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)


class _SkillNotFoundError(ValueError):
    """No SKILL.md at the current candidate level (search may continue)."""


class _TransferLimitExceeded(OSError):
    """Relayed bytes exceeded MAX_GIT_PROXY_BYTES."""


def _reject_dot_git(names: Sequence[str]) -> None:
    if ".git" in names:
        raise ValueError("Skill payload contains a forbidden .git entry")


def _valid_skill_name(name: str) -> bool:
    return (
        bool(SKILL_NAME_RE.fullmatch(name))
        and ".." not in name
        and name != ".git"
        and "/" not in name
        and "\\" not in name
    )


def _is_within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _redact_text(text: str, *roots: Path | None) -> str:
    out = _STAGE_PATH_RE.sub("<staging>", text)
    for root in roots:
        if root is None:
            continue
        raw = str(root)
        if raw and raw != "/":
            out = out.replace(raw, f"<{root.name or 'root'}>")
    return out


def _assert_no_symlink_below(source_root: Path, target: Path) -> None:
    """Reject any symlink component at or below source_root and escapes."""
    if source_root.is_symlink():
        raise PermissionError("Symlink source root denied")
    rel = target.relative_to(source_root)
    cur = source_root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise PermissionError(
                f"Symlink component denied in skill source: {part}"
            )
    resolved_root = source_root.resolve()
    resolved_target = target.resolve()
    if not _is_within(resolved_target, resolved_root):
        raise PermissionError("Skill source escapes source root")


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
    name: str, st: os.stat_result, *, is_dir: bool
) -> None:
    if name == ".git":
        raise ValueError("Skill payload contains a forbidden .git entry")
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Skill payload contains a symlink: {name}")
    if is_dir:
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"Invalid skill directory entry: {name}")
        return
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Skill payload contains a non-regular file: {name}")
    if st.st_nlink > 1:
        raise ValueError(f"Skill payload contains a hardlink: {name}")


def _scan_payload_scripts(root: Path) -> tuple[bool, tuple[str, ...]]:
    scripts: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        _reject_dot_git(dirnames)
        _reject_dot_git(filenames)
        dirnames.sort()
        for d in dirnames:
            target = base / d
            _check_payload_entry(d, target.lstat(), is_dir=True)
        for fname in sorted(filenames):
            target = base / fname
            st = target.lstat()
            _check_payload_entry(fname, st, is_dir=False)
            if fname != "SKILL.md" and _looks_like_script(target, st.st_mode):
                scripts.append(str(target.relative_to(root)))
    return bool(scripts), tuple(scripts)


def _copy_regular_file_nofollow(src_file: Path, dst_file: Path) -> int:
    """Copy a regular file without following a last-minute symlink swap."""
    try:
        src_fd = os.open(
            src_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PermissionError(
                f"Skill payload contains a symlink: {src_file.name}"
            ) from exc
        raise
    try:
        st = os.fstat(src_fd)
        _check_payload_entry(src_file.name, st, is_dir=False)
        if st.st_size > MAX_ZIP_FILE_BYTES:
            raise ValueError(f"Skill file exceeds 1 MiB: {src_file.name}")
        with dst_file.open("wb") as out:
            written = 0
            while True:
                chunk = os.read(src_fd, 65_536)
                if not chunk:
                    break
                written += len(chunk)
                if written > st.st_size or written > MAX_ZIP_FILE_BYTES:
                    raise ValueError(
                        f"Skill file changed while reading: {src_file.name}"
                    )
                out.write(chunk)
        mode = 0o755 if st.st_mode & 0o111 else 0o644
        os.chmod(dst_file, mode)
        return written
    finally:
        os.close(src_fd)


def _stage_payload(
    src_dir: Path,
    dst_dir: Path,
    *,
    source_root: Path | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Copy a skill tree into staging while enforcing strict payload hygiene."""
    if src_dir.is_symlink() or not src_dir.is_dir():
        raise PermissionError("Skill directory is not a real directory")
    if source_root is not None:
        _assert_no_symlink_below(source_root, src_dir)
        if not _is_within(src_dir.resolve(), source_root.resolve()):
            raise PermissionError("Skill directory escaped source root")
    entries = 0
    total_bytes = 0
    dst_dir.mkdir(parents=True, exist_ok=False)
    for dirpath, dirnames, filenames in os.walk(src_dir, followlinks=False):
        base = Path(dirpath)
        rel_base = base.relative_to(src_dir)
        if len(rel_base.parts) > MAX_SKILL_DEPTH:
            raise ValueError(
                f"Skill payload exceeds {MAX_SKILL_DEPTH} directory levels"
            )
        _reject_dot_git(dirnames)
        _reject_dot_git(filenames)
        dirnames.sort()
        for d in dirnames:
            entries += 1
            if entries > MAX_ZIP_ENTRIES:
                raise ValueError(
                    f"Skill payload exceeds {MAX_ZIP_ENTRIES} entries"
                )
            src_sub = base / d
            _check_payload_entry(d, src_sub.lstat(), is_dir=True)
            (dst_dir / rel_base / d).mkdir(mode=0o755)
        for fname in sorted(filenames):
            entries += 1
            if entries > MAX_ZIP_ENTRIES:
                raise ValueError(
                    f"Skill payload exceeds {MAX_ZIP_ENTRIES} entries"
                )
            src_file = base / fname
            _check_payload_entry(fname, src_file.lstat(), is_dir=False)
            dst_file = dst_dir / rel_base / fname
            written = _copy_regular_file_nofollow(src_file, dst_file)
            if fname == "SKILL.md" and written > MAX_SKILL_MD_BYTES:
                raise ValueError("SKILL.md exceeds 256 KiB")
            total_bytes += written
            if total_bytes > MAX_ZIP_TOTAL_BYTES:
                raise ValueError("Skill payload exceeds 10 MiB uncompressed")
    resolved_dst = dst_dir.resolve()
    for dirpath, dirnames, filenames in os.walk(dst_dir, followlinks=False):
        for item in (*dirnames, *filenames):
            cand = Path(dirpath) / item
            outside = not _is_within(cand.resolve(), resolved_dst)
            if cand.is_symlink() or outside:
                raise ValueError("Staged skill payload escaped staging root")
    return _scan_payload_scripts(dst_dir)


def _split_skill_body(text: str) -> str:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("SKILL.md: expected frontmatter starting with ---")
    for index in range(1, min(len(lines), 103)):
        if lines[index].strip() == "---":
            return "\n".join(lines[index + 1 :]).lstrip("\n")
    raise ValueError("SKILL.md: frontmatter is not closed with ---")


def _validate_skill_md(skill_md: Path) -> SkillSpec:
    if skill_md.is_symlink() or not skill_md.is_file():
        raise ValueError(f"Missing regular SKILL.md in {skill_md.parent.name}/")
    if skill_md.stat().st_size > MAX_SKILL_MD_BYTES:
        raise ValueError("SKILL.md exceeds 256 KiB")
    try:
        skill_md.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("SKILL.md is not valid UTF-8") from exc
    try:
        specs = SkillRegistry([skill_md]).list()
    except SkillError as exc:
        msg = str(exc).replace(f"{skill_md}: ", "SKILL.md: ")
        raise ValueError(msg) from exc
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
        except _SkillNotFoundError:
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
                        f"Symlinked skill directory denied: {d.name}"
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
    raise _SkillNotFoundError(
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
    if ".git" in parts:
        raise ValueError(f"Forbidden .git entry in zip: {name!r}")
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


def _check_zip_prefix_conflict(
    parts: tuple[str, ...],
    *,
    is_dir: bool,
    files: set[tuple[str, ...]],
    dirs: set[tuple[str, ...]],
    raw_name: str,
) -> None:
    for idx in range(1, len(parts)):
        if parts[:idx] in files:
            raise ValueError(f"Conflicting zip member paths: {raw_name!r}")
        dirs.add(parts[:idx])
    if not is_dir and parts in dirs:
        raise ValueError(f"Conflicting zip member paths: {raw_name!r}")
    if is_dir and parts in files:
        raise ValueError(f"Conflicting zip member paths: {raw_name!r}")
    (dirs if is_dir else files).add(parts)


def _extract_zip_safely(zip_path: Path, dest_dir: Path) -> None:
    """Validate every ZipInfo before writing anything, then stream-extract."""
    try:
        _extract_zip_inner(zip_path, dest_dir)
    except (
        NotImplementedError,
        RuntimeError,
        zlib.error,
        zipfile.BadZipFile,
        lzma.LZMAError,
        EOFError,
    ) as exc:
        raise ValueError(f"Cannot extract zip archive: {exc}") from exc


def _extract_zip_inner(zip_path: Path, dest_dir: Path) -> None:
    with zipfile.ZipFile(zip_path) as archive:
        infos = archive.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError(f"Zip archive exceeds {MAX_ZIP_ENTRIES} entries")
        total = 0
        seen: set[tuple[str, ...]] = set()
        files_seen: set[tuple[str, ...]] = set()
        dirs_seen: set[tuple[str, ...]] = set()
        validated: list[tuple[zipfile.ZipInfo, tuple[str, ...]]] = []
        for info in infos:
            parts = _validate_zip_member(info)
            if parts in seen:
                raise ValueError(f"Duplicate zip member: {info.filename!r}")
            seen.add(parts)
            if len(parts) > MAX_SKILL_DEPTH + 1:
                raise ValueError(
                    f"Zip member exceeds {MAX_SKILL_DEPTH} directory levels"
                )
            _check_zip_prefix_conflict(
                parts,
                is_dir=info.is_dir(),
                files=files_seen,
                dirs=dirs_seen,
                raw_name=info.filename,
            )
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
            validated.append((info, parts))
        dest_dir.mkdir(parents=True, exist_ok=True)
        resolved_dest = dest_dir.resolve()
        extracted_total = 0
        for info, parts in validated:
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
            cap = (
                MAX_SKILL_MD_BYTES
                if parts[-1] == "SKILL.md"
                else MAX_ZIP_FILE_BYTES
            )
            with archive.open(info, "r") as src, target.open("wb") as out:
                while True:
                    chunk = src.read(65_536)
                    if not chunk:
                        break
                    written += len(chunk)
                    extracted_total += len(chunk)
                    if written > cap or written > info.file_size:
                        raise ValueError(
                            f"Zip member size mismatch: {info.filename!r}"
                        )
                    if extracted_total > MAX_ZIP_TOTAL_BYTES:
                        raise ValueError(
                            "Zip archive exceeds 10 MiB uncompressed"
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


def _git_hostname(url: str) -> str:
    return (urlsplit(url).hostname or "").rstrip(".").lower()


def _validate_git_url_syntax(url: str) -> str:
    """Allow only public https:// Git URLs without credentials or IP hosts."""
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
    hostname = _git_hostname(url)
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


def _pick_public_ip(hostname: str, infos: Sequence[Any]) -> str:
    if not infos:
        raise ValueError(f"No addresses resolved for Git host: {hostname}")
    addrs = [str(info[4][0]) for info in infos]
    for addr in addrs:
        if _is_non_global_ip(addr):
            raise ValueError(
                f"Git host {hostname} resolves to a non-public address"
            )
    ipv4 = [a for a in addrs if ":" not in a]
    return ipv4[0] if ipv4 else addrs[0]


async def _resolve_public_git_ip(hostname: str) -> str:
    """Resolve hostname on the event loop executor and require global IPs."""
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM),
            timeout=DNS_TIMEOUT_SECONDS,
        )
    except TimeoutError as exc:
        raise ValueError(f"Timed out resolving Git host: {hostname}") from exc
    except OSError as exc:
        raise ValueError(f"Cannot resolve Git host {hostname}") from exc
    return _pick_public_ip(hostname, infos)


def _assert_public_dns(hostname: str) -> None:
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = pool.submit(
        socket.getaddrinfo, hostname, 443, 0, socket.SOCK_STREAM
    )
    try:
        infos = future.result(timeout=DNS_TIMEOUT_SECONDS)
    except concurrent.futures.TimeoutError as exc:
        raise ValueError(f"Timed out resolving Git host: {hostname}") from exc
    except OSError as exc:
        raise ValueError(f"Cannot resolve Git host {hostname}") from exc
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    _pick_public_ip(hostname, infos)


def _validate_git_url(url: str) -> str:
    checked = _validate_git_url_syntax(url)
    _assert_public_dns(_git_hostname(checked))
    return checked


class _PinnedConnectProxy:
    """Loopback CONNECT proxy dialing only a pre-validated IP (no DNS)."""

    def __init__(
        self,
        hostname: str,
        ip: str,
        port: int = 443,
        *,
        dial_port: int | None = None,
    ) -> None:
        self._hostname = hostname
        self._ip = ip
        self._target_port = port
        self._dial_port = dial_port if dial_port is not None else port
        self._server: asyncio.Server | None = None
        self._clients: set[asyncio.Task[None]] = set()
        self._writers: set[asyncio.StreamWriter] = set()
        self._bytes_relayed = 0
        self.limit_exceeded = False
        self.port = 0

    async def __aenter__(self) -> _PinnedConnectProxy:
        self._server = await asyncio.start_server(
            self._on_client, host="127.0.0.1", port=0, limit=16_384
        )
        sock = self._server.sockets[0]
        self.port = int(sock.getsockname()[1])
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._server is not None:
            self._server.close()
        for writer in tuple(self._writers):
            with contextlib.suppress(OSError):
                writer.close()
        clients = tuple(self._clients)
        for task in clients:
            task.cancel()
        if clients:
            with contextlib.suppress(TimeoutError):
                await asyncio.shield(
                    asyncio.wait_for(
                        asyncio.gather(*clients, return_exceptions=True),
                        timeout=2.0,
                    )
                )
        if self._server is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.shield(
                    asyncio.wait_for(self._server.wait_closed(), timeout=2.0)
                )

    async def _dial_pinned(
        self,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        family = socket.AF_INET6 if ":" in self._ip else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setblocking(False)
        try:
            loop = asyncio.get_running_loop()
            await asyncio.wait_for(
                loop.sock_connect(sock, (self._ip, self._dial_port)),
                timeout=15.0,
            )
            return await asyncio.open_connection(sock=sock)
        except BaseException:
            sock.close()
            raise

    async def _pipe(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while True:
                chunk = await reader.read(65_536)
                if not chunk:
                    break
                self._bytes_relayed += len(chunk)
                if self._bytes_relayed > MAX_GIT_PROXY_BYTES:
                    self.limit_exceeded = True
                    raise _TransferLimitExceeded("Git transfer exceeded 64 MiB")
                writer.write(chunk)
                await writer.drain()
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                if writer.can_write_eof():
                    writer.write_eof()

    async def _on_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._clients.add(task)
        self._writers.add(writer)
        upstream: asyncio.StreamWriter | None = None
        try:
            head = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"), timeout=10.0
            )
            parts = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
            expected = f"{self._hostname}:{self._target_port}".lower()
            if (
                len(parts) != 3
                or parts[0] != "CONNECT"
                or parts[1].lower() != expected
            ):
                writer.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                await writer.drain()
                return
            up_reader, upstream = await self._dial_pinned()
            self._writers.add(upstream)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await asyncio.gather(
                self._pipe(reader, upstream),
                self._pipe(up_reader, writer),
            )
        except (
            OSError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            TimeoutError,
            asyncio.CancelledError,
        ):
            pass
        finally:
            if upstream is not None:
                self._writers.discard(upstream)
                with contextlib.suppress(OSError):
                    upstream.close()
            self._writers.discard(writer)
            with contextlib.suppress(OSError):
                writer.close()
            if task is not None:
                self._clients.discard(task)


def _build_git_clone_argv(url: str, dest: Path) -> list[str]:
    checked = _validate_git_url_syntax(url)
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


def _git_clone_env(
    stage_root: Path, *, proxy_port: int | None = None
) -> dict[str, str]:
    env = _sanitize_env(os.environ)
    for key in _GIT_ENV_DENYLIST:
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
    if proxy_port is not None:
        proxy = f"http://127.0.0.1:{proxy_port}"
        env["HTTPS_PROXY"] = proxy
        env["https_proxy"] = proxy
    return env


async def _clone_git_repo(
    url: str,
    dest: Path,
    stage_root: Path,
    *,
    cancel: asyncio.Event | None = None,
) -> None:
    checked = _validate_git_url_syntax(url)
    ip = await _resolve_public_git_ip(_git_hostname(checked))
    async with _PinnedConnectProxy(_git_hostname(checked), ip) as proxy:
        argv = _build_git_clone_argv(checked, dest)
        env = _git_clone_env(stage_root, proxy_port=proxy.port)
        proc = await run_bounded_process(
            argv,
            cwd=stage_root,
            env=env,
            max_seconds=GIT_CLONE_TIMEOUT_SECONDS,
            cancel=cancel,
        )
    if proc.cancelled:
        raise ValueError("Git clone cancelled")
    if proc.timed_out:
        raise ValueError("Git clone timed out after 30s")
    if proxy.limit_exceeded:
        raise ValueError("Git clone exceeded 64 MiB transfer limit")
    if proc.returncode != 0:
        detail = _redact_text(
            (proc.stderr or proc.stdout).strip()[:400], stage_root
        )
        raise ValueError(f"Git clone failed: {detail}")
    shutil.rmtree(dest / ".git", ignore_errors=True)


def _rmtree_no_follow(root: Path) -> None:
    """Recursively remove a verified directory without following symlinks."""
    if root.is_symlink():
        raise PermissionError("Refusing to remove symlink directory")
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
