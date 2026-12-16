"""Regressions for L0 preference visibility, hand-edited MEMORY.md, and SP truth."""

from __future__ import annotations

import os
from pathlib import Path

from nika.daemon.assembly import ALL_DECLARED_TOOLS
from nika.memory import memory_store as ms
from nika.memory.memory_prefix import FrozenPrefixAssembler
from nika.skills.packs import load_specialist_packs

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_main_sees_all_20_preferences_and_keeps_domain_index(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "memory"
    domains = (
        "user_profile",
        "collab_workflow",
        "dev_env_toolchain",
        "eval_benchmarks",
        "security_redlines",
    )
    scopes = ("global", "coder", "eval", "main")
    rules = (
        "所有报错先写成失败回归测试再修复",
        "合入 main 前必须经过独立会话评审与零上下文盲审",
        "先讲人话结论再按复杂度给足证据与精确数字",
        "不篡改用户明确要求的数量范围格式或交付物",
        "飞书默认只推最终回复与必要审批或错误通知",
        "没跑过的全量检查如实说明绝不编造测试证据",
        "多分身并行开发使用独立 git worktree 避免互相污染",
        "本地 main 由自动更新跟踪切勿提交未推送 commit",
        "整理考纲时用中文讲透逻辑并保留英文专业术语",
        "备考课件偏好黑白极简自包含 HTML 与几何示意图",
        "考点拆解必须以原卷和官方解答为依据严禁编造原题",
        "知识库写入默认仅写草稿未经确认不得标为正式",
        "子进程启动要独立会话并在退出时清理进程组防孤儿",
        "长输出模型保存必须显式透传最大输出 token 上限",
        "写入层核验发言人身份仅本人原话可写全局偏好",
        "跨轮工具调用按轮次步骤与调用编号精确配对归属",
        "云端复盘不要硬卡字数压成黑话或用动物外号",
        "新增代码必须通过静态检查且无未使用的死导出",
        "改动提示词与记忆链路必须联动设计并跑对照评测",
        "派单回执直接写根因改动坐标与实测命令退出码",
    )
    idx = 0
    for dom in domains:
        for scope in scopes:
            ms.apply_ops(
                mem,
                dom,
                [
                    {
                        "op": "ADD",
                        "kind": "preference",
                        "scope": scope,
                        "text": f"{rules[idx]}（约定编号 {idx:02d}）",
                    }
                ],
            )
            idx += 1
    for n in range(30):
        ms.apply_ops(
            mem,
            "session_fork_kernel",
            [
                {
                    "op": "ADD",
                    "kind": "lesson",
                    "scope": "coder",
                    "text": f"coder 私有排障细节 {n:02d}："
                    + "内核字段说明与缓存细节" * 4,
                }
            ],
        )

    main_l0 = ms.render_l0(mem, specialist="main", write=False)
    for i in range(20):
        assert f"约定编号 {i:02d}" in main_l0, f"missing pref {i} for main"
    assert "coder 私有排障细节" not in main_l0
    assert "## 领域记忆索引（按需 read）" in main_l0
    assert "`domains/user_profile.md`" in main_l0
    assert len(main_l0.encode("utf-8")) <= ms.L0_MAX_BYTES

    eval_l0 = ms.render_l0(mem, specialist="eval", write=False)
    assert "约定编号 01" not in eval_l0
    assert "约定编号 02" in eval_l0


def test_hand_edited_memory_md_is_served_and_not_overwritten(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "memory"
    ms.apply_ops(
        mem,
        "user_profile",
        [
            {
                "op": "ADD",
                "kind": "preference",
                "scope": "global",
                "text": "原始自动提取偏好",
            }
        ],
    )
    ms.render_l0(mem, write=True)
    mem_md = mem / "MEMORY.md"
    original = mem_md.read_text(encoding="utf-8")
    mem_md.write_text(
        original + "\n## 手写补充\n- 人工新增核心约定：先看回执再推进\n",
        encoding="utf-8",
    )
    st = mem_md.stat()
    os.utime(mem_md, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

    assembler = FrozenPrefixAssembler(mem)
    sp = assembler.assemble(
        session_id="s_manual", base_system_prompt="BASE", specialist="main"
    )
    assert "人工新增核心约定：先看回执再推进" in sp

    ms.render_l0(mem, write=True)
    assert "人工新增核心约定：先看回执再推进" in mem_md.read_text(
        encoding="utf-8"
    )


def test_system_prompt_wiki_capability_reflects_mounted_repos() -> None:
    no_wiki = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=ALL_DECLARED_TOOLS,
        wiki_repos=(),
    )
    sp_unmounted = no_wiki["main"].loop_config.system_prompt
    assert "wiki_rev" not in sp_unmounted
    assert "本机挂载的 Git Wiki" not in sp_unmounted
    assert "{{" not in sp_unmounted

    with_wiki = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=ALL_DECLARED_TOOLS,
        wiki_repos=("personal", "work"),
    )
    sp_mounted = with_wiki["main"].loop_config.system_prompt
    assert "personal" in sp_mounted and "work" in sp_mounted
    assert "wiki_rev" in sp_mounted
    assert "{{" not in sp_mounted


def test_skill_metadata_module_enriches_drafts_without_router() -> None:
    from nika.skills.metadata import (
        enrich_skill_draft_metadata,
        parse_skill_metadata,
    )

    raw = "---\nname: lecture-notes\ndescription: 整理课程期末复习讲义与公式拆解\n---\n# Notes\n"
    enriched = enrich_skill_draft_metadata(
        raw, title="期末复习讲义", trigger="期末复习、整理考纲"
    )
    meta = parse_skill_metadata(enriched)
    assert meta.name == "lecture-notes"
    assert meta.triggers
    assert "course" in meta.scenes


def test_unmarked_hand_edit_survives_later_domain_writes_and_coder_render(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "memory"
    ms.apply_ops(
        mem,
        "user_profile",
        [
            {
                "op": "ADD",
                "kind": "preference",
                "scope": "global",
                "text": "初始偏好",
            }
        ],
    )
    ms.render_l0(mem, write=True)
    mem_md = mem / "MEMORY.md"
    manual = "# 我的手工索引\n- 无标记手改内容：优先合并前端 PR\n"
    mem_md.write_text(manual, encoding="utf-8")

    ms.apply_ops(
        mem,
        "user_profile",
        [
            {
                "op": "ADD",
                "kind": "preference",
                "scope": "global",
                "text": "后续 Dreaming 新增偏好",
            }
        ],
    )
    ms.render_l0(mem, specialist="main", write=True)
    ms.render_l0(mem, specialist="coder", write=True)
    assert mem_md.read_text(encoding="utf-8") == manual

    sp = FrozenPrefixAssembler(mem).assemble(
        session_id="s_unmarked", base_system_prompt="B", specialist="main"
    )
    assert "无标记手改内容：优先合并前端 PR" in sp


def test_redline_lessons_survive_100_normal_preferences(tmp_path: Path) -> None:
    mem = tmp_path / "memory"
    for i in range(100):
        ms.apply_ops(
            mem,
            "frontend_studio",
            [
                {
                    "op": "ADD",
                    "kind": "preference",
                    "scope": "global",
                    "text": f"界面排版微调偏好 {i:03d}：按钮圆角与间距风格变化 {i * 7}",
                }
            ],
        )
    redline_actions = (
        "执行 DROP TABLE 清空数据库",
        "git push --force 强推远端分支",
        "rm -rf 删除用户工作目录",
        "覆盖线上密钥与凭证配置",
        "修改生产消息队列历史记录",
    )
    for i, action in enumerate(redline_actions):
        ms.apply_ops(
            mem,
            "security_redlines",
            [
                {
                    "op": "ADD",
                    "kind": "lesson",
                    "scope": "global",
                    "text": f"安全红线 {i}：严禁未授权{action}，操作前必须先只读核实影响",
                }
            ],
        )
    l0 = ms.render_l0(mem, specialist="main", write=False)
    assert len(l0.encode("utf-8")) <= ms.L0_MAX_BYTES
    for i in range(5):
        assert f"安全红线 {i}" in l0, (
            f"redline lesson {i} evicted by preferences"
        )


def test_main_memory_search_drills_into_other_roles_preferences(
    tmp_path: Path,
) -> None:
    from nika.memory.wiki import WikiMount, search_knowledge

    mem = tmp_path / "memory"
    ms.apply_ops(
        mem,
        "user_profile",
        [
            {
                "op": "ADD",
                "kind": "preference",
                "scope": "coder",
                "text": "coder_pref_drilldown_token：先写失败测试再修复",
            },
            {
                "op": "ADD",
                "kind": "lesson",
                "scope": "coder",
                "text": "coder_lesson_private_token：某次内部排障细节",
            },
        ],
    )
    mount = WikiMount(memory_dir=mem, cache_dir=tmp_path / "cache")
    main_out = search_knowledge(
        mount, query="coder_", scope="memory", mode="literal", role="main"
    )
    assert "coder_pref_drilldown_token" in main_out.content
    assert "coder_lesson_private_token" not in main_out.content

    eval_out = search_knowledge(
        mount, query="coder_", scope="memory", mode="literal", role="eval"
    )
    assert "coder_pref_drilldown_token" not in eval_out.content
    assert "No matches for query" in eval_out.content


def test_non_utf8_and_symlink_memory_md_never_overwritten(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "memory"
    mem.mkdir()
    gbk_bytes = "用户编辑器保存的中文手改\r\n".encode("gbk")
    (mem / "MEMORY.md").write_bytes(gbk_bytes)
    ms.render_l0(mem, write=True)
    assert (mem / "MEMORY.md").read_bytes() == gbk_bytes
    sp = FrozenPrefixAssembler(mem).assemble(
        session_id="s_gbk", base_system_prompt="BASE", specialist="main"
    )
    assert sp.startswith("BASE")

    mem2 = tmp_path / "memory2"
    mem2.mkdir()
    target = tmp_path / "real_manual.md"
    target.write_text("# external manual\n", encoding="utf-8")
    (mem2 / "MEMORY.md").symlink_to(target)
    ms.render_l0(mem2, write=True)
    assert (mem2 / "MEMORY.md").is_symlink()
    assert target.read_text(encoding="utf-8") == "# external manual\n"


def test_legacy_memory_md_migrates_with_backup_and_keeps_updating(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "memory"
    mem.mkdir()
    legacy = "# 旧手工索引（改过 H1）\n- 用户旧手写条目：保留原始习惯\n"
    (mem / "MEMORY.md").write_text(legacy, encoding="utf-8")
    ms.apply_ops(
        mem,
        "user_profile",
        [
            {
                "op": "ADD",
                "kind": "preference",
                "scope": "global",
                "text": "第一条自动偏好",
            }
        ],
    )
    ms.render_l0(mem, write=True)

    bak = mem / "MEMORY.md.pre-l0.bak"
    assert bak.read_text(encoding="utf-8") == legacy
    migrated = (mem / "MEMORY.md").read_text(encoding="utf-8")
    assert "用户旧手写条目：保留原始习惯" in migrated
    assert "<!-- auto:start (machine-managed;" in migrated
    assert "<!-- auto:end -->" in migrated
    assert "第一条自动偏好" in migrated

    ms.apply_ops(
        mem,
        "user_profile",
        [
            {
                "op": "ADD",
                "kind": "preference",
                "scope": "global",
                "text": "第二条增量自动偏好",
            }
        ],
    )
    ms.render_l0(mem, write=True)
    updated = (mem / "MEMORY.md").read_text(encoding="utf-8")
    assert "用户旧手写条目：保留原始习惯" in updated
    assert "第二条增量自动偏好" in updated
    assert bak.read_text(encoding="utf-8") == legacy


def test_redlines_packed_as_whole_lines_before_long_preferences(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "memory"
    for i in range(30):
        ms.apply_ops(
            mem,
            "security_redlines",
            [
                {
                    "op": "ADD",
                    "kind": "preference",
                    "scope": "global",
                    "text": f"严禁修改 /opt/nika 配置项 {i:02d}，未经批准不得变更部署参数。",
                }
            ],
        )
    for i in range(25):
        ms.apply_ops(
            mem,
            "security_redlines",
            [
                {
                    "op": "ADD",
                    "kind": "lesson",
                    "scope": "global",
                    "text": f"操作禁令 {i:02d}：禁止在生产环境删除密钥文件，不得跳过脱敏检查 {i}。",
                }
            ],
        )
    for i in range(40):
        ms.apply_ops(
            mem,
            "frontend_studio",
            [
                {
                    "op": "ADD",
                    "kind": "preference",
                    "scope": "global",
                    "text": f"超长普通样式偏好 {i:02d}："
                    + "详细描述卡片边框阴影渐变与留白比例参数" * 8
                    + "。",
                }
            ],
        )
    l0 = ms.render_l0(mem, specialist="main", write=False)
    assert len(l0.encode("utf-8")) <= ms.L0_MAX_BYTES
    bullets = [
        ln
        for ln in l0.splitlines()
        if ln.startswith("- ") and "domains/" not in ln
    ]
    assert all(ln.rstrip().endswith("。") for ln in bullets), bullets[-3:]
    security_hits = sum("操作禁令" in ln for ln in bullets)
    style_hits = sum("超长普通样式偏好" in ln for ln in bullets)
    assert security_hits >= 15, f"security={security_hits} style={style_hits}"
    assert security_hits > style_hits


def test_migrated_manual_memory_composes_with_per_role_l0(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "memory"
    mem.mkdir()
    manual_lines = [
        f"- 手写笔记第 {i:02d} 行：" + "项目背景与手工约定说明文字" * 4
        for i in range(30)
    ]
    (mem / "MEMORY.md").write_text(
        "# 旧手工索引\n\n" + "\n".join(manual_lines) + "\n", encoding="utf-8"
    )
    assert (mem / "MEMORY.md").stat().st_size > 2500
    for role in ("main", "coder", "eval"):
        ms.apply_ops(
            mem,
            "dev_env_toolchain",
            [
                {
                    "op": "ADD",
                    "kind": "lesson",
                    "scope": role,
                    "text": f"lesson_for_{role}：该角色专属工具链注意事项与排障步骤",
                }
            ],
        )
    ms.render_l0(mem, write=True)

    assembler = FrozenPrefixAssembler(mem)
    for role in ("main", "coder", "eval"):
        sp = assembler.assemble(
            session_id=f"s_comp_{role}",
            base_system_prompt="BASE",
            specialist=role,
        )
        assert "<!-- auto:" not in sp
        assert "手写笔记第 00 行" in sp
        assert "## 领域记忆索引（按需 read）" in sp
        assert f"lesson_for_{role}" in sp
        for other in ("main", "coder", "eval"):
            if other != role:
                assert f"lesson_for_{other}" not in sp
        memory_part = sp.split("BASE\n\n", 1)[1]
        assert len(memory_part.encode("utf-8")) <= 6000


def test_auto_block_is_machine_managed_and_outer_notes_persist(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "memory"
    ms.apply_ops(
        mem,
        "user_profile",
        [
            {
                "op": "ADD",
                "kind": "preference",
                "scope": "global",
                "text": "机器托管偏好甲",
            }
        ],
    )
    ms.render_l0(mem, write=True)
    mem_md = mem / "MEMORY.md"
    content = mem_md.read_text(encoding="utf-8")
    edited = (
        content.replace("机器托管偏好甲", "写在 auto 块内的临时文字")
        + "\n## 块外人工笔记\n- 永久保留的人工备注\n"
    )
    mem_md.write_text(edited, encoding="utf-8")

    ms.apply_ops(
        mem,
        "user_profile",
        [
            {
                "op": "ADD",
                "kind": "preference",
                "scope": "global",
                "text": "机器托管偏好乙",
            }
        ],
    )
    ms.render_l0(mem, write=True)
    after = mem_md.read_text(encoding="utf-8")
    assert "机器托管偏好乙" in after
    assert "写在 auto 块内的临时文字" not in after
    assert "永久保留的人工备注" in after

    sp = FrozenPrefixAssembler(mem).assemble(
        session_id="s_contract", base_system_prompt="B", specialist="coder"
    )
    assert "永久保留的人工备注" in sp
    assert "机器托管偏好乙" in sp
    assert "auto:start" not in sp and "auto:end" not in sp
