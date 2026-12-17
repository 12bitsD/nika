"""Ledger Export regression scenarios consolidated from Rounds 1-10."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import plistlib
import sqlite3
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    EventStore,
    EventType,
    NewEvent,
    SQLiteEventStore,
)

from nika import cli as nika_cli
from nika.cli import main as cli_main
from nika.cli import run_cli
from nika.config import (
    ensure_nika_home,
)
from nika.contracts import (
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    TaskKind,
    TaskStatus,
)
from nika.daemon.export import _redact_secrets, _write_grouped_jsonl
from nika.im.feishu import FeishuAdapter
from nika.storage.db import SCHEMA_VERSION, ChildTaskSpec, NikaLedger
from nika.web.http_app import HttpDaemonDeps, NikaHttpServer
from tests.support import (
    REPO_ROOT,
    IntegrationStack,
    chat_message_payload,
    integration_stack,
    record_session_turn,
    write_minimal_config,
)

_stage4_Stage4Stack = IntegrationStack
_stage4_stack = integration_stack


async def test_ledger_v5_resident_session_spawns_new_task_per_run(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "v4.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE tasks (
            task_id TEXT PRIMARY KEY, session_id TEXT NOT NULL UNIQUE,
            parent_task_id TEXT, origin_event_id TEXT, origin_call_id TEXT,
            thread_key TEXT NOT NULL, kind TEXT NOT NULL, specialist TEXT NOT NULL,
            depth INTEGER NOT NULL, status TEXT NOT NULL, report_status TEXT,
            prompt TEXT NOT NULL, reply_target_json TEXT, summary TEXT,
            final_message_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            pending_approval_scope TEXT NOT NULL DEFAULT '', live_card_id TEXT,
            handoff_target TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE threads (
            thread_key TEXT PRIMARY KEY, source TEXT NOT NULL DEFAULT 'web',
            workspace TEXT, active_task_id TEXT UNIQUE, last_session_id TEXT,
            last_specialist TEXT, last_task_id TEXT, archived_at TEXT,
            dreamed_at TEXT, exported_at TEXT, purged_at TEXT,
            last_output_seq INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
            focus_specialist TEXT NOT NULL DEFAULT 'main'
        );
        CREATE VIRTUAL TABLE trace_search_fts USING fts5(
            session_id UNINDEXED, thread_key UNINDEXED, source UNINDEXED,
            specialist UNINDEXED, occurred_at UNINDEXED, content
        );
        INSERT INTO tasks(
            task_id, session_id, thread_key, kind, specialist, depth,
            status, report_status, prompt, created_at, updated_at
        ) VALUES (
            'task_coder', 'sess_coder', 'web:card1', 'dispatch', 'coder', 0,
            'done', 'done', 'old goal', '2026-01-01', '2026-01-01'
        );
        INSERT INTO threads(
            thread_key, source, last_session_id, last_specialist,
            last_task_id, updated_at, focus_specialist
        ) VALUES (
            'web:card1', 'web', 'sess_coder', 'coder', 'task_coder',
            '2026-01-01', 'coder'
        );
        PRAGMA user_version = 4;
        """
    )
    conn.close()
    ledger = NikaLedger(db_path)
    try:
        ver = ledger._conn.execute("PRAGMA user_version").fetchone()
        assert ver is not None and int(ver[0]) == SCHEMA_VERSION
        assert await ledger.get_focus_specialist("web:card1") == "coder"
        assert await ledger.set_focus_specialist("web:card1", "main") is True
        t1 = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id="task_main",
                origin_event_id="ev_2",
                origin_call_id="call_2",
                thread_key="web:card1",
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="follow up",
            )
        )
        assert t1.task_id != "task_coder"
        assert t1.session_id == "sess_coder"
        assert t1.kind == TaskKind.DISPATCH
        assert t1.reply_target is None
        await ledger.settle_delivered(t1.task_id, "msg_1", "first summary")
        t2 = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id="task_main",
                origin_event_id="ev_3",
                origin_call_id="call_3",
                thread_key="web:card1",
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="second goal",
            )
        )
        assert t2.task_id != t1.task_id
        assert t2.session_id == "sess_coder"
        assert t2.prompt == "second goal"
        assert t2.origin_event_id == "ev_3"
        old = await ledger.get_task(t1.task_id)
        assert old is not None
        assert old.prompt == "follow up"
        assert old.status == TaskStatus.DONE
        agents = await ledger.get_card_agents("web:card1")
        coders = [t for t in agents if str(t.specialist) == "coder"]
        assert len(coders) == 1
        assert coders[0].task_id == t2.task_id
        await ledger.set_task_status(t2.task_id, TaskStatus.RUNNING)
        t3 = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id="task_main",
                origin_event_id="ev_4",
                origin_call_id="call_4",
                thread_key="web:card1",
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="queued goal",
            )
        )
        assert t3.session_id == "sess_coder"
        with pytest.raises(sqlite3.IntegrityError):
            await ledger.set_task_status(t3.task_id, TaskStatus.RUNNING)
    finally:
        await ledger.close()


async def test_card_ingress_initializes_focus_and_appends_turn_task(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "card.db")
    try:
        tk = "web:new_card"
        dec1 = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="web:c1",
                source="web",
                thread_key=tk,
                prompt="first direct task",
                requested_specialist="coder",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec1.task is not None
        assert await ledger.get_focus_specialist(tk) == "coder"
        sid = dec1.task.session_id
        await ledger.settle_delivered(dec1.task.task_id, "m1", "ok")
        dec2 = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="web:c2",
                source="web",
                thread_key=tk,
                prompt="follow up question",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec2.task is not None
        assert dec2.task.session_id == sid
        assert dec2.task.task_id != dec1.task.task_id
        assert dec2.task.prompt == "follow up question"
        assert dec2.task.origin_event_id == "web:c2"
        await ledger.set_task_status(dec2.task.task_id, TaskStatus.RUNNING)
        dec3 = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="web:c3",
                source="web",
                thread_key=tk,
                prompt="steer note",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec3.task is not None
        assert dec3.task.task_id == dec2.task.task_id
    finally:
        await ledger.close()


async def test_trace_fts_retains_previous_turns_on_shared_session(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "fts.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    try:
        sid = ""
        for turn, token in ((1, "alpha_token"), (2, "beta_token")):
            dec = await ledger.accept_ingress(
                IngressEnvelope(
                    event_id=f"web:fts_{turn}",
                    source="web",
                    thread_key="web:fts_card",
                    prompt=f"USER: {token}",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert dec.task is not None
            sid = dec.task.session_id
            await ledger.settle_delivered(dec.task.task_id, f"fm_{turn}", "reply")
            await record_session_turn(
                store,
                sid,
                turn,
                [
                    (
                        EventType.USER_MESSAGE,
                        0,
                        chat_message_payload("user", f"USER: {token}"),
                    ),
                    (
                        EventType.ASSISTANT_MESSAGE,
                        1,
                        chat_message_payload("assistant", "AGENT: reply"),
                    ),
                ],
                input_id=f"web:fts_{turn}",
                input_content=f"USER: {token}",
            )
        for _ in range(3):
            await ledger.index_search_backlog()
        hits_a, _ = await ledger.search_messages("alpha_token")
        hits_b, _ = await ledger.search_messages("beta_token")
        assert len(hits_a) == 1 and "alpha_token" in hits_a[0].snippet
        assert len(hits_b) == 1 and "beta_token" in hits_b[0].snippet
        assert hits_a[0].session_id == sid == hits_b[0].session_id
        assert hits_a[0].task_id != hits_b[0].task_id
    finally:
        store.close()
        await ledger.close()


async def test_focus_specialist_cas_and_missing_thread(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "cas.db")
    try:
        assert await ledger.set_focus_specialist("web:absent", "coder") is False
        tk = "web:cas_card"
        await ledger.accept_ingress(
            IngressEnvelope(
                event_id="web:cas_1",
                source="web",
                thread_key=tk,
                prompt="hi",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert await ledger.compare_and_set_focus_specialist(
            tk, "main", "coder"
        ) is True
        assert await ledger.compare_and_set_focus_specialist(
            tk, "main", "doc_research"
        ) is False
        assert await ledger.get_focus_specialist(tk) == "coder"
    finally:
        await ledger.close()


async def _stage4_seed_running_task(
    ledger: NikaLedger,
    store: EventStore,
    event_id: str,
    events: list[NewEvent],
) -> str:
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=event_id,
            source=IngressSource.FEISHU,
            thread_key=f"feishu:dm:{event_id}",
            prompt=f"prompt {event_id}",
            reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, f"oc_{event_id}"),
        )
    )
    assert dec.task is not None
    await ledger.set_task_status(dec.task.task_id, TaskStatus.RUNNING)
    epoch, seq, _ = await store.attach_writer(dec.task.session_id, force=True)
    await store.append(dec.task.session_id, epoch, seq + 1, events)
    return dec.task.task_id


async def _stage4_seed_crash_states(
    ledger: NikaLedger, store: EventStore
) -> tuple[str, str, str]:
    pend_id = await _stage4_seed_running_task(
        ledger,
        store,
        "ev_pend",
        [
            NewEvent(EventType.TURN_START, 1, 0, payload={"input_id": "e1"}),
            NewEvent(
                EventType.FINAL_MESSAGE,
                1,
                1,
                payload={
                    "final_message_id": "fm_crash_1",
                    "content": "RECOVERED_FINAL_OK",
                },
            ),
        ],
    )
    mid_id = await _stage4_seed_running_task(
        ledger,
        store,
        "ev_mid",
        [NewEvent(EventType.TURN_START, 1, 0, payload={"input_id": "e2"})],
    )
    d_q = await ledger.accept_ingress(
        IngressEnvelope(
            event_id="ev_queued",
            source=IngressSource.FEISHU,
            thread_key="feishu:dm:oc_q",
            prompt="queued before crash",
            reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_q"),
        )
    )
    assert d_q.task is not None
    return (pend_id, mid_id, d_q.task.task_id)


def _stage4_verify_cli_sync(
    tmp_path: Path, db_path: Path, fake_tok: str
) -> None:
    assert callable(cli_main)
    bak_path = tmp_path / "backup.db"
    assert (
        run_cli(["backup", "--db", str(db_path), "--out", str(bak_path)]) == 0
    )
    with sqlite3.connect(str(bak_path)) as bconn:
        cnt = bconn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        assert cnt == 1
    exp_dir = tmp_path / "exports"
    assert run_cli(["export", "--db", str(db_path), "--out", str(exp_dir)]) == 0
    exported_raw = (exp_dir / "main.jsonl").read_text(encoding="utf-8")
    assert fake_tok not in exported_raw and "[REDACTED]" in exported_raw
    row = json.loads(exported_raw.splitlines()[0])
    assert row["specialist"] == "main" and len(row["messages"]) >= 2
    assert (
        run_cli(
            ["recover", "--db", str(db_path), "--repo-root", str(REPO_ROOT)]
        )
        == 0
    )


async def _stage4_check_http_fail_closed(feishu: FeishuAdapter) -> None:
    unauth = NikaHttpServer(HttpDaemonDeps(feishu_adapter=feishu))
    p0 = await unauth.start("127.0.0.1", 0)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{p0}") as h0:
            r0 = await h0.post(
                "/webhooks/feishu",
                json={"type": "url_verification", "challenge": "x"},
            )
            assert r0.status_code == 401
    finally:
        await unauth.close()


async def _stage4_check_http_null_root(st: _stage4_Stage4Stack) -> None:
    feishu = FeishuAdapter(
        scheduler=st.sched, allowlist=frozenset({"ou_owner"})
    )
    await _stage4_check_http_fail_closed(feishu)
    srv = NikaHttpServer(
        HttpDaemonDeps(feishu_adapter=feishu, feishu_verification_token="fs_ok")
    )
    p1 = await srv.start("127.0.0.1", 0)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{p1}") as h1:
            bad_utf = await h1.post(
                "/webhooks/feishu",
                json={
                    "type": "url_verification",
                    "token": "坏token",
                    "challenge": "c",
                },
            )
            assert bad_utf.status_code == 401
            ok_null = await h1.post(
                "/webhooks/feishu",
                json={
                    "header": {"token": "fs_ok"},
                    "event": {
                        "sender": {"sender_id": {"open_id": "ou_owner"}},
                        "message": {
                            "message_id": "om_null_root",
                            "chat_id": "oc_dm_real",
                            "root_id": None,
                            "content": json.dumps(
                                {
                                    "text": (
                                        'cfg {"callback_token":'
                                        '"cbt_9988776655"}'
                                    )
                                }
                            ),
                        },
                    },
                },
            )
            assert ok_null.status_code == 200
        await st.sched.drain()
        dm_tasks = await st.ledger.list_tasks_for_thread("feishu:dm:oc_dm_real")
        assert len(dm_tasks) == 1
    finally:
        await srv.close()


async def _stage4_verify_offline_recover_and_cli_guards(
    tmp_path: Path, target_db: Path, ids: tuple[str, str]
) -> None:
    rc_rec = await asyncio.to_thread(
        run_cli,
        ["recover", "--db", str(target_db), "--repo-root", str(REPO_ROOT)],
    )
    assert rc_rec == 0
    check_ledger = NikaLedger(target_db)
    try:
        q_after = await check_ledger.get_task(ids[1])
        p_after = await check_ledger.get_task(ids[0])
        assert q_after is not None and q_after.status == TaskStatus.QUEUED
        assert p_after is not None and p_after.status == TaskStatus.DONE
        assert p_after.final_message_id == "fm_crash_1"
        pending = await check_ledger.list_pending_outbox()
        assert any(r.text == "RECOVERED_FINAL_OK" for r in pending)
        unknown = check_ledger._conn.execute(
            "SELECT 1 FROM session_events "
            "WHERE event_type = 'delivery/unknown' LIMIT 1"
        ).fetchone()
        assert unknown is None
    finally:
        await check_ledger.close()
    sym_out = tmp_path / "sym_bak.db"
    sym_out.symlink_to(tmp_path / "real_target.db")
    with pytest.raises(PermissionError):
        await asyncio.to_thread(
            run_cli, ["backup", "--db", str(target_db), "--out", str(sym_out)]
        )
    exp2 = tmp_path / "exp2"
    await asyncio.to_thread(
        run_cli, ["export", "--db", str(target_db), "--out", str(exp2)]
    )
    raw_jsonl = (exp2 / "main.jsonl").read_text(encoding="utf-8")
    assert "cbt_9988776655" not in raw_jsonl


async def test_cli_check_backup_export_recover_and_launchd_plist(
    tmp_path: Path,
) -> None:
    plist_path = REPO_ROOT / "deploy" / "com.nika.daemon.plist"
    plist_data = plistlib.loads(plist_path.read_bytes())
    assert plist_data["Label"] == "com.nika.daemon"
    assert plist_data["KeepAlive"] is True
    db_check = tmp_path / "chk.db"
    rc = await asyncio.to_thread(
        run_cli, ["check", "--repo-root", str(REPO_ROOT), "--db", str(db_check)]
    )
    assert rc == 0
    fake_tok = "sk-" + "redactme99" * 2
    async with _stage4_stack(tmp_path) as st:
        await st.sched.ingest(
            IngressEnvelope(
                event_id="ev_exp",
                source=IngressSource.FEISHU,
                thread_key="feishu:dm:oc_exp",
                prompt=f"my token is {fake_tok}",
                reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_exp"),
            )
        )
        await st.sched.drain()
        target_db = st.db_path
    await asyncio.to_thread(
        _stage4_verify_cli_sync, tmp_path, target_db, fake_tok
    )


async def test_stage4_blind_review_regressions(tmp_path: Path) -> None:
    async with _stage4_stack(tmp_path) as st:
        await _stage4_check_http_null_root(st)
        pend_id, _, q_id = await _stage4_seed_crash_states(st.ledger, st.store)
        target_db = st.db_path
    await _stage4_verify_offline_recover_and_cli_guards(
        tmp_path, target_db, (pend_id, q_id)
    )


def test_serve_db_path_uses_runtime_config_and_explicit_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "serve-home"
    home.mkdir()
    configured = home / "configured.db"
    explicit = tmp_path / "explicit.db"
    write_minimal_config(home / "config.toml", home, db_path=configured)
    captured: list[Path] = []

    async def _fake_serve(spec: object, env: object) -> int:
        del env
        captured.append(spec.db_path)  # type: ignore[attr-defined]
        return 0

    monkeypatch.setattr(nika_cli, "_serve_async", _fake_serve)
    assert (
        nika_cli.run_cli(["serve"], env_override={"NIKA_HOME": str(home)}) == 0
    )
    assert (
        nika_cli.run_cli(
            ["serve", "--db", str(explicit)],
            env_override={"NIKA_HOME": str(home)},
        )
        == 0
    )
    env_db = tmp_path / "environment.db"
    assert (
        nika_cli.run_cli(
            ["serve"],
            env_override={"NIKA_HOME": str(home), "NIKA_DB_PATH": str(env_db)},
        )
        == 0
    )
    assert captured == [
        configured.resolve(),
        explicit.resolve(),
        env_db.resolve(),
    ]


def test_maintenance_commands_db_path_fallback_and_explicit_override(
    tmp_path: Path,
) -> None:
    home = tmp_path / "maintenance-home"
    home.mkdir()
    configured = home / "configured.db"
    write_minimal_config(home / "config.toml", home, db_path=configured)
    asyncio.run(NikaLedger(configured).close())
    backup_out = tmp_path / "backup.db"
    assert (
        nika_cli.run_cli(
            ["backup", "--home", str(home), "--out", str(backup_out)],
            env_override={},
        )
        == 0
    )
    assert backup_out.is_file()
    assert (
        nika_cli.run_cli(
            ["export", "--home", str(home), "--out", str(tmp_path / "exports")],
            env_override={},
        )
        == 0
    )
    assert (
        nika_cli.run_cli(
            ["recover", "--home", str(home), "--repo-root", str(REPO_ROOT)],
            env_override={},
        )
        == 0
    )
    explicit = tmp_path / "explicit.db"
    asyncio.run(NikaLedger(explicit).close())
    explicit_out = tmp_path / "explicit-backup.db"
    assert (
        nika_cli.run_cli(
            [
                "backup",
                "--home",
                str(home),
                "--db",
                str(explicit),
                "--out",
                str(explicit_out),
            ],
            env_override={},
        )
        == 0
    )
    assert explicit_out.is_file()


def _round10c_load_spike(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(
        name, REPO_ROOT / "scripts" / "spikes" / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def spike_a() -> Any:
    return _round10c_load_spike("spike_a_feishu_ws")


@pytest.fixture
def spike_b() -> Any:
    return _round10c_load_spike("spike_b_lark_cli_auth")


def test_redact_secrets_covers_shell_env_yaml_and_uppercase_json() -> None:
    secrets = {
        "FEISHU_APP_SECRET": "fs-secret",
        "NIKA_POCKET_TOKEN": "pocket-secret",
        "callback_token": "callback-secret",
        "OTHER_API_KEY": "api-secret",
        "YAML_PASSWORD": "yaml-secret",
        "SOME_TOKEN": "json-secret",
    }
    raw = "\n".join(
        (
            f"FEISHU_APP_SECRET={secrets['FEISHU_APP_SECRET']}",
            f'''export NIKA_POCKET_TOKEN="{secrets["NIKA_POCKET_TOKEN"]}"''',
            f"callback_token: {secrets['callback_token']}",
            f"OTHER_API_KEY = '{secrets['OTHER_API_KEY']}'",
            f"YAML_PASSWORD: {secrets['YAML_PASSWORD']}",
            "public_value=visible",
            json.dumps(
                {"SOME_TOKEN": secrets["SOME_TOKEN"], "safe": "visible"}
            ),
        )
    )
    redacted = _redact_secrets(raw)
    for secret in secrets.values():
        assert secret not in redacted
    assert "public_value=visible" in redacted
    assert '"safe": "visible"' in redacted
    assert redacted.count("[REDACTED]") >= len(secrets)
    decoded = json.loads(redacted.splitlines()[-1])
    assert decoded == {"SOME_TOKEN": "[REDACTED]", "safe": "visible"}


def test_redact_lark_config_camel_case_and_escaped_json_secrets() -> None:
    payload = {
        "appId": "cli_keep_this_identifier",
        "appSecret": "lark-app-secret",
        "accessToken": "lark-access-token",
        "refreshToken": "lark-refresh-token",
        "callbackToken": "lark-callback-token",
        "verificationToken": "lark-verification-token",
        "encryptKey": "lark-encrypt-key",
        "apiKey": "lark-api-key",
        "clientSecret": "lark-client-secret",
        "password": 'p"ass"word',
    }
    redacted = _redact_secrets(json.dumps(payload))
    parsed = json.loads(redacted)
    assert parsed["appId"] == payload["appId"]
    for key, value in payload.items():
        if key != "appId":
            assert parsed[key] == "[REDACTED]", key
            assert str(value) not in redacted


def test_redact_env_encrypt_key_and_embedded_json_assignment() -> None:
    raw = "\n".join(
        (
            "NIKA_FEISHU_ENCRYPT_KEY=feishu-encrypt-secret",
            "callbackToken=camel-secret",
            "password: my secret phrase",
            "FEISHU_APP_SECRET=my secret value",
            "DOTENV_TOKEN=multi word secret # keep-this-comment",
            json.dumps({"text": "TOKEN=hello"}),
        )
    )
    redacted = _redact_secrets(raw)
    lines = redacted.splitlines()
    assert lines[0] == "NIKA_FEISHU_ENCRYPT_KEY=[REDACTED]"
    assert lines[1] == "callbackToken=[REDACTED]"
    assert lines[2] == "password: [REDACTED]"
    assert lines[3] == "FEISHU_APP_SECRET=[REDACTED]"
    assert lines[4] == "DOTENV_TOKEN=[REDACTED] # keep-this-comment"
    assert json.loads(lines[5]) == {"text": "TOKEN=[REDACTED]"}
    assert "feishu-encrypt-secret" not in redacted
    assert "camel-secret" not in redacted
    assert "my secret phrase" not in redacted
    assert "my secret value" not in redacted
    assert "multi word secret" not in redacted


def test_redact_unquoted_secret_allows_literal_hash() -> None:
    raw = "\n".join(
        (
            "PASSWORD=p@ss#w0rd!",
            "FEISHU_APP_SECRET=abc#def # trailing comment",
            "DOTENV_TOKEN=multi word secret # keep-this-comment",
            json.dumps({"text": "TOKEN=hello#world"}),
        )
    )
    redacted = _redact_secrets(raw)
    lines = redacted.splitlines()
    assert lines[0] == "PASSWORD=[REDACTED]"
    assert lines[1] == "FEISHU_APP_SECRET=[REDACTED] # trailing comment"
    assert lines[2] == "DOTENV_TOKEN=[REDACTED] # keep-this-comment"
    assert json.loads(lines[3]) == {"text": "TOKEN=[REDACTED]"}
    for secret in ("p@ss#w0rd!", "abc#def", "multi word secret", "hello#world"):
        assert secret not in redacted


def test_grouped_export_rejects_specialist_path_traversal(
    tmp_path: Path,
) -> None:
    out_dir = tmp_path / "exports"
    for specialist in ("/tmp/x", "../../x", "../x", "a/b", "", ".", ".."):
        with pytest.raises(ValueError, match="Unsafe specialist name"):
            _write_grouped_jsonl(
                out_dir, [{"specialist": specialist, "task_id": "task"}]
            )
        assert list(out_dir.iterdir()) == []
    counts = _write_grouped_jsonl(
        out_dir, [{"specialist": "main", "task_id": "task"}]
    )
    assert counts == {"main": 1}
    assert (out_dir / "main.jsonl").is_file()


def test_ensure_nika_home_enforces_private_permissions(tmp_path: Path) -> None:
    home = tmp_path / ".nika"
    (home / "extensions" / "hooks").mkdir(parents=True)
    home.chmod(493)
    (home / "extensions").chmod(493)
    (home / "extensions" / "hooks").chmod(493)
    ensured = ensure_nika_home(home)
    managed = (
        ensured,
        ensured / "attachments",
        ensured / "extensions",
        ensured / "extensions" / "hooks",
        ensured / "extensions" / "tools",
        ensured / "logs",
        ensured / "scratch",
    )
    for path in managed:
        assert stat.S_IMODE(path.stat().st_mode) == 448


def test_check_uses_production_runtime_and_reports_missing_backends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "check-home"
    home.mkdir()
    config_path = home / "config.toml"
    config_path.write_text(
        f'''\n[runtime]\nhome_dir = "{home}"\ndb_path = "{home / "check.db"}"\nmemory_dir = "{home / "memory"}"\nextensions_dir = "{home / "extensions"}"\nattachments_dir = "{home / "attachments"}"\n[providers.primary]\nprotocol = "openai"\nbase_url = "http://127.0.0.1:9/v1"\napi_key_env = "ROUND10C_MODEL_KEY"\n[models.fast]\nprovider = "primary"\nmodel_id = "test-model"\n[specialists.main]\nmodel = "fast"\ntools = ["session_ctl"]\n[feishu]\ncredentials_source = "none"\n''',
        encoding="utf-8",
    )
    argv = [
        "check",
        "--repo-root",
        str(REPO_ROOT),
        "--db",
        str(home / "check.db"),
        "--config",
        str(config_path),
    ]
    assert (
        nika_cli.run_cli(argv, env_override={"ROUND10C_MODEL_KEY": "key"}) == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert "pocket" in payload["disabled_tools"]
    assert "bash" not in payload["disabled_tools"]
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            'tools = ["session_ctl"]', 'tools = ["session_ctl", "pocket"]'
        ),
        encoding="utf-8",
    )
    assert (
        nika_cli.run_cli(argv, env_override={"ROUND10C_MODEL_KEY": "key"}) == 1
    )
    failed = json.loads(capsys.readouterr().out)
    assert failed["status"] == "error"
    assert "NIKA_POCKET_BASE_URL" in failed["assembly_error"]
    assert "pocket" in failed["assembly_error"]


def test_check_without_config_uses_nika_home_production_assembly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "default-check-home"
    home.mkdir()
    (home / "config.toml").write_text(
        f'''\n[runtime]\nhome_dir = "{home}"\ndb_path = "{home / "check.db"}"\nmemory_dir = "{home / "memory"}"\nextensions_dir = "{home / "extensions"}"\nattachments_dir = "{home / "attachments"}"\n[providers.primary]\nprotocol = "openai"\nbase_url = "http://127.0.0.1:9/v1"\napi_key_env = "ROUND10C_MODEL_KEY"\n[models.fast]\nprovider = "primary"\nmodel_id = "test-model"\n[feishu]\nlark_cli_config = "{home / "missing-lark.json"}"\n''',
        encoding="utf-8",
    )
    rc = nika_cli.run_cli(
        [
            "check",
            "--repo-root",
            str(REPO_ROOT),
            "--db",
            str(home / "check.db"),
        ],
        env_override={"NIKA_HOME": str(home), "ROUND10C_MODEL_KEY": "key"},
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert "credentials are required" in payload["assembly_error"]


def test_spike_a_exit_status_reflects_failed_probe(
    monkeypatch: pytest.MonkeyPatch, spike_a: Any
) -> None:
    monkeypatch.setattr(
        spike_a, "_load_local_lark_app", lambda: ("app", "secret")
    )

    def _run(args: list[str], timeout: float = 10.0) -> dict[str, Any]:
        del timeout
        if args[:2] == ["event", "list"]:
            return {
                "returncode": 0,
                "stdout": json.dumps({"events": [{"key": "docs.comment"}]}),
                "stderr": "",
                "elapsed_ms": 1.0,
            }
        return {
            "returncode": 0,
            "stdout": "",
            "stderr": "[event] ready",
            "elapsed_ms": 1.0,
        }

    healthy = {
        "available": True,
        "has_cardkit_v1_api": True,
        "ws_connect_ok": True,
        "thread_to_asyncio_bridge_ok": True,
    }
    monkeypatch.setattr(spike_a, "_run_lark_cli", _run)
    monkeypatch.setattr(spike_a, "_probe_lark_oapi_ws", lambda _a, _s: healthy)
    monkeypatch.setattr(
        spike_a,
        "_probe_card_throttle_degradation",
        lambda: {"degraded_without_abort": True},
    )
    assert spike_a._main() == 0
    monkeypatch.setattr(
        spike_a,
        "_probe_lark_oapi_ws",
        lambda _a, _s: {**healthy, "ws_connect_ok": False},
    )
    assert spike_a._main() == 1


def test_spike_b_exit_status_reflects_auth_and_scope_failures(
    monkeypatch: pytest.MonkeyPatch, spike_b: Any
) -> None:
    scopes = "im:message:readonly im:message.reactions:write_only docx:document:readonly docx:document:write_only docs:document.comment:read wiki:node:read base:app:read sheets:spreadsheet:read slides:presentation:read minutes:minutes.basic:read task:task:read mail:user_mailbox.message:modify offline_access"

    def _run(
        args: list[str], env_override: dict[str, str] | None = None
    ) -> dict[str, Any]:
        if env_override and "HOME" in env_override:
            return {"returncode": 3, "stdout": "", "stderr": "auth required"}
        if args[:2] == ["auth", "status"]:
            return {
                "returncode": 0,
                "stdout": json.dumps(
                    {
                        "identities": {
                            "bot": {"available": True},
                            "user": {
                                "available": True,
                                "scope": scopes,
                                "tokenStatus": "valid",
                            },
                        }
                    }
                ),
                "stderr": "",
            }
        return {"returncode": 0, "stdout": '{"ok": true}', "stderr": ""}

    monkeypatch.setattr(spike_b, "_run", _run)
    assert spike_b._main() == 0
    original_run = _run

    def _missing_scope(
        args: list[str], env_override: dict[str, str] | None = None
    ) -> dict[str, Any]:
        result = original_run(args, env_override)
        if args[:2] == ["auth", "status"]:
            payload = json.loads(result["stdout"])
            payload["identities"]["user"]["scope"] = "offline_access"
            result["stdout"] = json.dumps(payload)
        return result

    monkeypatch.setattr(spike_b, "_run", _missing_scope)
    assert spike_b._main() == 1


async def test_list_threads_feishu_filter_includes_exact_feishu_source(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "src_filter.db")
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="feishu:om_exact",
                source=IngressSource.FEISHU,
                thread_key="feishu:thread:om_exact",
                prompt="exact feishu source",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        thread = await ledger.get_thread("feishu:thread:om_exact")
        assert thread is not None and thread.source == "feishu"
        rows = await ledger.list_threads(source="feishu")
        assert "feishu:thread:om_exact" in {r.thread_key for r in rows}
    finally:
        await ledger.close()
