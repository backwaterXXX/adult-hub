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
  'automationAttentionRows', 'automationOptionalSummary', 'automationOptionalRows',
  'automationRuleRows', 'automationDecisionFilter',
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
// The queue has two meanings now: two problems, and a backlog of suggestions.
const attentionRequired = {
  key: 'conflict:review.cast_conflict', kind: 'required',
  title: 'Two sources disagree about the cast',
  reason: 'A duplicate merge kept the surviving cast and withheld the rest.',
  next_step: 'Decide whether the withheld names belong to the surviving film.',
  count: 2, films: 1, oldest_days: 3.4, last_at: '2026-12-15T10:00:00Z',
  sample_proposal_id: 'p-1', rule_ids: ['review.cast_conflict'],
};
const attentionFull = {
  ok: true,
  items: [{ rule_id: 'review.cast_conflict', decision: 'review', decisions: 2,
    films: 1, last_at: '2026-12-15T10:00:00Z', sample_proposal_id: 'p-1' }],
  classifier: { version: 1, blocked_after_hours: 24 },
  required: { groups: [attentionRequired], total: 2, films: 1, needs_attention: true },
  optional: {
    groups: [{ key: 'review.identity_assignment', kind: 'optional',
      title: 'A person decides who is on a film',
      reason: 'Nothing is missing from the library while this waits.',
      next_step: 'Read the claim when you feel like it.',
      count: 158, films: 96, oldest_days: 12.5, last_at: '2026-12-15T09:00:00Z',
      rule_ids: ['review.identity_assignment'] }],
    total: 158, oldest_days: 12.5,
  },
  waiting: { total: 5 },
  conflicts: 1, failed: 0, needs_attention: true,
};
// An older server sends only the flat list; the panel must still show it.
const attentionLegacy = {
  ok: true, items: [{ rule_id: 'review.cast_conflict', decision: 'review', decisions: 2,
    films: 1, last_at: '2026-12-15T10:00:00Z', sample_proposal_id: 'p-1' }],
  conflicts: 1, failed: 0, needs_attention: true,
};
let attention = attentionFull;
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
  assert.match(numbers, /Claims that changed data\s+4/);
  assert.match(numbers, /Different films changed\s+3/);
  assert.match(numbers, /Closed, already true\s+7/);
  assert.match(numbers, /First cast on a film\s+1/);
  assert.match(numbers, /Cast widened\s+2/);
  assert.match(numbers, /Claims waiting, not queued\s+5/);
  assert.match(textOf(elements.automationStatus), /16 of 17 rules switched on/);
  assert.match(textOf(elements.automationStatus), /Source transfer today: 1\.0 MB of 50\.0 MB/);

  // A problem is one line: what it is, why, what to do, and how big it is.
  const attentionText = textOf(elements.automationAttentionRows);
  assert.match(attentionText, /Two sources disagree about the cast/);
  assert.match(attentionText, /2 claims on 1 film/);
  assert.match(attentionText, /oldest 3 days/);
  assert.match(attentionText, /Decide whether the withheld names belong/);

  // Suggestions are counted, aged and kept apart from the problems.
  assert.match(textOf(elements.automationOptionalSummary), /158 suggestions waiting, oldest 12 days/);
  assert.match(textOf(elements.automationOptionalRows), /A person decides who is on a film/);
  assert.equal(
    descendants(elements.automationAttentionRows).some(
      node => /identity_assignment/.test(node.textContent || '')),
    false);
  // Nothing requires a person only when nothing is stuck.
  assert.match(textOf(elements.automationFeedback), /2 claims are stuck in 1 kinds of problem/);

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

  // A payload without the classification still lists its exceptions.
  attention = attentionLegacy;
  await window.AdminV2.loadAutomation();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(textOf(elements.automationAttentionRows), /review\.cast_conflict/);
  assert.equal(textOf(elements.automationOptionalRows).trim(), '');
  assert.match(textOf(elements.automationOptionalSummary), /No suggestions waiting/);
  attention = attentionFull;

  // The full queue is one toggle away, and it drops the exception filter.
  elements.automationAdvancedToggle.listeners.click();
  assert.equal(elements.automationAdvancedToggle.attributes['aria-expanded'], 'true');
  assert.equal(elements.automationDecisionFilter.value, '');
  assert.match(decisionsCalls().at(-1).path, /^(?!.*decision=)/);
  assert.match(textOf(elements.automationFeedback), /Showing every decision/);

  console.log('PASS: Automation separates decisions from changes, lists exceptions,'
    + ' switches a rule and prepares a revert before writing it');
})().catch(error => { console.error(error); process.exitCode = 1; });
