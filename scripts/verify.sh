#!/usr/bin/env bash
# Public quality gate: lint, strict typing, hygiene, and tests.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [[ -n "${NIKA_VENV_BIN:-}" ]]; then
  VENV_BIN="$NIKA_VENV_BIN"
elif [[ -x "$ROOT/.venv/bin/python" ]]; then
  VENV_BIN="$ROOT/.venv/bin"
elif [[ -x "$ROOT/.local/venv/bin/python" ]]; then
  VENV_BIN="$ROOT/.local/venv/bin"
else
  echo "error: no project venv; set NIKA_VENV_BIN or create $ROOT/.venv" >&2
  exit 1
fi
if ! NEXTLOOP_SRC="$("$VENV_BIN/python" -c "import nextloop, pathlib; print(pathlib.Path(nextloop.__file__).resolve().parent)")"; then
  echo "error: nextloop is not importable from $VENV_BIN/python" >&2
  exit 1
fi
export PYTHONPATH="$ROOT/src:$ROOT/tests:$NEXTLOOP_SRC${PYTHONPATH:+:$PYTHONPATH}"

echo "==> [1/4] ruff check"
"$VENV_BIN/ruff" check src tests scripts

echo "==> [2/4] mypy"
"$VENV_BIN/mypy" src tests scripts

echo "==> [3/4] dead-code & hygiene check"
"$VENV_BIN/python" scripts/check_hygiene.py

if command -v bits >/dev/null 2>&1 || [[ -n "${BITS_BIN:-}" ]]; then
  echo "==> note: bits detected; architectural style lint is optional (not gating)"
fi

if ! command -v rg >/dev/null 2>&1; then
  echo "error: ripgrep (rg) executable not found on PATH; install ripgrep" >&2
  exit 1
fi

echo "==> [4/4] pytest"
"$VENV_BIN/python" -m pytest -q "$@"

echo "VERIFY_ALL_GREEN"
