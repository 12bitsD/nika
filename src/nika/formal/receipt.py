"""Machine-readable formal check receipts (`formal_receipts/<task_id>.json`)."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


@dataclass(frozen=True)
class FormalReceipt:
    """Deterministic record of one bounded state exploration + mutation gate."""

    task_id: str
    target: str
    ok: bool
    reachable_states: int
    transitions: int
    truncated: bool
    invariants: dict[str, str]
    mutants_killed: tuple[str, ...]
    mutants_survived: tuple[str, ...]
    vacuous_proof: bool
    shortest_counterexample: dict[str, Any] | None
    unmodeled_entrypoints: tuple[str, ...]
    bypass_writes: tuple[str, ...]
    elapsed_ms: int
    mutant_counterexamples: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> FormalReceipt:
        return cls(
            task_id=str(raw.get("task_id") or ""),
            target=str(raw.get("target") or ""),
            ok=bool(raw.get("ok", False)),
            reachable_states=int(raw.get("reachable_states") or 0),
            transitions=int(raw.get("transitions") or 0),
            truncated=bool(raw.get("truncated", True)),
            invariants={
                str(k): str(v)
                for k, v in dict(raw.get("invariants") or {}).items()
            },
            mutants_killed=tuple(str(x) for x in raw.get("mutants_killed") or ()),
            mutants_survived=tuple(
                str(x) for x in raw.get("mutants_survived") or ()
            ),
            vacuous_proof=bool(raw.get("vacuous_proof", True)),
            shortest_counterexample=raw.get("shortest_counterexample"),
            unmodeled_entrypoints=tuple(
                str(x) for x in raw.get("unmodeled_entrypoints") or ()
            ),
            bypass_writes=tuple(str(x) for x in raw.get("bypass_writes") or ()),
            elapsed_ms=int(raw.get("elapsed_ms") or 0),
            mutant_counterexamples=dict(raw.get("mutant_counterexamples") or {}),
        )


def validate_task_id(task_id: str) -> str:
    tid = task_id.strip()
    if not tid or tid in {".", ".."} or not _TASK_ID_RE.fullmatch(tid):
        raise ValueError(f"invalid formal receipt task_id: {task_id!r}")
    return tid


def receipt_path_for(task_id: str, out_dir: Path | None = None) -> Path:
    """Resolve `<out_dir>/formal_receipts/<task_id>.json` (default `.nika/`)."""
    tid = validate_task_id(task_id)
    base = (out_dir if out_dir is not None else Path.cwd() / ".nika").expanduser()
    folder = base if base.name == "formal_receipts" else base / "formal_receipts"
    return folder / f"{tid}.json"


def write_json_atomic(path: Path, data: Mapping[str, Any]) -> Path:
    """Atomically persist a JSON mapping (tmp file + os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(dict(data), ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return path


def write_receipt(receipt: FormalReceipt, path: Path) -> Path:
    """Atomically persist a receipt JSON."""
    return write_json_atomic(path, receipt.to_dict())


def load_receipt(path: Path) -> FormalReceipt | None:
    if not path.is_file():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError(f"malformed formal receipt: {path}")
    return FormalReceipt.from_dict(raw)


def format_receipt_line(receipt: FormalReceipt) -> str:
    """One-line summary surfaced next to `[execution_receipt: ...]`."""
    inv_total = len(receipt.invariants)
    inv_pass = sum(1 for v in receipt.invariants.values() if v == "PASS")
    mut_total = len(receipt.mutants_killed) + len(receipt.mutants_survived)
    unmodeled = ", ".join(receipt.unmodeled_entrypoints)
    flags: list[str] = []
    if receipt.truncated:
        flags.append("TRUNCATED")
    if receipt.vacuous_proof:
        flags.append("VACUOUS_PROOF")
    if not receipt.ok:
        flags.append("FAIL")
    line = (
        f"formal: {receipt.reachable_states} states | {inv_pass}/{inv_total} inv | "
        f"{len(receipt.mutants_killed)}/{mut_total} mutants killed | "
        f"unmodeled=[{unmodeled}]"
    )
    if flags:
        line += " | " + " ".join(flags)
    return line


def find_formal_receipt_line(
    task_id: str, search_dirs: Sequence[Path]
) -> str:
    """Locate `<dir>/{.nika/,}formal_receipts/<task_id>.json` and format it."""
    try:
        tid = validate_task_id(task_id)
    except ValueError:
        return ""
    seen: set[Path] = set()
    for root in search_dirs:
        for base in (root, root / ".nika"):
            path = receipt_path_for(tid, base)
            if path in seen:
                continue
            seen.add(path)
            if not path.is_file():
                continue
            try:
                receipt = load_receipt(path)
            except (OSError, ValueError):
                return f"formal: unreadable receipt ({path.name}) | FAIL"
            if receipt is not None:
                return format_receipt_line(receipt)
    return ""
