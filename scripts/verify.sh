#!/usr/bin/env bash
# Run style, lint, strict typing, tests, and hygiene across the full repository.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

export NIKA_REQUIRE_DOCKER="${NIKA_REQUIRE_DOCKER:-0}"
if [[ "$NIKA_REQUIRE_DOCKER" == "1" ]] && ! docker info >/dev/null 2>&1; then
  echo "error: NIKA_REQUIRE_DOCKER=1 but Docker is unavailable" >&2
  exit 1
fi

if [[ -n "${NIKA_VENV_BIN:-}" ]]; then
  VENV_BIN="$NIKA_VENV_BIN"
elif [[ -x "$ROOT/.venv/bin/python" ]]; then
  VENV_BIN="$ROOT/.venv/bin"
else
  echo "error: no project venv; set NIKA_VENV_BIN or create $ROOT/.venv" >&2
  exit 1
fi
if [[ -z "${BITS_BIN:-}" ]]; then
  BITS_BIN="$(command -v bits || true)"
  if [[ -z "$BITS_BIN" && -x "$HOME/.cargo/bin/bits" ]]; then
    BITS_BIN="$HOME/.cargo/bin/bits"
  fi
  if [[ -z "$BITS_BIN" ]]; then
    echo "error: bits not found; set BITS_BIN or add bits to PATH" >&2
    exit 1
  fi
fi
if ! NEXTLOOP_SRC="$("$VENV_BIN/python" -c "import nextloop, pathlib; print(pathlib.Path(nextloop.__file__).resolve().parent)")"; then
  echo "error: nextloop is not importable from $VENV_BIN/python" >&2
  exit 1
fi
export PYTHONPATH="$ROOT/src:$NEXTLOOP_SRC${PYTHONPATH:+:$PYTHONPATH}"

echo "==> [1/5] bits style check"
"$BITS_BIN" style check src tests scripts/check_hygiene.py scripts/eval.py scripts/eval_tool_disclosure.py

echo "==> [2/5] ruff check"
"$VENV_BIN/ruff" check src tests scripts

echo "==> [3/5] mypy --strict"
"$VENV_BIN/mypy" src tests scripts

echo "==> [4/5] pytest"
"$VENV_BIN/pytest"

echo "==> [5/5] dead-code & hygiene check"
"$VENV_BIN/python" scripts/check_hygiene.py

echo "VERIFY_ALL_GREEN"
