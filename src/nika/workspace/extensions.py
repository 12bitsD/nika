"""Filesystem extension engine: live chmod ±x hooks/ and dynamic tools/.

Spec / Ownership:
- Scans ~/.nika/extensions/hooks/{pre_tool_use,turn_start,turn_end,daemon_up,
  daemon_down} freshly on every invocation so `chmod +x` / `chmod -x` toggles
  extensions live with zero daemon restart.
- Exit code 2 in pre_tool_use vetoes the tool call cleanly; any hook crash or
  timeout fails open with a structured warning (never bricks AgentLoop).
- Scans ~/.nika/extensions/tools/<name>/{tool.json,run} and dynamically
  registers executable custom tools onto NikaToolRuntime.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jsonschema  # type: ignore[import-untyped]
from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from nika.contracts import ORCHESTRATION_TOOLS
from nika.core.tools import NikaToolRuntime
from nika.proc import run_bounded_process

from .workspace import _sanitize_env

HOOK_VETO_EXIT_CODE = 2
_POST_TOOL_HOOK_TIMEOUT = 5.0

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HookResult:
    """Aggregated result of executing all enabled hooks for one event."""

    allowed: bool
    reason: str = ""
    warnings: tuple[str, ...] = ()


def _list_executables(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return [
        p
        for p in sorted(directory.iterdir())
        if p.is_file() and not p.is_symlink() and os.access(p, os.X_OK)
    ]


def _hook_working_directory(script: Path, payload_bytes: bytes) -> Path:
    raw_cwd: Any = None
    try:
        data = json.loads(payload_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        data = None
    if isinstance(data, Mapping):
        raw_cwd = data.get("cwd")
        args = data.get("arguments")
        if not raw_cwd and data.get("tool") == "bash" and isinstance(args, Mapping):
            raw_cwd = args.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        try:
            candidate = Path(raw_cwd).expanduser()
            if candidate.is_dir():
                return candidate
        except (OSError, ValueError):
            pass
    return script.parent


async def _exec_hook_script(
    script: Path,
    payload_bytes: bytes,
    max_seconds: float,
    *,
    base_env: Mapping[str, str] | None = None,
) -> tuple[int | None, str, str, bool]:
    result = await run_bounded_process(
        [str(script)],
        stdin_bytes=payload_bytes,
        max_seconds=max_seconds,
        cwd=_hook_working_directory(script, payload_bytes),
        env=_sanitize_env(base_env if base_env is not None else os.environ),
    )
    if result.timed_out:
        return None, "", f"Hook timed out after {max_seconds}s", True
    return (
        result.returncode,
        result.stdout.strip(),
        result.stderr.strip(),
        False,
    )


def _read_tool_spec(entry: Path) -> ToolSpec:
    meta = json.loads((entry / "tool.json").read_text(encoding="utf-8"))
    if not isinstance(meta, Mapping):
        raise TypeError("tool.json must contain an object")
    name = meta.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("tool name must be a non-empty string")
    raw_parameters = meta.get("parameters") or {
        "type": "object",
        "properties": {},
    }
    if not isinstance(raw_parameters, Mapping):
        raise TypeError("tool parameters must be an object")
    parameters = dict(raw_parameters)
    jsonschema.Draft202012Validator.check_schema(parameters)
    return ToolSpec(
        name=name.strip(),
        description=str(
            meta.get("description", "Custom filesystem extension tool")
        ),
        parameters=parameters,
        mode=ToolExecutionMode.EXCLUSIVE,
        effect=ToolEffect.NON_IDEMPOTENT,
    )


def _extension_handler(
    runner_path: Path,
    timeout: float,
    base_env: Mapping[str, str] | None = None,
) -> Callable[[Mapping[str, Any], ToolContext], Awaitable[Completed]]:
    async def _invoke(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        payload = json.dumps(
            {"arguments": dict(args), "session_id": ctx.session_id},
            ensure_ascii=False,
        ).encode("utf-8")
        rc, out, err, timed_out = await _exec_hook_script(
            runner_path, payload, timeout, base_env=base_env
        )
        if timed_out:
            return Completed(err, is_error=True)
        if out and err:
            combined = f"{out}\n[stderr]\n{err}"
        else:
            combined = out or err or f"(exit {rc})"
        return Completed(combined, is_error=(rc != 0))

    return _invoke


class FilesystemExtensionEngine:
    """Zero-restart filesystem hook & tool extension loader."""

    def __init__(
        self,
        extensions_dir: Path,
        *,
        timeout_seconds: float = 5.0,
        tool_timeout_seconds: float = 30.0,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.root = extensions_dir.expanduser().resolve()
        self._timeout = timeout_seconds
        self._tool_timeout = tool_timeout_seconds
        self._env = dict(env) if env is not None else None

    async def _exec(
        self, script: Path, payload: bytes, max_seconds: float
    ) -> tuple[int | None, str, str, bool]:
        if self._env is None:
            return await _exec_hook_script(script, payload, max_seconds)
        return await _exec_hook_script(
            script, payload, max_seconds, base_env=self._env
        )

    async def run_pre_tool_use(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        session_id: str = "",
        specialist: str = "",
    ) -> HookResult:
        """Run executable pre_tool_use hooks; exit 2 vetoes, errors fail open."""
        hooks_dir = self.root / "hooks" / "pre_tool_use"
        scripts = await asyncio.to_thread(_list_executables, hooks_dir)
        if not scripts:
            return HookResult(allowed=True)
        payload = json.dumps(
            {
                "event": "pre_tool_use",
                "tool": tool_name,
                "arguments": dict(arguments),
                "session_id": session_id,
                "specialist": specialist,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        warnings: list[str] = []
        for script in scripts:
            try:
                rc, out, err, timed_out = await self._exec(
                    script, payload, self._timeout
                )
            except OSError as exc:
                warnings.append(f"{script.name}: spawn error ({exc})")
                continue
            if rc == HOOK_VETO_EXIT_CODE:
                reason = err or out or f"Vetoed by {script.name}"
                return HookResult(
                    allowed=False, reason=reason, warnings=tuple(warnings)
                )
            if timed_out or rc != 0:
                warnings.append(
                    f"{script.name}: fail-open (rc={rc}, err={err[:120]})"
                )
        return HookResult(allowed=True, warnings=tuple(warnings))

    async def run_post_tool_use(self, payload: Mapping[str, Any]) -> str:
        """Run executable post_tool_use hooks and return stdout (fail-open)."""
        hooks_dir = self.root / "hooks" / "post_tool_use"
        scripts = await asyncio.to_thread(_list_executables, hooks_dir)
        if not scripts:
            return ""
        raw = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
        budget = min(self._timeout, _POST_TOOL_HOOK_TIMEOUT)
        outputs: list[str] = []
        for script in scripts:
            try:
                rc, out, err, timed_out = await self._exec(
                    script, raw, budget
                )
            except OSError as exc:
                logger.warning(
                    "post_tool_use %s: spawn error (%s)", script.name, exc
                )
                continue
            if timed_out or rc != 0:
                logger.warning(
                    "post_tool_use %s: fail-open (rc=%s, err=%s)",
                    script.name,
                    rc,
                    err[:120],
                )
            if out:
                outputs.append(out)
        return "\n".join(outputs)

    async def run_lifecycle_hook(
        self,
        event_name: str,
        payload: Mapping[str, Any],
        *,
        max_seconds: float | None = None,
    ) -> list[str]:
        """Run turn_start/turn_end/daemon_up/daemon_down hooks (fail-open)."""
        hooks_dir = self.root / "hooks" / event_name
        scripts = await asyncio.to_thread(_list_executables, hooks_dir)
        if not scripts:
            return []
        raw = json.dumps(
            {"event": event_name, **dict(payload)}, ensure_ascii=False
        ).encode("utf-8")
        budget = (
            self._timeout
            if max_seconds is None
            else min(self._timeout, max_seconds)
        )
        warnings: list[str] = []
        for script in scripts:
            try:
                rc, _, err, timed_out = await self._exec(
                    script, raw, budget
                )
            except OSError as exc:
                warnings.append(f"{script.name}: {exc}")
                continue
            if timed_out or rc != 0:
                warnings.append(f"{script.name}: rc={rc} {err[:120]}")
        return warnings

    def bind_runtime(self, runtime: NikaToolRuntime) -> None:
        """Attach pre_tool_use hook directly to NikaToolRuntime."""

        async def _hook(
            tool_name: str,
            arguments: Mapping[str, Any],
            session_id: str,
            specialist: str,
        ) -> tuple[bool, str]:
            res = await self.run_pre_tool_use(
                tool_name,
                arguments,
                session_id=session_id,
                specialist=specialist,
            )
            for warning in res.warnings:
                logger.warning("pre_tool_use %s: %s", tool_name, warning)
            return res.allowed, res.reason

        async def _turn_end_hook(payload: Mapping[str, Any]) -> None:
            warnings = await self.run_lifecycle_hook(
                "turn_end", payload, max_seconds=_POST_TOOL_HOOK_TIMEOUT
            )
            for warning in warnings:
                logger.warning("turn_end: %s", warning)

        runtime.set_pre_tool_hook(_hook)
        runtime.set_post_tool_hook(self.run_post_tool_use)
        runtime.set_turn_end_hook(_turn_end_hook)

    def discover_tools_sync(self) -> list[tuple[ToolSpec, Path]]:
        """Discover executable custom tools under extensions/tools/<name>/."""
        tools_dir = self.root / "tools"
        if not tools_dir.is_dir():
            return []
        found: list[tuple[ToolSpec, Path]] = []
        for entry in sorted(tools_dir.iterdir()):
            if not entry.is_dir():
                continue
            meta_file = entry / "tool.json"
            run_file = entry / "run"
            if not meta_file.is_file() or not run_file.is_file():
                continue
            if run_file.is_symlink() or not os.access(run_file, os.X_OK):
                continue
            try:
                spec = _read_tool_spec(entry)
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                jsonschema.SchemaError,
            ) as exc:
                logger.warning(
                    "Skipping malformed tool %s: %s", entry.name, exc
                )
                continue
            found.append((spec, run_file))
        return found

    def register_dynamic_tools(self, runtime: NikaToolRuntime) -> list[str]:
        """Register all discovered executable custom tools onto runtime."""
        registered: list[str] = []
        taken = {s.name for s in runtime.catalog()} | set(ORCHESTRATION_TOOLS)
        for spec, runner_path in self.discover_tools_sync():
            if spec.name in taken:
                logger.warning(
                    "Skipping extension tool %s: name is reserved or already "
                    "registered",
                    spec.name,
                )
                continue
            taken.add(spec.name)
            runtime.register(
                spec,
                _extension_handler(runner_path, self._tool_timeout, self._env),
            )
            registered.append(spec.name)
        return registered
