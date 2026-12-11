// Contract for the Catalog matching panel: it renders the funnel from
// /admin/api/v2/matching/overview, keeps the numbers honest (hit rate, empty
// states) and stays wired into the Library tab strip.
'use strict';
const assert = require('node:assert');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.className = '';
    this.attributes = {};
    this._text = '';
  }
  append(...nodes) { this.children.push(...nodes); }
  addEventListener() {}
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name]; }
  replaceChildren(...nodes) { this.children = nodes; }
  set textContent(value) { this._text = String(value); }
  get textContent() { return this._text + this.children.map(child => child.textContent).join(' '); }
  querySelectorAll() { return []; }
}

const hosts = new Map();
for (const id of ['#matchingSummary', '#matchingMatchedRows', '#matchingAttemptRows',
  '#matchingChannelRows', '#matchingFeedback', '#matchingRefresh']) {
  hosts.set(id, new Element('div'));
}

const document = {
  querySelector: selector => hosts.get(selector) || null,
  createElement: tag => new Element(tag),
};

const requests = [];
let nextPayload = null;
const AdminV2 = {
  setFeedback: (host, message, kind) => { host.feedback = { message, kind: kind || 'status' }; },
  getJson: async url => { requests.push(url); return nextPayload; },
};

const window = { AdminV2 };
const source = fs.readFileSync('resolver/static/admin-v2/matching.js', 'utf8');
vm.runInNewContext(source, { window, document, Object, Number, String, Error });

const payload = {
  available: true,
  videos: { total: 28650, matched: 7471, unmatched: 21179 },
  unmatched: { with_phash: 17247, with_oshash: 28400, quarantined: 344 },
  matches: [{ source: 'stashdb:oshash', matched: 4648 }, { source: 'stashdb:phash', matched: 549 }],
  attempts: [
    { source: 'telegram_fingerprint', attempts: 9538, found: 1540, no_match: 7998, errors: 0, in_backoff: 0, hit_rate: 0.1614 },
    { source: 'telegram_caption_title_exact_v1', attempts: 3968, found: 0, no_match: 3968, errors: 76, in_backoff: 3600, hit_rate: 0 },
    { source: 'stashdb_performer_duration_v1', attempts: 2952, found: 572, no_match: 2380, errors: 0, in_backoff: 2377, hit_rate: null },
  ],
  throughput: { phash_last_hour: 93, phash_last_day: 1420, matches_last_hour: 12, matches_last_day: 210 },
  channels: [{ channel: 'studioarchivez', unmatched: 4210, with_phash: 1100, with_caption: 900, quarantined: 79 }],
};

(async () => {
  nextPayload = payload;
  await window.AdminV2.loadMatchingOverview();

  assert.deepEqual(requests, ['/admin/api/v2/matching/overview']);
  const summary = hosts.get('#matchingSummary').children;
  assert.equal(summary.length, 7, 'the funnel renders one metric card per stage, plus the two rates');
  assert.equal(summary[0].className, 'metric-card');
  assert.match(summary[0].textContent, /Matched/);
  assert.match(summary[0].textContent, /7,471/);
  assert.match(summary[1].textContent, /21,179/);
  assert.match(summary[4].textContent, /344/);
  assert.match(summary[5].textContent, /pHash\/h/, 'the generation rate is on the panel');
  assert.match(summary[5].textContent, /93/);
  assert.match(summary[5].textContent, /1,420/, 'the generation rate also shows the day');
  assert.match(summary[6].textContent, /Matches\/h/);
  assert.match(hosts.get('#matchingFeedback').feedback.message, /93 pHash and 12 matches/);

  const attempts = hosts.get('#matchingAttemptRows').children[0].children[0].children[1].children;
  assert.equal(attempts.length, 3, 'every strategy with recorded attempts is listed');
  assert.match(attempts[0].textContent, /fingerprint/, 'telegram source prefixes are dropped for display');
  assert.match(attempts[0].textContent, /16\.1%/, 'hit rate is rendered from the projection');
  assert.match(attempts[2].textContent, /—/, 'a strategy without a denominator shows no hit rate');

  const channels = hosts.get('#matchingChannelRows').children[0].children[0].children[1].children;
  assert.match(channels[0].textContent, /studioarchivez/);
  assert.match(channels[0].textContent, /4,210/);
  assert.equal(channels[0].children[1].getAttribute('data-label'), 'Unmatched',
    'numeric cells carry a column label for the stacked mobile layout');

  nextPayload = {
    available: true,
    videos: { total: 0, matched: 0, unmatched: 0 },
    unmatched: { with_phash: 0, with_oshash: 0, quarantined: 0 },
    matches: [], attempts: [], channels: [],
  };
  // A payload from an older resolver carries no throughput block at all.
  await window.AdminV2.loadMatchingOverview();
  assert.match(hosts.get('#matchingMatchedRows').children[0].textContent, /No film has been matched yet/);
  assert.match(hosts.get('#matchingAttemptRows').children[0].textContent, /No matching attempt was recorded yet/);

  nextPayload = { available: false };
  await window.AdminV2.loadMatchingOverview();
  assert.equal(hosts.get('#matchingFeedback').feedback.kind, 'error');

  const template = fs.readFileSync('resolver/templates/admin_v2.html', 'utf8');
  assert.ok(template.includes('src="/admin/assets-v2/matching.js"'), 'the panel script must be loaded');
  assert.ok(template.includes('id="libraryMatchingTab"'), 'the panel owns a bookmarkable Library tab');
  assert.ok(template.includes('id="libraryMatchingPane"'), 'the panel owns its tab panel');
  assert.ok(template.indexOf('assets-v2/matching.js') < template.indexOf('assets-v2/admin-v2-main.js'),
    'matching.js must load before admin-v2-main.js freezes the AdminV2 namespace');

  const core = fs.readFileSync('resolver/static/admin-v2/admin-v2-core.js', 'utf8');
  assert.ok(core.includes("matching: '#libraryMatchingPane'"), 'the router must toggle the matching pane');
  assert.ok(core.includes("if (tab === 'matching') loadMatchingOverview();"), 'the router must load the panel');

  console.log('PASS: Catalog matching panel renders the funnel, hit rates and empty/error states');
})();
