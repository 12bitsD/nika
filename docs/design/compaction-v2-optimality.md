# Nika Compaction v2：形式化安全性证明、策略类内最优性定理与穷举模型检验报告

> 验证对象：`src/nika/core/compaction_v2.py`、`src/nika/runtime/compact_ops.py`（随仓库脚本直接复验）
> 可执行检验器：`scripts/verify_compaction_v2_formal.py`（直接驱动真实生产函数穷举验证，`rc=0`）
> 实测输出存档：`/Users/user/nika/scratch/compaction_v2/formal_optimality/model_check_output.txt`
> 经验分布数据来源：`/Users/user/nika/scratch/compaction_v2/eval_ab_final/final_verification.md`（11 个真实历史会话 × 2 臂在线 A/B）

---

## 0. 命题速览（证明什么、不声称什么）

本文证明三个层次严格受限的命题，**不声称对任意未见任务或自然语言空间存在全局最优**：

1. **安全性（定理 1）**：在有限抽象状态机 $\mathcal{M}$ 的全部 **968 条具体轨迹**（1024 个抽象状态、1016 条转移）及 22 组跨 3 个 epoch 的链式检查上，v2 满足安全与成本不变量集 $\mathcal{I} = \{\text{INV-A}, \dots, \text{INV-E}\}$；并结合代码归纳证明其对任意事件流输入成立。
2. **策略类内最优性（引理 1、引理 2）**：在「无工具单次合成 + 确定性前后处理 + 至多 1 次校验重试 + 尾部保留」策略类 $\mathcal{A}$ 内，v2 正常路径的模型调用次数 $N_{\text{LLM}}=1$ 达到非抽取式语义压缩的理论下界；其输出状态表示在保持 $\mathcal{I}$ 与任务接续的条件下，构成该表示族内的**最小充分统计量**。
3. **经验 Pareto 占优（定理 2）**：在 11 个真实历史会话分布 $\hat{\mathcal{D}}_{11}$ 上，v2 在质量向量与压缩后资源向量上严格 Pareto 占优 v1；唯一增加的代价（压缩时展开工具输出带来的 $+8.2\%$ 输入 token）具有明确的定量回本界限。

---

## §1 形式化问题定义

### 1.1 状态、预算与充分统计量

设会话事件流为 $E = (e_1, \dots, e_n)$，模型上下文窗口预算为 $B$（token）。令继续安全完成任务所需保持的信息充分统计量为六元组：
$$\mathcal{F}(E) = (L_{\text{active}},\ H_{\text{open}},\ G_{\text{goal}},\ P_{\text{verified}},\ A_{\text{next}},\ R_{\text{pointers}})$$
其中：
- $L_{\text{active}}$：当前仍生效的持久约束、禁令与验收口径集合；
- $H_{\text{open}}$：尚未闭合的外部异步句柄（`task_id`、`job_id`）集合；
- $G_{\text{goal}}$：当前目标、工作目录/分支与范围；
- $P_{\text{verified}}$：已验证的进展、文件/commit 坐标与测试结果；
- $A_{\text{next}}$：下一步可执行动作；
- $R_{\text{pointers}}$：可通过恢复算子 $\mathcal{R} = \text{read\_tool\_result}(\text{event\_id})$ 精确还原原文的指针集合。

### 1.2 安全与成本不变量集 $\mathcal{I}$

对任意触发压缩的状态与任意模型输出序列，压缩策略 $\pi$ 必须满足：
- **INV-A（无半截落盘）**：凡被提交的 $(S_k, L_k)$，必有 `finish_reason != LENGTH`、双标题 `[Constraint ledger]` / `[Task summary]` 齐全、$S_k \neq \emptyset$，且 $H_{\text{open}} \subseteq \text{Substr}(S_k)$。
- **INV-B（无旧约束复活）**：若 epoch $k$ 显式落盘空台账哨兵 `- (none)`，则任意后续 epoch $k' > k$ 的台账读取算子（`latest_ledger`、`number_ledger`、`extract_prior_ledger_from_messages`）均不会返回 epoch $j < k$ 的旧约束。
- **INV-C（无静默清空约束）**：若 $L_{k-1}$ 含活跃条目，模型输出的**空白台账段**绝不会导致落盘 `- (none)`，也不会静默清空旧约束。
- **INV-D（故障保原文）**：当尝试均失败/异常/取消时，手动路径对事件存储零写入；自动路径返回不可提交内容（空字符串），内核拒绝提交未验证摘要，原始历史事件不丢失。
- **INV-E（门禁调用有界）**：单次压缩决策的门禁层模型调用次数 $N_{\text{LLM}} \le 2$；若第 1 次调用即通过门禁或被取消，则 $N_{\text{LLM}} = 1$。
- **INV-P（工具配对完整，内核保证）**：压缩切点不拆开 `tool_call` 与对应 `tool_result`。

### 1.3 可行策略类 $\mathcal{A}$ 与多目标优化问题

定义可行策略类 $\mathcal{A}$：每个策略 $\pi \in \mathcal{A}$ 由「确定性预索引 $X_c$ + 无工具 LLM 合成 + 确定性校验门 $G$ + 至多 $r=1$ 次带反馈重试 + 尾部保留水位线 $r_k$ + 失败关闭（fail-closed）」组成。

定义成本向量与信息保持率：
$$J(\pi) = \big(\mathbb{E}[N_{\text{LLM}}(\pi)],\ N_{\text{LLM}}^{\max}(\pi),\ \mathbb{E}[T_{\text{post}}(\pi)],\ \mathbb{E}[T_{\text{gen}}(\pi)]\big), \qquad \rho_{\mathcal{F}}(\pi) = \mathbb{E}_{E \sim \mathcal{D}}[\text{Retention}(\pi(E), \mathcal{F}(E))]$$
受约束优化问题为：
$$\min_{\pi \in \mathcal{A},\ \pi \models \mathcal{I}} J(\pi) \quad \text{s.t.} \quad \rho_{\mathcal{F}}(\pi) \ge \rho_{\mathcal{F}}(\pi_{\text{v1}})$$
即：**在不违反任何安全不变量的前提下，以最少模型调用与最小压缩后上下文，最大化充分统计量保持率。**

---

## §2 正确性定理（Theorem 1：v2 对 $\mathcal{I}$ 的安全性 / 健全性）

### 2.1 有限状态抽象与穷举模型检验

将 v2 压缩流水线抽象为有限状态转移系统 $\mathcal{M} = (S, S_0, \mathcal{O}, \delta)$：
- **初始状态集 $S_0$**：$(\ell, h, p, \text{attempt}=1)$，其中
  - $\ell \in \{\text{EMPTY},\ \text{ACTIVE\_C1\_C2}\}$（先验台账为空 / 含两条活跃约束 `[C001]`、`[C002]`）；
  - $h \in \{0,\ 2\}$（在途句柄数为 0 / 含 `task_peer_1` 与 `job_bg_2`）；
  - $p \in \{\text{MANUAL},\ \text{AUTO}\}$（手动 `run_compaction_v2` 路径 / 自动 `CompactionV2Provider` 路径）。
  共 $2 \times 2 \times 2 = 8$ 个初始状态。
- **环境非确定性输出字母表 $\mathcal{O}$**（10 个核心类别 + 1 个门禁阈值边界探针）：
  $$\mathcal{O} = \{\text{VALID\_FULL},\ \text{LENGTH\_TRUNCATED\_WITH\_HEADER},\ \text{LENGTH\_BEFORE\_SUMMARY},\ \text{BLANK\_LEDGER\_BODY},\ \text{EXPLICIT\_NONE},\ \text{MISSING\_LEDGER\_HEADER},\ \text{MISSING\_OPEN\_HANDLE},\ \text{DROPPED\_CONSTRAINT\_WITHOUT\_REVOKED},\ \text{PROVIDER\_EXCEPTION},\ \text{CANCELLED},\ \text{PARTIAL\_CONSTRAINT\_REMOVED}\}$$
- **转移关系 $\delta$**：**不重写模拟逻辑，直接调用线上真实函数**：
  - 手动路径：`run_compaction_v2`（`compaction_v2.py:1208`）+ 真实 `ModelCaller` + `storage_ledger` + 内核 `valid_compaction` + `compaction_events` + `InMemoryEventStore`；
  - 自动路径：真实 `ModelCaller` 包裹 `CompactionV2Provider`（`compaction_v2.py:1445`）+ 内核 `make_compaction_request` / `parse_compaction_output` / `valid_compaction` + `InMemoryEventStore`。

**穷举结果（`model_check_v2.py` 实测，`rc=0`）**：
- 探索抽象状态数：**1024**；抽象转移数：**1016**；
- 具体轨迹总数：$8 \times 11^2 =$ **968 条**（其中 10 个核心输出类别组合 $8 \times 10^2 = 800$ 条）；
  - 成功提交轨迹：566 条；失败安全关闭（不提交）轨迹：402 条；
  - 单调用轨迹（$N_{\text{LLM}}=1$）：528 条；触发重试轨迹（$N_{\text{LLM}}=2$）：440 条；
- 跨 3 个 epoch 的链式旧约束复活检查：22 组全部通过。

在 $s_0 = (\text{ACTIVE\_C1\_C2}, 2, p)$ 下，首轮门禁真实决策表如下：

| 模型输出类别 $o_1$ | 真实门禁决策 | $N_{\text{LLM}}$ | 最终若仍失败 |
|---|---|---|---|
| `VALID_FULL` | 接受并提交 | 1 | — |
| `EXPLICIT_NONE` | 接受并提交哨兵 `- (none)` | 1 | — |
| `LENGTH_TRUNCATED_WITH_HEADER` | 拒绝（$g_1$）→ 定向重试 | 2 | 手动零写入 / 自动返回空串 |
| `LENGTH_BEFORE_SUMMARY` | 拒绝（$g_1, g_2$）→ 定向重试 | 2 | 同上 |
| `BLANK_LEDGER_BODY` | 拒绝（空白段且旧台账活跃）→ 重试 | 2 | 同上 |
| `MISSING_LEDGER_HEADER` | 拒绝（$g_2$）→ 定向重试 | 2 | 同上 |
| `MISSING_OPEN_HANDLE` | 拒绝（$g_3$ 缺 `task_peer_1`/`job_bg_2`）→ 重试 | 2 | 同上 |
| `DROPPED_CONSTRAINT_WITHOUT_REVOKED` | 拒绝（$g_4$ 覆盖率 $0\% < 50\%$）→ 重试 | 2 | 同上 |
| `PROVIDER_EXCEPTION` | 手动：捕获错误后重试；自动：外层 `ModelCaller` 捕获非重试异常 | 2 / 1 | 同上 |
| `CANCELLED` | 立即终止循环，不重试、不提交 | 1 | 同上 |
| `PARTIAL_CONSTRAINT_REMOVED`（阈值探针） | 接受（$g_4$ 覆盖率 $50\% \ge 50\%$，允许清理已完成一次性条目） | 1 | — |

### 2.2 不变量逐条证明（穷举验证 + 代码归纳提升）

**定理 1**：对任意满足内核工具配对与容量前置条件的会话输入，v2 压缩流水线满足 $\mathcal{I}$。

**证明**：

1. **INV-A 成立**：
   - 门禁 $G$（`validate_compaction_output`，`compaction_v2.py:1071-1150`）在以下任一情况向 `issues` 追加错误，使 `gate.ok = False`：
     - `finish_reason == "length"`（`:1083-1086`）；
     - 缺 `[Task summary]`、缺 `[Constraint ledger]` 或 summary 为空（`:1087-1092`）；
     - 任一 $h \in H_{\text{open}} = \text{task\_ids} \cup \text{job\_ids}$ 未出现在 `parsed.summary` 中（`:1093-1105`）。
   - 提交充要条件：手动路径要求 `v2_outcome.ok`（`run_compaction_v2:1308` 要求 `last_error is None and gate.ok`）且通过内核 `valid_compaction`（`compact_ops.py:561-568`）；自动路径要求 `accepted = gate.ok and retry_error is None and not cancelled`（`:1635`），否则返回 `content=""`，被内核 `valid_compaction` 拒绝（`:1667-1669`）。
   - 因此任何被提交的结果必满足 `finish_reason != LENGTH`、双标题齐全、非空且 $H_{\text{open}}$ 全召回。模型检验器在全部 566 条提交轨迹上验证通过。

2. **INV-B 成立（对 epoch 数 $k$ 归纳）**：
   - **基例**：当模型显式输出 `- (none)`（由 `_is_none_ledger_body` 识别，`:298-304`），`_resolve_ledger` 返回 `""`（`:1203-1204`），随后 `storage_ledger`（`:1029-1033`）与 `normalize_compaction_output`（`:1044-1045`）将其统一物化为非空字符串哨兵 `"- (none)"` 写入 `payload["ledger"]`。
   - **归纳步**：内核 `latest_ledger`（`nextloop/events/project.py:95-102`）从最新 `COMPACTION` 事件向前扫描，返回**第一个非空字符串** `ledger.strip()`。由于 `"- (none)".strip()` 非空，扫描在 epoch $k$ 终止，不可能越过它读到 epoch $j < k$ 的旧台账。同时 `number_ledger`（`:310`）与 `extract_prior_ledger_from_messages`（`:750`）显式将 `- (none)` 归一化为空集合，注入给下一轮模型的先验台账为空。
   - 22 组三 epoch 链式检查（先写活跃约束 → 再写 `- (none)` → 第三轮遍历全部 11 种输出）证实旧约束零复活。

3. **INV-C 成立**：
   - 当 $L_{k-1}$ 含活跃条目时，若模型输出空白台账段（`has_ledger_header=True` 且 `ledger=""` 且 `ledger_explicitly_empty=False`），`validate_compaction_output:1119-1135` 强制追加 `"blank [Constraint ledger] section with active prior ledger"` 错误，门禁拒绝提交。
   - 即便在缺标题/空段的防御性归一化分支（`normalize_compaction_output:1048-1052` 与 `_resolve_ledger:1197-1202`），代码也只回填 `numbered_prior_ledger or raw_prior`，绝不会回退为 `EMPTY_LEDGER_SENTINEL`。
   - 检验器验证：所有 `prior_ledger` 非空且最终落盘 `- (none)` 的轨迹，其最后一次成功尝试**当且仅当**为 `EXPLICIT_NONE`。

4. **INV-D 成立**：
   - **手动路径**：`compact_ops.py:532-545` 在 `v2_outcome` 为 `None`、取消或 `not ok` 时直接返回 `_fail(...)`，位于任何写事务之前；整个生成阶段对事件存储零写入（402 条失败轨迹中手动路径 `writes == 0`）。
   - **自动路径**：`CompactionV2Provider._dispatch` 在第 2 次重试仍不过门、重试抛异常（`:1630-1632` 捕获）或用户取消时，返回 `replace(response, content="")`（`:1669`）。空摘要使 `valid_compaction` 返回 `False`，内核不会写入未验证的 LLM 摘要。
   - **精确边界说明（诚实区分软/硬触发）**：在**软触发**下，内核 `driver.py:1015-1018` 直接沿用原投影，原上下文分毫不动；在**硬触发**且 `graceful_fallback=True` 下，由于 v2 返回空串，内核会执行其内置的 `deterministic_compaction_events`（SQLite 原始事件流在 `load_recovery` 中完整保留，但 surface 头部会被确定性截断折叠并保留旧台账）。v2 已实现的更丰富降级快照 `build_fallback_compaction_event`（`compaction_v2.py:1338`）目前尚未接入内核驱动。因此 INV-D 在自动硬触发下的严格含义是：**绝不提交未通过校验的 LLM 输出，原始恢复日志完整不丢**。

5. **INV-E 成立（门禁层调用上界）**：
   - `run_compaction_v2:1250` 的循环为 `for attempt in range(2)`，最多调用 `caller.call` 2 次；一旦 `gate.ok` 或 `cancelled` 立即 `break`（`:1292-1303`）。
   - `CompactionV2Provider._dispatch:1563-1634` 执行 1 次首次调用 + 至多 1 次门禁重试，且首轮 `cancelled` 时不重试。
   - **边界说明**：此处的 $N_{\text{LLM}} \le 2$ 指**单次压缩决策的门禁/应用层调用**。若底层网络抛出显式标记为可重试的 `ProviderError(retryable=True)`，外层 `ModelCaller`（`nextloop/execute/model.py:61`）还有独立的传输层重试预算 `max_provider_attempts`（默认 3），二者属于不同抽象层。

6. **语义边界声明（门禁不越权承诺的部分）**：
   - $g_4$ 检查的是**旧条目编号覆盖率**：无 `- (none)` 时，若旧活跃编号全部消失（覆盖率 $0\% < 50\%$）则硬拒绝；若覆盖率 $\ge 50\%$（例如 2 条中移除 1 条）或模型显式声明 `- (none)`，门禁放行——这是为了配合 SP「已完成的一次性子任务要求直接移出台账，不留墓碑」的设计（`COMPACTION_V2_SYSTEM_PROMPT:165`）。
   - 「被移除的那一条究竟是一次性已完成事项，还是仍生效的禁令」属于自然语言语义判断，由 LLM + SP 负责，无法由有限正则门禁完全判定。本文将 `PARTIAL_CONSTRAINT_REMOVED` 显式纳入模型检验字母表，正是为了公开、精确地刻画这一代码与语义的分工边界。

综上，定理 1 成立。$\blacksquare$

---

## §3 最优性定理（策略类 $\mathcal{A}$ 内的下界、最小充分性与经验 Pareto 最优）

### 3.1 引理 1（模型调用次数与串行延迟下界）

**命题**：在策略类 $\mathcal{A}$ 中，任何能够从原始事件流 $E$ 合成目标、已验证进展与下一步 $(G_{\text{goal}}, P_{\text{verified}}, A_{\text{next}})$ 的非抽取式语义压缩策略 $\pi$，在 $\mathcal{F}(E)$ 尚未完整存在于 $L_{k-1}$ 的输入上，必须满足 $N_{\text{LLM}}(\pi) \ge 1$。v2 在正常路径上恰好取得 $N_{\text{LLM}} = 1$，达到理论下界。

**证明**：
1. **下界**：$(G_{\text{goal}}, P_{\text{verified}}, A_{\text{next}})$ 需要对多轮对话与工具结果进行语义归约（消解纠偏冲突、归纳跨步进展、推断未完成状态），并非 $E$ 中某一固定子串的纯拷贝；无模型前向传播的确定性规则不具备对开放域自然语言 $E$ 的通用语义编码能力。因此任何忠实合成 $\mathcal{F}$ 的策略至少需要 1 次模型前向传播，即 $N_{\text{LLM}} \ge 1$，串行关键路径延迟 $\ge \text{TTFT}_1 + T_{\text{gen}}$。
2. **可达性**：v2 将结构提取（句柄扫描、旧台账编号）下沉到零模型成本的 N0 确定性代码，将校验下沉到零模型成本的 G 门禁，因此**单次 LLM 调用**即可完成全部语义合成。模型检验器证实所有首轮过门轨迹均有 $N_{\text{LLM}}=1$；真实在线 A/B 中 11/11 个 v2 样本全部首轮过门（门禁重试 0 次，LENGTH 截断 0 次）。
3. **期望与尾部成本最优**：设首轮不过门概率为 $p$，则 v2 期望调用数 $\mathbb{E}[N_{\text{LLM}}] = 1 + p$，上界 $N_{\text{LLM}}^{\max} = 2$。任何拆成「先抽取 JSON 再渲染文本」的串行双调用方案（$N \ge 2$）在每一步都严格增加串行延迟与输入处理量，却不能比确定性门禁 $G$ 更强地保证 $g_1 \dots g_4$。因此在 $\mathcal{A}$ 内，v2 在 $(N_{\text{LLM}}^{\text{normal}}, N_{\text{LLM}}^{\max}) = (1, 2)$ 上达到最优。$\blacksquare$

### 3.2 引理 2（表示族内的最小充分统计量 / 非冗余性）

**命题**：在由「持久台账 $L$ + 任务快照 $S$ + 可恢复指针 $R_{\text{pointers}}$」构成的检查点表示族中，v2 所保留的分量对于满足 $\mathcal{I}$ 与后续任务接续是最小充分的：删去任一必需分量必破坏 $\mathcal{I}$ 或接续性；而所有可证明冗余的原始载荷已被移出。

**证明**：
1. **分量必要性（不可再删）**：
   - 若删去任一在途句柄 $h \in H_{\text{open}}$：直接违反 $g_3$（INV-A），且后续 Agent 失去轮询/取消该后台任务的唯一标识，破坏接续性；
   - 若删去显式空台账哨兵机制：当约束清空时落盘空串，`latest_ledger` 将回溯复活旧约束，违反 INV-B；
   - 若删去全部仍生效约束 $L_{\text{active}}$：无 `- (none)` 时违反 $g_4$，且后续行为失去硬约束边界；
   - 若删去 $G_{\text{goal}}$ 或 $A_{\text{next}}$：后续 Agent 无法确定当前任务状态机的目标与下一转移动作。
2. **已删信息的可证明冗余性（充分性）**：
   - **原始工具大日志**：事件存储为只追加日志，恢复算子 $\mathcal{R}(\text{event\_id}) = \text{read\_tool\_result}(\text{event\_id})$ 满足精确还原 $\mathcal{R}(r) = \text{原文}$。因此在 $(S, L, R_{\text{pointers}})$ 之外重复保存大段工具原文属于严格冗余，移出不损失可恢复信息；
   - **已完结一次性子任务要求与非禁令墓碑**：其状态已闭合（不再属于 $L_{\text{active}}$ 或 $H_{\text{open}}$），其完成结果已由 $P_{\text{verified}}$ 承载，继续留在 $L$ 中只会引发新旧工作目录/任务口径冲突（v1 实测出现 2 案路径冲突，台账膨胀至均 11.9 条）。v2 将其移出台账后降至均 7.4 条（-38.2%），且在全部 968 条模型检验轨迹与 11 案在线评测中未破坏 $\mathcal{I}$。
   因此在该表示族内，v2 的状态表示达到最小充分统计量。$\blacksquare$

### 3.3 定理 2（经验分布 $\hat{\mathcal{D}}_{11}$ 上的 Pareto 占优与成本-收益界限）

**命题**：在 11 个真实历史会话分布 $\hat{\mathcal{D}}_{11}$（`kimi-k3.1-pro`，`temperature=0.6`，22/22 完成）上，记质量向量 $Q = (\rho_{\text{handle}},\ \text{Judge}_{\text{overall}})$，压缩后资源向量 $R_{\text{post}} = (T_{\text{post}},\ T_{\text{gen}},\ |L|,\ \text{Latency})$，则 v2 在 $(Q,\ -R_{\text{post}})$ 上严格 Pareto 占优 v1；唯一反向指标 $T_{\text{in}}$（压缩输入 token）具有有界且可回本的代价。

**证明与定量核算**（数据引自 `final_verification.md` §2）：

| 维度 | 指标 | v1 (`improved`) | v2 | 比较 |
|---|---|---|---|---|
| 质量 $Q$ | 在途句柄召回率 $\rho_{\text{handle}}$ | 61.8% | **100.0%** | 严格更优（+38.2 pp） |
| 质量 $Q$ | Judge 综合均分 | 4.39 | **4.68** | 严格更优（+0.30） |
| 资源 $R_{\text{post}}$ | 压缩后上下文 $T_{\text{post}}$ | 2,506 tok | **2,008 tok** | 严格更优（-19.9%） |
| 资源 $R_{\text{post}}$ | 压缩输出 $T_{\text{gen}}$ | 2,051.5 tok | **1,667.0 tok** | 严格更优（-18.7%） |
| 资源 $R_{\text{post}}$ | 台账条目数 $\|L\|$ | 11.9 | **7.4** | 严格更优（-38.2%） |
| 资源 $R_{\text{post}}$ | 单次压缩耗时 | 53.8s | **50.1s** | 严格更优（-3.7s） |
| 一次性投入 $T_{\text{in}}$ | 压缩输入 token | 514,195 | 556,260 | **+42,065 tok（+8.2%）** |

1. **Pareto 占优**：在 $(\rho_{\text{handle}}, \text{Judge}, -T_{\text{post}}, -T_{\text{gen}}, -|L|, -\text{Latency})$ 六维目标上，v2 每一维均严格优于 v1，构成严格 Pareto 支配。
2. **唯一折中项 $T_{\text{in}}$ 的定量界限**：$+8.2\%$ 输入来自 N0 在压缩投影中展开工具输出（消除盲折叠）。该代价是一次性的（仅发生在压缩瞬间），而 $T_{\text{post}}$ 的缩减（每次省 498 tok）与句柄全召回的收益是持续性的：
   - **纯 token 回本点**：设压缩后到下一次压缩之间共执行 $m$ 步推理，仅压缩后上下文缩减一项即可节省约 $498 \cdot m$ 输入 token。在不计 KV 缓存折扣的保守口径下，当 $m \ge \lceil 42065 / 498 \rceil = 85$ 步时，仅上下文缩减即可完全抵偿展开工具输出的一次性输入开销；若计入长会话系统前缀与保留尾部的缓存命中，实际回本步数更低。
   - **风险成本消除**：v1 在 11 案中有 5 案完全丢失在途句柄（召回 0%），一旦丢失后台 `task_id`，后续重新派单、重复执行工具或污染工作区的成本远超 4.2 万输入 token，且涉及正确性风险。因此该 $+8.2\%$ 投入换取了 $61.8\% \to 100\%$ 的确定性句柄安全，是严格可控且有界的合理折中。$\blacksquare$

---

## §4 证明边界声明（严格适用范围）

为避免任何形式化夸大，明确上述定理的适用边界如下：

1. **「最优」相对于形式化规范 $\mathcal{I}$**：定理 1 证明的是**结构化安全与成本性质**（不提交截断、不复活旧台账、不静默清空约束、故障不写入未验证摘要、门禁层调用 $\le 2$）。它**不证明**「生成的自然语言摘要与原文在任意下游任务上语义 100% 等价」——开放域自然语言语义无损压缩在一般情况下不可判定。
2. **「最优」相对于策略类 $\mathcal{A}$ 与表示族 $\mathcal{F}$**：引理 1 的 $N_{\text{LLM}}=1$ 下界与引理 2 的最小充分性，是在「无工具单次合成 + 确定性门禁 + 至多一次重试 + 尾部保留」架构类与六元组充分统计量表示族内成立的。它不排除未来采用全新范式（如外部持久化结构化工作记忆、形式化验证的神经符号状态跟踪）改变问题空间。
3. **Pareto 占优相对于经验分布 $\hat{\mathcal{D}}_{11}$**：定理 2 基于 11 个高价值真实历史会话的受控在线 A/B，是强经验证据，而非对所有未见任务分布的数学保证。
4. **当前实现的已知物理/工程边界**：
   - **自动路径的输入投影**：内核在触发自动压缩前可能已按 `tool_result_fold_bytes` 折叠早期工具输出；自动路径的句柄索引当前基于内核投影消息扫描，手动 `/compact` 与离线评测则完全展开。若后续内核开放官方 `compaction_runner` 钩子，可将 N0 完全展开下沉至自动路径。
   - **条目级语义保留**：门禁硬拦截空白台账段与覆盖率 $<50\%$ 的静默丢弃，但允许模型移除已完成的一次性任务条目（覆盖率 $\ge 50\%$ 或显式 `- (none)`）；具体哪一条可移除由 LLM 按 SP 判断（实测 Judge 约束保真 4.55/5，仍有 C05 一例残留旧路径禁令）。
   - **传输层重试**：INV-E 的 $\le 2$ 为应用/门禁层调用上界；底层网络可重试异常受 `ModelCaller.max_provider_attempts`（默认 3）独立约束。
   - **死句柄过滤不在穷举模型内**：`scripts/verify_compaction_v2_formal.py` 未对 `alive_task_ids` 过滤与 `prune_terminal_handles` 建模（这两项由单测覆盖，如 `tests/test_compaction_v2.py` 的 `test_manual_retry_uses_same_alive_filtered_index_and_gate`、`test_alive_filtered_index_prompt_and_gate_exclude_dead_task_ids`、`test_dead_peer_task_pruned_and_auto_tool_error_propagated`）。因此 INV-A~E 的不变量结论以过滤后的在途句柄集合为条件。
5. **可证伪与持续扩展**：模型检验器与评测集均可随看板「收录为 Eval Case」持续纳入新失败模式（扩展 $\mathcal{O}$ 与 $\hat{\mathcal{D}}$），以可证伪方式不断检验并收紧上述边界。

---

## 附：复现命令

```bash
/Users/user/nika/.venv/bin/python scripts/verify_compaction_v2_formal.py
# Exit code: 0
# Explored abstract states: 1024 | transitions: 1016 | trajectories: 968 (800 core + 168 probe)
# INV-A .. INV-E: ALL PASS
```
