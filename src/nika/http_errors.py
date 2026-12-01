"""Shared HTTP wire error codes, size limits, and cache directives."""

ERR_UNAUTHORIZED = "unauthorized"
ERR_PAYLOAD_TOO_LARGE = "payload_too_large"
ERR_INVALID_JSON = "invalid_json"
ERR_ATTACHMENTS_UNAVAILABLE = "attachments_unavailable"
CACHE_NO_CACHE = "no-cache"

MAX_WEBHOOK_BYTES = 1_048_576
