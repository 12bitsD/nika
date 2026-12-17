"""Local detached and foreground jobs: process-tree supervision and lifecycle."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from nextloop import utc_now

from nika.proc import (
    kill_and_reap_group,
    kill_process_tree,
    posix_group_alive,
    posix_group_exists,
    posix_group_start_tokens,
    process_tree_snapshot,
)
from nika.storage.db import NikaLedger

from .job_ctl import (
    JOB_CTL_ACTION_SCHEMA as JOB_CTL_ACTION_SCHEMA,
)
from .job_ctl import (
    JOB_CTL_SPEC as JOB_CTL_SPEC,
)
from .job_ctl import (
    MAX_LOCAL_JOB_LOG_BYTES as MAX_LOCAL_JOB_LOG_BYTES,
)
from .job_ctl import (
    cap_running_log,
    read_log_tail,
    trim_log,
)
from .job_ctl import register_local_job_tools as register_local_job_tools
from .workspace import _sanitize_env

DEFAULT_LOCAL_JOB_TIMEOUT = 3600
MAX_LOCAL_JOB_TIMEOUT = 86400
DEFAULT_JOB_RSS_LIMIT_MB = 8192.0
_FOREGROUND_RETENTION_HOURS = 24
_ADOPTED_POLL_SECONDS = 2.0

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LocalJobRecord:
    """Persisted state of one local job (detached or foreground)."""

    job_id: str
    pgid: int
    status: str
    command: str
    cwd: str
    created_at: str
    exited_at: str | None
    exit_code: int | None
    log_path: str
    started_token: str = ""
    timeout_seconds: float | None = None
    thread_key: str = ""
    kind: str = "detached"
    tracked_pgids: tuple[tuple[int, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "pgid": self.pgid,
            "status": self.status,
            "command": self.command,
            "cwd": self.cwd,
            "created_at": self.created_at,
            "exited_at": self.exited_at,
            "exit_code": self.exit_code,
            "log_path": self.log_path,
            "started_token": self.started_token,
            "timeout_seconds": self.timeout_seconds,
            "thread_key": self.thread_key,
            "kind": self.kind,
            "tracked_pgids": json.dumps(
                [
                    {"pgid": pgid, "started_token": token}
                    for pgid, token in self.tracked_pgids
                ]
            ),
        }

    def pgid_token_map(self) -> dict[int, str]:
        return dict(self.tracked_pgids)


def _parse_tracked_pgids(raw: Any) -> tuple[tuple[int, str], ...]:
    if not raw:
        return ()
    try:
        data = json.loads(str(raw))
    except ValueError:
        return ()
    if not isinstance(data, list):
        return ()
    out: list[tuple[int, str]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            pgid = int(item.get("pgid", 0))
        except (TypeError, ValueError):
            continue
        token = str(item.get("started_token") or "")
        if pgid > 1 and token:
            out.append((pgid, token))
    return tuple(out)


def _row_to_job(row: Mapping[str, Any]) -> LocalJobRecord:
    return LocalJobRecord(
        job_id=str(row["job_id"]),
        pgid=int(row["pgid"]),
        status=str(row["status"]),
        command=str(row["command"]),
        cwd=str(row["cwd"]),
        created_at=str(row["created_at"]),
        exited_at=str(row["exited_at"])
        if row["exited_at"] is not None
        else None,
        exit_code=int(row["exit_code"])
        if row["exit_code"] is not None
        else None,
        log_path=str(row["log_path"]),
        started_token=str(row.get("started_token") or ""),
        timeout_seconds=(
            float(row["timeout_seconds"])
            if row.get("timeout_seconds") is not None
            else None
        ),
        thread_key=str(row.get("thread_key") or ""),
        kind=str(row.get("kind") or "detached"),
        tracked_pgids=_parse_tracked_pgids(row.get("tracked_pgids")),
    )


def _clamp_timeout(value: float | None) -> float | None:
    if value is None:
        return float(DEFAULT_LOCAL_JOB_TIMEOUT)
    if value == 0:
        return None
    return max(0.1, min(float(value), float(MAX_LOCAL_JOB_TIMEOUT)))


async def _leader_token(pid: int) -> str:
    tokens = await asyncio.to_thread(posix_group_start_tokens, pid)
    if not tokens and os.name != "nt":
        for delay in (0.02, 0.05, 0.1):
            await asyncio.sleep(delay)
            tokens = await asyncio.to_thread(posix_group_start_tokens, pid)
            if tokens:
                break
    if not tokens:
        logger.warning(
            "No lstart token captured for pgid %s; will backfill once seen",
            pid,
        )
        return ""
    return sorted(tokens)[0]


def _job_tree_alive(
    rec: LocalJobRecord, known_pgids: Mapping[int, str]
) -> bool:
    if posix_group_alive(rec.pgid, rec.started_token):
        return True
    return any(
        posix_group_alive(pgid, token)
        for pgid, token in (*rec.tracked_pgids, *known_pgids.items())
    )


def _kill_adopted_tree(rec: LocalJobRecord) -> None:
    if os.name == "nt":
        return
    root = rec.pgid if posix_group_alive(rec.pgid, rec.started_token) else 0
    kill_process_tree(root, tracked_pgids=rec.pgid_token_map())


def _job_deadline(rec: LocalJobRecord) -> float | None:
    if rec.timeout_seconds is None:
        return None
    created = datetime.fromisoformat(rec.created_at.replace("Z", "+00:00"))
    return created.timestamp() + rec.timeout_seconds


def _rss_limit_mb() -> float | None:
    """Return NIKA_JOB_RSS_LIMIT_MB in MiB, or None when disabled (<= 0)."""
    raw = os.environ.get("NIKA_JOB_RSS_LIMIT_MB", "").strip()
    if not raw:
        return DEFAULT_JOB_RSS_LIMIT_MB
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_JOB_RSS_LIMIT_MB
    return value if value > 0 else None


def _append_log_note(path: Path, note: str) -> None:
    if not str(path):
        return
    with suppress(OSError), path.open("ab") as fp:
        fp.write(note.encode("utf-8", errors="replace"))


def _next_poll(deadline: float | None) -> float:
    if deadline is None:
        return _ADOPTED_POLL_SECONDS
    return min(_ADOPTED_POLL_SECONDS, max(0.0, deadline - time.time()))


async def _wait_tick(
    wait_task: asyncio.Task[int] | None, poll: float
) -> bool:
    if wait_task is None:
        await asyncio.sleep(poll)
        return False
    done, _ = await asyncio.wait({wait_task}, timeout=poll)
    return bool(done)


class LocalJobManager:
    """Supervise detached local process groups with file-backed output."""

    def __init__(
        self,
        home_dir: Path,
        ledger: NikaLedger,
        *,
        base_env: Mapping[str, str],
    ) -> None:
        self._jobs_dir = home_dir.expanduser() / "jobs"
        self._ledger = ledger
        self._env = _sanitize_env(base_env)
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._waiters: dict[str, asyncio.Task[None]] = {}
        self._pgids: dict[str, dict[int, str]] = {}
        self._killed: set[str] = set()
        self._closed = False

    def _on_waiter_done(
        self, job_id: str
    ) -> Callable[[asyncio.Task[None]], None]:
        def _done(_: asyncio.Task[None]) -> None:
            self._waiters.pop(job_id, None)

        return _done

    async def start(
        self,
        command: str,
        *,
        cwd: str = "",
        timeout_seconds: float | None = None,
        thread_key: str = "",
    ) -> LocalJobRecord:
        """Spawn a detached shell command in its own process group."""
        self._jobs_dir.mkdir(parents=True, exist_ok=True)
        job_id = f"job_{uuid.uuid4().hex[:12]}"
        log_path = self._jobs_dir / f"{job_id}.log"
        with log_path.open("ab", buffering=0) as log_fp:
            proc = await asyncio.create_subprocess_shell(
                command,
                cwd=cwd or None,
                env=self._env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=log_fp,
                stderr=log_fp,
                start_new_session=True,
            )
        max_seconds = _clamp_timeout(timeout_seconds)
        record = LocalJobRecord(
            job_id=job_id,
            pgid=proc.pid,
            status="running",
            command=command,
            cwd=cwd,
            created_at=utc_now(),
            exited_at=None,
            exit_code=None,
            log_path=str(log_path),
            started_token=await _leader_token(proc.pid),
            timeout_seconds=max_seconds,
            thread_key=thread_key,
        )
        await self._ledger.insert_local_job(record.to_dict())
        self._procs[job_id] = proc
        waiter = asyncio.create_task(self._watch(proc, record))
        self._waiters[job_id] = waiter
        waiter.add_done_callback(self._on_waiter_done(job_id))
        return record

    def _known_pgids(self, rec: LocalJobRecord) -> dict[int, str]:
        return self._pgids.setdefault(rec.job_id, rec.pgid_token_map())

    async def _backfill_token(self, rec: LocalJobRecord) -> LocalJobRecord:
        if rec.started_token or os.name == "nt":
            return rec
        tokens = await asyncio.to_thread(posix_group_start_tokens, rec.pgid)
        if not tokens:
            return rec
        token = sorted(tokens)[0]
        await self._ledger.update_local_job_token(rec.job_id, token)
        return replace(rec, started_token=token)

    async def _persist_new_pgids(
        self, rec: LocalJobRecord, tokens: Mapping[int, str]
    ) -> None:
        known = self._known_pgids(rec)
        new = {
            pgid: tok
            for pgid, tok in tokens.items()
            if tok and pgid != rec.pgid and pgid not in known
        }
        if not new:
            return
        known.update(new)
        await self._ledger.append_local_job_pgids(
            rec.job_id,
            [{"pgid": pgid, "started_token": tok} for pgid, tok in new.items()],
        )

    async def _poll_tree_rss(self, rec: LocalJobRecord) -> float | None:
        if os.name == "nt":
            return None
        known = self._known_pgids(rec)
        snap = await asyncio.to_thread(
            process_tree_snapshot,
            rec.pgid,
            extra_seeds=tuple(known) + tuple(p for p, _ in rec.tracked_pgids),
        )
        await self._persist_new_pgids(rec, snap.pgid_tokens)
        limit_mb = _rss_limit_mb()
        if limit_mb is not None and snap.rss_mb > limit_mb:
            return snap.rss_mb
        return None

    async def _poll_once(
        self,
        rec: LocalJobRecord,
        deadline: float | None,
        wait_task: asyncio.Task[int] | None,
    ) -> tuple[str, float] | None:
        if wait_task is None and not await asyncio.to_thread(
            _job_tree_alive, rec, self._known_pgids(rec)
        ):
            return "exited", 0.0
        if deadline is not None and time.time() >= deadline:
            return "timeout", 0.0
        rss_mb = await self._poll_tree_rss(rec)
        if rss_mb is not None:
            return "memory_exceeded", rss_mb
        if wait_task is None and rec.log_path:
            cap_running_log(Path(rec.log_path))
        return None

    async def _supervise(
        self,
        rec: LocalJobRecord,
        *,
        proc: asyncio.subprocess.Process | None = None,
    ) -> tuple[str, float]:
        """Poll for exit, deadline, or RSS breach; return (status, rss_mb)."""
        deadline = _job_deadline(rec)
        current = rec
        wait_task = (
            asyncio.create_task(proc.wait()) if proc is not None else None
        )
        try:
            while True:
                current = await self._backfill_token(current)
                outcome = await self._poll_once(current, deadline, wait_task)
                if outcome is not None:
                    return outcome
                if await _wait_tick(wait_task, _next_poll(deadline)):
                    return "exited", 0.0
        finally:
            if wait_task is not None and not wait_task.done():
                wait_task.cancel()
                await asyncio.gather(wait_task, return_exceptions=True)

    def _record_rss_kill(self, rec: LocalJobRecord, rss_mb: float) -> None:
        limit_mb = _rss_limit_mb() or DEFAULT_JOB_RSS_LIMIT_MB
        _append_log_note(
            Path(rec.log_path),
            f"\nJob killed: process tree RSS exceeded limit {limit_mb:g} MB "
            f"(observed {rss_mb:.1f} MB)\n",
        )

    async def _stop_owned_proc(
        self, proc: asyncio.subprocess.Process, rec: LocalJobRecord
    ) -> None:
        if os.name == "nt":
            await kill_and_reap_group(proc)
            return
        await asyncio.to_thread(
            kill_process_tree,
            proc.pid,
            tracked_pgids=self._known_pgids(rec),
        )
        with suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=2.0)

    async def _finish_watch(
        self,
        proc: asyncio.subprocess.Process,
        rec: LocalJobRecord,
        status: str,
        rss_mb: float,
    ) -> None:
        job_id = rec.job_id
        final_status = status
        if job_id in self._killed:
            self._killed.discard(job_id)
            final_status = "killed"
        if self._closed:
            return
        if final_status == "memory_exceeded":
            self._record_rss_kill(rec, rss_mb)
        current = await self._backfill_token(rec)
        if (
            final_status == "exited"
            and os.name != "nt"
            and await asyncio.to_thread(
                _job_tree_alive, current, self._known_pgids(current)
            )
        ):
            await self._watch_adopted(
                current, leader_exit_code=proc.returncode
            )
            return
        trim_log(Path(rec.log_path))
        self._pgids.pop(job_id, None)
        await self._ledger.finish_local_job(
            job_id,
            status=final_status,
            exited_at=utc_now(),
            exit_code=proc.returncode,
        )

    async def _watch(
        self,
        proc: asyncio.subprocess.Process,
        rec: LocalJobRecord,
    ) -> None:
        status = "exited"
        rss_mb = 0.0
        try:
            status, rss_mb = await self._supervise(rec, proc=proc)
            if status in ("timeout", "memory_exceeded"):
                await self._stop_owned_proc(proc, rec)
        finally:
            self._procs.pop(rec.job_id, None)
        await self._finish_watch(proc, rec, status, rss_mb)

    async def get(self, job_id: str) -> LocalJobRecord | None:
        row = await self._ledger.get_local_job(job_id)
        return _row_to_job(row) if row is not None else None

    async def tail_log(self, job_id: str, tail_lines: int = 100) -> str | None:
        rec = await self.get(job_id)
        if rec is None:
            return None
        path = Path(rec.log_path)
        await asyncio.to_thread(cap_running_log, path)
        return await asyncio.to_thread(read_log_tail, path, tail_lines)

    async def _kill_adopted(self, rec: LocalJobRecord) -> None:
        await asyncio.to_thread(_kill_adopted_tree, rec)
        trim_log(Path(rec.log_path))
        self._pgids.pop(rec.job_id, None)
        await self._ledger.finish_local_job(
            rec.job_id, status="killed", exited_at=utc_now(), exit_code=-9
        )
        adopted = self._waiters.pop(rec.job_id, None)
        if adopted is not None:
            adopted.cancel()
            await asyncio.gather(adopted, return_exceptions=True)

    async def kill(self, job_id: str) -> LocalJobRecord | None:
        rec = await self.get(job_id)
        if rec is None or rec.status != "running":
            return rec
        proc = self._procs.get(job_id)
        if proc is not None:
            self._killed.add(job_id)
            await self._stop_owned_proc(proc, rec)
            waiter = self._waiters.get(job_id)
            if waiter is not None:
                await asyncio.shield(waiter)
        else:
            await self._kill_adopted(rec)
        return await self.get(job_id)

    async def register_foreground(
        self,
        job_id: str,
        proc: asyncio.subprocess.Process,
        *,
        command: str,
        cwd: str = "",
        thread_key: str = "",
    ) -> None:
        """Record a sync bash process so a restarted daemon can reap orphans."""
        await self._ledger.insert_local_job(
            {
                "job_id": job_id,
                "pgid": proc.pid,
                "status": "running",
                "command": command,
                "cwd": cwd,
                "created_at": utc_now(),
                "exited_at": None,
                "exit_code": None,
                "log_path": "",
                "started_token": await _leader_token(proc.pid),
                "timeout_seconds": None,
                "thread_key": thread_key,
                "kind": "foreground",
            }
        )

    async def record_foreground_pgids(
        self, job_id: str, pgids: Mapping[int, str]
    ) -> None:
        """Persist newly discovered descendant PGIDs of a foreground command."""
        await self._ledger.append_local_job_pgids(
            job_id,
            [
                {"pgid": pgid, "started_token": token}
                for pgid, token in pgids.items()
                if token
            ],
        )

    async def finish_foreground(
        self, job_id: str, *, status: str, exit_code: int | None
    ) -> None:
        await self._ledger.finish_local_job(
            job_id, status=status, exited_at=utc_now(), exit_code=exit_code
        )

    async def _mark_lost(self, rec: LocalJobRecord) -> None:
        if not rec.started_token:
            logger.warning(
                "Local job %s marked lost: empty started_token for pgid %s "
                "(refusing unverified kill)",
                rec.job_id,
                rec.pgid,
            )
        self._pgids.pop(rec.job_id, None)
        await self._ledger.finish_local_job(
            rec.job_id, status="lost", exited_at=utc_now(), exit_code=None
        )

    async def _reap_foreground(self, rec: LocalJobRecord) -> None:
        if os.name == "nt":
            await self.finish_foreground(
                rec.job_id, status="exited", exit_code=None
            )
            return
        alive = await asyncio.to_thread(_job_tree_alive, rec, {})
        if not alive:
            await self._mark_lost(rec)
            return
        await asyncio.to_thread(_kill_adopted_tree, rec)
        await self._ledger.finish_local_job(
            rec.job_id, status="reaped", exited_at=utc_now(), exit_code=-9
        )

    async def _prepare_detached(
        self, rec: LocalJobRecord
    ) -> LocalJobRecord | None:
        current = rec
        if not current.started_token and os.name != "nt":
            if await asyncio.to_thread(posix_group_exists, current.pgid):
                current = await self._backfill_token(current)
        if await asyncio.to_thread(_job_tree_alive, current, {}):
            return current
        await self._mark_lost(current)
        return None

    async def reconcile(self) -> None:
        """Reap orphaned foreground trees; re-attach surviving detached jobs."""
        cutoff = (
            datetime.now(UTC) - timedelta(hours=_FOREGROUND_RETENTION_HOURS)
        ).isoformat()
        await self._ledger.prune_finished_foreground_jobs(cutoff)
        for row in await self._ledger.list_running_local_jobs():
            rec = _row_to_job(row)
            if rec.job_id in self._procs or rec.job_id in self._waiters:
                continue
            if rec.kind == "foreground":
                await self._reap_foreground(rec)
                continue
            adopted = await self._prepare_detached(rec)
            if adopted is None:
                continue
            self._known_pgids(adopted)
            waiter = asyncio.create_task(self._watch_adopted(adopted))
            self._waiters[adopted.job_id] = waiter
            waiter.add_done_callback(self._on_waiter_done(adopted.job_id))

    async def _watch_adopted(
        self, rec: LocalJobRecord, *, leader_exit_code: int | None = None
    ) -> None:
        status, rss_mb = await self._supervise(rec)
        if status in ("timeout", "memory_exceeded"):
            latest = await self.get(rec.job_id) or rec
            await asyncio.to_thread(_kill_adopted_tree, latest)
        if status == "memory_exceeded":
            self._record_rss_kill(rec, rss_mb)
        trim_log(Path(rec.log_path))
        self._pgids.pop(rec.job_id, None)
        if rec.job_id in self._killed:
            self._killed.discard(rec.job_id)
            status = "killed"
        await self._ledger.finish_local_job(
            rec.job_id,
            status=status,
            exited_at=utc_now(),
            exit_code=(-9 if status != "exited" else leader_exit_code),
        )

    async def close(self) -> None:
        """Cancel local waiter tasks without killing detached user jobs."""
        self._closed = True
        waiters = list(self._waiters.values())
        self._waiters.clear()
        for waiter in waiters:
            waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)
        self._procs.clear()
        self._pgids.clear()
