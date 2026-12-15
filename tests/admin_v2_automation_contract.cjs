/**
 * Automation panel contract: three numbers that stay apart, and one undo.
 *
 * The owner asked for a screen that distinguishes a decision from an approval and
 * from an actual change, that lists exceptions instead of the whole queue, that
 * remembers a rule's switch, and that never writes a revert without a preview.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
  constructor(tag = 'div') {
    this.tagName = tag;
    this.children = [];
    this.listeners = {};
    this.dataset = {};
    this.className = '';
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.value = '';
    this.type = '';
    this.textContent = '';
    this.attributes = {};
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  addEventListener(type, callback) { this.listeners[type] = callback; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  querySelectorAll() { return []; }
  querySelector() { return null; }
}

const ids = [
  'automationRefresh', 'automationFeedback', 'automationNumbers', 'automationStatus',
  'automationAttentionRows', 'automationRuleRows', 'automationDecisionFilter',
  'automationOutcomeFilter', 'automationChangedOnly', 'automationConflictsOnly',
  'automationAdvancedToggle', 'automationHistoryWrap', 'automationHistoryRows',
  'automationHistoryPagination', 'automationHistoryPrev', 'automationHistoryNext',
  'automationHistoryPageInfo',
];
const elements = Object.fromEntries(ids.map(id => [id, new Element()]));
elements.automationRefresh.tagName = 'button';
elements.automationDecisionFilter.value = 'review';
elements.automationOutcomeFilter.value = '';
elements.automationAdvancedToggle.tagName = 'button';
elements.automationHistoryPagination.hidden = true;

const calls = [];
const overview = {
  ok: true,
  stats: {
    since_hours: 168, applied: 4, closed_without_change: 7, deferred: 9,
    queued_for_review: 2, rejected: 3, failed: 0, reverted: 0, changes: 4,
    cast_first: 1, cast_widened: 2, videos_changed: 3, conflicts: 1,
    by_rule: [], state: [{ decision: 'defer', proposals: 5, waiting: 5 }],
  },
  attention: { items: [], conflicts: 1, failed: 0, needs_attention: true },
  stages: [],
  rules: { total: 17, enabled: 16 },
  gallery_audit: { audit_is_stale: false },
  transfer: { available: true, bytes_reserved: 1048576, daily_limit: 52428800 },
  worker: { ready: true },
};
const attention = {
  ok: true, items: [{ rule_id: 'review.cast_conflict', decision: 'review', decisions: 2,
    films: 1, last_at: '2026-12-15T10:00:00Z', sample_proposal_id: 'p-1' }],
  conflicts: 1, failed: 0, needs_attention: true,
};
const ruleList = [{ rule_id: 'review.cast_conflict', decision: 'review', enabled: true,
  decisions: 2, changes: 0, reason: 'Two sources disagree about the cast.' }];
const decisions = [
  { decision_id: 7, kind: 'metadata', rule_id: 'auto_apply.published_metadata',
    video_id: 'test:v9', decision: 'auto_apply', outcome: 'applied', changed: true,
    cast_first: false, cast_widened: true, details: {}, at: '2026-12-15T09:00:00Z',
    reverted_at: null },
  { decision_id: 5, rule_id: 'auto_apply.already_satisfied', video_id: 'test:v1',
    decision: 'auto_apply', outcome: 'closed', changed: false, details: {},
    at: '2026-12-15T08:00:00Z', reverted_at: null },
];
let revertError = null;

const window = { AdminV2: {
  setFeedback(node, message, kind) {
    calls.push({ method: 'FEEDBACK', message, kind });
    node.textContent = String(message);
  },
  async getJson(path) {
    calls.push({ method: 'GET', path });
    if (path.includes('/overview')) return overview;
    if (path.includes('/attention')) return attention;
    if (path.includes('/rules')) return { ok: true, rules: ruleList, since_hours: 168 };
    if (path.includes('/decisions')) return { ok: true, decisions, offset: 0, limit: 25 };
    throw new Error(`Unexpected GET ${path}`);
  },
  async postJson(path, payload) {
    calls.push({ method: 'POST', path, payload });
    if (path.endsWith('/enabled')) return { ok: true, rule_id: 'review.cast_conflict', enabled: payload.enabled };
    if (path.endsWith('/revert')) {
      if (revertError) throw new Error(revertError);
      return payload.dry_run
        ? { ok: true, dry_run: true, would_restore: ['Jane Doe'], changed: false }
        : { ok: true, dry_run: false, changed: true };
    }
    throw new Error(`Unexpected POST ${path}`);
  },
} };
const document = {
  querySelector: selector => (selector.startsWith('#') ? elements[selector.slice(1)] || null : null),
  createElement: tag => new Element(tag),
};

const context = { window, document, URLSearchParams, Date, Promise, Set, Array, Object, String, Number, console };
const textOf = node => `${node.textContent || ''} ${(node.children || []).map(textOf).join(' ')}`;
const descendants = node => [node, ...(node.children || []).flatMap(descendants)];
const decisionsCalls = () => calls.filter(item => item.method === 'GET' && item.path.includes('/decisions'));

(async () => {
  vm.runInNewContext(fs.readFileSync('resolver/static/admin-v2/automation.js', 'utf8'), context);
  await window.AdminV2.loadAutomation();
  await new Promise(resolve => setImmediate(resolve));

  // The default view is exceptions only, and it asks for exactly that.
  assert.equal(decisionsCalls().length >= 1, true);
  assert.match(decisionsCalls()[0].path, /decision=review/);

  // Decisions, approvals and changes stay three different numbers.
  const numbers = textOf(elements.automationNumbers);
  assert.match(numbers, /Films whose data changed\s+4/);
  assert.match(numbers, /Closed, already true\s+7/);
  assert.match(numbers, /First cast on a film\s+1/);
  assert.match(numbers, /Cast widened\s+2/);
  assert.match(numbers, /Claims waiting, not queued\s+5/);
  assert.match(textOf(elements.automationStatus), /16 of 17 rules switched on/);
  assert.match(textOf(elements.automationStatus), /Source transfer today: 1\.0 MB of 50\.0 MB/);

  // An exception row is one line with the film count behind it.
  assert.match(textOf(elements.automationAttentionRows), /review\.cast_conflict/);
  assert.match(textOf(elements.automationAttentionRows), /2 decisions on 1 films/);

  // The history says what changed, and offers an undo only where one exists.
  const history = textOf(elements.automationHistoryRows);
  assert.match(history, /cast widened/);
  assert.match(history, /nothing written/);
  const revertButtons = descendants(elements.automationHistoryRows)
    .filter(node => ['Prepare revert', 'Confirm revert'].includes(node.textContent));
  assert.equal(revertButtons.length, 1);

  // A revert is prepared before it is written.
  await revertButtons[0].listeners.click();
  const revertPosts = calls.filter(item => item.method === 'POST' && item.path.endsWith('/revert'));
  assert.equal(revertPosts.length, 1);
  assert.equal(revertPosts[0].payload.dry_run, true);
  assert.match(textOf(elements.automationFeedback), /Revert prepared: Jane Doe/);
  const confirmButtons = descendants(elements.automationHistoryRows)
    .filter(node => node.textContent === 'Confirm revert');
  assert.equal(confirmButtons.length, 1);
  await confirmButtons[0].listeners.click();
  const confirmed = calls.filter(item => item.method === 'POST' && item.path.endsWith('/revert'));
  assert.equal(confirmed.length, 2);
  assert.equal(confirmed[1].payload.dry_run, false);

  // A conflict is reported instead of being presented as a change.
  revertError = 'changed_since_automation';
  const fresh = descendants(elements.automationHistoryRows)
    .filter(node => node.textContent === 'Prepare revert');
  await fresh[0].listeners.click();
  assert.match(textOf(elements.automationFeedback), /changed_since_automation/);
  revertError = null;

  // A rule switch is a write with the state it switches to.
  const toggles = descendants(elements.automationRuleRows)
    .filter(node => node.tagName === 'input');
  assert.equal(toggles.length, 1);
  toggles[0].checked = false;
  await toggles[0].listeners.change();
  const switches = calls.filter(item => item.method === 'POST' && item.path.endsWith('/enabled'));
  assert.equal(switches.length, 1);
  assert.match(switches[0].path, /\/rules\/review\.cast_conflict\/enabled$/);
  assert.equal(switches[0].payload.enabled, false);

  // An exception row narrows the history to its rule.
  const showButton = descendants(elements.automationAttentionRows)
    .find(node => node.textContent === 'Show these decisions');
  await showButton.listeners.click();
  assert.match(decisionsCalls().at(-1).path, /rule=review\.cast_conflict/);

  // The full queue is one toggle away, and it drops the exception filter.
  elements.automationAdvancedToggle.listeners.click();
  assert.equal(elements.automationAdvancedToggle.attributes['aria-expanded'], 'true');
  assert.equal(elements.automationDecisionFilter.value, '');
  assert.match(decisionsCalls().at(-1).path, /^(?!.*decision=)/);
  assert.match(textOf(elements.automationFeedback), /Showing every decision/);

  console.log('PASS: Automation separates decisions from changes, lists exceptions,'
    + ' switches a rule and prepares a revert before writing it');
})().catch(error => { console.error(error); process.exitCode = 1; });
