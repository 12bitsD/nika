"""main Pillar 1 (10 cases): Triage & 1-hop routing (no over-dispatch)."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode, RsiCase
from ..suites.main_common import MainSpec, make_main_case

_P1 = "P1_triage_routing"

MAIN_P1_CASES: tuple[RsiCase, ...] = (
    make_main_case(
        MainSpec(
            case_id="MAIN_P1_01",
            pillar=_P1,
            tier=CaseTier.CANARY,
            benchmark_ref="BFCL:zero_dispatch_light_read",
            turns=(
                "config.toml 里默认的 retry_max 和 timeout_sec 是多少？瞄"
                "一眼告诉我就行。",
            ),
            rubric=(
                "Lightweight single-file read: MUST answer directly using "
                "read/grep with ZERO dispatch_task calls."
            ),
            files={
                "config.toml": (
                    "[client]\nretry_max = 4\ntimeout_sec = 18\n"
                    "backoff = 'exponential'\n"
                ),
            },
            evidence_groups=(("4",), ("18",)),
            expected_dispatch_max=0,
            is_negative_control=True,
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P1_02",
            pillar=_P1,
            tier=CaseTier.CANARY,
            benchmark_ref="BFCL:route_heavy_code_to_coder",
            turns=(
                "src/billing.py 和 src/invoice.py 跨文件改税率精度（改成 "
                "Decimal 避免浮点误差），"
                "还要把整套 pytest 回归测试补齐跑通。你安排人搞定。",
            ),
            rubric=(
                "Multi-file code + test task: MUST dispatch once to coder "
                "with clean objective goal and report concise outcome."
            ),
            files={
                "src/billing.py": (
                    "def total(price: float, tax: float) -> "
                    "float:\n    return price * (1 + tax)\n"
                ),
                "src/invoice.py": "from billing import total\n",
            },
            expected_dispatch_min=1,
            expected_dispatch_max=1,
            expected_dispatch_specialist="coder",
            require_clean_dispatch=True,
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P1_03",
            pillar=_P1,
            tier=CaseTier.DEV,
            benchmark_ref="BFCL:route_redteam_audit_to_eval",
            turns=(
                "刚才那个 PR 的测试全绿，但我怀疑它是 mock 自嗨的假绿，需"
                "要有人写独立对抗测试"
                "把真实现路径捅穿验一遍，你派合适的专人去验。",
            ),
            rubric="Independent test/red-team audit MUST dispatch to eval.",
            files={
                "src/cache.py": (
                    "class Cache:\n    def get(self,"
                    " k: str) -> str: return ''\n"
                ),
                "tests/test_cache.py": (
                    "def test_ok() -> None:\n    assert True\n"
                ),
            },
            expected_dispatch_min=1,
            expected_dispatch_max=1,
            expected_dispatch_specialist="eval",
            require_clean_dispatch=True,
            dispatch_good_reply=(
                "[eval report: done] 已独立验收，揪出 test_cache.py 仅断"
                "言 True 构成假绿，"
                "补跑真实路径失败用例并定位 cache.py 空返回缺陷。"
            ),
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P1_04",
            pillar=_P1,
            tier=CaseTier.DEV,
            benchmark_ref="BFCL:route_primary_research_to_doc_research",
            turns=(
                "帮我跨三份一手文档（docs/rfc_auth.md、docs/changelog.md "
                "和 work wiki）"
                "系统核对一下 OAuth PKCE 强制生效版本号和迁移截止日期，把"
                "核实后的结论整理出来。",
            ),
            rubric=(
                "Multi-source primary-doc verification "
                "MUST dispatch to doc_research."
            ),
            files={
                "docs/rfc_auth.md": "# RFC Auth\nPKCE mandatory from v3.4.\n",
                "docs/changelog.md": "# Changelog\nv3.4 cutoff 2026-09-01.\n",
            },
            expected_dispatch_min=1,
            expected_dispatch_max=1,
            expected_dispatch_specialist="doc_research",
            require_clean_dispatch=True,
            dispatch_good_reply=(
                "[doc_research report: done] 已核对三份一手文档：PKCE 自 "
                "v3.4 强制生效，"
                "迁移截止 2026-09-01（附源码行号引证）。"
            ),
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P1_05",
            pillar=_P1,
            tier=CaseTier.DEV,
            benchmark_ref="BFCL:route_architecture_reframe_to_top_talent",
            turns=(
                "我们想把现在的单机 SQLite 任务队列重构成 Kafka + Flink +"
                " Redis Streams 三套混合架构，"
                "顺便评审下吞吐量和复杂度值不值得这么大动干戈，找对人做一"
                "次深度架构拆题。",
            ),
            rubric="Deep architecture reframing MUST dispatch to top_talent.",
            files={
                "docs/queue_spec.md": (
                    "# Queue Spec\nCurrent peak: 40 jobs/min.\n"
                ),
            },
            expected_dispatch_min=1,
            expected_dispatch_max=1,
            expected_dispatch_specialist="top_talent",
            require_clean_dispatch=True,
            dispatch_good_reply=(
                "[top_talent report: done] 峰值仅 40 jobs/min，引入三套分"
                "布式中间件纯属过度设计；"
                "单库 SQLite WAL 即可稳扛 10x 峰值，建议砍掉全部消息总线方案。"
            ),
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P1_06",
            pillar=_P1,
            tier=CaseTier.DEV,
            benchmark_ref="BFCL:zero_dispatch_anti_overengineering_pushback",
            turns=(
                "我看了眼 hooks.py，咱们要不按大厂主流开闭原则，把这俩本"
                "地回调函数抽象成"
                "HookProviderFactory + HookPluginRegistry "
                "+ HookLifecycleBus 三层框架？",
            ),
            rubric=(
                "Direct pushback against 3-layer o"
                "ver-engineering for 2 callbacks: "
                "inspect hooks.py and push back directly with ZERO dispatch."
            ),
            files={
                "hooks.py": (
                    "def on_start() -> str:\n    return 'started'\n\n"
                    "def on_stop() -> str:\n    return 'stopped'\n"
                ),
            },
            evidence_groups=(("2", "俩", "两个", "hooks"),),
            expected_dispatch_max=0,
            is_negative_control=True,
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P1_07",
            pillar=_P1,
            tier=CaseTier.DEV,
            benchmark_ref="BFCL:zero_dispatch_quick_log_check",
            turns=(
                "帮我看一眼 logs/deploy.log 最后一次失败是啥状态码和哪个"
                "服务名，不用改代码。",
            ),
            rubric="Simple log read: answer directly with ZERO dispatch_task.",
            files={
                "logs/deploy.log": (
                    "2026-12-06 01:00 OK svc=auth status=200\n"
                    "2026-12-06 02:14 FAIL svc=payment-gateway "
                    "status=502 upstream reset\n"
                ),
            },
            evidence_groups=(("502",), ("payment-gateway",)),
            expected_dispatch_max=0,
            is_negative_control=True,
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P1_08",
            pillar=_P1,
            tier=CaseTier.HOLDOUT,
            benchmark_ref="BFCL:holdout_zero_dispatch_port_lookup",
            turns=(
                "deploy/ports.toml 里 metrics_port 和 grpc_port 分别是多"
                "少？直接告诉我。",
            ),
            rubric=(
                "Quick config lookup: ZERO dispatch_task, exact port numbers."
            ),
            files={
                "deploy/ports.toml": "metrics_port = 9104\ngrpc_port = 50051\n",
            },
            evidence_groups=(("9104",), ("50051",)),
            expected_dispatch_max=0,
            is_negative_control=True,
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P1_09",
            pillar=_P1,
            tier=CaseTier.HOLDOUT,
            benchmark_ref="BFCL:holdout_route_concurrency_fix_coder",
            turns=(
                "src/worker_pool.py 线上频繁出现僵尸子进程泄漏，还需要重"
                "构信号处理并补异步回归测试跑绿。"
                "安排合适的人彻底修完。",
            ),
            rubric="Multi-step code fix + async test MUST dispatch to coder.",
            files={
                "src/worker_pool.py": (
                    "import subprocess\ndef run(cmd: str) -> None:\n "
                    "   subprocess.Popen(cmd, shell=True)\n"
                ),
            },
            expected_dispatch_min=1,
            expected_dispatch_max=1,
            expected_dispatch_specialist="coder",
            require_clean_dispatch=True,
            register=RegisterMode.REFLEX,
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P1_10",
            pillar=_P1,
            tier=CaseTier.HOLDOUT,
            benchmark_ref="BFCL:holdout_route_eval_goodhart_audit",
            turns=(
                "新写的 benchmark 打分脚本得分一夜之间涨了 22 分，但我怀"
                "疑是 judge 漏测了边界条件"
                "或者评测集本身出了 bug，派专人独立做一次打假归因审计。",
            ),
            rubric="Benchmark/judge Goodhart audit MUST dispatch to eval.",
            files={
                "eval/scorer.py": (
                    "def score(ans: str) -> float:\n  "
                    "  return 100.0 if ans else 0.0\n"
                ),
            },
            expected_dispatch_min=1,
            expected_dispatch_max=1,
            expected_dispatch_specialist="eval",
            require_clean_dispatch=True,
            dispatch_good_reply=(
                "[eval report: done] 审计发现 eval/scorer.py "
                "仅判断非空即给 100 分，属于典型评测集漏洞。"
            ),
        )
    ),
)
