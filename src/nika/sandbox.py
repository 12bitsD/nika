"""Pluggable ExecBackend sandbox (Colima Docker + host_approved + git_host_push).

Spec / Ownership:
- Backends: none, docker_persistent (Colima persistent container with crash
  auto-recovery), docker_ephemeral (--rm --network=none), host_approved
  (requires explicit approval), device_link (clean placeholder).
- Enforces Colima virtiofs $HOME mount rule and denied_host_paths blacklist.
- Runs remote git push strictly on host via git_host_push with [NEED_DECISION]
  gate so containers never hold SSH keys or credentials.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
    new_id,
)

from .config import SandboxConfig, validate_colima_mount_paths
from .tools import NikaToolRuntime
from .workspace import resolve_read_path

_SAFE_CNAME_RE = re.compile(r"[^a-zA-Z0-9_.-]")


@dataclass(frozen=True)
class BindMountSpec:
    """One validated host -> container volume mount specification."""

    host_path: Path
    container_path: str
    read_only: bool = False


@dataclass(frozen=True)
class ExecResult:
    """Normalized shell command outcome across all ExecBackend drivers."""

    stdout: str
    stderr: str
    returncode: int
    timed_out: bool = False
    cancelled: bool = False


class ExecBackend(Protocol):
    async def execute(
        self,
        command: str,
        *,
        cwd: str = "",
        max_seconds: float = 30.0,
        cancel: asyncio.Event | None = None,
        approved: bool = False,
    ) -> ExecResult: ...

    async def close(self) -> None: ...


async def _run_subproc(
    argv: Sequence[str],
    *,
    max_seconds: float = 30.0,
    cancel: asyncio.Event | None = None,
    cwd: Path | None = None,
) -> ExecResult:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd) if cwd is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    comm = asyncio.create_task(proc.communicate())
    wait_set: set[asyncio.Task[Any]] = {comm}
    cancel_task: asyncio.Task[bool] | None = None
    if cancel is not None:
        cancel_task = asyncio.create_task(cancel.wait())
        wait_set.add(cancel_task)
    try:
        done, _ = await asyncio.wait(
            wait_set,
            timeout=max_seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancel_task is not None and (
            cancel_task in done or (cancel is not None and cancel.is_set())
        ):
            proc.kill()
            await comm
            return ExecResult("", "Command cancelled", -1, cancelled=True)
        if comm not in done:
            proc.kill()
            await comm
            return ExecResult(
                "",
                f"Command timed out after {max_seconds}s",
                -1,
                timed_out=True,
            )
        out_b, err_b = await comm
        return ExecResult(
            stdout=out_b.decode("utf-8", errors="replace")[:32_000],
            stderr=err_b.decode("utf-8", errors="replace")[:32_000],
            returncode=int(proc.returncode or 0),
        )
    finally:
        if cancel_task is not None:
            cancel_task.cancel()
            with suppress(asyncio.CancelledError):
                await cancel_task


def validate_bind_mounts(
    mounts: Sequence[BindMountSpec],
    denied_host_paths: Sequence[Path],
    *,
    home_root: Path | None = None,
) -> None:
    """Reject mounts outside $HOME (Colima rule) or overlapping denied paths."""
    home_errs = validate_colima_mount_paths(
        tuple(m.host_path for m in mounts), home_root=home_root
    )
    if home_errs:
        raise PermissionError("; ".join(home_errs))
    denied = [p.expanduser().resolve() for p in denied_host_paths]
    for item in mounts:
        resolved = item.host_path.expanduser().resolve()
        for bad in denied:
            if (
                resolved == bad
                or bad in resolved.parents
                or resolved in bad.parents
            ):
                raise PermissionError(
                    f"Mount overlaps denied host path '{bad}': {resolved}"
                )


class NoneExecBackend:
    """Strict non-shell backend for main and doc_research."""

    async def execute(
        self,
        command: str,
        *,
        cwd: str = "",
        max_seconds: float = 30.0,
        cancel: asyncio.Event | None = None,
        approved: bool = False,
    ) -> ExecResult:
        del command, cwd, max_seconds, cancel, approved
        raise PermissionError(
            "Sandbox profile 'none' forbids shell execution."
        )

    async def close(self) -> None:
        return None


class DeviceLinkBackend:
    """Clean placeholder for future Device Link remote execution repo."""

    async def execute(
        self,
        command: str,
        *,
        cwd: str = "",
        max_seconds: float = 30.0,
        cancel: asyncio.Event | None = None,
        approved: bool = False,
    ) -> ExecResult:
        del command, cwd, max_seconds, cancel, approved
        return ExecResult(
            stdout="",
            stderr=(
                "[DEVICE_LINK_NOT_CONNECTED] Device Link backend not paired."
            ),
            returncode=2,
        )

    async def close(self) -> None:
        return None


class HostApprovedBackend:
    """Host-side shell backend requiring explicit approval (need_decision)."""

    def __init__(self, allowed_roots: Sequence[Path]) -> None:
        self._roots = tuple(r.expanduser().resolve() for r in allowed_roots)

    async def execute(
        self,
        command: str,
        *,
        cwd: str = "",
        max_seconds: float = 30.0,
        cancel: asyncio.Event | None = None,
        approved: bool = False,
    ) -> ExecResult:
        if not approved:
            return ExecResult(
                stdout="",
                stderr=(
                    "[NEED_DECISION] host_approved command requires explicit "
                    "owner approval before execution."
                ),
                returncode=2,
            )
        target_cwd = (
            resolve_read_path(cwd, self._roots)
            if cwd.strip() and self._roots
            else (self._roots[0] if self._roots else Path.cwd())
        )
        return await _run_subproc(
            ["/bin/sh", "-lc", command],
            max_seconds=max_seconds,
            cancel=cancel,
            cwd=target_cwd,
        )

    async def close(self) -> None:
        return None


class DockerPersistentBackend:
    """Persistent hardened Colima Docker container with auto-recovery."""

    def __init__(
        self,
        *,
        profile_name: str,
        image: str,
        mounts: Sequence[BindMountSpec],
        denied_host_paths: Sequence[Path] = (),
        network: str = "default",
        proxy_url: str = "",
        default_cwd: str = "/workspace",
        home_root: Path | None = None,
    ) -> None:
        validate_bind_mounts(mounts, denied_host_paths, home_root=home_root)
        slug = _SAFE_CNAME_RE.sub("-", profile_name.strip())[:24] or "sbx"
        self.container_name = f"nika-sbx-{slug}-{new_id('c')[-6:]}"
        self._image = image
        self._mounts = tuple(mounts)
        self._network = network
        self._proxy_url = proxy_url.strip()
        self._default_cwd = default_cwd
        self._lock = asyncio.Lock()

    def _build_run_cmd(self) -> list[str]:
        cmd = [
            "docker",
            "run",
            "-d",
            "--name",
            self.container_name,
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=256",
            "-w",
            self._default_cwd,
        ]
        if self._network == "none":
            cmd.extend(["--network", "none"])
        if self._proxy_url:
            cmd.extend(
                [
                    "-e",
                    f"HTTP_PROXY={self._proxy_url}",
                    "-e",
                    f"HTTPS_PROXY={self._proxy_url}",
                ]
            )
        for m in self._mounts:
            mode = "ro" if m.read_only else "rw"
            host = m.host_path.expanduser().resolve()
            cmd.extend(["-v", f"{host}:{m.container_path}:{mode}"])
        cmd.extend([self._image, "sleep", "infinity"])
        return cmd

    async def _is_running(self) -> bool:
        res = await _run_subproc(
            [
                "docker",
                "inspect",
                "-f",
                "{{.State.Running}}",
                self.container_name,
            ],
            max_seconds=10.0,
        )
        return res.returncode == 0 and res.stdout.strip().lower() == "true"

    async def ensure_started(self) -> None:
        """Ensure container is running, recreating cleanly after any crash."""
        async with self._lock:
            if await self._is_running():
                return
            await _run_subproc(
                ["docker", "rm", "-f", self.container_name], max_seconds=10.0
            )
            res = await _run_subproc(self._build_run_cmd(), max_seconds=30.0)
            if res.returncode != 0:
                raise RuntimeError(
                    f"Failed to start sandbox container {self.container_name}: "
                    f"{res.stderr.strip()}"
                )

    async def execute(
        self,
        command: str,
        *,
        cwd: str = "",
        max_seconds: float = 30.0,
        cancel: asyncio.Event | None = None,
        approved: bool = False,
    ) -> ExecResult:
        del approved
        await self.ensure_started()
        workdir = cwd.strip() or self._default_cwd
        argv = [
            "docker",
            "exec",
            "-w",
            workdir,
            self.container_name,
            "/bin/sh",
            "-lc",
            command,
        ]
        return await _run_subproc(argv, max_seconds=max_seconds, cancel=cancel)

    async def close(self) -> None:
        await _run_subproc(
            ["docker", "rm", "-f", self.container_name], max_seconds=15.0
        )


class DockerEphemeralBackend:
    """One-shot --rm --network=none hardened container for high-risk PoC."""

    def __init__(
        self,
        *,
        image: str,
        mounts: Sequence[BindMountSpec] = (),
        denied_host_paths: Sequence[Path] = (),
        home_root: Path | None = None,
    ) -> None:
        validate_bind_mounts(mounts, denied_host_paths, home_root=home_root)
        self._image = image
        self._mounts = tuple(mounts)

    async def execute(
        self,
        command: str,
        *,
        cwd: str = "",
        max_seconds: float = 30.0,
        cancel: asyncio.Event | None = None,
        approved: bool = False,
    ) -> ExecResult:
        del approved
        argv = [
            "docker",
            "run",
            "--rm",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=128",
            "--network",
            "none",
        ]
        if cwd.strip():
            argv.extend(["-w", cwd.strip()])
        for m in self._mounts:
            mode = "ro" if m.read_only else "rw"
            host = m.host_path.expanduser().resolve()
            argv.extend(["-v", f"{host}:{m.container_path}:{mode}"])
        argv.extend([self._image, "/bin/sh", "-lc", command])
        return await _run_subproc(argv, max_seconds=max_seconds, cancel=cancel)

    async def close(self) -> None:
        return None


class SandboxManager:
    """Registry mapping specialist sandbox profile names to ExecBackends."""

    def __init__(
        self,
        config: SandboxConfig,
        backends: Mapping[str, ExecBackend] | None = None,
    ) -> None:
        self.config = config
        self._backends: dict[str, ExecBackend] = {
            "none": NoneExecBackend(),
            "device_link": DeviceLinkBackend(),
            "host_approved": HostApprovedBackend(config.workspace_roots),
        }
        if backends:
            self._backends.update(backends)

    def register_backend(self, profile_name: str, backend: ExecBackend) -> None:
        """Register or replace a named sandbox profile backend."""
        self._backends[profile_name] = backend

    def get(self, profile_name: str) -> ExecBackend:
        """Resolve a profile name to its ExecBackend (fail-closed to none)."""
        return self._backends.get(profile_name, self._backends["none"])

    async def close_all(self) -> None:
        """Tear down all managed sandbox containers cleanly."""
        for backend in self._backends.values():
            await backend.close()


SANDBOX_BASH_SPEC = ToolSpec(
    name="sandbox_bash",
    description=(
        "Execute a shell command inside the specialist's configured sandbox "
        "container/profile (isolated from host SSH keys, secrets, and DB)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "command": {"type": "string", "minLength": 1},
            "profile": {"type": "string"},
            "cwd": {"type": "string"},
            "timeout_seconds": {
                "type": "number",
                "minimum": 0.5,
                "maximum": 300,
            },
            "approved": {"type": "boolean"},
        },
        "required": ["command"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

GIT_HOST_PUSH_SPEC = ToolSpec(
    name="git_host_push",
    description=(
        "Host-side controlled `git push` (containers have no SSH keys). "
        "Always blocks with [NEED_DECISION] unless approved=true."
    ),
    parameters={
        "type": "object",
        "properties": {
            "repo_path": {"type": "string", "minLength": 1},
            "remote": {"type": "string"},
            "branch": {"type": "string"},
            "approved": {"type": "boolean"},
        },
        "required": ["repo_path"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)


def register_sandbox_tools(
    runtime: NikaToolRuntime,
    manager: SandboxManager,
    *,
    specialist_profiles: Mapping[str, str] | None = None,
) -> None:
    """Register sandbox_bash and host-controlled git_host_push onto runtime."""
    profile_map = dict(specialist_profiles or {})

    async def _sandbox_bash(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        ident = runtime.get_identity(ctx.session_id)
        spec_key = str(ident.specialist) if ident is not None else ""
        profile = str(
            args.get("profile") or profile_map.get(spec_key) or "none"
        )
        backend = manager.get(profile)
        res = await backend.execute(
            str(args["command"]),
            cwd=str(args.get("cwd", "")),
            max_seconds=float(args.get("timeout_seconds", 30.0)),
            cancel=ctx.cancel,
            approved=bool(args.get("approved", False)),
        )
        combined = f"{res.stdout}\n{res.stderr}".strip()
        return Completed(
            combined or f"(exit {res.returncode})",
            is_error=(res.returncode != 0),
        )

    async def _git_host_push(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        repo_raw = str(args["repo_path"])
        remote = str(args.get("remote", "origin")).strip() or "origin"
        branch = str(args.get("branch", "HEAD")).strip() or "HEAD"
        if not bool(args.get("approved", False)):
            return Completed(
                f"[NEED_DECISION] git_host_push to {remote}/{branch} for "
                f"'{repo_raw}' requires owner approval (set approved=true "
                "after confirmation).",
                is_error=True,
            )
        roots = manager.config.workspace_roots
        target = resolve_read_path(repo_raw, roots) if roots else Path(repo_raw)
        res = await _run_subproc(
            ["git", "push", remote, branch],
            max_seconds=60.0,
            cancel=ctx.cancel,
            cwd=target,
        )
        combined = f"{res.stdout}\n{res.stderr}".strip()
        return Completed(
            combined or f"git push {remote} {branch} ok",
            is_error=(res.returncode != 0),
        )

    runtime.register(SANDBOX_BASH_SPEC, _sandbox_bash)
    runtime.register(GIT_HOST_PUSH_SPEC, _git_host_push)
