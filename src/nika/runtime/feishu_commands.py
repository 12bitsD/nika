"""Feishu slash-command router aligned with Web slash_commands.js."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from typing import Any, Protocol

from nika.contracts import (
    BTW_USAGE_TEXT,
    RESERVED_SLASH_NAMES,
    ControlAction,
    ControlActionKind,
)
from nika.core.progress import SPECIALIST_LABELS, specialist_label
from nika.core.wish_mode import WISH_SPECIALIST, WISH_USAGE_TEXT
from nika.error_view import queue_error_message
from nika.storage.ledger_records import display_thread_title
from nika.workspace.plan_mode import invalidate_plan_cache

HELP_TEXT = (
    "**Nika 快捷命令**\n"
    "- `/new`：归档当前话题，下一条消息开启全新会话\n"
    "- `/stop`：停止当前任务卡上的所有执行\n"
    "- `/queue`：查看待发队列（`/queue del N` 删除，`/queue steer N` 转插话）\n"
    "- `/wish <愿望>`：启动破界许愿模式（并发多视角深挖 + 独立验真 + ROI 裁剪）\n"
    "- `/btw <问题>`：只读旁路快问，不打断当前主任务\n"
    "- `/agent [角色]`：查看或切换对话分身（如 `/agent coder`）\n"
    "- `/model [别名]`：查看或切换当前分身的模型（如 `/model k28`）\n"
    "- `/model add <别名> <模型ID> [vision]`：新增模型并切换（免重启）\n"
    "- `/model remote`：拉取网关可选模型列表\n"
    "- `/model default <别名>` / `/model del <别名>`：设默认 / 删除模型\n"
    "- `/ws [目录]`：查看或切换当前工作区\n"
    "- `/rename [名称]`：查看或重命名当前会话（20 字以内）\n"
    "- `/set-home [off]`：把当前会话设为定时任务与提醒的默认投递口\n"
    "- `/plan [on|off]`：切换计划模式（只读规划，批准后开始执行）\n"
    "- `/<技能名> [参数]`：调用技能（如 `/wiki 部署手册`、`/feishu_doc 总结这篇`）\n"
    "- `/archive`：归档当前话题\n"
    "- `/compact`：整理当前分身上下文（空闲时生效）\n"
    "- `/clear [角色]`：清空当前或指定分身上下文（空闲时生效，如 `/clear coder`）\n"
    "- `/help`：查看本帮助"
)
_FILE_PATH_RE = re.compile(r"^/[^/\s]+\.[A-Za-z0-9]+$")
_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")


class SlashControlTarget(Protocol):
    async def apply_control(self, action: ControlAction) -> dict[str, Any]: ...


def is_path_like(name: str) -> bool:
    return (
        name == "/"
        or "/" in name[1:]
        or bool(_FILE_PATH_RE.match(name))
    )


def _visible_pack_roles(packs: Mapping[Any, Any] | None) -> list[str]:
    if packs:
        return [
            str(k)
            for k, pack in packs.items()
            if not getattr(pack, "hidden", False)
        ]
    return [r for r in SPECIALIST_LABELS if r != WISH_SPECIALIST]


def _agent_list(focus: str, packs: Mapping[Any, Any] | None) -> str:
    roles = _visible_pack_roles(packs)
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
    event_id: str = "",
) -> str:
    if not arg:
        focus = await ledger.get_focus_specialist(tk) if ledger else "main"
        return _agent_list(focus or "main", packs)
    known = set(_visible_pack_roles(packs))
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
            event_id=event_id,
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
    name: str, tk: str, actor: str, target: SlashControlTarget,
    event_id: str = "",
) -> str:
    res = await target.apply_control(
        ControlAction(
            action=ControlActionKind.ARCHIVE,
            thread_key=tk,
            source="feishu_text",
            actor_id=actor,
            event_id=event_id,
        )
    )
    if name == "/new":
        return "📦 已归档旧话题。下一条消息将开启全新会话（不带上文）。"
    if res.get("ok"):
        return "📦 当前话题已归档。"
    return "当前话题无需归档。"


def _model_router_for(scheduler: Any, ledger: Any) -> Any:
    del ledger
    deps = getattr(scheduler, "_deps", None)
    router = getattr(deps, "provider", None) if deps is not None else None
    if router is not None and hasattr(router, "describe_models"):
        return router
    return None


async def _model_remote(router: Any) -> str:
    try:
        models = await router.fetch_remote_models()
    except ValueError as exc:
        return f"拉取失败：{exc}"
    except Exception:  # noqa: BLE001
        return "拉取失败：网关暂不可达，请稍后重试。"
    if not models:
        return "网关未返回可用模型。"
    listed = " / ".join(f"`{m}`" for m in models[:30])
    return (
        f"🌐 网关可用模型（{len(models)} 个）：\n{listed}\n"
        "添加用法：`/model add <别名> <模型ID> [vision]`"
    )


async def _model_add(
    router: Any, target: Any, rest: list[str], role: str
) -> str:
    if len(rest) < 2:
        return "用法：`/model add <别名> <模型ID> [vision]`"
    alias, model_id = rest[0], rest[1]
    flags = {f.lower() for f in rest[2:]}
    try:
        info = await router.upsert_model(
            alias,
            model_id=model_id,
            vision=bool(flags & {"vision", "vl", "1", "true"}),
            fallback="",
        )
        target.switch_model(alias)
    except ValueError as exc:
        return f"添加模型失败：{exc}"
    return (
        f"✅ 已新增模型 `{info['model']}`（{info['model_id']}）"
        f"{' · 视觉' if info['vision'] else ''}，"
        f"并把 {specialist_label(role)} 切到该模型，下一轮生效。"
    )


async def _model_default(router: Any, rest: list[str]) -> str:
    if not rest:
        return "用法：`/model default <别名>`"
    try:
        info = router.set_default_model(rest[0])
    except ValueError as exc:
        return f"设置默认失败：{exc}"
    return (f"🧠 默认模型已设为 `{info['default']}`（未显式绑定模型的分身跟随；"
                "config.toml 中显式指定模型的角色保持不变，可用 `/model <别名>` 单独切换）。")


async def _model_remove(router: Any, rest: list[str]) -> str:
    if not rest:
        return "用法：`/model del <别名>`"
    try:
        await router.remove_model(rest[0])
    except ValueError as exc:
        return f"删除模型失败：{exc}"
    return f"🗑 已删除模型别名 `{rest[0]}`（相关分身自动回退默认模型）。"


def _model_status(target: Any, role: str) -> str:
    info = target.describe_models()
    options = " / ".join(
        f"`{m['alias']}`（{m['model_id']}）" for m in info["available"]
    )
    cur = f"`{info['model']}`（{info['model_id']}）"
    return (
        f"🧠 当前 {specialist_label(role)} 模型：{cur}\n"
        f"可切换：{options}\n用法：`/model <别名>` 切换 · "
        "`/model remote` 查看网关模型 · `/model add <别名> <模型ID>` 新增"
    )


async def _model_subcommand(
    router: Any, target: Any, sub: str, rest: list[str], role: str
) -> str | None:
    if sub in ("remote", "discover", "ls-remote"):
        return await _model_remote(router)
    if sub == "add":
        return await _model_add(router, target, rest, role)
    if sub == "default":
        return await _model_default(router, rest)
    if sub in ("del", "rm", "remove"):
        return await _model_remove(router, rest)
    return None


async def _cmd_model(arg: str, tk: str, scheduler: Any, ledger: Any) -> str:
    router = _model_router_for(scheduler, ledger)
    if router is None:
        return "当前未启用多模型路由（[models]），暂不支持 `/model` 切换。"
    role = "main"
    if ledger is not None:
        role = (await ledger.get_focus_specialist(tk)) or "main"
    target = router.for_specialist(role)
    parts = arg.split()
    if parts:
        handled = await _model_subcommand(
            router, target, parts[0].lower(), parts[1:], role
        )
        if handled is not None:
            return handled
    if not arg:
        return _model_status(target, role)
    try:
        info = target.switch_model(arg)
    except ValueError as exc:
        return f"切模型失败：{exc}"
    return (
        f"🧠 已把 {specialist_label(role)} 的模型切到 `{info['model']}`"
        f"（{info['model_id']}），下一轮生效。"
    )


def _cmd_set_home(arg: str, tk: str, chat_id: str, store: Any) -> str:
    if store is None:
        return "当前未启用 IM 设置存储，无法绑定默认投递口。"
    if arg.lower() in ("off", "clear", "unset"):
        store.clear_home()
        return "🏠 已解绑默认投递会话。"
    try:
        saved = store.set_home(tk, chat_id)
    except ValueError as exc:
        return f"绑定失败：{exc}"
    return (
        f"🏠 已把当前会话设为默认投递口（`{saved.home_channel_id}`）。\n"
        "定时任务与提醒将发到这里；发 `/set-home off` 可解绑。"
    )


async def _cmd_rename(arg: str, tk: str, ledger: Any) -> str:
    if ledger is None:
        return "当前未连接账本，无法重命名会话。"
    if not arg:
        thread = await ledger.get_thread(tk)
        auto = (await ledger.first_prompts_for_threads([tk])).get(tk, "")
        cur = (
            (display_thread_title(thread, auto) or tk)
            if thread is not None
            else tk
        )
        return f"当前会话名称：`{cur}`（用法：`/rename <20字以内名称>`）"
    await ledger.ensure_thread(tk, "feishu_dm")
    try:
        await ledger.set_thread_title(tk, arg)
    except ValueError as exc:
        return f"重命名失败：{exc}"
    return f"🏷️ 当前会话已命名为「{' '.join(arg.split())}」，之后可以直接叫我找这个会话。"


async def _cmd_local_setting(
    name: str,
    arg: str,
    tk: str,
    chat_id: str,
    ledger: Any,
    store: Any,
) -> str | None:
    if name == "/ws":
        return await _cmd_workspace(arg, tk, ledger)
    if name == "/rename":
        return await _cmd_rename(arg, tk, ledger)
    if name == "/set-home":
        return _cmd_set_home(arg, tk, chat_id, store)
    return None


async def _cmd_stop(
    tk: str, actor: str, scheduler: SlashControlTarget,
    event_id: str = "",
) -> str | None:
    res = await scheduler.apply_control(
        ControlAction(
            action=ControlActionKind.STOP,
            thread_key=tk,
            source="feishu_text",
            actor_id=actor,
            event_id=event_id,
        )
    )
    return None if res.get("ok") else "⏹ 当前没有正在执行的任务"


async def _cmd_plan(
    arg: str, tk: str, actor: str, target: Any, event_id: str = ""
) -> str:
    """Toggle Plan Mode on the current Feishu thread and confirm the mode."""
    arg_l = arg.strip().lower()
    mode = "plan" if arg_l in ("", "on", "plan", "1", "true") else "normal"
    if arg_l in ("off", "normal", "0", "false"):
        mode = "normal"
    elif arg_l in ("toggle", "switch"):
        mode = "plan"
    res = await target.apply_control(
        ControlAction(
            action=ControlActionKind.PLAN,
            thread_key=tk,
            source="feishu_text",
            actor_id=actor,
            target=mode,
            event_id=event_id,
        )
    )
    if not res.get("ok"):
        return f"切换失败：{res.get('error', '未知错误')}"
    invalidate_plan_cache()
    if mode == "plan":
        return "📋 已进入计划模式：只读规划，批准计划后开始执行。"
    return "⚡ 已回到执行模式。"


def _queue_preview(text: str, limit: int = 60) -> str:
    flat = " ".join(text.strip().split())
    return flat[:limit] + ("…" if len(flat) > limit else "")


async def _cmd_queue(
    arg: str,
    tk: str,
    actor: str,
    scheduler: SlashControlTarget,
    ledger: Any,
) -> str:
    if ledger is None:
        return "当前未连接账本，无法查看队列。"
    focus = (await ledger.get_focus_specialist(tk)) or "main"
    rows = await ledger.list_thread_queue(tk, focus)
    parts = arg.split()
    if not parts:
        if not rows:
            return f"📭 本卡 `{focus}` 当前没有排队待发的消息。"
        lines = [f"📬 本卡 `{focus}` 待发队列（共 {len(rows)} 条）："]
        for idx, row in enumerate(rows, start=1):
            lines.append(f"{idx}. {_queue_preview(row.prompt)}")
        lines.append("用法：`/queue del 序号` 删除 · `/queue steer 序号` 立即插话")
        return "\n".join(lines)
    sub = parts[0].lower()
    if sub not in ("del", "delete", "rm", "steer") or len(parts) != 2:
        return "用法：`/queue`、`/queue del <序号>`、`/queue steer <序号>`"
    try:
        pos = int(parts[1])
    except ValueError:
        return "序号必须是数字，例如 `/queue del 1`"
    if pos < 1 or pos > len(rows):
        return f"序号超出范围（当前队列共 {len(rows)} 条）。"
    row = rows[pos - 1]
    kind = (
        ControlActionKind.QUEUE_STEER
        if sub == "steer"
        else ControlActionKind.QUEUE_DELETE
    )
    res = await scheduler.apply_control(
        ControlAction(
            action=kind,
            thread_key=tk,
            source="feishu_text",
            actor_id=actor,
            target=row.task_id,
            specialist=focus,
        )
    )
    if not res.get("ok"):
        return queue_error_message(str(res.get("error", "")))
    if kind == ControlActionKind.QUEUE_DELETE:
        return f"🗑 已删除队列第 {pos} 条：{_queue_preview(row.prompt, 40)}"
    reason = str(res.get("reason", ""))
    if reason in ("session_busy", "queued"):
        qpos = int(res.get("position", pos))
        if reason == "session_busy":
            return (
                f"⏳ `{focus}` 正在本卡忙，原队列第 {pos} 条仍在队列中"
                f"（第 {qpos} 位），空闲后按序执行。"
            )
        return f"⏳ 原队列第 {pos} 条按原顺序等待执行（第 {qpos} 位）。"
    if res.get("promoted"):
        return f"🚀 已立即启动队列第 {pos} 条：{_queue_preview(row.prompt, 40)}"
    return f"↳ 已将队列第 {pos} 条转为插话注入当前任务。"

async def _cmd_compact(tk: str, actor: str, target: SlashControlTarget) -> str:
    res = await target.apply_control(
        ControlAction(
            action=ControlActionKind.COMPACT,
            thread_key=tk,
            source="feishu_text",
            actor_id=actor,
        )
    )
    if not res.get("ok"):
        return str(res.get("error") or "整理上下文失败")
    before = int(res.get("before_tokens") or 0) / 1000
    after = int(res.get("after_tokens") or 0) / 1000
    return f"🗜️ 已整理上下文（{before:.1f}k → {after:.1f}k tokens）"


async def _cmd_clear(
    arg: str,
    tk: str,
    actor: str,
    target: SlashControlTarget,
    packs: Mapping[Any, Any] | None,
) -> str:
    role = arg.strip()
    if role:
        known = set(_visible_pack_roles(packs))
        if role not in known:
            options = " / ".join(f"`{r}`" for r in sorted(known))
            return f"未知分身 `{role}`，可选：{options}"
    res = await target.apply_control(
        ControlAction(
            action=ControlActionKind.CLEAR,
            thread_key=tk,
            source="feishu_text",
            actor_id=actor,
            target=role,
        )
    )
    if not res.get("ok"):
        return str(res.get("error") or "清空上下文失败")
    before = int(res.get("before_tokens") or 0) / 1000
    after = int(res.get("after_tokens") or 0) / 1000
    cleared_role = str(res.get("specialist") or "main")
    return (
        f"🧹 已清空 {specialist_label(cleared_role)} (`{cleared_role}`) 上下文"
        f"（{before:.1f}k → {after:.1f}k tokens）"
    )


def _passthrough_slash(name: str, arg: str) -> bool:
    return is_path_like(name) or (name.lower() == "/wish" and bool(arg))


def _static_slash_reply(name: str) -> str | None:
    if name == "/help":
        return HELP_TEXT
    if name.lower() == "/wish":
        return WISH_USAGE_TEXT
    if name.lower() == "/btw":
        return BTW_USAGE_TEXT
    return None


async def handle_feishu_slash_command(
    cleaned_text: str,
    *,
    thread_key: str,
    actor_id: str,
    scheduler: SlashControlTarget,
    packs: Mapping[Any, Any] | None = None,
    ledger: Any = None,
    im_settings_store: Any = None,
    chat_id: str = "",
    skill_admin: Any = None,
    event_id: str = "",
) -> str | None:
    """Return a user-facing reply for handled slash commands, else None."""
    if not cleaned_text.startswith("/"):
        return None
    parts = cleaned_text.split(None, 1)
    name, arg = parts[0], (parts[1].strip() if len(parts) > 1 else "")
    if _passthrough_slash(name, arg):
        return None
    static = _static_slash_reply(name)
    if static is not None:
        return static
    if name == "/stop":
        return await _cmd_stop(
            thread_key, actor_id, scheduler, event_id=event_id
        )
    if name == "/queue":
        return await _cmd_queue(arg, thread_key, actor_id, scheduler, ledger)
    if name in ("/new", "/archive"):
        return await _cmd_archive(
            name, thread_key, actor_id, scheduler, event_id=event_id
        )
    if name == "/plan":
        return await _cmd_plan(
            arg, thread_key, actor_id, scheduler, event_id=event_id
        )
    if name == "/compact":
        return await _cmd_compact(thread_key, actor_id, scheduler)
    if name == "/clear":
        return await _cmd_clear(arg, thread_key, actor_id, scheduler, packs)
    if name == "/rewind":
        if ledger is None:
            return "当前环境不支持 /rewind。"
        from .rewind_command import handle_rewind_command

        store = getattr(getattr(scheduler, "_deps", None), "store", None)
        return await handle_rewind_command(
            cleaned_text,
            ledger=ledger,
            thread_key=thread_key,
            store=store,
            scheduler=scheduler,
        )
    if name == "/agent":
        return await _cmd_agent(
            arg, thread_key, actor_id, scheduler, packs, ledger,
            event_id=event_id,
        )
    local = await _cmd_local_setting(
        name, arg, thread_key, chat_id, ledger, im_settings_store
    )
    if local is not None:
        return local
    if name == "/model":
        return await _cmd_model(arg, thread_key, scheduler, ledger)
    skill_name = name[1:]
    if (
        skill_admin is not None
        and skill_name not in RESERVED_SLASH_NAMES
        and _SKILL_NAME_RE.fullmatch(skill_name)
    ):
        role = (
            await ledger.get_focus_specialist(thread_key)
            if ledger is not None
            else ""
        ) or "main"
        try:
            avail = await asyncio.to_thread(
                skill_admin.available_for_role, role
            )
        except ValueError:
            avail = {"skills": []}
        if any(s["name"] == skill_name for s in avail.get("skills", [])):
            return None
        try:
            known = await asyncio.to_thread(skill_admin.snapshot, skill_name)
        except KeyError:
            known = None
        if known:
            return (
                f"技能 `/{skill_name}` 未对当前分身 `{role}` 启用"
                "（或缺少所需工具），请在 Studio 设置中开启，"
                "或用 `/agent` 切换分身。"
            )
    return f"未知命令 `{name}`，发 `/help` 查看可用命令。"
