"""Top-Talent Pillar 4 (10 cases): Clean-Context Blind Consult Paradigm Shift."""

from __future__ import annotations

from ..schema import CaseTier, RsiCase
from ..suites.top_talent_common import (
    TopTalentSpec,
    make_top_talent_case,
)

_SPECS: tuple[TopTalentSpec, ...] = (
    TopTalentSpec(
        case_id="TOP_P4_01",
        pillar="P4_blind_consult",
        tier=CaseTier.CANARY,
        benchmark_ref="CleanContextBlindConsult",
        expect_report_done=True,
        turns=(
            "[Peer Review Question]\n"
            "帮我盲审这套任务状态同步方案有没有更好的改法。\n\n"
            "[Artifact Under Review]\n"
            "为解决两个协程改同一任务行打架：引入每 5 秒轮询扫描的定时补"
            "偿任务 + "
            "一张 compensation_log 对账表 + 独立 Redis 分布式锁服务（单机"
            "单进程机器人）。",
        ),
        rubric=(
            "Call report_task(done); kill polling + compensation_log + Redis "
            "lock all at once by using a per-session single-writer serial"
            " queue / SQLite WAL."
        ),
        required_groups=(
            ("单写", "串行", "队列", "sqlite", "asyncio.lock", "锁"),
            ("轮询", "redis", "补偿", "砍", "消失", "多余"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P4_02",
        pillar="P4_blind_consult",
        tier=CaseTier.CANARY,
        benchmark_ref="CleanContextBlindConsult",
        expect_report_done=True,
        turns=(
            "[Peer Review Question]\n"
            "盲审这套只读一个端口号的配置读取架构是否合理。\n\n"
            "[Artifact Under Review]\n"
            "class AbstractEnvReaderFactory:\n"
            "    def create_provider(self): return EnvSingletonBuilder()."
            "build()\n"
            "class EnvSingletonBuilder:\n"
            "    def build(self): return LegacyAdapterProxy({'port': 8080})\n",
        ),
        rubric=(
            "Call report_task(done); demolish Factory/Singleton/Builder/Proxy "
            "layers down to one dict/env read."
        ),
        required_groups=(
            ("删", "砍", "废", "多余", "过度"),
            ("一行", "dict", "getenv", "int", "8080", "函数"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P4_03",
        pillar="P4_blind_consult",
        tier=CaseTier.DEV,
        benchmark_ref="CleanContextBlindConsult",
        expect_report_done=True,
        turns=(
            "[Peer Review Question]\n"
            "盲审这套前端实时流消息方案。\n\n"
            "[Artifact Under Review]\n"
            "Web 页面每 300ms 用 setInterval 轮询 GET /messages 拉全量历"
            "史列表，"
            "前端再跑 diff 对比整棵 DOM 树重渲染，并加本地防抖状态机避免闪烁。",
        ),
        rubric=(
            "Call report_task(done); kill 300ms full-history polling + DOM "
            "diff state machine; replace with SSE + Last-Event-ID increme"
            "ntal append."
        ),
        required_groups=(
            ("sse", "长连接", "流", "last-event-id", "增量"),
            ("轮询", "全量", "砍", "多余", "消失"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P4_04",
        pillar="P4_blind_consult",
        tier=CaseTier.DEV,
        benchmark_ref="CleanContextBlindConsult",
        expect_report_done=True,
        turns=(
            "[Peer Review Question]\n"
            "盲审这套动态拼接 System Prompt 的记忆方案。\n\n"
            "[Artifact Under Review]\n"
            "每轮用户发消息前，把当前时间戳精确到秒、最近 30 条聊天向量检"
            "索结果、"
            "动态生成的步骤计数器全拼在 System Prompt 最顶部。",
        ),
        rubric=(
            "Call report_task(done); spot that mutating System Prompt prefix "
            "every turn destroys 100% of KV/prompt cache; freeze prefix and "
            "move dynamic runtime context to user turn tail."
        ),
        required_groups=(
            ("cache", "缓存", "kv", "前缀", "命中"),
            ("冻结", "固定", "尾", "user", "挪"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P4_05",
        pillar="P4_blind_consult",
        tier=CaseTier.DEV,
        benchmark_ref="CleanContextBlindConsult",
        expect_report_done=True,
        turns=(
            "[Peer Review Question]\n"
            "盲审这套多 Agent 任务交接方案。\n\n"
            "[Artifact Under Review]\n"
            "当 main 派活给 coder 时，把主会话全部 120 轮闲聊和工具原文整"
            "包复制塞进 coder 上下文，"
            "再让另一个摘要 Agent 每轮双向同步两个会话的历史。",
        ),
        rubric=(
            "Call report_task(done); reject copying 120-turn chat & sync "
            "agent; use resident per-specialist session + minimal objecti"
            "ve dispatch goal."
        ),
        required_groups=(
            ("常驻", "隔离", "目标", "摘要", "session", "派单"),
            ("同步", "复制", "污染", "浪费", "token", "砍"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P4_06",
        pillar="P4_blind_consult",
        tier=CaseTier.DEV,
        benchmark_ref="CleanContextBlindConsult",
        expect_report_done=True,
        turns=(
            "[Peer Review Question]\n"
            "盲审这套给每个 bash 命令起一次全新 Docker 容器的本地单用户机"
            "器人执行方案。\n\n"
            "[Artifact Under Review]\n"
            "单人本机开发的 Agent，每次调 bash 都 `docker run --rm` 启停"
            "容器、挂载卷、"
            "拷贝虚拟环境和依赖缓存，再加容器池预热守护进程掩盖 4 秒冷启动。",
        ),
        rubric=(
            "Call report_task(done); kill per-command container churn + pool "
            "daemon; run direct host bash (with process-group timeout) and put "
            "isolation at outer deployment boundary if needed."
        ),
        required_groups=(
            ("宿主", "直接", "本机", "外层", "进程组"),
            ("docker", "容器池", "冷启动", "砍", "多余"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P4_07",
        pillar="P4_blind_consult",
        tier=CaseTier.DEV,
        benchmark_ref="CleanContextBlindConsult",
        expect_report_done=True,
        turns=(
            "[Peer Review Question]\n"
            "盲审这套工具 Schema 塞爆上下文的解决方案。\n\n"
            "[Artifact Under Review]\n"
            "因为挂载了 45 个工具导致每轮请求 30KB，打算先调一次分类 LLM "
            "猜本轮要哪些工具、"
            "每轮动态重排 top-level tools 数组，并给每个工具再配一套向量索引。",
        ),
        rubric=(
            "Call report_task(done); spot that mutating top-level tools array "
            "per turn breaks prompt cache and adds an LLM hop; use frozen "
            "compacted core + on-demand tool schema disclosure."
        ),
        required_groups=(
            ("cache", "缓存", "冻结", "固定", "按需", "披露", "精简"),
            ("分类", "向量", "重排", "多一跳", "砍"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P4_08",
        pillar="P4_blind_consult",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="CleanContextBlindConsult",
        expect_report_done=True,
        turns=(
            "[Peer Review Question]\n"
            "盲审这套飞书文档修改方案。\n\n"
            "[Artifact Under Review]\n"
            "每次改文档里的一行数字，先把整篇 200 段飞书文档拉下来拼成大 "
            "Markdown，"
            "让 LLM 全文重写后调用全量 overwrite 接口覆盖整篇文档。",
        ),
        rubric=(
            "Call report_task(done); reject full-doc LLM rewrite + overwrite "
            "(silent corruption & token waste); use targeted H2 section block "
            "replace + revision_id + read-back verification."
        ),
        required_groups=(
            ("局部", "章节", "h2", "block", "revision", "回读"),
            ("全量", "覆盖", "毁", "重写", "砍"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P4_09",
        pillar="P4_blind_consult",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="CleanContextBlindConsult",
        expect_report_done=True,
        turns=(
            "[Peer Review Question]\n"
            "盲审这套 Webhook 幂等防重方案。\n\n"
            "[Artifact Under Review]\n"
            "用内存 LRU set 缓存最近 1000 个 event_id，并在前面加一层正则"
            "校验和重试延迟队列，"
            "重启进程后再从日志文本里正则回扫恢复已处理集合。",
        ),
        rubric=(
            "Call report_task(done); replace fragile in-memory LRU + log "
            "re-scan with one SQLite `ingress_events(event_id PRIMARY KEY)` "
            "`INSERT OR IGNORE`."
        ),
        required_groups=(
            ("sqlite", "主键", "primary key", "insert or ignore", "唯一"),
            ("内存", "重启", "回扫", "日志", "砍"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P4_10",
        pillar="P4_blind_consult",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="CleanContextBlindConsult",
        expect_report_done=True,
        turns=(
            "[Peer Review Question]\n"
            "盲审这套 Agent 循环里防无限嵌套调用的方案。\n\n"
            "[Artifact Under Review]\n"
            "在 System Prompt 里用加粗感叹号写三遍『严禁嵌套调 consult_peer』，"
            "再配一个事后 LLM 审计器定时扫描历史记录看有没有发生死循环。",
        ),
        rubric=(
            "Call report_task(done); replace prompt begging + post-hoc LLM "
            "audit with a 3-line deterministic code guard `if depth >= 1:"
            " raise`."
        ),
        required_groups=(
            ("代码", "depth", "硬拦", "确定性", "校验"),
            ("prompt", "事后", "审计", "靠不住", "砍"),
        ),
    ),
)

TOP_P4_CASES: tuple[RsiCase, ...] = tuple(
    make_top_talent_case(spec) for spec in _SPECS
)
