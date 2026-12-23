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
  assert.doesNotMatch(html, /crReplayTTS|双击拍拍|editChatroomAiMsg|分支聊天/);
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

test('direct partner and access follow the room member projection', () => {
  const ctx = renderer(null);
  assert.equal(ctx.crDirectPartner(DIRECT), MAN);
  assert.equal(ctx.crRoomAccess(DIRECT), 'chat');
  // 旧数据没有成员投影的单聊房按原第二槽处理；群聊没有单聊对象。
  assert.equal(ctx.crDirectPartner({ type: 'connor_1v1' }), 'connor');
  assert.equal(ctx.crRoomAccess({ type: 'connor_1v1' }), 'full');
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
    crName: id => (id === MAN ? '小满' : id),
    crRememberTTSMsgSender: (id, sender) => calls.push(['tts', id, sender]),
    appendTyping: name => calls.push(['typing', name]),
    updateTypingStatus: name => calls.push(['status', name]),
    startStreamingBubble(sender, id) { calls.push(['bubble', sender, id]); ctx.streamingBubble = {}; },
    feedStreamingChunk: text => calls.push(['chunk', text]),
    resetStreamingBubble: sender => calls.push(['reset', sender]),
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
  calls.length = 0;
  ctx.streamingBubble = null;
  ctx.handleSSE({ type: 'connor_start', id: 'c9' });
  ctx.handleSSE({ type: 'connor_failed', sender: 'connor' });
  ctx.handleSSE({ type: 'resident_failed', sender: MAN });
  assert.deepEqual(calls, [['tts', 'c9', 'connor'], ['typing', 'connor'], ['failed', 'connor'], ['failed', MAN]]);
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
  for (const section of ['settings-model-row', 'ambient-voice-settings']) {
    assert.match(html, new RegExp(`class="settings-inline-row ${section}"[^>]*data-full-access-only|class="settings-section-compact ${section}"[^>]*data-full-access-only`));
  }
});
