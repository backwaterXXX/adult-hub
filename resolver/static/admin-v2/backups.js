(() => {
  'use strict';
  const $ = selector => document.querySelector(selector);
  let backupListRequestId = 0;
  let rowStates = new Map();
  let rowCards = new Map();
  const el = (tag, className, value) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (value !== undefined) node.textContent = String(value);
    return node;
  };
  const when = value => value ? new Date(value).toLocaleString('en-US') : '—';
  const failureText = code => {
    const labels = {
      checksum_missing: 'Checksum is missing',
      checksum_mismatch: 'Checksum does not match',
      checksum_invalid: 'Checksum is invalid',
      archive_invalid: 'Archive cannot be read',
      gzip_invalid: 'Archive compression is corrupt',
      archive_too_large: 'Archive exceeds the verification limit',
      file_changed: 'Backup changed during verification',
      version_changed: 'Backup changed after verification',
      target_not_configured: 'Restore-test target is not configured',
      target_invalid: 'Restore-test target is invalid',
      target_unsafe: 'Restore-test target parameters are unsafe',
      target_is_primary: 'Restore-test target points at the primary database',
      target_shares_cluster: 'Restore-test target shares the primary cluster',
      target_role_unsafe: 'Restore-test role has superuser rights',
      target_role_insufficient: 'Restore-test role lacks CREATEDB',
      target_unavailable: 'Restore-test target is unavailable',
      cluster_identity_unavailable: 'Cluster identity could not be verified',
      database_name_collision: 'Disposable database name already exists',
      backup_in_progress: 'A backup is still running',
      backup_too_old: 'The newest backup is too old',
      no_backup: 'No PostgreSQL backup is available',
      restore_failed: 'Restore failed',
      validation_failed: 'Restore validation failed',
      cleanup_failed: 'Cleanup could not be confirmed',
      ownership_unverified: 'Cleanup ownership could not be confirmed',
      restore_timeout: 'Restore timed out',
      tools_unavailable: 'PostgreSQL restore tools are unavailable',
      verification_required: 'Verify this backup before testing restore',
      verification_expired: 'The last verification is older than the allowed age; verify again',
      verification_invalid: 'The recorded verification cannot be used; verify again',
    };
    return labels[code] || String(code || 'Verification failed');
  };
  const itemStateLabel = item => {
    if (item.restore_passed) return 'restore passed';
    if (item.state === 'restore_failed') return 'restore failed';
    if (item.state === 'verification_failed') return 'verification failed';
    if (item.state === 'verification_expired') return 'verification expired';
    if (item.state === 'verification_stale') return 'verification stale';
    if (item.state === 'checksum_missing') return 'checksum not recorded';
    if (item.state === 'verified') return 'verified';
    return 'checksum recorded, not verified';
  };
  const verificationValidForItem = (item, state) => {
    const verification = state.verification || item.verification;
    if (!verification || verification.current === false) return false;
    if (!item.version_token || verification.version_token !== item.version_token) return false;
    return verification.verified_ok === true
      && verification.checksum_status === 'valid'
      && verification.archive_status === 'valid';
  };
  const historyText = entry => {
    if (entry.kind === 'verification') {
      const outcome = entry.verified_ok ? 'passed' : `failed (${failureText(entry.failure_code || entry.checksum_status)})`;
      return `Verification ${outcome} · ${entry.filename || 'backup'} · ${when(entry.verified_at)}`;
    }
    const outcome = entry.outcome === 'passed' && !entry.cleanup_failed
      ? 'passed' : `failed (${failureText(entry.failure_code || 'restore_failed')})`;
    const duration = Number.isFinite(Number(entry.duration_ms)) ? ` · ${entry.duration_ms} ms` : '';
    return `Restore test ${outcome}${duration} · ${entry.filename || 'backup'} · ${when(entry.finished_at)}`;
  };

  function buildCard(item) {
    const state = rowStates.get(item.name) || {};
    const card = el('div', 'operation-history-row');
    const copy = el('div');
    copy.append(el('strong', '', item.name));
    if (item.latest) copy.append(el('span', 'status-pill pill-neutral', 'Latest snapshot'));
    copy.append(el('p', '', `${item.backup_type.replaceAll('_', ' ')} · ${(item.size_bytes / (1024 * 1024)).toFixed(1)} MB`));
    copy.append(el('p', '', `Created ${when(item.modified_at * 1000)} · state: ${itemStateLabel(item)}`));
    copy.append(el('small', '', `${item.scope} · checksum ${item.checksum_status}`));
    if (item.checksum_valid) copy.append(el('small', '', ' · checksum valid'));
    if (item.archive_listable) copy.append(el('small', '', ' · archive table of contents readable'));
    const verification = state.verification || item.verification;
    if (verification) {
      const status = verification.verified_ok
        ? `Checksum valid · archive listable · verified ${when(verification.verified_at)}`
        : `Verification failed (${failureText(verification.failure_code || 'verification_failed')}) · ${when(verification.verified_at)}`;
      copy.append(el('p', '', status));
      if (verification.checksum) copy.append(el('small', '', `SHA-256: ${verification.checksum}`));
    } else if (item.previous_verification) {
      copy.append(el('p', '', `Previous verification applies to an older file version (${when(item.previous_verification.verified_at)}); verify this copy again.`));
    } else {
      copy.append(el('p', '', 'Not verified yet.'));
    }
    const restore = state.restore_test || item.last_restore_test;
    if (restore) {
      const outcome = restore.outcome === 'passed' && !restore.cleanup_failed
        ? `passed${Number.isFinite(Number(restore.schema_version)) ? ` · schema ${restore.schema_version}` : ''}`
        : `failed (${failureText(restore.failure_code || 'restore_failed')}${restore.cleanup_failed ? '; cleanup failed' : ''})`;
      const duration = Number.isFinite(Number(restore.duration_ms)) ? ` · ${restore.duration_ms} ms` : '';
      copy.append(el('p', '', `Restore test ${outcome}${duration} · ${when(restore.finished_at)}`));
      if (Number.isFinite(Number(restore.catalog_rows))) copy.append(el('small', '', `Validated catalog rows: ${restore.catalog_rows}`));
    } else if (item.previous_restore_test) {
      copy.append(el('p', '', `Previous restore test applies to an older file version (${when(item.previous_restore_test.finished_at)}); it does not verify this copy.`));
    } else {
      copy.append(el('p', '', 'No full restore test for this file version.'));
    }
    if (state.verificationError) copy.append(el('p', 'catalog-state', state.verificationError));
    if (state.queueError) copy.append(el('p', 'catalog-state', state.queueError));

    const verify = el('button', 'button button-quiet', state.verifying ? 'Verifying…' : 'Verify');
    verify.type = 'button';
    verify.disabled = Boolean(state.verifying);
    verify.addEventListener('click', () => verifyBackup(item.name));
    card.appendChild(copy);
    card.appendChild(verify);

    if (item.backup_type === 'postgres_custom_dump') {
      const restoreButton = el('button', 'button button-quiet', state.queueing ? 'Queueing…' : 'Test restore');
      restoreButton.type = 'button';
      const restoreAvailable = item.restore_test_available === true && state.restoreTestAvailable === true;
      const canRestore = verificationValidForItem(item, state) && restoreAvailable && !state.queueing && !state.verifying;
      restoreButton.disabled = !canRestore;
      let reason = '';
      if (!restoreAvailable) reason = 'Restore test unavailable: configure a dedicated, safe restore-test database.';
      else if (!verificationValidForItem(item, state)) reason = 'Restore test unavailable: verify this exact backup successfully first.';
      if (!canRestore) copy.appendChild(el('small', 'restore-test-reason', reason));
      restoreButton.title = canRestore
        ? 'Restore into a temporary disposable database on the dedicated target and remove it after validation.'
        : (reason || 'Restore test is temporarily unavailable.');
      restoreButton.addEventListener('click', () => queueRestore(item.name));
      card.appendChild(restoreButton);
    }
    return card;
  }

  function renderCard(card, name) {
    const item = rowStates.get(name)?.item;
    if (!item) return;
    const fresh = buildCard({ ...item, latest: rowStates.get(name)?.latest === true });
    card.replaceChildren(...fresh.children);
  }

  function renderHistory(history) {
    const host = $('#backupHistory');
    if (!host) return;
    host.replaceChildren();
    const verifications = Array.isArray(history?.verifications) ? history.verifications : [];
    const restoreTests = Array.isArray(history?.restore_tests) ? history.restore_tests : [];
    const issues = Array.isArray(history?.issues) ? history.issues : [];
    if (!verifications.length && !restoreTests.length && !issues.length) {
      host.appendChild(el('p', 'catalog-state', 'No backup verification or restore-test history yet.'));
      return;
    }
    if (issues.length) {
      const heading = el('h4', '', 'Grouped backup problems');
      host.appendChild(heading);
      issues.forEach(issue => {
        const resolved = issue.status === 'resolved';
        const detail = `${issue.status === 'resolved' ? 'Resolved' : 'Open'} · ${issue.kind === 'verification' ? 'Verification' : 'Restore test'} · ${failureText(issue.failure_code)} · ${issue.filename || 'backup'} · occurrences ${issue.occurrences}${resolved && issue.resolved_at ? ` · resolved ${when(issue.resolved_at)}` : ''}`;
        host.appendChild(el('p', resolved ? 'catalog-state' : '', detail));
      });
    }
    if (restoreTests.length) {
      host.appendChild(el('h4', '', 'Recent restore tests'));
      restoreTests.forEach(entry => host.appendChild(el('p', '', historyText(entry))));
    }
    if (verifications.length) {
      host.appendChild(el('h4', '', 'Recent verifications'));
      verifications.forEach(entry => host.appendChild(el('p', '', historyText(entry))));
    }
  }

  async function verifyBackup(name) {
    const state = rowStates.get(name);
    const card = rowCards.get(name);
    if (!state || !card || state.verifying) return;
    const viewId = backupListRequestId;
    const seq = (state.verifySeq || 0) + 1;
    state.verifySeq = seq;
    state.verifying = true;
    state.verificationError = '';
    renderCard(card, name);
    try {
      const checked = await window.AdminV2.getJson(`/admin/api/v2/backups/verify?filename=${encodeURIComponent(name)}`);
      if (viewId !== backupListRequestId || rowStates.get(name) !== state || state.verifySeq !== seq) return;
      state.verifying = false;
      if (checked.version_token && state.item.version_token && checked.version_token !== state.item.version_token) {
        state.verificationError = 'The backup changed while verification was running; load the list again.';
        state.verification = null;
      } else {
        state.verification = { ...checked, current: true };
        state.item.version_token = checked.version_token || state.item.version_token;
        state.item.verification = state.verification;
        state.item.verification_current = true;
        state.item.verification_valid = checked.verified_ok === true;
        state.item.checksum_valid = checked.checksum_status === 'valid';
        state.item.archive_listable = checked.archive_status === 'valid';
        state.item.state = checked.verified_ok
          ? (state.item.restore_passed ? 'restore_passed' : 'verified')
          : 'verification_failed';
      }
      state.item = { ...state.item };
      renderCard(card, name);
    } catch (error) {
      if (viewId !== backupListRequestId || state.verifySeq !== seq) return;
      state.verifying = false;
      state.verificationError = `Verification failed. ${error.message}`;
      renderCard(card, name);
    }
  }

  async function queueRestore(name) {
    const state = rowStates.get(name);
    if (!state || state.queueing) return;
    const card = rowCards.get(name);
    if (!card || !verificationValidForItem(state.item, state)
        || state.item.restore_test_available !== true || state.restoreTestAvailable !== true) return;
    if (!window.confirm(`Test restoring ${name} into a temporary disposable database? The configured source database will not be changed; a temporary database will be created and removed after validation.`)) return;
    const viewId = backupListRequestId;
    state.queueing = true;
    state.queueError = '';
    renderCard(card, name);
    const feedback = $('#backupFeedback');
    try {
      const queued = await window.AdminV2.postJson('/admin/api/v2/backups/restore-test', { filename: name });
      if (viewId !== backupListRequestId || rowStates.get(name) !== state) return;
      state.queueing = false;
      state.queuedJobId = queued.job_id;
      if (feedback) feedback.textContent = `Restore test queued (${queued.job_id}). It uses a temporary database and does not change the source database.`;
      renderCard(card, name);
    } catch (error) {
      if (viewId !== backupListRequestId || rowStates.get(name) !== state) return;
      state.queueing = false;
      state.queueError = `Could not queue restore test. ${error.message}`;
      if (feedback) feedback.textContent = state.queueError;
      renderCard(card, name);
    }
  }

  async function loadBackups() {
    const requestId = ++backupListRequestId;
    const feedback = $('#backupFeedback'); feedback.textContent = 'Loading backup inventory…';
    try {
      const result = await window.AdminV2.getJson('/admin/api/v2/backups');
      if (requestId !== backupListRequestId) return;
      const host = $('#backupRows'); host.replaceChildren();
      rowStates = new Map();
      rowCards = new Map();
      if (result.inventory_available === false) {
        host.append(el('p', 'catalog-state', 'Backup inventory is unavailable. Check the configured backup directory and its permissions.'));
        feedback.textContent = 'Could not read the configured backup inventory. No backup freshness conclusion is available.';
        renderHistory(result.history);
        return;
      }
      const restoreTestAvailable = result.restore_test_available === true;
      if (!result.items.length) host.append(el('p', 'catalog-empty', 'No database backups were found.'));
      result.items.forEach((item, index) => {
        const state = {
          item: { ...item, latest: index === 0 && result.latest && result.latest.name === item.name,
            restore_test_available: restoreTestAvailable },
          latest: index === 0 && result.latest && result.latest.name === item.name,
          verification: item.verification || null,
          restore_test: item.last_restore_test || null,
          restoreTestAvailable,
          verifySeq: 0,
          verifying: false,
          queueing: false,
        };
        rowStates.set(item.name, state);
        const card = buildCard(state.item);
        rowCards.set(item.name, card);
        host.append(card);
      });
      renderHistory(result.history);
      const count = Number.isSafeInteger(result.count) && result.count >= 0 ? result.count : result.items.length;
      const total = Number.isSafeInteger(result.total_bytes) && result.total_bytes >= 0
        ? ` · ${(result.total_bytes / (1024 * 1024)).toFixed(1)} MB total` : '';
      const capped = count > result.items.length ? ` · showing the newest ${result.items.length}` : '';
      feedback.textContent = `${count} backup${count === 1 ? '' : 's'} found${total}${capped}. Verification reads the archive without restoring it.${result.items.some(item => item.backup_type === 'postgres_custom_dump') && !restoreTestAvailable ? ' Restore tests are disabled until a dedicated, safe disposable database is configured.' : ''}`;
      if (result.restore_schedule && result.restore_schedule.enabled === true) {
        feedback.textContent += ` Weekly restore test enabled (${result.restore_schedule.cron_expression || 'cron'}).`;
      } else if (result.restore_schedule) {
        feedback.textContent += ' Weekly restore test is disabled.';
      }
    } catch (error) {
      if (requestId === backupListRequestId) feedback.textContent = `Could not load backup inventory. ${error.message}`;
    }
  }

  async function createBackup() {
    const button = $('#backupCreate');
    if (!window.confirm('Create a database backup now? This saves a PostgreSQL database snapshot to the configured backup directory. It does not include media files, artwork, or application settings.')) return;
    button.disabled = true;
    const feedback = $('#backupFeedback');
    feedback.textContent = 'Queueing database backup…';
    try {
      const queued = await window.AdminV2.postJson('/admin/api/v2/backups/create', {});
      feedback.textContent = `Database backup queued (${queued.job_id}). Check Jobs for completion; Backups reloads when you reopen the tab.`;
    } catch (error) {
      feedback.textContent = `Could not queue database backup. ${error.message}`;
    } finally { button.disabled = false; }
  }

  $('#backupCreate')?.addEventListener('click', createBackup);
  const backupsActive = () => {
    const route = window.AdminV2.currentRoute();
    return route.route === 'maintenance' && route.maintenanceTab === 'backups';
  };
  document.addEventListener('adminv2:navigate', () => { if (backupsActive()) loadBackups(); });
  if (backupsActive()) loadBackups();
})();
