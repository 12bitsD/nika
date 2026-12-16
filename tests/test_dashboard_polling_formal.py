"""Exhaustive BFS for DashboardController quiet polling x user interaction.

Drives the real ``DashboardController`` with gated ``/api/dashboard/usage``
responses and deterministic server state, checking:

- D1: a user-collapsed ``<details>`` (e.g. overview trend charts) stays
  collapsed across quiet summary polls.
- D2: changing usage filters while a quiet usage poll is in flight is never
  dropped; once settled, rendered usage data matches the selected filters.
- D3: overview quiet polls refresh watch activity and trend series rather than
  leaving stale cached data on screen.
- D4: unchanged quiet polls on the watches tab do not rebuild the DOM.
"""

from __future__ import annotations

from tests.support import STATIC_URI, run_web_module


def test_dashboard_polling_bfs_invariants() -> None:
    out = run_web_module(
        f"""
        import {{ DashboardController }} from '{STATIC_URI}dashboard.js';

        function walk(el, pred, out = []) {{
          for (const c of el.children || []) {{
            if (c.tagName) {{ if (pred(c)) out.push(c); walk(c, pred, out); }}
          }}
          return out;
        }}
        const proto = Object.getPrototypeOf(fakeDoc.createElement('div'));
        const origQsa = proto.querySelectorAll;
        proto.querySelectorAll = function (sel) {{
          if (sel === 'details[data-detail-key]') return walk(this, (e) => e.tagName === 'DETAILS' && Boolean(e.dataset?.detailKey));
          if (sel === 'details[open][data-detail-key]') return walk(this, (e) => e.tagName === 'DETAILS' && e.open && e.dataset?.detailKey);
          if (sel.startsWith('details[data-detail-key="')) return walk(this, (e) => e.tagName === 'DETAILS' && e.dataset?.detailKey === sel.slice(25, -2));
          if (sel === '[data-detail-key]') return walk(this, (e) => Boolean(e.dataset?.detailKey));
          return origQsa.call(this, sel);
        }};
        fakeDoc.querySelectorAll = (sel) => walk(fakeDoc.getElementById('dashboardBody'), (e) => e.classList?.contains(sel.replace('.', '')));
        const origReplaceChildren = proto.replaceChildren;
        proto.replaceChildren = function (...nodes) {{
          let cur = fakeDoc.activeElement, inside = false;
          while (cur) {{ if (cur === this) {{ inside = true; break; }} cur = cur.parentNode; }}
          origReplaceChildren.call(this, ...nodes);
          if (inside) fakeDoc.activeElement = {{ tagName: 'BODY' }};
        }};

        const clone = (x) => JSON.parse(JSON.stringify(x));
        const tick = () => new Promise((r) => setImmediate(r));

        let gateUsage = false;
        let pendingUsageResolve = null;
        const srv = {{
          sumVer: 0,
          requestedModels: [],
          usageModelsFilter: [],
          dashData: {{
            overview: {{ active_watches: 1, pending_decisions: 0 }},
            usage_daily: [{{ day: '12-11', input_tokens: 10, output_tokens: 5, cached_tokens: 1, est_cost_usd: 0.01 }}],
            specialists: [], memory: {{}},
          }},
          watches: [{{ watch_id: 'w1', name: 'Alpha', kind: 'watch', state: 'active', wake_count: 1, tokens_used: 100, cursor: {{}}, work_keys: {{}}, standing_notes: [] }}],
        }};

        function summaryPayload() {{
          return {{
            today: {{ input_tokens: 10 * (srv.sumVer + 1), output_tokens: 5 }},
            budget: {{}},
            action_queue: [],
            abnormal_watches: [],
            watches: clone(srv.watches),
            usage_daily: clone(srv.dashData.usage_daily),
          }};
        }}

        function makeDash() {{
          return new DashboardController(fakeDoc, {{
            isMobile: () => false,
            api: async (url) => {{
              if (url === '/api/im/status') return {{ ok: false, status: 503, json: async () => ({{}}) }};
              if (url === '/api/watches') return {{ ok: true, status: 200, json: async () => ({{ watches: clone(srv.watches) }}) }};
              if (url.startsWith('/api/dashboard/summary')) {{
                return {{ ok: true, status: 200, headers: {{ get: () => `"v${{srv.sumVer}}-${{srv.watches[0].wake_count}}"` }}, json: async () => summaryPayload() }};
              }}
              if (url.startsWith('/api/dashboard/usage?')) {{
                const q = new URLSearchParams(url.split('?')[1]);
                const models = q.get('models') || '';
                srv.requestedModels = models ? models.split(',') : [];
                if (gateUsage) {{
                  await new Promise((res) => {{ pendingUsageResolve = res; }});
                }}
                const applied = srv.requestedModels.slice();
                srv.usageModelsFilter = applied;
                return {{
                  ok: true, status: 200,
                  json: async () => ({{
                    filters: {{ models: applied }},
                    group_by: ['day'], series: [],
                    rankings: {{ models: [{{ model_id: 'k3', provider: 'p', tokens: 100, calls: 1 }}] }},
                    totals: {{}},
                  }}),
                }};
              }}
              if (url.startsWith('/api/dashboard/usage/tasks')) return {{ ok: true, status: 200, json: async () => ({{ items: [] }}) }};
              if (url.startsWith('/api/dashboard/dreaming')) return {{ ok: true, status: 200, json: async () => ({{ ok: true, runs: [] }}) }};
              return {{ ok: true, status: 200, json: async () => clone(srv.dashData) }};
            }},
          }});
        }}

        async function initState(tab) {{
          gateUsage = false;
          pendingUsageResolve = null;
          const dash = makeDash();
          dash.opened = true;
          dash.tab = tab;
          dash.data = clone(srv.dashData);
          dash.watches = clone(srv.watches);
          dash.summary = summaryPayload();
          dash.summaryEtag = `"v0-1"`;
          dash.usageData = {{ filters: {{ models: [] }}, rankings: {{ models: [{{ model_id: 'k3', provider: 'p' }}] }}, series: [], totals: {{}} }};
          dash.renderChrome();
          dash.renderBody();
          return dash;
        }}

        function chartsEl() {{
          return fakeDoc.getElementById('dashboardBody').querySelectorAll('[data-detail-key]').find((d) => d.dataset.detailKey === 'overview-charts') || null;
        }}

        function extract(dash) {{
          const body = fakeDoc.getElementById('dashboardBody');
          const charts = chartsEl();
          return {{
            tab: dash.tab,
            sumVer: srv.sumVer,
            dashSummary: dash.summary,
            summaryEtag: dash.summaryEtag,
            dashWatchesWake: dash.watches[0]?.wake_count,
            srvWake: srv.watches[0].wake_count,
            chartsOpen: charts ? charts.open : null,
            bodyScroll: body.scrollTop,
            usageFiltersModels: (dash.usageFilters?.models || []).slice(),
            usageDataModels: (dash.usageData?.filters?.models || []).slice(),
            inFlightUsage: pendingUsageResolve !== null,
            inFlightModels: srv.requestedModels.slice(),
            savedWatches: clone(dash.watches),
            savedUsageData: clone(dash.usageData),
            lastWatchesSig: dash._lastWatchesSig,
            lastViewKey: dash._lastViewKey,
            detailState: [...(dash.detailState || new Map()).entries()],
          }};
        }}

        function keyOf(L) {{
          return JSON.stringify([L.tab, L.sumVer, L.srvWake, L.dashWatchesWake, L.chartsOpen, L.bodyScroll, L.usageFiltersModels, L.usageDataModels, L.inFlightUsage, L.inFlightModels, L.lastWatchesSig, L.lastViewKey, L.detailState]);
        }}

        async function restore(L) {{
          srv.sumVer = L.sumVer;
          srv.watches[0].wake_count = L.srvWake;
          const dash = await initState(L.tab);
          dash.summary = clone(L.dashSummary);
          dash.summaryEtag = L.summaryEtag;
          dash.watches = clone(L.savedWatches);
          dash.usageFilters = {{ ...dash.usageFilters, models: L.usageFiltersModels.slice() }};
          dash.usageData = clone(L.savedUsageData);
          dash._lastWatchesSig = L.lastWatchesSig || '';
          dash._lastViewKey = L.lastViewKey || '';
          dash.detailState = new Map(L.detailState || []);
          dash.renderBody({{ quiet: true }});
          const body = fakeDoc.getElementById('dashboardBody');
          body.scrollTop = L.bodyScroll;
          const charts = chartsEl();
          if (charts && L.chartsOpen !== null) {{
            charts.open = L.chartsOpen;
          }}
          if (L.inFlightUsage) {{
            gateUsage = true;
            pendingUsageResolve = null;
            dash.usageFilters = {{ ...dash.usageFilters, models: L.inFlightModels.slice() }};
            void dash.loadUsageData({{ quiet: true }});
            await tick();
            dash.usageFilters = {{ ...dash.usageFilters, models: L.usageFiltersModels.slice() }};
          }}
          return dash;
        }}

        const violations = {{}};
        const traces = {{}};
        const queue = [];
        for (const tab of ['overview', 'specialists', 'watches']) {{
          srv.sumVer = 0;
          srv.watches[0].wake_count = 1;
          const d = await initState(tab);
          queue.push({{ L: extract(d), trace: [`open_${{tab}}`] }});
        }}
        const seen = new Set();
        let states = 0, edges = 0;
        const MAX_DEPTH = 4;

        while (queue.length) {{
          const {{ L, trace }} = queue.shift();
          const k = keyOf(L);
          if (seen.has(k)) continue;
          seen.add(k);
          states++;

          if (L.tab === 'specialists' && !L.inFlightUsage && trace.length > 1) {{
            if (JSON.stringify(L.usageFiltersModels) !== JSON.stringify(L.usageDataModels)) {{
              violations.D2_USAGE_FILTER_DROPPED_OR_STALE ??= `filters=${{JSON.stringify(L.usageFiltersModels)}} data=${{JSON.stringify(L.usageDataModels)}}`;
              traces.D2_USAGE_FILTER_DROPPED_OR_STALE ??= trace.join(' -> ');
            }}
          }}
          if (trace.length - 1 >= MAX_DEPTH) continue;

          const step = async (label, fn) => {{
            const sumBefore = srv.sumVer;
            const wakeBefore = srv.watches[0].wake_count;
            const dash = await restore(L);
            const bodyBefore = fakeDoc.getElementById('dashboardBody').children[0];
            const prevCharts = chartsEl()?.open ?? null;
            await fn(dash);
            await tick(); await tick();
            const bodyAfter = fakeDoc.getElementById('dashboardBody').children[0];
            const next = extract(dash);
            if (label === 'poll_quiet_summary_changed' && prevCharts === false && next.chartsOpen === true) {{
              violations.D1_COLLAPSED_CHARTS_REOPENED ??= 'user collapsed overview-charts, quiet poll reopened it';
              traces.D1_COLLAPSED_CHARTS_REOPENED ??= [...trace, label].join(' -> ');
            }}
            if (label === 'poll_quiet_watch_changed' && next.dashWatchesWake !== next.srvWake) {{
              violations.D3_OVERVIEW_QUIET_POLL_STALE_WATCHES ??= `dash.watches wake_count=${{next.dashWatchesWake}} vs server=${{srv.watches[0].wake_count}}`;
              traces.D3_OVERVIEW_QUIET_POLL_STALE_WATCHES ??= [...trace, label].join(' -> ');
            }}
            if (label === 'poll_quiet_unchanged' && dash.tab === 'watches' && bodyBefore !== bodyAfter) {{
              violations.D4_WATCHES_UNCHANGED_REBUILT_DOM ??= 'unchanged quiet poll rebuilt watches DOM';
              traces.D4_WATCHES_UNCHANGED_REBUILT_DOM ??= [...trace, label].join(' -> ');
            }}
            edges++;
            queue.push({{ L: next, trace: [...trace, label] }});
            srv.sumVer = sumBefore;
            srv.watches[0].wake_count = wakeBefore;
          }};

          await step('poll_quiet_unchanged', async (dash) => {{ await dash.refresh(true); }});
          if (L.inFlightUsage) {{
            await step('resolve_usage_poll', async () => {{
              gateUsage = false;
              if (pendingUsageResolve) pendingUsageResolve();
              pendingUsageResolve = null;
              await tick(); await tick();
            }});
          }}
          if (L.tab === 'overview') {{
            await step('user_collapse_charts', async (dash) => {{
              const c = chartsEl();
              if (c) {{
                c.open = !c.open;
              }}
            }});
            await step('poll_quiet_summary_changed', async (dash) => {{
              srv.sumVer += 1;
              await dash.refresh(true);
            }});
            await step('poll_quiet_watch_changed', async (dash) => {{
              srv.watches[0].wake_count = L.srvWake === 1 ? 77 : 1;
              await dash.refresh(true);
            }});
          }}
          if (L.tab === 'specialists') {{
            await step('user_toggle_model_k3', async (dash) => {{
              dash.toggleUsageFilter('models', 'k3');
              await tick(); await tick();
            }});
            if (!L.inFlightUsage) {{
              await step('begin_quiet_usage_poll', async (dash) => {{
                gateUsage = true;
                pendingUsageResolve = null;
                void dash.loadUsageData({{ quiet: true }});
                await tick();
              }});
            }}
          }}
        }}
        process.stdout.write(JSON.stringify({{ states, edges, violations, traces }}));
        """
    )
    assert out["violations"] == {}, out
    assert out["states"] >= 20, out
