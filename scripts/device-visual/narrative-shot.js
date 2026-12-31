// 书卷与星空截图自审：先启动同目录 narrative-fixture.py，只读合成内容。
// 用法：node scripts/device-visual/narrative-shot.js <库外截图目录> [变体,逗号分隔]
'use strict';
const {loadPlaywright} = require('./chat-fixtures');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const out = process.argv[2];
const variants = (process.argv[3] || 'atlas').split(',').map(s => s.trim()).filter(Boolean);
const base = 'http://127.0.0.1:' + (process.env.NARRATIVE_FIXTURE_PORT || '18747');
if (!out) throw new Error('请给出截图目录');
fs.mkdirSync(out, {recursive: true});
const VIEWPORTS = [['desktop', 1280, 800, 1.5, false], ['phone', 343, 764, 3.25, true]];

async function openPage(browser, url, [name, width, height, dpr, mobile], theme, prepare) {
  const page = await browser.newPage({viewport: {width, height}, deviceScaleFactor: dpr,
    ...(mobile ? {userAgent: 'AionChatApp', isMobile: true, hasTouch: true} : {})});
  page.setDefaultTimeout(8000);
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.addInitScript(t => { if (window === top) localStorage.setItem('aion_chat_theme', t); }, theme);
  await page.goto(base + url);
  if (prepare) await prepare(page);
  await page.evaluate(() => document.fonts.ready);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width, name + ' 横向溢出');
  return {page, errors};
}

(async () => {
  const browser = await loadPlaywright().chromium.launch({channel: 'msedge'});
  try {
    for (const variant of variants) {
      for (const viewport of VIEWPORTS) {
        for (const theme of ['light', 'dark']) {
          if (variant === 'night' && theme === 'dark') continue;
          const label = `nebula-${variant}-${viewport[0]}-${theme}`;
          const {page, errors} = await openPage(browser, '/memory-nebula', viewport, theme, async p => {
            await p.evaluate(v => { document.body.dataset.variant = v; }, variant);
            await p.waitForSelector('#readerArticle:not([hidden])');
          });
          await page.screenshot({path: path.join(out, label + '-front.png')});
          const group = page.locator('.river-directory-group').first();
          await group.locator('summary').click();
          await page.locator('.river-directory-group').first().locator('.river-chapter:not(.river-group-entry)').first().click();
          await page.waitForSelector('#readerMargins:not([hidden])');
          await page.screenshot({path: path.join(out, label + '-chapter.png')});
          if (viewport[0] === 'desktop' && theme === 'light') {
            await page.click('#echoMode');
            await page.locator('.river-directory-group').first().locator('summary').click();
            await page.locator('.river-group-entry').first().click();
            await page.waitForSelector('#readerMembers:not([hidden])');
            await page.screenshot({path: path.join(out, label + '-theme.png')});
            await page.locator('.river-member').first().click();
            await page.click('#editButton');
            await page.waitForSelector('#editorOverlay:not([hidden])');
            await page.locator('#editorForm details').nth(0).locator('summary').click();
            await page.locator('#editorForm details').nth(1).locator('summary').click();
            await page.screenshot({path: path.join(out, label + '-editor.png')});
          }
          assert.deepEqual(errors, [], label + ' 页面脚本报错');
          await page.close();
        }
      }
    }
    for (const viewport of VIEWPORTS) {
      for (const theme of ['light', 'dark']) {
        const label = `river-${viewport[0]}-${theme}`;
        const {page, errors} = await openPage(browser, '/river', viewport, theme, p => p.waitForSelector('#readerArticle:not([hidden])'));
        await page.screenshot({path: path.join(out, label + '.png')});
        assert.deepEqual(errors, [], label + ' 页面脚本报错');
        await page.close();
      }
      const {page, errors} = await openPage(browser, '/memory-nebula/sky?star=n-20261224-01', viewport, 'light', async p => {
        await p.waitForSelector('.memory-sky canvas');
        await p.waitForTimeout(2600);
      });
      await page.screenshot({path: path.join(out, `sky-${viewport[0]}.png`)});
      assert.deepEqual(errors, [], 'sky 页面脚本报错');
      await page.close();
    }
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
