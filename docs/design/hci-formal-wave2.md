# HCI 形式化迭代 · Wave 2：N5 全局概览与通知分级 + N6 连接与 URL 方位 + N7 触屏示能与防误触

> 基线：`feat/hci-formal-wave1` @ `b2a4259`（Wave 1 Round 1.1 修复后 rebase；分支 `feat/hci-formal-wave2`，工作树 `/Users/user/.nika/worktrees/hci-wave2`）。
> 方法：沿用「零依赖纯 ES Module FSM，生产 UI、BFS 证明与真实 Chromium CDP 探针共用同一份代码」模式；先写失败回归测试（Red）再实现（Green）。
> 证明脚本：`tests/test_web_formal_fsm_wave4.py`（Node BFS）+ `tests/test_web_hci_cdp_wave4.py`（真实无头 Chromium CDP，390×844 触屏 + 1440×900 桌面）。

---

## 1. 模型总览与 BFS / CDP 收敛统计（Round 2.1 修订）

| 节点 | 生产纯模块 | BFS 状态数 $|S|$ | BFS 转移数 $|\delta|$ | 不变量 | 违反数 | 变异体反例 |
|---|---|---:|---:|---|---:|---|
| N5 全局概览、视角过滤、状态文案、分级通知 | `orchestration_state.js` + `dispatch_board.js` | 50,176（编排）+ 28（重试/空 tab/旧快照） | 903,168 + 168 | INV-N5-1～9 + B1～B3（进度守恒含 failed/stopped 独立分桶、跨视角看板与空 tab 保留全卡汇总、直白中文标签、受阻/待拍板/失败强提醒、并发待拍板独立 tag、待拍板优先级高于迟到 done、同 task_id 重试激活且旧事件不复活） | 0 | 8 个编排变异体全部捕获 |
| N6 连接徽标、URL 方位一致性 | `connection_state.js` | 208 | 4,160 | INV-N6-1～5（移动端 >2s 断线可见、边沿时间戳防闪断误报、中文运行态与无裸 JSON、`#hash`/`?thread=` 统一校验存在性并显式提示） | 0 | 5 个变异体全部捕获 |
| N7 触屏示能与防误触 | `orchestration_state.js`（`stepTouchPicker`）+ CSS/DOM | 4（状态机）+ CDP 几何探针 | 12 | - **INV-N7-1～5（隐形热区=0、主热区≥44px、`#mCtxHudBtn` 移动端≥44×44px、`.turn-actions` 按钮移动端≥32px 高/桌面≥26px、桌面「＋」≥32×32px/移动端≥44×44px、停止间距≥12px、对比度≥4.5:1、横向溢出时「＋」吸附在 390px 首屏内 ≤2 次点击直达）** | 0 | 隐藏「＋」入口后不可达 |
| **合计** | — | **50,416** | **907,508** | **全部收敛（`truncated=false`）** | **0** | **14 个变异体全部捕获** |

---

## 2. 各节点 $\langle S, E, \delta, V \rangle$ 模型与实现坐标

### N5：全局概览、方位与通知分级

**实现坐标（Round 2.1 修订）**
- 纯 FSM / 纯函数：`src/nika/web/static/orchestration_state.js`
  - `stepOrchestration` / `createOrchestrationState`
  - `summarizeBoardTasks`（单次 $O(N)$ 扫描统计 `failed / waiting / blocked / running / queued / done / stopped` 七个独立计数桶，`failed` 与 `stopped/interrupted` **绝不并入 `done`**；失败计数置于汇总条首位 `✗ N 失败`）
  - `pickAgentTabStatus`（按紧急度聚合同分身多任务状态：`waiting > running > queued > blocked/failed > done > idle`）
  - `boardVisibleForAgent` / `describeAgentTab`
- 接入：
  - `dispatch_board.js`：**全卡汇总头始终可见**（切到无任务的分身 tab 如 `doc_research` 时保留全卡汇总条，并在列表区显示 `.dispatch-board-empty` 空态提示）；`applyTasks` 允许同一 `task_id` 从终态合法重试/恢复为 `running/queued`，用 `updated_at` 时间戳拦截迟到的旧快照/旧事件复活；已结束看板行封顶保留最近 **20** 条；新增 `reset()` 并在 `dispose()` 与 `turns.js fetchDispatchBoard` 中校验 `epoch`/`threadKey`，杜绝跨卡迟到数据污染。
  - `turns.js`：`onFinal` 将 `alert_reason === 'failed'` 映射为派单卡/看板的 `'failed'`（原先误映射为 `'done'`）。
  - `agent_bar.js`：用 `pickAgentTabStatus` 聚合 `/agents` 快照，并按 `taskId` 维护 `waitingTasks` 集合，同分身其它任务的迟到 `done/final` 不会把未结算的「待拍板」覆盖为「已完成」；拍板/恢复运行/停止时精准清理对应 `taskId`。
  - `queue_bar.js`：排队项显示 `coder · 排队 #N · 等本卡当前任务收尾后按序执行` 并同步 `aria-label`。
  - `notifications.js`：`blocked`、`failed`（`error` 或 `final(alert_reason='failed')`）立即发出 `urgent` 独立强提醒；`need_decision` **按 `(threadKey, taskId)` 追踪待拍板并使用独立 tag `nika-decision-<tk>-<taskId>`**（同卡多分身并发待拍板互不吞掉、互不覆盖；同一任务的 `need_decision` 与随后 `final(need_decision)` 只弹一次）；同卡常规 `done` 以 `tag: nika-done-<tk>` 聚合，并增加 **10 分钟聚合时间窗口**与回前台过期清理，防止跨轮次混入旧名单。**锁屏隐私红线保留**：只使用用户手填的 `custom_title`，自动从 prompt 生成的标题绝不进入系统通知或 BroadcastChannel。

**已证明不变量 $V$（Round 2.1 增补）**
- **INV-N5-1～5**：视角连续、直白中文标签、受阻/待拍板/失败强提醒、同卡 done 单 tag 聚合、七桶进度守恒。
- **INV-N5-6（失败/停止不冒充完成）**：`counts.failed` 与 `counts.stopped` 精确等于实际失败与停止/中断任务数。
- **INV-N5-7（失败强提醒）**：后台任务跃迁到 `failed` 必产生 `urgent` 级 `failed` 通知。
- **INV-N5-8（并发待拍板防吞防覆盖）**：每个待拍板通知的 tag 为 `decision:<threadKey>:<taskId>`，同卡多分身并发待拍板各自独立保留。
- **INV-N5-9（待拍板/受阻优先级，冷加载与实时一致）**：后端 `storage/db.py` `_read_card_agents_sync` 按状态优先级（`need_decision` > `blocked` > `running` > `queued` > `failed/interrupted` > `done`，同级取最新 `rowid`）聚合同分身在该卡下的所有任务；前端 `agent_bar.js` 在冷加载 `/history` 与后续 `task_started` / `state_sync` / `final` 合并时同样保证未结算的待拍板不会被新派单（`queued`/`running`）或迟到的 `done` 掩盖。
- **INV-B1～B3（看板空态/重试/防复活）**：全卡有任务时汇总头恒可见（含空任务分身 tab）；`blocked/done → applyTasks(running@newer)` 正常激活重试；`done@10 → upsert(running@5)` 不会复活旧状态。

### N6：连接状态与 URL 方位一致性

**实现坐标**
- 纯 FSM / 纯函数：`src/nika/web/static/connection_state.js`（`resolveThreadLocation`、`stepConnection`、`describeConnectionUi`、`formatHealthTooltip`）
- 接入：`app.js`（`handleConnState` 2 秒持续断线计时、`syncConnectionChrome`、`resolveInitialRoute`/`finalizeQueryRoute`、清理 `loadStatus` 裸 JSON）、`controls.js`（`threadFromHash` 兼容 `?thread=` 与 `#hash`）、`thread_nav.js` / `turns.js`（运行态统一中文 `运行中 / 排队中 / 等待拍板`）、`index.html`（`#connBanner`、`#routeNotice`）

**状态 $S$ 与事件 $E$**
$$S = (\text{status} \in \{\text{live}, \text{connecting}, \text{retry}, \text{offline}\},\ \text{durationBucket} \in \{\text{short}, \text{long}\},\ \text{openThread},\ \text{lastThread},\ \text{notice},\ \text{mobilePage},\ \text{running})$$
$$E = \{\text{sse}(status),\ \text{tick\_2s},\ \text{boot}(hash, search, knownThreads),\ \text{mobile\_nav},\ \text{running}\}$$

**转移 $\delta$ 要点（Round 2.1 修订）**
- 在 `live → 非live` 边沿记录 `disconnectedAt = event.now`（跨多次 `retry…` 心跳保持锚点不重置）；在 `sse` / `tick` 事件用 `now - disconnectedAt >= 2000` 精确判定长断线，消除定时器相位误差导致的 200ms 闪断误报；跨过 2s 阈值时立即重绘运行徽标追加 `· 待同步`。
- URL 解析：`hashKey` 与 `queryKey` 统一经 `resolveThreadLocation(..., knownThreads)` 校验；`controls.js threadFromHash(knownThreads)` 与 `app.js`（boot `finalizeQueryRoute` 及 `hashchange → handleHashRoute`）均传入 `knownThreads` 并在缺失时展示 `#routeNotice: 未找到指定会话，已回到最近会话`、用 `history.replaceState` 清理失效参数。为避免误伤尚未进入侧栏列表的新运行卡，侧栏未命中时会通过 `/history?agents_only=1` 的 `thread_exists`（`threads` 行或 `card_agents` 非空）做后端二次确认。

**已证明不变量 $V$**
- **INV-N6-1**：移动端 `chat` 页断线 $\ge 2\text{s}$ 时，`bannerVisible === true`（CDP 实测 390×844 首屏内 `top ≥ 0, bottom ≤ 844`）。
- **INV-N6-2**：`healthText` / `connStateText` 不含英文原始状态串；`#healthDot` / `#dashboardBtn` 的 `title` 绝不以 `{` 开头；断线运行中徽标含 `待同步`。
- **INV-N6-3**：`#hash` 或 `?thread=` 指向已知会话时，`openThread` 精确等于目标会话，无错误提示。
- **INV-N6-4**：`#hash` 或 `?thread=` 指向不存在会话时，必产生「未找到」提示并回落到 `lastThread`（CDP 已覆盖整页加载与 `hashchange` 两种入口）。
- **INV-N6-5（闪断不误报）**：`live → 非live` 边沿或 `short → long` 跳变时，若 `now - disconnectedAt < 2000`，`durationBucket` 绝不提前变为 `long`。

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
| 找不到 `?thread=` 或 `#hash` 目标时静默跳转 | `N6_4_MISSING_THREAD_SILENT` | `url(?missing)` / `url(#missing)` |
| 断开连接立即弹长断线横幅（闪断误报） | `N6_5_FLASH_DISCONNECT_PREMATURE_BANNER` | `sse(live@1000) → sse(retry@1500)` |
| `failed`/`stopped` 归入 `done`（3 失败显示 3 完成） | `N5_6_FAILED_MASKED_AS_DONE` | `t1:failed` |
| 后台 `failed` 静默不发通知 | `N5_7_FAILED_NOT_URGENT` | `bg_on → t1:failed` |
| 待拍板通知仅按会话生成 tag，互相覆盖 | `N5_8_DECISION_NOTIFICATION_OVERWRITTEN` | `bg_on → t1:need_decision → t2:need_decision` |
| 同分身迟到的 `done` 覆盖 `待拍板` | `N5_9_DONE_MASKED_WAITING_TAB` | `t1:need_decision` 后到达 `done` |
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
| Round 2.1：失败计入完成、多分身待拍板被吞、空任务 tab 隐藏全卡汇总、重试被拦截、迟到 done 覆盖待拍板、`#hash` 不存在无提示、闪断误报、移动端 `＋` 溢出首屏 | `test_n5_round21_*`（4 项）、`test_n6_round21_hash_missing_validation_and_disconnect_edge_clock`、`test_n5_round21_board_retry_empty_tab_and_stale_bfs`、`test_hci_round21_n5_summary_mobile_picker_and_missing_hash`（真实 Chromium：390px 下 `＋` 吸附在 `x=328..372 ≤ 390`、44×44，看板 `✗ 1 失败 · ? 1 待拍板 · ▶ 1 执行中`，切到 `doc_research` 保留全卡汇总并显示空态，`#web:nonexistent_hash` 与 `hashchange` 均显示「未找到指定会话」并回退） |

---

## 5. 性能与验证说明

- **流式性能**：`DispatchBoard` 每次状态变更只做 1 次 $O(N)$ 统计与排序（原先 3 次），1 秒计时器 tick 仅遍历已挂载行节点，不重算全量列表；`AgentBar` 签名比对未变化时零 DOM 写入；`NotificationController` 的 `done` 聚合仅在 `final` 事件更新一个有界 `Map`（≤64 卡），零额外 DOM 操作；未引入任何远程字体下载。
- **同进程交错 A/B 性能门禁（Round 2.1）**：`/Users/user/.nika/scratch/nika-hci-formal/bench_hci_ab.py` 在基线 `5850aa1` 与 `hci-wave2` 之间交替运行 13 组（两臂复用预热目录以消除 macOS Spotlight/AV 对新建临时目录的首扫尖刺，剔除首尾 2 组后计 11 组逐组比值中位数），输出 `/Users/user/.nika/scratch/nika-hci-formal/perf-wave2-ab.json`（`gate_pass = true`，退出码 0）：
  - `boot_ms`：**1.019x**；`open_thread_ms`：**1.089x**（中位数比值 1.060x）；`sse_burst_ms`：**0.837x**（中位数比值 0.925x）；`tab_switch_ms`：**0.954x**（中位数比值 0.896x）；`dom_nodes`：**1.029x**（2430 → 2501）。5 项全部满足 ≤1.10x 硬门禁。
- **测试环境**：使用与工作树绑定的工作 venv（`/tmp/hci-wave2-venv`，Python 3.11.18 + `.[dev]`，避免与 `hci-wave1` 的可编辑安装互相串包），分批执行 pytest、`ruff`、`mypy`（208 个源文件）、`scripts/check_hygiene.py`。
