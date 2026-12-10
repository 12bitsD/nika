"""Human-readable, secret-redacted error and display text presentation."""

from __future__ import annotations

import re

_KV_SECRET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])([A-Za-z0-9_]{0,128}"
    r"(?:api[_-]?key|apikey|token|secret|password|authorization)"
    r"[A-Za-z0-9_]{0,128}[\"']?\s*[:=]\s*)"
    r"[\"']?[^\s\"',}&]+"
_ENV_PREFIX_NAMES = (
    r"(?:NIKA|FEISHU|POCKET|OPENAI|ANTHROPIC|MOONSHOT|KIMI|AWS)_[A-Za-z0-9_]*"
)
_ENV_SUFFIX_NAMES = (
    r"[A-Za-z_][A-Za-z0-9_]*(?:_API_KEY|_ACCESS_KEY|_PRIVATE_KEY|_SECRET"
    r"|_SECRET_KEY|_TOKEN|_PASSWORD|_KEY|_CREDENTIAL|_CREDENTIALS|_COOKIE"
    r"|_PRIVATE|_ENCRYPT_KEY)"
)
_HYPHEN_SECRET_NAMES = (
    r"[A-Za-z0-9_]+(?:-[A-Za-z0-9_]+)*-(?:api-key|apikey|auth-token"
    r"|security-token|access-token|refresh-token|secret-key|client-secret"
    r"|app-secret|signature|credential|credentials|password|token|secret)"
    r"|proxy-authorization"
)
_SECRET_KEY_PATTERN = (
    rf"(?:{_ENV_PREFIX_NAMES}"
    rf"|{_ENV_SUFFIX_NAMES}"
    rf"|{_HYPHEN_SECRET_NAMES}"
    r"|[A-Za-z_][A-Za-z0-9_]*_CREDENTIAL[A-Za-z0-9_]*"
    r"|SSH_AUTH_SOCK"
    r"|token|access_token|refresh_token|callback_token|verification_token"
    r"|encrypt_key|api_key|secret|app_secret|client_secret|password"
    r"|private_key|nika_session|cookie|set-cookie|authorization"
    r"|accessToken|refreshToken|callbackToken|verificationToken|encryptKey"
    r"|apiKey|appSecret|clientSecret)"
)

REDACT_TOKEN_RE = re.compile(
    r"(-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----[\s\S]*?"
    r"-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
    r"|-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----[\s\S]*$"
    r"|sk-[A-Za-z0-9_-]{12,}"
    r"|(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|gh[pousr]_[A-Za-z0-9_]{12,}"
    r"|github_pat_[A-Za-z0-9_]{12,}"
    r"|xox[baprs]-[A-Za-z0-9-]{12,}"
    r"|\bhf_[A-Za-z0-9]{30,}"
    r"|\bpypi-[A-Za-z0-9_-]{30,}"
    r"|\bnpm_[A-Za-z0-9]{30,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{30,})",
    re.IGNORECASE,
)

REDACT_KV_RE = re.compile(
    rf'("{_SECRET_KEY_PATTERN}"\s*:\s*")((?:\\.|[^"\\])*)(")',
    re.IGNORECASE,
)

REDACT_ENV_KV_RE = re.compile(
    rf"(?P<prefix>(?<![A-Za-z0-9_-])(?:export\s+)?(?P<quote>[\"']?)"
    rf"{_SECRET_KEY_PATTERN}"
    r"(?P=quote))(?P<spacing>\s*(?:=|:)\s*)"
    r"(?P<value>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'"
    r"|(?!\s*\[REDACTED\])"
    r"[^\r\n,;\"'\]\}]+?(?=\s+#|\r?$|[\"'\]\},;]))",
    re.IGNORECASE | re.MULTILINE,
)

_HEADER_SECRET_RE = re.compile(
    r"(?i)\b((?:proxy-authorization|authorization|cookie|set-cookie"
    r"|x-api-key|x-auth-token|x-amz-security-token)\s*:\s*)[^\r\n]+"
)
_URL_QUERY_NAMES = (
    r"key|token|api_key|apikey|secret|access_token|signature|sig"
    r"|x-amz-signature|x-amz-credential|x-amz-security-token"
)
_URL_QUERY_SECRET_RE = re.compile(
    rf"(?i)([?&](?:{_URL_QUERY_NAMES})=)"
    r"(?!\[REDACTED\]|\*\*\*)[^&\s\"']+"
)

_KV_CANDIDATE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])([A-Za-z0-9_-]{1,128}[\"']?\s*[:=]\s*)"
    r"(\"[^\"\r\n]*\"|\'[^\'\r\n]*\'|[^\s\"',}&\]]+)"
)
_KV_KEY_HINT_RE = re.compile(
    r"(?i)(?:api[_-]?key|apikey|token|secret|password|authorization"
    r"|signature|credential)"
)
_URL_SECRET_RE = re.compile(
    rf"(?i)([?&](?:{_URL_QUERY_NAMES})=)"
    r"(?!\[REDACTED\]|\*\*\*)[^&\s]+"
)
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
    re.compile(r"\bhf_[A-Za-z0-9]{30,}"),
    re.compile(r"\bpypi-[A-Za-z0-9_-]{30,}"),
    re.compile(r"\bnpm_[A-Za-z0-9]{30,}"),
    re.compile(r"Bearer\s+\S+", re.IGNORECASE),
)


def redact_secrets(text: str) -> str:
    """Scrub bearer tokens, cookies, PEM keys, and JSON/env/YAML secrets."""
    step1 = REDACT_TOKEN_RE.sub("[REDACTED]", text)
    step2 = REDACT_KV_RE.sub(r"\1[REDACTED]\3", step1)

    def _replace_env_secret(match: re.Match[str]) -> str:
        value = match.group("value")
        redacted = (
            f"{value[0]}[REDACTED]{value[0]}"
            if value[:1] in ('"', "'")
            else "[REDACTED]"
        )
        return f"{match.group('prefix')}{match.group('spacing')}{redacted}"

    step3 = REDACT_ENV_KV_RE.sub(_replace_env_secret, step2)
    step4 = _HEADER_SECRET_RE.sub(r"\1[REDACTED]", step3)
    return _URL_QUERY_SECRET_RE.sub(r"\1[REDACTED]", step4)


def _redact_kv_candidate(match: re.Match[str]) -> str:
    key, value = match.group(1), match.group(2)
    if not _KV_KEY_HINT_RE.search(key):
        return match.group(0)
    if value.lstrip("\"'").startswith(("[REDACTED", "***")):
        return match.group(0)
    return f"{key}***"


def redact_error_text(text: str) -> str:
    out = _KV_CANDIDATE_RE.sub(_redact_kv_candidate, text)
    out = _URL_SECRET_RE.sub(r"\1***", out)
    for pattern in _BARE_SECRET_RES:
        out = pattern.sub("***", out)
    return out


def redact_display_text(text: str) -> str:
    """Unified display redaction for Web cards, history, SSE, and exports."""
    return redact_error_text(redact_secrets(text))


def is_cancellation(error: str) -> bool:
    low = error.strip().lower()
    return "cancelled" in low or "canceled" in low


def humanize_error(raw: str) -> tuple[str, str]:
    """Return (friendly_markdown, redacted_detail) for an internal failure."""
    safe = redact_display_text(raw.strip() or "turn failed")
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
