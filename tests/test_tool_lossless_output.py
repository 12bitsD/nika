"""Invariants for lossless bash output paging and structured grep pagination."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from nextloop import Completed, SQLiteEventStore, ToolCall
from nextloop.events.outcome import outcome_event
from nextloop.execute.result_read import with_result_reads

from nika.core.tools import NikaToolRuntime
from nika.proc import run_bounded_process
from nika.workspace.workspace import (
    WorkspaceMount,
    _decode_bash_result,
    register_workspace_tools,
)

_HIT_LINE_RE = re.compile(r":L\d+: ")


def _find_spec(runtime: NikaToolRuntime, name: str):
    return next(s for s in runtime.catalog() if s.name == name)


async def test_bash_120kb_output_paged_losslessly_via_read_tool_result(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(ws,)))
    marker = "TAIL_MARKER_120KB_EOF_UNIQUE"
    cmd = (
        "python3 -c \"import sys; "
        "[sys.stdout.write(f'line {i:05d} ' + 'x'*80 + '\\n') "
        "for i in range(1400)]; "
        f"sys.stdout.write('{marker}\\n')\""
    )
    out = await runtime.invoke_direct(
        "bash", {"command": cmd, "cwd": str(ws)}
    )
    assert out.is_error is False, out.content[:300]
    assert marker in out.content
    assert len(out.content.encode("utf-8")) > 120_000

    db = tmp_path / "events.db"
    store = SQLiteEventStore(str(db))
    paged_rt = with_result_reads(runtime, store, page_bytes=50_000)
    call = ToolCall(
        call_id="c_bash", name="bash", arguments='{"command":"..."}'
    )
    ev = outcome_event(
        call,
        out,
        turn=1,
        step=1,
        spec=_find_spec(runtime, "bash"),
        result_bytes=50_000,
    )
    epoch, seq, _ = await store.attach_writer("s_lossless", force=True)
    await store.append("s_lossless", epoch, seq + 1, [ev])

    reassembled = bytearray()
    offset = 0
    pages = 0
    while True:
        page = await paged_rt.execute(
            ToolCall(
                call_id=f"c_page_{pages}",
                name="read_tool_result",
                arguments="{}",
            ),
            {"event_id": ev.event_id, "offset": offset, "limit": 50_000},
            session_id="s_lossless",
            turn=1,
            step=2 + pages,
            cancel=asyncio.Event(),
        )
        assert isinstance(page, Completed)
        assert page.is_error is False, page.content
        header, _, body = page.content.partition("\n")
        assert f"event_id={ev.event_id}" in header
        m_next = re.search(r"next_offset=(\d+)", header)
        reassembled.extend(body.encode("utf-8"))
        pages += 1
        if not m_next:
            break
        nxt = int(m_next.group(1))
        assert nxt > offset
        offset = nxt
    assert pages >= 2
    assert marker in reassembled.decode("utf-8")
    store.close()


async def test_bash_pipe_cap_spills_full_output_and_marks_truncation(
    tmp_path: Path,
) -> None:
    marker = "SPILL_TAIL_MARKER_UNIQUE"
    cmd = f"python3 -c \"print('y'*20000); print('{marker}')\""
    res = await run_bounded_process(
        ["/bin/bash", "-c", cmd], max_output_bytes=4096, spill_output=True
    )
    capped_only = await run_bounded_process(
        ["/bin/bash", "-c", cmd], max_output_bytes=4096
    )
    assert capped_only.stdout_truncated_bytes > 0
    assert capped_only.stdout_spill_path is None
    completed = _decode_bash_result(res)
    assert "[stdout truncated at" in completed.content
    assert res.stdout_spill_path is not None
    spill = Path(res.stdout_spill_path)
    assert await asyncio.to_thread(spill.is_file)
    text = await asyncio.to_thread(spill.read_text, encoding="utf-8")
    assert marker in text
    await asyncio.to_thread(spill.unlink)


async def test_grep_paginates_200_matches_and_errors_on_missing_path(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    lines = [f"row {i:03d} grep_probe_line" for i in range(1, 201)]
    lines.append("long_grep_probe_line " + "z" * 300 + " LONG_LINE_END_MARKER")
    (ws / "data.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(ws,)))

    collected: list[str] = []
    offset = 0
    seen_offsets: set[int] = set()
    for _ in range(12):
        assert offset not in seen_offsets
        seen_offsets.add(offset)
        res = await runtime.invoke_direct(
            "grep",
            {
                "pattern": "grep_probe_line",
                "path": str(ws),
                "limit": 60,
                "offset": offset,
            },
        )
        assert res.is_error is False, res.content
        if "No matches" in res.content or "out of range" in res.content:
            break
        hit_lines = [
            ln for ln in res.content.splitlines() if _HIT_LINE_RE.search(ln)
        ]
        assert hit_lines
        collected.extend(hit_lines)
        m_next = re.search(r"next_offset=(\d+)", res.content)
        if not m_next:
            break
        offset = int(m_next.group(1))
    assert len(collected) == 201
    assert len(set(collected)) == 201
    assert any("LONG_LINE_END_MARKER" in ln for ln in collected)

    missing = await runtime.invoke_direct(
        "grep", {"pattern": "x", "path": str(ws / "does_not_exist")}
    )
    assert missing.is_error is True
    assert "not found" in missing.content.lower() or "不存在" in missing.content


async def test_grep_context_ignore_case_glob_and_out_of_range(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text(
        "one\nNeedle_Hit\ntwo\nthree\nfour\nNeedle_Hit\nsix\n", encoding="utf-8"
    )
    (ws / "b.md").write_text("Needle_Hit in markdown\n", encoding="utf-8")
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(ws,)))

    res = await runtime.invoke_direct(
        "grep",
        {
            "pattern": "needle_hit",
            "path": str(ws),
            "ignore_case": True,
            "glob": "*.txt",
            "context": 1,
        },
    )
    assert res.is_error is False, res.content
    assert "showing 1-2 of 2 matches" in res.content
    assert "a.txt:L1- one" in res.content
    assert "a.txt:L2: Needle_Hit" in res.content
    assert "a.txt:L3- two" in res.content
    assert "a.txt:L6: Needle_Hit" in res.content
    assert "b.md" not in res.content

    past = await runtime.invoke_direct(
        "grep", {"pattern": "Needle_Hit", "path": str(ws), "offset": 99}
    )
    assert past.is_error is True
    assert "out of range" in past.content
    assert "total matches: 3" in past.content


async def test_bash_separates_stdout_and_stderr(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(ws,)))
    out = await runtime.invoke_direct(
        "bash",
        {
            "command": "printf 'out_text\\n'; printf 'err_text\\n' >&2",
            "cwd": str(ws),
        },
    )
    assert out.is_error is False
    assert "out_text" in out.content
    assert "--- stderr ---" in out.content
    assert "err_text" in out.content


async def test_bash_spill_log_is_readable_via_grep_tool(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(ws,)))
    marker = "OVER_1MIB_SPILL_TAIL_MARKER"
    cmd = (
        "python3 -c \"import sys; "
        "[sys.stdout.write('q'*100 + '\\n') for _ in range(12000)]; "
        f"sys.stdout.write('{marker}\\n')\""
    )
    out = await runtime.invoke_direct(
        "bash", {"command": cmd, "cwd": str(ws)}
    )
    assert out.is_error is False, out.content[:300]
    assert "[stdout truncated at" in out.content
    m = re.search(r"full log \(\d+ bytes\): (\S+)\]", out.content)
    assert m is not None, out.content[:400]
    spill_path = m.group(1)
    try:
        found = await runtime.invoke_direct(
            "grep", {"pattern": marker, "path": spill_path}
        )
        assert found.is_error is False, found.content
        assert marker in found.content
    finally:
        sp = Path(spill_path)
        if await asyncio.to_thread(sp.exists):
            await asyncio.to_thread(sp.unlink)


async def test_grep_context_lines_with_line_marker_do_not_corrupt_pagination(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    blocks = []
    for i in range(6):
        blocks.append(
            f"before {i} fake:L999: not_a_hit\n"
            f"real_hit_{i} NEEDLE\n"
            f"after {i} fake:L1000: also_not_a_hit\n"
            "gap line\n"
        )
    (ws / "tricky.txt").write_text("".join(blocks), encoding="utf-8")
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(ws,)))

    hit_lines: list[str] = []
    after_lines: list[str] = []
    for page_idx, offset in enumerate((0, 2, 4)):
        res = await runtime.invoke_direct(
            "grep",
            {
                "pattern": "NEEDLE",
                "path": str(ws),
                "context": 1,
                "limit": 2,
                "offset": offset,
            },
        )
        assert res.is_error is False, res.content
        expected_total = f"{offset + 3}+" if page_idx < 2 else "6"
        hdr = f"showing {offset + 1}-{offset + 2} of {expected_total} matches"
        assert hdr in res.content
        hits = [ln for ln in res.content.splitlines() if "NEEDLE" in ln]
        assert len(hits) == 2, res.content
        assert all(": " in ln.split("tricky.txt", 1)[1] for ln in hits)
        hit_lines.extend(hits)
        after_lines.extend(
            ln for ln in res.content.splitlines() if "- after " in ln
        )
    assert len(hit_lines) == 6
    assert len(set(hit_lines)) == 6
    assert len(after_lines) == 6, after_lines

    past = await runtime.invoke_direct(
        "grep", {"pattern": "NEEDLE", "path": str(ws), "offset": 6}
    )
    assert past.is_error is True
    assert "total matches: 6" in past.content


async def test_grep_offset_out_of_range_on_zero_matches_is_error(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("hello\n", encoding="utf-8")
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(ws,)))
    res = await runtime.invoke_direct(
        "grep", {"pattern": "absent", "path": str(ws), "offset": 5}
    )
    assert res.is_error is True
    assert "out of range" in res.content
    assert "total matches: 0" in res.content


async def test_spill_dir_unregistered_file_is_not_readable_by_grep(
    tmp_path: Path,
) -> None:
    from nika.proc import bash_spill_dir

    ws = tmp_path / "ws"
    ws.mkdir()
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(ws,)))
    forged = bash_spill_dir() / "nika-bash-stdout-forged.log"
    await asyncio.to_thread(
        forged.write_text, "forged_secret\n", encoding="utf-8"
    )
    try:
        res = await runtime.invoke_direct(
            "grep", {"pattern": "forged_secret", "path": str(forged)}
        )
        assert res.is_error is True
        assert "outside allowed roots" in res.content
    finally:
        await asyncio.to_thread(forged.unlink, missing_ok=True)
