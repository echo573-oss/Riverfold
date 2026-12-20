// 真实页面和操作入口；仅提供合成房间，不连接在线服务或调用模型。
const { test } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const { chromium } = require(process.env.PLAYWRIGHT_PATH || 'playwright');

test('转账按当前房间限定收款人，未指定对象的群聊草稿不会丢失', async () => {
  const browser = await chromium.launch({ headless: true, channel: 'chrome' });
  try {
    const rooms = [{ id: 'd', type: 'connor_1v1', title: '单聊' }, { id: 'g', type: 'group', title: '群聊' }];
    for (const width of [390, 1280]) {
      const page = await browser.newPage({ viewport: { width, height: 844 } });
      page.setDefaultTimeout(6000);
      let sends = 0;
      await page.routeWebSocket('**/*', () => {});
      await page.route('**/*', route => {
        const url = new URL(route.request().url());
        if (url.origin !== 'http://resident.test') return route.abort();
        const key = url.pathname;
        if (key.endsWith('/send')) sends++;
        if (key === '/chatroom' || key.startsWith('/static/')) {
          const file = path.join(__dirname, key === '/chatroom' ? 'static/chatroom.html' : key);
          if (fs.existsSync(file)) return route.fulfill({ path: file });
        }
        const json = key === '/api/chatroom/rooms' ? rooms
          : key === '/api/chatroom/config' ? { ai_name:'甲', connor_name:'乙', user_name:'读者' }
          : key.endsWith('/messages') || ['/api/models','/api/conversations'].includes(key) ? [] : {};
        return route.fulfill({ json });
      });
      for (const room of rooms) {
        await page.goto('http://resident.test/chatroom?room=' + room.id);
        await page.waitForFunction(id => currentRoom?.id === id && crStartupModelsReady, room.id);
        await page.locator('.plus-btn').click();
        await page.locator('#crPlusMenu .plus-menu-item').filter({ hasText: '转账' }).click();
        const direct = room.id === 'd';
        assert.equal(await page.locator('#crTransferTargetAion').isVisible(), !direct);
        assert.equal(await page.locator('#crTransferTargetConnor').isVisible(), true);
        if (!direct) await page.locator('#crTransferTargetAion').click();
        await page.locator('#crTransferAmountInput').fill('3');
        await page.locator('#crTransferDialogOverlay .transfer-btn-confirm').click();
        const input = page.locator('#input');
        assert.equal(await input.inputValue(), direct ? '[转账给乙：3元]' : '[转账给甲：3元]');
        const invalid = direct ? '[转账给甲：3元]' : '一起吃饭[转账：3元]';
        await input.fill(invalid);
        await page.locator('#sendBtn').click();
        assert.match(await page.locator('#toast').innerText(), /收款人/);
        assert.equal(await input.inputValue(), invalid);
        assert.equal(sends, 0);
      }
      await page.close();
    }
  } finally {
    await browser.close();
  }
});
