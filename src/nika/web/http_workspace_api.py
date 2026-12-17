"""Workspace HTTP API: tree, files, Git, folder search, and binding."""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from nika.contracts import normalize_requested_device
from nika.im.webhook_ingress import _parse_json_object, _read_bounded_body
from nika.workspace.device_link import DeviceDirectory
from nika.workspace.workspace_browser import (
    EffectiveRoot,
    FileIndex,
    PathValidationError,
    WorkspaceActivityTracker,
    WorkspaceFsError,
    WorkspaceGitReader,
    WorkspaceUnavailable,
    build_file_index,
    collect_thread_scratch_paths,
    collect_touched_files,
    compute_active_dir,
    is_denied_segment,
    lightweight_git_info,
    list_directory,
    normalize_rel_path,
    read_file_window,
    read_raw_file,
    resolve_effective_root,
    resolve_followed_root,
    resolve_thread_browse_target,
    search_workspaces,
)

from .http_auth import _require_web_auth
from .http_client_api import _MAX_CLIENT_JSON_BYTES
from .http_errors import ERR_INVALID_JSON

if TYPE_CHECKING:
    from .http_app import HttpDaemonDeps

_HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Content-Type-Options": "nosniff",
}
_RAW_HEADERS = {
    **_HEADERS,
    "Content-Security-Policy": "sandbox; default-src 'none'",
    "Referrer-Policy": "no-referrer",
}
_INLINE_RAW_MIME = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp"}
)
_INT_RE = re.compile(r"[+-]?\d+")
_INDEX_TTL_SECONDS = 15.0
_INDEX_CACHE_MAX = 8
_WORKSPACES_CACHE_TTL_SECONDS = 5.0
_WORKSPACES_MAX_CHILDREN = 200
_WORKSPACES_MAX_RESULTS = 100
_WORKSPACES_MAX_DIRTY_PROBES = 8
_WORKSPACES_BUDGET_SECONDS = 2.8

_EXT_LANG = {
    ".py": "python",
    ".go": "go",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".json": "json",
    ".md": "markdown",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "bash",
    ".rs": "rust",
    ".sql": "sql",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "ini",
    ".ini": "ini",
    ".cfg": "ini",
    ".css": "css",
    ".html": "xml",
    ".htm": "xml",
    ".xml": "xml",
    ".vue": "xml",
    ".diff": "diff",
    ".patch": "diff",
}


class _ParamError(ValueError):
    pass


def _json(payload: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status_code, headers=_HEADERS)


def _unavailable(reason: str, **extra: Any) -> dict[str, Any]:
    return {"available": False, "reason": reason, **extra}


def _int_param(
    request: Request,
    name: str,
    default: int,
    *,
    minimum: int = 1,
    maximum: int | None = None,
) -> int:
    raw = request.query_params.get(name)
    if raw is None:
        val = default
    else:
        if len(raw) > 10 or not _INT_RE.fullmatch(raw):
            raise _ParamError(name)
        try:
            val = int(raw)
        except ValueError as exc:
            raise _ParamError(name) from exc
    if val < minimum:
        raise _ParamError(name)
    if maximum is not None and val > maximum:
        val = maximum
    return val


def _bool_param(request: Request, name: str) -> bool:
    raw = request.query_params.get(name, "")
    if raw in ("", "0", "false"):
        return False
    if raw in ("1", "true"):
        return True
    raise _ParamError(name)


def _lang_for_path(path: str) -> str:
    return _EXT_LANG.get(Path(path).suffix.lower(), "plaintext")


def _safe_ascii_filename(rel: str) -> str:
    base = rel.rsplit("/", 1)[-1]
    cleaned = "".join(
        ch
        if 32 <= ord(ch) < 127 and ch not in ('"', "\\", "/", ";", "<", ">")
        else "_"
        for ch in base
    ).lstrip(". ")
    return cleaned[:120] or "artifact"


def _etag_matches(header: str, etag: str) -> bool:
    return any(
        tag.strip() in (etag, "*") for tag in header.split(",") if tag.strip()
    )


class WorkspaceApi:
    def __init__(
        self,
        deps: HttpDaemonDeps,
        *,
        devices: DeviceDirectory | None = None,
    ) -> None:
        self._deps = deps
        self._devices = devices or DeviceDirectory(deps.device_link)
        self._git = WorkspaceGitReader(asyncio.Semaphore(2))
        self._index_cache: OrderedDict[str, tuple[float, FileIndex]] = (
            OrderedDict()
        )
        self._index_locks: dict[str, asyncio.Lock] = {}
        self._status_inflight: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self._workspaces_cache: tuple[float, dict[str, Any]] | None = None
        self._workspaces_lock = asyncio.Lock()

    def routes(self) -> list[Route]:
        base = "/api/threads/{thread_key:path}/workspace"
        return [
            Route("/api/workspaces", self.list_workspaces, methods=["GET"]),
            Route("/api/devices", self.list_devices, methods=["GET"]),
            Route(
                "/api/threads/{thread_key:path}/device",
                self.put_device,
                methods=["PUT"],
            ),
            Route(f"{base}/tree", self.tree, methods=["GET"]),
            Route(f"{base}/index", self.index, methods=["GET"]),
            Route(f"{base}/file", self.file, methods=["GET"]),
            Route(f"{base}/raw", self.raw, methods=["GET"]),
            Route(f"{base}/touched", self.touched, methods=["GET"]),
            Route(f"{base}/git/status", self.git_status, methods=["GET"]),
            Route(f"{base}/git/card", self.git_card, methods=["GET"]),
            Route(f"{base}/git/diff", self.git_diff, methods=["GET"]),
            Route(f"{base}/git/log", self.git_log, methods=["GET"]),
            Route(base, self.meta, methods=["GET"]),
            Route(base, self.bind_workspace, methods=["PUT"]),
            Route(
                "/api/workspaces/search",
                self.search_workspaces,
                methods=["GET"],
            ),
        ]

    def _configured_roots(self) -> tuple[Path, ...]:
        sched_deps = getattr(self._deps.scheduler, "_deps", None)
        live_roots = (
            getattr(sched_deps, "workspace_roots", None) if sched_deps else None
        )
        raw_roots = (
            live_roots if live_roots is not None else self._deps.workspace_roots
        )
        return tuple(raw_roots or ())

    async def _read_json(
        self, request: Request
    ) -> tuple[dict[str, Any] | None, Response | None]:
        raw_body, within_limit = await _read_bounded_body(
            request, _MAX_CLIENT_JSON_BYTES
        )
        if not within_limit:
            return None, _json({"error": "payload_too_large"}, status_code=413)
        payload, ok = _parse_json_object(raw_body)
        if not ok:
            return None, _json({"error": ERR_INVALID_JSON}, status_code=400)
        return payload, None

    async def list_devices(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        return _json(await self._devices.list_devices())

    async def put_device(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        if self._deps.ledger is None:
            return _json({"error": "ledger_unavailable"}, status_code=503)
        payload, err = await self._read_json(request)
        if err is not None:
            return err
        assert payload is not None
        try:
            device = (
                normalize_requested_device(payload.get("device")) or "local"
            )
        except ValueError:
            return _json({"error": "invalid_device"}, status_code=400)
        tk = str(request.path_params["thread_key"])
        thread = await self._deps.ledger.get_thread(tk)
        if thread is None or thread.purged_at is not None:
            return _json({"error": "thread_not_found"}, status_code=404)
        err_code = await self._devices.check_remote(device)
        if err_code is not None:
            return _json({"error": err_code, "device": device}, status_code=409)
        await self._deps.ledger.set_thread_device(tk, device)
        return _json({"ok": True, "thread_key": tk, "device": device})

    async def list_workspaces(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        now = time.monotonic()
        if self._workspaces_cache is not None:
            cached_at, cached = self._workspaces_cache
            if now - cached_at < _WORKSPACES_CACHE_TTL_SECONDS:
                return _json(cached)
        async with self._workspaces_lock:
            now = time.monotonic()
            if self._workspaces_cache is not None:
                cached_at, cached = self._workspaces_cache
                if now - cached_at < _WORKSPACES_CACHE_TTL_SECONDS:
                    return _json(cached)
            payload = await self._scan_workspaces()
            self._workspaces_cache = (now, payload)
            return _json(payload)

    def _scan_candidates_sync(
        self, roots: tuple[Path, ...], recent: list[tuple[str, str]]
    ) -> list[tuple[EffectiveRoot, str | None]]:
        if not roots:
            return []
        recent_map = {ws: ts for ws, ts in recent}
        by_path: dict[str, tuple[EffectiveRoot, str | None]] = {}

        def _add(raw: str, last_used: str | None) -> None:
            if len(by_path) >= _WORKSPACES_MAX_RESULTS:
                return
            eff = resolve_effective_root(roots, raw)
            if isinstance(eff, WorkspaceUnavailable):
                return
            key = str(eff.root_path)
            prev = by_path.get(key)
            if prev is None or (last_used and not prev[1]):
                by_path[key] = (eff, last_used or (prev[1] if prev else None))

        for ws, ts in recent:
            _add(ws, ts)

        children_seen = 0
        for raw_root in roots:
            try:
                anchor = raw_root.expanduser().resolve()
                if not anchor.is_dir():
                    continue
            except OSError:
                continue
            _add(str(anchor), recent_map.get(str(anchor)))
            try:
                with os.scandir(anchor) as it:
                    names = sorted(entry.name for entry in it)
            except OSError:
                continue
            for name in names:
                if children_seen >= _WORKSPACES_MAX_CHILDREN:
                    break
                if len(by_path) >= _WORKSPACES_MAX_RESULTS:
                    break
                if is_denied_segment(name):
                    continue
                child = anchor / name
                try:
                    if child.is_symlink() or not child.is_dir():
                        continue
                except OSError:
                    continue
                children_seen += 1
                _add(str(child), recent_map.get(str(child)))
        items = list(by_path.values())
        # Alphabetical tie-break first, then most-recently-used (ISO strings).
        items.sort(key=lambda pair: pair[0].root_path.name.lower())
        items.sort(key=lambda pair: pair[1] or "", reverse=True)
        return items[:_WORKSPACES_MAX_RESULTS]

    async def _probe_dirty(self, eff: EffectiveRoot) -> bool | None:
        try:
            status = await self._git.status(eff, include_untracked=True)
        except Exception:
            return None
        if not status.get("is_repo") or status.get("degraded"):
            return None
        return bool(status.get("files"))

    async def _scan_workspaces(self) -> dict[str, Any]:
        roots = self._configured_roots()
        if not roots:
            return {"available": False, "workspaces": [], "degraded": False}
        recent: list[tuple[str, str]] = []
        if self._deps.ledger is not None:
            recent = await self._deps.ledger.list_recent_thread_workspaces(
                limit=20
            )
        deadline = time.monotonic() + _WORKSPACES_BUDGET_SECONDS
        candidates = await asyncio.to_thread(
            self._scan_candidates_sync, roots, recent
        )
        entries: list[dict[str, Any]] = []
        probe_map: dict[asyncio.Task[bool | None], dict[str, Any]] = {}
        probes = 0
        timed_out = False
        for eff, last_used in candidates:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                info = await asyncio.wait_for(
                    asyncio.to_thread(lightweight_git_info, eff),
                    timeout=remaining,
                )
            except TimeoutError:
                timed_out = True
                break
            is_repo = bool(info and info.get("is_repo"))
            item: dict[str, Any] = {
                "name": eff.root_path.name or eff.display_name,
                "path": str(eff.root_path),
                "display_name": eff.display_name,
                "root_name": eff.anchor_root.name,
                "is_repo": is_repo,
                "branch": str(info.get("branch") or "") if info else "",
                "dirty": None,
                "last_used_at": last_used,
            }
            entries.append(item)
            if is_repo and probes < _WORKSPACES_MAX_DIRTY_PROBES:
                probes += 1
                probe_map[asyncio.create_task(self._probe_dirty(eff))] = item
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
        if probe_map:
            _, pending = await asyncio.wait(
                list(probe_map), timeout=max(0.0, remaining)
            )
            if pending:
                timed_out = True
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            for task, item in probe_map.items():
                if task.done() and not task.cancelled():
                    exc = task.exception()
                    if exc is None:
                        item["dirty"] = task.result()
        return {
            "available": True,
            "workspaces": entries,
            "degraded": timed_out,
        }

    def _tracker(self) -> WorkspaceActivityTracker | None:
        bus = getattr(self._deps, "event_bus", None)
        tracker = getattr(bus, "workspace_activity", None)
        if isinstance(tracker, WorkspaceActivityTracker):
            return tracker
        return None

    def _roots(self) -> Sequence[Path]:
        sched_deps = getattr(self._deps.scheduler, "_deps", None)
        live_roots = (
            getattr(sched_deps, "workspace_roots", None) if sched_deps else None
        )
        return tuple(live_roots) if live_roots else self._deps.workspace_roots

    def _worktree_mgr(self) -> Any | None:
        sched_deps = getattr(self._deps.scheduler, "_deps", None)
        return getattr(sched_deps, "worktrees", None) if sched_deps else None

    def _worktree_root(self) -> Path:
        wt_mgr = self._worktree_mgr()
        mgr_root = getattr(wt_mgr, "root", None) if wt_mgr else None
        raw = self._deps.worktree_root or mgr_root
        return Path(raw) if raw else Path("~/.nika/worktrees")

    def _scratch_root(self) -> Path:
        return (
            Path(self._deps.scratch_root)
            if self._deps.scratch_root
            else Path("~/.nika/scratch")
        )

    async def _card_worktree(
        self, tk: str, thread: Any
    ) -> tuple[dict[str, Any], str]:
        wt_mgr = self._worktree_mgr()
        lookup = getattr(wt_mgr, "info_for_thread", None) if wt_mgr else None
        if lookup is None:
            return {"available": False}, ""
        info = await lookup(tk, thread)
        if info is None or not info.path.is_dir():
            return {"available": False}, ""
        return (
            {
                "available": True,
                "path": str(info.path),
                "name": info.path.name,
                "branch": info.branch,
                "base_commit": info.base_commit,
            },
            info.base_commit,
        )

    async def _resolve_request_root(
        self, request: Request
    ) -> tuple[EffectiveRoot | WorkspaceUnavailable, bool, dict[str, Any], str]:
        tk = str(request.path_params.get("thread_key", ""))
        if self._deps.ledger is None:
            return (
                WorkspaceUnavailable("thread_not_found"),
                False,
                {"available": False},
                "",
            )
        thread = await self._deps.ledger.get_thread(tk)
        if thread is None:
            return (
                WorkspaceUnavailable("thread_not_found"),
                False,
                {"available": False},
                "",
            )
        wt_payload, wt_base = await self._card_worktree(tk, thread)
        roots = self._roots()
        tracker = self._tracker()
        acts = () if tracker is None else tracker.activities(tk, limit=80)
        target = request.query_params.get("target", "").strip()
        if target:
            wt_path = (
                Path(str(wt_payload["path"]))
                if wt_payload.get("available") and wt_payload.get("path")
                else None
            )
            scratch_paths = [
                str(act[key])
                for act in acts
                for key in ("path", "cwd")
                if act.get(key)
            ]
            sc_root = self._scratch_root()
            ledger = self._deps.ledger
            if str(ledger.path) == ":memory:":
                sql_scratch = await ledger._locked(
                    lambda: collect_thread_scratch_paths(
                        ledger._conn,
                        thread_key=tk,
                        scratch_root=sc_root,
                        max_rows=80,
                    )
                )
            else:
                sql_scratch = await asyncio.to_thread(
                    _read_scratch_paths_off_loop, Path(ledger.path), tk, sc_root
                )
            scratch_paths.extend(sql_scratch)
            eff = await asyncio.to_thread(
                resolve_thread_browse_target,
                target,
                workspace_roots=roots,
                card_worktree=wt_path,
                worktree_root=self._worktree_root(),
                scratch_root=sc_root,
                thread_scratch_paths=scratch_paths,
            )
            return eff, False, wt_payload, wt_base
        raw_ws = (thread.workspace or "").strip()
        eff, followed = await asyncio.to_thread(
            _resolve_root_and_follow, roots, raw_ws, acts
        )
        return eff, followed, wt_payload, wt_base

    async def _root_info(
        self, request: Request
    ) -> tuple[EffectiveRoot | WorkspaceUnavailable, bool]:
        eff, followed, _wt, _base = await self._resolve_request_root(request)
        return eff, followed

    async def _root(
        self, request: Request
    ) -> EffectiveRoot | WorkspaceUnavailable:
        eff, _followed = await self._root_info(request)
        return eff

    async def _git_status_singleflight(
        self, eff: EffectiveRoot, *, include_untracked: bool = True
    ) -> dict[str, Any]:
        """Coalesce concurrent status calls on one root without stale TTL."""
        key = str(eff.root_path) + (":u" if include_untracked else ":t")
        task = self._status_inflight.get(key)
        if task is None:
            task = asyncio.create_task(
                self._git.status(eff, include_untracked=include_untracked)
            )
            self._status_inflight[key] = task

            def _done(t: asyncio.Task[dict[str, Any]], k: str = key) -> None:
                if self._status_inflight.get(k) is t:
                    self._status_inflight.pop(k, None)

            task.add_done_callback(_done)
        return await asyncio.shield(task)

    async def _active_dir_for(self, tk: str, eff: EffectiveRoot) -> str:
        tracker = self._tracker()
        acts = tracker.activities(tk, limit=40) if tracker else ()
        cwd = ""
        writes: list[dict[str, Any]] = []
        reads: list[dict[str, Any]] = []
        for act in acts:
            if act.get("op") == "bash" and act.get("cwd"):
                cwd = str(act["cwd"])
            elif act.get("path"):
                item = {"path": str(act["path"]), "op": act.get("op")}
                if act.get("op") == "write":
                    writes.insert(0, item)
                else:
                    reads.insert(0, item)
        return await asyncio.to_thread(
            compute_active_dir, eff, [*writes, *reads], cwd
        )

    def _cached_index(self, eff: EffectiveRoot, refresh: bool) -> FileIndex:
        key = str(eff.root_path)
        now = time.monotonic()
        if not refresh and key in self._index_cache:
            ts, cached = self._index_cache[key]
            if now - ts < _INDEX_TTL_SECONDS:
                self._index_cache.move_to_end(key)
                return cached
        built = build_file_index(eff)
        self._index_cache[key] = (now, built)
        while len(self._index_cache) > _INDEX_CACHE_MAX:
            self._index_cache.popitem(last=False)
        return built

    async def meta(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        eff, followed, wt_payload, _base = await self._resolve_request_root(
            request
        )
        if isinstance(eff, WorkspaceUnavailable):
            return _json(
                _unavailable(
                    eff.reason,
                    workspace="",
                    root_name="",
                    followed=False,
                    browse_target="workspace",
                    worktree=wt_payload,
                    active_dir="",
                    git={"is_repo": False},
                )
            )
        git_info = await asyncio.to_thread(lightweight_git_info, eff)
        if git_info is None:
            status = await self._git_status_singleflight(
                eff, include_untracked=False
            )
            git_info = {
                k: v
                for k, v in status.items()
                if k not in ("files", "available", "truncated")
            }
        tk = str(request.path_params.get("thread_key", ""))
        active_dir = await self._active_dir_for(tk, eff)
        device = "local"
        if self._deps.ledger is not None:
            thread = await self._deps.ledger.get_thread(tk)
            if thread is not None:
                device = thread.device or "local"
        return _json(
            {
                "available": True,
                "workspace": eff.display_name,
                "root_name": eff.root_path.name or eff.display_name,
                "followed": followed,
                "browse_target": eff.browse_kind,
                "worktree": wt_payload,
                "active_dir": active_dir,
                "device": device,
                "git": git_info,
            }
        )

    async def search_workspaces(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        q = request.query_params.get("q", "")
        out = await asyncio.to_thread(search_workspaces, self._roots(), q)
        return _json(out)

    async def bind_workspace(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        ledger = self._deps.ledger
        if ledger is None:
            return _json({"error": "ledger_unavailable"}, status_code=503)
        raw_body, within_limit = await _read_bounded_body(request, 16_384)
        if not within_limit:
            return _json({"error": "payload_too_large"}, status_code=413)
        payload, ok = _parse_json_object(raw_body)
        if not ok:
            return _json({"error": ERR_INVALID_JSON}, status_code=400)
        if "workspace" not in payload:
            return _json(
                {"error": "invalid_workspace", "reason": "invalid_type"},
                status_code=400,
            )
        raw_ws = payload["workspace"]
        if raw_ws is None:
            raw_ws = ""
        if not isinstance(raw_ws, str):
            return _json(
                {"error": "invalid_workspace", "reason": "invalid_type"},
                status_code=400,
            )
        cleaned = raw_ws.strip()
        if cleaned:
            eff = await asyncio.to_thread(
                resolve_effective_root, self._roots(), cleaned
            )
            if isinstance(eff, WorkspaceUnavailable):
                return _json(
                    {
                        "error": "invalid_workspace",
                        "reason": eff.reason,
                        "available": False,
                    },
                    status_code=400,
                )
            stored = (
                "/".join(eff.root_rel_parts)
                if eff.root_rel_parts
                else str(eff.root_path)
            )
        else:
            stored = ""
        tk = str(request.path_params.get("thread_key", ""))
        try:
            await ledger.set_thread_workspace(tk, stored)
        except (ValueError, sqlite3.Error):
            return _json({"error": "invalid_thread"}, status_code=400)
        return await self.meta(request)

    async def tree(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        try:
            rel = normalize_rel_path(
                request.query_params.get("path", ""), allow_empty=True
            )
        except PathValidationError as exc:
            return _path_error(exc)
        eff = await self._root(request)
        if isinstance(eff, WorkspaceUnavailable):
            return _json(
                _unavailable(eff.reason, path=rel, entries=[], truncated=False)
            )
        try:
            listing = await asyncio.to_thread(list_directory, eff, rel)
        except WorkspaceFsError as exc:
            return _json({"error": exc.code}, status_code=exc.status)
        return _json({"available": True, **asdict(listing)})

    async def index(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        try:
            refresh = _bool_param(request, "refresh")
        except _ParamError:
            return _json({"error": "invalid_param"}, status_code=400)
        eff = await self._root(request)
        if isinstance(eff, WorkspaceUnavailable):
            return _json(
                _unavailable(
                    eff.reason,
                    files=[],
                    total=0,
                    truncated=False,
                    generated_at=0,
                )
            )
        ikey = str(eff.root_path)
        lock = self._index_locks.get(ikey)
        if lock is None:
            lock = asyncio.Lock()
            self._index_locks[ikey] = lock
        async with lock:
            idx = await asyncio.to_thread(self._cached_index, eff, refresh)
        return _json(
            {
                "available": True,
                "files": idx.files,
                "total": idx.total,
                "truncated": idx.truncated,
                "generated_at": int(time.time()),
            }
        )

    async def file(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        try:
            rel = normalize_rel_path(request.query_params.get("path", ""))
            offset = _int_param(request, "offset", 1, minimum=1)
            limit = _int_param(request, "limit", 500, minimum=1, maximum=500)
        except PathValidationError as exc:
            return _path_error(exc)
        except _ParamError:
            return _json({"error": "invalid_param"}, status_code=400)
        eff = await self._root(request)
        if isinstance(eff, WorkspaceUnavailable):
            return _json(
                _unavailable(eff.reason, path=rel, lines=[], total_lines=0)
            )
        try:
            win = await asyncio.to_thread(
                read_file_window, eff, rel, offset=offset, limit=limit
            )
        except WorkspaceFsError as exc:
            return _json({"error": exc.code}, status_code=exc.status)
        return _json(
            {"available": True, **asdict(win), "lang": _lang_for_path(rel)}
        )

    async def raw(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        try:
            rel = normalize_rel_path(request.query_params.get("path", ""))
        except PathValidationError as exc:
            return _path_error(exc)
        eff = await self._root(request)
        if isinstance(eff, WorkspaceUnavailable):
            return _json(
                {"error": "file_not_found", "reason": eff.reason},
                status_code=404,
            )
        try:
            data, mime, st = await asyncio.to_thread(read_raw_file, eff, rel)
        except WorkspaceFsError as exc:
            return _json({"error": exc.code}, status_code=exc.status)
        etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
        disposition = "inline" if mime in _INLINE_RAW_MIME else "attachment"
        headers = {
            **_RAW_HEADERS,
            "Content-Disposition": (
                f'{disposition}; filename="{_safe_ascii_filename(rel)}"'
            ),
            "ETag": etag,
        }
        if _etag_matches(request.headers.get("if-none-match", ""), etag):
            return Response(status_code=304, headers=headers)
        return Response(content=data, media_type=mime, headers=headers)

    async def touched(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        try:
            after_seq = _int_param(request, "after_seq", 0, minimum=0)
        except _ParamError:
            return _json({"error": "invalid_param"}, status_code=400)
        raw_checks = request.query_params.get("check_paths", "")[:16384]
        check_paths = [s for s in raw_checks.split(",") if s][:200]
        eff, followed = await self._root_info(request)
        if isinstance(eff, WorkspaceUnavailable):
            return _json(
                _unavailable(
                    eff.reason,
                    files=[],
                    latest_seq=after_seq,
                    truncated=False,
                    followed=False,
                    active_dir="",
                )
            )
        tk = str(request.path_params.get("thread_key", ""))
        if self._deps.ledger is None:
            return _json(
                _unavailable(
                    "thread_not_found",
                    files=[],
                    latest_seq=after_seq,
                    truncated=False,
                )
            )
        ledger = self._deps.ledger
        tracker = self._tracker()
        if str(ledger.path) == ":memory:":
            data = await ledger._locked(
                lambda: collect_touched_files(
                    ledger._conn,
                    thread_key=tk,
                    eff=eff,
                    after_seq=after_seq,
                    tracker=tracker,
                    check_paths=check_paths,
                    followed=followed,
                )
            )
        else:
            data = await asyncio.to_thread(
                _read_touched_off_loop,
                Path(ledger.path),
                tk,
                eff,
                after_seq,
                tracker,
                check_paths,
                followed,
            )
        return _json({"available": True, **data})

    async def git_status(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        eff = await self._root(request)
        if isinstance(eff, WorkspaceUnavailable):
            return _json(
                _unavailable(
                    eff.reason, is_repo=False, files=[], truncated=False
                )
            )
        data = await self._git_status_singleflight(eff)
        return _json({"available": True, **data})

    async def git_card(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        eff, _followed, _wt, wt_base = await self._resolve_request_root(request)
        if isinstance(eff, WorkspaceUnavailable):
            return _json(
                _unavailable(
                    eff.reason,
                    is_repo=False,
                    commits=[],
                    files=[],
                    truncated=False,
                )
            )
        data = await self._git.card_changes(eff, base_commit=wt_base)
        return _json(
            {
                "available": True,
                "browse_target": eff.browse_kind,
                **data,
            }
        )

    async def git_diff(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        try:
            rel = normalize_rel_path(request.query_params.get("path", ""))
            if "cached" in request.query_params:
                staged = _bool_param(request, "cached")
            else:
                staged = _bool_param(request, "staged")
        except PathValidationError as exc:
            return _path_error(exc)
        except _ParamError:
            return _json({"error": "invalid_param"}, status_code=400)
        card = request.query_params.get("scope", "") == "card"
        eff, _followed, _wt, wt_base = await self._resolve_request_root(request)
        if isinstance(eff, WorkspaceUnavailable):
            return _json(
                _unavailable(
                    eff.reason,
                    is_repo=False,
                    path=rel,
                    staged=staged,
                    patch="",
                    diff="",
                    truncated=False,
                    binary=False,
                )
            )
        try:
            data = await self._git.diff(
                eff, rel, staged=staged, card=card, base_commit=wt_base
            )
        except WorkspaceFsError as exc:
            return _json({"error": exc.code}, status_code=exc.status)
        return _json({"available": True, **data})

    async def git_log(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        try:
            rel = normalize_rel_path(
                request.query_params.get("path", ""), allow_empty=True
            )
            limit = _int_param(request, "limit", 15, minimum=1, maximum=50)
        except PathValidationError as exc:
            return _path_error(exc)
        except _ParamError:
            return _json({"error": "invalid_param"}, status_code=400)
        eff = await self._root(request)
        if isinstance(eff, WorkspaceUnavailable):
            return _json(
                _unavailable(
                    eff.reason, is_repo=False, commits=[], unborn=False
                )
            )
        data = await self._git.log(eff, limit=limit, rel=rel)
        return _json({"available": True, **data})


def _resolve_root_and_follow(
    roots: Sequence[Path],
    raw_ws: str,
    activities: Sequence[Mapping[str, Any]],
) -> tuple[EffectiveRoot | WorkspaceUnavailable, bool]:
    eff = resolve_followed_root(roots, raw_ws, activities)
    if isinstance(eff, WorkspaceUnavailable):
        return eff, False
    if not raw_ws:
        return eff, True
    explicit = resolve_effective_root(roots, raw_ws)
    return eff, isinstance(explicit, WorkspaceUnavailable)


def _read_scratch_paths_off_loop(
    db_path: Path, thread_key: str, scratch_root: Path
) -> list[str]:
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=2000")
        return collect_thread_scratch_paths(
            conn, thread_key=thread_key, scratch_root=scratch_root, max_rows=80
        )
    finally:
        conn.close()


def _read_touched_off_loop(
    db_path: Path,
    thread_key: str,
    eff: EffectiveRoot,
    after_seq: int,
    tracker: WorkspaceActivityTracker | None = None,
    check_paths: tuple[str, ...] | list[str] = (),
    followed: bool = False,
) -> dict[str, Any]:
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=2000")
        return collect_touched_files(
            conn,
            thread_key=thread_key,
            eff=eff,
            after_seq=after_seq,
            tracker=tracker,
            check_paths=check_paths,
            followed=followed,
        )
    finally:
        conn.close()


def _path_error(exc: PathValidationError) -> JSONResponse:
    status = 403 if exc.code == "path_denied" else 400
    return _json({"error": exc.code}, status_code=status)
