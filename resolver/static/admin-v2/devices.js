(() => {
  'use strict';
  /**
   * Devices: pairing requests waiting for a decision and the sessions already
   * handed out. The panel exists because a television shows a code and nothing
   * else can approve it, and because a lost phone must be cut off without
   * waiting for a token to expire.
   */
  const $ = selector => document.querySelector(selector);
  const pendingEndpoint = '/admin/api/v2/pairing/pending';
  const sessionsEndpoint = '/admin/api/v2/pairing/sessions';
  let requestSeq = 0;

  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = String(text);
    return node;
  };

  const count = value => Number.isFinite(value) ? value.toLocaleString('en-US') : '—';

  const when = value => {
    if (!value) return '—';
    const parsed = new Date(value);
    if (Number.isNaN(parsed.getTime())) return String(value);
    return parsed.toLocaleString();
  };

  const cell = (value, label) => {
    const node = el('td', undefined, value);
    if (label) node.setAttribute('data-label', label);
    return node;
  };

  const action = (label, handler) => {
    const node = el('td');
    const button = el('button', 'button button-quiet', label);
    button.type = 'button';
    button.addEventListener('click', handler);
    node.append(button);
    return node;
  };

  function renderPending(rows) {
    const body = $('#devicesPendingRows');
    if (!body) return;
    if (!rows.length) {
      body.replaceChildren(el('tr', '', 'No device is waiting for approval.'));
      return;
    }
    body.replaceChildren(...rows.map(item => {
      const row = el('tr');
      row.append(
        cell(item.pairing_code, 'Code'),
        cell(item.device_name || 'Unknown device', 'Device'),
        cell(item.client_ip || '—', 'Address'),
        cell(when(item.expires_at), 'Expires'),
        action('Approve', () => approve(item.pairing_code)),
      );
      return row;
    }));
  }

  function renderSessions(rows) {
    const body = $('#devicesSessionRows');
    if (!body) return;
    if (!rows.length) {
      body.replaceChildren(el('tr', '', 'No device is paired yet.'));
      return;
    }
    body.replaceChildren(...rows.map(item => {
      const row = el('tr');
      const revoked = Boolean(item.revoked_at);
      row.append(
        cell(item.device_name || 'Unknown device', 'Device'),
        cell(when(item.created_at), 'Paired'),
        cell(when(item.refresh_expires_at), 'Refresh expires'),
        cell(revoked ? 'Revoked' : 'Active', 'State'),
        revoked ? cell('—') : action('Revoke', () => revoke(item.id)),
      );
      return row;
    }));
  }

  function setFeedback(message, kind) {
    const feedback = $('#devicesFeedback');
    if (feedback) window.AdminV2.setFeedback(feedback, message, kind);
  }

  async function approve(code) {
    setFeedback(`Approving ${code}…`);
    try {
      await window.AdminV2.postJson('/admin/api/v2/pairing/approve', { pairing_code: code });
      await load();
      setFeedback(`Approved ${code}. The device can now finish pairing.`);
    } catch (error) {
      setFeedback(error.message || 'Could not approve the pairing code.', 'error');
    }
  }

  async function revoke(sessionId) {
    setFeedback('Revoking the device…');
    try {
      await window.AdminV2.postJson(`${sessionsEndpoint}/${encodeURIComponent(sessionId)}/revoke`, {});
      await load();
      setFeedback('Device revoked.');
    } catch (error) {
      setFeedback(error.message || 'Could not revoke the device.', 'error');
    }
  }

  async function load() {
    const seq = ++requestSeq;
    try {
      const [pending, sessions] = await Promise.all([
        window.AdminV2.getJson(pendingEndpoint),
        window.AdminV2.getJson(sessionsEndpoint),
      ]);
      if (seq !== requestSeq) return;
      renderPending(pending.pending || []);
      renderSessions(sessions.sessions || []);
      setFeedback(
        `${count((pending.pending || []).length)} waiting for approval, `
        + `${count((sessions.sessions || []).length)} paired devices.`,
      );
    } catch (error) {
      if (seq !== requestSeq) return;
      setFeedback(error.message || 'Could not load devices.', 'error');
    }
  }

  Object.assign(window.AdminV2, { loadDevices: load });
  $('#devicesRefresh')?.addEventListener('click', load);
})();
