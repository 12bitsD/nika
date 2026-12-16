"""Local schedules table runner (once/cron + sleep Catch-up) and schedule_ctl.

Spec / Ownership:
- Zero-dependency 5-field cron evaluator (min hour dom month dow) computing
  the next UTC trigger strictly after a reference timestamp.
- ScheduleRunner polls due schedules (handling macOS sleep Catch-up cleanly by
  firing missed schedules once and advancing next_run_at past now).
- Registers 'schedule_ctl' (create / list / delete) onto NikaToolRuntime.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
    utc_now,
)

from nika.contracts import (
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
)
from nika.core.tool_actions import ActionSchema, ActionSpec
from nika.core.tools import NikaToolRuntime
from nika.storage.db import NikaLedger, ScheduleRecord, TaskRecord, WatchRecord

logger = logging.getLogger(__name__)


def _parse_cron_field(expr: str, low: int, high: int) -> set[int]:
    out: set[int] = set()
    for part in expr.split(","):
        item = part.strip()
        if not item:
            raise ValueError(f"Empty cron field segment in '{expr}'")
        step = 1
        if "/" in item:
            base, step_s = item.split("/", 1)
            step = int(step_s)
            if step <= 0:
                raise ValueError(f"Invalid cron step: {item}")
        else:
            base = item
        if base == "*":
            lo, hi = low, high
        elif "-" in base:
            lo_s, hi_s = base.split("-", 1)
            lo, hi = int(lo_s), int(hi_s)
        else:
            lo = int(base)
            hi = lo
        if lo < low or hi > high or lo > hi:
            raise ValueError(f"Cron value out of range [{low},{high}]: {item}")
        out.update(range(lo, hi + 1, step))
    return out


def _cron_day_matches(
    *, fields: Sequence[str], doms: set[int], dows: set[int], cursor: datetime
) -> bool:
    cron_dow = (cursor.weekday() + 1) % 7
    if fields[2] != "*" and fields[4] != "*":
        return cursor.day in doms or cron_dow in dows
    return cursor.day in doms and cron_dow in dows


def _next_month_start(cursor: datetime) -> datetime:
    year = cursor.year + (1 if cursor.month == 12 else 0)
    month = 1 if cursor.month == 12 else cursor.month + 1
    return datetime(year, month, 1, 0, 0, tzinfo=UTC)


def _next_day_start(cursor: datetime) -> datetime:
    return (cursor + timedelta(days=1)).replace(hour=0, minute=0)


def _match_time_on_day(
    cursor: datetime, hours: list[int], mins: list[int]
) -> datetime | None:
    next_hour = next((h for h in hours if h >= cursor.hour), None)
    if next_hour is None:
        return None
    if next_hour > cursor.hour:
        return cursor.replace(hour=next_hour, minute=mins[0])
    next_min = next((m for m in mins if m >= cursor.minute), None)
    if next_min is not None:
        return cursor.replace(minute=next_min)
    later_hour = next((h for h in hours if h > cursor.hour), None)
    if later_hour is not None:
        return cursor.replace(hour=later_hour, minute=mins[0])
    return None


def compute_next_cron_run(expr: str, after: datetime) -> datetime:
    """Compute next UTC datetime strictly after `after` matching 5-field cron."""
    fields = expr.strip().split()
    if len(fields) != 5:
        raise ValueError(f"Expected 5-field cron expression, got: {expr!r}")
    mins = sorted(_parse_cron_field(fields[0], 0, 59))
    hours = sorted(_parse_cron_field(fields[1], 0, 23))
    doms = _parse_cron_field(fields[2], 1, 31)
    months = _parse_cron_field(fields[3], 1, 12)
    dows = {
        0 if value == 7 else value
        for value in _parse_cron_field(fields[4], 0, 7)
    }
    utc_after = (
        after.replace(tzinfo=UTC)
        if after.tzinfo is None
        else after.astimezone(UTC)
    )
    cursor = utc_after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit_year = cursor.year + 8
    while cursor.year <= limit_year:
        if cursor.month not in months:
            cursor = _next_month_start(cursor)
            continue
        if not _cron_day_matches(
            fields=fields, doms=doms, dows=dows, cursor=cursor
        ):
            cursor = _next_day_start(cursor)
            continue
        matched = _match_time_on_day(cursor, hours, mins)
        if matched is not None:
            return matched
        cursor = _next_day_start(cursor)
    raise ValueError(f"No matching cron trigger within 8 years for: {expr!r}")


class ScheduleRunner:
    """Compatibility facade delegating schedule polling to the Watch engine."""

    def __init__(
        self,
        ledger: NikaLedger,
        ingest_fn: Callable[[IngressEnvelope], Awaitable[str]],
        *,
        owner_dm_channel: str = "",
        home_channel_resolver: Callable[[], str] | None = None,
    ) -> None:
        self._ledger = ledger
        self._ingest = ingest_fn
        self._owner_dm = owner_dm_channel
        self._home_resolver = home_channel_resolver

    def _target_for_source(self, target_source: str) -> ReplyTarget:
        home = self._home_resolver().strip() if self._home_resolver else ""
        dm = home or self._owner_dm
        if target_source.startswith("feishu") and dm:
            return ReplyTarget(
                kind=ReplyKind.FEISHU_CARD,
                channel_id=dm,
                chat_id=dm,
            )
        return ReplyTarget(kind=ReplyKind.CRON_NOTIFY)

    def _reply_target_for(self, sched: ScheduleRecord) -> ReplyTarget:
        return self._target_for_source(sched.target_source)

    def reply_target_for_watch(self, watch: WatchRecord) -> ReplyTarget:
        """Resolve the reply target for a schedule-backed Watch row."""
        return self._target_for_source(watch.target_source)

    async def _deliver(
        self, task: TaskRecord, watch: WatchRecord, target: ReplyTarget
    ) -> None:
        owner = getattr(self._ingest, "__self__", None)
        launch = getattr(owner, "launch_watch_task", None)
        if callable(launch):
            await launch(task)
            return
        envelope = IngressEnvelope(
            event_id=(
                task.origin_event_id
                or f"cron:{watch.schedule_id}:{watch.next_check_at}"
            ),
            source="cron",
            thread_key=task.thread_key,
            prompt=task.prompt,
            reply_target=target,
            actor_id="cron",
        )
        await self._ingest(envelope)

    async def poll_due(self, *, now: datetime | None = None) -> list[str]:
        """Fire due schedules through the single-flight Watch wake gate."""
        from .watches import poll_due_schedules

        ref = (now or datetime.now(UTC)).astimezone(UTC)
        ref_iso = ref.isoformat().replace("+00:00", "Z")
        due = [
            w
            for w in await self._ledger.list_due_watches(ref_iso)
            if w.schedule_id is not None
        ]
        return await poll_due_schedules(
            self._ledger,
            due,
            deliver=self._deliver,
            reply_target_for=self.reply_target_for_watch,
            now=ref,
            log=logger,
        )


SCHEDULE_CTL_ACTION_SCHEMA = ActionSchema(
    field="action",
    actions={
        "create": ActionSpec(
            required=("expr", "prompt"),
            properties={
                "kind": {
                    "type": "string",
                    "enum": ["once", "cron"],
                    "description": "单次或周期，默认 once",
                },
                "expr": {
                    "type": "string",
                    "description": "ISO 时间或 cron 表达式",
                },
                "prompt": {
                    "type": "string",
                    "description": "触发时执行的任务内容",
                },
                "target_source": {
                    "type": "string",
                    "description": "结果投递渠道，默认 feishu_dm",
                },
            },
        ),
        "list": ActionSpec(),
        "delete": ActionSpec(
            required=("schedule_id",),
            properties={
                "schedule_id": {"type": "string", "description": "定时任务 ID"}
            },
        ),
        "pause": ActionSpec(
            required=("schedule_id",),
            properties={
                "schedule_id": {"type": "string", "description": "定时任务 ID"}
            },
        ),
        "resume": ActionSpec(
            required=("schedule_id",),
            properties={
                "schedule_id": {"type": "string", "description": "定时任务 ID"}
            },
        ),
        "run_now": ActionSpec(
            required=("schedule_id",),
            properties={
                "schedule_id": {"type": "string", "description": "定时任务 ID"}
            },
        ),
    },
)

SCHEDULE_CTL_SPEC = ToolSpec(
    name="schedule_ctl",
    description="创建、列出或删除本地定时提醒与巡检任务",
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "create",
                    "list",
                    "delete",
                    "pause",
                    "resume",
                    "run_now",
                ],
                "description": "创建、列出、删除或暂停/恢复/立即触发定时任务",
            },
            "kind": {
                "type": "string",
                "enum": ["once", "cron"],
                "description": "单次或周期，默认 once",
            },
            "expr": {"type": "string", "description": "ISO 时间或 cron 表达式"},
            "prompt": {"type": "string"},
            "target_source": {"type": "string"},
            "schedule_id": {
                "type": "string",
                "description": "delete 时的任务 ID",
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)


def _normalize_next_run(*, kind: str, expr: str) -> str:
    if kind == "once":
        parsed = datetime.fromisoformat(expr.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        else:
            parsed = parsed.astimezone(UTC)
        return parsed.isoformat().replace("+00:00", "Z")
    nxt = compute_next_cron_run(
        expr, datetime.fromisoformat(utc_now().replace("Z", "+00:00"))
    )
    return nxt.isoformat().replace("+00:00", "Z")


async def _control_schedule(
    runtime: NikaToolRuntime, ledger: NikaLedger, sid: str, action: str
) -> Completed:
    from .watches import next_watch_check

    if not sid:
        return Completed("schedule_id is required", is_error=True)
    watch = await ledger.get_watch_by_schedule(sid)
    if watch is None:
        return Completed(f"Not found: {sid}", is_error=True)
    runner = runtime.watch_runner
    if action == "pause":
        await ledger.update_watch_state(
            watch.watch_id, "paused", release_lease=True
        )
        return Completed(f"Paused schedule {sid}")
    ref = datetime.now(UTC)
    if action == "run_now":
        if runner is not None:
            updated = await runner.control_watch(watch.watch_id, "run_now")
            state_txt = updated.state if updated else "unknown"
            return Completed(f"Triggered schedule {sid} ({state_txt})")
        await ledger.update_watch_state(
            watch.watch_id, "sleeping", next_check_at=ref.isoformat()
        )
        return Completed(f"Scheduled {sid} for immediate run")
    nxt = next_watch_check(watch.wake_spec, ref) or ref.isoformat()
    await ledger.update_watch_state(
        watch.watch_id, "sleeping", next_check_at=nxt, consecutive_failures=0
    )
    return Completed(f"Resumed schedule {sid}")


def register_schedule_tools(
    runtime: NikaToolRuntime, ledger: NikaLedger
) -> None:
    """Register local 'schedule_ctl' onto runtime."""

    async def _handle(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        action = str(args["action"])
        if action == "list":
            rows = await ledger.list_schedules()
            if not rows:
                return Completed("No active local schedules.")
            lines = [
                f"- {r.schedule_id} [{r.kind} {r.expr}] next={r.next_run_at} "
                f"prompt={r.prompt[:80]}"
                for r in rows
            ]
            return Completed("\n".join(lines))
        if action == "delete":
            sid = str(args.get("schedule_id", "")).strip()
            ok = await ledger.delete_schedule(sid) if sid else False
            return Completed(
                f"Deleted schedule {sid}" if ok else f"Not found: {sid}",
                is_error=not ok,
            )
        if action in ("pause", "resume", "run_now"):
            sid = str(args.get("schedule_id") or "").strip()
            return await _control_schedule(runtime, ledger, sid, action)
        kind = str(args.get("kind", "once"))
        expr = str(args.get("expr", "")).strip()
        prompt = str(args.get("prompt", "")).strip()
        if not expr or not prompt:
            return Completed("expr and prompt are required", is_error=True)
        try:
            next_run = _normalize_next_run(kind=kind, expr=expr)
        except ValueError as exc:
            return Completed(
                f"Invalid schedule expression: {exc}", is_error=True
            )
        created = await ledger.create_schedule(
            kind=kind,
            expr=expr,
            prompt=prompt,
            next_run_at=next_run,
            target_source=str(
                args.get("target_source", IngressSource.FEISHU_DM)
            ),
        )
        return Completed(
            f"Created schedule {created.schedule_id} "
            f"({created.kind} {created.expr}, next={created.next_run_at})"
        )

    runtime.register(
        SCHEDULE_CTL_SPEC, _handle, actions=SCHEDULE_CTL_ACTION_SCHEMA
    )
