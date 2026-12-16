"""Verify dev-dependency metadata and scripts/verify.sh preflight gates."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
VERIFY_SH = REPO_ROOT / "scripts" / "verify.sh"


def _write_executable(path: Path, body: str) -> None:
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _fake_venv(tmp_path: Path, missing: frozenset[str]) -> Path:
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    probe = (
        'if [[ "$1" == "-c" && "$2" == *"import pytest_asyncio"* ]]; then\n'
        "  exit 1\n"
        "fi\n"
        if "pytest-asyncio" in missing
        else ""
    )
    _write_executable(
        venv_bin / "python",
        probe + 'if [[ "$1" == "-c" ]]; then\n'
        '  if [[ "$2" == *"nextloop"* ]]; then\n'
        f'    echo "{tmp_path}"\n'
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        'if [[ "$1" == */check_mypy_baseline.py || "$1" == */check_bits_baseline.py ]]; then\n'
        '  printf "gate %s\\n" "$*" >> "$CALL_LOG"\n'
        f'  exec "{sys.executable}" "$@"\n'
        "fi\n"
        'printf "python %s\\n" "$*" >> "$CALL_LOG"\n',
    )
    for tool in ("pytest", "ruff", "mypy"):
        if tool not in missing:
            _write_executable(
                venv_bin / tool,
                f'printf "{tool}%s\\n" "${{*:+ $*}}" >> "$CALL_LOG"\n'
                + (
                    "echo 'Success: no issues found in 1 source file'\n"
                    if tool == "mypy"
                    else ""
                ),
            )
    return venv_bin


def _run_verify(
    venv_bin: Path,
    log_path: Path,
    *,
    args: tuple[str, ...] = (),
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    clean_env = {k: v for k, v in os.environ.items() if k != "VERIFY_FAST"}
    env = {
        **clean_env,
        "NIKA_VENV_BIN": str(venv_bin),
        "CALL_LOG": str(log_path),
        **(extra_env or {}),
    }
    return subprocess.run(
        ["bash", str(VERIFY_SH), *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def test_tests_import_shared_helpers_via_tests_support_package() -> None:
    """After the package layout move, tests/ is a package (tests/__init__.py)
    and shared helpers live in tests/support/, so test modules import them as
    `from tests.support import ...` rather than bare `support`."""
    assert (REPO_ROOT / "tests" / "__init__.py").is_file()
    assert (REPO_ROOT / "tests" / "support" / "__init__.py").is_file()
    needle = "from " + "support import"
    offenders = [
        str(p.relative_to(REPO_ROOT))
        for p in sorted((REPO_ROOT / "tests").glob("test_*.py"))
        if needle in p.read_text(encoding="utf-8")
    ]
    assert offenders == []


def test_pyproject_declares_dev_optional_dependencies() -> None:
    raw = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    dev = raw.get("project", {}).get("optional-dependencies", {}).get("dev", [])
    names = {
        item.split("[")[0]
        .split(">")[0]
        .split("<")[0]
        .split("=")[0]
        .strip()
        .lower()
        for item in dev
    }
    assert {
        "pytest",
        "pytest-asyncio",
        "ruff",
        "mypy",
        "types-jsonschema",
    } <= names


@pytest.mark.parametrize(
    "missing_tool", ["pytest-asyncio", "ruff", "mypy", "bits"]
)
def test_verify_preflight_reports_missing_tool_before_pytest(
    tmp_path: Path, missing_tool: str
) -> None:
    missing = frozenset({missing_tool})
    venv_bin = _fake_venv(tmp_path, missing)
    log_path = tmp_path / "calls.log"
    bits_bin = (
        tmp_path / "missing-bits"
        if missing_tool == "bits"
        else _fake_bits_bin(tmp_path)
    )
    proc = _run_verify(
        venv_bin, log_path, extra_env={"BITS_BIN": str(bits_bin)}
    )
    assert proc.returncode != 0
    assert missing_tool in proc.stderr
    assert ".[dev]" in proc.stderr
    assert not log_path.exists()


def test_verify_fast_runs_static_gates_and_selected_pytest(
    tmp_path: Path,
) -> None:
    venv_bin = _fake_venv(tmp_path, frozenset())
    log_path = tmp_path / "calls.log"
    bits_log = tmp_path / "bits.log"
    bits_stub = tmp_path / "bits-stub"
    _write_executable(
        bits_stub,
        f'echo "bits $*" >> "{bits_log}"\n'
        "echo '{\"results\": [], \"scan_errors\": [], \"summary\": {\"files_scanned\": 1}}'\n",
    )
    proc = _run_verify(
        venv_bin,
        log_path,
        args=("tests/test_verify_preflight.py", "-k", "fast"),
        extra_env={"VERIFY_FAST": "1", "BITS_BIN": str(bits_stub)},
    )
    assert proc.returncode == 0, proc.stderr
    calls = log_path.read_text(encoding="utf-8").splitlines()
    assert bits_log.is_file()
    assert any(line.startswith("ruff check") for line in calls)
    assert any(
        "check_mypy_baseline.py" in line and "src tests scripts" in line
        for line in calls
    )
    assert "pytest tests/test_verify_preflight.py -k fast" in calls
    assert not any(
        line.startswith("python scripts/check_hygiene.py") for line in calls
    )


def test_verify_renders_localized_bits_baseline_when_present(
    tmp_path: Path,
) -> None:
    assert (REPO_ROOT / "bits-baseline.json").is_file()
    venv_bin = _fake_venv(tmp_path, frozenset())
    log_path = tmp_path / "calls.log"
    bits_stub = tmp_path / "bits-stub"
    # Emit one known baseline violation located at this repo root; the gate
    # must match @ROOT@ entries without sed and suppress it (exit 0).
    import json

    known = {
        "rule_id": "BCS002",
        "file": f"{REPO_ROOT}/tests/test_bash_guard.py",
        "range": {"start": {"line": 55, "column": 81}},
        "message": "line exceeds 80 columns",
        "actual": 80,
        "severity": "violation",
    }
    scan_file = tmp_path / "scan.json"
    scan_file.write_text(
        json.dumps(
            {
                "results": [known],
                "scan_errors": [],
                "summary": {"files_scanned": 1},
            }
        ),
        encoding="utf-8",
    )
    _write_executable(bits_stub, f'cat "{scan_file}"\nexit 1\n')
    proc = _run_verify(
        venv_bin,
        log_path,
        extra_env={"VERIFY_FAST": "1", "BITS_BIN": str(bits_stub)},
    )
    assert proc.returncode == 0, proc.stderr
    assert "new_violations=0" in proc.stdout


def test_verify_full_mode_runs_hygiene_after_pytest(tmp_path: Path) -> None:
    venv_bin = _fake_venv(tmp_path, frozenset())
    log_path = tmp_path / "calls.log"
    proc = _run_verify(
        venv_bin, log_path, extra_env={"BITS_BIN": _fake_bits_bin(tmp_path)}
    )
    assert proc.returncode == 0, proc.stderr
    calls = log_path.read_text(encoding="utf-8").splitlines()
    assert "pytest" in calls
    assert "python scripts/check_hygiene.py" in calls
    assert "VERIFY_ALL_GREEN" in proc.stdout


def _fake_bits_bin(root: Path) -> str:
    stub = root / "fake-bits"
    _write_executable(
        stub,
        "echo '{\"results\": [], \"scan_errors\": [], "
        "\"summary\": {\"files_scanned\": 1}}'\nexit 0\n",
    )
    return str(stub)


def _fake_mypy_venv(
    venv_root: Path, mypy_stdout: str, mypy_rc: int = 1
) -> Path:
    venv_bin = _fake_venv(venv_root, frozenset())
    _write_executable(
        venv_bin / "mypy",
        f'printf "mypy %s\\n" "$*" >> "$CALL_LOG"\n'
        f"cat <<'MYPY_EOF'\n{mypy_stdout}\nMYPY_EOF\n"
        f"exit {mypy_rc}\n",
    )
    return venv_bin


def test_verify_mypy_runs_full_tree_and_fails_on_new_diagnostics(
    tmp_path: Path,
) -> None:
    known = (
        f"{REPO_ROOT}/tests/test_legacy.py:12: error: "
        "Incompatible types [assignment]"
    )
    new = (
        f"{REPO_ROOT}/tests/test_new_bug.py:5: error: "
        'Name "oops" is not defined  [name-defined]'
    )
    venv_bin = _fake_mypy_venv(
        tmp_path, f"{known}\n{new}\nFound 2 errors in 2 files", mypy_rc=1
    )
    log_path = tmp_path / "calls.log"
    proc = _run_verify(
        venv_bin,
        log_path,
        extra_env={"VERIFY_FAST": "1", "BITS_BIN": _fake_bits_bin(tmp_path)},
    )
    calls = log_path.read_text(encoding="utf-8").splitlines()
    assert any(
        "check_mypy_baseline.py" in line
        and line.endswith("-- src tests scripts")
        for line in calls
    ), calls
    assert proc.returncode != 0, proc.stdout
    assert known in proc.stdout and new in proc.stdout
    assert "test_new_bug.py" in proc.stderr or "test_new_bug.py" in proc.stdout


def test_verify_mypy_tolerates_known_baseline_with_line_drift_honestly(
    tmp_path: Path,
) -> None:
    baseline = REPO_ROOT / "scripts" / "mypy-baseline.json"
    if not baseline.is_file():
        pytest.fail("scripts/mypy-baseline.json must exist")
    import json

    entries = json.loads(baseline.read_text(encoding="utf-8"))["entries"]
    first = entries[0]
    shifted = (
        f"{REPO_ROOT}/{first['file']}:9999: error: "
        f"{first['message']}  [{first['code']}]"
    )
    venv_bin = _fake_mypy_venv(
        tmp_path, f"{shifted}\nFound 1 error in 1 file", mypy_rc=1
    )
    log_path = tmp_path / "calls.log"
    proc = _run_verify(
        venv_bin,
        log_path,
        extra_env={"VERIFY_FAST": "1", "BITS_BIN": _fake_bits_bin(tmp_path)},
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert shifted in proc.stdout
    assert "new mypy errors: 0" in proc.stdout.lower()
    assert "VERIFY_ALL_GREEN" not in proc.stdout


def test_verify_bits_baseline_handles_ampersand_root_and_line_drift(
    tmp_path: Path,
) -> None:
    import json

    amp_root = tmp_path / "repo&worktree"
    (amp_root / "scripts").mkdir(parents=True)
    (amp_root / ".venv" / "bin").mkdir(parents=True)
    (amp_root / "src").mkdir()
    (amp_root / "bits.toml").write_text(
        'min_version = "0.7.1"\n', encoding="utf-8"
    )
    (amp_root / "scripts" / "verify.sh").write_text(
        VERIFY_SH.read_text(encoding="utf-8"), encoding="utf-8"
    )
    for helper in ("check_bits_baseline.py", "check_mypy_baseline.py"):
        src_helper = REPO_ROOT / "scripts" / helper
        if src_helper.is_file():
            (amp_root / "scripts" / helper).write_text(
                src_helper.read_text(encoding="utf-8"), encoding="utf-8"
            )
    (amp_root / "scripts" / "mypy-baseline.json").write_text(
        json.dumps({"entries": []}), encoding="utf-8"
    )
    baseline_violation = {
        "rule_id": "BCS002",
        "file": "@ROOT@/src/a.py",
        "range": {"start": {"line": 10, "column": 81}},
        "message": "line exceeds 80 columns",
        "actual": 85,
        "severity": "violation",
    }
    (amp_root / "bits-baseline.json").write_text(
        json.dumps(
            {
                "results": [baseline_violation],
                "scan_errors": [],
                "summary": {"files_scanned": 1},
            }
        ),
        encoding="utf-8",
    )
    _write_executable(
        amp_root / ".venv" / "bin" / "python", "/usr/bin/env true"
    )
    venv_bin = _fake_mypy_venv(
        amp_root, "Success: no issues found in 1 source file", mypy_rc=0
    )
    bits_out = tmp_path / "bits_scan.json"
    shifted = {
        **baseline_violation,
        "file": f"{amp_root}/src/a.py",
        "range": {"start": {"line": 42, "column": 81}},
    }
    bits_out.write_text(
        json.dumps(
            {
                "results": [shifted],
                "scan_errors": [],
                "summary": {"files_scanned": 1},
            }
        ),
        encoding="utf-8",
    )
    bits_stub = tmp_path / "bits-stub"
    _write_executable(
        bits_stub,
        f'if [[ "$*" == *"--format json"* ]]; then\n'
        f'  cat "{bits_out}"; exit 1\nfi\n'
        "exit 0\n",
    )
    clean_env = {k: v for k, v in os.environ.items() if k != "VERIFY_FAST"}
    proc = subprocess.run(
        ["bash", str(amp_root / "scripts" / "verify.sh")],
        cwd=amp_root,
        env={
            **clean_env,
            "NIKA_VENV_BIN": str(venv_bin),
            "BITS_BIN": str(bits_stub),
            "CALL_LOG": str(tmp_path / "calls.log"),
            "VERIFY_FAST": "1",
        },
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    # Now introduce a genuinely new violation -> must fail.
    new_violation = {
        **shifted,
        "file": f"{amp_root}/src/b.py",
        "range": {"start": {"line": 3, "column": 81}},
    }
    bits_out.write_text(
        json.dumps(
            {
                "results": [shifted, new_violation],
                "scan_errors": [],
                "summary": {"files_scanned": 1},
            }
        ),
        encoding="utf-8",
    )
    proc2 = subprocess.run(
        ["bash", str(amp_root / "scripts" / "verify.sh")],
        cwd=amp_root,
        env={
            **clean_env,
            "NIKA_VENV_BIN": str(venv_bin),
            "BITS_BIN": str(bits_stub),
            "CALL_LOG": str(tmp_path / "calls2.log"),
            "VERIFY_FAST": "1",
        },
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc2.returncode != 0
    assert "src/b.py" in (proc2.stdout + proc2.stderr)


def _run_mypy_gate_with_stub(
    tmp_path: Path,
    stub_stdout: str,
    stub_stderr: str,
    mypy_rc: int,
    *,
    run_outside_root: bool = False,
) -> subprocess.CompletedProcess[str]:
    stub = tmp_path / "mypy-stub"
    out_file = tmp_path / "mypy.out"
    err_file = tmp_path / "mypy.err"
    out_file.write_text(stub_stdout, encoding="utf-8")
    err_file.write_text(stub_stderr, encoding="utf-8")
    _write_executable(
        stub,
        f'cat "{out_file}"\ncat "{err_file}" >&2\nexit {mypy_rc}\n',
    )
    work_cwd = tmp_path if run_outside_root else REPO_ROOT
    baseline_arg = (
        "scripts/mypy-baseline.json"
        if run_outside_root
        else str(REPO_ROOT / "scripts" / "mypy-baseline.json")
    )
    return subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "check_mypy_baseline.py"),
            "--root",
            str(REPO_ROOT),
            "--mypy-bin",
            str(stub),
            "--baseline",
            baseline_arg,
            "--",
            "src",
            "tests",
            "scripts",
        ],
        cwd=work_cwd,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def test_mypy_gate_fails_on_lineless_error_mixed_with_known_baseline(
    tmp_path: Path,
) -> None:
    entries = json.loads(
        (REPO_ROOT / "scripts" / "mypy-baseline.json").read_text(
            encoding="utf-8"
        )
    )["entries"]
    first = entries[0]
    known = (
        f"{REPO_ROOT}/{first['file']}:10: error: "
        f"{first['message']}  [{first['code']}]"
    )
    lineless = (
        f"{REPO_ROOT}/src/nika/new_bad.py: error: Cannot parse file  [syntax]"
    )
    proc = _run_mypy_gate_with_stub(
        tmp_path, f"{known}\n{lineless}\nFound 2 errors in 2 files\n", "", 1
    )
    assert proc.returncode != 0
    assert known in proc.stdout and lineless in proc.stdout


def test_mypy_gate_fails_on_unparseable_nonzero_mypy_output(
    tmp_path: Path,
) -> None:
    proc = _run_mypy_gate_with_stub(
        tmp_path,
        "",
        "mypy: error: INTERNAL ERROR -- crashed before diagnostics\n",
        1,
    )
    assert proc.returncode != 0
    assert "clean" not in proc.stdout.lower()
    assert "INTERNAL ERROR" in proc.stderr


def test_mypy_gate_resolves_relative_baseline_outside_repo_root(
    tmp_path: Path,
) -> None:
    entries = json.loads(
        (REPO_ROOT / "scripts" / "mypy-baseline.json").read_text(
            encoding="utf-8"
        )
    )["entries"]
    first = entries[0]
    known = (
        f"{REPO_ROOT}/{first['file']}:42: error: "
        f"{first['message']}  [{first['code']}]"
    )
    proc = _run_mypy_gate_with_stub(
        tmp_path,
        f"{known}\nFound 1 error in 1 file\n",
        "",
        1,
        run_outside_root=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "new mypy errors: 0" in proc.stdout
    assert known in proc.stdout


def test_mypy_gate_normalizes_cwd_relative_diagnostics_outside_root(
    tmp_path: Path,
) -> None:
    entries = json.loads(
        (REPO_ROOT / "scripts" / "mypy-baseline.json").read_text(
            encoding="utf-8"
        )
    )["entries"]
    first = entries[0]
    # mypy runs with cwd=root and emits repo-relative paths by default.
    rel_diag = (
        f"{first['file']}:42: error: {first['message']}  [{first['code']}]"
    )
    proc = _run_mypy_gate_with_stub(
        tmp_path,
        f"{rel_diag}\nFound 1 error in 1 file\n",
        "",
        1,
        run_outside_root=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "new mypy errors: 0" in proc.stdout


def _run_bits_gate(
    bits_bin: str,
) -> subprocess.CompletedProcess[str]:

    return subprocess.run(
        [
            "/usr/bin/env",
            "python3",
            str(REPO_ROOT / "scripts" / "check_bits_baseline.py"),
            "--root",
            str(REPO_ROOT),
            "--bits-bin",
            bits_bin,
            "--baseline",
            str(REPO_ROOT / "bits-baseline.json"),
            "--",
            "src",
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_bits_gate_fails_closed_on_bin_false_and_empty_rc1(
    tmp_path: Path,
) -> None:
    empty_rc1 = tmp_path / "bits_empty_rc1"
    _write_executable(empty_rc1, "exit 1\n")
    for binary in ("/bin/false", str(empty_rc1)):
        proc = _run_bits_gate(binary)
        assert proc.returncode != 0, (binary, proc.stdout, proc.stderr)


def test_bits_gate_fails_when_scan_errors_present(tmp_path: Path) -> None:
    import json

    payload = json.dumps(
        {
            "results": [],
            "scan_errors": ["src/nika/db.py: failed to parse"],
            "summary": {"files_scanned": 1},
        }
    )
    for rc in (0, 1):
        stub = tmp_path / f"bits_scan_err_{rc}"
        _write_executable(stub, f"cat <<'EOF'\n{payload}\nEOF\nexit {rc}\n")
        proc = _run_bits_gate(str(stub))
        assert proc.returncode != 0, (rc, proc.stdout, proc.stderr)
        assert "SCAN_ERRORS" in (proc.stdout + proc.stderr)


def test_bits_gate_passes_clean_json_and_fails_on_exit_gt1(
    tmp_path: Path,
) -> None:
    clean = tmp_path / "bits_clean"
    _write_executable(
        clean,
        'echo \'{"results": [], "scan_errors": [], '
        '"summary": {"files_scanned": 1}}\'\nexit 0\n',
    )
    assert _run_bits_gate(str(clean)).returncode == 0
    fatal = tmp_path / "bits_fatal"
    _write_executable(fatal, "exit 2\n")
    assert _run_bits_gate(str(fatal)).returncode == 2


def test_mypy_gate_fails_closed_on_internal_crash_after_known_error(
    tmp_path: Path,
) -> None:
    import json

    entries = json.loads(
        (REPO_ROOT / "scripts" / "mypy-baseline.json").read_text(
            encoding="utf-8"
        )
    )["entries"]
    first = entries[0]
    known = f"{REPO_ROOT}/{first['file']}:12: error: {first['message']}  [{first['code']}]"
    crash_stub = tmp_path / "mypy-crash"
    _write_executable(
        crash_stub,
        "cat <<'EOF'\n"
        f"{known}\n"
        "EOF\n"
        "echo 'Traceback (most recent call last):' >&2\n"
        "echo 'AssertionError: internal crash' >&2\n"
        "exit 1\n",
    )
    no_summary_stub = tmp_path / "mypy-nosummary"
    _write_executable(no_summary_stub, f"echo '{known}'\nexit 1\n")
    for stub in (crash_stub, no_summary_stub):
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "check_mypy_baseline.py"),
                "--root",
                str(REPO_ROOT),
                "--mypy-bin",
                str(stub),
                "--baseline",
                str(REPO_ROOT / "scripts" / "mypy-baseline.json"),
                "--",
                "src",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0, (stub, proc.stdout, proc.stderr)


def test_bits_gate_fails_closed_when_zero_files_scanned(tmp_path: Path) -> None:
    stub = tmp_path / "bits_zero_files"
    _write_executable(
        stub,
        'echo \'{"results": [], "scan_errors": [], '
        '"summary": {"files_scanned": 0}}\'\nexit 0\n',
    )
    proc = _run_bits_gate(str(stub))
    assert proc.returncode != 0, (proc.stdout, proc.stderr)
    assert "files_scanned" in (proc.stdout + proc.stderr)


def test_mypy_gate_fails_closed_when_killed_by_signal_after_summary(
    tmp_path: Path,
) -> None:
    import json

    entries = json.loads(
        (REPO_ROOT / "scripts" / "mypy-baseline.json").read_text(
            encoding="utf-8"
        )
    )["entries"]
    first = entries[0]
    known = (
        f"{REPO_ROOT}/{first['file']}:12: error: "
        f"{first['message']}  [{first['code']}]"
    )
    stub = tmp_path / "mypy_sigkill"
    _write_executable(
        stub,
        "cat <<'EOF'\n"
        f"{known}\n"
        "Found 1 error in 1 file\n"
        "EOF\n"
        "kill -9 $$\n",
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "check_mypy_baseline.py"),
            "--root",
            str(REPO_ROOT),
            "--mypy-bin",
            str(stub),
            "--baseline",
            str(REPO_ROOT / "scripts" / "mypy-baseline.json"),
            "--",
            "src",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0, (proc.stdout, proc.stderr)
