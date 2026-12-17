"""Real Chromium CDP checks for the top-bar DispatchBoard capsule + popover.

Covers 1440x900 desktop, 1280x800 narrow desktop, and 390x844 mobile:
- Capsule stays visible at the top while #feed is scrolled to the bottom.
- Opening/closing the non-modal popover never moves #feed.scrollTop.
- Popover stays inside the viewport with no horizontal page overflow.
- Active tasks sit above a collapsed settled summary toggle.
- Clicking a row closes the popover and scrolls the DispatchCard into view.
- Escape closes the popover and returns focus to the capsule.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, NamedTuple, cast

import httpx
import pytest

from tests.support import REPO_ROOT
from tests.support.browser import chromium_bin, spawn_chromium
from tests.support.wait import wait_until

PASSWORD = "popover-cdp-pass"
THREAD_KEY = "web:popover-seed"
REPO_SRC = str(REPO_ROOT / "src")

_SERVER_SCRIPT = r"""
import asyncio
import hashlib
import json
import socket
import sys
from pathlib import Path

import uvicorn
from nika.contracts import (
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    TaskKind,
    TaskStatus,
)
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import ChildTaskSpec
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app

db_path, password, tk, port_file = sys.argv[1:5]


async def main() -> None:
    ledger = NikaLedger(Path(db_path))
    bus = OutputEventBus(ledger)
    salt = b"\x22" * 16
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 1)
    auth = SingleUserAuth(password_hash=f"pbkdf2_sha256$1${salt.hex()}${digest.hex()}")
    deps = HttpDaemonDeps(
        ledger=ledger,
        event_bus=bus,
        auth=auth,
        feishu_adapter=FeishuAdapter(scheduler=None, allowlist=frozenset()),
    )

    async def emit(task_id: str, session_id: str, specialist: str, kind: str, payload: dict) -> None:
        await bus.emit(
            thread_key=tk,
            task_id=task_id,
            session_id=session_id,
            specialist=specialist,
            kind=kind,
            payload=payload,
        )

    await ledger.ensure_thread(thread_key="web:popover-empty", source="web")
    first_parent = ""
    for idx in range(12):
        prompt = f"第 {idx + 1} 轮需求讨论"
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id=f"{tk}:e{idx}",
                source=IngressSource.WEB,
                thread_key=tk,
                prompt=prompt,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        task = dec.task
        await ledger.mark_task_running(task.task_id)
        await emit(
            task.task_id,
            task.session_id,
            "main",
            "task_started",
            {"prompt": prompt, "kind": "ingress", "status": "running"},
        )
        if idx == 0:
            first_parent = task.task_id
            answer = "已派出多个分身并行处理，后续轮次填充长对话用于滚动测试。"
        else:
            answer = "\n\n".join(
                f"### 段落 {idx}-{p}\n\n这是一段用于撑高会话滚动区域的技术分析内容，"
                f"包含实现细节、边界条件与回归验证结论（轮次 {idx}，段落 {p}）。"
                for p in range(14)
            )
        await emit(task.task_id, task.session_id, "main", "final", {"text": answer, "alert_reason": "done"})
        await ledger.settle_delivered(task.task_id, f"fm_{idx}", "ok")
        if idx == 0:
            await seed_dispatches(ledger, emit, tk, first_parent)

    app = create_http_app(deps)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    Path(port_file).write_text(str(port), encoding="utf-8")
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    try:
        await server.serve(sockets=[sock])
    finally:
        await ledger.close()


async def seed_dispatches(ledger, emit, tk, parent_id) -> None:
    specs = [
        ("done_early", "coder", TaskStatus.DONE, "done", "重构任务面板完成"),
        ("failed_early", "top_talent", TaskStatus.FAILED, "failed", "外部依赖超时"),
        ("done_second", "eval", TaskStatus.DONE, "done", "盲审通过"),
        ("run_live", "coder", None, "", "实现胶囊浮层交互"),
        ("queue_live", "eval", None, "", "等待独立验证"),
    ]
    for key, spec, final_status, report_status, goal in specs:
        child = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=parent_id,
                origin_event_id=f"ev_{key}",
                origin_call_id=f"call_{key}",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist=spec,
                depth=1,
                prompt=goal,
                async_wait=True,
            )
        )
        await emit(
            child.task_id,
            child.session_id,
            spec,
            "task_started",
            {
                "kind": "dispatch",
                "status": "queued",
                "sender_specialist": "main",
                "dispatch": {"goal": goal, "mode": "async"},
            },
        )
        if final_status is None and key == "run_live":
            await ledger.mark_task_running(child.task_id)
            await emit(child.task_id, child.session_id, spec, "state_sync", {"state": "running"})
        elif final_status is not None:
            await ledger.mark_task_running(child.task_id)
            if final_status == TaskStatus.DONE:
                await ledger.record_report(child.task_id, ReportStatus.DONE, f"{spec}：{goal}")
                await ledger.set_task_status(child.task_id, final_status)
                await emit(
                    child.task_id,
                    child.session_id,
                    spec,
                    "agent_report",
                    {
                        "text": f"{spec}：{goal}",
                        "report_status": report_status,
                        "alert_reason": final_status.value,
                    },
                )
            else:
                await ledger.set_task_status(child.task_id, final_status)
                await emit(
                    child.task_id,
                    child.session_id,
                    spec,
                    "error",
                    {"message": goal, "alert_reason": "failed"},
                )
            await emit(
                child.task_id,
                child.session_id,
                spec,
                "state_sync",
                {"state": final_status.value},
            )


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
    try:
        async with asyncio.timeout(timeout_sec):
            while True:
                val = await cdp.eval(expr)
                if val:
                    return val
                await asyncio.sleep(0.1)
    except TimeoutError as exc:
        snap = await cdp.eval(
            "({ hash: location.hash, appCls: document.getElementById('appView')?.className, "
            "barCls: document.getElementById('agentBar')?.className, "
            "dockCls: document.getElementById('dispatchBoardDock')?.className, "
            "rows: document.querySelectorAll('.dispatch-board-row').length, "
            "projections: document.querySelectorAll('.turn.is-dispatch-projection').length, "
            "turns: [...document.querySelectorAll('.turn')].map((t) => [t.dataset.taskId, t.className]), "
            "boardKeys: [...(window.__app?.feed?.board?.items?.keys() || [])] })"
        )
        msg = f"timed out waiting for: {expr}; page={snap}"
        raise AssertionError(msg) from exc
    raise AssertionError(f"timed out waiting for: {expr}")


def _login_cookie(base: str) -> str:
    req = urllib.request.Request(
        f"{base}auth/login",
        data=json.dumps({"password": PASSWORD}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return str(resp.headers["Set-Cookie"]).split(";", 1)[0]


_VIEWPORT_SNAPSHOT_JS = r"""
(async () => {
  const feed = document.getElementById('feed');
  for (let i = 0; i < 6; i += 1) {
    feed.scrollTop = feed.scrollHeight;
    await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
    if (Math.abs((feed.scrollHeight - feed.clientHeight) - feed.scrollTop) <= 2) break;
  }
  const feedMaxTopAtBottom = feed.scrollHeight - feed.clientHeight;
  const head = document.querySelector('.dispatch-board-head');
  const board = document.querySelector('.dispatch-board');
  const dock = document.getElementById('dispatchBoardDock');
  const strip = document.querySelector('.agent-strip');
  const bar = document.getElementById('agentBar');
  const hr = head.getBoundingClientRect();
  const sr = strip.getBoundingClientRect();
  const br = bar.getBoundingClientRect();
  const topAtBottom = feed.scrollTop;
  head.click();
  await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
  const topAfterOpen = feed.scrollTop;
  const pop = document.querySelector('.dispatch-board-popover');
  const pr = pop.getBoundingClientRect();
  const activeTexts = [...document.querySelectorAll('.dispatch-board-active .dispatch-board-row')]
    .map((el) => el.textContent);
  const settledList = document.querySelector('.dispatch-board-settled-list');
  const settledToggle = document.querySelector('.dispatch-board-settled-toggle');
  const settledHiddenInitially = settledList.classList.contains('hidden');
  const settledToggleText = settledToggle.textContent;
  settledToggle.click();
  const settledCountAfterExpand = settledList.querySelectorAll('.dispatch-board-row').length;

  // Click the first active row: popover must close and locate its card.
  const firstRow = document.querySelector('.dispatch-board-active .dispatch-board-row');
  const targetId = firstRow.dataset.taskId;
  firstRow.click();
  const popHiddenAfterRow = pop.classList.contains('hidden');
  const cardLocatedClass = Boolean(document.querySelector('.dispatch-card.is-located'));
  await new Promise((resolve) => {
    let last = feed.scrollTop;
    let stable = 0;
    const deadline = performance.now() + 6000;
    const tick = () => {
      if (Math.abs(feed.scrollTop - last) < 1) stable += 1;
      else stable = 0;
      last = feed.scrollTop;
      if (stable >= 6 || performance.now() > deadline) resolve();
      else requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  });
  const card = document.querySelector(`.turn[data-task-id="${targetId}"] .dispatch-card`)
    || document.querySelector(`.turn[data-task-id="${targetId}"]`);
  const cr = card ? card.getBoundingClientRect() : null;
  const fr = feed.getBoundingClientRect();

  // Re-open at a fixed mid-conversation scroll offset and press Escape via CDP.
  feed.scrollTop = 2400;
  await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
  feed.scrollTop = 2400;
  await new Promise((r) => requestAnimationFrame(r));
  const topBeforeReopen = feed.scrollTop;
  const stopConfirm = document.getElementById('stopConfirmBar');
  stopConfirm.classList.remove('hidden');
  head.click();
  await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
  const topAfterReopen = feed.scrollTop;
  const stopBtn = document.querySelector('.dispatch-board-stop:not(.hidden)');
  if (stopBtn) stopBtn.focus();
  return {
    vw: window.innerWidth,
    vh: window.innerHeight,
    docScrollWidth: document.documentElement.scrollWidth,
    feedScrollable: feed.scrollHeight > feed.clientHeight * 2,
    topAtBottom,
    feedAtBottom: Math.abs(feedMaxTopAtBottom - topAtBottom) <= 4,
    boardOutsideFeed: !feed.contains(board),
    boardInDock: dock.contains(board),
    stripSharesRowWithAgentBar: Math.abs(sr.top - br.top) < 4 && sr.bottom > hr.top && sr.top < hr.bottom,
    capsuleRightOfAgentBar: hr.left >= br.right - 1,
    capsuleVisibleAtTop: hr.top >= 0 && hr.bottom <= 140 && hr.right <= window.innerWidth,
    expandedAfterClick: head.getAttribute('aria-expanded'),
    topAfterOpen,
    openKeptScrollTop: topAfterOpen === topAtBottom,
    feedNotInert: !feed.inert && !feed.hasAttribute('inert'),
    popRect: { top: pr.top, right: pr.right, bottom: pr.bottom, left: pr.left, width: pr.width, height: pr.height },
    popInsideViewport: pr.top >= 0 && pr.left >= 0 && pr.right <= window.innerWidth && pr.bottom <= window.innerHeight,
    noHorizontalOverflow: document.documentElement.scrollWidth <= window.innerWidth,
    activeTexts,
    settledHiddenInitially,
    settledToggleText,
    settledCountAfterExpand,
    boardStatuses: [...document.querySelectorAll('.dispatch-board-settled-list .dispatch-board-row')].map((r) => [r.querySelector('.dispatch-board-spec')?.textContent, r.dataset.status]),
    targetId,
    popHiddenAfterRow,
    cardRect: cr ? { top: cr.top, bottom: cr.bottom } : null,
    feedRect: { top: fr.top, bottom: fr.bottom },
    cardLocatedClass,
    topBeforeReopen,
    topAfterReopen,
    heightBeforeEscape: feed.scrollHeight,
    popOpenBeforeEscape: !pop.classList.contains('hidden'),
    capsuleWidth: hr.width,
    agentBarWidth: br.width,
    headAriaLabel: head.getAttribute('aria-label') || '',
    headShort: document.querySelector('.dispatch-board-stats')?.dataset.short || '',
    popMaxWidth: getComputedStyle(pop).maxWidth,
    stripOpenZIndex: getComputedStyle(strip).zIndex,
    settledToggleHeight: settledToggle.getBoundingClientRect().height,
    hasStopButton: Boolean(stopBtn),
  };
})()
"""


class _Viewport(NamedTuple):
    name: str
    width: int
    height: int
    touch: str
    outside_point: tuple[int, int]


_VIEWPORTS = (
    _Viewport("desktop1440", 1440, 900, "desktop", (24, 560)),
    _Viewport("narrow1280", 1280, 800, "desktop", (24, 560)),
    _Viewport("mobile390", 390, 844, "mobile", (20, 760)),
)


async def _open_viewport(cdp: _Cdp, base: str, vp: _Viewport) -> None:
    is_mobile = vp.touch == "mobile"
    await cdp.call(
        "Emulation.setDeviceMetricsOverride",
        {
            "width": vp.width,
            "height": vp.height,
            "deviceScaleFactor": 2 if is_mobile else 1,
            "mobile": is_mobile,
        },
    )
    await cdp.call("Emulation.setTouchEmulationEnabled", {"enabled": is_mobile})
    await cdp.call(
        "Emulation.setEmulatedMedia",
        {
            "features": [
                {"name": "hover", "value": "none" if is_mobile else "hover"},
                {"name": "pointer", "value": "coarse" if is_mobile else "fine"},
            ]
        },
    )
    await cdp.call("Page.navigate", {"url": "about:blank"})
    target = f"{base}#{urllib.parse.quote(THREAD_KEY)}"
    await cdp.call("Page.navigate", {"url": target})
    await _wait_expr(
        cdp,
        "document.querySelectorAll('.dispatch-board-row').length >= 5 "
        "&& document.querySelectorAll('.turn.is-dispatch-projection').length >= 5",
    )


async def _dispatch_key(cdp: _Cdp, key: str, code: int) -> None:
    for ev_type in ("keyDown", "keyUp"):
        await cdp.call(
            "Input.dispatchKeyEvent",
            {
                "type": ev_type,
                "key": key,
                "code": key,
                "windowsVirtualKeyCode": code,
            },
        )


async def _exercise_viewport(
    cdp: _Cdp, base: str, vp: _Viewport
) -> dict[str, Any]:
    await _open_viewport(cdp, base, vp)
    snap = await cdp.eval(_VIEWPORT_SNAPSHOT_JS)
    # Enter on the row's stop button must not be hijacked by row locate.
    await _dispatch_key(cdp, "Enter", 13)
    snap["afterStopEnter"] = await cdp.eval(_POP_AND_SCROLL_JS)
    await cdp.eval(
        "document.querySelector('.dispatch-board-head').focus(); true"
    )
    await _dispatch_key(cdp, "Escape", 27)
    snap["afterEscape"] = await cdp.eval(_AFTER_ESCAPE_JS)
    await cdp.eval(_HIDE_STOP_CONFIRM_JS)
    # Focus inside the panel when switching perspective returns to capsule.
    snap["afterTabSwitch"] = await _probe_tab_switch_focus(cdp)
    # Real pointer click outside the popover must close it without moving #feed.
    await cdp.eval(
        "document.querySelector('.dispatch-board-head').click(); true"
    )
    await _click_point(cdp, vp.outside_point)
    snap["afterOutsideClick"] = await cdp.eval(_POP_AND_SCROLL_JS)
    return cast(dict[str, Any], snap)


_POP_AND_SCROLL_JS = """(() => ({
  popOpen: !document.querySelector('.dispatch-board-popover').classList.contains('hidden'),
  popHidden: document.querySelector('.dispatch-board-popover').classList.contains('hidden'),
  scrollTop: document.getElementById('feed').scrollTop,
}))()"""

_AFTER_ESCAPE_JS = """(() => ({
  popHidden: document.querySelector('.dispatch-board-popover').classList.contains('hidden'),
  expanded: document.querySelector('.dispatch-board-head').getAttribute('aria-expanded'),
  focusOnCapsule: document.activeElement === document.querySelector('.dispatch-board-head'),
  scrollTop: document.getElementById('feed').scrollTop,
  scrollHeight: document.getElementById('feed').scrollHeight,
  stopConfirmStillVisible: !document.getElementById('stopConfirmBar').classList.contains('hidden'),
}))()"""

_HIDE_STOP_CONFIRM_JS = (
    "document.getElementById('stopConfirmBar').classList.add('hidden'); true"
)


async def _probe_tab_switch_focus(cdp: _Cdp) -> dict[str, Any]:
    await cdp.eval(
        "document.querySelector('.dispatch-board-head').click(); true"
    )
    await cdp.eval(
        "document.querySelector('.dispatch-board-active .dispatch-board-row')?.focus(); true"
    )
    await cdp.eval(
        "document.querySelector('#agentBar .agent-tab[data-agent=\"coder\"]')?.click(); true"
    )
    out = await cdp.eval(
        "({ onCapsule: document.activeElement === document.querySelector('.dispatch-board-head'), "
        "popHidden: document.querySelector('.dispatch-board-popover').classList.contains('hidden') })"
    )
    await cdp.eval(
        "document.querySelector('#agentBar .agent-tab[data-agent=\"main\"]')?.click(); true"
    )
    return cast(dict[str, Any], out)


async def _click_point(cdp: _Cdp, point: tuple[int, int]) -> None:
    x, y = point
    for ev_type in ("mousePressed", "mouseReleased"):
        await cdp.call(
            "Input.dispatchMouseEvent",
            {
                "type": ev_type,
                "x": x,
                "y": y,
                "button": "left",
                "clickCount": 1,
            },
        )


async def _check_empty_thread(cdp: _Cdp, base: str) -> dict[str, Any]:
    # Empty thread with no tasks: .agent-strip must collapse entirely when
    # #agentBar is also hidden (no 1px border or blank row above #feed).
    await cdp.call("Page.navigate", {"url": "about:blank"})
    target = f"{base}#{urllib.parse.quote('web:popover-empty')}"
    await cdp.call("Page.navigate", {"url": target})
    await _wait_expr(
        cdp,
        "decodeURIComponent(location.hash.slice(1)) === 'web:popover-empty' "
        "&& Boolean(document.getElementById('dispatchBoardDock')?.classList.contains('hidden')) "
        "&& (document.querySelector('.studio-main')?.clientHeight || 0) > 100 "
        "&& Boolean(document.querySelector('#feed .feed-inner'))",
    )
    return cast(
        dict[str, Any],
        await cdp.eval(
            """(() => {
          const strip = document.querySelector('.agent-strip');
          const bar = document.getElementById('agentBar');
          const dock = document.getElementById('dispatchBoardDock');
          const barBorder = getComputedStyle(bar).borderBottomWidth;
          const stripBorder = getComputedStyle(strip).borderBottomWidth;
          bar.classList.add('hidden');
          const r = strip.getBoundingClientRect();
          const displayWhenBothHidden = getComputedStyle(strip).display;
          dock.classList.remove('hidden');
          const probe = document.createElement('div');
          probe.style.cssText = 'width:40px;height:20px';
          dock.appendChild(probe);
          const dockRightGap = window.innerWidth - probe.getBoundingClientRect().right;
          probe.remove();
          dock.classList.add('hidden');
          bar.classList.remove('hidden');
          return {
            displayWhenBothHidden,
            heightWhenBothHidden: r.height,
            dockRightGap,
            barBorder,
            stripBorder,
            boardHidden: !document.querySelector('.dispatch-board')
              || document.querySelector('.dispatch-board').classList.contains('hidden'),
            dockHidden: dock.classList.contains('hidden'),
            dockNotInsideAgentBar: !bar.contains(dock),
          };
        })()""",
        ),
    )


async def _find_page(
    http_base: str, chrome: subprocess.Popen[str]
) -> dict[str, Any] | None:
    if chrome.poll() is not None:
        msg = f"Chromium exited early (rc={chrome.returncode})"
        raise RuntimeError(msg)
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=5.0) as hc:
            targets = (await hc.get(f"{http_base}/json/list")).json()
    except (httpx.HTTPError, ValueError):
        return None
    found = next((t for t in targets if t.get("type") == "page"), None)
    return dict(found) if isinstance(found, dict) else None


async def _run_all(
    base: str, browser_ws: str, chrome: subprocess.Popen[str]
) -> dict[str, Any]:
    websockets = pytest.importorskip("websockets")
    cookie = await asyncio.to_thread(_login_cookie, base)
    http_base = browser_ws.split("/devtools/", 1)[0].replace("ws://", "http://")
    page = cast(
        dict[str, Any],
        await wait_until(
            lambda: _find_page(http_base, chrome),
            timeout_sec=30.0,
            desc="chromium page",
        ),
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
        out = {}
        for vp in _VIEWPORTS:
            out[vp.name] = await _exercise_viewport(cdp, base, vp)
        out["emptyThread"] = await _check_empty_thread(cdp, base)
        return out


def _kill_process_group(proc: subprocess.Popen[str] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)


def _spawn_seed_server(
    root: Path, port_file: Path, env: dict[str, str]
) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [
            sys.executable,
            "-c",
            _SERVER_SCRIPT,
            str(root / "db.sqlite"),
            PASSWORD,
            THREAD_KEY,
            str(port_file),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def _await_server_port(server: subprocess.Popen[str], port_file: Path) -> int:
    deadline = time.monotonic() + 20
    while not port_file.exists() and time.monotonic() < deadline:
        if server.poll() is not None:
            err = server.stderr.read() if server.stderr else "server died"
            raise RuntimeError(err)
        time.sleep(0.05)
    return int(port_file.read_text(encoding="utf-8"))


def _run_browser_session(root: Path, env: dict[str, str]) -> dict[str, Any]:
    port_file = root / "port"
    server = _spawn_seed_server(root, port_file, env)
    chrome: subprocess.Popen[str] | None = None
    try:
        port = _await_server_port(server, port_file)
        chrome, ws_url = spawn_chromium(
            root / "chrome-profile", window_size="1440,900"
        )
        base = f"http://127.0.0.1:{port}/"
        return asyncio.run(_run_all(base, ws_url, chrome))
    finally:
        _kill_process_group(chrome)
        _kill_process_group(server)


def test_dispatch_board_popover_three_viewports_cdp() -> None:
    if not chromium_bin():
        pytest.skip("Chromium binary not found")
    prior = os.environ.get("PYTHONPATH", "")
    env = {
        **os.environ,
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
        "PYTHONPATH": REPO_SRC + (os.pathsep + prior if prior else ""),
    }
    with tempfile.TemporaryDirectory(prefix="nika-board-pop-") as tmp:
        results = _run_browser_session(Path(tmp), env)
    for vp in _VIEWPORTS:
        snap = results[vp.name]
        _assert_viewport_layout(vp, snap)
        _assert_viewport_interactions(vp.name, snap)
    _assert_empty_thread(results["emptyThread"])


def _assert_viewport_layout(vp: _Viewport, snap: dict[str, Any]) -> None:
    name = vp.name
    for flag in (
        "feedScrollable",
        "feedAtBottom",
        "boardOutsideFeed",
        "boardInDock",
        "stripSharesRowWithAgentBar",
        "capsuleRightOfAgentBar",
        "capsuleVisibleAtTop",
        "openKeptScrollTop",
        "feedNotInert",
        "popInsideViewport",
        "noHorizontalOverflow",
        "settledHiddenInitially",
    ):
        assert snap[flag] is True, (name, flag, snap)
    assert snap["popMaxWidth"] != "none", (name, snap["popMaxWidth"])
    assert int(snap["stripOpenZIndex"]) >= 40, (name, snap["stripOpenZIndex"])
    assert "▶ 1 执行中" in snap["headAriaLabel"], (name, snap["headAriaLabel"])
    assert "▶1" in snap["headShort"], (name, snap["headShort"])
    if vp.touch == "mobile":
        assert snap["capsuleWidth"] <= 150, (name, snap["capsuleWidth"])
        assert snap["agentBarWidth"] >= 210, (name, snap["agentBarWidth"])
        toggle_h = snap["settledToggleHeight"]
        assert toggle_h >= 40, (name, toggle_h)


def _assert_viewport_interactions(name: str, snap: dict[str, Any]) -> None:
    assert snap["expandedAfterClick"] == "true", (name, snap)
    assert any("实现胶囊浮层交互" in t for t in snap["activeTexts"]), (name, snap)
    assert any("等待独立验证" in t for t in snap["activeTexts"]), (name, snap)
    assert "已结束 · 3 条" in snap["settledToggleText"], (name, snap)
    assert "1 条失败" in snap["settledToggleText"], (name, snap["boardStatuses"])
    assert snap["settledCountAfterExpand"] == 3, (name, snap)
    assert snap["popHiddenAfterRow"] is True, (name, snap)
    assert snap["cardLocatedClass"] is True, (name, snap)
    assert snap["cardRect"] is not None, (name, snap)
    cr, fr = snap["cardRect"], snap["feedRect"]
    assert cr["bottom"] > fr["top"] and cr["top"] < fr["bottom"], (name, snap)
    assert snap["popOpenBeforeEscape"] is True, (name, snap)
    if snap["hasStopButton"]:
        stop_enter = snap["afterStopEnter"]
        assert stop_enter["popOpen"] is True, (name, stop_enter)
        assert stop_enter["scrollTop"] == snap["topAfterReopen"], (
            name,
            stop_enter,
        )
    tab_switch = snap["afterTabSwitch"]
    assert tab_switch["popHidden"] is True, (name, tab_switch)
    assert tab_switch["onCapsule"] is True, (name, tab_switch)
    _assert_escape_and_outside(name, snap)


def _assert_escape_and_outside(name: str, snap: dict[str, Any]) -> None:
    esc = snap["afterEscape"]
    assert esc["popHidden"] is True, (name, esc)
    assert esc["expanded"] == "false", (name, esc)
    assert esc["focusOnCapsule"] is True, (name, esc)
    assert esc["stopConfirmStillVisible"] is True, (name, esc)
    assert snap["topAfterReopen"] == snap["topBeforeReopen"], (name, snap)
    assert esc["scrollTop"] == snap["topAfterReopen"], (name, snap)
    outside = snap["afterOutsideClick"]
    assert outside["popHidden"] is True, (name, outside)
    assert outside["scrollTop"] == esc["scrollTop"], (name, outside, esc)


def _assert_empty_thread(empty: dict[str, Any]) -> None:
    assert empty["displayWhenBothHidden"] == "none", empty
    assert empty["heightWhenBothHidden"] == 0, empty
    assert empty["barBorder"] == "0px", empty
    assert empty["stripBorder"] == "1px", empty
    assert empty["boardHidden"] is True, empty
    assert empty["dockHidden"] is True, empty
    assert empty["dockNotInsideAgentBar"] is True, empty
    assert 0 <= empty["dockRightGap"] <= 24, empty
