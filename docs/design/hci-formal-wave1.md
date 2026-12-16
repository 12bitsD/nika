# HCI 形式化迭代 · Wave 1：P0 安全与信息分层节点（N1–N4）

> 基线：`origin/main` @ `5850aa1`（分支 `feat/hci-formal-wave1`，工作树 `/Users/user/.nika/worktrees/hci-wave1`）。
> 方法：沿用既有「零依赖纯 ES Module FSM，生产 UI 与 BFS 证明共用同一份代码」的模式；先写失败回归测试（Red），再实现（Green）。
> 证明脚本：`tests/test_web_formal_fsm_wave3.py`（在 Node 内直接 import `src/nika/web/static/*.js` 做穷举 BFS 与变异体反例验证）。

---

## 1. 模型总览与 BFS 收敛统计

四个节点的 BFS 均**完全收敛（`truncated = false`）**，全部 Safety 与「示能 = 后果」心智一致性不变量 **0 违反**；5 个注入旧 bug 的变异体全部被 BFS 在浅层（≤3 步）给出最小反例轨迹。

| 节点 | 生产纯模块 | 状态数 $|S|$ | 转移数 $|\delta|$ | 不变量检查项 | 违反数 | 变异体（最小反例步数） |
|---|---|---:|---:|---:|---:|---|
| N1 拍板与审批队列 | `decision_state.js` | 42 | 450 | 7（D1–D5） | 0 | 单例覆盖（2 步）、全局 ⌘↵ 误批（2 步）、切 tab 隐藏（1 步） |
| N2 单任务 vs 全局停止 | `task_stop_state.js` | 48 | 384 | 6（S1–S4） | 0 | 单停误杀全卡（1 步） |
| N3 消息流来源分层 | `feed_provenance.js` | 96 | 960 | 5（P1–P4） | 0 | —（5 类信封 × 3 正文 × 4 sender 全组合） |
| N4 发送模式示能一致 | `composer_state.js` (`describeSendUi`) | 48 | 384 | 6（C1） | 0 | 排队模式 tooltip 硬编码“插话”（3 步） |
| **合计** | — | **234** | **2,178** | **24** | **0** | **5 个变异体全部捕获** |

---

## 2. 各节点 $\langle S, E, \delta, V \rangle$ 形式化模型

### N1：跨分身常驻待拍板队列 + 快捷键隔离

**生产接线**
- 纯 FSM：`src/nika/web/static/decision_state.js`
- 队列接入：`turns.js`（`decisionState` / `syncApprovalQueue` / `cycleApproval` / `pendingApprovalIds` / `clearApproval`）
- 视图与快捷键：`controls.js`（`showApprovalUi`、`bindGlobalUi` 经 `shouldRouteDecisionShortcut`）、`bindings.js`（移除 `#msgInput` 中 ⌘↵ 被审批栏吞掉的分支）、`index.html`（`#decisionPos`、`#decisionAgent`、`#decisionPrevBtn`/`#decisionNextBtn`）、`styles.css`

**状态 $S$**
$$S = (\text{items}: [\{id, taskId, specialist, text, brief, risk, seq\}], \text{activeId}, \text{activeTab}, \text{focusZone}, \text{resolved})$$
其中 $\text{focusZone} \in \{\text{composer}, \text{decision}, \text{other}\}$，$risk \in \{\text{normal}, \text{high}\}$（`dangerous_bash`、`git_host_push`、`lark_high_risk`、`wiki_curate` 或破坏性命令文本判为 `high`）。

**事件 $E$**
`raise(id, taskId, specialist, text, brief)`、`decide(decision, id?)`、`shortcut(Cmd/Ctrl+Enter)`、`switch_tab(specialist)`、`focus(zone)`、`cycle(±1)`、`select(id)`、`clear_task(taskId)`。

**转移 $\delta$ 要点**
- `raise`：按 `id`（同任务新审批按 `taskId`）幂等 upsert 入队，**不覆盖**其它待拍板项；若队列为空则聚焦首项。
- `switch_tab`：只更新 `activeTab`，`items` 与审批栏可见性**完全不随 tab 改变**。
- `shortcut`：仅当焦点区域为 `decision`（DOM 中 `event.target` 位于 `#decisionBar` 内部，且非 `#msgInput`/队列编辑框）时才等价于对 `activeId` 执行 `approve`；在 `#msgInput` 中按 ⌘↵ 只发送消息。
- `decide` / `clear_task`：精确移除目标项并记录 `taskId`；若移除的是当前聚焦项，自动推进聚焦同下标的下一项。

**已证明不变量 $V$**
- **D1（跨 tab 常驻）**：`describeDecisionQueue(s).visible ⟺ s.items.length > 0`，与 `activeTab` 无关。
- **D2（不覆盖、不悬空）**：队列中 `id` 唯一；新 `raise` 不驱逐已有待拍板项；`items` 非空时 `activeId` 必指向队列内元素，为空时 `activeId = ''`。
- **D3（快捷键隔离）**：`focusZone ≠ decision`（含 `#msgInput`、队列编辑框）时，`⌘↵` 对 `items` 与 `resolved` 均为恒等映射，绝不触发批准。
- **D4（精确推进）**：批准/拒绝只结算目标 `id` 对应 `taskId`，并自动聚焦下一待拍板项（`待拍板 k/N`）。
- **D5（高风险默认聚焦意见框）**：当前项为高风险时，`focusNoteByDefault = true`，UI 将焦点置于 `#decisionNote`，避免一键盲批。

### N2：单任务树停止 vs 带确认的全卡停止

**生产接线**
- 纯 FSM：`src/nika/web/static/task_stop_state.js`
- 后端：`src/nika/contracts.py`（`ControlActionKind.STOP_TASK`）、`src/nika/web/http_client_api.py`（`/control` 校验 `target`/`task_id`）、`src/nika/storage/db.py`（`cancel_task_tree`，按 `thread_key` 递归取消该任务子树）、`src/nika/runtime/scheduler.py`（`_control_stop_task`，仅取消目标运行树、不触发 `superseded` 文件回滚，保留磁盘改动）
- 前端：`dispatch_card.js`（`.dispatch-stop-btn`）、`dispatch_board.js`（`.dispatch-board-stop`）、`controls.js`（`setRunningUi` / `showStopConfirmUi`）、`app.js` / `bindings.js` / `index.html`（`#stopConfirmBar`、`#stopBtnLabel`）

**状态 $S$**
$$S = (\text{tasks}: \{taskId \mapsto \{taskId, specialist, parentTaskId, status\}\}, \text{confirmOpen}, \text{lastIntent})$$
$status \in \{\text{running}, \text{queued}, \text{stopping}, \text{stopped}, \text{done}, \dots\}$。

**事件 $E$**
`sync(taskId, status, specialist, parentTaskId)`、`stop_task(taskId)`、`click_global_stop`、`cancel_confirm`。

**转移 $\delta$ 要点**
- `stop_task(t)`：仅将 $t$ 及其 `parentTaskId` 子树中处于 `running/queued` 的任务置为 `stopping`，并产生 `{action:'stop_task', target:t, task_id:t}` 控制意图；同卡其它分身任务状态不变。
- `click_global_stop`：当运行中任务数 $N > 1$ 且确认条未打开时，**第一次点击只打开轻量确认条**（列出将停止的分身并明示“已写入的文件改动不丢失”），不改任何任务状态；再次确认才发出 `{action:'stop'}`。$N \le 1$ 时直接停止。

**已证明不变量 $V$**
- **S1（单停隔离）**：`stop_task(t)` 不改变 $t$ 子树以外任何任务的状态。
- **S2（多任务全停预警与确认）**：$N > 1$ 时全局停止按钮文案为 `停止全部 (N)`，确认文案包含“文件改动不丢失”，首次点击只开确认不执行停止。
- **S3（意图路由正确）**：单停产生 `stop_task` + `target=taskId`，全停产生 `stop`。
- **S4（示能 = 可停止性）**：仅 `running/queued` 暴露单任务 `⏹ 停止` 按钮；终态（`done/stopped`）绝不显示可停止按钮。

### N3：消息流来源分层与协议信封剥离

**生产接线**
- 纯函数：`src/nika/web/static/feed_provenance.js`（`stripProtocolEnvelope`、`classifyFeedProvenance`、`planDispatchCardLayout`）
- 接入：`turns.js`（`renderPromptInput`）、`turn_view.js`（`addPeerReceipt` 渲染紧凑 `.peer-receipt-card`）、`dispatch_card.js`（完成态默认收起目标约束、展开回执摘要）

**状态 $S$ 与事件 $E$**
- 分层模型：$S = (\text{hasRuntime}, \text{hasMsgCtx}, \text{hasReminder}, \text{bodyKind}, \text{sender})$，其中 $\text{bodyKind} \in \{\text{human}, \text{steer}, \text{reply}\}$，$\text{sender} \in \{\text{user}, \text{peer\_reply}, \text{agent}, \varepsilon\}$；$E$ 为各信封开关与正文/来源切换的组合。
- 派单卡布局模型：`planDispatchCardLayout(status, hasSummary) → (cardOpen, goalOpen, summaryOpen)`。

**转移 $\delta$ 要点**
- 单次线性扫描（$O(\text{len})$）剥离 `[RuntimeContext…]`、`[MessageContext]…`、`[QueueReminder]…`、`[异步回包 | peer_reply_*]` 外壳、`[spec report: status]`、`[execution_receipt: …]`、`[user_intervention: …]`，提取 `senderSpecialist`、`reportStatus`、`steps/tools` 元数据。
- `[来自 牢大…]` 前缀被剥离，但**牢大本人插话原话完整保留**在用户气泡/插话便签中。
- `lane = receipt` 的消息进入 `.peer-receipt-card`（显示 `[coder] 回执 · 已完成 · steps/tools` 与摘要，超长可展开），绝不使用 `.user-line` 用户气泡；同时仍注册进 `userInputs` 供 PromptNavigator 的分身回调区跳转。
- 派单卡进入终态且有回执摘要时：`cardOpen = true, goalOpen = false, summaryOpen = true`（目标与约束可通过「查看目标与约束」一键展开）。

**已证明不变量 $V$**
- **P1（协议零泄漏）**：所有信封组合下，可见正文 `cleanText` 不含 `[RuntimeContext`、`[MessageContext]`、`[QueueReminder]`、`[execution_receipt:`、`[异步回包 | peer_reply_`。
- **P2（人声保真与归属）**：牢大发言与插话原话逐字保留，且始终渲染为用户气泡（`USER` / `STEER`），绝不混入分身回执卡。
- **P3（回执不冒充用户）**：所有 `peer_reply` / `[异步回包 | peer_reply_*]` 均分类为 `RECEIPT`、`isUserBubble = false`、`isReceiptCard = true`，并带有正确的 `senderSpecialist`。
- **P4（完成态首屏交付回执）**：终态有摘要时，派单卡默认展开回执摘要、折叠目标与约束。

### N4：发送模式示能一致性

**生产接线**
- 纯函数：`src/nika/web/static/composer_state.js` 新增 `describeSendUi({sendMode, isRunning, targetSpecialist, targetStatus})`
- 接入：`composer.js`（`syncSendModeUi` 同步开关文案与发送按钮 title/aria-label）、`controls.js`（`setRunningUi` 复用同一纯函数派生 `#sendBtn` 提示）

**状态 $S$ 与事件 $E$**
$$S = (\text{sendMode} \in \{\text{queue}, \text{steer}\}, \text{isRunning}, \text{targetSpecialist}, \text{targetStatus}, \text{lastUi}, \text{lastSubmittedMode})$$
$E = \{\text{toggle\_mode}, \text{run\_start}, \text{run\_end}, \text{spec}(\cdot), \text{status}(\cdot), \text{submit}\}$。

**转移 $\delta$ 要点**
- 模式开关文案统一为 `模式：排队 ▾` / `模式：立即插话 ▾`。
- 运行中：排队模式下发送按钮 `title/aria-label` 为 `发送（加入 <spec> 队列） (Enter)`；插话模式下为 `发送（立即插话 <spec>） (Enter)`。
- 提交载荷的 `send_mode` 直接取自 `describeSendUi(...).sendMode`。

**已证明不变量 $V$**
- **C1（示能 = 后果）**：在所有 `(sendMode, isRunning, specialist, targetStatus)` 组合与提交交错下：
  - 开关文案含「排队」$\iff$ 提交 `send_mode === 'queue'`；含「立即插话」$\iff$ `send_mode === 'steer'`。
  - 运行中且为排队模式时，发送按钮提示必含「队列」且绝不含「插话」；运行中且为插话模式时，提示必含「插话」且绝不含「队列」。

---

## 3. 变异体验证（BFS 最小反例轨迹）

| 变异体（注入的旧缺陷） | 违反的不变量 | BFS 输出的最小反例轨迹 |
|---|---|---|
| M1：单例 `#decisionBar`，后来的审批覆盖先来者 | `D2_OVERWRITTEN_PENDING_APPROVAL` | `raise(a1) → raise(a2)` |
| M2：全局监听 `⌘↵`，焦点在输入框也触发批准 | `D3_COMPOSER_SHORTCUT_APPROVED` | `raise(a1) → cmd_enter` |
| M3：审批栏随分身 tab 过滤隐藏 | `D1_BAR_HIDDEN_WHILE_PENDING` | `raise(a1)`（当前 tab 为 `main`，审批来自 `coder`） |
| M4：`stop_task` 复用全卡 `_stop_unlocked` | `S1_SINGLE_STOP_HIT_UNRELATED_TASK` | `stop_task(t_main)`（连带停掉了无关的 `t_eval`） |
| M5：`setRunningUi` 在运行中硬编码 tooltip 为“插话” | `C1_QUEUE_TOOLTIP_SAYS_STEER` | `toggle_mode → run_start → submit` |

---

## 4. 缺陷 → 回归测试对照表

| 原缺陷 / 风险 | 回归测试（`tests/test_web_formal_fsm_wave3.py` 及同步更新的契约测试） |
|---|---|
| 多分身并发待拍板互相覆盖、切 tab 审批栏消失 | `test_n1_decision_queue_bfs_zero_violations`、`test_n1_decision_queue_ui_copy_and_auto_advance`、`test_n1_feed_queue_survives_tab_switch_and_multiple_approvals`；更新 `test_web_review_fixes.py::test_hidden_session_approval_survives_other_session_events`、`test_web_ui_modules.py::test_feed_view_filters_turns_and_approvals_by_focused_session`、`test_web_properties.py::test_prop_feed_multi_session_interleavings_keep_state_consistent` |
| 焦点在 `#msgInput` / 队列编辑框按 `⌘↵` 误批准高危操作 | `test_n1_controls_shortcut_isolated_from_msg_input_and_textareas`；更新 `test_web_wave2.py`（审批栏可见时输入框 ⌘↵ 正常发消息）、`test_web_ux_a11y.py::test_approval_keyboard_shortcut_triggers_decide_once`（焦点在审批栏内才触发） |
| 无法单独停止某一分身，全停无数量与后果预警 | `test_n2_task_stop_bfs_zero_violations_and_mutants`、`test_n2_dispatch_card_and_board_expose_single_task_stop_button`、`test_n2_backend_stop_task_cancels_only_target_subtree`（验证同卡 `main` 继续运行、跨卡任务被拒绝取消） |
| 内部协议信封与异步回包以用户气泡混排；派单卡完成时折叠回执 | `test_n3_feed_provenance_envelopes_bfs_and_lanes`、`test_n3_turns_render_peer_reply_as_receipt_card_not_user_bubble`、`test_n3_dispatch_card_done_collapses_goal_and_expands_summary`；更新 `test_dispatch_board_live.py::test_dispatch_card_duration_states_and_empty_sections`、`test_web_ui_modules.py::test_feed_live_task_started_renders_prompt_and_origin_badge` |
| 排队模式下发送按钮 tooltip / aria-label 仍写“插话” | `test_n4_send_ui_bfs_affordance_equals_consequence_and_mutant`、`test_n4_controls_and_composer_use_describe_send_ui` |

---

## 5. 性能与验证说明

- **解析与派生开销**：`stripProtocolEnvelope` / `classifyFeedProvenance` 为单次线性扫描，对 ~6.8KB 的真实回包文本耗时约 **67 µs/次**；`describeSendUi` 约 **0.3 µs/次**。
- **DOM 写入**：`setRunningUi` 保留逐项变更比对（`test_set_running_ui_skips_redundant_dom_attribute_writes` 连续 600 次重复调用 **0 次**冗余 DOM 写入）；审批队列通过 `id:length` 签名去重，切换 tab 不触发多余重渲染。
- **执行环境说明**：`/Users/user/nika/.venv` 仅安装了运行时依赖，缺少 `pytest-asyncio`（在该环境运行任意 pytest 均会在 autouse 异步 fixture 处报 setup error）。本轮使用同版本 Python 3.11.18 的隔离开发环境 `/tmp/hci-wave1-venv`（`uv pip install -e ".[dev]"`，指向本工作树）执行测试、`ruff`、`mypy` 与 `scripts/check_hygiene.py`。
