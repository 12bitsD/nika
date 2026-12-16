"""Exhaustive BFS model checking & minimality proof for Session focus ownership.

The transition relation is driven by the exact production pure functions
(`transitionAgentFocus`, `isSameOpenSession` in session_state.js), exported to
Python once via Node. BFS then explores every reachable state of the coupled
(ThreadNavigator, ThreadSession, AgentBar, backend DB) machine and checks:

  I1  Fresh entry that finishes its initial load (with no explicit user switch)
      always has focus == 'main' and AgentBar bound to the current thread.
  I2  Stale /history responses and superseded global-search navigations never
      leak focus or thread bindings across sessions.
  I3  Background events (history load, agents refresh, epoch reload, SSE
      lifecycle/reconnect, dispatch state_sync, DB writes) never change focus.
  I4  Explicit user switches (tab / arrow keys / slash / search hit) always take
      effect; re-clicking the already-open session is a focus-preserving no-op.

Mutation tests verify that the legacy implementation and targeted mutants each
produce a shortest BFS counterexample trace. Partition refinement shows the
controller reuses AgentBar's existing {threadKey, focus} fields (0 extra bits,
no pendingFreshEntry flag) and that (A, spec) / (B, spec) are bisimilar for the
user-observable focus policy.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node

THREADS = ("A", "B")
SPECS = ("main", "coder", "eval")
ENTRY_SOURCES = (
    "cold_start",
    "sidebar",
    "mobile_list",
    "palette",
    "dashboard",
    "dispatch_board",
    "notification",
    "hashchange",
    "new_session",
)
BACKGROUND_EVENTS = {
    "reload_current",
    "history_latest",
    "history_latest_live",
    "history_stale",
    "agents_refresh",
    "sse_lifecycle",
    "sse_reconnect",
    "dispatch_sync",
    "db_persist",
    "mismatched_load",
}


@dataclass(frozen=True)
class State:
    cur: str = "A"
    opened: str = "-"  # ThreadNavigator._openedTk ('-' before first open)
    sess_tk: str = ""  # ThreadSession.threadKey
    bar_tk: str = ""  # AgentBar.threadKey
    focus: str = "main"  # AgentBar.focus
    db_focus: str = "coder"  # SQLite threads.focus_specialist (external writes)
    latest_req: str = "-"  # newest /history request's thread ('-' = none)
    stale_req: str = "-"  # older superseded /history request's thread
    agents_req: str = "-"  # '-', 'cur', 'stale' (/history?agents_only=1)
    initial_loaded: bool = False  # observer: initial /history after entry done
    explicit_since_entry: bool = False  # observer: user switched since entry
    search_hit: str = "-"  # '-', 'open:A:coder' (await /history), 'reveal:A:coder'
    switch_seq: int = 0  # AgentBar.switchSeq (in-flight /control switch count)
    stale_control: bool = False  # a /control switch POST from an older resetEpoch


@lru_cache(maxsize=1)
def _production_tables() -> dict[str, Any]:
    out: dict[str, Any] = _run_node(
        f"import {{ transitionAgentFocus, isSameOpenSession }} from '{_STATIC}session_state.js';\n"
        "const barTks = ['', 'A', 'B'];\n"
        "const specs = ['main', 'coder', 'eval'];\n"
        "const actions = [];\n"
        "for (const tk of ['A', 'B']) actions.push({ type: 'enter', threadKey: tk });\n"
        "for (const tk of ['', 'A', 'B']) actions.push({ type: 'sync', threadKey: tk });\n"
        "for (const sp of specs) actions.push({ type: 'switch', specialist: sp });\n"
        "const focusTable = {};\n"
        "for (const bar_tk of barTks) {\n"
        "  for (const focus of specs) {\n"
        "    for (let ai = 0; ai < actions.length; ai++) {\n"
        "      const next = transitionAgentFocus({ threadKey: bar_tk, focus }, actions[ai]);\n"
        "      focusTable[bar_tk + '|' + focus + '|' + ai] = next.threadKey + '|' + next.focus;\n"
        "    }\n"
        "  }\n"
        "}\n"
        "const sameTable = {};\n"
        "for (const targetKey of ['A', 'B']) {\n"
        "  for (const currentKey of ['A', 'B']) {\n"
        "    for (const openedKey of ['-', 'A', 'B']) {\n"
        "      for (const sessionKey of ['', 'A', 'B']) {\n"
        "        for (const agentBarKey of ['', 'A', 'B']) {\n"
        "          const same = isSameOpenSession({ targetKey, currentKey, openedKey, sessionKey, agentBarKey });\n"
        "          sameTable[[targetKey, currentKey, openedKey, sessionKey, agentBarKey].join('|')] = same;\n"
        "        }\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "}\n"
        "process.stdout.write(JSON.stringify({ actions, focusTable, sameTable }));"
    )
    return out


def _prod_focus(bar_tk: str, focus: str, action_idx: int) -> tuple[str, str]:
    tables = _production_tables()
    val = tables["focusTable"][f"{bar_tk}|{focus}|{action_idx}"]
    tk, sp = val.split("|")
    return tk, sp


def _action_idx(action: dict[str, str]) -> int:
    actions: list[dict[str, str]] = _production_tables()["actions"]
    return actions.index(action)


def _prod_same_open(
    target: str, cur: str, opened: str, sess_tk: str, bar_tk: str
) -> bool:
    tables = _production_tables()
    return bool(tables["sameTable"][f"{target}|{cur}|{opened}|{sess_tk}|{bar_tk}"])


def _focus_step(
    s: State, action: dict[str, str], mutant: str | None = None
) -> tuple[str, str]:
    if mutant == "legacy":
        if action["type"] == "enter":
            return action["threadKey"], "main"
        if action["type"] == "switch":
            return s.bar_tk, action["specialist"]
        if action["type"] == "sync":
            return action["threadKey"], s.db_focus or s.focus
    if mutant == "reset_keeps_focus" and action["type"] == "enter":
        return action["threadKey"], s.focus
    if (
        mutant == "sync_rebinds_mismatch"
        and action["type"] == "sync"
        and action["threadKey"] != s.bar_tk
    ):
        return action["threadKey"], "main"
    idx = _action_idx(action)
    return _prod_focus(s.bar_tk, s.focus, idx)


def _do_open(s: State, tk: str, mutant: str | None) -> State:
    bar_key = tk if mutant == "reclick_ignores_bar_binding" else s.bar_tk
    same = False if mutant == "reclick_resets" else _prod_same_open(
        tk, s.cur, s.opened, s.sess_tk, bar_key
    )
    if same:
        return s
    bar_tk, focus = _focus_step(s, {"type": "enter", "threadKey": tk}, mutant)
    return replace(
        s,
        cur=tk,
        opened=tk,
        sess_tk=tk,
        bar_tk=bar_tk,
        focus=focus,
        stale_req=s.latest_req,
        latest_req=tk,
        initial_loaded=False,
        explicit_since_entry=False,
        switch_seq=0,
        stale_control=s.stale_control or s.switch_seq > 0,
    )


def step(s: State, ev: tuple[str, ...], mutant: str | None = None) -> State | None:
    kind = ev[0]
    if kind == "open":
        # Every UI entry source funnels into ThreadNavigator.open(tk).
        _, src, tk = ev
        assert src in ENTRY_SOURCES
        return _do_open(s, tk, mutant)
    if kind == "relogin":
        if s.opened == "-":
            return None
        # showLogin() -> session.close(); showApp() -> nav.open(curThread).
        closed = replace(s, latest_req="-", stale_req=s.latest_req)
        if mutant != "relogin_keeps_session":
            closed = replace(closed, sess_tk="")
        return _do_open(closed, s.cur, mutant)
    if kind == "reload_current":
        if s.opened == "-":
            return None
        nxt = replace(s, stale_req=s.latest_req, latest_req=s.cur)
        if mutant == "reload_resets":
            nxt = replace(nxt, focus="main")
        return nxt
    if kind in ("history_latest", "history_latest_live"):
        if s.latest_req == "-":
            return None
        tk = s.latest_req
        accepted = tk == s.sess_tk and mutant != "accept_stale_history"
        if not accepted:
            return replace(s, latest_req="-")
        nxt = replace(s, latest_req="-", initial_loaded=True)
        # thread_nav.onHistory self-heals a drifted non-empty AgentBar binding
        # for the authoritative current session before calling load(data, tk).
        if nxt.bar_tk and nxt.bar_tk != tk and tk == s.sess_tk:
            nxt = replace(nxt, bar_tk=tk, focus="main")
        if kind == "history_latest_live" and tk == nxt.bar_tk:
            # hasNewerLive same-thread branch only refreshes agent presence.
            return replace(nxt, agents_req="cur")
        bar_tk, focus = _focus_step(nxt, {"type": "sync", "threadKey": tk}, mutant)
        return replace(nxt, bar_tk=bar_tk, focus=focus, agents_req="cur")
    if kind == "mismatched_load":
        _, tk = ev
        if not s.bar_tk or tk == s.bar_tk:
            return None
        bar_tk, focus = _focus_step(s, {"type": "sync", "threadKey": tk}, mutant)
        return replace(s, bar_tk=bar_tk, focus=focus)
    if kind == "bar_drift":
        if s.opened == "-" or not s.bar_tk:
            return None
        return replace(s, bar_tk="")
    if kind == "history_stale":
        if s.stale_req == "-":
            return None
        tk = s.stale_req
        nxt = replace(s, stale_req="-")
        if mutant == "accept_stale_history":
            bar_tk, focus = _focus_step(
                nxt, {"type": "sync", "threadKey": tk}, mutant
            )
            return replace(nxt, bar_tk=bar_tk, focus=focus)
        return nxt
    if kind == "agents_refresh":
        if s.agents_req == "-":
            return None
        nxt = replace(s, agents_req="-")
        if s.agents_req == "stale":
            return nxt
        if mutant in ("legacy_refresh", "legacy"):
            return replace(nxt, focus=s.db_focus or nxt.focus)
        return nxt
    if kind in ("sse_lifecycle", "sse_reconnect"):
        if s.opened == "-":
            return None
        return replace(s, agents_req="cur")
    if kind == "dispatch_sync":
        spec = ev[1]
        if mutant == "dispatch_steals":
            return replace(s, db_focus=spec, focus=spec)
        return replace(s, db_focus=spec)
    if kind == "db_persist":
        return replace(s, db_focus=ev[1])
    if kind == "tab_switch":
        if s.opened == "-" or s.focus == ev[1]:
            return None
        spec = ev[1]
        bar_tk, focus = _focus_step(
            s, {"type": "switch", "specialist": spec}, mutant
        )
        return replace(
            s,
            bar_tk=bar_tk,
            focus=focus,
            db_focus=spec,
            explicit_since_entry=True,
            switch_seq=min(1, s.switch_seq + 1),
        )
    if kind == "control_settle":
        if s.switch_seq == 0:
            return None
        return replace(s, switch_seq=s.switch_seq - 1)
    if kind == "stale_control_settle":
        if not s.stale_control:
            return None
        nxt = replace(s, stale_control=False)
        if mutant == "switch_seq_leak" and nxt.switch_seq > 0:
            return replace(nxt, switch_seq=nxt.switch_seq - 1)
        return nxt
    if kind == "web_switch_echo":
        # Explicit switch broadcast from another web tab; suppressed while local
        # switch /control is still in flight for a different specialist.
        spec = ev[1]
        if s.switch_seq > 0 and spec != s.focus:
            return s
        bar_tk, focus = _focus_step(
            s, {"type": "switch", "specialist": spec}, mutant
        )
        return replace(
            s, bar_tk=bar_tk, focus=focus, db_focus=spec, explicit_since_entry=True
        )
    if kind == "search_start":
        if s.opened == "-":
            return None
        _, tk, spec = ev
        if tk == s.cur:
            # Same-thread hit skips nav.open and immediately awaits switchTo.
            bar_tk, focus = _focus_step(
                s, {"type": "switch", "specialist": spec}, mutant
            )
            return replace(
                s,
                bar_tk=bar_tk,
                focus=focus,
                db_focus=spec,
                explicit_since_entry=True,
                switch_seq=min(1, s.switch_seq + 1),
                search_hit=f"reveal:{tk}:{spec}",
            )
        nxt = _do_open(s, tk, mutant)
        return replace(nxt, search_hit=f"open:{tk}:{spec}")
    if kind == "search_open_done":
        if not s.search_hit.startswith("open:") or s.latest_req != "-":
            return None
        _, tk, spec = s.search_hit.split(":")
        if tk != s.cur and mutant != "search_no_guard":
            return replace(s, search_hit="-")
        bar_tk, focus = _focus_step(
            s, {"type": "switch", "specialist": spec}, mutant
        )
        return replace(
            s,
            bar_tk=bar_tk,
            focus=focus,
            db_focus=spec,
            explicit_since_entry=True,
            switch_seq=min(1, s.switch_seq + 1),
            search_hit=f"reveal:{tk}:{spec}",
        )
    if kind == "search_reveal":
        if not s.search_hit.startswith("reveal:") or s.switch_seq > 0:
            return None
        _, tk, spec = s.search_hit.split(":")
        nxt = replace(s, search_hit="-")
        if tk != s.cur:
            if mutant == "search_no_reveal_guard":
                # Unguarded findBar.reveal searches the NEW current thread and
                # its ensureTurnLoaded switches focus away from 'main'.
                return replace(nxt, focus=spec)
            return nxt
        return nxt
    raise AssertionError(f"unknown event {ev}")


def all_events() -> list[tuple[str, ...]]:
    evs: list[tuple[str, ...]] = [("relogin",), ("reload_current",), ("bar_drift",)]
    for src in ENTRY_SOURCES:
        for tk in THREADS:
            evs.append(("open", src, tk))
            evs.append(("mismatched_load", tk))
    evs += [
        ("history_latest",),
        ("history_latest_live",),
        ("history_stale",),
        ("agents_refresh",),
        ("sse_lifecycle",),
        ("sse_reconnect",),
    ]
    for sp in SPECS:
        evs += [
            ("tab_switch", sp),
            ("web_switch_echo", sp),
            ("dispatch_sync", sp),
            ("db_persist", sp),
        ]
        for tk in THREADS:
            if sp != "main":
                evs.append(("search_start", tk, sp))
    evs += [
        ("control_settle",),
        ("stale_control_settle",),
        ("search_open_done",),
        ("search_reveal",),
    ]
    return evs


def invariant_violation(s: State, ev: tuple[str, ...], nxt: State) -> str | None:
    kind = ev[0]
    # I1: fresh entry that completed initial load without explicit switch -> main.
    if (
        nxt.initial_loaded
        and not nxt.explicit_since_entry
        and nxt.search_hit == "-"
        and (nxt.focus != "main" or (nxt.bar_tk and nxt.bar_tk != nxt.cur))
    ):
        return f"I1: fresh entry loaded but focus={nxt.focus}, bar_tk={nxt.bar_tk}, cur={nxt.cur}"
    # I2: AgentBar is never bound to a different session; mismatched sync is a no-op;
    # re-clicking the current session self-heals a drifted binding.
    if nxt.bar_tk and nxt.bar_tk != nxt.cur:
        return f"I2: AgentBar bound to {nxt.bar_tk} while viewing {nxt.cur}"
    if kind == "mismatched_load" and (nxt.bar_tk, nxt.focus) != (s.bar_tk, s.focus):
        return "I2: mismatched sync rebound AgentBar or reset focus"
    if (
        kind == "open"
        and ev[2] == s.cur
        and s.opened == s.cur
        and s.bar_tk != s.cur
        and nxt.bar_tk != s.cur
    ):
        return "I2: re-clicking current session did not self-heal AgentBar binding"
    if kind == "history_stale" and (nxt.focus, nxt.bar_tk, nxt.cur) != (
        s.focus,
        s.bar_tk,
        s.cur,
    ):
        return "I2: stale /history response leaked into current session"
    if (
        kind in ("search_open_done", "search_reveal")
        and ":" in s.search_hit
        and s.search_hit.split(":")[1] != s.cur
        and nxt.focus != s.focus
    ):
        return f"I2: superseded global search hit ({kind}) stole focus on the new session"
    if kind == "stale_control_settle" and nxt.switch_seq != s.switch_seq:
        return "I2: /control response from a previous session leaked into switchSeq"
    # I3: background events never change focus.
    if kind in BACKGROUND_EVENTS and nxt.focus != s.focus:
        return f"I3: background {kind} moved focus {s.focus} -> {nxt.focus}"
    if (
        kind == "open"
        and _prod_same_open(ev[2], s.cur, s.opened, s.sess_tk, s.bar_tk)
        and (nxt.focus != s.focus or nxt.latest_req != s.latest_req)
    ):
        return "I3: re-clicking the open session reset focus or reloaded"
    if kind == "relogin" and (
        nxt.sess_tk != nxt.cur or nxt.latest_req != nxt.cur or nxt.focus != "main"
    ):
        return "I2: re-login on the same session failed to reopen it as a fresh entry"
    # I4: explicit switches always take effect and are not clobbered by echoes.
    if kind == "tab_switch" and nxt.focus != ev[1]:
        return f"I4: explicit tab switch to {ev[1]} ignored (focus={nxt.focus})"
    if (
        kind == "web_switch_echo"
        and s.switch_seq > 0
        and ev[1] != s.focus
        and nxt.focus != s.focus
    ):
        return f"I4: stale web switch echo clobbered in-flight switch to {s.focus}"
    if (
        kind == "search_open_done"
        and ":" in s.search_hit
        and s.search_hit.split(":")[1] == s.cur
        and nxt.focus != s.search_hit.split(":")[2]
    ):
        return f"I4: search hit switch to {s.search_hit} ignored"
    return None


def bfs_check(
    mutant: str | None = None,
) -> tuple[int, int, list[tuple[str, ...]] | None, str | None]:
    init = State()
    seen = {init}
    queue: deque[tuple[State, list[tuple[str, ...]]]] = deque([(init, [])])
    events = all_events()
    transitions = 0
    while queue:
        s, trace = queue.popleft()
        for ev in events:
            nxt = step(s, ev, mutant)
            if nxt is None:
                continue
            transitions += 1
            bad = invariant_violation(s, ev, nxt)
            if bad is not None:
                return len(seen), transitions, trace + [ev], bad
            if nxt not in seen:
                seen.add(nxt)
                queue.append((nxt, trace + [ev]))
    return len(seen), transitions, None, None


def test_bfs_proves_session_focus_invariants() -> None:
    states, transitions, trace, bad = bfs_check()
    assert bad is None, f"{bad}\ntrace={trace}"
    assert trace is None
    assert states > 500
    print(f"BFS_OK states={states} transitions={transitions}")


def test_bfs_catches_legacy_and_mutants_with_minimal_counterexamples() -> None:
    expected: dict[str, tuple[str, int]] = {
        # mutant -> (invariant prefix, exact shortest trace length found by BFS)
        "legacy": ("I2:", 2),
        "legacy_refresh": ("I1:", 3),
        "reload_resets": ("I3:", 3),
        "reclick_resets": ("I3:", 3),
        "reset_keeps_focus": ("I2:", 3),
        "accept_stale_history": ("I2:", 4),
        "search_no_guard": ("I2:", 5),
        "search_no_reveal_guard": ("I2:", 4),
        "switch_seq_leak": ("I2:", 5),
        "relogin_keeps_session": ("I2:", 2),
        "sync_rebinds_mismatch": ("I2:", 2),
        "reclick_ignores_bar_binding": ("I2:", 3),
    }
    for mutant, (prefix, shortest_len) in expected.items():
        _states, _trans, trace, bad = bfs_check(mutant)
        assert bad is not None, f"mutant {mutant} survived BFS!"
        assert bad.startswith(prefix), (mutant, bad, trace)
        assert trace is not None and len(trace) == shortest_len, (mutant, trace, bad)
        print(f"MUTANT_CAUGHT {mutant}: len={len(trace)} {bad} trace={trace}")


def _moore_quotient(
    reachable: set[tuple[str, str]],
    actions_for: Callable[[tuple[str, str]], list[int]],
    output_of: Callable[[tuple[str, str]], Any],
) -> list[set[tuple[str, str]]]:
    by_output: dict[Any, set[tuple[str, str]]] = {}
    for st in reachable:
        by_output.setdefault(output_of(st), set()).add(st)
    blocks: list[set[tuple[str, str]]] = list(by_output.values())
    while True:
        refined: list[set[tuple[str, str]]] = []
        for block in blocks:
            groups: dict[tuple[int, ...], set[tuple[str, str]]] = {}
            for st in block:
                sig = tuple(
                    next(
                        bi
                        for bi, b in enumerate(blocks)
                        if _prod_focus(st[0], st[1], ai) in b
                    )
                    for ai in actions_for(st)
                )
                groups.setdefault(sig, set()).add(st)
            refined.extend(groups.values())
        if len(refined) == len(blocks):
            return blocks
        blocks = refined


def test_focus_controller_quotient_and_zero_extra_bits() -> None:
    # Reachable {threadKey, focus} states from ('', 'main'); switchTo requires a
    # bound threadKey. Production reuses these two existing AgentBar fields,
    # adding 0 extra state bits.
    actions = _production_tables()["actions"]
    enabled = [
        ai for ai in range(len(actions)) if actions[ai]["type"] != "switch"
    ]
    switch_idxs = [
        ai for ai in range(len(actions)) if actions[ai]["type"] == "switch"
    ]
    def actions_for(st: tuple[str, str]) -> list[int]:
        return enabled + (switch_idxs if st[0] else [])
    start = ("", "main")
    reachable = {start}
    queue = deque([start])
    while queue:
        st = queue.popleft()
        for ai in actions_for(st):
            nxt = _prod_focus(st[0], st[1], ai)
            if nxt not in reachable:
                reachable.add(nxt)
                queue.append(nxt)
    assert len(reachable) == 1 + len(THREADS) * len(SPECS) == 7

    # (a) With full (threadKey, focus) output on the thread-tagged test alphabet,
    #     all 7 states are distinguishable (7 Moore classes). This is a property
    #     of the 2-thread / 3-specialist test alphabet, NOT a system lower bound.
    full_classes = _moore_quotient(reachable, actions_for, output_of=lambda st: st)
    assert len(full_classes) == 7

    # (b) For the user-observable focus policy (output = focus, plus whether the
    #     bar is bound), (A, spec) and (B, spec) are bisimilar: the quotient has
    #     exactly 4 classes — unbound + one class per specialist.
    focus_classes = _moore_quotient(
        reachable, actions_for, output_of=lambda st: (bool(st[0]), st[1])
    )
    assert len(focus_classes) == 1 + len(SPECS) == 4
    for spec in SPECS:
        merged = {("A", spec), ("B", spec)}
        assert any(merged <= block for block in focus_classes), (spec, focus_classes)

    # (c) No 'pendingFreshEntry' flag is needed BECAUSE background 'sync' never
    #     writes focus: enter(tk) sets focus='main', sync(tk) is the identity on
    #     focus, and an explicit switch before /history returns survives the sync.
    enter_idx = {tk: _action_idx({"type": "enter", "threadKey": tk}) for tk in THREADS}
    sync_idx = {tk: _action_idx({"type": "sync", "threadKey": tk}) for tk in THREADS}
    other_sync_idx = {
        tk: _action_idx({"type": "sync", "threadKey": "B" if tk == "A" else "A"})
        for tk in THREADS
    }
    switch_coder = _action_idx({"type": "switch", "specialist": "coder"})
    for tk in THREADS:
        after_enter = _prod_focus("", "main", enter_idx[tk])
        assert after_enter == (tk, "main")
        assert _prod_focus(*after_enter, sync_idx[tk]) == (tk, "main")
        after_early_switch = _prod_focus(*after_enter, switch_coder)
        assert after_early_switch == (tk, "coder")
        assert _prod_focus(*after_early_switch, sync_idx[tk]) == (tk, "coder")
        # Mismatched sync on a bound bar is an identity transition.
        assert _prod_focus(*after_early_switch, other_sync_idx[tk]) == (tk, "coder")


def test_real_modules_replay_bfs_traces_in_lockstep() -> None:
    # Replays representative entry / refresh / reload / search traces on the real
    # ThreadNavigator + ThreadSession + AgentBar and compares to the BFS model.
    script = """
import { AgentBar } from '""" + _STATIC + """agent_bar.js';
import { ThreadNavigator } from '""" + _STATIC + """thread_nav.js';
import { ThreadSession } from '""" + _STATIC + """session.js';
globalThis.location = { hash: '#A' };
globalThis.history = { replaceState() {} };
const pending = [];
let dbFocus = 'coder';
globalThis.fetch = async (url) => {
  if (String(url).endsWith('/control')) return { ok: true, json: async () => ({ ok: true }) };
  return new Promise((resolve) => pending.push(() => resolve({
    ok: true,
    json: async () => ({
      focus_specialist: dbFocus,
      last_seq: 0, turns: [], events: [],
      agents: [{ specialist: 'main', session_id: 'sm', status: 'idle' }],
    }),
  })));
};
const session = new ThreadSession({
  fetchImpl: globalThis.fetch,
  eventSourceFactory: () => ({ close() {} }),
});
const model = { byKey: new Map(), select() {}, titleFor: () => '', sourceFilter: '', showArchived: false };
const feed = {
  turns: new Map(), activeTasks: new Set(), approvalId: '',
  setViewKey() {}, reset() {}, applyHistory() {}, applyFilter() {}, applyEvent() {},
};
const bar = new AgentBar(fakeDoc, new FakeEl(), { onFocus() {} });
const nav = new ThreadNavigator('A', {
  doc: fakeDoc, model, api: globalThis.fetch,
  sidebar: { renderContainer() {}, syncActive() {}, updateRow() {} },
  feed, session, agentBar: bar, composer: { activateThread() {} },
  palette: { close() {}, isOpen: () => false },
  setMobilePage() {},
});
const drain = async () => {
  while (pending.length) {
    const fns = pending.splice(0);
    for (const f of fns) f();
    await new Promise((r) => setTimeout(r, 0));
  }
};
const steps = [];
const snap = (label) => steps.push({
  label, cur: nav.curThread, bar_tk: bar.threadKey, focus: bar.focus,
});
const openAndDrain = async (tk) => { const p = nav.open(tk); await drain(); await p; };
await openAndDrain('A'); snap('open_A');
await bar.switchTo('coder'); snap('switch_coder');
dbFocus = 'eval';
const pr = nav.refreshAgents('A'); await drain(); await pr; snap('refresh_db_eval');
nav.reloadCurrent(); await drain(); snap('reload_epoch');
await openAndDrain('B'); snap('open_B');
await nav.open('B'); snap('reclick_B');
process.stdout.write(JSON.stringify(steps));
"""
    steps = _run_node(script)
    expected = [
        ("open_A", "A", "A", "main"),
        ("switch_coder", "A", "A", "coder"),
        ("refresh_db_eval", "A", "A", "coder"),
        ("reload_epoch", "A", "A", "coder"),
        ("open_B", "B", "B", "main"),
        ("reclick_B", "B", "B", "main"),
    ]
    assert [(s["label"], s["cur"], s["bar_tk"], s["focus"]) for s in steps] == expected
