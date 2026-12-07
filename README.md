<div align="center">
  <img src="docs/assets/nika-hero.svg" alt="Nika — 单用户个人 Agent 调度层" width="100%">
  <br>
  <p>
    <img src="https://img.shields.io/badge/python-3.11%2B-1a1917?style=flat-square" alt="Python 3.11+">
    <a href="https://github.com/12bitsD/nextloop"><img src="https://img.shields.io/badge/kernel-nextloop_1.1.0rc1-1a1917?style=flat-square" alt="nextloop"></a>
    <img src="https://img.shields.io/badge/license-MIT-1a1917?style=flat-square" alt="MIT">
  </p>
  <p>
    <a href="#为什么做-nika">为什么做</a> ·
    <a href="#核心机制">核心机制</a> ·
    <a href="#架构与分身">架构与分身</a> ·
    <a href="#快速开始">快速开始</a> ·
    <a href="#运维与开发">运维与开发</a>
  </p>
</div>

Nika 是跑在本机的单用户个人 Agent。飞书（私聊、话题、文档评论）、Web/PWA 和 [Pocket](https://github.com/12bitsD/pocket) 共用一个入口，负责任务分发、文档修改、代码执行、日程待办和长期记忆。

---

## 为什么做 Nika

多步 Agent 的常见故障出在状态管理：对话一长就丢上下文，进程一重启就重复发消息、重复执行写操作。另一种做法是给个人 Bot 配齐消息队列、向量库和多个 IM 机器人账号，维护成本远超单用户的需求。

Nika 只服务一个用户，把职责拆成两半：**调度、权限和状态由代码与 SQLite 维护；推理和工具调用交给 [`nextloop`](https://github.com/12bitsD/nextloop)。** 运行态只有一个 Python 进程和 `~/.nika/` 目录。

---

## 核心机制

### 统一入口与任务路由

飞书、Web、Pocket 和定时任务先经薄适配器转成**统一信封（`IngressEvent`：事件 ID、来源、话题标识、内容、回复目标）**，再进入同一个调度器。

对外只有 `main` 一个入口：只读查询和日常事务由 `main` 直接处理；写代码、长篇研究、评测等任务通过 `dispatch_task` 派给对应的**分身（Specialist：按角色划分的独立 Agent，各有固定 `AGENTS.md` 和工具白名单）**。执行进度在同一张飞书任务卡或 Web 会话里实时更新。

任务卡与派单路由由代码保证：

- **任务卡多分身与 Switch**：一个 Task 对应一张任务卡（或 Web 会话），卡内每个分身持有各自的常驻 Session，上下文互相隔离。`main` 派单后同步等待分身汇报，亲自验收或打回重做后再向你交付；你可以随时点击飞书卡片按钮或 Web 顶部 Agent 切换条（`/agent`）在 `main` 与各分身之间切换对话对象——Web 端按分身严格隔离展示各自的问答历史（`main` 只看 `main`，`eval` 只看 `eval`），后台派单不会抢占你正在看的页签；分身也可通过 `report_task(status="handoff", target="...")` 把对话转交给其他分身（默认退回 `main`）。
- **IM 交互细节**：收到飞书消息立即打 👀 表情回执；飞书支持 `/new`（开独立新话题）、`/agent`、`/ws`、`/rename`、`/archive`、`/stop`、`/model`、`/help`；回复消息自动带原文锚点，群内自动带转义后的最近上下文；卡片实时折叠面板展示各分身工具名、参数摘要、耗时与 ✓/✗；最终卡片底部小字展示耗时/缓存遥测与 Wiki/Doc 回执。Web 设置弹窗内置「飞书 IM」连接自检（凭证、白名单、消息事件、卡片回调），保存后热重连无需重启。
- **会话命名与按名找回**：所有会话标题统一截断在 **20 字以内**；你可以在 Web 侧栏双击标题（或点悬停出现的 ✎）、或在飞书发 `/rename <名称>` 给任意会话命名，名称持久化绑定到会话 ID 并跨端同步；之后可以直接对 Bot 说「找一下叫 XX 的会话说了啥 / 把它改名为 YY」，由 `session_ctl` 按名定位。
- **模型热切换与无界执行**：飞书 `/model` 或 Web 底部模型按钮可随时切换模型、从网关拉取模型列表并配置别名、视觉、失败降级与**上下文窗口 `context_window`（默认 `970000`，可改）**，保存后免重启生效；所有分身默认不限制最大步数（`max_steps = None`），长任务不会被步数硬上限截断。
- **多模态与产物回传**：飞书与 Web 的图片、文件、语音（可配 Whisper ASR）、表情包统一落盘进入上下文；`models.*.vision = true` 时图片以原生多模态块送入模型。生成的图表、PDF、CSV 等产物自动回传为飞书图片/文件和 Web 可点击附件。
- **结构化拍板与一键恢复**：审批卡片直接展示待批工具、参数与风险范围，支持附言批准/拒绝；失败自动脱敏并说人话，提供「重试」按钮；进程重启中断后提供「一键续跑」。
- **评论锚点（Comment-as-Anchor）**：从飞书文档评论触发时，自动带上被评论段落及前后文；修改按二级标题定位章节局部替换，写入后强制回读校验并附回执。

### 只读盲审与人工拍板

`main`、`coder`、`doc_research` 可以调用 `consult_peer`，把待审产物和具体问题发给另一个分身做**盲审（被调方只拿到产物与问题，看不到对话历史）**。运行时自动移除被调方的写入与执行工具，并在代码层限制 `depth=1`：禁止嵌套盲审，也禁止同角色自审。

外部执行按风险分级：

- 代码命令直接运行在 Nika 的部署用户下，不经过 Docker、命令白名单或 cwd 限制；子进程仍会剥离敏感环境变量，并在超时/取消时清理整个进程组。
- `git_host_push` 等专用高风险工具会将任务置为 `need_decision`，等你在飞书卡片或 Web 端**拍板（批准或拒绝）**后继续；这层审批只约束专用工具入口，裸 `bash` 不经过拍板。任一端发起 `/stop` 都会级联取消相关子任务并同步双端状态。

### 本地记忆与 Wiki

长期上下文分两层，全部保存在本地纯文本 Git 仓中：

- **三段式前缀 + 一层 Memory**：新会话按 `specialists/SYSTEM.md`（全局共享背景与协作约定）→ `specialists/<name>/AGENTS.md`（该分身的身份、底层逻辑、主动性与表达方式，仓库内唯一真相源）→ `~/.nika/memory/MEMORY.md`（≤200 行共享记忆）拼装**冻结前缀（Frozen Prefix：会话期间字节不变，直接复用模型的前缀缓存 KV Cache）**。后台 **Dreaming** 定期消化已收尾的空闲会话（仅标记 `dreamed_at`，**不会自动归档或隐藏会话**；归档仅由你手动触发、飞书 `/new` 或 Pocket 一次性通知产生，且 Web 端支持一键「取消归档」），把可复用事实与经验写入 `MEMORY.md` 或 `topics/`，不改写分身的 `AGENTS.md`；每次变更生成独立 Git commit，可用 `git revert` 撤回。
- **Wiki Registry**：在 `[wiki.<name>]` 中挂载现有的个人 Wiki（如 `0h`）或工作 Wiki（如 `WorkWiki`）。分身先用 `wiki_locate` 查页面元信息与二级标题大纲，再用 `wiki_read` 按范围精读；写入通过 `wiki_propose_or_write` 走各仓校验规则，完成后返回真实 Git commit hash。

跨话题查证走 `session_ctl`（按标题 `find` / `inspect` / `rename` 或读取近期会话记录）和 `search_trace`（查询本地 SQLite FTS5 全文索引），直接读库返回。

### 本机与跨设备执行、克制的工具上下文

- **本机裸 bash + Device Link**：命令默认直接在部署用户下运行；配置 `[device_link]` 后，`bash(device="<设备名>")` 可在已接入的 Mac / Windows / Linux / Pod 上同步或后台（`detach=true`）执行，`device_link` 管设备与后台任务，`device_transfer` 负责 ≤500MB 跨设备传文件。
- **按需提供工具说明**：裁掉冗余字段描述，只保留格式、单位、默认值等关键约束；工具少时直接下发，工具变多时自动切为「常用工具常驻、其余用时再查参数」（`[runtime] tool_disclosure`）。
- **角色自主开通工具**：`main` 可通过 `tool_manage` 查看、开通或常驻工具，保存后对新的会话立即生效，无需重启服务。

### 持久化、恢复与静默通知

- **先落库再执行**：入站事件、任务状态和输出流统一写入 `nika.db`（SQLite WAL，共 7 张表）。调度器按 `event_id` 去重，飞书重推同一条消息只执行一次。
- **崩溃恢复（`recover()`）**：进程重启或系统休眠唤醒后，已落库的 `queued` 任务自动拉起；未完成的 `running` 任务标记为 `interrupted` 并释放线程占用，可从原话题恢复执行。结果未知的写操作保持原状，等待核查。
- **默认静默**：Pocket 定时任务与本地 cron 执行完毕后只回写结果；仅在到达提醒时间、遇到手机端锁（`409 CLOUD_LOCKED`）或进入 `need_decision` 时推送飞书通知。

---

## 架构与分身

<p align="center">
  <img src="docs/assets/nika-architecture.svg" alt="Nika 架构：渠道接入、确定性调度、nextloop 引擎与宿主工具执行" width="100%">
</p>

Nika 复用 `nextloop` 的 AgentLoop、上下文压缩与多模型 Provider，自身实现渠道适配、调度器与工具运行时。内置 5 个分身配置包（`specialists/*/pack.toml`），可在 `~/.nika/config.toml` 中覆盖各自的模型与工具/MCP 白名单。所有分身都共享同一个宿主 `bash`：

| 分身 | 职责 | 边界 |
| --- | --- | --- |
| `main` | 默认对话入口；澄清需求、处理日程与 Wiki、派单与发起盲审、`tool_manage` 授权 | 查询直接处理，重任务派单；可使用宿主及远端 bash |
| `coder` | 定位问题根因、修改代码、运行测试验证 | 宿主/远端直接执行；`git_host_push` 提供独立审批路径 |
| `doc_research` | 一手资料研究、飞书文档撰写与章节修改、维护 Wiki | 文档写入后强制回读；可使用宿主及远端 bash |
| `top_talent` | 最小实验验证假设、零背景评审方案与代码 | 文件工具默认限定 scratch；bash 不受目录约束 |
| `eval` | 设计评测标准、对照执行轨迹做失败归因 | 默认不暴露 write/edit；bash 可直接读写执行 |

---

## 快速开始

要求 Python `3.11+`（依赖会自动安装 `nextloop==1.1.0rc1`）。最小配置仅启动本地 Web 端：

```sh
# 1. 安装
python -m pip install -e .

# 2. 设置 Web 登录密码（写入 0600 权限的 ~/.nika/auth.json）
nika auth init

# 3. 创建配置文件
mkdir -p ~/.nika && $EDITOR ~/.nika/config.toml
```

最小 `~/.nika/config.toml`（数据库默认位于 `~/.nika/nika.db`，替换 `model_id` 为实际模型）：

```toml
[providers.primary]
protocol = "openai"
base_url = "https://api.openai.com/v1"
api_key_env = "OPENAI_API_KEY"

[models.fast]
provider = "primary"
model_id = "replace-with-your-model-id"
context_window = 970000  # 可选，默认 970000；透传给 AgentLoop 的压缩阈值

[specialists.main]
model = "fast"
tools = ["search_trace", "schedule_ctl", "session_ctl", "dispatch_task", "consult_peer", "bash"]

[feishu]
credentials_source = "none"
```

将 `OPENAI_API_KEY=...` 写入权限为 `0600` 的 `~/.nika/secrets.env`（或注入环境变量），然后检查并启动：

```sh
# 4. 检查配置、分身包与 SQLite 建表
nika check

# 5. 启动服务（启动时自动执行崩溃恢复）
nika serve
```

浏览器打开 `http://127.0.0.1:8787` 登录（无 `#hash` 访问时自动恢复上次打开的会话）。缺少后端配置的工具会自动隐藏，`nika check` 的 `disabled_tools` 字段会列出原因；若 `[specialists.<name>].tools` 显式声明了缺失后端的工具，启动时会 fail-fast 并指出缺少的配置项。

### 外部能力配置

- **飞书**：本机使用时安装并登录 `lark-cli`，设置 `[feishu]` 的 `credentials_source = "lark_cli"` 与 `owner_open_id`，复用 `~/.lark-cli/config.json` 凭证；无 Keychain 的容器/服务器环境可直接在 `~/.nika/secrets.env` 注入 `NIKA_FEISHU_APP_ID`、`NIKA_FEISHU_APP_SECRET` 与 `NIKA_FEISHU_OWNER_OPEN_ID`（配合 `ws_transport = "lark_oapi"` 长连接）。
- **Git Wiki**：添加 `[wiki.<name>]` 并设置 `root_path` 为目标 Git 仓路径。
- **代码仓与 Workspace**：在 `[workspace]` 的 `roots` 中声明文件工具可访问的代码目录；`scratch_root` 默认为 `~/.nika/scratch`。宿主 `bash` 不依赖这些目录，也不要求 Docker。
- **Pocket**：配置 `NIKA_POCKET_BASE_URL` 与 `NIKA_POCKET_TOKEN` 环境变量。
- **Device Link**：安装 [`dl`](https://github.com/12bitsD/device-link)，在 `[device_link]` 中设置 `hub_url`（可选 `ca_path`、`binary`、`state_dir`），并将控制器凭证写入 `~/.nika/secrets.env` 的 `NIKA_DL_TOKEN`。

完整配置（多模型 Fallback、MCP、cron、Dreaming）见 [`docs/architecture/v2-contracts.md`](docs/architecture/v2-contracts.md)。

---

## 运维与开发

macOS 下可使用 [`deploy/com.nika.daemon.plist`](deploy/com.nika.daemon.plist) 通过 `launchd` 常驻运行。

| 命令 | 作用 |
| --- | --- |
| `nika status` | 查看数据库、当日 Token 用量与 Dreaming 状态 |
| `nika reload` | 发送 `SIGHUP` 热加载模型路由、Wiki 与工具配置，在途任务结束后切换 |
| `nika backup` | 在线热备 SQLite（完整性校验 + 原子替换）并打包 Memory Git 仓 |
| `nika export` | 按分身导出脱敏后的 OpenAI Chat JSONL 轨迹，用于离线评测 |
| `nika recover` | 离线修复中断的任务状态，仅修改数据库记录 |

提交前检查：

```sh
# bits 风格检查、ruff、mypy --strict、pytest 与敏感信息扫描
./scripts/verify.sh

# 真实模型端到端评测（Stage 0–4，零 Mock）
python scripts/eval.py --stage 4
```

目录结构：

```text
src/nika/        调度器、SQLite 账本、Starlette 服务、宿主与 Device Link 工具执行、tool_* 工具披露与授权
specialists/     5 个内置分身的 Prompt 与工具白名单
skills/          按需加载的技能（wiki、feishu_doc）
deploy/          launchd 模板
scripts/         静态检查（verify.sh）与评测入口（eval.py、eval_tool_disclosure.py）
tests/           领域契约测试（含 test_tool_disclosure.py 与 test_config_wiring_ssot.py）
docs/            架构契约、设计记录与 ADR
```

相关文档：

- [`VISION.md`](VISION.md)：产品目标与设计取舍
- [`docs/architecture/v2-contracts.md`](docs/architecture/v2-contracts.md)：配置 Schema、数据库与安全边界
- [`docs/adr/0003-tool-compaction-disclosure.md`](docs/adr/0003-tool-compaction-disclosure.md)：工具定义压缩、按需加载与角色授权的决策依据
- [`docs/design/harness.md`](docs/design/harness.md) · [`docs/design/agentwiki.md`](docs/design/agentwiki.md) · [`docs/design/proactive-and-feishu.md`](docs/design/proactive-and-feishu.md)：早期设计记录
- [`CONTEXT.md`](CONTEXT.md)：领域术语表

> **公开仓库边界**：禁止提交真实密钥、私有 Wiki 内容、会话轨迹、内网地址或个人 `open_id`。`./scripts/verify.sh` 包含自动化泄露扫描。
