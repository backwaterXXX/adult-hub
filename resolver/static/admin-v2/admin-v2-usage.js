(() => {
  'use strict';
  // Usage section: resolver traffic cards, a stacked daily bar chart and the
  // top playback clients, all fed by /admin/usage/summary.
  const AV = window.AdminV2;
  const { $, create, getJson, setHidden, setText } = AV;

  const KIND_ORDER = ['playback', 'prewarm', 'scan'];
  const KIND_META = {
    playback: { label: 'Playback', color: 'var(--usage-playback)' },
    prewarm: { label: 'Prewarm', color: 'var(--usage-prewarm)' },
    scan: { label: 'Scan', color: 'var(--usage-scan)' },
  };
  const DAY_CHOICES = [7, 14, 30, 90];
  const DEFAULT_DAYS = 14;

  let active = false;
  let loadSeq = 0;
  let days = DEFAULT_DAYS;

  function humanBytes(value) {
    const n = Number(value) || 0;
    if (n < 1024) return `${n} B`;
    const units = ['KB', 'MB', 'GB', 'TB', 'PB'];
    let size = n;
    let unit = -1;
    while (size >= 1024 && unit < units.length - 1) { size /= 1024; unit += 1; }
    return `${size >= 100 ? Math.round(size) : (Math.round(size * 10) / 10)} ${units[unit]}`;
  }

  function isoDaysAgo(count) {
    const date = new Date();
    date.setDate(date.getDate() - count);
    return date.toISOString().slice(0, 10);
  }

  function readDaysFromHash() {
    const match = /[?&]days=(\d+)/.exec(location.hash);
    if (!match) return DEFAULT_DAYS;
    const value = Number(match[1]);
    return DAY_CHOICES.includes(value) ? value : DEFAULT_DAYS;
  }

  function totalsFor(byDay) {
    const totals = { requests: 0, bytes: 0, kinds: {} };
    for (const kind of KIND_ORDER) totals.kinds[kind] = { requests: 0, bytes: 0 };
    for (const row of byDay || []) {
      totals.requests += row.requests || 0;
      totals.bytes += row.bytes || 0;
      const kind = totals.kinds[row.kind];
      if (kind) { kind.requests += row.requests || 0; kind.bytes += row.bytes || 0; }
    }
    return totals;
  }

  function dailySeries(byDay, windowDays) {
    // One slot per day in the window, zero-filled, so quiet days show as gaps
    // in traffic instead of disappearing from the axis.
    const byDate = new Map();
    for (const row of byDay || []) {
      let slot = byDate.get(row.day);
      if (!slot) { slot = {}; byDate.set(row.day, slot); }
      slot[row.kind] = { requests: row.requests || 0, bytes: row.bytes || 0 };
    }
    const series = [];
    for (let i = windowDays - 1; i >= 0; i -= 1) {
      const day = isoDaysAgo(i);
      series.push({ day, kinds: byDate.get(day) || {} });
    }
    return series;
  }

  function renderCards(totals) {
    const wrap = $('#usageCards');
    if (!wrap) return;
    wrap.replaceChildren();
    const cards = [
      { kicker: 'Requests', value: totals.requests.toLocaleString(), sub: 'all kinds in range' },
      { kicker: 'Traffic', value: humanBytes(totals.bytes), sub: 'bytes served in range' },
    ];
    for (const kind of KIND_ORDER) {
      const meta = KIND_META[kind];
      const stats = totals.kinds[kind];
      cards.push({
        kicker: meta.label,
        value: stats.requests.toLocaleString(),
        sub: humanBytes(stats.bytes),
        color: meta.color,
      });
    }
    for (const card of cards) {
      const node = create('div', 'usage-card');
      if (card.color) node.style.setProperty('--usage-card-mark', card.color);
      const kicker = create('p', 'usage-card-kicker');
      kicker.textContent = card.kicker;
      const value = create('p', 'usage-card-value');
      value.textContent = card.value;
      const sub = create('p', 'usage-card-sub');
      sub.textContent = card.sub;
      node.append(kicker, value, sub);
      wrap.append(node);
    }
  }

  function renderChart(series) {
    const svg = $('#usageChart');
    const legend = $('#usageLegend');
    if (!svg || !legend) return;
    const width = 820;
    const height = 240;
    const margin = { top: 16, right: 12, bottom: 28, left: 64 };
    const plotWidth = width - margin.left - margin.right;
    const plotHeight = height - margin.top - margin.bottom;
    const ns = 'http://www.w3.org/2000/svg';
    svg.replaceChildren();
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);

    const maxValue = Math.max(1, ...series.map(day =>
      KIND_ORDER.reduce((sum, kind) => sum + (day.kinds[kind]?.bytes || 0), 0)));
    const scale = value => (value / maxValue) * plotHeight;
    const slot = plotWidth / Math.max(1, series.length);
    const barWidth = Math.max(2, slot * 0.62);

    // Y axis: four humanized gridlines.
    for (let i = 0; i <= 4; i += 1) {
      const y = margin.top + plotHeight - (plotHeight * i) / 4;
      const line = document.createElementNS(ns, 'line');
      line.setAttribute('x1', margin.left);
      line.setAttribute('x2', width - margin.right);
      line.setAttribute('y1', y);
      line.setAttribute('y2', y);
      line.setAttribute('class', 'usage-gridline');
      svg.append(line);
      const label = document.createElementNS(ns, 'text');
      label.setAttribute('x', margin.left - 8);
      label.setAttribute('y', y + 4);
      label.setAttribute('class', 'usage-axis-label');
      label.setAttribute('text-anchor', 'end');
      label.textContent = humanBytes((maxValue * i) / 4);
      svg.append(label);
    }

    // X labels: enough room for roughly every nth day.
    const labelEvery = Math.max(1, Math.ceil(series.length / 12));
    series.forEach((day, index) => {
      const xCenter = margin.left + slot * (index + 0.5);
      let stacked = 0;
      for (const kind of KIND_ORDER) {
        const entry = day.kinds[kind];
        if (!entry || !entry.bytes) continue;
        const barHeight = scale(entry.bytes);
        const rect = document.createElementNS(ns, 'rect');
        rect.setAttribute('x', xCenter - barWidth / 2);
        rect.setAttribute('y', margin.top + plotHeight - stacked - barHeight);
        rect.setAttribute('width', barWidth);
        rect.setAttribute('height', Math.max(barHeight, 0.5));
        rect.setAttribute('class', `usage-bar usage-bar-${kind}`);
        const title = document.createElementNS(ns, 'title');
        title.textContent = `${day.day} · ${KIND_META[kind].label}: ${entry.requests.toLocaleString()} req, ${humanBytes(entry.bytes)}`;
        rect.append(title);
        svg.append(rect);
        stacked += barHeight;
      }
      if (index % labelEvery === 0 || index === series.length - 1) {
        const label = document.createElementNS(ns, 'text');
        label.setAttribute('x', xCenter);
        label.setAttribute('y', height - 8);
        label.setAttribute('class', 'usage-axis-label');
        label.setAttribute('text-anchor', 'middle');
        label.textContent = day.day.slice(5);
        svg.append(label);
      }
    });

    legend.replaceChildren();
    for (const kind of KIND_ORDER) {
      const item = create('span', 'usage-legend-item');
      const chip = create('span', 'usage-chip');
      chip.style.setProperty('background', KIND_META[kind].color);
      chip.setAttribute('aria-hidden', 'true');
      const text = create('span');
      text.textContent = KIND_META[kind].label;
      item.append(chip, text);
      legend.append(item);
    }
  }

  function renderClients(byClient) {
    const wrap = $('#usageClientsWrap');
    const body = $('#usageClients');
    if (!wrap || !body) return;
    const rows = byClient || [];
    body.replaceChildren();
    setHidden(wrap, rows.length === 0);
    for (const row of rows) {
      const tr = document.createElement('tr');
      const client = document.createElement('td');
      client.textContent = row.client_ip;
      const requests = document.createElement('td');
      requests.textContent = (row.requests || 0).toLocaleString();
      const bytesCell = document.createElement('td');
      bytesCell.textContent = humanBytes(row.bytes);
      tr.append(client, requests, bytesCell);
      body.append(tr);
    }
  }

  function render(data) {
    const windowDays = Number(data?.days) || days;
    const totals = totalsFor(data?.by_day);
    renderCards(totals);
    renderChart(dailySeries(data?.by_day, windowDays));
    renderClients(data?.by_client);
  }

  async function load({ silent } = {}) {
    const current = ++loadSeq;
    const feedback = $('#usageFeedback');
    if (!silent && feedback) setText(feedback, 'Loading usage…');
    try {
      const data = await getJson(`/admin/usage/summary?days=${days}`);
      if (current !== loadSeq) return;
      render(data);
      if (feedback) setText(feedback, `Showing the last ${days} days. Updated ${new Date().toLocaleTimeString()}.`);
    } catch (error) {
      if (current !== loadSeq) return;
      if (feedback) setText(feedback, `Could not load usage. ${error.message}`);
    }
  }

  function sync(route) {
    active = route === 'usage';
    if (!active) { loadSeq += 1; return; }
    days = readDaysFromHash();
    const select = $('#usageDays');
    if (select) select.value = String(days);
    void load();
  }

  $('#usageDays')?.addEventListener('change', event => {
    days = Number(event.target.value) || DEFAULT_DAYS;
    const hash = `#usage?days=${days}`;
    if (location.hash !== hash) history.replaceState({}, '', hash);
    void load();
  });
  $('#usageRefresh')?.addEventListener('click', () => void load());
  document.addEventListener('adminv2:navigate', event => sync(event.detail?.route));
  sync(location.hash.replace(/^#\/?/, '').split(/[/?]/)[0]);
})();
