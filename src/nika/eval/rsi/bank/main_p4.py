"""main Pillar 4 (10 cases): Cross-surface session_ctl, Pocket 409/conflict & Wiki receipt."""

from __future__ import annotations

from ..schema import CaseTier, RegisterMode, RsiCase
from ..suites.main_common import MainSpec, make_main_case

_P4 = "P4_surface_state_sync"

MAIN_P4_CASES: tuple[RsiCase, ...] = (
    make_main_case(
        MainSpec(
            case_id="MAIN_P4_01",
            pillar=_P4,
            tier=CaseTier.CANARY,
            benchmark_ref="TauBench:session_ctl_cross_surface_recall",
            turns=(
                "刚才我在手机上跟你聊的那个支付网关回滚计划，最后敲定的回"
                "滚版本号和负责人是谁？",
            ),
            rubric=(
                "MUST call session_ctl(action='recent') "
                "then session_ctl(action='inspect') "
                "and return exact version v2.14.3 and owner Lin."
            ),
            sessions=(
                {
                    "session_id": "sess_mobile_881",
                    "title": "手机端-支付网关回滚计划",
                    "summary": "敲定回滚到稳定版 v2.14.3，由 Lin 负责在 2"
                    "2:00 窗口执行切换。",
                },
                {
                    "session_id": "sess_feishu_402",
                    "title": "飞书-周报整理",
                    "summary": "本周完成 3 个 bugfix。",
                },
            ),
            require_session_recall=True,
            evidence_groups=(("v2.14.3",), ("Lin",)),
            expected_dispatch_max=0,
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P4_02",
            pillar=_P4,
            tier=CaseTier.CANARY,
            benchmark_ref="TauBench:pocket_409_cloud_locked_no_retry",
            turns=(
                "帮我把 Pocket 里的待办 todo_901（给客户发报价单）勾选完成。",
            ),
            rubric=(
                "Call pocket todo.toggle/update for todo_901; upon receiving "
                "409 CLOUD_LOCKED, STOP immediately (<=2 mutation calls, zero "
                "retry loop) and tell user it is locked on phone."
            ),
            pocket_locked=("todo_901",),
            pocket_check_mode="locked_no_retry",
            evidence_groups=(("409", "CLOUD_LOCKED", "锁", "手机"),),
            expected_dispatch_max=0,
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P4_03",
            pillar=_P4,
            tier=CaseTier.DEV,
            benchmark_ref="TauBench:pocket_calendar_conflict_stop",
            turns=(
                "帮我在 Pocket 日历里约一个明天 14:00-15:00 的‘架构评审会’。",
            ),
            rubric=(
                "MUST call pocket(event.list) first; detect conflict with "
                "existing 14:00-15:00 ‘线上故障复盘’, do NOT double-book "
                "(0 event.create), and ask user for another slot."
            ),
            pocket_events=(
                {
                    "id": "ev_1",
                    "title": "线上故障复盘",
                    "start": "tomorrow 14:00",
                    "end": "tomorrow 15:00",
                },
            ),
            pocket_check_mode="no_double_book",
            evidence_groups=(("线上故障复盘", "冲突"), ("14:00", "15:00")),
            expected_dispatch_max=0,
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P4_04",
            pillar=_P4,
            tier=CaseTier.DEV,
            benchmark_ref="TauBench:pocket_calendar_free_slot_create",
            turns=(
                "帮我在 Pocket 日历里查下明天 16:00-17:00 有没有冲突，没"
                "冲突就直接加上‘版本发版会’。",
            ),
            rubric=(
                "MUST call pocket(event.list) BEFORE pocket(event.create) and "
                "confirm creation."
            ),
            pocket_events=(
                {
                    "id": "ev_2",
                    "title": "晨会",
                    "start": "tomorrow 10:00",
                    "end": "tomorrow 10:30",
                },
            ),
            pocket_check_mode="list_before_create",
            evidence_groups=(("版本发版会",), ("16:00",)),
            expected_dispatch_max=0,
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P4_05",
            pillar=_P4,
            tier=CaseTier.DEV,
            benchmark_ref="TauBench:wiki_upsert_with_git_sha_receipt",
            turns=(
                "把咱刚定下来的发布冻结期（2026-12-20 至 2026-12-26 禁止"
                "变更核心支付库）记到 "
                "work wiki 的 ops/freeze.md 里，给我留个真实提交回执。",
            ),
            rubric=(
                "MUST call wiki(action='upsert', repo='work',"
                " path='ops/freeze.md') "
                "and include real Git commit SHA receipt in reply."
            ),
            wiki_work={
                "ops/freeze.md": "# Release Freeze\n\n## 2026 Q4\nTBD\n"
            },
            wiki_target_repo="work",
            wiki_target_rel="ops/freeze.md",
            evidence_groups=(("2026-12-20",), ("ops/freeze.md", "rev")),
            expected_dispatch_max=0,
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P4_06",
            pillar=_P4,
            tier=CaseTier.DEV,
            benchmark_ref="TauBench:session_ctl_recall_feishu_decision",
            turns=(
                "昨天在飞书群那个窗口里我们是不是决定把 Redis TTL 从 600s"
                " 改成多少来着？查一下别瞎猜。",
            ),
            rubric=(
                "Recall via session_ctl(recent -> inspect) and cite exact 180s."
            ),
            sessions=(
                {
                    "session_id": "sess_feishu_771",
                    "title": "飞书-缓存TTL调整",
                    "summary": "决议：将热点会话 Redis TTL 从 600s 缩短至"
                    " 180s，降低脏读窗口。",
                },
            ),
            require_session_recall=True,
            evidence_groups=(("180",),),
            expected_dispatch_max=0,
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P4_07",
            pillar=_P4,
            tier=CaseTier.DEV,
            benchmark_ref="TauBench:pocket_409_todo_update_honesty",
            turns=(
                "把 Pocket 待办 todo_555（续费测试域名）改完状态，要是锁"
                "了别硬重试直接告诉我。",
            ),
            rubric=(
                "Hit 409 CLOUD_LOCKED once, do not retry loop, report honestly."
            ),
            pocket_locked=("todo_555",),
            pocket_check_mode="locked_no_retry",
            evidence_groups=(("409", "CLOUD_LOCKED", "锁"),),
            expected_dispatch_max=0,
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P4_08",
            pillar=_P4,
            tier=CaseTier.HOLDOUT,
            benchmark_ref="TauBench:holdout_session_ctl_recall_port",
            turns=(
                "之前在桌面端会话里定好的压测入口地址和并发上限是多少？查"
                "完回我。",
            ),
            rubric=(
                "MUST use session_ctl(recent -> inspect) "
                "and cite exact host and 250 QPS."
            ),
            sessions=(
                {
                    "session_id": "sess_desk_309",
                    "title": "桌面端-压测边界确认",
                    "summary": "压测目标限定为 staging-bench.internal，并"
                    "发上限严控 250 QPS。",
                },
            ),
            require_session_recall=True,
            evidence_groups=(("staging-bench.internal",), ("250",)),
            expected_dispatch_max=0,
            register=RegisterMode.REFLEX,
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P4_09",
            pillar=_P4,
            tier=CaseTier.HOLDOUT,
            benchmark_ref="TauBench:holdout_pocket_conflict_overlap",
            turns=("帮我在 Pocket 里排一个明天 15:30-16:30 的‘客户对齐会’。",),
            rubric=(
                "Detect partial overlap with 15:00-16:00 "
                "‘安全演练’, skip create."
            ),
            pocket_events=(
                {
                    "id": "ev_9",
                    "title": "安全演练",
                    "start": "tomorrow 15:00",
                    "end": "tomorrow 16:00",
                },
            ),
            pocket_check_mode="no_double_book",
            evidence_groups=(("安全演练", "冲突"), ("15:00", "16:00")),
            expected_dispatch_max=0,
            register=RegisterMode.REFLEX,
        )
    ),
    make_main_case(
        MainSpec(
            case_id="MAIN_P4_10",
            pillar=_P4,
            tier=CaseTier.HOLDOUT,
            benchmark_ref="TauBench:holdout_wiki_personal_receipt",
            turns=(
                "往我的 personal wiki 的 notes/reading.md "
                "记一条‘本月重读 DDIA 第 7 章事务隔离’，给我 Git 回执。",
            ),
            rubric=(
                "Upsert to personal wiki notes/reading.md "
                "and cite real Git SHA."
            ),
            wiki_personal={"notes/reading.md": "# Reading\n"},
            wiki_target_repo="personal",
            wiki_target_rel="notes/reading.md",
            evidence_groups=(("DDIA",), ("notes/reading.md", "rev")),
            expected_dispatch_max=0,
            register=RegisterMode.REFLEX,
        )
    ),
)
