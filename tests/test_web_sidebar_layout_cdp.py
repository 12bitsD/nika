"""Sidebar responsive layout & session-row metadata geometry regressions.

Covers real headless Chromium CDP measurements at desktop 1440 / 1024 / 800 / 768
and mobile 390 / 360, plus JS module contracts for compact vs full activity labels:
- `.side-foot` children stay inside the footer padding box at 272px and 236px.
- `.th-meta` stays single-line, truncates long workspace/activity text with an
  ellipsis, and never wraps or clips the trailing timestamp.
- Full specialist names remain available in the row tooltip and `aria-label`.
- Sidebar header, section bar, group rows and mobile `#mobileSessions` do not
  overflow horizontally.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from tests.support import REPO_ROOT, run_web_module
from tests.support import STATIC_URI as _STATIC
from tests.support.browser import chromium_bin, spawn_chromium
from tests.support.wait import wait_until

websockets = pytest.importorskip("websockets")

REPO_SRC = str(REPO_ROOT / "src")
PASSWORD = "cdp-sidebar-pass"
T_MULTI = "web:sidebar_multi"
T_LONG = "web:sidebar_long"
T_GROUPED = "web:sidebar_grouped"
T_ARCHIVED = "web:sidebar_archived"
LONG_WS = "nika-very-long-workspace-repository-name"

BROWSER = chromium_bin()


def test_thread_activity_label_compacts_many_specs_and_keeps_full_list() -> None:
    out = run_web_module(
        f"import {{ threadActivityLabel }} from '{_STATIC}store.js';\n"
        "const mk = (specs) => ({\n"
        "  activity_state: 'running', running_count: specs.length, running_specs: specs,\n"
        "});\n"
        "const waitingRow = {\n"
        "  activity_state: 'running', running_count: 3, waiting_count: 1,\n"
        "  has_waiting: true, running_specs: ['coder', 'eval', 'top_talent'],\n"
        "};\n"
        "process.stdout.write(JSON.stringify({\n"
        "  one: threadActivityLabel(mk(['coder'])),\n"
        "  two: threadActivityLabel(mk(['coder', 'eval'])),\n"
        "  threeCompact: threadActivityLabel(mk(['coder', 'eval', 'top_talent'])),\n"
        "  threeFull: threadActivityLabel(mk(['coder', 'eval', 'top_talent']), { fullSpecs: true }),\n"
        "  waitingCompact: threadActivityLabel(waitingRow),\n"
        "  waitingFull: threadActivityLabel(waitingRow, { fullSpecs: true }),\n"
        "}));"
    )
    assert out["one"] == "coder 运行中"
    assert out["two"] == "coder,eval 运行中"
    assert out["threeCompact"] == "coder +2 运行中"
    assert out["threeFull"] == "coder,eval,top_talent 运行中"
    assert out["waitingCompact"] == "coder +2 运行中 · 待拍板"
    assert out["waitingFull"] == "coder,eval,top_talent 运行中 · 待拍板"


def test_sidebar_row_tooltip_and_aria_keep_full_metadata() -> None:
    out = run_web_module(
        f"import {{ formatTime }} from '{_STATIC}store.js';\n"
        f"import {{ SidebarView, ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const model = new ThreadListModel();\n"
        "model.setThreads([{\n"
        "  thread_key: 'web:meta', title: 't', custom_title: '耗时优化', source: 'web',\n"
        "  workspace: '耗时优化', archived_at: '2026-12-17T04:00:00Z',\n"
        "  updated_at: '2026-12-17T04:56:00Z', activity_state: 'running',\n"
        "  running_count: 3, running_specs: ['coder', 'eval', 'top_talent'],\n"
        "}]);\n"
        "model.showArchived = true;\n"
        "const view = new SidebarView(fakeDoc, model);\n"
        "const box = fakeDoc.getElementById('threadList');\n"
        "view.renderContainer(box, '', () => {}, {\n"
        "  onRename: async (tk, next) => { model.byKey.get(tk).custom_title = next; },\n"
        "});\n"
        "const row = box.querySelector('.thread-item');\n"
        "const meta = row.querySelector('.th-meta');\n"
        "const before = {\n"
        "  metaSrc: meta.querySelector('.th-meta-src').textContent,\n"
        "  metaAct: meta.querySelector('.th-meta-act').textContent,\n"
        "  rowTitle: row.title,\n"
        "  rowAria: row.getAttribute('aria-label'),\n"
        "};\n"
        "// Fast-path title update (SSE title_updated) must refresh tooltip & aria-label too.\n"
        "model.byKey.get('web:meta').custom_title = '改名后的会话';\n"
        "view.updateThreadTitle('web:meta');\n"
        "const afterFast = { rowTitle: row.title, rowAria: row.getAttribute('aria-label') };\n"
        "// Inline rename commit/restore must also refresh tooltip & aria-label.\n"
        "row.children[0].ondblclick({ stopPropagation() {} });\n"
        "const input = row.querySelector('.th-rename-input');\n"
        "input.value = '行内重命名';\n"
        "input.onkeydown({ key: 'Enter', stopPropagation() {}, preventDefault() {} });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const afterInline = { rowTitle: row.title, rowAria: row.getAttribute('aria-label') };\n"
        "process.stdout.write(JSON.stringify({ before, afterFast, afterInline, timeText: formatTime('2026-12-17T04:56:00Z') }));"
    )
    before = out["before"]
    assert "top_talent" not in before["metaSrc"]
    assert before["metaAct"] == "coder +2 运行中"
    for text in (before["rowTitle"], before["rowAria"]):
        assert "耗时优化" in text
        assert "已归档" in text
        assert "coder,eval,top_talent 运行中" in text
    assert before["rowAria"].endswith("，" + out["timeText"])
    for text in (out["afterFast"]["rowTitle"], out["afterFast"]["rowAria"]):
        assert "改名后的会话" in text
        assert "coder,eval,top_talent 运行中" in text
    for text in (out["afterInline"]["rowTitle"], out["afterInline"]["rowAria"]):
        assert "行内重命名" in text
        assert "coder,eval,top_talent 运行中" in text


_SERVER_SCRIPT = r"""
import asyncio
import hashlib
import json
import socket
import sys
from pathlib import Path

import uvicorn
from nika.contracts import IngressEnvelope, IngressSource, ReplyKind, ReplyTarget, TaskKind
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import ChildTaskSpec
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app


async def _seed_running(ledger, bus, tk: str, prompt: str, specs: tuple[str, ...]) -> None:
    await ledger.ensure_thread(thread_key=tk, source="web")
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=f"{tk}:root", source=IngressSource.WEB, thread_key=tk,
            prompt=prompt, reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    root = dec.task
    await bus.emit(
        thread_key=tk, task_id=root.task_id, session_id=root.session_id,
        specialist="main", kind="task_started",
        payload={"prompt": prompt, "kind": "ingress", "status": "running"},
    )
    await ledger.mark_task_running(root.task_id)
    await bus.emit(
        thread_key=tk, task_id=root.task_id, session_id=root.session_id,
        specialist="main", kind="final", payload={"text": "根回答", "alert_reason": "done"},
    )
    await ledger.settle_delivered(root.task_id, f"fm_{tk}", "ok")
    for spec in specs:
        child = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=root.task_id, origin_event_id=f"{tk}:{spec}",
                origin_call_id=f"call_{tk}_{spec}", thread_key=tk, kind=TaskKind.DISPATCH,
                specialist=spec, depth=0, prompt=f"{spec} 子任务",
            )
        )
        await bus.emit(
            thread_key=tk, task_id=child.task_id, session_id=child.session_id,
            specialist=spec, kind="task_started",
            payload={"prompt": f"{spec} 子任务", "kind": "dispatch", "status": "running"},
        )
        await ledger.mark_task_running(child.task_id)


async def main() -> None:
    db_path, port_file = sys.argv[1:3]
    cfg = json.loads(sys.argv[3])
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    ledger = NikaLedger(db_path)
    bus = OutputEventBus(ledger)
    salt = b"\x24" * 16
    digest = hashlib.pbkdf2_hmac("sha256", cfg["password"].encode(), salt, 1)
    auth = SingleUserAuth(password_hash=f"pbkdf2_sha256$1${salt.hex()}${digest.hex()}")
    deps = HttpDaemonDeps(
        feishu_adapter=FeishuAdapter(scheduler=None, allowlist=frozenset()),
        event_bus=bus, auth=auth, ledger=ledger,
    )
    t_multi, t_long, t_grouped, t_arch = (
        cfg["t_multi"], cfg["t_long"], cfg["t_grouped"], cfg["t_arch"]
    )
    await _seed_running(ledger, bus, t_multi, "耗时优化", ("coder", "eval", "top_talent"))
    await ledger.set_thread_workspace(t_multi, "耗时优化")
    await _seed_running(ledger, bus, t_long, "超长工作区路径回归验证会话标题", ("doc_research",))
    await ledger.set_thread_workspace(t_long, cfg["long_ws"])
    await _seed_running(ledger, bus, t_grouped, "分组内多分身并行适配验证", ("coder", "eval"))
    await ledger.set_thread_workspace(t_grouped, cfg["long_ws"])
    grp = await ledger.create_thread_group("并行优化与验证分组名称较长")
    await ledger.set_thread_group(t_grouped, grp.group_id)
    await _seed_running(ledger, bus, t_arch, "已归档长工作区会话", ("coder", "eval", "top_talent"))
    await ledger.set_thread_workspace(t_arch, cfg["long_ws"])
    await ledger.archive_thread(t_arch)

    app = create_http_app(deps)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    Path(port_file).write_text(str(port), encoding="utf-8")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    try:
        await server.serve(sockets=[sock])
    finally:
        await ledger.close()


asyncio.run(main())
"""


class _Cdp:
    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self._id = 0

    async def call(
        self, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self._id += 1
        cid = self._id
        await self.ws.send(
            json.dumps({"id": cid, "method": method, "params": params or {}})
        )
        while True:
            msg = json.loads(await self.ws.recv())
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return dict(msg.get("result", {}))

    async def eval(self, expr: str) -> Any:
        res = await self.call(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
        )
        if "exceptionDetails" in res:
            raise RuntimeError(str(res["exceptionDetails"]))
        return res.get("result", {}).get("value")


async def _wait_expr(cdp: _Cdp, expr: str, timeout_sec: float = 15.0) -> Any:
    async def _poll() -> Any:
        return await cdp.eval(expr)

    try:
        return await wait_until(_poll, timeout_sec=timeout_sec, desc=expr)
    except TimeoutError as exc:
        snap = await cdp.eval("document.body?.innerText.slice(0, 300)")
        raise AssertionError(f"timed out waiting for {expr}; body={snap!r}") from exc


async def _settle_frames(cdp: _Cdp) -> None:
    # Let content-visibility:auto rows paint after DOM/viewport changes before measuring.
    await cdp.eval("new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))")


async def _wait_new_document(cdp: _Cdp, prev_origin: Any) -> None:
    # Navigation/reload returns before commit; guard against querying the old document.
    await _wait_expr(
        cdp,
        f"performance.timeOrigin !== {prev_origin!r}"
        " && document.readyState === 'complete'"
        " && Boolean(document.getElementById('appView'))"
        " && !document.getElementById('appView').classList.contains('hidden')",
    )


_MEASURE_SIDEBAR_JS = r"""
(() => {
  const box = (el) => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return {
      left: r.left, right: r.right, top: r.top, bottom: r.bottom,
      w: r.width, h: r.height,
      padL: parseFloat(cs.paddingLeft) || 0, padR: parseFloat(cs.paddingRight) || 0,
      clientW: el.clientWidth, scrollW: el.scrollWidth,
      clientH: el.clientHeight, scrollH: el.scrollHeight,
      display: cs.display,
      whiteSpace: cs.whiteSpace, textOverflow: cs.textOverflow,
      overflowX: cs.overflowX, flexShrink: cs.flexShrink,
      fontVariantNumeric: cs.fontVariantNumeric, lineHeight: parseFloat(cs.lineHeight) || 16,
      text: (el.textContent || '').trim(),
    };
  };
  const textBounds = (el) => {
    if (!el || !el.firstChild) return null;
    const range = document.createRange();
    range.selectNodeContents(el);
    const r = range.getBoundingClientRect();
    return { left: r.left, right: r.right, w: r.width, h: r.height };
  };
  const sidebar = document.getElementById('sidebar');
  const sideRect = box(sidebar);
  const foot = document.querySelector('.side-foot');
  const footRect = box(foot);
  const footContentRight = footRect.right - footRect.padR;
  const footContentLeft = footRect.left + footRect.padL;
  const footItems = [...foot.children].map((el) => {
    const b = box(el);
    const segs = [...el.querySelectorAll('.theme-seg')].map((s) => {
      const sb = box(s);
      const label = s.querySelector('span:not(.icon)');
      const labelCs = label ? getComputedStyle(label) : null;
      return {
        ...sb,
        ariaLabel: s.getAttribute('aria-label'),
        labelVisible: labelCs ? labelCs.display !== 'none' && labelCs.visibility !== 'hidden' && sb.w > 0 && label.getBoundingClientRect().width > 2 : false,
      };
    });
    return {
      id: el.id, ...b,
      insidePadding: b.left >= footContentLeft - 0.5 && b.right <= footContentRight + 0.5,
      insideSidebar: b.right <= sideRect.right - 1,
      noClip: b.scrollW <= b.clientW + 1,
      segs,
    };
  });
  const head = box(document.querySelector('.side-head'));
  const brand = box(document.querySelector('.side-brand'));
  const searchBox = box(document.querySelector('.side-head .search-box'));
  const secTitle = box(document.querySelector('.side-sec-title'));
  const secActions = [...document.querySelectorAll('.side-sec-actions > *')].map(box);
  const groupHeads = [...document.querySelectorAll('#threadList .th-group-head')].map((g) => {
    const gb = box(g);
    const name = box(g.querySelector('.th-group-name'));
    const btns = [...g.querySelectorAll('.th-group-new, .th-group-menu-btn')].map(box);
    return { ...gb, name, btns };
  });
  const rows = [...document.querySelectorAll('#threadList .thread-item')].map((item) => {
    const title = box(item.querySelector('.th-title'));
    const metaEl = item.querySelector('.th-meta');
    const meta = box(metaEl);
    const left = box(metaEl.querySelector('.th-meta-src'));
    const act = box(metaEl.querySelector('.th-meta-act'));
    const rightEl = metaEl.querySelector('.th-meta-time');
    const right = box(rightEl);
    const rightText = textBounds(rightEl);
    const fork = box(item.querySelector('.th-fork-btn'));
    return {
      key: item.dataset.threadKey,
      h: box(item).h,
      right: box(item).right,
      title, meta, left, act, right, rightText, fork,
      metaLines: Math.round(meta.h / meta.lineHeight),
      leftLines: Math.round(left.h / left.lineHeight),
      timeClipped: right.scrollW > right.clientW + 1 || (rightText && rightText.right > meta.right + 0.5),
      actClipped: act.display !== 'none' && act.scrollW > act.clientW + 1,
      rowTitle: item.title,
      rowAria: item.getAttribute('aria-label'),
    };
  });
  return {
    vw: window.innerWidth,
    side: sideRect, foot: footRect, footItems,
    head, brand, searchBox, secTitle, secActions, groupHeads, rows,
    sideOverflow: sidebar.scrollWidth > sidebar.clientWidth + 1,
    headOverflow: document.querySelector('.side-head').scrollWidth > document.querySelector('.side-head').clientWidth + 1,
    footOverflow: foot.scrollWidth > foot.clientWidth + 1,
    scrollOverflow: document.querySelector('.side-scroll').scrollWidth > document.querySelector('.side-scroll').clientWidth + 1,
  };
})()
"""

_MEASURE_MOBILE_JS = r"""
(() => {
  const box = (el) => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return {
      left: r.left, right: r.right, top: r.top, bottom: r.bottom,
      w: r.width, h: r.height,
      padL: parseFloat(cs.paddingLeft) || 0, padR: parseFloat(cs.paddingRight) || 0,
      clientW: el.clientWidth, scrollW: el.scrollWidth,
      display: cs.display,
      lineHeight: parseFloat(cs.lineHeight) || 16,
      text: (el.textContent || '').trim(),
    };
  };
  const page = document.getElementById('mobileSessions');
  const head = document.querySelector('#mobileSessions .m-head');
  const hb = box(head);
  const headItems = [...head.querySelectorAll('button, .m-title')].map((el) => {
    const b = box(el);
    return {
      id: el.id || el.textContent.trim(),
      isButton: el.tagName === 'BUTTON',
      ...b,
      inside: b.left >= hb.left + hb.padL - 0.5 && b.right <= hb.right - hb.padR + 0.5,
    };
  });
  const rows = [...document.querySelectorAll('#mThreadList .thread-item')].map((item) => {
    const metaEl = item.querySelector('.th-meta');
    const meta = box(metaEl);
    const left = box(metaEl.querySelector('.th-meta-src'));
    const act = box(metaEl.querySelector('.th-meta-act'));
    const right = box(metaEl.querySelector('.th-meta-time'));
    const menu = box(item.querySelector('.th-menu-btn'));
    const menuHitsTime = Boolean(menu && right.left < menu.right && right.right > menu.left && right.top < menu.bottom && right.bottom > menu.top);
    const menuHitsAct = Boolean(menu && act.display !== 'none' && act.w > 0 && act.left < menu.right && act.right > menu.left && act.top < menu.bottom && act.bottom > menu.top);
    return {
      key: item.dataset.threadKey, meta, left, act, right, menu, menuHitsTime, menuHitsAct,
      metaLines: Math.round(meta.h / meta.lineHeight),
      timeClipped: right.scrollW > right.clientW + 1 || right.right > meta.right + 0.5,
      actClipped: act.display !== 'none' && act.scrollW > act.clientW + 1,
    };
  });
  return {
    vw: window.innerWidth,
    pageOverflow: page.scrollWidth > page.clientWidth + 1,
    headOverflow: head.scrollWidth > head.clientWidth + 1,
    head: hb, headItems, rows,
  };
})()
"""


T_TITLED = "web:sidebar_titled"
TITLED_PROMPT = "帮我下载下艾可云的VPN，现在网络很卡"
TITLE_GROUP = "标题回归分组"
RENAMED_TITLE = "我命名的会话"

# A thread that already has a first prompt but no custom title (exactly the
# reported shape) plus an empty group used to create an optimistic session.
_TITLE_SERVER_SCRIPT = r"""
import asyncio
import hashlib
import json
import socket
import sys
from pathlib import Path

import uvicorn
from nika.contracts import (
    IngestOutcome,
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
)
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app


class _IngestScheduler:
    # Minimal scheduler: persists web ingress so the first message really lands.

    def __init__(self, ledger: NikaLedger) -> None:
        self._ledger = ledger

    async def ingest_with_outcome(self, envelope: IngressEnvelope) -> IngestOutcome:
        decision = await self._ledger.accept_ingress(envelope)
        return IngestOutcome(decision.task.task_id)

    async def stop(self, thread_key: str) -> bool:
        del thread_key
        return False


async def main() -> None:
    db_path, port_file = sys.argv[1:3]
    cfg = json.loads(sys.argv[3])
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    ledger = NikaLedger(db_path)
    bus = OutputEventBus(ledger)
    salt = b"\x24" * 16
    digest = hashlib.pbkdf2_hmac("sha256", cfg["password"].encode(), salt, 1)
    auth = SingleUserAuth(password_hash=f"pbkdf2_sha256$1${salt.hex()}${digest.hex()}")
    deps = HttpDaemonDeps(
        feishu_adapter=FeishuAdapter(scheduler=None, allowlist=frozenset()),
        event_bus=bus, auth=auth, ledger=ledger,
        scheduler=_IngestScheduler(ledger),  # type: ignore[arg-type]
    )
    tk = cfg["t_titled"]
    await ledger.ensure_thread(thread_key=tk, source="web")
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=f"{tk}:root", source=IngressSource.WEB, thread_key=tk,
            prompt=cfg["prompt"], reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    root = dec.task
    await bus.emit(
        thread_key=tk, task_id=root.task_id, session_id=root.session_id,
        specialist="main", kind="task_started",
        payload={"prompt": cfg["prompt"], "kind": "ingress", "status": "running"},
    )
    await ledger.mark_task_running(root.task_id)
    await bus.emit(
        thread_key=tk, task_id=root.task_id, session_id=root.session_id,
        specialist="main", kind="final",
        payload={"text": "好的，我看下网络情况", "alert_reason": "done"},
    )
    await ledger.settle_delivered(root.task_id, f"fm_{tk}", "ok")
    await ledger.create_thread_group(cfg["group"])

    app = create_http_app(deps)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    Path(port_file).write_text(str(port), encoding="utf-8")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    try:
        await server.serve(sockets=[sock])
    finally:
        await ledger.close()


asyncio.run(main())
"""

_RECORDER_JS = r"""
(() => {
  window.__nikaFetch = [];
  const orig = window.fetch.bind(window);
  window.fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    const method = ((init && init.method) || (input && input.method) || 'GET').toUpperCase();
    const res = await orig(input, init);
    const watched = url.includes('/history')
      || url.includes('/messages')
      || (method !== 'GET' && url.includes('/title'));
    if (watched) {
      let body = null;
      try { body = await res.clone().json(); } catch (err) { body = null; }
      window.__nikaFetch.push({
        url, method, status: res.status,
        thread: body && body.thread ? body.thread : null,
        body,
      });
    }
    return res;
  };
  return true;
})()
"""


def _row_title_js(tk: str) -> str:
    return (
        "(() => { const row = document.querySelector("
        f"'#threadList [data-thread-key=\"{tk}\"]'); "
        "return row ? (row.querySelector('.th-title')?.textContent || '') : ''; })()"
    )


async def _collect_titles(
    base: str, browser_ws: str, chrome: subprocess.Popen[str], cfg: dict[str, Any]
) -> dict[str, Any]:
    cookie = await asyncio.to_thread(_login_cookie, base)
    http_base = browser_ws.split("/devtools/", 1)[0].replace("ws://", "http://")

    async def _page() -> dict[str, Any] | None:
        if chrome.poll() is not None:
            raise RuntimeError(f"Chromium exited early (rc={chrome.returncode})")
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=5.0) as hc:
                targets = (await hc.get(f"{http_base}/json/list")).json()
        except (httpx.HTTPError, ValueError):
            return None
        found = next((t for t in targets if t.get("type") == "page"), None)
        return dict(found) if isinstance(found, dict) else None

    page = cast(
        dict[str, Any],
        await wait_until(_page, timeout_sec=30.0, desc="chromium page"),
    )
    async with websockets.connect(
        page["webSocketDebuggerUrl"], max_size=32 * 1024 * 1024
    ) as ws:
        cdp = _Cdp(ws)
        await cdp.call("Page.enable")
        await cdp.call("Runtime.enable")
        await cdp.call("Network.enable")
        await cdp.call(
            "Network.setCookie",
            {
                "name": "nika_session",
                "value": cookie.split("=", 1)[1],
                "url": base,
                "httpOnly": True,
            },
        )
        await cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False},
        )
        await cdp.call(
            "Emulation.setEmulatedMedia",
            {
                "features": [
                    {"name": "hover", "value": "hover"},
                    {"name": "pointer", "value": "fine"},
                    {"name": "any-hover", "value": "hover"},
                    {"name": "any-pointer", "value": "fine"},
                ]
            },
        )
        out: dict[str, Any] = {}

        # ---- Case A: opening a titled-by-first-prompt session keeps its title ----
        prev_origin = await cdp.eval("performance.timeOrigin")
        await cdp.call("Page.navigate", {"url": base})
        await _wait_new_document(cdp, prev_origin)
        await cdp.eval(_RECORDER_JS)
        await _wait_expr(
            cdp,
            f"Boolean(document.querySelector('#threadList [data-thread-key=\"{T_TITLED}\"]'))",
        )
        await _settle_frames(cdp)
        out["a_before"] = await cdp.eval(_row_title_js(T_TITLED))
        await cdp.eval(
            "document.querySelector("
            f"'#threadList [data-thread-key=\"{T_TITLED}\"]').click(); true"
        )
        await _wait_expr(
            cdp,
            "window.__nikaFetch.some((e) => e.url.includes('/history')"
            " && !e.url.includes('agents_only')"
            f" && decodeURIComponent(e.url).includes('{T_TITLED}'))",
        )
        await _settle_frames(cdp)
        out["a_after"] = await cdp.eval(
            "(() => {"
            "  const row = document.querySelector("
            f"    '#threadList [data-thread-key=\"{T_TITLED}\"]');"
            "  const hit = window.__nikaFetch.filter((e) => e.url.includes('/history')"
            "    && !e.url.includes('agents_only')"
            f"    && decodeURIComponent(e.url).includes('{T_TITLED}')).pop();"
            "  return {"
            "    sidebar: row ? (row.querySelector('.th-title')?.textContent || '') : '',"
            "    titlebar: document.getElementById('threadTitleBtn').textContent,"
            "    payloadTitle: hit?.thread?.title || '',"
            "    payloadCustom: hit?.thread?.custom_title || '',"
            "    historyStatus: hit?.status || 0,"
            "  };"
            "})()"
        )

        # ---- Case B: rename an optimistic in-group session before it is persisted ----
        await cdp.eval(
            "(() => {"
            "  const head = [...document.querySelectorAll('#threadList .th-group-head')]"
            f"    .find((h) => (h.textContent || '').includes('{TITLE_GROUP}'));"
            "  if (!head) return '';"
            "  head.querySelector('.th-group-new').click();"
            "  return 'clicked';"
            "})()"
        )
        new_tk = await _wait_expr(
            cdp,
            "(() => {"
            "  const rows = [...document.querySelectorAll('#threadList .thread-item')];"
            f"  const opt = rows.find((r) => r.dataset.threadKey !== '{T_TITLED}'"
            "    && (r.querySelector('.th-title')?.textContent || '').includes('web/'));"
            "  return opt ? opt.dataset.threadKey : '';"
            "})()",
        )
        out["new_tk"] = new_tk
        out["b_optimistic"] = await cdp.eval(_row_title_js(new_tk))
        await cdp.eval(
            "(async () => {"
            "  const row = document.querySelector("
            f"    '#threadList [data-thread-key=\"{new_tk}\"');"
            "  row.querySelector('.th-rename-btn').click();"
            "  const input = row.querySelector('.th-rename-input');"
            f"  input.value = '{RENAMED_TITLE}';"
            "  input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));"
            "  return true;"
            "})()"
        )
        await _wait_expr(
            cdp,
            "window.__nikaFetch.some((e) => e.method === 'PUT'"
            f" && decodeURIComponent(e.url).includes('{new_tk}'))",
        )
        await _settle_frames(cdp)
        out["b_renamed"] = await cdp.eval(
            "(() => ({"
            "  sidebar: " + _row_title_js(new_tk) + ","
            "  titlebar: document.getElementById('threadTitleBtn').textContent,"
            "  put: (window.__nikaFetch.filter((e) => e.method === 'PUT')"
            "    .pop() || {}).status || 0,"
            "}))()"
        )

        # First message lands on the same key: composer send, same wire call as a user.
        await cdp.eval(
            "(() => {"
            "  const input = document.getElementById('msgInput');"
            "  input.value = '首条消息内容';"
            "  input.dispatchEvent(new Event('input', { bubbles: true }));"
            "  document.getElementById('sendBtn').click();"
            "  return true;"
            "})()"
        )
        await cdp.eval(
            "(async () => {"
            "  for (let i = 0; i < 60; i += 1) {"
            "    if (window.__nikaFetch.some((e) => e.url.includes('/messages'))) return true;"
            "    await new Promise((r) => setTimeout(r, 100));"
            "  }"
            "  return false;"
            "})()"
        )
        sent_status = await cdp.eval(
            "(window.__nikaFetch.filter((e) => e.url.includes('/messages')).pop() || {})"
            ".status || 0"
        )
        if not (200 <= int(sent_status or 0) < 300):
            sent_status = await cdp.eval(
                "(async () => {"
                f"  const r = await fetch('/api/threads/' + encodeURIComponent('{new_tk}')"
                "    + '/messages', {"
                "      method: 'POST',"
                "      headers: { 'Content-Type': 'application/json' },"
                "      body: JSON.stringify({"
                "        text: '首条消息内容', specialist: 'main', workspace: null,"
                "        device: 'local', attachment_ids: [], send_mode: 'queue',"
                "      }),"
                "    });"
                "  return r.status;"
                "})()"
            )
        out["sentStatus"] = sent_status
        await _settle_frames(cdp)
        out["b_after_send"] = await cdp.eval(
            "(() => ({"
            "  sidebar: " + _row_title_js(new_tk) + ","
            "  titlebar: document.getElementById('threadTitleBtn').textContent,"
            "}))()"
        )

        # Full reload: the name must come back from the database, not from memory.
        prev_origin = await cdp.eval("performance.timeOrigin")
        await cdp.call("Page.reload")
        await _wait_new_document(cdp, prev_origin)
        await cdp.eval(_RECORDER_JS)
        await _wait_expr(
            cdp,
            "Boolean(document.querySelector("
            f"  '#threadList [data-thread-key=\"{new_tk}\"]'))",
        )
        await _settle_frames(cdp)
        out["b_after_reload"] = await cdp.eval(_row_title_js(new_tk))
        out["b_api_row"] = await cdp.eval(
            "(async () => {"
            "  const r = await fetch('/api/threads');"
            "  const data = await r.json();"
            f"  const row = (data.threads || []).find((t) => t.thread_key === '{new_tk}');"
            "  return row ? { title: row.title, custom_title: row.custom_title,"
            "    group_id: row.group_id } : null;"
            "})()"
        )
        # Re-open the session after the reload and take a fresh (cache-busted)
        # /history sample so both the payload and the chrome are covered.
        await cdp.eval(
            "document.querySelector("
            f"  '#threadList [data-thread-key=\"{new_tk}\"]').click(); true"
        )
        await _wait_expr(
            cdp,
            f"document.getElementById('threadTitleBtn').textContent === '{RENAMED_TITLE}'"
            f" && (document.querySelector('#threadList [data-thread-key=\"{new_tk}\"]')"
            "   ?.querySelector('.th-title')?.textContent || '').includes('"
            + RENAMED_TITLE + "')",
        )
        out["b_opened"] = await cdp.eval(
            "(async () => {"
            f"  const url = '/api/threads/' + encodeURIComponent('{new_tk}')"
            "    + '/history?nocache=' + Date.now();"
            "  const r = await fetch(url);"
            "  const data = await r.json();"
            "  return {"
            "    status: r.status,"
            "    titlebar: document.getElementById('threadTitleBtn').textContent,"
            "    sidebar: " + _row_title_js(new_tk) + ","
            "    payloadTitle: data?.thread?.title || '',"
            "    payloadCustom: data?.thread?.custom_title || '',"
            "  };"
            "})()"
        )
        return out


@pytest.mark.skipif(not BROWSER, reason="headless Chromium/Chrome unavailable")
def test_sidebar_title_survives_open_and_optimistic_rename(tmp_path: Path) -> None:
    port_file = tmp_path / "port.txt"
    env = os.environ.copy()
    env["PYTHONPATH"] = REPO_SRC
    env["NIKA_HOME"] = str(tmp_path / "nika_home")
    cfg = {
        "password": PASSWORD,
        "t_titled": T_TITLED,
        "prompt": TITLED_PROMPT,
        "group": TITLE_GROUP,
    }
    log_path = tmp_path / "title-server.log"
    with log_path.open("w", encoding="utf-8") as log_file:
        server = subprocess.Popen(
            [
                sys.executable, "-c", _TITLE_SERVER_SCRIPT,
                str(tmp_path / "titles.sqlite"), str(port_file), json.dumps(cfg),
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=log_file,
            text=True,
            start_new_session=True,
        )
    chrome: subprocess.Popen[str] | None = None
    try:
        def _port_ready() -> int | None:
            if server.poll() is not None:
                raise RuntimeError(
                    f"title server exited (rc={server.returncode}): "
                    + log_path.read_text(encoding="utf-8")[-2000:]
                )
            return int(port_file.read_text(encoding="utf-8")) if port_file.exists() else None

        port = asyncio.run(wait_until(_port_ready, timeout_sec=20.0, desc="http port"))
        chrome, ws_url = spawn_chromium(
            tmp_path / "chrome-profile",
            window_size="1440,900",
            extra_args=(
                "--blink-settings=primaryHoverType=2,availableHoverTypes=2,"
                "primaryPointerType=4,availablePointerTypes=4",
            ),
        )
        out = asyncio.run(_collect_titles(f"http://127.0.0.1:{port}/", ws_url, chrome, cfg))
    finally:
        if chrome is not None and chrome.poll() is None:
            os.killpg(chrome.pid, signal.SIGKILL)
            chrome.wait()
        if server.poll() is None:
            os.killpg(server.pid, signal.SIGKILL)
        server.wait()

    # Case A: compact /history carries the first-prompt title, so clicking a row
    # must not rewrite it to `web/<ts>`.
    a_after = out["a_after"]
    assert TITLED_PROMPT in out["a_before"], out["a_before"]
    assert out["a_before"].startswith("○ "), out["a_before"]
    assert a_after["historyStatus"] in (200, 304), a_after
    assert TITLED_PROMPT in a_after["payloadTitle"], a_after
    assert a_after["payloadTitle"] != T_TITLED, a_after
    assert TITLED_PROMPT in a_after["sidebar"], a_after
    assert T_TITLED not in a_after["sidebar"], a_after
    assert "web/" not in a_after["sidebar"], a_after
    assert a_after["titlebar"].startswith(TITLED_PROMPT), a_after

    # Case B: renaming the optimistic row must persist and survive reload + open.
    new_tk = str(out["new_tk"])
    assert new_tk.startswith("web:"), out
    assert out["b_optimistic"].startswith("○ web/"), out["b_optimistic"]
    assert out["b_renamed"]["put"] == 200, out["b_renamed"]
    assert RENAMED_TITLE in out["b_renamed"]["sidebar"], out["b_renamed"]
    assert out["b_renamed"]["titlebar"] == RENAMED_TITLE, out["b_renamed"]
    assert 200 <= int(out["sentStatus"]) < 300, out["sentStatus"]
    assert RENAMED_TITLE in out["b_after_send"]["sidebar"], out["b_after_send"]
    assert out["b_after_send"]["titlebar"] == RENAMED_TITLE, out["b_after_send"]
    assert RENAMED_TITLE in out["b_after_reload"], out["b_after_reload"]
    assert out["b_api_row"] is not None, out
    assert out["b_api_row"]["custom_title"] == RENAMED_TITLE, out["b_api_row"]
    assert out["b_api_row"]["title"] == RENAMED_TITLE, out["b_api_row"]
    assert out["b_opened"]["payloadCustom"] == RENAMED_TITLE, out["b_opened"]
    assert out["b_opened"]["payloadTitle"] == RENAMED_TITLE, out["b_opened"]
    assert out["b_opened"]["titlebar"] == RENAMED_TITLE, out["b_opened"]
    assert RENAMED_TITLE in out["b_opened"]["sidebar"], out["b_opened"]


def test_history_thread_merge_keeps_local_title_when_payload_is_uninformative() -> None:
    out = run_web_module(
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const tk = 'web:1797506660258';\n"
        "const seed = (row) => {\n"
        "  const m = new ThreadListModel();\n"
        "  m.setThreads([{ thread_key: tk, source: 'web', workspace: '',\n"
        "    updated_at: '', archived_at: null, ...row }]);\n"
        "  return m;\n"
        "};\n"
        "const r = {};\n"
        "let m = seed({ title: '自动标题', custom_title: '' });\n"
        "m.applyHistoryThread({ thread_key: tk, title: tk, custom_title: '' });\n"
        "r.keyFallback = [m.titleFor(tk), m.byKey.get(tk).title, m.localTitles[tk] || ''];\n"
        "m = seed({ title: '自动标题', custom_title: '' });\n"
        "m.applyHistoryThread({ thread_key: tk, title: '', custom_title: '' });\n"
        "r.emptyPayload = m.titleFor(tk);\n"
        "m = seed({ title: '旧标题', custom_title: '' });\n"
        "m.applyHistoryThread({ thread_key: tk, title: '新自动标题', custom_title: '' });\n"
        "r.informative = [m.titleFor(tk), m.localTitles[tk] || ''];\n"
        "m = seed({ title: '自定义', custom_title: '自定义' });\n"
        "m.applyHistoryThread({ thread_key: tk, title: '自动标题', custom_title: '' });\n"
        "r.clearedCustom = [m.titleFor(tk), m.byKey.get(tk).custom_title];\n"
        "m = new ThreadListModel();\n"
        "m.applyHistoryThread({ thread_key: tk, title: tk, custom_title: '' });\n"
        "r.unknown = [m.titleFor(tk), m.localTitles[tk] || ''];\n"
        "process.stdout.write(JSON.stringify(r));"
    )
    assert out["keyFallback"] == ["自动标题", "自动标题", ""]
    assert out["emptyPayload"] == "自动标题"
    assert out["informative"] == ["新自动标题", "新自动标题"]
    assert out["clearedCustom"] == ["自动标题", ""]
    assert out["unknown"] == ["web/1797506660258", ""]


def _login_cookie(base: str) -> str:
    req = urllib.request.Request(
        f"{base}auth/login",
        data=json.dumps({"password": PASSWORD}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return str(resp.headers["Set-Cookie"]).split(";", 1)[0]


async def _collect(base: str, browser_ws: str, chrome: subprocess.Popen[str]) -> dict[str, Any]:
    cookie = await asyncio.to_thread(_login_cookie, base)
    http_base = browser_ws.split("/devtools/", 1)[0].replace("ws://", "http://")

    async def _page() -> dict[str, Any] | None:
        if chrome.poll() is not None:
            raise RuntimeError(f"Chromium exited early (rc={chrome.returncode})")
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=5.0) as hc:
                targets = (await hc.get(f"{http_base}/json/list")).json()
        except (httpx.HTTPError, ValueError):
            return None
        found = next((t for t in targets if t.get("type") == "page"), None)
        return dict(found) if isinstance(found, dict) else None

    page = cast(dict[str, Any], await wait_until(_page, timeout_sec=30.0, desc="chromium page"))
    async with websockets.connect(page["webSocketDebuggerUrl"], max_size=32 * 1024 * 1024) as ws:
        cdp = _Cdp(ws)
        await cdp.call("Page.enable")
        await cdp.call("Runtime.enable")
        await cdp.call("Network.enable")
        await cdp.call(
            "Network.setCookie",
            {"name": "nika_session", "value": cookie.split("=", 1)[1], "url": base, "httpOnly": True},
        )
        out: dict[str, Any] = {"desktop": {}, "mobile": {}}

        desktop_media = [
            {"name": "hover", "value": "hover"},
            {"name": "pointer", "value": "fine"},
            {"name": "any-hover", "value": "hover"},
            {"name": "any-pointer", "value": "fine"},
        ]
        mobile_media = [
            {"name": "hover", "value": "none"},
            {"name": "pointer", "value": "coarse"},
            {"name": "any-hover", "value": "none"},
            {"name": "any-pointer", "value": "coarse"},
        ]

        for vw, vh in ((1440, 900), (1024, 768), (800, 800), (768, 800), (1920, 1080)):
            await cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": vw, "height": vh, "deviceScaleFactor": 1, "mobile": False},
            )
            # Do NOT call setTouchEmulationEnabled(False) here: on Linux headless it
            # explicitly resets emulated pointer/hover to none; the launch flag below
            # already provides fine/hover capabilities for the desktop pass.
            await cdp.call("Emulation.setEmulatedMedia", {"features": desktop_media})
            if vw == 1440:
                prev_origin = await cdp.eval("performance.timeOrigin")
                await cdp.call("Page.navigate", {"url": f"{base}#{urllib.parse.quote(T_MULTI)}"})
                await _wait_new_document(cdp, prev_origin)
                await _wait_expr(cdp, "document.querySelectorAll('#threadList .thread-item').length >= 3")
                await cdp.eval("document.getElementById('archToggleBtn')?.click(); true")
                await _wait_expr(cdp, f"Boolean(document.querySelector('#threadList [data-thread-key=\"{T_ARCHIVED}\"]'))")
                await cdp.eval(f"document.querySelector('#threadList [data-thread-key=\"{T_MULTI}\"]')?.dispatchEvent(new MouseEvent('mouseover', {{ bubbles: true }})); true")
            else:
                await _wait_expr(cdp, f"window.innerWidth === {vw}")
            # Linux headless has no native pointer; verify hover media emulation took effect.
            await _wait_expr(cdp, "matchMedia('(hover: hover) and (pointer: fine)').matches")
            await _settle_frames(cdp)
            out["desktop"][str(vw)] = await cdp.eval(_MEASURE_SIDEBAR_JS)

        for vw, vh in ((390, 844), (360, 740), (320, 640)):
            await cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": vw, "height": vh, "deviceScaleFactor": 2, "mobile": True},
            )
            await cdp.call(
                "Emulation.setTouchEmulationEnabled",
                {"enabled": True, "maxTouchPoints": 1},
            )
            await cdp.call("Emulation.setEmulatedMedia", {"features": mobile_media})
            if vw == 390:
                # Cold mobile boot: reload (same-URL Page.navigate can be a no-op).
                prev_origin = await cdp.eval("performance.timeOrigin")
                await cdp.call("Page.reload")
                await _wait_new_document(cdp, prev_origin)
                await cdp.eval("document.getElementById('mobileNavBtn')?.click(); true")
                await _wait_expr(cdp, "document.querySelectorAll('#mThreadList .thread-item').length >= 3")
                await cdp.eval("document.getElementById('mArchToggleBtn')?.click(); true")
                await _wait_expr(cdp, f"Boolean(document.querySelector('#mThreadList [data-thread-key=\"{T_ARCHIVED}\"]'))")
                await _wait_expr(cdp, "document.querySelector('#mobileSessions .m-head').getBoundingClientRect().left < 0.5")
            else:
                await _wait_expr(cdp, f"window.innerWidth === {vw} && document.querySelector('#mobileSessions .m-head').getBoundingClientRect().right <= {vw} + 0.5")
            await _settle_frames(cdp)
            out["mobile"][str(vw)] = await cdp.eval(_MEASURE_MOBILE_JS)
        return out


@pytest.mark.skipif(not BROWSER, reason="headless Chromium/Chrome unavailable")
def test_sidebar_responsive_geometry_desktop_and_mobile(tmp_path: Path) -> None:
    port_file = tmp_path / "port.txt"
    env = os.environ.copy()
    env["PYTHONPATH"] = REPO_SRC
    env["NIKA_HOME"] = str(tmp_path / "nika_home")
    cfg = json.dumps(
        {
            "password": PASSWORD,
            "t_multi": T_MULTI,
            "t_long": T_LONG,
            "t_grouped": T_GROUPED,
            "t_arch": T_ARCHIVED,
            "long_ws": LONG_WS,
        }
    )
    server = subprocess.Popen(
        [sys.executable, "-c", _SERVER_SCRIPT, str(tmp_path / "db.sqlite"), str(port_file), cfg],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    chrome: subprocess.Popen[str] | None = None
    try:
        def _port_ready() -> int | None:
            if server.poll() is not None:
                raise RuntimeError(server.stderr.read() if server.stderr else "server died")
            return int(port_file.read_text(encoding="utf-8")) if port_file.exists() else None

        port = asyncio.run(wait_until(_port_ready, timeout_sec=20.0, desc="http port"))
        # Linux headless has no pointing device (hover:none / pointer:none) and
        # Chrome's setEmulatedMedia does not override hover/pointer; give the
        # browser a real fine-pointer capability so desktop hover controls render.
        chrome, ws_url = spawn_chromium(
            tmp_path / "chrome-profile",
            window_size="1440,900",
            extra_args=(
                "--blink-settings=primaryHoverType=2,availableHoverTypes=2,"
                "primaryPointerType=4,availablePointerTypes=4",
            ),
        )
        out = asyncio.run(_collect(f"http://127.0.0.1:{port}/", ws_url, chrome))
    finally:
        if chrome is not None and chrome.poll() is None:
            os.killpg(chrome.pid, signal.SIGKILL)
            chrome.wait()
        if server.poll() is None:
            os.killpg(server.pid, signal.SIGKILL)
        server.wait()

    for vw, d in out["desktop"].items():
        _assert_desktop(int(vw), d)
    for vw, m in out["mobile"].items():
        _assert_mobile(int(vw), m)


def _assert_desktop(vw: int, d: dict[str, Any]) -> None:
    ctx = f"desktop {vw}"
    assert d["sideOverflow"] is False, (ctx, d["side"])
    assert d["headOverflow"] is False, (ctx, d["head"], d["brand"], d["searchBox"])
    head_left = d["head"]["left"] + d["head"]["padL"]
    head_right = d["head"]["right"] - d["head"]["padR"]
    for part in (d["brand"], d["searchBox"]):
        assert part["left"] >= head_left - 0.5 and part["right"] <= head_right + 0.5, (ctx, ".side-head child outside padding", part, d["head"])
        assert part["scrollW"] <= part["clientW"] + 1, (ctx, ".side-head child clipped", part)
    assert d["scrollOverflow"] is False, ctx
    assert d["footOverflow"] is False, (ctx, d["foot"])
    for item in d["footItems"]:
        assert item["insidePadding"], (ctx, item["id"], item["left"], item["right"], d["foot"])
        assert item["insideSidebar"], (ctx, item["id"], item["right"], d["side"]["right"])
        assert item["noClip"], (ctx, item["id"], item["scrollW"], item["clientW"])
        for seg in item["segs"]:
            assert seg["ariaLabel"], (ctx, "theme-seg missing aria-label", seg)
    for prev, nxt in zip(d["footItems"], d["footItems"][1:], strict=False):
        assert prev["right"] <= nxt["left"] + 0.5, (ctx, "side-foot overlap", prev["id"], nxt["id"])
    theme_item = next(it for it in d["footItems"] if it["id"] == "themeDots")
    assert all(s["labelVisible"] == (vw >= 1680) for s in theme_item["segs"]), (ctx, theme_item["segs"])
    assert d["secTitle"]["scrollW"] <= d["secTitle"]["clientW"] + 1, (ctx, "side-sec-title overflow", d["secTitle"])
    for g in d["groupHeads"]:
        assert g["scrollW"] <= g["clientW"] + 1, (ctx, "group head overflow", g)
        assert g["name"]["whiteSpace"] == "nowrap", (ctx, g["name"])
        assert g["name"]["textOverflow"] == "ellipsis", (ctx, g["name"])
    assert len(d["rows"]) >= 4, (ctx, len(d["rows"]))
    for row in d["rows"]:
        assert row["metaLines"] == 1, (ctx, row["key"], row["meta"]["h"], row["left"]["text"])
        assert row["leftLines"] == 1, (ctx, row["key"], row["left"]["h"])
        assert row["timeClipped"] is False, (ctx, row["key"], row["right"], row["meta"])
        assert row["actClipped"] is False, (ctx, row["key"], "activity status truncated", row["act"])
        assert row["left"]["whiteSpace"] == "nowrap", (ctx, row["key"])
        assert row["left"]["textOverflow"] == "ellipsis", (ctx, row["key"])
        assert row["right"]["flexShrink"] == "0", (ctx, row["key"])
        assert row["right"]["whiteSpace"] == "nowrap", (ctx, row["key"])
        assert "tabular-nums" in row["right"]["fontVariantNumeric"], (ctx, row["key"])
        if row["act"]["display"] != "none":
            assert row["act"]["left"] - row["left"]["right"] >= 7.5, (ctx, row["key"], "src/act gap collapsed")
            assert row["right"]["left"] - row["act"]["right"] >= 7.5, (ctx, row["key"], "act/time gap collapsed")
        assert row["h"] <= 60, (ctx, row["key"], row["h"], row["title"], row["meta"])
        assert row["fork"] and row["fork"]["display"] != "none" and row["fork"]["w"] > 0, (ctx, row["key"], "desktop hover actions hidden", row["fork"])
        title_text_right = row["title"]["right"] - row["title"]["padR"]
        assert title_text_right <= row["fork"]["left"] + 0.5, (ctx, row["key"], "title overlaps hover actions")

    by_key = {r["key"]: r for r in d["rows"]}
    multi = by_key[T_MULTI]
    assert multi["act"]["text"] == "coder +2 运行中", (ctx, multi["act"])
    assert "top_talent" not in multi["left"]["text"], (ctx, multi["left"]["text"])
    assert "coder,eval,top_talent" in multi["rowTitle"], (ctx, multi["rowTitle"])
    assert "coder,eval,top_talent" in multi["rowAria"], (ctx, multi["rowAria"])
    long_row = by_key[T_LONG]
    assert long_row["left"]["scrollW"] > long_row["left"]["clientW"], (ctx, "long workspace not ellipsized", long_row["left"])
    assert long_row["act"]["text"] == "doc_research 运行中", (ctx, long_row["act"])


def _assert_mobile(vw: int, m: dict[str, Any]) -> None:
    ctx = f"mobile {vw}"
    assert m["pageOverflow"] is False, (ctx, m["pageOverflow"])
    assert m["headOverflow"] is False, (ctx, m["head"])
    for item in m["headItems"]:
        assert item["inside"], (ctx, item)
        if item["isButton"]:
            assert item["h"] >= 36, (ctx, "mobile header target too short", item)
    for row in m["rows"]:
        assert row["metaLines"] == 1, (ctx, row["key"], row["meta"])
        assert row["timeClipped"] is False, (ctx, row["key"], row["right"])
        assert row["actClipped"] is False, (ctx, row["key"], "activity status truncated", row["act"])
        if row["act"]["display"] != "none":
            assert row["act"]["left"] - row["left"]["right"] >= 7.5, (ctx, row["key"], "src/act gap collapsed")
            assert row["right"]["left"] - row["act"]["right"] >= 7.5, (ctx, row["key"], "act/time gap collapsed")
        assert row["menuHitsTime"] is False, (ctx, row["key"], "⋯ hit target overlaps timestamp", row["menu"], row["right"])
        assert row["menuHitsAct"] is False, (ctx, row["key"], "⋯ hit target overlaps activity", row["menu"], row["act"])
