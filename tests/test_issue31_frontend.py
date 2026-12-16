"""Issue #31 frontend pure contracts, BFS invariants, and adversarial tests."""

from __future__ import annotations

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_p09_reducer_dedup_merged_decision_and_stop_clears_all() -> None:
    out = _run_node(
        f"""
        import {{
          createNotifyState,
          reduceNotifyEvent,
          deriveBadgeState,
        }} from '{_STATIC}notifications.js';

        let st = createNotifyState();
        let pops = 0;
        const feed = (ev) => {{
          const r = reduceNotifyEvent(st, ev);
          st = r.state;
          pops += r.intents.length;
        }};
        feed({{ seq: 1, thread_key: 'web:a', task_id: 'm1', kind: 'task_started' }});
        feed({{ seq: 2, thread_key: 'web:a', task_id: 'c1', kind: 'need_decision',
                payload: {{ approval_id: 'c1' }} }});
        feed({{ seq: 3, thread_key: 'web:a', task_id: 'm1', kind: 'need_decision',
                payload: {{ approval_id: 'm1' }} }});
        feed({{ seq: 4, thread_key: 'web:a', task_id: 'm1', kind: 'final',
                payload: {{ alert_reason: 'blocked' }} }});
        if (pops !== 3) throw new Error('expected 2 independent decisions + 1 urgent blocked pop, got ' + pops);
        if (deriveBadgeState(st).kind !== 'alert') throw new Error('expected alert');

        // 3 concurrent children cleared by stopped carrying only m1.
        feed({{ seq: 5, thread_key: 'web:a', task_id: 'm2', kind: 'task_started' }});
        feed({{ seq: 6, thread_key: 'web:a', task_id: 'c2', kind: 'task_started' }});
        feed({{ seq: 7, thread_key: 'web:a', task_id: 'c3', kind: 'task_started' }});
        feed({{ seq: 8, thread_key: 'web:a', task_id: 'm2', kind: 'state_sync',
                payload: {{ state: 'stopped' }} }});
        if (deriveBadgeState(st).kind !== 'idle') throw new Error('stop must clear card');
        console.log(JSON.stringify('ok'));
        """
    )
    assert out == "ok"


def test_p10_child_error_cleared_by_main_done_final() -> None:
    out = _run_node(
        f"""
        import {{
          createNotifyState,
          reduceNotifyEvent,
          deriveBadgeState,
        }} from '{_STATIC}notifications.js';

        let st = createNotifyState();
        st = reduceNotifyEvent(st, {{
          seq: 1, thread_key: 'web:a', task_id: 'm1', kind: 'task_started',
        }}).state;
        const err = reduceNotifyEvent(st, {{
          seq: 2, thread_key: 'web:a', task_id: 'child_1', kind: 'error',
          payload: {{ message: 'secret child failure' }},
        }});
        st = err.state;
        if (err.intents.length !== 1 || err.intents[0].kind !== 'error') {{
          throw new Error('expected error intent');
        }}
        if (deriveBadgeState(st).kind !== 'alert') throw new Error('expected red');
        const done = reduceNotifyEvent(st, {{
          seq: 3, thread_key: 'web:a', task_id: 'm1', kind: 'final',
          payload: {{ alert_reason: 'done' }},
        }});
        st = done.state;
        if (deriveBadgeState(st).kind !== 'idle') {{
          throw new Error('main done final must clear child error');
        }}
        console.log(JSON.stringify('ok'));
        """
    )
    assert out == "ok"


def test_p11_bfs_four_state_machines() -> None:
    out = _run_node(
        f"""
        import {{
          createNotifyState,
          reduceNotifyEvent,
          applyActivitySnapshot,
          clearCardSeen,
          deriveBadgeState,
          shouldSuppressNotification,
          shouldDispatchAsLeader,
          advanceLeaderCursor,
          sanitizeNotifyEvent,
        }} from '{_STATIC}notifications.js';
        import {{
          locateUnreadDivider,
          advanceReadFloor,
        }} from '{_STATIC}unread.js';

        let visited = 0;

        // 1. GlobalNotifyCursor BFS depth 4: {{INIT, READY(cursor)}}
        const actions1 = [
          (s) => {{
            if (s.cursor !== 0) return null;
            return [applyActivitySnapshot(s, {{ cursor: 40, tasks: [] }}), 0];
          }},
          (s) => {{
            if (s.cursor === 0) return null;
            const r = reduceNotifyEvent(s, {{ seq: 41, thread_key: 'web:x', task_id: 't1', kind: 'final', payload: {{ alert_reason: 'done' }} }});
            return [r.state, r.intents.length];
          }},
          (s) => {{
            if (s.cursor === 0) return null;
            const r = reduceNotifyEvent(s, {{ seq: 40, thread_key: 'web:x', task_id: 't0', kind: 'final', payload: {{ alert_reason: 'done' }} }});
            return [r.state, r.intents.length];
          }},
          (s) => {{
            if (s.cursor === 0) return null;
            const r = reduceNotifyEvent(s, {{ seq: 41, thread_key: 'web:x', task_id: 't1', kind: 'final', payload: {{ alert_reason: 'done' }} }});
            return [r.state, r.intents.length];
          }},
        ];
        function bfs1(s, depth, seenSeqs) {{
          visited++;
          if (depth === 0) return;
          for (const act of actions1) {{
            const res = act(s);
            if (!res) continue;
            const [ns, count] = res;
            if (ns.cursor < s.cursor) throw new Error('cursor regressed');
            if (count > 0) {{
              const seq = ns.cursor;
              if (seenSeqs.has(seq)) throw new Error('duplicate seq notify ' + seq);
              if (seq <= 40) throw new Error('snapshot/replay history popped');
              const nextSeen = new Set(seenSeqs);
              nextSeen.add(seq);
              bfs1(ns, depth - 1, nextSeen);
            }} else {{
              bfs1(ns, depth - 1, seenSeqs);
            }}
          }}
        }}
        bfs1(createNotifyState(), 4, new Set());

        // 2. CardNotify BFS depth 4 (INV-08 / INV-09)
        const cardActions = [
          {{ seq: 1, thread_key: 'tk', task_id: 'm', kind: 'task_started' }},
          {{ seq: 2, thread_key: 'tk', task_id: 'c1', kind: 'task_started' }},
          {{ seq: 3, thread_key: 'tk', task_id: 'c2', kind: 'task_started' }},
          {{ seq: 4, thread_key: 'tk', task_id: 'c1', kind: 'error', payload: {{}} }},
          {{ seq: 5, thread_key: 'tk', task_id: 'c1', kind: 'need_decision', payload: {{ approval_id: 'c1' }} }},
          {{ seq: 6, thread_key: 'tk', task_id: 'm', kind: 'need_decision', payload: {{ approval_id: 'm' }} }},
          {{ seq: 7, thread_key: 'tk', task_id: 'm', kind: 'final', payload: {{ alert_reason: 'done' }} }},
          {{ seq: 8, thread_key: 'tk', task_id: 'c1', kind: 'state_sync', payload: {{ state: 'decided', approval_id: 'c1', decision: 'approve' }} }},
          {{ seq: 9, thread_key: 'tk', task_id: 'm', kind: 'state_sync', payload: {{ state: 'stopped' }} }},
          {{ seq: 10, thread_key: 'tk', task_id: '', kind: 'state_sync', payload: {{ state: 'archived' }} }},
        ];
        function bfs2(s, depth) {{
          visited++;
          const badge = deriveBadgeState(s);
          const c = s.cards.get('tk');
          if (c) {{
            if ((c.waiting.size > 0 || c.errors.size > 0) && badge.kind !== 'alert') {{
              throw new Error('INV-09 alert priority violated');
            }}
            if (c.waiting.size === 0 && c.errors.size === 0 && c.running.size > 0 && badge.kind !== 'running') {{
              throw new Error('INV-09 running priority violated');
            }}
            if (c.waiting.size === 0 && c.errors.size === 0 && c.running.size === 0 && badge.kind !== 'idle') {{
              throw new Error('INV-09 idle violated');
            }}
          }} else if (badge.kind !== 'idle') {{
            throw new Error('cleared card must be idle');
          }}
          if (depth === 0) return;
          for (const ev of cardActions) {{
            const r = reduceNotifyEvent(s, {{ ...ev, seq: s.cursor + 1 }});
            if (r.intents.length > 1) throw new Error('single event >1 intent');
            bfs2(r.state, depth - 1);
          }}
          bfs2(clearCardSeen(s, 'tk'), depth - 1);
        }}
        bfs2(createNotifyState(), 4);

        // 3. DualTabLeader product BFS depth 4 (INV-06 / INV-07)
        const initialWorld = () => ({{
          sharedStored: 0,
          tabs: [
            {{ lock: 'NONE', vis: 'HIDDEN', curThread: 'tk', focusTs: 0, cursor: 0, popped: [] }},
            {{ lock: 'NONE', vis: 'HIDDEN', curThread: 'tk', focusTs: 0, cursor: 0, popped: [] }},
          ],
        }});
        const leaderActs = ['acquire0', 'acquire1', 'crash0', 'crash1', 'release0', 'sse41', 'bc41', 'focus0', 'blurGrace0', 'blurOld0'];
        function checkTabs(world) {{
          visited++;
          const leaders = world.tabs.filter((t) => t.lock === 'LEADER').length;
          if (leaders > 1) throw new Error('split-brain leaders');
          const delivered = new Set();
          for (const t of world.tabs) {{
            for (const s of t.popped) {{
              if (delivered.has(s)) throw new Error('duplicate cross-tab pop ' + s);
              delivered.add(s);
            }}
          }}
        }}
        function bfs3(world, depth) {{
          checkTabs(world);
          if (depth === 0) return;
          for (const act of leaderActs) {{
            const nt = world.tabs.map((t) => ({{ ...t, popped: [...t.popped] }}));
            let stored = world.sharedStored;
            if (act === 'acquire0' || act === 'acquire1') {{
              const idx = act === 'acquire0' ? 0 : 1;
              if (nt[0].lock !== 'LEADER' && nt[1].lock !== 'LEADER' && nt[idx].lock === 'NONE') {{
                nt[idx].lock = 'LEADER';
                nt[idx].cursor = advanceLeaderCursor(nt[idx].cursor, stored);
              }}
            }} else if (act === 'crash0' || act === 'crash1') {{
              const idx = act === 'crash0' ? 0 : 1;
              nt[idx].lock = 'NONE';
              if (nt[1 - idx].lock === 'NONE') {{
                nt[1 - idx].lock = 'LEADER';
                nt[1 - idx].cursor = advanceLeaderCursor(nt[1 - idx].cursor, stored);
              }}
            }} else if (act === 'release0') {{
              nt[0].lock = 'NONE';
            }} else if (act === 'sse41') {{
              const li = nt.findIndex((t) => t.lock === 'LEADER');
              if (li < 0) continue;
              const t = nt[li];
              if (shouldDispatchAsLeader({{ lockRole: t.lock, seq: 41, cursor: t.cursor, storedCursor: stored }})) {{
                const suppressed = shouldSuppressNotification({{
                  visibilityState: t.vis === 'HIDDEN' ? 'hidden' : 'visible',
                  hasFocus: t.vis === 'FOCUSED_TARGET',
                  curThread: t.curThread,
                  eventThread: 'tk',
                  lastFocusInteractionAt: t.focusTs,
                  now: 5000,
                }});
                stored = 41; // shared localStorage written before Notification()
                if (!suppressed) t.popped.push(41);
              }}
              t.cursor = Math.max(t.cursor, 41);
            }} else if (act === 'bc41') {{
              for (const t of nt) if (t.lock !== 'LEADER') t.cursor = Math.max(t.cursor, 41);
            }} else if (act === 'focus0') {{
              nt[0].vis = 'FOCUSED_TARGET'; nt[0].focusTs = 4500;
            }} else if (act === 'blurGrace0') {{
              nt[0].vis = 'HIDDEN'; nt[0].focusTs = 4600;
            }} else if (act === 'blurOld0') {{
              nt[0].vis = 'HIDDEN'; nt[0].focusTs = 1000;
            }}
            bfs3({{ sharedStored: stored, tabs: nt }}, depth - 1);
          }}
        }}
        bfs3(initialWorld(), 4);

        // 4. UnreadDivider BFS depth 3 with interleaved task seq ranges (INV-11 / INV-12)
        const baseItems = [
          {{ id: 'A', firstSeq: 10, lastSeq: 50 }},
          {{ id: 'B', firstSeq: 20, lastSeq: 30 }},
          {{ id: 'C', firstSeq: 55, lastSeq: 70 }},
        ];
        const readVals = [0, 5, 15, 25, 35, 50, 60, 75];
        function bfs4(items, floor, hasMore, depth) {{
          visited++;
          const loc = locateUnreadDivider(items, floor, {{ hasMoreTurns: hasMore }});
          if (loc.mode === 'AT_TURN') {{
            const k = loc.index;
            for (let i = 0; i < k; i++) {{
              if (items[i].lastSeq > floor) throw new Error('INV-11 left unread skipped');
            }}
            for (let i = 0; i < items.length; i++) {{
              if (items[i].lastSeq > floor && i < k) throw new Error('INV-11 misplaced');
            }}
          }} else if (loc.mode === 'HIDDEN' && floor > 0 && !hasMore) {{
            if (items.some((it) => it.lastSeq > floor)) throw new Error('INV-11 hidden with unread');
          }}
          if (depth === 0) return;
          for (const r of readVals) {{
            bfs4(items, advanceReadFloor(floor, r), hasMore, depth - 1);
          }}
          if (hasMore) {{
            bfs4([{{ id: 'P', firstSeq: 1, lastSeq: 8 }}, ...items], floor, false, depth - 1);
          }}
          bfs4(items.filter((it) => it.id !== 'A'), floor, hasMore, depth - 1);
        }}
        bfs4(baseItems, 5, true, 3);

        if (visited < 1000) throw new Error('too few BFS states: ' + visited);
        console.log(JSON.stringify('bfs-states=' + visited));
        """
    )
    assert out.startswith("bfs-states=")


def test_p12_leader_crash_local_storage_cursor_prevents_repop() -> None:
    out = _run_node(
        f"""
        import {{
          createNotifyState,
          advanceLeaderCursor,
          reduceNotifyEvent,
        }} from '{_STATIC}notifications.js';

        // Follower had cursor=45 from BC; dead leader wrote last_seq=50.
        const startCursor = advanceLeaderCursor(45, 50);
        if (startCursor !== 50) throw new Error('expected 50, got ' + startCursor);
        let st = createNotifyState(startCursor);
        // SSE reconnects at after_seq=45 and replays 46..52.
        let popped = [];
        for (let seq = 46; seq <= 52; seq++) {{
          const r = reduceNotifyEvent(st, {{
            seq, thread_key: 'web:z', task_id: 't' + seq, kind: 'final',
            payload: {{ alert_reason: 'done' }},
          }});
          st = r.state;
          popped.push(...r.intents.map((i) => i.seq));
        }}
        if (JSON.stringify(popped) !== '[51,52]') {{
          throw new Error('unexpected pops ' + JSON.stringify(popped));
        }}
        console.log(JSON.stringify('ok'));
        """
    )
    assert out == "ok"


def test_p13_focus_suppression_matrix() -> None:
    out = _run_node(
        f"""
        import {{ shouldSuppressNotification }} from '{_STATIC}notifications.js';
        const cases = [
          [{{ visibilityState: 'visible', hasFocus: true, curThread: 'a', eventThread: 'a', lastFocusInteractionAt: 100, now: 5000 }}, true],
          [{{ visibilityState: 'visible', hasFocus: true, curThread: 'other', eventThread: 'a', lastFocusInteractionAt: 100, now: 5000 }}, false],
          [{{ visibilityState: 'hidden', hasFocus: false, curThread: 'other', eventThread: 'a', lastFocusInteractionAt: 100, now: 5000 }}, false],
          [{{ visibilityState: 'hidden', hasFocus: false, curThread: 'a', eventThread: 'a', lastFocusInteractionAt: 4500, now: 5000 }}, true],
          [{{ visibilityState: 'hidden', hasFocus: false, curThread: 'a', eventThread: 'a', lastFocusInteractionAt: 3000, now: 5000 }}, false],
        ];
        cases.forEach(([input, expected], i) => {{
          const got = shouldSuppressNotification(input);
          if (got !== expected) throw new Error('case ' + i + ' got ' + got);
        }});
        console.log(JSON.stringify('ok'));
        """
    )
    assert out == "ok"


def test_p14_compacted_turn_interval_locator() -> None:
    out = _run_node(
        f"""
        import {{ locateUnreadDivider }} from '{_STATIC}unread.js';
        const turns = [
          {{ id: 't1', firstSeq: 12, lastSeq: 35 }},
          {{ id: 't2', firstSeq: 36, lastSeq: 60 }},
          {{ id: 't3', firstSeq: 61, lastSeq: 90 }},
        ];
        const expectations = [
          [0, 'HIDDEN', -1],
          [25, 'AT_TURN', 0],
          [50, 'AT_TURN', 1],
          [75, 'AT_TURN', 2],
          [90, 'HIDDEN', -1],
          [120, 'HIDDEN', -1],
        ];
        for (const [r, mode, index] of expectations) {{
          const loc = locateUnreadDivider(turns, r, {{ hasMoreTurns: false }});
          if (loc.mode !== mode || loc.index !== index) {{
            throw new Error('R=' + r + ' got ' + JSON.stringify(loc));
          }}
        }}
        console.log(JSON.stringify('ok'));
        """
    )
    assert out == "ok"


def test_p15_above_window_then_prepend_resolves_to_turn() -> None:
    out = _run_node(
        f"""
        import {{ locateUnreadDivider }} from '{_STATIC}unread.js';
        const win = [
          {{ id: 'w40', firstSeq: 40, lastSeq: 55 }},
          {{ id: 'w56', firstSeq: 56, lastSeq: 70 }},
        ];
        const top = locateUnreadDivider(win, 5, {{ hasMoreTurns: true }});
        if (top.mode !== 'ABOVE_WINDOW') throw new Error('expected ABOVE_WINDOW');
        const withOlder = [{{ id: 'w1', firstSeq: 1, lastSeq: 39 }}, ...win];
        const resolved = locateUnreadDivider(withOlder, 5, {{ hasMoreTurns: false }});
        if (resolved.mode !== 'AT_TURN' || resolved.index !== 0) {{
          throw new Error('expected AT_TURN 0 after prepend');
        }}
        console.log(JSON.stringify('ok'));
        """
    )
    assert out == "ok"


def test_p16_read_report_gate_16_combinations_and_debounce() -> None:
    out = _run_node(
        f"""
        import {{ shouldReportRead, ReadReportDebouncer }} from '{_STATIC}unread.js';
        for (let mask = 0; mask < 16; mask++) {{
          const visible = Boolean(mask & 1);
          const focus = Boolean(mask & 2);
          const same = Boolean(mask & 4);
          const near = Boolean(mask & 8);
          const got = shouldReportRead({{
            visibilityState: visible ? 'visible' : 'hidden',
            hasFocus: focus,
            isCurrentThread: same,
            distanceFromBottom: near ? 24 : 25,
          }});
          const expected = visible && focus && same && near;
          if (got !== expected) throw new Error('mask ' + mask + ' failed');
        }}
        let now = 0;
        let scheduled = [];
        const sent = [];
        const d = new ReadReportDebouncer({{
          delayMs: 250,
          setTimeoutFn: (fn, ms) => {{ scheduled.push({{ fn, at: now + ms }}); return scheduled.length; }},
          clearTimeoutFn: () => {{ scheduled = []; }},
          postRead: (tk, seq) => {{ sent.push([tk, seq, now]); }},
        }});
        d.schedule('web:a', 10);
        now = 100;
        d.schedule('web:a', 20);
        now = 249;
        scheduled.filter((s) => s.at <= now).forEach((s) => s.fn());
        if (sent.length !== 0) throw new Error('fired before 250ms');
        now = 350;
        scheduled.filter((s) => s.at <= now).forEach((s) => s.fn());
        if (JSON.stringify(sent) !== JSON.stringify([['web:a', 20, 350]])) {{
          throw new Error('debounce coalesce failed: ' + JSON.stringify(sent));
        }}
        console.log(JSON.stringify('ok'));
        """
    )
    assert out == "ok"


def test_p17_notification_and_broadcast_sanitized() -> None:
    out = _run_node(
        f"""
        import {{
          sanitizeNotifyEvent,
          buildNotificationCopy,
        }} from '{_STATIC}notifications.js';
        const fakeKey = 'ghp_' + 'Ab3dEf5Gh7Jk9Lm2Np4Q';
        const ev = {{
          seq: 9,
          thread_key: 'web:sec',
          task_id: 't9',
          specialist: 'coder',
          kind: 'final',
          payload: {{
            text: 'LEAK_ME ' + fakeKey,
            alert_reason: 'done',
            prompt: 'PROMPT_LEAK ' + fakeKey,
          }},
        }};
        const wire = sanitizeNotifyEvent(ev, 'CardTitle');
        const copy = buildNotificationCopy({{
          kind: 'done',
          specialist: 'coder',
          threadTitle: 'CardTitle',
        }});
        const blob = JSON.stringify({{ wire, copy }});
        for (const bad of [fakeKey, 'LEAK_ME', 'PROMPT_LEAK', 'payload']) {{
          if (blob.includes(bad)) throw new Error('leaked ' + bad);
        }}
        console.log(JSON.stringify('ok'));
        """
    )
    assert out == "ok"


def test_eval_regressions_blocked_waiting_camel_meta_and_debounce() -> None:
    out = _run_node(
        f"""
        import {{
          createNotifyState, reduceNotifyEvent,
        }} from '{_STATIC}notifications.js';
        import {{ UnreadController, ReadReportDebouncer }} from '{_STATIC}unread.js';

        const feed = (s, ev) => reduceNotifyEvent(s, ev).state;
        // N1: blocked is settled (plan mode), never counted as approval waiting.
        let st = feed(createNotifyState(), {{ seq: 1, thread_key: 'web:p', task_id: 't1', specialist: 'main', kind: 'task_started' }});
        st = feed(st, {{ seq: 2, thread_key: 'web:p', task_id: 't1', specialist: 'main', kind: 'final', payload: {{ alert_reason: 'blocked' }} }});
        if (st.cards.has('web:p')) throw new Error('blocked is settled, not waiting');
        st = feed(st, {{ seq: 3, thread_key: 'web:p', task_id: 't2', specialist: 'main', kind: 'task_started', payload: {{ kind: 'ingress' }} }});
        if (st.cards.get('web:p')?.waiting.size) throw new Error('ingress start must clear main waiting');
        st = feed(st, {{ seq: 4, thread_key: 'web:p', task_id: 't2', specialist: 'main', kind: 'final', payload: {{ alert_reason: 'done' }} }});
        if (st.cards.has('web:p')) throw new Error('card should be idle after done');

        // N1b: blocked -> user replies via Feishu RESUME or new turn done final.
        let stb = feed(createNotifyState(), {{ seq: 1, thread_key: 'web:pb', task_id: 't1', specialist: 'main', kind: 'final', payload: {{ alert_reason: 'blocked' }} }});
        stb = feed(stb, {{ seq: 2, thread_key: 'web:pb', task_id: 't2', specialist: 'main', kind: 'final', payload: {{ alert_reason: 'done' }} }});
        if (stb.cards.has('web:pb')) throw new Error('main done final must clear stale main blocked');

        // N2: child decided -> main m1 done final clears m1 waiting, keeps c2 waiting.
        let st2 = feed(createNotifyState(), {{ seq: 1, thread_key: 'web:q', task_id: 'm1', specialist: 'main', kind: 'task_started' }});
        st2 = feed(st2, {{ seq: 2, thread_key: 'web:q', task_id: 'c1', specialist: 'coder', kind: 'need_decision', payload: {{ approval_id: 'c1' }} }});
        st2 = feed(st2, {{ seq: 3, thread_key: 'web:q', task_id: 'c2', specialist: 'eval', kind: 'need_decision', payload: {{ approval_id: 'c2' }} }});
        st2 = feed(st2, {{ seq: 4, thread_key: 'web:q', task_id: 'm1', specialist: 'main', kind: 'need_decision', payload: {{ approval_id: 'm1' }} }});
        st2 = feed(st2, {{ seq: 5, thread_key: 'web:q', task_id: 'c1', specialist: 'coder', kind: 'state_sync', payload: {{ state: 'decided', approval_id: 'c1', decision: 'approve' }} }});
        st2 = feed(st2, {{ seq: 6, thread_key: 'web:q', task_id: 'm1', specialist: 'main', kind: 'final', payload: {{ alert_reason: 'done' }} }});
        const w2 = [...(st2.cards.get('web:q')?.waiting.keys() || [])];
        if (w2.includes('m1') || w2.includes('c1')) throw new Error('stale m1/c1 waiting: ' + w2);
        if (!w2.includes('c2')) throw new Error('async child c2 waiting must survive');

        // N3: per-thread debouncer does not swallow thread A when switching to B.
        const timers = [];
        const sent = [];
        const d = new ReadReportDebouncer({{
          delayMs: 250,
          setTimeoutFn: (fn) => {{ timers.push(fn); return timers.length; }},
          clearTimeoutFn: () => {{}},
          postRead: (tk, seq) => sent.push([tk, seq]),
        }});
        d.schedule('web:A', 500);
        d.schedule('web:B', 30);
        for (const fn of timers) fn();
        const a = sent.find((x) => x[0] === 'web:A');
        const b = sent.find((x) => x[0] === 'web:B');
        if (!a || a[1] !== 500 || !b || b[1] !== 30) {{
          throw new Error('cross-thread debounce lost read: ' + JSON.stringify(sent));
        }}

        // N4: syncFromHistory reads camelCase hasMoreTurns from feed.historyMeta.
        let cur = 'web:c';
        const ctrl = new UnreadController({{
          doc: {{ visibilityState: 'hidden', addEventListener: () => {{}} }},
          win: {{ localStorage: null, addEventListener: () => {{}} }},
          getCurrentThread: () => cur,
          apiFetch: async () => ({{ ok: false, status: 500 }}),
        }});
        ctrl.syncFromHistory('web:c', {{
          last_read_seq: 4,
          hasMoreTurns: true,
          turns: [{{ task_id: 't31', first_seq: 10, last_seq: 20 }}],
        }}, null);
        if (ctrl.threads.get('web:c').hasMoreTurns !== true) {{
          throw new Error('camelCase hasMoreTurns ignored');
        }}
        console.log(JSON.stringify('ok'));
        """
    )
    assert out == "ok"


def test_blind_review_sibling_privacy_epoch_snapshot_and_raf() -> None:
    out = _run_node(
        f"""
        import {{
          createNotifyState, reduceNotifyEvent, sanitizeNotifyEvent,
          buildNotificationCopy, NotificationController,
        }} from '{_STATIC}notifications.js';
        import {{ UnreadController }} from '{_STATIC}unread.js';
        const feed = (s, ev) => reduceNotifyEvent(s, ev).state;

        // 1. Non-main normal final must not wipe main running / sibling error.
        let st = feed(createNotifyState(), {{ seq: 1, thread_key: 'web:s', task_id: 'm1', specialist: 'main', kind: 'task_started' }});
        st = feed(st, {{ seq: 2, thread_key: 'web:s', task_id: 'e1', specialist: 'eval', kind: 'error', payload: {{}} }});
        st = feed(st, {{ seq: 3, thread_key: 'web:s', task_id: 'w1', specialist: 'eval', kind: 'need_decision', payload: {{ approval_id: 'w1' }} }});
        st = feed(st, {{ seq: 4, thread_key: 'web:s', task_id: 'c1', specialist: 'coder', kind: 'task_started', payload: {{ kind: 'ingress' }} }});
        st = feed(st, {{ seq: 5, thread_key: 'web:s', task_id: 'c1', specialist: 'coder', kind: 'final', payload: {{ alert_reason: 'done' }} }});
        const sc = st.cards.get('web:s');
        if (!sc?.running.has('m1') || !sc?.errors.has('e1') || !sc?.waiting.has('w1')) {{
          throw new Error('non-main final wiped sibling state');
        }}
        // main decided must not wipe unrelated child waiting w1.
        st = feed(st, {{ seq: 6, thread_key: 'web:s', task_id: 'm1', specialist: 'main', kind: 'need_decision', payload: {{ approval_id: 'm1' }} }});
        st = feed(st, {{ seq: 7, thread_key: 'web:s', task_id: 'm1', specialist: 'main', kind: 'state_sync', payload: {{ state: 'decided', approval_id: 'm1', decision: 'approve' }} }});
        if (!st.cards.get('web:s')?.waiting.has('w1') || st.cards.get('web:s')?.waiting.has('m1')) {{
          throw new Error('main decided wiped unrelated child waiting');
        }}

        // 2. Lock-screen privacy: auto-derived prompt title must not appear in Notification or BC.
        const promptTitle = 'AUTO_PROMPT_SECRET_13800000000';
        const copy = buildNotificationCopy({{ kind: 'done', specialist: 'main', threadTitle: promptTitle }});
        const wire = sanitizeNotifyEvent({{ seq: 8, thread_key: 'web:s', task_id: 't8', kind: 'final', payload: {{ text: promptTitle }} }}, promptTitle);
        if (JSON.stringify({{ copy, wire }}).includes('AUTO_PROMPT_SECRET')) {{
          throw new Error('auto prompt title leaked to lock screen or BC');
        }}

        // 3. Server epoch reset: snapshot cursor lower than client cursor lowers floor.
        let est = createNotifyState(500);
        const ctrlSnap = new NotificationController({{
          doc: {{ title: '', querySelector: () => null }},
          win: {{ localStorage: null }},
          getCurrentThread: () => '',
          getThreadTitle: () => '',
          onOpenThread: () => {{}},
        }});
        ctrlSnap.state = est; ctrlSnap.cursor = 500;
        ctrlSnap.applySnapshot({{ cursor: 10, tasks: [] }});
        if (ctrlSnap.cursor !== 10 || ctrlSnap.state.cursor !== 10) {{
          throw new Error('snapshot did not reset cursor on server epoch rollback: ' + ctrlSnap.cursor);
        }}

        // 4. Leader broadcasts activity_snapshot to follower tabs.
        const posted = [];
        let followerHandler = null;
        class FakeBC {{
          constructor() {{}}
          postMessage(m) {{ posted.push(m); }}
        }}
        class FakeES {{
          constructor(url) {{ this.listeners = {{}}; FakeES.last = this; }}
          addEventListener(k, fn) {{ this.listeners[k] = fn; }}
          close() {{}}
        }}
        const mkWin = () => ({{
          BroadcastChannel: class {{ constructor() {{ this.onmessage = null; followerHandler = (d) => this.onmessage?.({{ data: d }}); }} postMessage(m) {{ posted.push(m); }} }},
          EventSource: FakeES,
          navigator: {{ locks: {{ request: (n, cb) => {{ void cb(); }} }} }},
          localStorage: null,
          addEventListener: () => {{}},
        }});
        const leader = new NotificationController({{
          doc: {{ title: '', querySelector: () => null, getElementById: () => null, addEventListener: () => {{}} }},
          win: mkWin(), getCurrentThread: () => '', getThreadTitle: () => '', onOpenThread: () => {{}},
        }});
        leader.start();
        FakeES.last.listeners['activity_snapshot']({{ data: JSON.stringify({{ cursor: 20, tasks: [{{ thread_key: 'web:bg', task_id: 'b1', specialist: 'main', status: 'need_decision' }}] }}) }});
        if (!posted.some((m) => m.type === 'snapshot')) throw new Error('leader did not broadcast snapshot');
        const follower = new NotificationController({{
          doc: {{ title: '', querySelector: () => null, getElementById: () => null, addEventListener: () => {{}} }},
          win: {{ BroadcastChannel: class {{ constructor() {{ setTimeout(() => {{}}, 0); }} }}, localStorage: null, addEventListener: () => {{}} }},
          getCurrentThread: () => '', getThreadTitle: () => '', onOpenThread: () => {{}},
        }});
        // Directly wire follower BC handler:
        follower.bc = {{ onmessage: null }};
        follower.start();
        follower.bc.onmessage({{ data: posted.find((m) => m.type === 'snapshot') }});
        if (follower.doc.title !== '(●) Nika — 待拍板') throw new Error('follower did not apply snapshot badge: ' + follower.doc.title);

        // 5. step events do not synchronously read layout; coalesce via rAF.
        let layoutReads = 0;
        let rafCb = null;
        const u = new UnreadController({{
          doc: {{ visibilityState: 'visible', hasFocus: () => true, addEventListener: () => {{}}, createElement: () => ({{ dataset: {{}}, appendChild: () => {{}}, addEventListener: () => {{}} }}) }},
          win: {{ localStorage: null, addEventListener: () => {{}}, requestAnimationFrame: (cb) => {{ rafCb = cb; return 1; }} }},
          getCurrentThread: () => 'web:r',
          apiFetch: async () => ({{ ok: false }}),
        }});
        u.ensureElements();
        u.threads.set('web:r', {{ readSeq: 10, hasMoreTurns: false }});
        const fakeFeed = {{
          get feedEl() {{ layoutReads++; return {{ scrollHeight: 1000, scrollTop: 100, clientHeight: 500 }}; }},
          inner: {{ children: [] }},
          turns: new Map(),
          sysLines: [],
          isTurnVisible: () => true,
        }};
        u.onLiveEvent('web:r', {{ kind: 'step', seq: 11 }}, fakeFeed);
        u.onLiveEvent('web:r', {{ kind: 'step', seq: 12 }}, fakeFeed);
        if (layoutReads !== 0) throw new Error('step event synchronously read layout');
        if (typeof rafCb !== 'function') throw new Error('step event did not schedule rAF');
        console.log(JSON.stringify('ok'));
        """
    )
    assert out == "ok"



def test_r1_filtered_hidden_unread_clamps_auto_read_seq() -> None:
    out = _run_node(
        f"""
        import {{ FeedView }} from '{_STATIC}turns.js';
        import {{ UnreadController }} from '{_STATIC}unread.js';

        const setup = (readSeq) => {{
          let agent = 'coder';
          const feedEl = new FakeEl('main');
          feedEl.scrollHeight = 2000;
          feedEl.clientHeight = 400;
          feedEl.scrollTop = 1600;
          const feed = makeFeedView(FeedView, {{ activeAgent: () => agent }}, feedEl);
          const posts = [];
          const doc = {{
            visibilityState: 'visible',
            hasFocus: () => true,
            createElement: (t) => new FakeEl(t),
            addEventListener: () => {{}},
          }};
          const win = {{ localStorage: null, addEventListener: () => {{}} }};
          const unread = new UnreadController({{
            doc, win,
            getCurrentThread: () => 'web:flt',
            apiFetch: async (url, opt) => {{ posts.push([url, opt.body]); return {{ ok: false }}; }},
          }});
          unread.bindFeed(feed);
          const meta = {{ lastReadSeq: readSeq, hasMoreTurns: false }};
          feed.historyMeta = meta;
          feed.applyHistory([
            {{ task_id: 't_main', session_id: 's_m', specialist: 'main', kind: 'ingress', prompt: 'hi main', status: 'done', first_seq: 450, last_seq: 500 }},
            {{ task_id: 't_coder', session_id: 's_c', specialist: 'coder', kind: 'ingress', prompt: 'hi coder', status: 'done', first_seq: 750, last_seq: 800 }},
          ], [
            {{ seq: 500, task_id: 't_main', session_id: 's_m', specialist: 'main', kind: 'final', payload: {{ text: 'main unread' }} }},
            {{ seq: 800, task_id: 't_coder', session_id: 's_c', specialist: 'coder', kind: 'final', payload: {{ text: 'coder done' }} }},
          ]);
          for (const [tid, a, b] of [['t_main', 450, 500], ['t_coder', 750, 800]]) {{
            const v = feed.turns.get(tid);
            v.firstSeq = a; v.lastSeq = b;
          }}
          unread.syncFromHistory('web:flt', meta, feed);
          feed.applyFilter();
          return {{ feed, unread, posts }};
        }};

        // Hidden main unread [450..500] while coder [750..800] is visible:
        // auto-read must clamp to 449 instead of 800.
        const a = setup(400);
        a.feed.feedEl.scrollTop = 1600;
        const reported = a.unread.maybeAutoRead(a.feed);
        const floorFiltered = a.unread.getFloor('web:flt');

        const out = await (async () => {{

        // Once main [450..500] is already read (readSeq=500), coder view can report 800.
        const b = setup(500);
        b.feed.feedEl.scrollTop = 1600;
        b.unread.maybeAutoRead(b.feed);
        const floorAfterMainRead = b.unread.getFloor('web:flt');
        return {{ reported, floorFiltered, floorAfterMainRead }};
        }})();
        console.log(JSON.stringify(out));
        """
    )
    assert out["reported"] is True
    assert out["floorFiltered"] == 449
    assert out["floorAfterMainRead"] == 800


def test_r2_blocked_is_settled_not_waiting() -> None:
    out = _run_node(
        f"""
        import {{
          createNotifyState, applyActivitySnapshot,
          reduceNotifyEvent, deriveBadgeState,
        }} from '{_STATIC}notifications.js';

        const snap = applyActivitySnapshot(createNotifyState(), {{
          cursor: 10,
          tasks: [
            {{ thread_key: 'web:b', task_id: 't_blk', specialist: 'main', status: 'blocked' }},
            {{ thread_key: 'web:d', task_id: 't_dec', specialist: 'main', status: 'need_decision' }},
          ],
        }});
        const blkWaiting = snap.cards.get('web:b')?.waiting.size || 0;
        const decWaiting = snap.cards.get('web:d')?.waiting.size || 0;

        const out = await (async () => {{

        const r = reduceNotifyEvent(createNotifyState(), {{
          seq: 11, thread_key: 'web:b', task_id: 't_blk', specialist: 'main',
          kind: 'final', payload: {{ alert_reason: 'blocked' }},
        }});
        const finalWaiting = r.state.cards.get('web:b')?.waiting.size || 0;
        const decisionIntents = r.intents.filter((i) => i.kind === 'decision').length;
        const badge = deriveBadgeState(r.state).kind;
        return {{ blkWaiting, decWaiting, finalWaiting, decisionIntents, badge }};
        }})();
        console.log(JSON.stringify(out));
        """
    )
    assert out["blkWaiting"] == 0
    assert out["decWaiting"] == 1
    assert out["finalWaiting"] == 0
    assert out["decisionIntents"] == 0
    assert out["badge"] == "idle"


def test_r3_return_to_bottom_pinned_thread_preserves_unread_divider() -> None:
    out = _run_node(
        f"""
        import {{ FeedView }} from '{_STATIC}turns.js';
        import {{ UnreadController }} from '{_STATIC}unread.js';

        const feedEl = new FakeEl('main');
        feedEl.clientHeight = 400;
        feedEl.scrollHeight = 1200;
        feedEl.scrollTop = 800;
        feedEl.getBoundingClientRect = () => ({{ top: 0, height: 400 }});
        let cur = 'web:S';
        const doc = {{
          visibilityState: 'visible',
          hasFocus: () => true,
          createElement: (t) => {{
            const el = new FakeEl(t);
            el.getBoundingClientRect = () => ({{ top: 600, height: 24 }});
            return el;
          }},
          addEventListener: () => {{}},
        }};
        const win = {{ localStorage: null, addEventListener: () => {{}} }};
        const unread = new UnreadController({{
          doc, win,
          getCurrentThread: () => cur,
          apiFetch: async () => ({{ ok: false }}),
        }});
        const feed = makeFeedView(FeedView, {{
          activeAgent: () => 'main',
          onHistoryRendered: () => unread.syncFromHistory(cur, feed.historyMeta || {{}}, feed),
          onRestoreUnreadScroll: () => unread.restoreScrollIfNeeded(feed),
          onHistoryPinned: () => unread.maybeAutoRead(feed),
          hasUnreadHistory: () => unread.hasUnreadInFeed?.(cur, feed) ?? false,
        }}, feedEl);
        unread.bindFeed(feed);

        const openS = (turns, events, readSeq) => {{
          cur = 'web:S';
          feed.setViewKey('web:S');
          feed.historyMeta = {{ lastReadSeq: readSeq, hasMoreTurns: false }};
          feed.applyHistory(turns, events);
        }};
        // 1) Initially at bottom of web:S, fully read up to seq=100.
        openS(
          [{{ task_id: 't1', session_id: 's1', specialist: 'main', kind: 'ingress', prompt: 'q1', status: 'done', first_seq: 1, last_seq: 100 }}],
          [{{ seq: 100, task_id: 't1', session_id: 's1', specialist: 'main', kind: 'final', payload: {{ text: 'a1' }} }}],
          100,
        );
        // 2) Switch away while pinned at bottom.
        cur = 'web:other';
        feed.setViewKey('web:other');
        // 3) Switch back after background reply seq=140..160 arrived.
        openS(
          [
            {{ task_id: 't1', session_id: 's1', specialist: 'main', kind: 'ingress', prompt: 'q1', status: 'done', first_seq: 1, last_seq: 100 }},
            {{ task_id: 't2', session_id: 's1', specialist: 'main', kind: 'ingress', prompt: 'q2', status: 'done', first_seq: 140, last_seq: 160 }},
          ],
          [
            {{ seq: 100, task_id: 't1', session_id: 's1', specialist: 'main', kind: 'final', payload: {{ text: 'a1' }} }},
            {{ seq: 160, task_id: 't2', session_id: 's1', specialist: 'main', kind: 'final', payload: {{ text: 'a2 unread' }} }},
          ],
          100,
        );
        const floorAfterReturn = unread.getFloor('web:S');
        const dividerAfterReturn = unread.placedKey;
        const pinnedAfterReturn = feed.scroller.pinned;

        const out = await (async () => {{

        // 4) User scrolls down to bottom -> now it marks read and clears divider.
        feed.scroller.applyAction({{ type: 'wheel-down', dist: 0 }});
        feedEl.scrollTop = feedEl.scrollHeight;
        unread.maybeAutoRead(feed);
        const floorAfterScroll = unread.getFloor('web:S');
        const dividerAfterScroll = unread.placedKey;
        return {{
          floorAfterReturn, dividerAfterReturn, pinnedAfterReturn,
          floorAfterScroll, dividerAfterScroll,
        }};
        }})();
        console.log(JSON.stringify(out));
        """
    )
    assert out["floorAfterReturn"] == 100
    assert out["dividerAfterReturn"] != ""
    assert out["pinnedAfterReturn"] is False
    assert out["floorAfterScroll"] == 160
    assert out["dividerAfterScroll"] == ""


def test_r4_multitab_localstorage_floor_monotonic_merge() -> None:
    out = _run_node(
        f"""
        import {{ UnreadController }} from '{_STATIC}unread.js';

        const backing = new Map([['nika-read-floor', JSON.stringify({{ 'web:T': 100 }})]]);
        const mkWin = () => {{
          const listeners = {{}};
          return {{
            listeners,
            localStorage: {{
              getItem: (k) => backing.get(k) ?? null,
              setItem: (k, v) => backing.set(k, String(v)),
            }},
            addEventListener: (t, fn) => {{ listeners[t] = fn; }},
          }};
        }};
        const mkDoc = () => ({{
          visibilityState: 'visible', hasFocus: () => true,
          createElement: (t) => new FakeEl(t), addEventListener: () => {{}},
        }});
        const winA = mkWin();
        const winB = mkWin();
        const tabA = new UnreadController({{ doc: mkDoc(), win: winA, getCurrentThread: () => 'web:T', apiFetch: async () => ({{ ok: false }}) }});
        const tabB = new UnreadController({{ doc: mkDoc(), win: winB, getCurrentThread: () => 'web:T', apiFetch: async () => ({{ ok: false }}) }});

        tabA.bumpFloor('web:T', 500);
        const storedAfterA = JSON.parse(backing.get('nika-read-floor'))['web:T'];
        // Tab B had stale in-memory floor=100 and now reads up to 200.
        tabB.bumpFloor('web:T', 200);
        const storedAfterB = JSON.parse(backing.get('nika-read-floor'))['web:T'];
        const floorB = tabB.getFloor('web:T');

        const out = await (async () => {{

        // Cross-tab storage event syncs Tab B memory floor upward.
        backing.set('nika-read-floor', JSON.stringify({{ 'web:T': 900 }}));
        winB.listeners.storage?.({{ key: 'nika-read-floor', newValue: backing.get('nika-read-floor') }});
        const floorBAfterEvent = tabB.getFloor('web:T');
        return {{ storedAfterA, storedAfterB, floorB, floorBAfterEvent }};
        }})();
        console.log(JSON.stringify(out));
        """
    )
    assert out["storedAfterA"] == 500
    assert out["storedAfterB"] == 500
    assert out["floorB"] == 500
    assert out["floorBAfterEvent"] == 900


def test_r5_peer_tab_focus_suppresses_leader_notification() -> None:
    out = _run_node(
        f"""
        import {{ NotificationController }} from '{_STATIC}notifications.js';

        const realNow = Date.now;
        let fakeNow = 1_700_000_000_000;
        Date.now = () => fakeNow;
        const out = await (async () => {{
          try {{
          const channels = [];
          class BusBC {{
            constructor() {{ this.onmessage = null; channels.push(this); }}
            postMessage(data) {{
              for (const ch of channels) {{
                if (ch !== this) ch.onmessage?.({{ data }});
              }}
            }}
            close() {{}}
          }}
          let popCount = 0;
          class FakeNotification {{
            static permission = 'granted';
            constructor(title, opt) {{ popCount += 1; }}
          }}
          const mkTab = (vis, focused, thread) => {{
            const win = {{
              BroadcastChannel: BusBC,
              Notification: FakeNotification,
              localStorage: null,
              addEventListener: () => {{}},
              setInterval: () => 1,
              clearInterval: () => {{}},
            }};
            const doc = {{
              title: '',
              visibilityState: vis,
              hasFocus: () => focused,
              getElementById: () => null,
              querySelector: () => null,
              addEventListener: () => {{}},
            }};
            const ctrl = new NotificationController({{
              doc, win, getCurrentThread: () => thread, onOpenThread: () => {{}},
            }});
            // Skip leader election SSE; only bring up BroadcastChannel + focus tracking.
            ctrl.started = true;
            ctrl.bindToggleButton();
            ctrl.bindFocusTracking();
            ctrl.bc = new BusBC();
            ctrl.bc.onmessage = (msg) => ctrl.handleBroadcast?.(msg?.data);
            return ctrl;
          }};
          const leader = mkTab('hidden', false, 'web:X');
          leader.lockRole = 'LEADER';
          const peer = mkTab('visible', true, 'web:X');
          peer.broadcastFocus?.();

          leader.maybeNotify({{ kind: 'done', threadKey: 'web:X', specialist: 'coder' }});
          const whilePeerFocused = popCount;

          // Peer blurs web:X and focuses a DIFFERENT thread: must not suppress web:X.
          peer.broadcastBlur?.();
          const otherPeer = mkTab('visible', true, 'web:Y');
          otherPeer.broadcastFocus?.();
          leader.maybeNotify({{ kind: 'done', threadKey: 'web:X', specialist: 'coder' }});
          const withOtherThreadPeer = popCount;

          // Once heartbeats go stale beyond TTL, leader notifies again.
          fakeNow += 10_000;
          leader.maybeNotify({{ kind: 'done', threadKey: 'web:X', specialist: 'coder' }});
          const afterTtlExpiry = popCount;
          return {{ whilePeerFocused, withOtherThreadPeer, afterTtlExpiry }};
          }} finally {{
            Date.now = realNow;
          }}
        }})();
        console.log(JSON.stringify(out));
        """
    )
    assert out["whilePeerFocused"] == 0
    assert out["withOtherThreadPeer"] == 1
    assert out["afterTtlExpiry"] == 2


def test_peer_blur_is_scoped_to_tab_id_and_resumed_clears_waiting() -> None:
    out = _run_node(
        f"import {{ NotificationController, reduceNotifyEvent, createNotifyState }} from '{_STATIC}notifications.js';\n"
        "const ctrl = new NotificationController({ doc: fakeDoc, win: {}, getCurrentThread: () => 'web:a' });\n"
        "const now = Date.now();\n"
        "ctrl.handleBroadcast({ type: 'focus', tabId: 'tab_b', threadKey: 'web:a', ts: now });\n"
        "ctrl.handleBroadcast({ type: 'focus', tabId: 'tab_a', threadKey: 'web:a', ts: now - 100 });\n"
        "ctrl.handleBroadcast({ type: 'blur', tabId: 'tab_a', threadKey: 'web:a' });\n"
        "const stillFocused = ctrl.hasPeerFocus('web:a', now);\n"
        "const st0 = reduceNotifyEvent(createNotifyState(), { seq: 0, kind: 'task_started', task_id: 't0', thread_key: 'web:a', specialist: 'coder', payload: {} }).state;\n"
        "const st1 = reduceNotifyEvent(st0, { seq: 1, kind: 'need_decision', task_id: 't1', thread_key: 'web:a', specialist: 'coder', payload: { approval_id: 'a1' } }).state;\n"
        "const st2 = reduceNotifyEvent(st1, { seq: 2, kind: 'state_sync', task_id: 't1', thread_key: 'web:a', specialist: 'coder', payload: { state: 'running', task_id: 't1' } }).state;\n"
        "process.stdout.write(JSON.stringify({ stillFocused, waitingAfterRun: st2.cards.get('web:a').waiting.size }));"
    )
    assert out == {"stillFocused": True, "waitingAfterRun": 0}
