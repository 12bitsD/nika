"""Authenticated Web API for the Memory Skill Proposal board and RSI loop."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from nika.im.webhook_ingress import _parse_json_object, _read_bounded_body
from nika.skills.skill_proposals import (
    _mutate_raw,
    _write_raw_items,
    enable_proposal,
    get_proposal,
    list_proposals,
    reject_proposal,
    revoke_proposal,
    update_proposal_draft,
    utc_now_iso,
)

from .http_auth import _require_web_auth
from .http_errors import ERR_INVALID_JSON, ERR_PAYLOAD_TOO_LARGE

if TYPE_CHECKING:
    from .http_app import HttpDaemonDeps

logger = logging.getLogger(__name__)
_MAX_BODY_BYTES = 512 * 1024
_MAX_DRAFT_BYTES = 256 * 1024


def _cli_command(memory_dir: Path, proposal_id: str, role: str) -> str:
    return (
        "PYTHONPATH=src python scripts/eval_skill_proposal.py "
        f"--memory-dir {memory_dir} --proposal-id {proposal_id} "
        f"--specialist {role} --tier canary --max-cases 2"
    )


class SkillProposalApi:
    """Board CRUD, RSI A/B kickoff, and confirm-gated enable/revoke endpoints."""

    def __init__(self, deps: HttpDaemonDeps) -> None:
        self._deps = deps
        self._tasks: set[asyncio.Task[Any]] = set()

    def _roots(self) -> tuple[Path | None, Path | None, Path | None]:
        admin = self._deps.skill_admin
        repo_root = getattr(admin, "_repo_root", None)
        home_dir = getattr(admin, "home_dir", None)
        mem = self._deps.memory_dir
        if mem is None:
            mem = getattr(
                getattr(self._deps.scheduler, "_deps", None), "memory_dir", None
            )
        return (
            Path(mem).expanduser() if mem is not None else None,
            Path(repo_root) if repo_root is not None else None,
            Path(home_dir) if home_dir is not None else None,
        )

    def _memory_or_error(
        self, request: Request
    ) -> tuple[Path | None, Response | None]:
        deny = _require_web_auth(self._deps, request)
        if deny is not None:
            return None, deny
        mem, _, _ = self._roots()
        if mem is None:
            return None, JSONResponse(
                {"ok": False, "error": "memory_unavailable"}, status_code=503
            )
        return mem, None

    async def _json_body(
        self, request: Request
    ) -> tuple[dict[str, Any] | None, Response | None]:
        raw, within = await _read_bounded_body(request, _MAX_BODY_BYTES)
        if not within:
            return None, JSONResponse(
                {"error": ERR_PAYLOAD_TOO_LARGE}, status_code=413
            )
        payload, ok = _parse_json_object(raw)
        if not ok or payload is None:
            return None, JSONResponse(
                {"error": ERR_INVALID_JSON}, status_code=400
            )
        return payload, None

    def _detail(self, mem: Path, proposal_id: str) -> dict[str, Any]:
        _, repo_root, home_dir = self._roots()
        item = get_proposal(
            mem, proposal_id, repo_root=repo_root, home_dir=home_dir
        )
        item["cli_command"] = _cli_command(
            mem, proposal_id, str(item.get("role") or "main")
        )
        return item

    async def list_items(self, request: Request) -> Response:
        mem, err = self._memory_or_error(request)
        if err is not None or mem is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        _, repo_root, home_dir = self._roots()
        items = await asyncio.to_thread(
            list_proposals, mem, repo_root=repo_root, home_dir=home_dir
        )
        for item in items:
            item["cli_command"] = _cli_command(
                mem, item["id"], str(item.get("role") or "main")
            )
        return JSONResponse({"ok": True, "proposals": items})

    async def get_item(self, request: Request) -> Response:
        mem, err = self._memory_or_error(request)
        if err is not None or mem is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        try:
            item = await asyncio.to_thread(
                self._detail, mem, request.path_params["proposal_id"]
            )
        except KeyError:
            return JSONResponse(
                {"ok": False, "error": "not_found"}, status_code=404
            )
        return JSONResponse({"ok": True, "proposal": item})

    async def post_draft(self, request: Request) -> Response:
        mem, err = self._memory_or_error(request)
        if err is not None or mem is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        body, bad = await self._json_body(request)
        if bad is not None or body is None:
            return bad or JSONResponse(
                {"error": ERR_INVALID_JSON}, status_code=400
            )
        draft = body.get("draft_skill_md")
        if (
            not isinstance(draft, str)
            or len(draft.encode("utf-8")) > _MAX_DRAFT_BYTES
        ):
            return JSONResponse(
                {"ok": False, "error": "invalid_draft"}, status_code=400
            )
        try:
            await asyncio.to_thread(
                update_proposal_draft,
                mem,
                request.path_params["proposal_id"],
                draft,
            )
            item = self._detail(mem, request.path_params["proposal_id"])
        except KeyError:
            return JSONResponse(
                {"ok": False, "error": "not_found"}, status_code=404
            )
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        return JSONResponse({"ok": True, "proposal": item})

    async def post_reject(self, request: Request) -> Response:
        mem, err = self._memory_or_error(request)
        if err is not None or mem is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        pid = request.path_params["proposal_id"]
        try:
            await asyncio.to_thread(reject_proposal, mem, pid)
            item = self._detail(mem, pid)
        except KeyError:
            return JSONResponse(
                {"ok": False, "error": "not_found"}, status_code=404
            )
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        return JSONResponse({"ok": True, "proposal": item})

    async def post_enable(self, request: Request) -> Response:
        mem, err = self._memory_or_error(request)
        if err is not None or mem is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        admin = self._deps.skill_admin
        if admin is None:
            return JSONResponse(
                {"ok": False, "error": "skills_unavailable"}, status_code=503
            )
        body, bad = await self._json_body(request)
        if bad is not None or body is None:
            return bad or JSONResponse(
                {"error": ERR_INVALID_JSON}, status_code=400
            )
        pid = request.path_params["proposal_id"]
        try:
            await asyncio.to_thread(
                enable_proposal,
                mem,
                pid,
                admin=admin,
                confirm=body.get("confirm") is True,
                role=str(body.get("role") or "") or None,
            )
            item = self._detail(mem, pid)
        except KeyError:
            return JSONResponse(
                {"ok": False, "error": "not_found"}, status_code=404
            )
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        return JSONResponse({"ok": True, "proposal": item})

    async def post_revoke(self, request: Request) -> Response:
        mem, err = self._memory_or_error(request)
        if err is not None or mem is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        admin = self._deps.skill_admin
        if admin is None:
            return JSONResponse(
                {"ok": False, "error": "skills_unavailable"}, status_code=503
            )
        pid = request.path_params["proposal_id"]
        try:
            await asyncio.to_thread(revoke_proposal, mem, pid, admin=admin)
            item = self._detail(mem, pid)
        except KeyError:
            return JSONResponse(
                {"ok": False, "error": "not_found"}, status_code=404
            )
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400
            )
        return JSONResponse({"ok": True, "proposal": item})

    def _resolve_provider(self) -> Any | None:
        if self._deps.model_router is not None:
            return self._deps.model_router
        return getattr(
            getattr(self._deps.scheduler, "_deps", None), "provider", None
        )

    async def _run_eval_bg(
        self,
        mem: Path,
        pid: str,
        draft_sha: str,
        provider: Any,
        *,
        repo_root: Path,
        home_dir: Path | None,
        specialist: str | None,
        tier: str,
        max_cases: int,
    ) -> None:
        from nika.skills.skill_rsi import run_proposal_rsi_ab

        try:
            await run_proposal_rsi_ab(
                mem,
                pid,
                provider=provider,
                judge_provider=provider,
                repo_root=repo_root,
                home_dir=home_dir,
                specialist=specialist,
                tier=tier,
                max_cases=max_cases,
            )
        except Exception as exc:
            logger.exception("Skill proposal RSI A/B failed for %s", pid)
            items, idx = _mutate_raw(mem, pid)
            if items[idx].get("draft_sha256") == draft_sha:
                items[idx]["evaluation"] = {
                    "status": "failed",
                    "draft_sha256": draft_sha,
                    "error": str(exc)[:300],
                    "completed_at": utc_now_iso(),
                }
                _write_raw_items(mem, items)

    async def post_evaluate(self, request: Request) -> Response:
        mem, err = self._memory_or_error(request)
        if err is not None or mem is None:
            return err or JSONResponse({"ok": False}, status_code=503)
        body, bad = await self._json_body(request)
        if bad is not None or body is None:
            return bad or JSONResponse(
                {"error": ERR_INVALID_JSON}, status_code=400
            )
        pid = request.path_params["proposal_id"]
        try:
            item = self._detail(mem, pid)
        except KeyError:
            return JSONResponse(
                {"ok": False, "error": "not_found"}, status_code=404
            )
        provider = self._resolve_provider()
        if provider is None:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "daemon_provider_unavailable",
                    "cli_command": item["cli_command"],
                },
                status_code=409,
            )
        _, repo_root, home_dir = self._roots()
        if repo_root is None:
            return JSONResponse(
                {"ok": False, "error": "repo_unavailable"}, status_code=503
            )
        draft_sha = item["draft_sha256"]
        items, idx = _mutate_raw(mem, pid)
        items[idx]["evaluation"] = {
            "status": "running",
            "draft_sha256": draft_sha,
            "started_at": utc_now_iso(),
        }
        _write_raw_items(mem, items)
        role = str(body.get("specialist") or item.get("role") or "main")
        tier = str(body.get("tier") or "canary")
        max_cases = max(1, min(5, int(body.get("max_cases") or 2)))
        wait = body.get("wait") is True
        coro = self._run_eval_bg(
            mem,
            pid,
            draft_sha,
            provider,
            repo_root=repo_root,
            home_dir=home_dir,
            specialist=role,
            tier=tier,
            max_cases=max_cases,
        )
        if wait:
            await coro
            return JSONResponse(
                {"ok": True, "proposal": self._detail(mem, pid)}
            )
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return JSONResponse(
            {
                "ok": True,
                "status": "running",
                "cli_command": item["cli_command"],
            },
            status_code=202,
        )

    def routes(self) -> list[Route]:
        return [
            Route("/api/skill-proposals", self.list_items, methods=["GET"]),
            Route(
                "/api/skill-proposals/{proposal_id}",
                self.get_item,
                methods=["GET"],
            ),
            Route(
                "/api/skill-proposals/{proposal_id}/draft",
                self.post_draft,
                methods=["POST"],
            ),
            Route(
                "/api/skill-proposals/{proposal_id}/reject",
                self.post_reject,
                methods=["POST"],
            ),
            Route(
                "/api/skill-proposals/{proposal_id}/evaluate",
                self.post_evaluate,
                methods=["POST"],
            ),
            Route(
                "/api/skill-proposals/{proposal_id}/enable",
                self.post_enable,
                methods=["POST"],
            ),
            Route(
                "/api/skill-proposals/{proposal_id}/revoke",
                self.post_revoke,
                methods=["POST"],
            ),
        ]
