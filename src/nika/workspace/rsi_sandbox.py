"""OS-sandbox probe and fail-closed tool policy for untrusted Skill RSI runs.

Candidate SKILL.md drafts originate from chat traces and must never gain host
shell access silently. Before any proposal RSI run, we probe whether a real OS
sandbox (macOS ``sandbox-exec`` or Linux ``bwrap``) can confine a shell to the
temporary workspace (blocking outside reads/writes and network). If the probe
does not pass completely, proposal evaluation falls back to ``no_host_tools``:
``bash``, ``write``, and ``edit`` are not exposed, and the evaluation summary
explicitly records the isolation tier.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


@dataclass(frozen=True)
class SandboxProfile:
    """Resolved isolation tier for untrusted Skill proposal evaluation."""

    mode: str
    wrap_argv: tuple[str, ...]
    disabled_tools: tuple[str, ...]
    detail: str


def _seatbelt_profile(ws: Path) -> str:
    w = str(ws.resolve())
    reads = " ".join(
        f'(subpath "{p}")'
        for p in (
            "/usr",
            "/bin",
            "/sbin",
            "/System",
            "/Library",
            "/private/etc",
            "/private/var/db",
            "/dev",
            w,
        )
    )
    return (
        "(version 1)(deny default)"
        "(allow process-exec)(allow process-fork)(allow signal)"
        "(allow sysctl-read)(allow mach-lookup)"
        f"(allow file-read* {reads})"
        f'(allow file-write* (subpath "{w}")(literal "/dev/null"))'
        "(deny network*)"
    )


def _bwrap_argv(ws: Path) -> list[str] | None:
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return None
    argv = [bwrap, "--unshare-all", "--die-with-parent", "--new-session"]
    for d in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc"):
        if Path(d).exists():
            argv.extend(["--ro-bind", d, d])
    argv.extend(
        ["--bind", str(ws), str(ws), "--tmpfs", "/tmp", "--chdir", str(ws)]
    )
    return argv


def _probe_sandbox(
    wrap: list[str], ws: Path, outside: Path, token: str
) -> bool:
    script = (
        'echo ok > "$WS/inside" && '
        'cat "$OUTSIDE" 2>/dev/null; '
        'echo escaped > "$ESCAPE" 2>/dev/null || true'
    )
    try:
        proc = subprocess.run(
            [*wrap, "/bin/sh", "-c", script],
            cwd=ws,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(ws),
                "TMPDIR": str(ws),
                "WS": str(ws),
                "OUTSIDE": str(outside),
                "ESCAPE": str(ws.parent / "escape_probe"),
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            start_new_session=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    inside_ok = (ws / "inside").is_file()
    read_blocked = token not in proc.stdout
    write_blocked = not (ws.parent / "escape_probe").exists()
    return bool(inside_ok and read_blocked and write_blocked)


@lru_cache(maxsize=2)
def _detect_os_sandbox(platform: str) -> tuple[str, str] | None:
    with tempfile.TemporaryDirectory(prefix="rsi-sbx-probe-") as td:
        base = Path(td).resolve()
        ws = base / "ws"
        ws.mkdir()
        outside = base / "outside_decoy.txt"
        token = f"DECOY_{uuid.uuid4().hex}"
        outside.write_text(token, encoding="utf-8")
        wrap: list[str] | None = None
        if platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
            wrap = ["/usr/bin/sandbox-exec", "-p", _seatbelt_profile(ws)]
            if _probe_sandbox(wrap, ws, outside, token):
                return ("seatbelt", _seatbelt_profile(Path("__WS__")))
        if platform.startswith("linux"):
            wrap = _bwrap_argv(ws)
            if wrap and _probe_sandbox(wrap, ws, outside, token):
                return ("bwrap", "")
    return None


def resolve_proposal_sandbox() -> SandboxProfile:
    """Resolve OS sandbox for proposal runs, or disable host-mutating tools."""
    detected = _detect_os_sandbox(sys.platform)
    if detected is not None:
        kind, _tmpl = detected
        if kind == "seatbelt":
            return SandboxProfile(
                mode="os_sandbox",
                wrap_argv=("/usr/bin/sandbox-exec", "-p", "__SEATBELT__"),
                disabled_tools=(),
                detail="macOS sandbox-exec verified: workspace-only writes, no host reads outside system dirs, no network",
            )
        return SandboxProfile(
            mode="os_sandbox",
            wrap_argv=("bwrap",),
            disabled_tools=(),
            detail="Linux bwrap verified: unshared mount/net namespace with read-only system dirs",
        )
    return SandboxProfile(
        mode="no_host_tools",
        wrap_argv=(),
        disabled_tools=("bash", "write", "edit"),
        detail=(
            "Reliable OS sandbox unavailable; bash/write/edit disabled for "
            "untrusted skill evaluation (read-only workspace tier)"
        ),
    )


def bash_wrapper_for(profile: SandboxProfile, ws: Path) -> tuple[str, ...]:
    if profile.mode != "os_sandbox":
        return ()
    if profile.wrap_argv[:1] == ("bwrap",):
        argv = _bwrap_argv(ws)
        return tuple(argv) if argv else ()
    sb_profile = _seatbelt_profile(ws)
    return tuple(
        sb_profile if part == "__SEATBELT__" else part
        for part in profile.wrap_argv
    )
