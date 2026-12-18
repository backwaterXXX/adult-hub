const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
  constructor(tag = 'div') {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.listeners = {};
    this.textContent = '';
    this.className = '';
    this.type = '';
    this.disabled = false;
    this.isConnected = true;
  }
  append(...nodes) { this.children.push(...nodes); }
  appendChild(node) { this.children.push(node); return node; }
  replaceChildren(...nodes) { this.children = nodes; }
  addEventListener(type, callback) { this.listeners[type] = callback; }
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function walk(node, visit) {
  visit(node);
  for (const child of node.children || []) walk(child, visit);
}

function text(node) {
  let out = '';
  walk(node, item => { if (item.textContent) out += item.textContent + ' '; });
  return out;
}

function button(node, label) {
  let found = null;
  walk(node, item => {
    if (!found && item.tagName === 'BUTTON' && String(item.textContent).includes(label)) found = item;
  });
  return found;
}

function makeSandbox(initialResponse, getJsonHandler, postJsonHandler) {
  const ids = ['backupFeedback', 'backupRows', 'backupHistory', 'backupCreate'];
  const elements = Object.fromEntries(ids.map(id => [id, new Element('div')]));
  const listeners = {};
  const document = {
    querySelector(selector) { return elements[selector.slice(1)] || null; },
    createElement(tag) { return new Element(tag); },
    addEventListener(type, callback) { listeners[type] = callback; },
  };
  const context = {
    document,
    window: {
      AdminV2: {
        currentRoute: () => ({ route: 'maintenance', maintenanceTab: 'backups' }),
        getJson: async path => {
          if (path === '/admin/api/v2/backups') return initialResponse;
          return getJsonHandler(path);
        },
        postJson: async (path, payload) => postJsonHandler(path, payload),
      },
      confirm: () => true,
    },
    Date, Intl, String, Number, Boolean, Object, Array, Promise, RegExp,
    setTimeout, clearTimeout,
  };
  vm.runInNewContext(fs.readFileSync('resolver/static/admin-v2/backups.js', 'utf8'), context);
  return { context, elements, document, listeners };
}

function item(overrides = {}) {
  return {
    name: 'adulthub-nightly.dump.gz',
    backup_type: 'postgres_custom_dump',
    size_bytes: 1024 * 1024,
    modified_at: 1765960000,
    checksum_status: 'recorded',
    checksum_recorded: true,
    checksum_valid: false,
    archive_listable: false,
    restore_passed: false,
    state: 'checksum_recorded',
    scope: 'PostgreSQL database only',
    version_token: 'v1:token-a',
    verification: null,
    verification_current: false,
    verification_valid: false,
    last_restore_test: null,
    restore_test_current: false,
    restore_test_available: true,
    ...overrides,
  };
}

function history() {
  return {
    verifications: [
      { filename: 'adulthub-nightly.dump.gz', verified_ok: true, checksum_status: 'valid',
        archive_status: 'valid', verified_at: '2026-12-17T10:05:00Z' },
      { filename: 'adulthub-nightly.dump.gz', verified_ok: false, failure_code: 'archive_invalid',
        verified_at: '2026-12-17T10:02:00Z' },
    ],
    restore_tests: [
      { filename: 'adulthub-nightly.dump.gz', outcome: 'passed', cleanup_failed: false,
        duration_ms: 423, catalog_rows: 3, schema_version: 48, finished_at: '2026-12-17T10:06:00Z' },
    ],
    issues: [
      { kind: 'verification', filename: 'adulthub-nightly.dump.gz', failure_code: 'archive_invalid',
        status: 'resolved', occurrences: 2, resolved_at: '2026-12-17T10:05:00Z' },
    ],
  };
}

(async () => {
  // 1. Verify updates exactly that row and enables Test restore for its current version.
  const verifyGate = deferred();
  let verifyCalls = 0;
  let queuedPayload = null;
  const sandbox = makeSandbox(
    { ok: true, inventory_available: true, available: true, count: 2, restore_test_available: true,
      restore_schedule: { enabled: false, cron_expression: '0 6 * * 0' },
      latest: item(),
      items: [
        item(),
        item({ name: 'adulthub-older.dump.gz', version_token: 'v1:token-b',
          checksum_status: 'recorded', checksum_recorded: true,
          previous_restore_test: { outcome: 'passed', finished_at: '2026-12-16T10:00:00Z',
            duration_ms: 300, cleanup_failed: false },
          previous_verification: { verified_at: '2026-12-16T09:00:00Z', verified_ok: true } }),
      ],
      history: history() },
    async path => {
      verifyCalls += 1;
      await verifyGate.promise;
      return { ok: true, name: 'adulthub-nightly.dump.gz', version_token: 'v1:token-a',
        checksum_status: 'valid', archive_status: 'valid', verified_ok: true,
        checksum_recorded: true, checksum: 'a'.repeat(64), archive_listable: true,
        failure_code: null, history_recorded: true };
    },
    async (path, payload) => { queuedPayload = payload; return { ok: true, job_id: 'job-1' }; },
  );
  await new Promise(resolve => setTimeout(resolve, 20));
  const rows = sandbox.elements.backupRows;
  assert.equal(rows.children.length, 2);
  const firstCard = rows.children[0];
  const secondCard = rows.children[1];
  const initialRestore = button(firstCard, 'Test restore');
  assert.equal(initialRestore.disabled, true, 'unverified backup must keep restore disabled');
  assert.match(text(firstCard), /Not verified yet/);
  assert.match(text(secondCard), /older file version/i);
  assert.equal(button(secondCard, 'Test restore').disabled, true,
    'previous restore success must not be inherited by a new file version');
  const verifyButton = button(firstCard, 'Verify');
  const firstVerify = verifyButton.listeners.click();
  const secondVerify = button(firstCard, 'Verify').listeners.click();
  assert.equal(verifyCalls, 1, 'repeated click while a verification is pending is ignored');
  verifyGate.resolve();
  await firstVerify;
  await secondVerify;
  await new Promise(resolve => setTimeout(resolve, 10));
  assert.equal(verifyCalls, 1);
  assert.match(text(sandbox.elements.backupRows.children[0]), /Checksum valid · archive listable/);
  const enabledRestore = button(sandbox.elements.backupRows.children[0], 'Test restore');
  assert.equal(enabledRestore.disabled, false, 'successful verification enables restore for this version');
  await enabledRestore.listeners.click();
  await new Promise(resolve => setTimeout(resolve, 10));
  assert.deepEqual(JSON.parse(JSON.stringify(queuedPayload)), { filename: 'adulthub-nightly.dump.gz' });
  assert.match(sandbox.elements.backupFeedback.textContent, /Restore test queued \(job-1\)/);
  assert.match(text(sandbox.elements.backupHistory), /Resolved · Verification/);
  assert.match(text(sandbox.elements.backupHistory), /Restore test passed · 423 ms/);

  // 2. A stale verification response after reopening the view must not mutate the new rows.
  const staleVerify = deferred();
  const information = { ok: true, inventory_available: true, available: true, count: 1,
    restore_test_available: true, restore_schedule: null, latest: item(), items: [item()],
    history: { verifications: [], restore_tests: [], issues: [] } };
  const reopened = makeSandbox(
    information,
    async () => staleVerify.promise,
    async () => ({ ok: true, job_id: 'job-2' }),
  );
  await new Promise(resolve => setTimeout(resolve, 20));
  const staleClick = button(reopened.elements.backupRows.children[0], 'Verify').listeners.click();
  reopened.listeners['adminv2:navigate']({ detail: { route: 'maintenance', maintenanceTab: 'backups' } });
  await new Promise(resolve => setTimeout(resolve, 20));
  staleVerify.resolve({ ok: true, name: 'adulthub-nightly.dump.gz', version_token: 'v1:token-a',
    checksum_status: 'valid', archive_status: 'valid', verified_ok: true, checksum: 'b'.repeat(64),
    archive_listable: true, failure_code: null });
  await staleClick;
  await new Promise(resolve => setTimeout(resolve, 10));
  const freshCard = reopened.elements.backupRows.children[0];
  assert.match(text(freshCard), /Not verified yet/);
  assert.equal(button(freshCard, 'Test restore').disabled, true,
    'a response from before reopening must not enable a new row');

  // 3. Missing checksum and mismatched verification keep the action blocked with clear reasons.
  const blocked = makeSandbox(
    { ok: true, inventory_available: true, available: true, count: 2, restore_test_available: true,
      restore_schedule: null, latest: item({ name: 'adulthub-nosum.dump.gz', checksum_status: 'not_recorded',
        checksum_recorded: false, state: 'checksum_missing' }),
      items: [
        item({ name: 'adulthub-nosum.dump.gz', checksum_status: 'not_recorded',
          checksum_recorded: false, state: 'checksum_missing' }),
        item({ name: 'adulthub-bad.dump.gz', version_token: 'v1:token-c',
          verification: { version_token: 'v1:token-c', current: true, verified_ok: false,
            checksum_status: 'mismatch', archive_status: 'valid', failure_code: 'checksum_mismatch',
            verified_at: '2026-12-17T10:00:00Z' },
          state: 'verification_failed' }),
      ],
      history: { verifications: [], restore_tests: [], issues: [] } },
    async () => { throw new Error('not used'); },
    async () => ({ ok: true }),
  );
  await new Promise(resolve => setTimeout(resolve, 20));
  const noSumCard = blocked.elements.backupRows.children[0];
  const badCard = blocked.elements.backupRows.children[1];
  assert.equal(button(noSumCard, 'Test restore').disabled, true);
  assert.match(text(noSumCard), /checksum not recorded/);
  assert.equal(button(badCard, 'Test restore').disabled, true);
  assert.match(text(badCard), /Checksum does not match/);
  console.log('PASS: the backup panel separates a recorded sum, a matching sum, a '
    + 'listable archive and a passed restore of exactly one version');
})().catch(error => {
  console.error(error);
  process.exit(1);
});
