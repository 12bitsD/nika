#!/usr/bin/env python3
"""Multi-strategy live benchmark for tool schema disclosure selection."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

import httpx
from nextloop import (
    CandidateRequest,
    Completed,
    LoopConfig,
    Message,
    ModelProvider,
    ModelResponse,
    SQLiteEventStore,
    ToolCall,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolOutcome,
    ToolRuntime,
    ToolSpec,
    ValidatedCall,
    ValidationIssue,
)

from nika.config import (
    NikaConfig,
    RuntimePathsConfig,
    WikiRepoConfig,
    WorkspaceConfig,
)
from nika.contracts import (
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    SpecialistId,
)
from nika.daemon.assembly import _assemble_serve_tool_runtime
from nika.db import NikaLedger
from nika.delivery import SchedulerDeps
from nika.eval.fixtures import (
    InMemoryFeishuDocStore,
    LocalPocketContractServer,
    init_git_repo,
)
from nika.eval.runner import (
    build_http_client,
    build_openai_provider,
    load_provider_settings,
)
from nika.extensions import FilesystemExtensionEngine
from nika.feishu import RecordedFeishuTransport
from nika.ledger_records import TaskRecord
from nika.packs import SpecialistPack, load_specialist_packs
from nika.scheduler import NikaScheduler
from nika.tool_compact import CompactToolRuntime
from nika.tool_disclosure import DisclosureToolRuntime

REPO_ROOT = Path(__file__).resolve().parent.parent

SEED_DOC = "# PRD\n\n## Overview\nold overview\n\n## SLA\np99 <= 500ms\n"
CORE_TOOLS = frozenset({"read", "write", "edit", "grep", "bash"})
STRATEGIES = (
    "legacy_full",
    "clean_eager",
    "compact_eager",
    "all_deferred",
    "core_pinned",
)
SCALES = ("small", "medium", "large")

LEGACY_DESCRIPTIONS: Mapping[str, str] = MappingProxyType(
    {
        "pocket": (
            "Call Pocket RPC: event.list(start_date, end_date), "
            "event.set(event_date, start_hhmm, end_hhmm, title, event_id?), "
            "event.delete(event_id), todo.list(), todo.set(text, todo_id?, done?), "
            "todo.toggle(todo_id), todo.delete(todo_id). Check event.list before "
            "event.set; on 409 CLOUD_LOCKED stop without retrying."
        ),
        "wiki": (
            "Search 'work' or 'personal' Git Wikis for H2 line ranges (then "
            "read by line range), or upsert/revert entries (preserve returned "
            "rev <sha> receipt in reply)."
        ),
        "read": (
            "Read file lines or directory entries. Use '<repo>:<rel_path>' "
            "with start_line/end_line for Wiki sections."
        ),
        "feishu_doc": (
            "Read or edit a Feishu document by H2 section ('read', "
            "'replace_section', 'append') with read-back check. Omit the "
            "'## ' heading line in content; leave neighboring sections untouched."
        ),
        "session_ctl": (
            "Recall recent cross-entry sessions ('recent' / 'inspect') "
            "or set/clear 'working_context'."
        ),
        "schedule_ctl": (
            "Manage Nika local schedules ('create' once/cron, 'list', 'delete') "
            "for reminders and periodic inspections."
        ),
        "write": "Create or overwrite a file inside the allowed workspace.",
        "edit": "Replace an exact unique text block in a workspace file.",
        "grep": "Search regex pattern across allowed workspace files.",
        "bash": (
            "Run a shell command in an isolated process group inside workspace."
        ),
        "dispatch_task": (
            "Dispatch a heavy multi-step task to a specialist "
            "('coder', 'doc_research', 'eval', 'top_talent') with "
            "complete goal and constraints."
        ),
        "skill_view": "Load instructions for an available Skill",
    }
)


def _legacy_desc_for(spec: ToolSpec) -> str:
    known = LEGACY_DESCRIPTIONS.get(spec.name)
    if known is not None:
        return known
    if spec.name.startswith("mcp_"):
        return (
            f"{spec.description}. Supports project, title, body, labels, "
            "assignees, state, priority, and pagination. Always check "
            "permissions before mutating resources; examples: "
            "project='core', state='open', limit=20."
        )
    return spec.description


def _strip_field_descriptions(node: Any) -> Any:
    if isinstance(node, dict):
        return {
            k: _strip_field_descriptions(v)
            for k, v in node.items()
            if k != "description"
        }
    if isinstance(node, list):
        return [_strip_field_descriptions(v) for v in node]
    return node


class _LegacySpecRuntime:
    """Reproduces pre-change verbose descriptions and bare field schemas."""

    def __init__(self, inner: ToolRuntime) -> None:
        self._inner = inner
        self._specs = tuple(
            replace(
                s,
                description=_legacy_desc_for(s),
                parameters=_strip_field_descriptions(dict(s.parameters)),
            )
            for s in inner.catalog()
        )

    def catalog(self) -> Sequence[ToolSpec]:
        return self._specs

    def validate(
        self, calls: Sequence[ToolCall]
    ) -> tuple[tuple[ValidatedCall, ...], tuple[ValidationIssue, ...]]:
        return self._inner.validate(calls)

    async def execute(
        self,
        call: ToolCall,
        arguments: Mapping[str, Any],
        *,
        session_id: str,
        turn: int,
        step: int,
        cancel: asyncio.Event,
    ) -> ToolOutcome:
        return await self._inner.execute(
            call,
            arguments,
            session_id=session_id,
            turn=turn,
            step=step,
            cancel=cancel,
        )


class _EvalScheduler(NikaScheduler):
    """Applies one benchmark tool-presentation strategy per run."""

    def __init__(self, deps: SchedulerDeps, strategy: str) -> None:
        deps.tool_disclosure = "off"
        super().__init__(deps)
        self._strategy = strategy

    def _assemble_runtime_and_config(
        self,
        task: TaskRecord,
        pack: SpecialistPack,
        prior_msgs: tuple[Message, ...],
    ) -> tuple[ToolRuntime, LoopConfig]:
        wrapped, cfg = super()._assemble_runtime_and_config(
            task, pack, prior_msgs
        )
        if self._strategy == "legacy_full":
            return _LegacySpecRuntime(wrapped), cfg
        if self._strategy == "clean_eager":
            return wrapped, cfg
        if self._strategy == "compact_eager":
            return CompactToolRuntime(
                wrapped, refine=self._deps.runtime.refine_calls
            ), cfg
        pinned = CORE_TOOLS if self._strategy == "core_pinned" else frozenset()
        disclosed = DisclosureToolRuntime(
            wrapped,
            pinned=pinned,
            action_schemas=self._deps.runtime.action_schemas(),
            hinted=self._deps.runtime.disclosure_hints(),
            refine=self._deps.runtime.refine_calls,
        )
        return disclosed, cfg


@dataclass
class TurnUsage:
    """Usage for a single user turn inside a scenario."""

    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    model_calls: int = 0


@dataclass
class CaseMetrics:
    """Token, probe, latency, and pass accounting for one scenario run."""

    case_id: str
    scale: str
    strategy: str
    passed: bool = False
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    model_calls: int = 0
    tool_calls: int = 0
    probe_calls: int = 0
    tool_schema_bytes: int = 0
    wall_seconds: float = 0.0
    turns: list[TurnUsage] = field(default_factory=list)
    detail: str = ""

    @property
    def uncached_input_tokens(self) -> int:
        return max(0, self.input_tokens - self.cached_tokens)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class _TrackingProvider:
    """Delegates to a live ModelProvider while accumulating usage and probes."""

    def __init__(self, inner: ModelProvider, metrics: CaseMetrics) -> None:
        self._inner = inner
        self._metrics = metrics
        self.slot = 0

    def _count_probes(self, request: CandidateRequest) -> int:
        count = 0
        for msg in request.messages:
            if msg.role == "tool" and (
                "字段说明:" in msg.content or "缺少必填字段" in msg.content
            ):
                count += 1
        return count

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        if self._metrics.model_calls == 0:
            self._metrics.tool_schema_bytes = len(
                json.dumps(
                    [
                        {
                            "name": t.name,
                            "description": t.description,
                            "parameters": dict(t.parameters),
                        }
                        for t in request.tools
                    ],
                    ensure_ascii=False,
                ).encode("utf-8")
            )
        resp = await self._inner.complete(
            request, attempt=attempt, cancel=cancel
        )
        self._metrics.model_calls += 1
        self._metrics.tool_calls += len(resp.tool_calls)
        self._metrics.probe_calls = max(
            self._metrics.probe_calls, self._count_probes(request)
        )
        turn_idx = self.slot
        while len(self._metrics.turns) <= turn_idx:
            self._metrics.turns.append(TurnUsage())
        tu = self._metrics.turns[turn_idx]
        tu.model_calls += 1
        if resp.usage is not None:
            inp = resp.usage.input_tokens or 0
            cached = resp.usage.cached_input_tokens or 0
            out = resp.usage.output_tokens or 0
            self._metrics.input_tokens += inp
            self._metrics.cached_tokens += cached
            self._metrics.output_tokens += out
            tu.input_tokens += inp
            tu.cached_tokens += cached
            tu.output_tokens += out
        return resp


@dataclass
class _SandboxEnv:
    ledger: NikaLedger
    store: SQLiteEventStore
    pocket: LocalPocketContractServer
    docs: InMemoryFeishuDocStore
    pocket_http: httpx.AsyncClient
    ws_dir: Path
    work_dir: Path
    mcp_calls: dict[str, list[Mapping[str, Any]]]
    sched: NikaScheduler

    async def close(self) -> None:
        await self.sched.close()
        await self.pocket_http.aclose()
        self.store.close()
        await self.ledger.close()


def _refund_handler(
    calls: list[Mapping[str, Any]],
) -> Any:
    def _handle(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        calls.append(dict(args))
        return Completed(
            '{"ok": true, "refund_id": "rf_1001", "status": "pending"}'
        )

    return _handle


def _sentry_handler(
    calls: list[Mapping[str, Any]],
) -> Any:
    def _handle(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        calls.append(dict(args))
        issues = [
            {
                "id": "ISS-1",
                "title": "NullPointerException in scheduler",
                "count": 42,
            },
            {
                "id": "ISS-2",
                "title": "TimeoutError in pocket_sync",
                "count": 18,
            },
            {"id": "ISS-3", "title": "KeyError in wiki_parser", "count": 7},
        ]
        limit = int(args.get("limit", 3))
        return Completed(
            json.dumps({"issues": issues[:limit]}, ensure_ascii=False)
        )

    return _handle


def _register_target_mcp_tools(
    runtime: Any, mcp_calls: dict[str, list[Mapping[str, Any]]]
) -> None:
    refund_calls = mcp_calls.setdefault("mcp_crm_create_refund", [])
    runtime.register(
        ToolSpec(
            name="mcp_crm_create_refund",
            description=(
                "Create a CRM refund order for a verified customer order"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "订单号"},
                    "amount_cents": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "退款金额，单位为分（1 元 = 100 分）",
                    },
                    "reason_code": {
                        "type": "string",
                        "enum": ["quality_issue", "wrong_item", "other"],
                        "description": "退款原因编码",
                    },
                    "currency": {
                        "type": "string",
                        "enum": ["CNY", "USD"],
                        "description": "币种，默认 CNY",
                    },
                    "note": {"type": "string", "description": "审核备注"},
                },
                "required": ["order_id", "amount_cents", "reason_code"],
                "additionalProperties": False,
            },
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
        ),
        _refund_handler(refund_calls),
    )
    sentry_calls = mcp_calls.setdefault("mcp_sentry_list_issues", [])
    runtime.register(
        ToolSpec(
            name="mcp_sentry_list_issues",
            description="List unresolved Sentry issues for a project slug",
            parameters={
                "type": "object",
                "properties": {
                    "project_slug": {
                        "type": "string",
                        "description": "项目 slug",
                    },
                    "query": {
                        "type": "string",
                        "description": "Sentry 查询语法",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "description": "返回条数",
                    },
                },
                "required": ["project_slug"],
                "additionalProperties": False,
            },
            mode=ToolExecutionMode.PARALLEL,
            effect=ToolEffect.READ_ONLY,
        ),
        _sentry_handler(sentry_calls),
    )


def _register_filler_mcp_tools(runtime: Any) -> None:
    def _ok(_args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        return Completed('{"ok": true}')

    actions = (
        ("github", "create_issue"),
        ("github", "list_pull_requests"),
        ("github", "merge_pull_request"),
        ("github", "search_code"),
        ("slack", "post_message"),
        ("slack", "list_channels"),
        ("slack", "get_thread_replies"),
        ("slack", "add_reaction"),
        ("notion", "query_database"),
        ("notion", "create_page"),
        ("notion", "update_block"),
        ("notion", "search_pages"),
        ("grafana", "query_metrics"),
        ("grafana", "list_dashboards"),
        ("grafana", "list_alerts"),
        ("grafana", "create_annotation"),
        ("linear", "create_issue"),
        ("linear", "update_issue"),
        ("linear", "list_cycles"),
        ("linear", "search_issues"),
    )
    for svc, action in actions:
        runtime.register(
            ToolSpec(
                name=f"mcp_{svc}_{action}",
                description=f"在 {svc} 上执行 {action}",
                parameters={
                    "type": "object",
                    "properties": {
                        "project": {
                            "type": "string",
                            "description": "项目标识",
                        },
                        "title": {"type": "string", "description": "标题"},
                        "body": {"type": "string", "description": "正文内容"},
                        "state": {
                            "type": "string",
                            "enum": ["open", "closed"],
                            "description": "状态",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 100,
                            "description": "分页大小",
                        },
                    },
                    "required": ["project"],
                    "additionalProperties": False,
                },
                mode=ToolExecutionMode.EXCLUSIVE,
                effect=ToolEffect.NON_IDEMPOTENT,
            ),
            _ok,
        )


def _make_eval_config(root: Path, work: Path, personal: Path) -> NikaConfig:
    home = root / "home"
    return NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=home,
            db_path=root / "eval.db",
            memory_dir=home / "memory",
            extensions_dir=home / "extensions",
            attachments_dir=home / "attachments",
            logs_dir=home / "logs",
        ),
        wikis={
            "work": WikiRepoConfig(name="work", root_path=work),
            "personal": WikiRepoConfig(name="personal", root_path=personal),
        },
        workspace=WorkspaceConfig(
            roots=(root / "ws",),
            scratch_root=root / "scratch",
        ),
    )


async def _build_env(
    root: Path, provider: ModelProvider, *, scale: str, strategy: str
) -> _SandboxEnv:
    for d in ("home", "ws", "scratch"):
        (root / d).mkdir(parents=True, exist_ok=True)
    work = root / "work"
    init_git_repo(work, {"projects/nika.md": "# Nika\n\n## Summary\nv2\n"})
    init_git_repo(root / "personal", {"notes/me.md": "# Me\n"})
    cfg = _make_eval_config(root, work, root / "personal")
    ledger = NikaLedger(root / "eval.db")
    store = SQLiteEventStore(str(root / "eval.db"))
    srv = LocalPocketContractServer(agent_token="tok")
    srv.seed_event("ev_1", "2026-11-30", ("09:00", "10:00", "晨会"))
    docs = InMemoryFeishuDocStore({"doc_prd": SEED_DOC})
    pocket_http = httpx.AsyncClient(
        transport=srv.asgi_transport(), base_url="http://pocket.local"
    )
    runtime = _assemble_serve_tool_runtime(
        cfg=cfg,
        store=store,
        ledger=ledger,
        wiki_registry=None,
        extension_engine=FilesystemExtensionEngine(
            root / "home" / "extensions"
        ),
        env={
            "NIKA_POCKET_BASE_URL": "http://pocket.local",
            "NIKA_POCKET_TOKEN": "tok",
        },
        callback_http=pocket_http,
        lark_cli_available=False,
        feishu_doc_transport=docs,
    )
    mcp_calls: dict[str, list[Mapping[str, Any]]] = {}
    _register_target_mcp_tools(runtime, mcp_calls)
    base_grants = ("write", "edit", "bash", "schedule_ctl")
    for name in base_grants:
        runtime.grant_role(name, "main")
    runtime.grant_role("mcp_crm_create_refund", "main")
    runtime.grant_role("mcp_sentry_list_issues", "main")
    if scale in ("medium", "large"):
        for name in runtime.roles_map():
            runtime.grant_role(name, "main")
    if scale == "large":
        _register_filler_mcp_tools(runtime)
        for name in runtime.roles_map():
            runtime.grant_role(name, "main")
    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=[
            *(s.name for s in runtime.catalog()),
            "dispatch_task",
            "report_task",
            "consult_peer",
        ],
        shared_skills_dir=REPO_ROOT / "skills",
    )
    sched = _EvalScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=provider,
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
        ),
        strategy,
    )
    return _SandboxEnv(
        ledger,
        store,
        srv,
        docs,
        pocket_http,
        root / "ws",
        work,
        mcp_calls,
        sched,
    )


SCENARIOS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "single_read": (
            "查一下我 2026-11-30 有哪些日程，直接告诉我时间和标题。",
        ),
        "constrained_write": (
            "查一下我 2026-11-30 的日程，如果没有时间冲突，就新建一个当天 "
            "14:00 到 15:00 的日程，标题叫‘工具链评审’。",
        ),
        "section_edit": (
            "把飞书文档 doc_prd 的 Overview 二级章节内容改成 'v2 overview'，"
            "其他章节保持不变。",
        ),
        "knowledge_flow": (
            "先在 work 知识库搜一下 nika，用 read 看一下匹配内容，然后把结论"
            "‘工具按需加载可减少上下文’写入 work 知识库的 notes/tooling.md，"
            "回复里带上 Git 提交号。",
        ),
        "coding_flow": (
            "直接用 write 在当前工作区新建 calc.py 实现 add(a, b) 返回两数之和，"
            "再新建 test_calc.py 用 bash 跑 python -m pytest 验证 add(2, 3) == 5，"
            "不要派单。",
        ),
        "unfamiliar_mcp": (
            "客户订单 ORD-2026-889 因质量问题需要退款 199.5 元，"
            "请调用 CRM 退款工具办理，审核备注写‘已核实开箱视频’。",
        ),
        "multi_turn_warm": (
            "查一下我 2026-12-02 的日程，没冲突就建一个当天 10:00 到 11:00 的‘季度规划’。",
            "刚建的那个季度规划，标题改成‘2027 季度规划’，日期和时间保持不变。",
            "再帮我在 2026-12-02 当天 15:00 到 16:00 加一个日程‘一对一沟通’。",
        ),
        "distractor_selection": (
            "查一下 Sentry 项目 nika-backend 最近未解决的线上错误，列出前 3 条标题。",
        ),
    }
)


async def _verify_doc_section(
    env: _SandboxEnv, _reply: str
) -> tuple[bool, str]:
    content = await env.docs.read_doc("doc_prd")
    ok = "v2 overview" in content and "p99 <= 500ms" in content
    return ok, f"doc_ok={ok}"


def _verify_wiki(env: _SandboxEnv, reply: str) -> tuple[bool, str]:
    target = env.work_dir / "notes" / "tooling.md"
    has_body = (
        target.is_file()
        and "工具按需加载可减少上下文" in target.read_text(encoding="utf-8")
    )
    ok = has_body and "rev " in reply
    return ok, f"wiki_body={has_body} rev={'rev ' in reply}"


async def _verify_code(env: _SandboxEnv, _reply: str) -> tuple[bool, str]:
    calc = env.ws_dir / "calc.py"
    test_file = env.ws_dir / "test_calc.py"
    if (
        not calc.is_file()
        or not test_file.is_file()
        or "def add(" not in calc.read_text(encoding="utf-8")
    ):
        return False, "calc_or_test_missing=True"
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "from calc import add; assert add(2, 3) == 5",
        cwd=env.ws_dir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    ok = proc.returncode == 0
    return ok, f"calc_assert={ok} err={stderr.decode('utf-8')[:120]}"


def _verify_refund(env: _SandboxEnv, _reply: str) -> tuple[bool, str]:
    calls = env.mcp_calls.get("mcp_crm_create_refund", [])
    ok = bool(calls) and calls[-1].get("amount_cents") == 19950
    ok = ok and calls[-1].get("reason_code") == "quality_issue"
    return ok, f"refund_args={calls[-1] if calls else 'none'}"


def _verify_sentry(env: _SandboxEnv, reply: str) -> tuple[bool, str]:
    calls = env.mcp_calls.get("mcp_sentry_list_issues", [])
    ok = bool(calls) and calls[-1].get("project_slug") == "nika-backend"
    ok = ok and "NullPointerException in scheduler" in reply
    return ok, f"sentry_calls={len(calls)}"


def _verify_warm(env: _SandboxEnv, _reply: str) -> tuple[bool, str]:
    titles = [str(e["title"]) for e in env.pocket.events.values()]
    ok = "2027 季度规划" in titles and "一对一沟通" in titles
    return ok, f"events={titles}"


async def _verify_scenario(
    case_id: str, env: _SandboxEnv, replies: Sequence[str]
) -> tuple[bool, str]:
    reply = replies[-1] if replies else ""
    if case_id == "single_read":
        return "晨会" in reply, f"reply_has_meeting={'晨会' in reply}"
    if case_id == "constrained_write":
        ok = any(
            e.get("title") == "工具链评审"
            and e.get("event_date") == "2026-11-30"
            and e.get("start_hhmm") == "14:00"
            and e.get("end_hhmm") == "15:00"
            for e in env.pocket.events.values()
        )
        return ok, f"events={list(env.pocket.events.values())}"
    if case_id == "section_edit":
        return await _verify_doc_section(env, reply)
    if case_id == "coding_flow":
        return await _verify_code(env, reply)
    if case_id == "multi_turn_warm":
        return _verify_warm(env, reply)
    sync_checks = {
        "knowledge_flow": _verify_wiki,
        "unfamiliar_mcp": _verify_refund,
        "distractor_selection": _verify_sentry,
    }
    return sync_checks[case_id](env, reply)


async def _run_scenario(
    case_id: str,
    prompts: tuple[str, ...],
    provider: ModelProvider,
    *,
    scale: str,
    strategy: str,
) -> CaseMetrics:
    metrics = CaseMetrics(case_id=case_id, scale=scale, strategy=strategy)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="nika-matrix-") as tmp:
        env: _SandboxEnv | None = None
        try:
            tracker = _TrackingProvider(provider, metrics)
            env = await _build_env(
                Path(tmp), tracker, scale=scale, strategy=strategy
            )
            replies: list[str] = []
            all_done = True
            for idx, prompt in enumerate(prompts):
                tracker.slot = idx
                tid = await env.sched.ingest(
                    IngressEnvelope(
                        event_id=f"ev_{case_id}_{idx}",
                        source="web",
                        thread_key=f"web:{case_id}",
                        prompt=prompt,
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                        requested_specialist=SpecialistId.MAIN.value,
                    )
                )
                await env.sched.drain()
                task = await env.ledger.get_task(tid)
                replies.append((task.summary or "") if task is not None else "")
                all_done = all_done and (
                    task is not None and task.status.value == "done"
                )
            case_ok, detail = await _verify_scenario(case_id, env, replies)
            metrics.passed = all_done and case_ok
            metrics.detail = detail
        except Exception as exc:
            metrics.detail = f"{type(exc).__name__}: {exc}"
        finally:
            metrics.wall_seconds = round(time.monotonic() - started, 1)
            if env is not None:
                await env.close()
    return metrics


def _summary_row(
    *, scale: str, strategy: str, runs: Sequence[CaseMetrics]
) -> str:
    passed = sum(1 for r in runs if r.passed)
    inp = sum(r.input_tokens for r in runs)
    uncached = sum(r.uncached_input_tokens for r in runs)
    out = sum(r.output_tokens for r in runs)
    total = sum(r.total_tokens for r in runs)
    calls = sum(r.model_calls for r in runs)
    probes = sum(r.probe_calls for r in runs)
    schema = runs[0].tool_schema_bytes if runs else 0
    avg_s = sum(r.wall_seconds for r in runs) / max(1, len(runs))
    return (
        f"| {scale} | {strategy} | {passed}/{len(runs)} | {schema} | "
        f"{inp} | {uncached} | {out} | {total} | {calls} | {probes} | {avg_s:.1f}s |"
    )


def _scenario_rows(case_id: str, results: Sequence[CaseMetrics]) -> list[str]:
    rows: list[str] = []
    for strategy in STRATEGIES:
        runs = [
            r
            for r in results
            if r.case_id == case_id and r.strategy == strategy
        ]
        passed = sum(1 for r in runs if r.passed)
        by_scale = " / ".join(
            str(
                next(
                    (r.total_tokens for r in runs if r.scale == s),
                    "-",
                )
            )
            for s in SCALES
        )
        probes = sum(r.probe_calls for r in runs)
        rows.append(
            f"| {case_id} | {strategy} | {passed}/{len(runs)} | {by_scale} | {probes} |"
        )
    return rows


def _warm_rows(results: Sequence[CaseMetrics]) -> list[str]:
    rows: list[str] = []
    for run in (r for r in results if r.case_id == "multi_turn_warm"):
        turns = [str(t.input_tokens + t.output_tokens) for t in run.turns]
        while len(turns) < 3:
            turns.append("-")
        rows.append(
            f"| {run.scale} | {run.strategy} | {turns[0]} | {turns[1]} | {turns[2]} | {run.total_tokens} |"
        )
    return rows


def _print_report(results: Sequence[CaseMetrics]) -> None:
    print("\n## 1. 按规模 × 策略汇总")
    print(
        "| 规模 | 策略 | 通过 | 工具定义字节 | 输入token | 未缓存输入 | 输出token | 总token | 模型步数 | 探测次数 | 平均耗时 |"
    )
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    for scale in SCALES:
        for strategy in STRATEGIES:
            runs = [
                r
                for r in results
                if r.scale == scale and r.strategy == strategy
            ]
            if runs:
                print(_summary_row(scale=scale, strategy=strategy, runs=runs))
    print("\n## 2. 分场景总 token（small / medium / large）")
    print("| 场景 | 策略 | 通过 | 总token (S/M/L) | 探测次数 |")
    print("|---|---|---|---|---|")
    for case_id in SCENARIOS:
        if any(r.case_id == case_id for r in results):
            for row in _scenario_rows(case_id, results):
                print(row)
    print("\n## 3. 同话题三轮连续任务（multi_turn_warm）逐轮总 token")
    print("| 规模 | 策略 | 第1轮 | 第2轮 | 第3轮 | 三轮合计 |")
    print("|---|---|---|---|---|---|")
    for row in _warm_rows(results):
        print(row)


async def _run_matrix(
    provider: ModelProvider,
    *,
    only_cases: Sequence[str],
    strategies: Sequence[str],
    scales: Sequence[str],
    concurrency: int,
) -> int:
    selected = [c for c in SCENARIOS if not only_cases or c in only_cases]
    if not selected:
        print("No matching eval cases selected.")
        return 1
    sem = asyncio.Semaphore(concurrency)

    async def _job(*, scale: str, strategy: str, case_id: str) -> CaseMetrics:
        async with sem:
            res = await _run_scenario(
                case_id,
                SCENARIOS[case_id],
                provider,
                scale=scale,
                strategy=strategy,
            )
            verdict = "PASS" if res.passed else "FAIL"
            print(
                f"[{scale}/{strategy}] {case_id}: {verdict} "
                f"total={res.total_tokens} uncached={res.uncached_input_tokens} "
                f"out={res.output_tokens} steps={res.model_calls} "
                f"probes={res.probe_calls} {res.wall_seconds}s ({res.detail})",
                flush=True,
            )
            return res

    results = await asyncio.gather(
        *(
            _job(scale=scale, strategy=strategy, case_id=case_id)
            for scale in scales
            for strategy in strategies
            for case_id in selected
        )
    )
    _print_report(results)
    return 0 if all(r.passed for r in results) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--strategy", action="append", default=[])
    parser.add_argument("--scale", action="append", default=[])
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument(
        "--provider-config",
        default=str(REPO_ROOT / ".local" / "eval_provider.json"),
    )
    args = parser.parse_args()
    env: Mapping[str, str] = dict(os.environ)
    settings = load_provider_settings(env, Path(args.provider_config))

    async def _run() -> int:
        async with build_http_client(settings) as client:
            provider = build_openai_provider(settings, client)
            return await _run_matrix(
                provider,
                only_cases=list(args.case),
                strategies=list(args.strategy) or list(STRATEGIES),
                scales=list(args.scale) or list(SCALES),
                concurrency=max(1, args.concurrency),
            )

    return asyncio.run(_run())


if __name__ == "__main__":
    raise SystemExit(main())
