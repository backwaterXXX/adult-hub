(() => {
  'use strict';
  // Usage section: main traffic indicators, a compact per-kind strip, three
  // stacked charts, an activity heatmap and the client, video and failure
  // tables. All fed by /admin/usage/summary.
  const AV = window.AdminV2;
  const { $, create, getJson, setText } = AV;

  const KIND_ORDER = ['playback', 'prewarm', 'scan'];
  // A prewarm event is the 202 receipt only; the warming transfer bypasses
  // usage recording, so its byte count is structurally zero and stays hidden.
  // `qualifier` is the honest caveat shown wherever a kind is named, because the
  // server labels a transfer by what the client declared, never by what it was.
  const KIND_META = {
    playback: {
      label: 'Playback', color: 'var(--usage-playback)',
      qualifier: 'Only requests the player declared as playback.',
    },
    prewarm: {
      label: 'Prewarm', color: 'var(--usage-prewarm)', bytes: false,
      qualifier: 'Accepted prewarm requests. The warmed bytes are not recorded, so no traffic is shown.',
    },
    scan: {
      label: 'Scans / undeclared', color: 'var(--usage-scan)',
      qualifier: 'Internal scanner traffic plus any transfer no player declared as playback. '
        + 'Not a play count: a viewer on a client that does not declare usage appears here.',
    },
  };
  // A metric whose source cannot tell two kinds of request apart, or that only
  // covers clients that report it, is labelled instead of quietly averaged in.
  const UNCERTAIN = {
    platform: 'Player type is inferred from the user agent, so it is a guess and never a device count.',
    identity: 'A client without a paired device identity is grouped by address and user agent, '
      + 'so one household can appear as several clients.',
    retained: 'Per-request detail is kept for 14 days; older days come from daily totals, '
      + 'which carry no per-client identity.',
  };
  const DAY_CHOICES = [7, 14, 30, 90, 365, 3650];
  const DEFAULT_DAYS = 14;
  const WEEKDAY_LABELS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

  let active = false;
  let loadSeq = 0;
  let days = DEFAULT_DAYS;
  let includeInternal = false;
  let userFilter = '';
  let platformFilter = '';
  let channelFilter = '';
  let metric = 'bytes';
  let hiddenChartKinds = new Set();
  let lastData = null;
  let resizeFrame = null;
  const tableSorts = {
    clients: { key: 'total', direction: 'desc', applied: false },
    videos: { key: 'bytes', direction: 'desc', applied: false },
    channels: { key: 'bytes', direction: 'desc', applied: false },
    errors: { key: 'requests', direction: 'desc', applied: false },
    quality: { key: 'sessions', direction: 'desc', applied: false },
  };
  const sortDefaults = {
    client: 'asc', playback: 'desc', prewarm: 'desc', total: 'desc', lastSeen: 'desc',
    video: 'asc', requests: 'desc', bytes: 'desc', channel: 'asc',
    status: 'asc', kind: 'asc', reason: 'asc',
    device: 'asc', sessions: 'desc', firstFrame: 'asc', rebuffer: 'desc',
    seek: 'desc', instant: 'desc', dropped: 'desc',
  };

  function timestampSortValue(value) {
    if (!value) return null;
    const text = String(value).replace(' ', 'T').replace(/([+-]\d{2})$/, '$1:00');
    const parsed = Date.parse(text);
    return Number.isNaN(parsed) ? text : parsed;
  }

  function usageSortValue(table, row, key) {
    if (table === 'clients') {
      if (key === 'client') return [row.username, row.user_agent, row.client_ip].filter(Boolean).join(' ');
      if (key === 'playback') return row.kinds?.playback?.bytes || 0;
      if (key === 'prewarm') return row.kinds?.prewarm?.requests || 0;
      if (key === 'total') return row.bytes || 0;
      if (key === 'lastSeen') return timestampSortValue(row.last_seen);
    }
    if (table === 'videos') {
      if (key === 'video') return row.title || row.video_id || '';
      if (key === 'lastSeen') return timestampSortValue(row.last_seen);
    }
    if (table === 'channels' && key === 'channel') return row.channel || '';
    if (table === 'errors') {
      if (key === 'kind') return KIND_META[row.kind]?.label || row.kind || '';
      if (key === 'reason') return row.reason || '';
    }
    if (table === 'quality') {
      if (key === 'device') return row.device || '';
      if (key === 'sessions') return row.sessions || 0;
      if (key === 'firstFrame') return row.first_frame_p50_ms;
      if (key === 'rebuffer') return row.rebuffer_count || 0;
      if (key === 'seek') return row.seek_resume_count || 0;
      if (key === 'instant') return row.seek_instant_count || 0;
      if (key === 'dropped') return row.dropped_frames || 0;
    }
    return row[key];
  }

  function sortUsageRows(table, rows) {
    const state = tableSorts[table];
    if (!state.applied) return [...(rows || [])];
    const direction = state.direction === 'asc' ? 1 : -1;
    return [...(rows || [])].sort((left, right) => {
      const a = usageSortValue(table, left, state.key);
      const b = usageSortValue(table, right, state.key);
      if (a == null || a === '') return b == null || b === '' ? 0 : 1;
      if (b == null || b === '') return -1;
      const result = typeof a === 'number' && typeof b === 'number'
        ? a - b
        : String(a).localeCompare(String(b), undefined, { numeric: true, sensitivity: 'base' });
      return result * direction;
    });
  }

  function updateTableSortHeaders() {
    for (const button of document.querySelectorAll('[data-usage-sort]')) {
      const [table, key] = button.dataset.usageSort.split(':');
      const state = tableSorts[table];
      const activeSort = state?.key === key;
      const header = button.closest('th');
      if (header) header.setAttribute('aria-sort', activeSort
        ? (state.direction === 'asc' ? 'ascending' : 'descending') : 'none');
      const indicator = button.querySelector('.table-sort-indicator');
      if (indicator) indicator.textContent = activeSort
        ? (state.direction === 'asc' ? '↑' : '↓') : '↕';
    }
  }

  function humanBytes(value) {
    const n = Number(value) || 0;
    if (n < 1024) return `${n} B`;
    const units = ['KB', 'MB', 'GB', 'TB', 'PB'];
    let size = n;
    let unit = -1;
    while (size >= 1024 && unit < units.length - 1) { size /= 1024; unit += 1; }
    return `${size >= 100 ? Math.round(size) : (Math.round(size * 10) / 10)} ${units[unit]}`;
  }

  function humanDuration(ms) {
    const n = Number(ms) || 0;
    if (n < 1000) return `${Math.round(n)} ms`;
    return `${Math.round(n / 100) / 10} s`;
  }

  function clockStamp(date = new Date()) {
    const pad = value => String(value).padStart(2, '0');
    return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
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
    const params = new URLSearchParams(location.hash.split('?')[1] || '');
    const value = Number(params.get('days'));
    return DAY_CHOICES.includes(value) ? value : DEFAULT_DAYS;
  }

  function readInternalFromHash() {
    const params = new URLSearchParams(location.hash.split('?')[1] || '');
    return params.get('internal') === '1';
  }

  function readChartFiltersFromHash() {
    const params = new URLSearchParams(location.hash.split('?')[1] || '');
    return {
      user: params.get('user') || '',
      platform: ['tv', 'mobile', 'web', 'desktop', 'other'].includes(params.get('platform'))
        ? params.get('platform') : '',
      channel: params.get('channel') || '',
      metric: params.get('metric') === 'requests' ? 'requests' : 'bytes',
      hiddenKinds: (params.get('hide') || '').split(',').filter(kind => KIND_ORDER.includes(kind)),
    };
  }

  function usageHash() {
    const params = new URLSearchParams({ days: String(days) });
    if (includeInternal) params.set('internal', '1');
    if (userFilter) params.set('user', userFilter);
    if (platformFilter) params.set('platform', platformFilter);
    if (channelFilter) params.set('channel', channelFilter);
    if (metric === 'requests') params.set('metric', metric);
    const hidden = KIND_ORDER.filter(kind => hiddenChartKinds.has(kind));
    if (hidden.length) params.set('hide', hidden.join(','));
    return `#usage?${params}`;
  }

  function shownKinds() {
    return includeInternal ? KIND_ORDER : KIND_ORDER.filter(kind => kind !== 'scan');
  }

  function chartKinds() {
    return shownKinds().filter(kind => !hiddenChartKinds.has(kind));
  }

  function visibleData(data) {
    if (includeInternal || !data) return data;
    const withoutScans = rows => (rows || []).filter(row => row.kind !== 'scan');
    const clientsWithoutScans = (data.by_client || []).map(row => {
      const scan = row.kinds?.scan;
      const kinds = { ...row.kinds };
      delete kinds.scan;
      return {
        ...row,
        kinds,
        requests: Math.max(0, (row.requests || 0) - (scan?.requests || 0)),
        bytes: Math.max(0, (row.bytes || 0) - (scan?.bytes || 0)),
      };
    }).filter(row => row.requests > 0 || row.bytes > 0);
    return {
      ...data,
      by_day: withoutScans(data.by_day),
      by_kind: withoutScans(data.by_kind),
      by_hour: withoutScans(data.by_hour),
      hour_of_day: withoutScans(data.hour_of_day),
      by_client: clientsWithoutScans,
      errors: withoutScans(data.errors),
    };
  }

  function totalsFor(byDay) {
    const totals = { requests: 0, bytes: 0, kinds: {} };
    // `rows` separates "nothing was recorded for this kind" from "the total is
    // zero": an absent series is no data, not an empty one.
    for (const kind of KIND_ORDER) totals.kinds[kind] = { requests: 0, bytes: 0, rows: 0 };
    for (const row of byDay || []) {
      totals.requests += row.requests || 0;
      totals.bytes += row.bytes || 0;
      const kind = totals.kinds[row.kind];
      if (kind) { kind.requests += row.requests || 0; kind.bytes += row.bytes || 0; kind.rows += 1; }
    }
    return totals;
  }

  function renderCards(totals, failed, startTime, quality) {
    const wrap = $('#usageCards');
    if (!wrap) return;
    wrap.replaceChildren();
    const clientStats = {
      requests: totals.kinds.playback.requests + totals.kinds.prewarm.requests,
      rows: totals.kinds.playback.rows + totals.kinds.prewarm.rows,
      bytes: totals.kinds.playback.bytes + totals.kinds.prewarm.bytes,
    };
    const scanStats = totals.kinds.scan;
    const cards = [
      clientStats.rows
        ? {
          kicker: 'Client traffic', value: humanBytes(clientStats.bytes),
          sub: `${clientStats.requests.toLocaleString()} declared playback and prewarm requests`,
        }
        : { kicker: 'Client traffic', value: '—', sub: 'no client traffic recorded in this range' },
      // Scans are shown apart and never folded into a play count.
      ...(includeInternal ? [{
        kicker: 'Scans · not plays',
        value: scanStats.rows ? humanBytes(scanStats.bytes) : '—',
        sub: scanStats.rows
          ? `${scanStats.requests.toLocaleString()} requests · also holds playback nobody declared`
          : 'no scanner or undeclared traffic recorded',
        caveat: KIND_META.scan.qualifier,
      }] : []),
      {
        kicker: 'Stream start',
        value: startTime?.p50 != null ? humanDuration(startTime.p50) : '—',
        sub: startTime?.p95 != null
          ? `p95 ${humanDuration(startTime.p95)} · ${(startTime.samples || 0).toLocaleString()} starts`
          : 'no timed playback starts yet',
        caveat: 'Declared playback only.',
      },
      {
        kicker: 'First frame',
        value: quality?.first_frame_p50_ms != null ? humanDuration(quality.first_frame_p50_ms) : '—',
        sub: quality?.first_frame_p95_ms != null
          ? `p95 ${humanDuration(quality.first_frame_p95_ms)} · ${(quality.started_sessions || 0).toLocaleString()} started`
          : 'no player reports yet',
        caveat: 'Only players that report quality appear; a silent device is missing, not healthy.',
      },
      { kicker: 'Failed', value: failed.toLocaleString(), sub: 'status 4xx/5xx', warning: failed > 0 },
    ];
    for (const card of cards) {
      const node = create('div', 'usage-card');
      if (card.warning) node.classList.add('is-warning');
      node.append(
        create('p', 'usage-card-kicker', card.kicker),
        create('p', 'usage-card-value', card.value),
        create('p', 'usage-card-sub', card.sub),
      );
      if (card.caveat) node.title = card.caveat;
      wrap.append(node);
    }
  }

  function renderKindStrip(totals) {
    const wrap = $('#usageKinds');
    if (!wrap) return;
    wrap.replaceChildren();
    for (const kind of shownKinds()) {
      const meta = KIND_META[kind];
      const stats = totals.kinds[kind];
      const item = create('span', 'usage-kind-item');
      item.title = meta.qualifier;
      const chip = create('span', 'usage-chip');
      chip.style.setProperty('background', meta.color);
      chip.setAttribute('aria-hidden', 'true');
      const numbers = meta.bytes === false
        ? `${stats.requests.toLocaleString()} req`
        : `${stats.requests.toLocaleString()} req · ${humanBytes(stats.bytes)}`;
      item.append(
        chip,
        create('span', 'usage-kind-label', meta.label),
        create('strong', 'usage-kind-numbers', numbers),
      );
      wrap.append(item);
    }
  }

  function renderLegends() {
    for (const legend of document.querySelectorAll('[data-usage-legend]')) {
      legend.replaceChildren();
      for (const kind of shownKinds()) {
        const item = create('button', 'usage-legend-item');
        item.type = 'button';
        item.setAttribute('aria-pressed', String(!hiddenChartKinds.has(kind)));
        item.setAttribute('aria-label', `${KIND_META[kind].label} chart series`);
        item.title = KIND_META[kind].qualifier;
        const chip = create('span', 'usage-chip');
        chip.style.setProperty('background', KIND_META[kind].color);
        chip.setAttribute('aria-hidden', 'true');
        item.append(chip, create('span', null, KIND_META[kind].label));
        item.addEventListener('click', () => {
          if (hiddenChartKinds.has(kind)) hiddenChartKinds.delete(kind);
          else hiddenChartKinds.add(kind);
          const hash = usageHash();
          if (location.hash !== hash) history.replaceState({}, '', hash);
          renderLegends();
          renderCharts();
        });
        legend.append(item);
      }
    }
  }

  function metricValue(value) {
    if (metric === 'requests') {
      return Number(value || 0).toLocaleString(undefined, {
        notation: 'compact', maximumFractionDigits: 1,
      });
    }
    return humanBytes(value);
  }

  function chartWidth(svg, fallback = 820) {
    const host = svg && svg.parentElement;
    try {
      const width = host && typeof host.getBoundingClientRect === 'function'
        ? host.getBoundingClientRect().width : 0;
      return Math.max(300, Math.round(width) || fallback);
    } catch {
      return fallback;
    }
  }

  // One stacked-bar renderer for all charts. The viewBox matches the host's
  // CSS pixels, so 11 px axis text stays 11 px at every container width.
  function renderStackedChart(svg, slots, labelOf, options = {}) {
    if (!svg) return;
    const width = chartWidth(svg, options.fallbackWidth || 820);
    const height = options.height || 240;
    const margin = {
      top: 14,
      right: 12,
      bottom: 26,
      left: width < 480 ? 54 : 64,
    };
    const plotWidth = width - margin.left - margin.right;
    const plotHeight = height - margin.top - margin.bottom;
    const ns = 'http://www.w3.org/2000/svg';
    svg.replaceChildren();
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);

    const metricKey = metric === 'requests' ? 'requests' : 'bytes';
    const maxValue = Math.max(1, ...slots.map(slot =>
      chartKinds().reduce((sum, kind) => sum + (slot.kinds[kind]?.[metricKey] || 0), 0)));
    const scale = value => (value / maxValue) * plotHeight;
    const slotWidth = plotWidth / Math.max(1, slots.length);
    const barWidth = Math.max(0.5, slotWidth * 0.62);

    for (let i = 0; i <= 4; i += 1) {
      const y = margin.top + plotHeight - (plotHeight * i) / 4;
      const line = document.createElementNS(ns, 'line');
      line.setAttribute('x1', margin.left);
      line.setAttribute('x2', width - margin.right);
      line.setAttribute('y1', y);
      line.setAttribute('y2', y);
      line.setAttribute('class', i === 0 ? 'usage-gridline usage-zero' : 'usage-gridline');
      svg.append(line);
      const label = document.createElementNS(ns, 'text');
      label.setAttribute('x', margin.left - 8);
      label.setAttribute('y', y + 4);
      label.setAttribute('class', 'usage-axis-label');
      label.setAttribute('text-anchor', 'end');
      label.textContent = metricValue((maxValue * i) / 4);
      svg.append(label);
    }

    // Print only as many x labels as fit side by side at this width.
    const sampleLabel = String(labelOf(slots[0] || { label: '' }, 0));
    const labelPx = sampleLabel.length * 6 + 8;
    const labelEvery = Math.max(1, Math.ceil(labelPx / slotWidth));
    const printed = [];
    for (let index = 0; index < slots.length; index += labelEvery) printed.push(index);
    const lastIndex = slots.length - 1;
    if (lastIndex % labelEvery !== 0 && lastIndex - printed[printed.length - 1] >= labelEvery) {
      printed.push(lastIndex);
    }

    const printedSet = new Set(printed);
    slots.forEach((slot, index) => {
      const xCenter = margin.left + slotWidth * (index + 0.5);
      let stacked = 0;
      for (const kind of chartKinds()) {
        const entry = slot.kinds[kind];
        const value = entry?.[metricKey] || 0;
        if (!value) continue;
        const barHeight = scale(value);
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
      if (printedSet.has(index)) {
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
    const slots = new Map();
    const daily = windowDays <= 90;
    for (let i = windowDays - 1; i >= 0; i -= 1) {
      const day = isoDaysAgo(i);
      let key = day;
      if (windowDays > 365) key = day.slice(0, 7);
      else if (!daily) {
        const date = new Date(`${day}T00:00:00Z`);
        date.setUTCDate(date.getUTCDate() - (date.getUTCDay() + 6) % 7);
        key = date.toISOString().slice(0, 10);
      }
      if (!slots.has(key)) slots.set(key, { label: key, kinds: {} });
    }
    for (const row of byDay || []) {
      let key = row.day;
      if (windowDays > 365) key = row.day.slice(0, 7);
      else if (!daily) {
        const date = new Date(`${row.day}T00:00:00Z`);
        date.setUTCDate(date.getUTCDate() - (date.getUTCDay() + 6) % 7);
        key = date.toISOString().slice(0, 10);
      }
      const slot = slots.get(key);
      if (!slot) continue;
      const total = slot.kinds[row.kind] || { requests: 0, bytes: 0 };
      total.requests += row.requests || 0;
      total.bytes += row.bytes || 0;
      slot.kinds[row.kind] = total;
    }
    return [...slots.values()];
  }

  function hourlySlots(byHour) {
    const byKey = new Map();
    for (const row of byHour || []) {
      let slot = byKey.get(row.hour);
      if (!slot) { slot = {}; byKey.set(row.hour, slot); }
      const total = slot[row.kind] || { requests: 0, bytes: 0 };
      total.requests += row.requests || 0;
      total.bytes += row.bytes || 0;
      slot[row.kind] = total;
    }
    const slots = [];
    const now = Date.now();
    for (let i = 47; i >= 0; i -= 1) {
      const stamp = new Date(now - i * 3600 * 1000);
      const day = stamp.toISOString().slice(0, 10);
      const hour = String(stamp.getUTCHours()).padStart(2, '0');
      slots.push({
        label: `${day.slice(5)} ${hour}:00`,
        kinds: byKey.get(`${day}T${hour}`) || {},
      });
    }
    return slots;
  }

  function hourOfDaySlots(hourOfDay) {
    const byHour = new Map();
    for (const row of hourOfDay || []) {
      let slot = byHour.get(row.hour);
      if (!slot) { slot = {}; byHour.set(row.hour, slot); }
      const total = slot[row.kind] || { requests: 0, bytes: 0 };
      total.requests += row.requests || 0;
      total.bytes += row.bytes || 0;
      slot[row.kind] = total;
    }
    const slots = [];
    for (let hour = 0; hour < 24; hour += 1) {
      slots.push({ label: `${String(hour).padStart(2, '0')}:00`, kinds: byHour.get(hour) || {} });
    }
    return slots;
  }

  function kindCell(entry, kind) {
    if (!entry) return '—';
    if (KIND_META[kind]?.bytes === false) return entry.requests.toLocaleString();
    return `${entry.requests.toLocaleString()} · ${humanBytes(entry.bytes)}`;
  }

  function renderClients(byClient) {
    const wrap = $('#usageClientsWrap');
    const empty = $('#usageClientsEmpty');
    const body = $('#usageClients');
    if (!wrap || !body || !empty) return;
    const rows = sortUsageRows('clients', byClient);
    body.replaceChildren();
    wrap.hidden = rows.length === 0;
    empty.hidden = rows.length !== 0;
    for (const row of rows) {
      const tr = document.createElement('tr');
      const client = document.createElement('td');
      const agent = row.user_agent || '';
      // The Android apps prefix their UA with the shared app name, so the
      // first segment is the same for the TV and the phone; the identity is
      // the first segment that actually names the client.
      const identity = (agent.split(' · ').filter(Boolean).find(
        (segment) => segment !== 'Adult Hub TV') || agent) || 'Unknown device';
      client.textContent = [row.username, identity, row.client_ip].filter(Boolean).join(' · ');
      tr.append(client);
      for (const kind of ['playback', 'prewarm']) {
        const cell = document.createElement('td');
        cell.className = 'numeric';
        cell.textContent = kindCell(row.kinds?.[kind], kind);
        tr.append(cell);
      }
      const total = document.createElement('td');
      total.className = 'numeric';
      total.textContent = `${row.requests.toLocaleString()} · ${humanBytes(row.bytes)}`;
      const last = document.createElement('td');
      last.textContent = compactStamp(row.last_seen);
      tr.append(total, last);
      body.append(tr);
    }
  }

  function renderVideos(byVideo) {
    const wrap = $('#usageVideosWrap');
    const empty = $('#usageVideosEmpty');
    const body = $('#usageVideos');
    if (!wrap || !body || !empty) return;
    const rows = sortUsageRows('videos', byVideo);
    body.replaceChildren();
    wrap.hidden = rows.length === 0;
    empty.hidden = rows.length !== 0;
    for (const row of rows) {
      const tr = document.createElement('tr');
      const video = document.createElement('td');
      video.className = 'usage-video-title';
      // The full title stays in the cell and wraps, so it is reachable by
      // keyboard and touch as well as hover.
      video.textContent = row.title || row.video_id;
      video.title = row.video_id;
      const requests = document.createElement('td');
      requests.className = 'numeric';
      requests.textContent = (row.requests || 0).toLocaleString();
      const traffic = document.createElement('td');
      traffic.className = 'numeric';
      traffic.textContent = humanBytes(row.bytes);
      const last = document.createElement('td');
      last.textContent = compactStamp(row.last_seen);
      tr.append(video, requests, traffic, last);
      body.append(tr);
    }
  }

  function renderChannels(byChannel) {
    const wrap = $('#usageChannelsWrap');
    const empty = $('#usageChannelsEmpty');
    const body = $('#usageChannels');
    if (!wrap || !body || !empty) return;
    const rows = sortUsageRows('channels', byChannel);
    body.replaceChildren();
    wrap.hidden = rows.length === 0;
    empty.hidden = rows.length !== 0;
    for (const row of rows) {
      const tr = document.createElement('tr');
      const channel = document.createElement('td');
      channel.className = 'usage-channel-name';
      channel.textContent = row.channel || 'unknown';
      channel.title = channel.textContent;
      const requests = document.createElement('td');
      requests.className = 'numeric';
      requests.textContent = (row.requests || 0).toLocaleString();
      const traffic = document.createElement('td');
      traffic.className = 'numeric';
      traffic.textContent = humanBytes(row.bytes || 0);
      tr.append(channel, requests, traffic);
      body.append(tr);
    }
  }

  function renderErrors(errors) {
    const wrap = $('#usageErrorsWrap');
    const empty = $('#usageErrorsEmpty');
    const body = $('#usageErrors');
    if (!wrap || !body || !empty) return;
    const rows = sortUsageRows('errors', errors);
    body.replaceChildren();
    wrap.hidden = rows.length === 0;
    empty.hidden = rows.length !== 0;
    for (const row of rows) {
      const tr = document.createElement('tr');
      const status = document.createElement('td');
      status.textContent = row.status;
      const kind = document.createElement('td');
      kind.textContent = KIND_META[row.kind]?.label || row.kind || 'Unknown';
      const reason = document.createElement('td');
      reason.className = 'usage-error-reason';
      reason.textContent = row.reason || 'unknown';
      reason.title = reason.textContent;
      const requests = document.createElement('td');
      requests.className = 'numeric';
      requests.textContent = (row.requests || 0).toLocaleString();
      tr.append(status, kind, reason, requests);
      body.append(tr);
    }
  }

  function renderQuality(rows) {
    const wrap = $('#usageQualityWrap');
    const empty = $('#usageQualityEmpty');
    const body = $('#usageQuality');
    if (!wrap || !body || !empty) return;
    const data = sortUsageRows('quality', rows);
    body.replaceChildren();
    wrap.hidden = data.length === 0;
    empty.hidden = data.length !== 0;
    for (const row of data) {
      const tr = document.createElement('tr');
      const device = document.createElement('td');
      device.textContent = row.device || 'Unknown device';
      device.title = device.textContent;
      const sessions = document.createElement('td');
      sessions.className = 'numeric';
      sessions.textContent = `${(row.started_sessions || 0).toLocaleString()} / ${(row.sessions || 0).toLocaleString()}`;
      const firstFrame = document.createElement('td');
      firstFrame.className = 'numeric';
      firstFrame.textContent = row.first_frame_p50_ms == null
        ? '—' : `${humanDuration(row.first_frame_p50_ms)} / ${humanDuration(row.first_frame_p95_ms)}`;
      const rebuffers = document.createElement('td');
      rebuffers.className = 'numeric';
      rebuffers.textContent = `${(row.rebuffer_count || 0).toLocaleString()} · ${humanDuration(row.rebuffer_duration_ms)}`;
      const seek = document.createElement('td');
      seek.className = 'numeric';
      seek.textContent = `${(row.seek_resume_count || 0).toLocaleString()} · ${row.seek_resume_avg_ms == null ? '—' : humanDuration(row.seek_resume_avg_ms)}`;
      const instant = document.createElement('td');
      instant.className = 'numeric';
      instant.textContent = (row.seek_instant_count || 0).toLocaleString();
      const dropped = document.createElement('td');
      dropped.className = 'numeric';
      dropped.textContent = (row.dropped_frames || 0).toLocaleString();
      tr.append(device, sessions, firstFrame, rebuffers, seek, instant, dropped);
      body.append(tr);
    }
  }

  const stale = Symbol('stale');

  async function fetchWithRetry(current, attempt = 0) {
    const url = `/admin/usage/summary?days=${days}${includeInternal ? '&internal=1' : ''}`;
    try {
      return await getJson(url);
    } catch (error) {
      if (current !== loadSeq) return stale;
      if (attempt === 0) {
        await new Promise(resolve => setTimeout(resolve, 800));
        if (current !== loadSeq) return stale;
        return fetchWithRetry(current, 1);
      }
      throw error;
    }
  }

  function renderWeekdayHourHeatmap(rows, retainedDays, scope) {
    const grid = $('#usageHeatmap');
    if (!grid) return;
    const totals = new Map();
    const metricKey = metric === 'requests' ? 'requests' : 'bytes';
    const kinds = new Set(chartKinds());
    for (const row of rows || []) {
      if (!kinds.has(row.kind)) continue;
      const key = `${row.weekday}:${row.hour}`;
      const total = totals.get(key) || { requests: 0, bytes: 0 };
      total.requests += row.requests || 0;
      total.bytes += row.bytes || 0;
      totals.set(key, total);
    }
    const maxValue = Math.max(0, ...[...totals.values()].map(item => item[metricKey]));
    grid.replaceChildren();

    const header = document.createElement('div');
    header.setAttribute('role', 'row');
    const utc = document.createElement('div');
    utc.className = 'usage-heatmap-axis usage-heatmap-weekday';
    utc.setAttribute('role', 'columnheader');
    utc.textContent = 'UTC';
    header.append(utc);
    for (let hour = 0; hour < 24; hour += 1) {
      const label = document.createElement('div');
      label.className = 'usage-heatmap-axis';
      label.setAttribute('role', 'columnheader');
      label.textContent = String(hour).padStart(2, '0');
      header.append(label);
    }
    grid.append(header);

    for (let weekday = 1; weekday <= 7; weekday += 1) {
      const row = document.createElement('div');
      row.setAttribute('role', 'row');
      const label = document.createElement('div');
      label.className = 'usage-heatmap-axis usage-heatmap-weekday';
      label.setAttribute('role', 'rowheader');
      label.textContent = WEEKDAY_LABELS[weekday - 1];
      row.append(label);
      for (let hour = 0; hour < 24; hour += 1) {
        const total = totals.get(`${weekday}:${hour}`) || { requests: 0, bytes: 0 };
        const value = total[metricKey];
        const level = maxValue > 0 && value > 0
          ? Math.max(7, Math.round(Math.sqrt(value / maxValue) * 100)) : 0;
        const cell = document.createElement('div');
        cell.className = 'usage-heat-cell';
        cell.setAttribute('role', 'gridcell');
        cell.style.setProperty('--heat-level', `${level}%`);
        const description = `${WEEKDAY_LABELS[weekday - 1]} ${String(hour).padStart(2, '0')}:00–${String((hour + 1) % 24).padStart(2, '0')}:00 UTC · ${total.requests.toLocaleString()} requests · ${humanBytes(total.bytes)}`;
        cell.setAttribute('aria-label', description);
        cell.title = description;
        row.append(cell);
      }
      grid.append(row);
    }

    const note = $('#usageHeatmapNote');
    if (note) {
      const period = retainedDays === 1 ? 'last day' : `last ${retainedDays} days`;
      note.textContent = `Recent events from the ${period}; intensity shows ${metric === 'requests' ? 'requests' : 'transfer'} in UTC.${scope}`;
    }
  }

  function renderCharts() {
    if (!lastData) return;
    const data = lastData;
    const chartData = data.charts || data;
    const filteredRows = rows => (rows || []).filter(row =>
      (includeInternal || row.kind !== 'scan')
      && (!userFilter || (row.username || '') === userFilter)
      && (!platformFilter || row.platform === platformFilter)
      && (!channelFilter || row.channel === channelFilter));
    const windowDays = Number(data.days) || days;
    const filters = [
      userFilter,
      platformFilter && $('#usagePlatform option:checked')?.textContent,
      channelFilter && $('#usageChannel option:checked')?.textContent,
    ]
      .filter(Boolean);
    const scope = filters.length ? ` · ${filters.join(' · ')}` : '';
    const chartTitle = $('#usageDailyTitle');
    const note = chartTitle?.querySelector('.usage-chart-note');
    if (note) {
      const step = windowDays > 365 ? 'per month' : windowDays > 90 ? 'per week' : 'per day';
      note.textContent = `${metric === 'requests' ? 'Requests' : 'Bytes'} ${step}.${scope}`;
    }
    const hourlyNote = $('#usageHourlyTitle')?.querySelector('.usage-chart-note');
    if (hourlyNote) hourlyNote.textContent = `${metric === 'requests' ? 'Requests' : 'Bytes'} in a fixed rolling window of 48 hours.${scope}`;
    const hourOfDayNote = $('#usageHourOfDayTitle')?.querySelector('.usage-chart-note');
    if (hourOfDayNote) hourOfDayNote.textContent = `${metric === 'requests' ? 'Requests' : 'Bytes'} from retained days in the selected range, by hour of day, UTC.${scope}`;
    renderWeekdayHourHeatmap(filteredRows(chartData.weekday_hour),
      Number(data.heatmap_days) || Math.min(windowDays, 14), scope);
    renderStackedChart($('#usageChart'), dailySlots(filteredRows(chartData.by_day), windowDays),
      slot => windowDays > 365 ? slot.label : slot.label.slice(5), { height: 260 });
    renderStackedChart($('#usageHourlyChart'), hourlySlots(filteredRows(chartData.by_hour)),
      slot => slot.label, { height: 200 });
    renderStackedChart($('#usageHourOfDayChart'), hourOfDaySlots(filteredRows(chartData.hour_of_day)),
      slot => slot.label, { height: 200 });
  }

  function renderUserFilter(data) {
    const select = $('#usageUser');
    if (!select) return;
    const users = [...new Set(data?.chart_users || [])].sort((a, b) => a.localeCompare(b));
    if (userFilter && !users.includes(userFilter)) users.push(userFilter);
    const allUsers = document.createElement('option');
    allUsers.value = '';
    allUsers.textContent = 'All users';
    select.replaceChildren(allUsers);
    for (const username of users) {
      const option = document.createElement('option');
      option.value = username;
      option.textContent = username === userFilter && !data?.chart_users?.includes(username)
        ? `${username} (no recent data)` : username;
      select.append(option);
    }
    select.value = userFilter;
  }

  function renderChannelFilter(data) {
    const select = $('#usageChannel');
    if (!select) return;
    const channels = [...new Set(data?.chart_channels || [])].sort((a, b) => a.localeCompare(b));
    if (channelFilter && !channels.includes(channelFilter)) channels.push(channelFilter);
    const allChannels = document.createElement('option');
    allChannels.value = '';
    allChannels.textContent = 'All channels';
    select.replaceChildren(allChannels);
    for (const channel of channels) {
      const option = document.createElement('option');
      option.value = channel;
      option.textContent = channel === channelFilter && !data?.chart_channels?.includes(channel)
        ? `${channel} (no recent data)` : channel;
      select.append(option);
    }
    select.value = channelFilter;
  }

  // Every claim this screen cannot support is stated in the open, in English,
  // rather than hidden behind a number that looks exact.
  function renderCaveats(data) {
    const note = $('#usageCaveats');
    if (!note) return;
    const qualityDays = Number(data?.quality_days) || 14;
    const lines = [
      'Playback counts only requests a player declared as playback; a viewer on a client '
        + 'that does not declare it is recorded as a scan, never as a play.',
      `Scanner and undeclared traffic is hidden by default and kept apart from every play figure${
        includeInternal ? ' — it is shown now, labelled separately' : ''}.`,
      UNCERTAIN.platform,
      UNCERTAIN.identity,
      UNCERTAIN.retained,
      `Player reports cover the last ${qualityDays} days and only devices that report; `
        + 'a missing value is no data, not a zero.',
    ];
    note.textContent = lines.join(' ');
  }

  function render(data) {
    lastData = data;
    renderUserFilter(data);
    renderChannelFilter(data);
    renderCaveats(data);
    const visible = visibleData(data);
    const totals = totalsFor(visible?.by_day);
    const failed = (visible?.errors || []).reduce((sum, row) => sum + (row.requests || 0), 0);
    renderCards(totals, failed, visible?.start_time, visible?.quality_summary);
    renderKindStrip(totals);
    renderLegends();
    renderCharts();
    renderClients(visible?.by_client);
    renderVideos(visible?.by_video);
    renderChannels(visible?.by_channel);
    renderErrors(visible?.errors);
    renderQuality(visible?.quality_by_device);
    updateTableSortHeaders();
  }

  $('#usageView')?.addEventListener('click', event => {
    const button = event.target.closest?.('[data-usage-sort]');
    if (!button) return;
    const [table, key] = button.dataset.usageSort.split(':');
    const state = tableSorts[table];
    if (!state || !sortDefaults[key]) return;
    if (state.key === key) {
      state.direction = state.direction === 'asc' ? 'desc' : 'asc';
    } else {
      state.key = key;
      state.direction = sortDefaults[key];
    }
    state.applied = true;
    if (!lastData) return;
    const visible = visibleData(lastData);
    if (table === 'clients') renderClients(visible?.by_client);
    else if (table === 'videos') renderVideos(visible?.by_video);
    else if (table === 'channels') renderChannels(visible?.by_channel);
    else if (table === 'errors') renderErrors(visible?.errors);
    else if (table === 'quality') renderQuality(visible?.quality_by_device);
    updateTableSortHeaders();
  });

  async function load({ silent } = {}) {
    const current = ++loadSeq;
    const feedback = $('#usageFeedback');
    if (!silent && feedback) {
      feedback.dataset.state = 'loading';
      setText(feedback, 'Loading usage…');
    }
    try {
      // A dropped HTTP/3 connection (network switch, suspended laptop) rejects
      // an otherwise fine request; retry once before surfacing an error.
      const data = await fetchWithRetry(current);
      if (data === stale) return;
      if (current !== loadSeq) return;
      render(data);
      if (feedback) {
        feedback.dataset.state = 'ready';
        setText(feedback, '');
      }
      setText($('#usageUpdated'), `Updated ${clockStamp()}`);
    } catch (error) {
      if (current !== loadSeq) return;
      if (feedback) {
        feedback.dataset.state = 'error';
        setText(feedback, `Could not load usage. ${error.message}`);
      }
    }
  }

  function scheduleChartRender() {
    if (resizeFrame !== null) return;
    resizeFrame = requestAnimationFrame(() => {
      resizeFrame = null;
      renderCharts();
    });
  }

  function sync(route) {
    active = route === 'usage';
    if (!active) { loadSeq += 1; return; }
    days = readDaysFromHash();
    includeInternal = readInternalFromHash();
    const chartFilters = readChartFiltersFromHash();
    userFilter = chartFilters.user;
    platformFilter = chartFilters.platform;
    channelFilter = chartFilters.channel;
    metric = chartFilters.metric;
    hiddenChartKinds = new Set(chartFilters.hiddenKinds);
    const internalToggle = $('#usageInternalToggle');
    if (internalToggle) {
      internalToggle.textContent = includeInternal ? 'Hide scans & undeclared' : 'Show scans & undeclared';
      internalToggle.setAttribute('aria-pressed', String(includeInternal));
    }
    const select = $('#usageDays');
    if (select) select.value = String(days);
    const userSelect = $('#usageUser');
    if (userSelect) userSelect.value = userFilter;
    const platformSelect = $('#usagePlatform');
    if (platformSelect) platformSelect.value = platformFilter;
    const channelSelect = $('#usageChannel');
    if (channelSelect) channelSelect.value = channelFilter;
    const metricSelect = $('#usageMetric');
    if (metricSelect) metricSelect.value = metric;
    void load();
  }

  $('#usageDays')?.addEventListener('change', event => {
    days = Number(event.target.value) || DEFAULT_DAYS;
    const hash = usageHash();
    if (location.hash !== hash) history.replaceState({}, '', hash);
    void load();
  });
  $('#usageUser')?.addEventListener('change', event => {
    userFilter = event.target.value || '';
    const hash = usageHash();
    if (location.hash !== hash) history.replaceState({}, '', hash);
    renderCharts();
  });
  $('#usagePlatform')?.addEventListener('change', event => {
    platformFilter = event.target.value || '';
    const hash = usageHash();
    if (location.hash !== hash) history.replaceState({}, '', hash);
    renderCharts();
  });
  $('#usageChannel')?.addEventListener('change', event => {
    channelFilter = event.target.value || '';
    const hash = usageHash();
    if (location.hash !== hash) history.replaceState({}, '', hash);
    renderCharts();
  });
  $('#usageMetric')?.addEventListener('change', event => {
    metric = event.target.value === 'requests' ? 'requests' : 'bytes';
    const hash = usageHash();
    if (location.hash !== hash) history.replaceState({}, '', hash);
    renderCharts();
  });
  $('#usageInternalToggle')?.addEventListener('click', event => {
    includeInternal = !includeInternal;
    event.currentTarget.textContent = includeInternal ? 'Hide scans & undeclared' : 'Show scans & undeclared';
    event.currentTarget.setAttribute('aria-pressed', String(includeInternal));
    const hash = usageHash();
    if (location.hash !== hash) history.replaceState({}, '', hash);
    void load();
  });
  // A refresh while the section is parked would read numbers nobody is looking at,
  // and the in-flight load is already invalidated by the route change.
  $('#usageRefresh')?.addEventListener('click', () => { if (active) void load(); });
  document.addEventListener('adminv2:navigate', event => sync(event.detail?.route));

  if (typeof ResizeObserver !== 'undefined') {
    for (const block of document.querySelectorAll('.usage-chart-block')) {
      new ResizeObserver(() => scheduleChartRender()).observe(block);
    }
  }
  window.addEventListener?.('resize', scheduleChartRender);

  sync(location.hash.replace(/^#\/?/, '').split(/[/?]/)[0]);
})();
