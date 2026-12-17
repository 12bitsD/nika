"""Real headless Chromium CDP invariant checks for Wave 2 N6/N7.

Covers measurable DOM/CSS/geometry/contrast thresholds at 390x844 (mobile) and
1440x900 (desktop):
- Zero invisible clickable hit areas on session rows (rename/fork on touch).
- >=44px mobile primary targets; >=12px gap between send-mode toggle and stop;
  >=200px composer input width (or wrapped layout).
- >=4.5:1 contrast on .turn-actions buttons.
- Visible disconnect banner on the 390px chat screen when SSE drops >2s.
- ?thread=<tk> deep link lands on <tk>; ?thread=<missing> shows an explicit
  notice instead of silently landing on another card.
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
from typing import Any, cast

import httpx
import pytest

from tests.support.browser import chromium_bin, spawn_chromium
from tests.support.wait import wait_until

websockets = pytest.importorskip("websockets")

REPO_SRC = str(Path(__file__).resolve().parents[1] / "src")
PASSWORD = "cdp-hci-w4-pass"
T1 = "web:hci_t1"
T2 = "web:hci_t2"

BROWSER = chromium_bin()
pytestmark = pytest.mark.skipif(
    not BROWSER, reason="headless Chromium/Chrome unavailable"
)

_SERVER_SCRIPT = r"""
import asyncio
import hashlib
import json
import socket
import sys
from pathlib import Path

import uvicorn
from nika.contracts import IngressEnvelope, IngressSource, ReplyKind, ReplyTarget
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app


async def main() -> None:
    db_path, t1, t2, port_file = sys.argv[1:5]
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    ledger = NikaLedger(db_path)
    bus = OutputEventBus(ledger)
    salt = b"\x22" * 16
    digest = hashlib.pbkdf2_hmac("sha256", b"cdp-hci-w4-pass", salt, 1)
    auth = SingleUserAuth(
        password_hash=f"pbkdf2_sha256$1${salt.hex()}${digest.hex()}"
    )
    deps = HttpDaemonDeps(
        feishu_adapter=FeishuAdapter(scheduler=None, allowlist=frozenset()),
        event_bus=bus,
        auth=auth,
        ledger=ledger,
    )
    for tk, prompt in ((t1, "第一张会话卡片"), (t2, "第二张会话卡片")):
        await ledger.ensure_thread(thread_key=tk, source="web")
        if tk == t1:
            done_dec = await ledger.accept_ingress(
                IngressEnvelope(
                    event_id=f"{tk}:e0", source=IngressSource.WEB, thread_key=tk,
                    prompt="已完成的问题", reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            await bus.emit(
                thread_key=tk, task_id=done_dec.task.task_id,
                session_id=done_dec.task.session_id, specialist="main",
                kind="task_started",
                payload={"prompt": "已完成的问题", "kind": "ingress"},
            )
            await ledger.mark_task_running(done_dec.task.task_id)
            await bus.emit(
                thread_key=tk, task_id=done_dec.task.task_id,
                session_id=done_dec.task.session_id, specialist="main",
                kind="final", payload={"text": "已完成回答", "alert_reason": "done"},
            )
            await ledger.settle_delivered(done_dec.task.task_id, "fm_done", "ok")
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id=f"{tk}:e1",
                source=IngressSource.WEB,
                thread_key=tk,
                prompt=prompt,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        task = dec.task
        await bus.emit(
            thread_key=tk, task_id=task.task_id, session_id=task.session_id,
            specialist="main", kind="task_started",
            payload={"prompt": prompt, "kind": "ingress", "status": "running"},
        )
        if tk == t1:
            await ledger.mark_task_running(task.task_id)
        else:
            await ledger.mark_task_running(task.task_id)
            await bus.emit(
                thread_key=tk, task_id=task.task_id, session_id=task.session_id,
                specialist="main", kind="final",
                payload={"text": "第二卡回答", "alert_reason": "done"},
            )
            await ledger.settle_delivered(task.task_id, f"fm_{tk}", "ok")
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
    try:
        async with asyncio.timeout(timeout_sec):
            while True:
                val = await cdp.eval(expr)
                if val:
                    return val
                await asyncio.sleep(0.1)
    except TimeoutError as exc:
        snap = await cdp.eval(
            "({ hash: location.hash, loginHidden: document.getElementById('loginView')?.classList.contains('hidden'), appHidden: document.getElementById('appView')?.classList.contains('hidden'), stopHidden: document.getElementById('stopBtn')?.classList.contains('hidden'), threads: document.querySelectorAll('.thread-item').length, text: document.body.innerText.slice(0, 300) })"
        )
        raise AssertionError(f"timed out waiting for: {expr}; page={snap}") from exc
    raise AssertionError(f"timed out waiting for: {expr}")


_MEASURE_JS = r"""
(() => {
  const rect = (sel) => {
    const el = document.querySelector(sel);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return { x: r.x, y: r.y, w: r.width, h: r.height, display: cs.display, visibility: cs.visibility, opacity: Number(cs.opacity), pointerEvents: cs.pointerEvents };
  };
  // Effective contrast of .turn-actions button text (accounting for opacity + ancestor opacity)
  const cv = document.createElement('canvas');
  cv.width = 1; cv.height = 1;
  const ctx2d = cv.getContext('2d', { willReadFrequently: true });
  const parseRgb = (s) => {
    ctx2d.clearRect(0, 0, 1, 1);
    ctx2d.fillStyle = '#000';
    ctx2d.fillStyle = s;
    ctx2d.fillRect(0, 0, 1, 1);
    const d = ctx2d.getImageData(0, 0, 1, 1).data;
    return [d[0], d[1], d[2], d[3] / 255];
  };
  const lum = ([r, g, b]) => {
    const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
  };
  let actionContrast = null;
  let actionDebug = null;
  const actBtn = document.querySelector('.turn-actions button');
  if (actBtn) {
    let op = 1;
    let cur = actBtn;
    while (cur && cur !== document.body) {
      op *= Number(getComputedStyle(cur).opacity);
      cur = cur.parentElement;
    }
    let bg = [255, 255, 255];
    cur = actBtn;
    while (cur) {
      const c = parseRgb(getComputedStyle(cur).backgroundColor);
      if (c[3] > 0.95) { bg = c; break; }
      cur = cur.parentElement;
    }
    const fg = parseRgb(getComputedStyle(actBtn).color);
    const effFg = [0, 1, 2].map((i) => fg[i] * op + bg[i] * (1 - op));
    const l1 = lum(effFg), l2 = lum(bg);
    actionContrast = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    actionDebug = { op, fg, bg, rawColor: getComputedStyle(actBtn).color };
  }
  const invisibleHot = Array.from(document.querySelectorAll('.th-rename-btn, .th-fork-btn'))
    .filter((el) => {
      const cs = getComputedStyle(el);
      return Number(cs.opacity) < 0.05 && cs.display !== 'none' && cs.visibility !== 'hidden' && cs.pointerEvents !== 'none';
    }).length;
  const mode = rect('#sendModeToggle');
  const stop = rect('#stopBtn');
  const stopGap = (mode && stop && stop.display !== 'none') ? stop.x - (mode.x + mode.w) : null;
  const kbdHint = document.querySelector('.agent-bar-kbd, .agent-bar > kbd, #agentBar kbd');
  const kbdVisible = kbdHint ? getComputedStyle(kbdHint).display !== 'none' && kbdHint.getBoundingClientRect().width > 0 : false;
  return {
    nav: rect('#mobileNavBtn'), newBtn: rect('#mobileNewBtn'),
    mCtxHud: rect('#mCtxHudBtn'),
    turnActionBtn: rect('.turn-actions button'),
    moreBtn: rect('#agentBar .agent-bar-more'),
    mode, stop, stopGap,
    inputWrap: rect('.composer-input-wrap'),
    invisibleHot, actionContrast, actionDebug,
    dashTitle: document.getElementById('dashboardBtn')?.title || '',
    promptNavAria: document.getElementById('promptNavBtn')?.getAttribute('aria-label') || '',
    topbarIconsMissingAria: Array.from(document.querySelectorAll('.studio-topbar button.icon-btn, .studio-topbar button.ghost-btn'))
      .filter((b) => !b.getAttribute('aria-label') && !b.textContent.trim()).length,
    kbdVisible,
    hash: decodeURIComponent(location.hash.slice(1)),
  };
})()
"""


def _login_cookie(base: str) -> str:
    req = urllib.request.Request(
        f"{base}auth/login",
        data=json.dumps({"password": PASSWORD}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return str(resp.headers["Set-Cookie"]).split(";", 1)[0]


async def _exercise(base: str, browser_ws: str, chrome: subprocess.Popen[str]) -> dict[str, Any]:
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
    async with websockets.connect(page["webSocketDebuggerUrl"], max_size=32 * 1024 * 1024) as ws:
        cdp = _Cdp(ws)
        await cdp.call("Page.enable")
        await cdp.call("Runtime.enable")
        await cdp.call("Network.enable")
        await cdp.call(
            "Network.setCookie",
            {"name": "nika_session", "value": cookie.split("=", 1)[1], "url": base, "httpOnly": True},
        )
        results: dict[str, Any] = {}

        # 1) Mobile 390x844 (touch / coarse pointer)
        await cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True},
        )
        await cdp.call("Emulation.setTouchEmulationEnabled", {"enabled": True})
        await cdp.call(
            "Emulation.setEmulatedMedia",
            {"features": [{"name": "hover", "value": "none"}, {"name": "pointer", "value": "coarse"}]},
        )
        await cdp.call("Page.navigate", {"url": f"{base}#{urllib.parse.quote(T1)}"})
        await _wait_expr(cdp, "Boolean(document.querySelector('#stopBtn') && !document.getElementById('stopBtn').classList.contains('hidden'))")
        # Open mobile sessions drawer so .th-rename-btn/.th-fork-btn exist in the DOM.
        await cdp.eval("document.getElementById('mobileNavBtn')?.click(); true")
        await _wait_expr(cdp, "Boolean(document.querySelector('.th-fork-btn'))")
        results["mobile"] = await cdp.eval(_MEASURE_JS)

        # Back to chat, block SSE at the network layer and reload so EventSource
        # genuinely errors in Chromium; >2s later the mobile banner must appear.
        await cdp.eval("document.querySelector('#mobileSessions [data-m-back]')?.click(); true")
        await cdp.call("Network.setBlockedURLs", {"urls": ["*events*"]})
        await cdp.call("Page.reload", {"ignoreCache": True})
        await _wait_expr(
            cdp,
            "(() => { const b = document.getElementById('connBanner'); return Boolean(b && !b.classList.contains('hidden') && b.getBoundingClientRect().height > 0); })()",
            timeout_sec=10.0,
        )
        results["mobileBanner"] = await cdp.eval(
            "(() => { const b = document.getElementById('connBanner').getBoundingClientRect(); const r = document.getElementById('runState').textContent; return { top: b.top, bottom: b.bottom, h: b.height, runState: r }; })()"
        )
        await cdp.call("Network.setBlockedURLs", {"urls": []})

        # ?thread=T2 deep link must land on T2.
        await cdp.call("Page.navigate", {"url": f"{base}?thread={urllib.parse.quote(T2)}"})
        await _wait_expr(cdp, "Boolean(document.body && document.body.innerText.includes('第二卡回答'))")
        results["routeQuery"] = await cdp.eval("decodeURIComponent(location.hash.slice(1))")

        # Missing ?thread= must show explicit notice and NOT silently land elsewhere without telling user.
        await cdp.call("Page.navigate", {"url": f"{base}?thread=web%3Anonexistent_card"})
        await _wait_expr(
            cdp,
            "(() => { const n = document.getElementById('routeNotice'); return Boolean(n && !n.classList.contains('hidden') && n.textContent.includes('未找到')); })()",
            timeout_sec=10.0,
        )
        results["missingRoute"] = await cdp.eval(
            "({ notice: document.getElementById('routeNotice').textContent, hash: decodeURIComponent(location.hash.slice(1)) })"
        )

        # 2) Desktop 1440x900
        await cdp.call("Emulation.setTouchEmulationEnabled", {"enabled": False})
        await cdp.call(
            "Emulation.setEmulatedMedia",
            {"features": [{"name": "hover", "value": "hover"}, {"name": "pointer", "value": "fine"}]},
        )
        await cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False},
        )
        await cdp.call("Page.navigate", {"url": f"{base}#{urllib.parse.quote(T1)}"})
        await _wait_expr(cdp, "Boolean(document.querySelector('.turn-actions button') && document.querySelector('#stopBtn') && !document.getElementById('stopBtn').classList.contains('hidden'))")
        # Wait for entry fade-in animations to settle before measuring contrast.
        await _wait_expr(
            cdp,
            "Array.from(document.querySelectorAll('.turn')).every((el) => Number(getComputedStyle(el).opacity) >= 0.99)",
            timeout_sec=5.0,
        )
        results["desktop"] = await cdp.eval(_MEASURE_JS)
        return results


def test_wave2_n6_n7_dom_invariants_mobile_and_desktop() -> None:
    with tempfile.TemporaryDirectory(prefix="nika-hci-w4-") as tmp:
        root = Path(tmp)
        port_file = root / "port"
        env = dict(os.environ)
        env["PYTHONPATH"] = REPO_SRC + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        server = subprocess.Popen(
            [sys.executable, "-c", _SERVER_SCRIPT, str(root / "db.sqlite"), T1, T2, str(port_file)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        chrome: subprocess.Popen[str] | None = None
        try:
            deadline = time.monotonic() + 20
            while not port_file.exists() and time.monotonic() < deadline:
                if server.poll() is not None:
                    raise RuntimeError(server.stderr.read() if server.stderr else "server died")
                time.sleep(0.05)
            port = int(port_file.read_text(encoding="utf-8"))
            chrome, ws_url = spawn_chromium(root / "chrome-profile", window_size="1440,900")
            out = asyncio.run(_exercise(f"http://127.0.0.1:{port}/", ws_url, chrome))
        finally:
            if chrome is not None:
                os.killpg(chrome.pid, signal.SIGKILL)
                chrome.wait()
            os.killpg(server.pid, signal.SIGKILL)
            server.wait()

    m = out["mobile"]
    assert m["invisibleHot"] == 0, f"invisible touch targets: {m['invisibleHot']}"
    assert m["nav"] and m["nav"]["h"] >= 44, m["nav"]
    assert m["newBtn"] and m["newBtn"]["h"] >= 44, m["newBtn"]
    assert m["mode"] and m["mode"]["h"] >= 44, m["mode"]
    assert m["stop"] and m["stop"]["h"] >= 44, m["stop"]
    assert m["stopGap"] is not None and m["stopGap"] >= 12, m["stopGap"]
    assert m["inputWrap"] and m["inputWrap"]["w"] >= 200, m["inputWrap"]
    assert m["kbdVisible"] is False
    assert m["mCtxHud"] and m["mCtxHud"]["w"] >= 44 and m["mCtxHud"]["h"] >= 44, m["mCtxHud"]
    assert m["turnActionBtn"] and m["turnActionBtn"]["h"] >= 32, m["turnActionBtn"]
    assert not m["dashTitle"].lstrip().startswith("{"), m["dashTitle"]
    assert out["routeQuery"] == T2, out["routeQuery"]
    assert out["mobileBanner"]["top"] >= 0 and out["mobileBanner"]["bottom"] <= 844, out["mobileBanner"]
    assert "待同步" in out["mobileBanner"]["runState"], out["mobileBanner"]
    assert "未找到" in out["missingRoute"]["notice"]
    d = out["desktop"]
    assert d["actionContrast"] is not None and d["actionContrast"] >= 4.5, (d["actionContrast"], d["actionDebug"])
    assert d["topbarIconsMissingAria"] == 0, d["topbarIconsMissingAria"]
    assert d["moreBtn"] and d["moreBtn"]["w"] >= 32 and d["moreBtn"]["h"] >= 32, d["moreBtn"]
    assert d["promptNavAria"], "promptNavBtn missing aria-label"
    assert not d["dashTitle"].lstrip().startswith("{"), d["dashTitle"]


_ROUND21_SERVER = r"""
import asyncio
import hashlib
import json
import socket
import sys
from pathlib import Path

import uvicorn
from nika.contracts import IngressEnvelope, IngressSource, ReplyKind, ReplyTarget, ReportStatus, TaskKind, TaskStatus
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import ChildTaskSpec
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app


async def main() -> None:
    db_path, t1, t2, port_file = sys.argv[1:5]
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    ledger = NikaLedger(db_path)
    bus = OutputEventBus(ledger)
    salt = b"\x22" * 16
    digest = hashlib.pbkdf2_hmac("sha256", b"cdp-hci-w4-pass", salt, 1)
    auth = SingleUserAuth(password_hash=f"pbkdf2_sha256$1${salt.hex()}${digest.hex()}")
    deps = HttpDaemonDeps(
        feishu_adapter=FeishuAdapter(scheduler=None, allowlist=frozenset()),
        event_bus=bus,
        auth=auth,
        ledger=ledger,
    )
    for tk in (t1, t2):
        await ledger.ensure_thread(thread_key=tk, source="web")
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id=f"{tk}:root", source=IngressSource.WEB, thread_key=tk,
                prompt="根任务", reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        root = dec.task
        await bus.emit(
            thread_key=tk, task_id=root.task_id, session_id=root.session_id,
            specialist="main", kind="task_started",
            payload={"prompt": "根任务", "kind": "ingress", "status": "running"},
        )
        await ledger.mark_task_running(root.task_id)
        await bus.emit(
            thread_key=tk, task_id=root.task_id, session_id=root.session_id,
            specialist="main", kind="final", payload={"text": "根回答", "alert_reason": "done"},
        )
        await ledger.settle_delivered(root.task_id, f"fm_{tk}", "ok")
        if tk != t1:
            continue
        for spec, mode in (("coder", "running"), ("eval", "need_decision"), ("top_talent", "failed")):
            child = await ledger.create_card_agent_task(
                ChildTaskSpec(
                    parent_task_id=root.task_id, origin_event_id=f"{tk}:{spec}",
                    origin_call_id=f"call_{spec}", thread_key=tk, kind=TaskKind.DISPATCH,
                    specialist=spec, depth=0, prompt=f"{spec} 处理子任务",
                )
            )
            await bus.emit(
                thread_key=tk, task_id=child.task_id, session_id=child.session_id,
                specialist=spec, kind="task_started",
                payload={
                    "prompt": f"{spec} 处理子任务", "kind": "dispatch", "sender": "agent",
                    "sender_specialist": "main", "status": "running",
                    "dispatch": {"goal": f"{spec} 处理子任务", "specialist": spec, "files": [], "mode": "async"},
                },
            )
            await ledger.mark_task_running(child.task_id)
            if mode == "need_decision":
                await bus.emit(
                    thread_key=tk, task_id=child.task_id, session_id=child.session_id,
                    specialist=spec, kind="need_decision",
                    payload={"approval_id": f"ap_{spec}", "text": f"{spec} 请求拍板"},
                )
                await ledger.record_report(child.task_id, ReportStatus.NEED_DECISION, f"{spec} 请求拍板")
                await ledger.set_task_status(child.task_id, TaskStatus.NEED_DECISION)
            elif mode == "failed":
                await bus.emit(
                    thread_key=tk, task_id=child.task_id, session_id=child.session_id,
                    specialist=spec, kind="final",
                    payload={"text": f"{spec} 执行失败", "alert_reason": "failed"},
                )
                await ledger.set_task_status(child.task_id, TaskStatus.FAILED)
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


def test_hci_round21_n5_summary_mobile_picker_and_missing_hash(tmp_path: Path) -> None:
    port_file = tmp_path / "port.txt"
    env = os.environ.copy()
    env["PYTHONPATH"] = REPO_SRC
    env["NIKA_HOME"] = str(tmp_path / "nika_home")
    proc = subprocess.Popen(
        [sys.executable, "-c", _ROUND21_SERVER, str(tmp_path / "db.sqlite"), T1, T2, str(port_file)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    chrome: subprocess.Popen[str] | None = None
    try:

        deadline = time.monotonic() + 20
        while not port_file.exists() and time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(proc.stderr.read() if proc.stderr else "server died")
            time.sleep(0.05)
        port = int(port_file.read_text(encoding="utf-8"))
        base = f"http://127.0.0.1:{port}/"
        chrome, browser_ws = spawn_chromium(tmp_path / "chrome-profile", window_size="1440,900")

        async def _run() -> dict[str, Any]:
            cookie = await asyncio.to_thread(_login_cookie, base)
            http_base = browser_ws.split("/devtools/", 1)[0].replace("ws://", "http://")

            async def _page() -> dict[str, Any] | None:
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
                await cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True},
                )
                await cdp.call("Emulation.setTouchEmulationEnabled", {"enabled": True})
                await cdp.call(
                    "Emulation.setEmulatedMedia",
                    {"features": [{"name": "hover", "value": "none"}, {"name": "pointer", "value": "coarse"}]},
                )
                await cdp.call("Page.navigate", {"url": f"{base}#{urllib.parse.quote(T1)}"})
                await _wait_expr(cdp, "document.querySelectorAll('#agentBar .agent-tab').length >= 3")
                await _wait_expr(cdp, "Boolean(document.querySelector('.dispatch-board-stats')?.textContent)")
                out: dict[str, Any] = {}
                out["mobileInitial"] = await cdp.eval(
                    """(() => {
                      const bar = document.getElementById('agentBar');
                      const more = document.querySelector('#agentBar .agent-bar-more');
                      const r = more ? more.getBoundingClientRect() : null;
                      return {
                        vw: window.innerWidth,
                        overflow: bar ? bar.scrollWidth > bar.clientWidth : false,
                        more: r ? { x: r.x, right: r.right, w: r.width, h: r.height } : null,
                        tabs: [...document.querySelectorAll('#agentBar .agent-tab')].map((t) => t.textContent.trim()),
                        boardHidden: document.querySelector('.dispatch-board')?.classList.contains('hidden'),
                        stats: document.querySelector('.dispatch-board-stats')?.textContent || '',
                      };
                    })()"""
                )
                # Two taps on mobile: '+' -> doc_research (unbound specialist, zero tasks).
                await cdp.eval("document.querySelector('#agentBar .agent-bar-more')?.click(); true")
                await _wait_expr(cdp, "Boolean(document.querySelector('.agent-picker-sheet'))")
                await cdp.eval(
                    """(() => {
                      const btn = [...document.querySelectorAll('.agent-picker-item')].find((b) => b.textContent.includes('doc_research'));
                      btn?.click();
                      return Boolean(btn);
                    })()"""
                )
                await _wait_expr(
                    cdp,
                    "document.querySelector('#agentBar .agent-tab.active')?.dataset.agent === 'doc_research'",
                )
                await cdp.eval(
                    "document.querySelector('.dispatch-board-head')?.click(); "
                    "true"
                )
                await _wait_expr(
                    cdp,
                    "document.querySelector('.dispatch-board-head')?.getAttribute('aria-expanded') === 'true'",
                )
                out["emptyAgentTab"] = await cdp.eval(
                    """(() => ({
                      boardHidden: document.querySelector('.dispatch-board')?.classList.contains('hidden'),
                      stats: document.querySelector('.dispatch-board-stats')?.textContent || '',
                      emptyVisible: Boolean(document.querySelector('.dispatch-board-empty') && !document.querySelector('.dispatch-board-empty').classList.contains('hidden')),
                    }))()"""
                )
                # Missing #hash via full reload and via in-place hashchange must both show routeNotice.
                await cdp.call("Page.navigate", {"url": f"{base}#web%3Anonexistent_hash"})
                await _wait_expr(
                    cdp,
                    "(() => { const n = document.getElementById('routeNotice'); return Boolean(n && !n.classList.contains('hidden') && n.textContent.includes('未找到')); })()",
                )
                out["missingHash"] = await cdp.eval(
                    "({ notice: document.getElementById('routeNotice').textContent, hash: decodeURIComponent(location.hash.slice(1)), search: location.search })"
                )
                await cdp.eval("document.getElementById('routeNotice').classList.add('hidden'); location.hash = '#web%3Amissing_live'; true")
                await _wait_expr(
                    cdp,
                    "(() => { const n = document.getElementById('routeNotice'); return Boolean(n && !n.classList.contains('hidden') && n.textContent.includes('未找到')); })()",
                )
                out["missingHashLive"] = await cdp.eval(
                    "document.getElementById('routeNotice').textContent"
                )
                return out

        data = asyncio.run(_run())
    finally:
        if chrome is not None and chrome.poll() is None:
            os.killpg(chrome.pid, signal.SIGKILL)
            chrome.wait()
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()

    mi = data["mobileInitial"]
    assert mi["overflow"] is True, mi
    assert mi["more"] is not None, mi
    assert mi["more"]["x"] >= 0 and mi["more"]["right"] <= 390, mi
    assert mi["more"]["w"] >= 44 and mi["more"]["h"] >= 44, mi
    assert any("待拍板" in t for t in mi["tabs"]), mi
    assert mi["boardHidden"] is False
    assert "✗ 1 失败" in mi["stats"], mi
    assert "完成" not in mi["stats"], mi
    assert "? 1 待拍板" in mi["stats"], mi

    et = data["emptyAgentTab"]
    assert et["boardHidden"] is False, et
    assert "✗ 1 失败" in et["stats"], et
    assert et["emptyVisible"] is True, et

    mh = data["missingHash"]
    assert "未找到指定会话" in mh["notice"], mh
    assert "nonexistent" not in mh["hash"], mh
    assert "thread=" not in mh["search"], mh
    assert "未找到指定会话" in data["missingHashLive"]
