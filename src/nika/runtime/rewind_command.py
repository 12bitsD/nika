"""`/rewind` slash command parsing, anchor listing, and reply formatting."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from nika.storage.db import NikaLedger

from .rewind_ops import (
    _BUSY_MESSAGE,
    _REWIND_MODES,
    RewindBusyError,
    RewindError,
    RewindNotFoundError,
    RewindResult,
    RewindValidationError,
    restore_backup,
    rewind,
)
from .rewind_restore import (
    RewindBackup,
    RewindBackupError,
    list_rewind_backups,
)

_USAGE = (
    "用法：/rewind <序号|task_id> [code|chat|both]"
    "；反悔：/rewind undo 或 /rewind restore <backup_id>"
)


@dataclass(frozen=True)
class CheckpointAnchor:
    """One rewindable turn anchor shown in `/rewind` or the HTTP API."""

    task_id: str
    created_at: str
    prompt: str
    file_count: int
    kind: str = "turn"


async def list_checkpoints(
    ledger: NikaLedger, thread_key: str, *, limit: int = 20
) -> list[CheckpointAnchor]:
    """Return recent turn anchors for a thread, newest first."""
    rows = await ledger.list_thread_checkpoints(thread_key, limit=limit)
    return [
        CheckpointAnchor(
            task_id=str(r["task_id"]),
            created_at=str(r["created_at"]),
            prompt=str(r["prompt"]),
            file_count=int(r["file_count"]),
            kind=str(r["kind"]),
        )
        for r in rows
        if str(r["kind"]) == "turn"
    ]


def format_checkpoint_list(
    anchors: Sequence[CheckpointAnchor],
    backups: Sequence[RewindBackup] = (),
) -> str:
    """Render `/rewind` turn anchors and undoable backups separately."""
    if not anchors and not backups:
        return "当前话题暂无可回退锚点。"
    lines = ["可回退任务锚点（该轮结束状态，新→旧）："]
    if not anchors:
        lines.append("（暂无任务锚点）")
    for idx, a in enumerate(anchors, start=1):
        lines.append(
            f"{idx}. {a.created_at[:19]} {a.prompt or '(无摘要)'}"
            f" · 改动 {a.file_count} 文件"
        )
    lines.append("备份锚点（可 undo 反悔，新→旧）：")
    if not backups:
        lines.append("（暂无备份）")
    for b in backups:
        lines.append(
            f"- {b.backup_id} · {b.created_at[:19]} (mode={b.mode})"
            f" · /rewind restore {b.backup_id}"
        )
    lines.append(_USAGE)
    return "\n".join(lines)


def format_rewind_result(result: RewindResult) -> str:
    """Render `/rewind` or `/rewind undo` execution summary."""
    if result.mode.startswith("restore:"):
        parts = [
            f"已恢复备份 {result.backup_id}（还原文件 "
            f"{len(result.restored)} 个，恢复对话任务 {result.removed_tasks} 个）"
        ]
        if result.conflicts:
            names = ", ".join(result.conflicts[:5])
            parts.append(f"⚠️ 冲突已跳过（外部已修改）：{names}")
        return "；".join(parts)
    parts = [f"已回退到锚点 {result.anchor_task_id}（mode={result.mode}）"]
    if result.mode in ("code", "both"):
        parts.append(f"还原文件 {len(result.restored)} 个")
        if result.conflicts:
            names = ", ".join(result.conflicts[:5])
            parts.append(f"⚠️ 冲突已跳过（外部已修改，未覆盖）：{names}")
    if result.mode in ("chat", "both"):
        parts.append(f"移除后续对话任务 {result.removed_tasks} 个")
    parts.append(f"备份锚点：{result.backup_id}（反悔：/rewind undo）")
    return "；".join(parts)


def _resolve_anchor_ref(anchors: Sequence[CheckpointAnchor], ref: str) -> str:
    if not ref.isdigit():
        return ref
    idx = int(ref)
    if idx < 1 or idx > len(anchors):
        raise RewindValidationError(
            f"序号超出范围（当前共 {len(anchors)} 个锚点）"
        )
    return anchors[idx - 1].task_id


def _undo_backup_id(tokens: Sequence[str]) -> str | None:
    if len(tokens) == 2 and tokens[1].lower() == "undo":
        return ""
    if len(tokens) == 3 and tokens[1].lower() == "restore":
        return tokens[2]
    return None


async def handle_rewind_command(
    text: str,
    *,
    ledger: NikaLedger,
    thread_key: str,
    store: Any | None = None,
    scheduler: Any | None = None,
) -> str:
    """Parse `/rewind`, `/rewind undo`, `/rewind restore <id>`, or rewind."""
    tokens = text.strip().split()
    if len(tokens) == 1:
        anchors, backups = await asyncio.gather(
            list_checkpoints(ledger, thread_key),
            list_rewind_backups(ledger, thread_key),
        )
        return format_checkpoint_list(anchors, backups)
    undo_id = _undo_backup_id(tokens)
    mode = tokens[2] if len(tokens) == 3 else "both"
    try:
        if undo_id is not None:
            result = await restore_backup(
                ledger,
                store,
                thread_key=thread_key,
                backup_id=undo_id,
                scheduler=scheduler,
            )
        else:
            if len(tokens) > 3 or mode not in _REWIND_MODES:
                return _USAGE
            anchors = await list_checkpoints(ledger, thread_key)
            anchor = _resolve_anchor_ref(anchors, tokens[1])
            result = await rewind(
                ledger,
                store,
                thread_key=thread_key,
                anchor_task_id=anchor,
                mode=mode,
                scheduler=scheduler,
            )
    except RewindBusyError:
        return _BUSY_MESSAGE
    except RewindBackupError:
        return "未找到可恢复的备份锚点。"
    except RewindNotFoundError:
        return f"未找到锚点：{tokens[1]}"
    except RewindError as exc:
        return f"回退失败：{exc}"
    return format_rewind_result(result)
