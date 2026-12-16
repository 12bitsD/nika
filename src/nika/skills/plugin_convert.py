"""Bounded DSH package classification, conversion review, and installation."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import tempfile
import time
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from nika.workspace.workspace import write_text_atomic

from .plugin_types import (
    ConversionPlan,
    PackageSnapshot,
    validate_safe_rel_path,
)
from .skill_install import _SCRIPT_SUFFIXES, _validate_skill_md

_CODE_SUFFIXES = frozenset(
    {".py", ".js", ".ts", ".mjs", ".cjs", ".sh", ".ps1", ".exe", ".cmd", ".bat"}
)
_DOC_SUFFIXES = frozenset(
    {
        ".md",
        ".markdown",
        ".txt",
        ".rst",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".csv",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
    }
)
_EXEC_MAGIC = (b"#!", b"\x7fELF", b"MZ")
_DSH_EXPR_RE = re.compile(
    r"!!(?:js|dsh)(?:[/\s]|$)|<!(?:sh|js)>", re.IGNORECASE
)
_ROLE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PLAN_TTL_SECONDS = 600.0
_MAX_PENDING_PLANS = 32
_MAX_PENDING_BYTES = 64 * 1024 * 1024
_MCP_JSON = "mcp.json"
_SKILL_MD = "SKILL.md"


def _platform_argv(argv: Sequence[str]) -> list[str]:
    if os.name == "nt" and argv and argv[0].lower() == "npx":
        return ["npx.cmd", *argv[1:]]
    return list(argv)


def _namespace(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_]", "_", name.lower()).strip("_")
    return cleaned or "plugin"


def _check_no_dsh(text: str) -> None:
    if _DSH_EXPR_RE.search(text):
        raise ValueError("插件包含不支持的 DSH 表达式")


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
) -> tuple[list[str], tuple[str, ...], Mapping[str, Any]] | None:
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
        if argv is None:
            continue
        try:
            for part in argv:
                _check_no_dsh(part)
        except ValueError:
            return None
        raw_env = server.get("env")
        env: Mapping[str, Any] = raw_env if isinstance(raw_env, Mapping) else {}
        warnings: tuple[str, ...] = (
            ("环境变量与凭证未自动迁移，请在 secrets.env 中显式配置",)
            if env
            else ()
        )
        return argv, warnings, env
    return None


def _select_pure_skill_files(
    snapshot: PackageSnapshot, skill_path: str
) -> dict[str, bytes]:
    if "dsh.client" in snapshot.manifest:
        raise ValueError("包含宿主脚本的插件不能作为纯 Skill 安装")
    if not skill_path.endswith(_SKILL_MD) or skill_path not in snapshot.files:
        raise ValueError("未找到受支持的 SKILL.md")
    prefix = skill_path[: -len(_SKILL_MD)]
    selected: dict[str, bytes] = {}
    for name, data in snapshot.files.items():
        if name != skill_path and not name.startswith(prefix):
            continue
        rel = name[len(prefix) :]
        validate_safe_rel_path(rel)
        base = PurePosixPath(rel).name
        suffix = Path(base).suffix.lower()
        if suffix in _CODE_SUFFIXES or suffix in _SCRIPT_SUFFIXES:
            raise ValueError(f"纯 Skill 不允许包含代码文件: {base}")
        if suffix not in _DOC_SUFFIXES and base not in ("LICENSE", "NOTICE"):
            raise ValueError(f"纯 Skill 仅允许文档与静态资源: {base}")
        if data.startswith(_EXEC_MAGIC):
            raise ValueError(f"纯 Skill 不允许包含可执行文件: {base}")
        if suffix in {
            ".md",
            ".markdown",
            ".txt",
            ".json",
            ".yaml",
            ".yml",
            ".toml",
        }:
            _check_no_dsh(data.decode("utf-8", errors="replace"))
        selected[rel] = data
    text = snapshot.files[skill_path].decode("utf-8")
    if re.search(r"(?m)^disable-model-invocation\s*:\s*true\s*$", text):
        raise ValueError("不支持 disable-model-invocation 的 Skill")
    return selected


def _pure_skill(snapshot: PackageSnapshot) -> str | None:
    skills = [name for name in snapshot.files if name.endswith(_SKILL_MD)]
    if len(skills) != 1:
        return None
    try:
        _select_pure_skill_files(snapshot, skills[0])
    except (ValueError, UnicodeDecodeError):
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
    """Hold bounded, expiring in-memory plans and install once confirmed."""

    def __init__(
        self, home_dir: Path, *, skill_admin: Any | None = None
    ) -> None:
        self._home = home_dir.expanduser().resolve()
        self._skill_admin = skill_admin
        self._plans: dict[str, ConversionPlan] = {}
        self._payloads: dict[str, dict[str, Any]] = {}
        self._created: dict[str, float] = {}

    def _prune(self) -> None:
        now = time.monotonic()
        expired = [
            pid
            for pid, ts in self._created.items()
            if now - ts > _PLAN_TTL_SECONDS
        ]
        for pid in expired:
            self._drop(pid)
        if len(self._plans) > _MAX_PENDING_PLANS:
            oldest = sorted(self._created, key=lambda pid: self._created[pid])
            for pid in oldest[: len(self._plans) - _MAX_PENDING_PLANS]:
                self._drop(pid)
        total = sum(
            sum(len(v) for v in p.get("files", {}).values())
            for p in self._payloads.values()
        )
        if total > _MAX_PENDING_BYTES:
            for pid in sorted(self._created, key=lambda k: self._created[k]):
                total -= sum(
                    len(v)
                    for v in self._payloads.get(pid, {})
                    .get("files", {})
                    .values()
                )
                self._drop(pid)
                if total <= _MAX_PENDING_BYTES:
                    break

    def _drop(self, plan_id: str) -> None:
        self._plans.pop(plan_id, None)
        self._payloads.pop(plan_id, None)
        self._created.pop(plan_id, None)

    def _register(
        self, plan: ConversionPlan, payload: dict[str, Any]
    ) -> dict[str, Any]:
        self._plans[plan.plan_id] = plan
        self._payloads[plan.plan_id] = payload
        self._created[plan.plan_id] = time.monotonic()
        self._prune()
        return plan.as_dict()

    def discard(self, plan_id: str = "") -> dict[str, Any]:
        if plan_id:
            self._drop(plan_id)
        else:
            self._plans.clear()
            self._payloads.clear()
            self._created.clear()
        return {"ok": True}

    def _stage_mcp(
        self,
        snapshot: PackageSnapshot,
        argv: list[str],
        warnings: tuple[str, ...],
        env: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        for part in argv:
            _check_no_dsh(part)
        plan_id = secrets.token_hex(12)
        command = tuple(_platform_argv(argv))
        env_keys = tuple(sorted(str(k) for k in (env or {})))
        plan = ConversionPlan(
            plan_id=plan_id,
            kind="mcp_stdio",
            name=snapshot.name,
            version=snapshot.version,
            summary="静态 stdio MCP 配置可转换为 Nika MCP 服务",
            warnings=warnings,
            stage_dir=self._home / "staging" / "plugins" / plan_id,
            command=command,
            env_keys=env_keys,
        )
        payload = {
            "namespace": _namespace(snapshot.name),
            "command": list(command),
        }
        return self._register(plan, payload)

    def _stage_skill(
        self, snapshot: PackageSnapshot, skill_path: str
    ) -> dict[str, Any]:
        files = _select_pure_skill_files(snapshot, skill_path)
        with tempfile.TemporaryDirectory(prefix="nika-plugin-check-") as tmp:
            target = Path(tmp) / _SKILL_MD
            target.write_bytes(files[_SKILL_MD])
            spec = _validate_skill_md(target)
        plan_id = secrets.token_hex(12)
        plan = ConversionPlan(
            plan_id=plan_id,
            kind="skill_doc",
            name=snapshot.name,
            version=snapshot.version,
            summary=f"纯 Skill 文档可安装为 {spec.name}",
            warnings=(),
            stage_dir=self._home / "staging" / "plugins" / plan_id,
            extra={"skill": spec.name},
        )
        return self._register(plan, {"skill": spec.name, "files": files})

    def review_override(
        self, snapshot: PackageSnapshot, override: Mapping[str, Any]
    ) -> dict[str, Any]:
        kind = str(override.get("kind") or "")
        if kind == "mcp_stdio":
            command = override.get("command")
            if _string_list(command) and command:
                origin = str(override.get("source") or "外部迁移清单")
                return self._stage_mcp(
                    snapshot,
                    list(command),
                    (f"转换指令来自市场清单 {origin}；安装前请核对来源与命令",),
                )
        if kind == "skill_doc":
            skill_path = str(override.get("skill_path") or "")
            if skill_path in snapshot.files:
                return self._stage_skill(snapshot, skill_path)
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
        roles = tuple(dict.fromkeys(r.strip() for r in raw))
        if not roles or any(not _ROLE_RE.fullmatch(role) for role in roles):
            raise ValueError("roles 必须包含有效的 Nika 分身名称")
        return roles

    def _install_mcp(
        self,
        plan: ConversionPlan,
        payload: Mapping[str, Any],
        roles: Sequence[str],
    ) -> dict[str, Any]:
        checked_roles = self._roles(roles)
        namespace = str(payload["namespace"])
        command = payload["command"]
        config_path = self._home / "config.toml"
        text = (
            config_path.read_text(encoding="utf-8")
            if config_path.is_file()
            else ""
        )
        try:
            current: dict[str, Any] = (
                tomllib.loads(text) if text.strip() else {}
            )
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(
                f"config.toml 解析失败，未修改配置: {exc}"
            ) from exc
        # config.py reads `[mcp]` first and falls back to `[mcp_servers]`: keep
        # writing into whichever table already holds the user's MCP servers so
        # legacy `[mcp_servers.*]` entries stay visible.
        if isinstance(current.get("mcp"), Mapping) and current["mcp"]:
            mcp_section = "mcp"
        elif isinstance(current.get("mcp_servers"), Mapping):
            mcp_section = "mcp_servers"
        else:
            mcp_section = "mcp"
        existing_mcp = current.get(mcp_section) or {}
        if not isinstance(existing_mcp, Mapping):
            raise ValueError(f"config.toml 中 [{mcp_section}] 必须是表")
        if namespace in existing_mcp:
            raise ValueError(f"MCP 服务已存在: {namespace}")
        specialists = current.get("specialists") or {}
        if not isinstance(specialists, Mapping):
            raise ValueError("config.toml 中 [specialists] 必须是表")
        role_mcp: dict[str, list[str]] = {}
        for role in checked_roles:
            entry = specialists.get(role) or {}
            if not isinstance(entry, Mapping):
                raise ValueError(
                    f"config.toml 中 [specialists.{role}] 必须是表"
                )
            existing = entry.get("mcp", [])
            if not isinstance(existing, list):
                raise ValueError(f"specialists.{role}.mcp 必须是数组")
            role_mcp[role] = sorted({*existing, namespace})
        rendered = _patch_config_toml(
            text,
            mcp_section=mcp_section,
            namespace=namespace,
            command=list(command),
            role_mcp=role_mcp,
        )
        write_text_atomic(config_path, rendered)
        return {
            "ok": True,
            "kind": plan.kind,
            "name": plan.name,
            "version": plan.version,
            "namespace": namespace,
            "destination": str(config_path),
        }

    def _install_skill(
        self,
        plan: ConversionPlan,
        payload: Mapping[str, Any],
        roles: Sequence[str],
    ) -> dict[str, Any]:
        checked_roles = self._roles(roles)
        skill_name = str(payload["skill"])
        files: Mapping[str, bytes] = payload["files"]
        skills_root = self._home / "skills"
        skills_root.mkdir(parents=True, exist_ok=True)
        destination = skills_root / skill_name
        if destination.exists():
            raise ValueError(f"Skill 已存在: {skill_name}")
        tmp_parent = Path(
            tempfile.mkdtemp(prefix=".plugin-skill-", dir=skills_root)
        )
        try:
            stage_dir = tmp_parent / skill_name
            stage_dir.mkdir()
            for rel, data in files.items():
                parts = validate_safe_rel_path(rel)
                _write_binary_atomic(stage_dir.joinpath(*parts), data)
            try:
                os.replace(stage_dir, destination)
            except OSError as exc:
                raise ValueError(f"Skill 安装失败: {skill_name}") from exc
        finally:
            shutil.rmtree(tmp_parent, ignore_errors=True)
        warnings: list[str] = []
        if self._skill_admin is not None:
            refresh = getattr(self._skill_admin, "refresh", None)
            if callable(refresh):
                refresh()
            set_enabled = getattr(self._skill_admin, "set_enabled", None)
            if callable(set_enabled):
                for role in checked_roles:
                    try:
                        set_enabled(name=skill_name, role=role, enabled=True)
                    except ValueError as exc:
                        warnings.append(str(exc))
        return {
            "ok": True,
            "kind": plan.kind,
            "name": plan.name,
            "version": plan.version,
            "skill": skill_name,
            "destination": str(destination),
            "warnings": warnings,
        }

    def install(self, plan_id: str, roles: Sequence[str]) -> dict[str, Any]:
        self._prune()
        plan = self._plans.get(plan_id)
        payload = self._payloads.get(plan_id)
        if plan is None or payload is None:
            raise ValueError("转换计划不存在或已过期，请重新检查插件")
        if plan.kind == "mcp_stdio":
            result = self._install_mcp(plan, payload, roles)
        elif plan.kind == "skill_doc":
            result = self._install_skill(plan, payload, roles)
        else:
            raise ValueError(f"不支持安装的类型: {plan.kind}")
        self._drop(plan_id)
        return result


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
            Path(temp_name).unlink(missing_ok=True)


def _toml_key(key: str) -> str:
    return (
        key
        if re.fullmatch(r"[A-Za-z0-9_-]+", key)
        else json.dumps(key, ensure_ascii=False)
    )


def _unquote_toml_key(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            return str(json.loads(s))
        except ValueError:
            return s[1:-1]
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1]
    return s


def _section_path(header_inner: str) -> tuple[str, ...]:
    parts: list[str] = []
    buf = ""
    quote = ""
    i = 0
    text = header_inner.strip()
    while i < len(text):
        ch = text[i]
        if quote:
            if quote == '"' and ch == "\\" and i + 1 < len(text):
                buf += text[i : i + 2]
                i += 2
                continue
            if ch == quote:
                quote = ""
            buf += ch
        elif ch in ('"', "'"):
            quote = ch
            buf += ch
        elif ch == ".":
            parts.append(_unquote_toml_key(buf))
            buf = ""
        else:
            buf += ch
        i += 1
    if buf.strip():
        parts.append(_unquote_toml_key(buf))
    return tuple(parts)


def _scan_toml(text: str) -> tuple[bytearray, list[int]]:
    """Mark code characters (outside strings/comments) and bracket depth."""
    n = len(text)
    code = bytearray(n)
    depth_at = [0] * n
    depth = 0
    i = 0
    while i < n:
        ch = text[i]
        if ch == "#":
            nl = text.find("\n", i)
            i = n if nl < 0 else nl
            continue
        if text.startswith('"""', i) or text.startswith("'''", i):
            quote = text[i : i + 3]
            basic = quote[0] == '"'
            i += 3
            while i < n:
                if basic and text[i] == "\\":
                    i += 2
                    continue
                if text.startswith(quote, i):
                    i += 3
                    while i < n and text[i] == quote[0]:
                        i += 1
                    break
                i += 1
            continue
        if ch == '"' or ch == "'":
            basic = ch == '"'
            quote = ch
            i += 1
            while i < n:
                c = text[i]
                if basic and c == "\\":
                    i += 2
                    continue
                if c == quote or c == "\n":
                    i += 1
                    break
                i += 1
            continue
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth = max(0, depth - 1)
        code[i] = 1
        depth_at[i] = depth
        i += 1
    return code, depth_at


def _table_spans(
    text: str,
) -> list[tuple[tuple[str, ...], bool, int, int]]:
    """Return (table_path, is_array_table, body_start, body_end) per header.

    Headers are recognized lexically at line start when bracket depth moves
    0->1 (`[table]`) or 0->2 (`[[array_of_tables]]`), so `[`/`]` inside quoted
    keys never confuse table boundaries.
    """
    code, depth_at = _scan_toml(text)
    lines = text.splitlines(keepends=True)
    headers: list[tuple[tuple[str, ...], bool, int, int]] = []
    offset = 0
    for line in lines:
        stripped = line.lstrip(" \t")
        col = len(line) - len(stripped)
        pos = offset + col
        if (
            stripped.startswith("[")
            and pos < len(text)
            and code[pos]
            and depth_at[pos] == 1
        ):
            is_array = (
                pos + 1 < len(text)
                and text[pos + 1] == "["
                and bool(code[pos + 1])
                and depth_at[pos + 1] == 2
            )
            close_rel = -1
            for j in range(col + 1, len(line)):
                gpos = offset + j
                if code[gpos] and depth_at[gpos] == 0:
                    close_rel = j
                    break
            if close_rel > col and not any(
                code[offset + k] and text[offset + k] not in "\r\n"
                for k in range(close_rel + 1, len(line))
            ):
                inner_start = col + (2 if is_array else 1)
                inner_end = close_rel - (1 if is_array else 0)
                headers.append(
                    (
                        _section_path(line[inner_start:inner_end]),
                        is_array,
                        offset,
                        offset + len(line),
                    )
                )
        offset += len(line)
    spans: list[tuple[tuple[str, ...], bool, int, int]] = []
    for idx, (path, is_array, _h_start, body_start) in enumerate(headers):
        body_end = headers[idx + 1][2] if idx + 1 < len(headers) else len(text)
        spans.append((path, is_array, body_start, body_end))
    return spans


def _replace_key_in_span(body: str, key: str, new_line: str) -> str | None:
    """Replace a top-level bare/quoted key (incl. multi-line arrays) in a table."""
    code, depth_at = _scan_toml(body)
    quoted_double = json.dumps(key, ensure_ascii=False)
    alternatives = [re.escape(key), re.escape(quoted_double)]
    if "'" not in key:
        alternatives.append(re.escape(f"'{key}'"))
    pattern = re.compile(rf"(?m)^([ \t]*)(?:{'|'.join(alternatives)})[ \t]*=")
    match: re.Match[str] | None = None
    for candidate in pattern.finditer(body):
        # Quoted keys are lexed as strings (code==0), so anchor on the '='
        # sign that follows the key: it is always outside quotes at depth 0.
        eq_pos = candidate.end() - 1
        if code[eq_pos] and depth_at[eq_pos] == 0:
            match = candidate
            break
    if match is None:
        return None
    m = match
    pos = m.end()
    while pos < len(body):
        if code[pos] and body[pos] == "\n" and depth_at[pos] == 0:
            break
        pos += 1
    end = pos + 1 if pos < len(body) and body[pos] == "\n" else pos
    indent = m.group(1)
    return (
        body[: m.start()] + indent + new_line.rstrip("\n") + "\n" + body[end:]
    )


def _patch_config_toml(
    text: str,
    *,
    mcp_section: str,
    namespace: str,
    command: list[str],
    role_mcp: Mapping[str, list[str]],
) -> str:
    """Apply targeted, comment-preserving edits and verify with tomllib."""
    orig = tomllib.loads(text)
    spans = _table_spans(text)
    orig_specialists = orig.get("specialists")
    if orig_specialists is not None and not isinstance(
        orig_specialists, Mapping
    ):
        raise ValueError(
            "config.toml 中 specialists 不是表结构（例如使用了 [[specialists]] "
            "数组表），请改为 [specialists.<role>] 表头后再安装插件"
        )
    edits: list[tuple[int, int, str]] = []
    for role, values in role_mcp.items():
        target = ("specialists", role)
        header = "[" + ".".join(_toml_key(p) for p in target) + "]"
        line = f"mcp = {json.dumps(values, ensure_ascii=False)}"
        found = False
        for path, is_array, start, end in spans:
            if path == target and not is_array:
                body = text[start:end]
                replaced = _replace_key_in_span(body, "mcp", line)
                new_body = (
                    replaced if replaced is not None else line + "\n" + body
                )
                edits.append((start, end, new_body))
                found = True
                break
        if not found:
            if (
                isinstance(orig_specialists, Mapping)
                and role in orig_specialists
            ):
                raise ValueError(
                    f"config.toml 中 specialists.{role} 已用点号键、内联表或数组表定义，"
                    f"请改为 {header} 表头后再安装插件"
                )
            edits.append((len(text), len(text), f"\n{header}\n{line}\n"))
    mcp_header = f"[{_toml_key(mcp_section)}.{_toml_key(namespace)}]"
    mcp_line = f"command = {json.dumps(command, ensure_ascii=False)}"
    edits.append((len(text), len(text), f"\n{mcp_header}\n{mcp_line}\n"))
    out = text
    for start, end, replacement in sorted(
        edits, key=lambda e: e[0], reverse=True
    ):
        out = out[:start] + replacement + out[end:]
    if out and not out.endswith("\n"):
        out += "\n"
    try:
        parsed = tomllib.loads(out)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(
            "config.toml 写入后解析失败，请检查是否用点号键或内联表重复定义了表"
        ) from exc
    servers = parsed.get(mcp_section) or {}
    if not isinstance(servers, Mapping) or namespace not in servers:
        raise ValueError("config.toml 写入校验失败")
    specialists = parsed.get("specialists")
    for role, values in role_mcp.items():
        entry = (
            specialists.get(role) if isinstance(specialists, Mapping) else None
        )
        if not isinstance(entry, Mapping) or entry.get("mcp") != values:
            raise ValueError(
                f"config.toml 写入校验失败: specialists.{role}.mcp 未生效"
            )
    return out
