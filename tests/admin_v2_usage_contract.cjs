// Contract for the restored Usage section (/admin/#usage).
//
// Usage was deleted in 0.8.5 and brought back from history. This file pins what
// has to stay true for it to be honest rather than merely present:
//   * it is its own section with its own address, not a redirect;
//   * it reads the existing /admin/usage/summary endpoint and nothing else;
//   * scanner traffic and playback nobody declared are never counted as plays;
//   * a metric the server cannot support is caveated on hover, never in a paragraph;
//   * an unreported value prints as "no data", never as 0;
//   * its filters, charts, heatmap, tables and sorting work on real payloads;
//   * Maintenance service status and ML statistics are untouched by it.
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const TEMPLATE = fs.readFileSync('resolver/templates/admin_v2.html', 'utf8');
const CORE = fs.readFileSync('resolver/static/admin-v2/admin-v2-core.js', 'utf8');
const MODULE = fs.readFileSync('resolver/static/admin-v2/admin-v2-usage.js', 'utf8');
const CSS = fs.readFileSync('resolver/static/admin-v2/admin-v2.css', 'utf8');
const STATIC_DIR = 'resolver/static/admin-v2';

// ---------------------------------------------------------------------------
// A small DOM, built from the markup the panel actually ships, so the module is
// driven through the same ids, classes and nesting the browser hands it.
// ---------------------------------------------------------------------------
class Style {
  constructor() { this.properties = {}; }
  setProperty(name, value) { this.properties[name] = value; }
  getPropertyValue(name) { return this.properties[name]; }
}

class El {
  constructor(tag, namespace = null) {
    this.tagName = String(tag).toUpperCase();
    this.localName = String(tag);
    this.namespace = namespace;
    this.children = [];
    this.parentElement = null;
    this.attributes = {};
    this.dataset = {};
    this.classList = { add: name => { this._classes.add(name); }, contains: name => this._classes.has(name) };
    this._classes = new Set();
    this.listeners = {};
    this.style = new Style();
    this.hidden = false;
    this.checked = false;
    this.value = '';
    this._text = '';
  }

  // A browser reflects the title property onto the attribute; so does this stub.
  get title() { return this.attributes.title || ''; }
  set title(value) { this.setAttribute('title', value); }

  set className(value) { this._classes = new Set(String(value).split(/\s+/).filter(Boolean)); }
  get className() { return [...this._classes].join(' '); }

  setAttribute(name, value) {
    this.attributes[name] = String(value);
    if (name === 'class') this.className = value;
    if (name === 'hidden') this.hidden = value !== 'false';
    if (name.startsWith('data-')) {
      const key = name.slice(5).replace(/-([a-z])/g, (_m, c) => c.toUpperCase());
      this.dataset[key] = String(value);
    }
  }

  getAttribute(name) { return name === 'hidden' && this.hidden ? '' : this.attributes[name]; }
  removeAttribute(name) { delete this.attributes[name]; }
  append(...nodes) {
    for (const node of nodes) {
      if (node instanceof El) node.parentElement = this;
      this.children.push(node);
    }
  }

  replaceChildren(...nodes) { this.children = []; this._text = ''; this.append(...nodes); }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map(child => child.textContent).join(''); }
  addEventListener(type, handler) { (this.listeners[type] = this.listeners[type] || []).push(handler); }

  // Clicks reach the delegated handler on the section, as they do in a browser.
  dispatch(type, init = {}) {
    let node = this;
    const event = { type, target: this, currentTarget: this, preventDefault() {}, ...init };
    while (node) {
      event.currentTarget = node;
      for (const handler of node.listeners[type] || []) handler(event);
      node = node.parentElement;
    }
    return event;
  }

  matches(selector) { return selector.split(' ').every(part => matchesSimple(this, part)); }
  querySelectorAll(selector) {
    const [head, ...rest] = selector.split(' ');
    const out = [];
    const walk = node => {
      for (const child of node.children) {
        if (child instanceof El) {
          if (child.matches(head) && (rest.length === 0 || matchesPath(child, rest))) out.push(child);
          walk(child);
        }
      }
    };
    walk(this);
    return out;
  }

  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  closest(selector) {
    let node = this;
    while (node) {
      if (node.matches(selector)) return node;
      node = node.parentElement;
    }
    return null;
  }

  getBoundingClientRect() { return { width: 900, height: 240 }; }
  focus() {}
  scrollIntoView() {}
}

function matchesSimple(node, part) {
  let matched = false;
  const rest = part.replace(/([.#\[][^\s:]*|[a-z]+|\[^\]]*\])/g, token => {
    if (token.startsWith('#')) { if (node.attributes.id !== token.slice(1)) return token; }
    else if (token.startsWith('.')) { if (!node._classes.has(token.slice(1))) return token; }
    else if (token.startsWith('[')) {
      const body = token.slice(1, -1);
      const [name, raw] = body.split('=');
      if (!(name in node.attributes)) return token;
      if (raw !== undefined && node.attributes[name] !== raw.replace(/^["']|["']$/g, '')) return token;
    } else if (token !== node.localName) return token;
    matched = true;
    return '';
  });
  if (part.includes(':checked')) matched = matched && node.checked;
  return matched && rest.replace(/:checked/g, '').length === 0;
}

function matchesPath(node, parts) {
  let parent = node.parentElement;
  let index = parts.length - 1;
  while (index >= 0) {
    while (parent && !parent.matches(parts[index])) parent = parent.parentElement;
    if (!parent) return false;
    index -= 1;
    parent = parent.parentElement;
  }
  return true;
}

// A deliberately tiny tag-tree parser: the shipped Usage view is well-formed and
// free of void elements, so depth counting is enough.
function parseFragment(html) {
  const root = new El('div');
  let cursor = root;
  const tokens = html.split(/(<[^>]+>)/g).filter(Boolean);
  for (const token of tokens) {
    if (!token.startsWith('<')) { cursor._text += token; continue; }
    if (token.startsWith('</')) { cursor = cursor.parentElement || root; continue; }
    const body = token.slice(1, -1);
    const name = body.match(/^[a-zA-Z0-9-]+/)[0];
    const el = new El(name);
    for (const attr of body.slice(name.length).matchAll(/([a-zA-Z0-9_:.-]+)(?:=(?:"([^"]*)"|'([^']*)'))?/g)) {
      const value = attr[2] !== undefined ? attr[2] : attr[3] !== undefined ? attr[3] : '';
      if (attr[1] === 'class') el.className = value;
      else el.setAttribute(attr[1], value);
    }
    cursor.append(el);
    cursor = el;
  }
  return root;
}

function usageMarkup() {
  const start = TEMPLATE.indexOf('<section class="view" data-view="usage"');
  assert.ok(start >= 0, 'the template ships a Usage section');
  let depth = 0;
  const scanner = /<\/?(section|div|nav|main)\b[^>]*>/g;
  let end = -1;
  for (const match of TEMPLATE.slice(start).matchAll(scanner)) {
    if (match[0].startsWith('</')) depth -= 1;
    else depth += 1;
    if (depth === 0) { end = start + match.index + match[0].length; break; }
  }
  assert.ok(end > start, 'the Usage section is balanced');
  return TEMPLATE.slice(start, end);
}

const markup = usageMarkup();

// ---------------------------------------------------------------------------
// Navigation and template contract
// ---------------------------------------------------------------------------
const navEntries = [...TEMPLATE.matchAll(/<a href="#([a-z]+)" data-route="([a-z]+)">/g)]
  .map(match => match[1]);
assert.deepEqual(navEntries, ['start', 'library', 'performers', 'sources', 'usage', 'maintenance'],
  'Usage is a standalone entry in the section navigation');
assert.equal(navEntries.filter(name => name === 'usage').length, 1, 'Usage appears once in the menu');
assert.match(TEMPLATE, /<a href="#usage" data-route="usage">[\s\S]{0,80}Usage<\/a>/,
  'the old direct address /admin/#usage is the menu target');
assert.equal((TEMPLATE.match(/data-view="usage"/g) || []).length, 1,
  'exactly one Usage view container exists');

const coreOrder = TEMPLATE.indexOf('admin-v2-main.js');
const usageOrder = TEMPLATE.indexOf('admin-v2-usage.js');
assert.ok(coreOrder >= 0 && usageOrder > coreOrder,
  'Usage registers its adminv2:navigate listener after the router published its bindings');

// The module binds by id; every one of those ids must exist in the shipped markup.
for (const [, id] of MODULE.matchAll(/\$\('#([a-zA-Z0-9_-]+)'\)/g)) {
  if (id === 'usageView') {
    assert.ok(markup.includes(`id="${id}"`), `#${id} must exist inside the Usage section`);
    continue;
  }
  assert.ok(markup.includes(`id="${id}"`), `the module binds #${id}, so the template must ship it`);
}
// Chart and table hooks the module reaches for through classes or attributes.
assert.ok(markup.includes('data-usage-legend'), 'a chart legend exists for the series toggles');
const sortKeys = [...markup.matchAll(/data-usage-sort="([a-z]+):([a-zA-Z0-9]+)"/g)]
  .map(match => match[0]);
assert.equal(sortKeys.length, 23, 'every sortable usage column keeps its sort control');
for (const control of sortKeys) {
  const [, table, key] = control.match(/"([a-z]+):([a-zA-Z0-9]+)"/);
  assert.ok(MODULE.includes(`${table}: { key:`), `the module keeps sort state for ${table}`);
  assert.ok(MODULE.includes(`${key}: '`), `the module knows a default direction for ${table}:${key}`);
}
assert.equal((markup.match(/<svg id="usage/g) || []).length, 3, 'three stacked charts ship');
assert.ok(markup.includes('id="usageHeatmap"') && markup.includes('role="grid"'),
  'the activity heatmap keeps its grid role');

// The stylesheet was never deleted with the section; nothing may rely on new CSS.
for (const hook of ['--usage-playback', '--usage-prewarm', '--usage-scan', '.usage-bar-scan',
  '.usage-heat-cell', '.usage-cards', '.usage-kind-strip', '.usage-legend-item',
  '.usage-heatmap-scroll', '.usage-card', '.usage-chart-block']) {
  assert.ok(CSS.includes(hook), `the restored panel still needs ${hook}`);
}
assert.match(CSS, /@media \(max-width: 860px\)[\s\S]*?\.usage-panel/,
  'the panel keeps its mobile layout rule');
assert.match(CSS, /@media \(min-width: 980px\)[\s\S]*?\.usage-chart-pair/,
  'the paired charts go side by side only on a desktop width');

// ---------------------------------------------------------------------------
// The one control that reveals system traffic: where it is, and that it is
// reachable on a phone as well as on a desktop.
// ---------------------------------------------------------------------------
assert.equal((markup.match(/usageInternalToggle/g) || []).length, 1,
  'Usage ships exactly one system-traffic control');
const controlOrder = [...markup.matchAll(/<(?:select|button)\b[^>]*\bid="(usage[A-Za-z]+)"/g)]
  .map(match => match[1]);
assert.equal(controlOrder.indexOf('usageInternalToggle'), controlOrder.indexOf('usageDays') + 1,
  `the toggle sits next to the range select, got ${controlOrder.join(' ')}`);
assert.match(markup, /<button[^>]*id="usageInternalToggle"[^>]*aria-pressed="false"[^>]*>\s*Show system traffic\s*<\/button>/,
  'the control is a pressed-state toggle with the short UI label, off by default');
assert.doesNotMatch(MODULE, /usageInternalToggle[^;]*textContent/,
  'the label never changes, so no state can leave stale wording behind');
assert.match(CSS, /\.usage-toggle\[aria-pressed="true"\][\s\S]*?color-mix/,
  'the pressed state is painted, not only announced');
assert.match(CSS, /\.usage-control-row \{[^}]*flex-wrap: wrap/,
  'the control row wraps, so a narrow screen cannot push the toggle out of reach');
for (const [, selector, body] of CSS.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
  if (!/\busage-control-row\b|\.usage-toggle|#usageInternalToggle/.test(selector)) continue;
  assert.doesNotMatch(body, /display:\s*none|visibility:\s*hidden|opacity:\s*0\b/,
    `nothing may hide the controls (${selector.trim().slice(0, 60)})`);
}

// ---------------------------------------------------------------------------
// Accessibility of the restored markup, on the same page as the other sections
// ---------------------------------------------------------------------------
assert.equal((markup.match(/<h1\b/g) || []).length, 1, 'Usage adds exactly one page heading');
assert.match(markup, /<section class="view" data-view="usage" hidden aria-labelledby="usagePageTitle">/,
  'the section is announced by its own heading');
assert.equal((markup.match(/<h1[^>]*id="usagePageTitle"/g) || []).length, 1,
  'the heading exists for that label');
for (const svg of markup.match(/<svg\b[^>]*>/g) || []) {
  assert.match(svg, /role="img"/, `a chart needs a role, got ${svg.slice(0, 40)}`);
  assert.match(svg, /aria-label="[^"]+"/, 'and a name a screen reader can read');
}
for (const [, id] of markup.matchAll(/<select id="([a-zA-Z]+)"/g)) {
  assert.ok(markup.includes(`for="${id}"`), `#${id} needs a label of its own`);
}
assert.match(markup, /id="usageFeedback" role="status" aria-live="polite"/,
  'a load that fails or finishes is announced, not only painted');

// ---------------------------------------------------------------------------
// The panel says nothing about itself: no lead, no subtitles, no help blocks.
// ---------------------------------------------------------------------------
assert.doesNotMatch(markup, /usage-retention|page-intro/,
  'no lead paragraph or help note ships inside the Usage view');
assert.equal((markup.match(/class="usage-chart-note"[^>]*>[^<]+</g) || []).length, 0,
  'and no subtitle or description paragraph ships with text in it');
assert.equal(markup.includes('id="usageCaveats"'), false, 'the caveat block is gone from the markup');
assert.doesNotMatch(MODULE, /\.usage-chart-note|usageCaveats|usageHeatmapNote/,
  'and the module no longer writes prose into a chart heading');
for (const heading of ['Daily traffic', 'Last 48 hours', 'Hour of day', 'Activity by weekday and hour',
  'Playback quality', 'Clients', 'Playback traffic', 'Top channels', 'Failed requests']) {
  assert.ok(markup.includes(heading), `the ${heading} section keeps its heading`);
}
for (const node of (function collect(root) {
  const found = [];
  const walk = el => {
    if (el.localName === 'p') found.push(el);
    for (const child of el.children) if (child instanceof El) walk(child);
    return found;
  };
  return walk(parseFragment(markup));
})()) {
  assert.ok(node.textContent.trim().length > 0 || node.attributes.role === 'status',
    'removing prose leaves no empty paragraph on the page');
}
assert.ok((markup.match(/class="usage-empty"/g) || []).length >= 5,
  'every table keeps its own no-data message');
assert.ok(markup.includes('data-usage-legend') && /usage-heatmap-key[\s\S]*Less[\s\S]*More/.test(markup),
  'the series legend and the heatmap key survived the cleanup');

// The two descriptions the user asked to have removed stay removed in every file
// that can print them, so no state (filter, reload, either toggle side, no data)
// can bring either back.
const QUOTED = [
  'Detailed events are kept for 14 days; daily totals are retained.',
  'Playback counts only requests a player declared as playback',
];
const proseSource = name => fs.readFileSync(name, 'utf8');
const UI_SOURCES = [
  ...fs.readdirSync('resolver/static/admin-v2').map(name => `resolver/static/admin-v2/${name}`),
  ...fs.readdirSync('resolver/templates')
    .filter(name => name.endsWith('.html')).map(name => `resolver/templates/${name}`),
];
for (const source of UI_SOURCES) {
  const body = proseSource(source);
  for (const phrase of QUOTED) {
    assert.ok(!body.includes(phrase), `${source} does not carry the removed description`);
  }
}
assert.doesNotMatch(markup + MODULE, /Scans \/ undeclared|Hide scans|Show scans/,
  'and no leftover wording calls it a scan view');

// ---------------------------------------------------------------------------
// Router contract: a section of its own, no redirect
// ---------------------------------------------------------------------------
assert.match(CORE, /usage: \{ title: 'Usage', intro: '[^']*' \}/, 'the router describes the section');
assert.match(CORE, /const VIEWS = \[[^\]]*'usage'[^\]]*\]/, 'the router shows the Usage view');
const rewriteTable = CORE.slice(CORE.indexOf('function legacyHashRewrite'), CORE.indexOf('function libraryHash'));
assert.doesNotMatch(rewriteTable, /usage/i, 'no legacy rewrite steals #usage any more');
assert.doesNotMatch(CORE, /Usage is not part of the panel/, 'the retirement notice is gone');

// ---------------------------------------------------------------------------
// Endpoint contract
// ---------------------------------------------------------------------------
const CODE = MODULE.replace(/^\s*\/\/.*$/gm, '');
assert.equal([...CODE.matchAll(/\/(admin|api)\/[a-z0-9./_-]*/gi)].length, 1,
  'the module reads exactly one endpoint');
assert.match(CODE, /`\/admin\/usage\/summary\?days=/, 'and it is the existing admin usage summary');
assert.doesNotMatch(MODULE, /\/api\/v2\/usage|\/admin\/api\/v2\/usage/,
  'the retired v2 usage path stays unused');
assert.match(CODE, /days=\$\{days\}/, 'the range reaches the query');
assert.match(CODE, /internal=1/, 'the scan toggle is a server-side parameter, not a client filter');
// The payload the panel reads is the one the backend emits, field for field.
const STATS = fs.readFileSync('resolver/usage_stats.py', 'utf8');
const summaryBody = STATS.slice(STATS.indexOf('def usage_summary'));
const summaryReturn = summaryBody.slice(summaryBody.indexOf('    return {'));
const emitted = new Set([
  ...[...summaryReturn.matchAll(/^ {8}"([a-z_]+)":/gm)].map(match => match[1]),
  ...[...summaryReturn.matchAll(/^ {12}"([a-z_]+)":/gm)].map(match => match[1]),
]);
assert.ok(emitted.has('charts') && emitted.size > 15, 'the endpoint payload was readable for this check');
for (const field of new Set([...CODE.matchAll(/(?:\bdata|\bvisible|\blastData|\bchartData)(?:\?)?\.([a-z_]+)/g)]
  .map(match => match[1]).filter(name => name !== 'length'))) {
  assert.ok(emitted.has(field), `the panel reads ${field}, so usage_summary must still emit it`);
}
// The three kinds the panel separates are the three the server labels rows with.
for (const kind of ['playback', 'prewarm', 'scan']) {
  assert.match(STATS, new RegExp(`KIND_${kind.toUpperCase()} = "${kind}"`),
    `the server still labels ${kind} traffic as ${kind}`);
}
const APP = fs.readFileSync('resolver/app.py', 'utf8');
assert.match(APP, /usage_kind = KIND_PLAYBACK if usage == "playback" and transfer_role == "playback" else KIND_SCAN/,
  'a transfer counts as playback only when the client declared both the usage and the role, '
  + 'so an undeclared read lands in the scan bucket rather than inflating a play count');
const retained = (STATS.match(/^USAGE_EVENT_RETENTION_DAYS = (\d+)$/m) || [])[1];
assert.equal(retained, '14', 'the backend keeps this many days of per-request detail');
// Usage states no retention window and no playback-definition paragraph in its own
// words; the two descriptions were dropped and must not creep back into the view.
assert.doesNotMatch(MODULE, /renderCaveats|Playback counts only requests|Per-request detail is kept/,
  'the module renders neither of the removed descriptions');
assert.doesNotMatch(TEMPLATE, /Detailed events are kept for|id="usageCaveats"/,
  'the template ships neither the retention line nor the caveats paragraph');
assert.equal((MODULE.match(/const DEFAULT_DAYS = (\d+)/) || [])[1], retained,
  'the default range still equals the retention it used to describe in prose');

assert.doesNotMatch(MODULE, /postJson|putJson|deleteJson|fetch\(/,
  'Usage is read-only: it never posts through the panel');
for (const other of ['/admin/api/v2/ml', '/admin/api/v2/diagnostics', '/admin/api/v2/maintenance']) {
  assert.doesNotMatch(MODULE, new RegExp(other.replace(/\//g, '\\/')), `${other} belongs to Maintenance`);
}

// Maintenance keeps the screens Usage must not disturb.
assert.match(CORE, /const MAINTENANCE_TABS = \['tasks', 'schedules', 'backups', 'ml', 'status', 'actions', 'devices'\]/,
  'the Maintenance tab set is unchanged');
for (const [pane, loader] of [['#mStatusPane', 'loadSystemStatus'], ['#mMlPane', 'loadMlStats'],
  ['#mDevicesPane', 'loadDevices']]) {
  assert.match(CORE, new RegExp(`next\\.route === 'maintenance' && state\\.maintenanceTab === '[a-z]+'\\s*&&\\s*\\(routeChanged \\|\\| maintenanceTabChanged\\)\\) void (window\\.AdminV2\\.)?${loader}`),
    `${loader} still runs only when its Maintenance tab becomes visible`);
  assert.ok(CORE.indexOf(pane) > 0, `${pane} is still the Maintenance pane`);
  assert.doesNotMatch(MODULE, new RegExp(pane.slice(1)), `Usage must not touch ${pane}`);
}
assert.match(TEMPLATE, /id="serviceStatus" href="#maintenance\?tab=status"/,
  'the header service link still points at Maintenance, not at Usage');
assert.doesNotMatch(MODULE, /systemStatus|mlStats/, 'the module ignores the service and ML panels');

// ---------------------------------------------------------------------------
// Interactive run on synthetic data
// ---------------------------------------------------------------------------
const KINDS = ['playback', 'prewarm', 'scan'];
const PLAYBACK_BYTES = 5_000_000;
const SCAN_BYTES = 900_000_000;

function payload(served = 14) {
  const chartRow = (period, kind, extra) => ({
    day: period, kind, username: 'ana', platform: 'tv',
    channel: 'Channel A', requests: 12, bytes: PLAYBACK_BYTES, ...extra,
  });
  return {
    days: served,
    // The backend caps both of these at the retention windows, never at the range.
    heatmap_days: Math.min(served, 14),
    quality_days: 14,
    charts: {
      by_day: [chartRow('2026-12-24', 'playback'), chartRow('2026-12-24', 'prewarm', { bytes: 0 }),
        chartRow('2026-12-24', 'scan', { username: '', channel: 'unknown', requests: 300, bytes: SCAN_BYTES }),
        chartRow('2026-12-23', 'playback', { platform: 'mobile', username: 'bo', requests: 3, bytes: 400_000 })],
      by_hour: [chartRow('2026-12-24T09', 'playback'), chartRow('2026-12-24T09', 'scan', { requests: 9, bytes: 1_000_000 })],
      hour_of_day: [chartRow(9, 'playback')],
      weekday_hour: [{ weekday: 4, hour: 9, kind: 'playback', username: 'ana', platform: 'tv', channel: 'Channel A', requests: 12, bytes: PLAYBACK_BYTES },
      { weekday: 4, hour: 9, kind: 'scan', username: '', platform: 'desktop', channel: 'unknown', requests: 300, bytes: SCAN_BYTES }],
    },
    chart_users: ['ana', 'bo'],
    chart_channels: ['Channel A', 'unknown'],
    by_day: [
      { day: '2026-12-24', kind: 'playback', requests: 12, bytes: PLAYBACK_BYTES },
      { day: '2026-12-24', kind: 'prewarm', requests: 4, bytes: 0 },
      { day: '2026-12-24', kind: 'scan', requests: 300, bytes: SCAN_BYTES },
    ],
    by_kind: KINDS.map(kind => ({ kind, requests: kind === 'scan' ? 300 : 12, bytes: kind === 'scan' ? SCAN_BYTES : PLAYBACK_BYTES })),
    by_client: [{
      client_ip: '10.0.0.5', user_agent: 'Adult Hub TV · 1.2.3', device_id: 'd1', username: 'ana',
      requests: 316, bytes: PLAYBACK_BYTES + SCAN_BYTES, last_seen: '2026-12-24 09:11:02.5+00',
      kinds: {
        playback: { requests: 12, bytes: PLAYBACK_BYTES },
        prewarm: { requests: 4, bytes: 0 },
        scan: { requests: 300, bytes: SCAN_BYTES },
      },
    }],
    by_hour: [], hour_of_day: [],
    by_video: [{ video_id: '77', title: 'A synthetic film', requests: 12, bytes: PLAYBACK_BYTES, last_seen: '2026-12-24 09:11:02.5+00' }],
    by_channel: [{ channel: 'Channel A', requests: 12, bytes: PLAYBACK_BYTES }],
    start_time: { p50: 820, p95: 2100, samples: 12 },
    quality_summary: { sessions: 14, started_sessions: 12, first_frame_p50_ms: 640, first_frame_p95_ms: 1900, rebuffer_count: 2, rebuffer_duration_ms: 400, seek_resume_count: 3, seek_resume_avg_ms: 210, seek_instant_count: 5, dropped_frames: 0, retry_count: 1 },
    quality_by_device: [{ device: 'Adult Hub TV', sessions: 14, started_sessions: 12, first_frame_p50_ms: 640, first_frame_p95_ms: 1900, rebuffer_count: 2, rebuffer_duration_ms: 400, seek_resume_count: 3, seek_resume_avg_ms: 210, seek_instant_count: 5, dropped_frames: 0, retry_count: 1 }],
    errors: [{ status: 502, kind: 'playback', reason: 'upstream timeout', requests: 2 },
      { status: 404, kind: 'scan', reason: 'missing file', requests: 40 }],
  };
}

const EMPTY = {
  days: 30, quality_days: 14, charts: { by_day: [], by_hour: [], hour_of_day: [], weekday_hour: [] },
  heatmap_days: 14, chart_users: [], chart_channels: [], by_day: [], by_kind: [], by_client: [],
  by_hour: [], hour_of_day: [], by_video: [], by_channel: [],
  start_time: { p50: null, p95: null, samples: 0 },
  quality_summary: { sessions: 0, started_sessions: 0, first_frame_p50_ms: null, first_frame_p95_ms: null,
    rebuffer_count: 0, rebuffer_duration_ms: 0, seek_resume_count: 0, seek_resume_avg_ms: null,
    seek_instant_count: 0, dropped_frames: 0, retry_count: 0 },
  quality_by_device: [], errors: [],
};

function buildDom() {
  const tree = parseFragment(markup);
  const view = tree.querySelector('[data-view="usage"]') || tree;
  const byId = node => {
    if (node.attributes.id) byId.map.set(node.attributes.id, node);
    for (const child of node.children) if (child instanceof El) byId(child);
    return byId.map;
  };
  byId.map = new Map();
  const ids = byId(tree);
  const document = {
    documentElement: new El('html'),
    _listeners: {},
    querySelector(selector) {
      if (selector.startsWith('#')) return ids.get(selector.slice(1)) || null;
      return tree.querySelector(selector);
    },
    querySelectorAll: selector => tree.querySelectorAll(selector),
    createElement: tag => new El(tag),
    createElementNS: (ns, tag) => new El(tag, ns),
    addEventListener(type, handler) { this._listeners[type] = handler; },
  };
  return { tree, view, ids, document, listeners: document._listeners,
    querySelector: selector => document.querySelector(selector),
    querySelectorAll: selector => document.querySelectorAll(selector) };
}

async function run(initialHash, options = {}) {
  const dom = buildDom();
  const history = [];
  const state = { hash: initialHash, calls: [], respond: null };
  const location = { get hash() { return state.hash; }, set hash(value) { state.hash = value.startsWith('#') ? value : `#${value}`; } };
  const AdminV2 = {
    $: selector => dom.document.querySelector(selector),
    create: (tag, className, text) => {
      const node = new El(tag);
      if (className) node.className = className;
      if (text !== undefined) node.textContent = text;
      return node;
    },
    setText: (node, value) => { if (node) node.textContent = value; },
    getJson: async url => {
      state.calls.push(url);
      const answer = (options.answers || [])[state.calls.length - 1];
      if (answer instanceof Error) throw answer;
      if (typeof options.respond === 'function') return options.respond(state.calls.length - 1, url);
      if (answer) return answer;
      // The endpoint reports the window it served and the panel plots that window.
      const served = Number(new URL(url, 'https://admin.invalid').searchParams.get('days')) || 14;
      return { ...state.answer, days: served, heatmap_days: Math.min(served, 14) };
    },
  };
  let raf = 0;
  const sandbox = {
    window: { AdminV2, addEventListener() {} },
    document: dom.document,
    location,
    history: { replaceState: (_s, _t, url) => { const next = String(url); history.push(next); state.hash = next; } },
    Object, Array, Set, Map, Symbol, String, Number, Boolean, Math, Date, JSON, Promise, Error,
    Intl, RegExp, URLSearchParams,
    // The retry backoff is real; a contract run must not sit through it.
    setTimeout: (callback, delay) => setTimeout(callback, Math.min(Number(delay) || 0, 4)),
    clearTimeout, encodeURIComponent, isNaN,
    requestAnimationFrame: callback => { raf += 1; callback(); return raf; },
  };
  state.answer = options.answer || payload();
  vm.runInNewContext(MODULE, sandbox);
  const flush = async () => {
    for (let round = 0; round < 4; round += 1) {
      for (let i = 0; i < 8; i += 1) await Promise.resolve();
      await new Promise(resolve => setTimeout(resolve, 8));
    }
  };
  await flush();
  return { ...dom, state, history, sandbox, AdminV2, flush, navigate: route => dom.listeners['adminv2:navigate']?.({ detail: { route } }) };
}

const text = node => (node ? node.textContent.trim() : '');
const cards = dom => dom.ids.get('usageCards').children.map(node => ({
  kicker: text(node.children[0]), value: text(node.children[1]), sub: text(node.children[2]), title: node.title,
}));
const rowsOf = dom => id => dom.ids.get(id).children.map(row => row.children.map(cell => text(cell)));

(async () => {
  // -- default view: scanner traffic stays out of every play figure ----------
  const run1 = await run('#usage');
  assert.deepEqual(run1.state.calls, ['/admin/usage/summary?days=14'], 'one honest request per load');

  const defaultCards = cards(run1);
  const clientCard = defaultCards.find(card => card.kicker === 'Client traffic');
  assert.equal(clientCard.value, '4.8 MB', 'client traffic is the declared playback total, not the served total');
  assert.notEqual(clientCard.value, `${Math.round(SCAN_BYTES / 1048576)} MB`,
    'scanner bytes are never folded into client traffic');
  assert.equal(clientCard.sub, '16 declared playback and prewarm requests',
    'prewarm receipts and playback requests, nothing else');
  assert.equal(defaultCards.some(card => /Scans/.test(card.kicker)), false,
    'scanner traffic is hidden until it is asked for');
  assert.equal(defaultCards.find(card => card.kicker === 'Failed').value, '2',
    'only declared-playback failures show while scans are hidden');

  const strip = run1.ids.get('usageKinds').children.map(item => text(item));
  assert.equal(strip.some(line => /Scan/.test(line)), false, 'the kind strip hides scans by default');

  const clients = rowsOf(run1)('usageClients');
  assert.deepEqual(clients.length, 1);
  assert.equal(clients[0][3], '16 · 4.8 MB', 'the client row reports declared traffic only');

  assert.deepEqual(rowsOf(run1)('usageVideos'), [['A synthetic film', '12', '4.8 MB', '2026-12-24 09:11']]);
  assert.deepEqual(rowsOf(run1)('usageChannels'), [['Channel A', '12', '4.8 MB']]);
  assert.deepEqual(rowsOf(run1)('usageQuality').length, 1);
  assert.deepEqual(rowsOf(run1)('usageErrors'), [['502', 'Playback', 'upstream timeout', '2']],
    'the failed table keeps scanner rows out until they are shown');

  // -- charts ---------------------------------------------------------------
  // A prewarm is only the accepted receipt: the warmed bytes never pass through
  // usage recording, so with the transfer metric there is nothing honest to plot.
  const daily = run1.ids.get('usageChart');
  const barClasses = () => [...new Set(daily.children
    .filter(node => node.classList.contains('usage-bar')).map(node => node.attributes.class))].sort();
  assert.deepEqual(barClasses(), ['usage-bar usage-bar-playback'],
    'the transfer chart plots only measured traffic');
  assert.equal(daily.children.some(node => node.namespace === 'http://www.w3.org/2000/svg'), true,
    'chart marks are SVG elements, not text');
  assert.ok(daily.children.filter(node => node.classList.contains('usage-bar'))
    .every(bar => bar.children.some(child => child.tagName === 'TITLE')),
    'every bar carries a tooltip with its numbers');
  assert.equal(daily.attributes.viewBox, '0 0 900 260', 'the viewBox follows the host width');
  const axisLabels = node => node.children
    .filter(child => child.classList.contains('usage-axis-label')).map(child => child.textContent);
  assert.match(axisLabels(daily)[4], /B$/, 'the transfer axis still names its unit on the plot');
  assert.equal(text(run1.ids.get('usageDailyTitle')), 'Daily traffic',
    'the chart heading carries no metric subtitle any more');
  assert.equal(run1.ids.get('usageDailyTitle').querySelector('.usage-chart-note'), null,
    'no subtitle element is left under the chart');
  assert.ok(run1.ids.get('usageHourlyChart').children.length > 0, 'the 48-hour chart renders');
  assert.ok(run1.ids.get('usageHourOfDayChart').children.length > 0, 'the hour-of-day chart renders');

  // -- the weekday/hour heatmap ----------------------------------------------
  const grid = run1.ids.get('usageHeatmap');
  const rows = grid.children.filter(row => row.attributes.role === 'row');
  assert.equal(rows.length, 8, 'a header row plus one row per weekday');
  assert.equal(rows.slice(1).every(row => row.children.filter(cell => cell.attributes.role === 'gridcell').length === 24),
    true, 'every row is a full 24-hour line so the grid keeps its shape');
  // The grid is rebuilt on every render, so collect its cells on demand.
  const cellLabels = () => {
    const cells = [];
    const walk = node => {
      if (node.classList?.contains('usage-heat-cell')) cells.push(node.attributes['aria-label']);
      for (const child of node.children) walk(child);
    };
    walk(grid);
    return cells;
  };
  assert.ok(cellLabels().includes('Thu 09:00\u201310:00 UTC \u00b7 12 requests \u00b7 4.8 MB'),
    'a busy cell states its hour, requests and bytes for a screen reader');
  assert.ok(cellLabels().some(label => /0 requests/.test(label)),
    'an idle cell is drawn as part of the retained window, not dropped');
  assert.equal(cellLabels().some(label => /312 requests/.test(label)), false,
    'scanner traffic is absent from the heatmap until it is asked for');
  assert.equal(text(run1.ids.get('usageHeatmapTitle')), 'Activity by weekday and hour',
    'the heatmap heading states nothing beyond its name');
  assert.equal(rows.slice(1).every(row => row.children.filter(cell => cell.attributes.role === 'gridcell').length === 24),
    true, 'and the grid still covers the whole retained week');

  const legendChips = () => run1.querySelector('[data-usage-legend]').children;
  assert.equal(legendChips().length, 2, 'the legend lists the visible kinds only');
  assert.ok(legendChips().every(chip => chip.attributes.title), 'each legend chip states its caveat');

  run1.ids.get('usageMetric').value = 'requests';
  run1.ids.get('usageMetric').dispatch('change', { target: run1.ids.get('usageMetric'), currentTarget: run1.ids.get('usageMetric') });
  await run1.flush();
  assert.deepEqual(barClasses(), ['usage-bar usage-bar-playback', 'usage-bar usage-bar-prewarm'],
    'requests exist for a prewarm even where bytes do not');
  assert.doesNotMatch(axisLabels(daily)[4], /B$/, 'the plotted axis follows the metric, with no note to repeat it');
  assert.match(run1.state.hash, /metric=requests/, 'the metric switch is shareable');
  assert.equal(run1.state.calls.length, 1, 'a metric change is a client-side choice');

  // -- filters and interaction ---------------------------------------------
  const prewarmChip = [...legendChips()].find(chip => chip.textContent.includes('Prewarm'));
  prewarmChip.dispatch('click');
  await run1.flush();
  const pressed = [...legendChips()].find(chip => chip.textContent.includes('Prewarm'))
    .attributes['aria-pressed'];
  assert.equal(pressed, 'false', 'a legend chip is a pressed toggle');
  assert.match(run1.state.hash, /hide=prewarm/, 'the hidden series travels in the address');
  assert.deepEqual(barClasses(), ['usage-bar usage-bar-playback'],
    'hiding a series removes its bars without refetching');
  assert.equal(run1.state.calls.length, 1, 'chart visibility never re-reads the server');

  const dayBars = daily.children.filter(node => node.classList.contains('usage-bar')).length;
  run1.ids.get('usageDays').value = '365';
  run1.ids.get('usageDays').dispatch('change', { target: run1.ids.get('usageDays'), currentTarget: run1.ids.get('usageDays') });
  await run1.flush();
  assert.equal(run1.state.calls.at(-1), '/admin/usage/summary?days=365',
    'the range select re-reads the server');
  assert.match(run1.state.hash, /days=365/, 'the range stays in the address for a shared link');
  const weekBars = daily.children.filter(node => node.classList.contains('usage-bar')).length;
  assert.ok(weekBars > 0 && weekBars < dayBars,
    'a long range buckets days into weeks instead of printing one bar per day');
  assert.equal(text(run1.ids.get('usageDailyTitle')), 'Daily traffic',
    'and it does so without saying it in a subtitle');

  run1.ids.get('usageUser').value = 'bo';
  run1.ids.get('usageUser').dispatch('change', { target: run1.ids.get('usageUser'), currentTarget: run1.ids.get('usageUser') });
  await run1.flush();
  assert.match(run1.state.hash, /user=bo/, 'the user filter is shareable');
  assert.equal(text(run1.ids.get('usageHeatmapTitle')), 'Activity by weekday and hour',
    'the charts narrow without echoing the filter back as text');
  assert.equal(cellLabels().includes('Thu 09:00\u201310:00 UTC \u00b7 0 requests \u00b7 0 B'), true,
    'the heatmap narrows with the chart filters and says so in its note');
  assert.equal(rowsOf(run1)('usageClients').length, 1, 'the client table is not silently filtered by the chart filter');

  const readsAfterRange = run1.state.calls.length;
  run1.ids.get('usageUser').value = '';
  run1.ids.get('usageUser').dispatch('change', { target: run1.ids.get('usageUser'), currentTarget: run1.ids.get('usageUser') });
  await run1.flush();
  assert.equal(run1.state.calls.length, readsAfterRange, 'clearing a chart filter is client-side too');
  assert.equal(cellLabels().includes('Thu 09:00\u201310:00 UTC \u00b7 12 requests \u00b7 4.8 MB'), true,
    'clearing the filter brings the hours back');
  assert.doesNotMatch(run1.state.hash, /user=/, 'a cleared filter leaves the address clean');

  // -- sorting ---------------------------------------------------------------
  const videoBytesHeader = run1.querySelectorAll('[data-usage-sort]')
    .find(button => button.dataset.usageSort === 'videos:requests');
  videoBytesHeader.dispatch('click');
  await run1.flush();
  assert.equal(videoBytesHeader.closest('th').attributes['aria-sort'], 'descending',
    'a clicked column announces its sort order');
  assert.equal(videoBytesHeader.querySelector('.table-sort-indicator').textContent, '↓',
    'the sort arrow matches the order');

  // -- system traffic, when asked for, is labelled as what it is ------------
  const toggle = run1.ids.get('usageInternalToggle');
  toggle.dispatch('click', { currentTarget: toggle });
  await run1.flush();
  assert.equal(toggle.textContent, 'Show system traffic',
    'the label stays put; the state is carried by aria-pressed');
  assert.equal(toggle.attributes['aria-pressed'], 'true', 'the pressed state is announced');
  assert.match(run1.state.hash, /internal=1/, 'the reveal is part of the address');
  assert.equal(run1.state.calls.at(-1), '/admin/usage/summary?days=365&internal=1',
    'showing system traffic asks the server, so totals stay exact');
  assert.doesNotMatch(text(run1.tree), new RegExp(QUOTED.map(phrase => phrase.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')),
    'turning the control on does not restore a removed description');
  const openCards = cards(run1);
  const systemCard = openCards.find(card => /System/.test(card.kicker));
  assert.equal(systemCard.kicker, 'System · not plays', 'system bytes are never presented as plays');
  assert.equal(systemCard.value, '858 MB', 'the revealed figure is the traffic the resolver served itself');
  assert.equal(systemCard.sub, '300 requests', 'the card prints its value and unit, nothing else');
  assert.match(systemCard.title, /Not a play count/, 'the card explains itself on hover');
  assert.equal(openCards.find(card => card.kicker === 'Client traffic').value, '4.8 MB',
    'revealing system traffic does not move the client figure, so no byte is counted twice');
  assert.equal(cards(run1).filter(card => /System/.test(card.kicker)).length, 1,
    'system traffic appears once among the indicators');
  assert.ok(run1.ids.get('usageKinds').children
    .map(node => node.querySelector('.usage-kind-label').textContent)
    .includes('System traffic'), 'the kind strip names the traffic it just added');
  assert.equal(rowsOf(run1)('usageErrors').length, 2, 'system failures appear once they are shown');
  assert.equal(cellLabels().some(label => /312 requests/.test(label)), true,
    'revealing system traffic puts it in the heatmap too, counted with its own hours');
  assert.ok(daily.children.filter(node => node.classList.contains('usage-bar-scan')).length > 0,
    'and it is stacked into the daily chart');
  assert.equal(run1.state.calls.filter(call => /internal=1/.test(call)).length, 1,
    'one click is one read, at the range that is selected');

  // -- the two descriptions are absent once rendered, the other caveats stay --
  assert.equal(run1.ids.get('usageCaveats'), undefined, 'the caveats paragraph is not part of the view');
  assert.doesNotMatch(run1.tree.textContent, /Playback counts only requests|no data, not a zero|daily totals are retained/,
    'a rendered Usage screen shows neither removed description');
  toggle.dispatch('click', { currentTarget: toggle });
  await run1.flush();
  assert.equal(toggle.attributes['aria-pressed'], 'false', 'a second press hides it again');
  assert.doesNotMatch(run1.state.hash, /internal=1/, 'the address follows the state');
  assert.equal(cards(run1).filter(card => /System/.test(card.kicker)).length, 0,
    'hiding it takes the figure back out of the indicators');
  assert.equal(run1.ids.get('usageKinds').children
    .map(node => node.querySelector('.usage-kind-label').textContent)
    .includes('System traffic'), false, 'and out of the kind strip');
  assert.equal(rowsOf(run1)('usageErrors').length, 1, 'its failures leave the table too');
  assert.ok(daily.children.filter(node => node.classList.contains('usage-bar-scan')).length === 0,
    'and out of the daily chart');
  assert.equal(run1.state.calls.at(-1), '/admin/usage/summary?days=365',
    'hiding it re-reads the server at the same range');
  assert.equal(cards(run1).find(card => card.kicker === 'Client traffic').value, '4.8 MB',
    'the client figure is the same on both sides of the toggle');

  // -- what the screen cannot support is still said, but on hover ------------
  assert.equal(run1.querySelectorAll('.usage-chart-note')
    .filter(node => text(node) && node.attributes.role !== 'status').length, 0,
    'no note carries prose; only a live status region may speak');
  const cardTitles = cards(run1).map(card => card.title).filter(Boolean);
  assert.ok(cardTitles.length >= 2, 'every metric card keeps its caveat as a tooltip');
  assert.ok(cardTitles.some(title => /Declared playback only/.test(title)),
    'the playback-only caveat survived as a hover note, not a paragraph');
  for (const item of run1.ids.get('usageKinds').children) {
    assert.ok(item.title.length > 10, 'every kind in the strip carries its caveat');
  }
  for (const chip of legendChips()) {
    assert.ok(chip.attributes.title.length > 10, 'every legend series explains itself on hover');
  }
  assert.equal(run1.querySelectorAll('.usage-card-sub').filter(node => !text(node)).length, 0,
    'and no card is left with an empty description line');

  // -- no data is not zero --------------------------------------------------
  const empty = await run('#usage', { answer: EMPTY });
  const emptyCards = cards(empty);
  assert.equal(emptyCards.find(card => card.kicker === 'Client traffic').value, '—',
    'a range with no recorded client traffic shows no data instead of 0 B');
  assert.match(emptyCards.find(card => card.kicker === 'Client traffic').sub, /no client traffic recorded/,
    'the empty range says so in words');
  assert.equal(emptyCards.find(card => card.kicker === 'Stream start').value, '—');
  assert.equal(emptyCards.find(card => card.kicker === 'First frame').value, '—',
    'a player that never reports is not a fast player');
  assert.equal(text(empty.ids.get('usageClientsEmpty')).length > 0, true, 'the client table shows its empty state');
  assert.equal(empty.ids.get('usageClientsWrap').hidden, true, 'and hides the empty table itself');
  assert.equal(text(empty.ids.get('usageVideosEmpty')), 'No playback traffic in this range.');
  assert.equal(empty.ids.get('usageErrorsWrap').hidden, true);
  assert.equal(empty.ids.get('usageQualityWrap').hidden, true);

  // -- a range that holds nothing but system traffic -------------------------
  const onlyScan = rows => (rows || []).filter(row => row.kind === 'scan');
  const systemRange = payload(14);
  const systemOnly = {
    ...systemRange,
    charts: {
      by_day: onlyScan(systemRange.charts.by_day),
      by_hour: onlyScan(systemRange.charts.by_hour),
      hour_of_day: onlyScan(systemRange.charts.hour_of_day),
      weekday_hour: onlyScan(systemRange.charts.weekday_hour),
    },
    by_day: onlyScan(systemRange.by_day),
    by_kind: onlyScan(systemRange.by_kind),
    by_client: [], by_video: [], by_channel: [], by_hour: [], hour_of_day: [],
    errors: onlyScan(systemRange.errors),
    start_time: EMPTY.start_time,
    quality_summary: EMPTY.quality_summary,
    quality_by_device: [],
  };
  const offOnly = await run('#usage', { answer: systemOnly });
  assert.equal(cards(offOnly).find(card => card.kicker === 'Client traffic').value, '—',
    'system traffic alone is never read as client traffic');
  assert.equal(cards(offOnly).filter(card => /System/.test(card.kicker)).length, 0,
    'and stays out of the panel until the toggle asks for it');
  assert.equal(rowsOf(offOnly)('usageErrors').length, 0, 'its failures are hidden too');
  assert.equal(text(offOnly.ids.get('usageErrorsEmpty')).length > 0, true,
    'with nothing else in range the failures table states no data, not zero');

  const onToggle = offOnly.ids.get('usageInternalToggle');
  onToggle.dispatch('click', { currentTarget: onToggle });
  await offOnly.flush();
  assert.equal(cards(offOnly).find(card => /System/.test(card.kicker)).value, '858 MB',
    'the sample that is only system traffic shows up when asked for');
  assert.equal(text(offOnly.tree).includes('Show system traffic'), true,
    'the control keeps its label and stays visible at that moment');
  assert.doesNotMatch(text(offOnly.tree), /Detailed events are kept|Playback counts only/,
    'and no description comes back for a range that holds nothing else');

  // -- a reload of the revealed state ---------------------------------------
  const reloaded = await run('#usage?days=30&internal=1', { answer: payload(30) });
  assert.equal(reloaded.state.calls[0], '/admin/usage/summary?days=30&internal=1',
    'the address restores both the range and the reveal on the first read');
  assert.equal(reloaded.ids.get('usageInternalToggle').attributes['aria-pressed'], 'true',
    'the control paints as pressed after a reload');
  assert.equal(reloaded.ids.get('usageInternalToggle').textContent, 'Show system traffic',
    'with the same short label, never the old wording');
  assert.equal(reloaded.ids.get('usageDays').value, '30', 'the range select follows the address');
  assert.ok(cards(reloaded).some(card => /System/.test(card.kicker)),
    'the revealed figure is there from the first paint');
  assert.doesNotMatch(text(reloaded.tree), /Detailed events are kept|Playback counts only|Scans \/ undeclared/,
    'a reload of the revealed state still ships no description');

  // -- failure, retry and stale-response races ------------------------------
  const down = new Error('no route to host');
  const unreachable = await run('#usage', { answers: [down, down] });
  assert.equal(unreachable.ids.get('usageFeedback').dataset.state, 'error');
  assert.match(text(unreachable.ids.get('usageFeedback')), /^Could not load usage\. no route to host/,
    'a read failure is reported, not rendered as zeroes');
  assert.equal(text(unreachable.ids.get('usageCards')), '', 'no numbers survive a failed read');

  const flaky = await run('#usage', { answers: [new Error('dropped HTTP/3 connection'), payload()] });
  assert.equal(flaky.state.calls.length, 2, 'one dropped connection is retried before it is surfaced');
  assert.equal(flaky.ids.get('usageFeedback').dataset.state, 'ready', 'and the retry recovers');
  assert.equal(cards(flaky).find(card => card.kicker === 'Client traffic').value, '4.8 MB');

  const raced = await run('#usage', {
    respond: (index, url) => {
      // The older read answers later than the newer one; it must be dropped.
      const served = Number(new URL(url, 'https://admin.invalid').searchParams.get('days')) || 14;
      const stale = index === 0;
      const body = stale
        ? { ...payload(served), by_client: [], by_video: [] }
        : payload(served);
      return new Promise(resolve => setTimeout(() => resolve(body), stale ? 60 : 4));
    },
  });
  raced.ids.get('usageDays').value = '7';
  raced.ids.get('usageDays').dispatch('change', { target: raced.ids.get('usageDays'), currentTarget: raced.ids.get('usageDays') });
  await new Promise(resolve => setTimeout(resolve, 120));
  await raced.flush();
  assert.equal(raced.state.calls.at(-1), '/admin/usage/summary?days=7', 'the range change re-reads');
  assert.equal(raced.ids.get('usageClients').children.length, 1,
    'a superseded response cannot overwrite the numbers on screen');
  assert.equal(raced.ids.get('usageClientsEmpty').hidden, true, 'and cannot flip the table to its empty state');
  assert.equal(raced.ids.get('usageFeedback').dataset.state, 'ready',
    'a superseded load cannot leave the panel mid-flight');

  // -- route ownership ------------------------------------------------------
  const parked = await run('#maintenance?tab=status');
  assert.equal(parked.state.calls.length, 0, 'Usage stays silent while another section is open');
  assert.notEqual(parked.ids.get('usageFeedback').dataset.state, 'loading',
    'and the parked section never starts a load it would have to abandon');
  parked.navigate('usage');
  await parked.flush();
  assert.equal(parked.state.calls.length, 1, 'opening Usage reads it once');
  parked.ids.get('usageRefresh').dispatch('click');
  await parked.flush();
  assert.equal(parked.state.calls.length, 2, 'the refresh button re-reads on demand');
  parked.navigate('library');
  await parked.flush();
  const before = parked.state.calls.length;
  parked.ids.get('usageRefresh').dispatch('click');
  await parked.flush();
  assert.equal(parked.state.calls.length, before, 'a click after leaving the section cannot restart the read');
  assert.equal(text(parked.ids.get('usageUpdated')).startsWith('Updated '), true,
    'the panel states when its numbers were taken');

  // -- the module must tolerate an absent section (no orphan listeners) ------
  const bare = buildDom();
  bare.tree.replaceChildren();
  assert.doesNotThrow(() => vm.runInNewContext(MODULE, {
    window: { AdminV2: { $: () => null, create: () => new El('div'), setText: () => {}, getJson: async () => { throw new Error('unused'); } }, addEventListener() {} },
    document: bare.document, location: { hash: '#library' }, history: { replaceState() {} },
    Object, Array, Set, Map, Symbol, String, Number, Boolean, Math, Date, JSON, Promise, Error,
    Intl, RegExp, URLSearchParams, setTimeout, clearTimeout, encodeURIComponent, isNaN,
    requestAnimationFrame: () => 0,
  }), 'the module degrades quietly when its markup is not on the page');

  console.log('PASS: Usage is a section of its own again — real endpoint, declared playback kept apart '
    + 'from system traffic behind one always-visible toggle, its caveats carried on hover rather '
    + 'than as prose, no data never shown as '
    + 'zero, and its filters, charts, heatmap, tables and sorting all working on synthetic payloads');
})();
