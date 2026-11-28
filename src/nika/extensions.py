"""Yomi filesystem extension engine: live chmod ±x hooks/ and dynamic tools/.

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
import signal
from collections.abc import Mapping
from contextlib import suppress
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

from .tools import NikaToolRuntime

HOOK_VETO_EXIT_CODE = 2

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


async def _kill_hook_process_group(
    proc: asyncio.subprocess.Process,
    comm: asyncio.Task[tuple[bytes, bytes]],
) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with suppress(TimeoutError):
        await asyncio.wait_for(asyncio.shield(comm), timeout=2.0)
    if not comm.done():
        comm.cancel()
        with suppress(asyncio.CancelledError):
            await comm
    with suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=2.0)


async def _exec_hook_script(
    script: Path, payload_bytes: bytes, max_seconds: float
) -> tuple[int | None, str, str, bool]:
    proc = await asyncio.create_subprocess_exec(
        str(script),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    comm = asyncio.create_task(proc.communicate(payload_bytes))
    try:
        out_b, err_b = await asyncio.wait_for(
            asyncio.shield(comm), timeout=max_seconds
        )
        return (
            proc.returncode,
            out_b.decode("utf-8", errors="replace").strip(),
            err_b.decode("utf-8", errors="replace").strip(),
            False,
        )
    except TimeoutError:
        await _kill_hook_process_group(proc, comm)
        return None, "", f"Hook timed out after {max_seconds}s", True
    except asyncio.CancelledError:
        await _kill_hook_process_group(proc, comm)
        raise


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
        description=str(meta.get("description", "Custom Yomi tool")),
        parameters=parameters,
        mode=ToolExecutionMode.EXCLUSIVE,
        effect=ToolEffect.NON_IDEMPOTENT,
    )


class YomiExtensionEngine:
    """Zero-restart filesystem hook & tool extension loader."""

    def __init__(
        self,
        extensions_dir: Path,
        *,
        timeout_seconds: float = 5.0,
        tool_timeout_seconds: float = 30.0,
    ) -> None:
        self.root = extensions_dir.expanduser().resolve()
        self._timeout = timeout_seconds
        self._tool_timeout = tool_timeout_seconds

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
                rc, out, err, timed_out = await _exec_hook_script(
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

    async def run_lifecycle_hook(
        self, event_name: str, payload: Mapping[str, Any]
    ) -> list[str]:
        """Run turn_start/turn_end/daemon_up/daemon_down hooks (fail-open)."""
        hooks_dir = self.root / "hooks" / event_name
        scripts = await asyncio.to_thread(_list_executables, hooks_dir)
        if not scripts:
            return []
        raw = json.dumps(
            {"event": event_name, **dict(payload)}, ensure_ascii=False
        ).encode("utf-8")
        warnings: list[str] = []
        for script in scripts:
            try:
                rc, _, err, timed_out = await _exec_hook_script(
                    script, raw, self._timeout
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

        runtime.set_pre_tool_hook(_hook)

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
        for spec, runner_path in self.discover_tools_sync():
            timeout = self._tool_timeout

            async def _invoke(
                args: Mapping[str, Any],
                ctx: ToolContext,
                *,
                _runner: Path = runner_path,
                _t: float = timeout,
            ) -> Completed:
                payload = json.dumps(
                    {"arguments": dict(args), "session_id": ctx.session_id},
                    ensure_ascii=False,
                ).encode("utf-8")
                rc, out, err, timed_out = await _exec_hook_script(
                    _runner, payload, _t
                )
                if timed_out:
                    return Completed(err, is_error=True)
                if out and err:
                    combined = f"{out}\n[stderr]\n{err}"
                else:
                    combined = out or err or f"(exit {rc})"
                return Completed(combined, is_error=(rc != 0))

            runtime.register(spec, _invoke)
            registered.append(spec.name)
        return registered
