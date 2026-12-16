(() => {
  'use strict';
  /**
   * Automation: what the catalog rules decided on their own, and the few
   * exceptions that deserve a person.
   *
   * Three numbers stay separate on purpose, because the owner asked for exactly
   * that distinction: a decision (the rule stopped), an approval (a person
   * agreed), and a change (data moved). A claim that was already true is closed
   * without writing anything, and a deferred claim is waiting for its source
   * rather than for a reviewer - so it is counted on a line, not listed.
   *
   * The default view is exceptions only. The full queue is one toggle away, which
   * is what keeps the screen readable at 100 000 films.
   */
  const AV = window.AdminV2;
  const $ = selector => document.querySelector(selector);
  const endpoint = '/admin/api/v2/automation';
  const DEFAULT_LIMIT = 25;
  const state = {
    offset: 0,
    limit: DEFAULT_LIMIT,
    rule: '',
    advanced: false,
    seq: 0,
    revert: null,
    loaded: false,
  };

  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = String(text);
    return node;
  };

  const number = value => (Number.isFinite(Number(value)) ? Number(value).toLocaleString('en-US') : '—');

  const when = value => {
    if (!value) return '—';
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? String(value) : parsed.toLocaleString();
  };

  const bytes = value => {
    const size = Number(value);
    if (!Number.isFinite(size) || size < 0) return '—';
    if (size >= 1024 ** 3) return `${(size / 1024 ** 3).toFixed(1)} GB`;
    if (size >= 1024 ** 2) return `${(size / 1024 ** 2).toFixed(1)} MB`;
    return `${Math.round(size / 1024)} kB`;
  };

  const feedback = (message, kind) => {
    const node = $('#automationFeedback');
    if (node) AV.setFeedback(node, message, kind);
  };

  function queryString() {
    const params = new URLSearchParams();
    const decision = $('#automationDecisionFilter')?.value ?? 'review';
    const outcome = $('#automationOutcomeFilter')?.value ?? '';
    if (decision) params.set('decision', decision);
    if (outcome) params.set('outcome', outcome);
    if ($('#automationChangedOnly')?.checked) params.set('changed', 'true');
    if ($('#automationConflictsOnly')?.checked) params.set('conflicts', 'true');
    if (state.rule) params.set('rule', state.rule);
    params.set('limit', String(state.limit));
    params.set('offset', String(state.offset));
    return params.toString();
  }

  const SUMMARY_ROWS = [
    ['changes', 'Claims that changed data'],
    ['videos_changed', 'Different films changed'],
    ['cast_first', 'First cast on a film'],
    ['cast_widened', 'Cast widened'],
    ['applied', 'Writes applied'],
    ['closed_without_change', 'Closed, already true'],
    ['queued_for_review', 'Sent to a person'],
    ['deferred', 'Waiting for a source'],
    ['conflicts', 'Source conflicts'],
    ['failed', 'Failed'],
    ['reverted', 'Reverted'],
    ['rejected', 'Rejected'],
  ];

  function renderNumbers(overview) {
    const holder = $('#automationNumbers');
    if (!holder) return;
    const stats = overview.stats || {};
    const waiting = (stats.state || []).reduce((total, row) => total + Number(row.waiting || 0), 0);
    const pairs = SUMMARY_ROWS.map(([key, label]) => {
      const group = el('div', 'automation-metric');
      group.append(el('dt', 'automation-metric-label', label),
        el('dd', 'automation-metric-value', number(stats[key])));
      return group;
    });
    const waitingGroup = el('div', 'automation-metric automation-metric-quiet');
    waitingGroup.append(el('dt', 'automation-metric-label', 'Claims waiting, not queued'),
      el('dd', 'automation-metric-value', number(waiting)));
    pairs.push(waitingGroup);
    holder.replaceChildren(...pairs);
  }

  function renderStatus(overview) {
    const node = $('#automationStatus');
    if (!node) return;
    const parts = [];
    const rules = overview.rules || {};
    parts.push(`${number(rules.enabled)} of ${number(rules.total)} rules switched on`);
    const audit = overview.gallery_audit || {};
    parts.push(audit.audit_is_stale
      ? 'Gallery audit is out of date: decisions that lean on it wait for a refresh'
      : 'Gallery audit matches the catalog');
    const worker = overview.worker || {};
    parts.push(worker.ready ? 'Worker connected' : 'No worker connected');
    const transfer = overview.transfer || {};
    parts.push(transfer.available
      ? `Source transfer today: ${bytes(transfer.bytes_reserved)} of ${bytes(transfer.daily_limit)}`
      : 'Source transfer usage unavailable');
    node.textContent = parts.join(' — ');
  }

  const age = days => {
    const value = Number(days);
    if (!Number.isFinite(value) || value < 0.5) return 'today';
    if (value < 1) return `${Math.round(value * 24)} h`;
    // Rounded down: an age that reads older than it is would be a false alarm.
    const whole = Math.floor(value);
    return `${number(whole)} ${whole === 1 ? 'day' : 'days'}`;
  };

  const claims = count => `${number(count)} ${Number(count) === 1 ? 'claim' : 'claims'}`;

  const films = count => `${number(count)} ${Number(count) === 1 ? 'film' : 'films'}`;

  /**
   * One row for one group. The server sends the same shape for a problem and for a
   * suggestion: a title, why it is here, what to do, how many claims and films, and
   * how long the oldest one has waited. Older payloads carried only `items`, so they
   * are lifted into the same shape instead of being dropped.
   */
  function groupRow(group, kind) {
    const row = el('div', 'automation-attention-row');
    const body = el('div', 'automation-attention-body');
    body.append(el('strong', '', group.title || group.rule_id || group.key || kind));
    if (group.reason) body.append(el('span', 'automation-attention-reason', group.reason));
    const meta = [`${claims(group.count ?? group.decisions)} on ${films(group.films)}`];
    if (Number(group.oldest_days) > 0) meta.push(`oldest ${age(group.oldest_days)}`);
    if (group.last_at) meta.push(`last ${when(group.last_at)}`);
    body.append(el('span', 'automation-attention-meta', meta.join(' · ')));
    if (group.next_step) body.append(el('span', 'automation-attention-step', group.next_step));
    row.append(body);
    const ruleIds = Array.isArray(group.rule_ids)
      ? group.rule_ids
      : (group.rule_id ? [group.rule_id] : []);
    if (ruleIds.length) {
      const show = el('button', 'button button-quiet', 'Show these decisions');
      show.type = 'button';
      show.addEventListener('click', () => {
        state.rule = ruleIds[0];
        state.offset = 0;
        feedback(`Filtered by ${ruleIds[0]}. Use Show the full queue, then clear the rule filter.`);
        void loadHistory();
      });
      row.append(show);
    }
    return row;
  }

  function legacyGroups(digest) {
    return (digest.items || []).map(item => ({
      key: item.rule_id, title: item.rule_id, count: item.decisions,
      films: item.films, last_at: item.last_at, rule_ids: [item.rule_id],
    }));
  }

  function renderAttention(digest) {
    const holder = $('#automationAttentionRows');
    if (!holder) return;
    const groups = digest.required && Array.isArray(digest.required.groups)
      ? digest.required.groups
      : legacyGroups(digest);
    if (!groups.length) {
      holder.replaceChildren(el('p', 'catalog-feedback',
        'Nothing requires you: no failed pass, no blocked write, no unfinished undo.'));
      return;
    }
    holder.replaceChildren(...groups.map(group => groupRow(group, 'required')));
  }

  /**
   * Suggestions, never tasks. They are listed so a reader can pick one up when they
   * feel like it; the summary line says how many wait and how old the oldest is, so
   * the size of the backlog is visible without being an alarm.
   */
  function renderOptional(digest) {
    const summary = $('#automationOptionalSummary');
    const holder = $('#automationOptionalRows');
    const optional = digest.optional || {};
    const groups = Array.isArray(optional.groups) ? optional.groups : [];
    const total = Number(optional.total || 0);
    if (summary) {
      summary.textContent = total
        ? `${number(total)} suggestions waiting, oldest ${age(optional.oldest_days)}. `
          + 'Reading them is a choice: every film is available without them.'
        : 'No suggestions waiting.';
    }
    if (!holder) return;
    if (!groups.length) {
      holder.replaceChildren();
      return;
    }
    holder.replaceChildren(...groups.map(group => groupRow(group, 'optional')));
  }

  function ruleCell(rule) {
    const cell = el('td', 'automation-rule-cell');
    cell.append(el('strong', '', rule.rule_id), el('span', 'automation-rule-reason', rule.reason));
    return cell;
  }

  function renderRules(rules) {
    const body = $('#automationRuleRows');
    if (!body) return;
    body.replaceChildren(...rules.map(rule => {
      const row = el('tr');
      const toggle = el('td');
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.checked = Boolean(rule.enabled);
      input.setAttribute('aria-label', `Enable rule ${rule.rule_id}`);
      input.addEventListener('change', () => switchRule(rule.rule_id, input));
      toggle.append(input);
      row.append(
        ruleCell(rule),
        el('td', '', rule.decision),
        el('td', '', number(rule.decisions)),
        el('td', '', number(rule.changes)),
        toggle,
      );
      return row;
    }));
  }

  function changeCell(decision) {
    const cell = el('td');
    if (decision.cast_first) cell.append(el('span', 'automation-badge', 'first cast'));
    if (decision.cast_widened) cell.append(el('span', 'automation-badge', 'cast widened'));
    if (decision.changed) cell.append(el('span', 'automation-badge', 'data changed'));
    if (decision.reverted_at) cell.append(el('span', 'automation-badge automation-badge-quiet', 'reverted'));
    if (!cell.children.length) cell.append(el('span', '', 'nothing written'));
    return cell;
  }

  function revertCell(decision) {
    const cell = el('td');
    if (decision.reverted_at) return cell;
    const revertible = decision.changed
      && ['applied', 'closed'].includes(String(decision.outcome));
    if (!revertible) return cell;
    const pending = state.revert === decision.decision_id;
    const button = el('button', 'button button-quiet',
      pending ? 'Confirm revert' : 'Prepare revert');
    button.type = 'button';
    // The first click only prepares: the confirm click is the one that writes.
    button.addEventListener('click', () => revert(decision.decision_id, pending));
    cell.append(button);
    return cell;
  }

  function renderHistory(decisions) {
    const body = $('#automationHistoryRows');
    if (!body) return;
    if (!decisions.length) {
      body.replaceChildren(el('tr', '', 'No decision matches this filter.'));
      return;
    }
    body.replaceChildren(...decisions.map(decision => {
      const row = el('tr');
      row.append(
        el('td', '', when(decision.at)),
        el('td', '', decision.rule_id),
        el('td', '', decision.video_id || '—'),
        el('td', '', decision.decision),
        el('td', '', decision.outcome),
        changeCell(decision),
        revertCell(decision),
      );
      return row;
    }));
  }

  function renderPagination(shown) {
    const holder = $('#automationHistoryPagination');
    if (!holder) return;
    // The history is a window, not a counted list: only a full page means there is
    // more behind it, so the buttons appear exactly when they can do something.
    holder.hidden = !(shown >= state.limit || state.offset > 0);
    const info = $('#automationHistoryPageInfo');
    if (info) {
      const from = shown ? state.offset + 1 : 0;
      info.textContent = `${number(from)}–${number(state.offset + shown)}`;
    }
    const prev = $('#automationHistoryPrev');
    if (prev) prev.disabled = state.offset === 0;
    const next = $('#automationHistoryNext');
    if (next) next.disabled = shown < state.limit;
  }

  async function switchRule(ruleId, input) {
    input.disabled = true;
    feedback(`Switching ${ruleId} ${input.checked ? 'on' : 'off'}…`);
    try {
      await AV.postJson(`${endpoint}/rules/${encodeURIComponent(ruleId)}/enabled`,
        { enabled: input.checked });
      feedback(`${ruleId} is now ${input.checked ? 'on' : 'off'}. The next pass follows it.`);
      await loadRules();
    } catch (error) {
      input.checked = !input.checked;
      feedback(error.message || 'The rule was not changed.', 'error');
    } finally {
      input.disabled = false;
    }
  }

  async function revert(decisionId, confirmed) {
    feedback(confirmed ? 'Reverting…' : 'Preparing the revert…');
    try {
      const result = await AV.postJson(
        `${endpoint}/decisions/${encodeURIComponent(decisionId)}/revert`,
        { dry_run: !confirmed, force: false });
      if (!confirmed) {
        state.revert = decisionId;
        feedback(`Revert prepared: ${(result.would_restore || []).join(', ') || 'nothing to restore'}.`
          + ' Confirm it to write the change.');
        await loadHistory();
        return;
      }
      state.revert = null;
      feedback(result.changed ? 'Revert written.' : 'Nothing needed restoring.');
      await load();
    } catch (error) {
      state.revert = null;
      feedback(error.message || 'The revert was not written.', 'error');
      await loadHistory();
    }
  }

  async function loadHistory() {
    const seq = state.seq;
    const payload = await AV.getJson(`${endpoint}/decisions?${queryString()}`);
    if (seq !== state.seq) return;
    const decisions = payload.decisions || [];
    renderHistory(decisions);
    renderPagination(decisions.length);
  }

  async function loadRules() {
    const payload = await AV.getJson(`${endpoint}/rules`);
    renderRules(payload.rules || []);
  }

  async function load() {
    const seq = ++state.seq;
    feedback('Loading the automation summary…');
    try {
      const [overview, attention, payload] = await Promise.all([
        AV.getJson(`${endpoint}/overview`),
        AV.getJson(`${endpoint}/attention?limit=20`),
        AV.getJson(`${endpoint}/decisions?${queryString()}`),
      ]);
      if (seq !== state.seq) return;
      renderNumbers(overview);
      renderStatus(overview);
      renderAttention(attention);
      renderOptional(attention);
      const decisions = payload.decisions || [];
      renderHistory(decisions);
      renderPagination(decisions.length);
      const stats = overview.stats || {};
      const required = attention.required || null;
      const needing = required
        ? Number(required.total || 0)
        : Number(attention.items ? attention.items.length : 0);
      const kinds = required ? (required.groups || []).length : needing;
      const optionalTotal = Number((attention.optional || {}).total || 0);
      const unseenTotal = Number((attention.unseen || {}).total || 0);
      const unseenNote = unseenTotal ? `, ${number(unseenTotal)} not yet evaluated` : '';
      feedback(needing
        ? `${number(needing)} claims are stuck in ${number(kinds)} kinds of problem; `
          + `${number(stats.videos_changed)} films changed in the window${unseenNote}.`
        : `Nothing requires you. ${number(stats.videos_changed)} films changed in the window, `
          + `${number(stats.closed_without_change)} claims were already true, `
          + `${number(optionalTotal)} suggestions wait whenever you want them${unseenNote}.`);
      state.loaded = true;
      await loadRules();
    } catch (error) {
      if (seq !== state.seq) return;
      feedback(error.message || 'The automation summary is unavailable.', 'error');
    }
  }

  function toggleAdvanced() {
    const button = $('#automationAdvancedToggle');
    state.advanced = !state.advanced;
    if (button) {
      button.setAttribute('aria-expanded', String(state.advanced));
      button.textContent = state.advanced ? 'Show exceptions only' : 'Show the full queue';
    }
    const select = $('#automationDecisionFilter');
    if (select) select.value = state.advanced ? '' : 'review';
    state.rule = '';
    state.offset = 0;
    feedback(state.advanced
      ? 'Showing every decision, including work the automation finished on its own.'
      : 'Showing exceptions only.');
    void loadHistory().catch(error => feedback(error.message || 'The history is unavailable.', 'error'));
  }

  function reload() {
    state.offset = 0;
    state.revert = null;
    void load().catch(error => feedback(error.message || 'The history is unavailable.', 'error'));
  }

  Object.assign(AV, { loadAutomation: load });
  $('#automationRefresh')?.addEventListener('click', reload);
  $('#automationAdvancedToggle')?.addEventListener('click', toggleAdvanced);
  ['#automationDecisionFilter', '#automationOutcomeFilter',
    '#automationChangedOnly', '#automationConflictsOnly'].forEach(selector => {
    const node = $(selector);
    if (!node) return;
    node.addEventListener('change', () => {
      state.offset = 0;
        void loadHistory().catch(error => feedback(error.message || 'The history is unavailable.', 'error'));
    });
  });
  $('#automationHistoryPrev')?.addEventListener('click', () => {
    state.offset = Math.max(0, state.offset - state.limit);
    void loadHistory().catch(error => feedback(error.message, 'error'));
  });
  $('#automationHistoryNext')?.addEventListener('click', () => {
    state.offset += state.limit;
    void loadHistory().catch(error => feedback(error.message, 'error'));
  });
})();
