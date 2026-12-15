// Contract for the cast proposal panel: it loads the queue and the overview from
// /admin/api/v2/proposals, renders the numbers the reviewer needs, and sends
// approve / reject / revert decisions without pretending they succeeded.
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
  '#proposalSourceRows', '#proposalHistoryRows', '#proposalRefresh']) {
  hosts.set(id, new Element('div'));
}
const filterButtons = ['pending', 'approved', 'rejected', 'skipped'].map(status => {
  const button = new Element('button');
  button.setAttribute('data-proposal-filter', status);
  return button;
});

const body = new Element('body');
const document = {
  querySelector: selector => hosts.get(selector) || null,
  querySelectorAll: selector => (selector === '[data-proposal-filter]' ? filterButtons : []),
  createElement: tag => new Element(tag),
  body,
  listeners: {},
  addEventListener(name, handler) { (this.listeners[name] = this.listeners[name] || []).push(handler); },
};

const requests = [];
let overviewPayload = null;
let queuePayload = null;
let decisionPayload = null;
let evidencePayload = null;
const AdminV2 = {
  feedback: [],
  setFeedback(target, message, kind) { this.feedback.push({ message, kind: kind || 'status' }); },
  async getJson(url) {
    requests.push({ method: 'GET', url });
    if (url.endsWith('/evidence')) return evidencePayload;
    return url.includes('/overview') ? overviewPayload : queuePayload;
  },
  async postJson(url, payload) {
    requests.push({ method: 'POST', url, payload });
    return decisionPayload;
  },
};

const timers = [];
const setInterval = (handler, ms) => { timers.push({ handler, ms }); return timers.length; };
const sandbox = { window: { AdminV2 }, document, console, encodeURIComponent, Promise,
  Number, String, Object, Date, setInterval };
vm.createContext(sandbox);
const source = fs.readFileSync(
  path.join(__dirname, '..', 'resolver', 'static', 'admin-v2', 'proposals.js'), 'utf8');
vm.runInContext(source, sandbox);

function overview() {
  return {
    ok: true,
    since_hours: 168,
    totals: { pending: 3, approved: 1, rejected: 4, skipped: 2, superseded: 5, videos: 8 },
    by_kind: [{ kind: 'cast', status: 'pending', proposals: 3 }],
    history: [{ action: 'approved', events: 1 }, { action: 'rejected', events: 4 }],
    kinds: ['cast', 'performer_name', 'metadata'],
  };
}

// The rendered queue is a wrapper around a table: pick the first body row.
function firstRow() {
  const wrapper = hosts.get('#proposalRows').children[0];
  const table = wrapper.children.find(child => child.tagName === 'table');
  const body = table.children[1];
  return body.children[0];
}

function queue(status) {
  return {
    ok: true,
    proposals: [{
      proposal_id: 'prop-1',
      kind: 'cast',
      video_id: 'telegram:1:2:3',
      video_title: 'Brother Crush 8',
      performer_id: 'stashdb:adam',
      payload: { performer_name: 'Adam Awbride' },
      source: 'phash',
      status,
      confidence: 0.81,
      evidence: { score: 0.812, margin: 0.29, support: 2, reason: 'unambiguous' },
      applied_at: null,
    }],
  };
}

(async () => {
  overviewPayload = overview();
  queuePayload = queue('pending');
  evidencePayload = {
    ok: true,
    reference_url: 'https://stashdb.org/images/ref.jpg',
    reference_urls: ['https://stashdb.org/images/ref.jpg', 'https://stashdb.org/images/ref2.jpg',
      'https://stashdb.org/images/ref3.jpg'],
    reference_source: 'reference_image',
    frame: { job_id: 'p-job-1', timestamp_seconds: 12.4, box_min_side: 96,
      image_data_url: 'data:image/jpeg;base64,AAAA' },
    has_reference: true,
    has_frame: true,
  };
  decisionPayload = { ok: true, changed: true, status: 'approved' };

  await AdminV2.loadProposals();

  const gets = requests.filter(item => item.method === 'GET').map(item => item.url);
  assert.ok(gets.some(url => url.startsWith('/admin/api/v2/proposal-queue/overview')),
    'the summary comes from the shared queue');
  assert.ok(gets.some(url => url.includes('kind=cast') && url.includes('status=pending')),
    'the cast claims are read from the shared queue, not the old table');
  assert.ok(!gets.some(url => url.startsWith('/admin/api/v2/proposals?')),
    'nothing is read from the retired cast queue');

  const summary = hosts.get('#proposalSummary').children.map(child => child.textContent).join(' | ');
  assert.ok(summary.includes('Waiting for review'), 'summary shows the pending count');
  assert.ok(summary.includes('Replaced'), 'summary accounts for a claim a newer one replaced');

  assert.ok(AdminV2.feedback.some(entry => /updated \d{2}:\d{2}:\d{2}/.test(entry.message)),
    'the footer says when the queue was loaded');
  assert.strictEqual(timers.length, 1, 'the queue refreshes itself while the pane is open');
  assert.strictEqual(timers[0].ms, 60000);

  // The pictures are fetched per row, so give those promises their turn.
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(requests.some(url => url.url && url.url.endsWith('/evidence')),
    'the row asks for its evidence');
  const imageRow = firstRow();
  const faces = imageRow.textContent;
  assert.ok(faces.includes('reference'), 'the reference photo is labelled');
  assert.ok(faces.includes('matched at 12s'), 'the matched frame says when it was');
  const images = [];
  const collect = node => {
    if (node.tagName === 'img') images.push(node);
    (node.children || []).forEach(collect);
  };
  collect(imageRow);
  assert.strictEqual(images.length, 4, 'the matched frame and three reference photos');
  assert.ok(images.some(img => img.attributes.src === 'https://stashdb.org/images/ref.jpg'));
  assert.ok(images.some(img => img.attributes.src === 'https://stashdb.org/images/ref3.jpg'),
    'every reference photo gets a tile');
  assert.ok(images.some(img => String(img.attributes.src || '').startsWith('data:image/jpeg')));
  assert.ok(faces.includes('reference 1') && faces.includes('reference 3'),
    'the reference tiles are distinguishable');

  // The strip lives in a real cell, so the table is not broken by the pictures.
  const stripCell = imageRow.children.find(child => child.getAttribute('data-label') === 'Faces');
  assert.ok(stripCell, 'the pictures sit in a table cell');
  const strip = stripCell.children[0];
  assert.strictEqual(strip.className, 'face-strip', 'the references scroll in a strip');

  // Clicking a tile no longer pushes the neighbouring rows apart: it opens one
  // window outside the table with the film frame beside the reference photos.
  const frameImage = images.find(img => String(img.attributes.src || '')
    .startsWith('data:image/jpeg'));
  const referenceImages = images.filter(img => String(img.attributes.src || '')
    .startsWith('https://'));
  referenceImages[1].click();
  assert.strictEqual(body.children.length, 1, 'one shared window');
  const overlay = body.children[0];
  assert.strictEqual(overlay.className, 'face-preview');
  assert.strictEqual(overlay.hidden, false, 'clicking a tile opens the window');
  const panel = overlay.children[0];
  assert.strictEqual(panel.className, 'face-preview-panel');
  const frameFigure = panel.children[0];
  const referenceFigure = panel.children[1];
  assert.strictEqual(frameFigure.children[0].attributes.src, frameImage.attributes.src,
    'the film frame stays beside the references');
  assert.strictEqual(referenceFigure.children[0].attributes.src,
    'https://stashdb.org/images/ref2.jpg', 'the clicked reference opens first');

  // The references are clicked through, so one photo does not have to settle it.
  const [previous, counter, next] = referenceFigure.children[2].children;
  assert.strictEqual(counter.textContent, '2 / 3');
  next.click();
  assert.strictEqual(counter.textContent, '3 / 3');
  assert.strictEqual(referenceFigure.children[0].attributes.src,
    'https://stashdb.org/images/ref3.jpg');
  next.click();
  assert.strictEqual(counter.textContent, '1 / 3', 'the last reference wraps to the first');
  previous.click();
  assert.strictEqual(counter.textContent, '3 / 3', 'and the first wraps back to the last');

  // Escape and the close button both dismiss it; so does the backdrop, not the photo.
  // The panel registers other document key handlers (queue shortcuts), so the
  // window's own handler is the last one registered, not the first.
  document.listeners.keydown[document.listeners.keydown.length - 1]({ key: 'Escape' });
  assert.strictEqual(overlay.hidden, true, 'Escape closes the window');
  referenceImages[0].click();
  overlay.listeners.click[0]({ target: overlay });
  assert.strictEqual(overlay.hidden, true, 'the backdrop closes the window');
  referenceImages[0].click();
  panel.children[2].click();
  assert.strictEqual(overlay.hidden, true, 'the close button closes the window');

  const rows = hosts.get('#proposalRows').textContent;
  assert.ok(rows.includes('Adam Awbride'), 'the performer is listed');
  assert.ok(rows.includes('Brother Crush 8'), 'the film is named, not its provider id');
  assert.ok(!rows.includes('telegram:'), 'the provider id is not shown to a reviewer');
  assert.ok(rows.includes('cos 0.812'), 'the evidence explains the claim');
  assert.ok(rows.includes('pHash'), 'the source is human-readable');

  const sources = hosts.get('#proposalSourceRows').textContent;
  assert.ok(sources.includes('Cast'), 'the breakdown names the claim kinds in words');
  assert.ok(hosts.get('#proposalHistoryRows').textContent.includes('approved'), 'history rendered');

  // Approving sends the decision and reloads the queue.
  const row = firstRow();
  const actions = row.children[row.children.length - 1];
  const approve = actions.children[0];
  requests.length = 0;
  await approve.listeners.click[0]();

  const post = requests.find(item => item.method === 'POST');
  assert.ok(post, 'a decision is posted');
  assert.strictEqual(post.url, '/admin/api/v2/proposal-queue/prop-1/decision');
  assert.strictEqual(post.payload.status, 'approved');
  assert.ok(requests.some(item => item.method === 'GET'), 'the queue is reloaded after a decision');
  assert.ok(AdminV2.feedback.some(entry => /approved/i.test(entry.message)), 'the reviewer is told what happened');

  // A reviewer who cannot judge the frame skips it instead of guessing.
  queuePayload = queue('pending');
  decisionPayload = { ok: true, changed: true, status: 'skipped' };
  AdminV2.feedback.length = 0;
  await AdminV2.loadProposals();
  const pendingRow = firstRow();
  const pendingActions = pendingRow.children[pendingRow.children.length - 1].children;
  const skip = pendingActions.find(button => button.textContent === 'Not sure');
  assert.ok(skip, 'a pending proposal can be skipped');
  assert.strictEqual(skip.getAttribute('data-status'), 'skipped');
  requests.length = 0;
  await skip.listeners.click[0]();
  assert.strictEqual(requests.find(item => item.method === 'POST').payload.status, 'skipped');

  // A skipped proposal is not a decision to live with for ever: it can be reverted.
  queuePayload = queue('skipped');
  decisionPayload = { ok: true, changed: true, status: 'pending' };
  AdminV2.feedback.length = 0;
  await AdminV2.loadProposals('skipped');
  assert.ok(hosts.get('#proposalRows').textContent.includes('Skipped'),
    'a skipped proposal says so');
  const skippedRow = firstRow();
  const skippedActions = skippedRow.children[skippedRow.children.length - 1].children;
  assert.strictEqual(skippedActions.length, 1, 'a skipped proposal offers only the revert');
  requests.length = 0;
  await skippedActions[0].listeners.click[0]();
  assert.strictEqual(requests.find(item => item.method === 'POST').payload.status, 'pending');

  // A decision that changed nothing is reported as such, not as success.
  queuePayload = queue('pending');
  decisionPayload = { ok: true, changed: false, status: 'approved' };
  AdminV2.feedback.length = 0;
  await AdminV2.loadProposals();
  const again = firstRow();
  await again.children[again.children.length - 1].children[0].listeners.click[0]();
  assert.ok(
    AdminV2.feedback.some(entry => entry.kind === 'error' && /already been decided/i.test(entry.message)),
    'an unchanged decision is not reported as success',
  );

  // A rejected proposal offers a revert, and a failing request surfaces an error.
  queuePayload = queue('approved');
  decisionPayload = { ok: true, changed: true, status: 'pending' };
  AdminV2.feedback.length = 0;
  await AdminV2.loadProposals('approved');
  const approvedRow = firstRow();
  const approvedActions = approvedRow.children[approvedRow.children.length - 1].children;
  const revert = approvedActions.find(button => button.textContent === 'Revert');
  assert.ok(revert, 'an approval can be reverted');
  requests.length = 0;
  await revert.listeners.click[0]();
  assert.strictEqual(requests.find(item => item.method === 'POST').payload.status, 'pending');

  // An approved claim can be written to the cast, and the panel says what changed.
  queuePayload = queue('approved');
  decisionPayload = { ok: true, changed: true, reason: 'applied',
    performer_name: 'Adam Awbride', cast: ['Adam Awbride'] };
  AdminV2.feedback.length = 0;
  await AdminV2.loadProposals('approved');
  const castRow = firstRow();
  const castActions = castRow.children[castRow.children.length - 1];
  assert.strictEqual(castActions.children[0].textContent, 'Apply to cast', 'an approval offers the write');
  requests.length = 0;
  await castActions.children[0].listeners.click[0]();

  const applyPost = requests.find(item => item.method === 'POST');
  assert.ok(applyPost, 'the application is posted');
  assert.strictEqual(applyPost.url, '/admin/api/v2/proposal-queue/prop-1/apply');
  assert.strictEqual(applyPost.payload.actor, 'admin',
    'the claim is applied by the queue writer, one claim at a time');
  assert.ok(AdminV2.feedback.some(entry => /added to the cast/.test(entry.message)),
    'the reviewer is told what reached the cast');

  // A claim already written to the cast says so and offers no second write.
  queuePayload = queue('approved');
  queuePayload.proposals[0].applied_at = 1797325000;
  AdminV2.feedback.length = 0;
  await AdminV2.loadProposals('approved');
  const storedRow = firstRow();
  assert.ok(storedRow.textContent.includes('in cast'), 'an applied claim shows its state');
  const storedActions = storedRow.children[storedRow.children.length - 1];
  assert.ok(!storedActions.children.some(child => child.textContent === 'Apply to cast'),
    'an applied claim is not written twice');

  // A proposal made before the crop was kept shows the poster frame, labelled.
  evidencePayload = {
    ok: true, reference_url: 'https://stashdb.org/images/ref.jpg', reference_source: 'reference_image',
    frame: { source: 'poster', image_data_url: 'data:image/jpeg;base64,BBBB' },
    has_reference: true, has_frame: true,
  };
  await AdminV2.loadProposals('approved');
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(hosts.get('#proposalRows').textContent.includes('film frame, not the match'),
    'a poster frame is not passed off as the matched moment');

  AdminV2.getJson = async () => { throw new Error('backend down'); };
  AdminV2.feedback.length = 0;
  await AdminV2.loadProposals();
  assert.ok(AdminV2.feedback.some(entry => entry.kind === 'error' && /backend down/.test(entry.message)),
    'a failed load is reported as an error');

  console.log('admin_v2 proposals contract: passed');
})();
