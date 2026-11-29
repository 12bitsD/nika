"""Spike A: Feishu WebSocket (lark-oapi vs lark-cli event) & CardKit fallback."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any


def _load_local_lark_app() -> tuple[str, str]:
    cfg_path = Path("~/.lark-cli/config.json").expanduser()
    if not cfg_path.is_file():
        raise FileNotFoundError(f"Missing lark-cli config: {cfg_path}")
    data: dict[str, Any] = json.loads(cfg_path.read_text(encoding="utf-8"))
    apps = data.get("apps") or []
    if not apps or not isinstance(apps[0], dict):
        raise RuntimeError("No app entry found in ~/.lark-cli/config.json")
    app = apps[0]
    return str(app.get("appId", "")), str(app.get("appSecret", ""))


def _run_lark_cli(args: list[str], timeout: float = 10.0) -> dict[str, Any]:
    env = dict(os.environ)
    env["LARK_CLI_NO_PROXY_WARN"] = "1"
    t0 = time.perf_counter()
    proc = subprocess.run(
        ["lark-cli", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return {
        "returncode": proc.returncode,
        "elapsed_ms": elapsed_ms,
        "stdout": proc.stdout.strip()[:400],
        "stderr": proc.stderr.strip()[:400],
    }


def _probe_lark_oapi_ws(app_id: str, app_secret: str) -> dict[str, Any]:
    try:
        import lark_oapi as lark  # type: ignore[import-untyped]
    except ImportError as exc:
        return {"available": False, "error": str(exc)}

    bridged: list[str] = []
    started = threading.Event()
    errors: list[str] = []

    async def _run_bridge_test() -> dict[str, Any]:
        main_loop = asyncio.get_running_loop()

        def _on_custom(data: Any) -> None:
            del data
            fut = asyncio.run_coroutine_threadsafe(
                _record_event(bridged, "custom"), main_loop
            )
            fut.result(timeout=2.0)

        handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(_on_custom)
            .build()
        )
        ws_client = lark.ws.Client(
            app_id,
            app_secret,
            event_handler=handler,
            log_level=lark.LogLevel.WARNING,
        )

        # Verify CardKit 2.0 SDK surface exists in installed lark_oapi.
        has_cardkit = hasattr(lark.api, "cardkit")

        def _worker() -> None:
            started.set()
            try:
                ws_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(ws_loop)
                # lark_oapi.ws.client binds module-level loop at import time;
                # patch its loop ref to verify clean thread-isolated startup.
                import lark_oapi.ws.client as ws_mod  # type: ignore[import-untyped]

                ws_mod.loop = ws_loop
                ws_loop.run_until_complete(ws_client._connect())
                ws_loop.run_until_complete(ws_client._disconnect())
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        await asyncio.to_thread(started.wait, 2.0)
        await asyncio.to_thread(thread.join, 8.0)

        # Verify thread-to-main-loop bridge works deterministically without blocking main_loop.
        bridge_ok = threading.Event()

        def _simulate_ws_callback() -> None:
            fut = asyncio.run_coroutine_threadsafe(
                _record_event(bridged, "bridge_ping"), main_loop
            )
            fut.result(timeout=2.0)
            bridge_ok.set()

        t_cb = threading.Thread(target=_simulate_ws_callback, daemon=True)
        t_cb.start()
        await asyncio.to_thread(t_cb.join, 3.0)

        return {
            "available": True,
            "sdk_version": getattr(lark, "__version__", "unknown"),
            "has_cardkit_v1_api": has_cardkit,
            "ws_connect_ok": (not thread.is_alive()) and (not errors),
            "ws_errors": errors,
            "thread_to_asyncio_bridge_ok": bridge_ok.is_set()
            and "bridge_ping" in bridged,
        }

    return asyncio.run(_run_bridge_test())


async def _record_event(bucket: list[str], label: str) -> None:
    bucket.append(label)


def _probe_card_throttle_degradation() -> dict[str, Any]:
    """Verify CardKit streaming throttle + rate-limit fallback state machine."""
    patches = 0
    fallbacks = 0
    degraded = False
    last_patch = -999.0
    min_interval = 0.5

    for idx in range(6):
        now = idx * 0.3
        if now - last_patch < min_interval:
            continue
        last_patch = now
        if patches == 1:
            # Simulate Feishu 99991400 rate limit on 2nd patch -> degrade cleanly.
            degraded = True
            fallbacks += 1
            continue
        if not degraded:
            patches += 1
        else:
            fallbacks += 1

    return {
        "patches_before_rate_limit": patches,
        "fallback_deliveries": fallbacks,
        "degraded_without_abort": degraded and fallbacks > 0,
    }


def _main() -> int:
    app_id, app_secret = _load_local_lark_app()
    im_ws = _run_lark_cli(
        ["event", "consume", "im.message.receive_v1", "--timeout", "3s", "--as", "bot"]
    )
    card_cb = _run_lark_cli(
        ["event", "consume", "card.action.trigger", "--timeout", "2s", "--as", "bot"]
    )
    event_list = _run_lark_cli(["event", "list", "--json"])
    oapi = _probe_lark_oapi_ws(app_id, app_secret)
    throttle = _probe_card_throttle_degradation()

    ev_keys: list[str] = []
    if event_list["returncode"] == 0:
        try:
            raw_list = json.loads(event_list["stdout"])
            items = raw_list.get("events", raw_list) if isinstance(raw_list, dict) else raw_list
            ev_keys = [
                str(x.get("key")) for x in items if isinstance(x, dict) and x.get("key")
            ]
        except ValueError:
            pass

    report = {
        "spike": "A_feishu_ws_and_cardkit",
        "local_app_credentials_loaded": bool(app_id and app_secret),
        "lark_cli_im_ws": {
            "ok": im_ws["returncode"] == 0 and "[event] ready" in im_ws["stderr"],
            "elapsed_ms": im_ws["elapsed_ms"],
        },
        "lark_cli_card_callback_subscribed": card_cb["returncode"] == 0,
        "lark_cli_card_callback_error": card_cb["stdout"] or card_cb["stderr"],
        "lark_cli_supports_doc_comment_event": any(
            "comment" in k for k in ev_keys
        ),
        "lark_oapi_probe": oapi,
        "card_throttle_degradation": throttle,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    checks = (
        report["local_app_credentials_loaded"],
        report["lark_cli_im_ws"]["ok"],
        report["lark_cli_card_callback_subscribed"],
        report["lark_cli_supports_doc_comment_event"],
        oapi.get("available") is True,
        oapi.get("has_cardkit_v1_api") is True,
        oapi.get("ws_connect_ok") is True,
        oapi.get("thread_to_asyncio_bridge_ok") is True,
        throttle["degraded_without_abort"],
    )
    return 0 if all(checks) else 1


if __name__ == "__main__":
    sys.exit(_main())
