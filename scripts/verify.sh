#!/usr/bin/env bash
# Run style, lint, strict typing, tests, and hygiene across the repository.
# Set VERIFY_FAST=1 to run static gates plus selected pytest args only.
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

_install_hint() {
  echo "error: missing dev dependency '$1' in $VENV_BIN" >&2
  echo "hint: install dev extras into '.[dev]', e.g.:" >&2
  echo "  uv pip install --python $VENV_BIN/python -e '.[dev]'" >&2
  echo "  $VENV_BIN/python -m pip install -e '.[dev]'" >&2
  exit 2
}

if [[ ! -x "$VENV_BIN/python" ]]; then
  _install_hint "python"
fi
if ! "$VENV_BIN/python" -c "import pytest_asyncio" >/dev/null 2>&1; then
  _install_hint "pytest-asyncio"
fi
for _tool in pytest ruff mypy; do
  if [[ ! -x "$VENV_BIN/$_tool" ]]; then
    _install_hint "$_tool"
  fi
done
if [[ -z "${BITS_BIN:-}" ]]; then
  BITS_BIN="$(command -v bits || true)"
  if [[ -z "$BITS_BIN" && -x "$HOME/.cargo/bin/bits" ]]; then
    BITS_BIN="$HOME/.cargo/bin/bits"
  fi
fi
if [[ -z "$BITS_BIN" || ! -x "$BITS_BIN" ]]; then
  if ! command -v "$BITS_BIN" >/dev/null 2>&1; then
    echo "error: missing dev dependency 'bits' (BITS_BIN=${BITS_BIN:-unset})" >&2
    echo "hint: install bits (https://github.com/12bitsD/bits-style) and set BITS_BIN;" >&2
    echo "      install Python dev extras with: uv pip install -e '.[dev]'" >&2
    exit 2
  fi
fi
if ! NEXTLOOP_SRC="$("$VENV_BIN/python" -c "import nextloop, pathlib; print(pathlib.Path(nextloop.__file__).resolve().parent)")"; then
  echo "error: nextloop is not importable from $VENV_BIN/python; install -e '.[dev]'" >&2
  exit 2
fi
export PYTHONPATH="$ROOT:$ROOT/src:$ROOT/tests:$NEXTLOOP_SRC${PYTHONPATH:+:$PYTHONPATH}"

LEGACY_BASELINES=0

echo "==> [1/5] bits style check"
"$VENV_BIN/python" "$ROOT/scripts/check_bits_baseline.py" \
  --root "$ROOT" --bits-bin "$BITS_BIN" \
  --baseline "$ROOT/bits-baseline.json" -- \
  src tests scripts/check_hygiene.py scripts/eval.py scripts/eval_tool_disclosure.py

echo "==> [2/5] ruff check"
"$VENV_BIN/ruff" check src tests scripts

echo "==> [3/5] mypy --strict (full src tests scripts)"
MYPY_LOG="$(mktemp "${TMPDIR:-/tmp}/nika-mypy.XXXXXX")"
trap 'rm -f "$MYPY_LOG"' EXIT
"$VENV_BIN/python" "$ROOT/scripts/check_mypy_baseline.py" \
  --root "$ROOT" --mypy-bin "$VENV_BIN/mypy" \
  --baseline "$ROOT/scripts/mypy-baseline.json" -- \
  src tests scripts | tee "$MYPY_LOG"
if grep -q "strict full-tree mypy is NOT clean yet" "$MYPY_LOG"; then
  LEGACY_BASELINES=1
fi

if ! command -v rg >/dev/null 2>&1; then
  echo "error: ripgrep (rg) executable not found on PATH; install ripgrep" >&2
  exit 1
fi

echo "==> [4/5] pytest"
"$VENV_BIN/pytest" "$@"

if [[ "${VERIFY_FAST:-0}" == "1" ]]; then
  if [[ "$LEGACY_BASELINES" == "1" ]]; then
    echo "VERIFY_FAST_DONE (0 new diagnostics; known legacy mypy baseline remains)"
  else
    echo "VERIFY_FAST_GREEN"
  fi
  exit 0
fi

echo "==> [5/5] dead-code & hygiene check"
"$VENV_BIN/python" scripts/check_hygiene.py

if [[ "$LEGACY_BASELINES" == "1" ]]; then
  echo "VERIFY_COMPLETE (0 new diagnostics; known legacy mypy baseline remains — not strict-clean)"
else
  echo "VERIFY_ALL_GREEN"
fi
