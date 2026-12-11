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

from .contracts import IngressEnvelope, IngressSource, ReplyKind, ReplyTarget
from .db import NikaLedger, ScheduleRecord
from .plan_mode import plan_mode_guard
from .tool_actions import ActionSchema, ActionSpec
from .tools import NikaToolRuntime, read_only_refiner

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
    """Polls due local schedules and dispatches idempotent cron envelopes."""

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

    def _reply_target_for(self, sched: ScheduleRecord) -> ReplyTarget:
        home = self._home_resolver().strip() if self._home_resolver else ""
        dm = home or self._owner_dm
        if sched.target_source.startswith("feishu") and dm:
            return ReplyTarget(
                kind=ReplyKind.FEISHU_CARD,
                channel_id=dm,
                chat_id=dm,
            )
        return ReplyTarget(kind=ReplyKind.CRON_NOTIFY)

    async def poll_due(self, *, now: datetime | None = None) -> list[str]:
        """Fire every due schedule once (sleep Catch-up safe) and advance it."""
        ref = (now or datetime.now(UTC)).astimezone(UTC)
        now_iso = ref.isoformat().replace("+00:00", "Z")
        due = await self._ledger.list_due_schedules(now_iso)
        fired_ids: list[str] = []
        for sched in due:
            try:
                envelope = IngressEnvelope(
                    event_id=f"cron:{sched.schedule_id}:{sched.next_run_at}",
                    source="cron",
                    thread_key=f"cron:{sched.schedule_id}",
                    prompt=sched.prompt,
                    reply_target=self._reply_target_for(sched),
                    actor_id="cron",
                )
                await self._ingest(envelope)
                if sched.kind == "once":
                    await self._ledger.advance_schedule(
                        sched.schedule_id,
                        last_run_at=now_iso,
                        next_run_at=sched.next_run_at,
                        enabled=False,
                    )
                else:
                    nxt = compute_next_cron_run(sched.expr, ref)
                    await self._ledger.advance_schedule(
                        sched.schedule_id,
                        last_run_at=now_iso,
                        next_run_at=nxt.isoformat().replace("+00:00", "Z"),
                        enabled=True,
                    )
                fired_ids.append(sched.schedule_id)
            except Exception:
                logger.warning(
                    "Schedule %s failed during poll",
                    sched.schedule_id,
                    exc_info=True,
                )
        return fired_ids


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
                "enum": ["create", "list", "delete"],
                "description": "创建、列出或删除定时任务",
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
        guard = plan_mode_guard(runtime, _ctx.session_id)
        if guard is not None:
            return guard
        if action == "delete":
            sid = str(args.get("schedule_id", "")).strip()
            ok = await ledger.delete_schedule(sid) if sid else False
            return Completed(
                f"Deleted schedule {sid}" if ok else f"Not found: {sid}",
                is_error=not ok,
            )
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
        SCHEDULE_CTL_SPEC,
        _handle,
        refiner=read_only_refiner({"list"}),
        actions=SCHEDULE_CTL_ACTION_SCHEMA,
    )
