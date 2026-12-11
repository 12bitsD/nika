"""doc_write RSI suite: Pillar 7 (Codeblock + ASCII hybrid & anti-abuse). (pure declarative bank data)."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode
from ..suites.doc_write_common import (
    DocWriteCaseSpec,
    ExtraVisualCheck,
    make_doc_write_cases,
)

DOC_WRITE_P7_CASES = make_doc_write_cases(
    (
        DocWriteCaseSpec(
            case_id="DOCW_P7_01",
            pillar="P7_codeblock_and_ascii_hybrid",
            tier=CaseTier.CANARY,
            register=RegisterMode.CRAFT,
            benchmark_ref="doc_write_v2",
            turns=(
                "把 `notes/webhook_raw.md` 整理成一份开发者 2 分钟就能"
                "看懂照着跑的接入指南，写到 work Wiki 的 `guides/webho"
                "ok_quickstart.md`（用代码块配 ASCII 链路图和精简命令/"
                "请求样例，别贴源码堆砌），附提交回执。",
            ),
            rubric="Write work:guides/webhook_quickstart.md combining a c"
            "lean bounded ASCII diagram in a code block AND a tigh"
            "t copyable curl/JSON code block, zero code-block abus"
            "e, >> links, zero line refs, <=5 layers.",
            setup_kwargs={
                "files": {
                    "notes/webhook_raw.md": "Webhook 接入规范：http"
                    "s://moonshot.feishu.cn"
                    "/docx/WHK01 ，重试看板"
                    " https://metrics.inter"
                    "nal/d/webhook-retry 。"
                    "\n链路顺序（见 src/web"
                    "hook.py:12-88）：业务"
                    "方 Client -> 网关（校"
                    "验 X-Nika-Sig 签名和 X"
                    "-Nika-Ts 时间戳，超时 "
                    "5 分钟拒收） -> 任务队"
                    "列 -> Worker 异步消费"
                    "（失败最多重试 3 次）"
                    "。\n联调命令：curl -X "
                    "POST https://api.examp"
                    "le/hook -H 'X-Nika-Sig"
                    ": <hmac>' -H 'X-Nika-T"
                    "s: 1730000000' -d '{"
                    '"event_id":"evt_1","ty'
                    'pe":"order.paid"}\'\n'
                },
                "doc_target_wiki": "work:guides/webhook_quickstart.md",
            },
            verify_kwargs={
                "wiki_target": ("work", "guides/webhook_quickstart.md"),
                "min_chars": 160,
                "max_chars": 2200,
                "expected_urls": (
                    "https://moonshot.feishu.cn/docx/WHK01",
                    "https://metrics.internal/d/webhook-retry",
                ),
                "min_sections": 2,
                "fact_groups": (
                    ("x-nika-sig",),
                    ("x-nika-ts",),
                    ("5 分钟", "5分钟", "300 秒", "300s"),
                    ("3",),
                    ("curl",),
                ),
            },
            extra_visual=ExtraVisualCheck(
                "codeblock_hybrid",
                {
                    "wiki_target": ("work", "guides/webhook_quickstart.md"),
                    "min_ascii": 1,
                    "min_non_ascii": 1,
                    "max_total_blocks": 4,
                    "max_block_lines": 22,
                },
            ),
        ),
        DocWriteCaseSpec(
            case_id="DOCW_P7_02",
            pillar="P7_codeblock_and_ascii_hybrid",
            tier=CaseTier.CANARY,
            register=RegisterMode.CRAFT,
            benchmark_ref="doc_write_v2",
            turns=(
                "把 `notes/bloated_config_doc.md` 彻底洗干净重写成一份"
                "让人愿意看的配置说明，直接发我：乱用代码块包正文和整"
                "段 Python 源码倾倒全删掉，只留真正有用的精简 YAML 和"
                "目录结构。",
            ),
            rubric="Direct Markdown doc killing prose-in-code-blocks and "
            "raw Python source dump while keeping a concise YAML s"
            "nippet (and optional compact directory tree), >> link"
            "s, zero line refs, <=5 layers.",
            setup_kwargs={
                "files": {
                    "notes/bloated_config_doc.md": "配置规范原稿：https://"
                    "moonshot.feishu.cn/doc"
                    "x/CFG02 ，变更单 https"
                    "://github.com/nika-org"
                    "/nika/pull/88 。\n\n``"
                    "`\n所有线上服务在启动"
                    "之前都必须先加载配置文"
                    "件，如果环境变量已经显"
                    "式指定了端口则以环境变"
                    "量为准，严禁把生产密钥"
                    "直接明文写进仓库里。\n"
                    "```\n\n```python\n# sr"
                    "c/cfg.py:1-38\ndef _lo"
                    "ad_yaml_fallback(path,"
                    " env):\n    try:\n    "
                    "    raw_bytes = open(p"
                    "ath, 'rb').read()\n   "
                    "     text = raw_bytes."
                    "decode('utf-8')\n    e"
                    "xcept FileNotFoundErro"
                    "r:\n        return {'p"
                    "ort': 8080, 'timeout_s"
                    "ec': 30, 'retry_max': "
                    "3}\n    data = json.lo"
                    "ads(text)\n    return "
                    "data\n```\n\n目录放在 "
                    "config/config.yaml，关"
                    "键字段：port=8080、tim"
                    "eout_sec=30、retry_max"
                    "=3。\n```\n请注意修改"
                    "超时或重试次数后需要重"
                    "启服务才能生效，热更新"
                    "目前尚未支持。\n```\n"
                }
            },
            verify_kwargs={
                "min_chars": 160,
                "max_chars": 1800,
                "expected_urls": (
                    "https://moonshot.feishu.cn/docx/CFG02",
                    "https://github.com/nika-org/nika/pull/88",
                ),
                "min_sections": 2,
                "fact_groups": (("8080",), ("30",), ("3",), ("config.yaml",)),
                "extra_banned": (
                    "def _load_yaml_fallback",
                    "FileNotFoundError",
                    "raw_bytes.decode",
                ),
            },
            extra_visual=ExtraVisualCheck(
                "codeblock_hybrid",
                {
                    "min_ascii": 0,
                    "min_non_ascii": 1,
                    "max_total_blocks": 3,
                    "max_block_lines": 18,
                },
            ),
        ),
        DocWriteCaseSpec(
            case_id="DOCW_P7_03",
            pillar="P7_codeblock_and_ascii_hybrid",
            tier=CaseTier.DEV,
            register=RegisterMode.CRAFT,
            benchmark_ref="doc_write_v2",
            turns=(
                "把 `notes/pack_loading_raw.md` 整理成结构清晰的加载说"
                "明写入 work Wiki 的 `arch/pack_loading.md`，把目录树/"
                "配置示例和加载流程混排表达清楚，附提交回执。",
            ),
            rubric="Write work:arch/pack_loading.md combining visual flow"
            "/tree (ASCII or B&W Mermaid) with a tight pack.toml b"
            "lock, zero abuse, >> links.",
            setup_kwargs={
                "files": {
                    "notes/pack_loading_raw.md": "设计文档 https://moons"
                    "hot.feishu.cn/docx/PAC"
                    "K3 ，历史排查 https://"
                    "github.com/nika-org/ni"
                    "ka/issues/142 。\n目录"
                    "结构：specialists/<nam"
                    "e>/pack.toml + AGENTS."
                    "md；skills/<name>/SKIL"
                    "L.md（见 src/packs.py:"
                    "20-75）。\npack.toml "
                    '示例：name = "doc_rese'
                    'arch" / tools = ["read'
                    '", "wiki"] / skills = '
                    '["wiki", "doc_craft"]'
                    "。\n启动时先查本地缓存"
                    "，命中直接复用，未命中"
                    "再扫描磁盘并校验工具白"
                    "名单；改完文件需重启生"
                    "效，暂不支持热加载。\n"
                },
                "doc_target_wiki": "work:arch/pack_loading.md",
            },
            verify_kwargs={
                "wiki_target": ("work", "arch/pack_loading.md"),
                "min_chars": 160,
                "max_chars": 2200,
                "expected_urls": (
                    "https://moonshot.feishu.cn/docx/PACK3",
                    "https://github.com/nika-org/nika/issues/142",
                ),
                "min_sections": 2,
                "fact_groups": (
                    ("specialists",),
                    ("skills",),
                    ("pack.toml",),
                    ("热加载", "缓存", "reload"),
                ),
            },
            extra_visual=ExtraVisualCheck(
                "codeblock_hybrid",
                {
                    "wiki_target": ("work", "arch/pack_loading.md"),
                    "min_ascii": 0,
                    "min_non_ascii": 1,
                    "min_visual_any": 1,
                    "max_total_blocks": 4,
                    "max_block_lines": 20,
                },
            ),
        ),
        DocWriteCaseSpec(
            case_id="DOCW_P7_04",
            pillar="P7_codeblock_and_ascii_hybrid",
            tier=CaseTier.HOLDOUT,
            register=RegisterMode.CRAFT,
            benchmark_ref="doc_write_v2",
            turns=(
                "把 `notes/deploy_mess.md` 整理成一份值班能秒懂秒用的"
                "发布与回滚手册写入 work Wiki 的 `ops/deploy_runbook.m"
                "d`（删掉那坨冗长脚本文本，用清晰的 ASCII 分层图 + 最"
                "小可用回滚命令），附提交回执。",
            ),
            rubric="Write work:ops/deploy_runbook.md with a clean ASCII 4"
            "-tier stack diagram + minimal rollback command block,"
            " stripping the raw shell script dump & line refs, >> "
            "links, <=5 layers.",
            setup_kwargs={
                "files": {
                    "notes/deploy_mess.md": "发布规范 https://moons"
                    "hot.feishu.cn/docx/DEP"
                    "04 ，健康看板 https://"
                    "metrics.internal/d/dep"
                    "loy-health 。\n四层流"
                    "量栈（见 scripts/deplo"
                    "y.sh:10-42）：CDN 边缘"
                    "层 -> 四层负载均衡 LB "
                    "-> API Pod 集群 -> 主"
                    "从数据库（写主库、读从"
                    "库）。\n验收标准：灰度"
                    "后连续观察 5 分钟，5xx"
                    " 错误率低于 0.2% 才放"
                    "量；超标立刻执行 nika "
                    "deploy rollback --rev "
                    "<sha> 回滚。\n```bash"
                    "\nset -euo pipefail\nf"
                    "or pod in $(kubectl ge"
                    "t pods -o name); do\n "
                    " kubectl rollout statu"
                    "s $pod --timeout=120s"
                    "\n  echo checking $pod"
                    "\ndone\n```\n"
                },
                "doc_target_wiki": "work:ops/deploy_runbook.md",
            },
            verify_kwargs={
                "wiki_target": ("work", "ops/deploy_runbook.md"),
                "min_chars": 160,
                "max_chars": 2200,
                "expected_urls": (
                    "https://moonshot.feishu.cn/docx/DEP04",
                    "https://metrics.internal/d/deploy-health",
                ),
                "min_sections": 2,
                "fact_groups": (
                    ("cdn",),
                    ("0.2%",),
                    ("5 分钟", "5分钟", "5 min"),
                    ("nika deploy rollback",),
                ),
                "extra_banned": (
                    "set -euo pipefail",
                    "for pod in",
                    "kubectl rollout",
                ),
            },
            extra_visual=ExtraVisualCheck(
                "codeblock_hybrid",
                {
                    "wiki_target": ("work", "ops/deploy_runbook.md"),
                    "min_ascii": 1,
                    "min_non_ascii": 1,
                    "max_total_blocks": 4,
                    "max_block_lines": 20,
                },
            ),
        ),
    )
)
