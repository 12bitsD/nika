"""Unified ~/.nika/config.toml loader, home layout, and workspace configuration.

Spec / Ownership:
- Single source of truth for Nika v2 runtime configuration (providers, models,
  ASR, budget, dreaming, Wiki registry, workspaces, specialists, auth).
- Loads ~/.nika/secrets.env without mutating global process environment state.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import tempfile
import tomllib
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from nika.model_catalog import (
    DEFAULT_CONTEXT_WINDOW,
    normalize_max_output_tokens,
)
from nika.tool_compact import normalize_disclosure_mode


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
            "Consumed by VisionModelProvider to expand local image attachments "
            "into native multimodal request blocks."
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
DEFAULT_OUTPUT_EVENTS_RETENTION_DAYS = 14
DEFAULT_ASR_MODEL_ID = "whisper-1"
DEFAULT_DREAMING_CATCHUP_MAX_AGE_HOURS = 24
# Fixed output budget for standalone eval runners; daemon providers scale
# per model via default_max_output_tokens() up to DEFAULT_MAX_OUTPUT_TOKENS.
DEFAULT_EVAL_MAX_TOKENS = 16_384
DEFAULT_MAX_TOKENS = DEFAULT_EVAL_MAX_TOKENS
DEFAULT_MIN_OUTPUT_TOKENS = 4_096
DEFAULT_MAX_OUTPUT_TOKENS = 65_536
DEFAULT_LOOP_OUTPUT_RESERVE = 8_192


def default_max_output_tokens(context_window: int) -> int:
    """Scale default output budget with context window, up to 64K."""
    window = max(1, int(context_window))
    return min(
        DEFAULT_MAX_OUTPUT_TOKENS,
        max(DEFAULT_MIN_OUTPUT_TOKENS, window // 4),
    )


def default_loop_output_reserve(context_window: int) -> int:
    """Keep compaction reserve modest (<=8K, ~1/8 window) on small models."""
    window = max(1, int(context_window))
    floor = min(2_048, window // 2)
    return min(DEFAULT_LOOP_OUTPUT_RESERVE, max(floor, window // 8))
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
    output_events_retention_days: int = DEFAULT_OUTPUT_EVENTS_RETENTION_DAYS
    tool_disclosure: str = "auto"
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
    allowlist: tuple[str, ...] = ()
    burst_enabled: bool = True
    burst_window_ms: int = 800


@dataclass(frozen=True)
class ProviderEntry:
    name: str
    protocol: str
    base_url: str
    api_key_env: str
    timeout_seconds: float = 90.0
    parameters: Mapping[str, Any] = field(default_factory=dict)
    auth: str = ""


@dataclass(frozen=True)
class ModelEntry:
    alias: str
    provider: str
    model_id: str
    fallback: str = ""
    vision: bool = False
    input_cost_per_1m: float = 0.0
    output_cost_per_1m: float = 0.0
    context_window: int = DEFAULT_CONTEXT_WINDOW
    max_output_tokens: int | None = None
    cached_input_cost_per_1m: float | None = None


@dataclass(frozen=True)
class AsrConfig:
    provider: str = ""
    model_id: str = DEFAULT_ASR_MODEL_ID


@dataclass(frozen=True)
class BudgetConfig:
    daily_warn_usd: float = 10.0


@dataclass(frozen=True)
class DreamingConfig:
    idle_trigger_seconds: int = 1800
    nightly_time: str = "03:00"
    catchup_max_age_hours: int = DEFAULT_DREAMING_CATCHUP_MAX_AGE_HOURS
    session_pipeline: bool = False
    runtime_ops: bool = False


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
class SkillsConfig:
    """Full-catalog system-prompt rendering (all visible names kept)."""

    catalog_budget_chars: int = 16000
    catalog_entry_chars: int = 160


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
    url: str | None = None
    headers_env: str | None = None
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
    skills: SkillsConfig = field(default_factory=SkillsConfig)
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


_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def upsert_secret_env(secrets_path: Path, key: str, value: str) -> None:
    """Atomically set one KEY=VALUE in secrets.env (0600), keeping other lines."""
    clean_key = key.strip()
    clean_val = value.strip()
    if not _ENV_KEY_RE.fullmatch(clean_key):
        raise ValueError(f"Invalid environment variable name: {key!r}")
    if not clean_val or "\n" in clean_val or "\r" in clean_val:
        raise ValueError("Secret value must be a non-empty single line")
    target = secrets_path.expanduser()
    if target.is_symlink():
        raise PermissionError(f"Refusing symlink secrets target: {target}")
    existing = target.read_text(encoding="utf-8") if target.is_file() else ""
    prefix = f"{clean_key}="
    export_prefix = f"export {clean_key}="
    replaced = False
    out_lines: list[str] = []
    for line in existing.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(prefix) or stripped.startswith(export_prefix):
            if not replaced:
                out_lines.append(f"{clean_key}={clean_val}")
                replaced = True
            continue
        out_lines.append(line)
    if not replaced:
        out_lines.append(f"{clean_key}={clean_val}")
    content = "\n".join(out_lines).strip("\n") + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".secrets-", suffix=".tmp", dir=target.parent
    )
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(content)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)


def _s(raw: Mapping[str, Any], key: str, default: str = "") -> str:
    return str(raw.get(key, default)).strip()


def _parse_runtime(raw: Mapping[str, Any]) -> RuntimePathsConfig:
    if "dispatch_mode" in raw:
        raise ValueError(
            "[runtime] dispatch_mode has been removed; delete it from config"
        )
    home = _expand(raw.get("home_dir", "~/.nika"))
    d = RuntimePathsConfig(
        home_dir=home,
        db_path=home / "nika.storage.db",
        memory_dir=home / "memory",
        extensions_dir=home / "extensions",
        attachments_dir=home / "attachments",
        logs_dir=home / "logs",
    )
    return RuntimePathsConfig(
        home_dir=home,
        db_path=_expand(raw.get("db_path", d.db_path)),
        memory_dir=_expand(raw.get("memory_dir", d.memory_dir)),
        extensions_dir=_expand(raw.get("extensions_dir", d.extensions_dir)),
        attachments_dir=_expand(raw.get("attachments_dir", d.attachments_dir)),
        logs_dir=_expand(raw.get("logs_dir", d.logs_dir)),
        attachments_ttl_days=int(
            raw.get("attachments_ttl_days", d.attachments_ttl_days)
        ),
        archive_purge_retention_days=int(
            raw.get(
                "archive_purge_retention_days",
                d.archive_purge_retention_days,
            )
        ),
        output_events_retention_days=int(
            raw.get(
                "output_events_retention_days",
                d.output_events_retention_days,
            )
        ),
        tool_disclosure=normalize_disclosure_mode(
            raw.get("tool_disclosure", d.tool_disclosure)
        ),
        host=_s(raw, "host", d.host),
        port=int(raw.get("port", d.port)),
    )


def canonical_protocol(raw: str) -> str:
    """Normalize provider protocol aliases to their canonical wire name."""
    proto = raw.strip().lower()
    if proto in ("openai-responses", "responses"):
        return "openai-responses"
    return proto


def _provider_parameters(cfg: Mapping[str, Any]) -> dict[str, Any]:
    raw = cfg.get("parameters", cfg.get("default_parameters", {}))
    return dict(raw) if isinstance(raw, Mapping) else {}


def _parse_providers(raw: Mapping[str, Any]) -> dict[str, ProviderEntry]:
    d = ProviderEntry(name="", protocol="openai", base_url="", api_key_env="")
    return {
        str(name): ProviderEntry(
            name=str(name),
            protocol=canonical_protocol(_s(cfg, "protocol", d.protocol)),
            base_url=_s(cfg, "base_url", d.base_url),
            api_key_env=_s(cfg, "api_key_env", d.api_key_env),
            timeout_seconds=float(
                cfg.get("timeout_seconds", d.timeout_seconds)
            ),
            parameters=_provider_parameters(cfg),
            auth=_s(cfg, "auth", d.auth),
        )
        for name, cfg in raw.items()
        if isinstance(cfg, Mapping)
    }


def _optional_cost_per_1m(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    return max(0.0, float(raw))


def _parse_models(raw: Mapping[str, Any]) -> dict[str, ModelEntry]:
    d = ModelEntry(alias="", provider="", model_id="")
    return {
        str(alias): ModelEntry(
            alias=str(alias),
            provider=_s(cfg, "provider", d.provider),
            model_id=_s(cfg, "model_id", d.model_id),
            fallback=_s(cfg, "fallback", d.fallback),
            vision=bool(cfg.get("vision", d.vision)),
            input_cost_per_1m=float(
                cfg.get("input_cost_per_1m", d.input_cost_per_1m)
            ),
            output_cost_per_1m=float(
                cfg.get("output_cost_per_1m", d.output_cost_per_1m)
            ),
            cached_input_cost_per_1m=_optional_cost_per_1m(
                cfg.get("cached_input_cost_per_1m")
            ),
            context_window=int(
                cfg.get(
                    "context_window",
                    cfg.get("context_size", d.context_window),
                )
            ),
            max_output_tokens=normalize_max_output_tokens(
                cfg.get("max_output_tokens")
            ),
        )
        for alias, cfg in raw.items()
        if isinstance(cfg, Mapping)
    }


def _parse_wikis(raw: Mapping[str, Any]) -> dict[str, WikiRepoConfig]:
    d = WikiRepoConfig(name="", root_path=Path(""))
    return {
        str(name): WikiRepoConfig(
            name=str(name),
            root_path=_expand(str(cfg.get("root_path", d.root_path))),
            scope=_s(cfg, "scope", d.scope),
            protocol_file=_s(cfg, "protocol_file", d.protocol_file),
            pre_read_hook=_str_tuple(
                cfg.get("pre_read_hook", list(d.pre_read_hook))
            ),
            default_write_dir=_s(cfg, "default_write_dir", d.default_write_dir),
            default_state=_s(cfg, "default_state", d.default_state),
            validate_cmd=_str_tuple(
                cfg.get("validate_cmd", list(d.validate_cmd))
            ),
            post_write_cmd=_str_tuple(
                cfg.get("post_write_cmd", list(d.post_write_cmd))
            ),
        )
        for name, cfg in raw.items()
        if isinstance(cfg, Mapping)
    }


def _parse_workspace(raw: Mapping[str, Any], home_dir: Path) -> WorkspaceConfig:
    d = WorkspaceConfig(scratch_root=home_dir / "scratch")
    return WorkspaceConfig(
        roots=tuple(
            _expand(p) for p in _str_tuple(raw.get("roots", list(d.roots)))
        ),
        scratch_root=_expand(raw.get("scratch_root", d.scratch_root)),
    )


def _parse_specialists(
    raw: Mapping[str, Any],
) -> dict[str, SpecialistRouteConfig]:
    d = SpecialistRouteConfig(name="")
    return {
        str(name): SpecialistRouteConfig(
            name=str(name),
            model=_s(cfg, "model", d.model),
            tools=_str_tuple(cfg.get("tools", list(d.tools))),
            mcp=_str_tuple(cfg.get("mcp", list(d.mcp))),
        )
        for name, cfg in raw.items()
        if isinstance(cfg, Mapping)
    }


def _parse_mcp_servers(
    raw: Mapping[str, Any],
) -> dict[str, McpServerConfig]:
    d = McpServerConfig(name="")
    return {
        str(name): McpServerConfig(
            name=str(name),
            command=_str_tuple(cfg.get("command", list(d.command))),
            url=_s(cfg, "url") or None,
            headers_env=_s(cfg, "headers_env") or None,
            target=_s(cfg, "target") if cfg.get("target", d.target) else None,
            timeout_seconds=float(
                cfg.get("timeout_seconds", d.timeout_seconds)
            ),
        )
        for name, cfg in raw.items()
        if isinstance(cfg, Mapping)
    }


def _parse_device_link(
    raw: Mapping[str, Any] | None,
) -> DeviceLinkConfig | None:
    if raw is None:
        return None
    d = DeviceLinkConfig(hub_url="")
    hub_url = _s(raw, "hub_url")
    if not hub_url:
        raise ValueError("[device_link].hub_url is required")
    raw_ca = _s(raw, "ca_path")
    return DeviceLinkConfig(
        hub_url=hub_url,
        binary=_s(raw, "binary", d.binary) or d.binary,
        ca_path=_expand(raw_ca) if raw_ca else None,
        state_dir=_expand(raw.get("state_dir", d.state_dir)),
        token_env=_s(raw, "token_env", d.token_env) or d.token_env,
    )


def _section(raw: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    val = raw.get(key)
    return val if isinstance(val, Mapping) else {}


def _parse_auth(raw: Mapping[str, Any]) -> AuthConfig:
    d = AuthConfig()
    return AuthConfig(
        session_ttl_hours=int(
            raw.get("session_ttl_hours", d.session_ttl_hours)
        ),
        max_failed_attempts=int(
            raw.get("max_failed_attempts", d.max_failed_attempts)
        ),
        lockout_seconds=int(raw.get("lockout_seconds", d.lockout_seconds)),
    )


def _parse_feishu(raw: Mapping[str, Any]) -> FeishuConfig:
    d = FeishuConfig()
    return FeishuConfig(
        credentials_source=_s(raw, "credentials_source", "lark_cli"),
        lark_cli_config=_expand(raw.get("lark_cli_config", d.lark_cli_config)),
        owner_open_id=_s(raw, "owner_open_id", d.owner_open_id),
        ws_transport=_s(raw, "ws_transport", d.ws_transport),
        allowlist=_str_tuple(raw.get("allowlist")),
        burst_enabled=bool(raw.get("burst_enabled", d.burst_enabled)),
        burst_window_ms=int(raw.get("burst_window_ms", d.burst_window_ms)),
    )


def _parse_skills(raw: Mapping[str, Any]) -> SkillsConfig:
    d = SkillsConfig()
    return SkillsConfig(
        catalog_budget_chars=int(
            raw.get("catalog_budget_chars", d.catalog_budget_chars)
        ),
        catalog_entry_chars=max(
            8, int(raw.get("catalog_entry_chars", d.catalog_entry_chars))
        ),
    )


def _parse_dreaming(raw: Mapping[str, Any]) -> DreamingConfig:
    d = DreamingConfig()
    return DreamingConfig(
        idle_trigger_seconds=int(
            raw.get("idle_trigger_seconds", d.idle_trigger_seconds)
        ),
        nightly_time=_s(raw, "nightly_time", d.nightly_time),
        catchup_max_age_hours=int(
            raw.get("catchup_max_age_hours", d.catchup_max_age_hours)
        ),
        session_pipeline=bool(
            raw.get("session_pipeline", d.session_pipeline)
        ),
        runtime_ops=bool(raw.get("runtime_ops", d.runtime_ops)),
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


_PRICING_KEYS = (
    "input_cost_per_1m",
    "output_cost_per_1m",
    "cached_input_cost_per_1m",
)


def _read_catalog_pricing_overrides(
    catalog_path: Path,
) -> dict[str, Mapping[str, Any]]:
    if catalog_path.is_symlink() or not catalog_path.is_file():
        return {}
    try:
        data = tomllib.loads(catalog_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    models = data.get("models")
    if not isinstance(models, Mapping):
        return {}
    return {
        str(alias): cfg
        for alias, cfg in models.items()
        if isinstance(cfg, Mapping)
    }


def _restore_unspecified_pricing(
    raw: dict[str, Any],
    base_models: Mapping[str, Any],
    catalog_models: Mapping[str, Mapping[str, Any]],
) -> None:
    models = raw.get("models")
    if not isinstance(models, dict):
        return
    for alias, target in models.items():
        if not isinstance(target, dict):
            continue
        explicit = catalog_models.get(str(alias), {})
        base = base_models.get(str(alias))
        base_map = base if isinstance(base, Mapping) else {}
        for key in _PRICING_KEYS:
            if key in explicit and explicit[key] is not None:
                target[key] = explicit[key]
            elif key in base_map and base_map[key] is not None:
                target[key] = base_map[key]
            elif key == "cached_input_cost_per_1m":
                target.pop(key, None)


def load_nika_config(path: Path | None = None) -> NikaConfig:
    """Load ~/.nika/config.toml or return safe defaults when absent."""
    target = (path or home_layout().config_path).expanduser()
    raw: dict[str, Any] = {}
    if target.is_file():
        with target.open("rb") as fp:
            raw = tomllib.load(fp)
    from nika.im_settings import ImSettingsStore
    from nika.model_catalog import ModelCatalogStore

    base_models = dict(_section(raw, "models"))
    catalog_path = target.parent / "model_catalog.toml"
    catalog_pricing = _read_catalog_pricing_overrides(catalog_path)
    ModelCatalogStore(catalog_path).apply_to_raw(
        raw, base_default=DEFAULT_MODEL_ALIAS
    )
    _restore_unspecified_pricing(raw, base_models, catalog_pricing)

    ImSettingsStore(target.parent / "im_settings.toml").apply_to_raw(raw)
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
        skills=_parse_skills(_section(raw, "skills")),
        wikis=_parse_wikis(_section(raw, "wiki")),
        workspace=_parse_workspace(
            _section(raw, "workspace"), runtime.home_dir
        ),
        specialists=_parse_specialists(_section(raw, "specialists")),
        mcp_servers=_parse_mcp_servers(
            _section(raw, "mcp") or _section(raw, "mcp_servers")
        ),
        device_link=_parse_device_link(
            _section(raw, "device_link") if "device_link" in raw else None
        ),
    )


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

DEFAULT_EVAL_MODEL = "kimi-k3.1-pro"
DEFAULT_EVAL_TIMEOUT = 90.0


# --- TOML layout helpers (shared with skills.plugin_convert) -----------------
# These keep line-level edits comment-preserving: they only touch the target
# key inside a table body and leave every other byte of the document alone.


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
                code[offset + k] and text[offset + k] not in " \t\r\n"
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


def _split_inline_comment(line: str) -> tuple[str, str]:
    """Split one TOML line into (code, trailing `#` comment)."""
    quote = ""
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in ('"', "'"):
            quote = ch
        elif ch == "#":
            return line[:i], line[i:].rstrip()
        i += 1
    return line, ""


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
    # Only a comment on the closing line survives; comments inside a replaced
    # multi-line value belong to the value being dropped.
    tail_lines = body[m.start() : end].splitlines()
    _code, comment = (
        _split_inline_comment(tail_lines[-1])
        if tail_lines
        else (body[:0], "")
    )
    line = new_line.rstrip("\n")
    if comment:
        line = f"{line}  {comment}"
    return body[: m.start()] + indent + line + "\n" + body[end:]


def _atomic_write_text(path: Path, text: str) -> None:
    """Replace `path` via a sibling temp file, keeping its permission bits."""
    mode: int | None = None
    with suppress(FileNotFoundError, NotADirectoryError):
        mode = stat.S_IMODE(path.stat().st_mode)
    fd, temp_name = tempfile.mkstemp(
        prefix=".config-", suffix=".tmp", dir=path.parent
    )
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(temp, mode)
        os.replace(temp, path)
    except BaseException:
        with suppress(OSError):
            temp.unlink(missing_ok=True)
        raise


def _parse_config_text(text: str) -> Mapping[str, Any]:
    if not text.strip():
        return {}
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"config.toml is not valid TOML: {exc}") from exc


def _unwrap_mapping(parsed: Mapping[str, Any], table: str) -> Mapping[str, Any]:
    section = parsed.get(table)
    return section if isinstance(section, Mapping) else {}


def _newline_style(text: str) -> str:
    """Detect CRLF documents so the rewrite keeps the original line endings."""
    if "\r\n" in text and "\n" not in text.replace("\r\n", ""):
        return "\r\n"
    return "\n"


def _has_budget_header(text: str) -> bool:
    return any(
        path == ("budget",) and not is_array
        for path, is_array, _body_start, _body_end in _table_spans(text)
    )


def write_daily_warn_usd(config_path: Path, value: float) -> None:
    """Persist `[budget].daily_warn_usd` in place, keeping every other line.

    The rewrite is validated with tomllib before and after the edit and the
    original file stays untouched when anything fails.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("daily_warn_usd must be a finite non-negative number")
    amount = float(value)
    if not math.isfinite(amount) or amount < 0.0:
        raise ValueError("daily_warn_usd must be a finite non-negative number")

    target = Path(config_path).expanduser()
    if target.is_symlink():
        target = target.resolve()
    text = ""
    if target.is_file():
        with target.open("r", encoding="utf-8", newline="") as fh:
            text = fh.read()
    before = _parse_config_text(text)
    if "budget" in before and not _has_budget_header(text):
        raise ValueError(
            "config.toml defines budget as an inline table or dotted keys; "
            "use a [budget] table header before saving daily_warn_usd"
        )

    newline = _newline_style(text)
    working = text.replace("\r\n", "\n") if newline == "\r\n" else text

    key_line = f"daily_warn_usd = {amount!r}"
    rendered = _set_budget_key_line(working, key_line)

    after = _parse_config_text(rendered)
    budget = _unwrap_mapping(after, "budget")
    if budget.get("daily_warn_usd") != amount:
        raise ValueError("config.toml write failed to round-trip daily_warn_usd")
    if _without_key(_unwrap_mapping(before, "budget"), "daily_warn_usd") != (
        _without_key(budget, "daily_warn_usd")
    ):
        raise ValueError("config.toml write altered other [budget] settings")
    if {k: v for k, v in before.items() if k != "budget"} != {
        k: v for k, v in after.items() if k != "budget"
    }:
        raise ValueError("config.toml write altered unrelated config tables")

    if newline == "\r\n":
        rendered = rendered.replace("\n", "\r\n")
    if not target.parent.is_dir():
        raise FileNotFoundError(f"config directory missing: {target.parent}")
    _atomic_write_text(target, rendered)


def _without_key(table: Mapping[str, Any], key: str) -> dict[str, Any]:
    return {k: v for k, v in table.items() if k != key}


def _set_budget_key_line(text: str, key_line: str) -> str:
    """Rewrite the budget table body (or append a fresh `[budget]` table)."""
    edits: list[tuple[int, int, str]] = []
    for path, is_array, body_start, body_end in _table_spans(text):
        if is_array or path != ("budget",):
            continue
        body = text[body_start:body_end]
        replaced = _replace_key_in_span(body, "daily_warn_usd", key_line)
        if replaced is not None:
            new_body = replaced
        elif body_start > 0 and text[body_start - 1] != "\n":
            # `[budget]` sits at EOF without a trailing newline.
            new_body = f"\n{key_line}\n{body}"
        else:
            new_body = f"{key_line}\n{body}"
        edits.append((body_start, body_end, new_body))

    if edits:
        if len(edits) > 1:
            raise ValueError("config.toml defines more than one [budget] table")
        start, end, replacement = edits[0]
        out = text[:start] + replacement + text[end:]
    else:
        if not text.strip():
            out = f"[budget]\n{key_line}\n"
        else:
            base = text if text.endswith("\n") else text + "\n"
            out = f"{base}\n[budget]\n{key_line}\n"
    if not out.endswith("\n"):
        out += "\n"
    return out
