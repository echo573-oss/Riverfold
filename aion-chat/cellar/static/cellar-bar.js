/* 聊天内按需可折叠「不知归」酒桌互动组件（参考 rps.js 极薄 bind 模式，完全独立于猜拳） */
(() => {
  let binding = null;
  let activeSession = null;
  let drinks = [];
  let enabled = true;
  let expanded = false;
  let busy = false;
  let refreshSeq = 0;

  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));

  const ctx = () => binding?.getContext?.() || null;

  const sameSpace = (session, current = ctx()) => (
    !!session && !!current?.space_id
    && session.space_type === current.space_type
    && session.space_id === current.space_id
  );

  async function api(path, options = {}) {
    const res = await fetch('/api/cellar' + path, {
      cache: 'no-store',
      ...options,
      headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '酒窖操作失败');
    return data;
  }

  async function ensureDrinksLoaded() {
    if (drinks.length) return;
    try {
      const data = await api('/drinks');
      enabled = data.enabled !== false;
      drinks = Array.isArray(data.drinks) ? data.drinks : [];
    } catch {
      // 忽略首次拉取失败，不阻塞聊天页面
    }
  }

  function drinkOptionsHtml(selectedId = '') {
    return drinks.map(d => {
      const tag = d.std_units < 0 ? `醒酒 ${d.std_units}` : d.std_units > 0 ? `+${d.std_units}` : '无酒精';
      return `<option value="${esc(d.id)}" ${d.id === selectedId ? 'selected' : ''}>${esc(d.name)} (${tag})</option>`;
    }).join('');
  }

  function render() {
    const host = binding?.host;
    if (!host) return;
    if (!enabled || !activeSession || activeSession.status !== 'active' || !sameSpace(activeSession)) {
      host.innerHTML = '';
      return;
    }

    const briefParts = activeSession.cups.map(c => {
      const d = c.current_drink_name || (c.offered_drink_name ? `待饮 ${c.offered_drink_name}` : '空杯');
      const tier = c.intoxication && !c.intoxication.is_sober ? `·${c.intoxication.tier_label}` : '';
      return `${c.name}:${d}${tier}`;
    });

    const cupsHtml = activeSession.cups.map(c => {
      const tier = c.intoxication ? `${c.intoxication.tier_label} ${c.intoxication.level.toFixed(1)}` : (c.in_seat ? '在席' : '已离席');
      const drinkLine = c.current_drink_name ? `${c.current_drink_name}（${c.drinks_count}杯）` : '空杯';
      const offerLine = c.offered_drink_name ? `<div class="cellar-bar-cup-drink">待回应：${esc(c.offered_by_name)} 递来「${esc(c.offered_drink_name)}」</div>` : '';
      return `
        <div class="cellar-bar-cup">
          <div class="cellar-bar-cup-head">
            <span>${esc(c.name)}${c.in_seat ? '' : '(离席)'}</span>
            <span class="cellar-bar-cup-tier">${esc(tier)}</span>
          </div>
          <div class="cellar-bar-cup-drink">${esc(drinkLine)}</div>
          ${offerLine}
        </div>`;
    }).join('');

    const inSeatResidents = activeSession.cups.filter(c => c.actor_id !== 'user' && c.in_seat);
    const userCup = activeSession.cups.find(c => c.actor_id === 'user');
    const residentTargetOpts = inSeatResidents.map(c => `<option value="${esc(c.actor_id)}">${esc(c.name)}</option>`).join('');

    host.innerHTML = `
      <div class="cellar-bar" data-cellar-session="${esc(activeSession.id)}">
        <div class="cellar-bar-summary">
          <button type="button" class="cellar-bar-toggle" data-cellar-toggle aria-expanded="${expanded ? 'true' : 'false'}">
            <span class="cellar-bar-title">🍷 不知归</span>
            <span class="cellar-bar-brief">${esc(briefParts.join(' / '))}</span>
          </button>
          <div class="cellar-bar-mini-actions">
            <button type="button" class="cellar-bar-btn" data-cellar-toggle>${expanded ? '收起' : '展开'}</button>
            <button type="button" class="cellar-bar-btn cellar-bar-btn-danger" data-cellar-end ${busy ? 'disabled' : ''}>散场</button>
          </div>
        </div>
        <div class="cellar-bar-body" ${expanded ? '' : 'hidden'}>
          <div class="cellar-bar-cups">${cupsHtml}</div>
          ${userCup?.in_seat ? `
          <div class="cellar-bar-controls">
            <select data-cellar-my-drink aria-label="给自己的杯子选饮品">${drinkOptionsHtml(userCup.current_drink_id)}</select>
            <input data-cellar-my-custom maxlength="60" placeholder="或手写桃汁/热水">
            <button type="button" class="cellar-bar-btn cellar-bar-btn-primary" data-cellar-my-pour ${busy ? 'disabled' : ''}>倒一杯</button>
            ${userCup.current_drink_name ? `<button type="button" class="cellar-bar-btn" data-cellar-my-refill ${busy ? 'disabled' : ''}>续杯</button>` : ''}
          </div>` : ''}
          ${userCup?.in_seat && inSeatResidents.length ? `
          <div class="cellar-bar-controls">
            <select data-cellar-target aria-label="选择同桌">${residentTargetOpts}</select>
            <select data-cellar-offer-drink aria-label="选择饮品">${drinkOptionsHtml()}</select>
            <button type="button" class="cellar-bar-btn" data-cellar-offer ${busy ? 'disabled' : ''}>点给 Ta</button>
            <button type="button" class="cellar-bar-btn" data-cellar-toast ${busy ? 'disabled' : ''}>碰杯</button>
          </div>` : ''}
          <div class="cellar-bar-controls">
            ${userCup?.in_seat
              ? `<button type="button" class="cellar-bar-btn" data-cellar-seat-toggle="leave" ${busy ? 'disabled' : ''}>我先离席</button>`
              : `<button type="button" class="cellar-bar-btn cellar-bar-btn-primary" data-cellar-seat-toggle="join" ${busy ? 'disabled' : ''}>回到席上</button>`}
            <a class="cellar-bar-btn" href="/cellar" target="_self">打开酒窖页</a>
          </div>
        </div>
      </div>`;
  }

  async function refresh() {
    const current = ctx();
    const seq = ++refreshSeq;
    if (!current?.space_type || !current?.space_id) {
      activeSession = null;
      render();
      return;
    }
    try {
      const data = await api(`/sessions/active?space_type=${encodeURIComponent(current.space_type)}&space_id=${encodeURIComponent(current.space_id)}`);
      if (seq !== refreshSeq) return;
      enabled = data.enabled !== false;
      activeSession = data.session || null;
      if (activeSession) await ensureDrinksLoaded();
      render();
    } catch {
      // 模块不可用或停用时静默隐藏，绝不干扰正常聊天
      activeSession = null;
      render();
    }
  }

  async function openOrStart() {
    const current = ctx();
    if (!current?.space_type || !current?.space_id) {
      binding?.onNotify?.('请先打开一个聊天窗口');
      return;
    }
    if (activeSession && activeSession.status === 'active' && sameSpace(activeSession, current)) {
      expanded = !expanded;
      await ensureDrinksLoaded();
      render();
      return;
    }
    busy = true;
    try {
      await ensureDrinksLoaded();
      if (!enabled) {
        binding?.onNotify?.('不知归酒窖当前已停用，可在「工具与能力」中开启');
        return;
      }
      const mode = current.space_type === 'private_chat'
        ? 'duo_user_aion'
        : current.space_type === 'chatroom_direct'
          ? 'duo_user_lumi'
          : 'trio';
      const data = await api('/sessions', {
        method: 'POST',
        body: JSON.stringify({
          mode,
          space_type: current.space_type,
          space_id: current.space_id,
        }),
      });
      activeSession = data.session;
      expanded = true;
      render();
      binding?.onNotify?.('酒桌已摆好，继续在这里聊天小酌吧');
    } catch (err) {
      binding?.onNotify?.(err.message);
    } finally {
      busy = false;
      render();
    }
  }

  async function handleHostClick(event) {
    const host = binding?.host;
    if (!host || !activeSession) return;
    if (event.target.closest('[data-cellar-toggle]')) {
      expanded = !expanded;
      if (expanded) await ensureDrinksLoaded();
      render();
      return;
    }
    if (busy) return;
    const sid = activeSession.id;

    const runAction = async (fn, okMsg) => {
      busy = true;
      render();
      try {
        const res = await fn();
        if (res?.session) activeSession = res.session;
        if (okMsg) binding?.onNotify?.(okMsg);
      } catch (err) {
        binding?.onNotify?.(err.message);
      } finally {
        busy = false;
        render();
      }
    };

    if (event.target.closest('[data-cellar-my-pour]')) {
      const drinkId = host.querySelector('[data-cellar-my-drink]')?.value || '';
      const custom = host.querySelector('[data-cellar-my-custom]')?.value?.trim() || '';
      await runAction(() => api(`/sessions/${encodeURIComponent(sid)}/drink`, {
        method: 'POST',
        body: JSON.stringify(custom ? { actor_id: 'user', custom_drink_name: custom } : { actor_id: 'user', drink_id: drinkId }),
      }), '已给自己满上');
      return;
    }
    if (event.target.closest('[data-cellar-my-refill]')) {
      await runAction(() => api(`/sessions/${encodeURIComponent(sid)}/drink`, {
        method: 'POST',
        body: JSON.stringify({ actor_id: 'user', event_type: 'refill' }),
      }), '已续杯');
      return;
    }
    if (event.target.closest('[data-cellar-offer]')) {
      const target = host.querySelector('[data-cellar-target]')?.value || '';
      const drinkId = host.querySelector('[data-cellar-offer-drink]')?.value || '';
      await runAction(() => api(`/sessions/${encodeURIComponent(sid)}/offer`, {
        method: 'POST',
        body: JSON.stringify({ target_actor: target, drink_id: drinkId }),
      }), '已把这杯酒放过去，喝不喝由对方决定');
      return;
    }
    if (event.target.closest('[data-cellar-toast]')) {
      const target = host.querySelector('[data-cellar-target]')?.value || '';
      await runAction(() => api(`/sessions/${encodeURIComponent(sid)}/toast`, {
        method: 'POST',
        body: JSON.stringify({ actor_id: 'user', target_actor: target }),
      }), '碰杯！');
      return;
    }
    const seatToggle = event.target.closest('[data-cellar-seat-toggle]');
    if (seatToggle) {
      const action = seatToggle.dataset.cellarSeatToggle;
      await runAction(() => api(`/sessions/${encodeURIComponent(sid)}/${action}`, {
        method: 'POST',
        body: JSON.stringify({ actor_id: 'user' }),
      }), action === 'leave' ? '已暂时离席' : '已回到酒桌');
      return;
    }
    if (event.target.closest('[data-cellar-end]')) {
      const ok = typeof window.aionConfirm === 'function'
        ? await window.aionConfirm('确定散场收起酒桌吗？聊天记录与居民尚未消退的酒意会继续保留。')
        : true;
      if (!ok) return;
      await runAction(() => api(`/sessions/${encodeURIComponent(sid)}/end`, {
        method: 'POST',
        body: '{}',
      }), '酒局已散场');
      expanded = false;
      activeSession = null;
      render();
    }
  }

  window.AionCellarBar = {
    bind(options) {
      binding = options;
      const form = options.host?.closest('form, .input-area');
      if (form && typeof ResizeObserver !== 'undefined') {
        new ResizeObserver(() => {
          form.parentElement?.style.setProperty('--cellar-composer-height', form.getBoundingClientRect().height + 'px');
        }).observe(form);
      }
      options.host?.addEventListener('click', handleHostClick);
      window.addEventListener('focus', refresh);
    },
    openOrStart,
    refresh,
    onUpdate(payload) {
      if (payload?.drinks_changed) {
        drinks = [];
      }
      const sess = payload?.session;
      if (sess && sameSpace(sess)) {
        activeSession = sess.status === 'active' ? sess : null;
        if (activeSession) {
          ensureDrinksLoaded().then(render);
        } else {
          expanded = false;
          render();
        }
        return;
      }
      if (activeSession && sess?.id === activeSession.id && sess.status !== 'active') {
        activeSession = null;
        expanded = false;
        render();
        return;
      }
      if (payload?.actor_updated && activeSession) {
        refresh();
      }
    },
    stripCommands(text) {
      return String(text || '')
        .replace(/\[\s*CELLAR_PROFILE_UPDATE\s*\][\s\S]*?(?:\[\s*\/\s*CELLAR_PROFILE_UPDATE\s*\]|$)/gi, '')
        .replace(/\[\s*CELLAR_PROFILE_READ\s*\]/gi, '')
        .replace(/\[\s*CELLAR\s*[：:][^\]]*(?:\]|$)/gi, '');
    },
  };
})();
