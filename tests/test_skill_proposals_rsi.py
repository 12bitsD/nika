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
        tool_msgs = [m for m in request.messages if m.role == "tool"]
        first_user = next(
            (str(m.content) for m in request.messages if m.role == "user"), ""
        )
        advertised = "- config-quick-check:" in sys_msg
        loaded_skill = any(
            "# 配置快速核对" in str(m.content) for m in tool_msgs
        )
        if advertised and not loaded_skill and "billing" not in first_user:
            self.skill_prompts_seen += 1
            return ModelResponse(
                content="",
                tool_calls=(
                    ToolCall(
                        call_id=f"call_sv_{len(tool_msgs)}",
                        name="skill_view",
                        arguments=json.dumps({"name": "config-quick-check"}),
                        operation_id=f"op_sv_{len(tool_msgs)}",
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if not tool_msgs and "billing" in first_user:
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
        if not any("retry_max" in str(m.content) for m in tool_msgs) and (
            not tool_msgs or loaded_skill
        ):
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
        tag = " SKILL_FOLLOWED" if loaded_skill else ""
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


class _AllowlistProbeProvider:
    """Attempts skill_view calls to verify allowlist enforcement in sandbox."""

    def __init__(self, names: tuple[str, ...]) -> None:
        self.names = names

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: Any
    ) -> ModelResponse:
        del attempt, cancel
        tool_msgs = [m for m in request.messages if m.role == "tool"]
        if len(tool_msgs) < len(self.names):
            target = self.names[len(tool_msgs)]
            return ModelResponse(
                content="",
                tool_calls=(
                    ToolCall(
                        call_id=f"sv_{len(tool_msgs)}",
                        name="skill_view",
                        arguments=json.dumps({"name": target}),
                        operation_id=f"op_sv_{len(tool_msgs)}",
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        return ModelResponse(content="done", finish_reason=FinishReason.STOP)


def _minimal_case(case_id: str, specialist: str, profile: str) -> Any:
    from nika.eval.rsi.schema import (
        CaseTier,
        ProbeReport,
        RegisterMode,
        RsiCase,
    )

    return RsiCase(
        case_id=case_id,
        specialist=specialist,
        pillar="skill_allowlist",
        tier=CaseTier.CANARY,
        register=RegisterMode.REFLEX,
        benchmark_ref="unit:skill_allowlist",
        turns=("检查可用技能。",),
        rubric="skill_view allowlist check",
        tool_profile=profile,
        setup=lambda ws: {"max_steps": "6"},
        verify=lambda ws, art: ProbeReport((), True, 45.0, "ok"),
    )


async def test_rsi_skill_view_enforces_pack_allowlist_and_mounted_dir(
    tmp_path: Path,
) -> None:
    from nika.eval.rsi.harness import execute_rsi_case

    coder_art, _ = await execute_rsi_case(
        _minimal_case("ALLOW_CODER", "coder", "coder_ws"),
        _AllowlistProbeProvider(("wiki",)),
        "You are coder.",
        repo_root=REPO_ROOT,
    )
    assert json.loads(coder_art.setup_meta["skill_view_calls_json"]) == []
    assert json.loads(coder_art.setup_meta["skill_view_denied_json"]) == [
        "wiki"
    ]
    assert "skill_view(wiki) -> denied_or_missing" in coder_art.tool_trace

    doc_art, _ = await execute_rsi_case(
        _minimal_case("ALLOW_DOC", "doc_write", "doc_research_ws"),
        _AllowlistProbeProvider(("wiki", "shard_merge")),
        "You are doc_research.",
        repo_root=REPO_ROOT,
    )
    assert json.loads(doc_art.setup_meta["skill_view_calls_json"]) == ["wiki"]
    assert json.loads(doc_art.setup_meta["skill_view_denied_json"]) == [
        "shard_merge"
    ]

    mounted = tmp_path / "mounted_skills" / "html-courseware"
    mounted.mkdir(parents=True)
    (mounted / "SKILL.md").write_text(
        "---\nname: html-courseware\ndescription: Build HTML slides\n---\n# Slides\n",
        encoding="utf-8",
    )
    mount_art, _ = await execute_rsi_case(
        _minimal_case("MOUNT_CODER", "coder", "coder_ws"),
        _AllowlistProbeProvider(("html-courseware",)),
        "You are coder.\n\nAvailable Skills:\n- html-courseware: Build HTML slides",
        repo_root=REPO_ROOT,
        skills_dir=mounted.parent,
        allowed_skills=("html-courseware",),
    )
    assert json.loads(mount_art.setup_meta["skill_view_calls_json"]) == [
        "html-courseware"
    ]
    assert json.loads(mount_art.setup_meta["skill_advertised_json"]) == [
        "html-courseware"
    ]


class _FrozenLectureProvider:
    """Drives frozen lecture-notes canary cases through real tool + judge paths."""

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: Any
    ) -> ModelResponse:
        del attempt, cancel
        if request.session_id.startswith("rsi_craft_"):
            return ModelResponse(
                content=json.dumps({"axes": {"a": 4}, "note": "structured"}),
                finish_reason=FinishReason.STOP,
            )
        if request.session_id.startswith("rsi_duel_"):
            return ModelResponse(
                content=json.dumps({"winner": "TIE", "reason": "comparable"}),
                finish_reason=FinishReason.STOP,
            )
        first_user = next(
            (str(m.content) for m in request.messages if m.role == "user"), ""
        )
        tool_msgs = [m for m in request.messages if m.role == "tool"]
        if not tool_msgs:
            return ModelResponse(
                content="",
                tool_calls=(
                    ToolCall(
                        call_id="sv_try",
                        name="skill_view",
                        arguments=json.dumps({"name": "lecture-notes-craft"}),
                        operation_id="op_sv_try",
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        if "工程 Wiki" in first_user:
            body = (
                "会话系统前缀缓存以 session_id 与角色、MEMORY.md 内容签名作为键；"
                "当 MEMORY.md 或角色定义变化时签名改变并使旧缓存失效，"
                "新会话重新构建前缀，同一会话内保持稳定。"
            )
        else:
            body = (
                "## Decision Tree 复习讲义\n\n"
                "符号定义：p 表示正例比例，n 表示样本数，E(A) 表示按属性 A 划分后的期望 Entropy，"
                "Gain 表示 Information Gain。\n\n"
                "计算步骤：根节点 Entropy 为 0.971，划分后 E(A) 为 0.918（另一属性为 0.951），"
                "对应 Gain 分别为 0.020 与更优划分值（参考 23MT-Q3）。\n\n"
                "Mini Case：给定 n = 14 的样本集，先算 p 与根节点 Entropy。\n"
                "Analysis：比较各属性的 E(A)，选择 Gain 最大的属性作为划分依据。\n"
                "Substitute：代入数值 0.971 与 0.918 验证计算过程并检查分支样本数。\n"
            )
        return ModelResponse(content=body, finish_reason=FinishReason.STOP)


_FROZEN_LECTURE_BANK = Path(
    "/Users/user/.nika/scratch/skill_rsi_ab/bank/lecture_notes_bank.py"
)


@pytest.mark.skipif(
    not _FROZEN_LECTURE_BANK.is_file(),
    reason="frozen lecture_notes bank absent",
)
async def test_frozen_lecture_notes_skill_mount_and_trigger_observability(
    tmp_path: Path,
) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "lecture_notes_bank", _FROZEN_LECTURE_BANK
    )
    assert spec is not None and spec.loader is not None
    bank = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bank)
    frozen_cases = bank.load_cases("canary")
    assert len(frozen_cases) == 2

    mem = tmp_path / "mem_doc"
    write_skill_proposals(
        mem,
        [
            _procedure_proposal(
                title="复习讲义步骤规范",
                skill_name="lecture-notes-craft",
                role="doc_research",
            )
        ],
        repo_root=REPO_ROOT,
    )
    pid = list_proposals(mem)[0]["id"]
    provider = _FrozenLectureProvider()
    summary = await run_proposal_rsi_ab(
        mem,
        pid,
        provider=provider,
        judge_provider=provider,
        repo_root=REPO_ROOT,
        specialist="doc_research",
        cases=frozen_cases,
    )
    assert summary["hard_gate_all"] is True
    obs = summary["trigger_observability"]
    for cid, row in obs.items():
        assert row["advertised"] is True, cid
        assert row["candidate_skill_view_called"] is True, cid
        assert row["baseline_skill_view_called"] is False, cid
        assert "lecture-notes-craft" in row["baseline_skill_view_denied"], cid

    mem_coder = tmp_path / "mem_coder"
    write_skill_proposals(
        mem_coder,
        [
            _procedure_proposal(
                title="复习讲义步骤规范",
                skill_name="lecture-notes-craft",
                role="coder",
            )
        ],
        repo_root=REPO_ROOT,
    )
    pid_coder = list_proposals(mem_coder)[0]["id"]
    wrong_role = await run_proposal_rsi_ab(
        mem_coder,
        pid_coder,
        provider=provider,
        judge_provider=provider,
        repo_root=REPO_ROOT,
        specialist="coder",
        cases=frozen_cases[:1],
    )
    row_coder = next(iter(wrong_role["trigger_observability"].values()))
    assert row_coder["advertised"] is False
    assert row_coder["candidate_skill_view_called"] is False
