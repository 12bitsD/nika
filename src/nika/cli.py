"""Nika's thin argparse entrypoint and Wave-1 compatibility interface."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from nextloop import ModelProvider, SQLiteEventStore

from nika.config import NikaConfig
from nika.config import load_nika_config as load_nika_config
from nika.core.attachments import AttachmentStore
from nika.core.tool_provenance import ProvenanceEventStore
from nika.daemon.assembly import (
    ALL_DECLARED_TOOLS as ALL_DECLARED_TOOLS,
)
from nika.daemon.assembly import (
    _assemble_serve_tool_runtime as _assemble_serve_tool_runtime,
)
from nika.daemon.assembly import (
    _build_feishu_ws_bridge as _build_feishu_ws_bridge,
)
from nika.daemon.assembly import (
    _build_routing_provider_graph as _build_routing_provider_graph,
)
from nika.daemon.assembly import (
    _configured_ws_bridge as _configured_ws_bridge,
)
from nika.daemon.assembly import (
    _feishu_allowlist as _feishu_allowlist,
)
from nika.daemon.assembly import (
    _lark_cli_available as _lark_cli_available,
)
from nika.daemon.assembly import (
    _load_serve_packs as _load_serve_packs,
)
from nika.daemon.assembly import (
    _register_configured_pocket_tools as _register_configured_pocket_tools,
)
from nika.daemon.assembly import (
    _register_configured_wiki_tools as _register_configured_wiki_tools,
)
from nika.daemon.assembly import (
    _select_feishu_transport as _select_feishu_transport,
)
from nika.daemon.assembly import (
    _serve_available_tool_names as _serve_available_tool_names,
)
from nika.daemon.assembly import (
    _serve_specialist_tools as _serve_specialist_tools,
)
from nika.daemon.assembly import (
    build_configured_serve_runtime as _build_configured_serve_runtime,
)
from nika.daemon.command import cmd_serve as _cmd_serve_impl
from nika.daemon.dreaming import (
    DreamingEngine as DreamingEngine,
)
from nika.daemon.dreaming import (
    make_model_analyzer as make_model_analyzer,
)
from nika.daemon.export import (
    _cmd_export as _cmd_export,
)
from nika.daemon.export import (
    _redact_secrets as _redact_secrets,
)
from nika.daemon.export import (
    _write_grouped_jsonl as _write_grouped_jsonl,
)
from nika.daemon.lifecycle import (
    ServeSpec,
    _ServeHooks,
)
from nika.daemon.lifecycle import (
    _feishu_ws_connected as _feishu_ws_connected,
)
from nika.daemon.lifecycle import (
    _memory_git_head as _memory_git_head,
)
from nika.daemon.lifecycle import (
    _remove_owned_pid as _remove_owned_pid,
)
from nika.daemon.lifecycle import (
    _wait_stop_signal as _wait_stop_signal,
)
from nika.daemon.lifecycle import (
    serve_async as _serve_async_impl,
)
from nika.daemon.maintenance import (
    _build_dreaming_engine as _build_dreaming_engine_impl,
)
from nika.daemon.maintenance import (
    _ServeMaintenance as _ServeMaintenanceBase,
)
from nika.memory.wiki_registry import WikiRegistry
from nika.models.models import RoutingModelProvider
from nika.ops import (
    _atomic_output as _atomic_output,
)
from nika.ops import (
    _CliEnv as _CliEnv,
)
from nika.ops import (
    _cmd_auth as _cmd_auth,
)
from nika.ops import (
    _cmd_backup as _cmd_backup,
)
from nika.ops import (
    _cmd_check as _cmd_check_impl,
)
from nika.ops import (
    _cmd_recover as _cmd_recover,
)
from nika.ops import (
    _cmd_reload as _cmd_reload,
)
from nika.ops import (
    _cmd_status as _cmd_status_impl,
)
from nika.ops import (
    _resolve_db_path as _resolve_db_path,
)
from nika.runtime.fork_ops import fork_thread
from nika.skills.trace_tools import (
    purge_eligible_threads as purge_eligible_threads,
)
from nika.storage.db import NEXTLOOP_STORE_SYNCHRONOUS, NikaLedger

_ServeSpec = ServeSpec
_CliHandler = Callable[[argparse.Namespace, Mapping[str, str]], int]


class _ServeMaintenance(_ServeMaintenanceBase):
    def __init__(
        self,
        *,
        cfg: NikaConfig,
        ledger: NikaLedger,
        store: SQLiteEventStore,
        attachments: AttachmentStore,
        dreaming: DreamingEngine | None,
    ) -> None:
        super().__init__(
            cfg=cfg,
            ledger=ledger,
            store=store,
            attachments=attachments,
            dreaming=dreaming,
            purge_threads=purge_eligible_threads,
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
    return _build_dreaming_engine_impl(
        cfg=cfg,
        ledger=ledger,
        store=store,
        memory_dir=memory_dir,
        wiki_registry=wiki_registry,
        main_routing=main_routing,
        fallback_provider=fallback_provider,
        engine_factory=DreamingEngine,
        analyzer_factory=make_model_analyzer,
    )


def _serve_hooks() -> _ServeHooks:
    return _ServeHooks(
        load_config=load_nika_config,
        build_runtime=_build_configured_serve_runtime,
        select_transport=_select_feishu_transport,
        build_provider_graph=_build_routing_provider_graph,
        build_dreaming=_build_dreaming_engine,
        configure_ws=_configured_ws_bridge,
        maintenance_type=_ServeMaintenance,
        memory_head=_memory_git_head,
        lark_cli_available=_lark_cli_available,
        wait_stop=_wait_stop_signal,
    )


async def _serve_async(spec: _ServeSpec, env: Mapping[str, str]) -> int:
    return await _serve_async_impl(spec, env, hooks=_serve_hooks())


def _cmd_check(ns: argparse.Namespace, env: Mapping[str, str]) -> int:
    return _cmd_check_impl(ns, env)


def _cmd_auth_cli(ns: argparse.Namespace, env: Mapping[str, str]) -> int:
    try:
        return _cmd_auth(ns, env)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _cmd_status(ns: argparse.Namespace, env: Mapping[str, str]) -> int:
    return _cmd_status_impl(
        ns,
        env,
        memory_head=_memory_git_head,
    )


def _cmd_serve(ns: argparse.Namespace, env: Mapping[str, str]) -> int:
    return _cmd_serve_impl(
        ns,
        env,
        serve_runner=_serve_async,
        db_path_resolver=_resolve_db_path,
    )


def _cmd_fork(ns: argparse.Namespace, env: Mapping[str, str]) -> int:
    """Fork a thread (or a settled anchor turn) into an independent branch."""
    db_path = _resolve_db_path(ns.db, Path(ns.home).expanduser(), env)
    att_dir = db_path.parent / "attachments"
    if not att_dir.is_dir():
        att_dir = Path(ns.home).expanduser() / "attachments"
    attachments = AttachmentStore(att_dir) if att_dir.is_dir() else None

    async def _run() -> str:
        ledger = NikaLedger(db_path)
        store = ProvenanceEventStore(
            SQLiteEventStore(
                str(db_path), synchronous=NEXTLOOP_STORE_SYNCHRONOUS
            )
        )
        try:
            result = await fork_thread(
                ledger,
                store,
                attachments,
                thread_key=str(ns.thread_key),
                anchor_task_id=str(ns.anchor_task_id or ""),
                title=str(ns.title or ""),
                idempotency_key=str(ns.idempotency_key or ""),
            )
            return result.thread_key
        finally:
            await store.close()
            await ledger.close()

    print(asyncio.run(_run()))
    return 0


def _build_parser(env: Mapping[str, str]) -> argparse.ArgumentParser:
    """Build single-source argparse subcommands bound directly to handlers."""
    default_repo = str(Path(__file__).resolve().parents[2])
    cli_env = _CliEnv(env)
    home = cli_env.home
    parser = argparse.ArgumentParser(prog="nika")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_chk = sub.add_parser("check")
    p_chk.add_argument("--repo-root", default=default_repo)
    p_chk.add_argument("--db", default="")
    p_chk.add_argument("--config", default="")
    p_chk.set_defaults(handler=_cmd_check)

    p_st = sub.add_parser("status")
    p_st.add_argument("--config", default="")
    p_st.add_argument("--db", default="")
    p_st.set_defaults(handler=_cmd_status)

    p_auth = sub.add_parser("auth")
    p_auth.add_argument("auth_action", choices=["init", "reset"])
    p_auth.add_argument("--home", default=str(home.root))
    p_auth.add_argument("--password", default="")
    p_auth.set_defaults(handler=_cmd_auth_cli)

    p_rel = sub.add_parser("reload")
    p_rel.add_argument("--pid-file", default=str(home.pid_path))
    p_rel.set_defaults(handler=_cmd_reload)

    p_bak = sub.add_parser("backup")
    p_bak.add_argument("--db", default="")
    p_bak.add_argument("--home", default=str(home.root))
    p_bak.add_argument("--out", required=True)
    p_bak.add_argument("--memory-dir", default="")
    p_bak.set_defaults(handler=_cmd_backup)

    p_exp = sub.add_parser("export")
    p_exp.add_argument("--db", default="")
    p_exp.add_argument("--home", default=str(home.root))
    p_exp.add_argument("--out", required=True)
    p_exp.set_defaults(handler=_cmd_export)

    p_rec = sub.add_parser("recover")
    p_rec.add_argument("--repo-root", default=default_repo)
    p_rec.add_argument("--db", default="")
    p_rec.add_argument("--home", default=str(home.root))
    p_rec.set_defaults(handler=_cmd_recover)

    p_fork = sub.add_parser("fork")
    p_fork.add_argument("thread_key")
    p_fork.add_argument("--anchor-task-id", default="")
    p_fork.add_argument("--title", default="")
    p_fork.add_argument("--idempotency-key", default="")
    p_fork.add_argument("--db", default="")
    p_fork.add_argument("--home", default=str(home.root))
    p_fork.set_defaults(handler=_cmd_fork)

    p_srv = sub.add_parser("serve")
    p_srv.add_argument("--repo-root", default=default_repo)
    p_srv.add_argument("--db", default=cli_env.db_path)
    p_srv.add_argument("--config", default="")
    p_srv.add_argument("--host", default=None)
    p_srv.add_argument("--port", type=int, default=None)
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
