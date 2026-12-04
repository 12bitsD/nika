"""User-managed IM settings overlay (~/.nika/im_settings.toml)."""

from __future__ import annotations

import json
import os
import re
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_OPEN_ID_RE = re.compile(r"ou_[A-Za-z0-9_-]+")
_CHAT_ID_RE = re.compile(r"oc_[A-Za-z0-9_-]+")
_VALID_TRANSPORTS = ("", "lark_cli_event", "lark_oapi")


@dataclass(frozen=True)
class ImSettings:
    """Editable Feishu IM preferences layered over config.toml [feishu]."""

    enabled: bool = True
    ws_transport: str = ""
    owner_open_id: str = ""
    allowlist: tuple[str, ...] = ()
    home_thread_key: str = ""
    home_channel_id: str = ""
    burst_enabled: bool = True
    burst_window_ms: int = 800


def _clean_open_id(raw: str, *, required: bool = False) -> str:
    cleaned = raw.strip()
    if not cleaned and not required:
        return ""
    if not _OPEN_ID_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid Feishu open_id: {raw!r}")
    return cleaned


def _clean_chat_id(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned and not _CHAT_ID_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid Feishu chat_id: {raw!r}")
    return cleaned


def _clean_allowlist(items: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    for item in items:
        oid = _clean_open_id(str(item), required=True)
        if oid not in out:
            out.append(oid)
    return tuple(out)


def validate_im_settings(s: ImSettings) -> ImSettings:
    mode = s.ws_transport.strip().lower()
    if mode not in _VALID_TRANSPORTS:
        raise ValueError(
            f"Invalid ws_transport '{s.ws_transport}'; "
            "use 'lark_cli_event' or 'lark_oapi'"
        )
    window = int(s.burst_window_ms)
    if not 0 <= window <= 5000:
        raise ValueError("burst_window_ms must be between 0 and 5000")
    owner = _clean_open_id(s.owner_open_id)
    allow = list(_clean_allowlist(s.allowlist))
    if owner and owner not in allow:
        allow.insert(0, owner)
    channel = _clean_chat_id(s.home_channel_id)
    home_tk = s.home_thread_key.strip() if channel else ""
    if channel and not home_tk:
        home_tk = f"feishu:dm:{channel}"
    return ImSettings(
        enabled=bool(s.enabled),
        ws_transport=mode,
        owner_open_id=owner,
        allowlist=tuple(allow),
        home_thread_key=home_tk,
        home_channel_id=channel,
        burst_enabled=bool(s.burst_enabled),
        burst_window_ms=window,
    )


def _parse_settings(raw: Mapping[str, Any]) -> ImSettings:
    feishu = raw.get("feishu") or {}
    section: Mapping[str, Any] = (
        feishu if isinstance(feishu, Mapping) else {}
    )
    raw_allow = section.get("allowlist") or []
    allow_items = (
        [str(x) for x in raw_allow] if isinstance(raw_allow, list) else []
    )
    return validate_im_settings(
        ImSettings(
            enabled=bool(section.get("enabled", True)),
            ws_transport=str(section.get("ws_transport", "")),
            owner_open_id=str(section.get("owner_open_id", "")),
            allowlist=tuple(allow_items),
            home_thread_key=str(section.get("home_thread_key", "")),
            home_channel_id=str(section.get("home_channel_id", "")),
            burst_enabled=bool(section.get("burst_enabled", True)),
            burst_window_ms=int(section.get("burst_window_ms", 800)),
        )
    )


class ImSettingsStore:
    """Atomic 0600 persistence for IM settings and /set-home binding."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def _guard(self) -> None:
        if self._path.is_symlink():
            raise PermissionError(
                f"Refusing symlink IM settings file: {self._path}"
            )

    def load(self) -> ImSettings:
        self._guard()
        if not self._path.is_file():
            return ImSettings()
        raw: dict[str, Any] = tomllib.loads(
            self._path.read_text(encoding="utf-8")
        )
        return _parse_settings(raw)

    def save(self, settings: ImSettings) -> ImSettings:
        clean = validate_im_settings(settings)
        self._guard()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "# Managed by Nika IM settings; merged over config.toml.",
            "[feishu]",
            f"enabled = {'true' if clean.enabled else 'false'}",
            f"ws_transport = {json.dumps(clean.ws_transport)}",
            f"owner_open_id = {json.dumps(clean.owner_open_id)}",
            "allowlist = " + json.dumps(list(clean.allowlist)),
            f"home_thread_key = {json.dumps(clean.home_thread_key)}",
            f"home_channel_id = {json.dumps(clean.home_channel_id)}",
            f"burst_enabled = {'true' if clean.burst_enabled else 'false'}",
            f"burst_window_ms = {clean.burst_window_ms}",
            "",
        ]
        fd, tmp_name = tempfile.mkstemp(
            prefix=".im-settings-", suffix=".tmp", dir=self._path.parent
        )
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write("\n".join(lines))
            os.replace(tmp_path, self._path)
        finally:
            tmp_path.unlink(missing_ok=True)
        return clean

    def set_home(self, thread_key: str, channel_id: str) -> ImSettings:
        cur = self.load()
        return self.save(
            ImSettings(
                enabled=cur.enabled,
                ws_transport=cur.ws_transport,
                owner_open_id=cur.owner_open_id,
                allowlist=cur.allowlist,
                home_thread_key=thread_key,
                home_channel_id=channel_id,
                burst_enabled=cur.burst_enabled,
                burst_window_ms=cur.burst_window_ms,
            )
        )

    def clear_home(self) -> ImSettings:
        return self.set_home("", "")

    def apply_to_raw(self, raw: dict[str, Any]) -> None:
        if not self._path.is_file():
            return
        s = self.load()
        base = raw.get("feishu") or {}
        section = dict(base) if isinstance(base, Mapping) else {}
        section["credentials_source"] = (
            str(section.get("credentials_source") or "lark_cli")
            if s.enabled
            else "none"
        )
        if s.ws_transport:
            section["ws_transport"] = s.ws_transport
        if s.owner_open_id:
            section["owner_open_id"] = s.owner_open_id
        if s.allowlist:
            section["allowlist"] = list(s.allowlist)
        section["burst_enabled"] = s.burst_enabled
        section["burst_window_ms"] = s.burst_window_ms
        raw["feishu"] = section
