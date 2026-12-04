"""Actionable Feishu IM onboarding & connection diagnostics."""

from __future__ import annotations

from typing import Any


def mask_app_id(app_id: str) -> str:
    cleaned = app_id.strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 8:
        return cleaned[:4] + "…"
    return f"{cleaned[:6]}…{cleaned[-4:]}"


def _passed(check_id: str, label: str, detail: str) -> dict[str, Any]:
    return {
        "id": check_id,
        "label": label,
        "ok": True,
        "detail": detail,
        "hint": "",
    }


def _failed(
    check_id: str, label: str, detail: str, hint: str
) -> dict[str, Any]:
    return {
        "id": check_id,
        "label": label,
        "ok": False,
        "detail": detail,
        "hint": hint,
    }


def _cli_check(*, installed: bool, mode: str) -> dict[str, Any]:
    label = "lark-cli 运行环境"
    if installed:
        return _passed("cli_runtime", label, "lark-cli 已安装")
    if mode == "lark_oapi":
        return _passed(
            "cli_runtime", label, "未检测到 lark-cli（lark_oapi 模式不受影响）"
        )
    return _failed(
        "cli_runtime",
        label,
        "未检测到 lark-cli",
        "安装并登录 `lark-cli`，或把连接模式切换为 `lark_oapi`。",
    )


def _owner_check(owner_open_id: str) -> dict[str, Any]:
    label = "主人白名单"
    if owner_open_id:
        return _passed("allowlist", label, f"已绑定主人 `{owner_open_id}`")
    return _failed(
        "allowlist",
        label,
        "未配置 owner_open_id，消息将被白名单拦截",
        "在上方填写你的飞书 Open ID（ou_ 开头），或先执行 "
        "`lark-cli auth login` 自动获取。",
    )


def _event_checks(
    *, connected: bool, cards_ready: bool
) -> list[dict[str, Any]]:
    msg_hint = (
        "飞书开放平台 → 开发配置 → 事件与回调 → 事件配置："
        "订阅 `im.message.receive_v1`，连接方式选「长连接」，"
        "并到「版本管理」创建并发布新版本。"
    )
    card_hint = (
        "飞书开放平台 → 开发配置 → 事件与回调 → **回调配置**"
        "（注意不是事件配置）：添加 `card.action.trigger`，"
        "连接方式选「长连接」，确认「应用功能 → 机器人 → 交互卡片」已开启，"
        "最后到「版本管理」发布新版本（否则点按钮报 200340）。"
    )
    msg = (
        _passed("message_event", "消息接收 (im.message.receive_v1)", "长连接已就绪")
        if connected
        else _failed(
            "message_event",
            "消息接收 (im.message.receive_v1)",
            "消息桥未连接",
            msg_hint,
        )
    )
    cards = (
        _passed("card_callback", "卡片按钮回调 (card.action.trigger)", "按钮点击可直达")
        if cards_ready
        else _failed(
            "card_callback",
            "卡片按钮回调 (card.action.trigger)",
            "未订阅或发布，卡片按钮点击不会生效",
            card_hint,
        )
    )
    return [msg, cards]


def build_im_diagnostics(
    *,
    enabled: bool,
    ws_transport: str,
    owner_open_id: str,
    app_id: str,
    has_app_secret: bool,
    lark_cli_installed: bool,
    bridge_connected: bool,
    card_actions_ready: bool,
) -> dict[str, Any]:
    """Return ordered setup/health checks with exact Feishu console paths."""
    if not enabled:
        check = _failed(
            "enabled",
            "飞书通道已停用",
            "当前为纯 Web 模式",
            "打开「启用飞书 IM」并保存即可重连。",
        )
        return {"ready": False, "checks": [check]}
    mode = ws_transport or "lark_cli_event"
    cli_hint = (
        "先在终端执行 `lark-cli auth login` 完成应用与用户授权，"
        "再点保存重连。"
    )
    has_creds = bool(app_id and has_app_secret)
    creds = (
        _passed(
            "credentials", "应用凭证", f"App ID `{mask_app_id(app_id)}` 已就绪"
        )
        if has_creds
        else _failed(
            "credentials", "应用凭证", "缺少 App ID / App Secret", cli_hint
        )
    )
    checks = [
        creds,
        _cli_check(installed=lark_cli_installed, mode=mode),
        _owner_check(owner_open_id),
        *_event_checks(
            connected=bridge_connected, cards_ready=card_actions_ready
        ),
    ]
    return {
        "ready": all(c["ok"] for c in checks),
        "app_id_masked": mask_app_id(app_id),
        "checks": checks,
    }
