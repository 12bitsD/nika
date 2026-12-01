"""Unified ~/.nika/config.toml loader, home layout, and workspace configuration.

Spec / Ownership:
- Single source of truth for Nika v2 runtime configuration (providers, models,
  ASR, budget, dreaming, Wiki registry, workspaces, specialists, auth).
- Loads ~/.nika/secrets.env without mutating global process environment state.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .contracts import DispatchMode, normalize_dispatch_mode
from .tool_compact import normalize_disclosure_mode


@dataclass(frozen=True)
class HomeLayout:
    root: Path

    @property
    def config_path(self) -> Path:
        return self.root / "config.toml"

    @property
    def secrets_path(self) -> Path:
        return self.root / "secrets.env"

    @property
    def auth_path(self) -> Path:
        return self.root / "auth.json"

    @property
    def pid_path(self) -> Path:
        return self.root / "nika.pid"


def home_layout(home_dir: str | Path = "~/.nika") -> HomeLayout:
    return HomeLayout(Path(home_dir).expanduser())


RESERVED_CONFIG_FIELDS: Mapping[str, str] = MappingProxyType(
    {
        "runtime.logs_dir": (
            "Reserved for a future file log sink; daemon logs currently use stderr."
        ),
        "models.*.vision": (
            "Reserved for multimodal model selection; provider requests do not "
            "currently consume this flag."
        ),
        "wiki.*.scope": (
            "Reserved descriptive metadata; registry queries currently use "
            "root_path and the configured hooks."
        ),
        "wiki.*.protocol_file": (
            "Reserved for future protocol loading; the registry does not inject "
            "this file into prompts."
        ),
    }
)


DEFAULT_ATTACHMENT_TTL_DAYS = 14
DEFAULT_ARCHIVE_PURGE_RETENTION_DAYS = 30
DEFAULT_ASR_MODEL_ID = "whisper-1"
DEFAULT_DREAMING_CATCHUP_MAX_AGE_HOURS = 24
DEFAULT_MODEL_ALIAS = "fast"
DEFAULT_LARK_CLI_CONFIG = Path("~/.lark-cli/config.json")
DEFAULT_DEVICE_LINK_BINARY = "dl"
DEFAULT_DEVICE_LINK_TOKEN_ENV = "NIKA_DL_TOKEN"
DEFAULT_DEVICE_LINK_STATE_DIR = Path("~/.device-link/hub")


@dataclass(frozen=True)
class RuntimePathsConfig:
    home_dir: Path
    db_path: Path
    memory_dir: Path
    extensions_dir: Path
    attachments_dir: Path
    logs_dir: Path
    attachments_ttl_days: int = DEFAULT_ATTACHMENT_TTL_DAYS
    archive_purge_retention_days: int = DEFAULT_ARCHIVE_PURGE_RETENTION_DAYS
    tool_disclosure: str = "auto"
    dispatch_mode: DispatchMode = DispatchMode.HANDOFF
    host: str = "127.0.0.1"
    port: int = 8787


@dataclass(frozen=True)
class AuthConfig:
    session_ttl_hours: int = 168
    max_failed_attempts: int = 5
    lockout_seconds: int = 300


@dataclass(frozen=True)
class FeishuConfig:
    credentials_source: str = "none"
    lark_cli_config: Path = DEFAULT_LARK_CLI_CONFIG
    owner_open_id: str = ""
    ws_transport: str = "lark_oapi"


@dataclass(frozen=True)
class ProviderEntry:
    name: str
    protocol: str
    base_url: str
    api_key_env: str
    timeout_seconds: float = 90.0


@dataclass(frozen=True)
class ModelEntry:
    alias: str
    provider: str
    model_id: str
    fallback: str = ""
    vision: bool = False
    input_cost_per_1m: float = 0.0
    output_cost_per_1m: float = 0.0


@dataclass(frozen=True)
class AsrConfig:
    provider: str = ""
    model_id: str = DEFAULT_ASR_MODEL_ID


@dataclass(frozen=True)
class BudgetConfig:
    daily_warn_usd: float = 10.0


@dataclass(frozen=True)
class DreamingConfig:
    idle_trigger_seconds: int = 300
    nightly_time: str = "03:00"
    catchup_max_age_hours: int = DEFAULT_DREAMING_CATCHUP_MAX_AGE_HOURS


@dataclass(frozen=True)
class WikiRepoConfig:
    name: str
    root_path: Path
    scope: str = ""
    protocol_file: str = ""
    pre_read_hook: tuple[str, ...] = ()
    default_write_dir: str = ""
    default_state: str = "draft"
    validate_cmd: tuple[str, ...] = ()
    post_write_cmd: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkspaceConfig:
    roots: tuple[Path, ...] = ()
    scratch_root: Path = Path("~/.nika/scratch")


@dataclass(frozen=True)
class SpecialistRouteConfig:
    name: str
    model: str = DEFAULT_MODEL_ALIAS
    tools: tuple[str, ...] = ()
    mcp: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeviceLinkConfig:
    hub_url: str
    binary: str = DEFAULT_DEVICE_LINK_BINARY
    ca_path: Path | None = None
    state_dir: Path = DEFAULT_DEVICE_LINK_STATE_DIR
    token_env: str = DEFAULT_DEVICE_LINK_TOKEN_ENV


@dataclass(frozen=True)
class McpServerConfig:
    name: str
    command: tuple[str, ...] = ()
    target: str | None = None
    timeout_seconds: float = 30.0


@dataclass(frozen=True)
class NikaConfig:
    runtime: RuntimePathsConfig
    auth: AuthConfig = field(default_factory=AuthConfig)
    feishu: FeishuConfig = field(default_factory=FeishuConfig)
    providers: Mapping[str, ProviderEntry] = field(default_factory=dict)
    models: Mapping[str, ModelEntry] = field(default_factory=dict)
    asr: AsrConfig = field(default_factory=AsrConfig)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    dreaming: DreamingConfig = field(default_factory=DreamingConfig)
    wikis: Mapping[str, WikiRepoConfig] = field(default_factory=dict)
    workspace: WorkspaceConfig = field(default_factory=WorkspaceConfig)
    specialists: Mapping[str, SpecialistRouteConfig] = field(
        default_factory=dict
    )
    mcp_servers: Mapping[str, McpServerConfig] = field(default_factory=dict)
    device_link: DeviceLinkConfig | None = None


def _expand(raw: str | Path) -> Path:
    return Path(raw).expanduser()


def _str_tuple(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(str(x).strip() for x in raw if str(x).strip())


def ensure_nika_home(home_dir: Path) -> Path:
    """Create standard ~/.nika/ subdirectories with private permissions."""
    root = home_dir.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)
    for sub in (
        "attachments",
        "extensions",
        "extensions/hooks",
        "extensions/tools",
        "logs",
        "scratch",
    ):
        path = root / sub
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o700)
    return root


def _strip_matching_outer_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def load_secrets_env(secrets_path: Path) -> dict[str, str]:
    """Parse KEY=VALUE pairs from a 0600 secrets.env file if present."""
    path = secrets_path.expanduser()
    if not path.is_file():
        return {}
    loaded: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        assignment = (
            stripped[7:].lstrip()
            if stripped.startswith("export ")
            else stripped
        )
        key, val = assignment.split("=", 1)
        clean_key = key.strip()
        clean_val = _strip_matching_outer_quotes(val.strip())
        if clean_key:
            loaded[clean_key] = clean_val
    return loaded


def _parse_runtime(raw: Mapping[str, Any]) -> RuntimePathsConfig:
    home = _expand(raw.get("home_dir", "~/.nika"))
    defaults = RuntimePathsConfig(
        home_dir=home,
        db_path=home / "nika.db",
        memory_dir=home / "memory",
        extensions_dir=home / "extensions",
        attachments_dir=home / "attachments",
        logs_dir=home / "logs",
    )
    return RuntimePathsConfig(
        home_dir=home,
        db_path=_expand(raw.get("db_path", defaults.db_path)),
        memory_dir=_expand(raw.get("memory_dir", defaults.memory_dir)),
        extensions_dir=_expand(
            raw.get("extensions_dir", defaults.extensions_dir)
        ),
        attachments_dir=_expand(
            raw.get("attachments_dir", defaults.attachments_dir)
        ),
        logs_dir=_expand(raw.get("logs_dir", defaults.logs_dir)),
        attachments_ttl_days=int(
            raw.get("attachments_ttl_days", defaults.attachments_ttl_days)
        ),
        archive_purge_retention_days=int(
            raw.get(
                "archive_purge_retention_days",
                defaults.archive_purge_retention_days,
            )
        ),
        tool_disclosure=normalize_disclosure_mode(
            raw.get("tool_disclosure", defaults.tool_disclosure)
        ),
        dispatch_mode=normalize_dispatch_mode(
            str(raw.get("dispatch_mode", defaults.dispatch_mode))
        ),
        host=str(raw.get("host", defaults.host)).strip(),
        port=int(raw.get("port", defaults.port)),
    )


def _parse_providers(raw: Mapping[str, Any]) -> dict[str, ProviderEntry]:
    defaults = ProviderEntry(
        name="", protocol="openai", base_url="", api_key_env=""
    )
    out: dict[str, ProviderEntry] = {}
    for name, cfg in raw.items():
        if not isinstance(cfg, Mapping):
            continue
        out[str(name)] = ProviderEntry(
            name=str(name),
            protocol=str(cfg.get("protocol", defaults.protocol))
            .strip()
            .lower(),
            base_url=str(cfg.get("base_url", defaults.base_url)).strip(),
            api_key_env=str(
                cfg.get("api_key_env", defaults.api_key_env)
            ).strip(),
            timeout_seconds=float(
                cfg.get("timeout_seconds", defaults.timeout_seconds)
            ),
        )
    return out


def _parse_models(raw: Mapping[str, Any]) -> dict[str, ModelEntry]:
    defaults = ModelEntry(alias="", provider="", model_id="")
    out: dict[str, ModelEntry] = {}
    for alias, cfg in raw.items():
        if not isinstance(cfg, Mapping):
            continue
        out[str(alias)] = ModelEntry(
            alias=str(alias),
            provider=str(cfg.get("provider", defaults.provider)).strip(),
            model_id=str(cfg.get("model_id", defaults.model_id)).strip(),
            fallback=str(cfg.get("fallback", defaults.fallback)).strip(),
            vision=bool(cfg.get("vision", defaults.vision)),
            input_cost_per_1m=float(
                cfg.get("input_cost_per_1m", defaults.input_cost_per_1m)
            ),
            output_cost_per_1m=float(
                cfg.get("output_cost_per_1m", defaults.output_cost_per_1m)
            ),
        )
    return out


def _parse_wikis(raw: Mapping[str, Any]) -> dict[str, WikiRepoConfig]:
    defaults = WikiRepoConfig(name="", root_path=Path(""))
    out: dict[str, WikiRepoConfig] = {}
    for name, cfg in raw.items():
        if not isinstance(cfg, Mapping):
            continue
        out[str(name)] = WikiRepoConfig(
            name=str(name),
            root_path=_expand(str(cfg.get("root_path", defaults.root_path))),
            scope=str(cfg.get("scope", defaults.scope)).strip(),
            protocol_file=str(
                cfg.get("protocol_file", defaults.protocol_file)
            ).strip(),
            pre_read_hook=_str_tuple(
                cfg.get("pre_read_hook", list(defaults.pre_read_hook))
            ),
            default_write_dir=str(
                cfg.get("default_write_dir", defaults.default_write_dir)
            ).strip(),
            default_state=str(
                cfg.get("default_state", defaults.default_state)
            ).strip(),
            validate_cmd=_str_tuple(
                cfg.get("validate_cmd", list(defaults.validate_cmd))
            ),
            post_write_cmd=_str_tuple(
                cfg.get("post_write_cmd", list(defaults.post_write_cmd))
            ),
        )
    return out


def _parse_workspace(raw: Mapping[str, Any], home_dir: Path) -> WorkspaceConfig:
    defaults = WorkspaceConfig(scratch_root=home_dir / "scratch")
    return WorkspaceConfig(
        roots=tuple(
            _expand(p)
            for p in _str_tuple(raw.get("roots", list(defaults.roots)))
        ),
        scratch_root=_expand(raw.get("scratch_root", defaults.scratch_root)),
    )


def _parse_specialists(
    raw: Mapping[str, Any],
) -> dict[str, SpecialistRouteConfig]:
    defaults = SpecialistRouteConfig(name="")
    out: dict[str, SpecialistRouteConfig] = {}
    for name, cfg in raw.items():
        if not isinstance(cfg, Mapping):
            continue
        out[str(name)] = SpecialistRouteConfig(
            name=str(name),
            model=str(cfg.get("model", defaults.model)).strip(),
            tools=_str_tuple(cfg.get("tools", list(defaults.tools))),
            mcp=_str_tuple(cfg.get("mcp", list(defaults.mcp))),
        )
    return out


def _parse_mcp_servers(
    raw: Mapping[str, Any],
) -> dict[str, McpServerConfig]:
    defaults = McpServerConfig(name="")
    out: dict[str, McpServerConfig] = {}
    for name, cfg in raw.items():
        if not isinstance(cfg, Mapping):
            continue
        raw_target = cfg.get("target", defaults.target)
        out[str(name)] = McpServerConfig(
            name=str(name),
            command=_str_tuple(cfg.get("command", list(defaults.command))),
            target=str(raw_target).strip() if raw_target else None,
            timeout_seconds=float(
                cfg.get("timeout_seconds", defaults.timeout_seconds)
            ),
        )
    return out


def _parse_device_link(
    raw: Mapping[str, Any] | None,
) -> DeviceLinkConfig | None:
    if raw is None:
        return None
    defaults = DeviceLinkConfig(hub_url="")
    hub_url = str(raw.get("hub_url", "")).strip()
    if not hub_url:
        raise ValueError("[device_link].hub_url is required")
    raw_ca = str(raw.get("ca_path", "")).strip()
    return DeviceLinkConfig(
        hub_url=hub_url,
        binary=str(raw.get("binary", defaults.binary)).strip()
        or defaults.binary,
        ca_path=_expand(raw_ca) if raw_ca else None,
        state_dir=_expand(raw.get("state_dir", defaults.state_dir)),
        token_env=str(raw.get("token_env", defaults.token_env)).strip()
        or defaults.token_env,
    )


def _section(raw: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    val = raw.get(key)
    return val if isinstance(val, Mapping) else {}


def _parse_auth(raw: Mapping[str, Any]) -> AuthConfig:
    defaults = AuthConfig()
    return AuthConfig(
        session_ttl_hours=int(
            raw.get("session_ttl_hours", defaults.session_ttl_hours)
        ),
        max_failed_attempts=int(
            raw.get("max_failed_attempts", defaults.max_failed_attempts)
        ),
        lockout_seconds=int(
            raw.get("lockout_seconds", defaults.lockout_seconds)
        ),
    )


def _parse_feishu(raw: Mapping[str, Any]) -> FeishuConfig:
    defaults = FeishuConfig()
    return FeishuConfig(
        credentials_source=str(
            raw.get("credentials_source", "lark_cli")
        ).strip(),
        lark_cli_config=_expand(
            raw.get("lark_cli_config", defaults.lark_cli_config)
        ),
        owner_open_id=str(
            raw.get("owner_open_id", defaults.owner_open_id)
        ).strip(),
        ws_transport=str(
            raw.get("ws_transport", defaults.ws_transport)
        ).strip(),
    )


def _parse_dreaming(raw: Mapping[str, Any]) -> DreamingConfig:
    defaults = DreamingConfig()
    return DreamingConfig(
        idle_trigger_seconds=int(
            raw.get("idle_trigger_seconds", defaults.idle_trigger_seconds)
        ),
        nightly_time=str(
            raw.get("nightly_time", defaults.nightly_time)
        ).strip(),
        catchup_max_age_hours=int(
            raw.get("catchup_max_age_hours", defaults.catchup_max_age_hours)
        ),
    )


def _reject_removed_sandbox_config(raw: Mapping[str, Any]) -> None:
    if "sandbox" in raw:
        raise ValueError(
            "[sandbox] and Docker execution were removed; use "
            "[workspace] with roots and scratch_root instead"
        )
    for name, cfg in _section(raw, "specialists").items():
        if not isinstance(cfg, Mapping):
            continue
        if "sandbox_profile" in cfg:
            raise ValueError(
                f"specialists.{name}.sandbox_profile was removed; "
                "all specialists use host bash directly"
            )
        if "sandbox_bash" in _str_tuple(cfg.get("tools")):
            raise ValueError(
                f"specialists.{name}.tools contains removed sandbox_bash; "
                "use bash instead"
            )


def load_nika_config(path: Path | None = None) -> NikaConfig:
    """Load ~/.nika/config.toml or return safe defaults when absent."""
    target = (path or home_layout().config_path).expanduser()
    raw: dict[str, Any] = {}
    if target.is_file():
        with target.open("rb") as fp:
            raw = tomllib.load(fp)
    _reject_removed_sandbox_config(raw)
    runtime = _parse_runtime(_section(raw, "runtime"))
    asr_defaults = AsrConfig()
    asr_raw = _section(raw, "asr")
    budget_defaults = BudgetConfig()
    budget_raw = _section(raw, "budget")
    return NikaConfig(
        runtime=runtime,
        auth=_parse_auth(_section(raw, "auth")),
        feishu=(
            _parse_feishu(_section(raw, "feishu"))
            if "feishu" in raw
            else FeishuConfig()
        ),
        providers=_parse_providers(_section(raw, "providers")),
        models=_parse_models(_section(raw, "models")),
        asr=AsrConfig(
            provider=str(
                asr_raw.get("provider", asr_defaults.provider)
            ).strip(),
            model_id=str(
                asr_raw.get("model_id", asr_defaults.model_id)
            ).strip(),
        ),
        budget=BudgetConfig(
            daily_warn_usd=float(
                budget_raw.get("daily_warn_usd", budget_defaults.daily_warn_usd)
            )
        ),
        dreaming=_parse_dreaming(_section(raw, "dreaming")),
        wikis=_parse_wikis(_section(raw, "wiki")),
        workspace=_parse_workspace(
            _section(raw, "workspace"), runtime.home_dir
        ),
        specialists=_parse_specialists(_section(raw, "specialists")),
        mcp_servers=_parse_mcp_servers(_section(raw, "mcp")),
        device_link=_parse_device_link(
            _section(raw, "device_link") if "device_link" in raw else None
        ),
    )
