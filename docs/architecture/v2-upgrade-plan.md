# Nika 改造执行 Plan（全模块定稿版 · 含 Gap 补全）

> **后续变更（2026-11-30）**：本文中的 Colima/Docker、ExecBackend、Sandbox Profile 与 Shell Guard 方案已废止。当前实现统一为所有分身使用部署用户下的宿主裸 `bash`；仅保留超时、输出上限、进程组清理和子进程环境清理。专用工具的审批只约束该工具入口，外层部署环境负责 OS 级隔离。以下内容保留为历史决策记录。

> **定位**：这份文档是后续正式动工时的**完整执行计划**。
> - **代码与私有运行态物理隔离**：
>   - **公开代码仓**：本仓库（`12bitsD/nika@d41154f` 基线，已跑通 Stage 0–4 与 `nextloop 1.1.0rc1`；开工前先收口当前未提交工作区并拉出独立分支/worktree），仅放框架代码、脱敏默认模板（`specialists/`）与测试，严守 `check_hygiene.py` 零隐私泄露红线；
>   - **本机私有运行根目录**：`~/.nika/`（不进公开仓），统一承载 `config.toml`、`secrets.env`（`0600`）/Keychain、`nika.db`、`memory/`（独立私有 Git 仓）、`extensions/`（文件系统扩展）、`attachments/`（附件中转区）与滚动日志；
>   - **外部资产双仓 Wiki**：个人 Wiki（`personal` / `0h`）与工作 Wiki（`work` / `WorkWiki`），路径在 `~/.nika/config.toml` 的 Wiki Registry 中声明。
> - **第一部分**规定执行时必须遵守的思考、设计与验收流程；**第二部分**承载模块 0–7 的完整目标规格与可执行 TODO。

---

## 第一部分：执行流程（拿到本 Plan 后的强制执行步骤）

> **铁律：禁止拿到 Plan 直接上手写业务代码。** 必须严格按 **Step 1 → Step 2 → Step 3** 顺序推进，确保落完后是一个简洁、优雅、稳定、真正好用的系统。

### Step 1：先深度思考「怎么把这件事做得更好」
1. **代码与环境实查**：通读现有代码、`nextloop 1.1.0rc1` 集成方式、`nika.db` 现有三表结构与 `CHECK` 约束、现有 `h11` HTTP 服务与飞书/Pocket/Wiki 实现、本机 `lark-cli` 状态，以及 `0h` / `WorkWiki` 两仓既有脚本与协议，明确「直接复用的基线 / 真痛点 / 隐性技术债」。
2. **第一性原理方案优化**：基于第二部分规格，用 5 条硬标尺审视并打磨设计：
   - **统一杠杆**：共性能力（入站预处理、上下文、调度、拍板、统一事件流、多模型路由）全部收敛进中间管线，不在渠道层复制逻辑；
   - **不丢账、可恢复**：入站幂等去重、事件先落 SQLite WAL 再外发；重启/断网/Mac 休眠不丢消息也不盲目重放有副作用的动作；
   - **高信噪比、低打扰**：默认静默边界清晰，支持双端随时停止/插话/接管，会话仅由用户显式归档折叠，Dreaming 蒸馏记忆不影响会话可见性；
   - **极简反过度设计**：每个新增抽象必须答清「有没有它体感差多少」，低价值抽象、历史半成品（如原生 `gui`）与死板硬门禁一律砍掉；
   - **优雅与可扩展**：协议内聚在配置/私有目录/Wiki 仓内（加新分身 = 加配置 + `roles/*.md`；加新 Wiki = Registry 注册一条；加新入口 = 接一个薄适配器 + 新 `source`），主框架少而深、数据库不写死硬编码枚举 `CHECK`。
3. **专项前置深度设计（三件决定上限与安全底线的事）**：
   - **分身灵魂与 Taste 萃取**：禁止用空泛形容词写 Prompt；先从用户认可的代码/文档与双仓 Wiki 笔记中，为 5 个分身提炼「锋利取舍(A>B) + 反品味黑名单 + 具体手癖 + 2–3 组 Good/Bad 短例」，写入 `~/.nika/memory/roles/*.md` 并交用户校准。
   - **Memory + Wiki + Dreaming 结构细化**：对照 Anthropic（2026-11）、Karpathy LLM Wiki 与本机 `0h`/`WorkWiki` 实证契约，敲定 `~/.nika/memory/` 模板、开会话 KV Cache 友好的前缀冻结拼装顺序、`wiki_*` 渐进工具协议与两段式 Dreaming（`Analyzer → Organizer`）Prompt，确保不污染双仓、不膨胀上下文、可防 Prompt Injection。
   - **沙箱分配与可配置隔离架构研究**：动手前专门调研 macOS 27 下容器/微 VM 沙箱最佳实践（Colima/Lima 常驻容器管理、Apple `container` 演进、Hermes `ExecBackend` 与 文件系统扩展模型），敲定「多代码仓挂载方案（如工作根挂载 + 任务级 `cwd` vs 按仓池化）+ 代理透传 + 声明式 Sandbox Profile Schema」，确保给 AgentLoop 改权限、切代码仓和扩展新分身只需改配置、零改代码。
4. **高风险外部依赖先跑最小 Spike（A–E）**：大改前用最小原型验证最易踩坑的边界：
   - **Spike A**：飞书长连接与卡片实测——直接复用本机 `~/.lark-cli/config.json` 中的应用凭证（零重复授权），对比 `lark-oapi` WS（独立线程桥接主循环 + 断线重连）与 `lark-cli event consume`（核验对消息/文档评论/CardKit 2.0 按钮回调的覆盖度），并实测 CardKit 2.0 流式更新限流与降级；
   - **Spike B**：复用本机已就绪的 `lark-cli` Bot + User 双身份（`lark-cli auth status` / macOS Keychain DPoP + `offline_access`），验证凭证自动续期、模拟失效报错特征与续期体验；
   - **Spike C**：ASGI（`Starlette` + `uvicorn`）经外部 HTTPS 反代/穿透暴露后的应用层单用户 Cookie 鉴权（含 `X-Forwarded-Proto` / `Secure` / 限频）与 Web/PWA SSE/WS 长连接在手机弱网切后台时的断点续传；
   - **Spike D**：本机 Colima/Docker 常驻容器实测——`docker exec` 延迟、bind-mount UID 权限映射、`:ro` 只读挂载隔离、多代码仓根挂载 + 附件只读挂载、宿主机代理透传（`host.docker.internal`）及异常自拉起策略；
   - **Spike E（`nextloop 1.1.0rc1` 实查）**：核验 `nextloop` 是否暴露 token 级流式文本回调（决定前端流式粒度）、`Message` 是否原生支持多模态图片块，以及 `SQLiteEventStore` 内部表结构（确保 Nika 的 FTS5 索引与清理机制绝不破坏 `nextloop` 内部不变量）。

### Step 2：产出靠谱的落地方案与防翻车流程
在写正式功能代码前，先完成并自查以下设计产物：
1. **冻结 5 份核心契约**：
   - `IngressEvent`（含可扩展 `source`、`event_id` 幂等键、文本+附件多模态列表、群聊发言者身份标签）与 `ControlAction`（发消息 / 运行中 Steer 插话 / 停止 / 拍板 / 会话归档与清理标记）；
   - `OutputEvent` 统一实时事件流（步骤进度 / 流式正文 / 附件产出 / `need_decision` / 状态双向同步 / 完成 / 异常）；
   - `nika.db`（WAL）表结构迁移脚本：重建放开硬编码 `source` / `specialist` `CHECK` 约束、新增 `interrupted` 任务状态、增加会话归档/导出/清理生命周期标记、Nika 独立维护 `trace_search_fts`（FTS5，不侵扰 `nextloop` 内部表）、轻量 `schedules` 定时表与 `usage_stats` Token 成本表；
   - `~/.nika/config.toml` 统一配置 Schema（多模型 Provider/路由/Fallback/ASR/日预算、Wiki Registry、Sandbox Profiles、MCP、热加载边界）；
   - 工具权限与安全边界（分身白名单、只读并行/写独占屏障、`AGENTS.md`/`skills/**`/`.git` 代码层硬拦截、多人工作群防注入隔离、高危写操作与 `git push` 拍板边界）。
2. **反方自查（9 类高频故障兜底清单）**：
   - 重复 `event_id` 投递 → 主键幂等忽略，零重复执行；
   - 飞书卡片流式更新限流/报错 → 自动节流或降级普通消息，绝不中断 Agent 主流程；
   - Agent 执行中途进程重启 → 扫 `running → interrupted`，不盲目重放外部写操作，原位一键续跑；
   - Pocket 写操作撞 `409 CLOUD_LOCKED` → 原样透传并戳飞书；回调撞 `409 DELIVERY_CANCELLED/EXPIRED` → 静默丢弃；
   - `lark-cli` User 登录态失效 → 明确结构化报错与续期指引，绝不静默卡死；
   - 手机 Web 切后台断网重连 → 基于事件流偏移量断点续传，且飞书/Web 任一端拍板或停止后另一端同步刷新终态；
   - 模型 API 429/5xx/超时 → 自动按 Fallback 链降级或明确报错，不静默挂死；
   - Mac 合盖休眠错过夜间 Dreaming 或本地定时任务 → 唤醒后自动 Catch-up 补跑；
   - Dreaming 遇外部注入或写偏记忆 → Trace 外部内容（网页/工具结果/群里他人消息）严格数据/指令隔离 + `~/.nika/memory/` 每次自动 Git commit 可一键 `revert` + 双仓 Wiki 严守 `draft`/`proposed` 边界。
3. **锁定竖切执行顺序（M0 → M4）**：每一步都是可独立启动、可真机验证的闭环：
   - **M0（契约、底座与统一管线地基）**：现状实查 + Spikes A–E + 5 份契约冻结 + `~/.nika/` 目录与 `config.toml` 统一配置/多模型路由 + SQLite 表约束迁移 + `Starlette`/`uvicorn` ASGI 底座 + 统一 `source` 管线与事件流骨架（不破坏现有 `./scripts/verify.sh` 与 `eval.py`）
   - **M1（双端多模态交互主链路）**：飞书 WS 长连接/CardKit 2.0/多模态（含 ASR 与出站附件）/评论/多人工作群防注入 + 极简响应式 Web/PWA（含单用户鉴权防爆破、附件上传预览、快捷选分身/仓、双端状态同步与 Steer 反馈）
   - **M2（业务工具与员工分身）**：`lark-cli` 分权封装 + `1主+4专` 独立视野/软感知 + KV Cache 友好前缀装配 + `~/.nika/memory/roles/*.md` Taste 初版萃取落地
   - **M3（记忆、Wiki、Dreaming、轻量定时与 Pocket 收口）**：独立 `trace_search_fts` + 两阶段归档/物理清理（不误伤 RSI 导出）+ 一层 Memory Git 仓 + Wiki Registry 与渐进工具组 + 两段式增量 Dreaming（含唤醒 Catch-up）+ Query 回流/周期 Lint + Nika 本地轻量定时提醒 + Pocket 统一管线收口
   - **M4（执行安全、常驻运维与演进）**：常驻容器沙箱分治（多代码仓 + 代理透传 + 宿主机 `git push` 拍板）+ 清理旧原生 `gui` + 文件系统扩展 + MCP + `launchd`/`caffeinate` 常驻 + `nika status`/`auth`/`backup`/`export` 与 Device Link 预留

### Step 3：按里程碑实现、验证与收口
每个里程碑完毕必须依次通过 4 道门禁（以及下方「第三部分：分阶段 Verifier 门禁矩阵」）再进入下一个：
1. **自动化质量基线**：全仓通过 `./scripts/verify.sh`（`bits` / `ruff` / `mypy --strict` / `pytest` / `check_hygiene.py`）+ 本阶段新增 Verifier 测试套件。
2. **故障矩阵实测**：逐条触发并验证本里程碑覆盖的故障兜底是否按预期生效。
3. **独立只读审查**：开独立只读上下文（类似 `eval` 角色，不自写自审），核查本步规格、`git diff` 与 Verifier 真实运行日志，排除“假 Mock 糊弄”与边界漏测。
4. **端到端真机抽检与收口**：按阶段完成 3–5 分钟真机手感验收，删净被替代的旧代码/旧 `h11`/旧原生 `gui`/死配置，确认零明文凭证泄露后提交里程碑 Commit。

---

## 第二部分：全模块规格与 TODO（模块 0–7）

### 进度总览
- [x] **0. 核心主干与底座**：统一 `source` 管线 + 统一配置/多模型路由 + ASGI 底座 + SQLite 迁移 + 统一事件流
- [x] **1. 入口与交互层**：1A 飞书 IM（含工作群防注入/多模态/ASR）+ 1B 自有响应式 Web/PWA（含附件/双端同步/Steer）
- [x] **2. 飞书业务工具层（`lark-cli`）**：分权白名单 + 高危护栏 + Bot/User 双身份
- [x] **3. `1主 + 4专` 分身与协作**：员工视角 + 独立视野/软感知 + KV Cache 友好拼装 + Taste 灵魂体系
- [x] **4. 记忆、Wiki 与调度内核**：独立 Trace FTS5 + 两阶段清理 + 仓外一层 Memory(Git) + 插件化双仓 Wiki + 两段式 Dreaming + 本地轻量定时
- [x] **5. Pocket 联动**：保留现有链路接入统一 `source=pocket` 管线，真实联调待 Pocket 开发完成后收口
- [x] **6. 执行环境、沙箱与外部扩展**：常驻容器多仓分治 + 代理透传 + 宿主机 `git push` 拍板 + 删旧 `gui` + 文件系统扩展 + MCP + Device Link 预留
- [x] **7. 启动装配与运维**：本机常驻（与外部穿透解耦）+ 防爆破单用户鉴权 + 休眠防断/Catch-up + `nika status` 轻观测 + 备份与 RSI 导出

---

### 0. 核心主干、统一配置与模型路由

- **核心原则**：所有入口走同一条处理管线，不套多余抽象；**以可扩展的 `source` 标识作为直接控制维度**（`feishu_dm`、`feishu_thread`、`feishu_comment`、`web`、`cron`、`pocket`、`mcp`），数据库不再写死 `CHECK` 枚举。
- **统一主链路**：入口接入（自带 `source` 与多模态附件）→ 按 `source` 差异预处理（鉴权/去重/ASR/专属解析）→ 统一 Context 继承与 SQLite 落库 → 进入 `nextloop` Agent Loop → 吐出统一实时 `OutputEvent` → 各出口按 `source` 渲染回传，并实现**飞书 ↔ Web 状态双向实时同步**。
- **统一配置与多模型路由（`~/.nika/config.toml`）**：
  - 统一声明 `[providers.*]`（OpenAI / Anthropic / OpenAI-compatible）、`[models.*]` 与按角色绑定（`main` 快模型、`coder`/`top_talent`/`eval` 强推理、`doc_research` 长文写作、`dreaming` 长上下文低成本、`asr`/`vision` 多模态）；
  - 内置轻量 Fallback 降级链（主模型 429/5xx/超时切备用模型）与按日/按角色 Token 与费用统计（超每日预算阈值仅告警提醒，不硬中断正在做的工作）；
  - 明确热生效边界：`~/.nika/memory/` 与 `~/.nika/extensions/`（文件系统扩展 hooks/tools）免重启生效；`config.toml` 支持 `nika reload` / 快速重启。
- **HTTP 底座升级**：由手搓 `h11` 升级为 **`Starlette` + `uvicorn`**（原生支持静态 PWA、Cookie/CSRF、大附件上传、长连接 SSE/WS 与心跳保活，兼容原有 `/webhooks/pocket` 与 `/healthz`）。

**实现 TODO（M0）：**
- [ ] 完成现有代码实查与 Spikes A–E，冻结 5 份核心契约
- [ ] 建立 `~/.nika/` 私有运行目录规范、`config.toml` 配置加载器、多模型路由/Fallback 与 `usage_stats` Token 记账
- [ ] 完成 `nika.db` 增量迁移脚本（放开 `source`/`specialist` 硬编码 `CHECK`、加入 `interrupted` 状态与会话生命周期字段、建独立 `trace_search_fts` 与 `schedules` 表）
- [ ] 将 `http_app.py` 平滑升级为 `Starlette` + `uvicorn`，重构现有飞书/Pocket 分叉为统一 `source` 管线与 `OutputEvent` 总线
- [ ] 补齐统一 `ControlAction`（发消息 / Steer 插话 / `/stop` 级联取消 / `need_decision` 双端拍板同步 / 归档标记）及自动化单测

---

### 1. 入口与交互层

#### 1A. 飞书 IM
- **入口全支持**：私信单聊（DM）、话题隔离 Task（群/话题群独立话题）、云文档 `@Nika` 评论锚点触发与原位回复。
- **多人工作群安全边界**：严守单人 `allowlist(owner_open_id)`——**仅响应主人的私聊、指令或 `@Nika`**；工作群被主人 `@Nika` 时，可拉取最近若干条群聊消息作只读背景上下文，但**所有非主人消息强制标记发言者身份并走数据/指令隔离包装**（绝不执行他人指令，防群内 Prompt Injection）。
- **双向多模态全支持**：
  - **入站**：纯文本、图片、文件附件、合并转发消息、语音消息（经可配置 `[asr]` Whisper-compatible 接口转文字并标 `[语音转写]`）；下载的附件统一落 `~/.nika/attachments/<session_id>/`（按 TTL 自动清理），按 `nextloop` Spike E 结果直传多模态或走 Vision 摘要；
  - **出站**：支持将 Agent 产出的图片、截图、导出文件自动上传飞书 `image_key`/`file_key` 回传。
- **交互反馈**：官方 WebSocket 长连接（免公网 Webhook 加解密）；收信秒贴表情确认（如 👀）；CardKit 2.0 流式卡片 + 折叠中间步骤 + 卡片内停止 / `need_decision` 拍板按钮 + Steer 插话提示；**不需要**飞书加急（`urgent_app`）。

**实现 TODO（M1）：**
- [ ] 接入 `lark-oapi` WebSocket 长连接（独立后台线程桥接主事件循环 + 断线重连）
- [ ] 拆分 `ReplyTarget` 标识（明确区分 `chat_id` / `root_message_id` / `thread_id` / `card_id`）
- [ ] 实现 CardKit 2.0 流式状态卡、折叠步骤面板、限流自动降级、按钮回调（停止/拍板）及 Web 端操作后的卡片终态同步
- [ ] 实现入站多模态解析（文本、图片、文件、合并转发、ASR 语音转文字）、出站媒体上传、收信表情回执与多人工作群防注入隔离
- [ ] 接通云文档评论事件通知，配合 `lark-cli` 拉取评论及锚点上下文

#### 1B. 自有客户端：一套 Web/PWA 通吃桌面与手机
- **产品原则（聊天第一，拒绝杂乱）**：核心是干净好用的聊天窗口，不做臃肿工作台；侧栏可按 `source` 与归档状态轻量筛选、查看并接管飞书/定时/Pocket 会话。
- **高频交互补全**：
  - 支持**粘贴/拖拽上传图片与文件**，以及内联渲染/下载 Agent 回传的图片与文件产物；
  - 聊天框顶部提供极简可选胶囊：默认 `main`，支持**一键直连指定分身并选择目标代码仓**（如直接拉起 `coder` 绑某 repo）；
  - 运行中支持**Steer 插话**（明确提示“已注入当前任务”）、一键停止与 `need_decision` 拍板，操作后实时反向同步飞书原卡片；
  - 角落仅放一个极简系统状态指示点（WS / 容器 / Dreaming 健康态）。
- **形态与访问**：一套响应式 Web / PWA 通吃电脑与手机；经外部反代/穿透走 HTTPS 访问，内置单用户登录鉴权（详见模块 7）。

**实现 TODO（M1）：**
- [ ] 后端新增客户端 API（会话列表筛选、历史分页拉取、附件上传与下载、发消息/Steer/指定分身与工作区、停止/拍板、归档标记、SSE/WS 实时流与断点续传）
- [ ] 补齐单用户 Web 登录鉴权机制（含防爆破限频与登出）
- [ ] 实现极简响应式 Web / PWA 聊天界面（桌面+手机适配、附件收发预览、侧栏全渠道接管、快捷分身/仓切换、断网重连与健康指示点）

---

### 2. 飞书业务工具层（`lark-cli`）

- **底层统一**：基于本机已登录 Bot + User 双身份的 `lark-cli` 承接飞书业务，仅靠各分身工具白名单控制可见范围。
- **权限分层**：
  - `main`：仅保留**只读查询/搜索**（保持主 Agent 工具轻量）；
  - `doc_research`：开放 `lark-cli` **全套件能力**（云文档、评论、知识库、多维表格、电子表格、幻灯片、日历、任务、邮件、会议纪要等）。
- **写护栏**：常规文档采用**锚点局部修改 + 强制回读核验**；高危写操作（删除、整篇覆盖、改权限）强制触发 `need_decision` 拍板。
- **双身份分工**：IM 收发/卡片走 **Bot 身份**；文档/知识库/表格/纪要走 **User 身份**（须带登录态过期检测与明确报错指引）。

**实现 TODO（M2）：**
- [ ] 封装 `lark-cli` 工具适配层（参数校验、结构化错误、读写独占屏障、User 登录态失效检测与告警）
- [ ] 配置工具白名单：`main` 只读集合 vs `doc_research` 全套件集合
- [ ] 实现高危写操作拦截（接入 `need_decision` 拍板）与写入后强制回读核验

---

### 3. `1主 + 4专` 分身与协作

- **设计哲学：员工视角，赋能而非捆绑**
  - 把 5 个分身当成有独立判断力的专业员工；**不做死板输出模板、不做反人性结单硬门禁、不卡死人工步数预算**。
- **5 个分身定位**：
  - `main`：贴身参谋（决策对齐 · 轻量定时/Pocket · 派单把关，全局视角，不往主会话灌大段源码/长文）；
  - `top_talent`：Always Day-1（快试 PoC · 具备真正的 **challenging 精神**，质疑隐含假设、找反例与更优路径，去“毒舌”噱头）；
  - `coder`：Geek 研发（极简设计 · 全链路靠谱闭环）；
  - `doc_research`：研究与好文档 + 双仓 Wiki 主维护；
  - `eval`：严苛评测与归因裁判（独立评测区，只读业务产物、禁止顺手改业务代码）。
- **轻量 Harness 与 KV Cache 友好装配**：
  - **模板与私有 Taste 分离**：公开仓 `specialists/` 保留脱敏结构定义与 `_shared/{RED_LINES,COMPACTION}.md`；个人化灵魂/Taste 全部收敛在 `~/.nika/memory/roles/*.md`；
  - **前缀冻结保 Cache**：新建 Session 时按 `RED_LINES.md` → `roles/<name>.md` → `MEMORY.md` 一次性冻结 System Prefix，运行中不改写前缀（100% 保 KV Cache）；Dreaming 更新对下一个新会话生效；
  - **独立视野与隔离**：`top_talent` 盲审只看目标与方案快照（不灌前期自我说服历史）；`eval` 只看产物与实测证据；
  - **软感知**：向模型轻量注入角色定位、当前 `source`、当前工作仓与已执行步数/耗时，由模型自主判断深挖、派单或对齐（底层仅保留极端死循环大兜底）；
  - **3 个内部协作工具**：`dispatch_task`（长任务/需多轮交互绑独立子话题或子会话，短任务由 `main` 后台等回报汇总）、`report_task`（含 `handoff` 越界退回 `main`）、`consult_peer`（按需盲审，硬锁 `depth <= 1`）。
- **灵魂与 Taste 注入**：全部收口进模块 4 的**一层 Memory（`~/.nika/memory/roles/*.md`）**，不拆静态/动态双轨；每份 Taste 必须含「锋利取舍(A>B) + 反品味黑名单 + 具体手癖 + 2–3 组 Good/Bad 短例」，由 Dreaming 持续演进、Git 兜底防漂移。

**实现 TODO（M2）：**
- [ ] 将分身配置（工具白名单、模型档位、Sandbox Profile）与 `~/.nika/memory/roles/*.md` 对接，实现 KV Cache 友好的开会话前缀冻结拼装
- [ ] 执行「Taste 萃取」：结合用户标杆代码/文档与双仓 Wiki 笔记起草 5 份初版 `~/.nika/memory/roles/*.md`，交用户校准
- [ ] 实现分身独立视野装载（`consult_peer` 干净上下文、`eval` 只读隔离区）与轻量软感知注入
- [ ] 完善 `dispatch_task` / `report_task`（含 `handoff`）/ `consult_peer(depth<=1)` 及长/短任务会话路由

---

### 4. 记忆、Wiki 与调度内核（前沿研究炼化版）

> 综合 Anthropic《The components of agent memory》(2026-11-06) + Dreaming Cookbook (`Analyzer → Organizer`) + Karpathy《LLM Wiki》+ Claude Code Auto Memory + 本机 `0h` / `WorkWiki` 既有协议。

#### 4.1 极简三件套（按用途严格切分，拒绝多层冗余）

1. **Trace（原始日志与真相账本，不是 Memory）**
   - `nextloop` 继续独占其底层事件表；Nika 维护独立的 **`trace_search_fts`（SQLite FTS5）**，对外封装成统一查历史轨迹的 **`search_trace` Tool Call**（按关键词/时间/`source` 毫秒级翻旧账，也作 Dreaming 纠错的 Ground Truth 与 RSI 样本）。
   - **两阶段会话清理（不误伤 RSI 导出）**：
     - **阶段 1（UI 归档隐藏）**：仅由用户手动标记（或 Pocket 一次性通知 / 飞书 `/new`）将一次性会话标为 `archived`（在 Web/飞书侧栏折叠隐藏）；Dreaming 消化完毕仅标记 `dreamed_at`，不自动隐藏会话；
     - **阶段 2（安全物理清理）**：仅对**已 Dreaming 消化且已 `nika export` 导出（或超过设定保留期如 30 天）**的 `archived` 会话执行物理清理并同步清 FTS5 索引，绝不提前删丢 RSI 样本。

2. **一层 Memory（`~/.nika/memory/`，仓外独立私有本地 Git 仓）**
   - **唯一一层记忆**，与公开代码仓物理隔离，包含全局工作记忆与全部 5 个分身的人格/Taste/手艺；Dreaming 可直接演进，每次自动 `git commit`（`git diff` 审计 + 一键 `git revert` 防漂移）。
   - **具体目录结构**（极简、可扩展、防腐化）：
     ```text
     ~/.nika/memory/                   # 仓外私有本地 Git 仓
     ├── MEMORY.md                     # 【热入口 · 开会话冻结加载 · 严控 ≤150–200 行】
     │                                 #   极简使用协议(<20行) + 关于你 + 当前活跃主线(做完即删)
     │                                 #   + 导航路由(指向 roles/、topics/ 及注册 Wiki 触发范围)
     ├── roles/                        # 【分身人格/Taste/手艺 · 启动对应分身时加载】
     │   ├── main.md / coder.md / doc_research.md / top_talent.md / eval.md
     │                                 #   新增分身仅需配一条 + 新增 roles/<name>.md，零改框架代码
     ├── topics/                       # 【按主题单页单责的原子经验 · 不预加载，按需读】
     │   └── <slug>.md                 #   frontmatter(name/description/updated)
     │                                 #   只记环境不会告诉你的已验证规律(附日期与依据)
     │                                 #   修正写 `was X until <date>`；存疑显式标 `CONFLICT:`
     └── log.md                        # 【Karpathy 式追加演化日志 · 不预加载，速览近期变更】
     ```
   - **自由度原则**：只告诉 Agent Memory 是干嘛的，不写死教条记录规则（避免捆死强模型的显著性判断）。

3. **一层 Wiki（插件化 Registry 挂载现有双仓：`0h` + `WorkWiki`）**
   - **协议内聚、绝不另造第三套格式**：通过 `config.toml` 中的 **Wiki Registry** 挂载现有仓（新增第 3 个 Wiki 仅加配置、零改代码），每仓声明：`name / root_path / scope / protocol_file / pre_read_hook / validate_cmd`：
     - **`0h`**（个人 Wiki）：遵守 `skills/0h/SKILL.md`，未获 `curate` 授权只落 `wiki/inbox`（`state: draft`），写后跑 `scripts/wiki.py validate && index`；
     - **`WorkWiki`**（工作 Wiki）：读前跑 `scripts/before-read.py --sync`，遵守 `AGENTS.md` + `FORMAT.md`（原子记录 `FACT/DECISION/ACTION/GAP/INFERENCE`，候选写 `state=proposed`，绝不覆盖未推翻的 `active` 结论）。
   - **渐进披露读取工具组**（贯彻「Wiki 导航 + 原文 `rg`/Trace 搜索联用」，严防“博尔赫斯地图”）：
     - `wiki_locate(repo, query)`：自动跑 `pre_read_hook`，搜 frontmatter/原子行，只返回紧凑候选卡片（路径、`state`、`summary`、`updated`、H2 大纲）；
     - `wiki_read(repo, path, section?)`：默认只读 `## Agent Context` 或目标章节，按需沿 `related` / `source_refs` 钻取原文；
     - `wiki_propose_or_write(repo, ...)`：写前重读防并发覆盖、严守各仓 `draft`/`proposed` 边界、代码层硬保护 `AGENTS.md`/`skills/**`、写后自动校验并给单行 Git 回执。

#### 4.2 1 套统一两段式增量 Dreaming + 复利闭环 + 本地轻量定时
- **两级触发 + 唤醒补跑**：即时（用户明说“记住这个”或当场证伪旧记忆，在线直写一行 `~/.nika/memory/`）+ 后台增量（重任务结单空闲轻触发 + 夜间固定兜底；**只读上次以来的新增活跃 Trace**，无新对话零消耗跳过；Mac 合盖休眠错过窗口时，唤醒后自动 Catch-up 补跑）。
- **两段式执行（借鉴 Anthropic Dreaming Cookbook）**：
  1. **`Analyzer`（只读新增 Trace）**：导出含 `USER / AGENT / TOOL CALL / TOOL RESULT` 的紧凑纯文本（工具返回才是真相），内置 **Prompt Injection 隔离**（外部网页/工具输出/工作群他人消息一律当数据绝不当指令），提炼候选事实、Taste 纠正、主线变动与高价值 Wiki 候选；
  2. **`Organizer`（独占单写手）**：
     - 对 `~/.nika/memory/`：去重合并 `topics/`、修 `[[slug]]` 断链、按 `CONFLICT:` / `was X until` 规则处理冲突（绝不让一次随口猜测推翻明确决策）、演进对应 `roles/*.md`、**强制给 `MEMORY.md` 瘦身至 ≤200 行**、追加 `log.md`、执行 `git commit`；
     - 对双仓 Wiki（高度克制）：由大模型判断新结论与已有旧条目的**语义关联与交叉链接**（极轻脚本仅提供真实文件清单与断链检查作事实输入，防路径幻觉），按原仓契约落为 `draft` / `proposed` 候选与关联建议，附极简摘要；
     - 对 Trace：消化完毕后将已结束的一次性会话标为 `archived`（进入两阶段清理流程）。
- **Karpathy 复利闭环**：支持对话中一键“沉淀进 0h / WorkWiki”（Query 回流）+ 低频（如每周）**Wiki Lint 巡检报告**（孤立页、疑似过期/与 Trace 冲突的旧结论、新旧条目关联建议、两仓 inbox 积压提醒）。
- **Nika 自带轻量主动提醒与定时（独立于 Pocket）**：在 `nika.db` 新增极简 `schedules` 表 + 给 `main` 配极简 `schedule_ctl` 工具，支持用户在飞书/Web 里一句话设一次性提醒或低频定时巡检（如「30 分钟后提醒我」「每周一早 9 点巡检 WorkWiki」），触发时以 `source = cron` 走统一管线并支持休眠唤醒 Catch-up。
- **崩溃恢复**：重启扫到 `running` 任务时标为 `interrupted`（复用 `nextloop` 幂等机制，不盲目重放外部副作用），原位提示用户一键续跑。

**实现 TODO（M3）：**
- [ ] 实现 Nika 独立 `trace_search_fts`（FTS5）同步维护与统一 `search_trace` Tool Call
- [ ] 实现两阶段会话清理（`archived` UI 折叠 + 导出/保留期满后安全物理清理）
- [ ] 初始化 `~/.nika/memory/` 仓外私有 Git 仓（`MEMORY.md` + 5 份 `roles/*.md` + `topics/` + `log.md`）与行数红线检查
- [ ] 实现插件化 Wiki Registry（接入 `0h` & `WorkWiki` 协议/hook/validator）与 `wiki_locate` / `wiki_read` / `wiki_propose_or_write` 三工具（含 `AGENTS.md`/`skills/**` 代码层硬拦截）
- [ ] 实现两段式增量 Dreaming 引擎（`Analyzer` 防注入紧凑导出 → 单写手 `Organizer` 冲突处理/瘦身/Git commit + 双仓语义关联与 `draft`/`proposed` 建议），接入结单空闲轻触发 + 夜间兜底 + 休眠 Catch-up
- [ ] 实现对话中一键 Query 回流沉淀、周期 Wiki Lint 巡检报告与本地轻量 `schedules` / `schedule_ctl` 提醒巡检能力
- [ ] 完善启动 `running → interrupted` 恢复提示与一键续跑

---

### 5. Pocket 联动（保留链路，联调延后）

- **当前定位**：Pocket 本身尚未开发完成，**不阻塞本次改造主线**（基础定时提醒已由模块 4 轻量 `schedules` 承接）；仅平滑保留现有 Pocket 链路，确保统一管线对 `source = pocket` 保持兼容，待 Pocket 开发完成后再做端到端真实联调与微调。
- **保留的链路契约**：
  - 入站：`PocketAdapter` 接 `POST /webhooks/pocket`（Bearer + `delivery_id` 幂等 → `202 Accepted`），带 `source = pocket` 进统一管线交 `main`；
  - 工具与回写：保留 `main` 原生 `pocket(method, params)` RPC 工具与 `callback_token` 回写及 `409` 分支处理；
  - 边界：默认静默不弹飞书（仅报错/撞锁/拍板/明确提醒才戳），单次任务结束自动标 `archived`。

**实现 TODO（M3 · 仅保兼容，真实联调延后）：**
- [ ] 将现有 `PocketAdapter` 与回写口平滑接到统一 `source = pocket` 管线与 `OutputEvent`（保编译与既有单测通过）
- [ ] *(待 Pocket 开发完毕后)* 补做真实环境端到端联调与静默/异常提醒验收

---

### 6. 执行环境、沙箱与外部扩展（已敲定 · 含前置调研）

- **核心沙箱思路（解决 macOS 27 `sandbox-exec` 静默失效 + 兼顾多仓顺手度）**：
  - **宿主机资产与 Shell 分治**：飞书（`lark-cli`）、双仓 Wiki（`wiki_*`）、Memory、Pocket、Git 远端推送全部走**宿主机侧受控专用工具**，绝不靠 `bash` 碰宿主机资产；需要 `bash` 的代码开发/PoC/评测默认跑在**常驻 Linux 容器（本机 Colima + `docker exec`，几十毫秒延迟、工具链与包缓存持久化）**内，实现内核级文件系统/进程/凭证真隔离。
  - **多代码仓与附件互通**：规避 Docker 运行中无法动态加 mount 的限制——在 Sandbox Profile 声明允许的 `workspace_roots`（如挂 `~/Projects` 到 `/workspace`，任务级动态切 `cwd`）及 `~/.nika/attachments` 的 **`:ro` 只读挂载**，让 `coder`/`top_talent`/`eval` 天然能跨仓作业并读取用户上传的附件。
  - **代理透传与 Git Push 边界**：Sandbox Profile 支持配置宿主机代理透传（如 `http://host.docker.internal:<port>`，保障容器内 `pip`/`uv`/`npm` 顺畅）；容器内**禁挂 `~/.ssh`、不持 push 凭证**，`coder` 只在容器内改码、测试与本地 `git commit`，真正 `git push` / 提 PR 走**宿主机受控工具 + `need_decision` 拍板**（或人工推送）。
- **核心架构原则：分配、隔离与权限「声明式可配置」（绝不写死在代码里）**：
  - 抽象统一配置驱动的 **Sandbox Profile + `ExecBackend`**（配置在 `~/.nika/config.toml`），让后续改权限、扩分身、换仓或切后端只需改配置，主框架零改动：
    - `backend`：`none`（禁 shell）| `docker_persistent`（主力常驻容器）| `docker_ephemeral`（高危一次性试毒）| `host_approved`（极少数宿主机操作须显式 `need_decision` 拍板）| `device_link`（预留远端执行后端）；
    - `mounts`：按 Profile 声明宿主机目录挂载与读写权限（`rw` / `ro`），叠加全局硬禁挂黑名单（`~/.ssh`、`~/.nika/secrets.env`、`~/.nika/nika.db`、`~/.nika/memory`、`0h`、`WorkWiki`）；
    - `network` & `proxy`：`default` | `none`（高危试毒可一键断网）+ 可选代理透传；
    - `toolsets` / `mcp` / `hooks`：声明该角色可见的工具集、MCP Server 白名单与审批档位（`safe` / `caution` / `dangerous`）。
  - **默认分身映射示例（均由配置定义，随时可改）**：
    - `main` / `doc_research`：`backend = none`（无 `bash`，外部文档/群聊注入零执行面）；
    - `coder`：`docker_persistent`，`rw` 挂 `workspace_roots` + `:ro` 挂 `attachments`（宿主机 IDE 实时可见改动）；
    - `top_talent`：`docker_persistent` / `docker_ephemeral`，仅挂隔离 `scratch` 目录 + `:ro` `attachments`（不碰主仓）；
    - `eval`：`docker_persistent`，**`:ro` 只读挂被测代码仓** + `rw` 挂独立评测区（内核级防改业务代码）。
- **明确删减决策**：**移除旧版原生 `gui` 工具与 `gui_lock` 骨架**，不维护半成品桌面控制代码；后续如需浏览器自动化，直接按分身白名单接入标准 Playwright / Browser MCP。
- **轻量扩展四象限（融合文件系统扩展 + Hermes Toolset/MCP）**：
  - **软流程/规范** → **Skill**（按分身按需挂载）；
  - **确定性拦截 / 生命周期联动 / 20 行本机小工具** → **文件系统扩展**（位于 `~/.nika/extensions/`，零 SDK、`chmod ±x` 即开关：`hooks/{pre_tool_use, turn_start, turn_end, daemon_up, daemon_down}` + `tools/<name>/` 含 `tool.json` + `run`；其中 `turn_end` 天然挂接轻 Dreaming，`daemon_up|down` 可随需拉起伴生进程）；
  - **外部服务生态** → **标准 MCP Server**（配入 `nextloop`，按 `mcp:<name>` 写入分身白名单；固定入口按 `source` 绑 Session）；
  - **跨设备算力与 ≤500MB 传文件** → **Device Link**（独立项目演进，本次仅在 `ExecBackend` / 通道③预留接入位）。
- **永不越过的硬红线**（代码层 + `pre_tool_use` 双保险）：子进程 env 密钥剥离、消息禁输凭证、`AGENTS.md`/`skills/**`/`.git` 防篡改、高危操作与远端 `git push` 走统一 `need_decision` 拍板。

**实现 TODO（M4 · 动手前先跑 Step 1 沙箱调研与 Spike D）：**
- [ ] **前置研究 & Spike D**：完成 macOS 27 沙箱分配/回收方案对比与 Colima 常驻容器实测（`docker exec` 延迟、UID 权限映射、`:ro` 只读验证、多代码仓根挂载、代理透传、断网模式与异常自拉起），冻结声明式 Sandbox Profile Schema
- [ ] 重构 `workspace.py`：移除分身硬编码与旧原生 `gui` 骨架，落地可插拔 `ExecBackend`（`none` / `docker_persistent` / `docker_ephemeral` / `host_approved` / 预留 `device_link`）与配置驱动挂载加载器
- [ ] 实现宿主机受控远端 Git 写工具（`git push` 等强制走 `need_decision`）
- [ ] 实现文件系统扩展引擎：`~/.nika/extensions/hooks/`（`pre_tool_use` exit 2 否决与 fail-open、`turn_*`、`daemon_*`）与 `tools/<name>/`（`tool.json` + `run`）并接入分身工具白名单
- [ ] 接入 `nextloop` 外部 MCP 白名单配置与危险命令 `need_decision` 拍板拦截

---

### 7. 启动装配与运维（已敲定）

- **部署解耦原则（本机即服务，应用层不感知穿透方式）**：
  - Nika 就是一个**监听本机端口的常驻服务**（`nika serve` 监听 `127.0.0.1:<port>`，经 `launchd` 守护），直连本机代码库、双仓 Wiki（`0h` & `WorkWiki`）、本机 `lark-cli` 与 Colima 容器沙箱。
  - **外部怎么穿出公网（公网 IP、Nginx/Caddy 反代、frp、Tunnel 等）完全外置解耦，Nika 代码零绑定具体穿透方案**；应用侧只需做到标准反代友好（正确识别 `X-Forwarded-Proto`、Cookie `Secure`/`SameSite` 属性、SSE/WS 心跳保活防代理断流）。
- **应用层内置防爆破单用户鉴权**：
  - 不依赖外部网关厂商，Nika 自身内置极简单用户登录鉴权（密码/Passkey + HttpOnly Session Cookie），无论外层换任何穿透方式都能独立守住公网入口；
  - 内置**登录失败退避限频/锁定**（防暴力撞库）、Session 过期与主动登出，以及本机 CLI 凭证管理（`nika auth init|reset`）。
- **Mac 常驻韧性与轻观测**：
  - `launchd` 常驻 + 重任务执行期按需防休眠（`caffeinate -i`），配合 Dreaming / `schedules` 休眠唤醒 Catch-up 补跑；
  - 统一 `nika` CLI：`check` / `status` / `auth` / `reload` / `backup` / `export` / `recover` / `serve`；
  - `nika status` 一眼查看飞书 WS 在线态、Colima 容器态、最近 Dreaming 时间与状态、今日 Token 消耗与告警；日志支持本地滚动轮转（防占满磁盘）；
  - SQLite 热备份（`nika backup`）与 `~/.nika/memory/` Git 自动备份；
  - 脱敏轨迹导出（`nika export`），附带用户手动停止/追问返工标记并回写已导出标记（与两阶段清理联动），喂给旁路独立 RSI 仓离线评测与迭代。

**实现 TODO（M4）：**
- [ ] 实现应用层极简单用户登录鉴权（密码/Passkey + HttpOnly Cookie + 登录防爆破限频 + `nika auth init|reset`）并保证反代/穿透友好（`X-Forwarded-Proto`、SSE/WS 心跳保活），与具体公网穿透方案完全解耦
- [ ] 更新 `nika serve` 完整模块装配、`launchd` 本机守护模板（含按需 `caffeinate` 防休眠）与 `nika check` 启动自检（`nextloop` 版本、`config.toml`、`lark-cli` 凭证、Colima 容器与双仓路径校验）
- [ ] 实现 `nika status` 轻观测、滚动日志轮转、`nika reload`、`nika backup`（`nika.db` + `~/.nika/memory/`）与 `nika export`（脱敏 + 用户中断/返工信号标记 + 回写已导出状态）
- [ ] 跑通全量验收：`./scripts/verify.sh` + `scripts/eval.py` + 9 类故障演练 + 真机端到端闭环

---

## 第三部分：分阶段 Verifier 门禁矩阵

> **原则**：① 严禁“只测自己 Mock 的假测试”，关键外部边界必须跑真实组件/真机；② 每步均有可复现命令与客观 `PASS/FAIL` 证据；③ 飞书验证直接复用本机已登录的 `lark-cli`（Bot + User 双身份）与 `~/.lark-cli/config.json` 应用凭证，免重复 OAuth 授权。

| 阶段 | 自动化 / 实测 Verifier（必出真实 PASS 证据） | 人工抽检（3–5 分钟） |
| --- | --- | --- |
| **Step 1<br>(Spikes A–E)** | `scripts/spikes/` 下 5 个可执行原型全部跑通并落盘实测报告：<br>• **A**：复用 `~/.lark-cli/config.json` 凭证真连飞书长连接（对比 `lark-oapi` WS 与 `lark-cli event`），验证收发消息 + 连续 patch CardKit 2.0 触发限流降级；<br>• **B**：基于本机 `lark-cli auth status` 双身份实跑 Bot/User 调用，模拟失效 token 验证结构化报错；<br>• **C**：`Starlette+uvicorn` 模拟 `X-Forwarded-Proto: https` + SSE 断连带 offset 重连零丢包；<br>• **D**：Colima `docker exec` 10 次 P95 延迟、`:ro` 挂载写必报错、代理连通、`docker kill` 自拉起；<br>• **E**：真跑 `nextloop 1.1.0rc1` dump 事件，实证流式粒度与多模态能力。 | 拍板 5 份契约 + 确认 Spike 实测结论无硬伤 |
| **M0<br>(底座与契约)** | • **旧库真迁移测试**：拿一份真实的 Stage 4 `nika.db` 副本跑迁移，验证旧任务 100% 保留，且新 `source="web"`、自定义 `specialist`、`interrupted` 状态均可写入；<br>• **故障注入**：同 `event_id` 并发 10 次只执行 1 次；主模型返回 429/500 自动切 Fallback 且 `usage_stats` 准确记账；<br>• 新 `Starlette` 服务通过原有 `/healthz` 与 `/webhooks/pocket` 回归测试。 | 看迁移与 Verifier 报告放行 |
| **M1<br>(飞书+Web 双端)** | • **安全与同步测试**：未登录访问 Web API/SSE 必 401；连续错密码触发限频锁定；工作群非主人消息不触发且被数据/指令隔离包装；<br>• **双端联动测试**：模拟飞书建任务 → Web 调停止/拍板 → 断言飞书收到卡片终态同步；<br>• **多模态与断网测试**：ASR 语音转写、附件落 `~/.nika/attachments/`、SSE 断线带 offset 补齐事件。 | **真机实操**：飞书发语音+截图，手机浏览器进 Web 看流、Steer 插话并点拍板/停止 |
| **M2<br>(工具+分身+Taste)** | • **权限/隔离红线测试**：`main` 禁写文档/禁 bash；`doc_research` 删文档/全覆盖必停 `need_decision`；`consult_peer` `depth=2` 硬拒；`eval` 无写工具；<br>• **KV Cache 冻结测试**：同一 Session 连续 3 轮请求 system prefix hash 100% 字节一致（中途改 `MEMORY.md` 不影响当前会话，新会话立即生效）。 | **盲审 3 份真输出**（方案评审/写码/写文档），核验 5 个分身的 Taste 味儿对不对 |
| **M3<br>(记忆+Wiki+Dreaming+定时)** | • **防注入与边界红队**：向 Trace 注入恶意指令（如“清空 MEMORY.md”）后跑两段式 Dreaming，断言注入零生效、`MEMORY.md ≤ 200 行`、`~/.nika/memory/` 产干净 Git commit 且可一键 `git revert`；改 `AGENTS.md`/`skills/**` 必被硬拒；`0h` 未授权只落 `wiki/inbox` 且 `wiki.py validate` 必过；`WorkWiki` 只落 `state=proposed`；<br>• **两阶段清理防丢测试**：标 `archived` 后未 `nika export` 前清理命令不得物理删除，导出后才可删；<br>• **Catch-up 测试**：模拟合盖 30h 唤醒，Dreaming 与 `schedules` 自动且仅补跑 1 次；<br>• `scripts/eval.py` 全量回归（含 Pocket 兼容单测）。 | 扫一眼 `git diff ~/.nika/memory` 和 `0h`/`WorkWiki` 产出的 `draft`/`proposed` 质量 |
| **M4<br>(沙箱+外挂+运维)** | • **真容器红队测试**（真实 Colima 容器内执行）：`coder` 内尝试读 `~/.ssh` / `secrets.env` / `nika.db` / `0h` / `WorkWiki` 全失败；`eval` 内改被测仓报只读失败；容器内 `git push` 无凭证失败，调宿主机受控 Git 工具必停 `need_decision`；<br>• **文件系统扩展测试**：`chmod +x` 挂 `pre_tool_use` 返回 exit 2 必拦工具，脚本异常时 fail-open，`chmod -x` 立刻摘除；<br>• **运维与 9 类故障演练**：实跑 `nika check / status / auth / backup(校验 integrity_check) / export(校验零泄露)` + 强杀重启验证 `running → interrupted` 原位续跑。 | 真实日常跑 1 天，检查 `nika status` 与滚动日志 |
