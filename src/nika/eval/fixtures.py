"""In-process contract servers and temporary fixtures for tests and evals.

Spec / Ownership:
- Isolated from production runtime modules so production packages carry zero
  mock servers or test-seeding helpers.
- Houses LocalPocketContractServer (ASGI Pocket contract stub),
  InMemoryFeishuDocStore (read-back test double), and init_git_repo.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from pathlib import Path
from typing import Any

import httpx

from ..wiki import git_head_sha


def init_git_repo(root: Path, files: Mapping[str, str]) -> str:
    """Initialize a temporary Git repo seeded with files; return HEAD SHA."""
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    with (root / ".git" / "config").open("a", encoding="utf-8") as cfg_fp:
        cfg_fp.write(
            "\n[user]\n\temail = nika-sandbox@example.com\n"
            "\tname = Nika Sandbox\n"
        )
    for rel, body in files.items():
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(body, encoding="utf-8")
    subprocess.run(
        ["git", "add", "."],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-m",
            "seed",
        ],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return git_head_sha(root)


async def close_eval_resources(*resources: Any) -> None:
    """Close mixed async/sync resources in order, preserving first failure."""
    first_exc: BaseException | None = None
    for res in resources:
        if res is None:
            continue
        try:
            close_fn = getattr(res, "aclose", None) or getattr(
                res, "close", None
            )
            if callable(close_fn):
                out = close_fn()
                if hasattr(out, "__await__"):
                    await out
        except BaseException as exc:
            if first_exc is None:
                first_exc = exc
    if first_exc is not None:
        raise first_exc


class InMemoryFeishuDocStore:
    """In-memory FeishuDocTransport fixture supporting simulated write drops."""

    def __init__(self, docs: Mapping[str, str] | None = None) -> None:
        self._docs: dict[str, str] = dict(docs or {})
        self._drop = False

    def drop_writes(self) -> None:
        """Simulate silent write loss to test mandatory read-back detection."""
        self._drop = True

    async def read_doc(self, doc_token: str) -> str:
        if doc_token not in self._docs:
            raise KeyError(f"Document not found: {doc_token}")
        return self._docs[doc_token]

    async def write_doc(self, doc_token: str, markdown: str) -> None:
        if doc_token not in self._docs:
            raise KeyError(f"Document not found: {doc_token}")
        if not self._drop:
            self._docs[doc_token] = markdown


def _events_overlap(items: list[dict[str, Any]]) -> bool:
    ordered = sorted(items, key=lambda e: str(e["start_hhmm"]))
    pairs = zip(ordered, ordered[1:], strict=False)
    return any(str(a["end_hhmm"]) > str(b["start_hhmm"]) for a, b in pairs)


class LocalPocketContractServer:
    """In-process ASGI Pocket contract server for integration tests & evals."""

    def __init__(self, *, agent_token: str) -> None:
        self._token = agent_token
        self.events: dict[str, dict[str, Any]] = {}
        self.todos: dict[str, dict[str, Any]] = {}
        self.deliveries: dict[str, dict[str, Any]] = {}
        self.rpc_calls: list[tuple[str, dict[str, Any]]] = []
        self._idempotency: dict[
            tuple[str, str], tuple[str, dict[str, Any]]
        ] = {}

    def seed_event(
        self,
        event_id: str,
        event_date: str,
        slot: tuple[str, str, str],
    ) -> None:
        start_hhmm, end_hhmm, title = slot
        self.events[event_id] = {
            "event_id": event_id,
            "event_date": event_date,
            "start_hhmm": start_hhmm,
            "end_hhmm": end_hhmm,
            "title": title,
        }

    def seed_todo(
        self,
        todo_id: str,
        text: str,
        *,
        locked: bool = False,
    ) -> None:
        self.todos[todo_id] = {
            "todo_id": todo_id,
            "text": text,
            "done": False,
            "locked": locked,
        }

    def seed_delivery(
        self,
        delivery_id: str,
        callback_token: str,
        status: str = "DISPATCHING",
    ) -> None:
        self.deliveries[delivery_id] = {
            "delivery_id": delivery_id,
            "callback_token": callback_token,
            "status": status,
            "result_summary": None,
        }

    def asgi_transport(self) -> httpx.ASGITransport:
        return httpx.ASGITransport(app=self._asgi_app)

    async def _asgi_app(
        self,
        scope: MutableMapping[str, Any],
        receive: Callable[[], Awaitable[MutableMapping[str, Any]]],
        send: Callable[[MutableMapping[str, Any]], Awaitable[None]],
    ) -> None:
        msg = await receive()
        raw_body = msg.get("body", b"")
        body: dict[str, Any] = json.loads(raw_body.decode()) if raw_body else {}
        headers = {
            k.decode().lower(): v.decode() for k, v in scope.get("headers", [])
        }
        status, resp_obj = self._dispatch_http(
            str(scope.get("path", "")), headers.get("authorization", ""), body
        )
        encoded = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": encoded})

    def _dispatch_http(
        self, path: str, auth: str, body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        if path == "/healthz":
            return 200, {"status": "ok"}
        if path.startswith("/v1/deliveries/") and path.endswith("/result"):
            did = path.split("/")[3]
            return self._handle_delivery_result(did, auth, body)
        if path.startswith("/v1/rpc/"):
            if auth != f"Bearer {self._token}":
                return (
                    401,
                    {"error": {"code": "UNAUTHORIZED", "message": "bad token"}},
                )
            return self._handle_rpc(path[len("/v1/rpc/") :], body)
        return 404, {"error": {"code": "NOT_FOUND", "message": path}}

    def _handle_delivery_result(
        self, did: str, auth: str, body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        rec = self.deliveries.get(did)
        if rec is None or auth != f"Bearer {rec['callback_token']}":
            return (
                401,
                {"error": {"code": "UNAUTHORIZED", "message": "bad cbk"}},
            )
        if rec["status"] in ("CANCELLED", "EXPIRED"):
            code = f"DELIVERY_{rec['status']}"
            return 409, {"error": {"code": code, "message": "stale delivery"}}
        rec["status"] = "COMPLETED"
        rec["result_summary"] = body.get("result_summary", "")
        return 200, {"data": {"delivery_id": did, "status": "COMPLETED"}}

    def _handle_rpc(
        self, method: str, body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        params: dict[str, Any] = dict(body.get("params") or {})
        self.rpc_calls.append((method, params))
        req_id = str(body.get("request_id", ""))
        p_hash = hashlib.sha256(
            json.dumps(params, sort_keys=True).encode()
        ).hexdigest()
        if req_id and (method, req_id) in self._idempotency:
            prev_hash, prev_resp = self._idempotency[(method, req_id)]
            if prev_hash != p_hash:
                return (
                    409,
                    {
                        "error": {
                            "code": "IDEMPOTENCY_CONFLICT",
                            "message": "mismatch",
                        }
                    },
                )
            return 200, prev_resp
        status, out = self._exec_rpc_method(method, params)
        if status == 200 and req_id:
            self._idempotency[(method, req_id)] = (p_hash, out)
        return status, out

    def _exec_rpc_method(
        self, method: str, params: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        if method == "event.list":
            s_d = str(params.get("start_date", "0000-00-00"))
            e_d = str(params.get("end_date", "9999-99-99"))
            items = [
                e
                for e in self.events.values()
                if s_d <= str(e["event_date"]) <= e_d
            ]
            return 200, {
                "data": {
                    "events": items,
                    "has_conflict": _events_overlap(items),
                }
            }
        if method == "event.set":
            req_keys = ("event_date", "start_hhmm", "end_hhmm", "title")
            if not all(isinstance(params.get(k), str) for k in req_keys):
                return 400, {
                    "error": {
                        "code": "INVALID_PARAMS",
                        "message": (
                            "event.set requires event_date, start_hhmm, "
                            "end_hhmm, title"
                        ),
                    }
                }
            eid = str(params.get("event_id") or f"ev_{len(self.events) + 1}")
            self.events[eid] = {
                "event_id": eid,
                "event_date": params["event_date"],
                "start_hhmm": params["start_hhmm"],
                "end_hhmm": params["end_hhmm"],
                "title": params["title"],
            }
            return 200, {"data": self.events[eid]}
        if method == "todo.list":
            return 200, {"data": {"todos": list(self.todos.values())}}
        if method in ("todo.toggle", "todo.set", "todo.delete"):
            return self._mutate_todo(method, params)
        return 400, {"error": {"code": "BAD_METHOD", "message": method}}

    def _mutate_todo(
        self, method: str, params: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        tid = str(params.get("todo_id") or f"td_{len(self.todos) + 1}")
        existing = self.todos.get(tid)
        if method in ("todo.toggle", "todo.delete") and (
            not params.get("todo_id") or existing is None
        ):
            return 404, {
                "error": {
                    "code": "NOT_FOUND",
                    "message": f"Todo '{tid}' was not found",
                }
            }
        if existing is not None and existing.get("locked"):
            return 409, {
                "error": {
                    "code": "CLOUD_LOCKED",
                    "message": f"Todo '{tid}' is locked on phone device",
                }
            }
        if method == "todo.delete":
            self.todos.pop(tid, None)
            return 200, {"data": {"deleted": tid}}
        if method == "todo.toggle" and existing is not None:
            existing["done"] = not bool(existing["done"])
            return 200, {"data": existing}
        self.todos[tid] = {
            "todo_id": tid,
            "text": str(params.get("text", "")),
            "done": bool(params.get("done", False)),
            "locked": False,
        }
        return 200, {"data": self.todos[tid]}
