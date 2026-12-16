"""GitHub issues/pulls/check-runs polling and check-run aggregation for Watch."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from nika.core.file_snapshot import sha256_bytes
from nika.storage.db import NikaLedger, WatchRecord

logger = logging.getLogger(__name__)

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
CI_FAILURES = frozenset({"failure", "timed_out", "cancelled"})
CI_FAILURE_MATCH = 'conclusion in ["failure", "timed_out", "cancelled"]'
CI_SUCCESS_UNTIL = 'conclusion == "success"'
CI_DEFAULT_MAX_WAKES = 10
GITHUB_OVERLAP_SECONDS = 120

_GITHUB_MAX_PAGES = 3
_BOOKMARK_KEYS = ("event_rowid", "internal_seq", "gh_etag", "gh_since")
_GREEN_CONCLUSIONS = ("success", "skipped", "neutral")


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_iso_utc(raw: str) -> datetime:
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def poller_bookmarks(watch: WatchRecord) -> dict[str, Any]:
    raw = watch.cursor.get("_poller")
    if isinstance(raw, Mapping):
        return dict(raw)
    return {k: watch.cursor[k] for k in _BOOKMARK_KEYS if k in watch.cursor}


def _latest_runs_by_name(
    runs: Sequence[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    latest: dict[str, Mapping[str, Any]] = {}
    for run in runs:
        name = str(run.get("name") or run.get("id") or "")
        prev = latest.get(name)
        if prev is None or int(run.get("id") or 0) >= int(prev.get("id") or 0):
            latest[name] = run
    return latest


def _all_runs_green(latest: Mapping[str, Mapping[str, Any]]) -> bool:
    return all(
        str(r.get("status") or "") == "completed"
        and str(r.get("conclusion") or "") in _GREEN_CONCLUSIONS
        for r in latest.values()
    )


def aggregate_check_runs(runs: Sequence[Mapping[str, Any]]) -> str:
    """Aggregate latest run per check name: any failure > all green > pending."""
    latest = _latest_runs_by_name(runs)
    if not latest:
        return ""
    conclusions = {str(r.get("conclusion") or "") for r in latest.values()}
    if conclusions & CI_FAILURES:
        return "failure"
    return "success" if _all_runs_green(latest) else "in_progress"


def check_run_data(
    repo: str, ref: str, run: Mapping[str, Any]
) -> dict[str, Any]:
    output = run.get("output")
    summary = ""
    if isinstance(output, Mapping):
        summary = str(output.get("summary") or "")
    return {
        "repo": repo,
        "id": run["id"],
        "name": str(run.get("name") or ""),
        "status": str(run.get("status") or ""),
        "conclusion": str(run.get("conclusion") or ""),
        "html_url": str(run.get("html_url") or ""),
        "head_sha": str(run.get("head_sha") or ref),
        "summary": summary[:1000],
    }


def _github_headers(env: Mapping[str, str]) -> dict[str, str]:
    token = str(env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or "").strip()
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "nika-watch",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _pr_head_sha(pr: Any) -> str:
    if not isinstance(pr, Mapping):
        return ""
    head = pr.get("head")
    return str(head.get("sha") or "") if isinstance(head, Mapping) else ""


async def resolve_check_refs(
    client: httpx.AsyncClient,
    headers: Mapping[str, str],
    repo: str,
    spec: Mapping[str, Any],
) -> list[str]:
    explicit = str(
        spec.get("sha") or spec.get("branch") or spec.get("ref") or ""
    ).strip()
    if explicit:
        return [explicit]
    resp = await client.get(
        f"https://api.github.com/repos/{repo}/pulls",
        params={"state": "open", "per_page": 5},
        headers=dict(headers),
    )
    items = resp.json() if resp.status_code == 200 else []
    if not isinstance(items, list):
        return []
    refs = [sha for pr in items if (sha := _pr_head_sha(pr))]
    return list(dict.fromkeys(refs))[:5]


async def _record_check_runs(
    ledger: NikaLedger,
    watch: WatchRecord,
    repo: str,
    ref: str,
    runs: Sequence[Mapping[str, Any]],
) -> bool:
    inserted_any = False
    for run in runs:
        data = check_run_data(repo, ref, run)
        dedup = f"{data['head_sha']}:{run['id']}:{data['conclusion']}"
        inserted = await ledger.insert_watch_event(
            source="github",
            kind="github.check_run",
            payload={"repo": repo, "data": data},
            dedup_key=dedup,
            watch_id=watch.watch_id,
        )
        inserted_any = inserted_any or inserted
    aggregate = aggregate_check_runs(runs)
    if aggregate:
        head_sha = str(runs[-1].get("head_sha") or ref)
        await ledger.merge_watch_cursor(
            watch.watch_id,
            {"conclusion": aggregate, "head_sha": head_sha},
            allow_poller=True,
        )
    return inserted_any


async def _fetch_check_ref(
    client: httpx.AsyncClient,
    headers: Mapping[str, str],
    repo: str,
    ref: str,
    etags: dict[str, Any],
) -> list[Mapping[str, Any]]:
    key = f"{repo}:checks:{ref}"
    req_headers = dict(headers)
    if etags.get(key):
        req_headers["If-None-Match"] = str(etags[key])
    resp = await client.get(
        f"https://api.github.com/repos/{repo}/commits/{ref}/check-runs",
        params={"per_page": 50},
        headers=req_headers,
    )
    if resp.status_code != 200:
        return []
    if resp.headers.get("etag"):
        etags[key] = resp.headers["etag"]
    body = resp.json()
    runs = body.get("check_runs") if isinstance(body, Mapping) else None
    if not isinstance(runs, list):
        return []
    return [r for r in runs if isinstance(r, Mapping) and "id" in r]


async def poll_github_checks(
    ledger: NikaLedger,
    watch: WatchRecord,
    client: httpx.AsyncClient,
    headers: Mapping[str, str],
    repo: str,
    spec: Mapping[str, Any],
    etags: dict[str, Any],
) -> bool:
    inserted_any = False
    for ref in await resolve_check_refs(client, headers, repo, spec):
        valid = await _fetch_check_ref(client, headers, repo, ref, etags)
        if valid:
            inserted = await _record_check_runs(
                ledger, watch, repo, ref, valid
            )
            inserted_any = inserted_any or inserted
    return inserted_any


def _kind_page_params(kind: str, since: str, page: int) -> dict[str, Any]:
    params: dict[str, Any] = {
        "state": "all",
        "sort": "updated",
        "direction": "desc",
        "per_page": 50,
        "page": page,
    }
    if since and kind == "issues":
        since_dt = parse_iso_utc(since) - timedelta(
            seconds=GITHUB_OVERLAP_SECONDS
        )
        params["since"] = iso_utc(since_dt)
    return params


async def _insert_kind_items(
    ledger: NikaLedger,
    watch: WatchRecord,
    repo: str,
    kind: str,
    items: Sequence[Any],
    since: str,
) -> tuple[str, bool]:
    latest_seen = since
    inserted_any = False
    for item in items:
        if not isinstance(item, Mapping) or "id" not in item:
            continue
        updated = str(item.get("updated_at") or "")
        latest_seen = max(latest_seen, updated)
        digest = sha256_bytes(
            f"gh:{repo}:{kind}:{item['id']}:{updated}".encode()
        )
        inserted = await ledger.insert_watch_event(
            source="github",
            kind=f"github.{kind}",
            payload={"repo": repo, "data": dict(item)},
            dedup_key=digest,
            watch_id=watch.watch_id,
        )
        inserted_any = inserted_any or inserted
    return latest_seen, inserted_any


@dataclass
class _KindPageResult:
    items: list[Any] = field(default_factory=list)
    etag: str = ""


async def _fetch_kind_page(
    client: httpx.AsyncClient,
    headers: Mapping[str, str],
    repo: str,
    kind: str,
    since: str,
    etag: str,
    page: int,
) -> _KindPageResult:
    req_headers = dict(headers)
    if etag and page == 1:
        req_headers["If-None-Match"] = etag
    resp = await client.get(
        f"https://api.github.com/repos/{repo}/{kind}",
        params=_kind_page_params(kind, since, page),
        headers=req_headers,
    )
    if resp.status_code != 200:
        return _KindPageResult()
    items = resp.json()
    if not isinstance(items, list):
        return _KindPageResult()
    etag_out = str(resp.headers.get("etag") or "")
    return _KindPageResult(items=items, etag=etag_out)


async def poll_github_kind(
    ledger: NikaLedger,
    watch: WatchRecord,
    client: httpx.AsyncClient,
    headers: Mapping[str, str],
    repo: str,
    kind: str,
    cursor_key: str,
    etags: dict[str, Any],
    sinces: dict[str, Any],
) -> bool:
    etag = str(etags.get(cursor_key) or "")
    since = str(sinces.get(cursor_key) or "")
    newest = since
    inserted_any = False
    for page in range(1, _GITHUB_MAX_PAGES + 1):
        result = await _fetch_kind_page(
            client, headers, repo, kind, since, etag, page
        )
        if page == 1 and result.etag:
            etags[cursor_key] = result.etag
        if not result.items:
            break
        newest, inserted = await _insert_kind_items(
            ledger, watch, repo, kind, result.items, newest
        )
        inserted_any = inserted_any or inserted
        if len(result.items) < 50:
            break
    if newest:
        sinces[cursor_key] = newest
    return inserted_any


async def _poll_one_kind(
    ledger: NikaLedger,
    watch: WatchRecord,
    client: httpx.AsyncClient,
    headers: Mapping[str, str],
    repo: str,
    kind: str,
    spec: Mapping[str, Any],
    etags: dict[str, Any],
    sinces: dict[str, Any],
) -> bool:
    if kind == "checks":
        return await poll_github_checks(
            ledger, watch, client, headers, repo, spec, etags
        )
    return await poll_github_kind(
        ledger,
        watch,
        client,
        headers,
        repo,
        kind,
        f"{repo}:{kind}",
        etags,
        sinces,
    )


def _github_kinds(spec: Mapping[str, Any]) -> list[str]:
    return [
        str(k)
        for k in (spec.get("kinds") or ("issues", "pulls"))
        if str(k) in ("issues", "pulls", "checks")
    ]


def _valid_github_spec(watch: WatchRecord) -> tuple[Mapping[str, Any], str]:
    spec = watch.wake_spec.get("github")
    if not isinstance(spec, Mapping):
        return {}, ""
    repo = str(spec.get("repo") or "").strip()
    return (spec, repo) if REPO_RE.fullmatch(repo) else ({}, "")


async def _poll_kinds(
    ledger: NikaLedger,
    watch: WatchRecord,
    client: httpx.AsyncClient,
    headers: Mapping[str, str],
    repo: str,
    spec: Mapping[str, Any],
    etags: dict[str, Any],
    sinces: dict[str, Any],
) -> bool:
    inserted_any = False
    for kind in _github_kinds(spec):
        inserted = await _poll_one_kind(
            ledger, watch, client, headers, repo, kind, spec, etags, sinces
        )
        inserted_any = inserted_any or inserted
    return inserted_any


async def _save_github_bookmarks(
    ledger: NikaLedger,
    watch: WatchRecord,
    etags: dict[str, Any],
    sinces: dict[str, Any],
) -> None:
    bookmarks = poller_bookmarks(watch)
    bookmarks["gh_etag"] = etags
    bookmarks["gh_since"] = sinces
    await ledger.merge_watch_cursor(
        watch.watch_id, {"_poller": bookmarks}, allow_poller=True
    )


async def poll_github_watch(
    ledger: NikaLedger,
    watch: WatchRecord,
    *,
    http_client: httpx.AsyncClient | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Poll configured GitHub kinds and persist cursor bookmarks on change."""
    spec, repo = _valid_github_spec(watch)
    if not repo:
        return
    bookmarks = poller_bookmarks(watch)
    etags = dict(bookmarks.get("gh_etag") or {})
    sinces = dict(bookmarks.get("gh_since") or {})
    orig = (dict(etags), dict(sinces))
    headers = _github_headers(env if env is not None else os.environ)
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=10.0)
    try:
        inserted = await _poll_kinds(
            ledger, watch, client, headers, repo, spec, etags, sinces
        )
        if inserted or (etags, sinces) != orig:
            await _save_github_bookmarks(ledger, watch, etags, sinces)
    except httpx.HTTPError as exc:
        logger.warning("Watch %s GitHub poll failed: %s", watch.watch_id, exc)
    finally:
        if owns_client:
            await client.aclose()
