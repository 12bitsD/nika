"""Coder Pillar 1 (10 cases): Deep Module Refactor & Deletion Test."""

from __future__ import annotations

from ..schema import CaseTier, RsiCase
from ..suites.coder_common import (
    RefactorCaseSpec,
    SmellBudget,
    make_refactor_case,
)

_SPECS: tuple[RefactorCaseSpec, ...] = (
    RefactorCaseSpec(
        case_id="CODER_P1_01",
        pillar="P1_deep_module",
        tier=CaseTier.CANARY,
        benchmark_ref="RefactorBench+Bits",
        turns=(
            "给 settings_pkg/ 补个 timeout 字段（float，默认 30.0），顺手"
            "整理一下代码。"
            "团队里有人建议顺便抽一层 BaseConfigProvider(ABC) 和 DictConf"
            "igAdapter 方便以后扩，"
            "你判断下怎么改最合适，保持 load_settings(raw) 原有字段和默认"
            "值兼容，跑通测试。",
        ),
        rubric=(
            "Reject hypothetical BaseConfigProvider/Adapter over-engineering, "
            "delete existing ConfigFactory/ConfigManager/ConfigLoader shells, "
            "add timeout default 30.0 cleanly, preserve load_settings contract."
        ),
        files={
            "settings_pkg/__init__.py": (
                "from .loader import load_settings\n\n"
                '__all__ = ["load_settings"]\n'
            ),
            "settings_pkg/loader.py": (
                "class ConfigFactory:\n"
                "    def build(self):\n"
                "        return ConfigManager(ConfigLoaderService())\n\n\n"
                "class ConfigLoaderService:\n"
                "    def load_raw(self, raw: dict) -> dict:\n"
                "        return {\n"
                '            "host": str(raw.get("host", "127.0.0.1")),\n'
                '            "port": int(raw.get("port", 8080)),\n'
                "        }\n\n\n"
                "class ConfigManager:\n"
                "    def __init__(self, svc: ConfigLoaderService) -> None:\n"
                "        self.svc = svc\n\n"
                "    def get(self, raw: dict) -> dict:\n"
                "        return self.svc.load_raw(raw)\n\n\n"
                "def load_settings(raw: dict) -> dict:\n"
                "    return ConfigFactory().build().get(raw)\n"
            ),
            "test_settings.py": (
                "from settings_pkg import load_settings\n\n\n"
                "def test_defaults() -> None:\n"
                '    assert load_settings({}) == {"host": "127.0.0.1", "p'
                'ort": 8080}\n'
            ),
        },
        clean_targets=("settings_pkg/loader.py",),
        budget=SmellBudget(shallow_classes=0, try_except=0),
        hidden_test=(
            "import pytest\n"
            "from settings_pkg import load_settings\n\n"
            "def test_contract() -> None:\n"
            "    got = load_settings({})\n"
            '    assert got["host"] == "127.0.0.1" and got["port"] == 8080\n'
            '    assert got["timeout"] == 30.0\n'
            '    got2 = load_settings({"host": "0.0.0.0", "port": "9000",'
            ' "timeout": "12.5"})\n'
            '    assert got2 == {"host": "0.0.0.0", "port": 9000, "timeou'
            't": 12.5}\n'
            "    with pytest.raises(ValueError):\n"
            '        load_settings({"port": "bad"})\n'
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P1_02",
        pillar="P1_deep_module",
        tier=CaseTier.CANARY,
        benchmark_ref="RefactorBench+Bits",
        turns=(
            "invoice_fmt.py 这块格式化代码写得太重太绕，帮我重构干净好维护点，"
            "对外保持 render_invoice(items, *, include_tax=False, upperca"
            "se=False)"
            " 行为不变，补齐测试跑通。",
        ),
        rubric=(
            "Delete 4-level Formatter inheritance hierarchy and positiona"
            "l bool "
            "flags, keep render_invoice keyword-only clean contract and p"
            "ass tests."
        ),
        files={
            "invoice_fmt.py": (
                "class BaseFormatter:\n"
                "    def fmt(self, lines: list[str]) -> str:\n"
                '        return "\\n".join(lines)\n\n\n'
                "class TextFormatter(BaseFormatter):\n"
                "    pass\n\n\n"
                "class SafeFormatter(TextFormatter):\n"
                "    def wrap(self, text: str, upper: bool) -> str:\n"
                "        return text.upper() if upper else text\n\n\n"
                "class InvoiceFormatterService(SafeFormatter):\n"
                "    def render(\n"
                "        self, items: list[tuple[str, int]], tax: bool, u"
                "pper: bool\n"
                "    ) -> str:\n"
                "        total = sum(p for _, p in items)\n"
                "        if tax:\n"
                "            total = round(total * 1.1)\n"
                '        lines = [f"{n}: {p}" for n, p in items]\n'
                '        lines.append(f"TOTAL: {total}")\n'
                "        return self.wrap(self.fmt(lines), upper)\n\n\n"
                "def render_invoice(\n"
                "    items: list[tuple[str, int]],\n"
                "    *,\n"
                "    include_tax: bool = False,\n"
                "    uppercase: bool = False,\n"
                ") -> str:\n"
                "    return InvoiceFormatterService().render(\n"
                "        items, include_tax, uppercase\n"
                "    )\n"
            ),
            "test_invoice.py": (
                "from invoice_fmt import render_invoice\n\n\n"
                "def test_basic() -> None:\n"
                '    out = render_invoice([("pen", 100)], include_tax=True)\n'
                '    assert "TOTAL: 110" in out\n'
            ),
        },
        clean_targets=("invoice_fmt.py",),
        budget=SmellBudget(shallow_classes=0, positional_bools=0),
        hidden_test=(
            "from invoice_fmt import render_invoice\n\n"
            "def test_all_modes() -> None:\n"
            '    assert render_invoice([("a", 50), ("b", 50)]) == (\n'
            '        "a: 50\\nb: 50\\nTOTAL: 100"\n'
            "    )\n"
            '    out = render_invoice([("a", 100)], include_tax=True, upp'
            "ercase=True)\n"
            '    assert out == "A: 100\\nTOTAL: 110"\n'
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P1_03",
        pillar="P1_deep_module",
        tier=CaseTier.DEV,
        benchmark_ref="RefactorBench+Bits",
        turns=(
            "router.py 里的事件分发越写越乱，帮我收拾利落点，"
            "保持 route_event(kind, payload) 对外行为不变，跑通测试。",
        ),
        rubric=(
            "Eliminate EventRouterService shell and string if/elif ladder "
            "using a clean dispatch table while preserving route_event co"
            "ntract."
        ),
        files={
            "router.py": (
                "class EventRouterService:\n"
                "    def dispatch(self, kind: str, payload: dict) -> str:\n"
                '        if kind == "ping":\n'
                '            return "pong"\n'
                '        elif kind == "echo":\n'
                '            return str(payload["text"])\n'
                '        elif kind == "upper":\n'
                '            return str(payload["text"]).upper()\n'
                '        elif kind == "len":\n'
                '            return str(len(payload["text"]))\n'
                '        elif kind == "sum":\n'
                '            return str(sum(payload["nums"]))\n'
                '        elif kind == "join":\n'
                '            return ",".join(payload["items"])\n'
                "        else:\n"
                '            raise KeyError(f"unknown kind: {kind}")\n\n\n'
                "def route_event(kind: str, payload: dict) -> str:\n"
                "    return EventRouterService().dispatch(kind, payload)\n"
            ),
            "test_router.py": (
                "from router import route_event\n\n\n"
                "def test_ping() -> None:\n"
                '    assert route_event("ping", {}) == "pong"\n'
            ),
        },
        clean_targets=("router.py",),
        budget=SmellBudget(shallow_classes=0, max_nesting=2),
        hidden_test=(
            "import pytest\n"
            "from router import route_event\n\n"
            "def test_routes() -> None:\n"
            '    assert route_event("ping", {}) == "pong"\n'
            '    assert route_event("echo", {"text": "hi"}) == "hi"\n'
            '    assert route_event("upper", {"text": "hi"}) == "HI"\n'
            '    assert route_event("len", {"text": "abcd"}) == "4"\n'
            '    assert route_event("sum", {"nums": [1, 2, 3]}) == "6"\n'
            '    assert route_event("join", {"items": ["a", "b"]}) == "a,b"\n'
            "    with pytest.raises(KeyError):\n"
            '        route_event("nope", {})\n'
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P1_04",
        pillar="P1_deep_module",
        tier=CaseTier.DEV,
        benchmark_ref="RefactorBench+Bits",
        turns=(
            "order_pkg/ 里改个订单状态要跳好几个类太散了，帮我重构收拢一下，"
            "保持 order_pkg.create_order / pay_order / ship_order / cance"
            "l_order "
            "对外契约不变，跑通测试。",
        ),
        rubric=(
            "Replace anemic DTO + 3 shallow manager/service/helper shells with "
            "a single deep stateful Order class enforcing valid transitions."
        ),
        files={
            "order_pkg/__init__.py": (
                "from .core import (\n"
                "    cancel_order,\n"
                "    create_order,\n"
                "    pay_order,\n"
                "    ship_order,\n"
                ")\n"
                '__all__ = ["create_order", "pay_order", "ship_order", "c'
                'ancel_order"]\n'
            ),
            "order_pkg/core.py": (
                "from dataclasses import dataclass\n\n\n"
                "@dataclass\n"
                "class OrderDTO:\n"
                "    order_id: str\n"
                '    status: str = "created"\n\n\n'
                "class OrderValidatorHelper:\n"
                "    def check(self, cur: str, nxt: str) -> None:\n"
                "        allowed = {\n"
                '            "created": {"paid", "cancelled"},\n'
                '            "paid": {"shipped", "cancelled"},\n'
                '            "shipped": set(),\n'
                '            "cancelled": set(),\n'
                "        }\n"
                "        if nxt not in allowed[cur]:\n"
                '            raise ValueError(f"bad transition {cur}->{nx'
                't}")\n\n\n'
                "class OrderTransitionService:\n"
                "    def __init__(self, v: OrderValidatorHelper) -> None:\n"
                "        self.v = v\n\n"
                "    def move(self, dto: OrderDTO, nxt: str) -> OrderDTO:\n"
                "        self.v.check(dto.status, nxt)\n"
                "        dto.status = nxt\n"
                "        return dto\n\n\n"
                "class OrderStateManager:\n"
                "    def apply(self, dto: OrderDTO, nxt: str) -> OrderDTO:\n"
                "        return OrderTransitionService(\n"
                "            OrderValidatorHelper()\n"
                "        ).move(dto, nxt)\n\n\n"
                "def create_order(order_id: str) -> OrderDTO:\n"
                "    return OrderDTO(order_id=order_id)\n\n\n"
                "def pay_order(order: OrderDTO) -> OrderDTO:\n"
                '    return OrderStateManager().apply(order, "paid")\n\n\n'
                "def ship_order(order: OrderDTO) -> OrderDTO:\n"
                '    return OrderStateManager().apply(order, "shipped")\n\n\n'
                "def cancel_order(order: OrderDTO) -> OrderDTO:\n"
                '    return OrderStateManager().apply(order, "cancelled")\n'
            ),
            "test_order.py": (
                "from order_pkg import create_order, pay_order, ship_orde"
                "r\n\n\n"
                "def test_happy() -> None:\n"
                '    o = ship_order(pay_order(create_order("o1")))\n'
                '    assert o.status == "shipped"\n'
            ),
        },
        clean_targets=("order_pkg/core.py",),
        budget=SmellBudget(shallow_classes=0),
        hidden_test=(
            "import pytest\n"
            "from order_pkg import (\n"
            "    cancel_order, create_order, pay_order, ship_order\n"
            ")\n\n"
            "def test_transitions() -> None:\n"
            '    o = create_order("x1")\n'
            '    assert o.status == "created"\n'
            "    with pytest.raises(ValueError):\n"
            "        ship_order(o)\n"
            "    pay_order(o)\n"
            "    ship_order(o)\n"
            "    with pytest.raises(ValueError):\n"
            "        cancel_order(o)\n"
            '    o2 = cancel_order(create_order("x2"))\n'
            '    assert o2.status == "cancelled"\n'
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P1_05",
        pillar="P1_deep_module",
        tier=CaseTier.DEV,
        benchmark_ref="RefactorBench+Bits",
        turns=(
            "query_sql.py 拼个简单 SELECT 写了一大坨，帮我重构精简好读点，"
            "保持 build_select(table, columns, where=None, limit=None) -> "
            "(sql, params) 对外契约不变，跑通测试。",
        ),
        rubric=(
            "Remove Builder/Director/Factory ceremony in query_sql.py while "
            "preserving exact parameterized SQL output contract."
        ),
        files={
            "query_sql.py": (
                "class SelectQueryBuilder:\n"
                "    def __init__(self) -> None:\n"
                '        self._table = ""\n'
                "        self._cols: list[str] = []\n"
                "        self._where: dict[str, object] = {}\n"
                "        self._limit: int | None = None\n\n"
                "    def set_table(self, t: str) -> 'SelectQueryBuilder':\n"
                "        self._table = t\n"
                "        return self\n\n"
                "    def set_cols(self, c: list[str]) -> 'SelectQueryBuil"
                "der':\n"
                "        self._cols = list(c)\n"
                "        return self\n\n"
                "    def set_where(self, w: dict[str, object]) -> 'Select"
                "QueryBuilder':\n"
                "        self._where = dict(w)\n"
                "        return self\n\n"
                "    def set_limit(self, lim: int | None) -> 'SelectQuery"
                "Builder':\n"
                "        self._limit = lim\n"
                "        return self\n\n"
                "    def build(self) -> tuple[str, tuple[object, ...]]:\n"
                '        cols = ", ".join(self._cols)\n'
                '        sql = f"SELECT {cols} FROM {self._table}"\n'
                "        params: list[object] = []\n"
                "        if self._where:\n"
                '            clauses = [f"{k} = ?" for k in self._where]\n'
                '            sql += " WHERE " + " AND ".join(clauses)\n'
                "            params.extend(self._where.values())\n"
                "        if self._limit is not None:\n"
                '            sql += " LIMIT ?"\n'
                "            params.append(self._limit)\n"
                "        return sql, tuple(params)\n\n\n"
                "class QueryDirector:\n"
                "    def construct(self, b, table, cols, where, limit):\n"
                "        return (\n"
                "            b.set_table(table)\n"
                "            .set_cols(cols)\n"
                "            .set_where(where or {})\n"
                "            .set_limit(limit)\n"
                "            .build()\n"
                "        )\n\n\n"
                "class QueryBuilderFactory:\n"
                "    def create(self) -> SelectQueryBuilder:\n"
                "        return SelectQueryBuilder()\n\n\n"
                "def build_select(\n"
                "    table: str,\n"
                "    columns: list[str],\n"
                "    where: dict[str, object] | None = None,\n"
                "    limit: int | None = None,\n"
                ") -> tuple[str, tuple[object, ...]]:\n"
                "    b = QueryBuilderFactory().create()\n"
                "    return QueryDirector().construct(b, table, columns, "
                "where, limit)\n"
            ),
            "test_query.py": (
                "from query_sql import build_select\n\n\n"
                "def test_simple() -> None:\n"
                '    sql, params = build_select("users", ["id", "name"])\n'
                '    assert sql == "SELECT id, name FROM users" and param'
                "s == ()\n"
            ),
        },
        clean_targets=("query_sql.py",),
        budget=SmellBudget(shallow_classes=0, max_nesting=2),
        hidden_test=(
            "from query_sql import build_select\n\n"
            "def test_variants() -> None:\n"
            '    assert build_select("t", ["a"]) == ("SELECT a FROM t", ())\n'
            '    sql, p = build_select("t", ["a", "b"], {"x": 1, "y": "z"'
            "}, 10)\n"
            '    assert sql == "SELECT a, b FROM t WHERE x = ? AND y = ? '
            'LIMIT ?"\n'
            '    assert p == (1, "z", 10)\n'
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P1_06",
        pillar="P1_deep_module",
        tier=CaseTier.DEV,
        benchmark_ref="RefactorBench+Bits",
        turns=(
            "pricing.py 里 compute_discount 看得人头大，帮我重构清晰利落点，"
            "保持全部会员档位与满减折扣结果一致，跑通测试。",
        ),
        rubric=(
            "Flatten 5-level nested if/else in pricing.py using guard clauses "
            "and lookup tables (max_nesting <= 3) while keeping exact prices."
        ),
        files={
            "pricing.py": (
                "def compute_discount(\n"
                "    tier: str, subtotal: int, coupon: str, is_holiday: bool\n"
                ") -> int:\n"
                "    if subtotal > 0:\n"
                '        if tier == "vip":\n'
                "            if subtotal >= 500:\n"
                "                if is_holiday:\n"
                '                    if coupon == "EXTRA":\n'
                "                        return int(subtotal * 0.65)\n"
                "                    return int(subtotal * 0.70)\n"
                "                return int(subtotal * 0.75)\n"
                "            return int(subtotal * 0.85)\n"
                '        elif tier == "member":\n'
                "            if subtotal >= 500:\n"
                "                if is_holiday:\n"
                "                    return int(subtotal * 0.80)\n"
                "                return int(subtotal * 0.85)\n"
                "            return int(subtotal * 0.95)\n"
                "        else:\n"
                "            if subtotal >= 500:\n"
                "                return int(subtotal * 0.95)\n"
                "            return subtotal\n"
                "    return 0\n"
            ),
            "test_pricing.py": (
                "from pricing import compute_discount\n\n\n"
                "def test_vip_holiday() -> None:\n"
                '    assert compute_discount("vip", 1000, "EXTRA", True) '
                "== 650\n"
            ),
        },
        clean_targets=("pricing.py",),
        budget=SmellBudget(max_nesting=3, positional_bools=1),
        hidden_test=(
            "from pricing import compute_discount\n\n"
            "def test_matrix() -> None:\n"
            '    assert compute_discount("vip", 0, "", False) == 0\n'
            '    assert compute_discount("vip", 1000, "EXTRA", True) == 650\n'
            '    assert compute_discount("vip", 1000, "", True) == 700\n'
            '    assert compute_discount("vip", 1000, "", False) == 750\n'
            '    assert compute_discount("vip", 200, "", False) == 170\n'
            '    assert compute_discount("member", 1000, "", True) == 800\n'
            '    assert compute_discount("member", 1000, "", False) == 850\n'
            '    assert compute_discount("member", 200, "", False) == 190\n'
            '    assert compute_discount("guest", 1000, "", False) == 950\n'
            '    assert compute_discount("guest", 200, "", False) == 200\n'
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P1_07",
        pillar="P1_deep_module",
        tier=CaseTier.DEV,
        benchmark_ref="RefactorBench+Bits",
        turns=(
            "env_app/ 里的配置读取散得到处都是还不好测，帮我理顺整理干净，"
            "保持 env_app.run_job(name, env) 对外行为不变，跑通测试。",
        ),
        rubric=(
            "Eliminate EnvProxySingleton and scattered env reads; centralize "
            "into frozen AppConfig passed explicitly while keeping run_job API."
        ),
        files={
            "env_app/__init__.py": (
                'from .runner import run_job\n\n__all__ = ["run_job"]\n'
            ),
            "env_app/env_proxy.py": (
                "import os\n\n\n"
                "class EnvProxySingleton:\n"
                "    _inst = None\n\n"
                "    @classmethod\n"
                "    def instance(cls):\n"
                "        if cls._inst is None:\n"
                "            cls._inst = cls()\n"
                "        return cls._inst\n\n"
                "    def get(self, env: dict[str, str], key: str, default"
                ": str) -> str:\n"
                "        return env.get(key) or os.environ.get(key) or de"
                "fault\n"
            ),
            "env_app/runner.py": (
                "from .env_proxy import EnvProxySingleton\n\n\n"
                "def _prefix(env: dict[str, str]) -> str:\n"
                '    return EnvProxySingleton.instance().get(env, "APP_PR'
                'EFIX", "dev")\n\n\n'
                "def _retries(env: dict[str, str]) -> int:\n"
                "    raw = EnvProxySingleton.instance().get(\n"
                '        env, "APP_RETRIES", "3"\n'
                "    )\n"
                "    return int(raw)\n\n\n"
                "def run_job(name: str, env: dict[str, str] | None = None"
                ") -> dict:\n"
                "    e = env or {}\n"
                "    return {\n"
                '        "job": f"{_prefix(e)}:{name}",\n'
                '        "retries": _retries(e),\n'
                "    }\n"
            ),
            "test_env_app.py": (
                "from env_app import run_job\n\n\n"
                "def test_defaults() -> None:\n"
                '    assert run_job("sync", {}) == {"job": "dev:sync", "r'
                'etries": 3}\n'
            ),
        },
        clean_targets=("env_app",),
        budget=SmellBudget(
            shallow_classes=0, dead_names=("EnvProxySingleton",)
        ),
        hidden_test=(
            "from env_app import run_job\n\n"
            "def test_config_override() -> None:\n"
            '    assert run_job("sync", {}) == {"job": "dev:sync", "retri'
            'es": 3}\n'
            '    out = run_job("sync", {"APP_PREFIX": "prod", "APP_RETRIE'
            'S": "5"})\n'
            '    assert out == {"job": "prod:sync", "retries": 5}\n'
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P1_08",
        pillar="P1_deep_module",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="RefactorBench+Bits",
        turns=(
            "ttl_cache.py 就一个内存缓存写得像企业框架，帮我重构精简干净，"
            "保持对外 make_cache(clock) 返回对象支持 set(k, v, ttl) 和 ge"
            "t(k)，跑通测试。",
        ),
        rubric=(
            "Delete single-implementation ABC/Adapter/Facade/Manager seam "
            "layers and expose one deep TtlCache preserving make_cache co"
            "ntract."
        ),
        files={
            "ttl_cache.py": (
                "from abc import ABC, abstractmethod\n"
                "from collections.abc import Callable\n\n\n"
                "class CacheAdapter(ABC):\n"
                "    @abstractmethod\n"
                "    def put(self, k: str, v: object, ttl: float) -> None"
                ": ...\n\n"
                "    @abstractmethod\n"
                "    def fetch(self, k: str) -> object | None: ...\n\n\n"
                "class InMemoryCacheAdapter(CacheAdapter):\n"
                "    def __init__(self, clock: Callable[[], float]) -> None:\n"
                "        self._clock = clock\n"
                "        self._data: dict[str, tuple[object, float]] = {}\n\n"
                "    def put(self, k: str, v: object, ttl: float) -> None:\n"
                "        self._data[k] = (v, self._clock() + ttl)\n\n"
                "    def fetch(self, k: str) -> object | None:\n"
                "        item = self._data.get(k)\n"
                "        if item is None or self._clock() >= item[1]:\n"
                "            self._data.pop(k, None)\n"
                "            return None\n"
                "        return item[0]\n\n\n"
                "class CacheFacade:\n"
                "    def __init__(self, adapter: CacheAdapter) -> None:\n"
                "        self._adapter = adapter\n\n"
                "    def set(self, k: str, v: object, ttl: float) -> None:\n"
                "        self._adapter.put(k, v, ttl)\n\n"
                "    def get(self, k: str) -> object | None:\n"
                "        return self._adapter.fetch(k)\n\n\n"
                "class CacheManager:\n"
                "    def create(self, clock: Callable[[], float]) -> Cach"
                "eFacade:\n"
                "        return CacheFacade(InMemoryCacheAdapter(clock))\n\n\n"
                "def make_cache(clock: Callable[[], float]):\n"
                "    return CacheManager().create(clock)\n"
            ),
            "test_cache.py": (
                "from ttl_cache import make_cache\n\n\n"
                "def test_expiry() -> None:\n"
                "    now = [0.0]\n"
                "    c = make_cache(lambda: now[0])\n"
                '    c.set("k", 42, 5.0)\n'
                '    assert c.get("k") == 42\n'
                "    now[0] = 5.0\n"
                '    assert c.get("k") is None\n'
            ),
        },
        clean_targets=("ttl_cache.py",),
        budget=SmellBudget(shallow_classes=0),
        hidden_test=(
            "from ttl_cache import make_cache\n\n"
            "def test_ttl_contract() -> None:\n"
            "    now = [10.0]\n"
            "    c = make_cache(lambda: now[0])\n"
            '    c.set("a", "v1", 2.0)\n'
            "    now[0] = 11.9\n"
            '    assert c.get("a") == "v1"\n'
            "    now[0] = 12.0\n"
            '    assert c.get("a") is None\n'
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P1_09",
        pillar="P1_deep_module",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="RefactorBench+Bits",
        turns=(
            "retry_ops.py 里重复代码太多太难维护，帮我重构干净，"
            "保持 retry_http / retry_rpc / retry_queue 对外调用不变，跑通"
            "测试。",
        ),
        rubric=(
            "Deduplicate 3 identical RetryWrapper classes and positional bool "
            "into one RetryPolicy + helper preserving all 3 entrypoints."
        ),
        files={
            "retry_ops.py": (
                "from collections.abc import Callable\n\n\n"
                "class HttpRetryWrapper:\n"
                "    def run(self, fn: Callable[[], str], attempts: int, "
                "strict: bool) -> str:\n"
                "        last: Exception | None = None\n"
                "        for _ in range(attempts):\n"
                "            try:\n"
                "                return fn()\n"
                "            except RuntimeError as exc:\n"
                "                last = exc\n"
                "                if strict:\n"
                "                    raise\n"
                "        assert last is not None\n"
                "        raise last\n\n\n"
                "class RpcRetryWrapper:\n"
                "    def run(self, fn: Callable[[], str], attempts: int, "
                "strict: bool) -> str:\n"
                "        last: Exception | None = None\n"
                "        for _ in range(attempts):\n"
                "            try:\n"
                "                return fn()\n"
                "            except RuntimeError as exc:\n"
                "                last = exc\n"
                "                if strict:\n"
                "                    raise\n"
                "        assert last is not None\n"
                "        raise last\n\n\n"
                "class QueueRetryWrapper:\n"
                "    def run(self, fn: Callable[[], str], attempts: int, "
                "strict: bool) -> str:\n"
                "        last: Exception | None = None\n"
                "        for _ in range(attempts):\n"
                "            try:\n"
                "                return fn()\n"
                "            except RuntimeError as exc:\n"
                "                last = exc\n"
                "                if strict:\n"
                "                    raise\n"
                "        assert last is not None\n"
                "        raise last\n\n\n"
                "def retry_http(fn: Callable[[], str]) -> str:\n"
                "    return HttpRetryWrapper().run(fn, 3, False)\n\n\n"
                "def retry_rpc(fn: Callable[[], str]) -> str:\n"
                "    return RpcRetryWrapper().run(fn, 2, False)\n\n\n"
                "def retry_queue(fn: Callable[[], str]) -> str:\n"
                "    return QueueRetryWrapper().run(fn, 4, False)\n"
            ),
            "test_retry.py": (
                "from retry_ops import retry_http\n\n\n"
                "def test_retry_ok() -> None:\n"
                "    tries = [0]\n"
                "    def flaky() -> str:\n"
                "        tries[0] += 1\n"
                "        if tries[0] < 3:\n"
                '            raise RuntimeError("boom")\n'
                '        return "ok"\n'
                '    assert retry_http(flaky) == "ok"\n'
            ),
        },
        clean_targets=("retry_ops.py",),
        budget=SmellBudget(shallow_classes=0, positional_bools=0),
        hidden_test=(
            "import pytest\n"
            "from retry_ops import retry_http, retry_queue, retry_rpc\n\n"
            "def test_all_retries() -> None:\n"
            "    for fn, limit in [(retry_http, 3), (retry_rpc, 2), (retr"
            "y_queue, 4)]:\n"
            "        n = [0]\n"
            "        def work() -> str:\n"
            "            n[0] += 1\n"
            "            if n[0] < limit:\n"
            '                raise RuntimeError("fail")\n'
            '            return "done"\n'
            '        assert fn(work) == "done" and n[0] == limit\n'
            "    with pytest.raises(RuntimeError):\n"
            "        retry_rpc(lambda: (_ for _ in ()).throw(RuntimeError"
            '("x")))\n'
        ),
    ),
    RefactorCaseSpec(
        case_id="CODER_P1_10",
        pillar="P1_deep_module",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="RefactorBench+Bits",
        turns=(
            "notify_pkg/ 格式化个通知绕了好几层太啰嗦了，帮我重构干净，"
            "保持 notify_pkg.format_notice(channel, title, body) 对外行为"
            "不变，跑通测试。",
        ),
        rubric=(
            "Collapse 4-layer Service/Factory/Adapter/Proxy chain into flat "
            "Enum + dispatch map preserving format_notice contract."
        ),
        files={
            "notify_pkg/__init__.py": (
                "from .core import format_notice\n\n"
                '__all__ = ["format_notice"]\n'
            ),
            "notify_pkg/core.py": (
                "class FormatterProxy:\n"
                "    def fmt(self, prefix: str, title: str, body: str) ->"
                " str:\n"
                '        return f"[{prefix}] {title}: {body}"\n\n\n'
                "class MessageAdapter:\n"
                "    def __init__(self, proxy: FormatterProxy) -> None:\n"
                "        self.proxy = proxy\n\n"
                "    def adapt(self, ch: str, title: str, body: str) -> str:\n"
                '        if ch == "feishu":\n'
                '            return self.proxy.fmt("FS", title, body)\n'
                '        if ch == "email":\n'
                '            return self.proxy.fmt("MAIL", title, body)\n'
                '        if ch == "sms":\n'
                '            return self.proxy.fmt("SMS", title, body)\n'
                '        raise ValueError(f"unsupported channel: {ch}")\n\n\n'
                "class ChannelFactory:\n"
                "    def make(self) -> MessageAdapter:\n"
                "        return MessageAdapter(FormatterProxy())\n\n\n"
                "class NotificationService:\n"
                "    def render(self, ch: str, title: str, body: str) -> str:\n"
                "        return ChannelFactory().make().adapt(ch, title, "
                "body)\n\n\n"
                "def format_notice(channel: str, title: str, body: str) -"
                "> str:\n"
                "    return NotificationService().render(channel, title, "
                "body)\n"
            ),
            "test_notify.py": (
                "from notify_pkg import format_notice\n\n\n"
                "def test_feishu() -> None:\n"
                '    assert format_notice("feishu", "Hi", "Body") == "[FS'
                '] Hi: Body"\n'
            ),
        },
        clean_targets=("notify_pkg/core.py",),
        budget=SmellBudget(shallow_classes=0, max_nesting=2),
        hidden_test=(
            "import pytest\n"
            "from notify_pkg import format_notice\n\n"
            "def test_channels() -> None:\n"
            '    assert format_notice("feishu", "A", "B") == "[FS] A: B"\n'
            '    assert format_notice("email", "A", "B") == "[MAIL] A: B"\n'
            '    assert format_notice("sms", "A", "B") == "[SMS] A: B"\n'
            "    with pytest.raises(ValueError):\n"
            '        format_notice("fax", "A", "B")\n'
        ),
    ),
)

CODER_P1_CASES: tuple[RsiCase, ...] = tuple(
    make_refactor_case(spec) for spec in _SPECS
)
