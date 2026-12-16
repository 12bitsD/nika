"""Owner-authenticated Watch list and control endpoints."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from nika.im.webhook_ingress import _parse_json_object, _read_bounded_body
from nika.watch.watches import WatchRunner, watch_wire_dict

from .http_auth import _require_web_auth
from .http_errors import CACHE_NO_CACHE, ERR_INVALID_JSON

if TYPE_CHECKING:
    from .http_app import HttpDaemonDeps

_CONTROL_ACTIONS = frozenset(
    {"pause", "resume", "cancel", "run_now", "add_budget", "reset_usage"}
)
_MAX_CONTROL_BYTES = 4096
_WATCH_AUTONOMY_VALUES = frozenset({"read_only", "pr_only", "full"})


def _nonneg_int_field(
    payload: dict[str, Any], key: str, default: int = 0
) -> int:
    raw = payload.get(key, default)
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        raise ValueError(f"invalid {key}")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid {key}") from exc
    if val < 0:
        raise ValueError(f"invalid {key}")
    return val


class WatchApi:
    """HTTP handlers for /api/watches behind single-user cookie auth."""

    def __init__(self, deps: HttpDaemonDeps) -> None:
        self._deps = deps

    async def list_watches(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        if self._deps.ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        from nika.watch.schedules import compute_next_cron_run

        enriched = await self._deps.ledger.list_watches_enriched()
        now = datetime.now(UTC)
        items: list[dict[str, object]] = []
        for entry in enriched:
            w = entry["watch"]
            live = entry["lease_status"] or w.state
            schedule_kind = ""
            cron_expr = ""
            display_next_at = w.next_check_at
            if w.schedule_id and isinstance(w.wake_spec, dict):
                schedule_kind = str(w.wake_spec.get("kind") or "")
                cron_expr = str(w.wake_spec.get("expr") or "")
                if (
                    not display_next_at
                    and w.state != "done"
                    and schedule_kind == "cron"
                    and cron_expr
                ):
                    try:
                        nxt = compute_next_cron_run(cron_expr, now)
                    except ValueError:
                        nxt = None
                    if nxt is not None:
                        display_next_at = nxt.isoformat()
            items.append(
                {
                    **watch_wire_dict(w),
                    "live_status": live,
                    "active_task_id": entry["active_task_id"],
                    "owner_thread_key": w.owner_thread_key,
                    "schedule_kind": schedule_kind,
                    "cron_expr": cron_expr,
                    "display_next_at": display_next_at,
                    "group_id": entry["group_id"],
                    "group_name": entry["group_name"],
                    "recent_runs": entry["recent_runs"],
                    "budget_exhausted": entry.get(
                        "budget_exhausted", False
                    ),
                    "failure_summary": entry.get("failure_summary", ""),
                }
            )
        return JSONResponse(
            {"watches": items}, headers={"Cache-Control": CACHE_NO_CACHE}
        )

    async def create_watch(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        if self._deps.ledger is None or self._deps.scheduler is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        body, within = await _read_bounded_body(request, 16 * 1024)
        payload, ok = _parse_json_object(body) if within else ({}, False)
        if not ok:
            return JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
        name = str(payload.get("name") or "").strip()
        goal = str(payload.get("goal") or "").strip()
        if not name or not goal:
            return JSONResponse(
                {"error": "name_and_goal_required"}, status_code=400
            )
        wake_spec: dict[str, object] = {}
        try:
            if payload.get("interval_sec") not in (None, ""):
                raw_interval = _nonneg_int_field(payload, "interval_sec")
                if raw_interval < 1:
                    raise ValueError("invalid interval_sec")
                wake_spec["interval_sec"] = max(5, raw_interval)
            max_wakes = _nonneg_int_field(payload, "max_wakes")
            token_budget = _nonneg_int_field(payload, "token_budget")
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if payload.get("cron"):
            wake_spec["cron"] = str(payload["cron"]).strip()
        raw_argv = payload.get("check_argv") or []
        if not isinstance(raw_argv, list):
            return JSONResponse(
                {"error": "invalid check_argv"}, status_code=400
            )
        argv = [str(a) for a in raw_argv]
        if any("\x00" in a for a in argv):
            return JSONResponse(
                {"error": "check_argv contains NUL byte"}, status_code=400
            )
        autonomy = str(payload.get("autonomy") or "read_only").strip()
        if autonomy not in _WATCH_AUTONOMY_VALUES:
            return JSONResponse(
                {"error": "invalid autonomy"}, status_code=400
            )
        needs_approval = autonomy != "read_only" or bool(argv)
        check_spec = (
            {"argv": argv[:64], "approved": False} if argv else {}
        )
        plan_first = bool(payload.get("plan_first")) or needs_approval
        next_at = None if plan_first else datetime.now(UTC).isoformat()
        try:
            watch = await self._deps.ledger.create_watch(
                owner_thread_key="web:owner",
                name=name,
                goal=goal,
                step_prompt=str(payload.get("step_prompt") or ""),
                wake_spec=wake_spec,
                match_expr=str(payload.get("match") or "true"),
                until_expr=str(payload.get("until") or "false"),
                check_spec=check_spec,
                autonomy=autonomy,
                state="planning" if plan_first else "sleeping",
                next_check_at=next_at,
                max_wakes=max_wakes,
                token_budget=token_budget,
                target_source=str(payload.get("target_source") or "web"),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if plan_first:
            await self._deps.ledger.set_thread_execution_mode(
                f"watch:{watch.watch_id}", "plan"
            )
        runner = self._deps.scheduler.watch_runner or WatchRunner(
            self._deps.ledger, self._deps.scheduler
        )
        await runner.wake_now(
            watch.watch_id, "kickoff:plan" if plan_first else "owner:create"
        )
        return JSONResponse(
            {
                "watch": watch_wire_dict(watch),
                "requires_approval": needs_approval,
            },
            status_code=201,
        )

    async def control_watch(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        if self._deps.ledger is None or self._deps.scheduler is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        body, within = await _read_bounded_body(request, _MAX_CONTROL_BYTES)
        payload, ok = _parse_json_object(body) if within else ({}, False)
        if not ok:
            return JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
        action = str(payload.get("action") or "").strip()
        if action not in _CONTROL_ACTIONS:
            return JSONResponse({"error": "invalid_action"}, status_code=400)
        wid = request.path_params["watch_id"]
        runner = self._deps.scheduler.watch_runner or WatchRunner(
            self._deps.ledger, self._deps.scheduler
        )
        try:
            add_wakes = _nonneg_int_field(payload, "add_wakes")
            add_tokens = _nonneg_int_field(payload, "add_token_budget")
            reset_tokens = bool(payload.get("reset_tokens", False))
            updated = await runner.control_watch(
                wid,
                action,
                add_wakes=add_wakes,
                add_token_budget=add_tokens,
                reset_tokens=reset_tokens,
            )
            if updated is None:
                by_sched = await self._deps.ledger.get_watch_by_schedule(wid)
                if by_sched is not None:
                    updated = await runner.control_watch(
                        by_sched.watch_id,
                        action,
                        add_wakes=add_wakes,
                        add_token_budget=add_tokens,
                        reset_tokens=reset_tokens,
                    )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if updated is None:
            return JSONResponse({"error": "watch_not_found"}, status_code=404)
        return JSONResponse({"watch": watch_wire_dict(updated)})

    async def update_watch(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        if self._deps.ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        body, within = await _read_bounded_body(request, _MAX_CONTROL_BYTES)
        payload, ok = _parse_json_object(body) if within else ({}, False)
        if not ok:
            return JSONResponse({"error": ERR_INVALID_JSON}, status_code=400)
        target = payload.get("target_source")
        if not isinstance(target, str) or target not in ("web", "feishu_dm"):
            return JSONResponse(
                {"error": "invalid_target_source"}, status_code=400
            )
        try:
            updated = await self._deps.ledger.update_watch_spec(
                request.path_params["watch_id"],
                target_source=target,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if updated is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse({"ok": True, "watch": watch_wire_dict(updated)})

    async def delete_watch(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        if self._deps.ledger is None:
            return JSONResponse(
                {"error": "ledger_unavailable"}, status_code=503
            )
        key = str(request.path_params["watch_id"])
        outcome = await self._deps.ledger.delete_watch_safe(key)
        if outcome == "not_found":
            return JSONResponse({"error": "watch_not_found"}, status_code=404)
        if outcome == "active":
            return JSONResponse(
                {"error": "watch_active_end_first"}, status_code=409
            )
        if outcome == "lease_active":
            return JSONResponse(
                {"error": "watch_lease_active"}, status_code=409
            )
        if outcome == "busy":
            return JSONResponse({"error": "watch_busy"}, status_code=409)
        return JSONResponse({"ok": True, "watch_id": key})

    def routes(self) -> list[Route]:
        return [
            Route(
                "/api/watches",
                self.list_watches,
                methods=["GET"],
            ),
            Route(
                "/api/watches/{watch_id}",
                self.delete_watch,
                methods=["DELETE"],
            ),
            Route(
                "/api/watches",
                self.create_watch,
                methods=["POST"],
            ),
            Route(
                "/api/watches/{watch_id}",
                self.update_watch,
                methods=["PATCH"],
            ),
            Route(
                "/api/watches/{watch_id}/control",
                self.control_watch,
                methods=["POST"],
            ),
        ]
