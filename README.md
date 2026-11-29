<div align="center">
  <img src="docs/assets/nika-hero.png" alt="Nika — 面向个人真实工作的极简 Agent 调度内核" width="100%">
  <br><br>
  <p>
    <img src="https://img.shields.io/badge/python-3.11%2B-1a1917?style=flat-square" alt="Python 3.11+">
    <a href="https://github.com/12bitsD/nextloop"><img src="https://img.shields.io/badge/kernel-nextloop_1.1.0rc1-1a1917?style=flat-square" alt="nextloop"></a>
    <img src="https://img.shields.io/badge/pool-1_main_%2B_4_specialists-1a1917?style=flat-square" alt="1 main + 4 specialists">
    <img src="https://img.shields.io/badge/ledger-SQLite_WAL_·_7_tables-c44326?style=flat-square" alt="SQLite WAL 7 tables">
    <img src="https://img.shields.io/badge/license-MIT-1a1917?style=flat-square" alt="MIT">
  </p>
  <p>
    <a href="#为什么做-nika">为什么做</a> ·
    <a href="#怎么工作">怎么工作</a> ·
    <a href="#架构与分身一览">架构与分身</a> ·
    <a href="#快速开始与验证">快速开始</a> ·
    <a href="#运维与目录结构">运维与目录</a>
  </p>
</div>

---

## 为什么做 Nika

很多个人 Agent 框架要么把调度状态全交给模型自由文本去猜，一跑多步就丢上下文或重复副作用；要么动辄拉起消息队列、向量库和一堆聊天机器人账号，维护成本比干活本身还高。

Nika 的出发点很朴素：**只面向单一用户的真实工作，把确定性的事交给纯代码和 SQLite，把思考和执行交给 [`nextloop`](https://github.com/12bitsD/nextloop)**。

不在外面堆花哨的框架仪式，而是把飞书（私聊、子话题、文档评论）、Web/PWA、[Pocket](https://github.com/12bitsD/pocket) 日程待办、本地代码库与现有 Git Wiki 接进同一条**可崩溃恢复、可独立盲审、不打扰日常**的执行链路。

---

## 怎么工作

Nika 围绕「一个人怎么和自己的主参谋及专职分身顺手配合」设计了 5 个核心机制：

### 1. 单一入口进门，确定性 7 表账本 + 1 跳直达分身
对外永远只有一个 Nika，不拆一堆 IM 账号。所有入站事件经薄适配器归一化后写入单库 WAL 模式的 `nika.db`。Nika 拥有 7 张表（含 1 张 FTS5 虚表），绝不改写 `nextloop` 自有事件表：
- **调度与路由**：`ingress_events` 按 `event_id` 主键幂等防重；`threads` 保存来源、工作仓、活动任务、1 跳分身绑定及归档/导出/清理状态；`tasks` 保存 `queued` / `running` / `need_decision` / `blocked` / `interrupted` / `done` / `failed` 全阶段状态。轻事务由 `main` 秒回，重任务派单后原位刷新状态卡；后续在同一话题追问直接 **1 跳路由到原分身**，不绕道 `main`。
- **实时输出与检索**：`output_events` 以单调 `seq` 保存统一 `OutputEvent`，支撑 Web/PWA 历史与 SSE 断点续传；`trace_search_fts` 是 Nika 独立维护的 FTS5 全文索引，供 `search_trace` 跨飞书、Web 等来源检索历史轨迹。
- **后台运行与观测**：`schedules` 保存本地 once/cron 定时任务及下次执行时间；`usage_stats` 按分身、Provider、模型记录 Token 与估算成本。

分身遇到越界请求（如研发话题里顺手建日程）调 `report_task(status="handoff")`，在**同一 SQLite 事务内原子创建 `main` 接手任务**并切主；发送 `/stop` 可急停并级联取消打开的子任务。进程恢复后没有可重投终态消息的 `running` 任务转为 `interrupted`，可从原话题一键续跑。

### 2. 零上下文只读盲审（`consult_peer`，硬锁 `depth=1`）
内部协作收敛为 3 个工具：`dispatch_task`（仅 `main`）、`report_task`（仅 4 个分身）和 `consult_peer`（`main` / `coder` / `doc_research` 可用）：
- 盲审只传待审产物与具体问题，**不携带对话历史、私密上下文或倾向性引导**；
- 运行时剔除 `write` / `edit` / `bash` / `sandbox_bash` / `git_host_push` / `pocket` / `lark_full` / `wiki_propose_or_write` / `schedule_ctl` / `session_ctl` / `dispatch_task`，并在 `feishu_doc` 与 Wiki Registry 写入路径另设只读 guard；
- 代码层硬锁 `depth=1` 并禁止同分身自审（如 `coder -> coder`），从根上杜绝套娃死循环。

### 3. 原生打通飞书、Pocket 与可插拔 Wiki Registry（默认静默）
- **Wiki Registry**：通过 `~/.nika/config.toml` 的 `[wiki.<name>]` 挂载 `0h`、`WorkWiki` 或更多现有 Git 仓，不另造第三套私有 Wiki 或 Vector DB；`wiki_locate` 先定位页面与 H2 大纲，`wiki_read` 精准读取，`wiki_propose_or_write` 遵守各仓 draft/proposed、validator 与保护路径规则，并返回真实 `rev <short_sha>` 回执；
- **Pocket 双向极简接入**：不包 MCP，给 `main` 配原生 `pocket(method, params)` HTTP 工具直连 `/v1/rpc/{method}`（只读并行、写操作自动带幂等 `request_id` 独占执行）；撞到手机端本机锁 `409 CLOUD_LOCKED` 立即停手如实告知；入站 `/webhooks/pocket` 落库即回 `202 Accepted`，跑完默认静默回写摘要，仅在要求提醒或异常卡住时才推飞书；
- **飞书业务与文档锚点**：`lark_read` / `lark_full` 复用本机 `lark-cli` 双身份并区分只读/完整业务权限；`feishu_doc` 在评论触发时利用锚点上下文，按二级标题做局部块更新并在写后强制回读核验，不整篇覆盖文档。

### 4. 克制的工具上下文与角色自主授权
- **按需提供工具说明**：裁掉模型一看字段名就懂的冗余描述，只保留格式、单位、默认值等关键约束；工具少时直接下发，工具变多时自动切为「常用工具常驻、其余用时再查参数」，减少上下文开销；
- **角色自主开通工具**：`main` 可通过 `tool_manage` 查看、开通或常驻工具，保存后对新的会话立即生效，无需重启服务。

### 5. 崩溃可恢复、双端可观测、可离线进化
- **启动自愈（`recover()`）**：复用 `nextloop` 事件日志重投进程崩溃前尚未确认的 `FinalMessage`；没有可重投终态消息的 `running` 任务标为 `interrupted` 并释放线程活动锁，交付结果未知则标为 `blocked`，持久化 `queued` 任务自动拉起；
- **Starlette + uvicorn ASGI**：同一服务承载飞书/Pocket Webhook、响应式 Web/PWA、单用户 Cookie 鉴权、附件、`/api/status` 与会话 API；SSE 支持心跳和 `Last-Event-ID` 断点续传，飞书 Webhook 默认 Fail-Closed 鉴权并校验 300 秒签名窗口；
- **极简运维与离线 RSI**：提供 `nika check / status / auth init|reset / reload / backup / export / recover / serve`。热备走临时文件 `0600` 原子替换，轨迹导出按分身自动脱敏密钥，方便独立 RSI 仓库离线迭代只读分身包。

---

## 架构与分身一览

<p align="center">
  <img src="docs/assets/nika-architecture.png" alt="Nika 四层确定性架构与 1 主 + 4 专分身池" width="100%">
</p>

公开仓的 `specialists/*/pack.toml` 提供 Prompt 与默认工具白名单；`~/.nika/config.toml` 中的 `[specialists.<name>]` 可进一步按角色配置模型、已注册工具、Sandbox Profile 与 MCP allowlist。典型 v2 分工如下，最终可见工具取运行时注册结果与角色白名单的交集：

| 分身 | 角色定位 | 典型 v2 工具 | 边界 |
| --- | --- | --- | --- |
| **`main`** | 主参谋（唯一对外入口） | `search_trace`、`wiki_locate` / `wiki_read` / `wiki_propose_or_write`、`lark_read`、`pocket`、`schedule_ctl`、`session_ctl`、`tool_manage`、`dispatch_task`、`consult_peer` | 默认无 shell；轻活秒回，重活派单 |
| **`top_talent`** | Day-1 探索先锋 & 盲审官 | `read`、`write`、`edit`、`grep`、`bash`、`report_task` | 探索与写入限定于配置的 scratch/沙箱边界，默认无 Wiki 写权限 |
| **`coder`** | 工程研发分身 | `read`、`write`、`edit`、`grep`、`bash`、`sandbox_bash`、`git_host_push`、`consult_peer`、`report_task` | 改码后须实跑测试；容器不持 SSH 密钥，宿主机 push 须 `need_decision` 批准 |
| **`doc_research`** | 文献研究员 & 主笔 | `search_trace`、Wiki Registry 三工具、`read`、`grep`、`lark_full`、`feishu_doc`、`consult_peer`、`report_task` | 默认无 shell；删除、整篇覆盖、改权限等高危操作受拍板与回读护栏约束 |
| **`eval`** | 独立评测与归因官 | `read`、`grep`、`sandbox_bash`、`report_task` | 被测仓按 Profile 只读挂载，结论以实测证据为准 |

---

## 快速开始与验证

需要 Python `3.11+` 与 `nextloop==1.1.0rc1`；Starlette、uvicorn 等运行依赖已声明在 `pyproject.toml`。

```sh
# 1. 安装依赖（可编辑模式）
python -m pip install -e .

# 2. 交互式设置 Web/PWA 密码，写入 0600 的 ~/.nika/auth.json
nika auth init

# 3. 创建统一运行配置（示例见下）
$EDITOR ~/.nika/config.toml
```

最小 `~/.nika/config.toml` 示例（把 `replace-with-your-model-id` 换成实际模型 ID）：

```toml
[runtime]
home_dir = "~/.nika"
db_path = "~/.nika/nika.db"
memory_dir = "~/.nika/memory"
extensions_dir = "~/.nika/extensions"
attachments_dir = "~/.nika/attachments"

[providers.primary]
protocol = "openai"
base_url = "https://api.openai.com/v1"
api_key_env = "OPENAI_API_KEY"

[models.fast]
provider = "primary"
model_id = "replace-with-your-model-id"

[specialists.main]
model = "fast"
sandbox_profile = "none"
tools = ["search_trace", "schedule_ctl", "session_ctl", "dispatch_task", "consult_peer"]

# 纯 Web/PWA 启动；接入飞书时改为 lark_cli 并配置凭据。
[feishu]
credentials_source = "none"
```

将 `OPENAI_API_KEY` 放入权限为 `0600` 的 `~/.nika/secrets.env`，或注入进程环境。上述最小配置可在无飞书、Wiki、Pocket、Workspace 后端的纯 Web 环境启动；未配置后端对应的分身工具与 Skill 会自动裁减，`nika check` 的 `disabled_tools` 会列出开启方式。需要这些能力时，再配置 `[wiki.<name>]`、`sandbox.workspace_roots`、`NIKA_POCKET_BASE_URL` + `NIKA_POCKET_TOKEN`，并将飞书改为 `credentials_source = "lark_cli"` 以复用 `~/.lark-cli/config.json`；只有本地开发/测试才应显式使用 `recorded`。若 `[specialists.<name>].tools` 显式请求了缺失后端，`check` 与 `serve` 会一起 fail-fast，并指出需要补充的配置。完整配置见 [`docs/architecture/v2-contracts.md`](docs/architecture/v2-contracts.md)。

```sh
# 4. 自检 nextloop、5 个分身包、SQLite WAL 建表与 Colima 挂载约束
nika check --db "$HOME/.nika/nika.db" --config "$HOME/.nika/config.toml"

# 5. 启动 ASGI 守护进程（启动时自动执行崩溃恢复）
# serve 的数据库路径由 --db 决定，这里显式与统一配置保持一致
nika serve --host 127.0.0.1 --port 8787 --db "$HOME/.nika/nika.db"
```

常驻 macOS 后台可直接参考 [`deploy/com.nika.daemon.plist`](deploy/com.nika.daemon.plist)（替换路径与环境变量后交由 `launchd` 托管）。

### 本地静态门禁与真模型全量验收

```sh
# 静态风格、类型、黑盒单测与卫生检查（bits / ruff / mypy --strict / pytest / hygiene）
./scripts/verify.sh

# 零 Mock 真模型 Stage 0–4 端到端行为评测（含本地 ASGI 链路）
python scripts/eval.py --stage 4
```

---

## 运维与目录结构

完整 CLI 为 `check`、`status`、`auth init|reset`、`reload`、`backup`、`export`、`recover`、`serve`。`reload` 通过 `~/.nika/nika.pid` 向守护进程发送 `SIGHUP`，热加载模型 Provider 与角色路由、Wiki Registry、分身工具/MCP 配置及 Sandbox Profile/Runtime；被替换的 Provider、HTTP client 与 Sandbox 会等待原在途任务结束后关闭。其他结构性配置变更应重启服务。

```sh
# 查看 DB、当日用量、Docker、Memory 与 Dreaming 状态
nika status --config "$HOME/.nika/config.toml"

# 在线热备份 SQLite（PRAGMA integrity_check + 0600 原子替换），并打包一层 Memory Git 仓
nika backup --db "$HOME/.nika/nika.db" \
  --out "$HOME/.nika/backups/nika-latest.db" \
  --memory-dir "$HOME/.nika/memory"

# 按分身导出脱敏后的 OpenAI Chat JSONL 轨迹（供离线 RSI 评测）
nika export --db "$HOME/.nika/nika.db" --out "$HOME/.nika/exports"

# 离线安全修复崩溃态（不拉起 queued 任务，也不调用真模型）
nika recover --db "$HOME/.nika/nika.db"
```

目标目录结构如下（Wave 1 完成模块切分，Wave 2 收敛测试导入与命名）：

```text
nika/
├── src/nika/
│   ├── cli.py               薄 argparse 入口、命令分发与兼容 re-export
│   ├── ops.py               check/status/auth/reload/backup/recover 与路径解析
│   ├── export.py            轨迹导出、分组 JSONL 写入与密钥脱敏
│   ├── daemon/              可配置 serve 运行时
│   │   ├── __init__.py      ServeSpec、ConfiguredServeRuntime 与 serve 公共接口
│   │   ├── command.py       CLI serve 参数到 ServeSpec 的组合适配
│   │   ├── assembly.py      Provider、渠道、工具运行时与分身包装配
│   │   ├── lifecycle.py     启动/关闭、SIGHUP 候选切换与优雅排空
│   │   └── maintenance.py   后台维护与 Dreaming 引擎构建
│   ├── contracts.py         统一 Ingress/Control/OutputEvent、任务状态与 nextloop 版本门禁
│   ├── config.py            ~/.nika/config.toml、私有目录布局与 Colima 挂载约束
│   ├── db.py                SCHEMA_SQL + NikaLedger（7 表 WAL、FTS5、schedules、usage_stats）
│   ├── ledger_records.py    任务/线程/日程记录、行解码与 ReplyTarget JSON 编解码
│   ├── scheduler.py         确定性调度、分身路由、单卡进度桥接、/stop 与 recover()
│   ├── delivery.py          SchedulerDeps、任务交付与恢复摘要
│   ├── tools.py             工具注册、会话范围冻结、盲审隔离与展示策略装配
│   ├── tool_actions.py      多动作工具参数契约、内联渲染与校验
│   ├── tool_compact.py      工具定义压缩与按规模自动选择展示策略
│   ├── tool_disclosure.py   按需工具运行时包装与每会话提示去重
│   ├── tool_admin.py        tool_manage 角色授权与 tool_grants.toml 持久化
│   ├── orchestration.py     report_task、原子 handoff 与只读 depth=1 consult_peer
│   ├── models.py            多 Provider/模型路由、Fallback 与 Token 成本记账
│   ├── http_app.py          Starlette 路由、Web/PWA、Cookie Auth 与 SSE
│   ├── webhook_ingress.py   有界请求体、飞书验签与 Feishu/Pocket Webhook 解析
│   ├── web_ui.py            Web/PWA 静态资源加载
│   ├── events.py            OutputEventBus、持久化回放与实时订阅
│   ├── feishu.py            飞书入站适配、话题线索与状态卡
│   ├── feishu_live.py       飞书 WS、CardKit 2.0、多模态与双端状态同步
│   ├── lark_tools.py        lark-cli 分权封装（lark_read / lark_full）
│   ├── feishu_doc.py        飞书文档章节解析与写后强制回读校验
│   ├── pocket.py            Pocket 原生 RPC 与 /webhooks/pocket 适配器
│   ├── sandbox.py           ExecBackend、Colima Docker、sandbox_bash 与 git_host_push
│   ├── workspace.py         路径 containment、文件工具与有界宿主 bash
│   ├── shell_guard/         宿主 bash 安全校验包
│   │   ├── __init__.py      validate_host_bash 小型公共接口
│   │   ├── policy.py        命令选项 Schema 与安全策略常量
│   │   ├── parser.py        shlex、quote、glob、重定向与选项解析
│   │   └── rules.py         git/pytest/cp/mv/ln/env/path 规则
│   ├── wiki_registry.py     可插拔 Wiki Registry 与渐进披露三工具
│   ├── wiki.py              兼容双仓 Wiki、H2-TOC 与 Git 回执
│   ├── memory_prefix.py     FrozenPrefixAssembler 与轻量运行时软感知
│   ├── dreaming.py          两段式增量 Dreaming 与一层 Memory Git 提交
│   ├── sessions.py          基于 SQLite 的跨话题只读回忆（session_ctl）
│   ├── trace_tools.py       search_trace 与两阶段安全清理
│   ├── schedules.py         once/cron 调度执行器与 schedule_ctl
│   ├── attachments.py       附件存储、图片/音频/文件与 ASR
│   ├── extensions.py        Yomi 文件系统 hooks 与动态工具
│   ├── mcp_bridge.py        按分身 allowlist 装配外部 MCP Server
│   ├── packs.py             1 主 + 4 专配置包加载与校验
│   ├── auth.py              单用户密码哈希、Session Cookie 与防爆破锁定
│   └── eval/                零 Mock 真模型评测包
│       ├── runner.py        Provider 配置、groundedness 裁判与有界重试
│       ├── stage1.py … stage4.py
│       │                      Stage 1–4 端到端行为套件
│       └── fixtures.py      共享 ASGI 契约服务器与 Git/文档 fixtures
├── specialists/             默认分身包（pack.toml + prompt.md + 共享红线）
├── skills/                  按分身按需加载的 Skill（wiki / feishu_doc）
├── deploy/                  macOS launchd 常驻配置模板
├── scripts/                 verify.sh、check_hygiene.py 与零 Mock 真模型 eval.py
│   └── spikes/              独立、按需执行的早期实机探针
├── tests/                   按业务领域对齐的黑盒回归
│   ├── conftest.py          全局后台任务与子进程泄漏检查
│   ├── support.py           共享 builders、HTTP/TOML helpers 与契约 doubles
│   ├── test_foundation_config.py
│   ├── test_ledger_export.py
│   ├── test_scheduler_delivery.py
│   ├── test_tools_wiki.py
│   ├── test_shell_guard_sandbox.py
│   ├── test_channels_http.py
│   ├── test_memory_dreaming_ops.py
│   └── test_tool_disclosure.py
└── docs/                    v2 契约、升级计划、架构决策与展示素材
```

Wave 2 将测试 helper 收口到 `tests/support.py`，测试导入全面指向 canonical 模块，并删除 `src/nika/testing.py`、`src/nika/eval_runner.py`、`src/nika/eval_suites_s3.py` 三个 Wave 1 薄兼容 shim；Stage 3 源码可移植性契约直接检查 `src/nika/eval/stage3.py`。

### 核心文档索引

- [`VISION.md`](VISION.md) — 产品目标、克制原则与能力边界
- [`docs/architecture/v2-contracts.md`](docs/architecture/v2-contracts.md) — v2 统一配置、冻结前缀与安全边界契约
- [`docs/adr/0003-tool-compaction-disclosure.md`](docs/adr/0003-tool-compaction-disclosure.md) — 工具定义压缩、按需加载与角色授权的决策依据
- [`docs/architecture/nextloop-adapter.md`](docs/architecture/nextloop-adapter.md) — 与 `nextloop` 的接口契约及工具扩展开发指南
- [`docs/architecture/v2-upgrade-plan.md`](docs/architecture/v2-upgrade-plan.md) — M0–M4 模块切分与验证闭环
- [`docs/design/harness.md`](docs/design/harness.md) — 早期四层调度、统一信封与 Pocket 静默边界设计背景
- [`docs/design/agentwiki.md`](docs/design/agentwiki.md) · [`docs/design/proactive-and-feishu.md`](docs/design/proactive-and-feishu.md) — Wiki 检索回执、评论锚点与原位状态卡设计背景
- [`CONTEXT.md`](CONTEXT.md) — 领域词汇表

> **公开仓库边界**：请勿提交任何真实密钥、私有 Wiki 内容、真实会话轨迹、内网地址或个人 `open_id`；`./scripts/verify.sh` 已内置自动化泄露扫描门禁。
