"""Real headless Chromium CDP verification for in-chat workspace doc links."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest

websockets = pytest.importorskip("websockets")

REPO_SRC = str(Path(__file__).resolve().parents[1] / "src")
PASSWORD = "cdp-doc-pass"
THREAD_KEY = "web:doc_link_cdp"
DOC_REL = "docs/design/memory-wiki-watch-evaluation.md"
DOC_BODY = """# Memory、Wiki、Watch：同一套运行框架怎么交接、怎么测

候选契约，而非已上线能力。

## 一条可验的任务

用户：“盯着课程资料更新，以后提醒我时只写变化和出处。”
"""


def _find_browser() -> str | None:
    candidates = [
        os.environ.get("NIKA_CHROMIUM_BIN", ""),
        "/usr/bin/chromium",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        str(
            Path.home()
            / "Library/Caches/ms-playwright/chromium_headless_shell-1255/chrome-headless-shell-mac-arm64/chrome-headless-shell"
        ),
        str(
            Path.home()
            / "Library/Caches/ms-playwright/chromium-1255/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
        ),
    ]
    for c in candidates:
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return c
    return shutil.which("chromium") or shutil.which("google-chrome")


BROWSER = _find_browser()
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
from nika.auth import SingleUserAuth
from nika.contracts import IngressEnvelope, IngressSource, ReplyKind, ReplyTarget
from nika.db import NikaLedger
from nika.events import OutputEventBus
from nika.feishu import FeishuAdapter
from nika.http_app import HttpDaemonDeps, create_http_app


async def main() -> None:
    db_path, ws_root, tk, doc_rel, doc_body, port_file = sys.argv[1:7]
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    ledger = NikaLedger(db_path)
    bus = OutputEventBus(ledger)
    salt = b"\x11" * 16
    digest = hashlib.pbkdf2_hmac("sha256", b"cdp-doc-pass", salt, 1)
    auth = SingleUserAuth(
        password_hash=f"pbkdf2_sha256$1${salt.hex()}${digest.hex()}"
    )
    deps = HttpDaemonDeps(
        feishu_adapter=FeishuAdapter(scheduler=None, allowlist=frozenset()),
        event_bus=bus,
        auth=auth,
        ledger=ledger,
        workspace_roots=(Path(ws_root),),
    )
    await ledger.ensure_thread(thread_key=tk, source="web")
    await ledger.set_thread_workspace(tk, ws_root)
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=f"{tk}:e1",
            source=IngressSource.WEB,
            thread_key=tk,
            prompt="把评测报告链接发我",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    t = dec.task
    await ledger.mark_task_running(t.task_id)
    await bus.emit(
        thread_key=tk,
        task_id=t.task_id,
        session_id=t.session_id,
        specialist="main",
        kind="task_started",
        payload={"prompt": t.prompt, "kind": "ingress"},
    )
    reply = (
        "详见 [设计、版本与评测结果汇总](" + doc_rel + ")。\n\n"
        "也可查看[章节定位](" + doc_rel + "#一条可验的任务)，"
        "或外部参考 [RFC](https://example.com/rfc)。"
    )
    await bus.emit(
        thread_key=tk,
        task_id=t.task_id,
        session_id=t.session_id,
        specialist="main",
        kind="final",
        payload={"text": reply, "alert_reason": "done"},
    )
    await ledger.settle_delivered(t.task_id, f"fm_{t.task_id}", "ok")
    app = create_http_app(deps)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    Path(port_file).write_text(str(port), encoding="utf-8")
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="error"
    )
    server = uvicorn.Server(config)
    try:
        await server.serve(sockets=[sock])
    finally:
        await ledger.close()


asyncio.run(main())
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


def _http_status(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def _fetch_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.loads(resp.read())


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
                result: dict[str, Any] = msg.get("result", {})
                return result

    async def eval(self, expr: str) -> Any:
        res = await self.call(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
        )
        return res.get("result", {}).get("value")


async def _wait_until(cdp: _Cdp, expr: str, max_seconds: float = 15.0) -> Any:
    async with asyncio.timeout(max_seconds):
        while True:
            val = await cdp.eval(expr)
            if val:
                return val
            await asyncio.sleep(0.1)
    raise AssertionError(f"timed out waiting for: {expr}")


def _save_screenshot(data_b64: str) -> Path:
    import base64

    shot_path = (
        Path(__file__).resolve().parents[1]
        / ".local"
        / "cdp_doc_link_preview.png"
    )
    shot_path.parent.mkdir(parents=True, exist_ok=True)
    shot_path.write_bytes(base64.b64decode(data_b64))
    return shot_path


async def _run_browser_flow(port: int, debug_port: int) -> dict[str, Any]:
    base = f"http://127.0.0.1:{port}/"
    cookie = await asyncio.to_thread(_login_cookie, base)
    targets = await asyncio.to_thread(
        _fetch_json, f"http://127.0.0.1:{debug_port}/json"
    )
    page = next(t for t in targets if t.get("type") == "page")
    async with websockets.connect(
        page["webSocketDebuggerUrl"], max_size=32 * 1024 * 1024
    ) as ws:
        cdp = _Cdp(ws)
        await cdp.call("Page.enable")
        await cdp.call("Runtime.enable")
        await cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": 1440,
                "height": 900,
                "deviceScaleFactor": 1,
                "mobile": False,
            },
        )
        await cdp.call(
            "Network.setCookie",
            {
                "name": "nika_session",
                "value": cookie.split("=", 1)[1],
                "url": base,
                "httpOnly": True,
            },
        )
        tk_hash = urllib.parse.quote(THREAD_KEY, safe="")
        await cdp.call("Page.navigate", {"url": f"{base}#{tk_hash}"})
        await _wait_until(
            cdp,
            "Boolean(document.querySelector('#feed a[data-ws-path]'))",
        )
        before = await cdp.eval(
            "JSON.stringify(Array.from(document.querySelectorAll('#feed a')).map(a => ({"
            " text: a.textContent, href: a.getAttribute('href'),"
            " wsPath: a.getAttribute('data-ws-path'),"
            " preview: a.getAttribute('data-ws-preview'),"
            " anchor: a.getAttribute('data-ws-anchor'),"
            " target: a.getAttribute('target') })))"
        )
        box = await cdp.eval(
            "(() => { const a = document.querySelector('#feed a[data-ws-path]');"
            " a.scrollIntoView({block:'center'});"
            " const r = a.getBoundingClientRect();"
            " return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()"
        )
        await cdp.call(
            "Input.dispatchMouseEvent",
            {
                "type": "mousePressed",
                "x": box["x"],
                "y": box["y"],
                "button": "left",
                "clickCount": 1,
            },
        )
        await cdp.call(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseReleased",
                "x": box["x"],
                "y": box["y"],
                "button": "left",
                "clickCount": 1,
            },
        )
        await _wait_until(
            cdp,
            "Boolean(document.querySelector('.ap-md h1') &&"
            " document.querySelector('.ap-md h1').textContent.includes('Memory'))",
        )
        shot = await cdp.call("Page.captureScreenshot", {"format": "png"})
        shot_path = await asyncio.to_thread(_save_screenshot, str(shot["data"]))
        after = await cdp.eval(
            "JSON.stringify({"
            " url: location.href,"
            " heading: document.querySelector('.ap-md h1')?.textContent || '',"
            " bodyText: (document.querySelector('.ap-md')?.textContent || '').slice(0, 300),"
            " drawerExpanded: !document.body.classList.contains('ws-drawer-closed'),"
            "})"
        )
        # Second click: in-chat link with #heading fragment scrolls to section.
        await cdp.eval(
            "document.querySelectorAll('#feed a[data-ws-path]')[1].click()"
        )
        anchor_hit = await _wait_until(
            cdp,
            "(() => { const el = document.getElementById('md-一条可验的任务');"
            " if (!el) return ''; const r = el.getBoundingClientRect();"
            " return r.top >= 0 && r.top < 500 ? el.textContent : ''; })()",
        )
        after_dict = json.loads(after)
        after_dict["anchor_heading"] = anchor_hit
        after_dict["screenshot"] = str(shot_path)
        raw_url = f"{base}api/threads/{tk_hash}/workspace/raw?path={DOC_REL}"
        unauth_status = await asyncio.to_thread(_http_status, raw_url)
        return {
            "before": json.loads(before),
            "after": after_dict,
            "unauth_status": unauth_status,
        }


def test_chromium_click_relative_doc_link_opens_preview() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="nika-doc-link-cdp-"))
    ws = tmp / "ws"
    doc_path = ws / DOC_REL
    doc_path.parent.mkdir(parents=True, exist_ok=True)
    doc_path.write_text(DOC_BODY, encoding="utf-8")
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env["PYTHONPATH"] = REPO_SRC + (
        ":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    srv = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _SERVER_SCRIPT,
            str(tmp / "db" / "nika.db"),
            str(ws),
            THREAD_KEY,
            DOC_REL,
            DOC_BODY,
            str(tmp / "port"),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    chrome = subprocess.Popen(
        [
            str(BROWSER),
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--remote-debugging-port=0",
            f"--user-data-dir={tmp / 'profile'}",
            "--window-size=1440,900",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        for _ in range(150):
            if (tmp / "port").is_file():
                break
            if srv.poll() is not None:
                err = srv.stderr.read() if srv.stderr else ""
                raise RuntimeError(f"server exited {srv.returncode}: {err}")
            time.sleep(0.1)
        port = int((tmp / "port").read_text())
        debug_line = ""
        for _ in range(150):
            line = chrome.stderr.readline() if chrome.stderr else ""
            if "DevTools listening on ws://" in line:
                debug_line = line
                break
        assert "DevTools listening on" in debug_line
        debug_port = int(debug_line.split("ws://127.0.0.1:")[1].split("/")[0])
        result = asyncio.run(_run_browser_flow(port, debug_port))
    finally:
        for proc in (chrome, srv):
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
            proc.wait(timeout=10)
        shutil.rmtree(tmp, ignore_errors=True)

    links = result["before"]
    assert links[0]["wsPath"] == DOC_REL
    assert links[0]["preview"] == "1"
    assert links[1]["anchor"] == "#一条可验的任务"
    assert links[2]["wsPath"] is None
    assert links[2]["target"] == "_blank"
    after = result["after"]
    print("CDP_EVIDENCE:", json.dumps(result, ensure_ascii=False))
    assert result["unauth_status"] == 401
    assert after["drawerExpanded"] is True
    assert "Memory、Wiki、Watch" in after["heading"]
    assert "盯着课程资料更新" in after["bodyText"]
    assert "一条可验的任务" in after["anchor_heading"]
    assert urllib.parse.quote(THREAD_KEY, safe="") in after["url"]
