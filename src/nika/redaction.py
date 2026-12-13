"""Shared secret redaction for dashboard views, snippets, and search docs."""

from __future__ import annotations

import re

_PLACEHOLDER_VALUES = frozenset(
    {
        "token",
        "password",
        "passwd",
        "secret",
        "api_key",
        "apikey",
        "your_api_key",
        "your_api_token",
        "your_token_here",
        "your-api-key",
        "changeme",
        "change_me",
        "placeholder",
        "example",
        "redacted",
        "[redacted]",
        "<redacted>",
        "xxxx",
        "xxxxxxxx",
        "none",
        "null",
        "true",
        "false",
        "string",
        "utf-8",
        "utf8",
        "ascii",
        "default",
        "value",
    }
)
_ENV_NAME_VALUE_RE = re.compile(
    r"^[A-Z][A-Z0-9_]*(?:API_KEY|ACCESS_KEY|SECRET|TOKEN|PASSWORD|"
    r"PRIVATE_KEY)[A-Z0-9_]*$"
)
_METADATA_KEY_RE = re.compile(
    r"(?:_name|_var|_env|_field|_param|_arg|_attr|_column)$", re.IGNORECASE
)
_BARE_VALUE_CHARS = r"A-Za-z0-9!#$%&*+\-./=?@^_~:"
_BARE_SYMBOL_CHARS = frozenset("!#$%&*+/=?@^~-")
_BASIC_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])Basic\s+(?=[A-Za-z0-9+/=]{12,})"
    r"(?=[A-Za-z0-9+/=]*(?:[0-9+/=]|.[A-Z]))[A-Za-z0-9+/=]+"
)
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
    r"|(?:[ \t]*\r?\n[ \t]*[A-Za-z0-9+/=]+[ \t]*(?=\r?\n|$))*)"
)
_SENSITIVE_KEY_RE = re.compile(
    r"secret|api[_-]?key|access[_-]?key|auth[_-]?token|token"
    r"|password|passwd|credential|private[_-]?key|encrypt[_-]?key",
    re.IGNORECASE,
)
_PASSWORD_KEY_RE = re.compile(r"password|passwd", re.IGNORECASE)
# Match any key token before ':' or '=' in one pass (character class is
# disjoint from ':', '=', quotes, and whitespace, so zero backtracking),
# then filter sensitive key names in Python. Avoids O(N^3) ReDoS on
# repeated keyword substrings like "secret.secret.secret...".
_KV_SECRET_RE = re.compile(
    r"""(?x)
    (?:
        (?<![A-Za-z0-9_])
        (?P<key>(?:export[ \t]+)?["']?(?>[A-Za-z0-9_.-]+)["']?)
        (?P<sep>[ \t]*[:=][ \t]*)
        (?:
            "(?P<dq>[^"\r\n]{8,})"
          | '(?P<sq>[^'\r\n]{8,})'
          | (?P<bare>(?>["""
    + _BARE_VALUE_CHARS
    + r"""]{8,}))(?!["""
    + _BARE_VALUE_CHARS
    + r"""]*\()
        )
    )
      | [A-Za-z0-9_.-]+
    """
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?P<head>[\"']?authorization[\"']?[ \t]*:[ \t]*)"
    r"(?:\"(?P<dq>[^\"\r\n]{4,})\"|'(?P<sq>[^'\r\n]{4,})'"
    r"|(?P<raw>[^\r\n\"'}]{4,}))"
)
_URL_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:api[_-]?key|access[_-]?token|auth[_-]?token|token|key"
    r"|secret|password|passwd|x-amz-signature|x-amz-credential|signature|sig)=)"
    r"([^&#\s'\"<>]{4,})"
)
_URI_CREDENTIAL_RE = re.compile(
    r"([a-zA-Z](?>[a-zA-Z0-9+.-]{0,31})://)[^/\s:@'\"<>]*:[^@\s/'\"<>]{1,256}@"
)

# Exclude word chars and '-' on the left so hyphenated prose (task-scoped)
# and identifiers (my_github_pat_...) never trigger token redaction.
_TOKEN_LEFT = r"(?<![A-Za-z0-9_-])"
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(_TOKEN_LEFT + r"sk-[A-Za-z0-9_-]{12,}"),
    re.compile(_TOKEN_LEFT + r"sk[-_](?:live|test)[_:][A-Za-z0-9]{8,}"),
    re.compile(_TOKEN_LEFT + r"gh[pousr]?_[A-Za-z0-9_]{16,}"),
    re.compile(_TOKEN_LEFT + r"github_pat_[A-Za-z0-9_]{16,}"),
    re.compile(_TOKEN_LEFT + r"glpat-[A-Za-z0-9_-]{16,}"),
    re.compile(_TOKEN_LEFT + r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(_TOKEN_LEFT + r"AKIA[0-9A-Z]{16}\b"),
    re.compile(_TOKEN_LEFT + r"AIza[0-9A-Za-z_-]{24,}"),
    re.compile(
        _TOKEN_LEFT
        + r"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    ),
    re.compile(_TOKEN_LEFT + r"Bearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    _BASIC_TOKEN_RE,
)


def _redact_pem(match: re.Match[str]) -> str:
    return "[REDACTED]"


def _is_placeholder(value: str) -> bool:
    cleaned = value.strip().strip("\"'").strip()
    if not cleaned or cleaned.lower() in _PLACEHOLDER_VALUES:
        return True
    return bool(_ENV_NAME_VALUE_RE.match(cleaned))


def _is_bare_secret(value: str, *, password_key: bool = False) -> bool:
    if _is_placeholder(value):
        return False
    if value.startswith(("[", "<")) or value.endswith(("]", ">")):
        return False
    has_alpha = any(c.isalpha() for c in value)
    has_digit = any(c.isdigit() for c in value)
    if password_key and len(value) >= 8 and has_alpha and has_digit:
        return True
    if len(value) < 12 or not has_alpha:
        return False
    has_sym = has_digit or any(c in _BARE_SYMBOL_CHARS for c in value)
    if not has_sym:
        # Pure alphabetic tokens: skip snake_case / attribute / CamelCase
        # identifiers (e.g. current_user_token, AuthenticationToken), but
        # still catch long lowercase run-on secrets.
        if "_" in value or "." in value:
            return False
        if any(c.isupper() for c in value):
            return False
        return len(value) >= 18
    if len(value) >= 16:
        return True
    return (
        has_digit
        and any(c.isupper() for c in value)
        and any(c.islower() for c in value)
    )


def _redact_kv(match: re.Match[str]) -> str:
    key, sep = match.group("key"), match.group("sep")
    if key is None or not _SENSITIVE_KEY_RE.search(key):
        return match.group(0)
    bare = match.group("bare")
    if bare is not None:
        if _is_bare_secret(
            bare, password_key=bool(_PASSWORD_KEY_RE.search(key))
        ):
            return f"{key}{sep}[REDACTED]"
        return match.group(0)
    quote = '"' if match.group("dq") is not None else "'"
    value = match.group("dq") if quote == '"' else match.group("sq")
    assert value is not None
    if _is_placeholder(value) or _METADATA_KEY_RE.search(
        key.strip().strip("\"'")
    ):
        return match.group(0)
    return f"{key}{sep}{quote}[REDACTED]{quote}"


def _redact_auth_header(match: re.Match[str]) -> str:
    head = match.group("head")
    for group in ("dq", "sq", "raw"):
        value = match.group(group)
        if value is not None and not _is_placeholder(value.strip()):
            if group == "dq":
                return f'{head}"[REDACTED]"'
            if group == "sq":
                return f"{head}'[REDACTED]'"
            return f"{head}[REDACTED]"
    return match.group(0)


def _redact_url_query(match: re.Match[str]) -> str:
    if _is_placeholder(match.group(2)):
        return match.group(0)
    return f"{match.group(1)}[REDACTED]"


def redact_secrets(text: str) -> str:
    """Mask private keys, tokens, auth headers, URIs, and secret KV pairs."""
    if not text:
        return text
    out = text
    if "PRIVATE KEY-----" in out:
        out = _PEM_BLOCK_RE.sub(_redact_pem, out)
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub("[REDACTED]", out)
    low = out.lower()
    if "authorization" in low:
        out = _AUTH_HEADER_RE.sub(_redact_auth_header, out)
    if "://" in out:
        out = _URI_CREDENTIAL_RE.sub(r"\1[REDACTED]@", out)
    if "?" in out or "&" in out:
        out = _URL_QUERY_SECRET_RE.sub(_redact_url_query, out)
    if ":" in out or "=" in out:
        out = _KV_SECRET_RE.sub(_redact_kv, out)
    return out
