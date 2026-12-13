"""Verify dev-dependency metadata and scripts/verify.sh preflight gates."""

from __future__ import annotations

import os
import subprocess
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
        '  exit 1\n'
        "fi\n"
        if "pytest-asyncio" in missing
        else ""
    )
    _write_executable(
        venv_bin / "python",
        probe
        + 'if [[ "$1" == "-c" ]]; then\n'
        '  if [[ "$2" == *"nextloop"* ]]; then\n'
        f'    echo "{tmp_path}"\n'
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        'printf "python %s\\n" "$*" >> "$CALL_LOG"\n',
    )
    for tool in ("pytest", "ruff", "mypy"):
        if tool not in missing:
            _write_executable(
                venv_bin / tool,
                f'printf "{tool}%s\\n" "${{*:+ $*}}" >> "$CALL_LOG"\n',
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


def test_tests_do_not_import_via_tests_package_prefix() -> None:
    """verify.sh runs $VENV_BIN/pytest (repo root not on sys.path), so tests
    must import helpers via `support` like the rest of the suite."""
    needle = "from " + "tests."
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
    names = {item.split("[")[0].split(">")[0].split("<")[0].split("=")[0]
             .strip().lower() for item in dev}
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
    bits_bin = tmp_path / "missing-bits" if missing_tool == "bits" else "true"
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
    _write_executable(bits_stub, f'echo "bits $*" >> "{bits_log}"\n')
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
    assert any(line.startswith("mypy") for line in calls)
    assert (
        "pytest tests/test_verify_preflight.py -k fast" in calls
    )
    assert not any("check_hygiene.py" in line for line in calls)


def test_verify_renders_localized_bits_baseline_when_present(
    tmp_path: Path,
) -> None:
    assert (REPO_ROOT / "bits-baseline.json").is_file()
    venv_bin = _fake_venv(tmp_path, frozenset())
    log_path = tmp_path / "calls.log"
    bits_stub = tmp_path / "bits-stub"
    _write_executable(
        bits_stub,
        'while [[ $# -gt 0 ]]; do\n'
        '  if [[ "$1" == "--baseline" ]]; then\n'
        '    grep -q "$PWD/src" "$2" || grep -q "^\\{" "$2"\n'
        '    if grep -q "@ROOT@" "$2"; then exit 9; fi\n'
        "  fi\n"
        "  shift\n"
        "done\n",
    )
    proc = _run_verify(
        venv_bin,
        log_path,
        extra_env={"VERIFY_FAST": "1", "BITS_BIN": str(bits_stub)},
    )
    assert proc.returncode == 0, proc.stderr


def test_verify_full_mode_runs_hygiene_after_pytest(tmp_path: Path) -> None:
    venv_bin = _fake_venv(tmp_path, frozenset())
    log_path = tmp_path / "calls.log"
    proc = _run_verify(
        venv_bin, log_path, extra_env={"BITS_BIN": "true"}
    )
    assert proc.returncode == 0, proc.stderr
    calls = log_path.read_text(encoding="utf-8").splitlines()
    assert "pytest" in calls
    assert "python scripts/check_hygiene.py" in calls
    assert "VERIFY_ALL_GREEN" in proc.stdout
