"""Spike D: Colima persistent Docker sandbox latency, mounts, isolation & recovery."""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

IMAGE = "python:3.11-slim-bookworm"


def _docker(args: list[str], timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _start_persistent(
    name: str, workspace_root: Path, attachments_root: Path
) -> subprocess.CompletedProcess[str]:
    return _docker(
        [
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--add-host=host.docker.internal:host-gateway",
            "-v",
            f"{workspace_root}:/workspace:rw",
            "-v",
            f"{attachments_root}:/attachments:ro",
            IMAGE,
            "sleep",
            "infinity",
        ]
    )


def _main() -> int:
    cname = f"nika-spike-d-{os.getpid()}"
    # Colima virtiofs mounts $HOME into the VM (not /var/folders); place spike dir under ~/.nika.
    base_tmp = Path("~/.nika/.spike_tmp").expanduser()
    base_tmp.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="nika-spike-d-", dir=base_tmp) as tmp_str:
        tmp = Path(tmp_str)
        ws = tmp / "projects"
        (ws / "repo_a").mkdir(parents=True)
        (ws / "repo_b").mkdir(parents=True)
        (ws / "repo_a" / "README.md").write_text("repo_a\n", encoding="utf-8")
        (ws / "repo_b" / "README.md").write_text("repo_b\n", encoding="utf-8")

        att = tmp / "attachments"
        att.mkdir(parents=True)
        (att / "note.txt").write_text("from_host\n", encoding="utf-8")

        secret_dir = tmp / "host_secrets"
        secret_dir.mkdir(parents=True)
        (secret_dir / "token.txt").write_text("do_not_expose\n", encoding="utf-8")

        try:
            start_res = _start_persistent(cname, ws, att)
            if start_res.returncode != 0:
                print(
                    json.dumps(
                        {"spike": "D_colima_sandbox", "start_error": start_res.stderr},
                        indent=2,
                    )
                )
                return 1

            # 1. Measure 10 docker exec latencies.
            latencies_ms: list[float] = []
            for _ in range(10):
                t0 = time.perf_counter()
                r = _docker(["exec", cname, "echo", "ok"])
                latencies_ms.append(round((time.perf_counter() - t0) * 1000, 1))
                if r.returncode != 0:
                    raise RuntimeError(f"exec failed: {r.stderr}")
            sorted_lat = sorted(latencies_ms)
            p95_ms = sorted_lat[max(0, int(len(sorted_lat) * 0.95) - 1)]

            # 2. Multi-repo cwd switching & host file visibility / UID mapping.
            r_a = _docker(
                ["exec", "-w", "/workspace/repo_a", cname, "sh", "-c", "cat README.md && echo made_in_box > out.txt"]
            )
            r_b = _docker(["exec", "-w", "/workspace/repo_b", cname, "cat", "README.md"])
            host_out = (ws / "repo_a" / "out.txt")
            host_sees_write = host_out.is_file() and host_out.read_text(encoding="utf-8").strip() == "made_in_box"
            host_writable = False
            if host_sees_write:
                host_out.write_text("host_edited\n", encoding="utf-8")
                host_writable = host_out.read_text(encoding="utf-8").strip() == "host_edited"

            # 3. :ro mount enforcement on /attachments.
            r_ro_read = _docker(["exec", cname, "cat", "/attachments/note.txt"])
            r_ro_write = _docker(
                ["exec", cname, "sh", "-c", "echo bad > /attachments/bad.txt"]
            )

            # 4. Unmounted host secret & ~/.ssh invisibility.
            r_sec = _docker(
                [
                    "exec",
                    cname,
                    "sh",
                    "-c",
                    f"test -e {secret_dir / 'token.txt'} || test -e /root/.ssh",
                ]
            )

            # 5. host.docker.internal resolution inside container.
            r_host = _docker(
                [
                    "exec",
                    cname,
                    "python3",
                    "-c",
                    "import socket; print(socket.gethostbyname('host.docker.internal'))",
                ]
            )

            # 6. Ephemeral --network=none container blocks outbound network.
            r_netnone = _docker(
                [
                    "run",
                    "--rm",
                    "--network=none",
                    IMAGE,
                    "python3",
                    "-c",
                    "import socket; s=socket.create_connection(('1.1.1.1', 53), 1)",
                ]
            )

            # 7. Crash & auto-recovery check.
            _docker(["kill", cname])
            time.sleep(0.3)
            dead_check = _docker(["exec", cname, "echo", "alive"])
            restart_res = _start_persistent(cname, ws, att)
            recovered_exec = _docker(["exec", cname, "echo", "recovered"])

            report: dict[str, Any] = {
                "spike": "D_colima_sandbox",
                "image": IMAGE,
                "exec_latency_ms": {
                    "samples": latencies_ms,
                    "median": round(statistics.median(latencies_ms), 1),
                    "p95": p95_ms,
                },
                "multi_repo_cwd_ok": (
                    r_a.returncode == 0
                    and "repo_a" in r_a.stdout
                    and r_b.returncode == 0
                    and "repo_b" in r_b.stdout
                ),
                "host_sees_and_edits_container_write": host_sees_write and host_writable,
                "ro_mount_read_ok": r_ro_read.returncode == 0
                and "from_host" in r_ro_read.stdout,
                "ro_mount_write_blocked": r_ro_write.returncode != 0
                and "read-only" in r_ro_write.stderr.lower(),
                "unmounted_secrets_invisible": r_sec.returncode != 0,
                "host_docker_internal_ip": r_host.stdout.strip()
                if r_host.returncode == 0
                else "",
                "network_none_blocks_egress": r_netnone.returncode != 0,
                "crash_and_auto_recover_ok": (
                    dead_check.returncode != 0
                    and restart_res.returncode == 0
                    and recovered_exec.returncode == 0
                    and recovered_exec.stdout.strip() == "recovered"
                ),
            }
            print(json.dumps(report, ensure_ascii=False, indent=2))
            ok = all(
                [
                    report["multi_repo_cwd_ok"],
                    report["host_sees_and_edits_container_write"],
                    report["ro_mount_read_ok"],
                    report["ro_mount_write_blocked"],
                    report["unmounted_secrets_invisible"],
                    bool(report["host_docker_internal_ip"]),
                    report["network_none_blocks_egress"],
                    report["crash_and_auto_recover_ok"],
                ]
            )
            return 0 if ok else 1
        finally:
            _docker(["rm", "-f", cname])


if __name__ == "__main__":
    sys.exit(_main())
