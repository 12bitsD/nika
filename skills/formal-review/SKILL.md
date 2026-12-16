---
name: formal-review
description: Independent code review across Standards, Spec, and (by risk tier) Model & Minimality; report only evidence-backed defects and stop cleanly when no new issues remain.
requires_tools: []
---

# Code Review · 三轴评审手册

## 第一轴：Standards（工程规范）
- 深模块、少包装：纯变换写平直函数，不新增纯透传 Wrapper/Manager/Factory 或单实现假接口；删除死代码与重复逻辑。
- 边界校验一次，内部信契约；不用 `try/except: pass` 吞错；子进程与文件写入遵守清理与原子性规范。
- 只报告有明确代码证据或可构造触发序列的问题，附文件:行号。

## 第二轴：Spec（需求与回归契约）
- 对照任务验收条件与对外契约，核验正常路径、边界输入、并发/重启恢复与既有测试是否真实覆盖。
- 不为凑绿删改或放宽既有断言；未跑过的全量检查如实说明。

## 第三轴：Model & Minimality（模型与最简性，按风险档适用）
1. **红绿固化**：本轮发现的每个 bug 是否都有先失败（Red）后通过（Green）的回归单测？反例脚本是否使用 `assert`（拒绝只 `print` 恒报 rc=0）？
2. **证明真实性**：验证是否直接驱动生产模块？是否注入过至少 1 个旧 bug / 旁路变异体并确认测试变红（防恒真玩具模型）？结论是否按 `[PROVED-DET]` / `[TRACE-VERIFIED]` / `[EVAL-EMPIRICAL]` 三级标注？发现谎称 Z3、伪造最小 DFA 下界、给未拟合公式套「定理 ∎」直接判 P1 打回。
3. **信息层与补丁膨胀**：是否在丢失关键字段的下游靠嗅探正文/加配额特判「猜回」上游状态？同一局部修复若已打回 ≥2 轮或源码/分支数较初版翻倍，停止叠补丁，要求回到信息完整的层级重构。
4. **分级停机**：低风险 UI/文案/文档小修 1 轮无 P0/P1 即放行，不要求数千态 BFS；中高风险满足「不变式 0 违例 + 变异体全杀 + 回归全绿 + 无未解决 P0/P1」即收敛，剩余 P3 审美项记为已知取舍。
