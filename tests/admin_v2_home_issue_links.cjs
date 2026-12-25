const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { adminV2Source, runAdminV2Scripts, sourcesSource } = require('./helpers/admin_v2_scripts.cjs');

let activeDocument = null;
class Element {
  constructor(tag = 'div') {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.listeners = {};
    this.dataset = {};
    this.attributes = {};
    this.style = {};
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.textContent = '';
    this.className = '';
    this.href = '';
    this.isConnected = true;
    this.open = false;
    this.queryResults = new Map();
    this.classList = {
      add: (...names) => { this.className = [...new Set(`${this.className} ${names.join(' ')}`.trim().split(/\s+/))].join(' '); },
      remove: (...names) => { this.className = this.className.split(/\s+/).filter(name => name && !names.includes(name)).join(' '); },
      contains: name => this.className.split(/\s+/).includes(name),
      toggle: (name, force) => {
        const shouldAdd = force === undefined ? !this.classList.contains(name) : force;
        this.classList[shouldAdd ? 'add' : 'remove'](name);
        return shouldAdd;
      },
    };
  }
  addEventListener(type, callback) { this.listeners[type] = callback; }
  add(node) { this.children.push(node); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name] ?? null; }
  removeAttribute(name) { delete this.attributes[name]; }
  querySelectorAll(selector) { return this.queryResults.get(selector) || []; }
  querySelector(selector) { return this.queryResults.get(selector) || null; }
  contains(node) { return this.children.some(child => child === node || child.contains(node)); }
  getClientRects() { return this.hidden ? [] : [{}]; }
  get offsetParent() { return this.hidden ? null : {}; }
  scrollIntoView() {}
  focus() { if (activeDocument) activeDocument.activeElement = this; }
}
const textOf = node => `${node?.textContent || ''} ${(node?.children || []).map(textOf).join(' ')}`.trim();

const html = fs.readFileSync('resolver/templates/admin_v2.html', 'utf8');
const routerSource = adminV2Source();

// The panel sections are the five of 0.8.5 plus the restored Usage. Everything else was
// either retired or folded into one of them.
assert.doesNotMatch(html, /data-view="operational"/, 'the shared operational view is gone');
assert.deepEqual([...html.matchAll(/class="view"[^>]*data-view="([a-z]+)"/g)].map(([, name]) => name),
  ['start', 'library', 'performers', 'sources', 'usage', 'maintenance'],
  'every section exists once, in menu order');
assert.deepEqual([...html.matchAll(/data-route="([a-z]+)"/g)].map(([, name]) => name),
  ['start', 'library', 'performers', 'sources', 'usage', 'maintenance'],
  'the sidebar exposes the sections and nothing else');
assert.doesNotMatch(html, /data-route="(?:automation|jobs|schedules|system)"/,
  'no retired section keeps a menu entry');
assert.match(html, /<a href="#usage" data-route="usage">/, 'Usage is a section of its own address');
for (const gone of ['automationView', 'automationTabList', 'phashCastSettings',
  'librarySuggestionsPane', 'libraryMatchingPane', 'libraryProposalsPane',
  'performerReviewPane', 'performerNameMatchingPane', 'systemSectionTabs', 'fuzzyRows']) {
  assert.ok(!html.includes(`id="${gone}"`), `${gone} must not survive in the template`);
}
for (const script of ['automation.js', 'phash-cast.js', 'proposals.js', 'matching.js',
  'performers.js', 'quality.js']) {
  assert.ok(!html.includes(`assets-v2/${script}`), `${script} must not be loaded by the panel`);
  assert.ok(!fs.existsSync(`resolver/static/admin-v2/${script}`), `${script} must not ship either`);
}
assert.match(html, /assets-v2\/admin-v2-usage\.js/, 'the restored Usage module is loaded by the panel');
assert.match(html, /id="performerDirectoryPane"/, 'People is a single directory screen');
assert.match(html, /id="peopleTitle"/, 'the People section names itself');
assert.deepEqual([...html.matchAll(/<a\b[^>]*data-maintenance-tab="([a-z]+)"/g)].map(([, name]) => name),
  ['tasks', 'schedules', 'backups', 'ml', 'status', 'actions', 'devices'],
  'Maintenance keeps tasks, schedules, backups, ML statistics, service state, actions and devices');
assert.match(html, /<a class="service-status" id="serviceStatus" href="#maintenance\?tab=status"/,
  'the service chip leads to the service state');
assert.match(html, /<a class="service-status active-tasks" id="activeTasks" href="#maintenance"/,
  'the active tasks chip leads to the tasks tab');
assert.match(html, /id="overviewProblemsLine"/, 'the overview states how many problems are open');
assert.match(html, /id="systemCoverage"/, 'catalog coverage lives on the service state');
assert.match(html, /id="legacyScreenNotice"/,
  'a retired address can explain itself instead of rendering an empty screen');
assert.doesNotMatch(html, /Videos in library|Artwork coverage|Active tasks</,
  'the overview does not carry technical coverage tiles');

const elements = new Map([...html.matchAll(/\bid="([^"]+)"/g)].map(([, id]) => [id, new Element('div')]));
const serviceChip = elements.get('serviceStatus');
const chipLabel = new Element('span');
let chipLabelText = 'Checking services…';
let chipLabelWrites = 0;
Object.defineProperty(chipLabel, 'textContent', {
  get: () => chipLabelText,
  set: value => { chipLabelWrites += 1; chipLabelText = String(value); },
});
serviceChip.queryResults.set('span:last-child', chipLabel);

const activeTasksChip = elements.get('activeTasks');
activeTasksChip.dataset.state = 'checking';
activeTasksChip.setAttribute('aria-label', 'Checking tasks. Open Tasks.');
const tasksLabel = new Element('span');
let tasksLabelText = 'Checking tasks…';
let tasksLabelWrites = 0;
Object.defineProperty(tasksLabel, 'textContent', {
  get: () => tasksLabelText,
  set: value => { tasksLabelWrites += 1; tasksLabelText = String(value); },
});
activeTasksChip.queryResults.set('span:last-child', tasksLabel);
const views = [...html.matchAll(/<section\b[^>]*class="[^"]*view[^\"]*"[^>]*data-view="([^"]+)"/g)]
  .map(([, route]) => { const element = new Element('section'); element.dataset.view = route; return element; });
const navLinks = [...html.matchAll(/<a\b[^>]*data-route="([^"]+)"/g)]
  .map(([, route]) => { const element = new Element('a'); element.dataset.route = route; return element; });
const sectionTabLinks = [...html.matchAll(/<nav\b[^>]*class="([^"]*)"[^>]*>([\s\S]*?)<\/nav>/g)]
  .flatMap(([, className, contents]) => [...contents.matchAll(/<a\b[^>]*data-section-tab="([^"]+)"/g)]
    .map(([, tab]) => { const element = new Element('a'); element.className = className; element.dataset.sectionTab = tab; return element; }));
const maintenanceTabLinks = [...html.matchAll(/<a\b[^>]*data-maintenance-tab="([^"]+)"/g)]
  .map(([, tab]) => { const element = new Element('a'); element.dataset.maintenanceTab = tab; return element; });
const documentListeners = new Map();
let lastAdminNavigation = null;
const operationDialog = elements.get('operationDialog');
const metadataDialog = elements.get('metadataDialog');
const detailOverlay = elements.get('detailOverlay');
const openDialogs = [operationDialog, metadataDialog, detailOverlay];
let detailDrawer = null;
const primaryLabels = [...html.matchAll(/<a\b[^>]*data-route="[^"]+"[^>]*>([\s\S]*?)<\/a>/g)]
  .map(([, contents]) => contents.replace(/<span\b[^>]*aria-hidden="true"[^>]*>[\s\S]*?<\/span>/g, '')
    .replace(/<[^>]*>/g, '').replace(/&amp;/g, '&').trim());
assert.ok(navLinks.length === 6, 'the menu has six entries');
assert.deepEqual(navLinks.map(link => link.dataset.route),
  ['start', 'library', 'performers', 'sources', 'usage', 'maintenance'],
  'the primary navigation exposes the sections in order');
assert.deepEqual(primaryLabels, ['Overview', 'Library', 'People', 'Sources', 'Usage', 'Maintenance'],
  'the menu uses the section names');
for (const route of ['start', 'library', 'performers', 'sources', 'usage', 'maintenance']) {
  assert.match(routerSource, new RegExp(`\\b${route}:\\s*\\{\\s*title:`),
    `the router must define the ${route} destination`);
}
assert.match(routerSource, /start: \{ title: 'Overview'/, 'the landing destination is Overview');
assert.match(routerSource, /performers: \{ title: 'People'/, 'the performer catalog is named People');

const detailRenderer = routerSource.slice(routerSource.indexOf('async function loadAvailabilityHistory'), routerSource.indexOf('function duration(value)'));
for (const heading of ['Overview', 'Metadata', 'Files', 'Availability & History']) {
  assert.ok(detailRenderer.includes(`'${heading}'`), `the video detail must expose a ${heading} section`);
}
assert.match(detailRenderer, /Current metadata revision/,
  'the detail makes the revision checked by the override workflow visible');
assert.match(detailRenderer, /Loading availability history/,
  'availability history exposes a loading state');
assert.match(detailRenderer, /Availability history could not be loaded/,
  'availability history exposes a recoverable read error');
assert.match(detailRenderer, /create\('button', 'button button-quiet', 'Edit metadata'\)/,
  'the metadata action label describes all supported editor fields');
assert.doesNotMatch(detailRenderer, /Open file consistency audits|go\('quality'/,
  'removed manual audit screens are not linked from video details');
const document = {
  hidden: false,
  readyState: 'complete',
  activeElement: new Element('body'),
  documentElement: new Element('html'),
  querySelector(selector) {
    if (selector.startsWith('#')) {
      const direct = elements.get(selector.slice(1));
      if (direct) return direct;
      const pending = [...elements.values()];
      while (pending.length) {
        const item = pending.shift();
        if (item.id === selector.slice(1)) return item;
        pending.push(...(item.children || []));
      }
      return null;
    }
    if (selector === '.detail-drawer') return detailDrawer;
    return null;
  },
  querySelectorAll(selector, root) {
    if (root) return root.querySelectorAll(selector);
    if (selector === '.view[data-view]') return views;
    if (selector === '.primary-nav a[data-route]') return navLinks;
    if (selector === '.performer-section-tabs [data-section-tab]') return sectionTabLinks.filter(link => link.className.includes('performer-section-tabs'));
    if (selector === '.catalog-health-tabs [data-section-tab]') return sectionTabLinks.filter(link => link.className.includes('catalog-health-tabs'));
    if (selector === '#maintenanceTabList [data-maintenance-tab]') return maintenanceTabLinks;
    if (selector === 'dialog[open]') return openDialogs.filter(dialog => dialog.open);
    return [];
  },
  createElement(tag) { return new Element(tag); },
  addEventListener(type, callback) { documentListeners.set(type, callback); },
  dispatchEvent(event) { if (event.type === 'adminv2:navigate') lastAdminNavigation = event; },
};
activeDocument = document;
detailDrawer = new Element('aside');
detailDrawer.className = 'detail-drawer';
const libraryFields = new Map(['q', 'channel_id', 'studio', 'performer', 'tag', 'availability', 'missing', 'sort']
  .map(name => { const field = new Element(name === 'availability' || name === 'sort' ? 'select' : 'input'); field.name = name; field.value = ''; return [name, field]; }));
const libraryForm = elements.get('libraryFilters');
libraryForm.elements = { namedItem: name => libraryFields.get(name) || null };
libraryForm.reset = () => { for (const [name, field] of libraryFields) field.value = name === 'sort' ? 'first_seen' : ''; };

const issues = [
  { kind: 'source_failure', severity: 'high', title: 'Channel failed', action: { label: 'Open source', route: '/admin/v2/?source_id=telegram%3A1#sources' } },
  { kind: 'sync_never_run', severity: 'low', title: 'Channel never synced', action: { label: 'Open source', route: '/admin/v2/?source_id=telegram%3A2#sources' } },
  { kind: 'sync_backlog', severity: 'medium', title: 'Sync queue is old', action: { label: 'Review queue', route: '/admin/v2/?job_state=queued&job_action=sync#maintenance' } },
  { kind: 'job_failure', severity: 'high', title: 'Task failed', action: { label: 'Open task', route: '/admin/v2/?job_id=task-9#maintenance' } },
  { kind: 'job_stalled', severity: 'high', title: 'Task may be stalled', action: { label: 'Open task details', route: '/admin/v2/?job_id=task-10#maintenance' } },
  { kind: 'unavailable_video', severity: 'medium', title: 'Unavailable video', action: { label: 'Review unavailable', route: '/admin/v2/#library?availability=unavailable' } },
  { kind: 'quality_finding', severity: 'medium', title: 'Artwork files are missing', count: 7,
    action: { label: 'Open System status', route: '/admin/v2/#maintenance?tab=status' } },
  { kind: 'backup', severity: 'high', title: 'Database backup is overdue', action: { label: 'Review backups', route: '/admin/v2/#maintenance?tab=backups' } },
  { kind: 'system', severity: 'low', title: 'Unsafe external issue', action: { label: 'Open external site', route: 'https://example.invalid/' } },
];
// The server summarizes the complete open set before filtering and pagination; the client only renders it.
const problemSummary = {
  total_open: 9,
  groups_total: 7,
  incomplete: false,
  groups: [
    { kind: 'job_failure', operation_id: 'sync', severity: 'high', label: 'Task failed — sync',
      occurrences: 12, objects: 4, last_seen: '2026-10-14T08:30:00+00:00',
      action: { label: 'Review failures', route: '/admin/v2/?job_state=failed&job_action=sync#maintenance' } },
    { kind: 'sync_failure', operation_id: 'telegram:1', severity: 'high', label: 'Channel failed — Action Channel',
      occurrences: 3, objects: 1, last_seen: '2026-10-14T09:00:00+00:00',
      action: { label: 'Open source', route: '/admin/v2/?source_id=telegram%3A1#sources' } },
    { kind: 'backup', operation_id: 'backup', severity: 'high', label: 'Database backup is overdue',
      occurrences: 1, objects: 1, last_seen: '2026-10-14T05:00:00+00:00',
      action: { label: 'Review backups', route: '/admin/v2/#maintenance?tab=backups' } },
    { kind: 'quality_finding', operation_id: 'video-9', severity: 'medium', label: 'Artwork files are missing',
      occurrences: 7, objects: 7, last_seen: '2026-10-14T07:00:00+00:00',
      action: { label: 'Open System status', route: '/admin/v2/#maintenance?tab=status' } },
    { kind: 'sync_backlog', operation_id: 'sync', severity: 'medium', label: 'Sync queue is old',
      occurrences: 40, objects: 1, last_seen: '2026-10-14T06:00:00+00:00',
      action: { label: 'Review queue', route: '/admin/v2/?job_state=queued&job_action=sync#maintenance' } },
  ],
};
const FIRST_PAGE_SIZE = 2;
const calls = [];
let failCapabilities = false;
let failStatus = false;
let failQualitySummary = false;
let failBackups = false;
let backupFixture = {
  ok: true, inventory_available: true, restore_test_available: false,
  items: [{ name: 'adulthub-nightly.dump.gz', created_at: '2026-12-17T03:00:00Z', state: 'verified',
    verification: { verified_ok: true, checksum_status: 'valid', verified_at: '2026-12-17T03:05:00Z' } }],
  latest: { name: 'adulthub-nightly.dump.gz', created_at: '2026-12-17T03:00:00Z', state: 'verified',
    verification: { verified_ok: true, checksum_status: 'valid', verified_at: '2026-12-17T03:05:00Z' } },
  history: { verifications: [], restore_tests: [], issues: [] },
};
let failJobs = false;
let writableCapabilities = false;
let issueFeedIncomplete = false;
let failIssueFeed = false;
let malformedIssueFeed = false;
const syncFixture = {
  available: true, running: false, freshness: 'fresh', last_success: true, history_available: true,
  last_run: { started_at: '2026-10-14T09:40:00+00:00', ended_at: '2026-10-14T10:00:00+00:00', success: true },
};
let activeJobsFixture = { ok: true, jobs: [], total: 0, active_total: 4, available: true };
async function fetch(url) {
  calls.push(String(url));
  if (failCapabilities && String(url).endsWith('/capabilities')) return { ok: false, status: 503, json: async () => ({ detail: 'unavailable' }) };
  if (failStatus && (String(url).endsWith('/status') || String(url).endsWith('/status/sync'))) return { ok: false, status: 503, json: async () => ({ detail: 'unavailable' }) };
  let payload;
  const parsedUrl = new URL(String(url), 'http://localhost');
  if (parsedUrl.pathname === '/admin/api/v2/issues') {
    if (failIssueFeed) return { ok: false, status: 503, json: async () => ({ detail: 'unavailable' }) };
    const filtered = issues.filter(issue => (!parsedUrl.searchParams.get('severity') || issue.severity === parsedUrl.searchParams.get('severity'))
      && (!parsedUrl.searchParams.get('kind') || issue.kind === parsedUrl.searchParams.get('kind')));
    const offset = Number(parsedUrl.searchParams.get('offset') || 0);
    // Only the first page is short so "Load more" appends the remaining fixtures.
    const page = offset === 0 ? filtered.slice(0, FIRST_PAGE_SIZE) : filtered.slice(offset);
    payload = {
      ok: true,
      items: page,
      total: malformedIssueFeed ? null : filtered.length,
      truncated: offset + page.length < filtered.length,
      summary: { ...problemSummary, incomplete: issueFeedIncomplete },
      data: { incomplete: issueFeedIncomplete },
    };
  }
  else if (parsedUrl.pathname === '/admin/api/v2/backups') {
    if (failBackups) return { ok: false, status: 503, json: async () => ({ detail: 'unavailable' }) };
    payload = backupFixture;
  }
  else if (parsedUrl.pathname === '/admin/api/v2/quality/summary') {
    if (failQualitySummary) return { ok: false, status: 503, json: async () => ({ error: 'unavailable' }) };
    payload = { ok: true, latest_audit: { created_at: '2026-10-14T09:00:00+00:00' } };
  }
  else if (parsedUrl.pathname === '/admin/api/v2/status/sync') payload = { ok: true, sync: syncFixture };
  else if (parsedUrl.pathname === '/admin/api/v2/capabilities') payload = {
    ok: true, actions_enabled: writableCapabilities, worker: { available: true }, worker_ready: true,
    read_only_reason: writableCapabilities ? undefined : 'admin_disabled',
  };
  else if (parsedUrl.pathname === '/admin/api/v2/status') payload = {
    ok: true,
    db: { db_ok: true, database_backend: 'PostgreSQL', videos_total: 1234, fresh_24h: 12, artwork_total: 987, oshash_total: 1199, phash_total: 321 },
    sync: syncFixture,
    runtime: { status: 'ok', version: '1.2.3', cache_entries: 5, providers: ['telegram'] },
    attention: { pending_tasks: 4 },
    alerts: { available: true, items: [{ kind: 'failed_jobs', severity: 'warning', count: 7, threshold: 5,
      message: '7 background tasks failed in the last 24 hours (threshold 5).' }] },
  };
  else if (String(url).includes('/library/videos?')) {
    const parsed = new URL(String(url), 'http://localhost');
    const offset = Number(parsed.searchParams.get('offset') || 0);
    payload = {
      ok: true,
      items: Array.from({ length: 50 }, (_, index) => ({ id: `video-${offset + index + 1}`, title: `Video ${offset + index + 1}`, studio: 'Fixture studio' })),
      page: { offset, total: 100, total_exact: true },
      data: { available: true, stale: false, incomplete: false },
    };
  }
  else if (String(url).includes('/status/job-counts')) {
    if (failJobs) return { ok: false, status: 503, json: async () => ({ detail: 'unavailable' }) };
    payload = activeJobsFixture;
  }
  else throw new Error(`Unexpected request: ${url}`);
  return { ok: true, status: 200, json: async () => payload };
}
const location = { href: 'http://localhost/admin/v2/?campaign=keep#start', hash: '#start', search: '?campaign=keep' };
const windowListeners = new Map();
const historyUrls = [location.href];
let historyIndex = 0;
function setLocation(value) {
  const url = new URL(String(value), location.href);
  location.href = url.href; location.hash = url.hash; location.search = url.search;
}
function resetHistory(value) {
  setLocation(value); historyUrls.splice(0, historyUrls.length, location.href); historyIndex = 0;
}
let timerSequence = 0;
const timers = new Map();
let savedViewsFixture = null;
function runLatestTimer() {
  const entry = [...timers.entries()].at(-1);
  assert.ok(entry, 'a debounced Library load should be scheduled');
  timers.delete(entry[0]); entry[1]();
}
const history = {
  pushState(_state, _title, value) {
    const url = new URL(String(value), location.href);
    historyUrls.splice(historyIndex + 1);
    historyUrls.push(url.href); historyIndex += 1; setLocation(url);
  },
  replaceState(_state, _title, value) {
    const url = new URL(String(value), location.href);
    historyUrls[historyIndex] = url.href; setLocation(url);
  },
  back() {
    if (historyIndex <= 0) return;
    historyIndex -= 1; setLocation(historyUrls[historyIndex]); windowListeners.get('popstate')?.();
  },
  forward() {
    if (historyIndex + 1 >= historyUrls.length) return;
    historyIndex += 1; setLocation(historyUrls[historyIndex]); windowListeners.get('popstate')?.();
  },
};
const context = {
  document, location, fetch, URL, URLSearchParams, Headers, AbortController, Intl, Date, Number, String, Boolean,
  Promise, Map, Set, Math, JSON, Array, Object, RegExp, Error, console,
  localStorage: { getItem: () => savedViewsFixture, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  window: { AdminV2: {} },
  history,
  matchMedia: () => ({ matches: false }),
  CustomEvent: class { constructor(type, options) { this.type = type; this.detail = options?.detail; } },
  Option: class { constructor(text, value) { this.text = text; this.value = value; } },
  setTimeout(callback) { const id = ++timerSequence; timers.set(id, callback); return id; },
  clearTimeout(id) { timers.delete(id); }, setInterval: () => 1, clearInterval() {},
  requestAnimationFrame: callback => callback(),
  addEventListener(type, callback) { windowListeners.set(type, callback); },
};
(async () => {
  vm.runInNewContext(fs.readFileSync('resolver/static/admin-v2/header-status.js', 'utf8'), context);
  runAdminV2Scripts(context);
  const flush = async (ticks = 5) => {
    for (let index = 0; index < ticks; index += 1) await new Promise(resolve => setImmediate(resolve));
  };
  const refresh = async () => {
    documentListeners.get('click')({ target: { closest: selector => selector === '[data-action]' ? { dataset: { action: 'refresh-status' } } : null } });
    await flush();
  };
  await flush();

  // ---------------------------------------------------------------- Overview
  const tiles = () => elements.get('statusCards').children;
  const tileLabels = () => tiles().map(card => card.children[0].children[0].textContent);
  const tileValue = index => tiles()[index]?.children[1].textContent;
  const tileCaption = index => tiles()[index]?.children[2]?.textContent;
  const tileTone = index => tiles()[index]?.dataset.tone;
  assert.deepEqual(tileLabels(), ['Library', 'Synchronization', 'Backup', 'Restore test'],
    'the overview answers four questions: how big is the library, did the sync run, is the backup good, does it restore');
  assert.equal(tileValue(0), '1,234', 'the library tile reports the catalog size');
  assert.match(tileCaption(0), /12 added in the last 24 h/, 'the library tile says how much is new');
  assert.equal(tileValue(1), 'Finished', 'a finished run reports its outcome, not just a colour');
  assert.match(tileCaption(1), /^Last run /, 'the sync tile says when the last run finished');
  assert.equal(tileValue(2), 'Verified', 'a verified checksum is stated as such');
  assert.match(tileCaption(2), /checksum valid/, 'the backup tile names the checksum, not a restore result');
  assert.equal(tileValue(3), 'Not configured',
    'a missing restore target is reported as configuration, and not as a failure');
  assert.equal(tileTone(3), 'unknown', 'a skipped restore test is neither green nor red');

  // The problem count is a sentence, not a fifth tile: the tiles stay about the library.
  assert.equal(elements.get('overviewProblemsLine').textContent, '9 open problems.',
    'the overview states how many problems are open');
  assert.doesNotMatch(html, /Videos in library|Artwork coverage/,
    'technical coverage counts are not on the overview any more');

  // A backup that cannot be read is "unknown" — never "fine".
  backupFixture = { ok: true, inventory_available: false, items: [], latest: null };
  await refresh();
  assert.equal(tileValue(2), 'Unknown', 'an unreadable backup directory is unknown, not verified');
  assert.match(tileCaption(2), /cannot be listed/, 'the tile explains why the state is unknown');
  backupFixture = { ok: true, inventory_available: true, items: [], latest: null };
  await refresh();
  assert.equal(tileValue(2), 'None', 'no backup file is reported as none');
  backupFixture = { ok: true, inventory_available: true, restore_test_available: true,
    items: [{ name: 'b.gz', created_at: '2026-12-17T03:00:00Z', state: 'verification_failed',
      verification: { verified_ok: false, checksum_status: 'mismatch' } }],
    latest: { name: 'b.gz', created_at: '2026-12-17T03:00:00Z', state: 'verification_failed',
      verification: { verified_ok: false, checksum_status: 'mismatch' } },
    history: { verifications: [], restore_tests: [{ outcome: 'passed', finished_at: '2026-12-17T04:00:00Z' }] } };
  await refresh();
  assert.equal(tileValue(2), 'Checksum failed', 'a bad checksum is named as such');
  assert.equal(tileTone(2), 'danger', 'a bad checksum is a failure, not a warning');
  assert.equal(tileValue(3), 'Passed', 'a restore test is counted separately from the checksum');
  failBackups = true;
  await refresh();
  assert.equal(tileValue(2), 'Unknown', 'a failed backup read is unknown');
  assert.equal(tileValue(3), 'Unknown', 'a failed backup read leaves the restore state unknown too');
  failBackups = false;
  backupFixture = { ok: true, inventory_available: true, available: true, restore_test_available: false,
    items: [{ name: 'adulthub-nightly.dump.gz', created_at: '2026-12-17T03:00:00Z', state: 'verified',
      verification: { verified_ok: true, checksum_status: 'valid', verified_at: '2026-12-17T03:05:00Z' } }],
    latest: { name: 'adulthub-nightly.dump.gz', created_at: '2026-12-17T03:00:00Z', state: 'verified',
      verification: { verified_ok: true, checksum_status: 'valid', verified_at: '2026-12-17T03:05:00Z' } },
    history: { verifications: [], restore_tests: [], issues: [] } };
  await refresh();

  // ----------------------------------------------------- problems, no queues
  const groupRows = elements.get('problemGroups').children;
  assert.equal(groupRows.length, problemSummary.groups.length + 1,
    'the overview shows the returned group summaries plus the overflow note');
  const firstGroup = groupRows[0];
  assert.equal(textOf(firstGroup.children[1].children[0]), 'Task failed — sync',
    'a group is named by its problem and operation');
  assert.equal(firstGroup.children[3].tagName, 'A', 'every group carries one concrete next step');
  assert.equal(firstGroup.children[3].href, '/admin/v2/?job_state=failed&job_action=sync#maintenance',
    'the next step goes to the tasks list of the maintenance section');
  const rows = elements.get('attentionList').children;
  assert.equal(rows.length, FIRST_PAGE_SIZE, 'the full list renders one page at a time');
  elements.get('issuesLoadMore').listeners.click();
  await flush();
  assert.equal(elements.get('attentionList').children.length, issues.length, 'Load more appends the rest');
  const links = elements.get('attentionList').children.flatMap(row => row.children)
    .filter(child => child.tagName === 'A').map(link => link.getAttribute('aria-label'));
  assert.ok(links.every(label => label), 'every rendered issue link has an accessible name');
  assert.equal(links.length, issues.length - 1, 'the unsafe external action is the only one without a link');
  assert.equal(elements.get('overviewProblemsLine').textContent, '9 open problems.',
    'paging the list does not change the headline count');

  failIssueFeed = true;
  await refresh();
  assert.equal(elements.get('overviewProblemsLine').textContent, 'The problem count could not be read.',
    'a failed issue read is reported as unknown, not as zero problems');
  assert.match(textOf(elements.get('problemGroups')), /Problem summaries unavailable\./,
    'a failed read does not leave the previous groups looking current');
  failIssueFeed = false;
  const emptySnapshot = { total_open: 0, groups_total: 0, groups: [], incomplete: false };
  Object.assign(problemSummary, emptySnapshot);
  issues.length = 0;
  await refresh();
  assert.equal(elements.get('overviewProblemsLine').textContent, '0 open problems.',
    'a library without problems reports zero, which is different from unknown');
  assert.match(textOf(elements.get('problemGroups')), /No problems need attention\./,
    'an empty problem set is reported as empty, not as an error');
  location.reload = null;
  await refresh();

  // ------------------------------------------------------------ the router
  assert.equal(calls.some(url => url.includes('/automation')), false,
    'the panel never asks the automation API again');
  assert.equal(calls.some(url => url.includes('/phash-cast')), false,
    'the panel never asks the face-analysis API again');

  const onHashChange = windowListeners.get('hashchange');
  assert.equal(typeof onHashChange, 'function', 'the router listens for direct hash navigation');
  const visibleViews = () => views.filter(view => !view.hidden).map(view => view.dataset.view);
  const activeNav = () => navLinks.filter(link => link.getAttribute('aria-current') === 'page')
    .map(link => link.dataset.route);
  const expected = {
    start: ['Overview', 'Overview'],
    library: ['Library', 'Library'],
    performers: ['People', 'People'],
    sources: ['Sources', 'Sources'],
    usage: ['Usage', 'Usage'],
    maintenance: ['Maintenance', 'Maintenance'],
    'maintenance?tab=schedules': ['Maintenance', 'Maintenance'],
    'maintenance?tab=backups': ['Maintenance', 'Maintenance'],
    'maintenance?tab=status': ['Maintenance', 'Maintenance'],
    'maintenance?tab=devices': ['Maintenance', 'Maintenance'],
  };
  for (const [hash, [view, crumb]] of Object.entries(expected)) {
    location.hash = `#${hash}`;
    onHashChange();
    const route = hash.split('?')[0];
    assert.deepEqual(visibleViews(), [route], `#${hash} shows only its own section`);
    assert.deepEqual(activeNav(), [route], `#${hash} marks its section in the menu`);
    assert.equal(elements.get('crumbCurrent').textContent, crumb, `#${hash} names the section`);
  }

  // Retired sections keep working as links, and say what happened.
  const redirects = [
    ['#automation', '#start'],
    ['#automation?tab=phash-cast', '#start'],
    ['#schedules', '#maintenance?tab=schedules'],
    ['#jobs', '#maintenance?tab=tasks'],
    ['#jobs?tab=history', '#maintenance?tab=tasks&view=history'],
    ['#system', '#maintenance?tab=status'],
    ['#system?tab=backups', '#maintenance?tab=backups'],
    ['#system?tab=devices', '#maintenance?tab=devices'],
    ['#system?tab=maintenance', '#maintenance?tab=actions'],
    ['#system?tab=sync', '#sources?tab=history'],
    ['#performers?tab=review', '#performers'],
    ['#performers?tab=name-variants', '#performers'],
    ['#library?tab=suggestions', '#library'],
    ['#library?tab=proposals', '#library'],
    ['#library?tab=matching', '#library'],
    ['#library?tab=quarantine', '#library?tab=quarantine'],
    ['#people', '#performers'],
  ];
  for (const [from, to] of redirects) {
    location.hash = from;
    onHashChange();
    assert.equal(location.hash, to, `${from} must move to ${to}`);
  }
  location.hash = '#automation';
  onHashChange();
  assert.equal(elements.get('legacyScreenNotice').hidden, false,
    'a retired address explains itself instead of failing silently');
  assert.match(textOf(elements.get('legacyScreenNotice')), /no longer part of the admin panel/,
    'the notice says the screen is gone, not that the work stopped');
  assert.equal(calls.some(url => /automation|phash-cast/.test(url)), false,
    'following a retired address must not wake a retired controller');

  // A queue tab that no longer exists must not be recreated by the router.
  location.hash = '#library?tab=suggestions';
  onHashChange();
  assert.deepEqual(visibleViews(), ['library'], 'the removed queue lands on Library');
  assert.equal(elements.get('libraryVideosPane').hidden, false, 'and shows the film list');

  // Back and Forward must not loop between a retired address and its target.
  location.hash = '#jobs';
  onHashChange();
  const settled = location.hash;
  history.back();
  await flush();
  history.forward();
  await flush();
  assert.equal(location.hash, settled, 'Forward returns to the canonical address without a rewrite loop');

  console.log('PASS: the sections including Usage route on their own addresses, retired ones explain themselves');
})();
