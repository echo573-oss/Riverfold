/* 不知归酒窖独立页面逻辑 */
(() => {
  const CATEGORY_LABELS = {
    all: '全部',
    spirits: '烈酒',
    wine: '葡萄酒',
    fruit_wine: '果酒',
    beer_sake: '啤清',
    cocktail: '调酒',
    non_alcoholic: '无酒精',
    sober_aid: '醒酒',
  };

  const MODE_LABELS = {
    solo: '独自小酌',
    duo_user_aion: '知 + 岚',
    duo_user_lumi: '知 + Lumi',
    duo_ai_only: '岚 + Lumi 对饮',
    trio: '知 + 岚 + Lumi',
    custom: '自由酒局',
  };

  let state = {
    enabled: true,
    names: { user: '知', aion: '岚', connor: 'Lumi' },
    drinks: [],
    residents: [],
    active_sessions: [],
    recent_sessions: [],
    spaces: { private_chats: [], direct_rooms: [], group_rooms: [] },
    activeTab: 'table',
    categoryFilter: 'all',
  };

  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));

  const toast = msg => {
    if (typeof window.showToast === 'function') window.showToast(msg);
  };

  const formatTime = ts => {
    if (!ts) return '';
    const d = new Date(Number(ts) * 1000);
    return `${d.getMonth() + 1}/${d.getDate()} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
  };

  async function api(path, options = {}) {
    const res = await fetch('/api/cellar' + path, {
      cache: 'no-store',
      ...options,
      headers: options.body instanceof FormData
        ? (options.headers || {})
        : { 'Content-Type': 'application/json', ...(options.headers || {}) },
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(typeof data.detail === 'string' ? data.detail : '操作失败，请稍后重试');
    }
    return data;
  }

  async function loadAll() {
    try {
      const [overview, spaces] = await Promise.all([api('/overview'), api('/spaces')]);
      state = {
        ...state,
        ...overview,
        spaces,
      };
      render();
    } catch (err) {
      toast(err.message);
    }
  }

  function render() {
    const banner = document.getElementById('cellarDisabledBanner');
    if (banner) banner.hidden = !!state.enabled;
    document.getElementById('openStartModalBtn').disabled = !state.enabled;
    document.getElementById('openNewDrinkBtn').disabled = !state.enabled;

    renderActiveSessions();
    renderDrinks();
    renderResidents();
    renderHistorySessions();
  }

  function formatEventLine(ev) {
    const who = ev.actor_name || ev.actor_id;
    const target = ev.target_name || ev.target_actor_id;
    const drink = ev.drink_name || '';
    const t = formatTime(ev.created_at);
    switch (ev.event_type) {
      case 'start': return `${t} · 开启酒局「${ev.note || ''}」`;
      case 'offer': return `${t} · ${who} 给 ${target} 点了一杯 ${drink}`;
      case 'drink': return `${t} · ${who} 喝了一杯 ${drink}`;
      case 'swap': return `${t} · ${who} 换了一杯 ${drink}`;
      case 'refill': return `${t} · ${who} 续了一杯 ${drink}`;
      case 'decline': return `${t} · ${who} 婉拒了 ${drink || '递来的酒'}${ev.note ? `（${ev.note}）` : ''}`;
      case 'toast': return `${t} · ${who} 与 ${target || '大家'} 碰杯`;
      case 'sober': return `${t} · ${who} 喝了 ${drink || '醒酒饮品'} 醒酒`;
      case 'admin_sober': return `${t} · ${ev.note || '主人调整虚拟状态为清醒'}`;
      case 'join': return `${t} · ${who} 入席`;
      case 'leave': return `${t} · ${who} 提前离席`;
      case 'end': return `${t} · 散场`;
      default: return `${t} · ${who} ${ev.event_type}`;
    }
  }

  function drinkOptionsHtml(selectedId = '') {
    return state.drinks.map(d => {
      const tag = d.std_units < 0 ? `醒酒 ${d.std_units}` : d.std_units > 0 ? `+${d.std_units}杯` : '无酒精';
      return `<option value="${esc(d.id)}" ${d.id === selectedId ? 'selected' : ''}>${esc(d.name)}（${tag}）</option>`;
    }).join('');
  }

  function renderActiveSessions() {
    const host = document.getElementById('activeSessionsList');
    if (!state.active_sessions.length) {
      host.innerHTML = `<div class="list-empty">酒窖此刻安静着。点击上方「开启酒局」，或在任意私聊/群聊的「＋」菜单里直接开一局。</div>`;
      return;
    }

    host.innerHTML = state.active_sessions.map(session => {
      const isPrivate = session.privacy_mode && session.privacy_mode !== 'public';
      const cupsHtml = session.cups.map(cup => {
        const intox = cup.intoxication;
        const badge = intox
          ? `<span class="cellar-badge">${esc(intox.tier_label)} · ${intox.level.toFixed(1)}</span>`
          : `<span class="cellar-badge cellar-badge-muted">${cup.in_seat ? '在席' : '已离席'}</span>`;
        const currentLine = isPrivate
          ? '闭门对饮中，细节保密'
          : (cup.current_drink_name
            ? `当前杯中：${esc(cup.current_drink_name)}（共 ${cup.drinks_count} 杯）`
            : '当前空杯');
        const offeredLine = (!isPrivate && cup.offered_drink_name)
          ? `<div class="cellar-offer-note">${esc(cup.offered_by_name)} 递来一杯「${esc(cup.offered_drink_name)}」，等待回应</div>`
          : '';
        const seatAction = cup.actor_id === 'user'
          ? (cup.in_seat
            ? `<button type="button" class="cellar-btn" data-seat-leave="${esc(session.id)}" data-actor="user" ${!state.enabled ? 'disabled' : ''}>暂时离席</button>`
            : `<button type="button" class="cellar-btn cellar-btn-primary" data-seat-join="${esc(session.id)}" data-actor="user" ${!state.enabled ? 'disabled' : ''}>回到席上</button>`)
          : (cup.in_seat
            ? `<button type="button" class="cellar-btn" data-seat-leave="${esc(session.id)}" data-actor="${esc(cup.actor_id)}" ${!state.enabled ? 'disabled' : ''}>离席</button>`
            : `<button type="button" class="cellar-btn" data-seat-join="${esc(session.id)}" data-actor="${esc(cup.actor_id)}" ${!state.enabled ? 'disabled' : ''}>请回席上</button>`);
        return `
          <div class="cellar-cup-box">
            <div class="cellar-cup-top">
              <span class="cellar-cup-name">${esc(cup.name)}${cup.in_seat ? '' : '（已离席）'}</span>
              ${badge}
            </div>
            <p class="cellar-cup-line">${currentLine}</p>
            ${offeredLine}
            <div class="cellar-actions-row">${seatAction}</div>
          </div>`;
      }).join('');

      const inSeatResidents = session.cups.filter(c => c.actor_id !== 'user' && c.in_seat);
      const userCup = session.cups.find(c => c.actor_id === 'user' && c.in_seat);
      const eventsHtml = (session.events || []).slice(-8).map(ev => `<li>${esc(formatEventLine(ev))}</li>`).join('');

      const userDrinkControls = userCup ? `
        <div class="cellar-inline-bar">
          <select class="form-input" data-user-drink-select="${esc(session.id)}" aria-label="给自己的杯子选饮品">
            ${drinkOptionsHtml(userCup.current_drink_id)}
          </select>
          <input class="form-input" data-user-custom-drink="${esc(session.id)}" maxlength="60" placeholder="或手写饮品，如桃汁/温水">
          <button type="button" class="cellar-btn cellar-btn-primary" data-user-drink-btn="${esc(session.id)}" ${!state.enabled ? 'disabled' : ''}>自己倒一杯</button>
          ${userCup.current_drink_name ? `<button type="button" class="cellar-btn" data-user-refill-btn="${esc(session.id)}" ${!state.enabled ? 'disabled' : ''}>续杯</button>` : ''}
        </div>` : '';

      const offerControls = (userCup && inSeatResidents.length) ? `
        <div class="cellar-inline-bar">
          <select class="form-input" data-offer-target="${esc(session.id)}" aria-label="选择点酒对象">
            ${inSeatResidents.map(c => `<option value="${esc(c.actor_id)}">${esc(c.name)}</option>`).join('')}
          </select>
          <select class="form-input" data-offer-drink="${esc(session.id)}" aria-label="选择递出的饮品">
            ${drinkOptionsHtml()}
          </select>
          <button type="button" class="cellar-btn" data-offer-btn="${esc(session.id)}" ${!state.enabled ? 'disabled' : ''}>点一杯递过去</button>
          <button type="button" class="cellar-btn" data-toast-btn="${esc(session.id)}" ${!state.enabled ? 'disabled' : ''}>碰杯</button>
        </div>` : '';

      const linkBtn = session.space_url
        ? `<a class="cellar-btn cellar-btn-primary" href="${esc(session.space_url)}">回到对应聊天</a>`
        : '';

      return `
        <article class="cellar-card" data-session-id="${esc(session.id)}">
          <div class="cellar-card-head">
            <div>
              <h3 class="cellar-card-title">${esc(session.title)}</h3>
              <p class="cellar-card-meta">${esc(MODE_LABELS[session.mode] || session.mode)} · 开始于 ${formatTime(session.started_at)}</p>
            </div>
            <span class="cellar-badge">进行中</span>
          </div>
          <div class="cellar-cups-row">${cupsHtml}</div>
          ${userDrinkControls}
          ${offerControls}
          ${eventsHtml ? `<ul class="cellar-events-list">${eventsHtml}</ul>` : ''}
          <div class="cellar-actions-row">
            ${linkBtn}
            <button type="button" class="cellar-btn cellar-btn-danger" data-end-session="${esc(session.id)}" ${!state.enabled ? 'disabled' : ''}>散场</button>
          </div>
        </article>`;
    }).join('');
  }

  function renderDrinks() {
    const filterHost = document.getElementById('drinkCategoryFilters');
    filterHost.innerHTML = Object.entries(CATEGORY_LABELS).map(([key, label]) => `
      <button type="button" class="cellar-chip ${state.categoryFilter === key ? 'active' : ''}" data-cat="${key}">${label}</button>
    `).join('');

    const list = state.categoryFilter === 'all'
      ? state.drinks
      : state.drinks.filter(d => d.category === state.categoryFilter);
    const grid = document.getElementById('drinksGrid');
    if (!list.length) {
      grid.innerHTML = `<div class="list-empty">这一分类下暂时还没有饮品。</div>`;
      return;
    }

    grid.innerHTML = list.map(d => {
      const thumb = d.image_url
        ? `<img class="cellar-drink-thumb" src="${esc(d.image_url)}" alt="${esc(d.name)}">`
        : `<div class="cellar-drink-thumb" aria-hidden="true">${d.std_units < 0 ? '🍵' : d.is_alcoholic ? '🥃' : '🍑'}</div>`;
      const metaParts = [
        CATEGORY_LABELS[d.category] || d.category,
        d.is_alcoholic ? `${d.abv}%` : '无酒精',
        d.serving_ml ? `${d.serving_ml}ml` : '',
        d.std_units < 0 ? `醒酒 ${d.std_units}` : d.std_units > 0 ? `+${d.std_units} 虚拟杯` : '不入醉',
      ].filter(Boolean).join(' · ');
      return `
        <article class="cellar-card cellar-drink-card">
          ${thumb}
          <div class="cellar-drink-body">
            <div class="cellar-card-head">
              <div>
                <h3 class="cellar-card-title">${esc(d.name)}${d.name_en ? ` <small>${esc(d.name_en)}</small>` : ''}</h3>
                <p class="cellar-card-meta">${esc(metaParts)}${d.collection_name ? ` · ${esc(d.collection_name)}` : ''}</p>
              </div>
              <button type="button" class="cellar-btn" data-edit-drink="${esc(d.id)}" ${!state.enabled ? 'disabled' : ''}>编辑</button>
            </div>
            ${d.flavor_notes ? `<p class="cellar-drink-desc">${esc(d.flavor_notes)}</p>` : ''}
            ${d.private_notes ? `<p class="cellar-card-meta">备注：${esc(d.private_notes)}</p>` : ''}
          </div>
        </article>`;
    }).join('');
  }

  function renderResidents() {
    const host = document.getElementById('residentsList');
    host.innerHTML = state.residents.map(item => {
      const info = item.intoxication;
      const profile = item.profile;
      const pct = Math.min(100, Math.round((info.level / Math.max(1, info.max_level)) * 100));
      const tiersHtml = (profile.tiers || [])
        .filter(t => Number(t.threshold) > 0)
        .map(t => `<div class="cellar-tier-item"><strong>${esc(t.label)}（≥${t.threshold}）</strong>：${t.description ? esc(t.description) : '<em>尚未由居民亲笔撰写</em>'}</div>`)
        .join('');
      return `
        <article class="cellar-card">
          <div class="cellar-card-head">
            <div>
              <h3 class="cellar-card-title">${esc(item.name)}</h3>
              <p class="cellar-card-meta">耐受度 ${profile.tolerance} · 每小时代谢 ${profile.decay_per_hour} · 上限 ${profile.max_level} · ${profile.self_authored ? '已由本人设定醉态' : '待邀本人设定醉态'}</p>
            </div>
            <span class="cellar-badge">${esc(info.tier_label)} · ${info.level.toFixed(1)} / ${info.max_level}</span>
          </div>
          <div class="cellar-meter-track"><div class="cellar-meter-fill" style="width:${pct}%"></div></div>
          <p class="cellar-card-meta">${info.is_sober ? '当前完全清醒。' : `预计约 ${info.hours_to_sober} 小时自然代谢至清醒${info.last_drink_name ? ` · 最近喝过：${esc(info.last_drink_name)}` : ''}`}</p>
          <div class="cellar-tier-list">${tiersHtml}</div>
          <div class="cellar-actions-row">
            <button type="button" class="cellar-btn" data-edit-profile="${esc(item.actor_id)}" ${!state.enabled ? 'disabled' : ''}>查看 / 调整醉态</button>
            <button type="button" class="cellar-btn" data-copy-invite="${esc(item.actor_id)}">复制邀写提示语</button>
            ${!info.is_sober ? `<button type="button" class="cellar-btn cellar-btn-danger" data-sober-actor="${esc(item.actor_id)}" ${!state.enabled ? 'disabled' : ''}>调整为清醒（管理）</button>` : ''}
          </div>
        </article>`;
    }).join('');
  }

  function renderHistorySessions() {
    const host = document.getElementById('historySessionsList');
    if (!state.recent_sessions.length) {
      host.innerHTML = `<div class="list-empty">还没有已散场的酒局记录。</div>`;
      return;
    }
    host.innerHTML = state.recent_sessions.map(session => {
      const isPrivate = session.privacy_mode && session.privacy_mode !== 'public';
      const summaryCups = isPrivate
        ? '闭门对饮（饮品与互动细节已按闭门约定隐藏）'
        : session.cups.map(c => `${c.name}（${c.drinks_count}杯${c.current_drink_name ? ` · ${c.current_drink_name}` : ''}）`).join('、');
      const eventsHtml = isPrivate ? '' : (session.events || []).slice(-10).map(ev => `<li>${esc(formatEventLine(ev))}</li>`).join('');
      return `
        <article class="cellar-card">
          <div class="cellar-card-head">
            <div>
              <h3 class="cellar-card-title">${esc(session.title)}</h3>
              <p class="cellar-card-meta">${esc(MODE_LABELS[session.mode] || session.mode)} · ${formatTime(session.started_at)} ~ ${formatTime(session.ended_at)}</p>
            </div>
            ${session.space_url ? `<a class="cellar-btn" href="${esc(session.space_url)}">查看原聊天</a>` : '<span class="cellar-badge cellar-badge-muted">已散场</span>'}
          </div>
          <p class="cellar-cup-line">席间记录：${esc(summaryCups || '无')}</p>
          ${session.summary_note ? `<p class="cellar-cup-line">散场备注：${esc(session.summary_note)}</p>` : ''}
          ${eventsHtml ? `<ul class="cellar-events-list">${eventsHtml}</ul>` : ''}
        </article>`;
    }).join('');
  }

  function syncSpaceOptionsForMode() {
    const mode = document.getElementById('sessionModeSelect').value;
    const wrap = document.getElementById('spaceLinkFieldWrap');
    const select = document.getElementById('sessionSpaceSelect');
    const newRoomWrap = document.getElementById('createNewRoomWrap');
    const newRoomCheck = document.getElementById('createNewRoomCheck');
    const hint = document.getElementById('sessionSpaceHint');

    newRoomCheck.checked = false;
    if (mode === 'solo' || mode === 'duo_ai_only') {
      wrap.hidden = true;
      newRoomWrap.hidden = true;
      select.innerHTML = '';
      return;
    }

    const options = [];
    if (mode === 'duo_user_aion') {
      (state.spaces.private_chats || []).forEach(c => {
        options.push({ value: `private_chat::${c.id}`, label: `岚私聊 · ${c.title || c.id}` });
      });
    } else if (mode === 'duo_user_lumi') {
      (state.spaces.direct_rooms || []).forEach(r => {
        options.push({ value: `chatroom_direct::${r.id}`, label: `Lumi 单聊 · ${r.title || r.id}` });
      });
    }
    (state.spaces.group_rooms || []).forEach(r => {
      options.push({ value: `chatroom_group::${r.id}`, label: `群聊 · ${r.title || r.id}` });
    });

    wrap.hidden = false;
    newRoomWrap.hidden = false;
    if (options.length) {
      select.innerHTML = options.map(o => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join('');
      hint.textContent = '默认沿用所选的已有聊天窗口继续对话，不新建多余聊天室。';
    } else {
      select.innerHTML = '<option value="">暂无已有窗口，将新建群聊房间</option>';
      newRoomCheck.checked = true;
      hint.textContent = '当前没有可复用的窗口，将创建一个新群聊房间。';
    }
  }

  function openDrinkDialog(drink = null) {
    const dialog = document.getElementById('drinkDialog');
    document.getElementById('drinkDialogTitle').textContent = drink ? `编辑「${drink.name}」` : '添新饮品';
    document.getElementById('drinkIdInput').value = drink ? drink.id : '';
    document.getElementById('drinkNameInput').value = drink ? drink.name : '';
    document.getElementById('drinkNameEnInput').value = drink ? drink.name_en : '';
    document.getElementById('drinkCategorySelect').value = drink ? drink.category : 'fruit_wine';
    document.getElementById('drinkCollectionInput').value = drink ? drink.collection_name : '';
    document.getElementById('drinkAbvInput').value = drink ? drink.abv : 12;
    document.getElementById('drinkMlInput').value = drink ? drink.serving_ml : 90;
    document.getElementById('drinkStdInput').value = drink ? drink.std_units : 0.6;
    document.getElementById('drinkFlavorInput').value = drink ? drink.flavor_notes : '';
    document.getElementById('drinkNotesInput').value = drink ? drink.private_notes : '';
    document.getElementById('drinkImageUploadWrap').hidden = !drink;
    document.getElementById('drinkImageFileInput').value = '';
    dialog.showModal();
  }

  function openProfileDialog(actorId) {
    const item = state.residents.find(r => r.actor_id === actorId);
    if (!item) return;
    const p = item.profile;
    document.getElementById('profileDialogTitle').textContent = `${item.name} 的醉态与个人参数`;
    document.getElementById('profileActorInput').value = actorId;
    document.getElementById('profileToleranceInput').value = p.tolerance;
    document.getElementById('profileDecayInput').value = p.decay_per_hour;
    document.getElementById('profileMaxInput').value = p.max_level;
    document.getElementById('restoreProfileBtn').hidden = !p.has_previous_version;

    const editor = document.getElementById('profileTiersEditor');
    editor.innerHTML = (p.tiers || []).map((t, idx) => `
      <div class="cellar-tier-edit-row" data-tier-idx="${idx}" data-tier-key="${esc(t.key)}">
        <div class="cellar-form-grid">
          <input class="form-input" data-tier-label value="${esc(t.label)}" maxlength="32" aria-label="档位名称" ${Number(t.threshold) === 0 ? 'readonly' : ''}>
          <input class="form-input" data-tier-threshold type="number" step="0.5" min="0" max="20" value="${t.threshold}" aria-label="档位阈值" ${Number(t.threshold) === 0 ? 'readonly' : ''}>
        </div>
        <textarea class="form-input" data-tier-desc rows="2" maxlength="1200" placeholder="${Number(t.threshold) === 0 ? '清醒基准档留空即可' : '由居民亲笔写下这一档的情绪、表达与偏好'}">${esc(t.description || '')}</textarea>
      </div>
    `).join('');
    document.getElementById('profileDialog').showModal();
  }

  function bindEvents() {
    document.getElementById('cellarRefreshBtn').addEventListener('click', loadAll);
    document.querySelectorAll('.cellar-tab').forEach(btn => {
      btn.addEventListener('click', () => {
        state.activeTab = btn.dataset.tab;
        document.querySelectorAll('.cellar-tab').forEach(b => {
          const active = b.dataset.tab === state.activeTab;
          b.classList.toggle('active', active);
          b.setAttribute('aria-selected', active ? 'true' : 'false');
        });
        document.querySelectorAll('.cellar-panel').forEach(p => {
          p.hidden = p.dataset.panel !== state.activeTab;
        });
      });
    });

    document.querySelectorAll('[data-close-dialog]').forEach(btn => {
      btn.addEventListener('click', () => {
        document.getElementById(btn.dataset.closeDialog)?.close();
      });
    });

    document.getElementById('openStartModalBtn').addEventListener('click', () => {
      syncSpaceOptionsForMode();
      document.getElementById('sessionTitleInput').value = '';
      document.getElementById('startSessionDialog').showModal();
    });
    document.getElementById('sessionModeSelect').addEventListener('change', syncSpaceOptionsForMode);
    document.getElementById('openNewDrinkBtn').addEventListener('click', () => openDrinkDialog(null));

    document.getElementById('startSessionForm').addEventListener('submit', async e => {
      e.preventDefault();
      const mode = document.getElementById('sessionModeSelect').value;
      const title = document.getElementById('sessionTitleInput').value.trim();
      const createNewRoom = document.getElementById('createNewRoomCheck').checked;
      let spaceType = 'solo';
      let spaceId = '';
      if (mode === 'duo_ai_only') {
        spaceType = 'peer_dm';
      } else if (mode !== 'solo') {
        if (createNewRoom) {
          spaceType = 'chatroom_group';
        } else {
          const ref = document.getElementById('sessionSpaceSelect').value;
          const [st, sid] = ref.split('::');
          spaceType = st || 'chatroom_group';
          spaceId = sid || '';
        }
      }
      const btn = document.getElementById('submitStartSessionBtn');
      btn.disabled = true;
      try {
        await api('/sessions', {
          method: 'POST',
          body: JSON.stringify({ mode, space_type: spaceType, space_id: spaceId, title, create_new_room: createNewRoom }),
        });
        document.getElementById('startSessionDialog').close();
        toast('酒局已开张');
        await loadAll();
      } catch (err) {
        toast(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById('drinkForm').addEventListener('submit', async e => {
      e.preventDefault();
      const id = document.getElementById('drinkIdInput').value;
      const category = document.getElementById('drinkCategorySelect').value;
      const payload = {
        name: document.getElementById('drinkNameInput').value.trim(),
        name_en: document.getElementById('drinkNameEnInput').value.trim(),
        category,
        is_alcoholic: !['non_alcoholic', 'sober_aid'].includes(category),
        abv: Number(document.getElementById('drinkAbvInput').value || 0),
        serving_ml: Number(document.getElementById('drinkMlInput').value || 0),
        std_units: Number(document.getElementById('drinkStdInput').value || 0),
        flavor_notes: document.getElementById('drinkFlavorInput').value.trim(),
        collection_name: document.getElementById('drinkCollectionInput').value.trim(),
        private_notes: document.getElementById('drinkNotesInput').value.trim(),
      };
      const btn = document.getElementById('submitDrinkBtn');
      btn.disabled = true;
      try {
        let saved;
        if (id) {
          saved = (await api(`/drinks/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(payload) })).drink;
        } else {
          saved = (await api('/drinks', { method: 'POST', body: JSON.stringify(payload) })).drink;
        }
        const fileInput = document.getElementById('drinkImageFileInput');
        if (saved?.id && fileInput.files && fileInput.files[0]) {
          const fd = new FormData();
          fd.append('file', fileInput.files[0]);
          await api(`/drinks/${encodeURIComponent(saved.id)}/image`, { method: 'POST', body: fd });
        }
        document.getElementById('drinkDialog').close();
        toast('酒柜已更新');
        await loadAll();
      } catch (err) {
        toast(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById('profileForm').addEventListener('submit', async e => {
      e.preventDefault();
      const actorId = document.getElementById('profileActorInput').value;
      const tiers = [...document.querySelectorAll('#profileTiersEditor .cellar-tier-edit-row')].map(row => ({
        key: row.dataset.tierKey,
        label: row.querySelector('[data-tier-label]').value.trim(),
        threshold: Number(row.querySelector('[data-tier-threshold]').value || 0),
        description: row.querySelector('[data-tier-desc]').value.trim(),
      }));
      const btn = document.getElementById('submitProfileBtn');
      btn.disabled = true;
      try {
        await api(`/residents/${encodeURIComponent(actorId)}/profile`, {
          method: 'PUT',
          body: JSON.stringify({
            tolerance: Number(document.getElementById('profileToleranceInput').value),
            decay_per_hour: Number(document.getElementById('profileDecayInput').value),
            max_level: Number(document.getElementById('profileMaxInput').value),
            tiers,
          }),
        });
        document.getElementById('profileDialog').close();
        toast('醉态设定已保存');
        await loadAll();
      } catch (err) {
        toast(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById('restoreProfileBtn').addEventListener('click', async () => {
      const actorId = document.getElementById('profileActorInput').value;
      const ok = typeof window.aionConfirm === 'function'
        ? await window.aionConfirm('确定恢复到上一版醉态描述吗？')
        : true;
      if (!ok) return;
      try {
        await api(`/residents/${encodeURIComponent(actorId)}/profile/restore`, { method: 'POST', body: '{}' });
        document.getElementById('profileDialog').close();
        toast('已恢复上一版本');
        await loadAll();
      } catch (err) {
        toast(err.message);
      }
    });

    document.addEventListener('click', async event => {
      const catBtn = event.target.closest('[data-cat]');
      if (catBtn) {
        state.categoryFilter = catBtn.dataset.cat;
        renderDrinks();
        return;
      }
      const editDrinkBtn = event.target.closest('[data-edit-drink]');
      if (editDrinkBtn) {
        const drink = state.drinks.find(d => d.id === editDrinkBtn.dataset.editDrink);
        if (drink) openDrinkDialog(drink);
        return;
      }
      const editProfileBtn = event.target.closest('[data-edit-profile]');
      if (editProfileBtn) {
        openProfileDialog(editProfileBtn.dataset.editProfile);
        return;
      }
      const copyBtn = event.target.closest('[data-copy-invite]');
      if (copyBtn) {
        const r = state.residents.find(x => x.actor_id === copyBtn.dataset.copyInvite);
        const promptText = `我们楼下的「不知归」酒窖准备好了。你可以亲自写一下你在微醺、酒意渐浓、醉酒、沉醉这几个档位下各自的状态体会，还有你的耐受度与每小时代谢速度吗？写好后在回复末尾附上：\n[CELLAR_PROFILE_UPDATE]{"tolerance":1.0,"decay_per_hour":1.0,"tier_updates":{"微醺":"...","酒意渐浓":"...","醉酒":"...","沉醉":"..."}}[/CELLAR_PROFILE_UPDATE]`;
        try {
          await navigator.clipboard.writeText(promptText);
          toast(`已复制给 ${r?.name || ''} 的邀写提示语`);
        } catch {
          toast('请直接去聊天里邀请居民写下自己的醉态');
        }
        return;
      }
      const soberBtn = event.target.closest('[data-sober-actor]');
      if (soberBtn) {
        const actor = soberBtn.dataset.soberActor;
        const ok = typeof window.aionConfirm === 'function'
          ? await window.aionConfirm('确定通过主人管理操作将其虚拟状态直接调整为清醒吗？（如需递醒酒茶由居民自主决定，请在酒桌使用点酒功能。）')
          : true;
        if (!ok) return;
        try {
          await api(`/residents/${encodeURIComponent(actor)}/sober`, {
            method: 'POST',
            body: JSON.stringify({ note: '主人调整虚拟状态为清醒' }),
          });
          toast('已将虚拟状态调整为清醒');
          await loadAll();
        } catch (err) {
          toast(err.message);
        }
        return;
      }
      const drinkBtn = event.target.closest('[data-user-drink-btn]');
      if (drinkBtn) {
        const sid = drinkBtn.dataset.userDrinkBtn;
        const select = document.querySelector(`[data-user-drink-select="${sid}"]`);
        const customInput = document.querySelector(`[data-user-custom-drink="${sid}"]`);
        const custom = customInput?.value.trim() || '';
        try {
          await api(`/sessions/${encodeURIComponent(sid)}/drink`, {
            method: 'POST',
            body: JSON.stringify(custom ? { actor_id: 'user', custom_drink_name: custom } : { actor_id: 'user', drink_id: select?.value || '' }),
          });
          if (customInput) customInput.value = '';
          toast('已满上');
          await loadAll();
        } catch (err) {
          toast(err.message);
        }
        return;
      }
      const refillBtn = event.target.closest('[data-user-refill-btn]');
      if (refillBtn) {
        const sid = refillBtn.dataset.userRefillBtn;
        try {
          await api(`/sessions/${encodeURIComponent(sid)}/drink`, {
            method: 'POST',
            body: JSON.stringify({ actor_id: 'user', event_type: 'refill' }),
          });
          toast('已续杯');
          await loadAll();
        } catch (err) {
          toast(err.message);
        }
        return;
      }
      const offerBtn = event.target.closest('[data-offer-btn]');
      if (offerBtn) {
        const sid = offerBtn.dataset.offerBtn;
        const target = document.querySelector(`[data-offer-target="${sid}"]`)?.value || '';
        const drinkId = document.querySelector(`[data-offer-drink="${sid}"]`)?.value || '';
        try {
          await api(`/sessions/${encodeURIComponent(sid)}/offer`, {
            method: 'POST',
            body: JSON.stringify({ target_actor: target, drink_id: drinkId }),
          });
          toast('已把这杯酒放过去，喝不喝由对方决定');
          await loadAll();
        } catch (err) {
          toast(err.message);
        }
        return;
      }
      const toastBtn = event.target.closest('[data-toast-btn]');
      if (toastBtn) {
        const sid = toastBtn.dataset.toastBtn;
        const target = document.querySelector(`[data-offer-target="${sid}"]`)?.value || '';
        try {
          await api(`/sessions/${encodeURIComponent(sid)}/toast`, {
            method: 'POST',
            body: JSON.stringify({ actor_id: 'user', target_actor: target }),
          });
          toast('碰杯！');
          await loadAll();
        } catch (err) {
          toast(err.message);
        }
        return;
      }
      const leaveBtn = event.target.closest('[data-seat-leave]');
      if (leaveBtn) {
        const sid = leaveBtn.dataset.seatLeave;
        const actor = leaveBtn.dataset.actor;
        try {
          await api(`/sessions/${encodeURIComponent(sid)}/leave`, {
            method: 'POST',
            body: JSON.stringify({ actor_id: actor }),
          });
          toast('已离席，原有酒意状态保留');
          await loadAll();
        } catch (err) {
          toast(err.message);
        }
        return;
      }
      const joinBtn = event.target.closest('[data-seat-join]');
      if (joinBtn) {
        const sid = joinBtn.dataset.seatJoin;
        const actor = joinBtn.dataset.actor;
        try {
          await api(`/sessions/${encodeURIComponent(sid)}/join`, {
            method: 'POST',
            body: JSON.stringify({ actor_id: actor }),
          });
          toast('已入席');
          await loadAll();
        } catch (err) {
          toast(err.message);
        }
        return;
      }
      const endBtn = event.target.closest('[data-end-session]');
      if (endBtn) {
        const sid = endBtn.dataset.endSession;
        const ok = typeof window.aionConfirm === 'function'
          ? await window.aionConfirm('确定散场吗？聊天记录与居民尚未消退的酒意都会自然保留。')
          : true;
        if (!ok) return;
        try {
          await api(`/sessions/${encodeURIComponent(sid)}/end`, { method: 'POST', body: '{}' });
          toast('已散场');
          await loadAll();
        } catch (err) {
          toast(err.message);
        }
      }
    });
  }

  bindEvents();
  loadAll();
})();
