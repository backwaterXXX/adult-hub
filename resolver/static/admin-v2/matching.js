(() => {
  'use strict';
  const $ = selector => document.querySelector(selector);
  const endpoint = '/admin/api/v2/matching/overview';
  let requestSeq = 0;

  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = String(text);
    return node;
  };
  const count = value => Number.isFinite(value) ? value.toLocaleString('en-US') : '—';
  const percent = value => (typeof value === 'number' ? `${(value * 100).toFixed(1)}%` : '—');
  const strategyName = source => {
    const clean = String(source || '').replace(/^telegram_/, '').replace(/_v\d+$/, '');
    return clean.replace(/_/g, ' ');
  };

  function metricCard(label, value, caption) {
    const card = el('article', 'metric-card');
    const top = el('div', 'metric-top');
    top.append(el('span', '', label));
    card.append(top, el('strong', 'metric-value', value));
    if (caption) card.append(el('span', 'metric-caption', caption));
    return card;
  }

  function table(headers, rows, emptyMessage) {
    if (!rows.length) return el('p', 'catalog-feedback', emptyMessage);
    const wrapper = el('div', 'table-wrap');
    const node = el('table', 'video-table');
    const head = el('tr');
    for (const [label, numeric] of headers) {
      const cell = el('th', numeric ? 'numeric' : undefined, label);
      head.append(cell);
    }
    const thead = el('thead');
    thead.append(head);
    node.append(thead);
    const body = el('tbody');
    for (const row of rows) body.append(row);
    node.append(body);
    wrapper.append(node);
    return wrapper;
  }

  function cell(value, numeric, label) {
    const node = el('td', numeric ? 'numeric' : undefined, value);
    if (label) node.setAttribute('data-label', label);
    return node;
  }

  function render(data) {
    const throughput = data.throughput || {};
    const summary = $('#matchingSummary');
    if (summary) {
      summary.replaceChildren(
        metricCard('Matched', count(data.videos.matched), `of ${count(data.videos.total)} films`),
        metricCard('Unmatched', count(data.videos.unmatched), 'matching backlog'),
        metricCard('Has pHash', count(data.unmatched.with_phash), 'fuzzy comparison ready'),
        metricCard('Has oshash', count(data.unmatched.with_oshash), 'exact byte comparison ready'),
        metricCard('Quarantined', count(data.unmatched.quarantined), 'source withdrew the file'),
        metricCard('pHash/h', count(throughput.phash_last_hour), `${count(throughput.phash_last_day)} in 24 h`),
        metricCard('Matches/h', count(throughput.matches_last_hour), `${count(throughput.matches_last_day)} in 24 h`),
      );
    }

    const matches = (data.matches || []).map(item => {
      const row = el('tr');
      row.append(cell(item.source), cell(count(item.matched), true, 'Matched'));
      return row;
    });
    $('#matchingMatchedRows')?.replaceChildren(
      table([['Strategy', false], ['Matched films', true]], matches, 'No film has been matched yet.'));

    const attempts = (data.attempts || []).map(item => {
      const row = el('tr');
      row.append(
        cell(strategyName(item.source)),
        cell(count(item.attempts), true, 'Attempts'),
        cell(count(item.found), true, 'Found'),
        cell(count(item.no_match), true, 'No match'),
        cell(count(item.errors), true, 'Errors'),
        cell(percent(item.hit_rate), true, 'Hit rate'),
        cell(count(item.in_backoff), true, 'Backoff'),
      );
      return row;
    });
    $('#matchingAttemptRows')?.replaceChildren(table(
      [['Strategy', false], ['Attempts', true], ['Found', true], ['No match', true],
        ['Errors', true], ['Hit rate', true], ['In backoff', true]],
      attempts, 'No matching attempt was recorded yet.'));

    const channels = (data.channels || []).map(item => {
      const row = el('tr');
      row.append(
        cell(item.channel),
        cell(count(item.unmatched), true, 'Unmatched'),
        cell(count(item.with_phash), true, 'pHash'),
        cell(count(item.with_caption), true, 'Caption'),
        cell(count(item.quarantined), true, 'Quarantined'),
      );
      return row;
    });
    $('#matchingChannelRows')?.replaceChildren(table(
      [['Channel', false], ['Unmatched', true], ['Has pHash', true], ['Has caption', true],
        ['Quarantined', true]],
      channels, 'No channel holds an unmatched film.'));
  }

  async function loadMatchingOverview() {
    const feedback = $('#matchingFeedback');
    if (!feedback) return;
    const seq = ++requestSeq;
    window.AdminV2.setFeedback(feedback, 'Loading the matching funnel…');
    try {
      const data = await window.AdminV2.getJson(endpoint);
      if (seq !== requestSeq) return;
      if (data.available === false) throw new Error('The matching funnel is unavailable.');
      render(data);
      window.AdminV2.setFeedback(
        feedback,
        `${count(data.videos.unmatched)} unmatched films, `
        + `${(data.attempts || []).length} strategies with recorded attempts, `
        + `${count((data.throughput || {}).phash_last_hour)} pHash and `
        + `${count((data.throughput || {}).matches_last_hour)} matches in the last hour.`,
      );
    } catch (error) {
      if (seq !== requestSeq) return;
      window.AdminV2.setFeedback(feedback, error.message || 'Could not load the matching funnel.', 'error');
    }
  }

  Object.assign(window.AdminV2, { loadMatchingOverview });
  document.querySelector('#matchingRefresh')?.addEventListener('click', loadMatchingOverview);
})();
