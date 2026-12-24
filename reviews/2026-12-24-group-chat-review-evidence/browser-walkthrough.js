'use strict';
// 群聊复审真实浏览器走查：配合 browser-server.py（隔离数据 + 替身流式回复）在桌面与手机视口、昼夜主题下走一遍。
// 用法：node browser-walkthrough.js http://127.0.0.1:18089 <截图目录> <结果.json>
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_PATH || 'playwright');

const BASE = process.argv[2] || 'http://127.0.0.1:18089';
const SHOTS = process.argv[3] || path.join(__dirname, 'shots');
const OUT = process.argv[4] || path.join(SHOTS, 'walkthrough.json');
const REAL_IDS = ['1b6f0c2e-4a1d-4c3b-9e5f-7a8b9c0d1e2f', '2c7a1d3f-5b2e-4d4c-8f6a-8b9c0d1e2f3a',
  '3d8b2e4a-6c3f-4e5d-9a7b-9c0d1e2f3a4b'];
const REAL_NAMES = ['青柚', '墨竹', '小满'];
fs.mkdirSync(SHOTS, { recursive: true });

async function waitIdle(page, ms = 25000) {
  await page.waitForFunction(() => !isSending && !isAiChatting && !isReplyOnce && !document.querySelector('.typing-indicator')
    && !document.querySelector('[id^="streaming-"]'), null, { timeout: ms }).catch(() => {});
  await page.waitForTimeout(600);
}

const SEND_LOG = [];
async function send(page, text) {
  const before = await page.$$eval('.message-row', e => e.length);
  await page.fill('#input', text);
  await page.click('#sendBtn');
  await page.waitForTimeout(400);
  await waitIdle(page);
  const toast = await page.evaluate(() => [...document.querySelectorAll('.toast-msg, .toast')].map(e => e.textContent.trim()).filter(Boolean).join('|'));
  SEND_LOG.push({ text, added: (await page.$$eval('.message-row', e => e.length)) - before, toast, left: await page.inputValue('#input') });
}

async function overflow(page) {
  return page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
}

async function confirmDialog(page) {
  const btn = page.locator('dialog.aion-modal-dialog[open] button').last();
  await btn.waitFor({ timeout: 5000 });
  await btn.click();
}

async function run(viewport, theme, label, result) {
  const browser = await chromium.launch({ headless: true, channel: 'chrome' });
  const mobile = viewport.width < 500;
  const ctx = await browser.newContext({ viewport, deviceScaleFactor: 1, hasTouch: mobile, isMobile: mobile });
  await ctx.addInitScript(t => { try { localStorage.setItem('aion_chat_theme', t); } catch (_) {} }, theme);
  const page = await ctx.newPage();
  const errors = [];
  const wsLeaks = [];
  page.on('pageerror', e => errors.push(String(e.message || e)));
  page.on('dialog', d => { errors.push(`native dialog: ${d.message()}`); d.dismiss(); });
  let anonActive = false;
  page.on('websocket', ws => ws.on('framereceived', f => {
    if (!anonActive) return;
    try {
      const d = JSON.parse(f.payload);
      if (String(d.type || '').startsWith('chatroom_msg_') && d.data && REAL_IDS.includes(d.data.sender)) {
        wsLeaks.push(d.type);
      }
    } catch (_) {}
  }));
  const r = { label, viewport, theme, errors, wsLeaks, steps: {} };
  await page.goto(`${BASE}/chatroom`, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => typeof crStartupModelsReady !== 'undefined' && crStartupModelsReady, null, { timeout: 30000 });
  await page.waitForTimeout(800);
  await page.evaluate(t => { window.AionTheme?.apply?.(t); }, theme);
  if (mobile) await page.evaluate(() => window.openSidebar?.());

  // 1) 自由组局：只选三位新居民
  await page.evaluate(() => createRoom('group'));
  await page.locator('#gcCreateGroupOverlay.active').waitFor({ timeout: 8000 });
  await page.fill('#gcNewGroupTitle', `${label} 复审群`);
  const chips = page.locator('#gcNewGroupMembers .gc-picker-chip');
  const n = await chips.count();
  for (let i = 0; i < n; i++) {
    const chip = chips.nth(i);
    const want = REAL_NAMES.includes((await chip.innerText()).trim());
    const box = chip.locator('input');
    if ((await box.isChecked()) !== want) await chip.click();
  }
  await page.selectOption('#gcNewGroupSpeakMode', 'all_turn');
  await page.screenshot({ path: path.join(SHOTS, `${label}-01-create.png`) });
  r.steps.create_overflow = await overflow(page);
  await page.click('#gcCreateGroupSubmit');
  await page.waitForTimeout(1500);
  r.steps.room_title = await page.evaluate(() => window.currentRoom?.title || '');
  r.steps.room_members = await page.evaluate(() => (window.currentRoom?.current_speakers || []).map(s => s.name));

  // 2) 全员发言：一轮真名回复
  await send(page, '大家好，先各说一句');
  r.steps.named_replies = await page.$$eval('.message-row .sender-label', els => els.map(e => e.textContent.trim()));
  await page.screenshot({ path: path.join(SHOTS, `${label}-02-all-turn.png`) });

  // 3) 设置里的群聊块与成员
  await page.evaluate(() => openSettings());
  await page.locator('#gcGroupSettingsBlock').waitFor({ state: 'visible', timeout: 8000 });
  await page.waitForTimeout(800);
  await page.locator('#gcGroupSettingsBlock').scrollIntoViewIfNeeded();
  r.steps.settings_members = await page.$$eval('#gcMembersList .gc-member-name', els => els.map(e => e.textContent.trim()));
  r.steps.settings_overflow = await overflow(page);
  await page.screenshot({ path: path.join(SHOTS, `${label}-03-settings.png`) });

  // 4) 开启匿名
  await page.click('#gcAnonToggleBtn');
  await page.waitForTimeout(1200);
  r.steps.anon_toast = await page.evaluate(() => [...document.querySelectorAll('.toast-msg, .toast')].map(e => e.textContent.trim()).filter(Boolean).join('|'));
  r.steps.anon_active_after_toggle = await page.evaluate(() => !!currentRoom?.group_options?.anonymous?.active);
  anonActive = true;
  await page.evaluate(() => window.closeSettings?.());
  await page.waitForTimeout(500);
  r.steps.banner_visible = await page.isVisible('#gcAnonymousBanner');
  const before = await page.$$eval('.message-row', els => els.length);
  await send(page, '匿名一下：大家怎么看周末安排？');
  await send(page, '这一轮可以略过');
  await send(page, '这一轮模拟失败');
  const anonRows = await page.$$eval('.message-row', (els, start) => els.slice(start).map(e => ({
    cls: e.className, label: e.querySelector('.sender-label')?.textContent.trim() || '',
    text: (e.querySelector('.bubble, .msg-bubble, .message-content')?.textContent || e.textContent).trim().slice(0, 80),
  })), before);
  r.steps.anon_rows = anonRows;
  r.steps.anon_real_name_in_labels = anonRows.filter(x => REAL_NAMES.some(nm => x.label.includes(nm))).length;
  r.steps.anon_real_name_in_text = anonRows.filter(x => REAL_NAMES.some(nm => x.text.includes(nm))).length;
  r.steps.anon_empty_bubbles = anonRows.filter(x => !x.text).length;
  await page.screenshot({ path: path.join(SHOTS, `${label}-04-anonymous.png`), fullPage: false });

  // 刷新重连后仍是匿名投影
  const roomId = await page.evaluate(() => currentRoom?.id);
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => typeof crStartupModelsReady !== 'undefined' && crStartupModelsReady, null, { timeout: 30000 });
  await page.evaluate(id => (currentRoom?.id === id ? null : selectRoom(id)), roomId);
  await page.waitForTimeout(1500);
  if (mobile) await page.evaluate(() => window.closeSidebar?.());
  r.steps.reload_real_name_labels = await page.$$eval('.message-row .sender-label',
    (els, names) => els.filter(e => names.some(n => e.textContent.includes(n))).length, REAL_NAMES);
  r.steps.reload_banner_visible = await page.isVisible('#gcAnonymousBanner');

  // 5) 揭晓
  await page.click('#gcAnonymousBanner .gc-inline-btn');
  await confirmDialog(page);
  anonActive = false;
  await page.waitForTimeout(2000);
  r.steps.revealed_tags = await page.$$eval('.anon-revealed-tag', els => els.length);
  r.steps.banner_after_reveal = await page.isVisible('#gcAnonymousBanner');
  await page.screenshot({ path: path.join(SHOTS, `${label}-05-revealed.png`) });

  // 6) 独立作答 + 长内容
  await page.evaluate(() => openSettings());
  await page.waitForTimeout(600);
  await page.selectOption('#setGroupSpeakMode', 'independent');
  await page.evaluate(() => saveSettings());
  await page.waitForTimeout(1200);
  await page.evaluate(() => window.closeSettings?.());
  await page.fill('#input', '独立作答：请给出长内容');
  await page.click('#sendBtn');
  await page.waitForTimeout(900);
  r.steps.independent_status = await page.evaluate(() => document.body.innerText.includes('独立作答中'));
  await page.screenshot({ path: path.join(SHOTS, `${label}-06-independent-running.png`) });
  await waitIdle(page, 40000);
  await page.waitForTimeout(1500);
  r.steps.after_independent_rows = await page.$$eval('.message-row', els => els.length);
  r.steps.long_overflow = await overflow(page);
  await page.screenshot({ path: path.join(SHOTS, `${label}-07-independent-long.png`) });

  // 7) 各自整理记忆弹窗（只看预览，不触发整理）
  await page.evaluate(() => window.GroupChatUpgrade.openReflectModal());
  await page.waitForTimeout(1500);
  r.steps.reflect_text = (await page.innerText('#gcReflectBody')).slice(0, 200);
  r.steps.reflect_overflow = await overflow(page);
  await page.screenshot({ path: path.join(SHOTS, `${label}-08-reflect.png`) });
  await page.keyboard.press('Escape');
  await page.waitForTimeout(300);
  r.steps.reflect_closed_by_esc = !(await page.isVisible('#gcReflectOverlay.active'));

  r.sends = SEND_LOG.splice(0);
  result.push(r);
  await browser.close();
}

(async () => {
  const result = [];
  for (const [vp, theme, label] of [
    [{ width: 1366, height: 860 }, 'light', 'desktop-light'],
    [{ width: 390, height: 844 }, 'dark', 'mobile-dark'],
  ]) {
    try { await run(vp, theme, label, result); } catch (e) { result.push({ label, fatal: String(e.stack || e).slice(0, 600), sends: SEND_LOG.splice(0) }); }
  }
  fs.writeFileSync(OUT, JSON.stringify(result, null, 2));
  console.log(JSON.stringify(result, null, 2));
})();
