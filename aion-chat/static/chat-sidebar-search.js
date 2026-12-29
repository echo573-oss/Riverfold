/* ==========================================================================
   共享侧栏搜索组件（私聊 chat.html 与聊天室 chatroom.html 共用）
   - 支持实时匹配对话/房间名称 + 服务端搜索聊天记录（全部 / 当前对话）
   - 中文输入法防误触、防抖 + 请求序号与 AbortController 竞态保护
   - 点击结果直接切换对话或滚动定位到对应消息
   ========================================================================== */
(function (root) {
  function escHtml(text) {
    return String(text || '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function buildSnippet(content, keyword) {
    const text = String(content || '').replace(/\s+/g, ' ').trim();
    if (!text) return '';
    const lower = text.toLocaleLowerCase();
    const needle = String(keyword || '').toLocaleLowerCase();
    const idx = needle ? lower.indexOf(needle) : -1;
    if (idx < 0) return text.length > 160 ? text.slice(0, 160) + '…' : text;
    const start = Math.max(0, idx - 42);
    const end = Math.min(text.length, idx + needle.length + 110);
    return `${start > 0 ? '…' : ''}${text.slice(start, end)}${end < text.length ? '…' : ''}`;
  }

  function highlightFirst(text, keyword) {
    const value = String(text || '');
    const needle = String(keyword || '');
    if (!needle) return escHtml(value);
    const idx = value.toLocaleLowerCase().indexOf(needle.toLocaleLowerCase());
    if (idx < 0) return escHtml(value);
    return (
      escHtml(value.slice(0, idx)) +
      '<mark>' +
      escHtml(value.slice(idx, idx + needle.length)) +
      '</mark>' +
      escHtml(value.slice(idx + needle.length))
    );
  }

  function formatTime(ts) {
    if (!ts) return '';
    const d = new Date(Number(ts) * 1000);
    if (Number.isNaN(d.getTime())) return '';
    const now = new Date();
    const pad = n => String(n).padStart(2, '0');
    const hhmm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    if (d.toDateString() === now.toDateString()) return hhmm;
    const md = `${d.getMonth() + 1}/${d.getDate()} ${hhmm}`;
    return d.getFullYear() === now.getFullYear() ? md : `${d.getFullYear()}/${md}`;
  }

  function matchTargets(items, keyword, limit = 6) {
    const needle = String(keyword || '').trim().toLocaleLowerCase();
    if (!needle || !Array.isArray(items)) return [];
    const matched = [];
    for (const item of items) {
      if (!item || !item.id) continue;
      const title = String(item.title || '').trim();
      if (!title) continue;
      if (title.toLocaleLowerCase().includes(needle)) {
        matched.push({
          id: String(item.id),
          title,
          msgCount: Number(item.msgCount || 0) || 0,
        });
        if (matched.length >= limit) break;
      }
    }
    return matched;
  }

  function buildSearchUrl({ keyword, source, scope, currentTargetId, limit = 60 }) {
    const params = new URLSearchParams();
    params.set('q', keyword);
    params.set('limit', String(limit));
    if (source) params.set('source', source);
    if (scope === 'current' && currentTargetId) {
      params.set('target_id', String(currentTargetId));
    }
    return `/api/search/messages?${params.toString()}`;
  }

  function create(config) {
    const opts = config || {};
    const doc = opts.document || root.document;
    const fetchImpl = opts.fetch || (typeof root.fetch === 'function' ? root.fetch.bind(root) : null);
    const debounceMs = Number.isFinite(opts.debounceMs) ? opts.debounceMs : 240;

    let overlayEl = null;
    let formEl = null;
    let inputEl = null;
    let clearBtnEl = null;
    let scopeAllBtn = null;
    let scopeCurrentBtn = null;
    let metaEl = null;
    let resultsEl = null;

    let scope = 'all';
    let isComposing = false;
    let debounceTimer = null;
    let reqSeq = 0;
    let activeAbort = null;
    let lastTriggerEl = null;
    let lastMessages = [];
    let lastTargets = [];

    function readContext() {
      const raw = typeof opts.getContext === 'function' ? opts.getContext() : {};
      return {
        source: raw?.source || 'aion_private',
        allLabel: raw?.allLabel || '全部对话',
        currentLabel: raw?.currentLabel || '当前对话',
        currentTargetId: raw?.currentTargetId ? String(raw.currentTargetId) : '',
        items: Array.isArray(raw?.items) ? raw.items : [],
      };
    }

    function ensureDom() {
      if (overlayEl || !doc || !doc.body) return;
      overlayEl = doc.createElement('div');
      overlayEl.className = 'sidebar-search-overlay';
      overlayEl.id = opts.id || 'sidebarSearchOverlay';
      overlayEl.setAttribute('role', 'dialog');
      overlayEl.setAttribute('aria-modal', 'true');
      overlayEl.setAttribute('aria-label', '搜索对话与聊天记录');
      overlayEl.innerHTML = `
        <div class="sidebar-search-panel">
          <form class="sidebar-search-head" novalidate>
            <div class="sidebar-search-field">
              <svg class="sidebar-search-field-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
                <circle cx="11" cy="11" r="7"></circle>
                <path d="m20 20-3.8-3.8"></path>
              </svg>
              <input class="sidebar-search-input" type="search" maxlength="80" autocomplete="off" enterkeyhint="search" placeholder="搜索对话名称或聊天记录">
              <button type="button" class="sidebar-search-clear" aria-label="清空搜索" hidden>×</button>
            </div>
            <button type="button" class="sidebar-search-close" aria-label="关闭搜索">取消</button>
          </form>
          <div class="sidebar-search-scopes" role="group" aria-label="搜索范围">
            <button type="button" class="sidebar-search-scope active" data-search-scope="all" aria-pressed="true">全部对话</button>
            <button type="button" class="sidebar-search-scope" data-search-scope="current" aria-pressed="false">当前对话</button>
          </div>
          <div class="sidebar-search-meta" role="status">输入关键词搜索对话名称或聊天记录</div>
          <div class="sidebar-search-results"></div>
        </div>
      `;
      doc.body.appendChild(overlayEl);

      formEl = overlayEl.querySelector('.sidebar-search-head');
      inputEl = overlayEl.querySelector('.sidebar-search-input');
      clearBtnEl = overlayEl.querySelector('.sidebar-search-clear');
      scopeAllBtn = overlayEl.querySelector('[data-search-scope="all"]');
      scopeCurrentBtn = overlayEl.querySelector('[data-search-scope="current"]');
      metaEl = overlayEl.querySelector('.sidebar-search-meta');
      resultsEl = overlayEl.querySelector('.sidebar-search-results');

      const closeBtn = overlayEl.querySelector('.sidebar-search-close');
      closeBtn?.addEventListener('click', () => close());

      overlayEl.addEventListener('click', e => {
        if (e.target === overlayEl) close();
      });

      clearBtnEl?.addEventListener('click', () => {
        if (!inputEl) return;
        inputEl.value = '';
        syncClearButton();
        cancelPending();
        renderIdle();
        inputEl.focus();
      });

      formEl?.addEventListener('submit', e => {
        e.preventDefault();
        if (isComposing) return;
        runSearch();
      });

      inputEl?.addEventListener('compositionstart', () => {
        isComposing = true;
      });
      inputEl?.addEventListener('compositionend', () => {
        isComposing = false;
        scheduleSearch();
      });
      inputEl?.addEventListener('input', () => {
        syncClearButton();
        if (!isComposing) scheduleSearch();
      });
      inputEl?.addEventListener('keydown', e => {
        if (e.key === 'Enter' && !e.isComposing && !isComposing) {
          e.preventDefault();
          runSearch();
        }
      });

      overlayEl.querySelector('.sidebar-search-scopes')?.addEventListener('click', e => {
        const btn = e.target?.closest?.('[data-search-scope]');
        if (!btn || btn.disabled) return;
        const nextScope = btn.dataset.searchScope === 'current' ? 'current' : 'all';
        if (nextScope === scope) return;
        scope = nextScope;
        syncScopes(readContext());
        if ((inputEl?.value || '').trim()) {
          runSearch();
        } else {
          renderIdle();
        }
      });

      resultsEl?.addEventListener('click', async e => {
        const targetBtn = e.target?.closest?.('[data-search-target-idx]');
        if (targetBtn) {
          const item = lastTargets[Number(targetBtn.dataset.searchTargetIdx)];
          if (!item) return;
          close({ restoreFocus: false });
          if (typeof opts.onSelectTarget === 'function') {
            await opts.onSelectTarget(item.id, item);
          }
          return;
        }
        const msgBtn = e.target?.closest?.('[data-search-msg-idx]');
        if (msgBtn) {
          const item = lastMessages[Number(msgBtn.dataset.searchMsgIdx)];
          if (!item) return;
          close({ restoreFocus: false });
          if (typeof opts.onSelectMessage === 'function') {
            await opts.onSelectMessage(item);
          }
        }
      });

      doc.addEventListener('keydown', e => {
        if (e.key === 'Escape' && isOpen()) {
          e.preventDefault();
          close();
        }
      });
    }

    function syncClearButton() {
      if (!clearBtnEl || !inputEl) return;
      clearBtnEl.hidden = !inputEl.value;
    }

    function syncScopes(ctx) {
      if (!scopeAllBtn || !scopeCurrentBtn) return;
      scopeAllBtn.textContent = ctx.allLabel;
      scopeCurrentBtn.textContent = ctx.currentLabel;
      const hasCurrent = Boolean(ctx.currentTargetId);
      scopeCurrentBtn.hidden = !hasCurrent;
      scopeCurrentBtn.disabled = !hasCurrent;
      if (!hasCurrent && scope === 'current') scope = 'all';

      scopeAllBtn.classList.toggle('active', scope === 'all');
      scopeAllBtn.setAttribute('aria-pressed', scope === 'all' ? 'true' : 'false');
      scopeCurrentBtn.classList.toggle('active', scope === 'current');
      scopeCurrentBtn.setAttribute('aria-pressed', scope === 'current' ? 'true' : 'false');
    }

    function cancelPending() {
      if (debounceTimer) {
        clearTimeout(debounceTimer);
        debounceTimer = null;
      }
      if (activeAbort) {
        try { activeAbort.abort(); } catch (_) {}
        activeAbort = null;
      }
      reqSeq += 1;
    }

    function renderIdle() {
      lastTargets = [];
      lastMessages = [];
      const ctx = readContext();
      if (metaEl) {
        metaEl.textContent = scope === 'current'
          ? `输入关键词搜索${ctx.currentLabel}中的聊天记录`
          : `输入关键词搜索${ctx.allLabel}名称或聊天记录`;
      }
      if (resultsEl) resultsEl.innerHTML = '';
    }

    function renderResults(keyword, targets, messages, loadingMessages) {
      if (!resultsEl) return;
      lastTargets = targets;
      lastMessages = messages;
      const sections = [];

      if (targets.length) {
        const rows = targets.map((t, idx) => `
          <button type="button" class="sidebar-search-item sidebar-search-conv" data-search-target-idx="${idx}">
            <span class="ssi-conv-title">${highlightFirst(t.title, keyword)}</span>
            ${t.msgCount ? `<span class="ssi-conv-count">${t.msgCount} 条</span>` : ''}
          </button>
        `).join('');
        sections.push(`<div class="sidebar-search-group"><div class="sidebar-search-group-title">相关对话</div>${rows}</div>`);
      }

      if (messages.length) {
        const showTitle = scope !== 'current';
        const rows = messages.map((m, idx) => {
          const snippet = buildSnippet(m.content || '', keyword);
          const convTitle = m.target_title || '';
          const speaker = m.speaker_name || '';
          const heading = showTitle && convTitle ? `${convTitle} · ${speaker}` : (speaker || convTitle);
          return `
            <button type="button" class="sidebar-search-item" data-search-msg-idx="${idx}">
              <div class="ssi-head">
                <span class="ssi-title">${escHtml(heading)}</span>
                <span class="ssi-time">${escHtml(formatTime(m.created_at))}</span>
              </div>
              <div class="ssi-snippet">${highlightFirst(snippet, keyword)}</div>
            </button>
          `;
        }).join('');
        const header = targets.length ? '<div class="sidebar-search-group-title">聊天记录</div>' : '';
        sections.push(`<div class="sidebar-search-group">${header}${rows}</div>`);
      }

      if (!sections.length && !loadingMessages) {
        resultsEl.innerHTML = '<div class="sidebar-search-empty">没有找到相关内容</div>';
        return;
      }
      resultsEl.innerHTML = sections.join('');
    }

    function scheduleSearch() {
      if (debounceTimer) clearTimeout(debounceTimer);
      const keyword = (inputEl?.value || '').trim();
      if (!keyword) {
        cancelPending();
        renderIdle();
        return;
      }
      // 先即时展示命中的对话名称，减少等待感
      const ctx = readContext();
      const targets = scope === 'all' ? matchTargets(ctx.items, keyword) : [];
      if (targets.length) {
        renderResults(keyword, targets, [], true);
        if (metaEl) metaEl.textContent = '正在搜索聊天记录…';
      }
      debounceTimer = setTimeout(() => {
        debounceTimer = null;
        runSearch();
      }, debounceMs);
    }

    async function runSearch() {
      if (!inputEl) return;
      const keyword = inputEl.value.trim();
      if (!keyword) {
        cancelPending();
        renderIdle();
        return;
      }
      cancelPending();
      const seq = reqSeq;
      const ctx = readContext();
      syncScopes(ctx);
      const targets = scope === 'all' ? matchTargets(ctx.items, keyword) : [];
      if (metaEl) metaEl.textContent = '搜索中…';
      if (targets.length) renderResults(keyword, targets, [], true);

      if (!fetchImpl) {
        if (metaEl) metaEl.textContent = '当前环境无法搜索';
        return;
      }

      let signal;
      if (typeof root.AbortController === 'function') {
        activeAbort = new root.AbortController();
        signal = activeAbort.signal;
      }

      const url = buildSearchUrl({
        keyword,
        source: ctx.source,
        scope,
        currentTargetId: ctx.currentTargetId,
        limit: 60,
      });

      try {
        const res = await fetchImpl(url, signal ? { signal } : undefined);
        if (seq !== reqSeq) return;
        if (!res || !res.ok) throw new Error(`HTTP ${res?.status || 'ERR'}`);
        const data = await res.json();
        if (seq !== reqSeq) return;
        const messages = Array.isArray(data?.items) ? data.items : [];
        if (metaEl) {
          if (targets.length && messages.length) {
            metaEl.textContent = `找到 ${targets.length} 个对话、${messages.length} 条聊天记录`;
          } else if (messages.length) {
            metaEl.textContent = `找到 ${messages.length} 条聊天记录，点击可跳转`;
          } else if (targets.length) {
            metaEl.textContent = `找到 ${targets.length} 个相关对话`;
          } else {
            metaEl.textContent = '没有找到相关内容';
          }
        }
        renderResults(keyword, targets, messages, false);
      } catch (err) {
        if (seq !== reqSeq || err?.name === 'AbortError') return;
        console.error('侧栏搜索失败:', err);
        if (metaEl) metaEl.textContent = targets.length ? `找到 ${targets.length} 个相关对话（聊天记录搜索失败）` : '搜索失败，请稍后重试';
        renderResults(keyword, targets, [], false);
      }
    }

    function open(openOpts) {
      ensureDom();
      if (!overlayEl) return;
      lastTriggerEl = openOpts?.trigger || doc.activeElement || null;
      const ctx = readContext();
      if (openOpts?.scope === 'current' && ctx.currentTargetId) {
        scope = 'current';
      } else if (openOpts?.scope === 'all') {
        scope = 'all';
      }
      syncScopes(ctx);
      overlayEl.classList.add('show');
      if (typeof opts.onOpen === 'function') opts.onOpen();
      if (inputEl) {
        syncClearButton();
        if (inputEl.value.trim()) {
          runSearch();
        } else {
          renderIdle();
        }
        setTimeout(() => {
          inputEl?.focus();
          if (inputEl?.value) inputEl.select?.();
        }, 0);
      }
    }

    function close(closeOpts) {
      if (!overlayEl || !overlayEl.classList.contains('show')) return false;
      cancelPending();
      overlayEl.classList.remove('show');
      if (typeof opts.onClose === 'function') opts.onClose();
      if (closeOpts?.restoreFocus !== false && lastTriggerEl && typeof lastTriggerEl.focus === 'function') {
        try { lastTriggerEl.focus(); } catch (_) {}
      }
      return true;
    }

    function isOpen() {
      return Boolean(overlayEl && overlayEl.classList.contains('show'));
    }

    function toggle(openOpts) {
      if (isOpen()) {
        close();
        return false;
      }
      open(openOpts);
      return true;
    }

    function destroy() {
      cancelPending();
      overlayEl?.remove();
      overlayEl = null;
    }

    return { open, close, isOpen, toggle, search: runSearch, destroy };
  }

  const api = {
    create,
    escHtml,
    buildSnippet,
    highlightFirst,
    formatTime,
    matchTargets,
    buildSearchUrl,
  };

  if (typeof module === 'object' && module.exports) {
    module.exports = api;
  } else {
    root.AionSidebarSearch = api;
  }
})(typeof window !== 'undefined' ? window : globalThis);
