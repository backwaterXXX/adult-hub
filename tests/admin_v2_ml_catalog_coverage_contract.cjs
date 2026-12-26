// Contract for the catalog coverage panel (Maintenance → ML statistics, second read).
// It counts the whole catalog once, reads one endpoint, and never presents a
// detectability share as accuracy, an unmeasured value as zero, or a proposal,
// a shadow answer and a catalog write as one number.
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

// The panel owns the mlCoverage* hosts and borrows the ML period controls.
const HOSTS = [
  'mlCoverageView', 'mlCoverageRefresh', 'mlCoverageFeedback', 'mlCoverageError', 'mlCoverageNotice',
  'mlCoverageWindow', 'mlCoverageProgress', 'mlCoverageDedup', 'mlCoveragePersons', 'mlCoverageCast',
  'mlCoverageRelevance', 'mlCoverageTempo', 'mlCoverageGaps', 'mlCoverageNotes',
  'mlStatsPeriod', 'mlStatsChannel', 'mlStatsFrom', 'mlStatsTo', 'mlStatsClearRange',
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

const source = fs.readFileSync('resolver/static/admin-v2/ml-catalog-coverage.js', 'utf8');
vm.runInNewContext(source, {
  window: { AdminV2 }, document, Object, Number, String, Boolean, Array, Date, Promise, Error,
  JSON, Math, Intl, URLSearchParams, encodeURIComponent, isNaN,
});

const texts = (selector, label) => hosts.get(selector).children
  .filter(node => node.children.some(child => child.textContent === label))
  .map(node => node.children.map(child => child.textContent));
const cardValue = (selector, label) => {
  const found = texts(selector, label)[0];
  return found ? `${found[0]}|${found[1]}` : undefined;
};
const cardText = (selector, label) => {
  const found = texts(selector, label)[0];
  return found ? found.join('|') : undefined;
};
const rowText = selector => hosts.get(selector).children
  .map(node => node.textContent).filter(text => text.trim()).join('\n');
// Every figure the panel shows as a number, plus the prose that explains it.
const painted = () => ['#mlCoverageWindow', '#mlCoverageProgress', '#mlCoverageDedup',
  '#mlCoveragePersons', '#mlCoverageCast', '#mlCoverageRelevance', '#mlCoverageTempo',
  '#mlCoverageGaps'].map(selector => hosts.get(selector).textContent).join('\n');

function unreadablePayload() {
  return {
    ok: true,
    generated_at: '2026-12-26T11:46:56+00:00',
    window: { period: '24h', from: '2026-12-25T11:46:56+00:00', to: '2026-12-26T11:46:56+00:00', hours: 24, explicit_range: false },
    channel: 'all',
    catalog: { available: false, films_total: null, fingerprint_complete: null, unique_in_scope: null, answered_unique: null, remaining_unique: null },
    progress: { available: false, completed: null, completed_persisted: null },
    persons: { available: false, identities_claimed: null },
    duplicate_relations: { available: false, counts: {}, identical_losers: null },
    relevance: { available: false, reported: false, reason: 'source_unavailable' },
    cast_outcomes: { available: false, applied_rows: null, shadow_rows: null },
    proposals: { available: false, total: null },
    ledger: { available: false, complete: null, gaps: [] },
    rate: { available: false, measured: false },
    transfer: { available: false, bytes_mean: null },
    eta: { available: false, state: 'unavailable', reason: 'source_unavailable' },
    completeness: {
      unavailable: ['duplicates', 'catalog', 'progress', 'persons', 'proposals', 'cast_outcomes', 'ledger', 'throughput'],
      detail: ['catalog:42P01'], statement_timeout_seconds: 10, read_only: true, aggregate_only: true, per_film_queries: 0,
    },
  };
}

function emptyCatalogPayload() {
  // A catalog that exists but has never been through the pipeline: real zeroes.
  return {
    ok: true,
    generated_at: '2026-12-26T11:46:56+00:00',
    window: { period: '24h', from: '2026-12-25T11:46:56+00:00', to: '2026-12-26T11:46:56+00:00', hours: 24, explicit_range: false },
    channel: 'all',
    catalog: {
      available: true, films_total: 1200, fingerprint_complete: 0, hidden_duplicate_films: 0,
      hidden_duplicates_in_scope: 0, unique_in_scope: 0, answered_unique: 0, remaining_unique: 0,
      never_queued: 0, hidden_share: 0, answered_share: 0,
      basis: 'lifetime', meaning: 'Nothing has been fingerprinted yet.',
    },
    progress: {
      available: true, ever_queued: 0, completed: 0, completed_persisted: 0, completed_with_moments: 0,
      completed_without_record: 0, queued_now: 0, failed: 0, skipped: 0, job_rows: 0, done_rows: 0,
      done_rows_without_decision: 0, persisted_share: null, duplicates_excluded: true,
      basis: 'lifetime', meaning: 'No job row exists.',
    },
    persons: {
      available: true, identities_claimed: 0, identities_at_auto: 0, films_with_a_claim: 0,
      films_at_auto: 0, decision_rows: 0, decision_rows_without_run_token: 0,
      films_with_faceless_run: 0, films_with_frames_read: 0, films_with_usable_face: 0,
      face_found_share: null, basis: 'lifetime', meaning: 'No decision row exists.',
    },
    duplicate_relations: { available: true, counts: { identical: 0 }, identical_losers: 0 },
    relevance: {
      available: false, reported: false, reason: 'no_independent_labels', independent_label_rows: 0,
      human_verdicts: { approved: 0, rejected: 0, skipped: 0 }, human_verdict_rows: 0,
      meaning: 'Precision, recall and a false-match rate need labels the pipeline did not produce, so no accuracy figure is reported here.',
    },
    cast_outcomes: {
      available: true, source: 'face_cast_decisions_audit', outcomes: {}, modes: {}, applied_rows: 0,
      applied_films: 0, applied_persons: 0, reverted_rows: 0, shadow_rows: 0, shadow_films: 0,
      basis: 'lifetime audit rows', meaning: 'Nothing was written.',
    },
    proposals: {
      available: true, total: 0, pending: 0, applied: 0, approved_not_applied: 0, approved_total: 0,
      rejected: 0, withdrawn: 0, skipped: 0, from_face_pipeline: 0, face_pending: 0, films: 0, persons: 0,
      meaning: 'No proposal was raised.',
    },
    ledger: {
      available: true, complete: false, face_stage_rows: 0, pipeline_stage_rows: 0,
      gaps: ['no_face_stage_in_the_per_film_ledger', 'no_per_film_ledger_rows_for_pipeline_stages'],
      face_stages: ['face', 'face_analysis'], pipeline_stages: ['phash', 'artwork'],
      meaning: 'The per-film ledger is what lets a stage say this film is already answered.',
    },
    rate: {
      available: true, completed_films_in_window: 0, completion_rows_in_window: 0,
      max_rows_per_film: 0, unit: 'unique_films', rate_per_hour: null,
      window_seconds: 86400, active_span_seconds: null, mean_service_seconds: null,
      p95_service_seconds: null, films_with_service: 0, min_rate_samples: 3, measured: false,
      basis: null, reason: 'no_completions_in_period',
      meaning: 'Unique films per hour that this period own completion timestamps produced.',
    },
    transfer: {
      available: true, unit: 'bytes_per_unique_film', measured_films: 0, films_in_window: 0,
      films_unmeasured: 0, measured_jobs: 0, unmeasured_jobs: 0, max_jobs_per_film: 0,
      jobs_per_measured_film: null, excluded_rows: 0, bytes_mean: null, bytes_median: null,
      bytes_total: null, bytes_max: null, basis: 'video_phash_jobs',
      meaning: 'A job with no recorded size counts as unmeasured, never as zero bytes.',
    },
    eta: {
      available: true, state: 'clear', reason: null, remaining_unique_films: 0, rate_per_hour: null,
      rate_basis: null, hours_remaining: null, days_remaining: null, bytes_basis: null,
      estimated_bytes_for_backlog: null,
      measurement: {
        period: '24h', from: '2026-12-25T11:46:56+00:00', to: '2026-12-26T11:46:56+00:00',
        unit: 'unique_films', completions_used: 0, completion_rows_in_window: 0,
      },
      meaning: 'Unique films without a stored result, divided by the rate this window measured.',
    },
    completeness: { unavailable: [], detail: [], statement_timeout_seconds: 10, read_only: true, aggregate_only: true, per_film_queries: 0 },
  };
}

function fullPayload() {
  // The same shape the aggregate produces over a fixture catalog (see
  // tests/test_ml_catalog_coverage.py), so the panel is pinned to real keys.
  return {
    ok: true,
    generated_at: '2026-12-26T11:46:56+00:00',
    window: { period: '7d', from: '2026-12-19T11:46:56+00:00', to: '2026-12-26T11:46:56+00:00', hours: 168, explicit_range: false },
    channel: 'all',
    catalog: {
      available: true, films_total: 6, fingerprint_complete: 5, hidden_duplicate_films: 1,
      hidden_duplicates_in_scope: 1, unique_in_scope: 4, answered_unique: 1, remaining_unique: 3,
      never_queued: 2, hidden_share: 0.2, answered_share: 0.25,
      basis: 'videos rows, current-generation fingerprints only',
      meaning: 'The catalog the face pipeline speaks for.',
    },
    progress: {
      available: true, ever_queued: 3, completed: 2, completed_persisted: 1, completed_with_moments: 1,
      completed_without_record: 1, queued_now: 1, failed: 1, skipped: 0, job_rows: 6, done_rows: 4,
      done_rows_without_decision: 1, persisted_share: 0.5, duplicates_excluded: true,
      basis: 'lifetime over video_face_analysis_jobs',
      meaning: 'completed is a closed job row; completed_persisted also has the decision it was meant to store.',
    },
    persons: {
      available: true, identities_claimed: 3, identities_at_auto: 1, films_with_a_claim: 1,
      films_at_auto: 1, decision_rows: 3, decision_rows_without_run_token: 1,
      films_with_faceless_run: 1, films_with_frames_read: 1, films_with_usable_face: 1,
      face_found_share: 1, basis: 'lifetime over video_face_decisions',
      meaning: 'A claim is a name the matcher attached to a face, not a confirmed person.',
    },
    duplicate_relations: { available: true, counts: { identical: 1, similar: 1 }, identical_losers: 1 },
    relevance: {
      available: false, reported: false, reason: 'no_independent_labels', independent_label_rows: 0,
      human_verdicts: { approved: 2, rejected: 1, skipped: 0 }, human_verdict_rows: 3,
      meaning: 'Precision, recall and a false-match rate need labels the pipeline did not produce, so no accuracy figure is reported here.',
    },
    cast_outcomes: {
      available: true, source: 'face_cast_decisions_audit',
      outcomes: {
        applied: { rows: 1, films: 1, persons: 1, reverted_rows: 0 },
        reverted: { rows: 1, films: 1, persons: 1, reverted_rows: 1 },
        shadow_would_apply: { rows: 2, films: 2, persons: 2, reverted_rows: 0 },
        blocked: { rows: 1, films: 1, persons: 1, reverted_rows: 0 },
      },
      modes: {
        auto: { rows: 2, applied: 1, shadow: 0, refused: 1 },
        shadow: { rows: 2, applied: 0, shadow: 2, refused: 0 },
        off: { rows: 1, applied: 0, shadow: 0, refused: 1 },
      },
      applied_rows: 1, applied_films: 1, applied_persons: 1, reverted_rows: 1, shadow_rows: 2,
      shadow_films: 2, basis: 'lifetime audit rows',
      meaning: 'Only an applied row changed catalog cast.',
    },
    proposals: {
      available: true, total: 5, pending: 2, applied: 1, approved_not_applied: 1, approved_total: 2,
      rejected: 1, withdrawn: 0, skipped: 0, from_face_pipeline: 4, face_pending: 2, films: 4, persons: 3,
      meaning: 'Proposals ask a person to decide; they are not cast changes.',
    },
    ledger: {
      available: true, complete: false, face_stage_rows: 0, pipeline_stage_rows: 0,
      gaps: ['no_face_stage_in_the_per_film_ledger', 'no_per_film_ledger_rows_for_pipeline_stages',
        '1_completed_jobs_left_no_decision_row', '1_decision_rows_name_no_run'],
      face_stages: ['face', 'face_analysis'], pipeline_stages: ['phash', 'artwork'],
      meaning: 'Without the per-film ledger, repeat work is prevented only by the job rows.',
    },
    rate: {
      // Three closed job rows answered two distinct films across a 23 h 49 min span.
      available: true, unit: 'unique_films', completed_films_in_window: 2,
      completion_rows_in_window: 3, max_rows_per_film: 2, rate_per_hour: 0.042,
      window_seconds: 604800, active_span_seconds: 85714, rate_per_hour_observed: 0.042,
      rate_per_hour_from_service_time: 6.0, rate_per_hour_over_window: 0.012,
      mean_service_seconds: 600, p95_service_seconds: 720, films_with_service: 2,
      min_rate_samples: 3, measured: true,
      basis: 'measured_completion_interval', reason: null,
      meaning: 'Unique films per hour that this period measured.',
    },
    transfer: {
      available: true, unit: 'bytes_per_unique_film', measured_films: 2, films_in_window: 2,
      films_unmeasured: 0, measured_jobs: 3, unmeasured_jobs: 1, max_jobs_per_film: 2,
      jobs_per_measured_film: 1.5, excluded_rows: 1, bytes_mean: 1048576,
      bytes_median: 1048576, bytes_total: 2097152, bytes_max: 1572864,
      basis: "video_phash_jobs.bytes_read summed per film over job_kind='phash' rows",
      meaning: 'A job with no recorded size counts as unmeasured, never as zero bytes.',
    },
    eta: {
      available: true, state: 'estimated', reason: null, remaining_unique_films: 3,
      rate_per_hour: 0.042, rate_basis: 'measured_completion_interval', hours_remaining: 71.4,
      days_remaining: 3, estimated_bytes_for_backlog: 3145728, bytes_basis: 'per_unique_film',
      measurement: {
        period: '7d', from: '2026-12-19T11:47:04+00:00', to: '2026-12-26T11:47:04+00:00',
        unit: 'unique_films', completions_used: 2, completion_rows_in_window: 3,
      },
      meaning: 'Unique films without a stored result divided by the measured film rate.',
    },
    completeness: { unavailable: [], detail: [], statement_timeout_seconds: 10, read_only: true, aggregate_only: true, per_film_queries: 0 },
  };
}

(async () => {
  // A failed read says so and promises nothing about writes.
  failure = 'coverage endpoint answered 503';
  await AdminV2.loadMlCoverage({ force: true });
  assert.equal(hosts.get('#mlCoverageError').hidden, false, 'a failed read must be visible');
  assert.match(hosts.get('#mlCoverageError').textContent, /coverage endpoint answered 503/);
  assert.match(hosts.get('#mlCoverageError').textContent, /Nothing was written; the panel only reads/);
  assert.match(hosts.get('#mlCoverageFeedback').textContent, /could not be read/);
  failure = null;

  // Nothing readable: no card silently becomes a zero.
  payload = unreadablePayload();
  gets.length = 0;
  await AdminV2.loadMlCoverage({ force: true });
  assert.equal(gets.length, 1, 'one request per load');
  assert.equal(gets[0], '/admin/api/v2/ml/catalog-coverage?period=24h&channel=all');
  assert.match(rowText('#mlCoverageProgress'), /are not zeroes/, 'an unread catalog is not a zero catalog');
  assert.equal(cardValue('#mlCoverageProgress', 'Films in the catalog'), undefined,
    'no cards are painted from a catalog that was never read');
  assert.match(rowText('#mlCoverageDedup'), /could not be read, so no figure above claims to have excluded duplicates/);
  assert.match(rowText('#mlCoveragePersons'), /matcher decision records could not be read/);
  assert.match(rowText('#mlCoverageCast'), /cast audit and the review queue could not be read/);
  assert.match(rowText('#mlCoverageTempo'), /Measured tempo —/, 'an unmeasured rate is an em dash');
  assert.match(rowText('#mlCoverageTempo'), /Transfer per film —/, 'an unmeasured byte count is an em dash');
  assert.match(rowText('#mlCoverageTempo'),
    /The completion records could not be read, so no tempo was measured\./,
    'an unread section is announced as unread, not as a period without completions');
  assert.match(rowText('#mlCoverageTempo'),
    /The fingerprint sizes could not be read — an absent cost is not a zero\./,
    'an unread transfer figure never reads as “no job recorded a size”');
  assert.match(rowText('#mlCoverageTempo'), /Estimated time left No estimate/);
  assert.match(rowText('#mlCoverageGaps'), /per-film processing ledger could not be read/);
  assert.match(rowText('#mlCoverageGaps'), /Relevance is not reported/, 'the refusal is stated even with no data');
  assert.equal(hosts.get('#mlCoverageNotice').hidden, false, 'a partial read is announced');
  assert.match(hosts.get('#mlCoverageNotice').textContent, /catalog figures could not be read/);
  assert.match(hosts.get('#mlCoverageFeedback').textContent, /8 section\(s\) could not be read/);
  assert.match(hosts.get('#mlCoverageFeedback').textContent, /No tempo was measured/);

  // An empty but readable catalog: a real zero prints as 0, a finished backlog is not "unknown".
  payload = emptyCatalogPayload();
  gets.length = 0;
  await AdminV2.loadMlCoverage({ force: true });
  assert.equal(gets.length, 1, 'a successful read is not repeated by the render pass');
  assert.equal(hosts.get('#mlCoverageError').hidden, true, 'a successful read clears the failure');
  assert.equal(hosts.get('#mlCoverageNotice').hidden, true, 'a complete read has nothing to announce');
  assert.equal(cardValue('#mlCoverageProgress', 'With a current fingerprint'), 'With a current fingerprint|0',
    'a measured zero prints as 0');
  assert.equal(cardValue('#mlCoverageProgress', 'Still without a result'), 'Still without a result|0');
  assert.match(cardText('#mlCoverageProgress', 'Still without a result'), /Every unique film has a stored result/);
  assert.equal(cardValue('#mlCoverageTempo', 'Estimated time left'), 'Estimated time left|None pending',
    'a counted-empty backlog is a real zero, not a missing estimate');
  assert.match(rowText('#mlCoverageTempo'), /Measured tempo —/, 'no completions means no published rate');
  assert.match(rowText('#mlCoverageTempo'), /No fingerprint job recorded a size \(0 unmeasured job\(s\) on 0 film\(s\)\)/,
    'an unmeasured job is counted as unmeasured, not as zero bytes');
  assert.match(rowText('#mlCoveragePersons'), /0 of 0 film\(s\) \(—\) · 0 had a run/,
    'detectability without any frames read stays unknown, not 0 %');

  // Two loads in a row must not re-count the catalog.
  gets.length = 0;
  await AdminV2.loadMlCoverage();
  assert.equal(gets.length, 0, 'a fresh read is reused instead of re-counting the catalog');

  // A populated catalog: units stay apart and the estimate names its own measurement period.
  payload = fullPayload();
  hosts.get('#mlStatsPeriod').value = '7d';
  gets.length = 0;
  hosts.get('#mlCoverageRefresh').click();
  for (let tick = 0; tick < 20; tick += 1) await new Promise(resolve => setImmediate(resolve));
  assert.match(gets[0], /period=7d/, 'the shared ML period control drives both reads');
  assert.ok(gets.every(url => url.startsWith('/admin/api/v2/ml/catalog-coverage')),
    'the panel reads its own endpoint and nothing else');
  assert.equal(gets.filter(url => url.includes('run-stats')).length, 0,
    'the coverage panel never re-queries the period statistics');

  assert.equal(cardValue('#mlCoverageProgress', 'Unique after deduplication'), 'Unique after deduplication|4');
  assert.match(cardText('#mlCoverageProgress', 'Unique after deduplication'), /1 hidden duplicate\(s\) removed/);
  assert.equal(cardValue('#mlCoverageProgress', 'Completed with a stored result'),
    'Completed with a stored result|1', 'a completion that stored nothing is not progress');
  assert.match(cardText('#mlCoverageProgress', 'Completed with a stored result'),
    /2 completed, 1 left nothing behind/);
  assert.equal(cardValue('#mlCoverageProgress', 'Ever queued'), 'Ever queued|3',
    'three job rows on two films are still two films');
  assert.match(cardText('#mlCoverageProgress', 'Ever queued'), /6 job row\(s\).*2 film\(s\) in scope never queued/s);

  assert.match(rowText('#mlCoverageDedup'), /Hidden duplicates/);
  assert.match(rowText('#mlCoverageDedup'), /1 film\(s\) sit behind a keeper, of which 1 also carry a current fingerprint \(20 % of the films in scope\)/);
  assert.match(rowText('#mlCoverageDedup'), /Identical material\s*1 live decision\(s\)\s*excluded/);
  assert.match(rowText('#mlCoverageDedup'), /Only similar\s*1 live decision\(s\)\s*kept in scope/,
    'a near fingerprint is not proof of identity and stays in the denominator');
  assert.match(rowText('#mlCoverageDedup'), /Only material the identity authority calls identical leaves the denominator/);

  assert.match(rowText('#mlCoveragePersons'), /Identities claimed/);
  assert.match(rowText('#mlCoveragePersons'), /3 distinct performer id\(s\)/);
  assert.match(rowText('#mlCoveragePersons'), /3 decision row\(s\)/, 'rows and films are named as rows and films');
  assert.match(rowText('#mlCoveragePersons'), /1 of 1 film\(s\) \(100 %\) · 1 had a run with frames but no usable face/);
  assert.match(rowText('#mlCoveragePersons'), /Detectability, not correctness/);
  assert.match(rowText('#mlCoveragePersons'), /never how often it was the right person/);

  assert.equal(cardValue('#mlCoverageCast', 'Cast completions'), 'Cast completions|1');
  assert.equal(cardValue('#mlCoverageCast', 'Shadow answers'), 'Shadow answers|2');
  assert.equal(cardValue('#mlCoverageCast', 'Proposals awaiting a person'), 'Proposals awaiting a person|2');
  assert.equal(cardValue('#mlCoverageCast', 'Proposals that reached the catalog'), 'Proposals that reached the catalog|1');
  assert.match(rowText('#mlCoverageCast'), /a proposal is a request, not a write/);
  assert.match(rowText('#mlCoverageRelevance'), /Catalog write\s*1 row\(s\) · 1 film\(s\) · 1 person\(s\)\s*wrote cast/);
  assert.match(rowText('#mlCoverageRelevance'), /Shadow answer\s*2 row\(s\).*wrote nothing/s);
  assert.match(rowText('#mlCoverageRelevance'), /Decision mode “auto”\s*2 row\(s\) · wrote 1 · shadow 0 · refused or other 1/);
  assert.match(rowText('#mlCoverageRelevance'), /Blocked\s*1 row\(s\).*no write/s);

  assert.equal(cardValue('#mlCoverageTempo', 'Measured tempo'), 'Measured tempo|0.04/h');
  assert.match(cardText('#mlCoverageTempo', 'Measured tempo'),
    /From 2 distinct film\(s\) — 3 job row\(s\) — mean gap 23 h 49 min/,
    'the tempo names the films it divided and the rows it collapsed, never a row count as tempo');
  assert.match(cardText('#mlCoverageTempo', 'Mean service time'),
    /2 distinct film\(s\) · up to 2 job row\(s\) each/, 'a retry is stated as rows, not as films');
  assert.match(cardText('#mlCoverageTempo', 'Mean service time'), /10\.0 min|10 min/);
  assert.match(cardText('#mlCoverageTempo', 'Transfer per film'),
    /1 MB\|3 measured job\(s\) over 2 film\(s\) · median 1 MB · 1 other-kind row\(s\) excluded/,
    'the byte figure is per film and says how many rows and other kinds stood behind it');
  assert.doesNotMatch(cardText('#mlCoverageTempo', 'Transfer per film'), /0 B/,
    'a job that recorded no size is never priced at zero bytes');
  assert.match(rowText('#mlCoverageTempo'), /Estimated time left 2 d 23 h · 3 d/);
  assert.match(rowText('#mlCoverageTempo'),
    /3 film\(s\) at 0\.04\/h — one worker at the film pace this period measured/);
  assert.match(hosts.get('#mlCoverageWindow').textContent, /Tempo measured over the last 7d/,
    'the estimate names the period it was measured over');
  assert.match(hosts.get('#mlCoverageWindow').textContent,
    /Films used for tempo: 2 \(from 3 closed job row\(s\)\)/,
    'the sample the estimate rests on is counted in films');
  assert.match(hosts.get('#mlCoverageWindow').textContent, /Read-only aggregate/);

  assert.match(rowText('#mlCoverageGaps'), /The per-film ledger has no face stage/);
  assert.match(rowText('#mlCoverageGaps'), /1 completed job\(s\) left no decision row/);
  assert.match(rowText('#mlCoverageGaps'), /Relevance is not reported/);
  assert.match(rowText('#mlCoverageGaps'), /labels: none/);
  assert.match(rowText('#mlCoverageGaps'), /0 per-film query/);
  assert.match(hosts.get('#mlCoverageNotes').textContent, /no accuracy figure is reported here/,
    'the refusal is explained where the prose lives');
  assert.match(hosts.get('#mlCoverageNotes').textContent, /No film, performer or frame identifier/);

  // The figures block never claims correctness.
  for (const word of [/accuracy/i, /precision/i, /\brecall\b/i, /false-match/i, /\bF1\b/]) {
    assert.doesNotMatch(painted(), word, `the panel must never state ${word} as a figure`);
  }
  assert.doesNotMatch(painted(), /telegram:|pc:|\/tmp\/frames\//, 'no identifier reaches the page');

  // The card tones follow the state, not the size of the number.
  assert.match(JSON.stringify(hosts.get('#mlCoverageProgress').children.map(node => node.dataset.tone)), /warning/,
    'a backlog and lost results are flagged, not decorated');

  // Static wiring: every element the module paints into exists in the template.
  const template = fs.readFileSync('resolver/templates/admin_v2.html', 'utf8');
  // Both styles of address are checked: $('#id') lookups and the selectors handed to paint().
  const referenced = [...source.matchAll(/'#([A-Za-z0-9_]+)'/g)].map(match => match[1]);
  assert.ok(referenced.length >= 15, 'the panel is expected to paint into its own elements');
  for (const id of new Set(referenced)) {
    assert.ok(template.includes(`id="${id}"`), `the template must own #${id}`);
  }

  const start = template.indexOf('id="mlCoverageView"');
  const end = template.indexOf('</section>', start);
  assert.ok(start > 0, 'the coverage panel is a section of its own');
  const block = template.slice(start, end);
  // The panes are siblings, so anything between them belongs to the ML pane.
  const paneStart = template.indexOf('id="mMlPane"');
  const nextPane = template.indexOf('id="mStatusPane"');
  assert.ok(paneStart > 0 && nextPane > paneStart, 'the ML pane and the status pane are siblings');
  assert.ok(paneStart < start && start < nextPane,
    'the coverage panel lives inside the Maintenance → ML pane, not in a screen of its own');
  assert.ok(start < template.indexOf('id="coverStatsView"'), 'it sits before the cover snapshot panel');
  assert.ok(!/id="usage|Usage|usageView/.test(block), 'the Usage view is neither restated nor re-read here');
  assert.ok(!/<button[^>]*nav-/.test(block), 'no duplicate left-menu entry was added for the panel');
  assert.ok(/aria-live="polite"/.test(block), 'the live regions announce their updates');
  assert.ok(!/mlCoverage[A-Za-z]*Form|<form/.test(block), 'the panel has no form to submit');

  assert.ok(template.includes('src="/admin/assets-v2/ml-catalog-coverage.js"'), 'the module is loaded');
  assert.ok(template.indexOf('assets-v2/ml-statistics.js') < template.indexOf('assets-v2/ml-catalog-coverage.js'),
    'the coverage module loads after the panel it shares filters with');
  assert.ok(template.indexOf('assets-v2/ml-catalog-coverage.js') < template.indexOf('assets-v2/admin-v2-main.js'),
    'the module must load before admin-v2-main.js freezes the AdminV2 namespace');
  assert.ok(!/postJson|putJson|deleteJson|fetch\(/.test(source), 'the panel has no write path at all');

  const core = fs.readFileSync('resolver/static/admin-v2/admin-v2-core.js', 'utf8');
  assert.ok(core.includes('window.AdminV2.loadMlCoverage?.()'), 'the router loads the panel on entry');
  assert.ok(core.includes("maintenanceTabChanged"), 'the tab change drives both ML reads');
  assert.ok(!/loadMlCoverage\?\.\(?.*(post|submit)/.test(core), 'the router only ever asks for a read');

  const css = fs.readFileSync('resolver/static/admin-v2/admin-v2.css', 'utf8');
  for (const selector of ['.metric-card', '.status-grid', '.ml-stats-columns', '.catalog-state', '.state-banner']) {
    assert.ok(css.includes(selector), `the panel reuses the existing ${selector} styling`);
  }
  assert.ok(/@media \(max-width: 900px\)[\s\S]*\.ml-stats-columns \{ grid-template-columns: 1fr; \}/.test(css),
    'the two column blocks stack on a phone');

  console.log('PASS: catalog coverage reads once, keeps units apart, and refuses to guess a rate or a verdict');
})();
