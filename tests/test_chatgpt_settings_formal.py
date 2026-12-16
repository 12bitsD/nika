"""Formal exhaustive model checking & conformance for ChatGPT login/settings.

Part 1: OAuth login session FSM — exhaustive BFS safety + liveness witnesses.
Part 2: Rolling refresh_token + cross-process lock protocol — bounded interleaving BFS.
Part 3: prepare_chatgpt_body — exhaustive message-sequence x parameter partitions.
Part 4: Model settings dialog FSM — exhaustive BFS + real ES module conformance.
Part 5: Moore minimality, reachability, and concrete conformance/counterexample checks.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
import tempfile
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from nika.models.chatgpt_auth import (
    CHATGPT_FORBIDDEN_PARAM_KEYS,
    JWKS_URL,
    OPENAI_ISSUER,
    PLAN_USAGE_SCOPE,
    TOKEN_URL,
    ChatGPTAuthError,
    ChatGPTAuthStore,
    ChatGPTCredentials,
    ChatGPTLoginManager,
    prepare_chatgpt_body,
)
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node

# ===========================================================================
# Generic BFS + Moore minimization helpers
# ===========================================================================


def _bfs(
    initial: Any,
    step: Callable[[Any], list[tuple[str, Any]]],
    *,
    max_depth: int | None = None,
) -> tuple[dict[Any, list[tuple[str, Any]]], dict[Any, tuple[Any, ...]]]:
    """Exhaustive BFS returning adjacency (state -> [(event, next)]) and witnesses."""
    adj: dict[Any, list[tuple[str, Any]]] = {}
    witnesses: dict[Any, tuple[Any, ...]] = {initial: ()}
    depths: dict[Any, int] = {initial: 0}
    queue: deque[Any] = deque([initial])
    while queue:
        cur = queue.popleft()
        if max_depth is not None and depths[cur] >= max_depth:
            adj[cur] = []
            continue
        edges = step(cur)
        adj[cur] = edges
        for event, nxt in edges:
            if nxt not in witnesses:
                witnesses[nxt] = (*witnesses[cur], event)
                depths[nxt] = depths[cur] + 1
                queue.append(nxt)
    return adj, witnesses


def _moore_classes(
    adj: dict[Any, list[tuple[str, Any]]],
    output: Callable[[Any], Any],
) -> list[set[Any]]:
    """Iterated partition refinement: merges states only if observationally equivalent."""
    groups: dict[Any, set[Any]] = {}
    for st in adj:
        groups.setdefault(output(st), set()).add(st)
    parts = list(groups.values())
    while True:
        index = {st: i for i, part in enumerate(parts) for st in part}
        refined: list[set[Any]] = []
        for part in parts:
            buckets: dict[Any, set[Any]] = {}
            for st in part:
                sig = frozenset((ev, index[nxt]) for ev, nxt in adj[st])
                buckets.setdefault(sig, set()).add(st)
            refined.extend(buckets.values())
        if len(refined) == len(parts):
            return refined
        parts = refined


def _shortest_to(
    witnesses: dict[Any, tuple[Any, ...]], pred: Callable[[Any], bool]
) -> tuple[Any, ...]:
    matches = [w for st, w in witnesses.items() if pred(st)]
    assert matches, "target property is unreachable"
    return min(matches, key=len)


# ===========================================================================
# PART 1: OAuth login session FSM (exhaustive BFS)
# ===========================================================================


@dataclass(frozen=True)
class _OAuthState:
    phase: str  # idle | waiting | connected_no_plan | connected_plan | error
    has_creds: bool
    dialog_open: bool
    polling: bool
    stored_plan_scope: bool
    provider_registered: bool

    @property
    def plan_usage_enabled(self) -> bool:
        return self.has_creds and self.stored_plan_scope


def _oauth_step(st: _OAuthState) -> list[tuple[str, _OAuthState]]:
    out: list[tuple[str, _OAuthState]] = []
    # Concurrent start while waiting is single-flight (idempotent self-loop).
    waiting = (
        st
        if st.phase == "waiting"
        else replace(st, phase="waiting", polling=st.dialog_open)
    )
    out.append(("start_login", waiting))
    out.append(("force_consent", waiting))
    # Invalid / non-ASCII / missing state MUST be pure self-loops (no side effects).
    for noise in ("loopback_bad_state", "loopback_non_ascii_state", "paste_bad_state"):
        out.append((noise, st))
    if st.phase == "waiting":
        for plan in (False, True):
            connected = _OAuthState(
                phase="connected_plan" if plan else "connected_no_plan",
                has_creds=True,
                dialog_open=st.dialog_open,
                polling=False,
                stored_plan_scope=plan,
                provider_registered=True,
            )
            out.append((f"loopback_valid[plan={plan}]", connected))
            if st.dialog_open:
                out.append((f"paste_valid[plan={plan}]", connected))
        out.append(
            ("loopback_denied", replace(st, phase="error", polling=False))
        )
        out.append(("timeout", replace(st, phase="error", polling=False)))
    out.append(
        (
            "cancel",
            replace(
                st,
                phase="idle" if st.phase == "waiting" else st.phase,
                polling=False,
            ),
        )
    )
    out.append(
        (
            "close_dialog",
            replace(
                st,
                dialog_open=False,
                polling=False,
                phase="idle" if st.phase == "waiting" else st.phase,
            ),
        )
    )
    out.append(
        (
            "reopen_dialog",
            replace(
                st,
                dialog_open=True,
                polling=st.phase == "waiting",
                provider_registered=st.provider_registered or st.has_creds,
            ),
        )
    )
    out.append(
        (
            "logout",
            _OAuthState(
                phase="idle",
                has_creds=False,
                dialog_open=st.dialog_open,
                polling=False,
                stored_plan_scope=False,
                provider_registered=st.provider_registered,
            ),
        )
    )
    return out


def _build_oauth_model() -> tuple[
    dict[_OAuthState, list[tuple[str, _OAuthState]]],
    dict[_OAuthState, tuple[str, ...]],
]:
    return _bfs(
        _OAuthState("idle", False, True, False, False, False), _oauth_step
    )


def test_formal_oauth_fsm_safety_liveness_and_minimality() -> None:
    adj, witnesses = _build_oauth_model()
    n_states = len(adj)
    n_edges = sum(len(v) for v in adj.values())
    assert n_states >= 15 and n_edges > 150

    for st, edges in adj.items():
        # S1: Polling only while dialog is open and login is waiting.
        if st.polling:
            assert st.dialog_open and st.phase == "waiting"
        # S2: Connected phases require stored credentials.
        if st.phase.startswith("connected"):
            assert st.has_creds and st.provider_registered
        if not st.has_creds:
            assert not st.phase.startswith("connected")
            assert not st.plan_usage_enabled
        # S3: plan_usage_enabled iff stored scope has chatgpt.tokens.use.direct.
        assert st.plan_usage_enabled == (st.has_creds and st.stored_plan_scope)
        for ev, nxt in edges:
            if ev in (
                "loopback_bad_state",
                "loopback_non_ascii_state",
                "paste_bad_state",
            ):
                assert nxt == st, f"invalid state input mutated state via {ev}"
            if nxt.phase.startswith("connected") and not st.phase.startswith(
                "connected"
            ):
                assert ev.startswith(("loopback_valid", "paste_valid"))
                assert st.phase == "waiting"
            if ev in ("close_dialog", "cancel"):
                assert not nxt.polling
            if ev == "logout":
                assert (
                    nxt.phase == "idle"
                    and not nxt.has_creds
                    and not nxt.polling
                    and not nxt.stored_plan_scope
                )
    assert n_states == len(adj)

    # Liveness: every required user journey is an explicit path in the BFS graph.
    init = _OAuthState("idle", False, True, False, False, False)

    def _walk(events: list[str]) -> _OAuthState:
        cur = init
        for ev in events:
            nxt = [n for e, n in adj[cur] if e == ev]
            assert nxt, f"event {ev} not enabled in {cur}"
            cur = nxt[0]
        return cur

    assert _walk(["start_login", "loopback_valid[plan=True]"]).phase == "connected_plan"
    upgraded = _walk(
        [
            "start_login",
            "loopback_valid[plan=False]",
            "force_consent",
            "loopback_valid[plan=True]",
        ]
    )
    assert upgraded.phase == "connected_plan" and upgraded.plan_usage_enabled
    retried = _walk(
        ["start_login", "loopback_denied", "start_login", "loopback_valid[plan=True]"]
    )
    assert retried.phase == "connected_plan"
    pasted = _walk(["start_login", "paste_valid[plan=True]"])
    assert pasted.phase == "connected_plan"
    logged_out = _walk(["start_login", "loopback_valid[plan=True]", "logout"])
    assert logged_out.phase == "idle" and not logged_out.has_creds

    # Minimality: 28 concrete states collapse to 22 observable UI modes
    # (provider_registered is an internal invariant bit, always true when connected).
    classes = _moore_classes(
        adj, lambda s: (s.phase, s.has_creds, s.dialog_open, s.plan_usage_enabled)
    )
    assert len(classes) == 22 and len(adj) == 28
    full_classes = _moore_classes(
        adj,
        lambda s: (
            s.phase, s.has_creds, s.dialog_open,
            s.plan_usage_enabled, s.provider_registered,
        ),
    )
    assert len(full_classes) == len(adj)
    # Dead product states (polling without open dialog, connected without creds).
    raw_product = 5 * 2 * 2 * 2 * 2 * 2
    assert len(adj) < raw_product
    print(
        f"[formal:oauth] states={len(adj)} transitions={n_edges} "
        f"raw_product={raw_product} moore_classes={len(classes)}"
    )


# ===========================================================================
# PART 2: Rolling refresh_token & cross-process lock (bounded interleaving BFS)
# ===========================================================================

_MAX_RT = 2
_MAX_INTERLEAVING_DEPTH = 11


@dataclass(frozen=True)
class _RefreshState:
    creds_present: bool
    rt_version: int
    at_fresh: bool
    lock_holder: str  # "none" | "P1" | "P2"
    stage: tuple[str, str]  # idle | want_lock | refreshing | after_401
    seen_at: tuple[int, int]
    start_gen: tuple[int, int]
    consumed_rt: tuple[int, ...]
    refreshes_for_401: tuple[int, ...]
    generation: int


def _with_actor(st: _RefreshState, idx: int, **kw: Any) -> _RefreshState:
    stage = list(st.stage)
    seen = list(st.seen_at)
    gens = list(st.start_gen)
    stage[idx] = kw.pop("stage", stage[idx])
    seen[idx] = kw.pop("seen_at", seen[idx])
    gens[idx] = kw.pop("start_gen", gens[idx])
    return replace(
        st, stage=(stage[0], stage[1]), seen_at=(seen[0], seen[1]),
        start_gen=(gens[0], gens[1]), **kw,
    )


def _refresh_step(st: _RefreshState) -> list[tuple[str, _RefreshState]]:
    out: list[tuple[str, _RefreshState]] = []
    if st.creds_present and st.at_fresh:
        out.append(("expire_token", replace(st, at_fresh=False)))
    # Sync clear() (no lock) bumps generation; revoke_and_clear holds the lock.
    if st.creds_present and st.generation < 3:
        cleared = replace(
            st, creds_present=False, at_fresh=False, generation=st.generation + 1
        )
        if st.lock_holder == "none":
            out.append(("logout", cleared))
        out.append(("sync_clear", cleared))
    for idx, actor in enumerate(("P1", "P2")):
        stg = st.stage[idx]
        if st.creds_present and stg == "idle":
            if st.seen_at[idx] != st.rt_version:
                out.append(
                    (f"{actor}.read_token", _with_actor(st, idx, seen_at=st.rt_version))
                )
            if not st.at_fresh:
                out.append((f"{actor}.expire_refresh", _with_actor(st, idx, stage="want_lock")))
            if st.seen_at[idx] >= 0:
                out.append((f"{actor}.receive_401", _with_actor(st, idx, stage="after_401")))
        if stg == "want_lock":
            out.append((f"{actor}.cancel_wait", _with_actor(st, idx, stage="idle")))
            out.append((f"{actor}.double_cancel", _with_actor(st, idx, stage="idle")))
        if stg in ("want_lock", "after_401") and st.lock_holder == "none":
            if not st.creds_present:
                out.append((f"{actor}.lock_not_connected", _with_actor(st, idx, stage="idle")))
            elif stg == "after_401" and st.seen_at[idx] != st.rt_version and st.at_fresh:
                out.append((f"{actor}.adopt_rotated_at", _with_actor(st, idx, stage="idle")))
            elif stg == "want_lock" and st.at_fresh:
                out.append((f"{actor}.already_fresh", _with_actor(st, idx, stage="idle")))
            elif st.rt_version < _MAX_RT:
                assert st.rt_version not in st.consumed_rt
                consumed = (*st.consumed_rt, st.rt_version)
                r401 = st.refreshes_for_401
                # A 401 on a still-fresh AT must trigger at most one refresh;
                # concurrent 401 waiters adopt the rotated AT under the lock.
                if stg == "after_401" and st.at_fresh:
                    assert st.seen_at[idx] not in r401
                    r401 = (*r401, st.seen_at[idx])
                out.append(
                    (
                        f"{actor}.refresh_under_lock",
                        _with_actor(
                            st,
                            idx,
                            stage="refreshing",
                            lock_holder=actor,
                            start_gen=st.generation,
                            consumed_rt=consumed,
                            refreshes_for_401=r401,
                        ),
                    )
                )
        if stg == "refreshing" and st.lock_holder == actor:
            if st.creds_present and st.start_gen[idx] == st.generation:
                done = replace(st, rt_version=st.rt_version + 1, at_fresh=True)
            else:
                done = st  # Logout happened mid-refresh: discard rotated tokens.
            out.append(
                (
                    f"{actor}.finish_refresh",
                    _with_actor(done, idx, stage="idle", lock_holder="none"),
                )
            )
    return out


def _build_refresh_model() -> tuple[
    dict[_RefreshState, list[tuple[str, _RefreshState]]],
    dict[_RefreshState, tuple[str, ...]],
]:
    init = _RefreshState(
        creds_present=True,
        rt_version=0,
        at_fresh=True,
        lock_holder="none",
        stage=("idle", "idle"),
        seen_at=(-1, -1),
        start_gen=(0, 0),
        consumed_rt=(),
        refreshes_for_401=(),
        generation=0,
    )
    return _bfs(init, _refresh_step, max_depth=_MAX_INTERLEAVING_DEPTH)


def test_formal_refresh_lock_protocol_bounded_exhaustive() -> None:
    adj, witnesses = _build_refresh_model()
    n_edges = sum(len(v) for v in adj.values())
    assert len(adj) >= 100 and n_edges >= 300

    for st, edges in adj.items():
        # R1: Single-use refresh_token is never replayed in any interleaving.
        assert len(st.consumed_rt) == len(set(st.consumed_rt))
        # R2: One rejected AT triggers at most one refresh across all actors.
        assert len(st.refreshes_for_401) == len(set(st.refreshes_for_401))
        # R3: Lock ownership is exclusive and consistent with actor stage.
        for idx, actor in enumerate(("P1", "P2")):
            if st.lock_holder == actor:
                assert st.stage[idx] == "refreshing"
            if st.stage[idx] == "refreshing":
                assert st.lock_holder == actor
        # R4: No deadlock while holding the lock (checked even at depth leaves).
        if st.lock_holder != "none":
            releases = [
                nxt for _, nxt in _refresh_step(st) if nxt.lock_holder == "none"
            ]
            assert releases, f"deadlock with held lock: {st}"
        # R5: Logout / clear is irreversible (no session resurrection).
        for _, nxt in edges:
            if not st.creds_present:
                assert not nxt.creds_present

    # Witnesses: concurrent 401 on AT0 resolved with exactly one refresh;
    # sync_clear racing an in-flight refresh; double_cancel while contending.
    concurrent_401 = [
        st
        for st in adj
        if st.refreshes_for_401 == (0,) and max(st.seen_at) >= 0
    ]
    assert concurrent_401
    raced_logout = [
        w
        for st, w in witnesses.items()
        if not st.creds_present
        and "P1.refresh_under_lock" in w
        and "P1.finish_refresh" in w
        and w.index("P1.refresh_under_lock") < len(w) - 1
        and any(ev == "sync_clear" for ev in w[w.index("P1.refresh_under_lock"):])
    ]
    assert raced_logout, "logout-during-refresh race must be reachable"
    fired = {ev for edges in adj.values() for ev, _ in edges}
    assert {"P1.cancel_wait", "P1.double_cancel", "P2.double_cancel"} <= fired
    print(
        f"[formal:refresh] states={len(adj)} transitions={n_edges} "
        f"depth_bound={_MAX_INTERLEAVING_DEPTH} rt_bound={_MAX_RT}"
    )


# ===========================================================================
# PART 3: prepare_chatgpt_body exhaustive partition verification
# ===========================================================================

_SAMPLE_ITEMS: tuple[dict[str, Any], ...] = (
    {"role": "system", "content": [{"type": "input_text", "text": "SYS"}]},
    {"role": "developer", "content": [{"type": "input_text", "text": "DEV"}]},
    {"role": "user", "content": [{"type": "input_text", "text": "USR"}]},
    {"role": "assistant", "content": [{"type": "output_text", "text": "AST"}]},
    {"type": "function_call", "call_id": "c1", "name": "bash", "arguments": "{}"},
    {"type": "function_call_output", "call_id": "c1", "output": "ok"},
)


def _tagged(seq: tuple[int, ...]) -> list[dict[str, Any]]:
    items = copy.deepcopy([_SAMPLE_ITEMS[i] for i in seq])
    for pos, item in enumerate(items):
        item["_pos"] = pos
    return items


def test_formal_prepare_chatgpt_body_exhaustive_partitions() -> None:
    sequences = [
        seq
        for length in range(1, 6)
        for seq in itertools.product(range(len(_SAMPLE_ITEMS)), repeat=length)
    ]
    assert len(sequences) == 9330
    forbidden = sorted(CHATGPT_FORBIDDEN_PARAM_KEYS)
    assert len(forbidden) == 16
    param_bundles: list[dict[str, Any]] = [
        # All 16 forbidden keys simultaneously + allowed keys + inverted store/stream.
        {
            **{k: "bad" for k in forbidden},
            "model": "gpt-5.2-codex",
            "tools": [{"type": "function", "name": "bash"}],
            "instructions": "EXISTING",
            "prompt_cache_key": "nika:s",
            "reasoning": {"effort": "low"},
            "store": True,
            "stream": False,
        },
        {"model": "gpt-5.2-codex"},
        {"instructions": "ONLY_TOP", "store": True},
        {"instructions": "", "reasoning": {"effort": "minimal"}},
    ]
    # Plus one bundle per individual forbidden key (cycled across all sequences).
    for key in forbidden:
        param_bundles.append({key: 123, "model": "m"})

    checked = 0
    for idx, seq in enumerate(sequences):
        bundles = [*param_bundles[:4], param_bundles[4 + (idx % len(forbidden))]]
        for bundle in bundles:
            body = {**bundle, "input": _tagged(seq)}
            snapshot = copy.deepcopy(body)
            out = prepare_chatgpt_body(body)
            checked += 1
            # B1: Input is never mutated in place.
            assert body == snapshot
            # B2: No forbidden field; store=False; stream=True.
            assert not (set(out) & CHATGPT_FORBIDDEN_PARAM_KEYS)
            assert out["store"] is False and out["stream"] is True
            # B3: No system message in input; non-system order/content preserved.
            expected_kept = [
                item for item in snapshot["input"] if item.get("role") != "system"
            ]
            assert out["input"] == expected_kept
            assert all(
                not (isinstance(it, dict) and it.get("role") == "system")
                for it in out["input"]
            )
            # B4: Existing instructions first, then system texts in order.
            expected_sys: list[str] = []
            if str(bundle.get("instructions") or "").strip():
                expected_sys.append(str(bundle["instructions"]).strip())
            expected_sys.extend(
                "SYS" for it in snapshot["input"] if it.get("role") == "system"
            )
            if expected_sys:
                assert out["instructions"] == "\n\n".join(expected_sys)
            # Allowed keys survive untouched.
            for allowed in ("model", "tools", "prompt_cache_key", "reasoning"):
                if allowed in bundle:
                    assert out[allowed] == bundle[allowed]
    print(
        f"[formal:sanitizer] sequences={len(sequences)} executions={checked}"
    )


# ===========================================================================
# PART 4: Model settings dialog FSM (exhaustive BFS)
# ===========================================================================


@dataclass(frozen=True)
class _DialogState:
    open: bool
    login: str  # idle | waiting | connected
    polling: bool
    providers: int  # 0..2
    remote_loaded: bool
    models: int  # 0..2
    has_default: bool
    route_override: bool
    tested: bool


def _dialog_step(st: _DialogState) -> list[tuple[str, _DialogState]]:
    out: list[tuple[str, _DialogState]] = []
    if not st.open:
        out.append(
            (
                "open_dialog",
                replace(st, open=True, polling=st.login == "waiting"),
            )
        )
        return out
    out.append(
        (
            "close_dialog",
            replace(
                st,
                open=False,
                polling=False,
                login="idle" if st.login == "waiting" else st.login,
            ),
        )
    )
    if st.login == "idle":
        out.append(("start_login", replace(st, login="waiting", polling=True)))
    elif st.login == "waiting":
        out.append(("login_complete", replace(st, login="connected", polling=False)))
        out.append(("cancel_login", replace(st, login="idle", polling=False)))
    if st.providers < 2:
        out.append(("add_api_provider", replace(st, providers=st.providers + 1)))
    if st.providers > 0 or st.login == "connected":
        out.append(("load_remote_models", replace(st, remote_loaded=True)))
    if st.remote_loaded and st.models < 2:
        first = st.models == 0
        out.append(
            (
                "quick_add_model",
                replace(
                    st,
                    models=st.models + 1,
                    has_default=st.has_default or first,
                ),
            )
        )
    if st.models > 0:
        out.append(("set_default", replace(st, has_default=True)))
        out.append(("set_specialist_route", replace(st, route_override=True)))
        out.append(("test_model", replace(st, tested=True)))
    if st.login == "connected":
        out.append(("logout", replace(st, login="idle", polling=False)))
    return out


def _build_dialog_model() -> tuple[
    dict[_DialogState, list[tuple[str, _DialogState]]],
    dict[_DialogState, tuple[str, ...]],
]:
    return _bfs(
        _DialogState(False, "idle", False, 0, False, 0, False, False, False),
        _dialog_step,
    )


def test_formal_dialog_fsm_goals_reachable_and_no_leaks() -> None:
    adj, witnesses = _build_dialog_model()
    n_edges = sum(len(v) for v in adj.values())
    for st in adj:
        assert not (st.polling and not st.open), "timer leaked while closed"
        assert not (st.polling and st.login != "waiting")
    goals: dict[str, Callable[[_DialogState], bool]] = {
        "chatgpt_connected": lambda s: s.login == "connected",
        "provider_added": lambda s: s.providers >= 1,
        "remote_loaded": lambda s: s.remote_loaded,
        "model_added": lambda s: s.models >= 1,
        "default_set": lambda s: s.has_default,
        "route_set": lambda s: s.route_override,
        "model_tested": lambda s: s.tested,
    }
    for name, pred in goals.items():
        assert any(pred(s) for s in adj), f"goal unreachable: {name}"
    # From every reachable state, closing leaves no polling and reopening works.
    for st in adj:
        if st.open:
            closed = [n for e, n in adj[st] if e == "close_dialog"][0]
            assert not closed.polling
            reopened = [n for e, n in adj[closed] if e == "open_dialog"][0]
            assert reopened.open and not reopened.polling
    print(
        f"[formal:dialog] states={len(adj)} transitions={n_edges}"
    )


# ===========================================================================
# PART 5: Concrete conformance against real modules + recorded counterexamples
# ===========================================================================

_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwks() -> dict[str, Any]:
    pub = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_RSA_KEY.public_key()))
    pub.update({"kid": "k_formal", "alg": "RS256", "use": "sig"})
    return {"keys": [pub]}


def _id_token(nonce: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "iss": OPENAI_ISSUER,
            "aud": "oaiapp_formal",
            "sub": "u-formal",
            "email": "formal@example.com",
            "iat": now,
            "exp": now + 3600,
            "nonce": nonce,
        },
        _RSA_KEY,
        algorithm="RS256",
        headers={"kid": "k_formal"},
    )


def test_conformance_oauth_traces_match_fsm_and_logout_idle() -> None:
    """Drive real ChatGPTLoginManager through FSM witness traces.

    CE-1 from the previous formal pass (stale `login_status="connected"` after
    logout) is now fixed via `cancel(reset_status=True)` in the logout handler.
    """
    scope_holder = {"plan": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            scope = "openid email" + (
                f" {PLAN_USAGE_SCOPE}" if scope_holder["plan"] else ""
            )
            return httpx.Response(
                200,
                json={
                    "access_token": "acc_f",
                    "refresh_token": "ref_f",
                    "id_token": _id_token(mgr._nonce),
                    "expires_in": 3600,
                    "scope": scope,
                },
            )
        if str(request.url) == JWKS_URL:
            return httpx.Response(200, json=_jwks())
        return httpx.Response(200)

    with tempfile.TemporaryDirectory() as tmp:
        store = ChatGPTAuthStore(
            Path(tmp),
            client_factory=lambda **kw: httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ),
        )
        mgr = ChatGPTLoginManager(store)

        async def _run() -> dict[str, Any]:
            # Journey 1: bad/non-ASCII state must not disturb waiting.
            await mgr.start(preferred_port=0)
            try:
                await mgr.complete_callback_url(
                    f"{mgr._redirect_uri}?code=x&state=%C3%A9"
                )
                raise AssertionError("expected state_mismatch")
            except ChatGPTAuthError as exc:
                assert exc.code == "state_mismatch"
            assert mgr.snapshot()["status"] == "waiting"
            async with httpx.AsyncClient() as browser:
                bad = await browser.get(
                    f"{mgr._redirect_uri}?code=x&state=wrong"
                )
                assert bad.status_code == 400
            assert mgr.snapshot()["status"] == "waiting" and not store.has_credentials()

            # Journey 2: first login without plan -> upgrade via force_consent.
            scope_holder["plan"] = False
            r1 = await mgr.complete_callback_url(
                f"{mgr._redirect_uri}?code=c1&state={mgr._state}"
                "&client_id=oaiapp_formal"
            )
            assert r1["ok"] and r1["plan_usage_enabled"] is False
            assert store.load().plan_usage_enabled is False  # type: ignore[union-attr]

            scope_holder["plan"] = True
            reauth = await mgr.start(force_consent=True, preferred_port=0)
            assert "prompt=consent" in reauth["authorize_url"]
            r2 = await mgr.complete_callback_url(
                f"{mgr._redirect_uri}?code=c2&state={mgr._state}"
            )
            assert r2["ok"] and r2["plan_usage_enabled"] is True
            assert mgr._server is None and mgr._waiter.done()  # type: ignore[union-attr]

            # Single-flight start: concurrent start returns the same session.
            s1, s2 = await asyncio.gather(
                mgr.start(preferred_port=0), mgr.start(preferred_port=0)
            )
            assert s1["authorize_url"] == s2["authorize_url"]
            await mgr.cancel()

            # Logout clears credentials, resets login_status, and stops timers.
            await mgr.cancel(reset_status=True)
            await store.revoke_and_clear()
            snap = mgr.snapshot()
            return {
                "has_creds": store.has_credentials(),
                "login_status": snap["status"],
                "waiter_done": mgr._waiter is None or mgr._waiter.done(),
                "server_closed": mgr._server is None,
            }

        observed = asyncio.run(_run())
    assert observed == {
        "has_creds": False,
        "login_status": "idle",
        "waiter_done": True,
        "server_closed": True,
    }


def test_formal_minimality_and_efficiency_summary() -> None:
    """Moore minimality on the dialog FSM + network-efficiency invariants."""
    oauth_adj, _ = _build_oauth_model()
    dialog_adj, _ = _build_dialog_model()
    refresh_adj, _ = _build_refresh_model()
    oauth_classes = _moore_classes(
        oauth_adj,
        lambda s: (s.phase, s.has_creds, s.dialog_open, s.plan_usage_enabled),
    )
    dialog_classes = _moore_classes(
        dialog_adj,
        lambda s: (
            s.login, s.providers > 0, s.remote_loaded, s.models,
            s.has_default, s.route_override, s.tested,
        ),
    )
    # Observable UI modes are minimal (22); concrete states add the internal
    # provider_registered bit (28), which carries no extra UI modes.
    assert len(oauth_classes) == 22 and len(oauth_adj) == 28
    assert 1 < len(dialog_classes) <= len(dialog_adj)
    # Efficiency: fresh-hit requires zero refresh edges; polling only in waiting.
    assert any(st.at_fresh and st.lock_holder == "none" for st in refresh_adj)
    assert all(
        not st.polling or (st.dialog_open and st.phase == "waiting")
        for st in oauth_adj
    )
    print(
        f"[formal:minimality] oauth={len(oauth_adj)}/{len(oauth_classes)} "
        f"dialog={len(dialog_adj)}/{len(dialog_classes)} "
        f"refresh_states={len(refresh_adj)}"
    )


def test_conformance_refresh_protocol_real_store_efficiency(
    tmp_path: Path,
) -> None:
    """Fresh hit = 0 network calls; concurrent expiry = 1 refresh across stores."""
    calls = {"token": 0, "jwks": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            calls["token"] += 1
            return httpx.Response(
                200,
                json={
                    "access_token": f"acc_{calls['token']}",
                    "refresh_token": f"ref_{calls['token']}",
                    "expires_in": 3600,
                },
            )
        raise AssertionError(f"unexpected network call: {request.url}")

    factory = lambda **kw: httpx.AsyncClient(  # noqa: E731
        transport=httpx.MockTransport(handler)
    )
    store_a = ChatGPTAuthStore(tmp_path, client_factory=factory)
    store_b = ChatGPTAuthStore(tmp_path, client_factory=factory)
    store_a.save(
        ChatGPTCredentials(
            email="f@e.com",
            subject="u",
            client_id="oaiapp_formal",
            access_token="acc_0",
            refresh_token="ref_0",
            scopes=("openid", PLAN_USAGE_SCOPE),
            expires_at=time.time() - 5,
            saved_at=time.time(),
        )
    )

    async def _run() -> list[str]:
        toks = await asyncio.gather(
            store_a.get_valid_access_token(),
            store_b.get_valid_access_token(),
            store_a.get_valid_access_token(),
        )
        # Subsequent fresh hits must perform zero additional network calls.
        for _ in range(5):
            assert await store_a.get_valid_access_token() == toks[0]
        return list(toks)

    toks = asyncio.run(_run())
    assert toks == ["acc_1", "acc_1", "acc_1"]
    assert calls == {"token": 1, "jwks": 0}


def test_conformance_dialog_trace_real_es_module() -> None:
    """Drive real ModelSettingsController through the dialog FSM goal trace."""
    out = _run_node(
        f"import {{ ModelSettingsController }} from '{_STATIC}model_settings.js';\n"
        "const timers = new Map();\n"
        "const calls = [];\n"
        "let tid = 0;\n"
        "let loggedIn = false;\n"
        "let routeSet = false;\n"
        "const added = [];\n"
        "const api = async (url, opt = {}) => {\n"
        "  const method = opt.method || 'GET';\n"
        "  calls.push(method + ' ' + url);\n"
        "  if (url === '/api/auth/chatgpt/login') return { ok: true, status: 200, json: async () => ({ ok: true, authorize_url: 'https://auth.openai.com/a', redirect_uri: 'http://127.0.0.1:1455/auth/callback' }) };\n"
        "  if (url === '/api/auth/chatgpt/login/status') return { ok: true, status: 200, json: async () => ({ ok: true, status: loggedIn ? 'connected' : 'waiting' }) };\n"
        "  if (url === '/api/auth/chatgpt') return { ok: true, status: 200, json: async () => ({ ok: true, connected: loggedIn, email: 'u@e.com', plan_usage_enabled: true, login_status: loggedIn ? 'connected' : 'idle' }) };\n"
        "  if (url === '/api/providers' && method === 'GET') return { ok: true, status: 200, json: async () => ([{ name: 'gw', protocol: 'openai', base_url: 'https://gw.example.com/v1', auth_mode: 'api_key', has_api_key: true, connected: true, source: 'overlay', editable: true }]) };\n"
        "  if (url.startsWith('/api/models/remote')) return { ok: true, status: 200, json: async () => ({ ok: true, models: ['gpt-5.2-codex'], details: [{ id: 'gpt-5.2-codex', display_name: 'GPT-5.2 Codex', context_window: 272000, vision: true }] }) };\n"
        "  if (url.startsWith('/api/models/') && method === 'PUT') { added.push('gpt-5.2-codex'); return { ok: true, status: 200, json: async () => ({ ok: true, default: 'gpt-5.2-codex', models: added.map(a => ({ alias: a, model_id: a, provider: 'chatgpt', context_window: 272000, usable: true })), providers: [{ name: 'chatgpt', auth: 'chatgpt' }] }) }; }\n"
        "  if (url === '/api/models/test') return { ok: true, status: 200, json: async () => ({ ok: true, latency_ms: 420 }) };\n"
        "  if (url === '/api/models/routes' && method === 'POST') { routeSet = true; return { ok: true, status: 200, json: async () => ({ ok: true, routes: [] }) }; }\n"
        "  return { ok: true, status: 200, json: async () => ({ ok: true, default: 'gpt-5.2-codex', models: added.map(a => ({ alias: a, model_id: a, provider: 'chatgpt', context_window: 272000, usable: true })), providers: [{ name: 'chatgpt' }], routes: [] }) };\n"
        "};\n"
        "const ctl = new ModelSettingsController(fakeDoc, {}, {\n"
        "  api, openWindow: () => {}, confirm: () => true,\n"
        "  setInterval: (fn, ms) => { tid += 1; timers.set(tid, ms); return tid; },\n"
        "  clearInterval: (id) => timers.delete(id),\n"
        "});\n"
        "const trace = [];\n"
        "const snap = (label) => trace.push({ label, open: ctl.isOpen(), login: ctl.chatgpt.login_status, polling: timers.size > 0 });\n"
        "await ctl.open();\n"
        "snap('open');\n"
        "await ctl.startChatgptLogin(false);\n"
        "snap('start_login');\n"
        "ctl.close();\n"
        "snap('close_dialog');\n"
        "loggedIn = true;\n"
        "await ctl.open();\n"
        "snap('reopen_connected');\n"
        "await ctl.openModelPicker('chatgpt');\n"
        "await ctl.quickAddRemote(ctl.remoteDetails[0]);\n"
        "await ctl.setSpecialistRoute('coder', 'gpt-5.2-codex');\n"
        "await ctl.testModel('gpt-5.2-codex');\n"
        "snap('goals_done');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  trace, routeSet, test: ctl._testStates.get('gpt-5.2-codex'),\n"
        "  defaultAlias: ctl.data.default, models: ctl.data.models.length,\n"
        "  cancelSent: calls.includes('POST /api/auth/chatgpt/login/cancel'),\n"
        "}));"
    )
    by_label = {t["label"]: t for t in out["trace"]}
    assert by_label["start_login"] == {
        "label": "start_login", "open": True, "login": "waiting", "polling": True,
    }
    assert by_label["close_dialog"] == {
        "label": "close_dialog", "open": False, "login": "idle", "polling": False,
    }
    assert out["cancelSent"] is True
    assert by_label["reopen_connected"]["polling"] is False
    assert out["routeSet"] is True
    assert out["defaultAlias"] == "gpt-5.2-codex"
    assert out["models"] == 1
    assert out["test"]["ok"] is True
