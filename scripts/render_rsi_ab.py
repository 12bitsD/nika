#!/usr/bin/env python3
"""Render a self-contained HTML A/B report from two RSI run directories."""

from __future__ import annotations

import argparse
import html
import json
from pathlib import Path
from typing import Any

_STYLE = (
    "body{font-family:-apple-system,'PingFang SC','Noto Sans CJK SC',sans-serif;"
    "max-width:1280px;margin:24px auto;padding:0 20px;color:#191919;background:#fff}"
    "h1{font-size:22px;border-bottom:2px solid #191919;padding-bottom:8px}"
    "h2{font-size:17px;margin-top:26px;border-left:4px solid #191919;padding-left:8px}"
    ".cards{display:flex;gap:14px;flex-wrap:wrap;margin:14px 0}"
    ".card{border:1px solid #ccc;padding:10px 16px;min-width:200px;background:#fafafa}"
    ".card b{display:block;font-size:20px;margin-top:4px}"
    "table{border-collapse:collapse;width:100%;font-size:12.5px;margin-top:10px}"
    "th,td{border:1px solid #d4d4d4;padding:6px 8px;text-align:left;vertical-align:top}"
    "th{background:#efefef}.pass{color:#146c2e;font-weight:600}.fail{color:#a11;font-weight:600}"
    "details{margin-top:10px;border:1px solid #ddd;padding:8px 12px;background:#fcfcfc}"
    "summary{cursor:pointer;font-weight:600}pre{white-space:pre-wrap;font-size:12px;"
    "font-family:ui-monospace,SFMono-Regular,monospace;background:#f5f5f5;padding:8px}"
    ".meta{color:#555;font-size:13px}.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}"
)


def _load(path: Path) -> dict[str, Any]:
    data = json.loads((path / "summary.json").read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {"results": data}


def _fmt_tel(t: dict[str, Any]) -> str:
    tel = t.get("telemetry") or {}
    if not tel:
        return "未采集"
    ag = tel.get("agent") or {}
    secs = tel.get("agent_wall_seconds", tel.get("wall_seconds", "?"))
    calls = ag.get("model_calls", "未采集")
    tools = tel.get("tool_calls", "未采集")
    in_tok = ag.get("input_tokens", "未采集")
    out_tok = ag.get("output_tokens", "未采集")
    tok = (
        f"{in_tok}/{out_tok}"
        if isinstance(in_tok, int) and isinstance(out_tok, int)
        else "未采集"
    )
    return f"{secs}s · 模型{calls}次 · 工具{tools}次 · in/out tok {tok}"


def _cell(r: dict[str, Any] | None) -> tuple[str, str, str]:
    if not r:
        return "—", "—", "—"
    t = r["trials"][0]
    cls = "pass" if r["pass_k_all"] else "fail"
    gate = "PASS" if r["pass_k_all"] else "FAIL"
    l123 = f"L1 {t['l1_points_45']} / L2 {t['l2_points_35']} / L3a {t['l3a_points_10']}"
    return f"<span class='{cls}'>{r['mean_score']} ({gate})</span>", l123, _fmt_tel(t)


def render_ab_html(
    base: dict[str, Any],
    cand: dict[str, Any],
    *,
    base_label: str,
    cand_label: str,
    note: str = "",
) -> str:
    esc = html.escape
    b_map = {r["case_id"]: r for r in base.get("results", [])}
    c_map = {r["case_id"]: r for r in cand.get("results", [])}
    ids = sorted(set(b_map) | set(c_map))

    def _stats(m: dict[str, dict[str, Any]]) -> tuple[str, str]:
        if not m:
            return "0/0", "0.0"
        ok = sum(1 for r in m.values() if r["pass_k_all"])
        avg = sum(r["mean_score"] for r in m.values()) / len(m)
        return f"{ok}/{len(m)}", f"{avg:.1f}"

    b_pass, b_avg = _stats(b_map)
    c_pass, c_avg = _stats(c_map)
    rows: list[str] = []
    details: list[str] = []
    for cid in ids:
        b, c = b_map.get(cid), c_map.get(cid)
        bs, bl, bt = _cell(b)
        cs, cl, ct = _cell(c)
        delta = f"{c['mean_score'] - b['mean_score']:+.1f}" if b and c else "—"
        tier = (c or b or {}).get("tier", "")
        pillar = (c or b or {}).get("pillar", "")
        rows.append(
            f"<tr><td><code>{esc(cid)}</code><div class='meta'>{esc(pillar)} · {esc(tier)}</div></td>"
            f"<td>{bs}<div class='meta'>{esc(bl)}</div><div class='meta'>{esc(bt)}</div></td>"
            f"<td>{cs}<div class='meta'>{esc(cl)}</div><div class='meta'>{esc(ct)}</div></td>"
            f"<td><b>{esc(delta)}</b></td></tr>"
        )
        bt0 = b["trials"][0] if b else {}
        ct0 = c["trials"][0] if c else {}
        b_note = bt0.get("l1_summary") if not bt0.get("l1_hard_gate") else bt0.get("l2_note", "")
        c_note = ct0.get("l1_summary") if not ct0.get("l1_hard_gate") else ct0.get("l2_note", "")
        b_reply = "\n\n".join(bt0.get("flat_replies") or []) or "(空回复)"
        c_reply = "\n\n".join(ct0.get("flat_replies") or []) or "(空回复)"
        details.append(
            f"<details><summary>{esc(cid)} — 评审判语与最终回复对比</summary>"
            f"<div class='grid'><div><h3>{esc(base_label)}</h3>"
            f"<p class='meta'>{esc(str(b_note))}</p><pre>{esc(b_reply[:4000])}</pre></div>"
            f"<div><h3>{esc(cand_label)}</h3>"
            f"<p class='meta'>{esc(str(c_note))}</p><pre>{esc(c_reply[:4000])}</pre></div></div></details>"
        )
    note_html = f"<p class='meta'>{esc(note)}</p>" if note else ""
    return (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>cloud_trace A/B 对比报告</title><style>{_STYLE}</style></head><body>"
        "<h1>cloud_trace 套件 A/B 对比报告（canary + dev，8 题，pass^1）</h1>"
        f"{note_html}"
        f"<div class='cards'><div class='card'>{esc(base_label)}<b>Pass {esc(b_pass)} ｜ 均分 {esc(b_avg)}</b></div>"
        f"<div class='card'>{esc(cand_label)}<b>Pass {esc(c_pass)} ｜ 均分 {esc(c_avg)}</b></div></div>"
        "<h2>逐题得分与运行指标</h2><table><thead><tr><th>用例</th>"
        f"<th>{esc(base_label)}</th><th>{esc(cand_label)}</th><th>Δ 分数</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table><h2>逐题判语与回复明细</h2>"
        + "".join(details)
        + "</body></html>\n"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline-dir", type=Path, required=True)
    ap.add_argument("--candidate-dir", type=Path, required=True)
    ap.add_argument("--baseline-label", default="Baseline")
    ap.add_argument("--candidate-label", default="Candidate")
    ap.add_argument("--note", default="")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    out_html = render_ab_html(
        _load(args.baseline_dir),
        _load(args.candidate_dir),
        base_label=args.baseline_label,
        cand_label=args.candidate_label,
        note=args.note,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(out_html, encoding="utf-8")
    print(f"wrote {args.out} ({len(out_html)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
