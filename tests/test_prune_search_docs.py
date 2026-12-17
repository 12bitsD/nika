"""Bounded `search_docs` cap plus the `prune_search_docs.py` maintenance tool."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from nextloop import EventType, SQLiteEventStore

from nika.storage.db import NikaLedger
from nika.storage.search_index import (
    _DOC_HEAD_CHARS,
    _DOC_TAIL_CHARS,
    _MAX_DOC_CHARS,
    _prepare_doc_text,
    clip_doc_text,
)
from tests.support import REPO_ROOT
from tests.test_search_messages import (
    _seed_thread_turn,
    _tool_call_payload,
    _tool_result_payload,
)

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import prune_search_docs as prune  # noqa: E402  # type: ignore

_LONG_OUT = (
    "HEAD_UNIQUE_MARKER "
    + "L" * 20_000
    + " TAIL_UNIQUE_MARKER PermissionError: /etc/shadow"
)
_LEGACY_OUT = (
    "HEAD_UNIQUE_MARKER "
    + "L" * 8_000
    + " MIDDLE_DROPPED_MARKER "
    + "L" * 8_000
    + " TAIL_UNIQUE_MARKER"
)


def test_cap_constants_and_truncation_boundaries() -> None:
    assert (_MAX_DOC_CHARS, _DOC_HEAD_CHARS, _DOC_TAIL_CHARS) == (
        2_048,
        1_536,
        512,
    )
    exact = "a" * _MAX_DOC_CHARS
    assert clip_doc_text(exact) == (exact, 0)
    clipped, truncated = clip_doc_text("a" * (_MAX_DOC_CHARS + 1))
    assert truncated == 1
    assert len(clipped) == _MAX_DOC_CHARS
    assert "\n…[truncated]…\n" in clipped
    head, _marker, tail = clipped.partition("\n…[truncated]…\n")
    assert len(head) == _DOC_HEAD_CHARS
    assert len(tail) == _DOC_TAIL_CHARS - len("\n…[truncated]…\n")
    # Already-clipped text is a fixed point (pruner is idempotent).
    assert clip_doc_text(clipped) == (clipped, 0)
    # Write path shares the same clipping helper.
    raw_text, raw_flag = _prepare_doc_text("a" * (_MAX_DOC_CHARS + 1))
    assert (raw_text, raw_flag) == (clipped, 1)


def _db_path(tmp_path: Path) -> Path:
    return tmp_path / "search.db"


async def _index_long_tool_result(tmp_path: Path) -> tuple[Path, str]:
    db_path = _db_path(tmp_path)
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    try:
        events = [
            (EventType.USER_MESSAGE, 0, {"role": "user", "content": "查"}),
            (
                EventType.TOOL_CALL,
                1,
                _tool_call_payload("bash", '{"command": "cat x"}', "c1"),
            ),
            (
                EventType.TOOL_RESULT,
                1,
                _tool_result_payload("c1", "bash", _LONG_OUT, is_error=True),
            ),
            (
                EventType.ASSISTANT_MESSAGE,
                2,
                {"role": "assistant", "content": "done"},
            ),
        ]
        _tid, session_id = await _seed_thread_turn(
            ledger,
            store,
            event_id="ev_cap",
            thread_key="web:cap",
            prompt="查",
            events=events,
        )
        await ledger.index_search_backlog()
    finally:
        store.close()
        await ledger.close()
    return db_path, session_id


def _rows(db_path: Path) -> list[tuple[int, int, str]]:
    conn = sqlite3.connect(str(db_path))
    try:
        return [
            (int(r[0]), int(r[1]), str(r[2]))
            for r in conn.execute(
                "SELECT doc_id, truncated, content FROM search_docs "
                "ORDER BY doc_id"
            )
        ]
    finally:
        conn.close()


def _legacy_row(db_path: Path, doc_id: int, content: str) -> None:
    """Rewrite one doc to a pre-cap row, keeping the FTS index in sync."""
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        old = str(
            conn.execute(
                "SELECT content FROM search_docs WHERE doc_id = ?", (doc_id,)
            ).fetchone()[0]
        )
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO search_fts(search_fts, rowid, content) "
            "VALUES ('delete', ?, ?)",
            (doc_id, old),
        )
        conn.execute(
            "INSERT INTO search_fts(rowid, content) VALUES (?, ?)",
            (doc_id, content),
        )
        conn.execute(
            "UPDATE search_docs SET content = ?, truncated = 1 WHERE doc_id = ?",
            (content, doc_id),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()


async def test_indexed_tool_result_is_capped_and_searchable(
    tmp_path: Path,
) -> None:
    db_path, _session = await _index_long_tool_result(tmp_path)
    rows = _rows(db_path)
    long_rows = [r for r in rows if "HEAD_UNIQUE_MARKER" in r[2]]
    assert long_rows, "long tool result was not indexed"
    doc_id, truncated, content = long_rows[0]
    assert len(content) == _MAX_DOC_CHARS
    assert truncated == 1
    assert "HEAD_UNIQUE_MARKER" in content[:200]
    assert content.endswith("PermissionError: /etc/shadow")

    ledger = NikaLedger(db_path)
    try:
        for query in (
            "HEAD_UNIQUE_MARKER",
            "TAIL_UNIQUE_MARKER",
            "PermissionError",
        ):
            hits, _ = await ledger.search_messages(query)
            assert any(h.doc_id == doc_id for h in hits), query
        hit = next(
            h
            for h in (await ledger.search_messages("PermissionError"))[0]
            if h.doc_id == doc_id
        )
        assert hit.truncated is True
    finally:
        await ledger.close()


async def test_dry_run_reports_without_writing(tmp_path: Path) -> None:
    db_path, _session = await _index_long_tool_result(tmp_path)
    rows = _rows(db_path)
    doc_id = next(r[0] for r in rows if "HEAD_UNIQUE_MARKER" in r[2])
    _legacy_row(db_path, doc_id, _LEGACY_OUT)
    before = _rows(db_path)

    rc = prune.main(
        ["--db", str(db_path), "--dry-run", "--batch-size", "8"]
    )
    assert rc == 0
    assert _rows(db_path) == before


async def test_apply_clips_resyncs_fts_and_is_idempotent(
    tmp_path: Path,
) -> None:
    db_path, _session = await _index_long_tool_result(tmp_path)
    rows = _rows(db_path)
    doc_id = next(r[0] for r in rows if "HEAD_UNIQUE_MARKER" in r[2])
    _legacy_row(db_path, doc_id, _LEGACY_OUT)
    assert (
        next(c for i, _t, c in _rows(db_path) if i == doc_id)
        == _LEGACY_OUT
    )

    rc = prune.main(
        ["--db", str(db_path), "--apply", "--batch-size", "4", "--sleep", "0"]
    )
    assert rc == 0
    content = next(c for i, _t, c in _rows(db_path) if i == doc_id)
    assert len(content) == _MAX_DOC_CHARS
    assert content.startswith("HEAD_UNIQUE_MARKER")
    assert content.endswith("TAIL_UNIQUE_MARKER")
    assert "\n…[truncated]…\n" in content

    ledger = NikaLedger(db_path)
    try:
        for query in ("HEAD_UNIQUE_MARKER", "TAIL_UNIQUE_MARKER"):
            hits, _ = await ledger.search_messages(query)
            assert any(h.doc_id == doc_id for h in hits), query
        # The clipped middle must be gone from the FTS index too.
        stale, _ = await ledger.search_messages("MIDDLE_DROPPED_MARKER")
        assert all(h.doc_id != doc_id for h in stale)
    finally:
        await ledger.close()

    rc = prune.main(["--db", str(db_path), "--verify", "--sample", "50"])
    assert rc == 0

    # Second apply is a no-op: everything is within the cap.
    rc = prune.main(["--db", str(db_path), "--dry-run"])
    assert rc == 0


def _verify_report(
    db_path: Path, capsys: Any, *extra: str
) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    rc = prune.main(
        ["--db", str(db_path), "--verify", "--sample", "50", *extra]
    )
    return rc, json.loads(capsys.readouterr().out)


async def _tamper_target(tmp_path: Path) -> tuple[Path, int, str]:
    """Legacy 16K doc -> pruned to the cap; returns (db, doc_id, content)."""
    db_path, _session = await _index_long_tool_result(tmp_path)
    doc_id = next(
        r[0] for r in _rows(db_path) if "HEAD_UNIQUE_MARKER" in r[2]
    )
    _legacy_row(db_path, doc_id, _LEGACY_OUT)
    rc = prune.main(
        ["--db", str(db_path), "--apply", "--batch-size", "4", "--sleep", "0"]
    )
    assert rc == 0
    content = next(c for i, _t, c in _rows(db_path) if i == doc_id)
    return db_path, doc_id, content


def _fts_delete(db_path: Path, doc_id: int, content: str) -> None:
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO search_fts(search_fts, rowid, content) "
            "VALUES ('delete', ?, ?)",
            (doc_id, content),
        )
    finally:
        conn.close()


async def test_verify_detects_missing_fts_row(
    tmp_path: Path, capsys: Any
) -> None:
    db_path, doc_id, content = await _tamper_target(tmp_path)
    _fts_delete(db_path, doc_id, content)
    rc, report = _verify_report(db_path, capsys)
    assert rc == 1
    assert report["ok"] is False
    assert report["integrity_check"].startswith("failed")
    assert any(
        "out of sync" in err for err in report["errors"]
    ), report["errors"]


async def test_verify_detects_content_mismatch(
    tmp_path: Path, capsys: Any
) -> None:
    db_path, doc_id, _content = await _tamper_target(tmp_path)
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute(
            "UPDATE search_docs SET content = content || ? WHERE doc_id = ?",
            (" TAIL_TOKEN_LOST_MARK", doc_id),
        )
    finally:
        conn.close()
    rc, report = _verify_report(db_path, capsys)
    assert rc == 1
    assert report["integrity_check"].startswith("failed")


async def test_verify_detects_lost_tail_token_without_integrity_check(
    tmp_path: Path, capsys: Any
) -> None:
    """Even with integrity-check skipped the tail probe must catch drift."""
    db_path, doc_id, content = await _tamper_target(tmp_path)
    head_only = content[:1536]
    _fts_delete(db_path, doc_id, content)
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute(
            "INSERT INTO search_fts(rowid, content) VALUES (?, ?)",
            (doc_id, head_only),
        )
    finally:
        conn.close()
    rc, report = _verify_report(db_path, capsys, "--skip-integrity-check")
    assert rc == 1
    assert report["ok"] is False
    assert "integrity_check" not in report
    assert any(
        "tail token" in err for err in report["errors"]
    ), report["errors"]
    assert report["tail_hits"] < report["sampled_docs"]


async def test_verify_probes_cjk_docs_without_ascii_tokens(
    tmp_path: Path, capsys: Any
) -> None:
    db_path = tmp_path / "cjk.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    cjk_long = (
        "头部标识甲乙丙"
        + "汉字内容测试数据" * 400
        + "尾部标识丁戊己庚辛"
    )
    try:
        events = [
            (EventType.USER_MESSAGE, 0, {"role": "user", "content": "检索"}),
            (
                EventType.TOOL_CALL,
                1,
                _tool_call_payload("bash", '{"command": "cat x"}', "c1"),
            ),
            (
                EventType.TOOL_RESULT,
                1,
                _tool_result_payload("c1", "bash", cjk_long, is_error=True),
            ),
        ]
        await _seed_thread_turn(
            ledger,
            store,
            event_id="ev_cjk",
            thread_key="web:cjk",
            prompt="检索",
            events=events,
        )
        await ledger.index_search_backlog()
    finally:
        store.close()
        await ledger.close()
    rc, report = _verify_report(db_path, capsys)
    assert rc == 0, report
    assert report["ok"] is True
    assert report["sampled_docs"] >= 1
    assert report["head_hits"] == report["sampled_docs"]
    assert report["tail_hits"] == report["sampled_docs"]


def test_probe_tokens_skip_marker_and_accept_cjk() -> None:
    marker = "\n…[truncated]…\n"
    content = "乙" * 1536 + marker + "丙" * 497
    assert len(content) == 2048
    head_token, tail_token = prune._probe_tokens(content)
    assert head_token and tail_token
    assert head_token != "truncated" and tail_token != "truncated"
    assert set(head_token) == {"乙"}
    assert set(tail_token) == {"丙"}
    # Head probe comes from the kept head region, tail from the kept tail.
    assert head_token in content[:1536]
    assert tail_token in content[-512:]
    # Short docs (regions overlap) still yield one usable probe.
    short = "乙" * 40 + marker + "丙" * 40
    short_head, short_tail = prune._probe_tokens(short)
    assert set(short_head) == {"丙"}
    assert short_tail == ""
    # A marker-only / punctuation-only doc yields no probe token.
    assert prune._probe_tokens("ab -+ …" + marker) == ("", "")


def test_verify_fails_when_no_probe_tokens_exist(
    tmp_path: Path, capsys: Any
) -> None:
    from nika.storage.search_index import SEARCH_SCHEMA_SQL

    db_path = tmp_path / "probe_free.db"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.executescript(SEARCH_SCHEMA_SQL)
        conn.execute(
            "INSERT INTO search_docs(source_rowid, thread_key, task_id, "
            "session_id, source, specialist, kind, turn, step, event_seq, "
            "occurred_at, truncated, content) "
            "VALUES (1, 't', 'k', 's', 'web', 'main', 'tool_result', 1, 1, "
            "1, '2026-01-01', 0, 'ab -+ …')"
        )
    finally:
        conn.close()
    rc, report = _verify_report(db_path, capsys)
    assert rc == 1
    assert report["ok"] is False
    assert report["sampled_docs"] == 0
    assert any(
        "no probe tokens" in err for err in report["errors"]
    ), report["errors"]


def test_verify_and_dry_run_require_a_mode(tmp_path: Path) -> None:
    db_path = tmp_path / "empty.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE search_docs (doc_id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    assert prune.main(["--db", str(db_path)]) == 2
    assert prune.main(["--db", str(db_path), "--dry-run", "--apply"]) == 2
    assert (
        prune.main(["--db", str(db_path), "--verify", "--apply"]) == 2
    )
    assert (
        prune.main(["--db", str(tmp_path / "missing.db"), "--dry-run"]) == 2
    )


def test_incremental_vacuum_reports_and_skips(tmp_path: Path) -> None:
    plain = tmp_path / "plain.db"
    conn = sqlite3.connect(str(plain))
    conn.execute("CREATE TABLE t (x TEXT)")
    conn.execute("INSERT INTO t VALUES ('" + "a" * 5000 + "')")
    conn.commit()
    conn.close()
    report = prune._incremental_vacuum(plain)
    assert report["skipped"] == "auto_vacuum=0"
    assert report["mode"] == "incremental-vacuum"

    inc = tmp_path / "incremental.db"
    conn = sqlite3.connect(str(inc), isolation_level=None)
    conn.execute("PRAGMA auto_vacuum=2")
    conn.execute("CREATE TABLE t (x TEXT)")
    for _ in range(40):
        conn.execute("INSERT INTO t VALUES ('" + "b" * 4000 + "')")
    conn.execute("DELETE FROM t WHERE rowid > 5")
    conn.close()
    size_before = inc.stat().st_size
    report = prune._incremental_vacuum(inc, sleep_s=0.0)
    assert "skipped" not in report
    assert report["steps"] >= 1
    assert report["size_bytes_after"] <= size_before


async def test_apply_combined_with_incremental_vacuum_cli(
    tmp_path: Path, capsys: Any
) -> None:
    db_path, _session = await _index_long_tool_result(tmp_path)
    doc_id = next(
        r[0] for r in _rows(db_path) if "HEAD_UNIQUE_MARKER" in r[2]
    )
    _legacy_row(db_path, doc_id, _LEGACY_OUT)
    rc = prune.main(
        [
            "--db",
            str(db_path),
            "--apply",
            "--incremental-vacuum",
            "--batch-size",
            "4",
            "--sleep",
            "0",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["results"][0]["mode"] == "apply"
    assert payload["results"][0]["docs_rewritten"] == 1
    vacuum = payload["results"][1]
    assert vacuum["mode"] == "incremental-vacuum"
    # Ledger DBs keep the default auto_vacuum=0, so the vac step reports it.
    assert vacuum.get("skipped") == "auto_vacuum=0"
