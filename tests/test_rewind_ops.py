"""Turn-level file checkpoints and /rewind regression tests."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import FinishReason, LoopConfig, ModelResponse, ToolCall

from nika.contracts import SpecialistId
from nika.im.feishu import FeishuAdapter, RecordedFeishuTransport
from nika.runtime.feishu_commands import handle_feishu_slash_command
from nika.runtime.rewind_ops import list_checkpoints, rewind
from nika.runtime.scheduler import NikaScheduler
from nika.skills.packs import SpecialistPack
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools
from tests.support import (
    ScriptedModelProvider,
    build_ledger_store,
    make_scheduler_deps,
)


def _tool_turn(call_id: str, name: str, args: dict[str, Any]) -> ModelResponse:
    return ModelResponse(
        tool_calls=[  # type: ignore[arg-type]
            ToolCall(
                call_id=call_id,
                name=name,
                arguments=json.dumps(args),
                operation_id=f"op_{call_id}",
            )
        ],
        finish_reason=FinishReason.TOOL_CALLS,
    )


def _write_call(call_id: str, path: Path, content: str) -> ModelResponse:
    return _tool_turn(call_id, "write", {"path": str(path), "content": content})


def _edit_call(call_id: str, path: Path, old: str, new: str) -> ModelResponse:
    return _tool_turn(
        call_id,
        "edit",
        {"path": str(path), "old_text": old, "new_text": new},
    )


class _RewindEnv:
    def __init__(self, tmp_path: Path, responses: list[ModelResponse | str]):
        self.ws = tmp_path / "ws"
        self.ws.mkdir()
        self.storage = build_ledger_store(tmp_path / "rewind.db")
        self.ledger = self.storage.ledger
        self.store = self.storage.store
        from nika.core.tools import NikaToolRuntime

        self.runtime = NikaToolRuntime()
        register_workspace_tools(
            self.runtime,
            WorkspaceMount(roots=(self.ws,)),
            base_env={"PATH": os.defpath},
        )
        pack = SpecialistPack(
            specialist=SpecialistId.MAIN,
            tools=frozenset({"write", "edit", "bash"}),
            skills=(),
            loop_config=LoopConfig(system_prompt="main"),
        )
        self.provider = ScriptedModelProvider(responses)
        deps = make_scheduler_deps(
            self.storage,
            self.provider,
            self.runtime,
            packs={SpecialistId.MAIN: pack},
        )
        self.sched = NikaScheduler(deps)

    async def turn(self, idx: int) -> str:
        from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget

        tid = await self.sched.ingest(
            IngressEnvelope(
                f"ev_rw_{idx}",
                "web",
                "web:rw",
                f"user prompt {idx}",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await self.sched.drain()
        return tid

    async def close(self) -> None:
        await self.sched.close()
        await self.storage.close()


async def test_rewind_code_restores_files_and_skips_external_conflicts(
    tmp_path: Path,
) -> None:
    a = tmp_path / "ws" / "a.py"
    b = tmp_path / "ws" / "b.py"
    env = _RewindEnv(
        tmp_path,
        [
            _write_call("c1", a, "v1\n"),
            "turn 1 done",
            _edit_call("c2", a, "v1", "v2"),
            _write_call("c3", b, "b1\n"),
            "turn 2 done",
            _edit_call("c4", a, "v2", "v3"),
            "turn 3 done",
        ],
    )
    try:
        t1 = await env.turn(1)
        await env.turn(2)
        await env.turn(3)
        anchors = await list_checkpoints(env.ledger, "web:rw")
        assert [c.file_count for c in anchors] == [1, 2, 1]
        assert anchors[-1].task_id == t1
        assert anchors[-1].prompt
        b.write_text("external\n", encoding="utf-8")

        res = await rewind(
            env.ledger,
            env.store,
            thread_key="web:rw",
            anchor_task_id=t1,
            mode="code",
        )
        assert a.read_text(encoding="utf-8") == "v1\n"
        assert b.read_text(encoding="utf-8") == "external\n"
        assert str(a) in res.restored
        assert str(b) in res.conflicts
        tasks = await env.ledger.list_tasks_for_thread("web:rw")
        assert len(tasks) == 3
    finally:
        await env.close()


async def test_rewind_chat_truncates_thread_without_touching_files(
    tmp_path: Path,
) -> None:
    a = tmp_path / "ws" / "a.py"
    env = _RewindEnv(
        tmp_path,
        [
            _write_call("c1", a, "v1\n"),
            "turn 1 done",
            _edit_call("c2", a, "v1", "v2"),
            "turn 2 done",
            "turn 3 after rewind",
        ],
    )
    try:
        t1 = await env.turn(1)
        t2 = await env.turn(2)
        res = await rewind(
            env.ledger,
            env.store,
            thread_key="web:rw",
            anchor_task_id=t1,
            mode="chat",
        )
        assert res.removed_tasks == 1
        assert a.read_text(encoding="utf-8") == "v2\n"
        tasks = await env.ledger.list_tasks_for_thread("web:rw")
        assert [t.task_id for t in tasks] == [t1]
        assert await env.ledger.get_task(t2) is None
        thread = await env.ledger.get_thread("web:rw")
        assert thread is not None and thread.last_task_id == t1
        assert env.storage.raw_store is not None
        rows = env.storage.raw_store._connection.execute(
            "SELECT turn FROM session_events ORDER BY seq"
        ).fetchall()
        assert [int(r[0]) for r in rows] == [1] * len(rows)
        backups = env.ledger._conn.execute(
            "SELECT COUNT(*) FROM rewind_backups WHERE thread_key = 'web:rw'"
        ).fetchone()
        assert backups is not None and int(backups[0]) == 1

        t3 = await env.turn(3)
        assert t3 != t2
        tasks_after = await env.ledger.list_tasks_for_thread("web:rw")
        assert len(tasks_after) == 2
    finally:
        await env.close()


async def _assert_http_rewind(env: _RewindEnv, t1: str) -> None:
    from nika.web.auth import SingleUserAuth

    tx = RecordedFeishuTransport()
    adapter = FeishuAdapter(
        scheduler=env.sched, transport=tx, allowlist=frozenset()
    )
    deps = HttpDaemonDeps(
        feishu_adapter=adapter,
        ledger=env.ledger,
        scheduler=env.sched,
        auth=SingleUserAuth.from_plaintext("pw"),
    )
    app = create_http_app(deps)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as client:
        login = await client.post("/auth/login", json={"password": "pw"})
        assert login.status_code == 200
        r_list = await client.get("/api/threads/web:rw/checkpoints")
        assert r_list.status_code == 200
        assert r_list.json()["checkpoints"]
        r_rw = await client.post(
            "/api/threads/web:rw/rewind",
            json={"anchor_task_id": t1, "mode": "code"},
        )
        assert r_rw.status_code == 200 and r_rw.json()["ok"] is True
        r_web = await client.post(
            "/api/threads/web:rw/messages", json={"text": "/rewind"}
        )
        assert r_web.status_code == 200
        assert "任务锚点" in r_web.json()["text"]


async def test_rewind_both_and_http_and_slash_entrypoints(
    tmp_path: Path,
) -> None:
    a = tmp_path / "ws" / "a.py"
    env = _RewindEnv(
        tmp_path,
        [
            _write_call("c1", a, "v1\n"),
            "turn 1 done",
            _edit_call("c2", a, "v1", "v2"),
            "turn 2 done",
        ],
    )
    try:
        t1 = await env.turn(1)
        await env.turn(2)
        listed = await handle_feishu_slash_command(
            "/rewind",
            thread_key="web:rw",
            actor_id="ou_test",
            scheduler=env.sched,
            ledger=env.ledger,
        )
        assert listed is not None and "user prompt 1" in listed
        executed = await handle_feishu_slash_command(
            "/rewind 2 both",
            thread_key="web:rw",
            actor_id="ou_test",
            scheduler=env.sched,
            ledger=env.ledger,
        )
        assert executed is not None and "冲突" not in executed
        assert a.read_text(encoding="utf-8") == "v1\n"
        assert len(await env.ledger.list_tasks_for_thread("web:rw")) == 1

        await _assert_http_rewind(env, t1)
    finally:
        await env.close()


async def test_checkpoint_archive_prunes_to_keep_limit(tmp_path: Path) -> None:
    from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
    from nika.core.write_journal import JournalEntry

    storage = build_ledger_store(tmp_path / "prune.db")
    ledger = storage.ledger
    try:
        target = tmp_path / "f.txt"
        for idx in range(7):
            dec = await ledger.accept_ingress(
                IngressEnvelope(
                    f"ev_p_{idx}",
                    "web",
                    "web:prune",
                    f"prompt {idx}",
                    ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert dec.task is not None
            await ledger.settle_delivered(
                dec.task.task_id, f"fm_{idx}", f"reply {idx}"
            )
            before = target.read_bytes() if target.is_file() else None
            target.write_text(f"v{idx}\n", encoding="utf-8")
            await ledger.archive_checkpoint(
                thread_key="web:prune",
                task_id=dec.task.task_id,
                entries=[
                    JournalEntry(
                        path=str(target),
                        before=before,
                        after_hash="hash",
                    )
                ],
                keep=3,
            )
        anchors = await list_checkpoints(ledger, "web:prune", limit=20)
        assert len(anchors) == 3
    finally:
        await storage.close()


class _DispatchCoderProvider:
    def __init__(self, target: Path) -> None:
        self.target = target
        self.calls = 0

    async def complete(
        self, request: Any, *, attempt: int, cancel: Any
    ) -> ModelResponse:
        del request, attempt, cancel
        self.calls += 1
        if self.calls % 2 == 1:
            return _tool_turn(
                f"dc_{self.calls}",
                "write",
                {"path": str(self.target), "content": "v1\n"},
            )
        return ModelResponse(
            content="coder done", finish_reason=FinishReason.STOP
        )


async def test_rewind_both_with_dispatch_child_sessions(tmp_path: Path) -> None:
    from nika.contracts import (
        IngressEnvelope,
        ReplyKind,
        ReplyTarget,
        TaskKind,
    )
    from nika.storage.ledger_records import ChildTaskSpec

    a = tmp_path / "ws" / "a.py"
    env = _RewindEnv(
        tmp_path,
        [
            "main turn 1",
            _edit_call("m2", a, "v1", "v2"),
            "main turn 2",
            "main turn 3",
        ],
    )
    coder_provider = _DispatchCoderProvider(a)
    target_reply = ReplyTarget(ReplyKind.WEB_ONLY)
    env.sched._deps.provider_resolver = lambda role: (
        coder_provider if role == "coder" else env.provider
    )
    packs = dict(env.sched._deps.packs)
    packs[SpecialistId.CODER] = SpecialistPack(
        specialist=SpecialistId.CODER,
        tools=frozenset({"write", "edit"}),
        skills=(),
        loop_config=LoopConfig(system_prompt="coder"),
    )
    env.sched._deps.packs = packs
    try:
        dec = await env.ledger.accept_ingress(
            IngressEnvelope("ev_d1", "web", "web:rw", "turn 1", target_reply)
        )
        assert dec.task is not None
        t1 = dec.task.task_id
        child = await env.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=t1,
                origin_event_id="ev_d1",
                origin_call_id="call_dc1",
                thread_key="web:rw",
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.CODER,
                depth=1,
                prompt="write v1",
            )
        )
        env.sched._runs.ensure_task(child)
        await env.sched.drain()
        env.sched._runs.ensure_task(dec.task)
        await env.sched.drain()
        await env.turn(2)
        assert a.read_text(encoding="utf-8") == "v2\n"

        res = await rewind(
            env.ledger, env.store, thread_key="web:rw", anchor_task_id=t1
        )
        assert str(a) in res.restored
        assert a.read_text(encoding="utf-8") == "v1\n"
        tids = {
            t.task_id for t in await env.ledger.list_tasks_for_thread("web:rw")
        }
        assert tids == {t1, child.task_id}
        await env.turn(3)
        assert len(await env.ledger.list_tasks_for_thread("web:rw")) == 3
    finally:
        await env.close()


async def test_rewind_backup_restore_recovers_code_chat_and_fts(
    tmp_path: Path,
) -> None:
    from nika.runtime import rewind_ops as rw_mod

    assert pytest is not None and rw_mod is not None
    a = tmp_path / "ws" / "a.py"
    env = _RewindEnv(
        tmp_path,
        [
            _write_call("c1", a, "v1\n"),
            "turn 1 done",
            _edit_call("c2", a, "v1", "v2"),
            "unique_zebra_reply_token",
        ],
    )
    try:
        t1 = await env.turn(1)
        t2 = await env.turn(2)
        await env.ledger.index_search_backlog(max_rows=500)
        hits_before, _ = await env.ledger.search_messages(
            "unique_zebra_reply_token", thread_key="web:rw"
        )
        assert hits_before

        res = await rewind(
            env.ledger, env.store, thread_key="web:rw", anchor_task_id=t1
        )
        assert res.backup_id
        assert a.read_text(encoding="utf-8") == "v1\n"
        hits_cut, _ = await env.ledger.search_messages(
            "unique_zebra_reply_token", thread_key="web:rw"
        )
        assert not hits_cut

        restored = await rw_mod.restore_backup(
            env.ledger,
            env.store,
            thread_key="web:rw",
            backup_id=res.backup_id,
        )
        assert restored.backup_id == res.backup_id
        assert a.read_text(encoding="utf-8") == "v2\n"
        tasks = await env.ledger.list_tasks_for_thread("web:rw")
        tids = [t.task_id for t in tasks]
        assert tids == [t1, t2]
        thread = await env.ledger.get_thread("web:rw")
        assert thread is not None and thread.last_task_id == t2
        hits_after, _ = await env.ledger.search_messages(
            "unique_zebra_reply_token", thread_key="web:rw"
        )
        assert hits_after
        listed = await rw_mod.handle_rewind_command(
            "/rewind", ledger=env.ledger, thread_key="web:rw"
        )
        assert "任务锚点" in listed and "备份锚点" in listed
        await env.turn(3)
        assert len(await env.ledger.list_tasks_for_thread("web:rw")) == 3
        undo_msg = await rw_mod.handle_rewind_command(
            "/rewind undo", ledger=env.ledger, thread_key="web:rw"
        )
        assert "已恢复备份" in undo_msg
        assert len(await env.ledger.list_tasks_for_thread("web:rw")) == 3
    finally:
        await env.close()


async def test_rewind_rejects_when_dispatch_child_is_running(
    tmp_path: Path,
) -> None:
    from nika.contracts import TaskKind
    from nika.runtime.rewind_ops import RewindBusyError
    from nika.storage.ledger_records import ChildTaskSpec

    a = tmp_path / "ws" / "a.py"
    env = _RewindEnv(
        tmp_path,
        [
            _write_call("c1", a, "v1\n"), "t1",
            _edit_call("c2", a, "v1", "v2"), "t2",
        ],
    )
    try:
        t1 = await env.turn(1)
        await env.turn(2)
        child = await env.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=t1,
                origin_event_id="ev_rw_1",
                origin_call_id="call_busy",
                thread_key="web:rw",
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.CODER,
                depth=1,
                prompt="async child",
                async_wait=True,
            )
        )
        await env.ledger.mark_task_running(child.task_id)
        with pytest.raises(RewindBusyError):
            await rewind(
                env.ledger, env.store, thread_key="web:rw", anchor_task_id=t1
            )
        assert a.read_text(encoding="utf-8") == "v2\n"
        assert await env.ledger.get_task(child.task_id) is not None
    finally:
        await env.close()


async def test_rewind_both_invalid_chat_boundary_leaves_files_untouched(
    tmp_path: Path,
) -> None:
    from nika.runtime.rewind_ops import RewindError

    a = tmp_path / "ws" / "a.py"
    env = _RewindEnv(
        tmp_path,
        [
            _write_call("c1", a, "v1\n"), "t1",
            _edit_call("c2", a, "v1", "v2"), "t2",
        ],
    )
    try:
        t1 = await env.turn(1)
        await env.turn(2)
        await env.ledger._run_write(
            lambda conn: conn.execute(
                "DELETE FROM tasks WHERE task_id = ?", (t1,)
            )
        )
        with pytest.raises(RewindError):
            await rewind(
                env.ledger, env.store, thread_key="web:rw", anchor_task_id=t1
            )
        assert a.read_text(encoding="utf-8") == "v2\n"
    finally:
        await env.close()


async def test_rewind_both_rolls_back_files_when_db_commit_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nika.runtime import rewind_ops as rw_mod

    a = tmp_path / "ws" / "a.py"
    env = _RewindEnv(
        tmp_path,
        [
            _write_call("c1", a, "v1\n"), "t1",
            _edit_call("c2", a, "v1", "v2"), "t2",
        ],
    )
    try:
        t1 = await env.turn(1)
        await env.turn(2)

        def _boom(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("simulated db failure")

        monkeypatch.setattr(rw_mod, "_delete_removed_tasks", _boom)
        with pytest.raises(RuntimeError, match="simulated db failure"):
            await rewind(
                env.ledger, env.store, thread_key="web:rw", anchor_task_id=t1
            )
        assert a.read_text(encoding="utf-8") == "v2\n"
        assert len(await env.ledger.list_tasks_for_thread("web:rw")) == 2
    finally:
        await env.close()


async def test_rewind_backups_pruned_to_twenty_per_thread(
    tmp_path: Path,
) -> None:
    from nextloop import utc_now

    from nika.runtime.rewind_restore import (
        list_rewind_backups,
        prune_rewind_backups,
    )

    storage = build_ledger_store(tmp_path / "bk_prune.db")
    ledger = storage.ledger
    try:
        await ledger.ensure_thread("web:bk", "web")

        def _seed(conn: sqlite3.Connection) -> None:
            for i in range(25):
                conn.execute(
                    "INSERT INTO rewind_backups(backup_id, thread_key, "
                    "anchor_task_id, snapshot_json, created_at) "
                    "VALUES (?, 'web:bk', 't1', '{\"mode\":\"both\"}', ?)",
                    (f"bk_{i:02d}", utc_now()),
                )
            prune_rewind_backups(conn, "web:bk")

        await ledger._run_write(_seed)
        backups = await list_rewind_backups(ledger, "web:bk", limit=50)
        assert len(backups) == 20
        assert backups[0].backup_id == "bk_24"
        assert backups[-1].backup_id == "bk_05"
    finally:
        await storage.close()

async def test_rewind_undo_after_checkpoint_pruning_preserves_blobs(
    tmp_path: Path,
) -> None:
    from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
    from nika.core.write_journal import JournalEntry
    from nika.runtime import rewind_ops as rw_mod

    a = tmp_path / "ws" / "a.py"
    env = _RewindEnv(
        tmp_path,
        [
            _write_call("c1", a, "v1\n"),
            "turn 1 done",
            _edit_call("c2", a, "v1", "v2"),
            "turn 2 done",
        ],
    )
    try:
        t1 = await env.turn(1)
        await env.turn(2)
        res = await rewind(
            env.ledger,
            env.store,
            thread_key="web:rw",
            anchor_task_id=t1,
            mode="code",
        )
        assert res.backup_id
        assert a.read_text(encoding="utf-8") == "v1\n"

        # Archive 55 newer checkpoints so default keep=50 pruning evicts the
        # pre-rewind blob ("v2\n") from checkpoint_entries.before_hash.
        prev = b"v1\n"
        for i in range(55):
            cur = f"iter-{i}\n".encode()
            dec = await env.ledger.accept_ingress(
                IngressEnvelope(
                    f"ev_fill_{i}",
                    "web",
                    "web:rw",
                    f"fill {i}",
                    ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert dec.task is not None
            await env.ledger.settle_delivered(
                dec.task.task_id, f"fm_fill_{i}", "ok"
            )
            await env.ledger.archive_checkpoint(
                thread_key="web:rw",
                task_id=dec.task.task_id,
                entries=[
                    JournalEntry(path=str(a), before=prev, after_hash="h")
                ],
            )
            prev = cur

        kept = await list_checkpoints(env.ledger, "web:rw", limit=100)
        assert len(kept) == 50
        assert all(c.task_id != t1 for c in kept)
        restored = await rw_mod.restore_backup(
            env.ledger,
            env.store,
            thread_key="web:rw",
            backup_id=res.backup_id,
        )
        assert str(a) in restored.restored
        assert a.read_text(encoding="utf-8") == "v2\n"
    finally:
        await env.close()


async def test_rewind_undo_missing_blob_aborts_instead_of_deleting(
    tmp_path: Path,
) -> None:
    import hashlib

    from nika.runtime import rewind_ops as rw_mod
    from nika.runtime.rewind_restore import RewindBackupError

    a = tmp_path / "ws" / "a.py"
    env = _RewindEnv(
        tmp_path,
        [
            _write_call("c1", a, "v1\n"),
            "turn 1 done",
            _edit_call("c2", a, "v1", "v2"),
            "turn 2 done",
        ],
    )
    try:
        t1 = await env.turn(1)
        await env.turn(2)
        res = await rewind(
            env.ledger,
            env.store,
            thread_key="web:rw",
            anchor_task_id=t1,
            mode="code",
        )
        assert res.backup_id
        sha_v2 = hashlib.sha256(b"v2\n").hexdigest()

        def _drop_blob(conn: sqlite3.Connection) -> None:
            conn.execute(
                "DELETE FROM checkpoint_blobs WHERE sha256 = ?", (sha_v2,)
            )

        await env.ledger._run_write(_drop_blob)
        with pytest.raises(RewindBackupError):
            await rw_mod.restore_backup(
                env.ledger,
                env.store,
                thread_key="web:rw",
                backup_id=res.backup_id,
            )
        assert a.read_text(encoding="utf-8") == "v1\n"
    finally:
        await env.close()


async def test_rewind_truncates_session_meta_and_invalidates_caches(
    tmp_path: Path,
) -> None:
    from nika.runtime import rewind_ops as rw_mod
    from nika.runtime.history_view import HISTORY_CACHE

    a = tmp_path / "ws" / "a.py"
    env = _RewindEnv(
        tmp_path,
        [
            _write_call("c1", a, "v1\n"),
            "turn 1 done",
            _edit_call("c2", a, "v1", "v2"),
            "turn 2 done",
        ],
    )
    try:
        t1 = await env.turn(1)
        await env.turn(2)
        task1 = await env.ledger.get_task(t1)
        assert task1 is not None
        sid = task1.session_id
        HISTORY_CACHE.put(t1, "ts", [])
        env.sched._prefixes._cache[(sid, "main")] = ((), "frozen")
        env.sched._live_prefix_sessions.add(sid)

        before_seq = int(
            env.ledger._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM session_events "
                "WHERE session_id = ?",
                (sid,),
            ).fetchone()[0]
        )
        reply = await rw_mod.handle_rewind_command(
            "/rewind 2 both",
            ledger=env.ledger,
            thread_key="web:rw",
            store=env.store,
            scheduler=env.sched,
        )
        assert "已回退" in reply
        kept_max = int(
            env.ledger._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM session_events "
                "WHERE session_id = ?",
                (sid,),
            ).fetchone()[0]
        )
        assert 0 < kept_max < before_seq
        meta = env.ledger._conn.execute(
            "SELECT summary_json FROM session_meta WHERE session_id = ?",
            (sid,),
        ).fetchone()
        assert meta is not None
        summary = json.loads(str(meta[0]))
        assert int(summary["last_seq"]) == kept_max
        assert len(summary["accepted_inputs"]) == 1
        assert HISTORY_CACHE.get(t1, "ts") is None
        assert (sid, "main") not in env.sched._prefixes._cache
    finally:
        await env.close()


async def test_rewind_skips_missing_workspace_root_without_recreating_it(
    tmp_path: Path,
) -> None:
    import shutil

    a = tmp_path / "ws" / "a.py"
    env = _RewindEnv(
        tmp_path,
        [
            _write_call("c1", a, "v1\n"),
            "turn 1 done",
            _edit_call("c2", a, "v1", "v2"),
            "turn 2 done",
            _edit_call("c3", a, "v2", "v3"),
            "turn 3 done",
            _edit_call("c4", a, "v3", "v4"),
            "turn 4 done",
        ],
    )
    try:
        await env.ledger.set_thread_workspace("web:rw", str(env.ws))
        await env.turn(1)
        t2 = await env.turn(2)
        t3 = await env.turn(3)
        await env.turn(4)
        await rewind(
            env.ledger,
            env.store,
            thread_key="web:rw",
            anchor_task_id=t2,
            mode="code",
        )
        await rewind(
            env.ledger,
            env.store,
            thread_key="web:rw",
            anchor_task_id=t3,
            mode="code",
        )
        shutil.rmtree(env.ws)
        res = await rewind(
            env.ledger,
            env.store,
            thread_key="web:rw",
            anchor_task_id=t2,
            mode="code",
        )
        assert not env.ws.exists()
        assert any("workspace missing" in p for p in res.conflicts)
    finally:
        await env.close()


async def test_rewind_rotates_epoch_and_invalidates_turn_projections(
    tmp_path: Path,
) -> None:
    from nika.runtime import rewind_ops as rw_mod

    a = tmp_path / "ws" / "a.py"
    env = _RewindEnv(
        tmp_path,
        [
            _write_call("c1", a, "v1\n"),
            "turn 1 done",
            _edit_call("c2", a, "v1", "v2"),
            "turn 2 done",
        ],
    )
    try:
        await env.turn(1)
        t2 = await env.turn(2)
        await env.ledger.drain_projection_tasks()
        th_before = await env.ledger.get_thread("web:rw")
        assert th_before is not None
        assert env.ledger._conn.execute(
            "SELECT 1 FROM turn_projections WHERE task_id = ?", (t2,)
        ).fetchone()

        reply = await rw_mod.handle_rewind_command(
            "/rewind 2 chat",
            ledger=env.ledger,
            thread_key="web:rw",
            store=env.store,
            scheduler=env.sched,
        )
        assert "已回退" in reply
        th_after = await env.ledger.get_thread("web:rw")
        assert th_after is not None
        assert th_after.epoch != th_before.epoch
        assert env.ledger._conn.execute(
            "SELECT 1 FROM turn_projections WHERE thread_key = 'web:rw' AND last_seq > ?",
            (th_after.last_output_seq,),
        ).fetchone() is None
    finally:
        await env.close()
