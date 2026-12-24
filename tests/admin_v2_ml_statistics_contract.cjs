// Contract for the ML statistics panel (Maintenance → ML statistics).
// It is a read-only view: one GET, a missing number prints as an em dash, a real
// zero prints as 0, and matcher levels are never presented as accuracy.
'use strict';
const assert = require('node:assert');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.className = '';
    this.dataset = {};
    this.attributes = {};
    this.listeners = {};
    this.hidden = false;
    this.value = '';
    this._text = '';
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; this._text = ''; }
  addEventListener(type, handler) { this.listeners[type] = handler; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name]; }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map(child => child.textContent).join(' '); }
  click() { this.listeners.click?.(); }
  change() { this.listeners.change?.(); }
}

const HOSTS = [
  'mlStatsView', 'mlStatsPeriod', 'mlStatsChannel', 'mlStatsFrom', 'mlStatsTo', 'mlStatsRefresh',
  'mlStatsClearRange', 'mlStatsFilters', 'mlStatsFeedback', 'mlStatsError', 'mlStatsNotice',
  'mlStatsWindow', 'mlStatsForecast', 'mlStatsThroughput', 'mlStatsFilms', 'mlStatsChannels',
  'mlStatsQueue', 'mlStatsErrors', 'mlStatsSkips', 'mlStatsDecisions', 'mlStatsLevels',
  'mlStatsFrames', 'mlStatsCast', 'mlStatsProposals', 'mlStatsTransfer', 'mlStatsRuns',
  'mlStatsNotes',
];
const hosts = new Map();
for (const id of HOSTS) hosts.set(`#${id}`, new Element('div'));
const document = {
  querySelector: selector => hosts.get(selector) || null,
  createElement: tag => new Element(tag),
};

const gets = [];
let payload = null;
let failure = null;
const AdminV2 = {
  V2_API: '/admin/api/v2',
  getJson: async url => {
    if (failure) throw new Error(failure);
    gets.push(url);
    return payload;
  },
  postJson: async () => { throw new Error('the panel must not post'); },
};

const source = fs.readFileSync('resolver/static/admin-v2/ml-statistics.js', 'utf8');
vm.runInNewContext(source, {
  window: { AdminV2 }, document, Object, Number, String, Boolean, Array, Date, Promise, Error,
  JSON, Math, Intl, URLSearchParams, encodeURIComponent, isNaN,
});

const texts = (selector, label) => hosts.get(selector).children
  .filter(node => node.children.some(child => child.textContent === label))
  .map(node => node.children.map(child => child.textContent));
const cardText = (selector, label) => {
  const found = texts(selector, label)[0];
  return found ? found.join('|') : null;
};
const cardValue = (selector, label) => {
  const found = texts(selector, label)[0];
  return found ? `${found[0]}|${found[1]}` : null;
};

function emptyPayload() {
  return {
    ok: true,
    generated_at: '2026-12-20T12:00:05+00:00',
    window: { period: '24h', from: '2026-12-19T12:00:00+00:00', to: '2026-12-20T12:00:00+00:00', hours: 24, explicit_range: false },
    channel: 'all',
    films: { available: true, analyzed: 0, with_completed_analysis: 0, with_failed_analysis: 0, skipped: 0, first_time: 0, repeat: 0, by_channel: [] },
    jobs: { rows: 0, done: 0, queued: 0, processing: 0, failed: 0, skipped: 0, retried: 0 },
    queue: { available: true, analysis_queued: 0, analysis_processing: 0, analysis_backlog: 0, analysis_backlog_films: 0, oldest_queued_seconds: null, oldest_running_seconds: null, analysis_failed_recorded: 0, phash_queued: 0, phash_processing: 0, phash_queued_films: 0 },
    errors: { available: true, jobs: 0, films: 0, labels: [], labels_truncated: false },
    skips: { available: true, jobs: 0, films: 0, reasons: [], reasons_truncated: false },
    decisions: {
      available: true, total: 0, films: 0,
      levels: { auto: { decisions: null, films: null }, candidate: { decisions: null, films: null }, no_result: { decisions: null, films: null } },
      unexpected_levels: [], threshold_range: { min: null, max: null }, reasons: [],
      meaning: "'auto' is the level the matcher would accept on its own, not a confirmed identity, and the share of a level is not accuracy.",
    },
    frames: { available: true, read: null, without_face: 0, usable: null, usable_share: null },
    auto_gate: { available: true, unrecorded: 0, would_apply: 0, blocked: 0 },
    cast_writes: { available: true, outcomes: {}, applied: { rows: 0, films: 0 }, no_cast_history: 'video_performers records no timestamp.', meaning: 'Only an applied audit row changed catalog cast.' },
    proposals: { available: true, created: 0, decided: 0, applied: 0, awaiting_review_now: 0 },
    runs: { available: true, count: 0, with_reported_counters: 0, in_flight: 0, counters: { videos_checked: null }, films_per_run: null, latest: [], truncated: false, list_limit: 200, meaning: 'Counters are each run’s own record.' },
    schedule: { available: false, reason: 'schedule_row_missing' },
    transfer: { available: true, range: { from: null, to: null, explicit: true }, jobs: 0, measured_jobs: 0, unmeasured_jobs: 0, films: 0, films_without_measurement: 0, bytes_total: null, bytes_mean: null, bytes_median: null, bytes_max: null, meaning: 'Measured bytes_read only.' },
    transfer_ledger: { available: false, reason: 'ledger_unreadable' },
    throughput: { available: true, completed_in_window: 0, reliable: false, reason: 'no_completions_in_period', mean_service_seconds: null, p95_service_seconds: null },
    forecast: { available: true, state: 'unavailable', reason: 'no_completions_in_period', backlog_jobs: 0, backlog_films: 0, rate_per_hour: null, seconds_remaining: null, eta_at: null },
    completeness: { unavailable: [], detail: [], statement_timeout_seconds: 10, read_only: true },
  };
}

function fullPayload() {
  const base = emptyPayload();
  return {
    ...base,
    window: { ...base.window, period: 'custom', explicit_range: true },
    films: { available: true, analyzed: 6, with_completed_analysis: 4, with_failed_analysis: 1, skipped: 2, first_time: 5, repeat: 1, by_channel: [{ channel: 'phash-generation', films: 5, jobs: 6, done: 4, failed: 0, skipped: 2 }, { channel: 'queue', films: 3, jobs: 3, done: 0, failed: 1, skipped: 0 }] },
    jobs: { rows: 9, done: 4, queued: 1, processing: 1, failed: 1, skipped: 2, retried: 1 },
    queue: { available: true, analysis_queued: 1, analysis_processing: 1, analysis_backlog: 2, analysis_backlog_films: 2, oldest_queued_seconds: 3600, oldest_running_seconds: 1200, analysis_failed_recorded: 1, phash_queued: 1, phash_processing: 0, phash_queued_films: 1 },
    errors: { available: true, jobs: 2, films: 1, labels: [{ reason: 'FaceDecoderError', jobs: 2, films: 1 }], labels_truncated: true },
    skips: { available: true, jobs: 2, films: 2, reasons: [{ reason: 'no_frames', jobs: 1, films: 1 }, { reason: 'unspecified', jobs: 1, films: 1 }] },
    decisions: {
      available: true, total: 4, films: 4,
      levels: {
        auto: { decisions: 2, films: 2, score_mean: 0.87, score_max: 0.91, score_missing: 0, with_candidate: 2 },
        candidate: { decisions: 1, films: 1, score_mean: 0.68, score_max: 0.68, score_missing: 0, with_candidate: 0 },
        no_result: { decisions: 1, films: 1, score_mean: null, score_max: null, score_missing: 1, with_candidate: 0 },
      },
      unexpected_levels: [], threshold_range: { min: 0.62, max: 0.7 }, reasons: [{ reason: 'identity', decisions: 2, films: 2 }],
      meaning: base.decisions.meaning,
    },
    frames: { available: true, read: 105, without_face: 20, multiple_faces: 0, small_face: 19, invalid: 0, usable: 24, usable_share: 0.2286 },
    auto_gate: { available: true, unrecorded: 2, would_apply: 1, blocked: 1 },
    cast_writes: { available: true, outcomes: { applied: { rows: 0, films: 0, cast_first: 0, cast_widened: 0 }, shadow_would_apply: { rows: 1, films: 1 }, reverted: { rows: 1, films: 1 } }, applied: { rows: 0, films: 0, cast_first: 0, cast_widened: 0 }, no_cast_history: base.cast_writes.no_cast_history, meaning: base.cast_writes.meaning },
    proposals: { available: true, created: 3, decided: 2, applied: 0, applied_films: 0, awaiting_review_now: 2 },
    runs: { available: true, count: 3, with_reported_counters: 2, in_flight: 1, films_per_run: 12, truncated: false, list_limit: 200, counters: { videos_checked: 24 }, latest: [{ job_id: 'r-3', state: 'queued', created_at: '2026-12-20T11:48:00+00:00', counters: {}, progress: null }, { job_id: 'r-1', state: 'done', created_at: '2026-12-20T10:00:00+00:00', counters: { videos_checked: 20, phash_generated: 20, face_analysis_queued: 20, face_analysis_no_frames: 1, face_analysis_skipped: 1, face_analysis_errors: 0 }, batch_limit: 20, progress: { stage: 'face-analysis', completed: 20, total: 20 } }], meaning: base.runs.meaning },
    schedule: { available: true, enabled: true, cron: '*/30 * * * *', revision: 3, next_run_at: '2026-12-20T12:30:00+00:00' },
    transfer: { available: true, range: { from: '2026-12-15T00:00:00+00:00', to: '2026-12-20T12:00:00+00:00', explicit: true }, jobs: 4, measured_jobs: 3, unmeasured_jobs: 1, films: 4, films_without_measurement: 1, bytes_total: 838860800, bytes_mean: 279620266, bytes_median: 125829120, bytes_max: 629145600 },
    transfer_ledger: { available: true, day: '2026-12-20', bytes_reserved: 6871947673, daily_limit: 21474836480, percent_used: 32, resets_at: '2026-12-21T00:00:00+00:00' },
    throughput: { available: true, completed_in_window: 4, reliable: true, basis: 'measured_completion_interval', rate_per_hour_observed: 1.5, mean_gap_seconds: 2400, mean_service_seconds: 57.5, p95_service_seconds: 78 },
    forecast: { available: true, state: 'estimated', reason: null, backlog_jobs: 2, backlog_films: 2, rate_per_hour: 1.5, seconds_remaining: 4800, eta_at: '2026-12-20T13:20:00+00:00' },
    completeness: { unavailable: [], detail: [], statement_timeout_seconds: 10, read_only: true },
  };
}

(async () => {
  assert.equal(typeof AdminV2.loadMlStats, 'function', 'the panel hands its loader to the router');

  // A failed read is stated as a failed read, and says nothing was written.
  failure = 'Admin is only available locally.';
  await AdminV2.loadMlStats({ force: true });
  failure = null;
  assert.equal(hosts.get('#mlStatsError').hidden, false, 'a failed read must be visible');
  assert.match(hosts.get('#mlStatsError').textContent, /Admin is only available locally/);
  assert.match(hosts.get('#mlStatsError').textContent, /only reads/);
  assert.match(hosts.get('#mlStatsFeedback').textContent, /could not be read/);

  // No data at all: zeroes stay zeroes, unmeasured values stay em dashes.
  payload = emptyPayload();
  gets.length = 0;
  await AdminV2.loadMlStats({ force: true });
  assert.equal(gets.length, 1, 'one request per load');
  assert.equal(gets[0], '/admin/api/v2/ml/run-stats?period=24h&channel=all');
  assert.equal(hosts.get('#mlStatsError').hidden, true, 'a successful read clears the failure');
  assert.equal(cardValue('#mlStatsFilms', 'Films analysed'), 'Films analysed|0', 'a real zero prints as 0');
  assert.equal(cardValue('#mlStatsTransfer', 'Transfer moved'), 'Transfer moved|—',
    'no measured byte count is not zero transferred');
  assert.equal(cardValue('#mlStatsForecast', 'Estimated completion').includes('No estimate'), true,
    'no measured rate means no completion estimate');
  assert.match(cardText('#mlStatsForecast', 'Estimated completion'), /No analysis completed/);
  assert.equal(cardValue('#mlStatsDecisions', 'Auto'), undefined,
    'a level nobody recorded is not rendered as a zero count');
  assert.match(cardValue('#mlStatsQueue', 'Queued now'), /Queued now\|0/);
  assert.match(hosts.get('#mlStatsWindow').textContent, /Read-only aggregate/);
  assert.match(hosts.get('#mlStatsRuns').textContent, /No phash-generation schedule row/);

  // Populated period: estimate, sources, and the cast write separation.
  payload = fullPayload();
  hosts.get('#mlStatsPeriod').value = '7d';
  hosts.get('#mlStatsChannel').value = 'queue';
  hosts.get('#mlStatsFrom').value = '2026-12-15T00:00';
  hosts.get('#mlStatsTo').value = '2026-12-20T12:00';
  gets.length = 0;
  hosts.get('#mlStatsRefresh').click();
  for (let tick = 0; tick < 20; tick += 1) await new Promise(resolve => setImmediate(resolve));
  assert.match(gets[0], /period=7d/);
  assert.match(gets[0], /channel=queue/);
  assert.match(gets[0], /date_from=20\d\d-\d\d-\d\dT/, 'the explicit range is sent as UTC');
  assert.match(gets[0], /date_to=/, 'an explicit range travels with the request');

  assert.match(cardValue('#mlStatsForecast', 'Estimated completion'), /12\/20\/2026/,
    'the estimate prints the measured completion moment');
  assert.match(cardValue('#mlStatsThroughput', 'Measured rate'), /1\.5\/h/);
  assert.match(hosts.get('#mlStatsFilms').textContent, /6/);
  assert.match(hosts.get('#mlStatsChannels').textContent, /Scheduled run/);
  assert.match(hosts.get('#mlStatsChannels').textContent, /Manual queue/);
  assert.match(cardValue('#mlStatsDecisions', 'Auto'), /Auto\|2/);
  assert.match(hosts.get('#mlStatsLevels').textContent, /not an accuracy rate/,
    'the level breakdown must say that a share is not accuracy');
  assert.doesNotMatch(hosts.get('#mlStatsDecisions').textContent, /accuracy/,
    'the cards themselves never call a share accuracy');
  assert.equal(cardValue('#mlStatsCast', 'Cast writes applied'), 'Cast writes applied|0',
    'two auto decisions with no audit row is zero cast writes');
  assert.match(cardValue('#mlStatsCast', 'Shadow-only decisions'), /1/);
  assert.match(hosts.get('#mlStatsFrames').textContent, /22\.9 %/);
  assert.match(hosts.get('#mlStatsErrors').textContent, /FaceDecoderError/);
  assert.match(hosts.get('#mlStatsErrors').textContent, /most frequent labels/);
  assert.match(hosts.get('#mlStatsRuns').textContent, /checked 20 · pHash 20/);
  assert.match(hosts.get('#mlStatsRuns').textContent, /Still waiting|queued/);
  assert.match(hosts.get('#mlStatsTransfer').textContent, /800 MB/);
  assert.match(hosts.get('#mlStatsTransfer').textContent, /6\.4 GB of 20 GB/);
  assert.match(hosts.get('#mlStatsNotes').textContent, /read-only transaction/);
  assert.equal(gets.filter(url => !url.startsWith('/admin/api/v2/ml/run-stats')).length, 0,
    'the panel reads one endpoint and nothing else');

  // A partially unreadable response is announced, not hidden.
  payload = { ...fullPayload(), completeness: { unavailable: ['cast_writes'], detail: ['cast_writes:42P01'], statement_timeout_seconds: 10, read_only: true }, cast_writes: { available: false } };
  await AdminV2.loadMlStats({ force: true });
  assert.equal(hosts.get('#mlStatsNotice').hidden, false);
  assert.match(hosts.get('#mlStatsNotice').textContent, /cast writes figures could not be read/);
  assert.match(hosts.get('#mlStatsFeedback').textContent, /1 section\(s\) could not be read/);

  // Static wiring: every element the module paints into exists in the template.
  const template = fs.readFileSync('resolver/templates/admin_v2.html', 'utf8');
  const referenced = [...source.matchAll(/\$\('#([A-Za-z0-9_]+)'\)/g)].map(match => match[1]);
  assert.ok(referenced.length >= 20, 'the panel is expected to paint into its own elements');
  for (const id of new Set(referenced)) {
    assert.ok(template.includes(`id="${id}"`), `the template must own #${id}`);
  }
  assert.ok(template.includes('data-maintenance-tab="ml"'), 'ml is a bookmarkable Maintenance tab');
  assert.ok(template.includes('aria-controls="mMlPane"'), 'the tab names its pane');
  assert.ok(template.includes('id="mMlPane" hidden role="tabpanel"'), 'the pane is a hidden tabpanel');
  assert.ok(template.includes('src="/admin/assets-v2/ml-statistics.js"'), 'the module is loaded');
  assert.ok(template.indexOf('assets-v2/ml-statistics.js') < template.indexOf('assets-v2/admin-v2-main.js'),
    'the module must load before admin-v2-main.js freezes the AdminV2 namespace');
  assert.ok(!/postJson|putJson|deleteJson|fetch\(/.test(source),
    'the panel has no write path at all');

  const core = fs.readFileSync('resolver/static/admin-v2/admin-v2-core.js', 'utf8');
  assert.ok(core.includes("'ml'"), 'the router knows the ml tab');
  assert.ok(core.includes("ml: '#mMlPane'"), 'the ml tab maps to its pane');
  assert.ok(core.includes('window.AdminV2.loadMlStats?.()'), 'the router loads the panel on entry');

  const css = fs.readFileSync('resolver/static/admin-v2/admin-v2.css', 'utf8');
  assert.ok(css.includes('.ml-stats-columns { display: grid'), 'the columns need a grid');
  assert.ok(/@media \(max-width: 900px\)[\s\S]*\.ml-stats-columns \{ grid-template-columns: 1fr; \}/.test(css),
    'the two column blocks stack on a phone');
  assert.ok(/@media \(max-width: 600px\)[\s\S]*\.ml-stats-secondary \{ grid-template-columns: 1fr; \}/.test(css),
    'the secondary cards collapse to one column on a small screen');

  console.log('PASS: ML statistics panel reads once, separates missing from zero, and never claims accuracy');
})();
