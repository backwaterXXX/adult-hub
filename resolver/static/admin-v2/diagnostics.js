(() => {
  'use strict';
  const $ = selector => document.querySelector(selector);
  let requestSeq = 0;
  const labels = new Map([
    ['postgresql', 'PostgreSQL'], ['resolver', 'Resolver'], ['sync_worker', 'Sync worker'],
    ['phash_worker', 'pHash worker'],
  ]);
  const actions = new Map([
    ['sync', 'Source synchronization'], ['backup_create', 'Database backup'],
    ['backup_restore_test', 'Backup restore test'], ['metadata_quality_audit', 'Metadata quality audit'],
    ['consistency_audit', 'File consistency audit'], ['catalog_full_audit', 'Full catalog audit'],
    ['duplicate_reconcile', 'Duplicate reconciliation'], ['performer_merge', 'Merge performers'],
    ['availability_check', 'Check availability'], ['metadata_update', 'Update metadata'],
    ['metadata_backfill', 'External metadata scan'],
    ['audit_repair_files', 'Repair catalog files'],
  ]);
  const failureMessages = new Map([
    ['operation_timeout', 'A required operation timed out.'], ['connection_failed', 'Could not connect to a required service.'],
    ['permission_denied', 'Access to a required resource was denied.'], ['file_missing', 'A required file was not found.'],
    ['stale_operation', 'The operation no longer matches current data.'], ['remote_service_failed', 'A required service returned an unsuccessful response.'],
  ]);
  const states = new Map([
    ['healthy', 'Healthy'], ['unavailable', 'Unavailable'], ['not_configured', 'Not configured'], ['unknown', 'Unknown'],
  ]);
  const causeLabels = new Map([
    ['healthy', ['Healthy', 'pill-success']],
    ['source_delay', ['Source delay', 'pill-warning']],
    ['server_overload', ['Server overload', 'pill-warning']],
    ['network_issue', ['Network issue', 'pill-warning']],
    ['decoding_issue', ['Decoding issue', 'pill-warning']],
    ['unknown', ['Unknown', 'pill-neutral']],
  ]);
  const formatPostCancel = bytes => {
    if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes < 0) return 'Unknown';
    if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    if (bytes >= 1024) return `${Math.round(bytes / 1024)} KB`;
    return `${bytes} B`;
  };
  const kpiCard = (label, value, caption) => {
    const card = el('article', 'metric-card');
    card.append(el('span', '', label), el('strong', 'metric-value', value));
    if (caption) card.append(el('span', 'metric-caption', caption));
    return card;
  };
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = String(text);
    return node;
  };
  const date = value => {
    const numeric = typeof value === 'number' && value < 100000000000 ? value * 1000 : value;
    const parsed = value === null || value === undefined ? null : new Date(numeric);
    return parsed && !Number.isNaN(parsed.getTime()) ? parsed.toLocaleString('en-US') : 'Unavailable';
  };
  function renderPlaybackSessions(payload, failed) {
    const summaryHost = $('#systemPlaybackSummary');
    const rowsHost = $('#systemPlaybackRows');
    if (!summaryHost || !rowsHost) return;
    summaryHost.replaceChildren();
    rowsHost.replaceChildren();
    if (failed || !payload || payload.ok === false || !Array.isArray(payload.sessions)) {
      rowsHost.append(el('p', 'catalog-state', 'Playback session history is unavailable.'));
      return;
    }
    const s = payload.summary || {};
    const ffP50 = typeof s.first_frame_p50_ms === 'number' ? `${s.first_frame_p50_ms} ms` : '—';
    const ffP95 = typeof s.first_frame_p95_ms === 'number' ? `${s.first_frame_p95_ms} ms` : '—';
    const seekAvg = typeof s.seek_resume_avg_ms === 'number' ? `${s.seek_resume_avg_ms} ms` : '—';
    const stallsH = typeof s.stalls_per_hour === 'number' ? `${s.stalls_per_hour}/h` : '—';
    summaryHost.append(
      kpiCard('First frame (p50 / p95)', `${ffP50} / ${ffP95}`, `${s.sessions ?? 0} session(s)`),
      kpiCard('Seek resume avg', seekAvg, `Rebuffers: ${s.rebuffer_count ?? 0}`),
      kpiCard('Stalls per hour', stallsH, `Stall time: ${Math.round((s.rebuffer_duration_ms || 0) / 1000)}s`),
      kpiCard('Post-cancel transfer', formatPostCancel(s.post_cancel_bytes), payload.server_buffer_advice ? `Buffer: ${payload.server_buffer_advice.target_buffer_seconds}s (${payload.server_buffer_advice.reason})` : 'Adaptive buffer')
    );
    if (!payload.sessions.length) {
      rowsHost.append(el('p', 'catalog-empty', 'No playback sessions recorded for the selected filter.'));
      return;
    }
    for (const item of payload.sessions.slice(0, 15)) {
      const [causeText, pillClass] = causeLabels.get(item.root_cause) || ['Unknown', 'pill-neutral'];
      const row = el('div', 'operation-history-row');
      const copy = el('div');
      const title = item.video_title || item.session_id || 'Playback session';
      const platform = item.client_platform || 'unknown';
      copy.append(el('strong', '', `${title} (${platform})`));
      const parts = [
        item.root_cause_reason || causeText,
        `TTFF: ${typeof item.first_frame_ms === 'number' ? `${item.first_frame_ms} ms` : '—'}`,
        `Seek: ${typeof item.seek_resume_avg_ms === 'number' ? `${item.seek_resume_avg_ms} ms` : '—'}`,
        `Stalls: ${item.rebuffer_count ?? 0}`,
      ];
      if (typeof item.stalls_per_hour === 'number') parts.push(`${item.stalls_per_hour}/h`);
      if (typeof item.post_cancel_bytes === 'number') parts.push(`Cancel waste: ${formatPostCancel(item.post_cancel_bytes)}`);
      parts.push(date(item.recorded_at));
      copy.append(el('p', '', parts.join(' · ')));
      row.append(copy, el('span', `status-pill ${pillClass}`, causeText));
      rowsHost.append(row);
    }
  }
  async function loadSystemStatus() {
    const seq = ++requestSeq;
    const host = $('#systemProbeRows');
    if (!host) return;
    host.replaceChildren(el('p', 'catalog-feedback', 'Checking services…'));
    const causeFilter = ($('#systemPlaybackCauseFilter')?.value || '').trim();
    const sessionsUrl = `/admin/api/v2/playback/sessions?limit=15${causeFilter ? `&root_cause=${encodeURIComponent(causeFilter)}` : ''}`;
    try {
      const [payload, taskResult, sessionsResult] = await Promise.all([
        window.AdminV2.getJson('/admin/api/v2/diagnostics/probes').then(value => ({ value }), error => ({ error })),
        window.AdminV2.getJson('/admin/api/v2/tasks?queue=all&state=failed&limit=10&offset=0').then(value => ({ value }), error => ({ error })),
        window.AdminV2.getJson(sessionsUrl).then(value => ({ value }), error => ({ error })),
      ]);
      if (seq !== requestSeq || !$('#systemStatusView') || $('#systemStatusView').hidden) return;
      renderPlaybackSessions(sessionsResult.value, Boolean(sessionsResult.error));
      host.replaceChildren();
      if (payload.error || !Array.isArray(payload.value?.services)) {
        host.append(el('p', 'catalog-state', 'Service status is unknown. The latest check could not be completed.'));
      } else {
        for (const service of payload.value.services) {
          if (!service || !labels.has(service.service)) continue;
          const status = states.get(service.status) || 'Unknown';
          const row = el('div', 'operation-history-row');
          const copy = el('div'); copy.append(el('strong', '', labels.get(service.service)));
          const detail = [status];
          if (Number.isInteger(service.elapsed_ms) && service.elapsed_ms >= 0) detail.push(`${service.elapsed_ms} ms`);
          if (Number.isInteger(service.http_status) && service.http_status >= 100 && service.http_status <= 599) detail.push(`HTTP ${service.http_status}`);
          copy.append(el('p', '', detail.join(' · ')));
          row.append(copy, el('span', `status-pill ${status === 'Healthy' ? 'pill-success' : status === 'Unavailable' ? 'pill-warning' : 'pill-neutral'}`, status));
          host.append(row);
        }
        if (!host.children.length) host.append(el('p', 'catalog-empty', 'Service status is unknown. No probe results were returned.'));
      }
      const checkedAt = payload.value?.checked_at;
      $('#systemStatusChecked').textContent = `Last checked: ${date(checkedAt)}${Number.isInteger(payload.value?.cache_age_seconds) && payload.value.cache_age_seconds > 0 ? ` · cached ${payload.value.cache_age_seconds}s` : ''}.`;
      const failures = $('#systemRecentFailures'); failures.replaceChildren();
      if (taskResult.error || !Array.isArray(taskResult.value?.tasks)) {
        failures.append(el('p', 'catalog-state', 'Recent task failures are unavailable.'));
      } else {
        const rows = taskResult.value.tasks.slice(0, 10);
        if (!rows.length) failures.append(el('p', 'catalog-empty', 'No unresolved task failures.'));
        for (const task of rows) {
          const row = el('div', 'operation-history-row');
          const copy = el('div');
          const action = String(task.action || 'task');
          const title = task.display_name || task.title || actions.get(action) || action.replaceAll('_', ' ').replace(/^./, char => char.toUpperCase());
          const error = task.error || task.error_message || failureMessages.get(task.error_code) || task.error_code || 'Failure details unavailable';
          copy.append(el('strong', '', title));
          copy.append(el('p', '', `${error} · ${date(task.updated_at || task.created_at)}`));
          const link = el('a', 'button button-quiet', 'View task');
          link.href = `/admin/v2/?job_id=${encodeURIComponent(task.id)}&job_queue=${encodeURIComponent(task.queue || 'jobs')}#maintenance`;
          row.append(copy, link); failures.append(row);
        }
      }
    } catch {
      if (seq === requestSeq) host.replaceChildren(el('p', 'catalog-state', 'Service status is unknown. The latest check could not be completed.'));
    }
  }
  const statusActive = () => {
    const route = window.AdminV2.currentRoute();
    return route.route === 'maintenance' && route.maintenanceTab === 'status';
  };
  document.addEventListener('adminv2:navigate', () => {
    const causeSelect = $('#systemPlaybackCauseFilter');
  if (causeSelect) {
    causeSelect.addEventListener('change', () => {
      if (statusActive()) void loadSystemStatus();
    });
  }
  if (statusActive()) void loadSystemStatus();
    else requestSeq += 1;
  });
  const causeSelect = $('#systemPlaybackCauseFilter');
  if (causeSelect) {
    causeSelect.addEventListener('change', () => {
      if (statusActive()) void loadSystemStatus();
    });
  }
  if (statusActive()) void loadSystemStatus();
})();
