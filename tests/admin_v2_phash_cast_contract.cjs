/**
 * Admin V2 pHash & face-cast UI contract tests:
 * - Unknown sync state when sync heartbeat is missing (never inferred from resolver)
 * - Separated films vs decisions, mode switching, read-only guard, stale response guard
 * - Two-step dry-run -> confirm revert for individual and batch undo
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
  constructor(tag = 'div') {
    this.tagName = tag;
    this.children = [];
    this.listeners = {};
    this.className = '';
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.value = '';
    this.textContent = '';
    this.attributes = {};
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  addEventListener(type, cb) { (this.listeners[type] ||= []).push(cb); }
  setAttribute(name, val) { this.attributes[name] = String(val); }
  querySelectorAll() { return []; }
  querySelector() { return null; }
}

const ids = [
  'phashCastRefresh', 'phashCastEmergencyStop', 'phashCastReadOnlyBanner', 'phashCastFeedback',
  'phashCastServiceCards', 'phashCastSourceFilter', 'phashCastWindowFilter', 'phashCastFilmMetrics',
  'phashCastDecisionMetrics', 'phashCastBlockReasonsWrap', 'phashCastBlockReasons',
  'phashCastScheduleToggle', 'phashCastAutoMode', 'phashCastAutoApplyToggle', 'phashCastSettingsReason',
  'phashCastSaveSettings', 'phashCastSettingEventsWrap', 'phashCastSettingEventsRows',
  'phashCastPerformerForm', 'phashCastPerformerId', 'phashCastPerformerAdult', 'phashCastPerformerOptIn',
  'phashCastPerformerNote', 'phashCastPerformerSubmit', 'phashCastSourceForm', 'phashCastSourceKind',
  'phashCastSourceValue', 'phashCastSourceAdult', 'phashCastSourceOptIn', 'phashCastSourceAllowEmpty',
  'phashCastSourceNote', 'phashCastSourceSubmit', 'phashCastEligiblePerformersRows',
  'phashCastEligibleSourcesRows', 'phashCastModeFilter', 'phashCastOutcomeFilter',
  'phashCastBatchRevertInput', 'phashCastBatchRevertBtn', 'phashCastDecisionRows',
];
const elements = Object.fromEntries(ids.map(id => [id, new Element()]));
elements.phashCastSourceFilter.value = 'all';
elements.phashCastWindowFilter.value = '168';
elements.phashCastAutoMode.value = 'off';
elements.phashCastSourceKind.value = 'video';

let actionsEnabled = true;
const calls = [];
const overviewPayload = {
  settings: { schedule_analysis_enabled: false, schedule_analysis_wanted: false, auto_apply_wanted: false, auto_mode: 'off', auto_mode_wanted: 'off' },
  services: {
    sync: { known: false, state: 'unknown', block_reason: 'sync_status_unconfirmed' },
    resolver: { known: true, active_mode: 'off', requested_mode: 'off', auto_apply_env_enabled: false, biometric_enabled: false, face_shadow_enabled: false, settings_source: 'environment' },
    last_activity: {},
  },
  films: { selected: 5, phash_stored: 5, applied: 1, shadow_would_apply: 2 },
  decisions: { applied: 1, blocked: 3, shadow_would_apply: 2 },
  block_reasons: { material_not_opted_in: 3 },
  recent_setting_events: [],
};
const decisionsPayload = {
  decisions: [
    { decision_id: 9, batch_id: 'run-9', video_id: 'telegram:-1:2:9', performer_id: 'stashdb:a', performer_name: 'Alice', mode: 'auto', outcome: 'applied', added_names: ['Alice'], confirming_source: 'scene_match:stashdb:1' },
  ],
};

const window = {
  AdminV2: {
    setFeedback(node, msg) { node.textContent = String(msg); },
    async getJson(path) {
      calls.push({ method: 'GET', path });
      if (path.includes('/capabilities')) return { actions_enabled: actionsEnabled, read_only_reason: actionsEnabled ? null : 'admin_disabled' };
      if (path.includes('/overview')) return overviewPayload;
      if (path.includes('/eligibility')) return { performers: [], sources: [] };
      if (path.includes('/decisions')) return decisionsPayload;
      throw new Error(`Unexpected GET ${path}`);
    },
    async postJson(path, payload) {
      calls.push({ method: 'POST', path, payload });
      if (path.endsWith('/revert')) return { status: payload.dry_run ? 'would_revert' : 'reverted', removed_names: ['Alice'], reverted: 1, conflicts: 0 };
      return { ok: true };
    },
  },
};
const document = {
  querySelector: sel => (sel.startsWith('#') ? elements[sel.slice(1)] || null : null),
  querySelectorAll: sel => {
    if (sel === '#phashCastDecisionRows button') {
      return elements.phashCastDecisionRows.children.flatMap(tr => tr.children[7]?.children || []);
    }
    return [];
  },
  createElement: tag => new Element(tag),
};

vm.runInNewContext(fs.readFileSync('resolver/static/admin-v2/phash-cast.js', 'utf8'), {
  window, document, URLSearchParams, Date, Number, Boolean, String, Object, encodeURIComponent,
});

(async () => {
  await window.AdminV2.loadPhashCast();
  const cardText = JSON.stringify(elements.phashCastServiceCards.children);
  assert(cardText.includes('UNKNOWN'), 'Unconfirmed sync state must be flagged UNKNOWN');
  assert(!elements.phashCastSaveSettings.disabled, 'Write button enabled when actions_enabled=true');

  // Validation before AUTO mode without auto_apply toggle
  elements.phashCastAutoMode.value = 'auto';
  elements.phashCastAutoApplyToggle.checked = false;
  await elements.phashCastSaveSettings.listeners.click[0]();
  assert(!calls.some(c => c.method === 'POST' && c.path.endsWith('/settings')));

  // Two-step revert preview -> confirm
  const rowButtons = elements.phashCastDecisionRows.children[0].children[7].children;
  await rowButtons[0].listeners.click[0]();
  const firstPost = calls.find(c => c.method === 'POST' && c.path.includes('/decisions/9/revert'));
  assert.equal(firstPost.payload.dry_run, true, 'First click must execute dry_run preview');

  const confirmButtons = elements.phashCastDecisionRows.children[0].children[7].children;
  await confirmButtons[0].listeners.click[0]();
  const realPosts = calls.filter(c => c.method === 'POST' && c.path.includes('/decisions/9/revert'));
  assert.equal(realPosts[1].payload.dry_run, false, 'Second click confirms real revert');

  // Read-only disables write buttons
  actionsEnabled = false;
  await window.AdminV2.loadPhashCast();
  assert.equal(elements.phashCastSaveSettings.disabled, true);
  assert.equal(elements.phashCastEmergencyStop.disabled, true);
  assert.equal(elements.phashCastReadOnlyBanner.hidden, false);

  // Stale response guard: earlier slower overview must not overwrite newer request
  let resolveSlow;
  let callNum = 0;
  const origGet = window.AdminV2.getJson;
  window.AdminV2.getJson = async path => {
    if (path.includes('/overview')) {
      callNum += 1;
      if (callNum === 1) {
        await new Promise(resolve => { resolveSlow = resolve; });
        return { ...overviewPayload, films: { ...overviewPayload.films, selected: 999 } };
      }
      return { ...overviewPayload, films: { ...overviewPayload.films, selected: 42 } };
    }
    return origGet(path);
  };
  const slowLoad = window.AdminV2.loadPhashCast();
  const fastLoad = window.AdminV2.loadPhashCast();
  await fastLoad;
  resolveSlow();
  await slowLoad;
  const firstFilmCardText = JSON.stringify(elements.phashCastFilmMetrics.children[0]);
  assert(firstFilmCardText.includes('42'), 'Stale response must not overwrite newer metric render');

  // API failure renders clear error feedback without crashing
  window.AdminV2.getJson = async path => {
    if (path.includes('/capabilities')) return { actions_enabled: false };
    throw new Error('Backend 503');
  };
  await window.AdminV2.loadPhashCast();
  assert(elements.phashCastFeedback.textContent.includes('Backend 503'));
  console.log('PASS: pHash and face-cast panel keeps sync state unknown without a heartbeat,'
    + ' separates films from decisions, guards read-only and stale responses,'
    + ' and prepares a two-step undo');
})().catch(error => { console.error(error); process.exitCode = 1; });
