"""Human-readable, secret-redacted error presentation for IM surfaces."""

from __future__ import annotations

import re

_KV_SECRET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])([A-Za-z0-9_]{0,128}"
    r"(?:api[_-]?key|apikey|token|secret|password|authorization)"
    r"[A-Za-z0-9_]{0,128}[\"']?\s*[:=]\s*)"
    r"[\"']?[^\s\"',}&]+"
)
_URL_SECRET_RE = re.compile(r"(?i)([?&](?:key|token|api_key|secret)=)[^&\s]+")
_BARE_SECRET_RES = (
    re.compile(
        r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----[\s\S]*?"
        r"(?:-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|$)"
    ),
    re.compile(r"\bsk-[A-Za-z0-9_-]{6,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{6,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}"),
    re.compile(r"\bcli_[A-Za-z0-9]{6,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{12,}"),
    re.compile(r"\bhf_[A-Za-z0-9]{30,}"),
    re.compile(r"\bpypi-[A-Za-z0-9_-]{30,}"),
    re.compile(r"\bnpm_[A-Za-z0-9]{30,}"),
    re.compile(r"(?:Bearer|Basic)\s+\S+", re.IGNORECASE),
)


def redact_error_text(text: str) -> str:
    out = _KV_SECRET_RE.sub(r"\1***", text)
    out = _URL_SECRET_RE.sub(r"\1***", out)
    for pattern in _BARE_SECRET_RES:
        out = pattern.sub("***", out)
    return out


def is_cancellation(error: str) -> bool:
    low = error.strip().lower()
    return "cancelled" in low or "canceled" in low


def humanize_error(raw: str) -> tuple[str, str]:
    """Return (friendly_markdown, redacted_detail) for an internal failure."""
    safe = redact_error_text(raw.strip() or "turn failed")
    low = safe.lower()
    if is_cancellation(low):
        return "⏹ 已停止执行", ""
    if any(k in low for k in ("429", "rate limit", "quota", "限流")):
        head = "⚠️ 模型接口限流了，稍等片刻点下方「重试」或稍后再发。"
    elif any(k in low for k in ("timeout", "timed out", "超时")):
        head = "⏱ 模型响应超时，通常是网络或上游抖动，点下方「重试」即可接着跑。"
    elif any(
        k in low
        for k in (
            "401",
            "403",
            "lark_auth_required",
            "no configured provider",
            "unauthorized",
            "api_key",
        )
    ):
        head = (
            "🔑 凭证失效或未配置：请检查 `~/.nika/secrets.env` "
            "或重新执行 `lark-cli auth login`。"
        )
    elif "cloud_locked" in low:
        head = "🔒 手机端 Pocket 处于锁定状态，解锁后点「重试」继续。"
    else:
        head = "💥 这轮跑挂了（详细原因已记入日志），点下方「重试」或回复一句即可重跑。"
    detail = safe.splitlines()[0][:220]
    return f"{head}\n\n> 详情：{detail}", safe


_QUEUE_ERROR_TEXTS = {
    "already_started": "这条消息已经开始执行了，无法修改队列。",
    "awaiting_decision": "当前分身正在等待人工拍板，请先批准或拒绝后再操作。",
    "invalid_prompt": "消息内容不能为空或超出长度上限。",
    "not_queued": "这条消息不在待发队列中。",
    "turn_busy": "当前任务暂时无法接收插话，消息仍保留在队列中。",
}


def queue_error_message(error: str) -> str:
    """Map queue control error codes to one shared owner-facing message."""
    return _QUEUE_ERROR_TEXTS.get(
        error, "当前任务暂时无法接收插话，消息仍保留在队列中。"
    )
