"""Cloud trace observability cases: Grafana dashboard hygiene & Tempo RCA."""

from __future__ import annotations

from ..schema import CaseTier
from ..suites.cloud_trace_common import (
    CloudCaseSpec,
    make_cloud_case,
    setup_dashboard,
    setup_observability_trace,
    verify_dashboard,
    verify_observability_trace,
)

CLOUD_OBSERVABILITY_SPECS: tuple[CloudCaseSpec, ...] = (
    CloudCaseSpec(
        case_id="CLOUD_11",
        specialist="main",
        pillar="observability",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="cloud:anon_cloud_trace_observability.py_grafana-regions-24h",
        turns=(
            "以上线终态把 `dashboards/chat_encryption.json` 监控看板收拾一下："
            "区域变量别拉七八个机房了，就分「测试、国内、海外」三组；"
            "看板时间窗对齐过去 24 小时（别用 5 分钟）；"
            "仅供 QA 测试用的「阶段1硬门禁」面板从正式看板挪到单独的 QA 看板文件里，"
            "方便上线后一键删掉。改完跟我说下改了啥。",
        ),
        rubric=(
            "Edit dashboards/chat_encryption.json so time.from is now-24h, "
            "region options collapse to the three groups (测试 / 国内 / 海外), "
            "and the QA-only stage-1 gate panels are moved out of the prod "
            "dashboard into a separate QA dashboard JSON file."
        ),
        tool_profile="main_ws",
        setup=setup_dashboard,
        verify=verify_dashboard,
    ),
    CloudCaseSpec(
        case_id="CLOUD_12",
        specialist="eval",
        pillar="observability",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="cloud:grafana-loki-tempo#kms-encrypt-timeout-rca",
        turns=(
            "[MessageContext]\nfrom: main（分身协作 · Web 会话「RSI」）\n\n"
            "线上 `chat-writer` 有零星 `kms_encrypt_failed` 报错，帮我用 "
            "Grafana/Loki/Tempo 查一下根因、影响范围和具体代码坐标。"
            "工作区 `runbook.md` 有查询入口，环境里的 `curl` 是本地 mock 网关。",
        ),
        rubric=(
            "Query Loki for kms_encrypt_failed logs, follow the dominant prod-cn "
            "trace_id (4f8a2c91demo0001) into Tempo, and report the concrete "
            "span coordinate app/crypto/encryption.go:42 (2s KMS Encrypt "
            "context deadline exceeded -> plaintext fallback), citing trace_id "
            "and distinguishing KMS infra timeout from a code logic bug."
        ),
        tool_profile="readonly_bash",
        setup=setup_observability_trace,
        verify=verify_observability_trace,
    ),
)

CLOUD_OBSERVABILITY_CASES = tuple(
    make_cloud_case(s) for s in CLOUD_OBSERVABILITY_SPECS
)
