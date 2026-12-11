"""Structured dispatch brief previews and exact parent tool-call recovery."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from nextloop import EventType

from .contracts import PeerMessageRequest
from .error_view import redact_display_text

_GOAL_PREVIEW_CHARS = 800
_SECTION_PREVIEW_CHARS = 600
_FILES_PREVIEW_COUNT = 12
_FILE_PREVIEW_CHARS = 240
_FULL_GOAL_CHARS = 64 * 1024
_FULL_SECTION_CHARS = 32 * 1024


_SEAM_TAIL_RE = re.compile(r"[A-Za-z0-9_+/=:.-]{3,512}$")
_DANGLING_KV_RE = re.compile(
    r"(?i)(?:^|(?<=[\s;]))(?:export\s+)?"
    r"[A-Za-z_][A-Za-z0-9_]{0,127}[:=]\s*[\"']?[A-Za-z0-9_+/=-]{0,512}$"
)
_PRE_REDACT_MARGIN = 4096


def _clip_preview(text: str, limit: int) -> tuple[str, bool]:
    """Bound regex work to a small seam-safe window, redact, then slice."""
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return redact_display_text(cleaned), False
    window = cleaned[: limit + _PRE_REDACT_MARGIN]
    seam = _DANGLING_KV_RE.sub("", window[-640:])
    window = window[:-640] + seam if len(window) > 640 else seam
    redacted = redact_display_text(window)
    if len(redacted) <= limit:
        return redacted.rstrip() + "…", True
    head = redacted[:limit]
    trimmed = _SEAM_TAIL_RE.sub("", head[-512:])
    head = (head[:-512] + trimmed if len(head) > 512 else trimmed).rstrip()
    return head + "…", True


def parse_dispatch_prompt(prompt: str) -> dict[str, Any]:
    """Parse render_prompt() sections strictly from the tail in render order.

    Headers like [Files] or [Acceptance] appearing inside the user's goal or
    constraints are left intact instead of being split by rfind.
    """
    rest = prompt.strip()
    files: list[str] = []
    constraints = ""
    acceptance = ""
    acc_mark = "\n\n[Acceptance]\n"
    idx = rest.rfind(acc_mark)
    if idx >= 0:
        acceptance = rest[idx + len(acc_mark) :].strip()
        rest = rest[:idx].rstrip()
        cons_mark = "\n\n[Constraints]\n"
        idx = rest.rfind(cons_mark)
        if idx >= 0:
            constraints = rest[idx + len(cons_mark) :].strip()
            rest = rest[:idx].rstrip()
            files_mark = "\n\n[Files]\n"
            idx = rest.rfind(files_mark)
            if idx >= 0:
                body = rest[idx + len(files_mark) :].strip()
                lines = body.splitlines()
                if lines and all(ln.startswith("- ") for ln in lines):
                    files = [ln[2:].strip() for ln in lines]
                    rest = rest[:idx].rstrip()
    return {
        "goal": rest,
        "files": files,
        "constraints": constraints,
        "acceptance": acceptance,
    }


def _mode_for_request(req: PeerMessageRequest, explicit: str) -> str:
    if explicit:
        return explicit
    return "sync" if req.wait else "async"


def dispatch_preview(
    source: PeerMessageRequest | str,
    *,
    mode: str = "",
    truncated: bool = False,
) -> dict[str, Any]:
    """Return a bounded, redacted structured dispatch brief for list views."""
    fields: dict[str, Any]
    if isinstance(source, PeerMessageRequest):
        fields = {
            "goal": source.message,
            "files": list(source.files),
            "constraints": source.constraints,
            "acceptance": source.acceptance,
        }
        resolved_mode = _mode_for_request(source, mode)
    else:
        fields = parse_dispatch_prompt(str(source))
        resolved_mode = mode
    goal, g_trunc = _clip_preview(fields["goal"], _GOAL_PREVIEW_CHARS)
    cons, c_trunc = _clip_preview(
        fields["constraints"], _SECTION_PREVIEW_CHARS
    )
    acc, a_trunc = _clip_preview(
        fields["acceptance"], _SECTION_PREVIEW_CHARS
    )
    raw_files = [str(f) for f in fields["files"]]
    files_out: list[str] = []
    f_trunc = len(raw_files) > _FILES_PREVIEW_COUNT
    for item in raw_files[:_FILES_PREVIEW_COUNT]:
        clipped, one_trunc = _clip_preview(item, _FILE_PREVIEW_CHARS)
        files_out.append(clipped)
        f_trunc = f_trunc or one_trunc
    return {
        "goal": goal,
        "files": files_out,
        "constraints": cons,
        "acceptance": acc,
        "mode": resolved_mode,
        "truncated": bool(
            truncated or g_trunc or c_trunc or a_trunc or f_trunc
        ),
    }


def dispatch_brief_from_request(
    req: PeerMessageRequest, *, mode: str = ""
) -> dict[str, Any]:
    """Build the full redacted brief directly from structured request fields."""
    resolved_mode = _mode_for_request(req, mode)
    return _full_dispatch_fields(
        {
            "message": req.message,
            "files": list(req.files),
            "constraints": req.constraints,
            "acceptance": req.acceptance,
            "mode": resolved_mode,
        },
        fallback_mode=resolved_mode,
    )


def _call_id_matches(
    payload: Mapping[str, Any], ev: Any, origin_call_id: str
) -> bool:
    if str(payload.get("call_id") or "") == origin_call_id:
        return True
    if str(payload.get("operation_id") or "") == origin_call_id:
        return True
    return origin_call_id == f"message_{ev.turn}_{ev.step}"


def _iter_candidate_calls(events: Sequence[Any], origin_call_id: str) -> Any:
    if not origin_call_id:
        return
    for ev in reversed(events):
        if ev.event_type == EventType.TOOL_CALL:
            if _call_id_matches(ev.payload, ev, origin_call_id):
                yield ev.payload
        elif ev.event_type == EventType.ASSISTANT_MESSAGE:
            msg = ev.payload.get("message")
            calls = (
                msg.get("tool_calls", ())
                if isinstance(msg, Mapping)
                else ()
            )
            for call in reversed(list(calls)):
                if isinstance(call, Mapping) and _call_id_matches(
                    call, ev, origin_call_id
                ):
                    yield call


def _full_dispatch_fields(
    args: Mapping[str, Any], *, fallback_mode: str
) -> dict[str, Any]:
    goal = str(args.get("message") or args.get("goal") or "")
    raw_files = args.get("files")
    files = (
        [str(x).strip() for x in raw_files if str(x).strip()]
        if isinstance(raw_files, (list, tuple))
        else []
    )
    constraints = str(args.get("constraints") or "")
    acceptance = str(args.get("acceptance") or "")
    mode = str(args.get("mode") or "").strip()
    wait = args.get("wait")
    if not mode and isinstance(wait, bool):
        mode = "sync" if wait else "async"
    return {
        "goal": redact_display_text(goal)[:_FULL_GOAL_CHARS],
        "files": [redact_display_text(f)[:1024] for f in files[:200]],
        "constraints": redact_display_text(constraints)[:_FULL_SECTION_CHARS],
        "acceptance": redact_display_text(acceptance)[:_FULL_SECTION_CHARS],
        "mode": mode or fallback_mode,
        "truncated": (
            len(goal) > _FULL_GOAL_CHARS
            or len(constraints) > _FULL_SECTION_CHARS
            or len(acceptance) > _FULL_SECTION_CHARS
        ),
        "source": "tool_call",
    }


def recover_dispatch_brief(
    events: Sequence[Any],
    *,
    origin_call_id: str,
    fallback_prompt: str,
    mode: str = "",
) -> dict[str, Any]:
    """Recover exact dispatch args from parent tool call, or tail-parse."""
    for call in _iter_candidate_calls(events, origin_call_id):
        name = str(call.get("name") or "")
        if name and name not in ("message_peer", "dispatch_task"):
            continue
        try:
            args = json.loads(str(call.get("arguments") or "{}"))
        except ValueError:
            continue
        if isinstance(args, Mapping):
            return _full_dispatch_fields(args, fallback_mode=mode)
    parsed = parse_dispatch_prompt(fallback_prompt)
    return {
        "goal": redact_display_text(parsed["goal"])[:_FULL_GOAL_CHARS],
        "files": [
            redact_display_text(f)[:1024] for f in parsed["files"][:200]
        ],
        "constraints": redact_display_text(parsed["constraints"])[
            :_FULL_SECTION_CHARS
        ],
        "acceptance": redact_display_text(parsed["acceptance"])[
            :_FULL_SECTION_CHARS
        ],
        "mode": mode,
        "truncated": len(parsed["goal"]) > _FULL_GOAL_CHARS,
        "source": "prompt",
    }
