'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

const STATIC = path.join(__dirname, 'static');
const read = name => fs.readFileSync(path.join(STATIC, name), 'utf8');
const TABS = ['lan', 'lumi', 'us', 'circulate', 'contents'];
const OTHERS = ['paper-flight-study', 'letter', 'pen', 'washi', 'river', 'ink', 'key'];

test('正式页接入书签按压：只引动效层，不带开发版开关与试样', () => {
  const html = read('journal.html');
  assert.match(html, /\/static\/journal-motion\.css\?v=/);
  assert.match(html, /\/static\/journal-motion\.js\?v=/);
  assert.doesNotMatch(html, /id="devbar"/, '正式页不带开发版开关条');
  assert.doesNotMatch(html, /pen-tail-proof/, '正式页不带私人页试样');

  const js = read('journal-motion.js');
  assert.match(js, /prefers-reduced-motion: reduce/, '系统减少动态效果时不挂载');
  assert.match(js, /params\.get\('motion'\) !== '0'/, '?motion=0 可临时关掉');
  assert.doesNotMatch(js, /fetch\(|XMLHttpRequest|\/api\//, '按压层不发请求、不碰未读逻辑');
});

test('五枚书签按下有反馈、松开恢复，点击与热区尺寸不受影响', async () => {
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
    await page.route('http://press.test/**', async route => {
      const url = new URL(route.request().url());
      const p = decodeURIComponent(url.pathname);
      if (p === '/chat') return route.fulfill({ path: path.join(STATIC, 'chat.html'), contentType: 'text/html' });
      if (p.startsWith('/api/')) return route.fulfill(json({}));
      if (p.startsWith('/static/') || p.startsWith('/public/')) {
        const base = p.startsWith('/static/') ? STATIC : path.join(__dirname, '..', 'public');
        const file = path.join(base, p.replace(/^\/(static|public)\//, ''));
        if (fs.existsSync(file) && fs.statSync(file).isFile()) return route.fulfill({ path: file, contentType: typeOf(file) });
      }
      return route.fulfill({ status: 404, body: '' });
    });

    await page.goto('http://press.test/static/journal.html');
    await page.locator('.hot').first().waitFor();
    await page.waitForFunction(() => document.querySelectorAll('.hot .press').length > 0);

    const shape = await page.evaluate(() => [...document.querySelectorAll('.hot')].map(b => ({
      id: b.dataset.targetId,
      press: !!b.querySelector('.press'),
      w: b.getBoundingClientRect().width,
      h: b.getBoundingClientRect().height,
    })));
    assert.deepEqual(shape.filter(s => s.press).map(s => s.id).sort(), [...TABS].sort(), '只有五枚书签有按压层');
    assert.deepEqual(shape.filter(s => !s.press).map(s => s.id).sort(), [...OTHERS].sort(), '其余入口不参与');
    for (const s of shape) assert.ok(s.w >= 43.9 && s.h >= 43.9, `${s.id} 触控下限不足`);
    assert.equal(await page.locator('.devbar').count(), 0, '正式页不出现开发版开关条');

    const lan = page.locator('#go-lan');
    assert.equal(await lan.locator('.press').evaluate(el => getComputedStyle(el).opacity), '0', '平时不可见');
    await lan.dispatchEvent('pointerdown');
    assert.match(await lan.evaluate(b => b.className), /is-pressed/);
    await page.waitForFunction(() => getComputedStyle(document.querySelector('#go-lan .press')).opacity === '1', null, { timeout: 3000 });
    assert.equal(await lan.locator('.press').evaluate(el => getComputedStyle(el).opacity), '1', '按下时显出来');
    await lan.dispatchEvent('pointerup');
    assert.doesNotMatch(await lan.evaluate(b => b.className), /is-pressed/, '松开恢复');
    await page.waitForFunction(() => getComputedStyle(document.querySelector('#go-lan .press')).opacity === '0', null, { timeout: 3000 });
    assert.equal(await lan.locator('.press').evaluate(el => getComputedStyle(el).opacity), '0');

    // 按压不拦点击：从书页点岚仍然整页跳到 /chat。
    await lan.click();
    await page.waitForURL(/\/chat$/, { timeout: 15000 });
  } finally {
    await browser.close();
  }
});

test('关掉动效时整层不挂载：?motion=0 与系统减少动态效果', async () => {
  const browser = await chromium.launch({ headless: true, channel: 'chrome' });
  try {
    const open = async (query, contextOptions) => {
      const context = await browser.newContext({ viewport: { width: 390, height: 780 }, ...contextOptions });
      const page = await context.newPage();
      const json = body => ({ contentType: 'application/json', body: JSON.stringify(body) });
      await page.route('http://press.test/**', async route => {
        const url = new URL(route.request().url());
        const p = decodeURIComponent(url.pathname);
        if (p.startsWith('/api/')) return route.fulfill(json({}));
        if (p.startsWith('/static/') || p.startsWith('/public/')) {
          const base = p.startsWith('/static/') ? STATIC : path.join(__dirname, '..', 'public');
          const file = path.join(base, p.replace(/^\/(static|public)\//, ''));
          if (fs.existsSync(file) && fs.statSync(file).isFile()) {
            const type = file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css'
              : file.endsWith('.json') ? 'application/json' : file.endsWith('.png') ? 'image/png' : 'text/html';
            return route.fulfill({ path: file, contentType: type });
          }
        }
        return route.fulfill({ status: 404, body: '' });
      });
      await page.goto('http://press.test/static/journal.html' + query);
      await page.locator('.hot').first().waitFor();
      const count = await page.locator('.hot .press').count();
      await context.close();
      return count;
    };

    assert.equal(await open('?motion=0', {}), 0, '?motion=0 不挂按压层');
    assert.equal(await open('', { reducedMotion: 'reduce' }), 0, '系统减少动态效果时不挂按压层');
    assert.equal(await open('', {}), 5, '默认挂五枚');
  } finally {
    await browser.close();
  }
});
