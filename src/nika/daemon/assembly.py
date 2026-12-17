"""Production daemon assembly: channels, tools, packs, and model providers."""

from __future__ import annotations

import logging
import shutil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

import httpx
from nextloop import EventStore, ModelProvider, ToolConfig

from nika.config import NikaConfig
from nika.contracts import ALL_DECLARED_TOOLS as ALL_DECLARED_TOOLS
from nika.core.attachments import (
    AsrTranscriber,
    AttachmentStore,
    OpenAiWhisperTranscriber,
)
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import (
    FeishuAdapter,
    FeishuInboundEvent,
    FeishuTransport,
    LarkApiFeishuTransport,
    RecordedFeishuTransport,
)
from nika.im.feishu_doc import (
    FEISHU_DOC_SPEC,
    FeishuDocTransport,
    LarkCliFeishuDocTransport,
    register_feishu_doc_tools,
)
from nika.im.feishu_hydrate import enrich_feishu_inbound_context
from nika.im.feishu_live import (
    FeishuAppCredentials,
    FeishuCliEventBridge,
    FeishuWsBridge,
    load_feishu_credentials,
    parse_feishu_multimodal_message,
    parse_lark_card_action,
)
from nika.im.lark_tools import (
    LARK_FULL_SPEC,
    LARK_READ_SPEC,
    register_lark_cli_tools,
)
from nika.im.pocket import (
    POCKET_TOOL_SPEC,
    PocketAdapter,
    PocketAdapterDeps,
    PocketRpcClient,
    register_pocket_tools,
)
from nika.memory.memory_ops import MEMORY_CTL_SPEC
from nika.memory.wiki import (
    READ_TOOL_SPEC,
    WIKI_TOOL_SPEC,
    WikiMount,
    register_read_tool,
    register_wiki_tool,
)
from nika.memory.wiki_registry import (
    WIKI_LOCATE_SPEC,
    WIKI_PROPOSE_SPEC,
    WIKI_READ_SPEC,
    WikiRegistry,
    register_wiki_registry_tools,
)
from nika.models.models import RoutingModelProvider, configured_model_alias
from nika.runtime.events import OutputEventBus
from nika.runtime.orchestration import CONSULT_PEER_SPEC, REPORT_TASK_SPEC
from nika.runtime.scheduler import (
    MESSAGE_PEER_SPEC,
    ORCHESTRATION_TOOLS,
    TEAM_CTL_SPEC,
    NikaScheduler,
)
from nika.runtime.sessions import SESSION_CTL_SPEC, register_session_tools
from nika.skills.mcp_bridge import build_nextloop_mcp_configs
from nika.skills.packs import (
    SpecialistPack,
    load_specialist_packs,
    strip_custom_specialist_tools,
)
from nika.skills.plugin_market import PluginMarket
from nika.skills.shard_merge import SHARD_MERGE_SPEC, register_shard_merge_tool
from nika.skills.skill_admin import (
    SKILL_MANAGE_SPEC,
    SkillAdmin,
    register_skill_admin,
)
from nika.skills.tool_admin import (
    TOOL_MANAGE_SPEC,
    ToolGrantStore,
    apply_tool_grants,
    register_tool_admin,
)
from nika.skills.trace_tools import SEARCH_TRACE_SPEC, register_trace_tools
from nika.storage.db import NikaLedger
from nika.watch.schedules import SCHEDULE_CTL_SPEC, register_schedule_tools
from nika.watch.watches import WATCH_CTL_SPEC, register_watch_tools
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, NikaHttpServer
from nika.workspace.device_link import (
    DEVICE_LINK_SPEC,
    DEVICE_TRANSFER_SPEC,
    DeviceLinkRunner,
    register_device_link_tools,
    register_device_transfer_tools,
)
from nika.workspace.extensions import FilesystemExtensionEngine
from nika.workspace.host_git import GIT_HOST_PUSH_SPEC, register_host_git_tools
from nika.workspace.local_jobs import (
    JOB_CTL_SPEC,
    LocalJobManager,
    register_local_job_tools,
)
from nika.workspace.workspace import (
    BASH_SPEC,
    EDIT_SPEC,
    GREP_SPEC,
    WRITE_SPEC,
    WorkspaceMount,
    register_workspace_tools,
)
from nika.workspace.worktrees import (
    WORKTREE_CTL_SPEC,
    WorktreeManager,
    register_worktree_tools,
)

_DECLARED_TOOL_SPECS = (
    WIKI_TOOL_SPEC,
    WIKI_LOCATE_SPEC,
    WIKI_READ_SPEC,
    WIKI_PROPOSE_SPEC,
    READ_TOOL_SPEC,
    WRITE_SPEC,
    EDIT_SPEC,
    GREP_SPEC,
    BASH_SPEC,
    GIT_HOST_PUSH_SPEC,
    FEISHU_DOC_SPEC,
    LARK_READ_SPEC,
    LARK_FULL_SPEC,
    POCKET_TOOL_SPEC,
    SESSION_CTL_SPEC,
    SHARD_MERGE_SPEC,
    SEARCH_TRACE_SPEC,
    SCHEDULE_CTL_SPEC,
    WATCH_CTL_SPEC,
    MESSAGE_PEER_SPEC,
    REPORT_TASK_SPEC,
    CONSULT_PEER_SPEC,
    TEAM_CTL_SPEC,
    TOOL_MANAGE_SPEC,
    SKILL_MANAGE_SPEC,
    DEVICE_LINK_SPEC,
    DEVICE_TRANSFER_SPEC,
    WORKTREE_CTL_SPEC,
    JOB_CTL_SPEC,
    MEMORY_CTL_SPEC,
)

logger = logging.getLogger(__name__)


@dataclass
class ConfiguredServeRuntime:
    wiki_registry: WikiRegistry | None
    runtime: NikaToolRuntime
    packs: dict[Any, SpecialistPack]
    specialist_tools: dict[str, frozenset[str]]
    specialist_mcp_configs: dict[str, tuple[ToolConfig, ...]]
    skill_admin: SkillAdmin | None = None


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
    env_app_id = feishu_env.get("NIKA_FEISHU_APP_ID", "").strip()
    env_app_secret = feishu_env.get("NIKA_FEISHU_APP_SECRET", "").strip()
    if source != "recorded" and bool(env_app_id) != bool(env_app_secret):
        raise ValueError(
            "NIKA_FEISHU_APP_ID and NIKA_FEISHU_APP_SECRET must be set together"
        )
    has_env_app = bool(env_app_id and env_app_secret)
    env_expects_feishu = any(
        feishu_env.get(key, "").strip()
        for key in ("NIKA_FEISHU_ALLOWLIST", "NIKA_OWNER_DM_CHANNEL")
    )
    if source == "disabled" or (
        source == "none" and not env_expects_feishu and not has_env_app
    ):
        return (
            _FailClosedTransport(
                f"Feishu is disabled by credentials_source='{source}'"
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
    if env_app_id and env_app_secret:
        credentials = FeishuAppCredentials(
            app_id=env_app_id,
            app_secret=env_app_secret,
            owner_open_id=feishu_env.get(
                "NIKA_FEISHU_OWNER_OPEN_ID", ""
            ).strip(),
        )
        return (
            LarkApiFeishuTransport(env_app_id, env_app_secret),
            credentials,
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
    configured.update(x.strip() for x in cfg.feishu.allowlist if x.strip())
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


def _feishu_sender_and_message(
    payload: Mapping[str, Any],
) -> tuple[str, Mapping[str, Any] | None]:
    raw_event = payload.get("event")
    event = raw_event if isinstance(raw_event, Mapping) else payload
    sender = event.get("sender")
    sender_id = sender.get("sender_id") if isinstance(sender, Mapping) else None
    actor_id = (
        str(sender_id.get("open_id", "")).strip()
        if isinstance(sender_id, Mapping)
        else ""
    )
    message = event.get("message")
    return actor_id, message if isinstance(message, Mapping) else None


def _make_card_action_handler(
    scheduler: NikaScheduler, allowlist: frozenset[str], owner_id: str
) -> Callable[[Mapping[str, Any]], Awaitable[None]]:
    async def _on_card_action(payload: Mapping[str, Any]) -> None:
        action = parse_lark_card_action(payload)
        if action is None or not allowlist or action.actor_id not in allowlist:
            return
        if owner_id and action.actor_id != owner_id:
            return
        await scheduler.apply_control(action)

    return _on_card_action


def _build_feishu_ws_bridge(
    *,
    credentials: FeishuAppCredentials,
    scheduler: NikaScheduler,
    transport: LarkApiFeishuTransport,
    attachments: AttachmentStore,
    allowlist: frozenset[str],
    asr: AsrTranscriber | None,
    ws_transport: str = "lark_oapi",
    owner_open_id: str = "",
    burst_window_ms: int = 800,
    im_settings_store: Any | None = None,
) -> FeishuWsBridge | FeishuCliEventBridge:
    from nika.im.feishu_burst import FeishuBurstBatcher

    adapter = FeishuAdapter(
        scheduler=scheduler,
        allowlist=allowlist,
        transport=transport,
        im_settings_store=im_settings_store,
    )
    ledger = getattr(getattr(scheduler, "_deps", None), "ledger", None)
    has_event = (
        (lambda mid: ledger.has_ingress_event(f"feishu:{mid}"))
        if ledger is not None
        else None
    )
    claim_event = (
        (
            lambda mid: ledger.try_claim_ingress_event(
                f"feishu:{mid}", source="feishu", thread_key="feishu:pending"
            )
        )
        if ledger is not None
        else None
    )

    async def _handle_preclaimed(event: FeishuInboundEvent) -> bool:
        return await adapter.handle_event(event, preclaimed=True)

    batcher = FeishuBurstBatcher(
        _handle_preclaimed,
        window_ms=burst_window_ms,
        has_event=has_event,
        claim_event=claim_event,
    )

    is_cli = ws_transport.strip().lower() == "lark_cli_event"

    async def _on_message(payload: Mapping[str, Any]) -> None:
        from nika.im.feishu_live import parse_cli_inbound_with_transport

        actor_id, message = _feishu_sender_and_message(payload)
        if not actor_id or actor_id not in allowlist or message is None:
            return
        mid = str(message.get("message_id") or "").strip()
        claimed_mid = False
        if ledger is not None and mid:
            claimed_mid = await ledger.try_claim_ingress_event(
                f"feishu:{mid}",
                source="feishu",
                thread_key=str(message.get("chat_id") or "feishu:pending"),
            )
            if not claimed_mid:
                return
        try:
            if is_cli:
                inbound = await parse_cli_inbound_with_transport(
                    message,
                    actor_id=actor_id,
                    transport=transport,
                    attachments=attachments,
                    asr=asr,
                )
            else:
                inbound = await parse_feishu_multimodal_message(
                    message,
                    actor_id=actor_id,
                    attachments=attachments,
                    fetcher=transport.fetch_resource,
                    asr=asr,
                )
            if inbound is None:
                if claimed_mid and ledger is not None:
                    await ledger.release_ingress_claim(f"feishu:{mid}")
                return
            enriched = await enrich_feishu_inbound_context(
                inbound,
                message,
                transport=transport,
                allowlist=allowlist,
            )
            await batcher.submit(enriched, preclaimed=claimed_mid)
        except BaseException:
            if claimed_mid and ledger is not None:
                await ledger.release_ingress_claim(f"feishu:{mid}")
            raise

    owner_id = owner_open_id.strip() or credentials.owner_open_id.strip()
    on_card_action = _make_card_action_handler(scheduler, allowlist, owner_id)
    transport_kind = ws_transport.strip().lower()
    if transport_kind == "lark_cli_event":
        bridge: FeishuWsBridge | FeishuCliEventBridge = FeishuCliEventBridge(
            on_message=_on_message,
            on_card_action=on_card_action,
        )
    elif transport_kind == "lark_oapi":
        bridge = FeishuWsBridge(
            credentials=credentials,
            on_message=_on_message,
            on_card_action=on_card_action,
        )
    else:
        raise ValueError(f"Unsupported feishu.ws_transport '{ws_transport}'")
    cast(Any, bridge).batcher = batcher
    return bridge


def _configured_ws_bridge(
    *,
    cfg: NikaConfig,
    credentials: FeishuAppCredentials | None,
    scheduler: NikaScheduler,
    transport: FeishuTransport,
    attachments: AttachmentStore,
    allowlist: frozenset[str],
    env: Mapping[str, str],
    im_settings_store: Any | None = None,
) -> FeishuWsBridge | FeishuCliEventBridge | None:
    transport_kind = cfg.feishu.ws_transport.strip().lower()
    if transport_kind not in ("lark_oapi", "lark_cli_event"):
        raise ValueError(
            f"Unsupported feishu.ws_transport '{cfg.feishu.ws_transport}'; "
            "use 'lark_oapi' or 'lark_cli_event'"
        )
    if credentials is None or not isinstance(transport, LarkApiFeishuTransport):
        return None
    return _build_feishu_ws_bridge(
        credentials=credentials,
        scheduler=scheduler,
        transport=transport,
        attachments=attachments,
        allowlist=allowlist,
        asr=_configured_asr(cfg, env),
        ws_transport=transport_kind,
        owner_open_id=cfg.feishu.owner_open_id,
        burst_window_ms=(
            cfg.feishu.burst_window_ms if cfg.feishu.burst_enabled else 0
        ),
        im_settings_store=im_settings_store,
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
    feishu_transport: FeishuTransport | None = None,
    model_router: Any | None = None,
    im_settings_store: Any | None = None,
    im_reconnect: Callable[[], Any] | None = None,
    im_bridge_status: Callable[[], dict[str, Any]] | None = None,
    im_credential_probe: Callable[[], tuple[str, bool, str]] | None = None,
    skill_admin: SkillAdmin | None = None,
    memory_dir: Path | None = None,
    workspace_roots: Sequence[Path] = (),
    worktree_root: Path | None = None,
    scratch_root: Path | None = None,
    home_dir: Path | None = None,
    config_path: Path | None = None,
) -> NikaHttpServer:
    if pocket_adapter is not None:
        pocket_adapter.bind_scheduler(sched)
    raw_allow = env.get("NIKA_FEISHU_ALLOWLIST", "")
    allow = feishu_allowlist | frozenset(
        x.strip() for x in raw_allow.split(",") if x.strip()
    )
    return NikaHttpServer(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=sched,
                allowlist=allow,
                transport=feishu_transport,
                im_settings_store=im_settings_store,
            ),
            pocket_adapter=pocket_adapter,
            feishu_verification_token=env.get("NIKA_FEISHU_VERIFY_TOKEN", ""),
            feishu_encrypt_key=env.get("NIKA_FEISHU_ENCRYPT_KEY", ""),
            event_bus=bus,
            auth=auth,
            scheduler=sched,
            ledger=ledger,
            attachments=attachments,
            memory_dir=memory_dir,
            feishu_transport=feishu_transport,
            feishu_allowlist=allow,
            model_router=model_router,
            im_settings_store=im_settings_store,
            im_reconnect=im_reconnect,
            im_bridge_status=im_bridge_status,
            im_credential_probe=im_credential_probe,
            status_provider=status_provider,
            skill_admin=skill_admin,
            plugin_market=(
                PluginMarket(skill_admin.home_dir, skill_admin=skill_admin)
                if skill_admin is not None and skill_admin.home_dir is not None
                else None
            ),
            workspace_roots=tuple(workspace_roots),
            worktree_root=worktree_root,
            scratch_root=scratch_root,
            device_link=getattr(sched._deps.runtime, "device_link", None),
            home_dir=home_dir,
            config_path=config_path,
        )
    )


async def _log_budget_alert(total: float, warn: float) -> None:
    logger.warning("Daily model budget exceeded: $%.6f >= $%.6f", total, warn)


def _unusable_backend_reason(
    config: NikaConfig, env: Mapping[str, str], specialist: str = "main"
) -> str:
    home = config.runtime.home_dir.expanduser()
    config_path = home / "config.toml"
    secrets_path = home / "secrets.env"
    route = config.specialists.get(specialist)
    explicit = route.model.strip() if route is not None else ""
    if explicit and explicit not in config.models:
        return (
            f"model alias '{explicit}' is not defined in "
            f"[models.{explicit}] (check {config_path})"
        )
    alias = configured_model_alias(config, specialist)
    seen: set[str] = set()
    reason = ""
    while alias and alias not in seen:
        seen.add(alias)
        entry = config.models.get(alias)
        if entry is None:
            reason = reason or (
                f"model alias '{alias}' is not defined in [models.{alias}] "
                f"(add it to {config_path})"
            )
            break
        provider = config.providers.get(entry.provider)
        if provider is None:
            reason = reason or (
                f"model '{alias}' references unknown provider "
                f"'{entry.provider}' (check {config_path})"
            )
        elif provider.auth.strip().lower() == "chatgpt":
            from nika.models.chatgpt_auth import ChatGPTAuthStore

            if not ChatGPTAuthStore(home).has_credentials():
                reason = reason or (
                    f"provider '{provider.name}' 尚未登录 ChatGPT"
                    "（请在模型设置中点击「使用 ChatGPT 登录」）"
                )
        elif not provider.api_key_env.strip():
            reason = reason or (
                f"provider '{provider.name}' has no api_key_env configured "
                f"(check [providers.{provider.name}] in {config_path})"
            )
        elif not env.get(provider.api_key_env, "").strip():
            reason = reason or (
                f"provider '{provider.name}' is missing API key env "
                f"'{provider.api_key_env}' (set it in {secrets_path} "
                "or environment)"
            )
        alias = entry.fallback.strip()
    return reason or f"no models configured for specialist '{specialist}'"


def _build_routing_provider_graph(
    config: NikaConfig, env: Mapping[str, str], ledger: NikaLedger
) -> tuple[RoutingModelProvider, Callable[[str], ModelProvider]]:
    from nika.model_catalog import ModelCatalogStore
    from nika.model_routes import ModelRouteStore
    from nika.models.chatgpt_auth import ChatGPTAuthStore

    main = RoutingModelProvider.from_config(
        config,
        env,
        specialist="main",
        usage_recorder=ledger.record_usage,
        budget_alert=_log_budget_alert,
        route_store=ModelRouteStore(
            config.runtime.home_dir / "model_routes.toml"
        ),
        catalog_store=ModelCatalogStore(
            config.runtime.home_dir / "model_catalog.toml"
        ),
        auth_store=ChatGPTAuthStore(config.runtime.home_dir),
    )
    if not main.has_usable_backend():
        reason = _unusable_backend_reason(config, env)
        raise ValueError(
            f"No usable model backend for specialist 'main': {reason}"
        )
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


def _lark_cli_available() -> bool:
    return shutil.which("lark-cli") is not None


def _register_configured_wiki_tools(
    runtime: NikaToolRuntime,
    cfg: NikaConfig,
    wiki_registry: WikiRegistry | None,
    *,
    skill_admin: SkillAdmin | None = None,
) -> None:
    has_kb_source = bool(
        cfg.wikis or cfg.runtime.memory_dir.is_dir() or skill_admin is not None
    )
    if has_kb_source:
        register_wiki_tool(
            runtime,
            WikiMount(
                work=(
                    cfg.wikis["work"].root_path if "work" in cfg.wikis else None
                ),
                personal=(
                    cfg.wikis["personal"].root_path
                    if "personal" in cfg.wikis
                    else None
                ),
                scratch_roots=(cfg.workspace.scratch_root,),
                repos={
                    name: repo.root_path for name, repo in cfg.wikis.items()
                },
                memory_dir=cfg.runtime.memory_dir,
                skill_admin=skill_admin,
                cache_dir=cfg.runtime.home_dir / "cache" / "kb_search",
            ),
        )
    explicit_tools = {
        tool for route in cfg.specialists.values() for tool in route.tools
    }
    wiki_legacy_tools = {
        "wiki_locate",
        "wiki_read",
        "wiki_propose_or_write",
    }
    if wiki_registry is not None and (
        cfg.dreaming.runtime_ops or bool(explicit_tools & wiki_legacy_tools)
    ):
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


def _configured_device_link_runner(
    cfg: NikaConfig, env: Mapping[str, str]
) -> DeviceLinkRunner | None:
    dl_cfg = cfg.device_link
    if dl_cfg is None:
        return None
    explicit = Path(dl_cfg.binary).expanduser()
    resolved: str | None
    if explicit.is_file():
        resolved = str(explicit.resolve())
    else:
        resolved = shutil.which(dl_cfg.binary)
    # Keep a runner even when `dl` is missing so threads bound to remote
    # devices fail closed instead of short-circuiting to local execution.
    return DeviceLinkRunner(
        replace(dl_cfg, binary=resolved or str(explicit)),
        env=env,
        binary_available=resolved is not None,
    )


def _assemble_serve_tool_runtime(
    *,
    cfg: NikaConfig,
    store: EventStore,
    ledger: NikaLedger,
    wiki_registry: WikiRegistry | None,
    extension_engine: FilesystemExtensionEngine,
    env: Mapping[str, str],
    callback_http: httpx.AsyncClient,
    lark_cli_available: bool | None = None,
    feishu_doc_transport: FeishuDocTransport | None = None,
    skill_admin: SkillAdmin | None = None,
    local_jobs: LocalJobManager | None = None,
    specialist_dirs: Sequence[Path] = (),
) -> NikaToolRuntime:
    runtime = NikaToolRuntime()
    register_session_tools(
        runtime, store, ledger, AttachmentStore(cfg.runtime.attachments_dir)
    )
    register_trace_tools(runtime, ledger)
    register_schedule_tools(runtime, ledger)
    from nika.runtime.btw_mode import register_btw_guard
    from nika.workspace.bash_guard import register_bash_guard
    from nika.workspace.plan_mode import register_plan_tools

    register_plan_tools(runtime, ledger)
    register_btw_guard(runtime)
    spec_dirs = specialist_dirs or (cfg.runtime.home_dir / "specialists",)
    register_bash_guard(runtime, specialist_dirs=spec_dirs)
    register_watch_tools(runtime, ledger)
    lark_ok = (
        _lark_cli_available()
        if lark_cli_available is None
        else lark_cli_available
    )
    if lark_ok:
        register_lark_cli_tools(runtime)
    register_host_git_tools(
        runtime,
        workspace_roots=cfg.workspace.roots,
        base_env=env,
    )
    dl_runner = _configured_device_link_runner(cfg, env)
    runtime.device_link = dl_runner
    worktrees_root = cfg.runtime.home_dir / "worktrees"
    scratch_roots = (cfg.workspace.scratch_root, worktrees_root)
    jobs = local_jobs or LocalJobManager(
        cfg.runtime.home_dir, ledger, base_env=env
    )
    wiki_repos = {name: repo.root_path for name, repo in cfg.wikis.items()}
    mount = WorkspaceMount(
        roots=cfg.workspace.roots,
        scratch_roots=scratch_roots,
        denied_write_roots=(cfg.runtime.home_dir / "specialists",),
        wiki_repos=wiki_repos,
    )
    register_workspace_tools(
        runtime,
        mount,
        base_env=env,
        device_link=dl_runner,
        local_jobs=jobs,
        ledger=ledger,
    )
    register_shard_merge_tool(runtime, mount)
    wt_manager = WorktreeManager(
        cfg.runtime.home_dir, workspace_roots=cfg.workspace.roots
    )
    runtime.worktree_manager = wt_manager
    runtime.session_worktree = wt_manager.session_info

    async def _worktree_session_thread(session_id: str) -> str:
        ident = runtime.get_identity(session_id)
        if ident is None:
            return ""
        task = await ledger.get_task(ident.task_id)
        return task.thread_key if task is not None else ""

    async def _worktree_thread_busy(thread_key: str) -> bool:
        running = await ledger.get_running_specialist_task(thread_key, "coder")
        return running is not None

    register_worktree_tools(
        runtime,
        wt_manager,
        thread_by_key=ledger.get_thread,
        session_thread_key=_worktree_session_thread,
        busy_check=_worktree_thread_busy,
    )
    register_local_job_tools(runtime, jobs)
    register_read_tool(
        runtime,
        read_roots=(*cfg.workspace.roots, *scratch_roots),
        scratch_roots=scratch_roots,
        wiki_repos=wiki_repos,
    )
    _register_configured_wiki_tools(
        runtime, cfg, wiki_registry, skill_admin=skill_admin
    )
    _register_configured_feishu_doc_tools(
        runtime,
        lark_cli_available=lark_cli_available,
        transport=feishu_doc_transport,
    )
    _register_configured_pocket_tools(runtime, env, callback_http)
    grant_store = ToolGrantStore(cfg.runtime.home_dir / "tool_grants.toml")
    register_tool_admin(
        runtime,
        store=grant_store,
        on_change=skill_admin.refresh if skill_admin is not None else None,
    )
    if dl_runner is not None:
        register_device_link_tools(runtime, dl_runner)
        register_device_transfer_tools(runtime, dl_runner)
    extension_engine.bind_runtime(runtime)
    extension_engine.register_dynamic_tools(runtime)
    return runtime


def _apply_boot_grants(runtime: NikaToolRuntime, cfg: NikaConfig) -> None:
    """Apply persisted grants once all tools (and orchestration) register."""
    store = ToolGrantStore(cfg.runtime.home_dir / "tool_grants.toml")
    apply_tool_grants(runtime, store)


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
    *,
    skill_admin: SkillAdmin | None = None,
) -> dict[Any, SpecialistPack]:
    available = _serve_available_tool_names(runtime)
    shared_skills_dir = repo_root / "skills"
    packs = load_specialist_packs(
        repo_root / "specialists",
        available_tools=ALL_DECLARED_TOOLS,
        shared_skills_dir=shared_skills_dir,
        home_dir=cfg.runtime.home_dir if cfg is not None else None,
        wiki_repos=sorted(cfg.wikis) if cfg is not None else (),
    )
    default_roles: dict[str, set[str]] = {}
    narrowed: dict[Any, SpecialistPack] = {}
    for key, pack in packs.items():
        for declared in pack.skills:
            default_roles.setdefault(declared, set()).add(str(pack.specialist))
        route = (
            cfg.specialists.get(str(pack.specialist))
            if cfg is not None
            else None
        )
        effective = strip_custom_specialist_tools(
            pack.specialist,
            (
                frozenset(route.tools)
                if route is not None and route.tools
                else pack.tools & available
            ),
        )
        narrowed[key] = replace(pack, tools=effective)
    admin = skill_admin or SkillAdmin(
        repo_root=repo_root,
        home_dir=cfg.runtime.home_dir if cfg is not None else None,
        workspace_roots=cfg.workspace.roots if cfg is not None else (),
        scratch_root=cfg.workspace.scratch_root if cfg is not None else None,
        attachments_dir=(
            cfg.runtime.attachments_dir if cfg is not None else None
        ),
    )
    admin.bind(
        narrowed,
        runtime=runtime,
        default_roles={
            name: frozenset(roles) for name, roles in default_roles.items()
        },
    )
    admin.refresh()
    return narrowed


def _tool_backend_hint(tool: str) -> str:
    if tool == "read":
        return (
            "read works out of the box for scratch and workspace.roots "
            "(plus configured wiki repos); check path containment"
        )
    if tool in {"write", "edit", "grep", "bash"}:
        return "configure workspace.roots"
    if tool == "wiki":
        return (
            "searches Memory/Skill out of the box; configure "
            "[wiki.<name>] to also search/write Git Wiki"
        )
    if tool in {"wiki_locate", "wiki_read", "wiki_propose_or_write"}:
        return "configure at least one [wiki.<name>] repository"
    if tool == "feishu_doc":
        return "install and authenticate lark-cli"
    if tool in {"lark_read", "lark_full"}:
        return "install lark-cli to enable Lark doc tools"
    if tool == "pocket":
        return "set both NIKA_POCKET_BASE_URL and NIKA_POCKET_TOKEN"
    if tool in {"device_link", "device_transfer"}:
        return "install dl and configure [device_link].hub_url"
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
        configured = strip_custom_specialist_tools(name, frozenset(route.tools))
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


def build_configured_serve_runtime(
    *,
    repo_root: Path,
    cfg: NikaConfig,
    store: EventStore,
    ledger: NikaLedger,
    extension_engine: FilesystemExtensionEngine,
    env: Mapping[str, str],
    callback_http: httpx.AsyncClient,
    lark_cli_available: bool | None = None,
    feishu_doc_transport: FeishuDocTransport | None = None,
    skill_admin: SkillAdmin | None = None,
    local_jobs: LocalJobManager | None = None,
) -> ConfiguredServeRuntime:
    wiki_registry = WikiRegistry(cfg.wikis) if cfg.wikis else None
    # Stage pack/skill scanning in an isolated SkillAdmin so a failed reload
    # never mutates the live singleton before commit; tool handlers still
    # point at the live admin when one is supplied.
    staging_admin = SkillAdmin(
        repo_root=repo_root,
        home_dir=cfg.runtime.home_dir,
        workspace_roots=cfg.workspace.roots,
        scratch_root=cfg.workspace.scratch_root,
        attachments_dir=cfg.runtime.attachments_dir,
    )
    admin = skill_admin or staging_admin
    runtime = _assemble_serve_tool_runtime(
        cfg=cfg,
        store=store,
        ledger=ledger,
        wiki_registry=wiki_registry,
        extension_engine=extension_engine,
        env=env,
        callback_http=callback_http,
        lark_cli_available=lark_cli_available,
        feishu_doc_transport=feishu_doc_transport,
        skill_admin=admin,
        local_jobs=local_jobs,
        specialist_dirs=(
            cfg.runtime.home_dir / "specialists",
            repo_root / "specialists",
        ),
    )
    packs = _load_serve_packs(
        repo_root, runtime, cfg, skill_admin=staging_admin
    )
    register_skill_admin(runtime, admin=admin)
    specialist_tools = _serve_specialist_tools(cfg, runtime)
    specialist_mcp_configs = {
        name: build_nextloop_mcp_configs(
            cfg.mcp_servers,
            allowed_names=route.mcp,
            env=env,
            artifact_dir=cfg.runtime.attachments_dir / "mcp",
        )
        for name, route in cfg.specialists.items()
        if route.mcp
    }
    return ConfiguredServeRuntime(
        wiki_registry=wiki_registry,
        runtime=runtime,
        packs=packs,
        specialist_tools=specialist_tools,
        specialist_mcp_configs=specialist_mcp_configs,
        skill_admin=staging_admin,
    )
