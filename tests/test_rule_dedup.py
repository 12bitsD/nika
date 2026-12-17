"""Invariants for collaboration/review rule dedup across prompt layers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from nika.contracts import SpecialistId
from nika.daemon.assembly import ALL_DECLARED_TOOLS
from nika.runtime.orchestration import REPORT_TASK_SPEC
from nika.runtime.scheduler import MESSAGE_PEER_SPEC
from nika.skills.packs import load_specialist_packs

REPO_ROOT = Path(__file__).resolve().parents[1]

CHINESE_ROLES = (
    SpecialistId.MAIN,
    SpecialistId.CODER,
    SpecialistId.EVAL,
    SpecialistId.DOC_RESEARCH,
    SpecialistId.TOP_TALENT,
)

COMMUNICATION_RULES = (
    "尊重明确要求",
    "先讲人话结论",
    "正文干净",
    "克制推送",
    "基于实证",
)

COLLAB_CONTRACT = (
    "message_peer",
    "wait=False",
    "cancel_task_id",
    "execution_receipt",
    "user_intervention",
    "report_task",
    "一票放行",
    "最多打回 1 次",
    "handoff",
    "consult_peer",
    "独立评审与盲审硬约束",
    "严禁让同一分身在同会话自审自改",
    "summary` ≤350 字",
)

ROLE_SPECIFIC = {
    SpecialistId.MAIN: ("team_ops` 技能 §5", "need_decision", "剥除密钥"),
    SpecialistId.CODER: (
        "评审规则见 `SYSTEM.md`",
        "非编码杂事",
        "need_decision",
    ),
    SpecialistId.EVAL: (
        "严格只读、零残留",
        "[Peer Review Question]",
        "按 `SYSTEM.md` 协作契约",
    ),
    SpecialistId.DOC_RESEARCH: ("证据分级", "防注入", "SYSTEM.md"),
    SpecialistId.TOP_TALENT: ("先算真实物理约束", "单变量对照实验", "SYSTEM.md"),
}


def _system_prompts() -> dict[SpecialistId, str]:
    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=ALL_DECLARED_TOOLS,
        wiki_repos=("work", "personal"),
    )
    return {
        role: packs[role].loop_config.system_prompt for role in CHINESE_ROLES
    }


def test_role_system_prompts_keep_authoritative_rules() -> None:
    prompts = _system_prompts()
    for role, sp in prompts.items():
        assert "{{" not in sp, role
        for token in (*COMMUNICATION_RULES, *COLLAB_CONTRACT):
            assert token in sp, (role, token)
        for token in ROLE_SPECIFIC[role]:
            assert token in sp, (role, token)


def test_role_agents_use_system_pointer_instead_of_duplicated_blocks() -> None:
    for role in ("main", "coder", "eval", "doc_research", "top_talent"):
        body = (
            REPO_ROOT / "specialists" / role / "AGENTS.md"
        ).read_text(encoding="utf-8")
        assert "SYSTEM.md" in body, role
    main_body = (
        REPO_ROOT / "specialists" / "main" / "AGENTS.md"
    ).read_text(encoding="utf-8")
    assert "独立评审必须交给" not in main_body
    assert "同一请求最多打回 1 次" not in main_body
    assert "team_ops` 技能 §5" in main_body
    coder_body = (
        REPO_ROOT / "specialists" / "coder" / "AGENTS.md"
    ).read_text(encoding="utf-8")
    assert "不要把自己包装成独立评审" not in coder_body
    assert "评审规则见 `SYSTEM.md`" in coder_body
    for role in ("eval", "doc_research", "top_talent"):
        body = (
            REPO_ROOT / "specialists" / role / "AGENTS.md"
        ).read_text(encoding="utf-8")
        assert "SYSTEM.md" in body and (
            "report_task" in body or "handoff" in body
        ), role


def test_team_ops_skill_keeps_main_sop_and_required_tokens() -> None:
    skill = (
        REPO_ROOT / "skills" / "team_ops" / "SKILL.md"
    ).read_text(encoding="utf-8")
    required = (
        "wait=False",
        "cancel_task_id",
        "team_ctl",
        "execution_receipt",
        "一票放行",
        "最多打回 1 次",
        "summary ≤350 字",
        "SYSTEM.md",
        "need_decision",
        "blocked",
        "handoff",
        "consult_peer",
    )
    for token in required:
        assert token in skill, token
    wish_sec = skill.split("## 5. `/wish` Mode Playbook", 1)[1]
    wish_tokens = (
        'specialist="eval"',
        "sandboxed to `scratch_roots`",
        "wait=False",
        "≤5 items",
        "repro sketch",
        "doc_research",
        "skip `eval` bash PoC",
        "JSON footer is missing",
        "target_files",
        "read_only",
        "fix_requested",
    )
    for token in wish_tokens:
        assert token in wish_sec, token


def _strip_descriptions(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _strip_descriptions(val)
            for key, val in value.items()
            if key != "description"
        }
    if isinstance(value, list):
        return [_strip_descriptions(item) for item in value]
    return value


EXPECTED_MESSAGE_PEER_SCHEMA: dict[str, Any] = {
    "additionalProperties": False,
    "properties": {
        "acceptance": {"type": "string"},
        "cancel_task_id": {"type": "string"},
        "clear_context": {"type": "boolean"},
        "constraints": {"type": "string"},
        "files": {"items": {"type": "string"}, "type": "array"},
        "message": {"type": "string"},
        "specialist": {
            "enum": ["coder", "doc_research", "eval", "top_talent"],
            "type": "string",
        },
        "wait": {"type": "boolean"},
    },
    "required": ["specialist"],
    "type": "object",
}

EXPECTED_REPORT_TASK_SCHEMA: dict[str, Any] = {
    "additionalProperties": False,
    "properties": {
        "status": {
            "enum": ["done", "need_decision", "blocked", "handoff"],
            "type": "string",
        },
        "summary": {"minLength": 1, "type": "string"},
        "target": {"minLength": 1, "type": "string"},
    },
    "required": ["status", "summary"],
    "type": "object",
}


def test_tool_spec_schemas_unchanged_except_descriptions() -> None:
    assert (
        _strip_descriptions(MESSAGE_PEER_SPEC.parameters)
        == EXPECTED_MESSAGE_PEER_SCHEMA
    )
    assert (
        _strip_descriptions(REPORT_TASK_SPEC.parameters)
        == EXPECTED_REPORT_TASK_SCHEMA
    )
    assert MESSAGE_PEER_SPEC.description == "给专职分身发消息协作"
    wait_schema = MESSAGE_PEER_SPEC.parameters["properties"]["wait"]
    assert wait_schema["type"] == "boolean"
    wait_desc = str(wait_schema["description"])
    assert "false（默认）" in wait_desc
    assert "回包自动唤醒" not in wait_desc
    assert "极短确认" not in wait_desc
    assert MESSAGE_PEER_SPEC.parameters["properties"]["specialist"][
        "enum"
    ] == ["coder", "doc_research", "eval", "top_talent"]
    assert REPORT_TASK_SPEC.parameters["properties"]["status"]["enum"] == [
        "done",
        "need_decision",
        "blocked",
        "handoff",
    ]
