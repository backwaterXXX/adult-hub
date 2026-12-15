// Contract for the shared proposal queue inside the cast proposal pane: the kind
// switch reads /admin/api/v2/proposal-queue for names and metadata, renders the
// claim each row is about, and switches back to the cast review untouched.
'use strict';
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

class Element {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.className = '';
    this.attributes = {};
    this.disabled = false;
    this.hidden = false;
    this._text = '';
    this.listeners = {};
  }
  append(...nodes) { this.children.push(...nodes); }
  addEventListener(name, handler) { (this.listeners[name] = this.listeners[name] || []).push(handler); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name]; }
  replaceChildren(...nodes) { this.children = nodes; }
  set textContent(value) { this._text = String(value); }
  get textContent() { return this._text + this.children.map(child => child.textContent).join(' '); }
  querySelectorAll() { return []; }
  click() { (this.listeners.click || []).forEach(handler => handler({ preventDefault() {} })); }
}

const hosts = new Map();
for (const id of ['#proposalFeedback', '#proposalSummary', '#proposalRows',
  '#proposalQueueRows', '#proposalSourceRows', '#proposalHistoryRows', '#proposalRefresh',
  '#proposalGroupToggle', '#proposalSourceFilter']) {
  hosts.set(id, new Element('div'));
}
const statusButtons = ['pending', 'approved', 'rejected', 'skipped'].map(status => {
  const button = new Element('button');
  button.setAttribute('data-proposal-filter', status);
  return button;
});
const kindButtons = ['cast', 'performer_name', 'metadata'].map(kind => {
  const button = new Element('button');
  button.setAttribute('data-proposal-kind', kind);
  return button;
});

const body = new Element('body');
const document = {
  querySelector: selector => hosts.get(selector) || null,
  querySelectorAll: selector => {
    if (selector === '[data-proposal-filter]') return statusButtons;
    if (selector === '[data-proposal-kind]') return kindButtons;
    return [];
  },
  createElement: tag => new Element(tag),
  body,
  listeners: {},
  addEventListener(name, handler) { (this.listeners[name] = this.listeners[name] || []).push(handler); },
};

const requests = [];
let overviewPayload = null;
let castPayload = null;
let kindPayload = null;
let groupsPayload = null;
const AdminV2 = {
  feedback: [],
  setFeedback(target, message, kind) { this.feedback.push({ message, kind: kind || 'status' }); },
  async getJson(url) {
    requests.push({ method: 'GET', url });
    if (url.includes('/proposal-queue/groups')) return groupsPayload;
    if (url.includes('/proposal-queue')) return kindPayload;
    return url.includes('/overview') ? overviewPayload : castPayload;
  },
  async postJson(url, payload) {
    requests.push({ method: 'POST', url, payload });
    // The queue the panel reloads afterwards shows the decision it just made.
    const target = (kindPayload.proposals || []).find(item => url.includes(item.proposal_id));
    if (target) target.status = payload.status === 'pending' ? 'pending' : payload.status;
    return { ok: true, changed: true, status: payload.status, previous: 'pending' };
  },
};
const setInterval = () => 1;
const sandbox = { window: { AdminV2 }, document, console, encodeURIComponent, Promise,
  Number, String, Object, Date, JSON, setInterval };
vm.createContext(sandbox);
const source = fs.readFileSync(
  path.join(__dirname, '..', 'resolver', 'static', 'admin-v2', 'proposals.js'), 'utf8');
vm.runInContext(source, sandbox);

function firstRow(hostId) {
  const wrapper = hosts.get(hostId).children[0];
  const table = wrapper.children.find(child => child.tagName === 'table');
  const body = table.children[1];
  return body.children[0];
}

(async () => {
  overviewPayload = {
    ok: true, analyses: 1, errors: 0, analysed_jobs: 2, since_hours: 168,
    totals: { pending: 1, approved: 0, rejected: 0, skipped: 0, withdrawn: 0, videos: 1 },
    by_source: [], history: [],
  };
  castPayload = { ok: true, proposals: [] };
  kindPayload = {
    ok: true,
    offset: 0,
    limit: 100,
    proposals: [{
      proposal_id: 'prop-9',
      kind: 'performer_name',
      video_id: 'telegram:-100:1:2',
      performer_id: null,
      video_title: 'Brother Crush 8',
      source: 'title',
      payload: { candidate: 'Woody Fox', normalized: 'woodyfox' },
      evidence: { reason: 'uncatalogued_credit' },
      confidence: null,
      status: 'pending',
      created_at: 1796119200,
    }],
  };

  await AdminV2.loadProposals();

  const before = requests.length;
  kindButtons.find(button => button.getAttribute('data-proposal-kind') === 'performer_name').click();
  await new Promise(resolve => setImmediate(resolve));

  // The cast screen loads from the same queue now, so the first match is the cast
  // read: the switch to another kind is the newest request.
  const queueRequest = requests.filter(item => item.url.includes('/proposal-queue')).pop();
  assert.ok(queueRequest, 'the names queue is requested from the shared queue');
  assert.ok(queueRequest.url.includes('kind=performer_name'), 'the chosen kind is requested');
  assert.ok(queueRequest.url.includes('status=pending'), 'the current status filter is kept');
  assert.ok(!requests.slice(before).some(item => item.url.includes('/proposals/overview')),
    'the cast overview is not reloaded for another kind');

  const row = firstRow('#proposalQueueRows');
  assert.equal(row.children[0].textContent, 'Name', 'the kind column is labelled');
  assert.equal(row.children[1].textContent, 'Woody Fox', 'the claim names the candidate');
  assert.equal(row.children[3].textContent, 'Brother Crush 8', 'the film is named, not its id');
  assert.ok(row.children[2].textContent.includes('uncatalogued_credit'),
    'the evidence says why the name was proposed');
  assert.equal(row.children[6].textContent, 'Waiting for review', 'the status is spelled out');
  assert.equal(row.children[7].textContent, '2026-12-01', 'the import date is shown');

  assert.equal(hosts.get('#proposalQueueRows').hidden, false, 'the shared queue is visible');
  assert.equal(hosts.get('#proposalRows').hidden, true, 'the cast rows step aside');

  kindPayload = {
    ok: true, offset: 0, limit: 100,
    proposals: [{
      proposal_id: 'prop-10', kind: 'metadata', video_id: 'telegram:-100:1:3',
      performer_id: null, video_title: 'Street Market Score', source: 'stashdb',
      payload: { changes: { title: 'Street Market Score' }, expected_revision: 3 },
      evidence: { confidence: 1.0 }, confidence: 1.0, status: 'pending',
      created_at: '2026-12-04T10:00:00+00:00', has_writer: true, applied_at: null,
    }],
  };
  kindButtons.find(button => button.getAttribute('data-proposal-kind') === 'metadata').click();
  await new Promise(resolve => setImmediate(resolve));
  const metaRow = firstRow('#proposalQueueRows');
  assert.equal(metaRow.children[0].textContent, 'Metadata', 'metadata rows are labelled');
  assert.ok(metaRow.children[1].textContent.includes('title: Street Market Score'),
    'the change itself is the claim');
  assert.equal(metaRow.children[6].textContent, 'Waiting for review', 'the stored status is shown');
  assert.equal(metaRow.children[7].textContent, '2026-12-04', 'an ISO timestamp is formatted too');
  assert.ok(metaRow.children[2].textContent.includes('field(s)'),
    'metadata evidence counts the fields it would change');

  const pendingRow = firstRow('#proposalQueueRows');
  const approveButton = pendingRow.children[8].children
    .find(button => button.getAttribute('data-queue-status') === 'approved');
  assert.ok(approveButton, 'a pending claim offers a decision');
  approveButton.click();
  await new Promise(resolve => setImmediate(resolve));

  const posted = requests.filter(item => item.method === 'POST');
  assert.equal(posted.length, 1, 'exactly one decision is sent');
  assert.ok(posted[0].url.startsWith('/admin/api/v2/proposal-queue/prop-10/decision'),
    'the decision goes to the shared queue');
  assert.equal(posted[0].payload.status, 'approved', 'the chosen status is sent');
  assert.ok(requests.filter(item => item.url.includes('kind=metadata')).length >= 2,
    'the queue is reloaded for the same kind after a decision');

  const approvedRow = firstRow('#proposalQueueRows');
  const revertButton = approvedRow.children[8].children
    .find(button => button.getAttribute('data-queue-status') === 'pending');
  assert.ok(revertButton, 'a decided claim offers a revert');
  const applyButton = approvedRow.children[8].children
    .find(button => button.getAttribute('data-queue-apply'));
  assert.ok(applyButton, 'a kind with a writer offers to apply the change it promised');

  applyButton.click();
  await new Promise(resolve => setImmediate(resolve));
  const applied = requests.filter(item => item.method === 'POST').pop();
  assert.ok(applied.url.endsWith('/proposal-queue/prop-10/apply'),
    'applying goes through the proposal, not the metadata editor');
  assert.equal(applied.payload.actor, 'admin', 'the reviewer travels with the apply');

  kindButtons.find(button => button.getAttribute('data-proposal-kind') === 'cast').click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(hosts.get('#proposalRows').hidden, false, 'the cast review comes back');
  assert.equal(hosts.get('#proposalQueueRows').hidden, true, 'the shared queue steps aside');
  assert.ok(requests.filter(item => item.url.includes('kind=cast') && item.url.includes('/proposal-queue'))
    .length >= 1, 'switching back reloads the cast claims from the same queue');
  assert.equal(kindButtons[0].getAttribute('aria-pressed'), 'true', 'the active kind is announced');

  // Grouping is the only way the queue is reviewable at this scale: eight thousand
  // names are two thousand claims, and one claim can cover two thousand films.
  kindButtons.find(button => button.getAttribute('data-proposal-kind') === 'performer_name').click();
  await new Promise(resolve => setImmediate(resolve));
  groupsPayload = {
    ok: true,
    kind: 'performer_name',
    status: 'pending',
    limit: 200,
    groups: [{
      kind: 'performer_name',
      claim: 'kink',
      proposals: 2040,
      videos: 2040,
      sources: ['caption'],
      first_created: 1797200000,
      last_created: 1797280000,
      sample_proposal_id: 'prop-1',
    }],
  };
  const toggle = hosts.get('#proposalGroupToggle');
  toggle.click();
  await new Promise(resolve => setImmediate(resolve));

  const groupedRequest = requests.filter(item => item.url.includes('/proposal-queue/groups')).pop();
  assert.ok(groupedRequest, 'grouping asks for claims, not rows');
  assert.ok(groupedRequest.url.includes('kind=performer_name'), 'the grouped view keeps the kind');
  assert.ok(groupedRequest.url.includes('status=pending'), 'the grouped view keeps the status');
  assert.equal(toggle.getAttribute('aria-pressed'), 'true', 'the grouped view is announced');

  const groupRow = firstRow('#proposalQueueRows');
  assert.equal(groupRow.children[0].textContent, 'kink', 'the claim itself heads the row');
  assert.equal(groupRow.children[1].textContent, '2,040', 'the row counts the films it covers');
  assert.equal(groupRow.children[2].textContent, '2,040', 'the row counts the proposals');
  assert.equal(groupRow.children[3].textContent, 'Caption', 'the sources are named, not coded');

  const rejectAll = groupRow.children[5].children
    .find(button => button.getAttribute('data-group-status') === 'rejected');
  assert.ok(rejectAll, 'a claim can be decided as a whole');
  rejectAll.click();
  await new Promise(resolve => setImmediate(resolve));

  // The source is part of the claim: a name read from a caption is not the same
  // claim as a name read from a filename, so the filter travels with the request.
  const sourceFilter = hosts.get('#proposalSourceFilter');
  sourceFilter.value = 'filename';
  (sourceFilter.listeners.change || []).forEach(handler => handler({}));
  await new Promise(resolve => setImmediate(resolve));
  const filtered = requests.filter(item => item.url.includes('/proposal-queue/groups')).pop();
  assert.ok(filtered.url.includes('source=filename'), 'the chosen source narrows the queue');

  const groupPost = requests.filter(item => item.method === 'POST').pop();
  assert.ok(groupPost.url.endsWith('/proposal-queue/groups/decision'),
    'the group decision has its own route');
  assert.equal(groupPost.payload.kind, 'performer_name', 'the kind travels with the decision');
  assert.equal(groupPost.payload.claim, 'kink', 'the claim travels with the decision');
  assert.equal(groupPost.payload.status, 'rejected', 'the chosen status is sent');

  process.stdout.write('proposal queue contract: passed\n');
})().catch(error => {
  process.stderr.write(`${error.stack || error}\n`);
  process.exit(1);
});
