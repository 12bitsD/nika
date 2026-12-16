"""Bounded DSH package classification, conversion staging, and installation."""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from nika.workspace.workspace import write_text_atomic

from .plugin_types import ConversionPlan, PackageSnapshot
from .skill_install import _validate_skill_md

_CODE_SUFFIXES = frozenset(
    {".py", ".js", ".ts", ".mjs", ".cjs", ".sh", ".ps1", ".exe", ".cmd", ".bat"}
)
_ROLES = frozenset({"main", "coder", "doc_research", "eval", "top_talent"})
_MCP_JSON = "mcp.json"
_SKILL_MD = "SKILL.md"


def _platform_argv(argv: Sequence[str]) -> list[str]:
    if os.name == "nt" and argv and argv[0].lower() == "npx":
        return ["npx.cmd", *argv[1:]]
    return list(argv)


def _namespace(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_]", "_", name.lower()).strip("_")
    return cleaned or "plugin"


def _mcp_server(candidate: Any) -> Mapping[str, Any] | None:
    if not isinstance(candidate, Mapping):
        return None
    server = candidate.get("mcpServers", candidate)
    if not isinstance(server, Mapping):
        return None
    if "command" not in server and len(server) == 1:
        server = next(iter(server.values()))
    if not isinstance(server, Mapping):
        return None
    if server.get("url") or server.get("headers") or server.get("oauth"):
        return None
    return server


def _string_list(value: Any) -> bool:
    return (
        isinstance(value, Sequence)
        and not isinstance(value, (str, bytes))
        and all(isinstance(part, str) for part in value)
    )


def _mcp_argv(server: Mapping[str, Any]) -> list[str] | None:
    command = server.get("command")
    args = server.get("args") or []
    if not _string_list(args):
        return None
    if isinstance(command, str) and command.strip():
        return [command.strip(), *args]
    if _string_list(command) and command:
        return list(command)
    return None


def _static_mcp(
    snapshot: PackageSnapshot,
) -> tuple[list[str], tuple[str, ...]] | None:
    candidates: list[Any] = [
        snapshot.manifest.get("mcpServers"),
        snapshot.manifest.get("mcp"),
    ]
    for filename in (_MCP_JSON, ".mcp.json"):
        raw = snapshot.files.get(filename)
        if raw is not None:
            candidates.append(json.loads(raw))
    for candidate in candidates:
        server = _mcp_server(candidate)
        if server is None:
            continue
        argv = _mcp_argv(server)
        if argv is not None:
            warnings = (
                ("环境变量与凭证未自动迁移，请在 secrets.env 中显式配置",)
                if server.get("env")
                else ()
            )
            return argv, warnings
    return None


def _pure_skill(snapshot: PackageSnapshot) -> str | None:
    if "dsh.client" in snapshot.manifest:
        return None
    skills = [name for name in snapshot.files if name.endswith(_SKILL_MD)]
    if len(skills) != 1:
        return None
    if any(
        Path(name).suffix.lower() in _CODE_SUFFIXES for name in snapshot.files
    ):
        return None
    text = snapshot.files[skills[0]].decode("utf-8")
    if re.search(r"(?m)^disable-model-invocation\s*:\s*true\s*$", text):
        return None
    return skills[0]


def _unsupported(
    snapshot: PackageSnapshot, *, kind: str, summary: str
) -> dict[str, Any]:
    return {
        "ok": True,
        "plan_id": "",
        "kind": kind,
        "name": snapshot.name,
        "version": snapshot.version,
        "summary": summary,
        "warnings": [],
    }


class ConversionManager:
    """Own staged plans and apply only explicitly supported conversions."""

    def __init__(self, home_dir: Path) -> None:
        self._home = home_dir.expanduser().resolve()
        self._plans: dict[str, ConversionPlan] = {}
        self._snapshots: dict[str, PackageSnapshot] = {}

    def _stage_dir(self) -> Path:
        return self._home / "staging" / "plugins" / secrets.token_hex(12)

    def _stage_mcp(
        self,
        snapshot: PackageSnapshot,
        argv: list[str],
        warnings: tuple[str, ...],
    ) -> dict[str, Any]:
        stage = self._stage_dir()
        plan = ConversionPlan(
            plan_id=stage.name,
            kind="mcp_stdio",
            name=snapshot.name,
            version=snapshot.version,
            summary="静态 stdio MCP 配置可转换为 Nika MCP 服务",
            warnings=warnings,
            stage_dir=stage,
        )
        payload = {
            "namespace": _namespace(snapshot.name),
            "command": _platform_argv(argv),
        }
        stage.mkdir(parents=True, exist_ok=False)
        (stage / _MCP_JSON).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self._plans[plan.plan_id] = plan
        return plan.as_dict()

    def _stage_skill(
        self, snapshot: PackageSnapshot, skill_path: str
    ) -> dict[str, Any]:
        stage = self._stage_dir()
        stage.mkdir(parents=True, exist_ok=False)
        target = stage / _SKILL_MD
        target.write_bytes(snapshot.files[skill_path])
        spec = _validate_skill_md(target)
        plan = ConversionPlan(
            plan_id=stage.name,
            kind="skill_doc",
            name=snapshot.name,
            version=snapshot.version,
            summary=f"纯 Skill 文档可安装为 {spec.name}",
            warnings=(),
            stage_dir=stage,
        )
        self._plans[plan.plan_id] = plan
        self._snapshots[plan.plan_id] = snapshot
        return plan.as_dict()

    def review_override(
        self, snapshot: PackageSnapshot, override: Mapping[str, Any]
    ) -> dict[str, Any]:
        kind = str(override.get("kind") or "")
        if kind == "mcp_stdio":
            command = override.get("command")
            if _string_list(command) and command:
                return self._stage_mcp(
                    snapshot,
                    list(command),
                    ("转换指令来自 Nika 市场清单；安装前请核对来源",),
                )
        if kind == "skill_doc":
            skill_path = str(override.get("skill_path") or "")
            if skill_path in snapshot.files:
                prefix = skill_path[: -len(_SKILL_MD)]
                files = {
                    name: data
                    for name, data in snapshot.files.items()
                    if name == skill_path or name.startswith(prefix)
                }
                selected = PackageSnapshot(
                    snapshot.name, snapshot.version, snapshot.manifest, files
                )
                return self._stage_skill(selected, skill_path)
        raise ValueError("迁移清单没有提供受支持的转换内容")

    def review(self, snapshot: PackageSnapshot) -> dict[str, Any]:
        mcp = _static_mcp(snapshot)
        if mcp is not None:
            return self._stage_mcp(snapshot, *mcp)
        skill = _pure_skill(snapshot)
        if skill is not None:
            return self._stage_skill(snapshot, skill)
        if snapshot.manifest.get("bin"):
            return _unsupported(
                snapshot,
                kind="standalone-cli",
                summary="检测到独立 CLI；当前版本仅识别，尚未开放自动安装",
            )
        return _unsupported(
            snapshot,
            kind="native-port-required",
            summary="未发现受支持的静态 MCP 或纯 Skill；需要原生移植或专用 sidecar",
        )

    @staticmethod
    def _roles(raw: Sequence[str]) -> tuple[str, ...]:
        roles = tuple(dict.fromkeys(raw))
        if not roles or any(role not in _ROLES for role in roles):
            raise ValueError("roles 必须包含有效的 Nika 分身名称")
        return roles

    def _install_mcp(
        self, plan: ConversionPlan, roles: Sequence[str]
    ) -> dict[str, Any]:
        payload = json.loads(
            (plan.stage_dir / _MCP_JSON).read_text(encoding="utf-8")
        )
        namespace = str(payload["namespace"])
        command = payload["command"]
        config_path = self._home / "config.toml"
        text = (
            config_path.read_text(encoding="utf-8")
            if config_path.is_file()
            else ""
        )
        current = tomllib.loads(text) if text.strip() else {}
        if namespace in current.get("mcp", {}):
            raise ValueError(f"MCP 服务已存在: {namespace}")
        text = _append_mcp_server(text, namespace=namespace, command=command)
        for role in self._roles(roles):
            existing = (
                current.get("specialists", {}).get(role, {}).get("mcp", [])
            )
            text = _update_specialist_mcp(
                text, role=role, servers=[*existing, namespace]
            )
        write_text_atomic(config_path, text)
        return {
            "ok": True,
            "kind": plan.kind,
            "name": plan.name,
            "version": plan.version,
            "namespace": namespace,
            "destination": str(config_path),
        }

    def _install_skill(
        self, plan: ConversionPlan, roles: Sequence[str]
    ) -> dict[str, Any]:
        self._roles(roles)
        snapshot = self._snapshots[plan.plan_id]
        spec = _validate_skill_md(plan.stage_dir / _SKILL_MD)
        skill_path = next(
            name for name in snapshot.files if name.endswith(_SKILL_MD)
        )
        prefix = skill_path[: -len("SKILL.md")]
        destination = self._home / "skills" / spec.name
        if destination.exists():
            raise ValueError(f"Skill 已存在: {spec.name}")
        for name, data in snapshot.files.items():
            if not name.startswith(prefix):
                continue
            relative = name[len(prefix) :]
            _write_binary_atomic(destination / relative, data)
        return {
            "ok": True,
            "kind": plan.kind,
            "name": plan.name,
            "version": plan.version,
            "skill": spec.name,
            "destination": str(destination),
        }

    def install(self, plan_id: str, roles: Sequence[str]) -> dict[str, Any]:
        plan = self._plans.get(plan_id)
        if plan is None:
            raise ValueError("转换计划不存在或已过期，请重新检查插件")
        if plan.kind == "mcp_stdio":
            return self._install_mcp(plan, roles)
        if plan.kind == "skill_doc":
            return self._install_skill(plan, roles)
        raise ValueError(f"不支持安装的类型: {plan.kind}")


def _write_binary_atomic(target: Path, content: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=target.parent, prefix=".plugin-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
        os.replace(temp_name, target)
        temp_name = ""
    finally:
        if temp_name:
            with suppress(FileNotFoundError):
                os.unlink(temp_name)


def _append_mcp_server(
    text: str, *, namespace: str, command: Sequence[str]
) -> str:
    if re.search(rf"(?m)^\[mcp\.{re.escape(namespace)}\]\s*$", text):
        raise ValueError(f"MCP 服务已存在: {namespace}")
    section = f"[mcp.{namespace}]\ncommand = {json.dumps(list(command), ensure_ascii=False)}\n"
    return text.rstrip() + "\n\n" + section if text.strip() else section


def _update_specialist_mcp(
    text: str, *, role: str, servers: Sequence[str]
) -> str:
    unique = sorted(set(servers))
    value = json.dumps(unique, ensure_ascii=False)
    pattern = re.compile(
        rf"(?ms)^\[specialists\.{re.escape(role)}\]\s*\n(.*?)(?=^\[|\Z)"
    )
    match = pattern.search(text)
    if match is None:
        return text.rstrip() + f"\n\n[specialists.{role}]\nmcp = {value}\n"
    body = match.group(1)
    if re.search(r"(?m)^mcp\s*=", body):
        body = re.sub(r"(?m)^mcp\s*=.*$", f"mcp = {value}", body, count=1)
    else:
        body = body.rstrip() + f"\nmcp = {value}\n"
    return text[: match.start(1)] + body + text[match.end(1) :]
