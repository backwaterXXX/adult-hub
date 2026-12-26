/* Read-only catalog coverage (Maintenance → ML statistics).

The run-statistics panel above answers “what happened in this period”; this one
answers “how much of the catalog is left”. It reads one endpoint and sends
nothing. Four display rules keep it honest:

* a number the database never produced prints as “—”, a measured zero prints as 0;
* unique films, job rows and decision rows are different units, so each is
  labelled with the unit it counts — tempo, ETA and the byte cost per film are film
  figures, and the job rows behind them are named beside them, never inside them;
* a catalog write, a review proposal and a shadow answer are three separate
  facts and are never added together;
* no accuracy figure appears at all, because no independent label store exists. */
(() => {
  'use strict';
  const AV = window.AdminV2 || {};
  const $ = selector => document.querySelector(selector);
  const ENDPOINT = `${AV.V2_API || '/admin/api/v2'}/ml/catalog-coverage`;
  const FRESHNESS_SECONDS = 60;
  let requestSeq = 0;
  let loadedAt = 0;
  const ETA_REASONS = {
    too_few_completions: 'Too few analyses completed in the measurement period to produce a rate.',
    no_completions_in_period: 'No analysis completed in the measurement period, so no rate was measured.',
    backlog_unknown: 'The remaining backlog was never counted, so nothing was estimated.',
    source_unavailable: 'The queue, the catalog or the completion records could not be read.',
  };
  const GAP_COPY = {
    no_face_stage_in_the_per_film_ledger: [
      'The per-film ledger has no face stage',
      'Nothing records “this film was face-analysed” per film, so a repeat run is prevented only by the job rows.',
    ],
    no_per_film_ledger_rows_for_pipeline_stages: [
      'No ledger row for the fingerprint or artwork stages',
      'The stages that gate this pipeline are not bookkept per film either.',
    ],
    cross_checks_unavailable: [
      'The ledger could not be cross-checked',
      'The job or decision counts were unreadable, so the holes below are not known — not absent.',
    ],
  };
  const OUTCOME_TITLES = {
    applied: 'Catalog write',
    shadow_would_apply: 'Shadow answer',
    blocked: 'Blocked',
    failed: 'Write failed',
    reverted: 'Reverted',
    revert_conflict: 'Revert conflict',
    already_in_cast: 'Already in cast',
    unknown: 'Recorded without an outcome',
  };
  const RELATION_TITLES = {
    identical: 'Identical material', edition: 'Another edition', fragment: 'A fragment',
    compilation: 'A compilation', similar: 'Only similar', unrelated: 'Unrelated',
  };
  const RELATION_ORDER = ['identical', 'edition', 'fragment', 'compilation', 'similar', 'unrelated'];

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
  const share = (part, whole) => (known(part) && known(whole) && whole > 0 ? part / whole : null);
  const percent = value => (known(value) ? `${decimal(value * 100, 1)} %` : '—');
  const duration = value => {
    if (!known(value)) return '—';
    if (value < 60) return `${value.toFixed(value < 10 ? 1 : 0)} s`;
    const total = Math.round(value);
    const hours = Math.floor(total / 3600);
    const minutes = Math.round((total % 3600) / 60);
    return hours ? `${hours} h ${String(minutes).padStart(2, '0')} min` : `${minutes} min`;
  };
  const span = value => {
    if (!known(value)) return '—';
    if (value < 1) return duration(value * 3600);
    const days = Math.floor(value / 24);
    const rest = Math.round(value % 24);
    return days ? `${days} d ${String(rest).padStart(2, '0')} h` : `${decimal(value, 1)} h`;
  };
  const bytes = value => {
    if (!known(value)) return '—';
    const steps = [['TB', 1024 ** 4], ['GB', 1024 ** 3], ['MB', 1024 ** 2], ['KB', 1024]];
    for (const [unit, size] of steps) {
      if (value >= size) return `${decimal(value / size, value / size >= 10 ? 0 : 1)} ${unit}`;
    }
    return `${count(value)} B`;
  };
  const stamp = value => {
    const parsed = value ? new Date(value) : null;
    return parsed && !Number.isNaN(parsed.getTime()) ? parsed.toLocaleString('en-US') : '—';
  };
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
  const missing = (selector, text) => {
    const host = $(selector);
    if (host) host.replaceChildren(el('p', 'catalog-state', text));
  };
  const unavailable = section => !section || section.available === false;

  function notice(payload, error) {
    const host = $('#mlCoverageNotice');
    if (!host) return;
    const problems = [];
    if (error) problems.push(error);
    for (const entry of payload?.completeness?.unavailable || []) {
      problems.push(`The ${entry.replaceAll('_', ' ')} figures could not be read.`);
    }
    if (!problems.length) {
      host.hidden = true;
      host.replaceChildren();
      return;
    }
    host.hidden = false;
    host.replaceChildren(el('p', '', problems.join(' ')));
  }

  function renderWindow(payload) {
    const host = $('#mlCoverageWindow');
    if (!host) return;
    const measurement = payload.eta?.measurement || {};
    host.textContent = [
      `Catalog read at ${stamp(payload.generated_at)}`,
      `Tempo measured over ${measurement.period === 'custom' ? 'the selected range'
        : `the last ${measurement.period || '—'}`}: ${stamp(measurement.from)} → ${stamp(measurement.to)}`,
      `Source: ${(payload.channel || 'all').replaceAll('-', ' ')}`,
      `Films used for tempo: ${count(measurement.completions_used)}`
        + ` (from ${count(measurement.completion_rows_in_window)} closed job row(s))`,
      'Read-only aggregate',
    ].join(' · ');
  }

  function renderProgress(payload) {
    const catalog = payload.catalog || {};
    const progress = payload.progress || {};
    if (unavailable(catalog) && unavailable(progress)) {
      missing('#mlCoverageProgress', 'The catalog and the job records could not be read, so no '
        + 'coverage figure is shown — these are not zeroes.');
      return;
    }
    const unique = catalog.unique_in_scope;
    const persisted = progress.completed_persisted;
    const left = catalog.remaining_unique;
    paint('#mlCoverageProgress', [
      card('Films in the catalog', count(catalog.films_total), 'Every catalog row', 'neutral'),
      card('With a current fingerprint', count(catalog.fingerprint_complete),
        `${percent(share(catalog.fingerprint_complete, catalog.films_total))} of the catalog`),
      card('Unique after deduplication', count(unique),
        unique === null
          ? 'The deduplication verdict could not be read, so the denominator is unknown.'
          : `${count(catalog.hidden_duplicates_in_scope)} hidden duplicate(s) removed`,
        known(unique) ? null : 'unknown'),
      card('Ever queued', count(progress.ever_queued),
        `${count(progress.job_rows)} job row(s) — a film can be queued more than once · `
        + `${count(catalog.never_queued)} film(s) in scope never queued`),
      card('Completed with a stored result', count(persisted),
        `${count(progress.completed)} completed, ${count(progress.completed_without_record)} `
        + 'left nothing behind',
        progress.completed_without_record ? 'warning' : 'ok'),
      card('Still without a result', count(left),
        left === null ? 'Either side of this subtraction was never measured.'
          : left === 0 ? 'Every unique film has a stored result.' : 'Unique films in the denominator',
        left === null ? 'unknown' : (left ? 'warning' : 'ok')),
      card('Waiting now', count(progress.queued_now),
        `${count(progress.failed)} failed · ${count(progress.skipped)} skipped`,
        progress.queued_now ? 'busy' : 'ok'),
    ]);
  }

  function renderDedup(payload) {
    const catalog = payload.catalog || {};
    const relations = payload.duplicate_relations || {};
    const nodes = [el('h3', 'diagnostics-subheading', 'Deduplication')];
    if (unavailable(relations)) {
      nodes.push(el('p', 'catalog-state', 'The live duplicate decisions could not be read, so no '
        + 'figure above claims to have excluded duplicates.'));
    } else {
      nodes.push(row('Hidden duplicates',
        `${count(catalog.hidden_duplicate_films)} film(s) sit behind a keeper, of which `
        + `${count(catalog.hidden_duplicates_in_scope)} also carry a current fingerprint `
        + `(${percent(catalog.hidden_share)} of the films in scope)`,
        known(catalog.hidden_duplicate_films) ? 'excluded once' : 'unknown',
        known(catalog.hidden_duplicate_films) ? 'ok' : 'warning'));
      const counts = relations.counts || {};
      for (const name of RELATION_ORDER) {
        if (!known(counts[name])) continue;
        nodes.push(row(RELATION_TITLES[name], `${count(counts[name])} live decision(s)`,
          name === 'identical' ? 'excluded' : 'kept in scope',
          name === 'identical' ? 'ok' : 'neutral'));
      }
      nodes.push(el('p', 'panel-footnote',
        'Only material the identity authority calls identical leaves the denominator, and only when a '
        + 'live decision hides it. Anything it cannot name stays in scope.'));
    }
    paint('#mlCoverageDedup', nodes);
  }

  function renderPersons(payload) {
    const persons = payload.persons || {};
    const nodes = [el('h3', 'diagnostics-subheading', 'Recognised persons')];
    if (unavailable(persons)) {
      nodes.push(el('p', 'catalog-state', 'The matcher decision records could not be read.'));
    } else {
      nodes.push(row('Identities claimed',
        `${count(persons.identities_claimed)} distinct performer id(s), of which `
        + `${count(persons.identities_at_auto)} appeared at the level the matcher would accept alone`,
      'claims', persons.identities_claimed ? 'busy' : 'neutral'));
      nodes.push(row('Films with a claim',
        `${count(persons.films_with_a_claim)} film(s), ${count(persons.films_at_auto)} of them at the `
        + `auto level · ${count(persons.decision_rows)} decision row(s)`,
        `${count(persons.films_with_a_claim)} film(s)`));
      nodes.push(row('Faces found in the frames read',
        `${count(persons.films_with_usable_face)} of ${count(persons.films_with_frames_read)} film(s) `
        + `(${percent(persons.face_found_share)}) · ${count(persons.films_with_faceless_run)} had a `
        + 'run with frames but no usable face',
      known(persons.face_found_share) ? 'detectability' : 'unknown',
      known(persons.face_found_share) ? 'ok' : 'warning'));
      nodes.push(el('p', 'panel-footnote',
        'Detectability, not correctness: a claim is a name the matcher attached to a face, and this '
        + 'share says how often a face was found — never how often it was the right person.'));
    }
    paint('#mlCoveragePersons', nodes);
  }

  function renderCast(payload) {
    const writes = payload.cast_outcomes || {};
    const proposals = payload.proposals || {};
    if (unavailable(writes) && unavailable(proposals)) {
      missing('#mlCoverageCast', 'The cast audit and the review queue could not be read.');
      missing('#mlCoverageRelevance', 'No cast decision can be shown from unreadable sources.');
      return;
    }
    paint('#mlCoverageCast', [
      card('Cast completions', count(writes.applied_rows),
        `${count(writes.applied_films)} film(s) · ${count(writes.applied_persons)} person(s) · `
        + `${count(writes.reverted_rows)} row(s) reverted later`,
        writes.applied_rows ? 'ok' : 'neutral'),
      card('Shadow answers', count(writes.shadow_rows),
        `${count(writes.shadow_films)} film(s) where the gate would have written; nothing was stored`,
        writes.shadow_rows ? 'busy' : 'neutral'),
      card('Proposals awaiting a person', count(proposals.pending),
        `${count(proposals.total)} proposal row(s) in total · ${count(proposals.approved_not_applied)} `
        + 'approved but not applied',
        proposals.pending ? 'warning' : 'ok'),
      card('Proposals that reached the catalog', count(proposals.applied),
        `${count(proposals.films)} film(s) · a proposal is a request, not a write`, 'neutral'),
    ]);

    const nodes = [];
    for (const [outcome, entry] of Object.entries(writes.outcomes || {})) {
      nodes.push(row(OUTCOME_TITLES[outcome] || outcome.replaceAll('_', ' '),
        `${count(entry.rows)} row(s) · ${count(entry.films)} film(s) · ${count(entry.persons)} person(s)`,
        outcome === 'applied' ? 'wrote cast'
          : outcome === 'shadow_would_apply' ? 'wrote nothing' : 'no write',
        outcome === 'applied' ? 'ok' : 'neutral'));
    }
    for (const [mode, entry] of Object.entries(writes.modes || {})) {
      nodes.push(row(`Decision mode “${mode}”`,
        `${count(entry.rows)} row(s) · wrote ${count(entry.applied)} · shadow ${count(entry.shadow)} `
        + `· refused or other ${count(entry.refused)}`));
    }
    if (!nodes.length) {
      nodes.push(el('p', 'catalog-empty', 'No cast decision was recorded for this pipeline at all.'));
    }
    paint('#mlCoverageRelevance', nodes);
  }

  function renderTempo(payload) {
    const rate = payload.rate || {};
    const transfer = payload.transfer || {};
    const eta = payload.eta || {};
    const state = eta.state || 'unavailable';
    // Every figure here is a film figure: job rows are named beside it, never inside it.
    const films = rate.completed_films_in_window;
    const rows = rate.completion_rows_in_window;
    const meanGap = known(rate.active_span_seconds) && known(films) && films > 1
      ? rate.active_span_seconds / (films - 1) : null;
    const caption = unavailable(rate)
      ? 'The completion records could not be read, so no tempo was measured.'
      : rate.basis === 'measured_mean_service_time'
        ? `From the mean service time of ${count(films)} distinct film(s).`
        : rate.basis === 'measured_completion_interval'
          ? `From ${count(films)} distinct film(s) — ${count(rows)} job row(s) — mean gap `
            + `${duration(meanGap)}.`
          : ETA_REASONS[rate.reason] || 'No rate was measured in this period.';
    const filmCost = unavailable(transfer)
      ? 'The fingerprint sizes could not be read — an absent cost is not a zero.'
      : transfer.measured_jobs
        ? `${count(transfer.measured_jobs)} measured job(s) over `
          + `${count(transfer.measured_films)} film(s) · median ${bytes(transfer.bytes_median)}`
          + `${transfer.excluded_rows
            ? ` · ${count(transfer.excluded_rows)} other-kind row(s) excluded` : ''}`
        : `No fingerprint job recorded a size (${count(transfer.unmeasured_jobs)} unmeasured job(s) `
          + `on ${count(transfer.films_unmeasured)} film(s))`;
    paint('#mlCoverageTempo', [
      card('Measured tempo', known(rate.rate_per_hour) ? `${decimal(rate.rate_per_hour, 2)}/h` : '—',
        caption, rate.measured ? 'ok' : 'unknown'),
      card('Mean service time', duration(rate.mean_service_seconds),
        `95th percentile ${duration(rate.p95_service_seconds)} · `
        + `${count(films)} distinct film(s) · up to ${count(rate.max_rows_per_film)} job row(s) each`,
        known(rate.mean_service_seconds) ? null : 'unknown'),
      card('Transfer per film', bytes(transfer.bytes_mean),
        filmCost, transfer.measured_films ? 'neutral' : 'unknown'),
      card('Estimated time left', state === 'clear' ? 'None pending'
        : state === 'estimated' ? `${span(eta.hours_remaining)} · ${decimal(eta.days_remaining, 1)} d`
          : 'No estimate',
      state === 'clear' ? `${count(eta.remaining_unique_films)} unique film(s) without a stored result`
        : state === 'estimated'
          ? `${count(eta.remaining_unique_films)} film(s) at ${decimal(eta.rate_per_hour, 2)}/h — one `
            + 'worker at the film pace this period measured'
          : (ETA_REASONS[eta.reason] || 'The estimate needs a measured rate and a counted backlog.'),
      state === 'clear' ? 'ok' : state === 'estimated' ? 'busy' : 'unknown'),
    ]);
  }

  function renderGaps(payload) {
    const ledger = payload.ledger || {};
    const relevance = payload.relevance || {};
    const completeness = payload.completeness || {};
    const nodes = [el('h3', 'diagnostics-subheading', 'What is missing from the record')];
    if (unavailable(ledger)) {
      nodes.push(el('p', 'catalog-state', 'The per-film processing ledger could not be read.'));
    } else if (ledger.complete) {
      nodes.push(row('Per-film ledger',
        `Pipeline stages hold ${count(ledger.pipeline_stage_rows)} ledger row(s), face stages `
        + `${count(ledger.face_stage_rows)}`,
        'complete', 'ok'));
    }
    for (const gap of ledger.complete === false ? (ledger.gaps || []) : []) {
      const leading = Number(gap.split('_', 1)[0]);
      const copy = GAP_COPY[gap]
        || (Number.isFinite(leading)
          ? [`${count(leading)} completed job(s) left no decision row`,
            'Those runs measured something the catalog never stored.']
          : [gap.replaceAll('_', ' '), 'A hole in the per-film record.']);
      nodes.push(row(copy[0], copy[1], 'gap', 'warning'));
    }
    if (relevance.reported === false) {
      nodes.push(row('Relevance is not reported',
        'Detectability says a face was found; correctness needs labels this system never produced. '
        + 'A labelled sample goes to the offline evaluator, not into the catalog.',
      'labels: none', 'warning'));
    }
    const unreadable = completeness.unavailable || [];
    nodes.push(el('p', 'panel-footnote', `Sections that could not be read: ${
      unreadable.length ? unreadable.join(', ') : 'none'}. Every figure is one aggregate query inside a `
      + `read-only transaction capped at ${count(completeness.statement_timeout_seconds)} s, with `
      + `${count(completeness.per_film_queries)} per-film query.`));
    paint('#mlCoverageGaps', nodes);
  }

  function renderNotes(payload) {
    const order = [['catalog', 'Denominator'], ['progress', 'Jobs'], ['duplicate_relations', 'Deduplication'],
      ['persons', 'Persons'], ['cast_outcomes', 'Cast writes'], ['proposals', 'Review queue'],
      ['rate', 'Tempo'], ['transfer', 'Transfer'], ['eta', 'Estimate'], ['ledger', 'Ledger'],
      ['relevance', 'Relevance']];
    const notes = [];
    for (const [key, label] of order) {
      const text = payload[key]?.meaning;
      if (typeof text === 'string' && text.trim()) notes.push(el('p', '', `${label}: ${text}`));
    }
    notes.push(el('p', '', 'No film, performer or frame identifier and no image leaves this read; '
      + 'every block is a count.'));
    paint('#mlCoverageNotes', notes);
  }

  function render(payload) {
    renderWindow(payload);
    renderProgress(payload);
    renderDedup(payload);
    renderPersons(payload);
    renderCast(payload);
    renderTempo(payload);
    renderGaps(payload);
    renderNotes(payload);
    notice(payload, null);
  }

  function filters() {
    const period = $('#mlStatsPeriod')?.value || '24h';
    const channel = $('#mlStatsChannel')?.value || 'all';
    const from = $('#mlStatsFrom')?.value || '';
    const to = $('#mlStatsTo')?.value || '';
    const params = new URLSearchParams({ period, channel });
    if (from && to) {
      params.set('date_from', new Date(from).toISOString());
      params.set('date_to', new Date(to).toISOString());
    }
    return params;
  }

  async function load({ force = false } = {}) {
    if (!$('#mlCoverageView')) return;
    if (!force && loadedAt && Date.now() - loadedAt < FRESHNESS_SECONDS * 1000) return;
    const seq = ++requestSeq;
    const feedback = $('#mlCoverageFeedback');
    const errorHost = $('#mlCoverageError');
    if (errorHost) { errorHost.hidden = true; errorHost.replaceChildren(); }
    if (feedback) {
      feedback.textContent = 'Counting the catalog in one read-only transaction…';
      feedback.dataset.tone = '';
    }
    try {
      const payload = await AV.getJson(`${ENDPOINT}?${filters()}`);
      if (seq !== requestSeq) return;
      if (!payload || payload.ok !== true) throw new Error('The coverage response was incomplete.');
      loadedAt = Date.now();
      render(payload);
      if (feedback) {
        const gaps = (payload.completeness?.unavailable || []).length;
        const parts = [gaps
          ? `${gaps} section(s) could not be read; the rest reflects the stored records.`
          : 'Coverage read from the stored records.'];
        if (!payload.rate?.measured) parts.push('No tempo was measured, so no completion time is estimated.');
        feedback.textContent = parts.join(' ');
      }
    } catch (error) {
      if (seq !== requestSeq) return;
      loadedAt = 0;
      if (feedback) feedback.textContent = 'The catalog coverage could not be read.';
      const target = $('#mlCoverageError');
      if (target) {
        target.hidden = false;
        target.replaceChildren(el('p', 'catalog-state',
          `${error.message || 'Request failed.'} Nothing was written; the panel only reads.`));
      }
    }
  }

  function bind() {
    $('#mlCoverageRefresh')?.addEventListener('click', () => load({ force: true }));
    // The ML pane shares its period and source controls between both of its reads.
    for (const selector of ['#mlStatsPeriod', '#mlStatsChannel']) {
      $(selector)?.addEventListener('change', () => { loadedAt = 0; load({ force: true }); });
    }
    for (const selector of ['#mlStatsFrom', '#mlStatsTo']) {
      $(selector)?.addEventListener('change', () => {
        const from = $('#mlStatsFrom')?.value;
        const to = $('#mlStatsTo')?.value;
        if (from && to) { loadedAt = 0; load({ force: true }); }
      });
    }
    $('#mlStatsClearRange')?.addEventListener('click', () => load({ force: true }));
  }

  bind();
  Object.assign(AV, { loadMlCoverage: options => load(options) });
})();
