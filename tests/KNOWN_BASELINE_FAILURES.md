# Known Full-Suite Baseline Failures & Environment Constraints

Baseline commit: `d85abb47a601` (and ancestor `5e5ff05`), observed on macOS
(Darwin arm64, Python 3.11) in an isolated worktree under
`/Users/user/.nika/worktrees/harness-refactor-pr1`.
None of these tests are skipped, xfailed, or modified by this PR; they are
archived here so environment noise is separated from PR1 regressions.

## Environment-dependent baseline failures (macOS / worktree / missing tools)

| Test node ID | Observed signature | Environment root cause |
|---|---|---|
| `tests/test_btw_mode.py` (`test_readonly_guard_rejects_brace_expansion_outside_single_quotes`) | `validate_readonly_operands(...)` returns `False` | Plan read-only guard rejects any path containing a `.nika` path component; the PR1 worktree lives at `/Users/user/.nika/worktrees/...`. Passes when `cwd`/root is outside `~/.nika` (verified on `/Users/user/nika`). |
| `tests/test_plan_mode.py::test_plan_mode_bypass_matrix_blocks_all_mutations` | `rg: FileNotFoundError` | `register_workspace_tools` defaults sanitized tool `PATH` to `/usr/bin:/bin`; `rg` is installed at `~/.local/bin/rg`, not `/usr/bin`. |
| `tests/test_skill_manage.py::test_git_clone_cancel_with_silent_upstream_no_hang_or_leak` | `FileNotFoundError: /proc/self/fd` | Linux-only `/proc/self/fd` fd-leak probe; macOS has no `/proc`. |
| `tests/test_p2_*.py` / `test_foundation_config.py` (`test_p2_broken_user_override_keeps_builtin_active`) | `S_ISDIR(os.lstat('/etc').st_mode)` is `False` | On macOS `/etc` is a symlink to `private/etc`; test asserts `/etc` is a real directory. |
| `tests/test_web_workspace.py::test_app_escape_layering_cmd_p_gate_and_mobile_drawer_cleanup` | `ENOENT /root/.cache/nika-pr-review/src/nika/static/app.js` | Hardcoded Linux container path `/root/.cache/nika-pr-review/...` in the test. |
| `tests/test_foundation_config.py::test_check_config_allows_workspace_paths_outside_home` | `Permission denied: '/private/var/folders/nika-outside-att'` | Pre-existing non-writable macOS temp path `/private/var/folders/nika-outside-att` outside isolated `HOME`. |
| `tests/test_skill_manage.py::test_real_git_clone_via_pinned_connect_proxy` | Error text lacks `'certificate'` (`LibreSSL ... block type is not 01`) | Offline TLS failure message from macOS LibreSSL differs from OpenSSL wording asserted by the test. |
| `tests/test_skill_manage.py::test_git_dns_rebinding_never_dials_second_answer` | `OSError: [Errno 49] Can't assign requested address` | Secondary loopback address (`127.0.0.2`) not aliased on default macOS `lo0`. |
| `tests/test_prop_*.py` (`test_prop_skill_malicious_archives_and_paths_never_escape`) | `IndexError: string index out of range` (empty zip entry name) | `zipfile` handling of an empty archive filename on Python 3.11.18/macOS. |

## Timing-sensitive / slow baseline failures

| Test node ID | Observed signature | Notes |
|---|---|---|
| `tests/test_custom_specialists.py::test_dynamic_peer_enums_and_custom_specialist_dispatch` | `assert False` (async completion assumption) | Reproduced on PR2 base `22af481` as well; fails solo in ~4s. |
| `tests/test_dispatch_autodetach_issue72.py::test_r1_running_long_ttft_exceeds_sync_budget_detaches_once` | `assert 'async_fallback=true' in 'ASYNC_DONE:...'` + leaked child task at teardown | Timing race between simulated long TTFT budget and immediate scripted provider completion; also seen under concurrent full-suite load. |
| `tests/test_p1_stream_coalesce.py::test_t4b_flush_cancel_drainer_zero_unfinished_and_no_deadlock` (on `5e5ff05`) | `_wait_pending_deltas must surface cancelled drainer` | Old version relied on `await asyncio.sleep(0.01)` to catch the coalesce window; `d85abb4` replaced it with event synchronization (`parked`/`close_started`). |
| `tests/test_rsi_eval.py::test_comm_harness_separates_agent_and_user_turns` | Runs ~420s, then `assert 1 == 2` (turn count) | Slow harness integration test (~7 min wall time) failing on baseline; not modified by PR1. |
| `tests/test_dashboard.py::test_dashboard_api_aggregates_redaction_and_index_plans` | `p95=27.89ms < 25ms` under full-suite CPU load | Wall-clock latency micro-benchmark; passes solo in <1s. |
| `tests/test_p2_thread_store.py::test_r1_history_agents_share_pinned_snapshot_and_read_off_loop` | `tick_max=0.058s < 0.05s` under full-suite CPU load | Event-loop tick latency micro-benchmark; passes solo in <1s. |
| `tests/test_skill_manage.py::test_pinned_proxy_enforces_total_transfer_cap` (teardown) | Leaked `_flood_upstream` background task at teardown | Companion flood coroutine left running when `test_real_git_clone_via_pinned_connect_proxy` fails on LibreSSL wording. |
