"""Nika CLI composition root: check, backup, export, recover, serve.

Spec / Ownership:
- Composition root: reads os.environ once in run_cli and passes env explicitly.
- Single-source subcommand dispatch via argparse set_defaults(handler=...).
- Shared _atomic_output context manager owns symlink denial, 0o600 temp files,
  and atomic os.replace for both SQLite backups and redacted JSONL exports.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import inspect
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Any

import httpx
from nextloop import (
    CandidateRequest,
    ModelProvider,
    ModelResponse,
    SkillRegistry,
    SQLiteEventStore,
    ToolConfig,
)

from .attachments import (
    AsrTranscriber,
    AttachmentStore,
    OpenAiWhisperTranscriber,
)
from .auth import SingleUserAuth, write_auth_hash
from .config import (
    NikaConfig,
    ensure_nika_home,
    load_nika_config,
    load_secrets_env,
    validate_colima_mount_paths,
)
from .contracts import verify_nextloop_version
from .db import NikaLedger, TaskRecord
from .dreaming import DreamingEngine, make_model_analyzer
from .eval_runner import (
    build_http_client,
    build_openai_provider,
    load_provider_settings,
)
from .events import OutputEventBus
from .extensions import YomiExtensionEngine
from .feishu import (
    FeishuAdapter,
    FeishuTransport,
    LarkApiFeishuTransport,
    RecordedFeishuTransport,
)
from .feishu_doc import (
    FeishuDocTransport,
    LarkCliFeishuDocTransport,
    register_feishu_doc_tools,
)
from .feishu_live import (
    FeishuAppCredentials,
    FeishuStateSyncListener,
    FeishuWsBridge,
    load_feishu_credentials,
    parse_feishu_multimodal_message,
    parse_lark_card_action,
)
from .http_app import HttpDaemonDeps, NikaHttpServer
from .lark_tools import register_lark_cli_tools
from .mcp_bridge import build_nextloop_mcp_configs
from .models import RoutingModelProvider, configured_model_alias
from .packs import SpecialistPack, load_specialist_packs
from .pocket import (
    PocketAdapter,
    PocketAdapterDeps,
    PocketRpcClient,
    register_pocket_tools,
)
from .sandbox import SandboxManager, register_sandbox_tools
from .scheduler import ORCHESTRATION_TOOLS, NikaScheduler, SchedulerDeps
from .schedules import ScheduleRunner, register_schedule_tools
from .sessions import iter_surface_messages, register_session_tools
from .tools import NikaToolRuntime
from .trace_tools import purge_eligible_threads, register_trace_tools
from .wiki import WikiMount, register_wiki_tools
from .wiki_registry import WikiRegistry, register_wiki_registry_tools
from .workspace import WorkspaceMount, register_workspace_tools

ALL_DECLARED_TOOLS = (
    "wiki",
    "wiki_locate",
    "wiki_read",
    "wiki_propose_or_write",
    "read",
    "write",
    "edit",
    "grep",
    "bash",
    "sandbox_bash",
    "git_host_push",
    "feishu_doc",
    "lark_read",
    "lark_full",
    "pocket",
    "session_ctl",
    "search_trace",
    "schedule_ctl",
    *ORCHESTRATION_TOOLS,
)

REDACT_TOKEN_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{12,}"
    r"|(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|gh[pousr]_[A-Za-z0-9_]{16,}"
    r"|github_pat_[A-Za-z0-9_]{16,}"
    r"|xox[baprs]-[A-Za-z0-9-]{12,}"
    r"|AIza[0-9A-Za-z_-]{30,})",
    re.IGNORECASE,
)

_SECRET_KEY_PATTERN = (
    r"(?:[A-Za-z_][A-Za-z0-9_]*"
    r"(?:_API_KEY|_SECRET|_SECRET_KEY|_TOKEN|_PASSWORD|_ENCRYPT_KEY)"
    r"|token|access_token|refresh_token|callback_token|verification_token"
    r"|encrypt_key|api_key|secret|app_secret|client_secret|password"
    r"|accessToken|refreshToken|callbackToken|verificationToken|encryptKey"
    r"|apiKey|appSecret|clientSecret)"
)

REDACT_KV_RE = re.compile(
    rf'("{_SECRET_KEY_PATTERN}"\s*:\s*")((?:\\.|[^"\\])*)(")',
    re.IGNORECASE,
)

REDACT_ENV_KV_RE = re.compile(
    rf"(?P<prefix>(?<![A-Za-z0-9_])(?:export\s+)?(?P<quote>[\"']?)"
    rf"{_SECRET_KEY_PATTERN}"
    r"(?P=quote))(?P<spacing>\s*(?:=|:)\s*)"
    r"(?P<value>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'"
    r"|[^\r\n,;#\"'\]\}]+?(?=\s+#|\r?$|[\"'\]\},;]))",
    re.IGNORECASE | re.MULTILINE,
)

_CliHandler = Callable[[argparse.Namespace, Mapping[str, str]], int]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ServeSpec:
    """Resolved paths and bind address for `nika serve`."""

    repo: Path
    db_path: Path
    cfg_path: Path
    home_dir: Path
    extensions_dir: Path
    host: str
    port: int


@dataclass
class _ServeResources:
    clients: list[httpx.AsyncClient] = field(default_factory=list)
    ledger: NikaLedger | None = None
    store: SQLiteEventStore | None = None
    sched: NikaScheduler | None = None
    server: NikaHttpServer | None = None
    listener: FeishuStateSyncListener | None = None
    ws_bridge: FeishuWsBridge | None = None
    sandbox: SandboxManager | None = None
    yomi: YomiExtensionEngine | None = None
    poll_task: asyncio.Task[None] | None = None
    hup_registered: bool = False
    active_provider: ModelProvider | None = None
    provider_http: httpx.AsyncClient | None = None
    provider_cleanup_tasks: set[asyncio.Task[None]] = field(
        default_factory=set
    )
    config_reload_tasks: set[asyncio.Task[None]] = field(
        default_factory=set
    )


@dataclass
class _ConfiguredServeRuntime:
    sandbox: SandboxManager
    wiki_registry: WikiRegistry | None
    runtime: NikaToolRuntime
    packs: dict[Any, SpecialistPack]
    specialist_tools: dict[str, frozenset[str]]
    specialist_mcp_configs: dict[str, tuple[ToolConfig, ...]]


class _NoopRecoveryProvider:
    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del request, attempt, cancel
        raise RuntimeError("Offline recover does not invoke live LLM turns")


class _FailClosedTransport:
    def __init__(
        self, reason: str = "Offline recover has no live outbound transport"
    ) -> None:
        self._reason = reason

    async def send_card(self, channel_id: str, text: str) -> str:
        del channel_id, text
        raise RuntimeError(self._reason)

    async def patch_card(self, card_id: str, text: str) -> None:
        del card_id, text
        raise RuntimeError(self._reason)

    async def reply_comment(
        self, doc_token: str, comment_id: str, text: str
    ) -> str:
        del doc_token, comment_id, text
        raise RuntimeError(self._reason)


def _redact_secrets(text: str) -> str:
    """Scrub bearer tokens and JSON, shell, env, or YAML secret fields."""
    step1 = REDACT_TOKEN_RE.sub("[REDACTED]", text)
    step2 = REDACT_KV_RE.sub(r"\1[REDACTED]\3", step1)

    def _replace_env_secret(match: re.Match[str]) -> str:
        value = match.group("value")
        redacted = (
            f"{value[0]}[REDACTED]{value[0]}"
            if value[:1] in ('"', "'")
            else "[REDACTED]"
        )
        return f"{match.group('prefix')}{match.group('spacing')}{redacted}"

    return REDACT_ENV_KV_RE.sub(_replace_env_secret, step2)


@contextmanager
def _atomic_output(target: Path, prefix: str) -> Iterator[Path]:
    """Yield a 0o600 temp path in target.parent, then atomically replace target."""
    if target.is_symlink():
        raise PermissionError(f"Refusing symlink output target: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_str = tempfile.mkstemp(
        prefix=prefix, suffix=".tmp", dir=target.parent
    )
    os.close(fd)
    os.chmod(tmp_str, 0o600)
    tmp_path = Path(tmp_str)
    try:
        yield tmp_path
        if target.is_symlink():
            raise PermissionError(f"Refusing symlink output target: {target}")
        os.replace(tmp_path, target)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise


def _probe_cmd_ok(argv: Sequence[str]) -> bool:
    try:
        proc = subprocess.run(
            list(argv), capture_output=True, text=True, timeout=5
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


async def _check_serve_assembly(
    repo_root: Path,
    cfg_path: Path,
    db_path: Path,
    env: Mapping[str, str],
) -> dict[str, Any]:
    cfg = load_nika_config(cfg_path)
    merged_env = {
        **load_secrets_env(cfg.runtime.home_dir / "secrets.env"),
        **dict(env),
    }
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    callback_http = httpx.AsyncClient(timeout=15.0)
    configured: _ConfiguredServeRuntime | None = None
    provider: ModelProvider | None = None
    provider_http: httpx.AsyncClient | None = None
    try:
        _select_feishu_transport(cfg, merged_env)
        configured = _build_configured_serve_runtime(
            repo_root=repo_root,
            cfg=cfg,
            store=store,
            ledger=ledger,
            yomi=YomiExtensionEngine(cfg.runtime.extensions_dir),
            env=merged_env,
            callback_http=callback_http,
        )
        if cfg.providers and cfg.models:
            provider, _ = _build_routing_provider_graph(
                cfg, merged_env, ledger
            )
        else:
            legacy_path = Path(
                merged_env.get(
                    "NIKA_PROVIDER_CONFIG",
                    str(repo_root / ".local" / "eval_provider.json"),
                )
            )
            settings = load_provider_settings(merged_env, legacy_path)
            provider_http = build_http_client(settings)
            provider = build_openai_provider(settings, provider_http)
        available = _serve_available_tool_names(configured.runtime)
        disabled = {
            tool: _tool_backend_hint(tool)
            for tool in ALL_DECLARED_TOOLS
            if tool not in available
        }
        return {
            "specialists": sorted(str(k) for k in configured.packs),
            "tools": sorted(available),
            "disabled_tools": disabled,
        }
    finally:
        if provider is not None:
            await _close_model_provider(provider)
        if provider_http is not None:
            await provider_http.aclose()
        if configured is not None:
            await configured.sandbox.close_all()
        await callback_http.aclose()
        store.close()
        await ledger.close()


def _resolve_check_config_path(
    ns: argparse.Namespace, env: Mapping[str, str]
) -> Path | None:
    cfg_arg = str(getattr(ns, "config", "") or "")
    if cfg_arg:
        return Path(cfg_arg).expanduser()
    home = env.get("NIKA_HOME", "~/.nika").strip() or "~/.nika"
    candidate = Path(home).expanduser() / "config.toml"
    return candidate if candidate.is_file() else None


def _cmd_check(ns: argparse.Namespace, env: Mapping[str, str]) -> int:
    """Validate the production serve assembly and local boot prerequisites."""
    repo_root, db_path = Path(ns.repo_root), Path(ns.db)
    verify_nextloop_version()
    cfg_path = _resolve_check_config_path(ns, env)
    mount_errors: list[str] = []
    assembly: dict[str, Any] = {}
    assembly_error = ""
    if cfg_path is not None:
        cfg = load_nika_config(cfg_path)
        mount_errors = validate_colima_mount_paths(
            (
                *cfg.sandbox.workspace_roots,
                cfg.sandbox.scratch_root,
                cfg.runtime.attachments_dir,
            )
        )
        try:
            assembly = asyncio.run(
                _check_serve_assembly(repo_root, cfg_path, db_path, env)
            )
        except Exception as exc:
            assembly_error = str(exc)
    else:
        packs = load_specialist_packs(
            repo_root / "specialists",
            available_tools=ALL_DECLARED_TOOLS,
            shared_skills_dir=repo_root / "skills",
        )
        assembly = {"specialists": sorted(str(k) for k in packs)}
        asyncio.run(NikaLedger(db_path).close())
    failed = bool(mount_errors or assembly_error)
    payload: dict[str, Any] = {
        "status": "error" if failed else "ok",
        "nextloop": pkg_version("nextloop"),
        "db": str(db_path),
        "mount_errors": mount_errors,
        **assembly,
    }
    if assembly_error:
        payload["assembly_error"] = assembly_error
    print(json.dumps(payload, ensure_ascii=False))
    return 1 if failed else 0


async def _status_db_snapshot(
    db_path: Path, day: str
) -> tuple[dict[str, Any], str | None]:
    ledger = NikaLedger(db_path)
    try:
        usage = await ledger.daily_usage_summary(day)
        latest_dreamed_at = await ledger.latest_dreamed_at()
        return usage, latest_dreamed_at
    finally:
        await ledger.close()


def _memory_git_head(mem_dir: Path | None) -> str:
    if mem_dir is None or not (mem_dir / ".git").exists():
        return ""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=mem_dir,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _cmd_status(ns: argparse.Namespace, env: Mapping[str, str]) -> int:
    """Print structured JSON runtime health: DB, usage, Docker, and memory."""
    del env
    cfg_path = Path(ns.config).expanduser() if ns.config else None
    cfg = load_nika_config(cfg_path)
    db_path = Path(ns.db).expanduser() if ns.db else cfg.runtime.db_path
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    usage: dict[str, Any] = {"day_utc": day, "calls": 0, "est_cost_usd": 0.0}
    latest_dreamed_at: str | None = None
    if db_path.is_file():
        usage, latest_dreamed_at = asyncio.run(
            _status_db_snapshot(db_path, day)
        )
    mem_head = _memory_git_head(cfg.runtime.memory_dir)
    docker_ok = _probe_cmd_ok(["docker", "info", "--format", "{{.ID}}"])
    alerts: list[str] = []
    if (
        cfg.budget.daily_warn_usd > 0
        and float(usage.get("est_cost_usd", 0.0)) >= cfg.budget.daily_warn_usd
    ):
        alerts.append("daily_budget_exceeded")
    if not docker_ok:
        alerts.append("docker_unavailable")
    print(
        json.dumps(
            {
                "status": "ok",
                "nextloop": pkg_version("nextloop"),
                "db_exists": db_path.is_file(),
                "docker_ready": docker_ok,
                "memory_head": mem_head,
                "daily_usage": usage,
                "latest_dreamed_at": latest_dreamed_at,
                "alerts": alerts,
            },
            ensure_ascii=False,
        )
    )
    return 0


def _cmd_auth(ns: argparse.Namespace, env: Mapping[str, str]) -> int:
    """Initialize or reset single-user Web/PWA auth.json (0o600)."""
    home = ensure_nika_home(Path(ns.home))
    password = (
        str(ns.password or "").strip()
        or env.get("NIKA_AUTH_PASSWORD", "").strip()
        or getpass.getpass("Nika Web password (min 8 chars): ")
    )
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters")
    auth_file = write_auth_hash(home / "auth.json", password)
    print(
        json.dumps(
            {
                "status": "ok",
                "action": str(ns.auth_action),
                "auth_file": str(auth_file),
            }
        )
    )
    return 0


def _cmd_reload(ns: argparse.Namespace, env: Mapping[str, str]) -> int:
    """Send SIGHUP to a running Nika daemon via its PID file."""
    del env
    pid_file = Path(ns.pid_file).expanduser()
    if not pid_file.is_file():
        print(json.dumps({"status": "error", "reason": "pid_file_missing"}))
        return 1
    pid = int(pid_file.read_text(encoding="utf-8").strip())
    os.kill(pid, signal.SIGHUP)
    print(json.dumps({"status": "ok", "pid": pid, "signal": "SIGHUP"}))
    return 0


def _resolve_db_path(raw_db: str, home_dir: Path) -> Path:
    if raw_db.strip():
        return Path(raw_db).expanduser().resolve()
    cfg = load_nika_config(home_dir / "config.toml")
    return cfg.runtime.db_path.expanduser().resolve()


def _cmd_backup(ns: argparse.Namespace, env: Mapping[str, str]) -> int:
    """Run online SQLite backup, integrity_check, optional memory bundle."""
    del env
    db_path = _resolve_db_path(ns.db, Path(ns.home).expanduser())
    out_path = Path(ns.out)
    if not db_path.is_file():
        raise FileNotFoundError(f"Source DB missing: {db_path}")
    if out_path.is_symlink():
        raise PermissionError(f"Refusing symlink backup target: {out_path}")
    if db_path.resolve() == out_path.resolve():
        raise ValueError(f"Refusing in-place self-backup: {out_path}")
    with _atomic_output(out_path, ".nika-bak-") as tmp_path:
        with (
            closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as s,
            closing(sqlite3.connect(str(tmp_path))) as dst,
        ):
            s.backup(dst)
            check = dst.execute("PRAGMA integrity_check").fetchone()
        if not (check and check[0] == "ok"):
            raise RuntimeError(f"Backup verification failed: {check}")
    bundle_out = ""
    raw_mem = getattr(ns, "memory_dir", "")
    if raw_mem:
        mem_dir = Path(raw_mem).expanduser().resolve()
        if (mem_dir / ".git").exists():
            bundle_path = out_path.with_suffix(out_path.suffix + ".memory.bundle")
            subprocess.run(
                ["git", "bundle", "create", str(bundle_path), "--all"],
                cwd=mem_dir,
                check=True,
                capture_output=True,
                text=True,
            )
            os.chmod(bundle_path, 0o600)
            bundle_out = str(bundle_path)
    print(
        json.dumps(
            {
                "status": "ok",
                "backup": str(out_path),
                "memory_bundle": bundle_out,
            }
        )
    )
    return 0


async def _export_task_row(
    store: SQLiteEventStore, task: TaskRecord
) -> dict[str, Any]:
    events = await store.load_surface(task.session_id)
    msgs = [
        {"role": role, "content": _redact_secrets(content)}
        for _, _, role, content in iter_surface_messages(
            events, exclude_working_context=False
        )
    ]
    return {
        "task_id": task.task_id,
        "session_id": task.session_id,
        "specialist": str(task.specialist),
        "status": task.status.value,
        "report_status": task.report_status.value if task.report_status else "",
        "messages": msgs,
    }


_SPECIALIST_EXPORT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _write_grouped_jsonl(
    out_dir: Path, rows: Sequence[dict[str, Any]]
) -> dict[str, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    grouped: dict[str, list[str]] = {}
    for row in rows:
        specialist = str(row["specialist"])
        if not _SPECIALIST_EXPORT_NAME_RE.fullmatch(specialist):
            raise ValueError(f"Unsafe specialist name for export: {specialist!r}")
        grouped.setdefault(specialist, []).append(
            json.dumps(row, ensure_ascii=False)
        )
    counts: dict[str, int] = {}
    for spec, lines in grouped.items():
        with _atomic_output(out_dir / f"{spec}.jsonl", f".{spec}-") as tmp_path:
            tmp_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        counts[spec] = len(lines)
    return counts


async def _export_async(db_path: Path, out_dir: Path) -> dict[str, int]:
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    try:
        tasks = await ledger.list_settled_tasks()
        rows = [await _export_task_row(store, t) for t in tasks]
        written = await asyncio.to_thread(_write_grouped_jsonl, out_dir, rows)
        for thread_key in {t.thread_key for t in tasks}:
            await ledger.mark_thread_exported(thread_key)
        return written
    finally:
        store.close()
        await ledger.close()


def _cmd_export(ns: argparse.Namespace, env: Mapping[str, str]) -> int:
    """Export secret-redacted settled trajectories grouped by specialist."""
    del env
    db_path = _resolve_db_path(ns.db, Path(ns.home).expanduser())
    counts = asyncio.run(_export_async(db_path, Path(ns.out)))
    print(json.dumps({"status": "ok", "exported": counts}))
    return 0


async def _recover_offline_async(
    repo_root: Path, db_path: Path
) -> dict[str, int]:
    packs = load_specialist_packs(
        repo_root / "specialists",
        available_tools=ALL_DECLARED_TOOLS,
        shared_skills_dir=repo_root / "skills",
    )
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    sched: NikaScheduler | None = None
    try:
        tx: FeishuTransport = _FailClosedTransport()
        sched = NikaScheduler(
            SchedulerDeps(
                ledger=ledger,
                store=store,
                provider=_NoopRecoveryProvider(),
                runtime=NikaToolRuntime(),
                packs=packs,
                feishu_transport=tx,
            )
        )
        rep = await sched.recover_offline()
    finally:
        if sched is not None:
            await sched.close()
        store.close()
        await ledger.close()
    return {
        "redelivered": rep.redelivered,
        "failed_interrupted": rep.failed_interrupted,
        "resumed_queued": rep.resumed_queued,
    }


def _cmd_recover(ns: argparse.Namespace, env: Mapping[str, str]) -> int:
    """Run offline ledger/store recovery with fail-closed provider & transport."""
    del env
    db_path = _resolve_db_path(ns.db, Path(ns.home).expanduser())
    summary = asyncio.run(
        _recover_offline_async(Path(ns.repo_root), db_path)
    )
    print(json.dumps({"status": "ok", "recovery": summary}))
    return 0


def _build_optional_pocket(
    env: Mapping[str, str],
    http_client: httpx.AsyncClient,
    tx: FeishuTransport,
) -> PocketAdapter | None:
    secret = env.get("NIKA_POCKET_WEBHOOK_SECRET", "").strip()
    if not secret:
        return None
    return PocketAdapter(
        PocketAdapterDeps(
            webhook_secret=secret,
            http_client=http_client,
            feishu_transport=tx,
            owner_dm_channel=env.get("NIKA_OWNER_DM_CHANNEL", ""),
            allowed_callback_origin=env.get("NIKA_POCKET_CALLBACK_ORIGIN", ""),
        )
    )


def _select_feishu_transport(
    cfg: NikaConfig, env: Mapping[str, str] | None = None
) -> tuple[FeishuTransport, FeishuAppCredentials | None]:
    source = cfg.feishu.credentials_source.strip().lower()
    feishu_env = env or {}
    env_expects_feishu = any(
        feishu_env.get(key, "").strip()
        for key in ("NIKA_FEISHU_ALLOWLIST", "NIKA_OWNER_DM_CHANNEL")
    )
    if source in ("none", "disabled") and not env_expects_feishu:
        return (
            _FailClosedTransport(
                "Feishu is disabled by credentials_source='none'"
            ),
            None,
        )
    if source == "recorded":
        return RecordedFeishuTransport(), None
    if source not in ("lark_cli", "none", "disabled"):
        raise ValueError(
            f"Unsupported feishu.credentials_source '{source}'; "
            "use 'lark_cli', 'recorded', or 'none'"
        )
    config_path = cfg.feishu.lark_cli_config.expanduser()
    if not config_path.is_file():
        raise FileNotFoundError(
            f"Feishu credentials are required but {config_path} is missing. "
            "Configure [feishu].lark_cli_config and lark-cli auth, set "
            "credentials_source='recorded' explicitly for dev/test, or use "
            "credentials_source='none' for a pure-Web deployment."
        )
    try:
        credentials = load_feishu_credentials(config_path)
    except Exception as exc:
        raise ValueError(
            f"Unable to load Feishu credentials from {config_path}: {exc}"
        ) from exc
    transport = LarkApiFeishuTransport(
        credentials.app_id, credentials.app_secret
    )
    return transport, credentials


def _feishu_allowlist(
    cfg: NikaConfig,
    credentials: FeishuAppCredentials | None,
    env: Mapping[str, str],
) -> frozenset[str]:
    configured = {
        x.strip()
        for x in env.get("NIKA_FEISHU_ALLOWLIST", "").split(",")
        if x.strip()
    }
    owner = cfg.feishu.owner_open_id or (
        credentials.owner_open_id if credentials is not None else ""
    )
    if owner:
        configured.add(owner)
    return frozenset(configured)


def _configured_asr(
    cfg: NikaConfig, env: Mapping[str, str]
) -> AsrTranscriber | None:
    provider = cfg.providers.get(cfg.asr.provider)
    if provider is None:
        return None
    api_key = env.get(provider.api_key_env, "").strip()
    if not api_key:
        return None
    return OpenAiWhisperTranscriber(
        base_url=provider.base_url,
        api_key=api_key,
        model_id=cfg.asr.model_id,
    )


def _build_feishu_ws_bridge(
    *,
    credentials: FeishuAppCredentials,
    scheduler: NikaScheduler,
    transport: LarkApiFeishuTransport,
    attachments: AttachmentStore,
    allowlist: frozenset[str],
    asr: AsrTranscriber | None,
) -> FeishuWsBridge:
    adapter = FeishuAdapter(scheduler=scheduler, allowlist=allowlist)

    async def _on_message(payload: Mapping[str, Any]) -> None:
        raw_event = payload.get("event")
        event = raw_event if isinstance(raw_event, Mapping) else payload
        sender = event.get("sender")
        sender_id = (
            sender.get("sender_id") if isinstance(sender, Mapping) else None
        )
        actor_id = (
            str(sender_id.get("open_id", "")).strip()
            if isinstance(sender_id, Mapping)
            else ""
        )
        message = event.get("message")
        if (
            not actor_id
            or actor_id not in allowlist
            or not isinstance(message, Mapping)
        ):
            return
        inbound = await parse_feishu_multimodal_message(
            message,
            actor_id=actor_id,
            attachments=attachments,
            fetcher=transport.fetch_resource,
            asr=asr,
        )
        if inbound is not None:
            await adapter.handle_event(inbound)

    async def _on_card_action(payload: Mapping[str, Any]) -> None:
        action = parse_lark_card_action(payload)
        if (
            action is None
            or not allowlist
            or action.actor_id not in allowlist
        ):
            return
        await scheduler.apply_control(action)

    return FeishuWsBridge(
        credentials=credentials,
        on_message=_on_message,
        on_card_action=_on_card_action,
    )


def _configured_ws_bridge(
    *,
    cfg: NikaConfig,
    credentials: FeishuAppCredentials | None,
    scheduler: NikaScheduler,
    transport: FeishuTransport,
    attachments: AttachmentStore,
    allowlist: frozenset[str],
    env: Mapping[str, str],
) -> FeishuWsBridge | None:
    if credentials is None or not isinstance(
        transport, LarkApiFeishuTransport
    ):
        return None
    return _build_feishu_ws_bridge(
        credentials=credentials,
        scheduler=scheduler,
        transport=transport,
        attachments=attachments,
        allowlist=allowlist,
        asr=_configured_asr(cfg, env),
    )


def _build_serve_http(
    sched: NikaScheduler,
    pocket_adapter: PocketAdapter | None,
    env: Mapping[str, str],
    *,
    bus: OutputEventBus,
    ledger: NikaLedger,
    auth: SingleUserAuth | None,
    attachments: AttachmentStore,
    status_provider: Callable[[], dict[str, Any]],
    feishu_allowlist: frozenset[str] = frozenset(),
) -> NikaHttpServer:
    if pocket_adapter is not None:
        pocket_adapter.bind_scheduler(sched)
    raw_allow = env.get("NIKA_FEISHU_ALLOWLIST", "")
    allow = feishu_allowlist | frozenset(
        x.strip() for x in raw_allow.split(",") if x.strip()
    )
    return NikaHttpServer(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(scheduler=sched, allowlist=allow),
            pocket_adapter=pocket_adapter,
            feishu_verification_token=env.get("NIKA_FEISHU_VERIFY_TOKEN", ""),
            feishu_encrypt_key=env.get("NIKA_FEISHU_ENCRYPT_KEY", ""),
            event_bus=bus,
            auth=auth,
            scheduler=sched,
            ledger=ledger,
            attachments=attachments,
            status_provider=status_provider,
        )
    )


async def _wait_stop_signal() -> None:
    stop_ev = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_ev.set)
    try:
        await stop_ev.wait()
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)


def _load_serve_assets(
    spec: _ServeSpec, cfg: NikaConfig
) -> tuple[SingleUserAuth | None, str, Path | None, WikiRegistry | None]:
    home_dir = ensure_nika_home(spec.home_dir)
    auth_file = home_dir / "auth.json"
    auth = SingleUserAuth.from_file(auth_file) if auth_file.is_file() else None
    rl_path = spec.repo / "specialists" / "_shared" / "RED_LINES.md"
    red_lines = rl_path.read_text(encoding="utf-8") if rl_path.is_file() else ""
    mem_dir = (
        cfg.runtime.memory_dir if cfg.runtime.memory_dir.is_dir() else None
    )
    wiki_reg = WikiRegistry(cfg.wikis) if cfg.wikis else None
    (home_dir / "nika.pid").write_text(str(os.getpid()), encoding="utf-8")
    return auth, red_lines, mem_dir, wiki_reg


async def _log_budget_alert(total: float, warn: float) -> None:
    logger.warning("Daily model budget exceeded: $%.6f >= $%.6f", total, warn)


def _build_routing_provider_graph(
    config: NikaConfig, env: Mapping[str, str], ledger: NikaLedger
) -> tuple[RoutingModelProvider, Callable[[str], ModelProvider]]:
    main = RoutingModelProvider.from_config(
        config,
        env,
        specialist="main",
        usage_recorder=ledger.record_usage,
        budget_alert=_log_budget_alert,
    )
    if not main.has_usable_backend():
        raise ValueError("No usable model backend for specialist 'main'")
    providers: dict[str, ModelProvider] = {"main": main}

    def _resolve(specialist: str) -> ModelProvider:
        cached = providers.get(specialist)
        if cached is not None:
            return cached
        created = main.for_specialist(
            specialist, configured_model_alias(config, specialist)
        )
        providers[specialist] = created
        return created

    return main, _resolve


async def _close_model_provider(provider: ModelProvider) -> None:
    close_fn = getattr(provider, "close", None)
    if close_fn is None:
        close_fn = getattr(provider, "aclose", None)
    if close_fn is None:
        return
    result = close_fn()
    if inspect.isawaitable(result):
        await result


async def _close_replaced_provider(
    provider: ModelProvider | None, client: httpx.AsyncClient | None
) -> None:
    try:
        if provider is not None:
            await _close_model_provider(provider)
    finally:
        if client is not None:
            await client.aclose()


async def _retire_serve_runtime(
    provider: ModelProvider | None,
    client: httpx.AsyncClient | None,
    wait_for: Sequence[asyncio.Task[None]],
    sandbox: SandboxManager | None,
) -> None:
    try:
        if wait_for:
            await asyncio.gather(*wait_for, return_exceptions=True)
        await _close_replaced_provider(provider, client)
    finally:
        if sandbox is not None:
            await sandbox.close_all()


def _track_replaced_provider(
    resources: _ServeResources,
    provider: ModelProvider | None,
    client: httpx.AsyncClient | None,
    *,
    wait_for: Sequence[asyncio.Task[None]] = (),
    sandbox: SandboxManager | None = None,
) -> None:
    if provider is None and client is None and sandbox is None:
        return
    if client is not None:
        with suppress(ValueError):
            resources.clients.remove(client)

    async def _cleanup() -> None:
        try:
            await _retire_serve_runtime(provider, client, wait_for, sandbox)
        except Exception:
            logger.exception("Failed to retire replaced serve runtime")

    task = asyncio.create_task(_cleanup())
    resources.provider_cleanup_tasks.add(task)
    task.add_done_callback(resources.provider_cleanup_tasks.discard)


async def _stop_serve_background(
    resources: _ServeResources, loop: asyncio.AbstractEventLoop
) -> None:
    if resources.hup_registered:
        loop.remove_signal_handler(signal.SIGHUP)
    if resources.poll_task is not None:
        resources.poll_task.cancel()
        await asyncio.gather(resources.poll_task, return_exceptions=True)
    if resources.ws_bridge is not None:
        await asyncio.to_thread(resources.ws_bridge.stop)
    if resources.listener is not None:
        await resources.listener.stop()
    for task in tuple(resources.config_reload_tasks):
        task.cancel()
    if resources.config_reload_tasks:
        await asyncio.gather(
            *tuple(resources.config_reload_tasks), return_exceptions=True
        )


async def _close_serve_runtime(resources: _ServeResources, port: int) -> None:
    if resources.yomi is not None:
        await resources.yomi.run_lifecycle_hook("daemon_down", {"port": port})
    if resources.server is not None:
        await resources.server.close()
    if resources.sched is not None:
        await resources.sched.close()
    if resources.sandbox is not None:
        await resources.sandbox.close_all()
    if resources.active_provider is not None:
        await _close_model_provider(resources.active_provider)
    if resources.provider_cleanup_tasks:
        await asyncio.gather(
            *tuple(resources.provider_cleanup_tasks), return_exceptions=True
        )


async def _close_serve_storage(resources: _ServeResources) -> None:
    if resources.store is not None:
        resources.store.close()
    if resources.ledger is not None:
        await resources.ledger.close()
    for client in reversed(resources.clients):
        await client.aclose()


async def _shutdown_serve(
    resources: _ServeResources,
    loop: asyncio.AbstractEventLoop,
    spec: _ServeSpec,
) -> None:
    await _stop_serve_background(resources, loop)
    await _close_serve_runtime(resources, spec.port)
    await _close_serve_storage(resources)
    _remove_owned_pid(spec.home_dir)


def _remove_owned_pid(home_dir: Path) -> None:
    pid_file = home_dir / "nika.pid"
    try:
        owner = pid_file.read_text(encoding="utf-8").strip()
    except OSError:
        return
    if owner == str(os.getpid()):
        with suppress(OSError):
            pid_file.unlink()


async def _refresh_status_health(
    status_state: dict[str, Any], mem_dir: Path | None, ledger: NikaLedger
) -> None:
    docker_ready, memory_head, latest_dreamed_at = await asyncio.gather(
        asyncio.to_thread(
            _probe_cmd_ok, ["docker", "info", "--format", "{{.ID}}"]
        ),
        asyncio.to_thread(_memory_git_head, mem_dir),
        ledger.latest_dreamed_at(),
    )
    status_state.update(
        docker_ready=docker_ready,
        memory_head=memory_head,
        latest_dreamed_at=latest_dreamed_at,
    )


def _build_dreaming_engine(
    *,
    cfg: NikaConfig,
    ledger: NikaLedger,
    store: SQLiteEventStore,
    memory_dir: Path | None,
    wiki_registry: WikiRegistry | None,
    main_routing: RoutingModelProvider | None,
    fallback_provider: ModelProvider,
) -> DreamingEngine | None:
    if memory_dir is None:
        return None
    provider = fallback_provider
    if main_routing is not None:
        alias = (
            "dreaming"
            if "dreaming" in cfg.models
            and "dreaming" not in cfg.specialists
            else configured_model_alias(cfg, "dreaming")
        )
        candidate = main_routing.for_specialist("dreaming", alias)
        if candidate.has_usable_backend():
            provider = candidate
    return DreamingEngine(
        ledger=ledger,
        store=store,
        memory_dir=memory_dir,
        analyzer=make_model_analyzer(provider),
        wiki_registry=wiki_registry,
    )


def _feishu_ws_connected(bridge: FeishuWsBridge | None) -> bool:
    return bridge is not None and bridge.connected


class _ServeMaintenance:
    def __init__(
        self,
        *,
        cfg: NikaConfig,
        ledger: NikaLedger,
        store: SQLiteEventStore,
        attachments: AttachmentStore,
        dreaming: DreamingEngine | None,
    ) -> None:
        self._cfg = cfg
        self._ledger = ledger
        self._store = store
        self._attachments = attachments
        self._dreaming = dreaming
        self._last_housekeeping_at: datetime | None = None
        self._last_poll_at: datetime | None = None
        self._last_nightly_day = ""

    def reconfigure(
        self, cfg: NikaConfig, dreaming: DreamingEngine | None
    ) -> None:
        self._cfg = cfg
        self._dreaming = dreaming

    async def poll(self, *, now: datetime | None = None) -> None:
        current = now or datetime.now(UTC)
        if self._housekeeping_due(current):
            await asyncio.to_thread(self._attachments.prune_expired)
            await purge_eligible_threads(
                self._ledger,
                self._store,
                self._attachments,
                retention_days=self._cfg.runtime.archive_purge_retention_days,
            )
            self._last_housekeeping_at = current
        if self._dreaming is not None:
            await self._poll_dreaming(current)
        self._last_poll_at = current

    def _housekeeping_due(self, now: datetime) -> bool:
        return (
            self._last_housekeeping_at is None
            or now - self._last_housekeeping_at >= timedelta(hours=1)
        )

    async def _poll_dreaming(self, now: datetime) -> None:
        assert self._dreaming is not None
        catchup = await self._dreaming.run_if_catchup_due(
            now=now,
            max_age_hours=self._cfg.dreaming.catchup_max_age_hours,
        )
        if catchup is not None:
            return
        undreamed = await self._ledger.list_undreamed_threads(limit=None)
        if await self._run_nightly_if_due(now, len(undreamed)):
            return
        if not undreamed:
            return
        activities: list[datetime] = []
        for thread in undreamed:
            activity = datetime.fromisoformat(
                thread.updated_at.replace("Z", "+00:00")
            )
            if activity.tzinfo is None:
                activity = activity.replace(tzinfo=UTC)
            activities.append(activity)
        idle_for = now - max(activities)
        if idle_for >= timedelta(
            seconds=self._cfg.dreaming.idle_trigger_seconds
        ):
            await self._dreaming.run_once(now_iso=now.isoformat())

    async def _run_nightly_if_due(
        self, now: datetime, pending_threads: int
    ) -> bool:
        assert self._dreaming is not None
        day = now.date().isoformat()
        if self._last_nightly_day == day:
            return False
        configured = datetime.strptime(
            self._cfg.dreaming.nightly_time, "%H:%M"
        ).time()
        target = datetime.combine(now.date(), configured).replace(
            tzinfo=now.tzinfo or UTC
        )
        previous = self._last_poll_at
        if now < target or (previous is not None and previous >= target):
            return False
        if pending_threads:
            await self._dreaming.run_once(now_iso=now.isoformat())
        self._last_nightly_day = day
        return True


def _lark_cli_available() -> bool:
    return shutil.which("lark-cli") is not None


def _register_configured_wiki_tools(
    runtime: NikaToolRuntime,
    cfg: NikaConfig,
    wiki_registry: WikiRegistry | None,
) -> None:
    if "work" in cfg.wikis and "personal" in cfg.wikis:
        register_wiki_tools(
            runtime,
            WikiMount(
                work=cfg.wikis["work"].root_path,
                personal=cfg.wikis["personal"].root_path,
                scratch_roots=(cfg.sandbox.scratch_root,),
            ),
            extra_read_roots=(
                *cfg.sandbox.workspace_roots,
                cfg.sandbox.scratch_root,
            ),
        )
    if wiki_registry is not None:
        register_wiki_registry_tools(runtime, wiki_registry)


def _register_configured_pocket_tools(
    runtime: NikaToolRuntime,
    env: Mapping[str, str],
    callback_http: httpx.AsyncClient,
) -> None:
    base_url = env.get("NIKA_POCKET_BASE_URL", "").strip()
    token = env.get("NIKA_POCKET_TOKEN", "").strip()
    if bool(base_url) != bool(token):
        raise ValueError(
            "NIKA_POCKET_BASE_URL and NIKA_POCKET_TOKEN must be set together"
        )
    if base_url and token:
        register_pocket_tools(
            runtime, PocketRpcClient(base_url, token, callback_http)
        )


def _register_configured_feishu_doc_tools(
    runtime: NikaToolRuntime,
    *,
    lark_cli_available: bool | None,
    transport: FeishuDocTransport | None,
) -> None:
    doc_transport = transport
    cli_available = (
        _lark_cli_available()
        if lark_cli_available is None
        else lark_cli_available
    )
    if doc_transport is None and cli_available:
        doc_transport = LarkCliFeishuDocTransport()
    if doc_transport is not None:
        register_feishu_doc_tools(runtime, doc_transport)


def _assemble_serve_tool_runtime(
    *,
    cfg: NikaConfig,
    store: SQLiteEventStore,
    ledger: NikaLedger,
    sandbox: SandboxManager,
    wiki_registry: WikiRegistry | None,
    yomi: YomiExtensionEngine,
    env: Mapping[str, str],
    callback_http: httpx.AsyncClient,
    lark_cli_available: bool | None = None,
    feishu_doc_transport: FeishuDocTransport | None = None,
) -> NikaToolRuntime:
    runtime = NikaToolRuntime()
    register_session_tools(runtime, store, ledger)
    register_trace_tools(runtime, ledger)
    register_schedule_tools(runtime, ledger)
    register_lark_cli_tools(runtime)
    register_sandbox_tools(
        runtime,
        sandbox,
        specialist_profiles={
            name: route.sandbox_profile
            for name, route in cfg.specialists.items()
        },
    )
    if cfg.sandbox.workspace_roots:
        register_workspace_tools(
            runtime,
            WorkspaceMount(
                roots=cfg.sandbox.workspace_roots,
                scratch_roots=(cfg.sandbox.scratch_root,),
            ),
        )
    _register_configured_wiki_tools(runtime, cfg, wiki_registry)
    _register_configured_feishu_doc_tools(
        runtime,
        lark_cli_available=lark_cli_available,
        transport=feishu_doc_transport,
    )
    _register_configured_pocket_tools(runtime, env, callback_http)
    yomi.bind_runtime(runtime)
    yomi.register_dynamic_tools(runtime)
    return runtime


def _serve_available_tool_names(runtime: NikaToolRuntime) -> frozenset[str]:
    return frozenset(
        (
            *(spec.name for spec in runtime.catalog()),
            *ORCHESTRATION_TOOLS,
            "skill_view",
            "read_tool_result",
        )
    )


def _load_serve_packs(
    repo_root: Path,
    runtime: NikaToolRuntime,
    cfg: NikaConfig | None = None,
) -> dict[Any, SpecialistPack]:
    available = _serve_available_tool_names(runtime)
    shared_skills_dir = repo_root / "skills"
    packs = load_specialist_packs(
        repo_root / "specialists",
        available_tools=ALL_DECLARED_TOOLS,
        shared_skills_dir=shared_skills_dir,
    )
    narrowed: dict[Any, SpecialistPack] = {}
    for key, pack in packs.items():
        route = (
            cfg.specialists.get(str(pack.specialist))
            if cfg is not None
            else None
        )
        effective = (
            frozenset(route.tools)
            if route is not None and route.tools
            else pack.tools & available
        )
        enabled_skills: list[str] = []
        skill_dirs: list[Path] = []
        for declared in pack.skills:
            skill_dir = shared_skills_dir / declared
            specs = SkillRegistry([skill_dir]).list()
            required = {
                tool for spec in specs for tool in spec.requires_tools
            }
            if required <= effective and required <= available:
                enabled_skills.append(declared)
                skill_dirs.append(skill_dir)
        registry = (
            SkillRegistry(
                skill_dirs,
                available_tools=tuple(
                    sorted(effective | {"skill_view", "read_tool_result"})
                ),
            )
            if skill_dirs
            else None
        )
        narrowed[key] = replace(
            pack,
            tools=effective,
            skills=tuple(enabled_skills),
            skill_registry=registry,
        )
    return narrowed


def _tool_backend_hint(tool: str) -> str:
    if tool in {"read", "write", "edit", "grep", "bash"}:
        return "configure sandbox.workspace_roots"
    if tool == "wiki":
        return "configure both [wiki.work] and [wiki.personal]"
    if tool in {"wiki_locate", "wiki_read", "wiki_propose_or_write"}:
        return "configure at least one [wiki.<name>] repository"
    if tool == "feishu_doc":
        return "install and authenticate lark-cli"
    if tool == "pocket":
        return "set both NIKA_POCKET_BASE_URL and NIKA_POCKET_TOKEN"
    return "register its backend or remove it from the specialist route"


def _serve_specialist_tools(
    cfg: NikaConfig, runtime: NikaToolRuntime
) -> dict[str, frozenset[str]]:
    available = _serve_available_tool_names(runtime)
    overrides: dict[str, frozenset[str]] = {}
    errors: list[str] = []
    for name, route in cfg.specialists.items():
        if not route.tools:
            continue
        configured = frozenset(route.tools)
        missing = sorted(configured - available)
        if missing:
            hints = sorted({_tool_backend_hint(tool) for tool in missing})
            errors.append(
                f"specialists.{name}.tools unavailable: {', '.join(missing)} "
                f"({'; '.join(hints)})"
            )
        overrides[name] = configured
    if errors:
        raise ValueError(
            "Configured specialist tools lack required backends:\n"
            + "\n".join(errors)
        )
    return overrides


def _build_configured_serve_runtime(
    *,
    repo_root: Path,
    cfg: NikaConfig,
    store: SQLiteEventStore,
    ledger: NikaLedger,
    yomi: YomiExtensionEngine,
    env: Mapping[str, str],
    callback_http: httpx.AsyncClient,
    lark_cli_available: bool | None = None,
    feishu_doc_transport: FeishuDocTransport | None = None,
) -> _ConfiguredServeRuntime:
    wiki_registry = WikiRegistry(cfg.wikis) if cfg.wikis else None
    sandbox = SandboxManager.from_config(
        cfg.sandbox,
        attachments_dir=cfg.runtime.attachments_dir,
    )
    runtime = _assemble_serve_tool_runtime(
        cfg=cfg,
        store=store,
        ledger=ledger,
        sandbox=sandbox,
        wiki_registry=wiki_registry,
        yomi=yomi,
        env=env,
        callback_http=callback_http,
        lark_cli_available=lark_cli_available,
        feishu_doc_transport=feishu_doc_transport,
    )
    packs = _load_serve_packs(repo_root, runtime, cfg)
    specialist_tools = _serve_specialist_tools(cfg, runtime)
    specialist_mcp_configs = {
        name: build_nextloop_mcp_configs(
            cfg.mcp_servers, allowed_names=route.mcp
        )
        for name, route in cfg.specialists.items()
        if route.mcp
    }
    return _ConfiguredServeRuntime(
        sandbox=sandbox,
        wiki_registry=wiki_registry,
        runtime=runtime,
        packs=packs,
        specialist_tools=specialist_tools,
        specialist_mcp_configs=specialist_mcp_configs,
    )


async def _serve_async(spec: _ServeSpec, env: Mapping[str, str]) -> int:
    """Boot clients, ledger, packs, recovery, and HTTP daemon until stopped."""
    cfg = load_nika_config(spec.home_dir / "config.toml")
    auth, red_lines, mem_dir, wiki_reg = await asyncio.to_thread(
        _load_serve_assets, spec, cfg
    )
    clients: list[httpx.AsyncClient] = []
    resources = _ServeResources(clients=clients)
    loop = asyncio.get_running_loop()
    try:
        merged_env = {
            **load_secrets_env(spec.home_dir / "secrets.env"),
            **dict(env),
        }
        use_routing = bool(cfg.providers and cfg.models)
        settings = (
            None
            if use_routing
            else load_provider_settings(merged_env, spec.cfg_path)
        )
        cb_http = httpx.AsyncClient(timeout=15.0)
        clients.append(cb_http)
        provider_http: httpx.AsyncClient | None = None
        if settings is not None:
            provider_http = build_http_client(settings)
            clients.append(provider_http)

        ledger = NikaLedger(spec.db_path)
        resources.ledger = ledger
        store: SQLiteEventStore | None = None
        sched: NikaScheduler | None = None
        server: NikaHttpServer | None = None
        listener: FeishuStateSyncListener | None = None
        ws_bridge: FeishuWsBridge | None = None
        sandbox: SandboxManager | None = None
        yomi: YomiExtensionEngine | None = None
        poll_task: asyncio.Task[None] | None = None
        hup_registered = False
        try:
            store = SQLiteEventStore(str(spec.db_path))
            bus = OutputEventBus(ledger)
            atts = AttachmentStore(
                cfg.runtime.attachments_dir,
                ttl_days=cfg.runtime.attachments_ttl_days,
            )
            tx, feishu_credentials = _select_feishu_transport(cfg, merged_env)
            allowlist = _feishu_allowlist(cfg, feishu_credentials, merged_env)
            listener = FeishuStateSyncListener(bus=bus, transport=tx)
            yomi = YomiExtensionEngine(spec.extensions_dir)
            status_state: dict[str, Any] = {
                "latest_dreamed_at": None,
                "docker_ready": False,
                "memory_head": "",
                "config_reloads": 0,
                "feishu_live": feishu_credentials is not None,
            }
            configured = _build_configured_serve_runtime(
                repo_root=spec.repo,
                cfg=cfg,
                store=store,
                ledger=ledger,
                yomi=yomi,
                env=merged_env,
                callback_http=cb_http,
            )
            sandbox = configured.sandbox
            resources.sandbox = sandbox
            wiki_reg = configured.wiki_registry
            runtime = configured.runtime
            packs = configured.packs
            specialist_tools = configured.specialist_tools
            specialist_mcp_configs = configured.specialist_mcp_configs
            await yomi.run_lifecycle_hook("daemon_up", {"port": spec.port})

            p_adapter = _build_optional_pocket(merged_env, cb_http, tx)
            provider_resolver: Callable[[str], ModelProvider] | None = None
            main_routing: RoutingModelProvider | None = None
            if use_routing:
                main_routing, provider_resolver = _build_routing_provider_graph(
                    cfg, merged_env, ledger
                )
                resources.active_provider = main_routing
            else:
                assert settings is not None and provider_http is not None
                resources.active_provider = build_openai_provider(
                    settings, provider_http
                )
                resources.provider_http = provider_http
            assert resources.active_provider is not None
            dreaming = _build_dreaming_engine(
                cfg=cfg,
                ledger=ledger,
                store=store,
                memory_dir=mem_dir,
                wiki_registry=wiki_reg,
                main_routing=main_routing,
                fallback_provider=resources.active_provider,
            )
            sched = NikaScheduler(
                SchedulerDeps(
                    ledger=ledger,
                    store=store,
                    provider=resources.active_provider,
                    provider_resolver=provider_resolver,
                    runtime=runtime,
                    packs=packs,
                    feishu_transport=tx,
                    on_feishu_card_created=listener.register_card,
                    shared_skills_dir=spec.repo / "skills",
                    pocket_callback_sender=(
                        p_adapter.deliver_callback if p_adapter else None
                    ),
                    event_bus=bus,
                    memory_dir=mem_dir,
                    red_lines=red_lines,
                    specialist_tools=specialist_tools,
                    specialist_mcp_configs=specialist_mcp_configs,
                )
            )
            schedule_runner = ScheduleRunner(
                ledger,
                sched.ingest,
                owner_dm_channel=merged_env.get("NIKA_OWNER_DM_CHANNEL", ""),
            )
            ws_bridge = _configured_ws_bridge(
                cfg=cfg,
                credentials=feishu_credentials,
                scheduler=sched,
                transport=tx,
                attachments=atts,
                allowlist=allowlist,
                env=merged_env,
            )
            maintenance = _ServeMaintenance(
                cfg=cfg,
                ledger=ledger,
                store=store,
                attachments=atts,
                dreaming=dreaming,
            )
            reload_lock = asyncio.Lock()

            async def _poll_schedules() -> None:
                while True:
                    try:
                        await schedule_runner.poll_due()
                        await _refresh_status_health(
                            status_state, mem_dir, ledger
                        )
                        async with reload_lock:
                            await maintenance.poll()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("Schedule polling failed")
                    await asyncio.sleep(30.0)

            def _status_provider() -> dict[str, Any]:
                return {
                    "status": "ok",
                    "db": str(spec.db_path),
                    "db_ready": True,
                    "feishu_ws": _feishu_ws_connected(ws_bridge),
                    "schedule_runner_running": bool(
                        poll_task is not None and not poll_task.done()
                    ),
                    **status_state,
                }

            async def _reload_config_async() -> None:
                assert sched is not None
                async with reload_lock:
                    previous_provider = resources.active_provider
                    previous_http = resources.provider_http
                    previous_sandbox = resources.sandbox
                    previous_tasks = tuple(sched._bg_tasks)
                    next_provider: ModelProvider | None = None
                    next_http: httpx.AsyncClient | None = None
                    next_configured: _ConfiguredServeRuntime | None = None
                    try:
                        next_cfg = load_nika_config(
                            spec.home_dir / "config.toml"
                        )
                        next_env = {
                            **load_secrets_env(spec.home_dir / "secrets.env"),
                            **dict(env),
                        }
                        next_configured = _build_configured_serve_runtime(
                            repo_root=spec.repo,
                            cfg=next_cfg,
                            store=store,
                            ledger=ledger,
                            yomi=yomi,
                            env=next_env,
                            callback_http=cb_http,
                        )
                        next_resolver: Callable[[str], ModelProvider] | None = (
                            None
                        )
                        if next_cfg.providers and next_cfg.models:
                            next_provider, next_resolver = (
                                _build_routing_provider_graph(
                                    next_cfg, next_env, ledger
                                )
                            )
                        else:
                            next_settings = load_provider_settings(
                                next_env, spec.cfg_path
                            )
                            next_http = build_http_client(next_settings)
                            clients.append(next_http)
                            next_provider = build_openai_provider(
                                next_settings, next_http
                            )
                        assert next_provider is not None
                        next_dreaming = _build_dreaming_engine(
                            cfg=next_cfg,
                            ledger=ledger,
                            store=store,
                            memory_dir=mem_dir,
                            wiki_registry=next_configured.wiki_registry,
                            main_routing=(
                                next_provider
                                if isinstance(
                                    next_provider, RoutingModelProvider
                                )
                                else None
                            ),
                            fallback_provider=next_provider,
                        )
                    except Exception:
                        _track_replaced_provider(
                            resources,
                            next_provider,
                            next_http,
                            sandbox=(
                                next_configured.sandbox
                                if next_configured is not None
                                else None
                            ),
                        )
                        logger.exception(
                            "Failed to reload Nika config; keeping current"
                        )
                        return
                    assert next_provider is not None
                    deps = sched._deps
                    next_configured.runtime.handoff_sessions_from(deps.runtime)
                    deps.runtime = next_configured.runtime
                    deps.packs = next_configured.packs
                    deps.specialist_tools = next_configured.specialist_tools
                    deps.specialist_mcp_configs = (
                        next_configured.specialist_mcp_configs
                    )
                    sched._register_orchestration_tools()
                    resources.active_provider = next_provider
                    resources.provider_http = next_http
                    resources.sandbox = next_configured.sandbox
                    sched.set_provider(next_provider)
                    sched.set_provider_resolver(next_resolver)
                    maintenance.reconfigure(next_cfg, next_dreaming)
                    _track_replaced_provider(
                        resources,
                        previous_provider,
                        previous_http,
                        wait_for=previous_tasks,
                        sandbox=previous_sandbox,
                    )
                    status_state["config_reloads"] += 1

            def _reload_config() -> None:
                task = asyncio.create_task(_reload_config_async())
                resources.config_reload_tasks.add(task)
                task.add_done_callback(resources.config_reload_tasks.discard)

            await _refresh_status_health(status_state, mem_dir, ledger)
            server = _build_serve_http(
                sched,
                p_adapter,
                merged_env,
                bus=bus,
                ledger=ledger,
                auth=auth,
                attachments=atts,
                status_provider=_status_provider,
                feishu_allowlist=allowlist,
            )
            listener.start()
            loop.add_signal_handler(signal.SIGHUP, _reload_config)
            hup_registered = True
            await sched.recover()
            bound = await server.start(spec.host, spec.port)
            if ws_bridge is not None:
                ws_bridge.start(loop)
            poll_task = asyncio.create_task(_poll_schedules())
            print(json.dumps({"status": "serving", "port": bound}), flush=True)
            await _wait_stop_signal()
        finally:
            resources.ledger = ledger
            resources.store = store
            resources.sched = sched
            resources.server = server
            resources.listener = listener
            resources.ws_bridge = ws_bridge
            resources.yomi = yomi
            resources.poll_task = poll_task
            resources.hup_registered = hup_registered
    finally:
        await _shutdown_serve(resources, loop, spec)
    return 0


def _cmd_serve(ns: argparse.Namespace, env: Mapping[str, str]) -> int:
    """Parse serve config paths and run the HTTP webhook daemon."""
    repo = Path(ns.repo_root).resolve()
    home_dir = Path(env.get("NIKA_HOME", "~/.nika")).expanduser()
    spec = _ServeSpec(
        repo=repo,
        db_path=_resolve_db_path(ns.db, home_dir),
        cfg_path=Path(
            env.get(
                "NIKA_PROVIDER_CONFIG",
                str(repo / ".local" / "eval_provider.json"),
            )
        ),
        home_dir=home_dir,
        extensions_dir=home_dir / "extensions",
        host=str(ns.host),
        port=int(ns.port),
    )
    return asyncio.run(_serve_async(spec, env))


def _build_parser(env: Mapping[str, str]) -> argparse.ArgumentParser:
    """Build single-source argparse subcommands bound directly to handlers."""
    default_repo = str(Path(__file__).resolve().parents[2])
    default_db = env.get("NIKA_DB_PATH", ".local/nika.db")
    parser = argparse.ArgumentParser(prog="nika")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_chk = sub.add_parser("check")
    p_chk.add_argument("--repo-root", default=default_repo)
    p_chk.add_argument("--db", default=default_db)
    p_chk.add_argument("--config", default="")
    p_chk.set_defaults(handler=_cmd_check)

    p_st = sub.add_parser("status")
    p_st.add_argument("--config", default="")
    p_st.add_argument("--db", default="")
    p_st.set_defaults(handler=_cmd_status)

    p_auth = sub.add_parser("auth")
    p_auth.add_argument("auth_action", choices=["init", "reset"])
    p_auth.add_argument("--home", default=env.get("NIKA_HOME", "~/.nika"))
    p_auth.add_argument("--password", default="")
    p_auth.set_defaults(handler=_cmd_auth)

    p_rel = sub.add_parser("reload")
    p_rel.add_argument(
        "--pid-file",
        default=str(Path(env.get("NIKA_HOME", "~/.nika")) / "nika.pid"),
    )
    p_rel.set_defaults(handler=_cmd_reload)

    p_bak = sub.add_parser("backup")
    p_bak.add_argument("--db", default="")
    p_bak.add_argument("--home", default=env.get("NIKA_HOME", "~/.nika"))
    p_bak.add_argument("--out", required=True)
    p_bak.add_argument("--memory-dir", default="")
    p_bak.set_defaults(handler=_cmd_backup)

    p_exp = sub.add_parser("export")
    p_exp.add_argument("--db", default="")
    p_exp.add_argument("--home", default=env.get("NIKA_HOME", "~/.nika"))
    p_exp.add_argument("--out", required=True)
    p_exp.set_defaults(handler=_cmd_export)

    p_rec = sub.add_parser("recover")
    p_rec.add_argument("--repo-root", default=default_repo)
    p_rec.add_argument("--db", default="")
    p_rec.add_argument("--home", default=env.get("NIKA_HOME", "~/.nika"))
    p_rec.set_defaults(handler=_cmd_recover)

    p_srv = sub.add_parser("serve")
    p_srv.add_argument("--repo-root", default=default_repo)
    p_srv.add_argument("--db", default=env.get("NIKA_DB_PATH", ""))
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8787)
    p_srv.set_defaults(handler=_cmd_serve)
    return parser


def run_cli(
    argv: Sequence[str] | None = None,
    env_override: Mapping[str, str] | None = None,
) -> int:
    """CLI entrypoint: read env once, parse args, invoke bound subcommand."""
    env = dict(os.environ) if env_override is None else dict(env_override)
    ns = _build_parser(env).parse_args(list(argv) if argv is not None else None)
    handler: _CliHandler = ns.handler
    return handler(ns, env)


def main() -> None:
    raise SystemExit(run_cli())
