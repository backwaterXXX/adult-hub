// Cast proposal queue: what every source suggests, and the reviewer's decisions.
// Approve, reject and revert go through /admin/api/v2/proposals and only record a
// decision. Writing cast entries is the separate "Apply to cast" step, which adds
// the approved names to the film and never removes anything.
(() => {
  'use strict';
  // Every kind is read from one queue (Stage 6.4): a cast claim, a name and a
  // metadata change differ in their payload and their writer, not in where they
  // live or how they are decided. Only the presentation differs.
  const queueEndpoint = '/admin/api/v2/proposal-queue';
  const endpoint = queueEndpoint;
  const overviewEndpoint = '/admin/api/v2/proposal-queue/overview';
  const STATUS_LABELS = {
    pending: 'Waiting for review',
    approved: 'Approved',
    rejected: 'Rejected',
    skipped: 'Skipped (not sure)',
    withdrawn: 'Withdrawn',
    superseded: 'Replaced by a newer claim',
  };
  const KIND_LABELS = {
    cast: 'Cast',
    performer_name: 'Name',
    metadata: 'Metadata',
  };
  const SOURCE_LABELS = {
    ocr: 'OCR',
    phash: 'pHash',
    stashdb: 'StashDB',
    duplicate: 'Duplicates',
    title: 'Title',
    // A name is read out of the media it appears in, so the source says which one.
    caption: 'Caption',
    filename: 'Filename',
    experiment: 'Experiment',
    manual: 'Manual',
  };
  // Analyses run in the background, so the queue a reviewer is looking at goes
  // stale on its own. It reloads while the pane is open, and the footer says
  // when it last did, so an old view cannot be mistaken for an empty one.
  const REFRESH_MS = 60000;
  let requestSeq = 0;
  let statusFilter = 'pending';
  let kindFilter = 'cast';
  let refreshTimer = null;

  const $ = selector => document.querySelector(selector);
  // A name read from a caption and a name read from a filename are different
  // claims about the same film, so the source is part of what the reviewer reads.
  function sourceQuery() {
    const select = $('#proposalSourceFilter');
    const value = select && typeof select.value === 'string' ? select.value.trim() : '';
    return value ? `&source=${encodeURIComponent(value)}` : '';
  }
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

  // Every kind keeps its difference in `payload`, so the queue shows the one
  // field that identifies the claim instead of pretending they share a shape.
  function subjectOf(proposal) {
    const payload = (proposal && proposal.payload) || {};
    if (payload.performer_name) return String(payload.performer_name);
    if (payload.candidate) return String(payload.candidate);
    if (payload.changes && typeof payload.changes === 'object') {
      const keys = Object.keys(payload.changes);
      if (keys.length) {
        const first = payload.changes[keys[0]];
        const shown = typeof first === 'string' ? first : JSON.stringify(first);
        return `${keys.join(', ')}: ${String(shown).slice(0, 60)}`;
      }
    }
    if (proposal && proposal.performer_id) return String(proposal.performer_id);
    return '—';
  }

  // Timestamps arrive as epoch seconds when the row came through the database
  // layer and as an ISO string when it came from a JSON fixture.
  function moment(value) {
    if (value === null || value === undefined || value === '') return '—';
    const date = typeof value === 'number' ? new Date(value * 1000) : new Date(value);
    if (Number.isNaN(date.getTime())) return '—';
    return date.toLocaleDateString('en-CA');
  }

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

  // A decision is made of two things: the face the matcher compared and the
  // performer's own photos. The row shows them as square tiles; clicking one opens
  // a larger window with the film frame beside the references, which can be clicked
  // through - one picture is rarely enough to recognise somebody.
  let faceSlots = new Map();
  let preview = null;
  let previewSlot = null;
  let previewIndex = 0;

  function faceTile(captionText, onOpen) {
    const figure = el('figure', 'face-tile');
    const image = el('img');
    image.setAttribute('alt', '');
    image.setAttribute('loading', 'lazy');
    image.hidden = true;
    const caption = el('figcaption', '', captionText);
    figure.append(image, caption);
    if (onOpen) {
      image.addEventListener('click', () => {
        if (!image.hidden) onOpen();
      });
    }
    return { figure, image, caption };
  }

  // The strip sits in a real table cell: a bare <div> inside <tr> is invalid markup
  // and browsers hoist it out of the table.
  function faceStrip(proposal) {
    const slot = { references: [], referenceTiles: [] };
    const strip = el('div', 'face-strip');
    slot.frame = faceTile('matched frame', () => showPreview(slot, 0));
    strip.append(slot.frame.figure);
    slot.strip = strip;
    const cellNode = el('td');
    cellNode.setAttribute('data-label', 'Faces');
    cellNode.append(strip);
    faceSlots.set(proposal.proposal_id, slot);
    return cellNode;
  }

  function showTile(tile, url, text) {
    if (!tile) return;
    tile.caption.textContent = text;
    if (url) tile.image.setAttribute('src', url);
    tile.image.hidden = !url;
    tile.url = url || null;
  }

  // Every performer photo gets its own tile; without any, one tile says so rather
  // than leaving the reviewer to guess whether the picture is still loading.
  function renderReferences(slot, urls, emptyText) {
    if (!slot) return;
    slot.references = urls.map((url, position) => ({
      url,
      text: urls.length > 1 ? `reference ${position + 1}` : 'reference',
    }));
    const tiles = slot.references.length
      ? slot.references.map((item, position) => {
        const tile = faceTile(item.text, () => showPreview(slot, position));
        showTile(tile, item.url, item.text);
        return tile;
      })
      : [faceTile(emptyText || 'no reference photo')];
    slot.referenceTiles = tiles;
    slot.strip.replaceChildren(slot.frame.figure, ...tiles.map(tile => tile.figure));
  }

  // One overlay outside the table flow: enlarging a tile in place pushed the
  // neighbouring rows apart. Inside it the film frame stays put while the reference
  // photos are clicked through, because the question is "does this face appear in
  // this film", not "what does this one picture look like".
  function previewNode() {
    if (preview) return preview;
    if (!document.body) return null;
    const overlay = el('div', 'face-preview');
    overlay.hidden = true;
    const panel = el('div', 'face-preview-panel');

    const frameFigure = el('figure', 'face-preview-frame');
    const frameImage = el('img');
    frameImage.setAttribute('alt', '');
    const frameCaption = el('figcaption', '', '');
    frameFigure.append(frameImage, frameCaption);

    const referenceFigure = el('figure', 'face-preview-reference');
    const referenceImage = el('img');
    referenceImage.setAttribute('alt', '');
    const referenceCaption = el('figcaption', '', '');
    const nav = el('div', 'face-preview-nav');
    const previous = el('button', 'button button-quiet', '‹');
    previous.type = 'button';
    previous.setAttribute('data-face-step', '-1');
    const counter = el('span', 'face-preview-counter', '');
    const next = el('button', 'button button-quiet', '›');
    next.type = 'button';
    next.setAttribute('data-face-step', '1');
    nav.append(previous, counter, next);
    referenceFigure.append(referenceImage, referenceCaption, nav);

    const close = el('button', 'button button-quiet face-preview-close', 'Close');
    close.type = 'button';

    panel.append(frameFigure, referenceFigure, close);
    overlay.append(panel);
    // Only the backdrop closes: a click on the picture itself is not a dismissal.
    overlay.addEventListener('click', event => {
      if (event && event.target === overlay) overlay.hidden = true;
    });
    close.addEventListener('click', () => { overlay.hidden = true; });
    previous.addEventListener('click', () => stepPreview(-1));
    next.addEventListener('click', () => stepPreview(1));
    document.body.append(overlay);
    if (typeof document.addEventListener === 'function') {
      document.addEventListener('keydown', event => {
        if (!event || overlay.hidden) return;
        if (event.key === 'Escape') overlay.hidden = true;
        else if (event.key === 'ArrowLeft') stepPreview(-1);
        else if (event.key === 'ArrowRight') stepPreview(1);
      });
    }
    preview = { overlay, frameImage, frameCaption, referenceImage, referenceCaption,
      counter, previous, next, close };
    return preview;
  }

  function paintPreview() {
    if (!preview || !previewSlot) return;
    const slot = previewSlot;
    const references = slot.references || [];
    const current = references[previewIndex];
    showTile({ image: preview.frameImage, caption: preview.frameCaption },
      slot.frame && slot.frame.url, (slot.frame && slot.frame.caption.textContent) || 'matched frame');
    showTile({ image: preview.referenceImage, caption: preview.referenceCaption },
      current && current.url, (current && current.text) || 'no reference photo');
    preview.counter.textContent = references.length
      ? `${previewIndex + 1} / ${references.length}`
      : 'no references';
    preview.overlay.hidden = false;
  }

  function stepPreview(delta) {
    const total = (previewSlot && previewSlot.references.length) || 0;
    if (total < 2) return;
    previewIndex = (previewIndex + delta + total) % total;
    paintPreview();
  }

  function showPreview(slot, index) {
    if (!slot || !previewNode()) return;
    const total = slot.references.length;
    previewSlot = slot;
    previewIndex = total ? Math.max(0, Math.min(index, total - 1)) : 0;
    paintPreview();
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
      showTile(slot.frame, frames && frames.image_data_url, frameCaptionFor(frames));
      const listed = data && Array.isArray(data.reference_urls) ? data.reference_urls : [];
      const urls = listed.length ? listed : [data && data.reference_url].filter(Boolean);
      renderReferences(slot, urls);
    } catch {
      showTile(slot.frame, null, 'evidence unavailable');
      renderReferences(slot, [], 'evidence unavailable');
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
        // Not every frame can be judged: skipping keeps the proposal out of the
        // cast without claiming the reviewer believes it is wrong.
        actionButton('Not sure', 'button button-quiet', proposal, 'skipped'),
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
    } else if (status === 'rejected' || status === 'skipped') {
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
    window.AdminV2.setFeedback(feedback,
      `Writing ${proposal.performer_name} into the cast of ${proposal.video_id}…`);
    try {
      const result = await window.AdminV2.postJson(
        `${queueEndpoint}/${encodeURIComponent(proposal.proposal_id)}/apply`,
        { actor: 'admin' });
      const reason = (result && result.reason) || '';
      if (result && result.changed) {
        window.AdminV2.setFeedback(feedback,
          `${result.performer_name || proposal.performer_name} added to the cast.`);
      } else if (reason === 'already_in_cast') {
        window.AdminV2.setFeedback(feedback,
          'Nothing was written: that name is already in the cast.');
      } else if (reason === 'unknown_performer') {
        window.AdminV2.setFeedback(feedback,
          'Nothing was written: the catalogue does not know that performer.', 'error');
      } else {
        window.AdminV2.setFeedback(feedback,
          `Nothing was written (${reason || 'no reason reported'}).`, 'error');
      }
    } catch (error) {
      window.AdminV2.setFeedback(feedback, error.message || 'The cast was not written.', 'error');
    } finally {
      button.disabled = false;
      loadProposals();
    }
  }

  const labelFor = status => ({
    pending: 'Reverting', approved: 'Approving', rejected: 'Rejecting', skipped: 'Skipping',
  }[status] || 'Updating');

  function renderOverview(data) {
    const totals = data.totals || {};
    const summary = $('#proposalSummary');
    if (summary) {
      summary.replaceChildren(
        metricCard('Waiting for review', count(totals.pending), `${count(totals.videos)} films in the window`),
        metricCard('Approved', count(totals.approved), 'decided by a reviewer'),
        metricCard('Rejected', count(totals.rejected), 'kept out of the cast'),
        metricCard('Replaced', count(totals.superseded), 'a newer claim took over'),
      );
    }
    const sources = (data.by_kind || []).map(item => {
      const row = el('tr');
      row.append(
        cell(KIND_LABELS[item.kind] || item.kind, false, 'Kind'),
        cell(statusName(item.status), false, 'Status'),
        cell(count(item.proposals), true, 'Proposals'),
      );
      return row;
    });
    $('#proposalSourceRows')?.replaceChildren(table(
      [['Kind', false], ['Status', false], ['Proposals', true]],
      sources, 'Nothing has been proposed in this window.',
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
        faceStrip(proposal),
        cell(proposal.video_title || 'untitled film', false, 'Film'),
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

  // A cast claim keeps the field names the cast screen already used: the queue
  // stores the performer name in the payload and stamps `applied_at` rather than
  // a boolean. Adapting here keeps one renderer instead of two.
  const asCastRow = row => ({
    ...row,
    performer_name: (row.payload && row.payload.performer_name) || row.performer_id || '—',
    applied: Boolean(row.applied_at),
    confidence: row.confidence,
  });

  // What the source claims, in the words the reviewer needs: a name proposal
  // carries the text it matched, a metadata proposal carries the fields it would
  // change. Neither carries vectors or images, so this is the whole evidence.
  function evidenceOf(proposal) {
    const evidence = (proposal && proposal.evidence) || {};
    const payload = (proposal && proposal.payload) || {};
    const parts = [];
    if (evidence.matched_text) parts.push(`matched “${String(evidence.matched_text)}”`);
    if (evidence.source_field) parts.push(`from ${String(evidence.source_field)}`);
    if (evidence.reason) parts.push(String(evidence.reason));
    if (payload.expected_revision) parts.push(`revision ${String(payload.expected_revision)}`);
    if (payload.changes && typeof payload.changes === 'object') {
      parts.push(`${Object.keys(payload.changes).length} field(s)`);
    }
    return parts.length ? parts.join(' · ') : '—';
  }

  function queueDecisionButton(label, className, proposal, status) {
    const button = el('button', className, label);
    button.type = 'button';
    button.setAttribute('data-queue-proposal', proposal.proposal_id);
    button.setAttribute('data-queue-status', status);
    button.addEventListener('click', () => queueDecide(proposal, status, button));
    return button;
  }

  // Applying is the step that writes something: a metadata change goes through the
  // same revision-checked writer the editor uses, and a cast claim adds a name.
  // The queue says which kinds have a writer, so the button follows the registry
  // instead of a list kept here.
  function queueApplyButton(proposal) {
    const button = el('button', 'button button-primary', 'Apply');
    button.type = 'button';
    button.setAttribute('data-queue-apply', proposal.proposal_id);
    button.addEventListener('click', () => queueApply(proposal, button));
    return button;
  }

  async function queueApply(proposal, button) {
    const feedback = $('#proposalFeedback');
    const label = subjectOf(proposal);
    button.disabled = true;
    window.AdminV2.setFeedback(feedback, `Applying ${label}…`);
    try {
      const result = await window.AdminV2.postJson(
        `${queueEndpoint}/${encodeURIComponent(proposal.proposal_id)}/apply`,
        { actor: 'admin', dry_run: false },
      );
      const reason = (result && result.reason) || '';
      if (result && result.changed) {
        window.AdminV2.setFeedback(feedback,
          `${label}: ${reason === 'queued' ? 'queued for the metadata writer' : 'written'}.`);
      } else if (reason === 'stale_revision') {
        window.AdminV2.setFeedback(feedback,
          `${label}: the film changed since this proposal (revision `
          + `${result.revision} now), so nothing was written.`, 'error');
      } else if (reason === 'already_current') {
        window.AdminV2.setFeedback(feedback,
          `${label}: the film already holds these values; nothing to write.`);
      } else {
        window.AdminV2.setFeedback(feedback,
          `${label}: nothing was applied (${reason || 'no reason reported'}).`, 'error');
      }
    } catch (error) {
      window.AdminV2.setFeedback(feedback, error.message || 'The change was not applied.', 'error');
    } finally {
      button.disabled = false;
      loadSharedQueue();
    }
  }

  function queueActions(proposal) {
    const actions = el('td');
    if (proposal.status === 'pending') {
      actions.append(
        queueDecisionButton('Approve', 'button button-primary', proposal, 'approved'),
        queueDecisionButton('Reject', 'button button-quiet', proposal, 'rejected'),
        // A name that could belong to two people is not a wrong name: skipping
        // keeps it out of the way without calling the source mistaken.
        queueDecisionButton('Not sure', 'button button-quiet', proposal, 'skipped'),
      );
      return actions;
    }
    if (proposal.status === 'superseded') return actions;
    if (proposal.status === 'approved' && proposal.has_writer && !proposal.applied_at) {
      actions.append(queueApplyButton(proposal));
    }
    actions.append(queueDecisionButton('Revert', 'button button-quiet', proposal, 'pending'));
    return actions;
  }

  async function queueDecide(proposal, status, button) {
    const feedback = $('#proposalFeedback');
    const label = subjectOf(proposal);
    button.disabled = true;
    window.AdminV2.setFeedback(feedback, `${labelFor(status)} ${label}…`);
    try {
      const result = await window.AdminV2.postJson(
        `${queueEndpoint}/${encodeURIComponent(proposal.proposal_id)}/decision`,
        { status, actor: 'admin', note: null },
      );
      if (result && result.changed === false) {
        window.AdminV2.setFeedback(feedback,
          'That proposal had already been decided; the queue is being reloaded.', 'error');
      } else if (status === 'pending') {
        window.AdminV2.setFeedback(feedback,
          `${label}: decision withdrawn${result && result.previous ? ` (was ${statusName(result.previous).toLowerCase()})` : ''}.`);
      } else {
        window.AdminV2.setFeedback(feedback, `${label}: ${statusName(status).toLowerCase()}.`);
      }
    } catch (error) {
      window.AdminV2.setFeedback(feedback, error.message || 'The decision was not stored.', 'error');
    } finally {
      button.disabled = false;
      loadSharedQueue();
    }
  }

  function renderQueueKind(proposals) {
    const rows = proposals.map(proposal => {
      const row = el('tr');
      row.append(
        cell(KIND_LABELS[proposal.kind] || proposal.kind, false, 'Kind'),
        cell(subjectOf(proposal), false, 'Claim'),
        cell(evidenceOf(proposal), false, 'Evidence'),
        cell(proposal.video_title || 'untitled film', false, 'Film'),
        cell(sourceName(proposal.source), false, 'Source'),
        cell(percent(proposal.confidence), true, 'Confidence'),
        cell(statusName(proposal.status), false, 'Status'),
        cell(moment(proposal.created_at), false, 'Added'),
        queueActions(proposal),
      );
      return row;
    });
    const host = $('#proposalQueueRows');
    if (!host) return;
    host.replaceChildren(table(
      [['Kind', false], ['Claim', false], ['Evidence', false], ['Film', false],
        ['Source', false], ['Confidence', true], ['Status', false], ['Added', false],
        ['', false]],
      rows,
      `Nothing in this queue has the "${statusName(statusFilter).toLowerCase()}" status.`,
    ));
  }

  function showCastView(show) {
    const castRows = $('#proposalRows');
    const queueRows = $('#proposalQueueRows');
    if (castRows) castRows.hidden = !show;
    if (queueRows) queueRows.hidden = show;
  }

  // Eight thousand waiting names are two thousand distinct claims, and one claim
  // can cover two thousand films: a caption that names a studio proposes that
  // "performer" for every film of the studio. The grouped view decides the claim,
  // while every film in it keeps its own event and its own history.
  let grouped = false;
  let groupRows = [];
  let activeGroup = 0;

  function groupActionButton(label, className, group, status) {
    const button = el('button', className, label);
    button.type = 'button';
    button.setAttribute('data-group-status', status);
    button.addEventListener('click', event => {
      if (event && typeof event.stopPropagation === 'function') event.stopPropagation();
      decideGroup(group, status, button);
    });
    return button;
  }

  function groupActions(group) {
    const actions = el('td');
    if (statusFilter === 'pending') {
      actions.append(
        groupActionButton('Approve all', 'button button-primary', group, 'approved'),
        groupActionButton('Reject all', 'button button-quiet', group, 'rejected'),
        groupActionButton('Not sure', 'button button-quiet', group, 'skipped'),
      );
    } else if (statusFilter !== 'superseded') {
      actions.append(groupActionButton('Revert all', 'button button-quiet', group, 'pending'));
    }
    return actions;
  }

  function renderGroups(groups) {
    groupRows = groups;
    activeGroup = 0;
    const rows = groups.map((group, position) => {
      const row = el('tr');
      row.setAttribute('data-group-row', String(position));
      row.append(
        cell(group.claim || '(empty claim)', false, 'Claim'),
        cell(count(group.videos), true, 'Films'),
        cell(count(group.proposals), true, 'Proposals'),
        cell((group.sources || []).map(sourceName).join(', ') || '—', false, 'Sources'),
        cell(`${moment(group.first_created)} → ${moment(group.last_created)}`, false, 'Span'),
        groupActions(group),
      );
      row.addEventListener('click', () => { activeGroup = position; paintActiveGroup(); });
      return row;
    });
    const host = $('#proposalQueueRows');
    if (!host) return;
    host.replaceChildren(table(
      [['Claim', false], ['Films', true], ['Proposals', true], ['Sources', false],
        ['First seen', false], ['', false]],
      rows,
      'No claim in this queue has that status.',
    ));
    paintActiveGroup();
  }

  function paintActiveGroup() {
    const host = $('#proposalQueueRows');
    if (!host) return;
    host.querySelectorAll('[data-group-row]').forEach(row => {
      const position = Number(row.getAttribute('data-group-row'));
      row.classList.toggle('is-active', position === activeGroup);
      row.setAttribute('aria-selected', position === activeGroup ? 'true' : 'false');
    });
  }

  async function decideGroup(group, status, button) {
    const feedback = $('#proposalFeedback');
    const label = group.claim || '(empty claim)';
    const films = group.proposals === 1 ? '1 proposal' : `${count(group.proposals)} proposals`;
    button.disabled = true;
    window.AdminV2.setFeedback(feedback, `${labelFor(status)} “${label}” across ${films}…`);
    try {
      const result = await window.AdminV2.postJson(
        `${queueEndpoint}/groups/decision`,
        { kind: group.kind, claim: group.claim, status, actor: 'admin', note: null },
      );
      const changed = (result && result.changed) || 0;
      window.AdminV2.setFeedback(feedback,
        `“${label}”: ${labelFor(status).toLowerCase()} → ${statusName(status).toLowerCase()}`
        + ` on ${count(changed)} proposal${changed === 1 ? '' : 's'}`
        + `${result && result.truncated ? ' (the group was capped; reload to continue)' : ''}.`);
    } catch (error) {
      window.AdminV2.setFeedback(feedback, error.message || 'The decision was not stored.', 'error');
    } finally {
      button.disabled = false;
      loadSharedQueue();
    }
  }

  async function loadGroups() {
    const feedback = $('#proposalFeedback');
    if (!feedback) return;
    const seq = ++requestSeq;
    window.AdminV2.setFeedback(feedback, `Loading the grouped ${KIND_LABELS[kindFilter] || kindFilter} queue…`);
    try {
      const data = await window.AdminV2.getJson(
        `${queueEndpoint}/groups?kind=${encodeURIComponent(kindFilter)}`
        + `&status=${encodeURIComponent(statusFilter)}&limit=200` + sourceQuery(),
      );
      if (seq !== requestSeq) return;
      const groups = (data && data.groups) || [];
      renderGroups(groups);
      const total = groups.reduce((sum, group) => sum + (group.proposals || 0), 0);
      window.AdminV2.setFeedback(feedback,
        `${count(groups.length)} claim${groups.length === 1 ? '' : 's'} covering ${count(total)} `
        + `${statusName(statusFilter).toLowerCase()} proposals · updated ${stamp()}. `
        + 'A key decides the highlighted claim: a approve, r reject, s not sure, and j/k move.');
    } catch (error) {
      if (seq !== requestSeq) return;
      window.AdminV2.setFeedback(feedback, error.message || 'Could not load those claims.', 'error');
    }
  }

  async function loadSharedQueue(nextKind) {
    if (typeof nextKind === 'string') kindFilter = nextKind;
    paintKindButtons();
    const feedback = $('#proposalFeedback');
    if (!feedback) return;
    // Grouping is a view of the shared queue, so it wins over the cast screen.
    if (grouped) {
      showCastView(false);
      return loadGroups();
    }
    if (kindFilter === 'cast') {
      showCastView(true);
      return loadProposals();
    }
    showCastView(false);
    const seq = ++requestSeq;
    window.AdminV2.setFeedback(feedback, `Loading the ${KIND_LABELS[kindFilter] || kindFilter} queue…`);
    try {
      const data = await window.AdminV2.getJson(
        `${queueEndpoint}?kind=${encodeURIComponent(kindFilter)}`
        + `&status=${encodeURIComponent(statusFilter)}&limit=100` + sourceQuery(),
      );
      if (seq !== requestSeq) return;
      const proposals = (data && data.proposals) || [];
      renderQueueKind(proposals);
      window.AdminV2.setFeedback(
        feedback,
        `${proposals.length} ${statusName(statusFilter).toLowerCase()} `
        + `${KIND_LABELS[kindFilter] || kindFilter} proposal${proposals.length === 1 ? '' : 's'} shown`
        + ` · updated ${stamp()}. Approving records the decision on this claim;`
        + ' it never writes cast entries.',
      );
    } catch (error) {
      if (seq !== requestSeq) return;
      window.AdminV2.setFeedback(feedback, error.message || 'Could not load that queue.', 'error');
    }
  }

  async function loadProposals(nextStatus) {
    if (typeof nextStatus === 'string') statusFilter = nextStatus;
    if (kindFilter !== 'cast') return loadSharedQueue();
    const feedback = $('#proposalFeedback');
    if (!feedback) return;
    const seq = ++requestSeq;
    window.AdminV2.setFeedback(feedback, 'Loading the proposal queue…');
    try {
      const [overview, queue] = await Promise.all([
        window.AdminV2.getJson(`${overviewEndpoint}?hours=168`),
        window.AdminV2.getJson(`${queueEndpoint}?kind=cast`
          + `&status=${encodeURIComponent(statusFilter)}&limit=100`),
      ]);
      if (seq !== requestSeq) return;
      renderOverview(overview || {});
      const proposals = ((queue && queue.proposals) || []).map(asCastRow);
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
      loadSharedQueue();
    }, REFRESH_MS);
  }

  function paintKindButtons() {
    document.querySelectorAll('[data-proposal-kind]').forEach(button => {
      const active = button.getAttribute('data-proposal-kind') === kindFilter;
      button.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
    const toggle = $('#proposalGroupToggle');
    if (toggle) toggle.setAttribute('aria-pressed', grouped ? 'true' : 'false');
  }

  // Reviewing two thousand identical claims is keyboard work, so the highlighted
  // claim answers to a, r and s, and j/k move between claims without leaving the
  // row the reviewer is looking at.
  function groupShortcuts(event) {
    if (!grouped || !groupRows.length || !event || event.metaKey || event.ctrlKey
      || event.altKey) return;
    const typing = event.target && /^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName || '');
    if (typing || (preview && !preview.overlay.hidden)) return;
    const group = groupRows[activeGroup];
    if (!group) return;
    const step = delta => {
      activeGroup = Math.max(0, Math.min(groupRows.length - 1, activeGroup + delta));
      paintActiveGroup();
    };
    if (event.key === 'j' || event.key === 'ArrowDown') step(1);
    else if (event.key === 'k' || event.key === 'ArrowUp') step(-1);
    else if (statusFilter === 'pending' && (event.key === 'a' || event.key === 'r' || event.key === 's')) {
      const status = { a: 'approved', r: 'rejected', s: 'skipped' }[event.key];
      decideGroup(group, status, el('button'));
    } else return;
    event.preventDefault();
  }

  Object.assign(window.AdminV2, { loadProposals, loadSharedQueue });
  document.querySelector('#proposalRefresh')?.addEventListener('click', () => loadProposals());
  document.querySelectorAll('[data-proposal-filter]').forEach(button => {
    button.addEventListener('click', () => loadProposals(button.getAttribute('data-proposal-filter')));
  });
  document.querySelectorAll('[data-proposal-kind]').forEach(button => {
    button.addEventListener('click', () => {
      loadSharedQueue(button.getAttribute('data-proposal-kind'));
    });
  });
  document.querySelector('#proposalSourceFilter')?.addEventListener('change', () => {
    loadSharedQueue();
  });
  document.querySelector('#proposalGroupToggle')?.addEventListener('click', () => {
    grouped = !grouped;
    paintKindButtons();
    loadSharedQueue();
  });
  if (typeof document.addEventListener === 'function') {
    document.addEventListener('keydown', groupShortcuts);
  }
})();
