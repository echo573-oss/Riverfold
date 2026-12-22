const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const vm = require('node:vm');

test('native inbox paints only this room, once, and does not roll back newer live edits', () => {
  const events = [
    { native_seq: 1, sync_seq: 10, type: 'chatroom_msg_created', data: { room_id: 'r', id: 'm', content: 'first' } },
    { native_seq: 2, sync_seq: 11, type: 'chatroom_msg_created', data: { room_id: 'other', id: 'x' } },
  ];
  const painted = [];
  const ctx = { window: {}, console };
  vm.createContext(ctx);
  const file = __dirname + '/static/native-message-sync.js';
  if (fs.existsSync(file)) vm.runInContext(fs.readFileSync(file, 'utf8'), ctx);
  assert.equal(typeof ctx.window.NativeMessageSync?.create, 'function');
  const sync = ctx.window.NativeMessageSync.create({
    read: () => JSON.stringify(events), target: () => 'r', field: 'room_id',
    apply: event => painted.push(event.data.content || event.type),
  });
  sync.drain(); sync.drain();
  assert.deepEqual(painted, ['first']);
  sync.observe({ sync_seq: 15, data: { room_id: 'r', id: 'm' } });
  events.push({ native_seq: 3, sync_seq: 12, type: 'chatroom_msg_updated', data: { room_id: 'r', id: 'm', content: 'stale' } });
  events.push({ native_seq: 4, sync_seq: 16, type: 'chatroom_msg_deleted', data: { room_id: 'r', id: 'm' } });
  sync.drain();
  assert.deepEqual(painted, ['first', 'chatroom_msg_deleted']);
  assert.equal(sync.observe({ sync_seq: 11, data: { room_id: 'r', id: 'm' } }), false,
    'a delayed live create must not resurrect the native deletion');
});

test('a duplicate send confirmation has no cursor: it neither advances nor rolls back the message version', () => {
  // 与私聊相同，重复发送只确认、不登记补读：sync_seq 为空，带 duplicate。
  const events = [
    { native_seq: 1, sync_seq: 10, type: 'chatroom_msg_created', data: { room_id: 'r', id: 'm', content: 'hello' } },
    { native_seq: 2, sync_seq: null, type: 'chatroom_msg_created', data: { room_id: 'r', id: 'm', content: 'hello', duplicate: true } },
  ];
  const painted = [];
  const ctx = { window: {}, console };
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(__dirname + '/static/native-message-sync.js', 'utf8'), ctx);
  const sync = ctx.window.NativeMessageSync.create({
    read: () => JSON.stringify(events), target: () => 'r', field: 'room_id',
    apply: event => painted.push(Boolean(event.data.duplicate)),
  });
  sync.drain();
  assert.deepEqual(painted, [false, true], 'the confirmation is delivered; the page de-duplicates by message id');
  assert.equal(sync.observe({ sync_seq: 9, data: { room_id: 'r', id: 'm' } }), false);
  assert.equal(sync.observe({ sync_seq: 11, data: { room_id: 'r', id: 'm' } }), true);
});

test('a delayed private stream reset cannot erase a reply already delivered by native push', async () => {
  const source = fs.readFileSync(__dirname + '/static/chat.js', 'utf8');
  const payload = ['start', 'stream_reset', 'chunk'].map(type => `data: ${JSON.stringify({ type, id: 'm', content: 'old partial' })}\n`).join('');
  let read = false;
  const ctx = { window: {}, console, TextDecoder,
    currentMessages: [{ id: 'm', content: 'complete reply' }], serverMessageIds: new Set(['m']), streamingAiId: 'm',
    _chatControl: { accepts: () => true }, renderMessages() {}, _startTypingAnim() {}, _stopTypingAnim() {},
    voiceInCall: false, finishTTSForMsg() {}, playRecv() {},
    cancelledFrames: [], cancelAnimationFrame(id) { ctx.cancelledFrames.push(id); },
  };
  vm.createContext(ctx);
  vm.runInContext(source.slice(source.indexOf('let _privateStreamRenderRaf '), source.indexOf('function renderMessages()')), ctx);
  vm.runInContext('_privateStreamRenderRaf = 42; _privateStreamRenderPending = {msgId: "m"};', ctx);
  vm.runInContext(source.slice(source.indexOf('function privateStreamAlreadyFinal('), source.indexOf('// ── 消息操作')), ctx);
  await ctx._processSSEStream({ body: { getReader: () => ({ read: async () => {
    if (read) return { done: true }; read = true;
    return { done: false, value: Buffer.from(payload) };
  } }) } });
  assert.equal(ctx.currentMessages[0].content, 'complete reply');
  assert.deepEqual(ctx.cancelledFrames, [42]);
});
