"""Live Feishu bridge supervisor: hot-reconnect, status, and credential probe."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from nika.config import load_nika_config
from nika.core.attachments import AttachmentStore
from nika.im.feishu import FeishuTransport
from nika.im.feishu_live import load_feishu_credentials
from nika.im_settings import ImSettingsStore

from .assembly import (
    _feishu_allowlist,
    _select_feishu_transport,
)

logger = logging.getLogger(__name__)


def bridge_status_of(bridge: Any, mode: str) -> dict[str, Any]:
    if bridge is None:
        return {"connected": False, "card_actions_ready": False, "mode": mode}
    connected = bool(getattr(bridge, "connected", False))
    cards = bool(getattr(bridge, "card_actions_ready", connected))
    return {
        "connected": connected,
        "card_actions_ready": cards,
        "mode": mode,
    }


async def stop_bridge_safely(bridge: Any) -> None:
    if bridge is None:
        return
    batcher = getattr(bridge, "batcher", None)
    if batcher is not None:
        await batcher.close()
    await asyncio.to_thread(bridge.stop)


class FeishuBridgeSupervisor:
    """Owns the active Feishu bridge and swaps it live on IM config saves."""

    def __init__(
        self,
        *,
        home_dir: Path,
        env: Mapping[str, str],
        scheduler: Any,
        listener: Any,
        attachments: AttachmentStore,
        bridge: Any,
        mode: str,
        configure_ws: Callable[..., Any],
        config_path: Path | None = None,
        allowlist: frozenset[str] = frozenset(),
    ) -> None:
        self._home_dir = home_dir
        self._config_path = config_path or (home_dir / "config.toml")
        self._env = dict(env)
        self._scheduler = scheduler
        self._listener = listener
        self._attachments = attachments
        self._bridge = bridge
        self.allowlist = allowlist
        self._mode = mode
        self._configure_ws = configure_ws
        self._lock = asyncio.Lock()
        self.im_store = ImSettingsStore(home_dir / "im_settings.toml")
        self.tx: FeishuTransport = scheduler._deps.feishu_transport

    def status(self) -> dict[str, Any]:
        return bridge_status_of(self._bridge, self._mode)

    def credential_probe(self) -> tuple[str, bool, str]:
        app_id = self._env.get("NIKA_FEISHU_APP_ID", "").strip()
        secret = self._env.get("NIKA_FEISHU_APP_SECRET", "").strip()
        if app_id and secret:
            owner = self._env.get("NIKA_FEISHU_OWNER_OPEN_ID", "").strip()
            return app_id, True, owner
        cfg = load_nika_config(self._config_path)
        path = cfg.feishu.lark_cli_config.expanduser()
        if not path.is_file():
            return "", False, ""
        try:
            creds = load_feishu_credentials(path)
        except Exception:  # noqa: BLE001
            return "", False, ""
        return creds.app_id, bool(creds.app_secret), creds.owner_open_id

    def home_channel(self) -> str:
        try:
            return self.im_store.load().home_channel_id
        except Exception:  # noqa: BLE001
            return ""

    async def reload(self, env: Mapping[str, str]) -> dict[str, Any]:
        """Refresh env snapshot (e.g. secrets.env on SIGHUP) and reconnect."""
        async with self._lock:
            previous_env = self._env
            self._env = dict(env)
            try:
                return await self._reconnect_locked()
            except Exception:
                self._env = previous_env
                raise

    async def reconnect(self) -> dict[str, Any]:
        async with self._lock:
            return await self._reconnect_locked()

    async def _reconnect_locked(self) -> dict[str, Any]:
        cfg = load_nika_config(self._config_path)
        mode = cfg.feishu.ws_transport
        try:
            tx, creds = _select_feishu_transport(cfg, self._env)
            allow = _feishu_allowlist(cfg, creds, self._env)
            next_bridge = self._configure_ws(
                cfg=cfg,
                credentials=creds,
                scheduler=self._scheduler,
                transport=tx,
                attachments=self._attachments,
                allowlist=allow,
                env=self._env,
                im_settings_store=self.im_store,
            )
            loop = asyncio.get_running_loop()
            if next_bridge is not None:
                next_bridge.start(loop)
                for _ in range(12):
                    probe = bridge_status_of(next_bridge, mode)
                    if probe["connected"] and probe["card_actions_ready"]:
                        break
                    await asyncio.sleep(0.1)
        except Exception:
            logger.exception("Feishu IM reconnect failed; keeping current")
            raise
        previous = self._bridge
        previous_live = previous is not None and bool(
            getattr(previous, "connected", False)
        )
        next_ready = next_bridge is None or bool(
            getattr(next_bridge, "connected", False)
        )
        if previous_live and not next_ready:
            if next_bridge is not None and next_bridge is not previous:
                await stop_bridge_safely(next_bridge)
            err = RuntimeError(
                "Feishu IM bridge did not connect; keeping current bridge"
            )
            logger.error("%s", err)
            raise err
        self._bridge = next_bridge
        self.allowlist = allow
        self._mode = mode
        self.tx = tx
        self._scheduler._deps.feishu_transport = tx
        self._listener._transport = tx
        if previous is not next_bridge:
            await stop_bridge_safely(previous)
        return self.status()

    async def close(self) -> None:
        await stop_bridge_safely(self._bridge)
        self._bridge = None
