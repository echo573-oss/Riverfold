'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const crypto = require('node:crypto');
const { chromium } = require('playwright');

const STATIC = path.join(__dirname, 'static');
const read = name => fs.readFileSync(path.join(STATIC, name), 'utf8');

test('手账入口配置沿用交接基准，且正式页不带预览件', () => {
  const plan = JSON.parse(read('journal-plan.json'));
  assert.deepEqual(plan.space, [852, 1846]);
  assert.equal(plan.targets.length, 11);
  const ids = plan.targets.map(t => t.id).sort();
  assert.deepEqual(ids, ['circulate', 'contents', 'ink', 'key', 'lan', 'letter', 'lumi', 'pen', 'river', 'us', 'washi']);

  const digest = crypto.createHash('sha256').update(fs.readFileSync(path.join(STATIC, 'journal-assets/journal-blank.png'))).digest('hex').toUpperCase();
  assert.equal(digest, plan.source.sha256, '母图必须与交接基准一致');

  const rect = id => plan.targets.find(t => t.id === id).rect;
  assert.deepEqual(rect('washi'), [26, 822, 210, 904], '家庭动态只盖胶带');
  assert.deepEqual(rect('river'), [528, 1222, 630, 1254], '河只盖船与系船桩');
  for (const t of plan.targets) {
    const [l, top, r, bottom] = t.rect;
    assert.ok(l >= 0 && top >= 0 && r <= plan.space[0] && bottom <= plan.space[1], `${t.id} 超出母图`);
    assert.ok(r > l && bottom > top, `${t.id} 矩形无效`);
    assert.ok(t.route.startsWith('/') || t.route === 'prototype:directory', `${t.id} 路由形态不对`);
  }
  assert.equal(plan.targets.find(t => t.id === 'contents').route, 'prototype:directory');

  const html = read('journal.html');
  assert.doesNotMatch(html, /check-zones/, '正式页不带热区校对按钮');
  assert.doesNotMatch(html, /entry-name/, '正式页不带预览名称页');
  assert.match(html, /journal-creative\/active\.js/);
  assert.match(html, /\/static\/journal\.js\?v=/);
  assert.match(html, /\/static\/journal\.css\?v=/);
  assert.match(html, /\/static\/home-apps\.js\?v=/);
  assert.match(html, /\/static\/home-popups\.css\?v=/);
  assert.match(html, /\/static\/home-popups\.js\?v=/);
  assert.match(html, /<body[^>]*data-home-popups="enabled"/);

  const js = read('journal.js');
  assert.match(js, /openSubPageFrom/);
  assert.match(js, /openChatFromSubPage/);
  assert.match(js, /prototype:directory/);
  assert.doesNotMatch(js, /badge-dot/, '未读不加红点');

  const home = read('home.html');
  assert.match(home, /\/static\/home-apps\.js\?v=/);
  assert.match(home, /const APPS = window\.AION_HOME_APPS/);
  assert.doesNotMatch(home, /const APPS = \[/, '应用清单只保留一份');
  assert.match(home, /openApp\('\/static\/journal\.html'\)/);

  const apps = read('home-apps.js');
  assert.match(apps, /window\.AION_HOME_APPS = \[/);
  assert.ok(apps.split('\n').filter(line => line.includes('{ id:')).length >= 40, '目录要覆盖完整应用清单');
});

test('父壳记住来源页：返回回到书页，深层跳转与显式回主页不受影响', () => {
  const source = read('chat.js');
  const pick = pattern => {
    const match = source.match(pattern);
    assert.ok(match, `chat.js 里找不到 ${pattern}`);
    return match[0];
  };
  const code = [
    pick(/function subPagePath\(url\) \{[\s\S]*?\r?\n\}/),
    pick(/let _subPageReturnTo = ''[\s\S]*?(?=\r?\nfunction getSubPageFrame\()/),
    pick(/function navigateToHome\(\) \{[\s\S]*?\r?\n\}/),
    pick(/function closeSubPageFromHeader\(\) \{[\s\S]*?\r?\n\}/),
  ].join('\n');

  const calls = [];
  const sandbox = {
    console,
    location: { origin: 'http://shell.test' },
    currentSubPage: null,
    openSubPage(url) { calls.push(['open', url]); sandbox.currentSubPage = url; },
    closeSubPage() { calls.push(['close']); sandbox.currentSubPage = null; },
    returnFromToyControls() { calls.push(['toy']); },
  };
  vm.createContext(sandbox);
  vm.runInContext(code, sandbox);
  const JOURNAL = '/static/journal.html';
  const last = () => calls[calls.length - 1];

  sandbox.openSubPageFrom(JOURNAL, '/river');
  assert.deepEqual(last(), ['open', '/river']);
  sandbox.navigateToHome();
  assert.deepEqual(last(), ['open', JOURNAL], '从书页打开的页面，返回回到书页');
  sandbox.navigateToHome();
  assert.deepEqual(last(), ['open', '/'], '提示只用一次，之后回到原有行为');

  calls.length = 0;
  sandbox.openSubPageFrom(JOURNAL, '/river');
  sandbox.openSubPage('/river/deeper');
  sandbox.navigateToHome();
  assert.deepEqual(last(), ['open', '/'], '继续往里跳后不再强行回书页');

  calls.length = 0;
  sandbox.openSubPageFrom(JOURNAL, '/river');
  sandbox.openSubPage('/');
  sandbox.navigateToHome();
  assert.deepEqual(last(), ['open', '/'], '显式回主页后提示作废');

  calls.length = 0;
  sandbox.openChatFromSubPage(JOURNAL);
  assert.deepEqual(last(), ['close'], '主私聊关掉浮层回到聊天页');
  sandbox.navigateToHome();
  assert.deepEqual(last(), ['open', JOURNAL], '从聊天页返回回到书页');

  calls.length = 0;
  sandbox.openSubPageFrom(JOURNAL, '/river');
  sandbox.closeSubPageFromHeader();
  assert.deepEqual(last(), ['open', JOURNAL], '顶栏关闭也回到书页');

  calls.length = 0;
  sandbox.currentSubPage = '/toys/svakom';
  sandbox.closeSubPageFromHeader();
  assert.deepEqual(last(), ['toy'], '密语时刻的返回逻辑不受影响');
});

test('主页样式：手机默认书页、电脑默认旧主页，手动选择优先，?classic=1 可临时回旧主页', async () => {
  assert.match(read('home.html'), /home-style\.js\?v=/);
  assert.match(read('home.html'), /AION_HOME_STYLE\.resolve\(\) === 'journal'/);
  assert.match(read('settings.html'), /home-style\.js\?v=/);
  assert.match(read('home-style.js'), /aion_home_style_v1/);
  assert.match(read('home-style.js'), /AionChatApp/);
  assert.match(read('home.html'), /get\('classic'\) !== '1'/);
  assert.match(read('home.html'), /location\.replace\('\/static\/journal\.html'\)/);
  assert.match(read('settings.html'), /id="homeStyleSelect"/);
  assert.match(read('settings.html'), /const HOME_STYLE_KEY = 'aion_home_style_v1'/);
  assert.match(read('settings.html'), /function applyHomeStyle\(\)/);
  assert.match(read('journal.js'), /const OLD_HOME = '\/\?classic=1'/);

  const browser = await chromium.launch({ headless: true, channel: 'chrome' });
  try {
    const typeOf = name => name.endsWith('.js') ? 'text/javascript'
      : name.endsWith('.css') ? 'text/css'
      : name.endsWith('.json') ? 'application/json'
      : name.endsWith('.svg') ? 'image/svg+xml'
      : name.endsWith('.png') ? 'image/png'
      : name.endsWith('.webp') ? 'image/webp'
      : name.endsWith('.jpg') ? 'image/jpeg' : 'text/html';
    const route = async r => {
      const url = new URL(r.request().url());
      const p = decodeURIComponent(url.pathname);
      if (p.startsWith('/api/')) return r.fulfill({ contentType: 'application/json', body: '{}' });
      if (p === '/' || p === '/static/home.html') return r.fulfill({ path: path.join(STATIC, 'home.html'), contentType: 'text/html' });
      if (p.startsWith('/static/') || p.startsWith('/public/')) {
        const base = p.startsWith('/static/') ? STATIC : path.join(__dirname, '..', 'public');
        const file = path.join(base, p.replace(/^\/(static|public)\//, ''));
        if (fs.existsSync(file) && fs.statSync(file).isFile()) return r.fulfill({ path: file, contentType: typeOf(file) });
      }
      return r.fulfill({ status: 404, body: '' });
    };

    const MOBILE_UA = 'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36';
    const APP_UA = MOBILE_UA + ' AionChatApp';
    const open = async (style, ua) => {
      const page = await browser.newPage({ viewport: { width: 360, height: 780 }, userAgent: ua });
      await page.route('http://style.test/**', route);
      if (style) await page.addInitScript(value => localStorage.setItem('aion_home_style_v1', value), style);
      return page;
    };

    let page = await open('', undefined);
    await page.goto('http://style.test/');
    await page.waitForLoadState('domcontentloaded');
    assert.equal(new URL(page.url()).pathname, '/', '电脑没选过时仍是原来的主页');
    await page.close();

    page = await open('', MOBILE_UA);
    await page.goto('http://style.test/');
    await page.waitForURL(/\/static\/journal\.html/, { timeout: 15000 });
    await page.locator('.hot').first().waitFor();
    assert.equal(await page.locator('.hot').count(), 13, '手机没选过时默认书页');
    await page.close();

    page = await open('', APP_UA);
    await page.goto('http://style.test/');
    await page.waitForURL(/\/static\/journal\.html/, { timeout: 15000 });
    await page.close();

    page = await open('classic', MOBILE_UA);
    await page.goto('http://style.test/');
    await page.waitForLoadState('domcontentloaded');
    assert.equal(new URL(page.url()).pathname, '/', '手机手动选过原来的主页就听手动选的');
    await page.close();

    page = await open('journal', undefined);
    await page.goto('http://style.test/');
    await page.waitForURL(/\/static\/journal\.html/, { timeout: 15000 });
    await page.locator('.hot').first().waitFor();
    assert.equal(await page.locator('.hot').count(), 13, '电脑手动选手账后也换书页');
    await page.close();

    page = await open('journal', undefined);
    await page.goto('http://style.test/?classic=1');
    await page.waitForLoadState('domcontentloaded');
    assert.equal(new URL(page.url()).pathname, '/', '?classic=1 临时看原来的主页');
    await page.close();

    page = await open('', MOBILE_UA);
    await page.goto('http://style.test/?classic=1');
    await page.waitForLoadState('domcontentloaded');
    assert.equal(new URL(page.url()).pathname, '/', '手机默认书页时 ?classic=1 也能临时看旧主页');
    await page.close();
  } finally {
    await browser.close();
  }
});

test('书页在父壳里按稳定 ID 走真实导航，目录覆盖完整清单，信笺随未读数显示纸角', async () => {
  const browser = await chromium.launch({ headless: true, channel: 'chrome' });
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 780 }, hasTouch: true, isMobile: true });
    const json = body => ({ contentType: 'application/json', body: JSON.stringify(body) });
    const typeOf = name => name.endsWith('.js') ? 'text/javascript'
      : name.endsWith('.css') ? 'text/css'
      : name.endsWith('.json') ? 'application/json'
      : name.endsWith('.svg') ? 'image/svg+xml'
      : name.endsWith('.png') ? 'image/png'
      : name.endsWith('.webp') ? 'image/webp'
      : name.endsWith('.jpg') ? 'image/jpeg' : 'text/html';
    let mailboxCount = 2;
    let roomsUnread = false;
    const searchCalls = [];
    await page.route('http://journal.test/**', async route => {
      const url = new URL(route.request().url());
      const p = decodeURIComponent(url.pathname);
      if (p === '/shell') {
        return route.fulfill({ contentType: 'text/html', body: `<!doctype html><meta charset="utf-8">
          <iframe id="f" src="/static/journal.html" style="width:390px;height:780px;border:0"></iframe>
          <script>
          window.calls = [];
          window.openSubPageFrom = (from, to) => calls.push(['from', from, to]);
          window.openChatFromSubPage = from => calls.push(['chat', from]);
          window.openSubPage = to => calls.push(['open', to]);
          window.closeSubPage = () => calls.push(['close']);
          </script>` });
      }
      if (p === '/api/moments/unread') return route.fulfill(json({ has_unread: true }));
      if (p === '/api/rooms/unread') return route.fulfill(json({ has_unread: roomsUnread }));
      if (p === '/api/memory-library/mailbox/unread') return route.fulfill(json({ count: mailboxCount }));
      if (p === '/api/search/messages') {
        const source = url.searchParams.get('source') || 'all';
        searchCalls.push({ q: url.searchParams.get('q'), source });
        const allItems = [
          { source: 'aion_private', source_label: '岚私聊', target_title: '岚', speaker_name: '岚', content: '今天的手账好看', created_at: 1796390000, url: '/chat?conv=1' },
          { source: 'connor_private', source_label: 'Lumi私聊', target_title: 'Lumi 私聊', speaker_name: 'Lumi', content: 'Lumi 也看了手账', created_at: 1796390100, url: '/chatroom?view=lumi&room=r1' },
          { source: 'group', source_label: '群聊', target_title: '小家群聊', speaker_name: '你', content: '群里聊聊手账', created_at: 1796390200, url: '/chatroom?room=r2' },
        ];
        const items = source === 'all' ? allItems : allItems.filter(item => item.source === source);
        return route.fulfill(json({ items, source, names: { aion: '岚', connor: 'Lumi' } }));
      }
      if (p === '/api/themes/active') return route.fulfill(json({ id: 'default-starlight', backgrounds: {}, avatars: {}, icons: {} }));
      if (p.startsWith('/api/')) return route.fulfill(json({}));
      if (p.startsWith('/static/') || p.startsWith('/public/')) {
        const base = p.startsWith('/static/') ? STATIC : path.join(__dirname, '..', 'public');
        const file = path.join(base, p.replace(/^\/(static|public)\//, ''));
        if (fs.existsSync(file) && fs.statSync(file).isFile()) return route.fulfill({ path: file, contentType: typeOf(file) });
        return route.fulfill({ status: 404, body: '' });
      }
      return route.fulfill({ status: 404, body: '' });
    });

    // 作品页可以访问，但独立图片请求全部失败时，原图仍必须能解码。
    await page.route('**/paper-flight/assets/**', route => route.abort());
    await page.goto('http://journal.test/shell');
    const frame = page.frameLocator('#f');
    const art = frame.frameLocator('iframe.work').locator('body > div');
    assert.deepEqual(await art.evaluate(async el => {
      const url = getComputedStyle(el).backgroundImage.slice(5, -2);
      const img = new Image();
      img.src = url;
      await img.decode();
      return [url.startsWith('data:image/png;base64,'), img.naturalWidth, img.naturalHeight];
    }), [true, 560, 464]);
    await frame.locator('.hot').first().waitFor();
    const calls = () => page.evaluate(() => window.calls);
    const shape = await frame.locator('body').evaluate(() => ({
      hot: [...document.querySelectorAll('.hot')].map(b => ({ id: b.dataset.targetId, label: b.getAttribute('aria-label'), w: b.getBoundingClientRect().width, h: b.getBoundingClientRect().height })),
      dots: document.querySelectorAll('.badge-dot').length,
      works: document.querySelectorAll('iframe.work').length,
      preview: !!document.querySelector('#check-zones, #entry-name'),
    }));
    assert.equal(shape.hot.length, 13);
    assert.equal(shape.dots, 0, '未读不画红点');
    const active = await frame.locator('body').evaluate(() => Boolean(window.JOURNAL_ARTWORK));
    assert.equal(shape.works, Number(active), '有作品时只挂一层，清空即恢复空白');
    assert.equal(shape.preview, false, '正式页不带预览件');
    for (const h of shape.hot) assert.ok(h.w >= 43.9 && h.h >= 43.9, `${h.id} 触控下限不足`);

    const label = id => shape.hot.find(h => h.id === id).label;
    assert.equal(label('circulate'), '传阅栏，有未读消息');
    assert.equal(label('letter'), '记忆信笺，有未读消息');
    assert.equal(label('pen'), '私人页');

    const heart = frame.locator('.journal-pen-heart');
    assert.equal(await heart.isVisible(), false);
    roomsUnread = true;
    await heart.evaluate(() => window.dispatchEvent(new Event('focus')));
    await heart.waitFor({ state: 'visible' });
    assert.ok(await heart.evaluate(async img => { await img.decode(); return img.naturalWidth > 0; }));
    await frame.locator('#go-pen').click();
    assert.deepEqual((await calls()).at(-1), ['from', '/static/journal.html', '/rooms']);
    assert.equal(await heart.isVisible(), true, '仅进入私人页不代替已读确认');
    roomsUnread = false;
    await heart.evaluate(() => window.dispatchEvent(new Event('focus')));
    await heart.waitFor({ state: 'hidden' });

    const flap = frame.locator('.journal-envelope');
    await flap.waitFor({ state: 'visible' });
    assert.equal(await flap.evaluate(async img => { await img.decode(); return img.naturalWidth; }), 64);
    await frame.locator('#go-letter').click();
    assert.deepEqual((await calls()).at(-1), ['from', '/static/journal.html', '/memory-mailbox']);
    assert.equal(await flap.isVisible(), true, '点入口不代替签收');
    for (const count of [0, 1]) {
      mailboxCount = count;
      await flap.evaluate(() => window.dispatchEvent(new Event('focus')));
      await flap.waitFor({ state: count ? 'visible' : 'hidden' });
    }

    await frame.locator('#go-daybook').click();
    assert.deepEqual((await calls()).at(-1), ['from', '/static/journal.html', '/static/daybook.html']);
    await frame.locator('#go-paper-flight-study').click();
    assert.deepEqual((await calls()).at(-1), ['from', '/static/journal.html', '/study']);

    await frame.locator('#go-river').click();
    assert.deepEqual((await calls()).at(-1), ['from', '/static/journal.html', '/river']);
    await frame.locator('#go-lan').click();
    assert.deepEqual((await calls()).at(-1), ['chat', '/static/journal.html']);
    await frame.locator('#go-us').click();
    assert.deepEqual((await calls()).at(-1), ['from', '/static/journal.html', '/chatroom']);
    await frame.locator('#go-lumi').click();
    assert.deepEqual((await calls()).at(-1), ['from', '/static/journal.html', '/chatroom?view=lumi']);

    await frame.locator('#go-contents').click();
    await frame.locator('#journalDirectory').waitFor({ state: 'visible' });
    const plan = JSON.parse(read('journal-plan.json'));
    const apps = await frame.locator('body').evaluate(() => window.AION_HOME_APPS);
    const artwork = frame.locator('.tide');
    await artwork.locator('img').evaluate(img => img.decode());
    const tap = async (id, x, y) => {
      await artwork.locator('[data-app-id="' + id + '"]').scrollIntoViewIfNeeded();
      const rect = await artwork.boundingBox();
      await page.touchscreen.tap(rect.x + x * rect.width / 863, rect.y + y * rect.height / 1823);
    };
    const points = {
      'memory-nebula': [734, 47], album: [508, 175], 'voice-favorites': [724, 578],
      memory: [43, 306], worldbook: [195, 278], 'music-box': [113, 554],
      'music-station': [92, 665], 'song-library': [332, 629], theater: [192, 742],
      playground: [211, 981], wishes: [28, 964],
      alarm: [748, 988], 'memory-mailbox': [86, 1270], 'future-letters': [350, 1206],
      gift: [128, 1696], 'app-storage': [736, 1729],
    };
    for (const [id, point] of Object.entries(points)) {
      await tap(id, ...point);
      if (id !== 'app-storage') {
        assert.deepEqual((await calls()).at(-1), ['from', '/static/journal.html', apps.find(a => a.id === id).url], id);
      }
    }
    assert.ok(await frame.locator('.pouch').isVisible());
    const ids = await frame.locator('.dir-item').evaluateAll(items => items.map(b => b.dataset.appId));
    for (const app of apps) {
      const visible = !['/study', '/static/daybook.html'].includes(app.url) && !(app.id in points) && !plan.targets.some(t => t.route === app.url);
      assert.equal(ids.includes(app.id), visible, app.id);
      if (app.board) assert.ok(ids.includes(app.board.url.slice(1)));
    }
    assert.equal(new Set(ids).size, ids.length);
    assert.ok(await frame.locator('.dir-item').evaluateAll(items => items.every(item =>
      item.lastElementChild.getBoundingClientRect().bottom <= item.getBoundingClientRect().bottom
    )), '荷包图标不得盖住上一行文字');
    await frame.locator('[data-app-id="location"]').click();
    assert.deepEqual((await calls()).at(-1), ['from', '/static/journal.html', '/location']);
    await frame.locator('.dir-item', { hasText: '小厨房' }).click();
    assert.deepEqual((await calls()).at(-1), ['from', '/static/journal.html', '/kitchen']);

    await frame.locator('#journalSearchToggle').click();
    await frame.locator('#journalSearchInput').fill('手账');
    await frame.locator('#journalSearchInput').press('Enter');
    await frame.locator('.dir-result').first().waitFor();
    assert.equal(await frame.locator('.dir-result').count(), 3);
    await frame.locator('.dir-result').first().click();
    assert.deepEqual((await calls()).at(-1), ['chat', '/static/journal.html'], '搜索结果跳回私聊');

    for (const [source, expectedText] of [
      ['connor_private', 'Lumi 也看了手账'],
      ['group', '群里聊聊手账'],
      ['aion_private', '今天的手账好看'],
    ]) {
      const btn = frame.locator(`#journalSearchFilters [data-search-source="${source}"]`);
      await btn.click();
      assert.equal(await btn.getAttribute('aria-pressed'), 'true');
      assert.equal(searchCalls.at(-1).source, source);
      assert.equal(await frame.locator('.dir-result').count(), 1);
      assert.match(await frame.locator('.dir-result').first().textContent(), new RegExp(expectedText));
    }
    const allBtn = frame.locator('#journalSearchFilters [data-search-source="all"]');
    await allBtn.click();
    assert.equal(await allBtn.getAttribute('aria-pressed'), 'true');
    assert.equal(searchCalls.at(-1).source, 'all');
    assert.equal(await frame.locator('.dir-result').count(), 3);

    await frame.locator('#journalOldHome').click();
    assert.deepEqual((await calls()).at(-1), ['from', '/static/journal.html', '/?classic=1'], '回原来的主页要绕开主页样式开关');

    await page.keyboard.press('Escape');
    await frame.locator('.pouch').waitFor({ state: 'hidden' });
    await frame.locator('#journalDirectoryClose').click();
    assert.equal(await frame.locator('#journalDirectory').isVisible(), false);

  } finally {
    await browser.close();
  }
});

test('手账主页在父壳可见后能正常弹出礼物动画并完成收下流程', async () => {
  const browser = await chromium.launch({ headless: true, channel: 'chrome' });
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 780 }, hasTouch: true, isMobile: true });
    const json = body => ({ contentType: 'application/json', body: JSON.stringify(body) });
    const typeOf = name => name.endsWith('.js') ? 'text/javascript'
      : name.endsWith('.css') ? 'text/css'
      : name.endsWith('.json') ? 'application/json'
      : name.endsWith('.svg') ? 'image/svg+xml'
      : name.endsWith('.png') ? 'image/png'
      : name.endsWith('.webp') ? 'image/webp'
      : name.endsWith('.jpg') ? 'image/jpeg' : 'text/html';
    const received = [];
    const TINY_PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2ioAAAAASUVORK5CYII=', 'base64');

    await page.route('http://gift-journal.test/**', async route => {
      const url = new URL(route.request().url());
      const p = decodeURIComponent(url.pathname);
      if (p === '/shell') {
        return route.fulfill({ contentType: 'text/html', body: `<!doctype html><meta charset="utf-8">
          <iframe id="f" data-aion-sub-page-visible="0" src="/static/journal.html" style="width:390px;height:780px;border:0"></iframe>` });
      }
      if (p === '/api/chatroom/config') return route.fulfill(json({ ai_name: '岚', connor_name: 'Lumi' }));
      if (p === '/api/gift/pending') {
        return route.fulfill(json({
          ok: true,
          gifts: [{ id: 'gift-journal-1', sender: 'aion', message: '放进你的手账里', image_path: 'test-gift.png' }],
        }));
      }
      if (p === '/api/gift/gift-journal-1/receive') {
        received.push(route.request().method());
        return route.fulfill(json({ ok: true }));
      }
      if (p === '/uploads/test-gift.png') return route.fulfill({ contentType: 'image/png', body: TINY_PNG });
      if (p === '/api/themes/active') return route.fulfill(json({ id: 'default-starlight', backgrounds: {}, avatars: {}, icons: {} }));
      if (p.startsWith('/api/')) return route.fulfill(json({}));
      if (p.startsWith('/static/') || p.startsWith('/public/')) {
        const base = p.startsWith('/static/') ? STATIC : path.join(__dirname, '..', 'public');
        const file = path.join(base, p.replace(/^\/(static|public)\//, ''));
        if (fs.existsSync(file) && fs.statSync(file).isFile()) return route.fulfill({ path: file, contentType: typeOf(file) });
      }
      return route.fulfill({ status: 404, body: '' });
    });

    await page.goto('http://gift-journal.test/shell');
    const frame = page.frameLocator('#f');
    await frame.locator('.hot').first().waitFor();
    assert.equal(await frame.locator('#giftOverlay').count(), 0, '子页不可见前不提前弹出');

    await page.evaluate(() => {
      const f = document.getElementById('f');
      f.dataset.aionSubPageVisible = '1';
      f.contentWindow.onAionSubPageVisibilityChanged(true);
    });

    const overlay = frame.locator('#giftOverlay');
    await overlay.waitFor({ state: 'visible' });
    assert.ok(await overlay.evaluate(el => el.classList.contains('show') && parseInt(getComputedStyle(el).zIndex, 10) >= 1000));

    await frame.locator('#giftBoxWrap').click();
    assert.ok(received.length >= 1, '点开礼盒应上报签收');
    await frame.locator('#giftImageWrap.show').waitFor({ state: 'visible' });

    await frame.locator('#giftImageWrap').click();
    await frame.locator('#giftMessageWrap.show').waitFor({ state: 'visible' });
    assert.match(await frame.locator('.gift-message-from').textContent(), /岚/);
    assert.match(await frame.locator('.gift-message-text').textContent(), /放进你的手账里/);

    const receiveBtn = frame.locator('#giftReceiveBtn.show');
    await receiveBtn.waitFor({ state: 'visible' });
    await receiveBtn.click();
    await overlay.waitFor({ state: 'detached' });
  } finally {
    await browser.close();
  }
});
