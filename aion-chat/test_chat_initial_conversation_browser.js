'use strict';
// 私聊页启动：加载正式 chat.html 及其全部脚本和样式，在真实 Chromium 里跑；
// 只替换网络：接口返回合成数据，可按需扣住某个请求来控制先后顺序。不连小家、不调模型。
// 改私聊启动、会话选择、新建对话、模型下拉或早期桌面外壳（chat.html 的 initial-desktop，
// chat.js 的 init / selectConv / newConversation / changeModel / startChatApp）时定向跑：
//   scripts\run-tests.ps1 -Suite js -Filter test_chat_initial_conversation_browser
// 它属于 -Profile browser，不在 fast / slow 里。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test, before, after } = require('node:test');
const { chromium } = require(process.env.PLAYWRIGHT_PATH || 'playwright');

const ORIGIN = 'http://chat.test';
const STATIC = path.join(__dirname, 'static');
const REPO = path.join(__dirname, '..');
let browser;

before(async () => { browser = await chromium.launch({ headless: true, channel: 'chrome' }); });
after(async () => { await browser?.close(); });

const conv = (id, title, model = 'test-model') => ({
  id, title, model, created_at: 1, updated_at: 2, message_count: 1,
});
const message = (convId, id = `msg-${convId}`) => ({
  id, conv_id: convId, role: 'assistant', content: `${convId} 里的话`, created_at: 1000, attachments: [],
});

function staticFile(pathname) {
  const roots = [[/^\/static\//, STATIC, '/static/'], [/^\/public\//, path.join(REPO, 'public'), '/public/']];
  for (const [pattern, root, prefix] of roots) {
    if (!pattern.test(pathname)) continue;
    const file = path.join(root, decodeURIComponent(pathname.slice(prefix.length)));
    if (file.startsWith(root) && fs.existsSync(file) && fs.statSync(file).isFile()) return file;
  }
  return null;
}

/**
 * 打开正式私聊页。hold 里列出的路径会被扣住，直到调用 release(路径, 可选响应体)；
 * 响应体传 Error 时按 500 失败返回。
 */
async function openChat({
  conversations = [], lastConv = null, search = '', models = [{ key: 'test-model', provider: 'openai' }],
  hold = [], subpage = () => '<main>功能页</main>', labMessages, intercept, onSocket = () => {},
} = {}) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  const page = await context.newPage();
  const requests = [];
  const errors = [];
  const held = new Map();
  const waiting = new Map();
  page.on('pageerror', error => errors.push(String(error?.stack || error)));
  const warnings = [];
  page.on('console', msg => { if (msg.type() === 'warning') warnings.push(msg.text()); });
  await context.addInitScript(([last]) => {
    if (last && !sessionStorage.getItem('test-seeded')) {
      localStorage.setItem('aion_last_conv', last);
      sessionStorage.setItem('test-seeded', '1');
    }
  }, [lastConv]);
  await page.routeWebSocket(/\/ws$/, onSocket);
  const isHeld = pathname => hold.some(item => item instanceof RegExp ? item.test(pathname) : item === pathname);
  const respond = (method, pathname, body, params) => {
    const response = intercept?.(method, pathname, body);
    if (response != null) return response;
    if (labMessages && pathname.startsWith('/api/persona-lab/')) {
      const win = { id: 'lab1', title: '重逢', persona_id: 'aion', message_count: labMessages.length };
      if (pathname.endsWith('/personas')) return { personas: [], models: [] };
      if (pathname.endsWith('/windows')) return { windows: [win] };
      if (pathname.endsWith('/windows/lab1')) return { window: win };
      if (pathname.endsWith('/windows/lab1/messages')) {
        const limit = Number(params.get('limit') || 200);
        const start = Number(params.get('offset') ?? Math.max(0, labMessages.length - limit));
        return { messages: labMessages.slice(start, start + limit), total: labMessages.length };
      }
    }
    if (method === 'GET' && pathname === '/api/models') return models;
    if (method === 'GET' && pathname === '/api/conversations') return conversations;
    if (method === 'POST' && pathname === '/api/conversations') {
      return { ...conv('conv-created', body.title, body.model), message_count: 0 };
    }
    let match = pathname.match(/^\/api\/conversations\/([^/]+)\/messages$/);
    if (method === 'GET' && match) return [message(decodeURIComponent(match[1]))];
    match = pathname.match(/^\/api\/conversations\/([^/]+)\/messages-around\/([^/]+)$/);
    if (method === 'GET' && match) return [message(match[1]), message(match[1], match[2])];
    if (method === 'PUT' && /^\/api\/conversations\/[^/]+$/.test(pathname)) return { ok: true };
    if (method === 'GET' && /^\/api\/(heart-whispers|memories)\/by-conv\//.test(pathname)) return [];
    if (method === 'GET' && ['/api/worldbook', '/api/chatroom/config'].includes(pathname)) return {};
    return null; // 与本文件无关的旁路接口
  };
  await context.route(`${ORIGIN}/**`, async route => {
    const request = route.request();
    const url = new URL(request.url());
    const { pathname } = url;
    if (pathname === '/chat') {
      return route.fulfill({ path: path.join(STATIC, 'chat.html'), contentType: 'text/html; charset=utf-8' });
    }
    const file = staticFile(pathname);
    if (file) {
      if (isHeld(pathname)) await new Promise(resolve => held.set(pathname, resolve));
      return route.fulfill({ path: file });
    }
    if (!pathname.startsWith('/api/')) {
      if (request.resourceType() === 'document') {
        return route.fulfill({ contentType: 'text/html; charset=utf-8', body: subpage(pathname) });
      }
      return route.fulfill({ status: 404, body: '' });
    }
    const method = request.method();
    const body = request.postData() ? JSON.parse(request.postData()) : undefined;
    requests.push({ method, pathname, body });
    waiting.get(pathname)?.();
    let override;
    if (isHeld(pathname)) override = await new Promise(resolve => held.set(pathname, resolve));
    const payload = override !== undefined ? override : respond(method, pathname, body, url.searchParams);
    if (payload instanceof Error) return route.fulfill({ status: 500, json: { detail: payload.message } });
    if (payload === null) return route.fulfill({ status: 404, json: { detail: '测试未提供' } });
    return route.fulfill({ json: payload });
  });
  const release = (pathname, override) => {
    const resolve = held.get(pathname);
    assert.ok(resolve, `${pathname} 没有被扣住`);
    held.delete(pathname);
    resolve(override);
  };
  const requested = pathname => requests.some(r => r.pathname === pathname)
    ? Promise.resolve()
    : new Promise(resolve => waiting.set(pathname, resolve));
  const whenHeld = async pathname => {
    for (let i = 0; i < 200 && !held.has(pathname); i++) await new Promise(r => setTimeout(r, 10));
    assert.ok(held.has(pathname), `${pathname} 一直没有发出`);
    // 浏览器会提前预取脚本；扣住 chat.js 时，再等页面内联的早期桌面外壳跑完。
    if (pathname === '/static/chat.js') await page.waitForFunction(() => typeof window.openSubPage === 'function');
  };
  await page.goto(`${ORIGIN}/chat${search}`, { waitUntil: 'commit' });
  const posts = () => requests.filter(r => r.method === 'POST' && r.pathname === '/api/conversations');
  const currentConv = () => page.evaluate(() => window.getCurrentConversationId?.() ?? null);
  const startupFrame = () => page.evaluate(() => {
    const overlay = document.getElementById('subPageOverlay');
    const frames = [...document.querySelectorAll('#subPageFrames iframe')]
      .filter(frame => frame.style.display !== 'none' && frame.src);
    return { shown: overlay.classList.contains('show'), home: overlay.classList.contains('home-subpage'),
      src: frames.map(frame => frame.src) };
  });
  const close = async () => {
    await context.close();
    assert.deepEqual(errors, [], '页面脚本不应抛出未捕获异常');
  };
  // 只用于确认“某件事没有发生”：页面里排在后面的计时器跑完，再给网络回调留一点余量。
  const settle = async (ms = 200) => {
    await page.evaluate(delay => new Promise(resolve => setTimeout(resolve, delay)), ms);
    await new Promise(resolve => setTimeout(resolve, 50));
  };
  return { page, requests, errors, warnings, release, requested, whenHeld, posts, currentConv, startupFrame, settle, close };
}

test('an empty installation creates and selects its first conversation', async () => {
  const chat = await openChat({ conversations: [] });
  try {
    await chat.page.locator('.conv-item[data-conv-id="conv-created"].active').waitFor({ state: 'attached' });
    assert.equal(await chat.currentConv(), 'conv-created');
    assert.equal(await chat.page.evaluate(() => localStorage.getItem('aion_last_conv')), 'conv-created');
    assert.equal(await chat.page.locator('.conv-item').count(), 1);
    assert.equal(chat.posts().length, 1);
    assert.equal(chat.posts()[0].body.model, 'test-model');
    assert.match(await chat.page.locator('#chatTitle').textContent(), /^\d{4}-\d{2}-\d{2}$/);
  } finally { await chat.close(); }
});

test('existing conversation displays without waiting for the model list', async () => {
  const chat = await openChat({
    conversations: [conv('existing', 'Test')], lastConv: 'existing', hold: ['/api/models'],
  });
  try {
    await chat.whenHeld('/api/models');
    await chat.page.locator('#m_msg-existing').waitFor({ state: 'attached' });
    assert.equal(await chat.page.locator('#chatTitle').textContent(), 'Test');
    assert.equal(await chat.page.locator('#sendBtn').isDisabled(), false, '消息显示后即可发送，不等模型列表');
    chat.release('/api/models');
    await chat.page.locator('#modelSelect option[value="test-model"]').waitFor({ state: 'attached' });
    assert.equal(await chat.page.locator('#modelSelect').inputValue(), 'test-model');
  } finally { await chat.close(); }
});

test('an existing last conversation is selected without creating another one', async () => {
  const existing = conv('conv-existing', '现在的窗口');
  const chat = await openChat({ conversations: [conv('conv-other', '别的窗口'), existing], lastConv: existing.id });
  try {
    await chat.page.locator('#m_msg-conv-existing').waitFor({ state: 'attached' });
    assert.equal(await chat.currentConv(), existing.id);
    assert.equal(await chat.page.locator('#chatTitle').textContent(), existing.title);
    assert.equal(chat.posts().length, 0);
  } finally { await chat.close(); }
});

test('a memory-library jump query is used once and then removed from the address', async () => {
  const conversations = [conv('conv-source', '原文对话'), conv('conv-later', '后来的对话')];
  const chat = await openChat({ conversations, lastConv: 'conv-later', search: '?conv=conv-source&msg=msg-42' });
  try {
    await chat.page.locator('#m_msg-42').waitFor({ state: 'attached' });
    assert.equal(await chat.currentConv(), 'conv-source');
    assert.ok(chat.requests.some(r => r.pathname === '/api/conversations/conv-source/messages-around/msg-42'));
    assert.equal(await chat.page.evaluate(() => location.pathname + location.search), '/chat');
    // 跳原文时不盖上桌面，直接看到原文对话
    assert.equal((await chat.startupFrame()).shown, false);

    await chat.page.reload();
    await chat.page.locator('#m_msg-conv-source').waitFor({ state: 'attached' });
    assert.equal(await chat.currentConv(), 'conv-source', '刷新后停在上次看过的对话');
    await chat.settle(); // 跳转是延时 100ms 触发的，等过这段时间再确认没有重复跳
    assert.equal(chat.requests.filter(r => r.pathname.includes('/messages-around/')).length, 1);
    assert.equal(await chat.page.evaluate(() => location.search), '');
  } finally { await chat.close(); }
});

test('bootstrap requests start together and slow annotations do not block message display', async () => {
  const startup = ['/api/models', '/api/worldbook', '/api/conversations'];
  const annotations = ['/api/heart-whispers/by-conv/existing', '/api/memories/by-conv/existing'];
  const chat = await openChat({
    conversations: [conv('existing', 'Test')], lastConv: 'existing', hold: [...startup, ...annotations],
  });
  try {
    for (const item of startup) await chat.whenHeld(item); // 三个请求同时在路上，互不等待
    for (const item of startup) chat.release(item);
    for (const item of annotations) await chat.whenHeld(item);
    const row = chat.page.locator('#m_msg-existing');
    await row.waitFor({ state: 'attached' });
    assert.equal(await chat.page.locator('#sendBtn').isDisabled(), false);
    await row.evaluate(element => { window.__rowBeforeAnnotations = element; });
    chat.release(annotations[0], [{ msg_id: 'msg-existing', content: '心里话' }]);
    chat.release(annotations[1], [{ msg_id: 'msg-existing', content: '记下的事' }]);
    await row.locator('.heart-whisper-hint').waitFor({ state: 'attached' });
    await row.locator('.memory-record-hint').waitFor({ state: 'attached' });
    assert.equal(await row.evaluate(element => element === window.__rowBeforeAnnotations), true,
      '附加信息只补小标记，不重画消息');
  } finally { await chat.close(); }
});

test('changeModel persists preferred model and newConversation uses it instead of current select value', async () => {
  const models = [{ key: 'ChatGPT-5.6-Sol', provider: 'siwc' }, { key: 'Codex-5.6-Sol', provider: 'codex_cli' }];
  const chat = await openChat({
    models, lastConv: 'old-conv',
    conversations: [conv('old-conv', 'Old', 'ChatGPT-5.6-Sol'), conv('other-conv', 'Other', 'ChatGPT-5.6-Sol')],
  });
  try {
    await chat.page.locator('#m_msg-old-conv').waitFor({ state: 'attached' });
    await chat.page.locator('#modelSelect option[value="Codex-5.6-Sol"]').waitFor({ state: 'attached' });
    await chat.page.evaluate(() => window.closeSubPage());
    await chat.page.locator('#modelSelect').selectOption('Codex-5.6-Sol', { force: true });
    await chat.page.waitForFunction(() => localStorage.getItem('aion_preferred_model') === 'Codex-5.6-Sol');
    assert.deepEqual(chat.requests.find(r => r.method === 'PUT')?.body, { model: 'Codex-5.6-Sol' });
    // 切到另一个旧模型对话：下拉框跟着显示旧模型，但新建对话仍用刚选的偏好
    await chat.page.locator('.conv-item[data-conv-id="other-conv"]').dispatchEvent('click');
    await chat.page.locator('#m_msg-other-conv').waitFor({ state: 'attached' });
    assert.equal(await chat.page.locator('#modelSelect').inputValue(), 'ChatGPT-5.6-Sol');
    await chat.page.locator('.sidebar-header button', { hasText: '新对话' }).dispatchEvent('click');
    await chat.page.locator('.conv-item[data-conv-id="conv-created"]').waitFor({ state: 'attached' });
    assert.equal(chat.posts()[0].body.model, 'Codex-5.6-Sol');
  } finally { await chat.close(); }
});

test('newConversation falls back to modelSelect value when preferred model is unavailable', async () => {
  const chat = await openChat({
    models: [{ key: 'ChatGPT-5.6-Sol', provider: 'siwc' }], lastConv: 'old-conv',
    conversations: [conv('old-conv', 'Old', 'ChatGPT-5.6-Sol')],
  });
  try {
    await chat.page.locator('#modelSelect option[value="ChatGPT-5.6-Sol"]').waitFor({ state: 'attached' });
    await chat.page.evaluate(() => localStorage.setItem('aion_preferred_model', 'Removed-Model'));
    await chat.page.locator('.sidebar-header button', { hasText: '新对话' }).dispatchEvent('click');
    await chat.page.locator('.conv-item[data-conv-id="conv-created"]').waitFor({ state: 'attached' });
    assert.equal(chat.posts()[0].body.model, 'ChatGPT-5.6-Sol');
  } finally { await chat.close(); }
});

test('desktop opens before a pending chat initialization and remains on initialization failure', async () => {
  const chat = await openChat({ hold: ['/api/conversations'] });
  try {
    await chat.whenHeld('/api/conversations');
    assert.deepEqual(await chat.startupFrame(), { shown: true, home: true, src: [`${ORIGIN}/`] });
    chat.release('/api/conversations', new Error('offline'));
    for (let i = 0; i < 100 && !chat.warnings.some(text => text.includes('initialization failed')); i++) {
      await chat.settle(20);
    }
    assert.ok(chat.warnings.some(text => text.includes('initialization failed')), chat.warnings.join('\n'));
    assert.deepEqual(await chat.startupFrame(), { shown: true, home: true, src: [`${ORIGIN}/`] });
    assert.equal(chat.posts().length, 0, '读会话失败时不能当成空库去新建');
  } finally { await chat.close(); }
});

test('HTML desktop shell supports navigation and native back before chat scripts load', async () => {
  const chat = await openChat({ hold: ['/static/chat.js'] });
  try {
    await chat.whenHeld('/static/chat.js');
    assert.deepEqual(await chat.startupFrame(), { shown: true, home: true, src: [`${ORIGIN}/`] });
    await chat.page.evaluate(() => window.openSubPage('/settings'));
    assert.deepEqual((await chat.startupFrame()).src, [`${ORIGIN}/settings`]);
    assert.equal(await chat.page.evaluate(() => window.__aionStartupPage), '/settings');
    assert.equal(await chat.page.evaluate(() => window.handleNativeBack()), 'handled');
    assert.deepEqual((await chat.startupFrame()).src, [`${ORIGIN}/`]);
    assert.equal(await chat.page.evaluate(() => window.handleNativeBack()), 'dialog');
    chat.release('/static/chat.js');
  } finally { await chat.close(); }
});

test('early shell lets a board close its paper before returning home', async () => {
  const board = `<main>留言板</main><script>
    let paperOpen = true;
    window.handleLoungeBoardBack = () => { if (!paperOpen) return false; paperOpen = false; return true; };
  </script>`;
  const chat = await openChat({
    search: '?page=%2Flounge-board', hold: ['/static/chat.js'],
    subpage: pathname => pathname === '/lounge-board' ? board : '<main>功能页</main>',
  });
  try {
    await chat.whenHeld('/static/chat.js');
    const boardFrame = chat.page.frameLocator('iframe[src$="/lounge-board"]').locator('main');
    await boardFrame.waitFor();
    assert.equal(await chat.page.evaluate(() => window.handleNativeBack()), 'handled');
    assert.deepEqual((await chat.startupFrame()).src, [`${ORIGIN}/lounge-board`], '先收起信纸，仍在留言板');
    assert.equal(await chat.page.evaluate(() => window.handleNativeBack()), 'handled');
    assert.deepEqual((await chat.startupFrame()).src, [`${ORIGIN}/`]);
    chat.release('/static/chat.js');
  } finally { await chat.close(); }
});

test('native feature launch keeps all later navigation inside the shell', async () => {
  const destination = '/chatroom?room=room%20%26%3F%23';
  const chat = await openChat({ search: '?page=' + encodeURIComponent(destination) });
  try {
    await chat.requested('/api/conversations');
    await chat.page.waitForFunction(() => typeof window.getCurrentConversationId === 'function');
    let frame = await chat.startupFrame();
    assert.equal(frame.shown, true);
    assert.equal(frame.home, false);
    assert.deepEqual(frame.src, [ORIGIN + destination]);
    // 从桌面再开别的功能，仍在同一套外壳里，返回键先回桌面再弹退出确认。
    for (const feature of ['/theater', '/settings', '/diary']) {
      await chat.page.evaluate(url => window.openSubPage(url), feature);
      await chat.page.waitForFunction(url => [...document.querySelectorAll('#subPageFrames iframe')]
        .some(f => f.style.display !== 'none' && f.src === url), ORIGIN + feature);
      frame = await chat.startupFrame();
      assert.equal(frame.home, false, feature);
      assert.equal(await chat.page.evaluate(() => window.handleNativeBack()), 'handled');
      assert.equal((await chat.startupFrame()).home, true);
      assert.equal(await chat.page.evaluate(() => window.handleNativeBack()), 'dialog');
    }
  } finally { await chat.close(); }
});

test('shell entry rejects external pages and recursive chat frames', async () => {
  // 外站地址带上路径：若漏了同源检查，会被拼成本站同名功能页打开。
  for (const target of ['https://external.invalid/settings', '/chat?page=%2Fchatroom']) {
    const chat = await openChat({ search: '?page=' + encodeURIComponent(target), hold: ['/static/chat.js'] });
    try {
      await chat.whenHeld('/static/chat.js');
      assert.deepEqual((await chat.startupFrame()).src, [`${ORIGIN}/`], target);
      chat.release('/static/chat.js');
    } finally { await chat.close(); }
  }
});

test('chat startup preserves a destination already chosen on the early desktop', async () => {
  for (const target of ['/settings', '/chat']) {
    const chat = await openChat({ conversations: [conv('existing', 'Test')], lastConv: 'existing',
      hold: ['/static/chat.js'] });
    try {
      await chat.whenHeld('/static/chat.js');
      // chat.js 还没到时，用户已经在桌面点开设置，或已经关掉桌面回到聊天。
      await chat.page.evaluate(url => url === '/chat' ? window.closeSubPage() : window.openSubPage(url), target);
      chat.release('/static/chat.js');
      await chat.page.locator('#m_msg-existing').waitFor({ state: 'attached' });
      const frame = await chat.startupFrame();
      if (target === '/chat') assert.equal(frame.shown, false);
      else assert.deepEqual([frame.shown, frame.src], [true, [ORIGIN + target]]);
    } finally { await chat.close(); }
  }
});

test('实验窗补读最新页、按 ID 去重，断线期间的普通消息和寄信提示都能恢复', async () => {
  const rows = Array.from({ length: 207 }, (_, i) => message('lab1', 'history' + i));
  const sockets = [];
  const chat = await openChat({
    conversations: [conv('existing', 'Test')], search: '?openLabWindow=lab1',
    labMessages: rows, onSocket: socket => sockets.push(socket),
  });
  const page = chat.page;
  const byId = id => page.locator(`[data-plab-msg-id="${id}"]`);
  try {
    await byId('history206').waitFor();
    assert.equal((await chat.startupFrame()).shown, false, '从信箱进入实验窗不能被首页遮挡');
    assert.equal(await byId('history0').count(), 0);
    await page.locator('[data-plab-earlier]').click();
    await byId('history0').waitFor({ state: 'attached' });
    assert.equal(await page.locator('[data-plab-msg-id]').count(), 207);
    const notice = {
      id: 'letter', role: 'system', content: '已寄出',
      attachments: [{ type: 'future_letter_sealed', href: '/future-letters' }],
    };
    for (let i = 0; i < 200 && !sockets.length; i++) await new Promise(resolve => setTimeout(resolve, 10));
    assert.equal(sockets.length, 1);
    await sockets[0].close();
    rows.push(message('lab1', 'offline'), notice);
    await byId('offline').waitFor({ state: 'attached', timeout: 8000 });
    const link = byId('letter').locator('a');
    await link.waitFor();
    assert.equal(sockets.length, 2);
    sockets[1].send(JSON.stringify({ type: 'persona_lab_notice', window_id: 'lab1', message: notice }));
    await chat.settle();
    assert.equal(await byId('letter').count(), 1);
    assert.equal(await byId('history0').count(), 1);
    await link.click();
    assert.ok((await chat.startupFrame()).src.some(url => url.endsWith('/future-letters')));
  } finally { await chat.close(); }
});

test('正式页面随模型切换档位，保留旧值并区分模型默认和关闭推理', async () => {
  const models = [
    {key:'original', provider:'codex_cli', effort_capability:{
      state:'supported', supported_efforts:['low','max'], configurable_efforts:['low','max'],
    }},
    {key:'other', provider:'deepseek', effort_capability:{
      state:'supported', supported_efforts:['none','high'], configurable_efforts:['none','high'],
    }},
  ];
  const original = {...conv('effort-fixture', 'Test', 'original'), reasoning_effort_explicit:'max'};
  const chat = await openChat({
    conversations:[original], lastConv:original.id, models,
    intercept(method, pathname, body) {
      if (method === 'PUT' && pathname === '/api/conversations/' + original.id && body.model) original.model = body.model;
      if (method === 'PUT' && pathname === '/api/settings/siwc_reasoning_effort') {
        original.reasoning_effort_explicit = body.reasoning_effort;
        return {ok:true};
      }
    },
  });
  try {
    const page = chat.page;
    const effort = page.locator('#siwcEffortSelect');
    await page.waitForFunction(() => document.querySelector('#siwcEffortSelect')?.value === 'max');
    await page.locator('#modelSelect').selectOption('other', {force:true});
    await page.waitForFunction(() => document.querySelector('#siwcEffortSelect')?.dataset.effortIncompatible === '1');
    assert.equal(await effort.inputValue(), 'max');
    assert.equal(await effort.locator('option[value=none]').count(), 1);
    assert.equal(await effort.locator('option[value=""]').count(), 1);
    await page.locator('#modelSelect').selectOption('original', {force:true});
    await page.waitForFunction(() => document.querySelector('#siwcEffortSelect')?.dataset.effortIncompatible === '0');
    assert.equal(await effort.inputValue(), 'max');
    await effort.selectOption('', {force:true});
    await chat.requested('/api/settings/siwc_reasoning_effort');
    assert.equal(original.reasoning_effort_explicit, '');
    await page.reload();
    await page.waitForFunction(() => document.querySelector('#siwcEffortSelect option[value=inherit]'));
    assert.equal(await effort.inputValue(), '');
  } finally {
    await chat.close();
  }
});
