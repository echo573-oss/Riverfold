const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const src = fs.readFileSync(path.join(__dirname, 'static/message-notifications.js'), 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));

function fakePage({ store = new Map(), native = false, embedded = false } = {}) {
  const snapshot = { as_of: 100, latest: [] };
  const sounds = [];
  const frames = [];
  const timers = [];
  const listeners = {};
  let attempts = 0;
  let observer;
  const window = {
    navigator: { userAgent: native ? 'AionChatApp' : 'browser' },
    localStorage: { getItem: key => store.get(key) ?? null, setItem: (key, value) => store.set(key, value) },
    fetch: async () => { attempts++; return { ok: true, json: async () => snapshot }; },
    setTimeout: work => timers.push(work),
    setInterval() {},
    addEventListener(event, callback) { listeners[event] = callback; },
    requestAnimationFrame: work => frames.push(work),
    document: { hidden: false, addEventListener() {} },
    MutationObserver: class { constructor(callback) { observer = callback; } observe() {} },
    Audio: class { constructor(url) { this.url = url; } pause() {} async play() { sounds.push(this.url); } },
  };
  window.parent = embedded ? {} : window;
  if (embedded) window.frameElement = { dataset: { aionSubPageVisible: '1' } };
  vm.runInNewContext(src, { window });
  return { window, api: window.AionMessageNotifications, snapshot, store, sounds, listeners,
    get attempts() { return attempts; }, draw: () => frames.splice(0).forEach(f => f()),
    observe: () => observer(), runTimers: () => timers.splice(0).forEach(f => f()) };
}

const cursor = (kind, scope_id, id, created_at) => ({ kind, scope_id, id, created_at });
const chat = (id, created_at, role = 'assistant') => ({ id, created_at, role, conv_id: 'direct' });
const event = message => ({ type: 'msg_created', data: message });

test('首页以旧历史为基线，断线回来能补红点而不补响', async () => {
  const page = fakePage();
  let shown;
  page.snapshot.latest = [cursor('chat', 'direct', 'history', 99)];
  page.api.watchHome(badges => { shown = [badges.chat, badges.chatroom]; });
  await flush();
  assert.deepEqual(shown, [false, false]);
  page.snapshot.latest = [cursor('chat', 'direct', 'missed', 101), cursor('chatroom', 'group', 'room1', 102)];
  await page.api.refresh();
  assert.deepEqual(shown, [true, true]);
  assert.deepEqual(page.sounds, []);
  const reopened = fakePage({ store: page.store });
  reopened.snapshot.as_of = 500;
  reopened.snapshot.latest = page.snapshot.latest;
  reopened.api.watchHome(badges => { shown = [badges.chat, badges.chatroom]; });
  await flush();
  assert.deepEqual(shown, [true, true]);
});

test('第一轮刷新的竞态不能把刚收到的消息当成旧历史', async () => {
  const page = fakePage();
  let unread;
  page.snapshot.as_of = 105;
  page.snapshot.latest = [cursor('chat', 'direct', 'arrived', 104)];
  page.api.watchHome(badges => { unread = badges.chat; });
  page.api.onLiveEvent(event(chat('arrived', 104)));
  await flush();
  assert.equal(unread, true);
  assert.equal(page.sounds.length, 1);
});

test('只清掉当前可见会话已渲染到的消息，其他会话和另一个图标保留', async () => {
  const page = fakePage();
  let shown;
  page.api.watchHome(badges => { shown = [badges.chat, badges.chatroom]; });
  await flush();
  page.snapshot.latest = [cursor('chat', 'direct', 'm2', 103), cursor('chat', 'other', 'm3', 104), cursor('chatroom', 'room', 'r1', 105)];
  await page.api.refresh();
  let id = 'direct';
  let rendered = ['m1'];
  let messages = [chat('m1', 102), chat('m2', 103)];
  const container = { scrollHeight: 800, scrollTop: 400, clientHeight: 400, addEventListener() {},
    querySelectorAll: () => rendered.map(msgId => ({ dataset: { msgId } })) };
  page.api.watchConversation('chat', container, () => ({ id, messages }));
  page.draw();
  assert.deepEqual(shown, [true, true]);
  assert.equal(page.store.get('aion_incoming_v1:read:chat:direct'), '[102,"m1"]');
  rendered = ['m1', 'm2'];
  container.scrollTop = 150;
  page.observe(); page.draw();
  assert.equal(page.store.get('aion_incoming_v1:read:chat:direct'), '[102,"m1"]');
  container.scrollTop = 400;
  page.observe(); page.draw();
  assert.deepEqual(shown, [true, true]);
  assert.equal(page.store.get('aion_incoming_v1:read:chat:direct'), '[103,"m2"]');
  id = 'other';
  messages = [chat('m3', 104)];
  rendered = ['m3'];
  page.window.document.hidden = true;
  page.observe(); page.draw();
  assert.deepEqual(shown, [true, true]);
  page.window.document.hidden = false;
  page.listeners.focus(); page.draw();
  assert.deepEqual(shown, [false, true]);
  page.store.set('aion_incoming_v1:read:chatroom:room', '[105,"r1"]');
  page.listeners.storage({ key: 'aion_incoming_v1:read:chatroom:room' });
  assert.deepEqual(shown, [false, false]);
});

test('实时铃声不响应自己的消息、系统消息、重播或重复广播，并支持选择和静音', async () => {
  const page = fakePage();
  const valid = event(chat('received', 105));
  page.api.onLiveEvent(event(chat('sent', 104, 'user')));
  page.api.onLiveEvent(event(chat('system', 105, 'system')));
  page.api.onLiveEvent({ ...valid, sync_event: true });
  assert.deepEqual(page.sounds, []);
  page.api.onLiveEvent(valid);
  page.api.onLiveEvent(valid);
  await flush();
  page.api.onLiveEvent(valid);
  await flush();
  assert.deepEqual(page.sounds, ['/public/message-vial-shatter.wav']);
  const roomEvent = { type: 'chatroom_msg_created', data: { room_id: 'room', sender: 'connor', id: 'reply', created_at: 106 } };
  page.api.onLiveEvent(roomEvent);
  await flush();
  assert.deepEqual(page.sounds, ['/public/message-vial-shatter.wav', '/public/message-ceramic-tink.wav']);
  page.api.setSound('chat', 'off');
  page.api.setSound('chatroom', 'standard');
  page.api.onLiveEvent(event(chat('mute', 107)));
  page.api.onLiveEvent({ ...roomEvent, data: { ...roomEvent.data, id: 'another', created_at: 108 } });
  await flush();
  assert.deepEqual(page.sounds.slice(2), ['/public/收到消息.mp3']);
  const reopened = fakePage({ store: page.store });
  assert.equal(reopened.api.getSound('chat'), 'off');
  assert.equal(reopened.api.getSound('chatroom'), 'standard');
  for (const options of [{ native: true }, { embedded: true }]) {
    const other = fakePage(options);
    other.api.onLiveEvent(roomEvent);
    assert.deepEqual(other.sounds, []);
  }
});

test('全局静音保留，恢复一种铃声不取消另一种的静音', async () => {
  const store = new Map([['aion_incoming_v1:sound', '"off"']]);
  const page = fakePage({ store });
  assert.equal(page.api.getSound('chat'), 'off');
  assert.equal(page.api.getSound('chatroom'), 'off');
  page.api.setSound('chat', 'glass');
  page.api.setSound('chatroom', 'invalid');
  page.api.onLiveEvent(event(chat('private-only', 105)));
  page.api.onLiveEvent({ type: 'chatroom_msg_created', data: { room_id: 'room', sender: 'aion', id: 'muted', created_at: 106 } });
  await flush();
  assert.deepEqual(page.sounds, ['/public/message-vial-shatter.wav']);
});

test('Lumi 私聊沿用旧已读位置，红点和群聊分开，原群聊静音可以只为 Lumi 解除', async () => {
  const store = new Map([
    ['aion_incoming_v1:read:chatroom:dm', '[105,"old"]'],
    ['aion_incoming_v1:sound:chatroom', '"off"'],
  ]);
  const page = fakePage({ store });
  let shown;
  page.snapshot.latest = [cursor('lumi', 'dm', 'old', 105)];
  page.api.watchHome(badges => { shown = [badges.lumi, badges.chatroom]; });
  await flush();
  assert.deepEqual(shown, [false, false]);
  page.snapshot.latest = [cursor('lumi', 'dm', 'new', 106)];
  await page.api.refresh();
  assert.deepEqual(shown, [true, false]);
  assert.equal(page.api.getSound('lumi'), 'off');
  page.api.setSound('lumi', 'bell');
  const event = (id, room_type) => ({ type: 'chatroom_msg_created', data: { id, room_type, room_id: id, sender: 'connor', created_at: 106 } });
  page.api.onLiveEvent(event('lumi', 'connor_1v1'));
  page.api.onLiveEvent(event('group', 'group'));
  await flush();
  assert.deepEqual(page.sounds, ['/public/ringbell1.mp3']);
});

test('管家回执静默，到期卡仅在其他窗口提示一次，顶层 /chat 通过 iframe 判断可见，安卓交给原生通知', async () => {
  const due = id => ({type: 'chatroom_msg_created', data: {sender: 'system', id, room_id: 'cr_7', created_at: 110}});
  const page = fakePage();
  page.window.crGetCurrentRoom = () => ({id: 'cr_7'});
  page.api.onLiveEvent(due('cm_due_1'));
  page.window.crGetCurrentRoom = () => ({id: 'other'});
  page.api.onLiveEvent(due('cm_receipt_2'));
  page.api.onLiveEvent(due('cm_99_sys'));
  await flush();
  assert.deepEqual(page.sounds, []);
  page.api.onLiveEvent(due('cm_due_3'));
  page.api.onLiveEvent(due('cm_due_3'));
  await flush();
  assert.equal(page.sounds.length, 1);

  // 顶层 /chat 页本身没有 crGetCurrentRoom，子页面 /chatroom 嵌在可见 iframe 里。
  const shell = fakePage();
  const subFrame = {
    dataset: { aionSubPageVisible: '1' },
    offsetWidth: 390,
    contentWindow: { document: { hidden: false }, crGetCurrentRoom: () => ({ id: 'cr_7' }) },
  };
  shell.window.document.querySelectorAll = sel => (sel === 'iframe' ? [subFrame] : []);
  shell.api.onLiveEvent(due('cm_due_10'));
  await flush();
  assert.deepEqual(shell.sounds, []);
  // 切出子页（aionSubPageVisible = '0'）后，到期卡应提示一次。
  subFrame.dataset.aionSubPageVisible = '0';
  shell.api.onLiveEvent(due('cm_due_11'));
  await flush();
  assert.equal(shell.sounds.length, 1);

  const phone = fakePage({native:true});
  phone.api.onLiveEvent(due('cm_due_4'));
  await flush();
  assert.deepEqual(phone.sounds, []);
});

test('单会话未读订阅、跨端已读合并、WS 已读广播与按分类一键全部已读', async () => {
  const requests = [];
  const store = new Map([['aion_incoming_v1:baseline', '100']]);
  const page = fakePage({ store });
  page.snapshot.latest = [
    cursor('chat', 'c1', 'm1', 110),
    cursor('chat', 'c2', 'm2', 120),
    cursor('chatroom', 'r1', 'g1', 130),
    cursor('lumi', 'l1', 'u1', 140),
  ];
  page.snapshot.read_state = { baseline: 100, read: { 'chat:c1': [110, 'm1'] } };
  page.window.fetch = async (url, init) => {
    requests.push({ url, init });
    if (url === '/api/message-notifications/read') {
      const body = JSON.parse(init.body);
      return { ok: true, json: async () => ({ ok: true, read_state: { baseline: 100, read: body.mark_all_kind === 'chat' ? { 'chat:c1': [110, 'm1'], 'chat:c2': [120, 'm2'] } : {} } }) };
    }
    return { ok: true, json: async () => page.snapshot };
  };

  let homeBadges;
  let scopeSnapshot;
  page.api.watchHome(b => { homeBadges = b; });
  const unsub = page.api.watchScopes(s => { scopeSnapshot = s; });
  await flush();

  // c1 已被服务端标为已读，只有 c2 / r1 / l1 未读
  assert.deepEqual({ ...homeBadges }, { chat: true, chatroom: true, lumi: true });
  assert.equal(page.api.isScopeUnread('chat', 'c1'), false);
  assert.equal(page.api.isScopeUnread('chat', 'c2'), true);
  assert.deepEqual([...scopeSnapshot.chat], ['c2']);
  assert.deepEqual([...page.api.getUnreadScopes('chatroom')], ['r1']);
  assert.deepEqual([...page.api.getUnreadScopes('lumi')], ['l1']);

  // 单会话读到最新消息后，本地立即消未读并防抖上报服务端
  const container = {
    scrollHeight: 400, scrollTop: 0, clientHeight: 400, addEventListener() {},
    querySelectorAll: () => [{ dataset: { msgId: 'u1' } }],
  };
  page.api.watchConversation('chatroom', container, () => ({
    id: 'l1', kind: 'lumi', messages: [{ id: 'u1', created_at: 140, sender: 'connor' }],
  }));
  page.draw();
  assert.equal(page.api.isScopeUnread('lumi', 'l1'), false);
  assert.deepEqual([...scopeSnapshot.lumi], []);
  page.runTimers();
  await flush();
  const singlePost = requests.find(r => r.url === '/api/message-notifications/read' && JSON.parse(r.init.body).scope_id === 'l1');
  assert.ok(singlePost);
  assert.deepEqual(JSON.parse(singlePost.init.body).cursor, [140, 'u1']);

  // 一键将私聊全部标为已读：只清 chat，不动 chatroom
  await page.api.markAllRead('chat');
  assert.deepEqual({ ...homeBadges }, { chat: false, chatroom: true, lumi: false });
  assert.deepEqual([...scopeSnapshot.chat], []);
  const postReq = requests.find(r => r.url === '/api/message-notifications/read' && JSON.parse(r.init.body).mark_all_kind === 'chat');
  assert.ok(postReq);

  // 另一台设备通过 WS 广播读掉了 r1，本端实时消掉群聊未读
  page.api.onLiveEvent({
    type: 'message_notifications_read_updated',
    data: { baseline: 100, read: { 'chatroom:r1': [130, 'g1'] } },
  });
  assert.deepEqual({ ...homeBadges }, { chat: false, chatroom: false, lumi: false });
  assert.equal(page.api.isScopeUnread('chatroom', 'r1'), false);
  unsub();
});
