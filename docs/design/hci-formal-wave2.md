# HCI 形式化迭代 · Wave 2：N5 全局概览与通知分级 + N6 连接与 URL 方位 + N7 触屏示能与防误触

> 基线：`feat/hci-formal-wave1` @ `7ac63e2`（分支 `feat/hci-formal-wave2`，工作树 `/Users/user/.nika/worktrees/hci-wave2`）。
> 方法：沿用「零依赖纯 ES Module FSM，生产 UI、BFS 证明与真实 Chromium CDP 探针共用同一份代码」模式；先写失败回归测试（Red）再实现（Green）。
> 证明脚本：`tests/test_web_formal_fsm_wave4.py`（Node BFS）+ `tests/test_web_hci_cdp_wave4.py`（真实无头 Chromium CDP，390×844 触屏 + 1440×900 桌面）。

---

## 1. 模型总览与 BFS / CDP 收敛统计

| 节点 | 生产纯模块 | BFS 状态数 $|S|$ | BFS 转移数 $|\delta|$ | 不变量 | 违反数 | 变异体反例 |
|---|---|---:|---:|---|---:|---|
| N5 全局概览、视角过滤、状态文案、分级通知 | `orchestration_state.js` | 9,000 | 117,000 | INV-N5-1～5（进度守恒、跨视角看板、直白中文标签、受阻/待拍板强提醒、同卡 done 聚合） | 0 | 4 个变异体全部捕获 |
| N6 连接徽标、URL 方位一致性 | `connection_state.js` | 112 | 1,568 | INV-N6-1～4（移动端 >2s 断线可见、中文运行态与无裸 JSON、`#hash`/`?thread=` 落点一致、缺失会话显式提示） | 0 | 3 个变异体全部捕获 |
| N7 触屏示能与防误触 | `orchestration_state.js`（`stepTouchPicker`）+ CSS/DOM | 4（状态机）+ CDP 几何探针 | 12 | INV-N7-1～5（隐形热区=0、热区≥44px、停止间距≥12px、对比度≥4.5:1、未激活分身≤2 次点击） | 0 | 隐藏「＋」入口后不可达 |
| **合计** | — | **9,116** | **118,580** | **全部收敛（`truncated=false`）** | **0** | **8 个变异体全部捕获** |

---

## 2. 各节点 $\langle S, E, \delta, V \rangle$ 模型与实现坐标

### N5：全局概览、方位与通知分级

**实现坐标**
- 纯 FSM / 纯函数：`src/nika/web/static/orchestration_state.js`
  - `stepOrchestration` / `createOrchestrationState`
  - `summarizeBoardTasks`（单次 $O(N)$ 扫描统计 `done/running/queued/waiting/blocked`）
  - `boardVisibleForAgent`
  - `describeAgentTab`
- 接入：
  - `dispatch_board.js`：全卡汇总条（`✓ N 完成 · ▶ N 执行中 · ◷ N 排队 · ? N 待拍板`），已完成任务保留紧凑回执摘要（HTTP 打开任务快照刷新不会抹掉本地已完成任务）；分身 X 视角展示 `specialist === X || sender === X`；将原先每次渲染 3 次 `visibleItems()` 排序降为 1 次，计时器 tick 直接遍历已渲染行（$O(\text{rows})$）。
  - `agent_bar.js`：中文状态标签与 `aria-label`（`coder · 待拍板`、`coder · 忙别卡`、`eval · 排队 #2`，tooltip 含「前面还有 N 单 / 正在执行…」）；新增 `＋` 全分身选择器。
  - `queue_bar.js`：排队项显示 `coder · 排队 #N · 等本卡当前任务收尾后按序执行` 并同步 `aria-label`。
  - `notifications.js`：`blocked` 立即发出独立强提醒（`[自定义会话名] coder 受阻`），`need_decision` / `error` 带会话名与分身；同卡常规 `done` 以固定 `tag: nika-done-<tk>` 聚合更新为 `[会话名] 分身进展汇总：coder、eval 已交付`。**锁屏隐私红线保留**：只使用用户手填的 `custom_title`，自动从 prompt 生成的标题绝不进入系统通知或 BroadcastChannel。

**状态 $S$ 与事件 $E$**
$$S = (\text{tasks}: \{id \mapsto (spec, sender, status)\}, \text{activeAgent}, \text{background}, \text{notifications}: \{tag \mapsto \{kind, specs\}\})$$
$$E = \{\text{task\_status}(id, status),\ \text{switch\_tab}(agent),\ \text{set\_background}(bool)\}$$

**已证明不变量 $V$**
- **INV-N5-1（视角连续）**：`main` 视角看到全卡编排；分身 `X` 视角看到且只看到「派给 X」或「由 X 转派」的任务，切到 `coder` 不再看板变空。
- **INV-N5-2（状态自解释、符号消歧）**：所有非空闲分身 tab 均含直白中文短词；`待拍板(?)`、`受阻(■)`、`报错(✗)` 三者标识互不相同，且不再用易误读为报错的裸 `!`。
- **INV-N5-3（高代价事件零漏报）**：后台状态下，`blocked` / `need_decision` 状态跃迁必立即产生 `urgent` 级通知意图，含会话名、分身与原因。
- **INV-N5-4（常规完成不刷屏）**：同卡任意多个分身完成，`done` 类活跃通知 tag 数恒 $\le 1$（按 `done:<threadKey>` 原地聚合）。
- **INV-N5-5（进度守恒）**：`done + running + queued + waiting + blocked == |T|`（停止/失败/中断归入已结束计数，行内仍显示精确状态）。

### N6：连接状态与 URL 方位一致性

**实现坐标**
- 纯 FSM / 纯函数：`src/nika/web/static/connection_state.js`（`resolveThreadLocation`、`stepConnection`、`describeConnectionUi`、`formatHealthTooltip`）
- 接入：`app.js`（`handleConnState` 2 秒持续断线计时、`syncConnectionChrome`、`resolveInitialRoute`/`finalizeQueryRoute`、清理 `loadStatus` 裸 JSON）、`controls.js`（`threadFromHash` 兼容 `?thread=` 与 `#hash`）、`thread_nav.js` / `turns.js`（运行态统一中文 `运行中 / 排队中 / 等待拍板`）、`index.html`（`#connBanner`、`#routeNotice`）

**状态 $S$ 与事件 $E$**
$$S = (\text{status} \in \{\text{live}, \text{connecting}, \text{retry}, \text{offline}\},\ \text{durationBucket} \in \{\text{short}, \text{long}\},\ \text{openThread},\ \text{lastThread},\ \text{notice},\ \text{mobilePage},\ \text{running})$$
$$E = \{\text{sse}(status),\ \text{tick\_2s},\ \text{boot}(hash, search, knownThreads),\ \text{mobile\_nav},\ \text{running}\}$$

**转移 $\delta$ 要点**
- 断线持续时长跨多次重连心跳累计（每次 `retry…` 不重置 2 秒计时器）；非 `live` 持续 $>2\text{s}$ 进入 `durationBucket = long`。
- 移动端与桌面端均在聊天首屏顶栏下方显示 `#connBanner`；运行徽标追加 `· 待同步`。
- URL 解析：`#hash` 与 `?thread=` 统一解码；若 `?thread=` 指定的会话在会话列表中不存在，则回落到最近会话并显示 `#routeNotice: 未找到指定会话，已回到最近会话`；存在时规范化写入 `#<threadKey>`。

**已证明不变量 $V$**
- **INV-N6-1**：移动端 `chat` 页断线 $>2\text{s}$ 时，`bannerVisible === true`（CDP 实测 390×844 首屏内 `top ≥ 0, bottom ≤ 844`）。
- **INV-N6-2**：`healthText` / `connStateText` 不含 `running/ready/connecting/retry` 等英文状态串；`#healthDot` / `#dashboardBtn` 的 `title` 绝不以 `{` 开头；断线运行中徽标含 `待同步`。
- **INV-N6-3**：`#hash` 或 `?thread=` 指向已知会话时，`openThread` 精确等于目标会话，无错误提示。
- **INV-N6-4**：`?thread=` 指向不存在会话时，必产生「未找到」提示并回落到 `lastThread`。

### N7：触屏示能与防误触

**实现坐标**
- 移动端「＋」全分身入口：`agent_bar.js`（`togglePicker`，1 次点击打开面板 + 1 次点击目标分身 = 2 次点击直达并切换视角）；纯状态机 `orchestration_state.js`（`createTouchPickerState` / `stepTouchPicker`）。
- 会话行隐形热区消除：`styles.css` 在 `(hover: none), (pointer: coarse), (max-width: 760px)` 下对 `.th-rename-btn, .th-fork-btn` 设置 `display: none !important; pointer-events: none !important`；桌面端非 hover / 非焦点时设置 `pointer-events: none`，重命名与分叉统一由 `⋯` 菜单（文字标签）承载。
- 触控热区与间距（`@media (max-width: 768px)`）：顶栏图标与按钮、`#sendModeToggle`、`#stopBtn`、`#sendBtn`、`#pickFileBtn` 均 `≥44×44px`；`.composer-box` 允许合理换行且 `gap: 12px`（模式按钮与停止按钮水平间距 `12px`）；`.composer-input-wrap` 最小宽度 `200px`（390px 视口实测约 `300px`）；隐藏移动端无意义的 `<kbd>`（如 `⌘K`）。
- 对比度与无障碍：`.turn-actions` 取消 `opacity: .55`（改为 `opacity: 1`，`--muted` 在深浅双主题下均满足 WCAG AA $\ge 4.5:1$）；`#forkBtn`、`#archBtn`、`#paletteBtn`、`#promptNavBtn` 补齐 `aria-label`。

---

## 3. 变异体最小反例轨迹

| 变异体 | 触发不变量 | 最小反例轨迹 / 探针 |
|---|---|---|
| 看板仅按 `sender_specialist === agent` 过滤（旧 bug） | `N5_1_PERSPECTIVE_FILTER_WRONG` | `tab(coder)`（`main → coder` 的任务在看板消失） |
| AgentBar 仅显示裸符号 / `!` | `N5_2_BARE_SYMBOL_TAB` / `N5_2_MARK_NOT_DISTINCT` | 初始状态即违反 |
| 后台 `blocked` 静默不发通知（旧 bug） | `N5_3_MISSING_URGENT_ALERT` | `bg_on → t1:blocked` |
| 每个 `done` 用独立 tag 弹通知 | `N5_4_DONE_NOTIFICATION_STORM` | `bg_on → t1:done → t2:done` |
| 移动端去掉断线顶栏提示 | `N6_1_MOBILE_DISCONNECT_INVISIBLE` | `tick_2s` |
| 忽略 `?thread=` 参数 | `N6_3_URL_TARGET_NOT_OPENED` | `url(?t2)` |
| 找不到 `?thread=` 目标时静默跳转 | `N6_4_MISSING_THREAD_SILENT` | `url(?missing)` |
| 隐藏移动端「＋」全分身入口 | 不可达性 | `tap(更多分身)` 无响应，`eval` 无法在 2 次点击内激活 |

---

## 4. 缺陷 → 回归测试对照表

| 缺陷 | 回归测试 |
|---|---|
| 完成任务从看板凭空消失、缺全卡汇总；切到 coder 视角看板变空 | `test_n5_dispatch_board_summary_strip_done_retention_and_agent_perspective`、`test_n5_orchestration_bfs_zero_violations_and_mutants`；同步更新 `test_dispatch_board_live.py` |
| AgentBar 裸符号晦涩、无 `aria-label`；移动端无法找到未激活分身 | `test_n5_agent_bar_chinese_labels_aria_and_more_agents_picker`、`test_n7_touch_agent_picker_bfs_two_taps_reachability_and_mutant`；同步更新 `test_web_runtime_presence.py` |
| 后台 `blocked` 不弹通知，普通 `done` 连环刷屏且不带会话归属 | `test_n5_notifications_blocked_alert_and_done_aggregation`、`test_n5_orchestration_bfs_zero_violations_and_mutants`；同步更新 `test_issue31_frontend.py::test_p09` |
| 移动端断线无首屏提示、`#healthDot` 裸 JSON tooltip、运行态中英混用、`?thread=` 不兼容或找不到静默跳卡 | `test_n6_connection_and_url_bfs_zero_violations_and_mutants`、`test_web_hci_cdp_wave4.py`（真实网络层屏蔽 `/events` 后重载验证 >2s 顶栏可见 + `待同步`；验证 `?thread=T2` 落点与 `?thread=nonexistent` 提示） |
| 移动端 `.th-rename-btn/.th-fork-btn` 透明可点、热区过小、停止与模式按钮过近、`.turn-actions` 对比度不足 | `test_web_hci_cdp_wave4.py`（390×844 触屏仿真 + 1440×900 桌面：隐形热区=0、主按钮≥44px、停止间距≥12px、输入框≥200px、`.turn-actions` 对比度≥4.5:1、无 `⌘K` 提示、顶栏按钮均有 `aria-label`） |

---

## 5. 性能与验证说明

- **流式性能**：`DispatchBoard` 每次状态变更只做 1 次 $O(N)$ 统计与排序（原先 3 次），1 秒计时器 tick 仅遍历已挂载行节点，不重算全量列表；`AgentBar` 签名比对未变化时零 DOM 写入；`NotificationController` 的 `done` 聚合仅在 `final` 事件更新一个有界 `Map`（≤64 卡），零额外 DOM 操作；未引入任何远程字体下载。
- **测试环境**：使用与工作树绑定的工作 venv（`/tmp/hci-wave2-venv`，Python 3.11.18 + `.[dev]`，避免与 `hci-wave1` 的可编辑安装互相串包），分批执行 pytest、`ruff`、`mypy`（346 个源文件）、`scripts/check_hygiene.py`。
