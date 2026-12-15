"""Unit tests for the production shard_merge tool and real tool entry."""

from __future__ import annotations

import asyncio
import json
from html.parser import HTMLParser
from pathlib import Path

import pytest
from nextloop import ToolCall

from nika.contracts import SessionIdentity, SpecialistId, TaskKind
from nika.daemon.assembly import ALL_DECLARED_TOOLS
from nika.shard_merge import (
    SHARD_MERGE_SPEC,
    audit_shards,
    register_shard_merge_tool,
    run_shard_merge,
)
from nika.tools import NikaToolRuntime
from nika.workspace import WorkspaceMount


class _StrictHtmlCheck(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: object) -> None:
        del attrs
        if tag not in ("meta", "br", "hr", "img", "input", "link"):
            self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()


def _seed_shards(ws: Path) -> None:
    (ws / "shards").mkdir()
    (ws / "source.md").write_text(
        "# Draft\n\n## 会话锁与释放\n锁粒度与释放时机。\n\n## 慢循环组件\n三组件职责。\n",
        encoding="utf-8",
    )
    (ws / "shards" / "pool_a.md").write_text(
        "# Shard A\n\n"
        "- 会话锁释放时机是否与最终消息发送存在竞态？ [src:source.md#L3]\n"
        "- 空闲窗口超时后是否仍可能写入已关闭会话？ [src:source.md#L3]\n"
        "- <script>alert(1)</script> 会话锁的持有方是谁？ [src:source.md#L3]\n",
        encoding="utf-8",
    )
    (ws / "shards" / "pool_b.jsonl").write_text(
        json.dumps(
            {
                "question": "会话锁释放时机是否与最终消息发送存在竞态?",
                "source": "source.md#L3",
            },
            ensure_ascii=False,
        )
        + "\n"
        + json.dumps(
            {"question": "空闲窗口超时后是否仍可能写入已关闭会话？"},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )


def test_audit_shards_dedup_coverage_and_provenance(tmp_path: Path) -> None:
    _seed_shards(tmp_path)
    audit = audit_shards(
        tmp_path / "shards",
        base_root=tmp_path,
        source_path=tmp_path / "source.md",
        target_count=10,
    )
    assert audit.raw_count == 5
    assert len(audit.clusters) == 3
    assert len(audit.duplicate_groups) == 2
    assert audit.uncovered_sections == ("慢循环组件",)
    covered = next(c for c in audit.coverage if c["section"] == "会话锁与释放")
    assert covered["item_count"] == 3
    # Line-ref-only citation (#L3) maps to its enclosing H2 even without keywords.
    (tmp_path / "shards" / "pool_c.md").write_text(
        "- 这条记录只靠行号定位小节 [src:source.md#L4]\n", encoding="utf-8"
    )
    audit2 = audit_shards(
        tmp_path / "shards",
        base_root=tmp_path,
        source_path=tmp_path / "source.md",
    )
    covered2 = next(c for c in audit2.coverage if c["section"] == "会话锁与释放")
    assert covered2["item_count"] == 4
    assert all(c.canonical.shard.startswith("shards/") for c in audit.clusters)


def test_run_shard_merge_audit_and_render_contained(tmp_path: Path) -> None:
    _seed_shards(tmp_path)
    res = run_shard_merge(
        {
            "action": "audit",
            "dir": "shards",
            "source": "source.md",
            "target_count": 10,
        },
        read_roots=(tmp_path,),
        write_roots=(tmp_path,),
    )
    data = json.loads(str(res.content))
    assert data["raw_items"] == 5
    assert data["unique_items"] == 3
    assert data["shortfall"] == 7
    assert data["uncovered_sections"] == ["慢循环组件"]

    first_id = data["sample_items"][0]["id"]
    out = run_shard_merge(
        {
            "action": "render",
            "dir": "shards",
            "source": "source.md",
            "out_path": "out/report.html",
            "title": "证据池收敛示例",
            "top_ids": [first_id, "E9999"],
            "top_notes": {first_id: "阻断级竞态风险"},
        },
        read_roots=(tmp_path,),
        write_roots=(tmp_path,),
    )
    meta = json.loads(str(out.content))
    assert meta["selected_count"] == 1
    assert meta["missing_top_ids"] == ["E9999"]
    html_text = (tmp_path / "out" / "report.html").read_text(encoding="utf-8")
    md_text = (tmp_path / "out" / "report.md").read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in html_text
    assert "&lt;script&gt;" in html_text
    assert "shards/pool_a.md:3" in html_text
    assert "慢循环组件" in html_text
    parser = _StrictHtmlCheck()
    parser.feed(html_text)
    assert parser.stack == []
    assert "| E0001 |" in md_text


def test_shard_merge_rejects_escape_and_protected_writes(
    tmp_path: Path,
) -> None:
    _seed_shards(tmp_path)
    with pytest.raises(PermissionError):
        run_shard_merge(
            {"action": "audit", "dir": "/etc"},
            read_roots=(tmp_path,),
            write_roots=(tmp_path,),
        )
    with pytest.raises(PermissionError):
        run_shard_merge(
            {"action": "render", "dir": "shards", "out_path": "AGENTS.md"},
            read_roots=(tmp_path,),
            write_roots=(tmp_path,),
        )


async def test_shard_merge_registered_through_real_runtime_entry(
    tmp_path: Path,
) -> None:
    _seed_shards(tmp_path)
    runtime = NikaToolRuntime()
    register_shard_merge_tool(runtime, WorkspaceMount(roots=(tmp_path,)))
    assert "shard_merge" in ALL_DECLARED_TOOLS
    ident = SessionIdentity(
        session_id="s_main_shard",
        task_id="t_1",
        specialist=SpecialistId.MAIN,
        kind=TaskKind.INGRESS,
        depth=0,
    )
    scoped = runtime.scope(ident, frozenset({"shard_merge"}))
    res = await scoped.execute(
        ToolCall(
            "sm_1",
            "shard_merge",
            json.dumps(
                {"action": "audit", "dir": "shards", "source": "source.md"}
            ),
        ),
        {"action": "audit", "dir": "shards", "source": "source.md"},
        session_id="s_main_shard",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert res.is_error is False
    assert json.loads(str(res.content))["unique_items"] == 3
    assert SHARD_MERGE_SPEC.name == "shard_merge"


def test_lookup_and_select_resolve_coordinates_and_reject_mismatches(
    tmp_path: Path,
) -> None:
    (tmp_path / "shards").mkdir()
    (tmp_path / "draft.md").write_text(
        "# 标题\n\n## 背景\n对比了基线。\n\n## 失败簇\n- P1：后台完成但最终消息未发出。\n",
        encoding="utf-8",
    )
    (tmp_path / "shards" / "pool_a.md").write_text(
        "- 基线评测配置是否与本论完全一致？ [src:draft.md#L4]\n"
        "- P1 最终消息未发出的断点在投递还是客户端？ [src:draft.md#L7]\n"
        "- P1 的平台受理回执是否有逐题 ID？ [src:draft.md#L7]\n"
        "- 越界条目 [src:draft.md#L99]\n"
        "- 无行号条目 [src:draft.md]\n",
        encoding="utf-8",
    )

    looked = json.loads(
        str(
            run_shard_merge(
                {"action": "lookup", "dir": "shards", "source": "draft.md", "query": "P1"},
                read_roots=(tmp_path,),
                write_roots=(tmp_path,),
            ).content
        )
    )
    assert looked["total_matches"] == 2
    assert looked["items"][0]["id"] == "E0002"
    assert looked["items"][0]["line"] == 7
    assert looked["items"][0]["section"] == "失败簇"
    assert "机械坐标" in looked["citation_note"]

    out = json.loads(
        str(
            run_shard_merge(
                {
                    "action": "select",
                    "dir": "shards",
                    "source": "draft.md",
                    "out_path": "out/top10.html",
                    "selections": [
                        {
                            "id": "E0002",
                            "merged_ids": ["E0003"],
                            "expected_line": 7,
                            "note": "直接根因",
                        },
                        {"id": "E0001"},
                    ],
                },
                read_roots=(tmp_path,),
                write_roots=(tmp_path,),
            ).content
        )
    )
    assert out["citation_semantics"] == "mechanical_coordinate_only"
    assert "draft.md:7" in out["top_markdown"]
    assert "E0002/E0003" in out["top_markdown"]
    assert out["selections"][0]["lines"] == [7]
    assert out["selections"][0]["section"] == "失败簇"
    assert "机械坐标" in (tmp_path / "out" / "top10.md").read_text(encoding="utf-8")

    # 1) Unknown ID -> reject
    with pytest.raises(ValueError, match="未知条目 ID.*E9999"):
        run_shard_merge(
            {
                "action": "select",
                "dir": "shards",
                "source": "draft.md",
                "out_path": "out/bad.html",
                "selections": [{"id": "E9999"}],
            },
            read_roots=(tmp_path,),
            write_roots=(tmp_path,),
        )

    # 2) Expected-line mismatch -> reject
    with pytest.raises(ValueError, match="行号错配.*E0002"):
        run_shard_merge(
            {
                "action": "select",
                "dir": "shards",
                "source": "draft.md",
                "out_path": "out/bad.html",
                "selections": [{"id": "E0002", "expected_line": 4}],
            },
            read_roots=(tmp_path,),
            write_roots=(tmp_path,),
        )

    # 3) Cross-section merge mismatch -> reject
    with pytest.raises(ValueError, match="合并引用错配.*E0001"):
        run_shard_merge(
            {
                "action": "select",
                "dir": "shards",
                "source": "draft.md",
                "out_path": "out/bad.html",
                "selections": [{"id": "E0002", "merged_ids": ["E0001"]}],
            },
            read_roots=(tmp_path,),
            write_roots=(tmp_path,),
        )

    # 4) Out-of-range shard coordinate -> reject
    with pytest.raises(ValueError, match="E0004 行号越界"):
        run_shard_merge(
            {
                "action": "select",
                "dir": "shards",
                "source": "draft.md",
                "out_path": "out/bad.html",
                "selections": [{"id": "E0004"}],
            },
            read_roots=(tmp_path,),
            write_roots=(tmp_path,),
        )

    # 5) Missing line coordinate -> reject
    with pytest.raises(ValueError, match="E0005 的来源标注缺少行号"):
        run_shard_merge(
            {
                "action": "select",
                "dir": "shards",
                "source": "draft.md",
                "out_path": "out/bad.html",
                "selections": [{"id": "E0005"}],
            },
            read_roots=(tmp_path,),
            write_roots=(tmp_path,),
        )
