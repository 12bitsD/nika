"""End-to-end contract tests for session/global message search (Issue #25)."""

from __future__ import annotations

import asyncio
import random
import sqlite3
import string
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    CandidateRequest,
    EventType,
    FinishReason,
    ModelResponse,
    NewEvent,
    SQLiteEventStore,
    SurfaceOp,
)

from nika.contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    TaskKind,
    TaskStatus,
)
from nika.core.attachments import AttachmentStore
from nika.core.tools import NikaToolRuntime
from nika.redaction import redact_secrets
from nika.runtime.delivery import SchedulerDeps
from nika.runtime.fork_ops import fork_thread
from nika.runtime.scheduler import NikaScheduler
from nika.skills.trace_tools import purge_eligible_threads, register_trace_tools
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import SCHEMA_VERSION, ChildTaskSpec
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import (
    STATIC_URI,
    chat_message_payload,
    make_minimal_packs,
    record_session_turn,
    run_web_module,
)


def _tool_call_payload(name: str, arguments: str, call_id: str) -> dict[str, Any]:
    return {"name": name, "arguments": arguments, "call_id": call_id}


def _tool_result_payload(
    call_id: str,
    name: str,
    outcome_text: str,
    message_text: str = "",
    is_error: bool = False,
) -> dict[str, Any]:
    return {
        "call_id": call_id,
        "message": {
            "role": "tool",
            "name": name,
            "content": message_text or outcome_text[:80],
            "tool_call_id": call_id,
            "tool_calls": [],
            "provider_data": {},
        },
        "outcome": {
            "kind": "completed",
            "content": outcome_text,
            "is_error": is_error,
        },
    }


async def _seed_thread_turn(
    ledger: NikaLedger,
    store: SQLiteEventStore,
    *,
    event_id: str,
    thread_key: str,
    prompt: str,
    events: list[tuple[EventType, int, dict[str, Any]]] | None = None,
    source: str = "web",
    turn: int = 1,
    settle: bool = True,
) -> tuple[str, str]:
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=event_id,
            source=source,
            thread_key=thread_key,
            prompt=prompt,
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec.task is not None
    task = dec.task
    if events is not None:
        await record_session_turn(
            store,
            task.session_id,
            turn,
            events,
            input_id=event_id,
            input_content=prompt,
        )
    else:
        epoch, seq, _ = await store.attach_writer(task.session_id, force=True)
        batch = [
            NewEvent(
                EventType.INPUT_ACCEPTED,
                turn,
                0,
                payload={"input_id": event_id, "content": prompt},
            ),
            NewEvent(EventType.TURN_START, turn, 0),
            NewEvent(EventType.STEP_START, turn, 1),
            NewEvent(
                EventType.USER_MESSAGE,
                turn,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "input_id": event_id,
                    **chat_message_payload("user", prompt),
                },
            ),
            NewEvent(EventType.STEP_END, turn, 1, payload={"status": "next_step"}),
            NewEvent(EventType.STEP_START, turn, 2),
            NewEvent(
                EventType.ASSISTANT_MESSAGE,
                turn,
                2,
                surface_op=SurfaceOp.APPEND,
                payload=chat_message_payload("assistant", "ok"),
            ),
            NewEvent(
                EventType.FINAL_MESSAGE,
                turn,
                2,
                payload={"final_message_id": f"fm_{event_id}", "content": "ok"},
            ),
            NewEvent(EventType.STEP_END, turn, 2, payload={"status": "finalize"}),
            NewEvent(
                EventType.TURN_END,
                turn,
                2,
                payload={"status": "succeeded", "final_message_id": f"fm_{event_id}"},
            ),
        ]
        await store.append(task.session_id, epoch, seq + 1, batch)
    if settle:
        await ledger.settle_delivered(task.task_id, f"fm_{event_id}", "ok")
    return task.task_id, task.session_id


async def test_fts_cjk_unigram_bigram_and_mixed_phrase_hit(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cjk.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    try:
        tk = "web:cjk"
        text = (
            "我们准备在数据库迁移前修复全文搜索的分词缺陷，避免半夜上线炸库。\n"
            "修复sqlite3.OperationalError报错与SearchTraceFTS召回"
        )
        tid, _sid = await _seed_thread_turn(ledger, store, event_id="ev_cjk", thread_key=tk, prompt=text)
        await ledger.index_search_backlog()
        for q in ("分词", "炸库", "数据库", "半夜上线", "Operational", "operationalerror", "SearchTrace"):
            hits, _ = await ledger.search_messages(q)
            assert len(hits) == 1, (q, hits)
            assert hits[0].thread_key == tk and hits[0].task_id == tid
        for q in ("词", "库", "分"):
            scoped, _ = await ledger.search_messages(q, thread_key=tk)
            assert len(scoped) == 1, (q, scoped)
            global_hits, _ = await ledger.search_messages(q)
            assert len(global_hits) == 1, (q, global_hits)
    finally:
        store.close()
        await ledger.close()


async def test_fts_candidate_recall_has_zero_false_positives(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "fpr.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    try:
        await _seed_thread_turn(
            ledger,
            store,
            event_id="ev_fpr",
            thread_key="web:fpr",
            prompt="数据库库迁移 abcbcd 测试样本",
        )
        await ledger.index_search_backlog()
        for q in ("数据库迁", "abcd"):
            hits, _ = await ledger.search_messages(q)
            assert hits == [], (q, hits)
            scoped, _ = await ledger.search_messages(q, thread_key="web:fpr")
            assert scoped == []
        hits_like, _ = await ledger.search_messages("100%")
        assert hits_like == []
        under, _ = await ledger.search_messages("测试_样本")
        assert under == []
    finally:
        store.close()
        await ledger.close()


async def test_fts_query_fuzz_never_raises_500(tmp_path: Path) -> None:
    rng = random.Random(2501)
    db_path = tmp_path / "fuzz.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    auth = SingleUserAuth.from_plaintext("search-pass-1")
    app = create_http_app(HttpDaemonDeps(feishu_adapter=None, ledger=ledger, auth=auth))  # type: ignore[arg-type]
    login = await auth.login_async("127.0.0.1", "search-pass-1")
    cookies = {"nika_session": login.token}
    try:
        await _seed_thread_turn(
            ledger,
            store,
            event_id="ev_fuzz",
            thread_key="web:fuzz",
            prompt='alpha OR beta "quoted" sk_test:123 数据库 🔥 hello',
        )
        await ledger.index_search_backlog()
        payloads = [
            "\x00",
            "hello\x00world",
            "a" * 100000,
            "\x1a",
            "\u200b",
            "---",
            "()",
            "NEAR",
            "OR",
            "AND",
            "NOT",
            "*",
            "^",
            "sk_test:123",
            '"unterminated',
            "' OR 1=1--",
            "🔥🔥🔥",
            "   \t\n  ",
            "%_%\\",
        ]
        alphabet = string.printable + "\x00\x01\x1b数据库分词🔥"
        for _ in range(220):
            payloads.append("".join(rng.choice(alphabet) for _ in range(rng.randint(0, 32))))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", cookies=cookies
        ) as client:
            hits_100k, _ = await ledger.search_messages("a" * 100000)
            assert isinstance(hits_100k, list)
            for q in payloads:
                hits, _ = await ledger.search_messages(q)
                assert isinstance(hits, list)
                http_q = q[:4000]
                r = await client.get("/api/search", params={"q": http_q})
                assert r.status_code == 200, (q, r.status_code, r.text)
                body = r.json()
                assert isinstance(body["hits"], list)
                scoped = await client.get(
                    "/api/search",
                    params={"q": http_q, "thread_key": "web:fuzz"},
                )
                assert scoped.status_code == 200
    finally:
        store.close()
        await ledger.close()


async def test_fts_index_and_api_never_persist_plaintext_secrets(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "secrets.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    auth = SingleUserAuth.from_plaintext("search-pass-1")
    app = create_http_app(HttpDaemonDeps(feishu_adapter=None, ledger=ledger, auth=auth))  # type: ignore[arg-type]
    login = await auth.login_async("127.0.0.1", "search-pass-1")
    cookies = {"nika_session": login.token}
    rsa_body = "MIIEowIBAAKCAQEA7f8s9dSecretKeyMaterial1234567890abcdef"
    ssh_body = "b3BlbnNzaC1rZXktdjEAAAAA" * 4
    sk_val = "sk-" + "proj-abcdef1234567890xyz"
    live_val = "sk_live:" + "abcd1234efgh5678"
    tok_val = "tok_live_" + "supersecret998877"
    jwt_val = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        + "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJVadQssw5c"
    )
    secrets = [
        rsa_body,
        ssh_body,
        sk_val,
        live_val,
        tok_val,
        jwt_val,
        "hunter2secret",
        "abcd1234efgh5678",
        "jsonsecretvalue12345",
        "Str0ng!Pass#99",
        "myS3cr3t!Value",
        "supersecretkeyvalueonly",
        "redisSecretPass99",
        "ApiKey 1234567890abcdef",
        "CustomToken abcdef1234567890",
        "abcdefghij1234567890",
    ]
    text = "\n".join(
        [
            "请检查配置：",
            "-----BEGIN " + "RSA PRIVATE KEY-----",
            rsa_body,
            "-----END " + "RSA PRIVATE KEY-----",
            "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
            ssh_body,
            "",
            f"OPENAI_API_KEY={sk_val}",
            f"STRIPE_KEY={live_val}",
            f"Bearer {jwt_val}",
            f"export EXAMPLE_SERVICE_TOKEN={tok_val}",
            '{"token": "jsonsecretvalue12345"}',
            "x-api-key: abcd1234efgh5678",
            "postgres://admin:hunter2secret@db.internal:5432/prod",
            f"raw jwt {jwt_val}",
            "PASSWORD=Str0ng!Pass#99",
            "client_secret: myS3cr3t!Value",
            "x-api-key: supersecretkeyvalueonly",
            "redis://:redisSecretPass99@localhost:6379/0",
            '{"Authorization": "ApiKey 1234567890abcdef"}',
            "curl -H 'Authorization: CustomToken abcdef1234567890' https://x",
            "-----BEGIN " + "PRIVATE KEY-----",
            "abcdefghij1234567890",
        ]
    )
    try:
        await _seed_thread_turn(ledger, store, event_id="ev_sec", thread_key="web:sec", prompt=text)
        await ledger.index_search_backlog()
        raw_rows = ledger._conn.execute("SELECT content FROM search_docs").fetchall()
        assert raw_rows
        for row in raw_rows:
            for sec in secrets + ["jsonsecretvalue12345", "PRIVATE KEY"]:
                assert sec not in str(row[0]), (sec, row[0])
        # Every search_docs / search_fts shadow table page must be secret-free.
        tables = [
            r[0]
            for r in ledger._conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name LIKE 'search_%'"
            ).fetchall()
        ]
        assert "search_docs" in tables and "search_fts_data" in tables
        ledger._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        raw_db = db_path.read_bytes()
        page_size = int(
            ledger._conn.execute("PRAGMA page_size").fetchone()[0]
        )
        for tbl in tables:
            dump = repr(
                ledger._conn.execute(f"SELECT * FROM {tbl}").fetchall()
            )
            pgnos = [
                int(r[0])
                for r in ledger._conn.execute(
                    "SELECT pageno FROM dbstat WHERE name = ?", (tbl,)
                ).fetchall()
            ]
            page_bytes = b"".join(
                raw_db[(pg - 1) * page_size : pg * page_size] for pg in pgnos
            )
            for sec in secrets:
                assert sec not in dump, (tbl, sec)
                assert sec.encode() not in page_bytes, (tbl, sec)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", cookies=cookies
        ) as client:
            for sec in (rsa_body[:24], sk_val, tok_val, "supersecret998877", "hunter2secret"):
                r = await client.get("/api/search", params={"q": sec})
                assert r.status_code == 200
                assert r.json()["hits"] == []
            r2 = await client.get("/api/search", params={"q": "请检查配置"})
            assert len(r2.json()["hits"]) == 1
            assert "[REDACTED]" in r2.json()["hits"][0]["snippet"]
    finally:
        store.close()
        await ledger.close()


def test_fts_redaction_does_not_mangle_normal_code() -> None:
    samples = [
        "def get_token(user_id): return session.token",
        "token = request.args.get('token')",
        "const password = input.value;",
        "API_KEY_NAME = 'OPENAI_API_KEY'",
        "tokenizer = AutoTokenizer.from_pretrained('bert-base-chinese')",
        "token_count = 128",
        "max_tokens=8192",
        'headers["Authorization"] = build_auth_header()',
        "auth_token = generate_access_token()",
        "if secret is None: raise ValueError('missing secret')",
    ]
    for code in samples:
        assert redact_secrets(code) == code, code


async def test_fts_snippet_strips_ansi_bounds_chars_and_escapes_html(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "snip.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    try:
        text = (
            "前面有一大段中文" * 30
            + '<img src=x onerror=alert(1)>和\x1b[31m红色报错\x1b[0m'
            + "A" * 300
            + "needle_in_long_token"
            + "B" * 300
        )
        await _seed_thread_turn(ledger, store, event_id="ev_snip", thread_key="web:snip", prompt=text)
        await ledger.index_search_backlog()
        for q in ("onerror", "needle_in_long_token"):
            hits, _ = await ledger.search_messages(q)
            assert len(hits) == 1
            h = hits[0]
            assert len(h.snippet) <= 240
            assert "\x1b" not in h.snippet and "\x00" not in h.snippet
            assert "<mark>" not in h.snippet and "<script" not in h.snippet
            assert h.snippet[h.hl_start : h.hl_end].lower() == q.lower()
    finally:
        store.close()
        await ledger.close()


async def test_fts_tool_calls_outputs_truncation_and_compaction(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "tools.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    try:
        long_out = (
            "HEAD_UNIQUE_MARKER\n"
            + "x" * 20000
            + "\nExit Code 1\nPermissionError: /etc/shadow TAIL_UNIQUE_MARKER"
        )
        events = [
            (EventType.USER_MESSAGE, 0, chat_message_payload("user", "检查权限")),
            (
                EventType.TOOL_CALL,
                1,
                _tool_call_payload("bash", '{"command": "cat /etc/shadow"}', "c1"),
            ),
            (
                EventType.TOOL_RESULT,
                1,
                _tool_result_payload(
                    "c1",
                    "bash",
                    long_out,
                    message_text="…[folded stub ev_1]…",
                    is_error=True,
                ),
            ),
            (
                EventType.ASSISTANT_MESSAGE,
                2,
                chat_message_payload("assistant", "读取 /etc/shadow 失败"),
            ),
            (EventType.FINAL_MESSAGE, 2, {"final_message_id": "fm_tools", "content": "读取 /etc/shadow 失败"}),
            (
                EventType.COMPACTION,
                3,
                {"summary": "folded", "epoch": 1},
            ),
        ]
        tid, _ = await _seed_thread_turn(
            ledger, store, event_id="ev_tools", thread_key="web:tools", prompt="检查权限", events=events
        )
        await ledger.index_search_backlog()
        for q in ("/etc/shadow", "PermissionError", "HEAD_UNIQUE_MARKER", "TAIL_UNIQUE_MARKER"):
            hits, _ = await ledger.search_messages(q)
            kinds = {h.kind for h in hits}
            assert "tool_result" in kinds or "tool_call" in kinds or "assistant" in kinds, q
        shadow_hits, _ = await ledger.search_messages("PermissionError")
        assert shadow_hits[0].kind == "tool_result"
        assert shadow_hits[0].truncated is True
        assert shadow_hits[0].task_id == tid and shadow_hits[0].step == 1
        # final/message identical to assistant/message must be deduplicated.
        dup, _ = await ledger.search_messages("读取 /etc/shadow 失败", thread_key="web:tools")
        assert [h.kind for h in dup] == ["assistant"]
    finally:
        store.close()
        await ledger.close()


async def test_fts_framework_injections_and_orphan_sessions_skipped(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "skip.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    try:
        events = [
            (
                EventType.USER_MESSAGE,
                0,
                chat_message_payload(
                    "user",
                    "Available Skills:\n- foo: does foo\n\n真实用户问题 WorkingCtxNeedle",
                ),
            ),
            (
                EventType.USER_MESSAGE,
                0,
                chat_message_payload("user", "[WorkingContext] PureFrameworkNeedle"),
            ),
            (EventType.ASSISTANT_MESSAGE, 1, chat_message_payload("assistant", "")),
        ]
        await _seed_thread_turn(
            ledger, store, event_id="ev_skip", thread_key="web:skip", prompt="真实用户问题", events=events
        )
        # Standalone CLI session with no task row should be skipped without errors.
        await record_session_turn(
            store,
            "sess_orphan",
            1,
            [(EventType.USER_MESSAGE, 0, chat_message_payload("user", "OrphanNeedle"))],
        )
        await ledger.index_search_backlog()
        hits, _ = await ledger.search_messages("WorkingCtxNeedle")
        assert len(hits) == 1 and hits[0].snippet.startswith("真实用户问题")
        assert await ledger.search_messages("PureFrameworkNeedle") == ([], False)
        assert await ledger.search_messages("OrphanNeedle") == ([], False)
        assert await ledger.search_messages("does foo") == ([], False)
    finally:
        store.close()
        await ledger.close()


async def test_fts_failed_cancelled_and_retried_turns_remain_searchable(
    tmp_path: Path,
) -> None:
    class _FlakyProvider:
        def __init__(self) -> None:
            self.calls = 0

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("boom_failed_turn_needle")
            return ModelResponse(
                content="retry_turn_success_needle",
                finish_reason=FinishReason.STOP,
            )

    db_path = tmp_path / "fail.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    provider = _FlakyProvider()
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=provider,
            runtime=NikaToolRuntime(),
            packs=make_minimal_packs(),
            feishu_transport=None,  # type: ignore[arg-type]
        )
    )
    try:
        t1 = await sched.ingest(
            IngressEnvelope(
                event_id="web:fail_1",
                source="web",
                thread_key="web:fail",
                prompt="first_attempt_user_needle",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        rec1 = await ledger.get_task(t1)
        assert rec1 is not None and rec1.status == TaskStatus.FAILED
        res = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.RETRY,
                thread_key="web:fail",
                source="web",
            )
        )
        assert res["ok"] is True
        await sched.drain()
        await ledger.index_search_backlog()
        hits, _ = await ledger.search_messages("first_attempt_user_needle")
        assert {h.task_id for h in hits} == {t1, str(res.get("task_id") or "")} or t1 in {
            h.task_id for h in hits
        }
        assert any(h.task_id == t1 for h in hits)
        hits2, _ = await ledger.search_messages("retry_turn_success_needle")
        assert len(hits2) >= 1
        assert all(h.task_id != t1 for h in hits2)
    finally:
        await sched.close()
        store.close()
        await ledger.close()


async def test_fts_idempotent_reindex_multi_task_dispatch_and_consult(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "multi.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    try:
        tk = "web:multi"
        t1, sid = await _seed_thread_turn(
            ledger, store, event_id="web:m1", thread_key=tk, prompt="ingress_one_needle", turn=1
        )
        t2, sid2 = await _seed_thread_turn(
            ledger, store, event_id="web:m2", thread_key=tk, prompt="ingress_two_needle", turn=2
        )
        assert sid == sid2
        # Steer inside turn 2 (no matching task row).
        await record_session_turn(
            store,
            sid,
            2,
            [(EventType.USER_MESSAGE, 0, chat_message_payload("user", "steer_mid_turn_needle"))],
            input_id="web:steer_2",
            input_content="steer_mid_turn_needle",
        )
        dispatch = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=t1,
                origin_event_id=t1,
                origin_call_id="op_disp_1",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                prompt="dispatch_child_needle",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                specialist="coder",
                depth=1,
            )
        )
        await ledger.settle_delivered(dispatch.task_id, "fm_d", "done")
        await record_session_turn(
            store,
            dispatch.session_id,
            1,
            [(EventType.USER_MESSAGE, 0, chat_message_payload("user", "dispatch_child_needle"))],
            input_id="op_disp_1",
            input_content="dispatch_child_needle",
        )
        consult = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=t1,
                origin_event_id=t1,
                origin_call_id="op_cons_1",
                thread_key=tk,
                kind=TaskKind.CONSULT,
                prompt="consult_child_needle",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                specialist="eval",
                depth=1,
            )
        )
        await ledger.settle_delivered(consult.task_id, "fm_c", "done")
        await record_session_turn(
            store,
            consult.session_id,
            1,
            [(EventType.USER_MESSAGE, 0, chat_message_payload("user", "consult_child_needle"))],
            input_id=consult.task_id,
            input_content="consult_child_needle",
        )
        for _ in range(3):
            await ledger.index_search_backlog()
        for needle, expected_tid, expected_spec in (
            ("ingress_one_needle", t1, "main"),
            ("ingress_two_needle", t2, "main"),
            ("steer_mid_turn_needle", t2, "main"),
            ("dispatch_child_needle", dispatch.task_id, "coder"),
            ("consult_child_needle", consult.task_id, "eval"),
        ):
            hits, _ = await ledger.search_messages(needle)
            assert len(hits) == 1, (needle, hits)
            assert hits[0].task_id == expected_tid and hits[0].specialist == expected_spec
        total = ledger._conn.execute(
            "SELECT kind, COUNT(*) FROM search_docs GROUP BY kind"
        ).fetchall()
        counts = {str(r[0]): int(r[1]) for r in total}
        assert counts["user"] == 5
    finally:
        store.close()
        await ledger.close()


async def test_fts_purge_and_fork_consistency(tmp_path: Path) -> None:
    db_path = tmp_path / "fork.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    attachments = AttachmentStore(tmp_path / "atts")
    try:
        tk = "web:fork_src"
        t1, sid = await _seed_thread_turn(
            ledger,
            store,
            event_id="web:f1",
            thread_key=tk,
            prompt="before_fork_alpha_needle",
            turn=1,
        )
        t2, _ = await _seed_thread_turn(
            ledger,
            store,
            event_id="web:f2",
            thread_key=tk,
            prompt="before_fork_beta_needle",
            turn=2,
        )
        forked = await fork_thread(
            ledger, store, attachments, thread_key=tk, anchor_task_id=t1
        )
        await _seed_thread_turn(
            ledger,
            store,
            event_id="web:f3",
            thread_key=tk,
            prompt="after_fork_gamma_needle",
            turn=3,
        )
        await ledger.index_search_backlog()
        new_tk = forked.thread_key
        in_fork, _ = await ledger.search_messages("before_fork_alpha_needle", thread_key=new_tk)
        assert len(in_fork) == 1 and in_fork[0].task_id != t1
        assert in_fork[0].session_id != sid
        leaked, _ = await ledger.search_messages("before_fork_beta_needle", thread_key=new_tk)
        assert leaked == []
        leaked2, _ = await ledger.search_messages("after_fork_gamma_needle", thread_key=new_tk)
        assert leaked2 == []
        # Purge original thread; forked copy stays searchable.
        await ledger.archive_thread(tk)
        await ledger.mark_thread_dreamed(tk)
        await ledger.mark_thread_exported(tk)
        purged = await purge_eligible_threads(ledger, store, attachments, retention_days=30)
        assert purged == [tk]
        assert await ledger.search_messages("before_fork_alpha_needle", thread_key=tk) == ([], False)
        fts_left = ledger._conn.execute(
            "SELECT COUNT(*) FROM search_fts WHERE search_fts MATCH '\"before_fork_alpha_needle\"'"
        ).fetchone()[0]
        assert int(fts_left) == 1
        still, _ = await ledger.search_messages("before_fork_alpha_needle", thread_key=new_tk)
        assert len(still) == 1
    finally:
        store.close()
        await ledger.close()


async def test_fts_search_api_auth_filters_and_bounds(tmp_path: Path) -> None:
    db_path = tmp_path / "api.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    unauth_app = create_http_app(HttpDaemonDeps(feishu_adapter=None, ledger=ledger))  # type: ignore[arg-type]
    auth = SingleUserAuth.from_plaintext("search-pass-1")
    app = create_http_app(HttpDaemonDeps(feishu_adapter=None, ledger=ledger, auth=auth))  # type: ignore[arg-type]
    login = await auth.login_async("127.0.0.1", "search-pass-1")
    cookies = {"nika_session": login.token}
    try:
        for i in range(60):
            await _seed_thread_turn(
                ledger,
                store,
                event_id=f"feishu:om_{i}",
                thread_key="feishu:dm:oc_1",
                prompt=f"CaseSensitive_Item_{i}x commonword",
                source="feishu_dm",
                turn=1,
            )
        await ledger.index_search_backlog()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=unauth_app), base_url="http://test"
        ) as c0:
            assert (await c0.get("/api/search?q=commonword")).status_code == 503
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", cookies=cookies
        ) as client:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as anon:
                assert (
                    await anon.get("/api/search?q=commonword")
                ).status_code == 401
            r = await client.get(
                "/api/search", params={"q": "commonword", "limit": "99999"}
            )
            assert r.status_code == 200 and len(r.json()["hits"]) == 50
            first_page = r.json()["hits"]
            cursor = first_page[-1]["doc_id"]
            r2 = await client.get(
                "/api/search",
                params={"q": "commonword", "before_doc_id": str(cursor), "limit": "20"},
            )
            second_page = r2.json()["hits"]
            assert len(second_page) == 10
            assert all(h["doc_id"] < cursor for h in second_page)
            scoped = await client.get(
                "/api/search",
                params={"q": "commonword", "thread_key": "feishu:dm:oc_1", "limit": "99999"},
            )
            assert len(scoped.json()["hits"]) == 60
            assert scoped.json()["partial"] is False
            # match_case & kind & source & time filters
            mc = await client.get(
                "/api/search",
                params={"q": "casesensitive_item", "match_case": "1", "source": "feishu", "kind": "user"},
            )
            assert mc.json()["hits"] == []
            mc2 = await client.get(
                "/api/search",
                params={"q": "CaseSensitive_Item_5x", "match_case": "true", "from": "2000-01-01T00:00:00Z"},
            )
            assert len(mc2.json()["hits"]) == 1
            assert mc2.json()["hits"][0]["thread_title"]
            bad = await client.get(
                "/api/search", params={"q": "abc", "kind": "bogus"}
            )
            assert bad.status_code == 400
            bad_time = await client.get(
                "/api/search", params={"q": "abc", "from": "not-a-date"}
            )
            assert bad_time.status_code == 400
            missing = await client.get(
                "/api/search", params={"q": "abc", "thread_key": "web:missing"}
            )
            assert missing.status_code == 200 and missing.json()["hits"] == []
            sqli = await client.get(
                "/api/search", params={"q": "' OR 1=1--", "specialist": "main"}
            )
            assert sqli.status_code == 200 and sqli.json()["hits"] == []
    finally:
        store.close()
        await ledger.close()


async def test_fts_perf_and_search_does_not_hold_global_write_lock(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "perf.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    try:
        tid, sid = await _seed_thread_turn(
            ledger, store, event_id="web:p0", thread_key="web:perf", prompt="seed"
        )
        del tid
        epoch, seq, _ = await store.attach_writer(sid, force=True)
        events = [
            NewEvent(
                EventType.TOOL_RESULT,
                1,
                1,
                payload=_tool_result_payload(
                    f"c{i}",
                    "bash",
                    f"row {i} OperationalError database timeout payload 数据库加密方案 {i % 17}",
                ),
            )
            for i in range(3000)
        ]
        await store.append(sid, epoch, seq + 1, events)
        while await ledger.index_search_backlog(max_rows=500):
            pass
        # Hold the ledger write lock from the ledger thread while searching.
        def _enter() -> None:
            ledger._lock.acquire()

        await ledger._submit(_enter)
        try:
            t0 = time.perf_counter()
            hits, _ = await ledger.search_messages("OperationalError", thread_key="web:perf")
            scoped_ms = (time.perf_counter() - t0) * 1000
            assert hits and scoped_ms < 100
            t1 = time.perf_counter()
            ghits, _ = await ledger.search_messages("数据库加密方案")
            global_ms = (time.perf_counter() - t1) * 1000
            assert ghits and global_ms < 100
        finally:
            ledger._lock.release()
            await asyncio.sleep(0)
        # Scoped p50 over 30 runs
        times = []
        for _ in range(30):
            ts = time.perf_counter()
            await ledger.search_messages("timeout payload", thread_key="web:perf")
            times.append((time.perf_counter() - ts) * 1000)
        times.sort()
        assert times[len(times) // 2] < 20
    finally:
        store.close()
        await ledger.close()


async def test_schema_v12_migration_drops_legacy_fts_without_sync_backfill(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "v11.db"
    seed = NikaLedger(db_path)
    await seed.close()
    raw = sqlite3.connect(str(db_path))
    raw.executescript(
        """
        DROP TRIGGER IF EXISTS search_docs_ai;
        DROP TRIGGER IF EXISTS search_docs_ad;
        DROP TABLE IF EXISTS search_fts;
        DROP TABLE IF EXISTS search_docs;
        DROP TABLE IF EXISTS search_index_state;
        CREATE VIRTUAL TABLE trace_search_fts USING fts5(content);
        INSERT INTO trace_search_fts(content) VALUES ('legacy_plaintext_secret_needle');
        PRAGMA user_version = 11;
        """
    )
    raw.close()
    t0 = time.perf_counter()
    ledger = NikaLedger(db_path)
    migrate_ms = (time.perf_counter() - t0) * 1000
    try:
        assert migrate_ms < 200
        ver = ledger._conn.execute("PRAGMA user_version").fetchone()[0]
        assert int(ver) == SCHEMA_VERSION >= 20
        old = ledger._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='trace_search_fts'"
        ).fetchone()
        assert old is None
        count = ledger._conn.execute("SELECT COUNT(*) FROM search_docs").fetchone()[0]
        assert int(count) == 0
    finally:
        await ledger.close()


async def test_search_trace_tool_uses_redacted_message_index(tmp_path: Path) -> None:
    db_path = tmp_path / "tool.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    runtime = NikaToolRuntime()
    register_trace_tools(runtime, ledger)
    try:
        await _seed_thread_turn(
            ledger,
            store,
            event_id="web:t1",
            thread_key="web:tool_card",
            prompt="quantum_trace_needle",
        )
        res = await runtime.invoke_direct(
            "search_trace", {"query": "quantum_trace_needle", "source": "web"}
        )
        assert not res.is_error
        assert "web:tool_card" in res.content and "quantum_trace_needle" in res.content
    finally:
        store.close()
        await ledger.close()


def test_frontend_find_shortcut_respects_ime_and_palette_has_search_mode() -> None:
    out = run_web_module(
        f"import {{ isFindShortcut, isImeComposing }} from '{STATIC_URI}controls.js';\n"
        f"import {{ CommandPalette }} from '{STATIC_URI}palette.js';\n"
        f"import {{ buildSearchPaletteItems }} from '{STATIC_URI}palette_items.js';\n"
        "const ime = isImeComposing({ isComposing: true }) && isImeComposing({ keyCode: 229 });\n"
        "const fKey = isFindShortcut({ metaKey: true, key: 'f' }) && !isFindShortcut({ key: 'f' });\n"
        "const items = buildSearchPaletteItems([{ specialist: 'coder', kind: 'tool_result', thread_key: 'web:1', snippet: 'err <img src=x onerror=alert(1)> ok', hl_start: 4, hl_end: 9, occurred_at: '2026-12-01T10:00:00Z' }], 'err', () => {});\n"
        "process.stdout.write(JSON.stringify({ ime, fKey, label: items[0].label, ph: CommandPalette.name }));"
    )
    assert out["ime"] is True and out["fKey"] is True
    assert "coder" in out["label"] and "工具输出" in out["label"]


def test_frontend_palette_discards_stale_global_search_responses() -> None:
    out = run_web_module(
        f"import {{ CommandPalette }} from '{STATIC_URI}palette.js';\n"
        "const resolvers = {};\n"
        "const pal = new CommandPalette(fakeDoc, {\n"
        "  overlay: fakeDoc.createElement('div'),\n"
        "  input: fakeDoc.createElement('input'),\n"
        "  list: fakeDoc.createElement('div'),\n"
        "  slashMenu: fakeDoc.createElement('div'),\n"
        "}, {\n"
        "  commands: () => [], starterItems: () => [], sessionItems: () => [],\n"
        "  getContext: () => ({ theme: 'amber', specialist: 'main' }),\n"
        "  searchMessages: (q) => new Promise((resolve) => { resolvers[q] = resolve; }),\n"
        "  searchItems: (hits) => hits.map((h) => ({ label: h.snippet, hint: '', run: () => {} })),\n"
        "});\n"
        "pal.open('search');\n"
        "pal.els.input.value = 'slow';\n"
        "const p1 = pal.searchGlobal('slow');\n"
        "pal.els.input.value = 'fast';\n"
        "const p2 = pal.searchGlobal('fast');\n"
        "resolvers.fast({ hits: [{ snippet: 'FAST_RESULT' }] });\n"
        "await p2;\n"
        "resolvers.slow({ hits: [{ snippet: 'SLOW_RESULT' }] });\n"
        "await p1;\n"
        "process.stdout.write(JSON.stringify({ items: pal.collectItems().map((i) => i.label) }));"
    )
    assert out["items"] == ["FAST_RESULT"]


def test_frontend_find_bar_renders_tool_snippet_as_text_and_handles_keys() -> None:
    out = run_web_module(
        f"import {{ FindBar }} from '{STATIC_URI}find_bar.js';\n"
        "const root = fakeDoc.createElement('div');\n"
        "const input = fakeDoc.createElement('input');\n"
        "const count = fakeDoc.createElement('span');\n"
        "const bar = new FindBar(fakeDoc, { root, input, count }, {\n"
        "  currentThread: () => 'web:t1',\n"
        "  api: async () => ({ ok: true, json: async () => ({ hits: [{ doc_id: 1, task_id: 't1', kind: 'tool_result', step: 1, specialist: 'main', snippet: '<img src=x onerror=alert(1)> needle', hl_start: 29, hl_end: 35 }] }) }),\n"
        "  getFeed: () => feed,\n"
        "  getNav: () => ({ loadEarlier: async () => {} }),\n"
        "});\n"
        "const { FeedView } = await import('" + STATIC_URI + "turns.js');\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyEvent({ kind: 'step', task_id: 't1', specialist: 'main', seq: 1, payload: { step: 1, channel: 'tool_call', name: 'bash', args_summary: 'ls' } });\n"
        "feed.applyEvent({ kind: 'final', task_id: 't1', specialist: 'main', seq: 2, payload: { text: 'done' } });\n"
        "bar.open({ query: 'needle', immediate: true });\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "const view = feed.turns.get('t1');\n"
        "const cardHtml = bar.toolCard ? bar.toolCard.innerHTML : '';\n"
        "const markText = bar.toolCard?.querySelector('mark')?.textContent || '';\n"
        "const expanded = !view.steps.list.classList.contains('hidden');\n"
        "const beforeEsc = count.textContent;\n"
        "let escStopped = false;\n"
        "input.listeners.keydown({ key: 'Escape', isComposing: false, preventDefault() {}, stopPropagation() { escStopped = true; } });\n"
        "process.stdout.write(JSON.stringify({ count: beforeEsc, afterEsc: count.textContent, expanded, cardHtml, markText, closed: root.classList.contains('hidden'), escStopped, cardRemoved: bar.toolCard === null }));"
    )
    assert out["count"] == "1 / 1"
    assert out["expanded"] is True
    assert "<img" not in out["cardHtml"] and out["markText"] == "needle"
    assert out["closed"] is True and out["escStopped"] is True and out["cardRemoved"] is True
    assert out["afterEsc"] == ""



def test_frontend_global_shortcuts_do_not_hijack_ime_composition() -> None:
    out = run_web_module(
        f"import {{ bindGlobalUi }} from '{STATIC_URI}controls.js';\n"
        "const appView = fakeDoc.getElementById('appView');\n"
        "let keyHandler = null;\n"
        "const doc = { ...fakeDoc, getElementById: () => appView, addEventListener: (t, fn) => { if (t === 'keydown') keyHandler = fn; } };\n"
        "const win = { addEventListener: () => {} };\n"
        "const calls = [];\n"
        "bindGlobalUi(doc, win, {\n"
        "  onLogin: () => {}, onDropFiles: () => {},\n"
        "  onTogglePalette: () => calls.push('palette'),\n"
        "  onOpenFind: () => { calls.push('find'); return true; },\n"
        "  onEscape: () => calls.push('esc'),\n"
        "  onDecide: () => calls.push('approve'),\n"
        "});\n"
        "for (const key of ['k', 'f', 'Escape', 'Enter']) {\n"
        "  keyHandler({ key, metaKey: true, isComposing: true, preventDefault() { calls.push('prevent'); } });\n"
        "  keyHandler({ key, ctrlKey: true, keyCode: 229, preventDefault() { calls.push('prevent'); } });\n"
        "}\n"
        "keyHandler({ key: 'k', metaKey: true, preventDefault() {} });\n"
        "keyHandler({ key: 'f', ctrlKey: true, preventDefault() {} });\n"
        "process.stdout.write(JSON.stringify(calls));"
    )
    assert out == ["palette", "find"]


def test_frontend_find_bar_loads_earlier_pages_and_highlights_text_nodes() -> None:
    out = run_web_module(
        f"import {{ FindBar, highlightTextNodes }} from '{STATIC_URI}find_bar.js';\n"
        f"import {{ FeedView }} from '{STATIC_URI}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.appendUserMessage('recent message', 't_new');\n"
        "feed.loadMoreBtn = fakeDoc.createElement('button');\n"
        "let pages = 0;\n"
        "const nav = {\n"
        "  loadEarlier: async () => {\n"
        "    pages += 1;\n"
        "    feed.appendUserMessage('ancient_needle_03 in history', 't_old');\n"
        "    feed.loadMoreBtn = null;\n"
        "  },\n"
        "};\n"
        "const root = fakeDoc.createElement('div');\n"
        "const input = fakeDoc.createElement('input');\n"
        "const bar = new FindBar(fakeDoc, { root, input, count: fakeDoc.createElement('span') }, {\n"
        "  currentThread: () => 'web:hist',\n"
        "  api: async () => ({ ok: true, json: async () => ({ hits: [{ doc_id: 9, task_id: 't_old', kind: 'user', step: 0, specialist: 'main', snippet: 'ancient_needle_03', hl_start: 0, hl_end: 17 }] }) }),\n"
        "  getFeed: () => feed,\n"
        "  getNav: () => nav,\n"
        "});\n"
        "bar.open({ query: 'ancient_needle_03', immediate: true });\n"
        "await new Promise((r) => setTimeout(r, 30));\n"
        "const host = fakeDoc.createElement('div');\n"
        "host.appendChild(fakeDoc.createTextNode('prefix ancient_needle_03 suffix'));\n"
        "const marks = highlightTextNodes(fakeDoc, host, 'ancient_needle_03');\n"
        "const markCount = marks.length;\n"
        "bar.clearHighlights();\n"
        "process.stdout.write(JSON.stringify({ pages, markCount, text: host.textContent }));"
    )
    assert out["pages"] == 1 and out["markCount"] == 1
    assert out["text"] == "prefix ancient_needle_03 suffix"



def test_redaction_truncated_pem_preserves_following_logs() -> None:
    long_b64 = "b3BlbnNzaC1rZXktdjEAAAAA" * 6
    text = (
        "-----BEGIN "
        + "OPENSSH PRIVATE KEY-----\n"
        + long_b64
        + "\nsecondbase64line1234567890abcdef\n\n"
        + "正常日志：pytest failed at db.py:228\ndef foo(): return 1\n"
    )
    out = redact_secrets(text)
    assert long_b64 not in out and "secondbase64line" not in out
    assert out.endswith("\n\n正常日志：pytest failed at db.py:228\ndef foo(): return 1\n")
    short = (
        "-----BEGIN "
        + "PRIVATE KEY-----\nabcdefghij1234567890\nnormal single log line\n"
    )
    out_short = redact_secrets(short)
    assert "abcdefghij1234567890" not in out_short
    assert out_short.endswith("\nnormal single log line\n")


async def test_index_tx_budget_starts_after_write_lock_acquired(
    tmp_path: Path,
) -> None:
    from nika.storage.search_index import index_search_backlog

    db_path = tmp_path / "txbudget.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    other = sqlite3.connect(str(db_path))
    try:
        await _seed_thread_turn(
            ledger,
            store,
            event_id="web:tx1",
            thread_key="web:tx",
            prompt="tx_budget_probe_needle",
        )
        other.execute("BEGIN IMMEDIATE")
        idx_task = asyncio.create_task(
            index_search_backlog(ledger, tx_budget_ms=60.0)
        )
        # Hold the DB write lock for 140ms (>60ms tx budget) after snapshot.
        await asyncio.sleep(0.14)
        other.execute("ROLLBACK")

        # 140ms lock wait > 60ms tx budget: must still commit once lock is held.
        indexed = await idx_task
        assert indexed > 0
        hits, _ = await ledger.search_messages("tx_budget_probe_needle")
        assert len(hits) == 1
    finally:
        other.close()
        store.close()
        await ledger.close()


def test_frontend_find_bar_stops_on_history_failure_and_clears_stale_marks() -> None:
    out = run_web_module(
        f"import {{ FindBar }} from '{STATIC_URI}find_bar.js';\n"
        f"import {{ FeedView }} from '{STATIC_URI}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.appendUserMessage('recent turn', 't_recent');\n"
        "feed.loadMoreBtn = fakeDoc.createElement('button');\n"
        "let loads = 0;\n"
        "let mode = 'ok';\n"
        "const root = fakeDoc.createElement('div');\n"
        "const input = fakeDoc.createElement('input');\n"
        "const count = fakeDoc.createElement('span');\n"
        "const bar = new FindBar(fakeDoc, { root, input, count }, {\n"
        "  currentThread: () => 'web:err',\n"
        "  api: async () => {\n"
        "    if (mode === '500') { return { ok: false, status: 500 }; }\n"
        "    return { ok: true, json: async () => ({ hits: [{ doc_id: 1, task_id: 't_old', kind: 'user', step: 0, specialist: 'main', snippet: 'old_needle', hl_start: 0, hl_end: 10 }] }) };\n"
        "  },\n"
        "  getFeed: () => feed,\n"
        "  getNav: () => ({ loadEarlier: async () => { loads += 1; } }),\n"
        "});\n"
        "bar.open({ query: 'old_needle', immediate: true });\n"
        "await new Promise((r) => setTimeout(r, 30));\n"
        "const failCount = count.textContent;\n"
        "const markEl = fakeDoc.createElement('mark');\n"
        "markEl.className = 'find-hit'; markEl.textContent = 'stale';\n"
        "const feedEl = fakeDoc.getElementById('feed');\n"
        "feedEl.appendChild(markEl);\n"
        "const origQsa = fakeDoc.querySelectorAll;\n"
        "fakeDoc.querySelectorAll = (sel) => sel.includes('mark.find-hit') ? [markEl] : [];\n"
        "mode = '500';\n"
        "await bar.runSearch();\n"
        "const after500 = { count: count.textContent, markDetached: !feedEl.children.includes(markEl) };\n"
        "fakeDoc.querySelectorAll = origQsa;\n"
        "process.stdout.write(JSON.stringify({ loads, failCount, after500 }));"
    )
    assert out["loads"] == 1
    assert "历史加载失败" in out["failCount"]
    assert out["after500"]["count"] == "搜索失败"
    assert out["after500"]["markDetached"] is True


def test_frontend_palette_shows_partial_notice() -> None:
    out = run_web_module(
        f"import {{ CommandPalette }} from '{STATIC_URI}palette.js';\n"
        "const pal = new CommandPalette(fakeDoc, {\n"
        "  overlay: fakeDoc.createElement('div'),\n"
        "  input: fakeDoc.createElement('input'),\n"
        "  list: fakeDoc.createElement('div'),\n"
        "  slashMenu: fakeDoc.createElement('div'),\n"
        "}, {\n"
        "  commands: () => [], starterItems: () => [], sessionItems: () => [],\n"
        "  getContext: () => ({ theme: 'amber', specialist: 'main' }),\n"
        "  searchMessages: async () => ({ hits: [{ snippet: 'hit' }], partial: true }),\n"
        "  searchItems: (hits) => hits.map((h) => ({ label: h.snippet, hint: '', run: () => {} })),\n"
        "});\n"
        "pal.open('search');\n"
        "pal.els.input.value = 'common';\n"
        "await pal.searchGlobal('common');\n"
        "process.stdout.write(JSON.stringify(pal.collectItems().map((i) => i.label)));"
    )
    assert out[-1] == "仅显示前 1 条，请细化关键词"


def test_redaction_linear_time_and_identifier_safety() -> None:
    # Regression for O(N^3) backtracking in the KV key regex.
    payload = "secret." * 3000 + "\n" + "token-" * 3000
    start = time.monotonic()
    redacted = redact_secrets(payload)
    assert time.monotonic() - start < 0.25
    assert redacted == payload

    # Identifiers / type names must not be eaten as bare secrets.
    for code in (
        "token = current_user_token",
        "token: AuthenticationToken",
        "secret = secrets_manager_client",
        "const apiKey = request.headers.authorization",
    ):
        assert redact_secrets(code) == code

    # Lowercase alphanumeric passwords and long lowercase run-on keys.
    assert "admin123456" not in redact_secrets("password=admin123456")
    assert "user1234567" not in redact_secrets("passwd=user1234567")
    assert (
        "supersecretkeyvalueonly"
        not in redact_secrets("x-api-key: supersecretkeyvalueonly")
    )


async def test_snippet_utf16_offsets_unicode_in_session_and_purged_filter(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "search.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    try:
        tk = "web:utf16_offsets"
        sid, _ = await _seed_thread_turn(
            ledger,
            store,
            event_id="ev_utf16",
            thread_key=tk,
            prompt="Über привет 数据库",
            events=[
                (
                    EventType.USER_MESSAGE,
                    0,
                    chat_message_payload("user", "Über привет 数据库"),
                ),
                (
                    EventType.TOOL_CALL,
                    1,
                    _tool_call_payload("bash", '{"cmd":"echo hi"}', "c_u16"),
                ),
                (
                    EventType.TOOL_RESULT,
                    1,
                    _tool_result_payload(
                        "c_u16", "bash", "✅ build ok\n🚀 deploy done"
                    ),
                ),
            ],
        )
        assert sid
        assert await ledger.index_search_backlog() > 0

        hits, _ = await ledger.search_messages("build", thread_key=tk)
        assert len(hits) == 1
        h = hits[0]
        # '✅ ' is 3 UTF-16 code units (surrogate pair + space), 2 code points.
        utf16 = h.snippet.encode("utf-16-le")
        start_b, end_b = h.hl_start * 2, h.hl_end * 2
        assert utf16[start_b:end_b].decode("utf-16-le") == "build"

        # Non-ASCII case folding works for in-session search too.
        uber_hits, _ = await ledger.search_messages("über", thread_key=tk)
        assert len(uber_hits) == 1

        # Marking the thread purged immediately hides it from search.
        await ledger.mark_thread_purged(tk)
        purged_hits, _ = await ledger.search_messages("build")
        assert purged_hits == []
    finally:
        store.close()
        await ledger.close()


async def test_watermark_advances_when_only_framework_events_exist(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wm_framework_only.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    try:
        await record_session_turn(
            store,
            "sess_framework_only",
            1,
            [
                (
                    EventType.ASSISTANT_ATTEMPT,
                    1,
                    {"kind": "framework_only"},
                )
            ],
        )
        assert await ledger.index_search_backlog() >= 0
        assert await ledger.search_backlog_size() == 0
    finally:
        store.close()
        await ledger.close()


async def test_watermark_advances_past_non_searchable_events(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wm.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    try:
        sid, _ = await _seed_thread_turn(
            ledger,
            store,
            event_id="ev_wm",
            thread_key="web:wm",
            prompt="watermark_seed_phrase",
        )
        await record_session_turn(
            store,
            sid,
            2,
            [
                (
                    EventType.ASSISTANT_ATTEMPT,
                    1,
                    {"kind": "framework_only"},
                )
            ],
        )
        raw = sqlite3.connect(db_path)
        try:
            max_rowid = raw.execute(
                "SELECT MAX(rowid) FROM session_events"
            ).fetchone()[0]
            assert await ledger.search_backlog_size() > 0
            await ledger.index_search_backlog()
            wm = raw.execute(
                "SELECT v FROM search_index_state "
                "WHERE k = 'session_events_rowid'"
            ).fetchone()[0]
        finally:
            raw.close()
        assert wm == max_rowid
        assert await ledger.search_backlog_size() == 0
    finally:
        store.close()
        await ledger.close()


def test_frontend_highlight_maps_expanding_lowercase_and_emoji() -> None:
    out = run_web_module(
        f"import {{ highlightTextNodes }} from '{STATIC_URI}find_bar.js';\n"
        "const host = fakeDoc.createElement('div');\n"
        "const text = fakeDoc.createTextNode('İstanbul ✅ is great');\n"
        "host.appendChild(text);\n"
        "const marks = highlightTextNodes(fakeDoc, host, 'great', false);\n"
        "const marks2 = highlightTextNodes(fakeDoc, fakeDoc.createElement('div'), 'x', false);\n"
        "process.stdout.write(JSON.stringify({ count: marks.length, text: marks.map((m) => m.textContent), full: host.textContent, marks2: marks2.length }));"
    )
    assert out["count"] == 1
    assert out["text"] == ["great"]
    assert out["full"] == "İstanbul ✅ is great"


async def test_glpat_and_presigned_url_signatures_redacted_before_fts_index(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "redact_extra.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    try:
        secret_glpat = "glpat-xYzAbCdEfGh12345678"
        amz_sig = "https://s3.amazonaws.com/b/k?X-Amz-Signature=9b8f7e6d5c4b3a291827364554637281"
        azure_sig = "https://acct.blob.core.windows.net/c?sv=1&sig=AbCdEfGhIjKlMnOpQrStUvWxYz123456%3D"
        prompt = f"check {secret_glpat} and {amz_sig} and {azure_sig}"
        await _seed_thread_turn(
            ledger, store, event_id="ev_extra_sec", thread_key="web:sec", prompt=prompt
        )
        await ledger.index_search_backlog()
        raw = ledger._conn.execute("SELECT content FROM search_docs").fetchall()
        joined = "\n".join(str(r[0]) for r in raw)
        assert secret_glpat not in joined
        assert "9b8f7e6d5c4b3a291827364554637281" not in joined
        assert "AbCdEfGhIjKlMnOpQrStUvWxYz123456" not in joined
        hits, _ = await ledger.search_messages("xYzAbCdEfGh12345678")
        assert hits == []
    finally:
        store.close()
        await ledger.close()


async def test_case_sensitive_search_uses_fts_prefilter_and_exposes_timeout_reason(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "case_fts.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    try:
        await _seed_thread_turn(
            ledger, store, event_id="ev_case1", thread_key="web:c1", prompt="EncryptionKey rotation"
        )
        await _seed_thread_turn(
            ledger, store, event_id="ev_case2", thread_key="web:c2", prompt="encryptionkey lowercase"
        )
        await ledger.index_search_backlog()
        hits, partial, reason = await ledger.search_messages(
            "EncryptionKey", match_case=True, with_reason=True
        )
        assert len(hits) == 1 and hits[0].thread_key == "web:c1"
        assert partial is False and reason == ""
        plan = ledger._conn.execute(
            "EXPLAIN QUERY PLAN SELECT d.* FROM search_fts f "
            "JOIN search_docs d ON d.doc_id = f.rowid "
            "WHERE search_fts MATCH ? AND instr(d.content, ?) > 0",
            ('"EncryptionKey"', "EncryptionKey"),
        ).fetchall()
        details = " | ".join(str(r[-1]) for r in plan)
        assert "SCAN search_docs" not in details and "SCAN d" not in details, details
    finally:
        store.close()
        await ledger.close()


async def test_index_budget_interruption_never_reports_empty_backlog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #90 R1 P1: budget rollback must shrink/retry, never return 0 early."""
    from nika.storage.search_index import index_search_backlog

    for rnd in range(10):
        db_path = tmp_path / f"budget_{rnd}.db"
        ledger = NikaLedger(db_path)
        store = SQLiteEventStore(str(db_path))
        try:
            _tid, sid = await _seed_thread_turn(
                ledger,
                store,
                event_id=f"web:b{rnd}",
                thread_key=f"web:budget{rnd}",
                prompt="seed",
            )
            epoch, seq, _ = await store.attach_writer(sid, force=True)
            events = [
                NewEvent(
                    EventType.TOOL_RESULT,
                    1,
                    1,
                    payload=_tool_result_payload(
                        f"c{i}",
                        "bash",
                        f"row {i} OperationalError database timeout "
                        f"payload roundneedle{rnd}_{i} 数据库加密方案 {i % 17}",
                    ),
                )
                for i in range(3000)
            ]
            await store.append(sid, epoch, seq + 1, events)
            calls = 0
            while True:
                n = await index_search_backlog(
                    ledger,
                    max_rows=500,
                    max_bytes=750_000,
                    tx_budget_ms=25.0,
                )
                if n == 0:
                    break
                calls += 1
                assert calls < 3000, "index loop failed to make progress"
            assert await ledger.search_backlog_size() == 0, (
                f"round {rnd} left residual backlog after {calls} batches"
            )
            hits, partial = await ledger.search_messages(
                f"roundneedle{rnd}_2999",
            )
            assert not partial
            assert len(hits) == 1, f"round {rnd} left unindexed tail"

            # Persistent budget abort even at 1 row must raise, never 0.
            epoch2, seq2, _ = await store.attach_writer(sid, force=True)
            await store.append(
                sid,
                epoch2,
                seq2 + 1,
                [
                    NewEvent(
                        EventType.TOOL_RESULT,
                        2,
                        1,
                        payload=_tool_result_payload(
                            "cx", "bash", "impossible budget needle"
                        ),
                    )
                ],
            )
            import nika.storage.search_index as si

            def _always_abort(*_a: Any, **_kw: Any) -> bool:
                raise si._SearchTxBudgetExceeded("interrupted")

            with monkeypatch.context() as mp:
                mp.setattr(si, "_commit_search_batch", _always_abort)
                with pytest.raises(sqlite3.OperationalError):
                    await index_search_backlog(ledger, max_rows=50)
        finally:
            store.close()
            await ledger.close()
