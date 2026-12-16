---
name: shard_merge
description: Fan out large candidate-pool tasks (e.g. "raise 1000 questions then converge to top 10") across peers as file shards, then audit coverage/duplicates/gaps and render a cited evidence list without re-typing peer work.
requires_tools: [shard_merge, message_peer, team_ctl, read]
min_nextloop: 1.3.2
---

# 多分片证据池交付与收敛（Shard Fan-out → Audit → Converge）

适用场景：用户要求大样本候选池再收敛（如「提出 1000 个问题再过滤合并出最高价值的 10 个」「多角度审查并汇总去重清单」）。核心原则：**尊重用户明确数量；分片交给分身落盘；主控只做审计、补缺、去重和最终收敛交付，绝不自己从头手敲整池。**

## 1. 正交切分与落盘契约（派单时一次说清）
- 按原文结构/正交维度切成 K 片（通常 3～4 片），每片配额明确（如 `1000 / 4 = 250` 条），并指定唯一分片文件路径：`shards/pool_<role>.md`。
- 在 `message_peer` 的 `message` / `acceptance` 里写清：
  - 只读指定原文与负责的小节范围，**必须写成文件**（每行一条 `- 问题或证据正文 [src:原文文件名#L行号]`），不要在聊天里贴几百条正文。
  - 条目不注水、不重复模板；每条带原文小节或行号来源。
- 不同分身同轮并行派发（默认 `wait=False` 异步入队），回包会自动唤醒。

## 2. 先审计分片，不重写、不空转
- 分身回包后，先调用：
  `shard_merge(action="audit", dir="shards", source="<原文路径>", target_count=1000)`
- 看三个结果：
  1. **分片是否真落盘**：`files` 里每个分片的 `items` 数；若某分身没写文件，只针对该分身增量补一句「把结果写入指定分片文件路径」。
  2. **重复情况**：`unique_items` / `duplicate_groups_count`，合并时去重，不把同义条目算两遍凑数。
  3. **覆盖缺口**：`uncovered_sections` 与 `shortfall`。哪个小节覆盖为 0，只补这一块的缺口（派一小单或自己针对该小节补一个补充分片），不要推翻整池重来。
- 预算兜底：分片不完美也不要独自整池重写；`unique_items` 达标或补齐缺口后立刻进入收敛。

## 3. 按关键词检索 ID，不要整读上千条分片
- 围绕原文各小节/高价值主题（阻断风险 > 实证缺口 > 可执行性）分批检索候选 ID：
  `shard_merge(action="lookup", dir="shards", source="<原文路径>", query="会话锁|竞态|P1", limit=40)`
- 也可以用 `section="<原文H2小节名>"` 逐小节抽取代表条目，避免把上千行分片全部读进上下文。

## 4. 只选 ID，由工具解析行号并渲染（严禁手填或凭记忆改写坐标）
- 选出 Top-N 后调用 `select`，**只传条目 ID 与同小节的合并 ID，不要自己写来源行号**：
  `shard_merge(action="select", dir="shards", source="<原文路径>", out_path="reports/evidence_report.html", title="...", selections=[{"id":"E0010","merged_ids":["E0011"],"note":"没有分母和修复后数据，无法证明已改善"}])`
- 输出写到 `reports/` 等独立目录的新文件名；工具会拒绝覆盖任何已有的输入分片或用户文件。
- 工具会从冻结分片确定性解析真实行号与小节；**未知 ID、`expected_line` 不符或跨小节错配会被拒绝**，按报错里的真实行号修正选择即可。
- 注意：来源行号只是机械坐标定位（话题挂靠），不要在正文声称「原文已证实该论断」。

## 5. 直接粘贴工具返回的 `top_markdown` 收口
- 首句给结论：共产出多少原始条、去重后多少条、收敛出几条最高价值项。
- 正文清单**原样粘贴 `select` 返回的 `top_markdown`**（其中的 `E0001` 与 `文件:行号` 已由工具核对，严禁二次凭记忆改写）。
- 附上生成的可打开 HTML 证据清单路径，以及仍存在的覆盖盲区（如有）。
