"""DOM-level tests for the PR4 task/thread phase timeline panel."""

from __future__ import annotations

import json

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node

_SAMPLE = {
    "ok": True,
    "task_id": "t1",
    "span": {
        "start": "2026-05-01T00:00:00Z",
        "end": "2026-05-01T00:00:10Z",
        "wall_ms": 10000.0,
        "ongoing": False,
    },
    "phases": {
        "queued": {
            "wall_ms": 1000.0,
            "share": 0.1,
            "segment_count": 1,
            "segments": [],
        },
        "model_ttft": {
            "wall_ms": 2000.0,
            "share": 0.2,
            "segment_count": 1,
            "segments": [],
        },
        "model_generating": {
            "wall_ms": 3000.0,
            "share": 0.3,
            "segment_count": 2,
            "segments": [],
        },
        "tool_exec": {
            "wall_ms": 2000.0,
            "share": 0.2,
            "segment_count": 1,
            "segments": [],
        },
        "peer_wait": {
            "wall_ms": 1000.0,
            "share": 0.1,
            "segment_count": 1,
            "segments": [],
        },
        "unobserved": {
            "wall_ms": 1000.0,
            "share": 0.1,
            "segment_count": 1,
            "segments": [{"reason": "retry_backoff", "duration_ms": 1000.0}],
        },
    },
    "retries": [
        {
            "step": 1,
            "from_attempt": 1,
            "to_attempt": 2,
            "error": "429 rate limit",
            "backoff_ms": 1000.0,
        }
    ],
    "explanation": {
        "termination": "completed",
        "notes": ["TTFT observed for 2/2 model calls"],
        "coverage": {
            "level": "measured",
            "model_calls": 2,
            "ttft_observed_calls": 2,
            "tool_calls": 1,
            "children": 0,
        },
    },
}


def test_timeline_view_renders_union_bar_legend_and_notes() -> None:
    sample = json.dumps(_SAMPLE)
    out = _run_node(
        f"import {{ renderTimelinePanel }} from '{_STATIC}timeline_view.js';\n"
        "const panel = renderTimelinePanel(fakeDoc, "
        + sample
        + ", { onOpenThread: () => {} });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  bars: [...panel.querySelectorAll('.tl-seg')].map((el) => ({\n"
        "    phase: el.dataset.phase, width: el.style.width,\n"
        "  })),\n"
        "  legend: panel.querySelector('.tl-legend').textContent,\n"
        "  notes: panel.querySelector('.tl-notes').textContent,\n"
        "  hasThreadBtn: Boolean(panel.querySelector('.tl-thread-btn')),\n"
        "}));"
    )
    data = out
    assert len(data["bars"]) == 6
    widths = [float(b["width"].rstrip("%")) for b in data["bars"]]
    assert abs(sum(widths) - 100.0) < 0.01
    assert "429 rate limit" in data["notes"]
    assert data["hasThreadBtn"] is True
    assert "排队" in data["legend"] and "分身等待" in data["legend"]


def test_turn_telemetry_footer_toggles_task_and_thread_timeline() -> None:
    sample = json.dumps(_SAMPLE)
    thread_sample = json.dumps({**_SAMPLE, "tasks": [{"task_id": "t1"}]})
    out = _run_node(
        f"import {{ TurnView }} from '{_STATIC}turn_view.js';\n"
        "const view = new TurnView(fakeDoc, 't1', 'main');\n"
        "view.isTopLevel = true;\n"
        "const calls = [];\n"
        f"view.onFetchTimeline = async (tid) => {{ calls.push('task:' + tid); return {sample}; }};\n"
        f"view.onFetchThreadTimeline = async () => {{ calls.push('thread'); return {thread_sample}; }};\n"
        "view.settle({ text: 'done', terminal: true, telemetry: '🐾 10.0s · 2 步' });\n"
        "const tel = view.telemetryEl;\n"
        "const before = { role: tel.getAttribute('role'), trigger: tel.classList.contains('tl-trigger') };\n"
        "await view.toggleTimeline();\n"
        "const openBars = view.timelinePanel ? view.timelinePanel.querySelectorAll('.tl-seg').length : 0;\n"
        "await view.timelinePanel.querySelector('.tl-thread-btn').onclick();\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "await view.toggleTimeline();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  before, openBars, closed: view.timelinePanel === null, calls,\n"
        "}));"
    )
    assert out["before"] == {"role": "button", "trigger": True}
    assert out["openBars"] == 6
    assert out["closed"] is True
    assert "task:t1" in out["calls"]
    del thread_sample
