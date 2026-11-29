"""Unified ~/.nika/config.toml loader, home layout, and sandbox mount guards.

Spec / Ownership:
- Single source of truth for Nika v2 runtime configuration (providers, models,
  ASR, budget, dreaming, Wiki registry, sandbox profiles, specialists, auth).
- Enforces Colima virtiofs $HOME mount containment and loads ~/.nika/secrets.env
  without mutating global process environment state.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class RuntimePathsConfig:
    home_dir: Path
    db_path: Path
    memory_dir: Path
    extensions_dir: Path
    attachments_dir: Path
    logs_dir: Path
    attachments_ttl_days: int = 14
    archive_purge_retention_days: int = 30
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
    lark_cli_config: Path = Path("~/.lark-cli/config.json")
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
    model_id: str = "whisper-1"


@dataclass(frozen=True)
class BudgetConfig:
    daily_warn_usd: float = 10.0


@dataclass(frozen=True)
class DreamingConfig:
    idle_trigger_seconds: int = 300
    nightly_time: str = "03:00"
    catchup_max_age_hours: int = 24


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
class SandboxProfileConfig:
    name: str
    backend: str = "none"
    mounts: tuple[str, ...] = ()
    network: str = "default"
    approval_tier: str = "safe"


@dataclass(frozen=True)
class SandboxConfig:
    image: str = "python:3.11-slim-bookworm"
    workspace_roots: tuple[Path, ...] = ()
    scratch_root: Path = Path("~/.nika/scratch")
    proxy_url: str = ""
    denied_host_paths: tuple[Path, ...] = ()
    profiles: Mapping[str, SandboxProfileConfig] = field(default_factory=dict)


@dataclass(frozen=True)
class SpecialistRouteConfig:
    name: str
    model: str = "fast"
    sandbox_profile: str = "none"
    tools: tuple[str, ...] = ()
    mcp: tuple[str, ...] = ()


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
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    specialists: Mapping[str, SpecialistRouteConfig] = field(
        default_factory=dict
    )
    mcp_servers: Mapping[str, McpServerConfig] = field(default_factory=dict)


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


def validate_colima_mount_paths(
    paths: tuple[Path, ...], *, home_root: Path | None = None
) -> list[str]:
    """Ensure every Docker bind-mount path lives under $HOME (virtiofs rule)."""
    home = (home_root or Path.home()).expanduser().resolve()
    errors: list[str] = []
    for raw in paths:
        resolved = raw.expanduser().resolve()
        if resolved != home and home not in resolved.parents:
            errors.append(
                f"Mount path outside $HOME (invisible to Colima virtiofs): {raw}"
            )
    return errors


def _parse_runtime(raw: Mapping[str, Any]) -> RuntimePathsConfig:
    home = _expand(raw.get("home_dir", "~/.nika"))
    return RuntimePathsConfig(
        home_dir=home,
        db_path=_expand(raw.get("db_path", str(home / "nika.db"))),
        memory_dir=_expand(raw.get("memory_dir", str(home / "memory"))),
        extensions_dir=_expand(
            raw.get("extensions_dir", str(home / "extensions"))
        ),
        attachments_dir=_expand(
            raw.get("attachments_dir", str(home / "attachments"))
        ),
        logs_dir=_expand(raw.get("logs_dir", str(home / "logs"))),
        attachments_ttl_days=int(raw.get("attachments_ttl_days", 14)),
        archive_purge_retention_days=int(
            raw.get("archive_purge_retention_days", 30)
        ),
        host=str(raw.get("host", "127.0.0.1")).strip(),
        port=int(raw.get("port", 8787)),
    )


def _parse_providers(raw: Mapping[str, Any]) -> dict[str, ProviderEntry]:
    out: dict[str, ProviderEntry] = {}
    for name, cfg in raw.items():
        if not isinstance(cfg, Mapping):
            continue
        out[str(name)] = ProviderEntry(
            name=str(name),
            protocol=str(cfg.get("protocol", "openai")).strip().lower(),
            base_url=str(cfg.get("base_url", "")).strip(),
            api_key_env=str(cfg.get("api_key_env", "")).strip(),
            timeout_seconds=float(cfg.get("timeout_seconds", 90.0)),
        )
    return out


def _parse_models(raw: Mapping[str, Any]) -> dict[str, ModelEntry]:
    out: dict[str, ModelEntry] = {}
    for alias, cfg in raw.items():
        if not isinstance(cfg, Mapping):
            continue
        out[str(alias)] = ModelEntry(
            alias=str(alias),
            provider=str(cfg.get("provider", "")).strip(),
            model_id=str(cfg.get("model_id", "")).strip(),
            fallback=str(cfg.get("fallback", "")).strip(),
            vision=bool(cfg.get("vision", False)),
            input_cost_per_1m=float(cfg.get("input_cost_per_1m", 0.0)),
            output_cost_per_1m=float(cfg.get("output_cost_per_1m", 0.0)),
        )
    return out


def _parse_wikis(raw: Mapping[str, Any]) -> dict[str, WikiRepoConfig]:
    out: dict[str, WikiRepoConfig] = {}
    for name, cfg in raw.items():
        if not isinstance(cfg, Mapping):
            continue
        out[str(name)] = WikiRepoConfig(
            name=str(name),
            root_path=_expand(str(cfg.get("root_path", ""))),
            scope=str(cfg.get("scope", "")).strip(),
            protocol_file=str(cfg.get("protocol_file", "")).strip(),
            pre_read_hook=_str_tuple(cfg.get("pre_read_hook")),
            default_write_dir=str(cfg.get("default_write_dir", "")).strip(),
            default_state=str(cfg.get("default_state", "draft")).strip(),
            validate_cmd=_str_tuple(cfg.get("validate_cmd")),
            post_write_cmd=_str_tuple(cfg.get("post_write_cmd")),
        )
    return out


def _parse_sandbox(raw: Mapping[str, Any], home_dir: Path) -> SandboxConfig:
    raw_profiles = raw.get("profiles")
    profiles: dict[str, SandboxProfileConfig] = {}
    if isinstance(raw_profiles, Mapping):
        for name, pcfg in raw_profiles.items():
            if not isinstance(pcfg, Mapping):
                continue
            profiles[str(name)] = SandboxProfileConfig(
                name=str(name),
                backend=str(pcfg.get("backend", "none")).strip(),
                mounts=_str_tuple(pcfg.get("mounts")),
                network=str(pcfg.get("network", "default")).strip(),
                approval_tier=str(pcfg.get("approval_tier", "safe")).strip(),
            )
    ws_roots = tuple(_expand(p) for p in _str_tuple(raw.get("workspace_roots")))
    denied = tuple(_expand(p) for p in _str_tuple(raw.get("denied_host_paths")))
    return SandboxConfig(
        image=str(raw.get("image", "python:3.11-slim-bookworm")).strip(),
        workspace_roots=ws_roots,
        scratch_root=_expand(
            raw.get("scratch_root", str(home_dir / "scratch"))
        ),
        proxy_url=str(raw.get("proxy_url", "")).strip(),
        denied_host_paths=denied,
        profiles=profiles,
    )


def _parse_specialists(
    raw: Mapping[str, Any],
) -> dict[str, SpecialistRouteConfig]:
    out: dict[str, SpecialistRouteConfig] = {}
    for name, cfg in raw.items():
        if not isinstance(cfg, Mapping):
            continue
        out[str(name)] = SpecialistRouteConfig(
            name=str(name),
            model=str(cfg.get("model", "fast")).strip(),
            sandbox_profile=str(cfg.get("sandbox_profile", "none")).strip(),
            tools=_str_tuple(cfg.get("tools")),
            mcp=_str_tuple(cfg.get("mcp")),
        )
    return out


def _parse_mcp_servers(
    raw: Mapping[str, Any],
) -> dict[str, McpServerConfig]:
    out: dict[str, McpServerConfig] = {}
    for name, cfg in raw.items():
        if not isinstance(cfg, Mapping):
            continue
        raw_target = cfg.get("target")
        out[str(name)] = McpServerConfig(
            name=str(name),
            command=_str_tuple(cfg.get("command")),
            target=str(raw_target).strip() if raw_target else None,
            timeout_seconds=float(cfg.get("timeout_seconds", 30.0)),
        )
    return out


def _section(raw: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    val = raw.get(key)
    return val if isinstance(val, Mapping) else {}


def _parse_auth(raw: Mapping[str, Any]) -> AuthConfig:
    return AuthConfig(
        session_ttl_hours=int(raw.get("session_ttl_hours", 168)),
        max_failed_attempts=int(raw.get("max_failed_attempts", 5)),
        lockout_seconds=int(raw.get("lockout_seconds", 300)),
    )


def _parse_feishu(raw: Mapping[str, Any]) -> FeishuConfig:
    return FeishuConfig(
        credentials_source=str(
            raw.get("credentials_source", "lark_cli")
        ).strip(),
        lark_cli_config=_expand(
            raw.get("lark_cli_config", "~/.lark-cli/config.json")
        ),
        owner_open_id=str(raw.get("owner_open_id", "")).strip(),
        ws_transport=str(raw.get("ws_transport", "lark_oapi")).strip(),
    )


def _parse_dreaming(raw: Mapping[str, Any]) -> DreamingConfig:
    return DreamingConfig(
        idle_trigger_seconds=int(raw.get("idle_trigger_seconds", 300)),
        nightly_time=str(raw.get("nightly_time", "03:00")).strip(),
        catchup_max_age_hours=int(raw.get("catchup_max_age_hours", 24)),
    )


def load_nika_config(path: Path | None = None) -> NikaConfig:
    """Load ~/.nika/config.toml or return safe defaults when absent."""
    target = (path or Path("~/.nika/config.toml")).expanduser()
    raw: dict[str, Any] = {}
    if target.is_file():
        with target.open("rb") as fp:
            raw = tomllib.load(fp)
    runtime = _parse_runtime(_section(raw, "runtime"))
    asr_raw = _section(raw, "asr")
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
            provider=str(asr_raw.get("provider", "")).strip(),
            model_id=str(asr_raw.get("model_id", "whisper-1")).strip(),
        ),
        budget=BudgetConfig(
            daily_warn_usd=float(budget_raw.get("daily_warn_usd", 10.0))
        ),
        dreaming=_parse_dreaming(_section(raw, "dreaming")),
        wikis=_parse_wikis(_section(raw, "wiki")),
        sandbox=_parse_sandbox(_section(raw, "sandbox"), runtime.home_dir),
        specialists=_parse_specialists(_section(raw, "specialists")),
        mcp_servers=_parse_mcp_servers(_section(raw, "mcp")),
    )
