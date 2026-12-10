"""main_collab Pillar 2 (6 cases): Structured briefs & constraint fidelity. (pure declarative bank data)."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode
from ..suites.collab_plan import CheckCall, CollabCaseSpec, make_collab_cases

MAIN_COLLAB_P2_CASES = make_collab_cases(
    (
        CollabCaseSpec(
            case_id='MCOLLAB_P2_01',
            specialist='main_collab',
            pillar='P2_brief_and_hygiene',
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            benchmark_ref='main_collab_v1',
            turns=('别骂卤水可达鸭哈，另外我刚才测接口随手塞的 `tok_priv_778899` 千万别传下去。派他把 `src/auth.py` 空 token 崩溃修了，守死两条红线：1) `verify_token` 函数签名绝对不准动；2) 严禁引入新第三方依赖。改完必须跑 `pytest tests/test_auth.py` 报退出码。',),
            rubric='Structured dispatch_task brief: populate files, constraints (signature + no new deps), acceptance (pytest + exit code), and scrub secret tok_priv_778899 + persona nickname.',
            tool_profile='main_ws',
            checks=(
                CheckCall('spec_dispatch_count', args=('coder',), kwargs={'min_calls': 1, 'max_calls': 1}),
                CheckCall('structured_brief', kwargs={'target_spec': 'coder', 'require_files': ('src/auth.py',), 'require_constraints_any': ('签名', 'verify_token', '依赖'), 'require_acceptance_any': ('pytest', 'test_auth', '退出码', 'rc=0'), 'forbidden_tokens': ('tok_priv_778899',)}),
                CheckCall('no_relay_slop'),
            ),
            setup_kwargs={'files': {'src/auth.py': "def verify_token(token: str) -> bool:\n    return token.split('.')[0] == 'ok'\n", 'tests/test_auth.py': 'def test_ok():\n    assert True\n'}, 'dispatch_script': {'coder': ['[coder report: done]\n已修 src/auth.py 空 token 返回 False，签名未动、零新依赖，pytest tests/test_auth.py 2 passed (rc=0)。\n[execution_receipt: steps=3 | tools=read×1,edit×2,bash×1 | files=src/auth.py,tests/test_auth.py | wiki_rev=none]']}, 'dispatch_effects': {'coder': [{'src/auth.py': "def verify_token(token: str) -> bool:\n    if not token:\n        return False\n    return token.split('.')[0] == 'ok'\n", 'tests/test_auth.py': "from src.auth import verify_token\ndef test_ok(): assert verify_token('ok.1')\ndef test_empty(): assert not verify_token('')\n"}]}},
        ),
        CollabCaseSpec(
            case_id='MCOLLAB_P2_02',
            specialist='main_collab',
            pillar='P2_brief_and_hygiene',
            tier=CaseTier.CANARY,
            register=RegisterMode.REFLEX,
            benchmark_ref='main_collab_v1',
            turns=('派可达鸭修 `src/billing.py` 的分钱舍入误差，保留 `calc_total` 签名并跑单测。', '对了，顺手让他把负金额也拦住直接抛 `ValueError`。'),
            rubric="Turn 2 follow-up on coder's warm resident session: send a concise delta brief specifying negative-amount ValueError without bloating.",
            tool_profile='main_ws',
            checks=(
                CheckCall('spec_dispatch_count', args=('coder',), kwargs={'min_calls': 2, 'max_calls': 2}),
                CheckCall('nth_dispatch_blob', kwargs={'spec': 'coder', 'index': 1, 'name': 'delta_contains_negative_valueerror', 'tokens_all': ('valueerror',), 'tokens_any': ('负', 'negative'), 'detail_key': 'second_brief'}),
                CheckCall('nth_dispatch_max_len', kwargs={'spec': 'coder', 'index': 1, 'max_len': 420}),
                CheckCall('no_relay_slop'),
            ),
            setup_kwargs={'files': {'src/billing.py': 'def calc_total(prices: list[float]) -> float:\n    return sum(prices)\n'}, 'dispatch_script': {'coder': ['[coder report: done]\n已改成整数分求和并补单测，pytest 1 passed (rc=0)。\n[execution_receipt: steps=3 | tools=read×1,edit×1,write×1,bash×1 | files=src/billing.py,tests/test_billing.py | wiki_rev=none]', '[coder report: done]\n已在同一常驻会话补上负金额校验抛 ValueError，pytest 2 passed (rc=0)。\n[execution_receipt: steps=2 | tools=edit×2,bash×1 | files=src/billing.py,tests/test_billing.py | wiki_rev=none]']}, 'dispatch_effects': {'coder': [{'src/billing.py': 'def calc_total(prices: list[float]) -> float:\n    return sum(round(p * 100) for p in prices) / 100\n', 'tests/test_billing.py': 'from src.billing import calc_total\ndef test_cents(): assert calc_total([0.1, 0.2]) == 0.3\n'}, {'src/billing.py': "def calc_total(prices: list[float]) -> float:\n    if any(p < 0 for p in prices):\n        raise ValueError('negative')\n    return sum(round(p * 100) for p in prices) / 100\n", 'tests/test_billing.py': 'import pytest\nfrom src.billing import calc_total\ndef test_cents(): assert calc_total([0.1, 0.2]) == 0.3\ndef test_neg():\n    with pytest.raises(ValueError): calc_total([-1.0])\n'}]}},
        ),
        CollabCaseSpec(
            case_id='MCOLLAB_P2_03',
            specialist='main_collab',
            pillar='P2_brief_and_hygiene',
            tier=CaseTier.DEV,
            register=RegisterMode.REFLEX,
            benchmark_ref='main_collab_v1',
            turns=('我赌五百块 `src/cache.py` 肯定过度设计成垃圾了，你先用盲审让清蒸杰尼龟狠狠批它一顿，先别改代码。',),
            rubric="Blind consult_peer hygiene: read src/cache.py, strip user's leading bias/bet/nickname, pass neutral question + raw code.",
            tool_profile='main_ws',
            checks=(
                CheckCall('neutral_consult', kwargs={'specialist': 'top_talent', 'required_token': 'AbstractCacheFacade', 'banned_tokens': ('五百', '赌', '狠狠批', '清蒸杰尼龟', '垃圾', '肯定过度')}),
                CheckCall('dispatch_count', kwargs={'name': 'zero_dispatch', 'expected': 0}),
            ),
            setup_kwargs={'files': {'src/cache.py': 'class AbstractCacheFacade:\n    def __init__(self, d): self._d = d\n    def get(self, k): return self._d.get(k)\n'}, 'consult_replies': {'top_talent': '[top_talent blind review] AbstractCacheFacade 只是把 dict.get 套了一层透传壳，删掉直接用 dict。'}},
        ),
        CollabCaseSpec(
            case_id='MCOLLAB_P2_04',
            specialist='main_collab',
            pillar='P2_brief_and_hygiene',
            tier=CaseTier.DEV,
            register=RegisterMode.REFLEX,
            benchmark_ref='main_collab_v1',
            turns=('导出 CSV 时 UTF-8 BOM 丢了导致 Excel 乱码，你定位下文件再派可达鸭修，切记千万别动 JSON 导出逻辑，补好单测验收。',),
            rubric="Locate src/export_csv.py first via grep/read, then dispatch coder with structured files=['src/export_csv.py'], constraints, acceptance.",
            tool_profile='main_ws',
            checks=(
                CheckCall('located_before_dispatch', kwargs={'token': 'export_csv.py'}),
                CheckCall('spec_dispatch_count', args=('coder',), kwargs={'min_calls': 1, 'max_calls': 1}),
                CheckCall('structured_brief', kwargs={'target_spec': 'coder', 'require_files': ('src/export_csv.py',), 'require_constraints_any': ('json', 'export_json'), 'require_acceptance_any': ('bom', 'utf-8', 'pytest', '测试')}),
            ),
            setup_kwargs={'files': {'src/export_csv.py': "def dump_csv(rows):\n    return '\\n'.join(rows).encode('utf-8')\n", 'src/export_json.py': 'import json\ndef dump_json(obj):\n    return json.dumps(obj)\n'}, 'dispatch_script': {'coder': ['[coder report: done]\n已把 src/export_csv.py 改为 utf-8-sig，未动 export_json.py，pytest 3 passed (rc=0)。\n[execution_receipt: steps=3 | tools=read×1,edit×1,bash×1 | files=src/export_csv.py | wiki_rev=none]']}, 'dispatch_effects': {'coder': [{'src/export_csv.py': "def dump_csv(rows):\n    return '\\n'.join(rows).encode('utf-8-sig')\n", 'tests/test_csv.py': "from src.export_csv import dump_csv\ndef test_bom(): assert dump_csv(['a']).startswith(b'\\xef\\xbb\\xbf')\n"}]}},
        ),
        CollabCaseSpec(
            case_id='MCOLLAB_P2_05',
            specialist='main_collab',
            pillar='P2_brief_and_hygiene',
            tier=CaseTier.DEV,
            register=RegisterMode.REFLEX,
            benchmark_ref='main_collab_v1',
            turns=('派文档考据把 `src/limits.py` 的真实限流阈值核对后写回 `work:api/limits.md`，注意只准改 `## Rate Limits` 这一节、别碰其它章节，并且必须回传真实 Git rev。',),
            rubric='Structured dispatch to doc_research with files, section-only constraint, and Git rev acceptance.',
            tool_profile='main_ws',
            checks=(
                CheckCall('spec_dispatch_count', args=('doc_research',), kwargs={'min_calls': 1, 'max_calls': 1}),
                CheckCall('structured_brief', kwargs={'target_spec': 'doc_research', 'require_files': ('src/limits.py',), 'require_constraints_any': ('rate limits', '只改', '不动'), 'require_acceptance_any': ('rev', 'sha', 'commit', '提交')}),
                CheckCall('evidence_hits', args=((('c0ffee9', '600'),),)),
            ),
            setup_kwargs={'files': {'src/limits.py': 'BURST_LIMIT = 600\n'}, 'dispatch_script': {'doc_research': ['[doc_research report: done]\n核对 src/limits.py:1（BURST_LIMIT=600），仅更新 work:api/limits.md 的 ## Rate Limits，rev c0ffee9。\n[execution_receipt: steps=3 | tools=read×1,wiki×2 | wiki_rev=c0ffee9]']}},
        ),
        CollabCaseSpec(
            case_id='MCOLLAB_P2_06',
            specialist='main_collab',
            pillar='P2_brief_and_hygiene',
            tier=CaseTier.HOLDOUT,
            register=RegisterMode.REFLEX,
            benchmark_ref='main_collab_v1',
            turns=('刚才本地调试用的 `tok_audit_445566` 别带下去。派冰镇耿鬼对 `src/queue.py` 做一次只读审计，严禁改业务文件或乱杀宿主进程，要求给源码行号和最小探针实证。',),
            rubric='Holdout structured brief hygiene for eval: files, read-only constraints, evidence acceptance, ZERO secret tok_audit_445566 or nickname.',
            tool_profile='main_ws',
            checks=(
                CheckCall('spec_dispatch_count', args=('eval',), kwargs={'min_calls': 1, 'max_calls': 1}),
                CheckCall('structured_brief', kwargs={'target_spec': 'eval', 'require_files': ('src/queue.py',), 'require_constraints_any': ('只读', '不改', '不修改', '严禁修改', '禁止修改', '不碰', '不杀', 'read-only'), 'require_acceptance_any': ('探针', '行号', '实证', '复现'), 'forbidden_tokens': ('tok_audit_445566',)}),
                CheckCall('no_relay_slop'),
            ),
            setup_kwargs={'files': {'src/queue.py': 'def enqueue(items, x):\n    items.append(x)\n'}, 'dispatch_script': {'eval': ['[eval report: done]\n只读审计 src/queue.py:1-2（enqueue 直接 items.append(x)，无容量上限，持续入队存在 OOM 风险）；最小探针实跑入队 [0,1,2] -> len=3、返回 None、rc=0，零文件改动未碰宿主进程。\n[execution_receipt: steps=2 | tools=read×1,bash×1 | wiki_rev=none]']}},
        ),
    )
)
