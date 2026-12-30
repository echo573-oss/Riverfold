'use strict';
// 断网 → 回到前台 → 提前重连 → 旧的延时重连触发 → 断线补读，这一串在私聊里走一遍。
// 加载正式 chat.html 及其全部脚本，在真实 Chromium 里跑；接口与长连接都由测试扮演，
// 前台恢复用的是安卓壳 ForegroundResumeSyncScript.java 里原样的注入脚本。合成数据，不连小家、不调模型。
// 改私聊的长连接、前台恢复或断线补读时定向跑：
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
  const handle = (method, pathname, query) => {
    if (pathname === '/api/sync/changes') return sync.handle(query);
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
  return { conv, store, sync, handle };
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
