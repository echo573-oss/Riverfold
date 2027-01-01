/* ── 首页主世界书：多版本保存与切换交互组件 ── */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === 'object' && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.WorldbookVersionsPanel = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function (global) {
  'use strict';

  function escapeHtml(text) {
    return String(text == null ? '' : text)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function formatVersionTime(ts) {
    if (!ts) return '';
    try {
      const date = new Date(Number(ts) * 1000);
      if (Number.isNaN(date.getTime())) return '';
      const month = String(date.getMonth() + 1).padStart(2, '0');
      const day = String(date.getDate()).padStart(2, '0');
      const hour = String(date.getHours()).padStart(2, '0');
      const minute = String(date.getMinutes()).padStart(2, '0');
      return `${month}-${day} ${hour}:${minute}`;
    } catch {
      return '';
    }
  }

  function snapshotSignature(snapshot) {
    if (!snapshot || typeof snapshot !== 'object') return '';
    const keys = [
      'ai_name',
      'user_name',
      'ai_persona',
      'user_persona',
      'system_prompt',
      'system_prompt_enabled',
      'creative_rules',
      'ai_persona_sections',
      'user_persona_sections',
    ];
    const normalized = {};
    for (const key of keys) {
      const val = snapshot[key];
      if (val && typeof val === 'object' && !Array.isArray(val)) {
        const sorted = {};
        Object.keys(val).sort().forEach(subKey => {
          sorted[subKey] = String(val[subKey] == null ? '' : val[subKey]).trim();
        });
        normalized[key] = sorted;
      } else if (typeof val === 'boolean') {
        normalized[key] = val;
      } else {
        normalized[key] = String(val == null ? '' : val).trim();
      }
    }
    return JSON.stringify(normalized);
  }

  function mount(options) {
    const {
      rootEl,
      modalEl,
      request,
      notify = () => {},
      confirmDialog,
      promptDialog,
      getFormSnapshot,
      applyWorldbook,
      hasUnsavedChanges,
      markSaved,
    } = options || {};

    const apiReq = request || (global && global.api);
    const askConfirm = confirmDialog || (global && global.aionConfirm);
    const askPrompt = promptDialog || (global && global.aionPrompt);

    let state = {
      active_version_id: null,
      active_diverged: false,
      versions: [],
    };
    let busy = false;
    let dialogEl = null;

    function activeVersion() {
      return (state.versions || []).find(v => v.id === state.active_version_id) || null;
    }

    function setBusy(nextBusy) {
      busy = !!nextBusy;
      const select = rootEl?.querySelector('#wbVersionSelect');
      if (select) select.disabled = busy;
      rootEl?.querySelectorAll('.wb-version-btn').forEach(btn => {
        btn.disabled = busy;
      });
    }

    function updateStateBadge() {
      const badge = rootEl?.querySelector('#wbVersionStateBadge');
      if (!badge) return;
      const dirty = typeof hasUnsavedChanges === 'function' ? !!hasUnsavedChanges() : false;
      if (dirty) {
        badge.textContent = '未保存';
        badge.hidden = false;
      } else if (state.active_diverged) {
        badge.textContent = '已调整';
        badge.hidden = false;
      } else {
        badge.textContent = '';
        badge.hidden = true;
      }
    }

    function renderBar() {
      if (!rootEl) return;
      const versions = Array.isArray(state.versions) ? state.versions : [];
      const activeId = state.active_version_id || '';
      const optionsHtml = versions.length
        ? versions.map(v => {
            const label = v.id === activeId && state.active_diverged
              ? `${v.name}（已调整）`
              : v.name;
            return `<option value="${escapeHtml(v.id)}"${v.id === activeId ? ' selected' : ''}>${escapeHtml(label)}</option>`;
          }).join('')
        : '<option value="">默认版本</option>';

      rootEl.innerHTML = `
        <div class="wb-version-bar" aria-label="世界书版本切换">
          <div class="wb-version-select-wrap">
            <select class="wb-version-select" id="wbVersionSelect" aria-label="选择世界书版本"${busy ? ' disabled' : ''}>
              ${optionsHtml}
            </select>
            <span class="wb-version-caret" aria-hidden="true">▾</span>
          </div>
          <span class="wb-version-state" id="wbVersionStateBadge" hidden></span>
          <button class="wb-version-btn is-accent" type="button" id="wbVersionSaveAsBtn"${busy ? ' disabled' : ''}>另存为</button>
          <button class="wb-version-btn" type="button" id="wbVersionManageBtn"${busy ? ' disabled' : ''}>管理</button>
        </div>
      `;

      const select = rootEl.querySelector('#wbVersionSelect');
      const saveAsBtn = rootEl.querySelector('#wbVersionSaveAsBtn');
      const manageBtn = rootEl.querySelector('#wbVersionManageBtn');

      select?.addEventListener('change', async () => {
        const targetId = select.value;
        if (!targetId || targetId === state.active_version_id) return;
        const ok = await handleSwitchVersion(targetId);
        if (!ok && select) {
          select.value = state.active_version_id || '';
        }
      });

      saveAsBtn?.addEventListener('click', () => {
        handleSaveAsVersion();
      });

      manageBtn?.addEventListener('click', () => {
        openManageModal();
      });

      updateStateBadge();
    }

    function renderManageModalBody() {
      if (!dialogEl) return;
      const body = dialogEl.querySelector('.wbv-dialog-body');
      if (!body) return;
      const versions = Array.isArray(state.versions) ? state.versions : [];
      if (!versions.length) {
        body.innerHTML = '<div class="list-empty">还没有已保存的世界书版本</div>';
        return;
      }

      const hint = '<p class="wbv-dialog-hint">切换后会立即对聊天和新建测试窗口生效，不影响人格进化开关。</p>';
      const itemsHtml = versions.map(v => {
        const isActive = v.id === state.active_version_id;
        const timeText = formatVersionTime(v.updated_at || v.created_at);
        const metaParts = [
          `${v.ai_name || 'AI'} · ${v.user_name || '你'}`,
          v.system_prompt_enabled === false ? '创作规则关闭' : '创作规则开启',
          timeText ? `更新于 ${timeText}` : '',
        ].filter(Boolean);

        const activeBadge = isActive
          ? `<span class="wbv-badge${state.active_diverged ? ' is-warn' : ''}">${state.active_diverged ? '使用中 · 已调整' : '使用中'}</span>`
          : '';

        const actionsHtml = isActive
          ? `<button type="button" class="wbv-act-btn" data-wbv-action="rename" data-wbv-id="${escapeHtml(v.id)}">改名</button>`
          : `
            <button type="button" class="wbv-act-btn is-primary" data-wbv-action="activate" data-wbv-id="${escapeHtml(v.id)}">切换</button>
            <button type="button" class="wbv-act-btn" data-wbv-action="rename" data-wbv-id="${escapeHtml(v.id)}">改名</button>
            <button type="button" class="wbv-act-btn is-danger" data-wbv-action="delete" data-wbv-id="${escapeHtml(v.id)}">删除</button>
          `;

        return `
          <div class="wbv-item${isActive ? ' is-active' : ''}">
            <div class="wbv-item-main">
              <div class="wbv-item-title-row">
                <span class="wbv-item-name" title="${escapeHtml(v.name)}">${escapeHtml(v.name)}</span>
                ${activeBadge}
              </div>
              <div class="wbv-item-meta">${escapeHtml(metaParts.join(' · '))}</div>
            </div>
            <div class="wbv-item-actions">${actionsHtml}</div>
          </div>
        `;
      }).join('');

      body.innerHTML = hint + itemsHtml;

      body.querySelectorAll('[data-wbv-action]').forEach(btn => {
        btn.addEventListener('click', async () => {
          const action = btn.getAttribute('data-wbv-action');
          const versionId = btn.getAttribute('data-wbv-id');
          if (!versionId) return;
          if (action === 'activate') {
            const switched = await handleSwitchVersion(versionId);
            if (switched) closeModal();
          } else if (action === 'rename') {
            await handleRenameVersion(versionId);
          } else if (action === 'delete') {
            await handleDeleteVersion(versionId);
          }
        });
      });
    }

    function openManageModal() {
      if (!modalEl) return;
      closeModal();
      const doc = modalEl.ownerDocument || document;
      dialogEl = doc.createElement('dialog');
      dialogEl.className = 'wbv-dialog';
      dialogEl.innerHTML = `
        <div class="wbv-dialog-head">
          <h3 class="wbv-dialog-title">管理世界书版本</h3>
          <button type="button" class="wbv-dialog-close" aria-label="关闭">×</button>
        </div>
        <div class="wbv-dialog-body"></div>
        <div class="wbv-dialog-foot">
          <button type="button" class="wbv-foot-btn is-primary" data-wbv-save-as>另存为新版本</button>
          <button type="button" class="wbv-foot-btn" data-wbv-close>关闭</button>
        </div>
      `;

      dialogEl.querySelector('.wbv-dialog-close')?.addEventListener('click', closeModal);
      dialogEl.querySelector('[data-wbv-close]')?.addEventListener('click', closeModal);
      dialogEl.querySelector('[data-wbv-save-as]')?.addEventListener('click', async () => {
        closeModal();
        await handleSaveAsVersion();
      });
      dialogEl.addEventListener('cancel', event => {
        event.preventDefault();
        closeModal();
      });
      dialogEl.addEventListener('click', event => {
        if (event.target === dialogEl) closeModal();
      });

      modalEl.innerHTML = '';
      modalEl.append(dialogEl);
      renderManageModalBody();
      if (typeof dialogEl.showModal === 'function') dialogEl.showModal();
      else dialogEl.setAttribute('open', '');
    }

    function closeModal() {
      if (!dialogEl) return;
      if (dialogEl.open && typeof dialogEl.close === 'function') dialogEl.close();
      dialogEl.remove();
      dialogEl = null;
    }

    function applyState(nextState) {
      if (!nextState || typeof nextState !== 'object') return;
      state = {
        active_version_id: nextState.active_version_id || null,
        active_diverged: !!nextState.active_diverged,
        versions: Array.isArray(nextState.versions) ? nextState.versions : [],
      };
      renderBar();
      if (dialogEl) renderManageModalBody();
    }

    async function load() {
      const res = await apiReq('GET', '/api/worldbook/versions');
      applyState(res);
      return state;
    }

    async function handleSaveAsVersion() {
      if (busy) return false;
      const nameInput = await askPrompt(
        '将当前页面里的全部内容保存为一个新版本，并立即设为使用中（原有版本保持不变）。',
        '',
        {
          title: '另存为新版本',
          placeholder: '例如：日常版、精简版、测试版',
          confirmText: '保存并启用',
        }
      );
      if (nameInput === null) return false;
      const cleanName = String(nameInput || '').trim();
      if (!cleanName) {
        notify('请输入版本名称');
        return false;
      }

      setBusy(true);
      try {
        const snapshot = typeof getFormSnapshot === 'function' ? getFormSnapshot() : undefined;
        const res = await apiReq('POST', '/api/worldbook/versions', {
          name: cleanName,
          snapshot,
          activate: true,
        });
        if (res?.worldbook && typeof applyWorldbook === 'function') {
          applyWorldbook(res.worldbook);
        }
        if (typeof markSaved === 'function') markSaved();
        if (res?.state) applyState(res.state);
        notify(`已另存为「${cleanName}」并启用`);
        return true;
      } catch (err) {
        notify(err?.message || '保存新版本失败');
        return false;
      } finally {
        setBusy(false);
      }
    }

    async function handleSwitchVersion(targetId) {
      if (busy || !targetId || targetId === state.active_version_id) return false;
      const target = (state.versions || []).find(v => v.id === targetId);
      const targetName = target?.name || '所选版本';

      const dirty = typeof hasUnsavedChanges === 'function' ? !!hasUnsavedChanges() : false;
      if (dirty) {
        const confirmed = await askConfirm(
          `当前页面有未保存的编辑，切换到「${targetName}」会放弃这些未保存修改。确定继续吗？`,
          {
            title: '切换世界书版本',
            confirmText: '放弃修改并切换',
            cancelText: '先留在这里',
            danger: true,
          }
        );
        if (!confirmed) return false;
      }

      setBusy(true);
      try {
        const res = await apiReq('POST', `/api/worldbook/versions/${encodeURIComponent(targetId)}/activate`, {
          auto_backup: true,
        });
        if (res?.worldbook && typeof applyWorldbook === 'function') {
          applyWorldbook(res.worldbook);
        }
        if (typeof markSaved === 'function') markSaved();
        if (res?.state) applyState(res.state);
        if (res?.backup_version?.name) {
          notify(`已切换到「${targetName}」（原内容已自动备份为「${res.backup_version.name}」）`);
        } else {
          notify(`已切换到「${targetName}」`);
        }
        return true;
      } catch (err) {
        notify(err?.message || '切换版本失败');
        return false;
      } finally {
        setBusy(false);
      }
    }

    async function handleRenameVersion(versionId) {
      if (busy) return false;
      const target = (state.versions || []).find(v => v.id === versionId);
      if (!target) return false;

      const wasOpen = !!dialogEl;
      if (wasOpen) closeModal();

      const nextName = await askPrompt('请输入新的版本名称：', target.name || '', {
        title: '重命名版本',
        placeholder: '输入新名称',
        confirmText: '确定',
      });
      if (nextName === null) {
        if (wasOpen) openManageModal();
        return false;
      }
      const cleanName = String(nextName || '').trim();
      if (!cleanName) {
        notify('版本名称不能为空');
        if (wasOpen) openManageModal();
        return false;
      }

      setBusy(true);
      try {
        const res = await apiReq('PATCH', `/api/worldbook/versions/${encodeURIComponent(versionId)}`, {
          name: cleanName,
        });
        if (res?.state) applyState(res.state);
        notify(`已重命名为「${cleanName}」`);
        if (wasOpen) openManageModal();
        return true;
      } catch (err) {
        notify(err?.message || '重命名失败');
        if (wasOpen) openManageModal();
        return false;
      } finally {
        setBusy(false);
      }
    }

    async function handleDeleteVersion(versionId) {
      if (busy) return false;
      const target = (state.versions || []).find(v => v.id === versionId);
      if (!target) return false;

      const wasOpen = !!dialogEl;
      if (wasOpen) closeModal();

      const confirmed = await askConfirm(`确定删除版本「${target.name}」吗？删除后无法恢复。`, {
        title: '删除世界书版本',
        confirmText: '删除',
        danger: true,
      });
      if (!confirmed) {
        if (wasOpen) openManageModal();
        return false;
      }

      setBusy(true);
      try {
        const res = await apiReq('DELETE', `/api/worldbook/versions/${encodeURIComponent(versionId)}`);
        if (res?.state) applyState(res.state);
        notify(`已删除版本「${target.name}」`);
        if (wasOpen) openManageModal();
        return true;
      } catch (err) {
        notify(err?.message || '删除版本失败');
        if (wasOpen) openManageModal();
        return false;
      } finally {
        setBusy(false);
      }
    }

    return {
      load,
      applyState,
      updateStateBadge,
      closeModal,
      openManageModal,
      getActiveVersionName: () => activeVersion()?.name || '',
    };
  }

  return {
    mount,
    snapshotSignature,
    formatVersionTime,
  };
});
