// Contract for the cover statistics panel (Maintenance → ML statistics).
// It is a read-only view of an offline snapshot: one GET, no parameters, a
// missing snapshot announced as a state instead of a table of zeroes, an
// unmeasured figure printed as an em dash, a candidate share never labelled as
// accuracy, films and unique covers counted apart, and the catalog's own write
// counts kept visibly separate from the snapshot's claims.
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
}

const HOSTS = [
  'coverStatsView', 'coverStatsTitle', 'coverStatsRefresh', 'coverStatsFeedback',
  'coverStatsError', 'coverStatsState', 'coverStatsWindow', 'coverStatsCoverage',
  'coverStatsDetections', 'coverStatsBands', 'coverStatsOutcomes', 'coverStatsReasons',
  'coverStatsScores', 'coverStatsConfirmations', 'coverStatsWrites', 'coverStatsWriteRows',
  'coverStatsNotes', 'coverStatsNotesDetails',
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

const source = fs.readFileSync('resolver/static/admin-v2/cover-statistics.js', 'utf8');
vm.runInNewContext(source, {
  window: { AdminV2 }, document, Object, Number, String, Boolean, Array, Date, Promise, Error,
  JSON, Math, Intl, URLSearchParams, encodeURIComponent, isNaN,
});

const cardText = (selector, label) => {
  const found = hosts.get(selector).children
    .filter(node => node.children.some(child => child.textContent === label))
    .map(node => node.children.map(child => child.textContent).join('|'))[0];
  return found || null;
};
const cardValue = (selector, label) => {
  const found = cardText(selector, label);
  return found ? `${found.split('|')[0]}|${found.split('|')[1]}` : null;
};

function snapshotBody(overrides = {}) {
  return {
    schema: 'adult-hub.cover-ml-snapshot/1',
    scan: 'sface-covers-2512',
    built_at: '2026-12-25T11:00:00+00:00',
    rows_digest_prefix: '0123456789abcdef',
    measurement: { measured_at: '2026-12-24T09:30:00+00:00', timestamp_source: 'file_mtime',
      detector_measured_at: '2026-12-20T08:00:00+00:00', detector_timestamp_source: 'artifact_field' },
    model: { detector_pin: 'ebafce4e3c11', recognizer_pin: '0ba9fbfa01b5', opencv: '5.1.0', pipeline: 'v1' },
    thresholds: { similarity: 0.65, margin: 0.05, minimum_support_frames: 2,
      minimum_frame_gap_seconds: 30, minimum_face_side_px: 40, ambiguity_ratio: 0.92,
      resolution_floor_px: 480, high_resolution_px: 960 },
    coverage: { films_scanned: 19788, cohort_films: 2483, cohort_unique_images: 2370,
      images_analysed: 2370, cohort_share_of_scanned: 0.1255, duplicate_cover_films: 113,
      max_films_sharing_one_cover: 4 },
    detections: { images_analysed: 2370, films_with_usable_face: 2370, images_with_usable_face: 2311,
      faces_usable_max: 1, detector_score_min: 0.5, detector_score_median: 0.91,
      candidate_detector_score_min: 0.71, candidate_detector_score_median: 0.93, model_calls: 2370,
      bytes_read: 812345678, wall_seconds: 1540.25, cpu_seconds: 1490,
      bands: { '480_959': 1900, ge_960: 583 },
      sources: { unknown: 2100, scene_poster: 300, generated_frame: 83, telegram_preview: null } },
    outcomes: { levels: { auto: 0, candidate: 301, no_result: 2182 },
      reasons: { 'candidate/single_moment_support': 301, 'candidate/margin_too_small': null,
        'no_result/below_threshold': 1900, 'no_result/lookalike_group': 282 },
      candidate_films: 301, candidate_unique_images: 284, candidate_rate: 0.1212,
      rejected_below_threshold: 1900, rejected_lookalike_group: 282, dropped_rows: 0,
      self_match_rejections: null, integrity_gates: { file_missing: 0, unsafe_path: 0 },
      unique_images: { total: 2370, candidate: 284, no_result: 2086, of_which_abstained: 260 },
      score_bands: { ge_085: 0, '080_085': 4, '075_080': 40, '070_075': 180, '060_070': 60 },
      candidate_images_by_band: { '480_959': 200, ge_960: 84 },
      candidate_images_by_source: { unknown: 250, scene_poster: 34 },
      candidate_images_single_moment: 284, candidate_images_ge_960_single_moment: 84,
      candidate_images_ge_075: 44, candidate_score_median: 0.72, candidate_score_max: 0.84,
      below_threshold_score_max: 0.6499, below_threshold_near_floor: 61, near_floor_margin: 0.05,
      abstained_score_max: null },
    confirmations: { images_with_support_at_least_two: 0, auto_level_rows: 0 },
    gallery: { ready_centroids: 2389, reference_shas_known: 9412, lookalike_exclusions: 36,
      embedding_dimensions: 128 },
    consistency: { one_row_per_film: true, unique_images_pass_once: true,
      no_auto_level_from_single_cover: true },
    declares: { individual_data_included: false, snapshot_is_publicable: false,
      writes_performed_by_the_scan: 0 },
    ...overrides,
  };
}

function freshPayload(snapshotOverrides = {}, catalogOverrides = {}) {
  return {
    ok: true,
    read_at: '2026-12-25T12:00:05+00:00',
    snapshot: { state: 'fresh', snapshot: snapshotBody(snapshotOverrides), dropped_fields: 0,
      measured_at: '2026-12-24T09:30:00+00:00', built_at: '2026-12-25T11:00:00+00:00',
      age_days: 0.04, max_age_days: 14 },
    catalog: { available: true, films_with_artwork: 21000, films_cover_ge_480px: 19800,
      films_cover_ge_960px: 9100, face_decision_rows: 42, face_decisions_at_auto_level: 6,
      face_decisions_with_two_moments: 38, face_decisions_since_measurement: 3,
      face_decision_newest_at: '2026-12-25T10:40:00+00:00', review_proposal_rows: 17,
      review_proposals_since_measurement: 2, cast_rows: 5300, cast_write_timestamps: false,
      unavailable_sections: [], read_only: true, statement_timeout_seconds: 5,
      since: 'the measurement', ...catalogOverrides },
    completeness: { read_only: true, snapshot_allowlisted: true, individual_fields_published: 0,
      catalog_unavailable: [] },
  };
}

function statePayload(state, overrides = {}) {
  const body = freshPayload();
  body.snapshot.state = state;
  body.snapshot.snapshot = null;
  body.snapshot.measured_at = null;
  body.snapshot.age_days = null;
  Object.assign(body.snapshot, overrides);
  body.catalog = { available: false, reason: 'database_unconfigured', unavailable_sections: [],
    since: 'an unknown moment' };
  body.completeness.catalog_unavailable = [];
  return body;
}

(async () => {
  assert.equal(typeof AdminV2.loadCoverStats, 'function', 'the panel hands its loader to the router');

  // A failed read is stated as a failed read and says nothing was written.
  failure = 'Admin is only available locally.';
  await AdminV2.loadCoverStats({ force: true });
  failure = null;
  assert.equal(hosts.get('#coverStatsError').hidden, false, 'a failed read must be visible');
  assert.match(hosts.get('#coverStatsError').textContent, /Admin is only available locally/);
  assert.match(hosts.get('#coverStatsError').textContent, /only reads/);
  assert.match(hosts.get('#coverStatsFeedback').textContent, /could not be read/);

  // No snapshot installed: the state is announced, and no figure is invented for it.
  const STATE_EXPECT = {
    missing: /No cover snapshot is installed\. These are not zeroes/,
    unreadable: /could not be read.*not a zero/s,
    incompatible: /not a cover snapshot this panel understands.*not the same as a zero/s,
  };
  for (const state of ['missing', 'unreadable', 'incompatible']) {
    payload = statePayload(state);
    gets.length = 0;
    await AdminV2.loadCoverStats({ force: true });
    assert.equal(gets.length, 1, 'one request per load');
    assert.equal(gets[0], '/admin/api/v2/ml/cover-stats');
    assert.equal(hosts.get('#coverStatsError').hidden, true, 'a successful read clears the failure');
    assert.equal(hosts.get('#coverStatsState').hidden, false, `${state} must be visible`);
    assert.match(hosts.get('#coverStatsState').textContent, STATE_EXPECT[state],
      `${state} has to say it is not a measurement of nothing`);
    assert.match(hosts.get('#coverStatsState').className, /state-banner state-(warning|error)/,
      `${state} is a failed read, not an old measurement`);
    assert.match(hosts.get('#coverStatsCoverage').textContent, /No snapshot figures to show/);
    assert.match(hosts.get('#coverStatsDetections').textContent, /No snapshot figures to show/);
    assert.match(hosts.get('#coverStatsOutcomes').textContent, /No snapshot figures to show/);
    assert.match(hosts.get('#coverStatsConfirmations').textContent, /No snapshot figures to show/);
    assert.match(hosts.get('#coverStatsWrites').textContent, /Actual catalog writes/,
      'the catalog block is still shown on its own');
    assert.equal(cardValue('#coverStatsWrites', 'Actual catalog writes'), 'Actual catalog writes|—');
    assert.match(hosts.get('#coverStatsWriteRows').textContent, /nothing is declared about writes/,
      `${state} must not hand the panel a no-writes assurance it never read`);
    assert.doesNotMatch(hosts.get('#coverStatsWriteRows').textContent, /shadow only/,
      'a snapshot that was not read cannot be labelled shadow only');
    assert.match(hosts.get('#coverStatsNotes').textContent, /ran no catalog read/,
      'the notes may not describe a catalog read that did not happen');
    assert.match(hosts.get('#coverStatsFeedback').textContent, new RegExp(`Snapshot ${state}`));
  }

  // A stale snapshot keeps its numbers but says when they were measured.
  payload = statePayload('stale', { age_days: 40.5, max_age_days: 14 });
  payload.snapshot.snapshot = snapshotBody();
  payload.snapshot.measured_at = '2026-11-15T09:30:00+00:00';
  await AdminV2.loadCoverStats({ force: true });
  assert.match(hosts.get('#coverStatsState').textContent, /older than this panel accepts/);
  assert.equal(hosts.get('#coverStatsState').className, 'state-banner state-stale',
    'a stale snapshot is still a measurement, only an old one');
  assert.match(hosts.get('#coverStatsState').textContent, /40\.5 days old/);
  assert.match(hosts.get('#coverStatsWindow').textContent, /Measured 11\/15\/2026/);

  // A real snapshot: films and unique covers are two different units.
  payload = freshPayload();
  await AdminV2.loadCoverStats({ force: true });
  assert.equal(hosts.get('#coverStatsState').hidden, true, 'a fresh snapshot needs no warning');
  assert.match(hosts.get('#coverStatsWindow').textContent, /file date/);
  assert.match(hosts.get('#coverStatsWindow').textContent, /ebafce4e3c11/);
  assert.match(cardValue('#coverStatsCoverage', 'Films in the cohort'), /2,483/);
  assert.match(cardValue('#coverStatsCoverage', 'Unique covers'), /2,370/);
  assert.match(cardText('#coverStatsCoverage', 'Unique covers'), /113 film\(s\) share cover bytes/);
  assert.match(cardText('#coverStatsCoverage', 'Films with a cover ≥480 px today'), /19,800/);
  assert.match(cardValue('#coverStatsDetections', 'Work spent'), /1,540 s/);
  assert.match(cardText('#coverStatsDetections', 'Work spent'), /775 MB read · no video was played/);
  assert.match(cardValue('#coverStatsOutcomes', 'Candidates (films)'), /301/);
  assert.match(cardValue('#coverStatsOutcomes', 'Candidates (covers)'), /284/);
  assert.notEqual(cardValue('#coverStatsOutcomes', 'Candidates (films)'),
    cardValue('#coverStatsOutcomes', 'Candidates (covers)'),
    'one cover can serve several films, so the two counts must differ');
  assert.match(cardText('#coverStatsOutcomes', 'Share that cleared the threshold'),
    /Not an accuracy rate/, 'the share must say it is not accuracy where it is printed');
  assert.match(cardValue('#coverStatsOutcomes', 'Share that cleared the threshold'), /12\.1 %/);
  assert.match(hosts.get('#coverStatsReasons').textContent, /not accuracy/);
  assert.match(hosts.get('#coverStatsReasons').textContent, /No result, look-alike group/);
  assert.match(hosts.get('#coverStatsReasons').textContent, /282 film\(s\)/);
  // The near-threshold band is quoted from the artifact, never from a constant here.
  assert.match(hosts.get('#coverStatsScores').textContent,
    /61 cover\(s\) scored within 0\.05 of the similarity threshold without reaching it; none was pulled over it/);
  assert.equal(cardValue('#coverStatsConfirmations', 'Confirmed by video moments'),
    'Confirmed by video moments|0', 'a measured zero prints as 0');
  assert.match(cardText('#coverStatsConfirmations', 'Confirmed by video moments'),
    /video pipeline, not of the covers/);
  assert.match(cardText('#coverStatsWrites', 'Rows added since the measurement'),
    /bound, not an attribution/);
  assert.match(cardValue('#coverStatsWrites', 'Cast rows in the catalog'), /5,300/);
  assert.match(hosts.get('#coverStatsWriteRows').textContent, /shadow only/);
  assert.match(hosts.get('#coverStatsNotes').textContent, /read-only transaction/);
  assert.match(hosts.get('#coverStatsNotes').textContent, /em dash/);
  assert.match(hosts.get('#coverStatsNotes').textContent, /capped at 5 seconds per statement/);
  assert.equal(gets.filter(url => !url.startsWith('/admin/api/v2/ml/cover-stats')).length, 0,
    'the panel reads one endpoint and nothing else');

  // Null versus zero: an unmeasured figure never prints as 0.
  payload = freshPayload({ outcomes: { ...snapshotBody().outcomes, abstained_score_max: null,
    self_match_rejections: null, below_threshold_score_max: null,
    below_threshold_near_floor: null, near_floor_margin: null } },
  { cast_write_timestamps: false });
  await AdminV2.loadCoverStats({ force: true });
  assert.match(hosts.get('#coverStatsScores').textContent,
    /Highest abstained similarity .*—/, 'an unmeasured maximum stays unknown');
  assert.match(hosts.get('#coverStatsScores').textContent,
    /no near-threshold band was measured/,
    'a scan that declared no threshold cannot be described as having a near-threshold band');
  assert.match(hosts.get('#coverStatsScores').textContent,
    /Highest below-threshold similarity .*—.* —/s, 'both unmeasured figures print as em dashes');
  assert.match(hosts.get('#coverStatsOutcomes').textContent, /is not recorded as a count/);
  assert.match(hosts.get('#coverStatsWrites').textContent, /unknown, not zero/,
    'a cast table without timestamps must not read as zero writes');
  assert.match(hosts.get('#coverStatsBands').textContent, /Declared Telegram preview/);
  assert.match(hosts.get('#coverStatsBands').textContent, /— film\(s\)/,
    'a source the file never listed is unknown, not zero');

  // A catalog whose sections partly failed still shows the snapshot, and every live
  // figure that did not arrive reads as unknown instead of the number next to it.
  payload = freshPayload({}, { unavailable_sections: ['covers', 'decisions'] });
  payload.completeness.catalog_unavailable = ['covers', 'decisions'];
  for (const key of ['films_with_artwork', 'films_cover_ge_480px', 'films_cover_ge_960px',
    'face_decision_rows', 'face_decisions_at_auto_level', 'face_decisions_with_two_moments',
    'face_decisions_since_measurement', 'face_decision_newest_at', 'review_proposal_rows',
    'review_proposals_since_measurement', 'cast_rows']) delete payload.catalog[key];
  await AdminV2.loadCoverStats({ force: true });
  assert.match(cardValue('#coverStatsCoverage', 'Films with a cover ≥480 px today'), /—/);
  assert.match(cardText('#coverStatsCoverage', 'Films with a cover ≥480 px today'),
    /live cover counts could not be read/);
  assert.match(cardText('#coverStatsCoverage', 'Films with a cover ≥960 px today'),
    /did not answer for this figure/,
    'a caption may not describe a figure that never arrived');
  assert.match(cardText('#coverStatsConfirmations', 'Decisions with two moments today'),
    /decision counts could not be read/);
  assert.match(hosts.get('#coverStatsFeedback').textContent, /2 catalog figure\(s\) could not be read/);

  // A catalog that never answered is its own state, and no live figure is implied.
  payload = freshPayload({}, { available: false, reason: 'catalog_unreadable',
    unavailable_sections: ['covers'], since: 'the catalog' });
  for (const key of ['films_with_artwork', 'films_cover_ge_480px', 'cast_rows']) {
    delete payload.catalog[key];
  }
  await AdminV2.loadCoverStats({ force: true });
  assert.equal(cardValue('#coverStatsWrites', 'Actual catalog writes'), 'Actual catalog writes|—',
    'a catalog that never answered gets one honest card instead of empty figures');
  assert.match(hosts.get('#coverStatsWriteRows').textContent, /no proposal count is claimed/,
    'a catalog that cannot be read is not allowed to imply a proposal count');
  assert.match(hosts.get('#coverStatsWriteRows').textContent, /0 write\(s\) performed by the scan/,
    'the snapshot’s own declaration survives a catalog failure, because it is the snapshot’s');
  assert.match(cardText('#coverStatsCoverage', 'Films with a cover ≥480 px today'),
    /catalog could not be read/);

  // Fields the reader refused are reported as refused, not as zeroes.
  payload = freshPayload();
  payload.snapshot.dropped_fields = 3;
  await AdminV2.loadCoverStats({ force: true });
  assert.match(hosts.get('#coverStatsWriteRows').textContent, /ignored/);
  assert.match(hosts.get('#coverStatsWriteRows').textContent, /3 field name\(s\)/);

  // A response the reader did not finish is an error, not an empty panel.
  payload = { ok: true, read_at: '2026-12-25T12:00:05+00:00' };
  await AdminV2.loadCoverStats({ force: true });
  assert.equal(hosts.get('#coverStatsError').hidden, false);
  assert.match(hosts.get('#coverStatsError').textContent, /incomplete/);

  // The router may call the loader repeatedly; a fresh read is not re-issued, while a
  // failed read is retried, because the operator may have installed the snapshot since.
  payload = freshPayload();
  await AdminV2.loadCoverStats({ force: true });
  gets.length = 0;
  await AdminV2.loadCoverStats();
  await AdminV2.loadCoverStats();
  assert.equal(gets.length, 0, 'a repeated tab entry reuses the last read');
  payload = { ok: true, read_at: '2026-12-25T12:00:05+00:00' };
  await AdminV2.loadCoverStats({ force: true });
  gets.length = 0;
  await AdminV2.loadCoverStats();
  assert.equal(gets.length, 1, 'an incomplete read is tried again on the next tab entry');
  gets.length = 0;
  hosts.get('#coverStatsRefresh').click();
  for (let tick = 0; tick < 20; tick += 1) await new Promise(resolve => setImmediate(resolve));
  assert.equal(gets.length, 1, 'the refresh button forces one new read');

  // Nothing the panel renders may name a film, a performer or a file.
  payload = freshPayload({ note: 'telegram:-1001618765010:1374 /home/operator/x.jpg',
    video_id: 'telegram:-1:1:1' });
  await AdminV2.loadCoverStats({ force: true });
  const rendered = HOSTS.map(id => hosts.get(`#${id}`).textContent).join(' ');
  assert.doesNotMatch(rendered, /telegram:/, 'an identifier must never be rendered');
  assert.doesNotMatch(rendered, /\/home\//, 'a path must never be rendered');
  assert.doesNotMatch(rendered, /stashdb:/);
  assert.doesNotMatch(rendered, /undefined|NaN|\[object Object\]/,
    'a missing field must print as an em dash instead of a placeholder');

  // Static wiring: every element the module paints into exists in the template.
  const template = fs.readFileSync('resolver/templates/admin_v2.html', 'utf8');
  const referenced = [...source.matchAll(/'#([A-Za-z0-9_]+)'/g)]
    .map(match => match[1]).filter(id => id.startsWith('coverStats'));
  assert.ok(referenced.length >= 12, 'the panel is expected to paint into its own elements');
  for (const id of new Set(referenced)) {
    assert.ok(template.includes(`id="${id}"`), `the template must own #${id}`);
  }
  for (const id of HOSTS) assert.ok(template.includes(`id="${id}"`), `#${id} must exist`);
  assert.ok(template.includes('aria-labelledby="coverStatsTitle"'), 'the panel names its heading');
  assert.ok(template.includes('role="status"'), 'the read is announced politely');
  assert.ok(template.includes('role="alert"'), 'a failure is announced as a failure');
  assert.ok(template.includes('src="/admin/assets-v2/cover-statistics.js"'), 'the module is loaded');
  assert.ok(template.indexOf('assets-v2/cover-statistics.js')
    < template.indexOf('assets-v2/admin-v2-main.js'),
  'the module must load before admin-v2-main.js freezes the AdminV2 namespace');
  assert.ok(template.includes('id="mMlPane" hidden role="tabpanel"'),
    'the panel lives inside the bookmarkable ML tab');
  assert.ok(!/postJson|putJson|deleteJson|fetch\(/.test(source),
    'the panel has no write path at all');
  assert.ok(!/cover-stats|coverStats/.test(fs.readFileSync('resolver/static/admin-v2/ml-statistics.js', 'utf8')),
    'the run statistics panel stays independent of the cover read');

  const core = fs.readFileSync('resolver/static/admin-v2/admin-v2-core.js', 'utf8');
  assert.ok(core.includes('window.AdminV2.loadCoverStats?.()'), 'the router loads the panel on entry');
  assert.match(core, /state\.maintenanceTab === 'ml'[\s\S]{0,200}loadMlStats\?\.\(\)[\s\S]{0,200}loadCoverStats\?\.\(\)/,
    'both panels load when the ML tab becomes visible');

  const css = fs.readFileSync('resolver/static/admin-v2/admin-v2.css', 'utf8');
  assert.ok(css.includes('.cover-stats-panel { margin-top: 24px; }'),
    'the second panel in the tab needs its own separation');

  console.log('PASS: cover panel reads once, separates snapshot from catalog, and never'
    + ' turns an absent measurement into a zero');
})();
