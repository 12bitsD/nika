"""HTTP API + real headless Chrome CDP click-through for the Skill Proposal board."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
import uvicorn

from nika.core.tools import NikaToolRuntime
from nika.daemon.assembly import ALL_DECLARED_TOOLS
from nika.daemon.dreaming import SkillProposal, write_skill_proposals
from nika.im.feishu import FeishuAdapter
from nika.skills.packs import load_specialist_packs
from nika.skills.skill_admin import SkillAdmin
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support.wait import wait_until
from tests.test_skill_proposals_rsi import _RealRsiScriptedProvider

REPO_ROOT = Path(__file__).resolve().parents[1]
_CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
)


def _chrome_binary() -> str:
    for cand in _CHROME_CANDIDATES:
        if Path(cand).is_file():
            return cand
    found = shutil.which("chromium") or shutil.which("google-chrome")
    return found or ""


class _BoardCdp:
    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self.seq = 0
        self.errors: list[str] = []

    async def cmd(
        self, method: str, params: dict[str, Any] | None = None
    ) -> Any:
        self.seq += 1
        mid = self.seq
        await self.ws.send(
            json.dumps({"id": mid, "method": method, "params": params or {}})
        )
        while True:
            raw = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=20))
            method = raw.get("method")
            if method == "Page.javascriptDialogOpening":
                await self.ws.send(
                    json.dumps(
                        {
                            "id": 99999,
                            "method": "Page.handleJavaScriptDialog",
                            "params": {"accept": True},
                        }
                    )
                )
                continue
            if method == "Runtime.exceptionThrown":
                self.errors.append(str(raw["params"]["exceptionDetails"]))
            if raw.get("id") == mid:
                if "error" in raw:
                    raise RuntimeError(f"{method}: {raw['error']}")
                return raw.get("result", {})

    async def eval(self, expr: str) -> Any:
        res = await self.cmd(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
        )
        return res.get("result", {}).get("value")

    async def diagnostics(self) -> str:
        try:
            dom = await self.eval(
                "(async () => {"
                "  let dashStatus = null;"
                "  try {"
                "    const r = await fetch('/api/dashboard?days=14&include_memory=0');"
                "    dashStatus = r.status;"
                "  } catch (e) { dashStatus = String(e); }"
                "  return JSON.stringify({"
                "    url: location.href,"
                "    ready: document.readyState,"
                "    loginCls: document.getElementById('loginView')?.className,"
                "    appCls: document.getElementById('appView')?.className,"
                "    overlayCls: document.getElementById('dashboardOverlay')?.className,"
                "    dashStatus,"
                "    tabs: [...document.querySelectorAll('.dash-tab')].map(x => x.textContent.trim()),"
                "    memItems: [...document.querySelectorAll('.dash-mem-item')].map(x => x.textContent.trim()),"
                "    loading: document.body.textContent.includes('正在汇总盯盘、用量与记忆'),"
                "  });"
                "})()"
            )
        except Exception as exc:
            dom = f"<eval failed: {exc}>"
        return f"dom={dom} | js_errors={self.errors}"

    async def wait_for(self, expr: str, max_wait: float = 30.0) -> None:
        try:
            await wait_until(
                lambda: self.eval(expr),
                timeout_sec=max_wait,
                interval=0.05,
                desc=expr,
            )
        except TimeoutError as exc:
            raise AssertionError(
                f"CDP wait_for timed out: {expr} | {await self.diagnostics()}"
            ) from exc


_APP_READY_EXPR = (
    "document.readyState === 'complete'"
    " && document.getElementById('appView')"
    " && !document.getElementById('appView').classList.contains('hidden')"
    " && document.getElementById('loginView')?.classList.contains('hidden')"
)


async def _open_skill_proposals_nav(cdp: _BoardCdp) -> None:
    """Wait for app boot, open dashboard, and enter Memory -> Skill Proposals."""
    await cdp.wait_for(_APP_READY_EXPR, max_wait=30.0)

    async def _overlay_open() -> bool:
        opened = await cdp.eval(
            "!document.getElementById('dashboardOverlay')?.classList.contains('hidden')"
        )
        if not opened:
            await cdp.eval("document.getElementById('dashboardBtn')?.click()")
        return bool(opened)

    try:
        overlay_ok: bool = await wait_until(
            _overlay_open, timeout_sec=30.0, desc="dashboard overlay visible"
        )
        assert overlay_ok
        mem_tab = (
            "[...document.querySelectorAll('.dash-tab')]"
            ".find((x) => x.textContent.trim() === '记忆')"
        )
        tab_ready: bool = await wait_until(
            lambda: cdp.eval(f"!!{mem_tab}"),
            timeout_sec=30.0,
            desc="dashboard memory tab rendered",
        )
        assert tab_ready
        await cdp.eval(f"{mem_tab}.click()")
        nav_btn = (
            "[...document.querySelectorAll('.dash-mem-item')]"
            ".find((x) => x.textContent.includes('技能提案'))"
        )

        async def _nav_ready() -> bool:
            if await cdp.eval(f"!!{nav_btn}"):
                return True
            loading = await cdp.eval(
                "document.body.textContent.includes('正在汇总盯盘、用量与记忆')"
            )
            if not loading:
                await cdp.eval(f"{mem_tab}?.click()")
            return False

        nav_ready: bool = await wait_until(
            _nav_ready, timeout_sec=30.0, desc="skill proposals nav item rendered"
        )
        assert nav_ready
    except TimeoutError as exc:
        raise AssertionError(f"{exc} | {await cdp.diagnostics()}") from exc
    await cdp.eval(f"{nav_btn}.click()")


def _spawn_chrome(profile: Path, port: int) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [
            _chrome_binary(),
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            f"--user-data-dir={profile}",
            f"--remote-debugging-port={port}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


async def _start_board_server(
    tmp_path: Path,
) -> tuple[Any, int, str, Path, Path]:
    mem = tmp_path / "memory"
    home = tmp_path / "home"
    home.mkdir(parents=True)
    write_skill_proposals(
        mem,
        [
            SkillProposal(
                title="配置快速核对",
                trigger="用户询问 config.toml 配置项时",
                do_instead="先用 read 读取 config.toml，直接回答具体数值",
                evidence="USER: 查配置先读文件直接给数值",
                evidence_tier="user_explicit",
                route="procedure",
                skill_name="config-quick-check",
                role="main",
            ),
            SkillProposal(
                title="偏好建议示例",
                trigger="汇报",
                do_instead="先列风险项",
                route="preference",
                evidence_tier="user_explicit",
            ),
        ],
        repo_root=REPO_ROOT,
        home_dir=home,
    )
    packs = load_specialist_packs(
        REPO_ROOT / "specialists", available_tools=ALL_DECLARED_TOOLS
    )
    admin = SkillAdmin(
        repo_root=REPO_ROOT,
        home_dir=home,
        packs=packs,
        runtime=NikaToolRuntime(),
    )
    provider = _RealRsiScriptedProvider()
    ledger = NikaLedger(tmp_path / "board.db")
    auth = SingleUserAuth.from_plaintext("board-pass")
    deps = HttpDaemonDeps(
        feishu_adapter=FeishuAdapter(
            scheduler=cast(Any, SimpleNamespace()), allowlist=frozenset()
        ),
        auth=auth,
        ledger=ledger,
        memory_dir=mem,
        skill_admin=admin,
        model_router=provider,
    )
    app = create_http_app(deps)
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(64)
    sock.set_inheritable(True)
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="error", lifespan="off"
        )
    )
    task = asyncio.create_task(server.serve(sockets=[sock]))
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.02)
    token = auth.login("127.0.0.1", "board-pass").token
    return (server, task, ledger), port, token, mem, home


async def test_skill_proposals_http_api_gates_and_draft_invalidation(
    tmp_path: Path,
) -> None:
    handle, port, token, mem, home = await _start_board_server(tmp_path)
    server, task, ledger = handle
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            assert (await c.get("/api/skill-proposals")).status_code == 401
            c.cookies.set("nika_session", token)
            items = (await c.get("/api/skill-proposals")).json()["proposals"]
            proc = next(x for x in items if x["route"] == "procedure")
            pid = proc["id"]
            assert proc["can_enable"] is False
            r0 = await c.post(
                f"/api/skill-proposals/{pid}/enable", json={"confirm": True}
            )
            assert r0.status_code == 400
            ev = await c.post(
                f"/api/skill-proposals/{pid}/evaluate",
                json={"wait": True, "specialist": "main", "max_cases": 1},
            )
            assert ev.status_code == 200, ev.text
            evaluated = ev.json()["proposal"]
            assert evaluated["can_enable"] is True
            assert evaluated["evaluation"]["hard_gate_all"] is True
            edited = await c.post(
                f"/api/skill-proposals/{pid}/draft",
                json={
                    "draft_skill_md": evaluated["draft_skill_md"]
                    + "\n2. 补充默认值出处。\n"
                },
            )
            assert edited.status_code == 200
            after_edit = edited.json()["proposal"]
            assert after_edit["can_enable"] is False
            assert after_edit["evaluation_stale"] is True
            assert not (home / "skills").exists() or not list(
                (home / "skills").iterdir()
            )
    finally:
        server.should_exit = True
        await task
        await ledger.close()


@pytest.mark.skipif(
    not _chrome_binary(), reason="Chrome/Chromium not installed"
)
async def test_skill_proposals_real_chrome_click_loop(tmp_path: Path) -> None:
    import websockets

    handle, port, token, _mem, home = await _start_board_server(tmp_path)
    server, task, ledger = handle
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        cdp_port = s.getsockname()[1]
    chrome = _spawn_chrome(tmp_path / "chrome-profile", cdp_port)
    try:
        ws_url = ""
        async with httpx.AsyncClient() as hc:
            for _ in range(100):
                try:
                    targets = (
                        await hc.get(f"http://127.0.0.1:{cdp_port}/json")
                    ).json()
                    page = next(
                        (t for t in targets if t.get("type") == "page"), None
                    )
                    if page:
                        ws_url = page["webSocketDebuggerUrl"]
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.05)
        assert ws_url, "Chrome DevTools endpoint did not start"
        async with websockets.connect(ws_url, max_size=16 * 1024 * 1024) as ws:
            cdp = _BoardCdp(ws)
            await cdp.cmd("Page.enable")
            await cdp.cmd("Runtime.enable")
            await cdp.cmd("Network.enable")
            await cdp.cmd(
                "Network.setCookie",
                {
                    "name": "nika_session",
                    "value": token,
                    "domain": "127.0.0.1",
                    "path": "/",
                },
            )
            await cdp.cmd(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": 1440,
                    "height": 900,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
            )
            await cdp.cmd("Page.navigate", {"url": f"http://127.0.0.1:{port}/"})
            await _open_skill_proposals_nav(cdp)
            card_sel = ".dash-skill-card[data-proposal-id]"
            await cdp.wait_for(
                f"!!document.querySelector('{card_sel} .sp-draft-editor')"
            )
            before = await cdp.eval(
                f"(() => {{ const c = document.querySelector('{card_sel}'); return {{"
                "disabled: c.querySelector('.sp-enable').disabled,"
                "target: c.querySelector('.sp-target').textContent,"
                "hasDraft: c.querySelector('.sp-draft-editor').value.includes('name: config-quick-check')"
                "}; })()"
            )
            assert before["disabled"] is True and before["hasDraft"] is True
            assert "config-quick-check" in before["target"]

            await cdp.eval(
                f"document.querySelector('{card_sel} .sp-run-eval').click()"
            )
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}"
            ) as hc:
                hc.cookies.set("nika_session", token)
                for _ in range(100):
                    items = (await hc.get("/api/skill-proposals")).json()[
                        "proposals"
                    ]
                    p = next(x for x in items if x["route"] == "procedure")
                    if p.get("evaluation", {}).get("status") == "completed":
                        break
                    await asyncio.sleep(0.1)
                assert p["can_enable"] is True
            await cdp.cmd("Page.reload")
            await _open_skill_proposals_nav(cdp)
            await cdp.wait_for(
                f"document.querySelector('{card_sel} .sp-enable')?.disabled === false"
            )
            eval_text = await cdp.eval(
                f"document.querySelector('{card_sel} .sp-eval-summary').textContent"
            )
            assert (
                "硬门禁 全部通过" in eval_text and "匹配当前草稿" in eval_text
            )

            await cdp.eval(
                f"document.querySelector('{card_sel} .sp-enable').click()"
            )
            await cdp.wait_for(
                f"document.querySelector('{card_sel} .sp-status')?.textContent === '已启用'"
            )
            assert (
                home / "skills" / "config-quick-check" / "SKILL.md"
            ).is_file()

            await cdp.eval(
                f"(() => {{ const ta = document.querySelector('{card_sel} .sp-draft-editor');"
                " ta.value += '\\n2. 附上配置默认值出处。\\n'; return true; })()"
            )
            await cdp.eval(
                f"document.querySelector('{card_sel} .sp-save-draft').click()"
            )
            await cdp.wait_for(
                f"document.querySelector('{card_sel} .sp-eval-summary')?.textContent.includes('旧评测已失效')"
            )
            stale_disabled = await cdp.eval(
                f"document.querySelector('{card_sel} .sp-enable').disabled"
            )
            assert stale_disabled is True

            await cdp.eval(
                f"document.querySelector('{card_sel} .sp-revoke').click()"
            )
            await cdp.wait_for(
                f"document.querySelector('{card_sel} .sp-status')?.textContent === '已撤回'"
            )
            assert not (home / "skills" / "config-quick-check").exists()

            await cdp.eval(
                f"document.querySelector('{card_sel} .sp-reject').click()"
            )
            await cdp.wait_for(
                f"document.querySelector('{card_sel} .sp-status')?.textContent === '已拒绝'"
            )
            assert not cdp.errors, cdp.errors
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(chrome.pid, signal.SIGKILL)
        await asyncio.to_thread(chrome.wait)
        server.should_exit = True
        await task
        await ledger.close()
