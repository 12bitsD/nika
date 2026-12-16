"""Package-level runtime import DAG and root layout guard for src/nika.

Locks the one-way package layering after moving flat modules into subpackages:
  root leaves -> core -> models/storage -> workspace/skills/memory/im
              -> runtime -> watch -> web -> daemon/cli

`src/nika/eval/` is the standalone benchmark/RSI suite (which exercises every
application layer) and is intentionally outside the application package DAG.
"""

from __future__ import annotations

import ast
from collections import defaultdict, deque
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "nika"

ALLOWED_ROOT_PY_FILES = frozenset(
    {
        "__init__.py",
        "contracts.py",
        "config.py",
        "cli.py",
        "ops.py",
        "error_view.py",
        "redaction.py",
        "timing.py",
        "proc.py",
        "tool_compact.py",
        "model_catalog.py",
        "model_routes.py",
        "im_settings.py",
    }
)

EXPECTED_SUBPACKAGES = frozenset(
    {
        "core",
        "models",
        "storage",
        "workspace",
        "skills",
        "memory",
        "im",
        "runtime",
        "watch",
        "web",
        "daemon",
        "formal",
    }
)

# Allowed runtime dependency targets for each application package ("root" means
# top-level src/nika/*.py modules such as contracts/config/error_view).
ALLOWED_TARGETS: dict[str, frozenset[str]] = {
    "root": frozenset({"root"}),
    "cli": frozenset({"root", "core", "models", "storage", "workspace", "skills", "memory", "im", "runtime", "watch", "web", "daemon", "formal"}),
    "core": frozenset({"root"}),
    "models": frozenset({"root", "core"}),
    "storage": frozenset({"root", "core"}),
    "workspace": frozenset({"root", "core", "storage"}),
    "formal": frozenset({"root", "core", "workspace"}),
    "skills": frozenset({"root", "core", "storage", "workspace", "memory"}),
    "memory": frozenset({"root", "core", "storage", "workspace"}),
    "im": frozenset({"root", "core", "storage"}),
    "runtime": frozenset({"root", "core", "models", "storage", "workspace", "skills", "memory", "im", "formal"}),
    "watch": frozenset({"root", "core", "storage", "workspace", "runtime"}),
    "web": frozenset({"root", "core", "storage", "workspace", "skills", "memory", "im", "runtime", "watch"}),
    "daemon": frozenset({"root", "core", "models", "storage", "workspace", "skills", "memory", "im", "runtime", "watch", "web", "formal"}),
}


CLI_MODULES = frozenset({"cli", "ops"})


def _pkg_of_module(mod: str) -> str:
    parts = mod.split(".")
    if len(parts) == 2 and (SRC_ROOT / parts[1]).is_dir():
        return parts[1]
    if len(parts) <= 2:
        leaf = parts[1] if len(parts) == 2 else ""
        return "cli" if leaf in CLI_MODULES else "root"
    return parts[1]


def _scan_file_edges(
    py: Path,
) -> tuple[set[tuple[str, str, str]], set[tuple[str, str, str]]]:
    rel = py.relative_to(SRC_ROOT)
    parts = list(rel.with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    src_mod = ".".join(("nika", *parts))
    src_pkg = src_mod if py.name == "__init__.py" else src_mod.rsplit(".", 1)[0]
    sp = _pkg_of_module(src_mod)
    tree = ast.parse(py.read_text(encoding="utf-8"))
    top_found: set[tuple[str, str, str]] = set()
    deferred_found: set[tuple[str, str, str]] = set()

    def record(target_mod: str, lineno: int, *, deferred: bool) -> None:
        tp = _pkg_of_module(target_mod)
        if tp != sp:
            bucket = deferred_found if deferred else top_found
            bucket.add((sp, tp, f"{rel}:{lineno}"))

    def visit(
        node: ast.AST, *, type_checking: bool = False, in_func: bool = False
    ) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            in_func = True
        if isinstance(node, ast.If):
            is_tc = (
                isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING"
            ) or (
                isinstance(node.test, ast.Attribute)
                and node.test.attr == "TYPE_CHECKING"
            )
            for stmt in node.body:
                visit(stmt, type_checking=type_checking or is_tc, in_func=in_func)
            for stmt in node.orelse:
                visit(stmt, type_checking=type_checking, in_func=in_func)
            return
        if not type_checking:
            if isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module and node.module.startswith("nika"):
                    record(node.module, node.lineno, deferred=in_func)
                elif node.level > 0:
                    pparts = src_pkg.split(".")
                    base = ".".join(pparts[: len(pparts) - (node.level - 1)])
                    target = f"{base}.{node.module}" if node.module else base
                    record(target, node.lineno, deferred=in_func)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("nika"):
                        record(alias.name, node.lineno, deferred=in_func)
        for child in ast.iter_child_nodes(node):
            visit(child, type_checking=type_checking, in_func=in_func)

    visit(tree)
    return top_found, deferred_found


def _runtime_package_edges() -> tuple[
    dict[str, set[str]],
    dict[tuple[str, str], list[str]],
    set[tuple[str, str, str]],
]:
    edges: dict[str, set[str]] = defaultdict(set)
    evidence: dict[tuple[str, str], list[str]] = defaultdict(list)
    deferred: set[tuple[str, str, str]] = set()
    for py in sorted(SRC_ROOT.rglob("*.py")):
        if py.relative_to(SRC_ROOT).parts[0] == "eval":
            continue
        top_found, def_found = _scan_file_edges(py)
        deferred |= def_found
        for sp, tp, loc in sorted(top_found):
            edges[sp].add(tp)
            evidence[(sp, tp)].append(loc)
    return edges, evidence, deferred


def test_root_contains_only_allowed_entry_and_leaf_modules() -> None:
    actual = {p.name for p in SRC_ROOT.glob("*.py")}
    assert actual == ALLOWED_ROOT_PY_FILES, (
        f"unexpected={sorted(actual - ALLOWED_ROOT_PY_FILES)} "
        f"missing={sorted(ALLOWED_ROOT_PY_FILES - actual)}"
    )


def test_subpackages_exist_with_empty_init_and_no_shims() -> None:
    actual = {
        p.name
        for p in SRC_ROOT.iterdir()
        if p.is_dir() and p.name not in {"__pycache__", "static", "eval"}
    }
    assert actual == EXPECTED_SUBPACKAGES
    for pkg in sorted(EXPECTED_SUBPACKAGES - {"daemon"}):
        init_py = SRC_ROOT / pkg / "__init__.py"
        assert init_py.is_file(), f"missing {pkg}/__init__.py"
        assert init_py.read_text(encoding="utf-8").strip() == "", (
            f"{pkg}/__init__.py must stay empty (no re-export shims)"
        )


def test_application_package_import_graph_is_layered_dag() -> None:
    edges, evidence, deferred = _runtime_package_edges()
    violations: list[str] = []
    for src, targets in sorted(edges.items()):
        allowed = ALLOWED_TARGETS[src]
        for dst in sorted(targets):
            if dst == "eval":
                # Only the skill-RSI benchmark bridge may call into nika.eval.
                if src == "skills" and all(
                    "skill_rsi.py" in loc for loc in evidence[(src, dst)]
                ):
                    continue
            if dst not in allowed:
                violations.append(
                    f"{src} -> {dst} at {', '.join(evidence[(src, dst)][:3])}"
                )
    assert not violations, "Layer violations:\n" + "\n".join(violations)

    nodes = set(ALLOWED_TARGETS) | set(edges)
    indegree = {n: 0 for n in nodes}
    for targets in edges.values():
        for dst in targets:
            if dst != "eval":
                indegree[dst] += 1
    queue = deque(sorted(n for n, d in indegree.items() if d == 0))
    topo: list[str] = []
    while queue:
        node = queue.popleft()
        topo.append(node)
        for dst in sorted(edges.get(node, ())):
            if dst == "eval":
                continue
            indegree[dst] -= 1
            if indegree[dst] == 0:
                queue.append(dst)
    assert len(topo) == len(nodes), f"Package cycle detected; remaining={indegree}"


def test_all_declared_tools_matches_daemon_specs() -> None:
    from nika.contracts import ALL_DECLARED_TOOLS
    from nika.daemon.assembly import _DECLARED_TOOL_SPECS

    assert set(ALL_DECLARED_TOOLS) == {spec.name for spec in _DECLARED_TOOL_SPECS}
    assert len(ALL_DECLARED_TOOLS) == len(set(ALL_DECLARED_TOOLS))


def test_deferred_imports_have_only_documented_im_slash_callback() -> None:
    """Function-local imports never run at package-init time; only the Feishu
    slash-command callback may point upward (im -> runtime)."""
    _edges, _evidence, deferred = _runtime_package_edges()
    allowed_deferred = {("im", "runtime")}
    unexpected = sorted(
        (sp, tp, loc)
        for sp, tp, loc in deferred
        if tp != "eval"
        and tp not in ALLOWED_TARGETS[sp]
        and (sp, tp) not in allowed_deferred
    )
    assert not unexpected, f"Unexpected deferred upward imports: {unexpected}"
