/* Read-only cover-analysis statistics (Maintenance → ML statistics).

The panel reads one endpoint and never sends anything. Two sources are kept
visibly apart: an offline snapshot built from the private scan artifacts, and a
live count of what the catalog holds today. Four display rules keep it honest —

* a missing, unreadable, incompatible or stale snapshot is announced as that
  state and is never rendered as a table of zeroes;
* an unmeasured figure prints as “—”, a measured zero prints as 0;
* the candidate share is a share of matches that cleared a threshold, never an
  accuracy rate, and the caption says so where the number appears;
* films and unique covers are two different units, so both are printed. */
(() => {
  'use strict';
  const AV = window.AdminV2 || {};
  const $ = selector => document.querySelector(selector);
  const ENDPOINT = `${AV.V2_API || '/admin/api/v2'}/ml/cover-stats`;
  const LEVEL_TITLES = { auto: 'Auto', candidate: 'Candidate', no_result: 'No result' };
  const REASON_TITLES = {
    'candidate/single_moment_support': 'Candidate, one moment only',
    'candidate/margin_too_small': 'Candidate, margin too small',
    'no_result/below_threshold': 'No result, below the similarity threshold',
    'no_result/lookalike_group': 'No result, look-alike group',
  };
  const BAND_TITLES = { '480_959': '480–959 px', ge_960: '≥960 px' };
  const PROVENANCE = {
    artifact_field: 'from the artifact',
    file_mtime: 'from the file date: the artifact recorded no time of its own',
    unknown: 'no measurement date was recorded',
  };
  const SOURCE_TITLES = {
    unknown: 'Declared unknown', scene_poster: 'Declared scene poster',
    generated_frame: 'Declared generated frame', telegram_preview: 'Declared Telegram preview',
  };
  const STATE_COPY = {
    fresh: '',
    stale: 'The snapshot is older than this panel accepts. Every figure below is from '
      + 'the measurement date shown, not from today.',
    missing: 'No cover snapshot is installed. These are not zeroes: nothing was measured '
      + 'here, so no coverage, candidate or rejection count can be shown.',
    unreadable: 'A cover snapshot exists but could not be read, so no figure from it is '
      + 'shown. This is not a zero and not a measurement.',
    incompatible: 'The installed snapshot is not a cover snapshot this panel understands. '
      + 'No figure from it is shown, which is not the same as a zero.',
  };
  // A stale snapshot still has figures to read; an unreadable one has nothing, so the
  // banner colour follows how much of the read failed.
  const STATE_TONE = { stale: 'state-stale', missing: 'state-warning',
    incompatible: 'state-error', unreadable: 'state-error' };
  const FRESHNESS_SECONDS = 300;
  let requestSeq = 0;
  let loadedAt = 0;

  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  };
  const known = value => typeof value === 'number' && Number.isFinite(value);
  const count = value => (known(value) ? value.toLocaleString('en-US') : '—');
  const decimal = (value, places = 1) => (known(value)
    ? value.toLocaleString('en-US', { maximumFractionDigits: places }) : '—');
  const percent = value => (known(value) ? `${decimal(value * 100, 1)} %` : '—');
  const score = value => (known(value) ? decimal(value, 4) : '—');
  const stamp = value => {
    const parsed = value ? new Date(value) : null;
    return parsed && !Number.isNaN(parsed.getTime()) ? parsed.toLocaleString('en-US') : '—';
  };
  const bytes = value => {
    if (!known(value)) return '—';
    const steps = [['GB', 1024 ** 3], ['MB', 1024 ** 2], ['KB', 1024]];
    for (const [unit, size] of steps) {
      if (value >= size) return `${decimal(value / size, value / size >= 10 ? 0 : 1)} ${unit}`;
    }
    return `${count(value)} B`;
  };
  const duration = value => (known(value) ? `${decimal(value, value < 10 ? 1 : 0)} s` : '—');
  const card = (label, value, caption, tone) => {
    const node = el('article', 'metric-card');
    if (tone) node.dataset.tone = tone;
    node.append(el('span', '', label), el('strong', 'metric-value', value));
    if (caption) node.append(el('span', 'metric-caption', caption));
    return node;
  };
  const row = (title, detail, pill, tone = 'neutral') => {
    const node = el('div', 'operation-history-row');
    const copy = el('div');
    copy.append(el('strong', '', title));
    if (detail) copy.append(el('p', '', detail));
    node.append(copy);
    if (pill) node.append(el('span', `status-pill pill-${tone}`, pill));
    return node;
  };
  const paint = (selector, nodes) => {
    const host = $(selector);
    if (host) host.replaceChildren(...nodes);
  };
  const stateLine = text => el('p', 'catalog-state', text);
  const label = (map, key) => map[key] || String(key).replaceAll('_', ' ');

  function renderState(payload) {
    const snapshot = payload.snapshot || {};
    const host = $('#coverStatsState');
    if (!host) return;
    const state = snapshot.state || 'unreadable';
    const copy = state === 'fresh' ? '' : (STATE_COPY[state] || STATE_COPY.unreadable);
    if (!copy) { host.hidden = true; host.replaceChildren(); return; }
    host.hidden = false;
    host.className = `state-banner ${STATE_TONE[state] || STATE_TONE.unreadable}`;
    host.replaceChildren(
      el('p', '', copy),
      ...(state === 'stale' && snapshot.age_days !== null && snapshot.age_days !== undefined
        ? [el('p', 'panel-footnote', `${decimal(snapshot.age_days, 1)} days old; this panel accepts `
          + `${count(snapshot.max_age_days)} days.`)] : []));
  }

  function renderWindow(payload) {
    const host = $('#coverStatsWindow');
    if (!host) return;
    const snapshot = payload.snapshot || {};
    const data = snapshot.snapshot || {};
    const model = data.model || {};
    const parts = [
      `Measured ${stamp(snapshot.measured_at)} (${PROVENANCE[data.measurement?.timestamp_source]
        || 'the date carries no recorded provenance'})`,
      `Detector scan ${stamp(data.measurement?.detector_measured_at)}`,
      `YuNet ${model.detector_pin || '—'} · SFace ${model.recognizer_pin || '—'} · OpenCV ${model.opencv || '—'}`,
      `Snapshot built ${stamp(snapshot.built_at)}`,
      `Read at ${stamp(payload.read_at)}`,
      'Read-only aggregate',
    ];
    host.textContent = parts.join(' · ');
  }

  function renderCoverage(payload) {
    const data = payload.snapshot?.snapshot;
    if (!data) {
      paint('#coverStatsCoverage', [stateLine('No snapshot figures to show.')]);
      return;
    }
    const coverage = data.coverage || {};
    const catalog = payload.catalog || {};
    paint('#coverStatsCoverage', [
      card('Films in the cohort', count(coverage.cohort_films),
        `${percent(coverage.cohort_share_of_scanned)} of ${count(coverage.films_scanned)} scanned films`),
      card('Unique covers', count(coverage.cohort_unique_images),
        `${count(coverage.duplicate_cover_films)} film(s) share cover bytes with another film · `
        + `up to ${count(coverage.max_films_sharing_one_cover)} films on one image`,
        coverage.cohort_unique_images === coverage.cohort_films ? 'ok' : 'warning'),
      card('Covers analysed once', count(coverage.images_analysed),
        `Model calls ${count(data.detections?.model_calls)} — one per image, never a repeat`),
      // A catalog that answered for one section and failed another is "available", so
      // each live figure is judged on whether that figure arrived.
      card('Films with a cover ≥480 px today', count(catalog.films_cover_ge_480px),
        known(catalog.films_with_artwork)
          ? `${count(catalog.films_with_artwork)} films carry artwork in the catalog now`
          : (catalog.available ? 'The live cover counts could not be read, so today’s base is unknown'
            : 'The catalog could not be read, so today’s base is unknown'),
        known(catalog.films_with_artwork) ? null : 'unknown'),
      card('Films with a cover ≥960 px today', count(catalog.films_cover_ge_960px),
        known(catalog.films_cover_ge_960px) ? 'The live base, not the scanned cohort'
          : 'The catalog did not answer for this figure',
        known(catalog.films_cover_ge_960px) ? null : 'unknown'),
    ]);
  }

  function renderDetections(payload) {
    const data = payload.snapshot?.snapshot;
    if (!data) { paint('#coverStatsDetections', [stateLine('No snapshot figures to show.')]); return; }
    const detections = data.detections || {};
    const bands = detections.bands || {};
    const sources = detections.sources || {};
    const nodes = [
      card('Usable faces found', count(detections.images_with_usable_face),
        `Of ${count(detections.images_analysed)} unique covers · ${count(detections.films_with_usable_face)} film rows`),
      card('Faces per cover, maximum', count(detections.faces_usable_max),
        detections.faces_usable_max === 1 ? 'One face per cover, so no ambiguity was folded in'
          : 'Several faces passed the gates on at least one cover',
        detections.faces_usable_max === 1 ? 'ok' : 'warning'),
      card('Detector certainty', `${score(detections.candidate_detector_score_min)}–${score(detections.candidate_detector_score_median)}`,
        'Lowest and median YuNet score among candidate covers'),
      card('Work spent', duration(detections.wall_seconds),
        `${duration(detections.cpu_seconds)} CPU · ${bytes(detections.bytes_read)} read · no video was played`),
    ];
    paint('#coverStatsDetections', nodes);

    const breakdown = [];
    for (const [band, value] of Object.entries(bands)) {
      breakdown.push(row(label(BAND_TITLES, band), `${count(value)} film(s) in the cohort`));
    }
    for (const [source, value] of Object.entries(sources)) {
      breakdown.push(row(label(SOURCE_TITLES, source),
        `${count(value)} film(s) · the label is what the catalog declares, not a finding`));
    }
    paint('#coverStatsBands', breakdown.length
      ? breakdown : [stateLine('No size or source breakdown was recorded.')]);
  }

  function renderOutcomes(payload) {
    const data = payload.snapshot?.snapshot;
    if (!data) {
      paint('#coverStatsOutcomes', [stateLine('No snapshot figures to show.')]);
      paint('#coverStatsReasons', [stateLine('No snapshot figures to show.')]);
      paint('#coverStatsScores', [stateLine('No snapshot figures to show.')]);
      return;
    }
    const outcomes = data.outcomes || {};
    const levels = outcomes.levels || {};
    const images = outcomes.unique_images || {};
    const thresholds = data.thresholds || {};
    paint('#coverStatsOutcomes', [
      card('Candidates (films)', count(outcomes.candidate_films),
        `${count(images.candidate)} unique covers carry them`),
      card('Candidates (covers)', count(outcomes.candidate_unique_images),
        'Independent evidence: one cover is one moment, so shared bytes count once'),
      card('Share that cleared the threshold', percent(outcomes.candidate_rate),
        `At similarity ≥ ${score(thresholds.similarity)} and margin ≥ ${score(thresholds.margin)}. `
        + 'Not an accuracy rate: nothing here was compared with a human decision.', 'warning'),
      card('Rejections (films)', count(outcomes.rejected_below_threshold),
        `Below the threshold · ${count(outcomes.rejected_lookalike_group)} abstained for look-alike groups`),
      card('Dropped before scoring', count(outcomes.dropped_rows),
        `Integrity gates ${count(sumOf(outcomes.integrity_gates))} rejected · self-match `
        + (outcomes.self_match_rejections === null || outcomes.self_match_rejections === undefined
          ? 'is not recorded as a count in the artifact'
          : `${count(outcomes.self_match_rejections)} rejected`)),
    ]);

    const reasonNodes = [];
    for (const [reason, value] of Object.entries(outcomes.reasons || {})) {
      reasonNodes.push(row(label(REASON_TITLES, reason),
        value === null || value === undefined ? 'not recorded by the scan' : `${count(value)} film(s)`));
    }
    if (reasonNodes.length) {
      reasonNodes.unshift(el('p', 'panel-footnote',
        'A candidate means the face on this one cover resembles this performer’s references above the '
        + 'threshold. It does not mean the performer is in the film, and the share is not accuracy.'));
    }
    paint('#coverStatsReasons', reasonNodes.length ? reasonNodes : [stateLine('No reasons were recorded.')]);

    const scoreNodes = [];
    for (const [band, value] of Object.entries(outcomes.score_bands || {})) {
      scoreNodes.push(row(band.replaceAll('_', '–'), `${count(value)} cover(s)`));
    }
    scoreNodes.push(row('Highest candidate similarity', score(outcomes.candidate_score_max),
      `Median ${score(outcomes.candidate_score_median)}`));
    // The band width comes from the artifact: the panel never claims a distance the
    // scan did not measure against.
    const belowNote = known(outcomes.near_floor_margin)
      ? `${count(outcomes.below_threshold_near_floor)} cover(s) scored within `
        + `${decimal(outcomes.near_floor_margin, 2)} of the similarity threshold without reaching it; `
        + 'none was pulled over it'
      : 'The scan recorded no similarity threshold, so no near-threshold band was measured';
    scoreNodes.push(row('Highest below-threshold similarity',
      score(outcomes.below_threshold_score_max), belowNote));
    scoreNodes.push(row('Highest abstained similarity', score(outcomes.abstained_score_max),
      'Look-alike groups stop the decision, not the score'));
    paint('#coverStatsScores', scoreNodes);
  }

  function renderConfirmations(payload) {
    const data = payload.snapshot?.snapshot;
    const confirmations = data?.confirmations || {};
    const gallery = data?.gallery || {};
    paint('#coverStatsConfirmations', data ? [
      card('Confirmed by video moments', count(confirmations.images_with_support_at_least_two),
        'Covers backed by two or more separate moments from the film itself. One cover can never '
        + 'produce that, so this stays a measurement of the video pipeline, not of the covers.',
        confirmations.images_with_support_at_least_two ? 'busy' : 'neutral'),
      card('Auto level in the scan', count(confirmations.auto_level_rows),
        `Support ≥ ${count(data.thresholds?.minimum_support_frames)} and one winner are required`,
        confirmations.auto_level_rows ? 'warning' : 'ok'),
      card('Decisions with two moments today', count(payload.catalog?.face_decisions_with_two_moments),
        known(payload.catalog?.face_decisions_with_two_moments)
          ? 'Counted from the catalog now, not from the snapshot'
          : (payload.catalog?.available ? 'The decision counts could not be read'
            : 'The catalog could not be read'),
        known(payload.catalog?.face_decisions_with_two_moments) ? null : 'unknown'),
      card('Reference galleries', count(gallery.ready_centroids),
        `${count(gallery.reference_shas_known)} reference image(s) · ${count(gallery.lookalike_exclusions)} `
        + `look-alike exclusion(s) · ${count(gallery.embedding_dimensions)}-dim vectors`),
    ] : [stateLine('No snapshot figures to show.')]);
  }

  function renderWrites(payload) {
    const catalog = payload.catalog || {};
    const block = payload.snapshot || {};
    const data = block.snapshot || {};
    const knownSince = block.measured_at !== null && block.measured_at !== undefined;
    paint('#coverStatsWrites', catalog.available ? [
      card('Face decision rows', count(catalog.face_decision_rows),
        catalog.face_decision_newest_at ? `Newest recorded ${stamp(catalog.face_decision_newest_at)}`
          : 'No decision row is recorded yet'),
      card('Decisions at auto level', count(catalog.face_decisions_at_auto_level),
        'The catalog’s own count, from any analysis, not only covers'),
      card(`Rows added since ${knownSince ? 'the measurement' : 'an unknown moment'}`,
        knownSince ? count(catalog.face_decisions_since_measurement) : '—',
        knownSince ? `Plus ${count(catalog.review_proposals_since_measurement)} review proposal row(s). `
          + 'The catalog does not record which analysis produced a row, so this is a bound, not an attribution.'
          : 'Without a measurement date no bound can be computed, which is not the same as zero.',
        'warning'),
      card('Cast rows in the catalog', count(catalog.cast_rows),
        catalog.cast_write_timestamps === false
          ? 'The cast table records no timestamp, so writes since the measurement cannot be counted — '
            + 'unknown, not zero'
          : 'Timestamped cast history is available'),
    ] : [
      card('Actual catalog writes', '—',
        catalog.reason === 'database_unconfigured' ? 'This resolver has no database configured.'
          : 'The catalog could not be read, so nothing about writes is known.', 'unknown'),
    ]);

    const declared = data.declares;
    const stated = value => (typeof value === 'boolean' ? (value ? 'yes' : 'no') : 'not stated');
    const rowsOut = [
      declared ? row('What the snapshot itself declares',
        `${count(declared.writes_performed_by_the_scan)} write(s) performed by the scan · `
        + `individual data included: ${stated(declared.individual_data_included)} · `
        + `publicable: ${stated(declared.snapshot_is_publicable)}`,
        declared.writes_performed_by_the_scan === 0 ? 'shadow only' : 'check',
        declared.writes_performed_by_the_scan === 0 ? 'ok' : 'danger')
        // With no snapshot installed there is no declaration to quote, and inventing a
        // "shadow only" assurance would be the panel's own claim rather than a reading.
        : row('What the snapshot itself declares',
          'No snapshot is installed, so nothing is declared about writes', 'unknown', 'unknown'),
      catalog.available
        ? row('Review proposals in the catalog', count(catalog.review_proposal_rows),
          'A proposal is a request for a human decision, not a change to the catalog')
        : row('Review proposals in the catalog', '—',
          'The catalog could not be read, so no proposal count is claimed'),
    ];
    if (block.dropped_fields) {
      rowsOut.push(row('Fields this panel ignored', `${count(block.dropped_fields)} field name(s) `
        + 'were not on the allowlist and are not shown', 'allowlist', 'warning'));
    }
    paint('#coverStatsWriteRows', rowsOut);
  }

  function sumOf(map) {
    return Object.values(map || {}).reduce((total, value) => total + (known(value) ? value : 0), 0);
  }

  function renderNotes(payload) {
    const snapshot = payload.snapshot || {};
    const data = snapshot.snapshot || {};
    const consistency = data.consistency || {};
    const checks = Object.entries(consistency).map(([name, holds]) => row(
      name.replaceAll('_', ' '), holds ? 'asserted by the scan and re-checked by the generator'
        : 'the scan did not confirm this', holds ? 'ok' : 'check', holds ? 'ok' : 'danger'));
    const notes = [
      el('p', '', `Snapshot state: ${snapshot.state || 'unreadable'}. `
        + (snapshot.state === 'fresh' ? 'It is within the accepted age.' : '')),
      el('p', '', 'The snapshot is built offline from private scan artifacts and is not part of a '
        + 'release. Only counts, ratios, flags and dates on a fixed allowlist reach this panel; any '
        + 'other field name is ignored, and film, cover and performer identifiers are never read.'),
      el('p', '', 'Films and unique covers are different units. '
        + `${count(data.coverage?.cohort_films)} film rows rest on ${count(data.coverage?.cohort_unique_images)} images, `
        + 'so a candidate count per film overstates independent evidence.'),
      el('p', '', 'A candidate is a threshold result on one frame, not an identity, not a cast decision, '
        + 'and not an accuracy rate. A missing figure prints as an em dash; only a measured zero prints as 0.'),
      // The sentence describes the read that happened, including whether it happened at all.
      el('p', '', 'Catalog counts come from aggregate queries inside a read-only transaction '
        + 'confirmed by the server, then rolled back'
        + (known(payload.catalog?.statement_timeout_seconds)
          ? `, capped at ${count(payload.catalog.statement_timeout_seconds)} seconds per statement.`
          : '. This resolver ran no catalog read, so no catalog figure or limit is reported here.')),
      ...(checks.length ? [el('h4', '', 'Scan self-checks'), ...checks] : []),
    ];
    paint('#coverStatsNotes', notes);
  }

  function render(payload) {
    renderState(payload);
    renderWindow(payload);
    renderCoverage(payload);
    renderDetections(payload);
    renderOutcomes(payload);
    renderConfirmations(payload);
    renderWrites(payload);
    renderNotes(payload);
  }

  async function load({ force = false } = {}) {
    if (!$('#coverStatsView')) return;
    if (!force && loadedAt && Date.now() - loadedAt < FRESHNESS_SECONDS * 1000) return;
    const seq = ++requestSeq;
    const feedback = $('#coverStatsFeedback');
    const errorHost = $('#coverStatsError');
    if (errorHost) { errorHost.hidden = true; errorHost.replaceChildren(); }
    if (feedback) feedback.textContent = 'Reading the cover snapshot and the catalog counts…';
    try {
      const payload = await AV.getJson(ENDPOINT);
      if (seq !== requestSeq) return;
      if (!payload || payload.ok !== true || !payload.snapshot) {
        throw new Error('The cover statistics response was incomplete.');
      }
      loadedAt = Date.now();
      render(payload);
      if (feedback) {
        const state = payload.snapshot.state;
        const gaps = (payload.completeness?.catalog_unavailable || []).length;
        feedback.textContent = state === 'fresh'
          ? (gaps ? `Snapshot read. ${gaps} catalog figure(s) could not be read.`
            : 'Snapshot read. Nothing was written.')
          : `Snapshot ${state}. The catalog block is shown on its own, and no snapshot figure is `
            + 'invented in its place.';
      }
    } catch (error) {
      if (seq !== requestSeq) return;
      loadedAt = 0;
      if (feedback) feedback.textContent = 'The cover statistics could not be read.';
      const target = $('#coverStatsError');
      if (target) {
        target.hidden = false;
        target.replaceChildren(el('p', 'catalog-state',
          `${error.message || 'Request failed.'} Nothing was written; the panel only reads.`));
      }
    }
  }

  bind();
  Object.assign(AV, { loadCoverStats: options => load(options) });

  function bind() {
    $('#coverStatsRefresh')?.addEventListener('click', () => load({ force: true }));
  }
})();
