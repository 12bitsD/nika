from __future__ import annotations

import asyncio
import inspect
import json
import os
import subprocess
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from nextloop import (
    CandidateRequest,
    EventStore,
    EventType,
    FinishReason,
    LoopConfig,
    ModelResponse,
    NewEvent,
    SQLiteEventStore,
)

from nika.contracts import (
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    SpecialistId,
    TaskStatus,
)
from nika.core.tool_provenance import ProvenanceEventStore
from nika.core.tools import NikaToolRuntime
from nika.daemon.assembly import ALL_DECLARED_TOOLS
from nika.eval.fixtures import (
    InMemoryFeishuDocStore,
    LocalPocketContractServer,
    init_git_repo,
)
from nika.im.feishu import RecordedFeishuTransport
from nika.im.feishu_doc import register_feishu_doc_tools
from nika.im.pocket import (
    PocketAdapter,
    PocketAdapterDeps,
    PocketCallbackNotice,
    PocketRpcClient,
    register_pocket_tools,
)
from nika.memory.wiki import WikiMount, register_wiki_tools
from nika.runtime.delivery import SchedulerDeps
from nika.runtime.events import OutputEventBus
from nika.runtime.scheduler import ORCHESTRATION_TOOLS, NikaScheduler
from nika.runtime.sessions import register_session_tools
from nika.skills.packs import SpecialistPack, load_specialist_packs
from nika.storage.db import NikaLedger
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


class StaticModelProvider:
    def __init__(self, *responses: ModelResponse | str) -> None:
        self._responses = list(responses)
        self.requests: list[CandidateRequest] = []

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del attempt, cancel
        self.requests.append(request)
        if not self._responses:
            return ModelResponse(content="ok", finish_reason=FinishReason.STOP)
        response = self._responses.pop(0)
        if isinstance(response, str):
            return ModelResponse(
                content=response, finish_reason=FinishReason.STOP
            )
        return response


class ScriptedModelProvider(StaticModelProvider):
    def __init__(
        self,
        responses: Sequence[ModelResponse | str],
        on_call: Callable[[int], None] | None = None,
    ) -> None:
        super().__init__(*responses)
        self._on_call = on_call

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del attempt
        self.requests.append(request)
        if self._on_call is not None:
            self._on_call(len(self.requests))
        if cancel.is_set():
            return ModelResponse(finish_reason=FinishReason.CANCELLED)
        if not self._responses:
            return ModelResponse(content="ok", finish_reason=FinishReason.STOP)
        response = self._responses.pop(0)
        if isinstance(response, str):
            return ModelResponse(
                content=response, finish_reason=FinishReason.STOP
            )
        return response


class AckModelProvider:
    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del attempt, cancel
        last = request.messages[-1].content or ""
        if last.startswith("Available Skills:\n"):
            last = last.split("\n\n", 1)[-1]
        if last.startswith("[RuntimeContext:"):
            last = last.split("\n", 1)[-1]
        if last.startswith("[MessageContext]"):
            last = last.split("\n\n", 1)[-1]
        if last.startswith("[QueueReminder]"):
            last = last.split("\n\n", 1)[-1]
        return ModelResponse(
            content=f"ACK:{last[:40]}", finish_reason=FinishReason.STOP
        )


@dataclass
class LedgerStore:
    path: Path
    ledger: NikaLedger
    store: EventStore
    raw_store: SQLiteEventStore | None = None

    async def close(self) -> None:
        if self.raw_store is not None:
            self.raw_store.close()
        else:
            close_fn = getattr(self.store, "close", None)
            if callable(close_fn):
                res = close_fn()
                if inspect.isawaitable(res):
                    await res
        await self.ledger.close()


def build_ledger_store(path: Path) -> LedgerStore:
    raw = SQLiteEventStore(str(path))
    return LedgerStore(path, NikaLedger(path), ProvenanceEventStore(raw), raw)


def make_minimal_packs(
    *specialists: SpecialistId,
) -> dict[SpecialistId, SpecialistPack]:
    selected = specialists or (SpecialistId.MAIN, SpecialistId.CODER)
    return {
        specialist: SpecialistPack(
            specialist=specialist,
            tools=frozenset(),
            skills=(),
            loop_config=LoopConfig(system_prompt=str(specialist)),
        )
        for specialist in selected
    }


def make_scheduler_deps(
    storage: LedgerStore,
    provider: object,
    runtime: NikaToolRuntime,
    *,
    packs: dict[SpecialistId, SpecialistPack] | None = None,
    feishu_transport: RecordedFeishuTransport | None = None,
    pocket_callback_sender: Callable[[PocketCallbackNotice], Awaitable[None]]
    | None = None,
) -> SchedulerDeps:
    return SchedulerDeps(
        ledger=storage.ledger,
        store=storage.store,
        provider=provider,  # type: ignore[arg-type]
        runtime=runtime,
        packs=packs if packs is not None else make_minimal_packs(),
        feishu_transport=feishu_transport or RecordedFeishuTransport(),
        pocket_callback_sender=pocket_callback_sender,
        event_bus=OutputEventBus(storage.ledger),
    )


@dataclass
class SchedulerStack:
    storage: LedgerStore
    runtime: NikaToolRuntime
    tx: RecordedFeishuTransport
    sched: NikaScheduler

    @property
    def ledger(self) -> NikaLedger:
        return self.storage.ledger

    @property
    def store(self) -> EventStore:
        return self.storage.store


@asynccontextmanager
async def scheduler_stack(
    tmp_path: Path,
    *,
    provider: object | None = None,
    tx: RecordedFeishuTransport | None = None,
    pocket_sender: Callable[[PocketCallbackNotice], Awaitable[None]]
    | None = None,
) -> AsyncIterator[SchedulerStack]:
    storage = build_ledger_store(tmp_path / "scheduler.db")
    runtime = NikaToolRuntime()
    transport = tx or RecordedFeishuTransport()
    deps = make_scheduler_deps(
        storage,
        provider or StaticModelProvider(),
        runtime,
        feishu_transport=transport,
        pocket_callback_sender=pocket_sender,
    )
    sched = NikaScheduler(deps)
    try:
        yield SchedulerStack(storage, runtime, transport, sched)
    finally:
        await sched.close()
        await storage.close()


def register_integration_tools(
    tmp_path: Path,
    runtime: NikaToolRuntime,
    store: EventStore,
    ledger: NikaLedger,
    *,
    client: httpx.AsyncClient | None = None,
    isolated_mounts: bool = False,
    work_files: Mapping[str, str] | None = None,
    personal_files: Mapping[str, str] | None = None,
) -> None:
    init_git_repo(tmp_path / "work", work_files or {"a.md": "# A\n"})
    init_git_repo(tmp_path / "personal", personal_files or {"b.md": "# B\n"})
    scratch = tmp_path / "scratch"
    workspace = tmp_path / "ws"
    if isolated_mounts:
        scratch.mkdir(exist_ok=True)
        workspace.mkdir(exist_ok=True)
    register_wiki_tools(
        runtime,
        WikiMount(
            tmp_path / "work",
            tmp_path / "personal",
            scratch_roots=(scratch,) if isolated_mounts else (),
        ),
        extra_read_roots=(workspace, scratch) if isolated_mounts else (),
    )
    register_session_tools(runtime, store, ledger)
    from nika.workspace.plan_mode import register_plan_tools

    register_plan_tools(runtime, ledger)
    register_workspace_tools(
        runtime,
        WorkspaceMount(
            roots=(workspace,) if isolated_mounts else (tmp_path,),
            scratch_roots=(scratch,) if isolated_mounts else (),
            denied_write_roots=(
                (tmp_path / "work", tmp_path / "personal")
                if isolated_mounts
                else ()
            ),
        ),
    )
    register_feishu_doc_tools(runtime, InMemoryFeishuDocStore())
    if client is not None:
        register_pocket_tools(
            runtime, PocketRpcClient("http://pocket.local", "tok", client)
        )


def load_integration_packs(
    runtime: NikaToolRuntime, *, extra_tools: Sequence[str] = ()
) -> dict[SpecialistId, SpecialistPack]:
    return load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=[
            *ALL_DECLARED_TOOLS,
            *(spec.name for spec in runtime.catalog()),
            *extra_tools,
            *ORCHESTRATION_TOOLS,
        ],
        shared_skills_dir=REPO_ROOT / "skills",
    )


@dataclass
class IntegrationStack:
    db_path: Path
    ledger: NikaLedger
    store: EventStore
    tx: RecordedFeishuTransport
    pocket_srv: LocalPocketContractServer
    pocket_adapter: PocketAdapter
    sched: NikaScheduler


@asynccontextmanager
async def integration_stack(tmp_path: Path) -> AsyncIterator[IntegrationStack]:
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    try:
        tx = RecordedFeishuTransport()
        srv = LocalPocketContractServer(agent_token="tok")
        async with pocket_http_client(srv) as client:
            runtime = NikaToolRuntime()
            register_integration_tools(
                tmp_path,
                runtime,
                storage.store,
                storage.ledger,
                client=client,
                isolated_mounts=True,
            )
            adapter = PocketAdapter(
                PocketAdapterDeps(
                    webhook_secret="pkt_wh_sec",
                    http_client=client,
                    feishu_transport=tx,
                    owner_dm_channel="oc_owner",
                    allowed_callback_origin="http://pocket.local",
                )
            )
            sched = NikaScheduler(
                SchedulerDeps(
                    ledger=storage.ledger,
                    store=storage.store,
                    provider=AckModelProvider(),
                    runtime=runtime,
                    packs=load_integration_packs(runtime),
                    feishu_transport=tx,
                    pocket_callback_sender=adapter.deliver_callback,
                )
            )
            adapter.bind_scheduler(sched)
            try:
                yield IntegrationStack(
                    db_path=storage.path,
                    ledger=storage.ledger,
                    store=storage.store,
                    tx=tx,
                    pocket_srv=srv,
                    pocket_adapter=adapter,
                    sched=sched,
                )
            finally:
                await sched.close()
    finally:
        await storage.close()


@asynccontextmanager
async def pocket_http_client(
    server: LocalPocketContractServer,
) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=server.asgi_transport(),
        base_url="http://pocket.local",
        trust_env=False,
    ) as client:
        yield client


@asynccontextmanager
async def asgi_http_client(
    app: object, *, base_url: str = "http://test.local"
) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),  # type: ignore[arg-type]
        base_url=base_url,
        trust_env=False,
    ) as client:
        yield client


def minimal_config_toml(
    home: Path,
    *,
    db_path: Path | None = None,
    recorded: bool = False,
    feishu_extra: str = "",
) -> str:
    source = "recorded" if recorded else "none"
    return f"""[runtime]
home_dir = "{home}"
db_path = "{db_path or home / "nika.storage.db"}"
memory_dir = "{home / "memory"}"
extensions_dir = "{home / "extensions"}"
attachments_dir = "{home / "attachments"}"
[feishu]
credentials_source = "{source}"
{feishu_extra}"""


def write_minimal_config(
    path: Path,
    home: Path,
    *,
    db_path: Path | None = None,
    recorded: bool = False,
    feishu_extra: str = "",
    extra: str = "",
) -> None:
    path.write_text(
        minimal_config_toml(
            home,
            db_path=db_path,
            recorded=recorded,
            feishu_extra=feishu_extra,
        )
        + extra,
        encoding="utf-8",
    )


async def wait_for_condition(
    predicate: Callable[[], bool | Awaitable[bool]], *, attempts: int = 300
) -> None:
    for _ in range(attempts):
        res = predicate()
        ok = bool(await res) if inspect.isawaitable(res) else bool(res)
        if ok:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Timed out waiting for asynchronous condition")


async def seed_running_task(
    ledger: NikaLedger,
    store: SQLiteEventStore,
    event_id: str,
    events: list[NewEvent],
) -> str:
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=event_id,
            source=IngressSource.FEISHU,
            thread_key=f"feishu:dm:{event_id}",
            prompt=f"prompt {event_id}",
            reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, f"oc_{event_id}"),
        )
    )
    assert dec.task is not None
    await ledger.set_task_status(dec.task.task_id, TaskStatus.RUNNING)
    epoch, seq, _ = await store.attach_writer(dec.task.session_id, force=True)
    await store.append(dec.task.session_id, epoch, seq + 1, events)
    return dec.task.task_id


async def seed_crash_states(
    ledger: NikaLedger, store: SQLiteEventStore
) -> tuple[str, str, str]:
    pend_id = await seed_running_task(
        ledger,
        store,
        "ev_pend",
        [
            NewEvent(EventType.TURN_START, 1, 0, payload={"input_id": "e1"}),
            NewEvent(
                EventType.FINAL_MESSAGE,
                1,
                1,
                payload={
                    "final_message_id": "fm_crash_1",
                    "content": "RECOVERED_FINAL_OK",
                },
            ),
        ],
    )
    mid_id = await seed_running_task(
        ledger,
        store,
        "ev_mid",
        [NewEvent(EventType.TURN_START, 1, 0, payload={"input_id": "e2"})],
    )
    d_q = await ledger.accept_ingress(
        IngressEnvelope(
            event_id="ev_queued",
            source=IngressSource.FEISHU,
            thread_key="feishu:dm:oc_q",
            prompt="queued before crash",
            reply_target=ReplyTarget(ReplyKind.FEISHU_CARD, "oc_q"),
        )
    )
    assert d_q.task is not None
    return (pend_id, mid_id, d_q.task.task_id)



def chat_message_payload(role: str, content: str) -> dict[str, Any]:
    return {
        "message": {
            "role": role,
            "content": content,
            "name": None,
            "tool_call_id": None,
            "tool_calls": [],
            "provider_data": {},
        }
    }


async def record_session_turn(
    store: SQLiteEventStore,
    session_id: str,
    turn: int,
    events: Sequence[tuple[EventType, int, Mapping[str, Any]]],
    *,
    input_id: str = "",
    input_content: str = "",
) -> None:
    """Append real nextloop session_events for one turn."""
    epoch, seq, _ = await store.attach_writer(session_id, force=True)
    batch: list[NewEvent] = []
    if input_id or input_content:
        batch.append(
            NewEvent(
                EventType.INPUT_ACCEPTED,
                turn,
                0,
                payload={"input_id": input_id, "content": input_content},
            )
        )
    for event_type, step, payload in events:
        batch.append(
            NewEvent(event_type, turn, step, payload=dict(payload))
        )
    if batch:
        await store.append(session_id, epoch, seq + 1, batch)


async def seed_dreamed_db(db_path: Path, event_id: str) -> str:
    ledger = NikaLedger(db_path)
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id=event_id,
                source="web",
                thread_key=f"web:{event_id}",
                prompt="seed status",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await ledger.settle_delivered(dec.task.task_id, "fm_status", "Done.")
        await ledger.mark_thread_dreamed(f"web:{event_id}")
        latest = await ledger.latest_dreamed_at()
        assert latest is not None
        return latest
    finally:
        await ledger.close()


STATIC_URI = (REPO_ROOT / "src/nika/web/static").as_uri() + "/"

WEB_DOM_STUB = r"""
class FakeClassList {
  constructor() { this.set = new Set(); }
  add(...cs) { cs.forEach((c) => this.set.add(c)); }
  remove(...cs) { cs.forEach((c) => this.set.delete(c)); }
  contains(c) { return this.set.has(c); }
  toggle(c, force) {
    const want = force === undefined ? !this.set.has(c) : Boolean(force);
    if (want) { this.set.add(c); } else { this.set.delete(c); }
    return want;
  }
}
class FakeEl {
  constructor(tag = 'div') {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attrs = {};
    this.dataset = {};
    this.style = {};
    this.classList = new FakeClassList();
    this._text = '';
    this._innerHTML = '';
    this.value = '';
    this.scrollTop = 0;
    this.scrollHeight = 40;
    this.clientHeight = 0;
    this.listeners = {};
  }
  get ownerDocument() { return fakeDoc; }
  get textContent() {
    return this._text + this.children.map((c) => c.textContent).join('');
  }
  set textContent(v) { this._text = String(v ?? ''); this.children = []; }
  set className(v) {
    this.attrs.class = v;
    this.classList.set = new Set(v.split(/\s+/).filter(Boolean));
  }
  get className() { return [...this.classList.set].join(' '); }
  set innerHTML(v) { this._innerHTML = v; this._text = ''; this.children = []; }
  get innerHTML() {
    return this._innerHTML + this.children.map((c) => c.innerHTML).join('');
  }
  setAttribute(k, v) { this.attrs[k] = String(v); this[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? this[k] ?? null; }
  append(...nodes) {
    for (const n of nodes) {
      if (n && n.nodeType === 11) { this.append(...n.children); continue; }
      if (n && typeof n === 'object') { n.parentNode = this; this.children.push(n); }
      else { this.children.push(new FakeText(n)); }
    }
  }

  appendChild(n) { this.append(n); return n; }
  insertBefore(n, ref) {
    const i = this.children.indexOf(ref);
    n.parentNode = this;
    this.children.splice(i < 0 ? this.children.length : i, 0, n);
    return n;
  }
  replaceChild(n, old) {
    const i = this.children.indexOf(old);
    n.parentNode = this;
    this.children[i] = n;
    return old;
  }
  removeChild(n) {
    this.children = this.children.filter((c) => c !== n);
    n.parentNode = null;
    return n;
  }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  remove() { if (this.parentNode) { this.parentNode.removeChild(this); } }
  normalize() {
    const merged = [];
    for (const c of this.children) {
      const prev = merged[merged.length - 1];
      if (c.nodeType === 3 && prev && prev.nodeType === 3) {
        prev.nodeValue += c.nodeValue;
      } else { merged.push(c); }
    }
    this.children = merged;
  }
  addEventListener(t, fn) { this.listeners[t] = fn; }
  focus() { fakeDoc.activeElement = this; }
  select() {}
  setSelectionRange() {}
  closest(sel) {
    let cur = this;
    while (cur) {
      if (sel.startsWith('[')) {
        const attr = sel.slice(1, -1);
        if (cur.attrs && cur.attrs[attr] !== undefined) { return cur; }
      } else if (sel.startsWith('.') && cur.classList?.contains(sel.slice(1))) {
        return cur;
      } else if (!sel.startsWith('.') && cur.tagName === sel.toUpperCase()) {
        return cur;
      }
      cur = cur.parentNode;
    }
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    const isCls = sel.startsWith('.');
    const attrMatch = sel.startsWith('[') && sel.endsWith(']')
      ? sel.slice(1, -1).match(/^([a-z0-9-]+)(?:="([^"]*)")?$/i)
      : null;
    const key = isCls ? sel.slice(1) : sel.toUpperCase();
    const dataKey = attrMatch && attrMatch[1].startsWith('data-')
      ? attrMatch[1].slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())
      : null;
    const matches = (c) => {
      if (attrMatch) {
        const raw = dataKey
          ? (c.dataset && c.dataset[dataKey] !== undefined ? String(c.dataset[dataKey]) : c.attrs?.[attrMatch[1]])
          : c.attrs?.[attrMatch[1]];
        return raw !== undefined && raw !== null && (attrMatch[2] === undefined || String(raw) === attrMatch[2]);
      }
      return isCls && c.classList ? c.classList.contains(key) : c.tagName === key;
    };
    const walk = (el) => {
      for (const c of el.children || []) {
        if (matches(c)) { out.push(c); }
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}
class FakeText {
  constructor(v) { this.nodeType = 3; this.nodeValue = String(v); this.parentNode = null; }
  get textContent() { return this.nodeValue; }
  get innerHTML() { return this.nodeValue.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }
}
class FakeFragment {
  constructor() { this.nodeType = 11; this.children = []; }
  appendChild(n) { n.parentNode = this; this.children.push(n); return n; }
}
const origReplaceChild = FakeEl.prototype.replaceChild;
FakeEl.prototype.replaceChild = function (n, old) {
  if (n && n.nodeType === 11) {
    const i = this.children.indexOf(old);
    for (const c of n.children) { c.parentNode = this; }
    this.children.splice(i < 0 ? this.children.length : i, 1, ...n.children);
    old.parentNode = null;
    return old;
  }
  return origReplaceChild.call(this, n, old);
};
const els = {};
const fakeDoc = {
  activeElement: null,
  createElement: (t) => new FakeEl(t),
  createTextNode: (v) => new FakeText(v),
  createDocumentFragment: () => new FakeFragment(),
  createTreeWalker: (root) => {
    const nodes = [];
    const walk = (el) => {
      for (const c of el.children || []) {
        if (c.nodeType === 3) { nodes.push(c); } else { walk(c); }
      }
    };
    walk(root);
    let idx = -1;
    return { nextNode: () => { idx += 1; return nodes[idx] || null; } };
  },
  getElementById: (id) => els[id] || (els[id] = Object.assign(new FakeEl('div'), { id })),
  querySelectorAll: () => [],
};
globalThis.requestAnimationFrame = (fn) => { fn(); return 1; };
globalThis.cancelAnimationFrame = () => {};
globalThis.localStorage = { getItem: () => null, setItem: () => {} };
globalThis.location = { hash: '' };
function makeFeedView(FeedView, hooks = {}, root = new FakeEl()) {
  const noop = () => {};
  const feed = new FeedView(fakeDoc, root, {
    bootStarters: () => [], onUserPrompt: noop, onRunning: noop,
    onApproval: noop, onSettled: noop, ...hooks,
  });
  feed.reset();
  return feed;
}
function makeComposer(ComposerController, hooks = {}) {
  const noop = () => {};
  return new ComposerController(fakeDoc, {
    currentThread: () => 'web:a', hasTurns: () => false,
    closePalette: noop, openPalette: noop, setMobilePage: noop,
    isMobile: () => false, newSession: noop, applyTheme: noop,
    slashCommands: () => [], notify: noop, onSlashInput: noop,
    onSettled: noop, onSent: noop,
    api: async () => ({ ok: true, json: async () => ({ ok: true }) }),
    ...hooks,
  });
}
function makePaletteEls() {
  return {
    overlay: new FakeEl(), input: new FakeEl('input'),
    list: new FakeEl(), slashMenu: new FakeEl(),
  };
}
function mockAnimationFrames() {
  const rafs = new Map();
  let nextId = 1;
  globalThis.requestAnimationFrame = (fn) => {
    const id = nextId++; rafs.set(id, fn); return id;
  };
  globalThis.cancelAnimationFrame = (id) => { rafs.delete(id); };
  return rafs;
}
"""


def run_web_module(body: str) -> Any:
    proc = subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            WEB_DOM_STUB + "\n" + body + "\n",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def process_is_dead(pid: int) -> bool:
    """True when pid is gone or is a zombie reparented to PID 1.

    Container PID 1 daemons do not always reap adopted orphans after
    killpg(); a zombie (state 'Z', ppid 1) cannot execute anymore, whereas
    any live state (R/S/D/T/...) must keep failing the assertion.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return False
    rparen = stat_text.rfind(")")
    if rparen == -1:
        return False
    fields = stat_text[rparen + 2 :].split()
    if len(fields) < 2:
        return False
    return fields[0] == "Z" and fields[1] == "1"


async def assert_process_died(pid: int, *, max_seconds: float = 2.0) -> None:
    deadline = time.monotonic() + max_seconds
    while time.monotonic() < deadline:
        if process_is_dead(pid):
            return
        await asyncio.sleep(0.01)
    if process_is_dead(pid):
        return
    raise AssertionError(f"Background child process is still alive: {pid}")


__all__ = [
    "AckModelProvider",
    "InMemoryFeishuDocStore",
    "IntegrationStack",
    "LedgerStore",
    "LocalPocketContractServer",
    "REPO_ROOT",
    "STATIC_URI",
    "SchedulerStack",
    "ScriptedModelProvider",
    "StaticModelProvider",
    "WEB_DOM_STUB",
    "asgi_http_client",
    "assert_process_died",
    "build_ledger_store",
    "init_git_repo",
    "integration_stack",
    "load_integration_packs",
    "make_minimal_packs",
    "make_scheduler_deps",
    "minimal_config_toml",
    "pocket_http_client",
    "process_is_dead",
    "register_integration_tools",
    "run_web_module",
    "scheduler_stack",
    "seed_crash_states",
    "seed_dreamed_db",
    "seed_running_task",
    "wait_for_condition",
    "write_minimal_config",
]


def require_rg() -> str:
    """Fail fast with an actionable message when ripgrep is not installed."""
    import shutil

    import pytest

    found = shutil.which("rg")
    if not found:
        pytest.fail(
            "ripgrep (rg) executable not found on PATH; "
            "install ripgrep (e.g. apt-get install ripgrep / brew install ripgrep)"
        )
    return found
