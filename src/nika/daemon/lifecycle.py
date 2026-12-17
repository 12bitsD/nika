"""Daemon boot, health, SIGHUP reload, retirement, and shutdown lifecycle."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import signal
import subprocess
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx
from nextloop import ModelProvider, SQLiteEventStore

from nika.config import (
    NikaConfig,
    ensure_nika_home,
    home_layout,
    load_nika_config,
    load_secrets_env,
)
from nika.core.attachments import AttachmentStore
from nika.core.tool_provenance import ProvenanceEventStore
from nika.core.wish_mode import WISH_SPECIALIST
from nika.im.feishu import FeishuTransport
from nika.im.feishu_live import (
    FeishuCliEventBridge,
    FeishuStateSyncListener,
    FeishuWsBridge,
)
from nika.im.pocket import PocketAdapter
from nika.memory.memory_ops import register_memory_ops_tool
from nika.memory.memory_prefix import TaskMemorySnapshotter
from nika.memory.wiki_registry import WikiRegistry
from nika.models.models import (
    RoutingModelProvider,
    build_http_client,
    build_openai_provider,
    load_provider_settings,
)
from nika.runtime.delivery import SchedulerDeps
from nika.runtime.events import OutputEventBus
from nika.runtime.scheduler import NikaScheduler
from nika.storage.db import NEXTLOOP_STORE_SYNCHRONOUS, NikaLedger
from nika.watch.schedules import ScheduleRunner
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, NikaHttpServer
from nika.workspace.extensions import FilesystemExtensionEngine
from nika.workspace.local_jobs import LocalJobManager

from .assembly import (
    ConfiguredServeRuntime,
    _apply_boot_grants,
    _build_optional_pocket,
    _build_routing_provider_graph,
    _build_serve_http,
    _configured_ws_bridge,
    _feishu_allowlist,
    _lark_cli_available,
    _select_feishu_transport,
    build_configured_serve_runtime,
)
from .im_runtime import FeishuBridgeSupervisor, stop_bridge_safely
from .maintenance import _build_dreaming_engine, _ServeMaintenance

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ServeSpec:
    """Resolved paths and bind address for `nika serve`."""

    repo: Path
    db_path: Path
    cfg_path: Path
    home_dir: Path
    extensions_dir: Path
    host: str
    port: int
    config_path: Path | None = None


async def _wait_stop_signal() -> None:
    stop_ev = asyncio.Event()
    loop = asyncio.get_running_loop()
    registered: list[signal.Signals] = []
    prior_sigint: Any = None
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_ev.set)
        except NotImplementedError:
            continue
        registered.append(sig)
    if signal.SIGINT not in registered:
        prior_sigint = signal.getsignal(signal.SIGINT)
        signal.signal(
            signal.SIGINT, lambda *_: loop.call_soon_threadsafe(stop_ev.set)
        )
    try:
        await stop_ev.wait()
    finally:
        for sig in registered:
            loop.remove_signal_handler(sig)
        if prior_sigint is not None:
            signal.signal(signal.SIGINT, prior_sigint)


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


@dataclass(frozen=True)
class _ServeHooks:
    load_config: Callable[..., Any] = load_nika_config
    build_runtime: Callable[..., Any] = build_configured_serve_runtime
    select_transport: Callable[..., Any] = _select_feishu_transport
    build_provider_graph: Callable[..., Any] = _build_routing_provider_graph
    build_dreaming: Callable[..., Any] = _build_dreaming_engine
    configure_ws: Callable[..., Any] = _configured_ws_bridge
    maintenance_type: Callable[..., Any] = _ServeMaintenance
    memory_head: Callable[..., Any] = _memory_git_head
    lark_cli_available: Callable[..., Any] = _lark_cli_available
    wait_stop: Callable[..., Any] = _wait_stop_signal


@dataclass
class _ServeResources:
    clients: list[httpx.AsyncClient] = field(default_factory=list)
    ledger: NikaLedger | None = None
    store: ProvenanceEventStore | None = None
    sched: NikaScheduler | None = None
    server: NikaHttpServer | None = None
    listener: FeishuStateSyncListener | None = None
    ws_bridge: FeishuCliEventBridge | FeishuWsBridge | None = None
    extension_engine: FilesystemExtensionEngine | None = None
    local_jobs: LocalJobManager | None = None
    poll_task: asyncio.Task[None] | None = None
    maintenance_task: asyncio.Task[None] | None = None
    search_index_task: asyncio.Task[None] | None = None
    watch_settle_task: asyncio.Task[None] | None = None
    hup_registered: bool = False
    active_provider: ModelProvider | None = None
    provider_http: httpx.AsyncClient | None = None
    provider_cleanup_tasks: set[asyncio.Task[None]] = field(default_factory=set)
    config_reload_tasks: set[asyncio.Task[None]] = field(default_factory=set)


def _load_serve_assets(
    spec: ServeSpec, cfg: NikaConfig
) -> tuple[SingleUserAuth | None, Path | None, WikiRegistry | None]:
    home = home_layout(spec.home_dir)
    ensure_nika_home(home.root)
    auth = (
        SingleUserAuth.from_file(home.auth_path, config=cfg.auth)
        if home.auth_path.is_file()
        else None
    )
    mem_dir = (
        cfg.runtime.memory_dir if cfg.runtime.memory_dir.is_dir() else None
    )
    wiki_reg = WikiRegistry(cfg.wikis) if cfg.wikis else None
    home.pid_path.write_text(str(os.getpid()), encoding="utf-8")
    return auth, mem_dir, wiki_reg


def _expose_wiki_registry_tools(
    cfg: NikaConfig,
    packs: Mapping[str, Any],
    specialist_tools: dict[str, frozenset[str]],
    wiki_registry: WikiRegistry | None,
    explicit_roles: frozenset[str] = frozenset(),
) -> None:
    """Expose opt-in Wiki backflow without widening explicit admin overrides."""
    if not cfg.dreaming.runtime_ops or wiki_registry is None:
        return
    for role, pack in packs.items():
        if pack.hidden or role in explicit_roles:
            continue
        base = specialist_tools.get(role, pack.tools)
        extra = {"wiki_locate", "wiki_read"}
        if "wiki" in pack.tools:
            extra.add("wiki_propose_or_write")
        specialist_tools[role] = base | extra


def _wire_runtime_memory_ops(
    runtime: Any,
    ledger: NikaLedger,
    cfg: NikaConfig,
    packs: Mapping[str, Any],
    specialist_tools: dict[str, frozenset[str]],
    existing: TaskMemorySnapshotter | None = None,
    *,
    explicit_roles: frozenset[str] = frozenset(),
) -> TaskMemorySnapshotter | None:
    if not cfg.dreaming.runtime_ops:
        return None
    tm = existing or TaskMemorySnapshotter(cfg.runtime.memory_dir)

    def _on_update(tid: str, op: Any, res: Any) -> None:
        if res.get("ok"):
            tm.record_update(tid, f"[{op.scope}] {op.op}: {op.text or op.topic}")

    register_memory_ops_tool(
        runtime, ledger, cfg.runtime.memory_dir, on_update=_on_update
    )
    main_pack = packs.get("main")
    if main_pack is not None and "main" not in explicit_roles:
        base = specialist_tools.get("main", main_pack.tools)
        specialist_tools["main"] = base | {"memory_ctl"}
    return tm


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
) -> None:
    if wait_for:
        await asyncio.gather(*wait_for, return_exceptions=True)
    await _close_replaced_provider(provider, client)


def _track_replaced_provider(
    resources: _ServeResources,
    provider: ModelProvider | None,
    client: httpx.AsyncClient | None,
    *,
    wait_for: Sequence[asyncio.Task[None]] = (),
) -> None:
    if provider is None and client is None:
        return
    if client is not None:
        with suppress(ValueError):
            resources.clients.remove(client)

    async def _cleanup() -> None:
        try:
            await _retire_serve_runtime(provider, client, wait_for)
        except Exception:
            logger.exception("Failed to retire replaced serve runtime")

    task = asyncio.create_task(_cleanup())
    resources.provider_cleanup_tasks.add(task)
    task.add_done_callback(resources.provider_cleanup_tasks.discard)


async def _stop_serve_background(
    resources: _ServeResources, loop: asyncio.AbstractEventLoop
) -> None:
    sighup = getattr(signal, "SIGHUP", None)
    if resources.hup_registered and sighup is not None:
        loop.remove_signal_handler(sighup)
    bg_all = (
        resources.poll_task,
        resources.maintenance_task,
        resources.watch_settle_task,
        resources.search_index_task,
    )
    for bg in bg_all:
        if bg is not None:
            bg.cancel()
    bg_tasks = [
        t
        for t in bg_all
        if t is not None
    ]
    if bg_tasks:
        await asyncio.gather(*bg_tasks, return_exceptions=True)
    if resources.ws_bridge is not None:
        await stop_bridge_safely(resources.ws_bridge)
    if resources.listener is not None:
        await resources.listener.stop()
    if resources.local_jobs is not None:
        await resources.local_jobs.close()
    for task in tuple(resources.config_reload_tasks):
        task.cancel()
    if resources.config_reload_tasks:
        await asyncio.gather(
            *tuple(resources.config_reload_tasks), return_exceptions=True
        )


async def _close_serve_runtime(resources: _ServeResources, port: int) -> None:
    if resources.extension_engine is not None:
        await resources.extension_engine.run_lifecycle_hook(
            "daemon_down", {"port": port}
        )
    if resources.server is not None:
        await resources.server.close()
    if resources.sched is not None:
        await resources.sched.close()
    if resources.active_provider is not None:
        await _close_model_provider(resources.active_provider)
    if resources.provider_cleanup_tasks:
        await asyncio.gather(
            *tuple(resources.provider_cleanup_tasks), return_exceptions=True
        )


async def _close_serve_storage(resources: _ServeResources) -> None:
    if resources.store is not None:
        await resources.store.close()
    if resources.ledger is not None:
        await resources.ledger.close()
    for client in reversed(resources.clients):
        await client.aclose()


def _remove_owned_pid(home_dir: Path) -> None:
    pid_file = home_layout(home_dir).pid_path
    try:
        owner = pid_file.read_text(encoding="utf-8").strip()
    except OSError:
        return
    if owner == str(os.getpid()):
        with suppress(OSError):
            pid_file.unlink()


async def _shutdown_serve(
    resources: _ServeResources,
    loop: asyncio.AbstractEventLoop,
    spec: ServeSpec,
) -> None:
    await _stop_serve_background(resources, loop)
    await _close_serve_runtime(resources, spec.port)
    await _close_serve_storage(resources)
    _remove_owned_pid(spec.home_dir)


async def _refresh_status_health(
    status_state: dict[str, Any],
    mem_dir: Path | None,
    ledger: NikaLedger,
    *,
    memory_head: Callable[[Path | None], str] = _memory_git_head,
) -> None:
    memory_head_value, latest_dreamed_at = await asyncio.gather(
        asyncio.to_thread(memory_head, mem_dir),
        ledger.latest_dreamed_at(),
    )
    status_state.update(
        memory_head=memory_head_value,
        latest_dreamed_at=latest_dreamed_at,
    )


def _feishu_ws_connected(
    bridge: FeishuCliEventBridge | FeishuWsBridge | None,
) -> bool:
    return bridge is not None and bridge.connected


def _refresh_http_channels(
    http_deps: HttpDaemonDeps,
    *,
    env: Mapping[str, str],
    feishu_transport: FeishuTransport,
    feishu_allowlist: frozenset[str],
    pocket_adapter: PocketAdapter | None,
) -> None:
    """Refresh shared HTTP webhook state in place after a hot reload."""
    http_deps.feishu_adapter.configure(
        allowlist=feishu_allowlist, transport=feishu_transport
    )
    object.__setattr__(http_deps, "feishu_transport", feishu_transport)
    object.__setattr__(http_deps, "feishu_allowlist", feishu_allowlist)
    object.__setattr__(
        http_deps,
        "feishu_verification_token",
        env.get("NIKA_FEISHU_VERIFY_TOKEN", ""),
    )
    object.__setattr__(
        http_deps,
        "feishu_encrypt_key",
        env.get("NIKA_FEISHU_ENCRYPT_KEY", ""),
    )
    object.__setattr__(http_deps, "pocket_adapter", pocket_adapter)


def _resolve_serve_spec(spec: ServeSpec, cfg: NikaConfig) -> ServeSpec:
    return replace(
        spec,
        host=spec.host or cfg.runtime.host,
        port=spec.port if spec.port >= 0 else cfg.runtime.port,
    )


async def serve_async(
    base_spec: ServeSpec,
    env: Mapping[str, str],
    *,
    hooks: _ServeHooks | None = None,
) -> int:
    """Boot clients, ledger, packs, recovery, and HTTP daemon until stopped."""
    runtime_hooks = hooks or _ServeHooks()
    home = home_layout(base_spec.home_dir)
    config_path = base_spec.config_path or home.config_path
    cfg = runtime_hooks.load_config(config_path)
    spec = _resolve_serve_spec(base_spec, cfg)
    auth, mem_dir, wiki_reg = await asyncio.to_thread(
        _load_serve_assets, spec, cfg
    )
    clients: list[httpx.AsyncClient] = []
    resources = _ServeResources(clients=clients)
    loop = asyncio.get_running_loop()
    try:
        merged_env = {
            **load_secrets_env(home.secrets_path),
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
        store: ProvenanceEventStore | None = None
        sched: NikaScheduler | None = None
        server: NikaHttpServer | None = None
        listener: FeishuStateSyncListener | None = None
        ws_bridge: FeishuCliEventBridge | FeishuWsBridge | None = None
        extension_engine: FilesystemExtensionEngine | None = None
        poll_task: asyncio.Task[None] | None = None
        maintenance_task: asyncio.Task[None] | None = None
        search_index_task: asyncio.Task[None] | None = None
        watch_settle_task: asyncio.Task[None] | None = None
        hup_registered = False
        try:
            store = ProvenanceEventStore(
                SQLiteEventStore(
                    str(spec.db_path),
                    synchronous=NEXTLOOP_STORE_SYNCHRONOUS,
                )
            )
            bus = OutputEventBus(ledger)
            atts = AttachmentStore(
                cfg.runtime.attachments_dir,
                ttl_days=cfg.runtime.attachments_ttl_days,
            )
            tx, feishu_credentials = runtime_hooks.select_transport(
                cfg, merged_env
            )
            allowlist = _feishu_allowlist(cfg, feishu_credentials, merged_env)
            listener = FeishuStateSyncListener(
                bus=bus, transport=tx, ledger=ledger
            )
            extension_engine = FilesystemExtensionEngine(
                spec.extensions_dir, env=merged_env
            )
            local_jobs = LocalJobManager(
                spec.home_dir, ledger, base_env=merged_env
            )
            await local_jobs.reconcile()
            status_state: dict[str, Any] = {
                "latest_dreamed_at": None,
                "memory_head": "",
                "config_reloads": 0,
                "feishu_live": feishu_credentials is not None,
            }
            configured = runtime_hooks.build_runtime(
                repo_root=spec.repo,
                cfg=cfg,
                store=store,
                ledger=ledger,
                extension_engine=extension_engine,
                env=merged_env,
                callback_http=cb_http,
                lark_cli_available=runtime_hooks.lark_cli_available(),
                local_jobs=local_jobs,
            )
            wiki_reg = configured.wiki_registry
            runtime = configured.runtime
            packs = configured.packs
            explicit_roles = frozenset(configured.specialist_tools)
            specialist_tools = dict(configured.specialist_tools)
            _expose_wiki_registry_tools(
                cfg, packs, specialist_tools, wiki_reg, explicit_roles
            )
            task_memory = _wire_runtime_memory_ops(
                runtime,
                ledger,
                cfg,
                packs,
                specialist_tools,
                explicit_roles=explicit_roles,
            )
            listener._hidden_roles = frozenset(
                str(k) for k, p in packs.items() if p.hidden
            ) | {WISH_SPECIALIST}
            specialist_mcp_configs = configured.specialist_mcp_configs
            await extension_engine.run_lifecycle_hook(
                "daemon_up", {"port": spec.port}
            )

            p_adapter = _build_optional_pocket(merged_env, cb_http, tx)
            provider_resolver: Callable[[str], ModelProvider] | None = None
            main_routing: RoutingModelProvider | None = None
            if use_routing:
                main_routing, provider_resolver = (
                    runtime_hooks.build_provider_graph(cfg, merged_env, ledger)
                )
                resources.active_provider = main_routing
            else:
                assert settings is not None and provider_http is not None
                resources.active_provider = build_openai_provider(
                    settings, provider_http
                )
                resources.provider_http = provider_http
            assert resources.active_provider is not None
            dreaming = runtime_hooks.build_dreaming(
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
                    feishu_card_sync=listener,
                    attachments=atts,
                    outbound_roots=(
                        cfg.workspace.scratch_root.expanduser(),
                        cfg.runtime.attachments_dir.expanduser(),
                        *(r.expanduser() for r in cfg.workspace.roots),
                    ),
                    pocket_callback_sender=(
                        p_adapter.deliver_callback if p_adapter else None
                    ),
                    event_bus=bus,
                    memory_dir=mem_dir,
                    specialist_tools=specialist_tools,
                    specialist_mcp_configs=specialist_mcp_configs,
                    tool_disclosure=cfg.runtime.tool_disclosure,
                    skill_roots=(
                        spec.repo / "skills",
                        cfg.runtime.home_dir / "skills",
                    ),
                    skill_admin=configured.skill_admin,
                    workspace_roots=tuple(
                        r.expanduser() for r in cfg.workspace.roots
                    ),
                    worktrees=getattr(runtime, "worktree_manager", None),
                    task_memory=task_memory,
                    skills_config=cfg.skills,
                )
            )
            from nika.watch.watches import WatchRunner

            watch_runner = WatchRunner(
                ledger,
                sched,
                store=store,
                event_bus=bus,
                http_client=cb_http,
                env=merged_env,
            )
            sched.watch_runner = watch_runner
            runtime.watch_runner = watch_runner
            _apply_boot_grants(runtime, cfg)
            if configured.skill_admin is not None:
                configured.skill_admin.rebind(packs=packs, runtime=runtime)
                configured.skill_admin.refresh()
            im_supervisor = FeishuBridgeSupervisor(
                home_dir=home.root,
                env=merged_env,
                scheduler=sched,
                listener=listener,
                attachments=atts,
                bridge=None,
                mode=cfg.feishu.ws_transport,
                configure_ws=runtime_hooks.configure_ws,
                config_path=config_path,
                allowlist=allowlist,
            )
            ws_bridge = runtime_hooks.configure_ws(
                cfg=cfg,
                credentials=feishu_credentials,
                scheduler=sched,
                transport=tx,
                attachments=atts,
                allowlist=allowlist,
                env=merged_env,
                im_settings_store=im_supervisor.im_store,
            )
            im_supervisor._bridge = ws_bridge
            schedule_runner = ScheduleRunner(
                ledger,
                sched.ingest,
                owner_dm_channel=merged_env.get("NIKA_OWNER_DM_CHANNEL", ""),
                home_channel_resolver=im_supervisor.home_channel,
            )
            watch_runner.reply_target_resolver = (
                schedule_runner.reply_target_for_watch
            )
            maintenance = runtime_hooks.maintenance_type(
                cfg=cfg,
                ledger=ledger,
                store=store,
                attachments=atts,
                dreaming=dreaming,
            )
            reload_lock = asyncio.Lock()

            def _sync_channels(current_env: Mapping[str, str]) -> None:
                assert sched is not None and server is not None
                next_pocket = _build_optional_pocket(
                    current_env, cb_http, im_supervisor.tx
                )
                if next_pocket is not None:
                    next_pocket.bind_scheduler(sched)
                sched._deps.pocket_callback_sender = (
                    next_pocket.deliver_callback
                    if next_pocket is not None
                    else None
                )
                schedule_runner._owner_dm = current_env.get(
                    "NIKA_OWNER_DM_CHANNEL", ""
                )
                _refresh_http_channels(
                    server._deps,
                    env=current_env,
                    feishu_transport=im_supervisor.tx,
                    feishu_allowlist=im_supervisor.allowlist,
                    pocket_adapter=next_pocket,
                )

            async def _reconnect_im() -> dict[str, Any]:
                latest_env = {
                    **load_secrets_env(home.secrets_path),
                    **dict(env),
                }
                status = await im_supervisor.reload(latest_env)
                _sync_channels(latest_env)
                return status

            async def _poll_schedules() -> None:
                interval = 30.0
                next_tick = loop.time()
                while True:
                    try:
                        await watch_runner.poll_due()
                        await _refresh_status_health(
                            status_state,
                            mem_dir,
                            ledger,
                            memory_head=runtime_hooks.memory_head,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("Schedule polling failed")
                    next_tick += interval
                    delay = next_tick - loop.time()
                    if delay <= 0:
                        next_tick = loop.time()
                        delay = interval
                    await asyncio.sleep(delay)

            async def _maintenance_loop() -> None:
                interval = 30.0
                next_tick = loop.time()
                while True:
                    try:
                        await maintenance.poll()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("Maintenance polling failed")
                    next_tick += interval
                    delay = next_tick - loop.time()
                    if delay <= 0:
                        next_tick = loop.time()
                        delay = interval
                    await asyncio.sleep(delay)

            def _status_provider() -> dict[str, Any]:
                return {
                    "status": "ok",
                    "db": str(spec.db_path),
                    "db_ready": True,
                    "feishu_ws": _feishu_ws_connected(im_supervisor._bridge),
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
                    previous_tasks = sched.active_tasks
                    next_provider: ModelProvider | None = None
                    next_http: httpx.AsyncClient | None = None
                    next_configured: ConfiguredServeRuntime | None = None
                    try:
                        next_cfg = runtime_hooks.load_config(config_path)
                        next_env = {
                            **load_secrets_env(home.secrets_path),
                            **dict(env),
                        }
                        next_configured = runtime_hooks.build_runtime(
                            repo_root=spec.repo,
                            cfg=next_cfg,
                            store=store,
                            ledger=ledger,
                            extension_engine=extension_engine,
                            env=next_env,
                            callback_http=cb_http,
                            lark_cli_available=(
                                runtime_hooks.lark_cli_available()
                            ),
                            skill_admin=configured.skill_admin,
                            local_jobs=local_jobs,
                        )
                        next_resolver: Callable[[str], ModelProvider] | None = (
                            None
                        )
                        if next_cfg.providers and next_cfg.models:
                            next_provider, next_resolver = (
                                runtime_hooks.build_provider_graph(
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
                        next_dreaming = runtime_hooks.build_dreaming(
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
                    next_explicit = frozenset(next_configured.specialist_tools)
                    deps.specialist_tools = dict(next_configured.specialist_tools)
                    deps.specialist_mcp_configs = (
                        next_configured.specialist_mcp_configs
                    )
                    sched._register_orchestration_tools()
                    _expose_wiki_registry_tools(
                        next_cfg,
                        deps.packs,
                        deps.specialist_tools,
                        next_configured.wiki_registry,
                        next_explicit,
                    )
                    next_tm = _wire_runtime_memory_ops(
                        deps.runtime,
                        ledger,
                        next_cfg,
                        deps.packs,
                        deps.specialist_tools,
                        deps.task_memory,
                        explicit_roles=next_explicit,
                    )
                    deps.task_memory = next_tm
                    sched._task_memory = next_tm
                    deps.skills_config = next_cfg.skills
                    _apply_boot_grants(deps.runtime, next_cfg)
                    deps.skill_roots = (
                        spec.repo / "skills",
                        next_cfg.runtime.home_dir / "skills",
                    )
                    deps.workspace_roots = tuple(
                        r.expanduser() for r in next_cfg.workspace.roots
                    )
                    live_admin = configured.skill_admin
                    staged_admin = next_configured.skill_admin
                    if live_admin is not None and staged_admin is not None:
                        live_admin.rebind(
                            packs=deps.packs,
                            runtime=deps.runtime,
                            repo_root=spec.repo,
                            home_dir=next_cfg.runtime.home_dir,
                            workspace_roots=next_cfg.workspace.roots,
                            scratch_root=next_cfg.workspace.scratch_root,
                            attachments_dir=next_cfg.runtime.attachments_dir,
                            default_roles=staged_admin.default_roles,
                        )
                        live_admin.refresh()
                    sched.set_tool_disclosure(
                        next_cfg.runtime.tool_disclosure
                    )
                    if "server" in locals() and server is not None:
                        object.__setattr__(
                            server._deps,
                            "workspace_roots",
                            tuple(next_cfg.workspace.roots),
                        )
                        object.__setattr__(
                            server._deps,
                            "worktree_root",
                            next_cfg.runtime.home_dir / "worktrees",
                        )
                        object.__setattr__(
                            server._deps,
                            "scratch_root",
                            next_cfg.workspace.scratch_root,
                        )
                    resources.active_provider = next_provider
                    resources.provider_http = next_http
                    sched.set_provider(next_provider)
                    sched.set_provider_resolver(next_resolver)
                    maintenance.reconfigure(next_cfg, next_dreaming)
                    _track_replaced_provider(
                        resources,
                        previous_provider,
                        previous_http,
                        wait_for=previous_tasks,
                    )
                    try:
                        await im_supervisor.reload(next_env)
                        _sync_channels(next_env)
                    except Exception:
                        logger.exception(
                            "Failed to reload Feishu/Pocket channels; "
                            "keeping current"
                        )
                    status_state["config_reloads"] += 1

            def _reload_config() -> None:
                task = asyncio.create_task(_reload_config_async())
                resources.config_reload_tasks.add(task)
                task.add_done_callback(resources.config_reload_tasks.discard)

            await _refresh_status_health(
                status_state,
                mem_dir,
                ledger,
                memory_head=runtime_hooks.memory_head,
            )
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
                feishu_transport=tx,
                model_router=lambda: resources.active_provider,
                im_settings_store=im_supervisor.im_store,
                im_reconnect=_reconnect_im,
                im_bridge_status=im_supervisor.status,
                im_credential_probe=im_supervisor.credential_probe,
                skill_admin=configured.skill_admin,
                workspace_roots=cfg.workspace.roots,
                worktree_root=cfg.runtime.home_dir / "worktrees",
                scratch_root=cfg.workspace.scratch_root,
                home_dir=spec.home_dir,
                config_path=config_path,
            )
            listener.start()
            if hasattr(signal, "SIGHUP"):
                try:
                    loop.add_signal_handler(signal.SIGHUP, _reload_config)
                    hup_registered = True
                except NotImplementedError:
                    logger.warning("SIGHUP reload is unavailable on this platform")
            await sched.recover()
            await watch_runner.recover_watches()
            bound = await server.start(spec.host, spec.port)
            if ws_bridge is not None:
                ws_bridge.start(loop)
            watch_settle_task = resources.watch_settle_task = (
                asyncio.create_task(watch_runner.run_fast_settle())
            )
            poll_task = asyncio.create_task(_poll_schedules())
            resources.poll_task = poll_task
            maintenance_task = resources.maintenance_task = (
                asyncio.create_task(_maintenance_loop())
            )

            async def _index_search_loop() -> None:
                while True:
                    try:
                        n = await ledger.index_search_backlog(max_rows=150)
                    except asyncio.CancelledError:
                        return
                    except RuntimeError as exc:
                        if "closed" in str(exc).lower():
                            return
                        logger.warning("Background search indexing failed: %s", exc)
                        n = 0
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Background search indexing failed: %s", exc)
                        n = 0
                    await asyncio.sleep(0.05 if n >= 150 else 2.0)

            search_index_task = resources.search_index_task = (
                asyncio.create_task(_index_search_loop())
            )
            print(json.dumps({"status": "serving", "port": bound}), flush=True)
            await runtime_hooks.wait_stop()
        finally:
            resources.ledger = ledger
            resources.store = store
            resources.sched = sched
            resources.server = server
            resources.listener = listener
            resources.ws_bridge = ws_bridge
            resources.extension_engine = extension_engine
            resources.local_jobs = local_jobs
            resources.poll_task = poll_task
            resources.maintenance_task = maintenance_task
            resources.search_index_task = search_index_task
            resources.watch_settle_task = watch_settle_task
            resources.hup_registered = hup_registered
    finally:
        await _shutdown_serve(resources, loop, spec)
    return 0
