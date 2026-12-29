'use strict';
/* 手账主页：等比纸面、语义热区、目录与未读。
   导航全部复用父壳（openSubPageFrom / openChatFromSubPage / openSubPage），不新造路由。 */
(function () {
  const viewport = document.querySelector('.viewport');
  const paper = document.querySelector('.paper');
  const zones = document.querySelector('.zones');
  const fallback = document.getElementById('journalFallback');
  const fallbackHome = document.getElementById('journalFallbackHome');
  const directory = document.getElementById('journalDirectory');
  const tide = directory.querySelector('.tide');
  const pouch = directory.querySelector('.pouch');
  const dirList = document.getElementById('journalDirectoryList');
  const dirClose = document.getElementById('journalDirectoryClose');
  const oldHome = document.getElementById('journalOldHome');
  const searchToggle = document.getElementById('journalSearchToggle');
  const searchForm = document.getElementById('journalSearchForm');
  const searchInput = document.getElementById('journalSearchInput');
  const searchFilters = document.getElementById('journalSearchFilters');
  const searchMeta = document.getElementById('journalSearchMeta');
  const searchResults = document.getElementById('journalSearchResults');
  const params = new URLSearchParams(location.search);
  const SELF = location.pathname + location.search;
  // 回原来的主页：带 ?classic=1 临时绕开主页样式开关，不改设置。
  const OLD_HOME = '/?classic=1';

  // ── 临时验收入口（动效第一轮）：验收完删掉这一段与 buildDirectory 里对应的两行即可 ──
  const TEMP_ENTRIES = [
    { id: 'journal-motion-dev', name: '动效开发版', icon: '/public/home-icons-v4/capabilities.svg', url: '/static/journal-dev.html' },
    { id: 'journal-letter-sample', name: '信笺样张', icon: '/public/home-icons-v4/capabilities.svg', url: '/static/journal-letter-sample.html' },
  ];

  // 未读来源与首页一致：chat / chatroom / lumi 走通知模块，其余走各自接口。
  const unread = { chat: false, chatroom: false, lumi: false, moments: false, diary: false, 'memory-mailbox': false };
  // 书页入口 → 未读来源
  const HOTSPOT_UNREAD = { lan: 'chat', lumi: 'lumi', us: 'chatroom', circulate: 'moments', letter: 'memory-mailbox', pen: 'diary' };
  // 目录条目 → 未读来源（与首页 _homeBadgeState 同键）
  const APP_UNREAD = { chat: 'chat', chatroom: 'chatroom', lumi: 'lumi', moments: 'moments', diary: 'diary', 'memory-mailbox': 'memory-mailbox' };

  function inShell() { return window.parent !== window; }

  function openRoute(route) {
    if (!route) return;
    if (route === 'prototype:directory') { openDirectory(); return; }
    const parent = window.parent;
    if (inShell()) {
      if (route === '/chat' || route.startsWith('/chat?')) {
        // 主私聊就是外层聊天页：关掉浮层，并记住从书页进来，返回时回到书页。
        if (typeof parent.openChatFromSubPage === 'function') { parent.openChatFromSubPage(SELF); return; }
        if (typeof parent.closeSubPage === 'function') { parent.closeSubPage(); return; }
      }
      if (typeof parent.openSubPageFrom === 'function') { parent.openSubPageFrom(SELF, route); return; }
      if (typeof parent.openSubPage === 'function') { parent.openSubPage(route); return; }
    }
    window.location.href = route;
  }

  /* ── 等比纸面 ── */
  function fit() {
    const s = getComputedStyle(viewport);
    const a = viewport.clientWidth - parseFloat(s.paddingLeft) - parseFloat(s.paddingRight);
    const b = viewport.clientHeight - parseFloat(s.paddingTop) - parseFloat(s.paddingBottom);
    const [w, h] = planSpace;
    const k = Math.min(a / w, b / h);
    paper.style.width = (w * k) + 'px';
    paper.style.height = (h * k) + 'px';
  }
  let planSpace = [852, 1846];

  /* ── 热区 ── */
  function hotspot(name, [l, top, r, bottom], w, h) {
    const b = document.createElement('button');
    b.type = 'button';
    b.dataset.baseLabel = name;
    b.setAttribute('aria-label', name);
    b.style.left = ((r + l) / 2 / w * 100) + '%';
    b.style.top = ((bottom + top) / 2 / h * 100) + '%';
    b.style.width = ((r - l) / w * 100) + '%';
    b.style.height = ((bottom - top) / h * 100) + '%';
    return b;
  }

  const onPage = new Set();
  function buildHotspots(plan) {
    const [w, h] = plan.space;
    for (const t of plan.targets) {
      const b = hotspot(t.name, t.rect, w, h);
      b.className = 'hot';
      b.id = 'go-' + t.id;
      b.dataset.targetId = t.id;
      b.addEventListener('click', () => openRoute(t.route));
      onPage.add(t.route);
      zones.append(b);
    }
  }

  /* ── 作品层（默认空白；只保护装订与已确认的器物） ── */
  function mountArtwork(plan) {
    const art = window.JOURNAL_ARTWORK || '';
    if (params.get('blank') === '1' || !/^works\/[a-zA-Z0-9_-]+\/index\.html$/.test(art)) return;
    const [w, h] = plan.space;
    const f = document.createElement('iframe');
    f.className = 'work';
    f.setAttribute('sandbox', '');
    f.setAttribute('aria-hidden', 'true');
    f.setAttribute('inert', '');
    f.tabIndex = -1;
    f.referrerPolicy = 'no-referrer';
    f.title = '本期艺术作品';
    const protect = plan.targets.filter(t => ['letter', 'pen', 'washi', 'ink', 'key'].includes(t.id)).map(t => t.rect);
    protect.push([0, 0, 30, h], [0, 0, w, 18], [688, 0, w, h], [0, 1796, w, h], [518, 1215, 636, 1280]);
    const cuts = protect.map(([x, y, r, b]) => '<rect x="' + x + '" y="' + y + '" width="' + (r - x) + '" height="' + (b - y) + '"/>').join('');
    const guard = '<svg xmlns="http://www.w3.org/2000/svg" width="' + w + '" height="' + h + '" viewBox="0 0 ' + w + ' ' + h + '"><mask id="p"><rect width="100%" height="100%" fill="white"/><g fill="black">' + cuts + '</g></mask><rect width="100%" height="100%" fill="white" mask="url(#p)"/></svg>';
    const stencil = 'url("data:image/svg+xml,' + encodeURIComponent(guard) + '")';
    f.style.maskImage = stencil;
    f.style.webkitMaskImage = stencil;
    f.style.maskSize = '100% 100%';
    f.style.webkitMaskSize = '100% 100%';
    f.src = 'journal-creative/' + art + (art === 'works/paper-flight/index.html' ? '?v=20261211-f2e886' : '');
    paper.insertBefore(f, zones);
    if (art === 'works/paper-flight/index.html') {
      buildHotspots({ space: plan.space, targets: [
        { id: 'daybook', name: '一日一页', route: '/static/daybook.html', rect: [133, 264, 267, 402] },
        { id: 'paper-flight-study', name: '书房', route: '/study', rect: [307, 434, 498, 510] },
      ] });
    }
  }

  /* ── 未读名称与信封纸角 ── */
  const envelope = document.querySelector('.journal-envelope');
  const penHeart = document.querySelector('.journal-pen-heart');
  function applyUnread() {
    if (penHeart) penHeart.hidden = !unread.diary;
    if (envelope) envelope.hidden = !unread['memory-mailbox'];
    if (window.JournalInkMark) window.JournalInkMark.sync(unread, HOTSPOT_UNREAD);
    for (const b of zones.querySelectorAll('.hot')) {
      const key = HOTSPOT_UNREAD[b.dataset.targetId];
      b.setAttribute('aria-label', b.dataset.baseLabel + (key && unread[key] ? '，有未读消息' : ''));
    }
    for (const b of directory.querySelectorAll('[data-app-id]')) {
      const key = APP_UNREAD[b.dataset.appId];
      b.setAttribute('aria-label', b.dataset.baseLabel + (key && unread[key] ? '，有未读消息' : ''));
    }
  }

  async function fetchJson(url) {
    try {
      const res = await fetch(url, { cache: 'no-store' });
      return res.ok ? await res.json() : null;
    } catch (e) { return null; }
  }

  async function refreshUnread() {
    const [moments, rooms, mailbox] = await Promise.all([
      fetchJson('/api/moments/unread'),
      fetchJson('/api/rooms/unread'),
      fetchJson('/api/memory-library/mailbox/unread'),
    ]);
    if (moments) unread.moments = Boolean(moments.has_unread);
    if (rooms) unread.diary = Boolean(rooms.has_unread);
    if (mailbox) unread['memory-mailbox'] = Number(mailbox.count || 0) > 0;
    applyUnread();
  }

  /* ── 目录：复用首页完整应用清单，保证低频功能仍可达 ── */
  function dirItem(app, route, extraLabel) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'dir-item';
    b.dataset.appId = app.id;
    const base = app.name + (extraLabel || '');
    b.dataset.baseLabel = base;
    b.setAttribute('aria-label', base);
    const img = document.createElement('img');
    const skinKey = route === '/lounge-board' ? 'lounge-board' : app.id;
    img.src = window.AionSkin ? window.AionSkin.getHomeIcon(skinKey, app.icon) : app.icon;
    img.alt = '';
    img.draggable = false;
    img.loading = 'lazy';
    const span = document.createElement('span');
    span.textContent = app.name;
    b.append(img, span);
    b.addEventListener('click', () => openRoute(route));
    return b;
  }

  // 潮入剧场：原稿像素。相邻热区沿纸边、信角和刺绣轮廓裁切。
  const tideRects = {
    'memory-nebula': [582, 0, 863, 260],
    album: [390, 0, 863, 505],
    'voice-favorites': [642, 516, 845, 670],
    memory: [0, 104, 110, 490],
    worldbook: [110, 188, 302, 490],
    'music-box': [0, 490, 228, 600],
    'music-station': [0, 600, 228, 711],
    'song-library': [228, 546, 426, 674],
    theater: [46, 711, 370, 890],
    playground: [72, 890, 355, 1020],
    wishes: [0, 814, 123, 1090],
    alarm: [673, 893, 863, 1066],
    'memory-mailbox': [0, 1094, 193, 1359],
    'future-letters': [90, 1070, 645, 1500],
    gift: [0, 1500, 285, 1823],
    'app-storage': [285, 1272, 863, 1783],
  };

  function buildDirectory() {
    const apps = Array.isArray(window.AION_HOME_APPS) ? window.AION_HOME_APPS : [];
    for (const app of apps) {
      if (tideRects[app.id]) {
        const button = hotspot(app.name, tideRects[app.id], 863, 1823);
        button.dataset.appId = app.id;
        button.title = app.name;
        button.addEventListener('click', () => app.storage ? pouch.showModal() : openRoute(app.url));
        tide.append(button);
        if (app.url) onPage.add(app.url);
      }
    }
    for (const app of apps) {
      if (app.url && !onPage.has(app.url)) dirList.append(dirItem(app, app.url, ''));
      if (app.board?.url && !onPage.has(app.board.url)) {
        dirList.append(dirItem({ ...app.board, id: app.board.url.slice(1) }, app.board.url, ''));
      }
    }
    for (const entry of TEMP_ENTRIES) dirList.append(dirItem(entry, entry.url, '（临时验收）'));
  }

  function openDirectory() {
    directory.hidden = false;
    if (inShell()) window.parent.syncSubPageChromeFromFrame?.(window.frameElement);
    viewport.inert = true;
    directory.scrollTop = 0;
    dirClose.focus({ preventScroll: true });
    refreshUnread();
  }

  function closeDirectory() {
    viewport.inert = false;
    directory.hidden = true;
    if (inShell()) window.parent.syncSubPageChromeFromFrame?.(window.frameElement);
    const back = document.getElementById('go-contents');
    if (back) back.focus({ preventScroll: true });
  }

  /* ── 聊天记录搜索（沿用首页接口与跳转口径） ── */
  let searchItems = [];
  let searchSource = 'all';
  let searchSeq = 0;

  function sourceLabel(source, fallback) {
    const btn = searchFilters?.querySelector(`[data-search-source="${source}"]`);
    return (btn?.textContent || '').trim() || fallback;
  }

  function emptySearchHint() {
    if (searchSource === 'aion_private') return `只搜索和${sourceLabel('aion_private', '岚')}的私聊`;
    if (searchSource === 'connor_private') return `只搜索和${sourceLabel('connor_private', 'Lumi')}的私聊`;
    if (searchSource === 'group') return '只搜索群聊';
    return '会搜索群聊和两边私聊';
  }

  function syncSearchNames(names) {
    if (!names || typeof names !== 'object' || !searchFilters) return;
    const aionBtn = searchFilters.querySelector('[data-search-source="aion_private"]');
    const connorBtn = searchFilters.querySelector('[data-search-source="connor_private"]');
    if (aionBtn && names.aion) aionBtn.textContent = String(names.aion).trim() || '岚';
    if (connorBtn && names.connor) connorBtn.textContent = String(names.connor).trim() || 'Lumi';
  }

  async function executeSearch() {
    const keyword = searchInput.value.trim();
    const seq = ++searchSeq;
    if (!keyword) {
      searchItems = [];
      searchMeta.textContent = emptySearchHint();
      searchResults.textContent = '';
      return;
    }
    searchMeta.textContent = '搜索中…';
    const query = `/api/search/messages?q=${encodeURIComponent(keyword)}&limit=80${searchSource !== 'all' ? `&source=${encodeURIComponent(searchSource)}` : ''}`;
    const data = await fetchJson(query);
    if (seq !== searchSeq) return;
    if (!data) { searchItems = []; searchMeta.textContent = '搜索失败'; searchResults.textContent = ''; return; }
    syncSearchNames(data.names);
    searchItems = Array.isArray(data.items) ? data.items : [];
    searchMeta.textContent = searchItems.length ? `找到 ${searchItems.length} 条，点击可跳转` : '没有匹配的聊天记录';
    renderResults(keyword);
  }

  function formatTime(ts) {
    if (!ts) return '';
    const d = new Date(ts * 1000);
    return `${d.getMonth() + 1}/${d.getDate()} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
  }

  function snippet(content, keyword) {
    const text = String(content || '').replace(/\s+/g, ' ').trim();
    if (!text) return '';
    const lower = text.toLocaleLowerCase();
    const idx = lower.indexOf(String(keyword || '').toLocaleLowerCase());
    if (idx < 0) return text.length > 110 ? text.slice(0, 110) + '…' : text;
    const start = Math.max(0, idx - 32);
    return (start > 0 ? '…' : '') + text.slice(start, start + 32 + String(keyword).length + 70);
  }

  function renderResults(keyword) {
    searchResults.textContent = '';
    searchItems.forEach((item, index) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'dir-result';
      const top = document.createElement('div');
      top.className = 'dir-result-top';
      const badge = document.createElement('span');
      badge.textContent = item.source_label || '';
      const time = document.createElement('span');
      time.textContent = formatTime(item.created_at);
      top.append(badge, time);
      const body = document.createElement('div');
      body.className = 'dir-result-snippet';
      body.textContent = `${item.target_title || ''} · ${item.speaker_name || ''}　${snippet(item.content, keyword)}`.trim();
      b.append(top, body);
      b.addEventListener('click', () => {
        const parent = window.parent;
        if (inShell() && typeof parent.jumpToGlobalSearchTarget === 'function') { parent.jumpToGlobalSearchTarget(item); return; }
        if (item.url) openRoute(item.url);
      });
      searchResults.append(b);
    });
  }

  searchToggle.addEventListener('click', () => {
    const show = searchForm.hidden;
    searchForm.hidden = !show;
    if (show) searchInput.focus();
  });

  searchForm.addEventListener('submit', event => {
    event.preventDefault();
    executeSearch();
  });

  if (searchFilters) {
    searchFilters.addEventListener('click', event => {
      const btn = event.target.closest('[data-search-source]');
      if (!btn) return;
      const nextSource = btn.dataset.searchSource || 'all';
      if (nextSource === searchSource) return;
      searchSource = nextSource;
      for (const item of searchFilters.querySelectorAll('[data-search-source]')) {
        const active = item === btn;
        item.classList.toggle('active', active);
        item.setAttribute('aria-pressed', active ? 'true' : 'false');
      }
      executeSearch();
    });
  }

  document.getElementById('pouchClose').addEventListener('click', () => pouch.close());
  dirClose.addEventListener('click', closeDirectory);
  oldHome.addEventListener('click', () => openRoute(OLD_HOME));
  if (fallbackHome) fallbackHome.addEventListener('click', () => openRoute(OLD_HOME));
  window.handleAionBack = () => {
    if (directory.hidden) return false;
    if (pouch.open) pouch.close();
    else closeDirectory();
    return true;
  };
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !directory.hidden && !pouch.open) closeDirectory();
  });

  /* ── 启动 ── */
  if (window.AionMessageNotifications && typeof window.AionMessageNotifications.watchHome === 'function') {
    window.AionMessageNotifications.watchHome(badges => {
      for (const kind of ['chat', 'chatroom', 'lumi']) {
        if (badges && kind in badges) unread[kind] = Boolean(badges[kind]);
      }
      applyUnread();
    });
  }
  refreshUnread();
  window.addEventListener('focus', refreshUnread);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshUnread(); });

  (async function init() {
    let plan;
    try {
      const res = await fetch('journal-plan.json', { cache: 'no-store' });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      plan = await res.json();
    } catch (e) {
      viewport.hidden = true;
      fallback.hidden = false;
      return;
    }
    planSpace = plan.space;
    buildHotspots(plan);
    if (window.JournalInkMark) window.JournalInkMark.mount(paper, plan);
    mountArtwork(plan);
    buildDirectory();
    if (params.get('proof') === '1') paper.classList.add('proof');
    fit();
    new ResizeObserver(fit).observe(viewport);
    applyUnread();
  })();
})();
