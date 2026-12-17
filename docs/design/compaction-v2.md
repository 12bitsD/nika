# Compaction v2：形式化模型、不变量、Workflow 与评测规范

状态：**已实现并完成真实 trace 在线 A/B 验证（2026-12-17）**
开关：`NIKA_COMPACTION_PROFILE=v2`（默认 `improved` 保持 v1 行为，便于同口径对照与回滚）

---

## 1. 现有压缩逻辑的形式化定义

### 1.1 状态与算子

设会话事件流为 $E = (e_1, e_2, \dots, e_n)$，每个事件包含序号 $\text{seq}$、类型、表面操作与负载。

- **投影算子** $\Pi_\theta(E) \mapsto (M, T, L, \tau)$：
  - $M$：发送给模型的消息序列（`CandidateRequest.messages`）；
  - $T \subseteq \{1..n\}$：本轮未被折叠保留的尾部事件集合；
  - $L$：最近一次压缩写入的持久约束台账（`latest_ledger`）；
  - $\tau$：投影字节量，参数 $\theta$ 包含工具输出折叠阈值 $b_{\text{fold}}$（v1 默认 4000B）与保留尾部轮数/步数。
- **容量触发条件**：当估算输入 $I + O > \text{capacity}$（硬触发），或 $I \ge \max(\rho W, \min(0.70W, T_{\min}))$（软触发，v1 中 $\rho=0.60$），或用户显式 `/compact` 时，触发压缩算子 $C$。
- **压缩算子** $C(\Pi_\theta(E), L_{k-1}) \mapsto (S_k, L_k, r_k)$：
  - $S_k$：`[Task summary]` 任务状态快照；
  - $L_k$：`[Constraint ledger]` 持久约束台账；
  - $r_k$：`retained_from_seq` 保留水位线（`None` 表示全量替换）。
- **状态转移**：提交一个 `COMPACTION(EPOCH)` 事件 $c_k$，新投影变为
  $$\Pi_\theta(E \cdot c_k) = \text{System} \oplus \text{Message}(\text{summary}=S_k,\ \text{ledger}=L_k) \oplus \{m(e_i) \mid e_i \in E,\ \text{seq}(e_i) \ge r_k\}$$

### 1.2 核心不变量及 v1 的成立性证明/证伪

| 编号 | 不变量 | v1 是否成立 | 证明依据 / 反例（CE） |
|---|---|---|---|
| **I1 工具配对完整性** | 压缩边界不拆开 `tool_call` / `tool_result` | **成立** | `nextloop/events/project.py` 水位线回退到 turn/工具批次边界 |
| **I2 上下文严格收缩** | $\|\Pi(E \cdot c_k)\| < \|\Pi(E)\|$ | **成立** | `valid_compaction` 强制要求摘要短于被替换文本，否则拒绝提交 |
| **I3 输出完整性** | 摘要未被 `max_tokens` 截断 | **不成立（CE-1）** | v1 只查非空与变短，不查 `finish_reason=LENGTH`；半截摘要直接覆盖历史 |
| **I4 持久约束不丢失/不复活** | 未废止约束保留，已显式清空约束不复活 | **不成立（CE-2）** | 无条目 ID、无差分校验；且空字符串不落盘，`latest_ledger` 会跳过空台账复活上一轮旧约束 |
| **I5 开放任务句柄保留** | 在途 `task_id` / `job_id` 出现在 $S_k$ | **不成立（CE-3）** | 工具输出先按 4000B 折叠，中间派单回执不可见；压缩请求带 `tools` 诱导模型调 `read_tool_result` 返回空摘要；真实库基线召回率仅 54.5% |
| **I6 台账作用域一致** | $L_k$ 不与 $S_k$ 当前工作目录/阶段冲突 | **不成立** | 台账只增不减，已完成 PR 的旧工作树禁令残留（真实案例 `sess_987e2b99…@10302` 冲突） |
| **I7 故障不破坏原文** | 压缩失败不杀 turn、不写半截状态 | **部分成立** | 空摘要会跳过；但 `bytes//4` 低估中文 token，`models.py` 在估算超窗时把 `max_tokens` 钳到 2048，硬降级直接丢弃本 epoch 新约束 |
| **I8 可观测性** | 压缩 Token、耗时、压缩比可归因 | **不成立** | `usage_stats` 无 `purpose/session_id`；`compaction` 缺 `pre_tokens/post_tokens/trigger` |

---

## 2. v2 Workflow 节点的形式化设计

v2 将「全部交给 Prompt 软约束」拆成**代码确定性算子 + 单次结构化生成 + 确定性校验门**：

```
E ──► [N0 索引与展开] ──► X_c ──► [N1 LLM 生成] ──► (S, L) ──► [G 校验门]
                                                                  │
                                              ok ────────────────►│──► [N5 提交 EPOCH + 遥测]
                                              fail (≤1次) ──► [N4 定向重试]
                                              fail (再次) ──► 手动: 零写入报错 / 自动: 返回空让内核跳过(保原文)
```

- **N0：确定性索引 $X_c$ 与无盲折叠输入**
  - 手动 `/compact` 使用 $b_{\text{fold}}=0$ 构造展开投影；自动压缩经 `CompactionV2Provider` 拦截内核压缩请求。
  - 统一 `tools=()`，消除工具调用陷阱；显式 `max_tokens=16384`、`thinking=disabled`、`reasoning_effort=low`。
  - 从消息与事件中扫描未闭合的 `message_peer` `task_id`（对照 `report_task`/取消事件）、后台 `job_id`、明确 git 分支与当前工作目录，并为 $L_{k-1}$ 非空行分配稳定编号 `[C001]..[C00m]`，拼成 $X_c$ 注入指令。
- **N1：受约束生成** $(S, L) = \mathcal{M}(M, \text{SP}_{v2}, X_c)$
  - SP 规定四步内部处理：① 更新台账（保留仍生效条目原 ID；已完结一次性任务直接移出；仅对被解除的禁令写 `REVOKED (<15字原因>)`；确无约束显式写 `- (none)`）；② 抽取目标、验证进展、在途句柄与下一步；③ 对照 $X_c$ 自检；④ 按双标题输出。
- **G：确定性校验门** $\text{ok} \iff g_1 \land g_2 \land g_3 \land g_4$
  - $g_1$：`finish_reason != LENGTH`；
  - $g_2$：双标题齐全且 $S$ 非空；若 $L$ 段空白且 $L_{k-1}$ 有活跃条目则判失败（空白 ≠ 显式 `- (none)`）；
  - $g_3$：在途句柄覆盖率 $\frac{|\{h \in H_{\text{open}} : h \in S\}|}{|H_{\text{open}}|} = 1$；
  - $g_4$：上轮 `[Cxxx]` 条目在 $L$ 中被保留或显式 `REVOKED` 的覆盖率达标。
- **N4：定向重试（至多 1 次）**
  - 将 $G$ 的缺失项（如具体 `task_id`、截断原因）反馈给模型。
  - 重试预算按路径区分：**自动路径**由 `CompactionV2Provider._window_budget`（`compaction_v2.py:1557-1561`）计算 `min(ceiling, max(4096, W - pre - 1024))`（首轮 `ceiling=16384`，重试 `ceiling=32768`）；**手动路径** `run_compaction_v2` 重试固定传 `COMPACTION_V2_RETRY_MAX_TOKENS = 32768`（`compaction_v2.py:1262`），若超出上下文窗口则由下层模型路由 `src/nika/models/models.py` 的 `_output_budget_params`（`2254-2258`）与 `_invoke`（`2423-2440`）按 `min(cap, bucketed)` / `min(cap, max(2048, raw_remaining))` 钳制。
  - 重试后仍不过门：**绝不提交半截摘要**。手动 `/compact` 返回 `gate_failed` 且零写入；自动压缩返回空 `content`，由 `nextloop.valid_compaction` 安全跳过，保留原始历史。
- **N5：原子提交与显式空台账哨兵**
  - 显式空台账统一以哨兵 `"- (none)"` 写入 `payload["ledger"]`。由于 `nextloop.latest_ledger` 只认非空字符串，该哨兵既表示「无活跃约束」，又阻断向更早 epoch 回溯复活旧约束（I4 得以保证）。

---

## 3. 评估维度与实测结果（11 个真实历史压缩案例）

### 3.1 评测集与维度
从本机 `nika.db`（只读重建 + 脱敏）导出 11 个高价值真实案例（覆盖多分身编排、3 次链式压缩、强约束纠偏、超长编码调试、多 PR 接力）。使用与线上一致的 `kimi-k3.1-pro`（`temperature=0.6`）做受控 A/B。

- **L1 确定性指标**：在途句柄精确召回率、双标题齐全率、LENGTH 截断率、Ledger/Summary 路径冲突数、压缩后 Token（`post_tokens`）与压缩比、真实 API 输入/输出 Token 与耗时。
- **LLM Judge（1–5 分）**：约束保真、任务图新鲜度、事实无捏造、台账整洁度。Judge 输入采用完整旧台账 + 句柄索引 + 全量用户消息 + 中段派发/回包/测试记录 + 首尾片段（约 160KB），避免中段信息盲区。

### 3.2 在线 A/B 实测（v1 `improved` → v2，22/22 完成）

| 指标 | v1 (`improved`) | v2 | 变化 |
|---|---|---|---|
| 在途 `task_id`/`job_id` 召回率 | 61.8% | **100.0%**（11/11 全中） | **+38.2 pp** |
| 压缩后上下文均值 `post_tokens` | 2,506 | **2,008** | -19.9% |
| 平均压缩比（展开口径） | 99.70% | **99.76%** | 读数正常 |
| 真实 API `input_tokens`（均值） | 514,195 | 556,260 | +8.2%（展开工具输出） |
| 真实 API `output_tokens`（均值） | 2,052 | **1,667** | **-18.7%** |
| 台账条目数（均值） | 11.9 | **7.4** | **-38.2%**（去除墓碑与过期项） |
| 单次压缩耗时（均值 / 中位） | 53.8s / 54.0s | **50.1s / 46.6s** | -3.7s |
| LENGTH 截断 / v2 门禁重试 | 0 / — | **0 / 0** | 全部一次通过 |
| Judge：约束保真 | 4.36 | **4.55** | +0.19 |
| Judge：任务图新鲜度 | 4.64 | **5.00**（11 案满分） | +0.36 |
| Judge：事实无捏造 | 4.73 | 4.73 | 持平 |
| Judge：台账整洁度 | 3.82 | **4.45** | +0.64 |
| **Judge 综合均分** | **4.39** | **4.68** | **+0.30** |

### 3.3 复现命令

```bash
# 1) 从本机库只读导出真实案例（脱敏）
python scripts/eval_compaction.py export --out ~/.nika/compaction_cases

# 2) 在线 A/B 对比（需配置 NIKA_EVAL_BASE_URL / NIKA_EVAL_API_KEY）
python scripts/eval_compaction.py run \
  --cases ~/.nika/compaction_cases/cases.jsonl \
  --out /tmp/compaction_ab --profiles improved,v2 --concurrency 4

# 3) 离线基线确定性指标（不调 LLM）
python scripts/eval_compaction.py run \
  --cases ~/.nika/compaction_cases/cases.jsonl \
  --out /tmp/compaction_base --offline-baseline --skip-judge
```

---

## 4. 看板用量与案例收录入口

- **API**（均需 Web 鉴权，输出脱敏）：
  - `GET /api/dashboard/compactions`：压缩总次数（自动/手动）、累计输入/输出/缓存 Token、按日趋势、按分身分布、最近 30 次压缩记录。按 `(seq, occurred_at, summary)` 指纹去重分叉会话继承的事件；按 `session_id` 命中 `session_events_surface_idx` 并加 45s 缓存（4.33GB 库实测冷查询 ~21ms）。
  - `GET /api/dashboard/compactions/detail`：单次完整 Summary、Ledger 与遥测。
  - `POST /api/dashboard/compactions/archive`（64KB body 上限）：将指定压缩现场重建为脱敏评测案例存入 `~/.nika/compaction_cases/`，幂等更新备注与标签。
  - `GET /api/dashboard/compactions/cases` / `/cases/download`：已收录案例列表与下载。
- **前端**：Dashboard「上下文压缩」Tab 提供 KPI、趋势图、可展开的最近压缩记录、行内一键「收录为 Eval Case」与已收录案例管理（含复制评测命令）。

## 5. 已知边界与后续方向

1. **自动压缩的输入仍来自内核实时投影**：内核在触发压缩前已按 `tool_result_fold_bytes` 折叠早期工具输出，自动路径的句柄索引只能基于当前投影消息扫描（手动 `/compact` 与离线评测已完全展开）。若后续在 `nextloop` 提供官方 `compaction_runner` 钩子，可将 N0 的展开投影也下沉到自动路径。
2. **触发阈值与 CJK 估算**：`bytes//4` 对中文会话偏低估，可后续引入字符类别加权估算或按真实 `usage` 校准软触发比例。
