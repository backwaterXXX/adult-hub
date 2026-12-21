const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
  constructor(tagName = 'div') {
    this.tagName = tagName;
    this.children = [];
    this.listeners = {};
    this.className = '';
    this.textContent = '';
    this.value = '';
    this.hidden = false;
    this.href = '';
    this.attributes = {};
  }
  addEventListener(type, cb) { this.listeners[type] = cb; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; this.textContent = ''; }
  setAttribute(name, val) { this.attributes[name] = String(val); }
}

function allText(node) {
  let parts = [];
  if (node.textContent) parts.push(node.textContent);
  for (const child of node.children || []) parts = parts.concat(allText(child));
  return parts.join(' ');
}

(async () => {
  const ids = [
    'systemStatusView', 'systemProbeRows', 'systemCoverage', 'systemStatusChecked',
    'systemRecentFailures', 'systemPlaybackSummary', 'systemPlaybackRows', 'systemPlaybackCauseFilter',
  ];
  const elements = Object.fromEntries(ids.map(id => [id, new Element()]));
  const docListeners = {};

  const document = {
    querySelector: sel => (sel.startsWith('#') ? elements[sel.slice(1)] || null : null),
    createElement: tag => new Element(tag),
    addEventListener(type, cb) {
      docListeners[type] = docListeners[type] || [];
      docListeners[type].push(cb);
    },
  };

  const sessionPayload = {
    ok: true,
    summary: {
      sessions: 2,
      first_frame_p50_ms: 420,
      first_frame_p95_ms: 1950,
      seek_resume_avg_ms: 310,
      stalls_per_hour: 2.5,
      rebuffer_count: 2,
      rebuffer_duration_ms: 4000,
      post_cancel_bytes: 262144,
    },
    server_buffer_advice: { target_buffer_seconds: 20, reason: 'balanced' },
    sessions: [
      {
        session_id: 's1',
        video_title: 'Test Movie',
        client_platform: 'android_tv',
        root_cause: 'source_delay',
        root_cause_reason: 'Upstream Telegram latency during session',
        first_frame_ms: 1950,
        seek_resume_avg_ms: 310,
        rebuffer_count: 2,
        stalls_per_hour: 2.5,
        post_cancel_bytes: 262144,
        recorded_at: '2026-12-21T14:00:00Z',
      },
    ],
  };

  const window = {
    AdminV2: {
      currentRoute: () => ({ route: 'maintenance', maintenanceTab: 'status' }),
      async getJson(path) {
        if (path.endsWith('/diagnostics/probes')) return { services: [{ service: 'postgresql', status: 'healthy', elapsed_ms: 2 }], checked_at: '2026-12-21T14:00:00Z' };
        if (path.includes('/tasks')) return { tasks: [] };
        if (path.includes('/playback/sessions')) return sessionPayload;
        return {};
      },
    },
  };

  vm.runInNewContext(fs.readFileSync('resolver/static/admin-v2/diagnostics.js', 'utf8'), {
    window,
    document,
    encodeURIComponent,
    Date,
    Number,
    String,
    Map,
    Array,
    Boolean,
  });

  await new Promise(r => setTimeout(r, 20));
  const summaryText = allText(elements.systemPlaybackSummary);
  assert.match(summaryText, /420 ms \/ 1950 ms/, 'must show p50/p95 first frame latency');
  assert.match(summaryText, /2\.5\/h/, 'must show stalls per hour KPI');
  assert.match(summaryText, /256 KB/, 'must show post-cancel transfer');

  const rowsText = allText(elements.systemPlaybackRows);
  assert.match(rowsText, /Test Movie \(android_tv\)/);
  assert.match(rowsText, /Source delay/);
  console.log('PASS: Admin V2 System Status renders Stage 4 correlated playback sessions and KPIs');
})().catch(err => { console.error(err); process.exitCode = 1; });
