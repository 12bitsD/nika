# Nika v2 核心契约冻结稿（Step 2）

> **定位**：冻结 M0–M4 全部跨模块接口、数据库迁移、配置 Schema、权限边界与 9 类故障兜底契约。任何实现改动必须遵守本文档不变量。

---

## 契约 0：目标模块所有权与兼容边界

模块切分只改变代码归属，不改变本节后续冻结的运行时行为。规范导入应指向以下 canonical 模块；旧路径仅作为 Wave 1 的显式兼容 re-export，不得继续承载第二份实现。

| 领域 | Canonical 模块与职责 |
| --- | --- |
| CLI 与运维 | `cli.py` 仅保留 argparse、dispatch、`main` / `run_cli` 与兼容 re-export；`daemon/command.py` 负责 serve 参数组合适配；`daemon/assembly.py` 拥有 `ALL_DECLARED_TOOLS`；`ops.py` 负责 check/status/auth/reload/backup/recover 和配置/DB 路径解析；`export.py` 负责轨迹导出、分组 JSONL 与脱敏。 |
| Daemon | `daemon/__init__.py` 暴露 `ServeSpec`、`ConfiguredServeRuntime` 与 serve 接口；`daemon/command.py` 负责 CLI serve 组合适配；`daemon/assembly.py` 负责 Provider、渠道、工具与分身包装配；`daemon/lifecycle.py` 负责启动/关闭、SIGHUP 候选切换与优雅排空；`daemon/maintenance.py` 负责后台维护与 Dreaming 构建。 |
| Ledger | `db.py` 保留 `SCHEMA_SQL` 与 `NikaLedger`；`ledger_records.py` 负责 Task/Thread/Schedule 等记录、SCHEMA_VERSION/APPROVAL_SCOPES、行解码与 ReplyTarget JSON 编解码。 |
| 调度与交付 | `scheduler.py` 保留 `NikaScheduler`、确定性路由与恢复循环；`run_queue.py` 负责后台 runner、按常驻 session 串行执行的 `RunQueue`、结单信号与插话缓冲；`delivery.py` 负责 `SchedulerDeps`、`TaskDeliveryOwner`、`RecoverySummary` 及交付/决策校验；`orchestration.py` 负责 report/handoff/consult。 |
| HTTP 与 Webhook | `http_app.py` 作为组合根保留 `HttpDaemonDeps`、`create_http_app`、`NikaHttpServer` 与路由装配；`http_client_api.py` 负责 Web 会话/消息/控制 API，`http_sse.py` 负责 SSE 事件流与历史读取，`http_auth.py` 负责 Cookie 登录与鉴权守卫，`http_attachments.py` 负责附件 API，`http_webhooks.py` 负责飞书/Pocket webhook 路由适配，`http_errors.py` 提供错误码与缓存常量；`web_ui.py` 负责 Agent Studio 原生 ES 模块的协商缓存挂载，并对 `static/vendor/`、`static/fonts/` 启用长缓存（`http_app.py` 挂载 `GZipMiddleware`，SSE 流不压缩）；`http_client_api.py` 支持 `?q=` 服务端会话搜索；`webhook_ingress.py` 负责有界 body/multipart 读取、飞书签名/token 校验与 Feishu/Pocket payload 解析。 |
| Workspace 与宿主执行 | `workspace.py` 保留 WorkspaceMount、文件工具路径规则与无命令/cwd 限制的宿主 bash；`proc.py` 负责超时、输出上限与进程组清理；`host_git.py` 负责带审批的 push helper；`extensions.py` 负责文件系统扩展及子进程 env/cwd 隔离。 |
| 真模型 Eval | `eval/runner.py` 负责 Provider 配置、裁判、错误分类与有界重试；`eval/stage1.py` 至 `stage4.py` 负责各阶段套件；`eval/fixtures.py` 负责共享契约 fixtures；`scripts/eval.py` 仅负责 Stage 0–4 CLI 编排。 |
| 测试 | 七个领域套件分别覆盖 foundation/config、ledger/export、scheduler/delivery、tools/wiki、host-execution、channels/HTTP、memory/dreaming/ops；`tests/test_config_wiring_ssot.py` 额外承担配置接线 SSOT 与新进程导入顺序契约，`tests/test_tool_disclosure.py` 承担工具压缩、按需披露与角色授权契约。`tests/conftest.py` 仅负责全局后台任务与子进程泄漏检查，`tests/support.py` 负责共享 test-only builders、HTTP/TOML helpers 与契约 doubles。 |

Wave 2 对齐测试导入并删除 `testing.py`、`eval_runner.py`、`eval_suites_s3.py` 三个薄 shim；Stage 3 可移植性契约直接检查 `eval/stage3.py`。`verify.sh`、`check_hygiene.py` 与 Ruff/mypy 必须继续覆盖全部 `src`、`tests`、`scripts` 路径；`.DS_Store`、`.local/` 与 `.tower/` 不得进入提交。

---

## 契约 1：`IngressEvent` 与 `ControlAction`

### 1.1 `IngressEvent`（统一入站信封）
所有入口（飞书私聊/话题/评论、Web、定时任务、Pocket、MCP）在薄适配器层归一化为单一不可变信封，不再写死 `source` 数据库枚举。

```python
@dataclass(frozen=True)
class AttachmentRef:
    attachment_id: str          # att_<uuid>
    kind: Literal["image", "audio", "file"]
    filename: str
    mime_type: str
    size_bytes: int
    local_path: str             # 相对 ~/.nika/attachments/<session_id>/ 的安全路径
    transcript: str = ""        # 语音经 ASR 转写后的文本（附 [语音转写] 标记）

@dataclass(frozen=True)
class SpeakerContext:
    actor_id: str               # 渠道已鉴权身份（如飞书 open_id / web_owner）
    is_owner: bool              # 仅当 is_owner=True 时才允许触发执行
    display_name: str = ""

@dataclass(frozen=True)
class IngressEvent:
    event_id: str               # 全局幂等主键：<source>:<platform_event_id>
    source: str                 # 可扩展标识：feishu_dm | feishu_thread | feishu_comment | web | cron | pocket | mcp
    thread_key: str             # 唯一会话线索键，决定上下文继承与 1 跳路由
    prompt: str                 # 归一化文本（含文档锚点 / 群聊只读背景隔离块 / 语音转写）
    reply_target: ReplyTarget   # 拆分后的精确回传目标
    speaker: SpeakerContext
    attachments: tuple[AttachmentRef, ...] = ()
    requested_specialist: str | None = None  # Web 端快捷指定分身（默认 None -> main 或 1 跳原分身）
    requested_workspace: str | None = None   # 目标代码仓标识（相对 workspace roots）
```

**`ReplyTarget` 明确拆分字段**：
- `kind`: `feishu_card` | `feishu_comment` | `web_only` | `pocket_callback` | `cron_notify`
- `chat_id` / `root_message_id` / `thread_id` / `card_id` / `doc_token` / `comment_id`（飞书场景不再混塞单一 `channel_id`）
- `callback_url` / `callback_token` / `notify_channel_id`（Pocket 保留字段）

### 1.2 `ControlAction`（统一控制动作通道）
飞书卡片按钮、飞书 `/stop`、Web 端操作全部收敛为统一 `ControlAction`，确保双端行为完全一致：

| `action` | 触发来源 | 确定性语义 |
| --- | --- | --- |
| `send` | 飞书/Web/Pocket/Cron | 正常入站；若线程已有活跃运行任务则按 `steer` 注入，处于 `need_decision` 则按 `decide` 恢复 |
| `steer` | 飞书/Web 运行中追加消息 | 调 `nextloop` `steer()` 注入活跃 Turn，并广播 `OutputEvent(kind="state_sync", state="steered")` |
| `stop` | 飞书 `/stop`、卡片停止按钮、Web 停止按钮 | 级联取消当前任务及其 `dispatch`/`consult` 子任务，写终态并广播 `state_sync` 刷新另一端 |
| `decide` | 飞书卡片拍板按钮/回复、Web 拍板按钮 | 携带 `approval_id` + `decision("approve"|"reject")` + 可选 `note`，恢复 `need_decision` / `APPROVAL_PENDING`，广播 `state_sync` 同步另一端卡片/界面 |
| `archive` | Web 按钮、Dreaming 结单、Pocket 结单 | 置 `threads.archived_at`，UI 默认折叠隐藏（不直接物理删除） |
| `switch` | 飞书任务卡分身按钮、Web Agent 切换条 / `/agent` | 携带 `target=<specialist>`，更新 `threads.focus_specialist`，后续卡片消息进入该分身的常驻 session，并广播 `state_sync(state="switched")` 同步双端高亮 |

---

## 契约 2：`OutputEvent` 统一实时事件流与双端同步

所有 `AgentLoop` 进度、token 流、附件、拍板请求与控制状态变化，均先落盘（或进有序内存环缓冲 + SQLite 持久序），再统一推送到各订阅出口（飞书 CardKit 2.0 渲染器 + Web SSE 流）。

```python
OutputEventKind = Literal[
    "step",          # 步骤/工具调用进度（折叠展示）
    "text_delta",    # 来自 nextloop PreviewKind.DELTA 的流式正文切片
    "attachment",    # Agent 产出的图片/文件回传（供飞书上传 & Web 预览下载）
    "agent_report",  # orchestrate 子分身结单回传给 main 的报告（不直接作为整卡 final）
    "need_decision", # 高危操作/分身请求拍板（带 approval_id、风险说明、选项）
    "state_sync",    # 双端状态同步（stopped / decided / steered / switched / interrupted / archived）
    "final",         # 最终确认文本 + Wiki Git 回执
    "error",         # 结构化错误（含明确指引，如 lark-cli User 登录态失效）
]

@dataclass(frozen=True)
class OutputEvent:
    seq: int                    # 线程内单调递增序号，作 SSE Last-Event-ID 断点续传游标
    thread_key: str
    task_id: str
    session_id: str
    specialist: str
    kind: OutputEventKind
    payload: Mapping[str, Any]
    created_at: str             # ISO-8601 UTC
```

**双端同步硬契约**：
1. 飞书发起的任务在 Web 端执行 `stop` 或 `decide` 时，Scheduler 写入终态并发布 `state_sync`；飞书出口收到后必须原位更新原 CardKit 卡片（标注“已由 Web 端确认/停止”），消除两端状态漂移。
2. Web 端 SSE 断连重连携带 `Last-Event-ID: <seq>` 时，服务端按 `seq > last_seq` 从持久/缓冲事件补发全部缺失事件，且每 15s 发送 `: ping\n\n` 心跳保活。
3. 飞书卡片流式更新遇到限流或 API 报错时，自动降级为节流/最终普通消息，绝不抛异常打断 `AgentLoop`。

---

## 契约 3：`nika.db`（SQLite WAL）表结构与迁移契约

**铁律**：`nextloop` 独占 `session_events` / `session_writers` / `session_leases` / `session_tombstones`，Nika **绝不**对其执行 `ALTER`/`TRIGGER`/`DELETE`；物理删除会话时唯一合法入口是 `await store.delete_session(session_id)`。

### 3.1 迁移策略（向后兼容旧版 Stage 4 数据库）
- 通过 `PRAGMA user_version` 管理迁移版本号（当前 `SCHEMA_VERSION = 6`）：v2 重建三表放开硬编码 `CHECK` 并引入 `interrupted` 与生命周期字段；v3 增加 `pending_approval_scope` / `live_card_id`；v4 增量新增 `threads.focus_specialist`、`tasks.handoff_target` 与 `tasks_thread_specialist_idx`；v5 事务内重建 `tasks` 去掉 `session_id` 全局 `UNIQUE`，改为：
  - 普通索引 `tasks_session_idx ON tasks(session_id)` + 部分唯一索引 `tasks_running_session_idx ON tasks(session_id) WHERE status = 'running'`（同一常驻 session 可同时有多行历史/排队任务，但最多只有一行在跑）；
  - 重建 `trace_search_fts` 增加 `task_id UNINDEXED`，按 `task_id` 幂等写入每轮问答，保留同一常驻 session 的全部轮次检索。
- v6 增量新增 `threads.custom_title TEXT NOT NULL DEFAULT ''`（≤20 字符用户命名，与会话 ID 绑定；未设置时展示首条入站消息截断至 ≤20 字符的自动标题，跳过 `[Quoted Message]` 占位行）。支持 Web 侧栏双击/悬停 ✎ 内联改名（`PUT /api/threads/<tk>/title`）、飞书 `/rename <名称>`，以及 `session_ctl` 的 `find` / `inspect(title=...)` / `rename` 按名检索与改名。
- **主控编排派单（单模式）**：一张任务卡内每个分身持有独立的常驻 `session_id`，每次派单/追问/打回都在该 `session_id` 下追加新的 `tasks` 行，由 `RunQueue`（`run_queue.py`）串行执行；`dispatch_task(mode="queue"|"steer")` 支持忙时排队或插话。`main` 派单后同步等待子分身汇报、验收后再统一交付，子分身结单发 `OutputEvent(kind="agent_report")` 并共享父卡刷新进度，不直接触发整卡 `final`；交卷回切焦点采用 CAS，不覆盖用户手动切换或转交。（旧 1-hop `handoff` 模式与 `dispatch_mode` 开关已移除。）

### 3.2 新增 Nika 独立表

```sql
-- 1. Nika 独立全文检索表（不碰 nextloop.session_events）
CREATE VIRTUAL TABLE IF NOT EXISTS trace_search_fts USING fts5(
    task_id UNINDEXED,
    session_id UNINDEXED,
    thread_key UNINDEXED,
    source UNINDEXED,
    specialist UNINDEXED,
    occurred_at UNINDEXED,
    content
);

-- 2. 统一实时输出事件表（支撑 Web SSE Last-Event-ID 断点续传与跨端回放）
CREATE TABLE IF NOT EXISTS output_events (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_key  TEXT NOT NULL,
    task_id     TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    specialist  TEXT NOT NULL,
    kind        TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS output_events_thread_seq_idx
    ON output_events(thread_key, seq);

-- 3. Nika 本地轻量定时/提醒表（独立于 Pocket，支持休眠唤醒 Catch-up）
CREATE TABLE IF NOT EXISTS schedules (
    schedule_id  TEXT PRIMARY KEY,
    kind         TEXT NOT NULL CHECK (kind IN ('once', 'cron')),
    expr         TEXT NOT NULL,       -- once 为 ISO-8601 时间；cron 为 5 段表达式
    prompt       TEXT NOT NULL,
    target_source TEXT NOT NULL DEFAULT 'feishu_dm',
    enabled      INTEGER NOT NULL DEFAULT 1,
    last_run_at  TEXT,
    next_run_at  TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

-- 4. 按日/按角色模型用量与费用观测表
CREATE TABLE IF NOT EXISTS usage_stats (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    day_utc        TEXT NOT NULL,     -- YYYY-MM-DD
    specialist     TEXT NOT NULL,
    provider_name  TEXT NOT NULL,
    model_id       TEXT NOT NULL,
    input_tokens   INTEGER NOT NULL DEFAULT 0,
    output_tokens  INTEGER NOT NULL DEFAULT 0,
    cached_tokens  INTEGER NOT NULL DEFAULT 0,
    est_cost_usd   REAL NOT NULL DEFAULT 0.0,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_stats_day_idx ON usage_stats(day_utc, specialist);
```

### 3.3 两阶段会话清理不变量
- **阶段 1（UI 归档）**：Dreaming 消化完空闲会话后仅写 `threads.dreamed_at`（记忆已蒸馏），**不自动归档**；仅用户显式 `/archive`、飞书 `/new` 或 Pocket 一次性通知写 `threads.archived_at`（侧栏默认折叠）。
- **阶段 2（物理清理）**：仅当 `archived_at IS NOT NULL AND dreamed_at IS NOT NULL AND (exported_at IS NOT NULL OR julianday('now') - julianday(archived_at) >= retention_days)` 时，按序执行：`store.delete_session(sid)` → 清理 `trace_search_fts` / `output_events` / `~/.nika/attachments/<sid>` → 写 `purged_at`。

---

## 契约 4：`~/.nika/config.toml` 统一配置 Schema 与热加载边界

所有运行态配置收口至 `~/.nika/config.toml`，密钥只放 `~/.nika/secrets.env`（权限 `0600`）或 macOS Keychain，配置文件中仅引用环境变量名（`api_key_env`）。

```toml
[runtime]
home_dir = "~/.nika"
db_path = "~/.nika/nika.db"
memory_dir = "~/.nika/memory"
extensions_dir = "~/.nika/extensions"
attachments_dir = "~/.nika/attachments"
attachments_ttl_days = 14
archive_purge_retention_days = 30
host = "127.0.0.1"
port = 8787

[auth]
# 单用户 Web 登录凭证哈希存于 ~/.nika/auth.json (0600)，由 `nika auth init|reset` 管理
session_ttl_hours = 168
max_failed_attempts = 5
lockout_seconds = 300

[feishu]
# 显式配置飞书时默认复用 ~/.lark-cli/config.json，缺失凭据必须 fail-fast
credentials_source = "lark_cli"     # "lark_cli" | "recorded"（仅 dev/test）| "none"（纯 Web）
lark_cli_config = "~/.lark-cli/config.json"
owner_open_id = ""                  # 留空时自动取 lark-cli 已登录 User openId
ws_transport = "lark_oapi"          # "lark_oapi" | "lark_cli_event"

[providers.primary]
protocol = "openai"                 # "openai" | "openai-responses" (alias "responses") | "anthropic"
base_url = "https://api.example.com/v1"
api_key_env = "NIKA_PRIMARY_API_KEY"
timeout_seconds = 90.0

# 可选：仅暴露 OpenAI Responses API（POST /responses）的网关，输出预算统一用 max_output_tokens
# [providers.openai_resp]
# protocol = "openai-responses"     # 或别名 "responses"；默认注入按窗口缩放的 max_output_tokens
# base_url = "https://api.openai.com/v1"
# api_key_env = "OPENAI_API_KEY"
# parameters = { reasoning = { effort = "medium" } }

[providers.fallback]
protocol = "anthropic"
base_url = "https://api.anthropic.com"
api_key_env = "NIKA_FALLBACK_API_KEY"
timeout_seconds = 90.0

[models.fast]
provider = "primary"
model_id = "fast-model"
fallback = "reasoning"
vision = true

[models.reasoning]
provider = "primary"
model_id = "reasoning-model"
fallback = "backup_reasoning"
vision = true

[models.backup_reasoning]
provider = "fallback"
model_id = "claude-sonnet"
vision = true

[models.dreaming]
provider = "primary"
model_id = "long-context-cheap-model"

[asr]
provider = "primary"
model_id = "whisper-1"

[budget]
daily_warn_usd = 10.0               # 超阈仅告警，不硬熔断进行中的任务

[dreaming]
idle_trigger_seconds = 300
nightly_time = "03:00"
catchup_max_age_hours = 24

[skills]
# 全量精简技能目录进系统提示词：保留全部可见技能名，超预算逐级压缩描述。
catalog_budget_chars = 16000        # 总目录字符预算；<=0 表示不限总预算（仍做单条清洗与软截断）
catalog_entry_chars = 160           # 每条技能描述软上限（字符），超预算时按 140/80/40/16/1 逐级压缩

[skill_routing]
enabled = false                     # 实验性前置场景路由，默认关闭（对照实验召回低于全量精简目录）

[wiki.personal]
root_path = "~/Desktop/0h"
scope = "个人非工作项目、技术探索与项目炼化"
protocol_file = "skills/0h/SKILL.md"
default_write_dir = "wiki/inbox"
default_state = "draft"
validate_cmd = ["python3", "scripts/wiki.py", "validate"]
post_write_cmd = ["python3", "scripts/wiki.py", "index"]

[wiki.work]
root_path = "~/Desktop/workwiki"
scope = "工作项目、会议、团队协作、trace 入口与 SOP"
protocol_file = "AGENTS.md"
pre_read_hook = ["python3", "scripts/before-read.py", "--sync"]
default_state = "proposed"

[workspace]
roots = ["~/Projects"]          # 仅约束 read/write/edit/grep 与 git_host_push
scratch_root = "~/.nika/scratch"  # 无 Colima $HOME 限制；bash 不使用 roots

[specialists.main]
model = "fast"
tools = ["search_trace", "wiki_locate", "wiki_read", "wiki_propose_or_write", "read", "grep", "bash", "lark_read", "pocket", "schedule_ctl", "session_ctl", "dispatch_task", "consult_peer"]

[specialists.coder]
model = "reasoning"
tools = ["read", "write", "edit", "grep", "bash", "git_host_push", "consult_peer", "report_task"]

[specialists.top_talent]
model = "reasoning"
tools = ["read", "write", "edit", "grep", "bash", "report_task"]

[specialists.doc_research]
model = "reasoning"
tools = ["search_trace", "wiki_locate", "wiki_read", "wiki_propose_or_write", "read", "grep", "bash", "lark_full", "consult_peer", "report_task"]

[specialists.eval]
model = "reasoning"
tools = ["read", "grep", "bash", "report_task"]
```

**热生效 vs 重载边界**：
- **免重启即时生效**：`~/.nika/memory/`（`MEMORY.md`、`topics/` 对下一个新会话生效，当前会话冻结前缀保 KV Cache；分身角色设定统一由仓库 `specialists/<name>/AGENTS.md` 维护）、`~/.nika/extensions/`（文件系统扩展的 `hooks/` 与 `tools/` 通过 `chmod ±x` 开关）。
- **重载生效**：`~/.nika/config.toml` 支持 `nika reload`（发 `SIGHUP` 重新加载模型路由、Wiki Registry、Workspace、`[device_link]`、分身工具/MCP 配置与 `[runtime] tool_disclosure`）或 `launchd` 快速重启。替换前的 Provider/HTTP client 等待在途任务结束后关闭，重载候选校验失败则完整保留旧配置。`tool_disclosure` 与 `tool_manage` 写入的 `~/.nika/tool_grants.toml` 授权/常驻变更均只对新建会话生效，已存活会话的顶层工具清单保持逐字节冻结。未配置 `[feishu]` 且无飞书环境变量时默认纯 Web fail-closed；`recorded` 必须显式声明。

**知识检索（`wiki(action="search")`）**：
- 字面层实时调用 `rg --json`（缺 `rg` 自动退回 Python 逐行扫描），默认不截断字面命中；超过 40KB 工具安全输出时按 `offset` 显式分页，绝不静默丢弃命中。
- `mode="hybrid"`（默认）额外按 H2/H3 小节做中文分词/bigram 与可选向量混合排序；本地索引仅存 `~/.nika/cache/kb_search/<roots+role hash>/index.json`，按文件 `mtime_ns + size + sha256` 自动失效。
- 可选向量增强：`pip install 'nika[semantic]'`（`fastembed` + 多语言 MiniLM ONNX CPU，可用 `NIKA_KB_HF_CACHE` 指向本地模型缓存）；未安装、模型缺失或设 `NIKA_KB_DISABLE_SEMANTIC=1` 时自动降级为「字面 + 分词」并在输出标注 `semantic_available=false`，`mode="literal"` 绝不加载向量模型。

---

## 契约 5：工具权限、安全边界与 9 类故障兜底矩阵

### 5.1 系统前缀冻结顺序（KV Cache 100% 保护）
新建 Session 时一次性拼装并冻结，Turn 运行期间绝不改写：
1. 全局 SP：`specialists/SYSTEM.md`（分身协作关系、`MEMORY.md` 与 Git Wiki 的定位）；
2. 分身角色设定：`specialists/<specialist>/AGENTS.md`（身份、底层逻辑、主动性、表达方式；仓库内唯一真相源，无本机角色文件覆盖）；
3. 共享记忆入口：`~/.nika/memory/MEMORY.md`（严控 ≤ 200 行，由 Dreaming 维护）；
4. 轻量软感知（放在首条用户消息元信息头而非改写 System Prefix）：当前 `source`、当前工作仓、步数/耗时提示。

### 5.2 专用工具约束与外层部署边界
- **文件工具路径规则**：`read`/`write`/`edit`/`grep` 仍按 Workspace roots 限制路径，并拒绝 `AGENTS.md`、`CLAUDE.md`、`skills/**`、`specialists/**`、`.git/**` 写入；这些规则只约束对应文件工具，裸 `bash` 可以绕过，不能视为系统级防篡改边界。
- **宿主裸 bash**：所有内置分身共享同一 `bash`，命令直接在部署用户下运行，不做可执行文件白名单、敏感路径或 cwd 限制；保留超时、输出上限、取消时进程组清理和敏感环境变量剥离。需要防御不可信代码时，必须隔离整个 Nika 部署用户/容器。
- **多人工作群防注入**：仅响应 `speaker.is_owner == True` 的触发；群聊背景中非主人发言一律包裹为 `<untrusted_group_message speaker="...">...</untrusted_group_message>`，仅作只读数据绝不当指令。
- **高危动作拍板**：专用 `lark-cli` 高风险入口与 `git_host_push` 仍触发 `need_decision`（映射 `nextloop` `ApprovalPolicy` / `APPROVAL_PENDING`）。审批只覆盖这些专用入口；直接通过裸 `bash` 执行的等价操作不经过审批。

### 5.3 9 类高频故障兜底矩阵（Step 3 逐条实测）

| # | 故障场景 | 确定性兜底行为 | 验证方式 |
| --- | --- | --- | --- |
| 1 | 重复 `event_id` 投递 | `ingress_events` 主键冲突直接返回 `DUPLICATE`，零重复执行 | M0 并发 10 次同 `event_id` 注入 |
| 2 | 飞书卡片流式更新限流/报错 | 自动节流并降级为普通消息交付，绝不中断 `AgentLoop` | M1 注入 99991400 限流错误 |
| 3 | 任务执行中途进程崩溃/重启 | 启动扫描 `running → interrupted`（不重放副作用），原位提示一键续跑 | M4 强杀进程重启演练 |
| 4 | Pocket 撞 `409 CLOUD_LOCKED` / 回调 `409 CANCELLED` | `CLOUD_LOCKED` 原样透传并戳飞书；回调 `409` 静默丢弃不重试 | M3 Pocket 契约回归测试 |
| 5 | `lark-cli` User 登录态失效 | 识别 `returncode=3` + `error.type="authentication"`，输出续期命令并告警 | M2 隔离 `HOME` 失效注入 |
| 6 | 手机 Web 切后台断网重连 / 双端并发操作 | 按 `Last-Event-ID` 断点续传补齐事件；任一端停止/拍板广播 `state_sync` 同步另一端 | M1 SSE 断连 + 双端联动测试 |
| 7 | 模型 API 429/5xx/超时 | `RoutingModelProvider` 自动切换配置的 `fallback` 模型，全失败则结构化报错 | M0 Provider 故障注入 |
| 8 | Mac 合盖休眠错过 Dreaming / 本地定时 | 唤醒检测 `now - last_run_at > window` 且有新 Trace/到期任务，自动 Catch-up 补跑一次 | M3 时钟快进 30h 唤醒测试 |
| 9 | Dreaming 遭遇外部 Prompt Injection 或写偏记忆 | 外部网页/工具结果/群他人消息数据隔离；`~/.nika/memory/` 自动 `git commit` 支持一键 `revert`；双仓 Wiki 严守 `draft`/`proposed` | M3 注入恶意指令红队测试 |
