"""AST + subprocess import boundaries for the upcoming src/nika package split.

Keeps leaf contracts, progress bridges, event bus, storage, workspace tools,
and guard hooks free of upward runtime imports into higher layers.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "nika"
MODULE_PATHS: dict[str, Path] = {
    p.relative_to(SRC_ROOT).with_suffix("").as_posix().replace("/", "."): p
    for p in SRC_ROOT.rglob("*.py")
}
MODULE_ALIASES: dict[str, str] = {
    "contracts": "contracts",
    "progress": "core.progress",
    "events": "runtime.events",
    "workspace": "workspace.workspace",
    "db": "storage.db",
    "db_migrations": "storage.db_migrations",
    "ledger_records": "storage.ledger_records",
    "watch_store": "storage.watch_store",
    "watch_guard": "workspace.watch_guard",
    "plan_mode": "workspace.plan_mode",
    "shell_lex": "core.shell_lex",
    "tools": "core.tools",
    "tool_actions": "core.tool_actions",
    "tool_compact": "tool_compact",
    "tool_disclosure": "core.tool_disclosure",
    "write_journal": "core.write_journal",
    "feishu_commands": "runtime.feishu_commands",
    "history_view": "runtime.history_view",
}

_WEB_MODULES = frozenset(
    {
        "dashboard",
        "history_view",
        "http_auth",
        "http_client_api",
        "http_errors",
        "http_model_api",
        "http_sse",
        "http_watches",
        "http_workspace_api",
        "webhook_ingress",
    }
)
_IM_MODULES = frozenset(
    {
        "delivery",
        "feishu",
        "feishu_commands",
        "lark_tools",
    }
)
_RUNTIME_HIGH_MODULES = frozenset(
    {
        "btw_mode",
        "events",
        "rewind_ops",
        "scheduler",
    }
)
_WATCH_MODULES = frozenset({"watches", "watch_store"})
_STORAGE_MODULES = frozenset({"db", "db_migrations", "ledger_records", "watch_store"})
_WORKSPACE_MODULES = frozenset(
    {
        "bash_guard",
        "plan_mode",
        "watch_guard",
        "workspace",
        "workspace_browser",
        "workspace_files",
    }
)


def _runtime_relative_imports(module_name: str) -> set[str]:
    """Collect `from .x import ...` targets outside `if TYPE_CHECKING:` blocks."""
    tree = ast.parse(MODULE_PATHS[MODULE_ALIASES[module_name]].read_text(encoding="utf-8"))
    found: set[str] = set()

    def _visit(node: ast.AST, *, type_checking: bool = False) -> None:
        if isinstance(node, ast.If):
            is_tc = (
                isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING"
            ) or (
                isinstance(node.test, ast.Attribute)
                and node.test.attr == "TYPE_CHECKING"
            )
            for stmt in node.body:
                _visit(stmt, type_checking=type_checking or is_tc)
            for stmt in node.orelse:
                _visit(stmt, type_checking=type_checking)
            return
        if isinstance(node, ast.ImportFrom) and node.level >= 1 and not type_checking:
            if node.module:
                pkg_parts = MODULE_ALIASES[module_name].split(".")[:-1]
                base = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                full = ".".join([*base, node.module])
                found.add(full.split(".")[-1])
        for child in ast.iter_child_nodes(node):
            _visit(child, type_checking=type_checking)

    _visit(tree)
    return found


def _defined_names(module_name: str) -> set[str]:
    tree = ast.parse(MODULE_PATHS[MODULE_ALIASES[module_name]].read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
    return names


def test_relocated_symbols_live_in_low_layer_modules() -> None:
    contracts_defs = _defined_names("contracts")
    assert "RESERVED_SLASH_NAMES" in contracts_defs
    assert "UsageEvent" in contracts_defs
    assert "is_btw_session" in contracts_defs
    assert "PreviewProgressBridge" in _defined_names("progress")
    assert "_event_wire_dict" in _defined_names("events")


def test_leaf_contracts_and_progress_have_no_upward_imports() -> None:
    forbidden = (
        _WEB_MODULES
        | _IM_MODULES
        | _RUNTIME_HIGH_MODULES
        | _WATCH_MODULES
        | _STORAGE_MODULES
        | _WORKSPACE_MODULES
        | {"models", "compact_ops", "memory_ops", "skill_rsi", "daemon"}
    )
    for leaf in ("contracts", "progress"):
        imports = _runtime_relative_imports(leaf)
        assert not (imports & forbidden), (leaf, sorted(imports & forbidden))


def test_events_do_not_import_im_or_web_layers() -> None:
    imports = _runtime_relative_imports("events")
    forbidden = _WEB_MODULES | _IM_MODULES | {"scheduler"}
    assert not (imports & forbidden), sorted(imports & forbidden)


def test_workspace_does_not_import_runtime_watch_or_web_layers() -> None:
    imports = _runtime_relative_imports("workspace")
    forbidden = _WEB_MODULES | _IM_MODULES | _RUNTIME_HIGH_MODULES | _WATCH_MODULES
    assert not (imports & forbidden), sorted(imports & forbidden)


def test_storage_does_not_import_models_or_higher_layers() -> None:
    forbidden = (
        _WEB_MODULES
        | _IM_MODULES
        | _RUNTIME_HIGH_MODULES
        | _WORKSPACE_MODULES
        | {"watches", "models", "compact_ops"}
    )
    for mod in ("db", "db_migrations", "ledger_records", "watch_store"):
        imports = _runtime_relative_imports(mod)
        assert not (imports & forbidden), (mod, sorted(imports & forbidden))


def test_watch_and_plan_guards_have_no_runtime_watch_web_im_db_imports() -> None:
    forbidden = (
        _WEB_MODULES
        | _IM_MODULES
        | _RUNTIME_HIGH_MODULES
        | _WATCH_MODULES
        | {"db", "db_migrations", "models"}
    )
    for mod in (
        "watch_guard",
        "plan_mode",
        "shell_lex",
        "tools",
        "tool_actions",
        "tool_compact",
        "tool_disclosure",
        "write_journal",
    ):
        imports = _runtime_relative_imports(mod)
        assert not (imports & forbidden), (mod, sorted(imports & forbidden))


def test_consumers_reference_relocated_symbols_from_low_layers() -> None:
    assert "scheduler" not in _runtime_relative_imports("feishu_commands")
    assert "http_sse" not in _runtime_relative_imports("history_view")
    assert "models" not in _runtime_relative_imports("db")
    assert "btw_mode" not in _runtime_relative_imports("workspace")
    assert "feishu" not in _runtime_relative_imports("events")


def test_importing_leaf_modules_does_not_pull_high_layers() -> None:
    code = (
        "import json, sys\n"
        "import nika.contracts, nika.core.progress\n"
        "heavy = [m for m in (\n"
        "    'nika.im.feishu', 'nika.runtime.scheduler', 'nika.storage.db', 'nika.models.models',\n"
        "    'nika.runtime.events', 'nika.web.http_sse', 'nika.workspace.workspace', 'nika.runtime.btw_mode',\n"
        ") if m in sys.modules]\n"
        "print(json.dumps(heavy))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(proc.stdout.strip()) == [], proc.stdout
