/* ── 三人独立房间与笔记系统前端逻辑 ── */

(function () {
  const ROOM_ORDER = ['user', 'aion', 'connor'];
  const STATUS_LABELS = {
    diary: '日记',
    locked: '暗号页',
    private: '私人页',
    sealed: '未开放',
  };
  const icons = {
    chat: 'M5 4h14q2 0 2 2v9q0 2-2 2h-7l-5 4v-4H5q-2 0-2-2V6q0-2 2-2Z',
    book: 'M5 19a2 2 0 0 1 0-4h14V3H6a3 3 0 0 0-3 3v11a3 3 0 0 0 3 3h13v-5M8 3v8l3-2 3 2V3',
    write: 'M13 4H4v16h16v-9M10 11l9-9 3 3-9 9-4 1Z',
    search: 'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0M15 15l7 7',
    filter: 'M2 4h20l-8 9v8l-4-3v-5ZM9 8h6',
    calendar: 'M3 5h18v16H3ZM3 10h18M8 3v4m8-4v4M8 14h1m3 0h1m3 0h1m-9 4h1m3 0h1',
    key: 'M14 12a5 5 0 1 0-3-3L3 17v4h4v-3h3v-3Z',
    lock: 'M5 10h14v11H5ZM8 10V7a4 4 0 1 1 8 0v3',
    sound: 'M3 9h4l5-5v16l-5-5H3ZM16 9q3 3 0 6m3-9q5 6 0 12',
  };
  function icon(name) {
    return `<svg aria-hidden="true" viewBox="0 0 24 24"><path d="${icons[name]}"/></svg>`;
  }

  function avatar(id) {
    const art = { user: 'cedar', aion: 'stone', connor: 'candle' }[id];
    return ROOM_ORDER.includes(id) ? `<img class="portrait" alt="" src="/static/snow/${art}.webp">` : '';
  }

  const THOUGHT_ACTIONS = {
    memory_browse: '翻看记忆',
    diary_browse: '重读旧日记',
    river_browse: '重读《河》',
    album_browse: '翻看相册',
    home_dynamics: '查看家庭动态',
    web_roam: '上网冲浪',
    wish_pool: '许愿池',
    xhs_roam: '逛小红书',
    taobao_roam: '逛淘宝',
    friend_visit: '拜访好友',
  };

  let feedRequest = 0;
  let readingRequest = 0;
  let selectedId = null;
  const readingPositions = new Map();
  let readingAnchor = null;
  const drafts = new Map();
  let overviewData = null;
  let activeRoom = 'user';
  let activeThoughtActor = 'aion';
  let thoughtItemsByActor = { aion: [], connor: [] };
  let thoughtCards = [];
  let editingThoughtCardId = null;
  let activeFilter = 'all';
  let activeMonth = ''; // 空字符串表示全部月份，筛选或打开日历时用 YYYY-MM
  let activeDate = '';  // YYYY-MM-DD
  let calendarVisible = false;
  let searchQuery = '';
  let searchTimer = null;
  let roomPayload = null;
  let userNotesCache = [];
  let openedDetailNote = null;
  let replyToComment = null;

  // 编辑器状态
  let editorNote = null;
  let editorStatus = 'private';
  let readersTouched = false;
  let commentersTouched = false;

  // TTS 播放状态
  let roomTtsPlayingId = null;
  let roomTtsLoadingId = null;
  const roomTtsAudio = new Audio();
  roomTtsAudio.addEventListener('ended', () => { roomTtsPlayingId = null; refreshTtsButtons(); });
  roomTtsAudio.addEventListener('error', () => { roomTtsPlayingId = null; roomTtsLoadingId = null; refreshTtsButtons(); });

  function renderMarkdownBody(value) {
    return window.ChatroomMarkdown?.render
      ? window.ChatroomMarkdown.render(String(value || ''))
      : escHtml(String(value || '')).replace(/\n/g, '<br>');
  }

  function plainSnippet(value, maxLen = 140) {
    const clean = String(value || '')
      .replace(/```[\s\S]*?```/g, ' ')
      .replace(/[#>*_`~]/g, ' ')
      .replace(/\s+/g, ' ')
      .trim();
    return clean.length > maxLen ? `${clean.slice(0, maxLen)}…` : clean;
  }

  function formatTimeHM(ts) {
    if (!ts) return '';
    return new Date(ts * 1000).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
  }

  function formatFullDateTime(ts) {
    if (!ts) return '';
    const date = new Date(ts * 1000).toLocaleDateString('zh-CN', { dateStyle: 'long' });
    return `${date} · ${formatTimeHM(ts)}`;
  }

  function currentMonthStr() {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`;
  }

  function shiftMonth(ym, delta) {
    const base = ym || currentMonthStr();
    const [y, m] = base.split('-').map(Number);
    const d = new Date(y, m - 1 + delta, 1);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`;
  }

  function actorName(id) {
    const room = overviewData?.rooms?.find(r => r.owner_id === id);
    if (room?.actor_name) return room.actor_name;
    return { user: '知', aion: '岚', connor: 'Lumi' }[id] || id;
  }

  function syncBodyThemeFromStorage() {
    const saved = localStorage.getItem('aion_chat_theme') || 'light';
    window.AionTheme?.apply(saved, { persist: false });
  }

  async function loadOverview() {
    overviewData = await api('GET', '/api/rooms/overview');
    renderRoomTabs();
  }

  function renderRoomTabs() {
    const wrap = $('roomTabs');
    const rooms = overviewData?.rooms || ROOM_ORDER.map(id => ({
      owner_id: id,
      room_title: { user: '知的房间', aion: '岚的房间', connor: 'Lumi 的房间' }[id],
      badge_count: 0,
      note_count: 0,
    }));

    wrap.innerHTML = rooms.map(r => {
      const isActive = r.owner_id === activeRoom;
      const badge = r.badge_count > 0 ? String(r.badge_count) : '';
      const subText = r.owner_id === 'user'
        ? `${r.note_count || 0} 篇记录`
        : (r.unseen_count > 0 ? `${r.unseen_count} 篇待读` : `${r.note_count || 0} 篇记录`);
      return `
        <button type="button" class="room-tab ${isActive ? 'active' : ''}" aria-pressed="${isActive}" title="${escHtml(subText)}" data-room="${escHtml(r.owner_id)}">
          ${avatar(r.owner_id)}<span>${escHtml(actorName(r.owner_id))}${badge ? ' · ' + escHtml(badge) : ''}</span>
        </button>`;
    }).join('');

    wrap.querySelectorAll('.room-tab').forEach(btn => {
      btn.addEventListener('click', () => {
        const nextRoom = btn.dataset.room;
        if (nextRoom && nextRoom !== activeRoom) {
          switchRoom(nextRoom);
        }
      });
    });
  }

  function switchRoom(roomOwner) {
    closeDetailModal();
    roomPayload = null;
    $('notesFeed').replaceChildren();
    $('roomAlerts').hidden = true;
    document.querySelector('.rooms-page').scrollTop = 0;
    activeRoom = roomOwner;
    if (activeRoom !== 'user' && activeFilter === 'private') {
      activeFilter = 'all';
    }
    activeDate = '';
    renderRoomTabs();
    renderFilters();
    loadRoomNotes({ recordVisit: true });
  }

  function renderFilters() {
    const pills = [
      { key: 'all', label: '全部' },
      { key: 'diary', label: '日记' },
      { key: 'locked', label: '暗号页' },
    ];
    if (activeRoom === 'user') {
      pills.push({ key: 'private', label: '私人页' });
    }
    pills.push({ key: 'commented', label: '有新留言' });

    const wrap = $('filterPills');
    wrap.innerHTML = pills.map(p => `
      <button type="button" class="room-filter-pill ${activeFilter === p.key ? 'active' : ''}" data-filter="${p.key}">
        ${escHtml(p.label)}
      </button>
    `).join('');

    wrap.querySelectorAll('.room-filter-pill').forEach(btn => {
      btn.addEventListener('click', () => {
        activeFilter = btn.dataset.filter;
        renderFilters();
        loadRoomNotes({ recordVisit: false });
      });
    });
  }

  async function loadRoomNotes(options = {}) {
    const request = ++feedRequest;
    const params = new URLSearchParams();
    params.set('filter', activeFilter);
    if (activeMonth) params.set('month', activeMonth);
    if (activeDate) params.set('date', activeDate);
    if (searchQuery.trim()) params.set('q', searchQuery.trim());
    params.set('record_visit', options.recordVisit === false ? 'false' : 'true');

    try {
      const payload = await api('GET', `/api/rooms/${encodeURIComponent(activeRoom)}/notes?${params.toString()}`);
      if (request !== feedRequest) return;
      roomPayload = payload;
      if (activeRoom === 'user' && activeFilter === 'all' && !activeMonth && !activeDate && !searchQuery.trim()) {
        userNotesCache = (roomPayload.items || []).filter(i => i.access_state === 'owner');
      }
      renderMonthBar();
      renderAlerts();
      renderMiniCalendar();
      renderNotesFeed();
      if (options.recordVisit !== false) {
        loadOverview().catch(() => {});
      }
    } catch (err) {
      if (request !== feedRequest) return;
      $('notesFeed').innerHTML = `<div class="rooms-empty">加载房间失败：${escHtml(err.message || '请稍后再试')}</div>`;
    }
  }

  function renderMonthBar() {
    const label = $('monthLabel');
    label.dataset.month = activeMonth || roomPayload?.items?.[0]?.day_key.slice(0, 7) || '';
    $('monthToggle').title = activeMonth ? '选择月份' : '全部月份';
    $('filterToggle').classList.toggle('applied', activeFilter !== 'all');
    $('searchToggle').classList.toggle('applied', Boolean(searchQuery));
    if (activeMonth) {
      const [y, m] = activeMonth.split('-');
      label.textContent = `${y}年${Number(m)}月`;
    } else {
      const latest = roomPayload?.items?.[0]?.day_key;
      label.textContent = latest ? latest.slice(0, 7).replace('-', '年') + '月' : '全部月份';
    }
    const chip = $('selectedDateChip');
    if (activeDate) {
      chip.hidden = false;
      chip.textContent = `${activeDate} ×`;
    } else {
      chip.hidden = true;
    }
  }

  function renderAlerts() {
    const box = $('roomAlerts');
    const alerts = roomPayload?.alerts || [];
    if (activeRoom !== 'user' || !alerts.length) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    $('roomAlertsList').innerHTML = alerts.map(a => `
      <div class="room-alert-item ${a.note_id ? 'clickable' : ''}" data-note-id="${escHtml(a.note_id || '')}">
        <span>${escHtml(a.text)}</span>
        <span class="room-alert-time">${escHtml(formatTimeHM(a.created_at))}</span>
      </div>
    `).join('');

    $('roomAlertsList').querySelectorAll('.room-alert-item.clickable').forEach(el => {
      el.addEventListener('click', () => {
        const nid = el.dataset.noteId;
        if (nid) openNoteDetail(activeRoom, nid);
      });
    });
  }

  function renderMiniCalendar() {
    const panel = $('miniCalendarPanel');
    $('toggleCalBtn').setAttribute('aria-expanded', String(calendarVisible));
    panel.hidden = !calendarVisible;
    if (!calendarVisible) return;

    const calMonth = activeMonth || currentMonthStr();
    const [year, month] = calMonth.split('-').map(Number);
    const firstDay = new Date(year, month - 1, 1);
    const startOffset = (firstDay.getDay() + 6) % 7; // 周一为 0
    const daysInMonth = new Date(year, month, 0).getDate();
    const litSet = new Set(Array.isArray(roomPayload?.day_lights) ? roomPayload.day_lights : Object.keys(roomPayload?.day_lights || {}));

    const cells = [];
    for (let i = 0; i < startOffset; i++) {
      cells.push('<span class="mini-cal-cell blank"></span>');
    }
    for (let day = 1; day <= daysInMonth; day++) {
      const dk = `${calMonth}-${String(day).padStart(2, '0')}`;
      const isLit = litSet.has(dk);
      const isSel = activeDate === dk;
      cells.push(`
        <button type="button" class="mini-cal-cell ${isLit ? 'lit' : ''} ${isSel ? 'selected' : ''}" data-day="${dk}">
          ${day}
        </button>
      `);
    }
    $('miniCalendarGrid').innerHTML = cells.join('');
    $('miniCalendarGrid').querySelectorAll('.mini-cal-cell[data-day]').forEach(btn => {
      btn.addEventListener('click', () => {
        const day = btn.dataset.day;
        activeDate = activeDate === day ? '' : day;
        if (!activeMonth) activeMonth = calMonth;
        renderMonthBar();
        loadRoomNotes({ recordVisit: false });
      });
    });
  }

  function renderNotesFeed() {
    const feed = $('notesFeed');
    const items = roomPayload?.items || [];
    if (!items.length) {
      feed.innerHTML = `<div class="rooms-empty">这个筛选条件下还没有笔记<br>${activeRoom === 'user' ? '点击右上角的书写图标留下只属于这里的一页' : '门口的灯暂时还没亮起来'}</div>`;
      return;
    }

    // 按 YYYY-MM 分组
    const groups = new Map();
    for (const item of items) {
      const ym = String(item.day_key || '').slice(0, 7) || '未知日期';
      if (!groups.has(ym)) groups.set(ym, []);
      groups.get(ym).push(item);
    }

    const htmlParts = [];
    for (const [ym, groupItems] of groups.entries()) {
      const [y, m] = ym.split('-');
      const monthTitle = m ? `${y}年${Number(m)}月` : ym;
      htmlParts.push(`
        <div class="month-group" data-month="${escHtml(ym)}">
          <div class="month-group-title">${escHtml(monthTitle)} · ${groupItems.length} 篇</div>
          <div class="month-group-cards">${groupItems.map(renderCardHTML).join('')}</div>
        </div>
      `);
    }
    feed.innerHTML = htmlParts.join('');

    const byId = new Map(items.map(item => [item.id, item]));
    feed.querySelectorAll('[data-note-id]').forEach(card => {
      const item = byId.get(card.dataset.noteId);
      card.querySelector('.entry').onclick = () => {
        if (item.can_read) openNoteDetail(item.owner_id, item.id);
        else showThreshold(item);
      };
      const jump = card.querySelector('.jump');
      if (jump) jump.onclick = () => openNoteDetail(item.owner_id, item.id, true);
    });
    highlightSelection();

    feed.querySelectorAll('[data-tts-id]').forEach(btn => {
      btn.addEventListener('click', e => {
        e.stopPropagation();
        toggleNoteTts(activeRoom, btn.dataset.ttsId);
      });
    });

    refreshTtsButtons();
  }

  function renderCardHTML(item) {
    const state = item.access_state;
    const id = escHtml(item.id);
    const day = Number(item.day_key.slice(-2));
    let title = escHtml(item.title || '无题');
    let summary = plainSnippet(item.content || item.excerpt || '');
    let time = formatTimeHM(item.created_at);
    if (state === 'sealed') {
      title = icon('lock') + ' 尚未向你开放';
      time = `第${Number(item.day_seq)}篇`;
      summary = '';
    } else if (state === 'locked_invited') {
      title = icon('key') + ' 暗号页  ›';
      summary = item.passphrase_hint || '作者没有留下文字提示，凭你们的默契试试吧';
    }
    const flags = [];
    if (state === 'owner') flags.push(STATUS_LABELS[item.status], item.is_frozen ? '已读固定' : '可编辑');
    if (state === 'locked_unlocked') flags.push('已解锁');
    if (item.can_read && !item.opened_by_me && state !== 'owner') flags.push('未读');
    if (item.has_new_comments) flags.push('新留言');
    return `<article class="note-card ${escHtml(state)}" data-note-id="${id}">
      <button class="entry">
        <span class="stamp"><b>${day}日</b> ${escHtml(time)}</span>
        <span class="entry-copy"><strong>${title}</strong>
          ${flags.length ? `<small>${escHtml(flags.join(' · '))}</small>` : ''}
          ${summary ? `<span class="summary">${escHtml(summary)}</span>` : ''}
        </span>
      </button>
      ${item.can_read ? `<div class="entry-actions">
        ${state !== 'owner' ? `<button data-tts-id="${id}">朗读</button>` : ''}
        <button class="jump">${icon('chat')} ${Number(item.comment_count) || 0} 条留言 ›</button>
      </div>` : ''}
    </article>`;
  }

  function highlightSelection() {
    $('notesFeed').querySelectorAll('.note-card').forEach(card => {
      card.querySelector('.entry').setAttribute('aria-current', String(card.dataset.noteId === selectedId));
    });
  }

  // 记住阅读区上缘附近的段落或留言。宽度变化后，原来的像素位置不再对应同一行。
  function rememberAnchor() {
    const body = $('detailBody');
    if (!openedDetailNote || !body.clientWidth) return;
    const rect = body.getBoundingClientRect();
    const block = document.elementFromPoint(rect.left + rect.width / 2, rect.top + 24)
      ?.closest('.detail-content > *, .comment-item');
    readingAnchor = { width: body.clientWidth, scroll: body.scrollTop };
    if (block && body.contains(block) && body.scrollTop > 0) {
      readingAnchor.group = block.classList.contains('comment-item') ? '#detailCommentsList' : '.detail-content';
      readingAnchor.index = Array.prototype.indexOf.call(block.parentElement.children, block);
      readingAnchor.offset = block.getBoundingClientRect().top - rect.top;
    }
  }

  function restoreAnchor(anchor) {
    const body = $('detailBody');
    const block = anchor?.group && body.querySelector(anchor.group)?.children[anchor.index];
    if (block) {
      body.scrollTop += block.getBoundingClientRect().top - body.getBoundingClientRect().top - anchor.offset;
    } else {
      body.scrollTop = anchor?.scroll || 0;
    }
    rememberAnchor();
  }

  // 只在明确点选后打开；两种布局使用同一个阅读节点，折叠时不请求详情。
  function closeDetailModal() {
    showThoughts(null);
    ++readingRequest;
    if (openedDetailNote) {
      rememberAnchor();
      readingPositions.set(openedDetailNote.id, readingAnchor);
      const text = $('commentInput')?.value;
      if (text) drafts.set(openedDetailNote.id, { text, reply: replyToComment?.id });
      else drafts.delete(openedDetailNote.id);
    }
    readingAnchor = null;
    selectedId = null;
    openedDetailNote = null;
    replyToComment = null;
    $('detailOverlay').classList.remove('show');
    $('detailBody').replaceChildren();
    highlightSelection();
  }

  function selectPage(id) {
    closeDetailModal();
    selectedId = id;
    highlightSelection();
    $('detailOverlay').classList.add('show');
    return readingRequest;
  }

  async function openNoteDetail(roomOwner, noteId, comments = false) {
    const request = selectPage(noteId);
    $('detailTitle').textContent = '翻页中…';
    try {
      const detail = await api('GET', `/api/rooms/${encodeURIComponent(roomOwner)}/notes/${encodeURIComponent(noteId)}?mark_opened=true`);
      if (request !== readingRequest) return;
      openedDetailNote = detail;
      const draft = drafts.get(noteId);
      replyToComment = detail.comments?.find(c => c.id === draft?.reply) || null;
      renderDetailModal(detail);
      if (draft && $('commentInput')) $('commentInput').value = draft.text;
      restoreAnchor(readingPositions.get(noteId));
      if (comments) jumpToComments();
      loadRoomNotes({ recordVisit: false });
    } catch (err) {
      if (request !== readingRequest) return;
      closeDetailModal();
      showToast(err.message || '还不能打开这一页');
    }
  }

  function jumpToComments() {
    $('detailBody').querySelector('.comments-section').scrollIntoView({ block: 'start' });
  }

  function showThreshold(item) {
    const request = selectPage(item.id);
    const body = $('detailBody');
    const sealed = item.access_state === 'sealed';
    $('detailTitle').textContent = sealed ? `${item.day_key} · 第${item.day_seq}篇` : formatFullDateTime(item.created_at);
    if (sealed) {
      body.innerHTML = `<div class="door">这一天在这里亮过一盏灯，<br>正文尚未向你开放。</div>`;
      return;
    }
    if (!item.can_unlock) return;
    body.innerHTML = `<form class="letter">
      <h2>暗号页 ${icon('lock')}</h2>
      <p>${escHtml(item.passphrase_hint || '凭你们的默契试试吧')}</p>
      <label>${icon('key')}<input aria-label="暗号" placeholder="输入暗号" autocomplete="off"></label>
      <button>揭开</button><small role="status"></small>
    </form>`;
    const form = body.querySelector('form');
    form.onsubmit = async e => {
      e.preventDefault();
      const guess = form.querySelector('input').value;
      const feedback = form.querySelector('small');
      if (!guess.trim()) {
        feedback.textContent = '先写下你猜到的暗号吧';
        return;
      }
      const submit = form.querySelector('button');
      if (submit.disabled) return;
      submit.disabled = true;
      try {
        const res = await api('POST', `/api/rooms/${encodeURIComponent(item.owner_id)}/notes/${encodeURIComponent(item.id)}/unlock`, { passphrase: guess });
        if (request !== readingRequest) return;
        if (res.unlocked && res.note) {
          openedDetailNote = res.note;
          renderDetailModal(res.note);
          loadRoomNotes({ recordVisit: false });
        } else feedback.textContent = res.message || '还没打开';
      } catch (err) {
        feedback.textContent = err.message || '还没打开';
      } finally {
        submit.disabled = false;
      }
    };
  }

  function renderDetailModal(note) {
    const request = readingRequest;
    const body = $('detailBody');
    const position = readingAnchor;
    const focused = document.activeElement === $('commentInput');
    const draft = $('commentInput')?.value || '';
    $('detailTitle').textContent = formatFullDateTime(note.created_at);
    const isOwner = note.access_state === 'owner';
    const statusText = note.access_state === 'locked_unlocked'
      ? '暗号页 · 已解锁'
      : (STATUS_LABELS[note.status] || note.status);

    let freezeHtml = '';
    if (isOwner) {
      if (note.is_frozen) {
        const whoList = (note.opened_readers || []).map(r => `${actorName(r.viewer_id)}`).join('、');
        freezeHtml = `
          <div class="detail-freeze-banner">
            原文已固定：<strong>${escHtml(whoList || '受邀者')}</strong> 已实际读过正文，标题、正文与心情不能无痕修改，也不再撤回已读者的可见权限。你可以继续补充留言、扩邀新读者，或基于此篇另写关联新笔记。
          </div>`;
      } else {
        freezeHtml = `
          <div class="detail-freeze-banner mutable">
            目前还没有受邀者实际读过正文：你可以随时修改标题正文、调整可见范围或流转状态（私人页 ⇄ 暗号页 ⇄ 日记）。
          </div>`;
      }
    } else if (note.is_frozen) {
      freezeHtml = `<div class="detail-freeze-banner">你已打开过这篇正文：作者为你保留了永久可见权，原文也会保持此刻的原貌。</div>`;
    }

    let passphraseHtml = '';
    if (isOwner && note.status === 'locked') {
      const pwText = note.passphrase
        ? `暗号：<strong>${escHtml(note.passphrase)}</strong>`
        : '暗号：未保留原文（写于支持查看原暗号之前，未读前可编辑重设）';
      const hintPart = note.passphrase_hint ? ` · 提示：${escHtml(note.passphrase_hint)}` : '';
      passphraseHtml = `<div class="detail-expect-banner">${pwText}${hintPart}</div>`;
    }

    let refHtml = '';
    if (note.referenced_note) {
      const ref = note.referenced_note;
      if (ref.accessible) {
        refHtml = `<button type="button" class="detail-ref-link" data-jump-note="${escHtml(ref.id)}" data-jump-owner="${escHtml(ref.owner_id)}">关联笔记：《${escHtml(ref.title || '无题')}》（${escHtml(ref.day_key)}）</button>`;
      } else {
        refHtml = `<div class="detail-expect-banner">关联了一篇 ${escHtml(ref.day_key)} 的旧笔记（当前未向你开放正文）</div>`;
      }
    }

    const ownerButtons = isOwner
      ? `<div class="detail-owner-actions">
          <button type="button" class="btn-secondary" id="detailEditBtn">${note.is_frozen ? '调整权限 / 流转' : '编辑 / 切换状态'}</button>
          <button type="button" class="btn-secondary" id="detailFollowBtn">+ 基于这篇续写</button>
          ${!note.is_frozen ? '<button type="button" class="btn-secondary" id="detailDeleteBtn" style="color:var(--danger)">删除</button>' : ''}
        </div>`
      : '';

    const ttsSection = note.owner_id !== 'user'
      ? `<div><button type="button" class="note-mini-btn" data-tts-id="${escHtml(note.id)}">▶ 听 TA 念给你听</button></div>`
      : '';

    const comments = note.comments || [];
    const commentsHtml = comments.length
      ? comments.map(c => renderCommentHTML(c)).join('')
      : '<div style="font-size:12px;color:var(--text3);">还没有留言，留一句给彼此看吧。</div>';

    const canCommentHtml = note.can_comment
      ? `
        <div class="comment-reply-banner" id="replyBanner" ${replyToComment ? '' : 'hidden'}>
          <span>回复 ${escHtml(replyToComment?.author_label || '')}：${escHtml(plainSnippet(replyToComment?.content || '', 36))}</span>
          <button type="button" class="note-mini-btn" id="cancelReplyBtn">取消回复</button>
        </div>
        <form class="comment-compose" id="commentForm">
          <textarea id="commentInput" placeholder="写下留言…"></textarea>
          <div style="display:flex;justify-content:flex-end;">
            <button type="submit" class="btn-primary">发送留言</button>
          </div>
        </form>`
      : `<div style="font-size:12px;color:var(--text3);">作者本篇未向你开放留言权限。</div>`;

    $('detailBody').innerHTML = `
      <div class="reading-heading">
        <h1>${escHtml(note.title || '无题')}</h1>
        ${ttsSection}
        <details class="note-more">
          <summary aria-label="日记信息与操作">…</summary>
          <div class="note-options">
            <div class="detail-meta-bar">
              <span>${escHtml(statusText)}</span>
              ${note.mood ? `<span>${escHtml(note.mood)}</span>` : ''}
              ${isOwner ? `<span>可见：${note.readers?.length ? note.readers.map(actorName).map(escHtml).join('、') : '仅自己'}</span>
              <span>可留言：${note.commenters?.length ? note.commenters.map(actorName).map(escHtml).join('、') : '仅作者'}</span>` : ''}
            </div>
            <div class="reading-tools"><span>${escHtml(note.response_expectation_label || '')}</span>
              <button class="note-mini-btn jump">${icon('chat')} 留言 ${comments.length}</button>
            </div>
            ${passphraseHtml}
            ${freezeHtml}
            ${ownerButtons}
          </div>
        </details>
      </div>
      ${refHtml}
      <div class="detail-content chatroom-md">${renderMarkdownBody(note.content)}</div>
      <section class="comments-section">
        <h4>留言 · ${comments.length}</h4>
        <div id="detailCommentsList" style="display:flex;flex-direction:column;gap:8px;">${commentsHtml}</div>
        ${canCommentHtml}
      </section>
    `;

    body.querySelector('.jump').onclick = () => {
      body.querySelector('.note-more').open = false;
      jumpToComments();
    };
    if ($('commentInput')) $('commentInput').value = draft;
    if (focused) $('commentInput')?.focus({ preventScroll: true });
    restoreAnchor(position);
    // 绑定详情内事件
    $('detailBody').querySelector('[data-jump-note]')?.addEventListener('click', e => {
      const btn = e.currentTarget;
      openNoteDetail(btn.dataset.jumpOwner, btn.dataset.jumpNote);
    });
    $('detailBody').querySelector('[data-tts-id]')?.addEventListener('click', () => {
      toggleNoteTts(note.owner_id, note.id);
    });
    $('detailEditBtn')?.addEventListener('click', () => {
      const snapshot = note;
      closeDetailModal();
      openComposer(snapshot);
    });
    $('detailFollowBtn')?.addEventListener('click', () => {
      const refId = note.id;
      closeDetailModal();
      openComposer(null, { referencedNoteId: refId });
    });
    $('detailDeleteBtn')?.addEventListener('click', async () => {
      if (await deleteUserNote(note.id)) closeDetailModal();
    });

    $('detailCommentsList').querySelectorAll('[data-reply-cid]').forEach(btn => {
      btn.addEventListener('click', () => {
        const cid = btn.dataset.replyCid;
        replyToComment = comments.find(x => x.id === cid) || null;
        const banner = $('replyBanner');
        if (banner && replyToComment) {
          banner.hidden = false;
          banner.querySelector('span').textContent = `回复 ${replyToComment.author_label || actorName(replyToComment.author_id)}：${plainSnippet(replyToComment.content, 36)}`;
        }
        $('commentInput')?.focus();
      });
    });

    $('cancelReplyBtn')?.addEventListener('click', () => {
      replyToComment = null;
      if ($('replyBanner')) $('replyBanner').hidden = true;
    });

    $('detailCommentsList').querySelectorAll('[data-edit-cid]').forEach(btn => {
      btn.addEventListener('click', async () => {
        const cid = btn.dataset.editCid;
        const target = comments.find(x => x.id === cid);
        if (!target) return;
        const nextText = await askOnPaper('修改留言（保存后标为已编辑）', target.content);
        if (nextText === null) return;
        if (!nextText.trim()) {
          showToast('留言内容不能为空');
          return;
        }
        try {
          const res = await api('PUT', `/api/rooms/${encodeURIComponent(note.owner_id)}/notes/${encodeURIComponent(note.id)}/comments/${encodeURIComponent(cid)}`, {
            content: nextText.trim(),
          });
          if (request === readingRequest && res.note) {
            openedDetailNote = res.note;
            renderDetailModal(res.note);
            loadRoomNotes({ recordVisit: false });
          }
        } catch (err) {
          showToast(err.message || '编辑留言失败');
        }
      });
    });

    $('commentForm')?.addEventListener('submit', async e => {
      e.preventDefault();
      const input = $('commentInput');
      const text = input.value.trim();
      if (!text || input.readOnly) return;
      input.readOnly = true;
      try {
        const res = await api('POST', `/api/rooms/${encodeURIComponent(note.owner_id)}/notes/${encodeURIComponent(note.id)}/comments`, {
          content: text,
          reply_to_comment_id: replyToComment?.id || null,
        });
        if (res.note && drafts.get(note.id)?.text.trim() === text) drafts.delete(note.id);
        if (request === readingRequest && res.note) {
          $('commentInput').value = '';
          replyToComment = null;
          openedDetailNote = res.note;
          renderDetailModal(res.note);
          loadRoomNotes({ recordVisit: false });
        }
      } catch (err) {
        showToast(err.message || '留言失败');
      } finally {
        input.readOnly = false;
      }
    });

    refreshTtsButtons();
  }

  function renderCommentHTML(c) {
    const editedMark = c.edited_at ? '<span class="comment-edited">（已编辑）</span>' : '';
    const replyQuote = c.reply_to_preview
      ? `<div class="comment-quote">↩ 回复 ${escHtml(c.reply_to_preview.author_label)}：${escHtml(c.reply_to_preview.excerpt)}</div>`
      : '';
    const canEdit = c.author_id === 'user';
    const actions = openedDetailNote?.can_comment || canEdit
      ? `<div class="comment-actions">
          ${openedDetailNote?.can_comment ? `<button type="button" class="note-mini-btn" data-reply-cid="${escHtml(c.id)}">回复</button>` : ''}
          ${canEdit ? `<button type="button" class="note-mini-btn" data-edit-cid="${escHtml(c.id)}">编辑</button>` : ''}
        </div>`
      : '';
    return `
      <div class="comment-item">${avatar(c.author_id)}
        <div class="comment-head">
          <span><span class="comment-author">${escHtml(c.author_label || actorName(c.author_id))}</span>${editedMark}</span>
          <span>${escHtml(formatFullDateTime(c.created_at))}</span>
        </div>
        ${replyQuote}
        <div class="comment-text">${escHtml(c.content)}</div>
        ${actions}
      </div>`;
  }

  function askOnPaper(title, text) {
    const dialog = $('paperDialog');
    const input = dialog.querySelector('textarea');
    input.hidden = text === undefined;
    input.value = text || '';
    dialog.querySelector('label').textContent = title;
    dialog.returnValue = '';
    dialog.showModal();
    return new Promise(resolve => {
      dialog.onclose = () => resolve(dialog.returnValue === 'ok' ? (input.hidden || input.value) : null);
    });
  }

  async function deleteUserNote(noteId) {
    if (!await askOnPaper('确定删除这篇尚未被读过的笔记吗？')) return false;
    try {
      await api('DELETE', `/api/rooms/user/notes/${encodeURIComponent(noteId)}`);
      showToast('已删除');
      await loadOverview();
      await loadRoomNotes({ recordVisit: false });
      return true;
    } catch (err) {
      showToast(err.message || '删除失败');
      return false;
    }
  }

  // ── 编辑器 / 权限设置弹窗 ─────────────────────────────────

  async function openComposer(existingNote = null, opts = {}) {
    editorNote = existingNote;
    readersTouched = Boolean(existingNote);
    commentersTouched = Boolean(existingNote);

    if (!userNotesCache.length) {
      try {
        const res = await api('GET', '/api/rooms/user/notes?filter=all&record_visit=false');
        userNotesCache = (res.items || []).filter(i => i.access_state === 'owner');
      } catch (_) {}
    }

    const refSel = $('noteRefSelect');
    const options = userNotesCache
      .filter(n => !existingNote || n.id !== existingNote.id)
      .slice(0, 60)
      .map(n => `<option value="${escHtml(n.id)}">${escHtml(n.day_key)} · 《${escHtml(n.title || '无题')}》</option>`)
      .join('');
    refSel.innerHTML = `<option value="">不关联</option>${options}`;

    const isFrozen = Boolean(existingNote?.is_frozen);
    const openedSet = new Set((existingNote?.opened_readers || []).map(r => r.viewer_id));

    $('composerHeading').textContent = existingNote
      ? (isFrozen ? '调整笔记权限与流转' : '编辑笔记')
      : '在知的房间写一篇新笔记';

    const notice = $('composerFreezeNotice');
    if (isFrozen) {
      notice.hidden = false;
      notice.textContent = '这篇笔记已有受邀者读过正文：标题、正文、心情、暗号与关联笔记已固定；你仍可扩邀新读者、调整留言权与回应期待，或把暗号页公开成日记。';
    } else {
      notice.hidden = true;
    }

    editorStatus = existingNote?.status || 'private';
    $('noteTitleInput').value = existingNote?.title || '';
    $('noteMoodInput').value = existingNote?.mood || '';
    $('noteContentInput').value = existingNote?.content || '';
    $('notePassphraseInput').value = existingNote?.status === 'locked' ? (existingNote.passphrase || '') : '';
    $('notePassphraseInput').placeholder = existingNote?.status === 'locked'
      ? (existingNote.passphrase ? '输入开启这一页的暗号' : (isFrozen ? '历史旧笔记未保留暗号原文' : '留空则保持原暗号，输入新词则更换暗号'))
      : '输入开启这一页的暗号';
    $('noteHintInput').value = existingNote?.passphrase_hint || '';
    $('noteExpectSelect').value = existingNote?.response_expectation || 'open';
    refSel.value = existingNote?.referenced_note_id || opts.referencedNoteId || '';

    $('noteTitleInput').disabled = isFrozen;
    $('noteMoodInput').disabled = isFrozen;
    $('noteContentInput').disabled = isFrozen;
    $('notePassphraseInput').disabled = isFrozen;
    $('noteHintInput').disabled = isFrozen;
    refSel.disabled = isFrozen;

    const initReaders = new Set(existingNote?.readers || []);
    const initCommenters = new Set(existingNote?.commenters || []);
    document.querySelectorAll('#readersCheckboxes input').forEach(cb => {
      cb.checked = initReaders.has(cb.value);
      cb.disabled = isFrozen && openedSet.has(cb.value);
    });
    document.querySelectorAll('#commentersCheckboxes input').forEach(cb => {
      cb.checked = initCommenters.has(cb.value);
      cb.disabled = false;
    });

    syncEditorStatusUI();
    $('composerOverlay').classList.add('show');
  }

  function closeComposer() {
    $('composerOverlay').classList.remove('show');
    editorNote = null;
  }

  function syncEditorStatusUI() {
    const isFrozen = Boolean(editorNote?.is_frozen);
    document.querySelectorAll('#statusSegment .status-seg-btn').forEach(btn => {
      const st = btn.dataset.status;
      btn.classList.toggle('active', st === editorStatus);
      let disabled = false;
      if (isFrozen) {
        if (st === 'private') disabled = true;
        if (editorNote?.status === 'diary' && st === 'locked') disabled = true;
      }
      btn.disabled = disabled;
    });

    $('lockedFieldsGroup').hidden = editorStatus !== 'locked';
    $('lockedFieldsGroup').style.display = editorStatus === 'locked' ? 'flex' : 'none';
    $('permGridGroup').style.display = editorStatus === 'private' ? 'none' : 'grid';
  }

  function getCheckedValues(selector) {
    return Array.from(document.querySelectorAll(`${selector} input:checked`)).map(cb => cb.value);
  }

  async function submitComposer(e) {
    e.preventDefault();
    const isFrozen = Boolean(editorNote?.is_frozen);
    const readers = editorStatus === 'private' ? [] : getCheckedValues('#readersCheckboxes');
    const commenters = editorStatus === 'private' ? [] : getCheckedValues('#commentersCheckboxes');

    const payload = {
      status: editorStatus,
      readers,
      commenters,
      response_expectation: $('noteExpectSelect').value,
    };
    if (!isFrozen) {
      payload.title = $('noteTitleInput').value;
      payload.mood = $('noteMoodInput').value;
      payload.content = $('noteContentInput').value;
      payload.referenced_note_id = $('noteRefSelect').value || '';
      if (editorStatus === 'locked') {
        payload.passphrase = $('notePassphraseInput').value;
        payload.passphrase_hint = $('noteHintInput').value;
      }
    }

    try {
      if (editorNote) {
        await api('PUT', `/api/rooms/user/notes/${encodeURIComponent(editorNote.id)}`, payload);
        showToast('已更新');
      } else {
        await api('POST', '/api/rooms/user/notes', payload);
        showToast('已写入知的房间');
      }
      closeComposer();
      closeDetailModal();
      activeRoom = 'user';
      loadThoughtCards();
      renderRoomTabs();
      renderFilters();
      await loadOverview();
      await loadRoomNotes({ recordVisit: false });
    } catch (err) {
      showToast(err.message || '保存失败');
    }
  }

  // ── 语音朗读 ──────────────────────────────────────────────

  function refreshTtsButtons() {
    document.querySelectorAll('[data-tts-id]').forEach(btn => {
      const id = btn.dataset.ttsId;
      const playing = roomTtsPlayingId === id && !roomTtsAudio.paused;
      const loading = roomTtsLoadingId === id;
      btn.innerHTML = loading ? '生成中…' : (playing ? '停止' : icon('sound') + ' 朗读');
      btn.classList.toggle('playing', playing);
    });
  }

  async function toggleNoteTts(roomOwner, noteId) {
    if (roomTtsPlayingId === noteId && !roomTtsAudio.paused) {
      roomTtsAudio.pause();
      roomTtsPlayingId = null;
      refreshTtsButtons();
      return;
    }
    roomTtsAudio.pause();
    roomTtsLoadingId = noteId;
    roomTtsPlayingId = null;
    refreshTtsButtons();
    try {
      const res = await api('POST', `/api/rooms/${encodeURIComponent(roomOwner)}/notes/${encodeURIComponent(noteId)}/tts`, {});
      roomTtsLoadingId = null;
      roomTtsPlayingId = noteId;
      roomTtsAudio.src = `${res.url}?t=${Date.now()}`;
      await roomTtsAudio.play();
    } catch (err) {
      roomTtsLoadingId = null;
      roomTtsPlayingId = null;
      showToast(err.message || '朗读失败');
    } finally {
      refreshTtsButtons();
    }
  }

  // ── 近期想法抽屉（只读非隐私的岚 / Lumi 脑海念头） ────────────────

  let thoughtPanel = null;
  function showThoughts(panel) {
    thoughtPanel = panel;
    $('thoughtsDrawer').hidden = !panel;
    $('longThoughtsBtn').setAttribute('aria-expanded', String(panel === 'long'));
    $('recentThoughtsBtn').setAttribute('aria-expanded', String(panel === 'recent'));
    if (!panel) return;
    $('thoughtsDrawer').scrollTop = 0;
    $('recentThoughtsList').hidden = panel !== 'recent';
    $('thoughtCardsSection').hidden = panel !== 'long';
    renderRecentThoughts();
    if (panel === 'long') loadThoughtCards();
    else loadRecentThoughts();
  }

  function thoughtActorLabel(actor) {
    const fallback = actor === 'connor' ? 'Lumi' : '岚';
    const rooms = overviewData?.rooms || [];
    const matched = rooms.find(r => r.owner_id === actor);
    return matched?.owner_name || fallback;
  }

  function renderRecentThoughts() {
    const titleEl = $('thoughtsDrawerTitle');
    if (titleEl) {
      titleEl.textContent = thoughtPanel === 'long' ? '长期想法' : '近期想法';
    }
    document.querySelectorAll('#thoughtsActorTabs .thought-actor-btn').forEach(btn => {
      const actor = btn.dataset.thoughtActor;
      const count = (thoughtItemsByActor[actor] || []).length;
      btn.classList.toggle('active', actor === activeThoughtActor);
      btn.textContent = thoughtPanel !== 'long' && count ? `${thoughtActorLabel(actor)} (${count})` : thoughtActorLabel(actor);
    });
    const items = thoughtItemsByActor[activeThoughtActor] || [];
    const list = $('recentThoughtsList');
    if (!items.length) {
      list.innerHTML = `<div style="font-size:12px;color:var(--text3);padding:6px 0;">${escHtml(thoughtActorLabel(activeThoughtActor))}现在没有特别留在心里的念头。</div>`;
      return;
    }
    list.innerHTML = items.map(item => `
      <article class="thought-item">
        <div class="thought-meta">
          <span>${escHtml(formatFullDateTime(item.updated_at || item.created_at))} · ${escHtml(THOUGHT_ACTIONS[item.source_action] || '自主活动')}</span>
          <div class="thought-actions">
            <button type="button" class="thought-action-btn" data-thought-promote="${escHtml(item.id)}" data-target="memory_card">存长期卡</button>
            <button type="button" class="thought-action-btn" data-thought-promote="${escHtml(item.id)}" data-target="private_note">移私人页</button>
            <button type="button" class="thought-dismiss" data-thought-id="${escHtml(item.id)}">归档</button>
          </div>
        </div>
        <div>${escHtml(item.content)}</div>
      </article>
    `).join('');
    list.querySelectorAll('[data-thought-promote]').forEach(btn => {
      btn.addEventListener('click', async () => {
        const thoughtId = btn.dataset.thoughtPromote;
        const target = btn.dataset.target || 'memory_card';
        btn.disabled = true;
        try {
          await api(
            'POST',
            `/api/idle-autonomy/recent-thoughts/${encodeURIComponent(thoughtId)}/promote?actor=${encodeURIComponent(activeThoughtActor)}`,
            { target },
          );
          await loadRecentThoughts();
          if (target === 'memory_card') {
            await loadThoughtCards();
            showToast('已升格为长期想法卡并同步记忆库');
          } else {
            loadOverview().catch(() => {});
            showToast('已转存为对方房间私人页（仅对方可见）');
          }
        } catch (err) {
          showToast(err.message || '转移失败');
        } finally {
          btn.disabled = false;
        }
      });
    });
    list.querySelectorAll('[data-thought-id]').forEach(btn => {
      btn.addEventListener('click', async () => {
        try {
          await api('DELETE', `/api/idle-autonomy/recent-thoughts/${encodeURIComponent(btn.dataset.thoughtId)}?actor=${encodeURIComponent(activeThoughtActor)}`);
          await loadRecentThoughts();
        } catch (_) { showToast('归档失败'); }
      });
    });
  }

  async function loadRecentThoughts() {
    try {
      const [aionRes, connorRes] = await Promise.all([
        api('GET', '/api/idle-autonomy/recent-thoughts?actor=aion&limit=20'),
        api('GET', '/api/idle-autonomy/recent-thoughts?actor=connor&limit=20'),
      ]);
      const pick = res => (res.items || []).filter(item => item.status === 'active' || item.status === 'resting');
      thoughtItemsByActor = {
        aion: pick(aionRes),
        connor: pick(connorRes),
      };
      const total = thoughtItemsByActor.aion.length + thoughtItemsByActor.connor.length;
      $('recentThoughtCount').textContent = total ? String(total) : '';
      renderRecentThoughts();
    } catch (_) {
      $('recentThoughtsList').innerHTML = '<div style="font-size:12px;color:var(--text3);">近期想法暂时无法读取。</div>';
    }
  }

  // ── 长期想法映射区（AI 房间专属，直连记忆卡片库） ───────────────

  function renderThoughtCards() {
    const section = $('thoughtCardsSection');
    if (!section) return;
    if (activeThoughtActor !== 'aion' && activeThoughtActor !== 'connor') {
      section.hidden = true;
      return;
    }
    section.hidden = false;
    const ownerLabel = thoughtActorLabel(activeThoughtActor);
    $('thoughtCardsTitle').textContent = `${ownerLabel}的想法卡（${thoughtCards.length}）`;
    const list = $('thoughtCardsList');
    if (!thoughtCards.length) {
      list.innerHTML = `<div class="rooms-empty" style="padding:14px 10px;">${escHtml(ownerLabel)}还没有长期想法卡片。从近期想法「存长期卡」、或点右上角新增，都会直接写入对应记忆库。</div>`;
      return;
    }
    list.innerHTML = thoughtCards.map(card => {
      const ts = Number(card.updated_at || card.created_at || 0);
      const timeText = Number.isFinite(ts) && ts > 0 ? formatFullDateTime(ts) : '';
      const storeLabel = card.store === 'chatroom' ? 'Lumi 想法卡' : '岚的想法卡';
      const staleLabel = (card.embedding_stale || card.embedding_ready === false) ? ' · 向量待重建' : '';
      return `
        <article class="thought-card-row">
          <div class="thought-card-top">
            <span>${escHtml(storeLabel)}${timeText ? ` · 更新于 ${escHtml(timeText)}` : ''}${escHtml(staleLabel)}</span>
            <div class="thought-actions">
              <button type="button" class="thought-action-btn" data-card-edit="${escHtml(card.id)}">编辑</button>
              <button type="button" class="thought-dismiss" data-card-archive="${escHtml(card.id)}">归档</button>
            </div>
          </div>
          <div class="thought-card-body">${escHtml(card.content)}</div>
          ${card.keywords ? `<div class="thought-card-kw">关键词：${escHtml(card.keywords)}</div>` : ''}
        </article>
      `;
    }).join('');

    list.querySelectorAll('[data-card-edit]').forEach(btn => {
      btn.addEventListener('click', () => {
        const matched = thoughtCards.find(c => String(c.id) === String(btn.dataset.cardEdit));
        if (matched) openThoughtCardModal(matched);
      });
    });
    list.querySelectorAll('[data-card-archive]').forEach(btn => {
      btn.addEventListener('click', () => archiveThoughtCard(btn.dataset.cardArchive));
    });
  }

  async function loadThoughtCards() {
    if (thoughtPanel !== 'long') return;
    const reqRoom = activeThoughtActor;
    if ($('thoughtCardsSection').dataset.owner !== reqRoom) {
      $('thoughtCardsSection').dataset.owner = reqRoom;
      thoughtCards = [];
      renderThoughtCards();
    }
    if (reqRoom !== 'aion' && reqRoom !== 'connor') {
      thoughtCards = [];
      renderThoughtCards();
      return;
    }
    try {
      const res = await api('GET', `/api/rooms/${encodeURIComponent(reqRoom)}/thought-cards?limit=40`);
      if (reqRoom !== activeThoughtActor || thoughtPanel !== 'long') return;
      thoughtCards = Array.isArray(res.cards) ? res.cards : [];
      renderThoughtCards();
    } catch (err) {
      if (reqRoom !== activeThoughtActor || thoughtPanel !== 'long') return;
      $('thoughtCardsSection').hidden = false;
      $('thoughtCardsList').innerHTML = `<div class="rooms-empty" style="padding:14px 10px;">长期想法加载失败：${escHtml(err.message || '请稍后再试')}</div>`;
    }
  }

  function openThoughtCardModal(card) {
    if (activeThoughtActor !== 'aion' && activeThoughtActor !== 'connor') return;
    editingThoughtCardId = card ? card.id : null;
    $('thoughtCardHeading').textContent = card ? `编辑 ${thoughtActorLabel(activeThoughtActor)}的长期想法卡` : `为 ${thoughtActorLabel(activeThoughtActor)} 新增长期想法卡`;
    $('thoughtCardContent').value = card?.content || '';
    $('thoughtCardKeywords').value = card?.keywords || '';
    $('thoughtCardOverlay').classList.add('show');
    setTimeout(() => $('thoughtCardContent').focus(), 40);
  }

  function closeThoughtCardModal() {
    editingThoughtCardId = null;
    $('thoughtCardOverlay').classList.remove('show');
  }

  async function submitThoughtCard(e) {
    e.preventDefault();
    if (activeThoughtActor !== 'aion' && activeThoughtActor !== 'connor') return;
    const content = $('thoughtCardContent').value.trim();
    const keywords = $('thoughtCardKeywords').value.trim();
    if (content.length < 4) {
      showToast('长期想法内容至少需要 4 个字');
      $('thoughtCardContent').focus();
      return;
    }
    const saveBtn = $('saveThoughtCardBtn');
    saveBtn.disabled = true;
    try {
      const payload = { content, keywords };
      if (editingThoughtCardId) {
        const saved = await api('PUT', `/api/rooms/${encodeURIComponent(activeThoughtActor)}/thought-cards/${encodeURIComponent(editingThoughtCardId)}`, payload);
        if (saved?.card?.embedding_stale) {
          showToast('长期想法卡正文已更新，但向量重算失败，暂时沿用旧向量索引');
        } else if (saved?.card?.embedding_ready === false) {
          showToast('长期想法卡已保存；向量暂未生成，可稍后重建索引');
        } else {
          showToast('长期想法卡已更新并同步记忆库');
        }
      } else {
        const saved = await api('POST', `/api/rooms/${encodeURIComponent(activeThoughtActor)}/thought-cards`, payload);
        if (saved?.card?.embedding_ready === false) {
          showToast('已新增长期想法卡；向量暂未生成，可稍后重建索引');
        } else {
          showToast('已新增长期想法卡并同步记忆库');
        }
      }
      closeThoughtCardModal();
      await loadThoughtCards();
    } catch (err) {
      showToast(err.message || '保存长期想法卡失败');
    } finally {
      saveBtn.disabled = false;
    }
  }

  async function archiveThoughtCard(cardId) {
    if (activeThoughtActor !== 'aion' && activeThoughtActor !== 'connor') return;
    try {
      await api('DELETE', `/api/rooms/${encodeURIComponent(activeThoughtActor)}/thought-cards/${encodeURIComponent(cardId)}`);
      await loadThoughtCards();
      showToast('长期想法卡已归档（记忆库同步归档）');
    } catch (err) {
      showToast(err.message || '归档失败');
    }
  }

  // ── 事件绑定与初始化 ──────────────────────────────────────

  // WebView 弹键盘时布局高度不变，嵌在聊天页时还需考虑外层可见区域。
  function fitKeyboard() {
    const view = window.visualViewport;
    let top = view.offsetTop;
    let bottom = top + view.height;
    if (window.frameElement && window.parent.visualViewport) {
      const parentView = window.parent.visualViewport;
      const offset = parentView.offsetTop - window.frameElement.getBoundingClientRect().top;
      top = Math.max(top, offset);
      bottom = Math.min(bottom, offset + parentView.height);
    }
    const height = Math.max(0, bottom - top);
    document.body.classList.toggle('keyboard', height < window.innerHeight - 100);
    document.body.style.setProperty('--view-top', `${top}px`);
    document.body.style.setProperty('--view-height', `${height}px`);
  }

  function bindEvents() {
    if (window.visualViewport) {
      const views = [window.visualViewport];
      if (window.frameElement && window.parent.visualViewport) views.push(window.parent.visualViewport);
      for (const view of views) {
        view.addEventListener('resize', fitKeyboard);
        view.addEventListener('scroll', fitKeyboard);
      }
      window.addEventListener('pagehide', () => {
        for (const view of views) {
          view.removeEventListener('resize', fitKeyboard);
          view.removeEventListener('scroll', fitKeyboard);
        }
      }, { once: true });
      fitKeyboard();
    }
    document.querySelectorAll('[data-icon]').forEach(el => { el.innerHTML = icon(el.dataset.icon); });
    for (const [toggle, panel] of [['monthToggle','months'], ['searchToggle','roomSearchInput'], ['filterToggle','filterPills']]) {
      $(toggle).onclick = () => {
        $(panel).hidden = !$(panel).hidden;
        $(toggle).setAttribute('aria-expanded', String(!$(panel).hidden));
        if (!$(panel).hidden && panel === 'roomSearchInput') $(panel).focus();
      };
    }
    const reader = $('detailBody');
    reader.addEventListener('scroll', () => {
      if (!readingAnchor || readingAnchor.width === reader.clientWidth) rememberAnchor();
    }, { passive: true });
    new ResizeObserver(() => {
      if (readingAnchor && reader.clientWidth && reader.clientWidth !== readingAnchor.width) {
        restoreAnchor(readingAnchor);
      }
    }).observe(reader);
    const directory = document.querySelector('.rooms-page');
    directory.addEventListener('scroll', () => {
      if (activeMonth) return;
      const top = document.querySelector('.tools').getBoundingClientRect().bottom;
      const current = [...directory.querySelectorAll('.month-group')].find(group => group.getBoundingClientRect().bottom > top);
      if (current && current.dataset.month !== $('monthLabel').dataset.month) {
        $('monthLabel').dataset.month = current.dataset.month;
        $('monthLabel').textContent = current.dataset.month.replace('-', '年') + '月';
      }
    }, { passive: true });
    $('newNoteBtn').addEventListener('click', () => openComposer(null));
    $('closeDetailBtn').addEventListener('click', closeDetailModal);
    $('detailOverlay').addEventListener('click', e => {
      if (e.target.id === 'detailOverlay') closeDetailModal();
    });
    $('closeComposerBtn').addEventListener('click', closeComposer);
    $('cancelComposerBtn').addEventListener('click', closeComposer);
    $('composerOverlay').addEventListener('click', e => {
      if (e.target.id === 'composerOverlay') closeComposer();
    });
    $('composerForm').addEventListener('submit', submitComposer);

    document.querySelectorAll('#statusSegment .status-seg-btn').forEach(btn => {
      btn.addEventListener('click', () => {
        if (btn.disabled) return;
        const nextStatus = btn.dataset.status;
        editorStatus = nextStatus;
        if (!editorNote && !readersTouched) {
          const checkReader = nextStatus === 'diary' || nextStatus === 'locked';
          document.querySelectorAll('#readersCheckboxes input').forEach(cb => {
            cb.checked = nextStatus === 'private' ? false : (checkReader && cb.value === 'aion');
          });
        }
        if (!editorNote && !commentersTouched) {
          const checkedReaders = new Set(getCheckedValues('#readersCheckboxes'));
          document.querySelectorAll('#commentersCheckboxes input').forEach(cb => {
            cb.checked = nextStatus === 'private' ? false : checkedReaders.has(cb.value);
          });
        }
        syncEditorStatusUI();
      });
    });

    document.querySelectorAll('#readersCheckboxes input').forEach(cb => {
      cb.addEventListener('change', () => { readersTouched = true; });
    });
    document.querySelectorAll('#commentersCheckboxes input').forEach(cb => {
      cb.addEventListener('change', () => { commentersTouched = true; });
    });

    $('ackAlertsBtn').addEventListener('click', async () => {
      try {
        await api('POST', '/api/rooms/user/events/ack', {});
        $('roomAlerts').hidden = true;
        await loadOverview();
      } catch (err) { showToast(err.message || '操作失败'); }
    });

    const visibleMonth = () => activeMonth || $('monthLabel').dataset.month || '';
    $('prevMonthBtn').addEventListener('click', () => {
      activeMonth = shiftMonth(visibleMonth(), -1);
      activeDate = '';
      renderMonthBar();
      loadRoomNotes({ recordVisit: false });
    });
    $('nextMonthBtn').addEventListener('click', () => {
      activeMonth = shiftMonth(visibleMonth(), 1);
      activeDate = '';
      renderMonthBar();
      loadRoomNotes({ recordVisit: false });
    });
    $('allMonthBtn').addEventListener('click', () => {
      activeMonth = '';
      activeDate = '';
      renderMonthBar();
      loadRoomNotes({ recordVisit: false });
    });
    $('toggleCalBtn').addEventListener('click', () => {
      calendarVisible = !calendarVisible;
      if (calendarVisible && !activeMonth) {
        activeMonth = visibleMonth() || currentMonthStr();
        renderMonthBar();
        loadRoomNotes({ recordVisit: false });
      } else {
        renderMiniCalendar();
      }
    });
    $('selectedDateChip').addEventListener('click', () => {
      activeDate = '';
      renderMonthBar();
      loadRoomNotes({ recordVisit: false });
    });

    $('roomSearchInput').addEventListener('input', e => {
      searchQuery = e.target.value;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => loadRoomNotes({ recordVisit: false }), 240);
    });

    for (const panel of ['recent', 'long']) {
      const button = $(panel + 'ThoughtsBtn');
      button.onclick = () => {
        if (!thoughtPanel && ['aion','connor'].includes(activeRoom)) activeThoughtActor = activeRoom;
        showThoughts(thoughtPanel === panel ? null : panel);
      };
      document.querySelector(`[data-panel="${panel}"]`).onclick = () => button.click();
    }
    document.querySelectorAll('#thoughtsActorTabs .thought-actor-btn').forEach(btn => {
      btn.onclick = () => {
        activeThoughtActor = btn.dataset.thoughtActor;
        showThoughts(thoughtPanel);
      };
    });
    $('closeThoughtsBtn').onclick = () => showThoughts(null);

    $('newThoughtCardBtn').addEventListener('click', () => openThoughtCardModal(null));
    $('closeThoughtCardBtn').addEventListener('click', closeThoughtCardModal);
    $('cancelThoughtCardBtn').addEventListener('click', closeThoughtCardModal);
    $('thoughtCardOverlay').addEventListener('click', e => {
      if (e.target.id === 'thoughtCardOverlay') closeThoughtCardModal();
    });
    $('thoughtCardForm').addEventListener('submit', submitThoughtCard);

    document.addEventListener('keydown', e => {
      if (e.key !== 'Escape' || $('paperDialog').open) return;
      if ($('thoughtCardOverlay').classList.contains('show')) closeThoughtCardModal();
      else if ($('composerOverlay').classList.contains('show')) closeComposer();
      else if (thoughtPanel) showThoughts(null);
      else if (document.querySelector('.note-more[open]')) document.querySelector('.note-more').open = false;
      else if ($('detailOverlay').classList.contains('show')) closeDetailModal();
    });
  }

  async function init() {
    syncBodyThemeFromStorage();
    bindEvents();
    const params = new URLSearchParams(window.location.search);
    const reqRoom = params.get('room');
    if (reqRoom && ROOM_ORDER.includes(reqRoom)) {
      activeRoom = reqRoom;
    }
    renderFilters();
    await loadOverview();
    await Promise.all([
      loadRoomNotes({ recordVisit: true }),
      loadRecentThoughts(),
    ]);

    connectCommonWS(msg => {
      if (msg.type === 'rooms_changed') {
        loadOverview().catch(() => {});
        loadRoomNotes({ recordVisit: false });
        loadThoughtCards();
        if (openedDetailNote && msg.data?.owner_id === openedDetailNote.owner_id) {
          const current = openedDetailNote;
          api('GET', `/api/rooms/${encodeURIComponent(openedDetailNote.owner_id)}/notes/${encodeURIComponent(openedDetailNote.id)}?mark_opened=false`)
            .then(detail => {
              if (openedDetailNote === current && current.id === detail.id) {
                openedDetailNote = detail;
                renderDetailModal(detail);
              }
            })
            .catch(() => {});
        }
      } else if (msg.type === 'recent_thoughts_changed' && ['aion', 'connor'].includes(msg.data?.actor)) {
        loadRecentThoughts();
      } else if (
        ['memory_added', 'memory_updated', 'memory_deleted', 'memory_collection_changed'].includes(msg.type)
        && thoughtPanel === 'long'
      ) {
        loadThoughtCards();
      }
    }, {
      reconcile: () => {
        loadOverview().catch(() => {});
        loadRoomNotes({ recordVisit: false });
        loadRecentThoughts();
        loadThoughtCards();
      },
    });
  }

  init();
})();
