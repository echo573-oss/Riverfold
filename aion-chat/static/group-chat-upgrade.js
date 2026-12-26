/* Riverfold 群聊体验升级前端模块：自由组局、动态成员、发言模式、匿名状态与各自整理记忆 */
(function (global) {
  'use strict';

  function escHtml(value) {
    if (typeof global.esc === 'function') return global.esc(value);
    return String(value ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function showToast(msg, ms) {
    if (typeof global.toast === 'function') global.toast(msg, ms);
    else if (typeof global.showToast === 'function') global.showToast(msg, ms);
  }

  function apiReq(path, options) {
    if (typeof global.api === 'function') return global.api(path, options);
    return fetch(`/api/chatroom${path}`, {
      headers: { 'Content-Type': 'application/json', ...(options?.headers || {}) },
      ...options,
    }).then(r => r.json());
  }

  // chatroom.js 的 currentRoom 是脚本级 let 变量，不挂在 window 上：经它导出的取值函数读当前房间。
  function currentRoom() {
    if (typeof global.crGetCurrentRoom === 'function') return global.crGetCurrentRoom();
    return global.currentRoom || null;
  }

  function anonymousAvatarDataUrl(alias) {
    const clean = String(alias || '匿').trim();
    const letter = clean.replace(/^匿名/, '') || '匿';
    let hash = 0;
    for (const ch of clean) hash = (hash * 31 + ch.charCodeAt(0)) >>> 0;
    const hue = (hash % 12) * 30;
    const glyph = letter.slice(0, 2).replace(/[&<>"']/g, ch => `&#${ch.charCodeAt(0)};`);
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">`
      + `<circle cx="32" cy="32" r="32" fill="hsl(${hue},18%,46%)"/>`
      + `<text x="32" y="40" font-size="24" font-weight="600" text-anchor="middle" fill="hsl(${hue},25%,96%)" font-family="sans-serif">${glyph}</text></svg>`;
    return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
  }

  function speakModeLabel(mode) {
    return { free: '自由聊天', all_turn: '全员发言', independent: '独立作答' }[mode] || '自由聊天';
  }

  function lengthPresetLabel(preset) {
    return { chat: '闲聊', discuss: '讨论', unlimited: '畅谈' }[preset] || '畅谈';
  }

  function syncRoomBanner(room) {
    const banner = document.getElementById('gcAnonymousBanner');
    if (!banner) return;
    const isGroup = room && room.type === 'group';
    const anon = isGroup ? room?.group_options?.anonymous : null;
    if (!anon || !anon.active) {
      banner.hidden = true;
      return;
    }
    const selfAlias = anon.self_alias || '匿名';
    const count = Array.isArray(anon.participant_aliases) ? anon.participant_aliases.length : 0;
    const infoEl = document.getElementById('gcAnonymousBannerInfo');
    if (infoEl) {
      infoEl.innerHTML = `<span class="gc-anonymous-alias-pill">🎭 匿名中 · 你是 ${escHtml(selfAlias)}</span>`
        + `<span class="gc-anonymous-banner-sub">${count ? `共 ${count} 位匿名参与者` : '真实身份与模型已隐藏'}</span>`;
    }
    banner.hidden = false;
  }

  function renderSettingsMembers(payload) {
    const listEl = document.getElementById('gcMembersList');
    const addSelect = document.getElementById('gcAddMemberSelect');
    const addBtn = document.getElementById('gcAddMemberBtn');
    if (!listEl) return;
    const members = Array.isArray(payload?.members) ? payload.members : [];
    const available = Array.isArray(payload?.available) ? payload.available : [];
    const canRemove = members.length > 1;
    const models = typeof global.crGetChatroomModels === 'function' ? global.crGetChatroomModels() : global.chatroomModels;
    const modelKeys = Array.isArray(models) ? models.map(m => m.key).filter(Boolean) : [];

    listEl.innerHTML = members.map(member => {
      const currentRoute = member.model || '';
      const opts = [
        `<option value="">默认线路${member.default_route ? `（${escHtml(member.default_route)}）` : ''}</option>`,
        ...modelKeys.map(k => `<option value="${escHtml(k)}"${k === currentRoute ? ' selected' : ''}>${escHtml(k)}</option>`),
      ].join('');
      return `
        <div class="gc-member-row" data-member-id="${escHtml(member.id)}">
          <div class="gc-member-meta">
            <span class="gc-member-name">${escHtml(member.name)}</span>
          </div>
          <select class="gc-member-route-select" aria-label="${escHtml(member.name)} 房内线路"
            onchange="window.GroupChatUpgrade?.updateMemberRoute(this.closest('.gc-member-row').dataset.memberId, this.value)">${opts}</select>
          <button type="button" class="gc-member-remove" title="请出群聊" aria-label="移出 ${escHtml(member.name)}"
            data-member-name="${escHtml(member.name)}"
            ${canRemove ? '' : 'disabled'}
            onclick="window.GroupChatUpgrade?.removeMember(this.closest('.gc-member-row').dataset.memberId, this.dataset.memberName)">✕</button>
        </div>`;
    }).join('');

    if (addSelect && addBtn) {
      const notInRoom = available.filter(item => !item.in_room);
      if (notInRoom.length) {
        addSelect.innerHTML = notInRoom.map(item =>
          `<option value="${escHtml(item.id)}">${escHtml(item.name)}</option>`
        ).join('');
        addSelect.disabled = false;
        addBtn.disabled = false;
      } else {
        addSelect.innerHTML = '<option value="">全部在住居民已在群内</option>';
        addSelect.disabled = true;
        addBtn.disabled = true;
      }
    }
  }

  let _membersRefreshSeq = 0;

  async function refreshRoomMembers(roomId) {
    if (!roomId) return;
    const reqId = ++_membersRefreshSeq;
    const expectedMutationSeq = typeof global.crGetRoomMutationSeq === 'function'
      ? global.crGetRoomMutationSeq(roomId)
      : undefined;
    try {
      const data = await apiReq(`/rooms/${roomId}/members`);
      if (reqId !== _membersRefreshSeq) return;
      if (expectedMutationSeq !== undefined
          && typeof global.crGetRoomMutationSeq === 'function'
          && global.crGetRoomMutationSeq(roomId) !== expectedMutationSeq) {
        return;
      }
      if (data && !data.detail) {
        renderSettingsMembers(data);
        if (typeof global.crSyncRoomMembersState === 'function') {
          global.crSyncRoomMembersState(roomId, data, { syncModelSelects: false, expectedMutationSeq });
        }
      }
    } catch (_) {}
  }

  function renderGroupSettings(room) {
    const block = document.getElementById('gcGroupSettingsBlock');
    if (!block) return;
    const isGroup = room && room.type === 'group';
    block.hidden = !isGroup;
    if (!isGroup) return;

    const opt = room.group_options || {};
    const speakEl = document.getElementById('setGroupSpeakMode');
    const lenEl = document.getElementById('setGroupLengthPreset');
    const ctxEl = document.getElementById('setGroupSceneContext');
    if (speakEl) speakEl.value = opt.speak_mode || 'free';
    if (lenEl) lenEl.value = opt.length_preset || 'unlimited';
    if (ctxEl) ctxEl.value = opt.scene_context || '';

    const anonActive = !!opt.anonymous?.active;
    const anonStatusEl = document.getElementById('gcAnonStatusText');
    const anonBtn = document.getElementById('gcAnonToggleBtn');
    if (anonStatusEl) {
      anonStatusEl.textContent = anonActive
        ? `进行中（你是 ${opt.anonymous.self_alias || '匿名'}）`
        : '关闭';
    }
    if (anonBtn) {
      anonBtn.textContent = anonActive ? '揭晓身份' : '开启匿名';
      anonBtn.classList.toggle('primary', anonActive);
    }
    syncRoomBanner(room);
    refreshRoomMembers(room.id);
  }

  function readGroupSettingsInputs() {
    const speakEl = document.getElementById('setGroupSpeakMode');
    const lenEl = document.getElementById('setGroupLengthPreset');
    const ctxEl = document.getElementById('setGroupSceneContext');
    return {
      speak_mode: speakEl?.value || 'free',
      length_preset: lenEl?.value || 'unlimited',
      scene_context: ctxEl ? ctxEl.value : '',
    };
  }

  async function addSelectedMember() {
    const room = currentRoom();
    const select = document.getElementById('gcAddMemberSelect');
    const memberId = select?.value || '';
    if (!room?.id || !memberId) return;
    const btn = document.getElementById('gcAddMemberBtn');
    if (btn) btn.disabled = true;
    try {
      const resp = await fetch(`/api/chatroom/rooms/${room.id}/members`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ member_id: memberId }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data?.detail || '邀请失败');
      const applied = typeof global.crSyncRoomMembersState === 'function'
        ? global.crSyncRoomMembersState(room.id, data, { syncModelSelects: true, markMutation: true })
        : true;
      if (applied !== false) {
        _membersRefreshSeq += 1;
        renderSettingsMembers(data);
        if (data.group_options) {
          room.group_options = data.group_options;
          syncRoomBanner(room);
        }
      }
      if (typeof global.loadRooms === 'function') await global.loadRooms();
      showToast('已加入群聊');
    } catch (err) {
      showToast(err.message || '邀请失败');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function removeMember(memberId, name) {
    const room = currentRoom();
    if (!room?.id || !memberId) return;
    const ok = typeof global.aionConfirm === 'function'
      ? await global.aionConfirm(`确定让「${name}」离开当前群聊吗？离开前的历史记录会保留，之后的新消息对方不可见。`, {
          title: '移出群聊成员', confirmText: '移出', danger: true,
        })
      : true;
    if (!ok) return;
    try {
      const resp = await fetch(`/api/chatroom/rooms/${room.id}/members/${encodeURIComponent(memberId)}`, {
        method: 'DELETE',
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data?.detail || '移出失败');
      const applied = typeof global.crSyncRoomMembersState === 'function'
        ? global.crSyncRoomMembersState(room.id, data, { syncModelSelects: true, markMutation: true })
        : true;
      if (applied !== false) {
        _membersRefreshSeq += 1;
        renderSettingsMembers(data);
      }
      if (typeof global.loadRooms === 'function') await global.loadRooms();
      showToast(`已移出 ${name}`);
    } catch (err) {
      showToast(err.message || '移出失败');
    }
  }

  const pendingDirectRoutes = new Set();

  function renderResidentRoute(room) {
    const field = document.getElementById('fieldResidentRoute');
    if (!field) return;
    const member = room?.resident_direct;
    field.hidden = !member;
    if (!member) return;
    const select = document.getElementById('setResidentRoute');
    const available = (global.crGetChatroomModels?.() || []).filter(row => row.resident_compatible).map(row => row.key);
    const options = [
      '<option value="">居民默认线路' + (member.default_route ? '（' + escHtml(member.default_route) + '）' : '') + '</option>',
      ...available.map(key => '<option value="' + escHtml(key) + '">' + escHtml(key) + '</option>'),
    ];
    if (member.model && !available.includes(member.model)) {
      options.push('<option value="' + escHtml(member.model) + '" disabled>' + escHtml(member.model) + '</option>');
    }
    select.dataset.memberId = member.id;
    select.disabled = pendingDirectRoutes.has(room.id);
    select.innerHTML = options.join('');
    select.value = member.model;
  }

  async function updateMemberRoute(memberId, model, select = null) {
    const room = currentRoom();
    if (!room?.id || !memberId || (select && pendingDirectRoutes.has(room.id))) return;
    if (select) {
      pendingDirectRoutes.add(room.id);
      select.disabled = true;
    }
    const roomPath = '/rooms/' + encodeURIComponent(room.id);
    const before = global.crGetRoomMutationSeq?.(room.id);
    try {
      const path = roomPath + '/members/' + encodeURIComponent(memberId);
      const request = { method: 'PATCH', body: JSON.stringify({ model }) };
      let data;
      if (select) {
        data = await apiReq(path, { ...request, timeoutMs: 15000 });
        if (!data?.ok) throw new Error(data?.detail || '线路更新失败');
      } else {
        const resp = await fetch('/api/chatroom' + path, {
          ...request, headers: { 'Content-Type': 'application/json' },
        });
        data = await resp.json();
        if (!resp.ok) throw new Error(data?.detail || '线路更新失败');
      }
      const applied = typeof global.crSyncRoomMembersState === 'function'
        ? global.crSyncRoomMembersState(room.id, data, { syncModelSelects: true, markMutation: true })
        : true;
      if (applied !== false) _membersRefreshSeq += 1;
      const visible = currentRoom();
      if (visible?.id === room.id) {
        const line = select ? visible.resident_direct : visible.members?.find(member => member.id === memberId);
        if (applied !== false) showToast('已更新房内线路');
        else if (line?.id === memberId && line.model === model) showToast('当前已是所选线路');
        else showToast('线路已变化，保留当前设置');
      }
    } catch (err) {
      if (!select) {
        showToast(err.message || '线路更新失败');
        refreshRoomMembers(room.id);
      } else if (!err.status || err.status >= 500) {
        // 超时不等于未写入。只读核对，不重发，也不让旧回读覆盖另一端已同步的新线路。
        const checked = await apiReq(roomPath + '/settings', { timeoutMs: 8000 }).catch(() => null);
        const applied = checked?.room && global.crSyncRoomMembersState?.(room.id, checked.room, {
          syncModelSelects: true, expectedMutationSeq: before, markMutation: true,
        });
        const visible = currentRoom();
        if (visible?.id === room.id) {
          const line = visible.resident_direct;
          if (line?.id === memberId && line.model === model) showToast('已更新房内线路');
          else showToast(applied ? '线路未切换，请重试' : '暂无法确认线路是否已保存');
        }
      } else if (currentRoom()?.id === room.id) {
        showToast(err.message || '线路更新失败');
      }
    } finally {
      if (select) {
        pendingDirectRoutes.delete(room.id);
        renderResidentRoute(currentRoom());
      }
    }
  }

  async function toggleAnonymous() {
    const room = currentRoom();
    if (!room?.id || room.type !== 'group') return;
    const active = !!room?.group_options?.anonymous?.active;
    if (active) {
      await revealAnonymous();
    } else {
      await startAnonymous();
    }
  }

  async function startAnonymous() {
    const room = currentRoom();
    if (!room?.id || room.type !== 'group') return;
    try {
      const resp = await fetch(`/api/chatroom/rooms/${room.id}/anonymous/start`, { method: 'POST' });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data?.detail || '开启匿名失败');
      room.group_options = data.group_options;
      syncRoomBanner(room);
      renderGroupSettings(room);
      showToast(`已开启匿名讨论，你的代号是 ${data.anonymous?.self_alias || '匿名'}`);
    } catch (err) {
      showToast(err.message || '开启匿名失败');
    }
  }

  async function revealAnonymous() {
    const room = currentRoom();
    if (!room?.id || room.type !== 'group') return;
    const ok = typeof global.aionConfirm === 'function'
      ? await global.aionConfirm('结束匿名讨论并揭晓所有参与者的真实身份？', {
          title: '揭晓匿名身份', confirmText: '揭晓身份',
        })
      : true;
    if (!ok) return;
    try {
      const resp = await fetch(`/api/chatroom/rooms/${room.id}/anonymous/reveal`, { method: 'POST' });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data?.detail || '揭晓失败');
      room.group_options = data.group_options;
      syncRoomBanner(room);
      renderGroupSettings(room);
      if (typeof global.selectRoom === 'function') await global.selectRoom(room.id);
      showToast('已揭晓真实身份');
    } catch (err) {
      showToast(err.message || '揭晓失败');
    }
  }

  // ── 自由组局弹窗 ──
  async function openCreateGroupDialog() {
    const overlay = document.getElementById('gcCreateGroupOverlay');
    if (!overlay) return false;
    let candidates = [];
    try {
      const list = await apiReq('/group-candidates');
      if (Array.isArray(list)) candidates = list;
    } catch (_) {}
    if (!candidates.length) return false;

    const now = new Date();
    const defaultTitle = `群聊 ${now.getFullYear()}-${now.getMonth() + 1}-${now.getDate()}`;
    const titleEl = document.getElementById('gcNewGroupTitle');
    const speakEl = document.getElementById('gcNewGroupSpeakMode');
    const lenEl = document.getElementById('gcNewGroupLength');
    const ctxEl = document.getElementById('gcNewGroupContext');
    const gridEl = document.getElementById('gcNewGroupMembers');
    if (titleEl) titleEl.value = defaultTitle;
    if (speakEl) speakEl.value = 'free';
    if (lenEl) lenEl.value = 'unlimited';
    if (ctxEl) ctxEl.value = '';
    if (gridEl) {
      gridEl.innerHTML = candidates.map(c => {
        const checked = c.is_legacy ? 'checked' : '';
        return `<label class="gc-picker-chip${checked ? ' selected' : ''}">`
          + `<input type="checkbox" value="${escHtml(c.id)}" ${checked} onchange="this.closest('.gc-picker-chip').classList.toggle('selected', this.checked)">`
          + `<span>${escHtml(c.name)}</span></label>`;
      }).join('');
    }
    overlay.classList.add('active');
    return true;
  }

  function closeCreateGroupDialog() {
    document.getElementById('gcCreateGroupOverlay')?.classList.remove('active');
  }

  async function submitCreateGroup() {
    const gridEl = document.getElementById('gcNewGroupMembers');
    const selected = Array.from(gridEl?.querySelectorAll('input[type="checkbox"]:checked') || []).map(el => el.value);
    if (!selected.length) {
      showToast('请至少选择一位居民');
      return;
    }
    const btn = document.getElementById('gcCreateGroupSubmit');
    if (btn) { btn.disabled = true; btn.textContent = '创建中…'; }
    try {
      const title = (document.getElementById('gcNewGroupTitle')?.value || '').trim() || '新群聊';
      const speak_mode = document.getElementById('gcNewGroupSpeakMode')?.value || 'free';
      const length_preset = document.getElementById('gcNewGroupLength')?.value || 'unlimited';
      const scene_context = (document.getElementById('gcNewGroupContext')?.value || '').trim();
      const resp = await fetch('/api/chatroom/rooms', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title, type: 'group', members: selected, speak_mode, length_preset, scene_context }),
      });
      const result = await resp.json();
      if (!resp.ok || result.error) throw new Error(result?.detail || result?.error || '创建失败');
      closeCreateGroupDialog();
      if (typeof global.switchTab === 'function') global.switchTab('group');
      if (typeof global.loadRooms === 'function') await global.loadRooms();
      if (typeof global.selectRoom === 'function') await global.selectRoom(result.id);
      if (typeof global.closeSidebar === 'function') global.closeSidebar();
    } catch (err) {
      showToast(err.message || '创建群聊失败');
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '创建群聊'; }
    }
  }

  // ── 各自整理记忆弹窗 ──
  let _lastReflectState = null;

  async function openReflectModal() {
    const room = currentRoom();
    if (!room?.id || room.type !== 'group') {
      showToast('请在群聊中使用「各自整理记忆」');
      return;
    }
    const overlay = document.getElementById('gcReflectOverlay');
    const bodyEl = document.getElementById('gcReflectBody');
    const resultsEl = document.getElementById('gcReflectResults');
    if (!overlay || !bodyEl) return;
    if (typeof global.closeSettings === 'function') global.closeSettings();
    overlay.classList.add('active');
    bodyEl.innerHTML = '<div class="gc-hint">正在检查本群待整理范围…</div>';
    if (resultsEl) resultsEl.innerHTML = '';

    try {
      const preview = await apiReq(`/rooms/${room.id}/reflect-memories/preview`);
      if (preview?.detail) throw new Error(preview.detail);
      _lastReflectState = { roomId: room.id, preview };
      const speakersText = (preview.speakers || []).map(s =>
        `${escHtml(s.name)}（待整理 ${s.uncovered_since_last} 条）`
      ).join(' · ');
      const warnHtml = preview.anonymous_active
        ? `<div class="gc-reflect-warn">🎭 匿名讨论还没揭晓：匿名期间的${preview.anonymous_pending ? ` ${preview.anonymous_pending} 条` : ''}发言先不整理，揭晓身份后再整理，大家会按真实身份记住。</div>`
        : '';
      const chapters = Array.isArray(preview.chapters) ? preview.chapters : [];
      const chapterHtml = chapters.length
        ? `<div class="field" id="gcReflectChapterField" style="display:none">
            <label>选择本窗目录章节（可多选）</label>
            <div class="gc-chapter-list">${chapters.map(ch =>
              `<label class="gc-chapter-item"><input type="checkbox" name="gcReflectChapter" value="${escHtml(ch.id)}">`
              + `<span>第${ch.chapter_no}章 · ${escHtml(ch.title || '未命名章节')}（${ch.message_count || 0} 条）</span></label>`
            ).join('')}</div>
          </div>`
        : '';

      bodyEl.innerHTML = `
        ${warnHtml}
        <div class="gc-hint">在场居民将各自使用自己的模型与视角独立决定是否记住本段对话：${speakersText || '暂无在场居民'}</div>
        <div class="field">
          <label for="gcReflectScope">整理范围</label>
          <select id="gcReflectScope" onchange="window.GroupChatUpgrade?.onReflectScopeChange()">
            <option value="since_last">上次整理以来（共 ${preview.since_last_messages || 0} 条）</option>
            <option value="recent">最近指定条数</option>
            ${chapters.length ? '<option value="chapters">按本窗目录章节</option>' : ''}
          </select>
        </div>
        <div class="field" id="gcReflectRecentField" style="display:none">
          <label for="gcReflectRecentCount">最近消息条数</label>
          <input id="gcReflectRecentCount" type="number" min="5" max="200" value="40">
        </div>
        ${chapterHtml}
      `;
    } catch (err) {
      bodyEl.innerHTML = `<div class="gc-reflect-warn">加载失败：${escHtml(err.message || '网络异常')}</div>`;
    }
  }

  function onReflectScopeChange() {
    const mode = document.getElementById('gcReflectScope')?.value || 'since_last';
    const recentField = document.getElementById('gcReflectRecentField');
    const chapterField = document.getElementById('gcReflectChapterField');
    if (recentField) recentField.style.display = mode === 'recent' ? '' : 'none';
    if (chapterField) chapterField.style.display = mode === 'chapters' ? '' : 'none';
  }

  function closeReflectModal() {
    document.getElementById('gcReflectOverlay')?.classList.remove('active');
  }

  function renderReflectResults(data) {
    const container = document.getElementById('gcReflectResults');
    if (!container) return;
    const entries = Object.values(data?.results || {});
    if (!entries.length) {
      container.innerHTML = `<div class="gc-hint">${escHtml(data?.message || '本次范围内没有需要整理的消息')}</div>`;
      return;
    }
    const statusText = item => {
      if (item.status === 'saved') return `已记下 ${item.created} 条个人记忆`;
      if (item.status === 'none_worth_keeping') return `已回顾 ${item.processed} 条，本次无需长期记下`;
      if (item.status === 'skipped') return '已整理过或范围内无可见消息';
      return `整理失败：${item.error || '未知错误'}`;
    };
    container.innerHTML = `
      <div class="gc-hint">${escHtml(data.message || '')}</div>
      <div class="gc-reflect-list">${entries.map(item => {
        const failed = !item.ok;
        const retryBtn = failed
          ? `<button type="button" class="gc-inline-btn" onclick="window.GroupChatUpgrade?.runReflect(['${escHtml(item.actor)}'])">重试这位</button>`
          : '';
        const memList = (item.memories || []).length
          ? `<ul class="gc-reflect-memories">${item.memories.map(m => `<li>${escHtml(m.content)}</li>`).join('')}</ul>`
          : '';
        return `
          <div class="gc-reflect-item">
            <div class="gc-reflect-item-head">
              <span>${escHtml(item.name || item.actor)}</span>
              <span class="gc-reflect-status${failed ? ' failed' : ''}">${escHtml(statusText(item))}</span>
              ${retryBtn}
            </div>
            ${memList}
          </div>`;
      }).join('')}</div>`;
  }

  async function runReflect(retryActors = null) {
    const room = currentRoom();
    if (!room?.id) return;
    const btn = document.getElementById('gcReflectRunBtn');
    const oldText = btn?.textContent || '开始各自整理';
    if (btn) { btn.disabled = true; btn.textContent = '整理中…'; }
    try {
      const modeVal = document.getElementById('gcReflectScope')?.value || 'since_last';
      const body = {
        scope_mode: modeVal === 'chapters' ? 'range' : modeVal,
        recent_count: parseInt(document.getElementById('gcReflectRecentCount')?.value || '40', 10) || 40,
      };
      if (modeVal === 'chapters') {
        const selectedCh = Array.from(document.querySelectorAll('input[name="gcReflectChapter"]:checked')).map(el => el.value);
        if (!selectedCh.length) {
          showToast('请至少选择一个章节');
          return;
        }
        body.chapter_ids = selectedCh;
      }
      if (Array.isArray(retryActors) && retryActors.length) {
        body.actors = retryActors;
      }
      const resp = await fetch(`/api/chatroom/rooms/${room.id}/reflect-memories`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data?.detail || '整理失败');
      renderReflectResults(data);
      showToast(data.message || '整理完成');
    } catch (err) {
      showToast(err.message || '整理失败');
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = oldText; }
    }
  }

  // Esc 关闭弹层
  if (typeof document !== 'undefined') {
    document.addEventListener('keydown', e => {
      if (e.key === 'Escape') {
        closeCreateGroupDialog();
        closeReflectModal();
      }
    });
  }

  global.GroupChatUpgrade = {
    anonymousAvatarDataUrl,
    speakModeLabel,
    lengthPresetLabel,
    syncRoomBanner,
    renderGroupSettings,
    renderResidentRoute,
    readGroupSettingsInputs,
    refreshRoomMembers,
    addSelectedMember,
    removeMember,
    updateMemberRoute,
    toggleAnonymous,
    startAnonymous,
    revealAnonymous,
    openCreateGroupDialog,
    closeCreateGroupDialog,
    submitCreateGroup,
    openReflectModal,
    closeReflectModal,
    onReflectScopeChange,
    runReflect,
  };
})(window);
