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
import logging
import os
import re
import shlex
from collections.abc import Mapping, Sequence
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

from .config import (
    SandboxConfig,
    SandboxProfileConfig,
    validate_colima_mount_paths,
)
from .contracts import ApprovalScope
from .proc import run_bounded_process
from .tools import NikaToolRuntime
from .workspace import _sanitize_env, resolve_read_path

_SAFE_CNAME_RE = re.compile(r"[^a-zA-Z0-9_.-]")
_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_GIT_REF_FORBIDDEN_RE = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")
_DEFAULT_EXEC_TIMEOUT_SECONDS = 30.0

logger = logging.getLogger(__name__)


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
        max_seconds: float = _DEFAULT_EXEC_TIMEOUT_SECONDS,
        cancel: asyncio.Event | None = None,
        approved: bool = False,
    ) -> ExecResult: ...

    async def close(self) -> None: ...


async def _run_subproc(
    argv: Sequence[str],
    *,
    max_seconds: float = _DEFAULT_EXEC_TIMEOUT_SECONDS,
    cancel: asyncio.Event | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> ExecResult:
    result = await run_bounded_process(
        argv,
        cwd=cwd,
        env=env,
        max_seconds=max_seconds,
        cancel=cancel,
    )
    if result.cancelled:
        return ExecResult("", "Command cancelled", -1, cancelled=True)
    if result.timed_out:
        return ExecResult(
            "",
            f"Command timed out after {max_seconds}s",
            -1,
            timed_out=True,
        )
    return ExecResult(
        stdout=result.stdout,
        stderr=result.stderr,
        returncode=result.returncode if result.returncode is not None else -1,
    )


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
        max_seconds: float = _DEFAULT_EXEC_TIMEOUT_SECONDS,
        cancel: asyncio.Event | None = None,
        approved: bool = False,
    ) -> ExecResult:
        del command, cwd, max_seconds, cancel, approved
        raise PermissionError("Sandbox profile 'none' forbids shell execution.")

    async def close(self) -> None:
        return None


class DeviceLinkBackend:
    """Clean placeholder for future Device Link remote execution repo."""

    async def execute(
        self,
        command: str,
        *,
        cwd: str = "",
        max_seconds: float = _DEFAULT_EXEC_TIMEOUT_SECONDS,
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
        max_seconds: float = _DEFAULT_EXEC_TIMEOUT_SECONDS,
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
        if cwd.strip() and self._roots:
            target_cwd = resolve_read_path(cwd, self._roots)
        elif self._roots:
            target_cwd = self._roots[0]
        else:
            target_cwd = Path.cwd()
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
        self._denied_host_paths = tuple(denied_host_paths)
        self._home_root = home_root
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
            "--memory=1g",
            "--cpus=2",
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
            validate_bind_mounts(
                self._mounts,
                self._denied_host_paths,
                home_root=self._home_root,
            )
            res = await _run_subproc(self._build_run_cmd(), max_seconds=30.0)
            if res.returncode != 0:
                raise RuntimeError(
                    f"Failed to start sandbox container {self.container_name}: "
                    f"{res.stderr.strip()}"
                )

    async def _terminate_exec(self, pid_file: str) -> None:
        quoted_pid_file = shlex.quote(pid_file)
        cleanup_script = (
            f"pid=$(cat {quoted_pid_file} 2>/dev/null || true); "
            "case \"$pid\" in ''|*[!0-9]*) exit 0;; esac; "
            'kill -KILL "-$pid" 2>/dev/null || '
            'kill -KILL "$pid" 2>/dev/null || true; '
            f"rm -f {quoted_pid_file}"
        )
        await _run_subproc(
            [
                "docker",
                "exec",
                self.container_name,
                "/bin/sh",
                "-lc",
                cleanup_script,
            ],
            max_seconds=10.0,
        )

    async def execute(
        self,
        command: str,
        *,
        cwd: str = "",
        max_seconds: float = _DEFAULT_EXEC_TIMEOUT_SECONDS,
        cancel: asyncio.Event | None = None,
        approved: bool = False,
    ) -> ExecResult:
        del approved
        await self.ensure_started()
        workdir = cwd.strip() or self._default_cwd
        pid_file = f"/tmp/nika-exec-{new_id('e')[-12:]}.pid"
        quoted_pid_file = shlex.quote(pid_file)
        session_script = (
            f"printf '%s' \"$$\" > {quoted_pid_file} ; "
            f"exec /bin/sh -lc {shlex.quote(command)}"
        )
        exec_script = (
            f"setsid /bin/sh -lc {shlex.quote(session_script)}; "
            f"status=$?; rm -f {quoted_pid_file}; exit $status"
        )
        argv = [
            "docker",
            "exec",
            "-w",
            workdir,
            self.container_name,
            "/bin/sh",
            "-lc",
            exec_script,
        ]
        try:
            result = await _run_subproc(
                argv, max_seconds=max_seconds, cancel=cancel
            )
        except BaseException:
            await self._terminate_exec(pid_file)
            raise
        if result.timed_out or result.cancelled:
            await self._terminate_exec(pid_file)
        return result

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
        self._denied_host_paths = tuple(denied_host_paths)
        self._home_root = home_root

    async def execute(
        self,
        command: str,
        *,
        cwd: str = "",
        max_seconds: float = _DEFAULT_EXEC_TIMEOUT_SECONDS,
        cancel: asyncio.Event | None = None,
        approved: bool = False,
    ) -> ExecResult:
        del approved
        validate_bind_mounts(
            self._mounts,
            self._denied_host_paths,
            home_root=self._home_root,
        )
        container_name = f"nika-sbx-eph-{new_id('e')[-12:]}"
        argv = [
            "docker",
            "run",
            "--rm",
            "--name",
            container_name,
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=128",
            "--memory=1g",
            "--cpus=2",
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
        try:
            return await _run_subproc(
                argv, max_seconds=max_seconds, cancel=cancel
            )
        finally:
            await _run_subproc(
                ["docker", "rm", "-f", container_name], max_seconds=10.0
            )

    async def close(self) -> None:
        return None


def _profile_mounts(
    config: SandboxConfig,
    profile: SandboxProfileConfig,
    attachments_dir: Path | None,
) -> list[BindMountSpec]:
    mounts: list[BindMountSpec] = []
    for declaration in profile.mounts:
        alias, _, mode = declaration.partition(":")
        if mode not in ("", "rw", "ro"):
            raise ValueError(f"Unsupported mount mode: {declaration}")
        read_only = mode == "ro"
        if alias == "workspace_roots":
            if not config.workspace_roots:
                raise ValueError("workspace_roots mount requires a root")
            for index, root in enumerate(config.workspace_roots):
                target = (
                    "/workspace"
                    if index == 0
                    else f"/workspace/{index}-{root.expanduser().name}"
                )
                mounts.append(
                    BindMountSpec(root.expanduser(), target, read_only)
                )
        elif alias == "attachments":
            if attachments_dir is None:
                raise ValueError("attachments mount requires attachments_dir")
            mounts.append(
                BindMountSpec(
                    attachments_dir.expanduser(), "/attachments", read_only
                )
            )
        elif alias in ("scratch", "scratch_root"):
            mounts.append(
                BindMountSpec(
                    config.scratch_root.expanduser(), "/scratch", read_only
                )
            )
        else:
            raise ValueError(f"Unsupported sandbox mount: {alias}")
    return mounts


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

    @classmethod
    def from_config(
        cls,
        config: SandboxConfig,
        *,
        attachments_dir: Path | None = None,
        home_root: Path | None = None,
    ) -> SandboxManager:
        manager = cls(config)
        for name, profile in config.profiles.items():
            if profile.backend not in (
                "docker_persistent",
                "docker_ephemeral",
            ):
                continue
            mounts = _profile_mounts(config, profile, attachments_dir)
            if profile.backend == "docker_persistent":
                manager.register_backend(
                    name,
                    DockerPersistentBackend(
                        profile_name=name,
                        image=config.image,
                        mounts=mounts,
                        denied_host_paths=config.denied_host_paths,
                        network=profile.network,
                        proxy_url=config.proxy_url,
                        home_root=home_root,
                    ),
                )
            else:
                manager.register_backend(
                    name,
                    DockerEphemeralBackend(
                        image=config.image,
                        mounts=mounts,
                        denied_host_paths=config.denied_host_paths,
                        home_root=home_root,
                    ),
                )
        return manager

    def register_backend(self, profile_name: str, backend: ExecBackend) -> None:
        """Register or replace a named sandbox profile backend."""
        self._backends[profile_name] = backend

    def get(self, profile_name: str) -> ExecBackend:
        """Resolve a profile name to its ExecBackend (fail-closed to none)."""
        return self._backends.get(profile_name, self._backends["none"])

    async def close_all(self) -> None:
        """Attempt every backend teardown and aggregate close failures."""
        failures: list[Exception] = []
        for profile_name, backend in self._backends.items():
            try:
                await backend.close()
            except Exception as exc:
                logger.exception(
                    "Failed to close sandbox backend %s", profile_name
                )
                failures.append(exc)
        if failures:
            raise ExceptionGroup("Failed to close sandbox backends", failures)


SANDBOX_BASH_SPEC = ToolSpec(
    name="sandbox_bash",
    description=(
        "Execute a shell command inside the specialist's configured sandbox "
        "container/profile (isolated from host SSH keys, secrets, and DB). "
        "The host_approved profile requires a server-side owner approval grant."
    ),
    parameters={
        "type": "object",
        "properties": {
            "command": {"type": "string", "minLength": 1},
            "cwd": {"type": "string"},
            "timeout_seconds": {
                "type": "number",
                "minimum": 0.5,
                "maximum": 300,
            },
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
        "Requires a server-side owner approval grant issued after "
        "need_decision confirmation."
    ),
    parameters={
        "type": "object",
        "properties": {
            "repo_path": {"type": "string", "minLength": 1},
            "remote": {"type": "string"},
            "branch": {"type": "string"},
        },
        "required": ["repo_path"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)


def _valid_git_remote(remote: str) -> bool:
    return (
        bool(_REMOTE_NAME_RE.fullmatch(remote))
        and not remote.startswith("-")
        and remote not in (".", "..")
    )


def _valid_git_ref(branch: str) -> bool:
    if (
        not branch
        or branch == "@"
        or branch.startswith("-")
        or branch.endswith(("/", "."))
        or ".." in branch
        or "@{" in branch
        or _GIT_REF_FORBIDDEN_RE.search(branch)
    ):
        return False
    return all(
        part and not part.startswith(".") and not part.endswith(".lock")
        for part in branch.split("/")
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
        profile = profile_map.get(spec_key, "none")
        backend = manager.get(profile)
        approved = False
        requires_host_approval = profile == "host_approved" or isinstance(
            backend, HostApprovedBackend
        )
        if requires_host_approval:
            approved = runtime.consume_approval(
                ctx.session_id, ApprovalScope.HOST_APPROVED
            )
        res = await backend.execute(
            str(args["command"]),
            cwd=str(args.get("cwd", "")),
            max_seconds=float(
                args.get("timeout_seconds", _DEFAULT_EXEC_TIMEOUT_SECONDS)
            ),
            cancel=ctx.cancel,
            approved=approved,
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
        roots = manager.config.workspace_roots
        if not roots:
            return Completed(
                "git_host_push requires at least one workspace root.",
                is_error=True,
            )
        if not _valid_git_remote(remote):
            return Completed(f"Invalid git remote: {remote}", is_error=True)
        if not _valid_git_ref(branch):
            return Completed(f"Invalid git ref: {branch}", is_error=True)
        target = resolve_read_path(repo_raw, roots)
        if not runtime.consume_approval(
            ctx.session_id, ApprovalScope.GIT_HOST_PUSH
        ):
            return Completed(
                f"[NEED_DECISION] git_host_push to {remote}/{branch} for "
                f"'{repo_raw}' requires a server-side owner approval grant "
                "after need_decision confirmation.",
                is_error=True,
            )
        env = _sanitize_env(os.environ)
        if "SSH_AUTH_SOCK" in os.environ:
            env["SSH_AUTH_SOCK"] = os.environ["SSH_AUTH_SOCK"]
        res = await _run_subproc(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "push",
                "--no-verify",
                "--",
                remote,
                branch,
            ],
            max_seconds=60.0,
            cancel=ctx.cancel,
            cwd=target,
            env=env,
        )
        combined = f"{res.stdout}\n{res.stderr}".strip()
        return Completed(
            combined or f"git push {remote} {branch} ok",
            is_error=(res.returncode != 0),
        )

    runtime.register(SANDBOX_BASH_SPEC, _sandbox_bash)
    runtime.register(GIT_HOST_PUSH_SPEC, _git_host_push)
