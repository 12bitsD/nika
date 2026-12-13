"""Real headless Chromium CDP verification for Issue #31 (P18..P22)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

import pytest
import websockets

from tests.support.browser import chromium_bin

CHROMIUM = chromium_bin()
REPO_SRC = str(Path(__file__).resolve().parents[1] / "src")
PASSWORD = "cdp-pass-31"

pytestmark = pytest.mark.skipif(
    CHROMIUM is None, reason="headless chromium unavailable"
)

_SERVER_SCRIPT = r"""
import asyncio
import hashlib
import json
import socket
import sys
import traceback
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from nika.auth import SingleUserAuth
from nika.contracts import (
    IngressEnvelope, IngressSource, ReplyKind, ReplyTarget,
)
from nika.db import NikaLedger
from nika.events import OutputEventBus
from nika.feishu import FeishuAdapter
from nika.http_app import HttpDaemonDeps, create_http_app


async def main() -> None:
    db_path, port_file = sys.argv[1], sys.argv[2]
    ledger = NikaLedger(db_path)
    bus = OutputEventBus(ledger)
    salt = b"\x00" * 16
    digest = hashlib.pbkdf2_hmac("sha256", b"cdp-pass-31", salt, 1)
    auth = SingleUserAuth(
        password_hash=f"pbkdf2_sha256$1${salt.hex()}${digest.hex()}"
    )
    deps = HttpDaemonDeps(
        feishu_adapter=FeishuAdapter(scheduler=None, allowlist=frozenset()),
        event_bus=bus,
        auth=auth,
        ledger=ledger,
    )
    inner = create_http_app(deps)
    drop_now = asyncio.Event()

    async def app(scope, receive, send):
        if scope["type"] == "http" and (
            scope["path"] == "/api/events" or scope["path"].endswith("/events")
        ):
            async def guarded_send(message):
                if drop_now.is_set() and message["type"] == "http.response.body":
                    raise OSError("simulated network drop")
                await send(message)
            await inner(scope, receive, guarded_send)
        else:
            await inner(scope, receive, send)

    async def ctl_inner(request: Request) -> JSONResponse:
        body = await request.json()
        op = body.get("op")
        if op == "seed_turns":
            tk = body["tk"]
            count = int(body["count"])
            out = []
            for i in range(count):
                dec = await ledger.accept_ingress(
                    IngressEnvelope(
                        event_id=f"{tk}:e{i}",
                        source=IngressSource.WEB,
                        thread_key=tk,
                        prompt=f"Turn {i + 1} question " + ("背景上下文 " * 12),
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                t = dec.task
                await ledger.mark_task_running(t.task_id)
                ev_start = await bus.emit(
                    thread_key=tk,
                    task_id=t.task_id,
                    session_id=t.session_id,
                    specialist="main",
                    kind="task_started",
                    payload={
                        "prompt": t.prompt,
                        "kind": "ingress",
                        "created_at": t.created_at,
                    },
                )
                ev_fin = await bus.emit(
                    thread_key=tk,
                    task_id=t.task_id,
                    session_id=t.session_id,
                    specialist="main",
                    kind="final",
                    payload={
                        "text": f"Turn {i + 1} answer\n\n"
                        + ("这是一段足够高的回复正文，用于在真实浏览器中制造滚动高度。\n" * 32),
                        "alert_reason": "done",
                    },
                )
                await ledger.settle_delivered(
                    t.task_id, f"fm_{t.task_id}", "ok"
                )
                out.append({
                    "task_id": t.task_id,
                    "first_seq": ev_start.seq,
                    "last_seq": ev_fin.seq,
                })
            return JSONResponse({"turns": out})
        if op == "emit":
            ev = await bus.emit(
                thread_key=body["tk"],
                task_id=body.get("task_id", ""),
                session_id=body.get("session_id", "sess-cdp"),
                specialist=body.get("specialist", "main"),
                kind=body["kind"],
                payload=body.get("payload") or {},
            )
            return JSONResponse({"seq": ev.seq})
        if op == "new_task":
            dec = await ledger.accept_ingress(
                IngressEnvelope(
                    event_id=body["event_id"],
                    source=IngressSource.WEB,
                    thread_key=body["tk"],
                    prompt="streaming perf task",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            t = dec.task
            await ledger.mark_task_running(t.task_id)
            ev = await bus.emit(
                thread_key=body["tk"],
                task_id=t.task_id,
                session_id=t.session_id,
                specialist="main",
                kind="task_started",
                payload={"prompt": t.prompt, "kind": "ingress"},
            )
            return JSONResponse({"task_id": t.task_id, "session_id": t.session_id, "seq": ev.seq})
        if op == "mark_read":
            val = await ledger.mark_thread_read(body["tk"], int(body["seq"]))
            return JSONResponse({"last_read_seq": val})
        if op == "emit_burst":
            evs = await bus.emit_batch(
                thread_key=body["tk"],
                task_id=body["task_id"],
                session_id=body["session_id"],
                specialist="main",
                items=[
                    ("text_delta", {"delta": "token ", "step": 1})
                    for _ in range(int(body["count"]))
                ],
            )
            return JSONResponse({"seq": evs[-1].seq if evs else 0})
        if op == "drop_sse":
            drop_now.set()
            await bus.emit(
                thread_key="web:default",
                task_id="",
                session_id="",
                specialist="main",
                kind="state_sync",
                payload={"state": "notice", "text": "drop"},
            )
            await asyncio.sleep(0.1)
            drop_now.clear()
            return JSONResponse({"ok": True})
        if op == "state":
            th = await ledger.get_thread(body["tk"])
            return JSONResponse({
                "last_read_seq": th.last_read_seq if th else 0,
                "last_output_seq": th.last_output_seq if th else 0,
            })
        return JSONResponse({"error": "unknown_op"}, status_code=400)

    async def ctl(request: Request) -> JSONResponse:
        try:
            return await ctl_inner(request)
        except Exception:
            return JSONResponse({"trace": traceback.format_exc()}, status_code=500)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    cfg = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        ws="none",
        lifespan="off",
    )
    inner.router.routes.insert(0, Route("/__test_ctl", ctl, methods=["POST"]))
    server = uvicorn.Server(cfg)
    Path(port_file).write_text(str(port))
    try:
        await server.serve(sockets=[sock])
    finally:
        await ledger.close()


asyncio.run(main())
"""

_PAGE_PRELOAD = r"""
(() => {
  if (window.__cdpInstrumented) return;
  window.__cdpInstrumented = true;
  window.__notifyLog = [];
  window.__sseUrls = [];
  window.__readPosts = [];
  const OrigES = window.EventSource;
  window.EventSource = class extends OrigES {
    constructor(url, opts) {
      window.__sseUrls.push(String(url));
      super(url, opts);
    }
  };
  const origFetch = window.fetch.bind(window);
  window.fetch = (input, init) => {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    if (url.includes('/read') && init && init.method === 'POST') {
      window.__readPosts.push({ url, body: init.body, ts: Date.now() });
    }
    return origFetch(input, init);
  };
  class FakeNotification {
    static permission = 'granted';
    static requestPermission() { return Promise.resolve('granted'); }
    constructor(title, opts) {
      window.__notifyLog.push({
        title,
        body: (opts && opts.body) || '',
        tag: (opts && opts.tag) || '',
        storedSeqAtConstruct: Number(
          localStorage.getItem('nika.notify.last_seq') || 0
        ),
        ts: Date.now(),
      });
    }
    close() {}
  }
  Object.defineProperty(window, 'Notification', {
    value: FakeNotification, configurable: true, writable: true,
  });
})();
"""


def _start_server(db_path: Path, port_file: Path, env: dict[str, str]) -> Any:
    return subprocess.Popen(
        [sys.executable, "-c", _SERVER_SCRIPT, str(db_path), str(port_file)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )


def _start_chromium(profile: Path) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [
            str(CHROMIUM),
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--remote-debugging-port=0",
            f"--user-data-dir={profile}",
            "--window-size=1280,900",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def _login_cookie(base: str) -> str:
    login_req = urllib.request.Request(
        f"{base}auth/login",
        data=json.dumps({"password": PASSWORD}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(login_req, timeout=10) as resp:
        return str(resp.headers["Set-Cookie"]).split(";", 1)[0]


async def _ctl(port: int, payload: dict[str, Any]) -> dict[str, Any]:
    return await asyncio.to_thread(_http_ctl, port, payload)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_ctl(port: int, payload: dict[str, Any]) -> dict[str, Any]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/__test_ctl",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return cast(dict[str, Any], json.loads(resp.read().decode()))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(exc.read().decode()) from exc


class CDPClient:
    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self._id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self.page_errors: list[dict[str, Any]] = []
        self._reader = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                mid = msg.get("id")
                if msg.get("method") == "Runtime.exceptionThrown":
                    self.page_errors.append(msg["params"])
                if mid is not None and mid in self._pending:
                    fut = self._pending.pop(mid)
                    if not fut.done():
                        fut.set_result(msg)
        except Exception:
            for fut in self._pending.values():
                if not fut.done():
                    fut.cancel()

    async def call(
        self, method: str, params: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        self._id += 1
        mid = self._id
        fut: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )
        self._pending[mid] = fut
        frame: dict[str, Any] = {
            "id": mid, "method": method, "params": params or {},
        }
        if session_id:
            frame["sessionId"] = session_id
        await self.ws.send(json.dumps(frame))
        msg = await asyncio.wait_for(fut, timeout=20)
        if "error" in msg:
            raise RuntimeError(f"{method}: {msg['error']}")
        return cast(dict[str, Any], msg.get("result", {}))

    async def close(self) -> None:
        self._reader.cancel()


class Tab:
    def __init__(self, cdp: CDPClient, target_id: str, session_id: str) -> None:
        self.cdp = cdp
        self.target_id = target_id
        self.sid = session_id

    async def call(
        self, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return await self.cdp.call(method, params, session_id=self.sid)

    async def eval(self, expr: str) -> Any:
        res = await self.call(
            "Runtime.evaluate",
            {
                "expression": expr,
                "returnByValue": True,
                "awaitPromise": True,
            },
        )
        if "exceptionDetails" in res:
            raise RuntimeError(json.dumps(res["exceptionDetails"])[:600])
        return res.get("result", {}).get("value")

    async def wait_for(
        self, expr: str, timeout_sec: float = 20.0, desc: str = ""
    ) -> Any:
        deadline = time.monotonic() + timeout_sec
        last: Any = None
        while time.monotonic() < deadline:
            last = await self.eval(expr)
            if last:
                return last
            await asyncio.sleep(0.1)
        raise AssertionError(f"timeout waiting {desc or expr}; last={last!r}")


async def _open_tab(
    cdp: CDPClient, url: str, existing_target: str | None = None
) -> Tab:
    if existing_target is None:
        created = await cdp.call(
            "Target.createTarget", {"url": "about:blank"}
        )
        tid = created["targetId"]
    else:
        tid = existing_target
    att = await cdp.call(
        "Target.attachToTarget", {"targetId": tid, "flatten": True}
    )
    tab = Tab(cdp, tid, att["sessionId"])
    await tab.call("Page.enable")
    await tab.call("Runtime.enable")
    await tab.call(
        "Emulation.setDeviceMetricsOverride",
        {
            "width": 1280, "height": 900,
            "deviceScaleFactor": 1, "mobile": False,
        },
    )
    await tab.call(
        "Emulation.setFocusEmulationEnabled", {"enabled": True}
    )
    await tab.call(
        "Page.addScriptToEvaluateOnNewDocument", {"source": _PAGE_PRELOAD}
    )
    await tab.call("Log.enable")
    await tab.call("Page.navigate", {"url": url})
    try:
        await tab.wait_for(
            "Boolean(document.getElementById('appView') && "
            "!document.getElementById('appView').classList.contains('hidden'))",
            timeout_sec=12,
            desc="appView visible",
        )
    except Exception:
        diag = await tab.eval(
            "JSON.stringify({ href: location.href, cookie: document.cookie,"
            " loginErr: document.getElementById('loginErr')?.textContent,"
            " loginHidden: document.getElementById('loginView')?.className,"
            " appHidden: document.getElementById('appView')?.className })"
        )
        raise RuntimeError(f"appView timeout diag={diag}") from None
    return tab


def test_issue31_chromium_cdp_p18_to_p22() -> None:
    asyncio.run(_run_cdp_suite())


async def _run_cdp_suite() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="nika-issue31-cdp-"))
    nika_home = tmp / "nika_home"
    nika_home.mkdir()
    db_path = tmp / "test.db"
    port_file = tmp / "port.txt"
    env = os.environ.copy()
    env["NIKA_HOME"] = str(nika_home)
    env["PYTHONPATH"] = REPO_SRC
    server_proc = await asyncio.to_thread(
        _start_server, db_path, port_file, env
    )
    chrome_proc: subprocess.Popen[str] | None = None
    try:
        deadline = time.monotonic() + 15
        while not port_file.exists():
            if server_proc.poll() is not None:
                err = server_proc.stderr.read() if server_proc.stderr else ""
                raise RuntimeError(f"server exited early: {err}")
            if time.monotonic() > deadline:
                raise TimeoutError("server port file timeout")
            await asyncio.sleep(0.05)
        port = int(port_file.read_text().strip())
        # Wait until uvicorn actually accepts connections on the published port.
        deadline = time.monotonic() + 15
        while True:
            try:
                _r, _w = await asyncio.open_connection("127.0.0.1", port)
            except OSError as exc:
                if server_proc.poll() is not None:
                    raise RuntimeError("server exited before listening") from exc
                if time.monotonic() > deadline:
                    raise TimeoutError("server listen timeout") from exc
                await asyncio.sleep(0.05)
            else:
                _w.close()
                await _w.wait_closed()
                break
        base = f"http://127.0.0.1:{port}/"

        # Authenticate via real login endpoint before opening browser tabs.
        cookie = await asyncio.to_thread(_login_cookie, base)
        cookie_name, cookie_val = cookie.split("=", 1)

        prof = tmp / "chrome-profile"
        chrome_proc = await asyncio.to_thread(_start_chromium, prof)
        ws_url = ""
        deadline = time.monotonic() + 15
        assert chrome_proc.stderr is not None
        while time.monotonic() < deadline:
            line = chrome_proc.stderr.readline()
            if "DevTools listening on " in line:
                ws_url = line.split("DevTools listening on ", 1)[1].strip()
                break
        assert ws_url, "Chromium DevTools ws URL missing"

        async with websockets.connect(ws_url, max_size=64 * 1024 * 1024) as ws:
            cdp = CDPClient(ws)
            targets = await cdp.call("Target.getTargets")
            first_tid = next(
                t["targetId"]
                for t in targets["targetInfos"]
                if t["type"] == "page"
            )
            await cdp.call(
                "Storage.setCookies",
                {
                    "cookies": [
                        {
                            "name": cookie_name,
                            "value": cookie_val,
                            "url": base,
                        }
                    ]
                },
            )
            await _ctl(port, {"op": "seed_turns", "tk": "web:bg1", "count": 1})
            await _ctl(port, {"op": "seed_turns", "tk": "web:bg2", "count": 1})

            # ---------------- P18: Leader uniqueness & crash takeover
            tab1 = await _open_tab(cdp, base, existing_target=first_tid)
            await tab1.wait_for(
                "window.__sseUrls.some(u => u === '/api/events')",
                desc="Tab1 global leader SSE",
            )
            tab2 = await _open_tab(cdp, base)
            await tab2.wait_for(
                "Boolean(window.__cdpInstrumented)",
                desc="Tab2 ready",
            )
            await asyncio.sleep(0.5)
            t1_global = await tab1.eval(
                "window.__sseUrls.filter(u => u.startsWith('/api/events')).length"
            )
            t2_global = await tab2.eval(
                "window.__sseUrls.filter(u => u.startsWith('/api/events')).length"
            )
            assert t1_global == 1 and t2_global == 0, (t1_global, t2_global)

            fin1 = await _ctl(
                port,
                {
                    "op": "emit", "tk": "web:bg1", "task_id": "bg_task_1",
                    "specialist": "coder", "kind": "final",
                    "payload": {
                        "text": "SECRET_BODY_NEVER_IN_NOTIFY",
                        "alert_reason": "done",
                    },
                },
            )
            await tab1.wait_for(
                "window.__notifyLog.length === 1",
                desc="Tab1 popped exactly 1 notification",
            )
            await asyncio.sleep(0.3)
            n1 = await tab1.eval("window.__notifyLog")
            n2 = await tab2.eval("window.__notifyLog")
            assert len(n1) == 1 and len(n2) == 0
            assert n1[0]["storedSeqAtConstruct"] == fin1["seq"]
            assert "SECRET_BODY_NEVER_IN_NOTIFY" not in json.dumps(n1)
            assert n1[0]["body"] == "后台任务已完成，点击查看"

            await cdp.call("Target.closeTarget", {"targetId": tab1.target_id})
            await tab2.wait_for(
                "window.__sseUrls.some(u => u.startsWith('/api/events?after_seq='))",
                desc="Tab2 took over leader lock",
            )
            fin2 = await _ctl(
                port,
                {
                    "op": "emit", "tk": "web:bg2", "task_id": "bg_task_2",
                    "specialist": "eval", "kind": "final",
                    "payload": {"text": "second", "alert_reason": "done"},
                },
            )
            await tab2.wait_for(
                "window.__notifyLog.length === 1",
                desc="Tab2 popped second notification",
            )
            await asyncio.sleep(0.3)
            n2_after = await tab2.eval("window.__notifyLog")
            assert len(n2_after) == 1
            assert n2_after[0]["storedSeqAtConstruct"] == fin2["seq"]

            # ---------------- P19: Offline 5s + Last-Event-ID replay
            for tk in ("web:off1", "web:off2", "web:off3"):
                await _ctl(port, {"op": "seed_turns", "tk": tk, "count": 1})
            await tab2.wait_for(
                "window.__notifyLog.length === 4",
                desc="seeded off1..3 finals received before offline",
            )
            await asyncio.sleep(0.3)
            baseline = await tab2.eval("window.__notifyLog.length")
            await tab2.call("Network.enable")
            await tab2.call(
                "Network.emulateNetworkConditions",
                {
                    "offline": True,
                    "latency": 0,
                    "downloadThroughput": 0,
                    "uploadThroughput": 0,
                },
            )
            es_before = await tab2.eval("window.__sseUrls.length")
            await _ctl(port, {"op": "drop_sse"})
            missed = []
            for idx, tk in enumerate(("web:off1", "web:off2", "web:off3")):
                missed.append(
                    (await _ctl(
                        port,
                        {
                            "op": "emit", "tk": tk, "task_id": f"off_{idx}",
                            "specialist": "main", "kind": "final",
                            "payload": {
                                "text": f"offline {idx}",
                                "alert_reason": "done",
                            },
                        },
                    ))["seq"]
                )
            await tab2.wait_for(
                f"window.__sseUrls.length > {es_before}",
                timeout_sec=6.0,
                desc="offline SSE reconnect attempt",
            )
            assert await tab2.eval("window.__notifyLog.length") == baseline
            await tab2.call(
                "Network.emulateNetworkConditions",
                {
                    "offline": False,
                    "latency": 0,
                    "downloadThroughput": -1,
                    "uploadThroughput": -1,
                },
            )
            await tab2.wait_for(
                f"window.__notifyLog.length === {baseline + 3}",
                timeout_sec=12,
                desc="3 offline lifecycle events replayed exactly once",
            )
            await asyncio.sleep(0.5)
            replayed = await tab2.eval("window.__notifyLog")
            assert len(replayed) == baseline + 3
            assert [x["storedSeqAtConstruct"] for x in replayed[baseline:]] == missed

            # ---------------- P20: Real document.title & favicon transitions
            await tab2.wait_for(
                "document.title === 'Nika — Agent Studio'",
                desc="idle title after all tasks settled",
            )
            idle_icon = await tab2.eval(
                "document.querySelector('link[rel=\"icon\"]').getAttribute('href')"
            )
            assert idle_icon == "/static/icon.svg"

            await _ctl(
                port,
                {
                    "op": "emit", "tk": "web:dec31", "task_id": "m_dec",
                    "specialist": "main", "kind": "task_started",
                    "payload": {"kind": "ingress", "prompt": "deploy?"},
                },
            )
            await tab2.wait_for(
                "document.title === '(●) Nika — Agent Studio'",
                desc="running title",
            )
            run_icon = await tab2.eval(
                "document.querySelector('link[rel=\"icon\"]').getAttribute('href')"
            )
            assert run_icon.startswith("data:image/svg+xml,")
            assert run_icon != idle_icon

            await _ctl(
                port,
                {
                    "op": "emit", "tk": "web:dec31", "task_id": "c_dec",
                    "specialist": "coder", "kind": "need_decision",
                    "payload": {"approval_id": "c_dec", "text": "DROP TABLE?"},
                },
            )
            await tab2.wait_for(
                "document.title === '(●) Nika — 待拍板'",
                desc="alert title on child need_decision",
            )
            alert_icon = await tab2.eval(
                "document.querySelector('link[rel=\"icon\"]').getAttribute('href')"
            )
            assert alert_icon.startswith("data:image/svg+xml,")
            assert alert_icon != run_icon

            await _ctl(
                port,
                {
                    "op": "emit", "tk": "web:dec31", "task_id": "c_dec",
                    "specialist": "coder", "kind": "state_sync",
                    "payload": {
                        "state": "decided", "approval_id": "c_dec",
                        "decision": "approve",
                    },
                },
            )
            await tab2.wait_for(
                "document.title === '(●) Nika — Agent Studio'",
                desc="decided clears alert back to running",
            )
            await _ctl(
                port,
                {
                    "op": "emit", "tk": "web:dec31", "task_id": "m_dec",
                    "specialist": "main", "kind": "final",
                    "payload": {"alert_reason": "done", "text": "deployed"},
                },
            )
            await tab2.wait_for(
                "document.title === 'Nika — Agent Studio'",
                desc="main final restores idle title",
            )
            restored_icon = await tab2.eval(
                "document.querySelector('link[rel=\"icon\"]').getAttribute('href')"
            )
            assert restored_icon == "/static/icon.svg"

            # ---------------- P21: Unread divider, scroll, 304, /read
            seeded = (await _ctl(
                port, {"op": "seed_turns", "tk": "web:unread31", "count": 6}
            ))["turns"]
            await _ctl(
                port, {"op": "seed_turns", "tk": "web:other31", "count": 1}
            )
            t3_last = seeded[2]["last_seq"]
            t4_id = seeded[3]["task_id"]
            t2_id = seeded[1]["task_id"]
            await _ctl(
                port,
                {"op": "mark_read", "tk": "web:unread31", "seq": t3_last},
            )

            tab3 = await _open_tab(cdp, base + "#" + "web%3Aunread31")
            try:
                await tab3.wait_for(
                    "Boolean(document.querySelector('.unread-divider'))",
                    timeout_sec=4,
                    desc="unread divider rendered on cold open",
                )
            except Exception:
                diag = await tab3.eval(
                    "(async () => { const r = await fetch('/api/threads/web:unread31/history'); const d = await r.json();"
                    " return JSON.stringify({ hash: location.hash, crumb: document.getElementById('threadTitleBtn')?.textContent,"
                    " turnsDom: document.querySelectorAll('.turn').length,"
                    " lr: d.last_read_seq, t0: d.turns[0], t3: d.turns[3] }); })()"
                )
                raise RuntimeError("divider diag=" + str(diag)) from None
            div_info = await tab3.eval(
                """(() => {
                  const d = document.querySelector('.unread-divider');
                  const feed = document.getElementById('feed');
                  const dr = d.getBoundingClientRect();
                  const fr = feed.getBoundingClientRect();
                  return {
                    nextTask: d.nextElementSibling?.dataset?.taskId || '',
                    offsetFromCenter: dr.top - (fr.top + feed.clientHeight / 2),
                    readPosts: window.__readPosts.filter(p => p.url.includes('unread31')).length,
                  };
                })()"""
            )
            assert div_info["nextTask"] == t4_id, div_info
            assert abs(div_info["offsetFromCenter"]) < 90, div_info
            assert div_info["readPosts"] == 0, div_info

            # Verify 304 before marking read, then cache-busting after /read.
            etag_check = await tab3.eval(
                """(async () => {
                  const r1 = await fetch('/api/threads/web:unread31/history');
                  const et1 = r1.headers.get('etag');
                  const r304 = await fetch('/api/threads/web:unread31/history', {
                    headers: { 'If-None-Match': et1 },
                  });
                  return { et1, s304: r304.status };
                })()"""
            )
            assert etag_check["s304"] == 304

            # Scroll up to turn 2 and wait 600ms: must NOT auto-report /read.
            await tab3.eval(
                f"""(() => {{
                  const feed = document.getElementById('feed');
                  feed.dispatchEvent(new WheelEvent('wheel', {{ deltaY: -300 }}));
                  const t2 = document.querySelector('.turn[data-task-id="{t2_id}"]');
                  const docTop = t2.getBoundingClientRect().top
                    - feed.getBoundingClientRect().top + feed.scrollTop;
                  feed.scrollTop = Math.max(0, docTop - 10);
                  feed.dispatchEvent(new Event('scroll'));
                  return feed.scrollHeight - feed.scrollTop - feed.clientHeight;
                }})()"""
            )
            await asyncio.sleep(0.65)
            assert await tab3.eval("window.__readPosts.filter(p => p.url.includes('unread31')).length") == 0
            turn2_top_before = await tab3.eval(
                f"""document.querySelector('.turn[data-task-id="{t2_id}"]')
                    .getBoundingClientRect().top"""
            )

            # Switch to another thread then back: saved scroll position wins.
            await tab3.eval("window.location.hash = '#web%3Aother31'; true")
            await tab3.wait_for(
                "Boolean(document.querySelector('.turn')) && "
                "!document.querySelector('.unread-divider')",
                desc="other thread loaded",
            )
            await tab3.eval("window.location.hash = '#web%3Aunread31'; true")
            await tab3.wait_for(
                "Boolean(document.querySelector('.unread-divider'))",
                desc="back to unread31",
            )
            turn2_top_after = await tab3.wait_for(
                f"""(() => {{
                  const el = document.querySelector('.turn[data-task-id="{t2_id}"]');
                  if (!el) return false;
                  const top = el.getBoundingClientRect().top;
                  return Math.abs(top - ({turn2_top_before})) < 4 ? top : false;
                }})()""",
                desc="restored turn 2 scroll top",
            )
            assert abs(turn2_top_after - turn2_top_before) < 4
            assert await tab3.eval("window.__readPosts.filter(p => p.url.includes('unread31')).length") == 0

            # Scroll to bottom while focused -> 250ms debounce POST /read.
            await tab3.eval(
                """(() => {
                  const feed = document.getElementById('feed');
                  feed.dispatchEvent(new WheelEvent('wheel', { deltaY: 5000 }));
                  feed.scrollTop = feed.scrollHeight;
                  feed.dispatchEvent(new Event('scroll'));
                  return true;
                })()"""
            )
            await tab3.wait_for(
                "window.__readPosts.filter(p => p.url.includes('unread31')).length === 1 && "
                "!document.querySelector('.unread-divider')",
                timeout_sec=5,
                desc="debounced /read posted and divider removed",
            )
            st = await _ctl(port, {"op": "state", "tk": "web:unread31"})
            assert st["last_read_seq"] == st["last_output_seq"]
            etag_after = await tab3.eval(
                f"""(async () => {{
                  const r = await fetch('/api/threads/web:unread31/history', {{
                    headers: {{ 'If-None-Match': {json.dumps(etag_check['et1'])} }},
                  }});
                  return {{ status: r.status, body: await r.json() }};
                }})()"""
            )
            assert etag_after["status"] == 200
            assert (
                etag_after["body"]["last_read_seq"] == st["last_output_seq"]
            )
            await tab3.call("Page.reload")
            await tab3.wait_for(
                "Boolean(document.querySelector('.turn'))",
                desc="reloaded unread31",
            )
            await asyncio.sleep(0.4)
            assert await tab3.eval(
                "Boolean(document.querySelector('.unread-divider'))"
            ) is False

            # ---------------- P22: 600 text_delta zero divider DOM / extra layout
            # Close earlier leader/probe tabs so background SSE fanout and other
            # tabs' rendering cannot perturb the paired layout measurements.
            for aux in (tab2, tab3):
                await cdp.call(
                    "Target.closeTarget", {"targetId": aux.target_id}
                )
            perf_turns = (await _ctl(
                port, {"op": "seed_turns", "tk": "web:perf31", "count": 6}
            ))["turns"]
            await _ctl(
                port, {"op": "seed_turns", "tk": "web:perfbase", "count": 6}
            )
            await _ctl(
                port,
                {
                    "op": "mark_read",
                    "tk": "web:perf31",
                    "seq": perf_turns[2]["last_seq"],
                },
            )
            await _ctl(
                port,
                {
                    "op": "seed_turns",
                    "tk": "web:perfcontrol",
                    "count": 6,
                },
            )
            await _ctl(
                port,
                {
                    "op": "mark_read",
                    "tk": "web:perfcontrol",
                    "seq": 10**9,
                },
            )

            perf_tab = await _open_tab(cdp, base + "#web%3Aperfbase")
            await perf_tab.call("Page.bringToFront")
            await perf_tab.call("Performance.enable")
            await perf_tab.eval(
                """(async () => {
                  const { UnreadController } = await import('/static/unread.js');
                  if (!UnreadController.prototype.__cdpWrapped) {
                    UnreadController.prototype.__cdpWrapped = true;
                    const origSync = UnreadController.prototype.syncDivider;
                    const origLive = UnreadController.prototype.onLiveEvent;
                    window.__syncDuringDelta = 0;
                    UnreadController.prototype.syncDivider = function(...a) {
                      if (window.__inDelta) window.__syncDuringDelta++;
                      return origSync.apply(this, a);
                    };
                    UnreadController.prototype.onLiveEvent = function(tk, ev, feed) {
                      if (ev && ev.kind === 'text_delta') {
                        window.__inDelta = true;
                        try { return origLive.call(this, tk, ev, feed); }
                        finally { window.__inDelta = false; }
                      }
                      return origLive.call(this, tk, ev, feed);
                    };
                  }
                  window.__forceLayoutProbe = false;
                  return true;
                })()"""
            )

            def _metric(metrics: list[dict[str, Any]], name: str) -> float:
                return next(
                    (m["value"] for m in metrics if m["name"] == name),
                    0.0,
                )

            async def _settle_frames(ms: int = 50) -> None:
                await perf_tab.eval(
                    "new Promise(r => requestAnimationFrame("
                    f"() => requestAnimationFrame(() => setTimeout(r, {ms}))))"
                )

            async def _wait_render_quiet() -> None:
                """Wait until DOM mutations and Blink layouts stop for ~360ms."""
                await perf_tab.eval(
                    """(() => {
                      window.__quietMutCount = 0;
                      window.__quietObs?.disconnect();
                      window.__quietObs = new MutationObserver((l) => {
                        window.__quietMutCount += l.length;
                      });
                      window.__quietObs.observe(document.body, {
                        childList: true, subtree: true, attributes: true, characterData: true,
                      });
                    })()"""
                )
                prev: tuple[float, int] | None = None
                stable = 0
                for _ in range(40):
                    await asyncio.sleep(0.12)
                    lc = _metric(
                        (await perf_tab.call("Performance.getMetrics"))["metrics"],
                        "LayoutCount",
                    )
                    mc = int(await perf_tab.eval("window.__quietMutCount"))
                    cur = (lc, mc)
                    stable = stable + 1 if cur == prev else 0
                    prev = cur
                    if stable >= 3:
                        break
                await perf_tab.eval("window.__quietObs?.disconnect()")

            async def run_burst(
                tk: str, eid: str, *, force_layout: bool = False
            ) -> tuple[float, int]:
                await perf_tab.eval(
                    f"location.hash = {('#' + urllib.parse.quote(tk, safe=''))!r}"
                )
                await perf_tab.wait_for(
                    "document.querySelectorAll('#feed .turn').length >= 6",
                    desc=f"{tk} seeded turns rendered",
                )
                if tk == "web:perf31":
                    await perf_tab.wait_for(
                        "Boolean(document.querySelector('.unread-divider'))",
                        desc="perf31 divider shown",
                    )
                # Warm up streaming markdown pipeline and font caches so both
                # paired runs start from the same steady rendering state.
                warm = await _ctl(
                    port,
                    {"op": "new_task", "tk": tk, "event_id": eid + "_warm"},
                )
                await perf_tab.wait_for(
                    f"Boolean(document.querySelector('.turn[data-task-id="
                    f"\"{warm['task_id']}\"]'))",
                    desc="warmup turn created",
                )
                await _ctl(
                    port,
                    {
                        "op": "emit_burst",
                        "tk": tk,
                        "task_id": warm["task_id"],
                        "session_id": warm["session_id"],
                        "count": 50,
                    },
                )
                await perf_tab.wait_for(
                    f"document.querySelector('.turn[data-task-id="
                    f"\"{warm['task_id']}\"]').textContent.length >= 300",
                    desc="warmup burst rendered",
                )
                await perf_tab.eval(
                    "document.fonts && document.fonts.ready ? document.fonts.ready : null"
                )
                await _settle_frames(80)

                task_info = await _ctl(
                    port, {"op": "new_task", "tk": tk, "event_id": eid}
                )
                await perf_tab.wait_for(
                    f"Boolean(document.querySelector('.turn[data-task-id="
                    f"\"{task_info['task_id']}\"]'))",
                    desc="streaming turn created",
                )
                await perf_tab.eval(
                    """(() => {
                      const feed = document.getElementById('feed');
                      feed.dispatchEvent(new WheelEvent('wheel', { deltaY: -200 }));
                      feed.scrollTop = 0;
                      window.__dividerObserver?.disconnect();
                      window.__dividerMutations = 0;
                      const mo = new MutationObserver((list) => {
                        for (const m of list) {
                          const nodes = [...m.addedNodes, ...m.removedNodes];
                          if (m.target.classList?.contains('unread-divider')
                              || nodes.some(n => n.classList?.contains('unread-divider'))) {
                            window.__dividerMutations++;
                          }
                        }
                      });
                      mo.observe(feed, { childList: true, subtree: true, attributes: true });
                      window.__dividerObserver = mo;
                      window.__syncDuringDelta = 0;
                      return true;
                    })()"""
                )
                # Emit one pre-measurement delta while scrolled up so the
                # floating scroll-pill reaches its steady visible state before
                # the measurement window starts (identical across all runs).
                await _ctl(
                    port,
                    {
                        "op": "emit",
                        "tk": tk,
                        "task_id": task_info["task_id"],
                        "session_id": task_info["session_id"],
                        "kind": "text_delta",
                        "payload": {"delta": "token ", "step": 1},
                    },
                )
                await perf_tab.wait_for(
                    f"document.querySelector('.turn[data-task-id="
                    f"\"{task_info['task_id']}\"]').textContent.length >= 6",
                    desc="pre-measurement delta rendered",
                )
                await _settle_frames(80)
                await _wait_render_quiet()
                reads_before = await perf_tab.eval("window.__readPosts.length")
                await perf_tab.eval(
                    f"window.__forceLayoutProbe = {'true' if force_layout else 'false'}"
                )
                m1 = (await perf_tab.call("Performance.getMetrics"))["metrics"]
                layout1 = _metric(m1, "LayoutCount")
                # Real SSE bursts (600 text_delta events total) paced in 12
                # frame-aligned chunks of 50 so TCP segmentation cannot skew
                # the two runs' frame counts; identical input for every run.
                for batch in range(1, 13):
                    await _ctl(
                        port,
                        {
                            "op": "emit_burst",
                            "tk": tk,
                            "task_id": task_info["task_id"],
                            "session_id": task_info["session_id"],
                            "count": 50,
                        },
                    )
                    await perf_tab.wait_for(
                        f"(() => {{"
                        f"  const el = document.querySelector('.turn[data-task-id="
                        f"\"{task_info['task_id']}\"]');"
                        f"  return el && el.textContent.length >= {6 + batch * 50 * 6};"
                        f"}})()",
                        timeout_sec=15,
                        desc=f"batch {batch}/12 text_delta rendered",
                    )
                    await perf_tab.eval(
                        "new Promise(r => requestAnimationFrame("
                        "() => requestAnimationFrame(() => r())))"
                    )
                    if force_layout:
                        await perf_tab.eval(
                            "(() => { const f = document.getElementById('feed');"
                            f" f.style.paddingRight = '{batch % 2}px';"
                            " return f.offsetHeight; })()"
                        )
                await _settle_frames(80)
                await _wait_render_quiet()
                m2 = (await perf_tab.call("Performance.getMetrics"))["metrics"]
                layout2 = _metric(m2, "LayoutCount")
                await perf_tab.eval("window.__forceLayoutProbe = false")
                div_mut = await perf_tab.eval("window.__dividerMutations")
                sync_during = await perf_tab.eval("window.__syncDuringDelta")
                assert sync_during == 0, (tk, sync_during)
                reads_after = await perf_tab.eval("window.__readPosts.length")
                assert reads_after == reads_before, (
                    tk,
                    reads_after - reads_before,
                )
                return layout2 - layout1, div_mut

            base_layouts, _ = await run_burst("web:perfbase", "web:perf_base_1")
            unread_layouts, unread_mut = await run_burst(
                "web:perf31", "web:perf_stream_1"
            )
            control_layouts, _ = await run_burst(
                "web:perfcontrol", "web:perf_control_1", force_layout=True
            )
            await cdp.call(
                "Target.closeTarget", {"targetId": perf_tab.target_id}
            )
            assert unread_mut == 0, unread_mut
            # Sensitivity control: injected per-mutation reflows must register
            # strictly more layouts than the identical no-divider baseline.
            assert control_layouts > base_layouts, (
                base_layouts,
                control_layouts,
            )
            # Unread hot path must add zero extra Blink layouts vs no-divider baseline.
            assert unread_layouts <= base_layouts, (
                base_layouts,
                unread_layouts,
            )
            print(
                f"P22 layouts: unread={unread_layouts} base={base_layouts} "
                f"control={control_layouts} divider_mutations={unread_mut}"
            )
            # P23 R1 regressions: return-to-pinned keeps unread divider,
            # blocked final stays settled (no red approval badge).
            rseed = await _ctl(
                port, {"op": "seed_turns", "tk": "web:ret31", "count": 2}
            )
            await _ctl(
                port,
                {
                    "op": "mark_read",
                    "tk": "web:ret31",
                    "seq": rseed["turns"][1]["last_seq"],
                },
            )
            tab4 = await _open_tab(cdp, base + "#web%3Aret31")
            await tab4.wait_for(
                "document.querySelectorAll('.turn').length >= 2",
                desc="P23 initial ret31 history",
            )
            await asyncio.sleep(0.35)
            await tab4.eval("location.hash = '#web%3Aunread31'")
            await asyncio.sleep(0.3)
            rnew = await _ctl(
                port,
                {
                    "op": "new_task",
                    "tk": "web:ret31",
                    "event_id": "web:ret31:bg1",
                },
            )
            await _ctl(
                port,
                {
                    "op": "emit",
                    "tk": "web:ret31",
                    "task_id": rnew["task_id"],
                    "session_id": rnew["session_id"],
                    "kind": "final",
                    "payload": {
                        "text": "background unread reply\n" * 20,
                        "alert_reason": "done",
                    },
                },
            )
            await tab4.eval("location.hash = '#web%3Aret31'")
            await tab4.wait_for(
                f"Boolean(document.querySelector('.unread-divider')) && "
                f"Boolean(document.querySelector('.turn[data-task-id="
                f"\"{rnew['task_id']}\"]'))",
                desc="P23 unread divider survives return to pinned card",
            )
            await tab4.eval(
                "new Promise(r => requestAnimationFrame("
                "() => requestAnimationFrame(() => setTimeout(r, 350))))"
            )
            ret_state_before = await _ctl(
                port, {"op": "state", "tk": "web:ret31"}
            )
            assert ret_state_before["last_read_seq"] < rnew["seq"], (
                ret_state_before,
                rnew,
            )
            # Real scroll down to bottom marks read and clears divider.
            await tab4.eval(
                """
                (() => {
                  const feed = document.getElementById('feed');
                  feed.dispatchEvent(new WheelEvent('wheel', { deltaY: 5000 }));
                  feed.scrollTop = feed.scrollHeight;
                  feed.dispatchEvent(new Event('scroll'));
                })()
                """
            )
            await tab4.wait_for(
                "window.__readPosts.some("
                "  p => p.url.includes('ret31') && p.body !== '{\"seq\":"
                f"{ret_state_before['last_read_seq']}"
                "}'"
                ") && !document.querySelector('.unread-divider')",
                timeout_sec=10,
                desc="P23 scroll to bottom posts new read watermark",
            )
            # blocked final is settled plan-mode output, never red approval.
            bnew = await _ctl(
                port,
                {
                    "op": "new_task",
                    "tk": "web:unread31",
                    "event_id": "web:unread31:blk1",
                },
            )
            await _ctl(
                port,
                {
                    "op": "emit",
                    "tk": "web:unread31",
                    "task_id": bnew["task_id"],
                    "session_id": bnew["session_id"],
                    "kind": "final",
                    "payload": {
                        "text": "plan ready", "alert_reason": "blocked",
                    },
                },
            )
            await asyncio.sleep(0.3)
            title_after_blocked = await tab4.eval("document.title")
            assert "待拍板" not in title_after_blocked, title_after_blocked
            print("P23 R1 CDP regressions ALL PASSED")
            assert not cdp.page_errors, cdp.page_errors[:2]
            await cdp.close()
        print("CDP P18..P23 ALL PASSED")
    finally:
        for proc in (chrome_proc, server_proc):
            if proc is not None and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=5)
                except Exception:
                    with suppress(Exception):
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait(timeout=3)
        shutil.rmtree(tmp, ignore_errors=True)
