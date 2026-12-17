"""Real headless Chromium CDP verification for chat ref chips & rich images."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import struct
import subprocess
import sys
import time
import urllib.parse
import zlib
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.support.browser import chromium_bin, spawn_chromium
from tests.support.wait import wait_until

REPO_SRC = str(Path(__file__).resolve().parents[1] / "src")
PASSWORD = "cdp-ref-pass"
THREAD_KEY = "web:ref_cdp"


def _png(w: int = 160, h: int = 90) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    raw = b"".join(b"\x00" + b"\x30\x60\x90" * w for _ in range(h))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 1))
        + chunk(b"IEND", b"")
    )


_SERVER_SCRIPT = r"""
import asyncio, hashlib, json, socket, sys
from pathlib import Path
import uvicorn
from nika.web.auth import SingleUserAuth
from nika.contracts import IngressEnvelope, IngressSource, ReplyKind, ReplyTarget
from nika.storage.db import NikaLedger
from nika.runtime.events import OutputEventBus
from nika.im.feishu import FeishuAdapter
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.core.attachments import AttachmentStore, format_attachments_block

async def main() -> None:
    db_path, ws_root, att_root, tk, port_file = sys.argv[1:6]
    ledger = NikaLedger(db_path)
    bus = OutputEventBus(ledger)
    store = AttachmentStore(Path(att_root))
    salt = b"\x44" * 16
    digest = hashlib.pbkdf2_hmac("sha256", b"cdp-ref-pass", salt, 1)
    auth = SingleUserAuth(
        password_hash=f"pbkdf2_sha256$1${salt.hex()}${digest.hex()}"
    )
    deps = HttpDaemonDeps(
        feishu_adapter=FeishuAdapter(scheduler=None, allowlist=frozenset()),
        event_bus=bus, auth=auth, ledger=ledger, attachments=store,
        workspace_roots=(Path(ws_root),),
    )
    await ledger.ensure_thread(thread_key=tk, source="web")
    await ledger.set_thread_workspace(tk, ws_root)
    png = Path(ws_root, "scratch", "flow.png").read_bytes()
    att_ids = []
    for i in range(12):
        ref = store.save_bytes(f"{tk}:s{i}", f"att_{i}.png", "image/png", png)
        att_ids.append(ref.attachment_id)
        prompt = (
            f"第{i}轮 @coder 看 @[file:scratch/flow.png] 与 "
            "@[thread:web:ref_target | 目标卡]\n\n"
            + format_attachments_block([ref])
        )
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id=f"{tk}:e{i}", source=IngressSource.WEB, thread_key=tk,
                prompt=prompt, reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        t = dec.task
        await ledger.mark_task_running(t.task_id)
        await bus.emit(thread_key=tk, task_id=t.task_id, session_id=t.session_id,
                       specialist="main", kind="task_started",
                       payload={"prompt": prompt, "kind": "ingress"})
        md = (
            f"第 {i} 轮结果。\n\n"
            "![工作区流程图](scratch/flow.png)\n\n"
            f"![附件图](/api/attachments/{ref.attachment_id})\n\n"
            "![外部图片](https://external.invalid/tracker.png)\n\n"
            "![恶意](javascript:window.__xss=1)\n\n"
            + ("补充说明段落，撑开高度以验证视口懒加载。\n\n" * 6)
        )
        await bus.emit(thread_key=tk, task_id=t.task_id, session_id=t.session_id,
                       specialist="main", kind="final",
                       payload={"text": md, "alert_reason": "done"})
        await ledger.settle_delivered(t.task_id, f"fm_{t.task_id}", "ok")
    app = create_http_app(deps)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    Path(port_file).write_text(
        json.dumps({"port": port, "att_first": att_ids[0], "att_mid": att_ids[5], "att_last": att_ids[-1]}),
        encoding="utf-8",
    )
    await uvicorn.Server(uvicorn.Config(app, log_level="error")).serve(sockets=[sock])

asyncio.run(main())
"""


class _Cdp:
    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self._id = 0
        self.events: list[dict[str, Any]] = []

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
            if "method" in msg:
                self.events.append(msg)

    async def drain(self, sec: float = 0.5) -> None:
        end = time.monotonic() + sec
        while time.monotonic() < end:
            try:
                msg = json.loads(
                    await asyncio.wait_for(
                        self.ws.recv(),
                        timeout=max(0.02, end - time.monotonic()),
                    )
                )
                if "method" in msg:
                    self.events.append(msg)
            except TimeoutError:
                break

    async def eval(self, expr: str) -> Any:
        res = await self.call(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
        )
        if "exceptionDetails" in res:
            raise RuntimeError(str(res["exceptionDetails"]))
        return res.get("result", {}).get("value")


async def _wait_expr(cdp: _Cdp, expr: str, max_seconds: float = 15.0) -> Any:
    async with asyncio.timeout(max_seconds):
        while True:
            val = await cdp.eval(expr)
            if val:
                return val
            await asyncio.sleep(0.1)
    return None


@pytest.mark.skipif(
    not chromium_bin(), reason="headless Chromium/Chrome unavailable"
)
def test_cdp_chat_refs_images_lazy_loading_and_external_gate(
    tmp_path: Path,
) -> None:
    async def run() -> dict[str, Any]:
        websockets = pytest.importorskip("websockets")
        ws_root = tmp_path / "ws"
        (ws_root / "scratch").mkdir(parents=True)
        ws_img = ws_root / "scratch" / "flow.png"
        ws_img.write_bytes(_png())
        port_file = tmp_path / "port.json"
        env = dict(os.environ)
        env["PYTHONPATH"] = REPO_SRC
        srv = await asyncio.to_thread(
            subprocess.Popen,
            [
                sys.executable, "-c", _SERVER_SCRIPT,
                str(tmp_path / "db.sqlite"), str(ws_root),
                str(tmp_path / "atts"), THREAD_KEY, str(port_file),
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        chrome: subprocess.Popen[str] | None = None
        try:
            await wait_until(
                lambda: port_file.exists(),
                timeout_sec=20.0,
                desc="server ready",
            )
            info = json.loads(port_file.read_text(encoding="utf-8"))
            base = f"http://127.0.0.1:{info['port']}/"

            async def _login() -> str:
                if srv.poll() is not None:
                    raise RuntimeError(
                        f"server exited early (rc={srv.returncode})"
                    )
                try:
                    async with httpx.AsyncClient(
                        trust_env=False, timeout=5.0
                    ) as hc:
                        resp = await hc.post(
                            f"{base}auth/login", json={"password": PASSWORD}
                        )
                    return resp.cookies.get("nika_session") or ""
                except (httpx.HTTPError, ValueError):
                    return ""

            cookie: str = await wait_until(
                _login, timeout_sec=30.0, desc="server http ready"
            )
            async with httpx.AsyncClient(
                trust_env=False,
                cookies={"nika_session": cookie},
            ) as hc:
                r1 = await hc.get(f"{base}api/attachments/{info['att_first']}")
                etag = r1.headers.get("etag", "")
                r2 = await hc.get(
                    f"{base}api/attachments/{info['att_first']}",
                    headers={"If-None-Match": etag},
                )
                disp = r1.headers.get("content-disposition", "")
                att_inline = disp.startswith("inline")
                att_304 = r2.status_code

            chrome, bws = await asyncio.to_thread(
                spawn_chromium, tmp_path / "profile", window_size="1440,900"
            )
            http_base = bws.split("/devtools/", 1)[0].replace("ws://", "http://")

            async def _page() -> dict[str, Any] | None:
                if chrome.poll() is not None:
                    raise RuntimeError(
                        f"Chromium exited early (rc={chrome.returncode})"
                    )
                try:
                    async with httpx.AsyncClient(
                        trust_env=False, timeout=5.0
                    ) as hc:
                        resp = await hc.get(f"{http_base}/json/list")
                        targets = resp.json()
                except (httpx.HTTPError, ValueError):
                    return None
                pages = [t for t in targets if t.get("type") == "page"]
                return pages[0] if pages else None

            page_hit: dict[str, Any] | None = await wait_until(
                _page, timeout_sec=30.0, desc="page target"
            )
            assert page_hit is not None
            page: dict[str, Any] = page_hit
            async with websockets.connect(
                page["webSocketDebuggerUrl"], max_size=32 * 1024 * 1024
            ) as ws:
                cdp = _Cdp(ws)
                await cdp.call("Page.enable")
                await cdp.call("Runtime.enable")
                await cdp.call("Network.enable")
                await cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {
                        "width": 1440, "height": 900,
                        "deviceScaleFactor": 1, "mobile": False,
                    },
                )
                await cdp.call(
                    "Network.setCookie",
                    {
                        "name": "nika_session", "value": cookie,
                        "url": base, "httpOnly": True,
                    },
                )
                tk_hash = urllib.parse.quote(THREAD_KEY, safe="")
                await cdp.call("Page.navigate", {"url": f"{base}#{tk_hash}"})
                await _wait_expr(
                    cdp, "document.querySelectorAll('#feed .turn').length >= 12"
                )
                # Scroll the first turn into view (unpin bottom-follow first).
                await cdp.eval(
                    "(() => { const app = window.__nikaApp;"
                    " app?.feed?.scroller?.unpin?.();"
                    " const f = document.querySelector('#feed');"
                    " f.style.overflowAnchor = 'none'; f.scrollTop = 0;"
                    " f.dispatchEvent(new Event('scroll')); return true; })()"
                )
                await cdp.drain(0.3)
                await cdp.eval(
                    "document.querySelector('#feed .turn').scrollIntoView({block:'start'}); true"
                )
                await _wait_expr(
                    cdp,
                    "Array.from(document.querySelector('#feed .turn').querySelectorAll('img'))"
                    ".some(i => i.getAttribute('src') && i.complete && i.naturalWidth > 0)",
                )
                await cdp.drain(0.6)
                top_state = await cdp.eval(
                    """(() => {
                      const turns = Array.from(document.querySelectorAll('#feed .turn'));
                      const first = turns[0];
                      const last = turns[turns.length - 1];
                      const imgs = Array.from(first.querySelectorAll('img'));
                      const mid = turns[5];
                      const midImgs = Array.from(mid.querySelectorAll('img'));
                      return {
                        firstTop: Math.round(first.getBoundingClientRect().top),
                        lastTop: Math.round(last.getBoundingClientRect().top),
                        chips: first.querySelectorAll('.user-line .ref-chip').length,
                        firstImgs: imgs.map((i) => ({
                          alt: i.alt, src: i.getAttribute('src') || '',
                          loaded: Boolean(i.getAttribute('src') && i.complete && i.naturalWidth > 0),
                          lazy: i.getAttribute('loading'),
                        })),
                        midSrcs: midImgs.map((i) => i.getAttribute('src') || ''),
                        extButtons: first.querySelectorAll('.chat-img-external').length,
                        blocked: first.querySelectorAll('.chat-img-blocked').length,
                        attCards: first.querySelectorAll('.att-out img').length,
                        xss: Boolean(window.__xss),
                      };
                    })()"""
                )
                req_urls_before = [
                    e["params"]["request"]["url"]
                    for e in cdp.events
                    if e.get("method") == "Network.requestWillBeSent"
                ]
                ext_leaked = any(
                    "external.invalid" in u for u in req_urls_before
                )
                mid_att_requested = any(
                    info["att_mid"] in u for u in req_urls_before
                )
                # Scroll middle turn (index 5, never in initial/top view)
                # into view -> IntersectionObserver assigns src on demand.
                await cdp.eval(
                    "document.querySelectorAll('#feed .turn')[5]"
                    ".scrollIntoView({block:'center'}); true"
                )
                await _wait_expr(
                    cdp,
                    "Array.from(document.querySelectorAll('#feed .turn')[5].querySelectorAll('img'))"
                    ".some(i => i.getAttribute('src') && i.complete && i.naturalWidth > 0)",
                )
                after_scroll = await cdp.eval(
                    "Array.from(document.querySelectorAll('#feed .turn')[5].querySelectorAll('img'))"
                    ".map(i => ({ src: i.getAttribute('src') || '', ok: i.complete && i.naturalWidth > 0 }))"
                )
                # Click a chat workspace image -> opens preview drawer.
                await cdp.eval(
                    "(() => { const im = document.querySelectorAll('#feed .turn')[5]"
                    ".querySelector('img.chat-img'); im.scrollIntoView({block:'center'}); im.click(); return true; })()"
                )
                preview_open = bool(
                    await _wait_expr(
                        cdp,
                        "Boolean(window.__nikaApp?.wsDrawer?.activeTab === 'preview'"
                        " && document.querySelector('#wsPanePreview:not(.hidden) img'))",
                        max_seconds=5.0,
                    )
                )
                race_copy = await cdp.eval(
                    """(() => {
                      const feed = window.__nikaApp.feed;
                      const att = {
                        attachment_id: 'att_cdp_race', filename: 'race.png',
                        mime_type: 'image/png', width: 40, height: 20,
                        url: '/api/attachments/att_cdp_race',
                      };
                      const prompt = '@coder 看 @[file:scratch/flow.png]';
                      // A1: task_started SSE arrives before POST echo
                      feed.historicalOnly = false;
                      feed.applyEvent({
                        kind: 'task_started', task_id: 'cdp_race', specialist: 'main',
                        session_id: 's_race',
                        payload: { kind: 'ingress', prompt, status: 'running' },
                      });
                      feed.appendUserMessage(prompt, 'cdp_race', {
                        specialist: 'main', sessionId: 's_race', attachments: [att],
                      });
                      const view = feed.turns.get('cdp_race');
                      const raceAtts = view.root.querySelectorAll('.att-out').length;
                      const raceLines = view.root.querySelectorAll('.user-line').length;
                      // A2: real browser selection copy on .user-line
                      const line = view.root.querySelector('.user-line-text');
                      const range = document.createRange();
                      range.selectNodeContents(line);
                      const sel = document.getSelection();
                      sel.removeAllRanges();
                      sel.addRange(range);
                      const dt = new DataTransfer();
                      const ev = new ClipboardEvent('copy', {
                        clipboardData: dt, bubbles: true, cancelable: true,
                      });
                      view.root.querySelector('.user-line').dispatchEvent(ev);
                      sel.removeAllRanges();
                      view.root.remove();
                      feed.turns.delete('cdp_race');
                      return {
                        raceAtts, raceLines,
                        copied: dt.getData('text/plain'),
                        prevented: ev.defaultPrevented,
                      };
                    })()"""
                )
                stream_img = await cdp.eval(
                    """(async () => {
                      const { MarkdownStreamView } = await import('/static/stream_markdown.js');
                      const { mountChatImages, createChatImageLazyLoader } = await import('/static/ref_render.js');
                      const host = document.createElement('div');
                      host.style.cssText = 'position:fixed;left:0;top:0;width:400px;height:300px;z-index:9999';
                      document.body.appendChild(host);
                      const lazy = createChatImageLazyLoader();
                      let activeObserved = 0;
                      const OrigIO = globalThis.IntersectionObserver;
                      globalThis.IntersectionObserver = class extends OrigIO {
                        constructor(cb, opts) {
                          const live = new Set();
                          super((entries, obs) => {
                            cb(entries.filter((e) => live.has(e.target)), obs);
                          }, opts);
                          this._live = live;
                        }
                        observe(el) { this._live.add(el); activeObserved = this._live.size; super.observe(el); }
                        unobserve(el) { this._live.delete(el); activeObserved = this._live.size; super.unobserve(el); }
                      };
                      const view = new MarkdownStreamView(document, host);
                      view.onBlockMounted = (el) => mountChatImages(el, document, {
                        threadKey: 'web:ref_cdp',
                        observeImage: (im) => lazy.observe(im),
                        lazyLoader: lazy,
                      });
                      view.update('前文 ![流程图](scratch/flow.png)', true);
                      const first = host.querySelector('img');
                      first.dataset.probe = 'original';
                      lazy.load(first);
                      const firstSrc = first.getAttribute('src');
                      let maxLive = activeObserved;
                      for (let k = 1; k <= 5; k++) {
                        view.update('前文 ![流程图](scratch/flow.png) 追加片段 ' + k, true);
                        maxLive = Math.max(maxLive, activeObserved);
                      }
                      globalThis.IntersectionObserver = OrigIO;
                      const last = host.querySelector('img');
                      const sameNode = first === last && last.dataset.probe === 'original';
                      const srcKept = last.getAttribute('src') === firstSrc;
                      lazy.disconnect();
                      host.remove();
                      return { sameNode, srcKept, maxLive };
                    })()"""
                )
                return {
                    "att_inline": att_inline,
                    "att_304": att_304,
                    "top_state": top_state,
                    "ext_leaked": ext_leaked,
                    "mid_att_requested_offscreen": mid_att_requested,
                    "after_scroll": after_scroll,
                    "preview_open": preview_open,
                    "race_copy": race_copy,
                    "stream_img": stream_img,
                }
        finally:
            if chrome is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(chrome.pid, signal.SIGKILL)
                chrome.wait()
            with contextlib.suppress(ProcessLookupError):
                os.killpg(srv.pid, signal.SIGKILL)
            srv.wait()

    out = asyncio.run(run())
    assert out["att_inline"] is True, out
    assert out["att_304"] == 304, out
    top = out["top_state"]
    assert top["lastTop"] > 900, out
    assert top["chips"] == 3, out
    assert top["attCards"] == 1, out
    assert top["extButtons"] == 1, out
    assert top["blocked"] == 1, out
    assert top["xss"] is False, out
    assert any(
        "workspace/raw" in im["src"] and im["loaded"]
        for im in top["firstImgs"]
    ), out
    assert out["ext_leaked"] is False, out
    assert all(src == "" for src in top["midSrcs"]), out
    assert out["mid_att_requested_offscreen"] is False, out
    assert any(im["ok"] for im in out["after_scroll"]), out
    assert out["preview_open"] is True, out
    rc = out["race_copy"]
    assert rc["raceAtts"] == 1 and rc["raceLines"] == 1, out
    assert rc["prevented"] is True, out
    assert rc["copied"] == "@coder 看 @[file:scratch/flow.png]", out
    si = out["stream_img"]
    assert si["sameNode"] is True and si["srcKept"] is True, out
    assert si["maxLive"] <= 1, out
