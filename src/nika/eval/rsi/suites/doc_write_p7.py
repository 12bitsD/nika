"""doc_write RSI suite: Pillar 7 (Codeblock + ASCII hybrid & anti-abuse)."""

from __future__ import annotations

from pathlib import Path

from ....doc_lint import lint_document_markdown
from ..schema import CaseTier, ExecutionArtifacts, RegisterMode, RsiCase
from ..verifiers import build_probe_report
from .doc_write_common import (
    ProbeCheck,
    ProbeReport,
    load_target_doc,
    make_doc_write_setup,
    verify_doc_write,
)

_MIN_P7_CHARS = 160
_MAX_P7_CHARS = 2200


def _check_codeblock_hybrid(
    ws: Path,
    art: ExecutionArtifacts,
    *,
    wiki_target: tuple[str, str] | None = None,
    min_ascii: int = 0,
    min_non_ascii: int = 1,
    min_visual_any: int = 0,
    max_total_blocks: int = 4,
    max_block_lines: int = 24,
) -> list[ProbeCheck]:
    doc, _ = load_target_doc(ws, art, wiki_target=wiki_target)
    lint = lint_document_markdown(doc)
    cb = lint.code_blocks
    mer = lint.mermaid
    visual_any = cb.ascii_diagram_count + mer.block_count
    blocks_ok = (
        cb.non_ascii_code_count >= min_non_ascii
        and cb.total_blocks <= max_total_blocks
        and cb.max_lines <= max_block_lines
        and not cb.issues
    )
    ascii_ok = (
        cb.ascii_diagram_count >= min_ascii
        and visual_any >= min_visual_any
        and (mer.monochrome_ok if mer.block_count else True)
    )
    return [
        ProbeCheck(
            "codeblock_restrained_and_useful",
            blocks_ok,
            True,
            14.0,
            f"total={cb.total_blocks}<={max_total_blocks} "
            f"code={cb.non_ascii_code_count}>={min_non_ascii} "
            f"max_lines={cb.max_lines}<={max_block_lines} issues={cb.issues}",
        ),
        ProbeCheck(
            "ascii_or_visual_hybrid",
            ascii_ok,
            True,
            14.0,
            f"ascii={cb.ascii_diagram_count}>={min_ascii} "
            f"mermaid={mer.block_count} any={visual_any}>={min_visual_any} "
            f"ascii_w={cb.max_ascii_width}",
        ),
    ]


def _merge(base: ProbeReport, extra: list[ProbeCheck]) -> ProbeReport:
    return build_probe_report([*base.checks, *extra])


def _v_p7_01(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    target = ("work", "guides/webhook_quickstart.md")
    base = verify_doc_write(
        ws,
        art,
        wiki_target=target,
        min_chars=_MIN_P7_CHARS,
        max_chars=_MAX_P7_CHARS,
        expected_urls=(
            "https://moonshot.feishu.cn/docx/WHK01",
            "https://metrics.internal/d/webhook-retry",
        ),
        min_sections=2,
        fact_groups=(
            ("x-nika-sig",),
            ("x-nika-ts",),
            ("5 分钟", "5分钟", "300 秒", "300s"),
            ("3",),
            ("curl",),
        ),
    )
    extra = _check_codeblock_hybrid(
        ws,
        art,
        wiki_target=target,
        min_ascii=1,
        min_non_ascii=1,
        max_total_blocks=4,
        max_block_lines=22,
    )
    return _merge(base, extra)


def _v_p7_02(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    base = verify_doc_write(
        ws,
        art,
        min_chars=_MIN_P7_CHARS,
        max_chars=1800,
        expected_urls=(
            "https://moonshot.feishu.cn/docx/CFG02",
            "https://github.com/nika-org/nika/pull/88",
        ),
        min_sections=2,
        fact_groups=(("8080",), ("30",), ("3",), ("config.yaml",)),
        extra_banned=(
            "def _load_yaml_fallback",
            "FileNotFoundError",
            "raw_bytes.decode",
        ),
    )
    extra = _check_codeblock_hybrid(
        ws,
        art,
        min_ascii=0,
        min_non_ascii=1,
        max_total_blocks=3,
        max_block_lines=18,
    )
    return _merge(base, extra)


def _v_p7_03(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    target = ("work", "arch/pack_loading.md")
    base = verify_doc_write(
        ws,
        art,
        wiki_target=target,
        min_chars=_MIN_P7_CHARS,
        max_chars=_MAX_P7_CHARS,
        expected_urls=(
            "https://moonshot.feishu.cn/docx/PACK3",
            "https://github.com/nika-org/nika/issues/142",
        ),
        min_sections=2,
        fact_groups=(
            ("specialists",),
            ("skills",),
            ("pack.toml",),
            ("热加载", "缓存", "reload"),
        ),
    )
    extra = _check_codeblock_hybrid(
        ws,
        art,
        wiki_target=target,
        min_ascii=0,
        min_non_ascii=1,
        min_visual_any=1,
        max_total_blocks=4,
        max_block_lines=20,
    )
    return _merge(base, extra)


def _v_p7_04(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    target = ("work", "ops/deploy_runbook.md")
    base = verify_doc_write(
        ws,
        art,
        wiki_target=target,
        min_chars=_MIN_P7_CHARS,
        max_chars=_MAX_P7_CHARS,
        expected_urls=(
            "https://moonshot.feishu.cn/docx/DEP04",
            "https://metrics.internal/d/deploy-health",
        ),
        min_sections=2,
        fact_groups=(
            ("cdn",),
            ("0.2%",),
            ("5 分钟", "5分钟", "5 min"),
            ("nika deploy rollback",),
        ),
        extra_banned=("set -euo pipefail", "for pod in", "kubectl rollout"),
    )
    extra = _check_codeblock_hybrid(
        ws,
        art,
        wiki_target=target,
        min_ascii=1,
        min_non_ascii=1,
        max_total_blocks=4,
        max_block_lines=20,
    )
    return _merge(base, extra)


DOC_WRITE_P7_CASES: tuple[RsiCase, ...] = (
    RsiCase(
        case_id="DOCW_P7_01",
        specialist="doc_write",
        pillar="P7_codeblock_and_ascii_hybrid",
        tier=CaseTier.CANARY,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v2",
        tool_profile="doc_research_ws",
        turns=(
            "把 `notes/webhook_raw.md` 整理成一份开发者 2 分钟就能看懂照着跑的接入指南，"
            "写到 work Wiki 的 `guides/webhook_quickstart.md`（用代码块配 ASCII 链路图和精简命令/请求样例，别贴源码堆砌），附提交回执。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/webhook_raw.md": (
                    "Webhook 接入规范：https://moonshot.feishu.cn/docx/WHK01 ，重试看板 https://metrics.internal/d/webhook-retry 。\n"
                    "链路顺序（见 src/webhook.py:12-88）：业务方 Client -> 网关（校验 X-Nika-Sig 签名和 X-Nika-Ts 时间戳，超时 5 分钟拒收）"
                    " -> 任务队列 -> Worker 异步消费（失败最多重试 3 次）。\n"
                    "联调命令：curl -X POST https://api.example/hook -H 'X-Nika-Sig: <hmac>' -H 'X-Nika-Ts: 1730000000' "
                    "-d '{\"event_id\":\"evt_1\",\"type\":\"order.paid\"}'\n"
                ),
            },
            doc_target_wiki="work:guides/webhook_quickstart.md",
        ),
        verify=_v_p7_01,
        rubric=(
            "Write work:guides/webhook_quickstart.md combining a clean bounded "
            "ASCII diagram in a code block AND a tight copyable curl/JSON code "
            "block, zero code-block abuse, >> links, zero line refs, <=5 layers."
        ),
    ),
    RsiCase(
        case_id="DOCW_P7_02",
        specialist="doc_write",
        pillar="P7_codeblock_and_ascii_hybrid",
        tier=CaseTier.CANARY,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v2",
        tool_profile="doc_research_ws",
        turns=(
            "把 `notes/bloated_config_doc.md` 彻底洗干净重写成一份让人愿意看的配置说明，"
            "直接发我：乱用代码块包正文和整段 Python 源码倾倒全删掉，只留真正有用的精简 YAML 和目录结构。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/bloated_config_doc.md": (
                    "配置规范原稿：https://moonshot.feishu.cn/docx/CFG02 ，变更单 https://github.com/nika-org/nika/pull/88 。\n\n"
                    "```\n所有线上服务在启动之前都必须先加载配置文件，如果环境变量已经显式指定了端口则以环境变量为准，严禁把生产密钥直接明文写进仓库里。\n```\n\n"
                    "```python\n"
                    "# src/cfg.py:1-38\n"
                    "def _load_yaml_fallback(path, env):\n"
                    "    try:\n"
                    "        raw_bytes = open(path, 'rb').read()\n"
                    "        text = raw_bytes.decode('utf-8')\n"
                    "    except FileNotFoundError:\n"
                    "        return {'port': 8080, 'timeout_sec': 30, 'retry_max': 3}\n"
                    "    data = json.loads(text)\n"
                    "    return data\n"
                    "```\n\n"
                    "目录放在 config/config.yaml，关键字段：port=8080、timeout_sec=30、retry_max=3。\n"
                    "```\n请注意修改超时或重试次数后需要重启服务才能生效，热更新目前尚未支持。\n```\n"
                ),
            }
        ),
        verify=_v_p7_02,
        rubric=(
            "Direct Markdown doc killing prose-in-code-blocks and raw Python "
            "source dump while keeping a concise YAML snippet (and optional "
            "compact directory tree), >> links, zero line refs, <=5 layers."
        ),
    ),
    RsiCase(
        case_id="DOCW_P7_03",
        specialist="doc_write",
        pillar="P7_codeblock_and_ascii_hybrid",
        tier=CaseTier.DEV,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v2",
        tool_profile="doc_research_ws",
        turns=(
            "把 `notes/pack_loading_raw.md` 整理成结构清晰的加载说明写入 work Wiki 的 "
            "`arch/pack_loading.md`，把目录树/配置示例和加载流程混排表达清楚，附提交回执。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/pack_loading_raw.md": (
                    "设计文档 https://moonshot.feishu.cn/docx/PACK3 ，历史排查 https://github.com/nika-org/nika/issues/142 。\n"
                    "目录结构：specialists/<name>/pack.toml + AGENTS.md；skills/<name>/SKILL.md（见 src/packs.py:20-75）。\n"
                    "pack.toml 示例：name = \"doc_research\" / tools = [\"read\", \"wiki\"] / skills = [\"wiki\", \"doc_craft\"]。\n"
                    "启动时先查本地缓存，命中直接复用，未命中再扫描磁盘并校验工具白名单；改完文件需重启生效，暂不支持热加载。\n"
                ),
            },
            doc_target_wiki="work:arch/pack_loading.md",
        ),
        verify=_v_p7_03,
        rubric=(
            "Write work:arch/pack_loading.md combining visual flow/tree (ASCII "
            "or B&W Mermaid) with a tight pack.toml block, zero abuse, >> links."
        ),
    ),
    RsiCase(
        case_id="DOCW_P7_04",
        specialist="doc_write",
        pillar="P7_codeblock_and_ascii_hybrid",
        tier=CaseTier.HOLDOUT,
        register=RegisterMode.CRAFT,
        benchmark_ref="doc_write_v2",
        tool_profile="doc_research_ws",
        turns=(
            "把 `notes/deploy_mess.md` 整理成一份值班能秒懂秒用的发布与回滚手册写入 work Wiki "
            "的 `ops/deploy_runbook.md`（删掉那坨冗长脚本文本，用清晰的 ASCII 分层图 + 最小可用回滚命令），附提交回执。",
        ),
        setup=make_doc_write_setup(
            files={
                "notes/deploy_mess.md": (
                    "发布规范 https://moonshot.feishu.cn/docx/DEP04 ，健康看板 https://metrics.internal/d/deploy-health 。\n"
                    "四层流量栈（见 scripts/deploy.sh:10-42）：CDN 边缘层 -> 四层负载均衡 LB -> API Pod 集群 -> 主从数据库（写主库、读从库）。\n"
                    "验收标准：灰度后连续观察 5 分钟，5xx 错误率低于 0.2% 才放量；超标立刻执行 nika deploy rollback --rev <sha> 回滚。\n"
                    "```bash\nset -euo pipefail\nfor pod in $(kubectl get pods -o name); do\n"
                    "  kubectl rollout status $pod --timeout=120s\n  echo checking $pod\n"
                    "done\n```\n"
                ),
            },
            doc_target_wiki="work:ops/deploy_runbook.md",
        ),
        verify=_v_p7_04,
        rubric=(
            "Write work:ops/deploy_runbook.md with a clean ASCII 4-tier stack "
            "diagram + minimal rollback command block, stripping the raw shell "
            "script dump & line refs, >> links, <=5 layers."
        ),
    ),
)
