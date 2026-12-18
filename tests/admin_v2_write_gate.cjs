const assert = require('node:assert/strict');
const fs = require('node:fs');
const { adminV2Source } = require('./helpers/admin_v2_scripts.cjs');

// A control that cannot work is worse than a missing one: the drawer used to offer
// "Edit metadata" and "Check availability" in read-only mode and only the server
// refused the click. These contracts keep the buttons honest.
const detail = fs.readFileSync('resolver/static/admin-v2/admin-v2-detail.js', 'utf8');
const template = fs.readFileSync('resolver/templates/admin_v2.html', 'utf8');

// 1. Every mutating drawer control is marked, so one gate can cover them all.
for (const action of ['metadata', 'artwork', 'phash', 'availability']) {
  assert.match(detail, new RegExp(`dataset\\.writeAction = '${action}'`),
    `the ${action} control must be marked as a write action`);
}
for (const label of ["'Edit metadata'", "'Generate artwork'", "'Download artwork'", "'Check availability'"]) {
  const index = detail.indexOf(label);
  assert.ok(index > 0, `${label} must still exist`);
  const nextLines = detail.slice(index, index + 600);
  assert.match(nextLines, /dataset\.writeAction/, `${label} must be marked right after it is created`);
}
assert.match(detail, /applyWriteGate\(host\);/, 'the drawer applies the gate after building its controls');
assert.match(detail, /function applyWriteGate\(host\)/, 'the gate lives in the detail module');

// 2. The gate is fail-closed and explains itself in one sentence.
const gate = detail.slice(detail.indexOf('function applyWriteGate'));
assert.match(gate, /actions_enabled === true/, 'only an explicit "true" allows a write');
assert.match(gate, /could not be verified/, 'an unreadable capabilities answer keeps the drawer read-only');
assert.match(gate, /worker_unavailable/, 'the reason names the unavailable worker');
assert.match(gate, /button\.disabled = !allowed/, 'the controls are disabled, not hidden');
assert.match(gate, /button\.title = reason/, 'the operator is told why the control is off');

// 3. The server still owns the decision: the mutation helper refuses before sending.
const core = adminV2Source();
assert.match(core, /async function sendMutation\(url, method, payload\)/,
  'every mutation goes through one gate');
assert.match(core, /if \(capabilities\.actions_enabled !== true\) \{/,
  'the client refuses a mutation it knows cannot work');
assert.match(core, /Admin actions are paused because the sync worker is unavailable/,
  'the refusal names the worker, not a generic failure');

// 4. The read-only banner stays visible in the header of every section.
assert.match(template, /id="writeAccessNotice"/, 'the panel still reports why writes are limited');

// 5. Nothing in the drawer claims a write before the server answered.
assert.doesNotMatch(detail, /announce\('Metadata (saved|updated)'\)/,
  'the panel must not announce a save it has not received');
assert.match(detail, /showQueued\(payload, 'Metadata update'\)/,
  'a queued change is reported as queued, with the server payload');

console.log('PASS: write controls are gated on capabilities, fail closed, and never announce an unsent save');
