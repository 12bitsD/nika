"""Feishu slash-command router aligned with Web slash_commands.js."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Protocol

from .contracts import ControlAction, ControlActionKind
from .progress import SPECIALIST_LABELS, specialist_label

HELP_TEXT = (
    "**Nika 快捷命令**\n"
    "- `/new`：归档当前话题，下一条消息开启全新会话\n"
    "- `/stop`：停止当前任务卡上的所有执行\n"
    "- `/agent [角色]`：查看或切换对话分身（如 `/agent coder`）\n"
    "- `/ws [目录]`：查看或切换当前工作区\n"
    "- `/archive`：归档当前话题\n"
    "- `/help`：查看本帮助"
)
_FILE_PATH_RE = re.compile(r"^/[^/\s]+\.[A-Za-z0-9]+$")


class SlashControlTarget(Protocol):
    async def apply_control(self, action: ControlAction) -> dict[str, Any]: ...


def is_path_like(name: str) -> bool:
    return (
        name == "/"
        or "/" in name[1:]
        or bool(_FILE_PATH_RE.match(name))
    )


def _agent_list(focus: str, packs: Mapping[Any, Any] | None) -> str:
    roles = [str(k) for k in packs] if packs else list(SPECIALIST_LABELS)
    options = " / ".join(f"`{r}`" for r in roles)
    return (
        f"当前对话分身：{specialist_label(focus)} (`{focus}`)\n"
        f"可切换：{options}（例：`/agent coder`）"
    )


async def _cmd_agent(
    arg: str,
    tk: str,
    actor: str,
    target: SlashControlTarget,
    packs: Mapping[Any, Any] | None,
    ledger: Any,
) -> str:
    if not arg:
        focus = await ledger.get_focus_specialist(tk) if ledger else "main"
        return _agent_list(focus or "main", packs)
    known = {str(k) for k in packs} if packs else set(SPECIALIST_LABELS)
    if arg not in known:
        options = " / ".join(f"`{r}`" for r in sorted(known))
        return f"未知分身 `{arg}`，可选：{options}"
    if ledger is not None:
        await ledger.ensure_thread(tk, "feishu_dm")
    res = await target.apply_control(
        ControlAction(
            action=ControlActionKind.SWITCH,
            thread_key=tk,
            source="feishu_text",
            actor_id=actor,
            target=arg,
        )
    )
    if not res.get("ok"):
        return f"切换失败：{res.get('error', '当前话题尚未建立')}"
    return f"🔀 已切换到 {specialist_label(arg)} (`{arg}`)，后续消息直接和它聊。"


async def _cmd_workspace(arg: str, tk: str, ledger: Any) -> str:
    if ledger is None:
        return "当前未连接账本，无法切换工作区。"
    if not arg:
        thread = await ledger.get_thread(tk)
        cur = thread.workspace if thread is not None else None
        if cur:
            return f"当前工作区：`{cur}`（用法：`/ws <目录>`）"
        return "当前未指定工作区（默认）。用法：`/ws nika-bot`"
    await ledger.set_thread_workspace(tk, arg)
    return f"📁 工作区已切换为 `{arg}`"


async def _cmd_archive(
    name: str, tk: str, actor: str, target: SlashControlTarget
) -> str:
    res = await target.apply_control(
        ControlAction(
            action=ControlActionKind.ARCHIVE,
            thread_key=tk,
            source="feishu_text",
            actor_id=actor,
        )
    )
    if name == "/new":
        return "📦 已归档旧话题。下一条消息将开启全新会话（不带上文）。"
    if res.get("ok"):
        return "📦 当前话题已归档。"
    return "当前话题无需归档。"


async def handle_feishu_slash_command(
    cleaned_text: str,
    *,
    thread_key: str,
    actor_id: str,
    scheduler: SlashControlTarget,
    packs: Mapping[Any, Any] | None = None,
    ledger: Any = None,
) -> str | None:
    """Return a user-facing reply for handled slash commands, else None."""
    if not cleaned_text.startswith("/"):
        return None
    name, _, raw_arg = cleaned_text.partition(" ")
    arg = raw_arg.strip()
    if is_path_like(name):
        return None
    if name == "/help":
        return HELP_TEXT
    if name == "/stop":
        res = await scheduler.apply_control(
            ControlAction(
                action=ControlActionKind.STOP,
                thread_key=thread_key,
                source="feishu_text",
                actor_id=actor_id,
            )
        )
        return None if res.get("ok") else "⏹ 当前没有正在执行的任务"
    if name in ("/new", "/archive"):
        return await _cmd_archive(name, thread_key, actor_id, scheduler)
    if name == "/agent":
        return await _cmd_agent(
            arg, thread_key, actor_id, scheduler, packs, ledger
        )
    if name == "/ws":
        return await _cmd_workspace(arg, thread_key, ledger)
    return f"未知命令 `{name}`，发 `/help` 查看可用命令。"
