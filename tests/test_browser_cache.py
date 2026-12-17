"""Issue #107: versioned static caching + two-tier session history cache."""

from __future__ import annotations

import gzip
import json
import re
import shutil
from pathlib import Path
from typing import Any

import httpx
import pytest

import nika.web.web_ui as web_ui
from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


class _NoopScheduler:
    def is_running(self) -> bool:
        return False


def _make_app(db_path: Path):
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


def test_static_asset_rev_is_deterministic_and_tracks_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = web_ui._STATIC_DIR
    dst = tmp_path / "static"
    shutil.copytree(src, dst)
    monkeypatch.setattr(web_ui, "_STATIC_DIR", dst)
    try:
        web_ui._static_manifest.cache_clear()
        web_ui.render_index_html.cache_clear()
        web_ui.render_manifest.cache_clear()
        web_ui.load_web_asset.cache_clear()

        rev1 = web_ui.static_asset_rev()
        assert re.fullmatch(r"[0-9a-f]{16}", rev1)
        assert web_ui.static_asset_rev() == rev1

        target = dst / "session.js"
        original = target.read_bytes()
        target.write_bytes(original + b"\n// cache rev probe\n")
        web_ui._static_manifest.cache_clear()
        rev2 = web_ui.static_asset_rev()
        assert rev2 != rev1

        target.write_bytes(original)
        web_ui._static_manifest.cache_clear()
        assert web_ui.static_asset_rev() == rev1
    finally:
        web_ui._static_manifest.cache_clear()
        web_ui.render_index_html.cache_clear()
        web_ui.render_manifest.cache_clear()
        web_ui.load_web_asset.cache_clear()


async def test_versioned_static_headers_traversal_gzip_and_vendor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    web_ui._GZIP_CACHE.clear()
    app, ledger, _auth = _make_app(tmp_path / "static.db")
    rev = web_ui.static_asset_rev()
    calls = {"gzip": 0}
    orig_compress = gzip.compress

    def _counting(data: bytes, *args: object, **kwargs: object) -> bytes:
        calls["gzip"] += 1
        return orig_compress(data, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(gzip, "compress", _counting)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            index = await client.get("/")
            assert index.status_code == 200
            prefix = f"/static/_v/{rev}/"
            assert f'href="{prefix}styles.css"' in index.text
            assert f'src="{prefix}app.js"' in index.text
            assert f'href="{prefix}history_cache.js"' in index.text
            assert not re.findall(r'(?:href|src)="/static/(?!_v/)', index.text)

            v_css = await client.get(
                f"{prefix}styles.css", headers={"Accept-Encoding": "gzip"}
            )
            assert v_css.status_code == 200
            cc = v_css.headers.get("cache-control", "")
            assert cc == "public, max-age=31536000, immutable"
            assert v_css.headers.get("content-encoding") == "gzip"
            assert "data-theme" in v_css.text
            assert calls["gzip"] >= 1
            before = calls["gzip"]
            for _ in range(2):
                again = await client.get(
                    f"{prefix}styles.css",
                    headers={"Accept-Encoding": "gzip"},
                )
                assert again.status_code == 200
                assert again.headers.get("content-encoding") == "gzip"
            assert calls["gzip"] == before

            etag = v_css.headers["etag"]
            not_mod = await client.get(
                f"{prefix}styles.css",
                headers={
                    "Accept-Encoding": "gzip",
                    "If-None-Match": etag,
                },
            )
            assert not_mod.status_code == 304
            assert not not_mod.content
            assert "immutable" in not_mod.headers.get("cache-control", "")

            stale = await client.get("/static/_v/0000000000000000/styles.css")
            assert stale.status_code == 200
            assert "no-cache" in stale.headers.get("cache-control", "")
            assert "data-theme" in stale.text

            missing = await client.get(f"{prefix}does-not-exist.js")
            assert missing.status_code == 404

            for evil in (
                f"{prefix}..%2fweb_ui.py",
                f"{prefix}%2e%2e/web_ui.py",
                f"{prefix}..%2f..%2fpyproject.toml",
            ):
                escaped = await client.get(evil)
                assert escaped.status_code == 404
                assert "StaticFiles" not in escaped.text

            turns = await client.get(f"{prefix}turns.js")
            assert turns.status_code == 200
            for rel in re.findall(
                r"""from\s+['"](\./[^'"]+)['"]""", turns.text
            ):
                sub = await client.get(f"{prefix}{rel[2:]}")
                assert sub.status_code == 200
                assert "immutable" in sub.headers.get("cache-control", "")

            plain = await client.get("/static/styles.css")
            assert plain.status_code == 200
            assert "no-cache" in plain.headers.get("cache-control", "")
            vendor = await client.get("/static/vendor/purify.es.js?v=20261204")
            assert vendor.status_code == 200
            vcc = vendor.headers.get("cache-control", "")
            assert "max-age=" in vcc and "immutable" in vcc
    finally:
        await ledger.close()


async def test_history_endpoint_etag_roundtrip_304(tmp_path: Path) -> None:
    app, ledger, auth = _make_app(tmp_path / "history_etag.db")
    try:
        await ledger.accept_ingress(
            IngressEnvelope(
                "ev-cache-1",
                "web",
                "web:cache",
                "hello",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            client.cookies.set(
                "nika_session", auth.login("127.0.0.1", "pw").token
            )
            first = await client.get(
                "/api/threads/web:cache/history",
                headers={"cache-control": "no-store"},
            )
            assert first.status_code == 200
            etag = first.headers.get("etag", "")
            assert etag
            hit = await client.get(
                "/api/threads/web:cache/history",
                headers={
                    "If-None-Match": etag,
                    "cache-control": "no-store",
                },
            )
            assert hit.status_code == 304
            assert not hit.content
    finally:
        await ledger.close()


@pytest.mark.parametrize("path", ["/", "/manifest.webmanifest", "/sw.js"])
async def test_entrypoints_serve_etag_and_304(
    tmp_path: Path, path: str
) -> None:
    app, ledger, _auth = _make_app(tmp_path / "entrypoints.db")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            first = await client.get(path)
            assert first.status_code == 200
            etag = first.headers.get("etag", "")
            assert etag.startswith('"') and etag.endswith('"')
            assert "no-cache" in first.headers.get("cache-control", "")

            for inm in (etag, "*", f'"other-tag", {etag}', f"W/{etag}"):
                hit = await client.get(path, headers={"If-None-Match": inm})
                assert hit.status_code == 304
                assert not hit.content
                assert hit.headers.get("etag") == etag
                assert "no-cache" in hit.headers.get("cache-control", "")

            miss = await client.get(
                path, headers={"If-None-Match": '"other-tag"'}
            )
            assert miss.status_code == 200
            assert miss.content == first.content
    finally:
        await ledger.close()


_FAKE_IDB_JS = """
function createFakeIdb() {
  const stores = new Map();
  return {
    stores,
    open(name, version) {
      const req = {
        result: null, onsuccess: null, onerror: null,
        onblocked: null, onupgradeneeded: null,
      };
      queueMicrotask(() => {
        let store = stores.get(name);
        const db = {
          objectStoreNames: { contains: (n) => stores.has(name) },
          createObjectStore: (n) => {
            store = new Map();
            stores.set(name, store);
          },
          transaction: (n, mode) => {
            const tx = { oncomplete: null, onabort: null, onerror: null };
            const finish = () => queueMicrotask(() => tx.oncomplete?.());
            const reqOf = (val) => {
              const r = { result: val, onsuccess: null, onerror: null };
              queueMicrotask(() => r.onsuccess?.());
              return r;
            };
            tx.objectStore = () => ({
              get: (k) => reqOf(store?.get(k) ?? undefined),
              put: (v) => { store.set(v.threadKey, structuredClone(v)); },
              delete: (k) => { store.delete(k); },
              clear: () => { store.clear(); },
              count: () => {
                const r = reqOf(store.size);
                queueMicrotask(() => {
                  if (store.size <= 12) finish();
                });
                return r;
              },
              getAllKeys: () => {
                const r = reqOf([...store.keys()]);
                queueMicrotask(finish);
                return r;
              },
              getAll: () => {
                throw new Error('getAll must not deserialize full IDB rows');
              },
            });
            return tx;
          },
          close() {},
        };
        req.result = db;
        if (!store) req.onupgradeneeded?.();
        req.onsuccess?.();
      });
      return req;
    },
  };
}
"""


def test_history_cache_node_memory_lru_bounds_and_validation() -> None:
    out = _run_node(
        f"""
        import {{ HistoryCache }} from '{_STATIC}history_cache.js';
        (async () => {{
          const c = new HistoryCache({{ maxEntries: 8 }});
          const noIdb = typeof globalThis.indexedDB === 'undefined';
          c.put('bad1', null);
          c.put('bad2', {{}});
          c.put('bad3', []);
          const bad = (
            c.getMemory('bad1') || c.getMemory('bad2') || c.getMemory('bad3')
          );
          for (let i = 0; i < 8; i++) {{
            const body = {{ turns: [{{ task_id: 'k' + i }}], events: [] }};
            c.put('t' + i, body, '"e' + i + '"');
          }}
          c.getMemory('t0');
          c.put('t8', {{ turns: [{{ task_id: 'k8' }}], events: [] }}, '"e8"');
          const kept0 = Boolean(c.getMemory('t0'));
          const evicted1 = c.getMemory('t1') === null;
          const tiny = new HistoryCache({{ maxEntries: 4, maxBytes: 400 }});
          tiny.put('a', {{ turns: [], events: [], pad: 'x'.repeat(80) }});
          tiny.put('b', {{ turns: [], events: [], pad: 'y'.repeat(80) }});
          tiny.put('huge', {{ turns: [], events: [], pad: 'z'.repeat(2000) }});
          const hugeSkipped = tiny.getMemory('huge') === null;
          const got = await c.get('t8');
          process.stdout.write(JSON.stringify({{
            noIdb, bad: Boolean(bad), kept0, evicted1, hugeSkipped,
            tinyBytesOk: tiny._memoryBytes <= 400, etag: got?.etag,
          }}));
        }})();
        """
    )
    assert out == {
        "noIdb": True,
        "bad": False,
        "kept0": True,
        "evicted1": True,
        "hugeSkipped": True,
        "tinyBytesOk": True,
        "etag": '"e8"',
    }


def test_history_cache_earlier_pages_merge_preserve_and_epoch() -> None:
    out = _run_node(
        f"""
        import {{ HistoryCache, withEarlier }} from '{_STATIC}history_cache.js';
        const c = new HistoryCache();
        const turn = (id, seq) => ({{
          task_id: id, first_seq: seq, last_seq: seq + 5,
        }});
        c.put('tk', {{
          epoch: 'ep1',
          turns: [turn('t5', 50), turn('t6', 60)],
          events: [{{ seq: 55, task_id: 't5' }}],
          has_more_turns: true,
        }}, '"e1"');
        c.prependEarlier('tk', {{
          turns: [turn('t3', 30), turn('t4', 40), turn('t5', 50)],
          events: [
            {{ seq: 35, task_id: 't3' }},
            {{ seq: 45, task_id: 't4' }},
            {{ seq: 45, task_id: 't4' }},
            {{ seq: 55, task_id: 't5' }},
          ],
          has_more_turns: true,
        }});
        const merged = withEarlier(c.getMemory('tk'));
        c.put('tk', {{
          epoch: 'ep1',
          turns: [
            turn('t4', 40), turn('t5', 50), turn('t6', 60), turn('t7', 70),
          ],
          events: [],
          has_more_turns: true,
        }}, '"e2"');
        const afterShift = c.getMemory('tk');
        c.put('tk', {{
          epoch: 'ep2',
          turns: [turn('n1', 1)],
          events: [],
          has_more_turns: false,
        }}, '"e3"');
        const afterEpoch = c.getMemory('tk');
        process.stdout.write(JSON.stringify({{
          mergedIds: merged.turns.map((t) => t.task_id),
          mergedSeqs: merged.events.map((e) => e.seq),
          preserved: afterShift.earlierTurns.map((t) => t.task_id),
          preservedSeqs: afterShift.earlierEvents.map((e) => e.seq),
          afterEpochEarlier: afterEpoch.earlierTurns.length,
        }}));
        """
    )
    assert out == {
        "mergedIds": ["t3", "t4", "t5", "t6"],
        "mergedSeqs": [35, 45, 55],
        "preserved": ["t3"],
        "preservedSeqs": [35],
        "afterEpochEarlier": 0,
    }


def test_history_cache_indexeddb_roundtrip_eviction_and_logout() -> None:
    out = _run_node(
        f"""
        import {{ HistoryCache }} from '{_STATIC}history_cache.js';
        {_FAKE_IDB_JS}
        (async () => {{
          const wait = (ms) => new Promise((r) => setTimeout(r, ms));
          const idb = createFakeIdb();
          const opts = {{ indexedDB: idb, maxIdbEntries: 12 }};
          const c1 = new HistoryCache(opts);
          const aBody = {{ turns: [{{ task_id: 'a1' }}], events: [] }};
          c1.put('web:a', aBody, '"ea"');
          c1.clear();
          await wait(15);
          const c2 = new HistoryCache(opts);
          const resurrected = await c2.get('web:a');
          for (let i = 0; i < 14; i++) {{
            const body = {{
              turns: [{{ task_id: 'k' + i }}], events: [], n: i,
            }};
            c2.put('web:' + i, body, '"e' + i + '"');
            await wait(2);
          }}
          await c2.flush();
          const c3 = new HistoryCache(opts);
          const hit13 = await c3.get('web:13');
          const miss0 = await c3.get('web:0');
          const dbSize = idb.stores.get('nika-studio-cache').size;
          c2.invalidate('web:13');
          await wait(10);
          const c4 = new HistoryCache({{ indexedDB: idb }});
          const afterInvalidate = await c4.get('web:13');
          const broken = new HistoryCache({{
            indexedDB: {{ open() {{ throw new Error('denied'); }} }},
          }});
          broken.put('web:x', {{ turns: [], events: [] }});
          const brokenGet = await broken.get('web:x');
          process.stdout.write(JSON.stringify({{
            resurrected: Boolean(resurrected), hit13: hit13?.data?.n,
            miss0: miss0 === null, dbSize,
            afterInvalidate: afterInvalidate === null,
            brokenMem: Boolean(brokenGet),
          }}));
        }})();
        """
    )
    assert out == {
        "resurrected": False,
        "hit13": 13,
        "miss0": True,
        "dbSize": 12,
        "afterInvalidate": True,
        "brokenMem": True,
    }


def test_thread_session_memory_hit_sse_and_304_revalidation() -> None:
    out = _run_node(
        f"""
        import {{ HistoryCache }} from '{_STATIC}history_cache.js';
        import {{ ThreadSession }} from '{_STATIC}session.js';
        (async () => {{
          const cache = new HistoryCache();
          cache.put('web:a', {{
            epoch: 'ep1', latest_seq: 10,
            turns: [{{ task_id: 't1' }}], events: [{{ seq: 10 }}],
          }}, '"v1"');
          const calls = [];
          const sources = [];
          let resolveFetch;
          const session = new ThreadSession({{
            cache,
            fetchImpl: (url, opt) => {{
              calls.push({{
                url,
                inm: opt.headers?.['If-None-Match'] || '',
                cache: opt.cache,
              }});
              return new Promise((r) => {{ resolveFetch = r; }});
            }},
            eventSourceFactory: (url) => {{
              const s = {{
                url, onopen: null, onmessage: null, onerror: null,
                close() {{}},
              }};
              sources.push(s);
              return s;
            }},
          }});
          const hist = [];
          const p = session.open('web:a', {{
            onHistory: (d, meta) => hist.push({{
              turns: d.turns.length, meta,
            }}),
            onEvent: () => {{}}, onConnState: () => {{}}, onError: () => {{}},
          }});
          const syncPainted = (
            hist.length === 1 && hist[0].meta.fromCache === true
          );
          const immediateSse = (
            sources.length === 1 && sources[0].url.includes('after_seq=10')
          );
          sources[0].onopen?.();
          resolveFetch({{ ok: true, status: 304 }});
          await p;
          session.close();
          process.stdout.write(JSON.stringify({{
            syncPainted, immediateSse, calls, histCount: hist.length,
          }}));
        }})();
        """
    )
    assert out["syncPainted"] is True
    assert out["immediateSse"] is True
    assert out["histCount"] == 1
    assert len(out["calls"]) == 1
    assert out["calls"][0]["inm"] == '"v1"'
    assert out["calls"][0]["cache"] == "no-store"


def test_thread_session_revalidate_200_and_error_keeps_cache() -> None:
    out = _run_node(
        f"""
        import {{ HistoryCache }} from '{_STATIC}history_cache.js';
        import {{ ThreadSession }} from '{_STATIC}session.js';
        (async () => {{
          const cache = new HistoryCache();
          cache.put('web:a', {{
            epoch: 'ep1', latest_seq: 10, turns: [], events: [],
          }}, '"v1"');
          const calls = [];
          const hist = [];
          const errors = [];
          let mode = 'ok';
          const session = new ThreadSession({{
            cache,
            fetchImpl: async (url, opt) => {{
              calls.push(opt.headers?.['If-None-Match'] || '');
              if (mode === '503') return {{ ok: false, status: 503 }};
              if (mode === 'throw') throw new Error('offline');
              return {{
                ok: true, status: 200,
                headers: {{ get: (k) => k === 'etag' ? '"v2"' : null }},
                json: async () => ({{
                  epoch: 'ep1', latest_seq: 12,
                  turns: [{{ task_id: 't2' }}], events: [],
                }}),
              }};
            }},
            eventSourceFactory: (url) => ({{ url, close() {{}} }}),
          }});
          const handlers = {{
            onHistory: (d, meta = {{}}) => hist.push({{
              seq: d.latest_seq, ...meta,
            }}),
            onEvent: () => {{}},
            onConnState: () => {{}},
            onError: (m) => errors.push(m),
          }};
          await session.open('web:a', handlers);
          mode = '503';
          await session.open('web:a', handlers);
          const liveAfter503 = Boolean(session.source);
          mode = 'throw';
          await session.open('web:a', handlers);
          const liveAfterThrow = Boolean(session.source);
          session.close();
          process.stdout.write(JSON.stringify({{
            calls, hist, errors, liveAfter503, liveAfterThrow,
          }}));
        }})();
        """
    )
    assert out["calls"] == ['"v1"', '"v2"', '"v2"']
    assert out["errors"] == []
    assert out["liveAfter503"] is True
    assert out["liveAfterThrow"] is True
    assert out["hist"][0] == {"seq": 10, "fromCache": True}
    assert out["hist"][1]["revalidate"] is True
    assert out["hist"][1]["seq"] == 12
    assert len(out["hist"]) == 4


def test_thread_session_idb_hit_paints_before_network_and_logout() -> None:
    out = _run_node(
        f"""
        import {{ HistoryCache }} from '{_STATIC}history_cache.js';
        import {{ ThreadSession }} from '{_STATIC}session.js';
        (async () => {{
          const backing = new HistoryCache();
          backing.put('web:a', {{
            epoch: 'ep1', latest_seq: 7,
            turns: [{{ task_id: 't7' }}], events: [],
          }}, '"idb"');
          const entry = backing.getMemory('web:a');
          let cleared = 0;
          const idbOnlyCache = {{
            getMemory: () => null,
            get: async () => entry,
            put: () => {{}},
            clear: () => {{ cleared += 1; }},
          }};
          let resolveNet;
          let aborted = false;
          const sources = [];
          const session = new ThreadSession({{
            cache: idbOnlyCache,
            fetchImpl: (url, opt) => new Promise((r, reject) => {{
              resolveNet = r;
              opt.signal.addEventListener('abort', () => {{
                aborted = true;
                const err = new Error('aborted');
                err.name = 'AbortError';
                reject(err);
              }});
            }}),
            eventSourceFactory: (url) => {{
              const s = {{
                url, closed: false, close() {{ this.closed = true; }},
              }};
              sources.push(s);
              return s;
            }},
          }});
          const hist = [];
          const p = session.open('web:a', {{
            onHistory: (d, meta = {{}}) => hist.push({{
              seq: d.latest_seq, ...meta,
            }}),
            onEvent: () => {{}}, onConnState: () => {{}}, onError: () => {{}},
          }});
          await new Promise((r) => setTimeout(r, 5));
          const paintedEarly = (
            hist.length === 1 && hist[0].fromCache === true
          );
          const sseEarly = (
            sources.length === 1 && sources[0].url.includes('after_seq=7')
          );
          resolveNet({{
            ok: true, status: 200,
            json: async () => ({{
              epoch: 'ep1', latest_seq: 7, turns: [], events: [],
            }}),
          }});
          await p;
          const p2 = session.open('web:a', {{
            onHistory: () => {{}}, onEvent: () => {{}},
            onConnState: () => {{}}, onError: () => {{}},
          }});
          session.clearCache();
          await p2;
          process.stdout.write(JSON.stringify({{
            paintedEarly, sseEarly, histCount: hist.length, aborted, cleared,
            closed: sources.every((s) => s.closed),
          }}));
        }})();
        """
    )
    assert out == {
        "paintedEarly": True,
        "sseEarly": True,
        "histCount": 2,
        "aborted": True,
        "cleared": 1,
        "closed": True,
    }


def test_thread_nav_revalidate_paths_and_load_earlier_caching() -> None:
    out = _run_node(
        f"""
        import {{ FeedView }} from '{_STATIC}turns.js';
        import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';
        import {{ ThreadListModel }} from '{_STATIC}sidebar.js';
        (async () => {{
          const feed = makeFeedView(FeedView, {{
            currentThread: () => 'web:a',
          }});
          let resets = 0;
          const origReset = feed.reset.bind(feed);
          feed.reset = (...a) => {{ resets += 1; return origReset(...a); }};
          const applyOpts = [];
          const origApply = feed.applyHistory.bind(feed);
          feed.applyHistory = (t, e, m) => {{
            applyOpts.push({{ n: (t || []).length, ...m }});
            return origApply(t, e, m);
          }};
          const cachePuts = [];
          const session = {{
            lastSeq: 40, epoch: 'ep1', threadKey: 'web:a',
            noteSeq(s) {{
              this.lastSeq = Math.max(this.lastSeq, Number(s) || 0);
            }},
            noteEpoch(ep) {{
              if (ep && this.epoch !== ep) this.lastSeq = 0;
              this.epoch = ep || this.epoch;
            }},
            prependEarlier: (tk, d) => cachePuts.push({{
              tk, n: d.turns.length,
            }}),
          }};
          const mkTurn = (id, prompt, first, last) => ({{
            task_id: id, kind: 'ingress', specialist: 'main', status: 'done',
            prompt, first_seq: first, last_seq: last,
          }});
          let queueCalls = 0;
          const nav = new ThreadNavigator('web:a', {{
            doc: fakeDoc, feed, session, agentBar: null,
            model: new ThreadListModel(),
            sidebar: {{ renderContainer() {{}} }},
            api: async () => ({{
              ok: true,
              json: async () => ({{
                turns: [mkTurn('old0', 'old', 1, 5)],
                events: [], has_more_turns: false,
              }}),
            }}),
            isMobile: () => false,
            onHistory: () => {{ queueCalls += 1; }},
          }});
          const h = nav.sessionHandlers();
          const baseTurns = [10, 20, 30].map(
            (s) => mkTurn('t' + s, 'p' + s, s, s + 5),
          );
          h.onHistory({{
            epoch: 'ep1', latest_seq: 35, turns: baseTurns,
            events: [], has_more_turns: true,
          }}, {{ fromCache: true }});
          await nav.loadEarlier('t10');
          const resetsAfterCache = resets;
          const appliesAfterCache = applyOpts.length;

          // 1) Caught-up: metadata only, zero reset/apply/queueBar.
          session.noteSeq(40);
          h.onHistory({{
            epoch: 'ep1', latest_seq: 40, last_read_seq: 40,
            turns: baseTurns, events: [], has_more_turns: true,
          }}, {{ revalidate: true, hasMoreTurns: false }});
          const caughtUpClean = (
            resets === resetsAfterCache
            && applyOpts.length === appliesAfterCache
            && queueCalls === 1
          );
          const stillHasOld = feed.turns.has('old0');

          // 2) Delta: server ahead of SSE -> applyHistory without reset.
          const newTurn = mkTurn('t50', 'p50', 45, 50);
          h.onHistory({{
            epoch: 'ep1', latest_seq: 50, turns: [...baseTurns, newTurn],
            events: [], has_more_turns: true,
          }}, {{ revalidate: true, hasMoreTurns: false }});
          const opt = applyOpts[applyOpts.length - 1];
          // Delta branch must leave lastSeq at 40 for SSE replay.
          const deltaClean = (
            resets === resetsAfterCache
            && opt.preserveScroll === true
            && opt.historicalOnly === true
            && opt.backfillOpen === true
            && opt.hasMoreTurns === false
            && session.lastSeq === 40
            && feed.turns.has('old0')
          );
          session.noteSeq(50);

          // 3) Epoch change -> full reset + lastSeq reset to new epoch.
          h.onHistory({{
            epoch: 'ep2', latest_seq: 3,
            turns: [mkTurn('n1', 'n', 1, 3)],
            events: [], has_more_turns: false,
          }}, {{ revalidate: true }});
          const epochClean = (
            resets === resetsAfterCache + 1
            && session.lastSeq === 3
            && !feed.turns.has('old0')
            && feed.turns.has('n1')
          );
          process.stdout.write(JSON.stringify({{
            cachePuts, caughtUpClean, stillHasOld, deltaClean, epochClean,
          }}));
        }})();
        """
    )
    assert out == {
        "cachePuts": [{"tk": "web:a", "n": 1}],
        "caughtUpClean": True,
        "stillHasOld": True,
        "deltaClean": True,
        "epochClean": True,
    }


def test_app_show_login_clears_history_cache() -> None:
    src = (web_ui._STATIC_DIR / "app.js").read_text(encoding="utf-8")
    body = (
        src.split("  showLogin() {", 1)[1]
        .split("\n  showApp()", 1)[0]
        .rsplit("  }", 1)[0]
    )
    out = _run_node(
        f"""
        const showLogin = new Function('byId', 'IDS', {json.dumps(body)});
        const calls = [];
        const el = {{
          classList: {{ add() {{}}, remove() {{}} }}, focus() {{}},
        }};
        const ctx = {{
          session: {{
            clearCache() {{ calls.push('clearCache'); }},
            close() {{ calls.push('close'); }},
          }},
          wsDrawer: {{ resetForLogout() {{}} }},
          palette: {{ close() {{}} }}, dashboard: {{ close() {{}} }},
          feed: {{ clearApproval() {{}} }},
          notifications: {{ releaseLock() {{}} }},
          doc: {{ getElementById: () => el }},
        }};
        const ids = {{ loginView: 'login', appView: 'app' }};
        showLogin.call(ctx, (d, id) => d.getElementById(id), ids);
        process.stdout.write(JSON.stringify({{ calls }}));
        """
    )
    assert out == {"calls": ["clearCache"]}


async def test_manifest_rewrites_icon_to_versioned_static(
    tmp_path: Path,
) -> None:
    app, ledger, _auth = _make_app(tmp_path / "manifest.db")
    rev = web_ui.static_asset_rev()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.get("/manifest.webmanifest")
            assert r.status_code == 200
            manifest = r.json()
            icon_url = manifest["icons"][0]["src"]
            assert icon_url == f"/static/_v/{rev}/icon.svg"
            icon = await client.get(icon_url)
            assert icon.status_code == 200
            cc = icon.headers.get("cache-control", "")
            assert cc == "public, max-age=31536000, immutable"
    finally:
        await ledger.close()


def test_revalidate_running_turn_sse_gap_not_dropped() -> None:
    out = _run_node(
        f"""
        import {{ FeedView }} from '{_STATIC}turns.js';
        import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';
        import {{ ThreadListModel }} from '{_STATIC}sidebar.js';
        import {{ ThreadSession }} from '{_STATIC}session.js';
        import {{ HistoryCache }} from '{_STATIC}history_cache.js';
        (async () => {{
          const cache = new HistoryCache();
          const runningTurn = {{
            task_id: 't_run', kind: 'dispatch', specialist: 'coder',
            session_id: 's1', status: 'running', prompt: 'work',
            first_seq: 10, last_seq: 12,
          }};
          cache.put('web:a', {{
            epoch: 'ep1', activity_seq: 12, latest_seq: 12,
            turns: [runningTurn],
            events: [{{
              seq: 10, kind: 'task_started', task_id: 't_run',
              specialist: 'coder', session_id: 's1',
              payload: {{ prompt: 'work' }},
            }}],
          }}, '"v1"');
          const feed = makeFeedView(FeedView, {{
            currentThread: () => 'web:a',
          }});
          const sources = [];
          const session = new ThreadSession({{
            cache,
            fetchImpl: async () => ({{
              ok: true, status: 200,
              headers: {{ get: () => '"v2"' }},
              json: async () => ({{
                epoch: 'ep1', activity_seq: 15, latest_seq: 15,
                turns: [{{ ...runningTurn, status: 'done', last_seq: 15 }}],
                events: [{{
                  seq: 15, kind: 'final', task_id: 't_run',
                  specialist: 'coder', session_id: 's1',
                  payload: {{ text: 'finished!' }},
                }}],
              }}),
            }}),
            eventSourceFactory: (url) => {{
              const s = {{ url, close() {{}} }};
              sources.push(s);
              return s;
            }},
          }});
          const nav = new ThreadNavigator('web:a', {{
            doc: fakeDoc, feed, session, agentBar: null,
            model: new ThreadListModel(),
            sidebar: {{ renderContainer() {{}} }},
            isMobile: () => false,
          }});
          await session.open('web:a', nav.sessionHandlers());
          const seqAfterRevalidate = session.lastSeq;
          const beforeSseTerminal = feed.turns.get('t_run')?.terminal;
          sources[0].onmessage({{
            data: JSON.stringify({{
              seq: 13, kind: 'text_delta', task_id: 't_run',
              specialist: 'coder', session_id: 's1',
              payload: {{ delta: 'finished!' }},
            }}),
          }});
          sources[0].onmessage({{
            data: JSON.stringify({{
              seq: 15, kind: 'final', task_id: 't_run',
              specialist: 'coder', session_id: 's1',
              payload: {{ text: 'finished!' }},
            }}),
          }});
          const view = feed.turns.get('t_run');
          session.close();
          process.stdout.write(JSON.stringify({{
            seqAfterRevalidate,
            beforeSseTerminal: Boolean(beforeSseTerminal),
            afterSseSeq: session.lastSeq,
            terminal: Boolean(view?.terminal),
            body: view?.body?.innerHTML || '',
          }}));
        }})();
        """
    )
    assert out["seqAfterRevalidate"] == 12
    # Unified replay watermark backfills final@15 from the fresh snapshot
    # immediately; the subsequent SSE replay of seq 13/15 is deduped by the
    # view watermark so the settled body is not duplicated.
    assert out["beforeSseTerminal"] is True
    assert out["afterSseSeq"] == 15
    assert out["terminal"] is True
    assert out["body"].count("finished!") == 1


def test_revalidate_stale_agent_snapshot_does_not_clobber_live_sse() -> None:
    out = _run_node(
        f"""
        import {{ AgentBar }} from '{_STATIC}agent_bar.js';
        import {{ FeedView }} from '{_STATIC}turns.js';
        import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';
        import {{ ThreadListModel }} from '{_STATIC}sidebar.js';
        (async () => {{
          const feed = makeFeedView(FeedView, {{
            currentThread: () => 'web:a',
          }});
          const bar = new AgentBar(fakeDoc, new FakeEl(), {{
            onFocus() {{}},
          }});
          const session = {{
            lastSeq: 10, epoch: 'ep1', threadKey: 'web:a',
            noteSeq(s) {{
              this.lastSeq = Math.max(this.lastSeq, Number(s) || 0);
            }},
          }};
          const nav = new ThreadNavigator('web:a', {{
            doc: fakeDoc, feed, session, agentBar: bar,
            model: new ThreadListModel(),
            sidebar: {{ renderContainer() {{}} }},
            api: async () => ({{ ok: false, status: 503 }}),
            isMobile: () => false,
          }});
          const h = nav.sessionHandlers();
          h.onHistory({{
            epoch: 'ep1', activity_seq: 10, latest_seq: 10,
            turns: [], events: [], agents: [],
          }}, {{ fromCache: true }});
          // Live SSE puts coder into need_decision (waiting) at seq 20.
          session.noteSeq(20);
          h.onEvent({{
            seq: 20, kind: 'need_decision', task_id: 't_dec',
            specialist: 'coder', session_id: 's_c',
            payload: {{ approval_id: 'ap1', text: 'ok?' }},
          }});
          const liveStatus = bar.agents.get('coder');
          // Revalidate snapshot is at histSeq=10 (< liveSeq=20), stale idle.
          h.onHistory({{
            epoch: 'ep1', activity_seq: 10, latest_seq: 10,
            turns: [], events: [],
            agents: [{{
              specialist: 'coder', status: 'idle', session_id: 's_c',
            }}],
          }}, {{ revalidate: true }});
          const afterStaleRevalidate = bar.agents.get('coder');
          // Conversely, a strictly newer snapshot (histSeq=25 > liveSeq=20)
          // must apply settled status.
          h.onHistory({{
            epoch: 'ep1', activity_seq: 25, latest_seq: 25,
            turns: [], events: [],
            agents: [{{
              specialist: 'coder', status: 'done', task_id: 't_dec',
              session_id: 's_c',
            }}],
          }}, {{ revalidate: true }});
          const afterNewerRevalidate = bar.agents.get('coder');
          process.stdout.write(JSON.stringify({{
            liveStatus, afterStaleRevalidate, afterNewerRevalidate,
          }}));
        }})();
        """
    )
    assert out["liveStatus"] == "waiting"
    assert out["afterStaleRevalidate"] == "waiting"
    assert out["afterNewerRevalidate"] == "done"


def test_revalidate_epoch_change_reconnects_sse_at_new_seq() -> None:
    out = _run_node(
        f"""
        import {{ ThreadSession }} from '{_STATIC}session.js';
        import {{ HistoryCache }} from '{_STATIC}history_cache.js';
        (async () => {{
          const cache = new HistoryCache();
          cache.put('web:a', {{
            epoch: 'ep1', latest_seq: 100, turns: [], events: [],
          }}, '"e1"');
          const sources = [];
          const session = new ThreadSession({{
            cache,
            fetchImpl: async () => ({{
              ok: true, status: 200,
              headers: {{ get: () => '"e2"' }},
              json: async () => ({{
                epoch: 'ep2', latest_seq: 4,
                turns: [], events: [{{ seq: 4 }}],
              }}),
            }}),
            eventSourceFactory: (url) => {{
              const s = {{
                url, closed: false, close() {{ this.closed = true; }},
              }};
              sources.push(s);
              return s;
            }},
          }});
          const gens = [];
          await session.open('web:a', {{
            onHistory: (d, meta = {{}}) => {{
              if (meta.revalidate) {{
                session.noteEpoch(d.epoch);
                session.noteSeq(d.latest_seq);
              }}
              gens.push(session.generation);
            }},
            onEvent: () => {{}}, onConnState: () => {{}}, onError: () => {{}},
          }});
          const genAfter = session.generation;
          session.close();
          process.stdout.write(JSON.stringify({{
            oldClosed: sources[0].closed,
            count: sources.length,
            newUrl: sources[1]?.url || '',
            lastSeq: session.lastSeq,
            epoch: session.epoch,
            sameGen: gens[0] === genAfter,
          }}));
        }})();
        """
    )
    assert out["oldClosed"] is True
    assert out["count"] == 2
    assert "after_seq=4" in out["newUrl"]
    assert out["lastSeq"] == 4
    assert out["epoch"] == "ep2"
    assert out["sameGen"] is True


def test_f5_localstorage_etag_304_and_idb_miss_retry() -> None:
    out = _run_node(
        f"""
        import {{ HistoryCache }} from '{_STATIC}history_cache.js';
        import {{ ThreadSession }} from '{_STATIC}session.js';
        {_FAKE_IDB_JS}
        function fakeStorage() {{
          const m = new Map();
          return {{
            m,
            getItem: (k) => m.has(k) ? m.get(k) : null,
            setItem: (k, v) => m.set(k, String(v)),
            removeItem: (k) => m.delete(k),
          }};
        }}
        (async () => {{
          const wait = (ms) => new Promise((r) => setTimeout(r, ms));
          const idb = createFakeIdb();
          const storage = fakeStorage();
          const snap = {{
            epoch: 'ep1', latest_seq: 9,
            turns: [{{ task_id: 't9' }}], events: [],
          }};
          const c1 = new HistoryCache({{ indexedDB: idb, storage }});
          for (let i = 0; i < 18; i++) {{
            c1.put('web:' + i, {{ turns: [], events: [] }}, '"e' + i + '"');
          }}
          const lruBound = Object.keys(
            JSON.parse(storage.getItem('nika-history-etags')),
          ).length;
          c1.put('web:warm', snap, '"warm-etag"');
          await c1.flush();

          // Fresh cache instance = F5 warm reload (empty memory, IDB + LS hit).
          const c2 = new HistoryCache({{ indexedDB: idb, storage }});
          const fetches = [];
          const hist = [];
          const s2 = new ThreadSession({{
            cache: c2,
            fetchImpl: async (url, opt) => {{
              fetches.push(opt.headers?.['If-None-Match'] || '');
              return {{ ok: false, status: 304 }};
            }},
            eventSourceFactory: (url) => ({{ url, close() {{}} }}),
          }});
          await s2.open('web:warm', {{
            onHistory: (d, meta = {{}}) => hist.push({{
              seq: d.latest_seq, ...meta,
            }}),
            onEvent: () => {{}}, onConnState: () => {{}}, onError: () => {{}},
          }});
          const warmSse = s2.source?.url || '';
          s2.close();

          // 304 when IDB was wiped -> retry once without If-None-Match.
          const emptyIdb = createFakeIdb();
          storage.setItem(
            'nika-history-etags', JSON.stringify({{ 'web:gone': '"stale"' }}),
          );
          const c3 = new HistoryCache({{ indexedDB: emptyIdb, storage }});
          const goneCalls = [];
          let goneJsonReads = 0;
          const s3 = new ThreadSession({{
            cache: c3,
            fetchImpl: async (url, opt) => {{
              const inm = opt.headers?.['If-None-Match'] || '';
              goneCalls.push(inm);
              if (inm) return {{ ok: false, status: 304 }};
              return {{
                ok: true, status: 200,
                headers: {{ get: () => '"fresh"' }},
                json: async () => {{
                  goneJsonReads += 1;
                  return {{
                    epoch: 'ep1', latest_seq: 2, turns: [], events: [],
                  }};
                }},
              }};
            }},
            eventSourceFactory: (url) => ({{ url, close() {{}} }}),
          }});
          const goneHist = [];
          await s3.open('web:gone', {{
            onHistory: (d, meta = {{}}) => goneHist.push(meta),
            onEvent: () => {{}}, onConnState: () => {{}}, onError: () => {{}},
          }});
          s3.close();

          c2.invalidate('web:warm');
          const afterInv = c2.getEtag('web:warm');
          c1.clear();
          const afterClear = storage.getItem('nika-history-etags');
          const throwing = new HistoryCache({{
            storage: {{
              getItem() {{ throw new Error('SecurityError'); }},
              setItem() {{ throw new Error('QuotaExceeded'); }},
            }},
          }});
          throwing.put('web:x', {{ turns: [], events: [] }}, '"x"');
          const throwingEtag = throwing.getEtag('web:x');

          process.stdout.write(JSON.stringify({{
            lruBound, fetches, histCount: hist.length,
            warmFromCache: hist[0]?.fromCache === true,
            warmSse, goneCalls, goneHistCount: goneHist.length,
            goneJsonReads, afterInv, afterClear, throwingEtag,
          }}));
        }})();
        """
    )
    assert out["lruBound"] == 16
    assert out["fetches"] == ['"warm-etag"']
    assert out["histCount"] == 1
    assert out["warmFromCache"] is True
    assert "after_seq=9" in out["warmSse"]
    assert out["goneCalls"] == ['"stale"', ""]
    assert out["goneHistCount"] == 1
    assert out["goneJsonReads"] == 1
    assert out["afterInv"] == ""
    assert out["afterClear"] is None
    assert out["throwingEtag"] == ""


async def test_static_head_q0_and_inplace_edit_falls_back_to_no_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dst = tmp_path / "static"
    shutil.copytree(web_ui._STATIC_DIR, dst)
    monkeypatch.setattr(web_ui, "_STATIC_DIR", dst)
    web_ui._static_manifest.cache_clear()
    web_ui.render_index_html.cache_clear()
    web_ui.render_manifest.cache_clear()
    web_ui.load_web_asset.cache_clear()
    app, ledger, _ = _make_app(tmp_path / "static_edge.db")
    try:
        rev = web_ui.static_asset_rev()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            head = await client.head(
                f"/static/_v/{rev}/app.js",
                headers={"Accept-Encoding": "gzip"},
            )
            assert head.status_code == 200
            assert head.headers.get("content-encoding") == "gzip"
            assert head.content == b""

            q0 = await client.get(
                f"/static/_v/{rev}/app.js",
                headers={"Accept-Encoding": "gzip;q=0, br"},
            )
            assert q0.headers.get("content-encoding") in (None, "identity")
            assert len(q0.content) > 10000

            upper = await client.get(
                f"/static/_v/{rev}/app.js",
                headers={"Accept-Encoding": "GZIP"},
            )
            assert upper.headers.get("content-encoding") == "gzip"

            target = dst / "app.js"
            st = target.stat()
            target.write_bytes(
                target.read_bytes() + b"\n// hot edit without restart\n"
            )
            edited = await client.get(
                f"/static/_v/{rev}/app.js",
                headers={"Accept-Encoding": "gzip"},
            )
            assert edited.status_code == 200
            assert edited.headers.get("cache-control") == "no-cache"
            assert st.st_size != target.stat().st_size
    finally:
        await ledger.close()
        web_ui._static_manifest.cache_clear()
        web_ui.render_index_html.cache_clear()
        web_ui.render_manifest.cache_clear()
        web_ui.load_web_asset.cache_clear()


def test_deleted_thread_invalidates_cache_and_epoch_after_live_resets() -> None:
    out = _run_node(
        f"""
        import {{ ThreadSession }} from '{_STATIC}session.js';
        import {{ ThreadNavigator }} from '{_STATIC}/../thread_nav.js';
        """
        if False
        else f"""
        import {{ ThreadSession }} from '{_STATIC}session.js';
        import {{ HistoryCache }} from '{_STATIC}history_cache.js';
        (async () => {{
          const cache = new HistoryCache({{ indexedDB: null }});
          cache.put('web:del', {{
            epoch: 'e1', latest_seq: 5, turns: [], events: [],
          }}, '"e1"');
          const calls = [];
          const sess = new ThreadSession({{
            cache,
            fetchImpl: async () => ({{ ok: false, status: 404 }}),
            eventSourceFactory: () => ({{ close() {{}} }}),
          }});
          const events = [];
          await sess.open('web:del', {{
            onHistory: (_d, m = {{}}) => events.push(m),
            onEvent: () => {{}}, onConnState: () => {{}}, onError: () => {{}},
          }});
          calls.push(cache.getMemory('web:del') === null, sess.source === null);

          // Revalidate on cached entry with empty prevEpoch must resubscribe.
          const cache2 = new HistoryCache({{ indexedDB: null }});
          cache2.put('web:ep', {{
            latest_seq: 50, turns: [], events: [],
          }}, '"old"');
          const sources = [];
          const sess2 = new ThreadSession({{
            cache: cache2,
            fetchImpl: async () => ({{
              ok: true, status: 200,
              headers: {{ get: () => '"new"' }},
              json: async () => ({{
                epoch: 'e2', latest_seq: 3, turns: [], events: [],
              }}),
            }}),
            eventSourceFactory: (url) => {{
              const s = {{
                url, closed: false,
                close() {{ this.closed = true; }},
              }};
              sources.push(s);
              return s;
            }},
          }});
          await sess2.open('web:ep', {{
            onHistory: () => {{}}, onEvent: () => {{}},
            onConnState: () => {{}}, onError: () => {{}},
          }});
          process.stdout.write(JSON.stringify({{
            calls, events,
            firstClosed: sources[0].closed,
            secondUrl: sources[1]?.url || '',
          }}));
        }})();
        """
    )
    assert out["calls"] == [True, True]
    assert out["events"][0].get("fromCache") is True
    assert out["events"][1] == {"missing": True, "status": 404}
    assert out["firstClosed"] is True
    assert "after_seq=3" in out["secondUrl"]


def test_review_r2_idb_get_no_resurrect_after_clear_or_invalidate() -> None:
    out = _run_node(
        f"""
        import {{ HistoryCache }} from '{_STATIC}history_cache.js';
        (async () => {{
          const makeSlowIdb = () => {{
            const store = new Map();
            return {{
              store,
              open() {{
                const req = {{ result: null, onsuccess: null }};
                queueMicrotask(() => {{
                  req.result = {{
                    objectStoreNames: {{ contains: () => true }},
                    transaction: () => {{
                      const tx = {{
                        oncomplete: null, onabort: null, onerror: null,
                      }};
                      const done = () => queueMicrotask(
                        () => tx.oncomplete?.(),
                      );
                      tx.objectStore = () => ({{
                        get: (k) => {{
                          const r = {{ result: null, onsuccess: null }};
                          const snap = store.get(k);
                          setTimeout(() => {{
                            r.result = snap;
                            r.onsuccess?.();
                          }}, 20);
                          return r;
                        }},
                        put: (v) => {{ store.set(v.threadKey, v); done(); }},
                        delete: (k) => {{ store.delete(k); done(); }},
                        clear: () => {{ store.clear(); done(); }},
                        count: () => {{
                          const r = {{ result: store.size, onsuccess: null }};
                          queueMicrotask(() => {{ r.onsuccess?.(); done(); }});
                          return r;
                        }},
                      }});
                      return tx;
                    }},
                    close() {{}},
                  }};
                  req.onsuccess?.();
                }});
                return req;
              }},
            }};
          }};
          const wait = (ms) => new Promise((r) => setTimeout(r, ms));
          const idb1 = makeSlowIdb();
          idb1.store.set('web:a', {{
            threadKey: 'web:a', etag: '"e1"', cachedAt: 1,
            data: {{ turns: [{{ task_id: 't1' }}], events: [] }},
          }});
          const c1 = new HistoryCache({{ indexedDB: idb1 }});
          const p1 = c1.get('web:a');
          await wait(5);
          c1.clear();
          const r1 = await p1;
          const resurrectClear = Boolean(c1.getMemory('web:a'));

          const idb2 = makeSlowIdb();
          idb2.store.set('web:b', {{
            threadKey: 'web:b', etag: '"e2"', cachedAt: 1,
            data: {{ turns: [{{ task_id: 't2' }}], events: [] }},
          }});
          const c2 = new HistoryCache({{ indexedDB: idb2 }});
          const p2 = c2.get('web:b');
          await wait(5);
          c2.invalidate('web:b');
          const r2 = await p2;
          const resurrectInv = Boolean(c2.getMemory('web:b'));
          process.stdout.write(JSON.stringify({{
            r1Null: r1 === null, resurrectClear,
            r2Null: r2 === null, resurrectInv,
          }}));
        }})();
        """
    )
    assert out == {
        "r1Null": True,
        "resurrectClear": False,
        "r2Null": True,
        "resurrectInv": False,
    }


def test_review_r2_catchup_settles_on_503_and_ignores_stale_idb_etag() -> None:
    out = _run_node(
        f"""
        import {{ ThreadSession }} from '{_STATIC}session.js';
        (async () => {{
          const mkCache = (etag, idbEtag) => ({{
            getMemory: () => null,
            getEtag: () => etag,
            get: async () => idbEtag ? {{
              threadKey: 'web:x', etag: idbEtag, cachedAt: 1,
              data: {{ epoch: 'ep1', latest_seq: 4, turns: [], events: [] }},
              earlierTurns: [], earlierEvents: [], hasMoreTurns: false,
            }} : null,
            put() {{}}, invalidate() {{}}, clear() {{}},
          }});
          let settled503 = 0;
          const calls503 = [];
          const s1 = new ThreadSession({{
            cache: mkCache('"e1"', '"e1"'),
            fetchImpl: async (u, o) => {{
              calls503.push(o.headers?.['If-None-Match'] || '');
              return {{ ok: false, status: 503 }};
            }},
            eventSourceFactory: () => ({{ close() {{}} }}),
          }});
          await s1.open('web:x', {{
            onHistory: () => {{}}, onEvent: () => {{}}, onConnState: () => {{}},
            onError: () => {{}},
            onRevalidateSettled: () => {{ settled503 += 1; }},
          }});
          s1.close();

          const callsStale = [];
          let histStale = [];
          const s2 = new ThreadSession({{
            cache: mkCache('"new"', '"old"'),
            fetchImpl: async (u, o) => {{
              const inm = o.headers?.['If-None-Match'] || '';
              callsStale.push(inm);
              if (inm) return {{ ok: false, status: 304 }};
              return {{
                ok: true, status: 200,
                headers: {{ get: () => '"new"' }},
                json: async () => ({{
                  epoch: 'ep1', latest_seq: 9, turns: [], events: [],
                }}),
              }};
            }},
            eventSourceFactory: () => ({{ close() {{}} }}),
          }});
          await s2.open('web:x', {{
            onHistory: (d, m = {{}}) => histStale.push(d?.latest_seq),
            onEvent: () => {{}}, onConnState: () => {{}}, onError: () => {{}},
          }});
          s2.close();
          process.stdout.write(JSON.stringify({{
            settled503, calls503, callsStale, histStale,
          }}));
        }})();
        """
    )
    assert out["settled503"] == 1
    assert out["calls503"] == ['"e1"']
    assert out["callsStale"] == ['"new"', ""]
    assert out["histStale"][-1] == 9


async def test_review_r2_static_vary_etag_wildcard_q0_and_head(
    tmp_path: Path,
) -> None:
    app, ledger, _ = _make_app(tmp_path / "r2.db")
    try:
        rev = web_ui.static_asset_rev()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            g = await client.get(
                f"/static/_v/{rev}/app.js",
                headers={"Accept-Encoding": "gzip"},
            )
            assert g.headers.get("content-encoding") == "gzip"
            etag_g = g.headers["etag"]
            plain = await client.get(
                f"/static/_v/{rev}/app.js",
                headers={"Accept-Encoding": "identity"},
            )
            etag_p = plain.headers["etag"]
            assert etag_g != etag_p
            assert "accept-encoding" in plain.headers.get("vary", "").lower()
            g304 = await client.get(
                f"/static/_v/{rev}/app.js",
                headers={"Accept-Encoding": "gzip", "If-None-Match": etag_g},
            )
            assert g304.status_code == 304
            assert "accept-encoding" in g304.headers.get("vary", "").lower()

            wildcard_q0 = await client.get(
                f"/static/_v/{rev}/app.js",
                headers={"Accept-Encoding": "*;q=1, gzip;q=0"},
            )
            assert wildcard_q0.headers.get("content-encoding") != "gzip"

            head = await client.head(
                f"/static/_v/{rev}/app.js",
                headers={"Accept-Encoding": "gzip"},
            )
            assert head.headers.get("content-encoding") == "gzip"
            assert head.content == b""

            root_q0 = await client.get(
                "/", headers={"Accept-Encoding": "gzip;q=0"}
            )
            assert root_q0.headers.get("content-encoding") != "gzip"
            assert "accept-encoding" in root_q0.headers.get("vary", "").lower()
    finally:
        await ledger.close()


def test_review_r2_oversized_put_drops_etag_and_catchup_no_pill() -> None:
    out = _run_node(
        f"""
        import {{ HistoryCache }} from '{_STATIC}history_cache.js';
        import {{ SmartScrollController }} from '{_STATIC}smart_scroll.js';
        (async () => {{
          const storageMap = new Map();
          const storage = {{
            getItem: (k) => storageMap.get(k) ?? null,
            setItem: (k, v) => storageMap.set(k, String(v)),
            removeItem: (k) => storageMap.delete(k),
          }};
          const c = new HistoryCache({{
            indexedDB: null, storage, maxIdbItemBytes: 200,
          }});
          c.put('web:big', {{
            turns: [{{ task_id: 't1', pad: 'x'.repeat(200) }}], events: [],
          }}, '"big"');
          const bigEtag = c.getEtag('web:big');
          const bigMem = Boolean(c.getMemory('web:big'));

          // SmartScrollController catch-up hold: no spurious pill, loadEarlier
          // cancel prevents finishCacheCatchUp from yanking scrollTop.
          const listeners = {{}};
          const pill = {{ className: '', addEventListener() {{}} }};
          const parent = {{ appendChild() {{}} }};
          const feedEl = {{
            clientHeight: 400, scrollHeight: 3000, scrollTop: 2600,
            parentNode: parent,
            addEventListener: (ev, fn) => {{ listeners[ev] = fn; }},
            getBoundingClientRect: () => ({{ top: 0, bottom: 400 }}),
          }};
          const doc = {{
            createElement: () => pill,
            addEventListener() {{}}, defaultView: null,
          }};
          const scroller = new SmartScrollController(doc, feedEl);
          scroller.scrollToBottom();
          const pinnedBefore = scroller.pinned;
          scroller.beginCatchUpHold();
          const pillDuringHold = scroller.state.pillVisible;
          const pinnedDuringHold = scroller.pinned;
          // Simulate finish when still at bottom with no new content:
          scroller.applyAction({{ type: 'pin' }});
          const rePinned = scroller.pinned;
          process.stdout.write(JSON.stringify({{
            bigEtag, bigMem, pinnedBefore, pillDuringHold,
            pinnedDuringHold, rePinned,
          }}));
        }})();
        """
    )
    assert out == {
        "bigEtag": "",
        "bigMem": True,
        "pinnedBefore": True,
        "pillDuringHold": False,
        "pinnedDuringHold": False,
        "rePinned": True,
    }


def test_cached_history_clears_initial_loading_state() -> None:
    out = _run_node(
        f"""
        import {{ HistoryCache }} from '{_STATIC}history_cache.js';
        import {{ ThreadSession }} from '{_STATIC}session.js';
        (async () => {{
          const cache = new HistoryCache({{ indexedDB: null }});
          cache.put('web:a', {{
            epoch: 'ep1', latest_seq: 10,
            turns: [], events: [],
          }}, '"v1"');
          const loading = [];
          const session = new ThreadSession({{
            cache,
            fetchImpl: async () => new Promise(() => {{}}),
            eventSourceFactory: () => ({{ close() {{}} }}),
          }});
          session.open('web:a', {{
            onHistory: () => {{}}, onEvent: () => {{}}, onConnState: () => {{}},
            onError: () => {{}},
            onLoadingChange: (active) => loading.push(active),
          }});
          await new Promise((r) => setTimeout(r, 0));
          const beforeClose = [...loading];
          session.close();
          process.stdout.write(JSON.stringify({{ loading: beforeClose }}));
        }})();
        """
    )
    assert out["loading"] == [True, False]


def test_revalidate_after_sse_catchup_finishes_catchup_hold() -> None:
    out = _run_node(
        f"""
        import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';
        (async () => {{
          let finished = 0;
          const feed = {{
            domReady: true,
            pendingCacheCatchUp: true,
            catchUpTargetSeq: 0,
            historyMeta: {{ lastReadSeq: 5 }},
            activeTasks: new Map(),
            finishCacheCatchUp() {{
              finished += 1;
              this.pendingCacheCatchUp = false;
            }},
            hooks: {{ onHistoryRendered: () => {{}} }},
            setConnectionNotice: () => {{}},
          }};
          globalThis.history ??= {{ replaceState() {{}} }};
          const session = {{
            lastSeq: 20, epoch: 'ep1', threadKey: '', noteSeq() {{}}, close() {{}},
            open(tk, h) {{ this.threadKey = tk; this.handlers = h; return Promise.resolve(); }},
          }};
          feed.reset = () => {{}};
          feed.turns = new Map();
          feed.setConnectionNotice = () => {{}};
          const nav = new ThreadNavigator('web:init', {{
            doc: fakeDoc, feed, session,
            composer: {{ activateThread() {{}}, drafts: {{ saved: new Map(), failed: new Map() }} }},
            agentBar: {{ threadKey: 'web:a', focus: 'main', reset() {{}} }},
            model: {{ byKey: new Map(), select: () => {{}}, titleFor: () => 'web:a' }},
            sidebar: {{ renderContainer() {{}} }},
            renderLists: () => {{}},
          }});
          await nav.open('web:a');
          const handlers = session.handlers;
          handlers.onHistory({{
            epoch: 'ep1', latest_seq: 20, activity_seq: 20,
            last_read_seq: 5, turns: [], events: [],
          }}, {{ revalidate: true }});
          process.stdout.write(JSON.stringify({{
            finished, pending: feed.pendingCacheCatchUp,
          }}));
        }})();
        """
    )
    assert out == {"finished": 1, "pending": False}


def test_unread_does_not_autoread_during_cache_catchup_hold() -> None:
    out = _run_node(
        f"""
        import {{ UnreadController }} from '{_STATIC}unread.js';
        (async () => {{
          const readPosts = [];
          const win = {{
            localStorage: {{ getItem: () => null, setItem() {{}} }},
            addEventListener() {{}},
            requestAnimationFrame: (fn) => {{ fn(); return 1; }},
          }};
          const doc = {{
            visibilityState: 'visible',
            hasFocus: () => true,
            addEventListener() {{}},
            createElement: (t) => fakeDoc.createElement(t),
          }};
          const unread = new UnreadController({{
            doc, win,
            apiFetch: async (url, opt) => {{ readPosts.push({{ url, body: opt?.body }}); return {{ ok: true }}; }},
            getCurrentThread: () => 'web:a',
          }});
          unread.ensureElements();
          const view = {{ lastSeq: 50, firstSeq: 50 }};
          const turnEl = fakeDoc.createElement('article');
          turnEl.className = 'turn';
          turnEl.dataset.taskId = 't_new';
          const inner = fakeDoc.createElement('div');
          inner.appendChild(turnEl);
          const feedEl = fakeDoc.createElement('div');
          feedEl.scrollHeight = 300;
          feedEl.clientHeight = 800;
          feedEl.scrollTop = 0;
          const feed = {{
            inner, feedEl, turns: new Map([['t_new', view]]), sysLines: [],
            scroller: {{ pinned: false }},
            pendingCacheCatchUp: true,
            isTurnVisible: () => true,
          }};
          unread.threads.set('web:a', {{ readSeq: 10, hasMoreTurns: false }});
          const autoReadDuringHold = unread.maybeAutoRead(feed);
          const floorDuringHold = unread.getFloor('web:a');
          process.stdout.write(JSON.stringify({{ autoReadDuringHold, floorDuringHold }}));
        }})();
        """
    )
    assert out == {"autoReadDuringHold": False, "floorDuringHold": 0}


async def test_history_etag_changes_when_db_epoch_changes(
    tmp_path: Path,
) -> None:
    app, ledger, _auth = _make_app(tmp_path / "ep1.db")
    deps = next(
        r.endpoint.__self__._deps
        for r in app.routes
        if hasattr(getattr(r, "endpoint", None), "__self__")
        and hasattr(r.endpoint.__self__, "_deps")
    )
    await ledger.accept_ingress(
        IngressEnvelope(
            "ev-ep-1",
            "web",
            "web:ep_chat",
            "hello",
            ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            r1 = await client.get("/api/threads/web:ep_chat/history")
            assert r1.status_code == 200
            etag1 = r1.headers["etag"]
            r304 = await client.get(
                "/api/threads/web:ep_chat/history",
                headers={"If-None-Match": etag1},
            )
            assert r304.status_code == 304
            # Simulate daemon restart / DB swap: new NikaLedger on the same file
            # gets a fresh DB epoch while latest_seq and updated_at are unchanged.
            ledger2 = NikaLedger(tmp_path / "ep1.db")
            assert ledger2.get_db_epoch() != ledger.get_db_epoch()
            object.__setattr__(deps, "ledger", ledger2)
            try:
                r2 = await client.get(
                    "/api/threads/web:ep_chat/history",
                    headers={"If-None-Match": etag1},
                )
                assert r2.status_code == 200
                assert r2.headers["etag"] != etag1
            finally:
                await ledger2.close()
    finally:
        await ledger.close()


async def test_static_range_not_gzipped_and_304_keeps_gzip_etag_variant(
    tmp_path: Path,
) -> None:
    app, ledger, _auth = _make_app(tmp_path / "range.db")
    rev = web_ui.static_asset_rev()
    raw_turns = (web_ui._STATIC_DIR / "turns.js").read_bytes()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r_full = await client.get(
                f"/static/_v/{rev}/turns.js",
                headers={"Accept-Encoding": "gzip"},
            )
            assert r_full.status_code == 200
            etag_gzip = r_full.headers["etag"]
            assert etag_gzip.endswith('-gzip"')
            r_304 = await client.get(
                f"/static/_v/{rev}/turns.js",
                headers={
                    "Accept-Encoding": "gzip",
                    "If-None-Match": etag_gzip,
                },
            )
            assert r_304.status_code == 304
            assert r_304.headers.get("etag") == etag_gzip

            r_range = await client.get(
                "/static/turns.js",
                headers={"Range": "bytes=0-999", "Accept-Encoding": "gzip"},
            )
            assert r_range.status_code == 206
            assert r_range.headers.get("content-encoding") is None
            assert "content-range" in r_range.headers
            assert r_range.content == raw_turns[:1000]
    finally:
        await ledger.close()


def test_inplace_static_edit_refreshes_asset_rev_and_index_without_cache_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dst = tmp_path / "static"
    shutil.copytree(web_ui._STATIC_DIR, dst)
    monkeypatch.setattr(web_ui, "_STATIC_DIR", dst)
    web_ui.static_asset_rev.cache_clear()
    web_ui.render_index_html.cache_clear()
    web_ui.render_manifest.cache_clear()
    web_ui.load_web_asset.cache_clear()
    try:
        rev_before = web_ui.static_asset_rev()
        html_before = web_ui.render_index_html()
        assert f"/static/_v/{rev_before}/" in html_before
        target = dst / "turns.js"
        target.write_bytes(target.read_bytes() + b"\n// inplace edit\n")
        rev_after = web_ui.static_asset_rev()
        html_after = web_ui.render_index_html()
        assert rev_after != rev_before
        assert f"/static/_v/{rev_after}/" in html_after
    finally:
        web_ui.static_asset_rev.cache_clear()
        web_ui.render_index_html.cache_clear()
        web_ui.render_manifest.cache_clear()
        web_ui.load_web_asset.cache_clear()


def test_history_cache_avoids_full_stringify_and_debounces_idb_persist() -> (
    None
):
    out = _run_node(
        f"""
        import {{ HistoryCache }} from '{_STATIC}history_cache.js';
        {_FAKE_IDB_JS}
        (async () => {{
          const listeners = {{}};
          globalThis.addEventListener = (ev, fn) => {{ listeners[ev] = fn; }};
          const idb = createFakeIdb();
          const c = new HistoryCache({{ indexedDB: idb }});
          let txCount = 0;
          const origTx = c._runTransaction.bind(c);
          c._runTransaction = (db, work) => {{ txCount++; return origTx(db, work); }};
          const origStringify = JSON.stringify;
          let fullEntryStringifies = 0;
          JSON.stringify = function (val, ...rest) {{
            if (val && typeof val === 'object' && Array.isArray(val.earlierTurns) && val.threadKey) {{
              fullEntryStringifies++;
            }}
            return origStringify.call(this, val, ...rest);
          }};
          const bigTurns = Array.from({{ length: 40 }}, (_, i) => ({{
            task_id: 't' + i, first_seq: i * 10, last_seq: i * 10 + 5,
            prompt: 'p'.repeat(200),
          }}));
          c.put('web:perf', {{ epoch: 'e1', turns: bigTurns.slice(30), events: [] }}, '"e1"');
          for (let page = 3; page >= 1; page--) {{
            c.prependEarlier('web:perf', {{
              turns: bigTurns.slice((page - 1) * 10, page * 10), events: [],
            }});
          }}
          const txImmediate = txCount;
          const hasPagehide = typeof listeners.pagehide === 'function';
          listeners.pagehide?.();
          await new Promise((r) => setTimeout(r, 30));
          const txAfterFlush = txCount;
          JSON.stringify = origStringify;
          const back = await new HistoryCache({{ indexedDB: idb }}).get('web:perf');
          process.stdout.write(JSON.stringify({{
            fullEntryStringifies, txImmediate, txAfterFlush, hasPagehide,
            earlierCount: back?.earlierTurns?.length ?? -1,
          }}));
        }})();
        """
    )
    assert out["fullEntryStringifies"] == 0, out
    assert out["txImmediate"] == 0, out
    assert out["txAfterFlush"] == 1, out
    assert out["hasPagehide"] is True, out
    assert out["earlierCount"] == 30, out


def test_sse_merged_delta_run_includes_first_seq_for_overlap_trimming() -> None:
    from dataclasses import replace

    from nika.contracts import OutputEvent
    from nika.web.http_sse import _merge_delta_run

    ev14 = OutputEvent(
        seq=14,
        thread_key="web:a",
        task_id="t1",
        session_id="s1",
        specialist="main",
        kind="text_delta",
        payload={"step": 1, "delta": "Hi "},
        created_at="2026-05-06T00:00:00+00:00",
    )
    ev15 = replace(ev14, seq=15, payload={"step": 1, "delta": "world"})
    merged = _merge_delta_run([ev14, ev15])
    assert merged.seq == 15
    assert merged.payload["delta"] == "Hi world"
    assert merged.payload.get("first_seq") == 14, dict(merged.payload)


def test_review_r3_state_sync_system_lines_deduped_across_history_and_sse() -> (
    None
):
    out = _run_node(
        f"""
        import {{ FeedView }} from '{_STATIC}turns.js';
        (async () => {{
          const feed = makeFeedView(FeedView, {{ currentThread: () => 'web:a' }});
          const mkSync = (seq, taskId, state, extra = {{}}) => ({{
            seq, kind: 'state_sync', task_id: taskId, specialist: 'main',
            session_id: 's1',
            payload: {{ state, ...extra }},
          }});
          const turn = {{
            task_id: 't1', kind: 'ingress', specialist: 'main',
            session_id: 's1', status: 'done', prompt: 'q',
            first_seq: 18, last_seq: 21,
          }};
          const evStop = mkSync(20, 't1', 'stopped');
          const evThreadNotice = mkSync(21, '', 'notice', {{ text: 'watch: heartbeat ok' }});
          // 1) /history revalidation replays events already in the snapshot.
          feed.applyHistory([turn], [
            mkSync(18, 't1', 'task_started', {{ prompt: 'q' }}),
            evStop,
            evThreadNotice,
          ], {{ historicalOnly: true, backfillOpen: true }});
          // 2) SSE reconnect replays overlapping seq 20..21 plus new seq 22.
          feed.applyEvent(evStop);
          feed.applyEvent(evThreadNotice);
          const evQueued = mkSync(22, 't2', 'queued', {{ queue_position: 2 }});
          feed.applyEvent(evQueued);
          feed.applyEvent(evQueued);
          // 3) Manual UI notices (seq=0) must never be deduped away.
          feed.appendSystem('manual note');
          feed.appendSystem('manual note');
          // 4) loadEarlier prepends an older state_sync (out-of-order seq).
          feed.applyHistory([], [mkSync(5, '', 'notice', {{ text: 'older notice' }})], {{
            historicalOnly: true,
          }});
          const bySeq = (s) => feed.sysLines.filter((el) => el._seq === s).length;
          const manualCount = feed.sysLines.filter((el) => el.textContent === 'manual note').length;
          process.stdout.write(JSON.stringify({{
            seq20: bySeq(20), seq21: bySeq(21), seq22: bySeq(22),
            seq5: bySeq(5), manualCount,
          }}));
        }})();
        """
    )
    assert out == {
        "seq20": 1,
        "seq21": 1,
        "seq22": 1,
        "seq5": 1,
        "manualCount": 2,
    }, out


def test_review_r3_load_earlier_guards_empty_cursor_and_stale_epoch() -> None:
    out = _run_node(
        f"""
        import {{ FeedView }} from '{_STATIC}turns.js';
        import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';
        import {{ ThreadListModel }} from '{_STATIC}sidebar.js';
        (async () => {{
          const feed = makeFeedView(FeedView, {{ currentThread: () => 'web:a' }});
          let applied = 0;
          const origApply = feed.applyHistory.bind(feed);
          feed.applyHistory = (t, e, m) => {{ applied += 1; return origApply(t, e, m); }};
          let apiCalls = 0;
          let respEpoch = 'ep1';
          const prepends = [];
          const session = {{
            epoch: 'ep2', generation: 3, lastSeq: 10,
            prependEarlier: (tk, d) => prepends.push({{ tk, n: (d.turns || []).length }}),
          }};
          const nav = new ThreadNavigator('web:a', {{
            doc: fakeDoc, feed, session, agentBar: null,
            model: new ThreadListModel(),
            sidebar: {{ renderContainer() {{}} }},
            api: async () => {{
              apiCalls += 1;
              return {{
                ok: true, headers: {{ get: () => null }},
                json: async () => ({{
                  epoch: respEpoch,
                  turns: [{{ task_id: 't_old', kind: 'ingress', specialist: 'main', status: 'done', prompt: 'old', first_seq: 1, last_seq: 2 }}],
                  events: [], has_more_turns: false,
                }}),
              }};
            }},
            isMobile: () => false,
          }});
          // 1) Empty thread key or empty beforeTurn cursor must not fetch.
          nav.curThread = '';
          await nav.loadEarlier('t10');
          nav.curThread = 'web:a';
          await nav.loadEarlier('');
          const callsAfterEmpty = apiCalls;
          // 2) Stale epoch response (ep1) after session adopted ep2 must be dropped.
          respEpoch = 'ep1';
          await nav.loadEarlier('t10');
          const appliedAfterStale = applied;
          const prependsAfterStale = prepends.length;
          // 3) Matching epoch applies normally.
          respEpoch = 'ep2';
          await nav.loadEarlier('t10');
          process.stdout.write(JSON.stringify({{
            callsAfterEmpty, appliedAfterStale, prependsAfterStale,
            appliedFinal: applied, prependsFinal: prepends.length,
          }}));
        }})();
        """
    )
    assert out == {
        "callsAfterEmpty": 0,
        "appliedAfterStale": 0,
        "prependsAfterStale": 0,
        "appliedFinal": 1,
        "prependsFinal": 1,
    }, out


async def test_review_r3_versioned_static_single_walk_and_single_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, ledger, _auth = _make_app(tmp_path / "stat.db")
    walks = 0
    orig_walk = web_ui._static_tree_signature

    def _counting_walk():
        nonlocal walks
        walks += 1
        return orig_walk()

    monkeypatch.setattr(web_ui, "_static_tree_signature", _counting_walk)
    web_ui.static_asset_rev.cache_clear()
    try:
        rev = web_ui.static_asset_rev()
        walks = 0
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.get(f"/static/_v/{rev}/turns.js")
            assert r.status_code == 200
            assert r.headers["cache-control"].startswith(
                "public, max-age=31536000"
            )
            assert walks == 1, (
                f"expected 1 tree walk per static request, got {walks}"
            )
    finally:
        await ledger.close()
        web_ui.static_asset_rev.cache_clear()

    # Single stat + S_ISREG: no separate is_file() stat per directory entry.
    dst = tmp_path / "mini-static"
    (dst / "sub").mkdir(parents=True)
    (dst / "a.js").write_text("a", encoding="utf-8")
    (dst / "sub" / "b.js").write_text("bb", encoding="utf-8")
    monkeypatch.setattr(web_ui, "_STATIC_DIR", dst)
    orig_stat = Path.stat
    stat_calls = 0

    def _counting_stat(self: Path, *args, **kwargs):
        nonlocal stat_calls
        stat_calls += 1
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _counting_stat)
    sig = web_ui._static_tree_signature()
    assert [s[0] for s in sig] == ["a.js", "sub/b.js"]
    # 3 entries visited (a.js, sub, sub/b.js) -> at most 3 stat calls, not 5+.
    assert stat_calls <= 3, stat_calls


def test_review_r3_retry_attempt_delta_prefix_isolated_and_cleared_on_final() -> (
    None
):
    out = _run_node(
        f"""
        import {{ FeedView }} from '{_STATIC}turns.js';
        (async () => {{
          const runCase = (withAttemptField) => {{
            const tk = withAttemptField ? 'web:a1' : 'web:a2';
            const tid = withAttemptField ? 't_retry_1' : 't_retry_2';
            const feed = makeFeedView(FeedView, {{ currentThread: () => tk }});
            const ev = (seq, kind, payload) => ({{
              seq, kind, thread_key: tk, task_id: tid, specialist: 'main',
              session_id: 's_' + tid, payload,
            }});
            const delta = (seq, text, extra = {{}}) => ev(seq, 'text_delta', {{
              step: 1, delta: text,
              ...(withAttemptField ? {{ attempt: extra.attempt || 1 }} : {{}}),
              ...(extra.first_seq ? {{ first_seq: extra.first_seq }} : {{}}),
            }});
            feed.applyEvent(ev(10, 'task_started', {{ prompt: 'q', kind: 'ingress' }}));
            // Attempt 1 writes a partial prefix, then retries the same step.
            feed.applyEvent(delta(11, 'Hello', {{ attempt: 1 }}));
            feed.applyEvent(ev(12, 'step', {{ step: 1, status: 'retry', attempt: 2 }}));
            // Attempt 2 re-runs step 1 and emits the full text in two chunks.
            feed.applyEvent(delta(14, 'Hello', {{ attempt: 2 }}));
            feed.applyEvent(delta(15, ' world!', {{ attempt: 2 }}));
            const beforeReplay = feed.turns.get(tid)._rawText;
            // SSE replay coalesces attempt 2's chunks into one merged frame.
            feed.applyEvent(delta(15, 'Hello world!', {{ attempt: 2, first_seq: 14 }}));
            const view = feed.turns.get(tid);
            const afterReplay = view._rawText;
            const prefixes = Object.fromEntries(view.appliedDeltaByStep.entries());
            feed.applyEvent(ev(16, 'final', {{ text: 'Hello world!' }}));
            return {{
              beforeReplay, afterReplay, prefixes,
              dupAfterReplay: afterReplay.endsWith('Hello world!Hello world!'),
              clearedOnFinal: view.appliedDeltaByStep.size === 0,
            }};
          }};
          process.stdout.write(JSON.stringify({{
            withAttempt: runCase(true),
            legacyNoAttempt: runCase(false),
          }}));
        }})();
        """
    )
    for name, res in out.items():
        tid = "t_retry_1" if name == "withAttempt" else "t_retry_2"
        assert res["dupAfterReplay"] is False, (name, res)
        assert res["prefixes"] == {f"{tid}:1:1": "Hello", f"{tid}:2:1": "Hello world!"}, (
            name,
            res,
        )
        assert res["clearedOnFinal"] is True, (name, res)


def _running_history_and_sse(
    tid: str,
    raw_events: list,
    sse_tail: list,
) -> dict:
    """Compact a running task exactly as GET /history does, plus coalesce SSE tail."""
    from types import SimpleNamespace

    from nika.contracts import TaskKind, TaskStatus
    from nika.runtime.events import _event_wire_dict
    from nika.runtime.history_view import HISTORY_CACHE, merge_windowed_events
    from nika.web.http_sse import _merge_delta_run

    HISTORY_CACHE.clear()
    task = SimpleNamespace(
        task_id=tid,
        kind=TaskKind.INGRESS,
        status=TaskStatus.RUNNING,
        updated_at="2026-05-06T00:00:10+00:00",
    )
    wire = merge_windowed_events([task], raw_events)
    merged_sse = _event_wire_dict(_merge_delta_run(sse_tail))
    HISTORY_CACHE.clear()
    first_seq = raw_events[0].seq
    last_seq = raw_events[-1].seq
    turn = {
        "task_id": tid,
        "kind": "ingress",
        "specialist": "main",
        "session_id": f"s_{tid}",
        "status": "running",
        "prompt": "q",
        "first_seq": first_seq,
        "last_seq": last_seq,
    }
    out: dict[str, Any] = _run_node(
        f"""
        import {{ FeedView }} from '{_STATIC}turns.js';
        (async () => {{
          const feed = makeFeedView(FeedView, {{ currentThread: () => 'web:a' }});
          const turn = {json.dumps(turn)};
          const histEvents = {json.dumps(wire)};
          const sseFrame = {json.dumps(merged_sse)};
          feed.applyHistory([turn], histEvents, {{
            historicalOnly: true, backfillOpen: true,
          }});
          const afterHistory = feed.turns.get(turn.task_id)._rawText;
          feed.applyEvent(sseFrame);
          const view = feed.turns.get(turn.task_id);
          process.stdout.write(JSON.stringify({{
            afterHistory,
            afterSse: view._rawText,
            histDeltas: histEvents.filter((e) => e.kind === 'text_delta'),
            prefixes: Object.fromEntries(view.appliedDeltaByStep.entries()),
          }}));
        }})();
        """
    )
    return out


def test_running_multistep_history_revalidate_then_merged_sse_no_duplicate() -> (
    None
):
    from nika.contracts import OutputEvent, OutputEventKind

    tk, tid = "web:a", "t_multi"
    sid = f"s_{tid}"

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq,
            thread_key=tk,
            task_id=tid,
            session_id=sid,
            specialist="main",
            kind=kind,
            payload=payload,
            created_at="2026-05-06T00:00:00+00:00",
        )

    raw = [
        _ev(20, "task_started", {"prompt": "q", "kind": "ingress"}),
        _ev(21, "step", {"step": 1, "status": "running", "attempt": 1}),
        _ev(22, "text_delta", {"step": 1, "attempt": 1, "delta": "First."}),
        _ev(23, "step", {"step": 2, "status": "running", "attempt": 1}),
        _ev(24, "text_delta", {"step": 2, "attempt": 1, "delta": "Second."}),
    ]
    # SSE replay from after_seq=23 coalesces seq 24 + 26 into one straddling frame.
    tail = [
        _ev(24, "text_delta", {"step": 2, "attempt": 1, "delta": "Second."}),
        _ev(26, "text_delta", {"step": 2, "attempt": 1, "delta": " More."}),
    ]
    out = _running_history_and_sse(tid, raw, tail)
    assert out["afterHistory"] == "First.\n\nSecond.", out
    assert out["afterSse"] == "First.\n\nSecond. More.", out
    assert out["prefixes"] == {
        f"{tid}:1:1": "First.",
        f"{tid}:1:2": "Second. More.",
    }, out


def test_running_retry_attempt_history_revalidate_then_merged_sse_no_duplicate() -> (
    None
):
    from nika.contracts import OutputEvent, OutputEventKind

    tk, tid = "web:a", "t_retry_hist"
    sid = f"s_{tid}"

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq,
            thread_key=tk,
            task_id=tid,
            session_id=sid,
            specialist="main",
            kind=kind,
            payload=payload,
            created_at="2026-05-06T00:00:00+00:00",
        )

    raw = [
        _ev(10, "task_started", {"prompt": "q", "kind": "ingress"}),
        _ev(11, "step", {"step": 1, "status": "running", "attempt": 1}),
        _ev(12, "text_delta", {"step": 1, "attempt": 1, "delta": "ab"}),
        _ev(13, "step", {"step": 1, "status": "retry", "attempt": 2}),
        _ev(14, "text_delta", {"step": 1, "attempt": 2, "delta": "ab"}),
    ]
    tail = [
        _ev(14, "text_delta", {"step": 1, "attempt": 2, "delta": "ab"}),
        _ev(15, "text_delta", {"step": 1, "attempt": 2, "delta": "ef"}),
    ]
    out = _running_history_and_sse(tid, raw, tail)
    assert out["afterHistory"] == "abab", out
    assert out["afterSse"] == "ababef", out
    assert out["prefixes"] == {f"{tid}:1:1": "ab", f"{tid}:2:1": "abef"}, out


def test_reconcile_history_fills_unseen_suffix_per_step_and_attempt() -> None:
    """SSE reconnect reconcileHistory must not drop unseen suffixes on multi-step or retried turns."""
    from types import SimpleNamespace

    from nika.contracts import (
        OutputEvent,
        OutputEventKind,
        TaskKind,
        TaskStatus,
    )
    from nika.runtime.history_view import HISTORY_CACHE, merge_windowed_events

    tk, tid, sid = "web:a", "t_rec", "s_t_rec"

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq,
            thread_key=tk,
            task_id=tid,
            session_id=sid,
            specialist="main",
            kind=kind,
            payload=payload,
            created_at="2026-05-06T00:00:00+00:00",
        )

    # Server-side full history through seq 28 (step 1 done, step 2 retried).
    server_raw = [
        _ev(20, "task_started", {"prompt": "q", "kind": "ingress"}),
        _ev(21, "step", {"step": 1, "status": "running", "attempt": 1}),
        _ev(22, "text_delta", {"step": 1, "attempt": 1, "delta": "First."}),
        _ev(23, "step", {"step": 2, "status": "running", "attempt": 1}),
        _ev(24, "text_delta", {"step": 2, "attempt": 1, "delta": "ab"}),
        _ev(25, "step", {"step": 2, "status": "retry", "attempt": 2}),
        _ev(26, "text_delta", {"step": 2, "attempt": 2, "delta": "Sec"}),
        _ev(27, "text_delta", {"step": 2, "attempt": 2, "delta": "ond."}),
        _ev(28, "text_delta", {"step": 2, "attempt": 2, "delta": " More."}),
    ]
    HISTORY_CACHE.clear()
    task = SimpleNamespace(
        task_id=tid,
        kind=TaskKind.INGRESS,
        status=TaskStatus.RUNNING,
        updated_at="2026-05-06T00:00:10+00:00",
    )
    hist_events = merge_windowed_events([task], server_raw)
    HISTORY_CACHE.clear()
    turn = {
        "task_id": tid,
        "kind": "ingress",
        "specialist": "main",
        "session_id": sid,
        "status": "running",
        "prompt": "q",
        "first_seq": 20,
        "last_seq": 28,
    }
    # Client saw live SSE only through seq 26 ("Sec"); seq 27..28 arrived while hidden.
    from nika.runtime.events import _event_wire_dict

    live_events = [_event_wire_dict(e) for e in server_raw[:7]]
    out = _run_node(
        f"""
        import {{ FeedView }} from '{_STATIC}turns.js';
        (async () => {{
          const feed = makeFeedView(FeedView, {{ currentThread: () => {json.dumps(tk)} }});
          const live = {json.dumps(live_events)};
          for (const ev of live) feed.applyEvent(ev);
          const before = feed.turns.get({json.dumps(tid)})._rawText;
          feed.reconcileHistory({{
            latest_seq: 28,
            turns: [{json.dumps(turn)}],
            events: {json.dumps(hist_events)},
            has_more_turns: false,
          }}, {{}});
          const after = feed.turns.get({json.dumps(tid)})._rawText;
          process.stdout.write(JSON.stringify({{ before, after }}));
        }})();
        """
    )
    assert out["before"] == "First.\n\nabSec", out
    assert out["after"] == "First.\n\nabSecond. More.", out


def test_need_decision_resume_reconcile_history_uses_task_scoped_delta_prefixes() -> (
    None
):
    """Approval resume reuses TurnView with step=1 again; prefixes must be scoped by task_id."""
    from types import SimpleNamespace

    from nika.contracts import (
        OutputEvent,
        OutputEventKind,
        TaskKind,
        TaskStatus,
    )
    from nika.runtime.events import _event_wire_dict
    from nika.runtime.history_view import HISTORY_CACHE, merge_windowed_events

    tk, sid = "web:a", "s_resume_prefix"

    def _ev(
        tid: str, seq: int, kind: OutputEventKind, payload: dict
    ) -> OutputEvent:
        return OutputEvent(
            seq=seq,
            thread_key=tk,
            task_id=tid,
            session_id=sid,
            specialist="main",
            kind=kind,
            payload=payload,
            created_at="2026-05-06T00:00:00+00:00",
        )

    raw = [
        _ev("t1", 10, "task_started", {"prompt": "do X", "kind": "ingress", "status": "running"}),
        _ev("t1", 11, "text_delta", {"step": 1, "attempt": 1, "delta": "Asking..."}),
        _ev("t1", 12, "need_decision", {"text": "Asking...", "approval_id": "t1"}),
        _ev("t2", 13, "task_started", {"prompt": "[Decision from web: 已批准]", "kind": "ingress", "status": "running"}),
        _ev("t2", 14, "text_delta", {"step": 1, "attempt": 1, "delta": "Ans"}),
        _ev("t2", 15, "text_delta", {"step": 1, "attempt": 1, "delta": "wer."}),
    ]
    HISTORY_CACHE.clear()
    t1 = SimpleNamespace(
        task_id="t1", kind=TaskKind.INGRESS, status=TaskStatus.DONE,
        updated_at="2026-05-06T00:00:05+00:00",
    )
    t2 = SimpleNamespace(
        task_id="t2", kind=TaskKind.INGRESS, status=TaskStatus.RUNNING,
        updated_at="2026-05-06T00:00:10+00:00",
    )
    hist_events = merge_windowed_events([t1, t2], raw)
    HISTORY_CACHE.clear()
    turns = [
        {
            "task_id": "t1", "kind": "ingress", "specialist": "main", "session_id": sid,
            "status": "done", "prompt": "do X", "first_seq": 10, "last_seq": 12,
        },
        {
            "task_id": "t2", "kind": "ingress", "specialist": "main", "session_id": sid,
            "status": "running", "prompt": "[Decision from web: 已批准]",
            "first_seq": 13, "last_seq": 15,
        },
    ]
    live = [_event_wire_dict(e) for e in raw[:5]]
    out = _run_node(
        f"""
        import {{ FeedView }} from '{_STATIC}turns.js';
        (async () => {{
          const feed = makeFeedView(FeedView, {{ currentThread: () => {json.dumps(tk)} }});
          const live = {json.dumps(live)};
          for (const ev of live) {{
            if (ev.task_id === 't2' && ev.kind === 'task_started') {{
              feed.pendingResumeIds.set('t2', 't1');
            }}
            feed.applyEvent(ev);
          }}
          const before = feed.turns.get('t2').composeText();
          feed.reconcileHistory({{
            latest_seq: 15,
            turns: {json.dumps(turns)},
            events: {json.dumps(hist_events)},
            has_more_turns: false,
          }}, {{}});
          const view = feed.turns.get('t2');
          process.stdout.write(JSON.stringify({{
            before,
            after: view.composeText(),
            prefixes: Object.fromEntries(view.appliedDeltaByStep.entries()),
          }}));
        }})();
        """
    )
    assert out["before"] == "Asking...\n\n---\n\nAns", out
    assert out["after"] == "Asking...\n\n---\n\nAnswer.", out
    assert out["prefixes"] == {"t2:1:1": "Answer."}, out


async def test_history_etag_v5_misses_on_workspace_device_or_epoch_change(
    tmp_path: Path,
) -> None:
    """Switching workspace/device or rotating DB epoch must invalidate an old /history ETag (200, not 304)."""
    app, ledger, auth = _make_app(tmp_path / "etag_v5.db")
    try:
        tk = "web:etag_v5"
        await ledger.accept_ingress(
            IngressEnvelope(
                "ev_etag5", "web", tk, "hi", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            r0 = await client.get(f"/api/threads/{tk}/history")
            assert r0.status_code == 200
            etag0 = r0.headers["etag"]
            assert (
                await client.get(
                    f"/api/threads/{tk}/history",
                    headers={"If-None-Match": etag0},
                )
            ).status_code == 304

            # Workspace change -> 200 with a fresh ETag.
            await ledger.set_thread_workspace(tk, "alpha")
            r_ws = await client.get(
                f"/api/threads/{tk}/history",
                headers={"If-None-Match": etag0},
            )
            assert r_ws.status_code == 200
            etag_ws = r_ws.headers["etag"]
            assert etag_ws != etag0

            # Device change -> 200 with a fresh ETag.
            await ledger.set_thread_device(tk, "node1")
            r_dev = await client.get(
                f"/api/threads/{tk}/history",
                headers={"If-None-Match": etag_ws},
            )
            assert r_dev.status_code == 200
            etag_dev = r_dev.headers["etag"]
            assert etag_dev != etag_ws

            # DB epoch rotation (restart / restore) -> 200 with a fresh ETag.
            ledger._epoch = "ep_rotated_test"
            r_ep = await client.get(
                f"/api/threads/{tk}/history",
                headers={"If-None-Match": etag_dev},
            )
            assert r_ep.status_code == 200
            assert r_ep.headers["etag"] != etag_dev
    finally:
        await ledger.close()


async def test_history_after_seq_omits_window_tail_turn_ids(tmp_path: Path) -> None:
    """R12-2: /history?after_seq= returns an event-visible subset without
    window semantics, so it must not carry tail_turn_ids."""
    app, ledger, _auth = _make_app(tmp_path / "after_seq.db")
    await ledger.accept_ingress(
        IngressEnvelope(
            "ev-after-1",
            "web",
            "web:after_chat",
            "hello",
            ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            r_win = await client.get("/api/threads/web:after_chat/history")
            assert r_win.status_code == 200
            assert r_win.json().get("tail_turn_ids")
            r_after = await client.get(
                "/api/threads/web:after_chat/history?after_seq=5"
            )
            assert r_after.status_code == 200
            assert "tail_turn_ids" not in r_after.json()
    finally:
        await ledger.close()
