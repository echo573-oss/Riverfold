'use strict';
// 断网 → 回到前台 → 提前重连 → 旧的延时重连触发 → 断线补读，这一串在私聊与聊天室里一起走一遍。
// 加载正式 chat.html / chatroom.html 及其全部脚本，在真实 Chromium 里跑；接口与长连接都由测试扮演，
// 前台恢复用的是安卓壳 ForegroundResumeSyncScript.java 里原样的注入脚本。合成数据，不连小家、不调模型。
// 改私聊/聊天室的长连接、前台恢复、断线补读或历史切片时定向跑：
//   scripts\run-tests.ps1 -Suite js -Filter test_ws_resume_sync_browser
// 它属于 -Profile browser，不在 fast / slow 里。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test, before, after } = require('node:test');
const { loadPlaywright, STATIC, PUBLIC, ROOT } = require('../scripts/device-visual/chat-fixtures');

const ORIGIN = 'http://resume.test';
const PRIVATE_RECONNECT_MS = 2000;
const ROOM_RECONNECT_MS = 3000;
let browser;

before(async () => { browser = await loadPlaywright().chromium.launch({ headless: true, channel: 'chrome' }); });
after(async () => { await browser?.close(); });

// 安卓壳回到前台时注入的脚本：直接从 Java 源码里取字符串常量拼起来，壳里改了这里跟着变。
function foregroundResumeScript() {
  const src = fs.readFileSync(path.join(ROOT, 'AionApp/app/src/main/java/com/aion/chat/ForegroundResumeSyncScript.java'), 'utf8');
  const method = name => {
    const start = src.indexOf(`static String ${name}()`);
    assert.notEqual(start, -1, `ForegroundResumeSyncScript.${name}() 不见了`);
    const body = src.slice(start, src.indexOf('\n    }', start));
    const literals = [...body.matchAll(/"((?:[^"\\]|\\.)*)"/g)].map(m => JSON.parse(`"${m[1]}"`)).join('');
    return (body.includes('nativeMessages() +') ? method('nativeMessages') : '') + literals;
  };
  return method('build');
}
const RESUME = foregroundResumeScript();

const deferred = () => {
  let resolve;
  const promise = new Promise(r => { resolve = r; });
  return { promise, resolve };
};
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const cmp = (a, b) => (a.created_at - b.created_at) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0);

function staticFile(pathname) {
  for (const [prefix, root] of [['/static/', STATIC], ['/public/', PUBLIC]]) {
    if (!pathname.startsWith(prefix)) continue;
    const file = path.join(root, decodeURIComponent(pathname.slice(prefix.length)));
    if (file.startsWith(root) && fs.existsSync(file) && fs.statSync(file).isFile()) return file;
  }
  return null;
}

/**
 * 打开正式页面。handle(method, pathname, query) 返回响应体（可以是 Promise，用来扣住请求）；
 * 返回 Error 按 500 失败，返回 undefined 按 404。长连接每次建立都记进 sockets。
 */
async function openPage({ url, html, handle, storage }) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  const errors = [];
  page.on('pageerror', error => errors.push(String(error?.stack || error)));
  await context.addInitScript(entries => {
    if (!sessionStorage.getItem('test-seeded')) {
      for (const [key, value] of entries) localStorage.setItem(key, String(value));
      sessionStorage.setItem('test-seeded', '1');
    }
  }, Object.entries(storage));
  const sockets = [];
  await page.routeWebSocket(/\/ws$/, route => {
    const socket = { route, open: true, sent: [] };
    route.onMessage(message => { try { socket.sent.push(JSON.parse(message)); } catch (_) {} });
    route.onClose(() => { socket.open = false; });
    sockets.push(socket);
  });
  await context.route(`${ORIGIN}/**`, async route => {
    const request = route.request();
    const target = new URL(request.url());
    const { pathname } = target;
    if (pathname === url.split('?')[0]) {
      return route.fulfill({ path: path.join(STATIC, html), contentType: 'text/html; charset=utf-8' });
    }
    const file = staticFile(pathname);
    if (file) return route.fulfill({ path: file });
    if (!pathname.startsWith('/api/')) return route.fulfill({ status: 404, body: '' });
    const payload = await handle(request.method(), pathname, target.searchParams);
    if (payload instanceof Error) return route.fulfill({ status: 500, json: { detail: payload.message } });
    if (payload === undefined) return route.fulfill({ status: 404, json: { detail: '测试未提供' } });
    return route.fulfill({ json: payload });
  });
  await page.goto(`${ORIGIN}${url}`, { waitUntil: 'load' });
  const live = () => sockets.filter(s => s.open);
  const waitSockets = async count => {
    const deadline = Date.now() + 5000;
    while (Date.now() < deadline && sockets.length < count) await sleep(10);
    await sleep(50); // 同一时刻多开的连接也一并到齐
    assert.equal(sockets.length, count, `应建立 ${count} 条长连接`);
    // 页面连上后第一件事是登记客户端；等到它，说明 onopen 已经跑过。
    const last = sockets[count - 1];
    while (Date.now() < deadline && !last.sent.some(m => m.type === 'register_client')) await sleep(10);
    assert.ok(last.sent.some(m => m.type === 'register_client'), '新连接应登记客户端');
  };
  const broadcast = event => { for (const s of live()) s.route.send(JSON.stringify(event)); };
  const drop = async socket => {
    socket.open = false;
    await socket.route.close({ code: 1006 }).catch(() => socket.route.close());
  };
  // 只在 finally 里关页面；脚本异常在用例末尾单独断言，免得盖住前面真正失败的断言。
  const close = () => context.close();
  const assertNoErrors = () => assert.deepEqual(errors, [], '页面脚本不应抛出未捕获异常');
  return { page, sockets, live, waitSockets, broadcast, drop, close, assertNoErrors };
}

// 一次补读请求：记录 after 参数，由测试决定什么时候、给什么结果。
function syncQueue() {
  const requests = [];
  const arrived = [];
  return {
    requests,
    handle(query) {
      const item = { after: Number(query.get('after')), reply: deferred() };
      requests.push(item);
      arrived.splice(0).forEach(resolve => resolve());
      return item.reply.promise;
    },
    async next(count) {
      for (let i = 0; i < 500 && requests.length < count; i++) await sleep(10);
      assert.ok(requests.length >= count, `应发出第 ${count} 次补读请求`);
      return requests[count - 1];
    },
  };
}
// 与 message_paging.fetch_message_page 同口径：按 (created_at, id) 游标向前或向后翻页，默认取最新一页。
function messagePage(store, query) {
  const list = store.slice().sort(cmp);
  const limit = Number(query.get('limit') || 50);
  const cursor = side => ({ created_at: Number(query.get(side)), id: query.get(`${side}_id`) || '' });
  if (query.get('after') != null) return list.filter(m => cmp(m, cursor('after')) > 0).slice(0, limit);
  if (query.get('before') != null) return list.filter(m => cmp(m, cursor('before')) < 0).slice(-limit);
  return list.slice(-limit);
}

const syncReply = (events, latest) => ({
  events, latest_seq: latest ?? Math.max(0, ...events.map(e => e.sync_seq)), has_more: false, reset_required: false,
});

// ── 私聊 ──

function privateServer({ count = 3 } = {}) {
  const conv = { id: 'c1', title: '合成对话', model: 'test-model', created_at: 1, updated_at: 2, message_count: count };
  const store = Array.from({ length: count }, (_, i) => ({
    id: `m${i + 1}`, conv_id: 'c1', role: i % 2 ? 'assistant' : 'user', content: `第 ${i + 1} 句`,
    created_at: 1000 + i, attachments: [],
  }));
  const sync = syncQueue();
  const failing = new Set();
  const handle = (method, pathname, query) => {
    if (pathname === '/api/sync/changes') return sync.handle(query);
    if (failing.has(pathname)) return new Error('offline');
    if (method !== 'GET') return { ok: true };
    if (pathname === '/api/models') return [{ key: 'test-model', provider: 'openai' }];
    if (pathname === '/api/conversations') return [conv];
    if (pathname === '/api/conversations/c1/messages') return messagePage(store, query);
    const around = pathname.match(/^\/api\/conversations\/c1\/messages-around\/([^/]+)$/);
    if (around) {
      const list = store.slice().sort(cmp);
      const idx = list.findIndex(m => m.id === around[1]);
      const limit = Number(query.get('limit') || 25);
      return idx < 0 ? [] : list.slice(Math.max(0, idx - limit), idx + limit + 1);
    }
    if (/^\/api\/(heart-whispers|memories)\/by-conv\//.test(pathname)) return [];
    if (['/api/worldbook', '/api/chatroom/config'].includes(pathname)) return {};
    return undefined;
  };
  return { conv, store, sync, failing, handle };
}

async function openPrivate(server, seq) {
  const chat = await openPage({ url: '/chat', html: 'chat.html', handle: server.handle,
    storage: { 'aion_sync_seq_v1:chat': seq, aion_last_conv: 'c1' } });
  await chat.page.locator(`#m_${server.store.at(-1).id}`).waitFor({ state: 'attached' });
  await chat.page.evaluate(() => window.closeSubPage?.(true));
  await chat.waitSockets(1);
  // 首次连上的补读：没有缺口。
  (await server.sync.next(1)).reply.resolve(syncReply([], seq));
  await chat.page.waitForFunction(() => window.getCurrentConversationId?.() === 'c1');
  return chat;
}

const privateEvent = (seq, type, data) => ({ type, data: { conv_id: 'c1', ...data }, sync_seq: seq });

test('私聊：断线后提前恢复，旧的延时重连不再多开连接，过期连接的事件不重复处理', async () => {
  const server = privateServer();
  const chat = await openPrivate(server, 10);
  try {
    await chat.page.evaluate(() => {
      window.__probe = 0;
      const original = window.handleSync;
      window.handleSync = msg => { if (msg?.type === 'test_probe') window.__probe++; return original(msg); };
    });
    await chat.drop(chat.sockets[0]);
    await chat.page.waitForFunction(() => !ws || ws.readyState === WebSocket.CLOSED);
    // 回到前台：注入脚本连两次（安卓 onResume 与页面加载完成几乎同时触发），第二次时连接还在建立中。
    await chat.page.evaluate(script => { eval(script); eval(script); }, RESUME);
    await chat.waitSockets(2);
    (await server.sync.next(2)).reply.resolve(syncReply([], 10));
    // 等旧的延时重连到点。
    await sleep(PRIVATE_RECONNECT_MS + 600);
    assert.equal(chat.sockets.length, 2, '旧的延时重连不应再开新连接');
    assert.equal(chat.live().length, 1, '始终只有一条有效连接');
    chat.broadcast({ type: 'test_probe' });
    await chat.page.waitForFunction(() => window.__probe >= 1);
    await sleep(150);
    assert.equal(await chat.page.evaluate(() => window.__probe), 1, '同一事件只处理一次');
    // 新连接照常登记客户端与朗读状态。
    const sent = chat.sockets[1].sent.map(m => m.type);
    assert.equal(sent.filter(t => t === 'register_client').length, 1);
    assert.ok(sent.includes('tts_state'), sent.join(','));

    // 再断一次、不回前台：延时重连照常把连接接回来。
    await chat.drop(chat.sockets[1]);
    await chat.waitSockets(3);
    (await server.sync.next(3)).reply.resolve(syncReply([], 10));
    await sleep(300);
    assert.equal(chat.live().length, 1);

    // 旧连接还在关闭中就回到前台：新连接先建好，旧连接随后的关闭回调不能把新连接当成断线
    // （不再结束朗读、不再排一次重连）。
    await chat.page.evaluate(() => {
      window.__ttsFinished = 0;
      const original = window.finishPendingTTS;
      window.finishPendingTTS = () => { window.__ttsFinished++; return original(); };
    });
    await chat.page.evaluate(script => { ws.close(); eval(script); }, RESUME);
    await chat.waitSockets(4);
    (await server.sync.next(4)).reply.resolve(syncReply([], 10));
    await sleep(PRIVATE_RECONNECT_MS + 300);
    assert.equal(chat.sockets.length, 4);
    assert.equal(chat.live().length, 1);
    assert.equal(await chat.page.evaluate(() => ws?.readyState), 1, '当前连接保持可用');
    assert.equal(await chat.page.evaluate(() => window.__ttsFinished), 0);
    chat.assertNoErrors();
  } finally { await chat.close(); }
});

test('私聊：补读失败或与实时事件交错时，游标不越过还没补上的事件', async () => {
  const server = privateServer();
  const chat = await openPrivate(server, 10);
  try {
    await chat.drop(chat.sockets[0]);
    await chat.page.evaluate(script => eval(script), RESUME);
    await chat.waitSockets(2);
    const failed = await server.sync.next(2);
    assert.equal(failed.after, 10);
    // 断线期间发生了 11、12；新连接上先到一条 13，补读请求随后失败。
    const m11 = { id: 'm11', role: 'assistant', content: '断线时说的话', created_at: 2011, attachments: [] };
    const m13 = { id: 'm13', role: 'assistant', content: '重连后的新话', created_at: 2013, attachments: [] };
    const edited = { ...server.store[0], content: '断线时改过的第一句' };
    server.store.push({ ...m11, conv_id: 'c1' }, { ...m13, conv_id: 'c1' });
    server.store[0] = edited;
    chat.broadcast(privateEvent(13, 'msg_created', m13));
    await chat.page.locator('#m_m13').waitFor({ state: 'attached' });
    failed.reply.resolve(new Error('offline'));
    await sleep(100);
    // 下次恢复（回到前台）必须从 10 之后补，不能被 13 带过去。
    await chat.page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    const retry = await server.sync.next(3);
    assert.equal(retry.after, 10, '补读失败后不能丢掉 11、12');
    retry.reply.resolve(syncReply([
      privateEvent(11, 'msg_created', m11), privateEvent(12, 'msg_updated', edited), privateEvent(13, 'msg_created', m13),
    ]));
    await chat.page.locator('#m_m11').waitFor({ state: 'attached' });
    await chat.page.waitForFunction(() => document.getElementById('m_m1')?.textContent.includes('断线时改过的第一句'));
    assert.equal(await chat.page.locator('#m_m13').count(), 1);
    await chat.page.waitForFunction(() => localStorage.getItem('aion_sync_seq_v1:chat') === '13');

    // 补读请求还在路上时又断线重连：那次请求可能早于断线，结束后要再补一次。
    const inFlight = (async () => {
      await chat.page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
      return server.sync.next(4);
    })();
    const early = await inFlight;
    assert.equal(early.after, 13);
    await chat.drop(chat.sockets[1]);
    await chat.page.evaluate(script => eval(script), RESUME);
    await chat.waitSockets(3);
    const m14 = { id: 'm14', role: 'assistant', content: '又一次断线时说的', created_at: 2014, attachments: [] };
    server.store.push({ ...m14, conv_id: 'c1' });
    early.reply.resolve(syncReply([], 13));
    const again = await server.sync.next(5);
    assert.equal(again.after, 13, '重连时正在进行的补读结束后要再补一次');
    again.reply.resolve(syncReply([privateEvent(14, 'msg_created', m14)]));
    await chat.page.locator('#m_m14').waitFor({ state: 'attached' });
    await chat.page.waitForFunction(() => localStorage.getItem('aion_sync_seq_v1:chat') === '14');
    chat.assertNoErrors();
  } finally { await chat.close(); }
});

test('私聊：在历史切片里断线重连并整体重读，阅读位置保留，新消息提示、编辑与删除照常', async () => {
  const server = privateServer({ count: 300 });
  const chat = await openPrivate(server, 10);
  const { page } = chat;
  try {
    await page.evaluate(() => jumpToChatMessage('c1', 'm100'));
    await page.locator('#m_m100').waitFor({ state: 'attached' });
    await page.waitForFunction(() => privateHistoryPager.hasNewer === true);
    await sleep(400); // 跳转后的平滑滚动
    const before = await page.evaluate(() => ({ top: $('messages').scrollTop, first: currentMessages[0].id }));

    await chat.drop(chat.sockets[0]);
    await page.evaluate(script => eval(script), RESUME);
    await chat.waitSockets(2);
    // 断线太久：服务端要求整体重读。
    (await server.sync.next(2)).reply.resolve({ events: [], latest_seq: 50, has_more: false, reset_required: true });
    await sleep(PRIVATE_RECONNECT_MS + 600); // 安卓前台刷新（300ms）与旧延时重连都跑完
    const afterResume = await page.evaluate(() => ({
      top: $('messages').scrollTop, first: currentMessages[0].id, hasNewer: privateHistoryPager.hasNewer,
      shown: !!document.getElementById('m_m100'), latest: !!document.getElementById('m_m300'),
    }));
    assert.deepEqual(afterResume, { top: before.top, first: before.first, hasNewer: true, shown: true, latest: false });
    assert.equal(chat.live().length, 1);

    // 新消息只提示，不插进正在看的切片；看到的消息被编辑、删除时照常同步。
    server.store.push({ id: 'm301', conv_id: 'c1', role: 'assistant', content: '最新一句', created_at: 5000, attachments: [] });
    chat.broadcast(privateEvent(51, 'msg_created', server.store.at(-1)));
    chat.broadcast(privateEvent(52, 'msg_updated', { ...server.store[99], content: '改过的第一百句' }));
    chat.broadcast(privateEvent(53, 'msg_deleted', { id: 'm101' }));
    await page.waitForFunction(() => document.getElementById('m_m100')?.textContent.includes('改过的第一百句'));
    await page.waitForFunction(() => !document.getElementById('m_m101'));
    assert.equal(await page.locator('#m_m301').count(), 0);
    assert.match(await page.locator('#backToLatestBtn').textContent(), /1条新消息/);

    // 主动回到最新：切到最新一页。
    await page.evaluate(() => backToLatestMessages());
    await page.locator('#m_m301').waitFor({ state: 'attached' });
    assert.equal(await page.evaluate(() => privateHistoryPager.hasNewer), false);
    chat.assertNoErrors();
  } finally { await chat.close(); }
});

// ── 聊天室 ──

function roomServer({ count = 300 } = {}) {
  const room = { id: 'group', type: 'group', title: '圆桌', updated_at: 1,
    members: [{ id: 'user', name: '知' }, { id: 'aion', name: '岚' }, { id: 'connor', name: 'Lumi' }] };
  const store = Array.from({ length: count }, (_, i) => ({
    id: `cm_${String(i + 1).padStart(3, '0')}`, room_id: 'group', sender: i % 3 === 0 ? 'user' : 'aion',
    content: `圆桌第 ${i + 1} 句`, attachments: [], starred: 0, created_at: 1000 + i,
  }));
  const sync = syncQueue();
  const failing = new Set();
  const handle = (method, pathname, query) => {
    if (pathname === '/api/sync/changes') return sync.handle(query);
    if ([...failing].some(prefix => pathname.startsWith(prefix))) return new Error('offline');
    if (method !== 'GET') return {};
    if (pathname === '/api/chatroom/rooms') return [room];
    if (pathname === '/api/chatroom/rooms/group/messages') return messagePage(store, query);
    const around = pathname.match(/^\/api\/chatroom\/rooms\/group\/messages\/around\/([^/]+)$/);
    if (around) {
      const list = store.slice().sort(cmp);
      const idx = list.findIndex(m => m.id === decodeURIComponent(around[1]));
      if (idx < 0) return { ok: false, error: 'message not found', messages: [] };
      const start = Math.max(0, idx - Number(query.get('before_count') || 60));
      const end = idx + Number(query.get('after_count') || 30) + 1;
      return { ok: true, target_id: list[idx].id, messages: list.slice(start, end),
        has_more_older: start > 0, has_more_newer: end < list.length };
    }
    if (pathname === '/api/chatroom/config') return { ai_name: '岚', connor_name: 'Lumi', user_name: '知' };
    if (pathname === '/api/chatroom/residents') return [{ id: 'connor', name: 'Lumi' }];
    if (pathname === '/api/models') return [];
    return undefined;
  };
  return { room, store, sync, failing, handle };
}

async function openRoom(server, seq) {
  const room = await openPage({ url: '/chatroom?room=group', html: 'chatroom.html', handle: server.handle,
    storage: { 'aion_sync_seq_v1:chatroom': seq } });
  await room.page.locator('[data-msg-id="cm_300"]').waitFor({ state: 'attached' });
  await room.waitSockets(1);
  (await server.sync.next(1)).reply.resolve(syncReply([], seq));
  await sleep(100);
  return room;
}

const roomEvent = (seq, type, data) => ({ type: `chatroom_msg_${type}`, data: { room_id: 'group', ...data }, sync_seq: seq });
const rowText = (page, id) => page.evaluate(msgId => document.querySelector(`[data-msg-id="${msgId}"]`)?.textContent || null, id);
const inView = (page, id) => page.evaluate(msgId => {
  const row = document.querySelector(`[data-msg-id="${msgId}"]`);
  const box = document.getElementById('messages').getBoundingClientRect();
  const r = row?.getBoundingClientRect();
  return !!r && r.bottom > box.top && r.top < box.bottom;
}, id);

test('聊天室：在历史切片里经历断线、前台恢复与补读，切片和阅读位置保留，编辑删除同步，新消息只提示', async () => {
  const server = roomServer();
  const room = await openRoom(server, 10);
  const { page } = room;
  try {
    await page.evaluate(() => jumpToChatSearchResult('cm_120', 'group'));
    await page.locator('[data-msg-id="cm_120"]').waitFor({ state: 'attached' });
    await page.waitForFunction(() => crHistoryPager.hasNewer === true);
    await sleep(500);
    assert.ok(await inView(page, 'cm_120'));

    // 断线期间：有人发了新消息、改了正在看的第 120 句、删了第 121 句。
    await room.drop(room.sockets[0]);
    await page.waitForFunction(() => crWs === null);
    server.store.push({ id: 'cm_new', room_id: 'group', sender: 'aion', content: '断线时的新消息',
      attachments: [], starred: 0, created_at: 9000 });
    server.store.find(m => m.id === 'cm_120').content = '断线时改过的第一百二十句';
    server.store.splice(server.store.findIndex(m => m.id === 'cm_121'), 1);
    // 回到前台：提前重连，300ms 后安卓刷新当前房间；补读随后到达，旧的 3 秒重连最后到点。
    await page.evaluate(script => eval(script), RESUME);
    await room.waitSockets(2);
    const replay = await server.sync.next(2);
    assert.equal(replay.after, 10);
    await sleep(350);
    replay.reply.resolve(syncReply([
      roomEvent(11, 'created', server.store.at(-1)),
      roomEvent(12, 'updated', server.store.find(m => m.id === 'cm_120')),
      roomEvent(13, 'deleted', { id: 'cm_121' }),
    ]));
    await page.waitForFunction(() => localStorage.getItem('aion_sync_seq_v1:chatroom') === '13');
    await sleep(ROOM_RECONNECT_MS);
    assert.equal(room.sockets.length, 2, '旧的延时重连不应再开新连接');
    assert.equal(room.live().length, 1);

    assert.equal(await page.evaluate(() => crHistoryPager.hasNewer), true, '仍停在历史切片');
    assert.ok(await inView(page, 'cm_120'), '阅读位置保留');
    assert.match(await rowText(page, 'cm_120'), /断线时改过的第一百二十句/);
    assert.equal(await rowText(page, 'cm_121'), null);
    assert.equal(await rowText(page, 'cm_300'), null, '没有被最新一页替换');
    assert.equal(await rowText(page, 'cm_new'), null, '新消息不插进正在看的切片');
    assert.match(await page.locator('#backToLatestBtn').textContent(), /新消息/);

    // 主动回到最新：看到断线时的新消息。
    await page.evaluate(() => backToLatestMessages());
    await page.locator('[data-msg-id="cm_new"]').waitFor({ state: 'attached' });
    assert.equal(await page.evaluate(() => crHistoryPager.hasNewer), false);
    room.assertNoErrors();
  } finally { await room.close(); }
});

test('聊天室：补读后重读失败不前移游标，重连时正在进行的补读结束后再补一次', async () => {
  const server = roomServer();
  const room = await openRoom(server, 10);
  const { page } = room;
  try {
    await page.evaluate(() => jumpToChatSearchResult('cm_120', 'group'));
    await page.locator('[data-msg-id="cm_120"]').waitFor({ state: 'attached' });
    await page.waitForFunction(() => crHistoryPager.hasNewer === true);

    // 补读拿到了编辑事件，但重读这条消息失败：游标不动，下次从原处再补。
    server.store.find(m => m.id === 'cm_120').content = '第一次没同步上的修改';
    server.failing.add('/api/chatroom/rooms/group/messages');
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    (await server.sync.next(2)).reply.resolve(syncReply([roomEvent(11, 'updated', server.store.find(m => m.id === 'cm_120'))]));
    await sleep(400);
    assert.equal(await page.evaluate(() => localStorage.getItem('aion_sync_seq_v1:chatroom')), '10');
    server.failing.clear();
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    const retry = await server.sync.next(3);
    assert.equal(retry.after, 10);
    retry.reply.resolve(syncReply([roomEvent(11, 'updated', server.store.find(m => m.id === 'cm_120'))]));
    await page.waitForFunction(() => document.querySelector('[data-msg-id="cm_120"]')?.textContent.includes('第一次没同步上的修改'));
    await page.waitForFunction(() => localStorage.getItem('aion_sync_seq_v1:chatroom') === '11');

    // 回到最新后，补读请求还在路上时断线重连：结束后要再补一次，断线期间的新消息照常出现在底部。
    await page.evaluate(() => backToLatestMessages());
    await page.waitForFunction(() => crHistoryPager.hasNewer === false);
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    const early = await server.sync.next(4);
    await room.drop(room.sockets[0]);
    await page.waitForFunction(() => crWs === null);
    await page.evaluate(script => eval(script), RESUME);
    await room.waitSockets(2);
    server.store.push({ id: 'cm_late', room_id: 'group', sender: 'aion', content: '重连前一刻的新消息',
      attachments: [], starred: 0, created_at: 9100 });
    early.reply.resolve(syncReply([], 11));
    const again = await server.sync.next(5);
    assert.equal(again.after, 11, '重连时正在进行的补读结束后要再补一次');
    again.reply.resolve(syncReply([roomEvent(12, 'created', server.store.at(-1))]));
    await page.locator('[data-msg-id="cm_late"]').waitFor({ state: 'attached' });
    await page.waitForFunction(() => localStorage.getItem('aion_sync_seq_v1:chatroom') === '12');
    room.assertNoErrors();
  } finally { await room.close(); }
});

// ── 补读完成条件：没真正补完，就不算缺口已补上 ──

const probe = seq => ({ type: 'test_probe', sync_seq: seq });
const privateSeq = page => page.evaluate(() => localStorage.getItem('aion_sync_seq_v1:chat'));
// 实时事件能否推进游标，是“缺口是否已补上”的外部表现。
async function liveSeq(chat, seq) {
  chat.broadcast(probe(seq));
  await sleep(150);
  return privateSeq(chat.page);
}

test('私聊：整体重读失败、补读批次用完仍有更多，都不算补完，游标不被实时事件带过', async () => {
  const server = privateServer();
  const chat = await openPrivate(server, 10);
  const { page } = chat;
  try {
    assert.equal(await liveSeq(chat, 11), '11', '补完后实时事件照常推进游标');

    // 断线太久要求整体重读，但重读当前会话失败。
    await chat.drop(chat.sockets[0]);
    await page.evaluate(script => eval(script), RESUME);
    await chat.waitSockets(2);
    server.failing.add('/api/conversations/c1/messages');
    (await server.sync.next(2)).reply.resolve({ events: [], latest_seq: 50, has_more: false, reset_required: true });
    await sleep(500); // 安卓前台刷新（300ms）也跑完
    assert.equal(await privateSeq(page), '11', '整体重读失败不能把游标推到最新');
    assert.equal(await liveSeq(chat, 51), '11', '没补完前实时事件不推进游标');

    // 下次恢复从 11 接着补；20 批补完服务端仍说还有。
    server.failing.clear();
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    for (let i = 0; i < 20; i++) {
      const request = await server.sync.next(3 + i);
      assert.equal(request.after, 11 + i);
      request.reply.resolve({ events: [probe(12 + i)], latest_seq: 61, has_more: true, reset_required: false });
    }
    await sleep(200);
    assert.equal(server.sync.requests.length, 22, '每次补读批次有上限，不无限追');
    assert.equal(await privateSeq(page), '31', '已补上的部分照常记下');
    assert.equal(await liveSeq(chat, 61), '31', '还有没补的事件时实时事件不推进游标');

    // 再一次恢复把剩下的补完，之后实时事件恢复推进。
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    const rest = await server.sync.next(23);
    assert.equal(rest.after, 31);
    rest.reply.resolve(syncReply([probe(32)], 61));
    await page.waitForFunction(() => localStorage.getItem('aion_sync_seq_v1:chat') === '32');
    await sleep(100);
    assert.equal(await liveSeq(chat, 62), '62');
    chat.assertNoErrors();
  } finally { await chat.close(); }
});

test('私聊：旧连接还在关闭中就换上新连接，同样按断线缺口处理', async () => {
  const server = privateServer();
  const chat = await openPrivate(server, 10);
  const { page } = chat;
  try {
    assert.equal(await liveSeq(chat, 11), '11');
    // 旧连接关闭中（关闭回调还没到）就回前台换新连接；新连接先到一条实时事件，补读随后失败。
    await page.evaluate(script => { ws.close(); eval(script); }, RESUME);
    await chat.waitSockets(2);
    const replay = await server.sync.next(2);
    assert.equal(replay.after, 11);
    assert.equal(await liveSeq(chat, 15), '11', '新连接的缺口补上前实时事件不推进游标');
    replay.reply.resolve(new Error('offline'));
    await sleep(100);
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    const retry = await server.sync.next(3);
    assert.equal(retry.after, 11, '旧连接关闭到新连接之间的事件不能丢');
    retry.reply.resolve(syncReply([probe(12), probe(15)]));
    await page.waitForFunction(() => localStorage.getItem('aion_sync_seq_v1:chat') === '15');
    chat.assertNoErrors();
  } finally { await chat.close(); }
});

for (const kind of ['私聊', '聊天室']) {
  test(`${kind}：补读进行中又重连，原请求失败时登记的再补一次照样执行`, async () => {
    const isRoom = kind === '聊天室';
    const server = isRoom ? roomServer() : privateServer();
    const view = isRoom ? await openRoom(server, 10) : await openPrivate(server, 10);
    const { page } = view;
    try {
      await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
      const early = await server.sync.next(2);
      await view.drop(view.sockets[0]);
      await page.waitForFunction(room => (room ? crWs : ws) === null, isRoom);
      await page.evaluate(script => eval(script), RESUME);
      await view.waitSockets(2);
      early.reply.resolve(new Error('offline'));
      const again = await server.sync.next(3);
      assert.equal(again.after, 10, '原请求失败后仍要再补一次');
      again.reply.resolve(syncReply([], 10));
      await sleep(200);
      assert.equal(server.sync.requests.length, 3, '只补登记过的那一次，不无限重试');
      view.assertNoErrors();
    } finally { await view.close(); }
  });
}
