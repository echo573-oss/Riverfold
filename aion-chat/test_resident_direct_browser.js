// B6：真实聊天室页面里的新居民单聊（合成房间与合成流事件，不连接在线服务、不调用模型）。
// 桌面与手机两个视口：从“+ 私聊”选对象、打开新居民单聊、发一句看流式气泡，原两人的专属入口收起；
// 切回 Lumi 单聊时一切照旧。
const { test } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const { chromium } = require(process.env.PLAYWRIGHT_PATH || 'playwright');

const MAN = '6f1f6b1e-2d1c-4a5e-9b3c-1e2f3a4b5c6d';
const ROOMS = [
  { id: 'd', type: 'connor_1v1', title: '和 乙 私聊', updated_at: 2,
    members: [{ id: 'user', name: '读者' }, { id: 'connor', name: '乙' }] },
  { id: 'm', type: 'connor_1v1', title: '和 小满 私聊', updated_at: 3,
    members: [{ id: 'user', name: '读者' }, { id: MAN, name: '小满' }] },
  { id: 'g', type: 'group', title: '群聊', updated_at: 1,
    members: [{ id: 'user', name: '读者' }, { id: 'aion', name: '甲' }, { id: 'connor', name: '乙' }] },
];
const LUMI_ONLY = ['猜拳', '语音通话', '密语时刻', '转账', '写信'];

function sse(events) {
  return events.map(event => `data: ${JSON.stringify(event)}\n\n`).join('');
}

test('新居民单聊在真实页面上按名字头像显示、只开放聊天，Lumi 单聊不变', async () => {
  const browser = await chromium.launch({ headless: true, channel: 'chrome' });
  try {
    for (const width of [390, 1280]) {
      const page = await browser.newPage({ viewport: { width, height: 844 } });
      page.setDefaultTimeout(6000);
      const posted = [];
      const puts = [];
      const effortPuts = [];
      let nativeEffort = '';
      let regularEffort = '';
      let residentLine = { id: MAN, model: '', default_route: 'red', updated_at: 1 };
      const projectDirect = () => ({ ...ROOMS[1], steward: managed, legacy_scene: false, member_version: 1,
        resident_direct: residentLine, resident_effort_routes: [residentLine.model || residentLine.default_route] });
      const settings = () => ({ room: projectDirect(), config: { ai302_effort: nativeEffort, reasoning_effort: regularEffort } });
      let rejectRoute = false;
      let finishRoute;
      let finishSettings;
      let stallRoute;
      let roomSocket;
      let digestResult;
      let unblockDigest;
      let managed = false;
      let stewardMessages = [];
      let conflictOnce = false;
      let lifeCards = [{
        id: 'life-card-1', source_end_ts: 1700000000, title: '冬天户外要戴手套', content: '在动物园冻僵了手。',
        category: '生活经验', scenarios: '冬季爬山', revision: 1, valid: true,
      }];
      await page.exposeFunction('requestIsHeld', kind =>
        typeof (kind === 'settings' ? finishSettings : finishRoute) === 'function');
      await page.routeWebSocket('**/ws', socket => { roomSocket = socket; });
      await page.route('**/*', route => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.origin !== 'http://resident.test') return route.abort();
        const key = url.pathname;
        if (key === '/life-memory') {
          return route.fulfill({ path: path.join(__dirname, 'static/steward-life-memory.html') });
        }
        if (key === '/api/chatroom/rooms/m/life-memories') {
          const category = url.searchParams.get('category');
          const query = url.searchParams.get('q');
          const items = lifeCards.filter(card => (!category || card.category === category)
            && (!query || [card.title, card.content, card.scenarios].some(text => text.includes(query))));
          return route.fulfill({ json: { items, total: items.length, page_size: 20, categories: ['生活经验', '个人偏好'] } });
        }
        if (key === '/api/chatroom/rooms/m/life-memories/life-card-1') {
          if (request.method() === 'PUT') {
            const body = request.postDataJSON();
            assert.equal(body.revision, 1);
            Object.assign(lifeCards[0], body, { revision: 2 });
            return route.fulfill({ json: { ok: true } });
          }
          if (request.method() === 'DELETE') {
            assert.equal(url.searchParams.get('revision'), '2');
            lifeCards = [];
            return route.fulfill({ json: { ok: true } });
          }
          return route.fulfill({ json: { item: lifeCards[0], missing_sources: 1,
            sources: [{ id: 's1', content: '在外头手冻僵了', created_at: 1700000000 }] } });
        }
        if (key === '/chatroom' || key.startsWith('/static/')) {
          const file = path.join(__dirname, key === '/chatroom' ? 'static/chatroom.html' : key);
          if (fs.existsSync(file)) return route.fulfill({ path: file });
        }
        if (request.method() === 'POST') posted.push([key, request.postDataJSON?.() || null]);
        if (request.method() === 'PUT' && key === '/api/settings/siwc_reasoning_effort') {
          const effort = request.postDataJSON();
          effortPuts.push(effort);
          if (effort.native) nativeEffort = effort.reasoning_effort;
          else regularEffort = effort.reasoning_effort;
          return route.fulfill({ json: { ok: true } });
        }
        if (request.method() === 'PUT' && key.startsWith('/api/chatroom/messages/')) {
          const payload = request.postDataJSON();
          puts.push([key, payload]);
          if (conflictOnce) {
            conflictOnce = false;
            return route.fulfill({ status: 409, json: { detail: '记录已变化，请刷新后再修改' } });
          }
          const msgId = decodeURIComponent(key.split('/').pop());
          const previous = stewardMessages.find(item => item.id === msgId);
          const updated = { ...previous, content: payload.content };
          stewardMessages = stewardMessages.map(item => item.id === msgId ? updated : item);
          return route.fulfill({ json: { ok: true, notice: '已修改，待重新整理', message: updated } });
        }
        if (key === '/api/chatroom/rooms/m/send') {
          if (request.postDataJSON().record_only) return route.fulfill({ contentType: 'text/event-stream', body: '' });
          const message = { id: 'cm_1_rabcdefabcdef', room_id: 'm', sender: MAN, content: '纸船漂远了。',
            created_at: Date.now() / 1000, attachments: [] };
          stewardMessages = [{
            id: 'cm_1_user', room_id: 'm', sender: 'user', content: request.postDataJSON().content,
            created_at: message.created_at - 1, attachments: [], starred: 0,
          }, message];
          return route.fulfill({ contentType: 'text/event-stream', body: sse([
            { type: 'preparing', sender: MAN },
            { type: 'resident_start', id: message.id, sender: MAN, roster_version: 0 },
            { type: 'resident_chunk', content: '纸船漂远了。', sender: MAN, msg_id: message.id },
            { type: 'resident_done', message, sender: MAN },
            { type: 'done' },
          ]) });
        }
        if (key === '/api/chatroom/rooms/m/digest' && request.method() === 'POST') {
          if (unblockDigest) return new Promise(resolve => {
            unblockDigest = () => resolve(route.fulfill({ json: digestResult }));
          });
          return route.fulfill({ json: digestResult });
        }
        if (key === '/api/chatroom/rooms/m/members/' + MAN && request.method() === 'PATCH') {
          if (rejectRoute) return route.fulfill({ status: 400, json: { detail: '线路不可用' } });
          if (stallRoute !== 'unsaved') {
            residentLine = { ...residentLine, model: request.postDataJSON().model, updated_at: residentLine.updated_at + 1 };
          }
          if (stallRoute) {
            // 让原请求在应用超时后才返回；无论落不落盘，都由独立 GET 核对。
            return new Promise(resolve => setTimeout(() => {
              route.fulfill({ json: { ok: true, ...projectDirect() } }).catch(() => {}).then(resolve);
            }, 450));
          }
          const reply = { json: { ok: true, ...projectDirect() } };
          if (finishRoute) return new Promise(resolve => {
            finishRoute = () => resolve(route.fulfill(reply));
          });
          return route.fulfill(reply);
        }
        if (key === '/api/chatroom/rooms/m/settings' && request.method() === 'PATCH' && finishSettings) {
          const reply = { json: settings() };
          return new Promise(resolve => {
            finishSettings = () => resolve(route.fulfill(reply));
          });
        }
        const json = key === '/api/chatroom/rooms' ? ROOMS.map(r => r.id === 'm' ? projectDirect() : r)
          : key === '/api/chatroom/rooms/m/settings' ? settings()
          : key === '/api/models' ? [
            { key: 'red', provider: 'deepseek', resident_compatible: true },
            { key: 'blue', provider: '302.ai', resident_compatible: true, ai302_effort: 'high' },
            { key: 'violet', provider: '302.ai', resident_compatible: true, ai302_effort: 'low' },
            { key: 'blocked', provider: 'coding_agent', resident_compatible: false },
          ]
          : key === '/api/chatroom/residents' ? [{ id: 'connor', name: '乙' }, { id: MAN, name: '小满' }]
          : key === '/api/chatroom/config' ? { ai_name: '甲', connor_name: '乙', user_name: '读者' }
          : key === '/api/chatroom/rooms/m/messages' ? stewardMessages
          : key.endsWith('/messages') || ['/api/models', '/api/conversations'].includes(key) ? [] : {};
        return route.fulfill({ json });
      });

      await page.goto('http://resident.test/chatroom?room=m');
      await page.waitForFunction(() => currentRoom?.id === 'm' && crStartupModelsReady);
      assert.equal(await page.evaluate(() => document.body.dataset.roomAccess), 'chat');
      assert.match(await page.locator('#messages .empty-state').innerText(), /和 小满 开始私聊吧/);

      // 原两人的专属入口收起，基础聊天入口照常。
      await page.locator('.plus-btn').click();
      for (const label of LUMI_ONLY) {
        assert.equal(await page.locator('#crPlusMenu .plus-menu-item').filter({ hasText: label }).isVisible(), false, label);
      }
      for (const label of ['上传附件', '语音消息']) {
        assert.equal(await page.locator('#crPlusMenu .plus-menu-item').filter({ hasText: label }).isVisible(), true, label);
      }
      await page.evaluate(() => crClosePlusMenu());
      const hidden = await page.evaluate(() => ['crOpenPersona()', 'crOpenWalletPanel()', 'openMemory()'].map(handler =>
        getComputedStyle(document.querySelector(`[onclick="${handler}"]`)).display));
      assert.deepEqual(hidden, ['none', 'none', 'none']);

      // 发一句：新居民的流式回复进同一个气泡，按名字、头像与伴侣同档样式显示。
      const longText = '今天折了什么？' + String.fromCharCode(10, 10)
        + ('纸船🚢和海风' + String.fromCharCode(10)).repeat(1001) + '最后一行🌙';
      await page.locator('#input').focus();
      await page.keyboard.insertText(longText);
      assert.equal(await page.locator('#input').inputValue(), longText);
      await page.locator('#sendBtn').click();
      const row = page.locator('#messages .message-row.resident').last();
      await row.waitFor();
      assert.match(await row.innerText(), /纸船漂远了/);
      assert.equal(await row.locator('.sender-label').first().innerText(), '小满');
      assert.match(await row.locator('img.avatar').first().getAttribute('src'), /^data:image\/svg\+xml/);
      assert.equal(await row.locator('.tts-replay-btn').count(), 0);
      // 与伴侣同一档样式：同一页面里放一条 Lumi 的消息作对照，行、气泡与名字的计算样式一致。
      const looks = await page.evaluate(() => {
        const holder = document.createElement('div');
        holder.innerHTML = msgHTML({ id: 'c-look', sender: 'connor', content: '对照', attachments: [], starred: 0 });
        const added = document.getElementById('messages').appendChild(holder.firstElementChild);
        const pick = selector => {
          const target = document.querySelector(`#messages ${selector}`);
          const bubble = getComputedStyle(target.querySelector('.msg-content .bubble'));
          const label = getComputedStyle(target.querySelector('.sender-label'));
          return [getComputedStyle(target).alignSelf, bubble.backgroundColor, bubble.color, bubble.borderRadius,
            bubble.boxShadow, label.color];
        };
        const result = [pick('.message-row.resident'), pick('.message-row.connor')];
        added.remove();
        return result;
      });
      assert.deepEqual(looks[0], looks[1]);
      assert.ok(posted.some(([key, body]) => key === '/api/chatroom/rooms/m/send' && body?.content === longText));
      assert.doesNotMatch(await page.locator('#messages').innerText(), new RegExp(MAN));
      await page.evaluate(() => loadMessages());
      const copied = await page.evaluate(async () => {
        const msg = Object.values(crMessagesById).find(m => m.sender === 'user');
        let text;
        Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {
          writeText: async value => { text = value; },
        } });
        await copyChatroomMsg(msg.id);
        return text;
      });
      assert.equal(copied, longText);

      await page.evaluate(() => editChatroomAiMsg('cm_1_rabcdefabcdef'));
      await row.locator('.ai-edit-textarea').fill('纸船漂回来了。');
      await row.locator('.ai-edit-save').click();
      await row.getByText('纸船漂回来了。').waitFor();
      assert.equal(await row.locator('.sender-label').first().innerText(), '小满');

      await page.evaluate(() => openSettings());
      const line = page.locator('#setResidentRoute');
      assert.equal(await line.inputValue(), '');
      assert.equal(await line.locator('option[value="blocked"]').count(), 0);
      await line.selectOption('blue');
      await page.waitForFunction(() => currentRoom.resident_direct.model === 'blue');
      assert.equal(await page.locator('#fieldReasoningEffort').isVisible(), false);
      assert.equal(await page.locator('#fieldAi302Effort').isVisible(), true);

      assert.ok(roomSocket, '聊天室 WebSocket 已连接');
      const oldRoom = projectDirect();
      const syncRoom = data => roomSocket.send(JSON.stringify({ type: 'chatroom_room_updated', data }));
      residentLine = { ...residentLine, model: 'red', updated_at: 3 };
      syncRoom(projectDirect());
      await page.waitForFunction(() => currentRoom.resident_direct.model === 'red');
      syncRoom(oldRoom);
      syncRoom({ id: 'm', title: '旧设置广播已收到', member_version: 1, resident_effort_routes: ['blue'] });
      await page.waitForFunction(() => currentRoom.title === '旧设置广播已收到');
      assert.equal(await line.inputValue(), 'red');
      assert.equal(await page.locator('#fieldAi302Effort').isVisible(), false);
      assert.equal(await page.locator('#fieldReasoningEffort').isVisible(), true);

      rejectRoute = true;
      await line.selectOption('blue');
      await page.waitForFunction(() => !document.querySelector('#setResidentRoute').disabled);
      assert.equal(await line.inputValue(), 'red');
      rejectRoute = false;
      await line.selectOption('');
      await page.waitForFunction(() => currentRoom.resident_direct.model === '');
      assert.equal(await page.locator('#fieldReasoningEffort').isVisible(), true);
      await page.evaluate(() => { closeSettings(); return openSettings(); });
      assert.equal(await line.inputValue(), '');

      finishRoute = true;
      const pending = page.waitForRequest(request => request.url().endsWith('/m/members/' + MAN));
      await line.selectOption('blue');
      await pending;
      await page.evaluate(() => { closeSettings(); return selectRoom('d'); });
      assert.equal(await page.locator('#fieldResidentRoute').isVisible(), false);
      const routeReply = page.waitForResponse(response => response.url().endsWith('/m/members/' + MAN));
      assert.equal(typeof finishRoute, 'function');
      await finishRoute();
      await routeReply;
      finishRoute = null;
      await page.evaluate(() => selectRoom('m'));
      await page.evaluate(() => openSettings());
      assert.equal(await line.inputValue(), 'blue');
      await line.selectOption('');
      await page.waitForFunction(() => currentRoom.resident_direct.model === '');

      await page.evaluate(() => {
        window.digestNotices = [];
        toast = msg => digestNotices.push(msg);
        const send = api;
        window.originalRoomApi = send;
        window.api = (path, options) => send(path,
          options?.method === 'PATCH' && path.includes('/members/') ? { ...options, timeoutMs: 200 } : options);
      });
      for (const [mode, confirmed, notice] of [
        ['unsaved', '', '线路未切换，请重试'],
        ['saved', 'blue', '已更新房内线路'],
      ]) {
        stallRoute = mode;
        await line.selectOption('blue');
        assert.equal(await line.isDisabled(), true);
        await page.waitForFunction(text => window.digestNotices.at(-1) === text, notice);
        assert.equal(await line.isDisabled(), false);
        assert.equal(await line.inputValue(), confirmed);
      }
      stallRoute = null;
      await page.evaluate(() => { window.api = window.originalRoomApi; });
      const changeLine = async value => {
        await line.selectOption(value);
        await page.waitForFunction(target => !document.querySelector('#setResidentRoute').disabled
          && currentRoom.resident_direct.model === target, value);
      };
      const expectDraft = async (value, initial) => {
        const native = page.locator('#setAi302Effort');
        assert.equal(await native.inputValue(), value);
        assert.equal(await native.getAttribute('data-initial'), initial);
      };
      const save = async expected => {
        const count = effortPuts.length;
        const patch = page.waitForRequest(r => r.method() === 'PATCH' && r.url().endsWith('/rooms/m/settings'));
        await page.locator('#saveSettingsBtn').click();
        const sent = await patch;
        assert.equal(sent.postDataJSON().ai302_effort, undefined);
        assert.equal(sent.postDataJSON().reasoning_effort, undefined);
        await page.locator('#settingsOverlay').waitFor({ state: 'hidden' });
        assert.deepEqual(effortPuts.slice(count), expected ? [
          { scope: 'room', window_id: 'm', native: true, reasoning_effort: expected },
        ] : []);
        await page.evaluate(() => openSettings());
      };

      // 未编辑时切换到另一条同类线路，基线也切到新线路默认值。
      await changeLine('violet');
      await expectDraft('low', 'low');
      await changeLine('blue');
      await expectDraft('high', 'high');
      const nativeControl = page.locator('#setAi302Effort');
      await nativeControl.press('Home'); // low；使用真实键盘事件触发设置面板 dirty
      await changeLine('violet');
      await expectDraft('low', 'high'); // 新线路默认恰好等于草稿，也不能吞掉显式保存。
      await save('low');

      await changeLine('blue');
      await expectDraft('low', 'low'); // 已有窗口覆盖优先于新线路默认。
      await nativeControl.press('End'); // max；先换线后改档。
      residentLine = { ...residentLine, model: 'violet', default_route: 'violet', updated_at: residentLine.updated_at + 1 };
      roomSocket.send(JSON.stringify({ type: 'chatroom_settings_updated', data: { room_id: 'm', ...settings() } }));
      await page.waitForFunction(() => currentRoom.resident_direct.default_route === 'violet'
        && document.querySelector('#setResidentRoute').value === 'violet');
      await expectDraft('max', 'low');
      await changeLine(''); // 恢复居民默认：仍实际走 violet。
      await expectDraft('max', 'low');
      await save('max');

      await changeLine('blue');
      await nativeControl.press('Home');
      await changeLine('red');
      assert.equal(await page.locator('#fieldAi302Effort').isVisible(), false);
      await save(null); // 非 302.AI 线路不得带上 302.AI 草稿。
      await page.locator('#setReasoningEffort').press('Home');
      await changeLine('blue');
      assert.equal(await page.locator('#fieldReasoningEffort').isVisible(), false);
      await expectDraft('max', 'max'); // 不带回已丢弃的 low 草稿；保留已保存覆盖。
      await save(null); // 302.AI 线路不得带上常规档位草稿。

      // 保存表单等 PATCH 回包期间若线路已转为非 302.AI，也不能向旧类型提交档位。
      finishSettings = true;
      const beforeRace = effortPuts.length;
      await nativeControl.press('Home');
      await page.locator('#saveSettingsBtn').click();
      await page.waitForFunction(() => window.requestIsHeld('settings'));
      residentLine = { ...residentLine, model: 'red', updated_at: residentLine.updated_at + 1 };
      syncRoom(projectDirect());
      await page.waitForFunction(() => currentRoom.resident_direct.model === 'red');
      await finishSettings();
      finishSettings = null;
      await page.waitForFunction(() => window.digestNotices.at(-1)?.includes('本窗口线路已变化'));
      assert.equal(effortPuts.length, beforeRace);
      assert.equal(await line.inputValue(), 'red');

      // 本机 PATCH 已在途；同房间先收到另一端权威更新，再收到被拒的旧 PATCH 回包。
      for (const [wanted, latest, feedback] of [
        ['violet', 'red', '线路已变化，保留当前设置'],
        ['violet', 'violet', '当前已是所选线路'],
      ]) {
        finishRoute = true;
        const oldPatch = page.waitForRequest(r => r.method() === 'PATCH' && r.url().endsWith('/m/members/' + MAN));
        await line.selectOption(wanted);
        await oldPatch;
        await page.waitForFunction(() => window.requestIsHeld('route'));
        const pendingReply = finishRoute;
        assert.equal(typeof pendingReply, 'function');
        residentLine = { ...residentLine, model: latest, updated_at: residentLine.updated_at + 1 };
        syncRoom(projectDirect());
        await page.waitForFunction(target => currentRoom.resident_direct.model === target, latest);
        await page.evaluate(() => { window.digestNotices.length = 0; });
        await pendingReply();
        await page.waitForFunction(text => !document.querySelector('#setResidentRoute').disabled
          && window.digestNotices.at(-1) === text, feedback);
        assert.equal(await line.inputValue(), latest);
        assert.equal(await page.evaluate(() => currentRoom.resident_direct.model), latest);
        finishRoute = null;
      }
      const digest = page.locator('#residentDigestBtn');
      for (const [outcome, notice] of [
        [{ ok: true, processed: 0, created: 0 }, '暂无需要整理的新消息'],
        [{ ok: true, processed: 2, created: 0 }, '整理完成，没有新增记忆'],
        [{ ok: true, processed: 2, created: 1 }, '整理完成，新增 1 条记忆'],
        [{ ok: false, message: '整理失败：测试错误' }, '整理失败：测试错误'],
        [undefined, '未收到整理结果'],
      ]) {
        digestResult = { residents: { [MAN]: outcome } };
        await digest.click();
        await page.waitForFunction(text => window.digestNotices.at(-1) === text, notice);
      }

      unblockDigest = true;
      digestResult = { residents: { [MAN]: { ok: true, processed: 3, created: 2 } } };
      const digestRequests = () => posted.filter(([key]) => key.endsWith('/digest')).length;
      const before = digestRequests();
      await digest.click();
      assert.equal(await digest.isDisabled(), true);
      await page.evaluate(() => { triggerDigest(); closeSettings(); });
      await page.evaluate(() => selectRoom('d'));
      await page.waitForFunction(() => currentRoom?.id === 'd');
      assert.equal(typeof unblockDigest, 'function');
      await unblockDigest();
      await page.waitForFunction(id => !crPendingResidentDigests.has(id), MAN);
      assert.equal(digestRequests(), before + 1);
      assert.equal(await page.evaluate(() => digestNotices.at(-1)), '未收到整理结果');

      // 切回 Lumi 单聊：入口与样式照旧。
      await page.evaluate(() => selectRoom('d'));
      await page.waitForFunction(() => currentRoom?.id === 'd');
      assert.equal(await page.evaluate(() => document.body.dataset.roomAccess), 'full');
      await page.locator('.plus-btn').click();
      for (const label of LUMI_ONLY) {
        assert.equal(await page.locator('#crPlusMenu .plus-menu-item').filter({ hasText: label }).isVisible(), true, label);
      }
      await page.evaluate(() => crClosePlusMenu());

      // “+ 私聊”有新居民可选时先选对象：底部操作表列出 Lumi 与小满。
      await page.evaluate(() => createRoom('connor_1v1'));
      const sheet = page.locator('.image-save-menu-overlay .image-save-menu');
      await sheet.waitFor();
      assert.deepEqual(await sheet.locator('button').allInnerTexts(), ['和 乙 私聊', '和 小满 私聊', '取消']);
      await sheet.locator('button').filter({ hasText: '取消' }).click();
      assert.equal(await page.locator('.image-save-menu-overlay').count(), 0);
      const mode = page.locator('#stewardMode');
      assert.equal(await mode.isVisible(), false);
      managed = true;
      await page.goto('http://resident.test/chatroom?room=m');
      await mode.waitFor();
      assert.equal(await mode.innerText(), '问管家');
      await mode.click();
      await page.goto('http://resident.test/chatroom?room=m');
      await mode.waitFor();
      assert.equal(await mode.innerText(), '记一笔');
      await page.locator('#input').fill('今天收到了卡');
      await page.locator('#sendBtn').click();
      await page.getByText('已保存', { exact: true }).first().waitFor();
      assert.ok(posted.some(([key, body]) => key.endsWith('/m/send') && body?.record_only && body.content === '今天收到了卡'));

      // 管家原位编辑：加载两条记录，编辑前一条走 PUT 并带 original，保留后续消息且不走 edit-resend。
      stewardMessages = [
        { id: 'cm_steward_1', room_id: 'm', sender: 'user', content: '今天收到了卡', created_at: 1700000001, attachments: [], starred: 0 },
        { id: 'cm_steward_2', room_id: 'm', sender: 'user', content: '后续一条记录', created_at: 1700000002, attachments: [], starred: 0 },
      ];
      await page.goto('http://resident.test/chatroom?room=m');
      await page.locator('[data-msg-id="cm_steward_1"]').waitFor();
      await page.evaluate(() => editChatroomMsg('cm_steward_1'));
      const saveBtn = page.locator('[data-msg-id="cm_steward_1"] .edit-save');
      assert.equal(await saveBtn.innerText(), '保存修改');
      await page.locator('#edit_cm_steward_1').fill('今天收到了新卡');
      conflictOnce = true;
      await saveBtn.click();
      await page.getByText('记录已变化，请刷新后再修改').first().waitFor();
      assert.equal(await page.locator('#edit_cm_steward_1').isDisabled(), false);
      await saveBtn.click();
      await page.getByText('已修改，待重新整理').first().waitFor();
      assert.ok(puts.some(([key, body]) => key === '/api/chatroom/messages/cm_steward_1'
        && body.content === '今天收到了新卡' && body.original === '今天收到了卡'));
      assert.equal(posted.some(([key]) => key.includes('edit-resend')), false);
      assert.match(await page.locator('[data-msg-id="cm_steward_1"]').innerText(), /今天收到了新卡/);
      assert.match(await page.locator('[data-msg-id="cm_steward_2"]').innerText(), /后续一条记录/);

      await page.evaluate(() => openSettings());
      assert.equal(await page.locator('#fieldStewardLife').count(), 0);
      assert.equal(await page.locator('#residentDigestBtn').isVisible(), false);
      await page.evaluate(() => closeSettings());
      if (width <= 768) await page.evaluate(() => openSidebar());
      const shortcutsToggle = page.locator('[data-wtoc-toggle="shortcuts"]');
      if (await shortcutsToggle.getAttribute('aria-expanded') !== 'true') await shortcutsToggle.click();
      const lifeEntry = page.locator('#crStewardLifeShortcut');
      await lifeEntry.waitFor({ state: 'visible' });
      await lifeEntry.click();
      await page.waitForURL('**/life-memory?*');
      await page.getByRole('button', { name: '个人偏好', exact: true }).click();
      await page.getByText('没有符合条件的生活记忆').waitFor();
      await page.getByRole('button', { name: '生活经验', exact: true }).click();
      await page.locator('#search').fill('爬山');
      await page.getByText('冬天户外要戴手套').click();
      await page.getByText('聊天原文', { exact: true }).click();
      await page.getByText('在外头手冻僵了').waitFor();
      await page.getByText('1 条原消息已改动、删除或不可查看。').waitFor();
      await page.locator('#editCard').click();
      await page.locator('#editTitle').fill('寒冷的长时间户外活动需要手套');
      await page.locator('#saveCard').click();
      await page.getByText('寒冷的长时间户外活动需要手套').click();
      await page.locator('#removeCard').click();
      await page.locator('.aion-modal-dialog').getByRole('button', { name: '删除' }).click();
      await page.getByText('没有符合条件的生活记忆').waitFor();
      await page.getByRole('button', { name: '返回对话' }).click();
      await page.waitForURL(url => url.pathname === '/chatroom');
      await page.waitForFunction(() => currentRoom?.id === 'm');
      await mode.waitFor();
      await page.evaluate(() => selectRoom('d'));
      if (width <= 768) await page.evaluate(() => openSidebar());
      if (await shortcutsToggle.getAttribute('aria-expanded') !== 'true') await shortcutsToggle.click();
      assert.equal(await mode.isVisible(), false);
      assert.equal(await lifeEntry.isVisible(), false);
      await page.close();
    }
  } finally {
    await browser.close();
  }
});
