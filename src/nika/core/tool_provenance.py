"""Out-of-band tool-result provenance and optimal O(N) pairing transducer.

Why provenance: two reachable event logs can project the exact same Message
sequence while differing in which assistant operation produced a reused
call_id's result (e.g. Loop.recover() appending a prior turn's result at the
log tail). Assistant ToolCalls already carry operation_id; this module maps
tool messages to their true owner operation_id from the session event stream
with zero extra SQL (fed by load_surface/append on the existing hot path).
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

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

INTERRUPTED_TOOL_RESULT = (
    "[interrupted: tool result was not recorded before process restart]"
)
_ROLE_ASSISTANT = "assistant"
_ROLE_TOOL = "tool"


@dataclass(frozen=True)
class _ToolResultProv:
    event_id: str
    owner_key: str
    call_id: str
    raw_content: str


def _call_key(msg_idx: int, call: ToolCall) -> str:
    return call.operation_id or f"coord:{msg_idx}:1:{call.call_id}"


def _event_owner_key(event: Event) -> str:
    op = event.payload.get("operation_id")
    if op:
        return str(op)
    turn = int(event.payload.get("origin_turn", event.turn))
    step = int(event.payload.get("origin_step", event.step))
    return f"coord:{turn}:{step}:{event.payload.get('call_id', '')}"


class _SessionToolIndex:
    def __init__(self) -> None:
        self.results: list[_ToolResultProv] = []

    def feed(self, events: Sequence[Event]) -> None:
        for e in events:
            if e.surface_op == SurfaceOp.EPOCH:
                self.results.clear()
            elif (
                e.event_type == EventType.TOOL_RESULT
                and e.surface_op == SurfaceOp.APPEND
            ):
                msg = e.payload.get("message") or {}
                self.results.append(
                    _ToolResultProv(
                        event_id=e.event_id,
                        owner_key=_event_owner_key(e),
                        call_id=str(e.payload.get("call_id") or ""),
                        raw_content=str(msg.get("content") or ""),
                    )
                )


class ToolProvenanceRegistry:
    """Bounded LRU registry of current-epoch tool-result provenance."""

    def __init__(self, max_sessions: int = 256) -> None:
        self._by_session: OrderedDict[str, _SessionToolIndex] = OrderedDict()
        self._max = max_sessions

    def reset(self, sid: str) -> _SessionToolIndex:
        idx = _SessionToolIndex()
        self._by_session[sid] = idx
        self._by_session.move_to_end(sid)
        while len(self._by_session) > self._max:
            self._by_session.popitem(last=False)
        return idx

    def get(self, sid: str) -> _SessionToolIndex | None:
        idx = self._by_session.get(sid)
        if idx is not None:
            self._by_session.move_to_end(sid)
        return idx

    def evict(self, sid: str) -> None:
        self._by_session.pop(sid, None)


TOOL_PROVENANCE = ToolProvenanceRegistry()


class ProvenanceEventStore(EventStoreWrapper):
    """EventStore wrapper maintaining tool provenance with zero extra SQL."""

    def __init__(
        self,
        store: EventStore,
        registry: ToolProvenanceRegistry | None = None,
    ) -> None:
        super().__init__(store)
        self._prov = registry if registry is not None else TOOL_PROVENANCE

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
        idx = self._prov.get(session_id)
        if idx is not None:
            idx.feed(committed)
        return committed

    async def load_surface(self, session_id: str) -> Sequence[Event]:
        events = await super().load_surface(session_id)
        self._prov.reset(session_id).feed(events)
        return events

    async def attach_writer_checked(
        self,
        session_id: str,
        check: Callable[[Sequence[Event]], None],
        *,
        force: bool = False,
        initial_events: Sequence[NewEvent] = (),
    ) -> tuple[int, int, int, Sequence[Event]]:
        result = await super().attach_writer_checked(
            session_id, check, force=force, initial_events=initial_events
        )
        # Manual compaction commits SurfaceOp.EPOCH via initial_events;
        # evict so the next load_surface rebuilds the post-epoch index.
        if initial_events:
            self._prov.evict(session_id)
        return result

    async def delete_session(self, session_id: str) -> None:
        self._prov.evict(session_id)
        await super().delete_session(session_id)


def _matches_event(m: Message, p: _ToolResultProv) -> bool:
    # Folded/paged/preview stubs embed event_id=... on line 1; unfolded
    # results match exact raw content + call_id in commit order.
    if p.event_id and p.event_id in m.content[:96]:
        return True
    return m.content == p.raw_content and (m.tool_call_id or "") == p.call_id


def _resolve_tool_owners(
    sid: str, messages: tuple[Message, ...], registry: ToolProvenanceRegistry
) -> dict[int, str | None] | None:
    idx = registry.get(sid)
    if idx is None:
        return None
    entries = idx.results
    if not entries and any(m.role == _ROLE_TOOL for m in messages):
        return None
    owners: dict[int, str | None] = {}
    j = 0
    for i, m in enumerate(messages):
        if m.role != _ROLE_TOOL:
            continue
        if j < len(entries) and _matches_event(m, entries[j]):
            owners[i] = entries[j].owner_key
            j += 1
        else:
            owners[i] = None
    # Sliced sub-projection (e.g. compaction summary request): use fallback.
    return owners if j == len(entries) else None


def _pop_named(name: str, slots: list[tuple[str, str]]) -> str | None:
    for pos, (_op, cname) in enumerate(slots):
        if cname == name:
            return slots.pop(pos)[0]
    return None


def _take_local_slot(tool: Message, slots: list[tuple[str, str]]) -> str | None:
    cid = tool.tool_call_id or ""
    suffix = f":1:{cid}"
    cands = [s for s in slots if s[0].endswith(suffix)]
    if not cands:
        return None
    op = _pop_named(tool.name, cands) if tool.name else cands[0][0]
    if op is not None:
        slots.remove(next(s for s in slots if s[0] == op))
    return op


def _bind_local_blocks(
    messages: tuple[Message, ...],
) -> tuple[dict[int, str | None], dict[int, list[tuple[str, str]]]]:
    owners: dict[int, str | None] = {}
    leftover: dict[int, list[tuple[str, str]]] = {}
    i = 0
    while i < len(messages):
        m = messages[i]
        if m.role != _ROLE_ASSISTANT or not m.tool_calls:
            i += 1
            continue
        slots = [(_call_key(i, c), c.name) for c in m.tool_calls if c.call_id]
        j = i + 1
        while j < len(messages) and messages[j].role == _ROLE_TOOL:
            op = _take_local_slot(messages[j], slots)
            if op is not None:
                owners[j] = op
            j += 1
        leftover[i] = slots
        i = j
    return owners, leftover


def _take_late_slot(
    tool: Message, unfilled: dict[str, list[tuple[str, str]]]
) -> str | None:
    cid = tool.tool_call_id or ""
    slots = unfilled.get(cid)
    if not cid or not slots:
        return None
    if tool.name:
        return _pop_named(tool.name, slots)
    return slots.pop(0)[0]


def _local_owners(messages: tuple[Message, ...]) -> dict[int, str | None]:
    """Store-less fallback: local blocks first, then FIFO same-name late tools."""
    owners, leftover = _bind_local_blocks(messages)
    unfilled: dict[str, list[tuple[str, str]]] = {}
    for i, m in enumerate(messages):
        if m.role == _ROLE_ASSISTANT and m.tool_calls:
            for op, cname in leftover.get(i, ()):
                cid = op.rsplit(":1:", 1)[-1]
                unfilled.setdefault(cid, []).append((op, cname))
        elif m.role == _ROLE_TOOL and i not in owners:
            owners[i] = _take_late_slot(m, unfilled)
    return owners


def _placeholder(call: ToolCall) -> Message:
    return Message(
        role=_ROLE_TOOL,
        content=INTERRUPTED_TOOL_RESULT,
        tool_call_id=call.call_id,
        name=call.name,
    )


def _inherit_placeholders(
    messages: tuple[Message, ...],
    owners: dict[int, str | None],
    canonical: dict[str, int],
) -> dict[int, str]:
    """Bind synthesized placeholders to adjacent unfilled calls (idempotence)."""
    placeholders: dict[int, str] = {}
    taken = set(canonical)
    for i, m in enumerate(messages):
        if m.role != _ROLE_ASSISTANT or not m.tool_calls:
            continue
        by_cid = {c.call_id: _call_key(i, c) for c in m.tool_calls if c.call_id}
        j = i + 1
        while j < len(messages) and messages[j].role == _ROLE_TOOL:
            op = owners.get(j)
            cand = by_cid.get(messages[j].tool_call_id or "")
            if op is None and cand is not None and cand not in taken:
                owners[j] = cand
                placeholders[j] = cand
                taken.add(cand)
            j += 1
    return placeholders


@dataclass(frozen=True)
class _PairingView:
    messages: tuple[Message, ...]
    owners: dict[int, str | None]
    canonical: dict[str, int]
    placeholders: dict[int, str]


def _slot_matches(
    t: Message, j: int, *, op: str, id_by_op: dict[str, str], view: _PairingView
) -> bool:
    anchored = view.canonical.get(op) == j or view.placeholders.get(j) == op
    return (
        t.role == _ROLE_TOOL
        and anchored
        and t.tool_call_id == id_by_op.get(op)
    )


def _block_intact(view: _PairingView, i: int) -> bool:
    m = view.messages[i]
    k = len(m.tool_calls)
    n = len(view.messages)
    if not all(c.call_id for c in m.tool_calls) or i + k >= n:
        return False
    if i + k + 1 < n and view.messages[i + k + 1].role == _ROLE_TOOL:
        return False
    id_by_op = {_call_key(i, c): c.call_id for c in m.tool_calls}
    return all(
        _slot_matches(
            view.messages[j],
            j,
            op=view.owners.get(j) or "",
            id_by_op=id_by_op,
            view=view,
        )
        for j in range(i + 1, i + k + 1)
    )


def _is_intact(view: _PairingView, total_calls: int) -> bool:
    if len(view.owners) != total_calls:
        return False
    if len(view.canonical) + len(view.placeholders) != total_calls:
        return False
    return all(
        _block_intact(view, i)
        for i, m in enumerate(view.messages)
        if m.role == _ROLE_ASSISTANT and m.tool_calls
    )


def _synthetic_call_id(
    *, msg_idx: int, call_idx: int, call: ToolCall
) -> str:
    if call.operation_id:
        return f"call_{call.operation_id}"
    return f"call_{msg_idx}_{call_idx}"


def _normalize_calls(
    msg_idx: int, calls: tuple[ToolCall, ...]
) -> tuple[ToolCall, ...]:
    if all(c.call_id for c in calls):
        return calls
    return tuple(
        c
        if c.call_id
        else replace(
            c,
            call_id=_synthetic_call_id(msg_idx=msg_idx, call_idx=k, call=c),
        )
        for k, c in enumerate(calls)
    )


@dataclass
class _Emitter:
    messages: tuple[Message, ...]
    owners: dict[int, str | None]
    canonical: dict[str, int]
    consumed: set[int]
    out: list[Message]

    def _emit_owned(self, t_idx: int, cid: str) -> None:
        t = self.messages[t_idx]
        self.out.append(
            t if t.tool_call_id == cid else replace(t, tool_call_id=cid)
        )
        self.consumed.add(t_idx)

    def _emit_anchors(
        self, i: int, cid_by_op: dict[str, str], emitted: set[str]
    ) -> None:
        j = i + 1
        while j < len(self.messages) and self.messages[j].role == _ROLE_TOOL:
            op = self.owners.get(j) or ""
            if (
                op in cid_by_op
                and op not in emitted
                and self.canonical.get(op) == j
            ):
                self._emit_owned(j, cid_by_op[op])
                emitted.add(op)
            j += 1

    def _emit_remaining(
        self,
        i: int,
        norm_calls: tuple[ToolCall, ...],
        cid_by_op: dict[str, str],
        emitted: set[str],
    ) -> None:
        orig = self.messages[i].tool_calls
        for oc, nc in zip(orig, norm_calls, strict=True):
            op = _call_key(i, oc)
            if op in emitted:
                continue
            r_idx = self.canonical.get(op)
            if r_idx is not None and r_idx not in self.consumed:
                self._emit_owned(r_idx, cid_by_op[op])
            else:
                self.out.append(_placeholder(nc))
            emitted.add(op)

    def emit_assistant(self, i: int) -> None:
        """Rule R3: emit assistant, local anchor results, then remaining slots."""
        m = self.messages[i]
        norm_calls = _normalize_calls(i, m.tool_calls)
        same_ids = norm_calls == m.tool_calls
        self.out.append(
            m if same_ids else replace(m, tool_calls=norm_calls)
        )
        cid_by_op = {
            _call_key(i, oc): nc.call_id
            for oc, nc in zip(m.tool_calls, norm_calls, strict=True)
        }
        emitted: set[str] = set()
        self._emit_anchors(i, cid_by_op, emitted)
        self._emit_remaining(i, norm_calls, cid_by_op, emitted)


def _call_operation_keys(messages: tuple[Message, ...]) -> set[str]:
    return {
        _call_key(i, c)
        for i, m in enumerate(messages)
        if m.role == _ROLE_ASSISTANT
        for c in m.tool_calls
    }


def _has_tool_activity(messages: tuple[Message, ...]) -> bool:
    return any(
        m.role == _ROLE_TOOL
        or (m.role == _ROLE_ASSISTANT and bool(m.tool_calls))
        for m in messages
    )


def _emit_transcript(view: _PairingView) -> list[Message]:
    emitter = _Emitter(view.messages, view.owners, view.canonical, set(), [])
    for i, m in enumerate(view.messages):
        if m.role == _ROLE_TOOL:
            continue
        if m.role == _ROLE_ASSISTANT and m.tool_calls:
            emitter.emit_assistant(i)
        else:
            emitter.out.append(m)
    return emitter.out


def pair_with_provenance(
    sid: str,
    messages: tuple[Message, ...],
    *,
    registry: ToolProvenanceRegistry | None = None,
) -> tuple[Message, ...]:
    """Optimal O(N) provenance transducer F* (I1-I6); local fallback if unindexed."""
    if not _has_tool_activity(messages):
        return messages
    reg = registry if registry is not None else TOOL_PROVENANCE
    owners = _resolve_tool_owners(sid, messages, reg)
    if owners is None:
        owners = _local_owners(messages)

    call_ops = _call_operation_keys(messages)
    canonical = {
        op: i for i, op in owners.items() if op is not None and op in call_ops
    }
    placeholders = _inherit_placeholders(messages, owners, canonical)
    view = _PairingView(messages, owners, canonical, placeholders)
    if _is_intact(view, len(call_ops)):
        return messages

    out = tuple(_emit_transcript(view))
    if len(out) == len(messages) and all(
        a is b for a, b in zip(out, messages, strict=True)
    ):
        return messages
    return out
