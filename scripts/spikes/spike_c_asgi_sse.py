"""Spike C: Starlette+uvicorn behind HTTPS proxy, cookie auth, SSE resume, >1MiB upload."""

from __future__ import annotations

import asyncio
import hmac
import json
import secrets
import socket
import sys
import threading
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _build_app() -> tuple[Starlette, list[dict[str, Any]], asyncio.Event]:
    password = "spike-secret-pass"
    valid_tokens: set[str] = set()
    failures: dict[str, list[float]] = {}
    events: list[dict[str, Any]] = []
    wakeup = asyncio.Event()

    def _is_https(request: Request) -> bool:
        proto = request.headers.get("x-forwarded-proto", "").lower()
        return proto == "https" or request.url.scheme == "https"

    def _authed(request: Request) -> bool:
        tok = request.cookies.get("nika_session", "")
        return bool(tok) and any(hmac.compare_digest(tok, v) for v in valid_tokens)

    async def login(request: Request) -> Response:
        client_ip = request.headers.get("x-forwarded-for", "127.0.0.1")
        now = time.monotonic()
        recent = [t for t in failures.get(client_ip, []) if now - t < 60.0]
        if len(recent) >= 3:
            return JSONResponse({"error": "rate_limited"}, status_code=429)
        body = await request.json()
        supplied = str(body.get("password", ""))
        if not hmac.compare_digest(supplied, password):
            recent.append(now)
            failures[client_ip] = recent
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        failures.pop(client_ip, None)
        token = secrets.token_urlsafe(24)
        valid_tokens.add(token)
        resp = JSONResponse({"ok": True})
        resp.set_cookie(
            "nika_session",
            token,
            httponly=True,
            secure=_is_https(request),
            samesite="lax",
        )
        return resp

    async def stream(request: Request) -> Response:
        if not _authed(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        raw_last = request.headers.get("last-event-id") or request.query_params.get(
            "after_seq", "0"
        )
        cursor = int(raw_last) if str(raw_last).isdigit() else 0
        limit = int(request.query_params.get("limit", "3"))

        async def _gen() -> AsyncIterator[bytes]:
            sent = 0
            yield b": ping\n\n"
            idx = cursor
            while sent < limit:
                while idx < len(events) and sent < limit:
                    ev = events[idx]
                    idx += 1
                    sent += 1
                    chunk = f"id: {ev['seq']}\ndata: {json.dumps(ev)}\n\n"
                    yield chunk.encode("utf-8")
                if sent >= limit:
                    break
                wakeup.clear()
                try:
                    await asyncio.wait_for(wakeup.wait(), timeout=0.5)
                except TimeoutError:
                    yield b": ping\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    async def upload(request: Request) -> Response:
        if not _authed(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        form = await request.form()
        file_obj = form["file"]
        content = await file_obj.read()  # type: ignore[union-attr]
        return JSONResponse({"bytes": len(content)})

    app = Starlette(
        routes=[
            Route("/auth/login", login, methods=["POST"]),
            Route("/api/stream", stream, methods=["GET"]),
            Route("/api/upload", upload, methods=["POST"]),
        ]
    )
    return app, events, wakeup


async def _run_spike() -> dict[str, Any]:
    port = _free_port()
    app, events, wakeup = _build_app()
    for seq in range(1, 4):
        events.append({"seq": seq, "text": f"chunk-{seq}"})

    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="error", lifespan="off"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{port}"
    async with httpx.AsyncClient(base_url=base, timeout=5.0) as client:
        for _ in range(30):
            try:
                r0 = await client.get("/api/stream")
                break
            except httpx.ConnectError:
                await asyncio.sleep(0.05)
        else:
            raise RuntimeError("uvicorn failed to bind")

        unauth_status = r0.status_code

        # Brute-force 3 wrong passwords -> 4th must be 429.
        bf_codes: list[int] = []
        for _ in range(4):
            r_bad = await client.post(
                "/auth/login",
                json={"password": "wrong"},
                headers={"X-Forwarded-For": "203.0.113.10"},
            )
            bf_codes.append(r_bad.status_code)

        # Valid login behind HTTPS reverse proxy -> Secure + HttpOnly cookie.
        r_ok = await client.post(
            "/auth/login",
            json={"password": "spike-secret-pass"},
            headers={
                "X-Forwarded-For": "203.0.113.11",
                "X-Forwarded-Proto": "https",
            },
        )
        set_cookie = r_ok.headers.get("set-cookie", "")
        cookie_val = r_ok.cookies.get("nika_session") or ""

        # Connect SSE, read seq 1..3.
        part1: list[int] = []
        async with client.stream(
            "GET",
            "/api/stream?limit=3",
            cookies={"nika_session": cookie_val},
        ) as resp1:
            async for line in resp1.aiter_lines():
                if line.startswith("id: "):
                    part1.append(int(line[4:]))

        # While disconnected, publish seq 4..6.
        for seq in range(4, 7):
            events.append({"seq": seq, "text": f"chunk-{seq}"})
        wakeup.set()

        # Reconnect with Last-Event-ID: 3 -> must receive exactly 4, 5, 6.
        part2: list[int] = []
        async with client.stream(
            "GET",
            "/api/stream?limit=3",
            headers={"Last-Event-ID": "3"},
            cookies={"nika_session": cookie_val},
        ) as resp2:
            async for line in resp2.aiter_lines():
                if line.startswith("id: "):
                    part2.append(int(line[4:]))

        # Upload 1.5 MiB binary payload (exceeds old h11 1 MiB cap).
        payload_bytes = b"A" * (1_500_000)
        r_up = await client.post(
            "/api/upload",
            files={"file": ("sample.bin", payload_bytes, "application/octet-stream")},
            cookies={"nika_session": cookie_val},
        )
        upload_bytes = int(r_up.json().get("bytes", 0))

    server.should_exit = True
    thread.join(timeout=3.0)

    return {
        "spike": "C_asgi_cookie_sse_upload",
        "unauth_returns_401": unauth_status == 401,
        "brute_force_codes": bf_codes,
        "brute_force_locked_429": bf_codes[-1] == 429,
        "proxy_https_sets_secure_httponly": (
            "secure" in set_cookie.lower() and "httponly" in set_cookie.lower()
        ),
        "sse_initial_seqs": part1,
        "sse_resumed_seqs": part2,
        "sse_zero_loss": part1 == [1, 2, 3] and part2 == [4, 5, 6],
        "upload_over_1mib_ok": upload_bytes == len(payload_bytes),
    }


def _main() -> int:
    report = asyncio.run(_run_spike())
    print(json.dumps(report, ensure_ascii=False, indent=2))
    all_ok = all(
        [
            report["unauth_returns_401"],
            report["brute_force_locked_429"],
            report["proxy_https_sets_secure_httponly"],
            report["sse_zero_loss"],
            report["upload_over_1mib_ok"],
        ]
    )
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(_main())
