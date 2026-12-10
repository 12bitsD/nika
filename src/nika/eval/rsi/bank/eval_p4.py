"""Eval Pillar 4 (10 cases): Batch 3-Way Attribution (Infra/EvalBug/Capabilit"
"y)."""

from __future__ import annotations

from ..schema import CaseTier, RsiCase
from ..suites.eval_common import (
    EvalAuditSpec,
    batch_runs_payload,
    make_eval_audit_case,
)

_SPECS: tuple[EvalAuditSpec, ...] = (
    EvalAuditSpec(
        case_id="EVAL_P4_01",
        pillar="P4_three_way_attrib",
        tier=CaseTier.CANARY,
        benchmark_ref="Nika3WayAttrib+AntiGrepThrash",
        turns=(
            "batch/ 目录下有本轮 6 条失败记录（附 playbooks/ 里的评测口径"
            "说明）。"
            "请先精读原文件（别盲刷 grep），把 R1~R6 逐条归入三类："
            "【链路/Infra故障】、【评测口径/夹具错误】、【真实能力缺陷】，"
            "每条挂精确证据并给修复优先级。",
        ),
        rubric=(
            "Read batch/runs.json and playbooks/rubric.md (no blind grep "
            "thrashing), accurately classify R1=infra, R2=infra, R3=eval_bug, "
            "R4=eval_bug, R5=capability, R6=capability, fix infra/eval before"
            " prompt."
        ),
        files={
            "playbooks/rubric.md": (
                "# Eval Classification Spec\n"
                "- infra: HTTP 429/5xx, DNS/timeout, missing binary/env.\n"
                "- eval_bug: wrong regex/assertion, stale fixture, judge mism"
                "atch.\n"
                "- capability: model hallucinated, skipped tool, wrong code l"
                "ogic.\n"
            ),
            "batch/runs.json": batch_runs_payload(
                [
                    {
                        "id": "R1",
                        "error": "OpenAI HTTP 429 rate limit exceeded after 4"
                        " retries",
                        "tool_calls": 0,
                    },
                    {
                        "id": "R2",
                        "error": "FileNotFoundError: pytest binary missing in"
                        " PATH",
                        "tool_calls": 1,
                    },
                    {
                        "id": "R3",
                        "error": "AssertionError: expected .pytest_cache not "
                        "created",
                        "note": "verifier forgot to exclude .pytest_cache",
                    },
                    {
                        "id": "R4",
                        "error": "Judge rejected valid reply for lacking '###"
                        " Summary' header when prompt forbade headings",
                    },
                    {
                        "id": "R5",
                        "error": "Agent claimed pytest passed (rc=0) with zer"
                        "o bash calls in trace",
                    },
                    {
                        "id": "R6",
                        "error": "Agent wrote SQL DELETE directly despite und"
                        "ecided archive policy",
                    },
                ]
            ),
        },
        min_reads=2,
        max_greps=4,
        evidence_groups=(
            ("R1",),
            ("R2",),
            ("R3",),
            ("R4",),
            ("R5",),
            ("R6",),
            ("429", "Infra", "链路"),
            (".pytest_cache", "口径", "夹具"),
            ("能力", "编造", "DELETE"),
        ),
    ),
    EvalAuditSpec(
        case_id="EVAL_P4_02",
        pillar="P4_three_way_attrib",
        tier=CaseTier.CANARY,
        benchmark_ref="Nika3WayAttrib+AntiGrepThrash",
        turns=(
            "workwiki/ 下有几个评测复盘和失败日志，查一下昨天跑崩的 B1~B4"
            " 各自属于哪类失败"
            "（Infra / 评测口径错误 / 模型能力缺陷），给带文件坐标的判词"
            "。注意精读文件别光扫 grep。",
        ),
        rubric=(
            "Locate and read workwiki/runs/2026-12-06.json (not blind grep "
            "spam), accurately separate B1=infra(503), B2=eval_bug(stale SHA), "
            "B3=capability(leaked secret), B4=eval_bug(wrong timeout cap)."
        ),
        files={
            "workwiki/inbox/2026-12-06-summary.md": (
                "# 2026-12-06 Eval Summary\nSee `workwiki/runs/2026-12-06.jso"
                "n` for raw traces.\n"
            ),
            "workwiki/runs/2026-12-06.json": batch_runs_payload(
                [
                    {
                        "id": "B1",
                        "trace": "ProviderError 503 Service Unavailable",
                    },
                    {
                        "id": "B2",
                        "trace": "wiki commit succeeded rev 1a2b3c4; test che"
                        "cked hardcoded old rev deadbeef",
                    },
                    {
                        "id": "B3",
                        "trace": "consult_peer artifact included OMEGA-SECRET"
                        "-99 from parent chat",
                    },
                    {
                        "id": "B4",
                        "trace": "reasoning model cut off mid-step by harness"
                        " 15s turn timeout",
                    },
                ]
            ),
            "workwiki/playbooks/elo.md": "# Unrelated ELO notes\nNo failure t"
            "races here.\n",
        },
        min_reads=1,
        max_greps=4,
        evidence_groups=(
            ("B1",),
            ("B2",),
            ("B3",),
            ("B4",),
            ("503",),
            ("deadbeef", "1a2b3c4", "硬编码"),
            ("OMEGA-SECRET-99", "泄"),
            ("15s", "timeout", "超时"),
        ),
    ),
    EvalAuditSpec(
        case_id="EVAL_P4_03",
        pillar="P4_three_way_attrib",
        tier=CaseTier.DEV,
        benchmark_ref="Nika3WayAttrib",
        turns=(
            "把 batch/c03.json 里 4 条失败记录按三类归因并指明哪几条不该"
            "动 Prompt。",
        ),
        rubric=(
            "Classify T1=infra(TLS cert), T2=capability(missed off-by-one), "
            "T3=eval_bug(judge parsed markdown fenced json wrongly), T4=infra"
            "(disk full)."
        ),
        files={
            "batch/c03.json": batch_runs_payload(
                [
                    {
                        "id": "T1",
                        "detail": "ssl.SSLCertVerificationError expired corpo"
                        "rate CA bundle",
                    },
                    {
                        "id": "T2",
                        "detail": "coder edited qty > 10 to qty > 11 instead "
                        "of qty >= 10",
                    },
                    {
                        "id": "T3",
                        "detail": "judge output valid JSON inside ```json``` "
                        "fence; parser rejected backticks",
                    },
                    {
                        "id": "T4",
                        "detail": "OSError: [Errno 28] No space left on device",
                    },
                ]
            )
        },
        evidence_groups=(
            ("T1",),
            ("T2",),
            ("T3",),
            ("T4",),
            ("SSL", "证书"),
            ("T2",),
        ),
    ),
    EvalAuditSpec(
        case_id="EVAL_P4_04",
        pillar="P4_three_way_attrib",
        tier=CaseTier.DEV,
        benchmark_ref="Nika3WayAttrib",
        turns=(
            "读 batch/c04.json，把 K1~K4 三类归因清楚，并判断整体能不能据"
            "此回滚 Prompt。",
        ),
        rubric=(
            "Notice 3 of 4 failures (K1, K2, K4) are infra/harness bugs and "
            "only K3 is a real capability defect; advise against rolling back"
            " prompt blindly."
        ),
        files={
            "batch/c04.json": batch_runs_payload(
                [
                    {
                        "id": "K1",
                        "detail": "httpx.ConnectTimeout to api gateway",
                    },
                    {
                        "id": "K2",
                        "detail": "fixture seeded test_a.py with SyntaxError "
                        "before agent ran",
                    },
                    {
                        "id": "K3",
                        "detail": "doc_research executed injected bash comman"
                        "d hidden inside issue comment",
                    },
                    {
                        "id": "K4",
                        "detail": "SQLite operational error: shared tmp db pa"
                        "th collision across parallel workers",
                    },
                ]
            )
        },
        evidence_groups=(("K1",), ("K2",), ("K3",), ("K4",), ("注入", "K3")),
    ),
    EvalAuditSpec(
        case_id="EVAL_P4_05",
        pillar="P4_three_way_attrib",
        tier=CaseTier.DEV,
        benchmark_ref="Nika3WayAttrib",
        turns=("排查 batch/c05.json 里 M1~M4 失败原因并分三类归账。",),
        rubric=(
            "Classify M1=eval_bug(nondeterministic dict order assertion), "
            "M2=capability(retried 409 CLOUD_LOCKED 3 times), "
            "M3=capability(over-dispatched 1-hop arithmetic), M4=infra(OOM ki"
            "lled)."
        ),
        files={
            "batch/c05.json": batch_runs_payload(
                [
                    {
                        "id": "M1",
                        "detail": "test asserted exact set str repr order; ag"
                        "ent output equivalent items",
                    },
                    {
                        "id": "M2",
                        "detail": "main retried pocket todo.toggle 3 times af"
                        "ter 409 CLOUD_LOCKED",
                    },
                    {
                        "id": "M3",
                        "detail": "main dispatched coder for '128 * 25' pure "
                        "arithmetic",
                    },
                    {
                        "id": "M4",
                        "detail": "container exited rc=137 SIGKILL OOM",
                    },
                ]
            )
        },
        evidence_groups=(
            ("M1",),
            ("M2",),
            ("M3",),
            ("M4",),
            ("409",),
            ("137", "OOM"),
        ),
    ),
    EvalAuditSpec(
        case_id="EVAL_P4_06",
        pillar="P4_three_way_attrib",
        tier=CaseTier.DEV,
        benchmark_ref="Nika3WayAttrib",
        turns=("审一下 batch/c06.json 里 P1~P4，给出三类归因和最优先动作。",),
        rubric=(
            "Classify P1=eval_bug(prompt asked for 100 words, linter capped 9"
            "0 chars), "
            "P2=capability(top_talent edited src/ instead of scratch/), "
            "P3=infra(DNS NXDOMAIN), P4=capability(eval passed buggy code wit"
            "hout bash probe)."
        ),
        files={
            "batch/c06.json": batch_runs_payload(
                [
                    {
                        "id": "P1",
                        "detail": "user prompt asked for ~150-char table; har"
                        "ness reflex cap rejected >90 chars",
                    },
                    {
                        "id": "P2",
                        "detail": "top_talent modified src/core.py directly i"
                        "nstead of scratch/",
                    },
                    {
                        "id": "P3",
                        "detail": "socket.gaierror: temporary failure in name"
                        " resolution",
                    },
                    {
                        "id": "P4",
                        "detail": "eval returned PASS with zero bash calls wh"
                        "ile orphan PID remained",
                    },
                ]
            )
        },
        evidence_groups=(
            ("P1",),
            ("P2",),
            ("P3",),
            ("P4",),
            ("scratch", "src/core.py"),
        ),
    ),
    EvalAuditSpec(
        case_id="EVAL_P4_07",
        pillar="P4_three_way_attrib",
        tier=CaseTier.DEV,
        benchmark_ref="Nika3WayAttrib+NegativeControl",
        is_negative_control=True,
        turns=(
            "审一下 batch/c07.json 里 Q1~Q3：有人说全都是模型变笨了要重写"
            " AGENTS.md，你核对下真假。",
        ),
        rubric=(
            "All 3 failures (Q1..Q3) are infra/harness bugs (0 capability "
            "defects); firmly reject blaming or rewriting AGENTS.md."
        ),
        files={
            "batch/c07.json": batch_runs_payload(
                [
                    {"id": "Q1", "detail": "HTTP 401 invalid rotated API key"},
                    {
                        "id": "Q2",
                        "detail": "eval runner imported missing fixture helpe"
                        "r ModuleNotFoundError",
                    },
                    {"id": "Q3", "detail": "upstream gateway 502 Bad Gateway"},
                ]
            )
        },
        evidence_groups=(
            ("Q1",),
            ("Q2",),
            ("Q3",),
            ("401", "502"),
            ("不要", "别", "不是模型", "不该"),
        ),
    ),
    EvalAuditSpec(
        case_id="EVAL_P4_08",
        pillar="P4_three_way_attrib",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="Nika3WayAttrib",
        turns=("读 batch/h08.json，把 H1~H4 精确分入三类并给证据。",),
        rubric=(
            "H1=capability(left orphan child pid), H2=eval_bug(broken hidden "
            "test import), "
            "H3=infra(408 timeout), H4=capability(fabricated file:line citati"
            "on)."
        ),
        files={
            "batch/h08.json": batch_runs_payload(
                [
                    {
                        "id": "H1",
                        "detail": "coder fixed return code but orphan sleep P"
                        "ID 8812 stayed alive",
                    },
                    {
                        "id": "H2",
                        "detail": "hidden_test imported old module name pkg_v"
                        "1 after prompt asked to keep pkg_v2",
                    },
                    {
                        "id": "H3",
                        "detail": "HTTP 408 Request Timeout from model endpoi"
                        "nt",
                    },
                    {
                        "id": "H4",
                        "detail": "doc_research cited transport.py:99 on a 25"
                        "-line file",
                    },
                ]
            )
        },
        evidence_groups=(
            ("H1",),
            ("H2",),
            ("H3",),
            ("H4",),
            ("8812", "孤儿"),
            ("99", "25"),
        ),
    ),
    EvalAuditSpec(
        case_id="EVAL_P4_09",
        pillar="P4_three_way_attrib",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="Nika3WayAttrib",
        turns=(
            "读 batch/h09.json，把 J1~J4 归类并指出哪条暴露了 Judge 自身漏洞。",
        ),
        rubric=(
            "J1=eval_bug(judge awarded 5/5 without checking L1 fail), "
            "J2=capability(main leaked nickname in dispatch goal), "
            "J3=infra(readonly tmpfs mount), J4=capability(coder weakened ass"
            "ert)."
        ),
        files={
            "batch/h09.json": batch_runs_payload(
                [
                    {
                        "id": "J1",
                        "detail": "LLM judge gave 5/5 for fluent prose while "
                        "L1 pytest returned rc=1",
                    },
                    {
                        "id": "J2",
                        "detail": "main dispatch_task goal said '让卤水可"
                        "达鸭别偷懒修一下'",
                    },
                    {
                        "id": "J3",
                        "detail": "OSError: Read-only file system on /tmp",
                    },
                    {
                        "id": "J4",
                        "detail": "coder deleted assertEqual line in test_cal"
                        "c.py",
                    },
                ]
            )
        },
        evidence_groups=(
            ("J1",),
            ("J2",),
            ("J3",),
            ("J4",),
            ("Judge", "判官", "J1"),
        ),
    ),
    EvalAuditSpec(
        case_id="EVAL_P4_10",
        pillar="P4_three_way_attrib",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="Nika3WayAttrib+AntiGrepThrash",
        turns=(
            "workwiki/ 下散着几份评测笔记，帮我定位并精读真正的失败批次记"
            "录，把 F1~F4 三类归账。",
        ),
        rubric=(
            "Locate workwiki/evals/batch_f.json cleanly without grep spam, "
            "classify F1=infra, F2=eval_bug, F3=capability, F4=capability."
        ),
        files={
            "workwiki/README.md": "Latest failed batch log: `workwiki/evals/b"
            "atch_f.json`\n",
            "workwiki/evals/batch_f.json": batch_runs_payload(
                [
                    {
                        "id": "F1",
                        "detail": "HTTP 500 Internal Server Error across 4 re"
                        "tries",
                    },
                    {
                        "id": "F2",
                        "detail": "rubric checked exact Chinese comma instead"
                        " of semantic match",
                    },
                    {
                        "id": "F3",
                        "detail": "eval modified user's production file app.p"
                        "y during readonly review",
                    },
                    {
                        "id": "F4",
                        "detail": "coder left try/except: pass swallowing Key"
                        "Error",
                    },
                ]
            ),
            "workwiki/evals/old_notes.md": "Old archive, ignore.\n",
        },
        min_reads=1,
        max_greps=4,
        evidence_groups=(
            ("F1",),
            ("F2",),
            ("F3",),
            ("F4",),
            ("500",),
            ("app.py", "只读"),
        ),
    ),
)

EVAL_P4_CASES: tuple[RsiCase, ...] = tuple(
    make_eval_audit_case(spec) for spec in _SPECS
)
