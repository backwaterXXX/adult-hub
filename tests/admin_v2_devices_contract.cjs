// Contract for the Devices panel: it lists pairing codes an operator still has
// to approve, lists the sessions already handed out, and can cut a device off.
'use strict';
const assert = require('node:assert');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.className = '';
    this.attributes = {};
    this.listeners = {};
    this._text = '';
    this.type = '';
  }
  append(...nodes) { this.children.push(...nodes); }
  addEventListener(type, handler) { this.listeners[type] = handler; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name]; }
  replaceChildren(...nodes) { this.children = nodes; }
  set textContent(value) { this._text = String(value); }
  get textContent() { return this._text + this.children.map(child => child.textContent).join(' '); }
  querySelectorAll() { return []; }
}

const hosts = new Map();
for (const id of ['#devicesPendingRows', '#devicesSessionRows', '#devicesFeedback', '#devicesRefresh']) {
  hosts.set(id, new Element('div'));
}

const document = {
  querySelector: selector => hosts.get(selector) || null,
  createElement: tag => new Element(tag),
};

const gets = [];
const posts = [];
let pendingPayload = { pending: [], count: 0 };
let sessionsPayload = { sessions: [], count: 0 };
let failLoad = null;

const AdminV2 = {
  setFeedback: (host, message, kind) => { host.feedback = { message, kind: kind || 'status' }; },
  getJson: async url => {
    if (failLoad) throw new Error(failLoad);
    gets.push(url);
    return url.includes('/pending') ? pendingPayload : sessionsPayload;
  },
  postJson: async (url, body) => {
    posts.push({ url, body });
    return { ok: true };
  },
};

const window = { AdminV2 };
const source = fs.readFileSync('resolver/static/admin-v2/devices.js', 'utf8');
vm.runInNewContext(source, { window, document, Object, Number, String, Boolean, Date, Promise, Error, encodeURIComponent });

const lastCell = row => row.children[row.children.length - 1];
const buttonOf = row => lastCell(row).children[0];

(async () => {
  assert.equal(typeof window.AdminV2.loadDevices, 'function', 'the panel exposes its loader to the router');

  // Empty database: both tables say so instead of staying blank.
  await window.AdminV2.loadDevices();
  assert.deepEqual(gets, ['/admin/api/v2/pairing/pending', '/admin/api/v2/pairing/sessions']);
  assert.match(hosts.get('#devicesPendingRows').children[0].textContent, /No device is waiting for approval/);
  assert.match(hosts.get('#devicesSessionRows').children[0].textContent, /No device is paired yet/);
  assert.match(hosts.get('#devicesFeedback').feedback.message, /0 waiting for approval/);

  // One waiting code and two sessions, one of them already revoked.
  gets.length = 0;
  pendingPayload = {
    count: 1,
    pending: [{
      id: 'p1', pairing_code: 'ABCD1234', device_name: 'Living Room TV',
      device_id: 'tv-lr-1', client_ip: '192.168.1.50',
      status: 'pending', created_at: '2026-12-12T10:00:00+00:00', expires_at: '2026-12-12T10:05:00+00:00',
    }],
  };
  sessionsPayload = {
    count: 2,
    sessions: [
      {
        id: 's/1', device_name: 'Kitchen TV', device_id: 'tv-k-1',
        created_at: '2026-12-11T20:00:00+00:00', access_expires_at: '2026-12-11T21:00:00+00:00',
        refresh_expires_at: '2027-01-10T20:00:00+00:00', revoked_at: null,
      },
      {
        id: 's2', device_name: 'Old Phone', device_id: 'phone-1',
        created_at: '2026-12-01T20:00:00+00:00', access_expires_at: '2026-12-01T21:00:00+00:00',
        refresh_expires_at: '2027-01-01T20:00:00+00:00', revoked_at: '2026-12-02T09:00:00+00:00',
      },
    ],
  };
  await window.AdminV2.loadDevices();

  const pendingRows = hosts.get('#devicesPendingRows').children;
  assert.equal(pendingRows.length, 1);
  assert.match(pendingRows[0].textContent, /ABCD1234/, 'the code the television shows must be readable');
  assert.match(pendingRows[0].textContent, /Living Room TV/);
  assert.match(pendingRows[0].textContent, /192\.168\.1\.50/);
  assert.equal(pendingRows[0].children[0].getAttribute('data-label'), 'Code',
    'every cell carries a column label for the stacked mobile layout');
  assert.equal(buttonOf(pendingRows[0]).textContent, 'Approve', 'each waiting code has an approve action');

  const sessionRows = hosts.get('#devicesSessionRows').children;
  assert.equal(sessionRows.length, 2);
  assert.match(sessionRows[0].textContent, /Kitchen TV/);
  assert.match(sessionRows[0].textContent, /Active/);
  assert.equal(buttonOf(sessionRows[0]).textContent, 'Revoke', 'a live device can be cut off');
  assert.match(sessionRows[1].textContent, /Revoked/, 'an already revoked device says so');
  assert.equal(lastCell(sessionRows[1]).textContent, '—',
    'a revoked device offers no second revoke, which would 404');
  assert.match(hosts.get('#devicesFeedback').feedback.message, /1 waiting for approval, 2 paired devices/);

  // Approving posts the code the television shows, then reloads both lists.
  gets.length = 0;
  posts.length = 0;
  await buttonOf(pendingRows[0]).listeners.click();
  assert.deepEqual(posts, [{ url: '/admin/api/v2/pairing/approve', body: { pairing_code: 'ABCD1234' } }]);
  assert.equal(gets.length, 2, 'the panel reloads after a decision, so the code disappears');
  assert.match(hosts.get('#devicesFeedback').feedback.message, /Approved ABCD1234/);

  // Revoking targets the session id, escaped.
  posts.length = 0;
  await buttonOf(sessionRows[0]).listeners.click();
  assert.deepEqual(posts, [{ url: '/admin/api/v2/pairing/sessions/s%2F1/revoke', body: {} }]);
  assert.match(hosts.get('#devicesFeedback').feedback.message, /Device revoked/);

  // A dead resolver is reported, not swallowed.
  failLoad = 'Network down';
  await window.AdminV2.loadDevices();
  assert.equal(hosts.get('#devicesFeedback').feedback.kind, 'error');
  assert.match(hosts.get('#devicesFeedback').feedback.message, /Network down/);
  failLoad = null;

  const template = fs.readFileSync('resolver/templates/admin_v2.html', 'utf8');
  for (const id of ['systemDevicesView', 'devicesPendingRows', 'devicesSessionRows', 'devicesRefresh', 'devicesFeedback']) {
    assert.ok(template.includes(`id="${id}"`), `the panel owns #${id}`);
  }
  assert.ok(template.includes('data-system-tab="devices"'), 'devices is a bookmarkable System tab');
  assert.ok(template.includes('src="/admin/assets-v2/devices.js"'), 'the panel script must be loaded');
  assert.ok(template.indexOf('assets-v2/devices.js') < template.indexOf('assets-v2/admin-v2-main.js'),
    'devices.js must load before admin-v2-main.js freezes the AdminV2 namespace');

  const core = fs.readFileSync('resolver/static/admin-v2/admin-v2-core.js', 'utf8');
  assert.ok(core.includes("['backups', 'maintenance', 'devices'].includes(tab)"),
    'the router must keep the devices tab instead of falling back to status');
  assert.ok(core.includes("$('#systemDevicesView').hidden = route !== 'system' || systemTab !== 'devices';"),
    'the router must toggle the devices view');
  assert.ok(core.includes('window.AdminV2.loadDevices?.()'), 'the router must load the panel');

  console.log('PASS: Devices panel lists pairing codes and sessions, and cuts a device off');
})();
