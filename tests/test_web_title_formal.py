"""Formal exhaustive proofs for the web sidebar session-title chain.

Two coupled machines are model-checked against the **real** code:

1. Client FSM — the shipped ``src/nika/web/static/sidebar.js`` ``ThreadListModel``
   driven through ``tests.support.run_web_module`` (real ES module in Node).
2. Server FSM — a real ``NikaLedger`` plus the real HTTP app
   (``create_http_app``) queried over ``httpx.ASGITransport``.

Model of one thread ``TK = "web:1797507001974"``:

* Server state: ``c`` (``custom_title``, ``⊥ = ""`` | string ``C``) and ``a``
  (auto title derived from the first ingress prompt, ``⊥ | A``).
* Client state: ``t`` (row ``title``), ``u`` (row ``custom_title``),
  ``l`` (``localTitles[TK]``) and ``d = titleFor(TK) = u || t || l || fallback``.

Operations (client machine, 8 of them):
  ``list`` / ``page``  — ``setThreads`` from ``GET /api/threads``
  ``open``             — ``applyHistoryThread`` with a current ``/history`` wire
  ``openStale``        — same, but the payload is a snapshot taken before the
                         latest title change (in-flight ``/history`` racing a
                         newer list/SSE; the wire title then degrades to TK)
  ``sse``              — ``title_updated`` → ``setCustomTitle`` + ``row.title``
  ``renameC`` / ``renameClear`` — ``PUT /title`` success path (set + clear)
  ``ingress``          — first ingress prompt lands server-side (no push)

Exhaustion: the reachable state space is closured (BFS, every op from every
state), and independently **all** op sequences of length 8 are replayed with
memoisation on (state, remaining depth) — so every one of the 8^8 = 16,777,216
length-8 sequences is checked against I1/I2/I3/I4, not just the closure.

Invariants asserted here:
  I1  ``c ≠ ⊥`` ⇒ client shows ``c``
  I2  ``c = ⊥, a ≠ ⊥`` (once seen) ⇒ client shows ``a``, never ``web/<ts>``
  I3  explicit clear ⇒ client shows ``a`` (or ``TK`` when ``a = ⊥``); the
      ``localTitles`` residue clause is asserted separately (I3 residue tests)
  I4  after a fresh list/open/SSE the client equals
      ``display_thread_title`` (with the ``thread_key`` fallback)
  I5  server equivalence: ``/api/threads`` == ``/history`` ==
      ``/history/sync`` reset == ``/panels`` wire == ``PUT /title`` response,
      for plain **and** secret-like first prompts (both must go through the one
      canonical ``redacted_auto_title`` helper)
  I6  upsert order independence: ``c`` only moves on an explicit
      ``set_thread_title`` and is never clobbered by ``ensure_thread`` /
      first-ingress landing

I3's ``localTitles`` residue clauses are asserted directly (see
``test_i3_*`` below): an explicit clear drops the cached local title whether or
not the row is present in the current sidebar page.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import (
    auto_title_from_prompt,
    redacted_auto_title,
)
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.web.http_client_api import ClientThreadApi
from tests.support import STATIC_URI
from tests.support import run_web_module as _run_node

TK = "web:1797507001974"
CUSTOM = "我的会话"
AUTO = "修复登录页"
FALLBACK = "web/1797507001974"
SECRET_PROMPT = "https://user:pass@example.com/x"


# ===========================================================================
# PART 1 — CLIENT FSM (real sidebar.js ThreadListModel) : I1 / I2 / I3 / I4
# ===========================================================================

_CLIENT_BFS_JS = f"""
import {{ ThreadListModel }} from '{STATIC_URI}sidebar.js';

const TK = '{TK}';
const A = '{AUTO}';
const C = '{CUSTOM}';
const FALLBACK = '{FALLBACK}';
const disp = (c, a) => c || a || TK;
const wire = (c, a) => ({{ thread_key: TK, title: disp(c, a), custom_title: c }});

function build(cli) {{
  const m = new ThreadListModel();
  m.localTitles = {{}};
  if (cli.l !== null) m.localTitles[TK] = cli.l;
  const row = {{ thread_key: TK, title: cli.t, custom_title: cli.u, source: 'web' }};
  m.threads = [row];
  m.byKey = new Map([[TK, row]]);
  return m;
}}

function pack(m, srv, seenA) {{
  const row = m.byKey.get(TK);
  return {{
    srv: {{ c: srv.c, a: srv.a }},
    seenA,
    cli: {{
      t: row ? row.title || '' : '',
      u: row ? row.custom_title || '' : '',
      l: m.localTitles[TK] ?? null,
      d: m.titleFor(TK),
    }},
  }};
}}

const OPS = ['list', 'page', 'open', 'openStale', 'sse',
             'renameC', 'renameClear', 'ingress'];
const CARRIERS = new Set(['list', 'page', 'open', 'openStale', 'sse']);

function step(s, op) {{
  const m = build(s.cli);
  let srv = {{ ...s.srv }};
  let seenA = s.seenA;
  if (op === 'list') {{
    m.setThreads([wire(srv.c, srv.a)], '', [], {{}});
    seenA = srv.a;
  }} else if (op === 'page') {{
    m.setThreads([wire(srv.c, srv.a)], '', [],
      {{ resetOrder: true, prependFresh: false }});
    seenA = srv.a;
  }} else if (op === 'open') {{
    m.applyHistoryThread(wire(srv.c, srv.a));
    seenA = srv.a;
  }} else if (op === 'openStale') {{
    m.applyHistoryThread(wire(srv.c, ''));
  }} else if (op === 'sse') {{
    const payload = {{ title: disp(srv.c, srv.a), custom_title: srv.c }};
    m.setCustomTitle(TK, payload.custom_title || '');
    const r = m.byKey.get(TK);
    if (r && payload.title) r.title = payload.title;
    seenA = srv.a;
  }} else if (op === 'renameC' || op === 'renameClear') {{
    srv = {{ ...srv, c: op === 'renameC' ? C : '' }};
    const data = {{ ok: true, thread_key: TK,
                    title: disp(srv.c, srv.a), custom_title: srv.c }};
    m.setCustomTitle(TK, data.custom_title || '');
    const r = m.byKey.get(TK);
    if (data.title && r) r.title = data.title;
    seenA = srv.a;
  }} else if (op === 'ingress') {{
    srv = {{ ...srv, a: A }};
  }}
  return pack(m, srv, seenA);
}}

const INITIAL = {{
  srv: {{ c: '', a: '' }},
  seenA: '',
  cli: {{ t: TK, u: '', l: null, d: TK }},
}};
const stateKey = (s) => JSON.stringify([s.srv, s.seenA, s.cli]);

const INVARIANTS = [
  {{ id: 'I1', check: (s, op, n) => n.srv.c === '' || n.cli.d === n.srv.c }},
  {{ id: 'I2', check: (s, op, n) =>
      n.srv.c !== '' || n.seenA === '' || n.cli.d === n.seenA }},
  {{ id: 'I3', check: (s, op, n) =>
      op !== 'renameClear' || n.cli.d === (n.srv.a || TK) }},
  {{ id: 'I3b', check: (s, op, n) =>
      op !== 'renameClear'
      || n.cli.l === null
      || n.cli.l === n.srv.a }},
  {{ id: 'I4', check: (s, op, n) =>
      !CARRIERS.has(op) || n.cli.d === (n.srv.c || n.seenA || TK) }},
  {{ id: 'I4b', check: (s, op, n) =>
      !CARRIERS.has(op) || n.cli.d !== FALLBACK }},
];

// (a) state-space closure
const seenStates = new Map([[stateKey(INITIAL), INITIAL]]);
const queue = [INITIAL];
const transitions = new Set();
while (queue.length) {{
  const s = queue.shift();
  for (const op of OPS) {{
    const n = step(s, op);
    transitions.add(stateKey(s) + '|' + op);
    const k = stateKey(n);
    if (!seenStates.has(k)) {{ seenStates.set(k, n); queue.push(n); }}
  }}
}}

// (b) every op sequence of length DEPTH (memoised on state + remaining)
const DEPTH = 8;
const memo = new Map();
const bad = new Map();
function visit(s, remaining) {{
  if (remaining === 0) return 1;
  const mk = stateKey(s) + '@' + remaining;
  if (memo.has(mk)) return memo.get(mk);
  let count = 0;
  for (const op of OPS) {{
    const n = step(s, op);
    for (const inv of INVARIANTS) {{
      if (!inv.check(s, op, n)) {{
        const bk = inv.id + '|' + op + '|' + stateKey(s);
        if (!bad.has(bk)) {{
          bad.set(bk, {{ inv: inv.id, op, from: s, to: n }});
        }}
      }}
    }}
    count += visit(n, remaining - 1);
  }}
  memo.set(mk, count);
  return count;
}}
const sequences = visit(INITIAL, DEPTH);

console.log(JSON.stringify({{
  depth: DEPTH,
  ops: OPS.length,
  sequences,
  states: seenStates.size,
  transitions: transitions.size,
  invariantChecks: sequences * DEPTH * INVARIANTS.length,
  violations: [...bad.values()],
}}));
"""


def test_i1_i2_i3_i4_client_title_fsm_bfs() -> None:
    out = _run_node(_CLIENT_BFS_JS)
    assert out["depth"] == 8
    assert out["sequences"] == out["ops"] ** out["depth"]
    # `localTitles` is now derived from the row's custom title (clearing it
    # deletes the cache entry), so the closure no longer has a stale-cache
    # dimension: 7 states / 56 transitions instead of the pre-fix 10+ / 60+.
    assert out["states"] >= 7, out["states"]
    assert out["transitions"] >= 56, out["transitions"]
    assert out["violations"] == [], out["violations"]


_PROBE_STALE_LOCAL_TITLE_JS = f"""
import {{ ThreadListModel }} from '{STATIC_URI}sidebar.js';

const TK = '{TK}';
function seeded() {{
  const m = new ThreadListModel();
  m.localTitles = {{}};
  const row = {{ thread_key: TK, title: '{AUTO}', custom_title: '', source: 'web' }};
  m.threads = [row];
  m.byKey = new Map([[TK, row]]);
  return m;
}}

// (1) row present: open a custom-titled session, then clear the custom title
const a = seeded();
a.applyHistoryThread({{ thread_key: TK, title: '{CUSTOM}', custom_title: '{CUSTOM}' }});
const afterOpen = a.localTitles[TK] ?? null;
a.setCustomTitle(TK, '');
const rowA = a.byKey.get(TK);
rowA.title = '{AUTO}';
const outA = {{ afterOpen, l: a.localTitles[TK] ?? null, display: a.titleFor(TK) }};

// (2) row absent (thread not in the current sidebar page): rename, then clear
const b = new ThreadListModel();
b.localTitles = {{}};
b.threads = [];
b.byKey = new Map();
b.setCustomTitle(TK, '{CUSTOM}');
const renamed = b.titleFor(TK);
b.setCustomTitle(TK, '');
const outB = {{ renamed, l: b.localTitles[TK] ?? null, display: b.titleFor(TK) }};

console.log(JSON.stringify({{ rowPresent: outA, rowAbsent: outB }}));
"""


def test_client_probe_reaches_both_states() -> None:
    """Guard: the probe really reaches the states the residue tests assert."""
    out = _run_node(_PROBE_STALE_LOCAL_TITLE_JS)
    assert out["rowPresent"]["afterOpen"] == CUSTOM
    assert out["rowPresent"]["display"] == AUTO
    assert out["rowAbsent"]["renamed"] == CUSTOM


def test_i3_clear_title_leaves_no_stale_local_title() -> None:
    out = _run_node(_PROBE_STALE_LOCAL_TITLE_JS)["rowPresent"]
    assert out["l"] is None


def test_i3_clear_title_without_row_drops_stale_display() -> None:
    out = _run_node(_PROBE_STALE_LOCAL_TITLE_JS)["rowAbsent"]
    assert out["l"] is None
    assert out["display"] == FALLBACK


def test_i3_server_clear_never_restores_old_custom_name_via_history() -> None:
    out = _run_node(
        f"import {{ ThreadListModel }} from '{STATIC_URI}sidebar.js';\n"
        "const TK = '" + TK + "';\n"
        "const m = new ThreadListModel();\n"
        "m.localTitles = {};\n"
        "const row = { thread_key: TK, title: '" + CUSTOM + "',\n"
        "  custom_title: '" + CUSTOM + "', source: 'web' };\n"
        "m.threads = [row];\n"
        "m.byKey = new Map([[TK, row]]);\n"
        "m.localTitles[TK] = '" + CUSTOM + "';\n"
        # Server cleared the override: the wire carries the auto title only.
        "m.applyHistoryThread({ thread_key: TK, title: '" + AUTO + "',\n"
        "  custom_title: '' });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  display: m.titleFor(TK),\n"
        "  custom: m.byKey.get(TK).custom_title,\n"
        "  local: m.localTitles[TK] || '',\n"
        "}));"
    )
    assert out == {"display": AUTO, "custom": "", "local": AUTO}


# ===========================================================================
# PART 2 — SERVER FSM (real NikaLedger + real HTTP app) : I5 / I6
# ===========================================================================


class _NoopScheduler:
    def is_running(self) -> bool:
        return False


def _open_app(db_path: Path) -> tuple[Any, NikaLedger, SingleUserAuth]:
    ledger = NikaLedger(db_path)
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=_NoopScheduler(),  # type: ignore[arg-type]
                allowlist=frozenset({"ou_owner"}),
            ),
            auth=auth,
            ledger=ledger,
            event_bus=OutputEventBus(ledger),
        )
    )
    return app, ledger, auth


def _web_client(app: Any, auth: SingleUserAuth) -> httpx.AsyncClient:
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )
    client.cookies.set("nika_session", auth.login("127.0.0.1", "pw").token)
    return client


_STATE_TABLES = ("tasks", "threads", "ingress_events", "thread_task_watermarks")


async def _reset_db(ledger: NikaLedger) -> None:
    def _wipe(conn: Any) -> None:
        for table in _STATE_TABLES:
            conn.execute(f"DELETE FROM {table}")

    await ledger._run_write(_wipe)


async def _title_state(ledger: NikaLedger, tk: str = TK) -> dict[str, Any]:
    """Project the real DB onto the model state (e, c, a)."""

    def _read(conn: Any, _seq: int) -> dict[str, Any]:
        thread = conn.execute(
            "SELECT custom_title FROM threads WHERE thread_key = ?", (tk,)
        ).fetchone()
        task = conn.execute(
            "SELECT prompt FROM tasks WHERE thread_key = ? AND kind = 'ingress' "
            "ORDER BY created_at ASC, rowid ASC LIMIT 1",
            (tk,),
        ).fetchone()
        return {
            "e": thread is not None,
            "c": str(thread["custom_title"] or "")
            if thread is not None
            else "",
            "a": str(task["prompt"] or "") if task is not None else "",
        }

    _, snap = await ledger.read_snapshot(_read)
    return snap


_I6_OPS = ("set", "clear", "ensure", "ingress")
_ingress_seq = 0


async def _apply_i6_op(ledger: NikaLedger, op: str, tk: str = TK) -> None:
    global _ingress_seq
    if op == "set":
        await ledger.set_thread_title(tk, CUSTOM)
    elif op == "clear":
        await ledger.set_thread_title(tk, "")
    elif op == "ensure":
        await ledger.ensure_thread(tk, "web")
    elif op == "ingress":
        _ingress_seq += 1
        await ledger.accept_ingress(
            IngressEnvelope(
                event_id=f"i6-{_ingress_seq}",
                source="web",
                thread_key=tk,
                prompt=AUTO,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
    else:  # pragma: no cover - model invariant
        raise AssertionError(op)


def _i6_violations(
    prev: dict[str, Any], op: str, nxt: dict[str, Any]
) -> list[str]:
    out: list[str] = []
    if op == "set" and nxt["c"] != CUSTOM:
        out.append(f"set 未生效: c={nxt['c']!r}")
    if op == "clear" and nxt["c"] != "":
        out.append(f"clear 未生效: c={nxt['c']!r}")
    if op in ("ensure", "ingress") and nxt["c"] != prev["c"]:
        out.append(f"{op} 冲掉了 custom_title: {prev['c']!r} -> {nxt['c']!r}")
    if prev["c"] != "" and nxt["c"] == "" and op != "clear":
        out.append("c 在非显式清空的操作下变成 ⊥")
    if prev["c"] == "" and nxt["c"] != "" and op != "set":
        out.append("c 在非 set 操作下变成非 ⊥")
    if prev["e"] and not nxt["e"]:
        out.append("线程行被删除")
    if op != "ingress" and nxt["a"] != prev["a"]:
        out.append("自动标题在无 ingress 时变化")
    return out


async def test_i6_server_upsert_order_independence_bfs(tmp_path: Path) -> None:
    _, ledger, _auth = _open_app(tmp_path / "i6.db")
    initial = {"e": False, "c": "", "a": ""}

    def state_key(state: dict[str, Any]) -> tuple[Any, str, str]:
        return (state["e"], state["c"], state["a"])

    seen: dict[Any, list[str]] = {state_key(initial): []}
    queue: list[tuple[list[str], dict[str, Any]]] = [([], initial)]
    violations: list[str] = []
    transitions = 0
    try:
        while queue:
            path, state = queue.pop(0)
            for op in _I6_OPS:
                await _reset_db(ledger)
                for prev_op in path:
                    await _apply_i6_op(ledger, prev_op)
                replayed = await _title_state(ledger)
                assert state_key(replayed) == state_key(state), (
                    path,
                    replayed,
                    state,
                )
                await _apply_i6_op(ledger, op)
                nxt = await _title_state(ledger)
                transitions += 1
                for msg in _i6_violations(state, op, nxt):
                    violations.append(f"{[*path, op]}: {msg}")
                key = state_key(nxt)
                if key not in seen:
                    seen[key] = [*path, op]
                    queue.append(([*path, op], nxt))
    finally:
        await ledger.close()

    assert violations == [], violations
    # (e=0,⊥,⊥) + e=1 × c∈{⊥,C} × a∈{⊥,A}
    assert len(seen) == 5, sorted(seen)
    assert transitions == 5 * len(_I6_OPS)


async def test_i6_rename_before_first_message_survives_http(
    tmp_path: Path,
) -> None:
    app, ledger, auth = _open_app(tmp_path / "upsert.db")
    try:
        async with _web_client(app, auth) as client:
            put = await client.put(
                f"/api/threads/{TK}/title", json={"title": CUSTOM}
            )
            assert put.status_code == 200, put.text
            body = put.json()
            assert body["ok"] is True
            assert body["custom_title"] == CUSTOM
            assert body["title"] == CUSTOM

            # 首条 ingress 晚到：ensure / ingress 都不能冲掉自定义标题
            await _apply_i6_op(ledger, "ingress", TK)
            await ledger.ensure_thread(TK, "web")
            state = await _title_state(ledger)
            assert state["c"] == CUSTOM

            listing = (await client.get("/api/threads?source=web")).json()
            row = next(t for t in listing["threads"] if t["thread_key"] == TK)
            assert row["title"] == CUSTOM
            assert row["custom_title"] == CUSTOM
            history = (await client.get(f"/api/threads/{TK}/history")).json()
            assert history["thread"]["title"] == CUSTOM
    finally:
        await ledger.close()


async def _panels_wire_internal(
    ledger: NikaLedger, tk: str = TK
) -> dict[str, Any] | None:
    def _read(conn: Any, _seq: int) -> dict[str, Any] | None:
        snap = ClientThreadApi._read_panels_sync(ledger, conn, tk, frozenset())
        return cast(dict[str, Any] | None, snap["thread_wire"])

    _, wire = await ledger.read_snapshot(_read)
    return wire


async def _title_views(
    ledger: NikaLedger,
    client: httpx.AsyncClient,
    state: dict[str, Any],
    tk: str = TK,
) -> dict[str, Any]:
    """Every server-side carrier of the thread title, same DB state."""
    listing = (await client.get("/api/threads?source=web")).json()
    history = (await client.get(f"/api/threads/{tk}/history")).json()
    sync = (await client.get(f"/api/threads/{tk}/history/sync")).json()
    histp = (
        await client.get(f"/api/threads/{tk}/history?include_panels=1")
    ).json()
    panels_wire = await _panels_wire_internal(ledger, tk)
    if not state["e"]:
        return {
            "list_rows": [
                t for t in listing["threads"] if t["thread_key"] == tk
            ],
            "history": history.get("thread"),
            "sync_reset": sync.get("thread"),
            "history_panels": histp.get("thread"),
            "panels_wire_internal": panels_wire,
        }
    row = next(t for t in listing["threads"] if t["thread_key"] == tk)
    put = await client.put(
        f"/api/threads/{tk}/title", json={"title": state["c"]}
    )
    assert put.status_code == 200, put.text
    assert panels_wire is not None
    return {
        "list": (row["title"], row["custom_title"]),
        "history": (
            history["thread"]["title"],
            history["thread"]["custom_title"],
        ),
        "sync_reset": (
            sync["thread"]["title"],
            sync["thread"]["custom_title"],
        ),
        "history_panels": (
            histp["thread"]["title"],
            histp["thread"]["custom_title"],
        ),
        "panels_wire_internal": (
            panels_wire["title"],
            panels_wire["custom_title"],
        ),
        "put_title": (put.json()["title"], put.json()["custom_title"]),
    }


# Every reachable non-empty server state, reached through a real op sequence.
_I5_PATHS: dict[str, tuple[str, ...]] = {
    "thread_only": ("ensure",),
    "auto_only": ("ingress",),
    "custom_only": ("set",),
    "custom_over_auto": ("ingress", "set"),
    "cleared_after_custom": ("ingress", "set", "clear"),
    "cleared_before_auto": ("set", "clear", "ingress"),
}


async def _assert_server_equivalence(
    tmp_path: Path, prompt: str, db_name: str
) -> None:
    app, ledger, auth = _open_app(tmp_path / db_name)
    try:
        async with _web_client(app, auth) as client:
            for name, path in _I5_PATHS.items():
                await _reset_db(ledger)
                for op in path:
                    if op == "ingress":
                        await ledger.accept_ingress(
                            IngressEnvelope(
                                event_id=f"i5-{name}",
                                source="web",
                                thread_key=TK,
                                prompt=prompt,
                                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                            )
                        )
                    else:
                        await _apply_i6_op(ledger, op, TK)
                state = await _title_state(ledger)
                assert state["e"] is True
                # canonical auto title: single helper shared by list and history
                auto = redacted_auto_title(state["a"]) if state["a"] else ""
                expected = state["c"] or auto or TK
                views = await _title_views(ledger, client, state)
                for source, pair in views.items():
                    assert pair == (expected, state["c"]), (
                        f"{name}/{source}: {pair} != {(expected, state['c'])}"
                    )
                # /panels HTTP body itself carries no thread_wire (dead field)
                panels = (await client.get(f"/api/threads/{TK}/panels")).json()
                assert "thread_wire" not in panels

            # unknown thread: nothing anywhere
            await _reset_db(ledger)
            empty = await _title_state(ledger)
            assert empty == {"e": False, "c": "", "a": ""}
            views = await _title_views(ledger, client, empty)
            assert views["list_rows"] == []
            assert views["history"] is None
            assert views["sync_reset"] is None
            assert views["history_panels"] is None
            assert views["panels_wire_internal"] is None
    finally:
        await ledger.close()


_LONG_PROMPT = "这是一个超过二十个字符的很长的会话标题用来测试截断行为"
# secret past the 20-char cut: the list endpoint re-derives the title from an
# already-truncated auto title, history from the raw prompt
_LATE_SECRET_PROMPT = (
    "prefix " + "x" * 40 + " sk-" + "abcdefghijklmnopqrstuvwxyz0123456789"
)


@pytest.mark.parametrize(
    ("prompt", "db_name"),
    [
        (AUTO, "i5_plain.db"),
        (_LONG_PROMPT, "i5_long.db"),
        ("[附件] image.png\n" + AUTO, "i5_attach.db"),
        ("token=abcdef1234567890", "i5_kv.db"),
        # secret-like prompts: both redactors must be chained through the one
        # canonical helper, otherwise list/PUT drift from history/panels
        (SECRET_PROMPT, "i5_secret.db"),
        (_LATE_SECRET_PROMPT, "i5_late_secret.db"),
    ],
    ids=[
        "plain_prompt",
        "long_prompt",
        "attachment_prompt",
        "kv_prompt",
        "secret_prompt",
        "late_secret_prompt",
    ],
)
async def test_i5_server_title_equivalence_across_endpoints(
    tmp_path: Path, prompt: str, db_name: str
) -> None:
    if prompt == AUTO:
        assert auto_title_from_prompt(AUTO) == AUTO  # truncation no-op
    await _assert_server_equivalence(tmp_path, prompt, db_name)


def test_models_share_one_thread_key() -> None:
    """Guard: the client and server machines model the same thread key."""
    assert TK.startswith("web:")
    assert TK.replace(":", "/") == FALLBACK
    assert len(CUSTOM) <= 20
    assert len(AUTO) <= 20
