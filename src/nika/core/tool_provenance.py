"""Tool-result provenance index and optimal O(N) pairing transducer F*.

Two reachable event logs can project the exact same Message sequence while
differing in which assistant operation produced a reused call_id's result
(e.g. Loop.recover() appending a prior turn's result at the log tail). This
module keeps a per-session index fed by load_surface/append (zero extra SQL)
and pairs tool messages to assistant slots through one shared slot model and
emitter, with a storeless fallback using the exact same slot structure.
"""

from __future__ import annotations

import re
from collections import OrderedDict, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import NamedTuple, cast

from nextloop import (
    Event,
    EventStore,
    EventType,
    Message,
    NewEvent,
    SurfaceOp,
    ToolCall,
)
from nextloop.adapters.base import EventStoreWrapper
from nextloop.adapters.capabilities import HistoryCheck
from nextloop.events import project as _nl_project
from nextloop.events.summary import SessionAttach, SessionSummary

INTERRUPTED_TOOL_RESULT = (
    "[interrupted: tool result was not recorded before process restart]"
)
_ROLE_ASSISTANT = "assistant"
_ROLE_TOOL = "tool"
_RESULT_HEADER_PREFIXES = (
    "[Folded tool result:",
    "[Tool result page:",
    "[Tool result preview:",
)
_HEADER_EVENT_ID_RE = re.compile(
    r"^\[(?:Folded tool result|Tool result page|Tool result preview):"
    r" event_id=([^\s\]]+)"
)
_UnknownOrigin = (-1, -1, -1)


@dataclass(slots=True)
class _Slot:
    """One assistant tool_call and the single tool message bound to it."""

    key: str
    call_id: str
    raw_call_id: str
    name: str
    msg_idx: int
    result_idx: int | None = None


class _ResultEntry(NamedTuple):
    seq: int
    event_id: str
    owner_key: str  # "op:{operation_id}" when known, else ""
    origin: tuple[
        int, int, int
    ]  # immutable (origin_turn, origin_step, call_idx)
    owner_seq: int  # assistant event seq; 0 when unindexed
    call_id: str
    name: str | None
    char_len: int
    str_hash: int
    head: str


class _CallStep(NamedTuple):
    seq: int
    origin: tuple[int, int]
    # (call_id, name, operation_id, args_head64) per call_idx
    calls: tuple[tuple[str, str, str, str], ...]


def _header_event_id(content: str) -> str:
    if not content.startswith(_RESULT_HEADER_PREFIXES):
        return ""
    match = _HEADER_EVENT_ID_RE.match(content.split("\n", 1)[0])
    return match.group(1) if match else ""


def _same_fingerprint(content: str, p: _ResultEntry) -> bool:
    # ProjectionState reuses the same str object across steps, so hash() is
    # cached by CPython (O(1)); no per-step UTF-8 encode or sha256.
    return (
        len(content) == p.char_len
        and content[:96] == p.head
        and hash(content) == p.str_hash
    )


def _clean_cid(value: str | None) -> str:
    cid = value or ""
    return cid if cid.strip() else ""


_SYNTH_COORD_CID_RE = re.compile(r"^call_\d+_\d+$")
_ALIGN_WINDOW = 16


def _fold_name(name: str | None) -> str:
    return (name or "").casefold()


def _name_eq(a: str | None, b: str | None) -> bool:
    return a == b or _fold_name(a) == _fold_name(b)


def _cid_matches_entry(cid: str, p: _ResultEntry) -> bool:
    if p.call_id:
        return cid == p.call_id
    # Legacy empty call_id: on later passes F* may have synthesized a
    # deterministic placeholder ID for this entry's own slot; do not absorb
    # unrelated non-empty call_ids from other blocks.
    if not cid:
        return True
    if p.owner_key.startswith("op:"):
        return cid == f"call_{p.owner_key[3:]}"
    return _SYNTH_COORD_CID_RE.match(cid) is not None


def _matches_event(m: Message, p: _ResultEntry) -> bool:
    if not _cid_matches_entry(_clean_cid(m.tool_call_id), p) or _fold_name(
        m.name
    ) != _fold_name(p.name):
        return False
    content = m.content or ""
    return _same_fingerprint(content, p) or (
        bool(p.event_id) and _header_event_id(content) == p.event_id
    )


def _int_or(value: object, fallback: int) -> int:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool)
        else fallback
    )


def _epoch_cut(e: Event) -> int:
    retained = _int_or(e.payload.get("retained_from_seq"), -1)
    return retained if retained >= 0 else e.seq + 1


class _Resolution(NamedTuple):
    owners: dict[int, str]
    prefix_end: int  # first message index after bootstrap few-shot blocks


class _Alignment(NamedTuple):
    prefix: int
    prefix_end: int
    # attempt.seq -> assistant block ordinal in messages; None when 1:1.
    ord_override: dict[int, int] | None = None


def _leading_tools(
    messages: Sequence[Message], pos: int
) -> tuple[Message, ...]:
    end = pos + 1
    limit = min(len(messages), pos + 1 + len(messages[pos].tool_calls))
    while end < limit and messages[end].role == _ROLE_TOOL:
        end += 1
    return tuple(messages[pos + 1 : end])


def _block_tools(
    messages: Sequence[Message], pos: int
) -> tuple[Message, ...] | None:
    k = len(messages[pos].tool_calls)
    tools = _leading_tools(messages, pos)
    return tools if k and len(tools) == k else None


def _head_end(
    messages: Sequence[Message], bootstrap: Sequence[Message] | None
) -> int | None:
    """Exact end of [system?, *bootstrap] when LoopConfig bootstrap is known."""
    if bootstrap is None:
        return None
    offset = 1 if messages and messages[0].role == "system" else 0
    end = offset + len(bootstrap)
    if len(messages) >= end and all(
        messages[offset + k] == m for k, m in enumerate(bootstrap)
    ):
        return end
    return offset


_SUMMARY_HEADINGS = (
    _nl_project._LEDGER_HEADING,
    _nl_project._SUMMARY_HEADING,
    "[compaction summary]",
)


def _is_summary_user(m: Message) -> bool:
    return m.role == "user" and (m.content or "").startswith(_SUMMARY_HEADINGS)


def _is_plain_user(m: Message) -> bool:
    return m.role == "user" and not _is_summary_user(m)


def _matches_pending_run(
    messages: Sequence[Message], s: int, pendings: list[str], start: int
) -> bool:
    k = len(pendings)
    if s < start or s + k > len(messages):
        return False
    return all(
        _is_plain_user(m) and (m.content or "") == want
        for m, want in zip(messages[s : s + k], pendings, strict=True)
    )


def _pending_at_slots(
    messages: Sequence[Message],
    pendings: list[str],
    start: int,
    slots: Sequence[int],
) -> set[int]:
    for s in slots:
        if _matches_pending_run(messages, s, pendings, start):
            return set(range(s, s + len(pendings)))
    return set()


def _pending_user_indices(
    messages: Sequence[Message],
    pending_inputs: Mapping[str, str],
    head_end: int | None,
    inject_positions: Sequence[int] = (),
) -> set[int]:
    """Locate the contiguous run of unconsumed INPUT_ACCEPTED user injections.

    When ProjectionState's deterministic injection slots are supplied, only
    those slots are checked (no global text scan). Otherwise prefers runs
    anchored at the tail or immediately before a user message.
    """
    if not pending_inputs:
        return set()
    pendings = list(pending_inputs.values())
    k = len(pendings)
    start = head_end or 0
    if inject_positions:
        return _pending_at_slots(messages, pendings, start, inject_positions)
    best: tuple[int, int] | None = None
    for s in range(start, len(messages) - k + 1):
        if not _matches_pending_run(messages, s, pendings, start):
            continue
        rank = int(s + k == len(messages) or messages[s + k].role == "user")
        if best is None or (rank, s) > best:
            best = (rank, s)
    if best is None:
        return set()
    return set(range(best[1], best[1] + k))


def _is_prompt_trailer(
    m: Message, last_committed: str | None, pending_set: set[str]
) -> bool:
    text = m.content or ""
    return (
        _is_plain_user(m)
        and text != (last_committed or "")
        and text not in pending_set
    )


def _trailing_non_event_users(
    messages: Sequence[Message],
    pending_inputs: Mapping[str, str],
    start: int,
    last_committed: str | None,
    n_committed: int,
    max_inbox: int = 0,
) -> set[int]:
    """Trailing uncommitted user indices (actor.inbox copies / prompt trailer).

    Bounded independently of bootstrap user counts: at most one prompt
    trailer and at most `max_inbox` copies of the active turn's unconsumed
    INPUT_ACCEPTED entries (driver._project_with_inbox). Preserves original
    message indices.
    """
    del n_committed
    pendings = list(pending_inputs.values())
    ignored: set[int] = set()
    i = len(messages) - 1
    if i >= start and _is_prompt_trailer(
        messages[i], last_committed, set(pendings)
    ):
        ignored.add(i)  # e.g. make_compaction_request's prompt trailer
        i -= 1
    p = len(pendings) - 1
    inbox_left = min(max_inbox, len(pendings))
    while (
        inbox_left > 0 and i >= start and p >= 0 and _is_plain_user(messages[i])
    ):
        if (messages[i].content or "") != pendings[p]:
            break
        ignored.add(i)
        i -= 1
        p -= 1
        inbox_left -= 1
    return ignored


def _scan_user_turns(
    messages: Sequence[Message],
    users: Sequence[int],
    events: Sequence[tuple[int, int, str]],
) -> dict[int, int]:
    matched: dict[int, int] = {}
    u = 0
    for i in users:
        if u < len(events) and (messages[i].content or "") == events[u][2]:
            matched[i] = events[u][1]
            u += 1
    return matched


def _match_user_turns(
    messages: Sequence[Message],
    user_events: Sequence[tuple[int, int, str]],
    head_end: int | None,
    pending_indices: set[int],
    non_event_tail: set[int] | None = None,
) -> dict[int, int]:
    """Map projected user message indices to their committed event turns."""
    if not user_events:
        return {}
    excluded = pending_indices | (non_event_tail or set())
    event_users = [
        i
        for i in range(head_end or 0, len(messages))
        if i not in excluded and _is_plain_user(messages[i])
    ]
    if len(event_users) == len(user_events):
        return {
            i: ev[1] for i, ev in zip(event_users, user_events, strict=True)
        }
    # With an unknown bootstrap prefix, anchor from the end so leading demo
    # user messages (even identical to turn 1) are never taken as event turns.
    if head_end is None:
        return _scan_user_turns(messages, event_users[::-1], user_events[::-1])
    return _scan_user_turns(messages, event_users, user_events)


def _first_event_pos(
    messages: Sequence[Message],
    matched: dict[int, int],
    head_end: int | None,
) -> int:
    if head_end is not None:
        return head_end
    first_user = min(matched) if matched else len(messages)
    summaries = [i for i in range(first_user) if _is_summary_user(messages[i])]
    if summaries:
        return summaries[-1]
    if matched:
        return first_user
    return 0  # never mistake an unanchored real tail for static bootstrap


def _entries_by_owner(
    entries: Sequence[_ResultEntry], attempts: Sequence[_CallStep]
) -> dict[int, list[int]]:
    owned: dict[int, list[int]] = {}
    for r, entry in enumerate(entries):
        if entry.owner_seq:
            owned.setdefault(entry.owner_seq, []).append(r)
    op_to_seq = {
        c[2]: step.seq for step in attempts for c in step.calls if c[2]
    }
    for r, entry in enumerate(entries):
        if entry.owner_key.startswith("op:"):
            seq = op_to_seq.get(entry.owner_key[3:])
            if seq is not None:
                owned.setdefault(seq, []).append(r)
    return owned


def _fp_key(name: str | None, content: str) -> tuple[str, int, int]:
    return (_fold_name(name), len(content), hash(content))


def _entry_buckets(
    entries: Sequence[_ResultEntry], indices: Sequence[int]
) -> tuple[dict[tuple[str, int, int], list[int]], dict[str, list[int]]]:
    by_fp: dict[tuple[str, int, int], list[int]] = {}
    by_eid: dict[str, list[int]] = {}
    for r in indices:
        e = entries[r]
        key = (_fold_name(e.name), e.char_len, e.str_hash)
        by_fp.setdefault(key, []).append(r)
        if e.event_id:
            by_eid.setdefault(e.event_id, []).append(r)
    return by_fp, by_eid


@dataclass(slots=True)
class _AlignCtx:
    """O(N*W) bounded-lookahead aligner for sparse surface/projection drift."""

    messages: Sequence[Message]
    blocks: Sequence[int]
    entries: Sequence[_ResultEntry]
    owned: dict[int, list[int]]
    event_start: int
    block_turns: Sequence[int | None]
    owned_fp: dict[tuple[str, int, int], list[int]] = field(
        default_factory=dict
    )
    owned_eid: dict[str, list[int]] = field(default_factory=dict)
    _bucketed: bool = False

    def _owns_tool(self, t: Message) -> bool:
        content = t.content or ""
        if content == INTERRUPTED_TOOL_RESULT:
            return False  # synthesized placeholders do not identify an owner
        if not self._bucketed:
            self.owned_fp, self.owned_eid = _entry_buckets(
                self.entries, [r for idxs in self.owned.values() for r in idxs]
            )
            self._bucketed = True
        key = _fp_key(t.name, content)
        if any(
            _matches_event(t, self.entries[r])
            for r in self.owned_fp.get(key, ())
        ):
            return True
        if content.startswith(_RESULT_HEADER_PREFIXES):
            eid = _header_event_id(content)
            return any(
                _matches_event(t, self.entries[r])
                for r in self.owned_eid.get(eid, ())
            )
        return False

    def can_pair(self, j: int, step: _CallStep) -> bool:
        if j < self.event_start:
            return False  # static bootstrap blocks are never event attempts
        if not _SessionToolIndex._attempt_matches(
            self.messages[self.blocks[j]].tool_calls, step
        ):
            return False
        if any(c[2] for c in step.calls):
            return True
        turn = self.block_turns[j]
        if turn is not None and step.origin[0] >= 0 and turn != step.origin[0]:
            return False
        tools = _leading_tools(self.messages, self.blocks[j])
        if not tools or step.seq in self.owned:
            return True
        return not any(self._owns_tool(t) for t in tools)

    def next_attempt(
        self, attempts: Sequence[_CallStep], i: int, j: int
    ) -> int:
        limit = min(len(attempts), i + _ALIGN_WINDOW + 1)
        for di in range(1, limit - i):
            if self.can_pair(j, attempts[i + di]):
                return di
        return 0

    def next_block(self, attempts: Sequence[_CallStep], i: int, j: int) -> int:
        limit = min(len(self.blocks), j + _ALIGN_WINDOW + 1)
        for dj in range(1, limit - j):
            if self.can_pair(j + dj, attempts[i]):
                return dj
        return 0

    @staticmethod
    def _is_anchor(step: _CallStep, owned: dict[int, list[int]]) -> bool:
        return step.seq in owned or any(c[2] for c in step.calls)

    def _accept(
        self, step: _CallStep, i: int, j: int, suffix_anchors: list[int]
    ) -> bool:
        if not self.can_pair(j, step):
            return False
        scarce = suffix_anchors[i + 1] >= len(self.blocks) - j
        return not (scarce and not self._is_anchor(step, self.owned))

    def _prefer_sync_block(
        self, step: _CallStep, j: int, *, rem_attempts: int
    ) -> bool:
        if len(self.blocks) - max(j, self.event_start) <= rem_attempts:
            return False
        indices = self.owned.get(step.seq)
        if not indices or _leading_tools(self.messages, self.blocks[j]):
            return False
        limit = min(len(self.blocks), j + _ALIGN_WINDOW + 1)
        for jj in range(max(j + 1, self.event_start), limit):
            tools = _leading_tools(self.messages, self.blocks[jj])
            if tools and _matches_event(tools[0], self.entries[indices[0]]):
                return True
        return False

    def _skip(
        self, attempts: Sequence[_CallStep], i: int, j: int
    ) -> tuple[int, int]:
        di = self.next_attempt(attempts, i, j)
        dj = self.next_block(attempts, i, j)
        keep_anchor = di > 0 and attempts[i].seq in self.owned
        if dj > 0 and (di == 0 or dj < di or (dj == di and keep_anchor)):
            return 0, dj
        if di > 0:
            return di, 0
        # Beyond the lookahead window: resynchronize locally instead of
        # abandoning the rest of the transcript.
        surplus_attempts = len(attempts) - i > len(self.blocks) - j
        return (1, 0) if surplus_attempts else (0, 1)

    def run(self, attempts: Sequence[_CallStep], start: int) -> dict[int, int]:
        ord_map: dict[int, int] = {}
        n = len(attempts)
        suffix_anchors = [0] * (n + 1)
        for k in range(n - 1, -1, -1):
            suffix_anchors[k] = suffix_anchors[k + 1] + int(
                self._is_anchor(attempts[k], self.owned)
            )
        i, j = 0, start
        while i < n and j < len(self.blocks):
            step = attempts[i]
            if self._accept(
                step, i, j, suffix_anchors
            ) and not self._prefer_sync_block(step, j, rem_attempts=n - i):
                ord_map[step.seq] = j
                i += 1
                j += 1
                continue
            si, sj = self._skip(attempts, i, j)
            i += si
            j += sj
        return ord_map


class _SessionToolIndex:
    """Ordered tool-result provenance for one session's current surface."""

    def __init__(self) -> None:
        self.results: list[_ResultEntry] = []
        self.last_seq = 0
        # Every non-rejected ASSISTANT_MESSAGE(APPEND) with tool_calls, in the
        # exact order ProjectionState projects them (including multi-attempt
        # steps whose earlier attempts kept tool_calls).
        self._attempts: list[_CallStep] = []
        self._ord_by_seq: dict[int, int] = {}
        self._by_origin: dict[tuple[int, int], list[_CallStep]] = {}
        self._consumed: dict[int, set[int]] = {}
        self._rejected: dict[tuple[int, int], int] = {}
        self._user_turns: list[tuple[int, int, str]] = []
        self._pending_inputs: OrderedDict[str, str] = OrderedDict()
        self._input_turns: dict[str, int] = {}
        self._approval_tools: list[tuple[int, str]] = []

    def _rebuild_attempts(self) -> None:
        self._ord_by_seq = {s.seq: i for i, s in enumerate(self._attempts)}
        live = set(self._ord_by_seq)
        self._consumed = {
            sq: c for sq, c in self._consumed.items() if sq in live
        }
        self._by_origin = {}
        for s in self._attempts:
            self._by_origin.setdefault(s.origin, []).append(s)

    def _drop_step(self, origin: tuple[int, int], seq: int) -> None:
        self._rejected[origin] = seq
        if self._by_origin.pop(origin, None):
            self._attempts = [s for s in self._attempts if s.origin != origin]
            self._rebuild_attempts()

    def absorb_rejections(self, events: Sequence[Event]) -> None:
        """Self-heal when a richer snapshot reveals non-surface rejections."""
        for e in events:
            origin = (e.turn, e.step)
            if (
                e.event_type == EventType.TOOL_BATCH_REJECTED
                and origin not in self._rejected
            ):
                self._drop_step(origin, e.seq)

    def _apply_epoch(self, e: Event) -> None:
        cut = _epoch_cut(e)
        self.results = [r for r in self.results if r.seq >= cut]
        self._attempts = [s for s in self._attempts if s.seq >= cut]
        self._rebuild_attempts()
        self._rejected = {
            o: sq for o, sq in self._rejected.items() if sq >= cut
        }
        self._user_turns = [u for u in self._user_turns if u[0] >= cut]
        self._pending_inputs.clear()
        self._input_turns.clear()
        self._approval_tools = [a for a in self._approval_tools if a[0] >= cut]
        # Surface snapshots list EPOCH(seq=N) before the retained tail
        # [cut, N). Lower the cursor to accept that tail on a fresh rebuild,
        # without re-accepting retained events already indexed live.
        indexed = max(
            [cut - 1, *(r.seq for r in self.results)]
            + [s.seq for s in self._attempts]
            + [u[0] for u in self._user_turns]
        )
        self.last_seq = max(cut - 1, indexed)

    @staticmethod
    def _take_call_slot(
        calls: tuple[tuple[str, str, str, str], ...],
        used: set[int],
        cid: str,
        name: str | None,
    ) -> int | None:
        fallback: int | None = None
        for k, (step_cid, step_name, _op, _args) in enumerate(calls):
            if k in used or step_cid != cid:
                continue
            if not name or _fold_name(step_name) == _fold_name(name):
                return k
            if fallback is None:
                fallback = k
        return fallback

    def _consume_step_slot(
        self, origin: tuple[int, int], cid: str, name: str | None
    ) -> tuple[str, tuple[int, int, int], int] | None:
        # nextloop only persists ASSISTANT_MESSAGE(APPEND, visible=True) with
        # tool_calls when the response enters dispatch; recovery also walks
        # visible attempts FIFO. Using surface FIFO keeps incremental feeds and
        # post-evict load_surface replays identical without non-surface events.
        duplicate = False
        for step in self._by_origin.get(origin, ()):
            calls = step.calls
            used = self._consumed.setdefault(step.seq, set())
            k = self._take_call_slot(calls, used, cid, name)
            if k is not None:
                used.add(k)
                if calls[k][2]:
                    return (f"op:{calls[k][2]}", _UnknownOrigin, step.seq)
                return ("", (origin[0], origin[1], k), step.seq)
            if cid and any(c[0] == cid for c in calls):
                duplicate = True
        if duplicate:
            return ("", (origin[0], origin[1], -1), 0)  # taken slot
        return None

    def _owner_ref(
        self, e: Event, cid: str, name: str | None
    ) -> tuple[str, tuple[int, int, int], int]:
        """Return (op_key, immutable_origin, owner_seq); (-1,-1,-1) = unknown."""
        op = str(e.payload.get("operation_id") or "")
        if op:
            return (f"op:{op}", _UnknownOrigin, 0)
        raw_turn = e.payload.get("origin_turn")
        raw_step = e.payload.get("origin_step")
        origin = (_int_or(raw_turn, e.turn), _int_or(raw_step, e.step))
        if origin in self._by_origin:
            return self._consume_step_slot(origin, cid, name) or (
                "",
                _UnknownOrigin,
                0,
            )
        explicit = raw_turn is not None or raw_step is not None
        compacted = bool(
            self._attempts and origin[0] < self._attempts[0].origin[0]
        )
        if explicit or compacted or origin in self._rejected:
            return ("", (origin[0], origin[1], -1), 0)
        return ("", _UnknownOrigin, 0)

    def _record_assistant(
        self, seq: int, e: Event, msg: Mapping[str, object]
    ) -> None:
        origin = (e.turn, e.step)
        if origin in self._rejected:
            return
        calls = msg.get("tool_calls")
        if not calls or not isinstance(calls, Sequence):
            return
        step = _CallStep(
            seq,
            origin,
            tuple(
                (
                    _clean_cid(str(c.get("call_id") or "")),
                    str(c.get("name") or ""),
                    str(c.get("operation_id") or ""),
                    str(c.get("arguments") or "")[:64],
                )
                for c in calls
                if isinstance(c, Mapping)
            ),
        )
        if not step.calls:
            return
        self._ord_by_seq[seq] = len(self._attempts)
        self._attempts.append(step)
        self._by_origin.setdefault(origin, []).append(step)

    def _record_result(self, e: Event, msg: Mapping[str, object]) -> None:
        content = str(msg.get("content") or "")
        raw_name = msg.get("name")
        name = str(raw_name) if raw_name else None
        cid = _clean_cid(
            str(e.payload.get("call_id") or msg.get("tool_call_id") or "")
        )
        owner_key, origin, owner_seq = self._owner_ref(e, cid, name)
        self.results.append(
            _ResultEntry(
                e.seq,
                e.event_id,
                owner_key,
                origin,
                owner_seq,
                cid,
                name,
                len(content),
                hash(content),
                content[:96],
            )
        )
        if (
            e.event_type == EventType.TOOL_RESULT
            and e.payload.get("origin_kind") == "approval"
        ):
            self._approval_tools.append((e.seq, content))

    def _feed_surface(self, e: Event) -> None:
        msg = e.payload.get("message")
        if not isinstance(msg, Mapping):
            return
        role = msg.get("role")
        if e.event_type == EventType.ASSISTANT_MESSAGE:
            if role == _ROLE_ASSISTANT:
                self._record_assistant(e.seq, e, msg)
        elif (
            e.event_type
            in (EventType.TOOL_RESULT, EventType.RECONCILIATION_RESULT)
            and role == _ROLE_TOOL
        ):
            self._record_result(e, msg)
        elif e.event_type == EventType.USER_MESSAGE and role == "user":
            input_id = str(e.payload.get("input_id") or "")
            self._pending_inputs.pop(input_id, None)
            self._input_turns.pop(input_id, None)
            self._user_turns.append(
                (e.seq, e.turn, str(msg.get("content") or ""))
            )

    def _record_input_accepted(self, e: Event) -> None:
        input_id = str(e.payload.get("input_id") or "")
        if input_id:
            self._pending_inputs.pop(input_id, None)
            self._pending_inputs[input_id] = str(e.payload.get("content") or "")
            self._input_turns[input_id] = e.turn

    def _max_inbox_copies(self, turn: int | None) -> int:
        if turn is None:
            return 0
        return sum(
            1
            for iid in self._pending_inputs
            if self._input_turns.get(iid) == turn
        )

    def feed(self, events: Sequence[Event]) -> None:
        if not events:
            return
        # Monotonic seq watermark deduplicates concurrent load_surface +
        # notify_committed interleavings that observe the same commit twice.
        high_water = self.last_seq
        for e in events:
            if e.seq > high_water:
                high_water = e.seq
            if e.seq <= self.last_seq:
                continue
            if e.surface_op == SurfaceOp.EPOCH:
                self._apply_epoch(e)
                continue
            self.last_seq = e.seq
            if e.event_type == EventType.TOOL_BATCH_REJECTED:
                self._drop_step((e.turn, e.step), e.seq)
            elif e.event_type == EventType.INPUT_ACCEPTED:
                self._record_input_accepted(e)
            elif e.surface_op == SurfaceOp.APPEND:
                self._feed_surface(e)
        self.last_seq = max(self.last_seq, high_water)

    @staticmethod
    def _call_matches(
        tc: ToolCall, recorded: tuple[str, str, str, str]
    ) -> bool:
        cid, name, op, args = recorded
        return (
            (not op or tc.operation_id == op)
            and (not cid or _clean_cid(tc.call_id) == cid)
            and (not name or _name_eq(tc.name, name))
            and (not args or (tc.arguments or "")[:64] == args)
        )

    @classmethod
    def _attempt_matches(
        cls, calls: tuple[ToolCall, ...], step: _CallStep
    ) -> bool:
        return len(calls) == len(step.calls) and all(
            cls._call_matches(tc, recorded)
            for tc, recorded in zip(calls, step.calls, strict=True)
        )

    @staticmethod
    def _skip_few_shot_tools(messages: Sequence[Message], start: int) -> int:
        end = start
        while end < len(messages) and messages[end].role == _ROLE_TOOL:
            end += 1
        return end

    def _approval_inject_pos(
        self, messages: Sequence[Message], head_end: int | None
    ) -> int | None:
        if not self._approval_tools:
            return None
        appr_seq, appr_content = self._approval_tools[-1]
        start = head_end or 0
        tool_pos = [
            i
            for i in range(start, len(messages))
            if messages[i].role == _ROLE_TOOL
        ]
        if len(tool_pos) == len(self.results):
            for r in range(len(self.results) - 1, -1, -1):
                if self.results[r].seq == appr_seq:
                    return tool_pos[r] + 1
        for t in range(len(messages) - 1, start - 1, -1):
            if (
                messages[t].role == _ROLE_TOOL
                and (messages[t].content or "") == appr_content
            ):
                return t + 1
        return None

    def _align_committed_suffix(
        self,
        messages: Sequence[Message],
        users: list[int],
        ordinal: int,
    ) -> int | None:
        """Two-pointer backward alignment of committed users onto plain users.

        Returns the plain-user index of `turn`'s first USER_MESSAGE, or None.
        """
        e = len(self._user_turns) - 1
        u = len(users) - 1
        while u >= ordinal and e >= ordinal:
            if (messages[users[u]].content or "") != self._user_turns[e][2]:
                return None
            e -= 1
            u -= 1
        return u + 1 if e < ordinal and u >= ordinal else None

    def _turn_inject_positions(
        self,
        messages: Sequence[Message],
        users: list[int],
        k: int,
        turn: int,
        tail: int,
    ) -> list[int]:
        ordinal = next(
            (u for u, ev in enumerate(self._user_turns) if ev[1] == turn),
            None,
        )
        if ordinal is None:
            return [tail]
        p = self._align_committed_suffix(messages, users, ordinal)
        if p is not None:
            return [users[p] - k, tail]
        return [tail]

    def _pending_inject_positions(
        self,
        messages: Sequence[Message],
        head_end: int | None,
        turn: int | None,
        non_event_tail: set[int] | None = None,
    ) -> list[int]:
        """Mirror ProjectionState.project's pending-input injection slots."""
        if not self._pending_inputs:
            return []
        appr_pos = self._approval_inject_pos(messages, head_end)
        if appr_pos is not None:
            return [appr_pos]
        start = head_end or 0
        last = self._user_turns[-1][2] if self._user_turns else None
        tail_ignored = (
            non_event_tail
            if non_event_tail is not None
            else _trailing_non_event_users(
                messages,
                self._pending_inputs,
                start,
                last,
                len(self._user_turns),
                self._max_inbox_copies(turn),
            )
        )
        k = len(self._pending_inputs)
        tail = len(messages) - k
        users = [
            i
            for i in range(start, len(messages))
            if i not in tail_ignored and _is_plain_user(messages[i])
        ]
        if turn is None:
            return [(users[-1] - k) if users else -1, tail]
        return self._turn_inject_positions(messages, users, k, turn, tail)

    def _event_layout(
        self,
        messages: Sequence[Message],
        blocks: list[int],
        bootstrap: Sequence[Message] | None,
        turn: int | None = None,
    ) -> tuple[int, list[int | None]]:
        """Locate the first event block and each event block's committed turn.

        Uses the exact LoopConfig bootstrap prefix when supplied; otherwise
        anchors on committed USER_MESSAGE events matched in order, so static
        bootstrap demos (even containing user messages or identical outputs)
        are never mistaken for event turns.
        """
        head_end = _head_end(messages, bootstrap)
        last = self._user_turns[-1][2] if self._user_turns else None
        non_event_tail = _trailing_non_event_users(
            messages,
            self._pending_inputs,
            head_end or 0,
            last,
            len(self._user_turns),
            self._max_inbox_copies(turn),
        )
        inject = self._pending_inject_positions(
            messages, head_end, turn, non_event_tail
        )
        pending = _pending_user_indices(
            messages, self._pending_inputs, head_end, inject
        )
        matched = _match_user_turns(
            messages, self._user_turns, head_end, pending, non_event_tail
        )
        event_pos = _first_event_pos(messages, matched, head_end)
        event_start = next(
            (k for k, pos in enumerate(blocks) if pos >= event_pos), len(blocks)
        )
        block_turns: list[int | None] = [None] * len(blocks)
        cur_turn: int | None = None
        bi = event_start
        for i in range(event_pos, len(messages)):
            if i in matched:
                cur_turn = matched[i]
            if bi < len(blocks) and blocks[bi] == i:
                block_turns[bi] = cur_turn
                bi += 1
        return event_start, block_turns

    def _fast_align(self, ctx: _AlignCtx, prefix: int) -> _Alignment | None:
        blocks = ctx.blocks
        if len(blocks) - prefix != len(self._attempts):
            return None
        if not all(
            ctx.can_pair(j, step)
            for j, step in zip(
                range(prefix, len(blocks)), self._attempts, strict=True
            )
        ):
            return None
        prefix_end = (
            self._skip_few_shot_tools(ctx.messages, blocks[prefix - 1] + 1)
            if prefix
            else 0
        )
        return _Alignment(prefix, prefix_end)

    def _align(
        self,
        messages: Sequence[Message],
        bootstrap: Sequence[Message] | None = None,
        turn: int | None = None,
    ) -> _Alignment:
        attempts = self._attempts
        blocks = [
            i
            for i, m in enumerate(messages)
            if m.role == _ROLE_ASSISTANT and m.tool_calls
        ]
        if not attempts:
            end = (
                self._skip_few_shot_tools(messages, blocks[-1] + 1)
                if blocks
                else 0
            )
            return _Alignment(len(blocks), end)
        start, block_turns = self._event_layout(
            messages, blocks, bootstrap, turn
        )
        owned = _entries_by_owner(self.results, attempts)
        ctx = _AlignCtx(
            messages, blocks, self.results, owned, start, block_turns
        )
        if len(blocks) - len(attempts) == start:
            fast = self._fast_align(ctx, start)
            if fast is not None:
                return fast
        ord_map = ctx.run(attempts, start)
        prefix = min(ord_map.values()) if ord_map else start
        skip = max(start, prefix)
        prefix_end = (
            self._skip_few_shot_tools(messages, blocks[skip - 1] + 1)
            if skip
            else 0
        )
        return _Alignment(prefix, prefix_end, ord_map)

    def _resolve_key(self, p: _ResultEntry, align: _Alignment) -> str:
        if p.owner_key:
            return p.owner_key
        turn, step, k = p.origin
        if turn < 0:
            return ""
        if align.ord_override is not None:
            ord_n = align.ord_override.get(p.owner_seq)
        else:
            inner = self._ord_by_seq.get(p.owner_seq)
            ord_n = align.prefix + inner if inner is not None else None
        if ord_n is not None and k >= 0:
            return f"coord:{ord_n}:{k}"
        if p.owner_seq and p.owner_seq in self._ord_by_seq:
            # The originating attempt is still live; only its ordinal is
            # uncertain. Fall back to local pairing rather than dropping a
            # real result as a compacted orphan.
            return ""
        return f"raw:{turn}:{step}:{k}"

    def _owner_positions(self, align: _Alignment) -> dict[str, int]:
        positions: dict[str, int] = {}
        for r, entry in enumerate(self.results):
            key = self._resolve_key(entry, align)
            if key:
                positions.setdefault(key, r)
        return positions

    def _claim_entry(
        self,
        m: Message,
        adj_keys: tuple[str, ...],
        align: _Alignment,
        consumed: list[bool],
        j: int,
        owner_pos: dict[str, int],
    ) -> int:
        entries = self.results
        seq_hit = j < len(entries) and _matches_event(m, entries[j])
        if not adj_keys:
            return j if seq_hit else -1
        if seq_hit and self._resolve_key(entries[j], align) in adj_keys:
            return j
        # Adjacent anchors claim only their own block's entry; never steal a
        # later block's identical output when this block has no entry.
        for key in adj_keys:
            r = owner_pos.get(key, -1)
            if r >= 0 and not consumed[r] and _matches_event(m, entries[r]):
                return r
        return -1

    def _resolve_alignment(
        self,
        messages: Sequence[Message],
        bootstrap: Sequence[Message] | None = None,
        turn: int | None = None,
    ) -> _Alignment | None:
        align = self._align(messages, bootstrap, turn)
        if not self.results and any(
            m.role == _ROLE_TOOL for m in messages[align.prefix_end :]
        ):
            return None
        return align

    def resolve(
        self, messages: Sequence[Message], *, align: _Alignment | None = None
    ) -> _Resolution | None:
        """Align tool messages to entries in event commit order."""
        entries = self.results
        bounds = (
            align if align is not None else self._resolve_alignment(messages)
        )
        if bounds is None:
            return None
        owners: dict[int, str] = {}
        j = 0
        for i in range(bounds.prefix_end, len(messages)):
            m = messages[i]
            if (
                m.role == _ROLE_TOOL
                and j < len(entries)
                and _matches_event(m, entries[j])
            ):
                owners[i] = self._resolve_key(entries[j], bounds)
                j += 1
        return (
            _Resolution(owners, bounds.prefix_end)
            if j == len(entries)
            else None
        )

    @staticmethod
    def _block_keys(m: Message, asst_ord: int) -> tuple[str, ...]:
        return tuple(
            f"op:{c.operation_id}"
            if c.operation_id
            else f"coord:{asst_ord}:{k}"
            for k, c in enumerate(m.tool_calls)
        )

    def _anchor_claim(
        self,
        m: Message,
        bounds: _Alignment,
        consumed: list[bool],
        j: int,
        owner_pos: dict[str, int],
        adj_keys: tuple[str, ...],
    ) -> tuple[int, int]:
        entries = self.results
        cursor = j
        while cursor < len(entries) and consumed[cursor]:
            cursor += 1
        r = self._claim_entry(m, adj_keys, bounds, consumed, cursor, owner_pos)
        return r, cursor

    def resolve_anchored(
        self, messages: Sequence[Message], *, align: _Alignment | None = None
    ) -> _Resolution | None:
        """Bind each assistant block's adjacent tools to their exact owner.

        Used on already wire-valid transcripts so identical low-entropy
        outputs committed out of order are not re-swapped on every request.
        """
        entries = self.results
        bounds = (
            align if align is not None else self._resolve_alignment(messages)
        )
        if bounds is None:
            return None
        owners: dict[int, str] = {}
        consumed = [False] * len(entries)
        owner_pos = self._owner_positions(bounds)
        asst_ord = bounds.prefix
        adj_keys: tuple[str, ...] = ()
        j = 0
        for i in range(bounds.prefix_end, len(messages)):
            m = messages[i]
            if m.role == _ROLE_ASSISTANT and m.tool_calls:
                adj_keys = self._block_keys(m, asst_ord)
                asst_ord += 1
                continue
            if m.role != _ROLE_TOOL:
                adj_keys = ()
                continue
            r, j = self._anchor_claim(
                m, bounds, consumed, j, owner_pos, adj_keys
            )
            if r >= 0:
                consumed[r] = True
                owners[i] = self._resolve_key(entries[r], bounds)
        return _Resolution(owners, bounds.prefix_end) if all(consumed) else None


@dataclass(slots=True)
class _LoadGuard:
    generation: int = 0
    pending: list[Event] = field(default_factory=list)


class ToolProvenanceRegistry:
    """Bounded LRU cache of per-session tool provenance."""

    def __init__(self, max_sessions: int = 256) -> None:
        self._max = max_sessions
        self._by_session: OrderedDict[str, _SessionToolIndex] = OrderedDict()
        self._loads: dict[str, list[_LoadGuard]] = {}
        self._generations: dict[str, int] = {}
        self._seeded: dict[str, tuple[int, int]] = {}
        self._bootstrap: dict[str, tuple[Message, ...]] = {}

    def set_bootstrap(
        self, session_id: str, bootstrap: Sequence[Message]
    ) -> None:
        """Pin the session's static LoopConfig bootstrap prefix (if any)."""
        if bootstrap:
            self._bootstrap[session_id] = tuple(bootstrap)
        else:
            self._bootstrap.pop(session_id, None)

    def bootstrap_for(
        self, session_id: str | None
    ) -> tuple[Message, ...] | None:
        return self._bootstrap.get(session_id) if session_id else None

    def _bump(self, session_id: str) -> None:
        if session_id in self._loads:
            self._generations[session_id] = (
                self._generations.get(session_id, 0) + 1
            )
        else:
            self._generations.pop(session_id, None)

    def get(self, session_id: str | None) -> _SessionToolIndex | None:
        if not session_id:
            return None
        idx = self._by_session.get(session_id)
        if idx is not None:
            self._by_session.move_to_end(session_id)
        return idx

    def reset(self, session_id: str) -> _SessionToolIndex:
        idx = _SessionToolIndex()
        self._by_session[session_id] = idx
        self._by_session.move_to_end(session_id)
        while len(self._by_session) > self._max:
            evicted_sid, _ = self._by_session.popitem(last=False)
            self._seeded.pop(evicted_sid, None)
            self._bootstrap.pop(evicted_sid, None)
        return idx

    def evict(self, session_id: str) -> None:
        self._by_session.pop(session_id, None)
        self._seeded.pop(session_id, None)
        self._bootstrap.pop(session_id, None)
        self._bump(session_id)
        for guard in self._loads.get(session_id, ()):
            guard.pending.clear()

    def begin_load(self, session_id: str) -> _LoadGuard:
        guard = _LoadGuard(generation=self._generations.get(session_id, 0))
        self._loads.setdefault(session_id, []).append(guard)
        return guard

    def end_load(self, session_id: str, guard: _LoadGuard) -> None:
        guards = self._loads.get(session_id)
        if guards is not None:
            guards.remove(guard)
            if not guards:
                del self._loads[session_id]

    def _reuse_live_index(
        self,
        session_id: str,
        existing: _SessionToolIndex,
        guard: _LoadGuard,
        events: Sequence[Event],
        gen: int,
        high_water: int | None,
    ) -> None:
        # Keep the live index and apply only newer commits, while absorbing any
        # non-surface rejections revealed by a richer snapshot.
        existing.absorb_rejections(events)
        delta = [e for e in guard.pending if e.seq > existing.last_seq]
        if delta:
            existing.feed(delta)
        self._by_session.move_to_end(session_id)
        if high_water is not None:
            self._seeded[session_id] = (
                gen,
                max(high_water, existing.last_seq),
            )

    def apply_load(
        self,
        session_id: str,
        guard: _LoadGuard,
        events: Sequence[Event],
        *,
        high_water: int | None = None,
    ) -> None:
        snapshot_seq = max((e.seq for e in events), default=0)
        tail = [e for e in guard.pending if e.seq > snapshot_seq]
        epoch_ev = next(
            (e for e in reversed(tail) if e.surface_op == SurfaceOp.EPOCH), None
        )
        gen = self._generations.get(session_id, 0)
        stale = guard.generation != gen
        if stale and epoch_ev is None:
            return  # evicted/deleted during the read with no EPOCH to replay
        existing = self._by_session.get(session_id)
        if (
            not stale
            and existing is not None
            and existing.last_seq >= snapshot_seq
        ):
            self._reuse_live_index(
                session_id, existing, guard, events, gen, high_water
            )
            return
        cut = _epoch_cut(epoch_ev) if epoch_ev is not None else 0
        base = _merge_inflight(events, guard.pending, cut)
        idx = self.reset(session_id)
        idx.feed(base)
        if tail:
            idx.feed(tail)
        if high_water is not None:
            self._seeded[session_id] = (
                gen,
                tail[-1].seq if tail else high_water,
            )
        else:
            self._seeded.pop(session_id, None)

    def consume_seed(self, session_id: str, last_seq: int) -> bool:
        """Consume a full-load seed token matching (generation, last_seq)."""
        if (
            last_seq >= 0
            and session_id in self._by_session
            and self._seeded.get(session_id)
            == (self._generations.get(session_id, 0), last_seq)
        ):
            del self._seeded[session_id]
            return True
        return False

    def notify_committed(
        self, session_id: str, events: Sequence[Event]
    ) -> None:
        """Single broadcast path for append / attach_writer_checked commits."""
        self._seeded.pop(session_id, None)
        idx = self._by_session.get(session_id)
        # Only invalidate in-flight loads when a live index needs protection;
        # cold sessions have no stale cache, and their pending queue replays
        # pre-EPOCH snapshots through epoch_ev while post-EPOCH snapshots are
        # already complete.
        if idx is not None and any(
            e.surface_op == SurfaceOp.EPOCH for e in events
        ):
            self._bump(session_id)
        for guard in self._loads.get(session_id, ()):
            guard.pending.extend(events)
        if idx is not None:
            idx.feed(events)


def _merge_inflight(
    events: Sequence[Event], pending: Sequence[Event], cut: int
) -> list[Event]:
    base = [e for e in events if e.seq >= cut]
    if not pending:
        return base
    snapshot_seq = max((e.seq for e in events), default=0)
    present = {e.seq for e in events}
    missing = [
        e
        for e in pending
        if cut <= e.seq <= snapshot_seq
        and e.seq not in present
        and e.surface_op != SurfaceOp.EPOCH
    ]
    if not missing:
        return base
    # Splice non-surface commits (e.g. TOOL_BATCH_REJECTED) that landed while
    # the snapshot was in flight into seq order, keeping EPOCH markers ahead
    # of their retained tail.
    return sorted(
        (*base, *missing),
        key=lambda e: (e.surface_op != SurfaceOp.EPOCH, e.seq),
    )


TOOL_PROVENANCE = ToolProvenanceRegistry()


class ProvenanceEventStore(EventStoreWrapper):
    """EventStore decorator that keeps TOOL_PROVENANCE synchronized."""

    def __init__(
        self,
        store: EventStore,
        registry: ToolProvenanceRegistry | None = None,
    ) -> None:
        super().__init__(store)
        self._prov = registry if registry is not None else TOOL_PROVENANCE

    async def load_surface(self, session_id: str) -> Sequence[Event]:
        guard = self._prov.begin_load(session_id)
        try:
            events = await super().load_surface(session_id)
        finally:
            self._prov.end_load(session_id, guard)
        self._prov.apply_load(session_id, guard, events)
        return events

    async def load_session_state(
        self, session_id: str
    ) -> tuple[SessionSummary, tuple[Event, ...]] | None:
        loader = getattr(self._store, "load_session_state", None)
        if not callable(loader):
            return None
        guard = self._prov.begin_load(session_id)
        try:
            state = await loader(session_id)
        finally:
            self._prov.end_load(session_id, guard)
        if state is not None:
            self._prov.apply_load(
                session_id, guard, state[1], high_water=state[0].last_seq
            )
        return cast("tuple[SessionSummary, tuple[Event, ...]] | None", state)

    async def load_turn_range(
        self, session_id: str, from_turn: int, to_turn: int | None
    ) -> Sequence[Event]:
        loader = getattr(self._store, "load_turn_range", None)
        if callable(loader):
            return cast(
                "Sequence[Event]", await loader(session_id, from_turn, to_turn)
            )
        return tuple(
            e
            for e in await self.load_recovery(session_id)
            if e.turn >= from_turn and (to_turn is None or e.turn <= to_turn)
        )

    async def attach_session_writer(
        self, session_id: str, *, input_id: str, content: str
    ) -> SessionAttach | None:
        attach = getattr(self._store, "attach_session_writer", None)
        if not callable(attach):
            return None
        attached: SessionAttach | None = await attach(
            session_id, input_id=input_id, content=content
        )
        # The underlying attach commits surface + initial events atomically;
        # no await between here and seeding keeps the index in sync.
        if (
            attached is not None
            and attached.replayed is None
            and not attached.approval_pending
        ):
            last = (
                attached.summary.last_seq
                if attached.summary is not None
                else -1
            )
            if not self._prov.consume_seed(session_id, last):
                surface = (
                    tuple(e for e in attached.surface if e.seq <= last)
                    if last >= 0
                    else attached.surface
                )
                self._prov.reset(session_id).feed(surface)
            if attached.initial_committed:
                self._prov.notify_committed(
                    session_id, attached.initial_committed
                )
        return attached

    async def append(
        self,
        session_id: str,
        writer_epoch: int,
        expected_seq: int,
        events: Sequence[NewEvent],
    ) -> Sequence[Event]:
        committed = await super().append(
            session_id, writer_epoch, expected_seq, events
        )
        if committed:
            self._prov.notify_committed(session_id, committed)
        return committed

    @staticmethod
    def _committed_initial_events(
        session_id: str,
        epoch: int,
        last_seq: int,
        history: Sequence[Event],
        initial_events: Sequence[NewEvent],
    ) -> tuple[Event, ...]:
        base_seq = last_seq - len(initial_events)
        if len(history) == last_seq and all(
            h.event_id == d.event_id
            for h, d in zip(history[base_seq:], initial_events, strict=True)
        ):
            return tuple(history[base_seq:])
        occurred_at = datetime.now(UTC).isoformat()
        return tuple(
            Event(
                session_id=session_id,
                seq=base_seq + offset + 1,
                turn=draft.turn,
                step=draft.step,
                attempt=draft.attempt,
                writer_epoch=epoch,
                event_id=draft.event_id,
                event_type=draft.event_type,
                surface_op=draft.surface_op,
                payload=draft.payload,
                occurred_at=occurred_at,
            )
            for offset, draft in enumerate(initial_events)
        )

    async def attach_writer_checked(
        self,
        session_id: str,
        check: HistoryCheck,
        *,
        force: bool = False,
        initial_events: Sequence[NewEvent] = (),
    ) -> tuple[int, int, int, Sequence[Event]]:
        native_checked = callable(
            getattr(self._store, "attach_writer_checked", None)
        )
        (
            epoch,
            last_seq,
            last_turn,
            history,
        ) = await super().attach_writer_checked(
            session_id, check, force=force, initial_events=initial_events
        )
        # Fallback super() routes initial_events through self.append (already
        # broadcast); only native attach_writer_checked needs notification here.
        if initial_events and native_checked:
            committed = self._committed_initial_events(
                session_id, epoch, last_seq, history, initial_events
            )
            self._prov.notify_committed(session_id, committed)
        return epoch, last_seq, last_turn, history

    async def delete_session(self, session_id: str) -> None:
        self._prov.evict(session_id)
        await super().delete_session(session_id)


class _Pairing:
    """Shared slot model + emitter for both indexed and storeless pairing."""

    def __init__(
        self, messages: tuple[Message, ...], *, prefix_end: int = 0
    ) -> None:
        self.messages = messages
        self.prefix_end = prefix_end
        self.asst_keys: dict[int, list[str]] = {}
        self.slots: dict[str, _Slot] = {}
        self.fifo_named: dict[tuple[str, str], deque[str]] = {}
        self.fifo_any: dict[str, deque[str]] = {}
        self.bound: set[int] = set()
        self.total_tools = 0
        self.indexed = False
        asst_ord = 0
        for i, m in enumerate(messages):
            if m.role == _ROLE_TOOL:
                self.total_tools += 1
            elif m.role == _ROLE_ASSISTANT and m.tool_calls:
                self._add_assistant(i, m.tool_calls, asst_ord)
                asst_ord += 1

    def _add_assistant(
        self, i: int, calls: tuple[ToolCall, ...], asst_ord: int
    ) -> None:
        keys: list[str] = []
        for k, c in enumerate(calls):
            op = c.operation_id or ""
            key = f"op:{op}" if op else f"coord:{asst_ord}:{k}"
            if key in self.slots:
                key = f"{key}#{i}:{k}"
            raw_cid = _clean_cid(c.call_id)
            name = c.name
            fname = _fold_name(name)
            cid = raw_cid or f"call_{op or f'{asst_ord}_{k}'}"
            self.slots[key] = _Slot(key, cid, raw_cid, name, i)
            keys.append(key)
            if i >= self.prefix_end:
                # Bootstrap few-shot slots only pair with their own adjacent
                # examples; late real results must never bind into the prefix.
                self.fifo_any.setdefault(cid, deque()).append(key)
                self.fifo_named.setdefault((cid, fname), deque()).append(key)
                if raw_cid != cid:
                    # Empty raw call_id: late real results also carry "",
                    # while cid was synthesized for wire validity.
                    self.fifo_any.setdefault(raw_cid, deque()).append(key)
                    self.fifo_named.setdefault(
                        (raw_cid, fname), deque()
                    ).append(key)
        self.asst_keys[i] = keys

    def _pop_unfilled(self, queue: deque[str], before_idx: int) -> str | None:
        while queue:
            key = queue[0]
            slot = self.slots[key]
            if slot.result_idx is not None:
                queue.popleft()
                continue
            return key if slot.msg_idx < before_idx else None
        return None

    def _unique_cid(self, cid: str) -> bool:
        return bool(cid) and len(self.fifo_any.get(cid, ())) == 1

    def _match_adjacent(self, m: Message, keys: list[str]) -> _Slot | None:
        cid = _clean_cid(m.tool_call_id)
        matches = [
            self.slots[key]
            for key in keys
            if self.slots[key].result_idx is None
            and cid in (self.slots[key].call_id, self.slots[key].raw_call_id)
        ]
        exact = next(
            (
                c
                for c in matches
                if not m.name or _fold_name(c.name) == _fold_name(m.name)
            ),
            None,
        )
        if exact is not None:
            return exact
        # Name disambiguates reused call_ids; tolerate a provider name mismatch
        # only when cid is empty or globally unique in the transcript.
        if matches and (not cid or self._unique_cid(cid)):
            return matches[0]
        return None

    def _bind_adjacent(self, m: Message, j: int, keys: list[str]) -> bool:
        slot = self._match_adjacent(m, keys)
        if slot is None:
            return False
        slot.result_idx = j
        self.bound.add(j)
        return True

    def _late_queue(self, cid: str, name: str | None) -> deque[str]:
        empty: deque[str] = deque()
        if not name:
            return self.fifo_any.get(cid, empty)
        named = self.fifo_named.get((cid, _fold_name(name)), empty)
        if named:
            return named
        if self._unique_cid(cid):
            return self.fifo_any.get(cid, empty)
        return empty

    def _bind_late(self, m: Message, j: int) -> None:
        cid = _clean_cid(m.tool_call_id)
        queue = self._late_queue(cid, m.name)
        key = self._pop_unfilled(queue, j)
        if key is not None:
            self.slots[key].result_idx = j
            self.bound.add(j)

    @staticmethod
    def _coord_compatible(m: Message, slot: _Slot) -> bool:
        # Exact call_id (including both-empty legacy IDs); tool names may be
        # case-normalized between streaming ToolCall and tool_result payloads.
        if _clean_cid(m.tool_call_id) != slot.raw_call_id:
            return False
        if not m.name or not slot.name:
            return True
        return _fold_name(m.name) == _fold_name(slot.name)

    def _bind_provenance(self, provenance: dict[int, str]) -> set[int]:
        unslotted: set[int] = set()
        for j, key in provenance.items():
            slot = self.slots.get(key)
            if slot is None or slot.result_idx is not None:
                unslotted.add(j)
                continue
            if key.startswith("coord:") and not self._coord_compatible(
                self.messages[j], slot
            ):
                continue
            slot.result_idx = j
            self.bound.add(j)
        return unslotted

    @staticmethod
    def _skip_orphan(
        j: int, m: Message, provenance: dict[int, str], unslotted: set[int]
    ) -> bool:
        # A synthesized [interrupted] placeholder can share its fingerprint
        # with a compacted orphan entry; let it claim its own adjacent slot
        # (never _bind_late) so f(f(M)) stays identical.
        if j in unslotted and m.content == INTERRUPTED_TOOL_RESULT:
            return False
        return provenance.get(j, "").startswith(("op:", "raw:"))

    def _bind_indexed(self, provenance: dict[int, str]) -> None:
        unslotted = self._bind_provenance(provenance)
        adj_keys: list[str] | None = None
        for j, m in enumerate(self.messages):
            if m.role != _ROLE_TOOL:
                adj_keys = self.asst_keys.get(j)
                continue
            if j in self.bound or self._skip_orphan(
                j, m, provenance, unslotted
            ):
                continue
            self._bind_unindexed(m, j, adj_keys)

    def _bind_unindexed(
        self, m: Message, j: int, adj_keys: list[str] | None
    ) -> None:
        if adj_keys is not None and self._bind_adjacent(m, j, adj_keys):
            return
        if (m.content or "") != INTERRUPTED_TOOL_RESULT:
            self._bind_late(m, j)

    def _bind_local(self) -> None:
        adj_keys: list[str] | None = None
        for j, m in enumerate(self.messages):
            if m.role == _ROLE_TOOL:
                if adj_keys is not None:
                    self._bind_adjacent(m, j, adj_keys)
            else:
                adj_keys = self.asst_keys.get(j)
        for j, m in enumerate(self.messages):
            if m.role == _ROLE_TOOL and j not in self.bound:
                self._bind_late(m, j)

    def bind(self, provenance: dict[int, str] | None) -> None:
        self.indexed = provenance is not None
        if provenance is None:
            self._bind_local()
        else:
            self._bind_indexed(provenance)

    def _adjacent_end(self, i: int) -> int:
        j = i + 1
        while j < len(self.messages) and self.messages[j].role == _ROLE_TOOL:
            j += 1
        return j

    def _block_intact(self, i: int, keys: list[str], end: int) -> bool:
        msgs = self.messages
        return end - i - 1 == len(keys) and all(
            bool(cid := _clean_cid(msgs[i].tool_calls[k].call_id))
            and (r_idx := self.slots[key].result_idx) is not None
            and i < r_idx < end
            and _clean_cid(msgs[r_idx].tool_call_id) == cid
            for k, key in enumerate(keys)
        )

    def is_intact(self) -> bool:
        return self.total_tools == len(self.slots) and all(
            self._block_intact(i, keys, self._adjacent_end(i))
            for i, keys in self.asst_keys.items()
        )

    def _emit_anchors(self, i: int, keys: list[str], out: _Out) -> set[str]:
        end = self._adjacent_end(i)
        anchors = {
            r_idx: self.slots[key]
            for key in keys
            if (r_idx := self.slots[key].result_idx) is not None
            and i < r_idx < end
        }
        emitted: set[str] = set()
        for t_idx in range(i + 1, end):
            anchor = anchors.get(t_idx)
            if anchor is not None:
                out.push_tool(self.messages, t_idx, anchor.call_id)
                emitted.add(anchor.key)
        return emitted

    def _emit_remaining(
        self, keys: list[str], emitted: set[str], out: _Out
    ) -> None:
        late = sorted(
            (r_idx, key)
            for key in keys
            if key not in emitted
            and (r_idx := self.slots[key].result_idx) is not None
        )
        for r_idx, key in late:
            out.push_tool(self.messages, r_idx, self.slots[key].call_id)
            emitted.add(key)

    def _emit_leading_single(
        self, i: int, keys: list[str], end: int, out: _Out
    ) -> set[str]:
        # A single relocated real result placed before the anchors can always be
        # replaced by the separating non-tool message in any LCS, so emitting
        # it in slot order before the anchors preserves the exact minimum indel.
        relocated = [
            (k, r_idx)
            for k, key in enumerate(keys)
            if (r_idx := self.slots[key].result_idx) is not None
            and r_idx >= end
        ]
        if len(relocated) != 1:
            return set()
        k, r_idx = relocated[0]
        anchors = [
            s
            for s, key in enumerate(keys)
            if (idx := self.slots[key].result_idx) is not None and i < idx < end
        ]
        if not anchors or k > min(anchors):
            return set()
        key = keys[k]
        out.push_tool(self.messages, r_idx, self.slots[key].call_id)
        return {key}

    def _emit_assistant(self, i: int, out: _Out) -> None:
        m = self.messages[i]
        keys = self.asst_keys[i]
        norm_calls = tuple(
            c
            if c.call_id == self.slots[key].call_id
            else replace(c, call_id=self.slots[key].call_id)
            for c, key in zip(m.tool_calls, keys, strict=True)
        )
        norm_m = (
            m
            if norm_calls == m.tool_calls
            else replace(m, tool_calls=norm_calls)
        )
        out.push(norm_m, i, m)
        end = self._adjacent_end(i)
        emitted = self._emit_leading_single(i, keys, end, out)
        emitted |= self._emit_anchors(i, keys, out)
        if self.indexed or emitted:
            # Adjacent anchors in original relative order, then relocated real
            # results in commit (result_idx) order, then placeholders.
            self._emit_remaining(keys, emitted, out)
            for key, nc in zip(keys, norm_calls, strict=True):
                if key not in emitted:
                    out.push_placeholder(nc)
            return
        for key, nc in zip(keys, norm_calls, strict=True):
            r_idx = self.slots[key].result_idx
            if r_idx is not None:
                out.push_tool(self.messages, r_idx, self.slots[key].call_id)
            else:
                out.push_placeholder(nc)

    def emit(self) -> tuple[Message, ...]:
        out = _Out()
        for i, m in enumerate(self.messages):
            if m.role != _ROLE_TOOL:
                if i in self.asst_keys:
                    self._emit_assistant(i, out)
                else:
                    out.push(m, i, m)
        return out.finish(self.messages)


@dataclass(slots=True)
class _Out:
    items: list[Message] = field(default_factory=list)
    same: bool = True

    def push(self, m: Message, orig_idx: int, orig: Message) -> None:
        if len(self.items) != orig_idx or m is not orig:
            self.same = False
        self.items.append(m)

    def push_tool(
        self, msgs: tuple[Message, ...], t_idx: int, cid: str
    ) -> None:
        tm = msgs[t_idx]
        if tm.tool_call_id != cid:
            tm = replace(tm, tool_call_id=cid)
        if len(self.items) != t_idx or tm is not msgs[t_idx]:
            self.same = False
        self.items.append(tm)

    def push_placeholder(self, call: ToolCall) -> None:
        self.same = False
        self.items.append(
            Message(
                role=_ROLE_TOOL,
                content=INTERRUPTED_TOOL_RESULT,
                tool_call_id=call.call_id,
                name=call.name,
            )
        )

    def finish(self, msgs: tuple[Message, ...]) -> tuple[Message, ...]:
        if self.same and len(self.items) == len(msgs):
            return msgs
        return tuple(self.items)


def _indexed_resolution(
    idx: _SessionToolIndex | None,
    messages: tuple[Message, ...],
    bootstrap: Sequence[Message] | None = None,
    turn: int | None = None,
) -> tuple[_Resolution | None, _Alignment | None]:
    if idx is None:
        return None, None
    align = idx._resolve_alignment(messages, bootstrap, turn)
    if align is None:
        return None, None
    return idx.resolve(messages, align=align), align


def _anchored_valid(
    idx: _SessionToolIndex | None,
    messages: tuple[Message, ...],
    align: _Alignment | None,
) -> bool:
    return (
        idx is not None
        and align is not None
        and _anchored_intact(idx, messages, align)
    )


def pair_with_provenance(
    session_id: str | None,
    messages: tuple[Message, ...],
    *,
    registry: ToolProvenanceRegistry | None = None,
    bootstrap: Sequence[Message] | None = None,
    turn: int | None = None,
) -> tuple[Message, ...]:
    """Pair assistant tool_calls with owned results (F*); identity if healthy."""
    if not any(m.tool_calls for m in messages):
        if not any(m.role == _ROLE_TOOL for m in messages):
            return messages
        return tuple(m for m in messages if m.role != _ROLE_TOOL)
    prov = registry if registry is not None else TOOL_PROVENANCE
    boot = (
        bootstrap if bootstrap is not None else prov.bootstrap_for(session_id)
    )
    idx = prov.get(session_id)
    resolved, align = _indexed_resolution(idx, messages, boot, turn)
    pairing = _Pairing(
        messages, prefix_end=resolved.prefix_end if resolved else 0
    )
    pairing.bind(resolved.owners if resolved else None)
    if pairing.is_intact() or _anchored_valid(idx, messages, align):
        return messages
    return pairing.emit()


def _anchored_intact(
    idx: _SessionToolIndex, messages: tuple[Message, ...], align: _Alignment
) -> bool:
    # Already wire-valid transcript whose identical outputs were committed out
    # of ownership order: bind each block to its own owner entry so f(f(M))
    # returns the exact same tuple without re-swapping.
    local = _Pairing(messages)
    local.bind(None)
    if not local.is_intact():
        return False
    anchored = idx.resolve_anchored(messages, align=align)
    if anchored is None:
        return False
    pairing = _Pairing(messages, prefix_end=anchored.prefix_end)
    pairing.bind(anchored.owners)
    return pairing.is_intact()
