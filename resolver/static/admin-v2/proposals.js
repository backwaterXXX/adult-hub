// Cast proposal queue: what every source suggests, and the reviewer's decisions.
// Approve, reject and revert go through /admin/api/v2/proposals and only record a
// decision. Writing cast entries is the separate "Apply to cast" step, which adds
// the approved names to the film and never removes anything.
(() => {
  'use strict';
  const endpoint = '/admin/api/v2/proposals';
  const overviewEndpoint = '/admin/api/v2/proposals/overview';
  const STATUS_LABELS = {
    pending: 'Waiting for review',
    approved: 'Approved',
    rejected: 'Rejected',
    withdrawn: 'Withdrawn',
  };
  const SOURCE_LABELS = {
    ocr: 'OCR',
    phash: 'pHash',
    stashdb: 'StashDB',
    duplicate: 'Duplicates',
    title: 'Title',
    experiment: 'Experiment',
    manual: 'Manual',
  };
  // Analyses run in the background, so the queue a reviewer is looking at goes
  // stale on its own. It reloads while the pane is open, and the footer says
  // when it last did, so an old view cannot be mistaken for an empty one.
  const REFRESH_MS = 60000;
  let requestSeq = 0;
  let statusFilter = 'pending';
  let refreshTimer = null;

  const $ = selector => document.querySelector(selector);
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = String(text);
    return node;
  };
  const count = value => (Number.isFinite(value) ? value.toLocaleString('en-US') : '—');
  const percent = value => (typeof value === 'number' ? `${(value * 100).toFixed(1)}%` : '—');
  const sourceName = source => SOURCE_LABELS[source] || String(source || '—');
  const statusName = status => STATUS_LABELS[status] || String(status || '—');
  const STORED_LABEL = 'in cast';
  const statusText = proposal => {
    const label = statusName(proposal.status);
    return proposal.applied ? `${label} · ${STORED_LABEL}` : label;
  };

  function metricCard(label, value, caption) {
    const card = el('article', 'metric-card');
    const top = el('div', 'metric-top');
    top.append(el('span', '', label));
    card.append(top, el('strong', 'metric-value', value));
    if (caption) card.append(el('span', 'metric-caption', caption));
    return card;
  }

  function table(headers, rows, emptyMessage) {
    if (!rows.length) return el('p', 'catalog-feedback', emptyMessage);
    const wrapper = el('div', 'table-wrap');
    const node = el('table', 'video-table');
    const head = el('tr');
    for (const [label, numeric] of headers) {
      head.append(el('th', numeric ? 'numeric' : undefined, label));
    }
    const thead = el('thead');
    thead.append(head);
    node.append(thead);
    const body = el('tbody');
    for (const row of rows) body.append(row);
    node.append(body);
    wrapper.append(node);
    return wrapper;
  }

  function cell(value, numeric, label) {
    const node = el('td', numeric ? 'numeric' : undefined, value);
    if (label) node.setAttribute('data-label', label);
    return node;
  }

  // The two pictures a decision is made of: the performer's reference photo and
  // the face the matcher compared. They are fetched per row because the list can
  // hold a hundred proposals and an image does not belong in the list payload.
  let faceSlots = new Map();

  function facePair(proposal) {
    const wrapper = el('div', 'face-pair');
    const reference = el('figure');
    const referenceImage = el('img');
    referenceImage.setAttribute('alt', '');
    referenceImage.setAttribute('loading', 'lazy');
    referenceImage.hidden = true;
    referenceImage.addEventListener('click', () => referenceImage.classList.toggle('is-large'));
    const referenceCaption = el('figcaption', '', 'reference');
    reference.append(referenceImage, referenceCaption);
    const frame = el('figure');
    const frameImage = el('img');
    frameImage.setAttribute('alt', '');
    frameImage.setAttribute('loading', 'lazy');
    frameImage.hidden = true;
    frameImage.addEventListener('click', () => frameImage.classList.toggle('is-large'));
    const frameCaption = el('figcaption', '', 'matched frame');
    frame.append(frameImage, frameCaption);
    wrapper.append(reference, frame);
    faceSlots.set(proposal.proposal_id, {
      referenceImage, referenceCaption, frameImage, frameCaption,
    });
    return wrapper;
  }

  function showFace(slot, image, caption, url, text) {
    if (!slot) return;
    if (!url) {
      image.hidden = true;
      caption.textContent = text;
      return;
    }
    image.setAttribute('src', url);
    image.hidden = false;
    caption.textContent = text;
  }

  // The crop is the face the matcher compared. When a proposal predates the crop
  // being kept, the film's poster frame is shown instead - labelled as such, so a
  // reviewer never mistakes it for the moment the decision was made on.
  function frameCaptionFor(frames) {
    if (!frames || !frames.image_data_url) return 'no film frame kept';
    if (frames.source === 'poster') return 'film frame, not the match';
    return typeof frames.timestamp_seconds === 'number'
      ? `matched at ${Math.round(frames.timestamp_seconds)}s`
      : 'matched frame';
  }

  async function loadEvidence(proposal) {
    const slot = faceSlots.get(proposal.proposal_id);
    if (!slot) return;
    try {
      const data = await window.AdminV2.getJson(
        `${endpoint}/${encodeURIComponent(proposal.proposal_id)}/evidence`);
      const frames = data && data.frame;
      showFace(slot, slot.referenceImage, slot.referenceCaption,
        data && data.reference_url, data && data.reference_url ? 'reference' : 'no reference photo');
      showFace(slot, slot.frameImage, slot.frameCaption, frames && frames.image_data_url,
        frameCaptionFor(frames));
    } catch {
      showFace(slot, slot.referenceImage, slot.referenceCaption, null, 'evidence unavailable');
      showFace(slot, slot.frameImage, slot.frameCaption, null, 'evidence unavailable');
    }
  }

  function evidenceSummary(evidence) {
    if (!evidence || typeof evidence !== 'object') return '—';
    const parts = [];
    if (typeof evidence.score === 'number') parts.push(`cos ${evidence.score.toFixed(3)}`);
    if (typeof evidence.margin === 'number') parts.push(`margin ${evidence.margin.toFixed(3)}`);
    if (typeof evidence.support === 'number') parts.push(`support ${evidence.support}`);
    if (evidence.reason) parts.push(String(evidence.reason));
    return parts.length ? parts.join(' · ') : '—';
  }

  function decisionButtons(proposal) {
    const actions = el('td');
    const status = proposal.status;
    if (status === 'pending') {
      actions.append(
        actionButton('Approve', 'button button-primary', proposal, 'approved'),
        actionButton('Reject', 'button button-quiet', proposal, 'rejected'),
      );
    } else if (status === 'approved') {
      if (!proposal.applied) {
        const apply = el('button', 'button button-primary', 'Apply to cast');
        apply.type = 'button';
        apply.setAttribute('data-apply-video', proposal.video_id);
        apply.addEventListener('click', () => applyToCast(proposal, apply));
        actions.append(apply);
      }
      actions.append(actionButton('Revert', 'button button-quiet', proposal, 'pending'));
    } else if (status === 'rejected') {
      actions.append(actionButton('Revert', 'button button-quiet', proposal, 'pending'));
    }
    return actions;
  }

  function actionButton(label, className, proposal, status) {
    const button = el('button', className, label);
    button.type = 'button';
    button.setAttribute('data-proposal', proposal.proposal_id);
    button.setAttribute('data-status', status);
    button.addEventListener('click', () => decide(proposal, status, button));
    return button;
  }

  async function decide(proposal, status, button) {
    const feedback = $('#proposalFeedback');
    button.disabled = true;
    window.AdminV2.setFeedback(feedback, `${labelFor(status)} ${proposal.performer_name}…`);
    try {
      const result = await window.AdminV2.postJson(
        `${endpoint}/${encodeURIComponent(proposal.proposal_id)}/decision`,
        { status, actor: 'admin', note: null },
      );
      if (result && result.changed === false) {
        window.AdminV2.setFeedback(feedback, 'That proposal had already been decided; the queue is being reloaded.', 'error');
      } else {
        window.AdminV2.setFeedback(feedback, `${proposal.performer_name}: ${statusName(status).toLowerCase()}.`);
      }
    } catch (error) {
      window.AdminV2.setFeedback(feedback, error.message || 'The decision was not stored.', 'error');
    } finally {
      button.disabled = false;
      loadProposals();
    }
  }

  async function applyToCast(proposal, button) {
    const feedback = $('#proposalFeedback');
    button.disabled = true;
    window.AdminV2.setFeedback(feedback, `Writing the approved cast of ${proposal.video_id}…`);
    try {
      const result = await window.AdminV2.postJson(`${endpoint}/apply`,
        { video_id: proposal.video_id, actor: 'admin' });
      const added = (result && result.added) || [];
      const skipped = (result && result.skipped) || [];
      if (added.length) {
        window.AdminV2.setFeedback(feedback,
          `${added.join(', ')} added to the cast of ${proposal.video_id}.`);
      } else if (skipped.length) {
        window.AdminV2.setFeedback(feedback,
          `Nothing was written: ${skipped.length} claim(s) could not be applied.`, 'error');
      } else {
        window.AdminV2.setFeedback(feedback,
          'Nothing was written: the approved claims are already in the cast.');
      }
    } catch (error) {
      window.AdminV2.setFeedback(feedback, error.message || 'The cast was not written.', 'error');
    } finally {
      button.disabled = false;
      loadProposals();
    }
  }

  const labelFor = status => (status === 'pending' ? 'Reverting' : `${status === 'approved' ? 'Approving' : 'Rejecting'}`);

  function renderOverview(data) {
    const totals = data.totals || {};
    const summary = $('#proposalSummary');
    if (summary) {
      summary.replaceChildren(
        metricCard('Waiting for review', count(totals.pending), `${count(totals.videos)} films in the window`),
        metricCard('Approved', count(totals.approved), 'decided by a reviewer'),
        metricCard('Rejected', count(totals.rejected), 'kept out of the cast'),
        metricCard('Analyses', count(data.analyses), `${count(data.errors)} pHash failures · ${count(data.analysed_jobs)} jobs done`),
      );
    }
    const sources = (data.by_source || []).map(item => {
      const row = el('tr');
      row.append(
        cell(sourceName(item.source), false, 'Source'),
        cell(statusName(item.status), false, 'Status'),
        cell(count(item.proposals), true, 'Proposals'),
      );
      return row;
    });
    $('#proposalSourceRows')?.replaceChildren(table(
      [['Source', false], ['Status', false], ['Proposals', true]],
      sources, 'No source has proposed anything in this window.',
    ));
    const history = (data.history || []).map(item => {
      const row = el('tr');
      row.append(cell(item.action, false, 'Action'), cell(count(item.events), true, 'Events'));
      return row;
    });
    $('#proposalHistoryRows')?.replaceChildren(table(
      [['Action', false], ['Events', true]], history, 'No decisions recorded yet.',
    ));
  }

  function renderQueue(proposals) {
    faceSlots = new Map();
    const rows = proposals.map(proposal => {
      const row = el('tr');
      row.append(
        cell(proposal.performer_name, false, 'Performer'),
        facePair(proposal),
        cell(proposal.video_id, false, 'Film'),
        cell(sourceName(proposal.source), false, 'Source'),
        cell(percent(proposal.confidence), true, 'Confidence'),
        cell(evidenceSummary(proposal.evidence), false, 'Evidence'),
        cell(statusText(proposal), false, 'Status'),
        decisionButtons(proposal),
      );
      return row;
    });
    $('#proposalRows')?.replaceChildren(table(
      [['Performer', false], ['Faces', false], ['Film', false], ['Source', false],
        ['Confidence', true], ['Evidence', false], ['Status', false], ['', false]],
      rows, statusFilter === 'pending'
        ? 'Nothing is waiting for review. Analyses fill this queue as pHash jobs run.'
        : 'No proposal has this status in the current window.',
    ));
    proposals.forEach(proposal => { loadEvidence(proposal); });
  }

  async function loadProposals(nextStatus) {
    if (typeof nextStatus === 'string') statusFilter = nextStatus;
    const feedback = $('#proposalFeedback');
    if (!feedback) return;
    const seq = ++requestSeq;
    window.AdminV2.setFeedback(feedback, 'Loading the proposal queue…');
    try {
      const [overview, queue] = await Promise.all([
        window.AdminV2.getJson(`${overviewEndpoint}?hours=168`),
        window.AdminV2.getJson(`${endpoint}?status=${encodeURIComponent(statusFilter)}&limit=100`),
      ]);
      if (seq !== requestSeq) return;
      renderOverview(overview || {});
      const proposals = (queue && queue.proposals) || [];
      renderQueue(proposals);
      const pending = (overview && overview.totals && overview.totals.pending) || 0;
      window.AdminV2.setFeedback(
        feedback,
        `${proposals.length} ${statusFilter} proposal${proposals.length === 1 ? '' : 's'} shown, `
        + `${count(pending)} waiting overall · updated ${stamp()}. `
        + 'Approving records the decision; “Apply to cast” writes the approved '
        + 'names into the film and adds nothing else.',
      );
      scheduleRefresh();
    } catch (error) {
      if (seq !== requestSeq) return;
      window.AdminV2.setFeedback(feedback, error.message || 'Could not load the proposal queue.', 'error');
    }
  }

  function stamp() {
    return new Date().toLocaleTimeString('en-GB', { hour12: false });
  }

  function scheduleRefresh() {
    if (refreshTimer !== null || typeof setInterval !== 'function') return;
    refreshTimer = setInterval(() => {
      const pane = $('#libraryProposalsPane');
      if (document.hidden || (pane && pane.hidden)) return;
      loadProposals();
    }, REFRESH_MS);
  }

  Object.assign(window.AdminV2, { loadProposals });
  document.querySelector('#proposalRefresh')?.addEventListener('click', () => loadProposals());
  document.querySelectorAll('[data-proposal-filter]').forEach(button => {
    button.addEventListener('click', () => loadProposals(button.getAttribute('data-proposal-filter')));
  });
})();
