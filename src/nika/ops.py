"""Operational CLI commands and shared filesystem/database safeguards."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import warnings
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Any

import httpx
from nextloop import (
    CandidateRequest,
    ModelProvider,
    ModelResponse,
    SQLiteEventStore,
)

from .auth import write_auth_hash
from .config import (
    HomeLayout,
    ensure_nika_home,
    home_layout,
    load_nika_config,
    load_secrets_env,
)
from .contracts import verify_nextloop_version
from .daemon.assembly import (
    ALL_DECLARED_TOOLS,
    ConfiguredServeRuntime,
    _build_routing_provider_graph,
    _FailClosedTransport,
    _feishu_allowlist,
    _select_feishu_transport,
    _serve_available_tool_names,
    _tool_backend_hint,
    build_configured_serve_runtime,
)
from .daemon.lifecycle import (
    _close_model_provider,
    _memory_git_head,
)
from .db import NikaLedger
from .eval.runner import (
    build_http_client,
    build_openai_provider,
    load_provider_settings,
)
from .extensions import FilesystemExtensionEngine
from .feishu import FeishuTransport, LarkApiFeishuTransport
from .packs import load_specialist_packs
from .scheduler import NikaScheduler, SchedulerDeps
from .tools import NikaToolRuntime

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _CliEnv:
    values: Mapping[str, str]

    @property
    def home(self) -> HomeLayout:
        raw = self.values.get("NIKA_HOME", "~/.nika").strip() or "~/.nika"
        return home_layout(raw)

    @property
    def db_path(self) -> str:
        return self.values.get("NIKA_DB_PATH", "").strip()

    @property
    def provider_config(self) -> str:
        return self.values.get("NIKA_PROVIDER_CONFIG", "").strip()

    @property
    def auth_password(self) -> str:
        return self.values.get("NIKA_AUTH_PASSWORD", "").strip()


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


async def _check_serve_assembly(
    repo_root: Path,
    cfg_path: Path,
    db_path: Path,
    env: Mapping[str, str],
) -> dict[str, Any]:
    cfg = load_nika_config(cfg_path)
    merged_env = {
        **load_secrets_env(home_layout(cfg.runtime.home_dir).secrets_path),
        **dict(env),
    }
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    callback_http = httpx.AsyncClient(timeout=15.0)
    configured: ConfiguredServeRuntime | None = None
    provider: ModelProvider | None = None
    provider_http: httpx.AsyncClient | None = None
    try:
        feishu_tx, feishu_creds = _select_feishu_transport(cfg, merged_env)
        feishu_enabled = isinstance(feishu_tx, LarkApiFeishuTransport)
        feishu_allow = _feishu_allowlist(cfg, feishu_creds, merged_env)
        warnings_out: list[str] = []
        if feishu_enabled and not feishu_allow:
            warn_msg = (
                "Feishu transport is active but the allowlist is empty; "
                "set [feishu].owner_open_id, NIKA_FEISHU_OWNER_OPEN_ID, "
                "or allowlist, otherwise all inbound messages will be ignored"
            )
            logger.warning(warn_msg)
            warnings_out.append(warn_msg)
        configured = build_configured_serve_runtime(
            repo_root=repo_root,
            cfg=cfg,
            store=store,
            ledger=ledger,
            extension_engine=FilesystemExtensionEngine(
                cfg.runtime.extensions_dir, env=merged_env
            ),
            env=merged_env,
            callback_http=callback_http,
        )
        if cfg.providers and cfg.models:
            provider, _ = _build_routing_provider_graph(
                cfg, merged_env, ledger
            )
        else:
            legacy_path = Path(
                _CliEnv(merged_env).provider_config
                or str(repo_root / ".local" / "eval_provider.json")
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
            "im_capabilities": {
                "vision_models": sorted(
                    alias
                    for alias, entry in cfg.models.items()
                    if entry.vision
                ),
                "feishu_enabled": feishu_enabled,
                "outbound_roots": [
                    str(cfg.workspace.scratch_root),
                    *(str(r) for r in cfg.workspace.roots),
                ],
            },
            **({"warnings": warnings_out} if warnings_out else {}),
        }
    finally:
        if provider is not None:
            await _close_model_provider(provider)
        if provider_http is not None:
            await provider_http.aclose()
        await callback_http.aclose()
        store.close()
        await ledger.close()


def _resolve_check_config_path(
    ns: argparse.Namespace, env: Mapping[str, str]
) -> Path | None:
    cfg_arg = str(getattr(ns, "config", "") or "")
    if cfg_arg:
        return Path(cfg_arg).expanduser()
    candidate = _CliEnv(env).home.config_path
    return candidate if candidate.is_file() else None


def _cmd_check(ns: argparse.Namespace, env: Mapping[str, str]) -> int:
    """Validate the production serve assembly and local boot prerequisites."""
    repo_root = Path(ns.repo_root)
    verify_nextloop_version()
    cfg_path = _resolve_check_config_path(ns, env)
    db_path = _resolve_db_path(
        str(ns.db), _CliEnv(env).home.root, env, config_path=cfg_path
    )
    assembly: dict[str, Any] = {}
    assembly_error = ""
    if cfg_path is not None:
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
    failed = bool(assembly_error)
    payload: dict[str, Any] = {
        "status": "error" if failed else "ok",
        "nextloop": pkg_version("nextloop"),
        "db": str(db_path),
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


def _cmd_status(
    ns: argparse.Namespace,
    env: Mapping[str, str],
    *,
    memory_head: Callable[[Path | None], str] = _memory_git_head,
) -> int:
    """Print structured JSON runtime health: DB, usage, and memory."""
    cfg_arg = str(getattr(ns, "config", "") or "").strip()
    cfg_path = (
        Path(cfg_arg).expanduser()
        if cfg_arg
        else _CliEnv(env).home.config_path
    )
    cfg = load_nika_config(cfg_path)
    db_path = Path(ns.db).expanduser() if ns.db else cfg.runtime.db_path
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    usage: dict[str, Any] = {"day_utc": day, "calls": 0, "est_cost_usd": 0.0}
    latest_dreamed_at: str | None = None
    if db_path.is_file():
        usage, latest_dreamed_at = asyncio.run(
            _status_db_snapshot(db_path, day)
        )
    mem_head = memory_head(cfg.runtime.memory_dir)
    alerts: list[str] = []
    if (
        cfg.budget.daily_warn_usd > 0
        and float(usage.get("est_cost_usd", 0.0)) >= cfg.budget.daily_warn_usd
    ):
        alerts.append("daily_budget_exceeded")
    print(
        json.dumps(
            {
                "status": "ok",
                "nextloop": pkg_version("nextloop"),
                "db_exists": db_path.is_file(),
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
    password = str(ns.password or "").strip() or _CliEnv(env).auth_password
    if not password:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                password = getpass.getpass(
                    "Nika Web password/PIN (min 6 chars): "
                )
        except (EOFError, getpass.GetPassWarning):
            print(
                "error: interactive password prompt requires a TTY; "
                "set NIKA_AUTH_PASSWORD or pass --password",
                file=sys.stderr,
            )
            return 1
    if len(password) < 6:
        raise ValueError("Password/PIN must be at least 6 characters")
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
    if not hasattr(signal, "SIGHUP"):
        print(json.dumps({"status": "error", "reason": "sighup_unsupported"}))
        return 1
    os.kill(pid, signal.SIGHUP)
    print(json.dumps({"status": "ok", "pid": pid, "signal": "SIGHUP"}))
    return 0


def _resolve_db_path(
    raw_db: str,
    home_dir: Path,
    env: Mapping[str, str] | None = None,
    *,
    config_path: Path | None = None,
) -> Path:
    if raw_db.strip():
        return Path(raw_db).expanduser().resolve()
    env_db = _CliEnv(env or {}).db_path
    if env_db:
        return Path(env_db).expanduser().resolve()
    home = home_layout(home_dir)
    cfg = load_nika_config(config_path or home.config_path)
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
            bundle_path = out_path.with_suffix(
                out_path.suffix + ".memory.bundle"
            )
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
