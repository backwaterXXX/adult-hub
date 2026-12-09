// Contract for the redesigned Usage view: main indicators, kind strip, chart
// geometry at wide and narrow widths, table detail, empty and error states,
// and last-request-wins range changes. Fixtures are anonymized but keep the
// exact structure of /admin/usage/summary.
'use strict';
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const GIB = 1024 ** 3;
const NS = 'http://www.w3.org/2000/svg';

class Element {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.attributes = {};
    this.dataset = {};
    this.listeners = {};
    this._classes = new Set();
    this._text = '';
    this.hidden = false;
    this.value = '';
    this.title = '';
    this.style = { setProperty: () => {} };
    this.parentElement = null;
    this.rectWidth = 0;
  }
  get className() { return [...this._classes].join(' '); }
  set className(value) { this._classes = new Set(String(value).split(/\s+/).filter(Boolean)); }
  get classList() {
    const classes = this._classes;
    return { add: c => classes.add(c), contains: c => classes.has(c) };
  }
  get textContent() { return this._text; }
  set textContent(value) { this._text = String(value); }
  append(...nodes) { for (const node of nodes) { node.parentElement = this; this.children.push(node); } }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  setAttribute(key, value) { this.attributes[key] = String(value); }
  getAttribute(key) { return key in this.attributes ? this.attributes[key] : null; }
  addEventListener(type, handler) { (this.listeners[type] ||= []).push(handler); }
  getBoundingClientRect() { return { width: this.rectWidth }; }
}

function elementTree(node) {
  const flat = [];
  for (const child of node.children || []) {
    flat.push(child, ...elementTree(child));
  }
  return flat;
}

function daysAgoIso(count) {
  const date = new Date();
  date.setDate(date.getDate() - count);
  return date.toISOString().slice(0, 10);
}

function utcHourKey(hoursBack) {
  const stamp = new Date(Date.now() - hoursBack * 3600 * 1000);
  const day = stamp.toISOString().slice(0, 10);
  const hour = String(stamp.getUTCHours()).padStart(2, '0');
  return { key: `${day}T${hour}`, label: `${day.slice(5)} ${hour}:00` };
}

function buildFixture(days, { spike = false, empty = false } = {}) {
  if (empty) {
    return { days, by_day: [], by_kind: [], by_client: [], by_hour: [], hour_of_day: [], by_video: [], by_channel: [], start_time: { p50: null, p95: null, samples: 0 }, errors: [] };
  }
  const byDay = [];
  for (let i = days - 1; i >= 0; i -= 1) {
    const isSpike = spike && i === 0;
    byDay.push({ day: daysAgoIso(i), kind: 'playback',
      requests: isSpike ? 900 : 3, bytes: (isSpike ? 80 : 5) * GIB });
    if (i === 0) byDay.push({ day: daysAgoIso(i), kind: 'scan', requests: 120, bytes: 10 * GIB });
  }
  const recentHours = [utcHourKey(1), utcHourKey(2)];
  return {
    days,
    by_day: byDay,
    by_kind: [
      { kind: 'playback', requests: 3 * (days - 1) + 900, bytes: (5 * (days - 1) + 80) * GIB },
      { kind: 'scan', requests: 120, bytes: 10 * GIB },
    ],
    by_client: [
      { client_ip: '192.0.2.10', user_agent: 'Adult Hub TV · TCL 65C845 · Player/1', username: 'owner', requests: 225, bytes: 60 * GIB, last_seen: '2026-12-09 14:23:11.5+00',
        kinds: { playback: { requests: 80, bytes: 59 * GIB }, prewarm: { requests: 25, bytes: 0 }, scan: { requests: 120, bytes: GIB } } },
      { client_ip: '192.0.2.30', user_agent: 'Adult Hub TV · Adult Hub Mobile/0.1.118 (Android Mobile)', username: 'konrad', requests: 4, bytes: 0, last_seen: '2026-12-09 16:16:30.8+00',
        kinds: { prewarm: { requests: 4, bytes: 0 } } },
      { client_ip: '192.0.2.20', requests: 40, bytes: 40 * GIB, last_seen: '2026-12-08 22:01:44.1+00',
        kinds: { playback: { requests: 40, bytes: 40 * GIB } } },
    ],
    by_hour: [
      { hour: recentHours[0].key, kind: 'playback', requests: 6, bytes: 3 * GIB },
      { hour: recentHours[1].key, kind: 'scan', requests: 90, bytes: 7 * GIB },
    ],
    hour_of_day: [{ hour: 21, kind: 'playback', requests: 5, bytes: 2 * GIB }],
    by_video: [
      { video_id: 'telegram:1:2', title: 'Anonymous feature A', requests: 4, bytes: 6 * GIB, last_seen: '2026-12-09 14:23:11.5+00' },
      { video_id: 'telegram:3:4', title: 'Anonymous feature B with a deliberately long wrapping title for the contract', requests: 2, bytes: 4 * GIB, last_seen: '2026-12-07 09:15:02+00' },
    ],
    by_channel: [
      { channel: 'Anonymous channel A', requests: 5, bytes: 8 * GIB },
      { channel: 'Anonymous channel B with a long name for wrapping', requests: 4, bytes: 2 * GIB },
    ],
    start_time: { p50: 420, p95: 2100, samples: 18 },
    errors: [
      { status: 404, kind: 'playback', reason: 'video not found or unavailable', requests: 7 },
      { status: 502, kind: 'playback', reason: 'Failed to resolve stream', requests: 1 },
    ],
  };
}

function humanDuration(ms) {
  const n = Number(ms) || 0;
  if (n < 1000) return `${Math.round(n)} ms`;
  return `${Math.round(n / 100) / 10} s`;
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

function makeHarness(hostWidth) {
  const byId = {};
  const ids = [
    'usageCards', 'usageKinds', 'usageFeedback', 'usageUpdated', 'usageDays', 'usageRefresh',
    'usageChart', 'usageHourlyChart', 'usageHourOfDayChart',
    'usageClients', 'usageClientsWrap', 'usageClientsEmpty',
    'usageVideos', 'usageVideosWrap', 'usageVideosEmpty',
    'usageChannels', 'usageChannelsWrap', 'usageChannelsEmpty',
    'usageErrors', 'usageErrorsWrap', 'usageErrorsEmpty',
  ];
  for (const id of ids) byId[id] = new Element(id === 'usageChart' || id === 'usageHourlyChart' || id === 'usageHourOfDayChart' ? 'svg' : 'div');
  const legend = new Element('div');
  const chartHosts = {};
  for (const id of ['usageChart', 'usageHourlyChart', 'usageHourOfDayChart']) {
    const host = new Element('section');
    host.rectWidth = hostWidth;
    host.append(byId[id]);
    chartHosts[id] = host;
  }
  const calls = [];
  let impl = () => Promise.reject(new Error('no fixture'));
  const history = { replaceState: () => {} };
  const location = { hash: '' };
  const document = {
    createElement: tag => new Element(tag),
    createElementNS: (_ns, tag) => new Element(tag),
    querySelectorAll: selector => selector === '[data-usage-legend]' ? [legend] : [],
    addEventListener: () => {},
  };
  const adminV2 = {
    $: selector => byId[selector.slice(1)] || null,
    create: (tag, className, text) => {
      const node = new Element(tag);
      if (className) node.className = className;
      if (text !== undefined && text !== null) node.textContent = String(text);
      return node;
    },
    getJson: url => { calls.push(String(url)); return impl(String(url)); },
    setHidden: (selector, value) => {
      assert.equal(typeof selector, 'string', 'setHidden expects a CSS selector');
      const element = byId[selector.slice(1)];
      if (element) element.hidden = Boolean(value);
    },
    setText: (element, value) => { if (element) element.textContent = value; },
  };
  const context = {
    window: { AdminV2: adminV2 },
    document, location, history, Date, Math, Number, String, Promise, URL, URLSearchParams,
    setTimeout, clearTimeout, ResizeObserver: undefined,
  };
  context.globalThis = context;
  return { byId, legend, calls, location, history, setHostWidth: width => {
    for (const host of Object.values(chartHosts)) host.rectWidth = width;
  }, getJson: { set: fn => { impl = fn; }, get: () => impl } };
}

function boot(harness) {
  const source = fs.readFileSync(
    path.resolve(__dirname, '../resolver/static/admin-v2/admin-v2-usage.js'), 'utf8');
  const sandbox = {
    window: { AdminV2: {
      $: selector => harness.byId[selector.slice(1)] || null,
      create: (tag, className, text) => {
        const node = new Element(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
      },
      getJson: url => { harness.calls.push(String(url)); return harness.getJson.get()(String(url)); },
      setHidden: (selector, value) => {
        assert.equal(typeof selector, 'string', 'setHidden expects a CSS selector');
        const element = harness.byId[selector.slice(1)];
        if (element) element.hidden = Boolean(value);
      },
      setText: (element, value) => { if (element) element.textContent = value; },
    } },
    document: {
      createElement: tag => new Element(tag),
      createElementNS: (_ns, tag) => new Element(tag),
      querySelectorAll: selector => selector === '[data-usage-legend]' ? [harness.legend] : [],
      addEventListener: () => {},
    },
    location: harness.location,
    history: harness.history,
    Date, Math, Number, String, Promise, URL, URLSearchParams, setTimeout, clearTimeout,
  };
  sandbox.globalThis = sandbox;
  vm.runInNewContext(source, sandbox, { filename: 'admin-v2-usage.js' });
  return sandbox;
}

const flush = () => new Promise(resolve => setImmediate(resolve));
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

async function main() {
  // --- Direct entry through #usage?days=30 at a wide viewport (1440-class host).
  const wide = makeHarness(820);
  wide.location.hash = '#usage?days=30';
  const fixture = buildFixture(30, { spike: true });
  wide.getJson.set(url => {
    assert.match(url, /\/admin\/usage\/summary\?days=30$/);
    return Promise.resolve(JSON.parse(JSON.stringify(fixture)));
  });
  boot(wide);
  await flush(); await flush();
  assert.deepEqual(wide.calls, ['/admin/usage/summary?days=30'],
    'direct entry with #usage?days=30 requests that exact range');
  assert.equal(wide.byId.usageDays.value, '30', 'the range select reflects the hash');

  // Main indicators from the same API response.
  const cards = wide.byId.usageCards.children;
  assert.equal(cards.length, 4, 'the four main indicators');
  const [requestsCard, trafficCard, startCard, failedCard] = cards;
  assert.equal(requestsCard.children[1].textContent, humanBytes((5 * 29 + 80) * GIB));
  assert.equal(requestsCard.children[0].textContent, 'Client traffic');
  assert.equal(trafficCard.children[1].textContent, humanBytes(10 * GIB));
  assert.equal(trafficCard.children[0].textContent, 'Internal scans');
  assert.equal(startCard.children[0].textContent, 'Stream start');
  assert.equal(startCard.children[1].textContent, humanDuration(420));
  assert.equal(startCard.children[2].textContent, `p95 ${humanDuration(2100)} · ${(18).toLocaleString()} starts`);
  assert.equal(failedCard.children[1].textContent, '8');
  assert.ok(failedCard.classList.contains('is-warning'), 'a non-zero Failed uses the warning look');
  assert.ok(!requestsCard.classList.contains('is-warning'));

  // Kind strip mirrors the chart names, colors and numbers.
  const kinds = wide.byId.usageKinds.children;
  assert.equal(kinds.length, 3);
  assert.equal(kinds[0].children[1].textContent, 'Playback');
  assert.equal(kinds[0].children[2].textContent,
    `${(3 * 29 + 900).toLocaleString()} req · ${humanBytes((5 * 29 + 80) * GIB)}`);
  assert.equal(kinds[1].children[1].textContent, 'Prewarm');
  assert.equal(kinds[1].children[2].textContent,
    `${(0).toLocaleString()} req`, 'prewarm counts requests only; its bytes stay zero');
  assert.equal(kinds[2].children[1].textContent, 'Scan');
  assert.equal(kinds[2].children[2].textContent,
    `${(120).toLocaleString()} req · ${humanBytes(10 * GIB)}`);

  // One legend shared by all charts.
  assert.equal(wide.legend.children.length, 3, 'one legend with the three kinds');

  // Charts: pixel-true viewBox, every daily bar, non-overlapping date labels.
  const daily = wide.byId.usageChart;
  assert.equal(daily.getAttribute('viewBox'), `0 0 820 260`, 'the viewBox follows the host width');
  const dailyBars = daily.children.filter(child => child.tagName === 'rect');
  assert.equal(dailyBars.length, 31, 'every day keeps its bars (30 playback + 1 scan)');
  const xLabels = daily.children.filter(child =>
    child.tagName === 'text' && child.getAttribute('class') === 'usage-axis-label'
    && child.getAttribute('text-anchor') === 'middle');
  const gaps = xLabels.map(label => Number(label.getAttribute('x')))
    .map((x, i, all) => (i === 0 ? Infinity : x - all[i - 1]));
  assert.ok(xLabels.length < 31 && xLabels.length >= 5, 'printed dates are limited');
  assert.ok(gaps.every(gap => gap >= 5 * 6 + 8), 'printed dates never overlap at 820 px');
  const zeroLine = daily.children.find(child =>
    child.tagName === 'line' && (child.getAttribute('class') || '').includes('usage-zero'));
  assert.ok(zeroLine, 'the zero line is emphasized');

  // Last 48 hours: fixed window aligned to UTC hour keys, spikes visible.
  const hourly = wide.byId.usageHourlyChart;
  const hourlyBars = hourly.children.filter(child => child.tagName === 'rect');
  assert.equal(hourlyBars.length, 2, 'fixture hours render, gaps stay empty');
  assert.equal(hourly.getAttribute('viewBox'), '0 0 820 200');
  const hourOfDay = wide.byId.usageHourOfDayChart;
  assert.equal(hourOfDay.children.filter(child => child.tagName === 'rect').length, 1);

  // Tables: per-kind client split, wrapped titles, failure rows.
  const clientRows = wide.byId.usageClients.children;
  assert.equal(clientRows.length, 3);
  assert.equal(clientRows[0].children[0].textContent,
    'owner · TCL 65C845 · 192.0.2.10',
    'the identity skips the shared Adult Hub TV app prefix');
  assert.equal(clientRows[1].children[0].textContent,
    'konrad · Adult Hub Mobile/0.1.118 (Android Mobile) · 192.0.2.30',
    'the Android app segment names the client when the prefix matches');
  assert.equal(clientRows[0].children[1].textContent,
    `${(80).toLocaleString()} · ${humanBytes(59 * GIB)}`);
  assert.equal(clientRows[0].children[2].textContent,
    `${(25).toLocaleString()}`, 'the prewarm column counts requests only');
  assert.equal(clientRows[1].children[2].textContent,
    `${(4).toLocaleString()}`, 'the prewarm-only client still counts its requests');
  assert.equal(clientRows[2].children[2].textContent, '—', 'a missing kind prints a dash');
  assert.equal(clientRows[0].children[3].textContent,
    `${(225).toLocaleString()} · ${humanBytes(60 * GIB)}`);
  assert.equal(clientRows[0].children[4].textContent, '2026-12-09 14:23');
  assert.ok(clientRows[0].children[1].classList.contains('numeric'));
  const videoRows = wide.byId.usageVideos.children;
  assert.equal(videoRows.length, 2);
  assert.equal(videoRows[1].children[0].textContent,
    'Anonymous feature B with a deliberately long wrapping title for the contract',
    'the full title stays in the cell so keyboard and touch can read it');
  assert.ok(videoRows[1].children[0].classList.contains('usage-video-title'));
  const channelRows = wide.byId.usageChannels.children;
  assert.equal(channelRows.length, 2);
  assert.equal(channelRows[0].children[0].textContent, 'Anonymous channel A');
  assert.equal(channelRows[0].children[1].textContent, `${(5).toLocaleString()}`);
  assert.equal(channelRows[0].children[2].textContent, humanBytes(8 * GIB));
  assert.ok(wide.byId.usageChannelsWrap.hidden === false && wide.byId.usageChannelsEmpty.hidden === true);
  const errorRows = wide.byId.usageErrors.children;
  assert.equal(errorRows.length, 2);
  assert.equal(errorRows[0].children[0].textContent, '404');
  assert.equal(errorRows[0].children[2].textContent, 'video not found or unavailable');
  assert.equal(errorRows[1].children[2].textContent, 'Failed to resolve stream');
  assert.ok(wide.byId.usageErrorsWrap.hidden === false && wide.byId.usageErrorsEmpty.hidden === true);
  assert.match(wide.byId.usageUpdated.textContent, /^Updated \d{2}:\d{2}:\d{2}$/);
  assert.equal(wide.byId.usageFeedback.textContent, '');
  assert.equal(wide.byId.usageFeedback.dataset.state, 'ready');

  // --- Narrow viewport: 390 px keeps readable, non-overlapping axis labels.
  const narrow = makeHarness(390);
  narrow.location.hash = '#usage';
  const ninety = buildFixture(90, { spike: true });
  narrow.getJson.set(() => Promise.resolve(JSON.parse(JSON.stringify(ninety))));
  boot(narrow);
  await flush(); await flush();
  assert.equal(narrow.byId.usageDays.value, '14', 'the default range stays 14 days');
  const narrowDaily = narrow.byId.usageChart;
  assert.equal(narrowDaily.getAttribute('viewBox'), '0 0 390 260',
    'the chart re-geometries to the 390 px host');
  const narrowBars = narrowDaily.children.filter(child => child.tagName === 'rect');
  assert.equal(narrowBars.length, 91, '90 days of playback plus the scan bar all stay visible');
  const narrowLabels = narrowDaily.children.filter(child =>
    child.tagName === 'text' && child.getAttribute('class') === 'usage-axis-label'
    && child.getAttribute('text-anchor') === 'middle');
  const narrowGaps = narrowLabels.map(label => Number(label.getAttribute('x')))
    .map((x, i, all) => (i === 0 ? Infinity : x - all[i - 1]));
  assert.ok(narrowLabels.length <= 13, 'at 390 px few enough dates are printed');
  assert.ok(narrowGaps.every(gap => gap >= 5 * 6 + 8), 'axis text stays readable without overlap');

  // --- 90-day range and a single spike: keyboard-driven change.
  narrow.byId.usageDays.value = '90';
  narrow.getJson.set(() => Promise.resolve(JSON.parse(JSON.stringify(ninety))));
  narrow.byId.usageDays.listeners.change[0]({ target: narrow.byId.usageDays });
  await flush(); await flush();
  assert.deepEqual(narrow.calls.slice(-1), ['/admin/usage/summary?days=90']);
  const spikeCards = narrow.byId.usageCards.children;
  assert.equal(spikeCards[0].children[1].textContent, humanBytes((5 * 89 + 80) * GIB),
    'the spike day dominates the totals');

  // Long ranges group daily data into weeks and months.
  for (const [range, maximumBars] of [[365, 54], [3650, 121]]) {
    narrow.byId.usageDays.value = String(range);
    narrow.getJson.set(() => Promise.resolve(buildFixture(range)));
    narrow.byId.usageDays.listeners.change[0]({ target: narrow.byId.usageDays });
    await flush(); await flush();
    const bars = narrow.byId.usageChart.children.filter(child =>
      child.tagName === 'rect' && child.getAttribute('class').includes('playback'));
    assert.ok(bars.length <= maximumBars, `range ${range} must be grouped`);
  }
  narrow.byId.usageDays.value = '90';
  narrow.getJson.set(() => Promise.resolve(JSON.parse(JSON.stringify(ninety))));
  narrow.byId.usageDays.listeners.change[0]({ target: narrow.byId.usageDays });
  await flush(); await flush();

  // --- Refresh keeps the same range and re-requests.
  const before = narrow.calls.length;
  narrow.byId.usageRefresh.listeners.click[0]();
  await flush(); await flush();
  assert.equal(narrow.calls.length, before + 1, 'Refresh issues a new request');
  assert.equal(narrow.byId.usageFeedback.textContent, '', 'a successful refresh leaves no residue');

  // --- Last request wins when ranges change quickly.
  const race = makeHarness(820);
  race.location.hash = '#usage';
  const pending = [];
  race.getJson.set(url => new Promise((resolve, reject) => {
    pending.push({ url, resolve, reject });
  }));
  boot(race);
  await flush();
  race.byId.usageDays.value = '90';
  race.byId.usageDays.listeners.change[0]({ target: race.byId.usageDays });
  await flush();
  race.byId.usageDays.value = '7';
  race.byId.usageDays.listeners.change[0]({ target: race.byId.usageDays });
  await flush();
  const early = pending.find(entry => entry.url.endsWith('days=7'));
  const late = pending.find(entry => entry.url.endsWith('days=90'));
  early.resolve(JSON.parse(JSON.stringify(buildFixture(7, { spike: true }))));
  await flush(); await flush();
  assert.equal(race.byId.usageCards.children[0].children[1].textContent,
    humanBytes((5 * 6 + 80) * GIB), 'the finished 7-day response renders first');
  late.resolve(JSON.parse(JSON.stringify(buildFixture(90, { spike: true }))));
  await flush(); await flush();
  assert.equal(race.byId.usageCards.children[0].children[1].textContent,
    humanBytes((5 * 6 + 80) * GIB),
    'a slow earlier response never overwrites the latest range');

  // --- Empty range: zeroed indicators and visible empty states everywhere.
  const emptyRun = makeHarness(820);
  emptyRun.location.hash = '#usage';
  emptyRun.getJson.set(() => Promise.resolve(buildFixture(14, { empty: true })));
  boot(emptyRun);
  await flush(); await flush();
  assert.equal(emptyRun.byId.usageCards.children[0].children[1].textContent, '0 B');
  assert.equal(emptyRun.byId.usageCards.children[1].children[1].textContent, '0 B');
  assert.equal(emptyRun.byId.usageCards.children[2].children[1].textContent, '—',
    'an empty range has no timed playback starts');
  assert.equal(emptyRun.byId.usageCards.children[3].children[1].textContent, '0');
  assert.ok(!emptyRun.byId.usageCards.children[3].classList.contains('is-warning'),
    'zero failures do not use the warning look');
  for (const [wrapId, emptyId] of [
    ['usageClientsWrap', 'usageClientsEmpty'],
    ['usageChannelsWrap', 'usageChannelsEmpty'],
    ['usageVideosWrap', 'usageVideosEmpty'],
    ['usageErrorsWrap', 'usageErrorsEmpty'],
  ]) {
    assert.ok(emptyRun.byId[wrapId].hidden, `${wrapId} hides without data`);
    assert.ok(!emptyRun.byId[emptyId].hidden, `${emptyId} explains the empty section`);
  }
  const emptyBars = emptyRun.byId.usageChart.children.filter(child => child.tagName === 'rect');
  assert.equal(emptyBars.length, 0, 'an empty range draws only the axis');

  // --- Loading error: clear message, dashboard keeps its size and data.
  const failing = makeHarness(820);
  failing.location.hash = '#usage';
  failing.getJson.set(() => Promise.resolve(JSON.parse(JSON.stringify(fixture))));
  boot(failing);
  await flush(); await flush();
  const callsBeforeFailure = failing.calls.length;
  failing.getJson.set(() => Promise.reject(new Error('network down (fixture)')));
  failing.byId.usageRefresh.listeners.click[0]();
  await flush(); await wait(850); await flush();
  assert.equal(failing.byId.usageFeedback.dataset.state, 'error');
  assert.match(failing.byId.usageFeedback.textContent, /^Could not load usage\./);
  assert.equal(failing.calls.length - callsBeforeFailure, 2,
    'the failed request is retried exactly once before the error shows');
  assert.equal(failing.byId.usageCards.children.length, 4,
    'the previous render stays visible behind the error');
  assert.match(failing.byId.usageUpdated.textContent, /^Updated \d{2}:\d{2}:\d{2}/,
    'the stamp keeps the last successful update time');

  // --- A dropped connection recovers on the silent retry.
  const flaky = makeHarness(820);
  flaky.location.hash = '#usage';
  let attempts = 0;
  flaky.getJson.set(() => {
    attempts += 1;
    if (attempts === 1) return Promise.reject(new Error('network reset (fixture)'));
    return Promise.resolve(JSON.parse(JSON.stringify(buildFixture(14, { spike: true }))));
  });
  boot(flaky);
  await flush();
  assert.equal(flaky.byId.usageFeedback.dataset.state, 'loading',
    'the retry keeps the loading state instead of flashing an error');
  await wait(850); await flush();
  assert.equal(attempts, 2, 'the dropped request is retried once');
  assert.equal(flaky.byId.usageFeedback.textContent, '', 'a recovered request shows no error');
  assert.equal(flaky.byId.usageCards.children[0].children[1].textContent,
    humanBytes((5 * 13 + 80) * GIB), 'the retried response renders normally');
  assert.equal(flaky.byId.usageFeedback.dataset.state, 'ready');

  process.stdout.write('PASS: usage view contract — indicators, chart geometry at 820/390 px, tables, empty and error states, range races\n');
}

main().catch(error => {
  console.error(error);
  process.exit(1);
});
