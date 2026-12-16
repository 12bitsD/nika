"""Aggregate chain-stage latency samples into p50/p95/max summaries."""

from __future__ import annotations

import json
import math
import os
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path

StageStats = dict[str, int | float]


def _summarize_samples(
    samples: Mapping[str, Iterable[float]],
) -> dict[str, StageStats]:
    out: dict[str, StageStats] = {}
    for stage, values in samples.items():
        ordered = sorted(values)
        n = len(ordered)
        if not n:
            continue
        out[stage] = {
            "count": n,
            "p50_ms": ordered[max(0, math.ceil(n * 0.50) - 1)],
            "p95_ms": ordered[max(0, math.ceil(n * 0.95) - 1)],
            "max_ms": ordered[-1],
        }
    return out


def _atomic_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    os.replace(tmp, path)


class ChainTimingCollector:
    """In-process collector fed by `nika.timing`, safe to shard across workers."""

    def __init__(self) -> None:
        self._samples: dict[str, list[float]] = defaultdict(list)
        self._seen_turns: set[tuple[str, int]] = set()

    def record(self, stage: str, elapsed_ms: float) -> None:
        self._samples[stage].append(round(max(0.0, elapsed_ms), 3))

    def record_turn(
        self, session_id: str, turn: int, samples: list[tuple[str, float]]
    ) -> None:
        key = (session_id, turn)
        if key in self._seen_turns:
            return
        self._seen_turns.add(key)
        for stage, elapsed_ms in samples:
            self.record(stage, elapsed_ms)

    def summary(self) -> dict[str, StageStats]:
        return _summarize_samples(self._samples)

    def write_shard(self, directory: Path, shard_key: str) -> Path:
        """Persist this worker's raw samples under a collision-free shard name."""
        safe_key = "".join(
            c if c.isalnum() or c in "-_" else "_" for c in shard_key
        )
        path = directory / f"{safe_key}.json"
        _atomic_write_json(path, {"samples": dict(self._samples)})
        return path


def merge_shards(
    shard_paths: Iterable[Path], out_path: Path
) -> dict[str, StageStats]:
    """Merge per-worker sample shards and atomically publish the summary JSON."""
    merged: dict[str, list[float]] = defaultdict(list)
    for shard in sorted(shard_paths):
        try:
            payload = json.loads(shard.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for stage, values in (payload.get("samples") or {}).items():
            merged[str(stage)].extend(float(v) for v in values)
    summary = _summarize_samples(merged)
    _atomic_write_json(out_path, summary)
    return summary


def top_stages(
    summary: dict[str, StageStats], *, limit: int = 10
) -> list[tuple[str, StageStats]]:
    ranked = sorted(
        summary.items(),
        key=lambda kv: (float(kv[1]["p95_ms"]), int(kv[1]["count"])),
        reverse=True,
    )
    return ranked[:limit]


def compare_baseline(
    current: dict[str, StageStats],
    baseline: dict[str, StageStats],
    *,
    warn_ratio: float = 1.25,
    min_baseline_ms: float = 1.0,
) -> list[str]:
    """Return human-readable p95 regression notes versus a baseline report."""
    notes: list[str] = []
    for stage, stats in top_stages(current, limit=len(current)):
        base = baseline.get(stage)
        if base is None:
            notes.append(f"  {stage}: new stage (p95={stats['p95_ms']}ms)")
            continue
        cur_p95 = float(stats["p95_ms"])
        base_p95 = float(base["p95_ms"])
        if base_p95 >= min_baseline_ms and cur_p95 > base_p95 * warn_ratio:
            pct = (cur_p95 / base_p95 - 1.0) * 100.0
            notes.append(
                f"  {stage}: p95 {cur_p95}ms vs baseline {base_p95}ms (+{pct:.0f}%)"
            )
    return notes
