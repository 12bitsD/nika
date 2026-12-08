---
name: doc_craft
description: Write crisp, human-first Wiki, Feishu, and Markdown documents people actually want to read: inline >> links, zero code line noise, deep concrete detail with plain first-mention concept glosses, restrained codeblock + ASCII hybrid, B&W minimalist semantic Mermaid diagrams, and MECE structure (<=5 layers).
requires_tools: [wiki]
min_nextloop: 1.1.0rc1
---

# Document Craft Playbook (让人想看的高可读文档铁律)

Apply these rules to EVERY document you write, rewrite, or update (Git Wiki, Feishu Docs, or direct Markdown docs). Goal: **3 seconds to grasp the skeleton, rich enough to act on without follow-up questions, zero clutter**.

## 1. Links Embedded as `>>` (Inline, Never Drop, Zero Exposed URLs)
- Embed every reference URL inline with `>>` right where it supports the sentence:
  - Preferred: `默认超时 30 秒，详见网关规范 [>>](https://moonshot.feishu.cn/docx/GW001)` or `[网关规范 >>](https://moonshot.feishu.cn/docx/GW001)`
- **Inline > standalone `## 参考资料`**: Whenever possible, embed links inside relevant sections instead of burning an extra H2 section just for links.
- **FORBIDDEN**: bare URLs (`https://...`, `<https://...>`), URL-as-label (`[https://...](url)`), links without `>>`, or silently dropping source URLs.

## 2. Zero Code Line-Number Noise & No Phantom File Chasing
- **FORBIDDEN inside finished documents**: code line refs (`src/foo.py:12-45`, `L12-L48`, `第 12-45 行`), unrequested private helper names (`_verify_hmac_slot`), raw tracebacks, or raw test logs.
- Verify truth in source code ONLY when that file exists locally. If a raw note cites a code path that does not exist in the workspace (`FileNotFoundError`), **stop searching immediately** and write cleanly from the provided notes.

## 3. Sufficient Granularity + Plain First-Mention Concept Glosses (写细 + 概念讲透)
- **Never over-compress concrete detail into empty slogans**: Keep EVERY exact threshold, number, timeout, retry rule, trigger condition, recovery rule, and boundary intact (e.g., write `1s -> 2s -> 4s 最多 3 次`, not `做好重试`).
- **Mandatory First-Mention Plain Gloss**: The FIRST time ANY technical, internal, or domain term appears (e.g., `WAL`, `幂等键`, `死信队列/DLQ`, `指数退避`, `HMAC`, `Worker`, `灰度`, `5xx`, `LB`, `Pod`, `HTTP 语义`, `半开熔断`, `影子流量`, `重放窗口`, `柔性降级`, `兜底缓存`, `写放大`, `游标/cursor`, `墓碑标记`, `热更新`), explain what it means in **one plain-Chinese phrase** right beside it:
  - Example: `WAL（预写日志：先顺序写磁盘再处理，防止服务崩溃丢数据）`
  - Example: `半开熔断（冷却期后先放一小批探针流量试水，全过才恢复）`
- **Plain, direct language**: Ban buzzwords (`赋能 / 抓手 / 闭环 / 颗粒度 / 维度 / 范式 / 底座 / 鲁棒性 / 异构 / 协同矩阵 / 全链路 / 显著提升 / 综上所述 / 值得注意的是 / 显而易见 / 需要指出的是 / 总体而言 / 由此可见`).

## 4. Structure People Want to Read (MECE 归类、≤5 层、3 秒扫完骨架)
- **Opening hook (1–2 lines)**: State what this doc solves + the bottom-line conclusion. NEVER repeat the bullets immediately below verbatim.
- **Hard ceiling — 2 to 5 `##` sections (sweet spot: 3–4) & ≤ 5 total layers**:
  - Merge 1-sentence rules into cohesive themes (e.g., `## 使用规则与安全`) instead of spawning 6 micro-H2 sections!
  - Ideal depth: 2–3 layers (`# Title → ## Informative Heading → - **Bold Lead**: detail`). Ban `######`.
- **Reader pull & visual rhythm**:
  - Use **informative human headings** (`怎么接入`、`触发条件与分级动作`、`出故障怎么止损`), never hollow filler (`背景概述`、`其他`).
  - **Zero wall of text**: Keep every prose paragraph ≤ 2–3 lines (~120 chars max; never > 250 chars unbroken).
  - Alternate short prose with **bold-lead bullets**, **compact 2–4 column tables** (ideal for thresholds, tiers, or field specs), **tight code blocks**, and **diagrams**.

## 5. Restrained Code Blocks + ASCII Diagrams Hybrid (会用代码块 + ASCII 混排，绝不滥用)
- **Use code blocks ONLY for high-value monospace content**: copyable CLI commands (`bash`), minimal config/schema snippets (`yaml`/`toml`/`json`), directory trees, or monochrome ASCII diagrams (`text`). Keep every block **tight (≤ 18 lines, 1–4 blocks per doc)** with a language tag.
- **FORBIDDEN code-block abuse**:
  - NEVER wrap ordinary Chinese prose or policy sentences in fenced code blocks;
  - NEVER dump 20+ lines of raw source code or boilerplate shell/Python scripts.
- **ASCII Diagrams inside ` ```text `**:
  - Ideal for layered stacks (`CDN -> LB -> API Pod -> DB`), linear pipelines (`Client -> Gateway -> Queue -> Worker`), directory trees (`├── └──`), or packet/checkpoint layouts.
  - Pure monochrome box-drawing (`┌─┐│└─┘`, `├── └──`, `──►`, `+---+`), **≤ 72 display columns wide** (so mobile/Feishu never wraps), ≤ 14 lines tall.
  - **Smart Hybrid**: Pair an ASCII stack/pipeline (or B&W Mermaid branching diagram) with a minimal runnable command or config/JSON snippet. Never draw the exact same flow twice in both ASCII and Mermaid!
````markdown
```text
┌────────┐   ┌────────────────┐   ┌───────┐   ┌────────────┐
│ Client │──►│ 网关(验签/5分) │──►│ Queue │──►│ Worker(x3) │
└────────┘   └────────────────┘   └───────┘   └────────────┘
```
````

## 6. B&W Minimalist Semantic Mermaid Diagrams (黑白极简语义图)
- Use ` ```mermaid ` when showing **multi-way decision branches, rollout/rollback gates, or state transitions** (3–7 crisp nodes). Skip Mermaid on tiny static docs (keep short docs compact).
- **Strict B&W Minimalist Styling**:
  - Always start with `%%{init: {'theme': 'neutral'}}%%`; **ZERO chromatic colors** (no red/blue/green/yellow/purple/colored hex).
  - Crisp single-line node labels (no `<br/>`).
- **Explicit Semantic Shape Combinations**:
  - `(["起点 / 终点 / 外部入口 / 告警"])` pill; `["动作 / 服务"]` box; `{"条件 / 判断?"}` diamond (for EVERY branch/rollback gate); `[("数据库 / 缓存 / Wiki")]` cylinder; `-->` main path, `-.->` fallback/rollback/alert.

## 7. Delivery Target & `[doc_lint]` Self-Check
- Target Wiki specified → `wiki(upsert)` + concise chat receipt with real `rev <sha>` (mention verified source file when asked).
- Target Feishu doc specified → `feishu_doc(replace_section|append)` + read-back verify + preserve untouched neighbor H2s verbatim.
- **No Wiki/Feishu target specified** → NEVER `bash` write local files; output the complete Markdown document directly in your reply.
- If a tool returns `[doc_lint: ...]`, fix every flagged item immediately and re-submit until clean.
