# Nika v2 前置实查与 Spikes A–E 实测报告

> **后续变更（2026-11-30）**：Spike D 的 Colima/Docker 选型已不再用于当前实现；相关沙箱后端已删除，当前统一使用宿主裸 `bash`。本报告仅保留为历史研究证据。

> **基线**：`12bitsD/nika@4188206`（Stage 0–4 全绿）+ `nextloop==1.1.0rc1`（`EVENT_SCHEMA_VERSION = "1.1"`）。
> **可复现脚本**：见 `scripts/spikes/spike_{a..e}_*.py`（使用 `.venv/bin/python` 执行）。

---

## 一、现有代码与环境实查结论

### 1. 直接复用的稳固基线
- **确定性调度内核**：`src/nika/scheduler.py`、`src/nika/orchestration.py`、`src/nika/tools.py`（`NikaToolRuntime` / `ScopedToolRuntime` 单入口 Schema 校验 + 动态 `SpecRefiner` + `depth=1` 盲审硬锁 + 原子 `handoff`）。
- **路径与凭证红线**：`src/nika/workspace.py` 的 `resolve_read_path` / `resolve_write_path`（symlink、traversal、`AGENTS.md`/`skills/**`/`.git` 防护）与环境变量密钥剥离。
- **质量门禁**：`scripts/verify.sh`（`bits` / `ruff` / `mypy --strict` / `pytest` / `check_hygiene.py`）。

### 2. 必须替换或重构的真痛点
- **SQLite 硬编码约束**：`src/nika/db.py` 把 `ingress_events.source`（仅 `feishu`/`pocket`）、`tasks.specialist`（写死 5 个枚举）、`tasks.status`（缺少 `interrupted`）锁死在 DDL `CHECK` 中，阻碍零改代码扩展入口与分身。
- **手搓 `h11` 服务端**：`src/nika/http_app.py` 仅支持 `Connection: close`、1 MiB 请求体上限与 15s 超时，无法支撑 Web/PWA 静态资源、大附件上传与多路长连接 SSE/WS。
- **流式能力被截断**：`nextloop 1.1.0rc1` 原生支持 token 级 `PreviewKind.DELTA`，但现有 `PreviewProgressBridge` 丢弃了所有 `DELTA` 事件，只转了 `step > 1` 的 `ATTEMPT_STARTED`。
- **模型配置耦合在评测模块**：`src/nika/cli.py` 仍复用 `eval/runner.py` 的单一 `NIKA_EVAL_*` 配置，缺少多 Provider 路由、Fallback 与用量统计。
- **双仓 Wiki 工具过浅**：`src/nika/wiki.py` 未接入 `0h` 的 `scripts/wiki.py validate && index` 与 `draft` 边界，也未接入 `WorkWiki` 的 `scripts/before-read.py --sync` 与 `state=proposed` 边界。

---

## 二、Spikes A–E 实测结果

### Spike A：飞书长连接（`lark-oapi` vs `lark-cli event`）与 CardKit 2.0
- **脚本**：`scripts/spikes/spike_a_feishu_ws.py`
- **实测事实**：
  1. **本机凭证零重授权复用**：`~/.lark-cli/config.json` 已包含当前应用的 `appId`、`appSecret` 与用户列表，可直接复用，无需重新申请或扫码 OAuth。
  2. **`lark-cli event consume` 对比 `lark-oapi` WS**：
     - `lark-cli event consume im.message.receive_v1 --as bot` 实测 **4.67s 内完成握手并输出 `[event] ready`**，证明当前飞书应用的 IM 长连接订阅已生效；
     - `lark-cli event consume card.action.trigger --as bot` 返回 `failed_precondition`：当前飞书开放平台后台尚未勾选 `card.action.trigger` 回调订阅（`lark-cli` 给出了控制台直达勾选链接，M1 实测卡片按钮前需在飞书后台勾选发布）；
     - `lark-cli event list` 共 25 个事件，**不含云文档评论事件**，且每个 EventKey 需起独立子进程；
     - 已安装 `lark-oapi 1.9.0` 具备原生 **`lark.api.cardkit`（CardKit 2.0）** 与单连接 WS SDK，独立线程通过 `asyncio.run_coroutine_threadsafe` 桥接主事件循环实测通过。
  3. **踩坑记录（两处必须写入 M1 实现）**：
     - `lark_oapi.ws.client` 在模块 import 时绑定全局 `loop`，放到独立后台线程启动前必须显式重绑 `ws_mod.loop = ws_loop`；
     - `lark_oapi` 内部用 `requests.post` 拉取 WS endpoint，若宿主机启用了带自签 CA 的本地 HTTPS 代理，必须正确配置 `REQUESTS_CA_BUNDLE` / `SSL_CERT_FILE`（或对飞书域名配置直连 `no_proxy`）。
  4. **卡片限流降级**：节流 + 撞限流降级普通消息状态机实测通过，不中断 Agent 主流程。
- **架构决策**：入站实时事件与 CardKit 2.0 流式卡片走 **`lark-oapi` 单 WS 连接 + SDK**（复用 `~/.lark-cli/config.json` 凭证）；业务能力走 **`lark-cli`**（复用本机 Bot + User 双身份）。

### Spike B：`lark-cli` Bot + User 双身份保活与失效特征
- **脚本**：`scripts/spikes/spike_b_lark_cli_auth.py`
- **实测事实**：
  - `lark-cli auth status` 通过：`tokenType = DPoP`，`dpopKeyProvider = macos-keychain`，Bot 与 User 双身份均为 `ready` / `valid`，`offline_access` 已授予，覆盖 IM、反应、云文档读写、评论、知识库、多维表格、电子表格、幻灯片、纪要、任务、邮件全 13 组 scope。
  - **真实只读 API 实测**：
    - `lark-cli api GET /open-apis/bot/v3/info --as bot` → `ok: true`；
    - `lark-cli api GET /open-apis/authen/v1/user_info --as user` → `ok: true`；
    - 关键契约事实：`lark-cli api` 统一把飞书响应归一化为 `{"ok": true, "identity": "...", "data": ...}`，而非原始 `{"code": 0}`。
  - **失效报错特征（隔离临时 `HOME` 实测）**：
    - 退出码均为 **`3`**，stdout 输出结构化 JSON：
      - 未初始化：`error.type = "config"`, `error.subtype = "not_configured"`；
      - User Token 缺失/过期：`error.type = "authentication"`, `error.subtype = "token_missing"`（附带 `hint` 续期命令）。
- **架构决策**：M2 `lark-cli` 包装器直接解析 `returncode == 3` 及 `error.type == "authentication"`，结构化透传续期指引并告警，绝不静默卡死。

### Spike C：`Starlette` + `uvicorn` 反代鉴权、SSE 断点续传与大附件上传
- **脚本**：`scripts/spikes/spike_c_asgi_sse.py`（`starlette 0.52.1` + `uvicorn 0.54.0` + `python-multipart 0.0.34`）
- **实测事实（全部 PASS）**：
  - 未登录访问 `/api/stream` → `401`；
  - 同 IP 连续 3 次错密码返回 `401`，第 4 次触发限频锁定 → `429`；
  - 带 `X-Forwarded-Proto: https` 登录后，Cookie 自动带 `HttpOnly; Secure; SameSite=lax`；
  - SSE 收到 `seq 1..3` 后主动断连，服务端继续产出 `seq 4..6`，客户端带 `Last-Event-ID: 3` 重连后精准补齐 `[4, 5, 6]`，**零丢包、零重复**；
  - 1.5 MiB 二进制上传成功（彻底消除旧 `h11` 的 1 MiB 限制）。

### Spike D：本机 Colima 常驻容器沙箱实测与 macOS 27 选型
- **脚本**：`scripts/spikes/spike_d_colima_sandbox.py`
- **宿主机环境**：Colima 已运行（`macOS Virtualization.Framework`，`aarch64`，`docker 29.5.2`，`mountType: virtiofs`）；Apple `container` CLI 与 OrbStack 本机未安装。
- **实测数据（基于本地已缓存镜像 `python:3.11-slim-bookworm`，全部 PASS）**：
  - **`docker exec` 延迟（10 次）**：中位数 **31.1 ms**，P95 **36.5 ms**（最小 26.4 ms，最大 40.7 ms）；
  - **多代码仓切换**：挂载 `workspace_roots` 到 `/workspace:rw`，通过 `docker exec -w /workspace/<repo>` 动态切仓成功；
  - **宿主机文件权限与 UID 映射**：容器内写出的文件宿主机即时可见且可直接编辑（`virtiofs` 映射无权限冲突）；
  - **`:ro` 只读隔离**：`/attachments:ro` 可读，写入触发 `Read-only file system` 硬失败；
  - **未挂载资产隔离**：宿主机未挂载密钥目录与 `~/.ssh` 在容器内完全不可见；
  - **代理与断网**：容器内 `host.docker.internal` 解析为 `192.168.5.2`（可透传宿主机代理）；临时容器 `--network=none` 外联立即失败；
  - **崩溃自愈**：`docker kill` 强杀后检测失效并自动重建拉起，重建后 `docker exec` 立即恢复。
- **踩坑记录（关键约束）**：
  - **Colima `virtiofs` 默认仅将 `$HOME`（`~/`）透传进虚拟机，不挂 `/var/folders` 或 `/tmp`**。首次用系统临时目录实测挂载为空目录，迁至 `~/.nika/` 下立即通过。
  - **硬规则**：所有要挂载进容器的宿主机目录（`workspace_roots`、scratch、`~/.nika/attachments`）必须位于 `$HOME` 之下，`nika check` 需强制校验。
- **沙箱方案定型**：主力采用 **Colima 常驻容器（`docker_persistent`）+ 声明式 Sandbox Profile**（按角色配置 `backend` / `mounts` / `network` / `proxy`），高危试毒走 `docker_ephemeral` + `network=none`，`main`/`doc_research` 走 `none`（零 shell 执行面），`device_link` 保留在 `ExecBackend` 协议位。

### Spike E：`nextloop 1.1.0rc1` 能力与 SQLite 共存核验
- **脚本**：`scripts/spikes/spike_e_nextloop_probe.py`
- **实测事实（全部 PASS）**：
  1. **Token 级流式输出原生可用**：`OpenAIProvider` 与 `AnthropicProvider` 均实现 `complete_with_preview(...)`，实时向 `PreviewSink` 推送 `PreviewKind.DELTA`（`{"channel": "content" | "tool_call" | "refusal", "delta": ...}`）。Nika 只需升级 `PreviewProgressBridge` 消费 `DELTA` 即可驱动 CardKit 2.0 与 Web 实时打字机，无需修改 `nextloop`。
  2. **原生审批暂停可用**：`ToolSpec.approval = ApprovalPolicy(...)` 原生将 Turn 暂停为 `TurnStatus.APPROVAL_PENDING`，可直接与 Nika 的 `need_decision` 拍板机制衔接。
  3. **多模态边界**：`nextloop.Message.content` 严格为 `str`，`OpenAIProvider._message` 直接序列化纯文本。因此 Nika 在自己的 `RoutingModelProvider` 外层（实现 `ModelProvider` + `complete_with_preview`）统一承担：**多模型路由、Fallback、Token 记账，以及在发送请求前将用户消息中的图片附件标记展开为 Provider 原生多模态块（不支持视觉的模型自动降级为 Vision 摘要）**——零改动 `nextloop` 且 100% 保持 `SQLiteEventStore` 文本不变量。
  4. **SQLite 权限与清理共存**：`SQLiteEventStore` 建表为 `session_events` / `session_writers`（按需建 `session_leases` / `session_tombstones`），原生提供 `await store.delete_session(session_id)`（含 `PRAGMA secure_delete=ON` 与 tombstone，删后再写抛 `SessionDeletedError`）。Nika 维护独立的 `trace_search_fts`（FTS5）表与之共存实测无冲突；物理清理严格调用 `store.delete_session()`，绝不直接 `DELETE` `nextloop` 内部表。
  5. **MCP 原生支持**：`nextloop.ToolConfig(driver="mcp", command=...)` 已就绪，可在 M4 直接按分身白名单装配。

---

## 三、唯一需要用户配合确认的外部项

1. **飞书开放平台控制台勾选回调**：目前 `im.message.receive_v1` 已订阅且长连接已通，但 `card.action.trigger`（交互卡片按钮回调）尚未在控制台启用；若使用云文档评论触发，也需确认对应评论事件已订阅。在进入 M1 飞书真机验收前勾选发布即可，**本机无需重新扫码授权**。
