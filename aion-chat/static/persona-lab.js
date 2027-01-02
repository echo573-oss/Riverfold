/* 通用人格测试窗口共享前端组件（岚私聊与 Lumi 私聊复用同一套实现） */
(function (root) {
  'use strict';

  const API_BASE = '/api/persona-lab';
  const PAGE_SIZE = 200;

  function escapeHtml(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function formatUnknownMetric(value, suffix) {
    if (value === null || value === undefined || Number.isNaN(Number(value))) {
      return '未知';
    }
    return suffix ? `${value}${suffix}` : String(value);
  }

  function formatSourceLabel(source, displayName, role) {
    if (source === 'branch_snapshot') {
      return role === 'assistant' ? (displayName || '测试角色') : '你';
    }
    if (source === 'auto_agent') return '代聊 Agent';
    if (source === 'human') return '你';
    if (source === 'candidate_model') return displayName || '测试角色';
    return source || '';
  }

  function formatBranchTime(ts) {
    const num = Number(ts);
    if (!Number.isFinite(num) || num <= 0) return '';
    const d = new Date(num * 1000);
    const pad = (n) => String(n).padStart(2, '0');
    const nowYear = new Date().getFullYear();
    const prefix = d.getFullYear() === nowYear ? '' : `${d.getFullYear()}-`;
    return `${prefix}${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function formatStatusLabel(status) {
    const map = {
      idle: '空闲',
      running: '自动试聊中',
      paused: '已暂停',
      stopped: '已停止',
      completed: '已完成',
      error: '异常',
    };
    return map[status] || status || '空闲';
  }

  function notify(msg) {
    if (typeof root.showToast === 'function') {
      root.showToast(msg);
    }
  }

  async function askConfirm(message, opts) {
    if (typeof root.aionConfirm === 'function') {
      return !!(await root.aionConfirm(message, opts || {}));
    }
    return false;
  }

  async function askPrompt(message, defaultValue, opts) {
    if (typeof root.aionPrompt === 'function') {
      return await root.aionPrompt(message, defaultValue || '', opts || {});
    }
    return null;
  }

  async function apiJson(path, options) {
    const resp = await fetch(`${API_BASE}${path}`, {
      headers: { 'Content-Type': 'application/json', ...(options && options.headers) },
      ...options,
    });
    const text = await resp.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch (_) {
      data = { detail: text };
    }
    if (!resp.ok) {
      throw new Error(data.detail || data.error || `请求失败 (${resp.status})`);
    }
    return data;
  }

  function parseSseBlock(rawBlock) {
    const lines = String(rawBlock || '').split(/\r?\n/);
    const dataLines = [];
    for (const line of lines) {
      if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trimStart());
      }
    }
    if (!dataLines.length) return null;
    try {
      return JSON.parse(dataLines.join('\n'));
    } catch (_) {
      return null;
    }
  }

  function createController(options) {
    const personaId = String(options.personaId || '').trim().toLowerCase();
    const sidebarPane = document.getElementById(options.sidebarPaneId);
    const chatArea = document.querySelector(options.chatAreaSelector || '.chat-area');
    if (!personaId || !sidebarPane || !chatArea) {
      return null;
    }

    const state = {
      personaId,
      displayName: '',
      formalConfig: {},
      models: [],
      windows: [],
      activeWindowId: null,
      activeWindow: null,
      messages: [],
      messageOffset: 0,
      isGenerating: false,
      menuOpen: false,
      autoPollTimer: null,
      streamAbort: null,
      modalMode: null,
    };

    chatArea.classList.add('plab-host');

    // ── 侧边栏折叠区 DOM ──
    sidebarPane.innerHTML = `
      <button type="button" class="plab-pane-header" data-plab-toggle aria-expanded="false">
        <span class="plab-pane-title-wrap">
          <span class="plab-pane-chevron" aria-hidden="true">▸</span>
          <span>测试窗口</span>
        </span>
        <span class="plab-pane-badge" data-plab-count>0</span>
      </button>
      <div class="plab-pane-body" data-plab-body>
        <button type="button" class="plab-new-btn" data-plab-new>+ 新建测试窗口</button>
        <div class="plab-window-list" data-plab-list></div>
      </div>
    `;

    const toggleBtn = sidebarPane.querySelector('[data-plab-toggle]');
    const countBadge = sidebarPane.querySelector('[data-plab-count]');
    const newBtn = sidebarPane.querySelector('[data-plab-new]');
    const listEl = sidebarPane.querySelector('[data-plab-list]');

    // ── 主区域测试聊天舞台 DOM ──
    const stageEl = document.createElement('section');
    stageEl.className = 'plab-stage';
    stageEl.setAttribute('aria-label', '测试窗口聊天区');
    stageEl.innerHTML = `
      <header class="plab-header">
        <button type="button" class="plab-icon-btn" data-plab-menu-sidebar title="切换侧边栏" aria-label="切换侧边栏">☰</button>
        <button type="button" class="plab-icon-btn" data-plab-exit title="返回正式聊天" aria-label="返回正式聊天">‹</button>
        <div class="plab-header-info">
          <div class="plab-header-title-row">
            <span class="plab-header-title" data-plab-title>测试窗口</span>
            <span class="plab-mode-tag">测试沙盒</span>
          </div>
          <div class="plab-header-sub" data-plab-subtitle></div>
        </div>
        <div class="plab-header-actions">
          <button type="button" class="plab-icon-btn" data-plab-open-config title="实验配置" aria-label="实验配置">⚙</button>
          <button type="button" class="plab-icon-btn" data-plab-more aria-expanded="false" aria-haspopup="menu" title="更多实验操作" aria-label="更多实验操作">···</button>
          <div class="plab-menu-popover" data-plab-popover role="menu">
            <button type="button" class="plab-menu-item" data-plab-action="config" role="menuitem">实验配置</button>
            <button type="button" class="plab-menu-item" data-plab-action="snapshot" role="menuitem">查看生效快照</button>
            <button type="button" class="plab-menu-item" data-plab-action="clone" role="menuitem">复制配置新建窗口</button>
            <button type="button" class="plab-menu-item" data-plab-action="logs" role="menuitem">调用记录与用量</button>
            <button type="button" class="plab-menu-item" data-plab-action="auto" role="menuitem">自动试聊</button>
            <div class="plab-menu-divider"></div>
            <button type="button" class="plab-menu-item" data-plab-action="rename" role="menuitem">重命名窗口</button>
            <button type="button" class="plab-menu-item is-danger" data-plab-action="delete" role="menuitem">删除测试窗口</button>
          </div>
        </div>
      </header>
      <div class="plab-branch-bar" data-plab-branchbar></div>
      <div class="plab-auto-bar" data-plab-autobar>
        <span data-plab-autobar-text></span>
        <div class="plab-auto-bar-actions" data-plab-autobar-actions></div>
      </div>
      <div class="plab-messages" data-plab-messages></div>
      <div class="plab-composer">
        <textarea class="plab-input" data-plab-input rows="1" placeholder="在测试窗口里发消息（不会写入正式记忆）..."></textarea>
        <button type="button" class="plab-send-btn" data-plab-send>发送</button>
      </div>
    `;
    chatArea.appendChild(stageEl);

    // ── 共享弹窗容器 DOM ──
    const modalOverlay = document.createElement('div');
    modalOverlay.className = 'plab-modal-overlay';
    modalOverlay.innerHTML = `
      <div class="plab-modal" role="dialog" aria-modal="true">
        <div class="plab-modal-header">
          <h3 class="plab-modal-title" data-plab-modal-title></h3>
          <button type="button" class="plab-icon-btn" data-plab-modal-close aria-label="关闭">✕</button>
        </div>
        <div class="plab-modal-body" data-plab-modal-body></div>
        <div class="plab-modal-footer" data-plab-modal-footer></div>
      </div>
    `;
    document.body.appendChild(modalOverlay);

    const titleEl = stageEl.querySelector('[data-plab-title]');
    const subtitleEl = stageEl.querySelector('[data-plab-subtitle]');
    const messagesEl = stageEl.querySelector('[data-plab-messages]');
    const inputEl = stageEl.querySelector('[data-plab-input]');
    const sendBtn = stageEl.querySelector('[data-plab-send]');
    const moreBtn = stageEl.querySelector('[data-plab-more]');
    const popoverEl = stageEl.querySelector('[data-plab-popover]');
    const branchBarEl = stageEl.querySelector('[data-plab-branchbar]');
    const autoBarEl = stageEl.querySelector('[data-plab-autobar]');
    const autoBarTextEl = stageEl.querySelector('[data-plab-autobar-text]');
    const autoBarActionsEl = stageEl.querySelector('[data-plab-autobar-actions]');
    const modalTitleEl = modalOverlay.querySelector('[data-plab-modal-title]');
    const modalBodyEl = modalOverlay.querySelector('[data-plab-modal-body]');
    const modalFooterEl = modalOverlay.querySelector('[data-plab-modal-footer]');

    function closePopover() {
      state.menuOpen = false;
      popoverEl.classList.remove('is-open');
      moreBtn.setAttribute('aria-expanded', 'false');
    }

    function openModal(title, bodyHtml, footerHtml) {
      modalTitleEl.textContent = title;
      modalBodyEl.innerHTML = bodyHtml;
      modalFooterEl.innerHTML = footerHtml;
      modalOverlay.classList.add('is-open');
    }

    function closeModal() {
      state.modalMode = null;
      modalOverlay.classList.remove('is-open');
    }

    function setSidebarPaneOpen(open) {
      sidebarPane.classList.toggle('is-open', !!open);
      toggleBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    }

    function stopAutoPolling() {
      if (state.autoPollTimer) {
        clearInterval(state.autoPollTimer);
        state.autoPollTimer = null;
      }
    }

    function exitLabView() {
      closePopover();
      stopAutoPolling();
      state.activeWindowId = null;
      state.activeWindow = null;
      stageEl.classList.remove('is-visible');
      renderWindowList();
    }

    function updateSendButton() {
      if (state.isGenerating) {
        sendBtn.textContent = '停止';
        sendBtn.classList.add('is-stop');
      } else {
        sendBtn.textContent = '发送';
        sendBtn.classList.remove('is-stop');
      }
    }

    function renderWindowList() {
      countBadge.textContent = String(state.windows.length);
      if (!state.windows.length) {
        listEl.innerHTML = '<div class="plab-empty-hint">还没有测试窗口，点上方新建开始试聊</div>';
        return;
      }
      listEl.innerHTML = state.windows
        .map((w) => {
          const snap = w.config_snapshot || {};
          const activeClass = w.id === state.activeWindowId ? ' active' : '';
          const dotClass =
            w.status === 'running'
              ? ' is-running'
              : w.status === 'paused'
              ? ' is-paused'
              : '';
          const subParts = [snap.model_name || snap.model_key || '未选模型'];
          if (w.status && w.status !== 'idle') {
            subParts.push(formatStatusLabel(w.status));
          } else {
            subParts.push(`${w.message_count || 0} 条消息`);
          }
          return `
            <button type="button" class="plab-window-item${activeClass}" data-plab-window-id="${escapeHtml(w.id)}">
              <span class="plab-window-main">
                <span class="plab-window-title">${escapeHtml(w.title)}</span>
                <span class="plab-window-sub">${escapeHtml(subParts.join(' · '))}</span>
              </span>
              <span class="plab-status-dot${dotClass}" aria-hidden="true"></span>
            </button>
          `;
        })
        .join('');
    }

    function resolveRecallMode(snap, overrides) {
      const ov = overrides || {};
      const s = snap || {};
      const raw = ov.memory_recall_mode || s.memory_recall_mode;
      if (raw === 'off' || raw === 'branch_cutoff' || raw === 'all') return raw;
      if (ov.include_memory_recall !== undefined) return ov.include_memory_recall ? 'all' : 'off';
      return s.include_memory_recall === false ? 'off' : 'all';
    }

    function resolveSceneTimeMode(snap, overrides) {
      const ov = overrides || {};
      const s = snap || {};
      const raw = ov.scene_time_mode || s.scene_time_mode;
      if (raw === 'current' || raw === 'branch_anchor') return raw;
      return s.time_travel_mode === 'original' ? 'branch_anchor' : 'current';
    }

    function parseNoticeAttachments(msg) {
      if (Array.isArray(msg && msg.attachments) && msg.attachments.length) {
        return msg.attachments;
      }
      if (msg && msg.raw_content) {
        try {
          const parsed = JSON.parse(msg.raw_content);
          if (Array.isArray(parsed)) return parsed;
        } catch (_) {}
      }
      return [];
    }

    function renderSystemNoticeHtml(msg) {
      const attachments = parseNoticeAttachments(msg);
      if (root.SystemNoticeUI && typeof root.SystemNoticeUI.renderSystemNoticeContent === 'function') {
        return root.SystemNoticeUI.renderSystemNoticeContent(msg.content || '', {
          attachments,
          escapeHtml,
        });
      }
      const fl = attachments.find((item) => item && item.type === 'future_letter_sealed');
      if (fl) {
        const href = fl.href || '/future-letters';
        return `<a class="future-letter-sealed-link" href="${escapeHtml(href)}">${escapeHtml(msg.content || '')}</a>`;
      }
      return `<span class="system-notice-text">${escapeHtml(msg.content || '')}</span>`;
    }

    function renderHeader() {
      const w = state.activeWindow;
      if (!w) return;
      const snap = w.config_snapshot || {};
      const hasBranch = !!(w.branch_meta && w.branch_meta.source_message_id);
      const recallMode = resolveRecallMode(snap);
      const recallLabel =
        recallMode === 'off'
          ? '未开记忆召回'
          : recallMode === 'branch_cutoff'
          ? '仅分支前记忆'
          : '只读真实记忆';
      const sceneTimeLabel = hasBranch
        ? resolveSceneTimeMode(snap) === 'branch_anchor'
          ? '节点历史时间'
          : '真实当前时间'
        : '';
      titleEl.textContent = w.title || '测试窗口';
      const bits = [
        state.displayName || w.persona_id,
        snap.model_name || snap.model_key || '',
        recallLabel,
        sceneTimeLabel,
        snap.include_system_capabilities ? '含系统能力' : '关闭系统能力',
        snap.include_cross_messages ? '含近期正式背景' : '仅本窗上下文',
      ].filter(Boolean);
      subtitleEl.textContent = bits.join(' · ');
      renderBranchBar();
    }

    function renderBranchBar() {
      const bm = state.activeWindow && state.activeWindow.branch_meta;
      if (!bm || !bm.source_message_id) {
        branchBarEl.classList.remove('is-visible');
        branchBarEl.innerHTML = '';
        return;
      }
      const snap = (state.activeWindow && state.activeWindow.config_snapshot) || {};
      const tt = bm.time_travel || null;
      const srcTitle = bm.source_window_title || '原私聊';
      const timeStr = formatBranchTime(bm.source_message_created_at);
      const count = Number(bm.snapshot_count || 0);
      const recallMode = resolveRecallMode(snap);
      const sceneTimeMode = resolveSceneTimeMode(snap);
      const isHistoricalTime = sceneTimeMode === 'branch_anchor';
      const recallNote =
        recallMode === 'off'
          ? '已关闭长期记忆召回'
          : recallMode === 'branch_cutoff'
          ? '仅召回分支节点前的记忆（不剧透后续）'
          : '召回全部只读长期记忆';
      const timeNote = isHistoricalTime ? '节点历史时间' : '真实当前时间';
      const liveNote = snap.include_live_context === false ? '已屏蔽当下实时近况' : '含当下实时近况';
      const jumpBtn = typeof options.onJumpToFormalSource === 'function'
        ? '<button type="button" class="plab-branch-jump" data-plab-jump-source>查看原聊天</button>'
        : '';

      if (tt && tt.mode) {
        const isOriginal = tt.mode === 'original';
        const modeLabel = isOriginal ? '原时空' : '望后模式';
        const anchorDate = tt.anchor_date || (timeStr ? timeStr.slice(0, 10) : '');
        const reflow = tt.reflow || {};
        const isReflowed = reflow.status === 'reflowed' && Array.isArray(reflow.memory_ids) && reflow.memory_ids.length > 0;
        const reflowCount = isReflowed ? reflow.memory_ids.length : 0;
        const noteParts = [
          `${modeLabel}：${recallNote} · ${timeNote} · ${liveNote}（右上角设置可手动调整）`,
        ];
        if (isHistoricalTime && snap.harness_may_inject_real_date && snap.real_date_warning) {
          noteParts.push(`注意：${snap.real_date_warning}`);
        }
        const reflowBtns = isReflowed
          ? `<button type="button" class="plab-branch-jump" data-plab-tt-reflow>补充回流（已回流 ${reflowCount} 条）</button><button type="button" class="plab-branch-jump is-subtle" data-plab-tt-revoke>撤销回流</button>`
          : '<button type="button" class="plab-branch-jump" data-plab-tt-reflow>回流记忆</button>';
        branchBarEl.innerHTML = `
          <div class="plab-branch-bar-main">
            <span class="plab-branch-bar-text">
              <span class="plab-tt-pill ${isOriginal ? 'is-original' : 'is-lookback'}">${escapeHtml(modeLabel)}${anchorDate ? ` · ${escapeHtml(anchorDate)}` : ''}</span>
              <span>来自「${escapeHtml(srcTitle)}」${count ? ` · ${count} 条前情` : ''}</span>
            </span>
            <span class="plab-tt-actions">
              <button type="button" class="plab-branch-jump" data-plab-tt-letter>寄重逢信</button>
              ${reflowBtns}
              ${jumpBtn}
            </span>
          </div>
          <div class="plab-branch-bar-note">${escapeHtml(noteParts.join('；'))}</div>
        `;
        branchBarEl.classList.add('is-visible');
        return;
      }

      const infoBits = [
        '历史分支测试窗',
        `来自「${srcTitle}」`,
        timeStr,
        count ? `携带 ${count} 条前情` : '',
      ].filter(Boolean);
      const branchNotes = [
        `历史前情固定不变；${recallNote} · ${timeNote} · ${liveNote}，本窗口不写入正式记忆。`,
      ];
      if (isHistoricalTime && snap.harness_may_inject_real_date && snap.real_date_warning) {
        branchNotes.push(`注意：${snap.real_date_warning}`);
      }
      branchBarEl.innerHTML = `
        <div class="plab-branch-bar-main">
          <span class="plab-branch-bar-text">${escapeHtml(infoBits.join(' · '))}</span>
          ${jumpBtn}
        </div>
        <div class="plab-branch-bar-note">${escapeHtml(branchNotes.join('；'))}</div>
      `;
      branchBarEl.classList.add('is-visible');
    }

    function buildDetailChipsHtml(msg, isLastAssistant) {
      const chips = [];
      const panels = [];
      const recalled = Array.isArray(msg.recalled_memories) ? msg.recalled_memories : [];
      const blocked = Array.isArray(msg.blocked_tools) ? msg.blocked_tools : [];
      const usage = msg.usage || null;

      if (recalled.length) {
        const pid = `recall_${msg.id}`;
        chips.push(`<button type="button" class="plab-detail-chip" data-plab-toggle-panel="${escapeHtml(pid)}">召回记忆 ${recalled.length} 条</button>`);
        const lines = recalled.map((r, i) => `${i + 1}. [${r.store || r.type || '记忆'}] ${r.content || ''}`);
        panels.push(`<div class="plab-detail-panel" data-plab-panel="${escapeHtml(pid)}">${escapeHtml(lines.join('\n\n'))}</div>`);
      }

      if (blocked.length) {
        const pid = `blocked_${msg.id}`;
        chips.push(`<button type="button" class="plab-detail-chip" data-plab-toggle-panel="${escapeHtml(pid)}">已拦截工具 ${blocked.length} 项</button>`);
        const lines = blocked.map((b, i) => `${i + 1}. [${b.kind}] ${b.raw}（未执行：${b.reason || '沙盒拦截'}）`);
        panels.push(`<div class="plab-detail-panel" data-plab-panel="${escapeHtml(pid)}">${escapeHtml(lines.join('\n'))}</div>`);
      }

      if (msg.reasoning_content) {
        const pid = `reason_${msg.id}`;
        chips.push(`<button type="button" class="plab-detail-chip" data-plab-toggle-panel="${escapeHtml(pid)}">思考过程</button>`);
        panels.push(`<div class="plab-detail-panel" data-plab-panel="${escapeHtml(pid)}">${escapeHtml(msg.reasoning_content)}</div>`);
      }

      if (usage && msg.role === 'assistant') {
        const pid = `usage_${msg.id}`;
        const dur = formatUnknownMetric(usage.duration_ms, 'ms');
        chips.push(`<button type="button" class="plab-detail-chip" data-plab-toggle-panel="${escapeHtml(pid)}">耗时 ${escapeHtml(dur)}</button>`);
        const cacheLabel = usage.cache_hit === true ? '命中' : usage.cache_hit === false ? '未命中' : '未知';
        const rStatus = usage.reasoning_tokens_status;
        const reasoningLabel = rStatus === 'unreliable_merged'
          ? '无法可靠拆分（上游报 0 但含思考链）'
          : (usage.reasoning_tokens != null ? String(usage.reasoning_tokens) : '上游未返回');
        const info = [
          `模型：${msg.model_key || '未知'}`,
          `输入 Token：${formatUnknownMetric(usage.input_tokens)}`,
          `输出 Token：${formatUnknownMetric(usage.output_tokens)}`,
          `推理 Token：${reasoningLabel}`,
          `缓存命中：${cacheLabel}（缓存 Token：${formatUnknownMetric(usage.cached_tokens)}）`,
          `响应耗时：${dur}`,
        ].join('\n');
        panels.push(`<div class="plab-detail-panel" data-plab-panel="${escapeHtml(pid)}">${escapeHtml(info)}</div>`);
      }

      if (isLastAssistant && !state.isGenerating) {
        chips.push('<button type="button" class="plab-detail-chip" data-plab-regen>重新生成</button>');
      }

      if (!chips.length) return '';
      return `<div class="plab-msg-details">${chips.join('')}</div>${panels.join('')}`;
    }

    function renderMessages(scrollToBottom) {
      if (!state.messages.length) {
        messagesEl.innerHTML =
          '<div class="plab-empty-hint">这是独立隔离的测试窗口：默认只读召回正式长期记忆，不会写入正式记忆或执行真实设备/外部动作。发一句话试试看吧。</div>';
        return;
      }
      const lastAssistantIdx = state.messages.reduce(
        (acc, item, idx) => (item.role === 'assistant' && item.source !== 'branch_snapshot' ? idx : acc),
        -1
      );
      const lastSnapshotIdx = state.messages.reduce(
        (acc, item, idx) => (item.source === 'branch_snapshot' ? idx : acc),
        -1
      );
      const earlier = state.messageOffset > 0
        ? '<button type="button" class="plab-mini-btn" data-plab-earlier>查看更早的消息</button>'
        : '';
      messagesEl.innerHTML = earlier + state.messages
        .map((msg, idx) => {
          const dividerHtml = idx === lastSnapshotIdx
            ? '<div class="plab-branch-divider"><span>以上为分支前情快照（固定不变）</span></div>'
            : '';
          if (msg.role === 'system') {
            return `
              <div class="plab-system-notice" data-plab-msg-id="${escapeHtml(msg.id || '')}">${renderSystemNoticeHtml(msg)}</div>
              ${dividerHtml}
            `;
          }
          const isUser = msg.role !== 'assistant';
          const isSnapshot = msg.source === 'branch_snapshot';
          const sourceLabel = formatSourceLabel(msg.source, state.displayName, msg.role);
          const sourceBadge =
            msg.source === 'auto_agent'
              ? '<span class="plab-source-badge">代聊 Agent</span>'
              : isSnapshot
                ? '<span class="plab-source-badge">历史前情</span>'
                : '';
          const detailsHtml = buildDetailChipsHtml(msg, idx === lastAssistantIdx && !isSnapshot);
          return `
            <article class="plab-msg-row ${isUser ? 'is-user' : 'is-assistant'}${isSnapshot ? ' is-snapshot' : ''}" data-plab-msg-id="${escapeHtml(msg.id || '')}">
              <div class="plab-msg-meta">
                <span>${escapeHtml(sourceLabel)}</span>
                ${sourceBadge}
              </div>
              <div class="plab-bubble">${escapeHtml(msg.content || '')}</div>
              ${detailsHtml}
            </article>
            ${dividerHtml}
          `;
        })
        .join('');
      if (scrollToBottom !== false) {
        messagesEl.scrollTop = messagesEl.scrollHeight;
      }
    }

    async function loadBootstrap() {
      try {
        const data = await apiJson('/personas');
        state.models = Array.isArray(data.models) ? data.models : [];
        const found = (data.personas || []).find((p) => p.persona_id === personaId);
        if (found) {
          state.displayName = found.display_name || personaId;
          state.formalConfig = found.formal_config || {};
        }
      } catch (_) {
        // 静默兜底，避免影响原有聊天页启动
      }
    }

    async function refreshWindows() {
      try {
        const data = await apiJson(`/windows?persona_id=${encodeURIComponent(personaId)}`);
        state.windows = Array.isArray(data.windows) ? data.windows : [];
        if (state.activeWindowId) {
          const matched = state.windows.find((w) => w.id === state.activeWindowId);
          if (matched) {
            state.activeWindow = matched;
            renderHeader();
          }
        }
        renderWindowList();
      } catch (_) {
        // 忽略偶发网络抖动
      }
    }

    // 重连和自动试聊共用最新页；本地流结束时已有一次完整补读。
    async function syncActiveWindow() {
      if (!state.activeWindowId || state.streamAbort) return;
      await openWindow(state.activeWindowId, true);
    }

    async function openWindow(windowId, background = false) {
      const previous = state.messages;
      const count = previous.length;
      try {
        const [winData, msgData] = await Promise.all([
          apiJson(`/windows/${encodeURIComponent(windowId)}`),
          apiJson(`/windows/${encodeURIComponent(windowId)}/messages`),
        ]);
        if (background && (state.activeWindowId !== windowId || state.streamAbort || previous !== state.messages)) return;
        const latest = Array.isArray(msgData.messages) ? msgData.messages : [];
        let offset = Math.max(0, (msgData.total || 0) - latest.length);
        if (state.activeWindowId === windowId) {
          // 补读期间新到的实时消息可能晚于这次查询，按消息 ID 去重。
          for (const incoming of previous.slice(count)) {
            if (!latest.some(m => m.id === incoming.id)) latest.push(incoming);
          }
          // 已向前翻页时保留仍与最新页衔接的历史。
          const overlap = previous.findIndex(m => m.id === latest[0]?.id);
          if (count > PAGE_SIZE && overlap > 0 && state.messageOffset + overlap === offset) {
            latest.unshift(...previous.slice(0, overlap));
            offset = state.messageOffset;
          }
        }
        const changed = offset !== state.messageOffset || latest.length !== previous.length ||
          latest.some((m, i) => m.id !== previous[i].id);
        state.messageOffset = offset;
        state.activeWindowId = windowId;
        state.activeWindow = winData.window;
        if (winData.display_name) state.displayName = winData.display_name;
        if (winData.formal_config) state.formalConfig = winData.formal_config;
        state.messages = latest;
        state.isGenerating = !!winData.window.is_generating;
        stageEl.classList.add('is-visible');
        renderHeader();
        if (!background || changed) renderMessages(true);
        renderWindowList();
        updateSendButton();
        if (typeof controller.onWindowOpened === 'function') {
          controller.onWindowOpened(state.activeWindow);
        }
        if (!background && typeof options.closeSidebarFn === 'function') options.closeSidebarFn();
      } catch (err) {
        if (!background) notify(err.message || '打开测试窗口失败');
      }
    }

    function findModelCaps(modelKey) {
      return state.models.find((m) => m.model_key === modelKey) || null;
    }

    function openConfigModal(mode) {
      // mode: 'create' | 'edit'
      const isCreate = mode === 'create';
      const w = isCreate ? null : state.activeWindow;
      const overrides = isCreate ? {} : (w && w.config_overrides) || {};
      const snap = isCreate ? state.formalConfig : (w && w.config_snapshot) || state.formalConfig;
      const selectedModel = overrides.model_key || snap.model_key || (state.models.find((m) => m.allowed_in_lab) || {}).model_key || '';

      const modelOptionsHtml = state.models
        .map((m) => {
          const sel = m.model_key === selectedModel ? ' selected' : '';
          const dis = m.allowed_in_lab ? '' : ' disabled';
          const suffix = m.allowed_in_lab ? ` (${m.provider})` : ` [暂不开放：${m.disabled_reason}]`;
          return `<option value="${escapeHtml(m.model_key)}"${sel}${dis}>${escapeHtml(m.name + suffix)}</option>`;
        })
        .join('');

      const personaMode = overrides.persona_mode || 'inherit';
      const baseMode = overrides.base_instructions_mode || 'inherit';
      const hasBranchAnchor = !isCreate && !!(
        (w && w.branch_meta && w.branch_meta.source_message_created_at) ||
        (snap && snap.scene_anchor_ts != null)
      );
      const recallMode = resolveRecallMode(snap, overrides);
      const sceneTimeMode = resolveSceneTimeMode(snap, overrides);
      const includeLiveContext =
        overrides.include_live_context !== undefined
          ? !!overrides.include_live_context
          : snap.include_live_context !== undefined
          ? !!snap.include_live_context
          : sceneTimeMode !== 'branch_anchor';
      const includeCapabilities = overrides.include_system_capabilities !== undefined ? !!overrides.include_system_capabilities : !!snap.include_system_capabilities;
      const includeCross = overrides.include_cross_messages !== undefined ? !!overrides.include_cross_messages : !!snap.include_cross_messages;
      const contextLimit = overrides.context_limit || snap.context_limit || 30;

      const bodyHtml = `
        <div class="plab-field">
          <label for="plabCfgTitle">测试窗口名称</label>
          <input id="plabCfgTitle" class="plab-control" type="text" placeholder="留空自动按模型命名" value="${escapeHtml(isCreate ? '' : (w && w.title) || '')}" ${isCreate ? '' : 'disabled'}>
          ${isCreate ? '' : '<div class="plab-field-hint">修改名称请在顶部更多菜单中点击「重命名窗口」。</div>'}
        </div>
        <div class="plab-field">
          <label for="plabCfgModel">候选模型与接入方式</label>
          <select id="plabCfgModel" class="plab-control">${modelOptionsHtml}</select>
          <div class="plab-field-hint" id="plabCfgModelNote"></div>
        </div>
        <div class="plab-field-row">
          <div class="plab-field" data-cap-field="reasoning_effort">
            <label for="plabCfgEffort">推理强度</label>
            <select id="plabCfgEffort" class="plab-control">
              <option value="">跟随正式配置</option>
              <option value="low"${overrides.reasoning_effort === 'low' ? ' selected' : ''}>low</option>
              <option value="medium"${overrides.reasoning_effort === 'medium' ? ' selected' : ''}>medium</option>
              <option value="high"${overrides.reasoning_effort === 'high' ? ' selected' : ''}>high</option>
              <option value="xhigh"${overrides.reasoning_effort === 'xhigh' ? ' selected' : ''}>xhigh</option>
              <option value="max"${overrides.reasoning_effort === 'max' ? ' selected' : ''}>max</option>
            </select>
            <div class="plab-field-hint" data-cap-hint="reasoning_effort"></div>
          </div>
          <div class="plab-field" data-cap-field="verbosity">
            <label for="plabCfgVerbosity">Verbosity</label>
            <select id="plabCfgVerbosity" class="plab-control">
              <option value="">跟随正式配置</option>
              <option value="low"${overrides.verbosity === 'low' ? ' selected' : ''}>low</option>
              <option value="medium"${overrides.verbosity === 'medium' ? ' selected' : ''}>medium</option>
              <option value="high"${overrides.verbosity === 'high' ? ' selected' : ''}>high</option>
            </select>
            <div class="plab-field-hint" data-cap-hint="verbosity"></div>
          </div>
        </div>
        <div class="plab-field-row">
          <div class="plab-field" data-cap-field="temperature">
            <label for="plabCfgTemp">Temperature (0~2)</label>
            <input id="plabCfgTemp" class="plab-control" type="number" step="0.1" min="0" max="2" placeholder="默认" value="${overrides.temperature != null ? escapeHtml(overrides.temperature) : ''}">
            <div class="plab-field-hint" data-cap-hint="temperature"></div>
          </div>
          <div class="plab-field" data-cap-field="max_tokens">
            <label for="plabCfgMaxTokens">最大输出长度</label>
            <input id="plabCfgMaxTokens" class="plab-control" type="number" step="128" min="64" max="65536" placeholder="默认" value="${overrides.max_tokens != null ? escapeHtml(overrides.max_tokens) : ''}">
            <div class="plab-field-hint" data-cap-hint="max_tokens"></div>
          </div>
        </div>
        <div class="plab-field">
          <label for="plabCfgPersonaMode">人格提示词（注入人设槽位）</label>
          <select id="plabCfgPersonaMode" class="plab-control">
            <option value="inherit"${personaMode === 'inherit' ? ' selected' : ''}>继承正式人设</option>
            <option value="append"${personaMode === 'append' ? ' selected' : ''}>在正式人设后追加</option>
            <option value="replace"${personaMode === 'replace' ? ' selected' : ''}>完全替换正式人设</option>
          </select>
          <textarea id="plabCfgPersonaText" class="plab-textarea" placeholder="仅在选择“追加”或“替换”时生效">${escapeHtml(overrides.persona_text || '')}</textarea>
        </div>
        <div class="plab-field" data-cap-field="base_instructions">
          <label for="plabCfgBaseMode">Base Instructions（独立基础指令槽位，仅 Codex 支持）</label>
          <select id="plabCfgBaseMode" class="plab-control">
            <option value="inherit"${baseMode === 'inherit' ? ' selected' : ''}>继承默认 Base Instructions</option>
            <option value="append"${baseMode === 'append' ? ' selected' : ''}>在默认后追加</option>
            <option value="replace"${baseMode === 'replace' ? ' selected' : ''}>完全替换</option>
          </select>
          <textarea id="plabCfgBaseText" class="plab-textarea" placeholder="仅 Codex CLI / App Server 支持独立 Base Instructions 文件覆盖">${escapeHtml(overrides.base_instructions || '')}</textarea>
          <div class="plab-field-hint" data-cap-hint="base_instructions"></div>
        </div>
        <div class="plab-field">
          <label for="plabCfgExtraRules">额外上下文规则（可选，注入规则通道）</label>
          <textarea id="plabCfgExtraRules" class="plab-textarea" placeholder="区分于人设和 Base Instructions 的临时上下文规则">${escapeHtml(overrides.extra_instructions || '')}</textarea>
        </div>
        <div class="plab-field">
          <label for="plabCfgRecallMode">长期记忆召回（只读，绝不回流）</label>
          <select id="plabCfgRecallMode" class="plab-control">
            <option value="all"${recallMode === 'all' ? ' selected' : ''}>召回全部长期记忆（只读）</option>
            ${hasBranchAnchor ? `<option value="branch_cutoff"${recallMode === 'branch_cutoff' ? ' selected' : ''}>仅召回分支节点前的记忆（不剧透后续）</option>` : ''}
            <option value="off"${recallMode === 'off' ? ' selected' : ''}>不召回长期记忆</option>
          </select>
          <div class="plab-field-hint">${hasBranchAnchor ? '选「仅召回分支节点前的记忆」时，只召回结束时间不晚于分支节点的记忆卡，背景记忆的近 3 天同步锚定到分支前 3 天。' : '仅只读检索该人格有权访问的正式记忆，不会写入或修改正式记忆库。'}</div>
        </div>
        ${hasBranchAnchor ? `
        <div class="plab-field">
          <label for="plabCfgSceneTime">场景时间</label>
          <select id="plabCfgSceneTime" class="plab-control">
            <option value="branch_anchor"${sceneTimeMode === 'branch_anchor' ? ' selected' : ''}>节点历史时间（从分支时刻起自然流逝）</option>
            <option value="current"${sceneTimeMode === 'current' ? ' selected' : ''}>真实当前时间</option>
          </select>
          <div class="plab-field-hint">仅影响发给模型的当前时间提示，不影响真实聊天记录与系统时钟。</div>
        </div>
        ` : ''}
        <div class="plab-switch-row">
          <div class="plab-switch-text">
            <span>注入当下实时近况与画像</span>
            <small>包含后置哨兵近期生活与待办、近期想法、微锚点、外部回忆与互动（历史分支与原时空默认关闭，防止时间线穿帮）</small>
          </div>
          <input id="plabCfgLiveContext" type="checkbox"${includeLiveContext ? ' checked' : ''}>
        </div>
        <div class="plab-switch-row">
          <div class="plab-switch-text">
            <span>注入系统能力</span>
            <small>默认关闭：不注入点歌、日程、家居等系统指令及配套状态，减少干扰（开启后仍会被沙盒拦截，不产生真实操作）</small>
          </div>
          <input id="plabCfgCapabilities" type="checkbox"${includeCapabilities ? ' checked' : ''}>
        </div>
        <div class="plab-switch-row">
          <div class="plab-switch-text">
            <span>附加近期正式跨窗口背景</span>
            <small>默认关闭：避免最近几小时正式闲聊干扰控制变量</small>
          </div>
          <input id="plabCfgCross" type="checkbox"${includeCross ? ' checked' : ''}>
        </div>
        <div class="plab-field">
          <label for="plabCfgLimit">本窗口携带历史消息条数</label>
          <input id="plabCfgLimit" class="plab-control" type="number" min="4" max="120" value="${escapeHtml(contextLimit)}">
        </div>
      `;

      const footerHtml = `
        <button type="button" class="btn-cancel" data-plab-modal-cancel>取消</button>
        <button type="button" class="btn-save" data-plab-cfg-submit>${isCreate ? '创建测试窗口' : '保存配置'}</button>
      `;
      state.modalMode = mode;
      openModal(isCreate ? `新建测试窗口 · ${state.displayName || personaId}` : '实验配置', bodyHtml, footerHtml);

      const modelSelect = modalBodyEl.querySelector('#plabCfgModel');
      const modelNote = modalBodyEl.querySelector('#plabCfgModelNote');
      const personaModeSelect = modalBodyEl.querySelector('#plabCfgPersonaMode');
      const personaTextArea = modalBodyEl.querySelector('#plabCfgPersonaText');
      const baseModeSelect = modalBodyEl.querySelector('#plabCfgBaseMode');
      const baseTextArea = modalBodyEl.querySelector('#plabCfgBaseText');

      function syncCapabilityFields() {
        const caps = findModelCaps(modelSelect.value);
        const supports = (caps && caps.supports) || {};
        modelNote.textContent = caps ? `${caps.isolation_note || ''}` : '';

        const capLabels = {
          reasoning_effort: '当前接入方式不支持推理强度设置',
          verbosity: '仅 Codex 支持 Verbosity',
          temperature: '当前接入方式不支持 Temperature',
          max_tokens: '当前接入方式不支持最大输出长度',
          base_instructions: '当前接入方式不支持独立 Base Instructions',
        };

        Object.keys(capLabels).forEach((capKey) => {
          const fieldEl = modalBodyEl.querySelector(`[data-cap-field="${capKey}"]`);
          const hintEl = modalBodyEl.querySelector(`[data-cap-hint="${capKey}"]`);
          if (!fieldEl) return;
          const ok = !!supports[capKey];
          fieldEl.classList.toggle('is-disabled', !ok);
          fieldEl.querySelectorAll('input, select, textarea').forEach((ctrl) => {
            ctrl.disabled = !ok;
          });
          if (hintEl) {
            hintEl.textContent = ok ? '' : capLabels[capKey];
          }
        });

        personaTextArea.disabled = personaModeSelect.value === 'inherit';
        if (supports.base_instructions) {
          baseTextArea.disabled = baseModeSelect.value === 'inherit';
        }
        const effortSelect = modalBodyEl.querySelector('#plabCfgEffort');
        const effortHint = modalBodyEl.querySelector('[data-cap-hint="reasoning_effort"]');
        if (effortSelect && caps && caps.effort_capability && window.AionEffortUI) {
          const prevVal = effortSelect.dataset.initialized ? effortSelect.value : (overrides.reasoning_effort || '');
          effortSelect.dataset.initialized = '1';
          window.AionEffortUI.renderSelect(effortSelect, caps.effort_capability, prevVal, {
            allowUnset: true,
            unsetLabel: '跟随正式配置 / 模型默认',
            hintEl: effortHint,
          });
        }
      }

      modelSelect.addEventListener('change', syncCapabilityFields);
      personaModeSelect.addEventListener('change', syncCapabilityFields);
      baseModeSelect.addEventListener('change', syncCapabilityFields);
      syncCapabilityFields();

      const submitBtn = modalFooterEl.querySelector('[data-plab-cfg-submit]');
      submitBtn.addEventListener('click', async () => {
        const caps = findModelCaps(modelSelect.value);
        const supports = (caps && caps.supports) || {};
        const nextRecallMode = modalBodyEl.querySelector('#plabCfgRecallMode').value || 'all';
        const sceneTimeEl = modalBodyEl.querySelector('#plabCfgSceneTime');
        const payload = {
          model_key: modelSelect.value,
          persona_mode: personaModeSelect.value,
          persona_text: personaModeSelect.value === 'inherit' ? '' : personaTextArea.value,
          extra_instructions: modalBodyEl.querySelector('#plabCfgExtraRules').value.trim(),
          memory_recall_mode: nextRecallMode,
          include_memory_recall: nextRecallMode !== 'off',
          include_live_context: !!modalBodyEl.querySelector('#plabCfgLiveContext').checked,
          include_system_capabilities: !!modalBodyEl.querySelector('#plabCfgCapabilities').checked,
          include_cross_messages: !!modalBodyEl.querySelector('#plabCfgCross').checked,
          context_limit: Number(modalBodyEl.querySelector('#plabCfgLimit').value) || 30,
        };
        if (sceneTimeEl) {
          payload.scene_time_mode = sceneTimeEl.value || 'current';
        }
        if (supports.reasoning_effort) {
          payload.reasoning_effort = modalBodyEl.querySelector('#plabCfgEffort').value || null;
        }
        if (supports.verbosity) {
          payload.verbosity = modalBodyEl.querySelector('#plabCfgVerbosity').value || null;
        }
        if (supports.temperature) {
          const rawTemp = modalBodyEl.querySelector('#plabCfgTemp').value;
          payload.temperature = rawTemp === '' ? null : Number(rawTemp);
        }
        if (supports.max_tokens) {
          const rawMax = modalBodyEl.querySelector('#plabCfgMaxTokens').value;
          payload.max_tokens = rawMax === '' ? null : Number(rawMax);
        }
        if (supports.base_instructions) {
          payload.base_instructions_mode = baseModeSelect.value;
          payload.base_instructions = baseModeSelect.value === 'inherit' ? '' : baseTextArea.value;
        }

        submitBtn.disabled = true;
        submitBtn.textContent = isCreate ? '创建中…' : '保存中…';
        try {
          if (isCreate) {
            const titleVal = modalBodyEl.querySelector('#plabCfgTitle').value.trim();
            const res = await apiJson('/windows', {
              method: 'POST',
              body: JSON.stringify({
                persona_id: personaId,
                title: titleVal,
                config_overrides: payload,
              }),
            });
            closeModal();
            setSidebarPaneOpen(true);
            await refreshWindows();
            await openWindow(res.window.id);
            notify('测试窗口已创建');
          } else {
            const res = await apiJson(`/windows/${encodeURIComponent(state.activeWindowId)}/config`, {
              method: 'PUT',
              body: JSON.stringify({ config_overrides: payload }),
            });
            state.activeWindow = res.window;
            closeModal();
            renderHeader();
            await refreshWindows();
            notify('实验配置已更新');
          }
        } catch (err) {
          notify(err.message || '保存失败');
          submitBtn.disabled = false;
          submitBtn.textContent = isCreate ? '创建测试窗口' : '保存配置';
        }
      });
    }

    async function openSnapshotModal() {
      if (!state.activeWindowId) return;
      try {
        const data = await apiJson(`/windows/${encodeURIComponent(state.activeWindowId)}`);
        const snap = (data.window && data.window.config_snapshot) || {};
        const pretty = JSON.stringify(snap, null, 2);
        openModal(
          '当前生效配置快照',
          `<div class="plab-field-hint">此快照记录当前窗口实际下发给模型的参数与提示词配置（不含任何密钥凭据）。</div><pre class="plab-pre">${escapeHtml(pretty)}</pre>`,
          '<button type="button" class="btn-cancel" data-plab-modal-cancel>关闭</button>'
        );
      } catch (err) {
        notify(err.message || '读取配置快照失败');
      }
    }

    async function openLogsModal() {
      if (!state.activeWindowId) return;
      try {
        const data = await apiJson(`/windows/${encodeURIComponent(state.activeWindowId)}/logs`);
        const summary = data.usage_summary || {};
        const logs = Array.isArray(data.logs) ? data.logs : [];
        const formatReasoningSummary = (x) => {
          if (x.reasoning_tokens != null) {
            const extra = x.reasoning_tokens_unreliable_calls ? `（另有 ${x.reasoning_tokens_unreliable_calls} 次无法可靠拆分）` : '';
            return `${x.reasoning_tokens}${extra}`;
          }
          if (x.reasoning_tokens_unreliable_calls) return `无法可靠拆分（${x.reasoning_tokens_unreliable_calls} 次）`;
          return '上游未返回';
        };
        const formatBucket = (label, b) => {
          const x = b || {};
          return `
            <div class="plab-log-card">
              <div class="plab-log-head">
                <span>${escapeHtml(label)}</span>
                <span>共 ${escapeHtml(x.calls || 0)} 次（失败 ${escapeHtml(x.error_calls || 0)}）</span>
              </div>
              <div>输入 Token：${escapeHtml(formatUnknownMetric(x.input_tokens))} · 输出 Token：${escapeHtml(formatUnknownMetric(x.output_tokens))} · 缓存 Token：${escapeHtml(formatUnknownMetric(x.cached_tokens))} · 推理 Token：${escapeHtml(formatReasoningSummary(x))}</div>
              <div>累计耗时：${escapeHtml(formatUnknownMetric(x.total_duration_ms, 'ms'))}</div>
            </div>
          `;
        };
        const rowsHtml = logs.length
          ? logs
              .map((entry) => {
                const roleName = entry.caller_role === 'auto_agent' ? '代聊 Agent' : '候选模型';
                const u = entry.usage || {};
                const rText = u.reasoning_tokens_status === 'unreliable_merged'
                  ? '无法可靠拆分'
                  : (u.reasoning_tokens != null ? String(u.reasoning_tokens) : '未返回');
                return `
                  <div class="plab-log-card">
                    <div class="plab-log-head">
                      <span>${escapeHtml(roleName)} · ${escapeHtml(entry.model_key || '未知')}</span>
                      <span>${escapeHtml(entry.status)} · ${escapeHtml(formatUnknownMetric(entry.duration_ms, 'ms'))}</span>
                    </div>
                    <div>输入 ${escapeHtml(formatUnknownMetric(u.input_tokens))} / 输出 ${escapeHtml(formatUnknownMetric(u.output_tokens))} / 缓存 ${escapeHtml(formatUnknownMetric(u.cached_tokens))} / 推理 ${escapeHtml(rText)}</div>
                    ${entry.error ? `<div style="color:var(--danger)">${escapeHtml(entry.error)}</div>` : ''}
                  </div>
                `;
              })
              .join('')
          : '<div class="plab-empty-hint">暂无调用记录</div>';

        openModal(
          '调用记录与用量',
          `${formatBucket('候选模型汇总', summary.candidate_model)}${formatBucket('代聊 Agent 汇总', summary.auto_agent)}${rowsHtml}`,
          '<button type="button" class="btn-cancel" data-plab-modal-cancel>关闭</button>'
        );
      } catch (err) {
        notify(err.message || '读取日志失败');
      }
    }

    async function consumeSseStream(url, bodyObj, onEvent) {
      const abortCtrl = new AbortController();
      state.streamAbort = abortCtrl;
      try {
        const resp = await fetch(`${API_BASE}${url}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: bodyObj ? JSON.stringify(bodyObj) : undefined,
          signal: abortCtrl.signal,
        });
        if (!resp.ok) {
          const errText = await resp.text();
          throw new Error(errText || `请求失败 (${resp.status})`);
        }
        const reader = resp.body.getReader();
        const decoder = new TextDecoder('utf-8');
        let buffer = '';
        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const blocks = buffer.split(/\r?\n\r?\n/);
          buffer = blocks.pop() || '';
          for (const block of blocks) {
            const parsed = parseSseBlock(block);
            if (parsed) onEvent(parsed);
          }
        }
        if (buffer.trim()) {
          const parsed = parseSseBlock(buffer);
          if (parsed) onEvent(parsed);
        }
      } finally {
        if (state.streamAbort === abortCtrl) {
          state.streamAbort = null;
        }
      }
    }

    async function sendManualMessage() {
      if (!state.activeWindowId) return;
      if (state.isGenerating) {
        try {
          await apiJson(`/windows/${encodeURIComponent(state.activeWindowId)}/abort`, { method: 'POST' });
        } catch (_) {}
        if (state.streamAbort) state.streamAbort.abort();
        return;
      }

      const content = inputEl.value.trim();
      if (!content) return;
      const wasAutoRunning = state.activeWindow && state.activeWindow.status === 'running';
      if (wasAutoRunning) {
        stopAutoPolling();
        notify('已为你人工接管对话');
      }
      inputEl.value = '';
      state.isGenerating = true;
      updateSendButton();

      const tempAssistant = {
        id: `streaming_${Date.now()}`,
        role: 'assistant',
        source: 'candidate_model',
        content: '正在生成…',
        recalled_memories: [],
        blocked_tools: [],
      };
      let assistantAppended = false;
      let rawAcc = '';

      try {
        await consumeSseStream(
          `/windows/${encodeURIComponent(state.activeWindowId)}/messages/stream`,
          { content },
          (ev) => {
            if (ev.type === 'user_message' && ev.message) {
              state.messages.push(ev.message);
              if (!assistantAppended) {
                state.messages.push(tempAssistant);
                assistantAppended = true;
              }
              renderMessages(true);
            } else if (ev.type === 'recall') {
              tempAssistant.recalled_memories = ev.recalled_memories || [];
            } else if (ev.type === 'status' && ev.text && !rawAcc) {
              tempAssistant.content = ev.text;
              renderMessages(true);
            } else if (ev.type === 'chunk') {
              rawAcc += ev.content || '';
              tempAssistant.content = rawAcc;
              renderMessages(true);
            } else if (ev.type === 'done') {
              state.messages = state.messages.filter(m => m !== tempAssistant);
              if (ev.message) {
                state.messages.push(ev.message);
              }
              if (ev.status === 'error' && ev.error) {
                notify(ev.error);
              } else if (ev.status === 'cancelled') {
                notify('已停止生成');
              }
              renderMessages(true);
            } else if (ev.type === 'error') {
              notify(ev.error || '发送失败');
            }
          }
        );
      } catch (err) {
        if (err.name !== 'AbortError') {
          notify(err.message || '发送失败');
        }
      } finally {
        state.isGenerating = false;
        updateSendButton();
        await openWindow(state.activeWindowId);
        await refreshWindows();
      }
    }

    async function regenerateLastReply() {
      if (!state.activeWindowId || state.isGenerating) return;
      state.isGenerating = true;
      updateSendButton();
      // 先在界面移除尾部旧回复（保留冻结的分支快照）
      while (
        state.messages.length &&
        state.messages[state.messages.length - 1].role === 'assistant' &&
        state.messages[state.messages.length - 1].source !== 'branch_snapshot'
      ) {
        state.messages.pop();
      }
      const tempAssistant = {
        id: `streaming_${Date.now()}`,
        role: 'assistant',
        source: 'candidate_model',
        content: '重新生成中…',
        recalled_memories: [],
        blocked_tools: [],
      };
      state.messages.push(tempAssistant);
      renderMessages(true);
      let rawAcc = '';
      try {
        await consumeSseStream(
          `/windows/${encodeURIComponent(state.activeWindowId)}/regenerate/stream`,
          null,
          (ev) => {
            if (ev.type === 'chunk') {
              rawAcc += ev.content || '';
              tempAssistant.content = rawAcc;
              renderMessages(true);
            } else if (ev.type === 'done') {
              state.messages = state.messages.filter(m => m !== tempAssistant);
              if (ev.message) state.messages.push(ev.message);
              if (ev.status === 'error' && ev.error) notify(ev.error);
              renderMessages(true);
            } else if (ev.type === 'error') {
              notify(ev.error || '重新生成失败');
            }
          }
        );
      } catch (err) {
        if (err.name !== 'AbortError') notify(err.message || '重新生成失败');
      } finally {
        state.isGenerating = false;
        updateSendButton();
        await openWindow(state.activeWindowId);
        await refreshWindows();
      }
    }

    async function runPendingReplyStream() {
      if (!state.activeWindowId || state.isGenerating) return;
      state.isGenerating = true;
      updateSendButton();
      const tempAssistant = {
        id: `streaming_${Date.now()}`,
        role: 'assistant',
        source: 'candidate_model',
        content: '正在用所选模型回答…',
        recalled_memories: [],
        blocked_tools: [],
      };
      state.messages.push(tempAssistant);
      renderMessages(true);
      let rawAcc = '';
      try {
        await consumeSseStream(
          `/windows/${encodeURIComponent(state.activeWindowId)}/reply-pending/stream`,
          null,
          (ev) => {
            if (ev.type === 'recall') {
              tempAssistant.recalled_memories = ev.recalled_memories || [];
            } else if (ev.type === 'status' && ev.text && !rawAcc) {
              tempAssistant.content = ev.text;
              renderMessages(true);
            } else if (ev.type === 'chunk') {
              rawAcc += ev.content || '';
              tempAssistant.content = rawAcc;
              renderMessages(true);
            } else if (ev.type === 'done') {
              state.messages = state.messages.filter(m => m !== tempAssistant);
              if (ev.message) state.messages.push(ev.message);
              if (ev.status === 'error' && ev.error) notify(ev.error);
              else if (ev.status === 'cancelled') notify('已停止生成');
              renderMessages(true);
            } else if (ev.type === 'error') {
              notify(ev.error || '生成失败');
            }
          }
        );
      } catch (err) {
        if (err.name !== 'AbortError') notify(err.message || '生成失败');
      } finally {
        state.isGenerating = false;
        updateSendButton();
        await openWindow(state.activeWindowId);
        await refreshWindows();
      }
    }

    async function openBranchModal(sourceInfo, modalOptions) {
      if (!sourceInfo || !sourceInfo.sourceWindowId || !sourceInfo.sourceMessageId) {
        notify('缺少来源消息信息，无法创建分支');
        return;
      }
      if (!state.models.length) {
        await loadBootstrap();
      }
      let supportedTargets = ['persona_lab', 'time_travel'];
      try {
        const tResp = await fetch('/api/chat-branch/targets', { cache: 'no-store' });
        if (tResp.ok) {
          const tData = await tResp.json();
          if (Array.isArray(tData.targets) && tData.targets.length) {
            supportedTargets = tData.targets;
          }
        }
      } catch (_) {}
      const targetLabels = {
        time_travel: '时空旅行（回到这里）',
        persona_lab: '历史分支测试窗（独立隔离）',
        future_letter: '寄往以后 · 待写信机会（重访旧日，不自动调用模型）',
      };
      const preferredTarget = (modalOptions && modalOptions.defaultTarget) || 'persona_lab';
      const orderedTargets = ['time_travel', 'persona_lab', 'future_letter']
        .filter((t) => supportedTargets.includes(t) && targetLabels[t]);
      const finalTargets = orderedTargets.length ? orderedTargets : ['persona_lab'];
      const defaultSelectedTarget = finalTargets.includes(preferredTarget) ? preferredTarget : finalTargets[0];
      const targetOptionsHtml = finalTargets
        .map((t) => `<option value="${escapeHtml(t)}"${t === defaultSelectedTarget ? ' selected' : ''}>${escapeHtml(targetLabels[t])}</option>`)
        .join('');

      const isUserMsg = sourceInfo.sourceRole !== 'assistant';
      const defaultModel = state.formalConfig.model_key || (state.models.find((m) => m.allowed_in_lab) || {}).model_key || '';
      const defaultLimit = Number(state.formalConfig.context_limit || 30);
      const srcTitle = String(sourceInfo.sourceWindowTitle || '原私聊').trim();
      const preview = String(sourceInfo.sourceContent || '').replace(/\s+/g, ' ').trim().slice(0, 100);
      const timeText = formatBranchTime(sourceInfo.sourceCreatedAt);

      const modelOptionsHtml = state.models
        .map((m) => {
          const disabled = m.allowed_in_lab ? '' : ' disabled';
          const selected = m.model_key === defaultModel ? ' selected' : '';
          const suffix = m.allowed_in_lab ? ` (${m.provider})` : `（不可用：${m.disabled_reason || '未启用'}）`;
          return `<option value="${escapeHtml(m.model_key)}"${selected}${disabled}>${escapeHtml((m.name || m.model_key) + suffix)}</option>`;
        })
        .join('');

      const labBehaviorHint = isUserMsg
        ? '从你的消息分支：携带截至该消息的历史前情，不携带原 AI 回复，创建后立即用所选模型重新回答。'
        : '从 AI 回复分支：携带截至该回复的历史前情，创建后由你继续聊天。';
      const futureLetterBehaviorHint =
        '将截至此刻的历史对话保存为不可变快照，登记进「寄往以后」的待执行写信机会；不会自动调用模型，也不会进入正式聊天或系统日志。';

      const bodyHtml = `
        <div class="plab-branch-preview">
          <div class="plab-branch-preview-meta">
            <span>来源：${escapeHtml(srcTitle)}</span>
            ${timeText ? `<span>${escapeHtml(timeText)}</span>` : ''}
            <span>${isUserMsg ? '你的消息' : `${escapeHtml(state.displayName || 'AI')} 的回复`}</span>
          </div>
          <div class="plab-branch-preview-text">${escapeHtml(preview || '（空白消息）')}</div>
        </div>
        <div class="plab-field">
          <label for="plabBranchTarget">方式</label>
          <select id="plabBranchTarget" class="plab-control">${targetOptionsHtml}</select>
        </div>
        <div class="plab-field" data-plab-tt-mode-wrap hidden>
          <label for="plabTimeTravelMode">时空模式</label>
          <select id="plabTimeTravelMode" class="plab-control">
            <option value="original" selected>原时空模式（仅召回节点前记忆与节点历史时间，回到那一刻）</option>
            <option value="lookback">望后模式（保留当前人格与完整记忆，从节点展开新对话）</option>
          </select>
        </div>
        <div class="plab-field-row">
          <div class="plab-field">
            <label for="plabBranchModel" data-plab-branch-model-label>候选模型</label>
            <select id="plabBranchModel" class="plab-control">${modelOptionsHtml}</select>
          </div>
          <div class="plab-field">
            <label for="plabBranchLimit">携带前情条数（4～120）</label>
            <input id="plabBranchLimit" class="plab-control" type="number" min="4" max="120" value="${escapeHtml(defaultLimit)}">
          </div>
        </div>
        <div class="plab-field">
          <label for="plabBranchTitle" data-plab-branch-title-label>新窗口名称（可选）</label>
          <input id="plabBranchTitle" class="plab-control" type="text" maxlength="100" placeholder="${escapeHtml(`分支 · ${srcTitle}`)}">
        </div>
        <div class="plab-field-hint" data-plab-branch-hint>${escapeHtml(labBehaviorHint)}</div>
        <div class="plab-field-hint" data-plab-branch-subhint>默认仅召回分支节点前的记忆、使用节点历史时间、关闭当下实时近况与系统能力（创建后可在实验配置中手动调整）。</div>
      `;
      const footerHtml = `
        <button type="button" class="plab-btn" data-plab-branch-cancel>取消</button>
        <button type="button" class="plab-btn is-primary" data-plab-branch-submit>创建分支</button>
      `;
      openModal(defaultSelectedTarget === 'time_travel' ? '回到这里 · 时空旅行' : '分支聊天', bodyHtml, footerHtml);

      const targetSelect = modalBodyEl.querySelector('#plabBranchTarget');
      const ttModeWrap = modalBodyEl.querySelector('[data-plab-tt-mode-wrap]');
      const ttModeSelect = modalBodyEl.querySelector('#plabTimeTravelMode');
      const modelSelect = modalBodyEl.querySelector('#plabBranchModel');
      const limitInput = modalBodyEl.querySelector('#plabBranchLimit');
      const modelLabelEl = modalBodyEl.querySelector('[data-plab-branch-model-label]');
      const titleLabelEl = modalBodyEl.querySelector('[data-plab-branch-title-label]');
      const titleInputEl = modalBodyEl.querySelector('#plabBranchTitle');
      const hintEl = modalBodyEl.querySelector('[data-plab-branch-hint]');
      const subhintEl = modalBodyEl.querySelector('[data-plab-branch-subhint]');
      const submitBtn = modalFooterEl.querySelector('[data-plab-branch-submit]');

      const syncBranchTargetUI = () => {
        const target = targetSelect.value || 'persona_lab';
        const isFutureLetter = target === 'future_letter';
        const isTimeTravel = target === 'time_travel';
        const ttMode = ttModeSelect ? ttModeSelect.value : 'original';
        if (ttModeWrap) ttModeWrap.hidden = !isTimeTravel;
        if (modelLabelEl) modelLabelEl.textContent = isFutureLetter ? '锁定写信模型' : '模型';
        if (titleLabelEl) titleLabelEl.textContent = isFutureLetter ? '写信轻提示 / 标题（可选）' : '新窗口名称（可选）';
        if (titleInputEl) {
          titleInputEl.placeholder = isFutureLetter
            ? `重访旧日 · ${srcTitle}`
            : isTimeTravel
              ? `时空 · ${ttMode === 'original' ? '原时空' : '望后模式'} · ${timeText ? timeText.slice(0, 10) : srcTitle}`
              : `分支 · ${srcTitle}`;
        }
        if (isTimeTravel && ttMode === 'original' && limitInput && Number(limitInput.value) === defaultLimit) {
          limitInput.value = String(Math.max(defaultLimit, 50));
        }
        const selectedModelObj = state.models.find((m) => m.model_key === modelSelect.value);
        if (hintEl) {
          if (isFutureLetter) {
            hintEl.textContent = futureLetterBehaviorHint;
          } else if (isTimeTravel) {
            hintEl.textContent = ttMode === 'original'
              ? '原时空模式：默认仅召回分支节点前的记忆（不剧透后续）、使用节点历史时间并关闭当下实时近况；允许在窗内寄「重逢来信」，结束后可按需回流重逢记忆。'
              : '望后模式：从该历史节点开启新对话，保留当前人格与完整只读记忆；聊天原文与正式环境隔离，结束后可按需回流记忆或寄「重逢来信」。';
          } else {
            hintEl.textContent = labBehaviorHint;
          }
        }
        if (subhintEl) {
          if (isTimeTravel && ttMode === 'original') {
            const warn = selectedModelObj && selectedModelObj.harness_may_inject_real_date && selectedModelObj.real_date_warning
              ? `；提示：${selectedModelObj.real_date_warning}`
              : '';
            subhintEl.textContent = `原时空默认沿用当前人格配置，建窗后可在右上角实验配置中手动调整记忆与时间选项，绝不自动写入正式记忆库${warn}。`;
          } else if (isTimeTravel) {
            subhintEl.textContent = '回流记忆使用实际发生时间并标注时空旅行来源，不参与自动日/周/月压缩，支持随时撤销。';
          } else if (isFutureLetter) {
            subhintEl.textContent = '信件封存后进入正式「寄往以后」信箱，不写入正式记忆库。';
          } else {
            const warn = selectedModelObj && selectedModelObj.harness_may_inject_real_date && selectedModelObj.real_date_warning
              ? `；提示：${selectedModelObj.real_date_warning}`
              : '';
            subhintEl.textContent = `历史分支测试窗默认仅召回分支节点前的记忆、使用节点历史时间并关闭当下实时近况与系统能力，创建后可在实验配置中手动调整${warn}。`;
          }
        }
        if (submitBtn && !submitBtn.disabled) {
          submitBtn.textContent = isFutureLetter
            ? '加入待写信机会'
            : isTimeTravel
              ? '进入时空旅行'
              : '创建分支';
        }
      };
      targetSelect.addEventListener('change', syncBranchTargetUI);
      if (ttModeSelect) ttModeSelect.addEventListener('change', syncBranchTargetUI);
      modelSelect.addEventListener('change', syncBranchTargetUI);
      syncBranchTargetUI();

      modalFooterEl.querySelector('[data-plab-branch-cancel]').addEventListener('click', closeModal);
      submitBtn.addEventListener('click', async () => {
        const targetType = targetSelect.value || 'persona_lab';
        const modelKey = modelSelect.value || '';
        const rawLimit = Number(limitInput.value);
        const historyLimit = Number.isFinite(rawLimit) ? Math.max(4, Math.min(120, Math.floor(rawLimit))) : defaultLimit;
        const customTitle = (titleInputEl.value || '').trim();
        const configOverrides = modelKey ? { model_key: modelKey } : {};
        if (targetType === 'time_travel' && ttModeSelect) {
          configOverrides.time_travel_mode = ttModeSelect.value || 'original';
        }

        submitBtn.disabled = true;
        submitBtn.textContent = '创建中…';
        try {
          const resp = await fetch('/api/chat-branch', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              persona_id: personaId,
              source_window_id: sourceInfo.sourceWindowId,
              source_message_id: sourceInfo.sourceMessageId,
              target_type: targetType,
              title: customTitle,
              history_limit: historyLimit,
              config_overrides: configOverrides,
              trigger_reply: false,
            }),
          });
          const text = await resp.text();
          let data = {};
          try {
            data = text ? JSON.parse(text) : {};
          } catch (_) {
            data = { detail: text };
          }
          if (!resp.ok) {
            throw new Error(data.detail || data.error || `创建分支失败 (${resp.status})`);
          }
          closeModal();
          if (targetType === 'future_letter') {
            notify('已保存历史快照到「寄往以后」待执行写信机会（未自动调用模型）');
            return;
          }
          setSidebarPaneOpen(true);
          await refreshWindows();
          if (data.window && data.window.id) {
            await openWindow(data.window.id);
            notify(
              targetType === 'time_travel'
                ? (data.needs_initial_reply ? '已回到该节点，正在回应…' : '已进入时空旅行窗口')
                : (data.needs_initial_reply ? '分支已创建，正在用所选模型回答…' : '分支已创建，可以继续聊天')
            );
            if (data.needs_initial_reply) {
              runPendingReplyStream();
            }
          }
        } catch (err) {
          notify(err.message || '创建分支失败');
          submitBtn.disabled = false;
          syncBranchTargetUI();
        }
      });
    }

    // ── 事件绑定 ──
    toggleBtn.addEventListener('click', () => {
      const next = !sidebarPane.classList.contains('is-open');
      setSidebarPaneOpen(next);
      if (next) refreshWindows();
    });

    newBtn.addEventListener('click', async () => {
      if (!state.models.length) await loadBootstrap();
      openConfigModal('create');
    });

    listEl.addEventListener('click', (e) => {
      const item = e.target.closest('[data-plab-window-id]');
      if (!item) return;
      openWindow(item.getAttribute('data-plab-window-id'));
    });

    stageEl.querySelector('[data-plab-menu-sidebar]').addEventListener('click', () => {
      if (typeof options.toggleSidebarFn === 'function') {
        options.toggleSidebarFn();
      }
    });

    stageEl.querySelector('[data-plab-exit]').addEventListener('click', exitLabView);

    stageEl.querySelector('[data-plab-open-config]').addEventListener('click', async () => {
      closePopover();
      if (!state.models.length) await loadBootstrap();
      openConfigModal('edit');
    });

    moreBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      state.menuOpen = !state.menuOpen;
      popoverEl.classList.toggle('is-open', state.menuOpen);
      moreBtn.setAttribute('aria-expanded', state.menuOpen ? 'true' : 'false');
    });

    popoverEl.addEventListener('click', async (e) => {
      const btn = e.target.closest('[data-plab-action]');
      if (!btn) return;
      const action = btn.getAttribute('data-plab-action');
      closePopover();
      if (!state.activeWindowId) return;

      if (action === 'config') {
        if (!state.models.length) await loadBootstrap();
        openConfigModal('edit');
      } else if (action === 'snapshot') {
        await openSnapshotModal();
      } else if (action === 'clone') {
        try {
          const res = await apiJson(`/windows/${encodeURIComponent(state.activeWindowId)}/clone`, {
            method: 'POST',
            body: JSON.stringify({}),
          });
          await refreshWindows();
          await openWindow(res.window.id);
          notify('已按当前配置新建测试窗口');
        } catch (err) {
          notify(err.message || '复制配置失败');
        }
      } else if (action === 'logs') {
        await openLogsModal();
      } else if (action === 'auto' && typeof controller.openAutoChatModal === 'function') {
        controller.openAutoChatModal();
      } else if (action === 'rename') {
        const nextTitle = await askPrompt('修改测试窗口名称', (state.activeWindow && state.activeWindow.title) || '');
        if (nextTitle && nextTitle.trim()) {
          try {
            const res = await apiJson(`/windows/${encodeURIComponent(state.activeWindowId)}/title`, {
              method: 'PUT',
              body: JSON.stringify({ title: nextTitle.trim() }),
            });
            state.activeWindow = res.window;
            renderHeader();
            await refreshWindows();
          } catch (err) {
            notify(err.message || '重命名失败');
          }
        }
      } else if (action === 'delete') {
        const ok = await askConfirm('确认删除该测试窗口及其全部实验消息与日志？此操作不可撤销。', {
          danger: true,
        });
        if (!ok) return;
        try {
          await apiJson(`/windows/${encodeURIComponent(state.activeWindowId)}`, { method: 'DELETE' });
          exitLabView();
          await refreshWindows();
          notify('测试窗口已删除');
        } catch (err) {
          notify(err.message || '删除失败');
        }
      }
    });

    messagesEl.addEventListener('click', async (e) => {
      const earlier = e.target.closest('[data-plab-earlier]');
      if (earlier) {
        const id = state.activeWindowId;
        const end = state.messageOffset;
        const start = Math.max(0, end - PAGE_SIZE);
        earlier.disabled = true;
        try {
          const data = await apiJson(`/windows/${encodeURIComponent(id)}/messages?offset=${start}&limit=${end - start}`);
          if (id !== state.activeWindowId || end !== state.messageOffset) return;
          const seen = new Set(state.messages.map(m => m.id));
          const height = messagesEl.scrollHeight;
          state.messages = [...data.messages.filter(m => !seen.has(m.id)), ...state.messages];
          state.messageOffset = start;
          renderMessages(false);
          messagesEl.scrollTop = messagesEl.scrollHeight - height;
        } catch (err) {
          notify(err.message || '加载更早消息失败');
        } finally {
          earlier.disabled = false;
        }
        return;
      }
      const chip = e.target.closest('[data-plab-toggle-panel]');
      if (chip) {
        const pid = chip.getAttribute('data-plab-toggle-panel');
        const panel = messagesEl.querySelector(`[data-plab-panel="${pid}"]`);
        if (panel) panel.classList.toggle('is-open');
        return;
      }
      if (e.target.closest('[data-plab-regen]')) {
        regenerateLastReply();
      }
    });

    sendBtn.addEventListener('click', sendManualMessage);
    inputEl.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        sendManualMessage();
      }
    });

    modalOverlay.addEventListener('click', (e) => {
      if (
        e.target === modalOverlay ||
        e.target.closest('[data-plab-modal-close]') ||
        e.target.closest('[data-plab-modal-cancel]')
      ) {
        closeModal();
      }
    });

    document.addEventListener('click', (e) => {
      if (state.menuOpen && !e.target.closest('[data-plab-popover]') && !e.target.closest('[data-plab-more]')) {
        closePopover();
      }
    });

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        if (modalOverlay.classList.contains('is-open')) {
          closeModal();
        } else if (state.menuOpen) {
          closePopover();
        }
      }
    });

    // 当用户点击普通聊天窗口列表时，自动退出测试窗口视图
    if (options.regularListSelector) {
      const regularList = document.querySelector(options.regularListSelector);
      if (regularList) {
        regularList.addEventListener('click', () => {
          if (state.activeWindowId) exitLabView();
        });
      }
    }

    function renderAutoBar(win) {
      const w = win || state.activeWindow;
      if (!w) {
        autoBarEl.classList.remove('is-visible');
        stopAutoPolling();
        return;
      }
      const st = w.status || 'idle';
      const ac = w.auto_chat_config || {};
      const as = w.auto_chat_state || {};
      const hasAuto = !!(ac.agent_model_key || (st && st !== 'idle'));
      if (!hasAuto) {
        autoBarEl.classList.remove('is-visible');
        stopAutoPolling();
        return;
      }
      const completed = Number(as.completed_rounds || 0);
      const target = Number(as.target_rounds || ac.max_rounds || 0);
      const agentLabel = ac.agent_model_name || ac.agent_model_key || '代聊模型';
      const detailBits = [`${formatStatusLabel(st)}`];
      if (target > 0) detailBits.push(`第 ${completed}/${target} 轮`);
      detailBits.push(`代聊：${agentLabel}`);
      if (st === 'paused' && as.pause_reason) detailBits.push(as.pause_reason);
      if (st === 'error' && as.last_error) detailBits.push(as.last_error);
      if (st === 'running') detailBits.push('直接发消息即自动接管');
      autoBarTextEl.textContent = detailBits.join(' · ');

      const btns = [];
      if (st === 'running') {
        btns.push('<button type="button" class="plab-mini-btn" data-plab-auto-op="pause">暂停</button>');
        btns.push('<button type="button" class="plab-mini-btn is-danger" data-plab-auto-op="stop">停止</button>');
      } else if (st === 'paused' || st === 'stopped' || st === 'error') {
        if (completed < target && st !== 'error') {
          btns.push('<button type="button" class="plab-mini-btn is-primary" data-plab-auto-op="resume">继续</button>');
        }
        btns.push('<button type="button" class="plab-mini-btn" data-plab-auto-op="append">追加轮数</button>');
        btns.push('<button type="button" class="plab-mini-btn" data-plab-auto-op="setup">调整设置</button>');
      } else if (st === 'completed') {
        btns.push('<button type="button" class="plab-mini-btn" data-plab-auto-op="append">追加轮数</button>');
        btns.push('<button type="button" class="plab-mini-btn" data-plab-auto-op="setup">再次试聊</button>');
      }
      autoBarActionsEl.innerHTML = btns.join('');
      autoBarEl.classList.add('is-visible');

      if (st === 'running' && !state.autoPollTimer) {
        state.autoPollTimer = setInterval(async () => {
          await syncActiveWindow();
          refreshWindows();
        }, 1800);
      } else if (st !== 'running') {
        stopAutoPolling();
      }
    }

    async function openAutoChatModal() {
      if (!state.activeWindowId) return;
      if (!state.models.length) await loadBootstrap();
      const w = state.activeWindow || {};
      const ac = w.auto_chat_config || {};
      const defaultAgentModel =
        ac.agent_model_key ||
        (w.config_snapshot && w.config_snapshot.model_key) ||
        (state.models.find((m) => m.allowed_in_lab) || {}).model_key ||
        '';
      const modelOptionsHtml = state.models
        .map((m) => {
          const sel = m.model_key === defaultAgentModel ? ' selected' : '';
          const dis = m.allowed_in_lab ? '' : ' disabled';
          const suffix = m.allowed_in_lab ? ` (${m.provider})` : ` [暂不开放：${m.disabled_reason}]`;
          return `<option value="${escapeHtml(m.model_key)}"${sel}${dis}>${escapeHtml(m.name + suffix)}</option>`;
        })
        .join('');
      const hasHistory = state.messages.length > 0;
      const bodyHtml = `
        <div class="plab-field-hint">代聊 Agent 在后台自由对话，只读取本测试窗口聊天记录与下方指导，不会接触被测人格的私有记忆或系统设定。你随时可以直接发消息人工接管。</div>
        <div class="plab-field">
          <label for="plabAutoModel">代聊 Agent 模型</label>
          <select id="plabAutoModel" class="plab-control">${modelOptionsHtml}</select>
        </div>
        <div class="plab-field-row">
          <div class="plab-field">
            <label for="plabAutoRounds">聊天轮数（1~50）</label>
            <input id="plabAutoRounds" class="plab-control" type="number" min="1" max="50" value="${escapeHtml(ac.max_rounds || 5)}">
          </div>
          <div class="plab-field" data-auto-cap="reasoning_effort">
            <label for="plabAutoEffort">代聊推理强度</label>
            <select id="plabAutoEffort" class="plab-control">
              <option value="">默认</option>
              <option value="low"${ac.reasoning_effort === 'low' ? ' selected' : ''}>low</option>
              <option value="medium"${ac.reasoning_effort === 'medium' ? ' selected' : ''}>medium</option>
              <option value="high"${ac.reasoning_effort === 'high' ? ' selected' : ''}>high</option>
              <option value="xhigh"${ac.reasoning_effort === 'xhigh' ? ' selected' : ''}>xhigh</option>
              <option value="max"${ac.reasoning_effort === 'max' ? ' selected' : ''}>max</option>
            </select>
            <div class="plab-field-hint" id="plabAutoEffortHint"></div>
          </div>
        </div>
        <div class="plab-field">
          <label for="plabAutoOpening">第一条开场消息（可选，空窗口首轮原样发送）</label>
          <textarea id="plabAutoOpening" class="plab-textarea" placeholder="例如：最近总觉得有点累，想随便聊点轻松的事。">${escapeHtml(ac.opening_message || '')}</textarea>
        </div>
        <div class="plab-field">
          <label for="plabAutoGuidance">聊天指导 / 想聊的话题</label>
          <textarea id="plabAutoGuidance" class="plab-textarea" placeholder="写下想自然聊到的话题、氛围或节奏要求，代聊 Agent 会围绕它自由展开对话">${escapeHtml(ac.guidance || '')}</textarea>
        </div>
        <div class="plab-field">
          <label for="plabAutoPrompt">代聊角色提示词（可选，留空用默认自然对话风格）</label>
          <textarea id="plabAutoPrompt" class="plab-textarea" placeholder="可自定义说话习惯或身份，不强制扮演任何固定角色">${escapeHtml(ac.agent_prompt || '')}</textarea>
        </div>
        ${hasHistory ? '<div class="plab-switch-row"><div class="plab-switch-text"><span>在已有记录基础上追加轮数</span><small>开启后将在当前已完成轮数后继续追加</small></div><input id="plabAutoAppend" type="checkbox" checked></div>' : ''}
      `;
      const footerHtml = `
        <button type="button" class="btn-cancel" data-plab-modal-cancel>取消</button>
        <button type="button" class="btn-save" data-plab-auto-start>开始自动试聊</button>
      `;
      openModal('自动试聊设置', bodyHtml, footerHtml);

      const modelSelect = modalBodyEl.querySelector('#plabAutoModel');
      const effortField = modalBodyEl.querySelector('[data-auto-cap="reasoning_effort"]');
      const effortSelect = modalBodyEl.querySelector('#plabAutoEffort');
      const effortHint = modalBodyEl.querySelector('#plabAutoEffortHint');
      function syncAutoCaps() {
        const caps = findModelCaps(modelSelect.value);
        const ok = !!(caps && caps.supports && caps.supports.reasoning_effort);
        effortField.classList.toggle('is-disabled', !ok);
        effortSelect.disabled = !ok;
        if (caps && caps.effort_capability && window.AionEffortUI) {
          const prevVal = effortSelect.dataset.initialized ? effortSelect.value : (ac.reasoning_effort || '');
          effortSelect.dataset.initialized = '1';
          window.AionEffortUI.renderSelect(effortSelect, caps.effort_capability, prevVal, {
            allowUnset: true,
            unsetLabel: '默认',
            hintEl: effortHint,
          });
        }
      }
      modelSelect.addEventListener('change', syncAutoCaps);
      syncAutoCaps();

      const startBtn = modalFooterEl.querySelector('[data-plab-auto-start]');
      startBtn.addEventListener('click', async () => {
        const payload = {
          agent_model_key: modelSelect.value,
          max_rounds: Number(modalBodyEl.querySelector('#plabAutoRounds').value) || 5,
          opening_message: modalBodyEl.querySelector('#plabAutoOpening').value.trim(),
          guidance: modalBodyEl.querySelector('#plabAutoGuidance').value.trim(),
          agent_prompt: modalBodyEl.querySelector('#plabAutoPrompt').value.trim(),
          append_rounds: !!(modalBodyEl.querySelector('#plabAutoAppend') && modalBodyEl.querySelector('#plabAutoAppend').checked),
        };
        if (!effortSelect.disabled && effortSelect.value) {
          payload.reasoning_effort = effortSelect.value;
        }
        startBtn.disabled = true;
        startBtn.textContent = '启动中…';
        try {
          await apiJson(`/windows/${encodeURIComponent(state.activeWindowId)}/auto-chat/start`, {
            method: 'POST',
            body: JSON.stringify(payload),
          });
          closeModal();
          await openWindow(state.activeWindowId);
          await refreshWindows();
          notify('后台自动试聊已启动');
        } catch (err) {
          notify(err.message || '启动失败');
          startBtn.disabled = false;
          startBtn.textContent = '开始自动试聊';
        }
      });
    }

    autoBarActionsEl.addEventListener('click', async (e) => {
      const btn = e.target.closest('[data-plab-auto-op]');
      if (!btn || !state.activeWindowId) return;
      const op = btn.getAttribute('data-plab-auto-op');
      try {
        if (op === 'pause') {
          await apiJson(`/windows/${encodeURIComponent(state.activeWindowId)}/auto-chat/pause`, { method: 'POST' });
          notify('已请求暂停，当前轮结束后停止');
        } else if (op === 'stop') {
          await apiJson(`/windows/${encodeURIComponent(state.activeWindowId)}/auto-chat/stop`, { method: 'POST' });
          notify('自动试聊已停止');
        } else if (op === 'resume') {
          await apiJson(`/windows/${encodeURIComponent(state.activeWindowId)}/auto-chat/resume`, {
            method: 'POST',
            body: JSON.stringify({}),
          });
          notify('自动试聊已继续');
        } else if (op === 'append') {
          const val = await askPrompt('要追加几轮自动试聊？（1~50）', '3');
          const rounds = Number(val);
          if (!rounds || rounds < 1) return;
          await apiJson(`/windows/${encodeURIComponent(state.activeWindowId)}/auto-chat/resume`, {
            method: 'POST',
            body: JSON.stringify({ additional_rounds: Math.min(50, Math.floor(rounds)) }),
          });
          notify(`已追加 ${Math.min(50, Math.floor(rounds))} 轮自动试聊`);
        } else if (op === 'setup') {
          await openAutoChatModal();
          return;
        }
        await openWindow(state.activeWindowId);
        await refreshWindows();
      } catch (err) {
        notify(err.message || '操作失败');
      }
    });

    branchBarEl.addEventListener('click', async (e) => {
      if (!state.activeWindow || !state.activeWindow.branch_meta) return;
      const jumpBtn = e.target.closest('[data-plab-jump-source]');
      if (jumpBtn) {
        const bm = state.activeWindow.branch_meta;
        exitLabView();
        if (typeof options.onJumpToFormalSource === 'function') {
          options.onJumpToFormalSource(bm);
        }
        return;
      }
      const letterBtn = e.target.closest('[data-plab-tt-letter]');
      if (letterBtn) {
        const hint = await askPrompt('邀请写一封「重逢来信」（可选留空，写好后将存入正式「寄往以后」信箱）', '');
        if (hint === null) return;
        letterBtn.disabled = true;
        const oldText = letterBtn.textContent;
        letterBtn.textContent = '寄信中…';
        try {
          const res = await apiJson(`/windows/${encodeURIComponent(state.activeWindowId)}/time-travel/letter`, {
            method: 'POST',
            body: JSON.stringify({ prompt_hint: String(hint || '').trim(), auto_run: true, background: true }),
          });
          notify(res.message || '已邀请写一封「重逢来信」，完成后将存入「寄往以后」信箱');
        } catch (err) {
          notify(err.message || '邀请写信失败');
        } finally {
          letterBtn.disabled = false;
          letterBtn.textContent = oldText;
        }
        return;
      }
      const reflowBtn = e.target.closest('[data-plab-tt-reflow]');
      if (reflowBtn) {
        const ok = await askConfirm('将本次时空旅行的新增重逢对话整理为正式记忆？（按实际发生时间记录，不进入自动压缩，可随时撤销）');
        if (!ok) return;
        reflowBtn.disabled = true;
        const oldText = reflowBtn.textContent;
        reflowBtn.textContent = '整理中…';
        try {
          const res = await apiJson(`/windows/${encodeURIComponent(state.activeWindowId)}/time-travel/reflow`, {
            method: 'POST',
            body: JSON.stringify({}),
          });
          if (res.window) state.activeWindow = res.window;
          renderBranchBar();
          await refreshWindows();
          notify(res.message || '记忆回流完成');
        } catch (err) {
          notify(err.message || '记忆回流失败');
        } finally {
          reflowBtn.disabled = false;
          reflowBtn.textContent = oldText;
        }
        return;
      }
      const revokeBtn = e.target.closest('[data-plab-tt-revoke]');
      if (revokeBtn) {
        const ok = await askConfirm('撤销本次时空旅行已回流的正式记忆？（聊天原文仍保留在时空旅行分支中）', { danger: true });
        if (!ok) return;
        revokeBtn.disabled = true;
        try {
          const res = await apiJson(`/windows/${encodeURIComponent(state.activeWindowId)}/time-travel/revoke-reflow`, {
            method: 'POST',
            body: JSON.stringify({}),
          });
          if (res.window) state.activeWindow = res.window;
          renderBranchBar();
          await refreshWindows();
          notify(res.message || '已撤销回流记忆');
        } catch (err) {
          notify(err.message || '撤销回流失败');
        } finally {
          revokeBtn.disabled = false;
        }
      }
    });

    window.addEventListener('aion:persona-lab-notice', (e) => {
      const detail = (e && e.detail) || {};
      if (!detail.window_id || detail.window_id !== state.activeWindowId || !detail.message) return;
      const incoming = detail.message;
      if (incoming.id && state.messages.some((m) => m.id === incoming.id)) return;
      state.messages.push(incoming);
      renderMessages(true);
    });

    const controller = {
      state,
      elements: {
        stageEl,
        popoverEl,
        autoBarEl,
        autoBarTextEl,
        autoBarActionsEl,
        modalBodyEl,
        modalFooterEl,
      },
      apiJson,
      openModal,
      closeModal,
      openWindow,
      syncActiveWindow,
      refreshWindows,
      renderHeader,
      renderMessages,
      renderWindowList,
      renderAutoBar,
      exitLabView,
      notify,
      loadBootstrap,
      onWindowOpened: (win) => renderAutoBar(win),
      openAutoChatModal,
      openBranchModal,
      runPendingReplyStream,
    };

    loadBootstrap().then(async () => {
      await refreshWindows();
      try {
        const params = new URLSearchParams(window.location.search || '');
        const openLabWin = (params.get('openLabWindow') || '').trim();
        if (openLabWin && state.windows.some((w) => w.id === openLabWin)) {
          setSidebarPaneOpen(true);
          await openWindow(openLabWin);
          params.delete('openLabWindow');
          const nextQs = params.toString();
          const nextUrl = window.location.pathname + (nextQs ? `?${nextQs}` : '') + (window.location.hash || '');
          window.history.replaceState({}, '', nextUrl);
        }
      } catch (_) {}
    });
    return controller;
  }

  root.PersonaLabUI = {
    init: createController,
    _helpers: {
      escapeHtml,
      formatUnknownMetric,
      formatSourceLabel,
      formatBranchTime,
      formatStatusLabel,
      parseSseBlock,
    },
  };
})(typeof window !== 'undefined' ? window : globalThis);
