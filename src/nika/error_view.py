"""Human-readable, secret-redacted error and display text presentation."""

from __future__ import annotations

import re

# High-confidence secret key names only: no broad NIKA_*/AWS_* prefixes, no
# generic *_KEY / *_PRIVATE / *_COOKIE suffixes, and no substring hints that
# mangle max_tokens / cache_key / tokenizer / password: str annotations.
_SECRET_EXACT_NAMES = (
    r"token|access_token|refresh_token|callback_token|verification_token"
    r"|auth_token|id_token|api_key|apikey|secret|app_secret|client_secret"
    r"|password|private_key|encrypt_key|authorization|proxy-authorization"
    r"|cookie|set-cookie|nika_session"
    r"|accessToken|refreshToken|callbackToken|verificationToken|authToken"
    r"|idToken|apiKey|appSecret|clientSecret|privateKey|encryptKey"
)
_SECRET_SUFFIX_NAMES = (
    r"[A-Za-z_][A-Za-z0-9_]*(?:_API_KEY|_ACCESS_KEY|_ACCESS_KEY_ID"
    r"|_PRIVATE_KEY|_ENCRYPT_KEY|_SECRET|_SECRET_KEY|_APP_SECRET"
    r"|_CLIENT_SECRET|_PASSWORD|_TOKEN|_CREDENTIAL|_CREDENTIALS)"
)
_HYPHEN_SECRET_NAMES = (
    r"[A-Za-z0-9_]+(?:-[A-Za-z0-9_]+)*-(?:api-key|apikey|auth-token"
    r"|security-token|access-token|refresh-token|secret-key|client-secret"
    r"|app-secret|password)"
    r"|x-amz-security-token"
)
_SECRET_KEY_PATTERN = (
    rf"(?:{_SECRET_EXACT_NAMES}|{_SECRET_SUFFIX_NAMES}|{_HYPHEN_SECRET_NAMES}"
    r"|SSH_AUTH_SOCK)"
)

# Case-sensitive token prefixes; only Bearer/Basic scheme is case-insensitive.
# "sk-" is short enough to appear inside hyphenated prose ("task-scoped"),
# so short/lowercase fragments require a non-word, non-hyphen left boundary;
# longer bodies carrying early key entropy (uppercase/digit/underscore) stay
# unanchored so high-confidence keys embedded in log blobs are still masked.
REDACT_TOKEN_RE = re.compile(
    r"(-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----[\s\S]*?"
    r"-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
    r"|-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----[\s\S]*$"
    r"|(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{6,}"
    r"|sk-(?=[A-Za-z0-9_-]{12,})(?=[A-Za-z0-9_-]{0,11}[A-Z0-9_])"
    r"[A-Za-z0-9_-]{6,}"
    r"|(?i:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{12,}"
    r"|\bcli_[A-Za-z0-9]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{12,}"
    r"|\bhf_[A-Za-z0-9]{30,}"
    r"|\bpypi-[A-Za-z0-9_-]{30,}"
    r"|\bnpm_[A-Za-z0-9]{30,}"
    r"|\bAKIA[0-9A-Z]{16}"
    r"|\bAIza[0-9A-Za-z_-]{30,})"
)

REDACT_KV_RE = re.compile(
    rf'("{_SECRET_KEY_PATTERN}"\s*:\s*")((?:\\.|[^"\\])*)(")',
    re.IGNORECASE,
)

# Unquoted values skip Python type annotations (password: str) and literals.
_BARE_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DOTTED_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+")
_TYPE_OR_LITERAL_RE = re.compile(
    r"^\s*(?:str|int|float|bool|bytes|dict|list|tuple|set|frozenset"
    r"|None|True|False|Optional|Any)\b",
    re.IGNORECASE,
)

_PY_STR_PREFIX_RE = re.compile(r"^([rRbBuUfF]{1,2})([\"'])")

REDACT_ENV_KV_RE = re.compile(
    rf"(?P<prefix>(?<![A-Za-z0-9_\[-])(?:export[ \t]+)?(?P<quote>[\"']?)"
    rf"{_SECRET_KEY_PATTERN}"
    r"(?P=quote))(?P<spacing>[ \t]*(?:=(?!=)|:)[ \t]*)"
    r"(?P<value>[rRbBuUfF]{0,2}\"(?:\\.|[^\"\\])*\"|[rRbBuUfF]{0,2}'(?:\\.|[^'\\])*'"
    r"|(?!\s*\[REDACTED\])"
    r"[^\r\n,;\"'\]\})]+?(?=\s+#|\r?$|[\"'\]\},;)]))",
    re.IGNORECASE | re.MULTILINE,
)

_HEADER_OR_URL_SECRET_RE = re.compile(
    r"(?:(?:(?<=^)|(?<=[\r\n;]))[ \t]*(?i:(?:proxy-authorization|authorization|cookie|set-cookie"
    r"|x-api-key|x-auth-token|x-amz-security-token)\s*:\s*)[^\r\n]+"
    r"|(?i:[?&](?:key|token|api_key|apikey|secret|access_token|signature"
    r"|sig|x-amz-signature|x-amz-credential|x-amz-security-token)=)"
    r"(?!\[REDACTED\])[^&\s\"']+)"
)


def _replace_header_or_url(match: re.Match[str]) -> str:
    raw = match.group(0)
    if raw.startswith(("?", "&")):
        sep = raw.index("=") + 1
        return raw[:sep] + "[REDACTED]"
    sep = raw.index(":") + 1
    return raw[:sep] + " [REDACTED]"


def redact_secrets(text: str) -> str:
    """Scrub bearer tokens, cookies, PEM keys, and JSON/env/YAML secrets."""
    step1 = REDACT_TOKEN_RE.sub("[REDACTED]", text)
    step2 = REDACT_KV_RE.sub(r"\1[REDACTED]\3", step1)

    def _replace_env_secret(match: re.Match[str]) -> str:
        value = match.group("value")
        if value[:1] in ('"', "'"):
            redacted = f"{value[0]}[REDACTED]{value[0]}"
        else:
            raw_key = match.group("prefix").strip().strip("\"'").split()[-1]
            stripped = value.strip()
            is_code_ref = (
                bool(_BARE_IDENT_RE.fullmatch(stripped))
                and (any(c.islower() for c in raw_key) or stripped == raw_key)
            )
            if (
                _TYPE_OR_LITERAL_RE.match(value)
                or any(ch in value for ch in "([{")
                or bool(_DOTTED_IDENT_RE.fullmatch(stripped))
                or stripped == raw_key
                or stripped.startswith(".")
                or is_code_ref
                or (match.group("quote") and value[:1] not in ('"', "'"))
            ):
                return match.group(0)
            prefixed = _PY_STR_PREFIX_RE.match(value)
            if prefixed:
                head, quote_ch = prefixed.group(1), prefixed.group(2)
                redacted = f"{head}{quote_ch}[REDACTED]{quote_ch}"
            else:
                redacted = "[REDACTED]"
        return f"{match.group('prefix')}{match.group('spacing')}{redacted}"

    step3 = REDACT_ENV_KV_RE.sub(_replace_env_secret, step2)
    return _HEADER_OR_URL_SECRET_RE.sub(_replace_header_or_url, step3)


def redact_error_text(text: str) -> str:
    return redact_secrets(text)


def redact_display_text(text: str) -> str:
    """Unified display redaction for Web cards, history, SSE, and exports."""
    return redact_secrets(text)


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
