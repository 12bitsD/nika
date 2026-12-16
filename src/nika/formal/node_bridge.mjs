// Deterministic bounded BFS bridge for production ES modules (`state_check`).
// Reads one JSON job from stdin, imports the real production module via file://
// URL, explores reachable states with pre-step structuredClone snapshots,
// checks invariants on every concrete successor, and prints one JSON result.
// Caller-supplied predicate expressions run inside an isolated vm context with
// no `process` / `require` / host prototypes.
import fs from 'node:fs';
import vm from 'node:vm';
import { pathToFileURL } from 'node:url';

const exprContext = vm.createContext(Object.create(null), {
  codeGeneration: { strings: false, wasm: false },
});

function compileFn(source) {
  return vm.runInContext(`(${source})`, exprContext, { timeout: 2000 });
}

function intoSandbox(value) {
  const json = JSON.stringify(value === undefined ? null : value);
  return vm.runInContext(`JSON.parse(${JSON.stringify(json)})`, exprContext, {
    timeout: 2000,
  });
}

function eventLabel(ev) {
  if (ev && typeof ev === 'object') {
    if (ev.label) return String(ev.label);
    if (ev.type) return String(ev.type);
  }
  return typeof ev === 'string' ? ev : JSON.stringify(ev);
}

function matchesWhen(state, ev, when) {
  if (!when) return false;
  for (const [k, expected] of Object.entries(when)) {
    if (k === 'event') {
      const actual = ev && typeof ev === 'object' ? ev.type : ev;
      const label = eventLabel(ev);
      if (actual !== expected && label !== expected) return false;
    } else if (!state || state[k] !== expected) {
      return false;
    }
  }
  return true;
}

function buildStep(origStep, mutant) {
  if (!mutant) return origStep;
  if (mutant.step_expr) {
    const wrapper = compileFn(mutant.step_expr);
    const wrapped = wrapper(origStep);
    return (state, ev) => wrapped(intoSandbox(state), intoSandbox(ev));
  }
  return (state, ev) => {
    if (!matchesWhen(state, ev, mutant.when)) {
      return origStep(state, ev);
    }
    if (mutant.mode === 'identity') {
      return state;
    }
    const next = origStep(state, ev);
    if (mutant.set_fields) {
      return { ...next, ...mutant.set_fields };
    }
    return next;
  };
}

function replay(nodes, key, lastEv) {
  const trace = lastEv === undefined ? [] : [eventLabel(lastEv)];
  let cur = nodes.get(key);
  while (cur && cur.parent !== null) {
    trace.push(eventLabel(cur.ev));
    cur = nodes.get(cur.parent);
  }
  return trace.reverse();
}

function checkPredicates(entries, mode, state, ev, nextState) {
  for (const [name, pred] of entries) {
    if (mode === 'state' && pred.arity !== 1) continue;
    if (mode === 'transition' && pred.arity === 1) continue;
    try {
      const s = intoSandbox(state);
      let ok;
      if (pred.arity === 1) ok = pred.fn(s);
      else if (pred.arity === 2) ok = pred.fn(s, intoSandbox(nextState));
      else ok = pred.fn(s, intoSandbox(ev), intoSandbox(nextState));
      if (!ok) return { kind: 'fail', name, detail: 'predicate returned false' };
    } catch (err) {
      return { kind: 'error', name, detail: String((err && err.message) || err) };
    }
  }
  return null;
}

const payload = JSON.parse(fs.readFileSync(0, 'utf8'));
const mod = await import(pathToFileURL(payload.module).href);
const origStep = mod[payload.step_fn];
if (typeof origStep !== 'function') {
  throw new Error(`step function ${payload.step_fn} not found in ${payload.module}`);
}
const initials = payload.initial_fn
  ? [mod[payload.initial_fn]()]
  : payload.initials;
const eventsFn = payload.events_expr ? compileFn(payload.events_expr) : null;
const keyFn = payload.key_expr ? compileFn(payload.key_expr) : null;
const invariantEntries = Object.entries(payload.invariants || {}).map(
  ([name, src]) => {
    const fn = compileFn(src);
    return [name, { fn, arity: fn.length }];
  },
);
const maxStates = payload.max_states || 50000;
const step = buildStep(origStep, payload.mutant || null);

const nodes = new Map();
const queue = [];
const invariants = {};
const invariantErrors = {};
const counterexamples = {};
for (const [name] of invariantEntries) invariants[name] = 'PASS';
let transitions = 0;
let truncated = false;

function recordViolation(key, ev, state, bad) {
  if (bad.kind === 'error') {
    invariants[bad.name] = 'ERROR';
    if (!invariantErrors[bad.name]) invariantErrors[bad.name] = bad.detail;
    return;
  }
  invariants[bad.name] = 'FAIL';
  if (!counterexamples[bad.name]) {
    counterexamples[bad.name] = {
      invariant: bad.name,
      events: replay(nodes, key, ev),
      state,
      detail: bad.detail,
    };
  }
}

for (const rawInit of initials) {
  const init = structuredClone(rawInit);
  const k = String(keyFn ? keyFn(intoSandbox(init)) : JSON.stringify(init));
  if (!nodes.has(k)) nodes.set(k, { state: init, parent: null, ev: null });
  const bad = checkPredicates(invariantEntries, 'state', init);
  if (bad) recordViolation(k, undefined, init, bad);
  if (nodes.get(k).parent !== null || queue.includes(k)) continue;
  if (queue.length >= maxStates) {
    truncated = true;
    break;
  }
  queue.push(k);
}

for (let head = 0; head < queue.length && !truncated; head += 1) {
  const key = queue[head];
  const state = nodes.get(key).state;
  const evs = eventsFn ? eventsFn(intoSandbox(state)) : payload.events;
  for (const ev of evs) {
    const before = structuredClone(state);
    const next = step(structuredClone(before), structuredClone(ev));
    transitions += 1;
    const nk = String(keyFn ? keyFn(intoSandbox(next)) : JSON.stringify(next));
    const badTr = checkPredicates(invariantEntries, 'transition', before, ev, next);
    if (badTr) recordViolation(key, ev, next, badTr);
    const badSt = checkPredicates(invariantEntries, 'state', next);
    if (badSt) recordViolation(key, ev, next, badSt);
    if (nodes.has(nk)) continue;
    if (nodes.size >= maxStates) {
      truncated = true;
      break;
    }
    nodes.set(nk, { state: structuredClone(next), parent: key, ev });
    queue.push(nk);
  }
}

let shortest = null;
for (const cex of Object.values(counterexamples)) {
  if (!shortest || cex.events.length < shortest.events.length) shortest = cex;
}
process.stdout.write(
  JSON.stringify({
    target: payload.target,
    reachable_states: nodes.size,
    transitions,
    truncated,
    invariants,
    invariant_errors: invariantErrors,
    shortest_counterexample: shortest,
  }),
);
