"""Wave 1 (#129) regressions: transient transport classification + approval card redelivery."""

from __future__ import annotations

from pathlib import Path

import httpx
from nextloop import EventType, NewEvent, SQLiteEventStore, SurfaceOp

from nika.contracts import ReplyKind, ReplyTarget, TaskKind, TaskStatus
from nika.im.feishu import FeishuTransport
from nika.outbox_policy import classify_outbox_error, classify_outbox_failure
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import ChildTaskSpec
from tests.test_startup_outbox_retry import _make_scheduler


def test_transport_error_with_status_like_digits_is_retryable() -> None:
    cases = [
        httpx.RemoteProtocolError(
            "Server disconnected after sending 404 bytes without completing response"
        ),
        httpx.RemoteProtocolError(
            "peer closed connection without sending complete message body (413 bytes)"
        ),
        httpx.ConnectError("connection refused on 127.0.0.1:4000"),
        httpx.ReadError("read failed at offset 422 of stream"),
    ]
    for exc in cases:
        assert classify_outbox_error(exc) == "retryable", (
            exc,
            classify_outbox_error(exc),
        )
        failure = classify_outbox_failure(exc, attempts=1)
        assert not failure.terminal, failure


def test_real_http_status_and_explicit_status_context_are_permanent() -> None:
    req = httpx.Request("POST", "https://open.feishu.cn/im/v1/messages")
    resp = httpx.Response(404, request=req, text="not found")
    status_exc = httpx.HTTPStatusError(
        "404 Not Found", request=req, response=resp
    )
    assert classify_outbox_error(status_exc) == "permanent"
    assert classify_outbox_failure(status_exc, attempts=1).terminal

    for msg in (
        "HTTP 404 Not Found",
        "HTTP/1.1 413 Payload Too Large",
        "feishu send failed: status_code=400",
    ):
        assert classify_outbox_error(RuntimeError(msg)) == "permanent", msg


class _RecordingTransport(FeishuTransport):
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_card(
        self, channel_id: str, text: str, *, idempotency_key: str = ""
    ) -> str:
        del idempotency_key
        self.sent.append((channel_id, text))
        return f"om_{len(self.sent)}"

    async def patch_card(self, card_id: str, text: str) -> None:
        del card_id, text

    async def reply_comment(
        self, doc_token: str, comment_id: str, text: str
    ) -> str:
        del doc_token, comment_id, text
        return ""


async def test_failed_outbox_intent_is_not_active_and_approval_card_redelivers_on_recover(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "approval_outbox.db"
    store = SQLiteEventStore(str(db_path))
    ledger = NikaLedger(db_path)
    tx = _RecordingTransport()
    sched = _make_scheduler(store, ledger, tx)
    try:
        tk = "feishu:oc_approval"
        task = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_nd",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="run risky cmd",
                reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_approval"),
            )
        )
        await ledger.mark_task_running(task.task_id)
        await ledger.set_task_status(task.task_id, TaskStatus.NEED_DECISION)

        epoch, expected_seq, _turn = await store.attach_writer(task.session_id)
        await store.append(
            task.session_id,
            epoch,
            expected_seq + 1,
            [
                NewEvent(
                    turn=1,
                    step=1,
                    attempt=1,
                    event_type=EventType.APPROVAL_REQUESTED,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "approval_id": task.task_id,
                        "origin_turn": 1,
                        "origin_step": 1,
                        "items": [
                            {
                                "operation_id": "op_1",
                                "call_id": "call_1",
                                "name": "bash",
                                "arguments": '{"command":"rm -rf /tmp/x"}',
                                "policy_version": "1",
                                "schema_version": "1",
                            }
                        ],
                    },
                )
            ],
        )

        msg_id = f"approval:{task.task_id}"
        row = await ledger.ensure_outbox_intent(
            thread_key=tk,
            task_id=task.task_id,
            kind="need_decision",
            idempotency_key=f"feishu:{task.task_id}:{msg_id}:0",
            reply_target=task.reply_target,
            text="请选择批准或拒绝后继续。",
        )
        assert await ledger.has_outbox_intent(
            task.task_id, kind="need_decision"
        )

        claim = await ledger.claim_outbox_intent(row.outbox_id)
        assert claim
        await ledger.mark_outbox_attempt_failed(
            row.outbox_id,
            "[exhausted] ConnectError: network down",
            claim=claim,
            terminal=True,
        )
        assert row.outbox_id != ""

        # A terminally failed row is NOT an active/delivered intent.
        assert not await ledger.has_outbox_intent(
            task.task_id, kind="need_decision"
        ), "failed outbox row must not suppress approval card recovery"

        outcome = await sched._recover_waiting_approval_task(task, online=True)
        assert outcome == "need_decision"
        assert len(tx.sent) == 1, (
            "approval card with terminal failed outbox row was not redelivered"
        )
    finally:
        await sched.close()
        await ledger.close()


async def test_approval_card_redelivers_after_two_consecutive_outbox_failures(
    tmp_path: Path,
) -> None:
    """Two failed recoveries followed by healthy recovery must mint distinct intent keys each time."""
    db_path = tmp_path / "approval_outbox_twice.db"
    store = SQLiteEventStore(str(db_path))
    ledger = NikaLedger(db_path)
    req = httpx.Request("POST", "https://open.feishu.cn/im/v1/messages")

    class _FlakyTransport(_RecordingTransport):
        def __init__(self) -> None:
            super().__init__()
            self.keys: list[str] = []
            self.fail = True

        async def send_card(
            self, channel_id: str, text: str, *, idempotency_key: str = ""
        ) -> str:
            self.keys.append(idempotency_key)
            if self.fail:
                raise httpx.HTTPStatusError(
                    "404 Not Found",
                    request=req,
                    response=httpx.Response(404, request=req),
                )
            return await super().send_card(
                channel_id, text, idempotency_key=idempotency_key
            )

    tx = _FlakyTransport()
    sched = _make_scheduler(store, ledger, tx)
    try:
        tk = "feishu:oc_approval_twice"
        task = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_nd2",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="run risky cmd",
                reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_approval"),
            )
        )
        await ledger.mark_task_running(task.task_id)
        await ledger.set_task_status(task.task_id, TaskStatus.NEED_DECISION)

        epoch, expected_seq, _turn = await store.attach_writer(task.session_id)
        await store.append(
            task.session_id,
            epoch,
            expected_seq + 1,
            [
                NewEvent(
                    turn=1,
                    step=1,
                    attempt=1,
                    event_type=EventType.APPROVAL_REQUESTED,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "approval_id": task.task_id,
                        "origin_turn": 1,
                        "origin_step": 1,
                        "items": [
                            {
                                "operation_id": "op_1",
                                "call_id": "call_1",
                                "name": "bash",
                                "arguments": '{"command":"rm -rf /tmp/x"}',
                                "policy_version": "1",
                                "schema_version": "1",
                            }
                        ],
                    },
                )
            ],
        )

        # Initial send fails terminally (outbox row 1 -> failed).
        first = await ledger.ensure_outbox_intent(
            thread_key=tk,
            task_id=task.task_id,
            kind="need_decision",
            idempotency_key=f"feishu:{task.task_id}:approval:{task.task_id}:0",
            reply_target=task.reply_target,
            text="请选择批准或拒绝后继续。",
        )
        claim0 = await ledger.claim_outbox_intent(first.outbox_id)
        assert claim0
        await ledger.mark_outbox_attempt_failed(
            first.outbox_id,
            "[permanent] 404 Not Found",
            claim=claim0,
            terminal=True,
        )

        # Recovery 1 and Recovery 2 both fail terminally as well.
        for _ in range(2):
            outcome = await sched._recover_waiting_approval_task(
                task, online=True
            )
            assert outcome == "need_decision"
            assert not await ledger.has_outbox_intent(
                task.task_id, kind="need_decision"
            )

        # Recovery 3: network is back -> must deliver a fresh card.
        tx.fail = False
        assert (
            await sched._recover_waiting_approval_task(task, online=True)
            == "need_decision"
        )
        assert len(tx.sent) == 1, (
            f"approval card was not delivered on 3rd recovery; keys={tx.keys}"
        )
        rows = await ledger._read_fast(
            lambda conn: conn.execute(
                "SELECT idempotency_key FROM delivery_outbox "
                "WHERE task_id = ? AND kind = 'need_decision' ORDER BY rowid",
                (task.task_id,),
            ).fetchall()
        )
        keys = [str(r["idempotency_key"]) for r in rows]
        assert len(keys) == 4 and len(set(keys)) == 4, keys
        assert await ledger.has_outbox_intent(
            task.task_id, kind="need_decision"
        )

        # Recovery 4: already sent -> must not duplicate.
        assert (
            await sched._recover_waiting_approval_task(task, online=True)
            == "need_decision"
        )
        assert len(tx.sent) == 1
    finally:
        await sched.close()
        await ledger.close()
