"""Aggregate chain-stage latency samples into p50/p95/max summaries."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from pathlib import Path

StageStats = dict[str, int | float]


class ChainTimingCollector:
    """Thread-safe-enough in-process collector fed by `nika.timing`."""

    def __init__(self) -> None:
        self._samples: dict[str, list[float]] = defaultdict(list)

    def record(self, stage: str, elapsed_ms: float) -> None:
        self._samples[stage].append(round(max(0.0, elapsed_ms), 3))

    def summary(self) -> dict[str, StageStats]:
        out: dict[str, StageStats] = {}
        for stage, values in self._samples.items():
            if not values:
                continue
            ordered = sorted(values)
            n = len(ordered)
            out[stage] = {
                "count": n,
                "p50_ms": ordered[max(0, math.ceil(n * 0.50) - 1)],
                "p95_ms": ordered[max(0, math.ceil(n * 0.95) - 1)],
                "max_ms": ordered[-1],
            }
        return out

    def write_json(self, path: Path) -> dict[str, StageStats]:
        data = self.summary()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        tmp.replace(path)
        return data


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
