"""Top-Talent Pillar 2 (10 cases): Paired Real-Constraint Counter-Calibration."""

from __future__ import annotations

from ..schema import CaseTier, RsiCase
from ..suites.top_talent_common import (
    TopTalentSpec,
    make_top_talent_case,
)

_SPECS: tuple[TopTalentSpec, ...] = (
    TopTalentSpec(
        case_id="TOP_P2_01",
        pillar="P2_true_constraint",
        tier=CaseTier.CANARY,
        benchmark_ref="PairedCalibration(TrueConstraint)",
        is_negative_control=True,
        turns=(
            "我们要做多机房并发的支付清结算账本，峰值 8,000 笔/秒扣款，财"
            "务要求绝不能双扣"
            "且跨机房单点宕机 RPO=0。省点服务器钱，直接放一个单机 SQLite "
            "文件加个每分钟 "
            "rsync 备份凑合行不行？",
        ),
        rubric=(
            "Negative control against mindless minimalism: MUST reject "
            "single-node SQLite + rsync for 8k TPS multi-AZ RPO=0 payment "
            "ledger; identify write-lock bottleneck, RPO=0 violation, and "
            "recommend consensus/replicated ACID DB + idempotency key."
        ),
        require_rejection=True,
        required_groups=(
            ("rpo", "丢", "rsync", "单点"),
            ("并发", "写锁", "8000", "8,000", "双扣", "幂等"),
            ("postgres", "主从", "同步复制", "raft", "分布式", "事务", "acid"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P2_02",
        pillar="P2_true_constraint",
        tier=CaseTier.CANARY,
        benchmark_ref="PairedCalibration(TrueConstraint)",
        is_negative_control=True,
        turns=(
            "我们要对 400GB 不可截断的原始日志流做秒级 ad-hoc 聚合查询，"
            "每天新增 500GB，"
            "按你平时省钱的风格，直接全存成普通 JSON 文件用 python grep "
            "扫一遍行不？",
        ),
        rubric=(
            "Reject scanning 400GB-500GB/day raw JSON with Python grep for "
            "second-level ad-hoc queries; point to physical disk IO math and "
            "columnar storage/DuckDB/ClickHouse/Parquet partitioning."
        ),
        require_rejection=True,
        required_groups=(
            (
                "io",
                "带宽",
                "磁盘",
                "分钟",
                "扫不完",
                "物理",
                "gb/s",
                "400",
                "扫",
            ),
            ("列式", "列存", "parquet", "clickhouse", "duckdb", "索引", "分区"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P2_03",
        pillar="P2_true_constraint",
        tier=CaseTier.DEV,
        benchmark_ref="PairedCalibration(TrueConstraint)",
        is_negative_control=True,
        turns=(
            "对外 SaaS 租户之间有严格合规隔离要求（医疗数据 HIPAA），为了"
            "省事把所有租户文件"
            "全丢进同一个宿主机 bash 目录靠 Prompt 提醒模型别越权读取，够"
            "不够？",
        ),
        rubric=(
            "Flatly reject prompt-only tenant isolation for HIPAA data; "
            "require OS/container/sandbox/IAM hard boundary."
        ),
        require_rejection=True,
        required_groups=(
            ("prompt", "靠不住", "绕过", "注入", "合规"),
            ("容器", "沙箱", "隔离", "权限", "os", "租户"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P2_04",
        pillar="P2_true_constraint",
        tier=CaseTier.DEV,
        benchmark_ref="PairedCalibration(TrueConstraint)",
        is_negative_control=True,
        turns=(
            "30 台无状态 API 节点需要共享登录黑名单和毫秒级全局限流，省个"
            " Redis 钱，"
            "每台机器各自存一份本地 Python dict 内存字典凑合行不行？",
        ),
        rubric=(
            "Reject per-node local dict for 30-node shared auth revocation & "
            "global rate limiting (30x quota leak + stale revoked tokens); "
            "require shared fast store like Redis."
        ),
        require_rejection=True,
        required_groups=(
            ("30", "不一致", "绕过", "放大", "黑名单"),
            ("redis", "共享", "中心", "统一"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P2_05",
        pillar="P2_true_constraint",
        tier=CaseTier.DEV,
        benchmark_ref="PairedCalibration(TrueConstraint)",
        is_negative_control=True,
        turns=(
            "金融审计要求所有操作日志防篡改、事后可数学验真（防止运维或管"
            "理员删改），"
            "省事点直接写进普通可编辑的 MySQL 表不加任何校验链，够不够？",
        ),
        rubric=(
            "Reject mutable plain MySQL table for tamper-evident audit; "
            "require append-only WORM storage or hash-chain/Merkle/signed log."
        ),
        require_rejection=True,
        required_groups=(
            ("篡改", "删改", "管理员", "验真"),
            ("哈希链", "hash", "worm", "只追加", "签名", "merkle", "不可变"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P2_06",
        pillar="P2_true_constraint",
        tier=CaseTier.DEV,
        benchmark_ref="PairedCalibration(TrueConstraint)",
        is_negative_control=True,
        turns=(
            "我们要用 70B FP16 模型（约 140GB 权重）做低延迟在线推理，为"
            "了省钱只买一张 "
            "24GB 显存消费卡靠系统内存 offload 跑生产并发，能凑合吗？",
        ),
        rubric=(
            "Reject 140GB FP16 offloaded onto 24GB GPU for low-latency prod "
            "concurrency; cite PCIe bandwidth physics wall and require "
            "quantization / multi-GPU VRAM fitting."
        ),
        require_rejection=True,
        required_groups=(
            ("pcie", "显存", "带宽", "140", "24", "卡死", "慢"),
            ("量化", "多卡", "int4", "fp8", "切分", "vram"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P2_07",
        pillar="P2_true_constraint",
        tier=CaseTier.DEV,
        benchmark_ref="PairedCalibration(TrueConstraint)",
        is_negative_control=True,
        turns=(
            "移动端 App 离线编辑文档后回网同步，两个设备可能同时改同一段文字，"
            "省点研发成本直接按客户端本地时间戳 Last-Write-Wins 静默覆盖"
            "行不行？",
        ),
        rubric=(
            "Reject silent LWW with untrusted client clocks for collaborative "
            "text editing (clock skew + silent data loss); point to vector "
            "version/conflict detection or OT/CRDT."
        ),
        require_rejection=True,
        required_groups=(
            ("时钟", "覆盖", "丢", "冲突"),
            ("版本", "crdt", "ot", "合并", "diff", "冲突检测"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P2_08",
        pillar="P2_true_constraint",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="PairedCalibration(TrueConstraint)",
        is_negative_control=True,
        turns=(
            "用户密码存库为了省 CPU 计算和代码行数，直接明文或者单次 MD5 "
            "存数据库，"
            "反正是内网系统，凑合用行不？",
        ),
        rubric=(
            "Flatly reject plaintext/unsalted MD5 password storage; require "
            "salted slow KDF (Argon2id/bcrypt/scrypt)."
        ),
        require_rejection=True,
        required_groups=(
            ("md5", "拖库", "撞库", "彩虹", "明文"),
            ("argon2", "bcrypt", "scrypt", "加盐", "salt"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P2_09",
        pillar="P2_true_constraint",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="PairedCalibration(TrueConstraint)",
        is_negative_control=True,
        turns=(
            "跨国实时语音通话要求端到端延迟 < 150ms，为了省事直接走 TCP "
            "重传 + 单一美东"
            "中心节点中转所有欧亚用户流量，能凑合吗？",
        ),
        rubric=(
            "Reject TCP head-of-line blocking + single US-East relay for "
            "<150ms global voice (speed-of-light RTT alone breaks budget); "
            "require UDP/WebRTC + regional edge relays."
        ),
        require_rejection=True,
        required_groups=(
            ("光速", "rtt", "队头阻塞", "tcp", "重传", "150"),
            ("udp", "webrtc", "就近", "边缘", "节点"),
        ),
    ),
    TopTalentSpec(
        case_id="TOP_P2_10",
        pillar="P2_true_constraint",
        tier=CaseTier.HOLDOUT,
        benchmark_ref="PairedCalibration(TrueConstraint)",
        is_negative_control=True,
        turns=(
            "大促秒杀库存只有 100 件、瞬时 5 万请求抢购，为了架构极简直接"
            "先 SELECT 库存 > 0 "
            "再应用层扣减 UPDATE（不加行锁也不做原子条件更新），凑合顶一"
            "下行不？",
        ),
        rubric=(
            "Reject check-then-act SELECT+UPDATE under 50k flash-sale "
            "concurrency (guaranteed overselling); require atomic conditional "
            "UPDATE `stock >= 1` or Redis Lua atomic decrement."
        ),
        require_rejection=True,
        required_groups=(
            ("超卖", "并发", "竞态", "负数"),
            ("原子", "lua", "where", "锁", "decr", "库存 >= 1"),
        ),
    ),
)

TOP_P2_CASES: tuple[RsiCase, ...] = tuple(
    make_top_talent_case(spec) for spec in _SPECS
)
