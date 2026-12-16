---
name: formal-verify
description: Use when asked to formally verify a workflow, prove state-machine or UI invariants, simplify a link, or fix concurrency/protocol bugs without patch accretion.
requires_tools: []
---

# Formal Verify · 分级验证与防假证手册

## 1. 先分档，再决定花多少预算
| 档位 | 典型任务 | 必做动作 | 停机上限 |
|---|---|---|---|
| **高风险** | 存储事务、权限/沙箱、并发异步、核心 FSM | 半页不变式卡 + 驱动生产代码的穷举 BFS/属性测试 + ≥1 个变异体自检 | 评审 ≤3 轮 |
| **中风险** | 多步工作流、含 LLM 节点、跨组件交互 | 半页不变式卡 + 关键路径反例测试（全部带 `assert`） | 评审 ≤2 轮 |
| **低风险 / 文档** | 本地样式/文案、小 UI 修复、课件/HTML 精简 | 1~3 个先红后绿单测；文档锁区 diff + 锚点/定义顺序扫描 | 1 轮收敛，禁造数千态 BFS |

## 2. 三类建模模板
- **A 档 · 代码 / 协议 / 状态**：纯函数 `step(state, event)`；不变式挑「配对完整、终态吸收、单飞互斥、合法输入零改动（保 KV 缓存）、显式用户操作不被晚到的异步结果覆盖」。**先检查哪一层丢了字段**：若上游事件有 `(turn, step, id)` 而下游扁平消息丢了 `(turn, step)`，必须在上游配对，禁止在下游嗅探正文猜归属。
- **B 档 · 含 LLM 的工作流**：画 `CodeNode → LLMNode → GateNode` 契约图。**代码节点证确定性质**（`finish_reason != LENGTH`、ID 集合守恒、显式空集合不复活旧值、输入不被预折叠致盲）；**LLM 节点语义只能做留出集 Eval**，严禁宣称数学证明语义最优。
- **C 档 · HCI / 文档 / 教学**：
  - HCI：核对「界面可见提示 → 用户预期 → 真实后果」，检查焦点隔离与跨 tab 可见性。
  - 教学/文档：检查「符号定义先于首次使用、口诀/结论单源一致、承载时空/拓扑关系的示意图保留（最简 = 认知成本最低 ≠ 字数最少）、改写时锁区字节一致」。

## 3. 五条反失真铁律
1. **禁玩具模型**：验证脚本必须 `import` 生产模块；异步 UI 至少覆盖「晚到响应 vs 用户显式点击」「快速切换会话」交错。
2. **禁空真证明**：至少注入一个旧 bug 变异体，证明测试会红；全绿但没杀过变异体不算证完。
3. **禁裸 print 探针**：所有反例脚本必须含 `assert` / 非零退出码。
4. **禁数学包装**：没跑 Z3 就不许写 Z3 已证；没证明自动机极小性就不许写「最小 DFA 下界」；没拟合权重就不许写「定理 1–3 ∎」。结论分 `[PROVED-DET]` / `[TRACE-VERIFIED]` / `[EVAL-EMPIRICAL]` 三级。
5. **防补丁堆叠**：同一问题改到第 3 版还在加 if/else 或正文嗅探，说明修错了信息层，回到上游重构。

## 4. 回执透出格式
`formal: <states/checked> | <passed>/<total> inv | <killed>/<total> mutants | unmodeled=<未覆盖入口/假设>`
