/* 外部手机桌面小纸条（路径 3 双机配置与编辑推送） */
(() => {
  let bridgeCfg = null;
  let remoteDevices = [];

  function byId(id) {
    return document.getElementById(id);
  }

  function escapeText(value) {
    return typeof escHtml === 'function'
      ? escHtml(String(value ?? ''))
      : String(value ?? '').replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
  }

  function setStatus(msg) {
    const el = byId('extWidgetStatus');
    if (el) el.textContent = msg || '';
  }

  function renderTargets() {
    const listEl = byId('extWidgetTargets');
    const pushChecksEl = byId('extWidgetPushTargets');
    if (!listEl || !pushChecksEl || !bridgeCfg) return;
    const targets = Array.isArray(bridgeCfg.targets) ? bridgeCfg.targets : [];

    listEl.innerHTML = targets.map((t, idx) => {
      const options = remoteDevices.map(d => {
        const selected = d.device_id === t.device_id ? 'selected' : '';
        return `<option value="${escapeText(d.device_id)}" ${selected}>${escapeText(d.name)} (${escapeText(d.device_id)})</option>`;
      }).join('');
      return `
        <div class="ext-widget-target" data-idx="${idx}">
          <div class="ext-widget-row">
            <input class="form-input" type="text" data-field="label" value="${escapeText(t.label)}" placeholder="显示名称（如 知的手机 / 敏的手机）">
            <input class="form-input" type="text" data-field="channel_id" value="${escapeText(t.channel_id || 'auto')}" placeholder="auto（岚/Lumi 自动分频道）">
          </div>
          <div class="ext-widget-row">
            <input class="form-input" type="text" data-field="device_id" value="${escapeText(t.device_id || '')}" placeholder="目标 device_id（点「读取设备」可自动选）">
            ${remoteDevices.length ? `<select class="form-input" data-picker="${idx}"><option value="">从已注册设备选择…</option>${options}</select>` : ''}
          </div>
          <label class="ext-widget-check">
            <input type="checkbox" data-field="ai_auto_enabled" ${t.ai_auto_enabled ? 'checked' : ''}>
            允许小家居民主动推桌面短句到这台手机
          </label>
          <label class="ext-widget-check">
            <input type="checkbox" data-field="ai_lock_enabled" ${t.ai_lock_enabled ? 'checked' : ''}>
            允许小家居民 AI 生图并更换这台手机的锁屏（需手机端也开启锁屏渠道）
          </label>
        </div>
      `;
    }).join('');

    listEl.querySelectorAll('select[data-picker]').forEach(sel => {
      sel.addEventListener('change', () => {
        const idx = Number(sel.dataset.picker);
        if (!sel.value) return;
        const row = listEl.querySelector(`.ext-widget-target[data-idx="${idx}"]`);
        const input = row && row.querySelector('input[data-field="device_id"]');
        if (input) input.value = sel.value;
      });
    });

    pushChecksEl.innerHTML = targets.map(t => {
      const ready = Boolean((t.device_id || '').trim());
      return `
        <label class="ext-widget-check">
          <input type="checkbox" name="push_target" value="${escapeText(t.id)}" ${ready ? 'checked' : ''} ${ready ? '' : 'disabled'}>
          ${escapeText(t.label)}${ready ? '' : '（未绑定设备）'}
        </label>
      `;
    }).join('');
  }

  function collectTargetsFromForm() {
    const listEl = byId('extWidgetTargets');
    const original = Array.isArray(bridgeCfg?.targets) ? bridgeCfg.targets : [];
    return original.map((orig, idx) => {
      const row = listEl && listEl.querySelector(`.ext-widget-target[data-idx="${idx}"]`);
      if (!row) return orig;
      return {
        id: orig.id,
        label: (row.querySelector('input[data-field="label"]')?.value || orig.label).trim() || orig.label,
        device_id: (row.querySelector('input[data-field="device_id"]')?.value || '').trim(),
        channel_id: (row.querySelector('input[data-field="channel_id"]')?.value || 'auto').trim() || 'auto',
        ai_auto_enabled: Boolean(row.querySelector('input[data-field="ai_auto_enabled"]')?.checked),
        ai_lock_enabled: Boolean(row.querySelector('input[data-field="ai_lock_enabled"]')?.checked),
      };
    });
  }

  async function loadConfig() {
    try {
      const res = await fetch('/api/external-widget/config', { cache: 'no-store' });
      if (!res.ok) throw new Error('load failed');
      bridgeCfg = await res.json();
      byId('extWidgetEnabled').checked = Boolean(bridgeCfg.enabled);
      byId('extWidgetUrl').value = bridgeCfg.server_url || '';
      byId('extWidgetToken').value = '';
      byId('extWidgetToken').placeholder = bridgeCfg.has_token
        ? `已保存凭据 (${bridgeCfg.token_hint})，留空保持不变`
        : '填入外部桌面小组件服务的 Bearer Token';
      byId('extWidgetBg').value = bridgeCfg.bg_mode || 'translucent';
      renderTargets();
    } catch (err) {
      setStatus('外部桌面小纸条配置加载失败');
    }
  }

  async function saveConfig(ev) {
    ev.preventDefault();
    const payload = {
      enabled: Boolean(byId('extWidgetEnabled').checked),
      server_url: (byId('extWidgetUrl').value || '').trim(),
      bg_mode: byId('extWidgetBg').value || 'translucent',
      targets: collectTargetsFromForm(),
    };
    const rawToken = (byId('extWidgetToken').value || '').trim();
    if (rawToken) payload.token = rawToken;
    setStatus('正在保存...');
    try {
      const res = await fetch('/api/external-widget/config', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || '保存失败');
      bridgeCfg = data.config;
      byId('extWidgetToken').value = '';
      renderTargets();
      setStatus('配置已保存');
      if (typeof loadCapabilities === 'function') loadCapabilities();
    } catch (err) {
      setStatus(err.message || '保存失败');
    }
  }

  async function fetchDevices() {
    setStatus('正在读取外部小组件服务的已注册手机...');
    try {
      const res = await fetch('/api/external-widget/remote-devices', { cache: 'no-store' });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || '读取失败');
      remoteDevices = Array.isArray(data.devices) ? data.devices : [];
      renderTargets();
      setStatus(`已读取 ${remoteDevices.length} 台设备，可在下方下拉选择并点保存。`);
    } catch (err) {
      setStatus(err.message || '无法读取远程设备');
    }
  }

  async function pushEditedNote() {
    const text = (byId('extWidgetPushText')?.value || '').trim();
    const checked = Array.from(document.querySelectorAll('#extWidgetPushTargets input[name="push_target"]:checked'))
      .map(el => el.value);
    if (!text) {
      setStatus('请先写要推送的短句');
      return;
    }
    if (!checked.length) {
      setStatus('请至少勾选一台已绑定的目标手机');
      return;
    }
    setStatus('正在推送...');
    try {
      const res = await fetch('/api/external-widget/push', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          text_body: text,
          target_ids: checked,
          channel_id: byId('extWidgetPushChannel')?.value || 'widget',
          bg_mode: byId('extWidgetBg')?.value || 'translucent',
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || '推送失败');
      const summary = (data.results || []).map(r =>
        r.ok ? `${r.label}: 已送达(r${r.revision})` : `${r.label}: 失败(${r.error})`
      ).join('；');
      setStatus(summary || '推送完成');
    } catch (err) {
      setStatus(err.message || '推送失败');
    }
  }

  async function pushAiLockWallpaper() {
    const prompt = (byId('extWidgetLockPrompt')?.value || '').trim();
    const checked = Array.from(document.querySelectorAll('#extWidgetPushTargets input[name="push_target"]:checked'))
      .map(el => el.value);
    const isSelfie = Boolean(byId('extWidgetLockSelfie')?.checked);
    if (!prompt) {
      setStatus('请先写锁屏画面描述');
      return;
    }
    if (!checked.length) {
      setStatus('请至少勾选一台已绑定的目标手机');
      return;
    }
    setStatus('正在让 AI 生成竖屏锁屏图并推送（约 15–40 秒）...');
    try {
      const res = await fetch('/api/external-widget/push-lock-ai', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          prompt,
          target_ids: checked,
          is_selfie: isSelfie,
          fit_mode: 'cover',
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || '锁屏生成推送失败');
      const summary = (data.results || []).map(r =>
        r.ok ? `${r.label}锁屏: 已送达(r${r.revision})` : `${r.label}锁屏: 失败(${r.error})`
      ).join('；');
      setStatus(summary || '锁屏推送完成');
    } catch (err) {
      setStatus(err.message || '锁屏生成推送失败');
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    const form = byId('extWidgetForm');
    if (!form) return;
    form.addEventListener('submit', saveConfig);
    byId('extWidgetLoadDevices')?.addEventListener('click', fetchDevices);
    byId('extWidgetPushBtn')?.addEventListener('click', pushEditedNote);
    byId('extWidgetLockPushBtn')?.addEventListener('click', pushAiLockWallpaper);
    loadConfig();
  });
})();
