"""Spike B: lark-cli Bot + User dual identity, live probe, and expiry signature."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


def _run(args: list[str], env_override: dict[str, str] | None = None) -> dict[str, Any]:
    env = dict(os.environ)
    env["LARK_CLI_NO_PROXY_WARN"] = "1"
    if env_override:
        env.update(env_override)
    proc = subprocess.run(
        ["lark-cli", *args],
        capture_output=True,
        text=True,
        timeout=15.0,
        env=env,
        check=False,
    )
    return {
        "returncode": proc.returncode,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def _parse_json_safe(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"raw": parsed}
    except ValueError:
        return {"raw": raw[:300]}


def _main() -> int:
    status_res = _run(["auth", "status"])
    status_json = _parse_json_safe(status_res["stdout"])
    identities = status_json.get("identities") or {}
    bot_info = identities.get("bot") or {}
    user_info = identities.get("user") or {}
    scopes = set(str(user_info.get("scope", "")).split())

    required_scope_groups = {
        "im_read": "im:message:readonly" in scopes,
        "im_reaction": "im:message.reactions:write_only" in scopes,
        "doc_read": "docx:document:readonly" in scopes,
        "doc_write": "docx:document:write_only" in scopes,
        "doc_comment": "docs:document.comment:read" in scopes,
        "wiki": "wiki:node:read" in scopes,
        "base": "base:app:read" in scopes,
        "sheets": "sheets:spreadsheet:read" in scopes,
        "slides": "slides:presentation:read" in scopes,
        "minutes": "minutes:minutes.basic:read" in scopes,
        "task": "task:task:read" in scopes,
        "mail": "mail:user_mailbox.message:modify" in scopes,
        "offline_access": "offline_access" in scopes,
    }

    # Live read-only Bot probe & User probe (no mutations).
    bot_probe = _run(["api", "GET", "/open-apis/bot/v3/info", "--as", "bot"])
    bot_probe_json = _parse_json_safe(bot_probe["stdout"])
    user_probe = _run(["api", "GET", "/open-apis/authen/v1/user_info", "--as", "user"])
    user_probe_json = _parse_json_safe(user_probe["stdout"])

    # Simulate missing/expired User credentials in an isolated temp HOME.
    with tempfile.TemporaryDirectory(prefix="nika-spike-b-") as tmp_home:
        expired_probe = _run(
            ["api", "GET", "/open-apis/authen/v1/user_info", "--as", "user"],
            env_override={"HOME": tmp_home},
        )
        # Also copy config without user tokens to capture unauthenticated user error.
        cfg_src = Path("~/.lark-cli/config.json").expanduser()
        unauth_user_probe: dict[str, Any] = {}
        if cfg_src.is_file():
            raw_cfg = json.loads(cfg_src.read_text(encoding="utf-8"))
            apps = raw_cfg.get("apps") or []
            if apps and isinstance(apps[0], dict):
                stripped = dict(apps[0])
                stripped["users"] = []
                cfg_dst = Path(tmp_home) / ".lark-cli" / "config.json"
                cfg_dst.parent.mkdir(parents=True, exist_ok=True)
                cfg_dst.write_text(
                    json.dumps({"apps": [stripped]}), encoding="utf-8"
                )
                unauth_user_probe = _run(
                    ["api", "GET", "/open-apis/authen/v1/user_info", "--as", "user"],
                    env_override={"HOME": tmp_home},
                )

    report = {
        "spike": "B_lark_cli_dual_identity",
        "auth_status_ok": status_res["returncode"] == 0,
        "token_type": status_json.get("tokenType"),
        "dpop_provider": status_json.get("dpopKeyProvider"),
        "bot_ready": bool(bot_info.get("available")),
        "user_ready": bool(user_info.get("available")),
        "user_token_status": user_info.get("tokenStatus"),
        "scope_coverage": required_scope_groups,
        "live_bot_probe_ok": bot_probe["returncode"] == 0
        and bot_probe_json.get("ok") is True,
        "live_user_probe_ok": user_probe["returncode"] == 0
        and user_probe_json.get("ok") is True,
        "missing_config_failure_signature": {
            "returncode": expired_probe["returncode"],
            "stderr_or_stdout": (
                expired_probe["stderr"] or expired_probe["stdout"]
            )[:300],
        },
        "missing_user_token_failure_signature": {
            "returncode": unauth_user_probe.get("returncode"),
            "stderr_or_stdout": (
                unauth_user_probe.get("stderr")
                or unauth_user_probe.get("stdout")
                or ""
            )[:300],
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    checks = (
        report["auth_status_ok"],
        report["bot_ready"],
        report["user_ready"],
        all(required_scope_groups.values()),
        report["live_bot_probe_ok"],
        report["live_user_probe_ok"],
        expired_probe["returncode"] != 0,
        not unauth_user_probe or unauth_user_probe.get("returncode") != 0,
    )
    return 0 if all(checks) else 1


if __name__ == "__main__":
    sys.exit(_main())
