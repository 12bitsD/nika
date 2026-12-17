"""Dashboard Compaction analytics and Eval Case archive API.

Spec / Ownership:
- Bounded, index-only reads: discovers recent `session_id`s from `tasks`, then
  probes `session_events` strictly by `(session_id, surface_op, seq)` or
  `(session_id, seq)` — never scans `session_events` globally.
- Caches aggregates for 45s; all text payloads pass through `redact_secrets`.
- Archives individual compactions as redacted offline Eval Cases via
  `nika.storage.compaction_cases.export_compaction_case`.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import sqlite3
import tempfile
import threading
import time
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from nika.core.compaction_v2 import AUTO_COMPACTION_TELEMETRY
from nika.im.webhook_ingress import _parse_json_object, _read_bounded_body
from nika.redaction import redact_secrets
from nika.storage.compaction_cases import export_compaction_case

from .http_auth import _require_web_auth
from .http_errors import CACHE_NO_CACHE

if TYPE_CHECKING:
    from .http_app import HttpDaemonDeps

SQL_RECENT_SESSIONS = (
    "SELECT session_id, specialist, thread_key, MAX(updated_at) AS last_active "
    "FROM tasks "
    "WHERE session_id != '' AND kind != 'consult' AND updated_at >= ? "
    "GROUP BY session_id ORDER BY last_active DESC LIMIT 300"
)
SQL_SESSION_EPOCHS = (
    "SELECT event_id, seq, turn, step, occurred_at, payload_json "
    "FROM session_events "
    "WHERE session_id = ? AND surface_op = 'epoch' "
    "ORDER BY seq DESC LIMIT 10"
)
SQL_PRECEDING_EVENTS = (
    "SELECT seq, event_type, payload_json FROM session_events "
    "WHERE session_id = ? AND seq < ? ORDER BY seq DESC LIMIT 4"
)
SQL_TURN_START = (
    "SELECT payload_json FROM session_events "
    "WHERE session_id = ? AND turn = ? AND step = 0 "
    "AND event_type = 'turn/start' LIMIT 1"
)
SQL_RETAINED_BYTES = (
    "SELECT COALESCE(SUM(LENGTH(payload_json)), 0) AS tail_bytes "
    "FROM session_events "
    "WHERE session_id = ? AND seq >= ? AND seq < ? AND surface_op != 'epoch' "
    "AND (surface_op != 'none' "
    "OR event_type IN ('input/accepted', 'tool/batch-rejected'))"
)
SQL_SINGLE_EPOCH = (
    "SELECT event_id, seq, turn, step, occurred_at, payload_json "
    "FROM session_events "
    "WHERE session_id = ? AND seq = ? AND event_type = 'compaction' LIMIT 1"
)
SQL_SESSION_TASK = (
    "SELECT specialist, thread_key FROM tasks "
    "WHERE session_id = ? ORDER BY updated_at DESC LIMIT 1"
)

_CACHE_TTL_SECONDS = 45.0
_RECENT_LIMIT = 30
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_CASE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,160}$")
_DOWNLOAD_CAP_BYTES = 64 * 1024 * 1024
_ARCHIVE_MAX_BODY_BYTES = 64 * 1024


def _read_and_redact(path: Path) -> bytes:
    raw = path.read_bytes()
    return redact_secrets(raw.decode("utf-8", errors="replace")).encode("utf-8")


def _atomic_write_json(path: Path, data: Any, *, indent: int | None = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=indent) + "\n"
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(text)
        os.replace(tmp, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp)
        raise


def _parse_ascii_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit() and len(text) <= 19:
            return int(text)
    return None


def _auto_telemetry_for(session_id: str, turn: int, step: int) -> dict[str, Any]:
    for item in reversed(AUTO_COMPACTION_TELEMETRY):
        if (
            item.get("session_id") == session_id
            and item.get("turn") == turn
            and item.get("step") == step
        ):
            return dict(item)
    return {}


def _estimate_source_tokens(src: Any) -> int:
    if not isinstance(src, list) or not src:
        return 0
    first, last = src[0], src[-1]
    if isinstance(first, list) and isinstance(last, list):
        if len(first) < 2 or len(last) < 2:
            return 0
        first, last = first[0], last[1]
    elif len(src) == 2:
        first, last = src[0], src[1]
    else:
        return 0
    if (
        isinstance(first, bool)
        or isinstance(last, bool)
        or not isinstance(first, int)
        or not isinstance(last, int)
        or last < first
    ):
        return 0
    start: int = first
    end: int = last
    return max(1, end - start + 1) * 256


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, float) and not isinstance(value, bool):
        return int(value)
    parsed = _parse_ascii_int(value)
    return default if parsed is None else parsed


def _ledger_count(ledger: str) -> int:
    if not ledger.strip():
        return 0
    lines = [ln.strip() for ln in ledger.splitlines() if ln.strip()]
    if all(ln in ("- (none)", "(none)", "none", "无") for ln in lines):
        return 0
    return len(lines)


def _parse_json_map(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw:
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        if isinstance(data, dict):
            return data
    return {}


def _validate_target(
    session_id: Any, seq: Any
) -> tuple[str, int] | None:
    sid = str(session_id or "").strip()
    if not _SESSION_ID_RE.fullmatch(sid):
        return None
    parsed_seq = _parse_ascii_int(seq)
    if parsed_seq is None:
        return None
    seq_num = parsed_seq
    if seq_num < 1 or seq_num > 2**62:
        return None
    return sid, seq_num


def _iter_standalone_exports(
    cases_dir: Path, indexed_ids: set[str]
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    try:
        root = cases_dir.resolve()
        extra_files = sorted(cases_dir.glob("*.json"))[:200]
    except OSError:
        return out
    for fpath in extra_files:
        cid = fpath.stem
        if (
            fpath.name == "index.json"
            or cid in indexed_ids
            or not _CASE_ID_RE.fullmatch(cid)
        ):
            continue
        try:
            resolved = fpath.resolve()
            if resolved.parent != root or not resolved.is_file():
                continue
            if resolved.stat().st_size > _DOWNLOAD_CAP_BYTES:
                continue
            obj = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(obj, dict) and "pre_surface" in obj:
            out[cid] = obj
    return out


def _standalone_export_entries(
    cases_dir: Path, indexed_ids: set[str]
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for cid, obj in _iter_standalone_exports(cases_dir, indexed_ids).items():
        fpath = cases_dir / f"{cid}.json"
        try:
            size = fpath.stat().st_size
        except OSError:
            continue
        items.append(
            {
                "case_id": redact_secrets(cid),
                "session_id": str(obj.get("session_id") or ""),
                "seq": _safe_int(obj.get("compaction_seq") or obj.get("seq")),
                "archived_at": "",
                "updated_at": "",
                "notes": redact_secrets(str(obj.get("notes") or "")),
                "tags": [],
                "summary_preview": redact_secrets(
                    str(obj.get("scenario") or obj.get("summary_preview") or "")
                )[:200],
                "file_path": str(fpath.resolve()),
                "size_bytes": size,
                "source": "export",
            }
        )
    return items


class CompactionDashboardApi:
    """Owner-authenticated Compaction usage stats, details, and Eval Case archive."""

    def __init__(self, deps: HttpDaemonDeps) -> None:
        self._deps = deps
        self._cache: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}
        self._cache_lock = threading.Lock()
        self._cache_gen = 0
        self._archive_lock = threading.Lock()

    def _cases_dir(self) -> Path:
        configured = getattr(self._deps, "compaction_cases_dir", None)
        if configured is not None:
            return Path(configured).expanduser()
        return Path.home() / ".nika" / "compaction_cases"

    def _db_path(self) -> Path | None:
        ledger = self._deps.ledger
        if ledger is None:
            return None
        raw = str(ledger.path)
        if not raw or raw == ":memory:":
            return None
        return Path(raw)

    def _read_archive_index(self, *, strict: bool = False) -> dict[str, dict[str, Any]]:
        index_path = self._cases_dir() / "index.json"
        try:
            raw = json.loads(index_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            if strict:
                raise ValueError("archive_index_unreadable") from exc
            return {}
        cases = raw.get("cases") if isinstance(raw, dict) else None
        if not isinstance(cases, dict):
            if strict:
                raise ValueError("archive_index_corrupted")
            return {}
        return {
            str(k): v for k, v in cases.items() if isinstance(v, dict)
        }

    def _attempt_for_compaction(
        self, conn: sqlite3.Connection, sid: str, seq: int
    ) -> dict[str, Any]:
        for row in conn.execute(SQL_PRECEDING_EVENTS, (sid, seq)).fetchall():
            if str(row["event_type"]) != "assistant/attempt":
                continue
            payload = _parse_json_map(row["payload_json"])
            if (
                payload.get("status") == "error"
                or payload.get("purpose") != "compaction"
            ):
                continue
            return payload
        return {}

    def _infer_trigger(
        self, conn: sqlite3.Connection, sid: str, turn: int, payload: Mapping[str, Any]
    ) -> str:
        raw_trigger = str(payload.get("trigger") or "").strip()
        if raw_trigger == "manual":
            return "manual"
        if raw_trigger.startswith("auto"):
            return "auto"
        row = conn.execute(SQL_TURN_START, (sid, turn)).fetchone()
        if row is not None:
            ts = _parse_json_map(row["payload_json"])
            if ts.get("trigger") == "manual_compact":
                return "manual"
        return "auto"

    def _record_from_row(
        self,
        conn: sqlite3.Connection,
        sid: str,
        specialist: str,
        thread_key: str,
        row: sqlite3.Row,
        archived_keys: set[str],
    ) -> dict[str, Any]:
        seq = int(row["seq"])
        turn = int(row["turn"])
        payload = _parse_json_map(row["payload_json"])
        auto_tel = _auto_telemetry_for(sid, turn, int(row["step"]))
        attempt = self._attempt_for_compaction(conn, sid, seq)
        usage = payload.get("usage") or auto_tel.get("usage")
        usage_map = usage if isinstance(usage, Mapping) else attempt.get("usage")
        usage_dict = usage_map if isinstance(usage_map, Mapping) else {}

        input_tokens = _safe_int(
            payload.get("input_tokens") or usage_dict.get("input_tokens")
        )
        output_tokens = _safe_int(
            payload.get("output_tokens") or usage_dict.get("output_tokens")
        )
        cached_tokens = _safe_int(
            payload.get("cached_input_tokens")
            or usage_dict.get("cached_input_tokens")
        )
        duration_ms = float(
            payload.get("duration_ms")
            or auto_tel.get("duration_ms")
            or attempt.get("duration_ms")
            or 0.0
        )

        summary = redact_secrets(str(payload.get("summary") or ""))
        ledger = redact_secrets(str(payload.get("ledger") or ""))
        raw_pre = payload.get("pre_tokens") or auto_tel.get("pre_tokens")
        raw_post = payload.get("post_tokens")
        pre_val = (
            raw_pre
            if isinstance(raw_pre, int) and not isinstance(raw_pre, bool) and raw_pre > 0
            else None
        )
        post_val = (
            raw_post
            if isinstance(raw_post, int) and not isinstance(raw_post, bool) and raw_post > 0
            else None
        )
        has_valid_pair = (
            pre_val is not None and post_val is not None and post_val < pre_val
        )
        estimated = not has_valid_pair
        if not estimated and pre_val is not None and post_val is not None:
            pre_tokens = pre_val
            post_tokens = post_val
        else:
            # Reject stale bugged payloads where post_tokens >= pre_tokens.
            pre_tokens = input_tokens or pre_val or 0
            if pre_tokens <= 0:
                pre_tokens = _estimate_source_tokens(payload.get("source_seqs"))
            retained_from = payload.get("retained_from_seq")
            tail_bytes = 0
            if isinstance(retained_from, int) and not isinstance(retained_from, bool):
                tail_row = conn.execute(
                    SQL_RETAINED_BYTES, (sid, retained_from, seq)
                ).fetchone()
                tail_bytes = int(tail_row["tail_bytes"] or 0) if tail_row else 0
            post_tokens = max(
                1,
                (
                    len(summary.encode("utf-8"))
                    + len(ledger.encode("utf-8"))
                    + tail_bytes
                )
                // 3,
            )
        raw_ratio = payload.get("compression_ratio")
        if (
            not estimated
            and isinstance(raw_ratio, (int, float))
            and not isinstance(raw_ratio, bool)
            and 0.0 < float(raw_ratio) < 1.0
        ):
            ratio = round(float(raw_ratio), 4)
        else:
            ratio = (
                round(max(0.0, (pre_tokens - post_tokens) / pre_tokens), 4)
                if pre_tokens > 0
                else 0.0
            )
        ledger_items = payload.get("ledger_item_count")
        item_count = (
            _safe_int(ledger_items)
            if ledger_items is not None
            else _ledger_count(ledger)
        )
        case_key = f"{sid}_{seq}"
        return {
            "session_id": sid,
            "seq": seq,
            "turn": turn,
            "occurred_at": str(row["occurred_at"] or ""),
            "specialist": specialist,
            "thread_key": thread_key,
            "trigger": self._infer_trigger(conn, sid, turn, payload),
            "profile": str(payload.get("profile") or auto_tel.get("profile") or "improved"),
            "pre_tokens": pre_tokens,
            "post_tokens": post_tokens,
            "compression_ratio": ratio,
            "tokens_estimated": estimated,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_input_tokens": cached_tokens,
            "duration_ms": round(duration_ms, 2),
            "finish_reason": str(
                payload.get("finish_reason")
                or auto_tel.get("finish_reason")
                or attempt.get("finish_reason")
                or "unknown"
            ),
            "retry_count": _safe_int(
                payload.get("retry_count")
                if "retry_count" in payload
                else auto_tel.get("retry_count")
            ),
            "ledger_item_count": item_count,
            "prev_compaction_seq": payload.get("prev_compaction_seq"),
            "summary_preview": summary[:200],
            "archived": case_key in archived_keys,
        }

    def _build_summary(
        self, conn: sqlite3.Connection, days: int
    ) -> dict[str, Any]:
        now = datetime.now(UTC)
        start_dt = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
            days=days - 1
        )
        start_iso = start_dt.isoformat()
        session_lookback = (now - timedelta(days=max(90, days))).isoformat()
        archived = self._read_archive_index()
        archived_keys = set(archived.keys())

        sessions = conn.execute(
            SQL_RECENT_SESSIONS, (session_lookback,)
        ).fetchall()
        records: list[dict[str, Any]] = []
        # fork_ops copies pre-fork events with fresh event_ids but preserves
        # (seq, occurred_at, payload). Fingerprint by (seq, occurred_at, summary)
        # so inherited compactions count once. Sessions are ordered by
        # last_active DESC, so the most recently active session claims it.
        seen_fingerprints: set[tuple[int, str, str]] = set()
        archived_aliases: dict[tuple[int, str, str], list[str]] = {}
        for srow in sessions:
            sid = str(srow["session_id"])
            spec = str(srow["specialist"] or "main")
            tk = str(srow["thread_key"] or "")
            for row in conn.execute(SQL_SESSION_EPOCHS, (sid,)).fetchall():
                occurred = str(row["occurred_at"] or "")
                if occurred < start_iso:
                    break
                row_payload = _parse_json_map(row["payload_json"])
                if row_payload.get("trigger") == "clear":
                    continue
                fingerprint = (
                    int(row["seq"]),
                    occurred,
                    str(row_payload.get("summary") or ""),
                )
                alias_key = f"{sid}_{int(row['seq'])}"
                if fingerprint in seen_fingerprints:
                    if alias_key in archived_keys:
                        archived_aliases.setdefault(fingerprint, []).append(alias_key)
                    continue
                seen_fingerprints.add(fingerprint)
                if alias_key in archived_keys:
                    archived_aliases.setdefault(fingerprint, []).append(alias_key)
                rec = self._record_from_row(
                    conn, sid, spec, tk, row, archived_keys
                )
                rec["event_id"] = str(row["event_id"] or "")
                rec["fingerprint"] = fingerprint
                records.append(rec)
        for rec in records:
            fingerprint = rec.pop("fingerprint", None)
            if rec["archived"] or fingerprint is None:
                continue
            aliases = archived_aliases.get(fingerprint, ())
            if any(a in archived_keys for a in aliases):
                rec["archived"] = True

        records.sort(key=lambda r: (r["occurred_at"], r["seq"]), reverse=True)
        total = len(records)
        manual_count = sum(1 for r in records if r["trigger"] == "manual")
        total_in = sum(r["input_tokens"] for r in records)
        total_out = sum(r["output_tokens"] for r in records)
        total_cached = sum(r["cached_input_tokens"] for r in records)
        avg_duration = (
            round(sum(r["duration_ms"] for r in records) / total, 2)
            if total
            else 0.0
        )
        ratios = [r["compression_ratio"] for r in records if r["pre_tokens"] > 0]
        avg_ratio = round(sum(ratios) / len(ratios), 4) if ratios else 0.0

        by_day: dict[str, dict[str, int]] = {}
        for offset in range(days - 1, -1, -1):
            day = (now - timedelta(days=offset)).strftime("%Y-%m-%d")
            by_day[day] = {
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_input_tokens": 0,
                "count": 0,
            }
        by_spec: dict[str, dict[str, Any]] = {}
        for r in records:
            day = str(r["occurred_at"])[:10]
            if day in by_day:
                slot = by_day[day]
                slot["input_tokens"] += r["input_tokens"]
                slot["output_tokens"] += r["output_tokens"]
                slot["cached_input_tokens"] += r["cached_input_tokens"]
                slot["count"] += 1
            spec = r["specialist"]
            bucket = by_spec.setdefault(
                spec,
                {"specialist": spec, "count": 0, "input_tokens": 0, "output_tokens": 0},
            )
            bucket["count"] += 1
            bucket["input_tokens"] += r["input_tokens"]
            bucket["output_tokens"] += r["output_tokens"]

        daily = [{"day": d, **vals} for d, vals in by_day.items()]
        specialists = sorted(
            by_spec.values(),
            key=lambda x: x["input_tokens"] + x["output_tokens"],
            reverse=True,
        )
        return {
            "days": days,
            "kpi": {
                "total_count": total,
                "manual_count": manual_count,
                "auto_count": total - manual_count,
                "input_tokens": total_in,
                "output_tokens": total_out,
                "cached_input_tokens": total_cached,
                "cache_hit_rate": (
                    round(total_cached / total_in, 4) if total_in > 0 else 0.0
                ),
                "avg_duration_ms": avg_duration,
                "avg_compression_ratio": avg_ratio,
                "archived_cases": len(archived_keys),
            },
            "daily": daily,
            "specialists": specialists,
            "recent": records[:_RECENT_LIMIT],
        }

    def _archive_case(
        self,
        db_path: Path,
        sid: str,
        seq: int,
        notes: str,
        tags: list[str],
        scenario: str,
    ) -> dict[str, Any]:
        cases_dir = self._cases_dir()
        cases_dir.mkdir(parents=True, exist_ok=True)
        case_id = f"{sid}_{seq}"
        file_name = f"{case_id}.json"
        target = cases_dir / file_name
        with self._archive_lock:
            index = self._read_archive_index(strict=True)
            export_compaction_case(
                db_path,
                sid,
                seq,
                out_path=target,
                case_id=case_id,
                scenario=scenario,
                focus=notes,
            )
            size_bytes = target.stat().st_size
            now_iso = datetime.now(UTC).isoformat()
            existing = index.get(case_id)
            entry: dict[str, Any] = {
                "case_id": case_id,
                "session_id": sid,
                "seq": seq,
                "archived_at": (
                    str(existing.get("archived_at") or now_iso)
                    if existing
                    else now_iso
                ),
                "updated_at": now_iso,
                "notes": redact_secrets(notes),
                "tags": [redact_secrets(t) for t in tags],
                "file_name": file_name,
                "size_bytes": size_bytes,
                "summary_preview": redact_secrets(scenario)[:200],
            }
            index[case_id] = entry
            _atomic_write_json(
                cases_dir / "index.json", {"version": 1, "cases": index}
            )
            # Keep a ready-to-run JSONL bundle for scripts/eval_compaction.py.
            ordered = sorted(
                index.values(),
                key=lambda item: str(item.get("archived_at") or ""),
            )
            bundle: dict[str, dict[str, Any]] = {}
            jsonl_path = cases_dir / "cases.jsonl"
            try:
                existing_lines = jsonl_path.read_text(encoding="utf-8").splitlines()
            except OSError:
                existing_lines = []
            for line in existing_lines:
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                cid = str(obj.get("case_id") or "") if isinstance(obj, dict) else ""
                if cid and cid not in index:
                    bundle[cid] = obj
            for cid, obj in _iter_standalone_exports(cases_dir, set(index)).items():
                bundle.setdefault(cid, obj)
            for item in ordered:
                fname = str(item.get("file_name") or "")
                resolved = (cases_dir / fname).resolve()
                if (
                    not _CASE_ID_RE.fullmatch(fname[:-5] if fname.endswith(".json") else "")
                    or resolved.parent != cases_dir.resolve()
                ):
                    continue
                try:
                    raw = resolved.read_text(encoding="utf-8")
                    obj = json.loads(raw)
                except (OSError, ValueError):
                    continue
                if not isinstance(obj, dict):
                    continue
                cid = str(item.get("case_id") or obj.get("case_id") or "")
                if not cid:
                    continue
                obj["notes"] = redact_secrets(str(item.get("notes") or ""))
                obj["tags"] = [
                    redact_secrets(str(t))
                    for t in (item.get("tags") or [])
                    if isinstance(t, str)
                ]
                bundle[cid] = obj
            lines = [
                json.dumps(bundle[cid], ensure_ascii=False) + "\n"
                for cid in sorted(bundle)
            ]
            if lines:
                fd, tmp = tempfile.mkstemp(dir=str(cases_dir), prefix=".cases.")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fp:
                        fp.writelines(lines)
                    os.replace(tmp, cases_dir / "cases.jsonl")
                except BaseException:
                    with suppress(OSError):
                        os.unlink(tmp)
                    raise
        with self._cache_lock:
            self._cache_gen += 1
            self._cache.clear()
        return entry

    async def get_compactions(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        ledger = self._deps.ledger
        if ledger is None:
            return JSONResponse({"error": "ledger_unavailable"}, status_code=503)
        try:
            days = int(request.query_params.get("days", "30"))
        except ValueError:
            days = 30
        days = max(1, min(90, days))
        key = (str(ledger.path), days)
        now = time.monotonic()
        with self._cache_lock:
            gen = self._cache_gen
            cached = self._cache.get(key)
            if cached is not None and now - cached[0] < _CACHE_TTL_SECONDS:
                return JSONResponse(
                    cached[1], headers={"Cache-Control": CACHE_NO_CACHE}
                )
        payload = await ledger._read_fast(
            lambda conn: self._build_summary(conn, days)
        )
        with self._cache_lock:
            if self._cache_gen != gen:
                return JSONResponse(payload, headers={"Cache-Control": CACHE_NO_CACHE})
            if len(self._cache) >= 16:
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = (now, payload)
        return JSONResponse(payload, headers={"Cache-Control": CACHE_NO_CACHE})

    async def get_detail(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        ledger = self._deps.ledger
        if ledger is None:
            return JSONResponse({"error": "ledger_unavailable"}, status_code=503)
        target = _validate_target(
            request.query_params.get("session_id"),
            request.query_params.get("seq"),
        )
        if target is None:
            return JSONResponse({"error": "invalid_params"}, status_code=400)
        sid, seq = target
        archived_keys = set(self._read_archive_index().keys())

        def _load(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(SQL_SINGLE_EPOCH, (sid, seq)).fetchone()
            if row is None:
                return None
            if _parse_json_map(row["payload_json"]).get("trigger") == "clear":
                return None
            task_row = conn.execute(SQL_SESSION_TASK, (sid,)).fetchone()
            spec = str(task_row["specialist"] or "main") if task_row else "main"
            tk = str(task_row["thread_key"] or "") if task_row else ""
            rec = self._record_from_row(
                conn, sid, spec, tk, row, archived_keys
            )
            payload = _parse_json_map(row["payload_json"])
            rec["summary"] = redact_secrets(str(payload.get("summary") or ""))
            rec["ledger"] = redact_secrets(str(payload.get("ledger") or ""))
            rec["source_seqs"] = payload.get("source_seqs") or []
            rec["retained_from_seq"] = payload.get("retained_from_seq")
            return rec

        detail = await ledger._read_fast(_load)
        if detail is None:
            return JSONResponse(
                {"error": "compaction_not_found"}, status_code=404
            )
        return JSONResponse(detail, headers={"Cache-Control": CACHE_NO_CACHE})

    async def post_archive(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        ledger = self._deps.ledger
        db_path = self._db_path()
        if ledger is None or db_path is None:
            return JSONResponse({"error": "ledger_unavailable"}, status_code=503)
        raw_body, within = await _read_bounded_body(
            request, _ARCHIVE_MAX_BODY_BYTES
        )
        if not within:
            return JSONResponse(
                {"error": "payload_too_large"}, status_code=413
            )
        body, ok = _parse_json_object(raw_body)
        if not ok:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        target = _validate_target(body.get("session_id"), body.get("seq"))
        if target is None:
            return JSONResponse({"error": "invalid_params"}, status_code=400)
        sid, seq = target
        raw_notes = body.get("notes", "")
        if raw_notes is not None and not isinstance(raw_notes, str):
            return JSONResponse({"error": "invalid_params"}, status_code=400)
        notes = str(raw_notes or "").strip()[:2000]
        raw_tags = body.get("tags", [])
        if raw_tags is None:
            raw_tags = []
        if not isinstance(raw_tags, list) or any(
            not isinstance(t, str) for t in raw_tags
        ):
            return JSONResponse({"error": "invalid_params"}, status_code=400)
        tags = [t.strip()[:40] for t in raw_tags[:10] if t.strip()]

        def _check(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(SQL_SINGLE_EPOCH, (sid, seq)).fetchone()
            if row is None:
                return None
            payload = _parse_json_map(row["payload_json"])
            if payload.get("trigger") == "clear":
                return None
            return str(payload.get("summary") or "")[:200]

        preview = await ledger._read_fast(_check)
        if preview is None:
            return JSONResponse(
                {"error": "compaction_not_found"}, status_code=404
            )
        try:
            entry = await asyncio.to_thread(
                self._archive_case, db_path, sid, seq, notes, tags, preview
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(
            {"ok": True, "case": entry},
            headers={"Cache-Control": CACHE_NO_CACHE},
        )

    async def get_cases(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        cases_dir = self._cases_dir()
        index = await asyncio.to_thread(self._read_archive_index)
        items: list[dict[str, Any]] = []
        for entry in index.values():
            fname = str(entry.get("file_name") or "")
            fpath = cases_dir / fname
            try:
                resolved = fpath.resolve()
                if resolved.parent != cases_dir.resolve() or not resolved.is_file():
                    continue
                size = resolved.stat().st_size
            except OSError:
                continue
            items.append(
                {
                    "case_id": redact_secrets(str(entry.get("case_id") or "")),
                    "session_id": str(entry.get("session_id") or ""),
                    "seq": _safe_int(entry.get("seq")),
                    "archived_at": str(entry.get("archived_at") or ""),
                    "updated_at": str(entry.get("updated_at") or ""),
                    "notes": redact_secrets(str(entry.get("notes") or "")),
                    "tags": [
                        redact_secrets(str(t))
                        for t in (entry.get("tags") or [])
                        if isinstance(t, str)
                    ],
                    "summary_preview": redact_secrets(
                        str(entry.get("summary_preview") or "")
                    )[:200],
                    "file_path": str(resolved),
                    "size_bytes": size,
                }
            )
        indexed_ids = {str(e.get("case_id") or "") for e in index.values()}
        standalone = await asyncio.to_thread(
            _standalone_export_entries, cases_dir, indexed_ids
        )
        items.extend(standalone)
        items.sort(key=lambda x: x["archived_at"], reverse=True)
        jsonl_path = cases_dir / "cases.jsonl"
        report_out = cases_dir / "eval_report"
        return JSONResponse(
            {
                "cases": items,
                "cases_dir": str(cases_dir),
                "jsonl_path": str(jsonl_path),
                "cli_command": (
                    "python scripts/eval_compaction.py run "
                    f"--cases {shlex.quote(str(jsonl_path))} "
                    f"--out {shlex.quote(str(report_out))}"
                ),
            },
            headers={"Cache-Control": CACHE_NO_CACHE},
        )

    async def get_case_download(self, request: Request) -> Response:
        denied = _require_web_auth(self._deps, request)
        if denied is not None:
            return denied
        case_id = str(request.query_params.get("case_id") or "").strip()
        if not _CASE_ID_RE.fullmatch(case_id):
            return JSONResponse({"error": "invalid_params"}, status_code=400)
        cases_dir = self._cases_dir().resolve()
        target = (cases_dir / f"{case_id}.json").resolve()
        if target.parent != cases_dir or not target.is_file():
            return JSONResponse({"error": "case_not_found"}, status_code=404)
        if target.stat().st_size > _DOWNLOAD_CAP_BYTES:
            return JSONResponse({"error": "case_too_large"}, status_code=413)
        redacted = await asyncio.to_thread(_read_and_redact, target)
        return Response(
            redacted,
            media_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="{case_id}.json"',
                "Cache-Control": CACHE_NO_CACHE,
            },
        )

    def routes(self) -> list[Route]:
        return [
            Route(
                "/api/dashboard/compactions",
                self.get_compactions,
                methods=["GET"],
            ),
            Route(
                "/api/dashboard/compactions/detail",
                self.get_detail,
                methods=["GET"],
            ),
            Route(
                "/api/dashboard/compactions/archive",
                self.post_archive,
                methods=["POST"],
            ),
            Route(
                "/api/dashboard/compactions/cases",
                self.get_cases,
                methods=["GET"],
            ),
            Route(
                "/api/dashboard/compactions/cases/download",
                self.get_case_download,
                methods=["GET"],
            ),
        ]
