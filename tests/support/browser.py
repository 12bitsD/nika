"""Locate and launch a local Chromium/Chrome binary for headless CDP tests."""

from __future__ import annotations

import contextlib
import functools
import os
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

_MAC_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)


def _runs_as_browser(binary: str) -> bool:
    """Reject non-functional wrappers (e.g. Ubuntu's chromium-browser snap stub)."""
    try:
        proc = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    out = (proc.stdout + proc.stderr).lower()
    return proc.returncode == 0 and ("chrom" in out)


@functools.lru_cache(maxsize=1)
def chromium_bin() -> str | None:
    """Return a working Chromium/Chrome binary path, or None when unavailable."""
    candidates: list[str] = []
    env_bin = os.environ.get("CHROMIUM_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)
    for name in ("chromium", "google-chrome", "google-chrome-stable", "chromium-browser"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    candidates.extend(_MAC_CANDIDATES)
    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if (
            Path(candidate).is_file()
            and os.access(candidate, os.X_OK)
            and _runs_as_browser(candidate)
        ):
            return candidate
    return None


def spawn_chromium(
    profile: Path,
    *,
    window_size: str | None = None,
    timeout_sec: float = 20.0,
    extra_args: tuple[str, ...] = (),
) -> tuple[subprocess.Popen[str], str]:
    """Launch headless Chromium on an OS-assigned port and await DevTools readiness.

    Returns `(proc, browser_ws_url)`. On startup failure, kills the process group
    and raises RuntimeError including Chromium's stderr tail.
    """
    binary = chromium_bin()
    if binary is None:
        raise RuntimeError("headless Chromium/Chrome binary not found")
    profile.mkdir(parents=True, exist_ok=True)
    args = [
        binary,
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--remote-debugging-port=0",
        f"--user-data-dir={profile}",
    ]
    if window_size:
        args.append(f"--window-size={window_size}")
    args.extend(extra_args)
    args.append("about:blank")
    proc = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    tail: deque[str] = deque(maxlen=40)
    found: list[str] = []
    ready = threading.Event()

    def _read_stderr() -> None:
        assert proc.stderr is not None
        for raw in proc.stderr:
            tail.append(raw.rstrip())
            if "DevTools listening on " in raw:
                found.append(raw.split("DevTools listening on ", 1)[1].strip())
                ready.set()

    reader = threading.Thread(target=_read_stderr, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if ready.wait(timeout=0.1):
            reader.join(timeout=1.0)
            return proc, found[0]
        if proc.poll() is not None:
            break
    reader.join(timeout=1.0)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
    stderr_tail = "\n".join(tail)[-1500:]
    raise RuntimeError(
        f"Chromium DevTools endpoint did not come up within {timeout_sec}s "
        f"(binary={binary}, exit={proc.returncode}); stderr:\n{stderr_tail}"
    )
