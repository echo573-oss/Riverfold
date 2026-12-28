'use strict';
// B6：聊天室页面复用同一套渲染与流式处理来展示新居民。
// - 新居民按名字和头像显示，样式类统一为 resident（沿用伴侣那一档样式，不另起一套）；
// - 新居民单聊只开放聊天：原两人的专属入口由一条 data-full-access-only 规则收起；
// - resident_* 流事件按事件里的 sender 进同一个流式气泡；原两人的事件与渲染不变。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const ROOT = __dirname;
const source = fs.readFileSync(path.join(ROOT, 'static', 'chatroom.js'), 'utf8');
const MAN = '6f1f6b1e-2d1c-4a5e-9b3c-1e2f3a4b5c6d';

function block(start, end) {
  const i = source.indexOf(start);
  const j = source.indexOf(end, i);
  assert.ok(i >= 0 && j > i, `missing ${start}`);
  return source.slice(i, j);
}

function renderer(currentRoom) {
  const markdown = require('./static/chatroom-markdown.js');
  const context = {
    currentRoom,
    document: { readyState: 'loading', addEventListener() {} },
    AVATARS: { user: '/u.png', aion: '/a.png', connor: '/c.png' },
    crMemoryRecordMsgIds: new Set(),
    crName: sender => ({ user: '读者', aion: '甲', connor: '乙', [MAN]: '小满' })[sender] || '居民',
    crStripWishFulfillmentMarker: value => value,
    crWithWishFallbackAttachments: message => message.attachments || [],
    crBandVibrationNoteHtml: () => '',
    crMsgFeedbackHtml: () => '',
    esc: markdown.escapeHtml,
    escWithTransfer: markdown.escapeHtml,
    escWithImages: markdown.escapeHtml,
    renderToyAttachments: () => '',
    renderAttachments: () => '',
    timeStr: () => '16:42',
    window: { LoungeVisitUI: null, ChatroomMarkdown: markdown, SystemNoticeUI: require('./static/system-notice-ui.js') },
  };
  context.window.AionPat = require('./static/pat.js');
  context.window.addEventListener = () => {};
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(ROOT, 'static', 'kitchen-cards.js'), 'utf8'), context);
  vm.runInContext([
    block('function crMsgMenuHtml', 'function crCanRateAiMsg'),
    block('function crMsgSenderLineHtml', 'function crEnsureMsgMenu'),
    block('function crBubbleParts', 'let crProactiveCompanionshipStatus'),
    block('function crBubbleUnitHtml', 'function crBandVibrationNoteHtml'),
    block('function crPrivateWhisperNoteHtml', 'let crMsgFeedbackPopover'),
  ].join('\n'), context);
  return context;
}

const DIRECT = { id: 'man', type: 'connor_1v1', members: [{ id: 'user', name: '读者' }, { id: MAN, name: '小满' }] };

test('a resident message reuses the companion look under its own name and avatar', () => {
  const ctx = renderer(DIRECT);
  const html = ctx.msgHTML({ id: 'r1', sender: MAN, content: '我折了一只纸船。', attachments: [], starred: 0 });
  assert.match(html, /class="message-row resident"/);
  assert.match(html, /class="message-unit resident ai-message-unit/);
  assert.match(html, /class="sender-label resident">小满</);
  assert.match(html, /class="message-text-flow resident"/);
  assert.match(html, /src="data:image\/svg\+xml;charset=utf-8,[^"]+"/);
  assert.match(decodeURIComponent(html.match(/data:image\/svg\+xml;charset=utf-8,([^"]+)"/)[1]), />小</);
  // 稳定 ID 只出现在内部属性里，不当名字显示；新居民没有语音重听、拍一拍和改 AI 回复。
  assert.doesNotMatch(html.replace(/data-pat-target="[^"]*"|crOpenResidentDirect\('[^']*'\)/g, ''), new RegExp(MAN));
  assert.doesNotMatch(html, /crReplayTTS|双击拍拍|分支聊天/);
  assert.match(html, /editChatroomAiMsg/);
  assert.doesNotMatch(ctx.crMsgMenuHtml('anon:甲', 'hidden', { starred: 0 }), /editChatroomAiMsg/);
  assert.match(html, /regenerateChatroomMsg\('r1'\)/);
});

test('legacy senders render exactly as before', () => {
  const ctx = renderer({ id: 'd', type: 'connor_1v1' });
  const html = ctx.msgHTML({ id: 'c1', sender: 'connor', content: '在呢。', attachments: [], starred: 0 });
  assert.match(html, /class="message-row connor"/);
  assert.match(html, /class="sender-label connor">乙</);
  assert.match(html, /src="\/c\.png"/);
  assert.match(html, /crReplayTTS\('c1'/);
  assert.match(html, /title="双击拍拍"/);
  assert.match(html, /分支聊天/);
  const user = ctx.msgHTML({ id: 'u1', sender: 'user', content: '你好', attachments: [], starred: 0 });
  assert.match(user, /class="message-row user"/);
});

test('direct partner and access follow the room legacy_scene and member projection', () => {
  const ctx = renderer(null);
  assert.equal(ctx.crDirectPartner(DIRECT), MAN);
  assert.equal(ctx.crRoomAccess(DIRECT), 'chat');
  // 含任意新居民的扩员群聊、纯新居民群聊与后端 legacy_scene=false 统一走 chat 档。
  assert.equal(ctx.crRoomAccess({ type: 'group', members: [{ id: 'user' }, { id: 'aion' }, { id: MAN }] }), 'chat');
  assert.equal(ctx.crRoomAccess({ type: 'group', current_speakers: [{ id: MAN }] }), 'chat');
  assert.equal(ctx.crRoomAccess({ type: 'group', legacy_scene: false, current_speakers: [{ id: 'aion' }] }), 'chat');
  // 曾加入的新居民已离开时，以权威 legacy_scene=true 为准恢复 full 档。
  assert.equal(ctx.crRoomAccess({
    type: 'group', legacy_scene: true,
    members: [{ id: 'user' }, { id: 'aion' }, { id: 'connor' }, { id: MAN }],
  }), 'full');
  // 旧数据没有成员投影的单聊房按原第二槽处理；群聊没有单聊对象。
  assert.equal(ctx.crDirectPartner({ type: 'connor_1v1' }), 'connor');
  assert.equal(ctx.crRoomAccess({ type: 'connor_1v1' }), 'full');
  assert.equal(ctx.crRoomAccess({ type: 'group', members: [{ id: 'user' }, { id: 'aion' }, { id: 'connor' }] }), 'full');
  assert.equal(ctx.crDirectPartner({ type: 'group', members: [{ id: MAN }] }), '');
  assert.equal(ctx.crRoomAccess(null), 'full');
  assert.equal(ctx.crIsResident('connor'), false);
  assert.equal(ctx.crIsResident(MAN.toUpperCase()), false);
});

test('a resident in the round table offers a private chat entry in its message menu', () => {
  const ctx = renderer({ id: 'g', type: 'group' });
  assert.match(ctx.crMsgMenuHtml(MAN, 'r2', { starred: 0 }), new RegExp(`crOpenResidentDirect\\('${MAN}'\\)`));
  assert.doesNotMatch(ctx.crMsgMenuHtml('aion', 'a2', { starred: 0 }), /crOpenResidentDirect/);
  assert.doesNotMatch(renderer(DIRECT).crMsgMenuHtml(MAN, 'r3', { starred: 0 }), /crOpenResidentDirect/);
});

test('resident stream events drive the same streaming bubble with the event sender', () => {
  const calls = [];
  const ctx = {
    crFinalMessageIds: new Set(), crSseMessageIds: {}, streamingBubble: null, streamingText: '',
    pendingStreamSender: null, pendingStreamId: null,
    crIsResident: id => id === MAN,
    // 匿名讨论的 anon:代号 发言人（handleSSE 一并认可）；这里只发普通居民事件，判断恒为否。
    crIsAnonymousSender: id => typeof id === 'string' && id.startsWith('anon:'),
    crName: id => (id === MAN ? '小满' : id),
    crRememberTTSMsgSender: (id, sender) => calls.push(['tts', id, sender]),
    appendTyping: name => calls.push(['typing', name]),
    updateTypingStatus: name => calls.push(['status', name]),
    startStreamingBubble(sender, id) { calls.push(['bubble', sender, id]); ctx.streamingBubble = {}; },
    feedStreamingChunk: text => calls.push(['chunk', text]),
    resetStreamingBubble: sender => calls.push(['reset', sender]),
    discardStreamingBubble: () => { calls.push(['discard']); ctx.streamingBubble = null; ctx.streamingText = ''; },
    crHandleReplyFailure: data => calls.push(['failed', data.sender]),
    crStripScheduleCommands: text => text,
    endStreamingBubble: message => calls.push(['end', message?.id]),
    appendMessage: message => calls.push(['append', message.id]),
    // 收尾后消息行已在页面上（data-msg-id），不会再追加一遍。
    document: { getElementById: () => null, querySelector: () => ({}) },
  };
  vm.createContext(ctx);
  const start = source.indexOf('function handleSSE(');
  vm.runInContext(source.slice(start, source.indexOf('\n}', start) + 2), ctx);
  ctx.handleSSE({ type: 'resident_start', id: 'r9', sender: MAN });
  ctx.handleSSE({ type: 'resident_chunk', content: '纸船', sender: MAN });
  ctx.handleSSE({ type: 'resident_done', sender: MAN, message: { id: 'r9', sender: MAN, content: '纸船漂远了' } });
  // 认不出的居民事件不处理。
  ctx.handleSSE({ type: 'resident_start', id: 'x', sender: 'connor' });
  assert.deepEqual(calls, [
    ['tts', 'r9', MAN], ['typing', '小满'], ['bubble', MAN, 'r9'], ['chunk', '纸船'],
    ['tts', 'r9', MAN], ['end', 'r9'],
  ]);
  // 停用或成员变化作废（message: null）时收起流式气泡，不留假消息。
  calls.length = 0;
  ctx.streamingBubble = null;
  ctx.handleSSE({ type: 'resident_start', id: 'r10', sender: MAN });
  ctx.handleSSE({ type: 'resident_chunk', content: '说到一半', sender: MAN });
  ctx.handleSSE({ type: 'resident_done', sender: MAN, message: null });
  assert.deepEqual(calls, [
    ['tts', 'r10', MAN], ['typing', '小满'], ['bubble', MAN, 'r10'], ['chunk', '说到一半'], ['discard'],
  ]);
  calls.length = 0;
  ctx.streamingBubble = null;
  ctx.handleSSE({ type: 'connor_start', id: 'c9' });
  ctx.handleSSE({ type: 'connor_failed', sender: 'connor' });
  ctx.handleSSE({ type: 'resident_failed', sender: MAN });
  assert.deepEqual(calls, [['tts', 'c9', 'connor'], ['typing', 'connor'], ['failed', 'connor'], ['failed', MAN]]);
});

test('discardStreamingBubble removes the streaming row and loadRooms refreshes current room title', async () => {
  let removed = false;
  let typingRemoved = false;
  const streamRow = { remove() { removed = true; } };
  const ctx = {
    rooms: [],
    currentRoom: { ...DIRECT, title: '和 小满 私聊' },
    roomTitleEl: { textContent: '和 小满 私聊' },
    streamingBubble: { closest: sel => sel === '.message-row' ? streamRow : null },
    streamingText: '说到一半',
    streamingLookup: { id: 'k' },
    crMessageRevision: 0,
    messagesEl: { querySelector: sel => sel === '.typing-indicator' ? { remove() { typingRemoved = true; } } : null },
    crRememberResidentNames() {},
    renderRoomList() {},
    api: async () => [{ ...DIRECT, title: '和 小满新名 私聊' }],
  };
  vm.createContext(ctx);
  vm.runInContext(
    block('function discardStreamingBubble()', 'function endStreamingBubble(')
    + block('async function loadRooms()', '// 当前窗口能用哪些功能'),
    ctx,
  );
  ctx.discardStreamingBubble();
  assert.equal(removed, true);
  assert.equal(typingRemoved, true);
  assert.equal(ctx.streamingBubble, null);
  assert.equal(ctx.streamingText, '');
  await ctx.loadRooms();
  assert.equal(ctx.currentRoom.title, '和 小满新名 私聊');
  assert.equal(ctx.roomTitleEl.textContent, '和 小满新名 私聊');
});

test('generation control tracks resident replies like the original two', () => {
  const sandbox = { console: { info() {} }, AbortController, performance: { now: () => 0 } };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(ROOT, 'static', 'generation-control.js'), 'utf8')
    + '\nthis.Control = ChatGenerationControl;', sandbox);
  const preparing = [];
  const control = new sandbox.Control({ surface: 'chatroom', baseUrl: () => '', onPreparing: sender => preparing.push(sender) });
  const generation = control.begin('room');
  assert.equal(control.accepts({ type: 'preparing', sender: MAN }, generation), true);
  assert.equal(control.accepts({ type: 'resident_start', id: 'r1', sender: MAN }, generation), true);
  assert.ok(generation.messageIds.has('r1'));
  assert.deepEqual(preparing.slice(-2), [MAN, null]);
});

test('a hand-written transfer in a resident window is stopped before sending', () => {
  const ctx = { currentRoom: DIRECT, crConnorName: '乙', crAiName: '甲', crUserName: '读者' };
  vm.createContext(ctx);
  vm.runInContext(block('function crMsgMenuHtml', 'function crCanRateAiMsg') + block('function crTransferProblem', 'function crOpenTransferDialog'), ctx);
  assert.equal(ctx.crTransferProblem('请收下[转账：3元]'), '这位居民暂时不能收转账。');
  assert.equal(ctx.crTransferProblem('今天天气不错'), '');
  ctx.currentRoom = { id: 'd', type: 'connor_1v1' };
  assert.equal(ctx.crTransferProblem('请收下[转账：3元]'), '');
});

test('residents share the companion styles and Lumi-only entries fold with one rule', () => {
  const css = fs.readFileSync(path.join(ROOT, 'static', 'chatroom.css'), 'utf8');
  // 不另起一套样式：resident 只出现在与伴侣同一条规则的 :is(...) 里，外加一条收起专属入口的规则。
  const residentRules = css.split('}').filter(rule => /\.resident\b/.test(rule));
  assert.ok(residentRules.length >= 8);
  for (const rule of residentRules) assert.match(rule, /:is\([^)]*\.connor, \.resident[^)]*\)|:is\(\.aion, \.connor, \.resident/);
  assert.match(css, /body\[data-room-access="chat"\] \[data-full-access-only\]/);
  assert.doesNotMatch(css, /\[style\*="none"\]/);
  assert.match(css, /#rowReasoningEffort[\s\S]*grid-auto-flow:\s*column/);
  const html = fs.readFileSync(path.join(ROOT, 'static', 'chatroom.html'), 'utf8');
  for (const entry of ['window.AionRps?.start()', 'VoiceCall.openChatroom()', 'crOpenWhisper()', 'crOpenTransferDialog()',
    'crInsertFutureLetterPrompt()', 'openMemory()', 'crOpenPersona()', 'crOpenDiary()', 'crOpenToyControls()',
    'crOpenWalletPanel()']) {
    const at = html.indexOf(entry);
    assert.ok(at > 0, entry);
    const tag = html.slice(html.lastIndexOf('<', at), html.indexOf('>', at) + 1);
    assert.match(tag, /data-full-access-only/, entry);
  }
  assert.match(html, /id="chatroomLabPane"[^>]*data-full-access-only/);
  assert.match(html, /id="replyAionBtn"[^>]*data-full-access-only/);
  assert.match(html, /id="replyConnorBtn"[^>]*data-full-access-only/);
  assert.match(html, /id="fieldReplyOrder"[^>]*data-full-access-only/);
  for (const keepId of ['setContextLimit', 'fieldAiRounds', 'gcGroupSettingsBlock', 'rowReasoningEffort', 'gcReflectPlusMenuItem', 'aiChatBtn']) {
    const at = html.indexOf(`id="${keepId}"`);
    assert.ok(at > 0, keepId);
    const tag = html.slice(html.lastIndexOf('<', at), html.indexOf('>', at) + 1);
    assert.doesNotMatch(tag, /data-full-access-only/, keepId);
  }
  assert.match(html, /<div class="settings-inline-row" id="rowReasoningEffort">/);
  assert.doesNotMatch(html.match(/<div class="settings-inline-row" id="rowReasoningEffort">/)[0], /data-full-access-only/);
  assert.match(html, /<div class="settings-inline-row" data-full-access-only>\s*<div class="field" id="fieldFableCache"/);
  for (const section of ['settings-model-row', 'ambient-voice-settings']) {
    assert.match(html, new RegExp(`class="settings-inline-row ${section}"[^>]*data-full-access-only|class="settings-section-compact ${section}"[^>]*data-full-access-only`));
  }
});

test('offline cache skips resident direct rooms and expanded rooms', () => {
  const ctx = renderer(null);
  assert.equal(ctx.crSupportsOfflineCache(DIRECT), false);
  assert.equal(ctx.crSupportsOfflineCache({ id: 'exp', type: 'group', members: [{ id: 'user' }, { id: 'aion' }, { id: MAN }] }), false);
  assert.equal(ctx.crSupportsOfflineCache({ id: 'd', type: 'connor_1v1', members: [{ id: 'user' }, { id: 'connor' }] }), true);
  assert.equal(ctx.crSupportsOfflineCache({ id: 'g', type: 'group', members: [{ id: 'user' }, { id: 'aion' }, { id: 'connor' }] }), true);
});

test('saving settings in a resident direct room only patches context_limit and per-window effort', async () => {
  const apiCalls = [];
  const fetchCalls = [];
  const nodes = {
    saveSettingsBtn: { disabled: false, textContent: '保存' },
    setContextLimit: { value: '50' },
    setAiRounds: { value: '3' },
    setReplyOrder: { value: 'connor' },
    setAionModel: { value: 'red' },
    setConnorModel: { value: 'blue' },
    setReasoningEffort: { value: 'high', dataset: { initial: 'low' } },
    fieldReasoningEffort: { style: { display: '' } },
    setAi302Effort: { value: 'high', dataset: { initial: 'low' } },
    fieldAi302Effort: { style: { display: '' } },
    setFableCache: { value: 'on', dataset: { initial: 'off' } },
    fieldFableCache: { style: { display: '' } },
    setCodexVerbosity: { value: 'high' },
    setIncludeCrossMessages: { checked: false },
    setIncludePeerDm: { checked: false },
    setTtsEnabled: { checked: true },
    setTtsAionVoice: { value: 'va' },
    setTtsConnorVoice: { value: 'vc' },
  };
  const ctx = {
    currentRoom: { ...DIRECT, title: '和 小满 私聊' },
    rooms: [{ ...DIRECT, title: '和 小满 私聊' }],
    chatroomModel: 'red', chatroomConnorModel: 'blue', chatroomModels: [],
    roomTitleEl: { textContent: '' },
    document: { getElementById: id => nodes[id] || null },
    crAmbientReadInputs: () => ({ ambient_voice_enabled: true }),
    api: async (p, opts) => { apiCalls.push([p, JSON.parse(opts.body)]); return { ok: true, room: { context_limit: 50 }, config: {} }; },
    fetch: async (...args) => { fetchCalls.push(args); return { ok: true }; },
    renderRoomList() {}, crSaveSettingsSnapshot() {}, closeSettings() {}, toast() {},
    crApplyAmbientVoiceConfig() { throw new Error('should not mutate ambient config'); },
    crSendTTSState() { throw new Error('should not mutate TTS state'); },
    updateHeaderActions() {}, crAmbientSyncRunning: async () => {},
  };
  vm.createContext(ctx);
  vm.runInContext(
    block('function crIsResident', 'function crCanRateAiMsg')
    + block('async function saveSettings()', 'async function triggerDigest()'),
    ctx,
  );
  await ctx.saveSettings();
  assert.deepEqual(apiCalls, [['/rooms/man/settings', { context_limit: 50 }]]);
  assert.deepEqual(
    fetchCalls.map(([url, opts]) => [url, JSON.parse(opts.body)]),
    [
      ['/api/settings/siwc_reasoning_effort', { scope: 'room', window_id: 'man', native: false, reasoning_effort: 'high' }],
      ['/api/settings/siwc_reasoning_effort', { scope: 'room', window_id: 'man', native: true, reasoning_effort: 'high' }],
    ],
  );
  assert.equal(ctx.currentRoom.context_limit, 50);
  assert.equal(ctx.currentRoom.reasoning_effort, 'high');
  assert.equal(ctx.currentRoom.ai302_effort, 'high');
  assert.equal(nodes.setReasoningEffort.dataset.initial, 'high');
  assert.equal(nodes.setAi302Effort.dataset.initial, 'high');
});

test('saveSettings skips hidden or unchanged effort fields and preserves committed state on partial failure', async () => {
  const apiCalls = [];
  const fetchCalls = [];
  const snapshots = [];
  let closed = 0;
  let failNative = true;
  const nodes = {
    saveSettingsBtn: { disabled: false, textContent: '保存' },
    setContextLimit: { value: '60' },
    setAiRounds: { value: '1' },
    setReplyOrder: { value: 'random' },
    setAionModel: { value: 'std' },
    setConnorModel: { value: 'std' },
    // 隐藏字段即使 value != initial 也不得写入；未改字段也不得发请求。
    setReasoningEffort: { value: 'high', dataset: { initial: 'high' } },
    fieldReasoningEffort: { style: { display: '' } },
    setAi302Effort: { value: 'max', dataset: { initial: 'low' } },
    fieldAi302Effort: { style: { display: 'none' } },
    setFableCache: { value: '1h', dataset: { initial: '5m' } },
    fieldFableCache: { style: { display: 'none' } },
    setCodexVerbosity: { value: 'high' },
    setIncludeCrossMessages: { checked: true },
    setIncludePeerDm: { checked: true },
    setTtsEnabled: { checked: false },
    setTtsAionVoice: { value: '' },
    setTtsConnorVoice: { value: '' },
  };
  const ctx = {
    currentRoom: { ...DIRECT, title: '和 小满 私聊', context_limit: 30 },
    rooms: [{ ...DIRECT, title: '和 小满 私聊', context_limit: 30 }],
    chatroomModel: 'std', chatroomConnorModel: 'std', chatroomModels: [],
    roomTitleEl: { textContent: '' },
    document: { getElementById: id => nodes[id] || null },
    crAmbientReadInputs: () => ({}),
    api: async (p, opts) => {
      const body = JSON.parse(opts.body);
      apiCalls.push([p, body]);
      return { ok: true, room: { id: 'man', title: '和 小满 私聊', context_limit: body.context_limit }, config: {} };
    },
    fetch: async (url, opts) => {
      const body = JSON.parse(opts.body);
      fetchCalls.push([url, body]);
      if (body.native && failNative) return { ok: false };
      return { ok: true };
    },
    renderRoomList() {},
    crSaveSettingsSnapshot(room, cfg) { snapshots.push({ room: { ...room }, cfg: { ...cfg } }); },
    closeSettings() { closed += 1; },
    toast() {},
    crApplyAmbientVoiceConfig() {}, crSendTTSState() {}, updateHeaderActions() {}, crAmbientSyncRunning: async () => {},
  };
  vm.createContext(ctx);
  vm.runInContext(
    block('function crIsResident', 'function crCanRateAiMsg')
    + block('async function saveSettings()', 'async function triggerDigest()'),
    ctx,
  );
  // 1) 未修改且另一项隐藏：只 PATCH context_limit，零推理强度 PUT。
  await ctx.saveSettings();
  assert.equal(fetchCalls.length, 0);
  assert.equal(closed, 1);

  // 2) 两项都可见且修改：第一项成功、第二项失败 -> 已提交部分同步到 currentRoom/snapshot/initial，弹窗保持打开。
  nodes.setContextLimit.value = '75';
  nodes.setReasoningEffort.value = 'xhigh';
  nodes.fieldAi302Effort.style.display = '';
  nodes.setAi302Effort.value = 'max';
  nodes.setAi302Effort.dataset.initial = 'low';
  await ctx.saveSettings();
  assert.equal(closed, 1);
  assert.equal(ctx.currentRoom.context_limit, 75);
  assert.equal(ctx.currentRoom.reasoning_effort, 'xhigh');
  assert.equal(ctx.currentRoom.ai302_effort, undefined);
  assert.equal(nodes.setReasoningEffort.dataset.initial, 'xhigh');
  assert.equal(nodes.setAi302Effort.dataset.initial, 'low');
  assert.equal(snapshots.at(-1).room.reasoning_effort, 'xhigh');

  // 3) 重试保存：仅补发失败的 ai302_effort，不再重复发已成功的 reasoning_effort。
  fetchCalls.length = 0;
  failNative = false;
  await ctx.saveSettings();
  assert.deepEqual(fetchCalls, [
    ['/api/settings/siwc_reasoning_effort', { scope: 'room', window_id: 'man', native: true, reasoning_effort: 'max' }],
  ]);
  assert.equal(closed, 2);
  assert.equal(ctx.currentRoom.ai302_effort, 'max');
  assert.equal(nodes.setAi302Effort.dataset.initial, 'max');
});

test('openSettings converges resident_effort_routes sync and preserves user edits during async load', async () => {
  const nodes = {
    settingsOverlay: { classList: { add() {}, toggle() {} } },
    setContextLimit: { value: '30' },
    setAiRounds: { value: '1' },
    setAionModel: { innerHTML: '', value: 'std' },
    setConnorModel: { innerHTML: '', value: 'std' },
    setReasoningEffort: { value: 'medium', dataset: { initial: 'medium' } },
    setCodexVerbosity: { value: 'high' },
    optAion: { textContent: '' },
    optConnor: { textContent: '' },
    setReplyOrder: { value: 'random' },
    fieldAiRounds: { style: { display: '' } },
    fieldReplyOrder: { style: { display: '' } },
    fieldAionModel: { style: { display: '' } },
    fieldAionVoice: { style: { display: '' } },
    fieldReasoningEffort: { style: { display: '' } },
    fieldAi302Effort: { style: { display: 'none' } },
    fieldFableCache: { style: { display: 'none' } },
    setFableCache: { value: '', dataset: {} },
    setAi302Effort: { value: '', dataset: {} },
    setTtsEnabled: { checked: false },
    setTtsAionVoice: { value: '' },
    setTtsConnorVoice: { value: '' },
  };
  let resolveSettings;
  const ctx = {
    currentRoom: { ...DIRECT, title: '和 小满 私聊', context_limit: 30 },
    crSettingsDirtyAt: 0,
    crSettingsLoadingRoomId: null,
    chatroomModels: [
      { key: 'std', provider: 'siwc' },
      { key: 'native', provider: '302.ai', ai302_effort: 'high' },
    ],
    chatroomModel: 'std', chatroomConnorModel: 'std', chatroomReplyOrder: 'random',
    crAiName: '甲', crConnorName: '乙', crTtsEnabled: false, crTtsAionVoice: '', crTtsConnorVoice: '',
    localStorage: { getItem: () => null },
    document: { getElementById: id => nodes[id] || null },
    applyChatroomNames() {}, crApplyAmbientVoiceConfig() {}, crCurrentSettingsConfig: () => ({}),
    renderModelOptions: () => '', updateHeaderActions() {},
    crApplyIntimacyState() {}, crIntimacyEnabled: () => false, crSyncIntimacy() {},
    crLoadSettingsSnapshot: () => null, crSaveSettingsSnapshot() {}, crLoadTTSVoices() {},
    fetchChatroomModels: async () => {}, toast() {},
    api: () => new Promise(resolve => { resolveSettings = resolve; }),
  };
  vm.createContext(ctx);
  vm.runInContext(
    block('function crIsResident', 'function crCanRateAiMsg')
    + block('function crModelEffort(', 'function closeSettings('),
    ctx,
  );
  const opening = ctx.openSettings();
  // 用户在异步设置返回前已经改了上下文条数
  nodes.setContextLimit.value = '88';
  ctx.crSettingsDirtyAt = Date.now() + 10;
  resolveSettings({
    room: { ...DIRECT, context_limit: 30, resident_effort_routes: ['native'] },
    config: { ai302_effort: 'max', reasoning_effort: 'low' },
  });
  await opening;
  assert.equal(nodes.setContextLimit.value, '88');
  assert.deepEqual(ctx.currentRoom.resident_effort_routes, ['native']);
  assert.equal(nodes.fieldReasoningEffort.style.display, 'none');
  assert.equal(nodes.fieldAi302Effort.style.display, '');
  assert.equal(nodes.setAi302Effort.value, 'max');
});

test('crModelEffort follows resident_effort_routes for direct and expanded rooms without exposing fable cache', () => {
  const nodes = {
    fieldAionModel: { style: { display: '' } },
    setAionModel: { value: 'std' },
    setConnorModel: { value: 'std' },
    fieldReasoningEffort: { style: { display: '' } },
    fieldAi302Effort: { style: { display: 'none' } },
    fieldFableCache: { style: { display: 'none' } },
    setFableCache: { value: '', dataset: {} },
    setAi302Effort: { value: '', dataset: { windowEffort: 'max' } },
  };
  const ctx = {
    currentRoom: null,
    chatroomModels: [
      { key: 'std', provider: 'siwc' },
      { key: 'native', provider: '302.ai', ai302_effort: 'high', fable_cache: '5m' },
    ],
    document: { getElementById: id => nodes[id] || null },
  };
  vm.createContext(ctx);
  vm.runInContext(
    block('function crIsResident', 'function crCanRateAiMsg')
    + block('function crModelEffort(', 'function crPopulateSettings('),
    ctx,
  );
  // 新居民单聊绑定 302.ai：仅显示 302.AI 推理强度，不露出提示缓存。
  ctx.crModelEffort(true, { ...DIRECT, resident_effort_routes: ['native'] });
  assert.equal(nodes.fieldReasoningEffort.style.display, 'none');
  assert.equal(nodes.fieldAi302Effort.style.display, '');
  assert.equal(nodes.fieldFableCache.style.display, 'none');
  assert.equal(nodes.setAi302Effort.value, 'max');
  // 新居民单聊绑定普通线路：仅显示常规推理强度。
  ctx.crModelEffort(true, { ...DIRECT, resident_effort_routes: ['std'] });
  assert.equal(nodes.fieldReasoningEffort.style.display, '');
  assert.equal(nodes.fieldAi302Effort.style.display, 'none');
  // 混合扩员群聊（岚普通线路 + 小满 302.ai，或岚 302.ai + 小满普通线路）：仅依据后端有效线路，不读隐藏 DOM，不露出提示缓存。
  nodes.setAionModel.value = 'std';
  nodes.setConnorModel.value = 'std';
  ctx.crModelEffort(true, {
    id: 'exp', type: 'group', legacy_scene: false,
    current_speakers: [{ id: 'aion' }, { id: MAN }],
    resident_effort_routes: ['std', 'native'],
  });
  assert.equal(nodes.fieldReasoningEffort.style.display, '');
  assert.equal(nodes.fieldAi302Effort.style.display, '');
  assert.equal(nodes.fieldFableCache.style.display, 'none');

  // 岚使用 302.ai、小满使用普通线路，即使隐藏 DOM 全是普通线路也必须同时显示两组推理强度。
  ctx.crModelEffort(true, {
    id: 'exp-aion-302', type: 'group', legacy_scene: false,
    current_speakers: [{ id: 'aion' }, { id: MAN }],
    resident_effort_routes: ['native', 'std'],
  });
  assert.equal(nodes.fieldReasoningEffort.style.display, '');
  assert.equal(nodes.fieldAi302Effort.style.display, '');
  assert.equal(nodes.fieldFableCache.style.display, 'none');

  // 扩员群里全员 302.ai：只显示 302.AI 档位。
  ctx.crModelEffort(true, {
    id: 'exp-all-302', type: 'group', legacy_scene: false,
    current_speakers: [{ id: 'aion' }, { id: MAN }],
    resident_effort_routes: ['native'],
  });
  assert.equal(nodes.fieldReasoningEffort.style.display, 'none');
  assert.equal(nodes.fieldAi302Effort.style.display, '');
  assert.equal(nodes.fieldFableCache.style.display, 'none');

  // 纯新居民群聊：忽略隐藏的原成员下拉框值。
  nodes.setAionModel.value = 'native';
  nodes.setConnorModel.value = 'native';
  ctx.crModelEffort(true, {
    id: 'only-new', type: 'group', legacy_scene: false,
    current_speakers: [{ id: MAN }],
    resident_effort_routes: ['std'],
  });
  assert.equal(nodes.fieldReasoningEffort.style.display, '');
  assert.equal(nodes.fieldAi302Effort.style.display, 'none');
  assert.equal(nodes.fieldFableCache.style.display, 'none');

  // 传统原两人群聊（legacy_scene=true）：仍实时读取可见下拉框并可显示提示缓存，不受陈旧 resident_effort_routes 污染。
  nodes.setAionModel.value = 'std';
  nodes.setConnorModel.value = 'std';
  ctx.crModelEffort(true, {
    id: 'legacy-g', type: 'group', legacy_scene: true,
    current_speakers: [{ id: 'aion' }, { id: 'connor' }],
    resident_effort_routes: ['native'],
  });
  assert.equal(nodes.fieldReasoningEffort.style.display, '');
  assert.equal(nodes.fieldAi302Effort.style.display, 'none');
  assert.equal(nodes.fieldFableCache.style.display, 'none');
  nodes.setAionModel.value = 'native';
  ctx.crModelEffort(true, {
    id: 'legacy-g', type: 'group', legacy_scene: true,
    current_speakers: [{ id: 'aion' }, { id: 'connor' }],
    resident_effort_routes: [],
  });
  assert.equal(nodes.fieldReasoningEffort.style.display, '');
  assert.equal(nodes.fieldAi302Effort.style.display, '');
  assert.equal(nodes.fieldFableCache.style.display, '');
});

test('expanded and pure-new groups hide manual reply buttons, reply_order and global config fields while saving group basics', async () => {
  const apiCalls = [];
  const fetchCalls = [];
  const nodes = {
    aiChatBtn: { style: { display: '' } },
    replyAionBtn: { style: { display: '' } },
    replyConnorBtn: { style: { display: '' } },
    gcReflectPlusMenuItem: { style: { display: '' } },
    saveSettingsBtn: { disabled: false, textContent: '保存' },
    setContextLimit: { value: '45' },
    setAiRounds: { value: '2' },
    setReplyOrder: { value: 'manual' },
    fieldReplyOrder: { style: { display: '' } },
    fieldAiRounds: { style: { display: '' } },
    fieldAionModel: { style: { display: '' } },
    fieldAionVoice: { style: { display: '' } },
    setAionModel: { innerHTML: '', value: 'native' },
    setConnorModel: { innerHTML: '', value: 'native' },
    setReasoningEffort: { value: 'high', dataset: { initial: 'medium' } },
    fieldReasoningEffort: { style: { display: '' } },
    setAi302Effort: { value: 'max', dataset: { initial: 'high', windowEffort: 'high' } },
    fieldAi302Effort: { style: { display: '' } },
    setFableCache: { value: '1h', dataset: { initial: '5m' } },
    fieldFableCache: { style: { display: 'none' } },
    setCodexVerbosity: { value: 'low' },
    setIncludeCrossMessages: { checked: false },
    setIncludePeerDm: { checked: false },
    setTtsEnabled: { checked: false },
    setTtsAionVoice: { value: 'tampered' },
    setTtsConnorVoice: { value: 'tampered' },
    optAion: { textContent: '' },
    optConnor: { textContent: '' },
    settingsOverlay: { classList: { toggle() {}, contains: () => true } },
    stewardMode: { hidden: true, textContent: '', title: '', setAttribute() {} },
  };
  const expandedRoom = {
    id: 'exp-1', type: 'group', title: '扩员群', legacy_scene: false,
    current_speakers: [{ id: 'aion' }, { id: MAN }],
    resident_effort_routes: ['std', 'native'],
  };
  const legacyRoom = {
    id: 'leg-1', type: 'group', title: '传统群', legacy_scene: true,
    current_speakers: [{ id: 'aion' }, { id: 'connor' }],
    resident_effort_routes: [],
  };
  const ctx = {
    currentRoom: expandedRoom,
    rooms: [expandedRoom, legacyRoom],
    aiChatBtn: nodes.aiChatBtn,
    replyAionBtn: nodes.replyAionBtn,
    replyConnorBtn: nodes.replyConnorBtn,
    chatroomModel: 'std', chatroomConnorModel: 'std',
    chatroomDefaultModel: 'std', chatroomDefaultConnorModel: 'std',
    chatroomReplyOrder: 'manual',
    chatroomModels: [
      { key: 'std', provider: 'siwc' },
      { key: 'native', provider: '302.ai', ai302_effort: 'high', fable_cache: '5m' },
    ],
    crAiName: '岚', crConnorName: 'Lumi', crTtsEnabled: true, crTtsAionVoice: 'va', crTtsConnorVoice: 'vc',
    crSettingsDirtyAt: 0,
    roomTitleEl: { textContent: '' },
    localStorage: { getItem: () => null },
    document: {
      body: { dataset: {} },
      getElementById: id => nodes[id] || null,
    },
    window: {
      GroupChatUpgrade: {
        syncRoomBanner() {},
        renderGroupSettings() {},
        readGroupSettingsInputs: () => ({ speak_mode: 'all_turn', length_preset: 'discuss', scene_context: '背景' }),
      },
    },
    applyChatroomNames() {},
    crApplyAmbientVoiceConfig() {},
    crCurrentSettingsConfig: () => ({ reply_order: 'manual', tts_enabled: true }),
    renderModelOptions: () => '',
    crAmbientReadInputs: () => ({ ambient_voice_enabled: true }),
    api: async (p, opts) => {
      apiCalls.push([p, JSON.parse(opts.body)]);
      return { ok: true, room: { ...ctx.currentRoom, context_limit: 45, ai_chat_rounds: 2 }, config: {} };
    },
    fetch: async (url, opts) => { fetchCalls.push([url, JSON.parse(opts.body)]); return { ok: true }; },
    renderRoomList() {}, crLoadSettingsSnapshot: () => ({ room: { ...ctx.currentRoom }, config: {} }),
    crSaveSettingsSnapshot() {}, closeSettings() {}, toast() {},
    crSendTTSState() { throw new Error('chat-only room must not rewrite global TTS state'); },
    crAmbientSyncRunning: async () => { throw new Error('chat-only room must not touch ambient voice'); },
  };
  vm.createContext(ctx);
  vm.runInContext(
    block('let crRoomSyncSeq = 0;', 'function crIsAnonymousSender(')
    + block('function updateHeaderActions()', 'async function loadRooms()')
    + block('function crRecordOnly()', 'let activeTab =')
    + block('function crIsResident', 'function crCanRateAiMsg')
    + block('function crModelEffort(', 'async function openSettings(')
    + block('async function saveSettings()', 'async function triggerDigest()'),
    ctx,
  );

  // 1) 扩员群在全局 manual 下隐藏手动回复按钮与回复顺序，保留互聊与各自整理记忆。
  ctx.crPopulateSettings(expandedRoom, { reply_order: 'manual', ai302_effort: 'high' });
  assert.equal(ctx.document.body.dataset.roomAccess, 'chat');
  assert.equal(nodes.replyAionBtn.style.display, 'none');
  assert.equal(nodes.replyConnorBtn.style.display, 'none');
  assert.equal(nodes.fieldReplyOrder.style.display, 'none');
  assert.equal(nodes.aiChatBtn.style.display, '');
  assert.equal(nodes.gcReflectPlusMenuItem.style.display, '');
  assert.equal(nodes.fieldReasoningEffort.style.display, '');
  assert.equal(nodes.fieldAi302Effort.style.display, '');

  // 2) 保存设置只提交群聊基础字段与窗口推理强度，不带全局配置或旧模型字段。
  nodes.setContextLimit.value = '45';
  nodes.setAiRounds.value = '2';
  nodes.setReasoningEffort.value = 'high';
  nodes.setAi302Effort.value = 'max';
  await ctx.saveSettings();
  assert.deepEqual(apiCalls, [[
    '/rooms/exp-1/settings',
    { context_limit: 45, ai_chat_rounds: 2, speak_mode: 'all_turn', length_preset: 'discuss', scene_context: '背景' },
  ]]);
  assert.deepEqual(fetchCalls, [
    ['/api/settings/siwc_reasoning_effort', { scope: 'room', window_id: 'exp-1', native: false, reasoning_effort: 'high' }],
    ['/api/settings/siwc_reasoning_effort', { scope: 'room', window_id: 'exp-1', native: true, reasoning_effort: 'max' }],
  ]);

  // 3) 成员线路切换为全 302.AI 后，crSyncRoomMembersState 立即收起常规推理强度并保留 302.AI 档位。
  ctx.crSyncRoomMembersState('exp-1', {
    legacy_scene: false,
    current_speakers: [{ id: 'aion' }, { id: MAN }],
    resident_effort_routes: ['native'],
  }, { syncModelSelects: true });
  assert.equal(nodes.fieldReasoningEffort.style.display, 'none');
  assert.equal(nodes.fieldAi302Effort.style.display, '');

  // 4) 移出新居民回到传统原两人群后，crSyncRoomMembersState 立即恢复 full 权限、手动按钮与回复顺序。
  ctx.crSyncRoomMembersState('exp-1', {
    legacy_scene: true,
    current_speakers: [{ id: 'aion' }, { id: 'connor' }],
    resident_effort_routes: [],
    aion_model: 'std',
    connor_model: 'std',
  }, { syncModelSelects: true });
  assert.equal(ctx.document.body.dataset.roomAccess, 'full');
  assert.equal(nodes.replyAionBtn.style.display, '');
  assert.equal(nodes.replyConnorBtn.style.display, '');
  assert.equal(nodes.fieldReplyOrder.style.display, '');
});

test('stale settings cache and slow room/settings fetches never clobber newer authoritative room access or effort routes', async () => {
  const snapshots = new Map([
    ['g1', {
      room: {
        id: 'g1', type: 'group', title: '旧缓存群', member_version: 0,
        legacy_scene: true, current_speakers: [{ id: 'aion' }, { id: 'connor' }],
        resident_effort_routes: [], context_limit: 55,
      },
      config: { reply_order: 'manual', reasoning_effort: 'high' },
    }],
    ['g2', {
      room: {
        id: 'g2', type: 'group', title: '后台房', member_version: 0,
        legacy_scene: true, resident_effort_routes: [],
      },
      config: {},
    }],
  ]);
  const nodes = {
    settingsOverlay: { classList: { add() {}, toggle() {}, contains: () => true } },
    setContextLimit: { value: '30' },
    setAiRounds: { value: '1' },
    setAionModel: { innerHTML: '', value: 'std' },
    setConnorModel: { innerHTML: '', value: 'std' },
    setReasoningEffort: { value: 'medium', dataset: { initial: 'medium' } },
    setCodexVerbosity: { value: 'high' },
    optAion: { textContent: '' },
    optConnor: { textContent: '' },
    setReplyOrder: { value: 'manual' },
    fieldAiRounds: { style: { display: '' } },
    fieldReplyOrder: { style: { display: '' } },
    fieldAionModel: { style: { display: '' } },
    fieldAionVoice: { style: { display: '' } },
    fieldReasoningEffort: { style: { display: '' } },
    fieldAi302Effort: { style: { display: 'none' } },
    fieldFableCache: { style: { display: 'none' } },
    setFableCache: { value: '', dataset: {} },
    setAi302Effort: { value: '', dataset: {} },
    setTtsEnabled: { checked: false },
    setTtsAionVoice: { value: '' },
    setTtsConnorVoice: { value: '' },
    aiChatBtn: { style: { display: '' } },
    replyAionBtn: { style: { display: '' } },
    replyConnorBtn: { style: { display: '' } },
    gcReflectPlusMenuItem: { style: { display: '' } },
    stewardMode: { hidden: true, textContent: '', title: '', setAttribute() {} },
  };
  let resolveSettings;
  let resolveRooms;
  const g1Live = {
    id: 'g1', type: 'group', title: '新权威群', member_version: 1,
    legacy_scene: false, current_speakers: [{ id: 'aion' }, { id: MAN }],
    resident_effort_routes: ['std', 'native'],
  };
  const g2Live = {
    id: 'g2', type: 'group', title: '后台房', member_version: 0,
    legacy_scene: true, resident_effort_routes: [],
  };
  const ctx = {
    currentRoom: { ...g1Live },
    rooms: [{ ...g1Live }, { ...g2Live }],
    crSettingsDirtyAt: 0,
    crSettingsLoadingRoomId: null,
    chatroomModels: [
      { key: 'std', provider: 'siwc' },
      { key: 'native', provider: '302.ai', ai302_effort: 'high', fable_cache: '5m' },
    ],
    chatroomModel: 'std', chatroomConnorModel: 'std',
    chatroomDefaultModel: 'std', chatroomDefaultConnorModel: 'std',
    chatroomReplyOrder: 'manual',
    crAiName: '岚', crConnorName: 'Lumi', crTtsEnabled: false, crTtsAionVoice: '', crTtsConnorVoice: '',
    aiChatBtn: nodes.aiChatBtn, replyAionBtn: nodes.replyAionBtn, replyConnorBtn: nodes.replyConnorBtn,
    roomTitleEl: { textContent: '新权威群' },
    localStorage: { getItem: () => null },
    document: { body: { dataset: {} }, getElementById: id => nodes[id] || null },
    applyChatroomNames() {}, crApplyAmbientVoiceConfig() {}, crCurrentSettingsConfig: () => ({ reply_order: 'manual' }),
    renderModelOptions: () => '', renderRoomList() {}, crRememberResidentNames() {},
    crApplyIntimacyState() {}, crIntimacyEnabled: () => false, crSyncIntimacy() {},
    crLoadSettingsSnapshot: id => snapshots.get(id) || null,
    crSaveSettingsSnapshot: (room, config) => { snapshots.set(room.id, { room: { ...room }, config: { ...config } }); },
    crLoadTTSVoices() {}, fetchChatroomModels: async () => {}, toast() {},
    api: path => new Promise(resolve => {
      if (path === '/rooms') resolveRooms = resolve;
      else resolveSettings = resolve;
    }),
  };
  vm.createContext(ctx);
  vm.runInContext(
    block('let crRoomSyncSeq = 0;', 'function crIsAnonymousSender(')
    + block('function updateHeaderActions()', '// 当前窗口能用哪些功能')
    + block('function crRecordOnly()', 'let activeTab =')
    + block('function crIsResident', 'function crCanRateAiMsg')
    + block('function crModelEffort(', 'function closeSettings('),
    ctx,
  );

  // 1) openSettings 先读旧缓存（member_version=0, legacy_scene=true），不得覆盖内存较新的权威房间状态（member_version=1, legacy_scene=false）。
  const opening = ctx.openSettings();
  assert.equal(ctx.currentRoom.legacy_scene, false);
  assert.deepEqual(ctx.currentRoom.resident_effort_routes, ['std', 'native']);
  assert.equal(ctx.document.body.dataset.roomAccess, 'chat');
  assert.equal(nodes.fieldReplyOrder.style.display, 'none');
  assert.equal(nodes.fieldReasoningEffort.style.display, '');
  assert.equal(nodes.fieldAi302Effort.style.display, '');
  assert.equal(String(nodes.setContextLimit.value), '55');

  // 2) 在 /settings 与 /rooms 均尚未返回期间，用户把线路改成了全 native（同 member_version 或新版本）。
  const reloading = ctx.loadRooms();
  ctx.crSyncRoomMembersState('g1', {
    member_version: 2,
    legacy_scene: false,
    current_speakers: [{ id: MAN }],
    resident_effort_routes: ['native'],
  }, { syncModelSelects: true, markMutation: true });
  assert.equal(nodes.fieldReasoningEffort.style.display, 'none');
  assert.equal(nodes.fieldAi302Effort.style.display, '');

  // 3) 较早发出的 /settings 与 /rooms 携旧版本（member_version=0, legacy_scene=true）晚到，均不得回滚已提交的新状态。
  resolveSettings({
    room: {
      id: 'g1', type: 'group', title: '旧响应', member_version: 0,
      legacy_scene: true, current_speakers: [{ id: 'aion' }, { id: 'connor' }],
      resident_effort_routes: [],
    },
    config: { ai302_effort: 'max' },
  });
  await opening;
  resolveRooms([
    {
      id: 'g1', type: 'group', title: '旧列表', member_version: 0,
      legacy_scene: true, current_speakers: [{ id: 'aion' }, { id: 'connor' }],
      resident_effort_routes: [],
    },
    {
      id: 'g2', type: 'group', title: '后台房', member_version: 1,
      legacy_scene: false, current_speakers: [{ id: 'aion' }, { id: MAN }],
      resident_effort_routes: ['native'],
    },
  ]);
  await reloading;

  assert.equal(ctx.currentRoom.member_version, 2);
  assert.equal(ctx.currentRoom.legacy_scene, false);
  assert.deepEqual(ctx.currentRoom.resident_effort_routes, ['native']);
  assert.equal(ctx.rooms.find(r => r.id === 'g1').legacy_scene, false);
  assert.deepEqual(ctx.rooms.find(r => r.id === 'g1').resident_effort_routes, ['native']);
  assert.equal(nodes.fieldReasoningEffort.style.display, 'none');
  assert.equal(nodes.fieldAi302Effort.style.display, '');
  assert.equal(nodes.setAi302Effort.value, 'max');

  // 4) 非当前窗口 g2 在列表刷新后也同步更新了本地设置缓存，且后续旧版本更新不会将其倒灌回 legacy_scene=true。
  assert.equal(snapshots.get('g2').room.legacy_scene, false);
  assert.deepEqual(snapshots.get('g2').room.resident_effort_routes, ['native']);
  assert.equal(ctx.crSyncRoomMembersState('g2', { member_version: 0, legacy_scene: true, resident_effort_routes: [] }, { fullRoom: true }), false);
  assert.equal(snapshots.get('g2').room.legacy_scene, false);
});

test('expanding an active legacy group immediately stops ambient voice capture and blocks transcribe/evaluate/claim', async () => {
  let trackStopped = 0;
  let audioClosed = 0;
  const fetchCalls = [];
  const legacyGroup = {
    id: 'g-amb', type: 'group', title: '客厅群', member_version: 0,
    legacy_scene: true, current_speakers: [{ id: 'aion' }, { id: 'connor' }],
    resident_effort_routes: [],
  };
  const ctx = {
    API: '/api/chatroom',
    currentRoom: { ...legacyGroup },
    rooms: [{ ...legacyGroup }],
    crPeerDmSelected: false,
    _crVoiceRecording: false,
    _crVoiceFinishing: false,
    _ttsEngine: { playing: false },
    crAmbientClientId: 'client-1',
    crAmbientVoiceEnabled: true,
    crAmbientLocalArmed: true,
    crAmbientOwned: true,
    crAmbientOwner: { active: true, client_id: 'client-1', room_id: 'g-amb' },
    crAmbientClaimInFlight: false,
    crAmbientHeartbeatTimer: null,
    crAmbientWakeWord: '现在立刻唤醒',
    crAmbientStopWord: '结束立刻唤醒',
    crAmbientMinChars: 500,
    crAmbientIntervalSec: 120,
    crAmbientCooldownSec: 180,
    crAmbientStream: { getTracks: () => [{ stop() { trackStopped += 1; } }] },
    crAmbientAudioCtx: { close: async () => { audioClosed += 1; } },
    crAmbientAnalyser: {},
    crAmbientUseNative: false,
    crAmbientNativeChunks: [],
    crAmbientNativeRecording: false,
    crAmbientNativeSegmentChunks: [],
    crAmbientVadTimer: null,
    crAmbientMediaRecorder: null,
    crAmbientChunks: [],
    crAmbientRecording: false,
    crAmbientSegmentStartedAt: 0,
    crAmbientSilenceStartedAt: 0,
    crAmbientSpeechFrames: 0,
    crAmbientNoiseFloor: 0.008,
    crAmbientTranscriptBuffer: ['扩员前听到的半句话'],
    crAmbientBufferExpanded: false,
    crAmbientLastCheckAt: 0,
    crAmbientWakePendingUntil: 0,
    crAmbientEvaluating: false,
    crAmbientDiscardSegment: false,
    crAmbientPausedForTts: false,
    crAmbientTtsResumeTimer: null,
    crAmbientResumeRetryTimer: null,
    crSettingsDirtyAt: 0,
    chatroomModel: 'std', chatroomConnorModel: 'std',
    crTtsEnabled: false, crTtsAionVoice: '', crTtsConnorVoice: '',
    window: {},
    document: { body: { dataset: {} }, getElementById: () => null },
    localStorage: { getItem: () => '1', setItem() {} },
    crAmbientNativeBridge: () => null,
    crAmbientSourceInfo: () => ({ source: 'browser', label: '浏览器麦克风' }),
    crAmbientOwnerLabel: () => '其他设备',
    crAmbientSetLocalArmed(v) { ctx.crAmbientLocalArmed = !!v; },
    crAmbientUpdateToggleView() {},
    crAmbientSetStatus() {},
    crAmbientUpdateBufferView() {},
    crApplyRoomAccess() { ctx.document.body.dataset.roomAccess = ctx.crRoomAccess(ctx.currentRoom); },
    updateHeaderActions() {},
    toast() {},
    fetch: async (url, opts) => {
      fetchCalls.push([url, opts?.method || 'GET', opts?.body ? JSON.parse(opts.body) : null]);
      return { ok: true, json: async () => ({ ok: true, released: true, claimed: false }) };
    },
    setTimeout, clearTimeout, setInterval, clearInterval,
  };
  vm.createContext(ctx);
  vm.runInContext(
    block('let crRoomSyncSeq = 0;', 'function crIsAnonymousSender(')
    + block('function crAmbientDesired()', 'function crAmbientPauseForTts()')
    + block('function crAmbientCanRun()', 'async function crAmbientStart()')
    + block('function crAmbientStop(', 'function crAmbientLevel()')
    + block('async function crAmbientHandleBlob(', 'window.addEventListener(\'beforeunload\'')
    + block('function crIsResident', 'function crCanRateAiMsg'),
    ctx,
  );

  // 扩员前：传统群聊允许运行环境侦听。
  assert.equal(ctx.crAmbientDesired(), true);
  assert.equal(ctx.crAmbientCanRun(), true);

  // 扩员发生（如本端邀请或 WS 广播 chatroom_room_updated）：立即停止采集与释放听筒。
  ctx.crSyncRoomMembersState('g-amb', {
    member_version: 1,
    legacy_scene: false,
    current_speakers: [{ id: 'aion' }, { id: 'connor' }, { id: MAN }],
    resident_effort_routes: ['std'],
  }, { fullRoom: true });

  assert.equal(ctx.crAmbientDesired(), false);
  assert.equal(ctx.crAmbientCanRun(), false);
  await new Promise(resolve => setImmediate(resolve));

  assert.equal(trackStopped, 1);
  assert.equal(audioClosed, 1);
  assert.equal(ctx.crAmbientStream, null);
  assert.equal(ctx.crAmbientOwned, false);
  assert.deepEqual([...ctx.crAmbientTranscriptBuffer], []);
  assert.deepEqual(fetchCalls.map(c => c[0]), ['/api/chatroom/ambient-voice/release']);

  // 扩员后：采集片段、评估提交与认领心跳全部被拦下，不再发出 ASR / evaluate / claim 请求。
  fetchCalls.length = 0;
  await ctx.crAmbientHandleBlob({ size: 2048, type: 'audio/webm' }, 2.0);
  await ctx.crAmbientEvaluate('现在立刻唤醒，大家聊两句', true);
  assert.equal(await ctx.crAmbientClaim(true), false);
  assert.equal(fetchCalls.length, 0);
});

test('out-of-order markMutation, same-version WS route change, and saveSettings.commitRoomState cannot roll back newer state', async () => {
  // 确认 WS 房间与设置同步入口均通过 crSyncRoomMembersState 推进本房 mutation 序号。
  const wsRoomBranch = block("} else if (data.type === 'chatroom_room_updated' && data.data) {", '// 音乐广播');
  assert.match(wsRoomBranch, /crSyncRoomMembersState\([\s\S]*markMutation:\s*true/);
  const settingsSyncFn = block('function crApplySettingsSync(', 'const crFinalMessageIds');
  assert.match(settingsSyncFn, /crSyncRoomMembersState\([\s\S]*markMutation:\s*true/);

  const snapshots = new Map();
  const nodes = {
    settingsOverlay: { classList: { add() {}, remove() {}, toggle() {}, contains: () => true } },
    saveSettingsBtn: { disabled: false, textContent: '保存' },
    setContextLimit: { value: '66' },
    setAiRounds: { value: '2' },
    setAionModel: { innerHTML: '', value: 'std' },
    setConnorModel: { innerHTML: '', value: 'std' },
    setReasoningEffort: { value: 'high', dataset: { initial: 'medium' } },
    setCodexVerbosity: { value: 'high' },
    optAion: { textContent: '' },
    optConnor: { textContent: '' },
    setReplyOrder: { value: 'random' },
    fieldAiRounds: { style: { display: '' } },
    fieldReplyOrder: { style: { display: '' } },
    fieldAionModel: { style: { display: '' } },
    fieldAionVoice: { style: { display: '' } },
    fieldReasoningEffort: { style: { display: '' } },
    fieldAi302Effort: { style: { display: 'none' } },
    fieldFableCache: { style: { display: 'none' } },
    setFableCache: { value: '', dataset: {} },
    setAi302Effort: { value: '', dataset: {} },
    setTtsEnabled: { checked: false },
    setTtsAionVoice: { value: '' },
    setTtsConnorVoice: { value: '' },
    aiChatBtn: { style: { display: '' } },
    replyAionBtn: { style: { display: '' } },
    replyConnorBtn: { style: { display: '' } },
    gcReflectPlusMenuItem: { style: { display: '' } },
    stewardMode: { hidden: true, textContent: '', title: '', setAttribute() {} },
  };
  let resolveSettingsGet;
  let resolveRoomsGet;
  let resolveSettingsPatch;
  const initialRoom = {
    id: 'g-ws', type: 'group', title: '竞态群', member_version: 1,
    legacy_scene: false, current_speakers: [{ id: 'aion' }, { id: MAN }],
    resident_effort_routes: ['std'], context_limit: 30,
  };
  const ctx = {
    currentRoom: { ...initialRoom },
    rooms: [{ ...initialRoom }],
    crSettingsDirtyAt: 0,
    crSettingsLoadingRoomId: null,
    chatroomModels: [
      { key: 'std', provider: 'siwc' },
      { key: 'native', provider: '302.ai', ai302_effort: 'high', fable_cache: '5m' },
    ],
    chatroomModel: 'std', chatroomConnorModel: 'std',
    chatroomDefaultModel: 'std', chatroomDefaultConnorModel: 'std',
    chatroomReplyOrder: 'random',
    crAiName: '岚', crConnorName: 'Lumi', crTtsEnabled: false, crTtsAionVoice: '', crTtsConnorVoice: '',
    aiChatBtn: nodes.aiChatBtn, replyAionBtn: nodes.replyAionBtn, replyConnorBtn: nodes.replyConnorBtn,
    roomTitleEl: { textContent: '竞态群' },
    localStorage: { getItem: () => null },
    document: { body: { dataset: {} }, getElementById: id => nodes[id] || null },
    window: {
      GroupChatUpgrade: {
        syncRoomBanner() {},
        renderGroupSettings() {},
        readGroupSettingsInputs: () => ({ speak_mode: 'free', length_preset: 'unlimited', scene_context: '' }),
      },
    },
    applyChatroomNames() {}, crApplyAmbientVoiceConfig() {}, crCurrentSettingsConfig: () => ({}),
    crAmbientReadInputs: () => ({}), crSendTTSState() {}, crAmbientSyncRunning: async () => {},
    renderModelOptions: () => '', renderRoomList() {}, crRememberResidentNames() {},
    crApplyIntimacyState() {}, crIntimacyEnabled: () => false, crSyncIntimacy() {},
    crLoadSettingsSnapshot: id => snapshots.get(id) || null,
    crSaveSettingsSnapshot: (room, config) => { snapshots.set(room.id, { room: { ...room }, config: { ...config } }); },
    crLoadTTSVoices() {}, fetchChatroomModels: async () => {}, closeSettings() {}, toast() {},
    fetch: async () => ({ ok: true }),
    api: (path, opts) => new Promise(resolve => {
      if (opts?.method === 'PATCH') resolveSettingsPatch = resolve;
      else if (path === '/rooms') resolveRoomsGet = resolve;
      else resolveSettingsGet = resolve;
    }),
  };
  vm.createContext(ctx);
  vm.runInContext(
    block('let crRoomSyncSeq = 0;', 'function crIsAnonymousSender(')
    + block('function updateHeaderActions()', '// 当前窗口能用哪些功能')
    + block('function crRecordOnly()', 'let activeTab =')
    + block('function crIsResident', 'function crCanRateAiMsg')
    + block('function crModelEffort(', 'function closeSettings(')
    + block('async function saveSettings()', 'async function triggerDigest()'),
    ctx,
  );
  // 包装真实 WS chatroom_room_updated 分支便于直接演练远端 WS 到达。
  vm.runInContext(`
    function dispatchWsRoomUpdated(payload) {
      const data = { type: 'chatroom_room_updated', data: payload };
      if (false) {
      ${wsRoomBranch}
    }
  `, ctx);

  // 1) markMutation 也必须拒绝较低 member_version 的乱序响应。
  ctx.crSyncRoomMembersState('g-ws', {
    member_version: 2, legacy_scene: true, current_speakers: [{ id: 'aion' }, { id: 'connor' }],
    resident_effort_routes: [],
  }, { syncModelSelects: true, markMutation: true });
  const seqAtV2 = ctx.crGetRoomMutationSeq('g-ws');
  const rolledBack = ctx.crSyncRoomMembersState('g-ws', {
    member_version: 1, legacy_scene: false, current_speakers: [{ id: MAN }],
    resident_effort_routes: ['native'],
  }, { syncModelSelects: true, markMutation: true });
  assert.equal(rolledBack, false);
  assert.equal(ctx.currentRoom.member_version, 2);
  assert.equal(ctx.currentRoom.legacy_scene, true);
  assert.deepEqual(ctx.currentRoom.resident_effort_routes, []);
  assert.equal(ctx.crGetRoomMutationSeq('g-ws'), seqAtV2);

  // 2) 同 member_version 下：先发出 GET /settings 与 GET /rooms，随后远端 WS 切线为 ['native']，旧 GET 晚到不得回滚。
  ctx.crSyncRoomMembersState('g-ws', {
    member_version: 3, legacy_scene: false, current_speakers: [{ id: 'aion' }, { id: MAN }],
    resident_effort_routes: ['std'],
  }, { fullRoom: true, markMutation: true });
  const opening = ctx.openSettings();
  const reloading = ctx.loadRooms();
  const seqBeforeWs = ctx.crGetRoomMutationSeq('g-ws');
  ctx.dispatchWsRoomUpdated({
    id: 'g-ws', member_version: 3, legacy_scene: false,
    current_speakers: [{ id: 'aion' }, { id: MAN }],
    resident_effort_routes: ['native'],
  });
  assert.ok(ctx.crGetRoomMutationSeq('g-ws') > seqBeforeWs);
  assert.equal(nodes.fieldReasoningEffort.style.display, 'none');
  assert.equal(nodes.fieldAi302Effort.style.display, '');

  resolveSettingsGet({
    room: {
      id: 'g-ws', type: 'group', member_version: 3, legacy_scene: false,
      current_speakers: [{ id: 'aion' }, { id: MAN }],
      resident_effort_routes: ['std'],
    },
    config: {},
  });
  await opening;
  resolveRoomsGet([{
    id: 'g-ws', type: 'group', title: '竞态群', member_version: 3, legacy_scene: false,
    current_speakers: [{ id: 'aion' }, { id: MAN }],
    resident_effort_routes: ['std'],
  }]);
  await reloading;
  assert.deepEqual(ctx.currentRoom.resident_effort_routes, ['native']);
  assert.deepEqual(ctx.rooms[0].resident_effort_routes, ['native']);
  assert.equal(nodes.fieldReasoningEffort.style.display, 'none');
  assert.equal(nodes.fieldAi302Effort.style.display, '');

  // 3) saveSettings 进行期间收到同版本远端 WS 切线与高版本扩员，commitRoomState 走统一同步入口，不回滚权限与线路，仅保留非成员保存项。
  nodes.setContextLimit.value = '66';
  nodes.setAiRounds.value = '2';
  nodes.fieldReasoningEffort.style.display = '';
  nodes.setReasoningEffort.value = 'high';
  nodes.setReasoningEffort.dataset.initial = 'medium';
  const saving = ctx.saveSettings();
  ctx.dispatchWsRoomUpdated({
    id: 'g-ws', member_version: 4, legacy_scene: false,
    current_speakers: [{ id: MAN }],
    resident_effort_routes: ['std', 'native'],
  });
  resolveSettingsPatch({
    ok: true,
    room: {
      id: 'g-ws', type: 'group', title: '竞态群', member_version: 3, legacy_scene: true,
      current_speakers: [{ id: 'aion' }, { id: 'connor' }],
      resident_effort_routes: [], context_limit: 66, ai_chat_rounds: 2,
    },
    config: {},
  });
  await saving;
  assert.equal(ctx.currentRoom.member_version, 4);
  assert.equal(ctx.currentRoom.legacy_scene, false);
  assert.deepEqual(ctx.currentRoom.resident_effort_routes, ['std', 'native']);
  assert.equal(ctx.currentRoom.context_limit, 66);
  assert.equal(ctx.currentRoom.ai_chat_rounds, 2);
  assert.equal(ctx.currentRoom.reasoning_effort, 'high');
  assert.equal(ctx.document.body.dataset.roomAccess, 'chat');
  assert.deepEqual(snapshots.get('g-ws').room.resident_effort_routes, ['std', 'native']);
  assert.equal(snapshots.get('g-ws').room.context_limit, 66);

  // 4) 同 member_version（4）下 saveSettings 进行期间远端 WS 切线为 ['native']，旧 PATCH 返回 ['std', 'native'] 不得回滚。
  nodes.setContextLimit.value = '72';
  const savingSameVer = ctx.saveSettings();
  ctx.dispatchWsRoomUpdated({
    id: 'g-ws', member_version: 4, legacy_scene: false,
    current_speakers: [{ id: MAN }],
    resident_effort_routes: ['native'],
  });
  resolveSettingsPatch({
    ok: true,
    room: {
      id: 'g-ws', type: 'group', title: '竞态群', member_version: 4, legacy_scene: false,
      current_speakers: [{ id: MAN }],
      resident_effort_routes: ['std', 'native'], context_limit: 72, ai_chat_rounds: 2,
    },
    config: {},
  });
  await savingSameVer;
  assert.deepEqual(ctx.currentRoom.resident_effort_routes, ['native']);
  assert.equal(ctx.currentRoom.context_limit, 72);
  assert.deepEqual(snapshots.get('g-ws').room.resident_effort_routes, ['native']);
});

test('reading companion skips resident direct and expanded rooms when selecting Lumi/group targets', async () => {
  const rcSource = fs.readFileSync(path.join(ROOT, 'static', 'reading-companion.js'), 'utf8');
  const start = rcSource.indexOf('    // 获取 chatroom rooms');
  const end = rcSource.indexOf('    if (askTarget === \'connor\'', start);
  assert.ok(start > 0 && end > start);
  const ctx = {
    replyConnorRoomId: null,
    replyGroupRoomId: null,
    api: async () => [
      { id: 'man', type: 'connor_1v1', members: [{ id: 'user' }, { id: MAN }] },
      { id: 'exp', type: 'group', members: [{ id: 'user' }, { id: 'aion' }, { id: 'connor' }, { id: MAN }] },
      { id: 'lumi', type: 'connor_1v1', members: [{ id: 'user' }, { id: 'connor' }] },
      { id: 'grp', type: 'group', members: [{ id: 'user' }, { id: 'aion' }, { id: 'connor' }] },
    ],
  };
  vm.createContext(ctx);
  await vm.runInContext(`(async () => { ${rcSource.slice(start, end)} })()`, ctx);
  assert.equal(ctx.replyConnorRoomId, 'lumi');
  assert.equal(ctx.replyGroupRoomId, 'grp');
});

test('steward life memory shortcut lives in sidebar shortcuts and toggles with steward access', () => {
  const html = fs.readFileSync(path.join(ROOT, 'static', 'chatroom.html'), 'utf8');
  const css = fs.readFileSync(path.join(ROOT, 'static', 'chatroom.css'), 'utf8');
  assert.doesNotMatch(html, /id="fieldStewardLife"/);
  assert.match(html, /id="chatroomShortcutsBody"[\s\S]*?<button[^>]*id="crStewardLifeShortcut"[^>]*hidden[^>]*onclick="crOpenStewardLife\(\)"[^>]*>[\s\S]*?<span>生活记忆<\/span><\/button>/);
  assert.match(css, /\.sidebar-shortcut-grid > button\[hidden\]\s*\{\s*display:\s*none;\s*\}/);

  const nodes = {
    stewardMode: { hidden: true, textContent: '', title: '', setAttribute() {} },
    crStewardLifeShortcut: { hidden: true },
    fieldResidentDigest: { hidden: true },
    residentDigestBtn: { disabled: false, textContent: '' },
  };
  const ctx = {
    currentRoom: { ...DIRECT, steward: true },
    crPendingResidentDigests: new Set(),
    crRoomAccess: room => (room?.steward ? 'chat' : 'full'),
    localStorage: { getItem: () => 'ask' },
    document: { body: { dataset: {} }, getElementById: id => nodes[id] || null },
  };
  vm.createContext(ctx);
  vm.runInContext(block('function crRecordOnly', 'let activeTab ='), ctx);
  ctx.crApplyRoomAccess(ctx.currentRoom);
  assert.equal(nodes.crStewardLifeShortcut.hidden, false);
  ctx.crApplyRoomAccess({ id: 'd', type: 'connor_1v1' });
  assert.equal(nodes.crStewardLifeShortcut.hidden, true);
});
