'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC = path.join(__dirname, 'static');
const UPGRADE_JS = fs.readFileSync(path.join(STATIC, 'group-chat-upgrade.js'), 'utf8');
const CHATROOM_HTML = fs.readFileSync(path.join(STATIC, 'chatroom.html'), 'utf8');
const CHATROOM_JS = fs.readFileSync(path.join(STATIC, 'chatroom.js'), 'utf8');

function makeElement(id = '') {
  const classes = new Set();
  return {
    id,
    hidden: false,
    value: '',
    textContent: '',
    innerHTML: '',
    disabled: false,
    style: {},
    classList: {
      add: c => classes.add(c),
      remove: c => classes.delete(c),
      toggle: (c, force) => (force === undefined ? (classes.has(c) ? classes.delete(c) : classes.add(c)) : (force ? classes.add(c) : classes.delete(c))),
      contains: c => classes.has(c),
    },
    querySelectorAll: () => [],
    closest: () => null,
  };
}

function loadUpgrade(elements = {}) {
  const byId = new Map(Object.entries(elements));
  const sandbox = {
    window: null,
    document: {
      getElementById: id => byId.get(id) || null,
      addEventListener: () => {},
      querySelectorAll: () => [],
    },
    fetch: async () => ({ ok: true, json: async () => ({}) }),
    api: async () => ({}),
    toast: () => {},
    encodeURIComponent,
  };
  sandbox.window = sandbox;
  vm.runInNewContext(UPGRADE_JS, sandbox, { filename: 'group-chat-upgrade.js' });
  return sandbox;
}

test('group-chat-upgrade.js generates neutral SVG avatar and syncs anonymous banner', () => {
  const banner = makeElement('gcAnonymousBanner');
  banner.hidden = true;
  const info = makeElement('gcAnonymousBannerInfo');
  const ctx = loadUpgrade({ gcAnonymousBanner: banner, gcAnonymousBannerInfo: info });

  const url = ctx.GroupChatUpgrade.anonymousAvatarDataUrl('匿名B');
  assert.ok(url.startsWith('data:image/svg+xml;charset=utf-8,'));
  assert.ok(decodeURIComponent(url).includes('>B<'));

  ctx.GroupChatUpgrade.syncRoomBanner({
    id: 'r1',
    type: 'group',
    group_options: {
      anonymous: { active: true, self_alias: '匿名C', participant_aliases: ['匿名A', '匿名B', '匿名C'] },
    },
  });
  assert.equal(banner.hidden, false);
  assert.ok(info.innerHTML.includes('匿名C'));
  assert.ok(info.innerHTML.includes('3'));

  ctx.GroupChatUpgrade.syncRoomBanner({ id: 'r1', type: 'group', group_options: { anonymous: null } });
  assert.equal(banner.hidden, true);
});

test('renderGroupSettings populates speak_mode, length_preset, scene_context and anonymous state', () => {
  const els = {
    gcGroupSettingsBlock: makeElement('gcGroupSettingsBlock'),
    setGroupSpeakMode: makeElement('setGroupSpeakMode'),
    setGroupLengthPreset: makeElement('setGroupLengthPreset'),
    setGroupSceneContext: makeElement('setGroupSceneContext'),
    gcAnonStatusText: makeElement('gcAnonStatusText'),
    gcAnonToggleBtn: makeElement('gcAnonToggleBtn'),
    gcAnonymousBanner: makeElement('gcAnonymousBanner'),
    gcAnonymousBannerInfo: makeElement('gcAnonymousBannerInfo'),
    gcMembersList: makeElement('gcMembersList'),
    gcAddMemberSelect: makeElement('gcAddMemberSelect'),
    gcAddMemberBtn: makeElement('gcAddMemberBtn'),
  };
  const ctx = loadUpgrade(els);

  ctx.GroupChatUpgrade.renderGroupSettings({
    id: 'g1',
    type: 'group',
    group_options: {
      speak_mode: 'independent',
      length_preset: 'chat',
      scene_context: '今晚聊聊威尼斯悬疑故事',
      anonymous: { active: true, self_alias: '匿名A', participant_aliases: ['匿名A', '匿名B'] },
    },
  });
  assert.equal(els.gcGroupSettingsBlock.hidden, false);
  assert.equal(els.setGroupSpeakMode.value, 'independent');
  assert.equal(els.setGroupLengthPreset.value, 'chat');
  assert.equal(els.setGroupSceneContext.value, '今晚聊聊威尼斯悬疑故事');
  assert.equal(els.gcAnonToggleBtn.textContent, '揭晓身份');
  assert.deepEqual({ ...ctx.GroupChatUpgrade.readGroupSettingsInputs() }, {
    speak_mode: 'independent',
    length_preset: 'chat',
    scene_context: '今晚聊聊威尼斯悬疑故事',
  });

  // 单聊窗口隐藏群聊专属设置块
  ctx.GroupChatUpgrade.renderGroupSettings({ id: 'd1', type: 'connor_1v1' });
  assert.equal(els.gcGroupSettingsBlock.hidden, true);
});

test('settings actions read the live room through chatroom.js getters (currentRoom is not on window)', async () => {
  // 复审回归：chatroom.js 的 currentRoom / chatroomModels 是脚本级 let，旧代码读 window.currentRoom 恒为空，
  // 开启匿名、揭晓、邀请/移出成员、改线路、整理记忆在真实页面上点了都没反应。
  assert.match(CHATROOM_JS, /function crGetCurrentRoom\(\) \{ return currentRoom; \}/);
  assert.match(CHATROOM_JS, /function crGetChatroomModels\(\) \{ return chatroomModels; \}/);
  assert.match(CHATROOM_JS, /^let currentRoom = null;/m);
  const room = { id: 'g7', type: 'group', group_options: { anonymous: null } };
  const els = {
    gcAnonymousBanner: makeElement('gcAnonymousBanner'),
    gcAnonymousBannerInfo: makeElement('gcAnonymousBannerInfo'),
    gcMembersList: makeElement('gcMembersList'),
  };
  const ctx = loadUpgrade(els);
  const requests = [];
  ctx.fetch = async (url, opts) => {
    requests.push([opts?.method || 'GET', url]);
    return { ok: true, json: async () => ({ group_options: { anonymous: { active: true, self_alias: '匿名B', participant_aliases: [] } }, anonymous: { self_alias: '匿名B' }, members: [], available: [] }) };
  };
  ctx.crGetCurrentRoom = () => room;
  ctx.crGetChatroomModels = () => [{ key: 'route-x' }];
  await ctx.GroupChatUpgrade.toggleAnonymous();
  assert.deepEqual(requests[0], ['POST', '/api/chatroom/rooms/g7/anonymous/start']);
  assert.equal(room.group_options.anonymous.active, true);
  assert.equal(els.gcAnonymousBanner.hidden, false);
  ctx.GroupChatUpgrade.refreshRoomMembers('g7');
  await new Promise(resolve => setImmediate(resolve));
  ctx.api = async () => ({ members: [{ id: 'm1', name: '小满', model: '' }], available: [] });
  await ctx.GroupChatUpgrade.refreshRoomMembers('g7');
  assert.ok(els.gcMembersList.innerHTML.includes('route-x'), '房内线路下拉应列出模型');
});

function extractFunction(source, name) {
  const start = source.indexOf(`function ${name}(`);
  assert.ok(start >= 0, `chatroom.js missing function ${name}`);
  let depth = 0;
  for (let i = source.indexOf('{', start); i < source.length; i++) {
    if (source[i] === '{') depth++;
    else if (source[i] === '}' && --depth === 0) return source.slice(start, i + 1);
  }
  throw new Error(`unterminated function ${name}`);
}

test('anonymous resident_* stream events are rendered instead of being dropped', () => {
  // 复审回归：匿名期间服务端把流事件统一为 resident_*、sender 为 anon:代号；旧判断只认 UUID，整段流被丢掉，
  // 页面只能靠带真实署名的实时帧补出消息。
  const calls = [];
  const sandbox = {
    crSseMessageIds: {},
    crFinalMessageIds: new Set(),
    pendingStreamSender: null,
    pendingStreamId: null,
    streamingBubble: null,
    crName: s => (String(s).startsWith('anon:') ? String(s).slice(5) : s),
    crRememberTTSMsgSender: () => {},
    crStripScheduleCommands: s => s,
    appendTyping: name => calls.push(['typing', name]),
    updateTypingStatus: () => {},
    startStreamingBubble: (sender, id) => { calls.push(['stream', sender, id]); sandbox.streamingBubble = {}; },
    feedStreamingChunk: text => calls.push(['chunk', text]),
    endStreamingBubble: msg => calls.push(['end', msg?.sender]),
    discardStreamingBubble: () => calls.push(['discard']),
    appendMessage: () => {},
    document: { getElementById: () => null, querySelector: () => null },
  };
  const code = [
    extractFunction(CHATROOM_JS, 'crIsAnonymousSender'),
    extractFunction(CHATROOM_JS, 'crIsResident'),
    extractFunction(CHATROOM_JS, 'handleSSE'),
  ].join('\n');
  vm.runInNewContext(`${code}\nthis.handleSSE = handleSSE;`, sandbox);
  sandbox.handleSSE({ type: 'resident_start', id: 'm1', sender: 'anon:匿名B' });
  sandbox.handleSSE({ type: 'resident_chunk', content: '你好', sender: 'anon:匿名B' });
  sandbox.handleSSE({ type: 'resident_done', sender: 'anon:匿名B', message: { id: 'm1', sender: 'anon:匿名B', content: '你好' } });
  assert.deepEqual(calls, [
    ['typing', '匿名B'],
    ['stream', 'anon:匿名B', 'm1'],
    ['chunk', '你好'],
    ['end', 'anon:匿名B'],
  ]);
  // 认不出的 resident_ 事件仍然忽略
  calls.length = 0;
  sandbox.handleSSE({ type: 'resident_start', id: 'm2', sender: 'aion' });
  assert.deepEqual(calls, []);
});

test('chatroom.html and chatroom.js wire free grouping, anonymous, independent SSE and reflect UI without native dialogs', () => {
  for (const needle of [
    'id="gcAnonymousBanner"',
    'id="gcGroupSettingsBlock"',
    'id="setGroupSpeakMode"',
    'id="setGroupLengthPreset"',
    'id="setGroupSceneContext"',
    'id="gcCreateGroupOverlay"',
    'id="gcReflectOverlay"',
    'group-chat-upgrade.js',
    'group-chat-upgrade.css',
  ]) {
    assert.ok(CHATROOM_HTML.includes(needle), `chatroom.html missing ${needle}`);
  }
  for (const needle of [
    'crIsAnonymousSender',
    "case 'independent_start':",
    "case 'independent_progress':",
    "case 'independent_reveal':",
    "case 'resident_skipped':",
    'chatroom_anonymous_revealed',
  ]) {
    assert.ok(CHATROOM_JS.includes(needle), `chatroom.js missing ${needle}`);
  }
  assert.doesNotMatch(UPGRADE_JS, /\b(?:alert|confirm|prompt)\s*\(/, 'group-chat-upgrade.js must not use native dialogs');
});

test('member add, remove and route switch forward updated effort routes and legacy_scene to chatroom.js sync', async () => {
  const room = { id: 'g9', type: 'group', legacy_scene: false };
  const addSelect = makeElement('gcAddMemberSelect');
  addSelect.value = 'm2';
  const els = {
    gcMembersList: makeElement('gcMembersList'),
    gcAddMemberSelect: addSelect,
    gcAddMemberBtn: makeElement('gcAddMemberBtn'),
    gcAnonymousBanner: makeElement('gcAnonymousBanner'),
    gcAnonymousBannerInfo: makeElement('gcAnonymousBannerInfo'),
  };
  const ctx = loadUpgrade(els);
  const synced = [];
  ctx.crGetCurrentRoom = () => room;
  ctx.crGetChatroomModels = () => [{ key: 'std' }, { key: 'native' }];
  ctx.crSyncRoomMembersState = (roomId, data, opts) => synced.push({ roomId, data, opts });
  ctx.loadRooms = async () => {};
  ctx.aionConfirm = async () => true;

  const responses = [
    { ok: true, members: [{ id: 'aion', name: '岚', model: 'std' }, { id: 'm2', name: '小满', model: 'native' }], available: [], legacy_scene: false, resident_effort_routes: ['std', 'native'] },
    { ok: true, members: [{ id: 'aion', name: '岚', model: 'native' }, { id: 'm2', name: '小满', model: 'native' }], available: [], legacy_scene: false, resident_effort_routes: ['native'] },
    { ok: true, members: [{ id: 'aion', name: '岚', model: 'native' }], available: [], legacy_scene: true, resident_effort_routes: [] },
  ];
  ctx.fetch = async () => {
    const payload = responses.shift();
    return { ok: true, json: async () => payload };
  };

  await ctx.GroupChatUpgrade.addSelectedMember();
  await ctx.GroupChatUpgrade.updateMemberRoute('aion', 'native');
  await ctx.GroupChatUpgrade.removeMember('m2', '小满');

  assert.equal(synced.length, 3);
  assert.deepEqual(synced.map(s => s.data.resident_effort_routes), [['std', 'native'], ['native'], []]);
  assert.deepEqual(synced.map(s => s.data.legacy_scene), [false, false, true]);
  assert.ok(synced.every(s => s.roomId === 'g9' && s.opts?.syncModelSelects === true && s.opts?.markMutation === true));
});

test('stale in-flight refreshRoomMembers response is ignored after a newer member route mutation', async () => {
  const room = { id: 'g10', type: 'group', legacy_scene: false };
  const els = {
    gcMembersList: makeElement('gcMembersList'),
    gcAddMemberSelect: makeElement('gcAddMemberSelect'),
    gcAddMemberBtn: makeElement('gcAddMemberBtn'),
  };
  const ctx = loadUpgrade(els);
  let mutSeq = 0;
  const synced = [];
  let resolveSlowGet;
  ctx.crGetCurrentRoom = () => room;
  ctx.crGetChatroomModels = () => [{ key: 'std' }, { key: 'native' }];
  ctx.crGetRoomMutationSeq = () => mutSeq;
  ctx.crSyncRoomMembersState = (roomId, data, opts) => {
    if (opts?.markMutation) mutSeq += 1;
    synced.push({ roomId, data, opts });
  };
  ctx.api = () => new Promise(resolve => { resolveSlowGet = resolve; });
  ctx.fetch = async () => ({
    ok: true,
    json: async () => ({ ok: true, members: [{ id: 'm1', name: '小满', model: 'native' }], available: [], legacy_scene: false, resident_effort_routes: ['native'] }),
  });

  const slowRefresh = ctx.GroupChatUpgrade.refreshRoomMembers('g10');
  await ctx.GroupChatUpgrade.updateMemberRoute('m1', 'native');
  resolveSlowGet({ members: [{ id: 'm1', name: '小满', model: 'std' }], available: [], legacy_scene: false, resident_effort_routes: ['std'] });
  await slowRefresh;

  assert.equal(synced.length, 1);
  assert.deepEqual(synced[0].data.resident_effort_routes, ['native']);
});
