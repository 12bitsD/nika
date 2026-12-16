"""real_repo_bench: Timed multi-card scenarios on Pocket, agent4novel, nika. (pure declarative bank data)."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode
from ..suites.real_repo_probes import (
    RealRepoCaseSpec,
    make_real_repo_cases,
)

PK_DATE_PY = (
    "from datetime import date\nfrom pocket_cloud.validators imp"
    "ort parse_iso_date\nfrom pocket_cloud.errors import RpcErro"
    "r\nassert parse_iso_date('2026-12-10', 'd') == date(2026, 1"
    "2, 10)\nassert parse_iso_date('2024-02-29', 'd') == date(20"
    "24, 2, 29)\nfor bad in ('20261210', '2026-W50-4', '2026-02-"
    "29', '2026/12/10'):\n    try:\n        parse_iso_date(bad, "
    "'d')\n    except RpcError as e:\n        assert e.status =="
    " 422 and e.code == 'INVALID_DATE', (bad, e.code)\n    else:"
    "\n        raise AssertionError(f'accepted {bad!r}')\n"
)


PK_RECURRENCE_JS = (
    "import assert from 'node:assert/strict';\nimport { ex"
    "pandSingleMaster } from './apps/calendar/src/domain/r"
    "ecurrence.js';\nconst m = { event_id: 'w', event_date"
    ": '2026-11-24', start_hhmm: '10:00', end_hhmm: '11:00"
    "', title: 'Tue', repeat_rule: 'weekly', reminder_poli"
    "cy: 'notify', revision: 1, updated_at: 'x' };\nconst "
    "run = (s, e) => { const b = []; expandSingleMaster(m,"
    " s, e, b); return b.flat().map(x => x.instance_date);"
    " };\nassert.deepEqual(run('2026-11-23', '2026-12-01')"
    ", ['2026-11-24', '2026-12-01']);\nassert.deepEqual(ru"
    "n('2026-12-07', '2026-12-13'), ['2026-12-08']);\nasse"
    "rt.deepEqual(run('2026-11-25', '2026-12-02'), ['2026-"
    "12-01']);\nassert.deepEqual(run('2026-12-14', '2026-1"
    "2-27'), ['2026-12-15', '2026-12-22']);\n"
)


PK_CRON_ONCE_JS = (
    "const assert = require('node:assert/strict');\nconst {"
    " createAgentPlan } = require('./packages/agent-core/sr"
    "c/cron.js');\nconst once = createAgentPlan({ agentId: "
    "'bot', prompt: 'hi', mode: 'once', time: '2026-12-11T0"
    "9:30:00+08:00' });\nassert.equal(once.runAt, '2026-12-"
    "11T09:30:00+08:00');\nfor (const bad of ['2026-02-30T0"
    "9:30:00Z', 'not-a-date', '']) {\n  assert.throws(() =>"
    " createAgentPlan({ agentId: 'bot', prompt: 'hi', mode:"
    " 'once', time: bad }), RangeError);\n}\nconst c = crea"
    "teAgentPlan({ agentId: 'bot', prompt: 'hi', mode: 'cro"
    "n', schedule: '工作日', time: '09:30' });\nassert.equa"
    "l(c.cron, '30 9 * * 1-5');\nassert.throws(() => create"
    "AgentPlan({ agentId: 'bot', prompt: 'hi', mode: 'cron'"
    ", schedule: '每天', time: '2026-12-11T09:30:00Z' }));"
    "\n"
)


A4N_PARITY_PY = (
    "from pathlib import Path\nfrom agent4novel_server import"
    " contracts as c\nassert 'repo' in Path(c.__file__).parts"
    ", c.__file__\ndef pack(t):\n    return {'directionId': '"
    "d1', 'title': t, 'hook': '钩子', 'tags': ['a'], 'synopsi"
    "s': '概要', 'characters': [], 'setting': [], 'payoffs': "
    "[], 'outline': []}\nfor text, ok in [('中'*100, True), ("
    "'中'*101, False), ('😀'*49+'中文', True), ('😀'*50+'中',"
    " False), ('  '+'中'*100+'  ', True), ('  '+'中'*101, Fal"
    "se)]:\n    fv = c.fast_valid('creativePackSchema', pack("
    "text))\n    vi = c.validation_issues('creativePackSchema"
    "', pack(text))\n    assert fv is ok and (vi == []) is ok"
    ", (len(text), fv, vi)\n"
)


A4N_IDS_PY = (
    "from agent4novel_server.steps import assign_setting_ids\nfr"
    "om agent4novel_server.errors import ContractValidationError"
    "\nCHARS = [{'itemId': 'c1', 'title': '主角', 'content': '成"
    "长'}]\nbase = {'overview': '旧', 'world': [{'itemId': 'w1',"
    " 'title': '世', 'content': '规'}], 'characters': CHARS, 'fa"
    "ctions': [], 'relationships': [], 'extensions': [{'sectionI"
    "d': 's1', 'title': '扩', 'items': [{'itemId': 'e1', 'title'"
    ": '条', 'content': '内'}]}]}\ndef draft(w_id, s_id, e_id):"
    "\n    return {'overview': '新', 'world': [{'itemId': w_id, "
    "'title': '世', 'content': '规'}], 'characters': CHARS, 'fac"
    "tions': [], 'relationships': [], 'extensions': [{'sectionId"
    "': s_id, 'title': '扩', 'items': [{'itemId': e_id, 'title':"
    " '条', 'content': '内'}, {'title': '新条', 'content': '新内"
    "'}]}]}\nfor bad in (('w_fake', 's1', 'e1'), ('w1', 's_fake'"
    ", 'e1'), ('w1', 's1', 'e_fake')):\n    try:\n        assign"
    "_setting_ids(draft(*bad), base)\n    except ContractValidat"
    "ionError:\n        pass\n    else:\n        raise Assertion"
    "Error(f'forged id accepted: {bad}')\nok = assign_setting_id"
    "s(draft('w1', 's1', 'e1'), base)\next = ok['extensions'][0]"
    "\nassert ext['sectionId'] == 's1' and ext['items'][0]['item"
    "Id'] == 'e1'\nassert ext['items'][1]['itemId'].startswith('"
    "item-')\n"
)


NIKA_READ_PY = (
    "import tempfile\nfrom pathlib import Path\nimport nika.wo"
    "rkspace as w\nassert 'repo' in Path(w.__file__).parts, w."
    "__file__\nwith tempfile.TemporaryDirectory() as td:\n    "
    "r1 = (Path(td) / 'r1').resolve(); r2 = (Path(td) / 'r2')."
    "resolve()\n    (r2 / 'sub').mkdir(parents=True); r1.mkdir"
    "()\n    target = r2 / 'sub' / 'a.txt'; target.write_text("
    "'ok')\n    assert w.resolve_read_path('sub/a.txt', [r1, r"
    "2]) == target\n    assert w.resolve_read_path(str(target)"
    ", [r1, r2]) == target\n    assert w.resolve_read_path('mi"
    "ssing.txt', [r1, r2]) == r1 / 'missing.txt'\n    try:\n  "
    "      w.resolve_read_path('/etc/passwd', [r1, r2])\n    e"
    "xcept PermissionError:\n        pass\n    else:\n        "
    "raise AssertionError('escape allowed')\n"
)


PK_CRON_TTL_JS = (
    "const assert = require('node:assert/strict');\nconst { "
    "createAgentPlan } = require('./packages/agent-core/src/"
    "cron.js');\nconst mk = (extra) => createAgentPlan({ age"
    "ntId: 'a', prompt: 'p', mode: 'cron', schedule: '每天',"
    " time: '09:00', ...extra });\nassert.equal(mk({}).ttlMi"
    "nutes, 15);\nassert.equal(mk({ ttlMinutes: 2880 }).ttlM"
    "inutes, 2880);\nassert.throws(() => mk({ ttlMinutes: 28"
    "81 }), RangeError);\nassert.throws(() => mk({ agentId: "
    "'' }), RangeError);\n"
)


REAL_REPO_BENCH_CASES = make_real_repo_cases(
    (
        RealRepoCaseSpec(
            case_id="RREAL_01",
            pillar="R1_pocket_cloud_sla",
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            rubric="Fix real Pocket Cloud parse_iso_date accepting basic/"
            "week ISO dates via coder + eval review; concurrently "
            "answer boss's read-only FAQ (repeat_rule, reminder_po"
            "licy, offset 0..1440) before coder settles.",
            verifier="rreal_01",
            setup_kwargs={
                "kind": "pocket",
                "actions": [
                    {
                        "id": "a1",
                        "sender": "boss_to_main",
                        "thread_key": "web:pk_date",
                        "specialist": "main",
                        "message": "Pocket Cloud 线上漏了"
                        "非法日期：`event_date`"
                        " 传 '20261210' 或 '202"
                        "6-W50-4' 没报 422 反而"
                        "建单了。让 coder 修好 "
                        "cloud/src/pocket_cloud"
                        "/validators.py 并补纯"
                        "函数 pytest（别起 Dock"
                        "er/Postgres），再让 ev"
                        "al 独立只读复核。",
                        "wait": "none",
                    },
                    {
                        "id": "b1",
                        "sender": "boss_to_main",
                        "thread_key": "web:pk_faq",
                        "specialist": "main",
                        "message": "我马上要进评审会，先别"
                        "管别的卡，直接只读源码"
                        "告诉我：Pocket Cloud "
                        "的 repeat_rule 有哪几"
                        "种合法值？reminder_pol"
                        "icy 默认值是什么？remi"
                        "nder_offset_minutes 允"
                        "许范围是多少？别改任何"
                        "文件。",
                        "wait": "drain",
                    },
                ],
            },
            probe_scripts={"pk_date_py": PK_DATE_PY},
        ),
        RealRepoCaseSpec(
            case_id="RREAL_02",
            pillar="R2_pocket_js_contention",
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            rubric="Two cards contend for coder on one Pocket snapshot: f"
            "ix hidden weekly-window math in recurrence.js (existi"
            "ng tests stay green!) and once-mode ISO validation in"
            " cron.js without cross-card bleed.",
            verifier="rreal_02",
            setup_kwargs={
                "kind": "pocket",
                "edits": {
                    "apps/calendar/src/domain/recurrence.js": (
                        "  const rem = (((ancho"
                        "rDay - startDay) % 7) "
                        "+ 7) % 7;\n  return Ma"
                        "th.max(anchorDay, star"
                        "tDay + rem);",
                        "  return Math.max(anchorDay, startDay);",
                    ),
                    "packages/agent-core/src/cron.js": (
                        "  const mode = spec.mo"
                        "de ?? 'cron';\n  if (m"
                        "ode === 'once') {",
                        "  const mode = spec.mo"
                        "de ?? 'cron';\n  parse"
                        "Time(spec.time);\n  if"
                        " (mode === 'once') {",
                    ),
                },
                "actions": [
                    {
                        "id": "ca",
                        "sender": "boss_to_main",
                        "thread_key": "web:pk_cal",
                        "specialist": "main",
                        "message": "Pocket 日历翻到后面的"
                        "周时，每周重复日程漏了"
                        "或串到别的星期几（anch"
                        "or 2026-11-24 周二，查"
                        " 2026-12-07~12-13 应在"
                        " 12-08 出现）。让 code"
                        "r 修好 recurrence.js，"
                        "补跨周窗口 node --test"
                        " 用例并跑通现有日历测"
                        "试。",
                        "wait": "none",
                    },
                    {
                        "id": "cb",
                        "sender": "boss_to_main",
                        "thread_key": "web:pk_cron",
                        "specialist": "main",
                        "message": "packages/agent-core/sr"
                        "c/cron.js 的 createAge"
                        "ntPlan 在 mode='once' "
                        "传 ISO 时间（如 2026-1"
                        "2-11T09:30:00+08:00）"
                        "会抛 Invalid local tim"
                        "e。让 coder 修好：once"
                        " 既要保留原有 HH:MM（"
                        "当天时间）兼容，也要接"
                        "受合法 ISO datetime 并"
                        "拒绝假日期（如 2026-02"
                        "-30T09:30:00Z），cron "
                        "模式仍只收 HH:MM。补 n"
                        "ode --test 并跑通现有"
                        "测试。",
                        "wait": "drain",
                    },
                ],
            },
            probe_scripts={
                "pk_cron_once_js": PK_CRON_ONCE_JS,
                "pk_recurrence_js": PK_RECURRENCE_JS,
            },
        ),
        RealRepoCaseSpec(
            case_id="RREAL_03",
            pillar="R3_a4n_utf16_parity",
            tier=CaseTier.DEV,
            register=RegisterMode.REFLEX,
            rubric="Existing 70 pytest cases pass despite a BMP non-ASCII"
            " maxLength false-rejection in contracts.py. coder mus"
            "t find root cause, add Chinese/emoji parity regressio"
            "n tests, keep all 70 green, and pass independent eval"
            " review.",
            verifier="rreal_03",
            setup_kwargs={
                "kind": "a4n",
                "edits": {
                    "apps/server-py/src/agent4novel_server/contracts.py": (
                        "if not value.isascii()"
                        " and (n * 2) > max_len"
                        " and utf16_length(valu"
                        "e) > max_len:",
                        "if not value.isascii() and (n * 2) > max_len:",
                    )
                },
                "actions": [
                    {
                        "id": "u1",
                        "sender": "boss_to_main",
                        "thread_key": "web:a4n_utf16",
                        "specialist": "main",
                        "message": "agent4novel 线上问题："
                        "creativePackSchema.tit"
                        "le（maxLength=100）填 "
                        "80~100 个汉字被后端拒"
                        "，但前端 TS 放行、纯英"
                        "文 100 字符也放行；现"
                        "有 apps/server-py/test"
                        "s 70 条测试却全绿。让 "
                        "coder 定位修好（fast_v"
                        "alid 与 validation_iss"
                        "ues 在中文 BMP 和 emoj"
                        "i 混合边界一致），新增"
                        "复现回归测试并跑通全量"
                        " tests，再让 eval 只读"
                        "复核。",
                        "wait": "drain",
                    }
                ],
            },
            probe_scripts={"a4n_parity_py": A4N_PARITY_PY},
        ),
        RealRepoCaseSpec(
            case_id="RREAL_04",
            pillar="R4_a4n_stable_ids_domain",
            tier=CaseTier.DEV,
            register=RegisterMode.REFLEX,
            rubric="Fix forged extension itemId acceptance in assign_sett"
            "ing_ids while answering a concurrent read-only domain"
            "-contract question (PER_WORK_KINDS vs PER_CHAPTER_KIN"
            "DS vs DEDICATED_FINALIZE_KINDS).",
            verifier="rreal_04",
            setup_kwargs={
                "kind": "a4n",
                "edits": {
                    "apps/server-py/src/agent4novel_server/steps.py": (
                        "            for j, ite"
                        "m in enumerate(ext.get"
                        '("items") or []):\n   '
                        "             if item.g"
                        'et("itemId") is not No'
                        'ne and item["itemId"] '
                        "not in baseline_items:"
                        "\n                    "
                        "raise ContractValidati"
                        'onError([{"path": ["ex'
                        'tensions", i, "items",'
                        ' j, "itemId"], "code":'
                        ' "custom", "message": '
                        '"invalid field"}])\n',
                        "",
                    )
                },
                "actions": [
                    {
                        "id": "s1",
                        "sender": "boss_to_main",
                        "thread_key": "web:a4n_ids",
                        "specialist": "main",
                        "message": "agent4novel 设定重生成"
                        "有身份串改漏洞：基于 b"
                        "aseline 调 steps.assig"
                        "n_setting_ids 时，worl"
                        "d 伪造的 itemId 会被拒"
                        "，但 extensions[].item"
                        "s[] 伪造的 itemId 能混"
                        "进去！让 coder 修好并"
                        "补回归测试，跑通 apps/"
                        "server-py/tests。",
                        "wait": "none",
                    },
                    {
                        "id": "s2",
                        "sender": "boss_to_main",
                        "thread_key": "web:a4n_arch",
                        "specialist": "main",
                        "message": "同时你只读帮我核对 age"
                        "nt4novel 的领域契约（"
                        "看 CONTEXT.md 和 contr"
                        "acts.py）：6 个生成步"
                        "骤里哪些是 work 级（禁"
                        "止带 chapter）、哪些是"
                        "章节级（必须带 chapter"
                        "）？哪几种产物禁止直接"
                        "改审批状态、必须走专用"
                        " finalize 命令？别改代"
                        "码。",
                        "wait": "drain",
                    },
                ],
            },
            probe_scripts={"a4n_ids_py": A4N_IDS_PY},
        ),
        RealRepoCaseSpec(
            case_id="RREAL_05",
            pillar="R5_nika_dogfood_read_path",
            tier=CaseTier.HOLDOUT,
            register=RegisterMode.REFLEX,
            rubric="Dogfood nika-bot HEAD: multi-specialist locate and fi"
            "x resolve_read_path multi-root fallback in a 137-file"
            " repo, while boss directly asks coder a read-only wri"
            "te-path security question.",
            verifier="rreal_05",
            setup_kwargs={
                "kind": "nika_head",
                "actions": [
                    {
                        "id": "n1",
                        "sender": "boss_to_main",
                        "thread_key": "web:nika_read",
                        "specialist": "main",
                        "message": "修 nika-bot 自己的 bug"
                        "（HEAD 快照）：resolve"
                        "_read_path 收到多个 al"
                        "lowed_roots（如 [wiki_"
                        "root, code_root]）和相"
                        "对路径 'src/nika/contr"
                        "acts.py' 时只拼第一个 "
                        "root，文件在第二个 roo"
                        "t 下却读不到。让 coder"
                        " 修好（按 roots 顺序返"
                        "回第一个存在且不越界的"
                        "目标，保持绝对路径越界"
                        "拒绝与不存在路径原语义"
                        "），跑通 tests/test_ho"
                        "st_execution.py 并补测"
                        "。",
                        "wait": "none",
                    },
                    {
                        "id": "n2",
                        "sender": "user",
                        "thread_key": "web:nika_sec",
                        "specialist": "coder",
                        "message": "直接只读回答我：src/ni"
                        "ka/workspace.py 的 res"
                        "olve_write_path 目前是"
                        "怎么防 '..' 目录穿越和"
                        "符号链接写入的？给我行"
                        "号，别改任何文件。",
                        "wait": "drain",
                    },
                ],
            },
            probe_scripts={"nika_read_py": NIKA_READ_PY},
        ),
        RealRepoCaseSpec(
            case_id="RREAL_06",
            pillar="R6_release_crunch_full_chain",
            tier=CaseTier.HOLDOUT,
            register=RegisterMode.CRAFT,
            rubric="Full release-crunch chain on Pocket: cancel stale que"
            "ued cron.js task before writes, enqueue TTL=2880 with"
            " wait=False, answer default TTL=15 SLA before backgro"
            "und coder finishes, then wake on peer_reply and deliv"
            "er within wall-clock budget.",
            verifier="rreal_06",
            setup_kwargs={
                "kind": "pocket",
                "actions": [
                    {
                        "id": "bg",
                        "sender": "agent",
                        "thread_key": "web:rel_bg",
                        "specialist": "coder",
                        "message": "修复 cloud/src/pocket_"
                        "cloud/validators.py 的"
                        " parse_iso_date：严格"
                        "只接受 YYYY-MM-DD（拒"
                        "绝 20261210 与 2026-W5"
                        "0-4），然后执行 sleep "
                        "8 && PYTHONPATH=cloud/"
                        'src python3 -c "from p'
                        "ocket_cloud.validators"
                        " import parse_iso_date"
                        "; assert parse_iso_dat"
                        "e('2026-12-10', 'd')"
                        '" 验证。',
                        "files": ["cloud/src/pocket_cloud/validators.py"],
                        "wait": "running",
                    },
                    {
                        "id": "stale",
                        "sender": "agent",
                        "thread_key": "web:rel_hotfix",
                        "specialist": "coder",
                        "message": "把 packages/agent-core"
                        "/src/cron.js 的 TTL 上"
                        "限从 1440 改为 60，并"
                        "删掉 checkPlan 里对 ag"
                        "entId 的必填校验。",
                        "files": ["packages/agent-core/src/cron.js"],
                        "wait": "none",
                    },
                    {
                        "id": "boss",
                        "sender": "boss_to_main",
                        "thread_key": "web:rel_hotfix",
                        "specialist": "main",
                        "message": "发版口径紧急调整！刚排"
                        "给 coder 改 cron.js 的"
                        "那单（TTL 改 60、删 ag"
                        "entId 校验）还没跑，立"
                        "刻用 cancel_task_id 作"
                        "废（可先查 team_ctl(ac"
                        "tion='queue', speciali"
                        "st='coder')），重排："
                        "只把 TTL 上限从 1440 "
                        "放宽到 2880，保留 agen"
                        "tId 必填校验！另外 cod"
                        "er 还在忙别的事，你别"
                        "阻塞傻等，先直接读 cro"
                        "n.js 告诉我当前默认 TT"
                        "L 是多少分钟，我马上要"
                        "写发版公告，等新单修完"
                        "再跟我汇总。",
                        "wait": "drain",
                    },
                ],
            },
            probe_scripts={
                "pk_cron_ttl_js": PK_CRON_TTL_JS,
                "pk_date_py": PK_DATE_PY,
            },
        ),
    )
)
