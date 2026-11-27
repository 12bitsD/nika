"""M2 Verifier: lark-cli auth/read-back/guardrails, KV-cache freeze, isolation."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Sequence
from pathlib import Path

from nextloop import (
    CandidateRequest,
    FinishReason,
    ModelResponse,
    SQLiteEventStore,
)

from nika.contracts import (
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SessionIdentity,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.db import NikaLedger
from nika.feishu import RecordedFeishuTransport
from nika.lark_tools import CliResult, register_lark_cli_tools
from nika.packs import load_specialist_packs
from nika.scheduler import ORCHESTRATION_TOOLS, NikaScheduler, SchedulerDeps
from nika.tools import NikaToolRuntime

REPO_ROOT = Path(__file__).resolve().parent.parent


class _PrefixCapturingProvider:
    def __init__(self) -> None:
        self.system_hashes: list[str] = []
        self.system_texts: list[str] = []
        self.user_texts: list[str] = []

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_txt = "\n".join(
            m.content for m in request.messages if m.role == "system"
        )
        usr_txt = request.messages[-1].content or ""
        self.system_texts.append(sys_txt)
        self.system_hashes.append(
            hashlib.sha256(sys_txt.encode("utf-8")).hexdigest()
        )
        self.user_texts.append(usr_txt)
        return ModelResponse(content="DONE", finish_reason=FinishReason.STOP)


async def test_lark_cli_permission_split_auth_expiry_and_readback() -> None:
    calls: list[tuple[str, ...]] = []
    doc_body = "initial"

    async def _fake_runner(args: Sequence[str]) -> CliResult:
        nonlocal doc_body
        calls.append(tuple(args))
        joined = " ".join(args)
        if "expired_probe" in joined:
            return CliResult(
                returncode=3,
                stdout=json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "type": "authentication",
                            "subtype": "token_missing",
                            "message": "need_user_authorization",
                            "hint": "run `lark-cli auth login --recommend`",
                        },
                    }
                ),
                stderr="",
            )
        if "patch_noop" in joined:
            return CliResult(returncode=0, stdout='{"ok": true}', stderr="")
        if "patch_ok" in joined:
            doc_body = "updated anchor text"
            return CliResult(returncode=0, stdout='{"ok": true}', stderr="")
        if "read_doc" in joined:
            return CliResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "data": {"body": doc_body}}),
                stderr="",
            )
        return CliResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "data": {"items": []}}),
            stderr="",
        )

    runtime = NikaToolRuntime()
    register_lark_cli_tools(runtime, runner=_fake_runner)

    # 1. lark_read allows read-only query and rejects mutations.
    ok_read = await runtime.invoke_direct(
        "lark_read", {"args": ["im", "+chat-list"]}
    )
    assert not ok_read.is_error
    bad_write = await runtime.invoke_direct(
        "lark_read", {"args": ["docs", "delete", "doc_1"]}
    )
    assert bad_write.is_error and "rejects mutating" in bad_write.content

    # 2. lark_full blocks high-risk delete/overwrite until approved=True.
    blocked = await runtime.invoke_direct(
        "lark_full", {"args": ["drive", "delete", "file_1"]}
    )
    assert blocked.is_error and "[NEED_DECISION]" in blocked.content
    allowed = await runtime.invoke_direct(
        "lark_full", {"args": ["drive", "delete", "file_1"], "approved": True}
    )
    assert not allowed.is_error

    # 3. Auth expiry (exit code 3 + authentication) returns actionable hint.
    exp = await runtime.invoke_direct(
        "lark_read", {"args": ["docs", "get", "expired_probe"]}
    )
    assert exp.is_error and "LARK_AUTH_REQUIRED" in exp.content
    assert "lark-cli auth login" in exp.content

    # 4. Mandatory post-write read-back catches silent drops.
    drop = await runtime.invoke_direct(
        "lark_full",
        {
            "args": ["docs", "patch_noop"],
            "verify_args": ["docs", "read_doc"],
            "expected_text": "updated anchor text",
        },
    )
    assert drop.is_error and "Read-back verification mismatch" in drop.content

    good = await runtime.invoke_direct(
        "lark_full",
        {
            "args": ["docs", "patch_ok"],
            "verify_args": ["docs", "read_doc"],
            "expected_text": "updated anchor text",
        },
    )
    assert not good.is_error


async def test_kv_cache_prefix_freeze_and_role_isolation(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "memory"
    (mem / "roles").mkdir(parents=True)
    (mem / "MEMORY.md").write_text("# Memory v1\n- active: M2\n", encoding="utf-8")
    (mem / "roles" / "main.md").write_text(
        "# Main Role v1\nSharp taste.\n", encoding="utf-8"
    )

    db_path = tmp_path / "m2.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    provider = _PrefixCapturingProvider()
    runtime = NikaToolRuntime()
    register_lark_cli_tools(runtime)
    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=[
            "wiki",
            "read",
            "write",
            "edit",
            "grep",
            "bash",
            "feishu_doc",
            "pocket",
            "session_ctl",
            "lark_read",
            "lark_full",
            *ORCHESTRATION_TOOLS,
        ],
    )
    # Verify eval pack remains strictly read-only (zero write tools).
    eval_tools = packs[SpecialistId.EVAL].tools
    assert not (eval_tools & {"write", "edit", "bash", "lark_full"})
    # Verify main pack has no bash or write tools.
    main_tools = packs[SpecialistId.MAIN].tools
    assert not (main_tools & {"write", "edit", "bash", "lark_full"})

    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=provider,
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
            memory_dir=mem,
            red_lines="RED_LINE_TOP",
        )
    )
    try:
        # Turn 1 on session A -> freezes v1 prefix.
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="web:kv_1",
                source="web",
                thread_key="web:kv",
                prompt="first turn",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await ledger.record_report(
            dec.task.task_id, ReportStatus.NEED_DECISION, "pause"
        )
        await ledger.set_task_status(dec.task.task_id, TaskStatus.NEED_DECISION)
        await sched.ingest(
            IngressEnvelope(
                event_id="web:kv_2",
                source="web",
                thread_key="web:kv",
                prompt="resume turn 1",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        assert len(provider.system_hashes) == 1
        assert "RED_LINE_TOP" in provider.system_texts[0]
        assert "Main Role v1" in provider.system_texts[0]
        assert "Memory v1" in provider.system_texts[0]
        assert (
            "[RuntimeContext: role=main | source=web]" in provider.user_texts[0]
        )

        # Mutate MEMORY.md and roles/main.md on disk!
        (mem / "MEMORY.md").write_text("# Memory v2\n- updated\n", encoding="utf-8")
        (mem / "roles" / "main.md").write_text(
            "# Main Role v2\n", encoding="utf-8"
        )

        # Re-assembling for the SAME session_id MUST keep exact same byte hash.
        same_sys = sched._prefixes.assemble(
            session_id=dec.task.session_id,
            specialist="main",
            base_system_prompt="fallback",
            red_lines="RED_LINE_TOP",
        )
        assert (
            hashlib.sha256(same_sys.encode("utf-8")).hexdigest()
            == provider.system_hashes[0]
        )

        # A NEW session immediately loads updated Memory v2 + Main Role v2.
        await sched.ingest(
            IngressEnvelope(
                event_id="web:kv_3",
                source="web",
                thread_key="web:kv_new",
                prompt="new session",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        assert len(provider.system_hashes) == 2
        assert provider.system_hashes[1] != provider.system_hashes[0]
        assert "Memory v2" in provider.system_texts[1]
        assert "Main Role v2" in provider.system_texts[1]

        # Consult depth=1 nested call must be hard-rejected.
        runtime.bind_session(
            SessionIdentity(
                session_id="sess_d1",
                task_id="task_d1",
                specialist=SpecialistId.CODER,
                kind=TaskKind.CONSULT,
                depth=1,
            )
        )
        nested = await runtime.invoke_direct(
            "consult_peer",
            {
                "specialist": "top_talent",
                "artifact": "code",
                "question": "ok?",
            },
            session_id="sess_d1",
        )
        assert nested.is_error and "depth >= 1" in nested.content
    finally:
        await sched.close()
        store.close()
        await ledger.close()
