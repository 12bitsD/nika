"""Device Link (`dl`) CLI bridge: device management, remote jobs, and transfers.

Spec / Ownership:
- Wraps the static `dl` controller binary; never re-implements Hub transport.
- Injects `DL_TOKEN` only into `dl` subprocesses and validates identifiers and
  endpoints before argv construction so model input cannot inject flags.
- Remote shell execution (`bash(device=...)`) shares `DeviceLinkRunner` without
  requiring specialists to hold the `device_link` management allowlist entry.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from nextloop import (
    Cancelled,
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolOutcome,
    ToolSpec,
    UncertainSettled,
)

from nika.config import DeviceLinkConfig
from nika.contracts import DEVICE_NAME_RE
from nika.core.tool_actions import ActionSchema, ActionSpec
from nika.core.tools import NikaToolRuntime, read_only_refiner
from nika.error_view import redact_display_text
from nika.proc import BoundedProcessResult, run_bounded_process

_URL_USERINFO_RE = re.compile(r"://[^/\s:@]+:[^@\s/]+@")


def _redact_dl_error(text: str, *, limit: int = 200) -> str:
    """Redact URL userinfo credentials and tokens before surfacing dl errors."""
    scrubbed = _URL_USERINFO_RE.sub("://[REDACTED]@", text)
    return redact_display_text(scrubbed)[:limit]


DEVICE_CATALOG_CACHE_SECONDS = 3.0
DEVICE_LS_TIMEOUT_SECONDS = 2.5
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
DEFAULT_TRANSFER_WAIT_SECONDS = 120.0
MAX_TRANSFER_WAIT_SECONDS = 600.0
DEFAULT_REMOTE_SYNC_TIMEOUT = 30.0
MAX_REMOTE_SYNC_TIMEOUT = 300.0
DEFAULT_REMOTE_DETACH_TIMEOUT = 3600.0
MAX_REMOTE_DETACH_TIMEOUT = 86_400.0
_LOCAL_GRACE_SECONDS = 5.0
_HUB_WAIT_GRACE_SECONDS = 2.0
_JSON_FLAG = "--json"
_DL_MAX_OUTPUT_BYTES = 4 * 1024 * 1024
_DEVICE_LINK_READ_ACTIONS = frozenset({"ls", "job_status", "job_logs"})
_TRANSFER_READ_ACTIONS = frozenset({"status"})


class _ProcessRunner(Protocol):
    async def __call__(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        max_seconds: float,
        cancel: asyncio.Event | None,
        max_output_bytes: int,
    ) -> BoundedProcessResult: ...


@dataclass(frozen=True)
class RemoteExecRequest:
    """Validated parameters for one remote `dl exec` invocation."""

    device: str
    command: str
    cwd: str = ""
    timeout_seconds: float = DEFAULT_REMOTE_SYNC_TIMEOUT
    detach: bool = False


def _validate_device_name(raw: str) -> str:
    name = raw.strip()
    if name == "local" or not DEVICE_NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid device name: {raw!r}")
    return name


def _validate_id(raw: str, label: str) -> str:
    value = raw.strip()
    if not value or value.startswith("-") or any(c.isspace() for c in value):
        raise ValueError(f"Invalid {label}: {raw!r}")
    return value


def _format_seconds(seconds: float) -> str:
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("Duration must be a finite non-negative number")
    return f"{seconds:g}s"


def _endpoint_device(raw: str) -> str:
    value = raw.strip()
    if not value:
        raise ValueError("Endpoint path must be non-empty")
    if _WINDOWS_DRIVE_RE.match(value):
        return "local"
    prefix, sep, rest = value.partition(":")
    if not sep or "/" in prefix or "\\" in prefix:
        return "local"
    if not rest.strip():
        raise ValueError(f"Invalid endpoint: {raw!r}")
    return "local" if prefix == "local" else _validate_device_name(prefix)


_read_only_refiner = read_only_refiner


def _decode_dl_result(
    res: BoundedProcessResult, *, action: str, timeout_seconds: float
) -> Completed:
    """Map a `dl` subprocess result to a tool outcome without losing job IDs."""
    if res.timed_out:
        return Completed(
            f"dl {action} timed out after {timeout_seconds:g}s", is_error=True
        )
    if res.cancelled:
        return Completed(f"dl {action} cancelled", is_error=True)
    if res.returncode != 0:
        detail = (res.stdout + res.stderr).strip() or f"exit {res.returncode}"
        return Completed(_redact_dl_error(detail, limit=4000), is_error=True)
    return Completed(res.stdout if res.stdout else f"dl {action} ok")


class DeviceLinkRunner:
    """Builds and executes `dl` controller commands with scoped credentials."""

    def __init__(
        self,
        config: DeviceLinkConfig,
        *,
        env: Mapping[str, str] | None = None,
        run_process: _ProcessRunner = run_bounded_process,
        binary_available: bool = True,
    ) -> None:
        self._config = config
        self._env = dict(env) if env is not None else {}
        self._run = run_process
        self._binary_available = binary_available

    def _controller_flags(self) -> list[str]:
        argv = ["--hub", self._config.hub_url]
        if self._config.ca_path is not None:
            argv.extend(["--ca", str(self._config.ca_path.expanduser())])
        argv.extend(["--state-dir", str(self._config.state_dir.expanduser())])
        return argv

    def _subprocess_env(self) -> dict[str, str]:
        env = {
            key: self._env[key]
            for key in ("PATH", "HOME")
            if self._env.get(key, "").strip()
        }
        env.setdefault("PATH", "/usr/bin:/bin")
        token = (
            self._env.get(self._config.token_env, "").strip()
            or self._env.get("DL_TOKEN", "").strip()
        )
        if token:
            env["DL_TOKEN"] = token
        return env

    async def run(
        self,
        command: Sequence[str],
        args: Sequence[str] = (),
        *,
        max_seconds: float,
        cancel: asyncio.Event | None = None,
    ) -> BoundedProcessResult:
        """Run `dl <command> [controller-flags] <args>` with scoped token."""
        if not self._binary_available:
            return BoundedProcessResult(
                returncode=127,
                stdout="",
                stderr=f"dl binary not found: {self._config.binary}",
            )
        return await self._run(
            [self._config.binary, *command, *self._controller_flags(), *args],
            env=self._subprocess_env(),
            max_seconds=max_seconds,
            cancel=cancel,
            max_output_bytes=_DL_MAX_OUTPUT_BYTES,
        )

    async def exec_remote(
        self, req: RemoteExecRequest, cancel: asyncio.Event
    ) -> ToolOutcome:
        """Execute a shell command on a linked device, sync or detached."""
        device = _validate_device_name(req.device)
        _validate_exec_timeout(req.timeout_seconds, detach=req.detach)
        args: list[str] = []
        hub_wait = req.timeout_seconds + _HUB_WAIT_GRACE_SECONDS
        if req.detach:
            args.append("--detach")
        else:
            args.extend(["--wait", _format_seconds(hub_wait)])
        args.extend(["--timeout", _format_seconds(req.timeout_seconds)])
        if req.cwd:
            args.extend(["--cwd", req.cwd])
        args.extend([device, "--", req.command])
        budget = 30.0 if req.detach else hub_wait + _LOCAL_GRACE_SECONDS
        res = await self.run(["exec"], args, max_seconds=budget, cancel=cancel)
        if res.cancelled:
            return Cancelled(
                settled=True,
                partial_content=(
                    f"Local dl waiter cancelled; remote job on {device} "
                    "remains bounded by its node-side timeout"
                ),
            )
        running_id = _running_job_id(res, detach=req.detach)
        if running_id:
            return UncertainSettled(
                f"Remote command on '{device}' exceeded the synchronous wait "
                f"and may still be running ({running_id}). Check "
                f"device_link(action='job_status' | 'job_logs', "
                f"job_id='{running_id.split('=', 1)[1]}') or job_kill before "
                "retrying."
            )
        return _decode_dl_result(res, action="exec", timeout_seconds=budget)


def _running_job_id(res: BoundedProcessResult, *, detach: bool) -> str:
    line = res.stdout.strip()
    if detach or res.returncode != 0 or not line.startswith("job_id="):
        return ""
    return line


def _validate_exec_timeout(timeout: float, *, detach: bool) -> None:
    if not math.isfinite(timeout):
        raise ValueError("timeout_seconds must be finite")
    if detach:
        if timeout < 0 or timeout > MAX_REMOTE_DETACH_TIMEOUT:
            raise ValueError(
                f"detach timeout_seconds must be 0..{MAX_REMOTE_DETACH_TIMEOUT:g}"
            )
        return
    if timeout <= 0 or timeout > MAX_REMOTE_SYNC_TIMEOUT:
        raise ValueError(
            f"sync timeout_seconds must be in (0, {MAX_REMOTE_SYNC_TIMEOUT:g}]"
        )


DEVICE_LINK_ACTION_SCHEMA = ActionSchema(
    field="action",
    actions={
        "ls": ActionSpec(),
        "invite": ActionSpec(
            required=("name",),
            properties={
                "name": {"type": "string", "description": "设备名"},
                "ttl": {
                    "type": "string",
                    "description": "可选：设备有效期，如 24h，默认永不过期",
                },
            },
        ),
        "ttl": ActionSpec(
            required=("name", "ttl"),
            properties={
                "name": {"type": "string", "description": "设备名"},
                "ttl": {
                    "type": "string",
                    "description": "有效期（如 24h）或 never",
                },
            },
        ),
        "rm": ActionSpec(
            required=("name",),
            properties={
                "name": {
                    "type": "string",
                    "description": "要吊销并踢下线的设备名",
                }
            },
        ),
        "job_status": ActionSpec(
            required=("job_id",),
            properties={"job_id": {"type": "string", "description": "任务 ID"}},
        ),
        "job_logs": ActionSpec(
            required=("job_id",),
            properties={
                "job_id": {"type": "string", "description": "任务 ID"},
                "offset": {
                    "type": "integer",
                    "description": "日志字节偏移量，默认 0",
                },
            },
        ),
        "job_kill": ActionSpec(
            required=("job_id",),
            properties={
                "job_id": {
                    "type": "string",
                    "description": "要终止的远端任务 ID",
                }
            },
        ),
    },
)

DEVICE_LINK_SPEC = ToolSpec(
    name="device_link",
    description="管理 Device Link 设备与远端后台任务（远端 shell 用 bash 的 device 参数）",
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "ls",
                    "invite",
                    "ttl",
                    "rm",
                    "job_status",
                    "job_logs",
                    "job_kill",
                ],
                "description": (
                    "ls 列出设备，invite 生成接入命令，ttl 改有效期，rm 移除设备，"
                    "job_status/job_logs/job_kill 管理远端任务"
                ),
            },
            "name": {"type": "string"},
            "ttl": {"type": "string"},
            "job_id": {"type": "string"},
            "offset": {"type": "integer", "minimum": 0},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

DEVICE_TRANSFER_ACTION_SCHEMA = ActionSchema(
    field="action",
    actions={
        "cp": ActionSpec(
            required=("sources", "target_dir"),
            properties={
                "sources": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "源路径数组，同一端点，可用 '<设备名>:<路径>' 或本机路径",
                },
                "target_dir": {
                    "type": "string",
                    "description": "目标目录，格式 '<设备名>:<路径>' 或本机目录",
                },
                "exclude": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：排除的 glob 模式数组",
                },
                "wait_seconds": {
                    "type": ["number", "null"],
                    "description": "同步等待秒数，默认 120，上限 600",
                },
                "detach": {
                    "type": "boolean",
                    "description": "仅远端到远端可用：true 后台传输并返回 transfer_id",
                },
            },
        ),
        "status": ActionSpec(
            required=("transfer_id",),
            properties={
                "transfer_id": {"type": "string", "description": "传输任务 ID"}
            },
        ),
        "cancel": ActionSpec(
            required=("transfer_id",),
            properties={
                "transfer_id": {
                    "type": "string",
                    "description": "要取消的传输任务 ID",
                }
            },
        ),
    },
)

DEVICE_TRANSFER_SPEC = ToolSpec(
    name="device_transfer",
    description="在本机与 Device Link 设备间传输文件或目录（上限 500MB）",
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["cp", "status", "cancel"],
                "description": "cp 传输文件，status 查询进度，cancel 取消传输",
            },
            "sources": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "minItems": 1,
            },
            "target_dir": {"type": "string", "minLength": 1},
            "exclude": {"type": "array", "items": {"type": "string"}},
            "wait_seconds": {
                "type": ["number", "null"],
                "minimum": 1,
                "maximum": MAX_TRANSFER_WAIT_SECONDS,
            },
            "detach": {"type": "boolean"},
            "transfer_id": {"type": "string"},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)


def _device_link_argv(
    args: Mapping[str, Any],
) -> tuple[tuple[str, ...], list[str]]:
    action = str(args["action"])
    if action == "ls":
        return ("ls",), [_JSON_FLAG]
    if action in ("invite", "ttl", "rm"):
        name = _validate_device_name(str(args.get("name", "")))
        if action == "rm":
            return ("rm",), [name]
        ttl = str(args.get("ttl", "")).strip()
        if action == "ttl":
            if not ttl:
                raise ValueError("ttl is required for action='ttl'")
            return ("ttl",), [name, ttl]
        return ("invite",), ["--name", name, *(["--ttl", ttl] if ttl else [])]
    job_id = _validate_id(str(args.get("job_id", "")), "job_id")
    if action == "job_status":
        return ("job", "status"), [_JSON_FLAG, job_id]
    if action == "job_logs":
        offset = int(args.get("offset", 0))
        return ("job", "logs"), ["--offset", str(offset), job_id]
    return ("job", "kill"), [job_id]


def _validate_cp_endpoints(
    sources: Sequence[str], target: str, *, detach: bool
) -> None:
    if not sources or any(not s for s in sources):
        raise ValueError("sources must contain non-empty paths")
    if not target:
        raise ValueError("target_dir is required for action='cp'")
    endpoints = {_endpoint_device(s) for s in sources}
    if len(endpoints) != 1:
        raise ValueError("All sources must belong to the same endpoint")
    src_dev = next(iter(endpoints))
    dst_dev = _endpoint_device(target)
    if src_dev == "local" and dst_dev == "local":
        raise ValueError("At least one cp endpoint must be a remote device")
    if detach and (src_dev == "local" or dst_dev == "local"):
        raise ValueError("detach is only supported for remote-to-remote copies")


def _transfer_wait(raw_wait: Any) -> float:
    wait = (
        DEFAULT_TRANSFER_WAIT_SECONDS if raw_wait is None else float(raw_wait)
    )
    if not math.isfinite(wait) or wait <= 0 or wait > MAX_TRANSFER_WAIT_SECONDS:
        raise ValueError(
            f"wait_seconds must be in (0, {MAX_TRANSFER_WAIT_SECONDS:g}]"
        )
    return wait


def _exclude_args(raw_excludes: Any) -> list[str]:
    excludes = raw_excludes if isinstance(raw_excludes, list) else []
    argv: list[str] = []
    for pattern in excludes:
        cleaned = str(pattern).strip()
        if cleaned:
            argv.extend(["--exclude", cleaned])
    return argv


def _cp_argv(args: Mapping[str, Any]) -> tuple[list[str], float]:
    raw_sources = args.get("sources")
    if not isinstance(raw_sources, list):
        raise ValueError("sources must be a list for action='cp'")
    sources = [str(s).strip() for s in raw_sources]
    target = str(args.get("target_dir", "")).strip()
    detach = bool(args.get("detach", False))
    _validate_cp_endpoints(sources, target, detach=detach)
    wait = _transfer_wait(args.get("wait_seconds"))
    argv = ["--wait", _format_seconds(wait)]
    if detach:
        argv.append("--detach")
    argv.extend(_exclude_args(args.get("exclude")))
    return [*argv, *sources, target], wait


def _device_transfer_argv(
    args: Mapping[str, Any],
) -> tuple[tuple[str, ...], list[str], float]:
    action = str(args["action"])
    if action == "cp":
        cp_args, wait = _cp_argv(args)
        return ("cp",), cp_args, wait
    transfer_id = _validate_id(str(args.get("transfer_id", "")), "transfer_id")
    if action == "status":
        return ("transfer", "status"), [_JSON_FLAG, transfer_id], 30.0
    return ("transfer", "cancel"), [transfer_id], 30.0


def register_device_link_tools(
    runtime: NikaToolRuntime, runner: DeviceLinkRunner
) -> None:
    """Register the `device_link` node & job management tool."""

    async def _handle(args: Mapping[str, Any], ctx: ToolContext) -> ToolOutcome:
        action = str(args["action"])
        command, rest = _device_link_argv(args)
        res = await runner.run(
            command, rest, max_seconds=30.0, cancel=ctx.cancel
        )
        return _decode_dl_result(res, action=action, timeout_seconds=30.0)

    runtime.register(
        DEVICE_LINK_SPEC,
        _handle,
        refiner=_read_only_refiner(_DEVICE_LINK_READ_ACTIONS),
        actions=DEVICE_LINK_ACTION_SCHEMA,
    )


def register_device_transfer_tools(
    runtime: NikaToolRuntime, runner: DeviceLinkRunner
) -> None:
    """Register the `device_transfer` <=500MB file transfer tool."""

    async def _handle(args: Mapping[str, Any], ctx: ToolContext) -> ToolOutcome:
        action = str(args["action"])
        command, rest, wait = _device_transfer_argv(args)
        budget = 30.0 if action != "cp" else wait + _LOCAL_GRACE_SECONDS
        res = await runner.run(
            command, rest, max_seconds=budget, cancel=ctx.cancel
        )
        return _decode_dl_result(res, action=action, timeout_seconds=budget)

    runtime.register(
        DEVICE_TRANSFER_SPEC,
        _handle,
        refiner=_read_only_refiner(_TRANSFER_READ_ACTIONS),
        actions=DEVICE_TRANSFER_ACTION_SCHEMA,
    )


class DeviceDirectory:
    """Singleflight, short-TTL Device Link catalog for HTTP and ingress."""

    def __init__(self, runner: DeviceLinkRunner | None) -> None:
        self._runner = runner
        self._lock = asyncio.Lock()
        self._cached: dict[str, Any] | None = None
        self._cached_at = 0.0

    async def list_devices(self) -> dict[str, Any]:
        now = time.monotonic()
        if self._cached is not None and (
            now - self._cached_at < DEVICE_CATALOG_CACHE_SECONDS
        ):
            return self._cached
        async with self._lock:
            now = time.monotonic()
            if self._cached is not None and (
                now - self._cached_at < DEVICE_CATALOG_CACHE_SECONDS
            ):
                return self._cached
            payload = await self._fetch()
            self._cached = payload
            self._cached_at = now
            return payload

    async def _fetch(self) -> dict[str, Any]:
        local: dict[str, Any] = {
            "name": "local",
            "label": "本机",
            "online": True,
            "status": "alive",
        }
        if self._runner is None:
            return {
                "available": False,
                "degraded": True,
                "error": "device_link_not_configured",
                "devices": [local],
            }
        try:
            res = await asyncio.wait_for(
                self._runner.run(
                    ("ls",), ("--json",), max_seconds=DEVICE_LS_TIMEOUT_SECONDS
                ),
                timeout=DEVICE_LS_TIMEOUT_SECONDS + 0.2,
            )
        except Exception as exc:
            return {
                "available": False,
                "degraded": True,
                "error": _redact_dl_error(f"{type(exc).__name__}: {exc}"),
                "devices": [local],
            }
        if res.timed_out or res.cancelled or res.returncode != 0:
            reason = (
                "dl ls timed out"
                if res.timed_out
                else (res.stderr.strip() or f"dl ls exited {res.returncode}")
            )
            return {
                "available": False,
                "degraded": True,
                "error": _redact_dl_error(reason),
                "devices": [local],
            }
        try:
            parsed: Any = json.loads(res.stdout)
        except (json.JSONDecodeError, ValueError):
            return {
                "available": False,
                "degraded": True,
                "error": "dl ls returned invalid JSON",
                "devices": [local],
            }
        if isinstance(parsed, Mapping):
            parsed = parsed.get("devices")
        if not isinstance(parsed, list):
            return {
                "available": False,
                "degraded": True,
                "error": "dl ls returned unexpected payload",
                "devices": [local],
            }
        devices: list[dict[str, Any]] = [local]
        seen = {"local"}
        for item in parsed:
            if not isinstance(item, Mapping):
                continue
            name = str(item.get("name") or "").strip()
            if (
                name in seen
                or not DEVICE_NAME_RE.fullmatch(name)
                or name.startswith("-")
            ):
                continue
            seen.add(name)
            status = str(item.get("status") or "unknown")
            entry: dict[str, Any] = {
                "name": name,
                "label": str(item.get("label") or name),
                "online": status == "alive",
                "status": status,
            }
            for key in ("os", "arch", "last_seen"):
                if item.get(key) is not None:
                    entry[key] = item[key]
            devices.append(entry)
        return {"available": True, "degraded": False, "devices": devices}

    async def check_remote(self, device: str) -> str | None:
        """Return an error code when a remote device cannot accept work."""
        if device == "local":
            return None
        payload = await self.list_devices()
        if not payload.get("available"):
            return "device_unavailable"
        for entry in payload.get("devices", ()):
            if entry.get("name") == device:
                return None if entry.get("online") else "device_offline"
        return "unknown_device"
