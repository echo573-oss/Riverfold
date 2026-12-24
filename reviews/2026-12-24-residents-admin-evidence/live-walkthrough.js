// 隔离核验台（live-harness.py）上的真实页面走查：设置页“居民”卡片 + 聊天室私聊/群聊入口。
// 截图存到 RA_SHOTS（默认系统临时目录下的 ra-shots）。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_PATH || 'playwright');

const BASE = `http://127.0.0.1:${process.env.RA_PORT || 18931}`;
const SHOTS = process.env.RA_SHOTS || path.join(os.tmpdir(), 'ra-shots');
const AVATAR = path.resolve(__dirname, '..', '..', 'public', 'UserIcon.png');
fs.mkdirSync(SHOTS, { recursive: true });
const leaks = [];

async function newPage(browser, width, theme) {
  const context = await browser.newContext({ viewport: { width, height: width < 600 ? 844 : 900 }, deviceScaleFactor: 1 });
  await context.addInitScript(t => localStorage.setItem('aion_chat_theme', t), theme);
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  page.on('response', async response => {
    if (!response.url().startsWith(BASE + '/api/')) return;
    try {
      const text = await response.text();
      if (/sk-harness/.test(text) && !response.url().endsWith('/api/settings')) leaks.push(response.url());
    } catch (_) {}
  });
  page.on('pageerror', error => console.log('PAGEERROR', width, error.message));
  return page;
}

async function openCard(page) {
  await page.goto(`${BASE}/settings`);
  const card = page.locator('#residentAdminSettings');
  await card.locator('summary').click();
  await page.waitForFunction(() => document.querySelector('#residentAdminList')?.children.length > 0);
  await card.scrollIntoViewIfNeeded();
  return card;
}

async function noOverflow(page, label) {
  const { sw, iw } = await page.evaluate(() => ({ sw: document.documentElement.scrollWidth, iw: window.innerWidth }));
  assert.ok(sw <= iw + 1, `${label} 横向溢出 ${sw} > ${iw}`);
}

async function shot(page, name, target) {
  const file = path.join(SHOTS, `${name}.png`);
  if (target) await target.screenshot({ path: file });
  else await page.screenshot({ path: file, fullPage: false });
  console.log('SHOT', file);
}

async function register(card, page, { name, persona, route, tryRoute, shotName }) {
  await card.locator('#residentAdminAdd').click();
  const draft = card.locator('.resident-card.is-draft');
  await draft.locator('input[type=text]').fill(name);
  await draft.locator('select').selectOption(tryRoute || route);
  await draft.locator('textarea').fill(persona);
  await draft.getByRole('button', { name: '测试线路' }).click();
  const status = draft.locator('.field.full .hint[role=status]');
  await page.waitForFunction(el => el && el.textContent && !/正在/.test(el.textContent), await status.elementHandle(), { timeout: 40000 });
  const message = await status.innerText();
  console.log('ROUTE-TEST', name, tryRoute || route, '=>', message);
  assert.doesNotMatch(message, /sk-harness/);
  if (shotName) await shot(page, shotName, draft);
  if (tryRoute) {
    assert.match(message, /线路出错|没有回应/);
    await draft.locator('select').selectOption(route);
    await draft.getByRole('button', { name: '测试线路' }).click();
    await page.waitForFunction(el => /线路通了/.test(el.textContent), await status.elementHandle(), { timeout: 40000 });
  } else {
    assert.match(message, /线路通了/);
  }
  await draft.getByRole('button', { name: '登记' }).click();
  const row = card.locator('.resident-card').filter({ hasText: name }).first();
  await row.getByRole('button', { name: '入住' }).waitFor();
  await row.getByRole('button', { name: '入住' }).click();
  await page.waitForFunction(n => [...document.querySelectorAll('.resident-card .route-title')]
    .some(el => el.textContent === n && el.parentElement.textContent.includes('在住')), name);
  return row;
}

(async () => {
  const browser = await chromium.launch({ headless: true, channel: 'chrome' });
  try {
    // ① 桌面·夜间：新增两位居民，配置人格与线路，测试线路，入住。
    let page = await newPage(browser, 1280, 'dark');
    let card = await openCard(page);
    await shot(page, '01-desktop-dark-empty', card);
    await register(card, page, { name: '晚晴', persona: '晚晴：在阳台种花的邻居，说话慢慢的，爱讲植物。', route: '本机假线路·小模型',
      shotName: '02-desktop-dark-draft-route-ok' });
    await register(card, page, { name: '青禾', persona: '青禾：楼下的棋友，话不多，喜欢下围棋。', route: '本机假线路·小模型',
      tryRoute: '断开的线路·测试', shotName: '03-desktop-dark-route-error' });
    // 换头像：沿用皮肤头像槽，按居民 ID 存。
    const wanCard = card.locator('.resident-card').filter({ hasText: '晚晴' }).first();
    if (!(await wanCard.locator('.route-body').count())) await wanCard.locator('.resident-head').click();
    await wanCard.locator('input[type=file]').setInputFiles(AVATAR);
    await page.waitForFunction(() => [...document.querySelectorAll('.resident-card .resident-head .resident-avatar')]
      .some(img => img.src.includes('/api/themes/')));
    await shot(page, '04-desktop-dark-two-residents', card);
    await noOverflow(page, '设置页桌面');
    const overview = await (await page.request.get(`${BASE}/api/residents`)).json();
    const ids = Object.fromEntries(overview.residents.map(r => [r.name, r.id]));
    console.log('IDS', JSON.stringify(ids));

    // ② 聊天室：“+ 私聊”列出两位，开晚晴的单聊并收到回复。
    const chat = await newPage(browser, 1280, 'dark');
    await chat.goto(`${BASE}/chatroom`);
    await chat.waitForFunction(() => typeof createRoom === 'function' && Array.isArray(rooms));
    await chat.evaluate(() => createRoom('connor_1v1'));
    const sheet = chat.locator('.image-save-menu-overlay .image-save-menu');
    await sheet.waitFor();
    const choices = await sheet.locator('button').allInnerTexts();
    console.log('DIRECT-CHOICES', JSON.stringify(choices));
    assert.deepEqual(choices, ['和 Lumi 私聊', '和 晚晴 私聊', '和 青禾 私聊', '取消']);
    await shot(chat, '05-chatroom-direct-picker');
    await sheet.locator('button').filter({ hasText: '和 晚晴 私聊' }).click();
    await chat.waitForFunction(() => currentRoom?.type === 'connor_1v1' && (currentRoom.members || []).some(m => m.name === '晚晴'));
    await chat.locator('#input').fill('今天的花开了吗？');
    await chat.locator('#sendBtn').click();
    await chat.waitForFunction(() => /（晚晴）收到啦/.test(document.querySelector('#messages').innerText), null, { timeout: 30000 });
    await chat.waitForTimeout(800);
    await shot(chat, '06-chatroom-direct-reply');

    const wanRoom = await chat.evaluate(() => currentRoom.id);

    // ③ 群聊：新建群聊，核验台把两位放进来（产品还没有入房入口），按名字点名。
    const group = await (await chat.request.post(`${BASE}/api/chatroom/rooms`, { data: { title: '周末圆桌', type: 'group' } })).json();
    for (const id of Object.values(ids)) {
      const joined = await chat.request.post(`${BASE}/harness/join`, { data: { room_id: group.id, member: id } });
      assert.equal(joined.status(), 200);
    }
    await chat.evaluate(async id => { await loadRooms(); await selectRoom(id); }, group.id);
    await chat.locator('#input').fill('@青禾 晚上下一盘？');
    await chat.locator('#sendBtn').click();
    await chat.waitForFunction(() => /（青禾）收到啦/.test(document.querySelector('#messages').innerText), null, { timeout: 30000 });
    await chat.waitForTimeout(800);
    await shot(chat, '07-chatroom-group-mention');

    // ④ 改名、换线路（换回同一条也算一次保存）、停用。
    await page.reload();
    card = await openCard(page);
    const wan = card.locator('.resident-card').filter({ hasText: '晚晴' }).first();
    if (!(await wan.locator('.route-body').count())) await wan.locator('.resident-head').click();
    await wan.locator('input[type=text]').fill('晚晴花匠');
    await wan.getByRole('button', { name: '保存' }).click();
    await page.waitForFunction(() => [...document.querySelectorAll('.resident-card .route-title')].some(el => el.textContent === '晚晴花匠'));
    const renamed = card.locator('.resident-card').filter({ hasText: '晚晴花匠' }).first();
    if (!(await renamed.locator('.route-body').count())) await renamed.locator('.resident-head').click();
    await renamed.getByRole('button', { name: '停用' }).click();
    await page.waitForFunction(() => [...document.querySelectorAll('.resident-card.is-away .route-title')].some(el => el.textContent === '晚晴花匠'));
    await shot(page, '08-desktop-dark-renamed-away', card);

    // ⑤ 停用后：单聊记录还在、名字已更新，发送被明确拒绝；“+ 私聊”里不再列出。
    await chat.evaluate(async id => { await loadRooms(); await selectRoom(id); }, wanRoom);
    await chat.waitForFunction(() => /（晚晴）收到啦/.test(document.querySelector('#messages').innerText));
    await chat.locator('#input').fill('还在吗？');
    await chat.locator('#sendBtn').click();
    await chat.waitForFunction(() => /已停用/.test(document.body.innerText), null, { timeout: 10000 });
    await chat.waitForTimeout(400);
    await shot(chat, '09-chatroom-direct-away-refused');
    const after = await (await chat.request.get(`${BASE}/api/chatroom/rooms/${wanRoom}/messages?limit=50`)).json();
    console.log('DM-AFTER-AWAY', JSON.stringify(after.map(m => [m.sender === ids['晚晴'] ? 'wan' : m.sender, m.content])));
    const away = await (await chat.request.get(`${BASE}/api/chatroom/residents`)).json();
    assert.ok(!away.some(r => r.id === ids['晚晴']));

    // ⑥ 重新入住：同一个单聊接着聊。
    await page.reload();
    card = await openCard(page);
    const back = card.locator('.resident-card').filter({ hasText: '晚晴花匠' }).first();
    if (!(await back.locator('.route-body').count())) await back.locator('.resident-head').click();
    await back.getByRole('button', { name: '入住' }).click();
    await page.waitForFunction(() => [...document.querySelectorAll('.resident-card:not(.is-away) .route-title')].some(el => el.textContent === '晚晴花匠'));
    await chat.evaluate(async id => { await loadRooms(); await selectRoom(id); }, wanRoom);
    await chat.locator('#input').fill('欢迎回来');
    await chat.locator('#sendBtn').click();
    await chat.waitForFunction(() => (document.querySelector('#messages').innerText.match(/（晚晴）收到啦/g) || []).length >= 2, null, { timeout: 30000 });
    const names = await chat.evaluate(() => [...document.querySelectorAll('#messages .message-row.resident .sender-label')].map(el => el.textContent));
    console.log('DM-NAMES', JSON.stringify(names));
    await shot(chat, '10-chatroom-direct-back');
    await page.close(); await chat.close();

    // ⑦ 手机·白天：卡片展开、无横向溢出。
    page = await newPage(browser, 390, 'light');
    card = await openCard(page);
    const qing = card.locator('.resident-card').filter({ hasText: '青禾' }).first();
    if (!(await qing.locator('.route-body').count())) await qing.locator('.resident-head').click();

    await noOverflow(page, '设置页手机');
    const hit = await card.getByRole('button', { name: '测试线路' }).first().boundingBox();
    assert.ok(hit.height >= 44, `测试线路热区 ${hit.height}`);
    await shot(page, '11-mobile-light-card', card);
    const mobileChat = await newPage(browser, 390, 'light');
    await mobileChat.goto(`${BASE}/chatroom`);
    await mobileChat.waitForFunction(() => typeof createRoom === 'function' && Array.isArray(rooms) && rooms.length > 0);
    await mobileChat.evaluate(() => createRoom('connor_1v1'));
    await mobileChat.locator('.image-save-menu-overlay .image-save-menu').waitFor();
    await shot(mobileChat, '12-mobile-light-direct-picker');
    await noOverflow(mobileChat, '聊天室手机');
    console.log('LEAKS', JSON.stringify(leaks));
    assert.deepEqual(leaks, []);
    console.log('E2E OK');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error('E2E FAIL', error); process.exit(1); });
