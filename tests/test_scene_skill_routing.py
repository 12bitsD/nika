"""Unit, integration, and real-catalog reduction tests for scene Skill routing."""

from __future__ import annotations

from pathlib import Path

from nextloop import SkillRegistry

from nika.config import SkillRoutingConfig, load_nika_config
from nika.memory.memory_index_advisor import advise_memory_index
from nika.skills.scene_routing import (
    SceneRequest,
    SkillDoc,
    format_dynamic_skills_block,
    format_stable_skills_block,
    parse_skill_metadata,
    route_scene_skills,
    select_dispatch_skills,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _sample_skills() -> list[SkillDoc]:
    docs = [
        SkillDoc(
            name="wiki",
            description="Search and edit Git Wikis.",
            core=True,
            roles=("main", "doc_research"),
            origin="builtin",
        ),
        SkillDoc(
            name="doc_craft",
            description="Craft docs with bilingual term glosses.",
            core=True,
            roles=("main", "doc_research"),
            origin="builtin",
        ),
        SkillDoc(
            name="team_ops",
            description="Coordinate specialists.",
            core=True,
            roles=("main",),
            origin="builtin",
        ),
        SkillDoc(
            name="lecture-notes",
            description="期末复习讲义公式拆解与英文术语规范。",
            triggers=("复习讲义", "期末复习", "考点整理"),
            when_not=("工程 Wiki", "后端接口"),
            overrides=(
                "doc_craft: 课程讲义专业术语直接使用英文，不追加中文括注",
            ),
            aliases=("course notes",),
            scenes=("course",),
            roles=("main", "doc_research"),
        ),
        SkillDoc(
            name="html-courseware",
            description=(
                "Build self-contained HTML slides for a repo workspace."
            ),
            triggers=("HTML 课件", "黑白极简课件"),
            workspaces=("compiler-repo",),
            roles=("main", "coder"),
        ),
        SkillDoc(
            name="admin-secret",
            description="Main-only admin runbook.",
            triggers=("部署",),
            roles=("main",),
        ),
    ]
    for i in range(83):
        docs.append(
            SkillDoc(
                name=f"user-tool-{i:02d}",
                description=(
                    f"Specialized workflow {i} for niche automation tasks."
                ),
                roles=("main", "coder", "doc_research"),
            )
        )
    return docs


def test_parse_skill_metadata_optional_fields_and_fallback() -> None:
    rich = (
        "---\nname: lecture-notes\ndescription: Course notes\ntriggers:\n"
        "  - 复习讲义\n  - 期末复习\nwhen_not: [工程 Wiki]\n"
        "overrides: ['doc_craft: 免中文括注']\nscenes: [course]\ncore: false\n---\n# Body\n"
    )
    doc = parse_skill_metadata(rich, roles=("main",))
    assert doc.triggers == ("复习讲义", "期末复习")
    assert doc.when_not == ("工程 Wiki",)
    assert doc.scenes == ("course",) and doc.core is False
    minimal = parse_skill_metadata(
        "---\nname: plain\ndescription: Just a description\n---\n"
    )
    assert (
        minimal.name == "plain" and minimal.description == "Just a description"
    )
    assert minimal.triggers == () and minimal.overrides == ()


def test_stable_prefix_budget_and_dynamic_cjk_top3_with_overrides() -> None:
    skills = _sample_skills()
    plan = route_scene_skills(
        skills,
        SceneRequest(
            role="doc_research",
            prompt="帮我把这章内容整理成期末复习讲义，weights 不要写中文括注",
            workspace="/Users/dev/compiler-repo",
            max_stable=10,
            max_recommendations=3,
        ),
    )
    assert plan.scene == "course"
    assert len(plan.stable_skills) <= 10
    stable_names = {s.name for s in plan.stable_skills}
    assert {"wiki", "doc_craft", "lecture-notes"} <= stable_names
    assert "html-courseware" not in stable_names
    assert not any(n.startswith("user-tool-") for n in stable_names)
    main_ws = route_scene_skills(
        skills,
        SceneRequest(
            role="main",
            prompt="整理复习讲义",
            workspace="/Users/dev/compiler-repo",
        ),
    )
    assert "html-courseware" in {s.name for s in main_ws.stable_skills}

    general_plan = route_scene_skills(
        skills,
        SceneRequest(
            role="main", prompt="期末复习讲义，拆解 Entropy 公式并附 HTML 课件"
        ),
    )
    rec_names = [r.name for r in general_plan.recommended_skills]
    assert len(rec_names) <= 3
    assert {"lecture-notes", "html-courseware"} <= set(
        general_plan.allowed_skills
    )

    dyn_plan = route_scene_skills(
        skills,
        SceneRequest(
            role="main", prompt="把编译原理讲义整理一下，顺便执行部署"
        ),
    )
    assert "admin-secret" in [r.name for r in dyn_plan.recommended_skills]
    dyn = format_dynamic_skills_block(dyn_plan)
    assert "触发理由" in dyn or "命中" in dyn or "相关词" in dyn

    offdomain = route_scene_skills(
        skills,
        SceneRequest(
            role="doc_research", prompt="写一段工程 Wiki 说明介绍后端接口"
        ),
    )
    assert "lecture-notes" not in [r.name for r in offdomain.recommended_skills]
    assert offdomain.overrides == ()


def test_explicit_slash_and_dispatch_permission_filtering() -> None:
    skills = [
        *_sample_skills(),
        SkillDoc(
            name="owner-private-notes", roles=("main",), visibility="private"
        ),
    ]
    plan = route_scene_skills(
        skills, SceneRequest(role="main", prompt="/user-tool-42 跑一下这个流程")
    )
    assert "user-tool-42" in plan.allowed_skills
    assert "user-tool-42" in {s.name for s in plan.stable_skills}

    parent = route_scene_skills(
        skills,
        SceneRequest(
            role="main",
            prompt="/owner-private-notes 做 HTML 课件并执行部署",
            workspace="/work/compiler-repo",
        ),
    )
    child_skills = select_dispatch_skills(
        parent, target_role="coder", all_skills=skills
    )
    assert "html-courseware" in child_skills
    assert "wiki" not in child_skills
    assert "owner-private-notes" not in child_skills


async def test_scheduler_opt_in_scene_routing_and_dispatch_inheritance(
    tmp_path: Path,
) -> None:
    from nika.contracts import (
        IngressEnvelope,
        ReplyKind,
        ReplyTarget,
        SessionIdentity,
        SpeakerContext,
        SpecialistId,
        TaskKind,
    )
    from nika.core.tools import NikaToolRuntime
    from nika.daemon.assembly import ALL_DECLARED_TOOLS
    from nika.im.feishu import RecordedFeishuTransport
    from nika.runtime.delivery import SchedulerDeps
    from nika.runtime.scheduler import NikaScheduler
    from nika.skills.packs import load_specialist_packs
    from nika.skills.skill_admin import SkillAdmin
    from tests.support import AckModelProvider, build_ledger_store

    home = tmp_path / "home"
    for name, extra in (
        ("html-courseware", "triggers: [HTML 课件]\nroles_note: coder\n"),
        ("lecture-notes", "triggers: [复习讲义]\nscenes: [course]\n"),
    ):
        d = home / "skills" / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {name} desc\n{extra}---\n# {name}\n"
        )
    for i in range(15):
        d = home / "skills" / f"filler-{i:02d}"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(
            f"---\nname: filler-{i:02d}\ndescription: filler skill {i}\n---\n# F\n"
        )
    (home / "skills.toml").write_text(
        '[skills.html-courseware]\nenabled = ["main", "coder"]\n'
        '[skills.lecture-notes]\nenabled = ["main"]\n'
        + "".join(
            f'[skills.filler-{i:02d}]\nenabled = ["main"]\n' for i in range(15)
        ),
        encoding="utf-8",
    )
    packs = load_specialist_packs(
        REPO_ROOT / "specialists", available_tools=ALL_DECLARED_TOOLS
    )
    admin = SkillAdmin(
        repo_root=REPO_ROOT,
        home_dir=home,
        packs=packs,
        runtime=NikaToolRuntime(),
    )
    storage = build_ledger_store(tmp_path / "scene.db")
    runtime = NikaToolRuntime()
    try:
        await storage.ledger.ensure_thread(thread_key="web:scene", source="web")
        await storage.ledger.set_thread_workspace(
            "web:scene", "/tmp/compiler-repo"
        )
        cfg_off = SkillRoutingConfig(enabled=False)
        cfg_on = SkillRoutingConfig(enabled=True, max_stable_skills=10)
        sched_off = NikaScheduler(
            SchedulerDeps(
                ledger=storage.ledger,
                store=storage.store,
                provider=AckModelProvider(),
                runtime=runtime,
                packs=admin._packs,
                feishu_transport=RecordedFeishuTransport(),
                skill_admin=admin,
                skill_routing=cfg_off,
            )
        )
        sched_on = NikaScheduler(
            SchedulerDeps(
                ledger=storage.ledger,
                store=storage.store,
                provider=AckModelProvider(),
                runtime=NikaToolRuntime(),
                packs=admin._packs,
                feishu_transport=RecordedFeishuTransport(),
                skill_admin=admin,
                skill_routing=cfg_on,
            )
        )

        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_scene",
                "web",
                "web:scene",
                "做一个 HTML 课件",
                ReplyTarget(ReplyKind.WEB_ONLY),
                speaker=SpeakerContext(actor_id="owner", is_owner=True),
            )
        )
        task = dec.task
        assert task is not None
        thread = await storage.ledger.get_thread("web:scene")
        main_pack = next(
            p for p in admin._packs.values() if str(p.specialist) == "main"
        )
        legacy_block = sched_off._turn_skills_prefix(task, main_pack, thread)
        scene_block = sched_on._turn_skills_prefix(task, main_pack, thread)
        assert "filler-14" in legacy_block
        assert (
            "filler-14"
            not in scene_block.split("[Scene Skill Recommendations")[0]
        )
        assert "html-courseware" in scene_block
        assert len(scene_block) < len(legacy_block)

        ident = SessionIdentity(
            session_id=task.session_id,
            task_id=task.task_id,
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
        )
        sched_on._deps.runtime.bind_session(ident)
        out = await sched_on._deps.runtime.invoke_direct(
            "message_peer",
            {
                "specialist": "coder",
                "message": "帮忙做 HTML 课件",
                "wait": False,
            },
            session_id=task.session_id,
        )
        assert not out.is_error, out.content
        inherited = sched_on._card_scene_skills.get(("web:scene", "coder"), ())
        assert "html-courseware" in inherited
        assert "lecture-notes" in inherited
        await sched_on.close()
        await sched_off.close()
    finally:
        await storage.close()


def test_config_default_off_and_memory_dryrun(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("", encoding="utf-8")
    assert load_nika_config(cfg_path).skill_routing.enabled is False
    cfg_path.write_text(
        "[skill_routing]\nenabled = true\nmax_stable_skills = 8\n"
    )
    parsed = load_nika_config(cfg_path).skill_routing
    assert parsed.enabled is True and parsed.max_stable_skills == 8

    mem = tmp_path / "mem"
    mem.mkdir()
    md = (
        "# Memory\n\n- 用户偏好：先给结论，不要绕弯\n"
        "- 本机 pytest 路径为 /Users/x/.venv/bin/pytest，需 PYTHONPATH=src\n"
        "- 1. 先跑单测 2. 再开 Draft PR\n"
        "- PR #137 正在推进等待 CI\n"
    )
    (mem / "MEMORY.md").write_text(md, encoding="utf-8")
    advice = advise_memory_index(md)
    assert advice.stats["saved_bytes"] > 0
    assert "--- MEMORY.md (current)" in advice.unified_diff
    assert (mem / "MEMORY.md").read_text(encoding="utf-8") == md


def test_real_skill_catalog_prefix_bytes_reduction() -> None:
    user_root = Path.home() / ".nika" / "skills"
    if not user_root.is_dir():
        import pytest

        pytest.skip("real user skills directory absent")
    docs: list[SkillDoc] = []
    for md in sorted(user_root.glob("*/SKILL.md")):
        doc = parse_skill_metadata(
            md.read_text(encoding="utf-8", errors="ignore"),
            fallback_name=md.parent.name,
            roles=("main", "coder", "doc_research"),
        )
        docs.append(doc)
    for md in sorted((REPO_ROOT / "skills").glob("*/SKILL.md")):
        docs.append(
            parse_skill_metadata(
                md.read_text(encoding="utf-8"),
                fallback_name=md.parent.name,
                core=True,
                roles=("main", "coder", "doc_research"),
                origin="builtin",
            )
        )
    legacy_lines = "\n".join(f"- {d.name}: {d.description}" for d in docs)
    legacy_bytes = len(f"Available Skills:\n{legacy_lines}".encode())
    plan = route_scene_skills(
        docs,
        SceneRequest(
            role="main",
            prompt="整理编译原理期末复习讲义并生成 HTML 课件",
            max_stable=10,
            max_recommendations=3,
        ),
    )
    routed_block = format_stable_skills_block(
        plan
    ) + format_dynamic_skills_block(plan)
    routed_bytes = len(routed_block.encode("utf-8"))
    print(
        f"\nCATALOG_REDUCTION: skills={len(docs)} legacy_bytes={legacy_bytes} "
        f"routed_bytes={routed_bytes} "
        f"reduction={(1 - routed_bytes / legacy_bytes) * 100:.1f}%"
    )
    assert len(docs) >= 50
    assert routed_bytes < legacy_bytes * 0.25


def test_v2_boilerplate_does_not_outrank_precise_short_description() -> None:
    noisy_lark = SkillDoc(
        name="lark-sheets",
        description=(
            "使用本技能处理飞书电子表格文件。支持批量导入导出数据文件，"
            "支持公式计算、单元格格式设置，帮助用户管理工作文件、生成报表并给出结果，"
            "自动化处理日常办公数据内容与统计信息。"
        ),
        roles=("main", "coder"),
    )
    teaching = SkillDoc(
        name="exam-formula-craft",
        description="整理课程复习讲义，按考点拆解公式推导步骤并配例题手算。",
        roles=("main", "coder"),
    )
    skills = [noisy_lark, teaching]
    plan = route_scene_skills(
        skills,
        SceneRequest(
            role="main", prompt="期末快到了，帮我整理课程讲义和公式手算推导"
        ),
    )
    top_names = [r.name for r in plan.recommended_skills]
    stable_names = [s.name for s in plan.stable_skills]
    assert "exam-formula-craft" in top_names + stable_names
    assert "lark-sheets" not in top_names[:1]


def test_v2_negative_control_cli_batch_rename_recommends_zero() -> None:
    skills = [
        SkillDoc(
            name="lark-sheets",
            description="使用本技能处理飞书电子表格文件，支持批量替换单元格里的内容并给出汇总。",
            roles=("main", "coder"),
        ),
        SkillDoc(
            name="lark-apps",
            description="飞书多维表格工作台，支持批量管理记录文件与团队协作流程。",
            roles=("main", "coder"),
        ),
        SkillDoc(
            name="lark-slides",
            description="在飞书里生成演示文稿，支持批量替换占位符与导入文本文件。",
            roles=("main", "coder"),
        ),
    ]
    plan = route_scene_skills(
        skills,
        SceneRequest(
            role="main",
            prompt="用 zsh 写个命令把当前目录里的 .jpeg 批量重命名成 .jpg，不要真的改其他盘",
        ),
    )
    assert plan.recommended_skills == ()


def test_v2_chinese_paraphrase_recalls_course_skill_without_triggers() -> None:
    skills = [
        SkillDoc(
            name="teach",
            description="面向考试复习讲解概念与例题，按考频整理公式和解题步骤，输出课程复习讲义。",
            roles=("main", "coder"),
        ),
        SkillDoc(
            name="lark-doc",
            description="创建与编辑飞书云文档，支持在线协作评论和目录排版。",
            roles=("main", "coder"),
        ),
        SkillDoc(
            name="frontend-design",
            description="构建高质量前端界面、交互组件与视觉排版。",
            roles=("main", "coder"),
        ),
    ]
    plan = route_scene_skills(
        skills,
        SceneRequest(
            role="main",
            prompt="下周就要考试了，帮我把这门课的重点整理成好背的复习笔记，每个公式怎么算讲透",
            workspace="/Users/user/Projects/schoolwiki",
        ),
    )
    assert plan.scene == "course"
    assert "teach" in plan.allowed_skills
    assert "teach" in {s.name for s in plan.stable_skills}


def test_v2_dispatch_readonly_inheritance_without_widening_tools(
    tmp_path: Path,
) -> None:
    md_dir = tmp_path / "frontend-design"
    md_dir.mkdir()
    (md_dir / "SKILL.md").write_text(
        "---\nname: frontend-design\ndescription: 前端界面与视觉排版规范\n---\n# UI\n",
        encoding="utf-8",
    )
    skills = [
        SkillDoc(
            name="frontend-design",
            description="前端界面与视觉排版规范",
            roles=("main",),
        ),
        SkillDoc(name="private-runbook", roles=("main",), visibility="private"),
    ]
    parent = route_scene_skills(
        skills,
        SceneRequest(
            role="main", prompt="用 frontend-design 做一个状态看板页面"
        ),
    )
    inherited = select_dispatch_skills(
        parent, target_role="coder", all_skills=skills
    )
    assert "frontend-design" in inherited
    assert "private-runbook" not in inherited

    child = route_scene_skills(
        skills,
        SceneRequest(
            role="coder",
            prompt="实现看板页面",
            inherited_skills=inherited,
        ),
    )
    assert "frontend-design" in {s.name for s in child.stable_skills}
    assert "private-runbook" not in child.allowed_skills

    coder_tools = frozenset({"bash", "read", "write", "edit"})
    reg = SkillRegistry(
        [str(md_dir / "SKILL.md")], available_tools=tuple(sorted(coder_tools))
    )
    assert {s.name for s in reg.list()} == {"frontend-design"}
    assert coder_tools == frozenset({"bash", "read", "write", "edit"})


def test_v2_draft_generation_enriches_routing_frontmatter() -> None:
    from nika.skills.skill_proposals import build_default_draft

    draft = build_default_draft(
        skill_name="lecture-review-pack",
        title="课程期末冲刺讲义整理",
        trigger="期末复习、整理课程讲义、拆解公式考点",
        do_instead="按考频排序考点并配手算例题，输出黑白极简 HTML 讲义。",
    )
    doc = parse_skill_metadata(draft, roles=("main",))
    assert doc.triggers
    assert "course" in doc.scenes
    assert doc.when_not
    assert any(o.startswith("doc_craft") for o in doc.overrides)

    plan = route_scene_skills(
        [doc],
        SceneRequest(role="main", prompt="帮我准备期末复习讲义"),
    )
    assert "lecture-review-pack" in plan.allowed_skills


def test_v3_dispatch_prioritizes_turn_recommendations_over_full_stable() -> (
    None
):
    from nika.skills.scene_routing import (
        infer_skill_scenes,
        strip_negation_clauses,
    )

    skills: list[SkillDoc] = [
        *[
            SkillDoc(
                name=f"core-{i:02d}",
                description="Core helper.",
                core=True,
                roles=("main", "coder"),
            )
            for i in range(6)
        ],
        SkillDoc(
            name="aaa-gif-tool",
            description="把录屏转成 GIF 动图与表情包。",
            triggers=("GIF 动图",),
            roles=("main", "coder"),
        ),
        SkillDoc(
            name="zzz-ui-layout",
            description="前端界面排版与视觉设计规范，适合看板与交互页面。",
            triggers=("视觉设计规范",),
            roles=("main", "coder"),
        ),
        SkillDoc(
            name="frontend-design",
            description="构建精致的前端看板与交互界面，遵循现代视觉层次与组件规范。",
            triggers=("前端看板",),
            roles=("main", "coder"),
        ),
    ]
    assert "frontend" in infer_skill_scenes(skills[-1])
    plan = route_scene_skills(
        skills,
        SceneRequest(
            role="main",
            prompt="帮我做一个前端看板与交互界面",
            max_stable=6,
        ),
    )
    assert len(plan.stable_skills) == 6
    rec_names = [r.name for r in plan.recommended_skills]
    assert rec_names and rec_names[0] == "frontend-design"
    inherited = select_dispatch_skills(
        plan, target_role="coder", all_skills=skills, limit=6
    )
    assert inherited[:2] == ("frontend-design", "zzz-ui-layout")
    assert "core-00" not in inherited[:2]

    neg_doc = SkillDoc(
        name="exam-formula-craft",
        description=(
            "Create a sprint-pack HTML handout for exam review and formula drills. "
            "Do NOT use for engineering design docs or general Wiki articles."
        ),
        roles=("main", "coder"),
    )
    assert infer_skill_scenes(neg_doc) == ("course",)
    zh_neg = SkillDoc(
        name="course-handout",
        description="整理期末复习讲义并输出 HTML，不用于制作前端交互看板或工程 Wiki",
        roles=("main", "coder"),
    )
    assert "course" in infer_skill_scenes(zh_neg)
    assert "frontend" not in infer_skill_scenes(zh_neg)
    assert "wiki" not in infer_skill_scenes(zh_neg)
    assert (
        "wiki"
        not in strip_negation_clauses(
            "Use for course notes. Do NOT use for wiki pages."
        ).lower()
    )


def test_v3_stable_scene_tier_ranks_by_relevance_not_alphabet() -> None:
    skills = [
        SkillDoc(
            name="aaa-deploy-runbook",
            description="生产环境部署发布检查清单与回滚流程。",
            roles=("main", "coder"),
        ),
        SkillDoc(
            name="zzz-frontend-ui",
            description="前端界面视觉排版、看板布局与交互组件规范。",
            roles=("main", "coder"),
        ),
    ]
    plan = route_scene_skills(
        skills,
        SceneRequest(
            role="main",
            prompt="优化前端看板的视觉排版",
            max_stable=2,
        ),
    )
    assert plan.stable_skills[0].name == "zzz-frontend-ui"


async def test_v4_coder_dispatch_registry_skips_incompatible_without_crashing(
    tmp_path: Path,
) -> None:
    from nika.contracts import (
        IngressEnvelope,
        ReplyKind,
        ReplyTarget,
        SpeakerContext,
    )
    from nika.core.tools import NikaToolRuntime
    from nika.daemon.assembly import ALL_DECLARED_TOOLS
    from nika.im.feishu import RecordedFeishuTransport
    from nika.runtime.delivery import SchedulerDeps
    from nika.runtime.scheduler import NikaScheduler
    from nika.skills.packs import load_specialist_packs
    from nika.skills.skill_admin import SkillAdmin
    from tests.support import AckModelProvider, build_ledger_store

    home = tmp_path / "home"
    specs = {
        "main-only-tool-skill": (
            "requires_tools: [message_peer]\ntriggers: [HTML 课件]\n"
        ),
        "ui-layout-guide": "requires_tools: [read]\ntriggers: [界面排版]\n",
    }
    for name, extra in specs.items():
        d = home / "skills" / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {name} workflow\n{extra}---\n# {name}\n",
            encoding="utf-8",
        )
    (home / "skills.toml").write_text(
        "".join(f'[skills.{n}]\nenabled = ["main"]\n' for n in specs),
        encoding="utf-8",
    )
    packs = load_specialist_packs(
        REPO_ROOT / "specialists", available_tools=ALL_DECLARED_TOOLS
    )
    admin = SkillAdmin(
        repo_root=REPO_ROOT,
        home_dir=home,
        packs=packs,
        runtime=NikaToolRuntime(),
    )
    storage = build_ledger_store(tmp_path / "v4.db")
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=AckModelProvider(),
            runtime=NikaToolRuntime(),
            packs=admin._packs,
            feishu_transport=RecordedFeishuTransport(),
            skill_admin=admin,
            skill_routing=SkillRoutingConfig(enabled=True),
        )
    )
    try:
        docs = admin.skill_docs()
        plan = route_scene_skills(
            docs,
            SceneRequest(role="main", prompt="做 HTML 课件并优化界面排版"),
        )
        inherited = select_dispatch_skills(
            plan, target_role="coder", all_skills=docs
        )
        assert "ui-layout-guide" in inherited
        assert "wiki" not in inherited
        assert "feishu_doc" not in inherited
        assert "team_ops" not in inherited

        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_v4",
                "web",
                "web:v4",
                "优化界面排版",
                ReplyTarget(ReplyKind.WEB_ONLY),
                speaker=SpeakerContext(actor_id="owner", is_owner=True),
            )
        )
        dummy_task = dec.task
        assert dummy_task is not None
        sched._card_scene_skills[("web:v4", "main")] = inherited
        main_pack = next(
            p for p in admin._packs.values() if str(p.specialist) == "main"
        )
        coder_pack = next(
            p for p in admin._packs.values() if str(p.specialist) == "coder"
        )
        scoped, _cfg = sched._assemble_runtime_and_config(dummy_task, main_pack)
        assert scoped is not None
        reg = sched._skill_registry_for_task(dummy_task, coder_pack)
        assert reg is not None
        names = {s.name for s in reg.list()}
        assert "ui-layout-guide" in names
        assert "main-only-tool-skill" not in names
        assert "wiki" not in names
        assert "message_peer" not in coder_pack.tools
        assert "wiki" not in coder_pack.tools
    finally:
        await sched.close()
        await storage.close()


def test_v4_disabled_and_unenabled_skills_never_leak(tmp_path: Path) -> None:
    from nika.core.tools import NikaToolRuntime
    from nika.daemon.assembly import ALL_DECLARED_TOOLS
    from nika.skills.packs import load_specialist_packs
    from nika.skills.skill_admin import SkillAdmin

    home = tmp_path / "home"
    for name in (
        "never-enabled",
        "globally-disabled",
        "coder-disabled",
        "main-workflow",
    ):
        d = home / "skills" / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {name} 复习讲义工作流\n"
            f"triggers: [复习讲义]\nscenes: [course]\n---\n# {name}\n",
            encoding="utf-8",
        )
    (home / "skills.toml").write_text(
        '[skills.globally-disabled]\nenabled = ["main"]\ndisabled = ["main"]\n'
        '[skills.coder-disabled]\nenabled = ["main", "coder"]\ndisabled = ["coder"]\n'
        '[skills.main-workflow]\nenabled = ["main"]\n',
        encoding="utf-8",
    )
    packs = load_specialist_packs(
        REPO_ROOT / "specialists", available_tools=ALL_DECLARED_TOOLS
    )
    admin = SkillAdmin(
        repo_root=REPO_ROOT,
        home_dir=home,
        packs=packs,
        runtime=NikaToolRuntime(),
    )
    docs = admin.skill_docs()
    by_name = {d.name: d for d in docs}
    assert by_name["never-enabled"].roles == ()
    assert by_name["globally-disabled"].roles == ()
    assert "coder" in by_name["coder-disabled"].disabled_roles

    main_plan = route_scene_skills(
        docs, SceneRequest(role="main", prompt="整理复习讲义")
    )
    assert "main-workflow" in main_plan.allowed_skills
    assert "coder-disabled" in main_plan.allowed_skills
    assert "never-enabled" not in main_plan.allowed_skills
    assert "globally-disabled" not in main_plan.allowed_skills

    inherited = select_dispatch_skills(
        main_plan, target_role="coder", all_skills=docs
    )
    assert "main-workflow" in inherited
    assert "coder-disabled" not in inherited
    assert "never-enabled" not in inherited
    assert "globally-disabled" not in inherited

    coder_plan = route_scene_skills(
        docs,
        SceneRequest(
            role="coder",
            prompt="整理复习讲义",
            inherited_skills=(
                "never-enabled",
                "globally-disabled",
                "coder-disabled",
                "main-workflow",
            ),
        ),
    )
    assert coder_plan.allowed_skills == ("main-workflow",)

    paths = admin.skill_paths(
        [
            "never-enabled",
            "globally-disabled",
            "coder-disabled",
            "main-workflow",
        ],
        role="coder",
    )
    assert len(paths) == 1 and paths[0].endswith("main-workflow/SKILL.md")
