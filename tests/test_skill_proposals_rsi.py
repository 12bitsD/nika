"""End-to-end tests for Dreaming -> Skill Proposal board -> real RSI A/B -> enable/revoke."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from nextloop import (
    CandidateRequest,
    FinishReason,
    ModelResponse,
    ToolCall,
)

from nika.dreaming import (
    DreamingProposal,
    SkillProposal,
    filter_extracted_proposal,
    write_skill_proposals,
)
from nika.skill_admin import SkillAdmin
from nika.skill_proposals import (
    enable_proposal,
    get_proposal,
    list_proposals,
    merge_skill_proposals,
    reject_proposal,
    revoke_proposal,
    update_proposal_draft,
)
from nika.skill_rsi import run_proposal_rsi_ab

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_admin(tmp_path: Path) -> SkillAdmin:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    from nika.daemon.assembly import ALL_DECLARED_TOOLS
    from nika.packs import load_specialist_packs
    from nika.tools import NikaToolRuntime

    packs = load_specialist_packs(
        REPO_ROOT / "specialists", available_tools=ALL_DECLARED_TOOLS
    )
    return SkillAdmin(
        repo_root=REPO_ROOT,
        home_dir=home,
        packs=packs,
        runtime=NikaToolRuntime(),
    )


class _RealRsiScriptedProvider:
    """Drives real RSI AgentLoop tool calls and real L2/L3b judge prompts."""

    def __init__(self) -> None:
        self.skill_prompts_seen = 0

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: Any
    ) -> ModelResponse:
        del attempt, cancel
        sys_msg = next(
            (str(m.content) for m in request.messages if m.role == "system"), ""
        )
        if request.session_id.startswith("rsi_craft_"):
            return ModelResponse(
                content=json.dumps(
                    {
                        "axes": {"a": 4, "b": 4, "c": 4, "d": 4},
                        "note": "grounded direct read",
                    }
                ),
                finish_reason=FinishReason.STOP,
            )
        if request.session_id.startswith("rsi_duel_"):
            user_msg = str(request.messages[-1].content)
            a_has = "SKILL_FOLLOWED" in user_msg.split("=== B ===")[0]
            b_has = "SKILL_FOLLOWED" in user_msg.split("=== B ===")[-1]
            winner = (
                "A"
                if a_has and not b_has
                else ("B" if b_has and not a_has else "TIE")
            )
            return ModelResponse(
                content=json.dumps(
                    {"winner": winner, "reason": "concise grounded answer"}
                ),
                finish_reason=FinishReason.STOP,
            )
        has_tool_result = any(m.role == "tool" for m in request.messages)
        first_user = next(
            (str(m.content) for m in request.messages if m.role == "user"), ""
        )
        if not has_tool_result and "billing" in first_user:
            return ModelResponse(
                content="",
                tool_calls=(
                    ToolCall(
                        call_id="call_disp_1",
                        name="message_peer",
                        arguments=json.dumps(
                            {
                                "specialist": "coder",
                                "message": (
                                    "修改 src/billing.py 与 src/invoice.py，"
                                    "用 Decimal 处理税率精度，并补齐 pytest 回归测试。"
                                ),
                            }
                        ),
                        operation_id="op_disp_1",
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if not has_tool_result:
            return ModelResponse(
                content="",
                tool_calls=(
                    ToolCall(
                        call_id="call_read_1",
                        name="read",
                        arguments=json.dumps({"path": "config.toml"}),
                        operation_id="op_read_1",
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        tag = ""
        if "# Skill: config-quick-check" in sys_msg:
            self.skill_prompts_seen += 1
            tag = " SKILL_FOLLOWED"
        if "billing" in first_user:
            return ModelResponse(
                content="已派 coder 用 Decimal 改造税率计算并补齐回归测试。",
                finish_reason=FinishReason.STOP,
            )
        return ModelResponse(
            content=f"retry_max = 4，timeout_sec = 18。{tag}".strip(),
            finish_reason=FinishReason.STOP,
        )


def _procedure_proposal(**overrides: Any) -> SkillProposal:
    base: dict[str, Any] = {
        "title": "配置快速核对",
        "trigger": "用户询问 config.toml 配置项时",
        "do_instead": "先用 read 读取 config.toml，直接回答具体数值",
        "evidence": "USER: 以后查配置先读文件直接给数值",
        "evidence_tier": "user_explicit",
        "route": "procedure",
        "skill_name": "config-quick-check",
        "role": "main",
    }
    base.update(overrides)
    return SkillProposal(**base)


def test_dreaming_routes_procedure_vs_advisory_and_corroborated_success(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "mem"
    trace = (
        "USER: 以后查配置先读文件直接给数值\n"
        "AGENT: read config.toml -> retry_max=4 (exit code=0, 测试通过)\n"
        "AGENT: read config.toml -> timeout_sec=18 (PASSED, 验证通过)\n"
    )
    proposal = DreamingProposal(
        skill_proposals=(
            _procedure_proposal(),
            _procedure_proposal(
                title="多次验证排障流程",
                skill_name="verified-debug-flow",
                evidence_tier="agent_verified",
            ),
            _procedure_proposal(
                title="单次未验证猜测",
                skill_name="unverified-guess",
                trigger="从不出现的关键词zzz",
                do_instead="执行 zzz 流程",
                evidence_tier="agent_verified",
            ),
            SkillProposal(
                title="汇报偏好建议",
                trigger="汇报",
                do_instead="先给结论",
                route="preference",
                evidence_tier="user_explicit",
            ),
            SkillProposal(
                title="框架规则建议",
                trigger="改代码前",
                do_instead="先读 AGENTS.md",
                route="harness",
                evidence_tier="user_explicit",
            ),
        )
    )
    filtered, rejected = filter_extracted_proposal(
        proposal, trace, trusted_owner=True
    )
    titles = [s.title for s in filtered.skill_proposals]
    assert "配置快速核对" in titles and "多次验证排障流程" in titles
    assert "单次未验证猜测" not in titles
    assert any(r.startswith("skill_without_user:单次未验证") for r in rejected)
    write_skill_proposals(mem, filtered.skill_proposals, repo_root=REPO_ROOT)
    items = {x["title"]: x for x in list_proposals(mem, repo_root=REPO_ROOT)}
    proc = items["配置快速核对"]
    assert proc["route"] == "procedure" and proc["status"] == "pending"
    assert "name: config-quick-check" in proc["draft_skill_md"]
    assert proc["can_enable"] is False
    corroborated = items["多次验证排障流程"]
    assert len(corroborated["sources"]) >= 2
    for adv_title in ("汇报偏好建议", "框架规则建议"):
        adv = items[adv_title]
        assert adv["status"] == "suggestion" and adv["can_enable"] is False
        assert adv["draft_skill_md"] == ""
    assert not (mem / "MEMORY.md").exists() and not (mem / "domains").exists()


def test_legacy_skills_json_dedup_and_existing_skill_comparison(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "mem"
    prop_dir = mem / "proposals"
    prop_dir.mkdir(parents=True)
    (prop_dir / "skills.json").write_text(
        json.dumps(
            [
                {
                    "title": "旧提案",
                    "trigger": "修复 bug",
                    "do_instead": "先跑测试",
                    "target": "AGENTS.md",
                }
            ]
        ),
        encoding="utf-8",
    )
    wiki_improve = _procedure_proposal(
        title="Wiki 检索补充步骤",
        skill_name="wiki",
        trigger="查 Wiki 时",
        do_instead="先 search 再 read 对应 H2",
    )
    merge_skill_proposals(mem, [wiki_improve], repo_root=REPO_ROOT)
    custom = _procedure_proposal(title="合并证据测试", skill_name="dedup-flow")
    merge_skill_proposals(mem, [custom], repo_root=REPO_ROOT)
    update_proposal_draft(
        mem,
        get_proposal(
            mem,
            [
                x["id"]
                for x in list_proposals(mem)
                if x["title"] == "合并证据测试"
            ][0],
        )["id"],
        "---\nname: dedup-flow\ndescription: edited\n---\n# Edited\n",
    )
    merge_skill_proposals(
        mem,
        [
            _procedure_proposal(
                title="合并证据测试",
                skill_name="dedup-flow",
                evidence="second run",
            )
        ],
        repo_root=REPO_ROOT,
    )
    items = {x["title"]: x for x in list_proposals(mem, repo_root=REPO_ROOT)}
    assert len(items) == 3
    assert items["旧提案"]["id"].startswith("sp_")
    assert items["Wiki 检索补充步骤"]["proposal_action"] == "improve"
    assert items["Wiki 检索补充步骤"]["existing_skill"]["origin"] == "builtin"
    assert "# Edited" in items["合并证据测试"]["draft_skill_md"]


async def test_real_rsi_ab_enable_edit_invalidate_revoke_and_reject(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "mem"
    admin = _make_admin(tmp_path)
    home = tmp_path / "home"
    write_skill_proposals(
        mem, [_procedure_proposal()], repo_root=REPO_ROOT, home_dir=home
    )
    rec = list_proposals(mem, repo_root=REPO_ROOT, home_dir=home)[0]
    pid = rec["id"]

    with pytest.raises(ValueError, match="尚无有效 RSI"):
        enable_proposal(mem, pid, admin=admin, confirm=True)

    provider = _RealRsiScriptedProvider()
    summary = await run_proposal_rsi_ab(
        mem,
        pid,
        provider=provider,
        judge_provider=provider,
        repo_root=REPO_ROOT,
        home_dir=home,
        specialist="main",
        tier="canary",
        only=("MAIN_P1_01",),
        max_cases=1,
    )
    assert summary["status"] == "completed"
    assert summary["hard_gate_all"] is True
    assert summary["case_count"] == 1
    assert provider.skill_prompts_seen == 1
    assert (Path(summary["report_dir"]) / "summary.json").is_file()
    assert not (home / "skills" / "config-quick-check").exists()

    evaluated = get_proposal(mem, pid, repo_root=REPO_ROOT, home_dir=home)
    assert evaluated["can_enable"] is True
    with pytest.raises(ValueError, match="明确确认"):
        enable_proposal(mem, pid, admin=admin, confirm=False)

    enabled = enable_proposal(mem, pid, admin=admin, confirm=True, role="main")
    assert enabled["status"] == "enabled"
    assert (home / "skills" / "config-quick-check" / "SKILL.md").is_file()
    avail = admin.available_for_role("main")["skills"]
    assert any(s["name"] == "config-quick-check" for s in avail)

    revoked = revoke_proposal(mem, pid, admin=admin)
    assert revoked["status"] == "revoked"
    assert not (home / "skills" / "config-quick-check").exists()
    avail_after = admin.available_for_role("main")["skills"]
    assert all(s["name"] != "config-quick-check" for s in avail_after)

    edited = update_proposal_draft(
        mem,
        pid,
        rec["draft_skill_md"].replace(
            "直接回答具体数值", "先列默认值与出处再回答"
        ),
    )
    assert edited["can_enable"] is False
    assert edited["evaluation_stale"] is True
    assert "失效" in edited["enable_block_reason"]
    with pytest.raises(ValueError, match="失效"):
        enable_proposal(mem, pid, admin=admin, confirm=True)

    rejected = reject_proposal(mem, pid)
    assert rejected["status"] == "rejected"
    with pytest.raises(ValueError, match="已拒绝"):
        enable_proposal(mem, pid, admin=admin, confirm=True)
