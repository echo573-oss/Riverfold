'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const STATIC = path.join(__dirname, 'static');
const chatSource = fs.readFileSync(path.join(STATIC, 'chat.js'), 'utf8');
const chatroomSource = fs.readFileSync(path.join(STATIC, 'chatroom.js'), 'utf8');
const chatCss = fs.readFileSync(path.join(STATIC, 'chat.css'), 'utf8');

function sliceBetween(src, startMarker, endMarker) {
  const start = src.indexOf(startMarker);
  assert.notEqual(start, -1, `missing start marker: ${startMarker}`);
  const end = src.indexOf(endMarker, start);
  assert.notEqual(end, -1, `missing end marker: ${endMarker}`);
  return src.slice(start, end);
}

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...names) => names.forEach(n => set.add(n)),
    remove: (...names) => names.forEach(n => set.delete(n)),
    contains: name => set.has(name),
  };
}

test('P0-5 私聊按住说话前立即停止实时朗读、重听与语音消息播放', async () => {
  const snippet = sliceBetween(
    chatSource,
    'function stopPlaybackForVoiceRecord()',
    'function _getVoiceMime()'
  );
  let liveStopped = 0;
  let replayPaused = 0;
  let replayEnded = 0;
  let voicePaused = 0;
  const replayBtn = { classList: makeClassList(['playing']), title: '停止' };
  const playIcon = { textContent: '⏸' };
  const voiceBubble = {
    classList: makeClassList(['playing']),
    querySelector: sel => (sel === '.vb-play' ? playIcon : null),
  };
  const holdBtn = { classList: makeClassList(), textContent: '按住 说话' };
  const ctx = {
    _voiceRecording: false,
    _voiceFinishing: false,
    sending: false,
    _voiceCancelled: false,
    _voiceChunks: [],
    _voiceNativeChunks: [],
    _voiceStartTime: 0,
    _voiceTarget: null,
    _voiceOverlay: null,
    _voiceTimerInterval: null,
    _voiceUseNative: false,
    _voiceLocalSession: null,
    currentConvId: 'conv-1',
    replayAudio: {
      pause() { replayPaused++; },
      endSpeech() { replayEnded++; },
      src: '/tts/1.mp3',
    },
    replayChunks: ['/tts/1.mp3'],
    replayToken: 1,
    replayDiscoverPromise: Promise.resolve(),
    _voiceAudio: { pause() { voicePaused++; } },
    stopLiveTTSQueue() { liveStopped++; },
    setInterval: () => 1,
    clearInterval() {},
    Date,
    Math,
    console,
    $: id => (id === 'voiceHoldBtn' ? holdBtn : null),
    document: {
      body: { appendChild() {} },
      createElement: () => ({ className: '', innerHTML: '' }),
      getElementById: () => ({ hidden: true, textContent: '', scrollTop: 0, scrollHeight: 0 }),
      querySelectorAll(sel) {
        if (sel.includes('.tts-replay-btn')) return [replayBtn];
        if (sel.includes('.voice-bubble')) return [voiceBubble];
        return [];
      },
    },
    window: {
      AionLocalVoice: {
        enabled: () => true,
        start: () => ({ stop() {} }),
      },
    },
  };
  vm.createContext(ctx);
  vm.runInContext(snippet, ctx);

  await ctx._voiceStartRecord({});

  assert.equal(liveStopped, 1);
  assert.equal(replayPaused, 1);
  assert.equal(replayEnded, 1);
  assert.equal(ctx.replayAudio.src, '');
  assert.equal(ctx.replayChunks.length, 0);
  assert.equal(replayBtn.classList.contains('playing'), false);
  assert.equal(voicePaused, 1);
  assert.equal(ctx._voiceAudio, null);
  assert.equal(voiceBubble.classList.contains('playing'), false);
  assert.equal(playIcon.textContent, '▶');
});

test('P0-5 聊天室按住说话前立即停止实时朗读、重听与语音消息播放', async () => {
  const snippet = sliceBetween(
    chatroomSource,
    'function crStopPlaybackForVoiceRecord()',
    'function _crGetVoiceMime()'
  );
  let crStopped = 0;
  let replayPaused = 0;
  let voicePaused = 0;
  const replayBtn = { classList: makeClassList(['playing', 'synthesizing']), title: '合成中' };
  const playIcon = { textContent: '⏸' };
  const voiceBubble = {
    classList: makeClassList(['playing']),
    querySelector: sel => (sel === '.vb-play' ? playIcon : null),
  };
  const holdBtn = { classList: makeClassList(), textContent: '按住 说话' };
  const ctx = {
    _crVoiceRecording: false,
    _crVoiceFinishing: false,
    isSending: false,
    _crVoiceResumeTimer: null,
    _crVoiceResumeAmbient: false,
    _crVoiceCancelled: false,
    _crVoiceChunks: [],
    _crVoiceNativeChunks: [],
    _crVoiceStartTime: 0,
    _crVoiceTarget: null,
    _crVoiceOverlay: null,
    _crVoiceTimerInterval: null,
    _crVoiceUseNative: false,
    _crVoiceLocalSession: null,
    currentRoom: { id: 'room-1' },
    crRequireModels: () => true,
    crAmbientCanRun: () => false,
    crStopTTS() { crStopped++; },
    crReplayAudio: { pause() { replayPaused++; }, endSpeech() {}, src: '/tts/2.mp3' },
    crReplayChunks: ['/tts/2.mp3'],
    crReplayToken: 1,
    crReplayDiscoverPromise: Promise.resolve(),
    _crVoiceAudio: { pause() { voicePaused++; } },
    setInterval: () => 1,
    clearTimeout() {},
    Date,
    Math,
    console,
    document: {
      body: { appendChild() {} },
      createElement: () => ({ className: '', innerHTML: '' }),
      getElementById: id => (id === 'crVoiceHoldBtn' ? holdBtn : { hidden: true, textContent: '', scrollTop: 0, scrollHeight: 0 }),
      querySelectorAll(sel) {
        if (sel.includes('.tts-replay-btn')) return [replayBtn];
        if (sel.includes('.voice-bubble')) return [voiceBubble];
        return [];
      },
    },
    window: {
      AionLocalVoice: {
        enabled: () => true,
        start: () => ({ stop() {} }),
      },
    },
  };
  vm.createContext(ctx);
  vm.runInContext(snippet, ctx);

  await ctx._crVoiceStartRecord({});

  assert.equal(crStopped, 1);
  assert.equal(replayPaused, 1);
  assert.equal(ctx.crReplayChunks.length, 0);
  assert.equal(replayBtn.classList.contains('playing'), false);
  assert.equal(replayBtn.classList.contains('synthesizing'), false);
  assert.equal(voicePaused, 1);
  assert.equal(ctx._crVoiceAudio, null);
  assert.equal(playIcon.textContent, '▶');
});

test('P0-8 私聊切回前台在历史阅读位置时不截断旧消息也不强拉底部，底部时正常贴底', async () => {
  const snippet = sliceBetween(
    chatSource,
    'async function refreshCurrentConversationFromServer(options = {})',
    'window.refreshCurrentConversationFromServer = refreshCurrentConversationFromServer;'
  );

  function createPrivateHarness({ scrollTop, scrollHeight, clientHeight, hasNewer, initialMsgs, serverMsgs }) {
    const msgEl = { scrollTop, scrollHeight, clientHeight };
    let renderCount = 0;
    let scrollBottomCount = 0;
    let resetCalls = 0;
    let liveInHistoryCalls = 0;
    let updateBtnCalls = 0;
    const ctx = {
      currentConvId: 'conv-1',
      MSG_PAGE_SIZE: 50,
      privateMessageRevision: 1,
      sending: false,
      conversations: [{ id: 'conv-1', title: '岚', model: 'm1' }],
      currentMessages: initialMsgs.map(m => ({ ...m })),
      serverMessageIds: new Set(initialMsgs.map(m => m.id)),
      hasMoreMessages: true,
      _suppressScrollBottom: false,
      console,
      window: {},
      setTimeout,
      $: id => (id === 'messages' ? msgEl : id === 'chatTitle' ? { textContent: '' } : null),
      renderConvList() {},
      renderModelEffort() {},
      api: async (method, url) => (url === '/api/conversations' ? ctx.conversations : serverMsgs),
      setCurrentMessages(msgs) {
        ctx.currentMessages = msgs.map(m => ({ ...m }));
      },
      upsertCurrentMessage(msg) {
        const idx = ctx.currentMessages.findIndex(m => m.id === msg.id);
        if (idx >= 0) ctx.currentMessages[idx] = msg;
        else ctx.currentMessages.push(msg);
      },
      renderMessages() {
        renderCount++;
        // 模拟无保护时 renderMessages 会滚到底部
        if (!ctx._suppressScrollBottom) msgEl.scrollTop = msgEl.scrollHeight;
      },
      scrollBottom() {
        scrollBottomCount++;
        msgEl.scrollTop = msgEl.scrollHeight;
      },
      privateHistoryPager: {
        hasNewer,
        resetToLatest() { resetCalls++; },
        onLiveMessageWhileInHistory() { liveInHistoryCalls++; return true; },
        updateButton() { updateBtnCalls++; },
      },
    };
    vm.createContext(ctx);
    vm.runInContext(snippet, ctx);
    return {
      ctx,
      msgEl,
      stats: () => ({ renderCount, scrollBottomCount, resetCalls, liveInHistoryCalls, updateBtnCalls }),
    };
  }

  // 场景 1：非切片但用户已向上翻阅旧消息（距底 600px），切回前台保留已翻旧消息并合并新消息、删掉最新窗已删消息
  const h1 = createPrivateHarness({
    scrollTop: 200,
    scrollHeight: 1400,
    clientHeight: 600,
    hasNewer: false,
    initialMsgs: [
      { id: 'old-1', created_at: 10, content: '很早以前的记录' },
      { id: 'm-1', created_at: 100, content: '旧文案' },
      { id: 'm-del', created_at: 110, content: '已被删除' },
    ],
    serverMsgs: [
      { id: 'm-1', created_at: 100, content: '编辑后文案' },
      { id: 'm-2', created_at: 120, content: '后台新回复' },
    ],
  });
  await h1.ctx.refreshCurrentConversationFromServer({ scroll: true, reason: 'android_resume' });
  assert.deepEqual(h1.ctx.currentMessages.map(m => m.id), ['old-1', 'm-1', 'm-2']);
  assert.equal(h1.ctx.currentMessages[1].content, '编辑后文案');
  assert.equal(h1.msgEl.scrollTop, 200);
  assert.equal(h1.stats().scrollBottomCount, 0);
  assert.equal(h1.stats().resetCalls, 0);
  assert.equal(h1.stats().updateBtnCalls, 1);

  // 场景 2：处于历史切片模式（hasNewer=true），切回前台不切回最新，仅累计新消息提醒
  const h2 = createPrivateHarness({
    scrollTop: 320,
    scrollHeight: 1000,
    clientHeight: 600,
    hasNewer: true,
    initialMsgs: [{ id: 'slice-1', created_at: 10, content: '历史切片' }],
    serverMsgs: [
      { id: 'latest-1', created_at: 500, content: '新消息1' },
      { id: 'latest-2', created_at: 510, content: '新消息2' },
    ],
  });
  await h2.ctx.refreshCurrentConversationFromServer({ scroll: true, reason: 'android_resume' });
  assert.deepEqual(h2.ctx.currentMessages.map(m => m.id), ['slice-1']);
  assert.equal(h2.msgEl.scrollTop, 320);
  assert.equal(h2.stats().scrollBottomCount, 0);
  assert.equal(h2.stats().resetCalls, 0);
  assert.equal(h2.stats().liveInHistoryCalls, 2);

  // 场景 3：原本就在底部（距底 20px），切回前台照常刷新并滚到底部
  const h3 = createPrivateHarness({
    scrollTop: 780,
    scrollHeight: 1400,
    clientHeight: 600,
    hasNewer: false,
    initialMsgs: [{ id: 'm-1', created_at: 100, content: '旧' }],
    serverMsgs: [{ id: 'm-2', created_at: 120, content: '新' }],
  });
  await h3.ctx.refreshCurrentConversationFromServer({ scroll: true, reason: 'android_resume' });
  assert.deepEqual(h3.ctx.currentMessages.map(m => m.id), ['m-2']);
  assert.equal(h3.stats().scrollBottomCount, 1);
  assert.equal(h3.stats().resetCalls, 1);
});

test('P0-8 聊天室切回前台保留历史阅读位置与切片，同时同步最新消息', async () => {
  const snippet = sliceBetween(
    chatroomSource,
    'async function loadMessages()',
    'async function loadOlderMessages()'
  );

  function createRoomHarness({ scrollTop, scrollHeight, clientHeight, hasNewer, initialMsgs, serverMsgs }) {
    const messagesEl = {
      scrollTop,
      scrollHeight,
      clientHeight,
      removedIds: [],
      querySelector(sel) {
        const match = sel.match(/data-msg-id="([^"]+)"/);
        if (!match) return null;
        return { remove() { messagesEl.removedIds.push(match[1]); } };
      },
    };
    const room = { id: 'room-1', type: 'group', title: '圆桌' };
    let renderCalls = 0;
    let scrollBottomCalls = 0;
    let liveInHistoryCalls = 0;
    const applied = [];
    const ctx = {
      currentRoom: room,
      rooms: [room],
      activeTab: 'group',
      crRoomMessageLoad: null,
      crRoomMessageGeneration: 0,
      crRenderedRoomId: room.id,
      crMessageRevision: 0,
      crMessagesById: Object.fromEntries(initialMsgs.map(m => [m.id, { ...m }])),
      crFinalMessageIds: new Set(initialMsgs.map(m => m.id)),
      oldestMsgTs: initialMsgs[0]?.created_at || null,
      oldestMsgId: initialMsgs[0]?.id || '',
      newestMsgTs: initialMsgs[initialMsgs.length - 1]?.created_at || null,
      newestMsgId: initialMsgs[initialMsgs.length - 1]?.id || '',
      noMoreMessages: false,
      loadingOlder: false,
      isSending: false,
      isAiChatting: false,
      isReplyOnce: false,
      messagesEl,
      console,
      window: {},
      Date,
      setTimeout,
      clearTimeout,
      localStorage: { getItem: () => null, setItem() {} },
      crSupportsOfflineCache: () => false,
      crMergeFetchedRooms: list => list,
      crRememberResidentNames() {},
      crSyncRoomMembersState() {},
      renderRoomList() {},
      switchTab() {},
      api: async url => (url === '/rooms' ? [room] : serverMsgs),
      renderMessages(msgs) {
        renderCalls++;
        ctx.crMessagesById = Object.fromEntries(msgs.map(m => [m.id, m]));
      },
      crApplyReceivedMessage(msg) {
        applied.push(msg.id);
        ctx.crMessagesById[msg.id] = msg;
        // 模拟 appendMessage 遇到用户消息把滚动条拉到底部，验证调用方是否还原 scrollTop
        messagesEl.scrollTop = messagesEl.scrollHeight;
      },
      scrollToBottom() {
        scrollBottomCalls++;
        messagesEl.scrollTop = messagesEl.scrollHeight;
      },
      crHistoryPager: {
        hasNewer,
        resetToLatest() {},
        onLiveMessageWhileInHistory() { liveInHistoryCalls++; return true; },
        updateButton() {},
      },
    };
    vm.createContext(ctx);
    vm.runInContext(snippet, ctx);
    return {
      ctx,
      messagesEl,
      applied,
      stats: () => ({ renderCalls, scrollBottomCalls, liveInHistoryCalls }),
    };
  }

  // 非切片但远离底部：不整表重绘，增量合并新消息并还原 scrollTop
  const r1 = createRoomHarness({
    scrollTop: 260,
    scrollHeight: 1600,
    clientHeight: 600,
    hasNewer: false,
    initialMsgs: [
      { id: 'old-1', created_at: 10, content: '历史消息' },
      { id: 'm-1', created_at: 100, content: '原内容' },
      { id: 'm-del', created_at: 105, content: '将被删除' },
    ],
    serverMsgs: [
      { id: 'm-1', created_at: 100, content: '改后内容' },
      { id: 'm-2', created_at: 120, sender: 'user', content: '新消息' },
    ],
  });
  await r1.ctx.refreshCurrentChatroomFromServer({ scroll: true, reason: 'android_resume' });
  assert.equal(r1.stats().renderCalls, 0);
  assert.equal(r1.stats().scrollBottomCalls, 0);
  assert.equal(r1.messagesEl.scrollTop, 260);
  assert.deepEqual(r1.applied, ['m-1', 'm-2']);
  assert.equal(r1.ctx.crMessagesById['old-1'].content, '历史消息');
  assert.equal(r1.ctx.crMessagesById['m-del'], undefined);
  assert.deepEqual(r1.messagesEl.removedIds, ['m-del']);

  // 历史切片模式：不重载不滚底，仅记录未见新消息
  const r2 = createRoomHarness({
    scrollTop: 180,
    scrollHeight: 1000,
    clientHeight: 600,
    hasNewer: true,
    initialMsgs: [{ id: 's-1', created_at: 5, content: '切片' }],
    serverMsgs: [{ id: 'n-1', created_at: 200, content: '新消息' }],
  });
  await r2.ctx.refreshCurrentChatroomFromServer({ scroll: true, reason: 'android_resume' });
  assert.equal(r2.stats().renderCalls, 0);
  assert.equal(r2.stats().scrollBottomCalls, 0);
  assert.equal(r2.stats().liveInHistoryCalls, 1);
  assert.equal(r2.messagesEl.scrollTop, 180);
});

test('P0-9 系统返回手势在私聊与聊天室 iframe 均优先关闭当前弹层与抽屉', () => {
  const privateSnippet = sliceBetween(
    chatSource,
    'function closeTopPrivateOverlay()',
    'window.addEventListener(\'popstate\''
  );
  const chatroomSnippet = sliceBetween(
    chatroomSource,
    'window.handleAionBack = function handleChatroomBack()',
    'window.AionMessageNotifications?.watchConversation'
  );

  // 1. 聊天室 iframe 自身弹层逐层关闭
  const crWallet = { classList: makeClassList(['show']) };
  const crSidebar = { classList: makeClassList(['open']) };
  const crSearch = { classList: makeClassList(['show']) };
  const closedCr = [];
  const crCtx = {
    window: {},
    sidebar: crSidebar,
    sidebarMobile: { matches: true },
    chatSearchPanel: crSearch,
    crCloseWalletPanel() { crWallet.classList.remove('show'); closedCr.push('wallet'); },
    closeChatSearch() { crSearch.classList.remove('show'); closedCr.push('search'); },
    closeSidebar() { crSidebar.classList.remove('open'); closedCr.push('sidebar'); },
    document: {
      querySelector: () => null,
      getElementById(id) {
        if (id === 'crWalletPanelOverlay') return crWallet;
        return null;
      },
    },
  };
  vm.createContext(crCtx);
  vm.runInContext(chatroomSnippet, crCtx);

  // 2. 私聊外壳 handleNativeBack：子页打开聊天室时先转发子页，再关私聊自身弹层，最后才回 Home
  const subPageOverlay = { classList: makeClassList(['show']) };
  const plusMenu = { classList: makeClassList(['show']) };
  const walletOverlay = { classList: makeClassList(['show']) };
  const sidebar = { classList: makeClassList(['open']) };
  const emberPopover = { hidden: false };
  const moreBtnAttrs = {};
  const navCalls = [];
  const privateClosed = [];
  const pCtx = {
    window: {},
    location: { origin: 'http://127.0.0.1:18086' },
    URL,
    currentSubPage: '/chatroom',
    activeSubPageFrame: { contentWindow: crCtx.window },
    sidebarMobile: { matches: true },
    takeSubPageReturnTo: () => '',
    navigateToHome() { navCalls.push('home'); subPageOverlay.classList.remove('show'); },
    openSubPage(url) { navCalls.push(`open:${url}`); },
    closePlusMenu() { plusMenu.classList.remove('show'); privateClosed.push('plus'); },
    closeWalletPanel() { walletOverlay.classList.remove('show'); privateClosed.push('wallet'); },
    closeSidebar() { sidebar.classList.remove('open'); privateClosed.push('sidebar'); },
    $: id => ({
      subPageOverlay,
      plusMenu,
      walletPanelOverlay: walletOverlay,
      sidebar,
    }[id] || null),
    document: {
      getElementById: () => null,
      querySelector(sel) {
        if (sel === '.ember-header-popover:not([hidden])' && !emberPopover.hidden) return emberPopover;
        if (sel === '.ember-header-more-btn') return { setAttribute(k, v) { moreBtnAttrs[k] = v; } };
        return null;
      },
    },
  };
  vm.createContext(pCtx);
  vm.runInContext(privateSnippet, pCtx);

  // 聊天室子页内连续返回：依次关钱包 → 搜索 → 侧边抽屉 → 才回 Home
  assert.equal(pCtx.handleNativeBack(), 'handled');
  assert.equal(pCtx.handleNativeBack(), 'handled');
  assert.equal(pCtx.handleNativeBack(), 'handled');
  assert.deepEqual(closedCr, ['wallet', 'search', 'sidebar']);
  assert.deepEqual(navCalls, []);
  assert.equal(pCtx.handleNativeBack(), 'handled');
  assert.deepEqual(navCalls, ['home']);

  // 回到私聊主界面连续返回：依次关顶栏 ··· 弹层 → 「+」菜单 → 钱包 → 侧边抽屉 → 才打开 Home
  assert.equal(pCtx.handleNativeBack(), 'handled');
  assert.equal(emberPopover.hidden, true);
  assert.equal(moreBtnAttrs['aria-expanded'], 'false');
  assert.equal(pCtx.handleNativeBack(), 'handled');
  assert.equal(pCtx.handleNativeBack(), 'handled');
  assert.equal(pCtx.handleNativeBack(), 'handled');
  assert.deepEqual(privateClosed, ['plus', 'wallet', 'sidebar']);
  assert.deepEqual(navCalls, ['home']);
  assert.equal(pCtx.handleNativeBack(), 'handled');
  assert.deepEqual(navCalls, ['home', 'open:/']);
});

test('P1-6 子页浮层顶部安全区对齐 env(safe-area-inset-top) 并保留桌面贴顶覆盖', () => {
  assert.match(chatCss, /#subPageOverlay\s*\{[^}]*--subpage-safe-top:\s*max\(34px,\s*env\(safe-area-inset-top\)\)/);
  assert.match(chatCss, /@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)[\s\S]*#subPageOverlay\.desktop-flush-subpage\s*\{\s*--subpage-safe-top:\s*0px;/);
});
