// Authoritative TaskStatus sets mirroring src/nika/contracts.py.
// Card/sync display pseudo-states ('stopped', 'handoff') stay out of these.

export const TASK_EXECUTABLE_STATUSES = Object.freeze([
  'queued',
  'running',
]);
export const TASK_WAITING_APPROVAL_STATUSES = Object.freeze([
  'need_decision',
]);
export const TASK_OPEN_STATUSES = Object.freeze([
  ...TASK_EXECUTABLE_STATUSES,
  ...TASK_WAITING_APPROVAL_STATUSES,
]);
export const TASK_TERMINAL_STATUSES = Object.freeze([
  'done',
  'failed',
  'interrupted',
  'blocked',
]);

export const OPEN_TASK_STATUS_SET = new Set(TASK_OPEN_STATUSES);
export const TERMINAL_TASK_STATUS_SET = new Set(TASK_TERMINAL_STATUSES);
