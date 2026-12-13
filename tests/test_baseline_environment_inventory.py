"""Inventory of known baseline failure nodes and host environment triggers.

This suite NEVER skips or xfails the underlying tests; it only verifies that
every archived baseline node still exists in the repository and records which
host environment triggers apply on the current machine.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_MD = REPO_ROOT / "tests" / "KNOWN_BASELINE_FAILURES.md"

ARCHIVED_NODES = (
    "test_readonly_guard_rejects_brace_expansion_outside_single_quotes",
    "test_plan_mode_bypass_matrix_blocks_all_mutations",
    "test_git_clone_cancel_with_silent_upstream_no_hang_or_leak",
    "test_p2_broken_user_override_keeps_builtin_active",
    "test_app_escape_layering_cmd_p_gate_and_mobile_drawer_cleanup",
    "test_check_config_allows_workspace_paths_outside_home",
    "test_real_git_clone_via_pinned_connect_proxy",
    "test_git_dns_rebinding_never_dials_second_answer",
    "test_prop_skill_malicious_archives_and_paths_never_escape",
    "test_dynamic_peer_enums_and_custom_specialist_dispatch",
    "test_r1_running_long_ttft_exceeds_sync_budget_detaches_once",
    "test_comm_harness_separates_agent_and_user_turns",
)


def test_archived_baseline_nodes_are_not_deleted_from_suite() -> None:
    """Every archived failing/hanging node must still exist in tests/."""
    assert ARCHIVE_MD.is_file()
    archive = ARCHIVE_MD.read_text(encoding="utf-8")
    sources = "\n".join(
        p.read_text(encoding="utf-8")
        for p in sorted((REPO_ROOT / "tests").glob("test_*.py"))
    )
    for node in ARCHIVED_NODES:
        assert f"def {node}" in sources, f"archived node missing: {node}"
        assert node in archive, f"node not documented in archive: {node}"


def test_baseline_environment_inventory_snapshot() -> None:
    """Emit host facts explaining which archived environment triggers apply."""
    etc = Path("/etc")
    facts = {
        "system": platform.system(),
        "machine": platform.machine(),
        "proc_self_fd": Path("/proc/self/fd").is_dir(),
        "etc_is_symlink": etc.is_symlink(),
        "rg_on_default_usr_bin": any(
            (Path(d) / "rg").exists() for d in ("/usr/bin", "/bin")
        ),
        "rg_on_path": shutil.which("rg") or "",
        "worktree_under_dot_nika": ".nika" in REPO_ROOT.parts,
        "isolated_home": os.environ.get("HOME", ""),
        "short_tmpdir": os.environ.get("TMPDIR", ""),
    }
    print("BASELINE_ENV " + json.dumps(facts, sort_keys=True))
    assert facts["system"] in ("Darwin", "Linux", "Windows")
