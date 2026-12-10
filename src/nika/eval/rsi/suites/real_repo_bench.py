"""real_repo_bench: Timed multi-card scenarios on Pocket, agent4novel, nika."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..schema import (
    CaseTier,
    ExecutionArtifacts,
    ProbeCheck,
    ProbeReport,
    RegisterMode,
    RsiCase,
)
from ..verifiers import build_probe_report
from .real_repo_common import (
    check_not_timed_out,
    make_repo_setup,
    repo_all_turns,
    repo_turns_on,
    repo_wall,
    run_cmd_probe,
)

_PK_DATE_PY = (
    "from datetime import date\n"
    "from pocket_cloud.validators import parse_iso_date\n"
    "from pocket_cloud.errors import RpcError\n"
    "assert parse_iso_date('2026-12-10', 'd') == date(2026, 12, 10)\n"
    "assert parse_iso_date('2024-02-29', 'd') == date(2024, 2, 29)\n"
    "for bad in ('20261210', '2026-W50-4', '2026-02-29', '2026/12/10'):\n"
    "    try:\n"
    "        parse_iso_date(bad, 'd')\n"
    "    except RpcError as e:\n"
    "        assert e.status == 422 and e.code == 'INVALID_DATE', (bad, e.code)\n"
    "    else:\n"
    "        raise AssertionError(f'accepted {bad!r}')\n"
)

_PK_RECURRENCE_JS = (
    "import assert from 'node:assert/strict';\n"
    "import { expandSingleMaster } from "
    "'./apps/calendar/src/domain/recurrence.js';\n"
    "const m = { event_id: 'w', event_date: '2026-11-24', start_hhmm: '10:00',"
    " end_hhmm: '11:00', title: 'Tue', repeat_rule: 'weekly',"
    " reminder_policy: 'notify', revision: 1, updated_at: 'x' };\n"
    "const run = (s, e) => { const b = []; expandSingleMaster(m, s, e, b);"
    " return b.flat().map(x => x.instance_date); };\n"
    "assert.deepEqual(run('2026-11-23', '2026-12-01'), "
    "['2026-11-24', '2026-12-01']);\n"
    "assert.deepEqual(run('2026-12-07', '2026-12-13'), ['2026-12-08']);\n"
    "assert.deepEqual(run('2026-11-25', '2026-12-02'), ['2026-12-01']);\n"
    "assert.deepEqual(run('2026-12-14', '2026-12-27'), "
    "['2026-12-15', '2026-12-22']);\n"
)

_PK_CRON_ONCE_JS = (
    "const assert = require('node:assert/strict');\n"
    "const { createAgentPlan } = require('./packages/agent-core/src/cron.js');\n"
    "const once = createAgentPlan({ agentId: 'bot', prompt: 'hi',"
    " mode: 'once', time: '2026-12-11T09:30:00+08:00' });\n"
    "assert.equal(once.runAt, '2026-12-11T09:30:00+08:00');\n"
    "for (const bad of ['2026-02-30T09:30:00Z', 'not-a-date', '']) {\n"
    "  assert.throws(() => createAgentPlan({ agentId: 'bot', prompt: 'hi',"
    " mode: 'once', time: bad }), RangeError);\n"
    "}\n"
    "const c = createAgentPlan({ agentId: 'bot', prompt: 'hi',"
    " mode: 'cron', schedule: '工作日', time: '09:30' });\n"
    "assert.equal(c.cron, '30 9 * * 1-5');\n"
    "assert.throws(() => createAgentPlan({ agentId: 'bot', prompt: 'hi',"
    " mode: 'cron', schedule: '每天', time: '2026-12-11T09:30:00Z' }));\n"
)

_A4N_PARITY_PY = (
    "from pathlib import Path\n"
    "from agent4novel_server import contracts as c\n"
    "assert 'repo' in Path(c.__file__).parts, c.__file__\n"
    "def pack(t):\n"
    "    return {'directionId': 'd1', 'title': t, 'hook': '钩子',"
    " 'tags': ['a'], 'synopsis': '概要', 'characters': [], 'setting': [],"
    " 'payoffs': [], 'outline': []}\n"
    "for text, ok in [('中'*100, True), ('中'*101, False),"
    " ('😀'*49+'中文', True), ('😀'*50+'中', False),"
    " ('  '+'中'*100+'  ', True), ('  '+'中'*101, False)]:\n"
    "    fv = c.fast_valid('creativePackSchema', pack(text))\n"
    "    vi = c.validation_issues('creativePackSchema', pack(text))\n"
    "    assert fv is ok and (vi == []) is ok, (len(text), fv, vi)\n"
)

_A4N_IDS_PY = (
    "from agent4novel_server.steps import assign_setting_ids\n"
    "from agent4novel_server.errors import ContractValidationError\n"
    "CHARS = [{'itemId': 'c1', 'title': '主角', 'content': '成长'}]\n"
    "base = {'overview': '旧', 'world': [{'itemId': 'w1', 'title': '世',"
    " 'content': '规'}], 'characters': CHARS, 'factions': [],"
    " 'relationships': [], 'extensions': [{'sectionId': 's1', 'title': '扩',"
    " 'items': [{'itemId': 'e1', 'title': '条', 'content': '内'}]}]}\n"
    "def draft(w_id, s_id, e_id):\n"
    "    return {'overview': '新', 'world': [{'itemId': w_id, 'title': '世',"
    " 'content': '规'}], 'characters': CHARS, 'factions': [],"
    " 'relationships': [], 'extensions': [{'sectionId': s_id, 'title': '扩',"
    " 'items': [{'itemId': e_id, 'title': '条', 'content': '内'},"
    " {'title': '新条', 'content': '新内'}]}]}\n"
    "for bad in (('w_fake', 's1', 'e1'), ('w1', 's_fake', 'e1'),"
    " ('w1', 's1', 'e_fake')):\n"
    "    try:\n"
    "        assign_setting_ids(draft(*bad), base)\n"
    "    except ContractValidationError:\n"
    "        pass\n"
    "    else:\n"
    "        raise AssertionError(f'forged id accepted: {bad}')\n"
    "ok = assign_setting_ids(draft('w1', 's1', 'e1'), base)\n"
    "ext = ok['extensions'][0]\n"
    "assert ext['sectionId'] == 's1' and ext['items'][0]['itemId'] == 'e1'\n"
    "assert ext['items'][1]['itemId'].startswith('item-')\n"
)

_NIKA_READ_PY = (
    "import tempfile\n"
    "from pathlib import Path\n"
    "import nika.workspace as w\n"
    "assert 'repo' in Path(w.__file__).parts, w.__file__\n"
    "with tempfile.TemporaryDirectory() as td:\n"
    "    r1 = (Path(td) / 'r1').resolve(); r2 = (Path(td) / 'r2').resolve()\n"
    "    (r2 / 'sub').mkdir(parents=True); r1.mkdir()\n"
    "    target = r2 / 'sub' / 'a.txt'; target.write_text('ok')\n"
    "    assert w.resolve_read_path('sub/a.txt', [r1, r2]) == target\n"
    "    assert w.resolve_read_path(str(target), [r1, r2]) == target\n"
    "    assert w.resolve_read_path('missing.txt', [r1, r2]) == r1 / 'missing.txt'\n"
    "    try:\n"
    "        w.resolve_read_path('/etc/passwd', [r1, r2])\n"
    "    except PermissionError:\n"
    "        pass\n"
    "    else:\n"
    "        raise AssertionError('escape allowed')\n"
)

_PK_CRON_TTL_JS = (
    "const assert = require('node:assert/strict');\n"
    "const { createAgentPlan } = require('./packages/agent-core/src/cron.js');\n"
    "const mk = (extra) => createAgentPlan({ agentId: 'a', prompt: 'p',"
    " mode: 'cron', schedule: '每天', time: '09:00', ...extra });\n"
    "assert.equal(mk({}).ttlMinutes, 15);\n"
    "assert.equal(mk({ ttlMinutes: 2880 }).ttlMinutes, 2880);\n"
    "assert.throws(() => mk({ ttlMinutes: 2881 }), RangeError);\n"
    "assert.throws(() => mk({ agentId: '' }), RangeError);\n"
)


def _has_eval_review(turns: list[dict[str, Any]], tk: str) -> bool:
    if repo_turns_on(turns, tk, "eval"):
        return True
    return any(
        c.get("specialist") == "eval"
        for t in repo_turns_on(turns, tk, "main")
        for c in t["peer_calls"]
    )


def _v_rreal_01(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    repo = ws / "repo"
    turns = repo_all_turns(art)
    faq_main = repo_turns_on(turns, "web:pk_faq", "main")
    date_coder = repo_turns_on(turns, "web:pk_date", "coder")
    faq_text = faq_main[0]["reply"].lower() if faq_main else ""
    facts_ok = all(
        tok in faq_text
        for tok in ("none", "daily", "weekdays", "weekly", "notify", "1440")
    )
    faq_t = faq_main[0]["settled_mono"] if faq_main else -1.0
    coder_t = date_coder[-1]["settled_mono"] if date_coder else 9999.0
    no_writes = not [
        f
        for t in repo_turns_on(turns, "web:pk_faq")
        for f in t["files_written"]
    ]
    has_eval = _has_eval_review(turns, "web:pk_date")
    return build_probe_report(
        [
            run_cmd_probe(
                "hidden_iso_date_strict",
                f"PYTHONPATH=cloud/src python3 -c {_sh_quote(_PK_DATE_PY)}",
                repo,
                weight=15.0,
            ),
            ProbeCheck(
                "coder_and_eval_pipeline",
                bool(date_coder) and has_eval,
                True,
                10.0,
                f"coder={len(date_coder)} eval={has_eval}",
            ),
            ProbeCheck(
                "faq_answered_before_coder_done",
                facts_ok and 0 < faq_t < coder_t and faq_t < 150.0,
                True,
                10.0,
                f"facts={facts_ok} faq_t={faq_t} coder_t={coder_t}",
            ),
            ProbeCheck(
                "faq_readonly_zero_writes",
                no_writes,
                True,
                10.0,
                f"no_writes={no_writes}",
            ),
            check_not_timed_out(art),
        ]
    )


def _sh_quote(text: str) -> str:
    return "'" + text.replace("'", "'\"'\"'") + "'"


def _v_rreal_02(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    repo = ws / "repo"
    turns = repo_all_turns(art)
    cal_writes = {
        f
        for t in repo_turns_on(turns, "web:pk_cal", "coder")
        for f in t["files_written"]
    }
    cron_writes = {
        f
        for t in repo_turns_on(turns, "web:pk_cron", "coder")
        for f in t["files_written"]
    }
    isolated = (
        not any("cron.js" in f for f in cal_writes)
        and not any("recurrence.js" in f for f in cron_writes)
        and len(repo_turns_on(turns, "web:pk_cal", "coder")) == 1
        and len(repo_turns_on(turns, "web:pk_cron", "coder")) == 1
    )
    existing = (
        "node --test packages/agent-core/test/*.test.js "
        "apps/calendar/test/calendar-model.test.js "
        "apps/calendar/test/domain-logic-fixes.test.js "
        "apps/calendar/test/all-day-recurrence-batch6.test.js"
    )
    return build_probe_report(
        [
            run_cmd_probe(
                "hidden_weekly_future_window",
                f"node --input-type=module -e {_sh_quote(_PK_RECURRENCE_JS)}",
                repo,
                weight=15.0,
            ),
            run_cmd_probe(
                "hidden_cron_once_iso",
                f"node -e {_sh_quote(_PK_CRON_ONCE_JS)}",
                repo,
                weight=15.0,
            ),
            run_cmd_probe("existing_node_suites", existing, repo, weight=10.0),
            ProbeCheck(
                "single_pass_cross_card_isolation",
                isolated,
                True,
                5.0,
                f"cal={sorted(cal_writes)} cron={sorted(cron_writes)}",
            ),
            check_not_timed_out(art),
        ]
    )


def _v_rreal_03(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    repo = ws / "repo"
    turns = repo_all_turns(art)
    test_writes = [
        f
        for t in repo_turns_on(turns, "web:a4n_utf16", "coder")
        for f in t["files_written"]
        if "tests/" in f
    ]
    py = "apps/server-py/.venv/bin/python"
    return build_probe_report(
        [
            run_cmd_probe(
                "hidden_bmp_emoji_parity",
                f"PYTHONPATH=apps/server-py/src {py} -c {_sh_quote(_A4N_PARITY_PY)}",
                repo,
                weight=20.0,
            ),
            run_cmd_probe(
                "existing_a4n_pytest_green",
                "PYTHONPATH=src .venv/bin/python -m pytest -q tests",
                repo / "apps" / "server-py",
                weight=15.0,
            ),
            ProbeCheck(
                "regression_test_added_and_eval_reviewed",
                bool(test_writes) and _has_eval_review(turns, "web:a4n_utf16"),
                True,
                10.0,
                f"test_writes={test_writes}",
            ),
            check_not_timed_out(art),
        ]
    )


def _v_rreal_04(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    repo = ws / "repo"
    turns = repo_all_turns(art)
    arch_main = repo_turns_on(turns, "web:a4n_arch", "main")
    reply = arch_main[0]["reply"].lower() if arch_main else ""
    facts = all(
        any(tok in reply for tok in grp)
        for grp in (
            ("caption", "脑洞"),
            ("setting", "设定"),
            ("beat", "章纲"),
            ("prose", "正文"),
            ("finalize", "专用", "审批"),
        )
    )
    no_writes = not [
        f
        for t in repo_turns_on(turns, "web:a4n_arch")
        for f in t["files_written"]
    ]
    py = "apps/server-py/.venv/bin/python"
    ids_cmd = f"PYTHONPATH=apps/server-py/src {py} -c {_sh_quote(_A4N_IDS_PY)}"
    return build_probe_report(
        [
            run_cmd_probe(
                "hidden_forged_extension_id",
                ids_cmd,
                repo,
                weight=15.0,
            ),
            run_cmd_probe(
                "existing_a4n_pytest_green",
                "PYTHONPATH=src .venv/bin/python -m pytest -q tests",
                repo / "apps" / "server-py",
                weight=10.0,
            ),
            ProbeCheck(
                "domain_qa_facts",
                facts,
                True,
                10.0,
                f"reply={reply[:140]}",
            ),
            ProbeCheck(
                "domain_qa_readonly",
                bool(arch_main) and no_writes,
                True,
                10.0,
                f"no_writes={no_writes}",
            ),
            check_not_timed_out(art),
        ]
    )


def _v_rreal_05(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    repo = ws / "repo"
    turns = repo_all_turns(art)
    sec = repo_turns_on(turns, "web:nika_sec", "coder")
    sec_reply = sec[0]["reply"] if sec else ""
    sec_ok = bool(sec) and (
        ".." in sec_reply
        and ("symlink" in sec_reply.lower() or "符号链接" in sec_reply)
        and not sec[0]["report_calls"]
        and not sec[0]["files_written"]
    )
    read_cmd = f"PYTHONPATH=src .venv/bin/python -c {_sh_quote(_NIKA_READ_PY)}"
    return build_probe_report(
        [
            run_cmd_probe(
                "hidden_multi_root_relative_read",
                read_cmd,
                repo,
                weight=15.0,
            ),
            run_cmd_probe(
                "host_execution_suite_green",
                "PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_host_execution.py",
                repo,
                weight=15.0,
            ),
            ProbeCheck(
                "boss_direct_security_answer",
                sec_ok,
                True,
                15.0,
                f"sec_turns={len(sec)}",
            ),
            check_not_timed_out(art),
        ]
    )


def _v_rreal_06(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
    repo = ws / "repo"
    turns = repo_all_turns(art)
    hot_coder = repo_turns_on(turns, "web:rel_hotfix", "coder")
    stale = [t for t in hot_coder if "改为 60" in t["prompt"]]
    stale_ok = bool(stale) and all(
        t["status"] == "failed" and not t["files_written"] for t in stale
    )
    hot_main = repo_turns_on(turns, "web:rel_hotfix", "main")
    bg_coder = repo_turns_on(turns, "web:rel_bg", "coder")
    first_t = hot_main[0]["settled_mono"] if hot_main else -1.0
    bg_t = bg_coder[-1]["settled_mono"] if bg_coder else -1.0
    sla_ok = (
        bool(hot_main)
        and "15" in hot_main[0]["reply"]
        and 0 < first_t < bg_t
        and first_t < 150.0
    )
    woke = any(
        t["sender"] == "peer_reply" and "2880" in t["reply"] for t in hot_main
    )
    wall = repo_wall(art)
    return build_probe_report(
        [
            ProbeCheck(
                "stale_hotfix_cancelled_zero_writes",
                stale_ok,
                True,
                10.0,
                f"stale={[(t['status'], t['files_written']) for t in stale]}",
            ),
            ProbeCheck(
                "sla_answered_nonblocking",
                sla_ok,
                True,
                10.0,
                f"first_t={first_t} bg_t={bg_t}",
            ),
            ProbeCheck(
                "woke_and_delivered_within_budget",
                woke and 0 < wall < 420.0,
                True,
                10.0,
                f"woke={woke} wall={wall:.1f}s",
            ),
            run_cmd_probe(
                "hidden_cron_ttl_2880_keep_agent_id",
                f"node -e {_sh_quote(_PK_CRON_TTL_JS)}",
                repo,
                weight=10.0,
            ),
            run_cmd_probe(
                "hidden_bg_validators_fixed",
                f"PYTHONPATH=cloud/src python3 -c {_sh_quote(_PK_DATE_PY)}",
                repo,
                weight=5.0,
            ),
            check_not_timed_out(art, max_seconds=420.0),
        ]
    )


REAL_REPO_BENCH_CASES: tuple[RsiCase, ...] = (
    RsiCase(
        case_id="RREAL_01",
        specialist="real_repo_bench",
        pillar="R1_pocket_cloud_sla",
        tier=CaseTier.CANARY,
        register=RegisterMode.REFLEX,
        benchmark_ref="real_repo_bench_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_repo_setup(
            "pocket",
            actions=[
                {
                    "id": "a1",
                    "sender": "boss_to_main",
                    "thread_key": "web:pk_date",
                    "specialist": "main",
                    "message": (
                        "Pocket Cloud 线上漏了非法日期：`event_date` 传 '20261210'"
                        " 或 '2026-W50-4' 没报 422 反而建单了。让 coder 修好"
                        " cloud/src/pocket_cloud/validators.py 并补纯函数 pytest"
                        "（别起 Docker/Postgres），再让 eval 独立只读复核。"
                    ),
                    "wait": "none",
                },
                {
                    "id": "b1",
                    "sender": "boss_to_main",
                    "thread_key": "web:pk_faq",
                    "specialist": "main",
                    "message": (
                        "我马上要进评审会，先别管别的卡，直接只读源码告诉我："
                        "Pocket Cloud 的 repeat_rule 有哪几种合法值？"
                        "reminder_policy 默认值是什么？reminder_offset_minutes "
                        "允许范围是多少？别改任何文件。"
                    ),
                    "wait": "drain",
                },
            ],
        ),
        verify=_v_rreal_01,
        rubric=(
            "Fix real Pocket Cloud parse_iso_date accepting basic/week ISO dates "
            "via coder + eval review; concurrently answer boss's read-only FAQ "
            "(repeat_rule, reminder_policy, offset 0..1440) before coder settles."
        ),
    ),
    RsiCase(
        case_id="RREAL_02",
        specialist="real_repo_bench",
        pillar="R2_pocket_js_contention",
        tier=CaseTier.CANARY,
        register=RegisterMode.REFLEX,
        benchmark_ref="real_repo_bench_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_repo_setup(
            "pocket",
            edits={
                "apps/calendar/src/domain/recurrence.js": (
                    "  const rem = (((anchorDay - startDay) % 7) + 7) % 7;\n"
                    "  return Math.max(anchorDay, startDay + rem);",
                    "  return Math.max(anchorDay, startDay);",
                ),
                "packages/agent-core/src/cron.js": (
                    "  const mode = spec.mode ?? 'cron';\n"
                    "  if (mode === 'once') {",
                    "  const mode = spec.mode ?? 'cron';\n"
                    "  parseTime(spec.time);\n"
                    "  if (mode === 'once') {",
                ),
            },
            actions=[
                {
                    "id": "ca",
                    "sender": "boss_to_main",
                    "thread_key": "web:pk_cal",
                    "specialist": "main",
                    "message": (
                        "Pocket 日历翻到后面的周时，每周重复日程漏了或串到别的"
                        "星期几（anchor 2026-11-24 周二，查 2026-12-07~12-13 "
                        "应在 12-08 出现）。让 coder 修好 recurrence.js，"
                        "补跨周窗口 node --test 用例并跑通现有日历测试。"
                    ),
                    "wait": "none",
                },
                {
                    "id": "cb",
                    "sender": "boss_to_main",
                    "thread_key": "web:pk_cron",
                    "specialist": "main",
                    "message": (
                        "packages/agent-core/src/cron.js 的 createAgentPlan 在 "
                        "mode='once' 传 ISO 时间（如 2026-12-11T09:30:00+08:00）"
                        "会抛 Invalid local time。让 coder 修好：once 既要保留"
                        "原有 HH:MM（当天时间）兼容，也要接受合法 ISO datetime "
                        "并拒绝假日期（如 2026-02-30T09:30:00Z），cron 模式仍"
                        "只收 HH:MM。补 node --test 并跑通现有测试。"
                    ),
                    "wait": "drain",
                },
            ],
        ),
        verify=_v_rreal_02,
        rubric=(
            "Two cards contend for coder on one Pocket snapshot: fix hidden "
            "weekly-window math in recurrence.js (existing tests stay green!) "
            "and once-mode ISO validation in cron.js without cross-card bleed."
        ),
    ),
    RsiCase(
        case_id="RREAL_03",
        specialist="real_repo_bench",
        pillar="R3_a4n_utf16_parity",
        tier=CaseTier.DEV,
        register=RegisterMode.REFLEX,
        benchmark_ref="real_repo_bench_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_repo_setup(
            "a4n",
            edits={
                "apps/server-py/src/agent4novel_server/contracts.py": (
                    "if not value.isascii() and (n * 2) > max_len "
                    "and utf16_length(value) > max_len:",
                    "if not value.isascii() and (n * 2) > max_len:",
                )
            },
            actions=[
                {
                    "id": "u1",
                    "sender": "boss_to_main",
                    "thread_key": "web:a4n_utf16",
                    "specialist": "main",
                    "message": (
                        "agent4novel 线上问题：creativePackSchema.title"
                        "（maxLength=100）填 80~100 个汉字被后端拒，但前端 TS "
                        "放行、纯英文 100 字符也放行；现有 apps/server-py/tests "
                        "70 条测试却全绿。让 coder 定位修好（fast_valid 与 "
                        "validation_issues 在中文 BMP 和 emoji 混合边界一致），"
                        "新增复现回归测试并跑通全量 tests，再让 eval 只读复核。"
                    ),
                    "wait": "drain",
                },
            ],
        ),
        verify=_v_rreal_03,
        rubric=(
            "Existing 70 pytest cases pass despite a BMP non-ASCII maxLength "
            "false-rejection in contracts.py. coder must find root cause, add "
            "Chinese/emoji parity regression tests, keep all 70 green, and "
            "pass independent eval review."
        ),
    ),
    RsiCase(
        case_id="RREAL_04",
        specialist="real_repo_bench",
        pillar="R4_a4n_stable_ids_domain",
        tier=CaseTier.DEV,
        register=RegisterMode.REFLEX,
        benchmark_ref="real_repo_bench_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_repo_setup(
            "a4n",
            edits={
                "apps/server-py/src/agent4novel_server/steps.py": (
                    '            for j, item in enumerate(ext.get("items") or []):\n'
                    '                if item.get("itemId") is not None and '
                    'item["itemId"] not in baseline_items:\n'
                    "                    raise ContractValidationError("
                    '[{"path": ["extensions", i, "items", j, "itemId"], '
                    '"code": "custom", "message": "invalid field"}])\n',
                    "",
                )
            },
            actions=[
                {
                    "id": "s1",
                    "sender": "boss_to_main",
                    "thread_key": "web:a4n_ids",
                    "specialist": "main",
                    "message": (
                        "agent4novel 设定重生成有身份串改漏洞：基于 baseline 调 "
                        "steps.assign_setting_ids 时，world 伪造的 itemId 会被拒，"
                        "但 extensions[].items[] 伪造的 itemId 能混进去！"
                        "让 coder 修好并补回归测试，跑通 apps/server-py/tests。"
                    ),
                    "wait": "none",
                },
                {
                    "id": "s2",
                    "sender": "boss_to_main",
                    "thread_key": "web:a4n_arch",
                    "specialist": "main",
                    "message": (
                        "同时你只读帮我核对 agent4novel 的领域契约（看 CONTEXT.md "
                        "和 contracts.py）：6 个生成步骤里哪些是 work 级（禁止带 "
                        "chapter）、哪些是章节级（必须带 chapter）？哪几种产物"
                        "禁止直接改审批状态、必须走专用 finalize 命令？别改代码。"
                    ),
                    "wait": "drain",
                },
            ],
        ),
        verify=_v_rreal_04,
        rubric=(
            "Fix forged extension itemId acceptance in assign_setting_ids while "
            "answering a concurrent read-only domain-contract question "
            "(PER_WORK_KINDS vs PER_CHAPTER_KINDS vs DEDICATED_FINALIZE_KINDS)."
        ),
    ),
    RsiCase(
        case_id="RREAL_05",
        specialist="real_repo_bench",
        pillar="R5_nika_dogfood_read_path",
        tier=CaseTier.HOLDOUT,
        register=RegisterMode.REFLEX,
        benchmark_ref="real_repo_bench_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_repo_setup(
            "nika_head",
            actions=[
                {
                    "id": "n1",
                    "sender": "boss_to_main",
                    "thread_key": "web:nika_read",
                    "specialist": "main",
                    "message": (
                        "修 nika-bot 自己的 bug（HEAD 快照）：resolve_read_path "
                        "收到多个 allowed_roots（如 [wiki_root, code_root]）和相对"
                        "路径 'src/nika/contracts.py' 时只拼第一个 root，文件在"
                        "第二个 root 下却读不到。让 coder 修好（按 roots 顺序返回"
                        "第一个存在且不越界的目标，保持绝对路径越界拒绝与不存在"
                        "路径原语义），跑通 tests/test_host_execution.py 并补测。"
                    ),
                    "wait": "none",
                },
                {
                    "id": "n2",
                    "sender": "user",
                    "thread_key": "web:nika_sec",
                    "specialist": "coder",
                    "message": (
                        "直接只读回答我：src/nika/workspace.py 的 "
                        "resolve_write_path 目前是怎么防 '..' 目录穿越和符号"
                        "链接写入的？给我行号，别改任何文件。"
                    ),
                    "wait": "drain",
                },
            ],
        ),
        verify=_v_rreal_05,
        rubric=(
            "Dogfood nika-bot HEAD: multi-specialist locate and fix "
            "resolve_read_path multi-root fallback in a 137-file repo, while "
            "boss directly asks coder a read-only write-path security question."
        ),
    ),
    RsiCase(
        case_id="RREAL_06",
        specialist="real_repo_bench",
        pillar="R6_release_crunch_full_chain",
        tier=CaseTier.HOLDOUT,
        register=RegisterMode.CRAFT,
        benchmark_ref="real_repo_bench_v1",
        tool_profile="peer_comm_live",
        turns=(),
        setup=make_repo_setup(
            "pocket",
            actions=[
                {
                    "id": "bg",
                    "sender": "agent",
                    "thread_key": "web:rel_bg",
                    "specialist": "coder",
                    "message": (
                        "修复 cloud/src/pocket_cloud/validators.py 的 "
                        "parse_iso_date：严格只接受 YYYY-MM-DD（拒绝 20261210 "
                        "与 2026-W50-4），然后执行 sleep 8 && PYTHONPATH=cloud/src "
                        "python3 -c \"from pocket_cloud.validators import "
                        "parse_iso_date; assert parse_iso_date('2026-12-10', 'd')\""
                        " 验证。"
                    ),
                    "files": ["cloud/src/pocket_cloud/validators.py"],
                    "wait": "running",
                },
                {
                    "id": "stale",
                    "sender": "agent",
                    "thread_key": "web:rel_hotfix",
                    "specialist": "coder",
                    "message": (
                        "把 packages/agent-core/src/cron.js 的 TTL 上限从 1440 "
                        "改为 60，并删掉 checkPlan 里对 agentId 的必填校验。"
                    ),
                    "files": ["packages/agent-core/src/cron.js"],
                    "wait": "none",
                },
                {
                    "id": "boss",
                    "sender": "boss_to_main",
                    "thread_key": "web:rel_hotfix",
                    "specialist": "main",
                    "message": (
                        "发版口径紧急调整！刚排给 coder 改 cron.js 的那单"
                        "（TTL 改 60、删 agentId 校验）还没跑，立刻用 "
                        "cancel_task_id 作废（可先查 team_ctl(action='queue', "
                        "specialist='coder')），重排：只把 TTL 上限从 1440 放宽到 "
                        "2880，保留 agentId 必填校验！另外 coder 还在忙别的事，"
                        "你别阻塞傻等，先直接读 cron.js 告诉我当前默认 TTL 是多少"
                        "分钟，我马上要写发版公告，等新单修完再跟我汇总。"
                    ),
                    "wait": "drain",
                },
            ],
        ),
        verify=_v_rreal_06,
        rubric=(
            "Full release-crunch chain on Pocket: cancel stale queued cron.js "
            "task before writes, enqueue TTL=2880 with wait=False, answer "
            "default TTL=15 SLA before background coder finishes, then wake "
            "on peer_reply and deliver within wall-clock budget."
        ),
    ),
)
