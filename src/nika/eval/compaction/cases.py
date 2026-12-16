"""Curated offline eval case catalog and batch export helpers.

Production surface reconstruction lives in `nika.storage.compaction_cases`
(so the Web Dashboard can reuse it without importing `nika.eval`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nika.storage.compaction_cases import _atomic_write_text
from nika.storage.compaction_cases import (
    events_from_export as events_from_export,
)
from nika.storage.compaction_cases import (
    export_compaction_case as export_compaction_case,
)
from nika.storage.compaction_cases import (
    open_readonly_db as open_readonly_db,
)
from nika.storage.compaction_cases import (
    reconstruct_compaction_case as reconstruct_compaction_case,
)


@dataclass(frozen=True)
class CuratedCaseSpec:
    case_id: str
    session_id: str
    compaction_seq: int
    scenario: str
    focus: str


CURATED_COMPACTION_CASES: tuple[CuratedCaseSpec, ...] = (
    CuratedCaseSpec(
        "C01",
        "sess_2f5282a8270f4d94973e08786e9efe0c",
        1301,
        "多分身编排 + 在途任务追踪",
        "基准漏记刚派出的在途 coder task_id；需保留未闭合句柄",
    ),
    CuratedCaseSpec(
        "C02",
        "sess_987e2b99c7454d2691ed1946dde58adf",
        10302,
        "多分支链式压缩（第 3 次）",
        "基准 Ledger 限定旧 PR3 工作树，与 Summary 当前 integration 工作树冲突",
    ),
    CuratedCaseSpec(
        "C03",
        "sess_987e2b99c7454d2691ed1946dde58adf",
        2665,
        "长编码返工 + 崩溃恢复衔接",
        "长编码会话关键文件与测试进度保持",
    ),
    CuratedCaseSpec(
        "C04",
        "sess_6a2512b9e7304d0da49f5d9ba84c7dc5",
        1301,
        "用户强约束纠偏 + 多分身协作",
        "基准把表达偏好与考场座位等易变事实冻结进 Ledger",
    ),
    CuratedCaseSpec(
        "C05",
        "sess_2c46e45bccb349329945fea7fa6a96c0",
        6834,
        "超长编码 + 连续多次压缩",
        "基准 Ledger 只增不减，已完成工作树禁令残留",
    ),
    CuratedCaseSpec(
        "C06",
        "sess_e9de109555554c20a1b884585a61b8ac",
        6475,
        "多 PR 接力 + Skill 路由迭代",
        "已合并 PR 的旧约束未标记完成或 REVOKED",
    ),
    CuratedCaseSpec(
        "C07",
        "sess_3080476d7a5b4a69857e9cc84aee0ff7",
        4594,
        "长文档/HTML 工具输出密集任务",
        "不同阶段旧路径约束混杂，需限定作用域",
    ),
    CuratedCaseSpec(
        "C08",
        "sess_7b6087a9795349039f384180b4d743de",
        5497,
        "安全/前端调试（正例对照）",
        "安全红线与 PR 暂缓约束需逐条保留",
    ),
    CuratedCaseSpec(
        "C09",
        "sess_4e40083d181a49cb979da30c537f5942",
        3820,
        "多 worktree 并行评审修复",
        "多活跃 worktree 精确路径与 PR 待办拆分",
    ),
    CuratedCaseSpec(
        "C10",
        "sess_a234f747026f4851b2d481ed13187bd9",
        1556,
        "跨压缩边界的异步分身回包（正例）",
        "两个在途异步 task_id 与决策门槛保持",
    ),
    CuratedCaseSpec(
        "C11",
        "sess_f81ee936e48c4a42bccde41d96b07f1d",
        3395,
        "RSI 云端 trace 基准 + 安全返工（备选）",
        "关键 SHA 与门禁阈值精确回忆",
    ),
)


def export_curated_cases(
    db_path: str | Path,
    out_dir: str | Path,
    *,
    session_id: str | None = None,
    compaction_seq: int | None = None,
) -> list[dict[str, Any]]:
    """Export curated cases (or one explicit session/seq) to JSON + JSONL."""
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    conn = open_readonly_db(db_path)
    exported: list[dict[str, Any]] = []
    try:
        if session_id is not None or compaction_seq is not None:
            if session_id is None or compaction_seq is None:
                raise ValueError("Both session_id and compaction_seq are required")
            case = reconstruct_compaction_case(
                conn, session_id, compaction_seq
            )
            _atomic_write_text(
                target_dir / f"{case['case_id']}.json",
                json.dumps(case, ensure_ascii=False, indent=2) + "\n",
            )
            exported.append(case)
        else:
            for spec in CURATED_COMPACTION_CASES:
                exists = conn.execute(
                    "SELECT 1 FROM session_events "
                    "WHERE session_id = ? AND seq = ? AND event_type = 'compaction'",
                    (spec.session_id, spec.compaction_seq),
                ).fetchone()
                if exists is None:
                    continue
                case = reconstruct_compaction_case(
                    conn,
                    spec.session_id,
                    spec.compaction_seq,
                    case_id=spec.case_id,
                    scenario=spec.scenario,
                    focus=spec.focus,
                )
                _atomic_write_text(
                    target_dir / f"{spec.case_id}.json",
                    json.dumps(case, ensure_ascii=False, indent=2) + "\n",
                )
                exported.append(case)
    finally:
        conn.close()
    if exported:
        jsonl_path = target_dir / "cases.jsonl"
        bundle: dict[str, dict[str, Any]] = {}
        if session_id is not None or compaction_seq is not None:
            try:
                prior_lines = jsonl_path.read_text(encoding="utf-8").splitlines()
            except OSError:
                prior_lines = []
            for line in prior_lines:
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                cid = str(obj.get("case_id") or "") if isinstance(obj, dict) else ""
                if cid:
                    bundle[cid] = obj
        for case in exported:
            bundle[str(case.get("case_id") or "")] = case
        _atomic_write_text(
            jsonl_path,
            "".join(
                json.dumps(bundle[cid], ensure_ascii=False) + "\n"
                for cid in sorted(bundle)
                if cid
            ),
        )
    return exported


def load_exported_cases(path: str | Path) -> list[dict[str, Any]]:
    """Load cases from an exported JSONL file, JSON array, or directory of JSONs."""
    src = Path(path)
    if src.is_dir():
        jsonl = src / "cases.jsonl"
        if jsonl.is_file():
            return load_exported_cases(jsonl)
        cases: list[dict[str, Any]] = []
        for item in sorted(src.glob("*.json")):
            data = json.loads(item.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "pre_surface" in data:
                cases.append(data)
        return cases
    text = src.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if src.suffix == ".jsonl":
        return [
            json.loads(line)
            for line in text.splitlines()
            if line.strip()
        ]
    parsed = json.loads(text)
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    if isinstance(parsed, dict):
        return [parsed]
    return []
