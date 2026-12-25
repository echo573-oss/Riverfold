'use strict';
// 设置页“居民”卡片：真实页面 + 有状态的替身接口（不连在线服务、不调用模型）。
// 桌面与手机两个视口：登记、测试线路、入住、改名、停用、重新入住；入住闸关着时“入住”不可点；
// 名字与人格按文本显示，不当作页面代码；手机上不横向溢出、按钮热区够大。
const assert = require('node:assert/strict');
const path = require('node:path');
const test = require('node:test');
const { chromium } = require(process.env.PLAYWRIGHT_PATH || 'playwright');

const ID = '0e44ab77-a00c-4c0d-9f38-0cfebd6e4333';

function fakeServer({ admission }) {
  const state = { residents: [], writes: [], rev: 0 };
  const view = () => ({
    admission_open: admission,
    residents: state.residents.map(r => ({ ...r, revision: `r${state.rev}`,
      route_status: r.route === '好线路' ? { ok: true, message: '线路可用' } : { ok: false, message: '还没选聊天线路' },
      rooms: { group: 1, direct: 0 }, avatar_url: '' })),
    routes: [{ key: '好线路', group: '本机', custom: true }, { key: '坏线路', group: '', custom: false }],
    limits: { name: 24, persona: 20000 },
  });
  async function handle(route) {
    const req = route.request();
    const url = new URL(req.url());
    if (url.host !== 'settings-fixture.test') return route.abort();
    if (url.pathname === '/settings') return route.fulfill({ path: path.join(__dirname, 'static', 'settings.html') });
    if (url.pathname === '/api/residents/route-test') {
      const { route: key } = req.postDataJSON();
      return route.fulfill({ json: key === '好线路' ? { ok: true, message: '线路通了，120 毫秒收到回复' }
        : { ok: false, message: '线路出错：HTTP 401 invalid key ****' } });
    }
    if (url.pathname === '/api/residents' && req.method() === 'POST') {
      const body = req.postDataJSON();
      state.writes.push(['POST', body]);
      state.residents.push({ id: ID, name: body.name.trim(), active: false, persona: body.persona.trim(), route: body.route });
      state.rev += 1;
      return route.fulfill({ json: { ok: true, id: ID, revision: `r${state.rev}` } });
    }
    if (url.pathname === `/api/residents/${ID}` && req.method() === 'PATCH') {
      const body = req.postDataJSON();
      state.writes.push(['PATCH', body]);
      if (body.revision !== `r${state.rev}`) return route.fulfill({ status: 409, json: { detail: '这位居民刚在别处改过，请刷新后再改' } });
      if (body.active && !admission) return route.fulfill({ status: 409, json: { detail: '已暂停入住' } });
      const { revision, ...changes } = body;
      Object.assign(state.residents[0], changes);
      state.rev += 1;
      return route.fulfill({ json: { ok: true, id: ID, revision: `r${state.rev}` } });
    }
    if (url.pathname === '/api/residents') return route.fulfill({ json: view() });
    if (url.pathname === '/api/models') return route.fulfill({ json: [] });
    if (url.pathname.startsWith('/api/')) return route.fulfill({ json: {} });
    if (url.pathname.startsWith('/static/')) return route.fulfill({ path: path.join(__dirname, url.pathname) }).catch(() => route.abort());
    return route.fulfill({ status: 404 });
  }
  return { state, handle };
}

async function openCard(page) {
  await page.goto('http://settings-fixture.test/settings');
  const card = page.locator('#residentAdminSettings');
  await card.locator('summary').click();
  await page.waitForFunction(() => document.querySelector('#residentAdminList')?.children.length > 0);
  return card;
}

test('居民卡片走完登记、测试线路、入住、改名、停用与重新入住', async () => {
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  try {
    for (const width of [1280, 390]) {
      const page = await browser.newPage({ viewport: { width, height: 850 }, isMobile: width < 500, hasTouch: width < 500 });
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      try {
        const server = fakeServer({ admission: true });
        await page.route('**/*', server.handle);
        const card = await openCard(page);
        assert.match(await card.innerText(), /还没有新居民/);
        assert.match(await card.locator('#residentAdminNotice').innerText(), /归巢会整包停止.*完整备份/);
        await card.getByRole('button', { name: '＋ 新增居民' }).click();
        const draft = card.locator('.resident-card.is-draft');
        // 名字与人格按文本写入页面，不会被当作标签执行。
        await draft.getByLabel('名字').fill('<b>晚晴</b>');
        await draft.getByLabel('人格设定').fill('爱种花<img src=x onerror="window.__xss=1">');
        await draft.getByLabel('聊天线路').selectOption('坏线路');
        await draft.getByRole('button', { name: '测试线路' }).click();
        await draft.getByText('线路出错：HTTP 401 invalid key ****').waitFor();
        await draft.getByLabel('聊天线路').selectOption('好线路');
        await draft.getByRole('button', { name: '测试线路' }).click();
        await draft.getByText('线路通了，120 毫秒收到回复').waitFor();
        await draft.getByRole('button', { name: '登记' }).click();
        const row = card.locator('.resident-card').first();
        await row.getByRole('button', { name: '入住' }).waitFor();
        assert.equal(await row.locator('.route-title').innerText(), '<b>晚晴</b>');
        assert.equal(await page.evaluate(() => window.__xss), undefined);
        assert.deepEqual(server.state.writes[0], ['POST', { name: '<b>晚晴</b>', persona: '爱种花<img src=x onerror="window.__xss=1">', route: '好线路' }]);

        await row.getByRole('button', { name: '入住' }).click();
        await row.locator('.resident-status').filter({ hasText: '在住' }).waitFor();
        await row.getByLabel('名字').fill('晚晴花匠');
        await row.getByRole('button', { name: '保存' }).click();
        await row.locator('.route-title').filter({ hasText: '晚晴花匠' }).waitFor();
        await row.getByRole('button', { name: '停用' }).click();
        await card.locator('.resident-card.is-away').waitFor();
        // 停用后说明文字变短、按钮上移，指针恰好停在新按钮下沿时本页按钮的悬停上浮会来回抖；先移开指针再点。
        await page.mouse.move(1, 1);
        await row.getByRole('button', { name: '入住' }).click();
        await card.locator('.resident-card:not(.is-away) .resident-status').filter({ hasText: '在住' }).waitFor();
        // 只提交改了的字段，每次都带页面读到的版本号。
        assert.deepEqual(server.state.writes.slice(1), [
          ['PATCH', { revision: 'r1', active: true }],
          ['PATCH', { revision: 'r2', name: '晚晴花匠' }],
          ['PATCH', { revision: 'r3', active: false }],
          ['PATCH', { revision: 'r4', active: true }],
        ]);
        // 别处改过（版本号对不上）时照原话提示，不覆盖。
        server.state.rev += 1;
        await row.getByLabel('人格设定').fill('换一个人格');
        await row.getByRole('button', { name: '保存' }).click();
        await row.getByText('这位居民刚在别处改过，请刷新后再改').waitFor();

        const { sw, iw } = await page.evaluate(() => ({ sw: document.documentElement.scrollWidth, iw: window.innerWidth }));
        assert.ok(sw <= iw + 1, `横向溢出 ${sw} > ${iw}`);
        if (width < 500) {
          for (const name of ['测试线路', '换头像', '保存', '停用']) {
            const box = await row.getByRole('button', { name, exact: true }).boundingBox();
            assert.ok(box.height >= 38, `${name} 热区 ${box.height}`);
          }
          assert.equal(await row.getByLabel('名字').evaluate(el => parseFloat(getComputedStyle(el).fontSize)), 16);
        }
        assert.deepEqual(errors, []);
      } finally {
        await page.close();
      }
    }
  } finally {
    await browser.close();
  }
});

test('入住闸关着时只能登记，“入住”不可点并写明原因', async () => {
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 850 }, isMobile: true, hasTouch: true });
    const server = fakeServer({ admission: false });
    await page.route('**/*', server.handle);
    const card = await openCard(page);
    assert.match(await card.locator('#residentAdminNotice').innerText(), /已暂停入住/);
    await card.getByRole('button', { name: '＋ 新增居民' }).click();
    const draft = card.locator('.resident-card.is-draft');
    await draft.getByLabel('名字').fill('青禾');
    await draft.getByRole('button', { name: '登记' }).click();
    const enter = card.locator('.resident-card').first().getByRole('button', { name: '入住' });
    await enter.waitFor();
    assert.equal(await enter.isDisabled(), true);
    assert.equal(server.state.writes.filter(([method]) => method === 'PATCH').length, 0);
    await page.close();
  } finally {
    await browser.close();
  }
});
