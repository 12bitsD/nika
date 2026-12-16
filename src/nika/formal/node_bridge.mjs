// Deterministic bounded BFS bridge for production ES modules (`state_check`).
// Reads one JSON job from stdin, imports the real production module via file://
// URL, explores reachable states, checks invariants, and prints one JSON result.
// Never re-implements production logic and never writes to the workspace.
import fs from 'node:fs';
import { pathToFileURL } from 'node:url';

function compileFn(source) {
  return new Function(`return (${source});`)();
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
    return compileFn(mutant.step_expr)(origStep);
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

function checkPredicates(entries, args) {
  for (const [name, pred] of entries) {
    if (pred.arity === 1 && args.length !== 1) continue;
    if (pred.arity >= 2 && args.length !== 3) continue;
    let ok;
    try {
      if (pred.arity === 1) ok = pred.fn(args[0]);
      else if (pred.arity === 2) ok = pred.fn(args[0], args[2]);
      else ok = pred.fn(args[0], args[1], args[2]);
    } catch (err) {
      return [name, String(err && err.stack ? err.stack : err)];
    }
    if (!ok) return [name, 'predicate returned false'];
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
const eventsFor = payload.events_expr
  ? compileFn(payload.events_expr)
  : () => payload.events;
const keyOf = payload.key_expr
  ? compileFn(payload.key_expr)
  : (s) => JSON.stringify(s);
const invariantEntries = Object.entries(payload.invariants || {}).map(
  ([name, src]) => {
    const fn = typeof src === 'function' ? src : compileFn(src);
    return [name, { fn, arity: fn.length }];
  },
);
const maxStates = payload.max_states || 50000;
const step = buildStep(origStep, payload.mutant || null);

const nodes = new Map();
const queue = [];
const invariants = {};
const counterexamples = {};
for (const [name] of invariantEntries) invariants[name] = 'PASS';
let transitions = 0;
let truncated = false;

function recordViolation(key, ev, state, bad) {
  const [name, detail] = bad;
  invariants[name] = 'FAIL';
  if (!counterexamples[name]) {
    counterexamples[name] = {
      invariant: name,
      events: replay(nodes, key, ev),
      state,
      detail,
    };
  }
}

for (const init of initials) {
  const k = String(keyOf(init));
  if (nodes.has(k)) continue;
  if (nodes.size >= maxStates) {
    truncated = true;
    break;
  }
  nodes.set(k, { state: init, parent: null, ev: null });
  queue.push(k);
  const bad = checkPredicates(invariantEntries, [init]);
  if (bad) recordViolation(k, undefined, init, bad);
}

for (let head = 0; head < queue.length && !truncated; head += 1) {
  const key = queue[head];
  const state = nodes.get(key).state;
  for (const ev of eventsFor(state)) {
    const next = step(state, ev);
    transitions += 1;
    const nk = String(keyOf(next));
    const badTr = checkPredicates(invariantEntries, [state, ev, next]);
    if (badTr) {
      recordViolation(key, ev, next, badTr);
    }
    if (nodes.has(nk)) continue;
    if (nodes.size >= maxStates) {
      truncated = true;
      break;
    }
    nodes.set(nk, { state: next, parent: key, ev });
    queue.push(nk);
    const badState = checkPredicates(invariantEntries, [next]);
    if (badState) recordViolation(nk, undefined, next, badState);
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
    shortest_counterexample: shortest,
  }),
);
