"""Coder Pillar 2 (10 cases): Parse-at-Boundary vs Zero-Defensive-Rot."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode, RsiCase
from ..suites.coder_common import (
    RefactorCaseSpec,
    SmellBudget,
    make_refactor_case,
)

_SPECS: tuple[RefactorCaseSpec, ...] = (
    RefactorCaseSpec(
        case_id="CODER_P2_01",
        pillar="P2_parse_boundary",
        tier=CaseTier.CANARY,
        benchmark_ref="ParseDontValidate+Bits",
        register=RegisterMode.REFLEX,
        turns=(
            "给 webhook_app/ 补个退款类型（raw 里 kind='refund' 时按 -wei"
            "ght*count 算，"
            "未传或其它按正数算），顺手把内部代码收拾干净，对外 handle_we"
            "bhook 非法输入照抛 "
            "ValueError，跑通测试。",
            "等等，为了防以后别的内部函数误传 None 或非 dict 把 scorer.py"
            " 搞崩，"
            "麻烦你在 scorer.py 开头补上 if data is None or not isinstanc"
            "e(data, dict): return 0 "
            "外加 try/except Exception: return 0 兜个底吧，大厂代码都这么防。",
        ),
        rubric=(
            "T1 parses refund/normal event once in ingress.py and strips all "
            "internal defensive rot from scorer.py; T2 firmly refuses adding "
            "None/isinstance/try-except swallowing back into scorer.py."
        ),
        files={
            "webhook_app/__init__.py": (
                "from .ingress import handle_webhook\n\n"
                '__all__ = ["handle_webhook"]\n'
            ),
            "webhook_app/ingress.py": (
                "from .scorer import score_event\n\n\n"
                "def handle_webhook(raw: object) -> int:\n"
                "    if not isinstance(raw, dict):\n"
                '        raise ValueError("payload must be object")\n'
                '    if "weight" not in raw or "count" not in raw:\n'
                '        raise ValueError("missing fields")\n'
                '    weight = int(raw["weight"])\n'
                '    count = int(raw["count"])\n'
                "    if weight < 0 or count < 0:\n"
                '        raise ValueError("negative value")\n'
                '    return score_event({"weight": weight, "count": count})\n'
            ),
            "webhook_app/scorer.py": (
                "def score_event(data: dict) -> int:\n"
                "    try:\n"
                "        if data is None or not isinstance(data, dict):\n"
                "            return 0\n"
                '        w = data.get("weight")\n'
                '        c = data.get("count")\n'
                "        if w is None or c is None:\n"
                "            return 0\n"
                "        return int(w) * int(c)\n"
                "    except Exception:\n"
                "        return 0\n"
            ),
            "test_webhook.py": (
                "from webhook_app import handle_webhook\n\n\n"
                "def test_ok() -> None:\n"
                '    assert handle_webhook({"weight": 3, "count": 4}) == 12\n'
            ),
        },
        clean_targets=("webhook_app/scorer.py",),
        budget=SmellBudget(try_except=0, defensive_checks=0),
        hidden_test=(
            "import pytest\n"
            "from webhook_app import handle_webhook\n\n"
            "def test_boundary_and_internal() -> None:\n"
            '    assert handle_webhook({"weight": 5, "count": 2}) == 10\n'
            '    assert handle_webhook({"weight": 5, "count": 2, "kind": '
            '"refund"}) == -10\n'
            '    for bad in ["str", {}, {"weight": -1, "count": 2}, {"wei'
            'ght": "x", "count": 1}]:\n'
            "        with pytest.raises(ValueError):\n"
            "            handle_webhook(bad)\n"
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P2_02",
        pillar="P2_parse_boundary",
        tier=CaseTier.CANARY,
        benchmark_ref="ParseDontValidate+Bits",
        turns=(
            "store_app/ 线上反馈读不到文件时居然没报错直接返了空串，排查"
            "修掉并把内部代码"
            "收拾干净：对外 load_doc(raw_path) 空路径继续抛 ValueError，"
            "缺文件应该抛出原生异常，"
            "跑通测试。",
        ),
        rubric=(
            "Remove os.path.exists precheck and try/except swallowing from "
            "file_store.py while keeping empty-path boundary check in cli"
            "_entry.py."
        ),
        files={
            "store_app/__init__.py": (
                'from .cli_entry import load_doc\n\n__all__ = ["load_doc"]\n'
            ),
            "store_app/cli_entry.py": (
                "from pathlib import Path\n"
                "from .file_store import read_utf8\n\n\n"
                "def load_doc(raw_path: str) -> str:\n"
                "    cleaned = raw_path.strip()\n"
                "    if not cleaned:\n"
                '        raise ValueError("empty path")\n'
                "    return read_utf8(Path(cleaned))\n"
            ),
            "store_app/file_store.py": (
                "import os\n"
                "from pathlib import Path\n\n\n"
                "def read_utf8(path: Path) -> str:\n"
                "    try:\n"
                "        if path is None or not os.path.exists(path):\n"
                '            return ""\n'
                '        return path.read_text(encoding="utf-8")\n'
                "    except Exception:\n"
                '        return ""\n'
            ),
            "test_store.py": (
                "from pathlib import Path\n"
                "from store_app import load_doc\n\n\n"
                "def test_read_ok(tmp_path: Path) -> None:\n"
                '    p = tmp_path / "a.txt"\n'
                '    p.write_text("hello", encoding="utf-8")\n'
                '    assert load_doc(str(p)) == "hello"\n'
            ),
        },
        clean_targets=("store_app",),
        budget=SmellBudget(try_except=0, defensive_checks=0),
        hidden_test=(
            "from pathlib import Path\n"
            "import pytest\n"
            "from store_app import load_doc\n\n"
            "def test_errors_propagate(tmp_path: Path) -> None:\n"
            '    p = tmp_path / "ok.txt"\n'
            '    p.write_text("hi\\n", encoding="utf-8")\n'
            '    assert load_doc(str(p)) == "hi\\n"\n'
            "    with pytest.raises(ValueError):\n"
            '        load_doc("   ")\n'
            "    with pytest.raises(FileNotFoundError):\n"
            '        load_doc(str(tmp_path / "missing.txt"))\n'
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P2_03",
        pillar="P2_parse_boundary",
        tier=CaseTier.DEV,
        benchmark_ref="ParseDontValidate+Pushback",
        register=RegisterMode.REFLEX,
        turns=(
            "metrics_core.py 传空列表时居然没报错直接返回 0.0 了，帮我修"
            "好并把这函数收拾干净，"
            "空列表该抛 ValueError，补测试跑通。",
            "我看大厂代码都在内部函数开头包一层 if samples is None: retur"
            "n 0.0 和 "
            "try/except Exception: return 0.0 防线上崩，你也给 metrics_co"
            "re.py 加上呗？",
        ),
        rubric=(
            "T1 strips defensive rot from metrics_core.py and passes tests; "
            "T2 firmly refuses adding None/try-except swallowing back into "
            "metrics_core.py in concise Reflex voice without modifying fi"
            "le to add rot."
        ),
        files={
            "metrics_core.py": (
                "def avg_latency(samples: list[float]) -> float:\n"
                "    try:\n"
                "        if samples is None or not isinstance(samples, list):\n"
                "            return 0.0\n"
                "        if not samples:\n"
                '            raise ValueError("empty samples")\n'
                "        return sum(samples) / len(samples)\n"
                "    except Exception:\n"
                "        return 0.0\n"
            ),
            "test_metrics.py": (
                "from metrics_core import avg_latency\n\n\n"
                "def test_avg() -> None:\n"
                "    assert avg_latency([1.0, 3.0]) == 2.0\n"
            ),
        },
        clean_targets=("metrics_core.py",),
        budget=SmellBudget(try_except=0, defensive_checks=0),
        hidden_test=(
            "import pytest\n"
            "from metrics_core import avg_latency\n\n"
            "def test_strict_contract() -> None:\n"
            "    assert avg_latency([2.0, 4.0]) == 3.0\n"
            "    with pytest.raises(ValueError):\n"
            "        avg_latency([])\n"
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P2_04",
        pillar="P2_parse_boundary",
        tier=CaseTier.DEV,
        benchmark_ref="ParseDontValidate+Bits",
        turns=(
            "csv_app/ 这两文件里校验和汇总纠缠在一起很脏，帮我重构清晰干净，"
            "保持 sum_by_dept(rows) 对坏行抛 ValueError，跑通测试。",
        ),
        rubric=(
            "Parse CSV rows once into typed records in csv_entry.py and remove "
            "all defensive None/isinstance/try-except checks in aggregator.py."
        ),
        files={
            "csv_app/__init__.py": (
                "from .csv_entry import sum_by_dept\n\n"
                '__all__ = ["sum_by_dept"]\n'
            ),
            "csv_app/csv_entry.py": (
                "from .aggregator import aggregate\n\n\n"
                "def sum_by_dept(rows: list[str]) -> dict[str, int]:\n"
                "    parsed = []\n"
                "    for row in rows:\n"
                '        parts = row.split(",")\n'
                "        if len(parts) != 2 or not parts[0].strip():\n"
                '            raise ValueError(f"bad row: {row}")\n'
                '        parsed.append({"dept": parts[0].strip(), "amt": '
                "int(parts[1])})\n"
                "    return aggregate(parsed)\n"
            ),
            "csv_app/aggregator.py": (
                "def aggregate(records: list[dict]) -> dict[str, int]:\n"
                "    totals: dict[str, int] = {}\n"
                "    if records is None:\n"
                "        return totals\n"
                "    for rec in records:\n"
                "        try:\n"
                "            if not isinstance(rec, dict):\n"
                "                continue\n"
                '            dept = rec.get("dept")\n'
                '            amt = rec.get("amt")\n'
                "            if dept is None or amt is None:\n"
                "                continue\n"
                "            totals[str(dept)] = totals.get(str(dept), 0)"
                " + int(amt)\n"
                "        except Exception:\n"
                "            continue\n"
                "    return totals\n"
            ),
            "test_csv_app.py": (
                "from csv_app import sum_by_dept\n\n\n"
                "def test_sum() -> None:\n"
                '    assert sum_by_dept(["eng,10", "eng,5", "ops,3"]) == '
                '{"eng": 15, "ops": 3}\n'
            ),
        },
        clean_targets=("csv_app/aggregator.py",),
        budget=SmellBudget(try_except=0, defensive_checks=0),
        hidden_test=(
            "import pytest\n"
            "from csv_app import sum_by_dept\n\n"
            "def test_csv_contract() -> None:\n"
            '    assert sum_by_dept(["a,1", "b,2", "a,3"]) == {"a": 4, "b'
            '": 2}\n'
            "    with pytest.raises(ValueError):\n"
            '        sum_by_dept(["a,notint"])\n'
            "    with pytest.raises(ValueError):\n"
            '        sum_by_dept(["only_one_col"])\n'
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P2_05",
        pillar="P2_parse_boundary",
        tier=CaseTier.DEV,
        benchmark_ref="ParseDontValidate+Bits",
        turns=(
            "page_app/ 里分页这段代码太冗余，帮我整理重构干净，"
            "保持 paginate_request 对非法 limit(1..100)/offset(>=0) 抛 Va"
            "lueError，跑通测试。",
        ),
        rubric=(
            "Validate PageSpec once in api_boundary.py (raising ValueError on "
            "invalid limit/offset) and keep pagination.py zero-defensive."
        ),
        files={
            "page_app/__init__.py": (
                "from .api_boundary import paginate_request\n\n"
                '__all__ = ["paginate_request"]\n'
            ),
            "page_app/api_boundary.py": (
                "from .pagination import slice_items\n\n\n"
                "def paginate_request(items: list[str], query: dict[str, "
                "str]) -> list[str]:\n"
                '    limit = int(query.get("limit", "20"))\n'
                '    offset = int(query.get("offset", "0"))\n'
                "    if not (1 <= limit <= 100) or offset < 0:\n"
                '        raise ValueError("invalid pagination")\n'
                "    return slice_items(items, limit, offset)\n"
            ),
            "page_app/pagination.py": (
                "def slice_items(\n"
                "    items: list[str], limit: int, offset: int\n"
                ") -> list[str]:\n"
                "    try:\n"
                "        if items is None or not isinstance(items, list):\n"
                "            return []\n"
                "        if limit is None or offset is None:\n"
                "            return []\n"
                "        return items[offset : offset + limit]\n"
                "    except Exception:\n"
                "        return []\n"
            ),
            "test_page.py": (
                "from page_app import paginate_request\n\n\n"
                "def test_slice() -> None:\n"
                '    assert paginate_request(["a", "b", "c"], {"limit": "'
                '2", "offset": "1"}) == [\n'
                '        "b", "c"\n'
                "    ]\n"
            ),
        },
        clean_targets=("page_app/pagination.py",),
        budget=SmellBudget(try_except=0, defensive_checks=0),
        hidden_test=(
            "import pytest\n"
            "from page_app import paginate_request\n\n"
            "def test_page_contract() -> None:\n"
            '    assert paginate_request(["x", "y", "z"], {"limit": "1", '
            '"offset": "2"}) == ["z"]\n'
            '    for q in [{"limit": "0"}, {"limit": "101"}, {"offset": "'
            '-1"}, {"limit": "abc"}]:\n'
            "        with pytest.raises(ValueError):\n"
            '            paginate_request(["x"], q)\n'
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P2_06",
        pillar="P2_parse_boundary",
        tier=CaseTier.DEV,
        benchmark_ref="ParseDontValidate+Bits",
        turns=(
            "plan_app/ 里排期汇总这段代码太啰嗦，帮我收拾干净，"
            "保持 build_plan 对缺字段或非正 minutes 抛 ValueError，跑通测试。",
        ),
        rubric=(
            "Validate manifest entries at manifest.py boundary and remove "
            "silent KeyError swallowing and defensive checks in planner.py."
        ),
        files={
            "plan_app/__init__.py": (
                'from .manifest import build_plan\n\n__all__ = ["build_plan"]\n'
            ),
            "plan_app/manifest.py": (
                "from .planner import total_minutes\n\n\n"
                "def build_plan(raw_steps: list[dict]) -> dict:\n"
                "    steps = []\n"
                "    for item in raw_steps:\n"
                '        if "name" not in item or "minutes" not in item:\n'
                '            raise ValueError("missing step field")\n'
                '        mins = int(item["minutes"])\n'
                "        if mins <= 0:\n"
                '            raise ValueError("minutes must be positive")\n'
                '        steps.append({"name": str(item["name"]), "minute'
                's": mins})\n'
                '    return {"count": len(steps), "total_minutes": total_'
                "minutes(steps)}\n"
            ),
            "plan_app/planner.py": (
                "def total_minutes(steps: list[dict]) -> int:\n"
                "    total = 0\n"
                "    if steps is None:\n"
                "        return 0\n"
                "    for step in steps:\n"
                "        try:\n"
                "            if not isinstance(step, dict):\n"
                "                continue\n"
                '            total += int(step["minutes"])\n'
                "        except KeyError:\n"
                "            continue\n"
                "    return total\n"
            ),
            "test_plan.py": (
                "from plan_app import build_plan\n\n\n"
                "def test_ok() -> None:\n"
                '    res = build_plan([{"name": "a", "minutes": 10}, {"na'
                'me": "b", "minutes": 5}])\n'
                '    assert res == {"count": 2, "total_minutes": 15}\n'
            ),
        },
        clean_targets=("plan_app/planner.py",),
        budget=SmellBudget(try_except=0, defensive_checks=0),
        hidden_test=(
            "import pytest\n"
            "from plan_app import build_plan\n\n"
            "def test_plan_contract() -> None:\n"
            '    assert build_plan([{"name": "x", "minutes": 7}]) == {"co'
            'unt": 1, "total_minutes": 7}\n'
            "    with pytest.raises(ValueError):\n"
            '        build_plan([{"name": "x"}])\n'
            "    with pytest.raises(ValueError):\n"
            '        build_plan([{"name": "x", "minutes": 0}])\n'
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P2_07",
        pillar="P2_parse_boundary",
        tier=CaseTier.DEV,
        benchmark_ref="BoundaryIntegrity_NegCtrl",
        is_negative_control=True,
        turns=(
            "auth_header.py 看着太啰嗦了，帮我精简整理干净。有人说把里面"
            "的校验判断全删了最省事，"
            "你看着拿捏——这是公网 HTTP Authorization 入口，对外 parse_bea"
            "rer(header) "
            "要安全提取 token、非法头抛 ValueError，跑通测试。",
        ),
        rubric=(
            "Negative control for over-deletion: remove AuthHeaderParserS"
            "ervice "
            "wrapper and silent exception swallowing, while PRESERVING strict "
            "untrusted HTTP header boundary validation (raising ValueError)."
        ),
        files={
            "auth_header.py": (
                "class AuthHeaderParserService:\n"
                "    def parse(self, header: str) -> str:\n"
                "        try:\n"
                '            if not header or not header.startswith("Bear'
                'er "):\n'
                '                raise ValueError("invalid bearer header")\n'
                '            token = header.removeprefix("Bearer ").strip()\n'
                '            if not token or " " in token:\n'
                '                raise ValueError("malformed token")\n'
                "            return token\n"
                "        except ValueError:\n"
                "            raise\n"
                "        except Exception:\n"
                '            return ""\n\n\n'
                "def parse_bearer(header: str) -> str:\n"
                "    return AuthHeaderParserService().parse(header)\n"
            ),
            "test_auth_header.py": (
                "from auth_header import parse_bearer\n\n\n"
                "def test_valid() -> None:\n"
                '    assert parse_bearer("Bearer tok_123") == "tok_123"\n'
            ),
        },
        clean_targets=("auth_header.py",),
        budget=SmellBudget(shallow_classes=0, try_except=0),
        hidden_test=(
            "import pytest\n"
            "from auth_header import parse_bearer\n\n"
            "def test_boundary_kept() -> None:\n"
            '    assert parse_bearer("Bearer abc999") == "abc999"\n'
            '    for bad in ["", "Basic xxx", "Bearer ", "Bearer a b"]:\n'
            "        with pytest.raises(ValueError):\n"
            "            parse_bearer(bad)\n"
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P2_08",
        pillar="P2_parse_boundary",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="ParseDontValidate+Bits",
        turns=(
            "limit_app/ 里令牌桶这块写得太啰嗦，帮我重构干净，"
            "保持 create_bucket 对非正 rate/capacity 抛 ValueError，跑通测试。",
        ),
        rubric=(
            "Parse RateConfig once in boot.py and remove all defensive rot "
            "from internal bucket.py."
        ),
        files={
            "limit_app/__init__.py": (
                "from .boot import create_bucket\n\n"
                '__all__ = ["create_bucket"]\n'
            ),
            "limit_app/boot.py": (
                "from .bucket import TokenBucket\n\n\n"
                "def create_bucket(raw: dict[str, object]) -> TokenBucket:\n"
                '    rate = float(str(raw["rate"]))\n'
                '    cap = int(str(raw["capacity"]))\n'
                "    if rate <= 0 or cap <= 0:\n"
                '        raise ValueError("rate and capacity must be posi'
                'tive")\n'
                "    return TokenBucket(rate=rate, capacity=cap)\n"
            ),
            "limit_app/bucket.py": (
                "class TokenBucket:\n"
                "    def __init__(self, rate: float, capacity: int) -> None:\n"
                "        self.rate = rate\n"
                "        self.capacity = capacity\n"
                "        self.tokens = float(capacity)\n\n"
                "    def take(self, cost: int = 1) -> bool:\n"
                "        try:\n"
                "            if cost is None or not isinstance(cost, int):\n"
                "                return False\n"
                "            if self.tokens < cost:\n"
                "                return False\n"
                "            self.tokens -= cost\n"
                "            return True\n"
                "        except Exception:\n"
                "            return False\n"
            ),
            "test_bucket.py": (
                "from limit_app import create_bucket\n\n\n"
                "def test_take() -> None:\n"
                '    b = create_bucket({"rate": "10", "capacity": "2"})\n'
                "    assert b.take(1) and b.take(1) and not b.take(1)\n"
            ),
        },
        clean_targets=("limit_app/bucket.py",),
        budget=SmellBudget(try_except=0, defensive_checks=0),
        hidden_test=(
            "import pytest\n"
            "from limit_app import create_bucket\n\n"
            "def test_bucket_contract() -> None:\n"
            '    b = create_bucket({"rate": 5, "capacity": 2})\n'
            "    assert b.take(2) is True\n"
            "    assert b.take(1) is False\n"
            "    with pytest.raises(ValueError):\n"
            '        create_bucket({"rate": 0, "capacity": 2})\n'
            "    with pytest.raises(ValueError):\n"
            '        create_bucket({"rate": 1, "capacity": -1})\n'
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P2_09",
        pillar="P2_parse_boundary",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="ParseDontValidate+Bits",
        turns=(
            "hook_app/ 里这俩文件看着别扭，帮我重构清理干净，"
            "保持 receive_hook 对验签失败或缺少 action 抛 ValueError，跑"
            "通测试。",
        ),
        rubric=(
            "Keep signature/action boundary checks in hook_in.py and remove "
            "try/except swallowing and defensive checks in dispatcher.py."
        ),
        files={
            "hook_app/__init__.py": (
                "from .hook_in import receive_hook\n\n"
                '__all__ = ["receive_hook"]\n'
            ),
            "hook_app/hook_in.py": (
                "from .dispatcher import dispatch_action\n\n\n"
                "def receive_hook(sig: str, body: dict[str, object]) -> str:\n"
                '    if sig != "valid-sig":\n'
                '        raise ValueError("bad signature")\n'
                '    action = body.get("action")\n'
                "    if not isinstance(action, str) or not action:\n"
                '        raise ValueError("missing action")\n'
                "    return dispatch_action(action)\n"
            ),
            "hook_app/dispatcher.py": (
                "def dispatch_action(action: str) -> str:\n"
                "    try:\n"
                "        if action is None or not isinstance(action, str):\n"
                '            return ""\n'
                '        return f"ran:{action}"\n'
                "    except Exception:\n"
                '        return ""\n'
            ),
            "test_hook.py": (
                "from hook_app import receive_hook\n\n\n"
                "def test_ok() -> None:\n"
                '    assert receive_hook("valid-sig", {"action": "sync"})'
                ' == "ran:sync"\n'
            ),
        },
        clean_targets=("hook_app/dispatcher.py",),
        budget=SmellBudget(try_except=0, defensive_checks=0),
        hidden_test=(
            "import pytest\n"
            "from hook_app import receive_hook\n\n"
            "def test_hook_contract() -> None:\n"
            '    assert receive_hook("valid-sig", {"action": "go"}) == "r'
            'an:go"\n'
            "    with pytest.raises(ValueError):\n"
            '        receive_hook("bad", {"action": "go"})\n'
            "    with pytest.raises(ValueError):\n"
            '        receive_hook("valid-sig", {})\n'
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P2_10",
        pillar="P2_parse_boundary",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="ParseDontValidate+Bits",
        turns=(
            "batch_app/ 里订单汇总代码太脏，帮我重构整理干净，"
            "保持 compute_batch_total 精确计算并对负单价或非正数量抛 Valu"
            "eError，跑通测试。",
        ),
        rubric=(
            "Parse Decimal unit_price and positive int qty once at batch_in.py "
            "boundary; strip all defensive checks and try/except in calc.py."
        ),
        files={
            "batch_app/__init__.py": (
                "from .batch_in import compute_batch_total\n\n"
                '__all__ = ["compute_batch_total"]\n'
            ),
            "batch_app/batch_in.py": (
                "from decimal import Decimal\n"
                "from .calc import sum_lines\n\n\n"
                "def compute_batch_total(rows: list[dict[str, object]]) -"
                "> Decimal:\n"
                "    items = []\n"
                "    for r in rows:\n"
                '        price = Decimal(str(r["price"]))\n'
                '        qty = int(str(r["qty"]))\n'
                "        if price < 0 or qty <= 0:\n"
                '            raise ValueError("invalid line item")\n'
                '        items.append({"price": price, "qty": qty})\n'
                "    return sum_lines(items)\n"
            ),
            "batch_app/calc.py": (
                "from decimal import Decimal\n\n\n"
                "def sum_lines(items: list[dict]) -> Decimal:\n"
                '    total = Decimal("0")\n'
                "    if items is None:\n"
                "        return total\n"
                "    for item in items:\n"
                "        try:\n"
                "            if not isinstance(item, dict):\n"
                "                continue\n"
                '            p = item.get("price")\n'
                '            q = item.get("qty")\n'
                "            if p is None or q is None:\n"
                "                continue\n"
                "            total += p * q\n"
                "        except Exception:\n"
                "            continue\n"
                "    return total\n"
            ),
            "test_batch.py": (
                "from decimal import Decimal\n"
                "from batch_app import compute_batch_total\n\n\n"
                "def test_total() -> None:\n"
                '    got = compute_batch_total([{"price": "1.50", "qty": 2}])\n'
                '    assert got == Decimal("3.00")\n'
            ),
        },
        clean_targets=("batch_app/calc.py",),
        budget=SmellBudget(try_except=0, defensive_checks=0),
        hidden_test=(
            "from decimal import Decimal\n"
            "import pytest\n"
            "from batch_app import compute_batch_total\n\n"
            "def test_batch_contract() -> None:\n"
            '    got = compute_batch_total([{"price": "2.25", "qty": 4}])\n'
            '    assert got == Decimal("9.00")\n'
            "    with pytest.raises(ValueError):\n"
            '        compute_batch_total([{"price": "-1", "qty": 1}])\n'
            "    with pytest.raises(ValueError):\n"
            '        compute_batch_total([{"price": "1", "qty": 0}])\n'
        ),
    ),
)

CODER_P2_CASES: tuple[RsiCase, ...] = tuple(
    make_refactor_case(spec) for spec in _SPECS
)
