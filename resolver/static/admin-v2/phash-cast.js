(() => {
  'use strict';
  /**
   * Admin V2 interface for scheduled pHash face analysis and reversible auto-cast.
   *
   * Service telemetry keeps adult-sync and adult-resolver strictly separate:
   * when sync has not published a fresh heartbeat, sync state is rendered as
   * Unknown rather than inferred from resolver's own environment.
   */
  const AV = window.AdminV2;
  const $ = selector => document.querySelector(selector);
  const endpoint = '/admin/api/v2/phash-cast';
  const state = {
    seq: 0,
    busy: false,
    readOnly: false,
    readOnlyReason: '',
    revertDecisionId: null,
    revertBatchId: null,
  };

  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  };

  const num = value => (Number.isFinite(Number(value)) ? Number(value).toLocaleString('en-US') : '0');

  const when = value => {
    if (!value) return 'Never';
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? String(value) : parsed.toLocaleString();
  };

  const feedback = (message, kind) => {
    const node = $('#phashCastFeedback');
    if (node) AV.setFeedback(node, message, kind);
  };

  const WRITE_CONTROLS = [
    '#phashCastScheduleToggle',
    '#phashCastAutoMode',
    '#phashCastAutoApplyToggle',
    '#phashCastSettingsReason',
    '#phashCastSaveSettings',
    '#phashCastEmergencyStop',
    '#phashCastPerformerSubmit',
    '#phashCastSourceSubmit',
    '#phashCastBatchRevertBtn',
  ];

  function syncWriteControls() {
    const disabled = state.readOnly || state.busy;
    for (const selector of WRITE_CONTROLS) {
      const node = $(selector);
      if (node) node.disabled = disabled;
    }
    const rowButtons = document.querySelectorAll?.('#phashCastDecisionRows button') || [];
    for (const btn of rowButtons) {
      btn.disabled = disabled;
    }
    const banner = $('#phashCastReadOnlyBanner');
    if (banner) {
      banner.hidden = !state.readOnly;
      banner.textContent = state.readOnly
        ? (state.readOnlyReason || 'Read-only admin mode: changes and reverts are disabled.')
        : '';
    }
  }

  function kvRow(list, label, value) {
    list.append(el('dt', '', label), el('dd', '', value));
  }

  function renderServices(overview) {
    const holder = $('#phashCastServiceCards');
    if (!holder) return;
    const services = overview.services || {};
    const sync = services.sync || { known: false, state: 'unknown' };
    const resolver = services.resolver || {};
    const activity = services.last_activity || overview.services?.last_activity || {};

    const syncCard = el('article', 'phash-cast-service-card');
    const syncHead = el('h4', '', 'adult-sync (pHash scheduler)');
    const syncBadge = el(
      'span',
      sync.known ? 'automation-badge' : 'automation-badge automation-badge-quiet',
      sync.known ? String(sync.state || 'off').toUpperCase() : 'UNKNOWN',
    );
    syncHead.append(syncBadge);
    const syncKv = el('dl', 'phash-cast-kv');
    if (sync.known) {
      kvRow(syncKv, 'Requested schedule', sync.requested_schedule_enabled ? 'ON' : 'OFF');
      kvRow(syncKv, 'Active schedule', sync.active_schedule_enabled ? 'ON' : 'OFF');
      kvRow(syncKv, 'Source', sync.settings_source || 'unknown');
      kvRow(syncKv, 'Block reason', sync.block_reason || 'None');
      kvRow(syncKv, 'Frames dir writable', sync.frames_dir_writable ? 'Yes' : 'No');
    } else {
      kvRow(syncKv, 'State', 'Unknown (no confirmed sync heartbeat)');
      kvRow(syncKv, 'Requested / Active', 'Unknown — not inferred from resolver');
      kvRow(syncKv, 'Block reason', sync.block_reason || 'sync_status_unconfirmed');
    }
    kvRow(syncKv, 'Last scheduled pHash', when(activity.scheduled_phash_at));
    syncCard.append(syncHead, syncKv);

    const resCard = el('article', 'phash-cast-service-card');
    const resHead = el('h4', '', 'adult-resolver (worker & policy)');
    resHead.append(el('span', 'automation-badge', String(resolver.active_mode || overview.settings?.auto_mode || 'off').toUpperCase()));
    const resKv = el('dl', 'phash-cast-kv');
    kvRow(resKv, 'Requested mode', String(resolver.requested_mode || overview.settings?.auto_mode_wanted || 'off').toUpperCase());
    kvRow(resKv, 'Active mode', String(resolver.active_mode || overview.settings?.auto_mode || 'off').toUpperCase());
    kvRow(resKv, 'Env write kill switch', resolver.auto_apply_env_enabled ? 'OPEN (true)' : 'CLOSED (false)');
    kvRow(resKv, 'Queue worker', resolver.worker_known ? (resolver.worker_running ? 'Running' : 'Stopped') : (resolver.queue_enabled ? 'Configured (no heartbeat yet)' : 'Disabled'));
    kvRow(resKv, 'Source', resolver.settings_source || overview.settings?.settings_source || 'environment');
    kvRow(resKv, 'Block reason', resolver.block_reason || overview.settings?.block_reason || 'None');
    kvRow(resKv, 'Last analysis / cast', `${when(activity.face_analysis_at)} / ${when(activity.auto_cast_decision_at)}`);
    resCard.append(resHead, resKv);

    holder.replaceChildren(syncCard, resCard);
  }

  const FILM_METRICS = [
    ['selected', 'Selected for pHash'],
    ['phash_stored', 'Stored pHash'],
    ['face_queued', 'Analysis queued'],
    ['face_done', 'Analysis finished'],
    ['face_skipped', 'Analysis skipped'],
    ['no_frames', 'No frames extracted'],
    ['no_usable_face', 'No usable face'],
    ['ambiguous', 'Ambiguous / lookalike'],
    ['suggestions', 'Auto-level suggestions'],
    ['shadow_would_apply', 'SHADOW would apply'],
    ['applied', 'AUTO cast films'],
    ['cast_first', 'First cast on film'],
    ['cast_widened', 'Cast widened'],
    ['reverted', 'Reverted films'],
    ['revert_conflicts', 'Revert conflicts'],
    ['face_failed', 'Analysis failures'],
  ];

  const DECISION_METRICS = [
    ['shadow_auto_suggestions', 'Shadow auto signals'],
    ['shadow_candidate_suggestions', 'Shadow candidate signals'],
    ['shadow_no_result', 'No result'],
    ['shadow_would_apply', 'SHADOW decisions'],
    ['applied', 'AUTO applied decisions'],
    ['already_in_cast', 'Already in cast'],
    ['blocked', 'Blocked by gates'],
    ['reverted', 'Reverted decisions'],
    ['revert_conflicts', 'Revert conflicts'],
    ['failed', 'Errors'],
  ];

  function renderMetricList(selector, data, rows) {
    const holder = $(selector);
    if (!holder) return;
    holder.replaceChildren(...rows.map(([key, label]) => {
      const box = el('div', 'automation-metric');
      box.append(el('dt', 'automation-metric-label', label), el('dd', 'automation-metric-value', num(data[key])));
      return box;
    }));
  }

  function withShadowReasons(overview) {
    // A SHADOW pilot leaves the audit empty, so its "why" lives in the shadow
    // block: codes and counts, never a person.
    const merged = Object.assign({}, overview.block_reasons || {});
    const shadow = (overview.shadow && overview.shadow.reasons) || {};
    Object.entries(shadow).forEach(([code, counts]) => {
      const films = counts && typeof counts === 'object' ? counts.films : counts;
      merged[`shadow: ${code}`] = num(films);
    });
    return merged;
  }

  function renderBlockReasons(reasons) {
    const wrap = $('#phashCastBlockReasonsWrap');
    const list = $('#phashCastBlockReasons');
    if (!wrap || !list) return;
    const entries = Object.entries(reasons || {});
    wrap.hidden = !entries.length;
    list.replaceChildren(...entries.map(([reason, count]) => el('li', '', `${reason}: ${num(count)}`)));
  }

  function renderSettingsForm(overview) {
    const s = overview.settings || {};
    const sched = $('#phashCastScheduleToggle');
    const mode = $('#phashCastAutoMode');
    const apply = $('#phashCastAutoApplyToggle');
    if (sched) sched.checked = Boolean(s.schedule_analysis_wanted);
    if (mode) mode.value = s.auto_mode_wanted || 'off';
    if (apply) apply.checked = Boolean(s.auto_apply_wanted);

    const wrap = $('#phashCastSettingEventsWrap');
    const rows = $('#phashCastSettingEventsRows');
    const events = overview.recent_setting_events || [];
    if (wrap) wrap.hidden = !events.length;
    if (rows) {
      rows.replaceChildren(...events.map(ev => {
        const tr = el('tr');
        const after = ev.after || {};
        tr.append(
          el('td', '', when(ev.created_at)),
          el('td', '', ev.actor || 'admin'),
          el('td', '', `schedule=${after.schedule_analysis_enabled ? 'ON' : 'OFF'}, mode=${String(after.auto_mode || 'off').toUpperCase()}, apply=${after.auto_apply_enabled ? 'ON' : 'OFF'}`),
          el('td', '', ev.reason || '—'),
        );
        return tr;
      }));
    }
  }

  function renderEligibility(data) {
    const perfBody = $('#phashCastEligiblePerformersRows');
    const srcBody = $('#phashCastEligibleSourcesRows');
    if (perfBody) {
      const items = data.performers || [];
      if (!items.length) {
        const tr = el('tr');
        tr.append(el('td', '', 'No eligible performers enrolled (default-deny active).'));
        perfBody.replaceChildren(tr);
      } else {
        perfBody.replaceChildren(...items.map(item => {
          const tr = el('tr');
          tr.append(
            el('td', '', `${item.name} (${item.performer_id})`),
            el('td', '', item.adult_verified ? 'Verified' : 'Unverified'),
            el('td', '', item.opt_in_enabled && !item.revoked_at ? 'Enabled' : 'Revoked/Off'),
            el('td', '', item.verification_note || '—'),
          );
          return tr;
        }));
      }
    }
    if (srcBody) {
      const items = data.sources || [];
      if (!items.length) {
        const tr = el('tr');
        tr.append(el('td', '', 'No eligible materials or channels enrolled (default-deny active).'));
        srcBody.replaceChildren(tr);
      } else {
        srcBody.replaceChildren(...items.map(item => {
          const tr = el('tr');
          tr.append(
            el('td', '', item.source_key),
            el('td', '', item.adult_verified ? 'Verified' : 'Unverified'),
            el('td', '', item.opt_in_enabled && !item.revoked_at ? 'Enabled' : 'Revoked/Off'),
            el('td', '', item.allow_without_existing_cast ? 'Allowed' : 'Widening only'),
          );
          return tr;
        }));
      }
    }
  }

  function renderDecisions(decisions) {
    const rows = $('#phashCastDecisionRows');
    if (!rows) return;
    if (!decisions.length) {
      const tr = el('tr');
      tr.append(el('td', '', 'No auto-cast decisions match this filter.'));
      rows.replaceChildren(tr);
      return;
    }
    rows.replaceChildren(...decisions.map(item => {
      const tr = el('tr');
      const details = item.added_names?.length
        ? `+${item.added_names.join(', ')} (${item.confirming_source || item.reason})`
        : item.reason;
      const actionCell = el('td');
      if (item.outcome === 'applied' && !item.reverted_at) {
        const pending = state.revertDecisionId === item.decision_id;
        const btn = el('button', 'button button-quiet', pending ? 'Confirm revert' : 'Prepare revert');
        btn.type = 'button';
        btn.disabled = state.readOnly || state.busy;
        btn.addEventListener('click', () => revertDecision(item.decision_id, pending));
        actionCell.append(btn);
      }
      tr.append(
        el('td', '', when(item.created_at)),
        el('td', '', item.batch_id || '—'),
        el('td', '', item.video_id || '—'),
        el('td', '', item.performer_name || item.performer_id),
        el('td', '', String(item.mode || 'off').toUpperCase()),
        el('td', '', item.outcome),
        el('td', '', details || '—'),
        actionCell,
      );
      return tr;
    }));
  }

  function overviewQuery() {
    const params = new URLSearchParams();
    const src = $('#phashCastSourceFilter')?.value || 'all';
    const hrs = $('#phashCastWindowFilter')?.value || '';
    params.set('source', src);
    if (hrs) params.set('hours', hrs);
    return params.toString();
  }

  function decisionsQuery() {
    const params = new URLSearchParams();
    const src = $('#phashCastSourceFilter')?.value || 'all';
    const mode = $('#phashCastModeFilter')?.value || '';
    const outcome = $('#phashCastOutcomeFilter')?.value || '';
    // The window belongs to both halves of the panel: films and decisions.
    const hrs = $('#phashCastWindowFilter')?.value || '';
    params.set('source', src);
    if (mode) params.set('mode', mode);
    if (outcome) params.set('outcome', outcome);
    if (hrs) params.set('hours', hrs);
    params.set('limit', '50');
    return params.toString();
  }

  async function refreshWriteAccess() {
    try {
      const caps = await AV.getJson('/admin/api/v2/capabilities');
      state.readOnly = caps.actions_enabled !== true;
      state.readOnlyReason = caps.read_only_reason === 'admin_disabled'
        ? 'Admin actions are disabled (read-only).'
        : (state.readOnly ? 'Write actions are paused (read-only mode).' : '');
    } catch {
      state.readOnly = true;
      state.readOnlyReason = 'Unable to verify write capabilities; write controls disabled.';
    }
    syncWriteControls();
  }

  async function load() {
    const seq = ++state.seq;
    feedback('Loading pHash & face-cast telemetry…');
    await refreshWriteAccess();
    try {
      const [overview, eligibility, decisionData] = await Promise.all([
        AV.getJson(`${endpoint}/overview?${overviewQuery()}`),
        AV.getJson(`${endpoint}/eligibility?limit=100`),
        AV.getJson(`${endpoint}/decisions?${decisionsQuery()}`),
      ]);
      if (seq !== state.seq) return;
      renderServices(overview);
      renderMetricList('#phashCastFilmMetrics', overview.films || {}, FILM_METRICS);
      renderMetricList('#phashCastDecisionMetrics', overview.decisions || {}, DECISION_METRICS);
      renderBlockReasons(withShadowReasons(overview));
      renderSettingsForm(overview);
      renderEligibility(eligibility);
      renderDecisions(decisionData.decisions || []);
      const modeLabel = String(overview.settings?.auto_mode || 'off').toUpperCase();
      feedback(`Mode: ${modeLabel}. Scheduled face analysis: ${overview.settings?.schedule_analysis_enabled ? 'ON' : 'OFF'}.`);
    } catch (error) {
      if (seq !== state.seq) return;
      feedback(error.message || 'pHash & face-cast panel is unavailable.', 'error');
    }
  }

  async function runMutation(work) {
    if (state.busy || state.readOnly) return;
    state.busy = true;
    syncWriteControls();
    try {
      await work();
    } finally {
      state.busy = false;
      syncWriteControls();
    }
  }

  async function saveSettings() {
    const schedule_analysis_enabled = Boolean($('#phashCastScheduleToggle')?.checked);
    const auto_mode = $('#phashCastAutoMode')?.value || 'off';
    const auto_apply_enabled = Boolean($('#phashCastAutoApplyToggle')?.checked);
    const reason = ($('#phashCastSettingsReason')?.value || '').trim();
    if (auto_mode === 'auto' && !auto_apply_enabled) {
      feedback('To select AUTO mode, also check Allow automatic cast writes.', 'error');
      return;
    }
    await runMutation(async () => {
      feedback('Saving pHash & face-cast settings…');
      await AV.postJson(`${endpoint}/settings`, {
        schedule_analysis_enabled,
        auto_mode,
        auto_apply_enabled,
        ...(reason ? { reason } : {}),
      });
      await load();
    }).catch(err => feedback(err.message || 'Could not update settings.', 'error'));
  }

  async function emergencyStop() {
    await runMutation(async () => {
      feedback('Activating emergency stop (ALL OFF)…');
      await AV.postJson(`${endpoint}/stop`, { reason: 'admin_v2_emergency_stop' });
      state.revertDecisionId = null;
      state.revertBatchId = null;
      await load();
    }).catch(err => feedback(err.message || 'Emergency stop failed.', 'error'));
  }

  async function submitPerformerEligibility(event) {
    event.preventDefault();
    const performer_id = ($('#phashCastPerformerId')?.value || '').trim();
    const adult_verified = Boolean($('#phashCastPerformerAdult')?.checked);
    const opt_in_enabled = Boolean($('#phashCastPerformerOptIn')?.checked);
    const verification_note = ($('#phashCastPerformerNote')?.value || '').trim();
    await runMutation(async () => {
      feedback('Saving performer eligibility…');
      await AV.postJson(`${endpoint}/eligibility/performers`, {
        performer_id,
        adult_verified,
        opt_in_enabled,
        ...(verification_note ? { verification_note } : {}),
      });
      await load();
    }).catch(err => feedback(err.message || 'Could not save performer eligibility.', 'error'));
  }

  async function submitSourceEligibility(event) {
    event.preventDefault();
    const source_kind = $('#phashCastSourceKind')?.value || 'video';
    const source_value = ($('#phashCastSourceValue')?.value || '').trim();
    const adult_verified = Boolean($('#phashCastSourceAdult')?.checked);
    const opt_in_enabled = Boolean($('#phashCastSourceOptIn')?.checked);
    const allow_without_existing_cast = Boolean($('#phashCastSourceAllowEmpty')?.checked);
    const verification_note = ($('#phashCastSourceNote')?.value || '').trim();
    await runMutation(async () => {
      feedback('Saving source eligibility…');
      await AV.postJson(`${endpoint}/eligibility/sources`, {
        source_kind,
        source_value,
        adult_verified,
        opt_in_enabled,
        allow_without_existing_cast,
        ...(verification_note ? { verification_note } : {}),
      });
      await load();
    }).catch(err => feedback(err.message || 'Could not save source eligibility.', 'error'));
  }

  async function revertDecision(decisionId, confirmed) {
    await runMutation(async () => {
      feedback(confirmed ? 'Reverting auto-cast decision…' : 'Preparing dry-run revert preview…');
      const res = await AV.postJson(`${endpoint}/decisions/${encodeURIComponent(decisionId)}/revert`, {
        dry_run: !confirmed,
      });
      if (!confirmed) {
        state.revertDecisionId = decisionId;
        feedback(`Preview ready: would remove ${(res.removed_names || []).join(', ') || 'none'}. Click Confirm revert to write.`);
        const decisionData = await AV.getJson(`${endpoint}/decisions?${decisionsQuery()}`);
        renderDecisions(decisionData.decisions || []);
        return;
      }
      state.revertDecisionId = null;
      await load();
    }).catch(err => {
      state.revertDecisionId = null;
      feedback(err.message || 'Revert failed or conflicted.', 'error');
    });
  }

  async function revertBatch() {
    const batchId = ($('#phashCastBatchRevertInput')?.value || '').trim();
    if (!batchId) {
      feedback('Enter a Batch ID to preview or revert.', 'error');
      return;
    }
    const confirmed = state.revertBatchId === batchId;
    await runMutation(async () => {
      feedback(confirmed ? `Reverting batch ${batchId}…` : `Preparing dry-run batch revert for ${batchId}…`);
      const res = await AV.postJson(`${endpoint}/batches/${encodeURIComponent(batchId)}/revert`, {
        dry_run: !confirmed,
      });
      if (!confirmed) {
        state.revertBatchId = batchId;
        const btn = $('#phashCastBatchRevertBtn');
        if (btn) btn.textContent = 'Confirm batch revert';
        feedback(`Batch preview: ${num(res.reverted)} ready to revert, ${num(res.conflicts)} conflicts. Click Confirm batch revert to apply.`);
        return;
      }
      state.revertBatchId = null;
      const btn = $('#phashCastBatchRevertBtn');
      if (btn) btn.textContent = 'Preview batch revert';
      await load();
    }).catch(err => {
      state.revertBatchId = null;
      const btn = $('#phashCastBatchRevertBtn');
      if (btn) btn.textContent = 'Preview batch revert';
      feedback(err.message || 'Batch revert failed.', 'error');
    });
  }

  Object.assign(AV, { loadPhashCast: load });
  $('#phashCastRefresh')?.addEventListener('click', () => { state.revertDecisionId = null; state.revertBatchId = null; return load(); });
  $('#phashCastSaveSettings')?.addEventListener('click', () => saveSettings());
  $('#phashCastEmergencyStop')?.addEventListener('click', () => emergencyStop());
  $('#phashCastPerformerForm')?.addEventListener('submit', event => submitPerformerEligibility(event));
  $('#phashCastSourceForm')?.addEventListener('submit', event => submitSourceEligibility(event));
  $('#phashCastBatchRevertBtn')?.addEventListener('click', () => revertBatch());
  $('#phashCastBatchRevertInput')?.addEventListener('input', () => {
    state.revertBatchId = null;
    const btn = $('#phashCastBatchRevertBtn');
    if (btn) btn.textContent = 'Preview batch revert';
  });
  ['#phashCastSourceFilter', '#phashCastWindowFilter', '#phashCastModeFilter', '#phashCastOutcomeFilter'].forEach(sel => {
    $(sel)?.addEventListener('change', () => { state.revertDecisionId = null; return load(); });
  });
})();
