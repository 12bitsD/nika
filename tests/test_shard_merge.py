"""Unit tests for the production shard_merge tool and real tool entry."""

from __future__ import annotations

import asyncio
import json
from html.parser import HTMLParser
from pathlib import Path

import pytest
from nextloop import Completed, ToolCall

from nika.contracts import SessionIdentity, SpecialistId, TaskKind
from nika.core.tools import NikaToolRuntime
from nika.daemon.assembly import ALL_DECLARED_TOOLS
from nika.skills.shard_merge import (
    SHARD_MERGE_SPEC,
    audit_shards,
    register_shard_merge_tool,
    run_shard_merge,
)
from nika.workspace.workspace import WorkspaceMount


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
    assert isinstance(res, Completed)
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


def test_p0_pattern_traversal_rejected_and_symlinks_skipped_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_shards(tmp_path)
    outside = tmp_path.parent / "outside_ctx"
    outside.mkdir(exist_ok=True)
    secret_md = outside / "CONTEXT.md"
    secret_md.write_text("- 根外敏感问题不应被读取 [src:source.md#L3]\n", encoding="utf-8")

    with pytest.raises(ValueError, match="pattern"):
        run_shard_merge(
            {"action": "audit", "dir": "shards", "pattern": "../*/CONTEXT.md"},
            read_roots=(tmp_path, tmp_path.parent),
            write_roots=(tmp_path,),
        )
    with pytest.raises(ValueError, match="pattern"):
        run_shard_merge(
            {"action": "audit", "dir": "shards", "pattern": "/etc/*.md"},
            read_roots=(tmp_path,),
            write_roots=(tmp_path,),
        )

    # Intermediate symlink directory and leaf symlink are skipped with a warning,
    # never followed, and never crash the rest of the pool.
    (tmp_path / "shards" / "escape").symlink_to(outside, target_is_directory=True)
    (tmp_path / "shards" / "leak.md").symlink_to(secret_md)
    (tmp_path / "shards" / "sub").mkdir()
    (tmp_path / "shards" / "sub" / "nested.md").write_text("- 子目录递归问题 [src:source.md#L3]\n", encoding="utf-8")
    scoped = json.loads(
        str(
            run_shard_merge(
                {"action": "audit", "dir": "shards", "pattern": "escape/*.md"},
                read_roots=(tmp_path, tmp_path.parent),
                write_roots=(tmp_path,),
            ).content
        )
    )
    assert scoped["raw_items"] == 0
    assert any("符号链接" in e["error"] for e in scoped["errors"])

    # Prove _is_generated_report never full-reads files via Path.read_bytes.
    orig_read_bytes = Path.read_bytes
    def _guarded_read_bytes(self: Path) -> bytes:
        if self.suffix == ".html":
            raise AssertionError("must stream header instead of read_bytes")
        return orig_read_bytes(self)
    monkeypatch.setattr(Path, "read_bytes", _guarded_read_bytes)

    rendered = run_shard_merge(
        {
            "action": "render",
            "dir": "shards",
            "pattern": "**/*.md",
            "out_path": "reports/all.html",
        },
        read_roots=(tmp_path, tmp_path.parent),
        write_roots=(tmp_path,),
    )
    meta = json.loads(str(rendered.content))
    assert meta["raw_items"] == 4
    assert any("符号链接" in e["error"] for e in meta["errors"])
    assert "根外敏感" not in (tmp_path / "reports" / "all.html").read_text(encoding="utf-8")


def test_p1_lookup_literal_only_and_regex_mode_removed(tmp_path: Path) -> None:
    import time

    _seed_shards(tmp_path)
    (tmp_path / "shards" / "pool_long.md").write_text(
        "- " + ("a" * 8000) + "! 问题 [src:source.md#L3]\n"
        "- 配额 403 是否需要重试？ [src:source.md#L3]\n",
        encoding="utf-8",
    )
    t0 = time.perf_counter()
    for evil in ("(a+)+$", "(a|aa)+$", "(.*)*x"):
        lit = json.loads(
            str(
                run_shard_merge(
                    {"action": "lookup", "dir": "shards", "query": evil},
                    read_roots=(tmp_path,),
                    write_roots=(tmp_path,),
                ).content
            )
        )
        assert lit["total_matches"] == 0
    assert time.perf_counter() - t0 < 0.5

    or_hits = json.loads(
        str(
            run_shard_merge(
                {"action": "lookup", "dir": "shards", "query": "配额|释放时机"},
                read_roots=(tmp_path,),
                write_roots=(tmp_path,),
            ).content
        )
    )
    assert or_hits["total_matches"] >= 2

    assert "query_mode" not in SHARD_MERGE_SPEC.parameters["properties"]
    with pytest.raises(ValueError, match="不支持正则"):
        run_shard_merge(
            {"action": "lookup", "dir": "shards", "query": "配额.*403", "query_mode": "regex"},
            read_roots=(tmp_path,),
            write_roots=(tmp_path,),
        )
    with pytest.raises(ValueError, match="长度超过上限"):
        run_shard_merge(
            {"action": "lookup", "dir": "shards", "query": "x" * 250},
            read_roots=(tmp_path,),
            write_roots=(tmp_path,),
        )


def test_p1_non_contiguous_lines_render_as_comma_ranges(tmp_path: Path) -> None:
    (tmp_path / "shards").mkdir()
    src_lines = ["# 标题", "", "## 背景", "第四行背景", "第五行背景"] + [
        f"第{i}行正文" for i in range(6, 15)
    ]
    (tmp_path / "draft.md").write_text("\n".join(src_lines) + "\n", encoding="utf-8")
    (tmp_path / "shards" / "pool_a.md").write_text(
        "- 主条目引用第四行？ [src:draft.md#L4]\n"
        "- 合并条目引用第十三行？ [src:draft.md#L13]\n"
        "- 连续条目引用第五行？ [src:draft.md#L5]\n",
        encoding="utf-8",
    )
    res = json.loads(
        str(
            run_shard_merge(
                {
                    "action": "select",
                    "dir": "shards",
                    "source": "draft.md",
                    "out_path": "out/top.html",
                    "selections": [
                        {"id": "E0001", "merged_ids": ["E0002"]},
                        {"id": "E0003", "merged_ids": ["E0001"]},
                    ],
                },
                read_roots=(tmp_path,),
                write_roots=(tmp_path,),
            ).content
        )
    )
    md = (tmp_path / "out" / "top.md").read_text(encoding="utf-8")
    html_text = (tmp_path / "out" / "top.html").read_text(encoding="utf-8")
    assert "draft.md:4,13" in res["top_markdown"]
    assert "draft.md:4-13" not in res["top_markdown"]
    assert "draft.md:4,13" in md and "draft.md:4,13" in html_text
    assert "draft.md:4-5" in res["top_markdown"]


def test_p1_pretty_json_documents_and_invalid_json_errors(tmp_path: Path) -> None:
    _seed_shards(tmp_path)
    (tmp_path / "shards" / "pretty.json").write_text(
        json.dumps(
            [
                {"question": "JSON 数组里的第一个问题是否被解析？", "source": "source.md#L3"},
                {"question": "JSON 数组里的第二个问题是否被解析？", "source": "source.md#L3"},
            ],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (tmp_path / "shards" / "wrapped.json").write_text(
        json.dumps(
            {"questions": [{"text": "包装对象里的问题是否被解析？", "source": "source.md#L3"}]},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (tmp_path / "shards" / "meta.json").write_text('{"version": 3}\n', encoding="utf-8")
    audit = audit_shards(tmp_path / "shards", base_root=tmp_path)
    by_file = {f["file"]: f["items"] for f in audit.files}
    assert by_file["shards/pretty.json"] == 2
    assert by_file["shards/wrapped.json"] == 1
    assert by_file["shards/meta.json"] == 0
    assert audit.errors == ()

    (tmp_path / "shards" / "broken.json").write_text('{"items": [\n  {"question": "半截"\n', encoding="utf-8")
    res = json.loads(
        str(
            run_shard_merge(
                {"action": "audit", "dir": "shards"},
                read_roots=(tmp_path,),
                write_roots=(tmp_path,),
            ).content
        )
    )
    assert any("broken.json" in e["file"] and "解析失败" in e["error"] for e in res["errors"])


def test_p2_render_inside_shard_dir_does_not_self_ingest_or_drift_ids(
    tmp_path: Path,
) -> None:
    _seed_shards(tmp_path)
    before = audit_shards(tmp_path / "shards", base_root=tmp_path, source_path=tmp_path / "source.md")
    run_shard_merge(
        {
            "action": "render",
            "dir": "shards",
            "source": "source.md",
            "out_path": "shards/top10.html",
            "top_ids": [before.clusters[0].canonical.item_id],
        },
        read_roots=(tmp_path,),
        write_roots=(tmp_path,),
    )
    assert (tmp_path / "shards" / "top10.html").is_file()
    assert (tmp_path / "shards" / "top10.md").is_file()
    for _ in range(2):
        after = json.loads(
            str(
                run_shard_merge(
                    {"action": "audit", "dir": "shards", "source": "source.md"},
                    read_roots=(tmp_path,),
                    write_roots=(tmp_path,),
                ).content
            )
        )
        assert after["raw_items"] == before.raw_count
        assert after["unique_items"] == len(before.clusters)
        assert [s["id"] for s in after["sample_items"]] == [
            c.canonical.item_id for c in before.clusters[:12]
        ]
        assert [f["file"] for f in after["files"]] == [f["file"] for f in before.files]


def test_p2_decode_errors_and_citation_and_file_size_limits(tmp_path: Path) -> None:
    _seed_shards(tmp_path)
    (tmp_path / "shards" / "gbk.md").write_bytes("- GBK 编码的问题不应静默乱码 [src:source.md#L3]\n".encode("gbk"))
    (tmp_path / "shards" / "utf16.md").write_bytes("- UTF-16 编码的问题可以正常解码 [src:source.md#L3]\n".encode("utf-16"))
    res = json.loads(
        str(
            run_shard_merge(
                {"action": "audit", "dir": "shards"},
                read_roots=(tmp_path,),
                write_roots=(tmp_path,),
            ).content
        )
    )
    assert any("gbk.md" in e["file"] and "解码失败" in e["error"] for e in res["errors"])
    utf16_meta = next(f for f in res["files"] if f["file"] == "shards/utf16.md")
    assert utf16_meta["items"] == 1

    # Oversized line-range citation is recorded per item without aborting the pool
    (tmp_path / "shards" / "bad_ref.md").write_text(
        "- 超大行区间 [src:source.md#L1-500]\n", encoding="utf-8"
    )
    audit_bad = audit_shards(
        tmp_path / "shards", base_root=tmp_path, source_path=tmp_path / "source.md"
    )
    assert audit_bad.raw_count == 7
    assert any("行号区间过大" in e["error"] for e in audit_bad.errors)
    looked = json.loads(
        str(
            run_shard_merge(
                {"action": "lookup", "dir": "shards", "source": "source.md", "query": "超大行区间"},
                read_roots=(tmp_path,),
                write_roots=(tmp_path,),
            ).content
        )
    )
    assert looked["total_matches"] == 1
    assert looked["items"][0]["line"] is None
    (tmp_path / "shards" / "bad_ref.md").unlink()

    (tmp_path / "shards" / "huge.md").write_bytes(b"x" * (2 * 1024 * 1024 + 10))
    with pytest.raises(ValueError, match="大小上限"):
        audit_shards(tmp_path / "shards", base_root=tmp_path)


def test_p2_near_duplicate_beyond_40_items_still_clusters_fast(tmp_path: Path) -> None:
    import time

    from nika.skills.shard_merge import ShardItem, _cluster_items

    anchor = "会话锁释放时机是否与最终消息发送存在跨会话并发竞态条件"
    near_dup = "会话锁释放时机是否与最终消息发送存在跨会话并发竞态条件？"
    vocab = [
        "数据库索引", "缓存淘汰", "消息队列", "证书轮换", "灰度开关",
        "限流阈值", "日志采样", "时钟漂移", "磁盘水位", "内存碎片",
    ]
    texts = [anchor]
    for i in range(300):
        w1, w2 = vocab[i % 10], vocab[(i // 10) % 10]
        texts.append(f"如何保证{w1}在{w2}场景下的{i:04d}号配置项是否需要调整")
    texts.append(near_dup)
    items = [
        ShardItem(f"R{idx:05d}", t, "shards/pool.md", idx, "source.md#L3")
        for idx, t in enumerate(texts, 1)
    ]
    t0 = time.perf_counter()
    clusters = _cluster_items(items)
    elapsed = time.perf_counter() - t0
    assert elapsed < 3.0
    merged = [c for c in clusters if len(c.members) > 1]
    assert any({m.line for m in c.members} == {1, 302} for c in merged)


def test_p1_render_refuses_to_overwrite_existing_input_shards_or_user_files(
    tmp_path: Path,
) -> None:
    _seed_shards(tmp_path)
    shard_path = tmp_path / "shards" / "pool_a.md"
    original = shard_path.read_text(encoding="utf-8")

    for out_name in ("shards/pool_a.html", "shards/pool_a"):
        with pytest.raises(FileExistsError, match="拒绝覆盖已有文件"):
            run_shard_merge(
                {"action": "render", "dir": "shards", "out_path": out_name},
                read_roots=(tmp_path,),
                write_roots=(tmp_path,),
            )
        assert shard_path.read_text(encoding="utf-8") == original

    # User file outside shards/ is equally protected
    (tmp_path / "notes.md").write_text("用户手写笔记\n", encoding="utf-8")
    with pytest.raises(FileExistsError, match="拒绝覆盖已有文件"):
        run_shard_merge(
            {"action": "render", "dir": "shards", "out_path": "notes.html"},
            read_roots=(tmp_path,),
            write_roots=(tmp_path,),
        )
    assert (tmp_path / "notes.md").read_text(encoding="utf-8") == "用户手写笔记\n"

    # Re-rendering over shard_merge's own previous report remains allowed
    for _ in range(2):
        run_shard_merge(
            {"action": "render", "dir": "shards", "out_path": "reports/summary.html"},
            read_roots=(tmp_path,),
            write_roots=(tmp_path,),
        )
    assert (tmp_path / "reports" / "summary.html").is_file()


def test_errors_are_deduplicated_and_bounded_across_audit_lookup_render(
    tmp_path: Path,
) -> None:
    (tmp_path / "shards").mkdir()
    (tmp_path / "draft.md").write_text(
        "# 标题\n\n## 背景\n第四行背景\n\n## 失败簇\n- P1 故障\n",
        encoding="utf-8",
    )
    for shard_idx in range(4):
        body = "".join(
            f"- 第 {shard_idx} 片第 {i} 条独立问题编号 {shard_idx * 1000 + i} [src:draft.md#L1-500]\n"
            for i in range(300)
        )
        (tmp_path / "shards" / f"pool_{shard_idx}.md").write_text(body, encoding="utf-8")
    (tmp_path / "shards" / "bad.jsonl").write_text(
        "".join('{"broken": \n' for _ in range(30)), encoding="utf-8"
    )

    audit_res = run_shard_merge(
        {"action": "audit", "dir": "shards", "source": "draft.md"},
        read_roots=(tmp_path,),
        write_roots=(tmp_path,),
    )
    assert len(str(audit_res.content)) < 50_000
    summary = json.loads(str(audit_res.content))
    assert summary["raw_items"] == 1200
    assert summary["errors_total"] >= 1230
    assert summary["errors_truncated"] is True
    assert len(summary["errors"]) <= 20
    keys = [(e["file"], e["error"]) for e in summary["errors"]]
    assert len(keys) == len(set(keys))
    per_file: dict[str, int] = {}
    for e in summary["errors"]:
        per_file[e["file"]] = per_file.get(e["file"], 0) + 1
    assert all(v <= 5 for v in per_file.values())

    lookup_res = run_shard_merge(
        {"action": "lookup", "dir": "shards", "source": "draft.md", "query": "独立问题", "limit": 5},
        read_roots=(tmp_path,),
        write_roots=(tmp_path,),
    )
    assert len(str(lookup_res.content)) < 50_000
    looked = json.loads(str(lookup_res.content))
    assert looked["errors_total"] == summary["errors_total"]
    assert len(looked["errors"]) <= 20

    first_id = summary["sample_items"][0]["id"]
    run_shard_merge(
        {"action": "render", "dir": "shards", "source": "draft.md", "out_path": "reports/r.html", "top_ids": [first_id]},
        read_roots=(tmp_path,),
        write_roots=(tmp_path,),
    )
    md = (tmp_path / "reports" / "r.md").read_text(encoding="utf-8")
    html_text = (tmp_path / "reports" / "r.html").read_text(encoding="utf-8")
    assert "已截断" in md and "已截断" in html_text
    assert md.count("行号区间过大") <= 20
    assert html_text.count("行号区间过大") <= 20


def test_utf16_bom_shards_and_source_work_across_audit_lookup_select(
    tmp_path: Path,
) -> None:
    (tmp_path / "shards").mkdir()
    (tmp_path / "draft.md").write_bytes(
        "# 标题\n\n## 失败簇\n- P1：最终消息未发出\n".encode("utf-16")
    )
    (tmp_path / "shards" / "pool_u16.md").write_bytes(
        "- P1 的最终投递状态机是否有持久化幂等键？ [src:draft.md#L4]\n"
        "- 清理任务如何避免重复补发最终消息？ [src:draft.md#L4]\n".encode("utf-16")
    )
    audit = json.loads(
        str(
            run_shard_merge(
                {"action": "audit", "dir": "shards", "source": "draft.md"},
                read_roots=(tmp_path,),
                write_roots=(tmp_path,),
            ).content
        )
    )
    assert audit["raw_items"] == 2
    assert audit["uncovered_sections"] == []

    looked = json.loads(
        str(
            run_shard_merge(
                {"action": "lookup", "dir": "shards", "source": "draft.md", "query": "幂等"},
                read_roots=(tmp_path,),
                write_roots=(tmp_path,),
            ).content
        )
    )
    assert looked["total_matches"] == 1
    assert looked["items"][0]["line"] == 4
    assert looked["items"][0]["section"] == "失败簇"

    selected = json.loads(
        str(
            run_shard_merge(
                {
                    "action": "select",
                    "dir": "shards",
                    "source": "draft.md",
                    "out_path": "reports/u16.html",
                    "selections": [{"id": "E0001", "merged_ids": ["E0002"]}],
                },
                read_roots=(tmp_path,),
                write_roots=(tmp_path,),
            ).content
        )
    )
    assert "draft.md:4" in selected["top_markdown"]
    assert selected["selections"][0]["section"] == "失败簇"
