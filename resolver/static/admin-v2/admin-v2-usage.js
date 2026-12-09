(() => {
  'use strict';
  // Usage section: resolver traffic cards, stacked daily/hourly charts, the
  // hour-of-day pattern, per-kind client splits, top videos and failures.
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

  function compactStamp(value) {
    // Postgres text timestamps look like "2026-12-09 14:23:11.5+00".
    const text = String(value || '');
    if (text.length < 16) return text || '—';
    return text.slice(0, 16);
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

  function renderCards(totals, errors) {
    const wrap = $('#usageCards');
    if (!wrap) return;
    wrap.replaceChildren();
    const failed = (errors || []).reduce((sum, row) => sum + (row.requests || 0), 0);
    const cards = [
      { kicker: 'Requests', value: totals.requests.toLocaleString(), sub: 'all kinds in range' },
      { kicker: 'Traffic', value: humanBytes(totals.bytes), sub: 'bytes served in range' },
      { kicker: 'Failed', value: failed.toLocaleString(), sub: 'status 3xx/4xx/5xx' },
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
      const kicker = create('p', 'usage-card-kicker', card.kicker);
      const value = create('p', 'usage-card-value', card.value);
      const sub = create('p', 'usage-card-sub', card.sub);
      node.append(kicker, value, sub);
      wrap.append(node);
    }
  }

  function renderLegends() {
    for (const legend of document.querySelectorAll('[data-usage-legend]')) {
      legend.replaceChildren();
      for (const kind of KIND_ORDER) {
        const item = create('span', 'usage-legend-item');
        const chip = create('span', 'usage-chip');
        chip.style.setProperty('background', KIND_META[kind].color);
        chip.setAttribute('aria-hidden', 'true');
        item.append(chip, create('span', null, KIND_META[kind].label));
        legend.append(item);
      }
    }
  }

  // One stacked-bar chart for many series: slots carry per-kind request and
  // byte counts, labels come from a formatter, gaps stay at zero height.
  function renderStackedChart(svg, slots, labelOf, labelEvery) {
    if (!svg) return;
    const width = 820;
    const height = Number((svg.getAttribute('viewBox') || '0 0 820 240').split(' ')[3]) || 240;
    const margin = { top: 14, right: 12, bottom: 26, left: 64 };
    const plotWidth = width - margin.left - margin.right;
    const plotHeight = height - margin.top - margin.bottom;
    const ns = 'http://www.w3.org/2000/svg';
    svg.replaceChildren();
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);

    const maxValue = Math.max(1, ...slots.map(slot =>
      KIND_ORDER.reduce((sum, kind) => sum + (slot.kinds[kind]?.bytes || 0), 0)));
    const scale = value => (value / maxValue) * plotHeight;
    const slotWidth = plotWidth / Math.max(1, slots.length);
    const barWidth = Math.max(2, slotWidth * 0.62);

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

    slots.forEach((slot, index) => {
      const xCenter = margin.left + slotWidth * (index + 0.5);
      let stacked = 0;
      for (const kind of KIND_ORDER) {
        const entry = slot.kinds[kind];
        if (!entry || !entry.bytes) continue;
        const barHeight = scale(entry.bytes);
        const rect = document.createElementNS(ns, 'rect');
        rect.setAttribute('x', xCenter - barWidth / 2);
        rect.setAttribute('y', margin.top + plotHeight - stacked - barHeight);
        rect.setAttribute('width', barWidth);
        rect.setAttribute('height', Math.max(barHeight, 0.5));
        rect.setAttribute('class', `usage-bar usage-bar-${kind}`);
        const title = document.createElementNS(ns, 'title');
        title.textContent = `${slot.label} · ${KIND_META[kind].label}: ${entry.requests.toLocaleString()} req, ${humanBytes(entry.bytes)}`;
        rect.append(title);
        svg.append(rect);
        stacked += barHeight;
      }
      const every = labelEvery || Math.max(1, Math.ceil(slots.length / 12));
      if (index % every === 0 || index === slots.length - 1) {
        const label = document.createElementNS(ns, 'text');
        label.setAttribute('x', xCenter);
        label.setAttribute('y', height - 8);
        label.setAttribute('class', 'usage-axis-label');
        label.setAttribute('text-anchor', 'middle');
        label.textContent = labelOf(slot, index);
        svg.append(label);
      }
    });
  }

  function dailySlots(byDay, windowDays) {
    const byDate = new Map();
    for (const row of byDay || []) {
      let slot = byDate.get(row.day);
      if (!slot) { slot = {}; byDate.set(row.day, slot); }
      slot[row.kind] = { requests: row.requests || 0, bytes: row.bytes || 0 };
    }
    const slots = [];
    for (let i = windowDays - 1; i >= 0; i -= 1) {
      const day = isoDaysAgo(i);
      slots.push({ label: day, kinds: byDate.get(day) || {} });
    }
    return slots;
  }

  function hourlySlots(byHour) {
    const byKey = new Map();
    for (const row of byHour || []) {
      let slot = byKey.get(row.hour);
      if (!slot) { slot = {}; byKey.set(row.hour, slot); }
      slot[row.kind] = { requests: row.requests || 0, bytes: row.bytes || 0 };
    }
    const slots = [];
    const now = new Date();
    for (let i = 47; i >= 0; i -= 1) {
      const stamp = new Date(now.getTime() - i * 3600 * 1000);
      const day = stamp.toISOString().slice(0, 10);
      const hour = String(stamp.getUTCHours()).padStart(2, '0');
      const key = `${day}T${hour}`;
      const entry = byKey.get(key) || {};
      slots.push({
        label: `${day.slice(5)} ${hour}:00`,
        kinds: entry,
      });
    }
    return slots;
  }

  function hourOfDaySlots(hourOfDay) {
    const byHour = new Map();
    for (const row of hourOfDay || []) {
      let slot = byHour.get(row.hour);
      if (!slot) { slot = {}; byHour.set(row.hour, slot); }
      slot[row.kind] = { requests: row.requests || 0, bytes: row.bytes || 0 };
    }
    const slots = [];
    for (let hour = 0; hour < 24; hour += 1) {
      slots.push({ label: `${String(hour).padStart(2, '0')}:00`, kinds: byHour.get(hour) || {} });
    }
    return slots;
  }

  function kindCell(entry) {
    if (!entry) return '—';
    return `${entry.requests.toLocaleString()} · ${humanBytes(entry.bytes)}`;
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
      tr.append(client);
      for (const kind of KIND_ORDER) {
        const cell = document.createElement('td');
        cell.textContent = kindCell(row.kinds?.[kind]);
        tr.append(cell);
      }
      const total = document.createElement('td');
      total.textContent = `${row.requests.toLocaleString()} · ${humanBytes(row.bytes)}`;
      const last = document.createElement('td');
      last.textContent = compactStamp(row.last_seen);
      tr.append(total, last);
      body.append(tr);
    }
  }

  function renderVideos(byVideo) {
    const wrap = $('#usageVideosWrap');
    const body = $('#usageVideos');
    if (!wrap || !body) return;
    const rows = byVideo || [];
    body.replaceChildren();
    setHidden(wrap, rows.length === 0);
    for (const row of rows) {
      const tr = document.createElement('tr');
      const video = document.createElement('td');
      video.textContent = row.title || row.video_id;
      video.title = row.video_id;
      const requests = document.createElement('td');
      requests.textContent = (row.requests || 0).toLocaleString();
      const traffic = document.createElement('td');
      traffic.textContent = humanBytes(row.bytes);
      const last = document.createElement('td');
      last.textContent = compactStamp(row.last_seen);
      tr.append(video, requests, traffic, last);
      body.append(tr);
    }
  }

  function renderErrors(errors) {
    const wrap = $('#usageErrorsWrap');
    const body = $('#usageErrors');
    if (!wrap || !body) return;
    const rows = errors || [];
    body.replaceChildren();
    setHidden(wrap, rows.length === 0);
    for (const row of rows) {
      const tr = document.createElement('tr');
      const status = document.createElement('td');
      status.textContent = row.status;
      const requests = document.createElement('td');
      requests.textContent = (row.requests || 0).toLocaleString();
      tr.append(status, requests);
      body.append(tr);
    }
  }

  function render(data) {
    const windowDays = Number(data?.days) || days;
    const totals = totalsFor(data?.by_day);
    renderCards(totals, data?.errors);
    renderLegends();
    renderStackedChart($('#usageChart'), dailySlots(data?.by_day, windowDays),
      slot => slot.label.slice(5));
    renderStackedChart($('#usageHourlyChart'), hourlySlots(data?.by_hour),
      slot => slot.label, 6);
    renderStackedChart($('#usageHourOfDayChart'), hourOfDaySlots(data?.hour_of_day),
      slot => slot.label, 3);
    renderClients(data?.by_client);
    renderVideos(data?.by_video);
    renderErrors(data?.errors);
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
