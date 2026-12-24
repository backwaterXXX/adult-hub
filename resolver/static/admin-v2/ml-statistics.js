/* Read-only ML run statistics (Maintenance → ML statistics).
 *
 * The panel never sends anything: one GET, one render. Three display rules keep
 * the numbers honest — a missing measurement prints as “—”, a real zero prints as
 * 0, and no share of matcher levels is ever labelled accuracy. */
(() => {
  'use strict';
  const AV = window.AdminV2 || {};
  const $ = selector => document.querySelector(selector);
  const ENDPOINT = `${AV.V2_API || '/admin/api/v2'}/ml/run-stats`;
  const LEVEL_ORDER = ['auto', 'candidate', 'no_result'];
  const LEVEL_TITLES = {
    auto: 'Auto', candidate: 'Candidate', no_result: 'No result', unknown: 'Unknown level',
  };
  const OUTCOME_TITLES = {
    applied: 'Applied', blocked: 'Blocked', failed: 'Write failed', reverted: 'Reverted',
    revert_conflict: 'Revert conflict', already_in_cast: 'Already in cast',
    shadow_would_apply: 'Shadow only',
  };
  const FORECAST_REASONS = {
    too_few_completions: 'Too few analyses completed in this period to measure a rate.',
    no_completions_in_period: 'No analysis completed in this period, so no rate was measured.',
    source_unavailable: 'The queue or the completion records could not be read.',
  };
  const FRESHNESS_SECONDS = 60;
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
  const duration = value => {
    if (!known(value)) return '—';
    if (value < 60) return `${value.toFixed(value < 10 ? 1 : 0)} s`;
    const total = Math.round(value);
    const hours = Math.floor(total / 3600);
    const minutes = Math.round((total % 3600) / 60);
    return hours ? `${hours} h ${String(minutes).padStart(2, '0')} min` : `${minutes} min`;
  };
  const bytes = value => {
    if (!known(value)) return '—';
    const steps = [['GB', 1024 ** 3], ['MB', 1024 ** 2], ['KB', 1024]];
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
  const missing = selector => {
    const host = $(selector);
    if (host) host.replaceChildren(el('p', 'catalog-state', 'No data for this period.'));
  };
  const unavailable = section => !section || section.available === false;

  function notice(payload, error) {
    const host = $('#mlStatsNotice');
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
    const host = $('#mlStatsWindow');
    if (!host) return;
    const bounds = payload.window || {};
    const parts = [
      bounds.period === 'custom' ? 'Selected range' : `Period: last ${bounds.period}`,
      `${stamp(bounds.from)} → ${stamp(bounds.to)}`,
      `Source: ${(payload.channel || 'all').replaceAll('-', ' ')}`,
      `Read at ${stamp(payload.generated_at)}`,
      'Read-only aggregate',
    ];
    host.textContent = parts.join(' · ');
  }

  function renderForecast(payload) {
    const forecast = payload.forecast || {};
    const throughput = payload.throughput || {};
    if (unavailable(forecast)) {
      missing('#mlStatsForecast');
      missing('#mlStatsThroughput');
      return;
    }
    const state = forecast.state || 'unavailable';
    const primary = state === 'clear'
      ? card('Estimated completion', 'None pending', `0 jobs waiting · ${count(forecast.backlog_films)} film(s)`, 'ok')
      : state === 'estimated'
        ? card('Estimated completion', stamp(forecast.eta_at),
          `${duration(forecast.seconds_remaining)} of work at ${decimal(forecast.rate_per_hour)} analyses/h`, 'busy')
        : card('Estimated completion', 'No estimate',
          FORECAST_REASONS[forecast.reason] || 'The rate could not be measured in this period.', 'unknown');
    paint('#mlStatsForecast', [primary]);

    const cards = [];
    if (known(throughput.rate_per_hour_observed) || throughput.reliable) {
      cards.push(card('Measured rate', `${decimal(throughput.rate_per_hour_observed)}/h`,
        throughput.basis === 'measured_mean_service_time'
          ? 'From the mean service time; too few completion intervals to use directly.'
          : `From ${count(throughput.completed_in_window)} completion(s), mean gap ${duration(throughput.mean_gap_seconds)}.`,
        'ok'));
    } else {
      cards.push(card('Measured rate', '—',
        FORECAST_REASONS[throughput.reason] || 'No reliable rate was measured in this period.', 'unknown'));
    }
    cards.push(card('Completed analyses', count(throughput.completed_in_window),
      `${count(payload.films?.analyzed)} film(s) analysed in the period`, known(throughput.completed_in_window) ? null : 'unknown'));
    cards.push(card('Mean service time', duration(throughput.mean_service_seconds),
      `95th percentile ${duration(throughput.p95_service_seconds)} per analysis`,
      known(throughput.mean_service_seconds) ? null : 'unknown'));
    cards.push(card('Backlog', count(forecast.backlog_jobs),
      `${count(payload.queue?.analysis_queued)} queued · ${count(payload.queue?.analysis_processing)} running`,
      forecast.backlog_jobs > 0 ? 'warning' : 'ok'));
    paint('#mlStatsThroughput', cards);
  }

  function renderFilms(payload) {
    const films = payload.films || {};
    if (unavailable(films)) { missing('#mlStatsFilms'); missing('#mlStatsChannels'); return; }
    const jobs = payload.jobs || {};
    paint('#mlStatsFilms', [
      card('Films analysed', count(films.analyzed), 'Unique films with an analysis job in the period'),
      card('First time analysed', count(films.first_time),
        `${count(films.repeat)} film(s) had an earlier analysis`, known(films.first_time) ? null : 'unknown'),
      card('With a result', count(films.with_completed_analysis), `Jobs recorded done: ${count(jobs.done)}`,
        films.with_completed_analysis ? 'ok' : 'warning'),
      card('Failed', count(films.with_failed_analysis), `Job rows failed: ${count(jobs.failed)}`,
        films.with_failed_analysis ? 'danger' : 'ok'),
      card('Skipped', count(films.skipped), `Job rows skipped: ${count(jobs.skipped)}`, 'neutral'),
      card('Still waiting', count(jobs.queued), `${count(jobs.processing)} running · ${count(jobs.retried)} retried`,
        jobs.queued > 0 ? 'warning' : 'ok'),
    ]);
    const rows = (films.by_channel || []).map(item => row(
      item.channel === 'phash-generation' ? 'Scheduled run'
        : item.channel === 'queue' ? 'Manual queue' : (item.channel || 'unknown'),
      `${count(item.films)} film(s) · ${count(item.jobs)} job(s) · done ${count(item.done)} · `
        + `failed ${count(item.failed)} · skipped ${count(item.skipped)}`,
    ));
    const host = $('#mlStatsChannels');
    if (!host) return;
    host.replaceChildren(el('h3', 'diagnostics-subheading', 'By source'),
      ...(rows.length ? rows : [el('p', 'catalog-empty', 'No analysis jobs in this period.')]));
  }

  function renderQueue(payload) {
    const queue = payload.queue || {};
    if (unavailable(queue)) { missing('#mlStatsQueue'); return; }
    paint('#mlStatsQueue', [
      card('Queued now', count(queue.analysis_queued),
        `Oldest ${duration(queue.oldest_queued_seconds)} ago`,
        queue.analysis_queued > 0 ? 'warning' : 'ok'),
      card('Running now', count(queue.analysis_processing),
        queue.analysis_processing ? `Started ${duration(queue.oldest_running_seconds)} ago` : 'Idle',
        queue.analysis_processing ? 'busy' : 'ok'),
      card('Films waiting', count(queue.analysis_backlog_films), 'Unique films behind the pipeline right now'),
      card('Fingerprint queue', count(queue.phash_queued),
        `${count(queue.phash_processing)} running · oldest ${duration(queue.phash_oldest_queued_seconds)}`),
      card('Recorded failures', count(queue.analysis_failed_recorded),
        'All time, not only this period', queue.analysis_failed_recorded ? 'warning' : 'ok'),
    ]);
  }

  function labelRows(list, key, jobWord, extra) {
    return (list || []).map(item => row(
      item[key],
      `${count(item.jobs)} ${jobWord} · ${count(item.films)} film(s)${extra ? ` · ${extra(item)}` : ''}`,
    ));
  }

  function renderErrors(payload) {
    const errors = payload.errors || {};
    if (unavailable(errors)) { missing('#mlStatsErrors'); } else {
      const nodes = labelRows(errors.labels, 'reason', 'job(s)');
      if (nodes.length) {
        if (errors.labels_truncated) {
          nodes.unshift(el('p', 'panel-footnote',
            `Showing the ${errors.labels.length} most frequent labels of ${count(errors.jobs)} affected job row(s).`));
        }
      } else if (!errors.jobs) {
        nodes.push(el('p', 'catalog-empty', 'No error label recorded in this period.'));
      }
      $('#mlStatsErrors')?.replaceChildren(
        el('p', 'page-intro', `${count(errors.jobs)} job row(s) across ${count(errors.films)} film(s) carried an error.`),
        ...nodes);
    }
    const skips = payload.skips || {};
    if (unavailable(skips)) { missing('#mlStatsSkips'); } else {
      const nodes = (skips.reasons || []).map(item => row(item.reason,
        `${count(item.jobs)} job(s) · ${count(item.films)} film(s)`));
      if (!nodes.length) nodes.push(el('p', 'catalog-empty', 'No analysis was skipped in this period.'));
      if (skips.reasons_truncated) {
        nodes.unshift(el('p', 'panel-footnote', `Only the ${skips.reasons.length} most frequent reasons are listed.`));
      }
      $('#mlStatsSkips')?.replaceChildren(
        el('p', 'page-intro', `${count(skips.jobs)} job row(s) across ${count(skips.films)} film(s) were skipped.`),
        ...nodes);
    }
  }

  function renderDecisions(payload) {
    const decisions = payload.decisions || {};
    if (unavailable(decisions)) {
      missing('#mlStatsDecisions');
      missing('#mlStatsLevels');
      missing('#mlStatsFrames');
      return;
    }
    const levels = decisions.levels || {};
    const total = decisions.total;
    paint('#mlStatsDecisions', [
      card('Decisions', count(total), `${count(decisions.films)} film(s) produced a matcher decision`),
      ...LEVEL_ORDER.filter(name => known(levels[name]?.decisions)).map(name => {
        const entry = levels[name];
        const share = known(total) && total > 0 && known(entry.decisions)
          ? `${decimal(entry.decisions / total * 100)} %` : '—';
        return card(LEVEL_TITLES[name] || name, count(entry.decisions),
          `${share} of decisions · ${count(entry.films)} film(s) · best score ${decimal(entry.score_max, 3)}`,
          name === 'auto' ? 'busy' : 'neutral');
      }),
      card('Threshold', decisions.threshold_range?.min === undefined ? '—'
        : `${decimal(decisions.threshold_range.min, 3)}–${decimal(decisions.threshold_range.max, 3)}`,
        'Configured score cut-offs seen in this period'),
    ]);

    const levelNodes = [];
    for (const name of [...LEVEL_ORDER, ...Object.keys(levels)]) {
      if (!LEVEL_ORDER.includes(name) && !Object.prototype.hasOwnProperty.call(levels, name)) continue;
      const entry = levels[name] || {};
      if (!known(entry.decisions) && !known(entry.films)) continue;
      const parts = [
        `films ${count(entry.films)}`,
        `mean score ${decimal(entry.score_mean, 3)}`,
        `score not recorded: ${count(entry.score_missing)}`,
        `with a named candidate: ${count(entry.with_candidate)}`,
      ];
      levelNodes.push(row(LEVEL_TITLES[name] || name, parts.join(' · '),
        name === 'no_result' ? 'no face' : 'level', 'neutral'));
    }
    for (const name of decisions.unexpected_levels || []) {
      levelNodes.push(row(`Unexpected level “${name}”`, 'Stored by a newer matcher than this panel knows.',
        'check worker', 'warning'));
    }
    if (levelNodes.length) {
      levelNodes.unshift(el('p', 'panel-footnote',
        'Counts are matcher output levels. A share is not an accuracy rate: “auto” means the matcher '
        + 'would accept it on its own, and correctness is only known from a human review.'));
    }
    $('#mlStatsLevels')?.replaceChildren(
      el('h4', '', 'Levels'),
      ...(levelNodes.length ? levelNodes : [el('p', 'catalog-empty', 'No decisions in this period.')]));

    const frames = payload.frames || {};
    const gate = payload.auto_gate || {};
    const frameNodes = [];
    if (!unavailable(frames)) {
      frameNodes.push(row('Frames read', count(frames.read), 'total'));
      frameNodes.push(row('Usable faces', count(frames.usable),
        known(frames.usable_share) ? `${decimal(frames.usable_share * 100, 1)} % of frames` : 'no frames read',
        frames.usable ? 'ok' : 'warning'));
      frameNodes.push(row('Rejected frames',
        `${count(frames.without_face)} without a face · ${count(frames.multiple_faces)} with several faces · `
        + `${count(frames.small_face)} too small · ${count(frames.invalid)} invalid`));
    } else {
      frameNodes.push(el('p', 'catalog-state', 'Frame counts could not be read.'));
    }
    const gateNodes = unavailable(gate) ? [el('p', 'catalog-state', 'Gate records could not be read.')] : [
      row('Gate answers', `${count(gate.would_apply)} would apply · ${count(gate.blocked)} blocked · `
        + `${count(gate.already_in_cast)} already in cast · ${count(gate.failed)} failed`),
      row('Gate not recorded', count(gate.unrecorded),
        'A missing record does not mean the gate did not run.', gate.unrecorded ? 'warning' : 'ok'),
    ];
    $('#mlStatsFrames')?.replaceChildren(
      el('h4', '', 'Frames and gate'), ...frameNodes, ...gateNodes);
  }

  function renderCast(payload) {
    const writes = payload.cast_writes || {};
    if (unavailable(writes)) { missing('#mlStatsCast'); missing('#mlStatsProposals'); return; }
    const applied = writes.applied || {};
    const outcomes = writes.outcomes || {};
    const appliedRows = applied.rows || 0;
    paint('#mlStatsCast', [
      card('Cast writes applied', count(applied.rows),
        applied.rows ? `${count(applied.films)} film(s) · ${count(applied.cast_widened)} widened · `
          + `${count(applied.cast_first)} first entry`
          : 'The catalog cast was not changed in this period',
        applied.rows ? 'ok' : 'neutral'),
      card('Blocked attempts', count(outcomes.blocked?.rows),
        outcomes.blocked?.films ? `${count(outcomes.blocked.films)} film(s)` : 'Nothing blocked',
        outcomes.blocked?.rows ? 'warning' : 'ok'),
      card('Reverted', count(outcomes.reverted?.rows ?? applied.later_reverted),
        'Writes undone later, including conflicts'),
      card('Shadow-only decisions', count(outcomes.shadow_would_apply?.rows),
        'The gate would have written, but nothing was stored',
        outcomes.shadow_would_apply?.rows ? 'busy' : 'neutral'),
    ]);

    const proposals = payload.proposals || {};
    const nodes = [];
    for (const [outcome, entry] of Object.entries(outcomes)) {
      if (outcome === 'applied') continue;
      nodes.push(row(OUTCOME_TITLES[outcome] || outcome.replaceAll('_', ' '),
        `${count(entry.rows)} row(s) · ${count(entry.films)} film(s)`));
    }
    const summary = unavailable(proposals)
      ? [el('p', 'catalog-state', 'The review queue could not be read.')]
      : [row('Review proposals',
        `${count(proposals.created)} created · ${count(proposals.decided)} decided · `
        + `${count(proposals.applied)} applied (${count(proposals.applied_films)} film(s))`),
      row('Standing queue', `${count(proposals.awaiting_review_now)} awaiting review now · `
        + `${count(proposals.approved_not_applied)} approved but not applied · `
        + `${count(proposals.skipped_total)} skipped`,
        '“Now” is not bounded by the period', proposals.awaiting_review_now ? 'warning' : 'ok')];
    $('#mlStatsProposals')?.replaceChildren(
      el('h4', '', 'Audit outcomes and review queue'),
      ...(nodes.length ? nodes : [el('p', 'catalog-empty', 'No cast audit row in this period.')]),
      ...summary);
  }

  function renderRuns(payload) {
    const runs = payload.runs || {};
    const schedule = payload.schedule || {};
    const transfer = payload.transfer || {};
    const ledger = payload.transfer_ledger || {};
    const transferCards = [];
    if (unavailable(transfer)) {
      transferCards.push(card('Transfer moved', '—', 'The measured byte counts could not be read.', 'unknown'));
    } else {
      const range = transfer.range || {};
      transferCards.push(card('Transfer moved', bytes(transfer.bytes_total),
        transfer.measured_jobs
          ? `${count(transfer.measured_jobs)} of ${count(transfer.jobs)} job(s) measured · `
            + `mean ${bytes(transfer.bytes_mean)} · median ${bytes(transfer.bytes_median)} · max ${bytes(transfer.bytes_max)}`
          : 'No job recorded a byte count',
        transfer.bytes_total === null ? 'unknown' : 'neutral'));
      transferCards.push(card('Measured range', range.from ? `${stamp(range.from)} → ${stamp(range.to)}` : '—',
        `${count(transfer.films_without_measurement)} film(s) have no recorded size, which is not zero.`));
    }
    if (ledger.available) {
      transferCards.push(card('Daily ledger', `${bytes(ledger.bytes_reserved)} of ${bytes(ledger.daily_limit)}`,
        `Day ${ledger.day} · ${decimal(ledger.percent_used)} % used · resets ${stamp(ledger.resets_at)}`,
        ledger.percent_used >= 90 ? 'danger' : ledger.percent_used >= 70 ? 'warning' : 'ok'));
    } else {
      transferCards.push(card('Daily ledger', '—',
        ledger.reason === 'ledger_unreadable' ? 'The shared transfer ledger could not be read.'
          : 'No ledger recorded for today.', 'unknown'));
    }
    if (!unavailable(runs)) {
      transferCards.push(card('Runs in period', count(runs.count),
        `${count(runs.in_flight)} still in flight · ${count(runs.with_reported_counters)} reported counters · `
        + `${decimal(runs.films_per_run)} film(s)/run`, runs.truncated ? 'warning' : null));
    }
    paint('#mlStatsTransfer', transferCards);

    const nodes = [];
    if (!unavailable(schedule)) {
      nodes.push(row('Schedule', `${schedule.cron || 'no expression'} · revision ${count(schedule.revision)}`,
        schedule.enabled ? `next ${stamp(schedule.next_run_at)}` : 'disabled',
        schedule.enabled ? 'ok' : 'warning'));
    } else if (schedule.reason === 'schedule_row_missing') {
      nodes.push(row('Schedule', 'No phash-generation schedule row exists.', 'missing', 'warning'));
    } else {
      nodes.push(row('Schedule', 'The schedule record could not be read.', 'unknown', 'unknown'));
    }
    if (unavailable(runs)) {
      nodes.push(el('p', 'catalog-state', 'Run records could not be read.'));
    } else if (!(runs.latest || []).length) {
      nodes.push(el('p', 'catalog-empty', 'No scheduled run was created in this period.'));
    } else {
      for (const item of runs.latest) {
        const c = item.counters || {};
        nodes.push(row(`Run ${item.job_id} · ${stamp(item.created_at)}`,
          `checked ${count(c.videos_checked)} · pHash ${count(c.phash_generated)} · `
          + `queued ${count(c.face_analysis_queued)} · no frames ${count(c.face_analysis_no_frames)} · `
          + `skipped ${count(c.face_analysis_skipped)} · errors ${count(c.face_analysis_errors)}`,
          item.state, item.state === 'failed' ? 'danger' : item.state === 'done' ? 'ok' : 'warning'));
      }
      if (runs.truncated) {
        nodes.push(el('p', 'panel-footnote',
          `Only the newest ${runs.list_limit} run rows were read; the totals above cover that sample.`));
      }
    }
    $('#mlStatsRuns')?.replaceChildren(el('h4', '', 'Runs'), ...nodes);
  }

  function renderNotes(payload) {
    const notes = [];
    const order = [['films', 'Films'], ['jobs', 'Job rows'], ['errors', 'Errors'], ['skips', 'Skips'],
      ['decisions', 'Matcher levels'], ['frames', 'Frames'], ['auto_gate', 'Auto gate'],
      ['cast_writes', 'Cast writes'], ['proposals', 'Review queue'], ['runs', 'Runs'],
      ['transfer', 'Transfer'], ['forecast', 'Estimate']];
    for (const [key, label] of order) {
      const text = payload[key]?.meaning;
      if (typeof text === 'string' && text.trim()) notes.push(el('p', '', `${label}: ${text}`));
    }
    if (payload.cast_writes?.no_cast_history) {
      notes.push(el('p', '', `Cast history: ${payload.cast_writes.no_cast_history}`));
    }
    notes.push(el('p', '', `Every figure is one aggregate query inside a read-only transaction capped at ${
      count(payload.completeness?.statement_timeout_seconds)} s. No film, performer or frame identifier is returned.`));
    $('#mlStatsNotes')?.replaceChildren(...notes);
  }

  function render(payload) {
    renderWindow(payload);
    renderForecast(payload);
    renderFilms(payload);
    renderQueue(payload);
    renderErrors(payload);
    renderDecisions(payload);
    renderCast(payload);
    renderRuns(payload);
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
    if (!$('#mlStatsView')) return;
    if (!force && loadedAt && Date.now() - loadedAt < FRESHNESS_SECONDS * 1000) return;
    const seq = ++requestSeq;
    const feedback = $('#mlStatsFeedback');
    const errorHost = $('#mlStatsError');
    if (errorHost) { errorHost.hidden = true; errorHost.replaceChildren(); }
    if (feedback) { feedback.textContent = 'Reading the aggregated run records…'; feedback.dataset.tone = ''; }
    try {
      const payload = await AV.getJson(`${ENDPOINT}?${filters()}`);
      if (seq !== requestSeq) return;
      if (!payload || payload.ok !== true) throw new Error('The statistics response was incomplete.');
      loadedAt = Date.now();
      render(payload);
      if (feedback) {
        const gaps = (payload.completeness?.unavailable || []).length;
        feedback.textContent = gaps
          ? `${gaps} section(s) could not be read; the rest reflects the stored records.`
          : 'Statistics read from the stored run records.';
      }
    } catch (error) {
      if (seq !== requestSeq) return;
      loadedAt = 0;
      if (feedback) feedback.textContent = 'The statistics could not be read.';
      const target = $('#mlStatsError');
      if (target) {
        target.hidden = false;
        target.replaceChildren(el('p', 'catalog-state',
          `${error.message || 'Request failed.'} Nothing was written; the panel only reads.`));
      } else {
        notice(null, error.message || 'The statistics could not be read.');
      }
    }
  }

  function bind() {
    $('#mlStatsRefresh')?.addEventListener('click', () => load({ force: true }));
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
    $('#mlStatsClearRange')?.addEventListener('click', () => {
      const from = $('#mlStatsFrom');
      const to = $('#mlStatsTo');
      if (from) from.value = '';
      if (to) to.value = '';
      loadedAt = 0;
      load({ force: true });
    });
    $('#mlStatsFilters')?.addEventListener('submit', event => event.preventDefault());
  }

  bind();
  Object.assign(AV, { loadMlStats: options => load(options) });
})();
