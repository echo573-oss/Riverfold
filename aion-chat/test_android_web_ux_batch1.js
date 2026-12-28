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
const dialogSource = fs.readFileSync(path.join(STATIC, 'aion-dialog.js'), 'utf8');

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
    'function _compareMsgCursor(',
    'window.refreshCurrentConversationFromServer = refreshCurrentConversationFromServer;'
  );

  function createPrivateHarness({
    scrollTop, scrollHeight, clientHeight, hasNewer, initialMsgs, serverMsgs,
    pageSize = 50, onFetch,
  }) {
    const msgEl = { scrollTop, scrollHeight, clientHeight };
    let renderCount = 0;
    let scrollBottomCount = 0;
    let resetCalls = 0;
    let liveInHistoryCalls = 0;
    let updateBtnCalls = 0;
    const enterSliceCalls = [];
    const scheduled = [];
    const ctx = {
      currentConvId: 'conv-1',
      MSG_PAGE_SIZE: pageSize,
      privateMessageRevision: 1,
      sending: false,
      conversations: [{ id: 'conv-1', title: '岚', model: 'm1' }],
      currentMessages: initialMsgs.map(m => ({ ...m })),
      serverMessageIds: new Set(initialMsgs.map(m => m.id)),
      hasMoreMessages: true,
      _suppressScrollBottom: false,
      _scrollBottomRaf: 0,
      console,
      window: {},
      setTimeout: fn => { scheduled.push(fn); return scheduled.length; },
      $: id => (id === 'messages' ? msgEl : id === 'chatTitle' ? { textContent: '' } : null),
      renderConvList() {},
      renderModelEffort() {},
      api: async (method, url) => {
        if (url === '/api/conversations') return ctx.conversations;
        if (onFetch) return onFetch(ctx);
        return serverMsgs;
      },
      setCurrentMessages(msgs) {
        ctx.currentMessages = msgs.map(m => ({ ...m }));
        ctx.currentMessages.forEach(m => { if (m?.id && !String(m.id).startsWith('temp_')) ctx.serverMessageIds.add(m.id); });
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
        enterHistorySlice(opts) { enterSliceCalls.push(opts); this.hasNewer = !!opts?.hasNewer; },
        onLiveMessageWhileInHistory() { liveInHistoryCalls++; return true; },
        updateButton() { updateBtnCalls++; },
      },
    };
    vm.createContext(ctx);
    vm.runInContext(snippet, ctx);
    return {
      ctx,
      msgEl,
      scheduled,
      stats: () => ({ renderCount, scrollBottomCount, resetCalls, liveInHistoryCalls, updateBtnCalls, enterSliceCalls }),
    };
  }

  // 场景 1：满页交集且存在同时间戳窗口外老消息（old-same-ts 与 head created_at 相同但 id 更小），绝不误删老消息且正常同步增改删
  const h1 = createPrivateHarness({
    scrollTop: 200,
    scrollHeight: 1400,
    clientHeight: 600,
    hasNewer: false,
    pageSize: 2,
    initialMsgs: [
      { id: 'old-1', created_at: 10, content: '很早以前的记录' },
      { id: 'm-0', created_at: 100, content: '窗口外同时间戳老消息' },
      { id: 'm-1', created_at: 100, content: '旧文案' },
      { id: 'm-del', created_at: 110, content: '已被删除' },
    ],
    serverMsgs: [
      { id: 'm-1', created_at: 100, content: '编辑后文案' },
      { id: 'm-2', created_at: 120, content: '后台新回复' },
    ],
  });
  await h1.ctx.refreshCurrentConversationFromServer({ scroll: true, reason: 'android_resume' });
  assert.deepEqual([...h1.ctx.currentMessages.map(m => m.id)], ['old-1', 'm-0', 'm-1', 'm-2']);
  assert.equal(h1.ctx.currentMessages[2].content, '编辑后文案');
  assert.equal(h1.ctx.hasMoreMessages, true);
  assert.equal(h1.msgEl.scrollTop, 200);
  assert.equal(h1.stats().scrollBottomCount, 0);
  assert.equal(h1.stats().resetCalls, 0);
  assert.equal(h1.stats().updateBtnCalls, 1);

  // 场景 2：后台新增超一页（与当前已展示列表零交集）→ 自动进入历史切片，绝不拼接断层列表
  const hGap = createPrivateHarness({
    scrollTop: 150,
    scrollHeight: 1400,
    clientHeight: 600,
    hasNewer: false,
    pageSize: 2,
    initialMsgs: [
      { id: 'old-1', created_at: 10, content: '旧消息1' },
      { id: 'old-2', created_at: 20, content: '旧消息2' },
    ],
    serverMsgs: [
      { id: 'new-9', created_at: 900, content: '超出一页的新消息1' },
      { id: 'new-10', created_at: 910, content: '超出一页的新消息2' },
    ],
  });
  await hGap.ctx.refreshCurrentConversationFromServer({ scroll: true, reason: 'android_resume' });
  assert.deepEqual([...hGap.ctx.currentMessages.map(m => m.id)], ['old-1', 'old-2']);
  assert.deepEqual(JSON.parse(JSON.stringify(hGap.stats().enterSliceCalls)), [{ hasNewer: true }]);
  assert.equal(hGap.stats().liveInHistoryCalls, 2);
  assert.equal(hGap.stats().scrollBottomCount, 0);
  assert.equal(hGap.msgEl.scrollTop, 150);

  // 场景 3：并发 revision 变化触发 500ms 重试时，仍保留 android_resume 参数，不破坏阅读位置
  let fetchCount = 0;
  const hRetry = createPrivateHarness({
    scrollTop: 240,
    scrollHeight: 1400,
    clientHeight: 600,
    hasNewer: false,
    pageSize: 2,
    initialMsgs: [
      { id: 'old-1', created_at: 10, content: '旧消息' },
      { id: 'm-1', created_at: 100, content: '消息1' },
    ],
    onFetch: ctx => {
      fetchCount++;
      if (fetchCount === 1) ctx.privateMessageRevision++;
      return [
        { id: 'm-1', created_at: 100, content: '消息1' },
        { id: 'm-2', created_at: 120, content: '并发新消息' },
      ];
    },
  });
  const firstResult = await hRetry.ctx.refreshCurrentConversationFromServer({ scroll: true, reason: 'android_resume' });
  assert.equal(firstResult, false);
  assert.equal(hRetry.scheduled.length, 1);
  hRetry.scheduled[0]();
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.deepEqual([...hRetry.ctx.currentMessages.map(m => m.id)], ['old-1', 'm-1', 'm-2']);
  assert.equal(hRetry.msgEl.scrollTop, 240);
  assert.equal(hRetry.stats().scrollBottomCount, 0);
  assert.equal(hRetry.stats().resetCalls, 0);

  // 场景 4：服务端消息全部清空时正常同步清空
  const hEmpty = createPrivateHarness({
    scrollTop: 200,
    scrollHeight: 1400,
    clientHeight: 600,
    hasNewer: false,
    initialMsgs: [{ id: 'm-1', created_at: 100, content: '已删' }],
    serverMsgs: [],
  });
  await hEmpty.ctx.refreshCurrentConversationFromServer({ scroll: true, reason: 'android_resume' });
  assert.deepEqual([...hEmpty.ctx.currentMessages], []);
  assert.equal(hEmpty.ctx.hasMoreMessages, false);

  // 场景 5：处于历史切片模式（hasNewer=true），切回前台不切回最新，仅累计新消息提醒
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
  assert.deepEqual([...h2.ctx.currentMessages.map(m => m.id)], ['slice-1']);
  assert.equal(h2.msgEl.scrollTop, 320);
  assert.equal(h2.stats().scrollBottomCount, 0);
  assert.equal(h2.stats().resetCalls, 0);
  assert.equal(h2.stats().liveInHistoryCalls, 2);

  // 场景 6：原本就在底部（距底 20px），切回前台照常刷新并滚到底部
  const h3 = createPrivateHarness({
    scrollTop: 780,
    scrollHeight: 1400,
    clientHeight: 600,
    hasNewer: false,
    initialMsgs: [{ id: 'm-1', created_at: 100, content: '旧' }],
    serverMsgs: [{ id: 'm-2', created_at: 120, content: '新' }],
  });
  await h3.ctx.refreshCurrentConversationFromServer({ scroll: true, reason: 'android_resume' });
  assert.deepEqual([...h3.ctx.currentMessages.map(m => m.id)], ['m-2']);
  assert.equal(h3.stats().scrollBottomCount, 1);
  assert.equal(h3.stats().resetCalls, 1);
});

test('P0-8 聊天室切回前台保留历史阅读位置与切片，同时同步最新消息', async () => {
  const snippet = sliceBetween(
    chatroomSource,
    'async function loadMessages()',
    'async function loadOlderMessages()'
  );

  function createRoomHarness({ scrollTop, scrollHeight, clientHeight, hasNewer, initialMsgs, serverMsgs, onFetch }) {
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
    const enterSliceCalls = [];
    const scheduled = [];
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
      setTimeout: fn => { scheduled.push(fn); return scheduled.length; },
      clearTimeout() {},
      localStorage: { getItem: () => null, setItem() {} },
      crSupportsOfflineCache: () => false,
      crMergeFetchedRooms: list => list,
      crRememberResidentNames() {},
      crSyncRoomMembersState() {},
      renderRoomList() {},
      switchTab() {},
      api: async url => {
        if (url === '/rooms') return [room];
        if (onFetch) return onFetch(ctx);
        return serverMsgs;
      },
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
        enterHistorySlice(opts) { enterSliceCalls.push(opts); this.hasNewer = !!opts?.hasNewer; },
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
      scheduled,
      stats: () => ({ renderCalls, scrollBottomCalls, liveInHistoryCalls, enterSliceCalls }),
    };
  }

  // 非切片且满 100 条窗口：窗口外同时间戳老消息（cm_000 与窗口第一条同 ts）不被误删，窗口内已删消息被清除
  const fullWindowServer = Array.from({ length: 100 }, (_, i) => ({
    id: `m_${String(i + 1).padStart(3, '0')}`,
    created_at: i === 0 ? 100 : 100 + i,
    content: i === 0 ? '改后内容' : `消息${i + 1}`,
  }));
  const r1 = createRoomHarness({
    scrollTop: 260,
    scrollHeight: 1600,
    clientHeight: 600,
    hasNewer: false,
    initialMsgs: [
      { id: 'old-1', created_at: 10, content: '历史消息' },
      { id: 'm_000', created_at: 100, content: '同时间戳窗口外老消息' },
      { id: 'm_001', created_at: 100, content: '原内容' },
      { id: 'm-del', created_at: 105, content: '将被删除' },
    ],
    serverMsgs: fullWindowServer,
  });
  await r1.ctx.refreshCurrentChatroomFromServer({ scroll: true, reason: 'android_resume' });
  assert.equal(r1.stats().renderCalls, 0);
  assert.equal(r1.stats().scrollBottomCalls, 0);
  assert.equal(r1.messagesEl.scrollTop, 260);
  assert.equal(r1.ctx.crMessagesById['old-1'].content, '历史消息');
  assert.equal(r1.ctx.crMessagesById['m_000'].content, '同时间戳窗口外老消息');
  assert.equal(r1.ctx.crMessagesById['m-del'], undefined);
  assert.deepEqual(r1.messagesEl.removedIds, ['m-del']);

  // 超 100 条新消息零交集：自动进入历史切片，不强拼断层
  const rGap = createRoomHarness({
    scrollTop: 200,
    scrollHeight: 1600,
    clientHeight: 600,
    hasNewer: false,
    initialMsgs: [{ id: 'very-old', created_at: 1, content: '很老' }],
    serverMsgs: Array.from({ length: 100 }, (_, i) => ({ id: `fresh_${i}`, created_at: 500 + i, content: '新' })),
  });
  await rGap.ctx.refreshCurrentChatroomFromServer({ scroll: true, reason: 'android_resume' });
  assert.equal(rGap.stats().renderCalls, 0);
  assert.deepEqual(JSON.parse(JSON.stringify(rGap.stats().enterSliceCalls)), [{ hasNewer: true }]);
  assert.equal(rGap.stats().liveInHistoryCalls, 100);
  assert.equal(rGap.applied.length, 0);

  // 并发 revision 连续碰撞触发 500ms 重试：重试时仍保留 android_resume
  let crFetchCount = 0;
  const rRetry = createRoomHarness({
    scrollTop: 220,
    scrollHeight: 1600,
    clientHeight: 600,
    hasNewer: false,
    initialMsgs: [{ id: 'm-1', created_at: 100, content: '旧' }],
    onFetch: ctx => {
      crFetchCount++;
      if (crFetchCount <= 3) ctx.crMessageRevision++;
      return [
        { id: 'm-1', created_at: 100, content: '旧' },
        { id: 'm-2', created_at: 120, content: '并发新' },
      ];
    },
  });
  const firstRes = await rRetry.ctx.refreshCurrentChatroomFromServer({ scroll: true, reason: 'android_resume' });
  assert.equal(firstRes, false);
  assert.equal(rRetry.scheduled.length, 1);
  rRetry.scheduled[0]();
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(rRetry.stats().renderCalls, 0);
  assert.equal(rRetry.stats().scrollBottomCalls, 0);
  assert.equal(rRetry.messagesEl.scrollTop, 220);
  assert.equal(rRetry.ctx.crMessagesById['m-2'].content, '并发新');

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
    'function closeTopAionModalDialog()',
    'window.addEventListener(\'popstate\''
  );
  const chatroomSnippet = sliceBetween(
    chatroomSource,
    'function crCloseTopAionModalDialog()',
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

test('P0-9 复用 aion-dialog.js 原生取消机制关闭 dialog.aion-modal-dialog 并正常结束 Promise', async () => {
  const privateSnippet = sliceBetween(
    chatSource,
    'function closeTopAionModalDialog()',
    'function closeTopPrivateOverlay()'
  );
  const chatroomSnippet = sliceBetween(
    chatroomSource,
    'function crCloseTopAionModalDialog()',
    'window.handleAionBack = function handleChatroomBack()'
  );

  function createDialogDom() {
    const mounted = [];
    function makeNode(tag) {
      const listeners = new Map();
      const attrs = new Map();
      const children = [];
      const node = {
        tagName: String(tag).toUpperCase(),
        className: '',
        textContent: '',
        value: '',
        open: false,
        isConnected: false,
        append(...items) { items.forEach(c => { children.push(c); c.isConnected = true; }); },
        addEventListener(type, fn) {
          if (!listeners.has(type)) listeners.set(type, []);
          listeners.get(type).push(fn);
        },
        dispatchEvent(evt) {
          (listeners.get(evt.type) || []).forEach(fn => fn(evt));
          return true;
        },
        setAttribute(k, v) { attrs.set(k, String(v)); },
        hasAttribute(k) { return attrs.has(k); },
        showModal() { this.open = true; attrs.set('open', ''); },
        close() { this.open = false; attrs.delete('open'); },
        remove() {
          this.isConnected = false;
          const idx = mounted.indexOf(this);
          if (idx >= 0) mounted.splice(idx, 1);
        },
        focus() {},
        select() {},
        click() { this.dispatchEvent({ type: 'click', target: this, preventDefault() {} }); },
        querySelector(sel) {
          const all = [];
          const walk = n => { (n._children || []).forEach(c => { all.push(c); walk(c); }); };
          walk(this);
          const classes = sel.split(',').map(s => s.trim().replace(/^\./, ''));
          return all.find(c => classes.some(cls => String(c.className || '').split(/\s+/).includes(cls))) || null;
        },
        _children: children,
      };
      return node;
    }
    const document = {
      body: {
        append(node) {
          node.isConnected = true;
          mounted.push(node);
        },
      },
      createElement: makeNode,
      querySelectorAll(sel) {
        if (sel === 'dialog.aion-modal-dialog') {
          return mounted.filter(n => n.tagName === 'DIALOG' && n.className === 'aion-modal-dialog');
        }
        return [];
      },
    };
    return { document, mounted };
  }

  const dom = createDialogDom();
  const ctx = {
    document: dom.document,
    Event,
    Promise,
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(dialogSource, ctx);
  vm.runInContext(privateSnippet, ctx);
  vm.runInContext(chatroomSnippet, ctx);

  // 私聊关闭 aionConfirm → Promise resolve(false)
  const confirmP = ctx.aionConfirm('确认删除吗？');
  assert.equal(dom.mounted.length, 1);
  assert.equal(ctx.closeTopAionModalDialog(), true);
  assert.equal(await confirmP, false);
  assert.equal(dom.mounted.length, 0);

  // 聊天室关闭 aionPrompt → Promise resolve(null)
  const promptP = ctx.aionPrompt('请输入名称', '默认值');
  assert.equal(dom.mounted.length, 1);
  assert.equal(ctx.crCloseTopAionModalDialog(), true);
  assert.equal(await promptP, null);
  assert.equal(dom.mounted.length, 0);

  // 关闭 aionAlert → Promise resolve(undefined)
  const alertP = ctx.aionAlert('提示');
  assert.equal(dom.mounted.length, 1);
  assert.equal(ctx.closeTopAionModalDialog(), true);
  assert.equal(await alertP, undefined);
  assert.equal(dom.mounted.length, 0);

  // 无弹窗时返回 false
  assert.equal(ctx.closeTopAionModalDialog(), false);
  assert.equal(ctx.crCloseTopAionModalDialog(), false);
});

test('P1-6 子页浮层顶部安全区对齐 env(safe-area-inset-top) 并保留桌面贴顶覆盖', () => {
  assert.match(chatCss, /#subPageOverlay\s*\{[^}]*--subpage-safe-top:\s*max\(34px,\s*env\(safe-area-inset-top\)\)/);
  assert.match(chatCss, /@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)[\s\S]*#subPageOverlay\.desktop-flush-subpage\s*\{\s*--subpage-safe-top:\s*0px;/);
});
